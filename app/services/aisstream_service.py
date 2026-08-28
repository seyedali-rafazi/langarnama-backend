import asyncio
import json
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional
import websockets

from ..core.config import settings
from ..core.logging import logger
from .vessel_cache_manager import vessel_cache_manager


class AISStreamService:
    """
    Real-time AIS ingest service that connects to AISStream.io WebSocket
    and streams live global vessel positions and static voyage data
    into the VesselCacheManager.
    """

    def __init__(self):
        self._running: bool = False
        self._task: Optional[asyncio.Task] = None
        self._connected: bool = False
        self._last_connected_at: Optional[float] = None
        self._total_messages_received: int = 0
        self._last_error: Optional[str] = None

    @property
    def is_connected(self) -> bool:
        return self._connected

    def get_status(self) -> Dict[str, Any]:
        return {
            "running": self._running,
            "connected": self._connected,
            "api_key_configured": bool(settings.AISSTREAM_API_KEY),
            "stream_url": settings.AISSTREAM_WS_URL,
            "messages_received": self._total_messages_received,
            "last_connected_epoch": self._last_connected_at,
            "last_error": self._last_error,
        }

    def start(self):
        """Starts the background AISStream WebSocket ingestion loop."""
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._run_loop())
        logger.info("AISStream ingestion service background task started.")

    async def stop(self):
        """Stops the ingestion service and terminates WebSocket."""
        self._running = False
        if self._task and not self._task.done():
            self._task.cancel()
        self._connected = False
        logger.info("AISStream ingestion service stopped.")

    async def _connect_with_fallback(self):
        """
        Attempts to connect directly (bypassing dead OS system proxies), with configured proxy,
        or via common active local proxy ports (V2Ray / Clash / Nekoray / etc.).
        """
        import os
        import socket

        connect_timeout = getattr(settings, "AISSTREAM_CONNECT_TIMEOUT_SECONDS", 25.0)

        # 1. Attempt Direct Connection first (explicitly bypassing dead Windows registry system proxies)
        saved_no_proxy = os.environ.get("no_proxy")
        try:
            os.environ["no_proxy"] = "*"
            logger.info("Attempting direct connection to AISStream (bypassing dead system proxies)...")
            ws = await websockets.connect(
                settings.AISSTREAM_WS_URL,
                open_timeout=connect_timeout,
                ping_interval=20,
                ping_timeout=20,
                close_timeout=10,
            )
            logger.info("Connected to AISStream directly.")
            return ws
        except Exception as e:
            logger.debug(f"Direct connection attempt failed: {e}")
        finally:
            if saved_no_proxy is not None:
                os.environ["no_proxy"] = saved_no_proxy
            else:
                os.environ.pop("no_proxy", None)

        # 2. Attempt Configured or Active Local Proxies
        candidate_proxies = []
        if settings.AISSTREAM_PROXY:
            candidate_proxies.append(settings.AISSTREAM_PROXY)

        for port in [10809, 7890, 20809, 10808, 1080, 8080]:
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.settimeout(0.3)
                if s.connect_ex(("127.0.0.1", port)) == 0:
                    p_url = f"http://127.0.0.1:{port}"
                    if p_url not in candidate_proxies:
                        candidate_proxies.append(p_url)
                s.close()
            except Exception:
                pass

        last_exc = None
        for proxy in candidate_proxies:
            try:
                logger.info(f"Attempting AISStream connection via proxy: {proxy}...")
                ws = await websockets.connect(
                    settings.AISSTREAM_WS_URL,
                    proxy=proxy,
                    open_timeout=connect_timeout,
                    ping_interval=20,
                    ping_timeout=20,
                    close_timeout=10,
                )
                logger.info(f"Connected to AISStream via proxy: {proxy}")
                return ws
            except Exception as e:
                last_exc = e
                logger.debug(f"Proxy websocket connect attempt ({proxy}) failed: {e}")

        if last_exc:
            raise last_exc
        raise RuntimeError("Failed to establish WebSocket connection to AISStream directly or via proxy")

    async def _run_loop(self):
        if not settings.AISSTREAM_API_KEY:
            logger.warning("AISSTREAM_API_KEY not configured. Running with baseline data only.")
            return

        reconnect_delay = settings.AISSTREAM_RECONNECT_DELAY_SECONDS

        while self._running:
            try:
                logger.info(f"Connecting to AISStream.io at {settings.AISSTREAM_WS_URL}...")
                ws = await self._connect_with_fallback()
                async with ws:
                    self._connected = True
                    self._last_connected_at = time.time()
                    self._last_error = None
                    reconnect_delay = settings.AISSTREAM_RECONNECT_DELAY_SECONDS
                    logger.info("Successfully connected to AISStream.io. Registering subscription...")

                    # Send AISStream subscription payload
                    subscription_msg = {
                        "APIKey": settings.AISSTREAM_API_KEY,
                        "BoundingBoxes": settings.AISSTREAM_BBOX,
                        "FilterMessageTypes": settings.AISSTREAM_MESSAGE_TYPES,
                    }
                    await ws.send(json.dumps(subscription_msg))
                    logger.info(f"AISStream subscription registered for bbox={settings.AISSTREAM_BBOX}. Streaming live AIS...")

                    async for message_raw in ws:
                        if not self._running:
                            break
                        if isinstance(message_raw, bytes):
                            try:
                                import gzip
                                message_str = gzip.decompress(message_raw).decode("utf-8", errors="ignore")
                            except Exception:
                                message_str = message_raw.decode("utf-8", errors="ignore")
                        else:
                            message_str = str(message_raw)
                        self._process_message(message_str)

            except asyncio.CancelledError:
                self._connected = False
                break
            except Exception as e:
                self._connected = False
                self._last_error = str(e)
                logger.warning(f"AISStream WebSocket error: {e}. Reconnecting in {reconnect_delay:.1f}s...")
                await asyncio.sleep(reconnect_delay)
                reconnect_delay = min(reconnect_delay * 1.5, 60.0)

    def _process_message(self, message_str: str):
        try:
            data = json.loads(message_str)
            if not isinstance(data, dict):
                return

            self._total_messages_received += 1
            msg_type = data.get("MessageType")
            if msg_type == "SubscriptionConfirmation":
                logger.info("AISStream Subscription Confirmation received.")
                return

            meta = data.get("MetaData", {})
            mmsi = str(meta.get("MMSI") or meta.get("MMSI_String") or "").strip()
            if not mmsi:
                return

            time_utc = meta.get("time_utc")
            ship_name = meta.get("ShipName")
            msg_body = data.get("Message", {})

            if msg_type == "PositionReport":
                pos = msg_body.get("PositionReport", {})
                lat = pos.get("Latitude") if pos.get("Latitude") is not None else meta.get("latitude")
                lon = pos.get("Longitude") if pos.get("Longitude") is not None else meta.get("longitude")
                if lat is not None and lon is not None:
                    lat_f = float(lat)
                    lon_f = float(lon)
                    # Filter out invalid 91.0 / 181.0 null GPS coords
                    if abs(lat_f) <= 90.0 and abs(lon_f) <= 180.0 and not (abs(lat_f) < 0.001 and abs(lon_f) < 0.001):
                        vessel_cache_manager.upsert_position_report(
                            mmsi=mmsi,
                            lat=lat_f,
                            lon=lon_f,
                            speed_kts=pos.get("Sog"),
                            heading_deg=pos.get("TrueHeading"),
                            cog=pos.get("Cog"),
                            rot=pos.get("RateOfTurn"),
                            nav_status=str(pos.get("NavigationalStatus")) if pos.get("NavigationalStatus") is not None else None,
                            ship_name=ship_name,
                            time_utc=time_utc,
                        )

            elif msg_type == "StandardClassBPositionReport":
                pos = msg_body.get("StandardClassBPositionReport", {})
                lat = pos.get("Latitude") if pos.get("Latitude") is not None else meta.get("latitude")
                lon = pos.get("Longitude") if pos.get("Longitude") is not None else meta.get("longitude")
                if lat is not None and lon is not None:
                    lat_f = float(lat)
                    lon_f = float(lon)
                    if abs(lat_f) <= 90.0 and abs(lon_f) <= 180.0 and not (abs(lat_f) < 0.001 and abs(lon_f) < 0.001):
                        vessel_cache_manager.upsert_position_report(
                            mmsi=mmsi,
                            lat=lat_f,
                            lon=lon_f,
                            speed_kts=pos.get("Sog"),
                            heading_deg=pos.get("TrueHeading"),
                            cog=pos.get("Cog"),
                            ship_name=ship_name,
                            time_utc=time_utc,
                        )

            elif msg_type == "ExtendedClassBPositionReport":
                pos = msg_body.get("ExtendedClassBPositionReport", {})
                lat = pos.get("Latitude") if pos.get("Latitude") is not None else meta.get("latitude")
                lon = pos.get("Longitude") if pos.get("Longitude") is not None else meta.get("longitude")
                raw_name = pos.get("Name") or ship_name
                name = str(raw_name).strip() if raw_name else None
                type_code = pos.get("Type") or pos.get("ShipType")
                dimension = pos.get("Dimension")

                if lat is not None and lon is not None:
                    lat_f = float(lat)
                    lon_f = float(lon)
                    if abs(lat_f) <= 90.0 and abs(lon_f) <= 180.0 and not (abs(lat_f) < 0.001 and abs(lon_f) < 0.001):
                        vessel_cache_manager.upsert_position_report(
                            mmsi=mmsi,
                            lat=lat_f,
                            lon=lon_f,
                            speed_kts=pos.get("Sog"),
                            heading_deg=pos.get("TrueHeading"),
                            cog=pos.get("Cog"),
                            ship_name=name or ship_name,
                            time_utc=time_utc,
                        )
                if name or type_code or dimension:
                    vessel_cache_manager.upsert_static_data(
                        mmsi=mmsi,
                        name=name,
                        type_code=type_code,
                        dimension=dimension,
                        time_utc=time_utc,
                    )

            elif msg_type == "ShipStaticData":
                static = msg_body.get("ShipStaticData", {})
                raw_name = static.get("Name") or ship_name
                name = str(raw_name).strip() if raw_name else None
                callsign = str(static.get("CallSign")).strip() if static.get("CallSign") else None
                imo = static.get("ImoNumber")
                type_code = static.get("Type")
                dimension = static.get("Dimension")
                draught = static.get("MaximumStaticDraught") or static.get("Draught")
                destination = str(static.get("Destination")).strip() if static.get("Destination") else None

                eta_obj = static.get("Eta")
                eta_str = None
                if isinstance(eta_obj, dict):
                    month = eta_obj.get("Month")
                    day = eta_obj.get("Day")
                    hour = eta_obj.get("Hour")
                    minute = eta_obj.get("Minute")
                    if month and day:
                        eta_str = f"{month:02d}-{day:02d} {hour or 0:02d}:{minute or 0:02d} UTC"

                vessel_cache_manager.upsert_static_data(
                    mmsi=mmsi,
                    name=name,
                    callsign=callsign,
                    imo=imo,
                    type_code=type_code,
                    dimension=dimension,
                    draught=draught,
                    destination=destination,
                    eta_str=eta_str,
                    time_utc=time_utc,
                )

        except Exception as e:
            logger.debug(f"Error parsing AIS message: {e}")


aisstream_service = AISStreamService()
