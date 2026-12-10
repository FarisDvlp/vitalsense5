"""Hardware and ML backend adapters for VitalSense5."""

from __future__ import annotations

from .cloud_sync import CloudSyncWorker, apply_cloud_state
from .serial_vital_adapter import (
    SerialVitalAdapter,
    patient_record_to_demographics,
)

__all__ = [
    "CloudSyncWorker",
    "SerialVitalAdapter",
    "apply_cloud_state",
    "patient_record_to_demographics",
]
