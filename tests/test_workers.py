from __future__ import annotations

import logging
from datetime import datetime

from openpyxl import load_workbook

from audio import AudioError
from camera import CameraError
from climate import BaseTempHumiditySensor
from errors import ErrorManager
from hardware import SimulatedHardware
from workers import CollectionWorker, PictureWorker, unique_stem


class _FailingRecorder:
    def record_until(self, stop_event):  # noqa: ARG002
        raise AudioError("simulated microphone failure")


class _GoodSensor(BaseTempHumiditySensor):
    description = "test sensor"

    def read(self):
        return 21.0, 45.0


class _FailingCamera:
    def capture(self):
        raise CameraError("simulated camera failure")


def _blue_history(hw):
    return [state for _t, name, state in hw.led_history() if name == "blue"]


def _yellow_history(hw):
    return [state for _t, name, state in hw.led_history() if name == "yellow"]


def test_collection_worker_audio_failure_latches_red_and_still_writes_workbook(cfg):
    cfg.save_dir.mkdir(parents=True, exist_ok=True)
    hw = SimulatedHardware(cfg)
    em = ErrorManager(hw, logging.getLogger("test.worker"))
    worker = CollectionWorker(
        cfg, hw, em, logger=logging.getLogger("test.worker"), audio_recorder=_FailingRecorder(), sensor=_GoodSensor()
    )
    worker.start()
    worker.join(timeout=20)
    assert not worker.is_alive() and worker.is_done()

    # Error logged + red LED latched
    assert em.has_active_error()
    assert hw.led_states()["red"]
    assert any(r.source == "audio" for r in em.records())
    # Blue LED on during the cycle and off afterwards
    blue = _blue_history(hw)
    assert blue and blue[0] is True and blue[-1] is False
    assert not hw.led_states()["blue"]

    # Workbook still produced, with no audio files
    assert worker.workbook_path is not None and worker.workbook_path.exists()
    assert worker.audio_path is None
    assert list(cfg.save_dir.rglob("*.mp3")) == []
    assert list(cfg.save_dir.rglob("*.wav")) == []
    day_dir = worker.workbook_path.parent
    assert day_dir.name == worker.finished_at.strftime("%y%m%d")
    assert day_dir.parent.name == worker.finished_at.strftime("%Y")
    wb = load_workbook(worker.workbook_path)
    try:
        assert wb.sheetnames == ["Audio", "Temperature", "Humidity"]
        text = " ".join(str(c.value) for row in wb["Audio"].iter_rows() for c in row if c.value is not None)
        assert "Audio capture failed: simulated microphone failure" in text
        assert "Audio capture did not produce data." in text
        # Climate data still recorded and analyzed
        temp_text = " ".join(str(c.value) for row in wb["Temperature"].iter_rows() for c in row if c.value is not None)
        assert "Accepted samples" in temp_text
    finally:
        wb.close()


def test_picture_worker_camera_failure_latches_red_and_clears_yellow(cfg):
    cfg.save_dir.mkdir(parents=True, exist_ok=True)
    hw = SimulatedHardware(cfg)
    em = ErrorManager(hw, logging.getLogger("test.worker"))
    worker = PictureWorker(
        cfg, hw, em, logger=logging.getLogger("test.worker"), camera=_FailingCamera()
    )
    worker.run()  # synchronous

    assert worker.is_done()
    assert em.has_active_error() and hw.led_states()["red"]
    assert any(r.source == "picture" and "simulated camera failure" in r.message for r in em.records())
    yellow = _yellow_history(hw)
    assert yellow and yellow[0] is True and yellow[-1] is False
    assert not hw.led_states()["yellow"]
    assert worker.workbook_path is None and worker.image_path is None
    assert [p for p in cfg.save_dir.rglob("*") if p.is_file()] == []


def test_session_dirs_layout(cfg):
    when = datetime(2026, 12, 24, 10, 30, 0)
    day_dir, audio_dir, images_dir = cfg.session_dirs(when)
    assert day_dir == cfg.save_dir / "2026" / "261224"
    assert audio_dir == day_dir / "Audio"
    assert images_dir == day_dir / "Images"


def test_unique_stem_avoids_collisions(tmp_path):
    when = datetime(2026, 1, 2, 3, 4, 5)
    assert unique_stem(tmp_path, when) == "2026-01-02_03-04-05"
    (tmp_path / "Data-2026-01-02_03-04-05.xlsx").touch()
    assert unique_stem(tmp_path, when) == "2026-01-02_03-04-05_1"
    (tmp_path / "Images").mkdir()
    (tmp_path / "Images" / "2026-01-02_03-04-05_1.jpg").touch()
    assert unique_stem(tmp_path, when) == "2026-01-02_03-04-05_2"
