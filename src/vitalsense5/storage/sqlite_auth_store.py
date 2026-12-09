"""SQLite-backed AuthPort implementation with PBKDF2-HMAC-SHA256 and persistent sessions."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import sqlite3
import uuid

from vitalsense5.contracts import AuthSession, UserRecord

from .sqlite_db import SQLiteDatabase, utc_now_iso

_PBKDF2_ITERATIONS = 120_000


def hash_password(password: str, *, salt_hex: str | None = None) -> str:
    """Hash a plaintext password using PBKDF2-HMAC-SHA256 with a 16-byte random salt."""
    if not isinstance(password, str) or not password:
        raise ValueError("Password must be a non-empty string")
    salt = salt_hex if salt_hex is not None else secrets.token_hex(16)
    salt_bytes = bytes.fromhex(salt)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt_bytes,
        _PBKDF2_ITERATIONS,
    ).hex()
    return f"pbkdf2_sha256${salt}${digest}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a plaintext password against a stored PBKDF2-HMAC-SHA256 hash."""
    if not isinstance(password, str) or not stored_hash:
        return False
    parts = stored_hash.split("$")
    if len(parts) != 3 or parts[0] != "pbkdf2_sha256":
        return False
    _, salt_hex, expected_digest = parts
    try:
        salt_bytes = bytes.fromhex(salt_hex)
    except ValueError:
        return False
    actual_digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt_bytes,
        _PBKDF2_ITERATIONS,
    ).hex()
    return hmac.compare_digest(actual_digest, expected_digest)


def _row_to_user(row: sqlite3.Row) -> UserRecord:
    return UserRecord(
        id=str(row["id"]),
        username=str(row["username"]),
        full_name=str(row["full_name"]),
        role=str(row["role"]),
        is_active=bool(row["is_active"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


class SQLiteAuthStore:
    """Persistent AuthPort backed by SQLite users and auth_sessions tables."""

    def __init__(self, db: SQLiteDatabase) -> None:
        self._db = db
        self._current_session: AuthSession | None = None
        self._seed_default_admin()

    def _seed_default_admin(self) -> None:
        with self._db.transaction() as conn:
            count_row = conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()
            if count_row is not None and int(count_row["cnt"]) > 0:
                return
            now = utc_now_iso()
            admin_id = str(uuid.uuid4())
            conn.execute(
                """
                INSERT INTO users (
                    id, username, password_hash, full_name, role, is_active, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'admin', 1, ?, ?)
                """,
                (
                    admin_id,
                    "admin",
                    hash_password("admin1234"),
                    "Administrator",
                    now,
                    now,
                ),
            )

    def _require_admin(self, conn: sqlite3.Connection, admin_user_id: str) -> UserRecord:
        row = conn.execute(
            "SELECT * FROM users WHERE id = ?",
            (admin_user_id,),
        ).fetchone()
        if row is None or not bool(row["is_active"]) or str(row["role"]) != "admin":
            raise PermissionError("Administrator privileges required")
        return _row_to_user(row)

    def login(
        self,
        username: str,
        password: str,
        remember: bool = True,
    ) -> AuthSession | None:
        """Authenticate a user and create an active auth_sessions row."""
        clean_username = str(username).strip()
        if not clean_username or not password:
            return None

        row = self._db.query_one(
            "SELECT * FROM users WHERE username = ?",
            (clean_username,),
        )
        if row is None or not bool(row["is_active"]):
            return None
        if not verify_password(password, str(row["password_hash"])):
            return None

        now = utc_now_iso()
        session = AuthSession(
            session_id=str(uuid.uuid4()),
            user_id=str(row["id"]),
            username=str(row["username"]),
            full_name=str(row["full_name"]),
            role=str(row["role"]),
            created_at=now,
            is_persistent=bool(remember),
        )
        with self._db.transaction() as conn:
            # Close previous active sessions for clean single-device active session tracking
            conn.execute("UPDATE auth_sessions SET is_active = 0 WHERE is_active = 1")
            conn.execute(
                """
                INSERT INTO auth_sessions (
                    session_id, user_id, is_persistent, is_active, created_at, last_seen_at
                ) VALUES (?, ?, ?, 1, ?, ?)
                """,
                (
                    session.session_id,
                    session.user_id,
                    1 if remember else 0,
                    now,
                    now,
                ),
            )
        self._current_session = session
        return session

    def logout(self) -> None:
        """Revoke all active sessions on this device and clear cached state."""
        with self._db.transaction() as conn:
            conn.execute("UPDATE auth_sessions SET is_active = 0 WHERE is_active = 1")
        self._current_session = None

    def current_session(self) -> AuthSession | None:
        """Return the currently active in-process AuthSession, if any."""
        return self._current_session

    def restore_session(self) -> AuthSession | None:
        """Restore the latest active persistent session across app restarts."""
        row = self._db.query_one(
            """
            SELECT s.session_id, s.user_id, s.is_persistent, s.created_at,
                   u.username, u.full_name, u.role, u.is_active AS user_active
            FROM auth_sessions s
            JOIN users u ON u.id = s.user_id
            WHERE s.is_active = 1 AND s.is_persistent = 1 AND u.is_active = 1
            ORDER BY s.last_seen_at DESC
            LIMIT 1
            """
        )
        if row is None:
            self._current_session = None
            return None

        now = utc_now_iso()
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE auth_sessions SET last_seen_at = ? WHERE session_id = ?",
                (now, str(row["session_id"])),
            )

        session = AuthSession(
            session_id=str(row["session_id"]),
            user_id=str(row["user_id"]),
            username=str(row["username"]),
            full_name=str(row["full_name"]),
            role=str(row["role"]),
            created_at=str(row["created_at"]),
            is_persistent=True,
        )
        self._current_session = session
        return session

    def create_user(
        self,
        admin_user_id: str,
        username: str,
        password: str,
        full_name: str,
        role: str = "operator",
    ) -> UserRecord:
        """Create a new user (admin-only)."""
        clean_username = str(username).strip()
        clean_name = str(full_name).strip()
        clean_role = str(role).strip().lower()
        if not clean_username or not clean_name or not password:
            raise ValueError("username, full_name, and password must be non-empty")
        if clean_role not in ("admin", "operator"):
            raise ValueError(f"role must be 'admin' or 'operator', got {role!r}")

        with self._db.transaction() as conn:
            self._require_admin(conn, admin_user_id)
            existing = conn.execute(
                "SELECT id FROM users WHERE username = ?",
                (clean_username,),
            ).fetchone()
            if existing is not None:
                raise ValueError(f"Username already exists: {clean_username!r}")

            now = utc_now_iso()
            user_id = str(uuid.uuid4())
            conn.execute(
                """
                INSERT INTO users (
                    id, username, password_hash, full_name, role, is_active, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    user_id,
                    clean_username,
                    hash_password(password),
                    clean_name,
                    clean_role,
                    now,
                    now,
                ),
            )
            created_row = conn.execute(
                "SELECT * FROM users WHERE id = ?",
                (user_id,),
            ).fetchone()
            assert created_row is not None
            return _row_to_user(created_row)

    def list_users(self) -> list[UserRecord]:
        """Return all stored user accounts."""
        rows = self._db.query_all("SELECT * FROM users ORDER BY created_at ASC")
        return [_row_to_user(row) for row in rows]

    def set_user_active(
        self,
        admin_user_id: str,
        target_user_id: str,
        is_active: bool,
    ) -> UserRecord:
        """Activate or deactivate a target user (admin-only)."""
        active_int = 1 if is_active else 0
        with self._db.transaction() as conn:
            self._require_admin(conn, admin_user_id)
            target = conn.execute(
                "SELECT * FROM users WHERE id = ?",
                (target_user_id,),
            ).fetchone()
            if target is None:
                raise KeyError(f"Unknown user_id: {target_user_id!r}")

            now = utc_now_iso()
            conn.execute(
                "UPDATE users SET is_active = ?, updated_at = ? WHERE id = ?",
                (active_int, now, target_user_id),
            )
            if not is_active:
                conn.execute(
                    "UPDATE auth_sessions SET is_active = 0 WHERE user_id = ? AND is_active = 1",
                    (target_user_id,),
                )
            updated_row = conn.execute(
                "SELECT * FROM users WHERE id = ?",
                (target_user_id,),
            ).fetchone()
            assert updated_row is not None

        if not is_active and self._current_session and self._current_session.user_id == target_user_id:
            self._current_session = None

        return _row_to_user(updated_row)


__all__ = ["SQLiteAuthStore", "hash_password", "verify_password"]
