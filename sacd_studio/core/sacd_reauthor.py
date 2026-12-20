"""
SACD ISO Shrink & Re-authoring Engine (Streaming / Bounded-RAM).
- 1-Click DST Lossless Compression (~50% smaller ISO from uncompressed Plain DSD ISO).
- Area Strip (keep Stereo 2.0 only, or keep Multichannel only) while preserving all
  Scarlet Book disc/track metadata, ISRC codes, Songwriter/Arranger credits, and cover art.
- Fast-path lossless passthrough when stripping an already-DST area with use_dst=True.
- Streams every track directly to disk in ~13.65 s LCM-aligned chunks (~9.2 MiB stereo)
  so peak RAM stays strictly bounded (<150 MB even for 4.7 GB dual-area SACD ISOs).
"""

import ctypes
import gc
import os
import shutil
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from typing import Dict, Iterator, List, Optional

from sacd_studio.dsp.sdm_native import load_sdm_library

from sacd_studio.core.dsd_reader import DsdTrack, iter_dsf_planar_chunks
from sacd_studio.core.dst_encoder import (
    DST_CHUNK_BYTES_PER_CH,
    DST_CHUNK_QUANTA,
    _DSF_QUANTUM_FRAMES,
    _find_cladst,
    encode_planar_chunk_to_dst_frames,
    encode_planar_chunks_to_dst_frames_parallel,
)
from sacd_studio.services.tools_manager import get_parallel_workers
from sacd_studio.core.sacd_builder import (
    AREA_TOC_START_LSN,
    AREA_TOC_SECTORS,
    DSD_FRAME_BYTES_PER_CH,
    SECTOR_SIZE,
    BuildCancelledError,
    _StreamingPlainDsdSectorWriter,
    _build_area_toc,
    _build_iso9660_pvd,
    _build_iso9660_terminator,
    _build_master_text,
    _build_master_toc,
    _pack_and_write_dst_frames_streaming,
)
from sacd_studio.core.sacd_extractor import (
    SacdAreaInfo,
    SacdDiscInfo,
    SacdTrackInfo,
    _iter_raw_frames,
    _write_dff,
    find_cover_art_near,
    inspect_sacd_iso,
)

_DST_DECODE_CHUNK_FRAMES = DST_CHUNK_QUANTA * _DSF_QUANTUM_FRAMES  # 1,024 frames (~13.65 s)


def _meta_track_stub(area: SacdAreaInfo, trk: SacdTrackInfo, disc: SacdDiscInfo) -> DsdTrack:
    return DsdTrack(
        title=trk.title,
        channels=area.channels,
        sample_rate=area.sample_rate,
        sample_count=int(round(trk.duration_sec * area.sample_rate)),
        channel_data=[],
        artist=trk.performer or disc.album_artist,
        album=disc.album_title,
        album_artist=disc.album_artist,
        composer=trk.composer,
        songwriter=trk.songwriter,
        arranger=trk.arranger,
        isrc=trk.isrc,
        year=disc.year,
        genre=disc.genre,
    )


def _decode_dst_chunk_to_plain_writer(
    dst_chunk: List[bytes],
    writer: _StreamingPlainDsdSectorWriter,
    area: SacdAreaInfo,
    trk: SacdTrackInfo,
    tmp_dir: str,
) -> None:
    """Decode one small batch of DST frames via cladst and stream exact bytes into plain DSD sector writer."""
    if not dst_chunk:
        return
    cladst = _find_cladst()
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    tmp_dff = os.path.join(tmp_dir, "chunk_dec.dff")
    tmp_dsf = os.path.join(tmp_dir, "chunk_dec.dsf")
    expected_bytes_per_ch = len(dst_chunk) * DSD_FRAME_BYTES_PER_CH
    try:
        _write_dff(dst_chunk, area.channels, area.sample_rate, tmp_dff, is_dst=True)
        res = subprocess.run(
            [cladst, "-d", "-f", tmp_dff, tmp_dsf],
            capture_output=True,
            text=True,
            creationflags=creation_flags,
        )
        if res.returncode != 0 or not os.path.isfile(tmp_dsf):
            raise RuntimeError(f"DST decode failed for '{trk.title}': {(res.stderr or res.stdout).strip()}")
        try:
            os.remove(tmp_dff)
        except OSError:
            pass
        written_per_ch = 0
        for ch_chunk in iter_dsf_planar_chunks(tmp_dsf):
            if not ch_chunk:
                continue
            rem = expected_bytes_per_ch - written_per_ch
            if rem <= 0:
                break
            take = min(len(ch_chunk[0]), rem)
            if take > 0:
                writer.write_planar([c[:take] for c in ch_chunk])
                written_per_ch += take
    finally:
        for p in (tmp_dff, tmp_dsf):
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass


def _stream_repack_area(
    out_f,
    disc: SacdDiscInfo,
    area: SacdAreaInfo,
    toc1_lsn: int,
    use_dst: bool,
    step_offset: int,
    total_steps: int,
    progress_cb=None,
    cancel_event=None,
    workers: int = 1,
) -> Dict:
    meta_tracks = [_meta_track_stub(area, t, disc) for t in area.tracks]
    dummy_toc = _build_area_toc(
        area.is_multichannel,
        area.channels,
        toc1_lsn + AREA_TOC_SECTORS,
        meta_tracks,
        [0] * len(meta_tracks),
        [1] * len(meta_tracks),
        [1] * len(meta_tracks),
        disc.album_artist,
        use_dst=use_dst,
    )
    toc_sectors = len(dummy_toc) // SECTOR_SIZE
    audio_start_lsn = toc1_lsn + toc_sectors

    # Reserve TOC-1 placeholder sectors; we will seek back and overwrite once exact LSNs are known
    out_f.seek(toc1_lsn * SECTOR_SIZE)
    out_f.write(b"\x00" * (toc_sectors * SECTOR_SIZE))

    track_lsns: List[int] = []
    track_sector_lens: List[int] = []
    track_frames: List[int] = []

    cur_lsn = audio_start_lsn
    cur_frame = 0
    ch = area.channels
    n_tracks = len(area.tracks)

    with tempfile.TemporaryDirectory(prefix="sacd_reauth_") as tmp_dir:
        for idx, trk in enumerate(area.tracks):
            if cancel_event is not None and cancel_event.is_set():
                raise BuildCancelledError("Re-authoring cancelled by user.")

            verb = (
                "Copying DST"
                if (area.is_dst and use_dst)
                else ("DST-compressing" if use_dst else ("Decompressing DST" if area.is_dst else "Repacking DSD"))
            )
            est_frames = max(1, int(round(max(0.1, trk.duration_sec + trk.pregap_sec) * 75.0)))
            if progress_cb:
                progress_cb(
                    step_offset + idx,
                    total_steps,
                    f"{verb} {area.name} track {idx + 1}/{n_tracks}: {trk.title} (0%)",
                )

            frame_iter = _iter_raw_frames(disc, trk.start_lsn, trk.length_lsn)
            first_item = next(frame_iter, None)
            if first_item is None:
                raise ValueError(f"No audio frames found for track {trk.index} ({trk.title}).")
            first_frame, src_is_dst = first_item

            def _all_frames():
                yield first_frame
                for fbytes, _fdst in frame_iter:
                    yield fbytes

            _sdm_dll = load_sdm_library()
            _has_deint = bool(_sdm_dll is not None and hasattr(_sdm_dll, "sdm_deinterleave_bytes"))

            def _deinterleave_frame(fbytes: bytes) -> List[bytes]:
                usable = (len(fbytes) // ch) * ch
                if usable == 0:
                    return [b""] * ch
                per_ch = usable // ch
                if _has_deint:
                    out_bufs = [(ctypes.c_uint8 * per_ch)() for _ in range(ch)]
                    out_ptrs = (ctypes.POINTER(ctypes.c_uint8) * ch)(*out_bufs)
                    _sdm_dll.sdm_deinterleave_bytes(
                        ctypes.cast(fbytes, ctypes.POINTER(ctypes.c_uint8)),
                        ch,
                        per_ch,
                        out_ptrs,
                    )
                    return [bytes(b) for b in out_bufs]
                return [fbytes[c:usable:ch] for c in range(ch)]

            if src_is_dst and use_dst:
                # Zero-copy DST passthrough streaming
                def _iter_pass_dst() -> Iterator[bytes]:
                    done = 0
                    for fbytes in _all_frames():
                        if cancel_event is not None and (done & 63) == 0 and cancel_event.is_set():
                            raise BuildCancelledError("Re-authoring cancelled by user.")
                        done += 1
                        if progress_cb and (done & 127) == 0:
                            frac = min(0.99, done / est_frames)
                            progress_cb(
                                step_offset + idx + frac,
                                total_steps,
                                f"{verb} {area.name} track {idx + 1}/{n_tracks}: {trk.title} ({int(frac * 100)}%)",
                            )
                        yield fbytes

                slen, fcnt = _pack_and_write_dst_frames_streaming(out_f, _iter_pass_dst(), ch, cur_frame)

            elif (not src_is_dst) and use_dst:
                # Plain DSD -> DST streaming in bounded parallel LCM-aligned chunks (~9.2 MiB stereo each)
                def _iter_plain_chunks():
                    bufs = [bytearray() for _ in range(ch)]
                    done_frames = 0
                    for fbytes in _all_frames():
                        if cancel_event is not None and (done_frames & 63) == 0 and cancel_event.is_set():
                            raise BuildCancelledError("Re-authoring cancelled by user.")
                        planes = _deinterleave_frame(fbytes)
                        for c in range(ch):
                            bufs[c].extend(planes[c])
                        done_frames += 1
                        if min(len(b) for b in bufs) >= DST_CHUNK_BYTES_PER_CH:
                            chunk = [bytes(bufs[c][:DST_CHUNK_BYTES_PER_CH]) for c in range(ch)]
                            for c in range(ch):
                                del bufs[c][:DST_CHUNK_BYTES_PER_CH]
                            yield chunk, min(0.99, done_frames / est_frames)

                    rem = min(len(b) for b in bufs)
                    if rem > 0:
                        tail = [bytes(bufs[c][:rem]) for c in range(ch)]
                        for b in bufs:
                            b.clear()
                        yield tail, 0.99

                def _on_dst_chunk_prog(frac: float, _i: int = idx, _t: str = trk.title) -> None:
                    if progress_cb:
                        progress_cb(
                            step_offset + _i + min(0.99, frac),
                            total_steps,
                            f"{verb} {area.name} track {_i + 1}/{n_tracks}: {_t} ({int(frac * 100)}%)",
                        )

                slen, fcnt = _pack_and_write_dst_frames_streaming(
                    out_f,
                    encode_planar_chunks_to_dst_frames_parallel(
                        _iter_plain_chunks(),
                        sample_rate=area.sample_rate,
                        title=trk.title,
                        workers=workers,
                        progress_cb=_on_dst_chunk_prog,
                        cancel_event=cancel_event,
                    ),
                    ch,
                    cur_frame,
                )

            elif src_is_dst and (not use_dst):
                # DST -> Plain DSD streaming in bounded parallel 1,024-frame chunks (~13.65 s each)
                writer = _StreamingPlainDsdSectorWriter(out_f, ch, area.is_multichannel, cur_frame)
                batch: List[bytes] = []
                done_frames = 0
                max_dec_win = max(1, min(8, int(workers) if workers else 1))
                if max_dec_win <= 1:
                    for fbytes in _all_frames():
                        if cancel_event is not None and (done_frames & 63) == 0 and cancel_event.is_set():
                            raise BuildCancelledError("Re-authoring cancelled by user.")
                        batch.append(fbytes)
                        done_frames += 1
                        if len(batch) >= _DST_DECODE_CHUNK_FRAMES:
                            _decode_dst_chunk_to_plain_writer(batch, writer, area, trk, tmp_dir)
                            batch.clear()
                            if progress_cb:
                                frac = min(0.99, done_frames / est_frames)
                                progress_cb(
                                    step_offset + idx + frac,
                                    total_steps,
                                    f"{verb} {area.name} track {idx + 1}/{n_tracks}: {trk.title} ({int(frac * 100)}%)",
                                )
                    if batch:
                        _decode_dst_chunk_to_plain_writer(batch, writer, area, trk, tmp_dir)
                        batch.clear()
                else:
                    cladst = _find_cladst()
                    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

                    def _dec_one(seq_i: int, dst_batch: List[bytes]):
                        t_dff = os.path.join(tmp_dir, f"rd_{seq_i}.dff")
                        t_dsf = os.path.join(tmp_dir, f"rd_{seq_i}.dsf")
                        try:
                            _write_dff(dst_batch, ch, area.sample_rate, t_dff, is_dst=True)
                            res = subprocess.run(
                                [cladst, "-d", "-f", t_dff, t_dsf],
                                capture_output=True,
                                text=True,
                                creationflags=creation_flags,
                            )
                            try:
                                os.remove(t_dff)
                            except OSError:
                                pass
                            if res.returncode != 0 or not os.path.isfile(t_dsf):
                                raise RuntimeError(f"DST decode failed for '{trk.title}': {(res.stderr or res.stdout).strip()}")
                            return t_dsf, len(dst_batch) * DSD_FRAME_BYTES_PER_CH
                        except Exception:
                            for p in (t_dff, t_dsf):
                                if os.path.exists(p):
                                    try:
                                        os.remove(p)
                                    except OSError:
                                        pass
                            raise

                    def _drain_dsf_chunk(c_dsf: str, expected_bytes: int, d_frac: float) -> None:
                        try:
                            written_b = 0
                            for ch_chunk in iter_dsf_planar_chunks(c_dsf):
                                if not ch_chunk:
                                    continue
                                rem_b = expected_bytes - written_b
                                if rem_b <= 0:
                                    break
                                take_b = min(len(ch_chunk[0]), rem_b)
                                if take_b > 0:
                                    writer.write_planar([c[:take_b] for c in ch_chunk])
                                    written_b += take_b
                        finally:
                            if os.path.exists(c_dsf):
                                try:
                                    os.remove(c_dsf)
                                except OSError:
                                    pass
                        if progress_cb:
                            progress_cb(
                                step_offset + idx + min(0.99, d_frac),
                                total_steps,
                                f"{verb} {area.name} track {idx + 1}/{n_tracks}: {trk.title} ({int(d_frac * 100)}%)",
                            )

                    in_flight = []
                    seq = 0
                    with ThreadPoolExecutor(max_workers=max_dec_win) as pool:
                        try:
                            for fbytes in _all_frames():
                                if cancel_event is not None and (done_frames & 63) == 0 and cancel_event.is_set():
                                    raise BuildCancelledError("Re-authoring cancelled by user.")
                                batch.append(fbytes)
                                done_frames += 1
                                if len(batch) >= _DST_DECODE_CHUNK_FRAMES:
                                    d_frac = min(0.99, done_frames / est_frames)
                                    in_flight.append((pool.submit(_dec_one, seq, list(batch)), d_frac))
                                    seq += 1
                                    batch.clear()
                                    while len(in_flight) >= max_dec_win:
                                        fut, fr = in_flight.pop(0)
                                        c_dsf, exp_b = fut.result()
                                        _drain_dsf_chunk(c_dsf, exp_b, fr)
                            if batch:
                                in_flight.append((pool.submit(_dec_one, seq, list(batch)), 0.99))
                                batch.clear()
                            while in_flight:
                                if cancel_event is not None and cancel_event.is_set():
                                    raise BuildCancelledError("Re-authoring cancelled by user.")
                                fut, fr = in_flight.pop(0)
                                c_dsf, exp_b = fut.result()
                                _drain_dsf_chunk(c_dsf, exp_b, fr)
                        finally:
                            for fut, _fr in in_flight:
                                try:
                                    if fut.done() and not fut.exception():
                                        p, _ = fut.result()
                                        if os.path.exists(p):
                                            os.remove(p)
                                except Exception:
                                    pass
                slen, fcnt, _carry = writer.finish(keep_carry=False)

            else:
                # Plain DSD -> Plain DSD streaming
                writer = _StreamingPlainDsdSectorWriter(out_f, ch, area.is_multichannel, cur_frame)
                done_frames = 0
                for fbytes in _all_frames():
                    if cancel_event is not None and (done_frames & 63) == 0 and cancel_event.is_set():
                        raise BuildCancelledError("Re-authoring cancelled by user.")
                    writer.write_planar(_deinterleave_frame(fbytes))
                    done_frames += 1
                    if progress_cb and (done_frames & 127) == 0:
                        frac = min(0.99, done_frames / est_frames)
                        progress_cb(
                            step_offset + idx + frac,
                            total_steps,
                            f"{verb} {area.name} track {idx + 1}/{n_tracks}: {trk.title} ({int(frac * 100)}%)",
                        )
                slen, fcnt, _carry = writer.finish(keep_carry=False)

            track_lsns.append(cur_lsn)
            track_sector_lens.append(slen)
            track_frames.append(fcnt)
            cur_lsn += slen
            cur_frame += fcnt
            gc.collect()

    toc2_lsn = cur_lsn
    area_toc = _build_area_toc(
        area.is_multichannel,
        area.channels,
        audio_start_lsn,
        meta_tracks,
        track_lsns,
        track_sector_lens,
        track_frames,
        disc.album_artist,
        use_dst=use_dst,
    )
    # Write Area TOC-2 now and patch Area TOC-1 placeholder in-place
    out_f.write(area_toc)
    end_pos = out_f.tell()
    out_f.seek(toc1_lsn * SECTOR_SIZE)
    out_f.write(area_toc)
    out_f.seek(end_pos)

    return {
        "toc1_lsn": toc1_lsn,
        "toc2_lsn": toc2_lsn,
        "toc_sectors": toc_sectors,
        "next_lsn": toc2_lsn + toc_sectors,
    }


def reauthor_sacd_iso(
    src_iso_path: str,
    out_iso_path: str,
    keep_stereo: bool = True,
    keep_mch: bool = True,
    use_dst: bool = True,
    progress_cb=None,
    cancel_event=None,
    workers: int = 0,
) -> Dict:
    """
    Re-author an existing SACD ISO (DST lossless shrink and/or Stereo/Multichannel area strip)
    while preserving all Scarlet Book metadata, ISRC codes, and extended track credits.
    Streams directly to disk with bounded RAM.
    """
    eff_workers = 1 if workers == 1 else get_parallel_workers(workers)
    if os.path.abspath(src_iso_path) == os.path.abspath(out_iso_path):
        raise ValueError("Output ISO path must be different from the source ISO path.")

    disc = inspect_sacd_iso(src_iso_path)
    src_stereo = next((a for a in disc.areas if not a.is_multichannel), None)
    src_mch = next((a for a in disc.areas if a.is_multichannel), None)

    sel_stereo = src_stereo if keep_stereo else None
    sel_mch = src_mch if keep_mch else None

    if not sel_stereo and not sel_mch:
        raise ValueError("No matching audio area selected to keep in the output ISO.")

    total_steps = (len(sel_stereo.tracks) if sel_stereo else 0) + (len(sel_mch.tracks) if sel_mch else 0) + 1
    os.makedirs(os.path.dirname(os.path.abspath(out_iso_path)), exist_ok=True)

    area1 = None
    area2 = None
    step = 0
    cur_lsn = AREA_TOC_START_LSN

    try:
        with open(out_iso_path, "wb") as out:
            # Reserve ISO-9660 header, Master TOC (x3), and lead-in padding (544 sectors total)
            out.write(b"\x00" * (AREA_TOC_START_LSN * SECTOR_SIZE))

            if sel_stereo:
                area1 = _stream_repack_area(
                    out, disc, sel_stereo, cur_lsn, use_dst, step, total_steps, progress_cb, cancel_event, workers=eff_workers
                )
                cur_lsn = area1["next_lsn"]
                step += len(sel_stereo.tracks)

            if sel_mch:
                area2 = _stream_repack_area(
                    out, disc, sel_mch, cur_lsn, use_dst, step, total_steps, progress_cb, cancel_event, workers=eff_workers
                )
                cur_lsn = area2["next_lsn"]

            if cancel_event is not None and cancel_event.is_set():
                raise BuildCancelledError("Re-authoring cancelled by user.")

            total_sectors = cur_lsn
            if progress_cb:
                progress_cb(total_steps - 1, total_steps, "Finalizing Scarlet Book TOC & ISO headers...")

            pvd = _build_iso9660_pvd(disc.album_title, total_sectors)
            term = _build_iso9660_terminator()
            mtoc = _build_master_toc(
                area1["toc1_lsn"] if area1 else 0,
                area1["toc2_lsn"] if area1 else 0,
                area1["toc_sectors"] if area1 else 0,
                area2["toc1_lsn"] if area2 else 0,
                area2["toc2_lsn"] if area2 else 0,
                area2["toc_sectors"] if area2 else 0,
                disc.catalog or "SACD-0001",
                disc.year or 2026,
                disc.month or 1,
                disc.day or 1,
                genre=disc.genre,
            )
            mtext = _build_master_text(
                disc.album_title,
                disc.album_artist,
                publisher=disc.publisher,
                copyright_str=disc.copyright_str,
            )
            empty_mtext = b"SACDText" + b"\x00" * (SECTOR_SIZE - 8)
            man_sec = b"SACD_Man" + b"\x00" * (SECTOR_SIZE - 8)

            out.seek(16 * SECTOR_SIZE)
            out.write(pvd)
            out.write(term)
            out.seek(510 * SECTOR_SIZE)
            for _ in range(3):
                out.write(mtoc)
                out.write(mtext)
                for _ in range(7):
                    out.write(empty_mtext)
                out.write(man_sec)
    except Exception:
        if os.path.isfile(out_iso_path):
            try:
                os.remove(out_iso_path)
            except OSError:
                pass
        raise

    # Copy adjacent cover art if present
    cov = find_cover_art_near(src_iso_path)
    if cov and os.path.isfile(cov):
        dst_cov = os.path.join(
            os.path.dirname(os.path.abspath(out_iso_path)),
            f"Cover{os.path.splitext(cov)[1].lower()}",
        )
        if os.path.abspath(cov) != os.path.abspath(dst_cov):
            try:
                shutil.copy2(cov, dst_cov)
            except OSError:
                pass

    if progress_cb:
        progress_cb(total_steps, total_steps, "Done.")

    src_size = os.path.getsize(src_iso_path)
    out_size = os.path.getsize(out_iso_path)
    saved = src_size - out_size
    pct = (saved / src_size * 100.0) if src_size > 0 else 0.0
    areas_kept = []
    if sel_stereo:
        areas_kept.append(sel_stereo.name)
    if sel_mch:
        areas_kept.append(sel_mch.name)

    return {
        "src_size": src_size,
        "out_size": out_size,
        "saved_bytes": saved,
        "saved_pct": pct,
        "areas_kept": areas_kept,
        "use_dst": use_dst,
    }
