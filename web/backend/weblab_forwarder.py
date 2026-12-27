"""Async Web Lab Forwarder with delivery logging and retry support."""

from __future__ import annotations

import json
import logging
from typing import Any
import uuid

import httpx

from .db import WebDatabase, utc_now_iso

logger = logging.getLogger(__name__)


class WebLabForwarder:
    """Forwards finalized measurements to a configured external Web Lab endpoint."""

    def __init__(
        self,
        db: WebDatabase,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_s: float = 5.0,
    ) -> None:
        self._db = db
        self._transport = transport
        self._timeout_s = float(timeout_s)

    def build_measurement_payload(
        self,
        *,
        session_id: str,
        measurement: dict[str, Any] | None = None,
        session: dict[str, Any] | None = None,
        patient: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        sess = session or self._db.query_one(
            "SELECT * FROM measurement_sessions WHERE id = ?", (session_id,)
        ) or {}
        meas = measurement
        if meas is None:
            meas = self._db.query_one(
                """
                SELECT * FROM vital_measurements
                WHERE session_id = ?
                ORDER BY CASE WHEN record_type = 'session_summary' THEN 0 ELSE 1 END, recorded_at DESC
                LIMIT 1
                """,
                (session_id,),
            ) or {}
        pat_id = meas.get("patient_id") or sess.get("patient_id")
        pat = patient
        if pat is None and pat_id:
            pat = self._db.query_one("SELECT * FROM patients WHERE id = ?", (str(pat_id),))
        pat = pat or {}

        return {
            "session_id": session_id,
            "measurement_id": meas.get("id"),
            "device_id": meas.get("device_id") or sess.get("device_id"),
            "patient": {
                "id": pat.get("id") or pat_id,
                "name": pat.get("name"),
                "age": pat.get("age"),
                "height_cm": pat.get("height_cm"),
                "weight_kg": pat.get("weight_kg"),
                "gender": pat.get("gender"),
            },
            "metrics": {
                "prv_ms": meas.get("prv_ms"),
                "prv_mean_ms": meas.get("prv_mean_ms"),
                "prv_sdnn_ms": meas.get("prv_sdnn_ms"),
                "prv_pnn50_pct": meas.get("prv_pnn50_pct"),
                "prv_lf_ms2": meas.get("prv_lf_ms2"),
                "prv_hf_ms2": meas.get("prv_hf_ms2"),
                "prv_lf_hf_ratio": meas.get("prv_lf_hf_ratio"),
                "rr_brpm": meas.get("rr_brpm"),
                "pi_percent": meas.get("pi_percent"),
                "spo2_percent": meas.get("spo2_percent"),
                "bp_sys_mmhg": meas.get("sbp_mmhg"),
                "bp_dia_mmhg": meas.get("dbp_mmhg"),
                "bpm": meas.get("bpm"),
                "sqi": meas.get("sqi"),
            },
            "notes": meas.get("notes") or sess.get("notes") or "",
            "recorded_at": meas.get("recorded_at") or sess.get("finished_at") or utc_now_iso(),
        }

    async def _post_payload(
        self,
        *,
        target_url: str,
        api_key: str,
        payload: dict[str, Any],
    ) -> tuple[str, int | None, str]:
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if api_key.strip():
            headers["Authorization"] = f"Bearer {api_key.strip()}"
        try:
            client_kwargs: dict[str, Any] = {"timeout": self._timeout_s}
            if self._transport is not None:
                client_kwargs["transport"] = self._transport
            async with httpx.AsyncClient(**client_kwargs) as client:
                resp = await client.post(target_url, json=payload, headers=headers)
            if 200 <= resp.status_code < 300:
                return "sent", resp.status_code, ""
            return "failed", resp.status_code, f"HTTP {resp.status_code}: {resp.text[:300]}"
        except Exception as exc:
            logger.warning("WebLabForwarder delivery error to %s: %s", target_url, exc)
            return "failed", None, str(exc)

    async def forward_measurement(
        self,
        *,
        session_id: str | None,
        measurement_id: str | None,
        payload: dict[str, Any],
    ) -> dict[str, Any] | None:
        cfg = self._db.get_weblab_config()
        target_url = str(cfg.get("target_url", "")).strip()
        if not cfg.get("enabled") or not target_url:
            return None

        api_key = str(cfg.get("api_key", "")).strip()
        status_str, http_status, err_msg = await self._post_payload(
            target_url=target_url,
            api_key=api_key,
            payload=payload,
        )
        now = utc_now_iso()
        log_id = str(uuid.uuid4())
        payload_json = json.dumps(payload, separators=(",", ":"), default=str)
        with self._db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO weblab_delivery_logs (
                    id, session_id, measurement_id, target_url, status,
                    http_status, error_message, payload_json, attempt_count, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)
                """,
                (
                    log_id,
                    session_id,
                    measurement_id,
                    target_url,
                    status_str,
                    http_status,
                    err_msg,
                    payload_json,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM weblab_delivery_logs WHERE id = ?", (log_id,)
            ).fetchone()
            assert row is not None
            return dict(row)

    async def retry_log(self, log_id: str) -> dict[str, Any]:
        row = self._db.query_one(
            "SELECT * FROM weblab_delivery_logs WHERE id = ?", (log_id,)
        )
        if row is None:
            raise KeyError(f"Unknown weblab log id: {log_id}")

        cfg = self._db.get_weblab_config()
        target_url = str(cfg.get("target_url") or row["target_url"]).strip()
        api_key = str(cfg.get("api_key", "")).strip()
        payload = json.loads(str(row["payload_json"]))

        status_str, http_status, err_msg = await self._post_payload(
            target_url=target_url,
            api_key=api_key,
            payload=payload,
        )
        now = utc_now_iso()
        attempts = int(row.get("attempt_count", 1)) + 1
        with self._db.transaction() as conn:
            conn.execute(
                """
                UPDATE weblab_delivery_logs
                SET target_url = ?, status = ?, http_status = ?, error_message = ?,
                    attempt_count = ?, updated_at = ?
                WHERE id = ?
                """,
                (target_url, status_str, http_status, err_msg, attempts, now, log_id),
            )
            updated = conn.execute(
                "SELECT * FROM weblab_delivery_logs WHERE id = ?", (log_id,)
            ).fetchone()
            assert updated is not None
            return dict(updated)

    def list_logs(self, limit: int = 100) -> list[dict[str, Any]]:
        return self._db.query_all(
            "SELECT * FROM weblab_delivery_logs ORDER BY created_at DESC LIMIT ?",
            (max(1, min(500, int(limit))),),
        )


__all__ = ["WebLabForwarder"]
