"""Standalone PC mock adapters implementing VitalSense5 contracts."""

from __future__ import annotations

from .memory_stores import (
    PATIENT_BOUNDS,
    InMemoryAuthStore,
    InMemoryPatientStore,
    InMemorySettingsStore,
    MockSessionCommandHandler,
    SavedSnapshotRecord,
    validate_patient_fields,
)
from .mock_vital_adapter import (
    SIMULATION_PROFILES,
    VITAL_ALARM_KEYS,
    MockVitalDataAdapter,
    compute_vital_alarms,
    synthesize_ppg_sample,
)
from .settings_store import (
    CLINICAL_ALARM_PRESETS,
    SCHEMA_VERSION,
    SETTINGS_CATEGORIES,
    JsonSettingsStore,
    build_default_setting_definitions,
    resolve_default_settings_path,
    thresholds_from_settings,
)
from .system_control import (
    DesktopMockSystemControl,
    LinuxRPiSystemControl,
    NoOpAlarmAudio,
    create_default_system_control,
)

__all__ = [
    "CLINICAL_ALARM_PRESETS",
    "DesktopMockSystemControl",
    "InMemoryAuthStore",
    "InMemoryPatientStore",
    "InMemorySettingsStore",
    "JsonSettingsStore",
    "LinuxRPiSystemControl",
    "MockSessionCommandHandler",
    "MockVitalDataAdapter",
    "NoOpAlarmAudio",
    "PATIENT_BOUNDS",
    "SCHEMA_VERSION",
    "SETTINGS_CATEGORIES",
    "SIMULATION_PROFILES",
    "SavedSnapshotRecord",
    "VITAL_ALARM_KEYS",
    "build_default_setting_definitions",
    "compute_vital_alarms",
    "create_default_system_control",
    "resolve_default_settings_path",
    "synthesize_ppg_sample",
    "thresholds_from_settings",
    "validate_patient_fields",
]
