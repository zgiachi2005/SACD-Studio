"""
Two-pass streaming SACD / DSD / PCM -> Red Book Audio CD (16-bit / 44.1 kHz + CUE) exporter.
Guarantees uniform album-safe True Peak headroom, exact 588-sample CD-DA sector alignment,
and compliant `.cue` metadata populated from SACD-Text / ID3v2 / ISRC / pre-gap indices.
"""

import gc
import math
import os
import re
import subprocess
import tempfile
import threading
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, List, Optional, Tuple

import numpy as np

from sacd_studio.core.cue_utils import write_cue_sheet
from sacd_studio.core.dsd_reader import (
    _find_wvunpack,
    iter_dff_planar_chunks,
    iter_dsf_planar_chunks,
    probe_dsd_track,
)
from sacd_studio.core.dst_encoder import _find_cladst
from sacd_studio.dsp.dsd_to_cd import (
    CD_BIT_DEPTH,
    CD_CHANNELS,
    CD_SAMPLE_RATE,
    CD_SECTOR_FRAMES,
    RedBookDitherer,
    StreamingDsdToCdDecimator,
    apply_sacd_cd_gain_and_clip_guard,
    decimate_overlap_slice_to_pcm44k,
    dsd_cd_alignment_and_overlap,
    measure_true_peak_4x,
    resample_pcm_to_44k_float64,
)
from sacd_studio.services.tools_manager import find_tool_binary

_CREATION_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class CdExportCancelledError(Exception):
    """Raised when Red Book CD export is cancelled by the user."""


def _safe_stem(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", (name or "Track").strip())
    return cleaned.strip(" ._") or "Track"


def _resolve_cd_workers(workers: int = 0) -> int:
    if workers and int(workers) > 0:
        return max(1, int(workers))
    return min(32, max(1, os.cpu_count() or 1))


def _write_wav_16bit_44k(out_path: str, pcm_i16: np.ndarray) -> int:
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    arr = np.asarray(pcm_i16, dtype="<i2")
    if arr.ndim == 1:
        arr = np.column_stack([arr, arr])
    with wave.open(out_path, "wb") as wf:
        wf.setnchannels(CD_CHANNELS)
        wf.setsampwidth(CD_BIT_DEPTH // 8)
        wf.setframerate(CD_SAMPLE_RATE)
        wf.writeframes(arr.tobytes())
    return arr.shape[0]


def _decimate_slice_and_tp(
    ch_bytes: List[bytes],
    sample_rate: int,
    trim_left_out: int,
    keep_out: int,
) -> Tuple[np.ndarray, float]:
    pcm = decimate_overlap_slice_to_pcm44k(ch_bytes, sample_rate, trim_left_out, keep_out)
    tp = measure_true_peak_4x(pcm) if pcm.shape[0] > 0 else 0.0
    return pcm, tp


def _decimate_dsf_or_dff_to_temp_f32(
    src_path: str,
    sample_rate: int,
    channels: int,
    tmp_f32_path: str,
    start_sec: float = 0.0,
    end_sec: Optional[float] = None,
    cancel_event=None,
    workers: int = 0,
    byte_progress_cb=None,
) -> Tuple[int, float]:
    """
    Stream-decimate a .dsf or .dff file to a temp 44.1 kHz stereo float32 file and measure 4x True Peak.
    Uses bounded-RAM overlap-warmed multi-core slices so even a single stereo track saturates all CPU cores.
    """
    eff_workers = _resolve_cd_workers(workers)
    b_per_out, ov_out = dsd_cd_alignment_and_overlap(sample_rate)
    ov_bytes = ov_out * b_per_out
    # ~1 MB/ch slices aligned strictly to b_per_out (2.82 s/slice for DSD64 -> smooth progress & full CPU utilization)
    step = max(b_per_out * 4096, (1024 * 1024 // b_per_out) * b_per_out)
    if sample_rate > 2822400:
        # Keep chunk duration ~2-4 s on DSD128/256/512
        step = max(b_per_out * 4096, ((1024 * 1024 * (sample_rate // 2822400)) // b_per_out) * b_per_out)
        step = min(step, (4 * 1024 * 1024 // b_per_out) * b_per_out)

    ext = os.path.splitext(src_path)[1].lower()
    it = (
        iter_dsf_planar_chunks(src_path, start_sec=start_sec, end_sec=end_sec, chunk_blocks=256)
        if ext == ".dsf"
        else iter_dff_planar_chunks(src_path, start_sec=start_sec, end_sec=end_sec, chunk_bytes=1024 * 1024)
    )

    total_frames = 0
    max_tp = 0.0
    if eff_workers <= 1:
        dec = StreamingDsdToCdDecimator(sample_rate=sample_rate, channels=channels)
        with open(tmp_f32_path, "wb") as out_f:
            for ch_chunk in it:
                if cancel_event is not None and cancel_event.is_set():
                    raise CdExportCancelledError("Red Book CD export cancelled.")
                core_b = min(len(c) for c in ch_chunk[:channels]) if ch_chunk else 0
                pcm = dec.process_chunk(ch_chunk, is_last=False)
                if pcm.shape[0] > 0:
                    tp = measure_true_peak_4x(pcm)
                    if tp > max_tp:
                        max_tp = tp
                    out_f.write(pcm.astype("<f4").tobytes())
                    total_frames += pcm.shape[0]
                if byte_progress_cb and core_b > 0:
                    byte_progress_cb(core_b)
                del ch_chunk, pcm
            tail = dec.process_chunk([], is_last=True)
            if tail.shape[0] > 0:
                tp = measure_true_peak_4x(tail)
                if tp > max_tp:
                    max_tp = tp
                out_f.write(tail.astype("<f4").tobytes())
                total_frames += tail.shape[0]
        return total_frames, max_tp

    carry = [bytearray() for _ in range(channels)]
    prev_tail = [b"" for _ in range(channels)]
    in_flight = []
    max_in_flight = eff_workers * 2

    def _drain_one(out_f):
        nonlocal total_frames, max_tp
        fut, core_b = in_flight.pop(0)
        pcm, tp = fut.result()
        if pcm.shape[0] > 0:
            if tp > max_tp:
                max_tp = tp
            out_f.write(pcm.astype("<f4").tobytes())
            total_frames += pcm.shape[0]
        if byte_progress_cb and core_b > 0:
            byte_progress_cb(core_b)
        del pcm

    with open(tmp_f32_path, "wb") as out_f, ThreadPoolExecutor(max_workers=eff_workers) as pool:
        try:
            for ch_chunk in it:
                if cancel_event is not None and cancel_event.is_set():
                    raise CdExportCancelledError("Red Book CD export cancelled.")
                n_in = min(len(c) for c in ch_chunk[:channels]) if ch_chunk else 0
                if n_in <= 0:
                    continue
                for c in range(channels):
                    carry[c].extend(ch_chunk[c][:n_in])
                del ch_chunk

                while len(carry[0]) >= step + ov_bytes:
                    if cancel_event is not None and cancel_event.is_set():
                        raise CdExportCancelledError("Red Book CD export cancelled.")
                    l_pad_in = len(prev_tail[0])
                    sub_ch = [prev_tail[c] + bytes(carry[c][: step + ov_bytes]) for c in range(channels)]
                    new_prev = []
                    for c in range(channels):
                        core_slice = bytes(carry[c][:step])
                        if step >= ov_bytes:
                            new_prev.append(core_slice[-ov_bytes:])
                        else:
                            new_prev.append((prev_tail[c] + core_slice)[-ov_bytes:])
                        del carry[c][:step]
                    prev_tail = new_prev
                    fut = pool.submit(_decimate_slice_and_tp, sub_ch, sample_rate, l_pad_in // b_per_out, step // b_per_out)
                    in_flight.append((fut, step))
                    if len(in_flight) >= max_in_flight:
                        _drain_one(out_f)

            rem = len(carry[0])
            if rem > 0 or len(prev_tail[0]) > 0:
                l_pad_in = len(prev_tail[0])
                sub_ch = [prev_tail[c] + bytes(carry[c]) for c in range(channels)]
                carry = [bytearray() for _ in range(channels)]
                prev_tail = [b"" for _ in range(channels)]
                fut = pool.submit(_decimate_slice_and_tp, sub_ch, sample_rate, l_pad_in // b_per_out, -1)
                in_flight.append((fut, rem))

            while in_flight:
                if cancel_event is not None and cancel_event.is_set():
                    raise CdExportCancelledError("Red Book CD export cancelled.")
                _drain_one(out_f)
        except Exception:
            for fut, _cb in in_flight:
                fut.cancel()
            raise

    return total_frames, max_tp


def _decode_pcm_file_to_temp_f32(
    src_path: str,
    tmp_f32_path: str,
    start_sec: float = 0.0,
    end_sec: Optional[float] = None,
    cancel_event=None,
) -> Tuple[int, float]:
    """Decode any PCM audio file (.flac/.wav/.aiff/.m4a) to 44.1 kHz stereo float32 via FFmpeg/FIR."""
    if cancel_event is not None and cancel_event.is_set():
        raise CdExportCancelledError("Red Book CD export cancelled.")
    ext = os.path.splitext(src_path)[1].lower()
    if ext == ".wav":
        try:
            with wave.open(src_path, "rb") as wf:
                sr = wf.getframerate()
                ch = wf.getnchannels()
                sw = wf.getsampwidth()
                if sw in (2, 4) and sr in (44100, 88200, 176400, 352800):
                    raw = wf.readframes(wf.getnframes())
                    if sw == 2:
                        arr = np.frombuffer(raw, dtype="<i2").astype(np.float64) / 32768.0
                    else:
                        arr = np.frombuffer(raw, dtype="<i4").astype(np.float64) / 2147483648.0
                    nf = len(arr) // ch
                    arr = arr[: nf * ch].reshape(nf, ch)
                    s_idx = max(0, int(round((start_sec or 0.0) * sr)))
                    e_idx = nf if end_sec is None else min(nf, max(s_idx, int(round(end_sec * sr))))
                    arr = arr[s_idx:e_idx]
                    pcm44 = resample_pcm_to_44k_float64(arr, sr, downmix=True)
                    tp = measure_true_peak_4x(pcm44)
                    with open(tmp_f32_path, "wb") as f:
                        f.write(pcm44.astype("<f4").tobytes())
                    return pcm44.shape[0], tp
        except Exception:
            pass

    ffmpeg = find_tool_binary("ffmpeg")
    if not ffmpeg:
        raise FileNotFoundError("ffmpeg not found (required for decoding non-DSD/non-WAV inputs to Audio CD).")
    cmd = [ffmpeg, "-v", "error"]
    if start_sec > 0.0:
        cmd += ["-ss", f"{start_sec:.6f}"]
    if end_sec is not None:
        cmd += ["-to", f"{end_sec:.6f}"]
    cmd += [
        "-i", src_path,
        "-af", "aresample=resampler=soxr:precision=33:osr=44100",
        "-ac", "2", "-ar", "44100", "-f", "f32le", "pipe:1",
    ]
    res = subprocess.run(cmd, capture_output=True, creationflags=_CREATION_FLAGS)
    if res.returncode != 0:
        # Retry without libsoxr in case FFmpeg build lacks it
        cmd_fb = [ffmpeg, "-v", "error"]
        if start_sec > 0.0:
            cmd_fb += ["-ss", f"{start_sec:.6f}"]
        if end_sec is not None:
            cmd_fb += ["-to", f"{end_sec:.6f}"]
        cmd_fb += ["-i", src_path, "-ac", "2", "-ar", "44100", "-f", "f32le", "pipe:1"]
        res = subprocess.run(cmd_fb, capture_output=True, creationflags=_CREATION_FLAGS)
        if res.returncode != 0:
            raise RuntimeError(f"FFmpeg decode failed for '{os.path.basename(src_path)}': {res.stderr.decode('utf-8', 'replace').strip()}")

    arr = np.frombuffer(res.stdout, dtype="<f4")
    nf = len(arr) // 2
    pcm44 = arr[: nf * 2].reshape(nf, 2)
    tp = measure_true_peak_4x(pcm44)
    with open(tmp_f32_path, "wb") as f:
        f.write(pcm44.tobytes())
    return nf, tp


def _pass2_write_wav_from_temp(
    tmp_f32_path: str,
    out_wav_path: str,
    effective_gain_db: float,
    clip_guard: str,
    ditherer: RedBookDitherer,
    total_frames: int,
    cancel_event=None,
    frame_progress_cb=None,
) -> int:
    os.makedirs(os.path.dirname(os.path.abspath(out_wav_path)), exist_ok=True)
    frames_written = 0
    chunk_frames = 65536
    chunk_bytes = chunk_frames * CD_CHANNELS * 4
    pass2_guard = "off" if (clip_guard or "auto_safe").strip().lower() == "auto_safe" else clip_guard
    with open(tmp_f32_path, "rb") as src_f, wave.open(out_wav_path, "wb") as wf:
        wf.setnchannels(CD_CHANNELS)
        wf.setsampwidth(CD_BIT_DEPTH // 8)
        wf.setframerate(CD_SAMPLE_RATE)
        while True:
            if cancel_event is not None and cancel_event.is_set():
                raise CdExportCancelledError("Red Book CD export cancelled.")
            raw = src_f.read(chunk_bytes)
            if not raw:
                break
            arr = np.frombuffer(raw, dtype="<f4")
            nf = len(arr) // CD_CHANNELS
            if nf == 0:
                break
            blk = arr[: nf * CD_CHANNELS].reshape(nf, CD_CHANNELS).astype(np.float64)
            blk = apply_sacd_cd_gain_and_clip_guard(blk, gain_db=effective_gain_db, clip_guard=pass2_guard, ceiling_dbfs=-0.1)
            q = ditherer.process(blk)
            wf.writeframes(q.tobytes())
            frames_written += nf
            if frame_progress_cb:
                frame_progress_cb(nf)
            del blk, q

        # Align track length strictly to Red Book 588-sample CD-DA sector boundary
        rem = frames_written % CD_SECTOR_FRAMES
        if rem != 0:
            pad_frames = CD_SECTOR_FRAMES - rem
            wf.writeframes(b"\x00" * (pad_frames * CD_CHANNELS * 2))
            frames_written += pad_frames

    if frames_written == 0 and total_frames == 0:
        with wave.open(out_wav_path, "wb") as wf:
            wf.setnchannels(CD_CHANNELS)
            wf.setsampwidth(CD_BIT_DEPTH // 8)
            wf.setframerate(CD_SAMPLE_RATE)
            wf.writeframes(b"")
    return frames_written


def _compute_uniform_gain_db(gain_db: float, clip_guard: str, max_tp_linear: float, ceiling_dbfs: float = -0.1) -> float:
    req_gain = float(gain_db or 0.0)
    if (clip_guard or "auto_safe").strip().lower() != "auto_safe" or max_tp_linear <= 1e-12:
        return req_gain
    ceil_lin = 10.0 ** (float(ceiling_dbfs) / 20.0)
    peak_after = max_tp_linear * (10.0 ** (req_gain / 20.0))
    if peak_after > ceil_lin:
        return 20.0 * math.log10(ceil_lin / max_tp_linear)
    return req_gain


def _make_throttled_progress(progress_cb, min_interval_sec: float = 0.08):
    if progress_cb is None:
        return None
    lock = threading.Lock()
    state = {"t": 0.0, "frac": -1.0}

    def emit(frac: float, msg: str, force: bool = False) -> None:
        clamped = max(0.0, min(1.0, float(frac)))
        now = time.monotonic()
        with lock:
            if not force and (now - state["t"]) < min_interval_sec and clamped < 1.0 and clamped > state["frac"]:
                return
            if clamped < state["frac"]:
                clamped = state["frac"]
            state["t"] = now
            state["frac"] = clamped
        progress_cb(clamped, 1.0, msg)

    return emit


def export_sacd_iso_to_redbook_cd(
    iso_path: str,
    output_dir: str,
    area_index: Optional[int] = None,
    track_indices: Optional[List[int]] = None,
    gain_db: float = 6.0,
    dither_mode: str = "tpdf",
    clip_guard: str = "auto_safe",
    generate_cue: bool = True,
    progress_cb=None,
    cancel_event=None,
    workers: int = 0,
) -> Dict[str, object]:
    """
    Export an SACD ISO directly to Red Book Audio CD WAVs (16-bit / 44.1 kHz, 588-sample aligned) + CUE.
    Prefers Stereo 2.0 area when `area_index is None`, or automatically applies BS.775 2.0 downmix
    if the ISO contains only a Multichannel area.
    """
    from sacd_studio.core.sacd_extractor import _stream_iso_track_to_dsf, inspect_sacd_iso

    disc = inspect_sacd_iso(iso_path)
    if not disc.areas:
        raise ValueError(f"No playable audio areas found in SACD ISO: {os.path.basename(iso_path)}")

    if area_index is None:
        stereo_area = next((a for a in disc.areas if not a.is_multichannel), None)
        area = stereo_area if stereo_area is not None else disc.areas[0]
    else:
        area = disc.areas[max(0, min(int(area_index), len(disc.areas) - 1))]

    downmixed = bool(area.channels > 2)
    tracks = area.tracks
    if track_indices:
        idx_set = set(track_indices)
        tracks = [t for t in area.tracks if t.index in idx_set]
    if not tracks:
        raise ValueError("No tracks selected for Red Book CD export.")

    os.makedirs(output_dir, exist_ok=True)
    eff_workers = _resolve_cd_workers(workers)
    total = len(tracks)
    wav_files: List[str] = []
    cue_entries = []
    max_album_tp = 0.0
    temp_records: List[Tuple[object, str, int, str]] = []
    emit = _make_throttled_progress(progress_cb)

    est_bytes_list = [max(1, int(round(area.sample_rate * max(0.05, float(getattr(t, "duration_sec", 0.0) or 0.0)) / 8.0))) for t in tracks]
    total_p1_bytes = float(max(1, sum(est_bytes_list)))
    done_p1_bytes = 0.0

    with tempfile.TemporaryDirectory(prefix="sacd_cdexp_") as tmp_dir:
        # Pass 1: Extract -> Parallel overlap-warmed decimation to 44.1 kHz stereo float32 -> measure True Peak
        for i, trk in enumerate(tracks):
            if cancel_event is not None and cancel_event.is_set():
                raise CdExportCancelledError("Red Book CD export cancelled.")
            trk_base = done_p1_bytes
            trk_est = float(est_bytes_list[i])
            if emit:
                emit(0.85 * (trk_base / total_p1_bytes), f"Pass 1/2: Extracting {trk.title} ({i + 1}/{total})...", force=True)
            tmp_dsf = os.path.join(tmp_dir, f"src_{i:03d}.dsf")
            fcnt, _src_is_dst = _stream_iso_track_to_dsf(disc, area, trk, tmp_dsf, b"", workers=eff_workers)
            if fcnt == 0:
                done_p1_bytes += trk_est
                continue

            # Actual planar bytes/ch for accurate intra-track progress
            trk_actual_bytes = float(max(1, fcnt * 4704))
            trk_done = [0.0]

            def _on_dec_bytes(delta: int, _base=trk_base, _est=trk_est, _act=trk_actual_bytes, _done=trk_done, _idx=i, _title=trk.title):
                _done[0] = min(_act, _done[0] + float(delta))
                frac = 0.85 * ((_base + _est * (_done[0] / _act)) / total_p1_bytes)
                if emit:
                    emit(frac, f"Pass 1/2: Decimating {_title} ({_idx + 1}/{total})...")

            if emit:
                emit(0.85 * (trk_base / total_p1_bytes), f"Pass 1/2: Decimating {trk.title} ({i + 1}/{total})...", force=True)
            tmp_f32 = os.path.join(tmp_dir, f"pcm_{i:03d}.f32")
            n_frames, tp = _decimate_dsf_or_dff_to_temp_f32(
                tmp_dsf,
                sample_rate=area.sample_rate,
                channels=area.channels,
                tmp_f32_path=tmp_f32,
                cancel_event=cancel_event,
                workers=eff_workers,
                byte_progress_cb=_on_dec_bytes if emit else None,
            )
            done_p1_bytes += trk_est
            if os.path.exists(tmp_dsf):
                os.remove(tmp_dsf)
            if tp > max_album_tp:
                max_album_tp = tp
            out_name = f"{trk.index:02d} - {_safe_stem(trk.title)}.wav"
            temp_records.append((trk, tmp_f32, n_frames, os.path.join(output_dir, out_name)))
            gc.collect()

        eff_gain_db = _compute_uniform_gain_db(gain_db, clip_guard, max_album_tp, ceiling_dbfs=-0.1)
        ditherer = RedBookDitherer(mode=dither_mode, channels=CD_CHANNELS, seed=1982)
        total_sectors = 0
        total_p2_frames = float(max(1, sum(n for _, _, n, _ in temp_records)))
        done_p2_frames = 0.0

        # Pass 2: Uniform album gain + native C dither + 588-sample sector padding -> 16-bit WAV
        for i, (trk, tmp_f32, n_frames, out_wav) in enumerate(temp_records):
            if cancel_event is not None and cancel_event.is_set():
                raise CdExportCancelledError("Red Book CD export cancelled.")
            if emit:
                emit(
                    0.85 + 0.15 * (done_p2_frames / total_p2_frames),
                    f"Pass 2/2: Mastering Red Book WAV {trk.title} ({i + 1}/{len(temp_records)}, {eff_gain_db:+.2f} dB)...",
                    force=True,
                )

            def _on_p2_frames(nf: int, _title=trk.title, _idx=i, _cnt=len(temp_records)):
                nonlocal done_p2_frames
                done_p2_frames += float(nf)
                if emit:
                    emit(
                        0.85 + 0.15 * min(1.0, done_p2_frames / total_p2_frames),
                        f"Pass 2/2: Mastering Red Book WAV {_title} ({_idx + 1}/{_cnt}, {eff_gain_db:+.2f} dB)...",
                    )

            written_frames = _pass2_write_wav_from_temp(
                tmp_f32,
                out_wav,
                eff_gain_db,
                clip_guard,
                ditherer,
                n_frames,
                cancel_event=cancel_event,
                frame_progress_cb=_on_p2_frames if emit else None,
            )
            if os.path.exists(tmp_f32):
                os.remove(tmp_f32)
            total_sectors += written_frames // CD_SECTOR_FRAMES
            wav_files.append(out_wav)
            cue_entries.append((
                os.path.basename(out_wav),
                trk.index,
                trk.title,
                trk.performer or disc.album_artist,
                trk.isrc,
                trk.songwriter,
                trk.pregap_sec,
            ))
            gc.collect()

    cue_path = ""
    if generate_cue and cue_entries:
        cue_path = os.path.join(output_dir, f"{_safe_stem(disc.album_title)}.cue")
        write_cue_sheet(
            cue_path,
            album_title=disc.album_title,
            album_artist=disc.album_artist,
            year=disc.year,
            track_files=cue_entries,
            genre=disc.genre,
        )

    if emit:
        emit(1.0, f"Exported {len(wav_files)} Red Book CD track(s).", force=True)

    return {
        "wav_files": wav_files,
        "cue_path": cue_path,
        "downmixed": downmixed,
        "effective_gain_db": round(eff_gain_db, 2),
        "album_true_peak_dbfs": round(20.0 * math.log10(max_album_tp), 2) if max_album_tp > 1e-12 else -120.0,
        "total_sectors": total_sectors,
    }


def export_files_to_redbook_cd(
    paths: List[str],
    output_dir: str,
    album_title: str = "",
    album_artist: str = "",
    gain_db: float = 6.0,
    dither_mode: str = "tpdf",
    clip_guard: str = "auto_safe",
    generate_cue: bool = True,
    progress_cb=None,
    cancel_event=None,
    workers: int = 0,
) -> Dict[str, object]:
    """Export `.dsf`, `.dff`, `.wv`, PCM files, or an SACD `.iso` to Red Book Audio CD WAVs + CUE."""
    if not paths:
        raise ValueError("No input files provided for Red Book CD export.")
    if len(paths) == 1 and os.path.isfile(paths[0]) and paths[0].lower().endswith(".iso"):
        return export_sacd_iso_to_redbook_cd(
            iso_path=paths[0],
            output_dir=output_dir,
            gain_db=gain_db,
            dither_mode=dither_mode,
            clip_guard=clip_guard,
            generate_cue=generate_cue,
            progress_cb=progress_cb,
            cancel_event=cancel_event,
            workers=workers,
        )

    os.makedirs(output_dir, exist_ok=True)
    probed_list = []
    for p in paths:
        if os.path.isfile(p) and p.lower().endswith(".iso"):
            return export_sacd_iso_to_redbook_cd(
                iso_path=p,
                output_dir=output_dir,
                gain_db=gain_db,
                dither_mode=dither_mode,
                clip_guard=clip_guard,
                generate_cue=generate_cue,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
                workers=workers,
            )
        probed_list.append((p, probe_dsd_track(p)))

    eff_album = album_title or next((t.album for _, t in probed_list if t.album), "Audio CD")
    eff_artist = album_artist or next((t.album_artist or t.artist for _, t in probed_list if t.album_artist or t.artist), "Unknown Artist")
    eff_year = next((t.year for _, t in probed_list if t.year), 2026)
    eff_genre = next((t.genre for _, t in probed_list if t.genre), "")
    downmixed = any(t.channels > 2 for _, t in probed_list)

    eff_workers = _resolve_cd_workers(workers)
    total = len(probed_list)
    max_album_tp = 0.0
    temp_records = []
    wav_files: List[str] = []
    cue_entries = []
    emit = _make_throttled_progress(progress_cb)

    def _est_track_bytes(src_p: str, trk) -> float:
        sr = max(1, int(getattr(trk, "sample_rate", 2822400) or 2822400))
        dur = float(getattr(trk, "duration_sec", 0.0) or 0.0)
        if dur > 0.05:
            return max(1.0, sr * dur / 8.0)
        try:
            return float(max(1, os.path.getsize(src_p) // max(1, int(trk.channels or 2))))
        except OSError:
            return 1.0

    est_list = [_est_track_bytes(p, t) for p, t in probed_list]
    total_p1_bytes = float(max(1.0, sum(est_list)))
    done_p1_bytes = 0.0

    with tempfile.TemporaryDirectory(prefix="sacd_cdfiles_") as tmp_dir:
        for i, (src_p, trk) in enumerate(probed_list):
            if cancel_event is not None and cancel_event.is_set():
                raise CdExportCancelledError("Red Book CD export cancelled.")
            trk_base = done_p1_bytes
            trk_est = est_list[i]
            if emit:
                emit(0.85 * (trk_base / total_p1_bytes), f"Pass 1/2: Resampling {trk.title} ({i + 1}/{total})...", force=True)

            trk_done = [0.0]

            def _on_file_bytes(delta: int, _base=trk_base, _est=trk_est, _done=trk_done, _idx=i, _title=trk.title):
                _done[0] = min(_est, _done[0] + float(delta))
                if emit:
                    emit(0.85 * ((_base + _done[0]) / total_p1_bytes), f"Pass 1/2: Decimating {_title} ({_idx + 1}/{total})...")

            ext = os.path.splitext(src_p)[1].lower()
            tmp_f32 = os.path.join(tmp_dir, f"pcm_{i:03d}.f32")
            if ext in (".dsf", ".dff"):
                n_frames, tp = _decimate_dsf_or_dff_to_temp_f32(
                    src_p,
                    sample_rate=trk.sample_rate,
                    channels=trk.channels,
                    tmp_f32_path=tmp_f32,
                    start_sec=trk.start_sec,
                    end_sec=trk.end_sec,
                    cancel_event=cancel_event,
                    workers=eff_workers,
                    byte_progress_cb=_on_file_bytes if emit else None,
                )
            elif ext == ".wv":
                wvunpack = _find_wvunpack()
                tmp_dsf = os.path.join(tmp_dir, f"wv_{i:03d}.dsf")
                res = subprocess.run(
                    [wvunpack, "--dsf", "-y", "-q", src_p, "-o", tmp_dsf],
                    capture_output=True,
                    text=True,
                    creationflags=_CREATION_FLAGS,
                )
                if res.returncode != 0 or not os.path.isfile(tmp_dsf):
                    raise RuntimeError(f"Failed to unpack WavPack DSD '{os.path.basename(src_p)}': {(res.stderr or res.stdout).strip()}")
                n_frames, tp = _decimate_dsf_or_dff_to_temp_f32(
                    tmp_dsf,
                    sample_rate=trk.sample_rate,
                    channels=trk.channels,
                    tmp_f32_path=tmp_f32,
                    start_sec=trk.start_sec,
                    end_sec=trk.end_sec,
                    cancel_event=cancel_event,
                    workers=eff_workers,
                    byte_progress_cb=_on_file_bytes if emit else None,
                )
                if os.path.exists(tmp_dsf):
                    os.remove(tmp_dsf)
            else:
                n_frames, tp = _decode_pcm_file_to_temp_f32(
                    src_p, tmp_f32, start_sec=trk.start_sec, end_sec=trk.end_sec, cancel_event=cancel_event
                )
            done_p1_bytes += trk_est
            if tp > max_album_tp:
                max_album_tp = tp
            out_wav = os.path.join(output_dir, f"{i + 1:02d} - {_safe_stem(trk.title)}.wav")
            temp_records.append((i + 1, trk, tmp_f32, n_frames, out_wav))
            gc.collect()

        eff_gain_db = _compute_uniform_gain_db(gain_db, clip_guard, max_album_tp, ceiling_dbfs=-0.1)
        ditherer = RedBookDitherer(mode=dither_mode, channels=CD_CHANNELS, seed=1982)
        total_sectors = 0
        total_p2_frames = float(max(1, sum(n for _, _, _, n, _ in temp_records)))
        done_p2_frames = 0.0

        for i, (tidx, trk, tmp_f32, n_frames, out_wav) in enumerate(temp_records):
            if cancel_event is not None and cancel_event.is_set():
                raise CdExportCancelledError("Red Book CD export cancelled.")
            if emit:
                emit(
                    0.85 + 0.15 * (done_p2_frames / total_p2_frames),
                    f"Pass 2/2: Writing Red Book WAV {trk.title} ({i + 1}/{len(temp_records)}, {eff_gain_db:+.2f} dB)...",
                    force=True,
                )

            def _on_f_p2(nf: int, _title=trk.title, _idx=i, _cnt=len(temp_records)):
                nonlocal done_p2_frames
                done_p2_frames += float(nf)
                if emit:
                    emit(
                        0.85 + 0.15 * min(1.0, done_p2_frames / total_p2_frames),
                        f"Pass 2/2: Writing Red Book WAV {_title} ({_idx + 1}/{_cnt}, {eff_gain_db:+.2f} dB)...",
                    )

            written_frames = _pass2_write_wav_from_temp(
                tmp_f32,
                out_wav,
                eff_gain_db,
                clip_guard,
                ditherer,
                n_frames,
                cancel_event=cancel_event,
                frame_progress_cb=_on_f_p2 if emit else None,
            )
            if os.path.exists(tmp_f32):
                os.remove(tmp_f32)
            total_sectors += written_frames // CD_SECTOR_FRAMES
            wav_files.append(out_wav)
            cue_entries.append((
                os.path.basename(out_wav),
                tidx,
                trk.title,
                trk.artist or eff_artist,
                trk.isrc,
                trk.songwriter,
                trk.pregap_sec,
            ))
            gc.collect()

    cue_path = ""
    if generate_cue and cue_entries:
        cue_path = os.path.join(output_dir, f"{_safe_stem(eff_album)}.cue")
        write_cue_sheet(
            cue_path,
            album_title=eff_album,
            album_artist=eff_artist,
            year=eff_year,
            track_files=cue_entries,
            genre=eff_genre,
        )

    if emit:
        emit(1.0, f"Exported {len(wav_files)} Red Book CD track(s).", force=True)

    return {
        "wav_files": wav_files,
        "cue_path": cue_path,
        "downmixed": downmixed,
        "effective_gain_db": round(eff_gain_db, 2),
        "album_true_peak_dbfs": round(20.0 * math.log10(max_album_tp), 2) if max_album_tp > 1e-12 else -120.0,
        "total_sectors": total_sectors,
    }
