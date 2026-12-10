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

        # 3. API & Swagger docs remain intact
        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"

        docs = client.get("/docs")
        assert docs.status_code == 200
