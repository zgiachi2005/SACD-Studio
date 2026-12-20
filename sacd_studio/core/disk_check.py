"""Disk-space pre-flight checks, output size estimators, and batch queue checkpointing."""

import json
import os
import shutil
import tempfile
from dataclasses import dataclass
from typing import Iterable, List, Optional, Tuple


_SAFETY_MARGIN_BYTES = 128 * 1024 * 1024  # 128 MiB safety headroom


@dataclass
class DiskCheckResult:
    ok: bool
    out_mount: str
    out_free_bytes: int
    out_needed_bytes: int
    tmp_mount: str
    tmp_free_bytes: int
    tmp_needed_bytes: int
    same_volume: bool
    message: str


def _nearest_existing_dir(path: str) -> str:
    p = os.path.abspath(path or ".")
    if os.path.isfile(p):
        p = os.path.dirname(p)
    while not os.path.exists(p):
        parent = os.path.dirname(p)
        if parent == p:
            return os.path.abspath(".")
        p = parent
    return p


def _volume_key(path: str) -> str:
    """Best-effort mount/drive identifier to detect when output and temp share a filesystem."""
    d = _nearest_existing_dir(path)
    drive, _rest = os.path.splitdrive(d)
    if drive:
        return drive.upper()
    try:
        return str(os.stat(d).st_dev)
    except OSError:
        return d


def _fmt_gb(num_bytes: int) -> str:
    gb = num_bytes / (1024.0 ** 3)
    if gb >= 0.95:
        return f"{gb:.2f} GB"
    return f"{num_bytes / (1024.0 ** 2):.0f} MB"


def check_disk_space(
    output_path: str,
    required_out_bytes: int,
    required_tmp_bytes: int = 0,
    temp_dir: Optional[str] = None,
) -> DiskCheckResult:
    """
    Check available free disk space on both the output destination volume and temp volume.
    If both point to the same volume/drive, checks combined output + temp + safety margin.
    """
    out_dir = _nearest_existing_dir(output_path)
    tmp_dir = _nearest_existing_dir(temp_dir or tempfile.gettempdir())

    out_usage = shutil.disk_usage(out_dir)
    tmp_usage = shutil.disk_usage(tmp_dir)
    same_vol = (_volume_key(out_dir) == _volume_key(tmp_dir))

    need_out = max(0, int(required_out_bytes))
    need_tmp = max(0, int(required_tmp_bytes))

    if same_vol:
        combined_need = need_out + need_tmp + _SAFETY_MARGIN_BYTES
        ok = out_usage.free >= combined_need
        if ok:
            msg = f"Disk OK: {_fmt_gb(out_usage.free)} free (est. {_fmt_gb(need_out + need_tmp)} needed)."
        else:
            msg = (
                f"Low disk space on '{out_dir}':\n"
                f"  Free:      {_fmt_gb(out_usage.free)}\n"
                f"  Estimated: {_fmt_gb(need_out + need_tmp)} "
                f"(Output: {_fmt_gb(need_out)}, Temp: {_fmt_gb(need_tmp)})\n"
                f"  Short by:  {_fmt_gb(combined_need - out_usage.free)}"
            )
    else:
        ok_out = out_usage.free >= (need_out + _SAFETY_MARGIN_BYTES)
        ok_tmp = tmp_usage.free >= (need_tmp + _SAFETY_MARGIN_BYTES) if need_tmp > 0 else True
        ok = ok_out and ok_tmp
        parts: List[str] = []
        if not ok_out:
            parts.append(
                f"Output volume '{out_dir}': {_fmt_gb(out_usage.free)} free, "
                f"est. {_fmt_gb(need_out)} needed."
            )
        if not ok_tmp:
            parts.append(
                f"Temp volume '{tmp_dir}': {_fmt_gb(tmp_usage.free)} free, "
                f"est. {_fmt_gb(need_tmp)} needed."
            )
        msg = "Low disk space:\n  " + "\n  ".join(parts) if parts else f"Disk OK: {_fmt_gb(out_usage.free)} free."

    return DiskCheckResult(
        ok=ok,
        out_mount=out_dir,
        out_free_bytes=int(out_usage.free),
        out_needed_bytes=need_out,
        tmp_mount=tmp_dir,
        tmp_free_bytes=int(tmp_usage.free),
        tmp_needed_bytes=need_tmp,
        same_volume=same_vol,
        message=msg,
    )


def estimate_iso_build_bytes(
    stereo_tracks: Iterable,
    mch_tracks: Iterable,
    use_dst: bool,
) -> Tuple[int, int]:
    """Return `(est_output_bytes, est_temp_bytes)` for an SACD ISO build."""
    raw_bytes = 0
    longest_track_bytes = 0
    for trk in stereo_tracks or ():
        dur = max(0.0, float(getattr(trk, "duration_seconds", 0.0) or 0.0))
        b = int(dur * 352800 * 2 * 1.04)
        raw_bytes += b
        longest_track_bytes = max(longest_track_bytes, b)
    for trk in mch_tracks or ():
        dur = max(0.0, float(getattr(trk, "duration_seconds", 0.0) or 0.0))
        ch = max(2, int(getattr(trk, "channels", 6) or 6))
        b = int(dur * 352800 * ch * 1.04)
        raw_bytes += b
        longest_track_bytes = max(longest_track_bytes, b)

    if use_dst:
        out_est = int(raw_bytes * 0.62) + 8 * 1024 * 1024
        # Bounded chunked temp for single-track; up to one track DSF staged for multi-track
        tmp_est = max(64 * 1024 * 1024, longest_track_bytes)
    else:
        out_est = raw_bytes + 8 * 1024 * 1024
        tmp_est = 32 * 1024 * 1024
    return out_est, tmp_est


def estimate_reauthor_bytes(
    disc,
    keep_stereo: bool,
    keep_mch: bool,
    use_dst: bool,
) -> Tuple[int, int]:
    """Return `(est_output_bytes, est_temp_bytes)` for ISO shrink / re-authoring."""
    est_out = 0
    for area in getattr(disc, "areas", ()):
        if area.is_multichannel and not keep_mch:
            continue
        if (not area.is_multichannel) and not keep_stereo:
            continue
        area_bytes = sum(t.length_lsn for t in area.tracks) * 2048
        if area.is_dst and not use_dst:
            est_out += int(area_bytes * 2.15)
        elif (not area.is_dst) and use_dst:
            est_out += int(area_bytes * 0.62)
        else:
            est_out += area_bytes
    est_tmp = 128 * 1024 * 1024 if use_dst else 64 * 1024 * 1024
    return est_out + 4 * 1024 * 1024, est_tmp


def estimate_extract_bytes(area, tracks: Iterable, fmt: str, pcm_rate: int = 88200) -> Tuple[int, int]:
    """Return `(est_output_bytes, est_temp_bytes)` for extracting SACD ISO tracks."""
    f = (fmt or "dsf").lower()
    ch = max(1, int(getattr(area, "channels", 2) or 2))
    total_dur = sum(max(0.0, float(getattr(t, "duration_sec", 0.0) or 0.0)) for t in tracks)
    max_dur = max((max(0.0, float(getattr(t, "duration_sec", 0.0) or 0.0)) for t in tracks), default=0.0)

    if f in ("dsf", "dff"):
        out_b = int(total_dur * 352800 * ch * 1.02)
        tmp_b = int(max_dur * 352800 * ch * 0.5) if getattr(area, "is_dst", False) else 16 * 1024 * 1024
    elif f == "wv":
        out_b = int(total_dur * 352800 * ch * 0.60)
        tmp_b = int(max_dur * 352800 * ch * 1.05)
    elif f == "dxd":
        out_b = int(total_dur * 352800 * ch * 3)
        tmp_b = int(max_dur * 352800 * ch * 1.05)
    elif f == "wav32f":
        out_b = int(total_dur * max(44100, int(pcm_rate)) * ch * 4)
        tmp_b = int(max_dur * 352800 * ch * 1.05)
    elif f in ("flac", "alac"):
        out_b = int(total_dur * max(44100, int(pcm_rate)) * ch * 2.2)
        tmp_b = int(max_dur * 352800 * ch * 1.05)
    else:
        out_b = int(total_dur * max(44100, int(pcm_rate)) * ch * 3)
        tmp_b = int(max_dur * 352800 * ch * 1.05)
    return out_b, max(32 * 1024 * 1024, tmp_b)


def estimate_cd_export_bytes(total_duration_sec: float, longest_duration_sec: float = 0.0) -> Tuple[int, int]:
    """Return `(est_output_bytes, est_temp_bytes)` for Red Book CD export (16-bit / 44.1 kHz stereo)."""
    dur = max(0.0, float(total_duration_sec or 0.0))
    longest = max(dur / 4.0, float(longest_duration_sec or 0.0))
    wav_bytes = int(dur * 44100 * 2 * 2 * 1.02) + 4 * 1024 * 1024
    # Pass 1 keeps 32-bit float stereo 44.1 kHz temp files + one temp DSF
    tmp_bytes = int(dur * 44100 * 2 * 4) + int(longest * 352800 * 2 * 1.05)
    return wav_bytes, max(64 * 1024 * 1024, tmp_bytes)


def save_batch_checkpoint(path: str, jobs: list) -> None:
    """Persist batch queue jobs and completion status to a JSON checkpoint file."""
    payload = {
        "version": 1,
        "jobs": [
            {
                "job_type": getattr(j, "job_type", ""),
                "source": getattr(j, "source", ""),
                "output": getattr(j, "output", ""),
                "label": getattr(j, "label", ""),
                "status": getattr(j, "status", "Queued"),
                "options": dict(getattr(j, "options", {}) or {}),
            }
            for j in jobs
        ],
    }
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    os.replace(tmp, path)


def load_batch_checkpoint(path: str) -> List[dict]:
    """Load batch queue job dicts from a JSON checkpoint file."""
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    jobs = data.get("jobs", []) if isinstance(data, dict) else []
    if not isinstance(jobs, list):
        raise ValueError("Invalid batch checkpoint format.")
    return jobs
