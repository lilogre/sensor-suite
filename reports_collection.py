"""Excel workbook builder for a data-collection session.

Sheets: "Audio", "Temperature" and "Humidity".  All charts are rendered with
matplotlib into a temporary directory and embedded as pictures.
"""

from __future__ import annotations

import logging
import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

from openpyxl import Workbook
from openpyxl.styles import Font

import charts
from audio import AudioAnalysis, AudioData
from climate import ClimateAnalysis, SeriesAnalysis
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

LOG = logging.getLogger(__name__)
NOTE_FONT = Font(italic=True, size=10, color="7F6000")
ERROR_FONT = Font(italic=True, bold=True, size=10, color="C00000")
GRAPH_MAX_WIDTH_PX = 900


@dataclass
class CollectionReportData:
    timestamp: str
    audio_data: Optional[AudioData] = None
    audio_analysis: Optional[AudioAnalysis] = None
    audio_file_name: Optional[str] = None
    audio_file_kind: Optional[str] = None
    climate: Optional[ClimateAnalysis] = None
    sensor_description: str = ""
    sensor_interval_s: float = 1.0
    sensor_read_errors: int = 0
    sensor_max_consecutive_failures: int = 0
    notes: list[str] = field(default_factory=list)


def build_collection_workbook(
    output_path: Path,
    report: CollectionReportData,
    config,
    logger: Optional[logging.Logger] = None,
) -> Path:
    log = logger or LOG
    wb = Workbook()
    with tempfile.TemporaryDirectory(prefix="sensor_report_") as td:
        temp = Path(td)

        ws_audio = wb.active
        ws_audio.title = "Audio"
        _write_audio_sheet(ws_audio, report, config, temp, log)

        ws_temp = wb.create_sheet("Temperature")
        if report.climate is not None:
            _write_climate_sheet(ws_temp, report.climate.temperature, "Temperature", "#d62728", report, temp, log)
        else:
            write_title(ws_temp, 1, "Temperature Data", f"Session: {report.timestamp}")
            note_cell(ws_temp, 3, 1, "No temperature data was recorded.", ERROR_FONT)

        ws_hum = wb.create_sheet("Humidity")
        if report.climate is not None:
            _write_climate_sheet(ws_hum, report.climate.humidity, "Humidity", "#1f77b4", report, temp, log)
        else:
            write_title(ws_hum, 1, "Humidity Data", f"Session: {report.timestamp}")
            note_cell(ws_hum, 3, 1, "No humidity data was recorded.", ERROR_FONT)

        set_workbook_properties(wb, f"Sensor data {report.timestamp}")
        output_path.parent.mkdir(parents=True, exist_ok=True)
        wb.save(output_path)
    log.info("Saved collection workbook: %s", output_path)
    return output_path


# --------------------------------------------------------------------------
# Audio sheet
# --------------------------------------------------------------------------
def _write_audio_sheet(ws, report: CollectionReportData, config, temp: Path, log) -> None:
    set_column_widths(ws, {"A": 38, "B": 28, "C": 16, "D": 18, "E": 14})
    row = write_title(ws, 1, "Audio Data & Spectrum Analysis", f"Session: {report.timestamp}")

    if report.notes:
        row = write_section(ws, row, "Notes", span=2)
        for note in report.notes:
            row = note_cell(ws, row, 1, note, NOTE_FONT)
        row += 1

    ad, an = report.audio_data, report.audio_analysis

    row = write_section(ws, row, "Recording Details", span=2)
    if ad is None:
        row = note_cell(ws, row, 1, "No audio was captured in this session.", ERROR_FONT)
        row += 1
    else:
        saved = "not saved"
        if report.audio_file_name:
            saved = f"{report.audio_file_name} ({report.audio_file_kind or 'file'})"
        items = [
            ("Device / source", ad.device),
            ("Capture started", ad.start_time),
            ("Capture ended", ad.end_time),
            ("Audio duration (s)", round(ad.duration_s, 3), "0.000"),
            ("Wall-clock duration (s)", round(ad.wall_duration_s, 3), "0.000"),
            ("Saved audio file", saved),
            ("Sample rate (Hz)", ad.sample_rate, "0"),
            ("Channels captured", ad.channels, "0"),
            ("Samples analyzed (mono mixdown)", an.n_samples if an is not None else 0, "#,##0"),
            ("Buffer overflows", ad.overflow_count, "0"),
            ("Capture warnings", len(ad.warnings), "0"),
        ]
        if ad.channels > 1:
            items.append(("Note", "Multi-channel capture was mixed down to mono for analysis/export"))
        row = write_kv_table(ws, row, items)

    if an is not None:
        row = write_section(ws, row, "Level Statistics", span=2)
        row = write_kv_table(
            ws,
            row,
            [
                ("Peak amplitude (linear, 0-1)", an.peak_amplitude, "0.0000"),
                ("Peak level (dBFS)", an.peak_dbfs, "0.00"),
                ("RMS amplitude (linear, 0-1)", an.rms, "0.0000"),
                ("RMS level (dBFS)", an.rms_dbfs, "0.00"),
                ("Crest factor (dB)", an.crest_factor_db, "0.00"),
                ("DC offset", an.dc_offset, "0.00000"),
                ("Zero crossings per second", an.zero_crossing_rate, "0.0"),
                ("Silent fraction (%)", an.silence_fraction * 100.0, "0.0"),
            ],
        )

        row = write_section(ws, row, "Spectral Statistics", span=2)
        spec_items = [
            ("Dominant frequency (Hz)", an.dominant_frequency_hz, "0.0"),
            ("Dominant peak magnitude (dB)", an.dominant_magnitude_db, "0.00"),
            ("Spectral centroid (Hz)", an.centroid_hz, "0.0"),
            ("Spectral bandwidth (Hz)", an.bandwidth_hz, "0.0"),
            ("Spectral roll-off, 85% energy (Hz)", an.rolloff85_hz, "0.0"),
            ("Spectral flatness (0-1, higher = noisier)", an.flatness, "0.0000"),
        ]
        if an.spectrogram_truncated_s > 0:
            spec_items.append(
                (
                    "Spectrogram coverage (s)",
                    config.audio_spectrogram_max_seconds,
                    "0.0",
                )
            )
            spec_items.append(
                ("Spectrogram omitted (s)", round(an.spectrogram_truncated_s, 1), "0.0")
            )
        row = write_kv_table(ws, row, spec_items)

        row = write_section(ws, row, "Frequency Band Energy", span=3)
        band_rows = [(name, f"{lo:.0f} - {hi:.0f}", round(pct, 3)) for name, lo, hi, pct in an.band_energies]
        row = write_table(
            ws,
            row,
            ["Band", "Range (Hz)", "Energy (%)"],
            band_rows,
            formats=[None, None, "0.00"],
        )

        row = write_section(ws, row, f"Top Spectral Peaks ({len(an.peaks)})", span=4)
        peak_rows = [
            (i, round(p.frequency_hz, 2), round(p.magnitude_db, 2), round(p.relative_db, 2))
            for i, p in enumerate(an.peaks, start=1)
        ]
        write_table(
            ws,
            row,
            ["Rank", "Frequency (Hz)", "Magnitude (dB)", "Relative to strongest (dB)"],
            peak_rows,
            formats=[None, "0.00", "0.00", "0.00"],
        )

        # Charts (anchored to the right of the tables).
        try:
            if ad is not None and ad.samples.size > 0:
                waveform_png = charts.plot_audio_waveform(
                    ad.samples, ad.sample_rate, temp / "waveform.png", config.audio_max_plotted_points
                )
                embed_image(ws, waveform_png, "F2", max_width_px=GRAPH_MAX_WIDTH_PX)
            spectrum_png = charts.plot_audio_spectrum(an, temp / "spectrum.png")
            embed_image(ws, spectrum_png, "F26", max_width_px=GRAPH_MAX_WIDTH_PX)
            spectrogram_png = charts.plot_audio_spectrogram(an, temp / "spectrogram.png")
            embed_image(ws, spectrogram_png, "F50", max_width_px=GRAPH_MAX_WIDTH_PX)
        except Exception:
            log.exception("Failed to generate one or more audio charts")
            raise


# --------------------------------------------------------------------------
# Temperature / Humidity sheets
# --------------------------------------------------------------------------
def _write_climate_sheet(ws, series: SeriesAnalysis, title: str, color: str, report: CollectionReportData, temp: Path, log) -> None:
    unit = series.unit
    set_column_widths(ws, {"A": 32, "B": 22, "C": 46, "D": 30})
    row = write_title(ws, 1, f"{title} Data", f"Session: {report.timestamp} - sensor: {report.sensor_description or 'unknown'}")

    all_times = [t for t, _ in series.accepted] + [r.timestamp for r in series.rejected]
    first_ts = min(all_times) if all_times else None
    last_ts = max(all_times) if all_times else None

    row = write_section(ws, row, "Summary", span=2)
    row = write_kv_table(
        ws,
        row,
        [
            ("Readings logged", series.total_readings, "0"),
            ("Accepted samples", len(series.accepted), "0"),
            ("Rejected samples (invalid or outlier)", series.rejected_count, "0"),
            ("  of which missing/invalid readings", series.missing_count, "0"),
            ("Sensor read errors during collection", report.sensor_read_errors, "0"),
            ("Max consecutive read failures", report.sensor_max_consecutive_failures, "0"),
            ("Sampling interval (s)", round(report.sensor_interval_s, 3), "0.000"),
            ("First reading", first_ts),
            ("Last reading", last_ts),
        ],
    )

    if series.stats is not None:
        s = series.stats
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
        row = note_cell(ws, row, 1, f"No valid {title.lower()} samples were available for analysis.", ERROR_FONT)
        row += 1

    # Rejected samples table
    row = write_section(ws, row, f"Rejected / Missing Samples ({series.rejected_count})", span=3)
    if series.rejected:
        rej_rows = [
            (r.timestamp, round(r.value, 3) if isinstance(r.value, (int, float)) else "-", r.reason)
            for r in series.rejected
        ]
        row = write_table(
            ws,
            row,
            ["Timestamp", f"Reading ({unit})", "Reason"],
            rej_rows,
            formats=[None, "0.000", None],
        )
    else:
        row = note_cell(ws, row, 1, "No readings were rejected.", NOTE_FONT)
        row += 1

    # Raw samples (accepted + rejected in chronological order)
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
        ["Timestamp", "Epoch (s)", f"Value ({unit})", "Status"],
        raw_rows,
        formats=[None, "0.00", None, None],
    )

    if series.accepted:
        try:
            graph = charts.plot_climate_series(
                series, temp / f"{title.lower()}.png", color=color, title=f"{title} vs time - {report.timestamp}"
            )
            embed_image(ws, graph, "F2", max_width_px=GRAPH_MAX_WIDTH_PX)
        except Exception:
            log.exception("Failed to generate %s chart", title.lower())
            raise
