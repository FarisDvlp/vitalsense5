"""SQLite-backed PatientStorePort with sync_outbox enqueueing."""

from __future__ import annotations

import sqlite3
import threading
from typing import Any
import uuid

from vitalsense5.adapters.memory_stores import validate_patient_fields
from vitalsense5.contracts import Gender, PatientRecord

from .sqlite_db import SQLiteDatabase, utc_now_iso


def _row_to_patient(row: sqlite3.Row) -> PatientRecord:
    raw_gender = str(row["gender"])
    gender = Gender.FEMALE if raw_gender == Gender.FEMALE.value else Gender.MALE
    return PatientRecord(
        patient_id=str(row["id"]),
        name=str(row["name"]),
        age=int(row["age"]),
        height_cm=int(row["height_cm"]),
        weight_kg=int(row["weight_kg"]),
        gender=gender,
    )


def _patient_outbox_payload(
    record: PatientRecord,
    *,
    created_by_user_id: str | None,
    created_at: str,
    updated_at: str,
) -> dict[str, Any]:
    return {
        "id": record.patient_id,
        "name": record.name,
        "age": record.age,
        "height_cm": record.height_cm,
        "weight_kg": record.weight_kg,
        "gender": record.gender.value,
        "created_by_user_id": created_by_user_id,
        "created_at": created_at,
        "updated_at": updated_at,
    }


class SQLitePatientStore:
    """Persistent PatientStorePort backed by SQLite patients & sync_outbox tables."""

    def __init__(
        self,
        db: SQLiteDatabase,
        *,
        active_patient_id: str | None = None,
    ) -> None:
        self._db = db
        self._lock = threading.Lock()
        self._active_id: str | None = None

        existing = self.list_patients()
        if active_patient_id is not None:
            if not any(p.patient_id == active_patient_id for p in existing):
                raise KeyError(f"Unknown active_patient_id: {active_patient_id!r}")
            self._active_id = active_patient_id
        elif existing:
            self._active_id = existing[0].patient_id

    def list_patients(self) -> list[PatientRecord]:
        """Return all stored patient records ordered by creation time."""
        rows = self._db.query_all("SELECT * FROM patients ORDER BY created_at ASC")
        return [_row_to_patient(row) for row in rows]

    def get_active_patient(self) -> PatientRecord | None:
        """Return the currently active patient, or fallback to first patient if any."""
        with self._lock:
            active_id = self._active_id
        if active_id is not None:
            row = self._db.query_one("SELECT * FROM patients WHERE id = ?", (active_id,))
            if row is not None:
                return _row_to_patient(row)

        first = self._db.query_one("SELECT * FROM patients ORDER BY created_at ASC LIMIT 1")
        if first is None:
            with self._lock:
                self._active_id = None
            return None
        record = _row_to_patient(first)
        with self._lock:
            self._active_id = record.patient_id
        return record

    def set_active_patient(self, patient_id: str) -> PatientRecord:
        """Select the active patient by ID, raising KeyError if unknown."""
        row = self._db.query_one("SELECT * FROM patients WHERE id = ?", (patient_id,))
        if row is None:
            raise KeyError(f"Unknown patient_id: {patient_id!r}")
        record = _row_to_patient(row)
        with self._lock:
            self._active_id = record.patient_id
        return record

    def create_patient(
        self,
        name: str,
        age: int,
        height_cm: int,
        weight_kg: int,
        gender: Gender | str = Gender.MALE,
        *,
        created_by_user_id: str | None = None,
    ) -> PatientRecord:
        """Validate, store, auto-activate, and enqueue a new patient record."""
        cleaned_name, valid_age, valid_height, valid_weight, valid_gender = (
            validate_patient_fields(name, age, height_cm, weight_kg, gender)
        )
        now = utc_now_iso()
        patient_id = str(uuid.uuid4())
        record = PatientRecord(
            patient_id=patient_id,
            name=cleaned_name,
            age=valid_age,
            height_cm=valid_height,
            weight_kg=valid_weight,
            gender=valid_gender,
        )
        with self._db.transaction() as conn:
            conn.execute(
                """
                INSERT INTO patients (
                    id, name, age, height_cm, weight_kg, gender,
                    created_by_user_id, sync_status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    record.patient_id,
                    record.name,
                    record.age,
                    record.height_cm,
                    record.weight_kg,
                    record.gender.value,
                    created_by_user_id,
                    now,
                    now,
                ),
            )
            self._db.enqueue_outbox(
                conn,
                entity_type="patient",
                entity_id=record.patient_id,
                operation="upsert",
                payload=_patient_outbox_payload(
                    record,
                    created_by_user_id=created_by_user_id,
                    created_at=now,
                    updated_at=now,
                ),
            )
        with self._lock:
            self._active_id = record.patient_id
        return record

    def update_patient(
        self,
        patient_id: str,
        name: str,
        age: int,
        height_cm: int,
        weight_kg: int,
        gender: Gender | str = Gender.MALE,
    ) -> PatientRecord:
        """Validate and update an existing patient record, raising KeyError if unknown."""
        cleaned_name, valid_age, valid_height, valid_weight, valid_gender = (
            validate_patient_fields(name, age, height_cm, weight_kg, gender)
        )
        now = utc_now_iso()
        with self._db.transaction() as conn:
            existing = conn.execute(
                "SELECT * FROM patients WHERE id = ?",
                (patient_id,),
            ).fetchone()
            if existing is None:
                raise KeyError(f"Unknown patient_id: {patient_id!r}")

            conn.execute(
                """
                UPDATE patients
                SET name = ?, age = ?, height_cm = ?, weight_kg = ?, gender = ?,
                    sync_status = 'pending', updated_at = ?
                WHERE id = ?
                """,
                (
                    cleaned_name,
                    valid_age,
                    valid_height,
                    valid_weight,
                    valid_gender.value,
                    now,
                    patient_id,
                ),
            )
            updated = PatientRecord(
                patient_id=patient_id,
                name=cleaned_name,
                age=valid_age,
                height_cm=valid_height,
                weight_kg=valid_weight,
                gender=valid_gender,
            )
            self._db.enqueue_outbox(
                conn,
                entity_type="patient",
                entity_id=patient_id,
                operation="upsert",
                payload=_patient_outbox_payload(
                    updated,
                    created_by_user_id=(
                        str(existing["created_by_user_id"])
                        if existing["created_by_user_id"] is not None
                        else None
                    ),
                    created_at=str(existing["created_at"]),
                    updated_at=now,
                ),
            )
            return updated

    def delete_patient(self, patient_id: str) -> None:
        """Delete a patient record by ID, enqueuing delete event and falling back active patient."""
        now = utc_now_iso()
        with self._db.transaction() as conn:
            existing = conn.execute(
                "SELECT id FROM patients WHERE id = ?",
                (patient_id,),
            ).fetchone()
            if existing is None:
                raise KeyError(f"Unknown patient_id: {patient_id!r}")

            conn.execute("DELETE FROM patients WHERE id = ?", (patient_id,))
            self._db.enqueue_outbox(
                conn,
                entity_type="patient",
                entity_id=patient_id,
                operation="delete",
                payload={"id": patient_id, "deleted_at": now},
            )

        with self._lock:
            if self._active_id == patient_id:
                first = self._db.query_one(
                    "SELECT id FROM patients ORDER BY created_at ASC LIMIT 1"
                )
                self._active_id = str(first["id"]) if first is not None else None


__all__ = ["SQLitePatientStore"]
