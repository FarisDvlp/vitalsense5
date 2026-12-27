"""Top-level 1280x720 / Kiosk MainWindow shell, navigation, polling, and overlays."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
import logging
import math
from pathlib import Path
import subprocess
import sys
import time
from typing import Any, Literal

from PyQt6 import sip
from PyQt6.QtCore import QEvent, QObject, QTimer, Qt
from PyQt6.QtGui import QCloseEvent, QKeyEvent, QMouseEvent, QResizeEvent
from PyQt6.QtWidgets import (
    QApplication,
    QFrame,
    QLabel,
    QLineEdit,
    QMainWindow,
    QPushButton,
    QStackedWidget,
    QWidget,
)

from vitalsense5.backend.endurance_logger import (
    EnduranceSessionLogger,
    format_summary_brief,
    load_latest_endurance_summary,
)
from vitalsense5.contracts.models import verify_pin

from vitalsense5.contracts import (
    AlarmAudioPort,
    AlarmLevel,
    AuthPort,
    AuthSession,
    CloudState,
    DeviceStatus,
    DiagnosticsPort,
    DiagnosticsSnapshot,
    HardwareCommandPort,
    PatientRecord,
    PatientStorePort,
    SessionCommandPort,
    SettingsPort,
    SimulationControlPort,
    SystemControlPort,
    UserRecord,
    VitalDataPort,
    VitalSnapshot,
)
from vitalsense5.theme import (
    COLORS,
    FONT_FAMILY,
    LAYOUT,
    jetbrains_mono_font,
    modal_scrim_qss,
)
from vitalsense5.widgets import KeyboardMode, VirtualKeyboardOverlay

from .login_screen import LoginScreen
from .main_screen import MainScreen
from .new_patient_dialog import NewPatientDialog
from .patient_screen import ConfirmDeleteDialog, PatientScreen
from .save_measurement_dialog import SaveMeasurementDialog
from .settings_screen import (
    AddUserDialog,
    ConfirmActionDialog,
    DeveloperPinDialog,
    SettingsCoordinator,
    SettingsScreen,
)

logger = logging.getLogger(__name__)


def check_system_clock_integrity(*, now: datetime | None = None) -> tuple[bool, str]:
    """Check whether the host RTC / NTP clock appears valid (year >= 2025)."""
    dt = now if now is not None else datetime.now()
    if dt.year < 2025:
        return False, f"System clock unsynced ({dt:%Y-%m-%d}) — verify RTC/NTP time"
    if now is None and sys.platform.startswith("linux"):
        try:
            proc = subprocess.run(
                ["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                capture_output=True,
                text=True,
                timeout=1.5,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip().lower() == "no":
                return False, "System clock not NTP-synced — verify RTC time"
        except Exception:
            pass
    return True, "Clock OK"


class MainWindow(QMainWindow):
    """Root application window hosting screens, non-blocking modals, keyboard, and polling."""

    def __init__(
        self,
        *,
        vital_port: VitalDataPort,
        patient_store: PatientStorePort,
        settings_store: SettingsPort,
        command_handler: SessionCommandPort,
        system_control: SystemControlPort | None = None,
        alarm_audio: AlarmAudioPort | None = None,
        adapter_factory: Callable[..., VitalDataPort] | None = None,
        auth_store: AuthPort | None = None,
        dev_mode: bool = False,
        kiosk: bool = False,
        tick_ms: int = 16,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("main_window")
        self.setWindowTitle("VitalSense5")

        self._vital_port = vital_port
        self._patient_store = patient_store
        self._settings_store = settings_store
        self._command_handler = command_handler
        self._system_control = system_control
        self._alarm_audio = alarm_audio
        self._auth_store = auth_store
        self._current_auth_session: AuthSession | None = None
        self._cloud_sync_worker: Any = None
        self._cloud_sync_enabled: bool = False
        self._cloud_stream_worker: Any = None
        self._cloud_stream_enabled: bool = False
        self._kiosk = False
        self._tick_ms = max(10, int(tick_ms))

        self._latest_vitals = VitalSnapshot()
        self._last_status = DeviceStatus()
        self._recording_active = False
        self._recording_started_at: float | None = None
        self._recording_frozen_elapsed_ms: int | None = None
        self._recording_waveform_tail: deque[float] = deque(maxlen=2000)
        self._active_modal: QWidget | None = None
        self._keyboard_target_meta: dict[QLineEdit, tuple[KeyboardMode, bool, bool]] = {}
        self._last_poll_ts: float | None = None
        self._last_clock_refresh_ts: float = 0.0
        self._ui_fps: float = 0.0
        self._dimmer_percent: int = 100
        self._cursor_hidden: bool = False

        # Critical low-battery auto-shutdown state (configurable SoC% sustained 30s + 15s countdown; hard floor 6.2V)
        self._low_batt_warn_pct: float = 20.0
        self._critical_batt_pct: float = 10.0
        self._critical_batt_sustain_s: float = 30.0
        self._critical_batt_sustain_since: float | None = None
        self._low_batt_warn_last_ts: float = 0.0
        self._critical_batt_deadline: float | None = None
        self._critical_batt_countdown_s: float = 15.0
        self._critical_batt_last_announced_s: int | None = None
        self._critical_batt_shutdown_triggered: bool = False
        self._critical_batt_trigger_reason: str = "safety_shutdown_10pct"

        # Overnight idle endurance & integrity logger state
        self._endurance_logger: EnduranceSessionLogger | None = None
        self._endurance_base_dir: Path | None = None
        self._last_endurance_summary_text: str = format_summary_brief(
            load_latest_endurance_summary()
        )

        # Central host + 1280x720 stage
        self._central_host = QWidget(self)
        self._central_host.setObjectName("central_host")
        self._central_host.setStyleSheet(
            f"#central_host {{ background-color: {COLORS.SCREEN_BG}; border: none; }}"
        )
        self.setCentralWidget(self._central_host)

        self._root_stage = QWidget(self._central_host)
        self._root_stage.setObjectName("root_stage")
        self._root_stage.setFixedSize(LAYOUT.WINDOW_WIDTH, LAYOUT.WINDOW_HEIGHT)
        self._root_stage.setStyleSheet(
            f"#root_stage {{ background-color: {COLORS.SCREEN_BG}; border: none; }}"
        )

        # Screen stack (LoginScreen + MainScreen + PatientScreen + SettingsScreen)
        self.screen_stack = QStackedWidget(self._root_stage)
        self.screen_stack.setObjectName("screen_stack")
        self.screen_stack.setGeometry(0, 0, LAYOUT.WINDOW_WIDTH, LAYOUT.WINDOW_HEIGHT)
        self.screen_stack.setStyleSheet(
            "#screen_stack { background-color: transparent; border: none; }"
        )

        self.login_screen = LoginScreen(self.screen_stack)
        self.main_screen = MainScreen(self.screen_stack)
        self.patient_screen = PatientScreen(self.screen_stack)
        self.settings_screen = SettingsScreen(
            settings_store=self._settings_store,
            system_control=self._system_control,
            parent=self.screen_stack,
        )
        self.screen_stack.addWidget(self.login_screen)
        self.screen_stack.addWidget(self.main_screen)
        self.screen_stack.addWidget(self.patient_screen)
        self.screen_stack.addWidget(self.settings_screen)
        self.screen_stack.setCurrentWidget(self.main_screen)

        # Pilot local-first mode: display neutral "LOCAL" badge on hardware/serial adapters
        # while preserving "Cloud: Offline" for mock simulator fault-injection profiles
        self._sync_local_only_mode()

        # Non-blocking modal scrim covering host (blocks underlying clicks)
        self.modal_scrim = QFrame(self._central_host)
        self.modal_scrim.setObjectName("modal_scrim")
        self.modal_scrim.setStyleSheet(modal_scrim_qss(selector="#modal_scrim"))
        self.modal_scrim.installEventFilter(self)
        self.modal_scrim.hide()

        # Non-blocking modal cards inside modal_scrim
        self.new_patient_dialog = NewPatientDialog(
            patient_store=self._patient_store,
            parent=self.modal_scrim,
        )
        self.new_patient_dialog.hide()

        self.confirm_delete_dialog = ConfirmDeleteDialog(parent=self.modal_scrim)
        self.confirm_delete_dialog.hide()

        self.confirm_action_dialog = ConfirmActionDialog(parent=self.modal_scrim)
        self.confirm_action_dialog.hide()

        self.developer_pin_dialog = DeveloperPinDialog(parent=self.modal_scrim)
        self.developer_pin_dialog.hide()

        self.save_measurement_dialog = SaveMeasurementDialog(parent=self.modal_scrim)
        self.save_measurement_dialog.hide()

        self.add_user_dialog = AddUserDialog(parent=self.modal_scrim)
        self.add_user_dialog.hide()

        # Non-blocking toast banner
        self.toast_banner = QLabel("", self._central_host)
        self.toast_banner.setObjectName("toast_banner")
        self.toast_banner.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.toast_banner.setGeometry(515, 630, 254, 46)
        self.toast_banner.setWordWrap(True)
        self.toast_banner.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.toast_banner.setFont(jetbrains_mono_font(size_px=13, weight=500))
        self.toast_banner.hide()

        # On-screen virtual keyboard overlay docked at bottom of stage above scrim
        self.virtual_keyboard = VirtualKeyboardOverlay(self._central_host)
        self.virtual_keyboard.setGeometry(0, LAYOUT.WINDOW_HEIGHT - 280, LAYOUT.WINDOW_WIDTH, 280)
        self.virtual_keyboard.hide()

        # Non-interactive software brightness dimmer overlay (covers entire host)
        self.brightness_overlay = QWidget(self._central_host)
        self.brightness_overlay.setObjectName("brightness_dimmer_overlay")
        self.brightness_overlay.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.brightness_overlay.setStyleSheet(
            "#brightness_dimmer_overlay { background-color: rgba(0, 0, 0, 0); border: none; }"
        )
        self.brightness_overlay.hide()

        # Settings coordinator
        self.settings_coordinator = SettingsCoordinator(
            window=self,
            settings_store=self._settings_store,
            system_control=self._system_control,
            alarm_audio=self._alarm_audio,
            adapter_factory=adapter_factory,
            parent=self,
        )

        # Timers
        self._toast_timer = QTimer(self)
        self._toast_timer.setSingleShot(True)
        self._toast_timer.timeout.connect(self.toast_banner.hide)

        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(self._tick_ms)
        self._poll_timer.timeout.connect(self._on_poll_tick)

        self._diag_timer = QTimer(self)
        self._diag_timer.setInterval(1000)
        self._diag_timer.timeout.connect(self.refresh_diagnostics_now)

        # Wire signals
        self._wire_signals()
        self._register_keyboard_targets()
        self._central_host.installEventFilter(self)

        # Sync initial settings, adapter mode, kiosk toggle, and Developer Mode
        self._sync_launch_settings(kiosk=kiosk)
        self.settings_coordinator.apply_all_initial()
        if dev_mode:
            self.settings_screen.set_developer_unlocked(True)

        # Initial data sync & authentication gate
        self._refresh_patient_bindings()
        self._init_auth_state()
        try:
            self._vital_port.start()
        except Exception as exc:
            logger.error("Failed to start VitalDataPort: %s", exc, exc_info=True)
            self._show_toast(f"Sensor adapter start error: {exc}", level="error", duration_ms=4000)
        self._on_poll_tick()
        self._poll_timer.start()
        self._diag_timer.start()

        self.set_kiosk_mode(kiosk, show_if_windowed=False)
        self._layout_stage_and_overlays()
        self._check_clock_on_startup()

    @property
    def vital_port(self) -> VitalDataPort:
        return self._vital_port

    @property
    def patient_store(self) -> PatientStorePort:
        return self._patient_store

    def _sync_local_only_mode(self) -> None:
        local_only = (
            (not self._cloud_sync_enabled)
            and (not self._cloud_stream_enabled)
            and (not isinstance(self._vital_port, SimulationControlPort))
        )
        self.main_screen.header_bar.set_local_only_mode(local_only)
        self.patient_screen.header_bar.set_local_only_mode(local_only)
        self.settings_screen.header_bar.set_local_only_mode(local_only)

    def set_cloud_sync_worker(self, worker: Any) -> None:
        self._cloud_sync_worker = worker
        self.reconfigure_cloud_sync(
            enabled=bool(self._settings_store.get_value("cloud_sync_enabled"))
            if self._has_setting("cloud_sync_enabled")
            else False,
            server_url=str(self._settings_store.get_value("cloud_server_url"))
            if self._has_setting("cloud_server_url")
            else "http://127.0.0.1:8000",
            device_id=str(self._settings_store.get_value("device_id"))
            if self._has_setting("device_id")
            else "rpi5-main",
            api_key=str(self._settings_store.get_value("cloud_device_api_key"))
            if self._has_setting("cloud_device_api_key")
            else "",
        )

    def set_cloud_stream_worker(self, worker: Any) -> None:
        self._cloud_stream_worker = worker
        self.reconfigure_cloud_stream(
            enabled=bool(self._settings_store.get_value("cloud_live_stream_enabled"))
            if self._has_setting("cloud_live_stream_enabled")
            else False,
            server_url=str(self._settings_store.get_value("cloud_server_url"))
            if self._has_setting("cloud_server_url")
            else "http://127.0.0.1:8000",
            device_id=str(self._settings_store.get_value("device_id"))
            if self._has_setting("device_id")
            else "rpi5-main",
            api_key=str(self._settings_store.get_value("cloud_device_api_key"))
            if self._has_setting("cloud_device_api_key")
            else "",
        )

    def _has_setting(self, key: str) -> bool:
        try:
            self._settings_store.get_value(key)
            return True
        except Exception:
            return False

    def reconfigure_cloud_sync(
        self,
        *,
        enabled: bool | None = None,
        server_url: str | None = None,
        device_id: str | None = None,
        api_key: str | None = None,
    ) -> None:
        if enabled is not None:
            self._cloud_sync_enabled = bool(enabled)
        if self._cloud_sync_worker is not None and hasattr(self._cloud_sync_worker, "configure"):
            self._cloud_sync_worker.configure(
                enabled=enabled,
                server_url=server_url,
                device_id=device_id,
                api_key=api_key,
            )
        self._sync_local_only_mode()

    def reconfigure_cloud_stream(
        self,
        *,
        enabled: bool | None = None,
        server_url: str | None = None,
        device_id: str | None = None,
        api_key: str | None = None,
    ) -> None:
        if enabled is not None:
            self._cloud_stream_enabled = bool(enabled)
        if self._cloud_stream_worker is not None and hasattr(self._cloud_stream_worker, "configure"):
            self._cloud_stream_worker.configure(
                enabled=enabled,
                server_url=server_url,
                device_id=device_id,
                api_key=api_key,
            )
        self._sync_local_only_mode()

    def _sync_launch_settings(self, *, kiosk: bool) -> None:
        """Align runtime-only launch state (kiosk & active adapter type) in SettingsPort."""
        try:
            self._settings_store.update_setting("dev.kiosk_mode", bool(kiosk))
        except Exception:
            pass
        try:
            mode_label = (
                "Mock Simulator"
                if isinstance(self._vital_port, SimulationControlPort)
                else "Serial (ESP32)"
            )
            cur = self._settings_store.get_value("source.adapter_mode")
            if cur != mode_label:
                self._settings_store.update_setting("source.adapter_mode", mode_label)
        except Exception:
            pass

    def _wire_signals(self) -> None:
        self.screen_stack.currentChanged.connect(lambda _idx: self._layout_toast_banner())
        self.login_screen.login_submitted.connect(self._on_login_submitted)

        self.main_screen.patient_requested.connect(self._show_patient_screen)
        self.main_screen.settings_requested.connect(self.open_settings_screen)
        self.main_screen.record_requested.connect(self._on_record_clicked)
        self.main_screen.cancel_recording_requested.connect(self._on_cancel_recording_clicked)

        self.patient_screen.back_requested.connect(self._show_main_screen)
        self.patient_screen.patient_selected.connect(self._on_patient_selected)
        self.patient_screen.delete_patient_requested.connect(self.open_delete_patient_dialog)
        self.patient_screen.new_patient_requested.connect(self.open_new_patient_dialog)
        self.patient_screen.edit_patient_requested.connect(self.open_edit_patient_dialog)

        self.settings_screen.back_requested.connect(self._show_main_screen)
        self.settings_screen.setting_changed.connect(
            self.settings_coordinator.handle_setting_changed
        )
        self.settings_screen.action_requested.connect(self._on_settings_action_requested)
        self.settings_screen.dev_unlock_requested.connect(self._on_dev_unlock_requested)
        self.settings_screen.locked_setting_tapped.connect(self._on_locked_setting_tapped)
        self.settings_screen.inputs_rebuilt.connect(self._register_settings_keyboard_targets)
        self.settings_screen.wifi_message.connect(
            lambda msg, lvl: self._show_toast(msg, level=lvl)
        )
        self.settings_screen.category_changed.connect(self._on_settings_category_changed)
        self.settings_screen.logout_requested.connect(self._on_logout_requested)
        self.settings_screen.add_user_requested.connect(self.open_add_user_dialog)
        self.settings_screen.toggle_user_active_requested.connect(
            self._on_toggle_user_active_requested
        )

        self.new_patient_dialog.cancelled.connect(self.close_active_modal)
        self.new_patient_dialog.saved.connect(self._on_patient_saved)

        self.confirm_delete_dialog.cancelled.connect(self.close_active_modal)
        self.confirm_delete_dialog.confirmed.connect(self._on_delete_patient_confirmed)

        self.confirm_action_dialog.cancelled.connect(self.close_active_modal)
        self.confirm_action_dialog.confirmed.connect(self._on_confirm_action_confirmed)

        self.developer_pin_dialog.cancelled.connect(self.close_active_modal)
        self.developer_pin_dialog.pin_submitted.connect(self._on_dev_pin_submitted)

        self.save_measurement_dialog.discarded.connect(self._on_measurement_discarded)
        self.save_measurement_dialog.saved.connect(self._on_measurement_saved)

        self.add_user_dialog.cancelled.connect(self.close_active_modal)
        self.add_user_dialog.submitted.connect(self._on_add_user_submitted)

        self.virtual_keyboard.keyboard_shown.connect(self._on_keyboard_shown)
        self.virtual_keyboard.keyboard_hidden.connect(self._on_keyboard_hidden)
        self.virtual_keyboard.done_clicked.connect(self._on_keyboard_hidden)

    def _register_keyboard_targets(self) -> None:
        self._register_line_edit(
            self.new_patient_dialog.input_patient_name,
            mode="qwerty",
            allow_decimal=True,
            allow_mode_switch=True,
        )
        self._register_line_edit(
            self.new_patient_dialog.input_patient_age,
            mode="numpad",
            allow_decimal=False,
            allow_mode_switch=False,
        )
        self._register_line_edit(
            self.new_patient_dialog.input_patient_height,
            mode="numpad",
            allow_decimal=False,
            allow_mode_switch=False,
        )
        self._register_line_edit(
            self.new_patient_dialog.input_patient_weight,
            mode="numpad",
            allow_decimal=False,
            allow_mode_switch=False,
        )
        self._register_line_edit(
            self.developer_pin_dialog.input_pin,
            mode="numpad",
            allow_decimal=False,
            allow_mode_switch=False,
        )
        for field in self.login_screen.input_fields():
            self._register_line_edit(
                field,
                mode="qwerty",
                allow_decimal=True,
                allow_mode_switch=True,
            )
        for field in self.save_measurement_dialog.input_fields():
            self._register_line_edit(
                field,
                mode="qwerty",
                allow_decimal=True,
                allow_mode_switch=True,
            )
        for field in self.add_user_dialog.input_fields():
            self._register_line_edit(
                field,
                mode="qwerty",
                allow_decimal=True,
                allow_mode_switch=True,
            )
        self._register_settings_keyboard_targets()

    def _prune_deleted_keyboard_targets(self) -> None:
        self._keyboard_target_meta = {
            k: v
            for k, v in self._keyboard_target_meta.items()
            if not sip.isdeleted(k)
        }

    def _on_keyboard_target_destroyed(self, _obj: object = None) -> None:
        self._prune_deleted_keyboard_targets()

    def _register_settings_keyboard_targets(self) -> None:
        static_edits = (
            set(self.new_patient_dialog.input_fields())
            | set(self.login_screen.input_fields())
            | set(self.save_measurement_dialog.input_fields())
            | set(self.add_user_dialog.input_fields())
            | {self.developer_pin_dialog.input_pin}
        )
        self._keyboard_target_meta = {
            k: v
            for k, v in self._keyboard_target_meta.items()
            if not sip.isdeleted(k) and k in static_edits
        }
        for key, edit in self.settings_screen.get_value_line_edits():
            if key == "dev.pin_code":
                self._register_line_edit(
                    edit,
                    mode="numpad",
                    allow_decimal=False,
                    allow_mode_switch=False,
                )
            else:
                self._register_line_edit(
                    edit,
                    mode="qwerty",
                    allow_decimal=True,
                    allow_mode_switch=True,
                )
        self.settings_screen.detail_scroll.refresh_touch_targets()

    def _register_line_edit(
        self,
        edit: QLineEdit,
        *,
        mode: KeyboardMode,
        allow_decimal: bool,
        allow_mode_switch: bool,
    ) -> None:
        self._keyboard_target_meta[edit] = (mode, allow_decimal, allow_mode_switch)
        edit.removeEventFilter(self)
        edit.installEventFilter(self)
        try:
            edit.destroyed.disconnect(self._on_keyboard_target_destroyed)
        except (TypeError, RuntimeError):
            pass
        edit.destroyed.connect(self._on_keyboard_target_destroyed)

    @staticmethod
    def _move_cursor_to_end(edit: QLineEdit) -> None:
        if not sip.isdeleted(edit):
            edit.deselect()
            edit.setCursorPosition(len(edit.text()))

    def _reset_keyboard_shift(self) -> None:
        if self.virtual_keyboard.is_shifted():
            for btn in self.virtual_keyboard.findChildren(QPushButton):
                if btn.text() == "SHIFT":
                    btn.click()
                    break

    def _hide_keyboard(self) -> None:
        self._reset_keyboard_shift()
        self.virtual_keyboard.hide_keyboard()
        self.settings_screen.set_keyboard_avoidance(False)
        self.login_screen.set_keyboard_avoidance(False)

    def _open_keyboard_for(self, edit: QLineEdit) -> None:
        meta = self._keyboard_target_meta.get(edit)
        if meta is None:
            return
        mode, allow_decimal, allow_mode_switch = meta
        self.virtual_keyboard.attach_target(
            edit,
            mode=mode,
            allow_decimal=allow_decimal,
            allow_mode_switch=allow_mode_switch,
        )
        self.virtual_keyboard.raise_()
        if self.brightness_overlay.isVisible():
            self.brightness_overlay.raise_()
        if any(e is edit for _, e in self.settings_screen.get_value_line_edits()):
            self.settings_screen.set_keyboard_avoidance(True, self.virtual_keyboard.height())
            self.settings_screen.ensure_edit_visible(edit)
            QTimer.singleShot(0, lambda e=edit: self.settings_screen.ensure_edit_visible(e))
        elif edit in self.login_screen.input_fields():
            self.login_screen.set_keyboard_avoidance(True, self.virtual_keyboard.height())
        self._move_cursor_to_end(edit)
        QTimer.singleShot(0, lambda e=edit: self._move_cursor_to_end(e))
        self._layout_overlays()

    def _on_keyboard_shown(self, _height: int = 0) -> None:
        self.virtual_keyboard.raise_()
        if self.brightness_overlay.isVisible():
            self.brightness_overlay.raise_()
        self._layout_overlays()

    def _on_keyboard_hidden(self) -> None:
        self._reset_keyboard_shift()
        self.settings_screen.set_keyboard_avoidance(False)
        self.login_screen.set_keyboard_avoidance(False)
        if self.screen_stack.currentWidget() is self.settings_screen:
            self.settings_screen.commit_or_revert_all_values()
        self._layout_overlays()

    # ------------------------------------------------------------------
    # Kiosk Mode, Dimmer Overlay & Layout
    # ------------------------------------------------------------------

    def _check_clock_on_startup(self, *, now: datetime | None = None) -> bool:
        """Warn operator with a non-blocking banner if system clock is stale/unsynced."""
        ok, msg = check_system_clock_integrity(now=now)
        if not ok:
            logger.warning("RTC/NTP clock check failed: %s", msg)
            self._show_toast(msg, level="warning", duration_ms=6000)
        return ok

    def set_kiosk_mode(self, kiosk: bool, *, show_if_windowed: bool = True) -> None:
        self._kiosk = bool(kiosk)
        try:
            if self._settings_store.get_value("dev.kiosk_mode") != self._kiosk:
                self._settings_store.update_setting("dev.kiosk_mode", self._kiosk)
        except Exception:
            pass
        if self._kiosk:
            self.setMinimumSize(0, 0)
            self.setMaximumSize(16777215, 16777215)
            self.setWindowFlag(Qt.WindowType.FramelessWindowHint, True)
            self.showFullScreen()
            if not self._cursor_hidden and QApplication.instance() is not None:
                QApplication.setOverrideCursor(Qt.CursorShape.BlankCursor)
                self._cursor_hidden = True
        else:
            if self._cursor_hidden and QApplication.instance() is not None:
                QApplication.restoreOverrideCursor()
                self._cursor_hidden = False
            if self.windowFlags() & Qt.WindowType.FramelessWindowHint:
                self.setWindowFlag(Qt.WindowType.FramelessWindowHint, False)
            if show_if_windowed or self.isFullScreen() or self.isVisible():
                self.showNormal()
            self.setFixedSize(LAYOUT.WINDOW_WIDTH, LAYOUT.WINDOW_HEIGHT)
        self._layout_stage_and_overlays()

    def set_software_dimmer_percent(self, brightness_pct: int) -> None:
        pct = max(20, min(100, int(brightness_pct)))
        self._dimmer_percent = pct
        if pct >= 100:
            self.brightness_overlay.hide()
            return
        # Map 20%..100% brightness -> alpha 180..0
        alpha = int(round((100 - pct) * 2.25))
        self.brightness_overlay.setStyleSheet(
            f"#brightness_dimmer_overlay {{ background-color: rgba(0, 0, 0, {alpha}); border: none; }}"
        )
        self.brightness_overlay.show()
        self.brightness_overlay.raise_()

    def _layout_stage_and_overlays(self) -> None:
        if not hasattr(self, "virtual_keyboard"):
            return
        if self._central_host.isVisible() and self._central_host.width() == self.width():
            host_w = self._central_host.width() or self.width() or LAYOUT.WINDOW_WIDTH
            host_h = self._central_host.height() or self.height() or LAYOUT.WINDOW_HEIGHT
        else:
            host_w = self.width() or LAYOUT.WINDOW_WIDTH
            host_h = self.height() or LAYOUT.WINDOW_HEIGHT

        stage_x = max(0, (host_w - LAYOUT.WINDOW_WIDTH) // 2) if host_w >= LAYOUT.WINDOW_WIDTH else 0
        stage_y = max(0, (host_h - LAYOUT.WINDOW_HEIGHT) // 2) if host_h >= LAYOUT.WINDOW_HEIGHT else 0
        self._root_stage.setGeometry(
            stage_x,
            stage_y,
            LAYOUT.WINDOW_WIDTH,
            LAYOUT.WINDOW_HEIGHT,
        )
        self.modal_scrim.setGeometry(0, 0, host_w, host_h)
        self._layout_toast_banner()
        kb_h = self.virtual_keyboard.height()
        self.virtual_keyboard.setGeometry(
            0,
            max(0, host_h - kb_h),
            host_w,
            kb_h,
        )
        self.brightness_overlay.setGeometry(0, 0, host_w, host_h)
        if self.brightness_overlay.isVisible():
            self.brightness_overlay.raise_()
        self._layout_overlays()

    def _toast_stage_rect(self) -> tuple[int, int, int, int]:
        if hasattr(self, "screen_stack"):
            cur = self.screen_stack.currentWidget()
            if cur is self.patient_screen:
                return (296, 630, 254, 46)
            if cur is self.settings_screen:
                return (296, 630, 696, 46)
        return (515, 630, 254, 46)

    def _layout_toast_banner(self) -> None:
        if not hasattr(self, "toast_banner"):
            return
        if self._central_host.isVisible() and self._central_host.width() == self.width():
            host_w = self._central_host.width() or self.width() or LAYOUT.WINDOW_WIDTH
            host_h = self._central_host.height() or self.height() or LAYOUT.WINDOW_HEIGHT
        else:
            host_w = self.width() or LAYOUT.WINDOW_WIDTH
            host_h = self.height() or LAYOUT.WINDOW_HEIGHT
        stage_x = self._root_stage.x()
        stage_y = self._root_stage.y()
        rel_x, rel_y, toast_w, toast_h = self._toast_stage_rect()
        toast_x = min(stage_x + rel_x, max(8, host_w - toast_w - 8))
        toast_y = min(stage_y + rel_y, max(8, host_h - toast_h - 8))
        self.toast_banner.setGeometry(toast_x, toast_y, toast_w, toast_h)

    def _layout_overlays(self) -> None:
        scrim_w = self.modal_scrim.width() or self.width() or LAYOUT.WINDOW_WIDTH
        scrim_h = self.modal_scrim.height() or self.height() or LAYOUT.WINDOW_HEIGHT
        kb_visible = self.virtual_keyboard.isVisible()
        kb_top_in_scrim = max(0, scrim_h - self.virtual_keyboard.height())

        if self.new_patient_dialog.isVisible():
            if scrim_w < LAYOUT.NEW_PATIENT_MODAL_WIDTH:
                self.new_patient_dialog.fit_to_width(max(540, scrim_w - 24))
            else:
                self.new_patient_dialog.fit_to_width(LAYOUT.NEW_PATIENT_MODAL_WIDTH)
            w = self.new_patient_dialog.width()
            h = self.new_patient_dialog.height()
            x = max(0, (scrim_w - w) // 2)
            centered_y = max(0, (scrim_h - h) // 2)
            y = max(0, min(centered_y, kb_top_in_scrim - h - 2)) if kb_visible else centered_y
            self.new_patient_dialog.move(x, y)

        if self.confirm_delete_dialog.isVisible():
            w = self.confirm_delete_dialog.width()
            h = self.confirm_delete_dialog.height()
            self.confirm_delete_dialog.move(max(0, (scrim_w - w) // 2), max(0, (scrim_h - h) // 2))

        if self.confirm_action_dialog.isVisible():
            w = self.confirm_action_dialog.width()
            h = self.confirm_action_dialog.height()
            self.confirm_action_dialog.move(max(0, (scrim_w - w) // 2), max(0, (scrim_h - h) // 2))

        if self.developer_pin_dialog.isVisible():
            w = self.developer_pin_dialog.width()
            h = self.developer_pin_dialog.height()
            x = max(0, (scrim_w - w) // 2)
            centered_y = max(0, (scrim_h - h) // 2)
            y = max(0, min(centered_y, kb_top_in_scrim - h - 6)) if kb_visible else centered_y
            self.developer_pin_dialog.move(x, y)

        if self.save_measurement_dialog.isVisible():
            w = self.save_measurement_dialog.width()
            h = self.save_measurement_dialog.height()
            x = max(0, (scrim_w - w) // 2)
            centered_y = max(0, (scrim_h - h) // 2)
            y = max(0, min(centered_y, kb_top_in_scrim - h - 6)) if kb_visible else centered_y
            self.save_measurement_dialog.move(x, y)

        if self.add_user_dialog.isVisible():
            w = self.add_user_dialog.width()
            h = self.add_user_dialog.height()
            x = max(0, (scrim_w - w) // 2)
            centered_y = max(0, (scrim_h - h) // 2)
            y = max(0, min(centered_y, kb_top_in_scrim - h - 6)) if kb_visible else centered_y
            self.add_user_dialog.move(x, y)

    # ------------------------------------------------------------------
    # Authentication & Account Management
    # ------------------------------------------------------------------

    def _init_auth_state(self) -> None:
        if self._auth_store is None:
            self._sync_settings_auth_context()
            self.screen_stack.setCurrentWidget(self.main_screen)
            return
        restored = self._auth_store.restore_session()
        if restored is not None:
            self._current_auth_session = restored
            self._sync_settings_auth_context()
            self.screen_stack.setCurrentWidget(self.main_screen)
        else:
            self._current_auth_session = None
            self._sync_settings_auth_context()
            self.login_screen.reset()
            self.screen_stack.setCurrentWidget(self.login_screen)

    def _sync_settings_auth_context(self) -> None:
        users: list[UserRecord] = []
        if (
            self._auth_store is not None
            and self._current_auth_session is not None
            and self._current_auth_session.role == "admin"
        ):
            try:
                users = self._auth_store.list_users()
            except Exception:
                users = []
        self.settings_screen.set_auth_context(self._current_auth_session, users)

    def _on_login_submitted(self, username: str, password: str, remember: bool) -> None:
        if self._auth_store is None:
            self._show_main_screen()
            return
        session = self._auth_store.login(username, password, remember=remember)
        if session is None:
            self.login_screen.show_error("Invalid username or password, or account inactive")
            return
        self._current_auth_session = session
        self._sync_settings_auth_context()
        self.login_screen.reset()
        self._show_main_screen()
        self._show_toast(f"Signed in as {session.full_name}", level="success")

    def _on_logout_requested(self) -> None:
        if self._recording_active:
            self._show_toast("Stop recording before logging out", level="warning")
            return
        if self._auth_store is not None:
            self._auth_store.logout()
        self._current_auth_session = None
        self._sync_settings_auth_context()
        self._hide_keyboard()
        self.close_active_modal()
        self.login_screen.reset()
        self.screen_stack.setCurrentWidget(self.login_screen)
        self._layout_toast_banner()
        self._show_toast("Logged out", level="info")

    def open_add_user_dialog(self) -> None:
        if (
            self._auth_store is None
            or self._current_auth_session is None
            or self._current_auth_session.role != "admin"
        ):
            self._show_toast("Admin privileges required", level="error")
            return
        self._hide_keyboard()
        self._hide_all_modal_cards()
        self.add_user_dialog.open_create()
        self._active_modal = self.add_user_dialog
        self.modal_scrim.show()
        self.modal_scrim.raise_()
        self.add_user_dialog.show()
        self.add_user_dialog.raise_()
        self.virtual_keyboard.raise_()
        self._layout_stage_and_overlays()

    def _on_add_user_submitted(
        self,
        username: str,
        full_name: str,
        password: str,
        role: str,
    ) -> None:
        if self._auth_store is None or self._current_auth_session is None:
            self.close_active_modal()
            return
        try:
            created = self._auth_store.create_user(
                self._current_auth_session.user_id,
                username,
                password,
                full_name,
                role=role,
            )
        except Exception as exc:
            self.add_user_dialog.show_error(str(exc))
            return
        self.close_active_modal()
        self._sync_settings_auth_context()
        self._show_toast(f"User @{created.username} created", level="success")

    def _on_toggle_user_active_requested(self, target_user_id: str, target_active: bool) -> None:
        if self._auth_store is None or self._current_auth_session is None:
            return
        try:
            updated = self._auth_store.set_user_active(
                self._current_auth_session.user_id,
                target_user_id,
                target_active,
            )
        except Exception as exc:
            self._show_toast(str(exc), level="error")
            return
        self._sync_settings_auth_context()
        state_txt = "activated" if updated.is_active else "deactivated"
        self._show_toast(f"User @{updated.username} {state_txt}", level="info")

    # ------------------------------------------------------------------
    # Screen Navigation & Modals
    # ------------------------------------------------------------------

    def open_settings_screen(self) -> None:
        self.close_active_modal()
        self.settings_screen.set_recording_locked(self._recording_active)
        self.settings_screen.reload_current_category()
        self.settings_screen.refresh_clock()
        self.settings_screen.update_device_status(self._last_status)
        self.screen_stack.setCurrentWidget(self.settings_screen)
        self._layout_toast_banner()
        self.refresh_diagnostics_now()

    def _on_settings_category_changed(self, category_id: str) -> None:
        if category_id == "dev.diagnostics":
            self.refresh_diagnostics_now()
        elif category_id == "dev.source":
            self.settings_coordinator.refresh_serial_port_options()

    def unlock_developer_mode(self) -> None:
        self.settings_screen.set_developer_unlocked(True)
        self._show_toast("Developer Mode unlocked", level="success")

    def lock_developer_mode(self) -> None:
        self.settings_screen.set_developer_unlocked(False)
        self._show_toast("Developer Mode locked", level="info")

    def _on_dev_unlock_requested(self) -> None:
        if self.settings_screen.developer_unlocked:
            self._show_toast("Developer Mode active", level="info")
            return
        try:
            pin_enabled = bool(self._settings_store.get_value("dev.pin_enabled"))
        except Exception:
            pin_enabled = False
        if not pin_enabled:
            self.unlock_developer_mode()
            return
        self.open_developer_pin_dialog()

    def open_developer_pin_dialog(self) -> None:
        self._hide_keyboard()
        self._hide_all_modal_cards()
        self.developer_pin_dialog.reset()
        self._active_modal = self.developer_pin_dialog
        self.modal_scrim.show()
        self.modal_scrim.raise_()
        self.developer_pin_dialog.show()
        self.developer_pin_dialog.raise_()
        self.virtual_keyboard.raise_()
        self._layout_stage_and_overlays()
        self.developer_pin_dialog.input_pin.setFocus()
        self._open_keyboard_for(self.developer_pin_dialog.input_pin)

    def _on_dev_pin_submitted(self, entered_pin: str) -> None:
        if hasattr(self._settings_store, "verify_developer_pin"):
            matched = bool(self._settings_store.verify_developer_pin(entered_pin))  # type: ignore[attr-defined]
        else:
            try:
                expected_pin = str(self._settings_store.get_value("dev.pin_code"))
            except Exception:
                expected_pin = "5555"
            matched = verify_pin(entered_pin, expected_pin)
        if matched:
            self.close_active_modal()
            self.unlock_developer_mode()
        else:
            self.developer_pin_dialog.show_error("Incorrect PIN")

    def _on_settings_action_requested(self, action_key: str) -> None:
        defs = {d.key: d for d in self._settings_store.list_settings()}
        defn = defs.get(action_key)
        if defn is None:
            return
        if self._recording_active and defn.lock_while_recording:
            self._on_locked_setting_tapped(action_key)
            return
        if defn.requires_confirmation:
            self.open_confirm_action_dialog(
                action_key=defn.key,
                title=defn.label,
                message=defn.confirm_message or f"Proceed with {defn.label}?",
                danger=defn.danger,
            )
            return
        self.settings_coordinator.execute_action(action_key)

    def _on_locked_setting_tapped(self, _key: str = "") -> None:
        self._show_toast(
            "Stop recording before changing hardware settings",
            level="warning",
        )

    def open_confirm_action_dialog(
        self,
        *,
        action_key: str,
        title: str,
        message: str,
        confirm_label: str = "CONFIRM",
        danger: bool = True,
    ) -> None:
        self._hide_keyboard()
        self._hide_all_modal_cards()
        self.confirm_action_dialog.open_for_action(
            action_key,
            title,
            message,
            confirm_label=confirm_label,
            danger=danger,
        )
        self._active_modal = self.confirm_action_dialog
        self.modal_scrim.show()
        self.modal_scrim.raise_()
        self.confirm_action_dialog.show()
        self.confirm_action_dialog.raise_()
        self._layout_stage_and_overlays()

    def _on_confirm_action_confirmed(self, action_key: str) -> None:
        self.close_active_modal()
        self.settings_coordinator.execute_action(action_key)

    def open_new_patient_dialog(self) -> None:
        if self._recording_active:
            self._show_toast("Cannot add patient while recording", level="warning")
            return
        self._hide_keyboard()
        self._hide_all_modal_cards()
        self.new_patient_dialog.open_create()
        self._active_modal = self.new_patient_dialog
        self.modal_scrim.show()
        self.modal_scrim.raise_()
        self.new_patient_dialog.show()
        self.new_patient_dialog.raise_()
        self.virtual_keyboard.raise_()
        self._layout_stage_and_overlays()

    def open_edit_patient_dialog(self) -> None:
        active = self._safe_get_active_patient()
        if active is None:
            self._show_toast("No active patient selected", level="warning")
            return
        self._hide_keyboard()
        self._hide_all_modal_cards()
        self.new_patient_dialog.open_edit(active)
        self._active_modal = self.new_patient_dialog
        self.modal_scrim.show()
        self.modal_scrim.raise_()
        self.new_patient_dialog.show()
        self.new_patient_dialog.raise_()
        self.virtual_keyboard.raise_()
        self._layout_stage_and_overlays()

    def open_delete_patient_dialog(self) -> None:
        if self._recording_active:
            self._show_toast("Cannot delete patient while recording", level="warning")
            return
        active = self._safe_get_active_patient()
        if active is None:
            self._show_toast("No active patient selected", level="warning")
            return
        self._hide_keyboard()
        self._hide_all_modal_cards()
        self.confirm_delete_dialog.open_for_patient(active)
        self._active_modal = self.confirm_delete_dialog
        self.modal_scrim.show()
        self.modal_scrim.raise_()
        self.confirm_delete_dialog.show()
        self.confirm_delete_dialog.raise_()
        self._layout_stage_and_overlays()

    def _hide_all_modal_cards(self) -> None:
        self.new_patient_dialog.hide()
        self.confirm_delete_dialog.hide()
        self.confirm_action_dialog.hide()
        self.developer_pin_dialog.hide()
        self.save_measurement_dialog.hide()
        self.add_user_dialog.hide()

    def close_active_modal(self) -> None:
        self._hide_keyboard()
        self._hide_all_modal_cards()
        self.modal_scrim.hide()
        self._active_modal = None

    def _show_main_screen(self) -> None:
        self._hide_keyboard()
        self._refresh_patient_bindings()
        self.main_screen.refresh_clock()
        self.main_screen.update_device_status(self._last_status)
        self.screen_stack.setCurrentWidget(self.main_screen)
        self._layout_toast_banner()

    def _show_patient_screen(self) -> None:
        self._hide_keyboard()
        self._refresh_patient_bindings()
        self.patient_screen.refresh_clock()
        self.patient_screen.update_device_status(self._last_status)
        self.screen_stack.setCurrentWidget(self.patient_screen)
        self._layout_toast_banner()

    # ------------------------------------------------------------------
    # Live VitalDataPort Hot-Swap & Diagnostics
    # ------------------------------------------------------------------

    def replace_vital_port(self, new_port: VitalDataPort) -> None:
        """Stop the current VitalDataPort and bind a replacement adapter cleanly."""
        old_port = self._vital_port
        try:
            old_port.stop()
        except Exception as exc:
            logger.warning("Error stopping previous VitalDataPort: %s", exc)
        self._vital_port = new_port
        self._sync_local_only_mode()
        self.main_screen.ppg_canvas.clear_waveform()
        try:
            self._vital_port.start()
        except Exception as exc:
            logger.error("Failed to start replacement VitalDataPort: %s", exc, exc_info=True)
            self._show_toast(f"Sensor adapter start error: {exc}", level="error", duration_ms=4000)
        self._on_poll_tick()
        self.refresh_diagnostics_now()

    def is_endurance_running(self) -> bool:
        return self._endurance_logger is not None and self._endurance_logger.is_active

    def set_battery_safety_thresholds(
        self,
        *,
        low_warn_pct: int | float | None = None,
        critical_shutdown_pct: int | float | None = None,
    ) -> None:
        if low_warn_pct is not None:
            self._low_batt_warn_pct = max(5.0, min(50.0, float(low_warn_pct)))
        if critical_shutdown_pct is not None:
            self._critical_batt_pct = max(1.0, min(50.0, float(critical_shutdown_pct)))

    def _collect_endurance_config_metadata(self) -> dict[str, Any]:
        meta: dict[str, Any] = {
            "kiosk": self._kiosk,
            "critical_shutdown_pct": int(round(self._critical_batt_pct)),
            "critical_sustain_s": self._critical_batt_sustain_s,
            "critical_countdown_s": self._critical_batt_countdown_s,
        }
        for key in (
            "device_id",
            "display.brightness_pct",
            "sensor.mode",
            "source.adapter_mode",
            "source.serial_port",
            "source.baudrate",
            "hw.led_red_pa",
            "hw.led_ir_pa",
            "pipeline.inference_interval_s",
            "pipeline.bp_algorithm",
        ):
            try:
                meta[key] = self._settings_store.get_value(key)
            except Exception:
                pass
        return meta

    def start_endurance_test(
        self,
        *,
        base_dir: Path | None = None,
        show_toast: bool = True,
    ) -> Path:
        if self._endurance_logger is not None and self._endurance_logger.is_active:
            assert self._endurance_logger.session_dir is not None
            return self._endurance_logger.session_dir
        target_base = base_dir if base_dir is not None else self._endurance_base_dir
        ping_fn = (
            self._vital_port.request_status
            if isinstance(self._vital_port, HardwareCommandPort)
            else None
        )
        endurance = EnduranceSessionLogger(
            base_dir=target_base,
            critical_shutdown_pct=int(round(self._critical_batt_pct)),
            config_metadata=self._collect_endurance_config_metadata(),
            ping_fn=ping_fn,
        )
        session_dir = endurance.start()
        self._endurance_logger = endurance
        if show_toast:
            self._show_toast(
                f"Endurance test armed ({session_dir.name})",
                level="success",
                duration_ms=3500,
            )
        self.refresh_diagnostics_now()
        return session_dir

    def stop_endurance_test(
        self,
        *,
        reason: str = "manual_stop",
        show_toast: bool = True,
    ) -> dict[str, Any] | None:
        endurance = self._endurance_logger
        if endurance is None:
            return None
        self._endurance_logger = None
        summary = endurance.finalize(reason=reason)
        if summary:
            self._last_endurance_summary_text = format_summary_brief(summary)
        if show_toast:
            verdict = summary.get("verdict", "--") if summary else "--"
            hrs = float(summary.get("power", {}).get("discharge_hours", 0.0) or 0.0) if summary else 0.0
            self._show_toast(
                f"Endurance stopped: {verdict} ({hrs:.2f}h) — report saved",
                level="info",
                duration_ms=4000,
            )
        self.refresh_diagnostics_now()
        return summary

    def toggle_endurance_test(self) -> None:
        if self.is_endurance_running():
            self.stop_endurance_test(reason="manual_stop", show_toast=True)
        else:
            self.start_endurance_test(show_toast=True)

    def refresh_diagnostics_now(self) -> None:
        on_diag_tab = (
            self.screen_stack.currentWidget() is self.settings_screen
            and self.settings_screen.selected_category == "dev.diagnostics"
        )
        hud_visible = self.main_screen.lbl_debug_hud.isVisible()
        endurance = self._endurance_logger
        endurance_active = endurance is not None and endurance.is_active
        if not on_diag_tab and not hud_visible and not endurance_active:
            return

        if isinstance(self._vital_port, DiagnosticsPort):
            try:
                snap = self._vital_port.diagnostics_snapshot()
            except Exception:
                snap = DiagnosticsSnapshot()
        else:
            snap = DiagnosticsSnapshot()

        if endurance_active and endurance is not None:
            interval_stats: dict[str, Any] | None = None
            if hasattr(self._vital_port, "pop_interval_metrics"):
                try:
                    interval_stats = self._vital_port.pop_interval_metrics()  # type: ignore[attr-defined]
                except Exception:
                    interval_stats = None
            try:
                endurance.record_tick(
                    self._last_status,
                    snap,
                    interval_stats=interval_stats,
                    ui_fps=self._ui_fps,
                )
            except Exception as exc:
                logger.warning("Endurance logger tick failed: %s", exc)

        if on_diag_tab:
            end_status = endurance.live_status_text() if (endurance_active and endurance is not None) else "Idle"
            formatted = SettingsCoordinator.format_diagnostics(
                snap,
                self._ui_fps,
                endurance_status=end_status,
                endurance_last_run=self._last_endurance_summary_text,
            )
            self.settings_screen.update_readonly_values(formatted)
        if hud_visible:
            hud_end_txt = endurance.live_hud_text() if (endurance_active and endurance is not None) else None
            self.main_screen.update_debug_hud(snap, endurance_text=hud_end_txt)

    # ------------------------------------------------------------------
    # Patient & Recording Handlers
    # ------------------------------------------------------------------

    def _safe_get_active_patient(self) -> PatientRecord | None:
        try:
            return self._patient_store.get_active_patient()
        except Exception:
            return None

    def _refresh_patient_bindings(self) -> None:
        try:
            patients = self._patient_store.list_patients()
        except Exception:
            patients = []
        active = self._safe_get_active_patient()
        active_id = active.patient_id if active is not None else None
        self.main_screen.set_active_patient(active)
        self.patient_screen.set_patients(patients, active_id)

    def _on_patient_selected(self, patient_id: str) -> None:
        if self._recording_active:
            active = self._safe_get_active_patient()
            if active is not None and active.patient_id == patient_id:
                return
            self._show_toast("Cannot change patient while recording", level="warning")
            self.patient_screen.set_selected_patient(
                active.patient_id if active is not None else None
            )
            return

        try:
            record = self._patient_store.set_active_patient(patient_id)
        except Exception as exc:
            self._show_toast(str(exc) or "Failed to select patient", level="error")
            return

        self.main_screen.set_active_patient(record)
        self.patient_screen.set_selected_patient(record.patient_id)

    def _on_delete_patient_confirmed(self, patient_id: str) -> None:
        if self._recording_active:
            self.close_active_modal()
            self._show_toast("Cannot delete patient while recording", level="warning")
            return
        try:
            self._patient_store.delete_patient(patient_id)
        except Exception as exc:
            self.close_active_modal()
            self._show_toast(str(exc) or "Failed to delete patient", level="error")
            return
        self.close_active_modal()
        self._refresh_patient_bindings()
        self._show_toast("Patient deleted", level="info")

    def _on_patient_saved(self, record: PatientRecord) -> None:
        self.close_active_modal()
        self._refresh_patient_bindings()
        self._show_toast(f"Saved {record.name}", level="success")

    def open_save_measurement_dialog(self) -> None:
        active = self._safe_get_active_patient()
        patient_name = active.name if active is not None else "Active Patient"
        frozen_ms = (
            max(0, int((time.monotonic() - self._recording_started_at) * 1000))
            if self._recording_started_at is not None
            else 0
        )
        self._recording_frozen_elapsed_ms = frozen_ms
        self.main_screen.set_recording_active(True, elapsed_ms=frozen_ms)
        self._hide_keyboard()
        self._hide_all_modal_cards()
        self.save_measurement_dialog.open_for_recording(patient_name, frozen_ms // 1000)
        self._active_modal = self.save_measurement_dialog
        self.modal_scrim.show()
        self.modal_scrim.raise_()
        self.save_measurement_dialog.show()
        self.save_measurement_dialog.raise_()
        self.virtual_keyboard.raise_()
        self._layout_stage_and_overlays()

    def _finish_recording_ui_state(self) -> None:
        self._recording_active = False
        self._recording_started_at = None
        self._recording_frozen_elapsed_ms = None
        self._recording_waveform_tail.clear()
        if hasattr(self._vital_port, "set_recording_state"):
            try:
                self._vital_port.set_recording_state(False)
            except Exception:
                pass
        self.main_screen.set_recording_active(False, 0)
        self.settings_screen.set_recording_locked(False)

    def _cancel_active_command_session(self, active: PatientRecord | None) -> tuple[bool, str]:
        if hasattr(self._command_handler, "cancel_session") and (
            not hasattr(self._command_handler, "get_active_session")
            or self._command_handler.get_active_session() is not None
        ):
            return self._command_handler.cancel_session()
        return self._command_handler.toggle_recording(False, active)

    def _on_record_clicked(self) -> None:
        if self._recording_active:
            self.open_save_measurement_dialog()
            return

        active = self._safe_get_active_patient()
        if active is None:
            self._show_toast("No active patient selected", level="warning")
            return

        try:
            ok, msg = self._command_handler.toggle_recording(True, active)
        except Exception as exc:
            self._show_toast(f"Record error: {exc}", level="error")
            return

        if ok:
            self._recording_active = True
            self._recording_started_at = time.monotonic()
            self._recording_frozen_elapsed_ms = None
            self._recording_waveform_tail.clear()
            if hasattr(self._vital_port, "set_recording_state"):
                try:
                    self._vital_port.set_recording_state(True)
                except Exception:
                    pass
            self.main_screen.set_recording_active(True, 0)
            self.settings_screen.set_recording_locked(True)

        self._show_toast(
            msg or "Recording started",
            level="info" if ok else "error",
        )

    def _on_cancel_recording_clicked(self) -> None:
        if not self._recording_active:
            return
        active = self._safe_get_active_patient()
        try:
            self._cancel_active_command_session(active)
        except Exception as exc:
            self._show_toast(f"Cancel error: {exc}", level="error")
            return
        self._finish_recording_ui_state()
        self._show_toast("Recording cancelled", level="info")

    def _on_measurement_discarded(self) -> None:
        self.close_active_modal()
        active = self._safe_get_active_patient()
        try:
            self._cancel_active_command_session(active)
        except Exception as exc:
            self._show_toast(f"Discard error: {exc}", level="error")
            return
        self._finish_recording_ui_state()
        self._show_toast("Recording discarded", level="info")

    def _on_measurement_saved(self, notes: str) -> None:
        self.close_active_modal()
        active = self._safe_get_active_patient()
        waveform_copy = list(self._recording_waveform_tail)
        try:
            if hasattr(self._command_handler, "finish_session"):
                ok_save, msg_save = self._command_handler.save_snapshot(
                    self._latest_vitals,
                    waveform_samples=waveform_copy if waveform_copy else None,
                    notes=notes,
                )
                if not ok_save:
                    self._show_toast(msg_save or "Failed to save snapshot", level="error")
                    return
                ok_fin, msg_fin = self._command_handler.finish_session(notes=notes)
                if not ok_fin:
                    self._show_toast(msg_fin or "Failed to finish session", level="error")
                    return
            else:
                self._command_handler.save_snapshot(active, self._latest_vitals)
                self._command_handler.toggle_recording(False, active)
        except Exception as exc:
            self._show_toast(f"Save error: {exc}", level="error")
            return

        self._finish_recording_ui_state()
        self._show_toast("Measurement saved", level="success")

    def _show_toast(
        self,
        message: str,
        *,
        level: Literal["info", "success", "warning", "error"] = "info",
        duration_ms: int = 2400,
    ) -> None:
        if level == "success":
            bg = COLORS.BTN_SUCCESS_BG
            border = COLORS.BATTERY_BORDER
        elif level == "warning":
            bg = COLORS.ALARM_WARNING
            border = COLORS.TEXT_PRIMARY
        elif level == "error":
            bg = COLORS.BTN_DANGER_BG
            border = COLORS.BTN_DANGER_PRESSED_BG
        else:
            bg = COLORS.SURFACE_CARD
            border = COLORS.BRAND_BLUE

        self.toast_banner.setStyleSheet(
            f"#toast_banner {{"
            f" background-color: {bg};"
            f" color: {COLORS.TEXT_PRIMARY};"
            f" border: 2px solid {border};"
            f" border-radius: 10px;"
            f" font-family: '{FONT_FAMILY}';"
            f" padding: 2px 8px;"
            f"}}"
        )
        self._layout_toast_banner()
        self.toast_banner.setText(message)
        self.toast_banner.show()
        self.toast_banner.raise_()
        if self.brightness_overlay.isVisible():
            self.brightness_overlay.raise_()
        self._toast_timer.start(duration_ms)

    def _handle_battery_safety(self, status: DeviceStatus, now: float) -> None:
        """Monitor 2S2P pack telemetry for low-battery warning & sustained critical auto-shutdown."""
        if self._critical_batt_shutdown_triggered:
            return

        # Ignore uninitialized telemetry (0% / 0.0V before first INA219 packet)
        try:
            batt_v = float(status.battery_voltage)
            batt_pct = float(status.battery_percent)
        except (TypeError, ValueError):
            return
        if not (math.isfinite(batt_v) and math.isfinite(batt_pct)):
            return
        if batt_v <= 0.5 and batt_pct <= 0.0:
            return

        if status.is_charging:
            self._critical_batt_sustain_since = None
            if self._critical_batt_deadline is not None:
                self._critical_batt_deadline = None
                self._critical_batt_last_announced_s = None
                if self._endurance_logger is not None:
                    self._endurance_logger.log_event(
                        "shutdown_cancelled_charging",
                        {"battery_v": round(batt_v, 3), "soc_pct": int(round(batt_pct))},
                    )
                self._show_toast("Charger connected — shutdown cancelled", level="success")
            return

        hard_floor = 0.5 < batt_v <= 6.2
        soc_critical = batt_pct <= self._critical_batt_pct

        if hard_floor:
            # Hard Li-Ion voltage floor bypasses the 30s SoC sustain window
            self._critical_batt_sustain_since = None
            if self._critical_batt_deadline is None:
                self._critical_batt_trigger_reason = "voltage_floor_shutdown"
                self._critical_batt_deadline = now + self._critical_batt_countdown_s
                self._critical_batt_last_announced_s = None
                if self._endurance_logger is not None:
                    self._endurance_logger.log_event(
                        "critical_shutdown_triggered",
                        {
                            "reason": self._critical_batt_trigger_reason,
                            "battery_v": round(batt_v, 3),
                            "soc_pct": int(round(batt_pct)),
                        },
                    )
        elif soc_critical:
            if self._critical_batt_deadline is None:
                if self._critical_batt_sustain_since is None:
                    self._critical_batt_sustain_since = now
                    if self._endurance_logger is not None:
                        self._endurance_logger.log_event(
                            "low_battery_sustain_started",
                            {
                                "threshold_pct": self._critical_batt_pct,
                                "sustain_s": self._critical_batt_sustain_s,
                                "battery_v": round(batt_v, 3),
                                "soc_pct": int(round(batt_pct)),
                            },
                        )
                elif (now - self._critical_batt_sustain_since) >= self._critical_batt_sustain_s:
                    self._critical_batt_trigger_reason = (
                        f"safety_shutdown_{int(round(self._critical_batt_pct))}pct"
                    )
                    self._critical_batt_deadline = now + self._critical_batt_countdown_s
                    self._critical_batt_last_announced_s = None
                    if self._endurance_logger is not None:
                        self._endurance_logger.log_event(
                            "critical_shutdown_triggered",
                            {
                                "reason": self._critical_batt_trigger_reason,
                                "battery_v": round(batt_v, 3),
                                "soc_pct": int(round(batt_pct)),
                            },
                        )
        else:
            # Recovered above both critical thresholds
            self._critical_batt_sustain_since = None
            if self._critical_batt_deadline is not None:
                self._critical_batt_deadline = None
                self._critical_batt_last_announced_s = None

        if self._critical_batt_deadline is not None:
            remaining = max(0, int(math.ceil(self._critical_batt_deadline - now)))
            if remaining != self._critical_batt_last_announced_s:
                self._critical_batt_last_announced_s = remaining
                self._show_toast(
                    f"CRITICAL BATTERY ({int(round(batt_pct))}% / {batt_v:.2f}V) — Shutdown in {remaining}s",
                    level="error",
                    duration_ms=2500,
                )
            if now >= self._critical_batt_deadline:
                self._execute_critical_battery_shutdown()
            return

        if batt_pct <= self._low_batt_warn_pct and (now - self._low_batt_warn_last_ts) >= 30.0:
            self._low_batt_warn_last_ts = now
            if self._endurance_logger is not None:
                self._endurance_logger.log_event(
                    "low_battery_warning",
                    {"battery_v": round(batt_v, 3), "soc_pct": int(round(batt_pct))},
                )
            self._show_toast(
                f"Low Battery ({int(round(batt_pct))}%) — Connect charger soon",
                level="warning",
                duration_ms=4000,
            )

    def _execute_critical_battery_shutdown(self) -> None:
        self._critical_batt_shutdown_triggered = True
        logger.critical("Critical battery threshold reached; flushing recording/endurance log and powering off.")
        if self._recording_active:
            active = self._safe_get_active_patient()
            try:
                self._command_handler.toggle_recording(False, active)
            except Exception as exc:
                logger.error("Failed to flush recording on critical battery: %s", exc)
            self._recording_active = False
            self._recording_started_at = None
            self.main_screen.set_recording_active(False, 0)
            self.settings_screen.set_recording_locked(False)
        if self._endurance_logger is not None:
            try:
                self.stop_endurance_test(
                    reason=self._critical_batt_trigger_reason,
                    show_toast=False,
                )
            except Exception as exc:
                logger.error("Failed to finalize endurance log on critical battery: %s", exc)
        try:
            self._vital_port.stop()
        except Exception as exc:
            logger.warning("Error stopping VitalDataPort during critical battery shutdown: %s", exc)
        if self._system_control is not None:
            ok, msg = self._system_control.shutdown_device()
            self._show_toast(msg, level="error" if not ok else "warning", duration_ms=5000)

    def _on_poll_tick(self) -> None:
        now = time.monotonic()
        if self._last_poll_ts is not None:
            dt = now - self._last_poll_ts
            if dt > 1e-4:
                inst_fps = 1.0 / dt
                self._ui_fps = (
                    inst_fps if self._ui_fps <= 0.0 else (0.85 * self._ui_fps + 0.15 * inst_fps)
                )
        self._last_poll_ts = now

        cur_screen = self.screen_stack.currentWidget()

        # Throttle clock refresh to 1 Hz on the currently visible screen
        if (now - self._last_clock_refresh_ts) >= 1.0:
            self._last_clock_refresh_ts = now
            if hasattr(cur_screen, "refresh_clock"):
                cur_screen.refresh_clock()  # type: ignore[union-attr]

        try:
            status = self._vital_port.device_status()
            sync_on = self._cloud_sync_worker is not None and getattr(
                self._cloud_sync_worker, "enabled", False
            )
            stream_connected = (
                self._cloud_stream_worker is not None
                and self._cloud_stream_enabled
                and bool(getattr(self._cloud_stream_worker, "is_connected", False))
            )
            if sync_on:
                sync_state = self._cloud_sync_worker.cloud_state
                if sync_state == CloudState.OFFLINE and stream_connected:
                    status = replace(status, cloud_state=CloudState.ONLINE)
                else:
                    status = replace(status, cloud_state=sync_state)
            elif self._cloud_stream_worker is not None and self._cloud_stream_enabled:
                status = replace(
                    status,
                    cloud_state=CloudState.ONLINE if stream_connected else CloudState.OFFLINE,
                )
            self._last_status = status
            if hasattr(cur_screen, "update_device_status"):
                cur_screen.update_device_status(status)  # type: ignore[union-attr]
        except Exception:
            status = self._last_status

        self._handle_battery_safety(status, now)

        try:
            snapshot = self._vital_port.latest_vitals()
            self._latest_vitals = snapshot
            if cur_screen is self.main_screen:
                self.main_screen.update_vitals(snapshot, status)
            worst = AlarmLevel.NORMAL
            for lvl in snapshot.alarms.values():
                if lvl == AlarmLevel.CRITICAL:
                    worst = AlarmLevel.CRITICAL
                    break
                if lvl == AlarmLevel.WARNING:
                    worst = AlarmLevel.WARNING
            if self._alarm_audio is not None:
                self._alarm_audio.notify_alarm_level(worst)
        except Exception:
            pass

        try:
            batch = self._vital_port.pop_waveform_samples()
            if (
                self._recording_active
                and self._recording_frozen_elapsed_ms is None
                and batch.samples
            ):
                self._recording_waveform_tail.extend(batch.samples)
            if self._cloud_stream_worker is not None and self._cloud_stream_enabled:
                self._cloud_stream_worker.publish(batch.samples, self._latest_vitals, status)
            self.main_screen.append_waveform(batch)
        except Exception:
            pass

        if self._recording_active:
            if self._recording_frozen_elapsed_ms is not None:
                elapsed_ms = self._recording_frozen_elapsed_ms
            elif self._recording_started_at is not None:
                elapsed_ms = max(0, int((time.monotonic() - self._recording_started_at) * 1000))
            elif status.recording_active and status.recording_elapsed_s > 0:
                elapsed_ms = int(status.recording_elapsed_s) * 1000
            else:
                elapsed_ms = 0
            self.main_screen.set_recording_active(True, elapsed_ms=elapsed_ms)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        etype = event.type()
        if watched is self._central_host and etype == QEvent.Type.Resize:
            self._layout_stage_and_overlays()
            return False

        if isinstance(watched, QLineEdit) and watched in self._keyboard_target_meta:
            if watched.isVisible() and watched.isEnabled():
                if (
                    etype == QEvent.Type.FocusIn
                    or (
                        etype == QEvent.Type.MouseButtonPress
                        and isinstance(event, QMouseEvent)
                        and event.button() == Qt.MouseButton.LeftButton
                    )
                ):
                    self._open_keyboard_for(watched)
                    QTimer.singleShot(0, lambda e=watched: self._move_cursor_to_end(e))
                    return False
                if (
                    etype == QEvent.Type.MouseButtonRelease
                    and isinstance(event, QMouseEvent)
                    and event.button() == Qt.MouseButton.LeftButton
                ):
                    self._move_cursor_to_end(watched)
                    QTimer.singleShot(0, lambda e=watched: self._move_cursor_to_end(e))
                    return False

        if watched is self.modal_scrim and etype == QEvent.Type.MouseButtonPress:
            if isinstance(event, QMouseEvent) and event.button() == Qt.MouseButton.LeftButton:
                pos = event.position().toPoint()
                if self._active_modal is not None and self._active_modal.isVisible():
                    if not self._active_modal.geometry().contains(pos):
                        if self._active_modal in (
                            self.confirm_delete_dialog,
                            self.confirm_action_dialog,
                            self.developer_pin_dialog,
                        ):
                            self.close_active_modal()
                        elif self.virtual_keyboard.isVisible():
                            self._hide_keyboard()
                return True

        return super().eventFilter(watched, event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_F11:
            try:
                pin_enabled = bool(self._settings_store.get_value("dev.pin_enabled"))
            except Exception:
                pin_enabled = False
            if pin_enabled and not self.settings_screen.developer_unlocked:
                self._show_toast("Unlock Developer Mode to toggle kiosk", level="warning")
                event.accept()
                return
            self.set_kiosk_mode(not self._kiosk)
            event.accept()
            return
        if event.key() == Qt.Key.Key_Escape:
            if self.virtual_keyboard.isVisible():
                self._hide_keyboard()
                event.accept()
                return
            if self._active_modal in (
                self.confirm_delete_dialog,
                self.confirm_action_dialog,
                self.developer_pin_dialog,
            ) and self._active_modal.isVisible():
                self.close_active_modal()
                event.accept()
                return
            if self.screen_stack.currentWidget() is self.settings_screen:
                self._show_main_screen()
                event.accept()
                return
        super().keyPressEvent(event)

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._layout_stage_and_overlays()

    def closeEvent(self, event: QCloseEvent) -> None:
        self._poll_timer.stop()
        self._diag_timer.stop()
        self._toast_timer.stop()
        self._hide_keyboard()
        if self._endurance_logger is not None:
            try:
                self.stop_endurance_test(reason="app_exit", show_toast=False)
            except Exception as exc:
                logger.warning("Failed to finalize endurance log on close: %s", exc)
        if self._cursor_hidden and QApplication.instance() is not None:
            QApplication.restoreOverrideCursor()
            self._cursor_hidden = False
        try:
            self._vital_port.stop()
        except Exception:
            pass
        event.accept()


__all__ = ["MainWindow"]
