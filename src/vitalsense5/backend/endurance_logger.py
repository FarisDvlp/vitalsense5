"""Crash-safe overnight idle battery endurance and device integrity logger."""

from __future__ import annotations

from collections.abc import Callable
import csv
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import threading
import time
from typing import Any
import uuid

from vitalsense5.contracts import ConnectionState, DeviceStatus, DiagnosticsSnapshot
from vitalsense5.logging_setup import resolve_default_log_dir

logger = logging.getLogger(__name__)

# Nominal 2S2P 18650 pack capacity (7.4V * 7.0Ah = 51.8 Wh) for fallback Wh-based ETA
DEFAULT_PACK_NOMINAL_WH = 51.8
DEFAULT_PACK_NOMINAL_MAH = 7000.0

CSV_COLUMNS: tuple[str, ...] = (
    "utc_time",
    "elapsed_s",
    "discharge_elapsed_s",
    "phase",
    "batt_v_min",
    "batt_v_avg",
    "batt_v_max",
    "curr_ma_min",
    "curr_ma_avg",
    "curr_ma_max",
    "power_w_avg",
    "power_w_max",
    "soc_pct",
    "is_charging",
    "ina219_ok",
    "cum_mah",
    "cum_wh",
    "est_rem_hours",
    "uart_connected",
    "sample_count",
    "uart_drops_interval",
    "uart_drops_total",
    "uart_loss_pct_interval",
    "effective_hz",
    "max_gap_ms",
    "malformed_json_interval",
    "malformed_json_total",
    "queue_drops_total",
    "uart_reconnects_total",
    "esp32_reboots_total",
    "esp32_uptime_s",
    "esp32_free_heap_bytes",
    "ping_rtt_ms",
    "ping_ok",
    "active_source",
    "clip_present",
    "onboard_present",
    "finger_on_pct",
    "red_mean",
    "red_std",
    "red_min",
    "red_max",
    "ir_mean",
    "ir_std",
    "ir_min",
    "ir_max",
    "saturated_count",
    "zero_count",
    "sensor_switches_total",
    "i2c0_errors_total",
    "i2c1_errors_total",
    "i2c0_recoveries_total",
    "i2c1_recoveries_total",
    "fifo_overflows_total",
    "brownout_resets_total",
    "cpu_temp_c",
    "cpu_pct",
    "ram_pct",
    "ram_used_mb",
    "disk_free_mb",
    "rpi_throttled",
    "ui_fps",
    "sqi_status",
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _safe_fsync(handle: Any) -> None:
    try:
        handle.flush()
        os.fsync(handle.fileno())
    except OSError:
        pass


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    text = json.dumps(payload, indent=2, default=str) + "\n"
    with tmp_path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
        _safe_fsync(fh)
    os.replace(tmp_path, path)


def decode_rpi_throttled_mask(raw_hex: str) -> dict[str, bool]:
    """Decode Raspberry Pi `vcgencmd get_throttled` hex bitmask."""
    try:
        cleaned = raw_hex.strip().split("=")[-1].strip()
        val = int(cleaned, 16) if cleaned.lower().startswith("0x") else int(cleaned, 0)
    except (ValueError, TypeError):
        return {
            "undervoltage_now": False,
            "freq_capped_now": False,
            "throttled_now": False,
            "soft_temp_now": False,
            "undervoltage_ever": False,
            "freq_capped_ever": False,
            "throttled_ever": False,
            "soft_temp_ever": False,
        }
    return {
        "undervoltage_now": bool(val & (1 << 0)),
        "freq_capped_now": bool(val & (1 << 1)),
        "throttled_now": bool(val & (1 << 2)),
        "soft_temp_now": bool(val & (1 << 3)),
        "undervoltage_ever": bool(val & (1 << 16)),
        "freq_capped_ever": bool(val & (1 << 17)),
        "throttled_ever": bool(val & (1 << 18)),
        "soft_temp_ever": bool(val & (1 << 19)),
    }


def _read_proc_stat_jiffies() -> tuple[int, int] | None:
    stat_path = Path("/proc/stat")
    if not stat_path.is_file():
        return None
    try:
        first_line = stat_path.read_text(encoding="utf-8").splitlines()[0]
        parts = first_line.split()
        if len(parts) < 5 or parts[0] != "cpu":
            return None
        vals = [int(v) for v in parts[1:]]
        idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
        total = sum(vals)
        return total, idle
    except Exception:
        return None


def collect_host_metrics(
    disk_path: Path,
    *,
    prev_jiffies: tuple[int, int] | None = None,
    throttled_raw: str = "",
) -> tuple[dict[str, Any], tuple[int, int] | None]:
    """Collect lightweight host CPU, thermal, memory, disk, and throttle metrics."""
    cpu_temp_c: float | None = None
    thermal_path = Path("/sys/class/thermal/thermal_zone0/temp")
    if thermal_path.is_file():
        try:
            raw_t = thermal_path.read_text(encoding="utf-8").strip()
            cpu_temp_c = round(float(raw_t) / 1000.0, 1)
        except Exception:
            cpu_temp_c = None

    cur_jiffies = _read_proc_stat_jiffies()
    cpu_pct: float | None = None
    if cur_jiffies is not None and prev_jiffies is not None:
        dt_total = cur_jiffies[0] - prev_jiffies[0]
        dt_idle = cur_jiffies[1] - prev_jiffies[1]
        if dt_total > 0:
            cpu_pct = round(max(0.0, min(100.0, (1.0 - (dt_idle / dt_total)) * 100.0)), 1)

    ram_pct: float | None = None
    ram_used_mb: float | None = None
    meminfo_path = Path("/proc/meminfo")
    if meminfo_path.is_file():
        try:
            mem_kv: dict[str, int] = {}
            for line in meminfo_path.read_text(encoding="utf-8").splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    tok = v.strip().split()[0]
                    mem_kv[k.strip()] = int(tok)
            total_kb = mem_kv.get("MemTotal", 0)
            avail_kb = mem_kv.get("MemAvailable", mem_kv.get("MemFree", 0))
            if total_kb > 0:
                used_kb = max(0, total_kb - avail_kb)
                ram_used_mb = round(used_kb / 1024.0, 1)
                ram_pct = round((used_kb / total_kb) * 100.0, 1)
        except Exception:
            pass

    disk_free_mb = 0.0
    try:
        usage = shutil.disk_usage(disk_path if disk_path.exists() else Path.cwd())
        disk_free_mb = round(usage.free / (1024.0 * 1024.0), 1)
    except Exception:
        pass

    decoded = decode_rpi_throttled_mask(throttled_raw) if throttled_raw else {}
    return (
        {
            "cpu_temp_c": cpu_temp_c,
            "cpu_pct": cpu_pct,
            "ram_pct": ram_pct,
            "ram_used_mb": ram_used_mb,
            "disk_free_mb": disk_free_mb,
            "rpi_throttled": throttled_raw,
            **decoded,
        },
        cur_jiffies,
    )


def evaluate_endurance_verdict(summary: dict[str, Any]) -> tuple[str, list[str]]:
    """Compute PASS / WARN / FAIL verdict and human-readable findings list."""
    findings: list[str] = []
    severity = 0  # 0=PASS, 1=WARN, 2=FAIL

    def _warn(msg: str) -> None:
        nonlocal severity
        findings.append(f"WARN: {msg}")
        severity = max(severity, 1)

    def _fail(msg: str) -> None:
        nonlocal severity
        findings.append(f"FAIL: {msg}")
        severity = 2

    uart = summary.get("uart", {})
    sensor = summary.get("sensor", {})
    power = summary.get("power", {})
    host = summary.get("host", {})

    loss_pct = float(uart.get("packet_loss_pct", 0.0) or 0.0)
    if loss_pct > 2.0:
        _fail(f"High UART packet loss ({loss_pct:.2f}% > 2.0%)")
    elif loss_pct > 0.2:
        _warn(f"Elevated UART packet loss ({loss_pct:.2f}%)")

    reboots = int(uart.get("esp32_reboots", 0) or 0)
    if reboots > 0:
        _fail(f"ESP32-S3 rebooted {reboots} time(s) during test")

    reconnects = int(uart.get("uart_reconnects", 0) or 0)
    if reconnects > 0:
        _warn(f"UART reconnected {reconnects} time(s)")

    malformed = int(uart.get("malformed_json_total", 0) or 0)
    if malformed > 5:
        _fail(f"Excessive malformed UART JSON lines ({malformed})")
    elif malformed > 0:
        _warn(f"Observed {malformed} malformed UART JSON line(s)")

    ping_total = int(uart.get("ping_total", 0) or 0)
    ping_fail = int(uart.get("ping_fail", 0) or 0)
    if ping_total > 0 and (ping_fail / ping_total) > 0.1:
        _fail(f"UART ping failures ({ping_fail}/{ping_total})")
    elif ping_fail > 0:
        _warn(f"UART ping failure(s) observed ({ping_fail}/{ping_total})")

    ina_faults = int(power.get("ina219_fault_events", 0) or 0)
    if ina_faults > 0:
        _fail(f"INA219 power monitor fault event(s): {ina_faults}")

    brownouts = int(sensor.get("brownout_resets", 0) or 0)
    if brownouts > 0:
        _fail(f"MAX30102 brownout reset(s) detected: {brownouts}")

    recoveries = int(sensor.get("i2c0_recoveries", 0) or 0) + int(
        sensor.get("i2c1_recoveries", 0) or 0
    )
    if recoveries > 0:
        _warn(f"I2C bus recovery cycle(s) occurred: {recoveries}")

    fifo_ovf = int(sensor.get("fifo_overflows", 0) or 0)
    if fifo_ovf > 0:
        _warn(f"MAX30102 FIFO overflow(s): {fifo_ovf}")

    uptime_pct = float(sensor.get("active_uptime_pct", 100.0) or 0.0)
    if uptime_pct < 95.0:
        _fail(f"Active sensor uptime below 95% ({uptime_pct:.1f}%)")
    elif uptime_pct < 99.5:
        _warn(f"Active sensor uptime slightly degraded ({uptime_pct:.1f}%)")

    if bool(host.get("undervoltage_ever", False)):
        _fail("Raspberry Pi 5 undervoltage detected (vcgencmd)")
    elif bool(host.get("throttled_ever", False)):
        _warn("Raspberry Pi 5 throttling detected (vcgencmd)")

    peak_temp = host.get("cpu_temp_max_c")
    if peak_temp is not None and float(peak_temp) >= 80.0:
        _warn(f"High RPi 5 CPU temperature ({float(peak_temp):.1f} °C)")

    if not findings:
        findings.append("OK: Power delivery, UART link, sensor stability, and host thermals remained healthy.")

    verdict = ("PASS", "WARN", "FAIL")[severity]
    return verdict, findings


def resolve_default_endurance_dir() -> Path:
    return resolve_default_log_dir() / "endurance"


def load_latest_endurance_summary(base_dir: Path | None = None) -> dict[str, Any] | None:
    """Return the parsed summary.json from the most recent endurance session directory."""
    root = Path(base_dir) if base_dir is not None else resolve_default_endurance_dir()
    if not root.is_dir():
        return None
    candidates = sorted(
        (d for d in root.iterdir() if d.is_dir() and (d / "summary.json").is_file()),
        key=lambda p: p.name,
        reverse=True,
    )
    for folder in candidates:
        try:
            data = json.loads((folder / "summary.json").read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            continue
    return None


def format_summary_brief(summary: dict[str, Any] | None) -> str:
    """Format a compact one-line summary for Developer Diagnostics on the touchscreen."""
    if not summary:
        return "None"
    verdict = str(summary.get("verdict", "--"))
    power = summary.get("power", {})
    uart = summary.get("uart", {})
    hrs = float(power.get("discharge_hours", 0.0) or 0.0)
    avg_ma = float(power.get("current_ma_avg", 0.0) or 0.0)
    loss_pct = float(uart.get("packet_loss_pct", 0.0) or 0.0)
    reason = str(summary.get("stop_reason", ""))
    start_soc = power.get("start_soc_pct")
    end_soc = power.get("end_soc_pct")
    soc_span = (
        f"{start_soc}%->{end_soc}%"
        if start_soc is not None and end_soc is not None
        else "--"
    )
    reason_suffix = f" ({reason})" if reason else ""
    return f"{verdict} | {hrs:.2f}h ({soc_span}) | {avg_ma:.0f}mA | Loss:{loss_pct:.2f}%{reason_suffix}"


class EnduranceSessionLogger:
    """Thread-safe, crash-safe overnight battery endurance and integrity logger."""

    def __init__(
        self,
        *,
        base_dir: Path | None = None,
        interval_s: float = 10.0,
        flush_interval_s: float = 30.0,
        summary_interval_s: float = 60.0,
        ping_interval_s: float = 60.0,
        critical_shutdown_pct: int = 10,
        pack_nominal_wh: float = DEFAULT_PACK_NOMINAL_WH,
        pack_nominal_mah: float = DEFAULT_PACK_NOMINAL_MAH,
        config_metadata: dict[str, Any] | None = None,
        ping_fn: Callable[[], tuple[bool, str]] | None = None,
        report_generator: Callable[[Path], Path] | None = None,
    ) -> None:
        self._base_dir = Path(base_dir) if base_dir is not None else resolve_default_endurance_dir()
        self._interval_s = max(1.0, float(interval_s))
        self._flush_interval_s = max(1.0, float(flush_interval_s))
        self._summary_interval_s = max(1.0, float(summary_interval_s))
        self._ping_interval_s = max(5.0, float(ping_interval_s))
        self._critical_shutdown_pct = max(0, min(95, int(critical_shutdown_pct)))
        self._pack_nominal_wh = max(1.0, float(pack_nominal_wh))
        self._pack_nominal_mah = max(100.0, float(pack_nominal_mah))
        self._config_metadata: dict[str, Any] = dict(config_metadata or {})
        self._ping_fn = ping_fn
        self._report_generator = report_generator

        self._lock = threading.RLock()
        self._session_id: str = ""
        self._session_dir: Path | None = None
        self._csv_file: Any = None
        self._csv_writer: csv.writer[Any] | None = None
        self._events_file: Any = None
        self._started = False
        self._finalized = False

        self._started_utc: str = ""
        self._finished_utc: str = ""
        self._started_mono: float = 0.0
        self._last_tick_mono: float | None = None
        self._last_interval_mono: float = 0.0
        self._last_flush_mono: float = 0.0
        self._last_summary_mono: float = 0.0
        self._last_ping_mono: float = 0.0
        self._last_throttle_poll_mono: float = -60.0

        # Discharge state & coulomb/energy integration
        self._phase: str = "waiting_telemetry"
        self._discharge_started_utc: str = ""
        self._discharge_started_mono: float | None = None
        self._discharge_elapsed_s: float = 0.0
        self._start_soc: int | None = None
        self._start_voltage_v: float | None = None
        self._end_soc: int | None = None
        self._end_voltage_v: float | None = None
        self._cum_mah: float = 0.0
        self._cum_wh: float = 0.0
        self._est_rem_hours: float | None = None

        # Running session rollups
        self._rows_written: int = 0
        self._total_ticks: int = 0
        self._uart_connected_ticks: int = 0
        self._sensor_active_ticks: int = 0
        self._finger_on_ticks: int = 0
        self._batt_v_min: float | None = None
        self._batt_v_max: float | None = None
        self._batt_v_sum: float = 0.0
        self._batt_v_count: int = 0
        self._curr_ma_min: float | None = None
        self._curr_ma_max: float | None = None
        self._curr_ma_sum: float = 0.0
        self._curr_ma_count: int = 0
        self._power_w_max: float | None = None
        self._power_w_sum: float = 0.0
        self._power_w_count: int = 0

        self._sample_total: int = 0
        self._uart_drops_total: int = 0
        self._malformed_total: int = 0
        self._saturated_total: int = 0
        self._zero_total: int = 0
        self._max_gap_ms: float = 0.0
        self._hz_sum: float = 0.0
        self._hz_count: int = 0
        self._ui_fps_sum: float = 0.0
        self._ui_fps_count: int = 0
        self._ina219_fault_events: int = 0
        self._last_diag = DiagnosticsSnapshot()
        self._last_status = DeviceStatus()

        # Host metrics state
        self._prev_jiffies: tuple[int, int] | None = None
        self._vcgencmd_bin: str | None = shutil.which("vcgencmd")
        self._throttled_raw: str = ""
        self._last_logged_throttle: str = ""
        self._throttle_poll_in_flight: bool = False
        self._undervoltage_ever: bool = False
        self._throttled_ever: bool = False
        self._cpu_temp_max_c: float | None = None
        self._cpu_temp_sum: float = 0.0
        self._cpu_temp_count: int = 0
        self._cpu_pct_sum: float = 0.0
        self._cpu_pct_count: int = 0
        self._ram_pct_max: float | None = None

        # Previous states for edge-triggered event detection
        self._prev_uart_connected: bool | None = None
        self._prev_ina219_ok: bool | None = None
        self._prev_active_source: str = ""
        self._prev_reboots: int = 0
        self._prev_i2c0_recoveries: int = 0
        self._prev_i2c1_recoveries: int = 0
        self._prev_brownouts: int = 0
        self._prev_fifo_overflows: int = 0

        # Ping state (updated from background thread)
        self._ping_in_flight: bool = False
        self._ping_total: int = 0
        self._ping_ok_count: int = 0
        self._ping_fail_count: int = 0
        self._ping_rtt_sum_ms: float = 0.0
        self._ping_rtt_max_ms: float | None = None
        self._pending_ping_rtt_ms: float | None = None
        self._pending_ping_ok: int | None = None

        # Per-interval 1 Hz accumulators
        self._reset_interval_accum_locked()

    @property
    def session_dir(self) -> Path | None:
        return self._session_dir

    @property
    def session_id(self) -> str:
        return self._session_id

    @property
    def is_active(self) -> bool:
        with self._lock:
            return self._started and not self._finalized

    def _reset_interval_accum_locked(self) -> None:
        self._iv_batt_vs: list[float] = []
        self._iv_curr_mas: list[float] = []
        self._iv_power_ws: list[float] = []
        self._iv_ui_fps: list[float] = []
        self._iv_uart_conn_ticks: int = 0
        self._iv_ticks: int = 0
        self._iv_sample_count: int = 0
        self._iv_uart_drops: int = 0
        self._iv_malformed: int = 0
        self._iv_max_gap_ms: float = 0.0
        self._iv_red_weighted_sum: float = 0.0
        self._iv_red_std_weighted_sum: float = 0.0
        self._iv_red_min: float | None = None
        self._iv_red_max: float | None = None
        self._iv_ir_weighted_sum: float = 0.0
        self._iv_ir_std_weighted_sum: float = 0.0
        self._iv_ir_min: float | None = None
        self._iv_ir_max: float | None = None
        self._iv_finger_on_count: int = 0
        self._iv_saturated_count: int = 0
        self._iv_zero_count: int = 0
        self._iv_eff_hz_samples: list[float] = []

    def start(self, *, now_mono: float | None = None) -> Path:
        """Create session folder, write CSV header & session_started event."""
        with self._lock:
            if self._started and self._session_dir is not None:
                return self._session_dir
            now_dt = datetime.now(timezone.utc)
            short_id = uuid.uuid4().hex[:6]
            self._session_id = f"{now_dt.strftime('%Y%m%d_%H%M%S')}_{short_id}"
            self._session_dir = self._base_dir / self._session_id
            self._session_dir.mkdir(parents=True, exist_ok=True)

            self._started_utc = now_dt.isoformat()
            t_mono = time.monotonic() if now_mono is None else float(now_mono)
            self._started_mono = t_mono
            self._last_interval_mono = t_mono
            self._last_flush_mono = t_mono
            self._last_summary_mono = t_mono
            self._last_ping_mono = t_mono
            self._prev_jiffies = _read_proc_stat_jiffies()

            csv_path = self._session_dir / "samples.csv"
            self._csv_file = csv_path.open("w", encoding="utf-8", newline="")
            self._csv_writer = csv.writer(self._csv_file)
            self._csv_writer.writerow(CSV_COLUMNS)
            _safe_fsync(self._csv_file)

            events_path = self._session_dir / "events.jsonl"
            self._events_file = events_path.open("a", encoding="utf-8", newline="\n")
            self._started = True
            self._finalized = False

            self._write_event_locked(
                "session_started",
                {
                    "session_id": self._session_id,
                    "critical_shutdown_pct": self._critical_shutdown_pct,
                    "config": self._config_metadata,
                },
                fsync=True,
            )
            self._write_summary_locked(status="running", stop_reason="")
            logger.info("Endurance test started: %s", self._session_dir)
            return self._session_dir

    def _write_event_locked(
        self,
        event_type: str,
        details: dict[str, Any] | None = None,
        *,
        fsync: bool = True,
    ) -> None:
        if self._events_file is None:
            return
        entry = {
            "utc_time": _utc_now_iso(),
            "elapsed_s": round(max(0.0, time.monotonic() - self._started_mono), 1)
            if self._started
            else 0.0,
            "discharge_elapsed_s": round(self._discharge_elapsed_s, 1),
            "event": str(event_type),
            "details": details or {},
        }
        try:
            self._events_file.write(json.dumps(entry, separators=(",", ":"), default=str) + "\n")
            if fsync:
                _safe_fsync(self._events_file)
        except OSError as exc:
            logger.warning("Failed to write endurance event %s: %s", event_type, exc)

    def log_event(self, event_type: str, details: dict[str, Any] | None = None) -> None:
        """Append and fsync a discrete event to events.jsonl."""
        with self._lock:
            if not self._started or self._finalized:
                return
            self._write_event_locked(event_type, details, fsync=True)

    def _poll_vcgencmd_async_locked(self, now_mono: float) -> None:
        if not self._vcgencmd_bin or self._throttle_poll_in_flight:
            return
        if (now_mono - self._last_throttle_poll_mono) < 10.0:
            return
        self._throttle_poll_in_flight = True
        self._last_throttle_poll_mono = now_mono
        bin_path = self._vcgencmd_bin

        def _worker() -> None:
            raw = ""
            try:
                proc = subprocess.run(
                    [bin_path, "get_throttled"],
                    capture_output=True,
                    text=True,
                    timeout=1.0,
                    check=False,
                )
                if proc.returncode == 0:
                    raw = (proc.stdout or "").strip()
            except Exception:
                raw = ""
            with self._lock:
                self._throttle_poll_in_flight = False
                if not raw:
                    return
                self._throttled_raw = raw
                decoded = decode_rpi_throttled_mask(raw)
                if decoded["undervoltage_ever"] or decoded["undervoltage_now"]:
                    self._undervoltage_ever = True
                if decoded["throttled_ever"] or decoded["throttled_now"]:
                    self._throttled_ever = True
                if raw != self._last_logged_throttle and not raw.endswith("=0x0"):
                    self._last_logged_throttle = raw
                    if self._started and not self._finalized:
                        self._write_event_locked(
                            "rpi_throttled_changed",
                            {"raw": raw, **decoded},
                            fsync=True,
                        )

        threading.Thread(
            target=_worker,
            name="vitalsense5-vcgencmd",
            daemon=True,
        ).start()

    def _launch_ping_async_locked(self, now_mono: float) -> None:
        if self._ping_fn is None or self._ping_in_flight:
            return
        if (now_mono - self._last_ping_mono) < self._ping_interval_s:
            return
        self._last_ping_mono = now_mono
        self._ping_in_flight = True
        ping_fn = self._ping_fn

        def _worker() -> None:
            t0 = time.monotonic()
            ok = False
            msg = ""
            try:
                ok, msg = ping_fn()
            except Exception as exc:
                ok = False
                msg = str(exc)
            rtt_ms = (time.monotonic() - t0) * 1000.0
            with self._lock:
                self._ping_in_flight = False
                self._ping_total += 1
                if ok:
                    self._ping_ok_count += 1
                    self._ping_rtt_sum_ms += rtt_ms
                    if self._ping_rtt_max_ms is None or rtt_ms > self._ping_rtt_max_ms:
                        self._ping_rtt_max_ms = rtt_ms
                else:
                    self._ping_fail_count += 1
                    if self._started and not self._finalized:
                        self._write_event_locked(
                            "uart_ping_failed",
                            {"rtt_ms": round(rtt_ms, 2), "message": msg},
                            fsync=False,
                        )
                self._pending_ping_rtt_ms = round(rtt_ms, 2)
                self._pending_ping_ok = 1 if ok else 0

        threading.Thread(
            target=_worker,
            name="vitalsense5-endurance-ping",
            daemon=True,
        ).start()

    def _estimate_remaining_hours_locked(self, cur_soc: int, cur_v: float, curr_ma: float) -> float | None:
        if self._phase != "discharging":
            return None
        target_soc = float(self._critical_shutdown_pct)
        soc_rem = max(0.0, float(cur_soc) - target_soc)
        if soc_rem <= 0.0:
            return 0.0

        # Prefer observed SoC drain rate after >= 120s and >= 2% drop
        if (
            self._start_soc is not None
            and self._discharge_elapsed_s >= 120.0
            and (self._start_soc - cur_soc) >= 2
        ):
            pct_per_hr = (self._start_soc - cur_soc) / (self._discharge_elapsed_s / 3600.0)
            if pct_per_hr > 0.01:
                return round(soc_rem / pct_per_hr, 2)

        # Fallback to observed average current vs remaining nominal pack capacity
        avg_ma = (
            (self._curr_ma_sum / self._curr_ma_count)
            if self._curr_ma_count > 0
            else curr_ma
        )
        if avg_ma > 20.0:
            rem_mah = self._pack_nominal_mah * (soc_rem / 100.0)
            return round(rem_mah / avg_ma, 2)

        avg_w = (
            (self._power_w_sum / self._power_w_count)
            if self._power_w_count > 0
            else (cur_v * max(0.0, curr_ma) / 1000.0)
        )
        if avg_w > 0.2:
            rem_wh = self._pack_nominal_wh * (soc_rem / 100.0)
            return round(rem_wh / avg_w, 2)
        return None

    def record_tick(
        self,
        status: DeviceStatus,
        diag: DiagnosticsSnapshot,
        *,
        interval_stats: dict[str, Any] | None = None,
        ui_fps: float = 0.0,
        now_mono: float | None = None,
    ) -> None:
        """Ingest one 1 Hz telemetry snapshot from MainWindow."""
        with self._lock:
            if not self._started or self._finalized:
                return
            t_mono = time.monotonic() if now_mono is None else float(now_mono)
            dt_s = 1.0 if self._last_tick_mono is None else max(0.0, min(10.0, t_mono - self._last_tick_mono))
            self._last_tick_mono = t_mono
            self._last_status = status
            self._last_diag = diag

            batt_v = float(status.battery_voltage or diag.battery_voltage_v or 0.0)
            curr_ma = float(diag.battery_current_ma or 0.0)
            batt_pct = int(status.battery_percent)
            is_chg = bool(status.is_charging)
            uart_conn = status.uart_state == ConnectionState.CONNECTED
            power_w = (batt_v * max(0.0, curr_ma)) / 1000.0 if batt_v > 0.5 else 0.0
            has_valid_power = batt_v > 0.5 or batt_pct > 0

            # Auto-arming phase machine
            if has_valid_power:
                if self._phase == "waiting_telemetry":
                    if is_chg:
                        self._phase = "armed_charging"
                        self._write_event_locked(
                            "armed_on_charger",
                            {"battery_v": round(batt_v, 3), "soc_pct": batt_pct},
                            fsync=True,
                        )
                    else:
                        self._phase = "discharging"
                        self._discharge_started_utc = _utc_now_iso()
                        self._discharge_started_mono = t_mono
                        self._start_soc = batt_pct
                        self._start_voltage_v = batt_v
                        self._write_event_locked(
                            "discharge_started",
                            {"battery_v": round(batt_v, 3), "soc_pct": batt_pct},
                            fsync=True,
                        )
                elif self._phase == "armed_charging" and not is_chg:
                    self._phase = "discharging"
                    self._discharge_started_utc = _utc_now_iso()
                    self._discharge_started_mono = t_mono
                    self._start_soc = batt_pct
                    self._start_voltage_v = batt_v
                    self._write_event_locked(
                        "discharge_started",
                        {"battery_v": round(batt_v, 3), "soc_pct": batt_pct},
                        fsync=True,
                    )
                elif self._phase == "discharging" and is_chg:
                    self._phase = "paused_charging"
                    self._write_event_locked(
                        "charger_reconnected",
                        {"battery_v": round(batt_v, 3), "soc_pct": batt_pct},
                        fsync=True,
                    )
                elif self._phase == "paused_charging" and not is_chg:
                    self._phase = "discharging"
                    self._write_event_locked(
                        "discharge_resumed",
                        {"battery_v": round(batt_v, 3), "soc_pct": batt_pct},
                        fsync=True,
                    )

                self._end_soc = batt_pct
                self._end_voltage_v = batt_v

            # Integrate coulomb & energy during discharging
            if self._phase == "discharging":
                self._discharge_elapsed_s += dt_s
                if curr_ma > 0.0 and batt_v > 0.5:
                    self._cum_mah += (curr_ma * dt_s) / 3600.0
                    self._cum_wh += (batt_v * curr_ma * dt_s) / 3600000.0

            # Running totals
            self._total_ticks += 1
            if uart_conn:
                self._uart_connected_ticks += 1
            active_src = (diag.active_source or status.sensor_source or "none").strip().lower()
            if active_src not in ("", "none"):
                self._sensor_active_ticks += 1
            if diag.finger_detected:
                self._finger_on_ticks += 1

            if has_valid_power:
                self._batt_v_sum += batt_v
                self._batt_v_count += 1
                self._batt_v_min = batt_v if self._batt_v_min is None else min(self._batt_v_min, batt_v)
                self._batt_v_max = batt_v if self._batt_v_max is None else max(self._batt_v_max, batt_v)
                self._iv_batt_vs.append(batt_v)

                self._curr_ma_sum += curr_ma
                self._curr_ma_count += 1
                self._curr_ma_min = curr_ma if self._curr_ma_min is None else min(self._curr_ma_min, curr_ma)
                self._curr_ma_max = curr_ma if self._curr_ma_max is None else max(self._curr_ma_max, curr_ma)
                self._iv_curr_mas.append(curr_ma)

                self._power_w_sum += power_w
                self._power_w_count += 1
                self._power_w_max = power_w if self._power_w_max is None else max(self._power_w_max, power_w)
                self._iv_power_ws.append(power_w)

            self._iv_ticks += 1
            if uart_conn:
                self._iv_uart_conn_ticks += 1
            if ui_fps > 0.0:
                self._iv_ui_fps.append(float(ui_fps))
                self._ui_fps_sum += float(ui_fps)
                self._ui_fps_count += 1

            # Merge per-interval stats popped from SerialVitalAdapter
            if interval_stats:
                n = int(interval_stats.get("sample_count", 0) or 0)
                if n > 0:
                    self._iv_sample_count += n
                    self._sample_total += n
                    self._iv_red_weighted_sum += float(interval_stats.get("red_mean", 0.0)) * n
                    self._iv_red_std_weighted_sum += float(interval_stats.get("red_std", 0.0)) * n
                    r_min = float(interval_stats.get("red_min", 0.0))
                    r_max = float(interval_stats.get("red_max", 0.0))
                    self._iv_red_min = r_min if self._iv_red_min is None else min(self._iv_red_min, r_min)
                    self._iv_red_max = r_max if self._iv_red_max is None else max(self._iv_red_max, r_max)

                    self._iv_ir_weighted_sum += float(interval_stats.get("ir_mean", 0.0)) * n
                    self._iv_ir_std_weighted_sum += float(interval_stats.get("ir_std", 0.0)) * n
                    i_min = float(interval_stats.get("ir_min", 0.0))
                    i_max = float(interval_stats.get("ir_max", 0.0))
                    self._iv_ir_min = i_min if self._iv_ir_min is None else min(self._iv_ir_min, i_min)
                    self._iv_ir_max = i_max if self._iv_ir_max is None else max(self._iv_ir_max, i_max)

                    self._iv_finger_on_count += int(interval_stats.get("finger_on_count", 0) or 0)
                    sat = int(interval_stats.get("saturated_count", 0) or 0)
                    zero = int(interval_stats.get("zero_count", 0) or 0)
                    self._iv_saturated_count += sat
                    self._iv_zero_count += zero
                    self._saturated_total += sat
                    self._zero_total += zero

                    eff_hz = float(interval_stats.get("effective_sample_rate_hz", 0.0) or 0.0)
                    if eff_hz > 0.0:
                        self._iv_eff_hz_samples.append(eff_hz)
                        self._hz_sum += eff_hz
                        self._hz_count += 1

                drops = int(interval_stats.get("uart_drops", 0) or 0)
                malf = int(interval_stats.get("malformed_json", 0) or 0)
                gap_ms = float(interval_stats.get("max_gap_ms", 0.0) or 0.0)
                self._iv_uart_drops += drops
                self._uart_drops_total += drops
                self._iv_malformed += malf
                self._malformed_total += malf
                self._iv_max_gap_ms = max(self._iv_max_gap_ms, gap_ms)
                self._max_gap_ms = max(self._max_gap_ms, gap_ms)

            # Edge-triggered integrity event detection
            self._detect_integrity_events_locked(uart_conn, active_src, diag)

            # Update live ETA
            self._est_rem_hours = self._estimate_remaining_hours_locked(batt_pct, batt_v, curr_ma)

            # Refresh RPi throttle asynchronously & run periodic UART ping
            self._poll_vcgencmd_async_locked(t_mono)
            if uart_conn:
                self._launch_ping_async_locked(t_mono)

            # Write 10-second aggregated CSV row
            if (t_mono - self._last_interval_mono) >= self._interval_s:
                self._write_interval_row_locked(t_mono)
                self._last_interval_mono = t_mono

            # Periodic fsync (every 30s)
            if (t_mono - self._last_flush_mono) >= self._flush_interval_s:
                if self._csv_file is not None:
                    _safe_fsync(self._csv_file)
                if self._events_file is not None:
                    _safe_fsync(self._events_file)
                self._last_flush_mono = t_mono

            # Periodic atomic summary.json update (every 60s)
            if (t_mono - self._last_summary_mono) >= self._summary_interval_s:
                self._write_summary_locked(status="running", stop_reason="")
                self._last_summary_mono = t_mono

    def _detect_integrity_events_locked(
        self,
        uart_conn: bool,
        active_src: str,
        diag: DiagnosticsSnapshot,
    ) -> None:
        if self._prev_uart_connected is not None and uart_conn != self._prev_uart_connected:
            self._write_event_locked(
                "uart_reconnected" if uart_conn else "uart_disconnected",
                {"port": diag.uart_port, "uptime_s": diag.esp32_uptime_s},
                fsync=True,
            )
        self._prev_uart_connected = uart_conn

        if diag.ina219_ok is not None:
            if self._prev_ina219_ok is True and not diag.ina219_ok:
                self._ina219_fault_events += 1
                self._write_event_locked("ina219_fault", {"i2c0_errors": diag.i2c0_errors}, fsync=True)
            elif self._prev_ina219_ok is False and diag.ina219_ok:
                self._write_event_locked("ina219_recovered", {}, fsync=True)
            elif self._prev_ina219_ok is None and not diag.ina219_ok:
                self._ina219_fault_events += 1
                self._write_event_locked("ina219_fault", {"initial": True}, fsync=True)
            self._prev_ina219_ok = diag.ina219_ok

        if self._prev_active_source and active_src != self._prev_active_source:
            if active_src in ("", "none"):
                self._write_event_locked("sensor_lost", {"previous": self._prev_active_source}, fsync=True)
            elif self._prev_active_source in ("", "none"):
                self._write_event_locked("sensor_restored", {"active": active_src}, fsync=True)
            else:
                self._write_event_locked(
                    "sensor_switched",
                    {"from": self._prev_active_source, "to": active_src},
                    fsync=True,
                )
        self._prev_active_source = active_src

        if diag.esp32_reboot_count > self._prev_reboots:
            self._write_event_locked(
                "esp32_reboot",
                {"total": diag.esp32_reboot_count, "uptime_s": diag.esp32_uptime_s},
                fsync=True,
            )
            self._prev_reboots = diag.esp32_reboot_count

        if (
            diag.i2c0_recoveries > self._prev_i2c0_recoveries
            or diag.i2c1_recoveries > self._prev_i2c1_recoveries
        ):
            self._write_event_locked(
                "i2c_recovery",
                {"i2c0": diag.i2c0_recoveries, "i2c1": diag.i2c1_recoveries},
                fsync=True,
            )
            self._prev_i2c0_recoveries = diag.i2c0_recoveries
            self._prev_i2c1_recoveries = diag.i2c1_recoveries

        if diag.brownout_resets > self._prev_brownouts:
            self._write_event_locked(
                "brownout_reset",
                {"total": diag.brownout_resets},
                fsync=True,
            )
            self._prev_brownouts = diag.brownout_resets

        if diag.fifo_overflows > self._prev_fifo_overflows:
            self._write_event_locked(
                "fifo_overflow",
                {"total": diag.fifo_overflows},
                fsync=False,
            )
            self._prev_fifo_overflows = diag.fifo_overflows

    def _write_interval_row_locked(self, now_mono: float) -> None:
        if self._csv_writer is None:
            return
        status = self._last_status
        diag = self._last_diag
        disk_path = self._session_dir or self._base_dir
        host, self._prev_jiffies = collect_host_metrics(
            disk_path,
            prev_jiffies=self._prev_jiffies,
            throttled_raw=self._throttled_raw,
        )
        if host["cpu_temp_c"] is not None:
            t_c = float(host["cpu_temp_c"])
            self._cpu_temp_sum += t_c
            self._cpu_temp_count += 1
            self._cpu_temp_max_c = t_c if self._cpu_temp_max_c is None else max(self._cpu_temp_max_c, t_c)
        if host["cpu_pct"] is not None:
            self._cpu_pct_sum += float(host["cpu_pct"])
            self._cpu_pct_count += 1
        if host["ram_pct"] is not None:
            r_p = float(host["ram_pct"])
            self._ram_pct_max = r_p if self._ram_pct_max is None else max(self._ram_pct_max, r_p)

        def _stats(vals: list[float]) -> tuple[str, str, str]:
            if not vals:
                return "", "", ""
            return f"{min(vals):.3f}", f"{(sum(vals) / len(vals)):.3f}", f"{max(vals):.3f}"

        bv_min, bv_avg, bv_max = _stats(self._iv_batt_vs)
        cm_min, cm_avg, cm_max = _stats(self._iv_curr_mas)
        _, pw_avg, pw_max = _stats(self._iv_power_ws)

        n = self._iv_sample_count
        expected = n + self._iv_uart_drops
        loss_pct = (self._iv_uart_drops / expected) * 100.0 if expected > 0 else 0.0
        eff_hz = (
            sum(self._iv_eff_hz_samples) / len(self._iv_eff_hz_samples)
            if self._iv_eff_hz_samples
            else diag.effective_sample_rate_hz
        )
        finger_pct = (self._iv_finger_on_count / n) * 100.0 if n > 0 else (100.0 if diag.finger_detected else 0.0)
        red_mean = (self._iv_red_weighted_sum / n) if n > 0 else float(diag.raw_red)
        red_std = (self._iv_red_std_weighted_sum / n) if n > 0 else 0.0
        ir_mean = (self._iv_ir_weighted_sum / n) if n > 0 else float(diag.raw_ir)
        ir_std = (self._iv_ir_std_weighted_sum / n) if n > 0 else 0.0
        ui_fps_avg = (sum(self._iv_ui_fps) / len(self._iv_ui_fps)) if self._iv_ui_fps else 0.0

        ping_rtt = "" if self._pending_ping_rtt_ms is None else f"{self._pending_ping_rtt_ms:.2f}"
        ping_ok = "" if self._pending_ping_ok is None else str(self._pending_ping_ok)
        self._pending_ping_rtt_ms = None
        self._pending_ping_ok = None

        row = (
            _utc_now_iso(),
            f"{max(0.0, now_mono - self._started_mono):.1f}",
            f"{self._discharge_elapsed_s:.1f}",
            self._phase,
            bv_min,
            bv_avg,
            bv_max,
            cm_min,
            cm_avg,
            cm_max,
            pw_avg,
            pw_max,
            status.battery_percent,
            int(status.is_charging),
            "" if diag.ina219_ok is None else int(diag.ina219_ok),
            f"{self._cum_mah:.2f}",
            f"{self._cum_wh:.3f}",
            "" if self._est_rem_hours is None else f"{self._est_rem_hours:.2f}",
            int(self._iv_uart_conn_ticks > 0) if self._iv_ticks > 0 else int(status.uart_state == ConnectionState.CONNECTED),
            n,
            self._iv_uart_drops,
            max(self._uart_drops_total, diag.uart_packet_drops),
            f"{loss_pct:.3f}",
            f"{eff_hz:.2f}",
            f"{self._iv_max_gap_ms:.1f}",
            self._iv_malformed,
            max(self._malformed_total, diag.malformed_json_count),
            diag.queue_drops,
            diag.uart_reconnect_count,
            diag.esp32_reboot_count,
            diag.esp32_uptime_s,
            diag.esp32_free_heap_bytes,
            ping_rtt,
            ping_ok,
            diag.active_source or status.sensor_source or "none",
            int(diag.clip_present),
            int(diag.onboard_present),
            f"{finger_pct:.1f}",
            f"{red_mean:.1f}",
            f"{red_std:.1f}",
            "" if self._iv_red_min is None else f"{self._iv_red_min:.0f}",
            "" if self._iv_red_max is None else f"{self._iv_red_max:.0f}",
            f"{ir_mean:.1f}",
            f"{ir_std:.1f}",
            "" if self._iv_ir_min is None else f"{self._iv_ir_min:.0f}",
            "" if self._iv_ir_max is None else f"{self._iv_ir_max:.0f}",
            self._iv_saturated_count,
            self._iv_zero_count,
            diag.sensor_switch_count,
            diag.i2c0_errors,
            diag.i2c1_errors,
            diag.i2c0_recoveries,
            diag.i2c1_recoveries,
            diag.fifo_overflows,
            diag.brownout_resets,
            "" if host["cpu_temp_c"] is None else f"{host['cpu_temp_c']:.1f}",
            "" if host["cpu_pct"] is None else f"{host['cpu_pct']:.1f}",
            "" if host["ram_pct"] is None else f"{host['ram_pct']:.1f}",
            "" if host["ram_used_mb"] is None else f"{host['ram_used_mb']:.1f}",
            f"{host['disk_free_mb']:.1f}",
            host["rpi_throttled"],
            f"{ui_fps_avg:.1f}",
            diag.sqi_status,
        )
        self._csv_writer.writerow(row)
        self._rows_written += 1
        self._reset_interval_accum_locked()

    def _build_summary_locked(self, *, status: str, stop_reason: str) -> dict[str, Any]:
        diag = self._last_diag
        total_drops = max(self._uart_drops_total, diag.uart_packet_drops)
        total_samples = max(self._sample_total, diag.sample_rx_count)
        expected = total_samples + total_drops
        loss_pct = (total_drops / expected) * 100.0 if expected > 0 else 0.0
        avg_hz = (self._hz_sum / self._hz_count) if self._hz_count > 0 else diag.effective_sample_rate_hz
        avg_rtt = (
            (self._ping_rtt_sum_ms / self._ping_ok_count) if self._ping_ok_count > 0 else None
        )
        uart_up_pct = (
            (self._uart_connected_ticks / self._total_ticks) * 100.0
            if self._total_ticks > 0
            else 0.0
        )
        sensor_up_pct = (
            (self._sensor_active_ticks / self._total_ticks) * 100.0
            if self._total_ticks > 0
            else 0.0
        )
        finger_pct = (
            (self._finger_on_ticks / self._total_ticks) * 100.0
            if self._total_ticks > 0
            else 0.0
        )
        summary: dict[str, Any] = {
            "session_id": self._session_id,
            "session_dir": str(self._session_dir or ""),
            "status": status,
            "stop_reason": stop_reason,
            "phase": self._phase,
            "started_utc": self._started_utc,
            "discharge_started_utc": self._discharge_started_utc,
            "finished_utc": self._finished_utc,
            "rows_written": self._rows_written,
            "critical_shutdown_pct": self._critical_shutdown_pct,
            "config": self._config_metadata,
            "power": {
                "discharge_elapsed_s": round(self._discharge_elapsed_s, 1),
                "discharge_hours": round(self._discharge_elapsed_s / 3600.0, 3),
                "start_soc_pct": self._start_soc,
                "end_soc_pct": self._end_soc,
                "start_voltage_v": round(self._start_voltage_v, 3) if self._start_voltage_v is not None else None,
                "end_voltage_v": round(self._end_voltage_v, 3) if self._end_voltage_v is not None else None,
                "voltage_min_v": round(self._batt_v_min, 3) if self._batt_v_min is not None else None,
                "voltage_avg_v": round(self._batt_v_sum / self._batt_v_count, 3) if self._batt_v_count else None,
                "voltage_max_v": round(self._batt_v_max, 3) if self._batt_v_max is not None else None,
                "current_ma_min": round(self._curr_ma_min, 1) if self._curr_ma_min is not None else None,
                "current_ma_avg": round(self._curr_ma_sum / self._curr_ma_count, 1) if self._curr_ma_count else None,
                "current_ma_max": round(self._curr_ma_max, 1) if self._curr_ma_max is not None else None,
                "power_w_avg": round(self._power_w_sum / self._power_w_count, 3) if self._power_w_count else None,
                "power_w_max": round(self._power_w_max, 3) if self._power_w_max is not None else None,
                "total_mah": round(self._cum_mah, 2),
                "total_wh": round(self._cum_wh, 3),
                "est_rem_hours": self._est_rem_hours,
                "ina219_fault_events": self._ina219_fault_events,
            },
            "uart": {
                "uptime_pct": round(uart_up_pct, 2),
                "sample_rx_total": total_samples,
                "packet_drops_total": total_drops,
                "packet_loss_pct": round(loss_pct, 4),
                "queue_drops_total": diag.queue_drops,
                "malformed_json_total": max(self._malformed_total, diag.malformed_json_count),
                "uart_reconnects": diag.uart_reconnect_count,
                "esp32_reboots": diag.esp32_reboot_count,
                "avg_sample_rate_hz": round(avg_hz, 2),
                "max_packet_gap_ms": round(max(self._max_gap_ms, diag.max_packet_gap_ms), 1),
                "ping_total": self._ping_total,
                "ping_ok": self._ping_ok_count,
                "ping_fail": self._ping_fail_count,
                "ping_rtt_avg_ms": round(avg_rtt, 2) if avg_rtt is not None else None,
                "ping_rtt_max_ms": round(self._ping_rtt_max_ms, 2) if self._ping_rtt_max_ms is not None else None,
            },
            "sensor": {
                "active_uptime_pct": round(sensor_up_pct, 2),
                "finger_on_pct": round(finger_pct, 2),
                "saturated_samples": self._saturated_total,
                "zero_samples": self._zero_total,
                "sensor_switches": diag.sensor_switch_count,
                "i2c0_errors": diag.i2c0_errors,
                "i2c1_errors": diag.i2c1_errors,
                "i2c0_recoveries": diag.i2c0_recoveries,
                "i2c1_recoveries": diag.i2c1_recoveries,
                "fifo_overflows": diag.fifo_overflows,
                "brownout_resets": diag.brownout_resets,
                "last_free_heap_bytes": diag.esp32_free_heap_bytes,
            },
            "host": {
                "cpu_temp_avg_c": round(self._cpu_temp_sum / self._cpu_temp_count, 1) if self._cpu_temp_count else None,
                "cpu_temp_max_c": round(self._cpu_temp_max_c, 1) if self._cpu_temp_max_c is not None else None,
                "cpu_pct_avg": round(self._cpu_pct_sum / self._cpu_pct_count, 1) if self._cpu_pct_count else None,
                "ram_pct_max": round(self._ram_pct_max, 1) if self._ram_pct_max is not None else None,
                "ui_fps_avg": round(self._ui_fps_sum / self._ui_fps_count, 1) if self._ui_fps_count else None,
                "throttled_last": self._throttled_raw,
                "undervoltage_ever": self._undervoltage_ever,
                "throttled_ever": self._throttled_ever,
            },
        }
        verdict, findings = evaluate_endurance_verdict(summary)
        summary["verdict"] = verdict
        summary["findings"] = findings
        return summary

    def _write_summary_locked(self, *, status: str, stop_reason: str) -> dict[str, Any]:
        summary = self._build_summary_locked(status=status, stop_reason=stop_reason)
        if self._session_dir is not None:
            try:
                _atomic_write_json(self._session_dir / "summary.json", summary)
            except OSError as exc:
                logger.warning("Failed to write endurance summary.json: %s", exc)
        return summary

    def finalize(
        self,
        reason: str = "manual_stop",
        *,
        now_mono: float | None = None,
    ) -> dict[str, Any]:
        """Flush partial interval, fsync/close CSV & events, write summary.json & report.html."""
        with self._lock:
            if not self._started:
                return {}
            if self._finalized:
                return self._build_summary_locked(status="completed", stop_reason=reason)
            t_mono = time.monotonic() if now_mono is None else float(now_mono)
            if self._iv_ticks > 0 or self._iv_sample_count > 0:
                self._write_interval_row_locked(t_mono)
            self._finished_utc = _utc_now_iso()
            self._write_event_locked(
                "session_finished",
                {
                    "reason": reason,
                    "discharge_hours": round(self._discharge_elapsed_s / 3600.0, 3),
                    "total_mah": round(self._cum_mah, 2),
                },
                fsync=True,
            )
            summary = self._write_summary_locked(status="completed", stop_reason=reason)
            self._finalized = True

            for handle in (self._csv_file, self._events_file):
                if handle is not None:
                    try:
                        _safe_fsync(handle)
                        handle.close()
                    except Exception:
                        pass
            self._csv_file = None
            self._csv_writer = None
            self._events_file = None
            session_dir = self._session_dir

        if session_dir is not None:
            try:
                if self._report_generator is not None:
                    self._report_generator(session_dir)
                else:
                    from vitalsense5.tools.endurance_report import generate_html_report

                    generate_html_report(session_dir)
            except Exception as exc:
                logger.warning("Failed to generate endurance report.html: %s", exc)
        logger.info("Endurance test finalized (%s): %s", reason, session_dir)
        return summary

    def live_status_text(self) -> str:
        """Detailed single-line live status string for Developer Diagnostics."""
        with self._lock:
            if not self._started or self._finalized:
                return "Idle"
            hrs = self._discharge_elapsed_s / 3600.0
            st = self._last_status
            diag = self._last_diag
            eta = f"{self._est_rem_hours:.1f}h" if self._est_rem_hours is not None else "--"
            drops = max(self._uart_drops_total, diag.uart_packet_drops)
            phase_label = {
                "armed_charging": "ARMED (unplug to start t=0)",
                "discharging": "RUNNING",
                "paused_charging": "PAUSED (charging)",
            }.get(self._phase, "WAITING")
            return (
                f"{phase_label} | {hrs:.2f}h (ETA {eta}) | "
                f"{st.battery_voltage:.2f}V {diag.battery_current_ma:.0f}mA {st.battery_percent}% | "
                f"{self._cum_mah:.0f}mAh | Drops:{drops} | Cut:{self._critical_shutdown_pct}%"
            )

    def live_hud_text(self) -> str:
        """Compact endurance suffix for MainScreen Debug HUD."""
        with self._lock:
            if not self._started or self._finalized:
                return ""
            hrs = self._discharge_elapsed_s / 3600.0
            eta = f"{self._est_rem_hours:.1f}h" if self._est_rem_hours is not None else "--"
            tag = "ARM" if self._phase == "armed_charging" else "END"
            return f"{tag}:{hrs:.2f}h ETA:{eta} {self._cum_mah:.0f}mAh"


__all__ = [
    "CSV_COLUMNS",
    "DEFAULT_PACK_NOMINAL_MAH",
    "DEFAULT_PACK_NOMINAL_WH",
    "EnduranceSessionLogger",
    "collect_host_metrics",
    "decode_rpi_throttled_mask",
    "evaluate_endurance_verdict",
    "format_summary_brief",
    "load_latest_endurance_summary",
    "resolve_default_endurance_dir",
]
