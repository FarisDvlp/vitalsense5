# VitalSense5 — Frontend Software Architecture & Integration Plan

**Target Platform:** Raspberry Pi 5 (2 GB), Waveshare 7-inch Capacitive Touchscreen (`1280x720`, Kiosk Mode)  
**UI Framework:** `PyQt6` (`>=6.10`) with bundled `JetBrains Mono` typography  
**Design & System Sources:** `VitalSense-5` Figma (`dN8Zi4OHyd8No80Dm4dkca`) · [`project.md`](project.md) · [`firmware.md`](firmware.md) · [`predeployment_checklist.md`](predeployment_checklist.md)

---

## 1. Purpose & System Context

VitalSense5 is a real-time, ICU-monitor style vital sign monitor based on Photoplethysmography (PPG). The system splits responsibilities cleanly between edge firmware (`ESP32-S3-Zero`), Python signal processing/ML & hardware adapters (`SerialVitalAdapter` + `PPGEdgePipeline`), persistence (`SettingsPort` / `PatientStorePort` / `SessionCommandPort`), and the `1280x720` `PyQt6` touchscreen UI.

```text
+-----------------------+   I2C (400kHz)   +----------------------------------+
| MAX30102 x2 (0x57)    | ---------------> | ESP32-S3-Zero (FreeRTOS Dual-Core)|
| INA219 Shunt (0x40)   | ---------------> | Core 1: I2C + FIFO + Hot-Plug    |
+-----------------------+                  | Core 0: UART1 NDJSON TX / RX Cmd |
                                           +----------------------------------+
                                                            |
                                            UART1 460800 8N1 (/dev/ttyAMA0)
                                                            v
+--------------------------------------------------------------------------+
| Raspberry Pi 5 (2GB) — Backend, Algorithms & Persistence                 |
|  - SerialVitalAdapter (PySerial NDJSON reader + command TX + diagnostics)|
|  - PPGEdgePipeline (SciPy/NumPy DSP + pure-Python RR / PRV / BP models)  |
|  - JsonSettingsStore (data/settings.json) & Patient/Session stores       |
+--------------------------------------------------------------------------+
                     ||
                     ||  Typed Frontend Contracts (src/vitalsense5/contracts/)
                     \/  VitalDataPort | PatientStorePort | SettingsPort |
                         HardwareCommandPort | DiagnosticsPort |
                         SystemControlPort | AlarmAudioPort | SessionCommandPort
+--------------------------------------------------------------------------+
| Raspberry Pi 5 (2GB) — VitalSense5 PyQt6 Frontend                        |
|  - 1280x720 Kiosk / Windowed Shell (Waveshare 7" Touchscreen)            |
|  - MainScreen, PatientScreen, SettingsScreen, NewPatientDialog           |
|  - TouchScrollArea + Built-in QWERTY/Numpad VirtualKeyboardOverlay       |
|  - Standalone PC Mock Adapters (src/vitalsense5/adapters/)               |
+--------------------------------------------------------------------------+
```

### Layer Ownership Matrix

| Concern | Frontend (`screens/`, `widgets/`, `theme/`) | Backend / Adapters / Firmware |
|---|---|---|
| `1280x720` `PyQt6` layout, Figma styling, pressed states | **Owned** | — |
| Bundled `JetBrains Mono` fonts & SVG Tiny 1.2 icons | **Owned** | — |
| PPG `QPainter` grid & ring-buffered ICU sweep trace | **Owned** | — |
| On-screen QWERTY/Numpad keyboard & touch drag scrolling | **Owned** | — |
| Typed DTOs (`models.py`), `Protocol` ports (`ports.py`), PC mocks (`adapters/`) | **Contract** | Implements production ports |
| `PySerial` UART NDJSON framing, port discovery, reconnect logic | — | **`backend/serial_vital_adapter.py`** |
| `SciPy`/`NumPy` DSP filtering, peak detection, ML vital estimation | — | **`algorithms/` (`PPGEdgePipeline`)** |
| Atomic JSON settings (`data/settings.json`), Linux/RPi OS power & brightness | — | **`adapters/settings_store.py`, `system_control.py`** |
| `SQLite` patient/session schema & raw PPG recording storage | — | **Planned (see [`predeployment_checklist.md`](predeployment_checklist.md))** |
| `ESP32-S3` FreeRTOS tasks, `MAX30102`/`INA219` I2C drivers | — | **`firmware/`** |

---

## 2. Package & Module Architecture (`src/vitalsense5/`)

1. **`src/vitalsense5/theme/`** *(Foundation)*
   - `tokens.py`: Immutable `COLORS`, `RADII`, `BORDERS`, `LAYOUT`, `TYPOGRAPHY` dataclasses matching exact Figma hex/px values, plus `clamp_pill_radius(figma_radius, min_dim_px)` to prevent Qt QSS square-corner fallback.
   - `fonts.py`: `load_bundled_fonts()` registering all 6 `assets/fonts/JetBrainsMono-*.ttf` weights via `QFontDatabase.addApplicationFont()`, asset path helpers (`VITALSENSE5_ASSETS_DIR` overrideable), and `jetbrains_mono_font()` / `font_from_token()`.
   - `styles.py`: Pure QSS builders (`app_base_qss`, `action_button_qss`, `modal_card_qss`, `modal_scrim_qss`, `input_pill_qss`, `patient_card_qss`, `scrollbar_qss`, `settings_pill_qss`, `vital_accent_bar_qss`).

2. **`src/vitalsense5/contracts/`** *(Boundaries)*
   - `models.py`: Pure Python enums (`ConnectionState`, `CloudState`, `SensorState`, `AlarmLevel`, `SettingScope`, `SettingControlType`, `Gender`) and immutable dataclasses (`VitalSnapshot`, `WaveformBatch`, `DeviceStatus`, `PatientRecord`, `SettingDefinition`, `AlarmThresholds`, `DiagnosticsSnapshot`), plus `SETTINGS_CATEGORIES` and `CLINICAL_ALARM_PRESETS`. Zero Qt widget imports so backend services can import DTOs headlessly.
   - `ports.py`: `typing.Protocol` interfaces (`VitalDataPort`, `SimulationControlPort`, `PatientStorePort`, `SettingsPort`, `HardwareCommandPort`, `DiagnosticsPort`, `SystemControlPort`, `AlarmAudioPort`, `SessionCommandPort`).

3. **`src/vitalsense5/adapters/`** *(PC Mocks, Persistence & OS Control)*
   - `mock_vital_adapter.py`: `MockVitalDataAdapter` generates realistic synthetic PPG waveforms and updating `PRV`, `RR`, `PI`, `SpO2`, `BP`, `BPM`, battery, and connectivity states. Supports `SimulationControlPort`, `HardwareCommandPort`, and `DiagnosticsPort` across profiles (`normal`, `warning`, `critical`, `finger_off`, `uart_disconnected`, `low_battery`, `cloud_offline`).
   - `memory_stores.py`: `InMemoryPatientStore` (CRUD + active patient selection + validation bounds) and `MockSessionCommandHandler` (`save_snapshot()`, `toggle_recording()`).
   - `settings_store.py`: `InMemorySettingsStore` & atomic `JsonSettingsStore` (`data/settings.json`, `schema_version = 1`) backing all User and Developer settings.
   - `system_control.py`: `LinuxRPiSystemControl` (backlight sysfs + software dimmer fallback, `systemctl reboot`/`poweroff`, serial port enumeration), `DesktopMockSystemControl`, and `NoOpAlarmAudio`.

4. **`src/vitalsense5/backend/`** *(Hardware Serial Ingestion)*
   - `serial_vital_adapter.py`: `SerialVitalAdapter` implements `VitalDataPort`, `HardwareCommandPort`, and `DiagnosticsPort`. Reads `460800` baud NDJSON from ESP32-S3, AC-normalizes waveform batches for `PPGCanvasWidget`, buffers `60 s` (`12,000` samples @ `200 Hz`) IR PPG for `PPGEdgePipeline`, and translates downstream settings into UART JSON commands.

5. **`src/vitalsense5/widgets/`** *(Reusable UI & Touch Components)*
   - `StatusHeaderBar`: Top bar (`VS5` logo, active patient name or screen title with optional 5x-tap gesture, clock, cloud status icon, UART/ESP32 status or compact badge, battery % + `QPainter` dynamic battery icon).
   - `VitalColumnWidget` & `BPColumnWidget`: Vital readout columns with `5px` colored accent bar, header, optional sublabel (`RMSSD`), `96px`/`64px` value, units, `--` stale/disconnect masking, `WARNING`/`CRITICAL` alarm highlight, and `PR` (`BPM`) sub-readout inside the `BP` column.
   - `PPGCanvasWidget`: `1124x250` `#E4E4E4` canvas, `5px` `#D2D2D2` border, `2px` `#C9C9C9` grid (`34px` V / `41.766px` H), `2px` `#313131` ring-buffered ICU sweep trace (`10s` @ `200Hz` with `0.25s` sweep gap), and sensor/disconnect overlays (`FINGER_OFF`, `POOR_SIGNAL`, `CALIBRATING`, `DISCONNECTED`).
   - `ActionButton`: `212x51` `r=10px` button supporting `#D9D9D9` -> `#3F3F3F` (`#D9D9D9` text) pressed state plus `#FF7F7F` (`danger`) and `#90FF93` (`success`) variants.
   - `TouchScrollArea`: `QScrollArea` with mouse/touch drag scrolling (`TOUCH_DRAG_THRESHOLD_PX = 8`) so finger swipes scroll smoothly without accidental taps.
   - `VirtualKeyboardOverlay`: Built-in QWERTY + Numpad touch overlay emitting key/backspace/done events and dynamically adjusting layout bounds so active inputs stay visible.

6. **`src/vitalsense5/screens/`** *(Screen Orchestration)*
   - `MainScreen`: Header + 5 vital columns + `lbl_source_status` / `lbl_finger_status` + `PPGCanvasWidget` (with optional `lbl_debug_hud`) + bottom action bar (`PATIENT`, `SETTINGS`, live `lbl_recording_timer`, `RECORD`).
   - `PatientScreen`: Header (`Patient List`) + `TouchScrollArea` of `1166x71` patient cards (`#226DAA` selected border) + empty-state notice + bottom action bar (`BACK`, `DELETE` with `ConfirmDeleteDialog`, `EDIT PATIENT`, `NEW PATIENT`).
   - `SettingsScreen` & `SettingsCoordinator`: Full-screen 2-pane Settings workspace (`USER` categories: `Sensor`, `Clinical Alarms`, `Waveform`, `Display & Power`; `DEVELOPER` categories unlocked via 5x tap or `--dev`/`--mock` with optional 4-digit PIN via `DeveloperPinDialog`: `ESP32 Hardware`, `Data Source`, `Pipeline`, `Diagnostics`, `Commissioning`). Supports `TOGGLE`, `DROPDOWN`, `STEPPER`, `VALUE`, `ACTION` (with `ConfirmActionDialog`), and `READONLY` 1 Hz live diagnostics, plus recording-lock protection.
   - `NewPatientDialog`: `875x231` modal supporting Create & Edit modes (`Name`, `Gender` dropdown popover, `Age`, `Height`, `Weight` pill inputs, inline validation, `CANCEL`, `SAVE`) with automatic upward shift when the virtual keyboard opens.
   - `MainWindow`: Top-level `1280x720` shell hosting `QStackedWidget` (`MainScreen` <-> `PatientScreen` <-> `SettingsScreen`), modal scrim/overlays (`NewPatientDialog`, `ConfirmDeleteDialog`, `ConfirmActionDialog`, `DeveloperPinDialog`), `VirtualKeyboardOverlay`, software brightness dimmer overlay, toast banner, `QTimer` polling loop (`33 ms` default), and `F11` kiosk toggle.

7. **`src/vitalsense5/main.py`** *(Entrypoint)*
   - `create_app(...) -> MainWindow`
   - `main(argv=None) -> int` supporting `--windowed`, `--kiosk`, `--mock`, `--serial`, `--serial-port`, `--baudrate`, `--dev`, and `--tick-ms N` (default `33`).

### Architectural Invariants
- **No simulation or hardware math in widgets:** `widgets/` and `screens/` strictly render DTO snapshots and emit user actions to `contracts/` ports.
- **No Qt imports in `contracts/`:** `contracts/models.py` and `contracts/ports.py` remain pure Python so backend and database engineers can implement and test adapters without a GUI dependency.
- **Single-threaded Qt GUI updates:** External background threads never mutate `QWidget`s directly; `MainWindow` pulls thread-safe snapshots on the GUI thread via `QTimer`.

---

## 3. Visual Design System & `1280x720` Screen Architecture

### Design Tokens Summary (`src/vitalsense5/theme/tokens.py`)

| Token Group | Exact Values | Usage |
|---|---|---|
| **Canvases & Cards** | `#EDEDED` screen, `#D9D9D9` card/modal/button, `#FDFDFD` input, `#F0F0F0` Settings pill, `rgba(0,0,0,102)` scrim | Backgrounds, cards, modals |
| **Pressed States** | `#3F3F3F` fill / `#D9D9D9` text (default); `#E05E5E` (danger); `#6CE670` (success) | Tactile touchscreen press feedback |
| **PPG Waveform Grid** | `#E4E4E4` fill, `5px #D2D2D2` border, `2px #C9C9C9` grid (`34px` V / `41.766px` H), `2px #313131` trace | Live waveform area (`1124x250`) |
| **Vital Accents (`5px`)** | PRV `#CD5656`, RR `#E98D62`, PI `#B369D3`, SpO2 `#64C25E`, BP `#4E54A7` | `h=166px` vertical column bars |
| **Brand & Semantic** | `#226DAA` selection/logo blue, `#1EB5D7` logo cyan, `#FF7F7F` record/cancel/delete, `#90FF93` save/ON, `#FF6161` OFF/critical, `#E98D62` warning/low battery, `#B9FF7F`/`#59C461` battery, `#0F172A` cloud online, `#919191` placeholder/offline | Brand, semantic controls, clinical status |
| **Radii (Qt Clamped)** | Action btn `10px`, Patient card `14px`, Modal `15px`, Input pill `47->29px`, Settings pill `19->15px`, Scrollbars `16->14px` / `10->6px` | `clamp_pill_radius()` prevents Qt square fallback |
| **Typography** | `JetBrains Mono` weights `200` (`ExtraLight`), `300` (`Light`), `400`, `500`, `600`, `700` (`Bold`); sizes `96/64/48/36/32/24/20/16px`; `PI` tracking `-3.84px` | Bundled `.ttf` files loaded via `QFontDatabase` |

### `1280x720` Screen & Modal Hierarchy

```text
MainWindow (objectName="main_window", 1280x720 fixed or fullscreen kiosk)
├── QStackedWidget (objectName="screen_stack")
│   ├── MainScreen (objectName="main_screen")
│   │   ├── StatusHeaderBar (vs5_logo, lbl_active_patient, lbl_datetime, cloud icon, lbl_uart_status, lbl_battery_pct, battery_icon)
│   │   ├── Vital Columns Row (y=133..318: vital_prv, vital_rr, vital_pi, vital_spo2, vital_bp)
│   │   ├── Source / Finger Status Row (y=323: lbl_source_status, lbl_finger_status)
│   │   ├── PPGCanvasWidget (objectName="ppg_canvas", 80,348 1124x250 + optional lbl_debug_hud)
│   │   └── Bottom Bar (y=628: btn_patient, btn_settings, lbl_recording_timer, btn_record [212x51])
│   ├── PatientScreen (objectName="patient_screen")
│   │   ├── StatusHeaderBar ("Patient List" 32px Bold, compact connection badge, cloud, battery)
│   │   ├── TouchScrollArea (objectName="patient_scroll_area", y=134..610, 1166x71 cards, 28px scrollbar)
│   │   └── Bottom Bar (y=628: btn_back, btn_delete_patient, btn_edit_patient, btn_new_patient [212x51])
│   └── SettingsScreen (objectName="settings_screen")
│       ├── StatusHeaderBar ("Settings" 32px Bold with 5x-tap Developer unlock)
│       ├── Category Sidebar (x=62..326, y=133..612: USER + unlocked DEVELOPER categories)
│       ├── Detail Panel (x=344..1218, y=133..612: TouchScrollArea with 6 control primitives + Recording Lock banner)
│       └── Bottom Bar (y=628: btn_settings_back + DEV MODE pill badge)
├── Modal Backdrop Scrim (objectName="modal_scrim", rgba(0,0,0,102))
│   ├── NewPatientDialog (objectName="new_patient_dialog", 875x231, name/gender/age/height/weight, cancel/save)
│   ├── ConfirmDeleteDialog (patient deletion confirmation)
│   ├── ConfirmActionDialog (Settings destructive/hardware action confirmation)
│   └── DeveloperPinDialog (4-digit PIN entry with Numpad VirtualKeyboard)
├── Toast Banner (objectName="toast_banner", non-blocking feedback)
├── Brightness Dimmer Overlay (objectName="brightness_dimmer_overlay")
└── VirtualKeyboardOverlay (objectName="virtual_keyboard_overlay", bottom-docked QWERTY / Numpad)
```

### Stable Qt `objectName` Reference

| Component | `objectName` | Notes |
|---|---|---|
| Top-level window | `main_window` | Fixed `1280x720` windowed or fullscreen kiosk |
| Main monitor screen | `main_screen` | Contains `vital_prv`, `vital_rr`, `vital_pi`, `vital_spo2`, `vital_bp`, `ppg_canvas`, `lbl_source_status`, `lbl_finger_status`, `lbl_debug_hud` |
| Main screen header labels | `lbl_active_patient`, `lbl_datetime`, `lbl_uart_status`, `lbl_battery_pct` | Updated on `QTimer` tick |
| Main screen buttons & timer | `btn_patient`, `btn_settings`, `lbl_recording_timer`, `btn_record` | `212x51`, `r=10px`; timer formatted `HH:mm:ss.SSS` |
| Patient list screen | `patient_screen` | Contains `patient_scroll_area`, `lbl_empty_patients`, `btn_back`, `btn_delete_patient`, `btn_edit_patient`, `btn_new_patient` |
| Settings screen | `settings_screen` | Two-pane `USER` + `DEVELOPER` settings screen with `btn_settings_back` |
| New/Edit patient modal | `new_patient_dialog` | Contains `input_patient_name`, `btn_patient_gender`, `input_patient_age`, `input_patient_height`, `input_patient_weight`, `btn_patient_cancel`, `btn_patient_save` |
| Virtual keyboard | `virtual_keyboard_overlay` | Exposes active mode (`qwerty` / `numpad`) and key buttons |

---

## 4. Raspberry Pi 5 (2 GB) & Waveshare 7" `1280x720` Kiosk Ergonomics

1. **Minimum Touch Target Discipline (`>=44px`)**
   - Bottom action buttons (`51px`), patient cards (`71px`), Settings category cards (`52px`), Settings detail rows (`>=56px` with `>=44px` hitboxes), and patient modal input pills (`59px`) satisfy the `44px` minimum.
   - List and Settings scrolling rely on whole-viewport touch drag (`TouchScrollArea`) rather than narrow `13px`/`28px` scrollbar thumbs.

2. **Touch Drag-vs-Tap Discrimination (`TouchScrollArea`)**
   - Tracks pointer press position; movement `< 8px` (`LAYOUT.TOUCH_DRAG_THRESHOLD_PX`) on release is treated as a tap, whereas movement `>= 8px` scrolls the viewport smoothly without triggering child click actions.

3. **In-App `VirtualKeyboardOverlay` & Collision Avoidance**
   - **QWERTY mode** activates automatically for `input_patient_name` and text `VALUE` settings (letters, digits, space, shift, backspace, `DONE`).
   - **Numpad mode** activates automatically for `input_patient_age`, `input_patient_height`, `input_patient_weight`, numeric `VALUE` / `STEPPER` edits, and `DeveloperPinDialog` (digits `0–9`, optional `.`, backspace, `DONE`).
   - **Collision avoidance at `1280x720`:** The keyboard docks at the bottom (`y ≈ 440..720`). While visible, `NewPatientDialog` shifts upward above the keyboard, and `SettingsScreen` shrinks its Detail Panel viewport height to `y=133..434` and calls `ensureWidgetVisible(...)` so active inputs remain unobscured.

4. **Low-RAM (`2GB`) PPG Rendering & Kiosk Mode**
   - `PPGCanvasWidget` avoids heavyweight `QtWebEngine` or `Matplotlib` dependencies, using a bounded `collections.deque` ring buffer rendered directly with `QPainter` (`2px` `#313131` stroke) at `~30 FPS` (`--tick-ms 33`).
   - `--windowed` enforces `setFixedSize(1280, 720)` for deterministic desktop verification; `--kiosk` applies `Qt.WindowType.FramelessWindowHint` + `showFullScreen()`, toggleable via `F11`.
   - For Raspberry Pi OS deployment, launch with `QT_QPA_PLATFORM=wayland` (or `xcb` on X11); hover-only visual states are omitted in favor of crisp `:pressed` / `[pressed="true"]` feedback.

---

## 5. Teammate Integration Boundaries & Contract Ports

### Core DTOs (`src/vitalsense5/contracts/models.py`)

- **Enums:** `ConnectionState`, `CloudState`, `SensorState`, `AlarmLevel`, `SettingScope`, `SettingControlType`, `Gender`
- **Dataclasses:** `VitalSnapshot`, `WaveformBatch`, `DeviceStatus`, `PatientRecord`, `SettingDefinition`, `AlarmThresholds`, `DiagnosticsSnapshot`

### Port Protocols (`src/vitalsense5/contracts/ports.py`)

- **`VitalDataPort`**: `start()`, `stop()`, `latest_vitals()`, `pop_waveform_samples()`, `device_status()`
- **`SimulationControlPort`** *(optional, mock-only)*: `set_simulation_profile(profile)`
- **`PatientStorePort`**: `list_patients()`, `get_active_patient()`, `set_active_patient(patient_id)`, `create_patient(...)`, `update_patient(...)`, `delete_patient(patient_id)`
- **`SettingsPort`**: `list_settings(scope=None)`, `get_value(key)`, `update_setting(key, value)`, `reset_defaults()`
- **`HardwareCommandPort`** *(optional)*: `send_sensor_mode(mode)`, `send_led_current(red_pa, ir_pa)`, `send_ir_threshold(threshold)`, `send_reset_sensor()`, `request_status()`, `reconfigure_pipeline(...)`, `set_alarm_thresholds(thresholds)`
- **`DiagnosticsPort`** *(optional)*: `diagnostics_snapshot() -> DiagnosticsSnapshot`
- **`SystemControlPort`**: `set_brightness(percent)`, `reboot_device()`, `shutdown_device()`, `restart_application()`, `exit_application()`, `list_serial_ports()`
- **`AlarmAudioPort`**: `set_enabled(enabled)`, `notify_alarm_level(level)`
- **`SessionCommandPort`**: `save_snapshot(patient, vitals)`, `toggle_recording(active, patient)`

### Integration Recipe

```python
import sys
from PyQt6.QtWidgets import QApplication
from vitalsense5.adapters import JsonSettingsStore, LinuxRPiSystemControl
from vitalsense5.backend import SerialVitalAdapter
from vitalsense5.main import create_app

def run_production() -> int:
    app = QApplication(sys.argv)
    patient_store = SqlitePatientStore("data/vitalsense5.db")
    window = create_app(
        vital_port=SerialVitalAdapter(
            port="/dev/ttyAMA0",
            baudrate=460800,
            patient_store=patient_store,
        ),
        patient_store=patient_store,
        settings_store=JsonSettingsStore(),
        command_handler=LocalSessionCommandHandler("data/vitalsense5.db"),
        system_control=LinuxRPiSystemControl(),
        kiosk=True,
    )
    return app.exec()
```
