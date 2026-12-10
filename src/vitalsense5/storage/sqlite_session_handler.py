"""SQLite-backed SessionCommandPort managing measurement sessions and snapshots."""

from __future__ import annotations

from dataclasses import replace
import json
import sqlite3
import threading
from typing import Any
import uuid

from vitalsense5.contracts import (
    AuthPort,
    MeasurementSessionRecord,
    PatientRecord,
    PatientStorePort,
    SavedMeasurementRecord,
    VitalSnapshot,
)

from .sqlite_db import SQLiteDatabase, utc_now_iso


def _row_to_session(row: sqlite3.Row) -> MeasurementSessionRecord:
    return MeasurementSessionRecord(
        id=str(row["id"]),
        device_id=str(row["device_id"]),
        patient_id=str(row["patient_id"]),
        operator_user_id=(
            str(row["operator_user_id"]) if row["operator_user_id"] is not None else None
        ),
        status=str(row["status"]),
        started_at=str(row["started_at"]),
        finished_at=str(row["finished_at"]) if row["finished_at"] is not None else None,
        notes=str(row["notes"]) if "notes" in row.keys() and row["notes"] is not None else "",
        sync_status=str(row["sync_status"]),
        updated_at=str(row["updated_at"]),
    )


def _opt_float(row: sqlite3.Row, keys: set[str], key: str) -> float | None:
    if key not in keys or row[key] is None:
        return None
    return float(row[key])


def _row_to_measurement(row: sqlite3.Row) -> SavedMeasurementRecord:
    keys = set(row.keys())
    return SavedMeasurementRecord(
        id=str(row["id"]),
        session_id=str(row["session_id"]),
        device_id=str(row["device_id"]),
        patient_id=str(row["patient_id"]),
        operator_user_id=(
            str(row["operator_user_id"]) if row["operator_user_id"] is not None else None
        ),
        record_type=str(row["record_type"]),
        prv_ms=_opt_float(row, keys, "prv_ms"),
        prv_mean_ms=_opt_float(row, keys, "prv_mean_ms"),
        prv_sdnn_ms=_opt_float(row, keys, "prv_sdnn_ms"),
        prv_pnn50_pct=_opt_float(row, keys, "prv_pnn50_pct"),
        prv_lf_ms2=_opt_float(row, keys, "prv_lf_ms2"),
        prv_hf_ms2=_opt_float(row, keys, "prv_hf_ms2"),
        prv_lf_hf_ratio=_opt_float(row, keys, "prv_lf_hf_ratio"),
        rr_brpm=float(row["rr_brpm"]) if row["rr_brpm"] is not None else None,
        pi_percent=float(row["pi_percent"]) if row["pi_percent"] is not None else None,
        spo2_percent=float(row["spo2_percent"]) if row["spo2_percent"] is not None else None,
        sbp_mmhg=int(row["sbp_mmhg"]) if row["sbp_mmhg"] is not None else None,
        dbp_mmhg=int(row["dbp_mmhg"]) if row["dbp_mmhg"] is not None else None,
        bpm=int(row["bpm"]) if row["bpm"] is not None else None,
        sqi=float(row["sqi"]) if row["sqi"] is not None else None,
        waveform_json=str(row["waveform_json"]) if row["waveform_json"] is not None else None,
        notes=str(row["notes"]) if "notes" in keys and row["notes"] is not None else "",
        recorded_at=str(row["recorded_at"]),
        sync_status=str(row["sync_status"]),
        updated_at=str(row["updated_at"]),
    )


def _session_payload(rec: MeasurementSessionRecord) -> dict[str, Any]:
    return {
        "id": rec.id,
        "device_id": rec.device_id,
        "patient_id": rec.patient_id,
        "operator_user_id": rec.operator_user_id,
        "status": rec.status,
        "started_at": rec.started_at,
        "finished_at": rec.finished_at,
        "notes": rec.notes,
        "updated_at": rec.updated_at,
    }


def _measurement_payload(rec: SavedMeasurementRecord) -> dict[str, Any]:
    return {
        "id": rec.id,
        "session_id": rec.session_id,
        "device_id": rec.device_id,
        "patient_id": rec.patient_id,
        "operator_user_id": rec.operator_user_id,
        "record_type": rec.record_type,
        "prv_ms": rec.prv_ms,
        "prv_mean_ms": rec.prv_mean_ms,
        "prv_sdnn_ms": rec.prv_sdnn_ms,
        "prv_pnn50_pct": rec.prv_pnn50_pct,
        "prv_lf_ms2": rec.prv_lf_ms2,
        "prv_hf_ms2": rec.prv_hf_ms2,
        "prv_lf_hf_ratio": rec.prv_lf_hf_ratio,
        "rr_brpm": rec.rr_brpm,
        "pi_percent": rec.pi_percent,
        "spo2_percent": rec.spo2_percent,
        "sbp_mmhg": rec.sbp_mmhg,
        "dbp_mmhg": rec.dbp_mmhg,
        "bpm": rec.bpm,
        "sqi": rec.sqi,
        "waveform_json": rec.waveform_json,
        "notes": rec.notes,
        "recorded_at": rec.recorded_at,
        "updated_at": rec.updated_at,
    }


def _avg_float(values: list[float | None]) -> float | None:
    clean = [float(v) for v in values if v is not None]
    if not clean:
        return None
    return round(sum(clean) / len(clean), 3)


def _avg_int(values: list[int | None]) -> int | None:
    clean = [int(v) for v in values if v is not None]
    if not clean:
        return None
    return int(round(sum(clean) / len(clean)))


class SQLiteSessionCommandHandler:
    """Persistent SessionCommandPort storing measurement sessions and snapshots in SQLite."""

    def __init__(
        self,
        db: SQLiteDatabase,
        *,
        device_id: str = "rpi5-main",
        patient_store: PatientStorePort | None = None,
        auth_store: AuthPort | None = None,
    ) -> None:
        self._db = db
        self._device_id = device_id
        self._patient_store = patient_store
        self._auth_store = auth_store
        self._lock = threading.Lock()
        self._active_session: MeasurementSessionRecord | None = self._load_latest_active_session()

    def _load_latest_active_session(self) -> MeasurementSessionRecord | None:
        row = self._db.query_one(
            "SELECT * FROM measurement_sessions WHERE status = 'active' ORDER BY started_at DESC LIMIT 1"
        )
        return _row_to_session(row) if row is not None else None

    def _resolve_operator_id(self, operator_user_id: str | None = None) -> str | None:
        if operator_user_id is not None:
            return operator_user_id
        if self._auth_store is not None:
            sess = self._auth_store.current_session()
            if sess is not None:
                return sess.user_id
        return None

    def _close_session_locked(
        self,
        conn: sqlite3.Connection,
        session: MeasurementSessionRecord,
        *,
        status: str,
        now: str,
        notes: str = "",
    ) -> MeasurementSessionRecord:
        clean_notes = str(notes or "").strip() if notes else session.notes
        conn.execute(
            """
            UPDATE measurement_sessions
            SET status = ?, finished_at = ?, notes = ?, sync_status = 'pending', updated_at = ?
            WHERE id = ?
            """,
            (status, now, clean_notes, now, session.id),
        )
        updated = replace(
            session,
            status=status,
            finished_at=now,
            notes=clean_notes,
            sync_status="pending",
            updated_at=now,
        )
        self._db.enqueue_outbox(
            conn,
            entity_type="measurement_session",
            entity_id=updated.id,
            operation="upsert",
            payload=_session_payload(updated),
        )
        return updated

    def _insert_session_locked(
        self,
        conn: sqlite3.Connection,
        *,
        patient_id: str,
        operator_user_id: str | None,
        now: str,
    ) -> MeasurementSessionRecord:
        session = MeasurementSessionRecord(
            id=str(uuid.uuid4()),
            device_id=self._device_id,
            patient_id=patient_id,
            operator_user_id=operator_user_id,
            status="active",
            started_at=now,
            finished_at=None,
            sync_status="pending",
            updated_at=now,
        )
        conn.execute(
            """
            INSERT INTO measurement_sessions (
                id, device_id, patient_id, operator_user_id,
                status, started_at, finished_at, sync_status, updated_at
            ) VALUES (?, ?, ?, ?, 'active', ?, NULL, 'pending', ?)
            """,
            (
                session.id,
                session.device_id,
                session.patient_id,
                session.operator_user_id,
                session.started_at,
                session.updated_at,
            ),
        )
        self._db.enqueue_outbox(
            conn,
            entity_type="measurement_session",
            entity_id=session.id,
            operation="upsert",
            payload=_session_payload(session),
        )
        return session

    def get_active_session(self) -> MeasurementSessionRecord | None:
        """Return the currently active MeasurementSessionRecord, if any."""
        with self._lock:
            return self._active_session

    def start_session(
        self,
        patient_id: str,
        operator_user_id: str | None = None,
    ) -> MeasurementSessionRecord:
        """Create and persist a new active measurement session for the given patient."""
        resolved_operator = self._resolve_operator_id(operator_user_id)
        now = utc_now_iso()
        with self._lock:
            with self._db.transaction() as conn:
                patient_row = conn.execute(
                    "SELECT id FROM patients WHERE id = ?",
                    (patient_id,),
                ).fetchone()
                if patient_row is None:
                    raise KeyError(f"Unknown patient_id: {patient_id!r}")

                if self._active_session is not None and self._active_session.status == "active":
                    self._close_session_locked(
                        conn, self._active_session, status="finished", now=now
                    )

                session = self._insert_session_locked(
                    conn,
                    patient_id=patient_id,
                    operator_user_id=resolved_operator,
                    now=now,
                )
            self._active_session = session
            return session

    def restart_session(self) -> MeasurementSessionRecord:
        """Close the active session (preserving saved snapshots) and start a fresh active one."""
        now = utc_now_iso()
        with self._lock:
            current = self._active_session
            if current is None:
                active_patient = (
                    self._patient_store.get_active_patient()
                    if self._patient_store is not None
                    else None
                )
                if active_patient is None:
                    raise RuntimeError("No active session or patient available to restart")
                patient_id = active_patient.patient_id
                operator_id = self._resolve_operator_id()
            else:
                patient_id = current.patient_id
                operator_id = current.operator_user_id or self._resolve_operator_id()

            with self._db.transaction() as conn:
                if current is not None and current.status == "active":
                    self._close_session_locked(conn, current, status="finished", now=now)
                new_session = self._insert_session_locked(
                    conn,
                    patient_id=patient_id,
                    operator_user_id=operator_id,
                    now=now,
                )
            self._active_session = new_session
            return new_session

    def cancel_session(self) -> tuple[bool, str]:
        """Mark the active measurement session as cancelled."""
        now = utc_now_iso()
        with self._lock:
            current = self._active_session
            if current is None:
                return False, "No active measurement session"
            with self._db.transaction() as conn:
                cancelled = self._close_session_locked(
                    conn, current, status="cancelled", now=now
                )
            self._active_session = None
            return True, f"Session {cancelled.id} cancelled"

    def finish_session(self, *, notes: str = "") -> tuple[bool, str]:
        """Finalize the active session, write summary & outbox, and commit safely."""
        now = utc_now_iso()
        clean_notes = str(notes or "").strip()
        with self._lock:
            current = self._active_session
            if current is None:
                return False, "No active measurement session"

            with self._db.transaction() as conn:
                rows = conn.execute(
                    "SELECT * FROM vital_measurements WHERE session_id = ? AND record_type = 'manual_save' ORDER BY recorded_at ASC",
                    (current.id,),
                ).fetchall()
                measurements = [_row_to_measurement(r) for r in rows]

                summary_payload: dict[str, Any] | None = None
                if measurements:
                    summary = SavedMeasurementRecord(
                        id=str(uuid.uuid4()),
                        session_id=current.id,
                        device_id=current.device_id,
                        patient_id=current.patient_id,
                        operator_user_id=current.operator_user_id,
                        record_type="session_summary",
                        prv_ms=_avg_float([m.prv_ms for m in measurements]),
                        prv_mean_ms=_avg_float([m.prv_mean_ms for m in measurements]),
                        prv_sdnn_ms=_avg_float([m.prv_sdnn_ms for m in measurements]),
                        prv_pnn50_pct=_avg_float([m.prv_pnn50_pct for m in measurements]),
                        prv_lf_ms2=_avg_float([m.prv_lf_ms2 for m in measurements]),
                        prv_hf_ms2=_avg_float([m.prv_hf_ms2 for m in measurements]),
                        prv_lf_hf_ratio=_avg_float([m.prv_lf_hf_ratio for m in measurements]),
                        rr_brpm=_avg_float([m.rr_brpm for m in measurements]),
                        pi_percent=_avg_float([m.pi_percent for m in measurements]),
                        spo2_percent=_avg_float([m.spo2_percent for m in measurements]),
                        sbp_mmhg=_avg_int([m.sbp_mmhg for m in measurements]),
                        dbp_mmhg=_avg_int([m.dbp_mmhg for m in measurements]),
                        bpm=_avg_int([m.bpm for m in measurements]),
                        sqi=_avg_float([m.sqi for m in measurements]),
                        waveform_json=None,
                        notes=clean_notes,
                        recorded_at=now,
                        sync_status="pending",
                        updated_at=now,
                    )
                    conn.execute(
                        """
                        INSERT INTO vital_measurements (
                            id, session_id, device_id, patient_id, operator_user_id,
                            record_type, prv_ms, prv_mean_ms, prv_sdnn_ms, prv_pnn50_pct,
                            prv_lf_ms2, prv_hf_ms2, prv_lf_hf_ratio, rr_brpm, pi_percent, spo2_percent,
                            sbp_mmhg, dbp_mmhg, bpm, sqi, waveform_json, notes,
                            recorded_at, sync_status, updated_at
                        ) VALUES (?, ?, ?, ?, ?, 'session_summary', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, 'pending', ?)
                        """,
                        (
                            summary.id,
                            summary.session_id,
                            summary.device_id,
                            summary.patient_id,
                            summary.operator_user_id,
                            summary.prv_ms,
                            summary.prv_mean_ms,
                            summary.prv_sdnn_ms,
                            summary.prv_pnn50_pct,
                            summary.prv_lf_ms2,
                            summary.prv_hf_ms2,
                            summary.prv_lf_hf_ratio,
                            summary.rr_brpm,
                            summary.pi_percent,
                            summary.spo2_percent,
                            summary.sbp_mmhg,
                            summary.dbp_mmhg,
                            summary.bpm,
                            summary.sqi,
                            summary.notes,
                            summary.recorded_at,
                            summary.updated_at,
                        ),
                    )
                    summary_payload = _measurement_payload(summary)
                    self._db.enqueue_outbox(
                        conn,
                        entity_type="vital_measurement",
                        entity_id=summary.id,
                        operation="upsert",
                        payload=summary_payload,
                    )

                finished = self._close_session_locked(
                    conn, current, status="finished", now=now, notes=clean_notes
                )

            self._active_session = None
            return True, f"Session {finished.id} finished"

    def save_snapshot(
        self,
        patient_or_snapshot: PatientRecord | VitalSnapshot | None,
        vitals_or_waveform: VitalSnapshot | list[float] | None = None,
        *,
        waveform_samples: list[float] | None = None,
        sqi: float | None = None,
        notes: str = "",
    ) -> tuple[bool, str]:
        """Persist a manual_save vital measurement snapshot into SQLite + sync_outbox."""
        patient: PatientRecord | None = None
        vitals: VitalSnapshot
        resolved_waveform: list[float] | None = waveform_samples
        clean_notes = str(notes or "").strip()

        if isinstance(patient_or_snapshot, VitalSnapshot):
            vitals = patient_or_snapshot
            if isinstance(vitals_or_waveform, list) and resolved_waveform is None:
                resolved_waveform = vitals_or_waveform
        else:
            patient = patient_or_snapshot
            if isinstance(vitals_or_waveform, VitalSnapshot):
                vitals = vitals_or_waveform
            else:
                vitals = VitalSnapshot()

        now = utc_now_iso()
        waveform_str = (
            json.dumps(list(resolved_waveform), separators=(",", ":"))
            if resolved_waveform is not None
            else None
        )

        with self._lock:
            session = self._active_session
            target_patient_id: str | None = (
                patient.patient_id
                if patient is not None
                else (session.patient_id if session is not None else None)
            )
            if target_patient_id is None and self._patient_store is not None:
                active_pat = self._patient_store.get_active_patient()
                if active_pat is not None:
                    target_patient_id = active_pat.patient_id

            if target_patient_id is None:
                return False, "No active patient or measurement session"

            with self._db.transaction() as conn:
                if session is None or session.status != "active":
                    patient_row = conn.execute(
                        "SELECT id FROM patients WHERE id = ?",
                        (target_patient_id,),
                    ).fetchone()
                    if patient_row is None:
                        return False, f"Unknown patient_id: {target_patient_id}"
                    session = self._insert_session_locked(
                        conn,
                        patient_id=target_patient_id,
                        operator_user_id=self._resolve_operator_id(),
                        now=now,
                    )
                    self._active_session = session

                rec = SavedMeasurementRecord(
                    id=str(uuid.uuid4()),
                    session_id=session.id,
                    device_id=self._device_id,
                    patient_id=session.patient_id,
                    operator_user_id=session.operator_user_id,
                    record_type="manual_save",
                    prv_ms=vitals.prv_rmssd_ms,
                    prv_mean_ms=vitals.prv_mean_ms,
                    prv_sdnn_ms=vitals.prv_sdnn_ms,
                    prv_pnn50_pct=vitals.prv_pnn50_pct,
                    prv_lf_ms2=vitals.prv_lf_ms2,
                    prv_hf_ms2=vitals.prv_hf_ms2,
                    prv_lf_hf_ratio=vitals.prv_lf_hf_ratio,
                    rr_brpm=vitals.rr_brpm,
                    pi_percent=vitals.pi_percent,
                    spo2_percent=vitals.spo2_percent,
                    sbp_mmhg=vitals.bp_sys_mmhg,
                    dbp_mmhg=vitals.bp_dia_mmhg,
                    bpm=vitals.bpm,
                    sqi=sqi,
                    waveform_json=waveform_str,
                    notes=clean_notes,
                    recorded_at=now,
                    sync_status="pending",
                    updated_at=now,
                )
                conn.execute(
                    """
                    INSERT INTO vital_measurements (
                        id, session_id, device_id, patient_id, operator_user_id,
                        record_type, prv_ms, prv_mean_ms, prv_sdnn_ms, prv_pnn50_pct,
                        prv_lf_ms2, prv_hf_ms2, prv_lf_hf_ratio, rr_brpm, pi_percent, spo2_percent,
                        sbp_mmhg, dbp_mmhg, bpm, sqi, waveform_json, notes,
                        recorded_at, sync_status, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 'manual_save', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                    """,
                    (
                        rec.id,
                        rec.session_id,
                        rec.device_id,
                        rec.patient_id,
                        rec.operator_user_id,
                        rec.prv_ms,
                        rec.prv_mean_ms,
                        rec.prv_sdnn_ms,
                        rec.prv_pnn50_pct,
                        rec.prv_lf_ms2,
                        rec.prv_hf_ms2,
                        rec.prv_lf_hf_ratio,
                        rec.rr_brpm,
                        rec.pi_percent,
                        rec.spo2_percent,
                        rec.sbp_mmhg,
                        rec.dbp_mmhg,
                        rec.bpm,
                        rec.sqi,
                        rec.waveform_json,
                        rec.notes,
                        rec.recorded_at,
                        rec.updated_at,
                    ),
                )
                self._db.enqueue_outbox(
                    conn,
                    entity_type="vital_measurement",
                    entity_id=rec.id,
                    operation="upsert",
                    payload=_measurement_payload(rec),
                )

        if patient is not None:
            return True, f"Snapshot saved for {patient.name}"
        return True, "Snapshot saved"

    def toggle_recording(
        self,
        active: bool,
        patient: PatientRecord | None,
    ) -> tuple[bool, str]:
        """Compatibility bridge mapping legacy RECORD toggle to SQLite session lifecycle."""
        if active:
            target = patient
            if target is None and self._patient_store is not None:
                target = self._patient_store.get_active_patient()
            if target is None:
                return False, "No active patient selected"
            self.start_session(target.patient_id)
            return True, f"Recording started for {target.name}"

        if self._active_session is None:
            return True, "Recording stopped"
        ok, msg = self.finish_session()
        return ok, msg

    def list_sessions(self, patient_id: str | None = None) -> list[MeasurementSessionRecord]:
        """Return persisted measurement sessions optionally filtered by patient_id."""
        if patient_id is None:
            rows = self._db.query_all(
                "SELECT * FROM measurement_sessions ORDER BY started_at DESC"
            )
        else:
            rows = self._db.query_all(
                "SELECT * FROM measurement_sessions WHERE patient_id = ? ORDER BY started_at DESC",
                (patient_id,),
            )
        return [_row_to_session(r) for r in rows]

    def list_measurements(
        self, session_id: str | None = None
    ) -> list[SavedMeasurementRecord]:
        """Return persisted vital measurements optionally filtered by session_id."""
        if session_id is None:
            rows = self._db.query_all(
                "SELECT * FROM vital_measurements ORDER BY recorded_at ASC"
            )
        else:
            rows = self._db.query_all(
                "SELECT * FROM vital_measurements WHERE session_id = ? ORDER BY recorded_at ASC",
                (session_id,),
            )
        return [_row_to_measurement(r) for r in rows]


__all__ = ["SQLiteSessionCommandHandler"]
