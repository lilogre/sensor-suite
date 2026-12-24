from __future__ import annotations

import logging
import re
import shutil
import threading
import time
import zipfile
from datetime import datetime

import pytest
from openpyxl import load_workbook
from PIL import Image

from app import SensorApplication
from hardware import SimulatedHardware

TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}$")


def wait_until(condition, timeout=15.0, interval=0.01, message="condition not met"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(interval)
    raise AssertionError(message)


def _kv(ws):
    """Collect label -> value pairs from a two-column key/value layout."""
    out = {}
    for row in ws.iter_rows(min_col=1, max_col=2):
        if len(row) >= 2 and isinstance(row[0].value, str):
            out[row[0].value] = row[1].value
    return out


@pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is required for MP3 export")
def test_end_to_end_simulated_application(cfg):
    cfg.ensure_dirs()
    hw = SimulatedHardware(cfg)
    logger = logging.getLogger("test.app")
    app = SensorApplication(cfg, hardware=hw, logger=logger)
    thread = threading.Thread(target=app.run, daemon=True)
    thread.start()

    try:
        # --- startup: running LED on ------------------------------------
        wait_until(lambda: hw.led_states()["green"], timeout=5, message="green LED never came on")
        assert not hw.led_states()["red"]

        # --- collection: line high -> collect, line low -> stop + analyze
        hw.set_collection_line(True)
        wait_until(lambda: hw.led_states()["blue"], timeout=5, message="blue LED never came on")
        time.sleep(0.45)  # sim_time_scale=0.05 -> roughly 9 s of simulated audio
        hw.set_collection_line(False)
        wait_until(
            lambda: not hw.led_states()["blue"] and list(cfg.save_dir.rglob("*.xlsx")),
            timeout=30,
            message="collection workbook was not produced",
        )

        assert hw.led_states()["green"]  # still running
        assert not hw.led_states()["red"], [r.message for r in app.errors.records()]
        assert not app.errors.has_active_error()

        workbooks = list(cfg.save_dir.rglob("*.xlsx"))
        assert len(workbooks) == 1
        wb_path = workbooks[0]
        assert wb_path.name.startswith("Data-") and wb_path.suffix == ".xlsx"
        stem = wb_path.stem.removeprefix("Data-")
        assert TIMESTAMP_RE.match(stem), stem
        when = datetime.strptime(stem, "%Y-%m-%d_%H-%M-%S")
        day_dir = cfg.save_dir / when.strftime("%Y") / when.strftime("%y%m%d")
        assert wb_path == day_dir / f"Data-{stem}.xlsx"
        mp3 = day_dir / "Audio" / f"{stem}.mp3"
        assert mp3.exists() and mp3.stat().st_size > 1000

        with zipfile.ZipFile(wb_path) as zf:
            media = [n for n in zf.namelist() if n.startswith("xl/media/")]
        assert len(media) == 5  # 3 audio charts + temperature graph + humidity graph

        wb = load_workbook(wb_path)
        try:
            assert wb.sheetnames == ["Audio", "Temperature", "Humidity"]
            assert wb.properties.title == f"Sensor data {stem}"
            ws_audio = wb["Audio"]
            assert len(ws_audio._images) == 3
            av = _kv(ws_audio)
            assert av["Saved audio file"] == f"{mp3.name} (MP3)"
            assert av["Device / source"] == "simulated microphone"
            assert av["Channels captured"] == 1
            assert abs(float(av["Dominant frequency (Hz)"]) - 440.0) < 12.0
            assert float(av["Peak amplitude (linear, 0-1)"]) <= 1.0
            assert float(av["Peak level (dBFS)"]) < 0
            assert int(av["Samples analyzed (mono mixdown)"]) > 10000

            ws_temp = wb["Temperature"]
            assert len(ws_temp._images) == 1
            tv = _kv(ws_temp)
            assert tv["Accepted samples"] > 0
            assert tv["Rejected samples (invalid or outlier)"] > 0  # sim glitches filtered
            assert 21.0 < float(tv["Mean (°C)"]) < 24.0
            assert float(tv["Minimum (°C)"]) <= float(tv["Mean (°C)"]) <= float(tv["Maximum (°C)"])

            ws_hum = wb["Humidity"]
            assert len(ws_hum._images) == 1
            hv = _kv(ws_hum)
            assert hv["Accepted samples"] > 0
            assert hv["Rejected samples (invalid or outlier)"] > 0
            assert 40.0 < float(hv["Mean (%RH)"]) < 55.0
        finally:
            wb.close()

        # --- picture button: JPG + image workbook, yellow LED used -------
        hw.press_picture_button()
        wait_until(lambda: hw.led_states()["yellow"], timeout=5, message="yellow LED never came on")
        wait_until(
            lambda: not hw.led_states()["yellow"]
            and len(list(cfg.save_dir.rglob("*.xlsx"))) >= 2,
            timeout=20,
            message="image workbook was not produced",
        )
        assert not hw.led_states()["red"], [r.message for r in app.errors.records()]
        img_books = [p for p in cfg.save_dir.rglob("*.xlsx") if p != wb_path]
        assert len(img_books) == 1
        img_book = img_books[0]
        assert img_book.name.startswith("Image-") and img_book.suffix == ".xlsx"
        img_ts = img_book.stem.removeprefix("Image-")
        assert TIMESTAMP_RE.match(img_ts)
        img_when = datetime.strptime(img_ts, "%Y-%m-%d_%H-%M-%S")
        img_day_dir = cfg.save_dir / img_when.strftime("%Y") / img_when.strftime("%y%m%d")
        assert img_book == img_day_dir / f"Image-{img_ts}.xlsx"
        jpg = img_day_dir / "Images" / f"{img_ts}.jpg"
        assert jpg.exists() and jpg.stat().st_size > 1000
        with Image.open(jpg) as im:
            assert im.format == "JPEG" and im.size == (800, 600)

        with zipfile.ZipFile(img_book) as zf:
            media = [n for n in zf.namelist() if n.startswith("xl/media/")]
        assert len(media) == 3  # scaled raw jpg + colour swatch + histogram
        wb2 = load_workbook(img_book)
        try:
            assert wb2.sheetnames == ["Image Analysis", "Color Spectrum"]
            ws = wb2["Image Analysis"]
            assert len(ws._images) == 2
            iv = _kv(ws)
            assert iv["Image file"] == jpg.name
            assert iv["Resolution (px)"] == "800 x 600"
            assert iv["Requested square (x, y, size)"] == "x=150, y=100, size=200 px"
            assert iv["Analyzed region (x, y, width, height)"] == "x=150, y=100, 200 x 200 px"
            assert iv["ROI notes"] == "None"
            assert isinstance(iv["Hex color"], str) and iv["Hex color"].startswith("#") and len(iv["Hex color"]) == 7
            assert 0 <= float(iv["Average R (0-255)"]) <= 255
            assert iv["Focus locked"] == "Yes"
            assert len(wb2["Color Spectrum"]._images) == 1
        finally:
            wb2.close()

        # --- error latch + reset button ----------------------------------
        app.errors.report("test", "simulated fault")
        wait_until(lambda: hw.led_states()["red"], timeout=2, message="red LED did not turn on")
        assert hw.led_states()["green"]  # program still running
        hw.press_reset_button()
        wait_until(lambda: not hw.led_states()["red"], timeout=2, message="reset button did not clear red LED")
        assert not app.errors.has_active_error()
    finally:
        app.stop()
        thread.join(timeout=15)
        assert not thread.is_alive(), "application did not shut down cleanly"

    # Shutdown turns off every LED
    assert not any(hw.led_states().values()), hw.led_states()
