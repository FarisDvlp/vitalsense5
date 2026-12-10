"""FastAPI entrypoint and REST API routes for VitalSense5 Web Backend."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal
import uuid

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
import httpx
from pydantic import BaseModel, Field

from .auth import AuthService, get_auth_service, get_current_user, require_admin
from .db import WebDatabase, utc_now_iso
from .esp32_pipeline import DeviceStreamHub
from .weblab_forwarder import WebLabForwarder
from .ws_routes import ws_router

_REPO_ROOT = Path(__file__).resolve().parents[2]
_ASSETS_DIR = _REPO_ROOT / "assets"
_FRONTEND_DIR = _REPO_ROOT / "web" / "frontend"


class LoginRequest(BaseModel):
    username: str
    password: str


class CreateUserRequest(BaseModel):
    username: str
    password: str
    full_name: str
    role: Literal["admin", "operator"] = "operator"


class SetUserActiveRequest(BaseModel):
    is_active: bool


class RegisterDeviceRequest(BaseModel):
    device_id: str
    device_type: Literal["rpi5", "esp32_s3"] = "rpi5"
    label: str | None = None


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


_ENTITY_SORT_ORDER: dict[str, int] = {
    "patient": 0,
    "measurement_session": 1,
    "vital_measurement": 2,
}


def create_web_app(
    *,
    db_path: str | Path | None = None,
    weblab_transport: httpx.AsyncBaseTransport | None = None,
) -> FastAPI:
    """Build and configure the VitalSense5 FastAPI application."""
    app = FastAPI(
        title="VitalSense5 Web Backend",
        version="0.1.0",
        description="Multi-device PPG monitoring, cloud sync, and Web Lab forwarding API.",
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    db = WebDatabase(db_path=db_path)
    app.state.db = db
    app.state.auth_service = AuthService(db)
    app.state.weblab_forwarder = WebLabForwarder(db, transport=weblab_transport)
    app.state.stream_hub = DeviceStreamHub()

    app.include_router(ws_router)

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "timestamp": utc_now_iso()}

    # ------------------------------------------------------------------
    # Authentication & Admin User Management
    # ------------------------------------------------------------------

    @app.post("/api/auth/login")
    def login(
        body: LoginRequest,
        auth_svc: AuthService = Depends(get_auth_service),
    ) -> dict[str, Any]:
        res = auth_svc.login(body.username, body.password)
        if res is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid username or password, or inactive account",
            )
        return res

    @app.post("/api/auth/logout")
    def logout(
        request: Request,
        _user: dict[str, Any] = Depends(get_current_user),
        auth_svc: AuthService = Depends(get_auth_service),
    ) -> dict[str, Any]:
        jti = getattr(request.state, "auth_jti", "")
        auth_svc.logout(jti)
        return {"ok": True}

    @app.get("/api/auth/me")
    def auth_me(user: dict[str, Any] = Depends(get_current_user)) -> dict[str, Any]:
        return user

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

    # ------------------------------------------------------------------
    # Devices
    # ------------------------------------------------------------------

    @app.get("/api/devices")
    def list_devices(_user: dict[str, Any] = Depends(get_current_user)) -> list[dict[str, Any]]:
        rows = db.query_all("SELECT * FROM devices ORDER BY updated_at DESC")
        for r in rows:
            r["is_online"] = bool(r["is_online"])
            r["uart_connected"] = bool(r["uart_connected"])
            r["esp32_connected"] = bool(r["esp32_connected"])
        return rows

    @app.post("/api/devices/register")
    def register_device(
        body: RegisterDeviceRequest,
        _user: dict[str, Any] = Depends(get_current_user),
    ) -> dict[str, Any]:
        row = db.upsert_device(
            device_id=body.device_id.strip(),
            device_type=body.device_type,
            label=body.label,
            is_online=True,
        )
        row["is_online"] = bool(row["is_online"])
        row["uart_connected"] = bool(row["uart_connected"])
        row["esp32_connected"] = bool(row["esp32_connected"])
        return row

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
        _user: dict[str, Any] = Depends(get_current_user),
    ) -> dict[str, Any]:
        if not db.delete_patient(patient_id):
            raise HTTPException(status_code=404, detail="Patient not found")
        return {"ok": True}

    # ------------------------------------------------------------------
    # Multi-Device Measurement Sessions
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

    # ------------------------------------------------------------------
    # Raspberry Pi Outbox Sync Ingest (Idempotent)
    # ------------------------------------------------------------------

    @app.post("/api/sync/batch")
    def sync_batch(
        body: SyncBatchRequest,
        background_tasks: BackgroundTasks,
    ) -> dict[str, Any]:
        db.upsert_device(
            device_id=body.device_id,
            device_type=body.device_type,
            label=body.label,
            is_online=True,
            battery_pct=body.battery_pct,
            uart_connected=body.uart_connected,
            esp32_connected=body.esp32_connected,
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
    # Web Lab Forwarder (Admin Only)
    # ------------------------------------------------------------------

    @app.get("/api/weblab/config")
    def get_weblab_config(
        _admin: dict[str, Any] = Depends(require_admin),
    ) -> dict[str, Any]:
        return db.get_weblab_config()

    @app.put("/api/weblab/config")
    def update_weblab_config(
        body: WebLabConfigUpdateRequest,
        _admin: dict[str, Any] = Depends(require_admin),
    ) -> dict[str, Any]:
        return db.update_weblab_config(
            enabled=body.enabled,
            target_url=body.target_url,
            api_key=body.api_key,
        )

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
