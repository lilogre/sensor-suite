"""Entry point for the Raspberry Pi 5 sensor recorder.

Run on the Pi with:   uv run main.py
Run in simulation:    SENSOR_HARDWARE_MODE=sim uv run main.py   (or edit config.py)

All user-editable settings live in config.py.
"""

from __future__ import annotations

import logging
import os
import signal
import sys
from typing import Optional

from app import SensorApplication
from config import Config

LOG_FORMAT = "%(asctime)s [%(levelname)-7s] %(threadName)s %(name)s: %(message)s"
LOG_DATEFMT = "%Y-%m-%d %H:%M:%S"


def setup_logging(config) -> tuple[logging.Logger, Optional[str]]:
    """Configure console + single shared file logging.

    Handlers are attached to the root logger so that logs from every module
    (``audio``, ``climate``, ``workers``, ``sensor_recorder.app`` ...) and
    worker thread end up in the same file.  The file is opened in append mode
    and reused across runs.  Returns (logger, startup_error).
    """
    logger = logging.getLogger("sensor_recorder")
    level = getattr(logging, str(config.log_level).upper(), logging.INFO)
    root = logging.getLogger()
    root.setLevel(level)
    logger.setLevel(level)
    logger.propagate = True

    for target in (root, logger):
        for handler in list(target.handlers):
            target.removeHandler(handler)
            try:
                handler.close()
            except Exception:
                pass

    formatter = logging.Formatter(LOG_FORMAT, datefmt=LOG_DATEFMT)
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(formatter)
    console.setLevel(level)
    root.addHandler(console)

    startup_error: Optional[str] = None
    try:
        config.log_dir.mkdir(parents=True, exist_ok=True)
        log_path = config.log_file
        file_handler = logging.FileHandler(log_path, mode="a", encoding="utf-8")
        file_handler.setFormatter(formatter)
        file_handler.setLevel(level)
        root.addHandler(file_handler)
        logger.info("Log file: %s", log_path)
    except Exception as exc:
        startup_error = f"Could not open log file {config.log_file}: {exc}"
        logger.exception(startup_error)
    return logger, startup_error


def main(argv: Optional[list[str]] = None) -> int:
    config = Config()
    mode_override = os.environ.get("SENSOR_HARDWARE_MODE")
    if mode_override:
        config.hardware_mode = mode_override.strip().lower()

    logger, startup_error = setup_logging(config)
    logger.info("Starting sensor recorder (Python %s, hardware_mode=%s)", sys.version.split()[0], config.hardware_mode)

    try:
        app = SensorApplication(config, logger=logger, startup_error=startup_error)
    except Exception as exc:
        logger.exception("Failed to initialise application: %s", exc)
        return 1

    def _handle_signal(signum, _frame) -> None:
        logger.info("Received signal %s; requesting shutdown", signum)
        app.stop()

    try:
        signal.signal(signal.SIGINT, _handle_signal)
        signal.signal(signal.SIGTERM, _handle_signal)
    except Exception:
        logger.exception("Could not install signal handlers")

    try:
        app.run()
    except Exception:
        logger.exception("Fatal error in application")
        return 1
    logger.info("Sensor recorder exited cleanly")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
