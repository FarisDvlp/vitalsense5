"""Rotating file logging and global crash exception hooks for VitalSense5."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
import os
from pathlib import Path
import sys
import threading
from types import TracebackType
from typing import Any

_HANDLER_TAG = "_vitalsense5_rotating_handler"
_HOOKS_INSTALLED = False
_ORIG_SYS_EXCEPTHOOK = sys.excepthook
_ORIG_THREADING_EXCEPTHOOK = threading.excepthook


def resolve_default_log_dir() -> Path:
    """Resolve the default directory for VitalSense5 rotating log files."""
    env_dir = os.environ.get("VITALSENSE5_LOG_DIR", "").strip()
    if env_dir:
        return Path(env_dir)

    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "pyproject.toml").is_file() and (parent / "src" / "vitalsense5").is_dir():
            return parent / "logs"

    return Path.home() / ".local" / "share" / "vitalsense5" / "logs"


def _sys_excepthook(
    exc_type: type[BaseException],
    exc_value: BaseException,
    exc_tb: TracebackType | None,
) -> None:
    if issubclass(exc_type, KeyboardInterrupt):
        _ORIG_SYS_EXCEPTHOOK(exc_type, exc_value, exc_tb)
        return
    logging.getLogger("vitalsense5.crash").critical(
        "Unhandled exception in main thread",
        exc_info=(exc_type, exc_value, exc_tb),
    )
    for handler in logging.getLogger().handlers:
        try:
            handler.flush()
        except Exception:
            pass
    _ORIG_SYS_EXCEPTHOOK(exc_type, exc_value, exc_tb)


def _threading_excepthook(args: Any) -> None:
    thread_name = getattr(getattr(args, "thread", None), "name", "unknown-thread")
    logging.getLogger("vitalsense5.crash").critical(
        "Unhandled exception in thread %s",
        thread_name,
        exc_info=(args.exc_type, args.exc_value, args.exc_traceback),
    )
    for handler in logging.getLogger().handlers:
        try:
            handler.flush()
        except Exception:
            pass
    _ORIG_THREADING_EXCEPTHOOK(args)


def configure_logging(
    *,
    log_dir: Path | str | None = None,
    filename: str = "vitalsense5.log",
    level: int = logging.INFO,
    max_bytes: int = 5 * 1024 * 1024,
    backup_count: int = 5,
    install_hooks: bool = True,
) -> Path:
    """Configure rotating file logging (5 MB x 5 backups) and global crash hooks."""
    global _HOOKS_INSTALLED

    target_dir = Path(log_dir) if log_dir is not None else resolve_default_log_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    log_path = target_dir / filename

    root = logging.getLogger()
    root.setLevel(level)

    # Replace any previous VitalSense5 rotating handler to keep reconfiguration idempotent
    for existing in list(root.handlers):
        if getattr(existing, _HANDLER_TAG, False):
            root.removeHandler(existing)
            try:
                existing.close()
            except Exception:
                pass

    formatter = logging.Formatter(
        fmt="%(asctime)s.%(msecs)03d [%(levelname)s] %(threadName)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    file_handler = RotatingFileHandler(
        log_path,
        maxBytes=max(1024, int(max_bytes)),
        backupCount=max(1, int(backup_count)),
        encoding="utf-8",
    )
    file_handler.setLevel(level)
    file_handler.setFormatter(formatter)
    setattr(file_handler, _HANDLER_TAG, True)
    root.addHandler(file_handler)

    has_stream = any(
        isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
        for h in root.handlers
    )
    if not has_stream:
        stream_handler = logging.StreamHandler()
        stream_handler.setLevel(level)
        stream_handler.setFormatter(formatter)
        root.addHandler(stream_handler)

    if install_hooks and not _HOOKS_INSTALLED:
        sys.excepthook = _sys_excepthook
        threading.excepthook = _threading_excepthook
        _HOOKS_INSTALLED = True

    return log_path


__all__ = ["configure_logging", "resolve_default_log_dir"]
