# VitalSense5 — System & Hardware Specification

> Real-time ICU-monitor style physiological monitoring system based on Photoplethysmography (PPG).

**Related Docs:** [`software.md`](software.md) · [`FRONTEND_PLAN.md`](FRONTEND_PLAN.md) · [`firmware.md`](firmware.md) · [`algorithm_implementation.md`](algorithm_implementation.md) · [`TEAM_GUIDE.md`](TEAM_GUIDE.md) · [`predeployment_checklist.md`](predeployment_checklist.md)

---

## 1. Hardware Configuration

| Component | Specification | Role |
|---|---|---|
| **Main Processing Unit** | Raspberry Pi 5 (2 GB) | Runs Linux Kiosk UI (`PyQt6`), serial ingestion, and signal-processing/ML pipeline |
| **Main Display** | Waveshare 7-inch LCD Capacitive Touchscreen (`1280x720`) | Primary bedside display and touch input (`1:1` native scaling) |
| **Main MCU** | Waveshare ESP32-S3-Zero (`ESP32-S3FH4R2`) | Dual-core FreeRTOS acquisition & UART telemetry bridge |
| **Main Sensor(s)** | Dual `MAX30102` PPG Sensors (I2C `0x57`) | Priority external Finger Clip (`I2C1`) with hot-plug fallback to On-Board (`I2C0`) |
| **Battery Monitor** | `INA219` Bidirectional Current/Power Sensor (I2C `0x40`) | High-side `0.1 Ω` shunt voltage/current & 2S2P SoC monitoring |
| **Battery Pack** | `2S2P 18650` Li-Ion (`7.4 V` nominal, `8.4 V` max, `7000 mAh`) | Portable power via `TP5100` 2S charger and `12 V` USB-C PD trigger |

---

## 2. Communication & Edge Architecture

- **Sensors -> MCU:** Dual hardware I2C buses at `400 kHz` (`MAX30102` on `I2C0`/`I2C1` at `0x57`; `INA219` on `I2C0` at `0x40`).
- **MCU -> Raspberry Pi 5:** Hardware `UART1` (`GPIO 43` TX / `GPIO 44` RX -> RPi 5 `/dev/ttyAMA0`) at **`460800` baud `8N1`** streaming Newline-Delimited JSON (**NDJSON**) at `200 Hz` (`"type": "s"`) and `1 Hz` telemetry (`"type": "t"`), plus downstream JSON commands (`"ack"` / `"err"`).
- **ESP32-S3 FreeRTOS Dual-Core Split:**
  - **Core 1 (`APP_CPU`):** Deterministic I2C polling (`200 Hz` effective MAX30102 via `800 SPS` / `SMP_AVE=4`), `500 ms` Finger Clip hot-plug probe, and `INA219` sampling.
  - **Core 0 (`PRO_CPU`):** Lock-free queue consumption, NDJSON UART1 streaming, and RX command parsing.

---

## 3. Software Stack on Raspberry Pi 5

| Layer | Technology | Current Implementation Status |
|---|---|---|
| **Ingestion & Hardware Link** | Python + `PySerial` (`SerialVitalAdapter`) | Implemented in [`src/vitalsense5/backend/serial_vital_adapter.py`](../src/vitalsense5/backend/serial_vital_adapter.py) |
| **Signal Processing & ML** | `SciPy` / `NumPy` + pure-Python JSON trees (`PPGEdgePipeline`) | Implemented for `RR`, `PRV` (`RMSSD` + BPM), and `BP` (`SBP`/`DBP`) in [`src/vitalsense5/algorithms/`](../src/vitalsense5/algorithms/); `SpO2` & `PI` pending in `SerialVitalAdapter` |
| **Configuration** | Atomic JSON persistence (`JsonSettingsStore`) | Implemented in `data/settings.json` via [`SettingsPort`](../src/vitalsense5/contracts/ports.py) |
| **Patient & Session Persistence** | Local-first `SQLite` + compressed raw PPG | Contracted via `PatientStorePort` & `SessionCommandPort`; currently `InMemoryPatientStore` / `MockSessionCommandHandler` (see [`predeployment_checklist.md`](predeployment_checklist.md)) |
| **Presentation (Kiosk UI)** | `PyQt6` (`1280x720` fixed/fullscreen kiosk) | Implemented in [`src/vitalsense5/screens/`](../src/vitalsense5/screens/) and [`widgets/`](../src/vitalsense5/widgets/) |
| **Cloud Database** | Deferred post-pilot | `CloudState` supported in UI/contracts; local-first mode prioritized for pilot trials |

---

## 4. Physiological Outputs

- **Pulse Rate Variability (PRV):** `RMSSD` (`ms`) via `PRVEstimator`
- **Respiratory Rate (RR):** `brpm` via `RREstimator`
- **Perfusion Index (PI):** `%` *(contracted in `VitalSnapshot`; pending wiring in `SerialVitalAdapter`)*
- **Oxygen Blood Saturation (SpO2):** `%` *(contracted in `VitalSnapshot`; pending ratio-of-ratios wiring in `SerialVitalAdapter`)*
- **Blood Pressure (BP):** Systolic / Diastolic (`mmHg`) + Pulse Rate (`BPM`) via `BPEstimator` + `PRVEstimator`
- **Live PPG Waveform:** Real-time `200 Hz` AC-normalized ICU-style sweep trace (`PPGCanvasWidget`)
