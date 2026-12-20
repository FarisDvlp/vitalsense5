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
import struct
import subprocess
import sys
import time
import zlib

from vitalsense5.contracts import AlarmLevel, SystemControlPort, WifiNetworkInfo, WifiStatus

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


def _split_nmcli_terse(line: str) -> list[str]:
    """Split an `nmcli -t` line on unescaped ':' and unescape '\\:' and '\\\\'."""
    fields: list[str] = []
    buf: list[str] = []
    escaped = False
    for ch in line:
        if escaped:
            buf.append(ch)
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == ":":
            fields.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
    if escaped:
        buf.append("\\")
    fields.append("".join(buf))
    return fields


def _find_nmcli_bin() -> str | None:
    nmcli = shutil.which("nmcli")
    if nmcli:
        return nmcli
    if Path("/usr/bin/nmcli").is_file():
        return "/usr/bin/nmcli"
    return None


def _is_nmcli_permission_error(stderr: str) -> bool:
    low = (stderr or "").lower()
    return any(
        tok in low
        for tok in (
            "not authorized",
            "permission",
            "privileges",
            "sudo",
            "polkit",
            "insufficient",
        )
    )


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

    @staticmethod
    def _resolve_uart_port_and_baud() -> tuple[str, int]:
        port = "/dev/ttyAMA0"
        baud = 460800
        settings_path = Path(
            os.environ.get("VITALSENSE5_SETTINGS_PATH", "/var/lib/vitalsense5/settings.json")
        )
        if settings_path.is_file():
            try:
                raw = json.loads(settings_path.read_text(encoding="utf-8"))
                vals = raw.get("values", raw) if isinstance(raw, dict) else {}
                if isinstance(vals, dict):
                    p = str(vals.get("source.serial_port", "")).strip()
                    if p:
                        port = p
                    b = vals.get("source.baudrate")
                    if b is not None:
                        baud = int(str(b))
            except Exception:
                pass
        return port, baud

    @staticmethod
    def _flash_via_uart_ota(
        fw_bytes: bytes,
        *,
        md5_hex: str,
        uart_port: str,
        baudrate: int = 460800,
    ) -> tuple[bool, str, bool]:
        """
        Stream firmware over UART1 (`ota_begin` + framed 512B CRC32 chunks).
        Returns `(ok, message, unsupported_by_running_fw)`.
        """
        try:
            serial_mod = importlib.import_module("serial")
        except Exception as exc:
            return False, f"pyserial unavailable: {exc}", False

        try:
            conn = serial_mod.Serial(uart_port, baudrate, timeout=1.5)
        except Exception as exc:
            return False, f"Cannot open UART {uart_port}: {exc}", False

        def _read_ota_reply(expected_cmd: str, timeout_s: float = 4.0) -> tuple[dict[str, object] | None, str]:
            deadline = time.monotonic() + timeout_s
            while time.monotonic() < deadline:
                raw_line = conn.readline()
                if not raw_line:
                    continue
                line = raw_line.decode("utf-8", errors="ignore").strip()
                if not line.startswith("{"):
                    continue
                try:
                    msg = json.loads(line)
                except Exception:
                    continue
                if not isinstance(msg, dict):
                    continue
                if msg.get("cmd") == expected_cmd or msg.get("err") == "unknown_cmd":
                    return msg, ""
            return None, f"Timeout waiting for {expected_cmd} ACK"

        try:
            if hasattr(conn, "reset_input_buffer"):
                conn.reset_input_buffer()
            begin_pkt = (
                json.dumps({"cmd": "ota_begin", "size": len(fw_bytes), "md5": md5_hex}, separators=(",", ":"))
                + "\n"
            ).encode("utf-8")
            conn.write(begin_pkt)
            if hasattr(conn, "flush"):
                conn.flush()

            reply, err = _read_ota_reply("ota_begin", timeout_s=4.0)
            if reply is None:
                return False, err, True
            if reply.get("type") != "ack" or int(reply.get("ok", 0)) != 1:
                err_code = str(reply.get("err", "ota_begin_rejected"))
                return False, f"ESP32 rejected OTA: {err_code}", err_code == "unknown_cmd"

            chunk_size = max(64, min(512, int(reply.get("chunk_size", 512))))
            total = len(fw_bytes)
            offset = 0
            while offset < total:
                chunk = fw_bytes[offset : offset + chunk_size]
                crc = zlib.crc32(chunk) & 0xFFFFFFFF
                frame = b"\xaa\x55" + struct.pack("<H", len(chunk)) + chunk + struct.pack("<I", crc)
                conn.write(frame)
                if hasattr(conn, "flush"):
                    conn.flush()
                offset += len(chunk)
                if offset < total:
                    c_reply, c_err = _read_ota_reply("ota_chunk", timeout_s=4.0)
                    if c_reply is None:
                        return False, c_err, False
                    if c_reply.get("type") != "ack" or int(c_reply.get("ok", 0)) != 1:
                        return False, f"Chunk failed: {c_reply.get('err', 'error')}", False

            end_reply, end_err = _read_ota_reply("ota_end", timeout_s=6.0)
            if end_reply is None:
                return False, end_err, False
            if end_reply.get("type") != "ack" or int(end_reply.get("ok", 0)) != 1:
                return False, f"OTA verify failed: {end_reply.get('err', 'error')}", False
            return True, f"ESP32-S3 flashed via UART OTA ({uart_port})", False
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def flash_esp32_firmware(self, *, port: str | None = None) -> tuple[bool, str]:
        repo_root = _resolve_repo_root()
        fw_bin = _resolve_firmware_bin(repo_root)
        if not fw_bin.is_file():
            return False, f"Prebuilt firmware not found: {fw_bin}"

        fw_bytes = fw_bin.read_bytes()
        md5_hex = hashlib.md5(fw_bytes).hexdigest().lower()
        meta_path = fw_bin.parent / "metadata.json"
        offset = "0x10000"
        baud = "460800"
        chip = "esp32s3"
        if meta_path.is_file():
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
                expected_sha = str(meta.get("sha256", "")).strip().lower()
                if expected_sha:
                    actual_sha = hashlib.sha256(fw_bytes).hexdigest().lower()
                    if actual_sha != expected_sha:
                        return False, "Firmware SHA-256 mismatch — re-pull repository"
                offset = str(meta.get("flash_offset", offset))
                baud = str(meta.get("baudrate", baud))
                chip = str(meta.get("chip", chip))
            except Exception as exc:
                return False, f"Invalid firmware metadata: {exc}"

        # 1. Try UART OTA on the RPi5 <-> ESP32-S3 UART link first (unless a USB port was explicitly passed)
        uart_port, uart_baud = self._resolve_uart_port_and_baud()
        target_uart = port or uart_port
        if target_uart and ("ttyAMA" in target_uart or port is None):
            ok_ota, msg_ota, unsupported = self._flash_via_uart_ota(
                fw_bytes,
                md5_hex=md5_hex,
                uart_port=target_uart,
                baudrate=uart_baud,
            )
            if ok_ota:
                return True, msg_ota
            if not unsupported:
                return False, msg_ota

        # 2. Fallback to USB-C esptool (required once if ESP32 does not yet have UART OTA firmware)
        usb_port = port if (port and "ttyAMA" not in port) else _detect_esp32_usb_port()
        if not usb_port:
            return False, "ESP32 needs one-time USB-C flash to enable UART OTA (no USB port found)"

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
                return True, f"ESP32-S3 flashed via USB ({usb_port})"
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

    @staticmethod
    def _run_nmcli(args: list[str], *, timeout: float = 15.0) -> tuple[bool, str, str]:
        nmcli_bin = _find_nmcli_bin()
        if not nmcli_bin:
            return False, "", "nmcli not installed"
        try:
            proc = subprocess.run(
                [nmcli_bin, *args],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            if proc.returncode == 0:
                return True, proc.stdout or "", proc.stderr or ""
            err = proc.stderr or ""
            if _is_nmcli_permission_error(err):
                sudo_bin = shutil.which("sudo")
                if sudo_bin:
                    proc_sudo = subprocess.run(
                        [sudo_bin, "-n", nmcli_bin, *args],
                        capture_output=True,
                        text=True,
                        timeout=timeout,
                        check=False,
                    )
                    return proc_sudo.returncode == 0, proc_sudo.stdout or "", proc_sudo.stderr or ""
            return False, proc.stdout or "", err
        except subprocess.TimeoutExpired:
            return False, "", "Wi-Fi command timed out"
        except Exception as exc:
            return False, "", str(exc)

    def _get_wifi_device_name(self) -> str:
        ok, stdout, _ = self._run_nmcli(["-t", "-f", "DEVICE,TYPE,STATE", "dev", "status"], timeout=8.0)
        if ok:
            for line in stdout.splitlines():
                parts = _split_nmcli_terse(line)
                if len(parts) >= 2 and parts[1].strip() == "wifi" and parts[0].strip():
                    return parts[0].strip()
        return "wlan0"

    def _list_saved_wifi_names(self) -> set[str]:
        ok, stdout, _ = self._run_nmcli(["-t", "-f", "NAME,TYPE", "connection", "show"], timeout=8.0)
        saved: set[str] = set()
        if ok:
            for line in stdout.splitlines():
                parts = _split_nmcli_terse(line)
                if len(parts) >= 2 and parts[1].strip() == "802-11-wireless" and parts[0].strip():
                    saved.add(parts[0].strip())
        return saved

    @staticmethod
    def _short_err(stderr: str, stdout: str, fallback: str) -> str:
        lines = [ln.strip() for ln in (stderr or stdout or "").splitlines() if ln.strip()]
        return lines[-1] if lines else fallback

    def get_wifi_status(self) -> WifiStatus:
        ok_r, out_r, err_r = self._run_nmcli(["radio", "wifi"], timeout=8.0)
        if not ok_r:
            msg = self._short_err(err_r, out_r, "Wi-Fi unavailable")
            return WifiStatus(enabled=False, connected=False, message=msg)
        enabled = out_r.strip().lower() == "enabled"
        if not enabled:
            return WifiStatus(enabled=False, connected=False, message="Wi-Fi Off")

        ssid: str | None = None
        signal: int | None = None
        ok_w, out_w, _ = self._run_nmcli(
            ["-t", "-f", "ACTIVE,SSID,SIGNAL", "dev", "wifi", "list", "--rescan", "no"],
            timeout=8.0,
        )
        if ok_w:
            for line in out_w.splitlines():
                parts = _split_nmcli_terse(line)
                if len(parts) >= 3 and parts[0].strip().lower() == "yes":
                    cand_ssid = parts[1].strip()
                    if cand_ssid:
                        ssid = cand_ssid
                        try:
                            signal = int(parts[2].strip())
                        except ValueError:
                            signal = None
                        break

        ip_addr: str | None = None
        if ssid:
            dev = self._get_wifi_device_name()
            ok_ip, out_ip, _ = self._run_nmcli(
                ["-t", "-f", "IP4.ADDRESS", "dev", "show", dev],
                timeout=8.0,
            )
            if ok_ip:
                for line in out_ip.splitlines():
                    parts = _split_nmcli_terse(line)
                    if len(parts) >= 2 and parts[1].strip():
                        ip_addr = parts[1].strip().split("/", 1)[0]
                        break
            return WifiStatus(
                enabled=True,
                connected=True,
                ssid=ssid,
                ip_address=ip_addr,
                signal=signal,
                message=f"Connected: {ssid}",
            )
        return WifiStatus(enabled=True, connected=False, message="Disconnected")

    def set_wifi_enabled(self, enabled: bool) -> tuple[bool, str]:
        state = "on" if enabled else "off"
        ok, stdout, stderr = self._run_nmcli(["radio", "wifi", state], timeout=12.0)
        if ok:
            return True, f"Wi-Fi turned {'ON' if enabled else 'OFF'}"
        return False, self._short_err(stderr, stdout, f"Failed to turn Wi-Fi {state.upper()}")

    def scan_wifi_networks(self) -> tuple[bool, list[WifiNetworkInfo], str]:
        saved_names = self._list_saved_wifi_names()
        ok, stdout, stderr = self._run_nmcli(
            ["-t", "-f", "IN-USE,SSID,SIGNAL,SECURITY", "dev", "wifi", "list", "--rescan", "yes"],
            timeout=20.0,
        )
        if not ok:
            return False, [], self._short_err(stderr, stdout, "Wi-Fi scan failed")

        by_ssid: dict[str, WifiNetworkInfo] = {}
        for line in stdout.splitlines():
            parts = _split_nmcli_terse(line)
            if len(parts) < 4:
                continue
            in_use = parts[0].strip() == "*"
            ssid = parts[1].strip()
            if not ssid:
                continue
            try:
                sig = max(0, min(100, int(parts[2].strip())))
            except ValueError:
                sig = 0
            security = parts[3].strip()
            saved = ssid in saved_names
            existing = by_ssid.get(ssid)
            if existing is None:
                by_ssid[ssid] = WifiNetworkInfo(
                    ssid=ssid,
                    signal=sig,
                    security=security,
                    in_use=in_use,
                    saved=saved,
                )
            elif (in_use and not existing.in_use) or (in_use == existing.in_use and sig > existing.signal):
                by_ssid[ssid] = WifiNetworkInfo(
                    ssid=ssid,
                    signal=max(sig, existing.signal) if (in_use and existing.in_use) else sig,
                    security=security or existing.security,
                    in_use=in_use or existing.in_use,
                    saved=saved or existing.saved,
                )

        networks = sorted(
            by_ssid.values(),
            key=lambda n: (not n.in_use, -n.signal, n.ssid.lower()),
        )
        return True, networks, f"Found {len(networks)} networks"

    def connect_wifi(
        self, ssid: str, password: str = "", *, hidden: bool = False
    ) -> tuple[bool, str]:
        target = str(ssid).strip()
        if not target:
            return False, "SSID cannot be empty"
        pw = str(password)

        if not pw and not hidden and target in self._list_saved_wifi_names():
            ok_up, out_up, err_up = self._run_nmcli(["connection", "up", "id", target], timeout=25.0)
            if ok_up:
                return True, f"Connected to {target}"
            return False, self._short_err(err_up, out_up, f"Failed to connect to {target}")

        cmd = ["dev", "wifi", "connect", target]
        if pw:
            cmd.extend(["password", pw])
        if hidden:
            cmd.extend(["hidden", "yes"])
        ok, stdout, stderr = self._run_nmcli(cmd, timeout=25.0)
        if ok:
            return True, f"Connected to {target}"
        return False, self._short_err(stderr, stdout, f"Failed to connect to {target}")

    def disconnect_wifi(self) -> tuple[bool, str]:
        dev = self._get_wifi_device_name()
        ok, stdout, stderr = self._run_nmcli(["dev", "disconnect", dev], timeout=12.0)
        if ok:
            return True, f"Disconnected Wi-Fi ({dev})"
        return False, self._short_err(stderr, stdout, "Failed to disconnect Wi-Fi")

    def forget_wifi(self, ssid: str) -> tuple[bool, str]:
        target = str(ssid).strip()
        if not target:
            return False, "SSID cannot be empty"
        ok, stdout, stderr = self._run_nmcli(["connection", "delete", "id", target], timeout=12.0)
        if ok:
            return True, f"Forgot network {target}"
        return False, self._short_err(stderr, stdout, f"Failed to forget {target}")


class DesktopMockSystemControl:
    """Safe desktop / test SystemControlPort that simulates OS power & lifecycle actions."""

    def __init__(self) -> None:
        self.last_brightness_pct: int = 100
        self.actions_triggered: list[str] = []
        self._wifi_enabled: bool = True
        self._wifi_connected_ssid: str | None = "VitalSense-Lab"
        self._wifi_ip: str | None = "192.168.1.42"
        self._wifi_saved: set[str] = {"VitalSense-Lab"}
        self._wifi_networks: list[tuple[str, int, str]] = [
            ("VitalSense-Lab", 88, "WPA2"),
            ("Hospital-Guest", 72, ""),
            ("Phone-Hotspot", 61, "WPA2"),
        ]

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

    def get_wifi_status(self) -> WifiStatus:
        if not self._wifi_enabled:
            return WifiStatus(enabled=False, connected=False, message="Wi-Fi Off")
        if self._wifi_connected_ssid:
            sig = next(
                (s for name, s, _ in self._wifi_networks if name == self._wifi_connected_ssid),
                80,
            )
            return WifiStatus(
                enabled=True,
                connected=True,
                ssid=self._wifi_connected_ssid,
                ip_address=self._wifi_ip,
                signal=sig,
                message=f"Connected: {self._wifi_connected_ssid}",
            )
        return WifiStatus(enabled=True, connected=False, message="Disconnected")

    def set_wifi_enabled(self, enabled: bool) -> tuple[bool, str]:
        self._wifi_enabled = bool(enabled)
        if not self._wifi_enabled:
            self._wifi_connected_ssid = None
            self._wifi_ip = None
        return True, f"Wi-Fi turned {'ON' if self._wifi_enabled else 'OFF'}"

    def scan_wifi_networks(self) -> tuple[bool, list[WifiNetworkInfo], str]:
        if not self._wifi_enabled:
            return False, [], "Wi-Fi is turned off"
        nets = [
            WifiNetworkInfo(
                ssid=name,
                signal=sig,
                security=sec,
                in_use=(name == self._wifi_connected_ssid),
                saved=(name in self._wifi_saved),
            )
            for name, sig, sec in self._wifi_networks
        ]
        nets.sort(key=lambda n: (not n.in_use, -n.signal, n.ssid.lower()))
        return True, nets, f"Found {len(nets)} networks"

    def connect_wifi(
        self, ssid: str, password: str = "", *, hidden: bool = False
    ) -> tuple[bool, str]:
        target = str(ssid).strip()
        if not target:
            return False, "SSID cannot be empty"
        if not self._wifi_enabled:
            self._wifi_enabled = True
        self._wifi_connected_ssid = target
        self._wifi_ip = "192.168.1.42"
        self._wifi_saved.add(target)
        if all(name != target for name, _, _ in self._wifi_networks):
            self._wifi_networks.append((target, 75, "WPA2" if password else ""))
        return True, f"Connected to {target}"

    def disconnect_wifi(self) -> tuple[bool, str]:
        self._wifi_connected_ssid = None
        self._wifi_ip = None
        return True, "Disconnected Wi-Fi (mock)"

    def forget_wifi(self, ssid: str) -> tuple[bool, str]:
        target = str(ssid).strip()
        if not target:
            return False, "SSID cannot be empty"
        self._wifi_saved.discard(target)
        if self._wifi_connected_ssid == target:
            self._wifi_connected_ssid = None
            self._wifi_ip = None
        return True, f"Forgot network {target}"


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
