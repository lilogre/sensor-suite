"""Application state machine: ties hardware inputs, LEDs and worker threads together.

The main loop never blocks on sensors, camera or analysis.  It polls the
collection-enable line, handles button events via thread-safe flags, and
supervises the background workers.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Optional

from errors import ErrorManager
from hardware import create_hardware
from workers import CollectionWorker, PictureWorker

LOG = logging.getLogger("sensor_recorder.app")


class SensorApplication:
    def __init__(self, config, hardware=None, logger: Optional[logging.Logger] = None, startup_error: Optional[str] = None):
        self._cfg = config
        self._log = logger or LOG
        self._hw = hardware if hardware is not None else create_hardware(config, self._log)
        self._errors = ErrorManager(self._hw, self._log)
        self._startup_error = startup_error

        self._picture_requested = threading.Event()
        self._reset_requested = threading.Event()
        try:
            self._hw.set_button_callbacks(self._request_picture, self._request_reset)
        except Exception:
            self._log.exception("Failed to register button callbacks")
            self._errors.report("hardware", "Failed to register button callbacks")

        self._collection: Optional[CollectionWorker] = None
        self._picture: Optional[PictureWorker] = None
        self._running = False
        self._line_prev = False
        self._shutdown_deadline_s = 20.0

    # -- properties / helpers ---------------------------------------------
    @property
    def hardware(self):
        return self._hw

    @property
    def errors(self) -> ErrorManager:
        return self._errors

    # -- button callbacks (called from GPIO thread or test code) ----------
    def _request_picture(self) -> None:
        self._picture_requested.set()

    def _request_reset(self) -> None:
        self._reset_requested.set()

    # -- lifecycle ---------------------------------------------------------
    def stop(self) -> None:
        self._running = False

    def run(self) -> None:
        cfg = self._cfg
        log = self._log
        self._running = True

        try:
            cfg.ensure_dirs()
        except Exception as exc:
            self._errors.report("storage", "Could not create output directories", exc)

        if self._startup_error:
            self._errors.report("logging", self._startup_error)

        try:
            self._hw.led_on("green")
        except Exception as exc:
            self._errors.report("hardware", "Failed to turn on running LED", exc)

        log.info("Application started; waiting for inputs")
        try:
            while self._running:
                self._reap_workers()
                self._handle_reset_button()
                self._handle_picture_button()
                self._handle_collection_line()
                time.sleep(max(0.001, float(cfg.main_loop_sleep_s)))
        except Exception as exc:
            self._errors.report("app", "Main loop failure", exc)
            log.exception("Main loop terminated unexpectedly")
        finally:
            self._shutdown()

    def _shutdown(self) -> None:
        log = self._log
        log.info("Shutting down...")
        if self._collection is not None and self._collection.is_alive():
            self._collection.request_stop()
            self._collection.join(timeout=self._shutdown_deadline_s)
            if self._collection.is_alive():
                log.warning("Collection worker did not finish before shutdown timeout")
        if self._picture is not None and self._picture.is_alive():
            self._picture.join(timeout=self._shutdown_deadline_s)
            if self._picture.is_alive():
                log.warning("Picture worker did not finish before shutdown timeout")
        for name in ("green", "red", "blue", "yellow"):
            try:
                self._hw.led_off(name)
            except Exception:
                log.exception("Failed to turn off %s LED", name)
        try:
            self._hw.close()
        except Exception:
            log.exception("Failed to close hardware")
        log.info("Application stopped")

    # -- event handling ----------------------------------------------------
    def _handle_reset_button(self) -> None:
        if not self._reset_requested.is_set():
            return
        self._reset_requested.clear()
        was_active = self._errors.acknowledge("reset button")
        self._log.info("Reset button handled (error was %s)", "active" if was_active else "not active")

    def _handle_picture_button(self) -> None:
        if not self._picture_requested.is_set():
            return
        self._picture_requested.clear()
        if self._picture is not None and self._picture.is_alive():
            msg = "Picture button pressed while a capture is already in progress; request ignored"
            self._log.warning(msg)
            return
        self._log.info("Picture button pressed: starting picture capture")
        worker = PictureWorker(self._cfg, self._hw, self._errors, self._log)
        self._picture = worker
        worker.start()

    def _handle_collection_line(self) -> None:
        try:
            line_high = bool(self._hw.collection_line_active())
        except Exception as exc:
            self._errors.report("hardware", "Failed to read collection-enable line", exc)
            return

        if line_high != self._line_prev:
            self._log.info("Collection enable line went %s", "HIGH" if line_high else "LOW")
            self._line_prev = line_high

        if line_high and self._collection is None:
            self._log.info("Starting data collection cycle")
            worker = CollectionWorker(self._cfg, self._hw, self._errors, self._log)
            self._collection = worker
            worker.start()
        elif not line_high and self._collection is not None:
            # Signal end of collection; the worker finishes recording, then analyzes.
            self._collection.request_stop()

    def _reap_workers(self) -> None:
        if self._collection is not None and self._collection.is_done():
            self._collection.join(timeout=1.0)
            w = self._collection
            self._collection = None
            if w.workbook_path:
                self._log.info("Collection outputs: workbook=%s audio=%s", w.workbook_path, w.audio_path)
            else:
                self._log.warning("Collection cycle finished without producing an output workbook")

        if self._picture is not None and self._picture.is_done():
            self._picture.join(timeout=1.0)
            w = self._picture
            self._picture = None
            if w.workbook_path:
                self._log.info("Picture outputs: workbook=%s image=%s", w.workbook_path, w.image_path)
            else:
                self._log.warning("Picture cycle finished without producing an output workbook")
