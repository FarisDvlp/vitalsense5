# VitalSense5 — Team Onboarding & Full-Stack Integration Guide

**VitalSense5** is a portable, real-time ICU-style physiological monitor built on a **Raspberry Pi 5 (2 GB)** with a **Waveshare 7-inch `1280x720` capacitive touchscreen** and an **ESP32-S3-Zero** edge acquisition MCU. It acquires dual-wavelength PPG (`MAX30102`) and battery telemetry (`INA219`) at `200 Hz`, streams Newline-Delimited JSON (NDJSON) over UART, runs signal processing and ML inference in Python (`SciPy` / `NumPy` / `PPGEdgePipeline`), and renders a `1280x720` `PyQt6` kiosk UI.

This guide gives every sub-team (**Firmware**, **Algorithms/ML**, **Backend/DB**, **Frontend/RPi 5**) the end-to-end context, integration contracts, local run/test commands, and active pre-deployment priorities needed to collaborate safely.

---

## 1. Documentation Index (Where to Look)

| Document | Scope |
|---|---|
| [`project.md`](project.md) | System hardware BOM, communication overview, current software stack, and physiological output list. |
| [`firmware.md`](firmware.md) | Full ESP32-S3-Zero FreeRTOS spec, pinout, power-path diagram, I2C hot-plug logic, and NDJSON UART protocol. |
| [`algorithm_implementation.md`](algorithm_implementation.md) | `PPGEdgePipeline` architecture, 3-thread producer-consumer model, signal conditioning, and estimators (`RR`, `PRV`, `BP`). |
| [`FRONTEND_PLAN.md`](FRONTEND_PLAN.md) | `1280x720` PyQt6 screen/widget architecture, touchscreen ergonomics, and adapter integration contracts. |
| [`predeployment_checklist.md`](predeployment_checklist.md) | Field/pilot trial readiness audit (`P0` blockers, `P1` hardening, `P2` performance, incoming algorithm readiness, bench sign-off). |
| [`../README.md`](../README.md) | GitHub project showcase, UI screenshots, quick-start, and repository overview. |
| [`deprecated/`](deprecated/) | Archived planning docs (`DESIGN_GAP_REPORT.md`, `settings_plan.md`) kept for historical context only. |

---

## 2. End-to-End System Architecture & Data Flow

```mermaid
flowchart LR
    subgraph Edge["Edge Hardware (ESP32-S3-Zero)"]
        Clip["MAX30102 Finger Clip (I2C1 0x57)"] -->|400 kHz| Core1["Core 1: TaskSensorAcquisition (200 Hz)"]
        Onboard["MAX30102 On-Board (I2C0 0x57)"] -->|400 kHz| Core1
        INA["INA219 Battery Monitor (I2C0 0x40)"] -->|1 Hz| Core1
        Core1 -->|FreeRTOS Queue| Core0["Core 0: TaskUartComms"]
    end

    subgraph RPi5["Raspberry Pi 5 (Python 3.10+)"]
        Core0 -->|"UART1 GPIO43/44 -> /dev/ttyAMA0 @ 460800 8N1 NDJSON"| Serial["SerialVitalAdapter (Reader + Command TX)"]
        Serial -->|"r / ir (AC-normalized)"| WaveQ["Waveform Queue"]
        Serial -->|"ir (12,000 samples / 60s)"| Ring["IR Ring Buffer"]
        Ring -->|"Inference Worker"| Algo["PPGEdgePipeline (RR, PRV, BP)"]
        Algo -->|"VitalSnapshot"| Port["VitalDataPort"]
        WaveQ -->|"pop_waveform_samples @ 30 FPS"| UI["PyQt6 Kiosk UI (MainWindow)"]
        Port -->|"latest_vitals & device_status"| UI
        UI <-->|"SettingsPort (data/settings.json)"| JsonCfg["JsonSettingsStore"]
        UI <-->|"SystemControlPort"| SysCtrl["LinuxRPiSystemControl"]
        UI <-->|"PatientStorePort / SessionCommandPort"| Stores["SQLite + Compressed Raw PPG (Target)"]
    end
```

### Hardware Configuration Summary
- **Compute:** Raspberry Pi 5 (2 GB) running `PyQt6` + Python backend.
- **Display:** Waveshare 7-inch `1280x720` (H) capacitive touchscreen.
- **Edge MCU:** Waveshare `ESP32-S3-Zero` (`ESP32-S3FH4R2`, Dual-Core 240 MHz, 4 MB Flash, 2 MB Quad PSRAM).
- **Sensors:** Two `MAX30102` optical PPG sensors (Finger Clip on `I2C1` priority, On-Board on `I2C0` fallback; both `0x57`) + `INA219` high-side current/voltage monitor (`I2C0` `0x40`, `0.1 Ω` shunt).
- **Power:** `2S2P 18650` Li-Ion pack (`6.0 V` 0% – `8.4 V` 100%, `7000 mAh`), `TP5100` 2S charger, and `12 V` USB-C PD trigger.

---

## 3. Repository Layout

```text
VitalSense5/
├── README.md                              # Project showcase, screenshots, quick-start & doc hub
├── pyproject.toml                         # Python package config, dependencies, pytest settings
├── requirements.txt                       # Python runtime & dev dependencies
├── assets/
│   ├── fonts/                             # Bundled JetBrainsMono-*.ttf (6 weights)
│   └── icons/                             # SVG icons (vs5_logo, cloud, battery, dropdown_arrow)
├── docs/
│   ├── project.md                         # Hardware BOM & system specification
│   ├── firmware.md                        # ESP32-S3 firmware & UART NDJSON protocol spec
│   ├── algorithm_implementation.md        # PPGEdgePipeline & estimator technical guide
│   ├── FRONTEND_PLAN.md                   # 1280x720 UI architecture & contract boundaries
│   ├── TEAM_GUIDE.md                      # You are here: full-stack team context & integration guide
│   ├── predeployment_checklist.md         # Pilot-trial readiness blockers & optimization checklist
│   ├── images/                            # Tracked 1280x720 UI screenshots for README/docs
│   └── deprecated/                        # Archived historical design/planning docs
├── examples/
│   └── app_integration_example.py         # Standalone PPGEdgePipeline demo script
├── firmware/                              # PlatformIO C++ FreeRTOS project (esp32-s3-zero)
│   ├── platformio.ini
│   ├── include/                           # config.h, protocol_types.h, sensor_manager.h, power_monitor.h, uart_comms.h
│   ├── src/                               # main.cpp, sensor_manager.cpp, power_monitor.cpp, uart_comms.cpp
│   └── test/                              # test_firmware_logic.cpp
├── src/vitalsense5/
│   ├── main.py                            # CLI (--windowed/--kiosk, --mock/--serial, --dev) & create_app()
│   ├── contracts/                         # Protocol ports (ports.py) & immutable DTOs (models.py)
│   ├── adapters/                          # MockVitalDataAdapter, InMemory* stores, JsonSettingsStore, SystemControl
│   ├── backend/                           # SerialVitalAdapter (UART1 NDJSON + PPGEdgePipeline)
│   ├── algorithms/                        # PPGEdgePipeline, RREstimator, PRVEstimator, BPEstimator
│   ├── screens/                           # MainWindow, MainScreen, PatientScreen, SettingsScreen, NewPatientDialog
│   ├── widgets/                           # HeaderBar, VitalColumn, PPGCanvas, ActionButton, TouchScroll, VirtualKeyboard
│   └── theme/                             # Tokens, bundled font loader, QSS styles
└── tests/
    ├── unit/                              # Unit & integration tests (adapters, algorithms/serial, settings, nav, theme, widgets)
    └── e2e/                               # Tier 1–5 E2E tests & 1280x720 screenshot rubric
```

---

## 4. Sub-Team Ownership & Integration Contracts

All cross-layer integration in Python goes through **`src/vitalsense5/contracts/ports.py`** and **`src/vitalsense5/contracts/models.py`**, wired together in **`create_app(...)`** inside `src/vitalsense5/main.py`. **Do not edit UI widgets/screens to integrate backend or database logic** — implement the `Protocol` ports and inject them into `create_app(...)`.

### 4.1 Firmware Team (`firmware/`)
- **Platform:** PlatformIO (`espressif32`, `framework = arduino`), target `esp32-s3-devkitc-1` (`ESP32-S3FH4R2`).
- **Core Allocation:**
  - **Core 1 (`APP_CPU`):** `200 Hz` MAX30102 polling (`800 SPS` raw ADC with `SMP_AVE=4`), `500 ms` `I2C1` Finger Clip hot-plug probe (`0x57`), and `1 Hz` INA219 battery/SoC telemetry (`0x40`).
  - **Core 0 (`PRO_CPU`):** Drains FreeRTOS sample queue and streams NDJSON over **`UART1`** (`GPIO 43` TX, `GPIO 44` RX) at **`460800` baud `8N1`** to RPi 5 `/dev/ttyAMA0`. USB-C (`Serial`) is reserved for flashing and `115200` debug logs.
- **UART NDJSON Protocol:**
  - **Sample (`"type": "s"`, 200 Hz):** `{"type":"s","seq":...,"ts":...,"r":...,"ir":...,"src":"clip"|"onboard","f":1|0}`
  - **Telemetry (`"type": "t"`, 1 Hz):** `{"type":"t","up":...,"src":...,"clip":...,"ob":...,"f":...,"v":...,"i":...,"soc":...,"chg":...,"drp":...}`
  - **Commands (RPi 5 -> ESP32-S3):** `set_sensor_mode`, `set_led_current`, `set_ir_threshold`, `reset_sensor`, `get_status` (returns `"ack"` / `"err"`).
- **Deep Dive:** See [`firmware.md`](firmware.md).

### 4.2 Algorithms & ML Team (`src/vitalsense5/algorithms/`)
- **Entrypoint:** `PPGEdgePipeline(fs=200.0, use_pure_python=True)` in `src/vitalsense5/algorithms/core/edge_pipeline.py`.
- **Input:** `60 s` (`12,000` samples) of raw IR PPG at `200.0 Hz` + patient demographics dict (`{"age", "height", "weight", "gender"}` where `gender` is `1.0` Male / `0.0` Female, converted by `patient_record_to_demographics()` in `serial_vital_adapter.py`).
- **Outputs:**
  - `rr`: Respiratory Rate (`rr_bpm`) via `RREstimator`.
  - `prv`: Pulse Rate Variability (`rmssd`, `mean_ppi` -> BPM) via `PRVEstimator`.
  - `bp`: Systolic & Diastolic Blood Pressure (`sbp_mmHg`, `dbp_mmHg`) via `BPEstimator` (pure-Python tree models in `algorithms/blood_pressure/models/*.json`).
- **Active Gaps:** `SerialVitalAdapter` still leaves `spo2_percent` and `pi_percent` as `None` (UI renders `--`), and incoming replacement `BP`, `PRV`, and `RR` algorithms are tracked in [`predeployment_checklist.md`](predeployment_checklist.md#6-new-algorithm-integration-readiness-incoming-bp-prv--rr).
- **Deep Dive:** See [`algorithm_implementation.md`](algorithm_implementation.md).

### 4.3 Backend, Persistence & OS Control (`src/vitalsense5/backend/`, `adapters/`, `contracts/`)
- **Implemented:**
  - `SerialVitalAdapter` (`backend/serial_vital_adapter.py`): Implements `VitalDataPort`, `HardwareCommandPort`, and `DiagnosticsPort`.
  - `JsonSettingsStore` (`adapters/settings_store.py`): Atomic JSON persistence (`data/settings.json`) implementing `SettingsPort` for all User & Developer settings (`SettingsScreen`).
  - `LinuxRPiSystemControl` / `DesktopMockSystemControl` (`adapters/system_control.py`): Implements `SystemControlPort` (backlight/dimmer brightness, reboot/shutdown, app restart/exit, serial port discovery).
  - `NoOpAlarmAudio` (`adapters/system_control.py`): Placeholder `AlarmAudioPort` (pilot trials use visual-only alarms).
- **Currently Mocked (In-Memory):** `src/vitalsense5/adapters/memory_stores.py` provides:
  - `InMemoryPatientStore` (`PatientStorePort`)
  - `MockSessionCommandHandler` (`SessionCommandPort` — `toggle_recording()`)
- **How to Plug In Production DB:** Implement `PatientStorePort` and `SessionCommandPort` (local-first `SQLite` + compressed `.csv.gz`/`.ndjson.gz` raw PPG session storage) and pass them to `create_app(...)` in `src/vitalsense5/main.py`.

### 4.4 Frontend & RPi 5 UI Team (`src/vitalsense5/screens/`, `widgets/`, `theme/`)
- **Fixed Resolution:** `1280x720` (`--windowed` on PC, `--kiosk` frameless fullscreen on RPi 5; `F11` toggles fullscreen).
- **UI Polling:** `MainWindow` polls `VitalDataPort` (and `DiagnosticsPort` at 1 Hz when open) every `tick_ms` (`33 ms` default / ~30 FPS).
- **Settings Architecture:** `SettingsScreen` provides 4 clinical `USER` categories (`Sensor`, `Clinical Alarms`, `Waveform`, `Display & Power`) and 5 `DEVELOPER` categories (`ESP32 Hardware`, `Data Source`, `Pipeline`, `Diagnostics`, `Commissioning`) unlocked by tapping the `"Settings"` title 5 times (or launching with `--dev` / `--mock`).
- **Touchscreen Ergonomics:** Custom `TouchScrollArea` (`>= 8 px` drag-vs-tap threshold) and in-app `VirtualKeyboardOverlay` (QWERTY + Numpad) so no external mouse/keyboard is needed in production.
- **Fonts & Assets:** Bundled `JetBrainsMono-*.ttf` and SVG icons in `assets/` are loaded at startup via `load_bundled_fonts()`.
- **Deep Dive:** See [`FRONTEND_PLAN.md`](FRONTEND_PLAN.md).

---

## 5. Active Team Priorities (Pre-Deployment Pilot Roadmap)

All deployment blockers, hardening tasks, performance optimizations, and hardware bench sign-off criteria are tracked in **[`predeployment_checklist.md`](predeployment_checklist.md)**. Top priorities:

1. **P0 — Local-First SQLite + Raw PPG Persistence:** Replace `InMemoryPatientStore` and `MockSessionCommandHandler` with SQLite + compressed raw PPG session files, and flush active recordings cleanly on shutdown/`SIGTERM`.
2. **P0 — Sensor Signal Integrity:** Verify/correct `MAX30102` raw optical polarity before SQI skewness gating, fix 1 Hz telemetry `"f": 0` bypassing 250 ms finger-off debounce, and wire `SpO2` + `PI` in `SerialVitalAdapter`.
3. **P0 — Clinical Safety & RPi 5 Provisioning:** Remove silent mock fallback when `--serial` fails, add startup disconnect timeout, create `systemd` / `udev` / `polkit` deployment files, and hide kiosk cursor (`BlankCursor`).
4. **P1/P2 — Reliability & Performance:** Low-battery auto-shutdown, non-blocking UART command dispatch, QSS diffing on the 30 Hz UI loop, `PPGCanvasWidget` grid caching, and DSP deduplication.

---

## 6. Quick-Start: Local Setup, Run & Test Commands

### Windows Python Warning
> Always invoke **`python`** (or `py -3.14`) — **never bare `py`**, which can launch free-threaded `python3.14t.exe` without `PyQt6`.

### Install & Run UI Locally (No Hardware Required)
```powershell
python -m pip install -r requirements.txt
$env:PYTHONPATH = "src"

# 1280x720 desktop window with simulated PPG & vitals (Developer Mode unlocked):
python -m vitalsense5 --windowed --mock

# Fullscreen kiosk preview (press F11 to toggle):
python -m vitalsense5 --kiosk --mock

# Live UART serial mode (with Developer Mode unlocked):
python -m vitalsense5 --windowed --serial --serial-port COM3 --baudrate 460800 --dev
```

### Run Python Tests (Headless)
```powershell
$env:QT_QPA_PLATFORM = "offscreen"

# Unit tests:
python -m pytest tests/unit -v

# Full suite (unit + E2E + 1280x720 screenshot rubric):
python -m pytest

# Regenerate 1280x720 screenshots manually:
python -m tests.e2e.screenshot_rubric --out artifacts/screenshots
```

### Build & Flash ESP32-S3 Firmware (PlatformIO)
```powershell
cd firmware
pio run                  # Compile firmware
pio run -t upload        # Flash ESP32-S3-Zero over USB-C
pio device monitor       # 115200 baud USB CDC debug logs
```
