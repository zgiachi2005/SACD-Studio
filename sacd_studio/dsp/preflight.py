"""Batch Loudness, 4x True-Peak, DC Offset, Clipping & Format Mismatch Pre-Flight Checker."""

import math
import os
import wave
from dataclasses import dataclass, field
from typing import Iterable, List, Optional

import numpy as np

from sacd_studio.dsp.dsd_to_cd import measure_true_peak_dbfs
from sacd_studio.dsp.loudness import compute_dr_details_from_pcm, scan_audio_loudness


@dataclass
class TrackPreflightResult:
    title: str
    path: str
    sample_rate: int = 0
    channels: int = 0
    true_peak_dbfs: float = -120.0
    sample_peak_dbfs: float = -120.0
    integrated_lufs: Optional[float] = None
    dc_offset: float = 0.0
    clipped_samples: int = 0
    dr_score: float = 0.0
    warnings: List[str] = field(default_factory=list)


@dataclass
class AlbumPreflightReport:
    results: List[TrackPreflightResult] = field(default_factory=list)
    album_warnings: List[str] = field(default_factory=list)
    passed: bool = True

    @property
    def warning_count(self) -> int:
        return len(self.album_warnings) + sum(len(r.warnings) for r in self.results)


def _read_pcm_preview_f64(path: str, max_sec: float = 45.0) -> Optional[tuple]:
    """Read float64 PCM `(samples, sr)` cleanly from WAV or via FFmpeg for pre-flight stats."""
    ext = os.path.splitext(path)[1].lower()
    if ext == ".wav":
        try:
            with wave.open(path, "rb") as wf:
                sr = wf.getframerate()
                ch = wf.getnchannels()
                sw = wf.getsampwidth()
                n_read = min(wf.getnframes(), int(round(max_sec * sr)))
                raw = wf.readframes(n_read)
                if sw == 2:
                    arr = np.frombuffer(raw, dtype="<i2").astype(np.float64) / 32768.0
                elif sw == 4:
                    arr = np.frombuffer(raw, dtype="<i4").astype(np.float64) / 2147483648.0
                else:
                    return None
                nf = len(arr) // ch
                return arr[: nf * ch].reshape(nf, ch), sr
        except Exception:
            return None

    if ext in (".dsf", ".dff", ".wv"):
        return None

    from sacd_studio.dsp.analyzer import _decode_pcm_slice

    try:
        arr = _decode_pcm_slice(path, sample_rate=44100, max_sec=max_sec)
        if arr is not None and arr.size > 0:
            return arr.astype(np.float64), 44100
    except Exception:
        return None
    return None


def analyze_pcm_preflight_array(
    samples: np.ndarray,
    sample_rate: int,
    title: str = "",
    path: str = "",
    tp_warn_dbfs: float = 0.0,
    dc_warn_threshold: float = 0.005,
) -> TrackPreflightResult:
    """Compute True Peak, Sample Peak, DC offset, clipped sample count, and DR14 on a PCM array."""
    arr = np.asarray(samples, dtype=np.float64)
    if arr.ndim == 1:
        arr = arr[:, None]
    ch = arr.shape[1] if arr.ndim == 2 else 1
    res = TrackPreflightResult(title=title or os.path.basename(path), path=path, sample_rate=int(sample_rate), channels=int(ch))
    if arr.size == 0:
        res.warnings.append("Empty audio stream.")
        return res

    abs_arr = np.abs(arr)
    sp = float(np.max(abs_arr))
    res.sample_peak_dbfs = round(20.0 * math.log10(max(sp, 1e-12)), 2) if sp > 1e-12 else -120.0
    res.true_peak_dbfs = round(measure_true_peak_dbfs(arr), 2)
    res.dc_offset = round(float(np.max(np.abs(np.mean(arr, axis=0)))), 6)
    res.clipped_samples = int(np.sum(abs_arr >= 0.999))
    dr_info = compute_dr_details_from_pcm(arr.astype(np.float32), sample_rate=int(sample_rate))
    res.dr_score = float(dr_info.get("dr_score", 0.0) or 0.0)

    if res.true_peak_dbfs > tp_warn_dbfs:
        res.warnings.append(f"Inter-sample True Peak exceeds {tp_warn_dbfs:+.1f} dBTP ({res.true_peak_dbfs:+.2f} dBTP).")
    if res.clipped_samples > 0:
        res.warnings.append(f"Detected {res.clipped_samples:,} hard-clipped sample(s) (>= -0.01 dBFS).")
    if res.dc_offset > dc_warn_threshold:
        res.warnings.append(f"Elevated DC offset ({res.dc_offset:.4f}) — consider enabling DC Block.")
    if res.sample_peak_dbfs > -1.0:
        res.warnings.append("Hot master (> -1.0 dBFS): keep -6 dB (PCM SACD Ref) headroom to avoid SDM overload.")
    return res


def run_tracks_preflight(
    tracks: Iterable,
    progress_cb=None,
    cancel_event=None,
    tp_warn_dbfs: float = 0.0,
    dc_warn_threshold: float = 0.005,
    scan_lufs: bool = True,
) -> AlbumPreflightReport:
    """Run a fast pre-build check across queued DsdTrack/TrackEntry items."""
    items = list(tracks)
    report = AlbumPreflightReport()
    total = max(1, len(items))
    rates = set()
    chs = set()

    for i, item in enumerate(items):
        if cancel_event is not None and cancel_event.is_set():
            break
        src_path = str(getattr(item, "source_path", "") or getattr(item, "path", "") or "")
        title = str(getattr(item, "title", "") or os.path.basename(src_path))
        sr = int(getattr(item, "sample_rate", 0) or 0)
        ch = int(getattr(item, "channels", 0) or 0)
        if progress_cb:
            progress_cb(i, total, f"Pre-flight checking {title}...")

        if sr > 0:
            rates.add(sr)
        if ch > 0:
            chs.add(ch)

        pcm_data = _read_pcm_preview_f64(src_path) if src_path and os.path.isfile(src_path) else None
        if pcm_data is not None:
            arr, eff_sr = pcm_data
            tr = analyze_pcm_preflight_array(
                arr,
                sample_rate=eff_sr,
                title=title,
                path=src_path,
                tp_warn_dbfs=tp_warn_dbfs,
                dc_warn_threshold=dc_warn_threshold,
            )
            tr.sample_rate = sr or eff_sr
            if scan_lufs:
                li = scan_audio_loudness(src_path)
                if li is not None:
                    tr.integrated_lufs = li.integrated_lufs
        else:
            tr = TrackPreflightResult(title=title, path=src_path, sample_rate=sr, channels=ch)
            if sr and sr in (2822400, 5644800, 11289600, 22579200):
                tr.warnings = []  # Native DSD stream — no PCM clipping check needed
        report.results.append(tr)

    if len(rates) > 1:
        report.album_warnings.append(f"Mixed sample rates across tracks: {sorted(rates)} Hz (resampling will be applied).")
    if len(chs) > 1:
        report.album_warnings.append(f"Mixed channel counts across tracks: {sorted(chs)} ch.")
    report.passed = (report.warning_count == 0)
    if progress_cb:
        progress_cb(total, total, f"Pre-flight complete ({report.warning_count} warning(s)).")
    return report


def format_preflight_report(report: AlbumPreflightReport) -> str:
    lines = [
        "========================================================================",
        "SACD Studio — Pre-Flight Loudness / True-Peak / Clipping Report",
        "========================================================================",
        f"Status: {'CLEAN (0 warnings)' if report.passed else f'{report.warning_count} warning(s) detected'}",
        "",
    ]
    if report.album_warnings:
        lines.append("--- Album-Level Warnings ---")
        for w in report.album_warnings:
            lines.append(f"  [!] {w}")
        lines.append("")
    lines.append("--- Per-Track Summary ---")
    for idx, r in enumerate(report.results, start=1):
        lufs_s = f"{r.integrated_lufs:+.1f} LUFS" if r.integrated_lufs is not None else "n/a"
        lines.append(
            f"  {idx:02d}. {r.title} | {r.sample_rate:,} Hz {r.channels}ch | "
            f"TP={r.true_peak_dbfs:+.2f} dBTP | DR={r.dr_score:.1f} | DC={r.dc_offset:.4f} | Clips={r.clipped_samples} | {lufs_s}"
        )
        for w in r.warnings:
            lines.append(f"      -> [!] {w}")
    return "\n".join(lines) + "\n"
