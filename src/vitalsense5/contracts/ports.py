"""Runtime-checkable Protocol ports separating VitalSense5 UI from backend/DB."""

from __future__ import annotations

from typing import Protocol, runtime_checkable

from .models import (
    AlarmLevel,
    AlarmThresholds,
    AuthSession,
    DeviceStatus,
    DiagnosticsSnapshot,
    Gender,
    MeasurementSessionRecord,
    PatientRecord,
    SettingDefinition,
    SettingScope,
    UserRecord,
    VitalSnapshot,
    WaveformBatch,
    WifiNetworkInfo,
    WifiStatus,
)


@runtime_checkable
class VitalDataPort(Protocol):
    """Stream and telemetry port implemented by mock or UART/ML backend adapters."""

    def start(self) -> None: ...

    def stop(self) -> None: ...

    def latest_vitals(self) -> VitalSnapshot: ...

    def pop_waveform_samples(self) -> WaveformBatch: ...

    def device_status(self) -> DeviceStatus: ...


@runtime_checkable
class SimulationControlPort(Protocol):
    """Optional test/demo profile switcher kept separate from production VitalDataPort."""

    def set_simulation_profile(self, profile: str) -> None: ...


@runtime_checkable
class PatientStorePort(Protocol):
    """Persistence port for listing, selecting, creating, and updating patients."""

    def list_patients(self) -> list[PatientRecord]: ...

    def get_active_patient(self) -> PatientRecord | None: ...

    def set_active_patient(self, patient_id: str) -> PatientRecord: ...

    def create_patient(
        self,
        name: str,
        age: int,
        height_cm: int,
        weight_kg: int,
        gender: Gender = Gender.MALE,
    ) -> PatientRecord: ...

    def update_patient(
        self,
        patient_id: str,
        name: str,
        age: int,
        height_cm: int,
        weight_kg: int,
        gender: Gender = Gender.MALE,
    ) -> PatientRecord: ...

    def delete_patient(self, patient_id: str) -> None: ...


@runtime_checkable
class SettingsPort(Protocol):
    """Key-based configuration port backing User and Developer settings."""

    def list_settings(
        self, scope: SettingScope | None = None
    ) -> list[SettingDefinition]: ...

    def get_value(self, key: str) -> bool | str | int | float: ...

    def update_setting(
        self, key: str, value: bool | str | int | float
    ) -> SettingDefinition: ...

    def reset_defaults(self) -> list[SettingDefinition]: ...


@runtime_checkable
class HardwareCommandPort(Protocol):
    """Optional command & runtime tuning port implemented by hardware adapters."""

    def send_sensor_mode(self, mode: str) -> tuple[bool, str]: ...

    def send_led_current(self, red_pa: int, ir_pa: int) -> tuple[bool, str]: ...

    def send_ir_threshold(self, threshold: int) -> tuple[bool, str]: ...

    def send_reset_sensor(self) -> tuple[bool, str]: ...

    def request_status(self) -> tuple[bool, str]: ...

    def reconfigure_pipeline(
        self,
        *,
        inference_interval_s: float | None = None,
        ppg_channel: str | None = None,
        sqi_gate_enabled: bool | None = None,
        heartbeat_timeout_s: float | None = None,
        bp_algorithm: str | None = None,
    ) -> None: ...

    def set_alarm_thresholds(self, thresholds: AlarmThresholds) -> None: ...


@runtime_checkable
class DiagnosticsPort(Protocol):
    """Optional live diagnostics port implemented by Serial and Mock adapters."""

    def diagnostics_snapshot(self) -> DiagnosticsSnapshot: ...


@runtime_checkable
class SystemControlPort(Protocol):
    """OS & hardware control port for display brightness, power, app lifecycle, and ports."""

    def set_brightness(self, percent: int) -> tuple[bool, str]: ...

    def reboot_device(self) -> tuple[bool, str]: ...

    def shutdown_device(self) -> tuple[bool, str]: ...

    def restart_application(self) -> tuple[bool, str]: ...

    def exit_application(self) -> tuple[bool, str]: ...

    def list_serial_ports(self) -> list[str]: ...

    def flash_esp32_firmware(self, *, port: str | None = None) -> tuple[bool, str]: ...

    def update_app_and_flash_esp32(self, *, port: str | None = None) -> tuple[bool, str]: ...

    def get_wifi_status(self) -> WifiStatus: ...

    def set_wifi_enabled(self, enabled: bool) -> tuple[bool, str]: ...

    def scan_wifi_networks(self) -> tuple[bool, list[WifiNetworkInfo], str]: ...

    def connect_wifi(
        self, ssid: str, password: str = "", *, hidden: bool = False
    ) -> tuple[bool, str]: ...

    def disconnect_wifi(self) -> tuple[bool, str]: ...

    def forget_wifi(self, ssid: str) -> tuple[bool, str]: ...


@runtime_checkable
class AlarmAudioPort(Protocol):
    """Optional audible alarm buzzer/speaker hook."""

    def set_enabled(self, enabled: bool) -> None: ...

    def notify_alarm_level(self, level: AlarmLevel) -> None: ...


@runtime_checkable
class AuthPort(Protocol):
    """Authentication, session persistence, and admin-only user management port."""

    def login(
        self,
        username: str,
        password: str,
        remember: bool = True,
    ) -> AuthSession | None: ...

    def logout(self) -> None: ...

    def current_session(self) -> AuthSession | None: ...

    def restore_session(self) -> AuthSession | None: ...

    def create_user(
        self,
        admin_user_id: str,
        username: str,
        password: str,
        full_name: str,
        role: str = "operator",
    ) -> UserRecord: ...

    def list_users(self) -> list[UserRecord]: ...

    def set_user_active(
        self,
        admin_user_id: str,
        target_user_id: str,
        is_active: bool,
    ) -> UserRecord: ...


@runtime_checkable
class SessionCommandPort(Protocol):
    """Command port for explicit SAVE snapshot, session lifecycle, and RECORD actions."""

    def start_session(
        self,
        patient_id: str,
        operator_user_id: str | None = None,
    ) -> MeasurementSessionRecord: ...

    def save_snapshot(
        self,
        patient_or_snapshot: PatientRecord | VitalSnapshot | None,
        vitals_or_waveform: VitalSnapshot | list[float] | None = None,
        *,
        waveform_samples: list[float] | None = None,
        sqi: float | None = None,
        notes: str = "",
    ) -> tuple[bool, str]: ...

    def restart_session(self) -> MeasurementSessionRecord: ...

    def cancel_session(self) -> tuple[bool, str]: ...

    def finish_session(self, *, notes: str = "") -> tuple[bool, str]: ...

    def get_active_session(self) -> MeasurementSessionRecord | None: ...

    def toggle_recording(
        self,
        active: bool,
        patient: PatientRecord | None,
    ) -> tuple[bool, str]: ...


__all__ = [
    "AlarmAudioPort",
    "AuthPort",
    "DiagnosticsPort",
    "HardwareCommandPort",
    "PatientStorePort",
    "SessionCommandPort",
    "SettingsPort",
    "SimulationControlPort",
    "SystemControlPort",
    "VitalDataPort",
]
