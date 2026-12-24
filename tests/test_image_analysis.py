from __future__ import annotations

import colorsys

import pytest
from PIL import Image

from config import Config
from image_analysis import (
    ImageAnalysisError,
    analyze_image,
    hsv_color_name,
    make_color_swatch,
    resolve_roi,
)


def _config(**overrides) -> Config:
    values = dict(
        image_roi_x=100,
        image_roi_y=50,
        image_roi_size=100,
        image_histogram_bins=16,
        color_swatch_size_px=64,
    )
    values.update(overrides)
    return Config(**values)


def _image_with_square(square=(200, 100, 50), size=(300, 200), box=(100, 50, 200, 150)) -> Image.Image:
    img = Image.new("RGB", size, (10, 200, 30))
    for y in range(box[1], box[3]):
        for x in range(box[0], box[2]):
            img.putpixel((x, y), square)
    return img


def test_analyze_image_average_color_and_stats():
    img = _image_with_square()
    a = analyze_image(img, _config())
    assert (a.roi_x, a.roi_y, a.roi_width, a.roi_height) == (100, 50, 100, 100)
    assert a.avg_rgb_int == (200, 100, 50)
    assert a.avg_r == pytest.approx(200.0) and a.avg_g == pytest.approx(100.0) and a.avg_b == pytest.approx(50.0)
    assert a.hex_color == "#C86432"
    assert a.dominant_channel == "red"
    assert a.share_r_pct == pytest.approx(200 / 350 * 100, abs=1e-6)
    assert a.share_g_pct == pytest.approx(100 / 350 * 100, abs=1e-6)
    assert a.share_b_pct == pytest.approx(50 / 350 * 100, abs=1e-6)
    h, s, v = colorsys.rgb_to_hsv(200 / 255, 100 / 255, 50 / 255)
    assert a.hue_deg == pytest.approx(h * 360, abs=1e-4)
    assert a.saturation_pct == pytest.approx(s * 100, abs=1e-4)
    assert a.value_pct == pytest.approx(v * 100, abs=1e-4)
    assert a.luminance == pytest.approx(0.2126 * 200 + 0.7152 * 100 + 0.0722 * 50, abs=1e-4)
    assert 0.0 < a.relative_luminance < 1.0
    assert a.luma_std == pytest.approx(0.0, abs=1e-4)  # ROI is a single flat color
    assert a.chromatic_fraction == pytest.approx(1.0)

    assert [c.name for c in a.channel_stats][:3] == ["Red", "Green", "Blue"]
    red = a.channel_stats[0]
    assert red.mean == pytest.approx(200.0) and red.minimum == 200.0 and red.maximum == 200.0 and red.median == 200.0
    assert sum(a.hist_r) == 10000 and sum(a.hist_g) == 10000 and sum(a.hist_b) == 10000
    # 200 falls in bin [192, 208) -> index 12 of 16
    assert a.hist_r[12] == 10000
    assert a.hue_counts[0] == 10000  # hue ~20 deg -> 0-30 bin
    assert a.roi_notes == []


def test_gray_image_has_no_chromatic_pixels():
    img = Image.new("RGB", (100, 100), (128, 128, 128))
    a = analyze_image(img, _config(image_roi_x=0, image_roi_y=0, image_roi_size=100))
    assert a.hex_color == "#808080"
    assert a.saturation_pct == pytest.approx(0.0, abs=1e-6)
    assert a.chromatic_fraction == pytest.approx(0.0)
    assert sum(a.hue_counts) == 0
    assert a.dominant_channel == "red"  # tie -> first channel


def test_roi_clipping_and_errors():
    img = Image.new("RGB", (100, 80), (1, 2, 3))
    x, y, w, h, notes = resolve_roi(100, 80, 80, 60, 50)
    assert (x, y, w, h) == (80, 60, 20, 20)
    assert notes and "clipped" in notes[0].lower()
    a = analyze_image(img, _config(image_roi_x=80, image_roi_y=60, image_roi_size=50))
    assert a.roi_width == 20 and a.roi_height == 20 and a.roi_notes
    assert a.hex_color == "#010203"

    with pytest.raises(ImageAnalysisError):
        resolve_roi(100, 80, 200, 0, 10)
    with pytest.raises(ImageAnalysisError):
        resolve_roi(100, 80, -50, 0, 10)
    with pytest.raises(ImageAnalysisError):
        resolve_roi(100, 80, 0, 0, 0)
    with pytest.raises(ImageAnalysisError):
        analyze_image(img, _config(image_roi_x=500, image_roi_y=500, image_roi_size=10))


def test_color_swatch_is_solid_average_color_with_border():
    a = analyze_image(_image_with_square(), _config())
    swatch = make_color_swatch(a, 64)
    assert swatch.size == (64, 64)
    assert swatch.getpixel((32, 32)) == (200, 100, 50)
    assert swatch.getpixel((0, 0)) == (128, 128, 128)
    assert swatch.getpixel((63, 63)) == (128, 128, 128)


def test_hsv_color_names():
    assert hsv_color_name(0, 0, 0) == "black"
    assert hsv_color_name(0, 0, 100) == "white"
    assert hsv_color_name(0, 0, 50) == "gray"
    assert hsv_color_name(5, 80, 80) == "red"
    assert hsv_color_name(120, 80, 80) == "green"
    assert hsv_color_name(120, 80, 20) == "dark green"
    assert hsv_color_name(220, 80, 90) == "blue"
    assert hsv_color_name(220, 20, 90) == "light blue"
    assert hsv_color_name(30, 80, 80) == "orange"
    assert hsv_color_name(275, 70, 60) == "purple"
