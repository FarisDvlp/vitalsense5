"""Hardware and ML backend adapters for VitalSense5."""

from __future__ import annotations

from .cloud_stream import CloudStreamWorker
from .cloud_sync import CloudSyncWorker, apply_cloud_state
from .endurance_logger import (
    EnduranceSessionLogger,
    collect_host_metrics,
    decode_rpi_throttled_mask,
    evaluate_endurance_verdict,
    format_summary_brief,
    load_latest_endurance_summary,
    resolve_default_endurance_dir,
)
from .serial_vital_adapter import (
    SerialVitalAdapter,
    patient_record_to_demographics,
)

__all__ = [
    "CloudStreamWorker",
    "CloudSyncWorker",
    "EnduranceSessionLogger",
    "SerialVitalAdapter",
    "apply_cloud_state",
    "collect_host_metrics",
    "decode_rpi_throttled_mask",
    "evaluate_endurance_verdict",
    "format_summary_brief",
    "load_latest_endurance_summary",
    "patient_record_to_demographics",
    "resolve_default_endurance_dir",
]
