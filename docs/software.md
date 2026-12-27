# VitalSense5 — Raspberry Pi 5 Software Architecture & Overview

**Target Host:** Raspberry Pi 5 (2 GB RAM, Raspberry Pi OS Wayland / X11 Kiosk, Waveshare 7-inch `1280×720` Capacitive Touchscreen)  
**Runtime Stack:** Python 3.10+, `PyQt6`, `PySerial`, `NumPy` / `SciPy`, `SQLite3` (WAL mode) in [`src/vitalsense5/`](../src/vitalsense5/)  
**Hardware Counterpart:** ESP32-S3-Zero FreeRTOS Firmware ([`firmware.md`](firmware.md)) over `460800` baud `8N1` UART NDJSON (`/dev/ttyAMA0`)  
**Related Documents:** [`project.md`](project.md) · [`firmware.md`](firmware.md) · [`FRONTEND_PLAN.md`](FRONTEND_PLAN.md) · [`algorithm_implementation.md`](algorithm_implementation.md) · [`RPi5_guide.md`](RPi5_guide.md) · [`predeployment_checklist.md`](predeployment_checklist.md)

---

## 1. System Role & Scope

This document describes the **Raspberry Pi 5 host application** (`src/vitalsense5/`), acting as the software companion to [`firmware.md`](firmware.md). In VitalSense5's split edge architecture, the ESP32-S3-Zero handles deterministic hardware I2C polling (`MAX30102` @ 200 Hz, `INA219` battery telemetry, hot-plug switching), while the Raspberry Pi 5 software owns everything above the UART link:

| Software Responsibility | Primary Module(s) | Summary |
|---|---|---|
| **Ingestion & Transport** | [`serial_vital_adapter.py`](../src/vitalsense5/backend/serial_vital_adapter.py) | Non-blocking `460800` baud NDJSON UART reader, sequence-drop tracking, finger-off debounce, and bidirectional command/ACK TX. |
| **Real-Time Waveform Conditioning** | [`serial_vital_adapter.py`](../src/vitalsense5/backend/serial_vital_adapter.py) · [`ppg_canvas.py`](../src/vitalsense5/widgets/ppg_canvas.py) | Per-sample `O(1)` DF2T Butterworth bandpass + adaptive envelope normalization feeding a 60 Hz polled `10 s` ICU sweep canvas. |
| **Physiological DSP & ML Inference** | [`edge_pipeline.py`](../src/vitalsense5/algorithms/core/edge_pipeline.py) · [`oximetry_bridge.py`](../src/vitalsense5/backend/oximetry_bridge.py) | Signal quality gating (`SQI`), shared fiducial extraction, `RR`, `PRV` (7 metrics + `BPM`), pure-Python JSON `BP` (`SBP`/`DBP`), plus `10 s` `PI`/`SpO2` oximetry. |
| **Bedside Touchscreen Kiosk UI** | [`screens/`](../src/vitalsense5/screens/) · [`widgets/`](../src/vitalsense5/widgets/) · [`theme/`](../src/vitalsense5/theme/) | `1280×720` touch-first `PyQt6` interface with non-blocking modals, in-app QWERTY/Numpad overlay, and User/Developer settings. |
| **Local-First Storage & Auth** | [`storage/`](../src/vitalsense5/storage/) · [`settings_store.py`](../src/vitalsense5/adapters/settings_store.py) | Thread-safe SQLite WAL database (users, sessions, patients, measurements, sync outbox), PBKDF2 authentication, and atomic `settings.json`. |
| **System Control & Outbound Sync** | [`system_control.py`](../src/vitalsense5/adapters/system_control.py) · [`cloud_sync.py`](../src/vitalsense5/backend/cloud_sync.py) | Linux backlight/DDC brightness, `systemctl` power actions, `esptool` firmware flashing, low-battery safety shutdown, and asynchronous outbox sync. |

> **Scope Boundary:** ESP32-S3 FreeRTOS tasks, I2C register programming, and `INA219` power-path math are specified in [`firmware.md`](firmware.md). External cloud/web dashboards are outside this document; from the RPi 5 software perspective, remote synchronization is an optional outbound HTTP boundary handled by `CloudSyncWorker`.

---

## 2. Architectural Style — Hexagonal (Ports & Adapters)

VitalSense5 isolates the `PyQt6` presentation layer from hardware, storage, OS control, and simulation backends using a **Hexagonal (Ports & Adapters)** architecture defined in [`src/vitalsense5/contracts/`](../src/vitalsense5/contracts/):

- **Ports ([`ports.py`](../src/vitalsense5/contracts/ports.py)):** `@runtime_checkable` Python `Protocol` interfaces specifying every external capability required by the UI.
- **Domain Models ([`models.py`](../src/vitalsense5/contracts/models.py)):** Frozen dataclasses and enums (`VitalSnapshot`, `WaveformBatch`, `DeviceStatus`, `DiagnosticsSnapshot`, `PatientRecord`, `SettingDefinition`, `AlarmThresholds`, etc.) passed across boundaries as immutable snapshots.
- **Composition Root ([`main.py`](../src/vitalsense5/main.py)):** `create_app()` wires either **production adapters** (`SerialVitalAdapter`, `SQLite*`, `JsonSettingsStore`, `LinuxRPiSystemControl`, `CloudSyncWorker`) or **development/test adapters** (`MockVitalDataAdapter`, `InMemory*`, `DesktopMockSystemControl`) without changing any screen or widget code.

```mermaid
flowchart TB
    subgraph UI["Presentation Layer — PyQt6 (1280x720 Kiosk)"]
        MW["MainWindow (Shell, Polling Timer, Modals, Keyboard)"]
        SC["Screens: LoginScreen, MainScreen, PatientScreen, SettingsScreen"]
        WG["Widgets: StatusHeaderBar, VitalColumnWidget, PPGCanvasWidget, TouchScrollArea"]
        MW --> SC
        SC --> WG
    end

    subgraph Contracts["Contracts Layer — src/vitalsense5/contracts/"]
        P1["VitalDataPort / HardwareCommandPort / DiagnosticsPort"]
        P2["PatientStorePort / SessionCommandPort / AuthPort"]
        P3["SettingsPort / SystemControlPort / AlarmAudioPort / SimulationControlPort"]
    end

    subgraph Prod["Production Adapters (Raspberry Pi 5)"]
        SER["SerialVitalAdapter + PPGEdgePipeline + OximetryWindowEstimator"]
        SQL["SQLiteDatabase (WAL) + SQLiteAuthStore / PatientStore / SessionHandler"]
        CFG["JsonSettingsStore (data/settings.json)"]
        SYS["LinuxRPiSystemControl (/sys/class/backlight, systemctl, esptool)"]
        CLD["CloudSyncWorker (Outbound /api/sync/batch)"]
    end

    subgraph Dev["Development & Test Adapters"]
        MCK["MockVitalDataAdapter + InMemory* Stores + DesktopMockSystemControl"]
    end

    UI --> Contracts
    P1 -.-> SER
    P2 -.-> SQL
    P3 -.-> CFG
    P3 -.-> SYS
    SQL --> CLD
    Contracts -.-> Dev
```

### 2.1 Contract Ports & Primary Implementations

| Port (`Protocol`) | Responsibility | Production Implementation | Dev / Test Implementation |
|---|---|---|---|
| `VitalDataPort` | Lifecycle (`start`/`stop`), `latest_vitals()`, `pop_waveform_samples()`, `device_status()` | `SerialVitalAdapter` | `MockVitalDataAdapter` |
| `HardwareCommandPort` | Runtime UART commands (`set_sensor_mode`, `set_led_current`, `set_ir_threshold`, `reset_sensor`, `get_status`) + pipeline & alarm reconfiguration | `SerialVitalAdapter` | `MockVitalDataAdapter` |
| `DiagnosticsPort` | 1 Hz `DiagnosticsSnapshot` (UART drops, raw Red/IR, buffer fill, SQI, latency) | `SerialVitalAdapter` | `MockVitalDataAdapter` |
| `SimulationControlPort` | Optional synthetic waveform/fault profile switching (`normal`, `warning`, `critical`, `finger_off`, etc.) | *(Not implemented in Serial)* | `MockVitalDataAdapter` |
| `PatientStorePort` | Patient CRUD and active patient selection | `SQLitePatientStore` | `InMemoryPatientStore` |
| `SessionCommandPort` | Session lifecycle (`start`, `finish`, `cancel`, `restart`), `save_snapshot()`, `toggle_recording()` | `SQLiteSessionCommandHandler` | `MockSessionCommandHandler` |
| `AuthPort` | Operator/Admin login, persistent session restore, user creation & activation | `SQLiteAuthStore` | `InMemoryAuthStore` |
| `SettingsPort` | Typed schema listing, value lookup/update, reset to defaults | `JsonSettingsStore` | `InMemorySettingsStore` |
| `SystemControlPort` | Backlight brightness, reboot/shutdown, app restart/exit, serial discovery, ESP32 flashing | `LinuxRPiSystemControl` | `DesktopMockSystemControl` |
| `AlarmAudioPort` | Audible clinical alarm notification hook (visual-only `NoOpAlarmAudio` in pilot) | `NoOpAlarmAudio` | `NoOpAlarmAudio` |

---

## 3. Concurrency Model & End-to-End Data Flow

To keep the `1280×720` touch UI smooth (`~60 Hz` polling) while running `200 Hz` serial ingestion and multi-second `SciPy`/ML inference without dropping UART frames, `SerialVitalAdapter`, `MainWindow`, and `CloudSyncWorker` cooperate across **four runtime threads** protected by `threading.Lock` / `RLock`:

```mermaid
flowchart LR
    ESP["ESP32-S3 UART1 (460800 8N1 NDJSON)"] -->|"s (200 Hz), t (1 Hz), ack/err"| T1

    subgraph T1["Thread 1: vitalsense5-uart-reader"]
        PARSE["Parse JSON & Track seq Drops"]
        DEB["Finger-Off Debounce (>250 ms)"]
        NORM["O(1) DF2T Bandpass + Envelope Normalizer"]
        RING["60s Rolling Buffers (ir, red, ts: 12,000 pts)"]
        PARSE --> DEB --> NORM --> WQ["_waveform_queue (10s deque)"]
        DEB --> RING
    end

    subgraph T2["Thread 2: vitalsense5-pipeline-worker"]
        WARM["Warm-up >=5s BPM & >=10s PI/SpO2 (2.0s cadence)"]
        DROP["Drop Gate (<5% seq loss)"]
        PIPE["PPGEdgePipeline (RR, PRV, BP) + OximetryWindowEstimator"]
        SNAP["Update VitalSnapshot + AlarmLevel"]
        WARM --> DROP --> PIPE --> SNAP
    end

    subgraph T3["Thread 3: Qt Main / UI Thread (QTimer 16 ms)"]
        POLL["pop_waveform_samples() + latest_vitals() + device_status()"]
        CANVAS["PPGCanvasWidget (10s Ring + 0.25s Sweep Gap)"]
        COLS["5 Vital Columns + StatusHeaderBar + Safety Checks"]
        POLL --> CANVAS
        POLL --> COLS
    end

    subgraph T4["Thread 4: vitalsense5-cloud-sync (5.0s Poll)"]
        OUTBOX["SQLite sync_outbox (pending rows)"]
        HTTP["POST /api/sync/batch"]
        OUTBOX --> HTTP
    end

    RING -->|"numpy snapshot"| T2
    WQ -->|"WaveformBatch"| POLL
    SNAP -->|"VitalSnapshot"| POLL
    T3 -->|"SAVE / Patient / Session"| OUTBOX
```

1. **`vitalsense5-uart-reader` (`SerialVitalAdapter._reader_loop`):** Continuously reads `\n`-delimited JSON from `/dev/ttyAMA0` (or configured port). On `"type": "s"` (`200 Hz`), it checks `seq` continuity, applies `> 250 ms` (`50`-sample) finger-off debouncing, pushes one AC-normalized sample (`Red (AC)`, `IR (AC)`, or `Filtered IR`) into `_waveform_queue`, and appends raw `IR`, `Red`, and `ts` to `60 s` rolling deques (`12,000` samples). On `"type": "t"` (`1 Hz`), it refreshes battery voltage, current, SoC, charging flag, active sensor source, and ESP32 uptime/queue-drop counters. On `"ack"`/`"err"`, it unblocks waiting synchronous command calls.
2. **`vitalsense5-pipeline-worker` (`SerialVitalAdapter._inference_loop`):** Executes `PPGEdgePipeline.warmup()` once at startup to pre-warm SciPy caches. While a finger is present, it delivers **fast warm-up vitals** every `2.0 s` (`BPM` at `>= 5 s`, `PI` and `SpO2` at `>= 10 s`) and switches to **full physiological inference** every `5.0 s` (`inference_interval_s`, configurable `0.5–60 s`) once calibrated (`calibration_seconds = 20.0 s`, growing up to `60.0 s` rolling window).
3. **Qt Main Thread (`MainWindow._on_poll_tick` at `tick_ms = 16 ms`):** Pops new waveform points into `PPGCanvasWidget`, refreshes the 5 vital columns, updates clinical alarm colors, refreshes `StatusHeaderBar`, drives recording elapsed timers, and evaluates battery safety thresholds. A secondary `1000 ms` `QTimer` (`_diag_timer`) refreshes `DiagnosticsSnapshot` when Developer Diagnostics is active.
4. **`vitalsense5-cloud-sync` (`CloudSyncWorker._run_loop`):** Polls `sync_outbox` every `5.0 s` when cloud sync is enabled, transmitting pending records to `<cloud_server_url>/api/sync/batch` without blocking UI or serial I/O.
5. **Transient `vitalsense5-hw-sync` Thread:** Spawned once whenever UART connects (and `_hw_sync_pending` is set) to push persisted ESP32 settings (`sensor.mode`, `led_red_pa`, `led_ir_pa`, `ir_threshold`) upon receiving the first valid `"s"` or `"t"` packet.

---

## 4. Signal Processing & Physiological Inference Pipeline

`SerialVitalAdapter` combines two complementary processing paths to produce all bedside physiological parameters from the raw 18-bit `MAX30102` Red (`660 nm`) and IR (`880 nm`) streams:

### 4.1 `PPGEdgePipeline` — Single-Pass IR Conditioning & Multi-Parameter Inference

Implemented in [`src/vitalsense5/algorithms/core/edge_pipeline.py`](../src/vitalsense5/algorithms/core/edge_pipeline.py), `PPGEdgePipeline` avoids redundant filtering and beat detection by computing shared intermediates once per window:

1. **Sanity & Rate Validation:** Checks buffer finiteness, non-flatline variance, minimum duration (`min_window_sec = 15.0 s`, typically `20–60 s` from `SerialVitalAdapter`), and effective sample rate (`estimate_effective_sample_rate()` from MCU timestamps).
2. **Single-Pass Conditioning:** Applies linear detrending, a 4th-order `0.5–8.0 Hz` Butterworth bandpass filter, automatic PPG polarity orientation (`orient_ppg_polarity()`), and `0.08–8.0 Hz` respiratory-preserved conditioning (`preprocess_window()`).
3. **Two-Level SQI Gating:** Evaluates window-level signal quality (`evaluate_sqi()` using `max30102` sensor profile thresholds: skewness, perfusion index, spectral relative power, saturation ratio, and flatline guard). When `sqi_gate_enabled=True` and SQI fails, estimators are skipped and `SensorState` transitions to `POOR_SIGNAL`.
4. **Shared Fiducial & Template Extraction:** Extracts systolic peaks, diastolic troughs, and sub-sample derivatives once (`extract_all_fiducials()`), plus beat-template correlation SQI (`compute_beat_template_sqi()`).
5. **Estimator Dispatch:**
   - **`RREstimator` ([`rr_estimator.py`](../src/vitalsense5/algorithms/respiratory_rate/rr_estimator.py)):** Pure-DSP multi-RIV (`Respiratory Induced Variations`) extraction resampled to `4 Hz` via PCHIP and fused via Burg autoregressive spectral estimation to output `rr_bpm` (`brpm`).
   - **`PRVEstimator` ([`prv_estimator.py`](../src/vitalsense5/algorithms/prv/prv_estimator.py)):** Computes inter-beat intervals using sub-sample `a1_max_slope` fiducial timing, two-tier ectopic/outlier masking (`[300, 1500] ms` and 5-beat median `±20%`), time-domain metrics (`RMSSD`, `Mean PPI`, `SDNN`/`SDPPI`, `pNN50`), and 4 Hz PCHIP-resampled Welch / Lomb-Scargle frequency-domain metrics (`LF`, `HF`, `LF/HF ratio`) plus `BPM`.
   - **`BPDeployEstimator` ([`bp_deploy_estimator.py`](../src/vitalsense5/algorithms/blood_pressure/bp_deploy_estimator.py)):** Extracts up to 107 morphological/temporal features (`bp_feature_extraction.py`) combined with active patient demographics (`age`, `height_cm`, `weight_kg`, `gender`) from `PatientStorePort`, selects Top-20 RReliefF features, and runs **pure-Python JSON inference** across exported models (`models/model_*_deploy.json` and `model_*_deploy_ridge.json`) supporting `blend` (default), `ridge`, and `xgboost` modes without native `xgboost` or `scikit-learn` runtime dependencies.

### 4.2 `OximetryWindowEstimator` — Dual-Channel `PI` & `SpO2` Bridge

Implemented in [`src/vitalsense5/backend/oximetry_bridge.py`](../src/vitalsense5/backend/oximetry_bridge.py), `OximetryWindowEstimator` dynamically loads the unmodified `Oximetry_Estimator` modules under [`src/vitalsense5/algorithms/oximetry/Oximetry_Estimator/`](../src/vitalsense5/algorithms/oximetry/Oximetry_Estimator/) and evaluates paired `10.0 s` Red + IR windows:
- `lowpass_filter` (`StreamingPPGLowPass`, `8.0 Hz`, 2nd order) -> `ac_dc_extraction` (`StreamingACDCExtractor`, `0.3 Hz` DC cutoff, `calculate_window_ac_dc()`)
- `sqi_window` (`evaluate_window_sqi()`) + `operational_gating` (`evaluate_operational_gating()` controlling `allow_pi_display` and `allow_spo2_pr_display`)
- `pi_estimation` (`PI %`) and `spo2_estimation` (`monoquad_polynomial_spo2()` from Ratio-of-Ratios `R`, outputting `SpO2 %`).

### 4.3 Physiological Parameter Summary

| Parameter | Warm-up / Window | Engine / Source | Output Fields in `VitalSnapshot` |
|---|---|---|---|
| **Heart Rate (`BPM`)** | `>= 5 s` fast warm-up; `20–60 s` calibrated | `estimate_fast_warmup_bpm` -> `PRVEstimator` (`60000 / mean_ppi`) | `bpm` |
| **Perfusion Index (`PI`)** | `>= 10 s` rolling window | `OximetryWindowEstimator` (`ac_dc_extraction` + gating) | `pi_percent` (`%`) |
| **Blood Oxygen (`SpO2`)** | `>= 10 s` rolling window | `OximetryWindowEstimator` (`monoquad_polynomial_spo2`) | `spo2_percent` (`%`) |
| **Pulse Rate Variability (`PRV`)** | `>= 20 s` calibrated (up to `60 s`) | `PRVEstimator` (`PPGEdgePipeline`) | `prv_rmssd_ms` (primary) + `prv_mean_ms`, `prv_sdnn_ms`, `prv_pnn50_pct`, `prv_lf_ms2`, `prv_hf_ms2`, `prv_lf_hf_ratio` |
| **Respiratory Rate (`RR`)** | `>= 20 s` calibrated (up to `60 s`) | `RREstimator` (`PPGEdgePipeline`) | `rr_brpm` (`brpm`) |
| **Blood Pressure (`BP`)** | `>= 20 s` calibrated (up to `60 s`) + patient demographics | `BPDeployEstimator` (`PPGEdgePipeline`) | `bp_sys_mmhg`, `bp_dia_mmhg` (`mmHg`) |

> For mathematical derivations, filter orders, SQI thresholds, and RReliefF feature lists, see [`algorithm_implementation.md`](algorithm_implementation.md).

---

## 5. Presentation Layer & Touchscreen Kiosk UX (`PyQt6`)

The UI renders inside a fixed `1280×720` stage (`_root_stage`) hosted by [`MainWindow`](../src/vitalsense5/screens/main_window.py), supporting `--windowed` desktop testing and `--kiosk` frameless fullscreen (`F11` toggles modes). Styling is centralized in [`theme/tokens.py`](../src/vitalsense5/theme/tokens.py), [`theme/styles.py`](../src/vitalsense5/theme/styles.py), and bundled `JetBrains Mono` fonts ([`theme/fonts.py`](../src/vitalsense5/theme/fonts.py)).

```mermaid
flowchart LR
    LOGIN["LoginScreen (Auth Gate)"] -->|"Authenticated or Restored Session"| MAIN["MainScreen (Bedside Monitor)"]
    MAIN -->|"Patient Badge / Button"| PAT["PatientScreen (Patient CRUD)"]
    MAIN -->|"Settings Icon"| SET["SettingsScreen (USER / DEVELOPER Tabs)"]
    PAT -->|"Back / Selected"| MAIN
    SET -->|"Back"| MAIN
    SET -->|"Logout"| LOGIN

    subgraph Modals["Non-Blocking Modal Overlays (modal_scrim)"]
        NPD["NewPatientDialog"]
        CDD["ConfirmDeleteDialog"]
        SMD["SaveMeasurementDialog"]
        DPD["DeveloperPinDialog"]
        CAD["ConfirmActionDialog"]
        AUD["AddUserDialog"]
    end

    PAT -.-> NPD
    PAT -.-> CDD
    MAIN -.-> SMD
    SET -.-> DPD
    SET -.-> CAD
    SET -.-> AUD
    Modals -.->|"On QLineEdit Focus"| VKB["VirtualKeyboardOverlay (QWERTY / Numpad)"]
```

### 5.1 Screens & Custom Touchscreen Widgets

- **[`MainWindow`](../src/vitalsense5/screens/main_window.py):** Orchestrates the `QStackedWidget` screens, non-blocking `modal_scrim` dialogs (never blocking the `16 ms` UI poll loop with `QDialog.exec()`), bottom-docked `VirtualKeyboardOverlay` with automatic vertical collision shifting, `toast_banner`, `brightness_overlay` software dimmer, and `16 ms` / `1000 ms` polling timers.
- **[`LoginScreen`](../src/vitalsense5/screens/login_screen.py):** Operator/Admin sign-in screen when persistent authentication is configured (`AuthPort`), supporting "remember me" persistent sessions.
- **[`MainScreen`](../src/vitalsense5/screens/main_screen.py):** Bedside ICU layout composed of:
  - [`StatusHeaderBar`](../src/vitalsense5/widgets/header_bar.py): Active patient pill, active sensor badge (`CLIP`/`ONBOARD`), `UART`/`ESP32` connection status, `LOCAL` or `Cloud` sync indicator, battery percentage/charging icon, and live clock.
  - Five [`VitalColumnWidget`](../src/vitalsense5/widgets/vital_column.py) cards: `PRV` (selectable output across `RMSSD`, `Mean`, `SDNN`, `pNN50`, `LF`, `HF`, `LF/HF` via `PRV_OUTPUT_OPTIONS`), `RR`, `PI`, `SpO2`, and `BP` (`SYS/DIA` + `BPM`), with per-column `NORMAL` / `WARNING` / `CRITICAL` alarm highlighting.
  - [`PPGCanvasWidget`](../src/vitalsense5/widgets/ppg_canvas.py): `1124×250` real-time ICU sweeping trace (`10 s` circular slot array with `0.25 s` erase gap), optional `0.5 s` grid, `Auto`/`1x`/`2x`/`4x` gain scaling, and fault overlays (`FINGER OFF`, `CALIBRATING`, `UART DISCONNECTED`, `POOR SIGNAL`).
  - Session control bar: `START` / `RECORD` / `SAVE` (opens `SaveMeasurementDialog` with clinical notes), `FINISH` / `CANCEL` / `RESTART`, plus patient and settings navigation.
- **[`PatientScreen`](../src/vitalsense5/screens/patient_screen.py) & [`NewPatientDialog`](../src/vitalsense5/screens/new_patient_dialog.py):** Touch-scrollable patient cards using [`TouchScrollArea`](../src/vitalsense5/widgets/touch_scroll.py) (`>= 8 px` drag-vs-tap discrimination) and validated demographic entry (`name`, `age`, `height_cm`, `weight_kg`, `gender`) that directly feeds `BPDeployEstimator`.
- **[`SettingsScreen`](../src/vitalsense5/screens/settings_screen.py):** Two-tier configuration workspace managed by `SettingsCoordinator`:
  - **USER scope:** `Sensor`, `Clinical Alarms` (`Adult`, `Pediatric`, `Strict`, `Custom` presets), `Waveform` (channel, sweep speed, gain, grid, PRV display metric), `Display & Power` (brightness, kiosk toggle), `Account`, and `Network / Cloud`.
  - **DEVELOPER scope:** Unlocked via `5×` tap on the settings title + `DeveloperPinDialog` (salted SHA-256 PIN) or `--dev` flag; provides `ESP32 Hardware` (LED currents, IR threshold, sensor reset), `Data Source` (live switching between Serial and Mock), `Pipeline` (inference interval, SQI gate, BP algorithm `blend`/`ridge`/`xgboost`, heartbeat timeout), `Diagnostics` (live `1 Hz` `DiagnosticsSnapshot` view), and `Commissioning` (user management, ESP32 firmware flash, reboot/shutdown).
- **[`VirtualKeyboardOverlay`](../src/vitalsense5/widgets/virtual_keyboard.py):** Full in-app QWERTY and Numpad touch keyboard (`>= 44 px` touch targets) bound automatically to `QLineEdit` focus events via `MainWindow` event filtering.

### 5.2 UI Previews (`1280×720`)

| Main Monitoring Screen (`MainScreen`) | Patient Management (`PatientScreen`) |
| :---: | :---: |
| ![Main Monitoring Screen](images/main_screen.png) | ![Patient Management Screen](images/patient_screen.png) |
| User Settings (`SettingsScreen` — User) | Developer Settings & Diagnostics (`SettingsScreen` — Dev) |
| ![User Settings Screen](images/settings_user_screen.png) | ![Developer Settings Screen](images/settings_dev_screen.png) |

> For exact pixel coordinates, color tokens, and widget styling rules, see [`FRONTEND_PLAN.md`](FRONTEND_PLAN.md).

---

## 6. Local-First Storage, Authentication & Outbound Sync Boundary

VitalSense5 operates **100% locally first** so clinical monitoring and data recording continue seamlessly without network connectivity.

### 6.1 SQLite WAL Database ([`src/vitalsense5/storage/`](../src/vitalsense5/storage/))

[`SQLiteDatabase`](../src/vitalsense5/storage/sqlite_db.py) manages `data/vitalsense5.db` (overridable via `VITALSENSE5_DB_PATH`) using an `RLock`, `PRAGMA journal_mode=WAL`, `PRAGMA synchronous=NORMAL`, `PRAGMA foreign_keys=ON`, `busy_timeout=5000 ms`, idempotent schema/column migrations, and clean `flush_and_close()` on shutdown.

| Table | Purpose | Store Adapter |
|---|---|---|
| `users` | Operator and administrator accounts (`pbkdf2_sha256` 120,000-iteration salted hashes; seeds default `admin` if empty) | [`SQLiteAuthStore`](../src/vitalsense5/storage/sqlite_auth_store.py) |
| `auth_sessions` | Persistent operator login sessions across kiosk restarts | [`SQLiteAuthStore`](../src/vitalsense5/storage/sqlite_auth_store.py) |
| `patients` | Patient demographic profiles (`age`, `height_cm`, `weight_kg`, `gender`) | [`SQLitePatientStore`](../src/vitalsense5/storage/sqlite_patient_store.py) |
| `measurement_sessions` | Measurement lifecycle (`active`, `finished`, `cancelled`), timestamps, device ID, notes | [`SQLiteSessionCommandHandler`](../src/vitalsense5/storage/sqlite_session_handler.py) |
| `vital_measurements` | Saved `manual_save` snapshots & `session_summary` records with all vitals, all 7 PRV metrics, `sqi`, and `waveform_json` | [`SQLiteSessionCommandHandler`](../src/vitalsense5/storage/sqlite_session_handler.py) |
| `sync_outbox` | Transactional queue of pending `patient`, `session`, and `measurement` payloads awaiting outbound sync | [`SQLiteDatabase`](../src/vitalsense5/storage/sqlite_db.py) · [`CloudSyncWorker`](../src/vitalsense5/backend/cloud_sync.py) |

### 6.2 Atomic Settings Persistence ([`settings_store.py`](../src/vitalsense5/adapters/settings_store.py))

`JsonSettingsStore` persists all User and Developer settings to `data/settings.json` (overridable via `VITALSENSE5_SETTINGS_PATH`) using temporary-file write + atomic replace, schema versioning (`SCHEMA_VERSION = 1`), and `sha256$<salt>$<digest>` hashing for the Developer Mode PIN (`dev.pin_hash`).

### 6.3 Outbound Cloud Sync Boundary ([`cloud_sync.py`](../src/vitalsense5/backend/cloud_sync.py))

Whenever patients, sessions, or measurements are created or updated, the SQLite stores atomically insert a JSON job into `sync_outbox` inside the same database transaction. When `cloud_sync_enabled` is enabled, `CloudSyncWorker` wakes every `5.0 s` in its background daemon thread and executes `POST <cloud_server_url>/api/sync/batch` with device metadata (`device_id`, `battery_pct`, `uart_connected`, `esp32_connected`) and pending outbox items, marking acknowledged IDs as `synced` and surfacing `CloudState` (`OFFLINE`, `SYNCING`, `ONLINE`, `ERROR`) to the UI header. When disabled (default local-first pilot mode), the header displays a neutral `LOCAL` status and all data remains safely stored in SQLite.

---

## 7. System Control, Safety Guards & Fault Tolerance

### 7.1 Linux OS & Commissioning Control ([`system_control.py`](../src/vitalsense5/adapters/system_control.py))

`LinuxRPiSystemControl` implements `SystemControlPort` for Raspberry Pi OS:
- **Brightness Control:** Writes `/sys/class/backlight/*/brightness` first, falls back to `ddcutil setvcp 10` for HDMI DDC/CI displays, and finally falls back to `MainWindow.brightness_overlay` software dimming (`20–100%`).
- **Power & Process Lifecycle:** Invokes `systemctl reboot` / `systemctl poweroff` (with safe desktop fallbacks), application restart/exit, and serial port enumeration (`serial.tools.list_ports` excluding/including `/dev/ttyAMA0`, `/dev/ttyUSB0`, `COM3`).
- **On-Device Firmware Flashing:** Locates connected ESP32-S3 USB CDC ports (VID `0x303A` / `ttyACM*`) and runs `esptool` against `firmware/prebuilt/firmware.bin` from Developer Commissioning settings.

### 7.2 Clinical & Runtime Safety Mechanisms

- **No Silent Mock Fallback in Hardware Mode:** In [`main.py`](../src/vitalsense5/main.py), launching with `--serial` (or `VITALSENSE5_SERIAL=1` / persisted `"Serial (ESP32)"`) forces `SerialVitalAdapter` even if `/dev/ttyAMA0` is temporarily absent—never silently substituting synthetic mock vitals. `SerialVitalAdapter` retries opening the port every `0.5 s` and surfaces `ConnectionState.DISCONNECTED` / `RECONNECTING`.
- **UART Heartbeat & Packet-Loss Gating:** If no valid NDJSON packet (`"s"` or `"t"`) arrives within `heartbeat_timeout_s` (`2.0 s` default after `5.0 s` startup grace), `SerialVitalAdapter` marks `uart_state` and `esp32_state` as `DISCONNECTED` and masks `latest_vitals()` / `pop_waveform_samples()`. If `> 5%` of sequence numbers (`seq`) are dropped in the active window, ML inference is skipped and `SensorState` becomes `POOR_SIGNAL`.
- **Finger-Off Debounce & Buffer Reset:** Observing `"f": 0` for `> 250 ms` (`50` consecutive samples at `200 Hz`) transitions `SensorState` to `FINGER_OFF`, clears rolling buffers, resets bandpass normalizers and `PPGEdgePipeline` state, and masks stale vitals with `--`.
- **Critical Low-Battery Auto-Shutdown ([`main_window.py`](../src/vitalsense5/screens/main_window.py)):** Monitors `DeviceStatus` from the ESP32-S3 `INA219` telemetry: warns every `30 s` when `battery_percent <= 10%`, and initiates a **15-second shutdown countdown** when `battery_percent <= 5%` or `0.5 V < battery_voltage <= 6.2 V` (cancelled automatically if `is_charging` becomes `True`), flushing any active recording before triggering power-off.
- **System Clock Integrity Check:** On startup, `check_system_clock_integrity()` checks for valid calendar year (`>= 2025`) and Linux `timedatectl` NTP synchronization so saved clinical timestamps are flagged if the RTC loses power.
- **Rotating Logs & Unhandled Crash Hooks ([`logging_setup.py`](../src/vitalsense5/logging_setup.py)):** Writes `5 MB × 5` rotating logs to `logs/vitalsense5.log` (`VITALSENSE5_LOG_DIR`) and installs global `sys.excepthook` and `threading.excepthook` handlers to flush crash tracebacks before exit.

---

## 8. Runtime Modes, CLI & Package Structure

### 8.1 CLI Flags & Environment Variables

| CLI Flag | Environment Variable | Default | Purpose |
|---|---|---|---|
| `--windowed` / `--kiosk` | — | `--windowed` | Launch as `1280×720` desktop window or frameless fullscreen kiosk (`F11` toggles). |
| `--mock` / `--serial` | `VITALSENSE5_SERIAL` | Auto-detect port, else Mock | Force `MockVitalDataAdapter` or strict `SerialVitalAdapter` (no silent mock fallback). |
| `--serial-port <path>` | `VITALSENSE5_SERIAL_PORT` | `/dev/ttyAMA0` | Override UART device path (e.g. `COM3` on Windows, `/dev/ttyAMA0` on RPi 5). |
| `--baudrate <int>` | `VITALSENSE5_BAUDRATE` | `460800` | Override UART baud rate. |
| `--dev` | `VITALSENSE5_DEV` | `True` (pilot default) | Unlock Developer Mode tab at startup (`VITALSENSE5_DEV=0` locks behind PIN). |
| `--tick-ms <int>` | — | `16` | UI polling timer interval in milliseconds (minimum `10 ms`). |
| — | `VITALSENSE5_DB_PATH` | `data/vitalsense5.db` | Override SQLite database path. |
| — | `VITALSENSE5_SETTINGS_PATH` | `data/settings.json` | Override atomic JSON settings path. |
| — | `VITALSENSE5_LOG_DIR` | `logs/` | Override rotating log directory. |
| — | `QT_QPA_PLATFORM` | System default | Set `wayland` / `xcb` on RPi 5, or `offscreen` for headless `pytest` runs. |

### 8.2 Package Layout (`src/vitalsense5/`)

```text
src/vitalsense5/
├── main.py                      # CLI parser, create_app() DI wiring, main() lifecycle
├── logging_setup.py             # RotatingFileHandler (5 MB x 5) & crash exception hooks
├── contracts/                   # Pure-Python Protocol ports (ports.py) & frozen DTOs (models.py)
├── backend/
│   ├── serial_vital_adapter.py  # UART NDJSON reader, O(1) waveform normalizer, 2-thread pipeline runner
│   ├── oximetry_bridge.py       # 10s-window Red+IR bridge to Oximetry_Estimator
│   └── cloud_sync.py            # Background SQLite outbox -> /api/sync/batch worker
├── algorithms/
│   ├── core/                    # PPGEdgePipeline, SQI gating, preprocessing, morphology, profiles
│   ├── respiratory_rate/        # Pure-DSP 5-RIV consensus & Burg spectral RR estimator
│   ├── prv/                     # Sub-sample fiducial PRV (RMSSD, SDNN, pNN50, LF/HF, BPM)
│   ├── blood_pressure/          # 107-feature extractor & pure-Python JSON GBDT/Ridge BP models
│   └── oximetry/                # Unmodified Oximetry_Estimator modules (AC/DC, SQI, PI, SpO2)
├── storage/                     # SQLiteDatabase (WAL + outbox) & SQLite Auth/Patient/Session stores
├── adapters/                    # MockVitalDataAdapter, InMemory* stores, JsonSettingsStore, LinuxRPiSystemControl
├── screens/                     # MainWindow, LoginScreen, MainScreen, PatientScreen, SettingsScreen, dialogs
├── widgets/                     # StatusHeaderBar, VitalColumnWidget, PPGCanvasWidget, TouchScrollArea, VirtualKeyboardOverlay
└── theme/                       # Design tokens, QSS builders, bundled JetBrains Mono loader
```

### 8.3 Verification Entrypoints

- **Full Automated Suite (Headless Qt):** `QT_QPA_PLATFORM=offscreen python -m pytest` (covers unit tests across adapters, algorithms, oximetry, SQLite storage, settings, and E2E UI tiers under [`tests/`](../tests/)).
- **1280×720 UI Screenshot Rubric:** `QT_QPA_PLATFORM=offscreen python -m tests.e2e.screenshot_rubric --out artifacts/screenshots` regenerates the canonical screen captures shown in Section 5.2.
