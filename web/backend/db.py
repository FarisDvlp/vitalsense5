"""SQLite WAL database manager for VitalSense5 Web Backend (ready for PostgreSQL migration)."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import hmac
import os
from pathlib import Path
import secrets
import sqlite3
import threading
from typing import Any
import uuid

DEFAULT_WEB_DB_PATH = Path("data") / "vitalsense5_web.db"
_PBKDF2_ITERATIONS = 120_000


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def hash_password(password: str, *, salt_hex: str | None = None) -> str:
    if not isinstance(password, str) or not password:
        raise ValueError("Password must be a non-empty string")
    salt = salt_hex if salt_hex is not None else secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        bytes.fromhex(salt),
        _PBKDF2_ITERATIONS,
    ).hex()
    return f"pbkdf2_sha256${salt}${digest}"


def verify_password(password: str, stored_hash: str) -> bool:
    if not isinstance(password, str) or not stored_hash:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 3 or parts[0] != "pbkdf2_sha256":
        return False
    _, salt_hex, expected = parts
    try:
        salt_bytes = bytes.fromhex(salt_hex)
    except ValueError:
        return False
    actual = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt_bytes,
        _PBKDF2_ITERATIONS,
    ).hex()
    return hmac.compare_digest(actual, expected)


_SCHEMA_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS users (
        id TEXT PRIMARY KEY,
        username TEXT NOT NULL UNIQUE,
        password_hash TEXT NOT NULL,
        full_name TEXT NOT NULL,
        role TEXT NOT NULL CHECK (role IN ('admin', 'operator')),
        is_active INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS devices (
        device_id TEXT PRIMARY KEY,
        device_type TEXT NOT NULL CHECK (device_type IN ('rpi5', 'esp32_s3')),
        label TEXT NOT NULL,
        is_online INTEGER NOT NULL DEFAULT 0,
        battery_pct INTEGER NOT NULL DEFAULT 0,
        uart_connected INTEGER NOT NULL DEFAULT 0,
        esp32_connected INTEGER NOT NULL DEFAULT 0,
        last_seen_at TEXT,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS patients (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        age INTEGER NOT NULL,
        height_cm INTEGER NOT NULL,
        weight_kg INTEGER NOT NULL,
        gender TEXT NOT NULL CHECK (gender IN ('Male', 'Female')),
        created_by_user_id TEXT REFERENCES users(id) ON DELETE SET NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS measurement_sessions (
        id TEXT PRIMARY KEY,
        device_id TEXT NOT NULL,
        patient_id TEXT NOT NULL REFERENCES patients(id) ON DELETE CASCADE,
        operator_user_id TEXT REFERENCES users(id) ON DELETE SET NULL,
        status TEXT NOT NULL CHECK (status IN ('active', 'finished', 'cancelled')),
        notes TEXT NOT NULL DEFAULT '',
        started_at TEXT NOT NULL,
        finished_at TEXT,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS vital_measurements (
        id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL REFERENCES measurement_sessions(id) ON DELETE CASCADE,
        device_id TEXT NOT NULL,
        patient_id TEXT NOT NULL REFERENCES patients(id) ON DELETE CASCADE,
        operator_user_id TEXT REFERENCES users(id) ON DELETE SET NULL,
        record_type TEXT NOT NULL CHECK (record_type IN ('manual_save', 'session_summary')),
        prv_ms REAL,
        prv_mean_ms REAL,
        prv_sdnn_ms REAL,
        prv_pnn50_pct REAL,
        prv_lf_ms2 REAL,
        prv_hf_ms2 REAL,
        prv_lf_hf_ratio REAL,
        rr_brpm REAL,
        pi_percent REAL,
        spo2_percent REAL,
        sbp_mmhg INTEGER,
        dbp_mmhg INTEGER,
        bpm INTEGER,
        sqi REAL,
        waveform_json TEXT,
        notes TEXT NOT NULL DEFAULT '',
        recorded_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS weblab_config (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        enabled INTEGER NOT NULL DEFAULT 0,
        target_url TEXT NOT NULL DEFAULT '',
        api_key TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS weblab_delivery_logs (
        id TEXT PRIMARY KEY,
        session_id TEXT,
        measurement_id TEXT,
        target_url TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('sent', 'failed')),
        http_status INTEGER,
        error_message TEXT NOT NULL DEFAULT '',
        payload_json TEXT NOT NULL,
        attempt_count INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_web_sessions_patient_dev ON measurement_sessions(patient_id, device_id, started_at)",
    "CREATE INDEX IF NOT EXISTS idx_web_meas_session ON vital_measurements(session_id, recorded_at)",
    "CREATE INDEX IF NOT EXISTS idx_weblab_logs_created ON weblab_delivery_logs(created_at DESC)",
)


def resolve_web_db_path(db_path: str | Path | None = None) -> str:
    if db_path is not None:
        return str(db_path)
    env_path = os.environ.get("VITALSENSE5_WEB_DB_PATH", "").strip()
    if env_path:
        return env_path
    return str(DEFAULT_WEB_DB_PATH)


class WebDatabase:
    """Thread-safe SQLite WAL database for the VitalSense5 Web Backend."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        resolved = resolve_web_db_path(db_path)
        self._is_memory = resolved == ":memory:" or resolved.startswith("file::memory:")
        self._db_path = resolved
        if not self._is_memory:
            Path(resolved).parent.mkdir(parents=True, exist_ok=True)

        self._lock = threading.RLock()
        self._closed = False
        self._conn = sqlite3.connect(
            self._db_path,
            timeout=5.0,
            check_same_thread=False,
        )
        self._conn.row_factory = sqlite3.Row
        self._configure_and_migrate()

    @property
    def db_path(self) -> str:
        return self._db_path

    def _configure_and_migrate(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            for stmt in _SCHEMA_STATEMENTS:
                self._conn.execute(stmt)
            self._ensure_column("vital_measurements", "prv_mean_ms", "REAL")
            self._ensure_column("vital_measurements", "prv_sdnn_ms", "REAL")
            self._ensure_column("vital_measurements", "prv_pnn50_pct", "REAL")
            self._ensure_column("vital_measurements", "prv_lf_ms2", "REAL")
            self._ensure_column("vital_measurements", "prv_hf_ms2", "REAL")
            self._ensure_column("vital_measurements", "prv_lf_hf_ratio", "REAL")
            self._seed_defaults()
            self._conn.commit()

    def _ensure_column(self, table: str, column: str, col_def: str) -> None:
        cols = {
            str(row["name"])
            for row in self._conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if column not in cols:
            self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_def}")

    def _seed_defaults(self) -> None:
        now = utc_now_iso()
        cnt_row = self._conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()
        if cnt_row is not None and int(cnt_row["cnt"]) == 0:
            self._conn.execute(
                """
                INSERT INTO users (
                    id, username, password_hash, full_name, role, is_active, created_at, updated_at
                ) VALUES (?, 'admin', ?, 'Administrator', 'admin', 1, ?, ?)
                """,
                (str(uuid.uuid4()), hash_password("admin1234"), now, now),
            )
        cfg_row = self._conn.execute("SELECT id FROM weblab_config WHERE id = 1").fetchone()
        if cfg_row is None:
            self._conn.execute(
                """
                INSERT INTO weblab_config (id, enabled, target_url, api_key, updated_at)
                VALUES (1, 0, '', '', ?)
                """,
                (now,),
            )

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            if self._closed:
                raise RuntimeError("WebDatabase connection is closed")
            try:
                yield self._conn
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def query_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self._lock:
            if self._closed:
                raise RuntimeError("WebDatabase connection is closed")
            rows = self._conn.execute(sql, params).fetchall()
            return [dict(r) for r in rows]

    def query_one(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        with self._lock:
            if self._closed:
                raise RuntimeError("WebDatabase connection is closed")
            row = self._conn.execute(sql, params).fetchone()
            return dict(row) if row is not None else None

    @staticmethod
    def _existing_user_or_none(conn: sqlite3.Connection, user_id: str | None) -> str | None:
        if not user_id:
            return None
        row = conn.execute("SELECT id FROM users WHERE id = ?", (user_id,)).fetchone()
        return str(row["id"]) if row is not None else None

    def upsert_device(
        self,
        *,
        device_id: str,
        device_type: str = "rpi5",
        label: str | None = None,
        is_online: bool = True,
        battery_pct: int = 0,
        uart_connected: bool = False,
        esp32_connected: bool = False,
    ) -> dict[str, Any]:
        clean_type = device_type if device_type in ("rpi5", "esp32_s3") else "rpi5"
        now = utc_now_iso()
        with self.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM devices WHERE device_id = ?", (device_id,)
            ).fetchone()
            resolved_label = label or (str(existing["label"]) if existing else device_id)
            conn.execute(
                """
                INSERT INTO devices (
                    device_id, device_type, label, is_online, battery_pct,
                    uart_connected, esp32_connected, last_seen_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(device_id) DO UPDATE SET
                    device_type = excluded.device_type,
                    label = COALESCE(NULLIF(excluded.label, ''), devices.label),
                    is_online = excluded.is_online,
                    battery_pct = excluded.battery_pct,
                    uart_connected = excluded.uart_connected,
                    esp32_connected = excluded.esp32_connected,
                    last_seen_at = excluded.last_seen_at,
                    updated_at = excluded.updated_at
                """,
                (
                    device_id,
                    clean_type,
                    resolved_label,
                    1 if is_online else 0,
                    max(0, min(100, int(battery_pct))),
                    1 if uart_connected else 0,
                    1 if esp32_connected else 0,
                    now if is_online else (existing["last_seen_at"] if existing else None),
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM devices WHERE device_id = ?", (device_id,)
            ).fetchone()
            assert row is not None
            return dict(row)

    def upsert_patient(self, payload: dict[str, Any]) -> dict[str, Any]:
        now = utc_now_iso()
        patient_id = str(payload.get("id") or uuid.uuid4())
        gender = str(payload.get("gender") or "Male")
        if gender not in ("Male", "Female"):
            gender = "Male"
        created_at = str(payload.get("created_at") or now)
        updated_at = str(payload.get("updated_at") or now)
        with self.transaction() as conn:
            creator = self._existing_user_or_none(
                conn,
                str(payload["created_by_user_id"])
                if payload.get("created_by_user_id")
                else None,
            )
            conn.execute(
                """
                INSERT INTO patients (
                    id, name, age, height_cm, weight_kg, gender,
                    created_by_user_id, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name = excluded.name,
                    age = excluded.age,
                    height_cm = excluded.height_cm,
                    weight_kg = excluded.weight_kg,
                    gender = excluded.gender,
                    updated_at = excluded.updated_at
                """,
                (
                    patient_id,
                    str(payload["name"]).strip(),
                    int(payload["age"]),
                    int(payload["height_cm"]),
                    int(payload["weight_kg"]),
                    gender,
                    creator,
                    created_at,
                    updated_at,
                ),
            )
            row = conn.execute("SELECT * FROM patients WHERE id = ?", (patient_id,)).fetchone()
            assert row is not None
            return dict(row)

    def delete_patient(self, patient_id: str) -> bool:
        with self.transaction() as conn:
            cur = conn.execute("DELETE FROM patients WHERE id = ?", (patient_id,))
            return cur.rowcount > 0

    def upsert_session(self, payload: dict[str, Any]) -> dict[str, Any]:
        now = utc_now_iso()
        session_id = str(payload.get("id") or uuid.uuid4())
        device_id = str(payload.get("device_id") or "rpi5-main")
        patient_id = str(payload["patient_id"])
        status = str(payload.get("status") or "active")
        if status not in ("active", "finished", "cancelled"):
            status = "active"
        notes = str(payload.get("notes") or "")
        started_at = str(payload.get("started_at") or now)
        finished_at = str(payload["finished_at"]) if payload.get("finished_at") else None
        updated_at = str(payload.get("updated_at") or now)
        with self.transaction() as conn:
            op_id = self._existing_user_or_none(
                conn,
                str(payload["operator_user_id"])
                if payload.get("operator_user_id")
                else None,
            )
            conn.execute(
                """
                INSERT INTO measurement_sessions (
                    id, device_id, patient_id, operator_user_id,
                    status, notes, started_at, finished_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    device_id = excluded.device_id,
                    status = excluded.status,
                    notes = CASE
                        WHEN excluded.notes != '' THEN excluded.notes
                        ELSE measurement_sessions.notes
                    END,
                    finished_at = COALESCE(excluded.finished_at, measurement_sessions.finished_at),
                    updated_at = excluded.updated_at
                """,
                (
                    session_id,
                    device_id,
                    patient_id,
                    op_id,
                    status,
                    notes,
                    started_at,
                    finished_at,
                    updated_at,
                ),
            )
            row = conn.execute(
                "SELECT * FROM measurement_sessions WHERE id = ?", (session_id,)
            ).fetchone()
            assert row is not None
            return dict(row)

    def upsert_measurement(self, payload: dict[str, Any]) -> dict[str, Any]:
        now = utc_now_iso()
        meas_id = str(payload.get("id") or uuid.uuid4())
        session_id = str(payload["session_id"])
        device_id = str(payload.get("device_id") or "rpi5-main")
        patient_id = str(payload["patient_id"])
        record_type = str(payload.get("record_type") or "manual_save")
        if record_type not in ("manual_save", "session_summary"):
            record_type = "manual_save"
        recorded_at = str(payload.get("recorded_at") or now)
        updated_at = str(payload.get("updated_at") or now)
        notes = str(payload.get("notes") or "")
        with self.transaction() as conn:
            op_id = self._existing_user_or_none(
                conn,
                str(payload["operator_user_id"])
                if payload.get("operator_user_id")
                else None,
            )
            conn.execute(
                """
                INSERT INTO vital_measurements (
                    id, session_id, device_id, patient_id, operator_user_id,
                    record_type, prv_ms, prv_mean_ms, prv_sdnn_ms, prv_pnn50_pct,
                    prv_lf_ms2, prv_hf_ms2, prv_lf_hf_ratio, rr_brpm, pi_percent, spo2_percent,
                    sbp_mmhg, dbp_mmhg, bpm, sqi, waveform_json, notes,
                    recorded_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    prv_ms = excluded.prv_ms,
                    prv_mean_ms = excluded.prv_mean_ms,
                    prv_sdnn_ms = excluded.prv_sdnn_ms,
                    prv_pnn50_pct = excluded.prv_pnn50_pct,
                    prv_lf_ms2 = excluded.prv_lf_ms2,
                    prv_hf_ms2 = excluded.prv_hf_ms2,
                    prv_lf_hf_ratio = excluded.prv_lf_hf_ratio,
                    rr_brpm = excluded.rr_brpm,
                    pi_percent = excluded.pi_percent,
                    spo2_percent = excluded.spo2_percent,
                    sbp_mmhg = excluded.sbp_mmhg,
                    dbp_mmhg = excluded.dbp_mmhg,
                    bpm = excluded.bpm,
                    sqi = excluded.sqi,
                    waveform_json = COALESCE(excluded.waveform_json, vital_measurements.waveform_json),
                    notes = CASE
                        WHEN excluded.notes != '' THEN excluded.notes
                        ELSE vital_measurements.notes
                    END,
                    updated_at = excluded.updated_at
                """,
                (
                    meas_id,
                    session_id,
                    device_id,
                    patient_id,
                    op_id,
                    record_type,
                    payload.get("prv_ms"),
                    payload.get("prv_mean_ms"),
                    payload.get("prv_sdnn_ms"),
                    payload.get("prv_pnn50_pct"),
                    payload.get("prv_lf_ms2"),
                    payload.get("prv_hf_ms2"),
                    payload.get("prv_lf_hf_ratio"),
                    payload.get("rr_brpm"),
                    payload.get("pi_percent"),
                    payload.get("spo2_percent"),
                    payload.get("sbp_mmhg"),
                    payload.get("dbp_mmhg"),
                    payload.get("bpm"),
                    payload.get("sqi"),
                    payload.get("waveform_json"),
                    notes,
                    recorded_at,
                    updated_at,
                ),
            )
            row = conn.execute(
                "SELECT * FROM vital_measurements WHERE id = ?", (meas_id,)
            ).fetchone()
            assert row is not None
            return dict(row)

    def get_weblab_config(self) -> dict[str, Any]:
        row = self.query_one("SELECT * FROM weblab_config WHERE id = 1")
        if row is None:
            return {
                "id": 1,
                "enabled": False,
                "target_url": "",
                "api_key": "",
                "updated_at": utc_now_iso(),
            }
        row["enabled"] = bool(row["enabled"])
        return row

    def update_weblab_config(
        self,
        *,
        enabled: bool,
        target_url: str,
        api_key: str,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        with self.transaction() as conn:
            conn.execute(
                """
                UPDATE weblab_config
                SET enabled = ?, target_url = ?, api_key = ?, updated_at = ?
                WHERE id = 1
                """,
                (1 if enabled else 0, target_url.strip(), api_key.strip(), now),
            )
        return self.get_weblab_config()

    def flush_and_close(self) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                self._conn.commit()
                if not self._is_memory:
                    self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            finally:
                self._conn.close()
                self._closed = True


__all__ = [
    "DEFAULT_WEB_DB_PATH",
    "WebDatabase",
    "hash_password",
    "resolve_web_db_path",
    "utc_now_iso",
    "verify_password",
]
