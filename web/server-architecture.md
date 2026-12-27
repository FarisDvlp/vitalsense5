# VitalSense5 — Server Architecture & Deployment Contract

This document describes the production and staging server environment that will host **`vitalsense5.web.id`**, along with the exact runtime constraints, required application adjustments, and Docker templates the VitalSense5 team should follow so deployments work reliably on the first try.

---

## 1. High-Level Architecture & Traffic Flow

All public traffic enters through **Cloudflare Edge (TLS 1.3 + DDoS protection)** and travels over an encrypted **Cloudflare Tunnel** to the **Caddy** reverse proxy running on the Docker host. **No router ports are opened to the internet.**

```mermaid
flowchart LR
    ESP_UART["ESP32-S3 (Primary Mode)"] -->|"UART"| RPi5["Raspberry Pi 5 (CloudSyncWorker)"]
    RPi5 -->|"HTTPS POST /api/sync/batch & WSS /ws/ingest (device_type=rpi5)"| CF["Cloudflare Edge (TLS 1.3 + DDoS)"]

    ESP_WIFI["ESP32-S3 (Optional Wi-Fi Mode)"] -.->|"WSS /ws/ingest (device_type=esp32_s3)"| CF
    Browser["Browser Operators"] -->|"HTTPS & WSS /ws/dashboard"| CF

    CF --> Tunnel["Cloudflare Tunnel (cloudflared)"]
    Tunnel --> Caddy["Caddy Reverse Proxy"]

    Caddy --> Prod["vitalsense5-prod:8000 (Production)"]
    Caddy --> Stage["vitalsense5-staging:8000 (Cloudflare Access OTP)"]

    Prod --> ProdDB[("SQLite WAL Volume (/app/data/vitalsense5_web.db)")]
    Stage --> StageDB[("Isolated Staging DB Volume")]
    Prod -->|"Async HTTPX (WebLabForwarder)"| WebLab["External Web Lab API"]
```

### Edge Device Connectivity Modes

| Mode | Status | Data Path | Notes |
| :--- | :--- | :--- | :--- |
| **Primary Mode (via Raspberry Pi 5)** | **Active** | `ESP32-S3` -> UART -> `Raspberry Pi 5` -> `HTTPS` / `WSS` -> `vitalsense5.web.id` | ESP32-S3 does **not** need Wi-Fi or internet access; RPi5 handles offline outbox buffering and sync (`POST /api/sync/batch`) plus live streaming (`WS /ws/ingest/{device_id}?device_type=rpi5`). |
| **Optional Direct Mode (ESP32-S3 Wi-Fi)** | **Backend Ready / Future** | `ESP32-S3 (Wi-Fi)` -> `WSS :443` -> `vitalsense5.web.id` | Connects directly to `wss://vitalsense5.web.id/ws/ingest/{device_id}?device_type=esp32_s3` over standard TLS port 443. Server runs `PPGEdgePipeline` and `OximetryWindowEstimator` over a 60s rolling buffer. |

---

## 2. Domains & Environments

| URL | Container Upstream | Access Policy | Database |
| :--- | :--- | :--- | :--- |
| `https://vitalsense5.web.id` | `vitalsense5-prod:8000` | Public (VitalSense5 RBAC login) | Production SQLite WAL volume |
| `https://www.vitalsense5.web.id` | `vitalsense5-prod:8000` | Public (same production app) | Production SQLite WAL volume |
| `https://api.vitalsense5.web.id` | `vitalsense5-prod:8000` | Public alias for RPi5 / ESP32 device configs (same process) | Production SQLite WAL volume |
| `https://staging.vitalsense5.web.id` | `vitalsense5-staging:8000` | **Team only** — gated by Cloudflare Access email OTP | Isolated staging SQLite WAL volume |

> **Why `api.vitalsense5.web.id` points to the same container:** FastAPI serves the Vanilla frontend (`/static`, `/assets`), REST API (`/api/*`), and WebSockets (`/ws/*`) from one unified process, keeping `DeviceStreamHub` shared in memory across browsers and edge devices.

---

## 3. Server Runtime & Resource Budget

| Spec | Value | Impact on VitalSense5 |
| :--- | :--- | :--- |
| **OS & Runtime** | Ubuntu Server 26.04 LTS, Docker Engine + Compose v2 | Standard Linux container runtime. |
| **CPU Architecture** | **`linux/amd64` (`x86_64`)**, Quad-Core Intel CPU | Fast prebuilt `numpy` / `scipy` wheels — no ARM cross-compile bottlenecks. |
| **Host RAM** | 16 GB total (**~1–2 GB allocated** for VitalSense5 normal load, headroom for DSP bursts) | Keep Python dependencies lean; no React/Node.js build step needed. |
| **Storage** | NVMe SSD | Fast SQLite WAL read/write latency. |
| **Timezone** | `Asia/Jakarta` (`UTC+7`) | Align timestamps in UTC internally where possible; logs use `TZ=Asia/Jakarta`. |
| **Power & Resilience** | Battery-backed host with automatic graceful shutdown on outage | App must shut down cleanly on `SIGTERM` so SQLite flushes WAL safely. |
| **Backups** | Daily **`03:30 WIB`** online `sqlite3 .backup` -> encrypted off-site cloud storage | Safe for live SQLite WAL databases without stopping the app. |
| **Exposed Ports** | Container exposes **`8000` internally on the Docker `proxy` network only** | Do **not** publish host ports in production Compose overrides. |

---

## 4. Critical VitalSense5 Requirements & Required App Adjustments

### 4.1 Mandatory Single-Worker Uvicorn (`--workers 1`)
You **must** run Uvicorn with **`--workers 1`**. Do **not** use `--workers 2+` or Gunicorn multi-worker mode with the current architecture because:
1. **`DeviceStreamHub` (`ws_routes.py`) is in-memory:** An RPi5/ESP32 connected to Worker A would never broadcast to a browser operator connected to Worker B, and each ESP32-S3 60-second rolling buffer would split across workers.
2. **SQLite WAL expects a single writer:** Concurrent writers across processes trigger `database is locked` errors under heavy sync/ingest bursts.

> **Future scaling path (beyond single-node):** Migrate `db.py` from SQLite3 to **PostgreSQL** and replace in-memory `DeviceStreamHub` broadcast queues with **Redis Pub/Sub** before increasing worker counts.

---

### 4.2 Non-Blocking DSP (`NumPy` / `SciPy` in `esp32_pipeline.py`)
Because the server runs on a **single asyncio event loop (`--workers 1`)**, synchronous CPU-bound calls to **`PPGEdgePipeline`** and **`OximetryWindowEstimator`** during 200 Hz ESP32-S3 streams can stall WebSocket heartbeats and REST requests if run directly inside `async def` handlers.

**Required adjustment:** Offload DSP inference/window estimation to a worker thread:
```python
result = await asyncio.to_thread(pipeline.process_window, samples)
```
This keeps `/ws/dashboard/{device_id}`, `/ws/ingest/{device_id}`, `/api/sync/batch`, and `/health` responsive under load.

---

### 4.3 WebSockets Behind Cloudflare Tunnel (`wss://` & Keepalive)
1. **Dynamic protocol in frontend (`app.js` / `api.js`):** Never hardcode `ws://`. Always derive the WebSocket scheme from the page URL so browsers never hit Mixed Content blocks on HTTPS:
   ```js
   const wsProtocol = window.location.protocol === "https:" ? "wss:" : "ws:";
   const wsUrl = `${wsProtocol}//${window.location.host}/ws/dashboard/${encodeURIComponent(deviceId)}`;
   ```
2. **Cloudflare ~100-second idle WebSocket timeout:** Cloudflare closes idle WebSocket connections after ~100 seconds.
   - **Server:** Run Uvicorn with `--ws-ping-interval 20 --ws-ping-timeout 20`.
   - **Clients (browser, RPi5, ESP32-S3):** Implement automatic reconnect with exponential backoff (e.g., 1s -> 2s -> 5s -> max 30s) and graceful handling of `1001`/`1006` disconnects.
3. **TLS certificates for edge devices:**
   - **Raspberry Pi 5:** Use standard system / `certifi` CA certificates when connecting to `https://api.vitalsense5.web.id` and `wss://api.vitalsense5.web.id`.
   - **ESP32-S3 (optional Wi-Fi mode):** Use ESP-IDF's built-in **`esp_crt_bundle_attach`**. **Do not pin Cloudflare leaf certificates**, as Cloudflare Universal SSL rotates them automatically every ~90 days.

---

### 4.4 Reverse Proxy Headers, Binding & Cloudflare Limits
- **Bind address:** Listen on **`0.0.0.0:8000`** (never `127.0.0.1` or `localhost`, otherwise Caddy cannot reach the container).
- **Proxy headers:** Pass `--proxy-headers --forwarded-allow-ips="*"` to Uvicorn so FastAPI correctly sees `https` scheme and forwarded client IP headers from Caddy/Cloudflare.
- **Cloudflare Free Tier HTTP limits:**
  - Max HTTP request body: **100 MB**
  - Max HTTP response timeout: **100 seconds**
  - Keep RPi5 `POST /api/sync/batch` chunk sizes modest (recommended: **100–500 records** or **< 10 MB** per batch) so offline catch-up syncs never time out.
- **Outbound HTTP (`WebLabForwarder`):** Run outbound webhooks asynchronously in background tasks/queues so a slow or unreachable external Web Lab endpoint never delays a user response or hits the 100s timeout.

---

### 4.5 SQLite WAL Persistence & Ephemeral Container Filesystem
Container filesystems are **wiped on every redeploy/rebuild**.
- Set `VITALSENSE5_WEB_DB_PATH=/app/data/vitalsense5_web.db` and mount `/app/data` as a persistent Docker volume.
- On startup in `db.py`:
  1. Ensure the parent directory exists (`Path(db_path).parent.mkdir(parents=True, exist_ok=True)`).
  2. Set `PRAGMA journal_mode=WAL;`, `PRAGMA busy_timeout=5000;`, and `PRAGMA foreign_keys=ON;`.
- Never commit `.db`, `.db-wal`, or `.db-shm` files into Git or bake them into the Docker image.

---

### 4.6 Unauthenticated Health Endpoint (`GET /health`)
Provide a fast, unauthenticated endpoint for Docker `HEALTHCHECK` and uptime monitoring:
```python
@app.get("/health")
def health():
    return {"status": "ok"}
```
It should return HTTP `200` within `< 100 ms` without requiring a bearer token.

---

## 5. Copy-Paste Templates for the VitalSense5 Repository

Place these files at the **root** of the VitalSense5 repository.

### 5.1 `Dockerfile`
> **Verify module path:** Confirm whether the FastAPI ASGI entry point is `web.backend.app:app` (or adjust `CMD` below to match your repo layout).

```dockerfile
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Asia/Jakarta \
    VITALSENSE5_WEB_DB_PATH=/app/data/vitalsense5_web.db

WORKDIR /app

# Runtime libs if needed by scientific wheels (add gcc only if a wheel requires source build)
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    tzdata \
    && rm -rf /var/lib/apt/lists/*

# Create non-root user & writable persistent data directory
RUN groupadd --gid 1000 appuser \
    && useradd --uid 1000 --gid 1000 --create-home appuser \
    && mkdir -p /app/data \
    && chown -R appuser:appuser /app

# Install Python dependencies first for better Docker layer caching
COPY web/backend/requirements.txt ./web/backend/requirements.txt
RUN pip install -r web/backend/requirements.txt

# Copy backend, shared DSP/ML package, and zero-build Vanilla frontend
COPY --chown=appuser:appuser . .

USER appuser
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)" || exit 1

# CRITICAL: Keep --workers 1 for DeviceStreamHub + SQLite WAL safety
CMD ["uvicorn", "web.backend.app:app", \
     "--host", "0.0.0.0", \
     "--port", "8000", \
     "--workers", "1", \
     "--proxy-headers", \
     "--forwarded-allow-ips=*", \
     "--ws-ping-interval", "20", \
     "--ws-ping-timeout", "20"]
```

### 5.2 `.dockerignore`
```text
.git
.github
.venv
venv
__pycache__
*.pyc
.pytest_cache
tests
data
*.db
*.db-wal
*.db-shm
.env
.env.*
!.env.example
node_modules
.DS_Store
```

### 5.3 `.env.example` (Environment Variable Contract)
Document every secret and runtime variable here — **never commit a real `.env` file**.

```env
# Runtime
TZ=Asia/Jakarta
VITALSENSE5_WEB_DB_PATH=/app/data/vitalsense5_web.db

# Auth / HMAC token signing (generate with: openssl rand -hex 32)
# Update variable name below if auth.py reads a different env key
VITALSENSE5_SECRET_KEY=CHANGE_ME_generate_with_openssl_rand_hex_32

# Optional initial admin bootstrap (if supported on empty DB)
VITALSENSE5_ADMIN_USERNAME=admin
VITALSENSE5_ADMIN_PASSWORD=CHANGE_ME_strong_password

# Optional CORS origins (only needed if browser clients call api.vitalsense5.web.id cross-origin)
VITALSENSE5_ALLOWED_ORIGINS=https://vitalsense5.web.id,https://www.vitalsense5.web.id
```

### 5.4 `docker-compose.local.yml` (Local Team Testing)
Teammates can test the **exact production container** locally before pushing:

```yaml
services:
  vitalsense5:
    build: .
    container_name: vitalsense5-local
    ports:
      - "8000:8000"
    env_file:
      - .env
    volumes:
      - ./data:/app/data
```
Run with:
```bash
cp .env.example .env
docker compose -f docker-compose.local.yml up --build
```
Verify `http://localhost:8000` and `http://localhost:8000/health`.

---

## 6. Team Git Handoff & Deployment Workflow

1. **Feature branches** -> open PR into `staging`.
2. **Test on `https://staging.vitalsense5.web.id`** (team-only behind Cloudflare Access email OTP, using an isolated staging database).
3. Once verified, merge `staging` -> **`main`**.
4. **Server maintainer deploys** with a single command (`git pull && docker compose up -d --build vitalsense5-prod`) — typical rebuild takes **10–30 seconds** with Docker layer caching.
5. **Database rollbacks:** Before major schema changes, confirm an up-to-date backup exists or notify the server maintainer to take a manual snapshot first.

---

## 7. Pre-Deployment Readiness Checklist

Complete these items before handing off a release for production:

- [ ] Unit tests pass (`pytest tests/unit/test_web_backend_and_sync.py tests/unit/test_web_frontend_serving.py`).
- [ ] Frontend (`app.js` / `api.js`) dynamically selects `wss://` when loaded over `https://` (no hardcoded `ws://`).
- [ ] Browser, RPi5, and (when enabled) ESP32-S3 WebSocket clients auto-reconnect with backoff on idle/network disconnects.
- [ ] `POST /api/sync/batch` sends bounded chunks (recommended `< 10 MB` / 100–500 records per request).
- [ ] Synchronous `NumPy` / `SciPy` DSP calls (`PPGEdgePipeline`, `OximetryWindowEstimator`) are offloaded with `asyncio.to_thread()`.
- [ ] `WebLabForwarder` runs asynchronously without blocking API responses.
- [ ] `db.py` creates parent directory for `VITALSENSE5_WEB_DB_PATH` and enables SQLite WAL + `busy_timeout=5000`.
- [ ] Unauthenticated `GET /health` endpoint returns HTTP `200` JSON `{"status": "ok"}`.
- [ ] Production `Dockerfile` runs as non-root (`appuser`), binds `0.0.0.0:8000`, uses **`--workers 1`**, `--proxy-headers`, and `--ws-ping-interval 20 --ws-ping-timeout 20`.
- [ ] `.dockerignore` excludes `.env`, `data/`, and `*.db*`, and `.env.example` lists every required env var.
- [ ] `docker compose -f docker-compose.local.yml up --build` starts cleanly and passes `HEALTHCHECK` locally.
- [ ] *(Optional Wi-Fi ESP32-S3 only)* Firmware uses `esp_crt_bundle_attach` for TLS instead of pinning Cloudflare leaf certificates.
