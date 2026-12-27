"""Canonical VitalSense5 settings schema registry, in-memory store, and atomic JSON store."""

from __future__ import annotations

from dataclasses import replace
import json
import logging
import math
import os
from pathlib import Path
import threading
from typing import Any

from vitalsense5.contracts import (
    CLINICAL_ALARM_PRESETS,
    PRV_OUTPUT_OPTIONS,
    SETTINGS_CATEGORIES,
    AlarmThresholds,
    SettingControlType,
    SettingDefinition,
    SettingScope,
    SettingsPort,
    thresholds_from_settings,
)
from vitalsense5.contracts.models import hash_pin, verify_pin

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1

_TRANSIENT_KEYS: frozenset[str] = frozenset({"dev.kiosk_mode"})
_CUSTOM_DROPDOWN_KEYS: frozenset[str] = frozenset({"source.serial_port"})
_THRESHOLD_KEYS: frozenset[str] = frozenset(
    {"alarms.spo2_critical_low", "alarms.bp_sys_high", "alarms.rr_high"}
)
_PIN_HASH_KEY = "dev.pin_hash"


def build_default_setting_definitions() -> list[SettingDefinition]:
    """Return the canonical ordered list of all User and Developer settings."""
    return [
        # --- USER: Sensor ---
        SettingDefinition(
            key="sensor.mode",
            category="user.sensor",
            label="Sensor Input Mode",
            scope=SettingScope.USER,
            control_type=SettingControlType.DROPDOWN,
            value="Auto",
            default="Auto",
            options=("Auto", "Finger Clip", "On-Board"),
            description="Prioritize Finger Clip (I2C1) with Auto fallback to On-Board (I2C0).",
            lock_while_recording=True,
        ),
        SettingDefinition(
            key="sensor.active_status",
            category="user.sensor",
            label="Active Hardware Source",
            scope=SettingScope.USER,
            control_type=SettingControlType.READONLY,
            value="On-Board (I2C0)",
            default="On-Board (I2C0)",
            description="Currently active optical PPG hardware source.",
        ),
        # --- USER: Clinical Alarms ---
        SettingDefinition(
            key="alarms.visual_enabled",
            category="user.alarms",
            label="Visual Vital Alarms",
            scope=SettingScope.USER,
            control_type=SettingControlType.TOGGLE,
            value=True,
            default=True,
            description="Highlight warning and critical vital columns on MainScreen.",
        ),
        SettingDefinition(
            key="alarms.audio_enabled",
            category="user.alarms",
            label="Audible Alarms (Visual-Only Mode)",
            scope=SettingScope.USER,
            control_type=SettingControlType.TOGGLE,
            value=True,
            default=True,
            description="No audio/buzzer hardware attached in pilot — alarms are visual-only.",
        ),
        SettingDefinition(
            key="alarms.profile",
            category="user.alarms",
            label="Clinical Profile Preset",
            scope=SettingScope.USER,
            control_type=SettingControlType.DROPDOWN,
            value="Adult",
            default="Adult",
            options=("Adult", "Pediatric", "Strict", "Custom"),
            description="Auto-populates clinical thresholds for Adult, Pediatric, or Strict monitoring.",
        ),
        SettingDefinition(
            key="alarms.spo2_critical_low",
            category="user.alarms",
            label="SpO2 Critical Low",
            scope=SettingScope.USER,
            control_type=SettingControlType.STEPPER,
            value=90,
            default=90,
            min_value=70,
            max_value=95,
            step=1,
            unit="%",
            description="Critical alarm when SpO2 drops below this threshold.",
        ),
        SettingDefinition(
            key="alarms.bp_sys_high",
            category="user.alarms",
            label="Systolic BP Critical High",
            scope=SettingScope.USER,
            control_type=SettingControlType.STEPPER,
            value=160,
            default=160,
            min_value=110,
            max_value=200,
            step=5,
            unit="mmHg",
            description="Critical alarm when Systolic BP meets or exceeds this threshold.",
        ),
        SettingDefinition(
            key="alarms.rr_high",
            category="user.alarms",
            label="Respiratory Rate High",
            scope=SettingScope.USER,
            control_type=SettingControlType.STEPPER,
            value=28,
            default=28,
            min_value=16,
            max_value=50,
            step=1,
            unit="brpm",
            description="Critical alarm when Respiratory Rate exceeds this threshold.",
        ),
        # --- USER: Waveform ---
        SettingDefinition(
            key="waveform.sweep_window_s",
            category="user.waveform",
            label="PPG Sweep Window",
            scope=SettingScope.USER,
            control_type=SettingControlType.DROPDOWN,
            value="10s",
            default="10s",
            options=("5s", "10s", "15s"),
            description="Horizontal time span displayed across the PPG waveform canvas.",
        ),
        SettingDefinition(
            key="waveform.show_grid",
            category="user.waveform",
            label="Show Waveform Grid",
            scope=SettingScope.USER,
            control_type=SettingControlType.TOGGLE,
            value=True,
            default=True,
            description="Show 0.5 s vertical and horizontal reference grid lines.",
        ),
        SettingDefinition(
            key="waveform.gain_mode",
            category="user.waveform",
            label="Waveform Amplitude Gain",
            scope=SettingScope.USER,
            control_type=SettingControlType.DROPDOWN,
            value="Auto",
            default="Auto",
            options=("Auto", "0.5x", "1.0x", "1.5x", "2.0x"),
            description="Adaptive peak normalization or fixed visual trace multiplier.",
        ),
        SettingDefinition(
            key="display.prv_output",
            category="user.waveform",
            label="PRV Output",
            scope=SettingScope.USER,
            control_type=SettingControlType.DROPDOWN,
            value="RMSSD (ms)",
            default="RMSSD (ms)",
            options=PRV_OUTPUT_OPTIONS,
            description="PRV metric displayed on the MainScreen; all 7 PRV metrics are always processed and saved in recordings.",
        ),
        # --- USER: Display & Power ---
        SettingDefinition(
            key="display.brightness_pct",
            category="user.display_power",
            label="Screen Brightness",
            scope=SettingScope.USER,
            control_type=SettingControlType.STEPPER,
            value=100,
            default=100,
            min_value=20,
            max_value=100,
            step=10,
            unit="%",
            description="Hardware backlight level or software screen dimmer.",
        ),
        SettingDefinition(
            key="power.low_battery_warn_pct",
            category="user.display_power",
            label="Low Battery Warning",
            scope=SettingScope.USER,
            control_type=SettingControlType.STEPPER,
            value=20,
            default=20,
            min_value=10,
            max_value=35,
            step=5,
            unit="%",
            description="Amber low-battery indicator threshold in the top status bar.",
        ),
        SettingDefinition(
            key="power.critical_shutdown_pct",
            category="user.display_power",
            label="Safety Shutdown Battery",
            scope=SettingScope.USER,
            control_type=SettingControlType.STEPPER,
            value=10,
            default=10,
            min_value=5,
            max_value=25,
            step=1,
            unit="%",
            description="Auto-shutdown SoC threshold (sustained 30s + 15s countdown; hard floor 6.2V).",
        ),
        SettingDefinition(
            key="power.reboot",
            category="user.display_power",
            label="Reboot Device",
            scope=SettingScope.USER,
            control_type=SettingControlType.ACTION,
            value=None,
            default=None,
            description="Restart the Raspberry Pi 5 host operating system.",
            lock_while_recording=True,
            requires_confirmation=True,
            confirm_message="Reboot VitalSense5?",
            danger=False,
        ),
        SettingDefinition(
            key="power.shutdown",
            category="user.display_power",
            label="Shutdown Device",
            scope=SettingScope.USER,
            control_type=SettingControlType.ACTION,
            value=None,
            default=None,
            description="Safely power off the Raspberry Pi 5 device.",
            lock_while_recording=True,
            requires_confirmation=True,
            confirm_message="Power off VitalSense5?",
            danger=True,
        ),
        # --- USER: Network / Cloud ---
        SettingDefinition(
            key="cloud_sync_enabled",
            category="user.cloud",
            label="Cloud Synchronization",
            scope=SettingScope.USER,
            control_type=SettingControlType.TOGGLE,
            value=False,
            default=False,
            description="Automatically sync local patients and measurements to the VitalSense5 Web Backend.",
        ),
        SettingDefinition(
            key="cloud_server_url",
            category="user.cloud",
            label="Cloud Server URL",
            scope=SettingScope.USER,
            control_type=SettingControlType.VALUE,
            value="http://127.0.0.1:8000",
            default="http://127.0.0.1:8000",
            description="Base HTTP URL of the VitalSense5 Web Backend server.",
        ),
        SettingDefinition(
            key="device_id",
            category="user.cloud",
            label="Device ID",
            scope=SettingScope.USER,
            control_type=SettingControlType.VALUE,
            value="rpi5-main",
            default="rpi5-main",
            description="Unique device identifier reported during cloud synchronization.",
        ),
        SettingDefinition(
            key="cloud_device_api_key",
            category="user.cloud",
            label="Device API Key",
            scope=SettingScope.USER,
            control_type=SettingControlType.VALUE,
            value="",
            default="",
            description="Per-device API key generated in the VitalSense5 Web Devices tab.",
        ),
        SettingDefinition(
            key="cloud_live_stream_enabled",
            category="user.cloud",
            label="Live WebSocket Streaming",
            scope=SettingScope.USER,
            control_type=SettingControlType.TOGGLE,
            value=False,
            default=False,
            description="Stream live PPG waveforms and vitals over WebSocket to the web dashboard.",
        ),
        # --- DEVELOPER: ESP32 Hardware ---
        SettingDefinition(
            key="hw.led_red_pa",
            category="dev.esp32",
            label="Red LED Current (PA)",
            scope=SettingScope.DEVELOPER,
            control_type=SettingControlType.STEPPER,
            value=36,
            default=36,
            min_value=0,
            max_value=255,
            step=4,
            unit="PA",
            description="MAX30102 Red LED pulse amplitude register (0x24 = ~7.2 mA).",
            lock_while_recording=True,
        ),
        SettingDefinition(
            key="hw.led_ir_pa",
            category="dev.esp32",
            label="IR LED Current (PA)",
            scope=SettingScope.DEVELOPER,
            control_type=SettingControlType.STEPPER,
            value=36,
            default=36,
            min_value=0,
            max_value=255,
            step=4,
            unit="PA",
            description="MAX30102 IR LED pulse amplitude register (0x24 = ~7.2 mA).",
            lock_while_recording=True,
        ),
        SettingDefinition(
            key="hw.ir_finger_threshold",
            category="dev.esp32",
            label="IR Finger-Off Threshold",
            scope=SettingScope.DEVELOPER,
            control_type=SettingControlType.STEPPER,
            value=20000,
            default=20000,
            min_value=10000,
            max_value=200000,
            step=5000,
            unit="ADC",
            description="Raw IR ADC threshold below which finger-off is triggered.",
            lock_while_recording=True,
        ),
        SettingDefinition(
            key="hw.reset_sensor",
            category="dev.esp32",
            label="Soft-Reset MAX30102",
            scope=SettingScope.DEVELOPER,
            control_type=SettingControlType.ACTION,
            value=None,
            default=None,
            description="Send reset_sensor command to ESP32-S3 and clear IR/waveform buffers.",
            lock_while_recording=True,
            requires_confirmation=True,
            confirm_message="Reset active MAX30102 sensor?",
            danger=True,
        ),
        SettingDefinition(
            key="hw.get_status",
            category="dev.esp32",
            label="Poll ESP32 Telemetry Now",
            scope=SettingScope.DEVELOPER,
            control_type=SettingControlType.ACTION,
            value=None,
            default=None,
            description="Request immediate telemetry frame from ESP32-S3.",
        ),
        SettingDefinition(
            key="hw.update_and_flash_esp32",
            category="dev.esp32",
            label="Update & Flash ESP32",
            scope=SettingScope.DEVELOPER,
            control_type=SettingControlType.ACTION,
            value=None,
            default=None,
            description="Run git pull, update app, flash firmware/prebuilt/firmware.bin over USB-C, and restart.",
            lock_while_recording=True,
            requires_confirmation=True,
            confirm_message="Pull latest VitalSense5 update, flash ESP32-S3 via USB-C, and restart?",
            danger=True,
        ),
        SettingDefinition(
            key="hw.flash_esp32",
            category="dev.esp32",
            label="Flash ESP32 Only",
            scope=SettingScope.DEVELOPER,
            control_type=SettingControlType.ACTION,
            value=None,
            default=None,
            description="Flash local firmware/prebuilt/firmware.bin to ESP32-S3 via USB-C (no internet needed).",
            lock_while_recording=True,
            requires_confirmation=True,
            confirm_message="Flash local firmware.bin to ESP32-S3 via USB-C?",
            danger=True,
        ),
        # --- DEVELOPER: Data Source ---
        SettingDefinition(
            key="source.adapter_mode",
            category="dev.source",
            label="Vital Data Source",
            scope=SettingScope.DEVELOPER,
            control_type=SettingControlType.DROPDOWN,
            value="Serial (ESP32)",
            default="Serial (ESP32)",
            options=("Serial (ESP32)", "Mock Simulator"),
            description="Live switch between hardware UART and built-in simulator.",
            lock_while_recording=True,
        ),
        SettingDefinition(
            key="source.serial_port",
            category="dev.source",
            label="UART Serial Port",
            scope=SettingScope.DEVELOPER,
            control_type=SettingControlType.DROPDOWN,
            value="/dev/ttyAMA0",
            default="/dev/ttyAMA0",
            options=("/dev/ttyAMA0", "/dev/ttyUSB0", "COM3"),
            description="Serial device path connected to ESP32-S3 UART1.",
            lock_while_recording=True,
        ),
        SettingDefinition(
            key="source.baudrate",
            category="dev.source",
            label="UART Baud Rate",
            scope=SettingScope.DEVELOPER,
            control_type=SettingControlType.DROPDOWN,
            value="460800",
            default="460800",
            options=("115200", "230400", "460800", "921600"),
            description="UART1 baud rate matching ESP32-S3 firmware (default 460800).",
            lock_while_recording=True,
        ),
        SettingDefinition(
            key="source.mock_profile",
            category="dev.source",
            label="Mock Simulation Profile",
            scope=SettingScope.DEVELOPER,
            control_type=SettingControlType.DROPDOWN,
            value="normal",
            default="normal",
            options=(
                "normal",
                "warning",
                "critical",
                "finger_off",
                "poor_signal",
                "uart_disconnected",
                "low_battery",
                "cloud_offline",
            ),
            description="Simulated physiological and fault profile (active in Mock mode).",
        ),
        # --- DEVELOPER: Pipeline ---
        SettingDefinition(
            key="pipeline.inference_interval_s",
            category="dev.pipeline",
            label="Inference Interval",
            scope=SettingScope.DEVELOPER,
            control_type=SettingControlType.STEPPER,
            value=5,
            default=5,
            min_value=1,
            max_value=15,
            step=1,
            unit="s",
            description="Seconds between PPGEdgePipeline estimation runs.",
        ),
        SettingDefinition(
            key="pipeline.ppg_channel",
            category="dev.pipeline",
            label="PPG Plot Channel",
            scope=SettingScope.DEVELOPER,
            control_type=SettingControlType.DROPDOWN,
            value="Filtered IR",
            default="Filtered IR",
            options=("Red (AC)", "IR (AC)", "Filtered IR"),
            description="Signal channel plotted on the MainScreen PPG canvas.",
        ),
        SettingDefinition(
            key="pipeline.sqi_gate_enabled",
            category="dev.pipeline",
            label="SQI Quality Gate",
            scope=SettingScope.DEVELOPER,
            control_type=SettingControlType.TOGGLE,
            value=True,
            default=True,
            description="Early-reject corrupted PPG windows before estimation.",
        ),
        SettingDefinition(
            key="pipeline.bp_algorithm",
            category="dev.pipeline",
            label="BP Model Algorithm",
            scope=SettingScope.DEVELOPER,
            control_type=SettingControlType.DROPDOWN,
            value="blend",
            default="blend",
            options=("blend", "ridge", "xgboost"),
            description="Blood pressure inference model (blend=Ridge+XGBoost, ridge=fastest, xgboost=tree-only).",
        ),
        SettingDefinition(
            key="pipeline.heartbeat_timeout_s",
            category="dev.pipeline",
            label="UART Heartbeat Timeout",
            scope=SettingScope.DEVELOPER,
            control_type=SettingControlType.STEPPER,
            value=2.0,
            default=2.0,
            min_value=1.0,
            max_value=10.0,
            step=0.5,
            unit="s",
            description="Elapsed time without UART packets before flagging DISCONNECTED.",
        ),
        # --- DEVELOPER: Diagnostics ---
        SettingDefinition(
            key="diag.hud_overlay_enabled",
            category="dev.diagnostics",
            label="Main Screen Debug HUD",
            scope=SettingScope.DEVELOPER,
            control_type=SettingControlType.TOGGLE,
            value=False,
            default=False,
            description="Show compact live telemetry HUD overlay on MainScreen.",
        ),
        SettingDefinition(
            key="diag.esp32_link",
            category="dev.diagnostics",
            label="ESP32-S3 & UART Link",
            scope=SettingScope.DEVELOPER,
            control_type=SettingControlType.READONLY,
            value="--",
            default="--",
        ),
        SettingDefinition(
            key="diag.sensors",
            category="dev.diagnostics",
            label="Dual MAX30102 State",
            scope=SettingScope.DEVELOPER,
            control_type=SettingControlType.READONLY,
            value="--",
            default="--",
        ),
        SettingDefinition(
            key="diag.power",
            category="dev.diagnostics",
            label="INA219 Battery Pack",
            scope=SettingScope.DEVELOPER,
            control_type=SettingControlType.READONLY,
            value="--",
            default="--",
        ),
        SettingDefinition(
            key="diag.pipeline",
            category="dev.diagnostics",
            label="PPGEdgePipeline Health",
            scope=SettingScope.DEVELOPER,
            control_type=SettingControlType.READONLY,
            value="--",
            default="--",
        ),
        SettingDefinition(
            key="diag.endurance_toggle",
            category="dev.diagnostics",
            label="Start / Stop Endurance Test",
            scope=SettingScope.DEVELOPER,
            control_type=SettingControlType.ACTION,
            value=None,
            default=None,
            description="Start or stop overnight idle battery, UART & sensor integrity logger.",
        ),
        SettingDefinition(
            key="diag.endurance_status",
            category="dev.diagnostics",
            label="Endurance Test Live",
            scope=SettingScope.DEVELOPER,
            control_type=SettingControlType.READONLY,
            value="Idle",
            default="Idle",
        ),
        SettingDefinition(
            key="diag.endurance_last_run",
            category="dev.diagnostics",
            label="Last Endurance Run",
            scope=SettingScope.DEVELOPER,
            control_type=SettingControlType.READONLY,
            value="None",
            default="None",
        ),
        # --- DEVELOPER: Commissioning ---
        SettingDefinition(
            key="dev.kiosk_mode",
            category="dev.commissioning",
            label="Fullscreen Kiosk Mode",
            scope=SettingScope.DEVELOPER,
            control_type=SettingControlType.TOGGLE,
            value=False,
            default=False,
            description="Toggle frameless fullscreen kiosk mode (touchscreen F11).",
        ),
        SettingDefinition(
            key="dev.pin_enabled",
            category="dev.commissioning",
            label="Require Developer PIN",
            scope=SettingScope.DEVELOPER,
            control_type=SettingControlType.TOGGLE,
            value=False,
            default=False,
            description="Require 4-digit PIN when unlocking Developer Mode via 5x tap.",
        ),
        SettingDefinition(
            key="dev.pin_code",
            category="dev.commissioning",
            label="Developer PIN (4 Digits)",
            scope=SettingScope.DEVELOPER,
            control_type=SettingControlType.VALUE,
            value="5555",
            default="5555",
            description="4-digit numeric PIN for Developer Mode unlock.",
        ),
        SettingDefinition(
            key="dev.lock_now",
            category="dev.commissioning",
            label="Lock Developer Mode",
            scope=SettingScope.DEVELOPER,
            control_type=SettingControlType.ACTION,
            value=None,
            default=None,
            description="Hide Developer categories immediately until unlocked again.",
        ),
        SettingDefinition(
            key="dev.restart_app",
            category="dev.commissioning",
            label="Restart Application",
            scope=SettingScope.DEVELOPER,
            control_type=SettingControlType.ACTION,
            value=None,
            default=None,
            description="Cleanly restart the VitalSense5 application process.",
            lock_while_recording=True,
            requires_confirmation=True,
            confirm_message="Restart VitalSense5 app?",
            danger=False,
        ),
        SettingDefinition(
            key="dev.exit_to_desktop",
            category="dev.commissioning",
            label="Exit to Desktop",
            scope=SettingScope.DEVELOPER,
            control_type=SettingControlType.ACTION,
            value=None,
            default=None,
            description="Close VitalSense5 and return to the OS desktop.",
            lock_while_recording=True,
            requires_confirmation=True,
            confirm_message="Exit VitalSense5 to OS desktop?",
            danger=True,
        ),
        SettingDefinition(
            key="dev.factory_reset",
            category="dev.commissioning",
            label="Factory Reset Settings",
            scope=SettingScope.DEVELOPER,
            control_type=SettingControlType.ACTION,
            value=None,
            default=None,
            description="Reset all User & Developer settings to factory defaults.",
            lock_while_recording=True,
            requires_confirmation=True,
            confirm_message="Reset all User & Developer settings to defaults?",
            danger=True,
        ),
    ]


def _validate_value_for_definition(
    defn: SettingDefinition, value: bool | str | int | float
) -> bool | str | int | float:
    ctype = defn.control_type
    if ctype in (SettingControlType.ACTION, SettingControlType.READONLY):
        raise ValueError(f"Setting {defn.key!r} ({ctype.value}) is not directly mutable")

    if ctype == SettingControlType.TOGGLE:
        if not isinstance(value, bool):
            raise ValueError(
                f"Setting {defn.key!r} expects bool for TOGGLE, got {type(value).__name__}"
            )
        return value

    if ctype == SettingControlType.DROPDOWN:
        if not isinstance(value, str):
            raise ValueError(
                f"Setting {defn.key!r} expects str for DROPDOWN, got {type(value).__name__}"
            )
        cleaned = value.strip()
        if not cleaned:
            raise ValueError(f"Setting {defn.key!r} DROPDOWN value must not be empty")
        if defn.key not in _CUSTOM_DROPDOWN_KEYS and defn.options and cleaned not in defn.options:
            raise ValueError(
                f"Setting {defn.key!r} option {cleaned!r} not in allowed options {defn.options!r}"
            )
        return cleaned

    if ctype == SettingControlType.STEPPER:
        if isinstance(value, bool):
            raise ValueError(f"Setting {defn.key!r} expects numeric value, got bool")
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                raise ValueError(f"Setting {defn.key!r} numeric value must not be empty")
            try:
                num_val: float = float(stripped)
            except ValueError as exc:
                raise ValueError(f"Setting {defn.key!r} expects numeric value, got {value!r}") from exc
        elif isinstance(value, (int, float)):
            num_val = float(value)
        else:
            raise ValueError(
                f"Setting {defn.key!r} expects numeric value, got {type(value).__name__}"
            )
        if not math.isfinite(num_val):
            raise ValueError(f"Setting {defn.key!r} numeric value must be finite")
        if defn.min_value is not None and num_val < float(defn.min_value):
            raise ValueError(
                f"Setting {defn.key!r} value {num_val} is below minimum {defn.min_value}"
            )
        if defn.max_value is not None and num_val > float(defn.max_value):
            raise ValueError(
                f"Setting {defn.key!r} value {num_val} exceeds maximum {defn.max_value}"
            )
        if isinstance(defn.default, int) and not isinstance(defn.default, bool):
            return int(round(num_val))
        return round(num_val, 3)

    if ctype == SettingControlType.VALUE:
        if isinstance(value, bool):
            raise ValueError(f"Setting {defn.key!r} expects str/int/float for VALUE, got bool")
        if defn.key == "dev.pin_code":
            pin_str = str(value).strip()
            if len(pin_str) != 4 or not pin_str.isdigit():
                raise ValueError("Developer PIN must be exactly 4 numeric digits (0000-9999)")
            return pin_str
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                raise ValueError(f"Setting {defn.key!r} VALUE must not be empty")
            return stripped
        if isinstance(value, int):
            return value
        if isinstance(value, float):
            if not math.isfinite(value):
                raise ValueError(f"Setting {defn.key!r} float value must be finite")
            return value
        raise ValueError(
            f"Setting {defn.key!r} expects str/int/float for VALUE, got {type(value).__name__}"
        )

    raise ValueError(f"Unsupported control type {ctype!r}")


class InMemorySettingsStore:
    """Thread-safe in-memory key-based SettingsPort implementation."""

    def __init__(self, definitions: list[SettingDefinition] | None = None) -> None:
        self._lock = threading.Lock()
        defs = build_default_setting_definitions() if definitions is None else list(definitions)
        self._order: list[str] = [d.key for d in defs]
        self._defs: dict[str, SettingDefinition] = {d.key: d for d in defs}

    def list_settings(
        self, scope: SettingScope | None = None
    ) -> list[SettingDefinition]:
        """Return ordered setting definitions, optionally filtered by scope."""
        with self._lock:
            items = [self._defs[k] for k in self._order]
            if scope is None:
                return items
            return [d for d in items if d.scope == scope]

    def get_definition(self, key: str) -> SettingDefinition:
        """Return a single SettingDefinition by key, raising KeyError if unknown."""
        with self._lock:
            if key not in self._defs:
                raise KeyError(f"Unknown setting key: {key!r}")
            return self._defs[key]

    def get_value(self, key: str) -> bool | str | int | float:
        """Return the current value for a setting key, raising KeyError if unknown."""
        with self._lock:
            if key not in self._defs:
                raise KeyError(f"Unknown setting key: {key!r}")
            val = self._defs[key].value
            if val is None:
                raise ValueError(f"Setting {key!r} has no stored value")
            return val

    def update_setting(
        self, key: str, value: bool | str | int | float
    ) -> SettingDefinition:
        """Validate and update a setting by key, synchronizing clinical alarm presets."""
        with self._lock:
            updated = self._update_locked(key, value)
        return updated

    def _update_locked(
        self, key: str, value: bool | str | int | float
    ) -> SettingDefinition:
        if key not in self._defs:
            raise KeyError(f"Unknown setting key: {key!r}")
        defn = self._defs[key]
        validated = _validate_value_for_definition(defn, value)
        updated = replace(defn, value=validated)
        self._defs[key] = updated

        # Synchronize clinical alarm presets <-> individual threshold steppers
        if key == "alarms.profile" and isinstance(validated, str) and validated in CLINICAL_ALARM_PRESETS:
            preset = CLINICAL_ALARM_PRESETS[validated]
            self._set_value_if_present_locked("alarms.spo2_critical_low", int(round(preset.spo2_crit_low)))
            self._set_value_if_present_locked("alarms.bp_sys_high", int(preset.bp_sys_crit_high))
            self._set_value_if_present_locked("alarms.rr_high", int(round(preset.rr_crit_high)))
        elif key in _THRESHOLD_KEYS and "alarms.profile" in self._defs:
            cur_profile = str(self._defs["alarms.profile"].value)
            if cur_profile in CLINICAL_ALARM_PRESETS:
                preset = CLINICAL_ALARM_PRESETS[cur_profile]
                spo2 = int(round(float(self._defs["alarms.spo2_critical_low"].value or 90)))
                sbp = int(round(float(self._defs["alarms.bp_sys_high"].value or 160)))
                rr = int(round(float(self._defs["alarms.rr_high"].value or 28)))
                if (
                    spo2 != int(round(preset.spo2_crit_low))
                    or sbp != int(preset.bp_sys_crit_high)
                    or rr != int(round(preset.rr_crit_high))
                ):
                    self._set_value_if_present_locked("alarms.profile", "Custom")

        return self._defs[key]

    def _set_value_if_present_locked(
        self, key: str, value: bool | str | int | float
    ) -> None:
        if key in self._defs:
            self._defs[key] = replace(self._defs[key], value=value)

    def reset_defaults(self) -> list[SettingDefinition]:
        """Reset all settings to their registry default values."""
        with self._lock:
            for key in self._order:
                defn = self._defs[key]
                self._defs[key] = replace(defn, value=defn.default)
            return [self._defs[k] for k in self._order]

    def verify_developer_pin(self, entered_pin: str) -> bool:
        """Verify an entered 4-digit PIN against the configured developer PIN."""
        with self._lock:
            defn = self._defs.get("dev.pin_code")
            expected = str(defn.value) if defn is not None and defn.value is not None else "5555"
        return verify_pin(entered_pin, expected)


def resolve_default_settings_path() -> Path:
    """Resolve default JSON settings file path per settings_plan.md Section 6.3."""
    env_path = os.environ.get("VITALSENSE5_SETTINGS_PATH", "").strip()
    if env_path:
        return Path(env_path)

    # Check if running from inside repo checkout (pyproject.toml next to src/)
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "pyproject.toml").is_file() and (parent / "src" / "vitalsense5").is_dir():
            return parent / "data" / "settings.json"

    return Path.home() / ".config" / "vitalsense5" / "settings.json"


class JsonSettingsStore(InMemorySettingsStore):
    """Atomic JSON-backed SettingsPort persisting to data/settings.json."""

    def __init__(
        self,
        path: str | Path | None = None,
        definitions: list[SettingDefinition] | None = None,
    ) -> None:
        super().__init__(definitions=definitions)
        self._path = Path(path) if path is not None else resolve_default_settings_path()
        self._unknown_values: dict[str, Any] = {}
        self._persisted_pin_hash: str | None = None
        self._load_from_disk()

    @property
    def path(self) -> Path:
        return self._path

    def _load_from_disk(self) -> None:
        if not self._path.exists():
            return
        try:
            raw_text = self._path.read_text(encoding="utf-8")
            payload = json.loads(raw_text)
            if not isinstance(payload, dict) or not isinstance(payload.get("values"), dict):
                raise ValueError("Missing top-level 'values' mapping in settings.json")
        except Exception as exc:
            logger.warning(
                "Corrupt settings file at %s (%s); backing up to .corrupt and resetting to defaults.",
                self._path,
                exc,
            )
            try:
                corrupt_path = self._path.with_suffix(self._path.suffix + ".corrupt")
                os.replace(self._path, corrupt_path)
            except Exception as backup_exc:
                logger.warning("Failed to back up corrupt settings file: %s", backup_exc)
            return

        values = payload["values"]
        with self._lock:
            # Apply alarms.profile first so custom threshold values loaded after it can override cleanly
            ordered_items = list(values.items())
            ordered_items.sort(key=lambda kv: 0 if kv[0] == "alarms.profile" else 1)
            for key, val in ordered_items:
                if key == _PIN_HASH_KEY and isinstance(val, str) and val.startswith("sha256$"):
                    self._persisted_pin_hash = val
                    continue
                if key not in self._defs:
                    self._unknown_values[key] = val
                    continue
                defn = self._defs[key]
                if defn.control_type in (SettingControlType.ACTION, SettingControlType.READONLY):
                    continue
                if key in _TRANSIENT_KEYS:
                    continue
                try:
                    validated = _validate_value_for_definition(defn, val)
                    self._defs[key] = replace(defn, value=validated)
                    if key == "dev.pin_code" and self._persisted_pin_hash is None:
                        self._persisted_pin_hash = hash_pin(str(validated))
                except Exception as exc:
                    logger.warning(
                        "Ignoring invalid persisted setting %s=%r (%s); keeping default.",
                        key,
                        val,
                        exc,
                    )

    def _persist_locked(self) -> None:
        values: dict[str, Any] = dict(self._unknown_values)
        for key in self._order:
            defn = self._defs[key]
            if defn.control_type in (SettingControlType.ACTION, SettingControlType.READONLY):
                continue
            if key in _TRANSIENT_KEYS or defn.value is None:
                continue
            if key == "dev.pin_code":
                # Persist salted SHA-256 hash on disk instead of plaintext PIN
                if self._persisted_pin_hash is None:
                    self._persisted_pin_hash = hash_pin(str(defn.value))
                values[_PIN_HASH_KEY] = self._persisted_pin_hash
                continue
            values[key] = defn.value

        payload = {
            "schema_version": SCHEMA_VERSION,
            "values": values,
        }
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self._path.with_suffix(self._path.suffix + ".tmp")
        serialized = json.dumps(payload, indent=2, sort_keys=False) + "\n"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            fh.write(serialized)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_path, self._path)

    def update_setting(
        self, key: str, value: bool | str | int | float
    ) -> SettingDefinition:
        with self._lock:
            updated = self._update_locked(key, value)
            if key == "dev.pin_code":
                self._persisted_pin_hash = hash_pin(str(updated.value))
            if key not in _TRANSIENT_KEYS:
                self._persist_locked()
            return updated

    def reset_defaults(self) -> list[SettingDefinition]:
        with self._lock:
            for key in self._order:
                defn = self._defs[key]
                self._defs[key] = replace(defn, value=defn.default)
            defn_pin = self._defs.get("dev.pin_code")
            default_pin = str(defn_pin.default) if defn_pin is not None else "5555"
            self._persisted_pin_hash = hash_pin(default_pin)
            self._persist_locked()
            return [self._defs[k] for k in self._order]

    def verify_developer_pin(self, entered_pin: str) -> bool:
        with self._lock:
            if self._persisted_pin_hash is not None:
                return verify_pin(entered_pin, self._persisted_pin_hash)
            defn = self._defs.get("dev.pin_code")
            expected = str(defn.value) if defn is not None and defn.value is not None else "5555"
        return verify_pin(entered_pin, expected)


__all__ = [
    "CLINICAL_ALARM_PRESETS",
    "InMemorySettingsStore",
    "JsonSettingsStore",
    "SCHEMA_VERSION",
    "SETTINGS_CATEGORIES",
    "build_default_setting_definitions",
    "hash_pin",
    "resolve_default_settings_path",
    "thresholds_from_settings",
    "verify_pin",
]
