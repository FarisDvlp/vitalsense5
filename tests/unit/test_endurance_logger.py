"""Comprehensive tests for overnight idle battery endurance & integrity logging."""

from __future__ import annotations

import csv
import hashlib
import json
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any

import pytest
from PyQt6.QtWidgets import QApplication

from vitalsense5.adapters import (
    DesktopMockSystemControl,
    InMemorySettingsStore,
    MockSessionCommandHandler,
    MockVitalDataAdapter,
)
from vitalsense5.backend import (
    EnduranceSessionLogger,
    SerialVitalAdapter,
    decode_rpi_throttled_mask,
    evaluate_endurance_verdict,
    format_summary_brief,
    load_latest_endurance_summary,
)
from vitalsense5.contracts import (
    ConnectionState,
    DeviceStatus,
    DiagnosticsSnapshot,
    SensorState,
)
from vitalsense5.main import create_app
from vitalsense5.screens.settings_screen import SettingsCoordinator
from vitalsense5.tools.endurance_report import generate_html_report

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


# ---------------------------------------------------------------------------
# 1. Prebuilt ESP32-S3 Firmware & Metadata Integrity
# ---------------------------------------------------------------------------


def test_prebuilt_firmware_metadata_matches_binary() -> None:
    fw_bin = REPO_ROOT / "firmware" / "prebuilt" / "firmware.bin"
    meta_path = REPO_ROOT / "firmware" / "prebuilt" / "metadata.json"
    assert fw_bin.is_file()
    assert meta_path.is_file()

    raw = fw_bin.read_bytes()
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["size_bytes"] == len(raw)
    assert meta["md5"] == hashlib.md5(raw).hexdigest().lower()
    assert meta["sha256"] == hashlib.sha256(raw).hexdigest().lower()


# ---------------------------------------------------------------------------
# 2. SerialVitalAdapter Extended Telemetry, Legacy Compat & Interval Metrics
# ---------------------------------------------------------------------------


def test_serial_adapter_extended_and_legacy_telemetry_parsing() -> None:
    adapter = SerialVitalAdapter(sample_rate_hz=200.0, window_seconds=5.0)

    # Legacy "t" packet (missing new keys) must remain 100% compatible
    adapter.ingest_ndjson_line(
        json.dumps(
            {
                "type": "t",
                "up": 10,
                "src": "onboard",
                "clip": 0,
                "ob": 1,
                "f": 1,
                "v": 8.20,
                "i": 380.5,
                "soc": 90,
                "chg": 0,
                "drp": 0,
            }
        )
    )
    snap_legacy = adapter.diagnostics_snapshot()
    assert snap_legacy.ina219_ok is None
    assert snap_legacy.i2c0_errors == 0
    assert snap_legacy.esp32_free_heap_bytes == 0
    assert snap_legacy.telemetry_rx_count == 1

    # Extended "t" packet with new firmware fields
    adapter.ingest_ndjson_line(
        json.dumps(
            {
                "type": "t",
                "up": 12,
                "src": "clip",
                "clip": 1,
                "ob": 1,
                "f": 1,
                "v": 8.15,
                "i": 410.0,
                "soc": 88,
                "chg": 0,
                "drp": 2,
                "ina": 1,
                "i2c0e": 1,
                "i2c1e": 3,
                "i2c0r": 0,
                "i2c1r": 1,
                "ovf": 4,
                "brn": 1,
                "heap": 240128,
            }
        )
    )
    snap = adapter.diagnostics_snapshot()
    assert snap.telemetry_rx_count == 2
    assert snap.ina219_ok is True
    assert snap.i2c0_errors == 1
    assert snap.i2c1_errors == 3
    assert snap.i2c0_recoveries == 0
    assert snap.i2c1_recoveries == 1
    assert snap.fifo_overflows == 4
    assert snap.brownout_resets == 1
    assert snap.esp32_free_heap_bytes == 240128
    assert snap.sensor_switch_count == 1

    # ESP32 reboot detection via uptime regression (12s -> 1s)
    adapter.ingest_ndjson_line(
        json.dumps({"type": "t", "up": 1, "src": "clip", "v": 8.12, "soc": 87, "chg": 0})
    )
    assert adapter.diagnostics_snapshot().esp32_reboot_count == 1


def test_serial_adapter_malformed_json_and_pop_interval_metrics() -> None:
    adapter = SerialVitalAdapter(sample_rate_hz=200.0, window_seconds=5.0)
    adapter.ingest_ndjson_line("{not valid json")
    adapter.ingest_ndjson_line("[1, 2, 3]")

    for seq in range(5):
        adapter.ingest_ndjson_line(
            json.dumps(
                {
                    "type": "s",
                    "seq": seq,
                    "ts": seq * 5,
                    "r": 100000 + seq * 100,
                    "ir": 120000 + seq * 50,
                    "src": "onboard",
                    "f": 1,
                }
            )
        )
    # Introduce 2 dropped packets (seq 5, 6 missing) + 1 saturated + 1 zero sample
    adapter.ingest_ndjson_line(
        json.dumps({"type": "s", "seq": 7, "ts": 35, "r": 261000, "ir": 120000, "src": "onboard", "f": 1})
    )
    adapter.ingest_ndjson_line(
        json.dumps({"type": "s", "seq": 8, "ts": 40, "r": 0, "ir": 1000, "src": "onboard", "f": 0})
    )

    stats = adapter.pop_interval_metrics()
    assert stats["sample_count"] == 7
    assert stats["malformed_json"] == 2
    assert stats["uart_drops"] == 2
    assert stats["saturated_count"] == 1
    assert stats["zero_count"] == 1
    assert stats["finger_on_count"] == 6
    assert stats["ir_min"] == pytest.approx(1000.0)
    assert stats["red_max"] == pytest.approx(261000.0)
    assert stats["effective_sample_rate_hz"] > 100.0

    # Calling pop_interval_metrics again returns clean zeroed accumulator
    stats2 = adapter.pop_interval_metrics()
    assert stats2["sample_count"] == 0
    assert stats2["malformed_json"] == 0
    assert stats2["uart_drops"] == 0


# ---------------------------------------------------------------------------
# 3. EnduranceSessionLogger: Auto-Arming, CSV, Events, Ping, Summary, Report
# ---------------------------------------------------------------------------


def test_decode_rpi_throttled_mask() -> None:
    zero = decode_rpi_throttled_mask("throttled=0x0")
    assert zero["undervoltage_now"] is False
    assert zero["undervoltage_ever"] is False

    mask = decode_rpi_throttled_mask("throttled=0x50005")
    assert mask["undervoltage_now"] is True
    assert mask["throttled_now"] is True
    assert mask["undervoltage_ever"] is True
    assert mask["throttled_ever"] is True


def test_endurance_logger_auto_arming_coulomb_ping_and_offline_report(tmp_path: Path) -> None:
    ping_calls: list[int] = []

    def _fake_ping() -> tuple[bool, str]:
        ping_calls.append(1)
        return True, "ACK get_status"

    logger_obj = EnduranceSessionLogger(
        base_dir=tmp_path,
        interval_s=5.0,
        flush_interval_s=10.0,
        summary_interval_s=10.0,
        ping_interval_s=5.0,
        critical_shutdown_pct=10,
        config_metadata={"test_mode": "unit"},
        ping_fn=_fake_ping,
    )
    session_dir = logger_obj.start(now_mono=100.0)
    assert session_dir.is_dir()

    # 1. Start while charging -> armed_charging (must NOT integrate discharge mAh/Wh)
    st_chg = DeviceStatus(
        uart_state=ConnectionState.CONNECTED,
        esp32_state=ConnectionState.CONNECTED,
        sensor_state=SensorState.OK,
        battery_percent=100,
        battery_voltage=8.40,
        is_charging=True,
        sensor_source="onboard",
    )
    diag_chg = DiagnosticsSnapshot(
        uart_port="/dev/ttyAMA0",
        active_source="onboard",
        onboard_present=True,
        ina219_ok=True,
        battery_voltage_v=8.40,
        battery_current_ma=-500.0,
        battery_percent=100,
        is_charging=True,
        esp32_uptime_s=10,
        esp32_free_heap_bytes=245000,
    )
    logger_obj.record_tick(st_chg, diag_chg, now_mono=101.0)
    logger_obj.record_tick(st_chg, diag_chg, now_mono=102.0)

    # 2. Unplug (chg 1 -> 0) -> auto-transitions to discharging at t=0
    for step in range(1, 13):
        t = 102.0 + step
        st = DeviceStatus(
            uart_state=ConnectionState.CONNECTED,
            esp32_state=ConnectionState.CONNECTED,
            sensor_state=SensorState.OK,
            battery_percent=max(10, 100 - step),
            battery_voltage=8.20 - step * 0.02,
            is_charging=False,
            sensor_source="clip" if step >= 6 else "onboard",
        )
        diag = DiagnosticsSnapshot(
            uart_port="/dev/ttyAMA0",
            active_source="clip" if step >= 6 else "onboard",
            clip_present=step >= 6,
            onboard_present=True,
            finger_detected=True,
            ina219_ok=True,
            battery_voltage_v=st.battery_voltage,
            battery_current_ma=500.0,
            battery_percent=st.battery_percent,
            is_charging=False,
            esp32_uptime_s=12 + step,
            esp32_free_heap_bytes=244000,
            sensor_switch_count=1 if step >= 6 else 0,
            i2c1_recoveries=1 if step >= 8 else 0,
            uart_packet_drops=2 if step >= 10 else 0,
            sample_rx_count=step * 200,
        )
        logger_obj.record_tick(
            st,
            diag,
            interval_stats={
                "sample_count": 200,
                "red_mean": 110000.0,
                "red_std": 120.0,
                "red_min": 109500.0,
                "red_max": 110500.0,
                "ir_mean": 120000.0,
                "ir_std": 150.0,
                "ir_min": 119500.0,
                "ir_max": 120500.0,
                "finger_on_count": 200,
                "saturated_count": 0,
                "zero_count": 0,
                "malformed_json": 0,
                "uart_drops": 2 if step == 10 else 0,
                "max_gap_ms": 6.5,
                "effective_sample_rate_hz": 200.0,
            },
            ui_fps=60.0,
            now_mono=t,
        )
        if step == 6:
            time.sleep(0.05)  # allow async ping thread to complete

    summary = logger_obj.finalize(reason="manual_stop", now_mono=115.0)
    assert summary["status"] == "completed"
    assert summary["stop_reason"] == "manual_stop"
    assert summary["power"]["start_soc_pct"] == 99
    assert summary["power"]["total_mah"] > 1.0
    assert summary["power"]["total_wh"] > 0.01
    assert summary["sensor"]["i2c1_recoveries"] == 1
    assert summary["verdict"] in ("WARN", "FAIL")  # I2C recovery triggers at least WARN
    assert len(ping_calls) >= 1

    # Files exist and are parseable
    csv_path = session_dir / "samples.csv"
    ev_path = session_dir / "events.jsonl"
    sum_path = session_dir / "summary.json"
    html_path = session_dir / "report.html"
    assert csv_path.is_file()
    assert ev_path.is_file()
    assert sum_path.is_file()
    assert html_path.is_file()

    with csv_path.open("r", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) >= 2

    event_types = [json.loads(line)["event"] for line in ev_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert "session_started" in event_types
    assert "armed_on_charger" in event_types
    assert "discharge_started" in event_types
    assert "sensor_switched" in event_types
    assert "i2c_recovery" in event_types
    assert "session_finished" in event_types

    # Self-contained offline HTML: inline SVG charts and ZERO external http(s) URLs
    html_text = html_path.read_text(encoding="utf-8")
    assert "<svg" in html_text
    assert re.search(r'(?:src|href)\s*=\s*["\']https?://', html_text, re.IGNORECASE) is None

    # Latest summary loader & brief formatter
    loaded = load_latest_endurance_summary(tmp_path)
    assert loaded is not None
    assert loaded["session_id"] == summary["session_id"]
    brief = format_summary_brief(loaded)
    assert loaded["verdict"] in brief

    # CLI regenerates report cleanly
    import os

    proc = subprocess.run(
        [sys.executable, "-m", "vitalsense5.tools.endurance_report", str(session_dir)],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONPATH": str(REPO_ROOT / "src")},
        timeout=15.0,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "HTML Report" in proc.stdout


def test_evaluate_endurance_verdict_pass_warn_fail() -> None:
    clean = {
        "uart": {"packet_loss_pct": 0.0, "esp32_reboots": 0, "uart_reconnects": 0, "malformed_json_total": 0, "ping_total": 5, "ping_fail": 0},
        "power": {"ina219_fault_events": 0},
        "sensor": {"brownout_resets": 0, "i2c0_recoveries": 0, "i2c1_recoveries": 0, "fifo_overflows": 0, "active_uptime_pct": 100.0},
        "host": {"undervoltage_ever": False, "throttled_ever": False, "cpu_temp_max_c": 52.0},
    }
    verdict, _ = evaluate_endurance_verdict(clean)
    assert verdict == "PASS"

    warn_case = {**clean, "sensor": {**clean["sensor"], "i2c1_recoveries": 1}}
    verdict_w, _ = evaluate_endurance_verdict(warn_case)
    assert verdict_w == "WARN"

    fail_case = {**clean, "uart": {**clean["uart"], "esp32_reboots": 1}}
    verdict_f, _ = evaluate_endurance_verdict(fail_case)
    assert verdict_f == "FAIL"


# ---------------------------------------------------------------------------
# 4. MainWindow: Sustained 10% Safety Shutdown + Endurance Integration
# ---------------------------------------------------------------------------


def test_mainwindow_sustained_10pct_shutdown_finalizes_endurance_log(
    tmp_path: Path, qapp: QApplication
) -> None:
    mock_sys = DesktopMockSystemControl()
    store = InMemorySettingsStore()
    win = create_app(
        vital_port=MockVitalDataAdapter(),
        settings_store=store,
        command_handler=MockSessionCommandHandler(),
        system_control=mock_sys,
        kiosk=False,
        tick_ms=100,
    )
    try:
        win._endurance_base_dir = tmp_path  # noqa: SLF001
        win._critical_batt_sustain_s = 0.2  # noqa: SLF001
        win._critical_batt_countdown_s = 0.1  # noqa: SLF001
        assert store.get_value("power.critical_shutdown_pct") == 10

        session_dir = win.start_endurance_test(base_dir=tmp_path, show_toast=False)
        assert win.is_endurance_running() is True

        # Brief 10% dip (< sustain window) must NOT trigger shutdown
        t0 = time.monotonic()
        st_10 = DeviceStatus(battery_percent=10, battery_voltage=6.80, is_charging=False)
        win._handle_battery_safety(st_10, t0)  # noqa: SLF001
        win._handle_battery_safety(st_10, t0 + 0.05)  # noqa: SLF001
        assert win._critical_batt_deadline is None  # noqa: SLF001
        assert "shutdown" not in mock_sys.actions_triggered

        # Recover above 10% resets sustain timer
        st_15 = DeviceStatus(battery_percent=15, battery_voltage=7.00, is_charging=False)
        win._handle_battery_safety(st_15, t0 + 0.08)  # noqa: SLF001
        assert win._critical_batt_sustain_since is None  # noqa: SLF001

        # Sustained 10% (>= 0.2s) enters countdown, then after 0.1s finalizes log & shuts down
        win._handle_battery_safety(st_10, t0 + 0.10)  # noqa: SLF001
        win._handle_battery_safety(st_10, t0 + 0.35)  # noqa: SLF001
        assert win._critical_batt_deadline is not None  # noqa: SLF001
        assert "shutdown" not in mock_sys.actions_triggered

        win._handle_battery_safety(st_10, t0 + 0.50)  # noqa: SLF001
        assert "shutdown" in mock_sys.actions_triggered
        assert win.is_endurance_running() is False

        summary = json.loads((session_dir / "summary.json").read_text(encoding="utf-8"))
        assert summary["stop_reason"] == "safety_shutdown_10pct"
        assert (session_dir / "report.html").is_file()
    finally:
        win.close()


def test_mainwindow_settings_ui_endurance_toggle_and_debug_hud(
    tmp_path: Path, qapp: QApplication
) -> None:
    store = InMemorySettingsStore()
    win = create_app(
        vital_port=MockVitalDataAdapter(),
        settings_store=store,
        system_control=DesktopMockSystemControl(),
        kiosk=False,
        tick_ms=100,
    )
    try:
        win._endurance_base_dir = tmp_path  # noqa: SLF001

        # Update critical shutdown threshold via SettingsCoordinator
        win.settings_store = store  # type: ignore[attr-defined]
        store.update_setting("power.critical_shutdown_pct", 12)
        win.settings_coordinator.handle_setting_changed("power.critical_shutdown_pct", 12)
        assert win._critical_batt_pct == pytest.approx(12.0)  # noqa: SLF001

        # Toggle endurance test ON via diag.endurance_toggle action
        win.settings_coordinator.execute_action("diag.endurance_toggle")
        assert win.is_endurance_running() is True

        # Debug HUD shows endurance suffix when enabled
        win.show()
        win.main_screen.set_debug_hud_enabled(True)
        win.refresh_diagnostics_now()
        assert "END:" in win.main_screen.lbl_debug_hud.text() or "ARM:" in win.main_screen.lbl_debug_hud.text()

        # format_diagnostics includes endurance keys and INA219 health
        formatted = SettingsCoordinator.format_diagnostics(
            DiagnosticsSnapshot(ina219_ok=False, i2c1_errors=2, i2c1_recoveries=1),
            59.0,
            endurance_status="RUNNING | 1.20h",
            endurance_last_run="PASS | 8.50h",
        )
        assert "INA219: FAULT" in formatted["diag.power"]
        assert "I2C err:0/2" in formatted["diag.sensors"]
        assert formatted["diag.endurance_status"] == "RUNNING | 1.20h"
        assert formatted["diag.endurance_last_run"] == "PASS | 8.50h"

        # Toggle endurance test OFF cleanly
        win.settings_coordinator.execute_action("diag.endurance_toggle")
        assert win.is_endurance_running() is False
    finally:
        win.close()
