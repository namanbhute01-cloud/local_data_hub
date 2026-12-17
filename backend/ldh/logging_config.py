from __future__ import annotations

import logging
import sys
from logging.handlers import RotatingFileHandler

from .config import Settings

_CONFIGURED_MARKER = "_ldh_handler"


def configure_logging(settings: Settings, service: str = "ldh") -> None:
    """Configure console + rotating file logging. Safe to call repeatedly."""
    level = getattr(logging, settings.log_level.upper(), logging.INFO)
    root = logging.getLogger()
    root.setLevel(level)

    # Remove pre-existing LDH handlers so repeated calls (tests, worker restart) do not duplicate.
    for handler in list(root.handlers):
        if getattr(handler, _CONFIGURED_MARKER, False):
            root.removeHandler(handler)
            try:
                handler.close()
            except Exception:  # pragma: no cover - defensive
                pass

    formatter = logging.Formatter(
        fmt="%(asctime)s %(levelname)s %(name)s [%(process)d] %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S%z",
    )

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)
    setattr(stream_handler, _CONFIGURED_MARKER, True)
    root.addHandler(stream_handler)

    if settings.env.lower() not in {"test", "testing"}:
        try:
            settings.logs_dir.mkdir(parents=True, exist_ok=True)
            file_handler = RotatingFileHandler(
                settings.logs_dir / f"{service}.log",
                maxBytes=5 * 1024 * 1024,
                backupCount=5,
                encoding="utf-8",
                delay=True,
            )
            file_handler.setFormatter(formatter)
            setattr(file_handler, _CONFIGURED_MARKER, True)
            root.addHandler(file_handler)
        except OSError:  # pragma: no cover - read-only deployments still log to stdout
            pass

    # Keep noisy third-party loggers from flooding the log file.
    logging.getLogger("uvicorn.access").setLevel(max(level, logging.INFO))
    logging.getLogger("httpx").setLevel(logging.WARNING)
