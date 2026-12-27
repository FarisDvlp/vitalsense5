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
