"""Thread-safe SQLite WAL database manager, schema migration, and sync outbox."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import threading
from typing import Any
import uuid

DEFAULT_DB_PATH = Path("data") / "vitalsense5.db"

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
    CREATE TABLE IF NOT EXISTS auth_sessions (
        session_id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        is_persistent INTEGER NOT NULL DEFAULT 1,
        is_active INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL,
        last_seen_at TEXT NOT NULL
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
        sync_status TEXT NOT NULL DEFAULT 'pending',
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
        started_at TEXT NOT NULL,
        finished_at TEXT,
        notes TEXT NOT NULL DEFAULT '',
        sync_status TEXT NOT NULL DEFAULT 'pending',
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
        sync_status TEXT NOT NULL DEFAULT 'pending',
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sync_outbox (
        id TEXT PRIMARY KEY,
        entity_type TEXT NOT NULL,
        entity_id TEXT NOT NULL,
        operation TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        retry_count INTEGER NOT NULL DEFAULT 0,
        last_error TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_auth_sessions_active ON auth_sessions(is_active, is_persistent, last_seen_at)",
    "CREATE INDEX IF NOT EXISTS idx_measurement_sessions_patient ON measurement_sessions(patient_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_vital_measurements_session ON vital_measurements(session_id, recorded_at)",
    "CREATE INDEX IF NOT EXISTS idx_sync_outbox_status ON sync_outbox(status, created_at)",
)


def utc_now_iso() -> str:
    """Return the current UTC timestamp in ISO-8601 format."""
    return datetime.now(timezone.utc).isoformat()


def resolve_default_db_path(db_path: str | Path | None = None) -> str:
    """Resolve SQLite path from argument, VITALSENSE5_DB_PATH env var, or data/vitalsense5.db."""
    if db_path is not None:
        return str(db_path)
    env_path = os.environ.get("VITALSENSE5_DB_PATH", "").strip()
    if env_path:
        return env_path
    return str(DEFAULT_DB_PATH)


class SQLiteDatabase:
    """Thread-safe SQLite connection manager with WAL mode, migrations, and outbox helper."""

    def __init__(self, db_path: str | Path | None = None) -> None:
        resolved = resolve_default_db_path(db_path)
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
        """Return the configured SQLite database path."""
        return self._db_path

    @property
    def is_closed(self) -> bool:
        """Return whether the database connection has been closed."""
        with self._lock:
            return self._closed

    def _configure_and_migrate(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            for stmt in _SCHEMA_STATEMENTS:
                self._conn.execute(stmt)
            self._ensure_column("measurement_sessions", "notes", "TEXT NOT NULL DEFAULT ''")
            self._ensure_column("vital_measurements", "notes", "TEXT NOT NULL DEFAULT ''")
            for prv_col in (
                "prv_mean_ms",
                "prv_sdnn_ms",
                "prv_pnn50_pct",
                "prv_lf_ms2",
                "prv_hf_ms2",
                "prv_lf_hf_ratio",
            ):
                self._ensure_column("vital_measurements", prv_col, "REAL")
            self._conn.commit()

    def _ensure_column(self, table: str, column: str, col_def: str) -> None:
        cols = {
            str(row["name"])
            for row in self._conn.execute(f"PRAGMA table_info({table})").fetchall()
        }
        if column not in cols:
            self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_def}")

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Provide an atomic, thread-safe transaction context."""
        with self._lock:
            if self._closed:
                raise RuntimeError("SQLiteDatabase connection is already closed")
            try:
                yield self._conn
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def query_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        """Execute a read query and return all rows."""
        with self._lock:
            if self._closed:
                raise RuntimeError("SQLiteDatabase connection is already closed")
            cursor = self._conn.execute(sql, params)
            return cursor.fetchall()

    def query_one(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Row | None:
        """Execute a read query and return a single row or None."""
        with self._lock:
            if self._closed:
                raise RuntimeError("SQLiteDatabase connection is already closed")
            cursor = self._conn.execute(sql, params)
            return cursor.fetchone()

    def enqueue_outbox(
        self,
        conn: sqlite3.Connection,
        *,
        entity_type: str,
        entity_id: str,
        operation: str,
        payload: dict[str, Any],
    ) -> str:
        """Insert a pending synchronization job into sync_outbox within an open transaction."""
        now = utc_now_iso()
        outbox_id = str(uuid.uuid4())
        conn.execute(
            """
            INSERT INTO sync_outbox (
                id, entity_type, entity_id, operation, payload_json,
                status, retry_count, last_error, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'pending', 0, NULL, ?, ?)
            """,
            (
                outbox_id,
                entity_type,
                entity_id,
                operation,
                json.dumps(payload, separators=(",", ":"), default=str),
                now,
                now,
            ),
        )
        return outbox_id

    def list_outbox(self, status: str | None = None) -> list[dict[str, Any]]:
        """Return sync_outbox entries optionally filtered by status."""
        if status is None:
            rows = self.query_all("SELECT * FROM sync_outbox ORDER BY created_at ASC")
        else:
            rows = self.query_all(
                "SELECT * FROM sync_outbox WHERE status = ? ORDER BY created_at ASC",
                (status,),
            )
        return [dict(row) for row in rows]

    def flush_and_close(self) -> None:
        """Safely checkpoint WAL, commit pending state, and close the connection idempotently."""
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


__all__ = ["DEFAULT_DB_PATH", "SQLiteDatabase", "resolve_default_db_path", "utc_now_iso"]
