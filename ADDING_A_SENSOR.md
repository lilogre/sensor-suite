# Adding a New Sensor to a Data-Collection Run

This guide walks through adding another sensor (for example, a pressure
sensor) so that it is sampled during the same collection window as audio and
temperature/humidity, analyzed after collection stops, and written as a new
sheet in the `Data-*.xlsx` workbook.

The example below adds a scalar pressure sensor measured in hPa. The same
pattern applies to multi-value sensors (add more fields to the reading
dataclass and extractor functions).

---

## 1. How a collection run works today

The relevant flow is:

1. `app.py` watches the collection-enable line.
   * Going **HIGH** starts a `CollectionWorker`.
   * Going **LOW** calls `CollectionWorker.request_stop()`, which sets the
     worker's `self._stop_event`.
2. `CollectionWorker._run_cycle()` in `workers.py`:
   * builds the temp/humidity sensor and starts a `ClimateSampler` thread,
     passing the worker's stop event;
   * records audio in the worker thread until the stop event is set;
   * joins the `ClimateSampler` and takes a snapshot of its readings;
   * analyzes audio and climate data;
   * saves the MP3 under `{save_dir}/YYYY/YYMMDD/Audio/`;
   * builds `CollectionReportData` and writes
     `{save_dir}/YYYY/YYMMDD/Data-<timestamp>.xlsx`.
3. `reports_collection.py` builds the Excel sheets (`Audio`, `Temperature`,
   `Humidity`) using the helpers in `excel_utils.py` and charts in
   `charts.py`.

A new sensor therefore needs four pieces:

| Piece | File | Purpose |
|---|---|---|
| Configuration | `config.py` | Sensor type, pin/bus, sampling interval, valid range, outlier settings |
| Sensor module | new file, e.g. `pressure.py` | Hardware adapter, simulated adapter, sampler thread, analysis |
| Collection integration | `workers.py` | Start/stop the sampler during a collection run and analyze its readings |
| Report sheet | `reports_collection.py` (and optionally `charts.py`) | Add the new sheet to the `Data-*.xlsx` workbook |

Tests, `README.md`, and `requirements-rpi.txt` also need small updates.

---

## 2. Add configuration fields (`config.py`)

Add a section to `Config` for the new sensor. Use a distinct sample interval
if the sensor has different timing requirements; otherwise you can reuse
`sensor_sample_interval_s`.

```python
    # -------------------------------------------------------------- pressure
    # "bmp280", "i2c", "sim", ... (whatever your builder supports)
    pressure_sensor: str = "bmp280"
    pressure_sample_interval_s: float = 1.0
    pressure_valid_range_hpa: tuple[float, float] = (300.0, 1100.0)
    pressure_outlier_threshold_hpa: float = 3.0
    # Optional: use a separate failure threshold, or reuse
    # sensor_failure_threshold.
    # pressure_failure_threshold: int = 5
```

Use the existing `outlier_window_samples` for the spike filter unless the
sensor needs a different window. If the sensor uses a GPIO pin, add a pin
field here and document the wiring in `README.md`.

---

## 3. Create the sensor module (example `pressure.py`)

Follow the structure of `climate.py`:

* a lazy hardware adapter (so simulation works on machines without the
  sensor library installed);
* a simulated adapter with realistic glitches;
* a builder that chooses real vs simulated based on `hardware_mode` and
  `pressure_sensor`;
* a sampler thread with its own lock/snapshot and the shared stop event;
* an analysis function that reuses the existing series-cleaning logic.

### 3.1 Adapter and builder

```python
"""Pressure sensor adapter, sampler thread and analysis (example)."""

from __future__ import annotations

import logging
import math
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Optional

from climate import SeriesAnalysis, _analyze_series  # see note below
from hardware import _is_raspberry_pi

LOG = logging.getLogger(__name__)


class PressureSensorError(RuntimeError):
    """Raised when the pressure sensor cannot be created."""


class BasePressureSensor:
    description = "pressure sensor"

    def read(self) -> Optional[float]:
        raise NotImplementedError

    def close(self) -> None:
        pass


class _Bmp280PressureSensor(BasePressureSensor):
    def __init__(self):
        try:
            import adafruit_bmp280  # type: ignore
            import board  # type: ignore
            import busio  # type: ignore
        except Exception as exc:
            raise PressureSensorError(
                f"BMP280 support requires adafruit-circuitpython-bmp280 and Blinka: {exc}"
            ) from exc
        try:
            i2c = busio.I2C(board.SCL, board.SDA)
            # Constructor differs between driver versions; adapt as needed.
            self._dev = adafruit_bmp280.Adafruit_BMP280_I2C(i2c)
        except Exception as exc:
            raise PressureSensorError(f"Could not initialise BMP280 on I2C: {exc}") from exc
        self.description = "BMP280 (I2C)"

    def read(self) -> Optional[float]:
        return float(self._dev.pressure)


class SimulatedPressureSensor(BasePressureSensor):
    description = "simulated pressure sensor"

    def __init__(self, seed: int = 4321):
        import random

        self._rng = random.Random(seed)
        self._n = 0
        self._t0 = time.monotonic()

    def read(self) -> Optional[float]:
        i = self._n
        self._n += 1
        if i > 0 and i % 23 == 0:
            raise RuntimeError("simulated pressure read failure")
        elapsed = time.monotonic() - self._t0
        value = 1013.25 + 2.0 * math.sin(elapsed / 30.0) + self._rng.gauss(0.0, 0.15)
        if i > 0 and i % 17 == 0:
            value += 500.0  # out-of-range glitch
        return value


def build_pressure_sensor(config, logger: Optional[logging.Logger] = None) -> BasePressureSensor:
    kind = str(config.pressure_sensor).lower()
    mode = str(config.hardware_mode).lower()
    if kind == "sim" or mode == "sim" or (mode == "auto" and not _is_raspberry_pi()):
        return SimulatedPressureSensor()
    if kind == "bmp280":
        return _Bmp280PressureSensor()
    raise PressureSensorError(f"Unknown pressure_sensor {config.pressure_sensor!r}")
```

> Import sensor drivers lazily inside the adapter (like `climate.py` does) so
> simulation and tests do not require Raspberry Pi packages.

### 3.2 Reading and sampler thread

The sampler runs alongside `ClimateSampler` during the same collection
window. It uses the **same** `stop_event` so it stops when the collection line
goes low, when audio fails, or when the app shuts down.

```python
@dataclass
class PressureReading:
    timestamp: datetime
    epoch: float
    pressure_hpa: Optional[float]
    error: Optional[str] = None


class PressureSampler(threading.Thread):
    """Reads the pressure sensor once per interval in its own thread."""

    def __init__(
        self,
        config,
        sensor: BasePressureSensor,
        stop_event: threading.Event,
        logger: Optional[logging.Logger] = None,
        on_error: Optional[Callable[[str, BaseException | None], None]] = None,
    ):
        super().__init__(name="PressureSampler", daemon=True)
        self._cfg = config
        self._sensor = sensor
        self._stop_event = stop_event
        self._log = logger or LOG
        self._on_error = on_error
        self.readings: list[PressureReading] = []
        self._lock = threading.Lock()
        self.read_errors = 0
        self.consecutive_failures = 0
        self.max_consecutive_failures = 0
        self._failure_reported = False

    def _effective_interval(self) -> float:
        interval = max(0.01, float(self._cfg.pressure_sample_interval_s))
        if str(self._cfg.hardware_mode).lower() == "sim":
            interval *= max(0.01, float(self._cfg.sim_time_scale))
        return interval

    def snapshot(self) -> list[PressureReading]:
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

    def _take_reading(self) -> PressureReading:
        ts = datetime.now()
        value: Optional[float] = None
        err: Optional[str] = None
        try:
            value = self._clean(self._sensor.read())
            if value is None:
                err = "sensor returned no usable value"
        except Exception as exc:
            err = str(exc) or exc.__class__.__name__
        return PressureReading(ts, ts.timestamp(), value, err)

    def run(self) -> None:
        interval = self._effective_interval()
        threshold = max(1, int(self._cfg.sensor_failure_threshold))
        next_tick = time.monotonic()
        self._log.info(
            "Pressure sampler started (interval %.2f s, sensor=%s)",
            interval,
            self._sensor.description,
        )
        try:
            while not self._stop_event.is_set():
                reading = self._take_reading()
                with self._lock:
                    self.readings.append(reading)

                failed = reading.error is not None or reading.pressure_hpa is None
                if failed:
                    self.read_errors += 1
                    self.consecutive_failures += 1
                    self.max_consecutive_failures = max(
                        self.max_consecutive_failures, self.consecutive_failures
                    )
                    self._log.warning(
                        "Pressure read failed (%d in a row): %s",
                        self.consecutive_failures,
                        reading.error or "no data",
                    )
                    if self.consecutive_failures >= threshold and not self._failure_reported:
                        self._failure_reported = True
                        if self._on_error is not None:
                            try:
                                self._on_error(
                                    f"Pressure sensor failed {self.consecutive_failures} reads in a row",
                                    None,
                                )
                            except Exception:
                                self._log.exception("Error callback failed")
                else:
                    if self.consecutive_failures >= threshold:
                        self._log.info(
                            "Pressure sensor recovered after %d failures",
                            self.consecutive_failures,
                        )
                    self.consecutive_failures = 0
                    self._failure_reported = False

                next_tick += interval
                now = time.monotonic()
                if next_tick < now:
                    next_tick = now
                self._stop_event.wait(next_tick - now)
        except Exception as exc:
            self._log.exception("Pressure sampler crashed")
            if self._on_error is not None:
                try:
                    self._on_error("Pressure sampler crashed", exc)
                except Exception:
                    pass
        finally:
            try:
                self._sensor.close()
            except Exception:
                self._log.exception("Failed to close pressure sensor")
            self._log.info(
                "Pressure sampler stopped: %d reading(s), %d read error(s)",
                len(self.readings),
                self.read_errors,
            )
```

### 3.3 Analysis

`climate._analyze_series` already implements the plausible-range check,
missing-reading tracking, and rolling-median spike rejection for any reading
object that has a `.timestamp` and an extractor function. For this example we
reuse it with `SeriesAnalysis`:

```python
def analyze_pressure(readings: list[PressureReading], config) -> SeriesAnalysis:
    return _analyze_series(
        readings,
        lambda r: r.pressure_hpa,
        "Pressure",
        "hPa",
        tuple(config.pressure_valid_range_hpa),
        float(config.pressure_outlier_threshold_hpa),
        int(config.outlier_window_samples),
    )
```

`_analyze_series` is currently a private helper in `climate.py`. That works,
but if you plan to add several sensors, consider promoting it to a public
function (for example `sensor_analysis.analyze_series`) to avoid importing a
private name.

The returned `SeriesAnalysis` already provides:
* `accepted` as a list of `(datetime, value)`;
* `rejected` samples with reasons;
* `missing_count`, `rejected_count`, `total_readings`;
* `stats` (`count`, mean, median, std, min/max, quartiles, first/last).

---

## 4. Integrate into the collection run (`workers.py`)

### 4.1 Import the new module

```python
from pressure import (
    PressureSampler,
    analyze_pressure,
    build_pressure_sensor,
)
```

### 4.2 Start the sampler alongside `ClimateSampler`

In `CollectionWorker._run_cycle()`, after the climate sampler has been
started and before audio recording begins:

```python
        # -- optional pressure sensor + sampler thread ---------------------
        pressure_sensor = None
        pressure_sampler = None
        try:
            pressure_sensor = build_pressure_sensor(cfg, log)
            pressure_sampler = PressureSampler(
                cfg,
                pressure_sensor,
                self._stop_event,
                logger=log,
                on_error=lambda msg, exc=None: self._errors.report("pressure", msg, exc),
            )
            pressure_sampler.start()
            log.info(
                "Pressure sampling started (%s)",
                getattr(pressure_sensor, "description", type(pressure_sensor).__name__),
            )
        except Exception as exc:
            self._errors.report("pressure", "Pressure sensor could not be initialised", exc)
            notes.append(f"Pressure sensor could not be initialised: {exc}")
```

This treats the new sensor as optional: if it fails to initialise, the
collection run still proceeds and the workbook records a note. If the sensor
must be present for a valid run, mirror the climate sensor's behaviour
instead — report the error and `return` from `_run_cycle()`.

### 4.3 Join the sampler and snapshot readings

After the audio recorder returns and the existing climate sampler has been
joined/snapshotted, do the same for the new sampler:

```python
        pressure_readings = []
        if pressure_sampler is not None:
            pressure_sampler.join(
                timeout=max(5.0, float(cfg.pressure_sample_interval_s) * 3 + 5.0)
            )
            if pressure_sampler.is_alive():
                self._errors.report(
                    "pressure", "Pressure sampler thread did not stop in time"
                )
            pressure_readings = pressure_sampler.snapshot()
```

The join is important: it guarantees the sampler has stopped writing and
closed its sensor before the analysis starts and the app shuts down.

### 4.4 Analyze the readings

Add a block next to the climate analysis. Follow the same error-handling
conventions: unexpected failures go to `ErrorManager` and a note in the
workbook; no valid readings also produce an error + note.

```python
        pressure_analysis = None
        if pressure_sampler is not None:
            try:
                pressure_analysis = analyze_pressure(pressure_readings, cfg)
            except Exception as exc:
                self._errors.report("pressure", "Pressure analysis failed", exc)
                notes.append(f"Pressure analysis failed: {exc}")
            if pressure_analysis is not None:
                if not pressure_analysis.accepted:
                    msg = (
                        "No valid pressure samples were collected "
                        f"({pressure_analysis.total_readings} readings)"
                    )
                    self._errors.report("pressure", msg)
                    notes.append(msg + ".")
                if pressure_analysis.rejected_count:
                    log.info(
                        "Pressure: %d accepted, %d rejected/missing out of %d readings",
                        len(pressure_analysis.accepted),
                        pressure_analysis.rejected_count,
                        pressure_analysis.total_readings,
                    )
```

### 4.5 Extend `CollectionReportData` and pass the new values

In `reports_collection.py`, add fields to `CollectionReportData` (keep them
after the existing defaults so the dataclass stays valid):

```python
    pressure: Optional[SeriesAnalysis] = None
    pressure_sensor_description: str = ""
    pressure_interval_s: float = 1.0
    pressure_read_errors: int = 0
    pressure_max_consecutive_failures: int = 0
```

Then populate them when constructing `report` in `workers.py`:

```python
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
            pressure=pressure_analysis,
            pressure_sensor_description=(
                getattr(pressure_sensor, "description", "")
                if pressure_sensor is not None
                else ""
            ),
            pressure_interval_s=float(cfg.pressure_sample_interval_s),
            pressure_read_errors=(
                pressure_sampler.read_errors if pressure_sampler is not None else 0
            ),
            pressure_max_consecutive_failures=(
                pressure_sampler.max_consecutive_failures
                if pressure_sampler is not None
                else 0
            ),
            notes=notes,
        )
```

If you are adding many sensors, consider grouping the per-sensor report
fields into a small dataclass (like `CollectionReportData` already does for
audio and climate) instead of repeating parallel fields.

---

## 5. Add a sheet to the `Data-*.xlsx` workbook (`reports_collection.py`)

`build_collection_workbook()` creates the workbook and one sheet per data
source. Add the new sheet alongside `Temperature` and `Humidity`:

```python
        ws_pressure = wb.create_sheet("Pressure")
        if report.pressure is not None:
            _write_pressure_sheet(
                ws_pressure, report.pressure, report, temp, log
            )
        else:
            write_title(ws_pressure, 1, "Pressure Data", f"Session: {report.timestamp}")
            note_cell(ws_pressure, 3, 1, "No pressure data was recorded.", ERROR_FONT)
```

> The sheet order is significant for the existing integration tests. If you
> add `Pressure` after `Humidity`, update the expected `sheetnames` lists in
> `tests/test_app.py` and `tests/test_workers.py`.

Write the sheet following the same layout as `_write_climate_sheet` in
`reports_collection.py` — title, summary key/value table, statistics table,
rejected/missing table, raw samples table, and an embedded chart:

```python
def _write_pressure_sheet(
    ws,
    series: SeriesAnalysis,
    report: CollectionReportData,
    temp: Path,
    log,
) -> None:
    set_column_widths(ws, {"A": 32, "B": 22, "C": 46, "D": 30})
    row = write_title(
        ws,
        1,
        "Pressure Data",
        f"Session: {report.timestamp} - sensor: "
        f"{report.pressure_sensor_description or 'unknown'}",
    )

    row = write_section(ws, row, "Summary", span=2)
    row = write_kv_table(
        ws,
        row,
        [
            ("Readings logged", series.total_readings, "0"),
            ("Accepted samples", len(series.accepted), "0"),
            ("Rejected samples (invalid or outlier)", series.rejected_count, "0"),
            ("  of which missing/invalid readings", series.missing_count, "0"),
            ("Sensor read errors during collection", report.pressure_read_errors, "0"),
            ("Max consecutive read failures", report.pressure_max_consecutive_failures, "0"),
            ("Sampling interval (s)", round(report.pressure_interval_s, 3), "0.000"),
        ],
    )

    if series.stats is not None:
        s = series.stats
        unit = series.unit
        row = write_section(ws, row, "Statistics (accepted samples)", span=2)
        row = write_kv_table(
            ws,
            row,
            [
                ("Sample count", s.count, "0"),
                (f"Mean ({unit})", s.mean, "0.000"),
                (f"Median ({unit})", s.median, "0.000"),
                (f"Standard deviation ({unit})", s.std, "0.000"),
                (f"Minimum ({unit})", s.minimum, "0.000"),
                (f"Maximum ({unit})", s.maximum, "0.000"),
                (f"Range ({unit})", s.range, "0.000"),
                (f"First value ({unit})", s.first, "0.000"),
                (f"Last value ({unit})", s.last, "0.000"),
                (f"25th percentile ({unit})", s.q1, "0.000"),
                (f"75th percentile ({unit})", s.q3, "0.000"),
            ],
        )
    else:
        row = note_cell(
            ws,
            row,
            1,
            "No valid pressure samples were available for analysis.",
            ERROR_FONT,
        )
        row += 1

    row = write_section(ws, row, f"Rejected / Missing Samples ({series.rejected_count})", span=3)
    if series.rejected:
        rej_rows = [
            (
                r.timestamp,
                round(r.value, 3) if isinstance(r.value, (int, float)) else "-",
                r.reason,
            )
            for r in series.rejected
        ]
        row = write_table(
            ws,
            row,
            ["Timestamp", f"Reading ({series.unit})", "Reason"],
            rej_rows,
            formats=[None, "0.000", None],
        )
    else:
        row = note_cell(ws, row, 1, "No readings were rejected.", NOTE_FONT)
        row += 1

    row = write_section(ws, row, f"Raw Samples ({series.total_readings})", span=4)
    raw: list[tuple[datetime, str, str]] = []
    for ts, value in series.accepted:
        raw.append((ts, f"{value:.3f}", "Accepted"))
    for r in series.rejected:
        val = f"{r.value:.3f}" if isinstance(r.value, (int, float)) else "-"
        raw.append((r.timestamp, val, f"Rejected - {r.reason}"))
    raw.sort(key=lambda item: item[0])
    raw_rows = [(ts, round(ts.timestamp(), 3), val, status) for ts, val, status in raw]
    write_table(
        ws,
        row,
        ["Timestamp", "Epoch (s)", f"Value ({series.unit})", "Status"],
        raw_rows,
        formats=[None, "0.00", None, None],
    )

    if series.accepted:
        try:
            graph = charts.plot_climate_series(
                series,
                temp / "pressure.png",
                color="#2ca02c",
                title=f"Pressure vs time - {report.timestamp}",
            )
            embed_image(ws, graph, "F2", max_width_px=GRAPH_MAX_WIDTH_PX)
        except Exception:
            log.exception("Failed to generate pressure chart")
            raise
```

`charts.plot_climate_series` works for any `SeriesAnalysis` (it only uses
`label`, `unit`, `accepted`, and `rejected`). For cleaner naming as more
sensors are added, you can add a generic alias such as
`plot_sensor_series = plot_climate_series` or rename the function and update
its callers.

The workbook still saves to `{save_dir}/YYYY/YYMMDD/Data-<timestamp>.xlsx`;
if the new sensor produces a raw data file, save it through
`config.session_dirs(when)` (for example into a new subdirectory alongside
`Audio/` and `Images/`) rather than inventing a separate top-level path.

---

## 6. Dependencies, docs, and tests

* Add the real sensor driver to `requirements-rpi.txt` (for example
  `adafruit-circuitpython-bmp280`). Keep imports inside the hardware adapter
  so simulation still works without the package.
* Add the sensor's wiring/configuration notes to `README.md`.
* Add tests:
  * **Adapter/sampler**: simulated readings are produced, a read exception is
    recorded as a failed reading, and `sensor_failure_threshold` consecutive
    failures invoke `on_error`.
  * **Analysis**: out-of-range values and spikes are rejected; statistics are
    computed from accepted samples.
  * **Report**: building a collection workbook includes the new sheet, summary
    values, raw samples, and the embedded chart.
  * **Integration**: update exact `sheetnames` assertions in
    `tests/test_app.py` and `tests/test_workers.py`, and add the simulated
    sensor to the end-to-end run so the new sheet is exercised.
* Run the full test suite and a simulated session:

```bash
uv run pytest
uv run tools/demo_sim.py
```

Then open the generated `demo_output/YYYY/YYMMDD/Data-*.xlsx` and confirm the
new sheet appears with its summary, tables, and chart.

---

## 7. Checklist and design notes

* **Shared stop event**: pass `self._stop_event` to the new sampler so it
  stops when the collection line goes low, on audio failure, and on shutdown.
* **Join before snapshot**: always join each sampler thread and check for a
  timeout before reading its snapshot and closing the collection cycle.
* **Never block audio**: run slow sensors in their own sampler thread; never
  perform sensor I/O in `CollectionWorker` while audio is recording.
* **Simulation parity**: provide a simulated adapter and honour
  `sim_time_scale` in the sampler interval (see `_effective_interval` in
  `climate.py`).
* **Error policy**: every read should either return a value or raise; the
  sampler converts exceptions to a missing reading. Analysis should reject
  implausible values/spikes and still produce a workbook. Unexpected setup or
  analysis failures should go through `ErrorManager.report(...)` and add a
  note to the workbook.
* **Close hardware**: close the sensor in the sampler thread's `finally`
  block, just as `ClimateSampler` does.
* **Avoid duplication**: after adding a second or third sensor, consider
  factoring the repeated "polling sampler" and "series analysis" code out of
  `climate.py` into reusable generic modules so each sensor module only
  supplies its adapter/simulator and extractor functions.
