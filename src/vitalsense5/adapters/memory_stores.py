"""In-memory patient, settings, and session command adapters for PC testing."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timezone
import hashlib
import hmac
import secrets
import threading
import uuid

from vitalsense5.contracts import (
    AuthSession,
    Gender,
    MeasurementSessionRecord,
    PatientRecord,
    UserRecord,
    VitalSnapshot,
)
from .settings_store import InMemorySettingsStore

PATIENT_BOUNDS: dict[str, tuple[int, int]] = {
    "age": (1, 120),
    "height_cm": (30, 250),
    "weight_kg": (1, 300),
}


def validate_patient_fields(
    name: str,
    age: int,
    height_cm: int,
    weight_kg: int,
    gender: Gender | str = Gender.MALE,
) -> tuple[str, int, int, int, Gender]:
    """Validate and normalize patient fields against clinical bounds."""
    if not isinstance(name, str) or not name.strip():
        raise ValueError("Patient name must be a non-empty string")
    cleaned_name = name.strip()

    validated_ints: dict[str, int] = {}
    for field_name, raw_value in (
        ("age", age),
        ("height_cm", height_cm),
        ("weight_kg", weight_kg),
    ):
        if isinstance(raw_value, bool) or not isinstance(raw_value, int):
            raise ValueError(f"{field_name} must be an integer, got {raw_value!r}")
        low, high = PATIENT_BOUNDS[field_name]
        if raw_value < low or raw_value > high:
            raise ValueError(f"{field_name} must be between {low} and {high}, got {raw_value}")
        validated_ints[field_name] = raw_value

    if isinstance(gender, Gender):
        valid_gender = gender
    elif isinstance(gender, str):
        norm = gender.strip().lower()
        if norm == "male":
            valid_gender = Gender.MALE
        elif norm == "female":
            valid_gender = Gender.FEMALE
        else:
            raise ValueError(f"gender must be 'Male' or 'Female', got {gender!r}")
    else:
        raise ValueError(f"gender must be Gender or str, got {gender!r}")

    return (
        cleaned_name,
        validated_ints["age"],
        validated_ints["height_cm"],
        validated_ints["weight_kg"],
        valid_gender,
    )


def _default_patients() -> list[PatientRecord]:
    return [
        PatientRecord("p-1", "Patient Number 1", 34, 170, 68, Gender.MALE),
        PatientRecord("p-2", "Patient Number 2", 42, 165, 60, Gender.FEMALE),
        PatientRecord("p-3", "Patient Number 3", 28, 175, 72, Gender.MALE),
        PatientRecord("p-4", "Patient Number 4", 51, 168, 74, Gender.FEMALE),
        PatientRecord("p-5", "Patient Number 5", 39, 172, 66, Gender.MALE),
        PatientRecord("p-6", "Patient Number 6", 46, 160, 58, Gender.FEMALE),
        PatientRecord("p-7", "Patient Number 7", 63, 174, 79, Gender.MALE),
        PatientRecord("p-8", "Patient Number 8", 24, 178, 70, Gender.FEMALE),
    ]


class InMemoryPatientStore:
    """Thread-safe in-memory PatientStorePort implementation for standalone testing."""

    def __init__(
        self,
        patients: list[PatientRecord] | None = None,
        active_patient_id: str | None = None,
    ) -> None:
        self._lock = threading.Lock()
        self._patients: list[PatientRecord] = (
            _default_patients() if patients is None else list(patients)
        )
        known_ids = {p.patient_id for p in self._patients}
        if active_patient_id is not None:
            if active_patient_id not in known_ids:
                raise KeyError(f"Unknown active_patient_id: {active_patient_id!r}")
            self._active_id: str | None = active_patient_id
        elif self._patients:
            self._active_id = self._patients[0].patient_id
        else:
            self._active_id = None
        self._next_seq = len(self._patients) + 1

    def list_patients(self) -> list[PatientRecord]:
        """Return a snapshot list of all stored patients."""
        with self._lock:
            return list(self._patients)

    def get_active_patient(self) -> PatientRecord | None:
        """Return the currently active patient, or None when empty."""
        with self._lock:
            for patient in self._patients:
                if patient.patient_id == self._active_id:
                    return patient
            return None

    def set_active_patient(self, patient_id: str) -> PatientRecord:
        """Select the active patient by ID, raising KeyError if unknown."""
        with self._lock:
            for patient in self._patients:
                if patient.patient_id == patient_id:
                    self._active_id = patient_id
                    return patient
            raise KeyError(f"Unknown patient_id: {patient_id!r}")

    def create_patient(
        self,
        name: str,
        age: int,
        height_cm: int,
        weight_kg: int,
        gender: Gender | str = Gender.MALE,
    ) -> PatientRecord:
        """Validate, store, and auto-activate a new patient record."""
        cleaned_name, valid_age, valid_height, valid_weight, valid_gender = (
            validate_patient_fields(name, age, height_cm, weight_kg, gender)
        )
        with self._lock:
            existing_ids = {p.patient_id for p in self._patients}
            while f"p-{self._next_seq}" in existing_ids:
                self._next_seq += 1
            patient_id = f"p-{self._next_seq}"
            self._next_seq += 1

            record = PatientRecord(
                patient_id,
                cleaned_name,
                valid_age,
                valid_height,
                valid_weight,
                valid_gender,
            )
            self._patients.append(record)
            self._active_id = patient_id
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
        with self._lock:
            target_idx: int | None = None
            for idx, patient in enumerate(self._patients):
                if patient.patient_id == patient_id:
                    target_idx = idx
                    break
            if target_idx is None:
                raise KeyError(f"Unknown patient_id: {patient_id!r}")

            cleaned_name, valid_age, valid_height, valid_weight, valid_gender = (
                validate_patient_fields(name, age, height_cm, weight_kg, gender)
            )
            updated = PatientRecord(
                patient_id,
                cleaned_name,
                valid_age,
                valid_height,
                valid_weight,
                valid_gender,
            )
            self._patients[target_idx] = updated
            return updated

    def delete_patient(self, patient_id: str) -> None:
        """Delete a patient record by ID, falling back active patient if needed."""
        with self._lock:
            target_idx: int | None = None
            for idx, patient in enumerate(self._patients):
                if patient.patient_id == patient_id:
                    target_idx = idx
                    break
            if target_idx is None:
                raise KeyError(f"Unknown patient_id: {patient_id!r}")

            self._patients.pop(target_idx)
            if self._active_id == patient_id:
                self._active_id = self._patients[0].patient_id if self._patients else None


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _hash_password_mem(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), 120_000).hex()
    return f"pbkdf2_sha256${salt}${dk}"


def _verify_password_mem(password: str, stored_hash: str) -> bool:
    parts = stored_hash.split("$")
    if len(parts) != 3 or parts[0] != "pbkdf2_sha256":
        return False
    _, salt, expected_hex = parts
    try:
        salt_bytes = bytes.fromhex(salt)
    except ValueError:
        return False
    actual_hex = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt_bytes, 120_000).hex()
    return hmac.compare_digest(actual_hex, expected_hex)


class InMemoryAuthStore:
    """Thread-safe in-memory AuthPort implementation for standalone testing."""

    def __init__(self, *, seed_admin: bool = True) -> None:
        self._lock = threading.Lock()
        self._users: dict[str, tuple[UserRecord, str]] = {}
        self._current_session: AuthSession | None = None
        self._persisted_session: AuthSession | None = None
        if seed_admin:
            now = _utc_now_iso()
            admin_id = str(uuid.uuid4())
            admin_rec = UserRecord(
                id=admin_id,
                username="admin",
                full_name="Administrator",
                role="admin",
                is_active=True,
                created_at=now,
                updated_at=now,
            )
            self._users[admin_id] = (admin_rec, _hash_password_mem("admin1234"))

    def login(
        self,
        username: str,
        password: str,
        remember: bool = True,
    ) -> AuthSession | None:
        clean_user = str(username).strip()
        if not clean_user or not password:
            return None
        with self._lock:
            for user_rec, pw_hash in self._users.values():
                if user_rec.username == clean_user:
                    if not user_rec.is_active or not _verify_password_mem(password, pw_hash):
                        return None
                    session = AuthSession(
                        session_id=str(uuid.uuid4()),
                        user_id=user_rec.id,
                        username=user_rec.username,
                        full_name=user_rec.full_name,
                        role=user_rec.role,
                        created_at=_utc_now_iso(),
                        is_persistent=bool(remember),
                    )
                    self._current_session = session
                    self._persisted_session = session if remember else None
                    return session
            return None

    def logout(self) -> None:
        with self._lock:
            self._current_session = None
            self._persisted_session = None

    def current_session(self) -> AuthSession | None:
        with self._lock:
            return self._current_session

    def restore_session(self) -> AuthSession | None:
        with self._lock:
            if self._persisted_session is None:
                return None
            entry = self._users.get(self._persisted_session.user_id)
            if entry is None or not entry[0].is_active:
                self._persisted_session = None
                return None
            self._current_session = self._persisted_session
            return self._current_session

    def _require_admin(self, admin_user_id: str) -> UserRecord:
        entry = self._users.get(admin_user_id)
        if entry is None or not entry[0].is_active or entry[0].role != "admin":
            raise PermissionError("Administrator privileges required")
        return entry[0]

    def create_user(
        self,
        admin_user_id: str,
        username: str,
        password: str,
        full_name: str,
        role: str = "operator",
    ) -> UserRecord:
        clean_user = str(username).strip()
        clean_name = str(full_name).strip()
        clean_role = str(role).strip().lower()
        if not clean_user or not clean_name or not password:
            raise ValueError("username, full_name, and password must be non-empty")
        if clean_role not in ("admin", "operator"):
            raise ValueError(f"role must be 'admin' or 'operator', got {role!r}")
        with self._lock:
            self._require_admin(admin_user_id)
            if any(u.username == clean_user for u, _ in self._users.values()):
                raise ValueError(f"Username already exists: {clean_user!r}")
            now = _utc_now_iso()
            rec = UserRecord(
                id=str(uuid.uuid4()),
                username=clean_user,
                full_name=clean_name,
                role=clean_role,
                is_active=True,
                created_at=now,
                updated_at=now,
            )
            self._users[rec.id] = (rec, _hash_password_mem(password))
            return rec

    def list_users(self) -> list[UserRecord]:
        with self._lock:
            return [u for u, _ in self._users.values()]

    def set_user_active(
        self,
        admin_user_id: str,
        target_user_id: str,
        is_active: bool,
    ) -> UserRecord:
        with self._lock:
            self._require_admin(admin_user_id)
            entry = self._users.get(target_user_id)
            if entry is None:
                raise KeyError(f"Unknown user_id: {target_user_id!r}")
            old_rec, pw_hash = entry
            updated = replace(old_rec, is_active=bool(is_active), updated_at=_utc_now_iso())
            self._users[target_user_id] = (updated, pw_hash)
            if not is_active:
                if self._current_session and self._current_session.user_id == target_user_id:
                    self._current_session = None
                if self._persisted_session and self._persisted_session.user_id == target_user_id:
                    self._persisted_session = None
            return updated


@dataclass(frozen=True)
class SavedSnapshotRecord:
    """Recorded snapshot entry stored by MockSessionCommandHandler."""

    patient: PatientRecord | None
    vitals: VitalSnapshot
    saved_at: datetime
    session_id: str | None = None
    waveform_samples: list[float] | None = None
    sqi: float | None = None
    notes: str = ""


class MockSessionCommandHandler:
    """Thread-safe SessionCommandPort capturing SAVE, session lifecycle, and RECORD actions in memory."""

    def __init__(self, *, device_id: str = "mock-device") -> None:
        self._lock = threading.Lock()
        self._device_id = device_id
        self._snapshots: list[SavedSnapshotRecord] = []
        self._sessions: list[MeasurementSessionRecord] = []
        self._active_session: MeasurementSessionRecord | None = None
        self._recording_active: bool = False
        self._recording_patient: PatientRecord | None = None
        self._recording_events: list[tuple[bool, PatientRecord | None, datetime]] = []

    @property
    def is_recording(self) -> bool:
        """Return whether recording is currently active."""
        with self._lock:
            return self._recording_active

    @property
    def recording_patient(self) -> PatientRecord | None:
        """Return the patient associated with the active recording session, if any."""
        with self._lock:
            return self._recording_patient

    def list_saved_snapshots(self) -> list[SavedSnapshotRecord]:
        """Return a copy of all saved snapshot records."""
        with self._lock:
            return list(self._snapshots)

    def list_recording_events(self) -> list[tuple[bool, PatientRecord | None, datetime]]:
        """Return a copy of all recording toggle events."""
        with self._lock:
            return list(self._recording_events)

    def get_active_session(self) -> MeasurementSessionRecord | None:
        with self._lock:
            return self._active_session

    def start_session(
        self,
        patient_id: str,
        operator_user_id: str | None = None,
    ) -> MeasurementSessionRecord:
        now = _utc_now_iso()
        with self._lock:
            if self._active_session is not None and self._active_session.status == "active":
                closed = replace(
                    self._active_session,
                    status="finished",
                    finished_at=now,
                    updated_at=now,
                )
                self._replace_session_locked(closed)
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
            self._sessions.append(session)
            self._active_session = session
            return session

    def _replace_session_locked(self, updated: MeasurementSessionRecord) -> None:
        for idx, item in enumerate(self._sessions):
            if item.id == updated.id:
                self._sessions[idx] = updated
                return
        self._sessions.append(updated)

    def restart_session(self) -> MeasurementSessionRecord:
        now = _utc_now_iso()
        with self._lock:
            prev = self._active_session
            patient_id = prev.patient_id if prev is not None else "unknown"
            operator_id = prev.operator_user_id if prev is not None else None
            if prev is not None and prev.status == "active":
                closed = replace(prev, status="finished", finished_at=now, updated_at=now)
                self._replace_session_locked(closed)
            session = MeasurementSessionRecord(
                id=str(uuid.uuid4()),
                device_id=self._device_id,
                patient_id=patient_id,
                operator_user_id=operator_id,
                status="active",
                started_at=now,
                finished_at=None,
                sync_status="pending",
                updated_at=now,
            )
            self._sessions.append(session)
            self._active_session = session
            return session

    def cancel_session(self) -> tuple[bool, str]:
        now = _utc_now_iso()
        with self._lock:
            if self._active_session is None:
                return False, "No active measurement session"
            cancelled = replace(
                self._active_session,
                status="cancelled",
                finished_at=now,
                updated_at=now,
            )
            self._replace_session_locked(cancelled)
            self._active_session = None
            return True, f"Session {cancelled.id} cancelled"

    def finish_session(self, *, notes: str = "") -> tuple[bool, str]:
        now = _utc_now_iso()
        clean_notes = str(notes or "").strip()
        with self._lock:
            if self._active_session is None:
                return False, "No active measurement session"
            finished = replace(
                self._active_session,
                status="finished",
                finished_at=now,
                notes=clean_notes,
                updated_at=now,
            )
            self._replace_session_locked(finished)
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
        """Store a snapshot in memory; accepts (patient, vitals) or (snapshot, waveform)."""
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

        with self._lock:
            session_id = self._active_session.id if self._active_session is not None else None
            self._snapshots.append(
                SavedSnapshotRecord(
                    patient=patient,
                    vitals=vitals,
                    saved_at=datetime.now(),
                    session_id=session_id,
                    waveform_samples=list(resolved_waveform) if resolved_waveform is not None else None,
                    sqi=sqi,
                    notes=clean_notes,
                )
            )
        if patient is not None:
            return True, f"Snapshot saved for {patient.name}"
        return True, "Snapshot saved (no active patient)"

    def toggle_recording(
        self,
        active: bool,
        patient: PatientRecord | None,
    ) -> tuple[bool, str]:
        """Update recording state and return a user-facing status tuple."""
        target_active = bool(active)
        if target_active and patient is not None and self.get_active_session() is None:
            self.start_session(patient.patient_id)
        with self._lock:
            self._recording_active = target_active
            self._recording_patient = patient if target_active else None
            self._recording_events.append((target_active, patient, datetime.now()))
            if not target_active and self._active_session is not None:
                now = _utc_now_iso()
                closed = replace(
                    self._active_session,
                    status="finished",
                    finished_at=now,
                    updated_at=now,
                )
                self._replace_session_locked(closed)
                self._active_session = None

        if target_active:
            if patient is not None:
                return True, f"Recording started for {patient.name}"
            return True, "Recording started"
        return True, "Recording stopped"


__all__ = [
    "InMemoryAuthStore",
    "InMemoryPatientStore",
    "InMemorySettingsStore",
    "MockSessionCommandHandler",
    "PATIENT_BOUNDS",
    "SavedSnapshotRecord",
    "validate_patient_fields",
]
