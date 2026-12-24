"""Temperature / humidity sensing, sampling thread and analysis.

Sensor adapters are created lazily so the application can run (in simulation)
on a machine without the Adafruit / Blinka libraries installed.  Erroneous
readings are tolerated in three layers:

1. Sensor read exceptions become a missing reading for that second only.
2. Readings outside the configured plausible ranges are rejected in analysis.
3. Isolated spikes are rejected with a leave-one-out rolling-median filter.
"""

from __future__ import annotations

import logging
import math
import statistics
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Optional

from hardware import _is_raspberry_pi

LOG = logging.getLogger(__name__)


class SensorError(RuntimeError):
    """Raised when the temp/humidity sensor cannot be created."""


# --------------------------------------------------------------------------
# Sensor adapters
# --------------------------------------------------------------------------
class BaseTempHumiditySensor:
    description = "temp/humidity sensor"

    def read(self) -> tuple[Optional[float], Optional[float]]:
        raise NotImplementedError

    def close(self) -> None:
        pass


class _DhtSensor(BaseTempHumiditySensor):
    def __init__(self, pin: int, kind: str):
        try:
            import adafruit_dht  # type: ignore
            import board  # type: ignore
        except Exception as exc:
            raise SensorError(
                f"{kind.upper()} support requires adafruit-circuitpython-dht and Blinka: {exc}"
            ) from exc
        gpio = getattr(board, f"D{pin}")
        cls = adafruit_dht.DHT22 if kind == "dht22" else adafruit_dht.DHT11
        try:
            self._dev = cls(gpio)
        except Exception as exc:
            raise SensorError(f"Could not initialise {kind.upper()} on GPIO {pin}: {exc}") from exc
        self.description = f"{kind.upper()} on GPIO {pin}"

    def read(self) -> tuple[Optional[float], Optional[float]]:
        return self._dev.temperature, self._dev.humidity

    def close(self) -> None:
        try:
            self._dev.exit()
        except Exception:
            pass


class _Sht31Sensor(BaseTempHumiditySensor):
    def __init__(self):
        try:
            import adafruit_sht31d  # type: ignore
            import board  # type: ignore
            import busio  # type: ignore
        except Exception as exc:
            raise SensorError(
                f"SHT31 support requires adafruit-circuitpython-sht31d and Blinka: {exc}"
            ) from exc
        try:
            i2c = busio.I2C(board.SCL, board.SDA)
            self._dev = adafruit_sht31d.SHT31D(i2c)
        except Exception as exc:
            raise SensorError(f"Could not initialise SHT31 on I2C: {exc}") from exc
        self.description = "SHT31 (I2C)"

    def read(self) -> tuple[Optional[float], Optional[float]]:
        return self._dev.temperature, self._dev.relative_humidity


class _Bme280Sensor(BaseTempHumiditySensor):
    def __init__(self):
        try:
            import adafruit_bme280  # type: ignore
            import board  # type: ignore
            import busio  # type: ignore
        except Exception as exc:
            raise SensorError(
                f"BME280 support requires adafruit-circuitpython-bme280 and Blinka: {exc}"
            ) from exc
        try:
            i2c = busio.I2C(board.SCL, board.SDA)
            try:
                from adafruit_bme280 import basic as bme280_basic  # type: ignore

                self._dev = bme280_basic.BME280(i2c=i2c)
            except Exception:
                self._dev = adafruit_bme280.Adafruit_BME280_I2C(i2c)
        except Exception as exc:
            raise SensorError(f"Could not initialise BME280 on I2C: {exc}") from exc
        self.description = "BME280 (I2C)"

    def read(self) -> tuple[Optional[float], Optional[float]]:
        return self._dev.temperature, self._dev.relative_humidity


class SimulatedTempHumiditySensor(BaseTempHumiditySensor):
    """Generates plausible readings plus occasional realistic glitches."""

    description = "simulated temperature/humidity sensor"

    def __init__(self, seed: int = 1234):
        import random

        self._rng = random.Random(seed)
        self._n = 0
        self._t0 = time.monotonic()

    def read(self) -> tuple[Optional[float], Optional[float]]:
        import math

        i = self._n
        self._n += 1
        elapsed = time.monotonic() - self._t0
        # Every 19th read simulates a checksum/read failure (handled as a missing point).
        if i > 0 and i % 19 == 0:
            raise RuntimeError("simulated checksum error reading sensor")
        temp = 22.5 + 0.6 * math.sin(elapsed / 17.0) + self._rng.gauss(0.0, 0.08)
        hum = 47.0 + 2.0 * math.sin(elapsed / 23.0) + self._rng.gauss(0.0, 0.4)
        # Occasional out-of-range spikes.
        if i > 0 and i % 13 == 0:
            temp += 35.0
        if i > 0 and i % 17 == 0:
            hum = 135.0
        return temp, hum


def build_temp_humidity_sensor(config, logger: Optional[logging.Logger] = None) -> BaseTempHumiditySensor:
    kind = str(config.temp_humidity_sensor).lower()
    mode = str(config.hardware_mode).lower()
    if kind == "sim" or mode == "sim" or (mode == "auto" and not _is_raspberry_pi()):
        return SimulatedTempHumiditySensor()
    if kind in ("dht22", "dht11"):
        return _DhtSensor(int(config.dht_pin), kind)
    if kind == "sht31":
        return _Sht31Sensor()
    if kind == "bme280":
        return _Bme280Sensor()
    raise SensorError(f"Unknown temp_humidity_sensor {config.temp_humidity_sensor!r}")


# --------------------------------------------------------------------------
# Sampling thread
# --------------------------------------------------------------------------
@dataclass
class ClimateReading:
    timestamp: datetime
    epoch: float
    temperature_c: Optional[float]
    humidity_pct: Optional[float]
    error: Optional[str] = None


class ClimateSampler(threading.Thread):
    """Reads the sensor once per interval in its own thread."""

    def __init__(
        self,
        config,
        sensor: BaseTempHumiditySensor,
        stop_event: threading.Event,
        logger: Optional[logging.Logger] = None,
        on_error: Optional[Callable[[str, BaseException | None], None]] = None,
    ):
        super().__init__(name="ClimateSampler", daemon=True)
        self._cfg = config
        self._sensor = sensor
        self._stop_event = stop_event
        self._log = logger or LOG
        self._on_error = on_error
        self.readings: list[ClimateReading] = []
        self._lock = threading.Lock()
        self.read_errors = 0
        self.consecutive_failures = 0
        self.max_consecutive_failures = 0
        self._failure_reported = False
        self._t0_mono = 0.0

    def _effective_interval(self) -> float:
        interval = max(0.01, float(self._cfg.sensor_sample_interval_s))
        if str(self._cfg.hardware_mode).lower() == "sim":
            interval *= max(0.01, float(self._cfg.sim_time_scale))
        return interval

    def snapshot(self) -> list[ClimateReading]:
        with self._lock:
            return list(self.readings)

    @staticmethod
    def _clean(value) -> Optional[float]:
        if value is None:
            return None
        try:
            v = float(value)
        except (TypeError, ValueError):
            return None
        return v if math.isfinite(v) else None

    def _take_reading(self) -> ClimateReading:
        ts = datetime.now()
        err: Optional[str] = None
        temp: Optional[float] = None
        hum: Optional[float] = None
        try:
            raw_t, raw_h = self._sensor.read()
            temp = self._clean(raw_t)
            hum = self._clean(raw_h)
            if temp is None and hum is None:
                err = "sensor returned no usable values"
        except Exception as exc:
            err = str(exc) or exc.__class__.__name__
        return ClimateReading(timestamp=ts, epoch=ts.timestamp(), temperature_c=temp, humidity_pct=hum, error=err)

    def run(self) -> None:  # noqa: C901 - straightforward loop
        interval = self._effective_interval()
        threshold = max(1, int(self._cfg.sensor_failure_threshold))
        self._t0_mono = time.monotonic()
        next_tick = self._t0_mono
        self._log.info("Climate sampler started (interval %.2f s, sensor=%s)", interval, self._sensor.description)
        try:
            while not self._stop_event.is_set():
                reading = self._take_reading()
                with self._lock:
                    self.readings.append(reading)
                failed = reading.error is not None or (
                    reading.temperature_c is None and reading.humidity_pct is None
                )
                if failed:
                    self.read_errors += 1
                    self.consecutive_failures += 1
                    self.max_consecutive_failures = max(self.max_consecutive_failures, self.consecutive_failures)
                    self._log.warning(
                        "Temp/humidity read failed (%d in a row): %s",
                        self.consecutive_failures, reading.error or "no data",
                    )
                    if self.consecutive_failures >= threshold and not self._failure_reported:
                        self._failure_reported = True
                        if self._on_error is not None:
                            try:
                                self._on_error(
                                    f"Temp/humidity sensor failed {self.consecutive_failures} reads in a row",
                                    None,
                                )
                            except Exception:
                                self._log.exception("Error callback failed")
                else:
                    if self.consecutive_failures >= threshold:
                        self._log.info("Temp/humidity sensor recovered after %d failures", self.consecutive_failures)
                    self.consecutive_failures = 0
                    self._failure_reported = False

                next_tick += interval
                now = time.monotonic()
                if next_tick < now:
                    next_tick = now  # we fell behind; don't try to catch up in a burst
                self._stop_event.wait(next_tick - now)
        except Exception as exc:  # unexpected failure: report and exit thread cleanly
            self._log.exception("Climate sampler crashed")
            if self._on_error is not None:
                try:
                    self._on_error("Climate sampler crashed", exc)
                except Exception:
                    pass
        finally:
            try:
                self._sensor.close()
            except Exception:
                self._log.exception("Failed to close temp/humidity sensor")
            self._log.info(
                "Climate sampler stopped: %d reading(s), %d read error(s)",
                len(self.readings), self.read_errors,
            )


# --------------------------------------------------------------------------
# Analysis
# --------------------------------------------------------------------------
@dataclass
class RejectedSample:
    timestamp: datetime
    value: Optional[float]
    reason: str


@dataclass
class SeriesStats:
    count: int
    mean: float
    median: float
    std: float
    minimum: float
    maximum: float
    range: float
    first: float
    last: float
    q1: float
    q3: float


@dataclass
class SeriesAnalysis:
    label: str
    unit: str
    total_readings: int
    accepted: list[tuple[datetime, float]] = field(default_factory=list)
    rejected: list[RejectedSample] = field(default_factory=list)
    missing_count: int = 0
    stats: Optional[SeriesStats] = None

    @property
    def rejected_count(self) -> int:
        return len(self.rejected)


@dataclass
class ClimateAnalysis:
    temperature: SeriesAnalysis
    humidity: SeriesAnalysis
    total_readings: int
    start_time: Optional[datetime]
    end_time: Optional[datetime]


def _stats(values: list[float]) -> SeriesStats:
    n = len(values)
    sorted_vals = sorted(values)
    # simple linear-interpolation percentiles
    def pct(p: float) -> float:
        if n == 1:
            return sorted_vals[0]
        pos = (n - 1) * p
        lo = int(math.floor(pos))
        hi = int(math.ceil(pos))
        frac = pos - lo
        return sorted_vals[lo] * (1 - frac) + sorted_vals[hi] * frac

    first, last = values[0], values[-1]
    return SeriesStats(
        count=n,
        mean=float(statistics.fmean(values)),
        median=float(statistics.median(values)),
        std=float(statistics.stdev(values)) if n > 1 else 0.0,
        minimum=float(min(values)),
        maximum=float(max(values)),
        range=float(max(values) - min(values)),
        first=float(first),
        last=float(last),
        q1=float(pct(0.25)),
        q3=float(pct(0.75)),
    )


def _analyze_series(
    readings: list[ClimateReading],
    extractor: Callable[[ClimateReading], Optional[float]],
    label: str,
    unit: str,
    valid_range: tuple[float, float],
    spike_threshold: float,
    window: int,
) -> SeriesAnalysis:
    lo, hi = valid_range
    result = SeriesAnalysis(label=label, unit=unit, total_readings=len(readings))
    plausible: list[tuple[int, datetime, float]] = []

    for idx, r in enumerate(readings):
        value = extractor(r)
        if value is None or not math.isfinite(value):
            result.missing_count += 1
            result.rejected.append(RejectedSample(r.timestamp, None, "Missing/invalid reading"))
            continue
        if not (lo <= value <= hi):
            result.rejected.append(
                RejectedSample(r.timestamp, value, f"Outside plausible range [{lo:g}, {hi:g}] {unit}")
            )
            continue
        plausible.append((idx, r.timestamp, float(value)))

    half = max(1, int(window) // 2)
    outlier_positions: set[int] = set()
    values = [p[2] for p in plausible]
    for i in range(len(plausible)):
        if len(plausible) < 3:
            break
        neighbors = [values[j] for j in range(max(0, i - half), min(len(plausible), i + half + 1)) if j != i]
        if len(neighbors) < 2:
            continue
        med = statistics.median(neighbors)
        if abs(values[i] - med) > spike_threshold:
            outlier_positions.add(i)

    for i, (_idx, ts, value) in enumerate(plausible):
        if i in outlier_positions:
            result.rejected.append(
                RejectedSample(ts, value, f"Spike rejected (>{spike_threshold:g} {unit} from local median)")
            )
        else:
            result.accepted.append((ts, value))

    result.rejected.sort(key=lambda s: s.timestamp)
    if result.accepted:
        result.stats = _stats([v for _, v in result.accepted])
    return result


def analyze_climate(readings: list[ClimateReading], config) -> ClimateAnalysis:
    """Clean readings and compute per-sensor statistics."""
    temps = _analyze_series(
        readings,
        lambda r: r.temperature_c,
        "Temperature",
        "°C",
        tuple(config.temp_valid_range_c),
        float(config.temp_outlier_threshold_c),
        int(config.outlier_window_samples),
    )
    hums = _analyze_series(
        readings,
        lambda r: r.humidity_pct,
        "Humidity",
        "%RH",
        tuple(config.humidity_valid_range_pct),
        float(config.humidity_outlier_threshold_pct),
        int(config.outlier_window_samples),
    )
    start = readings[0].timestamp if readings else None
    end = readings[-1].timestamp if readings else None
    return ClimateAnalysis(temperature=temps, humidity=hums, total_readings=len(readings), start_time=start, end_time=end)
