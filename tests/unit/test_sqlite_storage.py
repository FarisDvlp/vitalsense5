"""Unit tests for VitalSense5 SQLite storage, AuthPort, PatientStorePort, and SessionCommandPort."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from vitalsense5.adapters import InMemoryAuthStore
from vitalsense5.contracts import (
    AuthPort,
    Gender,
    PatientStorePort,
    SessionCommandPort,
    VitalSnapshot,
)
from vitalsense5.storage import (
    SQLiteAuthStore,
    SQLiteDatabase,
    SQLitePatientStore,
    SQLiteSessionCommandHandler,
)


def test_sqlite_auto_migration_wal_and_admin_seed(tmp_path: Path) -> None:
    db_file = tmp_path / "nested" / "vitalsense5.db"
    db = SQLiteDatabase(db_file)
    try:
        assert db_file.is_file()
        mode_row = db.query_one("PRAGMA journal_mode;")
        assert mode_row is not None
        assert str(mode_row[0]).lower() == "wal"

        fk_row = db.query_one("PRAGMA foreign_keys;")
        assert fk_row is not None
        assert int(fk_row[0]) == 1

        tables = {
            str(r["name"])
            for r in db.query_all(
                "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            )
        }
        assert tables == {
            "users",
            "auth_sessions",
            "patients",
            "measurement_sessions",
            "vital_measurements",
            "sync_outbox",
        }

        auth = SQLiteAuthStore(db)
        assert isinstance(auth, AuthPort)
        users = auth.list_users()
        assert len(users) == 1
        assert users[0].username == "admin"
        assert users[0].role == "admin"
        assert users[0].full_name == "Administrator"
        assert users[0].is_active is True
    finally:
        db.flush_and_close()
        assert db.is_closed is True
        # Idempotent close
        db.flush_and_close()


def test_auth_login_persistent_session_and_admin_rbac(tmp_path: Path) -> None:
    db_file = tmp_path / "auth.db"
    db1 = SQLiteDatabase(db_file)
    auth1 = SQLiteAuthStore(db1)

    # Wrong password fails
    assert auth1.login("admin", "wrongpass") is None
    assert auth1.login("unknown", "admin1234") is None
    assert auth1.current_session() is None

    # Admin login with remember=True persists
    admin_sess = auth1.login("admin", "admin1234", remember=True)
    assert admin_sess is not None
    assert admin_sess.username == "admin"
    assert admin_sess.role == "admin"
    assert admin_sess.is_persistent is True
    assert auth1.current_session() == admin_sess

    # Create operator user as admin
    op = auth1.create_user(
        admin_sess.user_id,
        "op1",
        "oppass123",
        "Operator One",
        role="operator",
    )
    assert op.username == "op1"
    assert op.role == "operator"
    assert op.is_active is True

    # Non-admin cannot create or deactivate users
    with pytest.raises(PermissionError):
        auth1.create_user(op.id, "op2", "pass123", "Operator Two")
    with pytest.raises(PermissionError):
        auth1.set_user_active(op.id, admin_sess.user_id, False)

    db1.flush_and_close()

    # Reopen DB -> restore_session returns persistent admin session
    db2 = SQLiteDatabase(db_file)
    auth2 = SQLiteAuthStore(db2)
    restored = auth2.restore_session()
    assert restored is not None
    assert restored.session_id == admin_sess.session_id
    assert restored.username == "admin"
    assert auth2.current_session() == restored

    # Logout clears persistent session
    auth2.logout()
    assert auth2.current_session() is None
    assert auth2.restore_session() is None

    # Non-persistent login (remember=False) is NOT restored after reopen
    op_sess = auth2.login("op1", "oppass123", remember=False)
    assert op_sess is not None
    assert op_sess.is_persistent is False
    db2.flush_and_close()

    db3 = SQLiteDatabase(db_file)
    auth3 = SQLiteAuthStore(db3)
    assert auth3.restore_session() is None

    # Admin deactivates operator -> operator login rejected
    auth3.set_user_active(admin_sess.user_id, op.id, False)
    assert auth3.login("op1", "oppass123") is None
    db3.flush_and_close()


def test_in_memory_auth_store_conforms_to_port() -> None:
    auth = InMemoryAuthStore()
    assert isinstance(auth, AuthPort)
    sess = auth.login("admin", "admin1234", remember=True)
    assert sess is not None
    op = auth.create_user(sess.user_id, "nurse", "secret", "Nurse A", role="operator")
    with pytest.raises(PermissionError):
        auth.create_user(op.id, "other", "secret", "Other")
    assert auth.restore_session() == sess
    auth.logout()
    assert auth.restore_session() is None


def test_sqlite_patient_store_crud_persistence_and_outbox(tmp_path: Path) -> None:
    db_file = tmp_path / "patients.db"
    db1 = SQLiteDatabase(db_file)
    store1 = SQLitePatientStore(db1)
    assert isinstance(store1, PatientStorePort)
    assert store1.list_patients() == []
    assert store1.get_active_patient() is None

    p1 = store1.create_patient("Budi Santoso", 45, 170, 70, gender=Gender.MALE)
    p2 = store1.create_patient("Siti Aminah", 32, 160, 55, gender=Gender.FEMALE)
    assert store1.get_active_patient() == p2

    p1_updated = store1.update_patient(p1.patient_id, "Budi S.", 46, 171, 71, gender=Gender.MALE)
    assert p1_updated.name == "Budi S."
    assert p1_updated.age == 46
    store1.set_active_patient(p1.patient_id)
    db1.flush_and_close()

    # Reopen DB and verify persistence
    db2 = SQLiteDatabase(db_file)
    store2 = SQLitePatientStore(db2)
    listed = store2.list_patients()
    assert [p.patient_id for p in listed] == [p1.patient_id, p2.patient_id]
    assert listed[0].name == "Budi S."
    assert listed[1].gender == Gender.FEMALE

    # Delete patient and verify outbox contains upsert + delete events
    store2.delete_patient(p1.patient_id)
    assert [p.patient_id for p in store2.list_patients()] == [p2.patient_id]

    outbox = db2.list_outbox(status="pending")
    patient_ops = [(row["entity_id"], row["operation"]) for row in outbox if row["entity_type"] == "patient"]
    assert (p1.patient_id, "upsert") in patient_ops
    assert (p2.patient_id, "upsert") in patient_ops
    assert (p1.patient_id, "delete") in patient_ops
    db2.flush_and_close()


def test_sqlite_session_full_lifecycle_and_outbox(tmp_path: Path) -> None:
    db_file = tmp_path / "sessions.db"
    db = SQLiteDatabase(db_file)
    try:
        auth = SQLiteAuthStore(db)
        sess = auth.login("admin", "admin1234")
        assert sess is not None

        patients = SQLitePatientStore(db)
        patient = patients.create_patient("Pasien Uji", 40, 168, 65, gender=Gender.MALE)

        handler = SQLiteSessionCommandHandler(
            db,
            device_id="rpi5-test",
            patient_store=patients,
            auth_store=auth,
        )
        assert isinstance(handler, SessionCommandPort)

        # 1. Start session
        s1 = handler.start_session(patient.patient_id, sess.user_id)
        assert s1.status == "active"
        assert s1.device_id == "rpi5-test"
        assert handler.get_active_session() == s1

        # 2. Save snapshot with waveform & SQI
        snap1 = VitalSnapshot(
            prv_rmssd_ms=64.5,
            rr_brpm=16.0,
            pi_percent=3.2,
            spo2_percent=98.0,
            bp_sys_mmhg=118,
            bp_dia_mmhg=78,
            bpm=72,
        )
        ok_save1, _ = handler.save_snapshot(snap1, waveform_samples=[0.1, 0.5, -0.2], sqi=0.94)
        assert ok_save1 is True

        # 3. Restart session -> preserves s1's snapshot, starts fresh active session s2
        s2 = handler.restart_session()
        assert s2.id != s1.id
        assert s2.status == "active"
        assert handler.get_active_session() == s2
        assert len(handler.list_measurements(s1.id)) == 1

        # 4. Cancel s2
        ok_cancel, _ = handler.cancel_session()
        assert ok_cancel is True
        assert handler.get_active_session() is None

        # 5. Start s3, save two snapshots, and finish_session
        s3 = handler.start_session(patient.patient_id, sess.user_id)
        handler.save_snapshot(
            VitalSnapshot(
                prv_rmssd_ms=60.0,
                rr_brpm=15.0,
                pi_percent=3.0,
                spo2_percent=97.0,
                bp_sys_mmhg=120,
                bp_dia_mmhg=80,
                bpm=70,
            ),
            waveform_samples=[0.2, 0.4],
            sqi=0.9,
        )
        handler.save_snapshot(
            VitalSnapshot(
                prv_rmssd_ms=62.0,
                rr_brpm=17.0,
                pi_percent=3.4,
                spo2_percent=99.0,
                bp_sys_mmhg=122,
                bp_dia_mmhg=82,
                bpm=74,
            ),
            waveform_samples=[0.3, 0.6],
            sqi=0.96,
        )
        ok_finish, _ = handler.finish_session()
        assert ok_finish is True
        assert handler.get_active_session() is None

        # Verify persisted session states
        sessions = {s.id: s for s in handler.list_sessions(patient.patient_id)}
        assert sessions[s1.id].status == "finished"
        assert sessions[s2.id].status == "cancelled"
        assert sessions[s3.id].status == "finished"
        assert sessions[s3.id].finished_at is not None

        # Verify measurements (2 manual_save + 1 session_summary in s3)
        s3_meas = handler.list_measurements(s3.id)
        manual_rows = [m for m in s3_meas if m.record_type == "manual_save"]
        summary_rows = [m for m in s3_meas if m.record_type == "session_summary"]
        assert len(manual_rows) == 2
        assert json.loads(manual_rows[0].waveform_json or "[]") == [0.2, 0.4]
        assert len(summary_rows) == 1
        assert summary_rows[0].spo2_percent == pytest.approx(98.0)
        assert summary_rows[0].sbp_mmhg == 121
        assert summary_rows[0].bpm == 72

        # Verify sync_outbox has session & measurement records
        outbox = db.list_outbox(status="pending")
        entity_types = {row["entity_type"] for row in outbox}
        assert {"patient", "measurement_session", "vital_measurement"} <= entity_types
    finally:
        db.flush_and_close()


def test_sqlite_persists_all_7_prv_metrics_and_migrates_legacy_schema(tmp_path: Path) -> None:
    import sqlite3

    db_path = tmp_path / "legacy_vitals.db"
    # Create a legacy vital_measurements table without the 6 new PRV columns
    legacy_conn = sqlite3.connect(str(db_path))
    legacy_conn.executescript(
        """
        CREATE TABLE users (id TEXT PRIMARY KEY, username TEXT UNIQUE, password_hash TEXT, full_name TEXT, role TEXT, is_active INTEGER, created_at TEXT, updated_at TEXT);
        CREATE TABLE auth_sessions (id TEXT PRIMARY KEY, user_id TEXT, device_id TEXT, is_persistent INTEGER, is_active INTEGER, created_at TEXT, last_seen_at TEXT, signed_out_at TEXT);
        CREATE TABLE patients (id TEXT PRIMARY KEY, name TEXT, age INTEGER, height_cm INTEGER, weight_kg INTEGER, gender TEXT, created_by_user_id TEXT, sync_status TEXT DEFAULT 'pending', created_at TEXT, updated_at TEXT);
        CREATE TABLE measurement_sessions (id TEXT PRIMARY KEY, device_id TEXT, patient_id TEXT, operator_user_id TEXT, status TEXT, started_at TEXT, finished_at TEXT, notes TEXT DEFAULT '', sync_status TEXT DEFAULT 'pending', updated_at TEXT);
        CREATE TABLE vital_measurements (
            id TEXT PRIMARY KEY, session_id TEXT, device_id TEXT, patient_id TEXT,
            operator_user_id TEXT, record_type TEXT, prv_ms REAL, rr_brpm REAL,
            pi_percent REAL, spo2_percent REAL, sbp_mmhg INTEGER, dbp_mmhg INTEGER,
            bpm INTEGER, sqi REAL, waveform_json TEXT, notes TEXT DEFAULT '',
            recorded_at TEXT, sync_status TEXT DEFAULT 'pending', updated_at TEXT
        );
        CREATE TABLE sync_outbox (id TEXT PRIMARY KEY, entity_type TEXT, entity_id TEXT, operation TEXT, payload_json TEXT, status TEXT DEFAULT 'pending', retry_count INTEGER DEFAULT 0, last_error TEXT, created_at TEXT, updated_at TEXT);
        """
    )
    legacy_conn.commit()
    legacy_conn.close()

    db = SQLiteDatabase(db_path)
    try:
        cols = {str(r["name"]) for r in db.query_all("PRAGMA table_info(vital_measurements)")}
        assert {
            "prv_ms",
            "prv_mean_ms",
            "prv_sdnn_ms",
            "prv_pnn50_pct",
            "prv_lf_ms2",
            "prv_hf_ms2",
            "prv_lf_hf_ratio",
        } <= cols

        pat_store = SQLitePatientStore(db)
        pat = pat_store.create_patient("Dewi", 34, 162, 58, gender=Gender.FEMALE)
        handler = SQLiteSessionCommandHandler(db, device_id="rpi5-prv", patient_store=pat_store)
        s = handler.start_session(pat.patient_id, None)
        handler.save_snapshot(
            VitalSnapshot(
                prv_rmssd_ms=40.0,
                prv_mean_ms=800.0,
                prv_sdnn_ms=50.0,
                prv_pnn50_pct=16.0,
                prv_lf_ms2=300.0,
                prv_hf_ms2=200.0,
                prv_lf_hf_ratio=1.5,
                rr_brpm=15.0,
                bp_sys_mmhg=118,
                bp_dia_mmhg=76,
                bpm=75,
            )
        )
        handler.save_snapshot(
            VitalSnapshot(
                prv_rmssd_ms=50.0,
                prv_mean_ms=820.0,
                prv_sdnn_ms=60.0,
                prv_pnn50_pct=20.0,
                prv_lf_ms2=400.0,
                prv_hf_ms2=250.0,
                prv_lf_hf_ratio=1.6,
                rr_brpm=17.0,
                bp_sys_mmhg=122,
                bp_dia_mmhg=80,
                bpm=73,
            )
        )
        ok_fin, _ = handler.finish_session()
        assert ok_fin is True

        meas = handler.list_measurements(s.id)
        manual = [m for m in meas if m.record_type == "manual_save"]
        summary = [m for m in meas if m.record_type == "session_summary"][0]
        assert len(manual) == 2
        assert manual[0].prv_mean_ms == pytest.approx(800.0)
        assert manual[0].prv_lf_hf_ratio == pytest.approx(1.5)
        assert summary.prv_ms == pytest.approx(45.0)
        assert summary.prv_mean_ms == pytest.approx(810.0)
        assert summary.prv_sdnn_ms == pytest.approx(55.0)
        assert summary.prv_pnn50_pct == pytest.approx(18.0)
        assert summary.prv_lf_ms2 == pytest.approx(350.0)
        assert summary.prv_hf_ms2 == pytest.approx(225.0)
        assert summary.prv_lf_hf_ratio == pytest.approx(1.55)
    finally:
        db.flush_and_close()
