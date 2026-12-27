"""Application bootstrap and CLI entrypoint for VitalSense5."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys

from collections.abc import Callable

from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import QApplication

from vitalsense5.adapters import (
    InMemoryAuthStore,
    InMemoryPatientStore,
    InMemorySettingsStore,
    JsonSettingsStore,
    MockSessionCommandHandler,
    MockVitalDataAdapter,
    NoOpAlarmAudio,
    create_default_system_control,
)
from vitalsense5.backend import CloudStreamWorker, CloudSyncWorker, SerialVitalAdapter
from vitalsense5.contracts import (
    AlarmAudioPort,
    AuthPort,
    ConnectionState,
    PatientStorePort,
    SessionCommandPort,
    SettingsPort,
    SystemControlPort,
    VitalDataPort,
)
from vitalsense5.logging_setup import configure_logging
from vitalsense5.screens import MainWindow
from vitalsense5.storage import (
    SQLiteAuthStore,
    SQLiteDatabase,
    SQLitePatientStore,
    SQLiteSessionCommandHandler,
)
from vitalsense5.theme import app_base_qss, load_bundled_fonts

logger = logging.getLogger(__name__)
_APP_INSTANCE: QApplication | None = None


def _resolve_vital_adapter(
    *,
    patient_store: PatientStorePort,
    settings_store: SettingsPort | None = None,
    use_serial: bool | None = None,
    serial_port: str | None = None,
    baudrate: int | None = None,
) -> VitalDataPort:
    """Select SerialVitalAdapter or MockVitalDataAdapter without silent mock fallback on --serial."""
    persisted_port: str | None = None
    persisted_baud: int | None = None
    persisted_mode: str | None = None
    persisted_mock_profile: str = "normal"

    if settings_store is not None:
        try:
            persisted_port = str(settings_store.get_value("source.serial_port")).strip() or None
        except Exception:
            persisted_port = None
        try:
            persisted_baud = int(str(settings_store.get_value("source.baudrate")).strip())
        except Exception:
            persisted_baud = None
        try:
            persisted_mode = str(settings_store.get_value("source.adapter_mode")).strip() or None
        except Exception:
            persisted_mode = None
        try:
            persisted_mock_profile = (
                str(settings_store.get_value("source.mock_profile")).strip() or "normal"
            )
        except Exception:
            persisted_mock_profile = "normal"

    env_port = os.environ.get("VITALSENSE5_SERIAL_PORT", "").strip() or None
    resolved_port = serial_port or env_port or persisted_port or "/dev/ttyAMA0"

    env_baud_raw = os.environ.get("VITALSENSE5_BAUDRATE", "").strip()
    if baudrate is not None:
        resolved_baud = int(baudrate)
    elif env_baud_raw:
        resolved_baud = int(env_baud_raw)
    elif persisted_baud is not None:
        resolved_baud = persisted_baud
    else:
        resolved_baud = 460800

    explicit_serial = use_serial is True
    if use_serial is None:
        env_flag = os.environ.get("VITALSENSE5_SERIAL", "").strip().lower()
        if env_flag in ("1", "true", "yes", "on"):
            use_serial = True
            explicit_serial = True
        elif env_flag in ("0", "false", "no", "off"):
            use_serial = False
        elif persisted_mode == "Serial (ESP32)":
            use_serial = True
            explicit_serial = True
        elif persisted_mode == "Mock Simulator":
            use_serial = False

    if explicit_serial:
        # Safety: never silently fall back to synthetic mock vitals in explicit serial mode.
        # SerialVitalAdapter retries UART cleanly and surfaces DISCONNECTED if hardware is absent.
        if not os.path.exists(resolved_port):
            logger.error(
                "Serial port %s not found in hardware mode; starting SerialVitalAdapter in disconnected/reconnecting state (no mock fallback).",
                resolved_port,
            )
        return SerialVitalAdapter(
            port=resolved_port,
            baudrate=resolved_baud,
            patient_store=patient_store,
        )

    if use_serial is None and os.path.exists(resolved_port):
        try:
            return SerialVitalAdapter(
                port=resolved_port,
                baudrate=resolved_baud,
                patient_store=patient_store,
            )
        except Exception as exc:
            logger.warning(
                "Auto-detected serial port %s failed to initialize (%s); falling back to MockVitalDataAdapter.",
                resolved_port,
                exc,
            )

    return MockVitalDataAdapter(initial_profile=persisted_mock_profile)


def _resolve_dev_mode(
    *,
    dev_mode: bool | None = None,
    use_serial: bool | None = None,
) -> bool:
    if dev_mode is not None:
        return bool(dev_mode)
    env_dev = os.environ.get("VITALSENSE5_DEV", "").strip().lower()
    if env_dev in ("0", "false", "no", "off"):
        return False
    if env_dev in ("1", "true", "yes", "on"):
        return True
    # Developer Mode remains enabled by default for pilot/commissioning workflows
    _ = use_serial
    return True


def create_app(
    *,
    vital_port: VitalDataPort | None = None,
    patient_store: PatientStorePort | None = None,
    settings_store: SettingsPort | None = None,
    command_handler: SessionCommandPort | None = None,
    system_control: SystemControlPort | None = None,
    alarm_audio: AlarmAudioPort | None = None,
    adapter_factory: Callable[..., VitalDataPort] | None = None,
    db: SQLiteDatabase | None = None,
    auth_store: AuthPort | None = None,
    cloud_sync_worker: CloudSyncWorker | None = None,
    cloud_stream_worker: CloudStreamWorker | None = None,
    dev_mode: bool | None = None,
    kiosk: bool = False,
    tick_ms: int = 16,
    use_serial: bool | None = None,
    serial_port: str | None = None,
    baudrate: int | None = None,
    endurance_log: bool = False,
) -> MainWindow:
    """Create and wire the MainWindow with injected or default/serial adapters."""
    global _APP_INSTANCE
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
        _APP_INSTANCE = app
    elif isinstance(app, QApplication):
        _APP_INSTANCE = app

    load_bundled_fonts()
    if isinstance(app, QApplication):
        app.setStyleSheet(app_base_qss())

    resolved_db: SQLiteDatabase | None = db
    if resolved_db is None and os.environ.get("VITALSENSE5_DB_PATH", "").strip():
        resolved_db = SQLiteDatabase()

    if auth_store is not None:
        resolved_auth: AuthPort = auth_store
    elif resolved_db is not None:
        resolved_auth = SQLiteAuthStore(resolved_db)
    else:
        resolved_auth = InMemoryAuthStore()

    if patient_store is not None:
        resolved_patients: PatientStorePort = patient_store
    elif resolved_db is not None:
        resolved_patients = SQLitePatientStore(resolved_db)
    else:
        resolved_patients = InMemoryPatientStore()

    if settings_store is not None:
        resolved_settings = settings_store
    elif os.environ.get("VITALSENSE5_SETTINGS_PATH", "").strip():
        resolved_settings = JsonSettingsStore()
    else:
        resolved_settings = InMemorySettingsStore()

    # Only read persisted serial settings when backed by a persistent JsonSettingsStore
    # (or explicit settings_store), avoiding InMemorySettingsStore default "Serial (ESP32)"
    # forcing serial mode in unit tests that call create_app() without args.
    persisted_settings_for_adapter = (
        resolved_settings
        if (settings_store is not None or isinstance(resolved_settings, JsonSettingsStore))
        and isinstance(resolved_settings, JsonSettingsStore)
        else None
    )
    resolved_vital = (
        vital_port
        if vital_port is not None
        else _resolve_vital_adapter(
            patient_store=resolved_patients,
            settings_store=persisted_settings_for_adapter,
            use_serial=use_serial,
            serial_port=serial_port,
            baudrate=baudrate,
        )
    )
    if command_handler is not None:
        resolved_commands: SessionCommandPort = command_handler
    elif resolved_db is not None:
        resolved_commands = SQLiteSessionCommandHandler(
            resolved_db,
            patient_store=resolved_patients,
            auth_store=resolved_auth,
        )
    else:
        resolved_commands = MockSessionCommandHandler()
    resolved_sys = (
        system_control if system_control is not None else create_default_system_control()
    )
    resolved_audio = alarm_audio if alarm_audio is not None else NoOpAlarmAudio()

    def _default_adapter_factory(
        *,
        mode: str,
        serial_port: str,
        baudrate: int,
        mock_profile: str,
    ) -> VitalDataPort:
        if mode == "Mock Simulator":
            return MockVitalDataAdapter(initial_profile=mock_profile)
        return SerialVitalAdapter(
            port=serial_port,
            baudrate=baudrate,
            patient_store=resolved_patients,
        )

    resolved_factory = (
        adapter_factory if adapter_factory is not None else _default_adapter_factory
    )
    resolved_dev = _resolve_dev_mode(dev_mode=dev_mode, use_serial=use_serial)
    resolved_auth_for_window: AuthPort | None = auth_store
    if resolved_auth_for_window is None and resolved_db is not None:
        resolved_auth_for_window = resolved_auth

    window = MainWindow(
        vital_port=resolved_vital,
        patient_store=resolved_patients,
        settings_store=resolved_settings,
        command_handler=resolved_commands,
        system_control=resolved_sys,
        alarm_audio=resolved_audio,
        adapter_factory=resolved_factory,
        auth_store=resolved_auth_for_window,
        dev_mode=resolved_dev,
        kiosk=kiosk,
        tick_ms=tick_ms,
    )
    window.database = resolved_db  # type: ignore[attr-defined]
    window.auth_store = resolved_auth  # type: ignore[attr-defined]
    if cloud_sync_worker is not None:
        window.set_cloud_sync_worker(cloud_sync_worker)
    window.cloud_sync_worker = cloud_sync_worker  # type: ignore[attr-defined]
    if cloud_stream_worker is not None:
        window.set_cloud_stream_worker(cloud_stream_worker)
    window.cloud_stream_worker = cloud_stream_worker  # type: ignore[attr-defined]
    if endurance_log:
        window.start_endurance_test(show_toast=False)
    return window


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vitalsense5",
        description="VitalSense5 PyQt6 Frontend Monitor",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--windowed",
        action="store_true",
        help="Launch in fixed 1280x720 desktop test window (default)",
    )
    mode_group.add_argument(
        "--kiosk",
        action="store_true",
        help="Launch in frameless fullscreen kiosk mode for Raspberry Pi 5",
    )
    source_group = parser.add_mutually_exclusive_group()
    source_group.add_argument(
        "--mock",
        action="store_true",
        help="Use built-in mock vital data adapter",
    )
    source_group.add_argument(
        "--serial",
        action="store_true",
        help="Read 460800-baud NDJSON telemetry from ESP32-S3 over UART (never falls back to mock)",
    )
    parser.add_argument(
        "--serial-port",
        type=str,
        default=None,
        help="UART device path (default: $VITALSENSE5_SERIAL_PORT or /dev/ttyAMA0)",
    )
    parser.add_argument(
        "--baudrate",
        type=int,
        default=None,
        help="UART baud rate (default: $VITALSENSE5_BAUDRATE or 460800)",
    )
    parser.add_argument(
        "--dev",
        action="store_true",
        help="Auto-unlock Developer Mode settings at startup (also via VITALSENSE5_DEV=1 or --mock)",
    )
    parser.add_argument(
        "--tick-ms",
        type=int,
        default=16,
        help="UI polling interval in milliseconds (default: 16)",
    )
    parser.add_argument(
        "--endurance-log",
        action="store_true",
        help="Start/arm overnight idle battery endurance & integrity logger at launch",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for ``python -m vitalsense5`` and ``vitalsense5`` script."""
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    configure_logging()

    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv[:1])

    use_serial: bool | None = None
    if args.serial:
        use_serial = True
    elif args.mock:
        use_serial = False

    dev_mode: bool | None = True if (args.dev or args.mock) else None
    env_endurance = os.environ.get("VITALSENSE5_ENDURANCE_LOG", "").strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    endurance_log = bool(args.endurance_log or env_endurance)

    db = SQLiteDatabase()
    auth_store = SQLiteAuthStore(db)
    patient_store = SQLitePatientStore(db)
    settings_store = JsonSettingsStore()
    command_handler = SQLiteSessionCommandHandler(
        db,
        patient_store=patient_store,
        auth_store=auth_store,
        device_id=str(settings_store.get_value("device_id")),
    )
    window_holder: list[MainWindow] = []

    def _device_status_for_sync() -> dict[str, object]:
        if not window_holder:
            return {"battery_pct": 95, "uart_connected": False, "esp32_connected": False}
        st = window_holder[0].vital_port.device_status()
        return {
            "battery_pct": st.battery_percent,
            "uart_connected": st.uart_state == ConnectionState.CONNECTED,
            "esp32_connected": st.esp32_state == ConnectionState.CONNECTED,
        }

    cloud_api_key = str(settings_store.get_value("cloud_device_api_key"))
    cloud_worker = CloudSyncWorker(
        db,
        enabled=bool(settings_store.get_value("cloud_sync_enabled")),
        server_url=str(settings_store.get_value("cloud_server_url")),
        device_id=str(settings_store.get_value("device_id")),
        api_key=cloud_api_key,
        status_provider=_device_status_for_sync,
    )
    cloud_stream_worker = CloudStreamWorker(
        enabled=bool(settings_store.get_value("cloud_live_stream_enabled")),
        server_url=str(settings_store.get_value("cloud_server_url")),
        device_id=str(settings_store.get_value("device_id")),
        api_key=cloud_api_key,
    )
    app.aboutToQuit.connect(cloud_stream_worker.stop)
    app.aboutToQuit.connect(cloud_worker.stop)
    app.aboutToQuit.connect(db.flush_and_close)

    try:
        window = create_app(
            db=db,
            auth_store=auth_store,
            patient_store=patient_store,
            settings_store=settings_store,
            command_handler=command_handler,
            cloud_sync_worker=cloud_worker,
            cloud_stream_worker=cloud_stream_worker,
            dev_mode=dev_mode,
            kiosk=bool(args.kiosk),
            tick_ms=int(args.tick_ms),
            use_serial=use_serial,
            serial_port=args.serial_port,
            baudrate=args.baudrate,
            endurance_log=endurance_log,
        )
        window_holder.append(window)

        # Install clean POSIX signal handlers so SIGTERM/SIGINT finalize active endurance logs
        sig_flag: list[str] = []

        def _handle_posix_signal(signum: int, _frame: object) -> None:
            sig_flag.append(signal.Signals(signum).name.lower())

        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                signal.signal(sig, _handle_posix_signal)
            except (OSError, ValueError):
                pass

        sig_timer = QTimer()
        sig_timer.setInterval(250)

        def _poll_signals() -> None:
            if sig_flag:
                reason = sig_flag[0]
                sig_timer.stop()
                if window.is_endurance_running():
                    window.stop_endurance_test(reason=reason, show_toast=False)
                app.quit()

        sig_timer.timeout.connect(_poll_signals)
        sig_timer.start()

        cloud_worker.start()
        cloud_stream_worker.start()
        if not args.kiosk:
            window.show()

        return int(app.exec())
    finally:
        if window_holder and window_holder[0].is_endurance_running():
            try:
                window_holder[0].stop_endurance_test(reason="app_exit", show_toast=False)
            except Exception:
                pass
        cloud_stream_worker.stop()
        cloud_worker.stop()
        db.flush_and_close()


__all__ = ["create_app", "main"]
