"""Real-time ESP32-S3 server-side PPG pipeline and multi-device WebSocket broadcast hub."""

from __future__ import annotations

from collections import deque
import logging
import math
import threading
from typing import Any

from fastapi import WebSocket
import numpy as np

from vitalsense5.algorithms.core.edge_pipeline import PPGEdgePipeline
from vitalsense5.algorithms.core.preprocessing import (
    estimate_effective_sample_rate,
    estimate_fast_warmup_bpm,
)
from vitalsense5.backend.oximetry_bridge import OximetryWindowEstimator

from .db import utc_now_iso

logger = logging.getLogger(__name__)


class _StreamingNormalizer:
    """Lightweight streaming DC removal + adaptive scaling for live web canvas display."""

    def __init__(self, sample_rate_hz: float = 200.0) -> None:
        self._alpha = 2.0 / (max(1.0, sample_rate_hz) * 1.0 + 1.0)
        self._dc: float | None = None
        self._window: deque[float] = deque(maxlen=max(40, int(round(sample_rate_hz * 2.0))))

    def reset(self) -> None:
        self._dc = None
        self._window.clear()

    def push(self, val: float) -> float:
        if self._dc is None:
            self._dc = val
            return 0.0
        self._dc += self._alpha * (val - self._dc)
        ac = val - self._dc
        self._window.append(abs(ac))
        peak = max(self._window) if self._window else 0.0
        if peak < 1e-6:
            return 0.0
        return max(-1.0, min(1.0, float((ac / peak) * 0.85)))


class ESP32DeviceProcessor:
    """Processes raw 200 Hz ESP32-S3 PPG streams via PPGEdgePipeline & OximetryWindowEstimator."""

    def __init__(
        self,
        device_id: str,
        *,
        sample_rate_hz: float = 200.0,
        window_seconds: float = 60.0,
    ) -> None:
        self.device_id = device_id
        self._fs = float(sample_rate_hz)
        self._window_samples = max(200, int(round(self._fs * window_seconds)))
        self._fast_bpm_samples = max(100, int(round(self._fs * 5.0)))
        self._infer_stride = max(50, int(round(self._fs * 1.0)))

        self._lock = threading.Lock()
        self._ir_buffer: deque[float] = deque(maxlen=self._window_samples)
        self._red_buffer: deque[float] = deque(maxlen=self._window_samples)
        self._ts_buffer: deque[int] = deque(maxlen=self._window_samples)
        self._normalizer = _StreamingNormalizer(sample_rate_hz=self._fs)

        self._pipeline = PPGEdgePipeline(fs=self._fs, use_pure_python=True)
        self._oximetry = OximetryWindowEstimator(
            sample_rate_hz=self._fs,
            window_seconds=10.0,
        )

        self._sample_count = 0
        self._finger_detected = True
        self._sensor_source = "clip"
        self._battery_pct = 95
        self._latest_vitals: dict[str, Any] = {
            "prv_ms": None,
            "prv_mean_ms": None,
            "prv_sdnn_ms": None,
            "prv_pnn50_pct": None,
            "prv_lf_ms2": None,
            "prv_hf_ms2": None,
            "prv_lf_hf_ratio": None,
            "rr_brpm": None,
            "pi_percent": None,
            "spo2_percent": None,
            "bp_sys_mmhg": None,
            "bp_dia_mmhg": None,
            "bpm": None,
        }

    def _fast_warmup_bpm(self, ir_arr: np.ndarray, *, fs: float | None = None) -> int | None:
        eff_fs = float(fs) if fs is not None and fs > 0.0 else self._fs
        try:
            return estimate_fast_warmup_bpm(ir_arr, fs=eff_fs)
        except Exception:
            return None

    def run_inference(self, demographics: dict[str, float] | None = None) -> dict[str, Any]:
        with self._lock:
            ir_arr = np.array(self._ir_buffer, dtype=np.float64)
            red_arr = np.array(self._red_buffer, dtype=np.float64)
            ts_arr = np.array(self._ts_buffer, dtype=np.int64)
            finger = self._finger_detected

        if not finger or ir_arr.size < 100:
            return dict(self._latest_vitals)

        actual_fs = estimate_effective_sample_rate(ts_arr, nominal_fs=self._fs)
        if ir_arr.size < max(100, int(round(actual_fs * 5.0))):
            return dict(self._latest_vitals)

        pi_pct: float | None = None
        spo2_pct: float | None = None
        ox_min = max(1, int(round(actual_fs * 10.0)))
        if ir_arr.size >= ox_min and red_arr.size == ir_arr.size:
            pi_pct, spo2_pct = self._oximetry.estimate_window(ir_arr, red_arr, ts_arr, fs=actual_fs)

        elapsed_s = (
            float(ts_arr[-1] - ts_arr[0]) / 1000.0
            if ts_arr.size >= 2 and ts_arr[-1] > ts_arr[0]
            else (ir_arr.size / actual_fs)
        )
        if ir_arr.size < self._window_samples and elapsed_s < 60.0:
            bpm = self._fast_warmup_bpm(ir_arr, fs=actual_fs)
            with self._lock:
                self._latest_vitals = {
                    **self._latest_vitals,
                    "pi_percent": pi_pct,
                    "spo2_percent": spo2_pct,
                    "bpm": bpm if bpm is not None else self._latest_vitals.get("bpm"),
                }
                return dict(self._latest_vitals)

        res = self._pipeline.process_window(
            ir_arr,
            fs=actual_fs,
            demographics=demographics,
        )
        rr_d = res.get("rr", {})
        prv_d = res.get("prv", {})
        bp_d = res.get("bp", {})

        def _prv_float(key: str, digits: int = 1) -> float | None:
            if not prv_d.get("is_valid"):
                return None
            raw_v = prv_d.get(key)
            if raw_v is None:
                return None
            val = float(raw_v)
            return round(val, digits) if math.isfinite(val) else None

        prv_ms = _prv_float("rmssd", 1)
        prv_mean_ms = _prv_float("mean_ppi", 1)
        prv_sdnn_ms = _prv_float("sdppi", 1)
        prv_pnn50_pct = _prv_float("pppi50", 1)
        prv_lf_ms2 = _prv_float("lf", 1)
        prv_hf_ms2 = _prv_float("hf", 1)
        prv_lf_hf_ratio = _prv_float("lf_hf_ratio", 2)
        rr_brpm = (
            round(float(rr_d["rr_bpm"]), 1)
            if rr_d.get("is_valid") and math.isfinite(float(rr_d.get("rr_bpm", 0.0)))
            else None
        )
        bp_sys = (
            int(round(float(bp_d["sbp_mmHg"])))
            if bp_d.get("is_valid") and math.isfinite(float(bp_d.get("sbp_mmHg", 0.0)))
            else None
        )
        bp_dia = (
            int(round(float(bp_d["dbp_mmHg"])))
            if bp_d.get("is_valid") and math.isfinite(float(bp_d.get("dbp_mmHg", 0.0)))
            else None
        )
        mean_ppi = float(prv_d.get("mean_ppi", 0.0)) if prv_d.get("is_valid") else 0.0
        bpm = (
            int(round(60000.0 / mean_ppi))
            if mean_ppi > 0.0 and math.isfinite(mean_ppi)
            else self._fast_warmup_bpm(ir_arr, fs=actual_fs)
        )

        with self._lock:
            self._latest_vitals = {
                "prv_ms": prv_ms,
                "prv_mean_ms": prv_mean_ms,
                "prv_sdnn_ms": prv_sdnn_ms,
                "prv_pnn50_pct": prv_pnn50_pct,
                "prv_lf_ms2": prv_lf_ms2,
                "prv_hf_ms2": prv_hf_ms2,
                "prv_lf_hf_ratio": prv_lf_hf_ratio,
                "rr_brpm": rr_brpm,
                "pi_percent": pi_pct,
                "spo2_percent": spo2_pct,
                "bp_sys_mmhg": bp_sys,
                "bp_dia_mmhg": bp_dia,
                "bpm": bpm,
            }
            return dict(self._latest_vitals)

    def _append_sample_locked(self, sample: dict[str, Any]) -> float | None:
        try:
            raw_r = float(sample["r"])
            raw_ir = float(sample["ir"])
        except (KeyError, TypeError, ValueError):
            return None
        if not (math.isfinite(raw_r) and math.isfinite(raw_ir)):
            return None

        finger = int(sample.get("f", 1))
        if finger == 0:
            self._finger_detected = False
            self._ir_buffer.clear()
            self._red_buffer.clear()
            self._ts_buffer.clear()
            self._normalizer.reset()
            self._pipeline.reset()
            self._latest_vitals = {k: None for k in self._latest_vitals}
            return None

        self._finger_detected = True
        src = sample.get("src")
        if isinstance(src, str) and src:
            self._sensor_source = src

        self._sample_count += 1
        ts_val = int(
            sample.get(
                "ts",
                int(round(self._sample_count * 1000.0 / self._fs)),
            )
        )
        self._ir_buffer.append(raw_ir)
        self._red_buffer.append(raw_r)
        self._ts_buffer.append(ts_val)
        return self._normalizer.push(raw_r)

    def ingest_message(self, msg: dict[str, Any]) -> dict[str, Any]:
        """Ingest one ESP32-S3 message (sample, batch, or telemetry) and return dashboard update."""
        pkt_type = msg.get("type")
        wave_samples: list[float] = []
        force_infer = bool(msg.get("infer", False))
        demographics = msg.get("demographics")
        if not isinstance(demographics, dict):
            demographics = None

        with self._lock:
            if pkt_type == "s":
                pt = self._append_sample_locked(msg)
                if pt is not None:
                    wave_samples.append(pt)
            elif pkt_type == "samples":
                items = msg.get("samples", [])
                if isinstance(items, list):
                    for item in items:
                        if isinstance(item, dict):
                            pt = self._append_sample_locked(item)
                            if pt is not None:
                                wave_samples.append(pt)
            elif pkt_type == "t":
                if "soc" in msg:
                    try:
                        self._battery_pct = max(0, min(100, int(msg["soc"])))
                    except (TypeError, ValueError):
                        pass
                if "src" in msg and isinstance(msg["src"], str):
                    self._sensor_source = msg["src"]
                if "f" in msg:
                    try:
                        self._finger_detected = int(msg["f"]) != 0
                    except (TypeError, ValueError):
                        pass

            should_infer = (
                force_infer
                or (
                    self._finger_detected
                    and len(self._ir_buffer) >= self._oximetry.window_samples
                    and (self._sample_count % self._infer_stride == 0)
                )
            )
            buf_len = len(self._ir_buffer)
            battery_pct = self._battery_pct
            sensor_source = self._sensor_source
            finger_detected = self._finger_detected
            vitals_snapshot = dict(self._latest_vitals)

        if should_infer and buf_len >= self._fast_bpm_samples:
            vitals_snapshot = self.run_inference(demographics=demographics)

        return {
            "type": "dashboard_update",
            "device_id": self.device_id,
            "device_type": "esp32_s3",
            "vitals": vitals_snapshot,
            "waveform": wave_samples,
            "status": {
                "is_online": True,
                "uart_connected": False,
                "esp32_connected": True,
                "battery_pct": battery_pct,
                "sensor_source": sensor_source,
                "finger_detected": finger_detected,
            },
            "timestamp": utc_now_iso(),
        }


class DeviceStreamHub:
    """In-memory multi-device WebSocket stream router & state cache."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._processors: dict[str, ESP32DeviceProcessor] = {}
        self._latest_state: dict[str, dict[str, Any]] = {}
        self._subscribers: dict[str, set[WebSocket]] = {}

    def get_processor(self, device_id: str) -> ESP32DeviceProcessor:
        with self._lock:
            proc = self._processors.get(device_id)
            if proc is None:
                proc = ESP32DeviceProcessor(device_id)
                self._processors[device_id] = proc
            return proc

    def get_latest(self, device_id: str) -> dict[str, Any] | None:
        with self._lock:
            val = self._latest_state.get(device_id)
            return dict(val) if val is not None else None

    def set_latest(self, device_id: str, payload: dict[str, Any]) -> None:
        with self._lock:
            self._latest_state[device_id] = payload

    def subscribe(self, device_id: str, ws: WebSocket) -> None:
        with self._lock:
            self._subscribers.setdefault(device_id, set()).add(ws)

    def unsubscribe(self, device_id: str, ws: WebSocket) -> None:
        with self._lock:
            subs = self._subscribers.get(device_id)
            if subs is not None:
                subs.discard(ws)

    async def broadcast(self, device_id: str, payload: dict[str, Any]) -> None:
        self.set_latest(device_id, payload)
        with self._lock:
            targets = list(self._subscribers.get(device_id, set()))
        dead: list[WebSocket] = []
        for ws in targets:
            try:
                await ws.send_json(payload)
            except Exception:
                dead.append(ws)
        if dead:
            with self._lock:
                subs = self._subscribers.get(device_id)
                if subs is not None:
                    for ws in dead:
                        subs.discard(ws)


__all__ = ["DeviceStreamHub", "ESP32DeviceProcessor"]
