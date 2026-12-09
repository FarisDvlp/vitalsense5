"""Touchscreen operator login screen for VitalSense5 (1280x720)."""

from __future__ import annotations

from PyQt6.QtCore import QRectF, Qt, pyqtSignal
from PyQt6.QtGui import QPainter, QPixmap
from PyQt6.QtSvg import QSvgRenderer
from PyQt6.QtWidgets import (
    QCheckBox,
    QFrame,
    QLabel,
    QLineEdit,
    QPushButton,
    QWidget,
)

from vitalsense5.theme import (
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
)
from vitalsense5.widgets import ActionButton


def _render_vs5_logo(width: int, height: int) -> QPixmap:
    renderer = QSvgRenderer(str(get_icon_path("vs5_logo.svg")))
    pm = QPixmap(width, height)
    pm.fill(Qt.GlobalColor.transparent)
    if renderer.isValid():
        painter = QPainter(pm)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        renderer.render(painter, QRectF(0, 0, width, height))
        painter.end()
    return pm


class LoginScreen(QWidget):
    """1280x720 touchscreen authentication screen (admin-provisioned accounts only)."""

    login_submitted = pyqtSignal(str, str, bool)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("login_screen")
        self.setFixedSize(LAYOUT.WINDOW_WIDTH, LAYOUT.WINDOW_HEIGHT)
        self.setStyleSheet(
            f"#login_screen {{ background-color: {COLORS.SCREEN_BG}; border: none; }}"
        )

        # Brand header (centered above login card)
        self.brand_panel = QWidget(self)
        self.brand_panel.setObjectName("login_brand_panel")
        self.brand_panel.setStyleSheet("background: transparent; border: none;")
        self.brand_panel.setGeometry(340, 74, 600, 110)

        self.lbl_logo = QLabel(self.brand_panel)
        self.lbl_logo.setObjectName("login_logo")
        self.lbl_logo.setPixmap(_render_vs5_logo(87, 92))
        self.lbl_logo.setGeometry(100, 9, 87, 92)
        self.lbl_logo.setStyleSheet("background: transparent; border: none;")

        self.lbl_brand_title = QLabel("VitalSense5", self.brand_panel)
        self.lbl_brand_title.setObjectName("login_brand_title")
        self.lbl_brand_title.setFont(font_from_token(TYPOGRAPHY.SCREEN_TITLE))
        self.lbl_brand_title.setGeometry(204, 18, 360, 42)
        self.lbl_brand_title.setStyleSheet(
            f"color: {COLORS.TEXT_PRIMARY}; background: transparent;"
        )

        self.lbl_brand_subtitle = QLabel("Clinical PPG Monitor", self.brand_panel)
        self.lbl_brand_subtitle.setObjectName("login_brand_subtitle")
        self.lbl_brand_subtitle.setFont(jetbrains_mono_font(size_px=18, weight=300))
        self.lbl_brand_subtitle.setGeometry(204, 60, 360, 30)
        self.lbl_brand_subtitle.setStyleSheet(
            f"color: {COLORS.TEXT_SECONDARY}; background: transparent;"
        )

        # Centered login card (560x360)
        self._card_w = 560
        self._card_h = 360
        self._card_x = (LAYOUT.WINDOW_WIDTH - self._card_w) // 2
        self._card_default_y = 216

        self.login_card = QFrame(self)
        self.login_card.setObjectName("login_card")
        self.login_card.setGeometry(
            self._card_x, self._card_default_y, self._card_w, self._card_h
        )
        self.login_card.setStyleSheet(
            modal_card_qss(
                radius=RADII.MODAL_CARD,
                background=COLORS.SURFACE_CARD,
                selector="#login_card",
            )
        )

        self.lbl_card_title = QLabel("Operator Sign In", self.login_card)
        self.lbl_card_title.setObjectName("lbl_login_title")
        self.lbl_card_title.setGeometry(32, 18, 496, 32)
        self.lbl_card_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_card_title.setFont(jetbrains_mono_font(size_px=22, weight=600))
        self.lbl_card_title.setStyleSheet(
            f"color: {COLORS.TEXT_PRIMARY}; background: transparent;"
        )

        self.input_username = QLineEdit(self.login_card)
        self.input_username.setObjectName("input_login_username")
        self.input_username.setGeometry(32, 62, 496, 54)
        self.input_username.setPlaceholderText("Username")
        self.input_username.setFont(font_from_token(TYPOGRAPHY.INPUT_TEXT))
        self.input_username.setStyleSheet(input_pill_qss(height_px=54, invalid=False))
        apply_input_placeholder_palette(self.input_username)

        self.input_password = QLineEdit(self.login_card)
        self.input_password.setObjectName("input_login_password")
        self.input_password.setGeometry(32, 130, 412, 54)
        self.input_password.setPlaceholderText("Password")
        self.input_password.setEchoMode(QLineEdit.EchoMode.Password)
        self.input_password.setFont(font_from_token(TYPOGRAPHY.INPUT_TEXT))
        self.input_password.setStyleSheet(input_pill_qss(height_px=54, invalid=False))
        apply_input_placeholder_palette(self.input_password)

        self.btn_toggle_password = QPushButton("SHOW", self.login_card)
        self.btn_toggle_password.setObjectName("btn_toggle_login_password")
        self.btn_toggle_password.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_toggle_password.setCheckable(True)
        self.btn_toggle_password.setGeometry(454, 130, 74, 54)
        self.btn_toggle_password.setFont(jetbrains_mono_font(size_px=14, weight=600))
        self.btn_toggle_password.setStyleSheet(
            f"#btn_toggle_login_password {{"
            f" background-color: {COLORS.INPUT_BG};"
            f" color: {COLORS.TEXT_PRIMARY};"
            f" border-radius: 27px;"
            f" border: none;"
            f" font-family: '{FONT_FAMILY}';"
            f"}}"
            f"#btn_toggle_login_password:checked {{"
            f" background-color: {COLORS.BTN_PRESSED_BG};"
            f" color: {COLORS.BTN_PRESSED_TEXT};"
            f"}}"
        )

        self.chk_remember_me = QCheckBox("Remember Me", self.login_card)
        self.chk_remember_me.setObjectName("chk_remember_me")
        self.chk_remember_me.setChecked(True)
        self.chk_remember_me.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.chk_remember_me.setGeometry(36, 194, 240, 44)
        self.chk_remember_me.setFont(jetbrains_mono_font(size_px=16, weight=400))
        self.chk_remember_me.setStyleSheet(
            f"QCheckBox {{"
            f" background: transparent;"
            f" color: {COLORS.TEXT_PRIMARY};"
            f" spacing: 10px;"
            f"}}"
            f"QCheckBox::indicator {{"
            f" width: 22px;"
            f" height: 22px;"
            f" border-radius: 5px;"
            f" border: 2px solid {COLORS.TEXT_SECONDARY};"
            f" background-color: {COLORS.INPUT_BG};"
            f"}}"
            f"QCheckBox::indicator:checked {{"
            f" background-color: {COLORS.BRAND_BLUE};"
            f" border-color: {COLORS.BRAND_BLUE};"
            f"}}"
        )

        self.lbl_login_error = QLabel("", self.login_card)
        self.lbl_login_error.setObjectName("lbl_login_error")
        self.lbl_login_error.setGeometry(32, 238, 496, 36)
        self.lbl_login_error.setWordWrap(True)
        self.lbl_login_error.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_login_error.setFont(jetbrains_mono_font(size_px=14, weight=500))
        self.lbl_login_error.setStyleSheet("color: #B00020; background: transparent;")
        self.lbl_login_error.hide()

        self.btn_login = ActionButton(
            "LOGIN",
            variant="success",
            object_name="btn_login",
            parent=self.login_card,
        )
        self.btn_login.move((self._card_w - LAYOUT.ACTION_BTN_WIDTH) // 2, 286)

        self.btn_toggle_password.toggled.connect(self._on_toggle_password)
        self.btn_login.clicked.connect(self._on_submit)
        self.input_username.returnPressed.connect(self.input_password.setFocus)
        self.input_password.returnPressed.connect(self._on_submit)
        self.input_username.textChanged.connect(lambda _t: self.clear_error())
        self.input_password.textChanged.connect(lambda _t: self.clear_error())

    def _on_toggle_password(self, checked: bool) -> None:
        if checked:
            self.input_password.setEchoMode(QLineEdit.EchoMode.Normal)
            self.btn_toggle_password.setText("HIDE")
        else:
            self.input_password.setEchoMode(QLineEdit.EchoMode.Password)
            self.btn_toggle_password.setText("SHOW")

    def _on_submit(self) -> None:
        username = self.input_username.text().strip()
        password = self.input_password.text()
        if not username:
            self.show_error("Username is required")
            return
        if not password:
            self.show_error("Password is required")
            return
        self.clear_error()
        self.login_submitted.emit(username, password, self.chk_remember_me.isChecked())

    def show_error(self, message: str) -> None:
        self.lbl_login_error.setText(message)
        self.lbl_login_error.show()

    def clear_error(self) -> None:
        self.lbl_login_error.setText("")
        self.lbl_login_error.hide()

    def reset(self) -> None:
        self.input_username.clear()
        self.input_password.clear()
        self.btn_toggle_password.setChecked(False)
        self.chk_remember_me.setChecked(True)
        self.clear_error()
        self.set_keyboard_avoidance(False)

    def set_keyboard_avoidance(self, active: bool, keyboard_height: int = 280) -> None:
        if active:
            avail_h = max(360, LAYOUT.WINDOW_HEIGHT - keyboard_height)
            target_y = max(12, (avail_h - self._card_h) // 2)
            self.brand_panel.setVisible(target_y >= 110)
            self.login_card.move(self._card_x, target_y)
        else:
            self.brand_panel.setVisible(True)
            self.login_card.move(self._card_x, self._card_default_y)

    def input_fields(self) -> tuple[QLineEdit, ...]:
        return (self.input_username, self.input_password)


__all__ = ["LoginScreen"]
