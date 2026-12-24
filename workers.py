"""Worker threads: collection + analysis cycle, and picture capture + analysis.

Each worker runs independently of the main thread so buttons and the
collection-enable line stay responsive.  Workers update the blue / yellow
activity LEDs themselves and report any failure through ``ErrorManager``
(log + latched red LED).
"""

from __future__ import annotations

import logging
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

from audio import AudioRecorder, analyze_audio, convert_wav_to_mp3, write_wav
from camera import Camera, CapturedImage
from climate import (
    BaseTempHumiditySensor,
    ClimateAnalysis,
    ClimateSampler,
    SensorError,
    analyze_climate,
    build_temp_humidity_sensor,
)
from errors import ErrorManager
from image_analysis import ColorAnalysis, analyze_image
from reports_collection import CollectionReportData, build_collection_workbook
from reports_image import ImageReportData, build_image_workbook

LOG = logging.getLogger(__name__)
TIMESTAMP_FORMAT = "%Y-%m-%d_%H-%M-%S"


def _output_stem_exists(day_dir: Path, stem: str) -> bool:
    """True if any workbook or media file already uses this timestamp stem."""
    candidates = [
        day_dir / f"Data-{stem}.xlsx",
        day_dir / f"Image-{stem}.xlsx",
        day_dir / "Audio" / f"{stem}.mp3",
        day_dir / "Audio" / f"{stem}.wav",
        day_dir / "Images" / f"{stem}.jpg",
    ]
    return any(path.exists() for path in candidates)


def unique_stem(day_dir: Path, when: datetime) -> str:
    """Date/time based file stem; adds a numeric suffix only on collision.

    Existing outputs are checked in the day directory (Data-/Image- Excel
    files) as well as its Audio and Images subdirectories.
    """
    base = when.strftime(TIMESTAMP_FORMAT)
    stem = base
    n = 1
    while _output_stem_exists(day_dir, stem):
        stem = f"{base}_{n}"
        n += 1
    return stem


class CollectionWorker(threading.Thread):
    """One data-collection cycle: record audio + climate until stop, analyze, report."""

    def __init__(
        self,
        config,
        hardware,
        error_manager: ErrorManager,
        logger: Optional[logging.Logger] = None,
        audio_recorder: Optional[AudioRecorder] = None,
        sensor: Optional[BaseTempHumiditySensor] = None,
    ):
        super().__init__(name="CollectionWorker", daemon=True)
        self._cfg = config
        self._hw = hardware
        self._errors = error_manager
        self._log = logger or LOG
        self._audio_recorder = audio_recorder
        self._sensor = sensor
        self._stop_event = threading.Event()
        self._done_event = threading.Event()
        self.started_at: Optional[datetime] = None
        self.finished_at: Optional[datetime] = None
        self.workbook_path: Optional[Path] = None
        self.audio_path: Optional[Path] = None
        self.climate_analysis: Optional[ClimateAnalysis] = None

    # -- control -----------------------------------------------------------
    def request_stop(self) -> None:
        self._stop_event.set()

    def is_done(self) -> bool:
        return self._done_event.is_set()

    # -- thread body -------------------------------------------------------
    def run(self) -> None:
        self.started_at = datetime.now()
        try:
            self._hw.led_on("blue")
        except Exception:
            self._log.exception("Failed to turn on collection LED")
        try:
            self._run_cycle()
        except Exception as exc:  # last-resort guard: thread must never die silently
            self._errors.report("collection", "Data collection/analysis sequence failed", exc)
        finally:
            try:
                self._hw.led_off("blue")
            except Exception:
                self._log.exception("Failed to turn off collection LED")
            self.finished_at = datetime.now()
            self._done_event.set()

    def _run_cycle(self) -> None:  # noqa: C901 - linear workflow with local error handling
        cfg = self._cfg
        log = self._log
        sequence_start = time.monotonic()
        log.info("Data collection sequence started")
        notes: list[str] = []

        # -- temp/humidity sensor + sampler thread ------------------------
        try:
            sensor = self._sensor if self._sensor is not None else build_temp_humidity_sensor(cfg, log)
        except Exception as exc:
            self._errors.report("climate", "Temp/humidity sensor could not be initialised", exc)
            log.error("Data collection sequence aborted: sensor initialisation failed")
            return
        sensor_description = getattr(sensor, "description", type(sensor).__name__)
        sampler = ClimateSampler(
            cfg,
            sensor,
            self._stop_event,
            logger=log,
            on_error=lambda msg, exc=None: self._errors.report("climate", msg, exc),
        )
        sampler.start()
        log.info("Temp/humidity sampling started (%s)", sensor_description)

        # -- audio capture (blocks in this worker thread) -----------------
        recorder = self._audio_recorder if self._audio_recorder is not None else AudioRecorder(cfg, log)
        audio_data = None
        try:
            audio_data = recorder.record_until(self._stop_event)
        except Exception as exc:
            self._errors.report("audio", "Audio capture failed", exc)
            notes.append(f"Audio capture failed: {exc}")
            self._stop_event.set()  # stop the climate sampler as well

        # Wait for sampler thread to finish (it stops promptly via stop_event).
        sampler.join(timeout=max(5.0, float(cfg.sensor_sample_interval_s) * 3 + 5.0))
        if sampler.is_alive():
            self._errors.report("climate", "Temp/humidity sampler thread did not stop in time")
        readings = sampler.snapshot()
        collection_end = datetime.now()
        collection_duration = (collection_end - self.started_at).total_seconds() if self.started_at else 0.0
        log.info(
            "Data collection sequence ended: %.2f s wall time, %d climate readings, audio %.2f s",
            collection_duration, len(readings), audio_data.duration_s if audio_data else 0.0,
        )

        # -- analysis sequence --------------------------------------------
        log.info("Analysis sequence started")
        analysis_start = time.monotonic()

        audio_analysis = None
        audio_file_name: Optional[str] = None
        audio_file_kind: Optional[str] = None
        if audio_data is None or audio_data.samples.size == 0:
            reason = "No audio samples were captured" if audio_data is not None else "Audio capture did not produce data"
            self._errors.report("audio", reason)
            notes.append(reason + ".")
        else:
            try:
                audio_analysis = analyze_audio(audio_data.samples, audio_data.sample_rate, cfg, log)
            except Exception as exc:
                self._errors.report("audio", "Audio analysis failed", exc)
                notes.append(f"Audio analysis failed: {exc}")

        # Save raw audio as MP3 in the day's Audio subdirectory (WAV fallback if ffmpeg fails).
        day_dir, audio_dir, _images_dir = cfg.session_dirs(collection_end)
        stem = unique_stem(day_dir, collection_end)
        try:
            audio_dir.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            self._errors.report("storage", "Could not create audio output directory", exc)
            notes.append(f"Audio output directory could not be created: {exc}")
        if audio_data is not None and audio_data.samples.size > 0:
            mp3_path = audio_dir / f"{stem}.mp3"
            try:
                with tempfile.TemporaryDirectory(prefix="sensor_audio_") as td:
                    wav_tmp = Path(td) / "capture.wav"
                    write_wav(wav_tmp, audio_data.samples, audio_data.sample_rate)
                    convert_wav_to_mp3(wav_tmp, mp3_path, cfg, log)
                audio_file_name = mp3_path.name
                audio_file_kind = "MP3"
                self.audio_path = mp3_path
            except Exception as exc:
                self._errors.report("audio", "Audio export to MP3 failed", exc)
                wav_path = audio_dir / f"{stem}.wav"
                try:
                    write_wav(wav_path, audio_data.samples, audio_data.sample_rate)
                    audio_file_name = wav_path.name
                    audio_file_kind = "WAV (MP3 conversion failed)"
                    self.audio_path = wav_path
                    notes.append(f"MP3 export failed ({exc}); raw audio saved as WAV instead.")
                except Exception as exc2:
                    self._errors.report("audio", "Fallback WAV export failed", exc2)
                    notes.append(f"Audio could not be saved: {exc2}")

        climate_analysis: Optional[ClimateAnalysis] = None
        try:
            climate_analysis = analyze_climate(readings, cfg)
            self.climate_analysis = climate_analysis
        except Exception as exc:
            self._errors.report("climate", "Temperature/humidity analysis failed", exc)
            notes.append(f"Climate analysis failed: {exc}")

        if climate_analysis is not None:
            for series in (climate_analysis.temperature, climate_analysis.humidity):
                if not series.accepted:
                    msg = f"No valid {series.label.lower()} samples were collected ({series.total_readings} readings)"
                    self._errors.report("climate", msg)
                    notes.append(msg + ".")
                if series.rejected_count:
                    log.info(
                        "%s: %d accepted, %d rejected/missing out of %d readings",
                        series.label, len(series.accepted), series.rejected_count, series.total_readings,
                    )

        report = CollectionReportData(
            timestamp=stem,
            audio_data=audio_data,
            audio_analysis=audio_analysis,
            audio_file_name=audio_file_name,
            audio_file_kind=audio_file_kind,
            climate=climate_analysis,
            sensor_description=sensor_description,
            sensor_interval_s=float(cfg.sensor_sample_interval_s),
            sensor_read_errors=sampler.read_errors,
            sensor_max_consecutive_failures=sampler.max_consecutive_failures,
            notes=notes,
        )
        workbook_path = day_dir / f"Data-{stem}.xlsx"
        try:
            build_collection_workbook(workbook_path, report, cfg, log)
            self.workbook_path = workbook_path
        except Exception as exc:
            self._errors.report("report", "Failed to write collection Excel workbook", exc)
            log.error("Analysis sequence ended with errors")
            return

        log.info(
            "Analysis sequence ended in %.2f s; outputs: %s%s",
            time.monotonic() - analysis_start,
            workbook_path,
            f", {self.audio_path}" if self.audio_path else "",
        )
        log.info("Collection and analysis sequence complete (total %.2f s)", time.monotonic() - sequence_start)


class PictureWorker(threading.Thread):
    """One camera capture: take a still, save JPG, analyze ROI, write Excel."""

    def __init__(
        self,
        config,
        hardware,
        error_manager: ErrorManager,
        logger: Optional[logging.Logger] = None,
        camera: Optional[Camera] = None,
    ):
        super().__init__(name="PictureWorker", daemon=True)
        self._cfg = config
        self._hw = hardware
        self._errors = error_manager
        self._log = logger or LOG
        self._camera = camera
        self._done_event = threading.Event()
        self.started_at: Optional[datetime] = None
        self.finished_at: Optional[datetime] = None
        self.workbook_path: Optional[Path] = None
        self.image_path: Optional[Path] = None

    def is_done(self) -> bool:
        return self._done_event.is_set()

    def run(self) -> None:
        self.started_at = datetime.now()
        try:
            self._hw.led_on("yellow")
        except Exception:
            self._log.exception("Failed to turn on picture LED")
        try:
            self._run_cycle()
        except Exception as exc:
            self._errors.report("picture", "Picture capture/processing sequence failed", exc)
        finally:
            try:
                self._hw.led_off("yellow")
            except Exception:
                self._log.exception("Failed to turn off picture LED")
            self.finished_at = datetime.now()
            self._done_event.set()

    def _run_cycle(self) -> None:
        cfg = self._cfg
        log = self._log
        started = time.monotonic()
        log.info("Picture capture sequence started")
        notes: list[str] = []

        camera = self._camera if self._camera is not None else Camera(cfg, log)
        captured: CapturedImage = camera.capture()
        log.info("Picture captured; starting image analysis")
        analysis: ColorAnalysis = analyze_image(captured.image, cfg)
        for note in analysis.roi_notes:
            log.warning(note)
            notes.append(note)
        if captured.autofocus_note:
            notes.append(captured.autofocus_note)

        day_dir, _audio_dir, images_dir = cfg.session_dirs(captured.captured_at)
        stem = unique_stem(day_dir, captured.captured_at)
        jpg_path = images_dir / f"{stem}.jpg"
        try:
            images_dir.mkdir(parents=True, exist_ok=True)
            captured.image.save(jpg_path, format="JPEG", quality=int(cfg.camera_jpeg_quality), optimize=True)
        except Exception as exc:
            self._errors.report("picture", "Failed to save JPG image", exc)
            log.error("Picture capture/processing sequence failed while saving image")
            return
        self.image_path = jpg_path
        log.info("Saved full-resolution image: %s (%dx%d)", jpg_path, captured.image.width, captured.image.height)

        report = ImageReportData(
            timestamp=stem,
            image_file_name=jpg_path.name,
            captured_at=captured.captured_at,
            image_width=captured.image.width,
            image_height=captured.image.height,
            camera_info=captured.camera_info,
            focus_locked=captured.focus_locked,
            autofocus_note=captured.autofocus_note,
            metadata=captured.metadata,
            analysis=analysis,
            notes=notes,
        )
        workbook_path = day_dir / f"Image-{stem}.xlsx"
        try:
            build_image_workbook(workbook_path, report, jpg_path, cfg, log)
            self.workbook_path = workbook_path
        except Exception as exc:
            self._errors.report("picture", "Failed to write image analysis workbook", exc)
            log.error("Picture capture/processing sequence failed while writing workbook")
            return
        log.info(
            "Picture capture and processing sequence complete in %.2f s; outputs: %s, %s",
            time.monotonic() - started, jpg_path, workbook_path,
        )
