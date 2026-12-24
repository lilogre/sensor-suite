"""Camera capture: high-resolution stills with autofocus via Picamera2.

On real hardware ``picamera2`` is used.  The camera is opened on demand for
each still, allowed to warm up and run an autofocus cycle, then a PIL RGB image
is captured and the camera is released.  In simulation mode a synthetic test
scene is rendered instead so the rest of the pipeline can be exercised.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional

import numpy as np
from PIL import Image

from hardware import _is_raspberry_pi

LOG = logging.getLogger(__name__)


class CameraError(RuntimeError):
    """Raised when a picture cannot be captured."""


@dataclass
class CapturedImage:
    image: Image.Image  # RGB
    captured_at: datetime
    camera_info: str
    focus_locked: Optional[bool] = None
    autofocus_note: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


def _sim_sleep(config, seconds: float) -> None:
    """Sleep in simulation, scaled by sim_time_scale."""
    delay = max(0.0, float(seconds)) * max(0.0, float(config.sim_time_scale))
    if delay > 0:
        time.sleep(delay)


class Camera:
    """Captures a single still image."""

    def __init__(self, config, logger: Optional[logging.Logger] = None):
        self._cfg = config
        self._log = logger or LOG
        mode = str(config.hardware_mode).lower()
        if mode == "sim":
            self._sim = True
        elif mode == "real":
            self._sim = False
        else:
            self._sim = not _is_raspberry_pi()

    def capture(self) -> CapturedImage:
        if self._sim:
            return self._capture_simulated()
        return self._capture_picamera2()

    # -- real hardware -----------------------------------------------------
    def _capture_picamera2(self) -> CapturedImage:
        cfg = self._cfg
        try:
            from libcamera import controls  # type: ignore
            from picamera2 import Picamera2  # type: ignore
        except Exception as exc:
            raise CameraError(
                "Picamera2 is not available (on Raspberry Pi OS install python3-picamera2)"
            ) from exc

        picam2 = None
        focus_locked: Optional[bool] = None
        af_note = ""
        try:
            picam2 = Picamera2()
            main = {}
            if cfg.camera_resolution is not None:
                main = {"size": (int(cfg.camera_resolution[0]), int(cfg.camera_resolution[1]))}
            still_config = picam2.create_still_configuration(main=main)
            actual_size = still_config.get("main", {}).get("size")
            self._log.info("Configuring camera still capture at %s", actual_size)
            picam2.configure(still_config)
            picam2.start()

            warmup = max(0.0, float(cfg.camera_warmup_s))
            if warmup:
                time.sleep(warmup)

            if cfg.camera_autofocus:
                try:
                    # Auto mode: run one full autofocus scan and then hold focus.
                    picam2.set_controls({"AfMode": controls.AfModeEnum.Auto})
                    job = picam2.autofocus_cycle(wait=False)
                    try:
                        focus_locked = bool(job.get_result(timeout=float(cfg.camera_autofocus_timeout_s)))
                    except TimeoutError:
                        focus_locked = None
                        af_note = (
                            f"Autofocus timed out after {cfg.camera_autofocus_timeout_s:g} s; "
                            "captured without confirmed focus lock"
                        )
                        self._log.warning(af_note)
                        try:
                            picam2.cancel_all_and_flush()
                        except Exception:
                            self._log.exception("Failed to flush camera jobs after autofocus timeout")
                    else:
                        if focus_locked:
                            self._log.info("Autofocus locked")
                        else:
                            af_note = "Autofocus cycle finished without a confirmed focus lock"
                            self._log.warning(af_note)
                except Exception as exc:
                    af_note = f"Autofocus not available or failed: {exc}"
                    self._log.warning(af_note)

            settle = max(0.0, float(cfg.camera_still_settle_s))
            if settle:
                time.sleep(settle)

            image = picam2.capture_image("main")
            if image.mode != "RGB":
                image = image.convert("RGB")
            try:
                raw_md = picam2.capture_metadata()
                metadata = _pick_metadata(raw_md)
            except Exception:
                metadata = {}
            captured_at = datetime.now()
            self._log.info("Camera captured %dx%d image", image.width, image.height)
            return CapturedImage(
                image=image,
                captured_at=captured_at,
                camera_info="Picamera2 still capture",
                focus_locked=focus_locked,
                autofocus_note=af_note,
                metadata=metadata,
            )
        except CameraError:
            raise
        except Exception as exc:
            raise CameraError(f"Camera capture failed: {exc}") from exc
        finally:
            if picam2 is not None:
                try:
                    picam2.stop()
                except Exception:
                    self._log.exception("Error stopping camera")
                try:
                    picam2.close()
                except Exception:
                    self._log.exception("Error closing camera")

    # -- simulation --------------------------------------------------------
    def _capture_simulated(self) -> CapturedImage:
        cfg = self._cfg
        t_start = time.monotonic()
        if cfg.camera_resolution is not None:
            width, height = int(cfg.camera_resolution[0]), int(cfg.camera_resolution[1])
        else:
            width, height = 3280, 2464
        focus_locked: Optional[bool] = None
        af_note = ""
        if cfg.camera_autofocus:
            _sim_sleep(cfg, float(cfg.camera_autofocus_timeout_s) * 0.1)
            focus_locked = True
        _sim_sleep(cfg, cfg.camera_warmup_s + cfg.camera_still_settle_s)

        rng = np.random.default_rng(int(time.time()) % 100000)
        img = _render_test_scene(width, height, rng)
        image = Image.fromarray(img, mode="RGB")
        elapsed = time.monotonic() - t_start
        self._log.info("Simulated camera captured %dx%d image in %.2f s", width, height, elapsed)
        return CapturedImage(
            image=image,
            captured_at=datetime.now(),
            camera_info="Simulated camera (synthetic test scene)",
            focus_locked=focus_locked,
            autofocus_note=af_note,
            metadata={"Simulated": True, "Width": width, "Height": height},
        )


def _pick_metadata(raw: dict) -> dict[str, Any]:
    """Keep a small JSON-friendly subset of Picamera2 metadata."""
    wanted = ("ExposureTime", "AnalogueGain", "Lux", "ColourTemperature", "AfState", "FocusFoM")
    out: dict[str, Any] = {}
    for key in wanted:
        if key not in raw:
            continue
        value = raw[key]
        if isinstance(value, (int, float, str, bool)):
            out[key] = value
        elif isinstance(value, (tuple, list)):
            out[key] = [v if isinstance(v, (int, float, str, bool)) else str(v) for v in value]
        else:
            out[key] = str(value)
    return out


def _render_test_scene(width: int, height: int, rng: np.random.Generator) -> np.ndarray:
    """Render a synthetic colorful test scene with noise."""
    y = np.linspace(0.0, 1.0, height, dtype=np.float32)[:, None]
    x = np.linspace(0.0, 1.0, width, dtype=np.float32)[None, :]
    # Background: soft blue-grey vertical gradient.
    img = np.empty((height, width, 3), dtype=np.float32)
    img[..., 0] = 70.0 + 90.0 * y + 20.0 * x
    img[..., 1] = 90.0 + 80.0 * y + 15.0 * x
    img[..., 2] = 120.0 + 70.0 * y + 10.0 * x

    def box(x0, y0, x1, y1, color):
        iy0, iy1 = int(y0 * height), int(y1 * height)
        ix0, ix1 = int(x0 * width), int(x1 * width)
        img[iy0:iy1, ix0:ix1] = np.array(color, dtype=np.float32)

    def circle(cx, cy, r, color):
        yy = (np.arange(height, dtype=np.float32)[:, None] / height - cy) * (height / width)
        xx = np.arange(width, dtype=np.float32)[None, :] / width - cx
        mask = (xx * xx + yy * yy) <= r * r
        img[mask] = np.array(color, dtype=np.float32)

    # Colorful patches around the scene.
    box(0.04, 0.06, 0.28, 0.38, (205, 60, 50))       # red
    box(0.32, 0.06, 0.56, 0.38, (60, 170, 75))       # green
    box(0.70, 0.08, 0.95, 0.42, (230, 195, 50))      # yellow
    circle(0.18, 0.72, 0.13, (120, 70, 190))          # purple
    circle(0.80, 0.78, 0.15, (40, 170, 200))          # cyan
    # Central target square (covered by the default ROI: x 1140..2140, y 732..1732).
    cx0, cy0, cx1, cy1 = 0.30, 0.27, 0.72, 0.74
    box(cx0, cy0, cx1, cy1, (205, 115, 60))           # orange target
    # Soft shading inside the target so it is not perfectly flat.
    ix0, ix1 = int(cx0 * width), int(cx1 * width)
    iy0, iy1 = int(cy0 * height), int(cy1 * height)
    rgb = np.array([205.0, 115.0, 60.0], dtype=np.float32)
    tx = np.linspace(-1.0, 1.0, ix1 - ix0, dtype=np.float32)[None, :]
    ty = np.linspace(-1.0, 1.0, iy1 - iy0, dtype=np.float32)[:, None]
    img[iy0:iy1, ix0:ix1] = rgb[None, None, :] * (1.0 + 0.04 * ty + 0.03 * tx)[..., None]
    # Sensor-like noise.
    img += rng.normal(0.0, 2.0, size=img.shape).astype(np.float32)
    return np.clip(img, 0, 255).astype(np.uint8)
