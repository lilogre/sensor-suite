"""GPIO hardware abstraction: LEDs, buttons and the collection-enable line.

Two implementations are provided:

* ``GpioHardware`` -- real Raspberry Pi GPIO using gpiozero (Pi 5 compatible
  through the lgpio backend).
* ``SimulatedHardware`` -- an in-memory stand-in used for development, tests
  and demos when the GPIO libraries or a Pi are not present.

``create_hardware(config, logger)`` picks the right one according to
``config.hardware_mode``.
"""

from __future__ import annotations

import logging
import platform
import threading
import time
from pathlib import Path
from typing import Callable, Optional

LED_NAMES = ("green", "red", "blue", "yellow")


class HardwareError(RuntimeError):
    """Raised when the GPIO hardware cannot be initialised."""


def _is_raspberry_pi() -> bool:
    model_file = Path("/proc/device-tree/model")
    try:
        return "raspberry pi" in model_file.read_text(encoding="utf-8", errors="ignore").lower()
    except OSError:
        return False


class GpioHardware:
    """Real GPIO access via gpiozero (works on Pi 5 with lgpio installed)."""

    def __init__(self, config):
        try:
            from gpiozero import Button, DigitalInputDevice, LED  # type: ignore
        except Exception as exc:  # pragma: no cover - depends on Pi hardware
            raise HardwareError(
                "gpiozero is not available (install it with: uv pip install gpiozero lgpio)"
            ) from exc

        self._log = logging.getLogger(__name__)
        self._lock = threading.RLock()
        self._leds: dict[str, object] = {}
        self._closed = False
        try:
            pins = {
                "green": config.pin_led_green,
                "red": config.pin_led_red,
                "blue": config.pin_led_blue,
                "yellow": config.pin_led_yellow,
            }
            for name, pin in pins.items():
                self._leds[name] = LED(pin, active_high=config.led_active_high, initial_value=False)

            self._picture_button = Button(
                config.pin_button_picture,
                pull_up=config.buttons_pull_up,
                bounce_time=config.button_bounce_time_s,
            )
            self._reset_button = Button(
                config.pin_button_reset,
                pull_up=config.buttons_pull_up,
                bounce_time=config.button_bounce_time_s,
            )
            self._collection_input = DigitalInputDevice(
                config.pin_collection_enable,
                pull_up=not config.collection_pull_down,
                active_state=True,
                bounce_time=config.button_bounce_time_s,
            )
        except Exception as exc:
            self.close()
            raise HardwareError(f"Failed to initialise GPIO pins: {exc}") from exc

        self._picture_callback: Optional[Callable[[], None]] = None
        self._reset_callback: Optional[Callable[[], None]] = None
        self._picture_button.when_pressed = self._on_picture_pressed
        self._reset_button.when_pressed = self._on_reset_pressed

    # -- callbacks ---------------------------------------------------------
    def _on_picture_pressed(self) -> None:
        cb = self._picture_callback
        if cb is not None:
            try:
                cb()
            except Exception:  # pragma: no cover - defensive
                self._log.exception("Picture button callback failed")

    def _on_reset_pressed(self) -> None:
        cb = self._reset_callback
        if cb is not None:
            try:
                cb()
            except Exception:  # pragma: no cover - defensive
                self._log.exception("Reset button callback failed")

    def set_button_callbacks(
        self,
        picture_callback: Optional[Callable[[], None]],
        reset_callback: Optional[Callable[[], None]],
    ) -> None:
        self._picture_callback = picture_callback
        self._reset_callback = reset_callback

    # -- LEDs --------------------------------------------------------------
    def led_on(self, name: str) -> None:
        with self._lock:
            self._leds[name].on()

    def led_off(self, name: str) -> None:
        with self._lock:
            self._leds[name].off()

    def led_states(self) -> dict[str, bool]:
        with self._lock:
            return {name: bool(led.is_lit) for name, led in self._leds.items()}

    # -- inputs ------------------------------------------------------------
    def collection_line_active(self) -> bool:
        try:
            return bool(self._collection_input.is_active)
        except Exception:
            self._log.exception("Failed to read collection-enable line")
            return False

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for led in getattr(self, "_leds", {}).values():
                try:
                    led.off()
                    led.close()
                except Exception:
                    pass
            for attr in ("_picture_button", "_reset_button", "_collection_input"):
                dev = getattr(self, attr, None)
                if dev is not None:
                    try:
                        dev.close()
                    except Exception:
                        pass


class SimulatedHardware:
    """In-memory hardware double for development and tests."""

    def __init__(self, config=None):
        self._log = logging.getLogger(__name__)
        self._lock = threading.RLock()
        self._leds = {name: False for name in LED_NAMES}
        self._led_history: list[tuple[float, str, bool]] = []
        self._collection_line = False
        self._picture_callback: Optional[Callable[[], None]] = None
        self._reset_callback: Optional[Callable[[], None]] = None

    # -- callbacks ---------------------------------------------------------
    def set_button_callbacks(
        self,
        picture_callback: Optional[Callable[[], None]],
        reset_callback: Optional[Callable[[], None]],
    ) -> None:
        self._picture_callback = picture_callback
        self._reset_callback = reset_callback

    # -- LEDs --------------------------------------------------------------
    def _set_led(self, name: str, state: bool) -> None:
        if name not in self._leds:
            raise ValueError(f"Unknown LED {name!r}")
        with self._lock:
            self._leds[name] = state
            self._led_history.append((time.monotonic(), name, state))
        self._log.debug("SIM LED %s -> %s", name, "ON" if state else "OFF")

    def led_on(self, name: str) -> None:
        self._set_led(name, True)

    def led_off(self, name: str) -> None:
        self._set_led(name, False)

    def led_states(self) -> dict[str, bool]:
        with self._lock:
            return dict(self._leds)

    def led_history(self) -> list[tuple[float, str, bool]]:
        with self._lock:
            return list(self._led_history)

    # -- inputs ------------------------------------------------------------
    def collection_line_active(self) -> bool:
        with self._lock:
            return self._collection_line

    def set_collection_line(self, active: bool) -> None:
        """Simulate the external collection-enable line going high/low."""
        with self._lock:
            self._collection_line = bool(active)
        self._log.info("SIM collection line -> %s", "HIGH" if active else "LOW")

    def press_picture_button(self) -> None:
        self._log.info("SIM picture button pressed")
        cb = self._picture_callback
        if cb is not None:
            cb()

    def press_reset_button(self) -> None:
        self._log.info("SIM reset button pressed")
        cb = self._reset_callback
        if cb is not None:
            cb()

    def close(self) -> None:
        with self._lock:
            for name in self._leds:
                self._leds[name] = False


def create_hardware(config, logger: Optional[logging.Logger] = None):
    """Create the hardware backend according to ``config.hardware_mode``."""
    logger = logger or logging.getLogger(__name__)
    mode = str(config.hardware_mode).lower()

    if mode == "sim":
        logger.info("Hardware mode 'sim': using simulated GPIO")
        return SimulatedHardware(config)

    if mode == "real":
        logger.info("Hardware mode 'real': using Raspberry Pi GPIO")
        return GpioHardware(config)

    if mode != "auto":
        raise ValueError(f"Unknown hardware_mode {config.hardware_mode!r}")

    # auto
    if _is_raspberry_pi():
        try:
            hw = GpioHardware(config)
            logger.info("Hardware mode 'auto': using Raspberry Pi GPIO on %s", platform.machine())
            return hw
        except Exception as exc:
            logger.warning("Real GPIO unavailable (%s); falling back to simulated GPIO", exc)
            return SimulatedHardware(config)

    logger.info("Hardware mode 'auto': not on a Raspberry Pi, using simulated GPIO")
    return SimulatedHardware(config)
