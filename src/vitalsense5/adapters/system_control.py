"""SystemControlPort and AlarmAudioPort adapters for Raspberry Pi 5 and desktop/test hosts."""

from __future__ import annotations

import importlib
import logging
import os
from pathlib import Path
import subprocess
import sys

from vitalsense5.contracts import AlarmLevel, SystemControlPort

logger = logging.getLogger(__name__)

_DEFAULT_SERIAL_PORTS: tuple[str, ...] = ("/dev/ttyAMA0", "/dev/ttyUSB0", "COM3")


def _discover_serial_ports() -> list[str]:
    found: list[str] = []
    try:
        list_ports_mod = importlib.import_module("serial.tools.list_ports")
        for info in list_ports_mod.comports():
            dev = getattr(info, "device", None)
            if isinstance(dev, str) and dev and dev not in found:
                found.append(dev)
    except Exception:
        pass

    for fallback in _DEFAULT_SERIAL_PORTS:
        if fallback not in found:
            found.append(fallback)
    return found


class LinuxRPiSystemControl:
    """Production SystemControlPort for Raspberry Pi 5 Linux kiosk deployments."""

    def __init__(self, backlight_root: str | Path = "/sys/class/backlight") -> None:
        self._backlight_root = Path(backlight_root)

    def set_brightness(self, percent: int) -> tuple[bool, str]:
        pct = max(20, min(100, int(percent)))
        if self._backlight_root.is_dir():
            for entry in sorted(self._backlight_root.iterdir()):
                bright_file = entry / "brightness"
                max_file = entry / "max_brightness"
                if bright_file.is_file() and max_file.is_file():
                    try:
                        max_val = int(max_file.read_text(encoding="utf-8").strip())
                        if max_val > 0:
                            target = max(1, int(round(max_val * (pct / 100.0))))
                            bright_file.write_text(str(target), encoding="utf-8")
                            return True, f"Backlight set to {pct}%"
                    except OSError as exc:
                        logger.debug("Backlight write failed for %s: %s", entry, exc)
        return False, f"Software brightness set to {pct}%"

    def reboot_device(self) -> tuple[bool, str]:
        try:
            subprocess.Popen(["systemctl", "reboot"])
            return True, "Rebooting VitalSense5..."
        except Exception as exc:
            return False, f"Reboot failed: {exc}"

    def shutdown_device(self) -> tuple[bool, str]:
        try:
            subprocess.Popen(["systemctl", "poweroff"])
            return True, "Shutting down VitalSense5..."
        except Exception as exc:
            return False, f"Shutdown failed: {exc}"

    def restart_application(self) -> tuple[bool, str]:
        try:
            os.execv(sys.executable, [sys.executable, *sys.argv])
            return True, "Restarting application..."
        except Exception as exc:
            return False, f"Restart failed: {exc}"

    def exit_application(self) -> tuple[bool, str]:
        return True, "Exiting VitalSense5..."

    def list_serial_ports(self) -> list[str]:
        return _discover_serial_ports()


class DesktopMockSystemControl:
    """Safe desktop / test SystemControlPort that simulates OS power & lifecycle actions."""

    def __init__(self) -> None:
        self.last_brightness_pct: int = 100
        self.actions_triggered: list[str] = []

    def set_brightness(self, percent: int) -> tuple[bool, str]:
        pct = max(20, min(100, int(percent)))
        self.last_brightness_pct = pct
        # Returning False instructs MainWindow to apply its software dimmer overlay
        return False, f"Screen brightness set to {pct}%"

    def reboot_device(self) -> tuple[bool, str]:
        self.actions_triggered.append("reboot")
        return True, "Simulated reboot (desktop mode)"

    def shutdown_device(self) -> tuple[bool, str]:
        self.actions_triggered.append("shutdown")
        return True, "Simulated shutdown (desktop mode)"

    def restart_application(self) -> tuple[bool, str]:
        self.actions_triggered.append("restart_app")
        return True, "Simulated app restart (desktop mode)"

    def exit_application(self) -> tuple[bool, str]:
        self.actions_triggered.append("exit_app")
        return True, "Exiting VitalSense5..."

    def list_serial_ports(self) -> list[str]:
        return _discover_serial_ports()


class NoOpAlarmAudio:
    """Graceful AlarmAudioPort hook (no-op on desktop; swappable for RPi 5 GPIO/audio)."""

    def __init__(self, *, enabled: bool = True) -> None:
        self._enabled = bool(enabled)
        self._last_level = AlarmLevel.NORMAL

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def last_level(self) -> AlarmLevel:
        return self._last_level

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)

    def notify_alarm_level(self, level: AlarmLevel) -> None:
        self._last_level = level if self._enabled else AlarmLevel.NORMAL


def create_default_system_control() -> SystemControlPort:
    """Select LinuxRPiSystemControl on real Linux hosts, else DesktopMockSystemControl."""
    if sys.platform.startswith("linux") and os.environ.get("QT_QPA_PLATFORM") != "offscreen":
        return LinuxRPiSystemControl()
    return DesktopMockSystemControl()


__all__ = [
    "DesktopMockSystemControl",
    "LinuxRPiSystemControl",
    "NoOpAlarmAudio",
    "create_default_system_control",
]
