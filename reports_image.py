"""Excel workbook builder for a camera capture.

Sheets: "Image Analysis" (capture details, ROI, average color, embedded scaled
image and average-color swatch) and "Color Spectrum" (RGB histogram, hue
distribution, histogram chart).
"""

from __future__ import annotations

import logging
import math
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from openpyxl import Workbook
from openpyxl.styles import Font

import charts
from excel_utils import (
    embed_image,
    note_cell,
    set_column_widths,
    set_workbook_properties,
    write_kv_table,
    write_section,
    write_table,
    write_title,
)
from image_analysis import ColorAnalysis, hsv_color_name, make_color_swatch

LOG = logging.getLogger(__name__)
NOTE_FONT = Font(italic=True, size=10, color="7F6000")
GRAPH_MAX_WIDTH_PX = 900
DEFAULT_ROW_HEIGHT_PX = 20


@dataclass
class ImageReportData:
    timestamp: str
    image_file_name: str
    captured_at: datetime
    image_width: int
    image_height: int
    camera_info: str
    focus_locked: Optional[bool]
    autofocus_note: str
    metadata: dict[str, Any]
    analysis: ColorAnalysis
    notes: list[str] = field(default_factory=list)


def build_image_workbook(
    output_path: Path,
    report: ImageReportData,
    jpg_path: Path,
    config,
    logger: Optional[logging.Logger] = None,
) -> Path:
    log = logger or LOG
    a = report.analysis
    wb = Workbook()
    with tempfile.TemporaryDirectory(prefix="image_report_") as td:
        temp = Path(td)

        ws = wb.active
        ws.title = "Image Analysis"
        set_column_widths(ws, {"A": 40, "B": 30, "C": 16, "D": 16, "E": 14})
        row = write_title(ws, 1, "Camera Image Analysis", f"Session: {report.timestamp}")

        if report.notes:
            row = write_section(ws, row, "Notes", span=2)
            for note in report.notes:
                row = note_cell(ws, row, 1, note, NOTE_FONT)
            row += 1

        row = write_section(ws, row, "Capture Details", span=2)
        if report.focus_locked is True:
            focus_text = "Yes"
        elif report.focus_locked is False:
            focus_text = "No"
        else:
            focus_text = "Not confirmed"
        capture_items: list[tuple] = [
            ("Captured at", report.captured_at),
            ("Image file", report.image_file_name),
            ("Resolution (px)", f"{report.image_width} x {report.image_height}"),
            ("Camera", report.camera_info),
            ("Autofocus enabled", "Yes" if config.camera_autofocus else "No"),
            ("Focus locked", focus_text),
        ]
        if report.autofocus_note:
            capture_items.append(("Autofocus note", report.autofocus_note))
        for key, value in (report.metadata or {}).items():
            capture_items.append((f"Camera metadata: {key}", value))
        row = write_kv_table(ws, row, capture_items)

        row = write_section(ws, row, "Analysis Region (ROI)", span=2)
        row = write_kv_table(
            ws,
            row,
            [
                (
                    "Requested square (x, y, size)",
                    f"x={a.requested_x}, y={a.requested_y}, size={a.requested_size} px",
                ),
                (
                    "Analyzed region (x, y, width, height)",
                    f"x={a.roi_x}, y={a.roi_y}, {a.roi_width} x {a.roi_height} px",
                ),
                ("ROI notes", "; ".join(a.roi_notes) if a.roi_notes else "None"),
            ],
        )

        row = write_section(ws, row, "Average Color (ROI)", span=2)
        color_family = hsv_color_name(a.hue_deg, a.saturation_pct, a.value_pct)
        dominant_pct = {
            "red": a.share_r_pct,
            "green": a.share_g_pct,
            "blue": a.share_b_pct,
        }[a.dominant_channel]
        row = write_kv_table(
            ws,
            row,
            [
                ("Average R (0-255)", a.avg_r, "0.000"),
                ("Average G (0-255)", a.avg_g, "0.000"),
                ("Average B (0-255)", a.avg_b, "0.000"),
                ("Average RGB (8-bit)", f"({a.avg_rgb_int[0]}, {a.avg_rgb_int[1]}, {a.avg_rgb_int[2]})"),
                ("Hex color", a.hex_color),
                ("Hue (deg)", a.hue_deg, "0.0"),
                ("Saturation (%)", a.saturation_pct, "0.0"),
                ("Value / brightness (%)", a.value_pct, "0.0"),
                ("Color family", color_family),
                ("Dominant channel", f"{a.dominant_channel} ({dominant_pct:.1f}%)"),
                ("Red channel share (%)", a.share_r_pct, "0.0"),
                ("Green channel share (%)", a.share_g_pct, "0.0"),
                ("Blue channel share (%)", a.share_b_pct, "0.0"),
                ("Luminance (Rec.709 luma, 0-255)", a.luminance, "0.00"),
                ("Relative luminance (linear, 0-1)", a.relative_luminance, "0.0000"),
                ("Luminance std dev (contrast)", a.luma_std, "0.00"),
                ("Chromatic pixel fraction (%)", a.chromatic_fraction * 100.0, "0.0"),
            ],
        )

        row = write_section(ws, row, "Per-Channel Statistics (ROI)", span=6)
        stat_rows = [
            (s.name, round(s.mean, 3), round(s.std, 3), round(s.minimum, 2), round(s.maximum, 2), round(s.median, 3))
            for s in a.channel_stats
        ]
        write_table(
            ws,
            row,
            ["Channel", "Mean", "Std dev", "Min", "Max", "Median"],
            stat_rows,
            formats=[None, "0.000", "0.000", "0.00", "0.00", "0.000"],
        )

        # -- embedded images on sheet 1 -----------------------------------
        max_w = int(config.excel_image_max_width_px)
        scale = min(1.0, max_w / float(report.image_width))
        disp_w, disp_h = report.image_width * scale, report.image_height * scale
        ws.cell(row=1, column=6, value="Captured image (JPEG, scaled to fit)").font = Font(bold=True, color="1F3864")
        embed_image(ws, jpg_path, "F2", max_width_px=max_w)

        swatch_path = temp / "swatch.png"
        swatch = make_color_swatch(a, int(config.color_swatch_size_px))
        swatch.save(swatch_path, format="PNG")
        swatch_label_row = 2 + int(math.ceil(disp_h / DEFAULT_ROW_HEIGHT_PX)) + 1
        ws.cell(
            row=swatch_label_row,
            column=6,
            value=f"Average color swatch: {a.hex_color}  RGB {a.avg_rgb_int}",
        ).font = Font(bold=True, color="1F3864")
        embed_image(ws, swatch_path, f"F{swatch_label_row + 1}")

        # -- sheet 2: color spectrum --------------------------------------
        ws2 = wb.create_sheet("Color Spectrum")
        set_column_widths(ws2, {"A": 16, "B": 16, "C": 13, "D": 11, "E": 13, "F": 11, "G": 13, "H": 11})
        row2 = write_title(
            ws2,
            1,
            "Color Spectrum Analysis",
            f"Session: {report.timestamp} - ROI {a.roi_width}x{a.roi_height} px at ({a.roi_x}, {a.roi_y})",
        )
        row2 = write_section(ws2, row2, f"RGB Histogram ({a.histogram_bin_count} bins)", span=8)
        total = max(1, a.roi_width * a.roi_height)
        hist_rows = []
        for i in range(a.histogram_bin_count):
            hist_rows.append(
                (
                    i + 1,
                    f"{a.histogram_edges[i]:.0f} - {a.histogram_edges[i + 1]:.0f}",
                    a.hist_r[i],
                    round(a.hist_r[i] / total * 100.0, 3),
                    a.hist_g[i],
                    round(a.hist_g[i] / total * 100.0, 3),
                    a.hist_b[i],
                    round(a.hist_b[i] / total * 100.0, 3),
                )
            )
        row2 = write_table(
            ws2,
            row2,
            ["Bin", "Intensity range", "Red count", "Red (%)", "Green count", "Green (%)", "Blue count", "Blue (%)"],
            hist_rows,
            formats=[None, None, "0", "0.000", "0", "0.000", "0", "0.000"],
        )

        row2 = write_section(ws2, row2, "Hue Distribution (chromatic pixels, S >= 10%)", span=3)
        row2 = write_kv_table(
            ws2,
            row2,
            [("Chromatic pixels (% of ROI)", round(a.chromatic_fraction * 100.0, 2), "0.00")],
        )
        chromatic_total = sum(a.hue_counts)
        hue_rows = []
        for i, count in enumerate(a.hue_counts):
            pct = round(count / chromatic_total * 100.0, 2) if chromatic_total else 0.0
            hue_rows.append((f"{a.hue_edges[i]:.0f} - {a.hue_edges[i + 1]:.0f}", count, pct))
        write_table(
            ws2,
            row2,
            ["Hue range (deg)", "Pixel count", "Share of chromatic pixels (%)"],
            hue_rows,
            formats=[None, "0", "0.00"],
        )

        try:
            hist_png = charts.plot_rgb_histogram(a, temp / "rgb_histogram.png")
            embed_image(ws2, hist_png, "J2", max_width_px=GRAPH_MAX_WIDTH_PX)
        except Exception:
            log.exception("Failed to generate RGB histogram chart")
            raise

        set_workbook_properties(wb, f"Camera capture {report.timestamp}")
        output_path.parent.mkdir(parents=True, exist_ok=True)
        wb.save(output_path)
    log.info("Saved image workbook: %s", output_path)
    return output_path
