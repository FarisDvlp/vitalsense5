"""Background WebSocket streamer pushing live RPi5 PPG waveforms & vitals to /ws/ingest."""

from __future__ import annotations

import asyncio
from collections import deque
import json
import logging
import os
import random
import threading
from typing import Any
from urllib.parse import quote

from vitalsense5.contracts import ConnectionState, DeviceStatus, SensorState, VitalSnapshot

logger = logging.getLogger(__name__)

_BACKOFF_STEPS_S: tuple[float, ...] = (1.0, 2.0, 5.0, 10.0, 30.0)


def build_ingest_ws_url(server_url: str, device_id: str) -> str:
    """Convert an HTTP(S) base URL into wss:///ws:// /ws/ingest/{device_id}?device_type=rpi5."""
    clean_base = str(server_url or "").strip().rstrip("/")
    if not clean_base:
        return ""
    lower = clean_base.lower()
    if lower.startswith("https://"):
        ws_base = "wss://" + clean_base[len("https://") :]
    elif lower.startswith("http://"):
        ws_base = "ws://" + clean_base[len("http://") :]
    elif lower.startswith("wss://") or lower.startswith("ws://"):
        ws_base = clean_base
    else:
        ws_base = "wss://" + clean_base
    clean_dev = quote(str(device_id or "rpi5-main").strip() or "rpi5-main", safe="")
    return f"{ws_base}/ws/ingest/{clean_dev}?device_type=rpi5"


def serialize_stream_payload(
    waveform_samples: list[float],
    vitals: VitalSnapshot | None,
    status: DeviceStatus | None,
) -> dict[str, Any]:
    """Serialize VitalSnapshot, DeviceStatus, and waveform batch for /ws/ingest."""
    vitals_dict: dict[str, Any] = {}
    if vitals is not None:
        vitals_dict = {
            "prv_ms": vitals.prv_rmssd_ms,
            "prv_mean_ms": vitals.prv_mean_ms,
            "prv_sdnn_ms": vitals.prv_sdnn_ms,
            "prv_pnn50_pct": vitals.prv_pnn50_pct,
            "prv_lf_ms2": vitals.prv_lf_ms2,
            "prv_hf_ms2": vitals.prv_hf_ms2,
            "prv_lf_hf_ratio": vitals.prv_lf_hf_ratio,
            "rr_brpm": vitals.rr_brpm,
            "pi_percent": vitals.pi_percent,
            "spo2_percent": vitals.spo2_percent,
            "bp_sys_mmhg": vitals.bp_sys_mmhg,
            "bp_dia_mmhg": vitals.bp_dia_mmhg,
            "bpm": vitals.bpm,
        }

    status_dict: dict[str, Any] = {
        "battery_pct": 0,
        "uart_connected": False,
        "esp32_connected": False,
        "sensor_source": "onboard",
        "finger_detected": False,
    }
    if status is not None:
        status_dict = {
            "battery_pct": int(max(0, min(100, status.battery_percent))),
            "uart_connected": status.uart_state == ConnectionState.CONNECTED,
            "esp32_connected": status.esp32_state == ConnectionState.CONNECTED,
            "sensor_source": str(status.sensor_source or "onboard"),
            "finger_detected": status.sensor_state != SensorState.FINGER_OFF,
        }

    return {
        "waveform": [round(float(x), 5) for x in waveform_samples],
        "vitals": vitals_dict,
        "status": status_dict,
    }


class CloudStreamWorker:
    """Non-blocking background WebSocket client for RPi5 live telemetry streaming."""

    def __init__(
        self,
        *,
        enabled: bool = False,
        server_url: str = "http://127.0.0.1:8000",
        device_id: str = "rpi5-main",
        api_key: str = "",
        flush_interval_s: float = 0.04,
        max_buffered_samples: int = 1000,
    ) -> None:
        self._lock = threading.Lock()
        self._enabled = bool(enabled)
        self._server_url = str(server_url or "").strip().rstrip("/")
        self._device_id = str(device_id or "rpi5-main").strip() or "rpi5-main"
        self._api_key = str(api_key or "").strip() or os.environ.get(
            "VITALSENSE5_DEVICE_API_KEY", ""
        ).strip()
        self._flush_interval_s = max(0.05, float(flush_interval_s))
        self._waveform_buf: deque[float] = deque(maxlen=max(100, int(max_buffered_samples)))
        self._latest_vitals: VitalSnapshot | None = None
        self._latest_status: DeviceStatus | None = None
        self._connected = False
        self._running = False
        self._reconnect_flag = False
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    @property
    def is_connected(self) -> bool:
        with self._lock:
            return self._connected

    def configure(
        self,
        *,
        enabled: bool | None = None,
        server_url: str | None = None,
        device_id: str | None = None,
        api_key: str | None = None,
    ) -> None:
        with self._lock:
            changed = False
            if enabled is not None and bool(enabled) != self._enabled:
                self._enabled = bool(enabled)
                changed = True
            if server_url is not None:
                clean_url = str(server_url).strip().rstrip("/")
                if clean_url != self._server_url:
                    self._server_url = clean_url
                    changed = True
            if device_id is not None:
                clean_id = str(device_id).strip() or "rpi5-main"
                if clean_id != self._device_id:
                    self._device_id = clean_id
                    changed = True
            if api_key is not None:
                clean_key = str(api_key).strip() or os.environ.get(
                    "VITALSENSE5_DEVICE_API_KEY", ""
                ).strip()
                if clean_key != self._api_key:
                    self._api_key = clean_key
                    changed = True
            if changed:
                self._reconnect_flag = True
                if not self._enabled:
                    self._connected = False

    def publish(
        self,
        waveform_samples: list[float] | None,
        vitals: VitalSnapshot | None,
        status: DeviceStatus | None,
    ) -> None:
        """Non-blocking producer called from MainWindow._on_poll_tick()."""
        with self._lock:
            if not self._enabled:
                return
            if waveform_samples:
                self._waveform_buf.extend(waveform_samples)
            if vitals is not None:
                self._latest_vitals = vitals
            if status is not None:
                self._latest_status = status

    def drain_payload(self) -> dict[str, Any] | None:
        """Pop buffered samples and build a JSON-ready payload (or None if nothing queued)."""
        with self._lock:
            samples = list(self._waveform_buf)
            self._waveform_buf.clear()
            vitals = self._latest_vitals
            status = self._latest_status
        if not samples and vitals is None and status is None:
            return None
        return serialize_stream_payload(samples, vitals, status)

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
            self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_thread,
            name="vitalsense5-cloud-stream",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        with self._lock:
            self._running = False
            self._connected = False
            self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.5)

    def _run_thread(self) -> None:
        try:
            asyncio.run(self._stream_loop())
        except Exception as exc:
            logger.warning("CloudStreamWorker exited unexpectedly: %s", exc)

    async def _stream_loop(self) -> None:
        try:
            import websockets
        except ImportError:
            logger.warning("websockets package not installed; CloudStreamWorker disabled.")
            return

        attempt = 0
        while not self._stop_event.is_set():
            with self._lock:
                enabled = self._enabled
                server_url = self._server_url
                device_id = self._device_id
                api_key = self._api_key
                self._reconnect_flag = False

            ws_url = build_ingest_ws_url(server_url, device_id) if enabled else ""
            if not enabled or not ws_url:
                with self._lock:
                    self._connected = False
                await asyncio.sleep(0.5)
                continue

            headers = {"X-Device-Key": api_key} if api_key else None
            try:
                async with websockets.connect(
                    ws_url,
                    additional_headers=headers,
                    user_agent_header="VitalSense5-RPi5/1.0",
                    ping_interval=20,
                    ping_timeout=20,
                    open_timeout=10,
                ) as ws:
                    attempt = 0
                    with self._lock:
                        self._connected = True
                    logger.info("CloudStreamWorker connected to %s", ws_url)
                    ticks_since_send = 0
                    heartbeat_ticks = max(1, int(round(1.0 / self._flush_interval_s)))
                    while not self._stop_event.is_set():
                        with self._lock:
                            need_reconnect = self._reconnect_flag or not self._enabled
                        if need_reconnect:
                            break
                        payload = self.drain_payload()
                        ticks_since_send += 1
                        if payload is not None and (
                            payload["waveform"] or ticks_since_send >= heartbeat_ticks
                        ):
                            await ws.send(json.dumps(payload, separators=(",", ":")))
                            ticks_since_send = 0
                        await asyncio.sleep(self._flush_interval_s)
            except Exception as exc:
                logger.debug("CloudStreamWorker connection error (%s): %s", ws_url, exc)
                with self._lock:
                    self._connected = False
                base = _BACKOFF_STEPS_S[min(attempt, len(_BACKOFF_STEPS_S) - 1)]
                attempt += 1
                delay = base + random.uniform(0.0, base * 0.25)
                waited = 0.0
                while waited < delay and not self._stop_event.is_set():
                    with self._lock:
                        if self._reconnect_flag or not self._enabled:
                            break
                    await asyncio.sleep(min(0.25, delay - waited))
                    waited += 0.25
            finally:
                with self._lock:
                    self._connected = False


__all__ = ["CloudStreamWorker", "build_ingest_ws_url", "serialize_stream_payload"]
