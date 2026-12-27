FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Asia/Jakarta \
    VITALSENSE5_ENV=production \
    VITALSENSE5_WEB_DB_PATH=/app/data/vitalsense5_web.db \
    PYTHONPATH=/app:/app/src

WORKDIR /app

# Runtime libs, sqlite3 CLI (for online WAL backups), & timezone data
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    sqlite3 \
    tzdata \
    && rm -rf /var/lib/apt/lists/*

# Create non-root user & writable persistent data directory
RUN groupadd --gid 1000 appuser \
    && useradd --uid 1000 --gid 1000 --create-home appuser \
    && mkdir -p /app/data \
    && chown -R appuser:appuser /app

# Install server-only Python dependencies first for Docker layer caching
COPY web/backend/requirements.txt ./web/backend/requirements.txt
RUN pip install -r web/backend/requirements.txt

# Copy backend, shared DSP/ML package, assets, and zero-build Vanilla frontend
COPY --chown=appuser:appuser . .

USER appuser
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=3)" || exit 1

# CRITICAL: Keep --workers 1 for in-memory DeviceStreamHub + SQLite WAL single-writer safety
CMD ["uvicorn", "web.backend.app:app", \
     "--host", "0.0.0.0", \
     "--port", "8000", \
     "--workers", "1", \
     "--proxy-headers", \
     "--forwarded-allow-ips=*", \
     "--ws-ping-interval", "20", \
     "--ws-ping-timeout", "20"]
