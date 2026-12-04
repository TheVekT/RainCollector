"""Standard logging configuration with UTF-8 rotating file output."""
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import sys
from typing import Optional

_CONFIGURED = False
_LOG_FORMAT = "%(asctime)s [%(levelname)s] [%(name)s] %(message)s"
_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


def setup_logging(
    log_dir: str | Path = "logs",
    level: str = "INFO",
    max_bytes: int = 10 * 1024 * 1024,
    backup_count: int = 10,
) -> logging.Logger:
    """Configure root logger for console and rotating UTF-8 file handlers."""
    global _CONFIGURED

    target_dir = Path(log_dir)
    target_dir.mkdir(parents=True, exist_ok=True)

    numeric_level = getattr(logging, level.upper(), logging.INFO)
    root_logger = logging.getLogger("raincollector")
    root_logger.setLevel(numeric_level)
    root_logger.propagate = False

    if _CONFIGURED:
        for handler in list(root_logger.handlers):
            root_logger.removeHandler(handler)
            handler.close()

    formatter = logging.Formatter(_LOG_FORMAT, datefmt=_DATE_FORMAT)

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setLevel(numeric_level)
    console_handler.setFormatter(formatter)

    app_file_handler = RotatingFileHandler(
        target_dir / "raincollector.log",
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    app_file_handler.setLevel(numeric_level)
    app_file_handler.setFormatter(formatter)

    error_file_handler = RotatingFileHandler(
        target_dir / "errors.log",
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    error_file_handler.setLevel(logging.ERROR)
    error_file_handler.setFormatter(formatter)

    root_logger.addHandler(console_handler)
    root_logger.addHandler(app_file_handler)
    root_logger.addHandler(error_file_handler)

    _CONFIGURED = True
    return root_logger


def get_logger(name: Optional[str] = None) -> logging.Logger:
    """Return a namespaced logger under the raincollector hierarchy."""
    if not name:
        return logging.getLogger("raincollector")
    if name.startswith("raincollector"):
        return logging.getLogger(name)
    return logging.getLogger(f"raincollector.{name}")
