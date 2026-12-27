"""Unit tests for LoginScreen, Settings Account/Admin panel, header gear, and recording notes dialog."""

from __future__ import annotations

from pathlib import Path

from PyQt6.QtCore import Qt
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QPushButton
import pytest

from vitalsense5.adapters import InMemorySettingsStore, MockVitalDataAdapter
from vitalsense5.contracts import Gender
from vitalsense5.main import create_app
from vitalsense5.storage import (
    SQLiteAuthStore,
    SQLiteDatabase,
    SQLitePatientStore,
    SQLiteSessionCommandHandler,
)


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    assert isinstance(app, QApplication)
    return app


@pytest.fixture(autouse=True)
def _restore_qapp_stylesheet(qapp: QApplication):
    prev_qss = qapp.styleSheet()
    try:
        yield
    finally:
        qapp.setStyleSheet(prev_qss)


def _make_sqlite_app(db_file: Path):
    db = SQLiteDatabase(db_file)
    auth = SQLiteAuthStore(db)
    patients = SQLitePatientStore(db)
    cmd = SQLiteSessionCommandHandler(
        db,
        device_id="rpi5-ui-test",
        patient_store=patients,
        auth_store=auth,
    )
    win = create_app(
        db=db,
        auth_store=auth,
        patient_store=patients,
        settings_store=InMemorySettingsStore(),
        command_handler=cmd,
        vital_port=MockVitalDataAdapter(),
        dev_mode=True,
        kiosk=False,
        tick_ms=100,
    )
    return db, auth, patients, cmd, win


def test_login_remember_me_and_logout_flow(qapp: QApplication, tmp_path: Path) -> None:
    db_file = tmp_path / "login_ui.db"
    db1, auth1, _pat1, _cmd1, win1 = _make_sqlite_app(db_file)
    try:
        win1.show()
        QApplication.processEvents()

        # Starts on LoginScreen when no session is active
        assert win1.screen_stack.currentWidget() is win1.login_screen
        assert win1.login_screen.chk_remember_me.isChecked() is True
        # No public Register button on LoginScreen
        assert not any(
            "register" in b.text().lower()
            for b in win1.login_screen.findChildren(QPushButton)
        )

        # Wrong password displays error and stays on LoginScreen
        win1.login_screen.input_username.setText("admin")
        win1.login_screen.input_password.setText("wrong")
        QTest.mouseClick(win1.login_screen.btn_login, Qt.MouseButton.LeftButton)
        QApplication.processEvents()
        assert win1.screen_stack.currentWidget() is win1.login_screen
        assert win1.login_screen.lbl_login_error.isVisible()

        # Valid login redirects to MainScreen
        win1.login_screen.input_password.setText("admin1234")
        QTest.mouseClick(win1.login_screen.btn_login, Qt.MouseButton.LeftButton)
        QApplication.processEvents()
        assert win1.screen_stack.currentWidget() is win1.main_screen
        assert auth1.current_session() is not None
    finally:
        win1.close()
        db1.flush_and_close()

    # Reopening app restores persistent session directly to MainScreen
    db2, auth2, _pat2, _cmd2, win2 = _make_sqlite_app(db_file)
    try:
        win2.show()
        QApplication.processEvents()
        assert win2.screen_stack.currentWidget() is win2.main_screen
        assert auth2.current_session() is not None

        # Click header gear icon (positioned in top-right corner) to open SettingsScreen, then Logout
        gear = win2.main_screen.header_bar.btn_settings
        assert gear.isVisible()
        assert gear.y() <= 16
        assert gear.x() > win2.main_screen.header_bar.battery_icon.x()
        QTest.mouseClick(gear, Qt.MouseButton.LeftButton)
        QApplication.processEvents()
        assert win2.screen_stack.currentWidget() is win2.settings_screen
        assert not win2.settings_screen.header_bar.btn_settings.isVisible()

        win2.settings_screen.select_category("user.account")
        QApplication.processEvents()
        btn_logout = win2.settings_screen.findChild(QPushButton, "btn_settings_logout")
        assert btn_logout is not None
        QTest.mouseClick(btn_logout, Qt.MouseButton.LeftButton)
        QApplication.processEvents()

        assert win2.screen_stack.currentWidget() is win2.login_screen
        assert auth2.current_session() is None
        assert auth2.restore_session() is None
    finally:
        win2.close()
        db2.flush_and_close()


def test_settings_admin_vs_operator_user_management(qapp: QApplication, tmp_path: Path) -> None:
    db_file = tmp_path / "rbac_ui.db"
    db, auth, _pat, _cmd, win = _make_sqlite_app(db_file)
    try:
        win.show()
        QApplication.processEvents()

        # Login as Admin
        win.login_screen.input_username.setText("admin")
        win.login_screen.input_password.setText("admin1234")
        QTest.mouseClick(win.login_screen.btn_login, Qt.MouseButton.LeftButton)
        QApplication.processEvents()

        # Open Settings -> Account
        QTest.mouseClick(win.main_screen.btn_settings, Qt.MouseButton.LeftButton)
        QApplication.processEvents()
        win.settings_screen.select_category("user.account")
        QApplication.processEvents()

        # Admin sees User Management and can add an operator via AddUserDialog
        assert win.settings_screen.findChild(QPushButton, "btn_settings_add_user") is not None
        btn_self_toggle = win.settings_screen.findChild(QPushButton, "btn_toggle_user_admin")
        assert btn_self_toggle is not None and not btn_self_toggle.isEnabled()

        QTest.mouseClick(
            win.settings_screen.findChild(QPushButton, "btn_settings_add_user"),
            Qt.MouseButton.LeftButton,
        )
        QApplication.processEvents()
        assert win.add_user_dialog.isVisible()

        win.add_user_dialog.input_username.setText("op_budi")
        win.add_user_dialog.input_full_name.setText("Budi Operator")
        win.add_user_dialog.input_password.setText("op1234")
        QTest.mouseClick(win.add_user_dialog.btn_create, Qt.MouseButton.LeftButton)
        QApplication.processEvents()

        assert not win.add_user_dialog.isVisible()
        assert any(u.username == "op_budi" for u in auth.list_users())

        # Admin can deactivate/reactivate operator, then logout
        btn_op_toggle = win.settings_screen.findChild(QPushButton, "btn_toggle_user_op_budi")
        assert btn_op_toggle is not None and btn_op_toggle.isEnabled()
        QTest.mouseClick(btn_op_toggle, Qt.MouseButton.LeftButton)
        QApplication.processEvents()
        assert any(u.username == "op_budi" and not u.is_active for u in auth.list_users())
        QTest.mouseClick(
            win.settings_screen.findChild(QPushButton, "btn_toggle_user_op_budi"),
            Qt.MouseButton.LeftButton,
        )
        QApplication.processEvents()
        assert any(u.username == "op_budi" and u.is_active for u in auth.list_users())

        QTest.mouseClick(
            win.settings_screen.findChild(QPushButton, "btn_settings_logout"),
            Qt.MouseButton.LeftButton,
        )
        QApplication.processEvents()

        # Login as operator -> User Management section must be hidden
        win.login_screen.input_username.setText("op_budi")
        win.login_screen.input_password.setText("op1234")
        QTest.mouseClick(win.login_screen.btn_login, Qt.MouseButton.LeftButton)
        QApplication.processEvents()

        QTest.mouseClick(win.main_screen.btn_settings, Qt.MouseButton.LeftButton)
        QApplication.processEvents()
        win.settings_screen.select_category("user.account")
        QApplication.processEvents()

        assert win.settings_screen.findChild(QPushButton, "btn_settings_logout") is not None
        assert win.settings_screen.findChild(QPushButton, "btn_settings_add_user") is None
    finally:
        win.close()
        db.flush_and_close()


def test_recording_cancel_discard_and_save_notes_flow(qapp: QApplication, tmp_path: Path) -> None:
    db_file = tmp_path / "rec_notes.db"
    db, _auth, patients, cmd, win = _make_sqlite_app(db_file)
    try:
        win.show()
        QApplication.processEvents()

        # Sign in as admin
        win.login_screen.input_username.setText("admin")
        win.login_screen.input_password.setText("admin1234")
        QTest.mouseClick(win.login_screen.btn_login, Qt.MouseButton.LeftButton)
        QApplication.processEvents()

        ms = win.main_screen
        assert not ms.btn_cancel.isVisible()

        # 1. RECORD without active patient -> warning toast, stays IDLE
        QTest.mouseClick(ms.btn_record, Qt.MouseButton.LeftButton)
        QApplication.processEvents()
        assert ms.btn_record.text() == "RECORD"
        assert win.toast_banner.isVisible()
        assert "No active patient selected" in win.toast_banner.text()

        # Add active patient and refresh bindings
        patient = patients.create_patient("Dewi Lestari", 29, 162, 54, gender=Gender.FEMALE)
        win._refresh_patient_bindings()  # noqa: SLF001

        # 2. RECORD -> CANCEL returns to IDLE without saving measurements
        QTest.mouseClick(ms.btn_record, Qt.MouseButton.LeftButton)
        QApplication.processEvents()
        assert ms.btn_record.text() == "RECORDING..."
        assert ms.btn_cancel.isVisible()

        QTest.mouseClick(ms.btn_cancel, Qt.MouseButton.LeftButton)
        QApplication.processEvents()
        assert ms.btn_record.text() == "RECORD"
        assert not ms.btn_cancel.isVisible()
        assert cmd.get_active_session() is None
        assert len(cmd.list_measurements()) == 0

        # 3. RECORD -> RECORDING... -> DISCARD cancels without saving
        QTest.mouseClick(ms.btn_record, Qt.MouseButton.LeftButton)
        QApplication.processEvents()
        QTest.mouseClick(ms.btn_record, Qt.MouseButton.LeftButton)
        QApplication.processEvents()
        assert win.save_measurement_dialog.isVisible()

        QTest.mouseClick(win.save_measurement_dialog.btn_discard, Qt.MouseButton.LeftButton)
        QApplication.processEvents()
        assert not win.save_measurement_dialog.isVisible()
        assert ms.btn_record.text() == "RECORD"
        assert "discarded" in win.toast_banner.text().lower()
        assert len(cmd.list_measurements()) == 0

        # 4. RECORD -> RECORDING... -> timer freezes while SaveMeasurementDialog is open -> SAVE with notes
        QTest.mouseClick(ms.btn_record, Qt.MouseButton.LeftButton)
        QApplication.processEvents()
        QTest.qWait(60)
        win._on_poll_tick()  # noqa: SLF001
        QTest.mouseClick(ms.btn_record, Qt.MouseButton.LeftButton)
        QApplication.processEvents()
        assert win.save_measurement_dialog.isVisible()

        frozen_timer_text = ms.lbl_recording_timer.text()
        assert frozen_timer_text != ""
        QTest.qWait(90)
        win._on_poll_tick()  # noqa: SLF001
        assert ms.lbl_recording_timer.text() == frozen_timer_text
        assert frozen_timer_text[:8] in win.save_measurement_dialog.lbl_summary.text()

        note_text = "Pasien menggunakan cat kuku"
        win.save_measurement_dialog.input_notes.setText(note_text)
        QTest.mouseClick(win.save_measurement_dialog.btn_save, Qt.MouseButton.LeftButton)
        QApplication.processEvents()

        assert not win.save_measurement_dialog.isVisible()
        assert ms.btn_record.text() == "RECORD"
        assert not ms.btn_cancel.isVisible()
        assert "Measurement saved" in win.toast_banner.text()

        saved_sessions = [
            s for s in cmd.list_sessions(patient.patient_id) if s.status == "finished"
        ]
        assert len(saved_sessions) == 1
        assert saved_sessions[0].notes == note_text

        saved_meas = cmd.list_measurements(saved_sessions[0].id)
        assert len(saved_meas) >= 1
        assert all(m.notes == note_text for m in saved_meas)
    finally:
        win.close()
        db.flush_and_close()
