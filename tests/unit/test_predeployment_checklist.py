"""Verification tests for VitalSense5 pre-deployment checklist items (3.2 through 5)."""

from __future__ import annotations

from datetime import datetime
import json
import logging
import math
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Any

import numpy as np
import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from vitalsense5.adapters import (
    DesktopMockSystemControl,
    InMemoryPatientStore,
    InMemorySettingsStore,
    JsonSettingsStore,
    LinuxRPiSystemControl,
    MockSessionCommandHandler,
    MockVitalDataAdapter,
)
from vitalsense5.adapters.settings_store import hash_pin, verify_pin
from vitalsense5.algorithms import PPGEdgePipeline
from vitalsense5.algorithms.core import morphology, preprocessing
from vitalsense5.backend.serial_vital_adapter import (
    SerialVitalAdapter,
    _SlidingWindowMax,
)
from vitalsense5.contracts import (
    AlarmLevel,
    CloudState,
    ConnectionState,
    DeviceStatus,
    SensorState,
)
from vitalsense5.logging_setup import _sys_excepthook, configure_logging
from vitalsense5.main import _resolve_dev_mode, _resolve_vital_adapter, create_app
from vitalsense5.screens.main_window import check_system_clock_integrity

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    assert isinstance(app, QApplication)
    prev_qss = app.styleSheet()
    yield app
    app.setStyleSheet(prev_qss)


def _synthetic_ppg(duration_sec: float = 60.0, fs: float = 200.0, *, inverted: bool = False) -> np.ndarray:
    n_samples = int(round(duration_sec * fs))
    period = int(round(fs * 0.8))  # 75 bpm
    t_beat = np.linspace(0.0, 1.0, period, endpoint=False)
    beat = np.exp(-0.5 * ((t_beat - 0.20) / 0.05) ** 2) + 0.35 * np.exp(
        -0.5 * ((t_beat - 0.45) / 0.08) ** 2
    )
    beat = (beat - beat.min()) / (beat.max() - beat.min())
    raw = np.tile(beat, n_samples // period + 2)[:n_samples]
    t = np.linspace(0.0, duration_sec, n_samples, endpoint=False)
    resp = 0.08 * np.sin(2.0 * math.pi * 0.25 * t)
    ac = (raw + resp) * 400.0
    return (120000.0 - ac) if inverted else (120000.0 + ac)


# ---------------------------------------------------------------------------
# 3.2.1 Optical Polarity Inversion
# ---------------------------------------------------------------------------

def test_3_2_1_inverted_max30102_optical_polarity_passes_sqi() -> None:
    pipeline = PPGEdgePipeline(fs=200.0, use_pure_python=True)
    inverted_raw = _synthetic_ppg(duration_sec=60.0, fs=200.0, inverted=True)
    res = pipeline.process_window(inverted_raw, fs=200.0)
    assert res["polarity_inverted"] is True
    assert res["sqi"]["is_valid"] is True
    assert res["sqi"]["skewness"] > 0.05
    assert res["is_valid"] is True
    assert res["prv"]["is_valid"] is True

    upright_raw = _synthetic_ppg(duration_sec=60.0, fs=200.0, inverted=False)
    res_up = pipeline.process_window(upright_raw, fs=200.0)
    assert res_up["polarity_inverted"] is False
    assert res_up["sqi"]["is_valid"] is True


# ---------------------------------------------------------------------------
# 3.2.2 1 Hz Telemetry "f":0 Must Not Bypass 250ms Finger-Off Debounce
# ---------------------------------------------------------------------------

def test_3_2_2_telemetry_f0_does_not_wipe_buffer_during_50ms_transient() -> None:
    adapter = SerialVitalAdapter(sample_rate_hz=200.0, window_seconds=10.0)
    for seq in range(200):
        adapter.ingest_ndjson_line(
            json.dumps({"type": "s", "seq": seq, "ts": seq * 5, "r": 90000, "ir": 120000, "src": "clip", "f": 1})
        )
    assert len(adapter._ir_buffer) == 200  # noqa: SLF001

    # 50 ms transient dip (10 samples @ 200 Hz) + coinciding 1 Hz telemetry f=0
    for seq in range(200, 210):
        adapter.ingest_ndjson_line(
            json.dumps({"type": "s", "seq": seq, "ts": seq * 5, "r": 1000, "ir": 1000, "src": "clip", "f": 0})
        )
    adapter.ingest_ndjson_line(
        json.dumps({"type": "t", "up": 5, "src": "clip", "f": 0, "v": 8.0, "soc": 80, "chg": 0})
    )
    assert adapter.device_status().sensor_state != SensorState.FINGER_OFF
    assert len(adapter._ir_buffer) == 200  # noqa: SLF001


# ---------------------------------------------------------------------------
# 3.3.1 & 3.3.2 & 3.3.3 Clinical Safety & Failure Modes
# ---------------------------------------------------------------------------

def test_3_3_2_heartbeat_timeout_blind_spot_on_initial_boot() -> None:
    def _fail_open(port: str, baudrate: int, timeout: float = 0.5) -> Any:
        raise OSError("Port absent")

    adapter = SerialVitalAdapter(
        port="/nonexistent/ttyAMA0",
        baudrate=460800,
        heartbeat_timeout_s=0.5,
        startup_grace_s=0.5,
        serial_factory=_fail_open,
    )
    adapter.start()
    try:
        assert adapter.device_status().uart_state == ConnectionState.RECONNECTING
        time.sleep(0.65)
        st = adapter.device_status()
        assert st.uart_state == ConnectionState.DISCONNECTED
        assert st.esp32_state == ConnectionState.DISCONNECTED
    finally:
        adapter.stop()


def test_3_3_3_settings_audio_labeled_visual_only() -> None:
    store = InMemorySettingsStore()
    defn = store.get_definition("alarms.audio_enabled")
    assert "visual-only" in defn.label.lower()
    assert "visual-only" in defn.description.lower()


# ---------------------------------------------------------------------------
# 3.4.1, 3.4.2, 3.4.3, 3.4.4 RPi 5 Provisioning, Restart, Cursor, Packaging
# ---------------------------------------------------------------------------

def test_3_4_1_deployment_files_exist_with_required_directives() -> None:
    svc = (REPO_ROOT / "deploy" / "vitalsense5.service").read_text(encoding="utf-8")
    assert "Restart=always" in svc
    assert "KillSignal=SIGTERM" in svc
    assert "TimeoutStopSec=15" in svc
    assert (REPO_ROOT / "deploy" / "99-vitalsense5.rules").is_file()
    assert (REPO_ROOT / "deploy" / "90-vitalsense5-power.rules").is_file()
    assert (REPO_ROOT / "deploy" / "vitalsense5-sudoers").is_file()
    assert (REPO_ROOT / "deploy" / "RPI5_SETUP.md").is_file()


def test_3_4_2_linux_restart_under_python_m_and_systemd(monkeypatch: pytest.MonkeyPatch) -> None:
    ctrl = LinuxRPiSystemControl()
    monkeypatch.setattr(sys, "argv", ["/opt/vitalsense5/src/vitalsense5/__main__.py", "--kiosk"])
    argv = ctrl._build_restart_argv()  # noqa: SLF001
    assert argv == [sys.executable, "-m", "vitalsense5", "--kiosk"]

    monkeypatch.setenv("INVOCATION_ID", "test-systemd-invocation")
    with pytest.raises(SystemExit) as exc_info:
        ctrl.restart_application()
    assert exc_info.value.code == 42


def test_3_4_3_kiosk_mode_hides_and_restores_cursor(qapp: QApplication) -> None:
    win = create_app(vital_port=MockVitalDataAdapter(), kiosk=False, tick_ms=100)
    try:
        win.set_kiosk_mode(True)
        cur = QApplication.overrideCursor()
        assert cur is not None
        assert cur.shape() == Qt.CursorShape.BlankCursor

        win.set_kiosk_mode(False)
        assert QApplication.overrideCursor() is None
    finally:
        win.close()


def test_3_4_4_pyproject_packaging_and_pytest_config() -> None:
    text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert 'pythonpath = ["src", "."]' in text
    assert "PyQt6>=6.4" in text
    assert "assets/fonts/*.ttf" in text
    assert "assets/icons/*.svg" in text


# ---------------------------------------------------------------------------
# 4.1.1 & 4.1.2 Low-Battery Auto-Shutdown & Power Return Codes
# ---------------------------------------------------------------------------

def test_4_1_1_critical_low_battery_flushes_recording_and_shuts_down(qapp: QApplication) -> None:
    mock_vp = MockVitalDataAdapter()
    mock_sys = DesktopMockSystemControl()
    cmd_handler = MockSessionCommandHandler()
    win = create_app(
        vital_port=mock_vp,
        command_handler=cmd_handler,
        system_control=mock_sys,
        kiosk=False,
        tick_ms=100,
    )
    try:
        win._critical_batt_countdown_s = 0.05  # noqa: SLF001
        win._on_record_clicked()  # noqa: SLF001
        assert win._recording_active is True  # noqa: SLF001

        # Uninitialized 0% / 0.0V must NOT trigger shutdown
        win._handle_battery_safety(  # noqa: SLF001
            DeviceStatus(battery_percent=0, battery_voltage=0.0, is_charging=False),
            time.monotonic(),
        )
        assert "shutdown" not in mock_sys.actions_triggered

        # Critical 4% / 6.1V triggers countdown -> flushes recording & calls shutdown
        t0 = time.monotonic()
        crit_status = DeviceStatus(battery_percent=4, battery_voltage=6.1, is_charging=False)
        win._handle_battery_safety(crit_status, t0)  # noqa: SLF001
        assert "shutdown" not in mock_sys.actions_triggered

        win._handle_battery_safety(crit_status, t0 + 0.1)  # noqa: SLF001
        assert win._recording_active is False  # noqa: SLF001
        assert "shutdown" in mock_sys.actions_triggered
    finally:
        win.close()


def test_4_1_2_power_action_checks_returncode(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fake_run_fail(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args[0], returncode=1, stdout="", stderr="Access denied")

    monkeypatch.setattr(subprocess, "run", _fake_run_fail)
    ctrl = LinuxRPiSystemControl()
    ok_r, msg_r = ctrl.reboot_device()
    ok_s, msg_s = ctrl.shutdown_device()
    assert ok_r is False and "Access denied" in msg_r
    assert ok_s is False and "Access denied" in msg_s


# ---------------------------------------------------------------------------
# 4.2.1, 4.2.2, 4.2.3, 4.2.4 UART Drops, Non-Blocking TX, ESP32 ACK, Persisted Settings
# ---------------------------------------------------------------------------

def test_4_2_1_uart_seq_packet_drop_monitoring() -> None:
    adapter = SerialVitalAdapter(sample_rate_hz=200.0, window_seconds=5.0)
    adapter.ingest_ndjson_line(json.dumps({"type": "s", "seq": 10, "ts": 50, "r": 90000, "ir": 120000, "src": "clip", "f": 1}))
    # Drop 10 packets (11..20 missing)
    adapter.ingest_ndjson_line(json.dumps({"type": "s", "seq": 21, "ts": 105, "r": 90000, "ir": 120000, "src": "clip", "f": 1}))
    diag = adapter.diagnostics_snapshot()
    assert diag.uart_packet_drops == 10


def test_4_2_2_settings_uart_tx_runs_off_gui_thread(qapp: QApplication) -> None:
    main_tid = threading.get_ident()
    call_tids: list[int] = []
    done_evt = threading.Event()

    class _SlowHwAdapter(MockVitalDataAdapter):
        def send_sensor_mode(self, mode: str) -> tuple[bool, str]:
            call_tids.append(threading.get_ident())
            time.sleep(0.05)
            done_evt.set()
            return True, f"ACK {mode}"

        def send_led_current(self, red_pa: int, ir_pa: int) -> tuple[bool, str]:
            return True, "ACK led"

        def send_ir_threshold(self, threshold: int) -> tuple[bool, str]:
            return True, "ACK thresh"

        def send_reset_sensor(self) -> tuple[bool, str]:
            return True, "ACK reset"

        def request_status(self) -> tuple[bool, str]:
            return True, "ACK status"

        def reconfigure_pipeline(self, **kwargs: Any) -> None:
            return None

    win = create_app(vital_port=_SlowHwAdapter(), kiosk=False, tick_ms=100)
    try:
        t0 = time.monotonic()
        win.settings_coordinator.handle_setting_changed("sensor.mode", "Finger Clip")
        elapsed = time.monotonic() - t0
        # GUI thread returns immediately without blocking on 50ms UART wait
        assert elapsed < 0.04
        assert done_evt.wait(timeout=1.0)
        QApplication.processEvents()
        assert len(call_tids) == 1
        assert call_tids[0] != main_tid
    finally:
        win.close()


def test_4_2_3_esp32_firmware_defers_ack_until_core1_executes() -> None:
    uart_src = (REPO_ROOT / "firmware" / "src" / "uart_comms.cpp").read_text(encoding="utf-8")
    main_src = (REPO_ROOT / "firmware" / "src" / "main.cpp").read_text(encoding="utf-8")
    assert "g_cmdAckQueue" in uart_src
    assert "cmd_queue_full" in uart_src
    assert "g_cmdAckQueue" in main_src
    assert "formatCommandResultAck" in main_src


def test_4_2_4_persisted_serial_settings_respected_on_boot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("VITALSENSE5_SERIAL", raising=False)
    monkeypatch.delenv("VITALSENSE5_SERIAL_PORT", raising=False)
    monkeypatch.delenv("VITALSENSE5_BAUDRATE", raising=False)

    cfg = tmp_path / "settings.json"
    store = JsonSettingsStore(path=cfg)
    store.update_setting("source.adapter_mode", "Serial (ESP32)")
    store.update_setting("source.serial_port", "/dev/ttyUSB9")
    store.update_setting("source.baudrate", "230400")

    reloaded = JsonSettingsStore(path=cfg)
    adapter = _resolve_vital_adapter(
        patient_store=InMemoryPatientStore(),
        settings_store=reloaded,
    )
    assert isinstance(adapter, SerialVitalAdapter)
    assert adapter._port == "/dev/ttyUSB9"  # noqa: SLF001
    assert adapter._baudrate == 230400  # noqa: SLF001


# ---------------------------------------------------------------------------
# 4.3 Operator UX, Time Integrity, Local Cloud Pill & Kiosk Security
# ---------------------------------------------------------------------------

def test_4_3_1_decoupled_per_vital_validity_and_fast_warmup_bpm() -> None:
    adapter = SerialVitalAdapter(sample_rate_hz=200.0, window_seconds=60.0)
    # Feed 8s of PPG (below 60s full window, above 5s fast warm-up threshold)
    sig_8s = _synthetic_ppg(duration_sec=8.0, fs=200.0, inverted=True)
    for idx, ir_val in enumerate(sig_8s):
        adapter.ingest_ndjson_line(
            json.dumps({"type": "s", "seq": idx, "ts": idx * 5, "r": 90000, "ir": int(round(ir_val)), "src": "clip", "f": 1})
        )
    assert "Calibrating: 8s / 20s" in adapter.device_status().status_message
    adapter.run_inference_once()
    fast_vitals = adapter.latest_vitals()
    assert fast_vitals.bpm is not None
    assert 65 <= fast_vitals.bpm <= 85

    # Partial pipeline result: RR invalid must NOT blank out valid PRV/BP/BPM
    adapter._apply_pipeline_result(  # noqa: SLF001
        {
            "is_valid": True,
            "status": "RR:POOR_FIDUCIALS",
            "sqi": {"is_valid": True, "relative_power": 0.85, "status": "VALID"},
            "rr": {"is_valid": False, "rr_bpm": 0.0},
            "prv": {"is_valid": True, "rmssd": 48.2, "mean_ppi": 800.0},
            "bp": {"is_valid": True, "sbp_mmHg": 118.0, "dbp_mmHg": 76.0},
            "total_latency_ms": 12.0,
        }
    )
    vitals = adapter.latest_vitals()
    assert vitals.rr_brpm is None
    assert vitals.prv_rmssd_ms == pytest.approx(48.2)
    assert vitals.bp_sys_mmhg == 118
    assert vitals.bpm == 75


def test_4_3_2_rtc_clock_integrity_warning(qapp: QApplication) -> None:
    ok, msg = check_system_clock_integrity(now=datetime(2020, 1, 1, 0, 0))
    assert ok is False
    assert "2020-01-01" in msg

    win = create_app(vital_port=MockVitalDataAdapter(), kiosk=False, tick_ms=100)
    try:
        win.show()
        QApplication.processEvents()
        assert win._check_clock_on_startup(now=datetime(1970, 1, 1)) is False  # noqa: SLF001
        assert win.toast_banner.isVisible()
        assert "1970-01-01" in win.toast_banner.text()
    finally:
        win.close()


def test_4_3_3_and_4_3_4_local_pill_dev_default_hashed_pin_and_f11_guard(
    tmp_path: Path, qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("VITALSENSE5_DEV", raising=False)
    assert _resolve_dev_mode() is True  # dev mode kept ON by default

    # Salted PIN hash persisted to JSON (never plaintext dev.pin_code)
    cfg = tmp_path / "settings.json"
    store = JsonSettingsStore(path=cfg)
    store.update_setting("dev.pin_code", "2468")
    raw_json = json.loads(cfg.read_text(encoding="utf-8"))
    assert "dev.pin_code" not in raw_json["values"]
    assert str(raw_json["values"]["dev.pin_hash"]).startswith("sha256$")
    reloaded = JsonSettingsStore(path=cfg)
    assert reloaded.verify_developer_pin("2468") is True
    assert reloaded.verify_developer_pin("5555") is False
    assert verify_pin("1234", hash_pin("1234")) is True

    # Local-first header badge on serial/hardware mode + F11 guarded when PIN enabled & dev locked
    store.update_setting("dev.pin_enabled", True)
    serial_vp = SerialVitalAdapter(
        port="/nonexistent/ttyAMA0",
        serial_factory=lambda _p, _b, timeout=0.5: (_ for _ in ()).throw(OSError("absent")),
    )
    win = create_app(vital_port=serial_vp, settings_store=store, dev_mode=False, kiosk=False, tick_ms=100)
    try:
        win.main_screen.header_bar.update_device_status(DeviceStatus(cloud_state=CloudState.OFFLINE))
        assert win.main_screen.header_bar.lbl_cloud_status.text() == "LOCAL"

        QTest.keyClick(win, Qt.Key.Key_F11)
        QApplication.processEvents()
        assert not win._kiosk  # noqa: SLF001
    finally:
        win.close()


# ---------------------------------------------------------------------------
# 4.4 Rotating File Logging & Crash Hook
# ---------------------------------------------------------------------------

def test_4_4_rotating_log_and_crash_hook(tmp_path: Path) -> None:
    log_file = configure_logging(log_dir=tmp_path, install_hooks=False)
    logging.getLogger("vitalsense5.test").warning("Checklist log verification entry")
    for h in logging.getLogger().handlers:
        h.flush()
    assert log_file.is_file()
    assert "Checklist log verification entry" in log_file.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 5. P2 Performance Optimizations
# ---------------------------------------------------------------------------

def test_5_2_o1_sliding_window_max_matches_naive() -> None:
    rng = np.random.default_rng(42)
    vals = rng.uniform(0.0, 100.0, size=1000)
    maxlen = 50
    tracker = _SlidingWindowMax(maxlen)
    buf: list[float] = []
    for v in vals:
        buf.append(float(v))
        if len(buf) > maxlen:
            buf.pop(0)
        assert tracker.push(float(v)) == pytest.approx(max(buf))


def test_5_4_edge_pipeline_deduplicates_filtfilt_and_peak_detection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from vitalsense5.algorithms.core import sqi

    filt_calls = 0
    fiducial_calls = 0
    template_sqi_calls = 0
    orig_filt = preprocessing.apply_bandpass_filter
    orig_fids = morphology.extract_all_fiducials
    orig_tpl = sqi.compute_beat_template_sqi

    def _spy_filt(*args: Any, **kwargs: Any) -> np.ndarray:
        nonlocal filt_calls
        filt_calls += 1
        return orig_filt(*args, **kwargs)

    def _spy_fids(*args: Any, **kwargs: Any) -> Any:
        nonlocal fiducial_calls
        fiducial_calls += 1
        return orig_fids(*args, **kwargs)

    def _spy_tpl(*args: Any, **kwargs: Any) -> Any:
        nonlocal template_sqi_calls
        template_sqi_calls += 1
        return orig_tpl(*args, **kwargs)

    monkeypatch.setattr("vitalsense5.algorithms.core.edge_pipeline.apply_bandpass_filter", _spy_filt)
    monkeypatch.setattr("vitalsense5.algorithms.core.preprocessing.apply_bandpass_filter", _spy_filt)
    monkeypatch.setattr("vitalsense5.algorithms.core.edge_pipeline.extract_all_fiducials", _spy_fids)
    monkeypatch.setattr("vitalsense5.algorithms.core.morphology.extract_all_fiducials", _spy_fids)
    monkeypatch.setattr("vitalsense5.algorithms.respiratory_rate.rr_estimator.extract_all_fiducials", _spy_fids)
    monkeypatch.setattr("vitalsense5.algorithms.prv.prv_estimator.extract_all_fiducials", _spy_fids)
    monkeypatch.setattr("vitalsense5.algorithms.blood_pressure.bp_feature_extraction.extract_all_fiducials", _spy_fids)
    monkeypatch.setattr("vitalsense5.algorithms.core.edge_pipeline.compute_beat_template_sqi", _spy_tpl)
    monkeypatch.setattr("vitalsense5.algorithms.core.sqi.compute_beat_template_sqi", _spy_tpl)
    monkeypatch.setattr("vitalsense5.algorithms.respiratory_rate.rr_estimator.compute_beat_template_sqi", _spy_tpl)
    monkeypatch.setattr("vitalsense5.algorithms.prv.prv_estimator.compute_beat_template_sqi", _spy_tpl)
    monkeypatch.setattr("vitalsense5.algorithms.blood_pressure.bp_feature_extraction.compute_beat_template_sqi", _spy_tpl)

    pipeline = PPGEdgePipeline(fs=200.0, use_pure_python=True)
    res = pipeline.process_window(_synthetic_ppg(60.0, 200.0), fs=200.0)
    assert res["is_valid"] is True
    # 2 bandpass calls max: once for 0.5-8.0 Hz and once for 0.08-8.0 Hz (zero duplicates)
    assert filt_calls <= 2
    assert fiducial_calls == 1
    assert template_sqi_calls == 1


def test_4_2_1_rolling_window_packet_drops_persist_until_rotated_out() -> None:
    adapter = SerialVitalAdapter(sample_rate_hz=200.0, window_seconds=5.0)
    # 5s @ 200 Hz = 1000 samples; >5% = >50 drops invalidates window
    for seq in range(500):
        adapter.ingest_ndjson_line(
            json.dumps({"type": "s", "seq": seq, "ts": seq * 5, "r": 90000, "ir": 120000, "src": "clip", "f": 1})
        )
    # Introduce 80 dropped packets (seq jumps from 499 -> 580)
    for seq in range(580, 1080):
        adapter.ingest_ndjson_line(
            json.dumps({"type": "s", "seq": seq, "ts": seq * 5, "r": 90000, "ir": 120000, "src": "clip", "f": 1})
        )
    assert adapter.diagnostics_snapshot().uart_packet_drops == 80

    # Both consecutive inference calls must reject while the 80-packet gap is still in the window
    assert adapter.run_inference_once() is True
    assert adapter.device_status().sensor_state == SensorState.POOR_SIGNAL
    assert "UART_PACKET_LOSS" in adapter.diagnostics_snapshot().sqi_status

    assert adapter.run_inference_once() is True
    assert adapter.device_status().sensor_state == SensorState.POOR_SIGNAL
    assert "UART_PACKET_LOSS" in adapter.diagnostics_snapshot().sqi_status


def test_4_3_1_fast_warmup_bpm_tracks_tachycardia_on_inverted_ppg() -> None:
    adapter = SerialVitalAdapter(sample_rate_hz=200.0, window_seconds=60.0)
    # Synthesize 8s of inverted tachycardia (~160 BPM -> period = 0.375s = 75 samples)
    fs = 200.0
    n_samples = int(8.0 * fs)
    period = 75
    t_beat = np.linspace(0.0, 1.0, period, endpoint=False)
    beat = np.exp(-0.5 * ((t_beat - 0.20) / 0.05) ** 2)
    raw = 120000.0 - np.tile(beat, n_samples // period + 2)[:n_samples] * 400.0
    for idx, ir_val in enumerate(raw):
        adapter.ingest_ndjson_line(
            json.dumps({"type": "s", "seq": idx, "ts": idx * 5, "r": 90000, "ir": int(round(ir_val)), "src": "clip", "f": 1})
        )
    adapter.run_inference_once()
    snap = adapter.latest_vitals()
    assert snap.bpm is not None
    assert 150 <= snap.bpm <= 170


def test_3_4_1_and_4_2_4_systemd_unit_does_not_override_persisted_port_or_baud() -> None:
    svc = (REPO_ROOT / "deploy" / "vitalsense5.service").read_text(encoding="utf-8")
    assert "Environment=VITALSENSE5_SERIAL_PORT=" not in svc
    assert "Environment=VITALSENSE5_BAUDRATE=" not in svc


def test_4_1_2_power_action_falls_back_to_sudo_when_systemctl_denied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        if cmd[0] == "systemctl":
            return subprocess.CompletedProcess(cmd, returncode=1, stdout="", stderr="Polkit unavailable")
        return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    monkeypatch.setattr("vitalsense5.adapters.system_control.shutil.which", lambda name: "/usr/bin/sudo" if name == "sudo" else None)
    ctrl = LinuxRPiSystemControl()
    ok, msg = ctrl.reboot_device()
    assert ok is True
    assert "Rebooting" in msg
    assert any("-n" in c and "reboot" in c for c in calls)


def test_4_4_sys_excepthook_writes_traceback_to_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log_file = configure_logging(log_dir=tmp_path, install_hooks=False)
    monkeypatch.setattr("vitalsense5.logging_setup._ORIG_SYS_EXCEPTHOOK", lambda *_a: None)
    try:
        raise RuntimeError("Simulated crash traceback")
    except RuntimeError:
        exc_type, exc_val, exc_tb = sys.exc_info()
        assert exc_type is not None and exc_val is not None
        _sys_excepthook(exc_type, exc_val, exc_tb)
    text = log_file.read_text(encoding="utf-8")
    assert "Unhandled exception in main thread" in text
    assert "Simulated crash traceback" in text


def test_20s_calibration_completes_while_rolling_buffer_grows_to_60s() -> None:
    adapter = SerialVitalAdapter(
        sample_rate_hz=200.0,
        window_seconds=60.0,
        calibration_seconds=20.0,
    )
    sig_25s = _synthetic_ppg(duration_sec=25.0, fs=200.0, inverted=True)
    for idx, ir_val in enumerate(sig_25s):
        adapter.ingest_ndjson_line(
            json.dumps(
                {
                    "type": "s",
                    "seq": idx,
                    "ts": idx * 5,
                    "r": 90000,
                    "ir": int(round(ir_val)),
                    "src": "clip",
                    "f": 1,
                }
            )
        )
    # At 25s (> 20s calibration, < 60s full buffer), calibration completes and rolling buffer keeps growing
    assert adapter.run_inference_once() is True
    diag = adapter.diagnostics_snapshot()
    assert diag.ir_buffer_len == 5000
    assert diag.ir_buffer_capacity == 12000


def test_streaming_butterworth_normalizer_attenuates_hf_noise_and_inverts_polarity() -> None:
    from vitalsense5.backend.serial_vital_adapter import _StreamingPPGBandpassNormalizer

    norm = _StreamingPPGBandpassNormalizer(
        sample_rate_hz=200.0,
        lowcut_hz=0.5,
        highcut_hz=6.0,
        invert_polarity=True,
    )
    fs = 200.0
    # 1) High-frequency 50 Hz noise (500 ADC amp) should be heavily attenuated by 6 Hz lowpass
    for i in range(600):
        t = i / fs
        norm.push(100000.0 + 500.0 * math.sin(2.0 * math.pi * 50.0 * t))
    hf_env = norm._env  # noqa: SLF001

    norm.reset()
    # 2) In-band 1.2 Hz signal (500 ADC amp) passes with much higher envelope than 50 Hz noise
    for i in range(600):
        t = i / fs
        norm.push(100000.0 + 500.0 * math.sin(2.0 * math.pi * 1.2 * t))
    inband_env = norm._env  # noqa: SLF001
    assert hf_env < inband_env * 0.05

    norm.reset()
    # 3) Inverted MAX30102 pulse (downward ADC dip on systole) produces upward systolic peak
    sig = _synthetic_ppg(duration_sec=6.0, fs=fs, inverted=True)
    out = [norm.push(float(v)) for v in sig]
    steady = out[400:]
    assert max(steady) > abs(min(steady))
    assert max(steady) > 0.35


def test_ppg_canvas_partial_dirty_rect_and_wrap_around(qapp: Any) -> None:
    from vitalsense5.widgets.ppg_canvas import PPGCanvasWidget

    canvas = PPGCanvasWidget(sample_rate_hz=200.0, window_seconds=2.0)
    canvas.show()
    qapp.processEvents()

    # Partial update (no wrap)
    canvas.append_samples([0.1 * math.sin(i * 0.1) for i in range(40)])
    qapp.processEvents()
    assert canvas.sweep_index == 40

    # Wrap past 2.0s (400 samples)
    canvas.append_samples([0.2 * math.sin(i * 0.1) for i in range(420)])
    qapp.processEvents()
    assert canvas.sweep_index == 60
    img = canvas.grab().toImage()
    assert img.width() == canvas.width()
    assert img.height() == canvas.height()
    canvas.close()
