"""Matplotlib chart generation for the Excel reports (headless, PNG output)."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402

from audio import AudioAnalysis  # noqa: E402
from climate import SeriesAnalysis  # noqa: E402
from image_analysis import ColorAnalysis  # noqa: E402

LOG = logging.getLogger(__name__)
_DPI = 110


def _save(fig, path: Path) -> Path:
    fig.savefig(path, format="png", bbox_inches="tight")
    plt.close(fig)
    return path


def plot_audio_waveform(samples: np.ndarray, sample_rate: int, path: Path, max_points: int = 20000) -> Path:
    samples = np.asarray(samples, dtype=np.float32)
    n = len(samples)
    max_points = max(200, int(max_points))
    fig, ax = plt.subplots(figsize=(10, 3.2))
    if n <= max_points:
        t = np.arange(n) / float(sample_rate)
        ax.plot(t, samples, color="#1f77b4", linewidth=0.7)
    else:
        buckets = max_points // 2
        edges = np.linspace(0, n, buckets + 1, dtype=int)
        t = (edges[:-1] + edges[1:]) / 2.0 / sample_rate
        mins = np.array([samples[a:b].min() if b > a else 0.0 for a, b in zip(edges[:-1], edges[1:])])
        maxs = np.array([samples[a:b].max() if b > a else 0.0 for a, b in zip(edges[:-1], edges[1:])])
        ax.fill_between(t, mins, maxs, color="#1f77b4", linewidth=0.0)
    ax.set_title("Audio waveform (amplitude envelope)")
    ax.set_xlabel("Time (s)")
    ax.set_ylabel("Amplitude")
    ax.set_xlim(0, n / float(sample_rate) if n else 1.0)
    ax.grid(True, alpha=0.3)
    return _save(fig, path)


def plot_audio_spectrum(analysis: AudioAnalysis, path: Path) -> Path:
    freqs = analysis.spectrum_freqs
    db = analysis.spectrum_db
    nyq = analysis.sample_rate / 2.0
    f_max = float(min(20000.0, nyq))
    mask = (freqs >= 0.0) & (freqs <= f_max)
    fig, ax = plt.subplots(figsize=(10, 3.6))
    ax.plot(freqs[mask], db[mask], color="#2c7fb8", linewidth=1.0)
    ax.set_xlim(0, f_max)
    finite = db[mask]
    if finite.size:
        lo = float(np.percentile(finite, 1.0)) - 5.0
        hi = float(np.max(finite)) + 6.0
        ax.set_ylim(max(lo, hi - 120.0), hi)
    ax.set_title("Frequency spectrum (Welch-averaged magnitude)")
    ax.set_xlabel("Frequency (Hz)")
    ax.set_ylabel("Magnitude (dB)")
    ax.grid(True, alpha=0.3)
    # Annotate top peaks.
    top = sorted(analysis.peaks, key=lambda p: p.magnitude_db, reverse=True)[:6]
    used_x: list[float] = []
    for idx, peak in enumerate(top):
        y = peak.magnitude_db
        x = peak.frequency_hz
        # Stagger labels vertically so close peaks remain readable.
        y_text = y + 3.0 + 4.0 * (idx % 3)
        ax.annotate(
            f"{x:.0f} Hz",
            xy=(x, y),
            xytext=(x, y_text),
            fontsize=8,
            ha="center",
            color="#b2182b",
            arrowprops={"arrowstyle": "-", "color": "#b2182b", "linewidth": 0.7},
        )
        used_x.append(x)
    return _save(fig, path)


def plot_audio_spectrogram(analysis: AudioAnalysis, path: Path, max_freq_hz: float = 12000.0) -> Path:
    times = analysis.spectrogram_times
    freqs = analysis.spectrogram_freqs
    db = analysis.spectrogram_db
    if db.size == 0 or times.size == 0:
        fig, ax = plt.subplots(figsize=(10, 2.5))
        ax.text(0.5, 0.5, "No spectrogram data", ha="center", va="center")
        ax.axis("off")
        return _save(fig, path)
    hi = float(min(max_freq_hz, freqs[-1]))
    fmask = freqs <= hi
    f_plot = freqs[fmask]
    db_plot = db[fmask, :]
    vmax = float(np.percentile(db_plot, 99.9))
    vmin = vmax - 80.0
    fig, ax = plt.subplots(figsize=(10, 3.8))
    mesh = ax.pcolormesh(times, f_plot, db_plot, shading="auto", cmap="magma", vmin=vmin, vmax=vmax)
    cbar = fig.colorbar(mesh, ax=ax, pad=0.01)
    cbar.set_label("Magnitude (dB)")
    ax.set_title("Spectrogram (frequency vs time)")
    ax.set_xlabel("Time (s)")
    ax.set_ylabel("Frequency (Hz)")
    if times.size > 1:
        ax.set_xlim(float(times[0]), float(times[-1]))
    return _save(fig, path)


def plot_climate_series(
    series: SeriesAnalysis,
    path: Path,
    color: str = "#d62728",
    title: Optional[str] = None,
) -> Path:
    fig, ax = plt.subplots(figsize=(10, 3.6))
    title = title or f"{series.label} vs time"
    if not series.accepted:
        ax.text(0.5, 0.5, "No valid data", ha="center", va="center", transform=ax.transAxes, fontsize=12)
        ax.set_title(title)
        ax.grid(True, alpha=0.3)
        return _save(fig, path)

    times = [t for t, _ in series.accepted]
    values = np.array([v for _, v in series.accepted], dtype=float)
    markersize = 3.0 if len(values) > 20 else 5.0
    ax.plot(times, values, color=color, linewidth=1.4, marker="o", markersize=markersize, label=f"{series.label} (accepted)")

    lo = float(values.min())
    hi = float(values.max())
    span = max(hi - lo, 1e-6)
    pad = max(span * 0.15, 0.5 if series.unit == "°C" else 1.0)
    y_lo, y_hi = lo - pad, hi + pad
    ax.set_ylim(y_lo, y_hi)

    # Plot rejected finite samples only when they fall near the displayed range.
    import math

    plot_t, plot_v = [], []
    for rej in series.rejected:
        if rej.value is not None and math.isfinite(rej.value) and y_lo <= rej.value <= y_hi:
            plot_t.append(rej.timestamp)
            plot_v.append(rej.value)
    if plot_t:
        ax.scatter(plot_t, plot_v, color="black", marker="x", s=36, zorder=5, label=f"Rejected samples shown ({len(plot_t)})")

    ax.set_title(title)
    ax.set_xlabel("Time")
    ax.set_ylabel(f"{series.label} ({series.unit})")
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M:%S"))
    fig.autofmt_xdate(rotation=0, ha="center")
    ax.grid(True, alpha=0.3)
    ax.legend(loc="best", fontsize=8)
    return _save(fig, path)


def plot_rgb_histogram(analysis: ColorAnalysis, path: Path) -> Path:
    bins = analysis.histogram_bin_count
    total = max(1, analysis.roi_width * analysis.roi_height)
    edges = np.array(analysis.histogram_edges, dtype=float)
    centers = (edges[:-1] + edges[1:]) / 2.0
    width = (edges[1] - edges[0]) * 0.27
    fig, ax = plt.subplots(figsize=(10, 3.6))
    for counts, color, label, offset in (
        (analysis.hist_r, "#e41a1c", "Red", -width),
        (analysis.hist_g, "#4daf4a", "Green", 0.0),
        (analysis.hist_b, "#377eb8", "Blue", width),
    ):
        pct = np.array(counts, dtype=float) / total * 100.0
        ax.bar(centers + offset, pct, width=width, color=color, label=label, alpha=0.9)
    ax.set_title("Color spectrum: RGB channel distribution inside ROI")
    ax.set_xlabel("Channel intensity (0-255)")
    ax.set_ylabel("Share of ROI pixels (%)")
    ax.set_xlim(0, 255)
    ax.grid(True, axis="y", alpha=0.3)
    ax.legend(loc="upper right", fontsize=8)
    return _save(fig, path)
