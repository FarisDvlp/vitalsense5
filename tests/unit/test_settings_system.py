"""Comprehensive unit & integration tests for User/Developer SettingsScreen, UART TX, and Persistence."""

from __future__ import annotations

from collections import deque
import json
from pathlib import Path
import threading
import time
from typing import Any

import numpy as np
import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QAbstractButton, QApplication, QLabel, QLineEdit, QPushButton

from vitalsense5.adapters import (
    DesktopMockSystemControl,
    InMemorySettingsStore,
    JsonSettingsStore,
    MockVitalDataAdapter,
    NoOpAlarmAudio,
    compute_vital_alarms,
    thresholds_from_settings,
)
from vitalsense5.algorithms.core.edge_pipeline import PPGEdgePipeline
from vitalsense5.backend import SerialVitalAdapter
from vitalsense5.contracts import (
    AlarmLevel,
    AlarmThresholds,
    DiagnosticsPort,
    HardwareCommandPort,
    SettingScope,
)
from vitalsense5.main import create_app
from vitalsense5.theme import app_base_qss, load_bundled_fonts


@pytest.fixture(scope="module")
def qapp():
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    prev_qss = app.styleSheet() if isinstance(app, QApplication) else ""
    load_bundled_fonts()
    if isinstance(app, QApplication):
        app.setStyleSheet(app_base_qss())
    yield app
    if isinstance(app, QApplication):
        app.setStyleSheet(prev_qss)


class _FakeSerialPipe:
    """In-memory bidirectional serial pipe simulating ESP32-S3 UART1 NDJSON + ACK/ERR."""

    def __init__(self, *, auto_ack: bool = True, fail_cmd: str | None = None) -> None:
        self.auto_ack = auto_ack
        self.fail_cmd = fail_cmd
        self.rx_queue: deque[bytes] = deque()
        self.tx_lines: list[str] = []
        self._cond = threading.Condition()
        self.closed = False

    def feed_rx(self, payload: dict[str, Any]) -> None:
        line = (json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8")
        with self._cond:
            self.rx_queue.append(line)
            self._cond.notify_all()

    def readline(self) -> bytes:
        with self._cond:
            if not self.rx_queue and not self.closed:
                self._cond.wait(timeout=0.05)
            if self.rx_queue:
                return self.rx_queue.popleft()
            return b""

    def write(self, data: bytes) -> int:
        text = data.decode("utf-8").strip()
        self.tx_lines.append(text)
        if self.auto_ack:
            try:
                cmd_obj = json.loads(text)
                cmd = str(cmd_obj.get("cmd", "unknown"))
                if self.fail_cmd is not None and cmd == self.fail_cmd:
                    self.feed_rx({"type": "err", "cmd": cmd, "ok": 0, "err": "out_of_range"})
                else:
                    self.feed_rx({"type": "ack", "cmd": cmd, "ok": 1})
            except Exception:
                pass
        return len(data)

    def flush(self) -> None:
        pass

    def reset_input_buffer(self) -> None:
        pass

    def close(self) -> None:
        with self._cond:
            self.closed = True
            self._cond.notify_all()


# ===========================================================================
# 1. SerialVitalAdapter UART TX, ACK/ERR, Timeout, On-Connect Sync & Diagnostics
# ===========================================================================


def test_serial_adapter_uart_tx_commands_ack_err_and_timeout() -> None:
    pipe = _FakeSerialPipe(auto_ack=True)
    adapter = SerialVitalAdapter(
        port="/dev/ttyAMA0",
        baudrate=460800,
        serial_factory=lambda _p, _b, timeout=0.5: pipe,
    )
    assert isinstance(adapter, HardwareCommandPort)
    assert isinstance(adapter, DiagnosticsPort)

    adapter.configure_hardware_sync(
        sensor_mode="Finger Clip",
        led_red_pa=48,
        led_ir_pa=52,
        ir_threshold=65000,
    )
    adapter.start()
    try:
        # Feed first telemetry packet to trigger on-connect hardware sync
        pipe.feed_rx(
            {
                "type": "t",
                "up": 120,
                "src": "clip",
                "clip": 1,
                "ob": 1,
                "f": 1,
                "v": 8.12,
                "i": 340.0,
                "soc": 88,
                "chg": 0,
                "drp": 2,
            }
        )
        pipe.feed_rx({"type": "s", "seq": 1, "ts": 1000, "r": 62000, "ir": 85000, "src": "clip", "f": 1})

        # Wait for background on-connect sync commands to arrive
        deadline = time.monotonic() + 2.0
        while len(pipe.tx_lines) < 3 and time.monotonic() < deadline:
            time.sleep(0.02)

        synced = [json.loads(line) for line in pipe.tx_lines[:3]]
        assert synced[0] == {"cmd": "set_sensor_mode", "mode": "clip"}
        assert synced[1] == {"cmd": "set_led_current", "red": 48, "ir": 52}
        assert synced[2] == {"cmd": "set_ir_threshold", "threshold": 65000}

        # Explicit commands
        ok, msg = adapter.send_sensor_mode("On-Board")
        assert ok and "ACK" in msg
        assert json.loads(pipe.tx_lines[-1]) == {"cmd": "set_sensor_mode", "mode": "onboard"}

        ok, msg = adapter.send_led_current(40, 44)
        assert ok and "ACK" in msg
        assert json.loads(pipe.tx_lines[-1]) == {"cmd": "set_led_current", "red": 40, "ir": 44}

        ok, msg = adapter.send_ir_threshold(70000)
        assert ok and "ACK" in msg
        assert json.loads(pipe.tx_lines[-1]) == {"cmd": "set_ir_threshold", "threshold": 70000}

        ok, msg = adapter.send_reset_sensor()
        assert ok and "ACK" in msg
        assert json.loads(pipe.tx_lines[-1]) == {"cmd": "reset_sensor"}

        ok, msg = adapter.request_status()
        assert ok and "ACK" in msg
        assert json.loads(pipe.tx_lines[-1]) == {"cmd": "get_status"}

        # ERR response handling
        pipe.fail_cmd = "set_led_current"
        ok, msg = adapter.send_led_current(200, 200)
        assert not ok and "out_of_range" in msg
        pipe.fail_cmd = None

        # Timeout handling
        pipe.auto_ack = False
        ok, msg = adapter.send_command({"cmd": "get_status"}, timeout_s=0.1)
        assert not ok and "timeout" in msg.lower()

        # DiagnosticsSnapshot reflects captured telemetry & raw samples
        diag = adapter.diagnostics_snapshot()
        assert diag.uart_port == "/dev/ttyAMA0"
        assert diag.baudrate == 460800
        assert diag.esp32_uptime_s == 120
        assert diag.queue_drops == 2
        assert diag.clip_present is True
        assert diag.onboard_present is True
        assert diag.raw_red == 62000
        assert diag.raw_ir == 85000
        assert abs(diag.battery_voltage_v - 8.12) < 1e-3
        assert abs(diag.battery_current_ma - 340.0) < 1e-3
    finally:
        adapter.stop()


def test_serial_adapter_pipeline_knobs_and_sqi_gate_bypass() -> None:
    store = InMemorySettingsStore()
    bp_defn = store.get_definition("pipeline.bp_algorithm")
    assert bp_defn.default == "blend"
    assert tuple(bp_defn.options) == ("blend", "ridge", "xgboost")

    pipe_engine = PPGEdgePipeline(fs=200.0, use_pure_python=True)
    adapter = SerialVitalAdapter(pipeline=pipe_engine)

    adapter.reconfigure_pipeline(
        inference_interval_s=2.0,
        ppg_channel="IR (AC)",
        sqi_gate_enabled=False,
        heartbeat_timeout_s=4.5,
        bp_algorithm="ridge",
    )
    assert adapter._inference_interval_s == 2.0  # noqa: SLF001
    assert adapter._ppg_channel == "IR (AC)"  # noqa: SLF001
    assert adapter._heartbeat_timeout_s == 4.5  # noqa: SLF001
    assert pipe_engine.sqi_gate_enabled is False
    assert pipe_engine.bp_estimator.algorithm == "ridge"

    # Verify noisy signal is NOT rejected by SQI when sqi_gate_enabled=False
    rng = np.random.default_rng(42)
    noisy = rng.normal(loc=50000.0, scale=2000.0, size=3000)
    res_bypassed = pipe_engine.process_window(noisy, fs=200.0)
    assert "SQI_REJECTED" not in res_bypassed["status"]

    pipe_engine.sqi_gate_enabled = True
    res_gated = pipe_engine.process_window(noisy, fs=200.0)
    assert "SQI_REJECTED" in res_gated["status"]

    # Dynamic alarm thresholds
    strict = AlarmThresholds(spo2_crit_low=94.0, spo2_warn_low=96.0, bp_sys_crit_high=140)
    alarms = compute_vital_alarms(
        prv_rmssd_ms=70.0,
        rr_brpm=16.0,
        pi_percent=3.0,
        spo2_percent=93.0,
        bp_sys_mmhg=145,
        bp_dia_mmhg=80,
        thresholds=strict,
    )
    assert alarms["SpO2"] == AlarmLevel.CRITICAL
    assert alarms["BP"] == AlarmLevel.CRITICAL


# ===========================================================================
# 2. 5x-Tap Developer Unlock (PIN Off vs PIN On, Wrong PIN, Auto-Unlock, Lock)
# ===========================================================================


def test_developer_mode_5x_tap_unlock_pin_flow_and_lock(qapp: QApplication) -> None:
    store = InMemorySettingsStore()
    win = create_app(settings_store=store, dev_mode=False, kiosk=False, tick_ms=100)
    win.show()
    QApplication.processEvents()

    QTest.mouseClick(win.main_screen.btn_settings, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    ss = win.settings_screen
    assert not ss.developer_unlocked
    assert not ss.lbl_dev_mode_badge.isVisible()

    # 5x tap on "Settings" title with PIN OFF -> immediate unlock
    title = ss.header_bar.lbl_screen_title
    for _ in range(5):
        QTest.mouseClick(title, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert ss.developer_unlocked
    assert ss.lbl_dev_mode_badge.isVisible()

    # Enable PIN & customize to "1357", then Lock Developer Mode
    ss.select_category("dev.commissioning")
    QApplication.processEvents()
    pin_toggle = ss.findChild(QAbstractButton, "settings_toggle_dev_pin_enabled")
    assert pin_toggle is not None
    QTest.mouseClick(pin_toggle, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert store.get_value("dev.pin_enabled") is True

    store.update_setting("dev.pin_code", "1357")
    lock_btn = ss.findChild(QPushButton, "settings_action_dev_lock_now")
    assert lock_btn is not None
    QTest.mouseClick(lock_btn, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert not ss.developer_unlocked
    assert ss.selected_category == "user.sensor"

    # 5x tap again with PIN ON -> opens DeveloperPinDialog
    for _ in range(5):
        QTest.mouseClick(title, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert win.developer_pin_dialog.isVisible()
    assert not ss.developer_unlocked

    # Wrong PIN rejected
    win.developer_pin_dialog.input_pin.setText("9999")
    QTest.mouseClick(win.developer_pin_dialog.btn_unlock, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert not ss.developer_unlocked
    assert "Incorrect PIN" in win.developer_pin_dialog.lbl_error.text()

    # Correct PIN unlocks
    win.developer_pin_dialog.input_pin.setText("1357")
    QTest.mouseClick(win.developer_pin_dialog.btn_unlock, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert ss.developer_unlocked
    assert not win.developer_pin_dialog.isVisible()
    win.close()


# ===========================================================================
# 3. Waveform, Brightness Dimmer, Debug HUD, Adapter Hot-Swap & Recording Lock
# ===========================================================================


def test_waveform_brightness_hud_hotswap_and_recording_lock(qapp: QApplication) -> None:
    store = InMemorySettingsStore()
    sys_ctrl = DesktopMockSystemControl()
    audio = NoOpAlarmAudio()
    swapped_modes: list[str] = []

    def _factory(*, mode: str, serial_port: str, baudrate: int, mock_profile: str):
        swapped_modes.append(mode)
        return MockVitalDataAdapter(initial_profile=mock_profile)

    win = create_app(
        settings_store=store,
        system_control=sys_ctrl,
        alarm_audio=audio,
        adapter_factory=_factory,
        dev_mode=True,
        kiosk=False,
        tick_ms=100,
    )
    win.show()
    QApplication.processEvents()

    QTest.mouseClick(win.main_screen.btn_settings, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    ss = win.settings_screen

    # Waveform category: sweep 5s, grid OFF, gain 1.5x
    ss.select_category("user.waveform")
    QApplication.processEvents()
    dd_sweep = ss.findChild(QPushButton, "settings_dropdown_waveform_sweep_window_s")
    assert dd_sweep is not None
    QTest.mouseClick(dd_sweep, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    opt_5s = ss.findChild(QPushButton, "settings_dropdown_opt_waveform_sweep_window_s_0")
    assert opt_5s is not None
    QTest.mouseClick(opt_5s, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert win.main_screen.ppg_canvas.window_seconds == 5.0

    grid_toggle = ss.findChild(QAbstractButton, "settings_toggle_waveform_show_grid")
    assert grid_toggle is not None
    QTest.mouseClick(grid_toggle, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert win.main_screen.ppg_canvas.show_grid is False

    # Display & Power: brightness stepper -> software dimmer overlay visible; Shutdown -> Confirm modal
    ss.select_category("user.display_power")
    QApplication.processEvents()
    minus_bright = ss.findChild(QPushButton, "settings_step_minus_display_brightness_pct")
    assert minus_bright is not None
    QTest.mouseClick(minus_bright, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert store.get_value("display.brightness_pct") == 90
    assert win.brightness_overlay.isVisible()

    btn_shutdown = ss.findChild(QPushButton, "settings_action_power_shutdown")
    assert btn_shutdown is not None
    QTest.mouseClick(btn_shutdown, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert win.confirm_action_dialog.isVisible()
    QTest.mouseClick(win.confirm_action_dialog.btn_confirm, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert "shutdown" in sys_ctrl.actions_triggered

    # Diagnostics & Debug HUD
    ss.select_category("dev.diagnostics")
    QApplication.processEvents()
    hud_toggle = ss.findChild(QAbstractButton, "settings_toggle_diag_hud_overlay_enabled")
    assert hud_toggle is not None
    QTest.mouseClick(hud_toggle, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert store.get_value("diag.hud_overlay_enabled") is True
    win.refresh_diagnostics_now()
    ro_link = ss.findChild(QLabel, "settings_readonly_diag_esp32_link")
    assert ro_link is not None and "Port:" in ro_link.text()

    # Data Source live adapter hot-swap
    ss.select_category("dev.source")
    QApplication.processEvents()
    dd_src = ss.findChild(QPushButton, "settings_dropdown_source_adapter_mode")
    assert dd_src is not None
    QTest.mouseClick(dd_src, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    opt_serial = ss.findChild(QPushButton, "settings_dropdown_opt_source_adapter_mode_0")
    assert opt_serial is not None
    QTest.mouseClick(opt_serial, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert swapped_modes == ["Serial (ESP32)"]

    # Recording-lock enforcement while RECORD is active
    QTest.mouseClick(ss.btn_back, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    QTest.mouseClick(win.main_screen.btn_record, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert win._recording_active is True  # noqa: SLF001

    QTest.mouseClick(win.main_screen.btn_settings, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert ss.lbl_recording_banner.isVisible()

    # Hardware-locked setting rejects tap with warning toast
    ss.select_category("user.sensor")
    QApplication.processEvents()
    dd_mode = ss.findChild(QPushButton, "settings_dropdown_sensor_mode")
    assert dd_mode is not None
    QTest.mouseClick(dd_mode, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert not ss._dropdown_popover.isVisible()
    assert "Stop recording" in win.toast_banner.text()

    # Non-disruptive setting (alarms.audio_enabled) remains editable while recording
    ss.select_category("user.alarms")
    QApplication.processEvents()
    audio_toggle = ss.findChild(QAbstractButton, "settings_toggle_alarms_audio_enabled")
    assert audio_toggle is not None
    QTest.mouseClick(audio_toggle, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert store.get_value("alarms.audio_enabled") is False
    assert audio.enabled is False

    # Factory reset (after stopping recording via SaveMeasurementDialog)
    QTest.mouseClick(ss.btn_back, Qt.MouseButton.LeftButton)
    QTest.mouseClick(win.main_screen.btn_record, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    QTest.mouseClick(win.save_measurement_dialog.btn_save, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    QTest.mouseClick(win.main_screen.btn_settings, Qt.MouseButton.LeftButton)
    ss.select_category("dev.commissioning")
    QApplication.processEvents()
    btn_reset = ss.findChild(QPushButton, "settings_action_dev_factory_reset")
    assert btn_reset is not None
    QTest.mouseClick(btn_reset, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert win.confirm_action_dialog.isVisible()
    QTest.mouseClick(win.confirm_action_dialog.btn_confirm, Qt.MouseButton.LeftButton)
    QApplication.processEvents()
    assert store.get_value("display.brightness_pct") == 100
    assert store.get_value("waveform.show_grid") is True
    assert not win.brightness_overlay.isVisible()
    # Runtime active adapter mode stays synced with live MockVitalDataAdapter after factory reset
    assert store.get_value("source.adapter_mode") == "Mock Simulator"
    win.close()


# ===========================================================================
# 4. Debounced LED Current TX, 5x-Tap Timing Boundaries, Custom Port & Hot-Swap Sync
# ===========================================================================


def test_led_current_250ms_debounce_coalescing(qapp: QApplication) -> None:
    pipe = _FakeSerialPipe(auto_ack=True)
    adapter = SerialVitalAdapter(
        port="/dev/ttyAMA0",
        baudrate=460800,
        serial_factory=lambda _p, _b, timeout=0.5: pipe,
    )
    store = InMemorySettingsStore()
    win = create_app(
        vital_port=adapter,
        settings_store=store,
        dev_mode=True,
        kiosk=False,
        tick_ms=100,
    )
    try:
        win.show()
        QApplication.processEvents()
        # Wait briefly for reader thread to bind _serial_conn
        deadline = time.monotonic() + 1.5
        while adapter._serial_conn is None and time.monotonic() < deadline:  # noqa: SLF001
            time.sleep(0.02)
        assert adapter._serial_conn is not None  # noqa: SLF001

        QTest.mouseClick(win.main_screen.btn_settings, Qt.MouseButton.LeftButton)
        QApplication.processEvents()
        win.settings_screen.select_category("dev.esp32")
        QApplication.processEvents()

        plus_red = win.settings_screen.findChild(QPushButton, "settings_step_plus_hw_led_red_pa")
        plus_ir = win.settings_screen.findChild(QPushButton, "settings_step_plus_hw_led_ir_pa")
        assert plus_red is not None and plus_ir is not None

        # Rapidly tap Red +3 times (36 -> 48) and IR +2 times (36 -> 44) within debounce window
        QTest.mouseClick(plus_red, Qt.MouseButton.LeftButton)
        QTest.mouseClick(plus_red, Qt.MouseButton.LeftButton)
        QTest.mouseClick(plus_red, Qt.MouseButton.LeftButton)
        QTest.mouseClick(plus_ir, Qt.MouseButton.LeftButton)
        QTest.mouseClick(plus_ir, Qt.MouseButton.LeftButton)
        QApplication.processEvents()

        # Before 250ms expires, no set_led_current should have been transmitted yet
        led_cmds_before = [
            json.loads(line) for line in pipe.tx_lines if "set_led_current" in line
        ]
        assert len(led_cmds_before) == 0

        # Wait past 250ms debounce window
        QTest.qWait(340)
        QApplication.processEvents()

        led_cmds_after = [
            json.loads(line) for line in pipe.tx_lines if "set_led_current" in line
        ]
        assert len(led_cmds_after) == 1
        assert led_cmds_after[0] == {"cmd": "set_led_current", "red": 48, "ir": 44}
    finally:
        win.close()



def test_linux_rpi_wifi_nmcli_parsing_and_sudo_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify nmcli terse parsing (escaped colons), dedupe, saved reconnect, hidden connect, and sudo fallback."""
    import subprocess
    from vitalsense5.adapters.system_control import LinuxRPiSystemControl

    calls: list[list[str]] = []

    def _fake_which(name: str) -> str | None:
        if name == "nmcli":
            return "/usr/bin/nmcli"
        if name == "sudo":
            return "/usr/bin/sudo"
        return None

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        # Simulate Polkit denial when turning radio off without sudo
        if cmd == ["/usr/bin/nmcli", "radio", "wifi", "off"]:
            return subprocess.CompletedProcess(
                cmd, returncode=10, stdout="", stderr="Error: Not authorized to control networking."
            )
        if cmd == ["/usr/bin/sudo", "-n", "/usr/bin/nmcli", "radio", "wifi", "off"]:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")
        if "radio" in cmd and "wifi" in cmd:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="enabled\n", stderr="")
        if cmd[-3:] == ["connection", "show"] or cmd[-2:] == ["connection", "show"]:
            return subprocess.CompletedProcess(
                cmd,
                returncode=0,
                stdout="My\\:Home:802-11-wireless\nWired connection 1:802-3-ethernet\n",
                stderr="",
            )
        if "list" in cmd and "IN-USE,SSID,SIGNAL,SECURITY" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                returncode=0,
                stdout=(
                    "*:My\\:Home:75:WPA2\n"
                    " :My\\:Home:60:WPA2\n"
                    " :Hospital-Guest:82:\n"
                    " :Clinic-5G:90:WPA2\n"
                    " ::40:WPA2\n"
                ),
                stderr="",
            )
        if "list" in cmd and "ACTIVE,SSID,SIGNAL" in cmd:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="yes:My\\:Home:75\nno:Clinic-5G:90\n", stderr="")
        if cmd[-2:] == ["dev", "status"]:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="wlan0:wifi:connected\n", stderr="")
        if "IP4.ADDRESS" in cmd:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="IP4.ADDRESS[1]:192.168.1.55/24\n", stderr="")
        return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr("vitalsense5.adapters.system_control.shutil.which", _fake_which)
    monkeypatch.setattr(subprocess, "run", _fake_run)

    ctrl = LinuxRPiSystemControl()

    st = ctrl.get_wifi_status()
    assert st.enabled is True
    assert st.connected is True
    assert st.ssid == "My:Home"
    assert st.ip_address == "192.168.1.55"
    assert st.signal == 75

    ok_scan, nets, _ = ctrl.scan_wifi_networks()
    assert ok_scan is True
    assert [n.ssid for n in nets] == ["My:Home", "Clinic-5G", "Hospital-Guest"]
    assert nets[0].in_use is True and nets[0].saved is True and nets[0].signal == 75
    assert nets[2].security == ""

    # Sudo fallback when nmcli returns permission error
    ok_off, msg_off = ctrl.set_wifi_enabled(False)
    assert ok_off is True and "OFF" in msg_off
    assert ["/usr/bin/sudo", "-n", "/usr/bin/nmcli", "radio", "wifi", "off"] in calls

    # Saved reconnect without password uses `connection up id`
    calls.clear()
    ok_re, _ = ctrl.connect_wifi("My:Home", password="")
    assert ok_re is True
    assert any(c == ["/usr/bin/nmcli", "connection", "up", "id", "My:Home"] for c in calls)

    # Hidden connect with password passes `password` and `hidden yes`
    calls.clear()
    ok_hid, _ = ctrl.connect_wifi("HiddenLab", password="secret-value", hidden=True)
    assert ok_hid is True
    assert any(
        c == ["/usr/bin/nmcli", "dev", "wifi", "connect", "HiddenLab", "password", "secret-value", "hidden", "yes"]
        for c in calls
    )

    ok_disc, _ = ctrl.disconnect_wifi()
    assert ok_disc is True
    assert any(c == ["/usr/bin/nmcli", "dev", "disconnect", "wlan0"] for c in calls)

    ok_fgt, _ = ctrl.forget_wifi("My:Home")
    assert ok_fgt is True
    assert any(c == ["/usr/bin/nmcli", "connection", "delete", "id", "My:Home"] for c in calls)


def test_desktop_mock_wifi_state_transitions() -> None:
    from vitalsense5.adapters.system_control import DesktopMockSystemControl

    sc = DesktopMockSystemControl()
    st0 = sc.get_wifi_status()
    assert st0.enabled is True and st0.connected is True and st0.ssid == "VitalSense-Lab"

    ok_s, nets, _ = sc.scan_wifi_networks()
    assert ok_s is True and len(nets) >= 3

    ok_c, _ = sc.connect_wifi("Phone-Hotspot", password="pw123")
    assert ok_c is True
    assert sc.get_wifi_status().ssid == "Phone-Hotspot"

    ok_d, _ = sc.disconnect_wifi()
    assert ok_d is True
    assert sc.get_wifi_status().connected is False

    ok_f, _ = sc.forget_wifi("Phone-Hotspot")
    assert ok_f is True

    ok_off, _ = sc.set_wifi_enabled(False)
    assert ok_off is True
    assert sc.get_wifi_status().enabled is False
    ok_scan_off, nets_off, _ = sc.scan_wifi_networks()
    assert ok_scan_off is False and nets_off == []


def test_settings_screen_network_wifi_manager_ui(qapp: QApplication, tmp_path: Path) -> None:
    import json
    import time
    from PyQt6.QtWidgets import QLabel, QPushButton
    from vitalsense5.adapters.settings_store import JsonSettingsStore
    from vitalsense5.adapters.system_control import DesktopMockSystemControl
    from vitalsense5.screens.settings_screen import SettingsScreen

    settings_path = tmp_path / "settings.json"
    store = JsonSettingsStore(path=settings_path)
    sc = DesktopMockSystemControl()
    screen = SettingsScreen(settings_store=store, system_control=sc)
    try:
        screen.select_category("user.cloud")
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            QApplication.processEvents()
            if screen.findChild(QPushButton, "wifi_net_Phone_Hotspot") is not None:
                break
            time.sleep(0.02)

        btn_net = screen.findChild(QPushButton, "wifi_net_Phone_Hotspot")
        assert btn_net is not None
        assert screen.findChild(QPushButton, "wifi_btn_scan") is not None
        assert screen.findChild(QPushButton, "wifi_btn_manual") is not None

        # Cloud settings remain present below the Wi-Fi card
        assert "cloud_server_url" in dict(screen.get_value_line_edits())

        # Tapping a network opens the inline connect panel and registers inputs for virtual keyboard
        btn_net.click()
        QApplication.processEvents()
        edits = dict(screen.get_value_line_edits())
        assert "wifi.ssid" in edits and "wifi.password" in edits
        edits["wifi.password"].setText("SuperSecretWifiPass!")

        btn_connect = screen.findChild(QPushButton, "wifi_btn_connect")
        assert btn_connect is not None
        btn_connect.click()

        deadline = time.monotonic() + 2.0
        while sc.get_wifi_status().ssid != "Phone-Hotspot" and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.02)
        QApplication.processEvents()
        assert sc.get_wifi_status().ssid == "Phone-Hotspot"

        lbl_status = screen.findChild(QLabel, "lbl_wifi_status")
        assert lbl_status is not None and "Phone-Hotspot" in lbl_status.text()

        # Verify Wi-Fi password is never persisted in settings.json
        if settings_path.is_file():
            raw = settings_path.read_text(encoding="utf-8")
            assert "SuperSecretWifiPass!" not in raw
            data = json.loads(raw)
            assert "wifi.password" not in data.get("values", data)
    finally:
        screen.close()


def test_prebuilt_firmware_and_esp32_flash_update_actions(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib
    import json
    import subprocess
    import time
    from pathlib import Path
    from vitalsense5.adapters.system_control import LinuxRPiSystemControl

    repo_root = Path(__file__).resolve().parents[2]
    fw_bin = repo_root / "firmware" / "prebuilt" / "firmware.bin"
    meta_path = repo_root / "firmware" / "prebuilt" / "metadata.json"
    assert fw_bin.is_file() and fw_bin.stat().st_size > 100_000
    assert meta_path.is_file()
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["uart_ota"] is True
    assert isinstance(meta.get("md5"), str) and len(meta["md5"]) == 32
    assert meta["chip"] == "esp32s3"
    assert meta["flash_offset"] == "0x10000"
    assert meta["fifo_config"] == "0x3F"
    assert hashlib.sha256(fw_bin.read_bytes()).hexdigest() == meta["sha256"]

    # 1. LinuxRPiSystemControl.flash_esp32_firmware and update_app_and_flash_esp32 command verification
    recorded_cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, returncode=0, stdout="ok", stderr="")

    ctrl = LinuxRPiSystemControl()
    monkeypatch.setattr(subprocess, "run", _fake_run)
    monkeypatch.setattr("vitalsense5.adapters.system_control._detect_esp32_usb_port", lambda: "/dev/ttyACM0")
    monkeypatch.setattr("vitalsense5.adapters.system_control._find_esptool_cmd", lambda: ["/usr/bin/esptool"])
    monkeypatch.setattr("vitalsense5.adapters.system_control.shutil.which", lambda name: "/usr/bin/git" if name == "git" else None)
    monkeypatch.setattr(LinuxRPiSystemControl, "_resolve_uart_port_and_baud", staticmethod(lambda: ("/dev/ttyAMA0", 460800)))

    # 1) Primary UART OTA success path (without calling esptool)
    import io
    import struct
    import sys
    import types
    import zlib

    class _FakeSerial:
        def __init__(self, port, baudrate, timeout=0.5, write_timeout=2.0):
            self.port = port
            self.baudrate = baudrate
            self._rx = io.BytesIO()
            self._buf = bytearray()
            self._expected_size = 0
            self._received = 0
            self._chunks = 0

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def reset_input_buffer(self):
            pass

        def reset_output_buffer(self):
            pass

        def flush(self):
            pass

        def close(self):
            pass

        def _push_line(self, obj: dict):
            pos = self._rx.tell()
            rest = self._rx.read()
            self._rx = io.BytesIO(rest + (json.dumps(obj) + "\n").encode("utf-8"))
            self._rx.seek(0)

        def write(self, data: bytes):
            self._buf.extend(data)
            # Parse JSON command lines
            if b"\n" in self._buf and not self._buf.startswith(b"\xaa\x55"):
                line, rest = bytes(self._buf).split(b"\n", 1)
                self._buf = bytearray(rest)
                cmd = json.loads(line.decode("utf-8"))
                if cmd.get("cmd") == "ota_begin":
                    self._expected_size = int(cmd["size"])
                    self._push_line({"type": "ack", "cmd": "ota_begin", "ok": 1, "chunk_size": 512})
                return len(data)

            # Parse binary chunk frames: [0xAA, 0x55, len_le, payload, crc32_le]
            while len(self._buf) >= 8 and self._buf[0] == 0xAA and self._buf[1] == 0x55:
                length = struct.unpack_from("<H", self._buf, 2)[0]
                total = 4 + length + 4
                if len(self._buf) < total:
                    break
                payload = bytes(self._buf[4 : 4 + length])
                crc_got = struct.unpack_from("<I", self._buf, 4 + length)[0]
                assert crc_got == (zlib.crc32(payload) & 0xFFFFFFFF)
                del self._buf[:total]
                self._received += length
                self._chunks += 1
                self._push_line({"type": "ack", "cmd": "ota_chunk", "ok": 1, "offset": self._received})
                if self._received == self._expected_size:
                    self._push_line({"type": "ack", "cmd": "ota_end", "ok": 1, "size": self._received})
            return len(data)

        def readline(self):
            return self._rx.readline()

    fake_serial_mod = types.SimpleNamespace(Serial=_FakeSerial)
    monkeypatch.setitem(sys.modules, "serial", fake_serial_mod)

    ok_uart, msg_uart = ctrl.flash_esp32_firmware()
    assert ok_uart is True and "UART OTA" in msg_uart and "/dev/ttyAMA0" in msg_uart
    assert recorded_cmds == []

    # 2) Automatic USB-C esptool fallback when running ESP32 lacks UART OTA support
    monkeypatch.setattr(
        LinuxRPiSystemControl,
        "_flash_via_uart_ota",
        staticmethod(lambda *args, **kwargs: (False, "ESP32 rejected OTA: unknown_cmd", True)),
    )

    ok_flash, msg_flash = ctrl.flash_esp32_firmware()
    assert ok_flash is True and "/dev/ttyACM0" in msg_flash
    assert recorded_cmds[-1][:6] == ["/usr/bin/esptool", "--chip", "esp32s3", "--port", "/dev/ttyACM0", "--baud"]
    assert "write_flash" in recorded_cmds[-1] and "0x10000" in recorded_cmds[-1]

    recorded_cmds.clear()
    ok_upd, msg_upd = ctrl.update_app_and_flash_esp32()
    assert ok_upd is True and "restarting" in msg_upd.lower()
    assert any("checkout" in c and "logs/vitalsense5.log" in c for c in recorded_cmds)
    assert any("pull" in c and "--ff-only" in c for c in recorded_cmds)
    assert any("pip" in c and "--no-deps" in c for c in recorded_cmds)
    assert any("write_flash" in c and "0x10000" in c for c in recorded_cmds)

    # Error guard: missing USB port during fallback
    monkeypatch.setattr("vitalsense5.adapters.system_control._detect_esp32_usb_port", lambda: None)
    ok_no_port, msg_no_port = ctrl.flash_esp32_firmware()
    assert ok_no_port is False and "one-time USB-C flash" in msg_no_port

    # 2. UI SettingsCoordinator action wiring via DesktopMockSystemControl
    store = InMemorySettingsStore()
    mock_sys = DesktopMockSystemControl()
    win = create_app(settings_store=store, system_control=mock_sys, dev_mode=True, kiosk=False, tick_ms=100)
    try:
        win.settings_coordinator.execute_action("hw.flash_esp32")
        deadline = time.monotonic() + 2.0
        while "flash_esp32" not in mock_sys.actions_triggered and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.02)
        assert "flash_esp32" in mock_sys.actions_triggered

        win.settings_coordinator.execute_action("hw.update_and_flash_esp32")
        deadline = time.monotonic() + 2.0
        while (
            "update_and_flash_esp32" not in mock_sys.actions_triggered
            or "restart_app" not in mock_sys.actions_triggered
        ) and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.02)
        assert "update_and_flash_esp32" in mock_sys.actions_triggered
        assert "restart_app" in mock_sys.actions_triggered
    finally:
        win.close()



def test_linux_rpi_wifi_nmcli_parsing_and_sudo_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify nmcli terse parsing (escaped colons), dedupe, saved reconnect, hidden connect, and sudo fallback."""
    import subprocess
    from vitalsense5.adapters.system_control import LinuxRPiSystemControl

    calls: list[list[str]] = []

    def _fake_which(name: str) -> str | None:
        if name == "nmcli":
            return "/usr/bin/nmcli"
        if name == "sudo":
            return "/usr/bin/sudo"
        return None

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        # Simulate Polkit denial when turning radio off without sudo
        if cmd == ["/usr/bin/nmcli", "radio", "wifi", "off"]:
            return subprocess.CompletedProcess(
                cmd, returncode=10, stdout="", stderr="Error: Not authorized to control networking."
            )
        if cmd == ["/usr/bin/sudo", "-n", "/usr/bin/nmcli", "radio", "wifi", "off"]:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")
        if "radio" in cmd and "wifi" in cmd:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="enabled\n", stderr="")
        if cmd[-3:] == ["connection", "show"] or cmd[-2:] == ["connection", "show"]:
            return subprocess.CompletedProcess(
                cmd,
                returncode=0,
                stdout="My\\:Home:802-11-wireless\nWired connection 1:802-3-ethernet\n",
                stderr="",
            )
        if "list" in cmd and "IN-USE,SSID,SIGNAL,SECURITY" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                returncode=0,
                stdout=(
                    "*:My\\:Home:75:WPA2\n"
                    " :My\\:Home:60:WPA2\n"
                    " :Hospital-Guest:82:\n"
                    " :Clinic-5G:90:WPA2\n"
                    " ::40:WPA2\n"
                ),
                stderr="",
            )
        if "list" in cmd and "ACTIVE,SSID,SIGNAL" in cmd:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="yes:My\\:Home:75\nno:Clinic-5G:90\n", stderr="")
        if cmd[-2:] == ["dev", "status"]:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="wlan0:wifi:connected\n", stderr="")
        if "IP4.ADDRESS" in cmd:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="IP4.ADDRESS[1]:192.168.1.55/24\n", stderr="")
        return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr("vitalsense5.adapters.system_control.shutil.which", _fake_which)
    monkeypatch.setattr(subprocess, "run", _fake_run)

    ctrl = LinuxRPiSystemControl()

    st = ctrl.get_wifi_status()
    assert st.enabled is True
    assert st.connected is True
    assert st.ssid == "My:Home"
    assert st.ip_address == "192.168.1.55"
    assert st.signal == 75

    ok_scan, nets, _ = ctrl.scan_wifi_networks()
    assert ok_scan is True
    assert [n.ssid for n in nets] == ["My:Home", "Clinic-5G", "Hospital-Guest"]
    assert nets[0].in_use is True and nets[0].saved is True and nets[0].signal == 75
    assert nets[2].security == ""

    # Sudo fallback when nmcli returns permission error
    ok_off, msg_off = ctrl.set_wifi_enabled(False)
    assert ok_off is True and "OFF" in msg_off
    assert ["/usr/bin/sudo", "-n", "/usr/bin/nmcli", "radio", "wifi", "off"] in calls

    # Saved reconnect without password uses `connection up id`
    calls.clear()
    ok_re, _ = ctrl.connect_wifi("My:Home", password="")
    assert ok_re is True
    assert any(c == ["/usr/bin/nmcli", "connection", "up", "id", "My:Home"] for c in calls)

    # Hidden connect with password passes `password` and `hidden yes`
    calls.clear()
    ok_hid, _ = ctrl.connect_wifi("HiddenLab", password="secret-value", hidden=True)
    assert ok_hid is True
    assert any(
        c == ["/usr/bin/nmcli", "dev", "wifi", "connect", "HiddenLab", "password", "secret-value", "hidden", "yes"]
        for c in calls
    )

    ok_disc, _ = ctrl.disconnect_wifi()
    assert ok_disc is True
    assert any(c == ["/usr/bin/nmcli", "dev", "disconnect", "wlan0"] for c in calls)

    ok_fgt, _ = ctrl.forget_wifi("My:Home")
    assert ok_fgt is True
    assert any(c == ["/usr/bin/nmcli", "connection", "delete", "id", "My:Home"] for c in calls)


def test_desktop_mock_wifi_state_transitions() -> None:
    from vitalsense5.adapters.system_control import DesktopMockSystemControl

    sc = DesktopMockSystemControl()
    st0 = sc.get_wifi_status()
    assert st0.enabled is True and st0.connected is True and st0.ssid == "VitalSense-Lab"

    ok_s, nets, _ = sc.scan_wifi_networks()
    assert ok_s is True and len(nets) >= 3

    ok_c, _ = sc.connect_wifi("Phone-Hotspot", password="pw123")
    assert ok_c is True
    assert sc.get_wifi_status().ssid == "Phone-Hotspot"

    ok_d, _ = sc.disconnect_wifi()
    assert ok_d is True
    assert sc.get_wifi_status().connected is False

    ok_f, _ = sc.forget_wifi("Phone-Hotspot")
    assert ok_f is True

    ok_off, _ = sc.set_wifi_enabled(False)
    assert ok_off is True
    assert sc.get_wifi_status().enabled is False
    ok_scan_off, nets_off, _ = sc.scan_wifi_networks()
    assert ok_scan_off is False and nets_off == []


def test_settings_screen_network_wifi_manager_ui(qapp: QApplication, tmp_path: Path) -> None:
    import json
    import time
    from PyQt6.QtWidgets import QLabel, QPushButton
    from vitalsense5.adapters.settings_store import JsonSettingsStore
    from vitalsense5.adapters.system_control import DesktopMockSystemControl
    from vitalsense5.screens.settings_screen import SettingsScreen

    settings_path = tmp_path / "settings.json"
    store = JsonSettingsStore(path=settings_path)
    sc = DesktopMockSystemControl()
    screen = SettingsScreen(settings_store=store, system_control=sc)
    try:
        screen.select_category("user.cloud")
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            QApplication.processEvents()
            if screen.findChild(QPushButton, "wifi_net_Phone_Hotspot") is not None:
                break
            time.sleep(0.02)

        btn_net = screen.findChild(QPushButton, "wifi_net_Phone_Hotspot")
        assert btn_net is not None
        assert screen.findChild(QPushButton, "wifi_btn_scan") is not None
        assert screen.findChild(QPushButton, "wifi_btn_manual") is not None

        # Cloud settings remain present below the Wi-Fi card
        assert "cloud_server_url" in dict(screen.get_value_line_edits())

        # Tapping a network opens the inline connect panel and registers inputs for virtual keyboard
        btn_net.click()
        QApplication.processEvents()
        edits = dict(screen.get_value_line_edits())
        assert "wifi.ssid" in edits and "wifi.password" in edits
        edits["wifi.password"].setText("SuperSecretWifiPass!")

        btn_connect = screen.findChild(QPushButton, "wifi_btn_connect")
        assert btn_connect is not None
        btn_connect.click()

        deadline = time.monotonic() + 2.0
        while sc.get_wifi_status().ssid != "Phone-Hotspot" and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.02)
        QApplication.processEvents()
        assert sc.get_wifi_status().ssid == "Phone-Hotspot"

        lbl_status = screen.findChild(QLabel, "lbl_wifi_status")
        assert lbl_status is not None and "Phone-Hotspot" in lbl_status.text()

        # Verify Wi-Fi password is never persisted in settings.json
        if settings_path.is_file():
            raw = settings_path.read_text(encoding="utf-8")
            assert "SuperSecretWifiPass!" not in raw
            data = json.loads(raw)
            assert "wifi.password" not in data.get("values", data)
    finally:
        screen.close()


def test_5x_tap_timing_boundaries(qapp: QApplication, monkeypatch: pytest.MonkeyPatch) -> None:
    store = InMemorySettingsStore()
    win = create_app(settings_store=store, dev_mode=False, kiosk=False, tick_ms=100)
    try:
        win.show()
        QApplication.processEvents()
        QTest.mouseClick(win.main_screen.btn_settings, Qt.MouseButton.LeftButton)
        QApplication.processEvents()
        ss = win.settings_screen
        title = ss.header_bar.lbl_screen_title

        fake_now = [100.0]
        monkeypatch.setattr("vitalsense5.screens.settings_screen.time.monotonic", lambda: fake_now[0])

        # 4 taps within 2.5s -> must NOT unlock
        for _ in range(4):
            QTest.mouseClick(title, Qt.MouseButton.LeftButton)
            fake_now[0] += 0.3
        QApplication.processEvents()
        assert not ss.developer_unlocked

        # 5th tap arrives 3.0s after 1st tap -> window expired, must NOT unlock
        fake_now[0] = 103.1
        QTest.mouseClick(title, Qt.MouseButton.LeftButton)
        QApplication.processEvents()
        assert not ss.developer_unlocked

        # 5 taps spread 0.7s apart (total 2.8s > 2.5s) -> must NOT unlock
        ss._tap_timestamps.clear()  # noqa: SLF001
        fake_now[0] = 200.0
        for _ in range(5):
            QTest.mouseClick(title, Qt.MouseButton.LeftButton)
            fake_now[0] += 0.7
        QApplication.processEvents()
        assert not ss.developer_unlocked

        # 5 taps within 2.0s -> unlocks
        ss._tap_timestamps.clear()  # noqa: SLF001
        fake_now[0] = 300.0
        for _ in range(5):
            QTest.mouseClick(title, Qt.MouseButton.LeftButton)
            fake_now[0] += 0.4
        QApplication.processEvents()
        assert ss.developer_unlocked
    finally:
        win.close()



def test_linux_rpi_wifi_nmcli_parsing_and_sudo_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify nmcli terse parsing (escaped colons), dedupe, saved reconnect, hidden connect, and sudo fallback."""
    import subprocess
    from vitalsense5.adapters.system_control import LinuxRPiSystemControl

    calls: list[list[str]] = []

    def _fake_which(name: str) -> str | None:
        if name == "nmcli":
            return "/usr/bin/nmcli"
        if name == "sudo":
            return "/usr/bin/sudo"
        return None

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        # Simulate Polkit denial when turning radio off without sudo
        if cmd == ["/usr/bin/nmcli", "radio", "wifi", "off"]:
            return subprocess.CompletedProcess(
                cmd, returncode=10, stdout="", stderr="Error: Not authorized to control networking."
            )
        if cmd == ["/usr/bin/sudo", "-n", "/usr/bin/nmcli", "radio", "wifi", "off"]:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")
        if "radio" in cmd and "wifi" in cmd:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="enabled\n", stderr="")
        if cmd[-3:] == ["connection", "show"] or cmd[-2:] == ["connection", "show"]:
            return subprocess.CompletedProcess(
                cmd,
                returncode=0,
                stdout="My\\:Home:802-11-wireless\nWired connection 1:802-3-ethernet\n",
                stderr="",
            )
        if "list" in cmd and "IN-USE,SSID,SIGNAL,SECURITY" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                returncode=0,
                stdout=(
                    "*:My\\:Home:75:WPA2\n"
                    " :My\\:Home:60:WPA2\n"
                    " :Hospital-Guest:82:\n"
                    " :Clinic-5G:90:WPA2\n"
                    " ::40:WPA2\n"
                ),
                stderr="",
            )
        if "list" in cmd and "ACTIVE,SSID,SIGNAL" in cmd:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="yes:My\\:Home:75\nno:Clinic-5G:90\n", stderr="")
        if cmd[-2:] == ["dev", "status"]:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="wlan0:wifi:connected\n", stderr="")
        if "IP4.ADDRESS" in cmd:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="IP4.ADDRESS[1]:192.168.1.55/24\n", stderr="")
        return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr("vitalsense5.adapters.system_control.shutil.which", _fake_which)
    monkeypatch.setattr(subprocess, "run", _fake_run)

    ctrl = LinuxRPiSystemControl()

    st = ctrl.get_wifi_status()
    assert st.enabled is True
    assert st.connected is True
    assert st.ssid == "My:Home"
    assert st.ip_address == "192.168.1.55"
    assert st.signal == 75

    ok_scan, nets, _ = ctrl.scan_wifi_networks()
    assert ok_scan is True
    assert [n.ssid for n in nets] == ["My:Home", "Clinic-5G", "Hospital-Guest"]
    assert nets[0].in_use is True and nets[0].saved is True and nets[0].signal == 75
    assert nets[2].security == ""

    # Sudo fallback when nmcli returns permission error
    ok_off, msg_off = ctrl.set_wifi_enabled(False)
    assert ok_off is True and "OFF" in msg_off
    assert ["/usr/bin/sudo", "-n", "/usr/bin/nmcli", "radio", "wifi", "off"] in calls

    # Saved reconnect without password uses `connection up id`
    calls.clear()
    ok_re, _ = ctrl.connect_wifi("My:Home", password="")
    assert ok_re is True
    assert any(c == ["/usr/bin/nmcli", "connection", "up", "id", "My:Home"] for c in calls)

    # Hidden connect with password passes `password` and `hidden yes`
    calls.clear()
    ok_hid, _ = ctrl.connect_wifi("HiddenLab", password="secret-value", hidden=True)
    assert ok_hid is True
    assert any(
        c == ["/usr/bin/nmcli", "dev", "wifi", "connect", "HiddenLab", "password", "secret-value", "hidden", "yes"]
        for c in calls
    )

    ok_disc, _ = ctrl.disconnect_wifi()
    assert ok_disc is True
    assert any(c == ["/usr/bin/nmcli", "dev", "disconnect", "wlan0"] for c in calls)

    ok_fgt, _ = ctrl.forget_wifi("My:Home")
    assert ok_fgt is True
    assert any(c == ["/usr/bin/nmcli", "connection", "delete", "id", "My:Home"] for c in calls)


def test_desktop_mock_wifi_state_transitions() -> None:
    from vitalsense5.adapters.system_control import DesktopMockSystemControl

    sc = DesktopMockSystemControl()
    st0 = sc.get_wifi_status()
    assert st0.enabled is True and st0.connected is True and st0.ssid == "VitalSense-Lab"

    ok_s, nets, _ = sc.scan_wifi_networks()
    assert ok_s is True and len(nets) >= 3

    ok_c, _ = sc.connect_wifi("Phone-Hotspot", password="pw123")
    assert ok_c is True
    assert sc.get_wifi_status().ssid == "Phone-Hotspot"

    ok_d, _ = sc.disconnect_wifi()
    assert ok_d is True
    assert sc.get_wifi_status().connected is False

    ok_f, _ = sc.forget_wifi("Phone-Hotspot")
    assert ok_f is True

    ok_off, _ = sc.set_wifi_enabled(False)
    assert ok_off is True
    assert sc.get_wifi_status().enabled is False
    ok_scan_off, nets_off, _ = sc.scan_wifi_networks()
    assert ok_scan_off is False and nets_off == []


def test_settings_screen_network_wifi_manager_ui(qapp: QApplication, tmp_path: Path) -> None:
    import json
    import time
    from PyQt6.QtWidgets import QLabel, QPushButton
    from vitalsense5.adapters.settings_store import JsonSettingsStore
    from vitalsense5.adapters.system_control import DesktopMockSystemControl
    from vitalsense5.screens.settings_screen import SettingsScreen

    settings_path = tmp_path / "settings.json"
    store = JsonSettingsStore(path=settings_path)
    sc = DesktopMockSystemControl()
    screen = SettingsScreen(settings_store=store, system_control=sc)
    try:
        screen.select_category("user.cloud")
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            QApplication.processEvents()
            if screen.findChild(QPushButton, "wifi_net_Phone_Hotspot") is not None:
                break
            time.sleep(0.02)

        btn_net = screen.findChild(QPushButton, "wifi_net_Phone_Hotspot")
        assert btn_net is not None
        assert screen.findChild(QPushButton, "wifi_btn_scan") is not None
        assert screen.findChild(QPushButton, "wifi_btn_manual") is not None

        # Cloud settings remain present below the Wi-Fi card
        assert "cloud_server_url" in dict(screen.get_value_line_edits())

        # Tapping a network opens the inline connect panel and registers inputs for virtual keyboard
        btn_net.click()
        QApplication.processEvents()
        edits = dict(screen.get_value_line_edits())
        assert "wifi.ssid" in edits and "wifi.password" in edits
        edits["wifi.password"].setText("SuperSecretWifiPass!")

        btn_connect = screen.findChild(QPushButton, "wifi_btn_connect")
        assert btn_connect is not None
        btn_connect.click()

        deadline = time.monotonic() + 2.0
        while sc.get_wifi_status().ssid != "Phone-Hotspot" and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.02)
        QApplication.processEvents()
        assert sc.get_wifi_status().ssid == "Phone-Hotspot"

        lbl_status = screen.findChild(QLabel, "lbl_wifi_status")
        assert lbl_status is not None and "Phone-Hotspot" in lbl_status.text()

        # Verify Wi-Fi password is never persisted in settings.json
        if settings_path.is_file():
            raw = settings_path.read_text(encoding="utf-8")
            assert "SuperSecretWifiPass!" not in raw
            data = json.loads(raw)
            assert "wifi.password" not in data.get("values", data)
    finally:
        screen.close()


def test_prebuilt_firmware_and_esp32_flash_update_actions(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib
    import json
    import subprocess
    import time
    from pathlib import Path
    from vitalsense5.adapters.system_control import LinuxRPiSystemControl

    repo_root = Path(__file__).resolve().parents[2]
    fw_bin = repo_root / "firmware" / "prebuilt" / "firmware.bin"
    meta_path = repo_root / "firmware" / "prebuilt" / "metadata.json"
    assert fw_bin.is_file() and fw_bin.stat().st_size > 100_000
    assert meta_path.is_file()
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["uart_ota"] is True
    assert isinstance(meta.get("md5"), str) and len(meta["md5"]) == 32
    assert meta["chip"] == "esp32s3"
    assert meta["flash_offset"] == "0x10000"
    assert meta["fifo_config"] == "0x3F"
    assert hashlib.sha256(fw_bin.read_bytes()).hexdigest() == meta["sha256"]

    # 1. LinuxRPiSystemControl.flash_esp32_firmware and update_app_and_flash_esp32 command verification
    recorded_cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, returncode=0, stdout="ok", stderr="")

    ctrl = LinuxRPiSystemControl()
    monkeypatch.setattr(subprocess, "run", _fake_run)
    monkeypatch.setattr("vitalsense5.adapters.system_control._detect_esp32_usb_port", lambda: "/dev/ttyACM0")
    monkeypatch.setattr("vitalsense5.adapters.system_control._find_esptool_cmd", lambda: ["/usr/bin/esptool"])
    monkeypatch.setattr("vitalsense5.adapters.system_control.shutil.which", lambda name: "/usr/bin/git" if name == "git" else None)
    monkeypatch.setattr(LinuxRPiSystemControl, "_resolve_uart_port_and_baud", staticmethod(lambda: ("/dev/ttyAMA0", 460800)))

    # 1) Primary UART OTA success path (without calling esptool)
    import io
    import struct
    import sys
    import types
    import zlib

    class _FakeSerial:
        def __init__(self, port, baudrate, timeout=0.5, write_timeout=2.0):
            self.port = port
            self.baudrate = baudrate
            self._rx = io.BytesIO()
            self._buf = bytearray()
            self._expected_size = 0
            self._received = 0
            self._chunks = 0

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def reset_input_buffer(self):
            pass

        def reset_output_buffer(self):
            pass

        def flush(self):
            pass

        def close(self):
            pass

        def _push_line(self, obj: dict):
            pos = self._rx.tell()
            rest = self._rx.read()
            self._rx = io.BytesIO(rest + (json.dumps(obj) + "\n").encode("utf-8"))
            self._rx.seek(0)

        def write(self, data: bytes):
            self._buf.extend(data)
            # Parse JSON command lines
            if b"\n" in self._buf and not self._buf.startswith(b"\xaa\x55"):
                line, rest = bytes(self._buf).split(b"\n", 1)
                self._buf = bytearray(rest)
                cmd = json.loads(line.decode("utf-8"))
                if cmd.get("cmd") == "ota_begin":
                    self._expected_size = int(cmd["size"])
                    self._push_line({"type": "ack", "cmd": "ota_begin", "ok": 1, "chunk_size": 512})
                return len(data)

            # Parse binary chunk frames: [0xAA, 0x55, len_le, payload, crc32_le]
            while len(self._buf) >= 8 and self._buf[0] == 0xAA and self._buf[1] == 0x55:
                length = struct.unpack_from("<H", self._buf, 2)[0]
                total = 4 + length + 4
                if len(self._buf) < total:
                    break
                payload = bytes(self._buf[4 : 4 + length])
                crc_got = struct.unpack_from("<I", self._buf, 4 + length)[0]
                assert crc_got == (zlib.crc32(payload) & 0xFFFFFFFF)
                del self._buf[:total]
                self._received += length
                self._chunks += 1
                self._push_line({"type": "ack", "cmd": "ota_chunk", "ok": 1, "offset": self._received})
                if self._received == self._expected_size:
                    self._push_line({"type": "ack", "cmd": "ota_end", "ok": 1, "size": self._received})
            return len(data)

        def readline(self):
            return self._rx.readline()

    fake_serial_mod = types.SimpleNamespace(Serial=_FakeSerial)
    monkeypatch.setitem(sys.modules, "serial", fake_serial_mod)

    ok_uart, msg_uart = ctrl.flash_esp32_firmware()
    assert ok_uart is True and "UART OTA" in msg_uart and "/dev/ttyAMA0" in msg_uart
    assert recorded_cmds == []

    # 2) Automatic USB-C esptool fallback when running ESP32 lacks UART OTA support
    monkeypatch.setattr(
        LinuxRPiSystemControl,
        "_flash_via_uart_ota",
        staticmethod(lambda *args, **kwargs: (False, "ESP32 rejected OTA: unknown_cmd", True)),
    )

    ok_flash, msg_flash = ctrl.flash_esp32_firmware()
    assert ok_flash is True and "/dev/ttyACM0" in msg_flash
    assert recorded_cmds[-1][:6] == ["/usr/bin/esptool", "--chip", "esp32s3", "--port", "/dev/ttyACM0", "--baud"]
    assert "write_flash" in recorded_cmds[-1] and "0x10000" in recorded_cmds[-1]

    recorded_cmds.clear()
    ok_upd, msg_upd = ctrl.update_app_and_flash_esp32()
    assert ok_upd is True and "restarting" in msg_upd.lower()
    assert any("checkout" in c and "logs/vitalsense5.log" in c for c in recorded_cmds)
    assert any("pull" in c and "--ff-only" in c for c in recorded_cmds)
    assert any("pip" in c and "--no-deps" in c for c in recorded_cmds)
    assert any("write_flash" in c and "0x10000" in c for c in recorded_cmds)

    # Error guard: missing USB port during fallback
    monkeypatch.setattr("vitalsense5.adapters.system_control._detect_esp32_usb_port", lambda: None)
    ok_no_port, msg_no_port = ctrl.flash_esp32_firmware()
    assert ok_no_port is False and "one-time USB-C flash" in msg_no_port

    # 2. UI SettingsCoordinator action wiring via DesktopMockSystemControl
    store = InMemorySettingsStore()
    mock_sys = DesktopMockSystemControl()
    win = create_app(settings_store=store, system_control=mock_sys, dev_mode=True, kiosk=False, tick_ms=100)
    try:
        win.settings_coordinator.execute_action("hw.flash_esp32")
        deadline = time.monotonic() + 2.0
        while "flash_esp32" not in mock_sys.actions_triggered and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.02)
        assert "flash_esp32" in mock_sys.actions_triggered

        win.settings_coordinator.execute_action("hw.update_and_flash_esp32")
        deadline = time.monotonic() + 2.0
        while (
            "update_and_flash_esp32" not in mock_sys.actions_triggered
            or "restart_app" not in mock_sys.actions_triggered
        ) and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.02)
        assert "update_and_flash_esp32" in mock_sys.actions_triggered
        assert "restart_app" in mock_sys.actions_triggered
    finally:
        win.close()



def test_linux_rpi_wifi_nmcli_parsing_and_sudo_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify nmcli terse parsing (escaped colons), dedupe, saved reconnect, hidden connect, and sudo fallback."""
    import subprocess
    from vitalsense5.adapters.system_control import LinuxRPiSystemControl

    calls: list[list[str]] = []

    def _fake_which(name: str) -> str | None:
        if name == "nmcli":
            return "/usr/bin/nmcli"
        if name == "sudo":
            return "/usr/bin/sudo"
        return None

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        # Simulate Polkit denial when turning radio off without sudo
        if cmd == ["/usr/bin/nmcli", "radio", "wifi", "off"]:
            return subprocess.CompletedProcess(
                cmd, returncode=10, stdout="", stderr="Error: Not authorized to control networking."
            )
        if cmd == ["/usr/bin/sudo", "-n", "/usr/bin/nmcli", "radio", "wifi", "off"]:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")
        if "radio" in cmd and "wifi" in cmd:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="enabled\n", stderr="")
        if cmd[-3:] == ["connection", "show"] or cmd[-2:] == ["connection", "show"]:
            return subprocess.CompletedProcess(
                cmd,
                returncode=0,
                stdout="My\\:Home:802-11-wireless\nWired connection 1:802-3-ethernet\n",
                stderr="",
            )
        if "list" in cmd and "IN-USE,SSID,SIGNAL,SECURITY" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                returncode=0,
                stdout=(
                    "*:My\\:Home:75:WPA2\n"
                    " :My\\:Home:60:WPA2\n"
                    " :Hospital-Guest:82:\n"
                    " :Clinic-5G:90:WPA2\n"
                    " ::40:WPA2\n"
                ),
                stderr="",
            )
        if "list" in cmd and "ACTIVE,SSID,SIGNAL" in cmd:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="yes:My\\:Home:75\nno:Clinic-5G:90\n", stderr="")
        if cmd[-2:] == ["dev", "status"]:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="wlan0:wifi:connected\n", stderr="")
        if "IP4.ADDRESS" in cmd:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="IP4.ADDRESS[1]:192.168.1.55/24\n", stderr="")
        return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr("vitalsense5.adapters.system_control.shutil.which", _fake_which)
    monkeypatch.setattr(subprocess, "run", _fake_run)

    ctrl = LinuxRPiSystemControl()

    st = ctrl.get_wifi_status()
    assert st.enabled is True
    assert st.connected is True
    assert st.ssid == "My:Home"
    assert st.ip_address == "192.168.1.55"
    assert st.signal == 75

    ok_scan, nets, _ = ctrl.scan_wifi_networks()
    assert ok_scan is True
    assert [n.ssid for n in nets] == ["My:Home", "Clinic-5G", "Hospital-Guest"]
    assert nets[0].in_use is True and nets[0].saved is True and nets[0].signal == 75
    assert nets[2].security == ""

    # Sudo fallback when nmcli returns permission error
    ok_off, msg_off = ctrl.set_wifi_enabled(False)
    assert ok_off is True and "OFF" in msg_off
    assert ["/usr/bin/sudo", "-n", "/usr/bin/nmcli", "radio", "wifi", "off"] in calls

    # Saved reconnect without password uses `connection up id`
    calls.clear()
    ok_re, _ = ctrl.connect_wifi("My:Home", password="")
    assert ok_re is True
    assert any(c == ["/usr/bin/nmcli", "connection", "up", "id", "My:Home"] for c in calls)

    # Hidden connect with password passes `password` and `hidden yes`
    calls.clear()
    ok_hid, _ = ctrl.connect_wifi("HiddenLab", password="secret-value", hidden=True)
    assert ok_hid is True
    assert any(
        c == ["/usr/bin/nmcli", "dev", "wifi", "connect", "HiddenLab", "password", "secret-value", "hidden", "yes"]
        for c in calls
    )

    ok_disc, _ = ctrl.disconnect_wifi()
    assert ok_disc is True
    assert any(c == ["/usr/bin/nmcli", "dev", "disconnect", "wlan0"] for c in calls)

    ok_fgt, _ = ctrl.forget_wifi("My:Home")
    assert ok_fgt is True
    assert any(c == ["/usr/bin/nmcli", "connection", "delete", "id", "My:Home"] for c in calls)


def test_desktop_mock_wifi_state_transitions() -> None:
    from vitalsense5.adapters.system_control import DesktopMockSystemControl

    sc = DesktopMockSystemControl()
    st0 = sc.get_wifi_status()
    assert st0.enabled is True and st0.connected is True and st0.ssid == "VitalSense-Lab"

    ok_s, nets, _ = sc.scan_wifi_networks()
    assert ok_s is True and len(nets) >= 3

    ok_c, _ = sc.connect_wifi("Phone-Hotspot", password="pw123")
    assert ok_c is True
    assert sc.get_wifi_status().ssid == "Phone-Hotspot"

    ok_d, _ = sc.disconnect_wifi()
    assert ok_d is True
    assert sc.get_wifi_status().connected is False

    ok_f, _ = sc.forget_wifi("Phone-Hotspot")
    assert ok_f is True

    ok_off, _ = sc.set_wifi_enabled(False)
    assert ok_off is True
    assert sc.get_wifi_status().enabled is False
    ok_scan_off, nets_off, _ = sc.scan_wifi_networks()
    assert ok_scan_off is False and nets_off == []


def test_settings_screen_network_wifi_manager_ui(qapp: QApplication, tmp_path: Path) -> None:
    import json
    import time
    from PyQt6.QtWidgets import QLabel, QPushButton
    from vitalsense5.adapters.settings_store import JsonSettingsStore
    from vitalsense5.adapters.system_control import DesktopMockSystemControl
    from vitalsense5.screens.settings_screen import SettingsScreen

    settings_path = tmp_path / "settings.json"
    store = JsonSettingsStore(path=settings_path)
    sc = DesktopMockSystemControl()
    screen = SettingsScreen(settings_store=store, system_control=sc)
    try:
        screen.select_category("user.cloud")
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            QApplication.processEvents()
            if screen.findChild(QPushButton, "wifi_net_Phone_Hotspot") is not None:
                break
            time.sleep(0.02)

        btn_net = screen.findChild(QPushButton, "wifi_net_Phone_Hotspot")
        assert btn_net is not None
        assert screen.findChild(QPushButton, "wifi_btn_scan") is not None
        assert screen.findChild(QPushButton, "wifi_btn_manual") is not None

        # Cloud settings remain present below the Wi-Fi card
        assert "cloud_server_url" in dict(screen.get_value_line_edits())

        # Tapping a network opens the inline connect panel and registers inputs for virtual keyboard
        btn_net.click()
        QApplication.processEvents()
        edits = dict(screen.get_value_line_edits())
        assert "wifi.ssid" in edits and "wifi.password" in edits
        edits["wifi.password"].setText("SuperSecretWifiPass!")

        btn_connect = screen.findChild(QPushButton, "wifi_btn_connect")
        assert btn_connect is not None
        btn_connect.click()

        deadline = time.monotonic() + 2.0
        while sc.get_wifi_status().ssid != "Phone-Hotspot" and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.02)
        QApplication.processEvents()
        assert sc.get_wifi_status().ssid == "Phone-Hotspot"

        lbl_status = screen.findChild(QLabel, "lbl_wifi_status")
        assert lbl_status is not None and "Phone-Hotspot" in lbl_status.text()

        # Verify Wi-Fi password is never persisted in settings.json
        if settings_path.is_file():
            raw = settings_path.read_text(encoding="utf-8")
            assert "SuperSecretWifiPass!" not in raw
            data = json.loads(raw)
            assert "wifi.password" not in data.get("values", data)
    finally:
        screen.close()


def test_hotswap_serial_on_connect_sync_and_missing_port_resilience(qapp: QApplication) -> None:
    store = InMemorySettingsStore()
    store.update_setting("sensor.mode", "On-Board")
    store.update_setting("hw.led_red_pa", 56)
    store.update_setting("hw.led_ir_pa", 60)
    store.update_setting("hw.ir_finger_threshold", 75000)

    pipe = _FakeSerialPipe(auto_ack=True)
    created_serials: list[SerialVitalAdapter] = []

    def _factory(*, mode: str, serial_port: str, baudrate: int, mock_profile: str):
        if mode == "Mock Simulator":
            return MockVitalDataAdapter(initial_profile=mock_profile)
        if serial_port == "/dev/nonexistent_vs5_port":
            def _fail_open(_p, _b, timeout=0.5):
                raise OSError("Port does not exist")
            ad = SerialVitalAdapter(port=serial_port, baudrate=baudrate, serial_factory=_fail_open)
        else:
            ad = SerialVitalAdapter(
                port=serial_port,
                baudrate=baudrate,
                serial_factory=lambda _p, _b, timeout=0.5: pipe,
            )
        created_serials.append(ad)
        return ad

    win = create_app(
        settings_store=store,
        adapter_factory=_factory,
        dev_mode=True,
        kiosk=False,
        tick_ms=100,
    )
    try:
        win.show()
        QApplication.processEvents()
        QTest.mouseClick(win.main_screen.btn_settings, Qt.MouseButton.LeftButton)
        QApplication.processEvents()
        ss = win.settings_screen

        # Switch from Mock Simulator to Serial (ESP32)
        ss.select_category("dev.source")
        QApplication.processEvents()
        dd_src = ss.findChild(QPushButton, "settings_dropdown_source_adapter_mode")
        assert dd_src is not None
        QTest.mouseClick(dd_src, Qt.MouseButton.LeftButton)
        QApplication.processEvents()
        opt_serial = ss.findChild(QPushButton, "settings_dropdown_opt_source_adapter_mode_0")
        assert opt_serial is not None
        QTest.mouseClick(opt_serial, Qt.MouseButton.LeftButton)
        QApplication.processEvents()

        assert len(created_serials) == 1
        # Feed first telemetry packet -> must trigger on-connect hardware sync because config was applied BEFORE start()
        pipe.feed_rx({"type": "t", "up": 5, "src": "onboard", "clip": 0, "ob": 1, "f": 1, "v": 8.0, "i": 200, "soc": 80, "chg": 0, "drp": 0})
        deadline = time.monotonic() + 2.0
        while len(pipe.tx_lines) < 3 and time.monotonic() < deadline:
            time.sleep(0.02)

        synced = [json.loads(line) for line in pipe.tx_lines[:3]]
        assert synced[0] == {"cmd": "set_sensor_mode", "mode": "onboard"}
        assert synced[1] == {"cmd": "set_led_current", "red": 56, "ir": 60}
        assert synced[2] == {"cmd": "set_ir_threshold", "threshold": 75000}

        # Now switch serial port to a non-existent device -> must NOT hang UI or crash
        store.update_setting("source.serial_port", "/dev/nonexistent_vs5_port")
        win.settings_coordinator.handle_setting_changed("source.serial_port", "/dev/nonexistent_vs5_port")
        QTest.qWait(120)
        QApplication.processEvents()
        assert len(created_serials) == 2
        assert win._poll_timer.isActive()  # noqa: SLF001
    finally:
        win.close()



def test_linux_rpi_wifi_nmcli_parsing_and_sudo_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify nmcli terse parsing (escaped colons), dedupe, saved reconnect, hidden connect, and sudo fallback."""
    import subprocess
    from vitalsense5.adapters.system_control import LinuxRPiSystemControl

    calls: list[list[str]] = []

    def _fake_which(name: str) -> str | None:
        if name == "nmcli":
            return "/usr/bin/nmcli"
        if name == "sudo":
            return "/usr/bin/sudo"
        return None

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        # Simulate Polkit denial when turning radio off without sudo
        if cmd == ["/usr/bin/nmcli", "radio", "wifi", "off"]:
            return subprocess.CompletedProcess(
                cmd, returncode=10, stdout="", stderr="Error: Not authorized to control networking."
            )
        if cmd == ["/usr/bin/sudo", "-n", "/usr/bin/nmcli", "radio", "wifi", "off"]:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")
        if "radio" in cmd and "wifi" in cmd:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="enabled\n", stderr="")
        if cmd[-3:] == ["connection", "show"] or cmd[-2:] == ["connection", "show"]:
            return subprocess.CompletedProcess(
                cmd,
                returncode=0,
                stdout="My\\:Home:802-11-wireless\nWired connection 1:802-3-ethernet\n",
                stderr="",
            )
        if "list" in cmd and "IN-USE,SSID,SIGNAL,SECURITY" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                returncode=0,
                stdout=(
                    "*:My\\:Home:75:WPA2\n"
                    " :My\\:Home:60:WPA2\n"
                    " :Hospital-Guest:82:\n"
                    " :Clinic-5G:90:WPA2\n"
                    " ::40:WPA2\n"
                ),
                stderr="",
            )
        if "list" in cmd and "ACTIVE,SSID,SIGNAL" in cmd:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="yes:My\\:Home:75\nno:Clinic-5G:90\n", stderr="")
        if cmd[-2:] == ["dev", "status"]:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="wlan0:wifi:connected\n", stderr="")
        if "IP4.ADDRESS" in cmd:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="IP4.ADDRESS[1]:192.168.1.55/24\n", stderr="")
        return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr("vitalsense5.adapters.system_control.shutil.which", _fake_which)
    monkeypatch.setattr(subprocess, "run", _fake_run)

    ctrl = LinuxRPiSystemControl()

    st = ctrl.get_wifi_status()
    assert st.enabled is True
    assert st.connected is True
    assert st.ssid == "My:Home"
    assert st.ip_address == "192.168.1.55"
    assert st.signal == 75

    ok_scan, nets, _ = ctrl.scan_wifi_networks()
    assert ok_scan is True
    assert [n.ssid for n in nets] == ["My:Home", "Clinic-5G", "Hospital-Guest"]
    assert nets[0].in_use is True and nets[0].saved is True and nets[0].signal == 75
    assert nets[2].security == ""

    # Sudo fallback when nmcli returns permission error
    ok_off, msg_off = ctrl.set_wifi_enabled(False)
    assert ok_off is True and "OFF" in msg_off
    assert ["/usr/bin/sudo", "-n", "/usr/bin/nmcli", "radio", "wifi", "off"] in calls

    # Saved reconnect without password uses `connection up id`
    calls.clear()
    ok_re, _ = ctrl.connect_wifi("My:Home", password="")
    assert ok_re is True
    assert any(c == ["/usr/bin/nmcli", "connection", "up", "id", "My:Home"] for c in calls)

    # Hidden connect with password passes `password` and `hidden yes`
    calls.clear()
    ok_hid, _ = ctrl.connect_wifi("HiddenLab", password="secret-value", hidden=True)
    assert ok_hid is True
    assert any(
        c == ["/usr/bin/nmcli", "dev", "wifi", "connect", "HiddenLab", "password", "secret-value", "hidden", "yes"]
        for c in calls
    )

    ok_disc, _ = ctrl.disconnect_wifi()
    assert ok_disc is True
    assert any(c == ["/usr/bin/nmcli", "dev", "disconnect", "wlan0"] for c in calls)

    ok_fgt, _ = ctrl.forget_wifi("My:Home")
    assert ok_fgt is True
    assert any(c == ["/usr/bin/nmcli", "connection", "delete", "id", "My:Home"] for c in calls)


def test_desktop_mock_wifi_state_transitions() -> None:
    from vitalsense5.adapters.system_control import DesktopMockSystemControl

    sc = DesktopMockSystemControl()
    st0 = sc.get_wifi_status()
    assert st0.enabled is True and st0.connected is True and st0.ssid == "VitalSense-Lab"

    ok_s, nets, _ = sc.scan_wifi_networks()
    assert ok_s is True and len(nets) >= 3

    ok_c, _ = sc.connect_wifi("Phone-Hotspot", password="pw123")
    assert ok_c is True
    assert sc.get_wifi_status().ssid == "Phone-Hotspot"

    ok_d, _ = sc.disconnect_wifi()
    assert ok_d is True
    assert sc.get_wifi_status().connected is False

    ok_f, _ = sc.forget_wifi("Phone-Hotspot")
    assert ok_f is True

    ok_off, _ = sc.set_wifi_enabled(False)
    assert ok_off is True
    assert sc.get_wifi_status().enabled is False
    ok_scan_off, nets_off, _ = sc.scan_wifi_networks()
    assert ok_scan_off is False and nets_off == []


def test_settings_screen_network_wifi_manager_ui(qapp: QApplication, tmp_path: Path) -> None:
    import json
    import time
    from PyQt6.QtWidgets import QLabel, QPushButton
    from vitalsense5.adapters.settings_store import JsonSettingsStore
    from vitalsense5.adapters.system_control import DesktopMockSystemControl
    from vitalsense5.screens.settings_screen import SettingsScreen

    settings_path = tmp_path / "settings.json"
    store = JsonSettingsStore(path=settings_path)
    sc = DesktopMockSystemControl()
    screen = SettingsScreen(settings_store=store, system_control=sc)
    try:
        screen.select_category("user.cloud")
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            QApplication.processEvents()
            if screen.findChild(QPushButton, "wifi_net_Phone_Hotspot") is not None:
                break
            time.sleep(0.02)

        btn_net = screen.findChild(QPushButton, "wifi_net_Phone_Hotspot")
        assert btn_net is not None
        assert screen.findChild(QPushButton, "wifi_btn_scan") is not None
        assert screen.findChild(QPushButton, "wifi_btn_manual") is not None

        # Cloud settings remain present below the Wi-Fi card
        assert "cloud_server_url" in dict(screen.get_value_line_edits())

        # Tapping a network opens the inline connect panel and registers inputs for virtual keyboard
        btn_net.click()
        QApplication.processEvents()
        edits = dict(screen.get_value_line_edits())
        assert "wifi.ssid" in edits and "wifi.password" in edits
        edits["wifi.password"].setText("SuperSecretWifiPass!")

        btn_connect = screen.findChild(QPushButton, "wifi_btn_connect")
        assert btn_connect is not None
        btn_connect.click()

        deadline = time.monotonic() + 2.0
        while sc.get_wifi_status().ssid != "Phone-Hotspot" and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.02)
        QApplication.processEvents()
        assert sc.get_wifi_status().ssid == "Phone-Hotspot"

        lbl_status = screen.findChild(QLabel, "lbl_wifi_status")
        assert lbl_status is not None and "Phone-Hotspot" in lbl_status.text()

        # Verify Wi-Fi password is never persisted in settings.json
        if settings_path.is_file():
            raw = settings_path.read_text(encoding="utf-8")
            assert "SuperSecretWifiPass!" not in raw
            data = json.loads(raw)
            assert "wifi.password" not in data.get("values", data)
    finally:
        screen.close()


def test_prebuilt_firmware_and_esp32_flash_update_actions(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib
    import json
    import subprocess
    import time
    from pathlib import Path
    from vitalsense5.adapters.system_control import LinuxRPiSystemControl

    repo_root = Path(__file__).resolve().parents[2]
    fw_bin = repo_root / "firmware" / "prebuilt" / "firmware.bin"
    meta_path = repo_root / "firmware" / "prebuilt" / "metadata.json"
    assert fw_bin.is_file() and fw_bin.stat().st_size > 100_000
    assert meta_path.is_file()
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["uart_ota"] is True
    assert isinstance(meta.get("md5"), str) and len(meta["md5"]) == 32
    assert meta["chip"] == "esp32s3"
    assert meta["flash_offset"] == "0x10000"
    assert meta["fifo_config"] == "0x3F"
    assert hashlib.sha256(fw_bin.read_bytes()).hexdigest() == meta["sha256"]

    # 1. LinuxRPiSystemControl.flash_esp32_firmware and update_app_and_flash_esp32 command verification
    recorded_cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, returncode=0, stdout="ok", stderr="")

    ctrl = LinuxRPiSystemControl()
    monkeypatch.setattr(subprocess, "run", _fake_run)
    monkeypatch.setattr("vitalsense5.adapters.system_control._detect_esp32_usb_port", lambda: "/dev/ttyACM0")
    monkeypatch.setattr("vitalsense5.adapters.system_control._find_esptool_cmd", lambda: ["/usr/bin/esptool"])
    monkeypatch.setattr("vitalsense5.adapters.system_control.shutil.which", lambda name: "/usr/bin/git" if name == "git" else None)
    monkeypatch.setattr(LinuxRPiSystemControl, "_resolve_uart_port_and_baud", staticmethod(lambda: ("/dev/ttyAMA0", 460800)))

    # 1) Primary UART OTA success path (without calling esptool)
    import io
    import struct
    import sys
    import types
    import zlib

    class _FakeSerial:
        def __init__(self, port, baudrate, timeout=0.5, write_timeout=2.0):
            self.port = port
            self.baudrate = baudrate
            self._rx = io.BytesIO()
            self._buf = bytearray()
            self._expected_size = 0
            self._received = 0
            self._chunks = 0

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def reset_input_buffer(self):
            pass

        def reset_output_buffer(self):
            pass

        def flush(self):
            pass

        def close(self):
            pass

        def _push_line(self, obj: dict):
            pos = self._rx.tell()
            rest = self._rx.read()
            self._rx = io.BytesIO(rest + (json.dumps(obj) + "\n").encode("utf-8"))
            self._rx.seek(0)

        def write(self, data: bytes):
            self._buf.extend(data)
            # Parse JSON command lines
            if b"\n" in self._buf and not self._buf.startswith(b"\xaa\x55"):
                line, rest = bytes(self._buf).split(b"\n", 1)
                self._buf = bytearray(rest)
                cmd = json.loads(line.decode("utf-8"))
                if cmd.get("cmd") == "ota_begin":
                    self._expected_size = int(cmd["size"])
                    self._push_line({"type": "ack", "cmd": "ota_begin", "ok": 1, "chunk_size": 512})
                return len(data)

            # Parse binary chunk frames: [0xAA, 0x55, len_le, payload, crc32_le]
            while len(self._buf) >= 8 and self._buf[0] == 0xAA and self._buf[1] == 0x55:
                length = struct.unpack_from("<H", self._buf, 2)[0]
                total = 4 + length + 4
                if len(self._buf) < total:
                    break
                payload = bytes(self._buf[4 : 4 + length])
                crc_got = struct.unpack_from("<I", self._buf, 4 + length)[0]
                assert crc_got == (zlib.crc32(payload) & 0xFFFFFFFF)
                del self._buf[:total]
                self._received += length
                self._chunks += 1
                self._push_line({"type": "ack", "cmd": "ota_chunk", "ok": 1, "offset": self._received})
                if self._received == self._expected_size:
                    self._push_line({"type": "ack", "cmd": "ota_end", "ok": 1, "size": self._received})
            return len(data)

        def readline(self):
            return self._rx.readline()

    fake_serial_mod = types.SimpleNamespace(Serial=_FakeSerial)
    monkeypatch.setitem(sys.modules, "serial", fake_serial_mod)

    ok_uart, msg_uart = ctrl.flash_esp32_firmware()
    assert ok_uart is True and "UART OTA" in msg_uart and "/dev/ttyAMA0" in msg_uart
    assert recorded_cmds == []

    # 2) Automatic USB-C esptool fallback when running ESP32 lacks UART OTA support
    monkeypatch.setattr(
        LinuxRPiSystemControl,
        "_flash_via_uart_ota",
        staticmethod(lambda *args, **kwargs: (False, "ESP32 rejected OTA: unknown_cmd", True)),
    )

    ok_flash, msg_flash = ctrl.flash_esp32_firmware()
    assert ok_flash is True and "/dev/ttyACM0" in msg_flash
    assert recorded_cmds[-1][:6] == ["/usr/bin/esptool", "--chip", "esp32s3", "--port", "/dev/ttyACM0", "--baud"]
    assert "write_flash" in recorded_cmds[-1] and "0x10000" in recorded_cmds[-1]

    recorded_cmds.clear()
    ok_upd, msg_upd = ctrl.update_app_and_flash_esp32()
    assert ok_upd is True and "restarting" in msg_upd.lower()
    assert any("checkout" in c and "logs/vitalsense5.log" in c for c in recorded_cmds)
    assert any("pull" in c and "--ff-only" in c for c in recorded_cmds)
    assert any("pip" in c and "--no-deps" in c for c in recorded_cmds)
    assert any("write_flash" in c and "0x10000" in c for c in recorded_cmds)

    # Error guard: missing USB port during fallback
    monkeypatch.setattr("vitalsense5.adapters.system_control._detect_esp32_usb_port", lambda: None)
    ok_no_port, msg_no_port = ctrl.flash_esp32_firmware()
    assert ok_no_port is False and "one-time USB-C flash" in msg_no_port

    # 2. UI SettingsCoordinator action wiring via DesktopMockSystemControl
    store = InMemorySettingsStore()
    mock_sys = DesktopMockSystemControl()
    win = create_app(settings_store=store, system_control=mock_sys, dev_mode=True, kiosk=False, tick_ms=100)
    try:
        win.settings_coordinator.execute_action("hw.flash_esp32")
        deadline = time.monotonic() + 2.0
        while "flash_esp32" not in mock_sys.actions_triggered and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.02)
        assert "flash_esp32" in mock_sys.actions_triggered

        win.settings_coordinator.execute_action("hw.update_and_flash_esp32")
        deadline = time.monotonic() + 2.0
        while (
            "update_and_flash_esp32" not in mock_sys.actions_triggered
            or "restart_app" not in mock_sys.actions_triggered
        ) and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.02)
        assert "update_and_flash_esp32" in mock_sys.actions_triggered
        assert "restart_app" in mock_sys.actions_triggered
    finally:
        win.close()



def test_linux_rpi_wifi_nmcli_parsing_and_sudo_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify nmcli terse parsing (escaped colons), dedupe, saved reconnect, hidden connect, and sudo fallback."""
    import subprocess
    from vitalsense5.adapters.system_control import LinuxRPiSystemControl

    calls: list[list[str]] = []

    def _fake_which(name: str) -> str | None:
        if name == "nmcli":
            return "/usr/bin/nmcli"
        if name == "sudo":
            return "/usr/bin/sudo"
        return None

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        # Simulate Polkit denial when turning radio off without sudo
        if cmd == ["/usr/bin/nmcli", "radio", "wifi", "off"]:
            return subprocess.CompletedProcess(
                cmd, returncode=10, stdout="", stderr="Error: Not authorized to control networking."
            )
        if cmd == ["/usr/bin/sudo", "-n", "/usr/bin/nmcli", "radio", "wifi", "off"]:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")
        if "radio" in cmd and "wifi" in cmd:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="enabled\n", stderr="")
        if cmd[-3:] == ["connection", "show"] or cmd[-2:] == ["connection", "show"]:
            return subprocess.CompletedProcess(
                cmd,
                returncode=0,
                stdout="My\\:Home:802-11-wireless\nWired connection 1:802-3-ethernet\n",
                stderr="",
            )
        if "list" in cmd and "IN-USE,SSID,SIGNAL,SECURITY" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                returncode=0,
                stdout=(
                    "*:My\\:Home:75:WPA2\n"
                    " :My\\:Home:60:WPA2\n"
                    " :Hospital-Guest:82:\n"
                    " :Clinic-5G:90:WPA2\n"
                    " ::40:WPA2\n"
                ),
                stderr="",
            )
        if "list" in cmd and "ACTIVE,SSID,SIGNAL" in cmd:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="yes:My\\:Home:75\nno:Clinic-5G:90\n", stderr="")
        if cmd[-2:] == ["dev", "status"]:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="wlan0:wifi:connected\n", stderr="")
        if "IP4.ADDRESS" in cmd:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="IP4.ADDRESS[1]:192.168.1.55/24\n", stderr="")
        return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr("vitalsense5.adapters.system_control.shutil.which", _fake_which)
    monkeypatch.setattr(subprocess, "run", _fake_run)

    ctrl = LinuxRPiSystemControl()

    st = ctrl.get_wifi_status()
    assert st.enabled is True
    assert st.connected is True
    assert st.ssid == "My:Home"
    assert st.ip_address == "192.168.1.55"
    assert st.signal == 75

    ok_scan, nets, _ = ctrl.scan_wifi_networks()
    assert ok_scan is True
    assert [n.ssid for n in nets] == ["My:Home", "Clinic-5G", "Hospital-Guest"]
    assert nets[0].in_use is True and nets[0].saved is True and nets[0].signal == 75
    assert nets[2].security == ""

    # Sudo fallback when nmcli returns permission error
    ok_off, msg_off = ctrl.set_wifi_enabled(False)
    assert ok_off is True and "OFF" in msg_off
    assert ["/usr/bin/sudo", "-n", "/usr/bin/nmcli", "radio", "wifi", "off"] in calls

    # Saved reconnect without password uses `connection up id`
    calls.clear()
    ok_re, _ = ctrl.connect_wifi("My:Home", password="")
    assert ok_re is True
    assert any(c == ["/usr/bin/nmcli", "connection", "up", "id", "My:Home"] for c in calls)

    # Hidden connect with password passes `password` and `hidden yes`
    calls.clear()
    ok_hid, _ = ctrl.connect_wifi("HiddenLab", password="secret-value", hidden=True)
    assert ok_hid is True
    assert any(
        c == ["/usr/bin/nmcli", "dev", "wifi", "connect", "HiddenLab", "password", "secret-value", "hidden", "yes"]
        for c in calls
    )

    ok_disc, _ = ctrl.disconnect_wifi()
    assert ok_disc is True
    assert any(c == ["/usr/bin/nmcli", "dev", "disconnect", "wlan0"] for c in calls)

    ok_fgt, _ = ctrl.forget_wifi("My:Home")
    assert ok_fgt is True
    assert any(c == ["/usr/bin/nmcli", "connection", "delete", "id", "My:Home"] for c in calls)


def test_desktop_mock_wifi_state_transitions() -> None:
    from vitalsense5.adapters.system_control import DesktopMockSystemControl

    sc = DesktopMockSystemControl()
    st0 = sc.get_wifi_status()
    assert st0.enabled is True and st0.connected is True and st0.ssid == "VitalSense-Lab"

    ok_s, nets, _ = sc.scan_wifi_networks()
    assert ok_s is True and len(nets) >= 3

    ok_c, _ = sc.connect_wifi("Phone-Hotspot", password="pw123")
    assert ok_c is True
    assert sc.get_wifi_status().ssid == "Phone-Hotspot"

    ok_d, _ = sc.disconnect_wifi()
    assert ok_d is True
    assert sc.get_wifi_status().connected is False

    ok_f, _ = sc.forget_wifi("Phone-Hotspot")
    assert ok_f is True

    ok_off, _ = sc.set_wifi_enabled(False)
    assert ok_off is True
    assert sc.get_wifi_status().enabled is False
    ok_scan_off, nets_off, _ = sc.scan_wifi_networks()
    assert ok_scan_off is False and nets_off == []


def test_settings_screen_network_wifi_manager_ui(qapp: QApplication, tmp_path: Path) -> None:
    import json
    import time
    from PyQt6.QtWidgets import QLabel, QPushButton
    from vitalsense5.adapters.settings_store import JsonSettingsStore
    from vitalsense5.adapters.system_control import DesktopMockSystemControl
    from vitalsense5.screens.settings_screen import SettingsScreen

    settings_path = tmp_path / "settings.json"
    store = JsonSettingsStore(path=settings_path)
    sc = DesktopMockSystemControl()
    screen = SettingsScreen(settings_store=store, system_control=sc)
    try:
        screen.select_category("user.cloud")
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            QApplication.processEvents()
            if screen.findChild(QPushButton, "wifi_net_Phone_Hotspot") is not None:
                break
            time.sleep(0.02)

        btn_net = screen.findChild(QPushButton, "wifi_net_Phone_Hotspot")
        assert btn_net is not None
        assert screen.findChild(QPushButton, "wifi_btn_scan") is not None
        assert screen.findChild(QPushButton, "wifi_btn_manual") is not None

        # Cloud settings remain present below the Wi-Fi card
        assert "cloud_server_url" in dict(screen.get_value_line_edits())

        # Tapping a network opens the inline connect panel and registers inputs for virtual keyboard
        btn_net.click()
        QApplication.processEvents()
        edits = dict(screen.get_value_line_edits())
        assert "wifi.ssid" in edits and "wifi.password" in edits
        edits["wifi.password"].setText("SuperSecretWifiPass!")

        btn_connect = screen.findChild(QPushButton, "wifi_btn_connect")
        assert btn_connect is not None
        btn_connect.click()

        deadline = time.monotonic() + 2.0
        while sc.get_wifi_status().ssid != "Phone-Hotspot" and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.02)
        QApplication.processEvents()
        assert sc.get_wifi_status().ssid == "Phone-Hotspot"

        lbl_status = screen.findChild(QLabel, "lbl_wifi_status")
        assert lbl_status is not None and "Phone-Hotspot" in lbl_status.text()

        # Verify Wi-Fi password is never persisted in settings.json
        if settings_path.is_file():
            raw = settings_path.read_text(encoding="utf-8")
            assert "SuperSecretWifiPass!" not in raw
            data = json.loads(raw)
            assert "wifi.password" not in data.get("values", data)
    finally:
        screen.close()


def test_custom_serial_port_editor_and_mock_mode_no_spurious_hotswap(qapp: QApplication) -> None:
    store = InMemorySettingsStore()
    hotswap_calls: list[tuple[str, str, int]] = []

    def _factory(*, mode: str, serial_port: str, baudrate: int, mock_profile: str):
        hotswap_calls.append((mode, serial_port, baudrate))
        return MockVitalDataAdapter(initial_profile=mock_profile)

    win = create_app(
        settings_store=store,
        adapter_factory=_factory,
        dev_mode=True,
        kiosk=False,
        tick_ms=100,
    )
    try:
        win.show()
        QApplication.processEvents()
        QTest.mouseClick(win.main_screen.btn_settings, Qt.MouseButton.LeftButton)
        QApplication.processEvents()
        ss = win.settings_screen

        # Diagnostics tab populates immediately on selection (no 1s wait)
        ss.select_category("dev.diagnostics")
        QApplication.processEvents()
        ro_link = ss.findChild(QLabel, "settings_readonly_diag_esp32_link")
        assert ro_link is not None and "Port:" in ro_link.text()

        # In Mock Simulator mode, open Data Source -> UART Serial Port -> Custom...
        ss.select_category("dev.source")
        QApplication.processEvents()
        dd_port = ss.findChild(QPushButton, "settings_dropdown_source_serial_port")
        assert dd_port is not None
        QTest.mouseClick(dd_port, Qt.MouseButton.LeftButton)
        QApplication.processEvents()

        # Find "Custom..." option button inside popover
        custom_opt = next(
            (
                b
                for b in ss._dropdown_popover.findChildren(QPushButton)  # noqa: SLF001
                if b.text() == "Custom..."
            ),
            None,
        )
        assert custom_opt is not None
        QTest.mouseClick(custom_opt, Qt.MouseButton.LeftButton)
        QApplication.processEvents()

        # Inline QLineEdit appears and VirtualKeyboardOverlay opens
        port_edit = ss.findChild(QLineEdit, "settings_value_source_serial_port")
        assert port_edit is not None
        port_edit.setText("/dev/ttyACM9")
        port_edit.editingFinished.emit()
        QTest.qWait(40)
        QApplication.processEvents()

        assert store.get_value("source.serial_port") == "/dev/ttyACM9"
        # Dropdown returns with custom port selected, and NO spurious hotswap occurred in Mock mode
        dd_port_after = ss.findChild(QPushButton, "settings_dropdown_source_serial_port")
        assert dd_port_after is not None
        assert "/dev/ttyACM9" in dd_port_after.text()
        assert hotswap_calls == []

        # Changing baudrate in Mock mode also must NOT trigger hotswap
        dd_baud = ss.findChild(QPushButton, "settings_dropdown_source_baudrate")
        assert dd_baud is not None
        QTest.mouseClick(dd_baud, Qt.MouseButton.LeftButton)
        QApplication.processEvents()
        opt_115200 = ss.findChild(QPushButton, "settings_dropdown_opt_source_baudrate_0")
        assert opt_115200 is not None
        QTest.mouseClick(opt_115200, Qt.MouseButton.LeftButton)
        QApplication.processEvents()
        assert store.get_value("source.baudrate") == "115200"
        assert hotswap_calls == []
    finally:
        win.close()



def test_linux_rpi_wifi_nmcli_parsing_and_sudo_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify nmcli terse parsing (escaped colons), dedupe, saved reconnect, hidden connect, and sudo fallback."""
    import subprocess
    from vitalsense5.adapters.system_control import LinuxRPiSystemControl

    calls: list[list[str]] = []

    def _fake_which(name: str) -> str | None:
        if name == "nmcli":
            return "/usr/bin/nmcli"
        if name == "sudo":
            return "/usr/bin/sudo"
        return None

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        # Simulate Polkit denial when turning radio off without sudo
        if cmd == ["/usr/bin/nmcli", "radio", "wifi", "off"]:
            return subprocess.CompletedProcess(
                cmd, returncode=10, stdout="", stderr="Error: Not authorized to control networking."
            )
        if cmd == ["/usr/bin/sudo", "-n", "/usr/bin/nmcli", "radio", "wifi", "off"]:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")
        if "radio" in cmd and "wifi" in cmd:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="enabled\n", stderr="")
        if cmd[-3:] == ["connection", "show"] or cmd[-2:] == ["connection", "show"]:
            return subprocess.CompletedProcess(
                cmd,
                returncode=0,
                stdout="My\\:Home:802-11-wireless\nWired connection 1:802-3-ethernet\n",
                stderr="",
            )
        if "list" in cmd and "IN-USE,SSID,SIGNAL,SECURITY" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                returncode=0,
                stdout=(
                    "*:My\\:Home:75:WPA2\n"
                    " :My\\:Home:60:WPA2\n"
                    " :Hospital-Guest:82:\n"
                    " :Clinic-5G:90:WPA2\n"
                    " ::40:WPA2\n"
                ),
                stderr="",
            )
        if "list" in cmd and "ACTIVE,SSID,SIGNAL" in cmd:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="yes:My\\:Home:75\nno:Clinic-5G:90\n", stderr="")
        if cmd[-2:] == ["dev", "status"]:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="wlan0:wifi:connected\n", stderr="")
        if "IP4.ADDRESS" in cmd:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="IP4.ADDRESS[1]:192.168.1.55/24\n", stderr="")
        return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr("vitalsense5.adapters.system_control.shutil.which", _fake_which)
    monkeypatch.setattr(subprocess, "run", _fake_run)

    ctrl = LinuxRPiSystemControl()

    st = ctrl.get_wifi_status()
    assert st.enabled is True
    assert st.connected is True
    assert st.ssid == "My:Home"
    assert st.ip_address == "192.168.1.55"
    assert st.signal == 75

    ok_scan, nets, _ = ctrl.scan_wifi_networks()
    assert ok_scan is True
    assert [n.ssid for n in nets] == ["My:Home", "Clinic-5G", "Hospital-Guest"]
    assert nets[0].in_use is True and nets[0].saved is True and nets[0].signal == 75
    assert nets[2].security == ""

    # Sudo fallback when nmcli returns permission error
    ok_off, msg_off = ctrl.set_wifi_enabled(False)
    assert ok_off is True and "OFF" in msg_off
    assert ["/usr/bin/sudo", "-n", "/usr/bin/nmcli", "radio", "wifi", "off"] in calls

    # Saved reconnect without password uses `connection up id`
    calls.clear()
    ok_re, _ = ctrl.connect_wifi("My:Home", password="")
    assert ok_re is True
    assert any(c == ["/usr/bin/nmcli", "connection", "up", "id", "My:Home"] for c in calls)

    # Hidden connect with password passes `password` and `hidden yes`
    calls.clear()
    ok_hid, _ = ctrl.connect_wifi("HiddenLab", password="secret-value", hidden=True)
    assert ok_hid is True
    assert any(
        c == ["/usr/bin/nmcli", "dev", "wifi", "connect", "HiddenLab", "password", "secret-value", "hidden", "yes"]
        for c in calls
    )

    ok_disc, _ = ctrl.disconnect_wifi()
    assert ok_disc is True
    assert any(c == ["/usr/bin/nmcli", "dev", "disconnect", "wlan0"] for c in calls)

    ok_fgt, _ = ctrl.forget_wifi("My:Home")
    assert ok_fgt is True
    assert any(c == ["/usr/bin/nmcli", "connection", "delete", "id", "My:Home"] for c in calls)


def test_desktop_mock_wifi_state_transitions() -> None:
    from vitalsense5.adapters.system_control import DesktopMockSystemControl

    sc = DesktopMockSystemControl()
    st0 = sc.get_wifi_status()
    assert st0.enabled is True and st0.connected is True and st0.ssid == "VitalSense-Lab"

    ok_s, nets, _ = sc.scan_wifi_networks()
    assert ok_s is True and len(nets) >= 3

    ok_c, _ = sc.connect_wifi("Phone-Hotspot", password="pw123")
    assert ok_c is True
    assert sc.get_wifi_status().ssid == "Phone-Hotspot"

    ok_d, _ = sc.disconnect_wifi()
    assert ok_d is True
    assert sc.get_wifi_status().connected is False

    ok_f, _ = sc.forget_wifi("Phone-Hotspot")
    assert ok_f is True

    ok_off, _ = sc.set_wifi_enabled(False)
    assert ok_off is True
    assert sc.get_wifi_status().enabled is False
    ok_scan_off, nets_off, _ = sc.scan_wifi_networks()
    assert ok_scan_off is False and nets_off == []


def test_settings_screen_network_wifi_manager_ui(qapp: QApplication, tmp_path: Path) -> None:
    import json
    import time
    from PyQt6.QtWidgets import QLabel, QPushButton
    from vitalsense5.adapters.settings_store import JsonSettingsStore
    from vitalsense5.adapters.system_control import DesktopMockSystemControl
    from vitalsense5.screens.settings_screen import SettingsScreen

    settings_path = tmp_path / "settings.json"
    store = JsonSettingsStore(path=settings_path)
    sc = DesktopMockSystemControl()
    screen = SettingsScreen(settings_store=store, system_control=sc)
    try:
        screen.select_category("user.cloud")
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            QApplication.processEvents()
            if screen.findChild(QPushButton, "wifi_net_Phone_Hotspot") is not None:
                break
            time.sleep(0.02)

        btn_net = screen.findChild(QPushButton, "wifi_net_Phone_Hotspot")
        assert btn_net is not None
        assert screen.findChild(QPushButton, "wifi_btn_scan") is not None
        assert screen.findChild(QPushButton, "wifi_btn_manual") is not None

        # Cloud settings remain present below the Wi-Fi card
        assert "cloud_server_url" in dict(screen.get_value_line_edits())

        # Tapping a network opens the inline connect panel and registers inputs for virtual keyboard
        btn_net.click()
        QApplication.processEvents()
        edits = dict(screen.get_value_line_edits())
        assert "wifi.ssid" in edits and "wifi.password" in edits
        edits["wifi.password"].setText("SuperSecretWifiPass!")

        btn_connect = screen.findChild(QPushButton, "wifi_btn_connect")
        assert btn_connect is not None
        btn_connect.click()

        deadline = time.monotonic() + 2.0
        while sc.get_wifi_status().ssid != "Phone-Hotspot" and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.02)
        QApplication.processEvents()
        assert sc.get_wifi_status().ssid == "Phone-Hotspot"

        lbl_status = screen.findChild(QLabel, "lbl_wifi_status")
        assert lbl_status is not None and "Phone-Hotspot" in lbl_status.text()

        # Verify Wi-Fi password is never persisted in settings.json
        if settings_path.is_file():
            raw = settings_path.read_text(encoding="utf-8")
            assert "SuperSecretWifiPass!" not in raw
            data = json.loads(raw)
            assert "wifi.password" not in data.get("values", data)
    finally:
        screen.close()


def test_prebuilt_firmware_and_esp32_flash_update_actions(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib
    import json
    import subprocess
    import time
    from pathlib import Path
    from vitalsense5.adapters.system_control import LinuxRPiSystemControl

    repo_root = Path(__file__).resolve().parents[2]
    fw_bin = repo_root / "firmware" / "prebuilt" / "firmware.bin"
    meta_path = repo_root / "firmware" / "prebuilt" / "metadata.json"
    assert fw_bin.is_file() and fw_bin.stat().st_size > 100_000
    assert meta_path.is_file()
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["uart_ota"] is True
    assert isinstance(meta.get("md5"), str) and len(meta["md5"]) == 32
    assert meta["chip"] == "esp32s3"
    assert meta["flash_offset"] == "0x10000"
    assert meta["fifo_config"] == "0x3F"
    assert hashlib.sha256(fw_bin.read_bytes()).hexdigest() == meta["sha256"]

    # 1. LinuxRPiSystemControl.flash_esp32_firmware and update_app_and_flash_esp32 command verification
    recorded_cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, returncode=0, stdout="ok", stderr="")

    ctrl = LinuxRPiSystemControl()
    monkeypatch.setattr(subprocess, "run", _fake_run)
    monkeypatch.setattr("vitalsense5.adapters.system_control._detect_esp32_usb_port", lambda: "/dev/ttyACM0")
    monkeypatch.setattr("vitalsense5.adapters.system_control._find_esptool_cmd", lambda: ["/usr/bin/esptool"])
    monkeypatch.setattr("vitalsense5.adapters.system_control.shutil.which", lambda name: "/usr/bin/git" if name == "git" else None)
    monkeypatch.setattr(LinuxRPiSystemControl, "_resolve_uart_port_and_baud", staticmethod(lambda: ("/dev/ttyAMA0", 460800)))

    # 1) Primary UART OTA success path (without calling esptool)
    import io
    import struct
    import sys
    import types
    import zlib

    class _FakeSerial:
        def __init__(self, port, baudrate, timeout=0.5, write_timeout=2.0):
            self.port = port
            self.baudrate = baudrate
            self._rx = io.BytesIO()
            self._buf = bytearray()
            self._expected_size = 0
            self._received = 0
            self._chunks = 0

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def reset_input_buffer(self):
            pass

        def reset_output_buffer(self):
            pass

        def flush(self):
            pass

        def close(self):
            pass

        def _push_line(self, obj: dict):
            pos = self._rx.tell()
            rest = self._rx.read()
            self._rx = io.BytesIO(rest + (json.dumps(obj) + "\n").encode("utf-8"))
            self._rx.seek(0)

        def write(self, data: bytes):
            self._buf.extend(data)
            # Parse JSON command lines
            if b"\n" in self._buf and not self._buf.startswith(b"\xaa\x55"):
                line, rest = bytes(self._buf).split(b"\n", 1)
                self._buf = bytearray(rest)
                cmd = json.loads(line.decode("utf-8"))
                if cmd.get("cmd") == "ota_begin":
                    self._expected_size = int(cmd["size"])
                    self._push_line({"type": "ack", "cmd": "ota_begin", "ok": 1, "chunk_size": 512})
                return len(data)

            # Parse binary chunk frames: [0xAA, 0x55, len_le, payload, crc32_le]
            while len(self._buf) >= 8 and self._buf[0] == 0xAA and self._buf[1] == 0x55:
                length = struct.unpack_from("<H", self._buf, 2)[0]
                total = 4 + length + 4
                if len(self._buf) < total:
                    break
                payload = bytes(self._buf[4 : 4 + length])
                crc_got = struct.unpack_from("<I", self._buf, 4 + length)[0]
                assert crc_got == (zlib.crc32(payload) & 0xFFFFFFFF)
                del self._buf[:total]
                self._received += length
                self._chunks += 1
                self._push_line({"type": "ack", "cmd": "ota_chunk", "ok": 1, "offset": self._received})
                if self._received == self._expected_size:
                    self._push_line({"type": "ack", "cmd": "ota_end", "ok": 1, "size": self._received})
            return len(data)

        def readline(self):
            return self._rx.readline()

    fake_serial_mod = types.SimpleNamespace(Serial=_FakeSerial)
    monkeypatch.setitem(sys.modules, "serial", fake_serial_mod)

    ok_uart, msg_uart = ctrl.flash_esp32_firmware()
    assert ok_uart is True and "UART OTA" in msg_uart and "/dev/ttyAMA0" in msg_uart
    assert recorded_cmds == []

    # 2) Automatic USB-C esptool fallback when running ESP32 lacks UART OTA support
    monkeypatch.setattr(
        LinuxRPiSystemControl,
        "_flash_via_uart_ota",
        staticmethod(lambda *args, **kwargs: (False, "ESP32 rejected OTA: unknown_cmd", True)),
    )

    ok_flash, msg_flash = ctrl.flash_esp32_firmware()
    assert ok_flash is True and "/dev/ttyACM0" in msg_flash
    assert recorded_cmds[-1][:6] == ["/usr/bin/esptool", "--chip", "esp32s3", "--port", "/dev/ttyACM0", "--baud"]
    assert "write_flash" in recorded_cmds[-1] and "0x10000" in recorded_cmds[-1]

    recorded_cmds.clear()
    ok_upd, msg_upd = ctrl.update_app_and_flash_esp32()
    assert ok_upd is True and "restarting" in msg_upd.lower()
    assert any("checkout" in c and "logs/vitalsense5.log" in c for c in recorded_cmds)
    assert any("pull" in c and "--ff-only" in c for c in recorded_cmds)
    assert any("pip" in c and "--no-deps" in c for c in recorded_cmds)
    assert any("write_flash" in c and "0x10000" in c for c in recorded_cmds)

    # Error guard: missing USB port during fallback
    monkeypatch.setattr("vitalsense5.adapters.system_control._detect_esp32_usb_port", lambda: None)
    ok_no_port, msg_no_port = ctrl.flash_esp32_firmware()
    assert ok_no_port is False and "one-time USB-C flash" in msg_no_port

    # 2. UI SettingsCoordinator action wiring via DesktopMockSystemControl
    store = InMemorySettingsStore()
    mock_sys = DesktopMockSystemControl()
    win = create_app(settings_store=store, system_control=mock_sys, dev_mode=True, kiosk=False, tick_ms=100)
    try:
        win.settings_coordinator.execute_action("hw.flash_esp32")
        deadline = time.monotonic() + 2.0
        while "flash_esp32" not in mock_sys.actions_triggered and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.02)
        assert "flash_esp32" in mock_sys.actions_triggered

        win.settings_coordinator.execute_action("hw.update_and_flash_esp32")
        deadline = time.monotonic() + 2.0
        while (
            "update_and_flash_esp32" not in mock_sys.actions_triggered
            or "restart_app" not in mock_sys.actions_triggered
        ) and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.02)
        assert "update_and_flash_esp32" in mock_sys.actions_triggered
        assert "restart_app" in mock_sys.actions_triggered
    finally:
        win.close()



def test_linux_rpi_wifi_nmcli_parsing_and_sudo_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify nmcli terse parsing (escaped colons), dedupe, saved reconnect, hidden connect, and sudo fallback."""
    import subprocess
    from vitalsense5.adapters.system_control import LinuxRPiSystemControl

    calls: list[list[str]] = []

    def _fake_which(name: str) -> str | None:
        if name == "nmcli":
            return "/usr/bin/nmcli"
        if name == "sudo":
            return "/usr/bin/sudo"
        return None

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        # Simulate Polkit denial when turning radio off without sudo
        if cmd == ["/usr/bin/nmcli", "radio", "wifi", "off"]:
            return subprocess.CompletedProcess(
                cmd, returncode=10, stdout="", stderr="Error: Not authorized to control networking."
            )
        if cmd == ["/usr/bin/sudo", "-n", "/usr/bin/nmcli", "radio", "wifi", "off"]:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")
        if "radio" in cmd and "wifi" in cmd:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="enabled\n", stderr="")
        if cmd[-3:] == ["connection", "show"] or cmd[-2:] == ["connection", "show"]:
            return subprocess.CompletedProcess(
                cmd,
                returncode=0,
                stdout="My\\:Home:802-11-wireless\nWired connection 1:802-3-ethernet\n",
                stderr="",
            )
        if "list" in cmd and "IN-USE,SSID,SIGNAL,SECURITY" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                returncode=0,
                stdout=(
                    "*:My\\:Home:75:WPA2\n"
                    " :My\\:Home:60:WPA2\n"
                    " :Hospital-Guest:82:\n"
                    " :Clinic-5G:90:WPA2\n"
                    " ::40:WPA2\n"
                ),
                stderr="",
            )
        if "list" in cmd and "ACTIVE,SSID,SIGNAL" in cmd:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="yes:My\\:Home:75\nno:Clinic-5G:90\n", stderr="")
        if cmd[-2:] == ["dev", "status"]:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="wlan0:wifi:connected\n", stderr="")
        if "IP4.ADDRESS" in cmd:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="IP4.ADDRESS[1]:192.168.1.55/24\n", stderr="")
        return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr("vitalsense5.adapters.system_control.shutil.which", _fake_which)
    monkeypatch.setattr(subprocess, "run", _fake_run)

    ctrl = LinuxRPiSystemControl()

    st = ctrl.get_wifi_status()
    assert st.enabled is True
    assert st.connected is True
    assert st.ssid == "My:Home"
    assert st.ip_address == "192.168.1.55"
    assert st.signal == 75

    ok_scan, nets, _ = ctrl.scan_wifi_networks()
    assert ok_scan is True
    assert [n.ssid for n in nets] == ["My:Home", "Clinic-5G", "Hospital-Guest"]
    assert nets[0].in_use is True and nets[0].saved is True and nets[0].signal == 75
    assert nets[2].security == ""

    # Sudo fallback when nmcli returns permission error
    ok_off, msg_off = ctrl.set_wifi_enabled(False)
    assert ok_off is True and "OFF" in msg_off
    assert ["/usr/bin/sudo", "-n", "/usr/bin/nmcli", "radio", "wifi", "off"] in calls

    # Saved reconnect without password uses `connection up id`
    calls.clear()
    ok_re, _ = ctrl.connect_wifi("My:Home", password="")
    assert ok_re is True
    assert any(c == ["/usr/bin/nmcli", "connection", "up", "id", "My:Home"] for c in calls)

    # Hidden connect with password passes `password` and `hidden yes`
    calls.clear()
    ok_hid, _ = ctrl.connect_wifi("HiddenLab", password="secret-value", hidden=True)
    assert ok_hid is True
    assert any(
        c == ["/usr/bin/nmcli", "dev", "wifi", "connect", "HiddenLab", "password", "secret-value", "hidden", "yes"]
        for c in calls
    )

    ok_disc, _ = ctrl.disconnect_wifi()
    assert ok_disc is True
    assert any(c == ["/usr/bin/nmcli", "dev", "disconnect", "wlan0"] for c in calls)

    ok_fgt, _ = ctrl.forget_wifi("My:Home")
    assert ok_fgt is True
    assert any(c == ["/usr/bin/nmcli", "connection", "delete", "id", "My:Home"] for c in calls)


def test_desktop_mock_wifi_state_transitions() -> None:
    from vitalsense5.adapters.system_control import DesktopMockSystemControl

    sc = DesktopMockSystemControl()
    st0 = sc.get_wifi_status()
    assert st0.enabled is True and st0.connected is True and st0.ssid == "VitalSense-Lab"

    ok_s, nets, _ = sc.scan_wifi_networks()
    assert ok_s is True and len(nets) >= 3

    ok_c, _ = sc.connect_wifi("Phone-Hotspot", password="pw123")
    assert ok_c is True
    assert sc.get_wifi_status().ssid == "Phone-Hotspot"

    ok_d, _ = sc.disconnect_wifi()
    assert ok_d is True
    assert sc.get_wifi_status().connected is False

    ok_f, _ = sc.forget_wifi("Phone-Hotspot")
    assert ok_f is True

    ok_off, _ = sc.set_wifi_enabled(False)
    assert ok_off is True
    assert sc.get_wifi_status().enabled is False
    ok_scan_off, nets_off, _ = sc.scan_wifi_networks()
    assert ok_scan_off is False and nets_off == []


def test_settings_screen_network_wifi_manager_ui(qapp: QApplication, tmp_path: Path) -> None:
    import json
    import time
    from PyQt6.QtWidgets import QLabel, QPushButton
    from vitalsense5.adapters.settings_store import JsonSettingsStore
    from vitalsense5.adapters.system_control import DesktopMockSystemControl
    from vitalsense5.screens.settings_screen import SettingsScreen

    settings_path = tmp_path / "settings.json"
    store = JsonSettingsStore(path=settings_path)
    sc = DesktopMockSystemControl()
    screen = SettingsScreen(settings_store=store, system_control=sc)
    try:
        screen.select_category("user.cloud")
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            QApplication.processEvents()
            if screen.findChild(QPushButton, "wifi_net_Phone_Hotspot") is not None:
                break
            time.sleep(0.02)

        btn_net = screen.findChild(QPushButton, "wifi_net_Phone_Hotspot")
        assert btn_net is not None
        assert screen.findChild(QPushButton, "wifi_btn_scan") is not None
        assert screen.findChild(QPushButton, "wifi_btn_manual") is not None

        # Cloud settings remain present below the Wi-Fi card
        assert "cloud_server_url" in dict(screen.get_value_line_edits())

        # Tapping a network opens the inline connect panel and registers inputs for virtual keyboard
        btn_net.click()
        QApplication.processEvents()
        edits = dict(screen.get_value_line_edits())
        assert "wifi.ssid" in edits and "wifi.password" in edits
        edits["wifi.password"].setText("SuperSecretWifiPass!")

        btn_connect = screen.findChild(QPushButton, "wifi_btn_connect")
        assert btn_connect is not None
        btn_connect.click()

        deadline = time.monotonic() + 2.0
        while sc.get_wifi_status().ssid != "Phone-Hotspot" and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.02)
        QApplication.processEvents()
        assert sc.get_wifi_status().ssid == "Phone-Hotspot"

        lbl_status = screen.findChild(QLabel, "lbl_wifi_status")
        assert lbl_status is not None and "Phone-Hotspot" in lbl_status.text()

        # Verify Wi-Fi password is never persisted in settings.json
        if settings_path.is_file():
            raw = settings_path.read_text(encoding="utf-8")
            assert "SuperSecretWifiPass!" not in raw
            data = json.loads(raw)
            assert "wifi.password" not in data.get("values", data)
    finally:
        screen.close()


def test_settings_screen_mnemonic_escaping_and_untruncated_action_buttons(
    qapp: QApplication,
) -> None:
    from vitalsense5.contracts import SETTINGS_CATEGORIES, SettingControlType

    store = InMemorySettingsStore()
    win = create_app(settings_store=store, dev_mode=True, kiosk=False, tick_ms=100)
    try:
        win.show()
        QApplication.processEvents()
        QTest.mouseClick(win.main_screen.btn_settings, Qt.MouseButton.LeftButton)
        QApplication.processEvents()
        ss = win.settings_screen

        # 1. Sidebar '&' must be escaped as '&&' so Qt renders literal '&' instead of a mnemonic
        btn_disp = ss.findChild(QPushButton, "settings_cat_user_display_power")
        assert btn_disp is not None
        assert btn_disp.text() == "Display && Power"
        for cat_id, _label, _scope in SETTINGS_CATEGORIES:
            btn = ss.findChild(QPushButton, f"settings_cat_{cat_id.replace('.', '_')}")
            assert btn is not None
            # Strip escaped '&&' pairs; zero unescaped single '&' may remain
            assert "&" not in btn.text().replace("&&", "")

        # 2. Every ACTION button across all User & Developer categories must fit without elision
        action_defs = [
            d for d in store.list_settings() if d.control_type == SettingControlType.ACTION
        ]
        assert len(action_defs) == 10
        categories_with_actions = sorted({d.category for d in action_defs})
        checked_keys: set[str] = set()
        for cat_id in categories_with_actions:
            ss.select_category(cat_id)
            QApplication.processEvents()
            for defn in action_defs:
                if defn.category != cat_id:
                    continue
                obj = f"settings_action_{defn.key.replace('.', '_').replace('-', '_')}"
                btn = ss.findChild(QPushButton, obj)
                assert btn is not None, f"Missing ACTION button {obj}"
                raw = btn.text()
                assert "&" not in raw.replace("&&", "")
                display = raw.replace("&&", "&")
                assert "..." not in display and "…" not in display, (
                    f"ACTION button {obj} truncated: {display!r}"
                )
                assert btn.fontMetrics().horizontalAdvance(display) <= btn.width() - 20, (
                    f"ACTION button {obj} text {display!r} overflows width {btn.width()}"
                )
                checked_keys.add(defn.key)
        assert checked_keys == {d.key for d in action_defs}
    finally:
        win.close()



def test_linux_rpi_wifi_nmcli_parsing_and_sudo_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify nmcli terse parsing (escaped colons), dedupe, saved reconnect, hidden connect, and sudo fallback."""
    import subprocess
    from vitalsense5.adapters.system_control import LinuxRPiSystemControl

    calls: list[list[str]] = []

    def _fake_which(name: str) -> str | None:
        if name == "nmcli":
            return "/usr/bin/nmcli"
        if name == "sudo":
            return "/usr/bin/sudo"
        return None

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        # Simulate Polkit denial when turning radio off without sudo
        if cmd == ["/usr/bin/nmcli", "radio", "wifi", "off"]:
            return subprocess.CompletedProcess(
                cmd, returncode=10, stdout="", stderr="Error: Not authorized to control networking."
            )
        if cmd == ["/usr/bin/sudo", "-n", "/usr/bin/nmcli", "radio", "wifi", "off"]:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")
        if "radio" in cmd and "wifi" in cmd:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="enabled\n", stderr="")
        if cmd[-3:] == ["connection", "show"] or cmd[-2:] == ["connection", "show"]:
            return subprocess.CompletedProcess(
                cmd,
                returncode=0,
                stdout="My\\:Home:802-11-wireless\nWired connection 1:802-3-ethernet\n",
                stderr="",
            )
        if "list" in cmd and "IN-USE,SSID,SIGNAL,SECURITY" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                returncode=0,
                stdout=(
                    "*:My\\:Home:75:WPA2\n"
                    " :My\\:Home:60:WPA2\n"
                    " :Hospital-Guest:82:\n"
                    " :Clinic-5G:90:WPA2\n"
                    " ::40:WPA2\n"
                ),
                stderr="",
            )
        if "list" in cmd and "ACTIVE,SSID,SIGNAL" in cmd:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="yes:My\\:Home:75\nno:Clinic-5G:90\n", stderr="")
        if cmd[-2:] == ["dev", "status"]:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="wlan0:wifi:connected\n", stderr="")
        if "IP4.ADDRESS" in cmd:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="IP4.ADDRESS[1]:192.168.1.55/24\n", stderr="")
        return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr("vitalsense5.adapters.system_control.shutil.which", _fake_which)
    monkeypatch.setattr(subprocess, "run", _fake_run)

    ctrl = LinuxRPiSystemControl()

    st = ctrl.get_wifi_status()
    assert st.enabled is True
    assert st.connected is True
    assert st.ssid == "My:Home"
    assert st.ip_address == "192.168.1.55"
    assert st.signal == 75

    ok_scan, nets, _ = ctrl.scan_wifi_networks()
    assert ok_scan is True
    assert [n.ssid for n in nets] == ["My:Home", "Clinic-5G", "Hospital-Guest"]
    assert nets[0].in_use is True and nets[0].saved is True and nets[0].signal == 75
    assert nets[2].security == ""

    # Sudo fallback when nmcli returns permission error
    ok_off, msg_off = ctrl.set_wifi_enabled(False)
    assert ok_off is True and "OFF" in msg_off
    assert ["/usr/bin/sudo", "-n", "/usr/bin/nmcli", "radio", "wifi", "off"] in calls

    # Saved reconnect without password uses `connection up id`
    calls.clear()
    ok_re, _ = ctrl.connect_wifi("My:Home", password="")
    assert ok_re is True
    assert any(c == ["/usr/bin/nmcli", "connection", "up", "id", "My:Home"] for c in calls)

    # Hidden connect with password passes `password` and `hidden yes`
    calls.clear()
    ok_hid, _ = ctrl.connect_wifi("HiddenLab", password="secret-value", hidden=True)
    assert ok_hid is True
    assert any(
        c == ["/usr/bin/nmcli", "dev", "wifi", "connect", "HiddenLab", "password", "secret-value", "hidden", "yes"]
        for c in calls
    )

    ok_disc, _ = ctrl.disconnect_wifi()
    assert ok_disc is True
    assert any(c == ["/usr/bin/nmcli", "dev", "disconnect", "wlan0"] for c in calls)

    ok_fgt, _ = ctrl.forget_wifi("My:Home")
    assert ok_fgt is True
    assert any(c == ["/usr/bin/nmcli", "connection", "delete", "id", "My:Home"] for c in calls)


def test_desktop_mock_wifi_state_transitions() -> None:
    from vitalsense5.adapters.system_control import DesktopMockSystemControl

    sc = DesktopMockSystemControl()
    st0 = sc.get_wifi_status()
    assert st0.enabled is True and st0.connected is True and st0.ssid == "VitalSense-Lab"

    ok_s, nets, _ = sc.scan_wifi_networks()
    assert ok_s is True and len(nets) >= 3

    ok_c, _ = sc.connect_wifi("Phone-Hotspot", password="pw123")
    assert ok_c is True
    assert sc.get_wifi_status().ssid == "Phone-Hotspot"

    ok_d, _ = sc.disconnect_wifi()
    assert ok_d is True
    assert sc.get_wifi_status().connected is False

    ok_f, _ = sc.forget_wifi("Phone-Hotspot")
    assert ok_f is True

    ok_off, _ = sc.set_wifi_enabled(False)
    assert ok_off is True
    assert sc.get_wifi_status().enabled is False
    ok_scan_off, nets_off, _ = sc.scan_wifi_networks()
    assert ok_scan_off is False and nets_off == []


def test_settings_screen_network_wifi_manager_ui(qapp: QApplication, tmp_path: Path) -> None:
    import json
    import time
    from PyQt6.QtWidgets import QLabel, QPushButton
    from vitalsense5.adapters.settings_store import JsonSettingsStore
    from vitalsense5.adapters.system_control import DesktopMockSystemControl
    from vitalsense5.screens.settings_screen import SettingsScreen

    settings_path = tmp_path / "settings.json"
    store = JsonSettingsStore(path=settings_path)
    sc = DesktopMockSystemControl()
    screen = SettingsScreen(settings_store=store, system_control=sc)
    try:
        screen.select_category("user.cloud")
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            QApplication.processEvents()
            if screen.findChild(QPushButton, "wifi_net_Phone_Hotspot") is not None:
                break
            time.sleep(0.02)

        btn_net = screen.findChild(QPushButton, "wifi_net_Phone_Hotspot")
        assert btn_net is not None
        assert screen.findChild(QPushButton, "wifi_btn_scan") is not None
        assert screen.findChild(QPushButton, "wifi_btn_manual") is not None

        # Cloud settings remain present below the Wi-Fi card
        assert "cloud_server_url" in dict(screen.get_value_line_edits())

        # Tapping a network opens the inline connect panel and registers inputs for virtual keyboard
        btn_net.click()
        QApplication.processEvents()
        edits = dict(screen.get_value_line_edits())
        assert "wifi.ssid" in edits and "wifi.password" in edits
        edits["wifi.password"].setText("SuperSecretWifiPass!")

        btn_connect = screen.findChild(QPushButton, "wifi_btn_connect")
        assert btn_connect is not None
        btn_connect.click()

        deadline = time.monotonic() + 2.0
        while sc.get_wifi_status().ssid != "Phone-Hotspot" and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.02)
        QApplication.processEvents()
        assert sc.get_wifi_status().ssid == "Phone-Hotspot"

        lbl_status = screen.findChild(QLabel, "lbl_wifi_status")
        assert lbl_status is not None and "Phone-Hotspot" in lbl_status.text()

        # Verify Wi-Fi password is never persisted in settings.json
        if settings_path.is_file():
            raw = settings_path.read_text(encoding="utf-8")
            assert "SuperSecretWifiPass!" not in raw
            data = json.loads(raw)
            assert "wifi.password" not in data.get("values", data)
    finally:
        screen.close()


def test_prebuilt_firmware_and_esp32_flash_update_actions(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib
    import json
    import subprocess
    import time
    from pathlib import Path
    from vitalsense5.adapters.system_control import LinuxRPiSystemControl

    repo_root = Path(__file__).resolve().parents[2]
    fw_bin = repo_root / "firmware" / "prebuilt" / "firmware.bin"
    meta_path = repo_root / "firmware" / "prebuilt" / "metadata.json"
    assert fw_bin.is_file() and fw_bin.stat().st_size > 100_000
    assert meta_path.is_file()
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["uart_ota"] is True
    assert isinstance(meta.get("md5"), str) and len(meta["md5"]) == 32
    assert meta["chip"] == "esp32s3"
    assert meta["flash_offset"] == "0x10000"
    assert meta["fifo_config"] == "0x3F"
    assert hashlib.sha256(fw_bin.read_bytes()).hexdigest() == meta["sha256"]

    # 1. LinuxRPiSystemControl.flash_esp32_firmware and update_app_and_flash_esp32 command verification
    recorded_cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, returncode=0, stdout="ok", stderr="")

    ctrl = LinuxRPiSystemControl()
    monkeypatch.setattr(subprocess, "run", _fake_run)
    monkeypatch.setattr("vitalsense5.adapters.system_control._detect_esp32_usb_port", lambda: "/dev/ttyACM0")
    monkeypatch.setattr("vitalsense5.adapters.system_control._find_esptool_cmd", lambda: ["/usr/bin/esptool"])
    monkeypatch.setattr("vitalsense5.adapters.system_control.shutil.which", lambda name: "/usr/bin/git" if name == "git" else None)
    monkeypatch.setattr(LinuxRPiSystemControl, "_resolve_uart_port_and_baud", staticmethod(lambda: ("/dev/ttyAMA0", 460800)))

    # 1) Primary UART OTA success path (without calling esptool)
    import io
    import struct
    import sys
    import types
    import zlib

    class _FakeSerial:
        def __init__(self, port, baudrate, timeout=0.5, write_timeout=2.0):
            self.port = port
            self.baudrate = baudrate
            self._rx = io.BytesIO()
            self._buf = bytearray()
            self._expected_size = 0
            self._received = 0
            self._chunks = 0

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def reset_input_buffer(self):
            pass

        def reset_output_buffer(self):
            pass

        def flush(self):
            pass

        def close(self):
            pass

        def _push_line(self, obj: dict):
            pos = self._rx.tell()
            rest = self._rx.read()
            self._rx = io.BytesIO(rest + (json.dumps(obj) + "\n").encode("utf-8"))
            self._rx.seek(0)

        def write(self, data: bytes):
            self._buf.extend(data)
            # Parse JSON command lines
            if b"\n" in self._buf and not self._buf.startswith(b"\xaa\x55"):
                line, rest = bytes(self._buf).split(b"\n", 1)
                self._buf = bytearray(rest)
                cmd = json.loads(line.decode("utf-8"))
                if cmd.get("cmd") == "ota_begin":
                    self._expected_size = int(cmd["size"])
                    self._push_line({"type": "ack", "cmd": "ota_begin", "ok": 1, "chunk_size": 512})
                return len(data)

            # Parse binary chunk frames: [0xAA, 0x55, len_le, payload, crc32_le]
            while len(self._buf) >= 8 and self._buf[0] == 0xAA and self._buf[1] == 0x55:
                length = struct.unpack_from("<H", self._buf, 2)[0]
                total = 4 + length + 4
                if len(self._buf) < total:
                    break
                payload = bytes(self._buf[4 : 4 + length])
                crc_got = struct.unpack_from("<I", self._buf, 4 + length)[0]
                assert crc_got == (zlib.crc32(payload) & 0xFFFFFFFF)
                del self._buf[:total]
                self._received += length
                self._chunks += 1
                self._push_line({"type": "ack", "cmd": "ota_chunk", "ok": 1, "offset": self._received})
                if self._received == self._expected_size:
                    self._push_line({"type": "ack", "cmd": "ota_end", "ok": 1, "size": self._received})
            return len(data)

        def readline(self):
            return self._rx.readline()

    fake_serial_mod = types.SimpleNamespace(Serial=_FakeSerial)
    monkeypatch.setitem(sys.modules, "serial", fake_serial_mod)

    ok_uart, msg_uart = ctrl.flash_esp32_firmware()
    assert ok_uart is True and "UART OTA" in msg_uart and "/dev/ttyAMA0" in msg_uart
    assert recorded_cmds == []

    # 2) Automatic USB-C esptool fallback when running ESP32 lacks UART OTA support
    monkeypatch.setattr(
        LinuxRPiSystemControl,
        "_flash_via_uart_ota",
        staticmethod(lambda *args, **kwargs: (False, "ESP32 rejected OTA: unknown_cmd", True)),
    )

    ok_flash, msg_flash = ctrl.flash_esp32_firmware()
    assert ok_flash is True and "/dev/ttyACM0" in msg_flash
    assert recorded_cmds[-1][:6] == ["/usr/bin/esptool", "--chip", "esp32s3", "--port", "/dev/ttyACM0", "--baud"]
    assert "write_flash" in recorded_cmds[-1] and "0x10000" in recorded_cmds[-1]

    recorded_cmds.clear()
    ok_upd, msg_upd = ctrl.update_app_and_flash_esp32()
    assert ok_upd is True and "restarting" in msg_upd.lower()
    assert any("checkout" in c and "logs/vitalsense5.log" in c for c in recorded_cmds)
    assert any("pull" in c and "--ff-only" in c for c in recorded_cmds)
    assert any("pip" in c and "--no-deps" in c for c in recorded_cmds)
    assert any("write_flash" in c and "0x10000" in c for c in recorded_cmds)

    # Error guard: missing USB port during fallback
    monkeypatch.setattr("vitalsense5.adapters.system_control._detect_esp32_usb_port", lambda: None)
    ok_no_port, msg_no_port = ctrl.flash_esp32_firmware()
    assert ok_no_port is False and "one-time USB-C flash" in msg_no_port

    # 2. UI SettingsCoordinator action wiring via DesktopMockSystemControl
    store = InMemorySettingsStore()
    mock_sys = DesktopMockSystemControl()
    win = create_app(settings_store=store, system_control=mock_sys, dev_mode=True, kiosk=False, tick_ms=100)
    try:
        win.settings_coordinator.execute_action("hw.flash_esp32")
        deadline = time.monotonic() + 2.0
        while "flash_esp32" not in mock_sys.actions_triggered and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.02)
        assert "flash_esp32" in mock_sys.actions_triggered

        win.settings_coordinator.execute_action("hw.update_and_flash_esp32")
        deadline = time.monotonic() + 2.0
        while (
            "update_and_flash_esp32" not in mock_sys.actions_triggered
            or "restart_app" not in mock_sys.actions_triggered
        ) and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.02)
        assert "update_and_flash_esp32" in mock_sys.actions_triggered
        assert "restart_app" in mock_sys.actions_triggered
    finally:
        win.close()



def test_linux_rpi_wifi_nmcli_parsing_and_sudo_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify nmcli terse parsing (escaped colons), dedupe, saved reconnect, hidden connect, and sudo fallback."""
    import subprocess
    from vitalsense5.adapters.system_control import LinuxRPiSystemControl

    calls: list[list[str]] = []

    def _fake_which(name: str) -> str | None:
        if name == "nmcli":
            return "/usr/bin/nmcli"
        if name == "sudo":
            return "/usr/bin/sudo"
        return None

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        # Simulate Polkit denial when turning radio off without sudo
        if cmd == ["/usr/bin/nmcli", "radio", "wifi", "off"]:
            return subprocess.CompletedProcess(
                cmd, returncode=10, stdout="", stderr="Error: Not authorized to control networking."
            )
        if cmd == ["/usr/bin/sudo", "-n", "/usr/bin/nmcli", "radio", "wifi", "off"]:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")
        if "radio" in cmd and "wifi" in cmd:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="enabled\n", stderr="")
        if cmd[-3:] == ["connection", "show"] or cmd[-2:] == ["connection", "show"]:
            return subprocess.CompletedProcess(
                cmd,
                returncode=0,
                stdout="My\\:Home:802-11-wireless\nWired connection 1:802-3-ethernet\n",
                stderr="",
            )
        if "list" in cmd and "IN-USE,SSID,SIGNAL,SECURITY" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                returncode=0,
                stdout=(
                    "*:My\\:Home:75:WPA2\n"
                    " :My\\:Home:60:WPA2\n"
                    " :Hospital-Guest:82:\n"
                    " :Clinic-5G:90:WPA2\n"
                    " ::40:WPA2\n"
                ),
                stderr="",
            )
        if "list" in cmd and "ACTIVE,SSID,SIGNAL" in cmd:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="yes:My\\:Home:75\nno:Clinic-5G:90\n", stderr="")
        if cmd[-2:] == ["dev", "status"]:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="wlan0:wifi:connected\n", stderr="")
        if "IP4.ADDRESS" in cmd:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="IP4.ADDRESS[1]:192.168.1.55/24\n", stderr="")
        return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr("vitalsense5.adapters.system_control.shutil.which", _fake_which)
    monkeypatch.setattr(subprocess, "run", _fake_run)

    ctrl = LinuxRPiSystemControl()

    st = ctrl.get_wifi_status()
    assert st.enabled is True
    assert st.connected is True
    assert st.ssid == "My:Home"
    assert st.ip_address == "192.168.1.55"
    assert st.signal == 75

    ok_scan, nets, _ = ctrl.scan_wifi_networks()
    assert ok_scan is True
    assert [n.ssid for n in nets] == ["My:Home", "Clinic-5G", "Hospital-Guest"]
    assert nets[0].in_use is True and nets[0].saved is True and nets[0].signal == 75
    assert nets[2].security == ""

    # Sudo fallback when nmcli returns permission error
    ok_off, msg_off = ctrl.set_wifi_enabled(False)
    assert ok_off is True and "OFF" in msg_off
    assert ["/usr/bin/sudo", "-n", "/usr/bin/nmcli", "radio", "wifi", "off"] in calls

    # Saved reconnect without password uses `connection up id`
    calls.clear()
    ok_re, _ = ctrl.connect_wifi("My:Home", password="")
    assert ok_re is True
    assert any(c == ["/usr/bin/nmcli", "connection", "up", "id", "My:Home"] for c in calls)

    # Hidden connect with password passes `password` and `hidden yes`
    calls.clear()
    ok_hid, _ = ctrl.connect_wifi("HiddenLab", password="secret-value", hidden=True)
    assert ok_hid is True
    assert any(
        c == ["/usr/bin/nmcli", "dev", "wifi", "connect", "HiddenLab", "password", "secret-value", "hidden", "yes"]
        for c in calls
    )

    ok_disc, _ = ctrl.disconnect_wifi()
    assert ok_disc is True
    assert any(c == ["/usr/bin/nmcli", "dev", "disconnect", "wlan0"] for c in calls)

    ok_fgt, _ = ctrl.forget_wifi("My:Home")
    assert ok_fgt is True
    assert any(c == ["/usr/bin/nmcli", "connection", "delete", "id", "My:Home"] for c in calls)


def test_desktop_mock_wifi_state_transitions() -> None:
    from vitalsense5.adapters.system_control import DesktopMockSystemControl

    sc = DesktopMockSystemControl()
    st0 = sc.get_wifi_status()
    assert st0.enabled is True and st0.connected is True and st0.ssid == "VitalSense-Lab"

    ok_s, nets, _ = sc.scan_wifi_networks()
    assert ok_s is True and len(nets) >= 3

    ok_c, _ = sc.connect_wifi("Phone-Hotspot", password="pw123")
    assert ok_c is True
    assert sc.get_wifi_status().ssid == "Phone-Hotspot"

    ok_d, _ = sc.disconnect_wifi()
    assert ok_d is True
    assert sc.get_wifi_status().connected is False

    ok_f, _ = sc.forget_wifi("Phone-Hotspot")
    assert ok_f is True

    ok_off, _ = sc.set_wifi_enabled(False)
    assert ok_off is True
    assert sc.get_wifi_status().enabled is False
    ok_scan_off, nets_off, _ = sc.scan_wifi_networks()
    assert ok_scan_off is False and nets_off == []


def test_settings_screen_network_wifi_manager_ui(qapp: QApplication, tmp_path: Path) -> None:
    import json
    import time
    from PyQt6.QtWidgets import QLabel, QPushButton
    from vitalsense5.adapters.settings_store import JsonSettingsStore
    from vitalsense5.adapters.system_control import DesktopMockSystemControl
    from vitalsense5.screens.settings_screen import SettingsScreen

    settings_path = tmp_path / "settings.json"
    store = JsonSettingsStore(path=settings_path)
    sc = DesktopMockSystemControl()
    screen = SettingsScreen(settings_store=store, system_control=sc)
    try:
        screen.select_category("user.cloud")
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            QApplication.processEvents()
            if screen.findChild(QPushButton, "wifi_net_Phone_Hotspot") is not None:
                break
            time.sleep(0.02)

        btn_net = screen.findChild(QPushButton, "wifi_net_Phone_Hotspot")
        assert btn_net is not None
        assert screen.findChild(QPushButton, "wifi_btn_scan") is not None
        assert screen.findChild(QPushButton, "wifi_btn_manual") is not None

        # Cloud settings remain present below the Wi-Fi card
        assert "cloud_server_url" in dict(screen.get_value_line_edits())

        # Tapping a network opens the inline connect panel and registers inputs for virtual keyboard
        btn_net.click()
        QApplication.processEvents()
        edits = dict(screen.get_value_line_edits())
        assert "wifi.ssid" in edits and "wifi.password" in edits
        edits["wifi.password"].setText("SuperSecretWifiPass!")

        btn_connect = screen.findChild(QPushButton, "wifi_btn_connect")
        assert btn_connect is not None
        btn_connect.click()

        deadline = time.monotonic() + 2.0
        while sc.get_wifi_status().ssid != "Phone-Hotspot" and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.02)
        QApplication.processEvents()
        assert sc.get_wifi_status().ssid == "Phone-Hotspot"

        lbl_status = screen.findChild(QLabel, "lbl_wifi_status")
        assert lbl_status is not None and "Phone-Hotspot" in lbl_status.text()

        # Verify Wi-Fi password is never persisted in settings.json
        if settings_path.is_file():
            raw = settings_path.read_text(encoding="utf-8")
            assert "SuperSecretWifiPass!" not in raw
            data = json.loads(raw)
            assert "wifi.password" not in data.get("values", data)
    finally:
        screen.close()


def test_prv_output_setting_updates_main_screen_column(qapp: QApplication) -> None:
    from vitalsense5.contracts import PRV_OUTPUT_OPTIONS, SettingScope, VitalSnapshot

    store = InMemorySettingsStore()
    defn = store.get_definition("display.prv_output")
    assert defn.category == "user.waveform"
    assert defn.scope == SettingScope.USER
    assert defn.default == "RMSSD (ms)"
    assert tuple(defn.options) == PRV_OUTPUT_OPTIONS
    assert len(PRV_OUTPUT_OPTIONS) == 7

    win = create_app(settings_store=store, dev_mode=False, kiosk=False, tick_ms=100)
    try:
        win.show()
        QApplication.processEvents()
        snap = VitalSnapshot(
            prv_mean_ms=820.4,
            prv_sdnn_ms=48.7,
            prv_rmssd_ms=42.2,
            prv_pnn50_pct=18.6,
            prv_lf_ms2=310.2,
            prv_hf_ms2=245.8,
            prv_lf_hf_ratio=1.26,
            rr_brpm=15.0,
            pi_percent=2.5,
            spo2_percent=98.0,
            bp_sys_mmhg=120,
            bp_dia_mmhg=80,
            bpm=73,
        )
        win.main_screen.update_vitals(snap)
        assert win.main_screen.vital_prv.lbl_sublabel.text() == "RMSSD"  # type: ignore[union-attr]
        assert win.main_screen.vital_prv.lbl_value.text() == "42"

        win.settings_coordinator.handle_setting_changed("display.prv_output", "pNN50 (%)")
        assert win.main_screen.vital_prv.lbl_sublabel.text() == "pNN50"  # type: ignore[union-attr]
        assert win.main_screen.vital_prv.lbl_unit.text() == "%"
        assert win.main_screen.vital_prv.lbl_value.text() == "18.6"

        win.settings_coordinator.handle_setting_changed("display.prv_output", "LF/HF Ratio")
        assert win.main_screen.vital_prv.lbl_sublabel.text() == "LF/HF"  # type: ignore[union-attr]
        assert win.main_screen.vital_prv.lbl_unit.text() == ""
        assert not win.main_screen.vital_prv.lbl_unit.isVisible()
        assert win.main_screen.vital_prv.lbl_value.text() == "1.26"
    finally:
        win.close()



def test_linux_rpi_wifi_nmcli_parsing_and_sudo_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify nmcli terse parsing (escaped colons), dedupe, saved reconnect, hidden connect, and sudo fallback."""
    import subprocess
    from vitalsense5.adapters.system_control import LinuxRPiSystemControl

    calls: list[list[str]] = []

    def _fake_which(name: str) -> str | None:
        if name == "nmcli":
            return "/usr/bin/nmcli"
        if name == "sudo":
            return "/usr/bin/sudo"
        return None

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        # Simulate Polkit denial when turning radio off without sudo
        if cmd == ["/usr/bin/nmcli", "radio", "wifi", "off"]:
            return subprocess.CompletedProcess(
                cmd, returncode=10, stdout="", stderr="Error: Not authorized to control networking."
            )
        if cmd == ["/usr/bin/sudo", "-n", "/usr/bin/nmcli", "radio", "wifi", "off"]:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")
        if "radio" in cmd and "wifi" in cmd:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="enabled\n", stderr="")
        if cmd[-3:] == ["connection", "show"] or cmd[-2:] == ["connection", "show"]:
            return subprocess.CompletedProcess(
                cmd,
                returncode=0,
                stdout="My\\:Home:802-11-wireless\nWired connection 1:802-3-ethernet\n",
                stderr="",
            )
        if "list" in cmd and "IN-USE,SSID,SIGNAL,SECURITY" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                returncode=0,
                stdout=(
                    "*:My\\:Home:75:WPA2\n"
                    " :My\\:Home:60:WPA2\n"
                    " :Hospital-Guest:82:\n"
                    " :Clinic-5G:90:WPA2\n"
                    " ::40:WPA2\n"
                ),
                stderr="",
            )
        if "list" in cmd and "ACTIVE,SSID,SIGNAL" in cmd:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="yes:My\\:Home:75\nno:Clinic-5G:90\n", stderr="")
        if cmd[-2:] == ["dev", "status"]:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="wlan0:wifi:connected\n", stderr="")
        if "IP4.ADDRESS" in cmd:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="IP4.ADDRESS[1]:192.168.1.55/24\n", stderr="")
        return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr("vitalsense5.adapters.system_control.shutil.which", _fake_which)
    monkeypatch.setattr(subprocess, "run", _fake_run)

    ctrl = LinuxRPiSystemControl()

    st = ctrl.get_wifi_status()
    assert st.enabled is True
    assert st.connected is True
    assert st.ssid == "My:Home"
    assert st.ip_address == "192.168.1.55"
    assert st.signal == 75

    ok_scan, nets, _ = ctrl.scan_wifi_networks()
    assert ok_scan is True
    assert [n.ssid for n in nets] == ["My:Home", "Clinic-5G", "Hospital-Guest"]
    assert nets[0].in_use is True and nets[0].saved is True and nets[0].signal == 75
    assert nets[2].security == ""

    # Sudo fallback when nmcli returns permission error
    ok_off, msg_off = ctrl.set_wifi_enabled(False)
    assert ok_off is True and "OFF" in msg_off
    assert ["/usr/bin/sudo", "-n", "/usr/bin/nmcli", "radio", "wifi", "off"] in calls

    # Saved reconnect without password uses `connection up id`
    calls.clear()
    ok_re, _ = ctrl.connect_wifi("My:Home", password="")
    assert ok_re is True
    assert any(c == ["/usr/bin/nmcli", "connection", "up", "id", "My:Home"] for c in calls)

    # Hidden connect with password passes `password` and `hidden yes`
    calls.clear()
    ok_hid, _ = ctrl.connect_wifi("HiddenLab", password="secret-value", hidden=True)
    assert ok_hid is True
    assert any(
        c == ["/usr/bin/nmcli", "dev", "wifi", "connect", "HiddenLab", "password", "secret-value", "hidden", "yes"]
        for c in calls
    )

    ok_disc, _ = ctrl.disconnect_wifi()
    assert ok_disc is True
    assert any(c == ["/usr/bin/nmcli", "dev", "disconnect", "wlan0"] for c in calls)

    ok_fgt, _ = ctrl.forget_wifi("My:Home")
    assert ok_fgt is True
    assert any(c == ["/usr/bin/nmcli", "connection", "delete", "id", "My:Home"] for c in calls)


def test_desktop_mock_wifi_state_transitions() -> None:
    from vitalsense5.adapters.system_control import DesktopMockSystemControl

    sc = DesktopMockSystemControl()
    st0 = sc.get_wifi_status()
    assert st0.enabled is True and st0.connected is True and st0.ssid == "VitalSense-Lab"

    ok_s, nets, _ = sc.scan_wifi_networks()
    assert ok_s is True and len(nets) >= 3

    ok_c, _ = sc.connect_wifi("Phone-Hotspot", password="pw123")
    assert ok_c is True
    assert sc.get_wifi_status().ssid == "Phone-Hotspot"

    ok_d, _ = sc.disconnect_wifi()
    assert ok_d is True
    assert sc.get_wifi_status().connected is False

    ok_f, _ = sc.forget_wifi("Phone-Hotspot")
    assert ok_f is True

    ok_off, _ = sc.set_wifi_enabled(False)
    assert ok_off is True
    assert sc.get_wifi_status().enabled is False
    ok_scan_off, nets_off, _ = sc.scan_wifi_networks()
    assert ok_scan_off is False and nets_off == []


def test_settings_screen_network_wifi_manager_ui(qapp: QApplication, tmp_path: Path) -> None:
    import json
    import time
    from PyQt6.QtWidgets import QLabel, QPushButton
    from vitalsense5.adapters.settings_store import JsonSettingsStore
    from vitalsense5.adapters.system_control import DesktopMockSystemControl
    from vitalsense5.screens.settings_screen import SettingsScreen

    settings_path = tmp_path / "settings.json"
    store = JsonSettingsStore(path=settings_path)
    sc = DesktopMockSystemControl()
    screen = SettingsScreen(settings_store=store, system_control=sc)
    try:
        screen.select_category("user.cloud")
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            QApplication.processEvents()
            if screen.findChild(QPushButton, "wifi_net_Phone_Hotspot") is not None:
                break
            time.sleep(0.02)

        btn_net = screen.findChild(QPushButton, "wifi_net_Phone_Hotspot")
        assert btn_net is not None
        assert screen.findChild(QPushButton, "wifi_btn_scan") is not None
        assert screen.findChild(QPushButton, "wifi_btn_manual") is not None

        # Cloud settings remain present below the Wi-Fi card
        assert "cloud_server_url" in dict(screen.get_value_line_edits())

        # Tapping a network opens the inline connect panel and registers inputs for virtual keyboard
        btn_net.click()
        QApplication.processEvents()
        edits = dict(screen.get_value_line_edits())
        assert "wifi.ssid" in edits and "wifi.password" in edits
        edits["wifi.password"].setText("SuperSecretWifiPass!")

        btn_connect = screen.findChild(QPushButton, "wifi_btn_connect")
        assert btn_connect is not None
        btn_connect.click()

        deadline = time.monotonic() + 2.0
        while sc.get_wifi_status().ssid != "Phone-Hotspot" and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.02)
        QApplication.processEvents()
        assert sc.get_wifi_status().ssid == "Phone-Hotspot"

        lbl_status = screen.findChild(QLabel, "lbl_wifi_status")
        assert lbl_status is not None and "Phone-Hotspot" in lbl_status.text()

        # Verify Wi-Fi password is never persisted in settings.json
        if settings_path.is_file():
            raw = settings_path.read_text(encoding="utf-8")
            assert "SuperSecretWifiPass!" not in raw
            data = json.loads(raw)
            assert "wifi.password" not in data.get("values", data)
    finally:
        screen.close()


def test_prebuilt_firmware_and_esp32_flash_update_actions(
    qapp: QApplication,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hashlib
    import json
    import subprocess
    import time
    from pathlib import Path
    from vitalsense5.adapters.system_control import LinuxRPiSystemControl

    repo_root = Path(__file__).resolve().parents[2]
    fw_bin = repo_root / "firmware" / "prebuilt" / "firmware.bin"
    meta_path = repo_root / "firmware" / "prebuilt" / "metadata.json"
    assert fw_bin.is_file() and fw_bin.stat().st_size > 100_000
    assert meta_path.is_file()
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["uart_ota"] is True
    assert isinstance(meta.get("md5"), str) and len(meta["md5"]) == 32
    assert meta["chip"] == "esp32s3"
    assert meta["flash_offset"] == "0x10000"
    assert meta["fifo_config"] == "0x3F"
    assert hashlib.sha256(fw_bin.read_bytes()).hexdigest() == meta["sha256"]

    # 1. LinuxRPiSystemControl.flash_esp32_firmware and update_app_and_flash_esp32 command verification
    recorded_cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, returncode=0, stdout="ok", stderr="")

    ctrl = LinuxRPiSystemControl()
    monkeypatch.setattr(subprocess, "run", _fake_run)
    monkeypatch.setattr("vitalsense5.adapters.system_control._detect_esp32_usb_port", lambda: "/dev/ttyACM0")
    monkeypatch.setattr("vitalsense5.adapters.system_control._find_esptool_cmd", lambda: ["/usr/bin/esptool"])
    monkeypatch.setattr("vitalsense5.adapters.system_control.shutil.which", lambda name: "/usr/bin/git" if name == "git" else None)
    monkeypatch.setattr(LinuxRPiSystemControl, "_resolve_uart_port_and_baud", staticmethod(lambda: ("/dev/ttyAMA0", 460800)))

    # 1) Primary UART OTA success path (without calling esptool)
    import io
    import struct
    import sys
    import types
    import zlib

    class _FakeSerial:
        def __init__(self, port, baudrate, timeout=0.5, write_timeout=2.0):
            self.port = port
            self.baudrate = baudrate
            self._rx = io.BytesIO()
            self._buf = bytearray()
            self._expected_size = 0
            self._received = 0
            self._chunks = 0

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def reset_input_buffer(self):
            pass

        def reset_output_buffer(self):
            pass

        def flush(self):
            pass

        def close(self):
            pass

        def _push_line(self, obj: dict):
            pos = self._rx.tell()
            rest = self._rx.read()
            self._rx = io.BytesIO(rest + (json.dumps(obj) + "\n").encode("utf-8"))
            self._rx.seek(0)

        def write(self, data: bytes):
            self._buf.extend(data)
            # Parse JSON command lines
            if b"\n" in self._buf and not self._buf.startswith(b"\xaa\x55"):
                line, rest = bytes(self._buf).split(b"\n", 1)
                self._buf = bytearray(rest)
                cmd = json.loads(line.decode("utf-8"))
                if cmd.get("cmd") == "ota_begin":
                    self._expected_size = int(cmd["size"])
                    self._push_line({"type": "ack", "cmd": "ota_begin", "ok": 1, "chunk_size": 512})
                return len(data)

            # Parse binary chunk frames: [0xAA, 0x55, len_le, payload, crc32_le]
            while len(self._buf) >= 8 and self._buf[0] == 0xAA and self._buf[1] == 0x55:
                length = struct.unpack_from("<H", self._buf, 2)[0]
                total = 4 + length + 4
                if len(self._buf) < total:
                    break
                payload = bytes(self._buf[4 : 4 + length])
                crc_got = struct.unpack_from("<I", self._buf, 4 + length)[0]
                assert crc_got == (zlib.crc32(payload) & 0xFFFFFFFF)
                del self._buf[:total]
                self._received += length
                self._chunks += 1
                self._push_line({"type": "ack", "cmd": "ota_chunk", "ok": 1, "offset": self._received})
                if self._received == self._expected_size:
                    self._push_line({"type": "ack", "cmd": "ota_end", "ok": 1, "size": self._received})
            return len(data)

        def readline(self):
            return self._rx.readline()

    fake_serial_mod = types.SimpleNamespace(Serial=_FakeSerial)
    monkeypatch.setitem(sys.modules, "serial", fake_serial_mod)

    ok_uart, msg_uart = ctrl.flash_esp32_firmware()
    assert ok_uart is True and "UART OTA" in msg_uart and "/dev/ttyAMA0" in msg_uart
    assert recorded_cmds == []

    # 2) Automatic USB-C esptool fallback when running ESP32 lacks UART OTA support
    monkeypatch.setattr(
        LinuxRPiSystemControl,
        "_flash_via_uart_ota",
        staticmethod(lambda *args, **kwargs: (False, "ESP32 rejected OTA: unknown_cmd", True)),
    )

    ok_flash, msg_flash = ctrl.flash_esp32_firmware()
    assert ok_flash is True and "/dev/ttyACM0" in msg_flash
    assert recorded_cmds[-1][:6] == ["/usr/bin/esptool", "--chip", "esp32s3", "--port", "/dev/ttyACM0", "--baud"]
    assert "write_flash" in recorded_cmds[-1] and "0x10000" in recorded_cmds[-1]

    recorded_cmds.clear()
    ok_upd, msg_upd = ctrl.update_app_and_flash_esp32()
    assert ok_upd is True and "restarting" in msg_upd.lower()
    assert any("checkout" in c and "logs/vitalsense5.log" in c for c in recorded_cmds)
    assert any("pull" in c and "--ff-only" in c for c in recorded_cmds)
    assert any("pip" in c and "--no-deps" in c for c in recorded_cmds)
    assert any("write_flash" in c and "0x10000" in c for c in recorded_cmds)

    # Error guard: missing USB port during fallback
    monkeypatch.setattr("vitalsense5.adapters.system_control._detect_esp32_usb_port", lambda: None)
    ok_no_port, msg_no_port = ctrl.flash_esp32_firmware()
    assert ok_no_port is False and "one-time USB-C flash" in msg_no_port

    # 2. UI SettingsCoordinator action wiring via DesktopMockSystemControl
    store = InMemorySettingsStore()
    mock_sys = DesktopMockSystemControl()
    win = create_app(settings_store=store, system_control=mock_sys, dev_mode=True, kiosk=False, tick_ms=100)
    try:
        win.settings_coordinator.execute_action("hw.flash_esp32")
        deadline = time.monotonic() + 2.0
        while "flash_esp32" not in mock_sys.actions_triggered and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.02)
        assert "flash_esp32" in mock_sys.actions_triggered

        win.settings_coordinator.execute_action("hw.update_and_flash_esp32")
        deadline = time.monotonic() + 2.0
        while (
            "update_and_flash_esp32" not in mock_sys.actions_triggered
            or "restart_app" not in mock_sys.actions_triggered
        ) and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.02)
        assert "update_and_flash_esp32" in mock_sys.actions_triggered
        assert "restart_app" in mock_sys.actions_triggered
    finally:
        win.close()


def test_linux_rpi_wifi_nmcli_parsing_and_sudo_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """Verify nmcli terse parsing (escaped colons), dedupe, saved reconnect, hidden connect, and sudo fallback."""
    import subprocess
    from vitalsense5.adapters.system_control import LinuxRPiSystemControl

    calls: list[list[str]] = []

    def _fake_which(name: str) -> str | None:
        if name == "nmcli":
            return "/usr/bin/nmcli"
        if name == "sudo":
            return "/usr/bin/sudo"
        return None

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        # Simulate Polkit denial when turning radio off without sudo
        if cmd == ["/usr/bin/nmcli", "radio", "wifi", "off"]:
            return subprocess.CompletedProcess(
                cmd, returncode=10, stdout="", stderr="Error: Not authorized to control networking."
            )
        if cmd == ["/usr/bin/sudo", "-n", "/usr/bin/nmcli", "radio", "wifi", "off"]:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")
        if "radio" in cmd and "wifi" in cmd:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="enabled\n", stderr="")
        if cmd[-3:] == ["connection", "show"] or cmd[-2:] == ["connection", "show"]:
            return subprocess.CompletedProcess(
                cmd,
                returncode=0,
                stdout="My\\:Home:802-11-wireless\nWired connection 1:802-3-ethernet\n",
                stderr="",
            )
        if "list" in cmd and "IN-USE,SSID,SIGNAL,SECURITY" in cmd:
            return subprocess.CompletedProcess(
                cmd,
                returncode=0,
                stdout=(
                    "*:My\\:Home:75:WPA2\n"
                    " :My\\:Home:60:WPA2\n"
                    " :Hospital-Guest:82:\n"
                    " :Clinic-5G:90:WPA2\n"
                    " ::40:WPA2\n"
                ),
                stderr="",
            )
        if "list" in cmd and "ACTIVE,SSID,SIGNAL" in cmd:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="yes:My\\:Home:75\nno:Clinic-5G:90\n", stderr="")
        if cmd[-2:] == ["dev", "status"]:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="wlan0:wifi:connected\n", stderr="")
        if "IP4.ADDRESS" in cmd:
            return subprocess.CompletedProcess(cmd, returncode=0, stdout="IP4.ADDRESS[1]:192.168.1.55/24\n", stderr="")
        return subprocess.CompletedProcess(cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr("vitalsense5.adapters.system_control.shutil.which", _fake_which)
    monkeypatch.setattr(subprocess, "run", _fake_run)

    ctrl = LinuxRPiSystemControl()

    st = ctrl.get_wifi_status()
    assert st.enabled is True
    assert st.connected is True
    assert st.ssid == "My:Home"
    assert st.ip_address == "192.168.1.55"
    assert st.signal == 75

    ok_scan, nets, _ = ctrl.scan_wifi_networks()
    assert ok_scan is True
    assert [n.ssid for n in nets] == ["My:Home", "Clinic-5G", "Hospital-Guest"]
    assert nets[0].in_use is True and nets[0].saved is True and nets[0].signal == 75
    assert nets[2].security == ""

    # Sudo fallback when nmcli returns permission error
    ok_off, msg_off = ctrl.set_wifi_enabled(False)
    assert ok_off is True and "OFF" in msg_off
    assert ["/usr/bin/sudo", "-n", "/usr/bin/nmcli", "radio", "wifi", "off"] in calls

    # Saved reconnect without password uses `connection up id`
    calls.clear()
    ok_re, _ = ctrl.connect_wifi("My:Home", password="")
    assert ok_re is True
    assert any(c == ["/usr/bin/nmcli", "connection", "up", "id", "My:Home"] for c in calls)

    # Hidden connect with password passes `password` and `hidden yes`
    calls.clear()
    ok_hid, _ = ctrl.connect_wifi("HiddenLab", password="secret-value", hidden=True)
    assert ok_hid is True
    assert any(
        c == ["/usr/bin/nmcli", "dev", "wifi", "connect", "HiddenLab", "password", "secret-value", "hidden", "yes"]
        for c in calls
    )

    ok_disc, _ = ctrl.disconnect_wifi()
    assert ok_disc is True
    assert any(c == ["/usr/bin/nmcli", "dev", "disconnect", "wlan0"] for c in calls)

    ok_fgt, _ = ctrl.forget_wifi("My:Home")
    assert ok_fgt is True
    assert any(c == ["/usr/bin/nmcli", "connection", "delete", "id", "My:Home"] for c in calls)


def test_desktop_mock_wifi_state_transitions() -> None:
    from vitalsense5.adapters.system_control import DesktopMockSystemControl

    sc = DesktopMockSystemControl()
    st0 = sc.get_wifi_status()
    assert st0.enabled is True and st0.connected is True and st0.ssid == "VitalSense-Lab"

    ok_s, nets, _ = sc.scan_wifi_networks()
    assert ok_s is True and len(nets) >= 3

    ok_c, _ = sc.connect_wifi("Phone-Hotspot", password="pw123")
    assert ok_c is True
    assert sc.get_wifi_status().ssid == "Phone-Hotspot"

    ok_d, _ = sc.disconnect_wifi()
    assert ok_d is True
    assert sc.get_wifi_status().connected is False

    ok_f, _ = sc.forget_wifi("Phone-Hotspot")
    assert ok_f is True

    ok_off, _ = sc.set_wifi_enabled(False)
    assert ok_off is True
    assert sc.get_wifi_status().enabled is False
    ok_scan_off, nets_off, _ = sc.scan_wifi_networks()
    assert ok_scan_off is False and nets_off == []


def test_settings_screen_network_wifi_manager_ui(qapp: QApplication, tmp_path: Path) -> None:
    import json
    import time
    from PyQt6.QtWidgets import QLabel, QPushButton
    from vitalsense5.adapters.settings_store import JsonSettingsStore
    from vitalsense5.adapters.system_control import DesktopMockSystemControl
    from vitalsense5.screens.settings_screen import SettingsScreen

    settings_path = tmp_path / "settings.json"
    store = JsonSettingsStore(path=settings_path)
    sc = DesktopMockSystemControl()
    screen = SettingsScreen(settings_store=store, system_control=sc)
    try:
        screen.select_category("user.cloud")
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            QApplication.processEvents()
            if screen.findChild(QPushButton, "wifi_net_Phone_Hotspot") is not None:
                break
            time.sleep(0.02)

        btn_net = screen.findChild(QPushButton, "wifi_net_Phone_Hotspot")
        assert btn_net is not None
        assert screen.findChild(QPushButton, "wifi_btn_scan") is not None
        assert screen.findChild(QPushButton, "wifi_btn_manual") is not None

        # Cloud settings remain present below the Wi-Fi card
        assert "cloud_server_url" in dict(screen.get_value_line_edits())

        # Tapping a network opens the inline connect panel and registers inputs for virtual keyboard
        btn_net.click()
        QApplication.processEvents()
        edits = dict(screen.get_value_line_edits())
        assert "wifi.ssid" in edits and "wifi.password" in edits
        edits["wifi.password"].setText("SuperSecretWifiPass!")

        btn_connect = screen.findChild(QPushButton, "wifi_btn_connect")
        assert btn_connect is not None
        btn_connect.click()

        deadline = time.monotonic() + 2.0
        while sc.get_wifi_status().ssid != "Phone-Hotspot" and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.02)
        QApplication.processEvents()
        assert sc.get_wifi_status().ssid == "Phone-Hotspot"

        lbl_status = screen.findChild(QLabel, "lbl_wifi_status")
        assert lbl_status is not None and "Phone-Hotspot" in lbl_status.text()

        # Verify Wi-Fi password is never persisted in settings.json
        if settings_path.is_file():
            raw = settings_path.read_text(encoding="utf-8")
            assert "SuperSecretWifiPass!" not in raw
            data = json.loads(raw)
            assert "wifi.password" not in data.get("values", data)
    finally:
        screen.close()
