"""Central error handling: log failures and latch the red error LED.

Any recoverable or fatal failure anywhere in the application is routed through
``ErrorManager.report``.  The red LED stays on until the reset button is
pressed (``acknowledge``), which logs the acknowledgement and clears the LED.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Optional


@dataclass(frozen=True)
class ErrorRecord:
    timestamp: str
    source: str
    message: str


class ErrorManager:
    def __init__(self, hardware, logger: Optional[logging.Logger] = None):
        self._hw = hardware
        self._log = logger or logging.getLogger(__name__)
        self._lock = threading.RLock()
        self._active = False
        self._records: list[ErrorRecord] = []

    # ------------------------------------------------------------------
    def report(self, source: str, message: str, exc: Optional[BaseException] = None) -> None:
        """Log an error and turn on the red LED (latching until acknowledged)."""
        text = f"{message}: {exc}" if exc is not None else message
        self._log.error("[%s] %s", source, text)
        if exc is not None:
            self._log.debug("Traceback for %s", source, exc_info=exc)
        with self._lock:
            self._records.append(
                ErrorRecord(
                    timestamp=time.strftime("%Y-%m-%d %H:%M:%S"),
                    source=source,
                    message=text,
                )
            )
            self._active = True
            try:
                self._hw.led_on("red")
            except Exception:
                self._log.exception("Failed to turn on error LED")

    def acknowledge(self, source: str = "user") -> bool:
        """Reset the latched error condition. Returns True if one was active."""
        with self._lock:
            was_active = self._active
            self._active = False
            try:
                self._hw.led_off("red")
            except Exception:
                self._log.exception("Failed to turn off error LED")
        if was_active:
            self._log.info("Error condition acknowledged and reset (%s)", source)
        else:
            self._log.info("Reset button pressed (%s); no active error", source)
        return was_active

    def has_active_error(self) -> bool:
        with self._lock:
            return self._active

    def records(self) -> list[ErrorRecord]:
        with self._lock:
            return list(self._records)
