"""Immutable domain models and enums for VitalSense5 frontend-backend contracts."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import datetime
from enum import Enum
import hashlib
import hmac
import secrets
from typing import Any


class ConnectionState(Enum):
    """UART / ESP32-S3 transport connection state."""

    CONNECTED = "connected"
    DISCONNECTED = "disconnected"
    RECONNECTING = "reconnecting"


class CloudState(Enum):
    """Cloud database synchronization state."""

    ONLINE = "online"
    OFFLINE = "offline"
    SYNCING = "syncing"
    ERROR = "error"


class SensorState(Enum):
    """MAX30102 optical PPG sensor signal state."""

    OK = "ok"
    FINGER_OFF = "finger_off"
    POOR_SIGNAL = "poor_signal"
    CALIBRATING = "calibrating"


class AlarmLevel(Enum):
    """Clinical alarm severity level for vital sign columns."""

    NORMAL = "normal"
    WARNING = "warning"
    CRITICAL = "critical"


class SettingScope(Enum):
    """Visibility scope for settings categories and entries."""

    USER = "user"
    DEVELOPER = "developer"


class SettingControlType(Enum):
    """Supported control primitives for SettingsScreen."""

    TOGGLE = "toggle"
    VALUE = "value"
    DROPDOWN = "dropdown"
    STEPPER = "stepper"
    ACTION = "action"
    READONLY = "readonly"


class Gender(Enum):
    """Patient biological sex / gender selection."""

    MALE = "Male"
    FEMALE = "Female"


PRV_OUTPUT_OPTIONS: tuple[str, ...] = (
    "Mean (ms)",
    "SDNN (ms)",
    "RMSSD (ms)",
    "pNN50 (%)",
    "LF Power (ms^2)",
    "HF Power (ms^2)",
    "LF/HF Ratio",
)


@dataclass(frozen=True)
class VitalSnapshot:
    """Latest vital sign measurements and per-parameter alarm states."""

    prv_rmssd_ms: float | None = None
    prv_mean_ms: float | None = None
    prv_sdnn_ms: float | None = None
    prv_pnn50_pct: float | None = None
    prv_lf_ms2: float | None = None
    prv_hf_ms2: float | None = None
    prv_lf_hf_ratio: float | None = None
    rr_brpm: float | None = None
    pi_percent: float | None = None
    spo2_percent: float | None = None
    bp_sys_mmhg: int | None = None
    bp_dia_mmhg: int | None = None
    bpm: int | None = None
    alarms: dict[str, AlarmLevel] = field(default_factory=dict)
    timestamp: datetime = field(default_factory=datetime.now)


@dataclass(frozen=True)
class WaveformBatch:
    """Batch of normalized PPG waveform samples from the signal pipeline."""

    samples: list[float] = field(default_factory=list)
    sample_rate_hz: float = 200.0
    timestamp: datetime = field(default_factory=datetime.now)


@dataclass(frozen=True)
class DeviceStatus:
    """Hardware, connectivity, power, and recording telemetry."""

    uart_state: ConnectionState = ConnectionState.CONNECTED
    esp32_state: ConnectionState = ConnectionState.CONNECTED
    sensor_state: SensorState = SensorState.OK
    cloud_state: CloudState = CloudState.ONLINE
    battery_percent: int = 95
    battery_voltage: float = 8.2
    is_charging: bool = False
    recording_active: bool = False
    recording_elapsed_s: int = 0
    sensor_source: str = "onboard"
    status_message: str = ""


@dataclass(frozen=True)
class PatientRecord:
    """Patient demographic record displayed and edited in the frontend."""

    patient_id: str
    name: str
    age: int
    height_cm: int
    weight_kg: int
    gender: Gender = Gender.MALE


@dataclass(frozen=True)
class SettingDefinition:
    """Declarative metadata and current value for a single setting entry."""

    key: str
    category: str
    label: str
    scope: SettingScope
    control_type: SettingControlType
    value: bool | str | int | float | None
    default: bool | str | int | float | None = None
    options: tuple[str, ...] = ()
    min_value: int | float | None = None
    max_value: int | float | None = None
    step: int | float | None = None
    unit: str = ""
    description: str = ""
    lock_while_recording: bool = False
    requires_confirmation: bool = False
    confirm_message: str = ""
    danger: bool = False


@dataclass(frozen=True)
class AlarmThresholds:
    """Clinical alarm thresholds for all 5 vital sign columns."""

    spo2_crit_low: float = 90.0
    spo2_warn_low: float = 95.0
    bp_sys_crit_high: int = 160
    bp_sys_crit_low: int = 80
    bp_sys_warn_high: int = 130
    bp_sys_warn_low: int = 90
    bp_dia_crit_high: int = 100
    bp_dia_crit_low: int = 50
    bp_dia_warn_high: int = 85
    bp_dia_warn_low: int = 60
    rr_crit_low: float = 9.0
    rr_crit_high: float = 28.0
    rr_warn_low: float = 12.0
    rr_warn_high: float = 20.0
    prv_crit_low: float = 25.0
    prv_crit_high: float = 160.0
    prv_warn_low: float = 45.0
    prv_warn_high: float = 120.0
    pi_crit_low: float = 0.5
    pi_warn_low: float = 1.5
    pi_warn_high: float = 12.0


@dataclass(frozen=True)
class DiagnosticsSnapshot:
    """Live 1 Hz hardware, power, and PPGEdgePipeline diagnostics telemetry."""

    uart_port: str = ""
    baudrate: int = 460800
    esp32_uptime_s: int = 0
    queue_drops: int = 0
    uart_packet_drops: int = 0
    last_ack_summary: str = "None"
    active_source: str = "none"
    clip_present: bool = False
    onboard_present: bool = False
    finger_detected: bool = False
    raw_red: int = 0
    raw_ir: int = 0
    battery_voltage_v: float = 0.0
    battery_current_ma: float = 0.0
    battery_percent: int = 0
    is_charging: bool = False
    ir_buffer_len: int = 0
    ir_buffer_capacity: int = 12000
    sqi_status: str = "--"
    sqi_score: float = 0.0
    last_inference_ms: float = 0.0
    ui_fps: float = 0.0
    sample_rx_count: int = 0
    telemetry_rx_count: int = 0
    malformed_json_count: int = 0
    uart_reconnect_count: int = 0
    esp32_reboot_count: int = 0
    effective_sample_rate_hz: float = 0.0
    max_packet_gap_ms: float = 0.0
    ina219_ok: bool | None = None
    i2c0_errors: int = 0
    i2c1_errors: int = 0
    i2c0_recoveries: int = 0
    i2c1_recoveries: int = 0
    fifo_overflows: int = 0
    brownout_resets: int = 0
    esp32_free_heap_bytes: int = 0
    sensor_switch_count: int = 0


# Ordered (category_id, display_label, scope)
SETTINGS_CATEGORIES: tuple[tuple[str, str, SettingScope], ...] = (
    ("user.sensor", "Sensor", SettingScope.USER),
    ("user.alarms", "Clinical Alarms", SettingScope.USER),
    ("user.waveform", "Waveform", SettingScope.USER),
    ("user.display_power", "Display & Power", SettingScope.USER),
    ("user.account", "Account", SettingScope.USER),
    ("user.cloud", "Network / Cloud", SettingScope.USER),
    ("dev.esp32", "ESP32 Hardware", SettingScope.DEVELOPER),
    ("dev.source", "Data Source", SettingScope.DEVELOPER),
    ("dev.pipeline", "Pipeline", SettingScope.DEVELOPER),
    ("dev.diagnostics", "Diagnostics", SettingScope.DEVELOPER),
    ("dev.commissioning", "Commissioning", SettingScope.DEVELOPER),
)

CLINICAL_ALARM_PRESETS: dict[str, AlarmThresholds] = {
    "Adult": AlarmThresholds(
        spo2_crit_low=90.0,
        spo2_warn_low=95.0,
        bp_sys_crit_high=160,
        bp_sys_crit_low=80,
        bp_sys_warn_high=130,
        bp_sys_warn_low=90,
        bp_dia_crit_high=100,
        bp_dia_crit_low=50,
        bp_dia_warn_high=85,
        bp_dia_warn_low=60,
        rr_crit_low=9.0,
        rr_crit_high=28.0,
        rr_warn_low=12.0,
        rr_warn_high=20.0,
        prv_crit_low=25.0,
        prv_crit_high=160.0,
        prv_warn_low=45.0,
        prv_warn_high=120.0,
        pi_crit_low=0.5,
        pi_warn_low=1.5,
        pi_warn_high=12.0,
    ),
    "Pediatric": AlarmThresholds(
        spo2_crit_low=92.0,
        spo2_warn_low=95.0,
        bp_sys_crit_high=130,
        bp_sys_crit_low=70,
        bp_sys_warn_high=115,
        bp_sys_warn_low=80,
        bp_dia_crit_high=85,
        bp_dia_crit_low=45,
        bp_dia_warn_high=75,
        bp_dia_warn_low=55,
        rr_crit_low=15.0,
        rr_crit_high=40.0,
        rr_warn_low=18.0,
        rr_warn_high=32.0,
        prv_crit_low=20.0,
        prv_crit_high=180.0,
        prv_warn_low=35.0,
        prv_warn_high=140.0,
        pi_crit_low=0.5,
        pi_warn_low=1.2,
        pi_warn_high=12.0,
    ),
    "Strict": AlarmThresholds(
        spo2_crit_low=94.0,
        spo2_warn_low=96.0,
        bp_sys_crit_high=140,
        bp_sys_crit_low=90,
        bp_sys_warn_high=125,
        bp_sys_warn_low=95,
        bp_dia_crit_high=90,
        bp_dia_crit_low=55,
        bp_dia_warn_high=80,
        bp_dia_warn_low=65,
        rr_crit_low=10.0,
        rr_crit_high=24.0,
        rr_warn_low=12.0,
        rr_warn_high=18.0,
        prv_crit_low=30.0,
        prv_crit_high=150.0,
        prv_warn_low=50.0,
        prv_warn_high=115.0,
        pi_crit_low=0.8,
        pi_warn_low=2.0,
        pi_warn_high=12.0,
    ),
}


def thresholds_from_settings(store: Any) -> AlarmThresholds:
    """Compute effective AlarmThresholds from any SettingsPort-compatible store."""
    profile = str(store.get_value("alarms.profile"))
    if profile in CLINICAL_ALARM_PRESETS:
        return CLINICAL_ALARM_PRESETS[profile]

    base = CLINICAL_ALARM_PRESETS["Adult"]
    spo2_crit = float(store.get_value("alarms.spo2_critical_low"))
    spo2_warn = min(96.0, spo2_crit + 5.0)
    bp_sys_crit = int(round(float(store.get_value("alarms.bp_sys_high"))))
    bp_sys_warn = max(base.bp_sys_warn_low + 10, bp_sys_crit - 20)
    rr_crit = float(store.get_value("alarms.rr_high"))
    rr_warn = max(base.rr_warn_low + 2.0, rr_crit - 6.0)

    return replace(
        base,
        spo2_crit_low=spo2_crit,
        spo2_warn_low=spo2_warn,
        bp_sys_crit_high=bp_sys_crit,
        bp_sys_warn_high=bp_sys_warn,
        rr_crit_high=rr_crit,
        rr_warn_high=rr_warn,
    )


@dataclass(frozen=True)
class UserRecord:
    """Operator or administrator user record for device and web authentication."""

    id: str
    username: str
    full_name: str
    role: str = "operator"
    is_active: bool = True
    created_at: str = ""
    updated_at: str = ""


@dataclass(frozen=True)
class AuthSession:
    """Authenticated user session token/state."""

    session_id: str
    user_id: str
    username: str
    full_name: str
    role: str
    created_at: str
    is_persistent: bool = True


@dataclass(frozen=True)
class MeasurementSessionRecord:
    """Lifecycle record for a patient PPG measurement session."""

    id: str
    device_id: str
    patient_id: str
    operator_user_id: str | None = None
    status: str = "active"
    started_at: str = ""
    finished_at: str | None = None
    notes: str = ""
    sync_status: str = "pending"
    updated_at: str = ""


@dataclass(frozen=True)
class SavedMeasurementRecord:
    """Persisted vital sign snapshot or session summary measurement."""

    id: str
    session_id: str
    device_id: str
    patient_id: str
    operator_user_id: str | None = None
    record_type: str = "manual_save"
    prv_ms: float | None = None
    prv_mean_ms: float | None = None
    prv_sdnn_ms: float | None = None
    prv_pnn50_pct: float | None = None
    prv_lf_ms2: float | None = None
    prv_hf_ms2: float | None = None
    prv_lf_hf_ratio: float | None = None
    rr_brpm: float | None = None
    pi_percent: float | None = None
    spo2_percent: float | None = None
    sbp_mmhg: int | None = None
    dbp_mmhg: int | None = None
    bpm: int | None = None
    sqi: float | None = None
    waveform_json: str | None = None
    notes: str = ""
    recorded_at: str = ""
    sync_status: str = "pending"
    updated_at: str = ""


def hash_pin(pin: str, *, salt_hex: str | None = None) -> str:
    """Return a salted SHA-256 hash string for a 4-digit developer PIN."""
    salt = salt_hex if salt_hex is not None else secrets.token_hex(16)
    digest = hashlib.sha256(f"{salt}:{pin}".encode("utf-8")).hexdigest()
    return f"sha256${salt}${digest}"


def verify_pin(entered_pin: str, stored_secret: str) -> bool:
    """Verify an entered PIN against either a salted sha256$ hash or legacy plaintext."""
    entered = str(entered_pin).strip()
    stored = str(stored_secret).strip()
    if stored.startswith("sha256$"):
        parts = stored.split("$")
        if len(parts) != 3:
            return False
        _, salt, expected_digest = parts
        actual_digest = hashlib.sha256(f"{salt}:{entered}".encode("utf-8")).hexdigest()
        return hmac.compare_digest(actual_digest, expected_digest)
    return hmac.compare_digest(entered, stored)


@dataclass(frozen=True)
class WifiNetworkInfo:
    """Nearby Wi-Fi network discovered via NetworkManager (`nmcli`)."""

    ssid: str
    signal: int
    security: str
    in_use: bool = False
    saved: bool = False


@dataclass(frozen=True)
class WifiStatus:
    """Current Wi-Fi radio and connection status."""

    enabled: bool
    connected: bool
    ssid: str | None = None
    ip_address: str | None = None
    signal: int | None = None
    message: str = ""


__all__ = [
    "AlarmLevel",
    "AlarmThresholds",
    "AuthSession",
    "CLINICAL_ALARM_PRESETS",
    "CloudState",
    "ConnectionState",
    "DeviceStatus",
    "DiagnosticsSnapshot",
    "Gender",
    "MeasurementSessionRecord",
    "PRV_OUTPUT_OPTIONS",
    "PatientRecord",
    "SETTINGS_CATEGORIES",
    "SavedMeasurementRecord",
    "SensorState",
    "SettingControlType",
    "SettingDefinition",
    "SettingScope",
    "UserRecord",
    "VitalSnapshot",
    "WaveformBatch",
    "WifiNetworkInfo",
    "WifiStatus",
    "hash_pin",
    "thresholds_from_settings",
    "verify_pin",
]
