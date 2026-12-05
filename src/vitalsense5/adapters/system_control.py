"""SystemControlPort and AlarmAudioPort adapters for Raspberry Pi 5 and desktop/test hosts."""

from __future__ import annotations

import importlib
import logging
import os
from pathlib import Path
import shutil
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

        # Optional HDMI DDC/CI hardware brightness fallback if ddcutil is installed
        ddcutil_bin = shutil.which("ddcutil")
        if ddcutil_bin:
            try:
                proc = subprocess.run(
                    [ddcutil_bin, "setvcp", "10", str(pct)],
                    capture_output=True,
                    text=True,
                    timeout=3.0,
                    check=False,
                )
                if proc.returncode == 0:
                    return True, f"HDMI DDC backlight set to {pct}%"
            except Exception as exc:
                logger.debug("ddcutil brightness control unavailable: %s", exc)

        return False, f"Software brightness set to {pct}% (HDMI dimmer)"

    @staticmethod
    def _run_systemctl_power_action(action: str, verb: str) -> tuple[bool, str]:
        try:
            proc = subprocess.run(
                ["systemctl", action],
                capture_output=True,
                text=True,
                timeout=5.0,
                check=False,
            )
            if proc.returncode == 0:
                return True, f"{verb} VitalSense5..."
            # Fallback to non-interactive sudoers rule if Polkit is unavailable
            sudo_bin = shutil.which("sudo")
            if sudo_bin:
                sudo_proc = subprocess.run(
                    [sudo_bin, "-n", "systemctl", action],
                    capture_output=True,
                    text=True,
                    timeout=5.0,
                    check=False,
                )
                if sudo_proc.returncode == 0:
                    return True, f"{verb} VitalSense5..."
            detail = (proc.stderr or proc.stdout or "").strip()
            if detail:
                return False, f"{verb} failed (rc={proc.returncode}): {detail}"
            return False, f"{verb} failed (rc={proc.returncode})"
        except Exception as exc:
            return False, f"{verb} failed: {exc}"

    def reboot_device(self) -> tuple[bool, str]:
        return self._run_systemctl_power_action("reboot", "Rebooting")

    def shutdown_device(self) -> tuple[bool, str]:
        return self._run_systemctl_power_action("poweroff", "Shutting down")

    @staticmethod
    def _build_restart_argv() -> list[str]:
        if sys.argv and Path(sys.argv[0]).name == "__main__.py":
            return [sys.executable, "-m", "vitalsense5", *sys.argv[1:]]
        return [sys.executable, *sys.argv]

    def restart_application(self) -> tuple[bool, str]:
        if os.environ.get("INVOCATION_ID") or os.environ.get("NOTIFY_SOCKET"):
            # Under systemd (Restart=always), exiting cleanly triggers a fresh service launch
            sys.exit(42)
        try:
            argv = self._build_restart_argv()
            os.execv(sys.executable, argv)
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
