"""Small openpyxl helpers shared by the Excel report builders."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional, Sequence

from openpyxl.drawing.image import Image as XLImage
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from PIL import Image

TITLE_FONT = Font(bold=True, size=14, color="1F3864")
SUBTITLE_FONT = Font(italic=True, size=9, color="595959")
SECTION_FONT = Font(bold=True, size=11, color="FFFFFF")
SECTION_FILL = PatternFill("solid", fgColor="2F5597")
HEADER_FONT = Font(bold=True, color="FFFFFF")
HEADER_FILL = PatternFill("solid", fgColor="4472C4")
LABEL_FONT = Font(bold=True)
THIN = Side(style="thin", color="BFBFBF")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
WRAP_TOP = Alignment(wrap_text=True, vertical="top")
CENTER = Alignment(horizontal="center", vertical="center", wrap_text=True)
DATETIME_FORMAT = "yyyy-mm-dd hh:mm:ss"


def set_column_widths(ws, widths: dict[str, float]) -> None:
    for col, width in widths.items():
        ws.column_dimensions[col].width = width


def write_title(ws, row: int, text: str, subtext: Optional[str] = None) -> int:
    ws.cell(row=row, column=1, value=text).font = TITLE_FONT
    if subtext:
        ws.cell(row=row + 1, column=1, value=subtext).font = SUBTITLE_FONT
        return row + 3
    return row + 2


def write_section(ws, row: int, text: str, col: int = 1, span: int = 2) -> int:
    """Write a section heading bar and return the next row."""
    for offset in range(max(1, span)):
        cell = ws.cell(row=row, column=col + offset)
        cell.fill = SECTION_FILL
        cell.font = SECTION_FONT
    ws.cell(row=row, column=col, value=text)
    return row + 1


def write_kv_table(
    ws,
    start_row: int,
    items: Sequence[Sequence[object]],
    col: int = 1,
    value_format: Optional[str] = None,
) -> int:
    """Write label/value rows; column ``col`` holds labels, ``col+1`` values.

    Items are ``(label, value)`` or ``(label, value, number_format)``.
    """
    row = start_row
    for item in items:
        label, value = item[0], item[1]
        item_fmt = item[2] if len(item) > 2 and item[2] else value_format
        c1 = ws.cell(row=row, column=col, value=label)
        c1.font = LABEL_FONT
        c1.border = BORDER
        c1.alignment = WRAP_TOP
        if isinstance(value, datetime):
            c2 = ws.cell(row=row, column=col + 1, value=value)
            c2.number_format = DATETIME_FORMAT
        else:
            c2 = ws.cell(row=row, column=col + 1, value=value)
            if item_fmt and isinstance(value, (int, float)):
                c2.number_format = item_fmt
        c2.border = BORDER
        c2.alignment = Alignment(vertical="top", wrap_text=True)
        row += 1
    return row + 1


def write_table(
    ws,
    start_row: int,
    headers: Sequence[str],
    rows: Iterable[Sequence[object]],
    col: int = 1,
    formats: Optional[Sequence[Optional[str]]] = None,
    total_row: Optional[Sequence[object]] = None,
) -> int:
    """Write a styled table with header; return the row after the table plus one."""
    row = start_row
    for j, header in enumerate(headers):
        cell = ws.cell(row=row, column=col + j, value=header)
        cell.font = HEADER_FONT
        cell.fill = HEADER_FILL
        cell.alignment = CENTER
        cell.border = BORDER
    ws.row_dimensions[row].height = 28
    row += 1
    for data in rows:
        for j, value in enumerate(data):
            if isinstance(value, datetime):
                cell = ws.cell(row=row, column=col + j, value=value)
                cell.number_format = DATETIME_FORMAT
            else:
                cell = ws.cell(row=row, column=col + j, value=value)
                if formats and j < len(formats) and formats[j] and isinstance(value, (int, float)):
                    cell.number_format = formats[j]
            cell.border = BORDER
            cell.alignment = Alignment(vertical="top", wrap_text=False, horizontal="right" if isinstance(value, (int, float)) else "left")
        row += 1
    if total_row is not None:
        for j, value in enumerate(total_row):
            cell = ws.cell(row=row, column=col + j, value=value)
            cell.font = LABEL_FONT
            cell.border = BORDER
            if formats and j < len(formats) and formats[j] and isinstance(value, (int, float)):
                cell.number_format = formats[j]
        row += 1
    return row + 1


def embed_image(
    ws,
    image_path: Path,
    anchor: str,
    max_width_px: Optional[int] = None,
    max_height_px: Optional[int] = None,
) -> None:
    """Insert an image anchored at a cell, scaled to fit max dimensions."""
    with Image.open(image_path) as im:
        w, h = im.size
    scale = 1.0
    if max_width_px and w > max_width_px:
        scale = min(scale, max_width_px / float(w))
    if max_height_px and h > max_height_px:
        scale = min(scale, max_height_px / float(h))
    xl_img = XLImage(str(image_path))
    xl_img.width = max(1, int(round(w * scale)))
    xl_img.height = max(1, int(round(h * scale)))
    ws.add_image(xl_img, anchor)


def note_cell(ws, row: int, col: int, text: str, font: Optional[Font] = None) -> int:
    cell = ws.cell(row=row, column=col, value=text)
    cell.alignment = Alignment(wrap_text=True, vertical="top")
    if font is not None:
        cell.font = font
    return row + 1


def set_workbook_properties(wb, title: str) -> None:
    wb.properties.title = title
    wb.properties.creator = "Raspberry Pi Sensor Recorder"
