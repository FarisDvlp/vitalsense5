"""HMAC-SHA256 bearer token authentication and admin RBAC for VitalSense5 Web."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import threading
import time
from typing import Any
import uuid

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .db import WebDatabase, hash_password, utc_now_iso, verify_password

_BEARER_SCHEME = HTTPBearer(auto_error=False)
_DEFAULT_TOKEN_TTL_S = 60 * 60 * 24 * 7  # 7 days


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    pad = "=" * ((4 - len(text) % 4) % 4)
    return base64.urlsafe_b64decode(text + pad)


def _public_user(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(row["id"]),
        "username": str(row["username"]),
        "full_name": str(row["full_name"]),
        "role": str(row["role"]),
        "is_active": bool(row["is_active"]),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
    }


class AuthService:
    """Authenticates web users, issues HMAC-signed tokens, and enforces RBAC."""

    def __init__(
        self,
        db: WebDatabase,
        *,
        secret: str | None = None,
        token_ttl_s: int = _DEFAULT_TOKEN_TTL_S,
    ) -> None:
        self._db = db
        resolved_secret = (
            secret
            or os.environ.get("VITALSENSE5_WEB_SECRET", "").strip()
            or "vitalsense5-web-local-secret-key"
        )
        self._secret = resolved_secret.encode("utf-8")
        self._token_ttl_s = int(token_ttl_s)
        self._lock = threading.Lock()
        self._revoked_jti: set[str] = set()

    def _sign_token(self, user: dict[str, Any]) -> str:
        now = int(time.time())
        payload = {
            "sub": str(user["id"]),
            "usr": str(user["username"]),
            "role": str(user["role"]),
            "jti": str(uuid.uuid4()),
            "iat": now,
            "exp": now + self._token_ttl_s,
        }
        payload_b64 = _b64url_encode(
            json.dumps(payload, separators=(",", ":")).encode("utf-8")
        )
        sig = hmac.new(self._secret, payload_b64.encode("ascii"), hashlib.sha256).digest()
        return f"{payload_b64}.{_b64url_encode(sig)}"

    def verify_token(self, token: str) -> tuple[dict[str, Any], str] | None:
        if not token or "." not in token:
            return None
        parts = token.split(".")
        if len(parts) != 2:
            return None
        payload_b64, sig_b64 = parts
        expected_sig = hmac.new(
            self._secret, payload_b64.encode("ascii"), hashlib.sha256
        ).digest()
        try:
            actual_sig = _b64url_decode(sig_b64)
        except Exception:
            return None
        if not hmac.compare_digest(actual_sig, expected_sig):
            return None

        try:
            claims = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        except Exception:
            return None
        if not isinstance(claims, dict):
            return None
        jti = str(claims.get("jti", ""))
        exp = int(claims.get("exp", 0))
        if not jti or exp < int(time.time()):
            return None
        with self._lock:
            if jti in self._revoked_jti:
                return None

        user_row = self._db.query_one(
            "SELECT * FROM users WHERE id = ?", (str(claims.get("sub", "")),)
        )
        if user_row is None or not bool(user_row["is_active"]):
            return None
        return _public_user(user_row), jti

    def login(self, username: str, password: str) -> dict[str, Any] | None:
        clean_user = str(username).strip()
        if not clean_user or not password:
            return None
        row = self._db.query_one("SELECT * FROM users WHERE username = ?", (clean_user,))
        if row is None or not bool(row["is_active"]):
            return None
        if not verify_password(password, str(row["password_hash"])):
            return None
        token = self._sign_token(row)
        return {
            "access_token": token,
            "token_type": "bearer",
            "user": _public_user(row),
        }

    def logout(self, jti: str) -> None:
        if jti:
            with self._lock:
                self._revoked_jti.add(jti)

    def list_users(self) -> list[dict[str, Any]]:
        rows = self._db.query_all("SELECT * FROM users ORDER BY created_at ASC")
        return [_public_user(r) for r in rows]

    def create_user(
        self,
        *,
        username: str,
        password: str,
        full_name: str,
        role: str = "operator",
    ) -> dict[str, Any]:
        clean_user = username.strip()
        clean_name = full_name.strip()
        clean_role = role.strip().lower()
        if not clean_user or not clean_name or not password:
            raise ValueError("username, full_name, and password must be non-empty")
        if clean_role not in ("admin", "operator"):
            raise ValueError("role must be 'admin' or 'operator'")
        existing = self._db.query_one("SELECT id FROM users WHERE username = ?", (clean_user,))
        if existing is not None:
            raise ValueError(f"Username already exists: {clean_user}")

        now = utc_now_iso()
        user_id = str(uuid.uuid4())
        with self._db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO users (
                    id, username, password_hash, full_name, role, is_active, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (user_id, clean_user, hash_password(password), clean_name, clean_role, now, now),
            )
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            assert row is not None
            return _public_user(dict(row))

    def set_user_active(self, target_user_id: str, is_active: bool) -> dict[str, Any]:
        existing = self._db.query_one("SELECT * FROM users WHERE id = ?", (target_user_id,))
        if existing is None:
            raise KeyError(f"Unknown user_id: {target_user_id}")
        now = utc_now_iso()
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE users SET is_active = ?, updated_at = ? WHERE id = ?",
                (1 if is_active else 0, now, target_user_id),
            )
            row = conn.execute("SELECT * FROM users WHERE id = ?", (target_user_id,)).fetchone()
            assert row is not None
            return _public_user(dict(row))


def get_auth_service(request: Request) -> AuthService:
    return request.app.state.auth_service


def get_current_user(
    request: Request,
    creds: HTTPAuthorizationCredentials | None = Depends(_BEARER_SCHEME),
) -> dict[str, Any]:
    if creds is None or not creds.credentials:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing bearer token",
        )
    auth_svc = get_auth_service(request)
    verified = auth_svc.verify_token(creds.credentials)
    if verified is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired token",
        )
    user, jti = verified
    request.state.auth_jti = jti
    return user


def require_admin(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
    if user.get("role") != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Administrator role required",
        )
    return user


__all__ = [
    "AuthService",
    "get_auth_service",
    "get_current_user",
    "require_admin",
]
