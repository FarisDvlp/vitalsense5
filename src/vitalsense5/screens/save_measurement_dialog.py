"""Non-blocking modal dialog for saving or discarding a completed PPG recording."""

from __future__ import annotations

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import QFrame, QLabel, QLineEdit, QWidget

from vitalsense5.theme import (
    COLORS,
    LAYOUT,
    RADII,
    TYPOGRAPHY,
    apply_input_placeholder_palette,
    font_from_token,
    input_pill_qss,
    jetbrains_mono_font,
    modal_card_qss,
)
from vitalsense5.widgets import ActionButton


def _format_duration_hms(elapsed_s: float) -> str:
    total = max(0, int(round(elapsed_s)))
    hours = total // 3600
    mins = (total % 3600) // 60
    secs = total % 60
    return f"{hours:02d}:{mins:02d}:{secs:02d}"


class SaveMeasurementDialog(QFrame):
    """Touchscreen modal shown after stopping RECORDING... to add notes and SAVE or DISCARD."""

    discarded = pyqtSignal()
    saved = pyqtSignal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("save_measurement_dialog")
        self.setFixedSize(760, 300)
        self.setStyleSheet(
            modal_card_qss(
                radius=RADII.MODAL_CARD,
                background=COLORS.SURFACE_CARD,
                selector="#save_measurement_dialog",
            )
        )

        self.lbl_title = QLabel("Save Measurement", self)
        self.lbl_title.setObjectName("lbl_save_measurement_title")
        self.lbl_title.setGeometry(32, 22, 696, 36)
        self.lbl_title.setFont(jetbrains_mono_font(size_px=24, weight=600))
        self.lbl_title.setStyleSheet(
            f"color: {COLORS.TEXT_PRIMARY}; background: transparent;"
        )

        self.lbl_summary = QLabel("", self)
        self.lbl_summary.setObjectName("lbl_save_measurement_summary")
        self.lbl_summary.setGeometry(32, 64, 696, 28)
        self.lbl_summary.setFont(jetbrains_mono_font(size_px=16, weight=400))
        self.lbl_summary.setStyleSheet(
            f"color: {COLORS.TEXT_SECONDARY}; background: transparent;"
        )

        self.lbl_notes_caption = QLabel("Notes / Catatan (Opsional)", self)
        self.lbl_notes_caption.setObjectName("lbl_save_measurement_notes_caption")
        self.lbl_notes_caption.setGeometry(32, 106, 696, 24)
        self.lbl_notes_caption.setFont(jetbrains_mono_font(size_px=15, weight=500))
        self.lbl_notes_caption.setStyleSheet(
            f"color: {COLORS.TEXT_PRIMARY}; background: transparent;"
        )

        self.input_notes = QLineEdit(self)
        self.input_notes.setObjectName("input_measurement_notes")
        self.input_notes.setGeometry(32, 136, 696, 56)
        self.input_notes.setPlaceholderText(
            "Misal: pasien menggunakan cat kuku, tangan dingin, dll."
        )
        self.input_notes.setFont(font_from_token(TYPOGRAPHY.INPUT_TEXT))
        self.input_notes.setStyleSheet(input_pill_qss(height_px=56, invalid=False))
        apply_input_placeholder_palette(self.input_notes)

        self.btn_discard = ActionButton(
            "DISCARD",
            variant="danger",
            object_name="btn_measurement_discard",
            parent=self,
        )
        self.btn_discard.move(88, 222)

        self.btn_save = ActionButton(
            "SAVE",
            variant="success",
            object_name="btn_measurement_save",
            parent=self,
        )
        self.btn_save.move(460, 222)

        self.btn_discard.clicked.connect(self.discarded.emit)
        self.btn_save.clicked.connect(self._on_save)
        self.input_notes.returnPressed.connect(self._on_save)

    def open_for_recording(self, patient_name: str, elapsed_s: float) -> None:
        cleaned_name = (patient_name or "").strip() or "Active Patient"
        duration_text = _format_duration_hms(elapsed_s)
        self.lbl_summary.setText(f"Patient: {cleaned_name}  |  Duration: {duration_text}")
        self.input_notes.clear()

    def _on_save(self) -> None:
        self.saved.emit(self.input_notes.text().strip())

    def input_fields(self) -> tuple[QLineEdit, ...]:
        return (self.input_notes,)


__all__ = ["SaveMeasurementDialog"]
