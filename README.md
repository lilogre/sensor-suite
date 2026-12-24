# Raspberry Pi 5 Sensor Recorder

A multithreaded data-collection and analysis application for a Raspberry Pi 5.
It records audio and temperature/humidity while an external "collect" line is
high, analyzes the session and writes an Excel workbook (with charts) plus an
MP3 of the raw audio. A front-panel button triggers a high-resolution camera
still with autofocus; the configured square region of the image is analyzed for
average color and color-spectrum data and written to its own Excel workbook
with the JPEG saved alongside.

Everything is configured in **[`config.py`](config.py)**.

---

## Hardware and wiring

Pins use Broadcom (BCM) numbering and can be changed in `config.py`.

| Function | Default pin | Wiring |
|---|---|---|
| Green LED — program running | GPIO 17 | GPIO → 220–330 Ω resistor → LED → GND |
| Red LED — error latched | GPIO 27 | same |
| Blue LED — collecting / analyzing | GPIO 22 | same |
| Yellow LED — taking / processing picture | GPIO 23 | same |
| Picture button | GPIO 5 | GPIO → momentary button → GND (internal pull-up) |
| Error reset / acknowledge button | GPIO 6 | GPIO → momentary button → GND (internal pull-up) |
| Data-collection enable input | GPIO 24 | external 3.3 V logic signal; internal pull-down, normally LOW |
| Temp/humidity sensor data (DHT22/11) | GPIO 4 | data pin per sensor datasheet (4.7–10 kΩ pull-up to 3.3 V) |

Notes:

* Use **3.3 V logic only** on the GPIO header — it is not 5 V tolerant.
* If the LEDs are wired active-low (GPIO sinking current), set `led_active_high = False`.
  If the buttons are wired active-high, set `buttons_pull_up = False`.
  If the collection line is externally pulled low, set `collection_pull_down = False`.
* Camera: any CSI camera supported by Picamera2. Autofocus is enabled when
  present (e.g. Camera Module 3); fixed-focus modules still work.
* Temp/humidity sensor options via `temp_humidity_sensor`: `"dht22"` (default),
  `"dht11"`, `"sht31"` (I2C), `"bme280"` (I2C), or `"sim"`. For I2C sensors enable
  I2C with `sudo raspi-config` → Interface Options → I2C.

## Raspberry Pi setup

On Raspberry Pi OS (Bookworm or newer, 64-bit recommended):

```bash
sudo apt update
sudo apt install -y python3-picamera2 python3-gpiozero python3-lgpio \
                    python3-sounddevice ffmpeg

# Recommended: let the uv venv see the apt-installed Picamera2/GPIO packages
uv venv --system-site-packages
uv pip install -r requirements.txt
uv pip install -r requirements-rpi.txt      # or only the sensor driver you need
```

* `ffmpeg` (with `libmp3lame`) converts the captured WAV audio to MP3.
* `python3-picamera2` is best installed from apt (it depends on `libcamera`).
* For DHT22/DHT11 on Pi 5 you may also need `libgpiod`/`libgpiod2` per Adafruit's
  Blinka instructions for your OS release. If you have a choice of sensor, an
  I2C SHT31 or BME280 is the most robust option on Pi 5.
* If you prefer a clean pip-only venv (without `--system-site-packages`), see
  the Picamera2 notes for your OS or install `gpiozero`/`sounddevice` from
  `requirements-rpi.txt`.

USB microphone: plug it in and check with `arecord -l`. The first sound device
is used unless `audio_device` is set to an index or name in `config.py`.

## Development / trying it without a Pi

The code runs anywhere with Python ≥ 3.11 using simulated hardware (synthetic
microphone signal, synthetic temp/humidity sensor with realistic glitches, and
a synthetic camera scene). `hardware_mode = "auto"` picks simulation when not
on a Raspberry Pi.

```bash
uv venv
uv pip install -r requirements.txt
uv run pytest            # 23 unit/integration tests, all simulated
uv run tools/demo_sim.py # runs a full simulated session into ./demo_output/
```

To force simulation on a Pi (or real hardware in a test): set `hardware_mode` in
`config.py` or run with `SENSOR_HARDWARE_MODE=sim uv run main.py`.

## Running on the Pi

```bash
uv run main.py
```

Start-up creates the output directories and appends to the shared log file.
`Ctrl+C` or `SIGTERM` shuts down gracefully: an active collection is stopped,
its analysis completes, and all LEDs are turned off.

## Start automatically at boot (systemd)

A ready-to-edit service unit is provided at
[`deploy/sensor-suite.service`](deploy/sensor-suite.service). It assumes the
project is cloned to `/home/coepi/sensor-suite` and runs as user `coepi`; adjust
`User`, `Group`, `WorkingDirectory`, and the two paths in `ExecStart` if your
Pi setup differs.

```bash
# Make sure the service user can access audio, camera, GPIO and I2C devices
# (group names depend on your Pi OS; ignore groups that do not exist).
sudo usermod -aG audio,video,gpio,i2c,spi coepi

# Install the unit file (run this as coepi from the project directory).
sudo cp deploy/sensor-suite.service /etc/systemd/system/sensor-suite.service
sudo nano /etc/systemd/system/sensor-suite.service   # adjust paths if needed

# Reload systemd, enable at boot, and start immediately.
sudo systemctl daemon-reload
sudo systemctl enable --now sensor-suite.service

# Check status and follow the application log.
systemctl status sensor-suite.service
journalctl -u sensor-suite.service -f
```

The application also writes its unified log file to `logs/sensor_recorder.log`
inside the project directory (configured by `log_dir` and `log_file_name`).

Useful service commands:

```bash
sudo systemctl restart sensor-suite.service   # restart after config/code changes
sudo systemctl stop sensor-suite.service      # stop now
sudo systemctl disable sensor-suite.service   # do not start at boot
```

The service uses the virtual environment's Python directly
(`.venv/bin/python`), so install the Python dependencies and Pi-specific
packages first as described in **Raspberry Pi setup** above. The unit sends
`SIGTERM` for shutdown and allows up to 30 seconds for an active collection to
finish its analysis before systemd force-stops it.

### Behaviour

| Event | Action |
|---|---|
| Program running | Green LED on. |
| Collection line goes **HIGH** | Blue LED on; a collection cycle starts in a background thread. |
| Collection line goes **LOW** | Recording stops, analysis runs (blue LED stays on), workbook + MP3 are written, then blue LED turns off. |
| Line still HIGH when a cycle finishes | A new collection cycle starts. (One collection cycle runs at a time.) |
| Picture button pressed | Yellow LED on; camera captures a still in its own thread (works while collecting/analyzing); image saved and analyzed; workbook written; yellow LED off. Presses while a picture is already in progress are ignored and logged. |
| Reset button pressed | Logs the acknowledgement and clears the latched red error LED. |
| Any reported error | Logged with details/traceback and red LED turns on (latched until reset). Other functions keep working where possible. |
| Shutdown | All LEDs off. |

Isolated temp/humidity read glitches (checksum errors) are logged as warnings
and recorded as missing readings; `sensor_failure_threshold` consecutive
failures (default 5) raise a latched error. Analysis additionally rejects
out-of-range values and isolated spikes (leave-one-out rolling median).

### Threads

* **Main thread** — polls buttons and the collection-enable line, supervises workers.
* **`CollectionWorker`** — records audio in its own thread; after the line goes low it analyzes and writes the report.
* **`ClimateSampler`** — reads temperature/humidity once per `sensor_sample_interval_s` (default 1 s).
* **`PictureWorker`** — captures the still, analyzes the ROI and writes the image workbook.

See **[`ADDING_A_SENSOR.md`](ADDING_A_SENSOR.md)** for a step-by-step guide to
adding another sensor to the collection run and its Excel workbook.

## Configuration (`config.py`)

Key settings (all fields are documented inline in `config.py`):

* **Paths** — `save_dir` (main output path for all workbooks, audio files and images), `log_dir` and `log_file_name` (single shared log file).
* **GPIO pins** — LED pins, button pins, collection-enable pin, active levels/pulls.
* **Hardware selection** — `hardware_mode` (`"auto"`, `"real"`, `"sim"`) and `temp_humidity_sensor`.
* **Sensor** — `dht_pin`, `sensor_sample_interval_s`, plausible ranges, outlier thresholds/window.
* **Audio** — `audio_sample_rate` (44100), `audio_channels`, `audio_device`, `audio_chunk_seconds`, spectrogram limit, peak count/threshold.
* **Camera** — `camera_resolution` (default 3280×2464; `None` = sensor native resolution), autofocus toggle/timeout, warm-up/settle delays, JPEG quality.
* **Image ROI** — `image_roi_x`, `image_roi_y`, `image_roi_size`: top-left corner and side length of the square in full-resolution pixels. If the square extends outside the image it is clipped to the image bounds and the workbook records both the requested and analyzed region. A region completely outside the image is an error.
* **Excel** — `image_histogram_bins`, `excel_image_max_width_px`, `color_swatch_size_px`.

## Outputs

Outputs are organised under `save_dir` by year and day:

```
{save_dir}/2026/261224/
    Data-YYYY-MM-DD_HH-MM-SS.xlsx    # sensor collection workbook
    Image-YYYY-MM-DD_HH-MM-SS.xlsx   # camera capture workbook
    Audio/
        YYYY-MM-DD_HH-MM-SS.mp3
    Images/
        YYYY-MM-DD_HH-MM-SS.jpg
```

The year directory uses `YYYY` and the day directory uses `YYMMDD` (for example
`save_dir/2026/261224` for 24 December 2026). All Excel files generated that
day share the day directory; audio files go in `Audio/` and image files in
`Images/`.

All output files are named with the local date/time at the end of processing;
workbooks use `Data-YYYY-MM-DD_HH-MM-SS.xlsx` for collection runs and
`Image-YYYY-MM-DD_HH-MM-SS.xlsx` for camera captures (workbook title property
is also set to the date/time). A numeric suffix (`_1`, …) is added only if the
same second collides.

### Collection session -> `{save_dir}/YYYY/YYMMDD`

* `Data-YYYY-MM-DD_HH-MM-SS.xlsx`
  * **Audio** — recording details, level statistics (peak/RMS dBFS, crest factor, DC offset, zero-crossings, silent fraction), spectral statistics (dominant frequency, centroid, bandwidth, 85 % roll-off, flatness), frequency-band energy table, top spectral peaks table, embedded waveform, magnitude spectrum and spectrogram charts.
  * **Temperature** — collection summary, accepted/rejected/missing counts, statistics (count, mean, median, std dev, min, max, range, first/last, quartiles), rejected-samples table with reasons, full raw samples table, embedded graph with rejected points marked.
  * **Humidity** — same layout as Temperature.
* `Audio/YYYY-MM-DD_HH-MM-SS.mp3` — raw captured audio (mono mixdown if `audio_channels > 1`). If ffmpeg conversion fails, the error is latched and the raw audio is kept as a `.wav` fallback in `Audio/`.

### Camera capture -> `{save_dir}/YYYY/YYMMDD`

* `Images/YYYY-MM-DD_HH-MM-SS.jpg` — full-resolution still copy.
* `Image-YYYY-MM-DD_HH-MM-SS.xlsx`
  * **Image Analysis** — capture details (camera, autofocus status, Picamera2 metadata), ROI coordinates, average color (RGB float/8-bit, hex, HSV, color family, channel shares, Rec.709 luminance, relative luminance, contrast, chromatic fraction), per-channel statistics table, embedded scaled-down raw image (`excel_image_max_width_px`) and a solid-color thumbnail of the average color value.
  * **Color Spectrum** — RGB channel histogram table (counts and percentages per bin), hue distribution table for chromatic pixels, and an embedded RGB histogram chart.

### Logs -> `log_dir`

`sensor_recorder.log` — one shared log file (in `log_dir`, filename configurable via `log_file_name`) that receives logs from every module and worker thread, appended across runs. It records the start/stop of each data-collection, analysis, picture-capture and picture-processing sequence, errors with tracebacks, warnings (e.g. sensor glitches, ROI clipping, autofocus notes), and reset-button acknowledgements. Logging also goes to stdout.

## Error handling

* Every hardware, sensor, file and report operation that can fail is wrapped;
  failures are logged and routed to `ErrorManager`, which latches the red LED
  until the reset button is pressed.
* Audio capture failure does not discard the climate data: the workbook is
  still produced with a note on the Audio sheet. A failed MP3 export falls back
  to WAV. Missing/invalid temperature or humidity data produces a workbook
  showing the problem instead of crashing the service.
* If the camera or its capture fails, the error is latched, the yellow LED is
  cleared and the application stays responsive for the next attempt.
* Focus not locking after the autofocus cycle (for example, a fixed-focus
  camera module) is logged as a warning and recorded in the image workbook;
  the capture still proceeds. Set `camera_autofocus = False` if not wanted.
* The worker threads catch all exceptions so the main loop and other
  functions continue to run.

## Tests

```bash
uv run pytest
```

Covers audio analysis and export, climate cleaning/statistics and sampling
thread, image ROI/color/histogram analysis, error latches and reset, worker
failure paths, and a full simulated end-to-end run (collection -> workbook +
MP3, picture -> workbook + JPG, error -> reset).

## Project structure

```
config.py              configuration section (pins, paths, analysis settings)
main.py                entry point: logging setup, signals, starts the app
app.py                 main loop/state machine: line, buttons, worker supervision
hardware.py            gpiozero LEDs/buttons/input and simulated hardware
errors.py              ErrorManager: logging + latched red error LED
workers.py             CollectionWorker and PictureWorker threads
audio.py               USB recording (sounddevice/sim), WAV/MP3 export, spectrum analysis
climate.py             sensor adapters, ClimateSampler thread, data cleaning + statistics
camera.py              Picamera2 still capture with autofocus (and simulated scene)
image_analysis.py      ROI average color, RGB histogram, hue distribution, swatch
charts.py              matplotlib (Agg) charts embedded in the workbooks
excel_utils.py         shared openpyxl styling/image helpers
reports_collection.py  Audio / Temperature / Humidity workbook builder
reports_image.py       Image Analysis / Color Spectrum workbook builder
tools/demo_sim.py      simulated end-to-end demo producing ./demo_output/
tests/                 pytest suite (simulated hardware)
requirements.txt       core dependencies
requirements-rpi.txt   Raspberry Pi hardware extras (see README)
deploy/sensor-suite.service  systemd unit for start-at-boot on the Pi
```
