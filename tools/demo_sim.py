"""Run the whole application with simulated hardware and produce sample outputs.

Usage (from the project root):  uv run tools/demo_sim.py
Outputs are written to ./demo_output/{audio,images,logs}/.
"""

from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import SensorApplication  # noqa: E402
from config import Config  # noqa: E402
from hardware import SimulatedHardware  # noqa: E402
from main import setup_logging  # noqa: E402


def wait_until(condition, timeout=30.0, message="condition not met"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.02)
    raise TimeoutError(message)


def main() -> int:
    out = ROOT / "demo_output"
    cfg = Config(
        base_dir=out,
        save_dir=out,
        log_dir=out / "logs",
        hardware_mode="sim",
        sim_time_scale=0.2,          # 5x faster than real time
        sensor_sample_interval_s=0.1,
        audio_chunk_seconds=0.1,
        camera_resolution=(1640, 1232),
        image_roi_x=500,
        image_roi_y=350,
        image_roi_size=600,
        main_loop_sleep_s=0.01,
    )
    log, _startup_error = setup_logging(cfg)
    hw = SimulatedHardware(cfg)
    app = SensorApplication(cfg, hardware=hw, logger=log)
    thread = threading.Thread(target=app.run, daemon=True)
    thread.start()
    try:
        wait_until(lambda: hw.led_states()["green"], 5, "green LED")
        log.info("Simulating collection line HIGH for 2.5 s ...")
        hw.set_collection_line(True)
        wait_until(lambda: hw.led_states()["blue"], 5, "blue LED")
        time.sleep(2.5)
        hw.set_collection_line(False)
        log.info("Simulating collection line LOW; waiting for analysis ...")
        wait_until(lambda: not hw.led_states()["blue"] and list(cfg.save_dir.rglob("*.xlsx")), 60, "audio report")
        time.sleep(0.3)
        log.info("Simulating picture button ...")
        hw.press_picture_button()
        wait_until(
            lambda: not hw.led_states()["yellow"] and len(list(cfg.save_dir.rglob("*.xlsx"))) >= 2,
            30,
            "image report",
        )
        time.sleep(0.3)
    finally:
        app.stop()
        thread.join(timeout=20)

    for folder in (cfg.save_dir, cfg.log_dir):
        for path in sorted(p for p in folder.rglob("*") if p.is_file()):
            print(f"{path.relative_to(ROOT)}  ({path.stat().st_size / 1024:.1f} KB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
