from __future__ import annotations

import logging

from errors import ErrorManager
from hardware import SimulatedHardware


def test_error_manager_latches_red_led_until_acknowledged():
    hw = SimulatedHardware()
    em = ErrorManager(hw, logging.getLogger("test.errors"))
    assert not hw.led_states()["red"]

    em.report("audio", "microphone missing")
    assert hw.led_states()["red"]
    assert em.has_active_error()
    assert len(em.records()) == 1
    assert "microphone missing" in em.records()[0].message

    # A second error keeps the LED latched; acknowledge clears both.
    em.report("camera", "capture failed", RuntimeError("timeout"))
    assert hw.led_states()["red"]
    assert len(em.records()) == 2
    assert "timeout" in em.records()[1].message

    assert em.acknowledge("reset button") is True
    assert not hw.led_states()["red"]
    assert not em.has_active_error()

    # Pressing reset with no active error is harmless.
    assert em.acknowledge("reset button") is False
    assert not hw.led_states()["red"]
