"""Integration & unit tests for VitalSense5 Web Backend, Cloud Sync, ESP32 WS, and Web Lab Forwarder."""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
import httpx

from vitalsense5.backend import CloudSyncWorker
from vitalsense5.contracts import CloudState, Gender, VitalSnapshot
from vitalsense5.storage import (
    SQLiteAuthStore,
    SQLiteDatabase,
    SQLitePatientStore,
    SQLiteSessionCommandHandler,
)
from web.backend.app import create_web_app


def _login_headers(client: TestClient, username: str, password: str) -> dict[str, str]:
    resp = client.post("/api/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.text
    token = resp.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def test_web_auth_me_logout_and_admin_rbac(tmp_path: Path) -> None:
    app = create_web_app(db_path=tmp_path / "web_auth.db")
    with TestClient(app) as client:
        assert client.get("/api/health").status_code == 200
        assert client.get("/api/auth/me").status_code == 401

        admin_hdr = _login_headers(client, "admin", "admin1234")
        me_resp = client.get("/api/auth/me", headers=admin_hdr)
        assert me_resp.status_code == 200
        assert me_resp.json()["username"] == "admin"
        assert me_resp.json()["role"] == "admin"

        # Admin creates an operator account
        op_resp = client.post(
            "/api/users",
            headers=admin_hdr,
            json={
                "username": "op_web",
                "password": "oppass123",
                "full_name": "Web Operator",
                "role": "operator",
            },
        )
        assert op_resp.status_code == 201
        op_id = op_resp.json()["id"]

        # Operator cannot access admin-only /api/users or /api/weblab/config
        op_hdr = _login_headers(client, "op_web", "oppass123")
        assert client.get("/api/users", headers=op_hdr).status_code == 403
        assert client.get("/api/weblab/config", headers=op_hdr).status_code == 403
        assert (
            client.put(
                "/api/weblab/config",
                headers=op_hdr,
                json={"enabled": True, "target_url": "https://lab.example/hook", "api_key": "k"},
            ).status_code
            == 403
        )

        # Admin can view weblab config and deactivate/reactivate user
        assert client.get("/api/weblab/config", headers=admin_hdr).status_code == 200
        deact = client.patch(
            f"/api/users/{op_id}/active",
            headers=admin_hdr,
            json={"is_active": False},
        )
        assert deact.status_code == 200
        assert deact.json()["is_active"] is False

        # Logout revokes bearer token
        assert client.post("/api/auth/logout", headers=admin_hdr).status_code == 200
        assert client.get("/api/auth/me", headers=admin_hdr).status_code == 401


def test_web_patients_and_multi_device_sessions(tmp_path: Path) -> None:
    app = create_web_app(db_path=tmp_path / "web_sessions.db")
    with TestClient(app) as client:
        hdr = _login_headers(client, "admin", "admin1234")

        # Register two devices
        assert (
            client.post(
                "/api/devices/register",
                headers=hdr,
                json={"device_id": "rpi5-main", "device_type": "rpi5", "label": "Bedside RPi5"},
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/api/devices/register",
                headers=hdr,
                json={"device_id": "esp32-s3-02", "device_type": "esp32_s3", "label": "ESP32 Node"},
            ).status_code
            == 200
        )
        devices = client.get("/api/devices", headers=hdr).json()
        assert {d["device_id"] for d in devices} == {"rpi5-main", "esp32-s3-02"}

        # Patient CRUD
        pat = client.post(
            "/api/patients",
            headers=hdr,
            json={
                "name": "Andi Wijaya",
                "age": 38,
                "height_cm": 172,
                "weight_kg": 70,
                "gender": "Male",
            },
        ).json()
        pid = pat["id"]
        assert client.put(
            f"/api/patients/{pid}",
            headers=hdr,
            json={
                "name": "Andi W.",
                "age": 39,
                "height_cm": 172,
                "weight_kg": 71,
                "gender": "Male",
            },
        ).json()["name"] == "Andi W."

        # Start, save with notes, and finish session on esp32-s3-02
        s1 = client.post(
            "/api/sessions/start",
            headers=hdr,
            json={"device_id": "esp32-s3-02", "patient_id": pid},
        ).json()
        s1_id = s1["id"]
        saved = client.post(
            f"/api/sessions/{s1_id}/save",
            headers=hdr,
            json={
                "prv_ms": 62.4,
                "rr_brpm": 16.0,
                "pi_percent": 3.1,
                "spo2_percent": 98.2,
                "sbp_mmhg": 118,
                "dbp_mmhg": 78,
                "bpm": 72,
                "waveform_samples": [0.1, 0.4, -0.2],
                "notes": "Kondisi istirahat",
            },
        )
        assert saved.status_code == 201
        fin = client.post(
            f"/api/sessions/{s1_id}/finish",
            headers=hdr,
            json={"notes": "Selesai normal"},
        )
        assert fin.status_code == 200
        assert fin.json()["status"] == "finished"

        # Start & cancel second session on rpi5-main
        s2 = client.post(
            "/api/sessions/start",
            headers=hdr,
            json={"device_id": "rpi5-main", "patient_id": pid},
        ).json()
        canc = client.post(f"/api/sessions/{s2['id']}/cancel", headers=hdr)
        assert canc.status_code == 200
        assert canc.json()["status"] == "cancelled"

        esp_sessions = client.get(
            "/api/sessions", headers=hdr, params={"device_id": "esp32-s3-02"}
        ).json()
        assert len(esp_sessions) == 1
        assert esp_sessions[0]["id"] == s1_id

        meas = client.get(f"/api/sessions/{s1_id}/measurements", headers=hdr).json()
        assert len(meas) == 1
        assert meas[0]["notes"] == "Kondisi istirahat"
        assert meas[0]["spo2_percent"] == 98.2


def test_end_to_end_rpi_outbox_to_web_sync_idempotent(tmp_path: Path) -> None:
    local_db = SQLiteDatabase(tmp_path / "rpi_local.db")
    web_app = create_web_app(db_path=tmp_path / "web_sync.db")

    try:
        auth = SQLiteAuthStore(local_db)
        sess = auth.login("admin", "admin1234")
        assert sess is not None

        pat_store = SQLitePatientStore(local_db)
        patient = pat_store.create_patient("Rina Putri", 31, 162, 55, gender=Gender.FEMALE)

        cmd = SQLiteSessionCommandHandler(
            local_db,
            device_id="rpi5-field-01",
            patient_store=pat_store,
            auth_store=auth,
        )
        cmd.start_session(patient.patient_id, sess.user_id)
        cmd.save_snapshot(
            VitalSnapshot(
                prv_rmssd_ms=58.0,
                rr_brpm=15.0,
                pi_percent=2.8,
                spo2_percent=97.6,
                bp_sys_mmhg=116,
                bp_dia_mmhg=76,
                bpm=74,
            ),
            waveform_samples=[0.1, 0.5, -0.3],
            sqi=0.92,
            notes="Sesi lapangan",
        )
        cmd.finish_session(notes="Selesai sinkron")
        assert len(local_db.list_outbox(status="pending")) >= 4

        with TestClient(web_app) as client:
            def _test_post(url: str, payload: dict[str, Any], _timeout: float) -> tuple[int, dict[str, Any]]:
                path = "/" + url.split("://", 1)[-1].split("/", 1)[-1]
                r = client.post(path, json=payload)
                return r.status_code, r.json()

            worker = CloudSyncWorker(
                local_db,
                enabled=True,
                server_url="http://testserver",
                device_id="rpi5-field-01",
                post_fn=_test_post,
            )
            state = worker.sync_once()
            assert state == CloudState.ONLINE
            assert local_db.list_outbox(status="pending") == []
            assert len(local_db.list_outbox(status="synced")) >= 4

            # Idempotent duplicate push directly to /api/sync/batch does not duplicate rows
            hdr = _login_headers(client, "admin", "admin1234")
            patients_web = client.get("/api/patients", headers=hdr).json()
            assert len(patients_web) == 1
            assert patients_web[0]["id"] == patient.patient_id

            sessions_web = client.get("/api/sessions", headers=hdr).json()
            assert len(sessions_web) == 1
            assert sessions_web[0]["device_id"] == "rpi5-field-01"
            assert sessions_web[0]["status"] == "finished"

            meas_web = client.get(
                f"/api/sessions/{sessions_web[0]['id']}/measurements",
                headers=hdr,
            ).json()
            assert len(meas_web) == 2  # manual_save + session_summary
            assert meas_web[0]["notes"] == "Sesi lapangan"

            # Re-push same items idempotently
            dup_items = [
                {
                    "id": row["id"],
                    "entity_type": row["entity_type"],
                    "entity_id": row["entity_id"],
                    "operation": row["operation"],
                    "payload_json": row["payload_json"],
                }
                for row in local_db.list_outbox(status="synced")
            ]
            dup_resp = client.post(
                "/api/sync/batch",
                json={"device_id": "rpi5-field-01", "device_type": "rpi5", "items": dup_items},
            )
            assert dup_resp.status_code == 200
            assert len(client.get("/api/sessions", headers=hdr).json()) == 1

        # Verify failure handling increments retry_count & sets OFFLINE/ERROR
        pat_store.create_patient("Gagal Sync", 40, 170, 65, gender=Gender.MALE)

        def _failing_post(_url: str, _payload: dict[str, Any], _timeout: float):
            raise ConnectionError("Server unreachable")

        fail_worker = CloudSyncWorker(
            local_db,
            enabled=True,
            server_url="http://testserver",
            device_id="rpi5-field-01",
            post_fn=_failing_post,
        )
        assert fail_worker.sync_once() == CloudState.OFFLINE
        pending_after = local_db.list_outbox(status="pending")
        assert len(pending_after) == 1
        assert pending_after[0]["retry_count"] == 1
        assert "unreachable" in (pending_after[0]["last_error"] or "").lower()
    finally:
        local_db.flush_and_close()


def test_ws_esp32_ingest_processes_ppg_and_broadcasts_to_dashboard(tmp_path: Path) -> None:
    app = create_web_app(db_path=tmp_path / "web_ws.db")
    fs = 200.0
    beat_period_s = 0.8  # 75 BPM
    n_samples = 2400  # 12 seconds @ 200 Hz (>= 10s oximetry window)

    samples: list[dict[str, Any]] = []
    for seq in range(n_samples):
        phase = ((seq / fs) / beat_period_s) % 1.0
        wave = (
            math.exp(-0.5 * ((phase - 0.20) / 0.05) ** 2)
            + 0.35 * math.exp(-0.5 * ((phase - 0.45) / 0.08) ** 2)
            - 0.3
        )
        samples.append(
            {
                "seq": seq,
                "ts": seq * 5,
                "r": int(round(90000.0 + wave * 1500.0)),
                "ir": int(round(100000.0 + wave * 3000.0)),
                "src": "clip",
                "f": 1,
            }
        )

    with TestClient(app) as client:
        with client.websocket_connect("/ws/dashboard/esp32-s3-01") as ws_dash:
            with client.websocket_connect(
                "/ws/ingest/esp32-s3-01?device_type=esp32_s3&label=Node+01"
            ) as ws_ingest:
                ws_ingest.send_json({"type": "t", "soc": 88, "src": "clip", "f": 1})
                tel_msg = ws_dash.receive_json()
                assert tel_msg["status"]["battery_pct"] == 88

                ws_ingest.send_json(
                    {
                        "type": "samples",
                        "samples": samples,
                        "infer": True,
                    }
                )
                dash_msg = ws_dash.receive_json()
                assert dash_msg["type"] == "dashboard_update"
                assert dash_msg["device_id"] == "esp32-s3-01"
                assert dash_msg["device_type"] == "esp32_s3"
                assert len(dash_msg["waveform"]) == n_samples
                vitals = dash_msg["vitals"]
                assert vitals["pi_percent"] is not None and vitals["pi_percent"] > 1.5
                assert vitals["spo2_percent"] is not None and 90.0 <= vitals["spo2_percent"] <= 100.0
                assert vitals["bpm"] is not None and 65 <= vitals["bpm"] <= 85


def test_weblab_forwarder_disabled_enabled_failure_and_retry(tmp_path: Path) -> None:
    captured_requests: list[tuple[str, dict[str, str], dict[str, Any]]] = []
    mode = {"status_code": 200}

    def _handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(
            (
                str(request.url),
                dict(request.headers),
                json.loads(request.content.decode("utf-8")),
            )
        )
        return httpx.Response(mode["status_code"], json={"ok": mode["status_code"] == 200})

    transport = httpx.MockTransport(_handler)
    app = create_web_app(db_path=tmp_path / "web_lab.db", weblab_transport=transport)

    with TestClient(app) as client:
        hdr = _login_headers(client, "admin", "admin1234")
        pat = client.post(
            "/api/patients",
            headers=hdr,
            json={"name": "Lab Patient", "age": 45, "height_cm": 170, "weight_kg": 68, "gender": "Male"},
        ).json()

        # 1. Disabled by default -> no requests sent
        s1 = client.post(
            "/api/sessions/start",
            headers=hdr,
            json={"device_id": "rpi5-main", "patient_id": pat["id"]},
        ).json()
        client.post(
            f"/api/sessions/{s1['id']}/finish",
            headers=hdr,
            json={"notes": "disabled test"},
        )
        assert len(captured_requests) == 0
        assert client.get("/api/weblab/logs", headers=hdr).json() == []

        # 2. Enable WebLab Forwarder -> sends POST with Bearer token and logs 'sent'
        cfg = client.put(
            "/api/weblab/config",
            headers=hdr,
            json={
                "enabled": True,
                "target_url": "https://weblab.example.org/api/ingest",
                "api_key": "secret-lab-key",
            },
        )
        assert cfg.status_code == 200
        assert cfg.json()["enabled"] is True

        s2 = client.post(
            "/api/sessions/start",
            headers=hdr,
            json={"device_id": "rpi5-main", "patient_id": pat["id"]},
        ).json()
        client.post(
            f"/api/sessions/{s2['id']}/save",
            headers=hdr,
            json={
                "prv_ms": 60.0,
                "prv_mean_ms": 830.0,
                "prv_sdnn_ms": 52.0,
                "prv_pnn50_pct": 18.5,
                "prv_lf_ms2": 320.0,
                "prv_hf_ms2": 210.0,
                "prv_lf_hf_ratio": 1.52,
                "rr_brpm": 16.0,
                "pi_percent": 3.2,
                "spo2_percent": 98.5,
                "sbp_mmhg": 120,
                "dbp_mmhg": 80,
                "bpm": 72,
                "notes": "untuk weblab",
            },
        )
        client.post(f"/api/sessions/{s2['id']}/finish", headers=hdr, json={"notes": "untuk weblab"})

        assert len(captured_requests) == 1
        req_url, req_hdrs, req_body = captured_requests[0]
        assert req_url == "https://weblab.example.org/api/ingest"
        assert req_hdrs.get("authorization") == "Bearer secret-lab-key"
        assert req_body["metrics"]["spo2_percent"] == 98.5
        assert req_body["metrics"]["prv_ms"] == 60.0
        assert req_body["metrics"]["prv_mean_ms"] == 830.0
        assert req_body["metrics"]["prv_sdnn_ms"] == 52.0
        assert req_body["metrics"]["prv_pnn50_pct"] == 18.5
        assert req_body["metrics"]["prv_lf_ms2"] == 320.0
        assert req_body["metrics"]["prv_hf_ms2"] == 210.0
        assert req_body["metrics"]["prv_lf_hf_ratio"] == 1.52
        assert req_body["notes"] == "untuk weblab"

        logs = client.get("/api/weblab/logs", headers=hdr).json()
        assert len(logs) == 1
        assert logs[0]["status"] == "sent"
        assert logs[0]["http_status"] == 200

        # 3. Target error -> logs 'failed'; retry when target recovers -> 'sent' with attempt_count=2
        mode["status_code"] = 500
        s3 = client.post(
            "/api/sessions/start",
            headers=hdr,
            json={"device_id": "rpi5-main", "patient_id": pat["id"]},
        ).json()
        client.post(f"/api/sessions/{s3['id']}/finish", headers=hdr, json={"notes": "retry test"})
        logs_after_fail = client.get("/api/weblab/logs", headers=hdr).json()
        failed_log = logs_after_fail[0]
        assert failed_log["status"] == "failed"
        assert failed_log["http_status"] == 500
        assert failed_log["attempt_count"] == 1

        mode["status_code"] = 200
        retry_resp = client.post(f"/api/weblab/retry/{failed_log['id']}", headers=hdr)
        assert retry_resp.status_code == 200
        assert retry_resp.json()["status"] == "sent"
        assert retry_resp.json()["attempt_count"] == 2


def test_production_fail_fast_secrets_and_docs_disabled(tmp_path: Path) -> None:
    import pytest

    # Missing secret key in production must fail fast
    with pytest.raises(RuntimeError, match="VITALSENSE5_SECRET_KEY"):
        create_web_app(
            db_path=tmp_path / "prod_no_secret.db",
            env="production",
            admin_password="StrongPassword123!",
        )

    # Placeholder secret key in production must fail fast
    with pytest.raises(RuntimeError, match="VITALSENSE5_SECRET_KEY"):
        create_web_app(
            db_path=tmp_path / "prod_bad_secret.db",
            env="production",
            secret_key="CHANGE_ME_generate_with_openssl_rand_hex_32",
            admin_password="StrongPassword123!",
        )

    # Missing admin password on empty DB in production must fail fast
    with pytest.raises(RuntimeError, match="VITALSENSE5_ADMIN_PASSWORD"):
        create_web_app(
            db_path=tmp_path / "prod_no_pw.db",
            env="production",
            secret_key="a" * 48,
        )

    # Valid production config boots cleanly, hides /docs, exposes /health
    prod_app = create_web_app(
        db_path=tmp_path / "prod_ok.db",
        env="production",
        secret_key="s" * 48,
        admin_username="prodadmin",
        admin_password="StrongPassword123!",
    )
    with TestClient(prod_app) as client:
        assert client.get("/health").status_code == 200
        assert client.get("/docs").status_code == 404
        assert client.get("/openapi.json").status_code == 404
        # Default dev admin/admin1234 does not exist in prod
        assert client.post("/api/auth/login", json={"username": "admin", "password": "admin1234"}).status_code == 401
        hdr = _login_headers(client, "prodadmin", "StrongPassword123!")
        assert client.get("/api/auth/me", headers=hdr).status_code == 200


def test_persistent_revocation_rate_limit_and_password_flows(tmp_path: Path) -> None:
    from web.backend.auth import AuthService
    from web.backend.db import WebDatabase

    db_file = tmp_path / "persist_auth.db"
    app = create_web_app(db_path=db_file, login_max_attempts=3, login_window_s=60)
    with TestClient(app) as client:
        hdr = _login_headers(client, "admin", "admin1234")
        token = hdr["Authorization"].split(" ", 1)[1]

        # Logout persists revocation to SQLite
        assert client.post("/api/auth/logout", headers=hdr).status_code == 200
        assert client.get("/api/auth/me", headers=hdr).status_code == 401

    # Re-open a brand new AuthService on same DB -> token must remain revoked
    db2 = WebDatabase(db_file)
    try:
        auth2 = AuthService(db2)
        assert auth2.verify_token(token) is None
    finally:
        db2.flush_and_close()

    # Rate limit after 3 failed logins -> 429
    app2 = create_web_app(db_path=db_file, login_max_attempts=3, login_window_s=60)
    with TestClient(app2) as client:
        for _ in range(3):
            r = client.post("/api/auth/login", json={"username": "admin", "password": "wrong"})
            assert r.status_code == 401
        r4 = client.post("/api/auth/login", json={"username": "admin", "password": "wrong"})
        assert r4.status_code == 429

    # Fresh app instance: change password + admin reset password
    app3 = create_web_app(db_path=tmp_path / "pw_flows.db")
    with TestClient(app3) as client:
        admin_hdr = _login_headers(client, "admin", "admin1234")
        op = client.post(
            "/api/users",
            headers=admin_hdr,
            json={
                "username": "op1",
                "password": "InitialPassword1",
                "full_name": "Op One",
                "role": "operator",
            },
        ).json()
        op_hdr = _login_headers(client, "op1", "InitialPassword1")
        # Operator self-service change password
        assert (
            client.post(
                "/api/auth/change-password",
                headers=op_hdr,
                json={"current_password": "wrong", "new_password": "NewPassword99"},
            ).status_code
            == 400
        )
        assert (
            client.post(
                "/api/auth/change-password",
                headers=op_hdr,
                json={"current_password": "InitialPassword1", "new_password": "NewPassword99"},
            ).status_code
            == 200
        )
        _login_headers(client, "op1", "NewPassword99")

        # Admin reset password
        assert (
            client.post(
                f"/api/users/{op['id']}/reset-password",
                headers=admin_hdr,
                json={"new_password": "ResetPassword88"},
            ).status_code
            == 200
        )
        _login_headers(client, "op1", "ResetPassword88")


def test_ws_ticket_auth_and_single_use(tmp_path: Path) -> None:
    from starlette.websockets import WebSocketDisconnect

    app = create_web_app(
        db_path=tmp_path / "ws_ticket.db",
        require_dashboard_ws_auth=True,
    )
    with TestClient(app) as client:
        # Missing ticket rejected with 4401
        try:
            with client.websocket_connect("/ws/dashboard/dev-1"):
                raise AssertionError("Expected WS rejection without ticket")
        except WebSocketDisconnect as exc:
            assert exc.code == 4401

        hdr = _login_headers(client, "admin", "admin1234")
        t_resp = client.post("/api/auth/ws-ticket", headers=hdr)
        assert t_resp.status_code == 200
        ticket = t_resp.json()["ticket"]

        # Valid ticket connects once
        with client.websocket_connect(f"/ws/dashboard/dev-1?ticket={ticket}"):
            pass

        # Replaying same single-use ticket fails with 4401
        try:
            with client.websocket_connect(f"/ws/dashboard/dev-1?ticket={ticket}"):
                raise AssertionError("Expected WS rejection on reused ticket")
        except WebSocketDisconnect as exc:
            assert exc.code == 4401


def test_device_api_keys_online_separation_and_reboot_reset(tmp_path: Path) -> None:
    from starlette.websockets import WebSocketDisconnect

    db_file = tmp_path / "dev_auth.db"
    app = create_web_app(
        db_path=db_file,
        require_device_auth=True,
    )
    with TestClient(app) as client:
        hdr = _login_headers(client, "admin", "admin1234")
        reg = client.post(
            "/api/devices/register",
            headers=hdr,
            json={"device_id": "rpi5-secure", "device_type": "rpi5", "label": "Ward 1"},
        )
        assert reg.status_code == 200
        key1 = reg.json()["api_key"]
        assert key1.startswith("vs5_dev_")
        assert reg.json()["has_api_key"] is True
        assert reg.json()["is_online"] is False

        # Missing or wrong key rejected on /api/sync/batch
        assert client.post("/api/sync/batch", json={"device_id": "rpi5-secure", "items": []}).status_code == 401
        assert (
            client.post(
                "/api/sync/batch",
                headers={"X-Device-Key": "wrong"},
                json={"device_id": "rpi5-secure", "items": []},
            ).status_code
            == 401
        )

        # Valid key succeeds AND leaves is_online=False (HTTP sync != live WS stream)
        ok_sync = client.post(
            "/api/sync/batch",
            headers={"X-Device-Key": key1},
            json={"device_id": "rpi5-secure", "battery_pct": 82, "items": []},
        )
        assert ok_sync.status_code == 200
        devs = client.get("/api/devices", headers=hdr).json()
        d = next(x for x in devs if x["device_id"] == "rpi5-secure")
        assert d["is_online"] is False
        assert d["battery_pct"] == 82
        assert d["last_seen_at"] is not None

        # WS ingest rejects bad key
        try:
            with client.websocket_connect("/ws/ingest/rpi5-secure?device_type=rpi5&api_key=bad"):
                raise AssertionError("Expected WS ingest rejection")
        except WebSocketDisconnect as exc:
            assert exc.code == 4401

        # WS ingest accepts valid key and flips is_online True -> False on disconnect
        with client.websocket_connect(
            f"/ws/ingest/rpi5-secure?device_type=rpi5&api_key={key1}"
        ) as ws:
            ws.send_json({"vitals": {"bpm": 72}, "waveform": [0.1, 0.2], "status": {"battery_pct": 81}})
            devs_live = client.get("/api/devices", headers=hdr).json()
            assert next(x for x in devs_live if x["device_id"] == "rpi5-secure")["is_online"] is True

        devs_after = client.get("/api/devices", headers=hdr).json()
        assert next(x for x in devs_after if x["device_id"] == "rpi5-secure")["is_online"] is False

        # Rotate key invalidates old key
        rot = client.post("/api/devices/rpi5-secure/rotate-key", headers=hdr)
        assert rot.status_code == 200
        key2 = rot.json()["api_key"]
        assert key2 != key1
        assert (
            client.post(
                "/api/sync/batch",
                headers={"X-Device-Key": key1},
                json={"device_id": "rpi5-secure", "items": []},
            ).status_code
            == 401
        )
        assert (
            client.post(
                "/api/sync/batch",
                headers={"X-Device-Key": key2},
                json={"device_id": "rpi5-secure", "items": []},
            ).status_code
            == 200
        )

        # Rename & delete device
        ren = client.patch("/api/devices/rpi5-secure", headers=hdr, json={"label": "ICU Bed 2"})
        assert ren.status_code == 200
        assert ren.json()["label"] == "ICU Bed 2"
        assert client.delete("/api/devices/rpi5-secure", headers=hdr).status_code == 200

    # Simulate stale is_online=1 left behind in DB; restarting app resets it to 0
    from web.backend.db import WebDatabase

    db = WebDatabase(db_file)
    db.upsert_device(device_id="ghost-dev", device_type="rpi5", is_online=True)
    db.flush_and_close()

    restarted = create_web_app(db_path=db_file)
    with TestClient(restarted) as client:
        hdr = _login_headers(client, "admin", "admin1234")
        ghost = next(x for x in client.get("/api/devices", headers=hdr).json() if x["device_id"] == "ghost-dev")
        assert ghost["is_online"] is False


def test_patient_delete_rbac_history_pagination_and_weblab_ssrf(tmp_path: Path) -> None:
    app = create_web_app(
        db_path=tmp_path / "rbac_hist.db",
        env="production",
        secret_key="k" * 48,
        admin_password="StrongPassword123!",
        allow_private_weblab_urls=False,
    )
    with TestClient(app) as client:
        admin_hdr = _login_headers(client, "admin", "StrongPassword123!")
        client.post(
            "/api/users",
            headers=admin_hdr,
            json={"username": "nurse", "password": "NursePassword1", "full_name": "Nurse", "role": "operator"},
        )
        op_hdr = _login_headers(client, "nurse", "NursePassword1")

        pat = client.post(
            "/api/patients",
            headers=op_hdr,
            json={"name": "Budi", "age": 50, "height_cm": 168, "weight_kg": 72, "gender": "Male"},
        ).json()
        # Operator cannot delete patient (403)
        assert client.delete(f"/api/patients/{pat['id']}", headers=op_hdr).status_code == 403

        # Create 3 sessions with measurements and query paginated /api/history
        for i in range(3):
            s = client.post(
                "/api/sessions/start",
                headers=op_hdr,
                json={"device_id": "rpi5-hist", "patient_id": pat["id"]},
            ).json()
            client.post(
                f"/api/sessions/{s['id']}/save",
                headers=op_hdr,
                json={
                    "prv_ms": 50.0 + i,
                    "prv_mean_ms": 800.0 + i,
                    "prv_sdnn_ms": 40.0 + i,
                    "prv_pnn50_pct": 12.0 + i,
                    "prv_lf_ms2": 200.0,
                    "prv_hf_ms2": 180.0,
                    "prv_lf_hf_ratio": 1.11,
                    "rr_brpm": 15.0,
                    "pi_percent": 2.5,
                    "spo2_percent": 98.0,
                    "sbp_mmhg": 120,
                    "dbp_mmhg": 80,
                    "bpm": 70 + i,
                    "sqi": 0.91,
                    "notes": f"rec-{i}",
                },
            )
            client.post(f"/api/sessions/{s['id']}/finish", headers=op_hdr)

        p1 = client.get("/api/history", headers=op_hdr, params={"limit": 2, "offset": 0}).json()
        assert p1["total"] == 3
        assert len(p1["items"]) == 2
        assert p1["items"][0]["patient_name"] == "Budi"
        assert p1["items"][0]["sqi"] == 0.91
        assert p1["items"][0]["prv_sdnn_ms"] is not None

        p2 = client.get("/api/history", headers=op_hdr, params={"limit": 2, "offset": 2}).json()
        assert p2["total"] == 3
        assert len(p2["items"]) == 1

        # WebLab SSRF guard blocks HTTP and loopback/private IPs in production
        for bad_url in (
            "http://example.org/hook",
            "https://127.0.0.1/hook",
            "https://192.168.1.50/hook",
            "https://localhost/hook",
        ):
            r = client.put(
                "/api/weblab/config",
                headers=admin_hdr,
                json={"enabled": True, "target_url": bad_url, "api_key": "abc123456"},
            )
            assert r.status_code == 400, f"Expected 400 for {bad_url}, got {r.status_code}"

        # Valid HTTPS URL stores key masked and preserves key on blank update
        saved_cfg = client.put(
            "/api/weblab/config",
            headers=admin_hdr,
            json={"enabled": True, "target_url": "https://weblab.example.org/ingest", "api_key": "super-secret-9999"},
        ).json()
        assert saved_cfg["api_key"] == ""
        assert saved_cfg["api_key_configured"] is True
        assert saved_cfg["api_key_masked"].endswith("9999")

        kept_cfg = client.put(
            "/api/weblab/config",
            headers=admin_hdr,
            json={"enabled": False, "target_url": "https://weblab.example.org/ingest", "api_key": ""},
        ).json()
        assert kept_cfg["api_key_configured"] is True
        assert kept_cfg["api_key_masked"].endswith("9999")

        # Admin can delete patient
        assert client.delete(f"/api/patients/{pat['id']}", headers=admin_hdr).status_code == 200


def test_cloud_sync_chunking_headers_and_stream_worker_helpers(tmp_path: Path) -> None:
    from vitalsense5.backend.cloud_stream import (
        CloudStreamWorker,
        build_ingest_ws_url,
        serialize_stream_payload,
    )
    from vitalsense5.contracts import ConnectionState, DeviceStatus, SensorState

    assert (
        build_ingest_ws_url("https://api.vitalsense5.web.id/", "rpi5-bed 1")
        == "wss://api.vitalsense5.web.id/ws/ingest/rpi5-bed%201?device_type=rpi5"
    )
    assert (
        build_ingest_ws_url("http://127.0.0.1:8000", "rpi5-main")
        == "ws://127.0.0.1:8000/ws/ingest/rpi5-main?device_type=rpi5"
    )

    payload = serialize_stream_payload(
        [0.123456, -0.5],
        VitalSnapshot(prv_rmssd_ms=55.0, prv_sdnn_ms=42.0, bpm=72, spo2_percent=98.0),
        DeviceStatus(
            uart_state=ConnectionState.CONNECTED,
            esp32_state=ConnectionState.CONNECTED,
            sensor_state=SensorState.OK,
            battery_percent=88,
            sensor_source="clip",
        ),
    )
    assert payload["waveform"] == [0.12346, -0.5]
    assert payload["vitals"]["prv_sdnn_ms"] == 42.0
    assert payload["status"]["battery_pct"] == 88
    assert payload["status"]["finger_detected"] is True

    sw = CloudStreamWorker(enabled=True, max_buffered_samples=100)
    sw.publish([0.1] * 150, VitalSnapshot(bpm=70), DeviceStatus(battery_percent=90))
    drained = sw.drain_payload()
    assert drained is not None
    assert len(drained["waveform"]) == 100
    assert sw.drain_payload() is not None  # retains latest vitals/status with empty waveform

    # Chunked CloudSyncWorker with X-Device-Key header
    local_db = SQLiteDatabase(tmp_path / "chunked.db")
    try:
        pat_store = SQLitePatientStore(local_db)
        for i in range(5):
            pat_store.create_patient(f"Pat {i}", 30 + i, 170, 65, gender=Gender.MALE)

        calls: list[tuple[int, dict[str, str]]] = []

        def _chunk_post(
            _url: str,
            body: dict[str, Any],
            _timeout: float,
            headers: dict[str, str] | None = None,
        ) -> tuple[int, dict[str, Any]]:
            calls.append((len(body["items"]), dict(headers or {})))
            return 200, {"accepted_ids": [x["id"] for x in body["items"]]}

        worker = CloudSyncWorker(
            local_db,
            enabled=True,
            server_url="https://api.vitalsense5.web.id",
            device_id="rpi5-chunk",
            api_key="vs5_dev_testkey",
            max_batch_items=2,
            post_fn=_chunk_post,
        )
        assert worker.sync_once() == CloudState.ONLINE
        assert [c[0] for c in calls] == [2, 2, 1]
        assert all(c[1].get("X-Device-Key") == "vs5_dev_testkey" for c in calls)
        assert local_db.list_outbox(status="pending") == []
    finally:
        local_db.flush_and_close()
