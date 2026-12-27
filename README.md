<div align="center">

<img src="assets/icons/vs5_logo.svg" alt="VitalSense5 Logo" width="88" />

# VitalSense5

**Portable, Real-Time ICU-Style Photoplethysmography (PPG) Vital Sign Monitor**  
*ESP32-S3 Dual-Core Edge Acquisition · 200 Hz NDJSON UART Stream · Edge ML Pipeline · 1280×720 PyQt6 Touchscreen Kiosk*

[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?style=for-the-badge&logo=python&logoColor=white)](pyproject.toml)
[![PyQt6](https://img.shields.io/badge/UI-PyQt6%201280x720-41CD52?style=for-the-badge&logo=qt&logoColor=white)](docs/FRONTEND_PLAN.md)
[![Raspberry Pi 5](https://img.shields.io/badge/Host-Raspberry%20Pi%205-A22846?style=for-the-badge&logo=raspberrypi&logoColor=white)](docs/project.md)
[![ESP32-S3 PlatformIO](https://img.shields.io/badge/MCU-ESP32--S3%20FreeRTOS-E7352C?style=for-the-badge&logo=espressif&logoColor=white)](docs/firmware.md)
[![License: MIT](https://img.shields.io/badge/License-MIT-226DAA?style=for-the-badge)](LICENSE)

[Overview](#-highlights) • [UI Showcase](#-ui-showcase) • [Architecture](#-system-architecture) • [Hardware](#-hardware-configuration) • [Quick Start](#-quick-start) • [Documentation](#-documentation-hub)

</div>

---

## ✨ Highlights

- **Real-Time 5-Parameter ICU Bedside Display:** Monitors **PRV (`RMSSD`)**, **Respiratory Rate (`RR`)**, **Perfusion Index (`PI`)**, **SpO2**, and **Blood Pressure (`SYS`/`DIA` + `PR`)** alongside a live `200 Hz` ring-buffered PPG ICU sweep trace (`PPGCanvasWidget`).
- **Dual-Core ESP32-S3 Edge Firmware:** FreeRTOS `Core 1` drains `MAX30102` FIFO at native `200 Hz` (`800 SPS` / `4×` hardware average) with **automatic Finger Clip (`I2C1`) -> On-Board (`I2C0`) hot-plug fallback** and `INA219` `2S2P` battery SoC telemetry; `Core 0` streams NDJSON over `460800` baud `UART1` and handles runtime commands.
- **Pure-Python Edge DSP & ML Pipeline:** `PPGEdgePipeline` executes quality gating (`SQI`), zero-phase Butterworth bandpass filtering (`0.5–8.0 Hz`), `RREstimator`, `PRVEstimator`, and pure-Python JSON gradient-boosted tree inference (`BPEstimator`)—no native ARM XGBoost build required.
- **Touchscreen-First `1280×720` Kiosk UX:** Built for a Waveshare 7" capacitive touchscreen without mouse or keyboard—featuring `TouchScrollArea` (`>=8 px` drag-vs-tap discrimination), an in-app QWERTY/Numpad `VirtualKeyboardOverlay`, `JetBrains Mono` typography, and `>=44 px` touch targets.
- **Two-Tier `SettingsScreen` & Clean Integration Contracts:** Clinical **USER** controls (`Sensor`, `Clinical Alarms`, `Waveform`, `Display & Power`) plus a 5-tap / PIN-gated **DEVELOPER** workspace (`ESP32 Hardware`, `Data Source`, `Pipeline`, `Diagnostics`, `Commissioning`) backed by atomic `JsonSettingsStore` and strict `Protocol` ports.

---

## 📸 UI Showcase

<div align="center">
  <img src="docs/images/main_screen.png" alt="VitalSense5 Main Monitoring Screen" width="880" />
  <br />
  <sub><b>Main Monitoring Screen (1280×720)</b> — 5 vital columns, live 200 Hz PPG sweep trace, active patient & battery/UART header, and recording timer</sub>
</div>

<br />

<details>
<summary><b>Browse all 1280×720 screens (Patient Management, On-Screen Keyboard & User/Developer Settings)</b></summary>
<br />

| Patient List (`PatientScreen`) | Add / Edit Patient (`NewPatientDialog`) |
| :---: | :---: |
| <img src="docs/images/patient_screen.png" alt="Patient Screen" width="420" /> | <img src="docs/images/new_patient_dialog.png" alt="New Patient Dialog" width="420" /> |
| *Touch-scrollable patient cards, selection highlight, CRUD actions* | *Demographics form with Gender popover & clinical validation* |

| Touch Keyboard Collision Avoidance | User & Developer Settings (`SettingsScreen`) |
| :---: | :---: |
| <img src="docs/images/new_patient_keyboard.png" alt="Virtual Keyboard Overlay" width="420" /> | <img src="docs/images/settings_user_screen.png" alt="User Settings Screen" width="420" /> |
| *In-app QWERTY / Numpad overlay with automatic modal shift* | *Bedside clinical controls (`TOGGLE`, `DROPDOWN`, `STEPPER`)* |

<div align="center">
  <img src="docs/images/settings_dev_screen.png" alt="Developer Settings & Live Diagnostics" width="640" />
  <br />
  <sub><b>Developer Mode (`5× tap` unlock)</b> — ESP32 LED current tuning, adapter switching, pipeline config & 1 Hz live diagnostics</sub>
</div>

</details>

---

## 🧠 System Architecture

```mermaid
flowchart LR
    subgraph Edge["Edge Acquisition — ESP32-S3-Zero (FreeRTOS)"]
        Clip["MAX30102 Finger Clip<br/>I2C1 · 0x57 (Priority)"] -->|400 kHz| Core1["Core 1 (APP_CPU)<br/>200 Hz FIFO + 500 ms Hot-Plug"]
        Onboard["MAX30102 On-Board<br/>I2C0 · 0x57 (Fallback)"] -->|400 kHz| Core1
        INA["INA219 Shunt Monitor<br/>I2C0 · 0x40 · 0.1 Ω"] -->|1 Hz SoC| Core1
        Core1 -->|FreeRTOS Queue| Core0["Core 0 (PRO_CPU)<br/>NDJSON TX & Cmd RX"]
    end

    subgraph RPi5["Raspberry Pi 5 (2 GB) — Python 3.10+"]
        Core0 -->|"UART1 (460800 8N1)<br/>/dev/ttyAMA0 NDJSON"| Serial["SerialVitalAdapter<br/>(Reader + Cmd TX)"]
        Serial -->|"AC Waveform"| WaveQ["Waveform Batch"]
        Serial -->|"60s IR Ring (12,000 pts)"| Algo["PPGEdgePipeline<br/>SQI · RR · PRV · BP"]
        Algo -->|"VitalSnapshot"| UI["PyQt6 Kiosk Shell<br/>1280×720 MainWindow"]
        WaveQ -->|"30 FPS"| UI
        UI <-->|"SettingsPort"| Cfg["JsonSettingsStore<br/>data/settings.json"]
        UI <-->|"SystemControlPort"| Sys["LinuxRPiSystemControl"]
        UI <-->|"PatientStorePort /<br/>SessionCommandPort"| Store["SQLite / Local Storage<br/>(Target Pilot Adapter)"]
    end
```

### Physiological Signals & Integration Status

| Parameter | Unit | Backend / Algorithm Source | UI Status |
|---|---|---|---|
| **PRV (`RMSSD`)** & **Pulse Rate** | `ms` / `BPM` | `PRVEstimator` (Pan-Tompkins + time/freq domain) | Active |
| **Respiratory Rate (`RR`)** | `brpm` | `RREstimator` (4 RIVs + spectral fusion) | Active |
| **Blood Pressure (`SYS` / `DIA`)** | `mmHg` | `BPEstimator` (pure-Python JSON GBDT models) | Active |
| **SpO2** & **Perfusion Index (`PI`)** | `%` | Contracted in `VitalSnapshot` | Pending wiring in `SerialVitalAdapter` |
| **Live PPG Waveform** | Normalized AC | `SerialVitalAdapter` (`200 Hz`) / `MockVitalDataAdapter` | Active (`10s` ICU sweep) |

---

## 🔧 Hardware Configuration

| Subsystem | Component | Specification |
|---|---|---|
| **Host Computer** | Raspberry Pi 5 | 2 GB RAM, Raspberry Pi OS (Wayland / X11 kiosk) |
| **Display** | Waveshare 7-inch LCD (H) | `1280×720` capacitive touchscreen (`1:1` native scaling) |
| **Edge MCU** | Waveshare ESP32-S3-Zero | `ESP32-S3FH4R2` dual-core 240 MHz, 4 MB Flash, 2 MB PSRAM |
| **Optical Sensors** | `2× MAX30102` PPG | Dual hardware I2C buses (`0x57`), 800 SPS / `SMP_AVE=4` (`200 Hz`) |
| **Power Monitoring** | `INA219` + `TP5100` + `12V PD` | High-side `0.1 Ω` shunt (`0x40`), `2S2P 18650` (`8.4 V`, `7000 mAh`) |

---

## 🚀 Quick Start

### 1. Prerequisites & Installation

> **Windows Note:** Always invoke **`python`** (or `py -3.14`) — avoid bare `py`, which can launch free-threaded `python3.14t.exe` without `PyQt6`.

```powershell
# Clone and install Python dependencies
git clone https://github.com/FarisDvlp/vitalsense5.git
cd vitalsense5
python -m pip install -r requirements.txt

# Optional editable install (or run directly with PYTHONPATH=src)
python -m pip install -e . --no-build-isolation
```

### 2. Run the Application

```powershell
$env:PYTHONPATH = "src"

# Desktop 1280x720 window with simulated PPG & vitals (Developer Mode unlocked):
python -m vitalsense5 --windowed --mock

# Fullscreen kiosk preview (press F11 to toggle windowed/fullscreen):
python -m vitalsense5 --kiosk --mock

# Live ESP32-S3 serial telemetry (Windows COM port example):
python -m vitalsense5 --windowed --serial --serial-port COM3 --baudrate 460800 --dev
```

<details>
<summary><b>Raspberry Pi 5 Kiosk Launch & Standalone Algorithm Demo</b></summary>

```bash
# Raspberry Pi 5 (Wayland / X11 kiosk mode with hardware UART0 on /dev/ttyAMA0):
QT_QPA_PLATFORM=wayland PYTHONPATH=src python3 -m vitalsense5 --kiosk --serial

# Run the standalone PPGEdgePipeline signal-processing demo:
PYTHONPATH=src python3 examples/app_integration_example.py
```

</details>

### 3. Build & Flash ESP32-S3 Firmware (PlatformIO)

```bash
cd firmware
pio run                  # Build firmware for esp32-s3-zero
pio run -t upload        # Flash over USB-C CDC
pio device monitor       # Open 115200 baud debug monitor
```

### 4. Run Tests & Screenshot Rubric

```powershell
$env:QT_QPA_PLATFORM = "offscreen"

# Run full unit + E2E test suite (259 tests):
python -m pytest

# Run unit tests only:
python -m pytest tests/unit -v

# Regenerate all 6 1280x720 UI screenshots to artifacts/screenshots/:
python -m tests.e2e.screenshot_rubric --out artifacts/screenshots
```

---

## 📁 Repository Structure

```text
VitalSense5/
├── README.md                              # Project showcase, quick-start & doc hub
├── LICENSE                                # MIT License
├── pyproject.toml                         # Package metadata, dependencies & pytest config
├── requirements.txt                       # Python runtime & dev dependencies
├── assets/
│   ├── fonts/                             # Bundled JetBrainsMono-*.ttf (6 weights)
│   └── icons/                             # vs5_logo.svg, cloud.svg, battery.svg, dropdown_arrow.svg
├── docs/
│   ├── project.md                         # Hardware BOM & system architecture spec
│   ├── software.md                        # Raspberry Pi 5 software architecture & subsystem overview
│   ├── firmware.md                        # ESP32-S3 FreeRTOS & NDJSON protocol spec
│   ├── algorithm_implementation.md        # PPGEdgePipeline DSP & ML estimators guide
│   ├── FRONTEND_PLAN.md                   # 1280x720 PyQt6 UI & Protocol contract spec
│   ├── TEAM_GUIDE.md                      # Full-stack onboarding & integration guide
│   ├── predeployment_checklist.md         # Pilot-trial readiness & P0/P1/P2 audit
│   ├── images/                            # Tracked 1280x720 UI screenshots
│   └── deprecated/                        # Archived historical planning/audit docs
├── examples/
│   └── app_integration_example.py         # Standalone PPGEdgePipeline demo script
├── firmware/                              # PlatformIO ESP32-S3-Zero C++ FreeRTOS firmware
│   ├── platformio.ini
│   ├── include/                           # config.h, protocol_types.h, sensor_manager.h, power_monitor.h, uart_comms.h
│   ├── src/                               # main.cpp, sensor_manager.cpp, power_monitor.cpp, uart_comms.cpp
│   └── test/                              # test_firmware_logic.cpp
├── src/vitalsense5/
│   ├── main.py                            # CLI & create_app() dependency-injection bootstrap
│   ├── contracts/                         # Pure-Python DTOs (models.py) & Protocol ports (ports.py)
│   ├── adapters/                          # MockVitalDataAdapter, InMemory*, JsonSettingsStore, SystemControl
│   ├── backend/                           # SerialVitalAdapter (UART1 NDJSON + PPGEdgePipeline)
│   ├── algorithms/                        # core/, respiratory_rate/, HRV/, blood_pressure/
│   ├── screens/                           # MainWindow, MainScreen, PatientScreen, SettingsScreen, NewPatientDialog
│   ├── widgets/                           # StatusHeaderBar, VitalColumn, PPGCanvas, ActionButton, TouchScroll, VirtualKeyboard
│   └── theme/                             # Design tokens, bundled font loader, QSS builders
└── tests/
    ├── unit/                              # Unit & integration tests
    └── e2e/                               # Tier 1–5 E2E suite & 1280x720 screenshot rubric
```

---

## 📚 Documentation Hub

| Document | Description |
|---|---|
| [`docs/project.md`](docs/project.md) | Hardware BOM, dual-bus communication, software stack, and physiological output summary. |
| [`docs/software.md`](docs/software.md) | Raspberry Pi 5 software architecture, hexagonal contracts, threading, DSP/ML pipeline, storage & UI overview. |
| [`docs/TEAM_GUIDE.md`](docs/TEAM_GUIDE.md) | End-to-end onboarding guide for Firmware, Algorithms, Backend/DB, and Frontend sub-teams. |
| [`docs/FRONTEND_PLAN.md`](docs/FRONTEND_PLAN.md) | `1280×720` `PyQt6` layout tokens, screen/modal hierarchy, touchscreen ergonomics, and `Protocol` ports. |
| [`docs/firmware.md`](docs/firmware.md) | ESP32-S3-Zero FreeRTOS dual-core architecture, wiring table, INA219 SoC curve, and NDJSON UART spec. |
| [`docs/algorithm_implementation.md`](docs/algorithm_implementation.md) | 3-thread ingestion model, SQI quality gating, Butterworth conditioning, and `RR`/`PRV`/`BP` estimators. |
| [`docs/predeployment_checklist.md`](docs/predeployment_checklist.md) | Field/pilot trial readiness audit covering `P0` blockers, `P1` hardening, `P2` optimizations, and bench sign-off. |
| [`docs/deprecated/`](docs/deprecated/) | Historical design gap audit (`DESIGN_GAP_REPORT.md`) and completed settings rollout plan (`settings_plan.md`). |
