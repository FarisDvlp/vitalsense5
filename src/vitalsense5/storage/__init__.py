"""SQLite local-first persistence package for VitalSense5."""

from __future__ import annotations

from .sqlite_auth_store import SQLiteAuthStore, hash_password, verify_password
from .sqlite_db import DEFAULT_DB_PATH, SQLiteDatabase, resolve_default_db_path, utc_now_iso
from .sqlite_patient_store import SQLitePatientStore
from .sqlite_session_handler import SQLiteSessionCommandHandler

__all__ = [
    "DEFAULT_DB_PATH",
    "SQLiteAuthStore",
    "SQLiteDatabase",
    "SQLitePatientStore",
    "SQLiteSessionCommandHandler",
    "hash_password",
    "resolve_default_db_path",
    "utc_now_iso",
    "verify_password",
]
