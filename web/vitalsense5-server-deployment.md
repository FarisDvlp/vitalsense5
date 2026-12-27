# VitalSense5 — Server Deployment & Operations Guide

> **Audience:** Server maintainers and DevOps operators deploying **`vitalsense5.web.id`**, **`api.vitalsense5.web.id`**, and **`staging.vitalsense5.web.id`**.
> **Companion contract:** [`web/server-architecture.md`](server-architecture.md)

This runbook reflects the exact production-hardened implementation currently in the repository (`Dockerfile`, `web/backend/requirements.txt`, `web/backend/app.py`, `web/backend/db.py`, `web/backend/auth.py`, `web/backend/ws_routes.py`, `web/frontend/*`, and Raspberry Pi 5 clients `CloudSyncWorker` / `CloudStreamWorker`).

---

## 1. Deployment Readiness & Architecture Summary

### Traffic & Container Layout

```mermaid
flowchart LR
    RPi5["Raspberry Pi 5<br/>(CloudSyncWorker + CloudStreamWorker)"] -->|"HTTPS POST /api/sync/batch<br/>WSS /ws/ingest/{id}?device_type=rpi5"| CF["Cloudflare Edge (TLS 1.3)"]
    ESP["ESP32-S3 Direct (Future Wi-Fi)"] -.->|"WSS /ws/ingest/{id}?device_type=esp32_s3"| CF
    Browser["Browser Operators"] -->|"HTTPS + WSS /ws/dashboard/{id}?ticket=..."| CF
    CF --> Tunnel["cloudflared Tunnel"]
    Tunnel --> Caddy["Caddy Reverse Proxy"]
    Caddy --> Prod["vitalsense5-prod:8000<br/>(--workers 1, proxy network)"]
    Caddy --> Stage["vitalsense5-staging:8000<br/>(Cloudflare Access OTP)"]
    Prod --> ProdVol[("SQLite WAL Volume<br/>/app/data/vitalsense5_web.db")]
    Stage --> StageVol[("Isolated Staging Volume<br/>/app/data/vitalsense5_web.db")]
```

### Hard Runtime Constraints

| Property | Requirement | Reason |
| :--- | :--- | :--- |
| **Uvicorn workers** | **`--workers 1` (MANDATORY)** | `DeviceStreamHub` is in-memory and SQLite WAL requires a single writer. Multi-worker breaks live broadcast and causes `database is locked`. |
| **Platform / Image** | `linux/amd64`, `python:3.12-slim` | Lean image from `web/backend/requirements.txt` (no `PyQt6`, `pyserial`, `Pillow`, `pytest`, or Node.js). Includes `ca-certificates`, `sqlite3`, and `tzdata`. |
| **Container user** | Non-root `appuser` (`uid=1000`, `gid=1000`) | Persistent `/app/data` mount must be writable by `1000:1000`. |
| **Listening port** | `0.0.0.0:8000` on Docker **`proxy` network only** | Do **not** publish host ports (`ports:`) in production or staging overrides. |
| **Graceful shutdown** | `stop_grace_period: 30s` | FastAPI `lifespan` calls `db.flush_and_close()` on `SIGTERM` to checkpoint SQLite WAL cleanly (`PRAGMA wal_checkpoint(TRUNCATE)`). |
| **DSP offloading** | Already implemented | `ws_routes.py` runs `ESP32DeviceProcessor.ingest_message()` via `asyncio.to_thread()` so NumPy/SciPy never stalls the event loop. |
| **Keepalive & timeouts** | `--ws-ping-interval 20 --ws-ping-timeout 20` | Prevents Cloudflare ~100 s idle WebSocket disconnects. Both browser and RPi5 clients auto-reconnect with exponential backoff (`1s → 2s → 5s → 10s → 30s`). |
| **Security headers** | Built into FastAPI middleware | Sets `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: strict-origin-when-cross-origin`, and `Cache-Control: no-store` on `/api/*`. |

### Minimal Server Checkout (Optional Sparse Clone)

The full tracked repository is only ~5.3 MB, and `.dockerignore` already excludes non-web folders from the Docker image automatically. If you also want a **minimal host checkout** that skips unnecessary files on disk:

- **Required on server:**
  - Root files: `Dockerfile`, `.dockerignore`, `.env.example` *(and `docker-compose.local.yml` only if testing locally)*
  - `web/` — FastAPI backend, `web/backend/requirements.txt`, and zero-build Vanilla frontend
  - `assets/` — fonts (`JetBrains Mono`) and SVG icons/favicon served at `/assets`
  - `src/` — **required** because `web/backend/esp32_pipeline.py` imports `PPGEdgePipeline`, `OximetryWindowEstimator`, and the BP JSON models from `src/vitalsense5/` *(desktop packages like `PyQt6`, `pyserial`, and `Pillow` are never installed in the Docker image)*
- **Does NOT need to be pulled on server** *(all except `deploy/` are also excluded from the Docker image by `.dockerignore`)*:
  - `firmware/` — ESP32-S3 PlatformIO C++ firmware
  - `docs/` — project & hardware documentation
  - `tests/` — pytest unit/E2E test suite
  - `examples/` — standalone demo scripts
  - `deploy/` — Raspberry Pi 5 systemd/udev/sudoers files
  - `logs/` — local runtime/endurance logs
  - `artifacts/` — local screenshots & generated outputs
  - `data/` — local SQLite DB & settings (never copy to production; server creates a fresh DB in its Docker volume)

Copy-paste sparse clone commands (future `git pull` commands will stay minimal automatically):

```bash
# Production (main branch)
git clone --filter=blob:none --sparse -b main https://github.com/FarisDvlp/vitalsense5.git /srv/vitalsense5/prod
cd /srv/vitalsense5/prod
git sparse-checkout set web assets src

# Staging (staging branch)
git clone --filter=blob:none --sparse -b staging https://github.com/FarisDvlp/vitalsense5.git /srv/vitalsense5/staging
cd /srv/vitalsense5/staging
git sparse-checkout set web assets src
```

*(Note: `git sparse-checkout` in cone mode automatically keeps root-level files like `Dockerfile`, `.dockerignore`, and `.env.example`.)*

---

## 2. Environment Variable Matrix (Production vs. Staging)

Keep separate env files outside Git (e.g., `.env.prod` and `.env.staging`; `.gitignore` ignores `.env` and `.env.*` while keeping `.env.example`).

Generate strong signing secrets independently for each environment:

```bash
openssl rand -hex 32
```

| Variable | Production (`.env.prod`) | Staging (`.env.staging`) | Notes |
| :--- | :--- | :--- | :--- |
| `VITALSENSE5_ENV` | `production` | `production` | Enables fail-fast secret checks, JSON logs, strict CORS, hidden docs, SSRF guard, and auth gates by default. |
| `TZ` | `Asia/Jakarta` | `Asia/Jakarta` | Log/container timezone (internal DB timestamps remain UTC ISO-8601). |
| `VITALSENSE5_WEB_DB_PATH` | `/app/data/vitalsense5_web.db` | `/app/data/vitalsense5_web.db` | Path inside the container's persistent volume. |
| `VITALSENSE5_SECRET_KEY` | `<64-hex-char random secret>` | `<separate 64-hex-char secret>` | **Required in `production` (`>= 32` chars, cannot contain `CHANGE_ME`).** Server refuses to boot otherwise. |
| `VITALSENSE5_ADMIN_USERNAME` | `admin` (or chosen handle) | `admin` | Username created on initial empty-DB bootstrap only. |
| `VITALSENSE5_ADMIN_PASSWORD` | `<strong password >= 8 chars>` | `<strong password >= 8 chars>` | **Required on first boot with an empty DB in `production` (`>= 8` chars, cannot contain `CHANGE_ME`).** Ignored once `users` table is non-empty — may be removed from `.env.prod` after first boot. |
| `VITALSENSE5_ALLOWED_ORIGINS` | `https://vitalsense5.web.id,https://www.vitalsense5.web.id` | `https://staging.vitalsense5.web.id` | Strict CORS allow-list (comma-separated). Never use `*` in production. |
| `VITALSENSE5_REQUIRE_DEVICE_AUTH` | `true` | `true` | Enforces hashed per-device `X-Device-Key` on `POST /api/sync/batch` and `WS /ws/ingest/{device_id}`. |
| `VITALSENSE5_REQUIRE_DASHBOARD_WS_AUTH` | `true` | `true` | Enforces single-use 30 s WS ticket (`POST /api/auth/ws-ticket` → `?ticket=...`) on `WS /ws/dashboard/{device_id}`. |
| `VITALSENSE5_ENABLE_DOCS` | `false` | `true` *(optional)* | Controls `/docs`, `/redoc`, and `/openapi.json`. Keep `false` on public production. |
| `VITALSENSE5_WEBLAB_ALLOW_PRIVATE_URLS` | `false` | `false` | In `production`, blocks `http://`, `localhost`, `*.local`, `*.internal`, and private/loopback/link-local IPs for Web Lab webhooks. Set `true` only if intentionally forwarding to a LAN lab server. |

---

## 3. Production & Staging `docker-compose.yml` Templates

Place this in the server's deployment Compose stack (assuming the external Docker network `proxy` already exists and connects `caddy` / `cloudflared`).

```yaml
services:
  vitalsense5-prod:
    build:
      context: /srv/vitalsense5/prod
      dockerfile: Dockerfile
    image: vitalsense5-web:prod
    container_name: vitalsense5-prod
    restart: unless-stopped
    stop_grace_period: 30s
    mem_limit: 2g
    env_file:
      - /srv/vitalsense5/env/.env.prod
    volumes:
      - vitalsense5_prod_data:/app/data
    networks:
      - proxy
    expose:
      - "8000"
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)"]
      interval: 30s
      timeout: 5s
      retries: 3
      start_period: 15s

  vitalsense5-staging:
    build:
      context: /srv/vitalsense5/staging
      dockerfile: Dockerfile
    image: vitalsense5-web:staging
    container_name: vitalsense5-staging
    restart: unless-stopped
    stop_grace_period: 30s
    mem_limit: 1g
    env_file:
      - /srv/vitalsense5/env/.env.staging
    volumes:
      - vitalsense5_staging_data:/app/data
    networks:
      - proxy
    expose:
      - "8000"
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)"]
      interval: 30s
      timeout: 5s
      retries: 3
      start_period: 15s

volumes:
  vitalsense5_prod_data:
  vitalsense5_staging_data:

networks:
  proxy:
    external: true
```

> **If using host bind mounts instead of named volumes** (e.g., `/srv/vitalsense5/data/prod:/app/data`), create the directory and set ownership to `appuser` (`uid=1000`, `gid=1000`) **before** starting the container:
>
> ```bash
> mkdir -p /srv/vitalsense5/data/prod /srv/vitalsense5/data/staging
> chown -R 1000:1000 /srv/vitalsense5/data/prod /srv/vitalsense5/data/staging
> ```

---

## 4. Caddyfile Routing & Cloudflare Tunnel / Access Checklist

### Caddyfile Snippet

Caddy automatically upgrades WebSocket connections and forwards `X-Forwarded-For` / `X-Forwarded-Proto` (which Uvicorn consumes via `--proxy-headers --forwarded-allow-ips=*`).

```caddyfile
vitalsense5.web.id, www.vitalsense5.web.id, api.vitalsense5.web.id {
    encode zstd gzip
    reverse_proxy vitalsense5-prod:8000 {
        header_up X-Forwarded-Proto https
        header_up CF-Connecting-IP {header.CF-Connecting-IP}
    }
}

staging.vitalsense5.web.id {
    encode zstd gzip
    reverse_proxy vitalsense5-staging:8000 {
        header_up X-Forwarded-Proto https
        header_up CF-Connecting-IP {header.CF-Connecting-IP}
    }
}
```

### Cloudflare Tunnel & Access Checklist

- [ ] **Tunnel ingress rules** route all four hostnames (`vitalsense5.web.id`, `www.vitalsense5.web.id`, `api.vitalsense5.web.id`, `staging.vitalsense5.web.id`) to Caddy inside the host network. No router ports exposed.
- [ ] **SSL/TLS mode:** Full (strict) with Universal SSL on edge (auto-rotates every ~90 days; **never** pin Cloudflare leaf certs on devices).
- [ ] **WebSockets:** Enabled in Cloudflare Network settings (on by default).
- [ ] **Cloudflare Access (Email OTP):** Protect **`staging.vitalsense5.web.id`** with an Access policy restricted to team emails. Do **not** put Access OTP in front of `api.vitalsense5.web.id` (RPi5/ESP32 devices cannot complete interactive browser OTP).
- [ ] **Cloudflare Free Tier limits compatibility:**
  - Max request body: `100 MB` — RPi5 `CloudSyncWorker` chunks batches to **`<= 200` items / `<= 2 MB`** per `POST /api/sync/batch`.
  - Idle WS timeout: `~100 s` — Uvicorn pings every `20 s` (`--ws-ping-interval 20 --ws-ping-timeout 20`).
  - HTTP timeout: `100 s` — `WebLabForwarder` runs asynchronously in FastAPI `BackgroundTasks`.

---

## 5. First-Boot, Deploy & Post-Deploy Smoke Verification

### First-Boot / Routine Deployment

```bash
# On the server:
cd /srv/vitalsense5/prod
git pull origin main
docker compose up -d --build vitalsense5-prod

# Verify container status & health
docker ps --filter name=vitalsense5-prod
docker logs --tail 50 vitalsense5-prod
```

*(For staging, switch to `/srv/vitalsense5/staging`, branch `staging`, and service `vitalsense5-staging`.)*

### Optional Post-Bootstrap Cleanup

After verifying the initial admin account can log in, you may remove `VITALSENSE5_ADMIN_PASSWORD` from `.env.prod` (it is only read when the `users` table is empty) and rotate the password inside the web UI (**Settings → Account → Change Password**).

### Post-Deploy Smoke Verification (`curl`)

Run these checks right after deploy:

```bash
# 1. Unauthenticated health endpoint -> 200 {"status":"ok"}
curl -sS -w "\nHTTP %{http_code}\n" https://vitalsense5.web.id/health

# 2. Swagger / OpenAPI disabled in production -> 404
curl -sS -o /dev/null -w "DOCS HTTP %{http_code}\n" https://vitalsense5.web.id/docs
curl -sS -o /dev/null -w "OPENAPI HTTP %{http_code}\n" https://vitalsense5.web.id/openapi.json

# 3. Frontend HTML, favicon, and security headers -> 200
curl -sS -D - -o /dev/null https://vitalsense5.web.id/ | grep -iE "HTTP/|x-content-type-options|x-frame-options|referrer-policy"
curl -sS -o /dev/null -w "FAVICON HTTP %{http_code}\n" https://vitalsense5.web.id/favicon.ico

# 4. Device sync auth gate -> 401 without X-Device-Key
curl -sS -o /dev/null -w "UNAUTH SYNC HTTP %{http_code}\n" \
  -X POST -H "Content-Type: application/json" \
  -d '{"device_id":"rpi5-test","items":[]}' \
  https://api.vitalsense5.web.id/api/sync/batch

# 5. Admin login & WS ticket issuance -> 200
TOKEN=$(curl -sS -X POST https://vitalsense5.web.id/api/auth/login \
  -H "Content-Type: application/json" \
  -d '{"username":"admin","password":"<YOUR_ADMIN_PASSWORD>"}' \
  | python3 -c "import sys,json; print(json.load(sys.stdin)['access_token'])")

curl -sS -D - -o /dev/null -H "Authorization: Bearer $TOKEN" https://vitalsense5.web.id/api/auth/me | grep -iE "HTTP/|cache-control"
curl -sS -X POST -H "Authorization: Bearer $TOKEN" https://vitalsense5.web.id/api/auth/ws-ticket
echo ""
```

Expected results: `/health` = `200`, `/docs` = `404`, `/openapi.json` = `404`, `/` = `200` (with `nosniff`, `DENY`, `strict-origin-when-cross-origin`), `/favicon.ico` = `200`, unauthenticated `/api/sync/batch` = `401`, `/api/auth/me` = `200` with `Cache-Control: no-store`, `/api/auth/ws-ticket` = `200 {"ticket":"...","expires_in_s":30}`.

---

## 6. Daily Backup (`03:30 WIB`), Restore Drill & Rollback Runbook

### Online SQLite WAL Backup (`03:30 WIB` Cron)

The Docker image bundles the `sqlite3` CLI specifically for safe, non-blocking online backups while the app is running in WAL mode.

```bash
#!/usr/bin/env bash
set -euo pipefail

BACKUP_DIR="/srv/vitalsense5/backups"
TS="$(TZ=Asia/Jakarta date +%Y%m%d_%H%M%S)"
TMP_DB="/tmp/vs5_backup_${TS}.db"
OUT_FILE="${BACKUP_DIR}/vitalsense5_prod_${TS}.db.gz"

mkdir -p "$BACKUP_DIR"

# 1. Online consistent snapshot inside running container (safe with WAL)
docker exec vitalsense5-prod sqlite3 /app/data/vitalsense5_web.db ".backup '${TMP_DB}'"

# 2. Integrity check inside container before copying out
docker exec vitalsense5-prod sqlite3 "${TMP_DB}" "PRAGMA integrity_check;" | grep -qx "ok"

# 3. Copy to host, compress, and clean temp file in container
docker cp "vitalsense5-prod:${TMP_DB}" - | tar -xO | gzip -9 > "${OUT_FILE}"
docker exec vitalsense5-prod rm -f "${TMP_DB}"

# 4. Retain 14 days locally (encrypt & push ${OUT_FILE} to off-site cloud storage)
find "$BACKUP_DIR" -name "vitalsense5_prod_*.db.gz" -mtime +14 -delete
```

Example crontab entry (server TZ = `Asia/Jakarta`):

```cron
30 3 * * * /srv/vitalsense5/scripts/backup_db.sh >> /var/log/vitalsense5-backup.log 2>&1
```

### Restore Drill (Also Use Before Major Schema Changes)

```bash
# 1. Stop container cleanly (flushes WAL)
docker compose stop vitalsense5-prod

# 2. Locate the target backup
BACKUP_FILE="/srv/vitalsense5/backups/vitalsense5_prod_YYYYMMDD_HHMMSS.db.gz"

# 3. Replace DB inside the Docker volume (removing stale -wal / -shm files)
docker run --rm \
  -v vitalsense5_prod_data:/data \
  -v /srv/vitalsense5/backups:/backups:ro \
  python:3.12-slim sh -c "
    rm -f /data/vitalsense5_web.db-wal /data/vitalsense5_web.db-shm &&
    gzip -dc /backups/$(basename "$BACKUP_FILE") > /data/vitalsense5_web.db &&
    chown 1000:1000 /data/vitalsense5_web.db
  "

# 4. Start container & verify health
docker compose start vitalsense5-prod
curl -sS https://vitalsense5.web.id/health
```

### Application Rollback

```bash
cd /srv/vitalsense5/prod
git log -n 5 --oneline               # identify previous good commit
git checkout <previous-good-sha>
docker compose up -d --build vitalsense5-prod
curl -sS https://vitalsense5.web.id/health
```

If the rolled-back release included a destructive DB migration, restore the pre-deploy backup using the procedure above before starting the older image.

---

## 7. Raspberry Pi 5 Device Onboarding Guide

1. **Provision the device key in the Web UI (Admin only):**
   - Sign in at `https://vitalsense5.web.id` as an **Admin**.
   - Open **Devices** in the left sidebar.
   - Under **Register New Device**, enter:
     - **Device ID** (e.g., `rpi5-ward-01`) — must match the RPi5's `device_id`.
     - **Device Type:** `Raspberry Pi 5 (rpi5)`.
     - **Display Label** (e.g., `Bedside Monitor 1`).
   - Click **Register & Generate API Key**.
   - **Copy the one-time `vs5_dev_...` key** immediately — only its SHA-256 hash is stored server-side.
2. **Configure the Raspberry Pi 5:**
   - Open **Settings → Network / Cloud** on the RPi5 touchscreen (or set `VITALSENSE5_DEVICE_API_KEY` in its systemd environment).
   - Set **Cloud Server URL:** `https://api.vitalsense5.web.id`
   - Set **Device ID:** `rpi5-ward-01` (exact match)
   - Set **Device API Key:** `<paste vs5_dev_... key>`
   - Toggle **Cloud Synchronization** **ON** (pushes patients, sessions, & measurements via `POST /api/sync/batch` in `<= 200` item / `<= 2 MB` chunks).
   - *(Optional)* Toggle **Live WebSocket Streaming** **ON** (streams live PPG waveform & vitals via `wss://api.vitalsense5.web.id/ws/ingest/rpi5-ward-01?device_type=rpi5`). Keep OFF on weak Wi-Fi/battery to save bandwidth and power while batch sync continues working.
3. **Verify connectivity:**
   - **Batch Sync only:** In the Web **Devices** table, `Last Seen` and `Battery` update after a patient/session sync completes, while live status remains **Offline** (intentional — HTTP sync does not fake live streaming).
   - **Live Streaming ON:** Device status flips to **Online** (`Acquiring live` on **Live Monitor**) and automatically flips back to **Offline** on disconnect or server restart.
4. **Key rotation / revocation:**
   - In **Devices**, click **Rotate Key** to issue a new `vs5_dev_...` key — the previous key stops working immediately. Click **Delete** to remove a retired device and revoke its key.

---

## 8. Troubleshooting Reference

| Symptom / Code | Likely Cause | Resolution |
| :--- | :--- | :--- |
| Container exits immediately with `RuntimeError: VITALSENSE5_SECRET_KEY must be set...` | Missing, `< 32` char, or `CHANGE_ME` secret in `production` mode. | Generate with `openssl rand -hex 32`, update `.env.prod` / `.env.staging`, and restart. |
| Container exits on first boot with `RuntimeError: VITALSENSE5_ADMIN_PASSWORD must be set...` | Empty database with missing, `< 8` char, or `CHANGE_ME` bootstrap admin password. | Set a strong `VITALSENSE5_ADMIN_PASSWORD` in `.env.prod` / `.env.staging` and restart. |
| `PermissionError` or `sqlite3.OperationalError: unable to open database file` | Host bind mount `/app/data` is owned by `root` instead of `appuser` (`1000:1000`). | Run `chown -R 1000:1000 <host-data-dir>` and restart the container. |
| `HTTP 401` on `POST /api/sync/batch` | Missing, mismatched, or rotated `X-Device-Key`, or `device_id` doesn't match the registered key owner. | Verify `device_id` matches exactly and paste a valid/rotated `vs5_dev_...` key on the RPi5. |
| `WS close 4401` on `/ws/ingest/{device_id}` | Invalid/missing `X-Device-Key` (or `?api_key=`) on device WebSocket connect. | Same as above — rotate and re-enter the device API key. |
| `WS close 4401` on `/ws/dashboard/{device_id}` | Expired or reused single-use WS ticket, or logged-out bearer token. | Refresh the browser page or sign in again (tickets expire after 30 s and are strictly single-use). |
| `HTTP 429` on `POST /api/auth/login` | Login rate limiter triggered (10 failed attempts / 300 s per IP or username). | Wait for the `Retry-After` interval (seconds) and retry with correct credentials. If an operator forgot their password, reset it via **Settings → User Management → Reset Password**. |
| `HTTP 400` saving Web Lab Target URL | SSRF / TLS guard rejected `http://`, `localhost`, `*.local`, `*.internal`, or private/loopback IP. | Use a public `https://` endpoint. Only set `VITALSENSE5_WEBLAB_ALLOW_PRIVATE_URLS=true` if intentionally targeting a trusted LAN endpoint. |
| Dashboard shows brief `Connecting...` / `Disconnected` every ~100 s | Cloudflare idle WS timeout or transient network drop. | Confirm `--ws-ping-interval 20 --ws-ping-timeout 20` is present in container `CMD` and Caddy is not stripping WebSocket `Upgrade`/`Connection` headers. Clients reconnect automatically with backoff. |
| Live updates work for one browser tab or drop randomly | Container accidentally launched with `--workers 2+`. | Confirm `--workers 1` in `Dockerfile` and no Gunicorn/compose command override. |
