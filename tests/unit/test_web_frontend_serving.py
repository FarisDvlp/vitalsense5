"""Tests verifying FastAPI serves VitalSense5 frontend HTML/CSS/JS and assets."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from web.backend.app import create_web_app


def test_web_frontend_static_assets_and_api_coexistence(tmp_path: Path) -> None:
    app = create_web_app(db_path=tmp_path / "web_frontend.db")
    with TestClient(app) as client:
        # 1. Root SPA index.html
        idx = client.get("/")
        assert idx.status_code == 200
        assert "text/html" in idx.headers.get("content-type", "")
        html = idx.text
        assert "VitalSense5" in html
        assert 'id="login_screen"' in html
        assert 'id="dashboard_screen"' in html
        assert 'id="ppg_canvas"' in html
        assert 'id="device_selector"' in html
        assert 'id="btn_export_csv"' in html
        assert "/static/styles.css" in html
        assert "/static/api.js" in html
        assert "/static/ppg_canvas.js" in html
        assert "/static/app.js" in html

        # 2. Static frontend files & shared assets
        for path in (
            "/static/styles.css",
            "/static/api.js",
            "/static/ppg_canvas.js",
            "/static/app.js",
            "/assets/icons/vs5_logo.svg",
            "/assets/icons/settings.svg",
            "/assets/icons/cloud.svg",
            "/assets/icons/battery.svg",
        ):
            resp = client.get(path)
            assert resp.status_code == 200, f"Expected 200 for {path}, got {resp.status_code}"

        # 3. API, root /health, favicon, & Swagger docs remain intact
        root_health = client.get("/health")
        assert root_health.status_code == 200
        assert root_health.json()["status"] == "ok"

        fav = client.get("/favicon.ico")
        assert fav.status_code == 200

        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"
        assert health.headers.get("x-content-type-options") == "nosniff"
        assert health.headers.get("x-frame-options") == "DENY"
        assert health.headers.get("referrer-policy") == "strict-origin-when-cross-origin"
        assert health.headers.get("cache-control") == "no-store"

        docs = client.get("/docs")
        assert docs.status_code == 200


def test_web_frontend_new_deployment_controls_present(tmp_path: Path) -> None:
    app = create_web_app(db_path=tmp_path / "web_frontend_deploy.db")
    with TestClient(app) as client:
        html = client.get("/").text
        for marker in (
            'rel="icon"',
            'id="hist_filter_from"',
            'id="hist_filter_to"',
            'id="btn_history_prev"',
            'id="btn_history_next"',
            'id="register_device_form"',
            'id="device_key_modal"',
            'id="confirm_modal"',
            'id="change_password_form"',
            'id="reset_pw_modal"',
        ):
            assert marker in html, f"Missing UI marker {marker}"
