"""Audio capture (USB microphone) and analysis.

``AudioRecorder`` records blocks until a stop event is set.  Real capture uses
``sounddevice`` (PortAudio); in simulation mode a synthetic multi-tone signal
is generated instead.  ``analyze_audio`` computes level statistics, an averaged
frequency spectrum, spectral peaks and a spectrogram for the Excel report.
"""

from __future__ import annotations

import logging
import math
import subprocess
import threading
import time
import wave
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Optional

import numpy as np

from hardware import _is_raspberry_pi

LOG = logging.getLogger(__name__)
_EPS = 1e-12


class AudioError(RuntimeError):
    """Raised when audio cannot be captured or exported."""


@dataclass
class AudioData:
    start_time: datetime
    end_time: datetime
    sample_rate: int
    channels: int
    samples: np.ndarray  # mono float32 in [-1, 1]
    device: str
    overflow_count: int = 0
    warnings: list[str] = field(default_factory=list)

    @property
    def duration_s(self) -> float:
        return len(self.samples) / float(self.sample_rate) if self.sample_rate else 0.0

    @property
    def wall_duration_s(self) -> float:
        return (self.end_time - self.start_time).total_seconds()


# --------------------------------------------------------------------------
# Recording
# --------------------------------------------------------------------------
class AudioRecorder:
    """Records audio from a USB microphone (or a simulated one)."""

    def __init__(self, config, logger: Optional[logging.Logger] = None, force_sim: Optional[bool] = None):
        self._cfg = config
        self._log = logger or LOG
        mode = str(config.hardware_mode).lower()
        if force_sim is not None:
            self._sim = force_sim
        elif mode == "sim":
            self._sim = True
        elif mode == "real":
            self._sim = False
        else:
            self._sim = not _is_raspberry_pi()

    def record_until(self, stop_event: threading.Event) -> AudioData:
        if self._sim:
            return self._record_simulated(stop_event)
        return self._record_sounddevice(stop_event)

    # -- real hardware -----------------------------------------------------
    def _record_sounddevice(self, stop_event: threading.Event) -> AudioData:
        try:
            import sounddevice as sd  # type: ignore
        except Exception as exc:
            raise AudioError("sounddevice is not available (install: uv pip install sounddevice)") from exc

        cfg = self._cfg
        sr = int(cfg.audio_sample_rate)
        channels = int(cfg.audio_channels)
        blocksize = max(1, int(round(sr * cfg.audio_chunk_seconds)))
        chunks: list[np.ndarray] = []
        warnings: list[str] = []
        overflows = 0
        device_text = "system default input"
        start = datetime.now()

        try:
            if cfg.audio_device is None:
                info = sd.query_devices(kind="input")
                device_text = f"{info.get('name', 'input device')} (default)"
            else:
                info = sd.query_devices(cfg.audio_device)
                device_text = f"{info.get('name', str(cfg.audio_device))} (index {cfg.audio_device})"
            self._log.info("Opening microphone: %s, %d Hz, %d ch", device_text, sr, channels)
            with sd.InputStream(
                samplerate=sr,
                channels=channels,
                dtype="int16",
                blocksize=blocksize,
                device=cfg.audio_device,
            ) as stream:
                start = datetime.now()
                while not stop_event.is_set():
                    data, overflowed = stream.read(blocksize)
                    if overflowed:
                        overflows += 1
                        if overflows <= 3 or overflows % 50 == 0:
                            msg = f"Audio input overflow (#{overflows}); samples may have been dropped"
                            self._log.warning(msg)
                            warnings.append(msg)
                    arr = np.asarray(data, dtype=np.float32)
                    if arr.ndim > 1:
                        arr = arr.mean(axis=1)
                    chunks.append(arr / 32768.0)
                end = datetime.now()
        except Exception as exc:
            raise AudioError(f"Microphone capture failed: {exc}") from exc

        samples = np.concatenate(chunks).astype(np.float32) if chunks else np.zeros(0, dtype=np.float32)
        self._log.info(
            "Audio capture finished: %.2f s of audio, %d sample(s), %d overflow(s)",
            len(samples) / sr, len(samples), overflows,
        )
        return AudioData(
            start_time=start,
            end_time=end,
            sample_rate=sr,
            channels=channels,
            samples=samples,
            device=device_text,
            overflow_count=overflows,
            warnings=warnings,
        )

    # -- simulation --------------------------------------------------------
    def _record_simulated(self, stop_event: threading.Event) -> AudioData:
        cfg = self._cfg
        sr = int(cfg.audio_sample_rate)
        chunk_s = float(cfg.audio_chunk_seconds)
        chunk_n = max(1, int(round(sr * chunk_s)))
        scale = max(0.0, float(cfg.sim_time_scale))
        rng = np.random.default_rng(2026)
        phase0 = rng.uniform(0, 2 * math.pi, size=4)
        chunks: list[np.ndarray] = []
        audio_pos = 0
        start = datetime.now()
        self._log.info("Recording simulated audio (%.0f Hz, %.1f s blocks)", sr, chunk_s)
        while not stop_event.is_set():
            n0 = audio_pos
            t = (np.arange(chunk_n, dtype=np.float64) + n0) / sr
            # Distinct tones + slow tremolo + faint noise so the spectrum has clear peaks.
            env = 0.75 + 0.25 * np.sin(2 * math.pi * 0.4 * t)
            sig = env * (
                0.28 * np.sin(2 * math.pi * 440.0 * t + phase0[0])
                + 0.14 * np.sin(2 * math.pi * 1000.0 * t + phase0[1])
                + 0.08 * np.sin(2 * math.pi * 2500.0 * t + phase0[2])
                + 0.04 * np.sin(2 * math.pi * 6300.0 * t + phase0[3])
            )
            sig += 0.008 * rng.standard_normal(chunk_n)
            chunks.append(np.clip(sig, -0.99, 0.99).astype(np.float32))
            audio_pos += chunk_n
            if stop_event.wait(chunk_s * scale):
                break
        end = datetime.now()
        samples = np.concatenate(chunks).astype(np.float32) if chunks else np.zeros(0, dtype=np.float32)
        self._log.info("Simulated audio capture finished: %.2f s of audio", len(samples) / sr)
        return AudioData(
            start_time=start,
            end_time=end,
            sample_rate=sr,
            channels=1,
            samples=samples,
            device="simulated microphone",
        )


# --------------------------------------------------------------------------
# WAV / MP3 export
# --------------------------------------------------------------------------
def write_wav(path: Path, samples: np.ndarray, sample_rate: int) -> None:
    """Write mono float samples to a 16-bit PCM WAV file."""
    clipped = np.clip(samples, -1.0, 1.0)
    pcm = (clipped * 32767.0).astype("<i2")
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(int(sample_rate))
        wf.writeframes(pcm.tobytes())


def convert_wav_to_mp3(wav_path: Path, mp3_path: Path, config, logger: Optional[logging.Logger] = None) -> None:
    """Convert WAV to MP3 with ffmpeg; raises AudioError on failure."""
    log = logger or LOG
    cmd = [
        str(config.ffmpeg_binary),
        "-y",
        "-loglevel", "error",
        "-i", str(wav_path),
        "-codec:a", "libmp3lame",
        "-b:a", f"{int(config.mp3_bitrate_kbps)}k",
        str(mp3_path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600, check=False)
    except FileNotFoundError as exc:
        raise AudioError(f"ffmpeg not found ({config.ffmpeg_binary!r}); install ffmpeg to write MP3 files") from exc
    except subprocess.TimeoutExpired as exc:
        raise AudioError("ffmpeg timed out while converting audio to MP3") from exc
    except Exception as exc:
        raise AudioError(f"ffmpeg could not be started: {exc}") from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise AudioError(f"ffmpeg failed (exit {proc.returncode}): {detail[-1] if detail else 'unknown error'}")
    if not mp3_path.exists() or mp3_path.stat().st_size == 0:
        raise AudioError("ffmpeg reported success but no MP3 file was produced")
    log.info("Wrote MP3: %s (%.1f KB)", mp3_path.name, mp3_path.stat().st_size / 1024.0)


# --------------------------------------------------------------------------
# Analysis
# --------------------------------------------------------------------------
@dataclass
class SpectralPeak:
    frequency_hz: float
    magnitude_db: float
    relative_db: float


@dataclass
class AudioAnalysis:
    sample_rate: int
    n_samples: int
    duration_s: float
    peak_amplitude: float
    peak_dbfs: float
    rms: float
    rms_dbfs: float
    crest_factor_db: float
    dc_offset: float
    zero_crossing_rate: float
    silence_fraction: float
    spectrum_freqs: np.ndarray
    spectrum_db: np.ndarray
    dominant_frequency_hz: float
    dominant_magnitude_db: float
    centroid_hz: float
    bandwidth_hz: float
    rolloff85_hz: float
    flatness: float
    peaks: list[SpectralPeak]
    band_energies: list[tuple[str, float, float, float]]  # name, low_hz, high_hz, percent
    spectrogram_times: np.ndarray
    spectrogram_freqs: np.ndarray
    spectrogram_db: np.ndarray  # shape (freq, time)
    spectrogram_truncated_s: float


def _to_db(values):
    return 20.0 * np.log10(np.maximum(values, _EPS))


def _next_pow2(n: int) -> int:
    return 1 << max(0, (int(n) - 1).bit_length())


def _iter_frames(samples: np.ndarray, nperseg: int, hop: int, max_frames: int):
    """Yield batches of windowed frames (frames, nperseg) for FFT processing."""
    n = len(samples)
    if n < nperseg:
        padded = np.zeros(nperseg, dtype=np.float32)
        padded[:n] = samples
        yield padded[np.newaxis, :]
        return
    total_frames = 1 + (n - nperseg) // hop
    frame_starts = np.arange(total_frames) * hop
    # Bound work for very long recordings while still averaging across the whole file.
    if total_frames > max_frames:
        frame_starts = frame_starts[np.linspace(0, total_frames - 1, max_frames).astype(int)]
    batch = 256
    window = np.hanning(nperseg).astype(np.float32)
    for i in range(0, len(frame_starts), batch):
        starts = frame_starts[i:i + batch]
        idx = starts[:, None] + np.arange(nperseg)[None, :]
        yield samples[idx] * window[None, :]


def _averaged_spectrum(samples: np.ndarray, sr: int, max_frames: int = 2048) -> tuple[np.ndarray, np.ndarray]:
    """Welch-style averaged magnitude spectrum; amplitude is normalized to a sine."""
    n = len(samples)
    nperseg = 4096 if n >= 4096 else max(64, _next_pow2(n))
    hop = nperseg // 2
    window = np.hanning(nperseg).astype(np.float32)
    scale = 2.0 / float(np.sum(window))
    acc = None
    count = 0
    for frames in _iter_frames(samples, nperseg, hop, max_frames):
        spec = np.abs(np.fft.rfft(frames, axis=1)) * scale
        part = spec.sum(axis=0, dtype=np.float64)
        acc = part if acc is None else acc + part
        count += frames.shape[0]
    if acc is None or count == 0:
        freqs = np.fft.rfftfreq(nperseg, 1.0 / sr)
        return freqs, np.zeros_like(freqs)
    mag = acc / count
    freqs = np.fft.rfftfreq(nperseg, 1.0 / sr)
    return freqs, mag


def _interpolated_peak(freqs: np.ndarray, mag: np.ndarray, idx: int) -> float:
    """Parabolic interpolation around a spectral peak for sub-bin frequency."""
    if idx <= 0 or idx >= len(mag) - 1:
        return float(freqs[idx])
    a, b, c = np.log(mag[idx - 1] + _EPS), np.log(mag[idx] + _EPS), np.log(mag[idx + 1] + _EPS)
    denom = a - 2 * b + c
    if abs(denom) < 1e-12:
        return float(freqs[idx])
    delta = 0.5 * (a - c) / denom
    delta = float(np.clip(delta, -0.5, 0.5))
    step = float(freqs[1] - freqs[0])
    return float(freqs[idx] + delta * step)


def _find_peaks(
    freqs: np.ndarray, mag: np.ndarray, sr: int, n_peaks: int, min_relative_db: float = -40.0
) -> tuple[list[SpectralPeak], np.ndarray]:
    nyq = sr / 2.0
    lo = 20.0
    hi = min(20000.0, nyq)
    valid = (freqs >= lo) & (freqs <= hi)
    idx_valid = np.flatnonzero(valid)
    if len(idx_valid) == 0:
        return [], np.array([])
    local = []
    for i in idx_valid:
        if i > 0 and i < len(mag) - 1 and mag[i] >= mag[i - 1] and mag[i] >= mag[i + 1]:
            local.append(i)
    if not local:
        local = [int(idx_valid[np.argmax(mag[idx_valid])])]
    local.sort(key=lambda i: mag[i], reverse=True)
    min_sep_hz = max(25.0, 2.5 * float(freqs[1] - freqs[0]))
    chosen: list[int] = []
    for i in local:
        f = _interpolated_peak(freqs, mag, i)
        if all(abs(f - _interpolated_peak(freqs, mag, j)) >= min_sep_hz for j in chosen):
            chosen.append(i)
        if len(chosen) >= n_peaks:
            break
    peak_db = float(_to_db(float(mag[local[0]])))
    if peak_db <= -150.0:  # digital silence / no meaningful spectrum
        return [], np.array([])
    peaks = [
        SpectralPeak(
            frequency_hz=_interpolated_peak(freqs, mag, i),
            magnitude_db=float(_to_db(float(mag[i]))),
            relative_db=float(_to_db(float(mag[i])) - peak_db),
        )
        for i in chosen
        if float(_to_db(float(mag[i])) - peak_db) >= float(min_relative_db)
    ]
    peaks.sort(key=lambda p: p.magnitude_db, reverse=True)
    return peaks, freqs[valid]


def _compute_spectrogram(samples: np.ndarray, sr: int, max_seconds: float) -> tuple[np.ndarray, np.ndarray, np.ndarray, float]:
    max_samples = int(max_seconds * sr)
    truncated = 0.0
    if len(samples) > max_samples:
        truncated = (len(samples) - max_samples) / sr
        samples = samples[:max_samples]
    n = len(samples)
    nperseg = 1024 if n >= 1024 else max(64, _next_pow2(n))
    hop = max(nperseg // 4, 1)
    max_cols = 2000
    if n > nperseg:
        total = 1 + (n - nperseg) // hop
        if total > max_cols:
            hop = max(hop, (n - nperseg) // (max_cols - 1))
    window = np.hanning(nperseg).astype(np.float32)
    scale = 2.0 / float(np.sum(window))
    frames = []
    if n < nperseg:
        padded = np.zeros(nperseg, dtype=np.float32)
        padded[:n] = samples
        frames.append(padded[np.newaxis, :])
        times = np.array([0.0])
    else:
        starts = np.arange(0, n - nperseg + 1, hop)
        times = (starts + nperseg / 2.0) / sr
        for i in range(0, len(starts), 256):
            s = starts[i:i + 256]
            idx = s[:, None] + np.arange(nperseg)[None, :]
            frames.append(samples[idx] * window[None, :])
    freqs = np.fft.rfftfreq(nperseg, 1.0 / sr)
    cols = []
    for batch in frames:
        mag = np.abs(np.fft.rfft(batch, axis=1)) * scale
        cols.append(mag.T)
    spec = np.concatenate(cols, axis=1)
    db = _to_db(spec.astype(np.float64))
    return times, freqs, db, truncated


def analyze_audio(samples: np.ndarray, sample_rate: int, config, logger: Optional[logging.Logger] = None) -> AudioAnalysis:
    """Analyze mono float audio samples. Raises ValueError if there are no samples."""
    log = logger or LOG
    samples = np.asarray(samples, dtype=np.float32).reshape(-1)
    n = len(samples)
    if n == 0:
        raise ValueError("no audio samples to analyze")
    sr = int(sample_rate)
    duration = n / float(sr)

    peak = float(np.max(np.abs(samples)))
    rms = float(np.sqrt(np.mean(np.square(samples, dtype=np.float64))))
    peak_dbfs = float(_to_db(peak))
    rms_dbfs = float(_to_db(rms))
    crest_db = peak_dbfs - rms_dbfs
    dc = float(np.mean(samples, dtype=np.float64))
    zc = float(np.count_nonzero(np.diff(np.signbit(samples)))) / duration
    # Fraction of 20 ms blocks quieter than -60 dBFS.
    block = max(1, int(0.02 * sr))
    usable = (n // block) * block
    if usable >= block:
        blocks = samples[:usable].reshape(-1, block)
        block_rms = np.sqrt(np.mean(np.square(blocks, dtype=np.float64), axis=1))
        silence_fraction = float(np.mean(block_rms < 1e-3))
    else:
        silence_fraction = 1.0 if rms < 1e-3 else 0.0

    freqs, mag = _averaged_spectrum(samples, sr)
    spectrum_db = _to_db(mag)
    nyq = sr / 2.0
    hi = min(20000.0, nyq)
    band = (freqs >= 20.0) & (freqs <= hi)
    if not np.any(band):
        band = freqs > 0
    f_b, m_b = freqs[band], mag[band]
    total_m = float(np.sum(m_b))
    if total_m > 0:
        centroid = float(np.sum(f_b * m_b) / total_m)
        bandwidth = float(np.sqrt(np.sum(((f_b - centroid) ** 2) * m_b) / total_m))
        power = np.square(m_b)
        cum = np.cumsum(power)
        rolloff = float(f_b[min(len(f_b) - 1, int(np.searchsorted(cum, 0.85 * cum[-1])))])
        arithmetic = float(np.mean(power))
        geometric = float(np.exp(np.mean(np.log(np.maximum(power, _EPS)))))
        flatness = float(geometric / max(arithmetic, _EPS))
    else:
        centroid = bandwidth = rolloff = flatness = 0.0

    peaks, _ = _find_peaks(freqs, mag, sr, config.audio_top_peaks, config.audio_peak_min_relative_db)
    dominant_freq = peaks[0].frequency_hz if peaks else 0.0
    dominant_db = peaks[0].magnitude_db if peaks else float(_to_db(0.0))

    freq_power = np.square(mag)
    total_band_power = float(np.sum(freq_power[(freqs >= 20.0) & (freqs <= nyq)])) or _EPS
    band_defs = [
        ("Bass (< 250 Hz)", 0.0, 250.0),
        ("Low-mid (250-500 Hz)", 250.0, 500.0),
        ("Mid (500 Hz-2 kHz)", 500.0, 2000.0),
        ("High-mid (2-6 kHz)", 2000.0, 6000.0),
        ("High (> 6 kHz)", 6000.0, nyq + 1.0),
    ]
    band_energies = []
    for name, lo_hz, hi_hz in band_defs:
        sel = (freqs >= lo_hz) & (freqs < hi_hz)
        band_energies.append((name, lo_hz, min(hi_hz, nyq), 100.0 * float(np.sum(freq_power[sel])) / total_band_power))

    log.info("Analyzing audio: %.2f s, %d samples, %d Hz", duration, n, sr)
    spec_t, spec_f, spec_db, truncated = _compute_spectrogram(samples, sr, config.audio_spectrogram_max_seconds)
    return AudioAnalysis(
        sample_rate=sr,
        n_samples=n,
        duration_s=duration,
        peak_amplitude=peak,
        peak_dbfs=peak_dbfs,
        rms=rms,
        rms_dbfs=rms_dbfs,
        crest_factor_db=float(crest_db),
        dc_offset=dc,
        zero_crossing_rate=zc,
        silence_fraction=silence_fraction,
        spectrum_freqs=freqs,
        spectrum_db=spectrum_db,
        dominant_frequency_hz=float(dominant_freq),
        dominant_magnitude_db=float(dominant_db),
        centroid_hz=centroid,
        bandwidth_hz=bandwidth,
        rolloff85_hz=rolloff,
        flatness=flatness,
        peaks=peaks,
        band_energies=band_energies,
        spectrogram_times=spec_t,
        spectrogram_freqs=spec_f,
        spectrogram_db=spec_db,
        spectrogram_truncated_s=truncated,
    )
