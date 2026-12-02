# VitalSense5 — Settings Menu Architecture & Implementation Plan

> **Status:** Approved Design Specification (Post-Interview)  
> **Target Hardware:** Raspberry Pi 5 (2 GB) + Waveshare 7-inch `1280x720` (H) Capacitive Touchscreen + ESP32-S3-Zero (`MAX30102` x2, `INA219`)  
> **Resolves:** `GAP-01`, `GAP-02`, `GAP-03`, `GAP-15` (partial), `GAP-17` (partial), `GAP-26` in [`DESIGN_GAP_REPORT.md`](DESIGN_GAP_REPORT.md)  
> **Replaces:** Legacy `SettingsModal` (`SETTINGS 1`–`SETTINGS 8` generic placeholder card)

---

## 1. Executive Summary & Design Decisions

The original Figma mockup (`Settings`, `3:117`) defined only a `669x383` card with 8 generic placeholder rows (`SETTINGS 1`–`SETTINGS 8`). As VitalSense5 has matured to include real dual-sensor ESP32-S3 UART commands (`firmware/src/uart_comms.cpp`), the `PPGEdgePipeline` inference engine (`src/vitalsense5/backend/serial_vital_adapter.py`), and Raspberry Pi 5 kiosk deployment, the Settings subsystem must cleanly serve **two distinct audiences**:

1. **Clinical / End Users (`USER` scope):** Safe, high-clarity bedside controls for sensor input selection, clinical alarms, PPG waveform display, and screen/device power.
2. **Developers / Commissioning Engineers (`DEVELOPER` scope):** Deep controls for ESP32-S3 hardware tuning (`MAX30102` LED currents & finger-off threshold), Live Serial vs. Mock Simulator switching, signal pipeline tuning, live 1 Hz hardware/pipeline diagnostics, and keyboard-less RPi 5 kiosk exit/commissioning.

### Locked-In Architectural Decisions

| Decision Area | Agreed Choice |
|---|---|
| **Screen Architecture** | Replace `SettingsModal` cleanly with a full-screen **`SettingsScreen`** inside `MainWindow.screen_stack` (matching `PatientScreen`: `StatusHeaderBar`, left category sidebar, right scrollable detail panel, bottom `BACK` bar). |
| **User vs. Developer Gating** | **Hidden Developer section** unlocked via **`5x tap`** on the `"Settings"` header title within 2.5 s; **auto-unlocked** when launched with `--dev` or `--mock` (or `VITALSENSE5_DEV=1`). |
| **Developer PIN Policy** | **Optional 4-digit PIN**, **OFF by default** during active development (5x tap unlocks immediately). Can be toggled ON and customized inside `Developer -> Commissioning` for clinical/demo deployment. |
| **Apply & Safety Semantics** | **Immediate apply** on interaction (persists right away). **Confirmation modal** required for destructive/disruptive actions (`Shutdown`, `Reboot`, `Reset Sensor`, `Restart App`, `Exit to Desktop`, `Factory Reset`). **Recording lock** disables disruptive hardware/source settings while `RECORD` is active. |
| **Persistence Backend** | Atomic JSON config file (**`JsonSettingsStore`** -> `data/settings.json`) behind an upgraded key-based **`SettingsPort`** protocol, keeping it 100% swappable for a future teammate **`SQLiteSettingsStore`**. |
| **Legacy Cleanup** | Full removal of `SettingsModal` and migration of existing unit tests, E2E tests, and `1280x720` screenshot rubrics to `SettingsScreen`. |

---

## 2. Screen Layout & Touchscreen Ergonomics (`1280x720`)

`SettingsScreen` inherits VitalSense5's exact visual language (`#EDEDED` canvas, `#D9D9D9` cards, `#226DAA` 3 px active selection border, `#90FF93` / `#FF6161` pills, `JetBrains Mono` typography, and `>=44 px` touch targets) so it feels native alongside `MainScreen` and `PatientScreen`.

### 2.1 Visual Wireframe (`1280x720`)

```text
+-----------------------------------------------------------------------------+
| [VS5]  Settings  (5x tap -> Dev Unlock)                  [Fault?]  95% [||] |  y = 0..124
|        24/11 Sel 13:19  [Cloud]                                             |  StatusHeaderBar
+-----------------------------------------------------------------------------+
| +---------------------+  +------------------------------------------------+ |  y = 133
| | USER                |  | [Optional Banner: Recording active - HW locked]| |
| | > [Sensor]          |  |                                                | |
| |   Clinical Alarms   |  |  Sensor Input Mode        [ v Auto          ]  | |
| |   Waveform          |  |  --------------------------------------------  | |
| |   Display & Power   |  |  Active Sensor Status     On-Board (I2C0)      | |  Detail Panel
| |                     |  |                                                | |  x = 344..1218
| | --- DEVELOPER ---   |  |  ... scrollable TouchScrollArea rows ...       | |  w = 874, h = 479
| |   ESP32 Hardware    |  |                                                | |
| |   Data Source       |  |                                                | |
| |   Pipeline          |  |                                                | |
| |   Diagnostics       |  |                                                | |
| |   Commissioning     |  |                                                | |
| +---------------------+  +------------------------------------------------+ |  y = 612
|   Sidebar x=62..326                                                         |
|   (w=264, h=479)                                                            |
+-----------------------------------------------------------------------------+
|  [     BACK     ]              [ Toast Banner Area ]       [ DEV MODE ]     |  y = 628..679
+-----------------------------------------------------------------------------+
```

### 2.2 Geometry & Virtual Keyboard Behavior

| Region | Coordinates (`1280x720`) | Behavior |
|---|---|---|
| `StatusHeaderBar` | `(0, 0, 1280, 124)` | `title="Settings"`, `show_connection_status=False` (shows compact fault badge if UART/ESP32 disconnects). Title label installs a 5-tap gesture detector (`5` taps within `2500 ms`). |
| **Category Sidebar** | `(62, 133, 264, 479)` | `TouchScrollArea` containing `52 px`-tall category cards (`#D9D9D9`, selected border `3px solid #226DAA`, radius `12px`). Developer categories appear below a `"DEVELOPER"` section label only when unlocked. |
| **Detail Panel** | `(344, 133, 874, 479)` | Rounded `#D9D9D9` container (`radius=14px`) hosting a `TouchScrollArea` with `>=56 px` setting rows (`>=44 px` interactive hitboxes) and optional top Recording-Lock banner (`#E98D62` accent). |
| **Keyboard Avoidance** | Keyboard at `y=440..720` (`280 px`) | When `VirtualKeyboardOverlay` opens for any `VALUE` field or PIN input, the Detail Panel dynamically shrinks its viewport height to `y=133..434` (`301 px`) and calls `ensureWidgetVisible(active_edit)` so the edited input is never obscured. |
| **Bottom Action Bar** | `y=628, h=51` | `ActionButton("BACK")` at `(62, 628, 212, 51)`. Right side displays a subtle `"DEV MODE"` pill badge (`x=1016, y=634, 202x38`, `#226DAA` outline) when Developer Mode is active. |

### 2.3 Control Primitives

To support all clinical and developer controls cleanly without typing awkward numbers on a 7" screen, `SettingControlType` expands from 3 to **6 primitives**:

| Control Type | Visual Representation | Touch Ergonomics |
|---|---|---|
| `TOGGLE` | Existing Figma `84x31` pill (`44 px` vertical hitbox, `#90FF93` ON / `#FF6161` OFF, white knob) | Single tap; immediate apply. |
| `DROPDOWN` | Pill button (`200x38`, `44 px` hitbox) + downward arrow opening in-window `TouchScrollArea` popover | `44 px` tall options; highlighted current selection (`#DCEAF6` + `#226DAA` border). |
| `STEPPER` | `[-]  <value + unit>  [+]` (`44x38` `-`/`+` buttons flanking a tappable numeric pill) | Fast single-tap +/- adjustment for brightness, LED current, alarm thresholds, and intervals; tapping center value optionally opens Numpad `VirtualKeyboardOverlay` for direct entry. |
| `VALUE` | Underlined `QLineEdit` pill (`180x38`) | Opens `VirtualKeyboardOverlay` (Numpad or QWERTY based on metadata); commits on Done/blur, reverts to last valid value on invalid input. |
| `ACTION` | `ActionButton`-styled pill (`200x40`, `default` or `danger` `#FF7F7F`) | Executes one-shot command; opens `ConfirmActionDialog` when `requires_confirmation=True`. |
| `READONLY` | Monospace key-value telemetry row / 2-column diagnostic card (`#F0F0F0` card inside detail panel) | Live-updated at `1 Hz` while Diagnostics category is visible; non-interactive. |

---

## 3. Developer Mode Unlock & Security Flow

```mermaid
flowchart TD
    Tap["User taps 'Settings' title 5x within 2.5s"] --> CheckDev{"Already unlocked?"}
    CheckDev -- Yes --> ToastAlready["Toast: Developer Mode active"]
    CheckDev -- No --> CheckPin{"dev.pin_enabled == True?"}
    CheckPin -- No --> Unlock["Unlock Developer categories\nShow 'DEV MODE' badge\nToast: Developer Mode unlocked"]
    CheckPin -- Yes --> PinModal["Open 4-digit PIN Modal\n(with Numpad VirtualKeyboard)"]
    PinModal --> Verify{"Matches dev.pin_code?"}
    Verify -- Yes --> Unlock
    Verify -- No --> Fail["Red border shake + 'Incorrect PIN'"]
```

- **CLI / Environment Auto-Unlock:** Passing `--dev` or `--mock` to `python -m vitalsense5`, or setting `VITALSENSE5_DEV=1`, unlocks Developer Mode automatically at startup (bypassing the 5x tap and PIN).
- **Session Lifecycle:** Manual 5x-tap unlock persists for the current app session and automatically relocks on next boot (unless `--dev`/`--mock` is passed) or immediately when pressing **`Lock Developer Mode`** in `Developer -> Commissioning`.
- **PIN Defaults:** `dev.pin_enabled = False`, `dev.pin_code = "5555"`. Editing `dev.pin_code` requires 4 numeric digits (`0000`–`9999`).

---

## 4. User-Side Settings Specification (`USER` Scope)

Always visible in the left sidebar across 4 focused categories.

### 4.1 Category 1: `Sensor` (`user.sensor`)

| Key | Label | Control | Values / Bounds | Default | Recording Locked? | Wiring / Effect |
|---|---|---|---|---|---|---|
| `sensor.mode` | Sensor Input Mode | `DROPDOWN` | `Auto`, `Finger Clip`, `On-Board` | `Auto` | **Yes** | Maps to ESP32-S3 UART command `{"cmd":"set_sensor_mode","mode":"auto"\|"clip"\|"onboard"}`. Auto prioritizes external Finger Clip (`I2C1`) with seamless fallback to On-Board (`I2C0`). |
| `sensor.active_status` | Active Hardware Source | `READONLY` | `"Finger Clip (I2C1)"`, `"On-Board (I2C0)"`, `"None"`, `"Mock"` | *(live)* | No | Reflects `DeviceStatus.sensor_source` in real time so clinicians can verify sensor handoff. |

### 4.2 Category 2: `Clinical Alarms` (`user.alarms`)

Replaces the hardcoded bounds in `compute_vital_alarms()` (`src/vitalsense5/adapters/mock_vital_adapter.py`, also imported by `SerialVitalAdapter`) with settings-driven clinical thresholds.

| Key | Label | Control | Values / Bounds | Default | Recording Locked? | Wiring / Effect |
|---|---|---|---|---|---|---|
| `alarms.visual_enabled` | Visual Vital Alarms | `TOGGLE` | `ON` / `OFF` | `ON` | No | Controls whether `VitalColumnWidget` highlights warning (`#E98D62`) and critical (`#FF6161`) alarm states on `MainScreen`. |
| `alarms.audio_enabled` | Audible Alarm Buzzer | `TOGGLE` | `ON` / `OFF` | `ON` | No | Routes to `AlarmAudioPort` (RPi 5 audio output / GPIO buzzer hook; graceful no-op on desktop if unconfigured). |
| `alarms.profile` | Clinical Profile Preset | `DROPDOWN` | `Adult`, `Pediatric`, `Strict`, `Custom` | `Adult` | No | Selecting `Adult`, `Pediatric`, or `Strict` auto-populates the 3 key threshold controls below and sets full PRV/PI/DBP profile bounds. Manually editing any numeric bound flips this display to `Custom`. |
| `alarms.spo2_critical_low` | SpO2 Critical Low | `STEPPER` | `70`–`95 %` (step `1`) | `90 %` | No | Critical alarm triggered when `SpO2 < value` (warning = `value + 5%`, capped at `96%`). |
| `alarms.bp_sys_high` | Systolic BP Critical High | `STEPPER` | `110`–`200 mmHg` (step `5`) | `160 mmHg` | No | Critical alarm triggered when `SBP >= value` (warning = `value - 20 mmHg`). |
| `alarms.rr_high` | Respiratory Rate High | `STEPPER` | `16`–`50 brpm` (step `1`) | `28 brpm` | No | Critical alarm triggered when `RR > value` (warning = `value - 6 brpm`). |

#### Clinical Profile Preset Reference Table

| Preset | SpO2 Critical / Warn | BP Sys Critical / Warn | BP Dia Critical / Warn | RR Critical / Warn | PRV (RMSSD) Critical / Warn | PI Critical / Warn |
|---|---|---|---|---|---|---|
| **Adult** *(default)* | `<90%` / `<95%` | `>=160` or `<80` / `>=130` or `<90` | `>=100` or `<50` / `>=85` or `<60` | `<9` or `>28` / `<12` or `>20` | `<25` or `>160` / `<45` or `>120` | `<0.5%` / `<1.5%` |
| **Pediatric** | `<92%` / `<95%` | `>=130` or `<70` / `>=115` or `<80` | `>=85` or `<45` / `>=75` or `<55` | `<15` or `>40` / `<18` or `>32` | `<20` or `>180` / `<35` or `>140` | `<0.5%` / `<1.2%` |
| **Strict** | `<94%` / `<96%` | `>=140` or `<90` / `>=125` or `<95` | `>=90` or `<55` / `>=80` or `<65` | `<10` or `>24` / `<12` or `>18` | `<30` or `>150` / `<50` or `>115` | `<0.8%` / `<2.0%` |

### 4.3 Category 3: `Waveform` (`user.waveform`)

Controls `PPGCanvasWidget` (`src/vitalsense5/widgets/ppg_canvas.py`) live on `MainScreen`.

| Key | Label | Control | Values / Bounds | Default | Recording Locked? | Wiring / Effect |
|---|---|---|---|---|---|---|
| `waveform.sweep_window_s` | PPG Sweep Window | `DROPDOWN` | `5s`, `10s`, `15s` | `10s` | No | Resizes `PPGCanvasWidget` ring buffer (`sample_rate_hz * window_seconds`) and recalculates `0.5 s` grid columns cleanly. |
| `waveform.show_grid` | Show Waveform Grid | `TOGGLE` | `ON` / `OFF` | `ON` | No | Toggles `#C9C9C9` `0.5 s` vertical and horizontal reference lines in `PPGCanvasWidget.paintEvent()`. |
| `waveform.gain_mode` | Waveform Amplitude Gain | `DROPDOWN` | `Auto`, `0.5x`, `1.0x`, `1.5x`, `2.0x` | `Auto` | No | `Auto` uses existing `_RedACNormalizer` adaptive `0.85` peak scaling; fixed multipliers scale visual trace amplitude in `PPGCanvasWidget` (clipped safely to canvas bounds). |

### 4.4 Category 4: `Display & Power` (`user.display_power`)

Controls Raspberry Pi 5 + Waveshare 7-inch LCD brightness, `INA219` battery warning behavior, and safe OS power actions.

| Key | Label | Control | Values / Bounds | Default | Recording Locked? | Wiring / Effect |
|---|---|---|---|---|---|---|
| `display.brightness_pct` | Screen Brightness | `STEPPER` | `20`–`100 %` (step `10`) | `100 %` | No | Calls `SystemControlPort.set_brightness(pct)`: writes Linux `/sys/class/backlight/*/brightness` if available, else applies a non-interactive translucent black software dimming overlay on `MainWindow` (works on HDMI Waveshare 7" & Windows dev PCs). |
| `power.low_battery_warn_pct` | Low Battery Warning | `STEPPER` | `10`–`35 %` (step `5`) | `20 %` | No | Sets `StatusHeaderBar` amber low-battery threshold (`<= value`). Critical red threshold automatically tracks `min(10, value - 5)%`. |
| `power.reboot` | Reboot Device | `ACTION` (`default`) | Confirm modal: *"Reboot VitalSense5?"* | — | **Yes** | Calls `SystemControlPort.reboot()` (`systemctl reboot` on RPi 5; simulated toast on desktop). |
| `power.shutdown` | Shutdown Device | `ACTION` (`danger`) | Confirm modal: *"Power off VitalSense5?"* | — | **Yes** | Calls `SystemControlPort.shutdown()` (`systemctl poweroff` on RPi 5; simulated toast on desktop). |

---

## 5. Developer-Side Settings Specification (`DEVELOPER` Scope)

Hidden until unlocked (`5x tap` on `"Settings"` title, or auto-unlocked under `--dev` / `--mock`).

### 5.1 Category 5: `ESP32 Hardware` (`dev.esp32`)

Directly controls the Waveshare ESP32-S3-Zero firmware commands already implemented in [`firmware/src/uart_comms.cpp`](../firmware/src/uart_comms.cpp).

| Key | Label | Control | Values / Bounds | Default | Recording Locked? | UART Command / Effect |
|---|---|---|---|---|---|---|
| `hw.led_red_pa` | Red LED Current (PA) | `STEPPER` | `0`–`255` (step `4`, displays `~mA`, e.g. `36 (~7.2 mA)`) | `36` (`0x24`) | **Yes** | Sends `{"cmd":"set_led_current","red":<red>,"ir":<ir>}` (debounced 250 ms while stepping). |
| `hw.led_ir_pa` | IR LED Current (PA) | `STEPPER` | `0`–`255` (step `4`, displays `~mA`) | `36` (`0x24`) | **Yes** | Sends `{"cmd":"set_led_current","red":<red>,"ir":<ir>}` (debounced 250 ms). |
| `hw.ir_finger_threshold` | IR Finger-Off Threshold | `STEPPER` | `10000`–`200000` (step `5000`) | `50000` | **Yes** | Sends `{"cmd":"set_ir_threshold","threshold":<val>}`. |
| `hw.reset_sensor` | Soft-Reset MAX30102 | `ACTION` (`danger`) | Confirm modal: *"Reset active MAX30102 sensor?"* | — | **Yes** | Sends `{"cmd":"reset_sensor"}`, clears IR/waveform buffers, shows ACK/ERR toast. |
| `hw.get_status` | Poll ESP32 Telemetry Now | `ACTION` (`default`) | Immediate | — | No | Sends `{"cmd":"get_status"}` to trigger immediate `"type":"t"` telemetry frame and refresh Diagnostics. |

> [!IMPORTANT]
> **ESP32-S3 Boot Re-Sync:** Because the ESP32-S3 firmware currently initializes `SensorModePolicy`, LED PA (`0x24`), and IR threshold (`50000`) from `config.h` on reset rather than NVS flash, `SerialVitalAdapter` MUST **automatically re-push** the persisted `sensor.mode`, `hw.led_red_pa`, `hw.led_ir_pa`, and `hw.ir_finger_threshold` settings over UART1 whenever a serial connection is established or re-established.

### 5.2 Category 6: `Data Source` (`dev.source`)

Enables live switching between hardware UART and the built-in simulator without restarting the app.

| Key | Label | Control | Values / Bounds | Default | Recording Locked? | Wiring / Effect |
|---|---|---|---|---|---|---|
| `source.adapter_mode` | Vital Data Source | `DROPDOWN` | `Serial (ESP32)`, `Mock Simulator` | Launch mode | **Yes** | Stops current `VitalDataPort`, instantiates `SerialVitalAdapter` or `MockVitalDataAdapter`, starts it, and rebinds `MainWindow` cleanly. |
| `source.serial_port` | UART Serial Port | `DROPDOWN` + `VALUE` | Auto-detected ports via `serial.tools.list_ports` + `/dev/ttyAMA0`, `/dev/ttyUSB0`, `COM3`, `Custom...` | `/dev/ttyAMA0` | **Yes** | Reconnects `SerialVitalAdapter` to the chosen UART port when in Serial mode. |
| `source.baudrate` | UART Baud Rate | `DROPDOWN` | `115200`, `230400`, `460800`, `921600` | `460800` | **Yes** | Matches `config::UART1_BAUD` (`460800`). Reopens serial port when changed in Serial mode. |
| `source.mock_profile` | Mock Simulation Profile | `DROPDOWN` | `normal`, `warning`, `critical`, `finger_off`, `poor_signal`, `uart_disconnected`, `low_battery`, `cloud_offline` | `normal` | No | Active when `source.adapter_mode == Mock Simulator`; calls `SimulationControlPort.set_simulation_profile()`. Disabled/greyed out in Serial mode. |

### 5.3 Category 7: `Pipeline` (`dev.pipeline`)

Tunes `SerialVitalAdapter` and `PPGEdgePipeline` behavior during bench validation and HIL calibration.

| Key | Label | Control | Values / Bounds | Default | Recording Locked? | Wiring / Effect |
|---|---|---|---|---|---|---|
| `pipeline.inference_interval_s` | Inference Interval | `STEPPER` | `1`–`15 s` (step `1`) | `5 s` | No | Updates `SerialVitalAdapter.set_inference_interval(s)` live without flushing the 60 s IR ring buffer. |
| `pipeline.ppg_channel` | PPG Plot Channel | `DROPDOWN` | `Red (AC)`, `IR (AC)`, `Filtered IR` | `Red (AC)` | No | Selects which channel feeds `pop_waveform_samples()` for `PPGCanvasWidget` (useful for verifying IR signal quality vs Red waveform). |
| `pipeline.sqi_gate_enabled` | SQI Quality Gate | `TOGGLE` | `ON` / `OFF` | `ON` | No | When `OFF`, passes windows past `evaluate_sqi` early-rejection so developers can inspect estimator outputs on noisy bench waveforms. |
| `pipeline.heartbeat_timeout_s` | UART Heartbeat Timeout | `STEPPER` | `1.0`–`10.0 s` (step `0.5`) | `2.0 s` | No | Adjusts `SerialVitalAdapter._heartbeat_timeout_s` before flagging `DISCONNECTED`. |

### 5.4 Category 8: `Diagnostics` (`dev.diagnostics`)

Provides live 1 Hz visibility into every hardware and algorithm telemetry field emitted by ESP32-S3 (`"type":"t"`) and `PPGEdgePipeline`.

| Key | Label | Control | Values / Bounds | Default | Recording Locked? | Wiring / Effect |
|---|---|---|---|---|---|---|
| `diag.hud_overlay_enabled` | Main Screen Debug HUD | `TOGGLE` | `ON` / `OFF` | `OFF` | No | Shows a compact semi-transparent monospace status bar inside `MainScreen` (e.g., `IR:84k | SQI:OK | Inf:142ms | Drop:0 | 8.12V 340mA`) for live HIL monitoring without staying inside Settings. |
| `diag.esp32_link` | ESP32-S3 & UART Link | `READONLY` | Port, Baud, Uptime (`up` s), Queue Drops (`drp`), Last ACK/ERR | *(live 1 Hz)* | No | Read from `DiagnosticsSnapshot`. |
| `diag.sensors` | Dual MAX30102 State | `READONLY` | Active (`src`), Clip (`clip` 0/1), On-Board (`ob` 0/1), Finger (`f`), Latest Raw Red & IR ADC counts | *(live 1 Hz)* | No | Read from `DiagnosticsSnapshot`. |
| `diag.power` | INA219 Battery Pack | `READONLY` | Bus Voltage (`v` V), Current (`i` mA), SoC (`soc` %), Charging (`chg`) | *(live 1 Hz)* | No | Read from `DiagnosticsSnapshot`. |
| `diag.pipeline` | PPGEdgePipeline Health | `READONLY` | IR Buffer (`N / 12000`, `%`), SQI Status/Score, Last Inference Latency (`ms`), UI Poll FPS | *(live 1 Hz)* | No | Read from `DiagnosticsSnapshot`. |

### 5.5 Category 9: `Commissioning` (`dev.commissioning`)

Essential controls for deploying, debugging, and locking down the keyboard-less Raspberry Pi 5 kiosk.

| Key | Label | Control | Values / Bounds | Default | Recording Locked? | Wiring / Effect |
|---|---|---|---|---|---|---|
| `dev.kiosk_mode` | Fullscreen Kiosk Mode | `TOGGLE` | `ON` / `OFF` | Launch flag | No | Calls `MainWindow.set_kiosk_mode(enabled)` (touchscreen equivalent of `F11`). |
| `dev.pin_enabled` | Require Developer PIN | `TOGGLE` | `ON` / `OFF` | `OFF` | No | Enables 4-digit PIN prompt on future 5x-tap unlocks. |
| `dev.pin_code` | Developer PIN (4 Digits) | `VALUE` | 4 numeric digits (`0000`–`9999`) | `"5555"` | No | Editable via Numpad `VirtualKeyboardOverlay`; stored in `settings.json` (masked when locked). |
| `dev.lock_now` | Lock Developer Mode | `ACTION` (`default`) | Immediate | — | No | Hides all Developer categories immediately and navigates sidebar to `User -> Sensor`. |
| `dev.restart_app` | Restart Application | `ACTION` (`default`) | Confirm modal: *"Restart VitalSense5 app?"* | — | **Yes** | Cleanly stops `VitalDataPort`, flushes settings, and re-executes current Python process (`os.execv`). |
| `dev.exit_to_desktop` | Exit to Desktop | `ACTION` (`danger`) | Confirm modal: *"Exit VitalSense5 to OS desktop?"* | — | **Yes** | Closes `MainWindow` cleanly and exits `QApplication` (essential escape hatch on keyboard-less RPi 5). |
| `dev.factory_reset` | Factory Reset Settings | `ACTION` (`danger`) | Confirm modal: *"Reset all User & Developer settings to defaults?"* | — | **Yes** | Resets `SettingsPort` to factory defaults, applies all UI/pipeline defaults, and re-syncs ESP32-S3 hardware defaults. |

---

## 6. Contracts, Persistence & Backend Integration Architecture

To preserve the strict separation in [`TEAM_GUIDE.md`](../TEAM_GUIDE.md) (UI never imports `pyserial`, `sqlite3`, or OS shell calls directly), all new behavior is routed through clean `Protocol` ports in `src/vitalsense5/contracts/`.

```mermaid
flowchart LR
    UI["SettingsScreen (PyQt6)"] -->|"get / update / reset"| SettingsPort["SettingsPort"]
    SettingsPort --> JsonStore["JsonSettingsStore (data/settings.json)"]
    SettingsPort -.->|"Future Teammate Drop-in"| SqliteStore["SQLiteSettingsStore"]

    UI -->|"SettingsCoordinator (MainWindow)"| AlarmEngine["AlarmThresholdConfig -> VitalDataPort"]
    UI -->|"SettingsCoordinator"| Canvas["PPGCanvasWidget (sweep, grid, gain)"]
    UI -->|"SettingsCoordinator"| SerialCmd["HardwareCommandPort (SerialVitalAdapter UART1 TX)"]
    UI -->|"SettingsCoordinator"| SysCtrl["SystemControlPort (Brightness, Reboot, Shutdown, Exit)"]
    UI -->|"SettingsCoordinator"| Audio["AlarmAudioPort (RPi5 Audio / GPIO Buzzer)"]
```

### 6.1 Upgraded Domain Models (`src/vitalsense5/contracts/models.py`)

```python
class SettingScope(Enum):
    USER = "user"
    DEVELOPER = "developer"

class SettingControlType(Enum):
    TOGGLE = "toggle"
    VALUE = "value"
    DROPDOWN = "dropdown"
    STEPPER = "stepper"
    ACTION = "action"
    READONLY = "readonly"

@dataclass(frozen=True)
class SettingDefinition:
    key: str
    category: str                      # e.g. "user.sensor", "dev.esp32"
    label: str
    scope: SettingScope
    control_type: SettingControlType
    value: bool | str | int | float | None
    default: bool | str | int | float | None = None
    options: tuple[str, ...] = ()
    min_value: int | float | None = None
    max_value: int | float | None = None
    step: int | float | None = None
    unit: str = ""
    description: str = ""
    lock_while_recording: bool = False
    requires_confirmation: bool = False
    confirm_message: str = ""
    danger: bool = False
```

Plus a new **`DiagnosticsSnapshot`** frozen dataclass (returned by an optional `DiagnosticsPort` implemented by `SerialVitalAdapter` and `MockVitalDataAdapter`):
- `uart_port`, `baudrate`, `esp32_uptime_s`, `queue_drops`, `last_ack_summary`
- `active_source`, `clip_present`, `onboard_present`, `finger_detected`, `raw_red`, `raw_ir`
- `battery_voltage_v`, `battery_current_ma`, `battery_percent`, `is_charging`
- `ir_buffer_len`, `ir_buffer_capacity`, `sqi_status`, `sqi_score`, `last_inference_ms`, `ui_fps`

### 6.2 Upgraded & New Ports (`src/vitalsense5/contracts/ports.py`)

1. **`SettingsPort`** (upgraded to key-based addressing):
   - `list_settings(scope: SettingScope | None = None) -> list[SettingDefinition]`
   - `get_value(key: str) -> bool | str | int | float`
   - `update_setting(key: str, value: bool | str | int | float) -> SettingDefinition`
   - `reset_defaults() -> list[SettingDefinition]`
2. **`HardwareCommandPort`** (implemented by `SerialVitalAdapter`):
   - `send_sensor_mode(mode: str) -> tuple[bool, str]`
   - `send_led_current(red_pa: int, ir_pa: int) -> tuple[bool, str]`
   - `send_ir_threshold(threshold: int) -> tuple[bool, str]`
   - `send_reset_sensor() -> tuple[bool, str]`
   - `request_status() -> tuple[bool, str]`
   - `reconfigure_pipeline(...)` & `set_alarm_thresholds(...)`
3. **`DiagnosticsPort`** (implemented by `SerialVitalAdapter` & `MockVitalDataAdapter`):
   - `diagnostics_snapshot() -> DiagnosticsSnapshot`
4. **`SystemControlPort`** (new adapter in `src/vitalsense5/adapters/system_control.py`):
   - `set_brightness(percent: int) -> tuple[bool, str]` (returns whether hardware backlight succeeded; if `False`, `MainWindow` activates software dimming overlay)
   - `reboot_device() -> tuple[bool, str]`
   - `shutdown_device() -> tuple[bool, str]`
   - `restart_application() -> tuple[bool, str]`
   - `exit_application() -> tuple[bool, str]`
   - `list_serial_ports() -> list[str]`
5. **`AlarmAudioPort`** (optional audio/buzzer hook):
   - `set_enabled(enabled: bool) -> None`
   - `notify_alarm_level(level: AlarmLevel) -> None`

### 6.3 `JsonSettingsStore` Persistence Format (`data/settings.json`)

- **Default Path:** `VITALSENSE5_SETTINGS_PATH` env var -> else `<repo_root>/data/settings.json` (or `~/.config/vitalsense5/settings.json` when installed outside repo).
- **Atomic Writes:** Serialize to `settings.json.tmp` -> `fsync()` -> `os.replace()` to prevent SD-card corruption on sudden power loss on Raspberry Pi 5.
- **Schema Structure:**
  ```json
  {
    "schema_version": 1,
    "values": {
      "sensor.mode": "Auto",
      "alarms.visual_enabled": true,
      "alarms.audio_enabled": true,
      "alarms.profile": "Adult",
      "alarms.spo2_critical_low": 90,
      "alarms.bp_sys_high": 160,
      "alarms.rr_high": 28,
      "waveform.sweep_window_s": "10s",
      "waveform.show_grid": true,
      "waveform.gain_mode": "Auto",
      "display.brightness_pct": 100,
      "power.low_battery_warn_pct": 20,
      "hw.led_red_pa": 36,
      "hw.led_ir_pa": 36,
      "hw.ir_finger_threshold": 50000,
      "source.adapter_mode": "Serial (ESP32)",
      "source.serial_port": "/dev/ttyAMA0",
      "source.baudrate": "460800",
      "source.mock_profile": "normal",
      "pipeline.inference_interval_s": 5,
      "pipeline.ppg_channel": "Red (AC)",
      "pipeline.sqi_gate_enabled": true,
      "pipeline.heartbeat_timeout_s": 2.0,
      "diag.hud_overlay_enabled": false,
      "dev.pin_enabled": false,
      "dev.pin_code": "5555"
    }
  }
  ```
- **Resilience:** Missing keys inherit registry defaults; unknown keys are preserved/ignored gracefully; corrupt JSON logs a warning, backs up `settings.json.corrupt`, and resets cleanly to defaults.
- **Teammate SQLite Swappability:** Because `SettingsScreen` and `SettingsCoordinator` talk strictly to `SettingsPort`, a teammate can later replace `JsonSettingsStore` with `SQLiteSettingsStore` via `create_app(settings_store=sqlite_settings_store)` with zero UI changes.

### 6.4 ESP32-S3 UART1 TX Command & ACK Protocol in `SerialVitalAdapter`

Currently `SerialVitalAdapter._reader_loop()` only reads NDJSON lines (`"s"` and `"t"`). Upgrading it adds:

1. **Thread-safe `send_command(payload: dict) -> tuple[bool, str]`:**
   - Acquires a dedicated write lock (`_tx_lock`), writes `json.dumps(payload, separators=(",", ":")) + "\n"` encoded as UTF-8 to `self._serial_conn`.
   - Waits up to `500 ms` on a `threading.Event` for the matching `"type": "ack"` or `"type": "err"` line parsed in `_reader_loop()`.
   - Updates `self._last_ack_summary` (e.g., `"ACK set_led_current (ok=1)"` or `"ERR out_of_range"`) for display in `Diagnostics` and toast notifications.
2. **Automatic On-Connect Hardware Sync:**
   - On the first valid packet after opening/reopening the UART port, `SerialVitalAdapter` triggers a queued sync of persisted `sensor.mode`, `hw.led_red_pa` / `hw.led_ir_pa`, and `hw.ir_finger_threshold` so the ESP32-S3 always reflects saved settings after a brownout or MCU reset.
3. **Extended Telemetry Parsing:**
   - Capture `"up"`, `"clip"`, `"ob"`, `"i"`, `"drp"` from `"type": "t"` and latest raw `"r"`, `"ir"` from `"type": "s"` into `DiagnosticsSnapshot` without adding overhead to the 200 Hz hot path.

---

## 7. Recording-Lock & Safety Matrix

When `MainWindow._recording_active` is `True`:
- `SettingsScreen.set_recording_locked(True)` displays a top amber banner in the Detail Panel: **`"Recording active — hardware & data-source settings locked"`**.
- Any row with `lock_while_recording=True` is visually dimmed (`opacity / disabled state`) and rejects taps with a warning toast (`"Stop recording before changing hardware settings"`).
- Non-disruptive settings (`Visual/Audio Alarms`, `Alarm Thresholds`, `Waveform Sweep/Grid/Gain`, `Brightness`, `Diagnostics`, `Debug HUD`, `Kiosk Toggle`) remain freely editable mid-recording.

---

## 8. Phased Implementation Roadmap

### Phase 1 — Contracts, Schema Registry & `JsonSettingsStore`
- **Files:** `src/vitalsense5/contracts/models.py`, `src/vitalsense5/contracts/ports.py`, `src/vitalsense5/adapters/settings_store.py`, `src/vitalsense5/adapters/memory_stores.py`
- Define `SettingScope`, extended `SettingControlType`, `SettingDefinition`, `DiagnosticsSnapshot`, `AlarmThresholds`, and upgraded `SettingsPort` / `HardwareCommandPort` / `DiagnosticsPort` / `SystemControlPort` / `AlarmAudioPort`.
- Implement canonical settings schema registry (all User + Developer keys, defaults, bounds, profile presets) and atomic `JsonSettingsStore`.
- Add unit tests for schema validation, atomic persistence, corrupt-file recovery, and preset profile synchronization.

### Phase 2 — Backend UART TX, Pipeline Knobs & Diagnostics
- **Files:** `src/vitalsense5/backend/serial_vital_adapter.py`, `src/vitalsense5/adapters/mock_vital_adapter.py`, `src/vitalsense5/algorithms/core/edge_pipeline.py`
- Add thread-safe UART TX `send_command()` + `"ack"`/`"err"` response matching + on-connect hardware setting sync to `SerialVitalAdapter`.
- Wire runtime mutators: `set_inference_interval()`, `set_ppg_channel()`, `set_sqi_gate_enabled()`, `set_heartbeat_timeout()`, and dynamic `AlarmThresholds` in `compute_vital_alarms()`.
- Implement `DiagnosticsPort` on both `SerialVitalAdapter` and `MockVitalDataAdapter` (with realistic mock diagnostics).
- Add unit tests using a mock serial pipe verifying exact NDJSON command strings (`set_sensor_mode`, `set_led_current`, `set_ir_threshold`, `reset_sensor`, `get_status`) and ACK/timeout handling.

### Phase 3 — System Control, Brightness Overlay & Alarm Audio Hooks
- **Files:** `src/vitalsense5/adapters/system_control.py`, `src/vitalsense5/widgets/header_bar.py`, `src/vitalsense5/widgets/ppg_canvas.py`, `src/vitalsense5/widgets/vital_column.py`
- Implement `LinuxRPiSystemControl` (sysfs backlight detection, `systemctl reboot/poweroff`, `serial.tools.list_ports`, `os.execv` restart) and `DesktopMockSystemControl` (safe Windows/test fallback).
- Add dynamic sweep window, grid visibility, and amplitude gain support to `PPGCanvasWidget`.
- Add configurable `low_battery_warn_pct` to `StatusHeaderBar` and `visual_alarms_enabled` toggle to `VitalColumnWidget` / `BPColumnWidget`.
- Add optional non-blocking `BrightnessDimmerOverlay` and `DebugHudOverlay` to `MainWindow` / `MainScreen`.

### Phase 4 — Full-Screen `SettingsScreen`, PIN Modal & Confirmation Dialog
- **Files:** `src/vitalsense5/screens/settings_screen.py` (new), `src/vitalsense5/screens/settings_modal.py` (removed in Phase 5), `src/vitalsense5/theme/tokens.py`, `src/vitalsense5/theme/styles.py`
- Build `SettingsScreen` (`1280x720`) with `StatusHeaderBar`, 5x-tap gesture recognizer on header title, left category sidebar (`TouchScrollArea`), right detail panel (`TouchScrollArea`) supporting all 6 control primitives, recording-lock banner, and keyboard-avoidance viewport resizing.
- Build reusable `ConfirmActionDialog` (generalizing `ConfirmDeleteDialog` style) and `DeveloperPinDialog` (4-digit masked input bound to Numpad `VirtualKeyboardOverlay`).
- Wire `1 Hz` diagnostics refresh timer active only while `SettingsScreen` is visible and `dev.diagnostics` is selected.

### Phase 5 — `MainWindow` Integration, CLI `--dev` Flag & Legacy Removal
- **Files:** `src/vitalsense5/screens/main_window.py`, `src/vitalsense5/screens/__init__.py`, `src/vitalsense5/main.py`
- Add `SettingsScreen` to `MainWindow.screen_stack` and route `MainScreen.settings_requested` -> `_show_settings_screen()`.
- Implement `SettingsCoordinator` (central handler translating `SettingsPort` changes into live updates on `MainScreen`, `PPGCanvasWidget`, `StatusHeaderBar`, `VitalDataPort`, `HardwareCommandPort`, and `SystemControlPort`, including live Serial <-> Mock adapter hot-swapping).
- Add `--dev` CLI flag (`VITALSENSE5_DEV=1`) to `main.py` and auto-unlock Developer Mode under `--dev` or `--mock`.
- Remove legacy `src/vitalsense5/screens/settings_modal.py` and update exports.

### Phase 6 — Test Suite & `1280x720` Screenshot Rubric Migration
- **Files:** `tests/unit/test_adapters.py`, `tests/unit/test_screens_navigation.py`, `tests/unit/test_algorithms_and_serial.py`, `tests/e2e/test_tier1_features.py`–`test_tier5_adversarial.py`, `tests/e2e/screenshot_rubric.py`
- Migrate all existing `SettingsModal` references to `SettingsScreen`.
- Add comprehensive unit + E2E tests covering:
  - 5x-tap Developer unlock (PIN off vs. PIN on, wrong PIN rejection, `--dev` / `--mock` auto-unlock, Lock Now).
  - User categories (Sensor mode, Clinical alarm presets + custom bounds, Waveform sweep/grid/gain, Brightness + battery threshold + Shutdown/Reboot confirmation).
  - Developer categories (ESP32 UART commands + ACK toasts, Serial <-> Mock hot-swap + mock profile switching, Pipeline knobs, Live 1 Hz Diagnostics + Debug HUD, Kiosk toggle + Factory Reset).
  - Recording-lock enforcement while `RECORD` is active.
  - Virtual keyboard non-overlap on `SettingsScreen` (`1280x720`) and updated screenshot captures (`settings_user_screen.png`, `settings_dev_screen.png`).

---

## 9. Verification Checklist (Definition of Done)

- [ ] `python -m pytest` passes 100% in headless offscreen mode (`$env:QT_QPA_PLATFORM = "offscreen"`).
- [ ] `1280x720` screenshot rubric verifies zero clipped text, `>=44 px` touch hitboxes, and zero virtual keyboard overlap on both User and Developer views.
- [ ] Desktop smoke test (`python -m vitalsense5 --windowed --mock`) auto-unlocks Developer Mode, switches Mock profiles live, toggles Debug HUD, adjusts brightness dimmer, and persists changes across restart in `data/settings.json`.
- [ ] Production preview test (`python -m vitalsense5 --windowed --serial`) starts with Developer Mode hidden, unlocks cleanly via 5x tap on `"Settings"`, and re-syncs ESP32-S3 hardware settings on UART connect.
- [ ] All destructive actions (`Shutdown`, `Reboot`, `Reset Sensor`, `Restart App`, `Exit to Desktop`, `Factory Reset`) require explicit confirmation and are locked while `RECORD` is active.
