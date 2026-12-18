"""
SACD Studio v1.40 Audiophile Mastering DSP Primitives:
  - Pre-SDM Lookahead Limiter & Tanh Soft-Clipper (multichannel-linked, 352.8 kHz safe)
  - HDCD 16-bit/44.1kHz Auto-Detection & Decode Gate (never truncates 24-bit sources)
  - IEC 60908 CD Pre-Emphasis -> 50/15 us De-Emphasis Bilinear Filter (352.8 kHz)
  - Linear EBU R128 Target LUFS Gain Calculation (Album-linked or Per-Track)
"""

import json
import math
import re
import subprocess
from typing import Optional, Tuple

import numpy as np

from sacd_studio.services.tools_manager import find_tool_binary

PRE_SDM_LIMITER_MODES = ("off", "soft_clip", "limiter", "sacd_safe")
HDCD_MODES = ("off", "auto", "force")
DEEMPHASIS_MODES = ("off", "auto", "force")
LUFS_NORM_MODES = ("album", "track")


def deemphasis_biquad_coeffs(sample_rate: float = 352800.0) -> Tuple[float, float, float]:
    """
    Compute exact bilinear-transform 1st-order coefficients `(b0, b1, a1)` for
    IEC 60908 / Red Book 50 us / 15 us CD de-emphasis:
        H(s) = (1 + s * tau2) / (1 + s * tau1),  tau1 = 50 us, tau2 = 15 us.
    Normalized to a0 = 1.0 using Direct-Form sign convention:
        y[n] = b0 * x[n] + b1 * x[n - 1] - a1 * y[n - 1]
    (Matches FFmpeg's `biquad=b0=...:b1=...:b2=0:a0=1:a1=...:a2=0`.)
    """
    fs = float(sample_rate if sample_rate > 0 else 352800.0)
    k = 2.0 * fs
    tau1 = 50e-6
    tau2 = 15e-6
    a0 = 1.0 + k * tau1
    b0 = (1.0 + k * tau2) / a0
    b1 = (1.0 - k * tau2) / a0
    a1 = (1.0 - k * tau1) / a0
    return (b0, b1, a1)


def deemphasis_ffmpeg_filter(sample_rate: float = 352800.0) -> str:
    """Return FFmpeg filtergraph string implementing IEC 60908 50/15 us de-emphasis at `sample_rate`."""
    b0, b1, a1 = deemphasis_biquad_coeffs(sample_rate)
    return f"biquad=b0={b0:.10f}:b1={b1:.10f}:b2=0:a0=1:a1={a1:.10f}:a2=0"


def apply_deemphasis_pcm(samples: np.ndarray, sample_rate: float = 352800.0) -> np.ndarray:
    """Apply exact IEC 60908 50/15 us de-emphasis to float PCM `(N, ch)` in block-BLAS vectorized float64."""
    arr = np.asarray(samples, dtype=np.float64)
    if arr.ndim == 1:
        arr = arr[:, None]
        was_1d = True
    else:
        was_1d = False
    n_frames, ch = arr.shape
    if n_frames == 0:
        return samples.astype(np.float32, copy=True)

    b0, b1, a1 = deemphasis_biquad_coeffs(sample_rate)
    pole = -a1
    blk = 512
    idx = np.arange(blk)
    diff = idx[None, :] - idx[:, None]
    with np.errstate(over="ignore", invalid="ignore"):
        mat = np.where(diff >= 0, pole ** np.maximum(diff, 0), 0.0)
    p_vec = pole ** np.arange(1, blk + 1)

    out = np.empty((n_frames, ch), dtype=np.float64)
    for c in range(ch):
        xc = arr[:, c]
        u = np.empty(n_frames, dtype=np.float64)
        u[0] = b0 * xc[0]
        if n_frames > 1:
            u[1:] = b0 * xc[1:] + b1 * xc[:-1]

        nb = n_frames // blk
        prev_y = 0.0
        if nb > 0:
            y0 = u[: nb * blk].reshape(nb, blk) @ mat
            for k in range(nb):
                if prev_y != 0.0:
                    y0[k] += prev_y * p_vec
                prev_y = float(y0[k, -1])
            out[: nb * blk, c] = y0.ravel()
        for i in range(nb * blk, n_frames):
            prev_y = u[i] + pole * prev_y
            out[i, c] = prev_y

    res = out.astype(np.float32)
    return res[:, 0] if was_1d else res


def probe_hdcd_source(
    path: str,
    ffmpeg_path: Optional[str] = None,
    ffprobe_path: Optional[str] = None,
) -> dict:
    """
    Inspect `path` for 16-bit / 44.1 kHz stereo Red Book eligibility and HDCD packet markers.
    Returns `{"eligible": bool, "detected": bool, "peak_extend": bool, "max_gain_adj_db": float}`.
    Never marks >16-bit or !=44.1kHz or DSD sources eligible (prevents bit-depth truncation or -6 dB false attenuation).
    """
    info = {"eligible": False, "detected": False, "peak_extend": False, "max_gain_adj_db": 0.0}
    ffprobe = ffprobe_path or find_tool_binary("ffprobe")
    ffmpeg = ffmpeg_path or find_tool_binary("ffmpeg")
    if not ffprobe or not ffmpeg or not path:
        return info

    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        pr = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-select_streams",
                "a:0",
                "-show_entries",
                "stream=codec_name,sample_rate,channels,bits_per_sample,bits_per_raw_sample,sample_fmt",
                "-of",
                "json",
                path,
            ],
            capture_output=True,
            text=True,
            creationflags=creation_flags,
        )
        if pr.returncode != 0:
            return info
        data = json.loads(pr.stdout or "{}")
        streams = data.get("streams") or []
        if not streams:
            return info
        st = streams[0]
        codec = str(st.get("codec_name", "")).lower()
        sr = int(st.get("sample_rate") or 0)
        ch = int(st.get("channels") or 0)
        bps_raw = int(st.get("bits_per_raw_sample") or 0)
        bps_std = int(st.get("bits_per_sample") or 0)
        sfmt = str(st.get("sample_fmt", "")).lower()

        if codec.startswith("dsd"):
            return info
        is_16bit = (bps_raw == 16) or (bps_raw == 0 and bps_std == 16) or (bps_raw == 0 and bps_std == 0 and sfmt in ("s16", "s16p"))
        if sr != 44100 or ch != 2 or not is_16bit:
            return info

        info["eligible"] = True
        fr = subprocess.run(
            [ffmpeg, "-v", "info", "-t", "20", "-i", path, "-af", "hdcd=disable_autoconvert=0", "-f", "null", "-"],
            capture_output=True,
            text=True,
            creationflags=creation_flags,
        )
        stderr = fr.stderr or ""
        m_det = re.search(r"HDCD detected:\s*(yes|no)", stderr, re.IGNORECASE)
        if m_det and m_det.group(1).lower() == "yes":
            info["detected"] = True
        m_pe = re.search(r"peak_extend:\s*(?:enabled|yes)", stderr, re.IGNORECASE)
        if m_pe:
            info["peak_extend"] = True
        m_gain = re.search(r"max_gain_adj:\s*([+-]?\d+(?:\.\d+)?)\s*dB", stderr, re.IGNORECASE)
        if m_gain:
            info["max_gain_adj_db"] = float(m_gain.group(1))
    except Exception:
        return info
    return info


def should_apply_hdcd(
    path: str,
    hdcd_mode: str = "off",
    ffmpeg_path: Optional[str] = None,
    ffprobe_path: Optional[str] = None,
) -> bool:
    """Decide safely whether to insert FFmpeg `hdcd=disable_autoconvert=0` filter for `path`."""
    mode = (hdcd_mode or "off").strip().lower()
    if mode not in ("auto", "force"):
        return False
    probe = probe_hdcd_source(path, ffmpeg_path=ffmpeg_path, ffprobe_path=ffprobe_path)
    if not probe["eligible"]:
        return False
    if mode == "force":
        return True
    return bool(probe["detected"])


def apply_soft_clipper(
    samples: np.ndarray,
    ceiling_db: float = -0.5,
    knee_ratio: float = 0.80,
) -> np.ndarray:
    """
    Smooth tanh soft-clipper at full 352.8 kHz sample rate.
    Linear below `knee_ratio * ceiling`, smooth saturation above, strictly bounded to `<= ceiling_db`.
    """
    arr = np.asarray(samples, dtype=np.float64)
    if arr.size == 0:
        return arr.astype(np.float32)
    ceil = 10.0 ** (float(ceiling_db) / 20.0)
    thresh = max(1e-6, min(0.99, float(knee_ratio))) * ceil
    span = max(1e-9, ceil - thresh)

    abs_x = np.abs(arr)
    over = abs_x > thresh
    if not np.any(over):
        return arr.astype(np.float32, copy=True)

    out = arr.copy()
    mag_over = abs_x[over]
    shaped = thresh + span * np.tanh((mag_over - thresh) / span)
    out[over] = np.sign(out[over]) * np.minimum(ceil, shaped)
    np.clip(out, -ceil, ceil, out=out)
    return out.astype(np.float32)


def _sliding_forward_max(x: np.ndarray, win_len: int) -> np.ndarray:
    """O(N) exact Van Herk forward sliding-window maximum `out[i] = max(x[i : i + win_len])`."""
    n = len(x)
    if n == 0 or win_len <= 1:
        return x.copy()
    if win_len >= n:
        return np.maximum.accumulate(x[::-1])[::-1]

    rem = n % win_len
    pad_tail = (win_len - rem) if rem else 0
    total_pad = pad_tail + win_len
    padded = np.pad(x, (0, total_pad), mode="constant", constant_values=0.0)
    nb = len(padded) // win_len
    blocks = padded.reshape(nb, win_len)
    suffix_max = np.maximum.accumulate(blocks[:-1, ::-1], axis=1)[:, ::-1]
    prefix_max = np.maximum.accumulate(blocks[1:, :], axis=1)
    return np.maximum(suffix_max, prefix_max).ravel()[:n]


def apply_lookahead_limiter(
    samples: np.ndarray,
    sample_rate: int = 352800,
    ceiling_db: float = -1.0,
    lookahead_ms: float = 1.5,
    release_ms: float = 60.0,
) -> np.ndarray:
    """
    Multichannel-linked lookahead peak limiter operating directly at 352.8 kHz.
    Uses a shared stereo/MCH peak envelope so L/R & surround image balance remain identical.
    """
    arr = np.asarray(samples, dtype=np.float64)
    if arr.size == 0:
        return arr.astype(np.float32)
    was_1d = arr.ndim == 1
    if was_1d:
        arr = arr[:, None]
    n_frames = arr.shape[0]
    sr = max(1000, int(sample_rate or 352800))
    ceil = 10.0 ** (float(ceiling_db) / 20.0)

    peak = np.max(np.abs(arr), axis=1)
    if float(np.max(peak)) <= ceil:
        res = arr.astype(np.float32, copy=True)
        return res[:, 0] if was_1d else res

    la_samples = max(1, int(round(max(0.1, float(lookahead_ms)) * 1e-3 * sr)))
    win_peak = _sliding_forward_max(peak, la_samples)
    g_inst = np.minimum(1.0, ceil / np.maximum(win_peak, 1e-12))

    # Control-rate (~2 kHz = 0.5 ms blocks) smooth attack + exponential release envelope
    blk = max(1, int(round(0.0005 * sr)))
    n_blk = (n_frames + blk - 1) // blk
    pad_n = n_blk * blk - n_frames
    g_pad = np.pad(g_inst, (0, pad_n), mode="constant", constant_values=1.0)
    ctrl_in = np.min(g_pad.reshape(n_blk, blk), axis=1)

    dt = blk / float(sr)
    att_sec = max(0.0002, (lookahead_ms * 1e-3) * 0.30)
    rel_sec = max(0.005, float(release_ms) * 1e-3)
    att_coeff = 1.0 - math.exp(-dt / att_sec)
    rel_coeff = 1.0 - math.exp(-dt / rel_sec)

    ctrl_env = np.empty(n_blk, dtype=np.float64)
    cur = float(ctrl_in[0])
    for k in range(n_blk):
        tgt = float(ctrl_in[k])
        if tgt < cur:
            cur = cur + att_coeff * (tgt - cur)
        else:
            cur = cur + rel_coeff * (tgt - cur)
        ctrl_env[k] = cur

    x_blk = (np.arange(n_blk, dtype=np.float64) + 0.5) * blk
    x_smp = np.arange(n_frames, dtype=np.float64)
    g_smooth = np.interp(x_smp, x_blk, ctrl_env)

    # Hard instantaneous sample-safety ceiling guarantees <= ceil across every channel
    g_strict = np.minimum(1.0, ceil / np.maximum(peak, 1e-12))
    gain = np.minimum(g_strict, np.minimum(g_inst, g_smooth))

    out = arr * gain[:, None]
    np.clip(out, -ceil, ceil, out=out)
    res = out.astype(np.float32)
    return res[:, 0] if was_1d else res


def apply_pre_sdm_limiter(
    samples: np.ndarray,
    mode: str = "off",
    sample_rate: int = 352800,
) -> np.ndarray:
    """Apply selected pre-SDM peak conditioning (`off`, `soft_clip`, `limiter`, `sacd_safe`)."""
    m = (mode or "off").strip().lower()
    if m == "off":
        return np.asarray(samples, dtype=np.float32)
    if m == "soft_clip":
        return apply_soft_clipper(samples, ceiling_db=-0.5, knee_ratio=0.80)
    if m == "limiter":
        return apply_lookahead_limiter(samples, sample_rate=sample_rate, ceiling_db=-1.0, lookahead_ms=1.5, release_ms=60.0)
    if m == "sacd_safe":
        return apply_lookahead_limiter(samples, sample_rate=sample_rate, ceiling_db=-3.0, lookahead_ms=1.5, release_ms=60.0)
    raise ValueError(f"Unknown pre-SDM limiter mode '{mode}' (expected {PRE_SDM_LIMITER_MODES}).")


def compute_target_lufs_gain_db(
    measured_lufs: float,
    target_lufs: float,
    max_boost_db: float = 24.0,
    max_cut_db: float = -24.0,
) -> float:
    """Compute linear gain shift in dB to move `measured_lufs` to `target_lufs`, skipping silence."""
    if measured_lufs is None or measured_lufs <= -69.5:
        return 0.0
    delta = float(target_lufs) - float(measured_lufs)
    delta = max(float(max_cut_db), min(float(max_boost_db), delta))
    return round(delta, 2)


def apply_gain_db(samples: np.ndarray, gain_db: float) -> np.ndarray:
    """Apply linear gain boost/attenuation in dB to float32 PCM samples with bounded memory."""
    arr = np.asarray(samples, dtype=np.float32)
    if not gain_db or abs(float(gain_db)) <= 1e-6 or arr.size == 0:
        return arr
    scale = np.float32(10.0 ** (float(gain_db) / 20.0))
    blk = 262144
    n = arr.shape[0]
    if n <= blk:
        return (arr * scale).astype(np.float32, copy=False)
    out = np.empty_like(arr, dtype=np.float32)
    for start in range(0, n, blk):
        end = min(n, start + blk)
        np.multiply(arr[start:end], scale, out=out[start:end])
    return out


class StreamingDeemphasisFilter:
    """Stateful chunked IEC 60908 50/15 us de-emphasis filter preserving state across chunks."""

    def __init__(self, sample_rate: float = 352800.0, channels: int = 2):
        self.b0, self.b1, self.a1 = deemphasis_biquad_coeffs(sample_rate)
        self.pole = -self.a1
        self.channels = max(1, int(channels))
        self._prev_x = np.zeros(self.channels, dtype=np.float64)
        self._prev_y = np.zeros(self.channels, dtype=np.float64)
        blk = 512
        idx = np.arange(blk)
        diff = idx[None, :] - idx[:, None]
        with np.errstate(over="ignore", invalid="ignore"):
            self._mat = np.where(diff >= 0, self.pole ** np.maximum(diff, 0), 0.0)
        self._p_vec = self.pole ** np.arange(1, blk + 1)
        self._blk = blk

    def reset(self) -> None:
        self._prev_x.fill(0.0)
        self._prev_y.fill(0.0)

    def process_chunk(self, chunk: np.ndarray) -> np.ndarray:
        arr = np.asarray(chunk, dtype=np.float64)
        was_1d = arr.ndim == 1
        if was_1d:
            arr = arr[:, None]
        n_frames, ch = arr.shape
        if n_frames == 0:
            return chunk.astype(np.float32, copy=True)
        if ch != self.channels:
            self.channels = ch
            self._prev_x = np.zeros(ch, dtype=np.float64)
            self._prev_y = np.zeros(ch, dtype=np.float64)

        b0, b1, pole = self.b0, self.b1, self.pole
        blk = self._blk
        mat = self._mat
        p_vec = self._p_vec
        out = np.empty((n_frames, ch), dtype=np.float64)

        for c in range(ch):
            xc = arr[:, c]
            u = np.empty(n_frames, dtype=np.float64)
            u[0] = b0 * xc[0] + b1 * self._prev_x[c]
            if n_frames > 1:
                u[1:] = b0 * xc[1:] + b1 * xc[:-1]
            self._prev_x[c] = float(xc[-1])

            prev_y = float(self._prev_y[c])
            nb = n_frames // blk
            if nb > 0:
                y0 = u[: nb * blk].reshape(nb, blk) @ mat
                for k in range(nb):
                    if prev_y != 0.0:
                        y0[k] += prev_y * p_vec
                    prev_y = float(y0[k, -1])
                out[: nb * blk, c] = y0.ravel()
            for i in range(nb * blk, n_frames):
                prev_y = float(u[i]) + pole * prev_y
                out[i, c] = prev_y
            self._prev_y[c] = prev_y

        res = out.astype(np.float32)
        return res[:, 0] if was_1d else res


class StreamingPreSdmLimiter:
    """
    Stateful chunked Pre-SDM peak conditioning (`off`, `soft_clip`, `limiter`, `sacd_safe`).
    Maintains a tiny lookahead tail (~1.5 ms = 529 frames @ 352.8 kHz) and continuous gain
    envelope across chunks so memory stays bounded on long multichannel tracks.
    """

    def __init__(self, mode: str = "off", sample_rate: int = 352800):
        m = (mode or "off").strip().lower()
        if m not in PRE_SDM_LIMITER_MODES:
            raise ValueError(f"Unknown pre-SDM limiter mode '{mode}' (expected {PRE_SDM_LIMITER_MODES}).")
        self.mode = m
        self.sample_rate = max(1000, int(sample_rate or 352800))
        self.lookahead_ms = 1.5
        self.release_ms = 60.0
        self.la_samples = max(1, int(round(self.lookahead_ms * 1e-3 * self.sample_rate)))
        self.ceiling_db = -1.0 if m == "limiter" else (-3.0 if m == "sacd_safe" else -0.5)
        self.ceil = 10.0 ** (self.ceiling_db / 20.0)
        self.blk = max(1, int(round(0.0005 * self.sample_rate)))
        dt = self.blk / float(self.sample_rate)
        att_sec = max(0.0002, (self.lookahead_ms * 1e-3) * 0.30)
        rel_sec = max(0.005, self.release_ms * 1e-3)
        self.att_coeff = 1.0 - math.exp(-dt / att_sec)
        self.rel_coeff = 1.0 - math.exp(-dt / rel_sec)
        self._tail: Optional[np.ndarray] = None
        self._env_cur: Optional[float] = None

    def reset(self) -> None:
        self._tail = None
        self._env_cur = None

    def process_chunk(self, chunk: np.ndarray, is_last: bool = False) -> np.ndarray:
        arr = np.asarray(chunk, dtype=np.float32)
        if self.mode == "off":
            return arr
        if self.mode == "soft_clip":
            if arr.size == 0:
                return arr
            sub = 262144
            n = arr.shape[0]
            if n <= sub:
                return apply_soft_clipper(arr, ceiling_db=-0.5, knee_ratio=0.80)
            out = np.empty_like(arr, dtype=np.float32)
            for s in range(0, n, sub):
                e = min(n, s + sub)
                out[s:e] = apply_soft_clipper(arr[s:e], ceiling_db=-0.5, knee_ratio=0.80)
            return out

        was_1d = arr.ndim == 1
        if was_1d:
            arr = arr[:, None]
        if self._tail is not None and arr.shape[0] > 0:
            work = np.concatenate([self._tail, arr], axis=0)
        elif self._tail is not None:
            work = self._tail
        else:
            work = arr

        if work.shape[0] == 0:
            return work[:, 0] if was_1d else work

        if not is_last:
            if work.shape[0] <= self.la_samples:
                self._tail = work.copy()
                empty = np.empty((0, work.shape[1]), dtype=np.float32)
                return empty[:, 0] if was_1d else empty
            emit_n = work.shape[0] - self.la_samples
            next_tail = work[emit_n:].copy()
        else:
            emit_n = work.shape[0]
            next_tail = None

        peak_all = np.max(np.abs(work), axis=1).astype(np.float64, copy=False)
        win_peak = _sliding_forward_max(peak_all, self.la_samples)[:emit_n]
        ceil = self.ceil
        g_inst = np.minimum(1.0, ceil / np.maximum(win_peak, 1e-12))

        blk = self.blk
        n_blk = (emit_n + blk - 1) // blk
        pad_n = n_blk * blk - emit_n
        g_pad = np.pad(g_inst, (0, pad_n), mode="constant", constant_values=1.0) if pad_n else g_inst
        ctrl_in = np.min(g_pad.reshape(n_blk, blk), axis=1)

        ctrl_env = np.empty(n_blk, dtype=np.float64)
        cur = float(ctrl_in[0]) if self._env_cur is None else float(self._env_cur)
        att_c = self.att_coeff
        rel_c = self.rel_coeff
        for k in range(n_blk):
            tgt = float(ctrl_in[k])
            if tgt < cur:
                cur = cur + att_c * (tgt - cur)
            else:
                cur = cur + rel_c * (tgt - cur)
            ctrl_env[k] = cur
        self._env_cur = None if is_last else cur
        self._tail = next_tail

        x_blk = (np.arange(n_blk, dtype=np.float64) + 0.5) * blk
        x_smp = np.arange(emit_n, dtype=np.float64)
        g_smooth = np.interp(x_smp, x_blk, ctrl_env)

        g_strict = np.minimum(1.0, ceil / np.maximum(peak_all[:emit_n], 1e-12))
        gain = np.minimum(g_strict, np.minimum(g_inst, g_smooth)).astype(np.float32)

        out = work[:emit_n] * gain[:, None]
        np.clip(out, -np.float32(ceil), np.float32(ceil), out=out)
        res = out.astype(np.float32, copy=False)
        return res[:, 0] if was_1d else res

