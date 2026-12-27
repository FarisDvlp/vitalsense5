"""FastAPI entrypoint and REST API routes for VitalSense5 Web Backend."""

from __future__ import annotations

from contextlib import asynccontextmanager
import json
import logging
import os
from pathlib import Path
import time
from typing import Any, Literal
import uuid

from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
import httpx
from pydantic import BaseModel, Field

from .auth import (
    AuthService,
    LoginRateLimiter,
    extract_client_ip,
    get_auth_service,
    get_current_user,
    require_admin,
)
from .db import WebDatabase, utc_now_iso
from .esp32_pipeline import DeviceStreamHub
from .weblab_forwarder import WebLabForwarder, validate_weblab_target_url
from .ws_routes import ws_router

_REPO_ROOT = Path(__file__).resolve().parents[2]
_ASSETS_DIR = _REPO_ROOT / "assets"
_FRONTEND_DIR = _REPO_ROOT / "web" / "frontend"


class _JsonLogFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": utc_now_iso(),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, separators=(",", ":"))


def _configure_logging(is_prod: bool) -> None:
    if not is_prod:
        return
    root = logging.getLogger()
    if not root.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(_JsonLogFormatter())
        root.addHandler(handler)
        root.setLevel(logging.INFO)
    else:
        for handler in root.handlers:
            if not isinstance(handler.formatter, _JsonLogFormatter):
                handler.setFormatter(_JsonLogFormatter())


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return default


def _public_device(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "device_id": str(row["device_id"]),
        "device_type": str(row["device_type"]),
        "label": str(row["label"]),
        "is_online": bool(row["is_online"]),
        "battery_pct": int(row["battery_pct"]),
        "uart_connected": bool(row["uart_connected"]),
        "esp32_connected": bool(row["esp32_connected"]),
        "has_api_key": bool(row.get("api_key_hash")),
        "api_key_prefix": row.get("api_key_prefix") or "",
        "key_created_at": row.get("key_created_at"),
        "last_seen_at": row.get("last_seen_at"),
        "updated_at": str(row["updated_at"]),
    }


def _mask_secret(value: str) -> str:
    clean = str(value or "").strip()
    if not clean:
        return ""
    if len(clean) <= 4:
        return "****"
    return f"{'*' * min(12, len(clean) - 4)}{clean[-4:]}"


class LoginRequest(BaseModel):
    username: str
    password: str


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str = Field(..., min_length=8)


class ResetPasswordRequest(BaseModel):
    new_password: str = Field(..., min_length=8)


class CreateUserRequest(BaseModel):
    username: str
    password: str = Field(..., min_length=8)
    full_name: str
    role: Literal["admin", "operator"] = "operator"


class SetUserActiveRequest(BaseModel):
    is_active: bool


class RegisterDeviceRequest(BaseModel):
    device_id: str = Field(..., min_length=1, max_length=128)
    device_type: Literal["rpi5", "esp32_s3"] = "rpi5"
    label: str | None = None
    generate_api_key: bool = True


class RenameDeviceRequest(BaseModel):
    label: str = Field(..., min_length=1, max_length=128)


class PatientPayload(BaseModel):
    name: str = Field(..., min_length=1)
    age: int = Field(..., ge=1, le=120)
    height_cm: int = Field(..., ge=30, le=250)
    weight_kg: int = Field(..., ge=1, le=300)
    gender: Literal["Male", "Female"] = "Male"


class SessionStartRequest(BaseModel):
    device_id: str = Field(..., min_length=1)
    patient_id: str = Field(..., min_length=1)


class SessionSaveRequest(BaseModel):
    prv_ms: float | None = None
    prv_mean_ms: float | None = None
    prv_sdnn_ms: float | None = None
    prv_pnn50_pct: float | None = None
    prv_lf_ms2: float | None = None
    prv_hf_ms2: float | None = None
    prv_lf_hf_ratio: float | None = None
    rr_brpm: float | None = None
    pi_percent: float | None = None
    spo2_percent: float | None = None
    sbp_mmhg: int | None = None
    dbp_mmhg: int | None = None
    bpm: int | None = None
    sqi: float | None = None
    waveform_samples: list[float] | None = None
    notes: str = ""


class SessionFinishRequest(BaseModel):
    notes: str = ""


class SyncOutboxItem(BaseModel):
    id: str
    entity_type: str
    entity_id: str
    operation: str
    payload_json: str | dict[str, Any]


class SyncBatchRequest(BaseModel):
    device_id: str = "rpi5-main"
    device_type: Literal["rpi5", "esp32_s3"] = "rpi5"
    label: str | None = None
    battery_pct: int = 95
    uart_connected: bool = True
    esp32_connected: bool = True
    items: list[SyncOutboxItem] = Field(default_factory=list)


class WebLabConfigUpdateRequest(BaseModel):
    enabled: bool
    target_url: str = ""
    api_key: str = ""
    clear_api_key: bool = False


_ENTITY_SORT_ORDER: dict[str, int] = {
    "patient": 0,
    "measurement_session": 1,
    "vital_measurement": 2,
}


def create_web_app(
    *,
    db_path: str | Path | None = None,
    weblab_transport: httpx.AsyncBaseTransport | None = None,
    env: str | None = None,
    secret_key: str | None = None,
    admin_username: str | None = None,
    admin_password: str | None = None,
    require_device_auth: bool | None = None,
    require_dashboard_ws_auth: bool | None = None,
    allowed_origins: list[str] | None = None,
    enable_docs: bool | None = None,
    allow_private_weblab_urls: bool | None = None,
    login_max_attempts: int = 10,
    login_window_s: int = 300,
) -> FastAPI:
    """Build and configure the VitalSense5 FastAPI application."""
    resolved_env = (env or os.environ.get("VITALSENSE5_ENV", "development")).strip().lower()
    is_prod = resolved_env == "production"
    _configure_logging(is_prod)

    resolved_enable_docs = (
        bool(enable_docs)
        if enable_docs is not None
        else _env_bool("VITALSENSE5_ENABLE_DOCS", not is_prod)
    )
    resolved_require_device_auth = (
        bool(require_device_auth)
        if require_device_auth is not None
        else _env_bool("VITALSENSE5_REQUIRE_DEVICE_AUTH", is_prod)
    )
    resolved_require_dashboard_ws_auth = (
        bool(require_dashboard_ws_auth)
        if require_dashboard_ws_auth is not None
        else _env_bool("VITALSENSE5_REQUIRE_DASHBOARD_WS_AUTH", is_prod)
    )
    resolved_allow_private_weblab = (
        bool(allow_private_weblab_urls)
        if allow_private_weblab_urls is not None
        else _env_bool("VITALSENSE5_WEBLAB_ALLOW_PRIVATE_URLS", not is_prod)
    )

    if allowed_origins is not None:
        resolved_origins = list(allowed_origins)
    else:
        raw_origins = os.environ.get("VITALSENSE5_ALLOWED_ORIGINS", "").strip()
        if raw_origins:
            resolved_origins = [o.strip() for o in raw_origins.split(",") if o.strip()]
        elif is_prod:
            resolved_origins = ["https://vitalsense5.web.id", "https://www.vitalsense5.web.id"]
        else:
            resolved_origins = ["*"]

    db = WebDatabase(
        db_path=db_path,
        env=resolved_env,
        admin_username=admin_username,
        admin_password=admin_password,
    )
    auth_service = AuthService(db, secret=secret_key, env=resolved_env)
    weblab_forwarder = WebLabForwarder(
        db,
        transport=weblab_transport,
        env=resolved_env,
        allow_private_urls=resolved_allow_private_weblab,
    )
    stream_hub = DeviceStreamHub()
    login_limiter = LoginRateLimiter(max_attempts=login_max_attempts, window_s=login_window_s)

    @asynccontextmanager
    async def _lifespan(_app: FastAPI):
        db.reset_all_devices_offline()
        db.prune_expired_revocations(int(time.time()))
        try:
            yield
        finally:
            db.flush_and_close()

    app = FastAPI(
        title="VitalSense5 Web Backend",
        version="0.2.0",
        description="Multi-device PPG monitoring, cloud sync, and Web Lab forwarding API.",
        docs_url="/docs" if resolved_enable_docs else None,
        redoc_url="/redoc" if resolved_enable_docs else None,
        openapi_url="/openapi.json" if resolved_enable_docs else None,
        lifespan=_lifespan,
    )

    allow_creds = "*" not in resolved_origins
    app.add_middleware(
        CORSMiddleware,
        allow_origins=resolved_origins,
        allow_credentials=allow_creds,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def _security_headers_middleware(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        if request.url.path.startswith("/api/"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    app.state.env = resolved_env
    app.state.db = db
    app.state.auth_service = auth_service
    app.state.weblab_forwarder = weblab_forwarder
    app.state.stream_hub = stream_hub
    app.state.login_limiter = login_limiter
    app.state.require_device_auth = resolved_require_device_auth
    app.state.require_dashboard_ws_auth = resolved_require_dashboard_ws_auth
    app.state.allow_private_weblab_urls = resolved_allow_private_weblab

    app.include_router(ws_router)

    @app.get("/health", include_in_schema=False)
    def root_health() -> Response:
        if not db.ping():
            return JSONResponse(status_code=503, content={"status": "error"})
        return JSONResponse(status_code=200, content={"status": "ok"})

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "timestamp": utc_now_iso()}

    @app.get("/favicon.ico", include_in_schema=False)
    def favicon() -> Response:
        icon_path = _ASSETS_DIR / "icons" / "vs5_logo.svg"
        if icon_path.is_file():
            return FileResponse(str(icon_path), media_type="image/svg+xml")
        return Response(status_code=204)

    # ------------------------------------------------------------------
    # Authentication & Admin User Management
    # ------------------------------------------------------------------

    @app.post("/api/auth/login")
    def login(
        body: LoginRequest,
        request: Request,
        auth_svc: AuthService = Depends(get_auth_service),
    ) -> dict[str, Any]:
        ip_key = f"ip:{extract_client_ip(request)}"
        usr_key = f"usr:{body.username.strip().lower()}"
        retry_after = login_limiter.check(ip_key, usr_key)
        if retry_after > 0:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many failed login attempts. Try again later.",
                headers={"Retry-After": str(retry_after)},
            )
        res = auth_svc.login(body.username, body.password)
        if res is None:
            login_limiter.record_failure(ip_key, usr_key)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid username or password, or inactive account",
            )
        login_limiter.reset(ip_key, usr_key)
        return res

    @app.post("/api/auth/logout")
    def logout(
        request: Request,
        _user: dict[str, Any] = Depends(get_current_user),
        auth_svc: AuthService = Depends(get_auth_service),
    ) -> dict[str, Any]:
        jti = getattr(request.state, "auth_jti", "")
        exp = getattr(request.state, "auth_exp", None)
        auth_svc.logout(jti, expires_at=exp)
        return {"ok": True}

    @app.get("/api/auth/me")
    def auth_me(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
        return user

    @app.post("/api/auth/change-password")
    def change_password(
        body: ChangePasswordRequest,
        user: dict[str, Any] = Depends(get_current_user),
        auth_svc: AuthService = Depends(get_auth_service),
    ) -> dict[str, Any]:
        try:
            auth_svc.change_password(
                str(user["id"]),
                body.current_password,
                body.new_password,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"ok": True}

    @app.post("/api/auth/ws-ticket")
    def issue_ws_ticket(
        user: dict[str, Any] = Depends(get_current_user),
        auth_svc: AuthService = Depends(get_auth_service),
    ) -> dict[str, Any]:
        ttl_s = 30
        ticket = auth_svc.issue_ws_ticket(user, ttl_s=ttl_s)
        return {"ticket": ticket, "expires_in_s": ttl_s}

    @app.get("/api/users")
    def list_users(
        _admin: dict[str, Any] = Depends(require_admin),
        auth_svc: AuthService = Depends(get_auth_service),
    ) -> list[dict[str, Any]]:
        return auth_svc.list_users()

    @app.post("/api/users", status_code=status.HTTP_201_CREATED)
    def create_user(
        body: CreateUserRequest,
        _admin: dict[str, Any] = Depends(require_admin),
        auth_svc: AuthService = Depends(get_auth_service),
    ) -> dict[str, Any]:
        try:
            return auth_svc.create_user(
                username=body.username,
                password=body.password,
                full_name=body.full_name,
                role=body.role,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.patch("/api/users/{user_id}/active")
    def set_user_active(
        user_id: str,
        body: SetUserActiveRequest,
        admin: dict[str, Any] = Depends(require_admin),
        auth_svc: AuthService = Depends(get_auth_service),
    ) -> dict[str, Any]:
        if user_id == admin["id"] and not body.is_active:
            raise HTTPException(status_code=400, detail="Cannot deactivate self")
        try:
            return auth_svc.set_user_active(user_id, body.is_active)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/users/{user_id}/reset-password")
    def reset_user_password(
        user_id: str,
        body: ResetPasswordRequest,
        _admin: dict[str, Any] = Depends(require_admin),
        auth_svc: AuthService = Depends(get_auth_service),
    ) -> dict[str, Any]:
        try:
            return auth_svc.reset_password(user_id, body.new_password)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # ------------------------------------------------------------------
    # Devices & Per-Device API Keys
    # ------------------------------------------------------------------

    @app.get("/api/devices")
    def list_devices(_user: dict[str, Any] = Depends(get_current_user)) -> list[dict[str, Any]]:
        rows = db.query_all("SELECT * FROM devices ORDER BY updated_at DESC")
        return [_public_device(r) for r in rows]

    @app.post("/api/devices/register")
    def register_device(
        body: RegisterDeviceRequest,
        _admin: dict[str, Any] = Depends(require_admin),
    ) -> dict[str, Any]:
        dev_id = body.device_id.strip()
        if not dev_id:
            raise HTTPException(status_code=400, detail="device_id is required")
        existing = db.query_one("SELECT device_id, api_key_hash FROM devices WHERE device_id = ?", (dev_id,))
        row = db.upsert_device(
            device_id=dev_id,
            device_type=body.device_type,
            label=body.label,
            is_online=None,
            touch_last_seen=False,
        )
        plaintext_key: str | None = None
        if body.generate_api_key and (existing is None or not existing.get("api_key_hash")):
            row, plaintext_key = db.set_device_api_key(dev_id)
        out = _public_device(row)
        if plaintext_key is not None:
            out["api_key"] = plaintext_key
        return out

    @app.post("/api/devices/{device_id}/rotate-key")
    def rotate_device_key(
        device_id: str,
        _admin: dict[str, Any] = Depends(require_admin),
    ) -> dict[str, Any]:
        try:
            row, plaintext_key = db.set_device_api_key(device_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        out = _public_device(row)
        out["api_key"] = plaintext_key
        return out

    @app.delete("/api/devices/{device_id}/key")
    def revoke_device_key(
        device_id: str,
        _admin: dict[str, Any] = Depends(require_admin),
    ) -> dict[str, Any]:
        try:
            row = db.revoke_device_api_key(device_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return _public_device(row)

    @app.patch("/api/devices/{device_id}")
    def rename_device(
        device_id: str,
        body: RenameDeviceRequest,
        _admin: dict[str, Any] = Depends(require_admin),
    ) -> dict[str, Any]:
        try:
            row = db.rename_device(device_id, body.label)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return _public_device(row)

    @app.delete("/api/devices/{device_id}")
    def delete_device(
        device_id: str,
        _admin: dict[str, Any] = Depends(require_admin),
    ) -> dict[str, Any]:
        if not db.delete_device(device_id):
            raise HTTPException(status_code=404, detail="Device not found")
        return {"ok": True}

    # ------------------------------------------------------------------
    # Patients
    # ------------------------------------------------------------------

    @app.get("/api/patients")
    def list_patients(_user: dict[str, Any] = Depends(get_current_user)) -> list[dict[str, Any]]:
        return db.query_all("SELECT * FROM patients ORDER BY created_at ASC")

    @app.post("/api/patients", status_code=status.HTTP_201_CREATED)
    def create_patient(
        body: PatientPayload,
        user: dict[str, Any] = Depends(get_current_user),
    ) -> dict[str, Any]:
        return db.upsert_patient(
            {
                "id": str(uuid.uuid4()),
                "name": body.name,
                "age": body.age,
                "height_cm": body.height_cm,
                "weight_kg": body.weight_kg,
                "gender": body.gender,
                "created_by_user_id": user["id"],
            }
        )

    @app.put("/api/patients/{patient_id}")
    def update_patient(
        patient_id: str,
        body: PatientPayload,
        _user: dict[str, Any] = Depends(get_current_user),
    ) -> dict[str, Any]:
        existing = db.query_one("SELECT * FROM patients WHERE id = ?", (patient_id,))
        if existing is None:
            raise HTTPException(status_code=404, detail="Patient not found")
        return db.upsert_patient(
            {
                "id": patient_id,
                "name": body.name,
                "age": body.age,
                "height_cm": body.height_cm,
                "weight_kg": body.weight_kg,
                "gender": body.gender,
                "created_at": existing["created_at"],
            }
        )

    @app.delete("/api/patients/{patient_id}")
    def delete_patient(
        patient_id: str,
        _admin: dict[str, Any] = Depends(require_admin),
    ) -> dict[str, Any]:
        if not db.delete_patient(patient_id):
            raise HTTPException(status_code=404, detail="Patient not found")
        return {"ok": True}

    # ------------------------------------------------------------------
    # Multi-Device Measurement Sessions & Paginated History
    # ------------------------------------------------------------------

    @app.post("/api/sessions/start", status_code=status.HTTP_201_CREATED)
    def start_session(
        body: SessionStartRequest,
        user: dict[str, Any] = Depends(get_current_user),
    ) -> dict[str, Any]:
        pat = db.query_one("SELECT id FROM patients WHERE id = ?", (body.patient_id,))
        if pat is None:
            raise HTTPException(status_code=404, detail="Patient not found")
        now = utc_now_iso()
        return db.upsert_session(
            {
                "id": str(uuid.uuid4()),
                "device_id": body.device_id.strip(),
                "patient_id": body.patient_id,
                "operator_user_id": user["id"],
                "status": "active",
                "started_at": now,
                "updated_at": now,
            }
        )

    @app.post("/api/sessions/{session_id}/save", status_code=status.HTTP_201_CREATED)
    def save_session_snapshot(
        session_id: str,
        body: SessionSaveRequest,
        user: dict[str, Any] = Depends(get_current_user),
    ) -> dict[str, Any]:
        sess = db.query_one(
            "SELECT * FROM measurement_sessions WHERE id = ?", (session_id,)
        )
        if sess is None:
            raise HTTPException(status_code=404, detail="Session not found")
        if sess["status"] != "active":
            raise HTTPException(status_code=400, detail="Session is not active")

        now = utc_now_iso()
        wf_json = (
            json.dumps(body.waveform_samples, separators=(",", ":"))
            if body.waveform_samples is not None
            else None
        )
        return db.upsert_measurement(
            {
                "id": str(uuid.uuid4()),
                "session_id": session_id,
                "device_id": sess["device_id"],
                "patient_id": sess["patient_id"],
                "operator_user_id": user["id"],
                "record_type": "manual_save",
                "prv_ms": body.prv_ms,
                "prv_mean_ms": body.prv_mean_ms,
                "prv_sdnn_ms": body.prv_sdnn_ms,
                "prv_pnn50_pct": body.prv_pnn50_pct,
                "prv_lf_ms2": body.prv_lf_ms2,
                "prv_hf_ms2": body.prv_hf_ms2,
                "prv_lf_hf_ratio": body.prv_lf_hf_ratio,
                "rr_brpm": body.rr_brpm,
                "pi_percent": body.pi_percent,
                "spo2_percent": body.spo2_percent,
                "sbp_mmhg": body.sbp_mmhg,
                "dbp_mmhg": body.dbp_mmhg,
                "bpm": body.bpm,
                "sqi": body.sqi,
                "waveform_json": wf_json,
                "notes": body.notes.strip(),
                "recorded_at": now,
                "updated_at": now,
            }
        )

    @app.post("/api/sessions/{session_id}/cancel")
    def cancel_session(
        session_id: str,
        _user: dict[str, Any] = Depends(get_current_user),
    ) -> dict[str, Any]:
        sess = db.query_one(
            "SELECT * FROM measurement_sessions WHERE id = ?", (session_id,)
        )
        if sess is None:
            raise HTTPException(status_code=404, detail="Session not found")
        now = utc_now_iso()
        return db.upsert_session(
            {
                **sess,
                "status": "cancelled",
                "finished_at": now,
                "updated_at": now,
            }
        )

    @app.post("/api/sessions/{session_id}/finish")
    def finish_session(
        session_id: str,
        background_tasks: BackgroundTasks,
        body: SessionFinishRequest = SessionFinishRequest(),
        _user: dict[str, Any] = Depends(get_current_user),
    ) -> dict[str, Any]:
        sess = db.query_one(
            "SELECT * FROM measurement_sessions WHERE id = ?", (session_id,)
        )
        if sess is None:
            raise HTTPException(status_code=404, detail="Session not found")
        now = utc_now_iso()
        clean_notes = body.notes.strip()
        finished = db.upsert_session(
            {
                **sess,
                "status": "finished",
                "notes": clean_notes or sess.get("notes", ""),
                "finished_at": now,
                "updated_at": now,
            }
        )
        forwarder: WebLabForwarder = app.state.weblab_forwarder
        payload = forwarder.build_measurement_payload(session_id=session_id, session=finished)
        background_tasks.add_task(
            forwarder.forward_measurement,
            session_id=session_id,
            measurement_id=payload.get("measurement_id"),
            payload=payload,
        )
        return finished

    @app.get("/api/sessions")
    def list_sessions(
        patient_id: str | None = None,
        device_id: str | None = None,
        _user: dict[str, Any] = Depends(get_current_user),
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if patient_id:
            clauses.append("patient_id = ?")
            params.append(patient_id)
        if device_id:
            clauses.append("device_id = ?")
            params.append(device_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return db.query_all(
            f"SELECT * FROM measurement_sessions {where} ORDER BY started_at DESC",
            tuple(params),
        )

    @app.get("/api/sessions/{session_id}/measurements")
    def list_session_measurements(
        session_id: str,
        _user: dict[str, Any] = Depends(get_current_user),
    ) -> list[dict[str, Any]]:
        return db.query_all(
            "SELECT * FROM vital_measurements WHERE session_id = ? ORDER BY recorded_at ASC",
            (session_id,),
        )

    @app.get("/api/history")
    def list_history(
        patient_id: str | None = None,
        device_id: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        limit: int = 50,
        offset: int = 0,
        _user: dict[str, Any] = Depends(get_current_user),
    ) -> dict[str, Any]:
        return db.list_history(
            patient_id=patient_id or None,
            device_id=device_id or None,
            date_from=date_from or None,
            date_to=date_to or None,
            limit=limit,
            offset=offset,
        )

    # ------------------------------------------------------------------
    # Raspberry Pi Outbox Sync Ingest (Idempotent, Per-Device Key Auth)
    # ------------------------------------------------------------------

    @app.post("/api/sync/batch")
    def sync_batch(
        body: SyncBatchRequest,
        background_tasks: BackgroundTasks,
        x_device_key: str | None = Header(default=None, alias="X-Device-Key"),
    ) -> dict[str, Any]:
        if app.state.require_device_auth:
            if not db.verify_device_api_key(body.device_id, x_device_key or ""):
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid or missing device API key",
                )

        # Preserve live WS streaming status (is_online=None): HTTP batch sync updates
        # last_seen_at/battery/hardware flags without falsely reporting "Acquiring live".
        db.upsert_device(
            device_id=body.device_id,
            device_type=body.device_type,
            label=body.label,
            is_online=None,
            battery_pct=body.battery_pct,
            uart_connected=body.uart_connected,
            esp32_connected=body.esp32_connected,
            touch_last_seen=True,
        )

        ordered = sorted(
            body.items,
            key=lambda item: _ENTITY_SORT_ORDER.get(item.entity_type, 99),
        )
        accepted_ids: list[str] = []
        skipped_ids: list[str] = []
        forwarder: WebLabForwarder = app.state.weblab_forwarder
        finished_sessions_to_forward: list[str] = []

        for item in ordered:
            payload = (
                json.loads(item.payload_json)
                if isinstance(item.payload_json, str)
                else dict(item.payload_json)
            )
            try:
                if item.entity_type == "patient":
                    if item.operation == "delete":
                        db.delete_patient(item.entity_id)
                    else:
                        db.upsert_patient(payload)
                    accepted_ids.append(item.id)
                elif item.entity_type == "measurement_session":
                    sess = db.upsert_session(payload)
                    accepted_ids.append(item.id)
                    if sess.get("status") == "finished":
                        finished_sessions_to_forward.append(str(sess["id"]))
                elif item.entity_type == "vital_measurement":
                    db.upsert_measurement(payload)
                    accepted_ids.append(item.id)
                else:
                    skipped_ids.append(item.id)
            except Exception:
                skipped_ids.append(item.id)

        for sid in dict.fromkeys(finished_sessions_to_forward):
            fwd_payload = forwarder.build_measurement_payload(session_id=sid)
            background_tasks.add_task(
                forwarder.forward_measurement,
                session_id=sid,
                measurement_id=fwd_payload.get("measurement_id"),
                payload=fwd_payload,
            )

        return {"accepted_ids": accepted_ids, "skipped_ids": skipped_ids}

    # ------------------------------------------------------------------
    # Web Lab Forwarder (Admin Only, Masked Key, SSRF Guard)
    # ------------------------------------------------------------------

    @app.get("/api/weblab/config")
    def get_weblab_config(
        _admin: dict[str, Any] = Depends(require_admin),
    ) -> dict[str, Any]:
        cfg = db.get_weblab_config()
        stored_key = str(cfg.get("api_key") or "")
        return {
            "id": cfg.get("id", 1),
            "enabled": bool(cfg.get("enabled")),
            "target_url": str(cfg.get("target_url") or ""),
            "api_key": "",
            "api_key_configured": bool(stored_key),
            "api_key_masked": _mask_secret(stored_key),
            "updated_at": cfg.get("updated_at"),
        }

    @app.put("/api/weblab/config")
    def update_weblab_config(
        body: WebLabConfigUpdateRequest,
        _admin: dict[str, Any] = Depends(require_admin),
    ) -> dict[str, Any]:
        try:
            validated_url = validate_weblab_target_url(
                body.target_url,
                env=app.state.env,
                allow_private=app.state.allow_private_weblab_urls,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        existing = db.get_weblab_config()
        if body.clear_api_key:
            resolved_key = ""
        elif body.api_key.strip():
            resolved_key = body.api_key.strip()
        else:
            resolved_key = str(existing.get("api_key") or "")

        saved = db.update_weblab_config(
            enabled=body.enabled,
            target_url=validated_url,
            api_key=resolved_key,
        )
        return {
            "id": saved.get("id", 1),
            "enabled": bool(saved.get("enabled")),
            "target_url": str(saved.get("target_url") or ""),
            "api_key": "",
            "api_key_configured": bool(resolved_key),
            "api_key_masked": _mask_secret(resolved_key),
            "updated_at": saved.get("updated_at"),
        }

    @app.get("/api/weblab/logs")
    def get_weblab_logs(
        limit: int = 100,
        _admin: dict[str, Any] = Depends(require_admin),
    ) -> list[dict[str, Any]]:
        return app.state.weblab_forwarder.list_logs(limit=limit)

    @app.post("/api/weblab/retry/{log_id}")
    async def retry_weblab_log(
        log_id: str,
        _admin: dict[str, Any] = Depends(require_admin),
    ) -> dict[str, Any]:
        try:
            return await app.state.weblab_forwarder.retry_log(log_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    if _ASSETS_DIR.is_dir():
        app.mount("/assets", StaticFiles(directory=str(_ASSETS_DIR)), name="assets")
    if _FRONTEND_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=str(_FRONTEND_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    def serve_frontend_index() -> FileResponse:
        return FileResponse(str(_FRONTEND_DIR / "index.html"))

    return app


app = create_web_app()

__all__ = ["app", "create_web_app"]
