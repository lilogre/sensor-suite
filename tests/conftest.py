from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config import Config  # noqa: E402


@pytest.fixture
def cfg(tmp_path):
    """Small, fast, fully simulated configuration in a temp directory."""
    return Config(
        base_dir=tmp_path,
        save_dir=tmp_path / "data",
        log_dir=tmp_path / "logs",
        hardware_mode="sim",
        sim_time_scale=0.05,
        audio_sample_rate=16000,
        audio_channels=1,
        audio_chunk_seconds=0.05,
        sensor_sample_interval_s=0.05,
        camera_resolution=(800, 600),
        camera_warmup_s=0.0,
        camera_still_settle_s=0.0,
        camera_autofocus_timeout_s=0.05,
        image_roi_x=150,
        image_roi_y=100,
        image_roi_size=200,
        excel_image_max_width_px=400,
        color_swatch_size_px=48,
        main_loop_sleep_s=0.002,
    )
