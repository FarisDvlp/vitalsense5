# VitalSense5 — Raspberry Pi 5 Direct-to-Kiosk Deployment Guide

> **Target Stack:** Raspberry Pi 5 (2 GB RAM) · Raspberry Pi OS Lite (64-bit, Bookworm/Trixie — no desktop) · Waveshare 7" DSI Touchscreen (H) · ESP32-S3-Zero via UART0 (`/dev/ttyAMA0`, 460800 baud 8N1) · `cage` Wayland Kiosk Compositor

This guide walks through deploying VitalSense5 onto a fresh Raspberry Pi 5 so that power-on boots **silently and directly into the fullscreen VitalSense5 kiosk UI** without ever loading a desktop environment, taskbar, or login prompt.

---

## Architecture Overview

| Component | Choice | Why |
| --- | --- | --- |
| **OS Base** | Raspberry Pi OS Lite (64-bit) | No desktop environment (LXDE/PIXEl/Wayfire/labwc desktop session) — frees RAM on the 2 GB Pi 5 and boots faster. |
| **Display Compositor** | `cage` (single-app Wayland kiosk) | Launches directly on `tty1` via DRM/KMS, handles multi-touch natively, and exits cleanly on `SIGTERM`. `cage -s` preserves `Ctrl+Alt+F2` for local TTY recovery. |
| **Display Panel** | Waveshare 7" DSI Touchscreen (H) | Connects over MIPI DSI + I2C touch and exposes hardware `/sys/class/backlight/*` dimming (unlike HDMI-only panels). |
| **Python Runtime** | `apt` native packages + `--system-site-packages` `.venv` | Uses prebuilt ARM64 binaries for `PyQt6`, `NumPy`, `SciPy`, `Pillow`, and `pyserial`, avoiding slow compilation and high memory usage. |
| **Service Manager** | `systemd` (`deploy/vitalsense5.service`) | Runs as dedicated `vitalsense` user on `multi-user.target` with `PAMName=login`, auto-restarts on crash, and flushes cleanly on `SIGTERM`. |

---

## Step 1: Flash Raspberry Pi OS Lite (64-bit)

1. Open **Raspberry Pi Imager** on your PC.
2. **Choose Device:** `Raspberry Pi 5`.
3. **Choose OS:** `Raspberry Pi OS (other)` → **`Raspberry Pi OS Lite (64-bit)`** *(do **not** select the Desktop image)*.
4. **Choose Storage:** Your microSD card (16 GB+ industrial/high-endurance recommended for pilot recordings).
5. Click **Edit Settings** (OS Customisation):
   - **General:**
     - Hostname: `vitalsense5`
     - Admin username & password: e.g., `pi` (used for SSH maintenance; the kiosk itself runs under a separate `vitalsense` service user).
     - Configure Wi-Fi SSID/password and Wireless LAN country (needed for `git clone` / `git pull` and `apt`).
     - Set local timezone (e.g., `Asia/Jakarta`).
   - **Services:**
     - Enable **SSH** (`Use password authentication` or paste your SSH public key).
6. Flash the SD card, insert it into the Raspberry Pi 5, and connect power (use an official 5V/5A USB-C PSU or regulated 5V supply during setup).

---

## Step 2: Physical Hardware Connections

Power off the Pi 5 before connecting ribbons or GPIO wires.

### 2.1 Waveshare 7" DSI Touchscreen (H)
1. **22-Pin DSI Ribbon (FPC):** Connect the 22-pin DSI cable between the display and the Raspberry Pi 5 **`DISP1`** port (recommended default; closest to the USB-C power/Ethernet side — verify contacts face the correct direction per Waveshare silkscreen).
   - *If you use `DISP0` instead, note the `,dsi0` overlay option in Step 3.*
2. **Display 5V Power Cable:** Connect the Waveshare 5V & GND power jumper to the RPi 5 40-pin header (**Pin 2 or 4 = 5V**, **Pin 6 = GND**). The DSI ribbon alone does not carry backlight power.

### 2.2 ESP32-S3-Zero (UART0)
Wire UART0 on the RPi 5 40-pin GPIO header (3.3V logic):

| Raspberry Pi 5 Pin | Function | ESP32-S3-Zero Pin |
| --- | --- | --- |
| **Pin 8** (GPIO 14) | UART0 TXD | RX |
| **Pin 10** (GPIO 15) | UART0 RXD | TX |
| **Pin 9 / 14** | GND | GND |

---

## Step 3: Configure DSI Display, UART0 & Silent Boot

SSH into the Raspberry Pi 5 from your PC:

```bash
ssh pi@vitalsense5.local
```

### 3.1 Configure `/boot/firmware/config.txt`
Open the boot config:

```bash
sudo nano /boot/firmware/config.txt
```

Ensure `dtoverlay=vc4-kms-v3d` is present (it is enabled by default on Raspberry Pi OS), and append the following lines at the bottom of `/boot/firmware/config.txt`:

```ini
# Waveshare 7inch DSI LCD (H) on DISP1 (default)
dtoverlay=vc4-kms-v3d
dtoverlay=vc4-kms-dsi-waveshare-panel,7_0_inchH

# Enable Raspberry Pi 5 RP1 UART0 on GPIO 14 (TXD) / GPIO 15 (RXD)
dtparam=uart0=on

# Hide rainbow splash screen for clean appliance boot
disable_splash=1
```

> **Using DISP0 instead of DISP1?** Change the panel overlay line to:
> `dtoverlay=vc4-kms-dsi-waveshare-panel,7_0_inchH,dsi0`

Save and exit (`Ctrl+O`, `Enter`, `Ctrl+X`).

### 3.2 Disable Serial Console on UART0
Prevent Linux getty from seizing `/dev/ttyAMA0` and colliding with ESP32-S3 460800-baud NDJSON packets:

```bash
sudo raspi-config nonint do_serial_cons 1
sudo raspi-config nonint do_serial_hw 0
```

### 3.3 Configure Silent Kernel Boot (`/boot/firmware/cmdline.txt`)
Open `/boot/firmware/cmdline.txt`:

```bash
sudo nano /boot/firmware/cmdline.txt
```

> [!CAUTION]
> `/boot/firmware/cmdline.txt` **must remain a single line**. Do **not** insert line breaks anywhere in this file.

Make the following adjustments on that single line:
1. Confirm `console=serial0,115200` (or `console=ttyAMA0,115200`) is **not present** (remove it if still there).
2. Change `console=tty1` to `console=tty3` so kernel boot text does not flash on the DSI display.
3. Ensure these silent-boot flags are at the end of the line (space-separated):
   ```text
   quiet splash loglevel=3 logo.nologo vt.global_cursor_default=0
   ```

Save, exit, and reboot:

```bash
sudo reboot
```

After reconnecting via SSH, verify the hardware interfaces came up:

```bash
ls -l /dev/ttyAMA0
ls -l /sys/class/backlight/
```

You should see `/dev/ttyAMA0` and at least one backlight entry (e.g. `10-0045` or `waveshare-panel`) inside `/sys/class/backlight/`.

---

## Step 4: Install System Packages (`cage`, Wayland Qt6 & Python Deps)

Update Raspberry Pi OS and install `cage`, Qt6 Wayland support, Polkit, Git, and the native ARM64 Python dependencies:

```bash
sudo apt update && sudo apt full-upgrade -y
sudo apt install -y \
  git \
  cage \
  qt6-wayland \
  python3-venv \
  python3-pip \
  python3-pyqt6 \
  python3-pyqt6.qtsvg \
  python3-numpy \
  python3-scipy \
  python3-pil \
  python3-serial \
  polkitd
```

> **Why `qt6-wayland` is required:** `python3-pyqt6` alone only includes X11/xcb or minimal plugins on some Debian/RPi OS builds; `qt6-wayland` provides the `wayland` QPA platform plugin required when running under `cage`.

---

## Step 5: Create Service User, Directories & Clone VitalSense5

### 5.1 Create the `vitalsense` User and Directories
Create a dedicated non-login system user with hardware access groups (`dialout` for UART, `video` + `render` for DRM/KMS & backlight, `input` for DSI touch):

```bash
sudo useradd -m -s /bin/bash -G dialout,video,input,render vitalsense || true
sudo usermod -aG dialout,video,input,render vitalsense
sudo mkdir -p /opt/vitalsense5 /var/lib/vitalsense5 /var/log/vitalsense5
sudo chown -R vitalsense:vitalsense /opt/vitalsense5 /var/lib/vitalsense5 /var/log/vitalsense5
```

### 5.2 Clone the Repository and Install into a System-Site-Packages `.venv`
Replace `<REPO_URL>` with your Git repository URL:

```bash
sudo -u vitalsense git clone <REPO_URL> /opt/vitalsense5
sudo -u vitalsense python3 -m venv --system-site-packages /opt/vitalsense5/.venv
sudo -u vitalsense /opt/vitalsense5/.venv/bin/pip install --no-deps -e /opt/vitalsense5
```

*(Using `--system-site-packages` + `--no-deps` binds the virtual environment directly to the `apt`-installed ARM64 `PyQt6`, `NumPy`, `SciPy`, `Pillow`, and `pyserial` packages.)*

### 5.3 Verify Installation & Run Smoke Checks (Optional)
Check that the package imports and assets resolve cleanly:

```bash
sudo -u vitalsense /opt/vitalsense5/.venv/bin/python -c "import vitalsense5; print(vitalsense5.__file__)"
```

If you want to run the test suite on the RPi 5, install `pytest` via `apt` (`sudo apt install -y python3-pytest`) and run:

```bash
cd /opt/vitalsense5
sudo -u vitalsense QT_QPA_PLATFORM=offscreen /opt/vitalsense5/.venv/bin/python -m pytest -q
```

---

## Step 6: Install `udev`, Polkit/Sudoers & `systemd` Kiosk Service

Install the repository's provisioning files from `/opt/vitalsense5/deploy/`:

```bash
cd /opt/vitalsense5

# 1. UART0 & DSI backlight permissions
sudo cp deploy/99-vitalsense5.rules /etc/udev/rules.d/
sudo udevadm control --reload-rules && sudo udevadm trigger

# 2. Allow 'vitalsense' user to trigger reboot/poweroff from Settings UI
sudo cp deploy/90-vitalsense5-power.rules /etc/polkit-1/rules.d/
sudo chmod 0644 /etc/polkit-1/rules.d/90-vitalsense5-power.rules

# Optional sudoers fallback if Polkit behaves differently on your OS build
sudo cp deploy/vitalsense5-sudoers /etc/sudoers.d/vitalsense5
sudo chmod 0440 /etc/sudoers.d/vitalsense5

# 3. Install the Cage Wayland kiosk systemd service
sudo cp deploy/vitalsense5.service /etc/systemd/system/

# 4. Prevent getty login prompt from competing on tty1
sudo systemctl disable getty@tty1.service

# 5. Enable and start VitalSense5 on boot
sudo systemctl daemon-reload
sudo systemctl enable --now vitalsense5.service
```

Now perform a full reboot test to confirm cold-boot behavior:

```bash
sudo reboot
```

**Expected boot sequence:**
1. Firmware splash is hidden (`disable_splash=1`) and kernel boot logs stay off `tty1` (`console=tty3 quiet ...`).
2. `multi-user.target` starts `vitalsense5.service` directly on `/dev/tty1` under `cage -s` with `QT_QPA_PLATFORM=wayland`.
3. **VitalSense5 appears directly in fullscreen `--kiosk --serial` mode** on the Waveshare 7" DSI screen — no desktop environment, no taskbar, and no login prompt.

---

## Step 7: Day-to-Day Operations, Git Updates & Recovery

### 7.1 Updating VitalSense5 via Git (over SSH)
Whenever you push new code (including updated BP/PRV/RR algorithms):

```bash
ssh pi@vitalsense5.local
sudo systemctl stop vitalsense5.service
sudo -u vitalsense git -C /opt/vitalsense5 pull
sudo -u vitalsense /opt/vitalsense5/.venv/bin/pip install --no-deps -e /opt/vitalsense5
sudo systemctl start vitalsense5.service
```

*(If `deploy/vitalsense5.service` changed in Git, also re-copy it to `/etc/systemd/system/` and run `sudo systemctl daemon-reload` before starting.)*

### 7.2 Local Recovery Fallback (`Ctrl+Alt+F2`)
Because `deploy/vitalsense5.service` launches `cage -s`, VT switching remains enabled:
- Plug a USB keyboard into the RPi 5 and press **`Ctrl + Alt + F2`** to switch to a standard TTY login shell.
- Log in as `pi`, inspect logs or restart the service, and press **`Ctrl + Alt + F1`** to return to VitalSense5.

### 7.3 Inspecting Logs & System Health

```bash
# Service status and recent stdout/stderr
systemctl status vitalsense5.service
journalctl -u vitalsense5.service -n 100 --no-pager

# Application rotating log file (configured via VITALSENSE5_LOG_DIR)
tail -f /var/log/vitalsense5/vitalsense5.log

# Verify UART0 permissions and live ESP32-S3 NDJSON stream (stop service first!)
sudo systemctl stop vitalsense5.service
sudo -u vitalsense stty -F /dev/ttyAMA0 460800 raw -echo
sudo -u vitalsense head -n 5 /dev/ttyAMA0
sudo systemctl start vitalsense5.service

# Check power/thermal throttling (0x0 = healthy) and RAM usage
vcgencmd get_throttled
vcgencmd measure_temp
free -h
```

---

## Step 8: Troubleshooting

| Symptom | Likely Cause | Fix |
| --- | --- | --- |
| **DSI screen stays black / no backlight** | Wrong DSI port, reversed 22-pin ribbon, or missing 5V GPIO power wire | Verify 5V+GND jumper to Pi 5 header, reseat 22-pin FPC in `DISP1`, or add `,dsi0` to `dtoverlay=vc4-kms-dsi-waveshare-panel,7_0_inchH,dsi0` if wired to `DISP0`. |
| **`Could not find the Qt platform plugin "wayland"`** | `qt6-wayland` not installed | Run `sudo apt install -y qt6-wayland` and `sudo systemctl restart vitalsense5`. |
| **`cage` fails to open DRM / seat** | Missing `PAMName=login`, `render`/`video` group, or `getty@tty1` conflict | Verify `sudo systemctl is-enabled getty@tty1` is `disabled`, `id vitalsense` includes `video,render,input`, and `deploy/vitalsense5.service` matches the repo. |
| **UART shows `DISCONNECTED` or garbled packets** | Serial console still active on `ttyAMA0` or TX/RX swapped | Confirm `console=serial0` is absent from `/boot/firmware/cmdline.txt`, `dtparam=uart0=on` is in `/boot/firmware/config.txt`, and GPIO 14 (TX) goes to ESP32 RX / GPIO 15 (RX) goes to ESP32 TX. |
| **Backlight slider does not dim hardware** | Missing `/sys/class/backlight` udev permissions | Check `ls -l /sys/class/backlight/*/brightness` (group should be `video`, writable `g+w`), then run `sudo udevadm control --reload-rules && sudo udevadm trigger`. |
| **Reboot / Poweroff buttons fail silently** | Polkit or sudoers rule missing | Confirm `/etc/polkit-1/rules.d/90-vitalsense5-power.rules` exists with mode `0644` and `polkitd` is running (`systemctl status polkit`). |
| **Display or touch needs 180° rotation for enclosure** | Enclosure mounts the 7" panel upside down | Add `dtoverlay=vc4-kms-dsi-waveshare-panel,7_0_inchH,rotation=180` (or configure rotation via `wlr-randr` / kernel panel orientation) and verify touch coordinates align. |
