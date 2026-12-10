"""Background Cloud Sync Worker pushing SQLite sync_outbox items to VitalSense5 Web Backend."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
import json
import logging
import threading
import time
from typing import Any
import urllib.error
import urllib.request

from vitalsense5.contracts import CloudState
from vitalsense5.storage.sqlite_db import SQLiteDatabase, utc_now_iso

logger = logging.getLogger(__name__)

PostFn = Callable[[str, dict[str, Any], float], tuple[int, dict[str, Any]]]


def _default_post_json(
    url: str,
    payload: dict[str, Any],
    timeout_s: float,
) -> tuple[int, dict[str, Any]]:
    body = json.dumps(payload, separators=(",", ":"), default=str).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        status_code = int(getattr(resp, "status", 200))
        raw = resp.read().decode("utf-8", errors="replace")
        parsed = json.loads(raw) if raw.strip() else {}
        return status_code, parsed if isinstance(parsed, dict) else {}


class CloudSyncWorker:
    """Thread-safe outbox synchronization worker for Raspberry Pi -> Web Backend."""

    def __init__(
        self,
        db: SQLiteDatabase,
        *,
        enabled: bool = False,
        server_url: str = "http://127.0.0.1:8000",
        device_id: str = "rpi5-main",
        poll_interval_s: float = 5.0,
        timeout_s: float = 4.0,
        status_provider: Callable[[], dict[str, Any]] | None = None,
        post_fn: PostFn | None = None,
    ) -> None:
        self._db = db
        self._lock = threading.Lock()
        self._enabled = bool(enabled)
        self._server_url = str(server_url or "").strip().rstrip("/")
        self._device_id = str(device_id or "rpi5-main").strip() or "rpi5-main"
        self._poll_interval_s = max(0.5, float(poll_interval_s))
        self._timeout_s = max(0.5, float(timeout_s))
        self._status_provider = status_provider
        self._post_fn = post_fn or _default_post_json

        self._cloud_state = CloudState.OFFLINE
        self._last_error: str = ""
        self._running = False
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def enabled(self) -> bool:
        with self._lock:
            return self._enabled

    @property
    def cloud_state(self) -> CloudState:
        with self._lock:
            return self._cloud_state

    @property
    def last_error(self) -> str:
        with self._lock:
            return self._last_error

    def configure(
        self,
        *,
        enabled: bool | None = None,
        server_url: str | None = None,
        device_id: str | None = None,
    ) -> None:
        with self._lock:
            if enabled is not None:
                self._enabled = bool(enabled)
            if server_url is not None:
                self._server_url = str(server_url).strip().rstrip("/")
            if device_id is not None:
                self._device_id = str(device_id).strip() or "rpi5-main"
            if not self._enabled:
                self._cloud_state = CloudState.OFFLINE

    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
            self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="vitalsense5-cloud-sync",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        with self._lock:
            self._running = False
            self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.sync_once()
            except Exception as exc:
                logger.warning("CloudSyncWorker loop error: %s", exc)
            self._stop_event.wait(self._poll_interval_s)

    def sync_once(self) -> CloudState:
        """Push all pending sync_outbox items to /api/sync/batch and update local states."""
        with self._lock:
            enabled = self._enabled
            server_url = self._server_url
            device_id = self._device_id

        if not enabled or not server_url or self._db.is_closed:
            with self._lock:
                self._cloud_state = CloudState.OFFLINE
            return CloudState.OFFLINE

        pending = self._db.list_outbox(status="pending")
        if not pending:
            return self.cloud_state

        with self._lock:
            self._cloud_state = CloudState.SYNCING

        dev_meta: dict[str, Any] = {}
        if self._status_provider is not None:
            try:
                dev_meta = dict(self._status_provider() or {})
            except Exception:
                dev_meta = {}

        batch_payload: dict[str, Any] = {
            "device_id": device_id,
            "device_type": "rpi5",
            "battery_pct": int(dev_meta.get("battery_pct", 95)),
            "uart_connected": bool(dev_meta.get("uart_connected", True)),
            "esp32_connected": bool(dev_meta.get("esp32_connected", True)),
            "items": [
                {
                    "id": str(row["id"]),
                    "entity_type": str(row["entity_type"]),
                    "entity_id": str(row["entity_id"]),
                    "operation": str(row["operation"]),
                    "payload_json": str(row["payload_json"]),
                }
                for row in pending
            ],
        }

        target_url = f"{server_url}/api/sync/batch"
        try:
            status_code, resp_json = self._post_fn(target_url, batch_payload, self._timeout_s)
            if 200 <= status_code < 300:
                accepted = set(str(x) for x in resp_json.get("accepted_ids", []))
                if not accepted:
                    accepted = {str(r["id"]) for r in pending}
                now = utc_now_iso()
                with self._db.transaction() as conn:
                    for row in pending:
                        if str(row["id"]) in accepted:
                            conn.execute(
                                "UPDATE sync_outbox SET status = 'synced', last_error = NULL, updated_at = ? WHERE id = ?",
                                (now, str(row["id"])),
                            )
                with self._lock:
                    self._last_error = ""
                    self._cloud_state = CloudState.ONLINE
                return CloudState.ONLINE

            err_msg = f"HTTP {status_code}"
            self._record_failure(pending, err_msg, CloudState.ERROR)
            return CloudState.ERROR
        except urllib.error.HTTPError as exc:
            self._record_failure(pending, f"HTTP {exc.code}: {exc.reason}", CloudState.ERROR)
            return CloudState.ERROR
        except Exception as exc:
            self._record_failure(pending, str(exc), CloudState.OFFLINE)
            return CloudState.OFFLINE

    def _record_failure(
        self,
        pending: list[dict[str, Any]],
        error_msg: str,
        next_state: CloudState,
    ) -> None:
        now = utc_now_iso()
        try:
            with self._db.transaction() as conn:
                for row in pending:
                    conn.execute(
                        """
                        UPDATE sync_outbox
                        SET retry_count = retry_count + 1, last_error = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (error_msg[:400], now, str(row["id"])),
                    )
        except Exception:
            pass
        with self._lock:
            self._last_error = error_msg
            self._cloud_state = next_state


def apply_cloud_state(status: Any, worker: CloudSyncWorker | None) -> Any:
    """Overlay CloudSyncWorker state onto a DeviceStatus when cloud sync is enabled."""
    if worker is None or not worker.enabled:
        return status
    return replace(status, cloud_state=worker.cloud_state)


__all__ = ["CloudSyncWorker", "apply_cloud_state"]
