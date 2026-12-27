"""Primary 1280x720 VitalSense5 monitoring screen."""

from __future__ import annotations

from datetime import datetime

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import QLabel, QWidget

from vitalsense5.contracts import (
    ConnectionState,
    DeviceStatus,
    DiagnosticsSnapshot,
    PatientRecord,
    SensorState,
    VitalSnapshot,
    WaveformBatch,
)
from vitalsense5.theme import COLORS, LAYOUT, TYPOGRAPHY, font_from_token, jetbrains_mono_font
from vitalsense5.widgets import (
    ActionButton,
    BPColumnWidget,
    PPGCanvasWidget,
    StatusHeaderBar,
    VitalColumnWidget,
)


def _format_source_text(status: DeviceStatus) -> str:
    if (
        status.uart_state != ConnectionState.CONNECTED
        or status.esp32_state != ConnectionState.CONNECTED
    ):
        return "Source: --"
    raw = (getattr(status, "sensor_source", "") or "").strip()
    key = raw.lower()
    if key in ("onboard", "on-board", "on_board"):
        return "Source: On-Board"
    if key in ("clip", "finger_clip", "finger-clip", "finger clip"):
        return "Source: Finger Clip"
    if key in ("none", ""):
        return "Source: None"
    return f"Source: {raw}"


def _format_finger_text(status: DeviceStatus) -> str:
    if (
        status.uart_state != ConnectionState.CONNECTED
        or status.esp32_state != ConnectionState.CONNECTED
    ):
        return "Finger: --"
    if status.sensor_state == SensorState.FINGER_OFF:
        return "Finger: Off"
    raw_source = (getattr(status, "sensor_source", "") or "").strip().lower()
    if raw_source in ("none", ""):
        return "Finger: --"
    return "Finger: On"


class MainScreen(QWidget):
    """Main patient vital-sign and live PPG waveform monitoring screen."""

    patient_requested = pyqtSignal()
    settings_requested = pyqtSignal()
    record_requested = pyqtSignal()
    cancel_recording_requested = pyqtSignal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("main_screen")
        self.setFixedSize(LAYOUT.WINDOW_WIDTH, LAYOUT.WINDOW_HEIGHT)
        self.setStyleSheet(
            f"#main_screen {{ background-color: {COLORS.SCREEN_BG}; border: none; }}"
        )

        # Header bar (0, 0, 1280, 124) with top-right gear button
        self.header_bar = StatusHeaderBar(
            show_connection_status=True,
            show_settings_button=True,
            title=None,
            parent=self,
        )
        self.header_bar.move(0, 0)
        self.btn_settings = self.header_bar.btn_settings

        # Five vital columns (y=133, h=185 -> bottom=318, clear of y=323 source/finger bar)
        self.vital_prv = VitalColumnWidget(
            vital_key="PRV",
            title="PRV",
            unit="ms",
            accent_color=COLORS.ACCENT_PRV,
            object_name="vital_prv",
            sublabel="RMSSD",
            show_bpm=False,
            width_px=178,
            height_px=185,
            parent=self,
        )
        self.vital_prv.move(80, 133)

        self.vital_rr = VitalColumnWidget(
            vital_key="RR",
            title="RR",
            unit="brpm",
            accent_color=COLORS.ACCENT_RR,
            object_name="vital_rr",
            width_px=218,
            height_px=185,
            parent=self,
        )
        self.vital_rr.move(266, 133)

        # width_px=174 keeps right edge at 496+174=670 < 674 (vital_spo2)
        self.vital_pi = VitalColumnWidget(
            vital_key="PI",
            title="PI",
            unit="%",
            accent_color=COLORS.ACCENT_PI,
            object_name="vital_pi",
            letter_spacing_px=-3.84,
            width_px=174,
            height_px=185,
            parent=self,
        )
        self.vital_pi.move(496, 133)

        self.vital_spo2 = VitalColumnWidget(
            vital_key="SpO2",
            title="SpO2",
            unit="%",
            accent_color=COLORS.ACCENT_SPO2,
            object_name="vital_spo2",
            width_px=184,
            height_px=185,
            parent=self,
        )
        self.vital_spo2.move(674, 133)

        self.vital_bp = BPColumnWidget(
            object_name="vital_bp",
            accent_color=COLORS.ACCENT_BP,
            width_px=348,
            height_px=185,
            parent=self,
        )
        self.vital_bp.move(866, 133)

        self._vital_columns = (
            self.vital_prv,
            self.vital_rr,
            self.vital_pi,
            self.vital_spo2,
            self.vital_bp,
        )

        # Source & Finger status labels above PPG canvas (y=323, h=21)
        self.lbl_source_status = QLabel("Source: On-Board", self)
        self.lbl_source_status.setObjectName("lbl_source_status")
        self.lbl_source_status.setGeometry(80, 323, 300, 21)
        self.lbl_source_status.setFont(font_from_token(TYPOGRAPHY.CONNECTION_STATUS))
        self.lbl_source_status.setStyleSheet(
            f"color: {COLORS.TEXT_PRIMARY}; background: transparent;"
        )
        self.lbl_source_status.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        )

        self.lbl_finger_status = QLabel("Finger: On", self)
        self.lbl_finger_status.setObjectName("lbl_finger_status")
        self.lbl_finger_status.setGeometry(1004, 323, 200, 21)
        self.lbl_finger_status.setFont(font_from_token(TYPOGRAPHY.CONNECTION_STATUS))
        self.lbl_finger_status.setStyleSheet(
            f"color: {COLORS.TEXT_PRIMARY}; background: transparent;"
        )
        self.lbl_finger_status.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )

        # Live PPG waveform canvas (80, 348, 1124, 250) — 10s @ 200Hz with 0.25s ICU sweep gap
        self.ppg_canvas = PPGCanvasWidget(
            sample_rate_hz=200.0,
            window_seconds=10.0,
            gap_seconds=0.25,
            parent=self,
        )
        self.ppg_canvas.move(LAYOUT.PPG_X, LAYOUT.PPG_Y)

        # Optional Developer Debug HUD overlay (non-interactive, hidden by default)
        self.lbl_debug_hud = QLabel("", self)
        self.lbl_debug_hud.setObjectName("lbl_debug_hud")
        self.lbl_debug_hud.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.lbl_debug_hud.setGeometry(LAYOUT.PPG_X + 10, LAYOUT.PPG_Y + 10, 1104, 26)
        self.lbl_debug_hud.setFont(jetbrains_mono_font(size_px=12, weight=500))
        self.lbl_debug_hud.setStyleSheet(
            "#lbl_debug_hud {"
            " background-color: rgba(15, 23, 42, 185);"
            " color: #F8FAFC;"
            " border-radius: 6px;"
            " padding: 0 8px;"
            "}"
        )
        self.lbl_debug_hud.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.lbl_debug_hud.hide()

        # Bottom action bar (y=628, 212x51)
        self.btn_patient = ActionButton(
            "PATIENT",
            variant="default",
            object_name="btn_patient",
            parent=self,
        )
        self.btn_patient.move(62, 628)

        self.btn_cancel = ActionButton(
            "CANCEL",
            variant="danger",
            object_name="btn_cancel",
            parent=self,
        )
        self.btn_cancel.move(293, 628)
        self.btn_cancel.hide()

        # Live recording session timer HH:mm:ss.SSS right-aligned at x=997, y=638
        self.lbl_recording_timer = QLabel("", self)
        self.lbl_recording_timer.setObjectName("lbl_recording_timer")
        self.lbl_recording_timer.setGeometry(777, 638, 220, 32)
        self.lbl_recording_timer.setFont(font_from_token(TYPOGRAPHY.RECORDING_TIMER))
        self.lbl_recording_timer.setStyleSheet(
            f"color: {COLORS.TIMER_TEXT}; background: transparent;"
        )
        self.lbl_recording_timer.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        self.lbl_recording_timer.hide()

        self.btn_record = ActionButton(
            "RECORD",
            variant="danger",
            object_name="btn_record",
            parent=self,
        )
        self.btn_record.move(1016, 628)

        self.btn_patient.clicked.connect(self.patient_requested.emit)
        self.header_bar.settings_requested.connect(self.settings_requested.emit)
        self.btn_cancel.clicked.connect(self.cancel_recording_requested.emit)
        self.btn_record.clicked.connect(self.record_requested.emit)

    def update_vitals(
        self,
        snapshot: VitalSnapshot,
        status: DeviceStatus | None = None,
    ) -> None:
        for col in self._vital_columns:
            col.update_from_snapshot(snapshot, status)

    def append_waveform(self, batch: WaveformBatch) -> None:
        self.ppg_canvas.append_batch(batch)

    def update_device_status(self, status: DeviceStatus) -> None:
        self.header_bar.update_device_status(status)
        self.ppg_canvas.update_device_status(status)
        self.lbl_source_status.setText(_format_source_text(status))
        self.lbl_finger_status.setText(_format_finger_text(status))

    def set_active_patient(self, patient: PatientRecord | None) -> None:
        self.header_bar.set_active_patient_name(
            patient.name if patient is not None else None
        )

    def set_recording_active(
        self,
        active: bool,
        elapsed_s: int | float = 0,
        *,
        elapsed_ms: int | None = None,
    ) -> None:
        flag = bool(active)
        self.btn_record.set_recording_active(flag, int(elapsed_s))
        self.btn_cancel.setVisible(flag)
        if flag:
            total_ms = (
                max(0, int(elapsed_ms))
                if elapsed_ms is not None
                else max(0, round(float(elapsed_s) * 1000))
            )
            millis = total_ms % 1000
            total_s = total_ms // 1000
            secs = total_s % 60
            total_m = total_s // 60
            mins = total_m % 60
            hours = total_m // 60
            self.lbl_recording_timer.setText(
                f"{hours:02d}:{mins:02d}:{secs:02d}.{millis:03d}"
            )
            self.lbl_recording_timer.show()
        else:
            self.lbl_recording_timer.setText("")
            self.lbl_recording_timer.hide()

    def set_visual_alarms_enabled(self, enabled: bool) -> None:
        for col in self._vital_columns:
            col.set_visual_alarms_enabled(enabled)

    def set_prv_output(self, mode: str) -> None:
        self.vital_prv.set_prv_output_mode(mode)

    def set_debug_hud_enabled(self, enabled: bool) -> None:
        self.lbl_debug_hud.setVisible(bool(enabled))
        if enabled:
            self.lbl_debug_hud.raise_()

    def update_debug_hud(
        self,
        diag: DiagnosticsSnapshot,
        *,
        endurance_text: str | None = None,
    ) -> None:
        if not self.lbl_debug_hud.isVisible():
            return
        ir_k = f"{diag.raw_ir / 1000.0:.1f}k" if diag.raw_ir >= 1000 else str(diag.raw_ir)
        text = (
            f"IR:{ir_k} | SQI:{diag.sqi_status} | Inf:{diag.last_inference_ms:.0f}ms "
            f"| Drop:{diag.queue_drops} | {diag.battery_voltage_v:.2f}V {diag.battery_current_ma:.0f}mA"
        )
        if endurance_text:
            text = f"{text} | {endurance_text}"
        self.lbl_debug_hud.setText(text)

    def refresh_clock(self, now: datetime | None = None) -> None:
        self.header_bar.refresh_clock(now)


__all__ = ["MainScreen"]
