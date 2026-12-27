"""Shared logging setup for capture, the web UI, and Gunicorn.

Docker already collects stdout, so the default is a stream handler only.
The historical ``FileHandler("app.log")`` had no size cap: capture imported
the web UI through ``malla.__init__``, inherited that handler, and wrote
every packet at INFO until the container filesystem filled up.
"""

from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .config import get_config

_CONFIGURED = False
_LOG_FORMAT = "%(asctime)s - %(name)s - %(levelname)s - %(message)s"
DEFAULT_LOG_FILE_MAX_BYTES = 10 * 1024 * 1024
DEFAULT_LOG_FILE_BACKUP_COUNT = 5


def _resolve_level(level_name: str) -> int:
    return getattr(logging, str(level_name).upper(), logging.INFO)


def configure_logging(*, force: bool = False) -> None:
    """Configure process-wide logging once.

    Always logs to stdout. A rotating file is added only when ``log_file``
    / ``MALLA_LOG_FILE`` is set, so a forgotten file cannot grow without
    bound. ``force`` rebuilds handlers; tests use it to isolate cases.
    """

    global _CONFIGURED  # noqa: PLW0603
    if _CONFIGURED and not force:
        return

    cfg = get_config()
    level = _resolve_level(cfg.log_level)
    formatter = logging.Formatter(_LOG_FORMAT)

    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    log_file = (cfg.log_file or "").strip()
    if log_file:
        path = Path(log_file)
        if path.parent != Path("."):
            path.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(
            RotatingFileHandler(
                path,
                maxBytes=DEFAULT_LOG_FILE_MAX_BYTES,
                backupCount=DEFAULT_LOG_FILE_BACKUP_COUNT,
                encoding="utf-8",
            )
        )

    root = logging.getLogger()
    if force:
        for handler in list(root.handlers):
            root.removeHandler(handler)
            handler.close()

    if not root.handlers:
        for handler in handlers:
            handler.setFormatter(formatter)
            handler.setLevel(level)
            root.addHandler(handler)
    root.setLevel(level)
    _CONFIGURED = True


def reset_logging_for_tests() -> None:
    """Clear the configured flag so a later test can reconfigure logging."""

    global _CONFIGURED  # noqa: PLW0603
    _CONFIGURED = False
