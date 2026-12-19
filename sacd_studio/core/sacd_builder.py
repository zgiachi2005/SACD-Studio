"""
SACD Scarlet Book ISO Builder.
Supports:
- 2-Channel Stereo (TWOCHTOC, Area 1, Plain DSD64 3-in-14)
- Multichannel 4.0 / 5.0 / 5.1 (MULCHTOC, Area 2, Uncompressed DSD64)
- Dual-area SACD (both Stereo Area 1 and Multichannel Area 2 in one ISO)
Generates a 2,048-byte/sector SACD ISO image from .dsf, .dff, or .wv tracks.
"""

import ctypes
import gc
import os
import re
import struct
import subprocess
import tempfile
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from typing import Iterator, List, Optional, Tuple

import numpy as np

from sacd_studio.core.dsd_reader import (
    DsdTrack,
    StreamingDsdModulator,
    StreamingDsfWriter,
    _find_wvunpack,
    _measure_file_lufs,
    _write_dsd64_dsf_from_track,
    iter_dff_planar_chunks,
    iter_dsf_planar_chunks,
    iter_pcm_float32_chunks,
    iter_pcm_modulated_dsd_chunks,
    load_dsd_track,
    load_pcm_float32,
    modulate_pcm_to_dsd,
)
from sacd_studio.core.dst_encoder import (
    DST_CHUNK_BYTES_PER_CH,
    encode_dsf_file_to_dst_dff,
    encode_planar_chunk_to_dst_frames,
    encode_planar_chunks_to_dst_frames_parallel,
    encode_track_to_dst,
    iter_dst_frames_from_dff,
    iter_dst_frames_from_dsf_chunked,
)
from sacd_studio.dsp.loudness import LoudnessInfo, compute_album_lufs
from sacd_studio.dsp.mastering import (
    compute_target_lufs_gain_db,
    deemphasis_ffmpeg_filter,
    should_apply_hdcd,
)
from sacd_studio.dsp.sdm_native import load_sdm_library
from sacd_studio.services.tools_manager import find_tool_binary, get_parallel_workers

SECTOR_SIZE = 2048
DSD_FRAME_BYTES_PER_CH = 4704  # 2822400 / 8 / 75 = 4704 bytes/ch per 1/75s frame
SECTOR_AUDIO_BYTES = 2016      # Fits cleanly in 2048 B with header & padding

AREA_TOC_START_LSN = 544
AREA_TOC_SECTORS = 8  # +0 TOC, +1 TRL1, +2 TRL2, +3..4 IGL, +5..7 SACDTTxt (matches Moondance.iso)

DATA_TYPE_AUDIO = 2
FRAME_FORMAT_FLEXIBLE = 0      # Used for multichannel uncompressed/flexible streams
FRAME_FORMAT_DSD_3_IN_14 = 2   # Fixed 2-channel stereo plain DSD (3 frames in 14 sectors)

# Scarlet Book Genre Table 1 (General)
SCARLETBOOK_GENRES = {
    "": 0,
    "not specified": 0,
    "adult contemporary": 2,
    "alternative": 3,
    "alternative rock": 3,
    "children": 4,
    "classical": 5,
    "christian": 6,
    "country": 7,
    "dance": 8,
    "easy listening": 9,
    "folk": 11,
    "gospel": 12,
    "hip hop": 13,
    "hip-hop": 13,
    "jazz": 14,
    "latin": 15,
    "musical": 16,
    "new age": 17,
    "opera": 18,
    "pop": 20,
    "pop music": 20,
    "rap": 21,
    "reggae": 22,
    "rock": 23,
    "rock music": 23,
    "r&b": 24,
    "rhythm & blues": 24,
    "sound effects": 25,
    "spoken word": 26,
    "blues": 28,
    "electronic": 29,
    "soundtrack": 16,
}

GENRE_CHOICES = [
    "Not Specified",
    "Rock Music",
    "Pop Music",
    "Jazz",
    "Classical",
    "Electronic",
    "Blues",
    "Folk",
    "Country",
    "Rhythm & Blues",
    "Hip Hop",
    "Alternative Rock",
    "New Age",
    "Opera",
    "Reggae",
    "Latin",
    "Dance",
    "Easy Listening",
    "Gospel",
    "Spoken Word",
]


class BuildCancelledError(Exception):
    pass


def _genre_index(name: str) -> int:
    key = (name or "").strip().lower()
    if key in SCARLETBOOK_GENRES:
        return SCARLETBOOK_GENRES[key]
    for k, idx in SCARLETBOOK_GENRES.items():
        if k and k in key:
            return idx
    return 0


_GENRE_INDEX_TO_NAME = {
    0: "Not Specified",
    2: "Adult Contemporary",
    3: "Alternative Rock",
    4: "Children",
    5: "Classical",
    6: "Christian",
    7: "Country",
    8: "Dance",
    9: "Easy Listening",
    11: "Folk",
    12: "Gospel",
    13: "Hip Hop",
    14: "Jazz",
    15: "Latin",
    16: "Musical",
    17: "New Age",
    18: "Opera",
    20: "Pop Music",
    21: "Rap",
    22: "Reggae",
    23: "Rock Music",
    24: "Rhythm & Blues",
    25: "Sound Effects",
    26: "Spoken Word",
    28: "Blues",
    29: "Electronic",
}


def genre_name_from_index(idx: int) -> str:
    return _GENRE_INDEX_TO_NAME.get(idx, f"Genre #{idx}" if idx else "Not Specified")


def _frames_to_msf(frames: int) -> Tuple[int, int, int]:
    f = frames % 75
    total_sec = frames // 75
    s = total_sec % 60
    m = total_sec // 60
    return m, s, f


def _loudspeaker_byte(channels: int) -> int:
    # Big-endian bitfield: loudspeaker_config (top 5 bits) | extra_settings (bottom 3 bits)
    if channels == 2:
        return 0 << 3
    elif channels == 5:
        return 3 << 3  # ITU-R BS.775 5-channel (L, R, C, Ls, Rs)
    elif channels == 6:
        return 4 << 3  # ITU-R BS.775 5.1-channel (L, R, C, LFE, Ls, Rs)
    elif channels == 4:
        return (3 << 3) | 1
    raise ValueError(f"Unsupported channel count: {channels} (supported: 2, 4, 5, 6)")


def _build_iso9660_pvd(volume_id: str, total_sectors: int) -> bytes:
    pvd = bytearray(SECTOR_SIZE)
    pvd[0] = 1
    pvd[1:6] = b"CD001"
    pvd[6] = 1
    vol_bytes = volume_id.upper().encode("ascii", errors="replace")[:32].ljust(32, b" ")
    pvd[40:72] = vol_bytes
    struct.pack_into("<I", pvd, 80, total_sectors)
    struct.pack_into(">I", pvd, 84, total_sectors)
    struct.pack_into("<H", pvd, 120, 1)
    struct.pack_into(">H", pvd, 122, 1)
    struct.pack_into("<H", pvd, 124, 1)
    struct.pack_into(">H", pvd, 126, 1)
    struct.pack_into("<H", pvd, 128, SECTOR_SIZE)
    struct.pack_into(">H", pvd, 130, SECTOR_SIZE)
    return bytes(pvd)


def _build_iso9660_terminator() -> bytes:
    term = bytearray(SECTOR_SIZE)
    term[0] = 255
    term[1:6] = b"CD001"
    term[6] = 1
    return bytes(term)


def _build_master_toc(
    area1_toc1: int,
    area1_toc2: int,
    area1_size: int,
    area2_toc1: int,
    area2_toc2: int,
    area2_size: int,
    catalog: str,
    year: int,
    month: int,
    day: int,
    genre: str = "",
) -> bytes:
    mtoc = bytearray(SECTOR_SIZE)
    mtoc[0:8] = b"SACDMTOC"
    mtoc[8] = 1
    mtoc[9] = 20
    struct.pack_into(">HH", mtoc, 0x10, 1, 1)
    cat_b = catalog.encode("ascii", errors="replace")[:16].ljust(16, b" ")
    mtoc[0x18:0x28] = cat_b
    g_idx = _genre_index(genre)
    genre_bytes = bytes([1 if g_idx else 0, 0, 0, g_idx])
    mtoc[0x28:0x2C] = genre_bytes
    struct.pack_into(">IIII", mtoc, 0x40, area1_toc1, area1_toc2, area2_toc1, area2_toc2)
    struct.pack_into(">HH", mtoc, 0x54, area1_size, area2_size)
    mtoc[0x58:0x68] = cat_b
    mtoc[0x68:0x6C] = genre_bytes
    struct.pack_into(">HBB", mtoc, 0x78, year, month, day)
    mtoc[0x80] = 1
    mtoc[0x88:0x8B] = b"en\x07"  # UTF-8 (charset 7)
    return bytes(mtoc)


def _build_master_text(album_title: str, album_artist: str, publisher: str = "", copyright_str: str = "") -> bytes:
    buf = bytearray(SECTOR_SIZE)
    buf[0:8] = b"SACDText"
    entries = [
        (0x10, album_title),
        (0x12, album_artist),
        (0x14, publisher),
        (0x16, copyright_str),
        (0x20, album_title),
        (0x22, album_artist),
        (0x24, publisher),
        (0x26, copyright_str),
    ]
    cursor = 0x40
    for ptr_off, text in entries:
        if text:
            struct.pack_into(">H", buf, ptr_off, cursor)
            encoded = text.encode("utf-8", errors="replace") + b"\x00"
            if cursor + len(encoded) <= SECTOR_SIZE:
                buf[cursor : cursor + len(encoded)] = encoded
                cursor += len(encoded)
    return bytes(buf)


def _make_audio_sector(
    packets: List[Tuple[bool, bytes]],
    frame_timecodes: List[Tuple[int, int, int]],
    dst_encoded: bool = False,
    frame_extra_bytes: Optional[List[int]] = None,
) -> bytes:
    """Build a 2048-byte SACD audio sector (plain DSD or DST-compressed)."""
    sector = bytearray(SECTOR_SIZE)
    p_cnt = len(packets)
    f_cnt = len(frame_timecodes)
    sector[0] = ((p_cnt & 0x7) << 5) | ((f_cnt & 0x7) << 2) | (1 if dst_encoded else 0)
    pos = 1

    for frame_start, payload in packets:
        plen = len(payload)
        word = ((1 if frame_start else 0) << 15) | (DATA_TYPE_AUDIO << 11) | (plen & 0x7FF)
        struct.pack_into(">H", sector, pos, word)
        pos += 2

    for idx, (m, s, f) in enumerate(frame_timecodes):
        sector[pos] = m
        sector[pos + 1] = s
        sector[pos + 2] = f
        pos += 3
        if dst_encoded:
            sector[pos] = frame_extra_bytes[idx] if frame_extra_bytes else 0
            pos += 1

    for _, payload in packets:
        sector[pos : pos + len(payload)] = payload
        pos += len(payload)

    return bytes(sector)


def _dst_frame_extra_byte(sector_count: int, channels: int) -> int:
    # Big-endian bitfield: channel_bit_1(1b) | sector_count(5b) | channel_bit_2(1b, 6ch) | channel_bit_3(1b, 5ch)
    sc = max(1, min(31, sector_count))
    ch2 = 1 if channels == 6 else 0
    ch3 = 1 if channels == 5 else 0
    return (sc << 2) | (ch2 << 1) | ch3


def _pack_dst_frames(dst_frames: List[bytes], channels: int, start_frame_idx: int) -> Tuple[bytes, int]:
    """Pack a list of raw variable-length DST frames into 2048-byte SACD audio sectors."""
    frame_count = len(dst_frames)
    sectors = []
    frame_start_sec = [0] * frame_count
    frame_end_sec = [0] * frame_count

    cur_packets: List[Tuple[bool, bytes]] = []
    cur_frames: List[Tuple[int, int, int]] = []
    cur_fidx: List[int] = []
    cur_data_len = 0

    def header_len(p_n: int, f_n: int) -> int:
        return 1 + p_n * 2 + f_n * 4

    def flush_sector():
        nonlocal cur_packets, cur_frames, cur_fidx, cur_data_len
        if cur_packets:
            sectors.append((cur_packets, cur_frames, cur_fidx))
            cur_packets = []
            cur_frames = []
            cur_fidx = []
            cur_data_len = 0

    for fi, fdata in enumerate(dst_frames):
        tc = _frames_to_msf(start_frame_idx + fi)
        off = 0
        first = True
        while off < len(fdata):
            next_p = len(cur_packets) + 1
            next_f = len(cur_frames) + (1 if first else 0)
            avail = SECTOR_SIZE - header_len(next_p, next_f) - cur_data_len
            if next_p > 7 or next_f > 7 or avail < 16:
                flush_sector()
                continue

            take = min(avail, len(fdata) - off, 2047)
            chunk = fdata[off : off + take]
            sec_idx = len(sectors)
            if first:
                frame_start_sec[fi] = sec_idx
                cur_frames.append(tc)
                cur_fidx.append(fi)
            cur_packets.append((first, chunk))
            cur_data_len += take
            off += take
            first = False
            frame_end_sec[fi] = sec_idx

            if off < len(fdata):
                flush_sector()

    flush_sector()

    out = bytearray()
    for pkts, tcs, fidxs in sectors:
        extras = [_dst_frame_extra_byte(frame_end_sec[fi] - frame_start_sec[fi] + 1, channels) for fi in fidxs]
        out.extend(_make_audio_sector(pkts, tcs, dst_encoded=True, frame_extra_bytes=extras))

    return bytes(out), frame_count


def _pack_track_dst(track: DsdTrack, start_frame_idx: int) -> Tuple[bytes, int]:
    """Encode a DsdTrack with DST (cladst) and pack variable-length DST frames into 2048-byte sectors."""
    dst_frames = encode_track_to_dst(track)
    return _pack_dst_frames(dst_frames, track.channels, start_frame_idx)


def _interleave_frame(track: DsdTrack, frame_idx: int) -> bytes:
    ch = track.channels
    s = frame_idx * DSD_FRAME_BYTES_PER_CH
    e = s + DSD_FRAME_BYTES_PER_CH
    interleaved = bytearray(DSD_FRAME_BYTES_PER_CH * ch)
    for c in range(ch):
        chunk = track.channel_data[c][s:e].ljust(DSD_FRAME_BYTES_PER_CH, b"\x69")
        interleaved[c::ch] = chunk
    return bytes(interleaved)


def _pack_track_stereo_3_in_14(track: DsdTrack, start_frame_idx: int) -> Tuple[bytes, int]:
    """Pack a 2-channel stereo DsdTrack into 3-in-14 sectors."""
    min_len = min(len(c) for c in track.channel_data)
    raw_frames = (min_len + DSD_FRAME_BYTES_PER_CH - 1) // DSD_FRAME_BYTES_PER_CH
    frame_count = ((raw_frames + 2) // 3) * 3

    frames = [_interleave_frame(track, fr) for fr in range(frame_count)]
    out = bytearray()
    for g in range(0, frame_count, 3):
        f0, f1, f2 = frames[g], frames[g + 1], frames[g + 2]
        tc0 = _frames_to_msf(start_frame_idx + g)
        tc1 = _frames_to_msf(start_frame_idx + g + 1)
        tc2 = _frames_to_msf(start_frame_idx + g + 2)

        out.extend(_make_audio_sector([(True, f0[0:2016])], [tc0]))
        out.extend(_make_audio_sector([(False, f0[2016:4032])], []))
        out.extend(_make_audio_sector([(False, f0[4032:6048])], []))
        out.extend(_make_audio_sector([(False, f0[6048:8064])], []))
        out.extend(_make_audio_sector([(False, f0[8064:9408]), (True, f1[0:672])], [tc1]))
        out.extend(_make_audio_sector([(False, f1[672:2688])], []))
        out.extend(_make_audio_sector([(False, f1[2688:4704])], []))
        out.extend(_make_audio_sector([(False, f1[4704:6720])], []))
        out.extend(_make_audio_sector([(False, f1[6720:8736])], []))
        out.extend(_make_audio_sector([(False, f1[8736:9408]), (True, f2[0:1344])], [tc2]))
        out.extend(_make_audio_sector([(False, f2[1344:3360])], []))
        out.extend(_make_audio_sector([(False, f2[3360:5376])], []))
        out.extend(_make_audio_sector([(False, f2[5376:7392])], []))
        out.extend(_make_audio_sector([(False, f2[7392:9408])], []))

    return bytes(out), frame_count


def _pack_track_multichannel(track: DsdTrack, start_frame_idx: int) -> Tuple[bytes, int]:
    """Pack a multichannel (4/5/6ch) DsdTrack into uncompressed DSD64 audio sectors."""
    min_len = min(len(c) for c in track.channel_data)
    frame_count = (min_len + DSD_FRAME_BYTES_PER_CH - 1) // DSD_FRAME_BYTES_PER_CH
    frame_bytes = DSD_FRAME_BYTES_PER_CH * track.channels

    out = bytearray()
    for fr in range(frame_count):
        data = _interleave_frame(track, fr)
        tc = _frames_to_msf(start_frame_idx + fr)
        off = 0
        first = True
        while off < frame_bytes:
            chunk = data[off : off + SECTOR_AUDIO_BYTES]
            out.extend(_make_audio_sector([(first, chunk)], [tc] if first else []))
            off += len(chunk)
            first = False

    return bytes(out), frame_count


def _build_area_toc(
    is_multichannel: bool,
    channels: int,
    audio_start_lsn: int,
    tracks: List[DsdTrack],
    track_lsns: List[int],
    track_sector_lens: List[int],
    track_frames: List[int],
    album_artist: str,
    use_dst: bool = False,
    track_start_frames: Optional[List[int]] = None,
    track_active_frames: Optional[List[int]] = None,
) -> bytes:
    # Reserve enough sectors for SACDTTxt if there are many tracks
    ttxt_entries = bytearray()
    offsets = []
    cursor = 0x1000
    for trk in tracks:
        offsets.append(cursor)
        items = [(0x01, trk.title)]
        performer = trk.artist or album_artist
        if performer:
            items.append((0x02, performer))
        if trk.songwriter:
            items.append((0x03, trk.songwriter))
        if trk.composer:
            items.append((0x04, trk.composer))
        if trk.arranger:
            items.append((0x05, trk.arranger))
        entry = bytearray([len(items), 0, 0, 0])
        for itype, text in items:
            text_b = text.encode("utf-8", errors="replace")
            entry.extend(bytes([itype, 0x20]) + text_b + b"\x00")
            while len(entry) % 4:
                entry.append(0)
        ttxt_entries.extend(entry)
        cursor += len(entry)

    ttxt_str_sectors = max(1, (len(ttxt_entries) + SECTOR_SIZE - 1) // SECTOR_SIZE)
    toc_sectors = max(AREA_TOC_SECTORS, 5 + 2 + ttxt_str_sectors)
    toc = bytearray(toc_sectors * SECTOR_SIZE)

    # Sector +0: TWOCHTOC or MULCHTOC
    toc[0x00:0x08] = b"MULCHTOC" if is_multichannel else b"TWOCHTOC"
    toc[0x08] = 1
    toc[0x09] = 20
    struct.pack_into(">H", toc, 0x0A, toc_sectors)
    struct.pack_into(">I", toc, 0x10, 352800 * channels)
    toc[0x14] = 4  # 2.8224 MHz (DSD64)
    toc[0x15] = FRAME_FORMAT_FLEXIBLE if (is_multichannel or use_dst) else FRAME_FORMAT_DSD_3_IN_14
    toc[0x20] = channels
    toc[0x21] = _loudspeaker_byte(channels)
    toc[0x22] = channels

    total_frames = sum(track_frames)
    tm, ts, tf = _frames_to_msf(total_frames)
    toc[0x40], toc[0x41], toc[0x42] = tm, ts, tf
    toc[0x44] = 0
    toc[0x45] = len(tracks)

    audio_end_lsn = track_lsns[-1] + track_sector_lens[-1] - 1
    struct.pack_into(">II", toc, 0x48, audio_start_lsn, audio_end_lsn)
    toc[0x50] = 1
    toc[0x58:0x5B] = b"en\x07"  # UTF-8 (charset 7)
    struct.pack_into(">HHH", toc, 0x80, 5, 0, 0)

    # Sector +1: SACDTRL1
    trl1 = 1 * SECTOR_SIZE
    toc[trl1 : trl1 + 8] = b"SACDTRL1"
    for i, (lsn, slen) in enumerate(zip(track_lsns, track_sector_lens)):
        struct.pack_into(">I", toc, trl1 + 0x008 + i * 4, lsn)
        struct.pack_into(">I", toc, trl1 + 0x404 + i * 4, slen)

    # Sector +2: SACDTRL2
    trl2 = 2 * SECTOR_SIZE
    toc[trl2 : trl2 + 8] = b"SACDTRL2"
    cur_frame = 0
    for i, fcnt in enumerate(track_frames):
        s_frame = track_start_frames[i] if track_start_frames is not None else cur_frame
        d_frame = track_active_frames[i] if track_active_frames is not None else fcnt
        sm, ss, sf = _frames_to_msf(s_frame)
        dm, ds, df = _frames_to_msf(d_frame)
        toc[trl2 + 0x008 + i * 4 : trl2 + 0x00C + i * 4] = bytes([sm, ss, sf, 0])
        toc[trl2 + 0x404 + i * 4 : trl2 + 0x408 + i * 4] = bytes([dm, ds, df, 0])
        cur_frame += fcnt

    # Sector +3..+4: SACD_IGL (ISRC at +0x008, 12 bytes/track; track genre at +0xC00, 4 bytes/track)
    igl = 3 * SECTOR_SIZE
    toc[igl : igl + 8] = b"SACD_IGL"
    for i, trk in enumerate(tracks[:255]):
        isrc_clean = "".join(ch for ch in (trk.isrc or "").upper() if ch.isalnum())[:12]
        if isrc_clean:
            isrc_b = isrc_clean.encode("ascii", errors="replace").ljust(12, b" ")
            toc[igl + 0x008 + i * 12 : igl + 0x008 + (i + 1) * 12] = isrc_b
        g_idx = _genre_index(trk.genre)
        if g_idx:
            toc[igl + 0xC00 + i * 4 : igl + 0xC00 + (i + 1) * 4] = bytes([1, 0, 0, g_idx])

    # Sector +5..: SACDTTxt
    ttxt = 5 * SECTOR_SIZE
    toc[ttxt : ttxt + 8] = b"SACDTTxt"
    for i, off in enumerate(offsets):
        struct.pack_into(">H", toc, ttxt + 8 + i * 2, off)
    toc[ttxt + 0x1000 : ttxt + 0x1000 + len(ttxt_entries)] = ttxt_entries

    return bytes(toc)


def _is_pcm_file(path: str) -> bool:
    return bool(path) and os.path.splitext(path)[1].lower() in (".flac", ".wav", ".aiff", ".aif", ".m4a")


def _resolve_track_deemph(trk: DsdTrack, deemphasis_mode: str) -> bool:
    dm = (deemphasis_mode or "off").strip().lower()
    return (dm == "force") or (dm == "auto" and bool(getattr(trk, "pre_emphasis", False)))


def _measure_single_track_lufs(
    trk: DsdTrack,
    dc_block: bool = False,
    hdcd_mode: str = "off",
    deemphasis_mode: str = "off",
) -> float:
    """Measure integrated LUFS for a single DsdTrack (PCM, DSD, CUE slice, ISO track, or RAM DSD)."""
    deemph = _resolve_track_deemph(trk, deemphasis_mode)
    if trk.iso_source_path:
        from sacd_studio.core.dst_encoder import _find_cladst
        from sacd_studio.core.sacd_extractor import (
            _extract_raw_frames,
            _write_dff,
            _write_dsf_from_interleaved_frames,
            inspect_sacd_iso,
        )

        disc = inspect_sacd_iso(trk.iso_source_path)
        area = disc.areas[max(0, min(trk.iso_area_index, len(disc.areas) - 1))]
        frames, src_is_dst = _extract_raw_frames(disc, trk.iso_start_lsn, trk.iso_length_lsn)
        if not frames:
            return -70.0
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        with tempfile.TemporaryDirectory(prefix="sacd_isolufs_") as tmp:
            tmp_dsf = os.path.join(tmp, "track.dsf")
            if src_is_dst:
                cladst = _find_cladst()
                tmp_dff = os.path.join(tmp, "dst.dff")
                _write_dff(frames, area.channels, area.sample_rate, tmp_dff, is_dst=True)
                res = subprocess.run([cladst, "-d", "-f", tmp_dff, tmp_dsf], capture_output=True, text=True, creationflags=creation_flags)
                if res.returncode != 0 or not os.path.isfile(tmp_dsf):
                    raise RuntimeError(f"DST decode failed during LUFS scan: {(res.stderr or res.stdout).strip()}")
            else:
                _write_dsf_from_interleaved_frames(frames, area.channels, area.sample_rate, tmp_dsf, b"")
            return _measure_file_lufs(
                tmp_dsf,
                is_dsd=True,
                hdcd_mode="off",
                dc_block=dc_block,
                deemphasis=deemph,
                start_sec=float(getattr(trk, "start_sec", 0.0) or 0.0),
                end_sec=getattr(trk, "end_sec", None),
            )

    if trk.channel_data:
        with tempfile.TemporaryDirectory(prefix="sacd_memlufs_") as tmp:
            tmp_dsf = os.path.join(tmp, "mem.dsf")
            _write_dsd64_dsf_from_track(trk, tmp_dsf)
            return _measure_file_lufs(tmp_dsf, is_dsd=True, hdcd_mode="off", dc_block=dc_block, deemphasis=deemph)

    src = trk.source_path
    ext = os.path.splitext(src)[1].lower()
    if ext == ".wv":
        wvunpack = _find_wvunpack()
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        with tempfile.TemporaryDirectory(prefix="sacd_wvlufs_") as tmp:
            tmp_dsf = os.path.join(tmp, "unpacked.dsf")
            res = subprocess.run([wvunpack, "--dsf", "-y", "-q", src, "-o", tmp_dsf], capture_output=True, text=True, creationflags=creation_flags)
            if res.returncode != 0 or not os.path.isfile(tmp_dsf):
                raise RuntimeError(f"WavPack unpack failed during LUFS scan: {(res.stderr or res.stdout).strip()}")
            return _measure_file_lufs(
                tmp_dsf,
                is_dsd=True,
                hdcd_mode="off",
                dc_block=dc_block,
                deemphasis=deemph,
                start_sec=float(getattr(trk, "start_sec", 0.0) or 0.0),
                end_sec=getattr(trk, "end_sec", None),
            )

    is_dsd = ext in (".dsf", ".dff")
    return _measure_file_lufs(
        src,
        is_dsd=is_dsd,
        hdcd_mode="off" if is_dsd else hdcd_mode,
        dc_block=dc_block,
        deemphasis=deemph,
        start_sec=float(getattr(trk, "start_sec", 0.0) or 0.0),
        end_sec=getattr(trk, "end_sec", None),
    )


def _measure_single_track_peak_dbfs(
    trk: DsdTrack,
    dc_block: bool = False,
    hdcd_mode: str = "off",
    deemphasis_mode: str = "off",
) -> Optional[float]:
    """Measure peak amplitude (dBFS) of a PCM source track via FFmpeg volumedetect (returns None for DSD)."""
    if getattr(trk, "iso_source_path", "") or getattr(trk, "channel_data", None):
        return None
    src = trk.source_path or ""
    if not src or not os.path.isfile(src):
        return None
    ext = os.path.splitext(src)[1].lower()
    if ext in (".dsf", ".dff", ".wv"):
        return None
    ffmpeg = find_tool_binary("ffmpeg")
    if not ffmpeg:
        return None

    steps: List[str] = []
    if should_apply_hdcd(src, hdcd_mode, ffmpeg_path=ffmpeg):
        steps.append("hdcd=disable_autoconvert=0")
    if dc_block:
        steps.append("highpass=f=4:p=1")
    if _resolve_track_deemph(trk, deemphasis_mode):
        steps.append(deemphasis_ffmpeg_filter(352800.0))
    steps.append("volumedetect")

    cmd = [ffmpeg, "-v", "info"]
    start_sec = float(getattr(trk, "start_sec", 0.0) or 0.0)
    end_sec = getattr(trk, "end_sec", None)
    if start_sec > 0.0:
        cmd += ["-ss", f"{start_sec:.6f}"]
    if end_sec is not None:
        cmd += ["-to", f"{float(end_sec):.6f}"]
    cmd += ["-i", src, "-af", ",".join(steps), "-f", "null", "-"]
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    m = re.search(r"max_volume:\s*([+-]?\d+(?:\.\d+)?)\s*dB", res.stderr or "", re.IGNORECASE)
    return float(m.group(1)) if m else None


def _compute_area_auto_headroom_db(
    tracks: List[DsdTrack],
    dc_block: bool = False,
    hdcd_mode: str = "off",
    deemphasis_mode: str = "off",
    workers: int = 0,
    progress_cb=None,
    step_offset: int = 0,
    total_steps: int = 1,
    cancel_event=None,
    ceiling_dbfs: float = -6.5,
) -> float:
    """
    Scan peak amplitude across all PCM tracks in `tracks` and return one uniform
    attenuation (<= 0.0 dB) so the loudest peak in the album stays below `ceiling_dbfs`
    (-6.5 dBFS keeps 50% DSD64 modulation headroom with margin for 8x upsampling).
    """
    if not tracks:
        return 0.0
    eff_workers = 1 if workers == 1 else get_parallel_workers(workers)
    if progress_cb:
        progress_cb(step_offset, total_steps, "Scanning album peak headroom for SDM safety...")

    def _scan_pk(t: DsdTrack) -> Optional[float]:
        if cancel_event is not None and cancel_event.is_set():
            raise BuildCancelledError("Build cancelled by user.")
        return _measure_single_track_peak_dbfs(t, dc_block=dc_block, hdcd_mode=hdcd_mode, deemphasis_mode=deemphasis_mode)

    if eff_workers > 1 and len(tracks) > 1:
        with ThreadPoolExecutor(max_workers=min(eff_workers, len(tracks))) as pool:
            peaks = list(pool.map(_scan_pk, tracks))
    else:
        peaks = [_scan_pk(t) for t in tracks]

    valid = [p for p in peaks if p is not None]
    if not valid:
        return 0.0
    max_pk = max(valid)
    if max_pk <= ceiling_dbfs:
        return 0.0
    return max(-24.0, min(0.0, round(float(ceiling_dbfs) - max_pk, 2)))


def _compute_area_lufs_gains(
    tracks: List[DsdTrack],
    target_lufs: Optional[float],
    lufs_mode: str = "album",
    dc_block: bool = False,
    hdcd_mode: str = "off",
    deemphasis_mode: str = "off",
    workers: int = 0,
    progress_cb=None,
    step_offset: int = 0,
    total_steps: int = 1,
    cancel_event=None,
    gain_db: float = 0.0,
    auto_headroom: bool = False,
    pcm_gain_db: float = 0.0,
) -> List[float]:
    """Scan integrated loudness / peak headroom across `tracks` and return linear gain shifts in dB."""
    if not tracks:
        return []
    base_gain = float(gain_db or 0.0)
    pcm_extra = float(pcm_gain_db or 0.0)

    def _per_track_pcm_offset(t: DsdTrack) -> float:
        if abs(pcm_extra) < 1e-6:
            return 0.0
        if getattr(t, "iso_source_path", "") or getattr(t, "channel_data", None):
            return 0.0
        return pcm_extra if _is_pcm_file(getattr(t, "source_path", "") or "") else 0.0

    if target_lufs is None:
        if auto_headroom and abs(base_gain) < 1e-6 and abs(pcm_extra) < 1e-6:
            hr = _compute_area_auto_headroom_db(
                tracks,
                dc_block=dc_block,
                hdcd_mode=hdcd_mode,
                deemphasis_mode=deemphasis_mode,
                workers=workers,
                progress_cb=progress_cb,
                step_offset=step_offset,
                total_steps=total_steps,
                cancel_event=cancel_event,
            )
            return [hr] * len(tracks)
        return [base_gain + _per_track_pcm_offset(t) for t in tracks]

    tgt = float(target_lufs)
    eff_workers = 1 if workers == 1 else get_parallel_workers(workers)
    if progress_cb:
        progress_cb(step_offset, total_steps, f"Scanning LUFS for Target {tgt:g} LUFS ({lufs_mode})...")

    def _scan(t: DsdTrack) -> float:
        if cancel_event is not None and cancel_event.is_set():
            raise BuildCancelledError("Build cancelled by user.")
        return _measure_single_track_lufs(t, dc_block=dc_block, hdcd_mode=hdcd_mode, deemphasis_mode=deemphasis_mode)

    if eff_workers > 1 and len(tracks) > 1:
        with ThreadPoolExecutor(max_workers=min(eff_workers, len(tracks))) as pool:
            lufs_vals = list(pool.map(_scan, tracks))
    else:
        lufs_vals = [_scan(t) for t in tracks]

    if (lufs_mode or "album").strip().lower() == "track":
        return [compute_target_lufs_gain_db(v, tgt) + base_gain for v in lufs_vals]

    stats = [
        LoudnessInfo(integrated_lufs=v, loudness_range_lu=0.0, true_peak_dbfs=-1.0, replaygain_db=0.0, peak_linear=1.0)
        for v in lufs_vals
    ]
    alb_lufs = compute_album_lufs(stats)
    alb_gain = compute_target_lufs_gain_db(alb_lufs, tgt) + base_gain
    return [alb_gain] * len(tracks)


def _load_iso_source_track(
    trk: DsdTrack,
    use_dst: bool = False,
    sdm_order: str = "5th",
    sdm_dither: str = "tpdf",
    dsd_preset: str = "balanced",
    custom_profile: Optional[dict] = None,
    dc_block: bool = False,
    phase_invert: bool = False,
    channel_map: str = "default",
    workers: int = 0,
    allow_dst_passthrough: bool = True,
    pre_sdm_limiter: str = "off",
    hdcd_mode: str = "off",
    deemphasis_mode: str = "off",
    gain_db: float = 0.0,
) -> Tuple[str, object]:
    """Load an ISO-sourced track for lossless compilation / re-authoring."""
    from sacd_studio.core.dst_encoder import _find_cladst
    from sacd_studio.core.sacd_extractor import _extract_raw_frames, _write_dff, inspect_sacd_iso

    disc = inspect_sacd_iso(trk.iso_source_path)
    if not disc.areas:
        raise ValueError(f"No audio areas found in '{os.path.basename(trk.iso_source_path)}'.")
    a_idx = max(0, min(trk.iso_area_index, len(disc.areas) - 1))
    area = disc.areas[a_idx]
    frames, src_is_dst = _extract_raw_frames(disc, trk.iso_start_lsn, trk.iso_length_lsn)
    if not frames:
        raise ValueError(f"No audio frames found for ISO track '{trk.title}'.")

    deemph_active = _resolve_track_deemph(trk, deemphasis_mode)
    eff_deemph_mode = "force" if deemph_active else "off"
    has_dsp = bool(
        dc_block
        or phase_invert
        or (channel_map or "default") != "default"
        or ((pre_sdm_limiter or "off").strip().lower() != "off")
        or deemph_active
        or abs(float(gain_db or 0.0)) > 1e-6
    )
    has_trim = bool((trk.start_sec or 0.0) > 0.0 or trk.end_sec is not None)
    if src_is_dst and use_dst and allow_dst_passthrough and not has_dsp and not has_trim and (trk.pregap_sec or 0.0) <= 0.0:
        return ("dst_frames", frames)

    if src_is_dst:
        cladst = _find_cladst()
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        with tempfile.TemporaryDirectory(prefix="sacd_isrc_") as tmp:
            tmp_dff = os.path.join(tmp, "dst.dff")
            tmp_dsf = os.path.join(tmp, "dec.dsf")
            _write_dff(frames, area.channels, area.sample_rate, tmp_dff, is_dst=True)
            res = subprocess.run([cladst, "-d", "-f", tmp_dff, tmp_dsf], capture_output=True, text=True, creationflags=creation_flags)
            if res.returncode != 0 or not os.path.isfile(tmp_dsf):
                raise RuntimeError(f"DST decode failed for '{trk.title}': {(res.stderr or res.stdout).strip()}")
            loaded = load_dsd_track(
                tmp_dsf,
                start_sec=trk.start_sec,
                end_sec=trk.end_sec,
                sdm_order=sdm_order,
                sdm_dither=sdm_dither,
                dsd_preset=dsd_preset,
                custom_profile=custom_profile,
                dc_block=dc_block,
                phase_invert=phase_invert,
                channel_map=channel_map,
                workers=workers,
                pre_sdm_limiter=pre_sdm_limiter,
                hdcd_mode="off",
                deemphasis_mode=eff_deemph_mode,
                gain_db=gain_db,
            )
    else:
        raw = b"".join(frames)
        ch = area.channels
        ch_data = [raw[c::ch] for c in range(ch)]
        if has_trim and ch_data:
            s_byte = max(0, int(round((trk.start_sec or 0.0) * area.sample_rate)) // 8)
            e_byte = len(ch_data[0]) if trk.end_sec is None else max(s_byte, int(round(trk.end_sec * area.sample_rate)) // 8)
            ch_data = [c[s_byte:e_byte] for c in ch_data]
        loaded = DsdTrack(
            title=trk.title,
            channels=ch,
            sample_rate=area.sample_rate,
            sample_count=len(ch_data[0]) * 8 if ch_data else 0,
            channel_data=ch_data,
        )
        if has_dsp:
            with tempfile.TemporaryDirectory(prefix="sacd_isodsp_") as tmp:
                tmp_dsf = os.path.join(tmp, "plain.dsf")
                _write_dsd64_dsf_from_track(loaded, tmp_dsf)
                loaded = load_dsd_track(
                    tmp_dsf,
                    sdm_order=sdm_order,
                    sdm_dither=sdm_dither,
                    dsd_preset=dsd_preset,
                    custom_profile=custom_profile,
                    dc_block=dc_block,
                    phase_invert=phase_invert,
                    channel_map=channel_map,
                    workers=workers,
                    pre_sdm_limiter=pre_sdm_limiter,
                    hdcd_mode="off",
                    deemphasis_mode=eff_deemph_mode,
                    gain_db=gain_db,
                )

    loaded.title = trk.title
    loaded.artist = trk.artist
    loaded.album = trk.album
    loaded.album_artist = trk.album_artist
    loaded.composer = trk.composer
    loaded.songwriter = trk.songwriter
    loaded.arranger = trk.arranger
    loaded.isrc = trk.isrc
    loaded.year = trk.year
    loaded.genre = trk.genre
    loaded.source_path = trk.source_path or trk.iso_source_path
    loaded.pregap_sec = trk.pregap_sec
    loaded.pre_emphasis = bool(getattr(trk, "pre_emphasis", False))
    return ("dsd_track", loaded)


def _make_downmixed_stereo_tracks(
    mch_tracks: List[DsdTrack],
    progress_cb=None,
    step_offset: int = 0,
    total_steps: int = 1,
    cancel_event=None,
    gapless: bool = True,
    sdm_order: str = "5th",
    sdm_dither: str = "tpdf",
    dsd_preset: str = "balanced",
    custom_profile: Optional[dict] = None,
    dc_block: bool = False,
    phase_invert: bool = False,
    channel_map: str = "default",
    workers: int = 0,
    pre_sdm_limiter: str = "off",
    hdcd_mode: str = "off",
    deemphasis_mode: str = "off",
    target_lufs: Optional[float] = None,
    lufs_mode: str = "album",
    precomputed_gains: Optional[List[float]] = None,
    gain_db: float = 0.0,
    auto_headroom: bool = False,
    pcm_gain_db: float = 0.0,
) -> List[DsdTrack]:
    """Generate Stereo 2.0 tracks from multichannel tracks via ITU-R BS.775 downmix."""
    gains = (
        precomputed_gains
        if precomputed_gains is not None
        else _compute_area_lufs_gains(
            mch_tracks,
            target_lufs=target_lufs,
            lufs_mode=lufs_mode,
            dc_block=dc_block,
            hdcd_mode=hdcd_mode,
            deemphasis_mode=deemphasis_mode,
            workers=workers,
            progress_cb=progress_cb,
            step_offset=step_offset,
            total_steps=total_steps,
            cancel_event=cancel_event,
            gain_db=gain_db,
            auto_headroom=auto_headroom,
            pcm_gain_db=pcm_gain_db,
        )
    )
    stereo_out: List[DsdTrack] = []
    pcm_sdm_states = None
    for idx, trk in enumerate(mch_tracks):
        if cancel_event is not None and cancel_event.is_set():
            raise BuildCancelledError("Build cancelled by user.")
        if progress_cb:
            progress_cb(step_offset + idx, total_steps, f"Downmixing BS.775 Stereo track {idx + 1}/{len(mch_tracks)}: {trk.title}")
        if (trk.pregap_sec or 0.0) > 0.0:
            pcm_sdm_states = None

        trk_gain = gains[idx] if idx < len(gains) else 0.0
        deemph = _resolve_track_deemph(trk, deemphasis_mode)
        trk_de_mode = "force" if deemph else deemphasis_mode

        if trk.channel_data:
            pcm_sdm_states = None
            with tempfile.TemporaryDirectory(prefix="sacd_dmix_") as tmp:
                tmp_dsf = os.path.join(tmp, "mch.dsf")
                _write_dsd64_dsf_from_track(trk, tmp_dsf)
                st_trk = load_dsd_track(
                    tmp_dsf,
                    start_sec=trk.start_sec,
                    end_sec=trk.end_sec,
                    sdm_order=sdm_order,
                    sdm_dither=sdm_dither,
                    dsd_preset=dsd_preset,
                    custom_profile=custom_profile,
                    downmix_stereo=True,
                    dc_block=dc_block,
                    phase_invert=phase_invert,
                    channel_map=channel_map,
                    workers=workers,
                    pre_sdm_limiter=pre_sdm_limiter,
                    hdcd_mode="off",
                    deemphasis_mode=trk_de_mode,
                    gain_db=trk_gain,
                )
        elif trk.iso_source_path:
            pcm_sdm_states = None
            _kind, loaded = _load_iso_source_track(trk, use_dst=False, workers=workers)
            with tempfile.TemporaryDirectory(prefix="sacd_dmix_iso_") as tmp:
                tmp_dsf = os.path.join(tmp, "iso_mch.dsf")
                _write_dsd64_dsf_from_track(loaded, tmp_dsf)
                st_trk = load_dsd_track(
                    tmp_dsf,
                    sdm_order=sdm_order,
                    sdm_dither=sdm_dither,
                    dsd_preset=dsd_preset,
                    custom_profile=custom_profile,
                    downmix_stereo=True,
                    dc_block=dc_block,
                    phase_invert=phase_invert,
                    channel_map=channel_map,
                    workers=workers,
                    pre_sdm_limiter=pre_sdm_limiter,
                    hdcd_mode="off",
                    deemphasis_mode=trk_de_mode,
                    gain_db=trk_gain,
                )
        elif _is_pcm_file(trk.source_path):
            samples = load_pcm_float32(
                trk.source_path,
                trk.channels,
                start_sec=trk.start_sec,
                end_sec=trk.end_sec,
                dsd_preset=dsd_preset,
                downmix_stereo=True,
                dc_block=dc_block,
                phase_invert=phase_invert,
                channel_map=channel_map,
                hdcd_mode=hdcd_mode,
                deemphasis=deemph,
                gain_db=trk_gain,
                pre_sdm_limiter=pre_sdm_limiter,
            )
            ch_data, pcm_sdm_states = modulate_pcm_to_dsd(
                samples,
                sdm_order=sdm_order,
                sdm_dither=sdm_dither,
                dsd_preset=dsd_preset,
                sdm_states=pcm_sdm_states if gapless else None,
                custom_profile=custom_profile,
                workers=workers,
            )
            st_trk = DsdTrack(
                title=trk.title,
                channels=2,
                sample_rate=2822400,
                sample_count=len(ch_data[0]) * 8 if ch_data else 0,
                channel_data=ch_data,
            )
        else:
            pcm_sdm_states = None
            st_trk = load_dsd_track(
                trk.source_path,
                start_sec=trk.start_sec,
                end_sec=trk.end_sec,
                sdm_order=sdm_order,
                sdm_dither=sdm_dither,
                dsd_preset=dsd_preset,
                custom_profile=custom_profile,
                downmix_stereo=True,
                dc_block=dc_block,
                phase_invert=phase_invert,
                channel_map=channel_map,
                workers=workers,
                pre_sdm_limiter=pre_sdm_limiter,
                hdcd_mode=hdcd_mode,
                deemphasis_mode=trk_de_mode,
                gain_db=trk_gain,
            )

        st_trk.title = trk.title
        st_trk.artist = trk.artist
        st_trk.album = trk.album
        st_trk.album_artist = trk.album_artist
        st_trk.composer = trk.composer
        st_trk.songwriter = trk.songwriter
        st_trk.arranger = trk.arranger
        st_trk.isrc = trk.isrc
        st_trk.year = trk.year
        st_trk.genre = trk.genre
        st_trk.source_path = trk.source_path
        st_trk.pregap_sec = trk.pregap_sec
        st_trk.pre_emphasis = bool(getattr(trk, "pre_emphasis", False))
        stereo_out.append(st_trk)
    return stereo_out


def _prepare_area(
    tracks: List[DsdTrack],
    is_multichannel: bool,
    toc1_lsn: int,
    album_artist: str,
    step_offset: int,
    total_steps: int,
    progress_cb=None,
    use_dst: bool = False,
    cancel_event=None,
    gapless: bool = True,
    crossfade_sec: float = 0.0,
    sdm_order: str = "5th",
    sdm_dither: str = "tpdf",
    dsd_preset: str = "balanced",
    custom_profile: Optional[dict] = None,
    dc_block: bool = False,
    phase_invert: bool = False,
    channel_map: str = "default",
    workers: int = 0,
    pre_sdm_limiter: str = "off",
    hdcd_mode: str = "off",
    deemphasis_mode: str = "off",
    target_lufs: Optional[float] = None,
    lufs_mode: str = "album",
    precomputed_gains: Optional[List[float]] = None,
    gain_db: float = 0.0,
    auto_headroom: bool = False,
    pcm_gain_db: float = 0.0,
):
    channels = tracks[0].channels
    for t in tracks:
        if t.channels != channels:
            raise ValueError(
                f"All tracks in an area must have the same channel count "
                f"(expected {channels}ch, got {t.channels}ch in '{t.title}')."
            )

    dummy_toc = _build_area_toc(
        is_multichannel, channels, toc1_lsn + AREA_TOC_SECTORS, tracks, [0] * len(tracks), [1] * len(tracks), [1] * len(tracks), album_artist, use_dst=use_dst
    )
    toc_sectors = len(dummy_toc) // SECTOR_SIZE
    audio_start_lsn = toc1_lsn + toc_sectors

    packed_tracks = []
    track_lsns = []
    track_sector_lens = []
    track_frames = []
    track_start_frames = []
    track_active_frames = []

    cur_lsn = audio_start_lsn
    cur_frame = 0
    area_label = f"{channels}ch" if is_multichannel else "Stereo"
    mode_label = "DST-encoding" if use_dst else "Packing"
    eff_workers = 1 if workers == 1 else get_parallel_workers(workers)
    use_parallel_dst = bool(use_dst and eff_workers > 1 and len(tracks) > 1)

    track_gains = (
        precomputed_gains
        if precomputed_gains is not None
        else _compute_area_lufs_gains(
            tracks,
            target_lufs=target_lufs,
            lufs_mode=lufs_mode,
            dc_block=dc_block,
            hdcd_mode=hdcd_mode,
            deemphasis_mode=deemphasis_mode,
            workers=eff_workers,
            progress_cb=progress_cb,
            step_offset=step_offset,
            total_steps=total_steps,
            cancel_event=cancel_event,
            gain_db=gain_db,
            auto_headroom=auto_headroom,
            pcm_gain_db=pcm_gain_db,
        )
    )

    pcm_sdm_states = None
    pending_pcm: Optional[Tuple[int, np.ndarray]] = None
    carry_ch: Optional[List[bytes]] = None
    unit_bytes = DSD_FRAME_BYTES_PER_CH * (3 if (not use_dst and not is_multichannel) else 1)

    def _prepare_single_track(idx: int, trk: DsdTrack):
        nonlocal pcm_sdm_states, pending_pcm, carry_ch
        if cancel_event is not None and cancel_event.is_set():
            raise BuildCancelledError("Build cancelled by user.")
        if progress_cb:
            progress_cb(step_offset + idx, total_steps, f"{mode_label} {area_label} track {idx + 1}/{len(tracks)}: {trk.title}")

        pregap_frames = max(0, int(round((trk.pregap_sec or 0.0) * 75.0)))
        if pregap_frames > 0:
            pcm_sdm_states = None

        trk_gain = track_gains[idx] if idx < len(track_gains) else 0.0
        trk_deemph = _resolve_track_deemph(trk, deemphasis_mode)
        trk_de_mode = "force" if trk_deemph else deemphasis_mode

        active_trk = trk
        if not trk.channel_data:
            if not trk.source_path and not trk.iso_source_path:
                raise ValueError(f"Track '{trk.title}' has no audio data or source_path.")

            if trk.iso_source_path:
                pcm_sdm_states = None
                kind, payload = _load_iso_source_track(
                    trk,
                    use_dst=use_dst,
                    sdm_order=sdm_order,
                    sdm_dither=sdm_dither,
                    dsd_preset=dsd_preset,
                    custom_profile=custom_profile,
                    dc_block=dc_block,
                    phase_invert=phase_invert,
                    channel_map=channel_map,
                    workers=eff_workers,
                    allow_dst_passthrough=(carry_ch is None),
                    pre_sdm_limiter=pre_sdm_limiter,
                    hdcd_mode=hdcd_mode,
                    deemphasis_mode=trk_de_mode,
                    gain_db=trk_gain,
                )
                if kind == "dst_frames":
                    carry_ch = None
                    return ("dst_frames", payload, pregap_frames)
                active_trk = payload
            elif _is_pcm_file(trk.source_path):
                if pending_pcm is not None and pending_pcm[0] == idx:
                    samples = pending_pcm[1]
                    pending_pcm = None
                else:
                    samples = load_pcm_float32(
                        trk.source_path,
                        channels,
                        start_sec=trk.start_sec,
                        end_sec=trk.end_sec,
                        dsd_preset=dsd_preset,
                        dc_block=dc_block,
                        phase_invert=phase_invert,
                        channel_map=channel_map,
                        hdcd_mode=hdcd_mode,
                        deemphasis=trk_deemph,
                        gain_db=trk_gain,
                        pre_sdm_limiter=pre_sdm_limiter,
                    )

                if crossfade_sec > 0.0 and idx + 1 < len(tracks):
                    nxt = tracks[idx + 1]
                    if (
                        not nxt.channel_data
                        and not nxt.iso_source_path
                        and _is_pcm_file(nxt.source_path)
                        and (nxt.pregap_sec or 0.0) <= 0.0
                    ):
                        nxt_gain = track_gains[idx + 1] if (idx + 1) < len(track_gains) else 0.0
                        nxt_deemph = _resolve_track_deemph(nxt, deemphasis_mode)
                        nxt_samples = load_pcm_float32(
                            nxt.source_path,
                            channels,
                            start_sec=nxt.start_sec,
                            end_sec=nxt.end_sec,
                            dsd_preset=dsd_preset,
                            dc_block=dc_block,
                            phase_invert=phase_invert,
                            channel_map=channel_map,
                            hdcd_mode=hdcd_mode,
                            deemphasis=nxt_deemph,
                            gain_db=nxt_gain,
                            pre_sdm_limiter=pre_sdm_limiter,
                        )
                        cf_n = min(int(round(crossfade_sec * 352800)), len(samples) // 3, len(nxt_samples) // 3)
                        if cf_n > 0:
                            theta = np.linspace(0.0, np.pi * 0.5, cf_n, dtype=np.float32)[:, None]
                            samples = samples.copy()
                            nxt_samples = nxt_samples.copy()
                            samples[-cf_n:] = samples[-cf_n:] * np.cos(theta) + nxt_samples[:cf_n] * np.sin(theta)
                            nxt_samples = nxt_samples[cf_n:]
                        pending_pcm = (idx + 1, nxt_samples)

                ch_data, pcm_sdm_states = modulate_pcm_to_dsd(
                    samples,
                    sdm_order=sdm_order,
                    sdm_dither=sdm_dither,
                    dsd_preset=dsd_preset,
                    sdm_states=pcm_sdm_states if gapless else None,
                    custom_profile=custom_profile,
                    workers=eff_workers,
                )
                active_trk = DsdTrack(
                    title=trk.title,
                    channels=channels,
                    sample_rate=2822400,
                    sample_count=len(ch_data[0]) * 8 if ch_data else 0,
                    channel_data=ch_data,
                    artist=trk.artist,
                    album=trk.album,
                    album_artist=trk.album_artist,
                    composer=trk.composer,
                    songwriter=trk.songwriter,
                    arranger=trk.arranger,
                    isrc=trk.isrc,
                    year=trk.year,
                    genre=trk.genre,
                    source_path=trk.source_path,
                    pregap_sec=trk.pregap_sec,
                )
            else:
                pcm_sdm_states = None
                active_trk = load_dsd_track(
                    trk.source_path,
                    start_sec=trk.start_sec,
                    end_sec=trk.end_sec,
                    sdm_order=sdm_order,
                    sdm_dither=sdm_dither,
                    dsd_preset=dsd_preset,
                    custom_profile=custom_profile,
                    dc_block=dc_block,
                    phase_invert=phase_invert,
                    channel_map=channel_map,
                    workers=eff_workers,
                    pre_sdm_limiter=pre_sdm_limiter,
                    hdcd_mode=hdcd_mode,
                    deemphasis_mode=trk_de_mode,
                    gain_db=trk_gain,
                )
                active_trk.title = trk.title
                active_trk.artist = trk.artist
                active_trk.composer = trk.composer
                active_trk.songwriter = trk.songwriter
                active_trk.arranger = trk.arranger
                active_trk.isrc = trk.isrc
                active_trk.genre = trk.genre
                active_trk.pregap_sec = trk.pregap_sec
        else:
            pcm_sdm_states = None
            has_ram_dsp = bool(
                dc_block
                or phase_invert
                or (channel_map or "default") != "default"
                or ((pre_sdm_limiter or "off").strip().lower() != "off")
                or trk_deemph
                or abs(float(trk_gain or 0.0)) > 1e-6
            )
            if has_ram_dsp:
                with tempfile.TemporaryDirectory(prefix="sacd_ramdsp_") as tmp:
                    tmp_dsf = os.path.join(tmp, "ram.dsf")
                    _write_dsd64_dsf_from_track(trk, tmp_dsf)
                    active_trk = load_dsd_track(
                        tmp_dsf,
                        sdm_order=sdm_order,
                        sdm_dither=sdm_dither,
                        dsd_preset=dsd_preset,
                        custom_profile=custom_profile,
                        dc_block=dc_block,
                        phase_invert=phase_invert,
                        channel_map=channel_map,
                        workers=eff_workers,
                        pre_sdm_limiter=pre_sdm_limiter,
                        hdcd_mode="off",
                        deemphasis_mode=trk_de_mode,
                        gain_db=trk_gain,
                    )
                    active_trk.title = trk.title
                    active_trk.artist = trk.artist
                    active_trk.album = trk.album
                    active_trk.album_artist = trk.album_artist
                    active_trk.composer = trk.composer
                    active_trk.songwriter = trk.songwriter
                    active_trk.arranger = trk.arranger
                    active_trk.isrc = trk.isrc
                    active_trk.year = trk.year
                    active_trk.genre = trk.genre
                    active_trk.source_path = trk.source_path
                    active_trk.pregap_sec = trk.pregap_sec
            else:
                active_trk = DsdTrack(
                    title=trk.title,
                    channels=trk.channels,
                    sample_rate=trk.sample_rate,
                    sample_count=trk.sample_count,
                    channel_data=list(trk.channel_data),
                    artist=trk.artist,
                    album=trk.album,
                    album_artist=trk.album_artist,
                    composer=trk.composer,
                    songwriter=trk.songwriter,
                    arranger=trk.arranger,
                    isrc=trk.isrc,
                    year=trk.year,
                    genre=trk.genre,
                    source_path=trk.source_path,
                    pregap_sec=trk.pregap_sec,
                )

        if cancel_event is not None and cancel_event.is_set():
            raise BuildCancelledError("Build cancelled by user.")

        # Apply carried sub-frame/group bytes or prepend INDEX 00 pre-gap silence
        ch_bufs = list(active_trk.channel_data)
        if pregap_frames > 0:
            sil = b"\x69" * (pregap_frames * DSD_FRAME_BYTES_PER_CH)
            ch_bufs = [sil + c for c in ch_bufs]
            carry_ch = None
        elif carry_ch is not None and len(carry_ch) == channels:
            ch_bufs = [carry_ch[c] + ch_bufs[c] for c in range(channels)]
            carry_ch = None

        # Gapless alignment: carry fractional frame/group bytes into next track if next has no pre-gap
        if gapless and idx + 1 < len(tracks) and (tracks[idx + 1].pregap_sec or 0.0) <= 0.0:
            min_len = min(len(c) for c in ch_bufs)
            aligned_len = (min_len // unit_bytes) * unit_bytes
            if aligned_len >= unit_bytes:
                carry_ch = [c[aligned_len:min_len] for c in ch_bufs]
                ch_bufs = [c[:aligned_len] for c in ch_bufs]
            else:
                carry_ch = None
        else:
            carry_ch = None

        active_trk.channel_data = ch_bufs
        active_trk.sample_count = min(len(c) for c in ch_bufs) * 8 if ch_bufs else 0
        return ("dsd_track", active_trk, pregap_frames)

    def _record_packed(data: bytes, fcnt: int, pregap_frames: int):
        nonlocal cur_lsn, cur_frame
        slen = len(data) // SECTOR_SIZE
        packed_tracks.append(data)
        track_lsns.append(cur_lsn)
        track_sector_lens.append(slen)
        track_frames.append(fcnt)
        track_start_frames.append(cur_frame + pregap_frames)
        track_active_frames.append(max(0, fcnt - pregap_frames))
        cur_lsn += slen
        cur_frame += fcnt

    if use_parallel_dst:
        encoded_items: List[Optional[Tuple[List[bytes], int]]] = [None] * len(tracks)
        in_flight: List[Tuple[int, object, int]] = []
        with ThreadPoolExecutor(max_workers=min(eff_workers, len(tracks))) as pool:
            for idx, trk in enumerate(tracks):
                kind, payload, pregap_frames = _prepare_single_track(idx, trk)
                if kind == "dst_frames":
                    encoded_items[idx] = (payload, pregap_frames)
                else:
                    while len(in_flight) >= eff_workers:
                        done_idx, done_fut, done_pg = in_flight.pop(0)
                        encoded_items[done_idx] = (done_fut.result(), done_pg)
                    in_flight.append((idx, pool.submit(encode_track_to_dst, payload), pregap_frames))
            for done_idx, done_fut, done_pg in in_flight:
                encoded_items[done_idx] = (done_fut.result(), done_pg)
        for item in encoded_items:
            dst_frames, pregap_frames = item  # type: ignore[misc]
            data, fcnt = _pack_dst_frames(dst_frames, channels, cur_frame)
            _record_packed(data, fcnt, pregap_frames)
    else:
        for idx, trk in enumerate(tracks):
            kind, payload, pregap_frames = _prepare_single_track(idx, trk)
            if kind == "dst_frames":
                data, fcnt = _pack_dst_frames(payload, channels, cur_frame)
            elif use_dst:
                data, fcnt = _pack_track_dst(payload, cur_frame)
            elif is_multichannel:
                data, fcnt = _pack_track_multichannel(payload, cur_frame)
            else:
                data, fcnt = _pack_track_stereo_3_in_14(payload, cur_frame)
            _record_packed(data, fcnt, pregap_frames)

    toc2_lsn = cur_lsn
    area_toc = _build_area_toc(
        is_multichannel,
        channels,
        audio_start_lsn,
        tracks,
        track_lsns,
        track_sector_lens,
        track_frames,
        album_artist,
        use_dst=use_dst,
        track_start_frames=track_start_frames,
        track_active_frames=track_active_frames,
    )
    next_lsn = toc2_lsn + toc_sectors
    return {
        "toc1_lsn": toc1_lsn,
        "toc2_lsn": toc2_lsn,
        "toc_sectors": toc_sectors,
        "area_toc": area_toc,
        "packed_tracks": packed_tracks,
        "next_lsn": next_lsn,
    }


class _StreamingPlainDsdSectorWriter:
    """Incrementally packs MSB-first planar DSD64 byte chunks into 2048-byte SACD sectors on disk."""

    def __init__(self, out_f, channels: int, is_multichannel: bool, start_frame_idx: int):
        self.out_f = out_f
        self.channels = max(1, int(channels))
        self.is_multichannel = bool(is_multichannel)
        self.start_frame_idx = int(start_frame_idx)
        self.frames_per_unit = 1 if self.is_multichannel else 3
        self.unit_bytes = DSD_FRAME_BYTES_PER_CH * self.frames_per_unit
        self.frame_bytes = DSD_FRAME_BYTES_PER_CH * self.channels
        self._bufs = [bytearray() for _ in range(self.channels)]
        self.sectors_written = 0
        self.frames_written = 0

    def _interleave_one(self, ch_data: List[bytes], frame_offset: int) -> bytes:
        ch = self.channels
        s = frame_offset * DSD_FRAME_BYTES_PER_CH
        e = s + DSD_FRAME_BYTES_PER_CH
        chunks = []
        for c in range(ch):
            chunk = ch_data[c][s:e]
            if len(chunk) < DSD_FRAME_BYTES_PER_CH:
                chunk = chunk.ljust(DSD_FRAME_BYTES_PER_CH, b"\x69")
            chunks.append(chunk)

        dll = load_sdm_library()
        if dll is not None and hasattr(dll, "sdm_interleave_bytes"):
            ptrs = (ctypes.POINTER(ctypes.c_uint8) * ch)(
                *(ctypes.cast(c_buf, ctypes.POINTER(ctypes.c_uint8)) for c_buf in chunks)
            )
            out_buf = (ctypes.c_uint8 * (DSD_FRAME_BYTES_PER_CH * ch))()
            dll.sdm_interleave_bytes(ptrs, ch, DSD_FRAME_BYTES_PER_CH, out_buf)
            return bytes(out_buf)

        interleaved = bytearray(DSD_FRAME_BYTES_PER_CH * ch)
        for c in range(ch):
            interleaved[c::ch] = chunks[c]
        return bytes(interleaved)

    def _write_unit(self, ch_slice: List[bytes]) -> None:
        base_idx = self.start_frame_idx + self.frames_written
        if not self.is_multichannel:
            f0 = self._interleave_one(ch_slice, 0)
            f1 = self._interleave_one(ch_slice, 1)
            f2 = self._interleave_one(ch_slice, 2)
            tc0 = _frames_to_msf(base_idx)
            tc1 = _frames_to_msf(base_idx + 1)
            tc2 = _frames_to_msf(base_idx + 2)
            buf = bytearray(14 * SECTOR_SIZE)
            sectors = (
                _make_audio_sector([(True, f0[0:2016])], [tc0]),
                _make_audio_sector([(False, f0[2016:4032])], []),
                _make_audio_sector([(False, f0[4032:6048])], []),
                _make_audio_sector([(False, f0[6048:8064])], []),
                _make_audio_sector([(False, f0[8064:9408]), (True, f1[0:672])], [tc1]),
                _make_audio_sector([(False, f1[672:2688])], []),
                _make_audio_sector([(False, f1[2688:4704])], []),
                _make_audio_sector([(False, f1[4704:6720])], []),
                _make_audio_sector([(False, f1[6720:8736])], []),
                _make_audio_sector([(False, f1[8736:9408]), (True, f2[0:1344])], [tc2]),
                _make_audio_sector([(False, f2[1344:3360])], []),
                _make_audio_sector([(False, f2[3360:5376])], []),
                _make_audio_sector([(False, f2[5376:7392])], []),
                _make_audio_sector([(False, f2[7392:9408])], []),
            )
            for i, sec in enumerate(sectors):
                buf[i * SECTOR_SIZE : (i + 1) * SECTOR_SIZE] = sec
            self.out_f.write(buf)
            self.sectors_written += 14
            self.frames_written += 3
        else:
            data = self._interleave_one(ch_slice, 0)
            tc = _frames_to_msf(base_idx)
            off = 0
            first = True
            while off < self.frame_bytes:
                chunk = data[off : off + SECTOR_AUDIO_BYTES]
                self.out_f.write(_make_audio_sector([(first, chunk)], [tc] if first else []))
                self.sectors_written += 1
                off += len(chunk)
                first = False
            self.frames_written += 1

    def write_planar(self, ch_chunks: List[bytes]) -> None:
        if not ch_chunks:
            return
        min_len = min(len(c) for c in ch_chunks[: self.channels])
        if min_len == 0:
            return
        for c in range(self.channels):
            self._bufs[c].extend(ch_chunks[c][:min_len])
        self._flush_complete()

    def _flush_complete(self) -> None:
        unit = self.unit_bytes
        avail = min(len(b) for b in self._bufs)
        full_units = avail // unit
        if full_units <= 0:
            return
        for u in range(full_units):
            s = u * unit
            e = s + unit
            ch_slice = [bytes(self._bufs[c][s:e]) for c in range(self.channels)]
            self._write_unit(ch_slice)
        cut = full_units * unit
        for c in range(self.channels):
            del self._bufs[c][:cut]

    def finish(self, keep_carry: bool = False) -> Tuple[int, int, Optional[List[bytes]]]:
        self._flush_complete()
        min_rem = min(len(b) for b in self._bufs)
        if min_rem == 0:
            for b in self._bufs:
                b.clear()
            return self.sectors_written, self.frames_written, None
        if keep_carry and self.sectors_written > 0:
            carry = [bytes(self._bufs[c][:min_rem]) for c in range(self.channels)]
            for b in self._bufs:
                b.clear()
            return self.sectors_written, self.frames_written, carry
        unit = self.unit_bytes
        padded_len = ((min_rem + unit - 1) // unit) * unit
        ch_pad = [bytes(self._bufs[c][:min_rem]).ljust(padded_len, b"\x69") for c in range(self.channels)]
        for off in range(0, padded_len, unit):
            self._write_unit([c[off : off + unit] for c in ch_pad])
        for b in self._bufs:
            b.clear()
        return self.sectors_written, self.frames_written, None


def _pack_and_write_dst_frames_streaming(
    out_f,
    frame_iter: Iterator[bytes],
    channels: int,
    start_frame_idx: int,
) -> Tuple[int, int]:
    """Stream variable-length DST frames into 2048-byte SACD sectors with O(1) sector buffering."""
    open_sectors: deque = deque()
    frame_start_sec: dict = {}
    frame_sector_counts: dict = {}
    next_sec_idx = 0
    sectors_written = 0
    frame_count = 0

    cur_packets: List[Tuple[bool, bytes]] = []
    cur_frames: List[Tuple[int, int, int]] = []
    cur_fidx: List[int] = []
    cur_data_len = 0

    def header_len(p_n: int, f_n: int) -> int:
        return 1 + p_n * 2 + f_n * 4

    def drain_ready() -> None:
        nonlocal sectors_written
        while open_sectors:
            pkts, tcs, fidxs = open_sectors[0]
            if not all(fi in frame_sector_counts for fi in fidxs):
                break
            open_sectors.popleft()
            extras = [_dst_frame_extra_byte(frame_sector_counts.pop(fi), channels) for fi in fidxs]
            out_f.write(_make_audio_sector(pkts, tcs, dst_encoded=True, frame_extra_bytes=extras))
            sectors_written += 1

    def flush_sector() -> None:
        nonlocal cur_packets, cur_frames, cur_fidx, cur_data_len, next_sec_idx
        if cur_packets:
            open_sectors.append((cur_packets, cur_frames, cur_fidx))
            next_sec_idx += 1
            cur_packets = []
            cur_frames = []
            cur_fidx = []
            cur_data_len = 0
            drain_ready()

    for fi, fdata in enumerate(frame_iter):
        frame_count += 1
        tc = _frames_to_msf(start_frame_idx + fi)
        off = 0
        first = True
        end_sec_idx = next_sec_idx
        while off < len(fdata):
            next_p = len(cur_packets) + 1
            next_f = len(cur_frames) + (1 if first else 0)
            avail = SECTOR_SIZE - header_len(next_p, next_f) - cur_data_len
            if next_p > 7 or next_f > 7 or avail < 16:
                flush_sector()
                continue
            take = min(avail, len(fdata) - off, 2047)
            chunk = fdata[off : off + take]
            sec_idx = next_sec_idx
            if first:
                frame_start_sec[fi] = sec_idx
                cur_frames.append(tc)
                cur_fidx.append(fi)
            cur_packets.append((first, chunk))
            cur_data_len += take
            off += take
            first = False
            end_sec_idx = sec_idx
            if off < len(fdata):
                flush_sector()
        if fi in frame_start_sec:
            s_idx = frame_start_sec.pop(fi)
            frame_sector_counts[fi] = end_sec_idx - s_idx + 1
        drain_ready()

    flush_sector()
    drain_ready()
    return sectors_written, frame_count


def _stream_area_to_iso(
    out_f,
    tracks: List[DsdTrack],
    is_multichannel: bool,
    toc1_lsn: int,
    album_artist: str,
    step_offset: int,
    total_steps: int,
    progress_cb=None,
    use_dst: bool = False,
    cancel_event=None,
    gapless: bool = True,
    crossfade_sec: float = 0.0,
    sdm_order: str = "5th",
    sdm_dither: str = "tpdf",
    dsd_preset: str = "balanced",
    custom_profile: Optional[dict] = None,
    dc_block: bool = False,
    phase_invert: bool = False,
    channel_map: str = "default",
    workers: int = 0,
    pre_sdm_limiter: str = "off",
    hdcd_mode: str = "off",
    deemphasis_mode: str = "off",
    target_lufs: Optional[float] = None,
    lufs_mode: str = "album",
    precomputed_gains: Optional[List[float]] = None,
    gain_db: float = 0.0,
    auto_headroom: bool = False,
    pcm_gain_db: float = 0.0,
    force_downmix_stereo: bool = False,
) -> dict:
    """Stream an entire SACD area (Stereo or Multichannel) directly into `out_f` with bounded RAM."""
    src_channels = tracks[0].channels
    for t in tracks:
        if t.channels != src_channels:
            raise ValueError(
                f"All tracks in an area must have the same channel count "
                f"(expected {src_channels}ch, got {t.channels}ch in '{t.title}')."
            )
    out_channels = 2 if (force_downmix_stereo and src_channels > 2) else src_channels
    eff_mch = False if force_downmix_stereo else is_multichannel

    dummy_toc = _build_area_toc(
        eff_mch,
        out_channels,
        toc1_lsn + AREA_TOC_SECTORS,
        tracks,
        [0] * len(tracks),
        [1] * len(tracks),
        [1] * len(tracks),
        album_artist,
        use_dst=use_dst,
    )
    toc_sectors = len(dummy_toc) // SECTOR_SIZE
    audio_start_lsn = toc1_lsn + toc_sectors

    # Reserve TOC1 placeholder sectors at toc1_lsn
    out_f.seek(toc1_lsn * SECTOR_SIZE)
    out_f.write(b"\x00" * (toc_sectors * SECTOR_SIZE))

    track_lsns: List[int] = []
    track_sector_lens: List[int] = []
    track_frames: List[int] = []
    track_start_frames: List[int] = []
    track_active_frames: List[int] = []

    cur_lsn = audio_start_lsn
    cur_frame = 0
    area_label = f"{out_channels}ch" if eff_mch else ("BS.775 Stereo" if force_downmix_stereo else "Stereo")
    mode_label = "DST-encoding" if use_dst else "Streaming"
    eff_workers = 1 if workers == 1 else get_parallel_workers(workers)

    track_gains = (
        precomputed_gains
        if precomputed_gains is not None
        else _compute_area_lufs_gains(
            tracks,
            target_lufs=target_lufs,
            lufs_mode=lufs_mode,
            dc_block=dc_block,
            hdcd_mode=hdcd_mode,
            deemphasis_mode=deemphasis_mode,
            workers=eff_workers,
            progress_cb=progress_cb,
            step_offset=step_offset,
            total_steps=total_steps,
            cancel_event=cancel_event,
            gain_db=gain_db,
            auto_headroom=auto_headroom,
            pcm_gain_db=pcm_gain_db,
        )
    )

    pcm_sdm_states = None
    pending_pcm: Optional[Tuple[int, np.ndarray]] = None
    carry_ch: Optional[List[bytes]] = None
    unit_bytes = DSD_FRAME_BYTES_PER_CH * (3 if (not use_dst and not eff_mch) else 1)

    def _record_meta(slen: int, fcnt: int, pregap_frames: int) -> None:
        nonlocal cur_lsn, cur_frame
        track_lsns.append(cur_lsn)
        track_sector_lens.append(slen)
        track_frames.append(fcnt)
        track_start_frames.append(cur_frame + pregap_frames)
        track_active_frames.append(max(0, fcnt - pregap_frames))
        cur_lsn += slen
        cur_frame += fcnt

    def _can_stream_plain_dsd64(trk: DsdTrack, trk_gain: float, trk_deemph: bool) -> bool:
        if trk.channel_data or trk.iso_source_path or force_downmix_stereo:
            return False
        ext = os.path.splitext(trk.source_path or "")[1].lower()
        if ext not in (".dsf", ".dff"):
            return False
        if trk.sample_rate != 2822400:
            return False
        return not bool(
            dc_block
            or phase_invert
            or (channel_map or "default") != "default"
            or ((pre_sdm_limiter or "off").strip().lower() != "off")
            or trk_deemph
            or abs(float(trk_gain or 0.0)) > 1e-6
        )

    def _can_stream_pcm(trk: DsdTrack) -> bool:
        if trk.channel_data or trk.iso_source_path:
            return False
        return _is_pcm_file(trk.source_path) and crossfade_sec <= 0.0

    def _write_fallback_track_plain(active_trk: DsdTrack, keep_carry: bool) -> Tuple[int, int]:
        ch_bufs = list(active_trk.channel_data)
        writer = _StreamingPlainDsdSectorWriter(out_f, out_channels, eff_mch, cur_frame)
        writer.write_planar(ch_bufs)
        slen, fcnt, _ = writer.finish(keep_carry=keep_carry)
        del ch_bufs, active_trk
        return slen, fcnt

    def _prepare_fallback_track(idx: int, trk: DsdTrack, trk_gain: float, trk_deemph: bool, pregap_frames: int) -> Tuple[str, object]:
        nonlocal pcm_sdm_states, pending_pcm, carry_ch
        trk_de_mode = "force" if trk_deemph else deemphasis_mode
        active_trk: Optional[DsdTrack] = None
        if not trk.channel_data:
            if not trk.source_path and not trk.iso_source_path:
                raise ValueError(f"Track '{trk.title}' has no audio data or source_path.")
            if trk.iso_source_path:
                pcm_sdm_states = None
                if force_downmix_stereo:
                    _k, loaded = _load_iso_source_track(trk, use_dst=False, workers=eff_workers)
                    with tempfile.TemporaryDirectory(prefix="sacd_dmix_iso_") as tmp:
                        tmp_dsf = os.path.join(tmp, "iso_mch.dsf")
                        _write_dsd64_dsf_from_track(loaded, tmp_dsf)
                        del loaded
                        active_trk = load_dsd_track(
                            tmp_dsf,
                            sdm_order=sdm_order,
                            sdm_dither=sdm_dither,
                            dsd_preset=dsd_preset,
                            custom_profile=custom_profile,
                            downmix_stereo=True,
                            dc_block=dc_block,
                            phase_invert=phase_invert,
                            channel_map=channel_map,
                            workers=eff_workers,
                            pre_sdm_limiter=pre_sdm_limiter,
                            hdcd_mode="off",
                            deemphasis_mode=trk_de_mode,
                            gain_db=trk_gain,
                        )
                else:
                    kind, payload = _load_iso_source_track(
                        trk,
                        use_dst=use_dst,
                        sdm_order=sdm_order,
                        sdm_dither=sdm_dither,
                        dsd_preset=dsd_preset,
                        custom_profile=custom_profile,
                        dc_block=dc_block,
                        phase_invert=phase_invert,
                        channel_map=channel_map,
                        workers=eff_workers,
                        allow_dst_passthrough=(carry_ch is None),
                        pre_sdm_limiter=pre_sdm_limiter,
                        hdcd_mode=hdcd_mode,
                        deemphasis_mode=trk_de_mode,
                        gain_db=trk_gain,
                    )
                    if kind == "dst_frames":
                        carry_ch = None
                        return ("dst_frames", payload)
                    active_trk = payload  # type: ignore[assignment]
            elif _is_pcm_file(trk.source_path):
                if pending_pcm is not None and pending_pcm[0] == idx:
                    samples = pending_pcm[1]
                    pending_pcm = None
                else:
                    samples = load_pcm_float32(
                        trk.source_path,
                        src_channels,
                        start_sec=trk.start_sec,
                        end_sec=trk.end_sec,
                        dsd_preset=dsd_preset,
                        downmix_stereo=force_downmix_stereo,
                        dc_block=dc_block,
                        phase_invert=phase_invert,
                        channel_map=channel_map,
                        hdcd_mode=hdcd_mode,
                        deemphasis=trk_deemph,
                        gain_db=trk_gain,
                        pre_sdm_limiter=pre_sdm_limiter,
                    )
                if crossfade_sec > 0.0 and idx + 1 < len(tracks):
                    nxt = tracks[idx + 1]
                    if (
                        not nxt.channel_data
                        and not nxt.iso_source_path
                        and _is_pcm_file(nxt.source_path)
                        and (nxt.pregap_sec or 0.0) <= 0.0
                    ):
                        nxt_gain = track_gains[idx + 1] if (idx + 1) < len(track_gains) else 0.0
                        nxt_deemph = _resolve_track_deemph(nxt, deemphasis_mode)
                        nxt_samples = load_pcm_float32(
                            nxt.source_path,
                            src_channels,
                            start_sec=nxt.start_sec,
                            end_sec=nxt.end_sec,
                            dsd_preset=dsd_preset,
                            downmix_stereo=force_downmix_stereo,
                            dc_block=dc_block,
                            phase_invert=phase_invert,
                            channel_map=channel_map,
                            hdcd_mode=hdcd_mode,
                            deemphasis=nxt_deemph,
                            gain_db=nxt_gain,
                            pre_sdm_limiter=pre_sdm_limiter,
                        )
                        cf_n = min(int(round(crossfade_sec * 352800)), len(samples) // 3, len(nxt_samples) // 3)
                        if cf_n > 0:
                            theta = np.linspace(0.0, np.pi * 0.5, cf_n, dtype=np.float32)[:, None]
                            samples[-cf_n:] = samples[-cf_n:] * np.cos(theta) + nxt_samples[:cf_n] * np.sin(theta)
                            nxt_samples = nxt_samples[cf_n:].copy()
                        pending_pcm = (idx + 1, nxt_samples)
                ch_data, pcm_sdm_states = modulate_pcm_to_dsd(
                    samples,
                    sdm_order=sdm_order,
                    sdm_dither=sdm_dither,
                    dsd_preset=dsd_preset,
                    sdm_states=pcm_sdm_states if gapless else None,
                    custom_profile=custom_profile,
                    workers=eff_workers,
                )
                del samples
                active_trk = DsdTrack(
                    title=trk.title,
                    channels=out_channels,
                    sample_rate=2822400,
                    sample_count=len(ch_data[0]) * 8 if ch_data else 0,
                    channel_data=ch_data,
                    artist=trk.artist,
                    album=trk.album,
                    album_artist=trk.album_artist,
                    composer=trk.composer,
                    songwriter=trk.songwriter,
                    arranger=trk.arranger,
                    isrc=trk.isrc,
                    year=trk.year,
                    genre=trk.genre,
                    source_path=trk.source_path,
                    pregap_sec=trk.pregap_sec,
                )
            else:
                pcm_sdm_states = None
                active_trk = load_dsd_track(
                    trk.source_path,
                    start_sec=trk.start_sec,
                    end_sec=trk.end_sec,
                    sdm_order=sdm_order,
                    sdm_dither=sdm_dither,
                    dsd_preset=dsd_preset,
                    custom_profile=custom_profile,
                    downmix_stereo=force_downmix_stereo,
                    dc_block=dc_block,
                    phase_invert=phase_invert,
                    channel_map=channel_map,
                    workers=eff_workers,
                    pre_sdm_limiter=pre_sdm_limiter,
                    hdcd_mode=hdcd_mode,
                    deemphasis_mode=trk_de_mode,
                    gain_db=trk_gain,
                )
        else:
            pcm_sdm_states = None
            has_ram_dsp = bool(
                force_downmix_stereo
                or dc_block
                or phase_invert
                or (channel_map or "default") != "default"
                or ((pre_sdm_limiter or "off").strip().lower() != "off")
                or trk_deemph
                or abs(float(trk_gain or 0.0)) > 1e-6
            )
            if has_ram_dsp:
                with tempfile.TemporaryDirectory(prefix="sacd_ramdsp_") as tmp:
                    tmp_dsf = os.path.join(tmp, "ram.dsf")
                    _write_dsd64_dsf_from_track(trk, tmp_dsf)
                    active_trk = load_dsd_track(
                        tmp_dsf,
                        sdm_order=sdm_order,
                        sdm_dither=sdm_dither,
                        dsd_preset=dsd_preset,
                        custom_profile=custom_profile,
                        downmix_stereo=force_downmix_stereo,
                        dc_block=dc_block,
                        phase_invert=phase_invert,
                        channel_map=channel_map,
                        workers=eff_workers,
                        pre_sdm_limiter=pre_sdm_limiter,
                        hdcd_mode="off",
                        deemphasis_mode=trk_de_mode,
                        gain_db=trk_gain,
                    )
            else:
                active_trk = DsdTrack(
                    title=trk.title,
                    channels=out_channels,
                    sample_rate=trk.sample_rate,
                    sample_count=trk.sample_count,
                    channel_data=list(trk.channel_data),
                    artist=trk.artist,
                    album=trk.album,
                    album_artist=trk.album_artist,
                    composer=trk.composer,
                    songwriter=trk.songwriter,
                    arranger=trk.arranger,
                    isrc=trk.isrc,
                    year=trk.year,
                    genre=trk.genre,
                    source_path=trk.source_path,
                    pregap_sec=trk.pregap_sec,
                )

        assert active_trk is not None
        active_trk.title = trk.title
        active_trk.artist = trk.artist
        active_trk.album = trk.album
        active_trk.album_artist = trk.album_artist
        active_trk.composer = trk.composer
        active_trk.songwriter = trk.songwriter
        active_trk.arranger = trk.arranger
        active_trk.isrc = trk.isrc
        active_trk.year = trk.year
        active_trk.genre = trk.genre
        active_trk.source_path = trk.source_path
        active_trk.pregap_sec = trk.pregap_sec

        ch_bufs = list(active_trk.channel_data)
        if pregap_frames > 0:
            sil = b"\x69" * (pregap_frames * DSD_FRAME_BYTES_PER_CH)
            ch_bufs = [sil + c for c in ch_bufs]
            carry_ch = None
        elif carry_ch is not None and len(carry_ch) == out_channels:
            ch_bufs = [carry_ch[c] + ch_bufs[c] for c in range(out_channels)]
            carry_ch = None

        if gapless and idx + 1 < len(tracks) and (tracks[idx + 1].pregap_sec or 0.0) <= 0.0:
            min_len = min(len(c) for c in ch_bufs)
            aligned_len = (min_len // unit_bytes) * unit_bytes
            if aligned_len >= unit_bytes:
                carry_ch = [c[aligned_len:min_len] for c in ch_bufs]
                ch_bufs = [c[:aligned_len] for c in ch_bufs]
            else:
                carry_ch = None
        else:
            carry_ch = None

        active_trk.channel_data = ch_bufs
        active_trk.sample_count = min(len(c) for c in ch_bufs) * 8 if ch_bufs else 0
        return ("dsd_track", active_trk)

    use_parallel_dst = bool(use_dst and eff_workers > 1 and len(tracks) > 1)
    if use_parallel_dst:
        with tempfile.TemporaryDirectory(prefix="sacd_pdst_") as tmp_dir:
            def _stage_track_dst_input(idx: int, trk: DsdTrack) -> Tuple[str, str, int]:
                nonlocal pcm_sdm_states, carry_ch
                if cancel_event is not None and cancel_event.is_set():
                    raise BuildCancelledError("Build cancelled by user.")
                if progress_cb:
                    progress_cb(step_offset + idx, total_steps, f"{mode_label} {area_label} track {idx + 1}/{len(tracks)}: {trk.title}")
                pregap_frames = max(0, int(round((trk.pregap_sec or 0.0) * 75.0)))
                if pregap_frames > 0:
                    pcm_sdm_states = None
                trk_gain = track_gains[idx] if idx < len(track_gains) else 0.0
                trk_deemph = _resolve_track_deemph(trk, deemphasis_mode)
                keep_next = bool(gapless and idx + 1 < len(tracks) and (tracks[idx + 1].pregap_sec or 0.0) <= 0.0)

                if _can_stream_pcm(trk) or _can_stream_plain_dsd64(trk, trk_gain, trk_deemph):
                    in_dsf = os.path.join(tmp_dir, f"in_{idx:04d}.dsf")
                    out_dff = os.path.join(tmp_dir, f"out_{idx:04d}.dff")
                    bufs = [bytearray() for _ in range(out_channels)]
                    with StreamingDsfWriter(in_dsf, out_channels, 2822400) as dw:
                        if pregap_frames > 0:
                            sil = b"\x69" * (pregap_frames * DSD_FRAME_BYTES_PER_CH)
                            dw.write_planar([sil] * out_channels)
                            carry_ch = None
                        elif carry_ch is not None and len(carry_ch) == out_channels:
                            for c in range(out_channels):
                                bufs[c].extend(carry_ch[c])
                            carry_ch = None

                        def _push_chunk(ch_chunk: List[bytes]) -> None:
                            mlen = min(len(c) for c in ch_chunk)
                            if mlen == 0:
                                return
                            for c in range(out_channels):
                                bufs[c].extend(ch_chunk[c][:mlen])
                            avail = min(len(b) for b in bufs)
                            aligned = (avail // unit_bytes) * unit_bytes
                            if aligned > 0:
                                dw.write_planar([bytes(bufs[c][:aligned]) for c in range(out_channels)])
                                for c in range(out_channels):
                                    del bufs[c][:aligned]

                        if _can_stream_pcm(trk):
                            mod = StreamingDsdModulator(
                                channels=out_channels,
                                sdm_order=sdm_order,
                                sdm_dither=sdm_dither,
                                dsd_preset=dsd_preset,
                                sdm_states=pcm_sdm_states if gapless else None,
                                custom_profile=custom_profile,
                                workers=eff_workers,
                            )
                            try:
                                for pcm_chunk, is_last in iter_pcm_float32_chunks(
                                    trk.source_path,
                                    src_channels,
                                    start_sec=trk.start_sec,
                                    end_sec=trk.end_sec,
                                    dsd_preset=dsd_preset,
                                    downmix_stereo=force_downmix_stereo,
                                    dc_block=dc_block,
                                    phase_invert=phase_invert,
                                    channel_map=channel_map,
                                    hdcd_mode=hdcd_mode,
                                    deemphasis=trk_deemph,
                                    gain_db=trk_gain,
                                    pre_sdm_limiter=pre_sdm_limiter,
                                    chunk_sec=2.0,
                                    cancel_event=cancel_event,
                                ):
                                    if cancel_event is not None and cancel_event.is_set():
                                        raise BuildCancelledError("Build cancelled by user.")
                                    _push_chunk(mod.process_chunk(pcm_chunk, is_last=is_last))
                                    del pcm_chunk
                                pcm_sdm_states = mod.sdm_states if gapless else None
                            finally:
                                mod.close()
                        else:
                            pcm_sdm_states = None
                            ext = os.path.splitext(trk.source_path)[1].lower()
                            it = (
                                iter_dsf_planar_chunks(trk.source_path, trk.start_sec, trk.end_sec)
                                if ext == ".dsf"
                                else iter_dff_planar_chunks(trk.source_path, trk.start_sec, trk.end_sec)
                            )
                            for ch_chunk in it:
                                if cancel_event is not None and cancel_event.is_set():
                                    raise BuildCancelledError("Build cancelled by user.")
                                _push_chunk(ch_chunk)
                                del ch_chunk

                        rem = min(len(b) for b in bufs)
                        if rem > 0:
                            if keep_next and dw._total_bytes_per_ch > 0:
                                carry_ch = [bytes(bufs[c][:rem]) for c in range(out_channels)]
                            else:
                                dw.write_planar([bytes(bufs[c][:rem]) for c in range(out_channels)])
                                carry_ch = None
                        else:
                            carry_ch = None
                    gc.collect()
                    return ("dsf", in_dsf, pregap_frames)

                kind, payload = _prepare_fallback_track(idx, trk, trk_gain, trk_deemph, pregap_frames)
                if kind == "dst_frames":
                    return ("dst_frames", payload, pregap_frames)  # type: ignore[return-value]
                in_dsf = os.path.join(tmp_dir, f"in_{idx:04d}.dsf")
                _write_dsd64_dsf_from_track(payload, in_dsf)  # type: ignore[arg-type]
                del payload
                gc.collect()
                return ("dsf", in_dsf, pregap_frames)

            # Bounded-RAM chunked DST encoding: cladst only sees ~20.48s (~13.8 MiB stereo) chunks at a time
            for idx, trk in enumerate(tracks):
                st_kind, st_val, pg_f = _stage_track_dst_input(idx, trk)
                if st_kind == "dst_frames":
                    slen, fcnt = _pack_and_write_dst_frames_streaming(out_f, iter(st_val), out_channels, cur_frame)  # type: ignore[arg-type]
                else:
                    in_dsf = str(st_val)
                    try:
                        def _on_dst_prog(frac: float, _i: int = idx, _t: str = trk.title) -> None:
                            if progress_cb:
                                progress_cb(
                                    step_offset + _i + min(0.99, frac),
                                    total_steps,
                                    f"DST encoding {area_label} track {_i + 1}/{len(tracks)}: {_t} ({int(frac * 100)}%)",
                                )
                        slen, fcnt = _pack_and_write_dst_frames_streaming(
                            out_f,
                            iter_dst_frames_from_dsf_chunked(
                                in_dsf,
                                title=trk.title,
                                progress_cb=_on_dst_prog,
                                cancel_event=cancel_event,
                            ),
                            out_channels,
                            cur_frame,
                        )
                    finally:
                        if os.path.exists(in_dsf):
                            try:
                                os.remove(in_dsf)
                            except OSError:
                                pass
                _record_meta(slen, fcnt, pg_f)
                gc.collect()
    else:
        for idx, trk in enumerate(tracks):
            if cancel_event is not None and cancel_event.is_set():
                raise BuildCancelledError("Build cancelled by user.")
            if progress_cb:
                progress_cb(step_offset + idx, total_steps, f"{mode_label} {area_label} track {idx + 1}/{len(tracks)}: {trk.title}")
            pregap_frames = max(0, int(round((trk.pregap_sec or 0.0) * 75.0)))
            if pregap_frames > 0:
                pcm_sdm_states = None
            trk_gain = track_gains[idx] if idx < len(track_gains) else 0.0
            trk_deemph = _resolve_track_deemph(trk, deemphasis_mode)
            keep_next = bool(gapless and idx + 1 < len(tracks) and (tracks[idx + 1].pregap_sec or 0.0) <= 0.0)

            if not use_dst and (_can_stream_pcm(trk) or _can_stream_plain_dsd64(trk, trk_gain, trk_deemph)):
                writer = _StreamingPlainDsdSectorWriter(out_f, out_channels, eff_mch, cur_frame)
                if pregap_frames > 0:
                    sil = b"\x69" * (pregap_frames * DSD_FRAME_BYTES_PER_CH)
                    writer.write_planar([sil] * out_channels)
                    carry_ch = None
                elif carry_ch is not None and len(carry_ch) == out_channels:
                    writer.write_planar(carry_ch)
                    carry_ch = None

                if _can_stream_pcm(trk):
                    est_pcm_frames = max(1, int(round(max(0.1, trk.duration_seconds) * 352800)))
                    done_pcm_frames = 0
                    use_sliced = bool(eff_workers > 1 and trk.duration_seconds >= 12.0)
                    if use_sliced:
                        pcm_sdm_states = None
                        for dsd_chunk, nf in iter_pcm_modulated_dsd_chunks(
                            trk.source_path,
                            src_channels,
                            out_channels,
                            start_sec=trk.start_sec,
                            end_sec=trk.end_sec,
                            sdm_order=sdm_order,
                            sdm_dither=sdm_dither,
                            dsd_preset=dsd_preset,
                            custom_profile=custom_profile,
                            downmix_stereo=force_downmix_stereo,
                            dc_block=dc_block,
                            phase_invert=phase_invert,
                            channel_map=channel_map,
                            hdcd_mode=hdcd_mode,
                            deemphasis=trk_deemph,
                            gain_db=trk_gain,
                            pre_sdm_limiter=pre_sdm_limiter,
                            chunk_sec=4.0,
                            workers=0 if workers == 0 else eff_workers,
                            cancel_event=cancel_event,
                        ):
                            if cancel_event is not None and cancel_event.is_set():
                                raise BuildCancelledError("Build cancelled by user.")
                            writer.write_planar(dsd_chunk)
                            del dsd_chunk
                            done_pcm_frames += nf
                            if progress_cb:
                                frac = min(0.98, done_pcm_frames / est_pcm_frames)
                                progress_cb(
                                    step_offset + idx + frac,
                                    total_steps,
                                    f"{mode_label} {area_label} track {idx + 1}/{len(tracks)}: {trk.title} ({int(frac * 100)}%)",
                                )
                    else:
                        mod = StreamingDsdModulator(
                            channels=out_channels,
                            sdm_order=sdm_order,
                            sdm_dither=sdm_dither,
                            dsd_preset=dsd_preset,
                            sdm_states=pcm_sdm_states if gapless else None,
                            custom_profile=custom_profile,
                            workers=eff_workers,
                        )
                        try:
                            for pcm_chunk, is_last in iter_pcm_float32_chunks(
                                trk.source_path,
                                src_channels,
                                start_sec=trk.start_sec,
                                end_sec=trk.end_sec,
                                dsd_preset=dsd_preset,
                                downmix_stereo=force_downmix_stereo,
                                dc_block=dc_block,
                                phase_invert=phase_invert,
                                channel_map=channel_map,
                                hdcd_mode=hdcd_mode,
                                deemphasis=trk_deemph,
                                gain_db=trk_gain,
                                pre_sdm_limiter=pre_sdm_limiter,
                                chunk_sec=2.0,
                                cancel_event=cancel_event,
                            ):
                                if cancel_event is not None and cancel_event.is_set():
                                    raise BuildCancelledError("Build cancelled by user.")
                                nf = pcm_chunk.shape[0]
                                dsd_chunk = mod.process_chunk(pcm_chunk, is_last=is_last)
                                writer.write_planar(dsd_chunk)
                                del pcm_chunk, dsd_chunk
                                done_pcm_frames += nf
                                if progress_cb and not is_last:
                                    frac = min(0.98, done_pcm_frames / est_pcm_frames)
                                    progress_cb(
                                        step_offset + idx + frac,
                                        total_steps,
                                        f"{mode_label} {area_label} track {idx + 1}/{len(tracks)}: {trk.title} ({int(frac * 100)}%)",
                                    )
                            pcm_sdm_states = mod.sdm_states if gapless else None
                        finally:
                            mod.close()
                else:
                    pcm_sdm_states = None
                    ext = os.path.splitext(trk.source_path)[1].lower()
                    it = (
                        iter_dsf_planar_chunks(trk.source_path, trk.start_sec, trk.end_sec)
                        if ext == ".dsf"
                        else iter_dff_planar_chunks(trk.source_path, trk.start_sec, trk.end_sec)
                    )
                    est_dsd_bytes = max(1, int(round(max(0.1, trk.duration_seconds) * 352800)))
                    done_dsd_bytes = 0
                    for ch_chunk in it:
                        if cancel_event is not None and cancel_event.is_set():
                            raise BuildCancelledError("Build cancelled by user.")
                        writer.write_planar(ch_chunk)
                        if ch_chunk:
                            done_dsd_bytes += len(ch_chunk[0])
                        del ch_chunk
                        if progress_cb:
                            frac = min(0.98, done_dsd_bytes / est_dsd_bytes)
                            progress_cb(
                                step_offset + idx + frac,
                                total_steps,
                                f"{mode_label} {area_label} track {idx + 1}/{len(tracks)}: {trk.title} ({int(frac * 100)}%)",
                            )
                slen, fcnt, carry_ch = writer.finish(keep_carry=keep_next)
                _record_meta(slen, fcnt, pregap_frames)
            elif use_dst and (_can_stream_pcm(trk) or _can_stream_plain_dsd64(trk, trk_gain, trk_deemph)):
                with tempfile.TemporaryDirectory(prefix="sacd_sdst_") as tmp_dir:
                    def _iter_streamed_dst_frames() -> Iterator[bytes]:
                        nonlocal pcm_sdm_states, carry_ch
                        bufs = [bytearray() for _ in range(out_channels)]
                        if pregap_frames > 0:
                            sil = b"\x69" * (pregap_frames * DSD_FRAME_BYTES_PER_CH)
                            for c in range(out_channels):
                                bufs[c].extend(sil)
                            carry_ch = None
                        elif carry_ch is not None and len(carry_ch) == out_channels:
                            for c in range(out_channels):
                                bufs[c].extend(carry_ch[c])
                            carry_ch = None

                        def _drain_full_chunks() -> Iterator[bytes]:
                            while min(len(b) for b in bufs) >= DST_CHUNK_BYTES_PER_CH:
                                chunk = [bytes(bufs[c][:DST_CHUNK_BYTES_PER_CH]) for c in range(out_channels)]
                                for c in range(out_channels):
                                    del bufs[c][:DST_CHUNK_BYTES_PER_CH]
                                yield from encode_planar_chunk_to_dst_frames(
                                    chunk,
                                    sample_rate=2822400,
                                    title=trk.title,
                                    tmp_dir=tmp_dir,
                                )
                                del chunk

                        if _can_stream_pcm(trk):
                            est_pcm_frames = max(1, int(round(max(0.1, trk.duration_seconds) * 352800)))
                            done_pcm_frames = 0
                            use_sliced = bool(eff_workers > 1 and trk.duration_seconds >= 12.0)
                            if use_sliced:
                                pcm_sdm_states = None
                                for dsd_chunk, nf in iter_pcm_modulated_dsd_chunks(
                                    trk.source_path,
                                    src_channels,
                                    out_channels,
                                    start_sec=trk.start_sec,
                                    end_sec=trk.end_sec,
                                    sdm_order=sdm_order,
                                    sdm_dither=sdm_dither,
                                    dsd_preset=dsd_preset,
                                    custom_profile=custom_profile,
                                    downmix_stereo=force_downmix_stereo,
                                    dc_block=dc_block,
                                    phase_invert=phase_invert,
                                    channel_map=channel_map,
                                    hdcd_mode=hdcd_mode,
                                    deemphasis=trk_deemph,
                                    gain_db=trk_gain,
                                    pre_sdm_limiter=pre_sdm_limiter,
                                    chunk_sec=4.0,
                                    workers=0 if workers == 0 else eff_workers,
                                    cancel_event=cancel_event,
                                ):
                                    if cancel_event is not None and cancel_event.is_set():
                                        raise BuildCancelledError("Build cancelled by user.")
                                    mlen = min(len(c) for c in dsd_chunk)
                                    if mlen > 0:
                                        for c in range(out_channels):
                                            bufs[c].extend(dsd_chunk[c][:mlen])
                                    del dsd_chunk
                                    yield from _drain_full_chunks()
                                    done_pcm_frames += nf
                                    if progress_cb:
                                        frac = min(0.98, done_pcm_frames / est_pcm_frames)
                                        progress_cb(
                                            step_offset + idx + frac,
                                            total_steps,
                                            f"{mode_label} {area_label} track {idx + 1}/{len(tracks)}: {trk.title} ({int(frac * 100)}%)",
                                        )
                            else:
                                mod = StreamingDsdModulator(
                                    channels=out_channels,
                                    sdm_order=sdm_order,
                                    sdm_dither=sdm_dither,
                                    dsd_preset=dsd_preset,
                                    sdm_states=pcm_sdm_states if gapless else None,
                                    custom_profile=custom_profile,
                                    workers=eff_workers,
                                )
                                try:
                                    for pcm_chunk, is_last in iter_pcm_float32_chunks(
                                        trk.source_path,
                                        src_channels,
                                        start_sec=trk.start_sec,
                                        end_sec=trk.end_sec,
                                        dsd_preset=dsd_preset,
                                        downmix_stereo=force_downmix_stereo,
                                        dc_block=dc_block,
                                        phase_invert=phase_invert,
                                        channel_map=channel_map,
                                        hdcd_mode=hdcd_mode,
                                        deemphasis=trk_deemph,
                                        gain_db=trk_gain,
                                        pre_sdm_limiter=pre_sdm_limiter,
                                        chunk_sec=2.0,
                                        cancel_event=cancel_event,
                                    ):
                                        if cancel_event is not None and cancel_event.is_set():
                                            raise BuildCancelledError("Build cancelled by user.")
                                        nf = pcm_chunk.shape[0]
                                        dsd_chunk = mod.process_chunk(pcm_chunk, is_last=is_last)
                                        del pcm_chunk
                                        mlen = min(len(c) for c in dsd_chunk)
                                        if mlen > 0:
                                            for c in range(out_channels):
                                                bufs[c].extend(dsd_chunk[c][:mlen])
                                        del dsd_chunk
                                        yield from _drain_full_chunks()
                                        done_pcm_frames += nf
                                        if progress_cb and not is_last:
                                            frac = min(0.98, done_pcm_frames / est_pcm_frames)
                                            progress_cb(
                                                step_offset + idx + frac,
                                                total_steps,
                                                f"{mode_label} {area_label} track {idx + 1}/{len(tracks)}: {trk.title} ({int(frac * 100)}%)",
                                            )
                                    pcm_sdm_states = mod.sdm_states if gapless else None
                                finally:
                                    mod.close()
                        else:
                            pcm_sdm_states = None
                            ext = os.path.splitext(trk.source_path)[1].lower()
                            it = (
                                iter_dsf_planar_chunks(trk.source_path, trk.start_sec, trk.end_sec)
                                if ext == ".dsf"
                                else iter_dff_planar_chunks(trk.source_path, trk.start_sec, trk.end_sec)
                            )
                            est_dsd_bytes = max(1, int(round(max(0.1, trk.duration_seconds) * 352800)))
                            done_dsd_bytes = 0
                            for ch_chunk in it:
                                if cancel_event is not None and cancel_event.is_set():
                                    raise BuildCancelledError("Build cancelled by user.")
                                mlen = min(len(c) for c in ch_chunk)
                                if mlen > 0:
                                    for c in range(out_channels):
                                        bufs[c].extend(ch_chunk[c][:mlen])
                                    done_dsd_bytes += mlen
                                del ch_chunk
                                yield from _drain_full_chunks()
                                if progress_cb:
                                    frac = min(0.98, done_dsd_bytes / est_dsd_bytes)
                                    progress_cb(
                                        step_offset + idx + frac,
                                        total_steps,
                                        f"{mode_label} {area_label} track {idx + 1}/{len(tracks)}: {trk.title} ({int(frac * 100)}%)",
                                    )

                        # Flush final remainder aligned to DST frame unit size (4704 B/ch)
                        rem = min(len(b) for b in bufs)
                        aligned = (rem // unit_bytes) * unit_bytes
                        if aligned > 0:
                            tail = [bytes(bufs[c][:aligned]) for c in range(out_channels)]
                            for c in range(out_channels):
                                del bufs[c][:aligned]
                            yield from encode_planar_chunk_to_dst_frames(
                                tail,
                                sample_rate=2822400,
                                title=trk.title,
                                tmp_dir=tmp_dir,
                            )
                            del tail
                        leftover = min(len(b) for b in bufs)
                        if leftover > 0:
                            if keep_next:
                                carry_ch = [bytes(bufs[c][:leftover]) for c in range(out_channels)]
                            else:
                                tail = [bytes(bufs[c][:leftover]) for c in range(out_channels)]
                                yield from encode_planar_chunk_to_dst_frames(
                                    tail,
                                    sample_rate=2822400,
                                    title=trk.title,
                                    tmp_dir=tmp_dir,
                                )
                                carry_ch = None
                        else:
                            carry_ch = None

                    slen, fcnt = _pack_and_write_dst_frames_streaming(
                        out_f,
                        _iter_streamed_dst_frames(),
                        out_channels,
                        cur_frame,
                    )
                _record_meta(slen, fcnt, pregap_frames)
            else:
                kind, payload = _prepare_fallback_track(idx, trk, trk_gain, trk_deemph, pregap_frames)
                if kind == "dst_frames":
                    slen, fcnt = _pack_and_write_dst_frames_streaming(out_f, iter(payload), out_channels, cur_frame)  # type: ignore[arg-type]
                elif use_dst:
                    with tempfile.TemporaryDirectory(prefix="sacd_fdst_") as tmp_dir:
                        in_dsf = os.path.join(tmp_dir, "in.dsf")
                        _write_dsd64_dsf_from_track(payload, in_dsf)  # type: ignore[arg-type]
                        slen, fcnt = _pack_and_write_dst_frames_streaming(
                            out_f,
                            iter_dst_frames_from_dsf_chunked(
                                in_dsf,
                                title=trk.title,
                                cancel_event=cancel_event,
                                workers=eff_workers,
                            ),
                            out_channels,
                            cur_frame,
                        )
                else:
                    slen, fcnt = _write_fallback_track_plain(payload, keep_carry=False)  # type: ignore[arg-type]
                del payload
                _record_meta(slen, fcnt, pregap_frames)
            gc.collect()

    toc2_lsn = cur_lsn
    area_toc = _build_area_toc(
        eff_mch,
        out_channels,
        audio_start_lsn,
        tracks,
        track_lsns,
        track_sector_lens,
        track_frames,
        album_artist,
        use_dst=use_dst,
        track_start_frames=track_start_frames,
        track_active_frames=track_active_frames,
    )
    out_f.write(area_toc)
    end_pos = out_f.tell()
    out_f.seek(toc1_lsn * SECTOR_SIZE)
    out_f.write(area_toc)
    out_f.seek(end_pos)
    next_lsn = toc2_lsn + toc_sectors
    return {
        "toc1_lsn": toc1_lsn,
        "toc2_lsn": toc2_lsn,
        "toc_sectors": toc_sectors,
        "next_lsn": next_lsn,
    }


def build_sacd_iso(
    tracks: Optional[List[DsdTrack]] = None,
    output_iso_path: str = "",
    album_title: str = "SACD Album",
    album_artist: str = "Unknown Artist",
    catalog: str = "SACD-0001",
    year: int = 2026,
    month: int = 1,
    day: int = 1,
    progress_cb=None,
    mch_tracks: Optional[List[DsdTrack]] = None,
    use_dst: bool = False,
    genre: str = "",
    publisher: str = "",
    copyright_str: str = "",
    cancel_event=None,
    gapless: bool = True,
    crossfade_sec: float = 0.0,
    sdm_order: str = "5th",
    sdm_dither: str = "tpdf",
    dsd_preset: str = "balanced",
    custom_profile: Optional[dict] = None,
    auto_stereo_downmix: bool = False,
    dc_block: bool = False,
    phase_invert: bool = False,
    channel_map: str = "default",
    workers: int = 0,
    pre_sdm_limiter: str = "off",
    hdcd_mode: str = "off",
    deemphasis_mode: str = "off",
    target_lufs: Optional[float] = None,
    lufs_mode: str = "album",
    gain_db: float = 0.0,
    auto_headroom: bool = False,
    pcm_gain_db: float = 0.0,
):
    """
    Build an SACD ISO from stereo tracks (`tracks`), multichannel tracks (`mch_tracks`), or both.
    Streams tracks incrementally to disk so peak RAM stays bounded even on long multichannel albums.
    Supports DST compression, gapless authoring, PCM crossfades, INDEX 00 pre-gaps,
    custom SDM JSON profiles (orders 3-8), mastering DSP (Pre-SDM limiter/soft-clipper,
    HDCD decode, IEC 60908 de-emphasis, Target LUFS normalization, Album Gain / Peak-Safe Headroom,
    DC block, phase invert, channel remap), ITU-R BS.775 Auto Dual-Area stereo downmix,
    lossless ISO track compilation, and parallel encoding.
    """
    stereo_list: List[DsdTrack] = []
    mch_list: List[DsdTrack] = list(mch_tracks) if mch_tracks else []

    if tracks:
        if all(t.channels == 2 for t in tracks):
            stereo_list = list(tracks)
        elif all(t.channels > 2 for t in tracks) and not mch_list:
            mch_list = list(tracks)
        else:
            raise ValueError("Cannot mix stereo (2ch) and multichannel tracks in the same area list.")

    if not stereo_list and not mch_list:
        raise ValueError("At least one stereo or multichannel DSD track is required.")

    do_auto_downmix = bool(auto_stereo_downmix and mch_list and not stereo_list)
    total_steps = len(stereo_list) + len(mch_list) + (len(mch_list) if do_auto_downmix else 0) + 1
    step_cursor = 0
    mch_precomputed_gains: Optional[List[float]] = None

    if do_auto_downmix:
        if target_lufs is not None or auto_headroom or abs(float(gain_db or 0.0)) > 1e-6 or abs(float(pcm_gain_db or 0.0)) > 1e-6:
            mch_precomputed_gains = _compute_area_lufs_gains(
                mch_list,
                target_lufs=target_lufs,
                lufs_mode=lufs_mode,
                dc_block=dc_block,
                hdcd_mode=hdcd_mode,
                deemphasis_mode=deemphasis_mode,
                workers=workers,
                progress_cb=progress_cb,
                step_offset=0,
                total_steps=total_steps,
                cancel_event=cancel_event,
                gain_db=gain_db,
                auto_headroom=auto_headroom,
                pcm_gain_db=pcm_gain_db,
            )

    out_dir = os.path.dirname(os.path.abspath(output_iso_path))
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)

    cur_lsn = AREA_TOC_START_LSN
    area1 = None
    area2 = None
    completed_ok = False
    try:
        with open(output_iso_path, "wb") as out:
            out.write(b"\x00" * (AREA_TOC_START_LSN * SECTOR_SIZE))

            if stereo_list or do_auto_downmix:
                area1 = _stream_area_to_iso(
                    out,
                    stereo_list if stereo_list else mch_list,
                    False,
                    cur_lsn,
                    album_artist,
                    step_cursor,
                    total_steps,
                    progress_cb=progress_cb,
                    use_dst=use_dst,
                    cancel_event=cancel_event,
                    gapless=gapless,
                    crossfade_sec=crossfade_sec,
                    sdm_order=sdm_order,
                    sdm_dither=sdm_dither,
                    dsd_preset=dsd_preset,
                    custom_profile=custom_profile,
                    dc_block=dc_block,
                    phase_invert=phase_invert,
                    channel_map=channel_map,
                    workers=workers,
                    pre_sdm_limiter=pre_sdm_limiter,
                    hdcd_mode=hdcd_mode,
                    deemphasis_mode=deemphasis_mode,
                    target_lufs=target_lufs,
                    lufs_mode=lufs_mode,
                    precomputed_gains=mch_precomputed_gains if do_auto_downmix else None,
                    gain_db=gain_db,
                    auto_headroom=auto_headroom,
                    pcm_gain_db=pcm_gain_db,
                    force_downmix_stereo=do_auto_downmix,
                )
                cur_lsn = area1["next_lsn"]
                step_cursor += len(stereo_list) if stereo_list else len(mch_list)

            if mch_list:
                area2 = _stream_area_to_iso(
                    out,
                    mch_list,
                    True,
                    cur_lsn,
                    album_artist,
                    step_cursor,
                    total_steps,
                    progress_cb=progress_cb,
                    use_dst=use_dst,
                    cancel_event=cancel_event,
                    gapless=gapless,
                    crossfade_sec=crossfade_sec,
                    sdm_order=sdm_order,
                    sdm_dither=sdm_dither,
                    dsd_preset=dsd_preset,
                    custom_profile=custom_profile,
                    dc_block=dc_block,
                    phase_invert=phase_invert,
                    channel_map=channel_map,
                    workers=workers,
                    pre_sdm_limiter=pre_sdm_limiter,
                    hdcd_mode=hdcd_mode,
                    deemphasis_mode=deemphasis_mode,
                    target_lufs=target_lufs,
                    lufs_mode=lufs_mode,
                    precomputed_gains=mch_precomputed_gains,
                    gain_db=gain_db,
                    auto_headroom=auto_headroom,
                    pcm_gain_db=pcm_gain_db,
                    force_downmix_stereo=False,
                )
                cur_lsn = area2["next_lsn"]

            if cancel_event is not None and cancel_event.is_set():
                raise BuildCancelledError("Build cancelled by user.")

            total_sectors = cur_lsn
            if progress_cb:
                progress_cb(total_steps - 1, total_steps, "Finalizing SACD ISO header...")

            pvd = _build_iso9660_pvd(album_title, total_sectors)
            term = _build_iso9660_terminator()
            mtoc = _build_master_toc(
                area1["toc1_lsn"] if area1 else 0,
                area1["toc2_lsn"] if area1 else 0,
                area1["toc_sectors"] if area1 else 0,
                area2["toc1_lsn"] if area2 else 0,
                area2["toc2_lsn"] if area2 else 0,
                area2["toc_sectors"] if area2 else 0,
                catalog,
                year,
                month,
                day,
                genre=genre,
            )
            mtext = _build_master_text(album_title, album_artist, publisher=publisher, copyright_str=copyright_str)
            empty_mtext = b"SACDText" + b"\x00" * (SECTOR_SIZE - 8)
            man_sec = b"SACD_Man" + b"\x00" * (SECTOR_SIZE - 8)

            out.seek(0)
            out.write(b"\x00" * (16 * SECTOR_SIZE))
            out.write(pvd)
            out.write(term)
            out.write(b"\x00" * ((510 - 18) * SECTOR_SIZE))
            for _ in range(3):
                out.write(mtoc)
                out.write(mtext)
                for _ in range(7):
                    out.write(empty_mtext)
                out.write(man_sec)
            out.write(b"\x00" * (4 * SECTOR_SIZE))
            out.flush()
        completed_ok = True
    finally:
        if not completed_ok and os.path.isfile(output_iso_path):
            try:
                os.remove(output_iso_path)
            except OSError:
                pass
        gc.collect()

    if progress_cb:
        progress_cb(total_steps, total_steps, "Done.")

