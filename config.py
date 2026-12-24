"""Configuration section for the Raspberry Pi 5 sensor recorder.

Edit the values in ``Config`` below (or create ``Config(...)`` with overrides
in tests).  Every hardware pin uses Broadcom (BCM) numbering, matching the
labels on the Pi's GPIO header.  See README.md for wiring notes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent


@dataclass
class Config:
    # ------------------------------------------------------------------ paths
    base_dir: Path = BASE_DIR
    # Main save path for all generated outputs.  Files are organised as:
    #   save_dir/YYYY/YYMMDD/*.xlsx
    #   save_dir/YYYY/YYMMDD/Audio/*
    #   save_dir/YYYY/YYMMDD/Images/*
    save_dir: Path = BASE_DIR / "data"
    # Log file: a single file for every module and every run (appended).
    log_dir: Path = BASE_DIR / "logs"
    log_file_name: str = "sensor_recorder.log"

    # ------------------------------------------------------------- GPIO (BCM)
    pin_led_green: int = 17      # program running
    pin_led_red: int = 27        # error latched (cleared by reset button)
    pin_led_blue: int = 22       # data collection / analysis in progress
    pin_led_yellow: int = 23     # picture capture / processing in progress
    pin_button_picture: int = 5  # momentary button to GND (internal pull-up)
    pin_button_reset: int = 6    # momentary button to GND (internal pull-up)
    pin_collection_enable: int = 24  # normally low; high = collect data
    led_active_high: bool = True
    buttons_pull_up: bool = True       # False if buttons are wired active-high
    collection_pull_down: bool = True  # True = internal pull-down; False = internal pull-up

    # ----------------------------------------------------- hardware selection
    # "auto": real Raspberry Pi hardware when available, otherwise simulation.
    # "real": require real hardware (raises if unavailable).
    # "sim":  always use simulated hardware (useful for development/demo).
    hardware_mode: str = "auto"
    sim_time_scale: float = 1.0  # sim only: <1 speeds up simulated collection/camera

    # ---------------------------------------------------- temp / humidity
    # "dht22", "dht11", "sht31" (I2C), "bme280" (I2C), "sim"
    temp_humidity_sensor: str = "dht22"
    dht_pin: int = 4
    sensor_sample_interval_s: float = 1.0
    # Isolated bad readings are logged as warnings; this many consecutive
    # failures raise an error (red LED).  Recovery resets the counter.
    sensor_failure_threshold: int = 5
    temp_valid_range_c: tuple[float, float] = (-40.0, 80.0)
    humidity_valid_range_pct: tuple[float, float] = (0.0, 100.0)
    # Hampel-style spike filter used during analysis.
    outlier_window_samples: int = 11
    temp_outlier_threshold_c: float = 2.5
    humidity_outlier_threshold_pct: float = 5.0

    # --------------------------------------------------------------- audio
    audio_sample_rate: int = 44100
    audio_channels: int = 1
    audio_device: int | str | None = None  # None = system default input
    audio_chunk_seconds: float = 0.1
    audio_spectrogram_max_seconds: float = 60.0
    audio_max_plotted_points: int = 20000
    audio_top_peaks: int = 6
    audio_peak_min_relative_db: float = -40.0  # ignore peaks weaker than this vs strongest
    ffmpeg_binary: str = "ffmpeg"
    mp3_bitrate_kbps: int = 192

    # -------------------------------------------------------------- camera
    camera_resolution: tuple[int, int] = (3280, 2464)  # (width, height)
    camera_autofocus: bool = True
    camera_autofocus_timeout_s: float = 10.0
    camera_warmup_s: float = 1.0
    camera_still_settle_s: float = 1.0  # let auto-exposure settle before still
    camera_jpeg_quality: int = 95
    # Region of interest: square with top-left (x, y) and side "size", in
    # pixels of the full-resolution image.
    image_roi_x: int = 1140
    image_roi_y: int = 732
    image_roi_size: int = 1000
    image_histogram_bins: int = 16
    excel_image_max_width_px: int = 640
    color_swatch_size_px: int = 120

    # -------------------------------------------------------------- logging
    log_level: str = "INFO"
    main_loop_sleep_s: float = 0.02
    button_bounce_time_s: float = 0.05

    # Convenience: all output directories derived/validated at startup.
    @property
    def log_file(self) -> Path:
        return self.log_dir / self.log_file_name

    def session_dirs(self, when: datetime) -> tuple[Path, Path, Path]:
        """Return (excel_dir, audio_dir, images_dir) for the given timestamp."""
        day_dir = self.save_dir / when.strftime("%Y") / when.strftime("%y%m%d")
        return day_dir, day_dir / "Audio", day_dir / "Images"

    @property
    def all_output_dirs(self) -> tuple[Path, ...]:
        return (self.save_dir, self.log_dir)

    def ensure_dirs(self) -> None:
        for directory in self.all_output_dirs:
            directory.mkdir(parents=True, exist_ok=True)


DEFAULT_CONFIG = Config()
