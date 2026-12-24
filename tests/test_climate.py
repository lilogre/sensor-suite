from __future__ import annotations

import statistics
import threading
import time
from datetime import datetime, timedelta

import pytest

from climate import (
    BaseTempHumiditySensor,
    ClimateReading,
    ClimateSampler,
    SimulatedTempHumiditySensor,
    analyze_climate,
    build_temp_humidity_sensor,
)


def _make_readings(temps, hums, start=None):
    start = start or datetime(2026, 1, 2, 12, 0, 0)
    return [
        ClimateReading(timestamp=start + timedelta(seconds=i), epoch=(start + timedelta(seconds=i)).timestamp(),
                       temperature_c=t, humidity_pct=h)
        for i, (t, h) in enumerate(zip(temps, hums))
    ]


def test_analyze_climate_rejects_out_of_range_missing_and_spikes(cfg):
    cfg.outlier_window_samples = 11
    n = 24
    temps = [20.0 + 0.05 * i for i in range(n)]
    hums = [50.0 + 0.2 * i for i in range(n)]
    temps[5] = 30.0          # isolated spike (+10 C above neighbors) -> rejected
    temps[11] = 140.0        # implausible (above 80 C) -> rejected
    temps[14] = None         # missing reading -> rejected
    hums[7] = 150.0          # implausible (> 100%) -> rejected
    hums[16] = -3.0          # implausible (< 0%) -> rejected
    hums[20] = None          # missing
    readings = _make_readings(temps, hums)
    result = analyze_climate(readings, cfg)

    t, h = result.temperature, result.humidity
    assert result.total_readings == n
    assert t.total_readings == n and h.total_readings == n
    # Temperature: 3 bad readings
    assert len(t.accepted) == n - 3
    assert t.rejected_count == 3
    assert t.missing_count == 1
    reasons_t = [r.reason for r in t.rejected]
    assert sum("Spike rejected" in r for r in reasons_t) == 1
    assert sum("Outside plausible range" in r for r in reasons_t) == 1
    assert sum("Missing/invalid" in r for r in reasons_t) == 1
    spike = next(r for r in t.rejected if "Spike rejected" in r.reason)
    assert spike.value == 30.0
    # Humidity: 3 bad readings
    assert len(h.accepted) == n - 3
    assert h.rejected_count == 3
    assert h.missing_count == 1
    reasons_h = [r.reason for r in h.rejected]
    assert sum("Outside plausible range" in r for r in reasons_h) == 2
    assert sum("Missing/invalid" in r for r in reasons_h) == 1

    expected_temps = [v for i, v in enumerate(temps) if i not in (5, 11, 14)]
    assert [v for _, v in t.accepted] == expected_temps
    s = t.stats
    assert s is not None
    assert s.count == len(expected_temps)
    assert s.mean == pytest.approx(statistics.fmean(expected_temps), abs=1e-9)
    assert s.median == pytest.approx(statistics.median(expected_temps), abs=1e-9)
    assert s.std == pytest.approx(statistics.stdev(expected_temps), abs=1e-9)
    assert s.minimum == pytest.approx(min(expected_temps))
    assert s.maximum == pytest.approx(max(expected_temps))
    assert s.range == pytest.approx(max(expected_temps) - min(expected_temps))
    assert s.first == expected_temps[0] and s.last == expected_temps[-1]
    assert h.stats is not None and h.stats.count == n - 3


def test_analyze_climate_all_bad_and_empty(cfg):
    empty = analyze_climate([], cfg)
    assert empty.total_readings == 0
    assert empty.temperature.stats is None and empty.humidity.stats is None
    assert empty.temperature.accepted == []

    bad = _make_readings([999.0, None, -500.0], [120.0, None, -1.0])
    result = analyze_climate(bad, cfg)
    assert result.temperature.stats is None
    assert result.humidity.stats is None
    assert len(result.temperature.rejected) == 3
    assert len(result.humidity.rejected) == 3


def test_analyze_climate_short_series_skips_spike_filter(cfg):
    # With fewer than 3 plausible samples the rolling-median filter is not applied.
    readings = _make_readings([20.0, 20.1], [40.0, 40.2])
    result = analyze_climate(readings, cfg)
    assert len(result.temperature.accepted) == 2
    assert result.temperature.rejected_count == 0


def test_simulated_sensor_factory_and_glitches(cfg):
    sensor = build_temp_humidity_sensor(cfg)
    assert isinstance(sensor, SimulatedTempHumiditySensor)
    successes = 0
    errors = 0
    for _ in range(60):
        try:
            t, h = sensor.read()
        except RuntimeError:
            errors += 1
            continue
        successes += 1
        assert isinstance(t, float) and isinstance(h, float)
    assert successes > 40
    assert errors > 0  # simulates occasional checksum errors


class _AlwaysFailingSensor(BaseTempHumiditySensor):
    description = "always failing test sensor"

    def read(self):
        raise RuntimeError("boom")


class _GoodSensor(BaseTempHumiditySensor):
    description = "good test sensor"

    def read(self):
        return 21.5, 45.0


def test_climate_sampler_reports_persistent_failure(cfg):
    cfg.sensor_sample_interval_s = 0.01
    cfg.sim_time_scale = 1.0
    cfg.sensor_failure_threshold = 3
    stop = threading.Event()
    errors = []
    sampler = ClimateSampler(cfg, _AlwaysFailingSensor(), stop, on_error=lambda msg, exc=None: errors.append(msg))
    sampler.start()
    time.sleep(0.12)
    stop.set()
    sampler.join(timeout=3)
    assert not sampler.is_alive()
    assert len(sampler.readings) >= 3
    assert sampler.consecutive_failures >= 3
    assert sampler.max_consecutive_failures >= 3
    # Error callback fires once on crossing the threshold, not on every failure.
    assert len(errors) == 1
    assert all(r.error for r in sampler.readings)


def test_climate_sampler_collects_readings(cfg):
    cfg.sensor_sample_interval_s = 0.01
    cfg.sim_time_scale = 1.0
    stop = threading.Event()
    errors = []
    sampler = ClimateSampler(cfg, _GoodSensor(), stop, on_error=lambda msg, exc=None: errors.append(msg))
    sampler.start()
    time.sleep(0.08)
    stop.set()
    sampler.join(timeout=3)
    snap = sampler.snapshot()
    assert len(snap) >= 3
    assert all(r.temperature_c == 21.5 and r.humidity_pct == 45.0 for r in snap)
    assert sampler.read_errors == 0
    assert errors == []
