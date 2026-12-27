"""HMAC-SHA256 bearer token auth, persistent revocation, WS tickets, rate limiting, and RBAC."""

from __future__ import annotations

import base64
from collections import deque
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from typing import Any
import uuid

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .db import WebDatabase, hash_password, utc_now_iso, verify_password

_BEARER_SCHEME = HTTPBearer(auto_error=False)
_DEFAULT_TOKEN_TTL_S = 60 * 60 * 24 * 7  # 7 days
_MIN_PASSWORD_LEN = 8
_MIN_SECRET_LEN = 32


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


def extract_client_ip(request: Request) -> str:
    cf_ip = request.headers.get("cf-connecting-ip", "").strip()
    if cf_ip:
        return cf_ip
    xff = request.headers.get("x-forwarded-for", "").strip()
    if xff:
        return xff.split(",", 1)[0].strip()
    if request.client and request.client.host:
        return str(request.client.host)
    return "unknown"


class LoginRateLimiter:
    """Thread-safe sliding-window login failure limiter."""

    def __init__(self, *, max_attempts: int = 10, window_s: int = 300) -> None:
        self._max_attempts = max(1, int(max_attempts))
        self._window_s = max(1, int(window_s))
        self._lock = threading.Lock()
        self._buckets: dict[str, deque[float]] = {}

    def _prune_locked(self, key: str, now: float) -> deque[float]:
        dq = self._buckets.get(key)
        if dq is None:
            dq = deque()
            self._buckets[key] = dq
        cutoff = now - self._window_s
        while dq and dq[0] <= cutoff:
            dq.popleft()
        return dq

    def check(self, *keys: str) -> int:
        """Return retry_after_s (>0) if any key is rate-limited, else 0."""
        now = time.monotonic()
        retry_after = 0
        with self._lock:
            for key in keys:
                if not key:
                    continue
                dq = self._prune_locked(key, now)
                if len(dq) >= self._max_attempts:
                    wait = int(max(1, round((dq[0] + self._window_s) - now)))
                    retry_after = max(retry_after, wait)
                elif not dq:
                    self._buckets.pop(key, None)
        return retry_after

    def record_failure(self, *keys: str) -> None:
        now = time.monotonic()
        with self._lock:
            for key in keys:
                if not key:
                    continue
                dq = self._prune_locked(key, now)
                dq.append(now)

    def reset(self, *keys: str) -> None:
        with self._lock:
            for key in keys:
                if key:
                    self._buckets.pop(key, None)


class AuthService:
    """Authenticates web users, issues HMAC-signed tokens & one-time WS tickets, and enforces RBAC."""

    def __init__(
        self,
        db: WebDatabase,
        *,
        secret: str | None = None,
        env: str | None = None,
        token_ttl_s: int = _DEFAULT_TOKEN_TTL_S,
    ) -> None:
        self._db = db
        self._env = (env or os.environ.get("VITALSENSE5_ENV", "development")).strip().lower()
        resolved_secret = (
            secret
            or os.environ.get("VITALSENSE5_SECRET_KEY", "").strip()
            or os.environ.get("VITALSENSE5_WEB_SECRET", "").strip()
        )
        if self._env == "production":
            if (
                not resolved_secret
                or len(resolved_secret) < _MIN_SECRET_LEN
                or "change_me" in resolved_secret.lower()
            ):
                raise RuntimeError(
                    f"VITALSENSE5_SECRET_KEY must be set (>= {_MIN_SECRET_LEN} chars) in production"
                )
        elif not resolved_secret:
            resolved_secret = "vitalsense5-web-local-secret-key"

        self._secret = resolved_secret.encode("utf-8")
        self._token_ttl_s = int(token_ttl_s)
        self._lock = threading.Lock()
        self._ws_tickets: dict[str, tuple[str, float]] = {}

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

    def verify_token(self, token: str) -> tuple[dict[str, Any], str, int] | None:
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
        if self._db.is_token_revoked(jti):
            return None

        user_row = self._db.query_one(
            "SELECT * FROM users WHERE id = ?", (str(claims.get("sub", "")),)
        )
        if user_row is None or not bool(user_row["is_active"]):
            return None
        return _public_user(user_row), jti, exp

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

    def logout(self, jti: str, expires_at: int | None = None) -> None:
        if jti:
            exp = int(expires_at) if expires_at is not None else int(time.time()) + self._token_ttl_s
            self._db.revoke_token(jti, exp)

    def issue_ws_ticket(self, user: dict[str, Any], *, ttl_s: int = 30) -> str:
        now = time.monotonic()
        ticket = secrets.token_urlsafe(32)
        expires_at = now + max(5, int(ttl_s))
        with self._lock:
            expired = [k for k, (_uid, exp) in self._ws_tickets.items() if exp <= now]
            for k in expired:
                self._ws_tickets.pop(k, None)
            self._ws_tickets[ticket] = (str(user["id"]), expires_at)
        return ticket

    def consume_ws_ticket(self, ticket: str) -> dict[str, Any] | None:
        if not ticket:
            return None
        now = time.monotonic()
        with self._lock:
            entry = self._ws_tickets.pop(ticket, None)
        if entry is None:
            return None
        user_id, expires_at = entry
        if expires_at <= now:
            return None
        user_row = self._db.query_one("SELECT * FROM users WHERE id = ?", (user_id,))
        if user_row is None or not bool(user_row["is_active"]):
            return None
        return _public_user(user_row)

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
        if len(password) < _MIN_PASSWORD_LEN:
            raise ValueError(f"password must be at least {_MIN_PASSWORD_LEN} characters")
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

    def change_password(
        self,
        user_id: str,
        current_password: str,
        new_password: str,
    ) -> None:
        if len(new_password) < _MIN_PASSWORD_LEN:
            raise ValueError(f"New password must be at least {_MIN_PASSWORD_LEN} characters")
        row = self._db.query_one("SELECT * FROM users WHERE id = ?", (user_id,))
        if row is None:
            raise KeyError("User not found")
        if not verify_password(current_password, str(row["password_hash"])):
            raise PermissionError("Current password is incorrect")
        now = utc_now_iso()
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?",
                (hash_password(new_password), now, user_id),
            )

    def reset_password(self, target_user_id: str, new_password: str) -> dict[str, Any]:
        if len(new_password) < _MIN_PASSWORD_LEN:
            raise ValueError(f"New password must be at least {_MIN_PASSWORD_LEN} characters")
        existing = self._db.query_one("SELECT * FROM users WHERE id = ?", (target_user_id,))
        if existing is None:
            raise KeyError(f"Unknown user_id: {target_user_id}")
        now = utc_now_iso()
        with self._db.transaction() as conn:
            conn.execute(
                "UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?",
                (hash_password(new_password), now, target_user_id),
            )
            row = conn.execute("SELECT * FROM users WHERE id = ?", (target_user_id,)).fetchone()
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
    user, jti, exp = verified
    request.state.auth_jti = jti
    request.state.auth_exp = exp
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
    "LoginRateLimiter",
    "extract_client_ip",
    "get_auth_service",
    "get_current_user",
    "require_admin",
]
