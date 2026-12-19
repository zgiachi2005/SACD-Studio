"""
DST (Direct Stream Transfer) encoder wrapper using cladst.exe.
Encodes any DsdTrack (2ch stereo or 4/5/6ch multichannel) into a list of raw MPEG-4 DST frames
by encoding to a temporary DST-compressed DSDIFF (.dff) and extracting its DSTF chunks.
"""

import os
import struct
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from typing import Iterator, List

from sacd_studio.core.dsd_reader import DsdTrack
from sacd_studio.services.tools_manager import find_tool_binary

_BIT_REV = bytes(int(f"{b:08b}"[::-1], 2) for b in range(256))
_DSF_BLOCK = 4096

# DSF channel_type codes: 2=Stereo, 4=Quad, 6=5ch, 7=5.1ch
_DSF_CH_TYPE = {2: 2, 4: 4, 5: 6, 6: 7}


def _find_cladst() -> str:
    found = find_tool_binary("cladst")
    if found:
        return found
    raise FileNotFoundError(
        "cladst executable not found. Run `python scripts/fetch_tools.py` or add cladst to PATH."
    )


def _write_temp_dsf(track: DsdTrack, path: str) -> None:
    ch = track.channels
    ch_type = _DSF_CH_TYPE.get(ch, ch)
    min_bytes = min(len(c) for c in track.channel_data)
    padded_bytes = ((min_bytes + _DSF_BLOCK - 1) // _DSF_BLOCK) * _DSF_BLOCK

    # Convert MSB-first planar bytes back to LSB-first 4096-byte interleaved blocks for DSF
    ch_lsb = [
        track.channel_data[c][:min_bytes].translate(_BIT_REV).ljust(padded_bytes, b"\x69")
        for c in range(ch)
    ]
    payload = bytearray()
    for off in range(0, padded_bytes, _DSF_BLOCK):
        for c in range(ch):
            payload.extend(ch_lsb[c][off : off + _DSF_BLOCK])

    data_size = 12 + len(payload)
    fmt_chunk = struct.pack(
        "<4sQIIIIIIQII",
        b"fmt ",
        52,
        1,
        0,
        ch_type,
        ch,
        track.sample_rate,
        1,
        track.sample_count,
        _DSF_BLOCK,
        0,
    )
    dsd_chunk = struct.pack("<4sQQQ", b"DSD ", 28, 28 + 52 + data_size, 0)
    data_hdr = struct.pack("<4sQ", b"data", data_size)
    with open(path, "wb") as f:
        f.write(dsd_chunk + fmt_chunk + data_hdr + payload)


def iter_dst_frames_from_dff(path: str) -> Iterator[bytes]:
    """Stream raw DSTF frame payloads from a DST-compressed DSDIFF (.dff) file."""
    yielded = 0
    file_sz = os.path.getsize(path)
    if file_sz <= 32 * 1024 * 1024:
        with open(path, "rb") as f:
            data = f.read()
        if len(data) < 16 or data[:4] != b"FRM8":
            raise ValueError("Invalid DST DFF output from cladst (missing FRM8).")
        if data[12:16] != b"DSD ":
            raise ValueError("Invalid DST DFF output from cladst (missing DSD ).")
        pos = 16
        total = len(data)
        while pos + 12 <= total:
            ck_id = data[pos : pos + 4]
            ck_size = struct.unpack_from(">Q", data, pos + 4)[0]
            pos += 12
            if ck_id == b"DST ":
                dst_end = min(total, pos + ck_size)
                while pos + 12 <= dst_end:
                    sub_id = data[pos : pos + 4]
                    sub_size = struct.unpack_from(">Q", data, pos + 4)[0]
                    pos += 12
                    if sub_id == b"DSTF":
                        end_p = pos + sub_size
                        if end_p > total:
                            break
                        yielded += 1
                        yield data[pos:end_p]
                        pos = end_p + (sub_size & 1)
                    else:
                        pos += sub_size + (sub_size & 1)
                break
            pos += ck_size + (ck_size & 1)
        if yielded == 0:
            raise ValueError("No DSTF frames found in cladst output.")
        return

    with open(path, "rb") as f:
        if f.read(4) != b"FRM8":
            raise ValueError("Invalid DST DFF output from cladst (missing FRM8).")
        _form_size = struct.unpack(">Q", f.read(8))[0]
        if f.read(4) != b"DSD ":
            raise ValueError("Invalid DST DFF output from cladst (missing DSD ).")

        while True:
            hdr = f.read(12)
            if len(hdr) < 12:
                break
            ck_id = hdr[:4]
            ck_size = struct.unpack(">Q", hdr[4:12])[0]
            if ck_id == b"DST ":
                dst_end = f.tell() + ck_size
                while f.tell() < dst_end:
                    sub = f.read(12)
                    if len(sub) < 12:
                        break
                    sub_id = sub[:4]
                    sub_size = struct.unpack(">Q", sub[4:12])[0]
                    if sub_id == b"DSTF":
                        payload = f.read(sub_size)
                        if sub_size % 2 == 1:
                            f.read(1)
                        yielded += 1
                        yield payload
                    else:
                        f.seek(sub_size + (sub_size % 2), os.SEEK_CUR)
                break
            else:
                f.seek(ck_size + (ck_size % 2), os.SEEK_CUR)

    if yielded == 0:
        raise ValueError("No DSTF frames found in cladst output.")


def _extract_dst_frames_from_dff(path: str) -> List[bytes]:
    """Parse a DST-compressed DSDIFF (.dff) and return all raw DSTF frame payloads."""
    return list(iter_dst_frames_from_dff(path))


_DSF_FRAME_BYTES_PER_CH = 4704  # 2822400 / 8 / 75
_DSF_QUANTUM_BLOCKS = 147  # lcm(4096, 4704) / 4096
_DSF_QUANTUM_FRAMES = 128  # lcm(4096, 4704) / 4704
_DSF_QUANTUM_BYTES_PER_CH = _DSF_QUANTUM_BLOCKS * _DSF_BLOCK  # 602,112 B/ch (~1.7067 s)
DST_CHUNK_QUANTA = 8  # 1,024 DST frames (~13.65 s, ~9.2 MiB stereo, ~27.5 MiB 5.1ch)
DST_CHUNK_BYTES_PER_CH = DST_CHUNK_QUANTA * _DSF_QUANTUM_BYTES_PER_CH


def _read_dsf_header(path: str):
    """Parse DSF header and return (channels, ch_type, sample_rate, sample_count, block_size, data_offset, data_payload_bytes)."""
    with open(path, "rb") as f:
        dsd_id, dsd_size = struct.unpack("<4sQ", f.read(12))
        if dsd_id != b"DSD " or dsd_size < 28:
            raise ValueError(f"Invalid DSF file: {path}")
        f.read(dsd_size - 12)  # total_size + metadata_offset

        fmt_id, fmt_size = struct.unpack("<4sQ", f.read(12))
        if fmt_id != b"fmt " or fmt_size < 52:
            raise ValueError(f"Invalid DSF fmt chunk: {path}")
        _fmt_ver, _fmt_id, ch_type, channels, sample_rate, _bps, sample_count, block_size, _rsv = struct.unpack(
            "<IIIIIIQII", f.read(40)
        )
        if fmt_size > 52:
            f.seek(fmt_size - 52, os.SEEK_CUR)

        data_id, data_size = struct.unpack("<4sQ", f.read(12))
        if data_id != b"data" or data_size < 12:
            raise ValueError(f"Invalid DSF data chunk: {path}")
        data_offset = f.tell()
        return channels, ch_type, sample_rate, sample_count, block_size, data_offset, data_size - 12


def _write_dsf_header(f, channels: int, ch_type: int, sample_rate: int, sample_count: int, data_payload_bytes: int) -> None:
    data_size = 12 + data_payload_bytes
    fmt_chunk = struct.pack(
        "<4sQIIIIIIQII",
        b"fmt ",
        52,
        1,
        0,
        ch_type,
        channels,
        sample_rate,
        1,
        sample_count,
        _DSF_BLOCK,
        0,
    )
    dsd_chunk = struct.pack("<4sQQQ", b"DSD ", 28, 28 + 52 + data_size, 0)
    data_hdr = struct.pack("<4sQ", b"data", data_size)
    f.write(dsd_chunk)
    f.write(fmt_chunk)
    f.write(data_hdr)


def encode_planar_chunk_to_dst_frames(
    ch_msb_bytes: List[bytes],
    sample_rate: int = 2822400,
    title: str = "",
    tmp_dir: str = "",
) -> Iterator[bytes]:
    """
    Encode one planar MSB-first DSD64 chunk into DSTF frame payloads using a small temp DSF/DFF pair.
    Callers should pass exact multiples of DST_CHUNK_BYTES_PER_CH (or 4704 B/ch) for non-final chunks
    so zero silence padding is introduced between chunks.
    """
    ch = len(ch_msb_bytes)
    if ch == 0:
        return
    min_bytes = min(len(c) for c in ch_msb_bytes)
    if min_bytes == 0:
        return
    ch_type = _DSF_CH_TYPE.get(ch, ch)
    padded_bytes = ((min_bytes + _DSF_BLOCK - 1) // _DSF_BLOCK) * _DSF_BLOCK
    sample_count = min_bytes * 8

    # Manage own temp dir only if caller didn't supply one
    owned_ctx = tempfile.TemporaryDirectory(prefix="sacd_dstc_") if not tmp_dir else None
    work_dir = owned_ctx.__enter__() if owned_ctx is not None else tmp_dir
    in_dsf = os.path.join(work_dir, "chunk.dsf")
    out_dff = os.path.join(work_dir, "chunk.dff")
    try:
        ch_lsb = [
            ch_msb_bytes[c][:min_bytes].translate(_BIT_REV).ljust(padded_bytes, b"\x69")
            for c in range(ch)
        ]
        with open(in_dsf, "wb") as f:
            _write_dsf_header(f, ch, ch_type, sample_rate, sample_count, padded_bytes * ch)
            for off in range(0, padded_bytes, _DSF_BLOCK):
                for c in range(ch):
                    f.write(ch_lsb[c][off : off + _DSF_BLOCK])
        del ch_lsb
        encode_dsf_file_to_dst_dff(in_dsf, out_dff, title=title)
        try:
            os.remove(in_dsf)
        except OSError:
            pass
        yield from iter_dst_frames_from_dff(out_dff)
    finally:
        for p in (in_dsf, out_dff):
            if os.path.exists(p):
                try:
                    os.remove(p)
                except OSError:
                    pass
        if owned_ctx is not None:
            owned_ctx.__exit__(None, None, None)


def iter_dst_frames_from_dsf_chunked(
    in_dsf: str,
    title: str = "",
    chunk_quanta: int = DST_CHUNK_QUANTA,
    progress_cb=None,
    cancel_event=None,
    workers: int = 1,
) -> Iterator[bytes]:
    """
    Encode a DSF file to DSTF frame payloads with strictly bounded RAM & temp disk usage.
    Slices the raw DSF data stream on exact LCM(4096, 4704) = 602,112 B/ch boundaries
    so cladst only processes ~13.65 s (~9.2 MiB stereo) per chunk with bit-exact frame continuity.
    When `workers > 1`, encodes up to `min(workers, 8)` small chunks concurrently in a bounded window.
    """
    channels, ch_type, sample_rate, sample_count, block_size, data_offset, data_payload_bytes = _read_dsf_header(in_dsf)
    quanta = max(1, int(chunk_quanta))
    chunk_bytes_per_ch = quanta * _DSF_QUANTUM_BYTES_PER_CH
    total_bytes_per_ch = data_payload_bytes // max(1, channels)

    # Small file or non-standard block size: single invocation
    if block_size != _DSF_BLOCK or total_bytes_per_ch <= chunk_bytes_per_ch:
        with tempfile.TemporaryDirectory(prefix="sacd_dst1_") as td:
            out_dff = os.path.join(td, "out.dff")
            encode_dsf_file_to_dst_dff(in_dsf, out_dff, title=title)
            yield from iter_dst_frames_from_dff(out_dff)
        if progress_cb:
            progress_cb(1.0)
        return

    chunk_payload_bytes = chunk_bytes_per_ch * channels
    total_sample_bits = sample_count
    bits_per_chunk = chunk_bytes_per_ch * 8
    max_win = max(1, min(8, int(workers) if workers else 1))

    def _encode_one_chunk(sub_dsf: str, sub_dff: str) -> str:
        encode_dsf_file_to_dst_dff(sub_dsf, sub_dff, title=title)
        try:
            os.remove(sub_dsf)
        except OSError:
            pass
        return sub_dff

    def _drain_dff(sub_dff: str) -> Iterator[bytes]:
        try:
            yield from iter_dst_frames_from_dff(sub_dff)
        finally:
            if os.path.exists(sub_dff):
                try:
                    os.remove(sub_dff)
                except OSError:
                    pass

    remaining_payload = data_payload_bytes
    remaining_bits = total_sample_bits
    done_payload = 0
    seq = 0

    with tempfile.TemporaryDirectory(prefix="sacd_dstk_") as td, open(in_dsf, "rb") as src_f:
        src_f.seek(data_offset)
        if max_win <= 1:
            while remaining_payload > 0:
                if cancel_event is not None and cancel_event.is_set():
                    raise RuntimeError("DST encoding cancelled by user.")
                take_payload = min(chunk_payload_bytes, remaining_payload)
                is_last = (take_payload == remaining_payload)
                take_bits = remaining_bits if is_last else min(bits_per_chunk, remaining_bits)
                sub_dsf = os.path.join(td, f"sub_{seq}.dsf")
                sub_dff = os.path.join(td, f"sub_{seq}.dff")
                seq += 1
                try:
                    with open(sub_dsf, "wb") as out_s:
                        _write_dsf_header(out_s, channels, ch_type, sample_rate, take_bits, take_payload)
                        left = take_payload
                        while left > 0:
                            buf = src_f.read(min(4 * 1024 * 1024, left))
                            if not buf:
                                break
                            out_s.write(buf)
                            left -= len(buf)
                    _encode_one_chunk(sub_dsf, sub_dff)
                    yield from _drain_dff(sub_dff)
                finally:
                    for p in (sub_dsf, sub_dff):
                        if os.path.exists(p):
                            try:
                                os.remove(p)
                            except OSError:
                                pass
                remaining_payload -= take_payload
                remaining_bits = max(0, remaining_bits - take_bits)
                done_payload += take_payload
                if progress_cb and data_payload_bytes > 0:
                    progress_cb(min(1.0, done_payload / data_payload_bytes))
            return

        # Bounded sliding window of parallel cladst subprocesses on small chunks
        in_flight: List[tuple] = []
        with ThreadPoolExecutor(max_workers=max_win) as pool:
            try:
                while remaining_payload > 0:
                    if cancel_event is not None and cancel_event.is_set():
                        raise RuntimeError("DST encoding cancelled by user.")
                    take_payload = min(chunk_payload_bytes, remaining_payload)
                    is_last = (take_payload == remaining_payload)
                    take_bits = remaining_bits if is_last else min(bits_per_chunk, remaining_bits)
                    sub_dsf = os.path.join(td, f"sub_{seq}.dsf")
                    sub_dff = os.path.join(td, f"sub_{seq}.dff")
                    seq += 1
                    with open(sub_dsf, "wb") as out_s:
                        _write_dsf_header(out_s, channels, ch_type, sample_rate, take_bits, take_payload)
                        left = take_payload
                        while left > 0:
                            buf = src_f.read(min(4 * 1024 * 1024, left))
                            if not buf:
                                break
                            out_s.write(buf)
                            left -= len(buf)
                    in_flight.append((pool.submit(_encode_one_chunk, sub_dsf, sub_dff), sub_dsf, sub_dff, take_payload))
                    remaining_payload -= take_payload
                    remaining_bits = max(0, remaining_bits - take_bits)
                    while len(in_flight) >= max_win:
                        fut, _s_dsf, _s_dff, tp = in_flight.pop(0)
                        dff_path = fut.result()
                        yield from _drain_dff(dff_path)
                        done_payload += tp
                        if progress_cb and data_payload_bytes > 0:
                            progress_cb(min(1.0, done_payload / data_payload_bytes))
                while in_flight:
                    if cancel_event is not None and cancel_event.is_set():
                        raise RuntimeError("DST encoding cancelled by user.")
                    fut, _s_dsf, _s_dff, tp = in_flight.pop(0)
                    dff_path = fut.result()
                    yield from _drain_dff(dff_path)
                    done_payload += tp
                    if progress_cb and data_payload_bytes > 0:
                        progress_cb(min(1.0, done_payload / data_payload_bytes))
            finally:
                for _fut, s_dsf, s_dff, _tp in in_flight:
                    for p in (s_dsf, s_dff):
                        if os.path.exists(p):
                            try:
                                os.remove(p)
                            except OSError:
                                pass


def encode_planar_chunks_to_dst_frames_parallel(
    chunk_iter: Iterator[tuple],
    sample_rate: int = 2822400,
    title: str = "",
    workers: int = 1,
    progress_cb=None,
    cancel_event=None,
) -> Iterator[bytes]:
    """
    Encode an iterator of `(ch_msb_bytes, progress_frac)` planar DSD chunks into DSTF frames
    using a bounded parallel sliding window of up to `min(workers, 8)` chunks.
    Strictly preserves frame order and deletes temp files immediately after yielding.
    """
    max_win = max(1, min(8, int(workers) if workers else 1))
    with tempfile.TemporaryDirectory(prefix="sacd_dstp_") as td:
        if max_win <= 1:
            for ch_msb_bytes, frac in chunk_iter:
                if cancel_event is not None and cancel_event.is_set():
                    raise RuntimeError("DST encoding cancelled by user.")
                yield from encode_planar_chunk_to_dst_frames(
                    ch_msb_bytes,
                    sample_rate=sample_rate,
                    title=title,
                    tmp_dir=td,
                )
                del ch_msb_bytes
                if progress_cb is not None and frac is not None:
                    progress_cb(frac)
            return

        def _write_and_encode(seq_idx: int, ch_msb_bytes: List[bytes]) -> str:
            ch = len(ch_msb_bytes)
            min_bytes = min(len(c) for c in ch_msb_bytes)
            ch_type = _DSF_CH_TYPE.get(ch, ch)
            padded_bytes = ((min_bytes + _DSF_BLOCK - 1) // _DSF_BLOCK) * _DSF_BLOCK
            sample_count = min_bytes * 8
            in_dsf = os.path.join(td, f"p_{seq_idx}.dsf")
            out_dff = os.path.join(td, f"p_{seq_idx}.dff")
            try:
                ch_lsb = [
                    ch_msb_bytes[c][:min_bytes].translate(_BIT_REV).ljust(padded_bytes, b"\x69")
                    for c in range(ch)
                ]
                with open(in_dsf, "wb") as f:
                    _write_dsf_header(f, ch, ch_type, sample_rate, sample_count, padded_bytes * ch)
                    for off in range(0, padded_bytes, _DSF_BLOCK):
                        for c in range(ch):
                            f.write(ch_lsb[c][off : off + _DSF_BLOCK])
                del ch_lsb
                encode_dsf_file_to_dst_dff(in_dsf, out_dff, title=title)
                try:
                    os.remove(in_dsf)
                except OSError:
                    pass
                return out_dff
            except Exception:
                for p in (in_dsf, out_dff):
                    if os.path.exists(p):
                        try:
                            os.remove(p)
                        except OSError:
                            pass
                raise

        def _drain(dff_path: str) -> Iterator[bytes]:
            try:
                yield from iter_dst_frames_from_dff(dff_path)
            finally:
                if os.path.exists(dff_path):
                    try:
                        os.remove(dff_path)
                    except OSError:
                        pass

        in_flight: List[tuple] = []
        seq = 0
        with ThreadPoolExecutor(max_workers=max_win) as pool:
            try:
                for ch_msb_bytes, frac in chunk_iter:
                    if cancel_event is not None and cancel_event.is_set():
                        raise RuntimeError("DST encoding cancelled by user.")
                    if not ch_msb_bytes or min(len(c) for c in ch_msb_bytes) == 0:
                        continue
                    fut = pool.submit(_write_and_encode, seq, ch_msb_bytes)
                    in_flight.append((fut, frac))
                    seq += 1
                    while len(in_flight) >= max_win:
                        done_fut, done_frac = in_flight.pop(0)
                        yield from _drain(done_fut.result())
                        if progress_cb is not None and done_frac is not None:
                            progress_cb(done_frac)
                while in_flight:
                    if cancel_event is not None and cancel_event.is_set():
                        raise RuntimeError("DST encoding cancelled by user.")
                    done_fut, done_frac = in_flight.pop(0)
                    yield from _drain(done_fut.result())
                    if progress_cb is not None and done_frac is not None:
                        progress_cb(done_frac)
            finally:
                for done_fut, _done_frac in in_flight:
                    try:
                        if done_fut.done() and not done_fut.exception():
                            p = done_fut.result()
                            if os.path.exists(p):
                                os.remove(p)
                    except Exception:
                        pass


def encode_dsf_file_to_dst_dff(in_dsf: str, out_dff: str, title: str = "") -> str:
    """Encode an existing DSF file on disk to a DST-compressed DSDIFF (.dff) file via cladst."""
    cladst = _find_cladst()
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    res = subprocess.run(
        [cladst, "-f", in_dsf, out_dff],
        capture_output=True,
        text=True,
        creationflags=creation_flags,
    )
    if res.returncode != 0 or not os.path.isfile(out_dff):
        err = (res.stderr or res.stdout or "").strip()
        label = title or os.path.basename(in_dsf)
        raise RuntimeError(f"DST encoding failed for '{label}': {err}")
    return out_dff


def encode_track_to_dst(track: DsdTrack) -> List[bytes]:
    """Encode a DsdTrack into a list of raw DST frames using chunked cladst encoding."""
    with tempfile.TemporaryDirectory(prefix="sacd_dst_") as tmpdir:
        in_dsf = os.path.join(tmpdir, "input.dsf")
        _write_temp_dsf(track, in_dsf)
        return list(iter_dst_frames_from_dsf_chunked(in_dsf, title=track.title))
