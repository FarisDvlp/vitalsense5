"""Full-screen 1280x720 User & Developer SettingsScreen, ConfirmActionDialog, and DeveloperPinDialog."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
import threading
import time
from typing import TYPE_CHECKING, Any

from PyQt6 import sip
from PyQt6.QtCore import QEvent, QObject, QPoint, QRectF, QSize, QTimer, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QIcon, QMouseEvent, QPainter, QPixmap
from PyQt6.QtSvg import QSvgRenderer
from PyQt6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from vitalsense5.contracts import (
    SETTINGS_CATEGORIES,
    AlarmAudioPort,
    AuthSession,
    DeviceStatus,
    DiagnosticsSnapshot,
    HardwareCommandPort,
    SettingControlType,
    SettingDefinition,
    SettingScope,
    SettingsPort,
    SimulationControlPort,
    SystemControlPort,
    UserRecord,
    VitalDataPort,
    WifiNetworkInfo,
    WifiStatus,
    thresholds_from_settings,
)

if TYPE_CHECKING:
    from .main_window import MainWindow
from vitalsense5.theme import (
    BORDERS,
    COLORS,
    FONT_FAMILY,
    LAYOUT,
    RADII,
    TYPOGRAPHY,
    apply_input_placeholder_palette,
    font_from_token,
    get_icon_path,
    input_pill_qss,
    jetbrains_mono_font,
    modal_card_qss,
    settings_pill_qss,
)
from vitalsense5.widgets import ActionButton, StatusHeaderBar, TouchScrollArea


def _safe_obj_key(key: str) -> str:
    return key.replace(".", "_").replace("-", "_")


def _escape_qt_mnemonic(text: str) -> str:
    """Escape '&' as '&&' so Qt QPushButton renders a literal ampersand instead of a mnemonic."""
    return text.replace("&", "&&")


_ACTION_BUTTON_LABELS: dict[str, str] = {
    "power.reboot": "Reboot",
    "power.shutdown": "Shutdown",
    "hw.reset_sensor": "Reset Sensor",
    "hw.get_status": "Poll Now",
    "dev.lock_now": "Lock Now",
    "dev.restart_app": "Restart App",
    "dev.exit_to_desktop": "Exit",
    "dev.factory_reset": "Factory Reset",
}


def _dropdown_arrow_icon() -> QIcon:
    renderer = QSvgRenderer(str(get_icon_path("dropdown_arrow.svg")))
    pm = QPixmap(12, 11)
    pm.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pm)
    renderer.render(painter, QRectF(0, 0, 12, 11))
    painter.end()
    return QIcon(pm)


def _format_stepper_display(defn: SettingDefinition, value: int | float | str | None) -> str:
    if value is None:
        return "--"
    if defn.key in ("hw.led_red_pa", "hw.led_ir_pa"):
        iv = int(round(float(value)))
        ma = iv * 0.2
        return f"{iv} (~{ma:.1f} mA)"
    if isinstance(defn.default, float):
        fv = float(value)
        num_txt = f"{fv:.1f}"
    else:
        num_txt = str(int(round(float(value))))
    return f"{num_txt} {defn.unit}".strip() if defn.unit else num_txt


class _SettingsToggleButton(QPushButton):
    """Touch-sized (>=44px) Figma ON/OFF toggle pill returning 'ON'/'OFF' via text()."""

    def __init__(self, key: str, checked: bool, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName(f"settings_toggle_{_safe_obj_key(key)}")
        self.setCheckable(True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setFixedSize(84, LAYOUT.TOUCH_MIN_TARGET)
        self._dimmed = False
        self.setChecked(bool(checked))
        self.setText("ON" if checked else "OFF")
        self.toggled.connect(self._sync_text)

    def set_dimmed(self, dimmed: bool) -> None:
        self._dimmed = bool(dimmed)
        self.update()

    def _sync_text(self, checked: bool) -> None:
        self.setText("ON" if checked else "OFF")
        self.update()

    def paintEvent(self, event: object) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        if self._dimmed or not self.isEnabled():
            painter.setOpacity(0.45)

        pill_w = float(LAYOUT.SETTINGS_TOGGLE_WIDTH)
        pill_h = float(LAYOUT.SETTINGS_PILL_HEIGHT)
        y_off = (float(self.height()) - pill_h) / 2.0
        radius = pill_h / 2.0

        checked = self.isChecked()
        track_color = QColor(COLORS.TOGGLE_ON if checked else COLORS.TOGGLE_OFF)

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(track_color)
        painter.drawRoundedRect(QRectF(0.0, y_off, pill_w, pill_h), radius, radius)

        knob_w = 46.0
        knob_x = pill_w - knob_w if checked else 0.0
        painter.setBrush(QColor(COLORS.TOGGLE_KNOB))
        painter.drawRoundedRect(QRectF(knob_x, y_off, knob_w, pill_h), radius, radius)

        painter.setPen(QColor(COLORS.TEXT_PRIMARY))
        painter.setFont(font_from_token(TYPOGRAPHY.SETTINGS_CONTROL))
        if checked:
            text_rect = QRectF(0.0, y_off, pill_w - knob_w, pill_h)
            painter.drawText(text_rect, Qt.AlignmentFlag.AlignCenter, "ON")
        else:
            text_rect = QRectF(knob_w, y_off, pill_w - knob_w, pill_h)
            painter.drawText(text_rect, Qt.AlignmentFlag.AlignCenter, "OFF")

        painter.end()


class _CategoryButton(QPushButton):
    """52px-tall category card button for the SettingsScreen left sidebar."""

    def __init__(self, category_id: str, label: str, parent: QWidget | None = None) -> None:
        super().__init__(_escape_qt_mnemonic(label), parent)
        self.category_id = category_id
        obj = f"settings_cat_{_safe_obj_key(category_id)}"
        self.setObjectName(obj)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setFixedHeight(52)
        self.setFont(jetbrains_mono_font(size_px=17, weight=400))
        self.set_selected(False)

    def set_selected(self, selected: bool) -> None:
        obj = self.objectName()
        border = (
            f"{BORDERS.PATIENT_SELECTED_WIDTH}px solid {COLORS.BRAND_BLUE}"
            if selected
            else "1px solid #C2C2C2"
        )
        bg = "#DCEAF6" if selected else COLORS.SURFACE_CARD
        weight = 600 if selected else 400
        self.setStyleSheet(
            f"#{obj} {{"
            f" background-color: {bg};"
            f" color: {COLORS.TEXT_PRIMARY};"
            f" border: {border};"
            f" border-radius: 12px;"
            f" font-family: '{FONT_FAMILY}';"
            f" font-size: 17px;"
            f" font-weight: {weight};"
            f" text-align: left;"
            f" padding: 0 14px;"
            f"}}"
            f"#{obj}:pressed {{"
            f" background-color: {COLORS.BTN_PRESSED_BG};"
            f" color: {COLORS.BTN_PRESSED_TEXT};"
            f"}}"
        )


class SettingsScreen(QWidget):
    """Full-screen 1280x720 User & Developer Settings screen inside MainWindow.screen_stack."""

    back_requested = pyqtSignal()
    setting_changed = pyqtSignal(str, object)
    action_requested = pyqtSignal(str)
    dev_unlock_requested = pyqtSignal()
    locked_setting_tapped = pyqtSignal(str)
    inputs_rebuilt = pyqtSignal()
    category_changed = pyqtSignal(str)
    logout_requested = pyqtSignal()
    add_user_requested = pyqtSignal()
    toggle_user_active_requested = pyqtSignal(str, bool)
    wifi_message = pyqtSignal(str, str)
    _wifi_task_finished = pyqtSignal(str, bool, object, str)

    _CUSTOM_SENTINEL = "Custom..."
    _DETAIL_X = 344
    _DETAIL_Y = 133
    _DETAIL_W = 874
    _DETAIL_H_FULL = 479
    _DETAIL_H_KB = 301

    def __init__(
        self,
        *,
        settings_store: SettingsPort,
        system_control: SystemControlPort | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("settings_screen")
        self.setFixedSize(LAYOUT.WINDOW_WIDTH, LAYOUT.WINDOW_HEIGHT)
        self.setStyleSheet(
            f"#settings_screen {{ background-color: {COLORS.SCREEN_BG}; border: none; }}"
        )

        self._settings_store = settings_store
        self._system_control: SystemControlPort | None = system_control
        self._developer_unlocked: bool = False
        self._recording_locked: bool = False
        self._selected_category: str = "user.sensor"
        self._tap_timestamps: list[float] = []
        self._keyboard_avoidance_active: bool = False
        self._dynamic_options: dict[str, tuple[str, ...]] = {}
        self._readonly_overrides: dict[str, str] = {}
        self._custom_value_mode_keys: set[str] = set()
        self._current_session: AuthSession | None = None
        self._users: list[UserRecord] = []

        # Active row control registries for current category
        self._row_widgets: list[QWidget] = []
        self._toggle_buttons: dict[str, _SettingsToggleButton] = {}
        self._dropdown_buttons: dict[str, QPushButton] = {}
        self._dropdown_defs: dict[str, SettingDefinition] = {}
        self._stepper_labels: dict[str, QLabel] = {}
        self._value_edits: dict[str, QLineEdit] = {}
        self._last_valid_values: dict[str, str] = {}
        self._unpersisted_value_keys: set[str] = set()
        self._readonly_labels: dict[str, QLabel] = {}
        self._active_dropdown_key: str | None = None

        # Wi-Fi Manager state (credentials are never persisted to settings.json)
        self._wifi_edits: dict[str, QLineEdit] = {}
        self._wifi_status: WifiStatus = WifiStatus(
            enabled=False, connected=False, message="Checking Wi-Fi..."
        )
        self._wifi_networks: list[WifiNetworkInfo] = []
        self._wifi_busy: bool = False
        self._wifi_selected_ssid: str = ""
        self._wifi_selected_saved: bool = False
        self._wifi_selected_security: str = ""
        self._wifi_manual_mode: bool = False
        self._wifi_connect_open: bool = False
        self._wifi_status_label: QLabel | None = None
        self._wifi_toggle_btn: _SettingsToggleButton | None = None
        self._wifi_btn_scan: QPushButton | None = None
        self._wifi_btn_disconnect: QPushButton | None = None
        self._wifi_btn_forget: QPushButton | None = None
        self._wifi_list_container: QWidget | None = None
        self._wifi_list_layout: QVBoxLayout | None = None
        self._wifi_connect_panel: QFrame | None = None
        self._wifi_task_finished.connect(self._on_wifi_task_finished)

        # 1. Header bar (0, 0, 1280, 124) with prefixed child objectNames
        self.header_bar = StatusHeaderBar(
            show_connection_status=False,
            show_settings_button=False,
            title="Settings",
            parent=self,
        )
        self.header_bar.setObjectName("settings_header_bar")
        self.header_bar.setStyleSheet(
            "#settings_header_bar { background-color: transparent; border: none; }"
        )
        self.header_bar.vs5_logo.setObjectName("ss_vs5_logo")
        self.header_bar.vs5_logo.setStyleSheet(
            "#ss_vs5_logo { background-color: transparent; border: none; }"
        )
        self.header_bar.lbl_active_patient.setObjectName("ss_lbl_active_patient")
        self.header_bar.lbl_screen_title.setObjectName("ss_lbl_screen_title")
        self.header_bar.lbl_datetime.setObjectName("ss_lbl_datetime")
        self.header_bar.cloud_icon.setObjectName("ss_cloud_icon")
        self.header_bar.cloud_icon.setStyleSheet(
            "#ss_cloud_icon { background-color: transparent; border: none; }"
        )
        self.header_bar.lbl_cloud_status.setObjectName("ss_lbl_cloud_status")
        self.header_bar.lbl_uart_status.setObjectName("ss_lbl_uart_status")
        self.header_bar.lbl_compact_conn_badge.setObjectName("ss_lbl_compact_conn_badge")
        self.header_bar.lbl_battery_pct.setObjectName("ss_lbl_battery_pct")
        self.header_bar.battery_icon.setObjectName("ss_battery_icon")
        self.header_bar.battery_icon.setStyleSheet(
            "#ss_battery_icon { background-color: transparent; border: none; }"
        )
        self.header_bar.lbl_screen_title.installEventFilter(self)
        self.header_bar.move(0, 0)

        # 2. Left Category Sidebar (62, 133, 264, 479)
        self.sidebar_scroll = TouchScrollArea(scrollbar_variant="settings", parent=self)
        self.sidebar_scroll.setObjectName("settings_sidebar_scroll")
        self.sidebar_scroll.setGeometry(62, 133, 264, 479)
        self.sidebar_scroll.setStyleSheet(
            "#settings_sidebar_scroll { background-color: transparent; border: none; }"
        )
        sb_vp = self.sidebar_scroll.viewport()
        sb_vp.setObjectName("settings_sidebar_viewport")
        sb_vp.setStyleSheet(
            "#settings_sidebar_viewport { background-color: transparent; border: none; }"
        )

        self._sidebar_content = QWidget()
        self._sidebar_content.setObjectName("settings_sidebar_content")
        self._sidebar_content.setStyleSheet(
            "#settings_sidebar_content { background-color: transparent; border: none; }"
        )
        self._sidebar_layout = QVBoxLayout(self._sidebar_content)
        self._sidebar_layout.setContentsMargins(0, 0, 12, 0)
        self._sidebar_layout.setSpacing(8)
        self.sidebar_scroll.setWidget(self._sidebar_content)

        self._category_buttons: dict[str, _CategoryButton] = {}
        self._dev_section_header: QLabel | None = None
        self._build_sidebar()

        # 3. Right Detail Panel (344, 133, 874, 479)
        self.detail_panel = QFrame(self)
        self.detail_panel.setObjectName("settings_detail_panel")
        self.detail_panel.setGeometry(
            self._DETAIL_X, self._DETAIL_Y, self._DETAIL_W, self._DETAIL_H_FULL
        )
        self.detail_panel.setStyleSheet(
            modal_card_qss(
                radius=RADII.PATIENT_CARD,
                background=COLORS.SURFACE_CARD,
                selector="#settings_detail_panel",
            )
        )

        self._detail_outer = QVBoxLayout(self.detail_panel)
        self._detail_outer.setContentsMargins(16, 12, 12, 12)
        self._detail_outer.setSpacing(8)

        # Recording-lock amber banner (hidden unless recording active)
        self.lbl_recording_banner = QLabel(
            "Recording active — hardware & data-source settings locked",
            self.detail_panel,
        )
        self.lbl_recording_banner.setObjectName("settings_recording_banner")
        self.lbl_recording_banner.setFixedHeight(36)
        self.lbl_recording_banner.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_recording_banner.setFont(jetbrains_mono_font(size_px=14, weight=600))
        self.lbl_recording_banner.setStyleSheet(
            f"#settings_recording_banner {{"
            f" background-color: {COLORS.ALARM_WARNING};"
            f" color: {COLORS.TEXT_PRIMARY};"
            f" border-radius: 8px;"
            f" padding: 0 12px;"
            f"}}"
        )
        self.lbl_recording_banner.hide()
        self._detail_outer.addWidget(self.lbl_recording_banner)

        # Category title inside Detail Panel
        self.lbl_category_heading = QLabel("Sensor", self.detail_panel)
        self.lbl_category_heading.setObjectName("settings_category_heading")
        self.lbl_category_heading.setFixedHeight(32)
        self.lbl_category_heading.setFont(jetbrains_mono_font(size_px=22, weight=600))
        self.lbl_category_heading.setStyleSheet(
            f"color: {COLORS.TEXT_PRIMARY}; background: transparent;"
        )
        self._detail_outer.addWidget(self.lbl_category_heading)

        # Scrollable rows container inside Detail Panel
        self.detail_scroll = TouchScrollArea(
            scrollbar_variant="settings",
            parent=self.detail_panel,
        )
        self.detail_scroll.setObjectName("settings_detail_scroll")
        self.detail_scroll.setStyleSheet(
            "#settings_detail_scroll { background-color: transparent; border: none; }"
        )
        dt_vp = self.detail_scroll.viewport()
        dt_vp.setObjectName("settings_detail_viewport")
        dt_vp.setStyleSheet(
            "#settings_detail_viewport { background-color: transparent; border: none; }"
        )
        self.detail_scroll.verticalScrollBar().valueChanged.connect(
            self.close_dropdown_popover
        )

        self._detail_content = QWidget()
        self._detail_content.setObjectName("settings_detail_content")
        self._detail_content.setStyleSheet(
            "#settings_detail_content { background-color: transparent; border: none; }"
        )
        self._detail_layout = QVBoxLayout(self._detail_content)
        self._detail_layout.setContentsMargins(0, 0, 10, 0)
        self._detail_layout.setSpacing(6)
        self.detail_scroll.setWidget(self._detail_content)
        self._detail_outer.addWidget(self.detail_scroll, 1)

        # 4. Bottom action bar (y=628, h=51)
        self.btn_back = ActionButton(
            "BACK",
            variant="default",
            object_name="btn_settings_back",
            parent=self,
        )
        self.btn_back.move(62, 628)
        self.btn_back.clicked.connect(self._on_back_clicked)

        self.lbl_dev_mode_badge = QLabel("DEV MODE", self)
        self.lbl_dev_mode_badge.setObjectName("lbl_dev_mode_badge")
        self.lbl_dev_mode_badge.setGeometry(1016, 634, 202, 38)
        self.lbl_dev_mode_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_dev_mode_badge.setFont(jetbrains_mono_font(size_px=15, weight=600))
        self.lbl_dev_mode_badge.setStyleSheet(
            f"#lbl_dev_mode_badge {{"
            f" background-color: #DCEAF6;"
            f" color: {COLORS.BRAND_BLUE};"
            f" border: 2px solid {COLORS.BRAND_BLUE};"
            f" border-radius: 10px;"
            f"}}"
        )
        self.lbl_dev_mode_badge.hide()

        # 5. In-window touch popover for DROPDOWN controls (parented to SettingsScreen)
        self._dropdown_popover = QFrame(self)
        self._dropdown_popover.setObjectName("settings_dropdown_popover")
        self._dropdown_popover.setStyleSheet(
            f"#settings_dropdown_popover {{"
            f" background-color: {COLORS.INPUT_BG};"
            f" border: 2px solid {COLORS.BRAND_BLUE};"
            f" border-radius: 10px;"
            f"}}"
        )
        pop_outer = QVBoxLayout(self._dropdown_popover)
        pop_outer.setContentsMargins(4, 4, 4, 4)
        pop_outer.setSpacing(0)

        self._popover_scroll = TouchScrollArea(
            scrollbar_variant="settings",
            parent=self._dropdown_popover,
        )
        self._popover_scroll.setObjectName("settings_dropdown_scroll")
        self._popover_scroll.setStyleSheet(
            "#settings_dropdown_scroll { background-color: transparent; border: none; }"
        )
        pop_vp = self._popover_scroll.viewport()
        pop_vp.setObjectName("settings_dropdown_viewport")
        pop_vp.setStyleSheet(
            "#settings_dropdown_viewport { background-color: transparent; border: none; }"
        )
        self._popover_content = QWidget()
        self._popover_content.setObjectName("settings_dropdown_content")
        self._popover_content.setStyleSheet(
            "#settings_dropdown_content { background-color: transparent; border: none; }"
        )
        self._popover_layout = QVBoxLayout(self._popover_content)
        self._popover_layout.setContentsMargins(0, 0, 0, 0)
        self._popover_layout.setSpacing(4)
        self._popover_scroll.setWidget(self._popover_content)
        pop_outer.addWidget(self._popover_scroll)
        self._dropdown_popover.hide()

        self.select_category("user.sensor")

    # ------------------------------------------------------------------
    # Sidebar Construction & Developer Scope Visibility
    # ------------------------------------------------------------------

    def _build_sidebar(self) -> None:
        user_hdr = QLabel("USER", self._sidebar_content)
        user_hdr.setObjectName("settings_section_user")
        user_hdr.setFixedHeight(24)
        user_hdr.setFont(jetbrains_mono_font(size_px=13, weight=700))
        user_hdr.setStyleSheet(f"color: {COLORS.TEXT_SECONDARY}; background: transparent; padding-left: 4px;")
        self._sidebar_layout.addWidget(user_hdr)

        for cat_id, label, scope in SETTINGS_CATEGORIES:
            if scope != SettingScope.USER:
                continue
            btn = _CategoryButton(cat_id, label, parent=self._sidebar_content)
            btn.clicked.connect(lambda _=False, cid=cat_id: self.select_category(cid))
            self._category_buttons[cat_id] = btn
            self._sidebar_layout.addWidget(btn)

        dev_hdr = QLabel("DEVELOPER", self._sidebar_content)
        dev_hdr.setObjectName("settings_section_developer")
        dev_hdr.setFixedHeight(28)
        dev_hdr.setFont(jetbrains_mono_font(size_px=13, weight=700))
        dev_hdr.setStyleSheet(
            f"color: {COLORS.BRAND_BLUE}; background: transparent; padding-left: 4px; padding-top: 6px;"
        )
        dev_hdr.hide()
        self._dev_section_header = dev_hdr
        self._sidebar_layout.addWidget(dev_hdr)

        for cat_id, label, scope in SETTINGS_CATEGORIES:
            if scope != SettingScope.DEVELOPER:
                continue
            btn = _CategoryButton(cat_id, label, parent=self._sidebar_content)
            btn.clicked.connect(lambda _=False, cid=cat_id: self.select_category(cid))
            btn.hide()
            self._category_buttons[cat_id] = btn
            self._sidebar_layout.addWidget(btn)

        self._sidebar_layout.addStretch(1)
        self.sidebar_scroll.refresh_touch_targets()

    @property
    def developer_unlocked(self) -> bool:
        return self._developer_unlocked

    @property
    def selected_category(self) -> str:
        return self._selected_category

    def set_developer_unlocked(self, unlocked: bool) -> None:
        flag = bool(unlocked)
        self._developer_unlocked = flag
        if self._dev_section_header is not None:
            self._dev_section_header.setVisible(flag)
        for cat_id, _label, scope in SETTINGS_CATEGORIES:
            if scope == SettingScope.DEVELOPER and cat_id in self._category_buttons:
                self._category_buttons[cat_id].setVisible(flag)
        self.lbl_dev_mode_badge.setVisible(flag)
        self.sidebar_scroll.refresh_touch_targets()
        if not flag and self._selected_category.startswith("dev."):
            self.select_category("user.sensor")

    def set_recording_locked(self, locked: bool) -> None:
        flag = bool(locked)
        if self._recording_locked == flag:
            return
        self._recording_locked = flag
        self.lbl_recording_banner.setVisible(flag)
        self.reload_current_category()

    def set_dynamic_options(self, key: str, options: list[str] | tuple[str, ...]) -> None:
        self._dynamic_options[key] = tuple(options)

    def set_auth_context(
        self,
        session: AuthSession | None,
        users: list[UserRecord] | None = None,
    ) -> None:
        """Update logged-in user session and user list for the Account / Admin tab."""
        self._current_session = session
        self._users = list(users) if users is not None else []
        if self._selected_category == "user.account":
            self.reload_current_category()

    def set_keyboard_avoidance(self, active: bool, keyboard_height: int = 280) -> None:
        self._keyboard_avoidance_active = bool(active)
        if active:
            target_h = max(220, LAYOUT.WINDOW_HEIGHT - keyboard_height - self._DETAIL_Y - 6)
            self.detail_panel.setGeometry(self._DETAIL_X, self._DETAIL_Y, self._DETAIL_W, target_h)
        else:
            self.detail_panel.setGeometry(
                self._DETAIL_X, self._DETAIL_Y, self._DETAIL_W, self._DETAIL_H_FULL
            )
        self._detail_outer.activate()

    def set_system_control(self, system_control: SystemControlPort | None) -> None:
        self._system_control = system_control

    def ensure_edit_visible(self, edit: QLineEdit) -> None:
        if not sip.isdeleted(edit) and (
            edit in self._value_edits.values() or edit in self._wifi_edits.values()
        ):
            self.close_dropdown_popover()
            self._detail_outer.activate()
            self.detail_scroll.ensureWidgetVisible(edit, 20, 20)

    def get_value_line_edits(self) -> list[tuple[str, QLineEdit]]:
        return [*self._value_edits.items(), *self._wifi_edits.items()]

    def select_category(self, category_id: str) -> None:
        self.commit_or_revert_all_values()
        self.close_dropdown_popover()
        self._custom_value_mode_keys.clear()
        if category_id.startswith("dev.") and not self._developer_unlocked:
            category_id = "user.sensor"
        self._selected_category = category_id
        for cid, btn in self._category_buttons.items():
            btn.set_selected(cid == category_id)
        cat_label = next(
            (lbl for cid, lbl, _ in SETTINGS_CATEGORIES if cid == category_id),
            "Settings",
        )
        self.lbl_category_heading.setText(cat_label)
        self.reload_current_category()
        self.category_changed.emit(category_id)

    def reload_current_category(self) -> None:
        self.close_dropdown_popover()
        for w in self._row_widgets:
            self._detail_layout.removeWidget(w)
            w.setParent(None)
            w.deleteLater()
        self._row_widgets.clear()
        self._toggle_buttons.clear()
        self._dropdown_buttons.clear()
        self._dropdown_defs.clear()
        self._stepper_labels.clear()
        self._value_edits.clear()
        self._last_valid_values.clear()
        self._unpersisted_value_keys.clear()
        self._readonly_labels.clear()
        self._wifi_edits.clear()
        self._wifi_status_label = None
        self._wifi_toggle_btn = None
        self._wifi_btn_scan = None
        self._wifi_btn_disconnect = None
        self._wifi_btn_forget = None
        self._wifi_list_container = None
        self._wifi_list_layout = None
        self._wifi_connect_panel = None

        # Remove trailing stretches before rebuilding
        while self._detail_layout.count():
            item = self._detail_layout.takeAt(0)
            if item is not None and item.widget() is not None:
                item.widget().setParent(None)
                item.widget().deleteLater()

        if self._selected_category == "user.account":
            self._build_account_category()
            self._detail_layout.addStretch(1)
            self.detail_scroll.verticalScrollBar().setValue(0)
            self.detail_scroll.refresh_touch_targets()
            self.inputs_rebuilt.emit()
            return

        all_defs = self._settings_store.list_settings()
        cat_defs = [d for d in all_defs if d.category == self._selected_category]

        if self._selected_category == "user.cloud":
            self._build_wifi_section()
            if cat_defs:
                wifi_div = QFrame(self._detail_content)
                wifi_div.setObjectName("settings_div_wifi_section")
                wifi_div.setFixedHeight(1)
                wifi_div.setStyleSheet("background-color: #B8B8B8; border: none;")
                self._detail_layout.addWidget(wifi_div)
                self._row_widgets.append(wifi_div)

        adapter_mode = ""
        try:
            adapter_mode = str(self._settings_store.get_value("source.adapter_mode"))
        except Exception:
            pass

        for idx, defn in enumerate(cat_defs):
            disabled_for_mode = (
                defn.key == "source.mock_profile" and adapter_mode != "Mock Simulator"
            )
            row = self._build_setting_row(defn, disabled_for_mode=disabled_for_mode)
            self._detail_layout.addWidget(row)
            self._row_widgets.append(row)

            if idx < len(cat_defs) - 1:
                div = QFrame(self._detail_content)
                div.setObjectName(f"settings_div_{_safe_obj_key(defn.key)}")
                div.setFixedHeight(1)
                div.setStyleSheet("background-color: #B8B8B8; border: none;")
                self._detail_layout.addWidget(div)
                self._row_widgets.append(div)

        self._detail_layout.addStretch(1)
        self.detail_scroll.verticalScrollBar().setValue(0)
        self.detail_scroll.refresh_touch_targets()
        self.inputs_rebuilt.emit()
        if self._selected_category == "user.cloud" and not self._wifi_busy:
            self.refresh_wifi(scan=True)

    def _build_setting_row(
        self,
        defn: SettingDefinition,
        *,
        disabled_for_mode: bool = False,
    ) -> QFrame:
        safe = _safe_obj_key(defn.key)
        locked = self._recording_locked and defn.lock_while_recording
        dimmed = locked or disabled_for_mode

        row = QFrame(self._detail_content)
        row.setObjectName(f"settings_row_{safe}")
        row.setStyleSheet(f"#settings_row_{safe} {{ background-color: transparent; border: none; }}")

        if defn.control_type == SettingControlType.READONLY:
            row.setMinimumHeight(62)
            card = QFrame(row)
            card.setObjectName(f"settings_ro_card_{safe}")
            card.setStyleSheet(
                f"#settings_ro_card_{safe} {{"
                f" background-color: {COLORS.SETTINGS_PILL_BG};"
                f" border-radius: 10px;"
                f" border: 1px solid #C8C8C8;"
                f"}}"
            )
            outer = QVBoxLayout(row)
            outer.setContentsMargins(0, 2, 0, 2)
            outer.addWidget(card)

            cl = QVBoxLayout(card)
            cl.setContentsMargins(14, 8, 14, 8)
            cl.setSpacing(2)

            lbl_title = QLabel(defn.label, card)
            lbl_title.setFont(jetbrains_mono_font(size_px=15, weight=600))
            lbl_title.setStyleSheet(f"color: {COLORS.TEXT_SECONDARY}; background: transparent;")
            cl.addWidget(lbl_title)

            val_text = self._readonly_overrides.get(defn.key, str(defn.value or "--"))
            lbl_val = QLabel(val_text, card)
            lbl_val.setObjectName(f"settings_readonly_{safe}")
            lbl_val.setWordWrap(True)
            lbl_val.setFont(jetbrains_mono_font(size_px=15, weight=400))
            lbl_val.setStyleSheet(f"color: {COLORS.TEXT_PRIMARY}; background: transparent;")
            cl.addWidget(lbl_val)
            self._readonly_labels[defn.key] = lbl_val
            return row

        row.setMinimumHeight(60)
        hl = QHBoxLayout(row)
        hl.setContentsMargins(4, 6, 4, 6)
        hl.setSpacing(12)

        # Left label + optional description
        text_box = QWidget(row)
        text_box.setStyleSheet("background: transparent; border: none;")
        tl = QVBoxLayout(text_box)
        tl.setContentsMargins(0, 0, 0, 0)
        tl.setSpacing(2)

        lbl_color = COLORS.TEXT_SECONDARY if dimmed else COLORS.TEXT_PRIMARY
        lbl = QLabel(defn.label, text_box)
        lbl.setObjectName(f"lbl_setting_{safe}")
        lbl.setFont(jetbrains_mono_font(size_px=18, weight=400))
        lbl.setStyleSheet(f"color: {lbl_color}; background: transparent;")
        tl.addWidget(lbl)

        if defn.description:
            desc = QLabel(defn.description, text_box)
            desc.setWordWrap(True)
            desc.setFont(jetbrains_mono_font(size_px=12, weight=300))
            desc.setStyleSheet(f"color: {COLORS.TEXT_SECONDARY}; background: transparent;")
            tl.addWidget(desc)

        hl.addWidget(text_box, 1)

        # Right interactive control (>=44px hitbox)
        if defn.control_type == SettingControlType.TOGGLE:
            toggle = _SettingsToggleButton(defn.key, bool(defn.value), parent=row)
            toggle.set_dimmed(dimmed)
            toggle.setEnabled(not disabled_for_mode)
            self._toggle_buttons[defn.key] = toggle
            toggle.clicked.connect(
                lambda checked, d=defn: self._on_toggle_clicked(d, checked)
            )
            hl.addWidget(toggle, 0, Qt.AlignmentFlag.AlignVCenter)

        elif (
            defn.control_type == SettingControlType.DROPDOWN
            and defn.key not in self._custom_value_mode_keys
        ):
            btn_name = f"settings_dropdown_{safe}"
            btn = QPushButton("", row)
            btn.setObjectName(btn_name)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn.setFixedSize(232, LAYOUT.TOUCH_MIN_TARGET)
            btn.setIcon(_dropdown_arrow_icon())
            btn.setIconSize(QSize(12, 11))
            btn.setFont(jetbrains_mono_font(size_px=15, weight=400))
            bg = "#E2E2E2" if dimmed else COLORS.SETTINGS_PILL_BG
            fg = COLORS.TEXT_SECONDARY if dimmed else COLORS.TEXT_PRIMARY
            btn.setStyleSheet(
                f"#{btn_name} {{"
                f" background-color: {bg};"
                f" color: {fg};"
                f" border: 1px solid #BDBDBD;"
                f" border-radius: 12px;"
                f" font-family: '{FONT_FAMILY}';"
                f" font-size: 15px;"
                f" font-weight: 400;"
                f" padding: 0 10px;"
                f"}}"
                f"#{btn_name}:pressed {{"
                f" background-color: {COLORS.BTN_PRESSED_BG};"
                f" color: {COLORS.BTN_PRESSED_TEXT};"
                f"}}"
            )
            btn.setEnabled(not disabled_for_mode)
            btn.setText(_escape_qt_mnemonic(self._elided_text(btn, str(defn.value or ""), reserved_px=34)))
            self._dropdown_buttons[defn.key] = btn
            self._dropdown_defs[defn.key] = defn
            btn.clicked.connect(
                lambda _=False, d=defn: self._on_dropdown_clicked(d)
            )
            hl.addWidget(btn, 0, Qt.AlignmentFlag.AlignVCenter)

        elif defn.control_type == SettingControlType.STEPPER:
            box = QWidget(row)
            box.setStyleSheet("background: transparent; border: none;")
            sl = QHBoxLayout(box)
            sl.setContentsMargins(0, 0, 0, 0)
            sl.setSpacing(6)

            btn_minus = QPushButton("-", box)
            btn_minus.setObjectName(f"settings_step_minus_{safe}")
            btn_minus.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn_minus.setFixedSize(LAYOUT.TOUCH_MIN_TARGET, LAYOUT.TOUCH_MIN_TARGET)
            self._style_stepper_btn(btn_minus, dimmed=dimmed)
            btn_minus.clicked.connect(lambda _=False, d=defn: self._on_stepper_delta(d, -1))

            val_lbl = QLabel(_format_stepper_display(defn, defn.value), box)
            val_lbl.setObjectName(f"settings_step_val_{safe}")
            val_lbl.setFixedSize(148, LAYOUT.TOUCH_MIN_TARGET)
            val_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            val_lbl.setFont(jetbrains_mono_font(size_px=15, weight=500))
            val_bg = "#E2E2E2" if dimmed else COLORS.SETTINGS_PILL_BG
            val_fg = COLORS.TEXT_SECONDARY if dimmed else COLORS.TEXT_PRIMARY
            val_lbl.setStyleSheet(
                f"background-color: {val_bg}; color: {val_fg};"
                f" border-radius: 10px; border: 1px solid #BDBDBD; padding: 0 6px;"
            )
            self._stepper_labels[defn.key] = val_lbl

            btn_plus = QPushButton("+", box)
            btn_plus.setObjectName(f"settings_step_plus_{safe}")
            btn_plus.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn_plus.setFixedSize(LAYOUT.TOUCH_MIN_TARGET, LAYOUT.TOUCH_MIN_TARGET)
            self._style_stepper_btn(btn_plus, dimmed=dimmed)
            btn_plus.clicked.connect(lambda _=False, d=defn: self._on_stepper_delta(d, +1))

            sl.addWidget(btn_minus)
            sl.addWidget(val_lbl)
            sl.addWidget(btn_plus)
            hl.addWidget(box, 0, Qt.AlignmentFlag.AlignVCenter)

        elif (
            defn.control_type == SettingControlType.VALUE
            or defn.key in self._custom_value_mode_keys
        ):
            edit_name = f"settings_value_{safe}"
            edit = QLineEdit(str(defn.value or ""), row)
            edit.setObjectName(edit_name)
            edit.setFixedSize(232 if defn.key in self._custom_value_mode_keys else 200, LAYOUT.TOUCH_MIN_TARGET)
            edit.setAlignment(Qt.AlignmentFlag.AlignCenter)
            if defn.key == "dev.pin_code":
                edit.setMaxLength(4)
                edit.setPlaceholderText("0000")
            elif defn.key == "source.serial_port":
                edit.setPlaceholderText("/dev/ttyAMA0")
            edit.setFont(jetbrains_mono_font(size_px=16, weight=400))
            edit.setStyleSheet(
                settings_pill_qss(height_px=LAYOUT.TOUCH_MIN_TARGET, selector=f"#{edit_name}")
                + f" #{edit_name} {{ text-decoration: underline; padding: 0 10px; border: 1px solid #BDBDBD; }}"
            )
            apply_input_placeholder_palette(edit)
            edit.setEnabled(not dimmed)
            edit.installEventFilter(self)
            self._value_edits[defn.key] = edit
            self._last_valid_values[defn.key] = str(defn.value or "")
            edit.textChanged.connect(
                lambda text, k=defn.key: self._on_value_text_changed(k, text)
            )
            edit.editingFinished.connect(
                lambda k=defn.key: self._commit_or_revert_value(k)
            )
            hl.addWidget(edit, 0, Qt.AlignmentFlag.AlignVCenter)

        elif defn.control_type == SettingControlType.ACTION:
            btn_name = f"settings_action_{safe}"
            raw_btn_label = _ACTION_BUTTON_LABELS.get(defn.key, defn.label)
            btn = QPushButton("", row)
            btn.setObjectName(btn_name)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn.setFont(jetbrains_mono_font(size_px=15, weight=500))
            required_w = btn.fontMetrics().horizontalAdvance(raw_btn_label) + 28
            btn.setFixedSize(max(232, min(320, required_w)), LAYOUT.TOUCH_MIN_TARGET)
            if dimmed:
                bg, fg, border = "#E2E2E2", COLORS.TEXT_SECONDARY, "1px solid #BDBDBD"
                pbg, pfg = bg, fg
            elif defn.danger:
                bg, fg, border = COLORS.BTN_DANGER_BG, COLORS.TEXT_PRIMARY, "none"
                pbg, pfg = COLORS.BTN_DANGER_PRESSED_BG, COLORS.TEXT_PRIMARY
            else:
                bg, fg, border = COLORS.SETTINGS_PILL_BG, COLORS.TEXT_PRIMARY, "1px solid #B5B5B5"
                pbg, pfg = COLORS.BTN_PRESSED_BG, COLORS.BTN_PRESSED_TEXT
            btn.setStyleSheet(
                f"#{btn_name} {{"
                f" background-color: {bg};"
                f" color: {fg};"
                f" border: {border};"
                f" border-radius: 10px;"
                f" font-family: '{FONT_FAMILY}';"
                f" font-size: 15px;"
                f" font-weight: 500;"
                f" padding: 0 10px;"
                f"}}"
                f"#{btn_name}:pressed {{"
                f" background-color: {pbg};"
                f" color: {pfg};"
                f"}}"
            )
            btn.setText(_escape_qt_mnemonic(self._elided_text(btn, raw_btn_label, reserved_px=24)))
            btn.clicked.connect(lambda _=False, d=defn: self._on_action_clicked(d))
            hl.addWidget(btn, 0, Qt.AlignmentFlag.AlignVCenter)

        return row

    def _dispatch_wifi_task(self, action: str, work_fn: Callable[[], tuple[bool, object, str]]) -> None:
        if self._system_control is None:
            return
        self._wifi_busy = True
        self._sync_wifi_controls()

        def _worker() -> None:
            try:
                ok, payload, msg = work_fn()
            except Exception as exc:
                ok, payload, msg = False, None, f"Wi-Fi error: {exc}"
            if not sip.isdeleted(self):
                try:
                    self._wifi_task_finished.emit(action, bool(ok), payload, str(msg))
                except RuntimeError:
                    pass

        threading.Thread(
            target=_worker,
            name=f"vitalsense5-wifi-{action}",
            daemon=True,
        ).start()

    def refresh_wifi(self, *, scan: bool = False) -> None:
        sc = self._system_control
        if sc is None or self._wifi_busy:
            return
        if self._wifi_status_label is not None and not sip.isdeleted(self._wifi_status_label):
            if scan:
                self._wifi_status_label.setText("Scanning Wi-Fi networks...")

        def _work() -> tuple[bool, object, str]:
            st = sc.get_wifi_status()
            if scan and st.enabled:
                ok_s, nets, msg_s = sc.scan_wifi_networks()
                return ok_s, (st, nets), msg_s
            return True, (st, None), st.message

        self._dispatch_wifi_task("scan" if scan else "status", _work)

    def _on_wifi_toggle(self, checked: bool) -> None:
        sc = self._system_control
        if sc is None or self._wifi_busy:
            return
        self._dispatch_wifi_task(
            "toggle",
            lambda: (
                lambda res: (res[0], sc.get_wifi_status(), res[1])
            )(sc.set_wifi_enabled(bool(checked))),
        )

    def _on_wifi_network_clicked(self, net: WifiNetworkInfo) -> None:
        self._wifi_manual_mode = False
        self._wifi_selected_ssid = net.ssid
        self._wifi_selected_saved = net.saved
        self._wifi_selected_security = net.security
        self._wifi_connect_open = True
        self._render_wifi_connect_panel()

    def _on_wifi_manual_clicked(self) -> None:
        self._wifi_manual_mode = True
        self._wifi_selected_ssid = ""
        self._wifi_selected_saved = False
        self._wifi_selected_security = "WPA2"
        self._wifi_connect_open = True
        self._render_wifi_connect_panel()

    def _on_wifi_connect_submit(self) -> None:
        sc = self._system_control
        if sc is None or self._wifi_busy:
            return
        ssid_edit = self._wifi_edits.get("wifi.ssid")
        pw_edit = self._wifi_edits.get("wifi.password")
        ssid = (ssid_edit.text() if ssid_edit is not None and not sip.isdeleted(ssid_edit) else self._wifi_selected_ssid).strip()
        password = pw_edit.text() if pw_edit is not None and not sip.isdeleted(pw_edit) else ""
        if not ssid:
            self.wifi_message.emit("SSID cannot be empty", "warning")
            return
        hidden = bool(self._wifi_manual_mode)
        if self._wifi_status_label is not None and not sip.isdeleted(self._wifi_status_label):
            self._wifi_status_label.setText(f"Connecting to {ssid}...")

        def _work() -> tuple[bool, object, str]:
            ok_c, msg_c = sc.connect_wifi(ssid, password=password, hidden=hidden)
            st = sc.get_wifi_status()
            return ok_c, st, msg_c

        self._dispatch_wifi_task("connect", _work)

    def _on_wifi_disconnect_clicked(self) -> None:
        sc = self._system_control
        if sc is None or self._wifi_busy:
            return

        def _work() -> tuple[bool, object, str]:
            ok_d, msg_d = sc.disconnect_wifi()
            st = sc.get_wifi_status()
            return ok_d, st, msg_d

        self._dispatch_wifi_task("disconnect", _work)

    def _on_wifi_forget_clicked(self) -> None:
        sc = self._system_control
        ssid = self._wifi_status.ssid or self._wifi_selected_ssid
        if sc is None or not ssid or self._wifi_busy:
            return

        def _work() -> tuple[bool, object, str]:
            ok_f, msg_f = sc.forget_wifi(ssid)
            st = sc.get_wifi_status()
            return ok_f, st, msg_f

        self._dispatch_wifi_task("forget", _work)

    def _on_wifi_task_finished(self, action: str, ok: bool, payload: object, msg: str) -> None:
        self._wifi_busy = False
        if action in ("status", "scan") and isinstance(payload, tuple) and len(payload) == 2:
            st, nets = payload
            if isinstance(st, WifiStatus):
                self._wifi_status = st
            if isinstance(nets, list):
                self._wifi_networks = list(nets)
            elif not self._wifi_status.enabled:
                self._wifi_networks = []
        elif isinstance(payload, WifiStatus):
            self._wifi_status = payload
            if action == "toggle" and not payload.enabled:
                self._wifi_networks = []
                self._wifi_connect_open = False
            elif action == "connect" and ok:
                self._wifi_connect_open = False
                pw_edit = self._wifi_edits.get("wifi.password")
                if pw_edit is not None and not sip.isdeleted(pw_edit):
                    pw_edit.clear()
            elif action == "forget" and ok:
                self._wifi_connect_open = False
                self._wifi_selected_ssid = ""

        if action in ("toggle", "connect", "disconnect", "forget") and msg:
            self.wifi_message.emit(msg, "success" if ok else "error")
        elif action == "scan" and not ok and msg:
            self.wifi_message.emit(msg, "warning")

        if self._selected_category == "user.cloud":
            self._sync_wifi_controls()
            self._render_wifi_network_list()
            if action in ("toggle", "connect", "disconnect", "forget"):
                self._render_wifi_connect_panel()

        if action in ("toggle", "connect", "disconnect", "forget") and ok and self._wifi_status.enabled:
            if self._selected_category == "user.cloud":
                self.refresh_wifi(scan=True)

    def _format_wifi_status_text(self) -> str:
        st = self._wifi_status
        if self._system_control is None:
            return "Wi-Fi control unavailable"
        if not st.enabled:
            return st.message or "Wi-Fi Off"
        if st.connected and st.ssid:
            parts = [f"Connected: {st.ssid}"]
            if st.ip_address:
                parts.append(st.ip_address)
            if st.signal is not None:
                parts.append(f"{st.signal}%")
            return "  ·  ".join(parts)
        return st.message or "Disconnected"

    def _sync_wifi_controls(self) -> None:
        if self._wifi_status_label is not None and not sip.isdeleted(self._wifi_status_label):
            self._wifi_status_label.setText(self._format_wifi_status_text())
        if self._wifi_toggle_btn is not None and not sip.isdeleted(self._wifi_toggle_btn):
            self._wifi_toggle_btn.blockSignals(True)
            self._wifi_toggle_btn.setChecked(bool(self._wifi_status.enabled))
            self._wifi_toggle_btn._sync_text(bool(self._wifi_status.enabled))
            self._wifi_toggle_btn.setEnabled(not self._wifi_busy and self._system_control is not None)
            self._wifi_toggle_btn.blockSignals(False)
        if self._wifi_btn_scan is not None and not sip.isdeleted(self._wifi_btn_scan):
            self._wifi_btn_scan.setEnabled(
                not self._wifi_busy and self._wifi_status.enabled and self._system_control is not None
            )
            self._wifi_btn_scan.setText("Scanning..." if self._wifi_busy else "Scan Networks")
        if self._wifi_btn_disconnect is not None and not sip.isdeleted(self._wifi_btn_disconnect):
            can_disc = not self._wifi_busy and self._wifi_status.connected
            self._wifi_btn_disconnect.setVisible(bool(self._wifi_status.connected))
            self._wifi_btn_disconnect.setEnabled(can_disc)
        if self._wifi_btn_forget is not None and not sip.isdeleted(self._wifi_btn_forget):
            can_forget = not self._wifi_busy and bool(self._wifi_status.ssid)
            self._wifi_btn_forget.setVisible(bool(self._wifi_status.ssid))
            self._wifi_btn_forget.setEnabled(can_forget)

    def _build_wifi_section(self) -> None:
        card = QFrame(self._detail_content)
        card.setObjectName("settings_wifi_card")
        card.setStyleSheet(
            f"#settings_wifi_card {{"
            f" background-color: {COLORS.SETTINGS_PILL_BG};"
            f" border-radius: 12px;"
            f" border: 1px solid #C8C8C8;"
            f"}}"
        )
        layout = QVBoxLayout(card)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        # Header row: title, live status, ON/OFF toggle
        hdr = QHBoxLayout()
        hdr.setSpacing(12)
        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        lbl_title = QLabel("Wi-Fi Network", card)
        lbl_title.setObjectName("lbl_wifi_title")
        lbl_title.setFont(jetbrains_mono_font(size_px=19, weight=600))
        lbl_title.setStyleSheet(f"color: {COLORS.TEXT_PRIMARY}; background: transparent;")
        lbl_status = QLabel(self._format_wifi_status_text(), card)
        lbl_status.setObjectName("lbl_wifi_status")
        lbl_status.setFont(jetbrains_mono_font(size_px=14, weight=400))
        lbl_status.setStyleSheet(f"color: {COLORS.TEXT_SECONDARY}; background: transparent;")
        title_col.addWidget(lbl_title)
        title_col.addWidget(lbl_status)
        hdr.addLayout(title_col, 1)

        toggle = _SettingsToggleButton("wifi.enabled", bool(self._wifi_status.enabled), card)
        toggle.toggled.connect(self._on_wifi_toggle)
        hdr.addWidget(toggle, 0, Qt.AlignmentFlag.AlignVCenter)
        layout.addLayout(hdr)

        # Toolbar row
        bar = QHBoxLayout()
        bar.setSpacing(8)

        def _make_btn(obj: str, text: str, bg: str, pressed: str, min_w: int = 136) -> QPushButton:
            b = QPushButton(text, card)
            b.setObjectName(obj)
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            b.setFixedHeight(LAYOUT.TOUCH_MIN_TARGET)
            b.setMinimumWidth(min_w)
            b.setFont(jetbrains_mono_font(size_px=14, weight=500))
            b.setStyleSheet(
                f"#{obj} {{ background-color: {bg}; color: {COLORS.TEXT_PRIMARY};"
                f" border: 1px solid #B8B8B8; border-radius: 10px; padding: 0 14px; }}"
                f"#{obj}:pressed {{ background-color: {pressed}; }}"
            )
            return b

        btn_scan = _make_btn("wifi_btn_scan", "Scan Networks", "#DCEAF6", "#C3DAEE", 156)
        btn_scan.clicked.connect(lambda: self.refresh_wifi(scan=True))
        btn_manual = _make_btn("wifi_btn_manual", "Manual / Hidden SSID", COLORS.SURFACE_CARD, "#E2E8F0", 190)
        btn_manual.clicked.connect(self._on_wifi_manual_clicked)
        btn_disc = _make_btn("wifi_btn_disconnect", "Disconnect", COLORS.SURFACE_CARD, "#E2E8F0", 124)
        btn_disc.clicked.connect(self._on_wifi_disconnect_clicked)
        btn_forget = _make_btn("wifi_btn_forget", "Forget", COLORS.BTN_DANGER_BG, COLORS.BTN_DANGER_PRESSED_BG, 100)
        btn_forget.clicked.connect(self._on_wifi_forget_clicked)

        bar.addWidget(btn_scan)
        bar.addWidget(btn_manual)
        bar.addStretch(1)
        bar.addWidget(btn_disc)
        bar.addWidget(btn_forget)
        layout.addLayout(bar)

        # Inline connect panel (shown when a network or Manual is selected)
        conn_panel = QFrame(card)
        conn_panel.setObjectName("wifi_connect_panel")
        conn_panel.setStyleSheet(
            f"#wifi_connect_panel {{ background-color: {COLORS.SURFACE_CARD};"
            f" border: 1px solid {COLORS.BRAND_BLUE}; border-radius: 10px; }}"
        )
        layout.addWidget(conn_panel)

        # Scanned networks list container
        list_container = QWidget(card)
        list_container.setObjectName("wifi_network_list")
        list_container.setStyleSheet("#wifi_network_list { background: transparent; border: none; }")
        list_layout = QVBoxLayout(list_container)
        list_layout.setContentsMargins(0, 2, 0, 0)
        list_layout.setSpacing(6)
        layout.addWidget(list_container)

        self._wifi_status_label = lbl_status
        self._wifi_toggle_btn = toggle
        self._wifi_btn_scan = btn_scan
        self._wifi_btn_disconnect = btn_disc
        self._wifi_btn_forget = btn_forget
        self._wifi_connect_panel = conn_panel
        self._wifi_list_container = list_container
        self._wifi_list_layout = list_layout

        self._sync_wifi_controls()
        self._render_wifi_connect_panel()
        self._render_wifi_network_list()

        self._detail_layout.addWidget(card)
        self._row_widgets.append(card)

    def _clear_layout_widgets(self, layout: QVBoxLayout | QHBoxLayout) -> None:
        while layout.count():
            item = layout.takeAt(0)
            if item is None:
                continue
            w = item.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()
            elif item.layout() is not None:
                self._clear_layout_widgets(item.layout())  # type: ignore[arg-type]

    def _render_wifi_network_list(self) -> None:
        container = self._wifi_list_container
        layout = self._wifi_list_layout
        if container is None or layout is None or sip.isdeleted(container):
            return
        self._clear_layout_widgets(layout)

        if not self._wifi_status.enabled:
            lbl = QLabel("Turn Wi-Fi ON to scan and connect to nearby networks.", container)
            lbl.setFont(jetbrains_mono_font(size_px=14, weight=400))
            lbl.setStyleSheet(f"color: {COLORS.TEXT_SECONDARY}; background: transparent; padding: 6px 2px;")
            layout.addWidget(lbl)
            return

        if not self._wifi_networks:
            lbl = QLabel("No networks listed yet. Tap Scan Networks.", container)
            lbl.setFont(jetbrains_mono_font(size_px=14, weight=400))
            lbl.setStyleSheet(f"color: {COLORS.TEXT_SECONDARY}; background: transparent; padding: 6px 2px;")
            layout.addWidget(lbl)
            return

        for net in self._wifi_networks:
            obj = f"wifi_net_{_safe_obj_key(net.ssid)}"
            btn = QPushButton(container)
            btn.setObjectName(obj)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn.setFixedHeight(48)
            sec_txt = net.security if net.security else "Open"
            badges = [sec_txt, f"{net.signal}%"]
            if net.in_use:
                badges.insert(0, "Connected")
            elif net.saved:
                badges.insert(0, "Saved")
            btn.setText(f"{net.ssid}    [{' · '.join(badges)}]")
            btn.setFont(jetbrains_mono_font(size_px=15, weight=600 if net.in_use else 400))
            bg = "#DCEAF6" if net.in_use else COLORS.SURFACE_CARD
            border = f"2px solid {COLORS.BRAND_BLUE}" if net.in_use else "1px solid #C2C2C2"
            btn.setStyleSheet(
                f"#{obj} {{ background-color: {bg}; color: {COLORS.TEXT_PRIMARY};"
                f" border: {border}; border-radius: 10px; text-align: left; padding: 0 14px; }}"
                f"#{obj}:pressed {{ background-color: #C9DEF2; }}"
            )
            btn.clicked.connect(lambda _=False, n=net: self._on_wifi_network_clicked(n))
            layout.addWidget(btn)

    def _render_wifi_connect_panel(self) -> None:
        panel = self._wifi_connect_panel
        if panel is None or sip.isdeleted(panel):
            return
        self._wifi_edits.clear()
        old_layout = panel.layout()
        if old_layout is not None:
            self._clear_layout_widgets(old_layout)  # type: ignore[arg-type]
        if not self._wifi_connect_open:
            panel.hide()
            self.inputs_rebuilt.emit()
            return

        panel.show()
        if old_layout is None:
            vbox = QVBoxLayout(panel)
            vbox.setContentsMargins(12, 10, 12, 10)
            vbox.setSpacing(8)
        else:
            vbox = old_layout  # type: ignore[assignment]

        header_text = (
            "Connect to hidden / manual network"
            if self._wifi_manual_mode
            else f"Connect to {self._wifi_selected_ssid}"
        )
        lbl_hdr = QLabel(header_text, panel)
        lbl_hdr.setFont(jetbrains_mono_font(size_px=15, weight=600))
        lbl_hdr.setStyleSheet(f"color: {COLORS.TEXT_PRIMARY}; background: transparent;")
        vbox.addWidget(lbl_hdr)

        ssid_row = QHBoxLayout()
        ssid_lbl = QLabel("SSID:", panel)
        ssid_lbl.setFixedWidth(96)
        ssid_lbl.setFont(jetbrains_mono_font(size_px=14, weight=500))
        ssid_lbl.setStyleSheet(f"color: {COLORS.TEXT_PRIMARY}; background: transparent;")
        ssid_edit = QLineEdit(self._wifi_selected_ssid, panel)
        ssid_edit.setObjectName("wifi_input_ssid")
        ssid_edit.setFixedHeight(LAYOUT.TOUCH_MIN_TARGET)
        ssid_edit.setReadOnly(not self._wifi_manual_mode)
        ssid_edit.setPlaceholderText("Enter network name (SSID)")
        ssid_edit.setFont(jetbrains_mono_font(size_px=15, weight=400))
        ssid_edit.setStyleSheet(input_pill_qss(height_px=LAYOUT.TOUCH_MIN_TARGET, invalid=False))
        apply_input_placeholder_palette(ssid_edit)
        ssid_row.addWidget(ssid_lbl)
        ssid_row.addWidget(ssid_edit, 1)
        vbox.addLayout(ssid_row)
        self._wifi_edits["wifi.ssid"] = ssid_edit

        pw_row = QHBoxLayout()
        pw_lbl = QLabel("Password:", panel)
        pw_lbl.setFixedWidth(96)
        pw_lbl.setFont(jetbrains_mono_font(size_px=14, weight=500))
        pw_lbl.setStyleSheet(f"color: {COLORS.TEXT_PRIMARY}; background: transparent;")
        pw_edit = QLineEdit("", panel)
        pw_edit.setObjectName("wifi_input_password")
        pw_edit.setFixedHeight(LAYOUT.TOUCH_MIN_TARGET)
        pw_edit.setEchoMode(QLineEdit.EchoMode.Password)
        if self._wifi_selected_saved and not self._wifi_manual_mode:
            pw_edit.setPlaceholderText("Saved — leave blank to reconnect")
        elif not self._wifi_selected_security and not self._wifi_manual_mode:
            pw_edit.setPlaceholderText("Open network (no password required)")
        else:
            pw_edit.setPlaceholderText("Enter Wi-Fi password")
        pw_edit.setFont(jetbrains_mono_font(size_px=15, weight=400))
        pw_edit.setStyleSheet(input_pill_qss(height_px=LAYOUT.TOUCH_MIN_TARGET, invalid=False))
        apply_input_placeholder_palette(pw_edit)

        btn_show = QPushButton("Show", panel)
        btn_show.setObjectName("wifi_btn_show_pw")
        btn_show.setCheckable(True)
        btn_show.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        btn_show.setFixedSize(78, LAYOUT.TOUCH_MIN_TARGET)
        btn_show.setFont(jetbrains_mono_font(size_px=14, weight=500))
        btn_show.setStyleSheet(
            f"#wifi_btn_show_pw {{ background-color: {COLORS.SETTINGS_PILL_BG};"
            f" color: {COLORS.TEXT_PRIMARY}; border: 1px solid #C2C2C2; border-radius: 10px; }}"
        )

        def _toggle_pw(checked: bool, edit: QLineEdit = pw_edit, b: QPushButton = btn_show) -> None:
            edit.setEchoMode(QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password)
            b.setText("Hide" if checked else "Show")

        btn_show.toggled.connect(_toggle_pw)
        pw_row.addWidget(pw_lbl)
        pw_row.addWidget(pw_edit, 1)
        pw_row.addWidget(btn_show)
        vbox.addLayout(pw_row)
        self._wifi_edits["wifi.password"] = pw_edit

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        btn_row.addStretch(1)
        btn_cancel = QPushButton("Cancel", panel)
        btn_cancel.setObjectName("wifi_btn_cancel")
        btn_cancel.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        btn_cancel.setFixedSize(110, LAYOUT.TOUCH_MIN_TARGET)
        btn_cancel.setFont(jetbrains_mono_font(size_px=15, weight=500))
        btn_cancel.setStyleSheet(
            f"#wifi_btn_cancel {{ background-color: {COLORS.SETTINGS_PILL_BG};"
            f" color: {COLORS.TEXT_PRIMARY}; border: 1px solid #C2C2C2; border-radius: 10px; }}"
        )

        def _cancel() -> None:
            self._wifi_connect_open = False
            self._render_wifi_connect_panel()

        btn_cancel.clicked.connect(_cancel)

        btn_connect = QPushButton("Connect", panel)
        btn_connect.setObjectName("wifi_btn_connect")
        btn_connect.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        btn_connect.setFixedSize(130, LAYOUT.TOUCH_MIN_TARGET)
        btn_connect.setFont(jetbrains_mono_font(size_px=15, weight=600))
        btn_connect.setStyleSheet(
            f"#wifi_btn_connect {{ background-color: {COLORS.BTN_SUCCESS_BG};"
            f" color: {COLORS.TEXT_PRIMARY}; border: none; border-radius: 10px; }}"
            f"#wifi_btn_connect:pressed {{ background-color: {COLORS.BTN_SUCCESS_PRESSED_BG}; }}"
        )
        btn_connect.clicked.connect(self._on_wifi_connect_submit)

        btn_row.addWidget(btn_cancel)
        btn_row.addWidget(btn_connect)
        vbox.addLayout(btn_row)

        self.inputs_rebuilt.emit()

    def _build_account_category(self) -> None:
        """Render current Account/Logout card and Admin-only User Management list."""
        sess = self._current_session
        acc_card = QFrame(self._detail_content)
        acc_card.setObjectName("settings_account_card")
        acc_card.setStyleSheet(
            f"#settings_account_card {{"
            f" background-color: {COLORS.SETTINGS_PILL_BG};"
            f" border-radius: 12px;"
            f" border: 1px solid #C8C8C8;"
            f"}}"
        )
        acc_layout = QHBoxLayout(acc_card)
        acc_layout.setContentsMargins(16, 14, 16, 14)
        acc_layout.setSpacing(12)

        info_col = QVBoxLayout()
        info_col.setSpacing(4)
        if sess is not None:
            name_lbl = QLabel(sess.full_name, acc_card)
            name_lbl.setObjectName("lbl_account_fullname")
            name_lbl.setFont(jetbrains_mono_font(size_px=20, weight=600))
            name_lbl.setStyleSheet(f"color: {COLORS.TEXT_PRIMARY}; background: transparent;")
            meta_lbl = QLabel(
                f"@{sess.username}  ·  Role: {sess.role.upper()}",
                acc_card,
            )
            meta_lbl.setObjectName("lbl_account_meta")
            meta_lbl.setFont(jetbrains_mono_font(size_px=15, weight=400))
            meta_lbl.setStyleSheet(f"color: {COLORS.TEXT_SECONDARY}; background: transparent;")
            info_col.addWidget(name_lbl)
            info_col.addWidget(meta_lbl)
        else:
            name_lbl = QLabel("No active user session", acc_card)
            name_lbl.setObjectName("lbl_account_fullname")
            name_lbl.setFont(jetbrains_mono_font(size_px=18, weight=500))
            name_lbl.setStyleSheet(f"color: {COLORS.TEXT_SECONDARY}; background: transparent;")
            info_col.addWidget(name_lbl)

        acc_layout.addLayout(info_col, 1)

        if sess is not None:
            btn_logout = QPushButton("LOGOUT", acc_card)
            btn_logout.setObjectName("btn_settings_logout")
            btn_logout.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn_logout.setFixedSize(160, 48)
            btn_logout.setFont(jetbrains_mono_font(size_px=17, weight=500))
            btn_logout.setStyleSheet(
                f"#btn_settings_logout {{"
                f" background-color: {COLORS.BTN_DANGER_BG};"
                f" color: {COLORS.TEXT_PRIMARY};"
                f" border: none;"
                f" border-radius: 10px;"
                f"}}"
                f"#btn_settings_logout:pressed {{"
                f" background-color: {COLORS.BTN_DANGER_PRESSED_BG};"
                f"}}"
            )
            btn_logout.clicked.connect(self.logout_requested.emit)
            acc_layout.addWidget(btn_logout, 0, Qt.AlignmentFlag.AlignVCenter)

        self._detail_layout.addWidget(acc_card)
        self._row_widgets.append(acc_card)

        if sess is None or sess.role != "admin":
            return

        mgmt_section = QFrame(self._detail_content)
        mgmt_section.setObjectName("settings_user_mgmt_section")
        mgmt_section.setStyleSheet(
            "#settings_user_mgmt_section { background: transparent; border: none; }"
        )
        mgmt_layout = QVBoxLayout(mgmt_section)
        mgmt_layout.setContentsMargins(0, 10, 0, 0)
        mgmt_layout.setSpacing(8)

        hdr_row = QHBoxLayout()
        hdr_row.setContentsMargins(2, 0, 2, 0)
        lbl_mgmt = QLabel("User Management (Admin)", mgmt_section)
        lbl_mgmt.setObjectName("lbl_user_mgmt_header")
        lbl_mgmt.setFont(jetbrains_mono_font(size_px=18, weight=600))
        lbl_mgmt.setStyleSheet(f"color: {COLORS.TEXT_PRIMARY}; background: transparent;")
        hdr_row.addWidget(lbl_mgmt, 1)

        btn_add = QPushButton("+ ADD USER", mgmt_section)
        btn_add.setObjectName("btn_settings_add_user")
        btn_add.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        btn_add.setFixedSize(172, 46)
        btn_add.setFont(jetbrains_mono_font(size_px=15, weight=600))
        btn_add.setStyleSheet(
            f"#btn_settings_add_user {{"
            f" background-color: {COLORS.BTN_SUCCESS_BG};"
            f" color: {COLORS.TEXT_PRIMARY};"
            f" border: none;"
            f" border-radius: 10px;"
            f"}}"
            f"#btn_settings_add_user:pressed {{"
            f" background-color: {COLORS.BTN_SUCCESS_PRESSED_BG};"
            f"}}"
        )
        btn_add.clicked.connect(self.add_user_requested.emit)
        hdr_row.addWidget(btn_add, 0, Qt.AlignmentFlag.AlignVCenter)
        mgmt_layout.addLayout(hdr_row)

        for user in self._users:
            u_card = QFrame(mgmt_section)
            safe_u = _safe_obj_key(user.username)
            u_card.setObjectName(f"settings_user_row_{safe_u}")
            u_card.setStyleSheet(
                f"#settings_user_row_{safe_u} {{"
                f" background-color: {COLORS.SETTINGS_PILL_BG};"
                f" border-radius: 10px;"
                f" border: 1px solid #C8C8C8;"
                f"}}"
            )
            ul = QHBoxLayout(u_card)
            ul.setContentsMargins(14, 10, 14, 10)
            ul.setSpacing(10)

            u_text_col = QVBoxLayout()
            u_text_col.setSpacing(2)
            u_name = QLabel(user.full_name, u_card)
            u_name.setFont(jetbrains_mono_font(size_px=16, weight=600))
            u_name.setStyleSheet(f"color: {COLORS.TEXT_PRIMARY}; background: transparent;")
            status_word = "Active" if user.is_active else "Inactive"
            u_meta = QLabel(
                f"@{user.username}  ·  {user.role.upper()}  ·  {status_word}",
                u_card,
            )
            u_meta.setFont(jetbrains_mono_font(size_px=13, weight=400))
            u_meta.setStyleSheet(
                f"color: {COLORS.TEXT_SECONDARY if user.is_active else COLORS.ALARM_CRITICAL};"
                f" background: transparent;"
            )
            u_text_col.addWidget(u_name)
            u_text_col.addWidget(u_meta)
            ul.addLayout(u_text_col, 1)

            is_self = user.id == sess.user_id
            btn_toggle = QPushButton(
                "Deactivate" if user.is_active else "Activate",
                u_card,
            )
            btn_toggle.setObjectName(f"btn_toggle_user_{safe_u}")
            btn_toggle.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn_toggle.setFixedSize(148, 44)
            btn_toggle.setEnabled(not is_self)
            btn_toggle.setFont(jetbrains_mono_font(size_px=14, weight=500))
            if is_self:
                bg, fg = "#E2E2E2", COLORS.TEXT_SECONDARY
            elif user.is_active:
                bg, fg = COLORS.BTN_DANGER_BG, COLORS.TEXT_PRIMARY
            else:
                bg, fg = COLORS.BTN_SUCCESS_BG, COLORS.TEXT_PRIMARY
            btn_toggle.setStyleSheet(
                f"#btn_toggle_user_{safe_u} {{"
                f" background-color: {bg};"
                f" color: {fg};"
                f" border: none;"
                f" border-radius: 10px;"
                f"}}"
            )
            btn_toggle.clicked.connect(
                lambda _=False, uid=user.id, target_state=not user.is_active: (
                    self.toggle_user_active_requested.emit(uid, target_state)
                )
            )
            ul.addWidget(btn_toggle, 0, Qt.AlignmentFlag.AlignVCenter)
            mgmt_layout.addWidget(u_card)

        self._detail_layout.addWidget(mgmt_section)
        self._row_widgets.append(mgmt_section)

    @staticmethod
    def _style_stepper_btn(btn: QPushButton, *, dimmed: bool) -> None:
        obj = btn.objectName()
        bg = "#E2E2E2" if dimmed else COLORS.SETTINGS_PILL_BG
        fg = COLORS.TEXT_SECONDARY if dimmed else COLORS.TEXT_PRIMARY
        btn.setStyleSheet(
            f"#{obj} {{"
            f" background-color: {bg};"
            f" color: {fg};"
            f" border: 1px solid #BDBDBD;"
            f" border-radius: 10px;"
            f" font-family: '{FONT_FAMILY}';"
            f" font-size: 20px;"
            f" font-weight: 600;"
            f"}}"
            f"#{obj}:pressed {{"
            f" background-color: {COLORS.BTN_PRESSED_BG};"
            f" color: {COLORS.BTN_PRESSED_TEXT};"
            f"}}"
        )

    @staticmethod
    def _elided_text(btn: QPushButton, raw_text: str, *, reserved_px: int) -> str:
        avail = max(32, btn.width() - reserved_px)
        return btn.fontMetrics().elidedText(raw_text, Qt.TextElideMode.ElideRight, avail)

    # ------------------------------------------------------------------
    # Control Interaction Handlers
    # ------------------------------------------------------------------

    def _reject_if_locked(self, defn: SettingDefinition) -> bool:
        if self._recording_locked and defn.lock_while_recording:
            self.locked_setting_tapped.emit(defn.key)
            return True
        return False

    def _on_toggle_clicked(self, defn: SettingDefinition, checked: bool) -> None:
        toggle = self._toggle_buttons.get(defn.key)
        if self._reject_if_locked(defn):
            if toggle is not None:
                prev = not bool(checked)
                toggle.blockSignals(True)
                toggle.setChecked(prev)
                toggle.setText("ON" if prev else "OFF")
                toggle.blockSignals(False)
                toggle.update()
            return
        self.commit_or_revert_all_values()
        self.close_dropdown_popover()
        try:
            updated = self._settings_store.update_setting(defn.key, bool(checked))
            self.setting_changed.emit(defn.key, updated.value)
        except Exception:
            if toggle is not None:
                prev = not bool(checked)
                toggle.blockSignals(True)
                toggle.setChecked(prev)
                toggle.setText("ON" if prev else "OFF")
                toggle.blockSignals(False)
                toggle.update()

    def _on_stepper_delta(self, defn: SettingDefinition, direction: int) -> None:
        if self._reject_if_locked(defn):
            return
        self.commit_or_revert_all_values()
        self.close_dropdown_popover()
        try:
            cur = float(self._settings_store.get_value(defn.key))
        except Exception:
            return
        step = float(defn.step or 1)
        nxt = cur + direction * step
        if defn.min_value is not None:
            nxt = max(float(defn.min_value), nxt)
        if defn.max_value is not None:
            nxt = min(float(defn.max_value), nxt)
        val: int | float = int(round(nxt)) if isinstance(defn.default, int) else round(nxt, 3)
        try:
            updated = self._settings_store.update_setting(defn.key, val)
        except Exception:
            return
        lbl = self._stepper_labels.get(defn.key)
        if lbl is not None and not sip.isdeleted(lbl):
            lbl.setText(_format_stepper_display(updated, updated.value))
        # If editing an alarm threshold flipped alarms.profile to Custom, refresh dropdown display
        if defn.key in ("alarms.spo2_critical_low", "alarms.bp_sys_high", "alarms.rr_high"):
            self._sync_alarm_controls_from_store()
        self.setting_changed.emit(defn.key, updated.value)

    def _sync_alarm_controls_from_store(self) -> None:
        if "alarms.profile" in self._dropdown_buttons:
            try:
                prof_val = str(self._settings_store.get_value("alarms.profile"))
                btn = self._dropdown_buttons["alarms.profile"]
                if not sip.isdeleted(btn):
                    btn.setText(_escape_qt_mnemonic(self._elided_text(btn, prof_val, reserved_px=34)))
                if "alarms.profile" in self._dropdown_defs:
                    cur_def = self._dropdown_defs["alarms.profile"]
                    self._dropdown_defs["alarms.profile"] = SettingDefinition(
                        **{**cur_def.__dict__, "value": prof_val}
                    )
            except Exception:
                pass
        for key in ("alarms.spo2_critical_low", "alarms.bp_sys_high", "alarms.rr_high"):
            if key in self._stepper_labels:
                try:
                    val = self._settings_store.get_value(key)
                    all_defs = {d.key: d for d in self._settings_store.list_settings()}
                    lbl = self._stepper_labels[key]
                    if key in all_defs and not sip.isdeleted(lbl):
                        lbl.setText(_format_stepper_display(all_defs[key], val))
                except Exception:
                    pass

    def _on_dropdown_clicked(self, defn: SettingDefinition) -> None:
        if self._reject_if_locked(defn):
            return
        self.commit_or_revert_all_values()
        if (
            self._dropdown_popover.isVisible()
            and self._active_dropdown_key == defn.key
        ):
            self.close_dropdown_popover()
            return

        btn = self._dropdown_buttons.get(defn.key)
        options = self._dynamic_options.get(defn.key) or defn.options
        if btn is None or not options:
            self.close_dropdown_popover()
            return

        self._clear_popover_items()
        self._active_dropdown_key = defn.key

        needed_h = len(options) * LAYOUT.TOUCH_MIN_TARGET + max(0, len(options) - 1) * 4 + 12
        btn_tl = btn.mapTo(self, QPoint(0, 0))
        y_below = btn_tl.y() + btn.height() + 4
        avail_below = self.height() - y_below - 12
        avail_above = btn_tl.y() - 130

        if needed_h <= avail_below:
            pop_y = y_below
            pop_h = needed_h
        elif needed_h <= avail_above:
            pop_h = needed_h
            pop_y = btn_tl.y() - pop_h - 4
        elif avail_below >= avail_above:
            pop_y = y_below
            pop_h = min(needed_h, max(100, avail_below))
        else:
            pop_h = min(needed_h, max(100, avail_above))
            pop_y = max(130, btn_tl.y() - pop_h - 4)

        has_scroll = needed_h > pop_h
        pop_w = max(240, btn.width())
        pop_x = max(8, min(self.width() - pop_w - 8, btn_tl.x() + btn.width() - pop_w))

        try:
            current_val = str(self._settings_store.get_value(defn.key))
        except Exception:
            current_val = str(defn.value or "")

        opt_font = jetbrains_mono_font(size_px=15, weight=400)
        safe = _safe_obj_key(defn.key)
        for opt_idx, option in enumerate(options):
            opt_btn = QPushButton(_escape_qt_mnemonic(option), self._popover_content)
            opt_btn.setObjectName(f"settings_dropdown_opt_{safe}_{opt_idx}")
            opt_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            opt_btn.setFixedHeight(LAYOUT.TOUCH_MIN_TARGET)
            opt_btn.setFont(opt_font)
            is_cur = option == current_val
            bg = "#DCEAF6" if is_cur else COLORS.SETTINGS_PILL_BG
            border = f"2px solid {COLORS.BRAND_BLUE}" if is_cur else "none"
            opt_btn.setStyleSheet(
                f"QPushButton {{"
                f" background-color: {bg};"
                f" color: {COLORS.TEXT_PRIMARY};"
                f" border: {border};"
                f" border-radius: 8px;"
                f" font-family: '{FONT_FAMILY}';"
                f" font-size: 15px;"
                f" font-weight: 400;"
                f" padding: 0 10px;"
                f"}}"
                f"QPushButton:pressed {{"
                f" background-color: {COLORS.BTN_PRESSED_BG};"
                f" color: {COLORS.BTN_PRESSED_TEXT};"
                f"}}"
            )
            opt_btn.clicked.connect(
                lambda _=False, k=defn.key, val=option: self._select_dropdown_option(k, val)
            )
            self._popover_layout.addWidget(opt_btn)

        self._dropdown_popover.setGeometry(pop_x, pop_y, pop_w, pop_h)
        self._popover_scroll.verticalScrollBar().setValue(0)
        self._popover_scroll.refresh_touch_targets()
        self._dropdown_popover.show()
        self._dropdown_popover.raise_()

    def _select_dropdown_option(self, key: str, option: str) -> None:
        self.close_dropdown_popover()
        if option == self._CUSTOM_SENTINEL:
            self._custom_value_mode_keys.add(key)
            self.reload_current_category()
            edit = self._value_edits.get(key)
            if edit is not None and not sip.isdeleted(edit):
                edit.setFocus()
            return
        try:
            updated = self._settings_store.update_setting(key, option)
        except Exception:
            return
        btn = self._dropdown_buttons.get(key)
        if btn is not None and not sip.isdeleted(btn):
            btn.setText(_escape_qt_mnemonic(self._elided_text(btn, str(updated.value), reserved_px=34)))
        self._dropdown_defs[key] = updated
        if key == "alarms.profile":
            self._sync_alarm_controls_from_store()
        self.setting_changed.emit(key, updated.value)
        if key == "source.adapter_mode":
            self.reload_current_category()

    def _on_value_text_changed(self, key: str, raw_text: str) -> None:
        cleaned = raw_text.strip()
        if not cleaned or cleaned != self._last_valid_values.get(key, ""):
            self._unpersisted_value_keys.add(key)
        else:
            self._unpersisted_value_keys.discard(key)

    def _revert_value(self, key: str) -> None:
        edit = self._value_edits.get(key)
        if edit is None or sip.isdeleted(edit):
            self._unpersisted_value_keys.discard(key)
            return
        fallback = self._last_valid_values.get(key, "")
        if edit.text() != fallback:
            edit.blockSignals(True)
            edit.setText(fallback)
            edit.blockSignals(False)
        self._unpersisted_value_keys.discard(key)

    def _commit_or_revert_value(self, key: str) -> None:
        was_custom_mode = key in self._custom_value_mode_keys
        edit = self._value_edits.get(key)
        if edit is None or sip.isdeleted(edit):
            self._unpersisted_value_keys.discard(key)
            self._custom_value_mode_keys.discard(key)
            return
        cleaned = edit.text().strip()
        if not cleaned or cleaned == self._CUSTOM_SENTINEL:
            self._revert_value(key)
            if was_custom_mode:
                self._custom_value_mode_keys.discard(key)
                QTimer.singleShot(0, self.reload_current_category)
            return
        if key in self._unpersisted_value_keys or cleaned != self._last_valid_values.get(key, ""):
            try:
                updated = self._settings_store.update_setting(key, cleaned)
            except Exception:
                self._revert_value(key)
                if was_custom_mode:
                    self._custom_value_mode_keys.discard(key)
                    QTimer.singleShot(0, self.reload_current_category)
                return
            persisted = str(updated.value)
            self._last_valid_values[key] = persisted
            if edit.text() != persisted:
                edit.blockSignals(True)
                edit.setText(persisted)
                edit.blockSignals(False)
            self._unpersisted_value_keys.discard(key)
            if was_custom_mode:
                self._custom_value_mode_keys.discard(key)
                cur_opts = list(self._dynamic_options.get(key, ()))
                if persisted not in cur_opts:
                    if self._CUSTOM_SENTINEL in cur_opts:
                        cur_opts.insert(cur_opts.index(self._CUSTOM_SENTINEL), persisted)
                    else:
                        cur_opts.insert(0, persisted)
                    self._dynamic_options[key] = tuple(cur_opts)
            self.setting_changed.emit(key, updated.value)
            if was_custom_mode:
                QTimer.singleShot(0, self.reload_current_category)
        elif was_custom_mode:
            self._custom_value_mode_keys.discard(key)
            QTimer.singleShot(0, self.reload_current_category)

    def commit_or_revert_all_values(self) -> None:
        for key in list(self._value_edits):
            self._commit_or_revert_value(key)

    def _on_action_clicked(self, defn: SettingDefinition) -> None:
        if self._reject_if_locked(defn):
            return
        self.commit_or_revert_all_values()
        self.close_dropdown_popover()
        self.action_requested.emit(defn.key)

    def _clear_popover_items(self) -> None:
        while self._popover_layout.count():
            item = self._popover_layout.takeAt(0)
            w = item.widget() if item is not None else None
            if w is not None:
                w.setParent(None)
                w.deleteLater()

    def close_dropdown_popover(self) -> None:
        self._active_dropdown_key = None
        if self._dropdown_popover.isVisible():
            focus_w = QApplication.focusWidget()
            if focus_w is not None and (
                focus_w is self._dropdown_popover
                or self._dropdown_popover.isAncestorOf(focus_w)
            ):
                focus_w.clearFocus()
            self._dropdown_popover.hide()

    # ------------------------------------------------------------------
    # Live Read-Only Telemetry, Clock & Device Status
    # ------------------------------------------------------------------

    def update_readonly_values(self, mapping: dict[str, str]) -> None:
        self._readonly_overrides.update(mapping)
        for key, text in mapping.items():
            lbl = self._readonly_labels.get(key)
            if lbl is not None and not sip.isdeleted(lbl):
                lbl.setText(text)

    def update_device_status(self, status: DeviceStatus) -> None:
        self.header_bar.update_device_status(status)
        raw_src = (status.sensor_source or "").strip().lower()
        if raw_src in ("clip", "finger_clip", "finger-clip"):
            src_txt = "Finger Clip (I2C1)"
        elif raw_src in ("onboard", "on-board", "on_board"):
            src_txt = "On-Board (I2C0)"
        elif raw_src == "mock":
            src_txt = "Mock"
        else:
            src_txt = "None"
        self.update_readonly_values({"sensor.active_status": src_txt})

    def refresh_clock(self, now: datetime | None = None) -> None:
        self.header_bar.refresh_clock(now)

    def _on_back_clicked(self) -> None:
        self.commit_or_revert_all_values()
        self.close_dropdown_popover()
        self.back_requested.emit()

    # ------------------------------------------------------------------
    # 5x-Tap Developer Unlock Gesture on "Settings" Header Title
    # ------------------------------------------------------------------

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:  # noqa: N802
        if watched is self.header_bar.lbl_screen_title:
            if (
                event.type() == QEvent.Type.MouseButtonPress
                and isinstance(event, QMouseEvent)
                and event.button() == Qt.MouseButton.LeftButton
            ):
                now = time.monotonic()
                self._tap_timestamps = [t for t in self._tap_timestamps if now - t <= 2.5]
                self._tap_timestamps.append(now)
                if len(self._tap_timestamps) >= 5:
                    self._tap_timestamps.clear()
                    self.dev_unlock_requested.emit()
                return True
        if isinstance(watched, QLineEdit) and watched in self._value_edits.values():
            if event.type() in (QEvent.Type.FocusIn, QEvent.Type.MouseButtonPress):
                self.close_dropdown_popover()
        return super().eventFilter(watched, event)


class ConfirmActionDialog(QFrame):
    """Reusable non-blocking confirmation modal for destructive/disruptive actions."""

    cancelled = pyqtSignal()
    confirmed = pyqtSignal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._action_key: str | None = None

        self.setObjectName("confirm_action_dialog")
        self.setFixedSize(540, 210)
        self.setStyleSheet(
            modal_card_qss(
                radius=RADII.MODAL_CARD,
                background=COLORS.SURFACE_CARD,
                selector="#confirm_action_dialog",
            )
        )

        self.lbl_title = QLabel("Confirm Action", self)
        self.lbl_title.setObjectName("lbl_confirm_action_title")
        self.lbl_title.setGeometry(24, 18, 492, 34)
        self.lbl_title.setFont(jetbrains_mono_font(size_px=22, weight=600))
        self.lbl_title.setStyleSheet(f"color: {COLORS.TEXT_PRIMARY}; background: transparent;")
        self.lbl_title.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.lbl_message = QLabel("", self)
        self.lbl_message.setObjectName("lbl_confirm_action_message")
        self.lbl_message.setGeometry(24, 58, 492, 60)
        self.lbl_message.setWordWrap(True)
        self.lbl_message.setFont(jetbrains_mono_font(size_px=17, weight=300))
        self.lbl_message.setStyleSheet(f"color: {COLORS.TEXT_PRIMARY}; background: transparent;")
        self.lbl_message.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.btn_cancel = ActionButton(
            "CANCEL",
            variant="default",
            object_name="btn_confirm_action_cancel",
            parent=self,
        )
        self.btn_cancel.move(36, 136)
        self.btn_cancel.setStyleSheet(
            f"#btn_confirm_action_cancel {{"
            f" background-color: {COLORS.SETTINGS_PILL_BG};"
            f" color: {COLORS.TEXT_PRIMARY};"
            f" border: 1px solid #B5B5B5;"
            f" border-radius: {RADII.ACTION_BUTTON}px;"
            f" font-family: '{FONT_FAMILY}';"
            f" font-size: 22px;"
            f" font-weight: 300;"
            f"}}"
            f"#btn_confirm_action_cancel:pressed {{"
            f" background-color: {COLORS.BTN_PRESSED_BG};"
            f" color: {COLORS.BTN_PRESSED_TEXT};"
            f"}}"
        )

        self.btn_confirm = ActionButton(
            "CONFIRM",
            variant="danger",
            object_name="btn_confirm_action_ok",
            parent=self,
        )
        self.btn_confirm.move(292, 136)

        self.btn_cancel.clicked.connect(self.cancelled.emit)
        self.btn_confirm.clicked.connect(self._on_confirm_clicked)

    def open_for_action(
        self,
        action_key: str,
        title: str,
        message: str,
        *,
        confirm_label: str = "CONFIRM",
        danger: bool = True,
    ) -> None:
        self._action_key = action_key
        self.lbl_title.setText(title)
        self.lbl_message.setText(message)
        self.btn_confirm.setText(_escape_qt_mnemonic(confirm_label))
        self.btn_confirm.set_variant("danger" if danger else "default")

    def _on_confirm_clicked(self) -> None:
        if self._action_key is not None:
            self.confirmed.emit(self._action_key)


class DeveloperPinDialog(QFrame):
    """Non-blocking 4-digit PIN entry modal for Developer Mode unlock."""

    cancelled = pyqtSignal()
    pin_submitted = pyqtSignal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("developer_pin_dialog")
        self.setFixedSize(480, 232)
        self.setStyleSheet(
            modal_card_qss(
                radius=RADII.MODAL_CARD,
                background=COLORS.SURFACE_CARD,
                selector="#developer_pin_dialog",
            )
        )

        self.lbl_title = QLabel("Developer PIN", self)
        self.lbl_title.setObjectName("lbl_dev_pin_title")
        self.lbl_title.setGeometry(24, 16, 432, 32)
        self.lbl_title.setFont(jetbrains_mono_font(size_px=22, weight=600))
        self.lbl_title.setStyleSheet(f"color: {COLORS.TEXT_PRIMARY}; background: transparent;")
        self.lbl_title.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.input_pin = QLineEdit("", self)
        self.input_pin.setObjectName("input_dev_pin")
        self.input_pin.setGeometry(110, 60, 260, 52)
        self.input_pin.setMaxLength(4)
        self.input_pin.setEchoMode(QLineEdit.EchoMode.Password)
        self.input_pin.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.input_pin.setPlaceholderText("4-digit PIN")
        self.input_pin.setStyleSheet(input_pill_qss(height_px=52, invalid=False))
        apply_input_placeholder_palette(self.input_pin)

        self.lbl_error = QLabel("", self)
        self.lbl_error.setObjectName("lbl_pin_error")
        self.lbl_error.setGeometry(24, 118, 432, 24)
        self.lbl_error.setFont(jetbrains_mono_font(size_px=14, weight=500))
        self.lbl_error.setStyleSheet(f"color: {COLORS.ALARM_CRITICAL}; background: transparent;")
        self.lbl_error.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.btn_cancel = ActionButton(
            "CANCEL",
            variant="default",
            object_name="btn_pin_cancel",
            parent=self,
        )
        self.btn_cancel.setFixedSize(196, 51)
        self.btn_cancel.move(28, 158)
        self.btn_cancel.setStyleSheet(
            f"#btn_pin_cancel {{"
            f" background-color: {COLORS.SETTINGS_PILL_BG};"
            f" color: {COLORS.TEXT_PRIMARY};"
            f" border: 1px solid #B5B5B5;"
            f" border-radius: {RADII.ACTION_BUTTON}px;"
            f" font-family: '{FONT_FAMILY}';"
            f" font-size: 20px;"
            f" font-weight: 300;"
            f"}}"
        )

        self.btn_unlock = ActionButton(
            "UNLOCK",
            variant="success",
            object_name="btn_pin_unlock",
            parent=self,
        )
        self.btn_unlock.setFixedSize(196, 51)
        self.btn_unlock.move(256, 158)

        self.btn_cancel.clicked.connect(self.cancelled.emit)
        self.btn_unlock.clicked.connect(self._on_submit)
        self.input_pin.returnPressed.connect(self._on_submit)

    def reset(self) -> None:
        self.input_pin.clear()
        self.input_pin.setStyleSheet(input_pill_qss(height_px=52, invalid=False))
        self.lbl_error.setText("")

    def show_error(self, message: str = "Incorrect PIN") -> None:
        self.input_pin.setStyleSheet(input_pill_qss(height_px=52, invalid=True))
        self.lbl_error.setText(message)
        self.input_pin.clear()

    def _on_submit(self) -> None:
        self.pin_submitted.emit(self.input_pin.text().strip())


class AddUserDialog(QFrame):
    """Touchscreen modal dialog for admin creation of operator/admin accounts."""

    cancelled = pyqtSignal()
    submitted = pyqtSignal(str, str, str, str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("add_user_dialog")
        self.setFixedSize(720, 360)
        self.setStyleSheet(
            modal_card_qss(
                radius=RADII.MODAL_CARD,
                background=COLORS.SURFACE_CARD,
                selector="#add_user_dialog",
            )
        )
        self._selected_role: str = "operator"

        self.lbl_title = QLabel("Add User Account", self)
        self.lbl_title.setObjectName("lbl_add_user_title")
        self.lbl_title.setGeometry(28, 16, 664, 34)
        self.lbl_title.setFont(jetbrains_mono_font(size_px=22, weight=600))
        self.lbl_title.setStyleSheet(f"color: {COLORS.TEXT_PRIMARY}; background: transparent;")

        self.input_username = QLineEdit(self)
        self.input_username.setObjectName("input_new_user_username")
        self.input_username.setGeometry(28, 60, 320, 52)
        self.input_username.setPlaceholderText("Username")
        self.input_username.setFont(font_from_token(TYPOGRAPHY.INPUT_TEXT))
        self.input_username.setStyleSheet(input_pill_qss(height_px=52, invalid=False))
        apply_input_placeholder_palette(self.input_username)

        self.input_full_name = QLineEdit(self)
        self.input_full_name.setObjectName("input_new_user_fullname")
        self.input_full_name.setGeometry(372, 60, 320, 52)
        self.input_full_name.setPlaceholderText("Full Name")
        self.input_full_name.setFont(font_from_token(TYPOGRAPHY.INPUT_TEXT))
        self.input_full_name.setStyleSheet(input_pill_qss(height_px=52, invalid=False))
        apply_input_placeholder_palette(self.input_full_name)

        self.input_password = QLineEdit(self)
        self.input_password.setObjectName("input_new_user_password")
        self.input_password.setGeometry(28, 128, 320, 52)
        self.input_password.setPlaceholderText("Password")
        self.input_password.setEchoMode(QLineEdit.EchoMode.Password)
        self.input_password.setFont(font_from_token(TYPOGRAPHY.INPUT_TEXT))
        self.input_password.setStyleSheet(input_pill_qss(height_px=52, invalid=False))
        apply_input_placeholder_palette(self.input_password)

        self.btn_role_operator = QPushButton("Role: Operator", self)
        self.btn_role_operator.setObjectName("btn_new_user_role_operator")
        self.btn_role_operator.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_role_operator.setGeometry(372, 128, 154, 52)
        self.btn_role_operator.setFont(jetbrains_mono_font(size_px=14, weight=500))

        self.btn_role_admin = QPushButton("Role: Admin", self)
        self.btn_role_admin.setObjectName("btn_new_user_role_admin")
        self.btn_role_admin.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_role_admin.setGeometry(538, 128, 154, 52)
        self.btn_role_admin.setFont(jetbrains_mono_font(size_px=14, weight=500))

        self.lbl_error = QLabel("", self)
        self.lbl_error.setObjectName("lbl_add_user_error")
        self.lbl_error.setGeometry(28, 194, 664, 34)
        self.lbl_error.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_error.setFont(jetbrains_mono_font(size_px=14, weight=500))
        self.lbl_error.setStyleSheet(f"color: {COLORS.ALARM_CRITICAL}; background: transparent;")
        self.lbl_error.hide()

        self.btn_cancel = ActionButton(
            "CANCEL",
            variant="danger",
            object_name="btn_add_user_cancel",
            parent=self,
        )
        self.btn_cancel.move(88, 282)

        self.btn_create = ActionButton(
            "CREATE",
            variant="success",
            object_name="btn_add_user_create",
            parent=self,
        )
        self.btn_create.move(420, 282)

        self.btn_role_operator.clicked.connect(lambda: self._set_role("operator"))
        self.btn_role_admin.clicked.connect(lambda: self._set_role("admin"))
        self.btn_cancel.clicked.connect(self.cancelled.emit)
        self.btn_create.clicked.connect(self._on_submit)
        self._set_role("operator")

    def _set_role(self, role: str) -> None:
        self._selected_role = role
        for r_val, btn in (
            ("operator", self.btn_role_operator),
            ("admin", self.btn_role_admin),
        ):
            selected = r_val == role
            border = (
                f"2px solid {COLORS.BRAND_BLUE}"
                if selected
                else "1px solid #B5B5B5"
            )
            bg = "#DCEAF6" if selected else COLORS.INPUT_BG
            btn.setStyleSheet(
                f"#{btn.objectName()} {{"
                f" background-color: {bg};"
                f" color: {COLORS.TEXT_PRIMARY};"
                f" border: {border};"
                f" border-radius: 26px;"
                f"}}"
            )

    def open_create(self) -> None:
        self.input_username.clear()
        self.input_full_name.clear()
        self.input_password.clear()
        self.lbl_error.setText("")
        self.lbl_error.hide()
        self._set_role("operator")

    def show_error(self, message: str) -> None:
        self.lbl_error.setText(message)
        self.lbl_error.show()

    def _on_submit(self) -> None:
        username = self.input_username.text().strip()
        full_name = self.input_full_name.text().strip()
        password = self.input_password.text()
        if not username or not full_name or not password:
            self.show_error("Username, full name, and password are required")
            return
        self.lbl_error.hide()
        self.submitted.emit(username, full_name, password, self._selected_role)

    def input_fields(self) -> tuple[QLineEdit, ...]:
        return (self.input_username, self.input_full_name, self.input_password)


def _parse_sweep_window(raw: object) -> float:
    txt = str(raw).strip().lower().rstrip("s")
    try:
        val = float(txt)
        return max(1.0, min(30.0, val))
    except ValueError:
        return 10.0


class SettingsCoordinator(QObject):
    """Translates SettingsPort updates and actions into live effects on MainWindow & ports."""

    _hw_tx_finished = pyqtSignal(bool, str, object)

    def __init__(
        self,
        *,
        window: MainWindow,
        settings_store: SettingsPort,
        system_control: SystemControlPort | None,
        alarm_audio: AlarmAudioPort | None,
        adapter_factory: Callable[..., VitalDataPort] | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._window = window
        self._store = settings_store
        self._sys = system_control
        self._audio = alarm_audio
        self._adapter_factory = adapter_factory
        self._hw_tx_finished.connect(self._on_hw_tx_finished)

        self._led_debounce_timer = QTimer(self)
        self._led_debounce_timer.setSingleShot(True)
        self._led_debounce_timer.setInterval(250)
        self._led_debounce_timer.timeout.connect(self._flush_led_current)

    def _on_hw_tx_finished(self, ok: bool, msg: str, on_done: object) -> None:
        if sip.isdeleted(self._window):
            return
        if callable(on_done):
            on_done(ok, msg)
        elif msg:
            self._window._show_toast(msg, level="success" if ok else "warning")

    def _dispatch_hw_tx(
        self,
        work_fn: Callable[[], tuple[bool, str]],
        *,
        on_done: Callable[[bool, str], None] | None = None,
    ) -> None:
        """Execute blocking UART TX commands off the Qt GUI thread."""

        def _worker() -> None:
            try:
                ok, msg = work_fn()
            except Exception as exc:
                ok, msg = False, f"UART command failed: {exc}"
            if not sip.isdeleted(self):
                try:
                    self._hw_tx_finished.emit(bool(ok), str(msg), on_done)
                except RuntimeError:
                    pass

        threading.Thread(
            target=_worker,
            name="vitalsense5-uart-tx",
            daemon=True,
        ).start()

    def _safe_get(self, key: str, default: Any) -> Any:
        try:
            return self._store.get_value(key)
        except Exception:
            return default

    def apply_all_initial(self) -> None:
        """Push all persisted settings onto widgets, audio, dimmer, and active vital adapter."""
        visual_on = bool(self._safe_get("alarms.visual_enabled", True))
        audio_on = bool(self._safe_get("alarms.audio_enabled", True))
        self._window.main_screen.set_visual_alarms_enabled(visual_on)
        if self._audio is not None:
            self._audio.set_enabled(audio_on)

        sweep_s = _parse_sweep_window(self._safe_get("waveform.sweep_window_s", "10s"))
        show_grid = bool(self._safe_get("waveform.show_grid", True))
        gain_mode = str(self._safe_get("waveform.gain_mode", "Auto"))
        self._window.main_screen.ppg_canvas.set_sweep_window(sweep_s)
        self._window.main_screen.ppg_canvas.set_show_grid(show_grid)
        self._window.main_screen.ppg_canvas.set_gain_mode(gain_mode)
        self._window.main_screen.set_prv_output(
            str(self._safe_get("display.prv_output", "RMSSD (ms)"))
        )

        brightness = int(round(float(self._safe_get("display.brightness_pct", 100))))
        self._apply_brightness(brightness, show_toast=False)

        low_batt = int(round(float(self._safe_get("power.low_battery_warn_pct", 20))))
        self._apply_low_battery_threshold(low_batt)
        crit_batt = int(round(float(self._safe_get("power.critical_shutdown_pct", 10))))
        self._window.set_battery_safety_thresholds(
            low_warn_pct=low_batt,
            critical_shutdown_pct=crit_batt,
        )

        hud_on = bool(self._safe_get("diag.hud_overlay_enabled", False))
        self._window.main_screen.set_debug_hud_enabled(hud_on)

        self._window.reconfigure_cloud_sync(
            enabled=bool(self._safe_get("cloud_sync_enabled", False)),
            server_url=str(self._safe_get("cloud_server_url", "http://127.0.0.1:8000")),
            device_id=str(self._safe_get("device_id", "rpi5-main")),
            api_key=str(self._safe_get("cloud_device_api_key", "")),
        )
        if hasattr(self._window, "reconfigure_cloud_stream"):
            self._window.reconfigure_cloud_stream(
                enabled=bool(self._safe_get("cloud_live_stream_enabled", False)),
                server_url=str(self._safe_get("cloud_server_url", "http://127.0.0.1:8000")),
                device_id=str(self._safe_get("device_id", "rpi5-main")),
                api_key=str(self._safe_get("cloud_device_api_key", "")),
            )

        self.refresh_serial_port_options()
        self.apply_to_active_vital_port()

    def refresh_serial_port_options(self) -> None:
        ports: list[str] = []
        if self._sys is not None:
            try:
                ports = list(self._sys.list_serial_ports())
            except Exception:
                ports = []
        if not ports:
            ports = ["/dev/ttyAMA0", "/dev/ttyUSB0", "COM3"]
        cur_port = str(self._safe_get("source.serial_port", "/dev/ttyAMA0"))
        if cur_port and cur_port not in ports:
            ports.insert(0, cur_port)
        if SettingsScreen._CUSTOM_SENTINEL not in ports:
            ports.append(SettingsScreen._CUSTOM_SENTINEL)
        self._window.settings_screen.set_dynamic_options("source.serial_port", ports)

    def apply_to_active_vital_port(self) -> None:
        self.apply_to_vital_port(self._window.vital_port)

    def apply_to_vital_port(self, vp: VitalDataPort) -> None:

        try:
            thresholds = thresholds_from_settings(self._store)
            if hasattr(vp, "set_alarm_thresholds"):
                vp.set_alarm_thresholds(thresholds)  # type: ignore[attr-defined]
        except Exception:
            pass

        if hasattr(vp, "reconfigure_pipeline"):
            try:
                vp.reconfigure_pipeline(  # type: ignore[attr-defined]
                    inference_interval_s=float(self._safe_get("pipeline.inference_interval_s", 5)),
                    ppg_channel=str(self._safe_get("pipeline.ppg_channel", "Filtered IR")),
                    sqi_gate_enabled=bool(self._safe_get("pipeline.sqi_gate_enabled", True)),
                    heartbeat_timeout_s=float(self._safe_get("pipeline.heartbeat_timeout_s", 2.0)),
                    bp_algorithm=str(self._safe_get("pipeline.bp_algorithm", "blend")),
                )
            except Exception:
                pass

        if hasattr(vp, "configure_hardware_sync"):
            try:
                vp.configure_hardware_sync(  # type: ignore[attr-defined]
                    sensor_mode=str(self._safe_get("sensor.mode", "Auto")),
                    led_red_pa=int(round(float(self._safe_get("hw.led_red_pa", 36)))),
                    led_ir_pa=int(round(float(self._safe_get("hw.led_ir_pa", 36)))),
                    ir_threshold=int(round(float(self._safe_get("hw.ir_finger_threshold", 20000)))),
                )
            except Exception:
                pass

        if isinstance(vp, SimulationControlPort):
            try:
                profile = str(self._safe_get("source.mock_profile", "normal"))
                vp.set_simulation_profile(profile)
            except Exception:
                pass

    def handle_setting_changed(self, key: str, value: object) -> None:
        vp = self._window.vital_port

        if key == "sensor.mode":
            if isinstance(vp, HardwareCommandPort):
                mode_val = str(value)
                self._dispatch_hw_tx(lambda port=vp, m=mode_val: port.send_sensor_mode(m))
            else:
                self._window._show_toast(f"Sensor mode: {value}", level="info")
            return

        if key == "alarms.visual_enabled":
            self._window.main_screen.set_visual_alarms_enabled(bool(value))
            return

        if key == "alarms.audio_enabled":
            if self._audio is not None:
                self._audio.set_enabled(bool(value))
            return

        if key in (
            "alarms.profile",
            "alarms.spo2_critical_low",
            "alarms.bp_sys_high",
            "alarms.rr_high",
        ):
            try:
                thresholds = thresholds_from_settings(self._store)
                if hasattr(vp, "set_alarm_thresholds"):
                    vp.set_alarm_thresholds(thresholds)  # type: ignore[attr-defined]
            except Exception:
                pass
            return

        if key == "waveform.sweep_window_s":
            self._window.main_screen.ppg_canvas.set_sweep_window(_parse_sweep_window(value))
            return

        if key == "waveform.show_grid":
            self._window.main_screen.ppg_canvas.set_show_grid(bool(value))
            return

        if key == "waveform.gain_mode":
            self._window.main_screen.ppg_canvas.set_gain_mode(str(value))
            return

        if key == "display.prv_output":
            self._window.main_screen.set_prv_output(str(value))
            return

        if key == "cloud_sync_enabled":
            self._window.reconfigure_cloud_sync(enabled=bool(value))
            return

        if key == "cloud_live_stream_enabled":
            if hasattr(self._window, "reconfigure_cloud_stream"):
                self._window.reconfigure_cloud_stream(enabled=bool(value))
            return

        if key == "cloud_server_url":
            self._window.reconfigure_cloud_sync(server_url=str(value))
            if hasattr(self._window, "reconfigure_cloud_stream"):
                self._window.reconfigure_cloud_stream(server_url=str(value))
            return

        if key == "device_id":
            self._window.reconfigure_cloud_sync(device_id=str(value))
            if hasattr(self._window, "reconfigure_cloud_stream"):
                self._window.reconfigure_cloud_stream(device_id=str(value))
            return

        if key == "cloud_device_api_key":
            self._window.reconfigure_cloud_sync(api_key=str(value))
            if hasattr(self._window, "reconfigure_cloud_stream"):
                self._window.reconfigure_cloud_stream(api_key=str(value))
            return

        if key == "display.brightness_pct":
            self._apply_brightness(int(round(float(value))), show_toast=False)  # type: ignore[arg-type]
            return

        if key == "power.low_battery_warn_pct":
            val = int(round(float(value)))  # type: ignore[arg-type]
            self._apply_low_battery_threshold(val)
            self._window.set_battery_safety_thresholds(low_warn_pct=val)
            return

        if key == "power.critical_shutdown_pct":
            val = int(round(float(value)))  # type: ignore[arg-type]
            self._window.set_battery_safety_thresholds(critical_shutdown_pct=val)
            return

        if key in ("hw.led_red_pa", "hw.led_ir_pa"):
            self._led_debounce_timer.start()
            return

        if key == "hw.ir_finger_threshold":
            if isinstance(vp, HardwareCommandPort):
                thresh = int(round(float(value)))  # type: ignore[arg-type]
                self._dispatch_hw_tx(lambda port=vp, t=thresh: port.send_ir_threshold(t))
            return

        if key == "source.adapter_mode":
            self._hotswap_vital_adapter()
            return

        if key in ("source.serial_port", "source.baudrate"):
            if str(self._safe_get("source.adapter_mode", "")) == "Serial (ESP32)":
                self._hotswap_vital_adapter()
            else:
                label = "Serial port" if key == "source.serial_port" else "Baud rate"
                self._window._show_toast(f"{label} saved: {value}", level="info")
            return

        if key == "source.mock_profile":
            if isinstance(vp, SimulationControlPort):
                try:
                    vp.set_simulation_profile(str(value))
                    self._window._show_toast(f"Mock profile: {value}", level="info")
                except Exception as exc:
                    self._window._show_toast(str(exc), level="error")
            return

        if key in (
            "pipeline.inference_interval_s",
            "pipeline.ppg_channel",
            "pipeline.sqi_gate_enabled",
            "pipeline.heartbeat_timeout_s",
            "pipeline.bp_algorithm",
        ):
            self.apply_to_active_vital_port()
            return

        if key == "diag.hud_overlay_enabled":
            self._window.main_screen.set_debug_hud_enabled(bool(value))
            self._window.refresh_diagnostics_now()
            return

        if key == "dev.kiosk_mode":
            self._window.set_kiosk_mode(bool(value))
            return

        if key == "dev.pin_enabled":
            state = "enabled" if bool(value) else "disabled"
            self._window._show_toast(f"Developer PIN {state}", level="info")
            return

        if key == "dev.pin_code":
            self._window._show_toast("Developer PIN updated", level="success")
            return

    def execute_action(self, key: str) -> None:
        vp = self._window.vital_port

        if key == "power.reboot":
            if self._sys is not None:
                ok, msg = self._sys.reboot_device()
                self._window._show_toast(msg, level="info" if ok else "error")
            return

        if key == "power.shutdown":
            if self._sys is not None:
                ok, msg = self._sys.shutdown_device()
                self._window._show_toast(msg, level="info" if ok else "error")
            return

        if key == "hw.reset_sensor":
            if isinstance(vp, HardwareCommandPort):
                self._window.main_screen.ppg_canvas.clear_waveform()
                self._dispatch_hw_tx(lambda port=vp: port.send_reset_sensor())
            else:
                self._window.main_screen.ppg_canvas.clear_waveform()
                self._window._show_toast("Sensor buffers cleared (Mock)", level="info")
            return

        if key == "hw.get_status":
            if isinstance(vp, HardwareCommandPort):
                def _after_status(ok: bool, msg: str) -> None:
                    self._window._show_toast(msg, level="success" if ok else "warning")
                    self._window.refresh_diagnostics_now()

                self._dispatch_hw_tx(
                    lambda port=vp: port.request_status(),
                    on_done=_after_status,
                )
            else:
                self._window._show_toast("Telemetry refreshed (Mock)", level="info")
                self._window.refresh_diagnostics_now()
            return

        if key == "hw.flash_esp32":
            if self._sys is None:
                return
            self._window._show_toast("Flashing ESP32-S3 via USB...", level="info")
            try:
                vp.stop()
            except Exception:
                pass

            def _after_flash(ok: bool, msg: str) -> None:
                try:
                    vp.start()
                except Exception:
                    pass
                self._window._show_toast(msg, level="success" if ok else "error")

            self._dispatch_hw_tx(
                lambda sys_ctrl=self._sys: sys_ctrl.flash_esp32_firmware(),
                on_done=_after_flash,
            )
            return

        if key == "hw.update_and_flash_esp32":
            if self._sys is None:
                return
            self._window._show_toast("Updating app & flashing ESP32-S3...", level="info")
            try:
                vp.stop()
            except Exception:
                pass

            def _after_update_and_flash(ok: bool, msg: str) -> None:
                if ok:
                    self._window._show_toast(msg, level="success")
                    self._sys.restart_application()  # type: ignore[union-attr]
                else:
                    try:
                        vp.start()
                    except Exception:
                        pass
                    self._window._show_toast(msg, level="error")

            self._dispatch_hw_tx(
                lambda sys_ctrl=self._sys: sys_ctrl.update_app_and_flash_esp32(),
                on_done=_after_update_and_flash,
            )
            return

        if key == "diag.endurance_toggle":
            self._window.toggle_endurance_test()
            return

        if key == "dev.lock_now":
            self._window.lock_developer_mode()
            return

        if key == "dev.restart_app":
            try:
                vp.stop()
            except Exception:
                pass
            if self._sys is not None:
                ok, msg = self._sys.restart_application()
                self._window._show_toast(msg, level="info" if ok else "error")
            return

        if key == "dev.exit_to_desktop":
            if self._sys is not None:
                ok, msg = self._sys.exit_application()
                self._window._show_toast(msg, level="info" if ok else "error")
                if ok and not hasattr(self._sys, "actions_triggered"):
                    self._window.close()
            else:
                self._window.close()
            return

        if key == "dev.factory_reset":
            self._store.reset_defaults()
            self._window._sync_launch_settings(kiosk=self._window._kiosk)
            self.apply_all_initial()
            self._window.settings_screen.reload_current_category()
            if isinstance(vp, HardwareCommandPort):
                mode_val = str(self._safe_get("sensor.mode", "Auto"))
                red_val = int(round(float(self._safe_get("hw.led_red_pa", 36))))
                ir_val = int(round(float(self._safe_get("hw.led_ir_pa", 36))))
                thresh_val = int(round(float(self._safe_get("hw.ir_finger_threshold", 20000))))

                def _sync_factory_hw(
                    port: HardwareCommandPort = vp,
                    m: str = mode_val,
                    r: int = red_val,
                    ir: int = ir_val,
                    t: int = thresh_val,
                ) -> tuple[bool, str]:
                    port.send_sensor_mode(m)
                    port.send_led_current(r, ir)
                    port.send_ir_threshold(t)
                    return True, ""

                self._dispatch_hw_tx(_sync_factory_hw)
            self._window._show_toast("Factory defaults restored", level="success")
            return

    def _flush_led_current(self) -> None:
        vp = self._window.vital_port
        if isinstance(vp, HardwareCommandPort):
            red = int(round(float(self._safe_get("hw.led_red_pa", 36))))
            ir = int(round(float(self._safe_get("hw.led_ir_pa", 36))))
            self._dispatch_hw_tx(lambda port=vp, r=red, i=ir: port.send_led_current(r, i))

    def _apply_brightness(self, percent: int, *, show_toast: bool = False) -> None:
        pct = max(20, min(100, int(percent)))
        hw_ok = False
        msg = f"Screen brightness set to {pct}%"
        if self._sys is not None:
            hw_ok, msg = self._sys.set_brightness(pct)
        if hw_ok:
            self._window.set_software_dimmer_percent(100)
        else:
            self._window.set_software_dimmer_percent(pct)
        if show_toast:
            self._window._show_toast(msg, level="info")

    def _apply_low_battery_threshold(self, percent: int) -> None:
        self._window.main_screen.header_bar.set_low_battery_warn_pct(percent)
        self._window.patient_screen.header_bar.set_low_battery_warn_pct(percent)
        self._window.settings_screen.header_bar.set_low_battery_warn_pct(percent)

    def _hotswap_vital_adapter(self) -> None:
        if self._adapter_factory is None:
            self._window._show_toast("Adapter switching not configured", level="warning")
            return
        mode = str(self._safe_get("source.adapter_mode", "Mock Simulator"))
        port = str(self._safe_get("source.serial_port", "/dev/ttyAMA0"))
        try:
            baud = int(str(self._safe_get("source.baudrate", "460800")))
        except ValueError:
            baud = 460800
        mock_profile = str(self._safe_get("source.mock_profile", "normal"))

        try:
            new_adapter = self._adapter_factory(
                mode=mode,
                serial_port=port,
                baudrate=baud,
                mock_profile=mock_profile,
            )
        except Exception as exc:
            self._window._show_toast(f"Source switch failed: {exc}", level="error")
            return

        # Apply thresholds, pipeline knobs, and on-connect hardware sync config
        # BEFORE replace_vital_port() calls new_adapter.start() to avoid sync race.
        self.apply_to_vital_port(new_adapter)
        self._window.replace_vital_port(new_adapter)
        self._window._show_toast(f"Data source: {mode}", level="success")

    @staticmethod
    def format_diagnostics(
        snap: DiagnosticsSnapshot,
        ui_fps: float,
        *,
        endurance_status: str = "Idle",
        endurance_last_run: str = "None",
    ) -> dict[str, str]:
        buf_pct = (
            int(round((snap.ir_buffer_len / snap.ir_buffer_capacity) * 100.0))
            if snap.ir_buffer_capacity > 0
            else 0
        )
        link_txt = (
            f"Port: {snap.uart_port or '--'} @ {snap.baudrate} | "
            f"Uptime: {snap.esp32_uptime_s}s | Q-Drops: {snap.queue_drops} | "
            f"UART-Drops: {snap.uart_packet_drops} | Last: {snap.last_ack_summary}"
        )
        sensors_txt = (
            f"Active: {snap.active_source} | Clip: {int(snap.clip_present)} | "
            f"OnBoard: {int(snap.onboard_present)} | Finger: {int(snap.finger_detected)} | "
            f"Red: {snap.raw_red}  IR: {snap.raw_ir}"
        )
        if snap.i2c0_errors or snap.i2c1_errors or snap.i2c0_recoveries or snap.i2c1_recoveries or snap.fifo_overflows or snap.brownout_resets:
            sensors_txt += (
                f" | I2C err:{snap.i2c0_errors}/{snap.i2c1_errors}"
                f" rec:{snap.i2c0_recoveries}/{snap.i2c1_recoveries}"
                f" ovf:{snap.fifo_overflows} brn:{snap.brownout_resets}"
            )
        chg_txt = "Charging" if snap.is_charging else "Discharging"
        ina_txt = ""
        if snap.ina219_ok is not None:
            ina_txt = " | INA219: OK" if snap.ina219_ok else " | INA219: FAULT"
        power_txt = (
            f"{snap.battery_voltage_v:.2f} V | {snap.battery_current_ma:.0f} mA | "
            f"SoC: {snap.battery_percent}% ({chg_txt}){ina_txt}"
        )
        pipe_txt = (
            f"IR Buffer: {snap.ir_buffer_len}/{snap.ir_buffer_capacity} ({buf_pct}%) | "
            f"SQI: {snap.sqi_status} ({snap.sqi_score:.2f}) | "
            f"Inf: {snap.last_inference_ms:.1f} ms | UI: {ui_fps:.1f} FPS"
        )
        return {
            "diag.esp32_link": link_txt,
            "diag.sensors": sensors_txt,
            "diag.power": power_txt,
            "diag.pipeline": pipe_txt,
            "diag.endurance_status": endurance_status,
            "diag.endurance_last_run": endurance_last_run,
        }


__all__ = [
    "AddUserDialog",
    "ConfirmActionDialog",
    "DeveloperPinDialog",
    "SettingsCoordinator",
    "SettingsScreen",
]
