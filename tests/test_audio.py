from __future__ import annotations

import math
import shutil
import threading
import time
import wave

import numpy as np
import pytest

from audio import (
    AudioError,
    AudioRecorder,
    analyze_audio,
    convert_wav_to_mp3,
    write_wav,
)


def _tone_signal(sr: int = 16000, seconds: float = 2.0) -> np.ndarray:
    t = np.arange(int(sr * seconds)) / sr
    sig = 0.5 * np.sin(2 * math.pi * 440.0 * t) + 0.25 * np.sin(2 * math.pi * 1200.0 * t)
    return (sig + 0.002 * np.random.default_rng(1).standard_normal(len(t))).astype(np.float32)


def test_analyze_audio_detects_tones_and_stats(cfg):
    sr = 16000
    sig = _tone_signal(sr, 2.0)
    a = analyze_audio(sig, sr, cfg)
    assert a.n_samples == len(sig)
    assert a.duration_s == pytest.approx(2.0, abs=1e-6)
    assert a.dominant_frequency_hz == pytest.approx(440.0, abs=8.0)
    freqs = [p.frequency_hz for p in a.peaks]
    assert any(abs(f - 440.0) < 10.0 for f in freqs)
    assert any(abs(f - 1200.0) < 15.0 for f in freqs)
    # Peak of 0.5 + 0.25 could reach ~0.75
    assert 0.6 < a.peak_amplitude < 0.85
    assert a.rms_dbfs < 0 and a.peak_dbfs > a.rms_dbfs
    assert a.crest_factor_db > 0
    assert a.centroid_hz > 440.0
    assert a.rolloff85_hz >= 440.0
    assert len(a.band_energies) == 5
    assert sum(pct for *_, pct in a.band_energies) == pytest.approx(100.0, abs=0.5)
    # 440 Hz dominates the bass band, 1200 Hz the mid band
    bands = {name: pct for name, _lo, _hi, pct in a.band_energies}
    assert bands["Bass (< 250 Hz)"] < 5.0
    assert bands["Low-mid (250-500 Hz)"] > 50.0
    assert bands["Mid (500 Hz-2 kHz)"] > 10.0
    # Spectrogram present, 2-D (freq x time)
    assert a.spectrogram_db.ndim == 2
    assert a.spectrogram_db.shape[1] == len(a.spectrogram_times)
    assert a.spectrogram_db.shape[0] == len(a.spectrogram_freqs)
    assert a.spectrogram_db.size > 0


def test_analyze_audio_peak_threshold_filters_noise_floor(cfg):
    rng = np.random.default_rng(7)
    noise = (0.01 * rng.standard_normal(16000)).astype(np.float32)
    noise[100] += 0.9  # make the strongest peak ~ -1.5 dB above noise
    a = analyze_audio(noise, 16000, cfg)
    assert 1 <= len(a.peaks) <= cfg.audio_top_peaks
    for peak in a.peaks:
        assert peak.relative_db >= cfg.audio_peak_min_relative_db


def test_analyze_audio_handles_silence_and_short_signals(cfg):
    silence = np.zeros(2000, dtype=np.float32)
    a = analyze_audio(silence, 16000, cfg)
    assert a.n_samples == 2000
    assert a.rms == 0.0
    assert a.silence_fraction == pytest.approx(1.0)
    assert a.peaks == []
    assert a.dominant_frequency_hz == 0.0
    assert a.spectrogram_db.size > 0

    short = (0.1 * np.ones(100, dtype=np.float32))
    a2 = analyze_audio(short, 16000, cfg)
    assert a2.n_samples == 100
    assert a2.duration_s == pytest.approx(100 / 16000)


def test_analyze_audio_empty_raises(cfg):
    with pytest.raises(ValueError):
        analyze_audio(np.zeros(0, dtype=np.float32), 16000, cfg)


def test_simulated_recorder_produces_audio(cfg):
    cfg.sim_time_scale = 0.02
    stop = threading.Event()
    timer = threading.Timer(0.06, stop.set)
    timer.start()
    try:
        data = AudioRecorder(cfg, force_sim=True).record_until(stop)
    finally:
        timer.cancel()
    assert data.sample_rate == cfg.audio_sample_rate
    assert data.channels == 1
    assert data.device == "simulated microphone"
    assert data.samples.size > 1000
    assert data.duration_s > 0.05
    assert float(np.max(np.abs(data.samples))) <= 1.0
    assert data.end_time >= data.start_time


def test_wav_and_mp3_export(tmp_path, cfg):
    sr = 16000
    samples = _tone_signal(sr, 0.5)
    wav = tmp_path / "tone.wav"
    write_wav(wav, samples, sr)
    assert wav.exists() and wav.stat().st_size > 44
    with wave.open(str(wav), "rb") as wf:
        assert wf.getnchannels() == 1
        assert wf.getsampwidth() == 2
        assert wf.getframerate() == sr
        assert wf.getnframes() == len(samples)

    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg not installed")
    mp3 = tmp_path / "tone.mp3"
    convert_wav_to_mp3(wav, mp3, cfg)
    assert mp3.exists() and mp3.stat().st_size > 100


def test_missing_ffmpeg_raises_audio_error(tmp_path, cfg):
    wav = tmp_path / "tone.wav"
    write_wav(wav, np.zeros(4000, dtype=np.float32), 16000)
    cfg.ffmpeg_binary = "definitely-not-a-real-ffmpeg-binary"
    with pytest.raises(AudioError):
        convert_wav_to_mp3(wav, tmp_path / "out.mp3", cfg)
