"""Still-image analysis: ROI average color and color-spectrum statistics."""

from __future__ import annotations

import colorsys
import logging
from dataclasses import dataclass, field
from typing import Optional

import numpy as np
from matplotlib.colors import rgb_to_hsv
from PIL import Image, ImageDraw

LOG = logging.getLogger(__name__)


class ImageAnalysisError(ValueError):
    """Raised when the configured analysis region is invalid for an image."""


@dataclass
class ChannelStats:
    name: str
    mean: float
    std: float
    minimum: float
    maximum: float
    median: float


@dataclass
class ColorAnalysis:
    image_width: int
    image_height: int
    # Requested ROI
    requested_x: int
    requested_y: int
    requested_size: int
    # ROI actually analyzed (clipped to image bounds if needed)
    roi_x: int
    roi_y: int
    roi_width: int
    roi_height: int
    roi_notes: list[str] = field(default_factory=list)

    avg_r: float = 0.0
    avg_g: float = 0.0
    avg_b: float = 0.0
    avg_rgb_int: tuple[int, int, int] = (0, 0, 0)
    hex_color: str = "#000000"
    hue_deg: float = 0.0
    saturation_pct: float = 0.0
    value_pct: float = 0.0
    luminance: float = 0.0
    relative_luminance: float = 0.0
    dominant_channel: str = "red"
    share_r_pct: float = 0.0
    share_g_pct: float = 0.0
    share_b_pct: float = 0.0
    luma_std: float = 0.0
    chromatic_fraction: float = 0.0
    channel_stats: list[ChannelStats] = field(default_factory=list)
    histogram_bin_count: int = 0
    histogram_edges: list[float] = field(default_factory=list)
    hist_r: list[int] = field(default_factory=list)
    hist_g: list[int] = field(default_factory=list)
    hist_b: list[int] = field(default_factory=list)
    hue_edges: list[float] = field(default_factory=list)
    hue_counts: list[int] = field(default_factory=list)


def resolve_roi(width: int, height: int, x: int, y: int, size: int) -> tuple[int, int, int, int, list[str]]:
    """Clip the requested square ROI to the image; raise if nothing remains."""
    if size <= 0:
        raise ImageAnalysisError(f"IMAGE ROI size must be positive (got {size})")
    x = int(x)
    y = int(y)
    size = int(size)
    x1 = x + size
    y1 = y + size
    notes: list[str] = []
    if x < 0 or y < 0 or x1 > width or y1 > height:
        notes.append(
            f"Requested ROI (x={x}, y={y}, size={size}) extends outside the "
            f"{width}x{height} image and was clipped"
        )
    cx0 = max(0, x)
    cy0 = max(0, y)
    cx1 = min(width, x1)
    cy1 = min(height, y1)
    if cx1 <= cx0 or cy1 <= cy0:
        raise ImageAnalysisError(
            f"ROI (x={x}, y={y}, size={size}) does not overlap the {width}x{height} image"
        )
    return cx0, cy0, cx1 - cx0, cy1 - cy0, notes


def analyze_image(image: Image.Image, config) -> ColorAnalysis:
    """Compute average color and color-spectrum statistics for the ROI."""
    if image.mode != "RGB":
        image = image.convert("RGB")
    width, height = image.size
    x, y, w, h, notes = resolve_roi(width, height, config.image_roi_x, config.image_roi_y, config.image_roi_size)
    arr = np.asarray(image, dtype=np.float32)
    roi = arr[y:y + h, x:x + w, :]
    pixels = roi.reshape(-1, 3)

    avg = roi.mean(axis=(0, 1), dtype=np.float64)
    r, g, b = (float(avg[0]), float(avg[1]), float(avg[2]))
    avg_int = tuple(int(round(np.clip(c, 0.0, 255.0))) for c in (r, g, b))
    hex_color = "#{:02X}{:02X}{:02X}".format(*avg_int)
    hue, sat, val = colorsys.rgb_to_hsv(
        min(max(r / 255.0, 0.0), 1.0), min(max(g / 255.0, 0.0), 1.0), min(max(b / 255.0, 0.0), 1.0)
    )

    luma = 0.2126 * pixels[:, 0] + 0.7152 * pixels[:, 1] + 0.0722 * pixels[:, 2]
    luminance = float(0.2126 * r + 0.7152 * g + 0.0722 * b)

    def linearize(c: np.ndarray) -> np.ndarray:
        c = np.clip(c / 255.0, 0.0, 1.0)
        return np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4)

    avg_lin = linearize(np.array([r, g, b], dtype=np.float64))
    relative_luminance = float(0.2126 * avg_lin[0] + 0.7152 * avg_lin[1] + 0.0722 * avg_lin[2])

    total = r + g + b
    if total > 0:
        shares = (r / total * 100.0, g / total * 100.0, b / total * 100.0)
    else:
        shares = (0.0, 0.0, 0.0)
    names = ("red", "green", "blue")
    dominant = names[int(np.argmax(shares))]

    stats = []
    for i, name in enumerate(("Red", "Green", "Blue")):
        ch = pixels[:, i]
        stats.append(
            ChannelStats(
                name=name,
                mean=float(ch.mean()),
                std=float(ch.std()),
                minimum=float(ch.min()),
                maximum=float(ch.max()),
                median=float(np.median(ch)),
            )
        )
    stats.append(
        ChannelStats(
            name="Luminance (Rec.709 luma)",
            mean=float(luma.mean()),
            std=float(luma.std()),
            minimum=float(luma.min()),
            maximum=float(luma.max()),
            median=float(np.median(luma)),
        )
    )

    bins = max(2, int(config.image_histogram_bins))
    hist_edges = np.linspace(0.0, 256.0, bins + 1)
    hist_r, _ = np.histogram(pixels[:, 0], bins=hist_edges)
    hist_g, _ = np.histogram(pixels[:, 1], bins=hist_edges)
    hist_b, _ = np.histogram(pixels[:, 2], bins=hist_edges)

    # Hue distribution for chromatic pixels only (saturation >= 10%).
    hsv = rgb_to_hsv(pixels / 255.0)
    chromatic = hsv[:, 1] >= 0.10
    chromatic_fraction = float(np.mean(chromatic))
    hue_deg_px = hsv[chromatic, 0] * 360.0
    hue_edges = np.linspace(0.0, 360.0, 13)
    hue_counts, _ = np.histogram(hue_deg_px, bins=hue_edges)

    LOG.info(
        "Image analysis ROI %dx%d at (%d, %d): avg RGB=(%.1f, %.1f, %.1f) %s",
        w, h, x, y, r, g, b, hex_color,
    )
    return ColorAnalysis(
        image_width=width,
        image_height=height,
        requested_x=int(config.image_roi_x),
        requested_y=int(config.image_roi_y),
        requested_size=int(config.image_roi_size),
        roi_x=x,
        roi_y=y,
        roi_width=w,
        roi_height=h,
        roi_notes=notes,
        avg_r=r,
        avg_g=g,
        avg_b=b,
        avg_rgb_int=avg_int,  # type: ignore[arg-type]
        hex_color=hex_color,
        hue_deg=float(hue * 360.0),
        saturation_pct=float(sat * 100.0),
        value_pct=float(val * 100.0),
        luminance=luminance,
        relative_luminance=relative_luminance,
        dominant_channel=dominant,
        share_r_pct=float(shares[0]),
        share_g_pct=float(shares[1]),
        share_b_pct=float(shares[2]),
        luma_std=float(luma.std()),
        chromatic_fraction=chromatic_fraction,
        channel_stats=stats,
        histogram_bin_count=bins,
        histogram_edges=[float(e) for e in hist_edges],
        hist_r=[int(v) for v in hist_r],
        hist_g=[int(v) for v in hist_g],
        hist_b=[int(v) for v in hist_b],
        hue_edges=[float(e) for e in hue_edges],
        hue_counts=[int(v) for v in hue_counts],
    )


def make_color_swatch(analysis: ColorAnalysis, size: int = 120) -> Image.Image:
    """Create a solid thumbnail filled with the average color (1px gray border)."""
    size = max(16, int(size))
    swatch = Image.new("RGB", (size, size), analysis.avg_rgb_int)
    draw = ImageDraw.Draw(swatch)
    draw.rectangle([0, 0, size - 1, size - 1], outline=(128, 128, 128))
    return swatch


def hsv_color_name(hue_deg: float, saturation_pct: float, value_pct: float) -> str:
    """Rough human-readable color family for the average color."""
    if value_pct < 8:
        return "black"
    if saturation_pct < 10:
        if value_pct > 90:
            return "white"
        if value_pct > 65:
            return "light gray"
        if value_pct > 35:
            return "gray"
        return "dark gray"
    h = hue_deg % 360.0
    if h < 15 or h >= 345:
        base = "red"
    elif h < 45:
        base = "orange"
    elif h < 70:
        base = "yellow"
    elif h < 160:
        base = "green"
    elif h < 200:
        base = "cyan"
    elif h < 255:
        base = "blue"
    elif h < 290:
        base = "purple"
    else:
        base = "magenta"
    if value_pct < 35:
        return f"dark {base}"
    if saturation_pct < 35 and value_pct > 70:
        return f"light {base}"
    return base
