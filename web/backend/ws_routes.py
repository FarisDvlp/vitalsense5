"""WebSocket routes for real-time multi-device ingestion and web dashboard streaming."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from .auth import AuthService
from .db import WebDatabase, utc_now_iso
from .esp32_pipeline import DeviceStreamHub

logger = logging.getLogger(__name__)
ws_router = APIRouter()

_WS_CLOSE_UNAUTHORIZED = 4401


@ws_router.websocket("/ws/ingest/{device_id}")
async def ws_ingest_device(
    websocket: WebSocket,
    device_id: str,
    device_type: str = "rpi5",
    label: str | None = None,
) -> None:
    db: WebDatabase = websocket.app.state.db
    hub: DeviceStreamHub = websocket.app.state.stream_hub
    require_auth: bool = bool(getattr(websocket.app.state, "require_device_auth", False))

    if require_auth:
        raw_key = (
            websocket.headers.get("x-device-key")
            or websocket.query_params.get("api_key")
            or ""
        ).strip()
        if not db.verify_device_api_key(device_id, raw_key):
            await websocket.close(code=_WS_CLOSE_UNAUTHORIZED, reason="Invalid device API key")
            return

    await websocket.accept()
    clean_type = device_type if device_type in ("rpi5", "esp32_s3") else "rpi5"

    db.upsert_device(
        device_id=device_id,
        device_type=clean_type,
        label=label,
        is_online=True,
        uart_connected=(clean_type == "rpi5"),
        esp32_connected=True,
    )

    last_db_write_ts = time.monotonic()
    last_db_status: tuple[int, bool, bool] | None = None

    try:
        while True:
            msg: dict[str, Any] = await websocket.receive_json()
            if clean_type == "esp32_s3":
                proc = hub.get_processor(device_id)
                # Offload synchronous NumPy/SciPy DSP so the single asyncio event loop stays responsive
                update = await asyncio.to_thread(proc.ingest_message, msg)
                st = update.get("status", {})
                if msg.get("type") == "t" or msg.get("infer"):
                    db.upsert_device(
                        device_id=device_id,
                        device_type="esp32_s3",
                        label=label,
                        is_online=True,
                        battery_pct=int(st.get("battery_pct", 0)),
                        uart_connected=False,
                        esp32_connected=True,
                    )
                await hub.broadcast(device_id, update)
            else:
                st = msg.get("status") if isinstance(msg.get("status"), dict) else {}
                vitals = msg.get("vitals") if isinstance(msg.get("vitals"), dict) else {}
                waveform = msg.get("waveform") if isinstance(msg.get("waveform"), list) else []
                batt_pct = int(st.get("battery_pct", 0))
                uart_ok = bool(st.get("uart_connected", True))
                esp_ok = bool(st.get("esp32_connected", True))
                status_tuple = (batt_pct, uart_ok, esp_ok)
                now_mono = time.monotonic()
                if status_tuple != last_db_status or (now_mono - last_db_write_ts) >= 5.0:
                    db.upsert_device(
                        device_id=device_id,
                        device_type="rpi5",
                        label=label,
                        is_online=True,
                        battery_pct=batt_pct,
                        uart_connected=uart_ok,
                        esp32_connected=esp_ok,
                    )
                    last_db_status = status_tuple
                    last_db_write_ts = now_mono
                update = {
                    "type": "dashboard_update",
                    "device_id": device_id,
                    "device_type": "rpi5",
                    "vitals": vitals,
                    "waveform": waveform,
                    "status": {
                        "is_online": True,
                        "uart_connected": uart_ok,
                        "esp32_connected": esp_ok,
                        "battery_pct": batt_pct,
                        "sensor_source": str(st.get("sensor_source", "onboard")),
                        "finger_detected": bool(st.get("finger_detected", True)),
                    },
                    "timestamp": utc_now_iso(),
                }
                await hub.broadcast(device_id, update)
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        logger.warning("WS ingest error for device %s: %s", device_id, exc)
    finally:
        try:
            db.upsert_device(
                device_id=device_id,
                device_type=clean_type,
                label=label,
                is_online=False,
                uart_connected=False,
                esp32_connected=False,
                touch_last_seen=False,
            )
            await hub.broadcast(
                device_id,
                {
                    "type": "device_offline",
                    "device_id": device_id,
                    "device_type": clean_type,
                    "status": {"is_online": False},
                    "timestamp": utc_now_iso(),
                },
            )
        except Exception:
            pass


@ws_router.websocket("/ws/dashboard/{device_id}")
async def ws_dashboard_subscribe(websocket: WebSocket, device_id: str) -> None:
    require_auth: bool = bool(getattr(websocket.app.state, "require_dashboard_ws_auth", False))
    if require_auth:
        auth_svc: AuthService = websocket.app.state.auth_service
        ticket = (websocket.query_params.get("ticket") or "").strip()
        user = auth_svc.consume_ws_ticket(ticket)
        if user is None:
            await websocket.close(code=_WS_CLOSE_UNAUTHORIZED, reason="Invalid or expired WS ticket")
            return

    await websocket.accept()
    hub: DeviceStreamHub = websocket.app.state.stream_hub
    hub.subscribe(device_id, websocket)
    latest = hub.get_latest(device_id)
    if latest is not None:
        await websocket.send_json(latest)
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        hub.unsubscribe(device_id, websocket)


__all__ = ["ws_router"]
