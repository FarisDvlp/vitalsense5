"""WebSocket routes for real-time multi-device ingestion and web dashboard streaming."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from .db import WebDatabase, utc_now_iso
from .esp32_pipeline import DeviceStreamHub

ws_router = APIRouter()


@ws_router.websocket("/ws/ingest/{device_id}")
async def ws_ingest_device(
    websocket: WebSocket,
    device_id: str,
    device_type: str = "rpi5",
    label: str | None = None,
) -> None:
    await websocket.accept()
    db: WebDatabase = websocket.app.state.db
    hub: DeviceStreamHub = websocket.app.state.stream_hub
    clean_type = device_type if device_type in ("rpi5", "esp32_s3") else "rpi5"

    db.upsert_device(
        device_id=device_id,
        device_type=clean_type,
        label=label,
        is_online=True,
        uart_connected=(clean_type == "rpi5"),
        esp32_connected=True,
    )

    try:
        while True:
            msg: dict[str, Any] = await websocket.receive_json()
            if clean_type == "esp32_s3":
                proc = hub.get_processor(device_id)
                update = proc.ingest_message(msg)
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
                db.upsert_device(
                    device_id=device_id,
                    device_type="rpi5",
                    label=label,
                    is_online=True,
                    battery_pct=int(st.get("battery_pct", 0)),
                    uart_connected=bool(st.get("uart_connected", True)),
                    esp32_connected=bool(st.get("esp32_connected", True)),
                )
                update = {
                    "type": "dashboard_update",
                    "device_id": device_id,
                    "device_type": "rpi5",
                    "vitals": vitals,
                    "waveform": waveform,
                    "status": {
                        "is_online": True,
                        "uart_connected": bool(st.get("uart_connected", True)),
                        "esp32_connected": bool(st.get("esp32_connected", True)),
                        "battery_pct": int(st.get("battery_pct", 0)),
                        "sensor_source": str(st.get("sensor_source", "onboard")),
                        "finger_detected": bool(st.get("finger_detected", True)),
                    },
                    "timestamp": utc_now_iso(),
                }
                await hub.broadcast(device_id, update)
    except WebSocketDisconnect:
        db.upsert_device(
            device_id=device_id,
            device_type=clean_type,
            label=label,
            is_online=False,
            uart_connected=False,
            esp32_connected=False,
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


@ws_router.websocket("/ws/dashboard/{device_id}")
async def ws_dashboard_subscribe(websocket: WebSocket, device_id: str) -> None:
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
        hub.unsubscribe(device_id, websocket)


__all__ = ["ws_router"]
