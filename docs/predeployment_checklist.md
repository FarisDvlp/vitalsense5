# VitalSense5 Pre-Deployment Checklist

> **Target Milestone:** Field / Pilot Trial with Real Subjects (2 GB Raspberry Pi 5 + ESP32-S3 on 2S2P 7000 mAh Battery)
> **Audit Baseline:** Verified against codebase (`284/284` tests passing via `pytest -q`, ESP32-S3 firmware built cleanly via `pio run -d firmware`)

---

## 1. Deployment Scope & Architectural Decisions

These decisions govern item priorities across this checklist:

| Area | Decision for Pilot Trial |
| --- | --- |
| **Target Environment** | Field / Pilot Trial with real subjects on battery — requires reliable recording flush, low-battery auto-shutdown, calibration/reference logging, and crash/audit logs. |
| **Audible Alarms** | **Visual-only** for this pilot (no speaker/buzzer attached). Disable or relabel `alarms.audio_enabled` in Settings so operators are not misled; defer audio drivers to post-pilot. |
| **Storage & Cloud Sync** | **Local-first SQLite** (patients, sessions, vitals) + **compressed raw PPG files (CSV/NDJSON)** on SD card + **USB export**. Cloud Sync is deferred to post-pilot. |
| **BP / PRV / RR Algorithms** | **New algorithms are currently being developed externally** and will be integrated later. Pipeline integration readiness is tracked in [Section 6](#6-new-algorithm-integration-readiness-incoming-bp-prv--rr). |

---

## 2. Readiness Snapshot

| Section | Focus | Status |
| --- | --- | --- |
| **P0 — Blockers** | Persistence, optical polarity, SpO2/PI, safety fail-modes, RPi 5 OS provisioning | Partially Complete (3.2.1–3.2.2, 3.3, 3.4 done; 3.1 & 3.2.3 remaining) |
| **P1 — Pilot-Hardening** | Low-battery shutdown, UART reliability, UX safeguards, logging | Implemented |
| **P2 — Performance** | Eliminate ~630 QSS reparses/sec, 200 Hz lock contention, canvas & DSP optimization | Implemented |
| **New Algorithm Integration** | Plug-in readiness for incoming BP, PRV, and RR algorithms | Pending Delivery |
| **Hardware Bench Sign-Off** | Physical verification on RPi 5 + ESP32-S3 + MAX30102 + INA219 + 7" LCD | Untested on Target |

---

## 3. P0 — Deployment Blockers (Must Complete Before Pilot)

### 3.1 Data Persistence & Recording Integrity
- [ ] **Replace `InMemoryPatientStore` and `MockSessionCommandHandler` with SQLite + Raw PPG Storage**
  - **Current Gap:** `src/vitalsense5/main.py:131-133, 150-154` hardcodes `InMemoryPatientStore()` (8 dummy patients in `src/vitalsense5/adapters/memory_stores.py:71-81`) and `MockSessionCommandHandler()` (`memory_stores.py:218-285`). Pressing **RECORD** writes zero data to disk, and all patient edits vanish on reboot.
  - **Action:** Implement `SqlitePatientStore` (WAL mode, `synchronous=NORMAL`) and `LocalSessionCommandHandler` that persists session metadata + vitals to SQLite and streams 200 Hz raw Red/IR PPG into compressed (`.csv.gz` or `.ndjson.gz`) per-session files on disk.
  - **Pass Criteria:** Create a patient, record a 2-minute session, reboot RPi 5, and confirm both patient record and compressed raw PPG + vitals survive intact.
- [ ] **Flush Active Recordings on App Close, Reboot, Shutdown, and `SIGTERM`/`SIGINT`**
  - **Current Gap:** `src/vitalsense5/screens/main_window.py:1051-1060` (`closeEvent`) stops timers and `vital_port` without calling `toggle_recording(False, ...)`; `src/vitalsense5/main.py:247-276` installs no POSIX `SIGTERM`/`SIGINT` handlers; `src/vitalsense5/screens/settings_screen.py:1653-1663` reboots/shuts down without stopping `vital_port` or flushing recordings.
  - **Action:** Register `SIGTERM`/`SIGINT` handlers that trigger clean Qt shutdown, finalize any active recording file + SQLite transaction, and close UART before exit/reboot/poweroff.
  - **Pass Criteria:** Send `systemctl stop vitalsense5` mid-recording and verify zero corrupt gzip/SQLite files.
- [ ] **Decide Fate of Orphaned `SessionCommandPort.save_snapshot()`**
  - **Current Gap:** `src/vitalsense5/contracts/ports.py:155-159` defines `save_snapshot()` which is not wired to any `MainScreen` button.
  - **Action:** Either wire a quick "Save Snapshot" action to SQLite or formally remove/deprecate it in favor of `RECORD`.
  - **Pass Criteria:** No dead/unimplemented contract methods remain in production wiring.

### 3.2 Sensor Signal Integrity & Missing Vitals
- [x] **Fix MAX30102 Raw Optical Polarity Inversion Before SQI / Preprocessing**
  - **Current Gap:** `firmware/src/sensor_manager.cpp:470-482` streams raw unsigned 18-bit ADC counts; `src/vitalsense5/backend/serial_vital_adapter.py:538` buffers `raw_ir` directly without inversion; `src/vitalsense5/algorithms/core/sqi.py:230-232` requires `skewness > 0.05`. Raw MAX30102 absorption pulses are inverted (systolic blood volume surge lowers photodiode counts -> negative skewness), risking **100% SQI rejection** on real hardware.
  - **Action:** Invert raw optical signal (`-raw` or `DC_max - raw`) or auto-orient polarity in `SerialVitalAdapter` / `preprocess_window()` and verify on real MAX30102 captures.
  - **Pass Criteria:** Live finger placement yields positive systolic pulse polarity and SQI pass rate > 90% on clean resting PPG.
  - **Implementation Note:** Added `orient_ppg_polarity()` in `src/vitalsense5/algorithms/core/preprocessing.py` and wired it into `PPGEdgePipeline.process_window()` (`auto_orient_polarity=True`) and `SerialVitalAdapter._run_fast_warmup_bpm()`. When bandpass skewness `< -0.05`, raw optical counts are reflected around their DC mean (`2*mean - raw`, preserving positive DC for PI/SpO2) and filtered pulses are inverted; physical MAX30102 bench sign-off remains in Section 7.
- [x] **Fix 1 Hz Telemetry `"f": 0` Bypassing 250 ms Finger-Off Debounce**
  - **Current Gap:** `serial_vital_adapter.py:528-532` debounces `finger == 0` in 200 Hz `"type": "s"` packets for 250 ms (50 samples), **but** `serial_vital_adapter.py:599-605` in `_handle_telemetry_packet()` immediately calls `_set_finger_off_locked()` on a single 1 Hz `"type": "t"` packet with `"f": 0` (which `firmware/src/sensor_manager.cpp:475-476` sets from the latest single sample). A 5 ms transient dip on a 1 Hz boundary wipes the entire 12,000-sample (60s) IR buffer.
  - **Action:** Make `"type": "s"` the authoritative debounced finger-presence source when streaming is active, or debounce `"f": 0` in telemetry as well.
  - **Pass Criteria:** A 50 ms simulated IR drop coinciding with a `"type": "t"` packet does not clear `_ir_buffer`.
  - **Implementation Note:** `SerialVitalAdapter._handle_telemetry_packet()` now ignores `"f": 0` while 200 Hz `"type": "s"` packets are actively streaming (`< 0.5s` since last sample packet), leaving the 250 ms `"type": "s"` debounce authoritative; telemetry `"f": 0` still triggers `FINGER_OFF` when sample streaming is idle.
- [ ] **Implement SpO2 & Perfusion Index (PI) in `SerialVitalAdapter`**
  - **Current Gap:** `serial_vital_adapter.py:132, 429-430, 438-439` hardcodes `pi_percent=None, spo2_percent=None`. Raw `Red` samples are not buffered for SpO2 ratio-of-ratios $R = (AC_{\text{red}}/DC_{\text{red}}) / (AC_{\text{ir}}/DC_{\text{ir}})$. `sqi.py:67-106` already computes `perfusion_index` (`edge_pipeline.py:212`), but the adapter discards it.
  - **Action:** Buffer raw `Red` alongside `IR`, implement ratio-of-ratios SpO2 with empirical calibration curve (e.g., $110 - 25R$ or quadratic fit clamped to physiological range), and wire PI using **median beat-to-beat AC/DC** (replacing outlier-sensitive `np.ptp(filt)` in `sqi.py`).
  - **Pass Criteria:** Real finger placement displays plausible SpO2 (within +/-2–3% of a reference pulse oximeter) and stable PI (%) under minor movement.

### 3.3 Clinical Safety & Failure Modes
- [x] **Remove Dangerous Silent Mock Fallback When `--serial` Fails**
  - **Current Gap:** `src/vitalsense5/main.py:64-84` silently falls back to `MockVitalDataAdapter()` if `/dev/ttyAMA0` is missing or fails to open, even when `--serial` is explicitly requested — risking fake healthy vitals displayed for a real subject. Additionally, `main_window.py:215-218, 770-773` silently swallows all exceptions from `self._vital_port.start()`.
  - **Action:** In `--serial` / hardware mode, never fall back to mock data. Surface a clear disconnected/hardware-fault banner and retry UART connection cleanly while logging errors.
  - **Pass Criteria:** Booting with `--serial` and unplugged ESP32 displays `--` vitals + `UART DISCONNECTED` error state (never synthetic vitals).
  - **Implementation Note:** `_resolve_vital_adapter()` now always returns `SerialVitalAdapter` when `--serial`, `VITALSENSE5_SERIAL=1`, or persisted `source.adapter_mode == "Serial (ESP32)"` is active (zero mock fallback). `MainWindow` now logs and displays an error toast if `vital_port.start()` raises.
- [x] **Fix Heartbeat Timeout Blind Spot on Initial Boot**
  - **Current Gap:** `serial_vital_adapter.py:618-621` returns `False` when `_last_packet_time is None`, leaving the UI stuck on `RECONNECTING` indefinitely if the ESP32 never transmits a first packet.
  - **Action:** Track adapter start time and transition to `DISCONNECTED` if no packet arrives within the startup grace period (e.g., 5s).
  - **Pass Criteria:** Powered-off ESP32 transitions cleanly from `RECONNECTING` to `DISCONNECTED` within 5 seconds.
  - **Implementation Note:** Added `_started_at` and configurable `startup_grace_s=5.0` to `SerialVitalAdapter._is_heartbeat_timed_out_locked()`.
- [x] **Align Settings UI with Visual-Only Pilot Alarms**
  - **Current Gap:** `main.py:158` wires `NoOpAlarmAudio()` (`src/vitalsense5/adapters/system_control.py:120-139`), while `settings_store.py:74-82` exposes an active `alarms.audio_enabled` toggle.
  - **Action:** Disable, hide, or clearly label `alarms.audio_enabled` as `"Visual-Only Mode (No Audio Hardware)"` for the pilot so operators do not assume audible alarms will sound.
  - **Pass Criteria:** Settings UI accurately reflects that alarms are visual-only.
  - **Implementation Note:** Relabeled `alarms.audio_enabled` to `"Audible Alarms (Visual-Only Mode)"` with explicit pilot description in `settings_store.py` and set `"alarms.audio_enabled": false` in `data/settings.json`.

### 3.4 Raspberry Pi 5 OS, Packaging & Kiosk Provisioning
- [x] **Create RPi 5 Deployment & Systemd Provisioning Files**
  - **Current Gap:** Repository has no `systemd` unit, `udev` rules (`/dev/ttyAMA0`), `polkit`/sudoers rules for `systemctl reboot`/`poweroff`, or `/boot/firmware/config.txt` UART0 configuration (`dtparam=uart0=on`).
  - **Action:** Add `deploy/vitalsense5.service` (with `Restart=always`, `KillSignal=SIGTERM`, `TimeoutStopSec=15`), `deploy/99-vitalsense5.rules` (serial group permissions), sudoers/polkit rule for reboot/poweroff, and `deploy/RPI5_SETUP.md`.
  - **Pass Criteria:** Fresh RPi 5 boots directly into VitalSense5 kiosk, reads `/dev/ttyAMA0` without `root`, and restarts cleanly on crash.
  - **Implementation Note:** Added `deploy/vitalsense5.service`, `deploy/99-vitalsense5.rules`, `deploy/90-vitalsense5-power.rules`, `deploy/vitalsense5-sudoers`, and `deploy/RPI5_SETUP.md`.
- [x] **Fix `LinuxRPiSystemControl.restart_application()` Under `python -m` & `systemd`**
  - **Current Gap:** `src/vitalsense5/adapters/system_control.py:73-78` calls `os.execv(sys.executable, [sys.executable, *sys.argv])`, which breaks package context when launched via `python -m vitalsense5` (`sys.argv[0]` becomes `.../__main__.py`).
  - **Action:** Cleanly flush/stop adapters and exit with a non-zero or configured restart code so `systemd` restarts the service cleanly (or re-exec with `-m vitalsense5` when not under systemd).
  - **Pass Criteria:** Tapping "Restart App" in Settings cleanly relaunches the application without import errors.
  - **Implementation Note:** Exits with code `42` when `INVOCATION_ID`/`NOTIFY_SOCKET` indicates `systemd` (`Restart=always`), and re-execs `[sys.executable, "-m", "vitalsense5", *sys.argv[1:]]` when launched via `__main__.py` outside `systemd`.
- [x] **Hide Mouse Cursor in Kiosk Mode**
  - **Current Gap:** `src/vitalsense5/main_window.py:433-451` (`set_kiosk_mode()`) does not set `Qt.CursorShape.BlankCursor`.
  - **Action:** Apply `QApplication.setOverrideCursor(Qt.CursorShape.BlankCursor)` when kiosk mode is active on touchscreens.
  - **Pass Criteria:** No stray mouse cursor appears on the 7" touchscreen.
  - **Implementation Note:** Applied `BlankCursor` override in `MainWindow.set_kiosk_mode(True)` and restored cleanly on exiting kiosk mode or `closeEvent()`.
- [x] **Fix Packaging & Test Runner Gotchas (`pyproject.toml`)**
  - **Current Gap:** `pyproject.toml:12` pins `PyQt6>=6.10` (may fail on RPi OS ARM64 apt/PyPI wheels); `pyproject.toml:32-35` excludes `assets/` from wheel `package-data`; `pyproject.toml:38` sets `pythonpath = ["src"]` without `"."`, causing bare `pytest -q` to fail on `tests/e2e/test_tier*.py` with `ModuleNotFoundError: No module named 'tests'`.
  - **Action:** Verify compatible `PyQt6` version constraint for RPi 5 ARM64, include `assets/` in package data, and update `pythonpath = ["src", "."]`.
  - **Pass Criteria:** Both `pytest -q` and `python -m pytest -q` pass 100%, and installed wheel locates all icons/fonts/assets.
  - **Implementation Note:** Relaxed to `PyQt6>=6.4` and `Pillow>=10.0`, added `[tool.setuptools.data-files]` for `assets/fonts/*.ttf` and `assets/icons/*.svg` with `sys.prefix/share/vitalsense5/assets` fallback in `theme/fonts.py`, and set `pythonpath = ["src", "."]`.

---

## 4. P1 — Pilot-Hardening (Reliability, Battery Safety & Operator UX)

### 4.1 Power Management & Safe Low-Battery Shutdown
- [x] **Implement Critical Low-Battery Auto-Shutdown**
  - **Current Gap:** No automatic shutdown when the 2S2P Li-ion pack drops to critical SoC/voltage, risking SD card / SQLite corruption on sudden power cut.
  - **Action:** Trigger a visible countdown warning at <=10% SoC and automatically flush active recordings + execute clean `systemctl poweroff` at <=5% SoC (or pack voltage <= 6.2V).
  - **Pass Criteria:** Simulated critical battery telemetry flushes open recording and initiates clean shutdown.
  - **Implementation Note:** Added `MainWindow._handle_battery_safety()` with throttled <=10% warning toast, 15s critical countdown at <=5% SoC or <=6.2V (cancelled if charging), automatic recording flush + `vital_port.stop()` + `shutdown_device()`, and guard against uninitialized `0% / 0.0V` telemetry.
- [x] **Verify Power Action Return Codes & HDMI Backlight Interface**
  - **Current Gap:** `system_control.py:59-71` ignores `systemctl reboot`/`poweroff` exit codes (silent failure if polkit/sudoers is missing). `system_control.py:42-57` relies on `/sys/class/backlight` with a software dimmer fallback that saves zero battery on HDMI displays.
  - **Action:** Surface UI error toast if reboot/poweroff fails; verify whether the Waveshare 7" HDMI LCD supports hardware backlight control (PWM/USB HID/DDC) and wire it if available.
  - **Pass Criteria:** Reboot/Poweroff succeed or show an actionable error; brightness slider behavior matches actual display hardware.
  - **Implementation Note:** `LinuxRPiSystemControl` now executes `systemctl reboot`/`poweroff` via `subprocess.run()` and returns `(False, ...)` with stderr on non-zero exit codes; `set_brightness()` also checks optional `ddcutil` DDC/CI hardware backlight before falling back to the Qt software dimmer.

### 4.2 UART Link Reliability & Non-Blocking Settings
- [x] **Monitor `seq` and `ts` Fields for Dropped UART Packets**
  - **Current Gap:** `serial_vital_adapter.py:506-548` ignores `seq` and `ts` in 200 Hz `"type": "s"` packets, allowing silent time discontinuities in the 60s PPG buffer.
  - **Action:** Track `seq` deltas, increment a diagnostic packet-loss counter, and mark/interpolate or invalidate windows with excessive drops.
  - **Pass Criteria:** Artificially dropping 10 packets increments the drop counter and flags window quality appropriately.
  - **Implementation Note:** Added `seq`/`ts` tracking with 32-bit wrap handling in `SerialVitalAdapter`, exposed `uart_packet_drops` in `DiagnosticsSnapshot` and Diagnostics UI, and invalidate windows with >5% missing samples (`UART_PACKET_LOSS` / `SensorState.POOR_SIGNAL`).
- [x] **Move Blocking UART TX Out of the GUI Thread**
  - **Current Gap:** `SettingsCoordinator` (`src/vitalsense5/screens/settings_screen.py:1543, 1598, 1667, 1677, 1714-1721, 1730`) calls `send_command()` synchronously on the UI thread (up to 500 ms each; ~1.5 s freeze on `dev.factory_reset`).
  - **Action:** Dispatch UART commands on a worker thread / `QThreadPool` with async callback for UI feedback.
  - **Pass Criteria:** Triggering factory reset or sensor switch causes zero UI frame drops.
  - **Implementation Note:** Added `_dispatch_hw_tx()` worker thread + `_hw_tx_finished` Qt signal in `SettingsCoordinator` for all `HardwareCommandPort` calls (`sensor.mode`, `hw.ir_finger_threshold`, `hw.led_*`, `hw.reset_sensor`, `hw.get_status`, and `dev.factory_reset`).
- [x] **Fix ESP32 Premature Command `ack`**
  - **Current Gap:** `firmware/src/uart_comms.cpp:264-271` immediately sends `{"type":"ack",...,"ok":1}` before Core 1 executes `g_cmdQueue` and ignores `xQueueSend` failure.
  - **Action:** Check `xQueueSend` return value and emit `ack` only after Core 1 executes the command (or report `ok:0` on queue full / sensor error).
  - **Pass Criteria:** Disconnecting a MAX30102 sensor and switching to it returns `ok:0` instead of a false `ok:1`.
  - **Implementation Note:** Added `CommandAck` + `g_cmdAckQueue` (Core 1 -> Core 0) in `firmware/include/protocol_types.h`, `firmware/src/main.cpp`, `firmware/src/uart_comms.cpp`, and `firmware/src/sensor_manager.cpp`. `uart_comms.cpp` checks `xQueueSend` (`cmd_queue_full` on overflow) and emits Core 1's post-execution `ack`/`err`; `SensorManager::applyCommand(SET_SENSOR_MODE)` now returns `false` if the requested sensor is absent. *(Firmware compilation/flashing on ESP32-S3 hardware remains for bench sign-off.)*
- [x] **Respect Persisted Serial Settings on Boot**
  - **Current Gap:** `src/vitalsense5/main.py:47-52` ignores `data/settings.json` for serial port/baud/mode, and `main_window.py:234-250` (`_sync_launch_settings`) overwrites `source.adapter_mode` on startup.
  - **Action:** Load persisted serial port/baud/adapter mode from `settings.json` unless explicitly overridden by CLI flags.
  - **Pass Criteria:** Changing baud/port in Settings persists across app restarts.
  - **Implementation Note:** `create_app()` now resolves `JsonSettingsStore` before `_resolve_vital_adapter()` and honors persisted `source.adapter_mode`, `source.serial_port`, `source.baudrate`, and `source.mock_profile` unless overridden by CLI flags or env vars.

### 4.3 Operator UX, Time Integrity & Kiosk Security
- [x] **Decouple `overall_valid` Per Vital & Add Fast Warm-Up Display**
  - **Current Gap:** `edge_pipeline.py:242-247` ANDs all estimators and `serial_vital_adapter.py:392-396` discards the entire update if `not result["is_valid"]` (an invalid RR blanks out valid BPM/PRV/BP). Additionally, `serial_vital_adapter.py:353` blocks all inference for 60 full seconds (12,000 samples).
  - **Action:** Emit per-vital validity flags (`bpm_valid`, `spo2_valid`, `pi_valid`, `rr_valid`, `prv_valid`, `bp_valid`) and compute fast BPM/SpO2/PI within 5–10s while displaying a warm-up progress indicator for 60s-window vitals.
  - **Pass Criteria:** BPM, SpO2, and PI appear within 10 seconds of finger placement; an invalid RR does not blank out BPM.
  - **Implementation Note:** `PPGEdgePipeline` now emits `rr_valid`, `prv_valid`, `bp_valid`, `bpm_valid` and decouples `is_valid` across estimators; `SerialVitalAdapter` populates each vital independently, computes fast warm-up HR (BPM) once >=5s of IR is buffered, and reports `"Calibrating: Xs / 60s"` on `PPGCanvasWidget`. *(SpO2 & PI remain tracked in 3.2.3.)*
- [x] **Add RTC / NTP Clock-Sync Warning**
  - **Current Gap:** RPi 5 without an RTC battery or Wi-Fi/NTP can boot with stale timestamps, corrupting clinical session chronology.
  - **Action:** Check system year/time-sync status on startup (e.g., `timedatectl` or year < 2025) and show a non-blocking banner prompting operator to verify/set clock.
  - **Pass Criteria:** Setting system clock to 1970/2020 triggers visible clock-sync warning.
  - **Implementation Note:** Added `check_system_clock_integrity()` and `MainWindow._check_clock_on_startup()` checking `year < 2025` and Linux `timedatectl` NTP sync status.
- [x] **Update Header Cloud Pill for Local-First Mode**
  - **Current Gap:** `serial_vital_adapter.py:214` hardcodes `CloudState.OFFLINE`, showing a permanent offline warning pill.
  - **Action:** Display `"LOCAL"` (neutral badge) or hide the Cloud status pill while Cloud Sync is deferred.
  - **Pass Criteria:** Operators are not alarmed by a persistent red/amber offline indicator during normal local operation.
  - **Implementation Note:** Added `StatusHeaderBar.set_local_only_mode(True)` (enabled across all screens in `MainWindow`) rendering a neutral `"LOCAL"` badge in `COLORS.TEXT_SECONDARY` for `CloudState.OFFLINE`.
- [x] **Harden Kiosk Security Defaults**
  - **Current Gap:** `data/settings.json:28-29` ships with `"dev.pin_enabled": false` and plaintext `"dev.pin_code": "5555"`. `F11` (`main_window.py:1024-1027`) exits kiosk mode even when Developer Mode is locked.
  - **Action:** Enable PIN by default for pilot builds, store salted hash instead of plaintext PIN, and guard `F11` behind Developer Mode unlock.
  - **Pass Criteria:** Subject/operator cannot accidentally exit kiosk or open Developer Settings without PIN.
  - **Implementation Note:** Per pilot requirement (**keep Developer Mode ON by default**), `_resolve_dev_mode()` defaults to `True` and `dev.pin_enabled` remains `false` by default. `JsonSettingsStore` now persists salted SHA-256 `dev.pin_hash` instead of plaintext `dev.pin_code` (`data/settings.json` updated), and `F11` is guarded behind Developer Mode unlock whenever `dev.pin_enabled` is enabled.

### 4.4 Logging & Crash Diagnostics
- [x] **Configure Rotating File Logging & Global Crash Hooks**
  - **Current Gap:** `src/vitalsense5/main.py` never calls `logging.basicConfig()`, so backend/adapter warnings and exceptions are lost on headless kiosk runs.
  - **Action:** Configure `RotatingFileHandler` (e.g., `logs/vitalsense5.log`, 5 MB x 5 backups) plus `sys.excepthook` and `threading.excepthook` writing crash tracebacks to disk.
  - **Pass Criteria:** Unhandled exception in UI or serial thread writes full timestamped traceback to `logs/vitalsense5.log`.
  - **Implementation Note:** Added `src/vitalsense5/logging_setup.py` (`configure_logging()`, 5 MB x 5 rotating backups, `sys.excepthook` & `threading.excepthook`) wired into `vitalsense5.main.main()`.

---

## 5. P2 — Performance Optimizations (2 GB RPi 5 & Battery Life)

- [x] **Eliminate ~630 QSS `setStyleSheet()` Reparses/sec & ~210 Layout Passes/sec**
  - **Current Bottleneck:** At 30 Hz polling (`main_window.py:934-950`):
    - `StatusHeaderBar.update_device_status()` (`src/vitalsense5/widgets/header_bar.py:338-402`) runs 30x/sec across all 3 screens (90x/sec) and unconditionally calls `setStyleSheet()` on battery, cloud, and UART labels (~270 reparses/sec).
    - `VitalColumnWidget.set_value()` (`src/vitalsense5/widgets/vital_column.py:229-234`) and `BPColumnWidget.set_bp()`/`set_pr()` (`vital_column.py:433-474`) run ~330 QSS reparses/sec + ~210 `_fit_font_size()` / `setGeometry()` layout passes/sec even when values and alarm states are unchanged.
    - `PPGCanvasWidget.update_device_status()` (`src/vitalsense5/widgets/ppg_canvas.py:194-265`) adds ~30 reparses/sec.
  - **Action:** Diff previous vs new values/states before mutating styles or text; throttle clock label updates to 1 Hz; skip updates on non-visible stacked screens.
  - **Pass Criteria:** Idle CPU usage on RPi 5 drops measurably (target < 15–20% single-core CPU for UI thread).
  - **Implementation Note:** Added state diffing in `StatusHeaderBar`, `VitalColumnWidget`, `BPColumnWidget`, and `PPGCanvasWidget`; throttled clock updates to 1 Hz and skipped non-visible screen updates in `MainWindow._on_poll_tick()` (syncing on screen switch).
- [x] **Optimize 200 Hz Normalizer Hot Path Inside `self._lock`**
  - **Current Bottleneck:** `serial_vital_adapter.py:539-547` runs all 3 normalizers (`_red_normalizer`, `_ir_normalizer`, `_filtered_ir_normalizer`) with O(N) `max(self._window)` over 400 elements **inside** `self._lock` (~240,000 comparisons/sec). *(Note: `json.loads()` is already outside the lock at lines 449–460.)*
  - **Action:** Normalize only the currently selected `self._ppg_channel` (or move normalization outside `self._lock`) and replace O(N) `max()` with an O(1) monotonic deque or decaying peak tracker (`serial_vital_adapter.py:53-108`).
  - **Pass Criteria:** Serial RX thread stays < 5% CPU at 200 Hz with zero lock stalls on the UI thread.
  - **Implementation Note:** Replaced O(N) `max()` with O(1) amortized `_SlidingWindowMax` monotonic deque and normalized only the active `self._ppg_channel` in `SerialVitalAdapter._handle_sample_packet()`.
- [x] **Cache `PPGCanvasWidget` Background Grid & Decimate Waveform**
  - **Current Bottleneck:** `src/vitalsense5/widgets/ppg_canvas.py:287-379` redraws the full grid and plots 2,000–3,000 individual points every 33 ms.
  - **Action:** Cache background + grid in a `QPixmap` (regenerated only on resize), downsample waveform to <= 1 min/max envelope pair per pixel column, and render via `QPolygonF` + `drawPolyline()`.
  - **Pass Criteria:** Smooth 30 FPS waveform rendering on RPi 5 without frame jitter.
  - **Implementation Note:** Added `_bg_pixmap` caching (invalidated on resize / grid toggle / sweep window change) and min/max per-pixel-column decimation rendered via `QPolygonF` + `drawPolyline()`.
- [x] **Deduplicate DSP Passes in `PPGEdgePipeline`**
  - **Current Bottleneck:** `evaluate_sqi()` (`src/vitalsense5/algorithms/core/sqi.py:343`) repeats a 4th-order `filtfilt` already performed by `preprocess_window()` (`edge_pipeline.py:222`). Systolic peak detection (`detect_systolic_peaks()`) runs **3 separate times** across `rr_estimator.py:401`, `prv_estimator.py:359`, and `bp_feature_extraction.py:1077` -> `morphology.py:591`.
  - **Action:** Pass pre-filtered signal and shared systolic peaks from `PPGEdgePipeline` into SQI and downstream estimators.
  - **Pass Criteria:** Total 1 Hz inference latency drops by > 40% with identical numerical outputs on unit tests.
  - **Implementation Note:** `PPGEdgePipeline.process_window()` now executes `apply_bandpass_filter()` once (reused by `orient_ppg_polarity()`, `evaluate_sqi()`, and `preprocess_window()`) and `detect_systolic_peaks()` once (passed via `precomputed_peaks` to `RREstimator`, `PRVEstimator`, and `BPEstimator`).

---

## 6. New Algorithm Integration Readiness (Incoming BP, PRV & RR)

Because new **BP**, **PRV**, and **RR** algorithms are currently being developed externally and will be integrated later, prepare the pipeline now so drop-in integration is clean and safe:

- [ ] **Define Clean Estimator Contracts & Independent Validity**
  - Ensure `PPGEdgePipeline` passes a structured window object containing: (a) polarity-corrected raw IR & Red arrays (for SpO2, PI, and RIIV 0.1–0.5 Hz baseline wander), (b) bandpass-filtered IR (0.5–8.0 Hz), (c) shared systolic peaks & SQI metrics, and (d) optional patient metadata (age/gender/calibration offset).
- [ ] **Preserve Unfiltered / Low-Frequency Signal for New RR Algorithm (RIIV Fix)**
  - **Current Placeholder Issue:** `edge_pipeline.py:229` passes 0.5–8.0 Hz bandpass-filtered `prep.normalized` with `is_filtered=True` to `RREstimator.estimate()`, which falls back to `proc_sig` (`rr_estimator.py:424-426`), completely stripping the 0.1–0.5 Hz RIIV respiratory band. Ensure the new RR algorithm receives the unstripped raw/detrended IR signal.
- [ ] **Track Known Current Placeholder Limitations (To Be Replaced)**
  - Current `BPEstimator` uses uncalibrated VitalDB XGBoost with SBP MAE = **14.57 mmHg** / DBP MAE = **8.63 mmHg** (BHS Grade D), and `model_metadata.json:515-543` describes a 3-model Ridge stack (`xgb+lgb+cat`) that is not actually loaded.
  - Until the new algorithms arrive, display an `"Experimental / Research"` badge on BP (or allow toggling BP display during early bench testing).
- [ ] **Post-Drop Acceptance & RPi 5 Benchmark Gates (Run Once New Algorithms Arrive)**
  - [ ] Verify inference latency per cycle stays well below the 1 Hz update budget on RPi 5 ARM64.
  - [ ] Verify peak resident memory (RSS) stays safely within the 2 GB RPi 5 budget alongside PyQt6 + SQLite.
  - [ ] Validate against recorded real-hardware MAX30102 NDJSON replay traces before field use.

---

## 7. Physical Hardware Bench Sign-Off (Requires Real Hardware)

These items cannot be verified in simulation and must be signed off on the assembled RPi 5 + ESP32-S3 unit:

- [ ] **MAX30102 Optical Polarity Check:** Capture 30s raw IR & Red from both Bus 0 (On-Board) and Bus 1 (Finger Clip) breakout modules and confirm pulse orientation matches `sqi.py` skewness sign.
- [ ] **Waveshare 7" HDMI LCD Verification:** Confirm native resolution scaling, touch calibration, hidden cursor (`BlankCursor`), and whether hardware backlight dimming is supported.
- [ ] **INA219 Shunt & Polarity Verification:** Confirm physical shunt resistor is `0.1 Ohm (R100)` (`firmware/src/power_monitor.cpp:33`) and verify `INA219_CHARGE_CURRENT_SIGN` shows positive current while charging and negative while discharging (or matches UI convention).
- [ ] **ESP32-S3 Multi-Chunk I2C FIFO Burst Stress Test:** Stress-test `readFifoBurst_()` (`firmware/src/sensor_manager.cpp:141-174`) under >10-sample (>60-byte) FIFO backlogs to verify repeated `bus->requestFrom()` chunking does not corrupt sample alignment on real ESP32-S3 I2C hardware.
- [ ] **60-Minute Battery Soak & Thermal Test:** Run continuous 200 Hz UART streaming + active `RECORD` on battery for 60 minutes; verify zero memory leaks, no `vcgencmd get_throttled` undervoltage/thermal flags, stable 30 FPS UI, and intact recorded files.
- [ ] **On-Device Test Suite & Wheel Install:** Install VitalSense5 on the target RPi 5 OS image and confirm `pytest -q` passes 100% (`259/259` + newly added tests).

---

## 8. Feature & Tooling Ideas — Users (Clinicians & Pilot Operators)

High-value additions to improve usability, trust, and data quality during real-subject pilot trials:

1. **Progressive Warm-Up Bar + Fast Vitals**
   - Show `"Calibrating: 18s / 60s"` on `PPGCanvasWidget` when a finger is first placed; display BPM, SpO2, and PI within 5–10s while 60s-window metrics (RR, PRV, BP) finish filling.
2. **Session History Browser, Trend Review & One-Tap USB Export**
   - Allow operators to browse past pilot sessions per patient, inspect summary stats/trends, and export clean **CSV + PDF summary reports** directly to a plugged-in USB flash drive (with safe unmount).
3. **1-Point Per-Patient Reference Cuff Entry / Calibration**
   - Let pilot operators enter a subject's reference cuff SBP/DBP (and optional reference SpO2/HR) during a session — both to calibrate BP offsets and to create ground-truth paired datasets for validating the incoming BP/PRV/RR algorithms.
4. **Event Markers & Operator Notes During Recording**
   - One-tap timestamped tags during an active `RECORD` session (e.g., *"Resting"*, *"Movement"*, *"Cuff Taken"*, *"Sensor Adjusted"*) stored in SQLite to make post-pilot analysis vastly easier.
5. **Battery Runtime Estimator**
   - Combine INA219 voltage/current draw with the 2S2P 7000 mAh pack model to show estimated remaining runtime (e.g., `~3h 40m left`) alongside percentage.
6. **Visual Alarm Event Log**
   - Keep a timestamped in-session log of all vital threshold breaches (parameter, peak value, duration) accessible from the patient/session screen so visual alarms aren't missed if an operator looks away.
7. **Post-Pilot Deferred Ideas (When Hardware/Scope Expands)**
   - **Audible Alarm Driver (ALSA / GPIO Piezo Buzzer)** paired with an ICU-standard **2-Minute Alarm Silence / Mute** button on `MainScreen`.
   - **Offline-Queued Cloud Sync** (e.g., Supabase/REST with local outbox queue and TLS sync when Wi-Fi is available).

---

## 9. Feature & Tooling Ideas — Developers (Commissioning, Debugging & Ops)

High-value tooling to dramatically speed up hardware bring-up, algorithm iteration, and field troubleshooting:

1. **Raw UART NDJSON Capture & Offline Replay Mode**
   - Add a `--replay <file.ndjson.gz>` adapter mode that feeds real ESP32-S3 captures directly into `SerialVitalAdapter` on a developer laptop. Essential for deterministically debugging MAX30102 polarity, SQI thresholds, SpO2 calibration, and the incoming BP/PRV/RR algorithms without needing the physical rig plugged in.
2. **Hardware Commissioning Self-Test Wizard (Developer Settings)**
   - One-click pre-trial check that verifies: UART link + latency, firmware version, Bus 0 & Bus 1 MAX30102 Part IDs, INA219 voltage/current sanity, SQLite read/write, SD free space, and RTC clock validity — outputting a green/red pass report.
3. **One-Tap USB Debug Bundle Export**
   - Button in Developer Settings that zips rotating logs, crash tracebacks, sanitized `settings.json`, `systemd` journal snippet, and a 10s UART sample directly to a USB stick for field debugging without SSH.
4. **RPi 5 System Health Telemetry in Diagnostics Screen**
   - Display live CPU temperature (`/sys/class/thermal/thermal_zone0/temp`), throttling/undervoltage flags (`vcgencmd get_throttled`), RAM usage (critical on 2 GB Pi 5), SD card free space, and UART `seq` packet-drop count.
5. **Automated Provisioning & Preflight CLI (`vitalsense5-doctor`)**
   - Provide `deploy/install_rpi5.sh` (installs service, udev rules, polkit rules, dependencies) and a `vitalsense5-doctor` CLI command that validates permissions, `/dev/ttyAMA0`, Python packages, and disk health before starting the kiosk.
6. **Firmware Protocol Version Handshake**
   - Include `"fw_ver"` (e.g., `"1.2.0"`) in the ESP32-S3 1 Hz `"type": "t"` telemetry packet so the RPi 5 app immediately warns developers if firmware and Python software protocol versions drift out of sync.
