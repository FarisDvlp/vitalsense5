"""SystemControlPort and AlarmAudioPort adapters for Raspberry Pi 5 and desktop/test hosts."""

from __future__ import annotations

import glob
import hashlib
import importlib
import importlib.util
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import sys

from vitalsense5.contracts import AlarmLevel, SystemControlPort

logger = logging.getLogger(__name__)

_DEFAULT_SERIAL_PORTS: tuple[str, ...] = ("/dev/ttyAMA0", "/dev/ttyUSB0", "COM3")


def _resolve_repo_root() -> Path:
    env_dir = os.environ.get("VITALSENSE5_REPO_DIR", "").strip()
    if env_dir:
        return Path(env_dir)

    candidates: list[Path] = [
        *Path(__file__).resolve().parents,
        Path.cwd().resolve(),
        *Path.cwd().resolve().parents,
        Path("/opt/vitalsense5"),
    ]
    for candidate in candidates:
        if (candidate / "firmware" / "prebuilt" / "firmware.bin").is_file():
            return candidate
    for candidate in candidates:
        if (candidate / ".git").exists():
            return candidate
    return Path(__file__).resolve().parents[3]


def _resolve_firmware_bin(repo_root: Path) -> Path:
    return repo_root / "firmware" / "prebuilt" / "firmware.bin"


def _detect_esp32_usb_port() -> str | None:
    """Detect connected ESP32-S3 USB CDC/bridge serial port, excluding RPi5 UART0 (/dev/ttyAMA*)."""
    acm_candidates: list[str] = []
    usb_candidates: list[str] = []
    other_candidates: list[str] = []
    try:
        list_ports_mod = importlib.import_module("serial.tools.list_ports")
        for info in list_ports_mod.comports():
            dev = getattr(info, "device", None)
            if not isinstance(dev, str) or not dev:
                continue
            if dev.startswith("/dev/ttyAMA"):
                continue
            vid = getattr(info, "vid", None)
            if vid == 0x303A:
                return dev
            if "ttyACM" in dev:
                acm_candidates.append(dev)
            elif "ttyUSB" in dev or dev.upper().startswith("COM"):
                usb_candidates.append(dev)
            else:
                other_candidates.append(dev)
    except Exception:
        pass

    for path in sorted(glob.glob("/dev/ttyACM*")):
        if path not in acm_candidates:
            acm_candidates.append(path)
    for path in sorted(glob.glob("/dev/ttyUSB*")):
        if path not in usb_candidates:
            usb_candidates.append(path)

    for bucket in (acm_candidates, usb_candidates, other_candidates):
        if bucket:
            return bucket[0]
    return None


def _find_esptool_cmd() -> list[str] | None:
    for name in ("esptool", "esptool.py"):
        exe = shutil.which(name)
        if exe:
            return [exe]
    try:
        if importlib.util.find_spec("esptool") is not None:
            return [sys.executable, "-m", "esptool"]
    except Exception:
        pass
    return None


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

    def flash_esp32_firmware(self, *, port: str | None = None) -> tuple[bool, str]:
        repo_root = _resolve_repo_root()
        fw_bin = _resolve_firmware_bin(repo_root)
        if not fw_bin.is_file():
            return False, f"Prebuilt firmware not found: {fw_bin}"

        meta_path = fw_bin.parent / "metadata.json"
        offset = "0x10000"
        baud = "460800"
        chip = "esp32s3"
        if meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                expected_sha = str(meta.get("sha256", "")).strip().lower()
                if expected_sha:
                    actual_sha = hashlib.sha256(fw_bin.read_bytes()).hexdigest().lower()
                    if actual_sha != expected_sha:
                        return False, "Firmware SHA-256 mismatch — re-pull repository"
                offset = str(meta.get("flash_offset", offset))
                baud = str(meta.get("baudrate", baud))
                chip = str(meta.get("chip", chip))
            except Exception as exc:
                return False, f"Invalid firmware metadata: {exc}"

        usb_port = port or _detect_esp32_usb_port()
        if not usb_port:
            return False, "No ESP32 USB port found — connect ESP32-S3 via USB-C"

        esptool_cmd = _find_esptool_cmd()
        if not esptool_cmd:
            return False, "esptool not installed (run: sudo apt install -y esptool)"

        try:
            proc = subprocess.run(
                [
                    *esptool_cmd,
                    "--chip",
                    chip,
                    "--port",
                    usb_port,
                    "--baud",
                    baud,
                    "write_flash",
                    offset,
                    str(fw_bin),
                ],
                capture_output=True,
                text=True,
                timeout=90.0,
                check=False,
            )
            if proc.returncode == 0:
                return True, f"ESP32-S3 flashed on {usb_port}"
            detail = (proc.stderr or proc.stdout or "").strip().splitlines()
            short_err = detail[-1] if detail else f"rc={proc.returncode}"
            return False, f"Flash failed: {short_err}"
        except Exception as exc:
            return False, f"Flash failed: {exc}"

    def update_app_and_flash_esp32(self, *, port: str | None = None) -> tuple[bool, str]:
        repo_root = _resolve_repo_root()
        git_bin = shutil.which("git")
        if not git_bin:
            return False, "git not installed"

        try:
            # Discard tracked runtime log modifications before fast-forward pull
            subprocess.run(
                [git_bin, "-C", str(repo_root), "checkout", "--", "logs/vitalsense5.log"],
                capture_output=True,
                text=True,
                timeout=15.0,
                check=False,
            )
            pull_proc = subprocess.run(
                [git_bin, "-C", str(repo_root), "pull", "--ff-only"],
                capture_output=True,
                text=True,
                timeout=60.0,
                check=False,
            )
            if pull_proc.returncode != 0:
                detail = (pull_proc.stderr or pull_proc.stdout or "").strip().splitlines()
                err = detail[-1] if detail else f"rc={pull_proc.returncode}"
                return False, f"Git pull failed: {err}"

            pip_proc = subprocess.run(
                [sys.executable, "-m", "pip", "install", "--no-deps", "-e", str(repo_root)],
                capture_output=True,
                text=True,
                timeout=120.0,
                check=False,
            )
            if pip_proc.returncode != 0:
                detail = (pip_proc.stderr or pip_proc.stdout or "").strip().splitlines()
                err = detail[-1] if detail else f"rc={pip_proc.returncode}"
                return False, f"Pip install failed: {err}"
        except Exception as exc:
            return False, f"Update failed: {exc}"

        ok, msg = self.flash_esp32_firmware(port=port)
        if not ok:
            return False, f"App updated, but {msg}"
        return True, f"App updated & {msg} — restarting..."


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

    def flash_esp32_firmware(self, *, port: str | None = None) -> tuple[bool, str]:
        self.actions_triggered.append("flash_esp32")
        return True, "Simulated ESP32-S3 flash (desktop mode)"

    def update_app_and_flash_esp32(self, *, port: str | None = None) -> tuple[bool, str]:
        self.actions_triggered.append("update_and_flash_esp32")
        return True, "Simulated update & ESP32-S3 flash (desktop mode)"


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
