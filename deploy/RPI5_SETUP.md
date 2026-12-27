# VitalSense5 — Raspberry Pi 5 Kiosk Provisioning Guide

Target hardware: **Raspberry Pi 5 (2 GB RAM)** running **Raspberry Pi OS (64-bit Bookworm/Trixie)** + **Waveshare 7" HDMI Touchscreen** + **ESP32-S3-Zero** over UART0 (`/dev/ttyAMA0`, 460800 baud 8N1).

---

## 1. Enable Hardware UART0 (`/dev/ttyAMA0`)

Edit `/boot/firmware/config.txt`:

```ini
# Enable Raspberry Pi 5 RP1 UART0 on GPIO 14 (TXD) / GPIO 15 (RXD)
dtparam=uart0=on
```

Disable the Linux serial getty console on `ttyAMA0` so the kernel does not contend with ESP32-S3 NDJSON packets:

```bash
sudo raspi-config nonint do_serial_cons 1
sudo raspi-config nonint do_serial_hw 0
```

Reboot and confirm `/dev/ttyAMA0` exists:

```bash
ls -l /dev/ttyAMA0
```

---

## 2. Create Service User & Directories

```bash
sudo useradd -m -s /bin/bash -G dialout,video,input vitalsense || true
sudo mkdir -p /opt/vitalsense5 /var/lib/vitalsense5 /var/log/vitalsense5
sudo chown -R vitalsense:vitalsense /opt/vitalsense5 /var/lib/vitalsense5 /var/log/vitalsense5
```

---

## 3. Install VitalSense5 & Python Dependencies

```bash
sudo -u vitalsense git clone <REPO_URL> /opt/vitalsense5
cd /opt/vitalsense5
sudo -u vitalsense python3 -m venv .venv
sudo -u vitalsense .venv/bin/pip install --upgrade pip
sudo -u vitalsense .venv/bin/pip install -e .
```

Verify the test suite passes on-device:

```bash
sudo -u vitalsense QT_QPA_PLATFORM=offscreen .venv/bin/pytest -q
```

---

## 4. Install `udev`, Polkit & `systemd` Unit

```bash
# Serial port & backlight permissions
sudo cp deploy/99-vitalsense5.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules && sudo udevadm trigger

# Non-root reboot / poweroff permissions (Polkit)
sudo cp deploy/90-vitalsense5-power.rules /etc/polkit-1/rules.d/
sudo chmod 0644 /etc/polkit-1/rules.d/90-vitalsense5-power.rules

# Optional sudoers fallback (if Polkit is unavailable)
# Also grants non-interactive `/usr/bin/nmcli` for in-app Wi-Fi switching
# in Settings -> Network / Cloud.
sudo cp deploy/vitalsense5-sudoers /etc/sudoers.d/vitalsense5
sudo chmod 0440 /etc/sudoers.d/vitalsense5

# Systemd kiosk service
sudo cp deploy/vitalsense5.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now vitalsense5.service
```

---

## 5. Display Backlight Notes (Waveshare 7" HDMI LCD)

- If a hardware backlight driver is exposed under `/sys/class/backlight/*/brightness`, `LinuxRPiSystemControl` writes directly to it (zero battery waste).
- For HDMI-only panels without `/sys/class/backlight`, `ddcutil` (if installed and supported by the panel) or the built-in Qt software dimmer overlay is used automatically.

---

## 6. Operational Verification

```bash
# Check service status & logs
systemctl status vitalsense5.service
journalctl -u vitalsense5.service -n 50 --no-pager
tail -n 50 /var/log/vitalsense5/vitalsense5.log

# Verify non-root serial read
sudo -u vitalsense test -r /dev/ttyAMA0 && echo "UART0 readable"
```
