"""Production UART NDJSON + PPGEdgePipeline adapter implementing VitalDataPort."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from datetime import datetime
import json
import logging
import math
import threading
import time
from typing import Any

import numpy as np
from scipy.signal import butter

from vitalsense5.algorithms.core.edge_pipeline import PPGEdgePipeline
from vitalsense5.algorithms.core.preprocessing import (
    estimate_effective_sample_rate,
    estimate_fast_warmup_bpm,
)
from vitalsense5.contracts import (
    AlarmLevel,
    AlarmThresholds,
    CloudState,
    ConnectionState,
    DeviceStatus,
    DiagnosticsSnapshot,
    Gender,
    PatientRecord,
    PatientStorePort,
    SensorState,
    VitalSnapshot,
    WaveformBatch,
)

from vitalsense5.adapters.mock_vital_adapter import (
    VITAL_ALARM_KEYS,
    compute_vital_alarms,
)
from .oximetry_bridge import OximetryWindowEstimator

logger = logging.getLogger(__name__)


def patient_record_to_demographics(patient: PatientRecord | None) -> dict[str, float] | None:
    """Convert a PatientRecord into the demographic dict expected by BPEstimator."""
    if patient is None:
        return None
    return {
        "age": float(patient.age),
        "height": float(patient.height_cm),
        "weight": float(patient.weight_kg),
        "gender": 1.0 if patient.gender == Gender.MALE else 0.0,
    }


class _SlidingWindowMax:
    """O(1) amortized sliding-window maximum using a monotonic decreasing deque."""

    def __init__(self, maxlen: int) -> None:
        self._maxlen = max(1, int(maxlen))
        self._idx = 0
        self._deque: deque[tuple[int, float]] = deque()

    def reset(self) -> None:
        self._idx = 0
        self._deque.clear()

    def push(self, val: float) -> float:
        cur_idx = self._idx
        self._idx += 1
        dq = self._deque
        while dq and dq[-1][1] <= val:
            dq.pop()
        dq.append((cur_idx, val))
        cutoff = cur_idx - self._maxlen
        while dq and dq[0][0] <= cutoff:
            dq.popleft()
        return dq[0][1]


class _StreamingPPGBandpassNormalizer:
    """O(1) DF2T 2nd-order Butterworth bandpass + adaptive envelope normalizer for 200 Hz PPG."""

    def __init__(
        self,
        sample_rate_hz: float = 200.0,
        *,
        lowcut_hz: float = 0.5,
        highcut_hz: float = 6.0,
        invert_polarity: bool = True,
    ) -> None:
        fs = max(4.0, float(sample_rate_hz))
        nyq = 0.5 * fs
        lo = max(0.05, min(float(lowcut_hz), nyq * 0.45))
        hi = max(lo + 0.25, min(float(highcut_hz), nyq * 0.90))
        sos = butter(2, [lo, hi], btype="bandpass", fs=fs, output="sos")
        # Extract pure-Python floats for zero-allocation per-sample DF2T biquad filtering
        self._sections: list[tuple[float, float, float, float, float]] = [
            (float(s[0]), float(s[1]), float(s[2]), float(s[4]), float(s[5]))
            for s in sos
        ]
        self._z1: list[float] = [0.0] * len(self._sections)
        self._z2: list[float] = [0.0] * len(self._sections)
        self._invert = bool(invert_polarity)
        self._dc_offset: float | None = None
        self._max_tracker = _SlidingWindowMax(max(20, int(round(fs * 2.5))))
        self._env: float = 0.0

    def reset(self) -> None:
        self._dc_offset = None
        self._env = 0.0
        for i in range(len(self._z1)):
            self._z1[i] = 0.0
            self._z2[i] = 0.0
        self._max_tracker.reset()

    def push(self, raw_val: float) -> float:
        x = -raw_val if self._invert else raw_val
        if self._dc_offset is None:
            # Subtract initial DC baseline so biquad filters start transient-free
            self._dc_offset = x
            return 0.0

        y = x - self._dc_offset
        sections = self._sections
        z1 = self._z1
        z2 = self._z2
        for i, (b0, b1, b2, a1, a2) in enumerate(sections):
            out = b0 * y + z1[i]
            z1[i] = b1 * y - a1 * out + z2[i]
            z2[i] = b2 * y - a2 * out
            y = out

        peak = self._max_tracker.push(abs(y))
        if self._env <= 0.0:
            self._env = peak
        else:
            self._env = 0.92 * self._env + 0.08 * peak

        denom = max(self._env, peak)
        if denom < 1e-6:
            return 0.0
        normalized = (y / denom) * 0.85
        if normalized < -1.0:
            return -1.0
        if normalized > 1.0:
            return 1.0
        return float(normalized)


_SENSOR_MODE_WIRE_MAP: dict[str, str] = {
    "auto": "auto",
    "clip": "clip",
    "finger clip": "clip",
    "finger_clip": "clip",
    "finger-clip": "clip",
    "onboard": "onboard",
    "on-board": "onboard",
    "on_board": "onboard",
}


class SerialVitalAdapter:
    """Thread-safe UART1 NDJSON reader + PPGEdgePipeline adapter implementing VitalDataPort.

    Protocol (460800 baud 8N1 NDJSON from ESP32-S3):
    - ``"type": "s"`` (200 Hz): ``{"type":"s","seq":...,"ts":...,"r":...,"ir":...,"src":...,"f":1}``
      - ``ir`` feeds ``PPGEdgePipeline`` (60s / 12,000-sample window) for RR, PRV, and BP.
      - ``r`` is AC-normalized for ``PPGCanvasWidget`` via ``pop_waveform_samples()``.
    - ``"type": "t"`` (1 Hz): ``{"type":"t","up":...,"src":...,"clip":...,"ob":...,"f":...,"v":...,"i":...,"soc":...,"chg":...,"drp":...}``
      - Updates battery voltage/SoC/charging, active sensor source, and heartbeat.
    - ``spo2_percent`` and ``pi_percent`` are intentionally left as ``None``.
    """

    def __init__(
        self,
        *,
        port: str = "/dev/ttyAMA0",
        baudrate: int = 460800,
        sample_rate_hz: float = 200.0,
        window_seconds: float = 60.0,
        calibration_seconds: float = 60.0,
        inference_interval_s: float = 5.0,
        prv_interval_s: float = 3.0,
        rr_interval_s: float = 5.0,
        bp_interval_s: float = 10.0,
        oximetry_interval_s: float = 3.0,
        heartbeat_timeout_s: float = 2.0,
        startup_grace_s: float = 5.0,
        patient_store: PatientStorePort | None = None,
        pipeline: PPGEdgePipeline | None = None,
        serial_factory: Callable[..., Any] | None = None,
        use_pure_python: bool = True,
    ) -> None:
        if isinstance(sample_rate_hz, bool) or sample_rate_hz <= 0.0 or not math.isfinite(sample_rate_hz):
            raise ValueError(f"sample_rate_hz must be positive finite, got {sample_rate_hz!r}")
        if isinstance(baudrate, bool) or baudrate <= 0:
            raise ValueError(f"baudrate must be positive, got {baudrate!r}")

        self._port = str(port)
        self._baudrate = int(baudrate)
        self._sample_rate_hz = float(sample_rate_hz)
        self._window_seconds = float(window_seconds)
        self._calibration_seconds = float(calibration_seconds)
        self._window_samples = max(int(round(self._sample_rate_hz * 5.0)), int(round(self._sample_rate_hz * window_seconds)))
        self._fast_bpm_samples = max(int(round(self._sample_rate_hz * 5.0)), 100)
        self._calibration_samples = max(
            self._fast_bpm_samples,
            min(self._window_samples, int(round(self._sample_rate_hz * float(calibration_seconds)))),
        )
        self._inference_interval_s = max(0.5, float(inference_interval_s))
        self._prv_interval_s = max(0.5, float(prv_interval_s))
        self._rr_interval_s = max(0.5, float(rr_interval_s))
        self._bp_interval_s = max(0.5, float(bp_interval_s))
        self._oximetry_interval_s = max(0.5, float(oximetry_interval_s))
        self._last_prv_run: float = 0.0
        self._last_rr_run: float = 0.0
        self._last_bp_run: float = 0.0
        self._last_oximetry_run: float = 0.0
        self._heartbeat_timeout_s = max(0.5, float(heartbeat_timeout_s))
        self._startup_grace_s = max(0.5, float(startup_grace_s))
        self._patient_store = patient_store
        self._serial_factory = serial_factory

        self._pipeline = (
            pipeline
            if pipeline is not None
            else PPGEdgePipeline(
                fs=self._sample_rate_hz,
                rr_enable_smoothing=True,
                use_pure_python=use_pure_python,
            )
        )

        self._lock = threading.Lock()
        self._tx_lock = threading.Lock()
        self._running = False
        self._reader_thread: threading.Thread | None = None
        self._inference_thread: threading.Thread | None = None
        self._serial_conn: Any = None

        self._ir_buffer: deque[float] = deque(maxlen=self._window_samples)
        self._red_buffer: deque[float] = deque(maxlen=self._window_samples)
        self._ts_buffer: deque[int] = deque(maxlen=self._window_samples)
        self._oximetry = OximetryWindowEstimator(
            sample_rate_hz=self._sample_rate_hz,
            window_seconds=10.0,
        )
        self._waveform_queue: deque[float] = deque(maxlen=max(200, int(round(self._sample_rate_hz * 10.0))))
        self._red_normalizer = _StreamingPPGBandpassNormalizer(
            sample_rate_hz=self._sample_rate_hz,
            lowcut_hz=0.5,
            highcut_hz=8.0,
            invert_polarity=True,
        )
        self._ir_normalizer = _StreamingPPGBandpassNormalizer(
            sample_rate_hz=self._sample_rate_hz,
            lowcut_hz=0.5,
            highcut_hz=8.0,
            invert_polarity=True,
        )
        self._filtered_ir_normalizer = _StreamingPPGBandpassNormalizer(
            sample_rate_hz=self._sample_rate_hz,
            lowcut_hz=0.5,
            highcut_hz=6.0,
            invert_polarity=True,
        )
        self._ppg_channel: str = "Filtered IR"
        self._alarm_thresholds = AlarmThresholds()

        # UART TX ACK synchronization state
        self._ack_event: threading.Event | None = None
        self._ack_expected_cmd: str | None = None
        self._ack_response: tuple[bool, str] | None = None
        self._last_ack_summary: str = "None"

        # On-connect hardware sync configuration (pushed on first valid packet after connect)
        self._hw_sync_pending: bool = False
        self._sync_sensor_mode: str = "auto"
        self._sync_led_red_pa: int = 36
        self._sync_led_ir_pa: int = 36
        self._sync_ir_threshold: int = 20000
        self._has_hw_sync_config: bool = False

        # Extended diagnostics state
        self._esp32_uptime_s: int = 0
        self._queue_drops: int = 0
        self._uart_packet_drops: int = 0
        self._sample_rx_count: int = 0
        self._telemetry_rx_count: int = 0
        self._malformed_json_count: int = 0
        self._uart_reconnect_count: int = 0
        self._esp32_reboot_count: int = 0
        self._last_reboot_detected_mono: float = -10.0
        self._sensor_switch_count: int = 0
        self._last_valid_source: str = ""
        self._ina219_ok: bool | None = None
        self._i2c0_errors: int = 0
        self._i2c1_errors: int = 0
        self._i2c0_recoveries: int = 0
        self._i2c1_recoveries: int = 0
        self._fifo_overflows: int = 0
        self._brownout_resets: int = 0
        self._esp32_free_heap_bytes: int = 0
        self._max_packet_gap_ms: float = 0.0
        self._prev_sample_mono: float | None = None
        self._recent_sample_times: deque[float] = deque(maxlen=400)
        self._drop_events: deque[tuple[int, int]] = deque()
        self._last_sample_seq: int | None = None
        self._last_sample_ts_ms: int | None = None
        self._last_sample_packet_time: float | None = None
        self._clip_present: bool = False
        self._onboard_present: bool = False
        self._raw_red: int = 0
        self._raw_ir: int = 0
        self._battery_current_ma: float = 0.0
        self._sqi_status: str = "--"
        self._sqi_score: float = 0.0
        self._last_inference_ms: float = 0.0
        self._reset_interval_accum_locked()

        self._started_at: float | None = None
        self._last_packet_time: float | None = None
        self._uart_state = ConnectionState.DISCONNECTED
        self._esp32_state = ConnectionState.DISCONNECTED
        self._sensor_state = SensorState.CALIBRATING
        self._cloud_state = CloudState.OFFLINE
        self._battery_percent = 0
        self._battery_voltage = 0.0
        self._is_charging = False
        self._active_source = "none"
        self._status_message = "Waiting for ESP32-S3 UART"
        self._finger_off_streak = 0
        self._finger_off_threshold = max(1, int(round(self._sample_rate_hz * 0.25)))  # >250ms

        self._latest_vitals = self._empty_vitals()

    @staticmethod
    def _empty_vitals() -> VitalSnapshot:
        return VitalSnapshot(
            prv_rmssd_ms=None,
            rr_brpm=None,
            pi_percent=None,
            spo2_percent=None,
            bp_sys_mmhg=None,
            bp_dia_mmhg=None,
            bpm=None,
            alarms={key: AlarmLevel.NORMAL for key in VITAL_ALARM_KEYS},
            timestamp=datetime.now(),
        )

    def start(self) -> None:
        """Start background UART reader and physiological inference threads."""
        with self._lock:
            if self._running:
                return
            self._running = True
            self._started_at = time.monotonic()
            self._uart_state = ConnectionState.RECONNECTING
            self._esp32_state = ConnectionState.RECONNECTING
            self._status_message = f"Connecting to {self._port}"

        self._reader_thread = threading.Thread(
            target=self._reader_loop,
            name="vitalsense5-uart-reader",
            daemon=True,
        )
        self._inference_thread = threading.Thread(
            target=self._inference_loop,
            name="vitalsense5-pipeline-worker",
            daemon=True,
        )
        self._reader_thread.start()
        self._inference_thread.start()

    def stop(self) -> None:
        """Stop background threads and close the serial port."""
        with self._lock:
            self._running = False
            self._started_at = None
            conn = self._serial_conn
            self._serial_conn = None
            ack_event = self._ack_event
            if ack_event is not None:
                self._ack_response = (False, "UART stopped")
                ack_event.set()

        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

        if self._reader_thread is not None and self._reader_thread.is_alive():
            self._reader_thread.join(timeout=1.5)
        if self._inference_thread is not None and self._inference_thread.is_alive():
            self._inference_thread.join(timeout=1.5)

    def _open_serial(self) -> Any:
        if self._serial_factory is not None:
            return self._serial_factory(self._port, self._baudrate, timeout=0.5)
        import serial  # type: ignore[import-untyped]

        return serial.Serial(self._port, self._baudrate, timeout=0.5)

    def _reader_loop(self) -> None:
        while self._running:
            conn = None
            try:
                conn = self._open_serial()
                with self._lock:
                    if not self._running:
                        try:
                            conn.close()
                        except Exception:
                            pass
                        break
                    self._serial_conn = conn
                    self._hw_sync_pending = self._has_hw_sync_config
                    self._status_message = f"Listening on {self._port}"
                if hasattr(conn, "reset_input_buffer"):
                    conn.reset_input_buffer()

                while self._running:
                    raw_line = conn.readline()
                    if not raw_line:
                        continue
                    if isinstance(raw_line, (bytes, bytearray)):
                        line = raw_line.decode("utf-8", errors="ignore").strip()
                    else:
                        line = str(raw_line).strip()
                    if line:
                        self.ingest_ndjson_line(line)
            except Exception as exc:
                logger.warning("SerialVitalAdapter read error on %s: %s", self._port, exc)
                with self._lock:
                    self._serial_conn = None
                    self._uart_reconnect_count += 1
                    self._uart_state = ConnectionState.RECONNECTING
                    self._esp32_state = ConnectionState.RECONNECTING
                    self._status_message = f"UART reconnecting ({self._port})"
                    self._ir_buffer.clear()
                    self._red_buffer.clear()
                    self._ts_buffer.clear()
                    self._pipeline.reset()
                    self._reset_cadence_timers()
                    self._latest_vitals = self._empty_vitals()
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                time.sleep(0.5)

    def _reset_cadence_timers(self) -> None:
        self._last_prv_run = 0.0
        self._last_rr_run = 0.0
        self._last_bp_run = 0.0
        self._last_oximetry_run = 0.0

    def _due_outputs(self, now: float) -> tuple[bool, bool, bool, bool]:
        due_prv = (self._last_prv_run == 0.0) or (now - self._last_prv_run >= self._prv_interval_s)
        due_rr = (self._last_rr_run == 0.0) or (now - self._last_rr_run >= self._rr_interval_s)
        due_bp = (self._last_bp_run == 0.0) or (now - self._last_bp_run >= self._bp_interval_s)
        due_ox = (self._last_oximetry_run == 0.0) or (now - self._last_oximetry_run >= self._oximetry_interval_s)
        return due_prv, due_rr, due_bp, due_ox

    def _inference_loop(self) -> None:
        try:
            self._pipeline.warmup()
        except Exception as exc:
            logger.warning("PPGEdgePipeline warmup failed: %s", exc)

        while self._running:
            now = time.monotonic()
            with self._lock:
                buf_len = len(self._ir_buffer)
                cal_samples = self._calibration_samples
                elapsed_s = (
                    (self._ts_buffer[-1] - self._ts_buffer[0]) / 1000.0
                    if len(self._ts_buffer) >= 2 and self._ts_buffer[-1] > self._ts_buffer[0]
                    else 0.0
                )
                due_prv, due_rr, due_bp, due_ox = self._due_outputs(now)

            if buf_len >= cal_samples or (elapsed_s >= self._calibration_seconds and buf_len >= 100):
                if due_prv or due_rr or due_bp or due_ox:
                    try:
                        self.run_inference_once(
                            run_prv=due_prv,
                            run_rr=due_rr,
                            run_bp=due_bp,
                            run_oximetry=due_ox,
                        )
                    except Exception as exc:
                        logger.warning("SerialVitalAdapter inference error: %s", exc)
            time.sleep(0.25)

    def run_inference_once(
        self,
        *,
        run_prv: bool = True,
        run_rr: bool = True,
        run_bp: bool = True,
        run_oximetry: bool = True,
    ) -> bool:
        """Execute one scheduled PPGEdgePipeline + Oximetry cycle after full calibration."""
        now_mono = time.monotonic()
        with self._lock:
            if self._sensor_state == SensorState.FINGER_OFF:
                return False
            buf_len = len(self._ir_buffer)
            if buf_len < 100:
                return False
            ir_arr = np.array(self._ir_buffer, dtype=np.float64)
            red_arr = np.array(self._red_buffer, dtype=np.float64)
            ts_arr = np.array(self._ts_buffer, dtype=np.int64)
            actual_fs = estimate_effective_sample_rate(ts_arr, nominal_fs=self._sample_rate_hz)
            elapsed_s = (
                float(ts_arr[-1] - ts_arr[0]) / 1000.0
                if ts_arr.size >= 2 and ts_arr[-1] > ts_arr[0]
                else (buf_len / actual_fs)
            )
            cal_target_s = min(self._window_seconds, self._calibration_seconds)
            is_calibrated = (
                buf_len >= self._calibration_samples
                or (elapsed_s >= cal_target_s and buf_len >= int(round(cal_target_s * actual_fs * 0.90)))
            )
            if not is_calibrated:
                # Hold ALL vitals blank in CALIBRATING state until the full buffer is ready.
                return False
            cutoff_sample = self._sample_rx_count - min(buf_len, self._window_samples)
            while self._drop_events and self._drop_events[0][0] <= cutoff_sample:
                self._drop_events.popleft()
            window_drops = sum(missed for _, missed in self._drop_events)

        if run_prv:
            self._last_prv_run = now_mono
        if run_rr:
            self._last_rr_run = now_mono
        if run_bp:
            self._last_bp_run = now_mono
        if run_oximetry:
            self._last_oximetry_run = now_mono

        pi_pct: float | None = None
        spo2_pct: float | None = None
        if run_oximetry:
            ox_min_samples = max(1, int(round(actual_fs * 10.0)))
            if buf_len >= ox_min_samples and red_arr.size == ir_arr.size:
                pi_pct, spo2_pct = self._oximetry.estimate_window(ir_arr, red_arr, ts_arr, fs=actual_fs)

        # Guard against excessive UART packet discontinuities in the active window (>5% missing)
        max_allowed_drops = max(10, int(round(min(buf_len, self._window_samples) * 0.05)))
        if window_drops > max_allowed_drops:
            logger.warning(
                "Skipping PPG inference window due to excessive UART packet drops (%d > %d)",
                window_drops,
                max_allowed_drops,
            )
            with self._lock:
                self._sqi_status = f"UART_PACKET_LOSS ({window_drops} dropped)"
                if self._sensor_state != SensorState.FINGER_OFF:
                    self._sensor_state = SensorState.POOR_SIGNAL
            return True

        if run_prv or run_rr or run_bp:
            demographics = self._read_active_demographics()
            if run_prv and run_rr and run_bp:
                result = self._pipeline.process_window(
                    ir_arr,
                    fs=actual_fs,
                    demographics=demographics,
                )
            else:
                result = self._pipeline.process_window(
                    ir_arr,
                    fs=actual_fs,
                    demographics=demographics,
                    run_bp=run_bp,
                    run_prv=run_prv,
                    run_rr=run_rr,
                )
            if run_rr:
                rr_info = result.get("rr", {})
                if isinstance(rr_info, dict):
                    logger.info(
                        "RR diag: fs=%.2fHz n=%d rr=%.2f conf=%.3f geo=%s rivs=%s status=%s",
                        actual_fs,
                        buf_len,
                        float(rr_info.get("rr_bpm", 0.0) or 0.0),
                        float(rr_info.get("confidence", 0.0) or 0.0),
                        rr_info.get("f_geo_bpm"),
                        rr_info.get("riv_estimates_bpm"),
                        rr_info.get("status", "--"),
                    )
        else:
            result = {"is_valid": False, "sqi": {}, "rr": {}, "prv": {}, "bp": {}}

        self._apply_pipeline_result(
            result,
            pi_percent=pi_pct,
            spo2_percent=spo2_pct,
            update_prv=run_prv,
            update_rr=run_rr,
            update_bp=run_bp,
            update_oximetry=run_oximetry,
        )
        return True

    def _run_fast_warmup_vitals(
        self,
        ir_short: np.ndarray,
        *,
        fs: float | None = None,
        pi_percent: float | None = None,
        spo2_percent: float | None = None,
    ) -> None:
        """Compute fast HR (BPM) and 10s PI/SpO2 during the 5s..60s warm-up window."""
        eff_fs = float(fs) if fs is not None and fs > 0.0 else self._sample_rate_hz
        try:
            bpm = estimate_fast_warmup_bpm(ir_short, fs=eff_fs)
        except Exception:
            bpm = None

        if bpm is None and pi_percent is None and spo2_percent is None:
            return

        with self._lock:
            if self._sensor_state == SensorState.FINGER_OFF:
                return
            prev = self._latest_vitals
            next_bpm = bpm if bpm is not None else prev.bpm
            alarms = compute_vital_alarms(
                prv_rmssd_ms=prev.prv_rmssd_ms,
                rr_brpm=prev.rr_brpm,
                pi_percent=pi_percent,
                spo2_percent=spo2_percent,
                bp_sys_mmhg=prev.bp_sys_mmhg,
                bp_dia_mmhg=prev.bp_dia_mmhg,
                thresholds=self._alarm_thresholds,
            )
            self._latest_vitals = VitalSnapshot(
                prv_rmssd_ms=prev.prv_rmssd_ms,
                prv_mean_ms=prev.prv_mean_ms,
                prv_sdnn_ms=prev.prv_sdnn_ms,
                prv_pnn50_pct=prev.prv_pnn50_pct,
                prv_lf_ms2=prev.prv_lf_ms2,
                prv_hf_ms2=prev.prv_hf_ms2,
                prv_lf_hf_ratio=prev.prv_lf_hf_ratio,
                rr_brpm=prev.rr_brpm,
                pi_percent=pi_percent,
                spo2_percent=spo2_percent,
                bp_sys_mmhg=prev.bp_sys_mmhg,
                bp_dia_mmhg=prev.bp_dia_mmhg,
                bpm=next_bpm,
                alarms=alarms,
                timestamp=datetime.now(),
            )

    def _read_active_demographics(self) -> dict[str, float] | None:
        if self._patient_store is None:
            return None
        try:
            patient = self._patient_store.get_active_patient()
        except Exception as exc:
            logger.warning("Failed to fetch active patient demographics: %s", exc)
            return None
        return patient_record_to_demographics(patient)

    def _apply_pipeline_result(
        self,
        result: dict[str, Any],
        *,
        pi_percent: float | None = None,
        spo2_percent: float | None = None,
        update_prv: bool = True,
        update_rr: bool = True,
        update_bp: bool = True,
        update_oximetry: bool = True,
    ) -> None:
        with self._lock:
            if update_prv or update_rr or update_bp:
                sqi_dict = result.get("sqi", {})
                if isinstance(sqi_dict, dict) and sqi_dict:
                    self._sqi_status = str(sqi_dict.get("status", "--"))
                    rel_pow = float(sqi_dict.get("relative_power", 0.0))
                    self._sqi_score = rel_pow if math.isfinite(rel_pow) else 0.0
                lat_ms = float(result.get("total_latency_ms", 0.0))
                if math.isfinite(lat_ms):
                    self._last_inference_ms = lat_ms

            if self._sensor_state == SensorState.FINGER_OFF:
                return

            status = str(result.get("status", ""))
            if (update_prv or update_rr or update_bp) and "SQI_REJECTED" in status:
                self._sensor_state = SensorState.POOR_SIGNAL
                return

            prev = self._latest_vitals
            rr_dict = result.get("rr", {})
            prv_dict = result.get("prv", {})
            bp_dict = result.get("bp", {})

            def _prv_float(key: str, digits: int = 1) -> float | None:
                if not prv_dict.get("is_valid"):
                    return None
                raw_v = prv_dict.get(key)
                if raw_v is None:
                    return None
                val = float(raw_v)
                return round(val, digits) if math.isfinite(val) else None

            if update_prv:
                prv_rmssd = _prv_float("rmssd", 1)
                prv_mean = _prv_float("mean_ppi", 1)
                prv_sdnn = _prv_float("sdppi", 1)
                prv_pnn50 = _prv_float("pppi50", 1)
                prv_lf = _prv_float("lf", 1)
                prv_hf = _prv_float("hf", 1)
                prv_lf_hf = _prv_float("lf_hf_ratio", 2)
                mean_ppi = float(prv_dict.get("mean_ppi", 0.0)) if prv_dict.get("is_valid") else 0.0
                bpm = int(round(60000.0 / mean_ppi)) if mean_ppi > 0.0 and math.isfinite(mean_ppi) else None
            else:
                prv_rmssd = prev.prv_rmssd_ms
                prv_mean = prev.prv_mean_ms
                prv_sdnn = prev.prv_sdnn_ms
                prv_pnn50 = prev.prv_pnn50_pct
                prv_lf = prev.prv_lf_ms2
                prv_hf = prev.prv_hf_ms2
                prv_lf_hf = prev.prv_lf_hf_ratio
                bpm = prev.bpm

            if update_rr:
                rr_brpm = (
                    round(float(rr_dict["rr_bpm"]), 1)
                    if rr_dict.get("is_valid") and math.isfinite(float(rr_dict.get("rr_bpm", 0.0)))
                    else None
                )
            else:
                rr_brpm = prev.rr_brpm

            if update_bp:
                bp_sys = (
                    int(round(float(bp_dict["sbp_mmHg"])))
                    if bp_dict.get("is_valid") and math.isfinite(float(bp_dict.get("sbp_mmHg", 0.0)))
                    else None
                )
                bp_dia = (
                    int(round(float(bp_dict["dbp_mmHg"])))
                    if bp_dict.get("is_valid") and math.isfinite(float(bp_dict.get("dbp_mmHg", 0.0)))
                    else None
                )
            else:
                bp_sys = prev.bp_sys_mmhg
                bp_dia = prev.bp_dia_mmhg

            next_pi = pi_percent if update_oximetry else prev.pi_percent
            next_spo2 = spo2_percent if update_oximetry else prev.spo2_percent

            any_valid = any(
                v is not None
                for v in (prv_rmssd, rr_brpm, next_pi, next_spo2, bp_sys, bp_dia, bpm)
            )
            if not any_valid and not result.get("is_valid", False):
                return

            self._sensor_state = SensorState.OK

            alarms = compute_vital_alarms(
                prv_rmssd_ms=prv_rmssd,
                rr_brpm=rr_brpm,
                pi_percent=next_pi,
                spo2_percent=next_spo2,
                bp_sys_mmhg=bp_sys,
                bp_dia_mmhg=bp_dia,
                thresholds=self._alarm_thresholds,
            )
            self._latest_vitals = VitalSnapshot(
                prv_rmssd_ms=prv_rmssd,
                prv_mean_ms=prv_mean,
                prv_sdnn_ms=prv_sdnn,
                prv_pnn50_pct=prv_pnn50,
                prv_lf_ms2=prv_lf,
                prv_hf_ms2=prv_hf,
                prv_lf_hf_ratio=prv_lf_hf,
                rr_brpm=rr_brpm,
                pi_percent=next_pi,
                spo2_percent=next_spo2,
                bp_sys_mmhg=bp_sys,
                bp_dia_mmhg=bp_dia,
                bpm=bpm,
                alarms=alarms,
                timestamp=datetime.now(),
            )

    def ingest_ndjson_line(self, line: str) -> None:
        """Parse and apply one NDJSON packet from ESP32-S3 UART1."""
        try:
            msg = json.loads(line)
        except (json.JSONDecodeError, TypeError, ValueError):
            with self._lock:
                self._malformed_json_count += 1
                self._win_malformed_json += 1
            return
        if not isinstance(msg, dict):
            with self._lock:
                self._malformed_json_count += 1
                self._win_malformed_json += 1
            return

        pkt_type = msg.get("type")
        now = time.monotonic()
        trigger_hw_sync = False

        with self._lock:
            self._last_packet_time = now
            self._uart_state = ConnectionState.CONNECTED
            self._esp32_state = ConnectionState.CONNECTED

            if pkt_type == "s":
                self._handle_sample_packet(msg, now=now)
            elif pkt_type == "t":
                self._handle_telemetry_packet(msg, now=now)
            elif pkt_type in ("ack", "err"):
                self._handle_ack_or_err_packet(msg)

            if (
                self._hw_sync_pending
                and self._serial_conn is not None
                and pkt_type in ("s", "t")
            ):
                self._hw_sync_pending = False
                trigger_hw_sync = True

        if trigger_hw_sync:
            threading.Thread(
                target=self._push_persisted_hardware_sync,
                name="vitalsense5-hw-sync",
                daemon=True,
            ).start()

    def _handle_ack_or_err_packet(self, msg: dict[str, Any]) -> None:
        pkt_type = str(msg.get("type", ""))
        cmd_name = str(msg.get("cmd", "unknown"))
        ok = pkt_type == "ack" and int(msg.get("ok", 1)) == 1
        if ok:
            summary = f"ACK {cmd_name} (ok=1)"
        else:
            err_detail = str(msg.get("err", "error"))
            summary = f"ERR {cmd_name}: {err_detail}"
        self._last_ack_summary = summary

        if self._ack_event is not None and (
            self._ack_expected_cmd is None
            or cmd_name == self._ack_expected_cmd
            or cmd_name == "unknown"
        ):
            self._ack_response = (ok, summary)
            self._ack_event.set()

    def _reset_interval_accum_locked(self) -> None:
        self._win_sample_count: int = 0
        self._win_red_sum: float = 0.0
        self._win_red_sum_sq: float = 0.0
        self._win_red_min: float | None = None
        self._win_red_max: float | None = None
        self._win_ir_sum: float = 0.0
        self._win_ir_sum_sq: float = 0.0
        self._win_ir_min: float | None = None
        self._win_ir_max: float | None = None
        self._win_finger_on_count: int = 0
        self._win_saturated_count: int = 0
        self._win_zero_count: int = 0
        self._win_malformed_json: int = 0
        self._win_uart_drops: int = 0
        self._win_max_gap_ms: float = 0.0
        self._win_first_mono: float | None = None
        self._win_last_mono: float | None = None
        self._win_first_ts_ms: int | None = None
        self._win_last_ts_ms: int | None = None

    def _record_source_transition_locked(self, src: str) -> None:
        if not src or src == "none":
            return
        if self._last_valid_source and self._last_valid_source != src:
            self._sensor_switch_count += 1
        self._last_valid_source = src

    def _handle_sample_packet(self, msg: dict[str, Any], *, now: float | None = None) -> None:
        try:
            raw_r = float(msg["r"])
            raw_ir = float(msg["ir"])
        except (KeyError, TypeError, ValueError):
            return
        if not (math.isfinite(raw_r) and math.isfinite(raw_ir)):
            return

        now_mono = time.monotonic() if now is None else now
        if self._prev_sample_mono is not None:
            gap_ms = max(0.0, (now_mono - self._prev_sample_mono) * 1000.0)
            if gap_ms > self._max_packet_gap_ms:
                self._max_packet_gap_ms = gap_ms
            if gap_ms > self._win_max_gap_ms:
                self._win_max_gap_ms = gap_ms
        self._prev_sample_mono = now_mono
        self._recent_sample_times.append(now_mono)
        self._last_sample_packet_time = now_mono
        self._raw_red = int(round(raw_r))
        self._raw_ir = int(round(raw_ir))

        self._sample_rx_count += 1
        # Monitor seq & ts for dropped UART sample packets and MCU reboot
        if "seq" in msg:
            try:
                seq = int(msg["seq"]) & 0xFFFFFFFF
                if self._last_sample_seq is not None:
                    if (
                        self._last_sample_seq > 100
                        and seq < 50
                        and (now_mono - self._last_reboot_detected_mono) > 2.0
                    ):
                        self._esp32_reboot_count += 1
                        self._last_reboot_detected_mono = now_mono
                    else:
                        delta = (seq - self._last_sample_seq) & 0xFFFFFFFF
                        if 1 < delta < 0x80000000:
                            missed = delta - 1
                            self._uart_packet_drops += missed
                            self._win_uart_drops += missed
                            self._drop_events.append((self._sample_rx_count, missed))
                            cutoff = self._sample_rx_count - self._window_samples
                            while self._drop_events and self._drop_events[0][0] <= cutoff:
                                self._drop_events.popleft()
                self._last_sample_seq = seq
            except (TypeError, ValueError):
                pass
        ts_val = int(round(self._sample_rx_count * 1000.0 / self._sample_rate_hz))
        if "ts" in msg:
            try:
                ts_val = int(msg["ts"])
                self._last_sample_ts_ms = ts_val
            except (TypeError, ValueError):
                pass

        # Accumulate per-interval raw sensor integrity stats
        self._win_sample_count += 1
        self._win_red_sum += raw_r
        self._win_red_sum_sq += raw_r * raw_r
        if self._win_red_min is None or raw_r < self._win_red_min:
            self._win_red_min = raw_r
        if self._win_red_max is None or raw_r > self._win_red_max:
            self._win_red_max = raw_r
        self._win_ir_sum += raw_ir
        self._win_ir_sum_sq += raw_ir * raw_ir
        if self._win_ir_min is None or raw_ir < self._win_ir_min:
            self._win_ir_min = raw_ir
        if self._win_ir_max is None or raw_ir > self._win_ir_max:
            self._win_ir_max = raw_ir
        if raw_r >= 260000.0 or raw_ir >= 260000.0:
            self._win_saturated_count += 1
        if raw_r <= 0.0 or raw_ir <= 0.0:
            self._win_zero_count += 1
        if self._win_first_mono is None:
            self._win_first_mono = now_mono
            self._win_first_ts_ms = ts_val
        self._win_last_mono = now_mono
        self._win_last_ts_ms = ts_val

        src = msg.get("src")
        if isinstance(src, str) and src:
            self._record_source_transition_locked(src)
            self._active_source = src
            self._status_message = f"Connected ({src})"

        try:
            finger_raw = msg.get("f", 1)
            finger = 1 if finger_raw is None else int(finger_raw)
        except (TypeError, ValueError):
            finger = 1
        if finger != 0:
            self._win_finger_on_count += 1
        if finger == 0:
            self._finger_off_streak += 1
            if self._finger_off_streak >= self._finger_off_threshold:
                self._set_finger_off_locked()
            return

        self._finger_off_streak = 0
        if self._sensor_state == SensorState.FINGER_OFF:
            self._sensor_state = SensorState.CALIBRATING

        self._ir_buffer.append(raw_ir)
        self._red_buffer.append(raw_r)
        self._ts_buffer.append(ts_val)
        # Only normalize the actively plotted channel (O(1) hot path)
        if self._ppg_channel == "IR (AC)":
            self._waveform_queue.append(self._ir_normalizer.push(raw_ir))
        elif self._ppg_channel == "Filtered IR":
            self._waveform_queue.append(self._filtered_ir_normalizer.push(raw_ir))
        else:
            self._waveform_queue.append(self._red_normalizer.push(raw_r))

    def _handle_telemetry_packet(self, msg: dict[str, Any], *, now: float | None = None) -> None:
        self._telemetry_rx_count += 1
        cur_mono = time.monotonic() if now is None else now
        if "v" in msg:
            try:
                v = float(msg["v"])
                if math.isfinite(v):
                    self._battery_voltage = v
            except (TypeError, ValueError):
                pass
        if "i" in msg:
            try:
                curr = float(msg["i"])
                if math.isfinite(curr):
                    self._battery_current_ma = curr
            except (TypeError, ValueError):
                pass
        if "up" in msg:
            try:
                new_up = max(0, int(msg["up"]))
                if (
                    self._esp32_uptime_s > 5
                    and new_up < self._esp32_uptime_s
                    and (cur_mono - self._last_reboot_detected_mono) > 2.0
                ):
                    self._esp32_reboot_count += 1
                    self._last_reboot_detected_mono = cur_mono
                self._esp32_uptime_s = new_up
            except (TypeError, ValueError):
                pass
        if "drp" in msg:
            try:
                self._queue_drops = max(0, int(msg["drp"]))
            except (TypeError, ValueError):
                pass
        if "ina" in msg:
            try:
                self._ina219_ok = bool(int(msg["ina"]))
            except (TypeError, ValueError):
                pass
        if "i2c0e" in msg:
            try:
                self._i2c0_errors = max(0, int(msg["i2c0e"]))
            except (TypeError, ValueError):
                pass
        if "i2c1e" in msg:
            try:
                self._i2c1_errors = max(0, int(msg["i2c1e"]))
            except (TypeError, ValueError):
                pass
        if "i2c0r" in msg:
            try:
                self._i2c0_recoveries = max(0, int(msg["i2c0r"]))
            except (TypeError, ValueError):
                pass
        if "i2c1r" in msg:
            try:
                self._i2c1_recoveries = max(0, int(msg["i2c1r"]))
            except (TypeError, ValueError):
                pass
        if "ovf" in msg:
            try:
                self._fifo_overflows = max(0, int(msg["ovf"]))
            except (TypeError, ValueError):
                pass
        if "brn" in msg:
            try:
                self._brownout_resets = max(0, int(msg["brn"]))
            except (TypeError, ValueError):
                pass
        if "heap" in msg:
            try:
                self._esp32_free_heap_bytes = max(0, int(msg["heap"]))
            except (TypeError, ValueError):
                pass
        if "clip" in msg:
            try:
                self._clip_present = bool(int(msg["clip"]))
            except (TypeError, ValueError):
                pass
        if "ob" in msg:
            try:
                self._onboard_present = bool(int(msg["ob"]))
            except (TypeError, ValueError):
                pass
        if "soc" in msg:
            try:
                self._battery_percent = max(0, min(100, int(msg["soc"])))
            except (TypeError, ValueError):
                pass
        if "chg" in msg:
            try:
                self._is_charging = bool(int(msg["chg"]))
            except (TypeError, ValueError):
                pass
        src = msg.get("src")
        if isinstance(src, str) and src:
            self._record_source_transition_locked(src)
            self._active_source = src
            self._status_message = "No active sensor" if src == "none" else f"Connected ({src})"

        if "f" in msg:
            try:
                if int(msg["f"]) == 0:
                    # Do not let a single 1 Hz telemetry f=0 bypass the 250 ms debounce
                    # while 200 Hz sample packets ("type":"s") are actively streaming.
                    cur_ts = time.monotonic() if now is None else now
                    sample_stream_active = (
                        self._last_sample_packet_time is not None
                        and (cur_ts - self._last_sample_packet_time) < 0.5
                    )
                    if not sample_stream_active:
                        self._set_finger_off_locked()
                elif self._sensor_state == SensorState.FINGER_OFF:
                    self._finger_off_streak = 0
                    self._sensor_state = SensorState.CALIBRATING
            except (TypeError, ValueError):
                pass

    def _set_finger_off_locked(self) -> None:
        self._sensor_state = SensorState.FINGER_OFF
        self._ir_buffer.clear()
        self._red_buffer.clear()
        self._ts_buffer.clear()
        self._waveform_queue.clear()
        self._red_normalizer.reset()
        self._ir_normalizer.reset()
        self._filtered_ir_normalizer.reset()
        self._drop_events.clear()
        self._pipeline.reset()
        self._latest_vitals = self._empty_vitals()

    def _is_heartbeat_timed_out_locked(self) -> bool:
        if self._last_packet_time is None:
            if self._running and self._started_at is not None:
                return (time.monotonic() - self._started_at) > self._startup_grace_s
            return False
        return (time.monotonic() - self._last_packet_time) > self._heartbeat_timeout_s

    def latest_vitals(self) -> VitalSnapshot:
        with self._lock:
            if (
                self._is_heartbeat_timed_out_locked()
                or self._uart_state == ConnectionState.DISCONNECTED
                or self._sensor_state == SensorState.FINGER_OFF
            ):
                return self._empty_vitals()
            return self._latest_vitals

    def pop_waveform_samples(self) -> WaveformBatch:
        with self._lock:
            if (
                self._is_heartbeat_timed_out_locked()
                or self._sensor_state == SensorState.FINGER_OFF
                or not self._waveform_queue
            ):
                return WaveformBatch(
                    samples=[],
                    sample_rate_hz=self._sample_rate_hz,
                    timestamp=datetime.now(),
                )
            samples = list(self._waveform_queue)
            self._waveform_queue.clear()
            return WaveformBatch(
                samples=samples,
                sample_rate_hz=self._sample_rate_hz,
                timestamp=datetime.now(),
            )

    def device_status(self) -> DeviceStatus:
        with self._lock:
            uart_state = self._uart_state
            esp32_state = self._esp32_state
            status_msg = self._status_message
            sensor_source = self._active_source
            if self._is_heartbeat_timed_out_locked():
                uart_state = ConnectionState.DISCONNECTED
                esp32_state = ConnectionState.DISCONNECTED
                sensor_source = "none"
                status_msg = "UART / ESP32 heartbeat timeout"
            elif (
                self._sensor_state == SensorState.CALIBRATING
                and uart_state == ConnectionState.CONNECTED
                and len(self._ir_buffer) > 0
                and len(self._ir_buffer) < self._calibration_samples
            ):
                elapsed_s = int(len(self._ir_buffer) / self._sample_rate_hz)
                total_s = int(round(self._calibration_samples / self._sample_rate_hz))
                status_msg = f"Calibrating: {elapsed_s}s / {total_s}s"

            return DeviceStatus(
                uart_state=uart_state,
                esp32_state=esp32_state,
                sensor_state=self._sensor_state,
                cloud_state=self._cloud_state,
                battery_percent=self._battery_percent,
                battery_voltage=self._battery_voltage,
                is_charging=self._is_charging,
                recording_active=False,
                recording_elapsed_s=0,
                sensor_source=sensor_source,
                status_message=status_msg,
            )

    # ------------------------------------------------------------------
    # HardwareCommandPort & UART1 TX Command Protocol
    # ------------------------------------------------------------------

    def configure_hardware_sync(
        self,
        *,
        sensor_mode: str,
        led_red_pa: int,
        led_ir_pa: int,
        ir_threshold: int,
    ) -> None:
        """Store persisted hardware settings to auto-sync whenever UART connects."""
        wire_mode = _SENSOR_MODE_WIRE_MAP.get(sensor_mode.strip().lower(), "auto")
        with self._lock:
            self._sync_sensor_mode = wire_mode
            self._sync_led_red_pa = max(0, min(255, int(led_red_pa)))
            self._sync_led_ir_pa = max(0, min(255, int(led_ir_pa)))
            self._sync_ir_threshold = max(10000, min(200000, int(ir_threshold)))
            self._has_hw_sync_config = True

    def _push_persisted_hardware_sync(self) -> None:
        with self._lock:
            mode = self._sync_sensor_mode
            red = self._sync_led_red_pa
            ir = self._sync_led_ir_pa
            thresh = self._sync_ir_threshold
        self.send_sensor_mode(mode)
        self.send_led_current(red, ir)
        self.send_ir_threshold(thresh)

    def send_command(
        self,
        payload: dict[str, Any],
        *,
        timeout_s: float = 0.5,
    ) -> tuple[bool, str]:
        """Thread-safely transmit one NDJSON command to ESP32-S3 and wait for ACK/ERR."""
        cmd_name = str(payload.get("cmd", "unknown"))
        wire_bytes = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")

        with self._tx_lock:
            with self._lock:
                conn = self._serial_conn
                if conn is None:
                    self._last_ack_summary = f"ERR {cmd_name}: UART not connected"
                    return False, "UART not connected"
                ack_event = threading.Event()
                self._ack_event = ack_event
                self._ack_expected_cmd = cmd_name
                self._ack_response = None

            try:
                conn.write(wire_bytes)
                if hasattr(conn, "flush"):
                    conn.flush()
            except Exception as exc:
                with self._lock:
                    self._ack_event = None
                    self._ack_expected_cmd = None
                    self._last_ack_summary = f"ERR {cmd_name}: {exc}"
                return False, f"UART write error: {exc}"

            signaled = ack_event.wait(timeout=max(0.05, float(timeout_s)))
            with self._lock:
                resp = self._ack_response
                self._ack_event = None
                self._ack_expected_cmd = None
                self._ack_response = None
                if signaled and resp is not None:
                    return resp
                self._last_ack_summary = f"ERR {cmd_name}: ACK timeout"
                return False, f"ACK timeout for {cmd_name}"

    def send_sensor_mode(self, mode: str) -> tuple[bool, str]:
        wire_mode = _SENSOR_MODE_WIRE_MAP.get(str(mode).strip().lower())
        if wire_mode is None:
            return False, f"Invalid sensor mode: {mode!r}"
        with self._lock:
            self._sync_sensor_mode = wire_mode
            self._has_hw_sync_config = True
        return self.send_command({"cmd": "set_sensor_mode", "mode": wire_mode})

    def send_led_current(self, red_pa: int, ir_pa: int) -> tuple[bool, str]:
        if red_pa < 0 or red_pa > 255 or ir_pa < 0 or ir_pa > 255:
            return False, "LED PA out of range (0-255)"
        with self._lock:
            self._sync_led_red_pa = int(red_pa)
            self._sync_led_ir_pa = int(ir_pa)
            self._has_hw_sync_config = True
        return self.send_command(
            {"cmd": "set_led_current", "red": int(red_pa), "ir": int(ir_pa)}
        )

    def send_ir_threshold(self, threshold: int) -> tuple[bool, str]:
        if threshold < 10000 or threshold > 200000:
            return False, "IR threshold out of range (10000-200000)"
        with self._lock:
            self._sync_ir_threshold = int(threshold)
            self._has_hw_sync_config = True
        return self.send_command(
            {"cmd": "set_ir_threshold", "threshold": int(threshold)}
        )

    def send_reset_sensor(self) -> tuple[bool, str]:
        ok, msg = self.send_command({"cmd": "reset_sensor"})
        with self._lock:
            self._ir_buffer.clear()
            self._red_buffer.clear()
            self._ts_buffer.clear()
            self._waveform_queue.clear()
            self._red_normalizer.reset()
            self._ir_normalizer.reset()
            self._filtered_ir_normalizer.reset()
            self._latest_vitals = self._empty_vitals()
        return ok, msg

    def request_status(self) -> tuple[bool, str]:
        return self.send_command({"cmd": "get_status"})

    # ------------------------------------------------------------------
    # Runtime Pipeline & Alarm Threshold Mutators
    # ------------------------------------------------------------------

    def set_inference_interval(self, interval_s: float) -> None:
        with self._lock:
            self._inference_interval_s = max(0.5, min(60.0, float(interval_s)))

    def set_ppg_channel(self, channel: str) -> None:
        if channel not in ("Red (AC)", "IR (AC)", "Filtered IR"):
            raise ValueError(f"Unsupported PPG channel: {channel!r}")
        with self._lock:
            if self._ppg_channel != channel:
                self._ppg_channel = channel
                self._red_normalizer.reset()
                self._ir_normalizer.reset()
                self._filtered_ir_normalizer.reset()

    def set_sqi_gate_enabled(self, enabled: bool) -> None:
        with self._lock:
            self._pipeline.sqi_gate_enabled = bool(enabled)

    def set_bp_algorithm(self, algorithm: str) -> None:
        with self._lock:
            self._pipeline.set_bp_algorithm(algorithm)

    def set_heartbeat_timeout(self, timeout_s: float) -> None:
        with self._lock:
            self._heartbeat_timeout_s = max(0.5, min(30.0, float(timeout_s)))

    def reconfigure_pipeline(
        self,
        *,
        inference_interval_s: float | None = None,
        ppg_channel: str | None = None,
        sqi_gate_enabled: bool | None = None,
        heartbeat_timeout_s: float | None = None,
        bp_algorithm: str | None = None,
    ) -> None:
        if inference_interval_s is not None:
            self.set_inference_interval(inference_interval_s)
        if ppg_channel is not None:
            self.set_ppg_channel(ppg_channel)
        if sqi_gate_enabled is not None:
            self.set_sqi_gate_enabled(sqi_gate_enabled)
        if heartbeat_timeout_s is not None:
            self.set_heartbeat_timeout(heartbeat_timeout_s)
        if bp_algorithm is not None:
            self.set_bp_algorithm(bp_algorithm)

    def set_alarm_thresholds(self, thresholds: AlarmThresholds) -> None:
        with self._lock:
            self._alarm_thresholds = thresholds

    # ------------------------------------------------------------------
    # DiagnosticsPort
    # ------------------------------------------------------------------

    def pop_interval_metrics(self) -> dict[str, Any]:
        """Return and reset per-interval raw PPG, ADC, gap, drop, and malformed-JSON stats."""
        with self._lock:
            n = self._win_sample_count
            if n > 0:
                red_mean = self._win_red_sum / n
                red_var = max(0.0, (self._win_red_sum_sq / n) - (red_mean * red_mean))
                red_std = math.sqrt(red_var)
                ir_mean = self._win_ir_sum / n
                ir_var = max(0.0, (self._win_ir_sum_sq / n) - (ir_mean * ir_mean))
                ir_std = math.sqrt(ir_var)
            else:
                red_mean = 0.0
                red_std = 0.0
                ir_mean = 0.0
                ir_std = 0.0

            eff_hz = 0.0
            if (
                n >= 2
                and self._win_first_ts_ms is not None
                and self._win_last_ts_ms is not None
                and self._win_last_ts_ms > self._win_first_ts_ms
            ):
                eff_hz = ((n - 1) * 1000.0) / float(self._win_last_ts_ms - self._win_first_ts_ms)
            elif (
                n >= 2
                and self._win_first_mono is not None
                and self._win_last_mono is not None
                and self._win_last_mono > self._win_first_mono
            ):
                eff_hz = (n - 1) / (self._win_last_mono - self._win_first_mono)

            metrics: dict[str, Any] = {
                "sample_count": n,
                "red_mean": red_mean,
                "red_std": red_std,
                "red_min": self._win_red_min if self._win_red_min is not None else 0.0,
                "red_max": self._win_red_max if self._win_red_max is not None else 0.0,
                "ir_mean": ir_mean,
                "ir_std": ir_std,
                "ir_min": self._win_ir_min if self._win_ir_min is not None else 0.0,
                "ir_max": self._win_ir_max if self._win_ir_max is not None else 0.0,
                "finger_on_count": self._win_finger_on_count,
                "saturated_count": self._win_saturated_count,
                "zero_count": self._win_zero_count,
                "malformed_json": self._win_malformed_json,
                "uart_drops": self._win_uart_drops,
                "max_gap_ms": self._win_max_gap_ms,
                "effective_sample_rate_hz": eff_hz,
            }
            self._reset_interval_accum_locked()
            return metrics

    def _compute_effective_hz_locked(self) -> float:
        times = self._recent_sample_times
        if len(times) < 2:
            return 0.0
        span = times[-1] - times[0]
        if span <= 1e-4:
            return 0.0
        return (len(times) - 1) / span

    def diagnostics_snapshot(self) -> DiagnosticsSnapshot:
        with self._lock:
            timed_out = self._is_heartbeat_timed_out_locked()
            return DiagnosticsSnapshot(
                uart_port=self._port,
                baudrate=self._baudrate,
                esp32_uptime_s=self._esp32_uptime_s,
                queue_drops=self._queue_drops,
                uart_packet_drops=self._uart_packet_drops,
                last_ack_summary=self._last_ack_summary,
                active_source="none" if timed_out else self._active_source,
                clip_present=False if timed_out else self._clip_present,
                onboard_present=False if timed_out else self._onboard_present,
                finger_detected=(
                    False
                    if timed_out
                    else self._sensor_state != SensorState.FINGER_OFF
                ),
                raw_red=self._raw_red,
                raw_ir=self._raw_ir,
                battery_voltage_v=self._battery_voltage,
                battery_current_ma=self._battery_current_ma,
                battery_percent=self._battery_percent,
                is_charging=self._is_charging,
                ir_buffer_len=len(self._ir_buffer),
                ir_buffer_capacity=self._window_samples,
                sqi_status=self._sqi_status,
                sqi_score=self._sqi_score,
                last_inference_ms=self._last_inference_ms,
                ui_fps=0.0,
                sample_rx_count=self._sample_rx_count,
                telemetry_rx_count=self._telemetry_rx_count,
                malformed_json_count=self._malformed_json_count,
                uart_reconnect_count=self._uart_reconnect_count,
                esp32_reboot_count=self._esp32_reboot_count,
                effective_sample_rate_hz=0.0 if timed_out else self._compute_effective_hz_locked(),
                max_packet_gap_ms=self._max_packet_gap_ms,
                ina219_ok=None if timed_out else self._ina219_ok,
                i2c0_errors=self._i2c0_errors,
                i2c1_errors=self._i2c1_errors,
                i2c0_recoveries=self._i2c0_recoveries,
                i2c1_recoveries=self._i2c1_recoveries,
                fifo_overflows=self._fifo_overflows,
                brownout_resets=self._brownout_resets,
                esp32_free_heap_bytes=0 if timed_out else self._esp32_free_heap_bytes,
                sensor_switch_count=self._sensor_switch_count,
            )


__all__ = ["SerialVitalAdapter", "patient_record_to_demographics"]
