"""Background Cloud Sync Worker pushing SQLite sync_outbox items to VitalSense5 Web Backend."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
import inspect
import json
import logging
import os
import threading
from typing import Any
import urllib.error
import urllib.request

from vitalsense5.contracts import CloudState
from vitalsense5.storage.sqlite_db import SQLiteDatabase, utc_now_iso

logger = logging.getLogger(__name__)

PostFn = Callable[..., tuple[int, dict[str, Any]]]

_ENTITY_SORT_ORDER: dict[str, int] = {
    "patient": 0,
    "measurement_session": 1,
    "vital_measurement": 2,
}


def _default_post_json(
    url: str,
    payload: dict[str, Any],
    timeout_s: float,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    body = json.dumps(payload, separators=(",", ":"), default=str).encode("utf-8")
    req_headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "VitalSense5-RPi5/1.0",
    }
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(
        url,
        data=body,
        headers=req_headers,
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        status_code = int(getattr(resp, "status", 200))
        raw = resp.read().decode("utf-8", errors="replace")
        parsed = json.loads(raw) if raw.strip() else {}
        return status_code, parsed if isinstance(parsed, dict) else {}


def _invoke_post_fn(
    post_fn: PostFn,
    url: str,
    payload: dict[str, Any],
    timeout_s: float,
    headers: dict[str, str],
) -> tuple[int, dict[str, Any]]:
    """Call post_fn with headers when supported, preserving 3-arg legacy callables."""
    if post_fn is _default_post_json:
        return _default_post_json(url, payload, timeout_s, headers=headers)
    try:
        sig = inspect.signature(post_fn)
        params = list(sig.parameters.values())
        accepts_headers = (
            "headers" in sig.parameters
            or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
            or len(params) >= 4
        )
    except (TypeError, ValueError):
        accepts_headers = False
    if accepts_headers:
        return post_fn(url, payload, timeout_s, headers=headers)
    return post_fn(url, payload, timeout_s)


def _chunk_outbox_rows(
    rows: list[dict[str, Any]],
    *,
    max_items: int,
    max_bytes: int,
) -> list[list[dict[str, Any]]]:
    """Sort by FK dependency order and split into bounded chunks safe for Cloudflare limits."""
    ordered = sorted(
        rows,
        key=lambda r: (
            _ENTITY_SORT_ORDER.get(str(r.get("entity_type", "")), 99),
            str(r.get("created_at", "")),
        ),
    )
    chunks: list[list[dict[str, Any]]] = []
    cur_chunk: list[dict[str, Any]] = []
    cur_bytes = 0
    for row in ordered:
        payload_str = str(row.get("payload_json", ""))
        item_bytes = len(payload_str.encode("utf-8")) + 256
        if cur_chunk and (len(cur_chunk) >= max_items or (cur_bytes + item_bytes) > max_bytes):
            chunks.append(cur_chunk)
            cur_chunk = []
            cur_bytes = 0
        cur_chunk.append(row)
        cur_bytes += item_bytes
    if cur_chunk:
        chunks.append(cur_chunk)
    return chunks


class CloudSyncWorker:
    """Thread-safe outbox synchronization worker for Raspberry Pi -> Web Backend."""

    def __init__(
        self,
        db: SQLiteDatabase,
        *,
        enabled: bool = False,
        server_url: str = "http://127.0.0.1:8000",
        device_id: str = "rpi5-main",
        api_key: str = "",
        poll_interval_s: float = 5.0,
        timeout_s: float = 4.0,
        max_batch_items: int = 200,
        max_batch_bytes: int = 2_000_000,
        status_provider: Callable[[], dict[str, Any]] | None = None,
        post_fn: PostFn | None = None,
    ) -> None:
        self._db = db
        self._lock = threading.Lock()
        self._enabled = bool(enabled)
        self._server_url = str(server_url or "").strip().rstrip("/")
        self._device_id = str(device_id or "rpi5-main").strip() or "rpi5-main"
        resolved_key = str(api_key or "").strip() or os.environ.get(
            "VITALSENSE5_DEVICE_API_KEY", ""
        ).strip()
        self._api_key = resolved_key
        self._poll_interval_s = max(0.5, float(poll_interval_s))
        self._timeout_s = max(0.5, float(timeout_s))
        self._max_batch_items = max(1, int(max_batch_items))
        self._max_batch_bytes = max(1024, int(max_batch_bytes))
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
        api_key: str | None = None,
    ) -> None:
        with self._lock:
            if enabled is not None:
                self._enabled = bool(enabled)
            if server_url is not None:
                self._server_url = str(server_url).strip().rstrip("/")
            if device_id is not None:
                self._device_id = str(device_id).strip() or "rpi5-main"
            if api_key is not None:
                clean_key = str(api_key).strip()
                self._api_key = clean_key or os.environ.get(
                    "VITALSENSE5_DEVICE_API_KEY", ""
                ).strip()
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
        """Push pending sync_outbox items to /api/sync/batch in bounded authenticated chunks."""
        with self._lock:
            enabled = self._enabled
            server_url = self._server_url
            device_id = self._device_id
            api_key = self._api_key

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

        headers: dict[str, str] = {}
        if api_key:
            headers["X-Device-Key"] = api_key

        target_url = f"{server_url}/api/sync/batch"
        chunks = _chunk_outbox_rows(
            pending,
            max_items=self._max_batch_items,
            max_bytes=self._max_batch_bytes,
        )

        for chunk in chunks:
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
                    for row in chunk
                ],
            }
            try:
                status_code, resp_json = _invoke_post_fn(
                    self._post_fn, target_url, batch_payload, self._timeout_s, headers
                )
                if 200 <= status_code < 300:
                    accepted = {str(x) for x in resp_json.get("accepted_ids", [])}
                    if not accepted:
                        accepted = {str(r["id"]) for r in chunk}
                    now = utc_now_iso()
                    with self._db.transaction() as conn:
                        for row in chunk:
                            if str(row["id"]) in accepted:
                                conn.execute(
                                    "UPDATE sync_outbox SET status = 'synced', last_error = NULL, updated_at = ? WHERE id = ?",
                                    (now, str(row["id"])),
                                )
                    continue

                err_msg = f"HTTP {status_code}"
                self._record_failure(chunk, err_msg, CloudState.ERROR)
                return CloudState.ERROR
            except urllib.error.HTTPError as exc:
                self._record_failure(chunk, f"HTTP {exc.code}: {exc.reason}", CloudState.ERROR)
                return CloudState.ERROR
            except Exception as exc:
                self._record_failure(chunk, str(exc), CloudState.OFFLINE)
                return CloudState.OFFLINE

        with self._lock:
            self._last_error = ""
            self._cloud_state = CloudState.ONLINE
        return CloudState.ONLINE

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
        logger.warning(
            "CloudSyncWorker sync failed (%s -> %s): %s",
            self._server_url,
            next_state.value,
            error_msg,
        )
        with self._lock:
            self._last_error = error_msg
            self._cloud_state = next_state


def apply_cloud_state(status: Any, worker: CloudSyncWorker | None) -> Any:
    """Overlay CloudSyncWorker state onto a DeviceStatus when cloud sync is enabled."""
    if worker is None or not worker.enabled:
        return status
    return replace(status, cloud_state=worker.cloud_state)


__all__ = ["CloudSyncWorker", "apply_cloud_state"]
