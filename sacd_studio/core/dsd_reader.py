"""
DSF, DFF (DSDIFF), WavPack DSD (.wv), and PCM (.flac / .wav) readers for SACD ISO authoring.
Supports stereo (2ch) and multichannel (4ch / 5ch / 6ch) streams plus ID3v2, DIIN, APEv2, and FFprobe metadata.
PCM inputs (.flac / .wav) are resampled to 2.8224 MHz and sigma-delta modulated to 1-bit DSD64.
"""

import ctypes
import json
import os
import queue
import re
import struct
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from functools import lru_cache
from typing import Dict, Generator, Iterator, List, Optional, Tuple

import numpy as np

from sacd_studio.core.cue_utils import parse_cue_sheet
from sacd_studio.dsp.loudness import scan_audio_loudness
from sacd_studio.dsp.mastering import (
    StreamingPreSdmLimiter,
    apply_gain_db,
    apply_pre_sdm_limiter,
    compute_target_lufs_gain_db,
    deemphasis_ffmpeg_filter,
    should_apply_hdcd,
)
from sacd_studio.dsp.sdm_native import _Sdm5State, _SdmStateEx, load_sdm_details
from sacd_studio.services.tools_manager import find_sdm_library, find_tool_binary, get_parallel_workers

_SUPPORTED_DSD_RATES = (2822400, 5644800, 11289600, 22579200)  # DSD64, DSD128, DSD256, DSD512
_BIT_REV = bytes(int(f"{b:08b}"[::-1], 2) for b in range(256))

SDM_ORDER_MAP = {
    "5th": 0,
    "5th-order": 0,
    "5th-order crfb": 0,
    "standard": 0,
    "gentle": 1,
    "5th_gentle": 1,
    "5th-gentle": 1,
    "5th-order gentle": 1,
    "5th-order gentle rolloff": 1,
    "7th": 2,
    "7th-order": 2,
    "7th-order crfb": 2,
    "7th-order mastering": 2,
    "8th": 3,
    "8th_clans": 3,
    "8th-clans": 3,
    "8th-order": 3,
    "8th-order clans": 3,
    "clans": 3,
}

SDM_DITHER_MAP = {
    "tpdf": 0,
    "rpdf": 1,
    "shaped": 2,
    "shaped tpdf": 2,
    "none": 3,
    "off": 3,
}

DSD_PRESETS = {
    "fast": {"half_taps": 8, "window": "blackman", "beta": 0.0, "soxr_prec": 20, "aresample_taps": 32},
    "balanced": {"half_taps": 16, "window": "kaiser", "beta": 9.0, "soxr_prec": 28, "aresample_taps": 64},
    "archival": {"half_taps": 32, "window": "kaiser", "beta": 12.0, "soxr_prec": 33, "aresample_taps": 128},
}

BUILTIN_SDM_PROFILES: Dict[str, dict] = {
    "5th CRFB": {
        "name": "5th CRFB",
        "order": 5,
        "c": [0.000816, 0.00912, 0.0558, 0.218, 0.595],
        "g": [0.00066, 0.00215],
        "clamp": 4.0,
    },
    "5th Gentle": {
        "name": "5th Gentle",
        "order": 5,
        "c": [0.0001940, 0.0030694, 0.0241873, 0.1319137, 0.4682345],
        "g": [0.0005464, 0.0018845],
        "clamp": 3.5,
    },
    "7th Mastering": {
        "name": "7th Mastering",
        "order": 7,
        "c": [0.00000281, 0.00006558, 0.00083172, 0.00674954, 0.04109238, 0.17595635, 0.53399579],
        "g": [0.00022916, 0.00114501, 0.00218555],
        "clamp": 3.5,
    },
    "8th CLANS": {
        "name": "8th CLANS",
        "order": 8,
        "c": [
            1.2960354127e-07, 4.3078234562e-06, 6.9114541284e-05, 7.9112636767e-04,
            6.2300438250e-03, 3.8355601561e-02, 1.6841480516e-01, 5.2421497682e-01,
        ],
        "g": [7.1562781618e-05, 5.1558977102e-04, 1.2685764898e-03, 1.9425968174e-03],
        "clamp": 3.5,
    },
}


def load_sdm_profile(json_path: str) -> dict:
    with open(json_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    order = int(data["order"])
    if not (3 <= order <= 8):
        raise ValueError(f"Custom SDM order must be 3..8, got {order}.")
    c = [float(v) for v in data["c"]]
    g = [float(v) for v in data.get("g", [])]
    if len(c) != order:
        raise ValueError(f"Expected {order} 'c' coefficients, got {len(c)}.")
    expected_g = order // 2
    if len(g) < expected_g:
        g = g + [0.0] * (expected_g - len(g))
    return {
        "name": str(data.get("name") or os.path.splitext(os.path.basename(json_path))[0]),
        "order": order,
        "c": c,
        "g": g[:expected_g],
        "clamp": float(data.get("clamp", 3.5)),
    }


def save_sdm_profile(profile: dict, json_path: str) -> str:
    os.makedirs(os.path.dirname(os.path.abspath(json_path)), exist_ok=True)
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(profile, f, indent=2)
    return json_path


_SDM5_DLL = None
_SDM_HAS_EX = False
_SDM_HAS_CUSTOM = False
_SDM_HAS_EDC = False
_FFMPEG_SOXR_CACHE: Optional[bool] = None


def _load_sdm5_dll():
    global _SDM5_DLL, _SDM_HAS_EX, _SDM_HAS_CUSTOM, _SDM_HAS_EDC
    dll, has_ex, has_custom, has_edc = load_sdm_details()
    _SDM5_DLL = dll
    _SDM_HAS_EX = has_ex
    _SDM_HAS_CUSTOM = has_custom
    _SDM_HAS_EDC = has_edc
    return dll


def _ffmpeg_has_soxr(ffmpeg_path: str) -> bool:
    global _FFMPEG_SOXR_CACHE
    if _FFMPEG_SOXR_CACHE is not None:
        return _FFMPEG_SOXR_CACHE
    try:
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        res = subprocess.run([ffmpeg_path, "-buildconf"], capture_output=True, text=True, creationflags=creation_flags)
        _FFMPEG_SOXR_CACHE = "--enable-libsoxr" in (res.stdout or "")
    except Exception:
        _FFMPEG_SOXR_CACHE = False
    return _FFMPEG_SOXR_CACHE


@lru_cache(maxsize=16)
def _get_polyphase_8x_taps(half_taps: int = 8, window: str = "blackman", beta: float = 9.0):
    """Return `(branches_list, rev_matrix_2d, branch_stride)` for 8x polyphase FIR."""
    up = 8
    h_taps = max(1, int(half_taps))
    n_taps = 2 * h_taps * up + 1
    k = np.arange(n_taps, dtype=np.float64) - h_taps * up
    win = np.kaiser(n_taps, float(beta)) if window == "kaiser" else np.blackman(n_taps)
    h = np.sinc(k / up) * win

    branch_stride = 2 * h_taps + 1
    branches: List[np.ndarray] = []
    rev_mat = np.zeros((up, branch_stride), dtype=np.float64)
    for phase in range(up):
        taps = h[phase::up].copy()
        taps /= np.sum(taps)
        branches.append(taps)
        rev_mat[phase, : len(taps)] = taps[::-1]
    return branches, np.ascontiguousarray(rev_mat, dtype=np.float64), branch_stride


def _run_polyphase_8x_c(
    padded: np.ndarray,
    emit_n: int,
    branches: List[np.ndarray],
    rev_mat: np.ndarray,
    branch_stride: int,
    workers: int = 1,
    pool: Optional[ThreadPoolExecutor] = None,
) -> np.ndarray:
    """Execute 8x polyphase FIR using native C kernel (optionally parallelized across time slices)."""
    if emit_n <= 0:
        return np.empty(0, dtype=np.float64)

    sdm5 = _load_sdm5_dll()
    if sdm5 is not None and hasattr(sdm5, "sdm_polyphase_upsample_8x"):
        padded_c = np.ascontiguousarray(padded, dtype=np.float64)
        out = np.empty(emit_n * 8, dtype=np.float64)
        rev_ptr = rev_mat.ctypes.data_as(ctypes.POINTER(ctypes.c_double))
        pad_addr = padded_c.ctypes.data
        out_addr = out.ctypes.data
        eff_w = min(max(1, int(workers)), 16)

        if eff_w > 1 and emit_n >= 65536:
            step = (emit_n + eff_w - 1) // eff_w
            slices = [(s, min(emit_n, s + step)) for s in range(0, emit_n, step)]

            def _run_slice(se: Tuple[int, int]) -> None:
                s, e = se
                p_ptr = ctypes.cast(pad_addr + s * 8, ctypes.POINTER(ctypes.c_double))
                o_ptr = ctypes.cast(out_addr + s * 64, ctypes.POINTER(ctypes.c_double))
                sdm5.sdm_polyphase_upsample_8x(p_ptr, e - s, rev_ptr, branch_stride, o_ptr)

            if pool is not None:
                list(pool.map(_run_slice, slices))
            else:
                with ThreadPoolExecutor(max_workers=len(slices)) as local_pool:
                    list(local_pool.map(_run_slice, slices))
        else:
            sdm5.sdm_polyphase_upsample_8x(
                padded_c.ctypes.data_as(ctypes.POINTER(ctypes.c_double)),
                emit_n,
                rev_ptr,
                branch_stride,
                out.ctypes.data_as(ctypes.POINTER(ctypes.c_double)),
            )
        return out

    out_2d = np.empty((emit_n, 8), dtype=np.float64)
    for phase, taps in enumerate(branches):
        out_2d[:, phase] = np.convolve(padded, taps, mode="valid")[:emit_n]
    return out_2d.ravel()


def _polyphase_upsample_8x(
    sig: np.ndarray,
    half_taps: int = 8,
    window: str = "blackman",
    beta: float = 9.0,
    workers: int = 1,
) -> np.ndarray:
    """8x windowed-sinc polyphase FIR low-pass upsampler (C-accelerated with NumPy fallback)."""
    branches, rev_mat, branch_stride = _get_polyphase_8x_taps(half_taps, window, beta)
    padded = np.pad(sig.astype(np.float64), (half_taps, half_taps), mode="edge")
    return _run_polyphase_8x_c(padded, len(sig), branches, rev_mat, branch_stride, workers=workers)


@dataclass
class DsdTrack:
    title: str
    channels: int
    sample_rate: int
    sample_count: int  # per channel
    channel_data: List[bytes]  # normalized to MSB-first planar [ch0_bytes, ..., chN_bytes] (empty if probed only)
    artist: str = ""
    album: str = ""
    album_artist: str = ""
    composer: str = ""
    songwriter: str = ""
    arranger: str = ""
    isrc: str = ""
    year: Optional[int] = None
    genre: str = ""
    source_path: str = ""
    start_sec: float = 0.0
    end_sec: Optional[float] = None
    pregap_sec: float = 0.0
    iso_source_path: str = ""
    iso_area_index: int = 0
    iso_track_index: int = 0
    iso_start_lsn: int = 0
    iso_length_lsn: int = 0
    iso_is_dst: bool = False
    pre_emphasis: bool = False

    @property
    def duration_seconds(self) -> float:
        return self.sample_count / self.sample_rate


def _syncsafe_to_int(b: bytes) -> int:
    return ((b[0] & 0x7F) << 21) | ((b[1] & 0x7F) << 14) | ((b[2] & 0x7F) << 7) | (b[3] & 0x7F)


def _decode_id3_text(raw: bytes) -> str:
    if not raw:
        return ""
    enc = raw[0]
    data = raw[1:]
    try:
        if enc == 0:
            text = data.decode("latin-1", errors="replace")
        elif enc == 1:
            text = data.decode("utf-16", errors="replace")
        elif enc == 2:
            text = data.decode("utf-16-be", errors="replace")
        elif enc == 3:
            text = data.decode("utf-8", errors="replace")
        else:
            text = raw.decode("latin-1", errors="replace")
    except Exception:
        text = data.decode("latin-1", errors="replace")
    return text.rstrip("\x00").strip()


def _parse_id3v2(data: bytes) -> Dict[str, str]:
    tags: Dict[str, str] = {}
    if len(data) < 10 or data[:3] != b"ID3":
        return tags
    ver_major = data[3]
    flags = data[5]
    tag_size = _syncsafe_to_int(data[6:10])
    pos = 10
    end = min(len(data), 10 + tag_size)

    if flags & 0x40 and pos + 4 <= end:
        ext_size = _syncsafe_to_int(data[pos : pos + 4]) if ver_major == 4 else struct.unpack(">I", data[pos : pos + 4])[0]
        pos += ext_size if ver_major == 4 else (ext_size + 4)

    frame_map = {
        "TIT2": "title",
        "TPE1": "artist",
        "TPE2": "album_artist",
        "TALB": "album",
        "TCOM": "composer",
        "TEXT": "songwriter",
        "TPE4": "arranger",
        "TSRC": "isrc",
        "TDRC": "year",
        "TYER": "year",
        "TCON": "genre",
    }

    while pos + 10 <= end:
        fid_raw = data[pos : pos + 4]
        if fid_raw == b"\x00\x00\x00\x00":
            break
        try:
            fid = fid_raw.decode("ascii")
        except UnicodeDecodeError:
            break
        if ver_major == 4:
            fsize = _syncsafe_to_int(data[pos + 4 : pos + 8])
        else:
            fsize = struct.unpack(">I", data[pos + 4 : pos + 8])[0]
        pos += 10
        if fsize <= 0 or pos + fsize > end:
            break
        payload = data[pos : pos + fsize]
        pos += fsize

        if fid in frame_map:
            key = frame_map[fid]
            val = _decode_id3_text(payload)
            if val and (key not in tags or fid == "TDRC"):
                tags[key] = val

    return tags


def _parse_apev2_from_file(path: str) -> Dict[str, str]:
    """Read APEv2 footer tags commonly embedded in .wv (WavPack) files."""
    tags: Dict[str, str] = {}
    size = os.path.getsize(path)
    if size < 32:
        return tags
    with open(path, "rb") as f:
        # Check for APEv2 footer at EOF or before 128-byte ID3v1 tag
        footer_pos = None
        for offset in (32, 160):
            if size >= offset:
                f.seek(size - offset)
                if f.read(8) == b"APETAGEX":
                    footer_pos = size - offset
                    break
        if footer_pos is None:
            return tags

        f.seek(footer_pos)
        footer = f.read(32)
        _magic, _ver, tag_size, item_count, _flags = struct.unpack("<8sIIII", footer[:24])
        items_start = footer_pos + 32 - tag_size
        if items_start < 0 or tag_size < 32:
            return tags

        f.seek(items_start)
        raw = f.read(tag_size - 32)

    key_map = {
        "title": "title",
        "artist": "artist",
        "album artist": "album_artist",
        "albumartist": "album_artist",
        "album": "album",
        "composer": "composer",
        "songwriter": "songwriter",
        "lyricist": "songwriter",
        "arranger": "arranger",
        "isrc": "isrc",
        "year": "year",
        "date": "year",
        "genre": "genre",
    }

    pos = 0
    for _ in range(item_count):
        if pos + 8 > len(raw):
            break
        val_len, item_flags = struct.unpack("<II", raw[pos : pos + 8])
        pos += 8
        nul = raw.find(b"\x00", pos)
        if nul == -1:
            break
        key = raw[pos:nul].decode("ascii", errors="replace").strip().lower()
        pos = nul + 1
        val_bytes = raw[pos : pos + val_len]
        pos += val_len
        # Skip binary items (flags bits 1..2 == 1)
        if ((item_flags >> 1) & 3) == 0 and key in key_map:
            val = val_bytes.decode("utf-8", errors="replace").replace("\x00", "; ").strip()
            if val:
                tags[key_map[key]] = val
    return tags


def _parse_year(val: str) -> Optional[int]:
    m = re.search(r"\b(19\d{2}|20\d{2})\b", val or "")
    return int(m.group(1)) if m else None


def _normalize_isrc(val: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9]", "", (val or "").strip()).upper()
    return cleaned[:12]


def _read_dsf(path: str, fallback_name: Optional[str] = None) -> DsdTrack:
    with open(path, "rb") as f:
        header = f.read(28)
        if header[:4] != b"DSD ":
            raise ValueError(f"Not a valid DSF file: {path}")
        _dsd_chunk_size, _file_size, metadata_offset = struct.unpack("<QQQ", header[4:28])

        fmt_id = f.read(4)
        if fmt_id != b"fmt ":
            raise ValueError(f"Missing 'fmt ' chunk in DSF: {path}")
        fmt_size = struct.unpack("<Q", f.read(8))[0]
        fmt_data = f.read(fmt_size - 12)
        (
            _fmt_ver,
            _fmt_id,
            _ch_type,
            channels,
            sample_rate,
            bits_per_sample,
            sample_count,
            block_size_per_ch,
            _reserved,
        ) = struct.unpack("<IIIIIIQII", fmt_data[:40])

        if sample_rate not in _SUPPORTED_DSD_RATES:
            raise ValueError(f"Unsupported DSD sample rate {sample_rate} Hz (expected DSD64/128/256/512)")
        if bits_per_sample != 1:
            raise ValueError(f"Expected 1-bit DSD, got {bits_per_sample}-bit")

        data_id = f.read(4)
        if data_id != b"data":
            raise ValueError(f"Missing 'data' chunk in DSF: {path}")
        data_size = struct.unpack("<Q", f.read(8))[0] - 12
        raw = f.read(data_size)

        tags: Dict[str, str] = {}
        if metadata_offset > 0:
            f.seek(metadata_offset)
            id3_raw = f.read()
            tags = _parse_id3v2(id3_raw)

    bit_rev = bytes(int(f"{b:08b}"[::-1], 2) for b in range(256))
    ch_bufs = [bytearray() for _ in range(channels)]
    stride = block_size_per_ch * channels
    for off in range(0, len(raw), stride):
        for ch in range(channels):
            start = off + ch * block_size_per_ch
            block = raw[start : start + block_size_per_ch]
            ch_bufs[ch].extend(block.translate(bit_rev))

    total_bytes_per_ch = (sample_count + 7) // 8
    channel_data = [bytes(buf[:total_bytes_per_ch]) for buf in ch_bufs]
    fallback_title = fallback_name or os.path.splitext(os.path.basename(path))[0]
    return DsdTrack(
        title=tags.get("title") or fallback_title,
        channels=channels,
        sample_rate=sample_rate,
        sample_count=sample_count,
        channel_data=channel_data,
        artist=tags.get("artist", ""),
        album=tags.get("album", ""),
        album_artist=tags.get("album_artist", ""),
        composer=tags.get("composer", ""),
        songwriter=tags.get("songwriter", ""),
        arranger=tags.get("arranger", ""),
        isrc=_normalize_isrc(tags.get("isrc", "")),
        year=_parse_year(tags.get("year", "")),
        genre=tags.get("genre", ""),
    )


def _read_dff(path: str, fallback_name: Optional[str] = None) -> DsdTrack:
    with open(path, "rb") as f:
        form_id = f.read(4)
        if form_id != b"FRM8":
            raise ValueError(f"Not a valid DFF (DSDIFF) file: {path}")
        _form_size = struct.unpack(">Q", f.read(8))[0]
        form_type = f.read(4)
        if form_type != b"DSD ":
            raise ValueError(f"Not a DSDIFF file: {path}")

        channels = 2
        sample_rate = 2822400
        raw_dsd = b""
        tags: Dict[str, str] = {}

        while True:
            hdr = f.read(12)
            if len(hdr) < 12:
                break
            ck_id = hdr[:4]
            ck_size = struct.unpack(">Q", hdr[4:12])[0]
            if ck_id == b"PROP":
                prop_end = f.tell() + ck_size
                _prop_type = f.read(4)
                while f.tell() < prop_end:
                    sub_hdr = f.read(12)
                    if len(sub_hdr) < 12:
                        break
                    sub_id = sub_hdr[:4]
                    sub_size = struct.unpack(">Q", sub_hdr[4:12])[0]
                    sub_data = f.read(sub_size)
                    if sub_size % 2 == 1:
                        f.read(1)
                    if sub_id == b"FS  ":
                        sample_rate = struct.unpack(">I", sub_data[:4])[0]
                    elif sub_id == b"CHNL":
                        channels = struct.unpack(">H", sub_data[:2])[0]
                    elif sub_id == b"CMPR":
                        if sub_data[:4] != b"DSD ":
                            raise ValueError("Compressed DST DFF is not supported; use uncompressed DSD.")
            elif ck_id == b"DSD ":
                raw_dsd = f.read(ck_size)
                if ck_size % 2 == 1:
                    f.read(1)
            elif ck_id == b"DIIN":
                diin_end = f.tell() + ck_size
                while f.tell() < diin_end:
                    sub_hdr = f.read(12)
                    if len(sub_hdr) < 12:
                        break
                    sub_id = sub_hdr[:4]
                    sub_size = struct.unpack(">Q", sub_hdr[4:12])[0]
                    sub_data = f.read(sub_size)
                    if sub_size % 2 == 1:
                        f.read(1)
                    if sub_id == b"DIAR" and len(sub_data) >= 4:
                        slen = struct.unpack(">I", sub_data[:4])[0]
                        tags.setdefault("artist", sub_data[4 : 4 + slen].decode("latin-1", errors="replace").strip("\x00 "))
                    elif sub_id == b"DITI" and len(sub_data) >= 4:
                        slen = struct.unpack(">I", sub_data[:4])[0]
                        tags.setdefault("title", sub_data[4 : 4 + slen].decode("latin-1", errors="replace").strip("\x00 "))
            elif ck_id == b"ID3 ":
                id3_data = f.read(ck_size)
                if ck_size % 2 == 1:
                    f.read(1)
                tags.update(_parse_id3v2(id3_data))
            else:
                f.seek(ck_size + (ck_size % 2), os.SEEK_CUR)

    if sample_rate not in _SUPPORTED_DSD_RATES:
        raise ValueError(f"Unsupported DSD sample rate {sample_rate} Hz (expected DSD64/128/256/512)")

    ch_bufs = [bytearray(raw_dsd[ch::channels]) for ch in range(channels)]
    sample_count = len(ch_bufs[0]) * 8
    fallback_title = fallback_name or os.path.splitext(os.path.basename(path))[0]
    return DsdTrack(
        title=tags.get("title") or fallback_title,
        channels=channels,
        sample_rate=sample_rate,
        sample_count=sample_count,
        channel_data=[bytes(b) for b in ch_bufs],
        artist=tags.get("artist", ""),
        album=tags.get("album", ""),
        album_artist=tags.get("album_artist", ""),
        composer=tags.get("composer", ""),
        songwriter=tags.get("songwriter", ""),
        arranger=tags.get("arranger", ""),
        isrc=_normalize_isrc(tags.get("isrc", "")),
        year=_parse_year(tags.get("year", "")),
        genre=tags.get("genre", ""),
    )


def _find_wvunpack() -> str:
    found = find_tool_binary("wvunpack")
    if found:
        return found
    raise FileNotFoundError(
        "wvunpack not found. Place wvunpack.exe in the 'bin' folder or add WavPack to PATH."
    )


def _read_wv(path: str) -> DsdTrack:
    """Unpack a WavPack DSD (.wv) file to a temporary DSF/DFF via wvunpack and read it."""
    wvunpack = _find_wvunpack()
    ape_tags = _parse_apev2_from_file(path)
    orig_stem = os.path.splitext(os.path.basename(path))[0]

    with tempfile.TemporaryDirectory(prefix="sacd_wv_") as tmpdir:
        out_dsf = os.path.join(tmpdir, "unpacked.dsf")
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        res = subprocess.run(
            [wvunpack, "--dsf", "-y", "-q", path, "-o", out_dsf],
            capture_output=True,
            text=True,
            creationflags=creation_flags,
        )
        if res.returncode != 0 or not os.path.isfile(out_dsf):
            err = (res.stderr or res.stdout or "").strip()
            raise ValueError(
                f"Failed to unpack WavPack DSD '{os.path.basename(path)}' "
                f"(is it a DSD WavPack file, not PCM?): {err}"
            )
        trk = _read_dsf(out_dsf, fallback_name=orig_stem)

    # Merge APEv2 tags from the .wv container (preferring non-empty APEv2 if DSF had no ID3)
    if ape_tags.get("title") and trk.title == orig_stem:
        trk.title = ape_tags["title"]
    if not trk.artist and ape_tags.get("artist"):
        trk.artist = ape_tags["artist"]
    if not trk.album and ape_tags.get("album"):
        trk.album = ape_tags["album"]
    if not trk.album_artist and ape_tags.get("album_artist"):
        trk.album_artist = ape_tags["album_artist"]
    if not trk.composer and ape_tags.get("composer"):
        trk.composer = ape_tags["composer"]
    if not trk.songwriter and ape_tags.get("songwriter"):
        trk.songwriter = ape_tags["songwriter"]
    if not trk.arranger and ape_tags.get("arranger"):
        trk.arranger = ape_tags["arranger"]
    if not trk.isrc and ape_tags.get("isrc"):
        trk.isrc = _normalize_isrc(ape_tags["isrc"])
    if not trk.year and ape_tags.get("year"):
        trk.year = _parse_year(ape_tags["year"])
    if not trk.genre and ape_tags.get("genre"):
        trk.genre = ape_tags["genre"]
    return trk


def _probe_dsf(path: str) -> DsdTrack:
    """Fast header + ID3v2 probe for .dsf without reading audio bytes."""
    with open(path, "rb") as f:
        header = f.read(28)
        if header[:4] != b"DSD ":
            raise ValueError(f"Not a valid DSF file: {path}")
        _dsd_chunk_size, _file_size, metadata_offset = struct.unpack("<QQQ", header[4:28])
        if f.read(4) != b"fmt ":
            raise ValueError(f"Missing 'fmt ' chunk in DSF: {path}")
        fmt_size = struct.unpack("<Q", f.read(8))[0]
        fmt_data = f.read(fmt_size - 12)
        (_fv, _fi, _ct, channels, sample_rate, bits_per_sample, sample_count, _bs, _res) = struct.unpack("<IIIIIIQII", fmt_data[:40])
        if sample_rate not in _SUPPORTED_DSD_RATES:
            raise ValueError(f"Unsupported DSD sample rate {sample_rate} Hz (expected DSD64/128/256/512)")
        if bits_per_sample != 1:
            raise ValueError(f"Expected 1-bit DSD, got {bits_per_sample}-bit")
        tags: Dict[str, str] = {}
        if metadata_offset > 0:
            f.seek(metadata_offset)
            tags = _parse_id3v2(f.read())

    fallback_title = os.path.splitext(os.path.basename(path))[0]
    return DsdTrack(
        title=tags.get("title") or fallback_title,
        channels=channels,
        sample_rate=sample_rate,
        sample_count=sample_count,
        channel_data=[],
        artist=tags.get("artist", ""),
        album=tags.get("album", ""),
        album_artist=tags.get("album_artist", ""),
        composer=tags.get("composer", ""),
        songwriter=tags.get("songwriter", ""),
        arranger=tags.get("arranger", ""),
        isrc=_normalize_isrc(tags.get("isrc", "")),
        year=_parse_year(tags.get("year", "")),
        genre=tags.get("genre", ""),
        source_path=path,
    )


def _probe_dff(path: str) -> DsdTrack:
    """Fast header + DIIN/ID3 probe for .dff without reading audio bytes."""
    with open(path, "rb") as f:
        if f.read(4) != b"FRM8":
            raise ValueError(f"Not a valid DFF (DSDIFF) file: {path}")
        _form_size = struct.unpack(">Q", f.read(8))[0]
        if f.read(4) != b"DSD ":
            raise ValueError(f"Not a DSDIFF file: {path}")
        channels = 2
        sample_rate = 2822400
        dsd_bytes = 0
        tags: Dict[str, str] = {}

        while True:
            hdr = f.read(12)
            if len(hdr) < 12:
                break
            ck_id = hdr[:4]
            ck_size = struct.unpack(">Q", hdr[4:12])[0]
            if ck_id == b"PROP":
                prop_end = f.tell() + ck_size
                _prop_type = f.read(4)
                while f.tell() < prop_end:
                    sub_hdr = f.read(12)
                    if len(sub_hdr) < 12:
                        break
                    sub_id = sub_hdr[:4]
                    sub_size = struct.unpack(">Q", sub_hdr[4:12])[0]
                    sub_data = f.read(sub_size)
                    if sub_size % 2 == 1:
                        f.read(1)
                    if sub_id == b"FS  ":
                        sample_rate = struct.unpack(">I", sub_data[:4])[0]
                    elif sub_id == b"CHNL":
                        channels = struct.unpack(">H", sub_data[:2])[0]
                    elif sub_id == b"CMPR" and sub_data[:4] != b"DSD ":
                        raise ValueError("Compressed DST DFF is not supported; use uncompressed DSD.")
            elif ck_id == b"DSD ":
                dsd_bytes = ck_size
                f.seek(ck_size + (ck_size % 2), os.SEEK_CUR)
            elif ck_id == b"DIIN":
                diin_end = f.tell() + ck_size
                while f.tell() < diin_end:
                    sub_hdr = f.read(12)
                    if len(sub_hdr) < 12:
                        break
                    sub_id = sub_hdr[:4]
                    sub_size = struct.unpack(">Q", sub_hdr[4:12])[0]
                    sub_data = f.read(sub_size)
                    if sub_size % 2 == 1:
                        f.read(1)
                    if sub_id == b"DIAR" and len(sub_data) >= 4:
                        slen = struct.unpack(">I", sub_data[:4])[0]
                        tags.setdefault("artist", sub_data[4 : 4 + slen].decode("latin-1", errors="replace").strip("\x00 "))
                    elif sub_id == b"DITI" and len(sub_data) >= 4:
                        slen = struct.unpack(">I", sub_data[:4])[0]
                        tags.setdefault("title", sub_data[4 : 4 + slen].decode("latin-1", errors="replace").strip("\x00 "))
            elif ck_id == b"ID3 ":
                tags.update(_parse_id3v2(f.read(ck_size)))
                if ck_size % 2 == 1:
                    f.read(1)
            else:
                f.seek(ck_size + (ck_size % 2), os.SEEK_CUR)

    if sample_rate not in _SUPPORTED_DSD_RATES:
        raise ValueError(f"Unsupported DSD sample rate {sample_rate} Hz (expected DSD64/128/256/512)")
    sample_count = (dsd_bytes // max(1, channels)) * 8
    fallback_title = os.path.splitext(os.path.basename(path))[0]
    return DsdTrack(
        title=tags.get("title") or fallback_title,
        channels=channels,
        sample_rate=sample_rate,
        sample_count=sample_count,
        channel_data=[],
        artist=tags.get("artist", ""),
        album=tags.get("album", ""),
        album_artist=tags.get("album_artist", ""),
        composer=tags.get("composer", ""),
        songwriter=tags.get("songwriter", ""),
        arranger=tags.get("arranger", ""),
        isrc=_normalize_isrc(tags.get("isrc", "")),
        year=_parse_year(tags.get("year", "")),
        genre=tags.get("genre", ""),
        source_path=path,
    )


def _probe_wv(path: str) -> DsdTrack:
    """Fast header + APEv2 probe for WavPack DSD (.wv) via `wvunpack -s` (no audio decoding)."""
    wvunpack = _find_wvunpack()
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    res = subprocess.run(
        [wvunpack, "-s", path],
        capture_output=True,
        text=True,
        creationflags=creation_flags,
    )
    info = (res.stdout or "") + "\n" + (res.stderr or "")
    if res.returncode != 0:
        raise ValueError(f"Failed to read WavPack header for '{os.path.basename(path)}': {info.strip()}")

    m_src = re.search(r"source:\s+1-bit\s+DSD\s+at\s+(\d+)\s+Hz", info, re.IGNORECASE)
    if not m_src:
        raise ValueError(f"'{os.path.basename(path)}' is not a 1-bit DSD WavPack file (PCM .wv is not supported).")
    sample_rate = int(m_src.group(1))
    if sample_rate not in _SUPPORTED_DSD_RATES:
        raise ValueError(f"Unsupported DSD sample rate {sample_rate} Hz (expected DSD64/128/256/512)")

    m_ch = re.search(r"channels:\s+(\d+)", info, re.IGNORECASE)
    channels = int(m_ch.group(1)) if m_ch else 2

    duration_sec = 0.0
    m_dur = re.search(r"duration:\s+(\d+):(\d+):(\d+(?:\.\d+)?)", info, re.IGNORECASE)
    if m_dur:
        duration_sec = int(m_dur.group(1)) * 3600 + int(m_dur.group(2)) * 60 + float(m_dur.group(3))
    sample_count = int(round(duration_sec * sample_rate))

    tags = _parse_apev2_from_file(path)
    fallback_title = os.path.splitext(os.path.basename(path))[0]
    return DsdTrack(
        title=tags.get("title") or fallback_title,
        channels=channels,
        sample_rate=sample_rate,
        sample_count=sample_count,
        channel_data=[],
        artist=tags.get("artist", ""),
        album=tags.get("album", ""),
        album_artist=tags.get("album_artist", ""),
        composer=tags.get("composer", ""),
        songwriter=tags.get("songwriter", ""),
        arranger=tags.get("arranger", ""),
        isrc=_normalize_isrc(tags.get("isrc", "")),
        year=_parse_year(tags.get("year", "")),
        genre=tags.get("genre", ""),
        source_path=path,
    )


def _find_ffmpeg_tool(name: str) -> str:
    found = find_tool_binary(name)
    if found:
        return found
    raise FileNotFoundError(f"{name} not found. Install FFmpeg or use Tools & Settings -> Download FFmpeg.")


def _probe_pcm(path: str) -> DsdTrack:
    """Fast header + metadata probe for .flac / .wav using ffprobe."""
    ffprobe = _find_ffmpeg_tool("ffprobe")
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    res = subprocess.run(
        [ffprobe, "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", path],
        capture_output=True,
        text=True,
        creationflags=creation_flags,
    )
    if res.returncode != 0 or not res.stdout.strip():
        raise ValueError(f"Failed to probe PCM file '{os.path.basename(path)}'.")

    meta = json.loads(res.stdout)
    streams = [s for s in meta.get("streams", []) if s.get("codec_type") == "audio"]
    if not streams:
        raise ValueError(f"No audio stream found in '{os.path.basename(path)}'.")
    st = streams[0]
    channels = int(st.get("channels", 2))
    if channels == 1:
        channels = 2  # Mono PCM is automatically duplicated to 2.0 stereo
    if channels not in (2, 4, 5, 6):
        raise ValueError(f"Unsupported channel count {channels}ch in '{os.path.basename(path)}' (supported: 1, 2, 4, 5, 6).")

    dur = float(meta.get("format", {}).get("duration") or st.get("duration") or 0.0)
    sample_count = int(round(dur * 2822400))

    raw_tags: Dict[str, str] = {}
    for src in (meta.get("format", {}).get("tags", {}), st.get("tags", {})):
        for k, v in (src or {}).items():
            raw_tags[k.lower()] = str(v).strip()

    fallback_title = os.path.splitext(os.path.basename(path))[0]
    pre_emp_val = (
        raw_tags.get("pre_emphasis")
        or raw_tags.get("preemphasis")
        or raw_tags.get("emphasis")
        or raw_tags.get("flags")
        or ""
    ).lower()
    pre_emph = any(tok in pre_emp_val for tok in ("1", "true", "yes", "pre", "50/15"))
    return DsdTrack(
        title=raw_tags.get("title") or fallback_title,
        channels=channels,
        sample_rate=2822400,
        sample_count=sample_count,
        channel_data=[],
        artist=raw_tags.get("artist", ""),
        album=raw_tags.get("album", ""),
        album_artist=raw_tags.get("album_artist") or raw_tags.get("albumartist", ""),
        composer=raw_tags.get("composer", ""),
        songwriter=raw_tags.get("songwriter") or raw_tags.get("lyricist", ""),
        arranger=raw_tags.get("arranger", ""),
        isrc=_normalize_isrc(raw_tags.get("isrc", "")),
        year=_parse_year(raw_tags.get("date") or raw_tags.get("year", "")),
        genre=raw_tags.get("genre", ""),
        source_path=path,
        pre_emphasis=pre_emph,
    )


def load_pcm_float32(
    path: str,
    channels: int,
    start_sec: float = 0.0,
    end_sec: Optional[float] = None,
    dsd_preset: str = "balanced",
    downmix_stereo: bool = False,
    dc_block: bool = False,
    phase_invert: bool = False,
    channel_map: str = "default",
    hdcd_mode: str = "off",
    deemphasis: bool = False,
    gain_db: float = 0.0,
    pre_sdm_limiter: str = "off",
) -> np.ndarray:
    """Decode any audio file (.flac/.wav/.aiff/.m4a/high-DSD) to 352.8 kHz float32 `(N, ch)` with mastering DSP."""
    ffmpeg = _find_ffmpeg_tool("ffmpeg")
    preset_key = (dsd_preset or "balanced").strip().lower()
    preset = DSD_PRESETS.get(preset_key, DSD_PRESETS["balanced"])
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    cmd = [ffmpeg, "-v", "error"]
    if start_sec > 0:
        cmd += ["-ss", f"{start_sec:.6f}"]
    if end_sec is not None:
        cmd += ["-to", f"{end_sec:.6f}"]
    cmd += ["-i", path]

    af_steps: List[str] = []
    if should_apply_hdcd(path, hdcd_mode, ffmpeg_path=ffmpeg):
        af_steps.append("hdcd=disable_autoconvert=0")
    if dc_block:
        af_steps.append("highpass=f=4:p=1")
    if _ffmpeg_has_soxr(ffmpeg):
        af_steps.append(f"aresample=resampler=soxr:precision={preset['soxr_prec']}:osr=352800")
    else:
        af_steps.append(f"aresample=filter_size={preset['aresample_taps']}:phase_shift=10:cutoff=0.95:osr=352800")
    if deemphasis:
        af_steps.append(deemphasis_ffmpeg_filter(352800.0))

    cmd += ["-af", ",".join(af_steps), "-ac", str(channels), "-ar", "352800", "-f", "f32le", "pipe:1"]

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=creation_flags)
    raw_f32, stderr_b = proc.communicate()
    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg decode failed for '{os.path.basename(path)}': {stderr_b.decode('utf-8', errors='replace').strip()}")

    samples = np.frombuffer(raw_f32, dtype="<f4")
    n_frames = len(samples) // channels
    if n_frames == 0:
        raise ValueError(f"Decoded 0 audio samples from '{os.path.basename(path)}'.")
    arr = samples[: n_frames * channels].reshape(n_frames, channels).copy()

    cmap = (channel_map or "default").strip().lower()
    if cmap == "swap_lr" and channels >= 2:
        order_idx = list(range(channels))
        order_idx[0], order_idx[1] = 1, 0
        arr = arr[:, order_idx]
    elif cmap in ("itu_to_smpte", "smpte_to_itu") and channels == 6:
        arr = arr[:, [0, 1, 4, 5, 2, 3]]

    if downmix_stereo and channels > 2:
        if channels >= 6:
            fl = 0.5000 * arr[:, 0] + 0.353553 * arr[:, 2] + 0.353553 * arr[:, 4]
            fr = 0.5000 * arr[:, 1] + 0.353553 * arr[:, 2] + 0.353553 * arr[:, 5]
            arr = np.column_stack([fl, fr]).astype(np.float32)
        elif channels == 5:
            fl = 0.5000 * arr[:, 0] + 0.353553 * arr[:, 2] + 0.353553 * arr[:, 3]
            fr = 0.5000 * arr[:, 1] + 0.353553 * arr[:, 2] + 0.353553 * arr[:, 4]
            arr = np.column_stack([fl, fr]).astype(np.float32)
        elif channels == 4:
            fl = 0.5858 * arr[:, 0] + 0.4142 * arr[:, 2]
            fr = 0.5858 * arr[:, 1] + 0.4142 * arr[:, 3]
            arr = np.column_stack([fl, fr]).astype(np.float32)
        else:
            arr = arr[:, :2].copy()

    if phase_invert:
        arr = -arr

    if gain_db and abs(float(gain_db)) > 1e-6:
        arr = apply_gain_db(arr, float(gain_db))

    if pre_sdm_limiter and (pre_sdm_limiter or "off").strip().lower() != "off":
        arr = apply_pre_sdm_limiter(arr, mode=pre_sdm_limiter, sample_rate=352800)

    return arr


def modulate_pcm_to_dsd(
    samples: np.ndarray,
    sdm_order: str = "5th",
    sdm_dither: str = "tpdf",
    dsd_preset: str = "balanced",
    sdm_states: Optional[list] = None,
    custom_profile: Optional[dict] = None,
    workers: int = 0,
) -> Tuple[List[bytes], list]:
    """
    8x polyphase FIR upsample (352.8 kHz -> 2.8224 MHz) and sigma-delta modulate
    float32 PCM array `(n_frames, channels)` into MSB-first planar DSD bytes.
    Supports multi-core parallel channel modulation (GIL-released C DLL), custom CRFB
    profiles (`custom_profile`), and continuous state across tracks (`sdm_states`).
    """
    n_frames, ch = samples.shape
    preset = DSD_PRESETS.get((dsd_preset or "balanced").strip().lower(), DSD_PRESETS["balanced"])
    order_mode = SDM_ORDER_MAP.get((sdm_order or "5th").strip().lower(), 0)
    dither_mode = SDM_DITHER_MAP.get((sdm_dither or "tpdf").strip().lower(), 0)

    chunk_pcm = 352800
    sdm5 = _load_sdm5_dll()
    use_custom = bool(custom_profile is not None and sdm5 is not None and _SDM_HAS_CUSTOM)

    c_arr = None
    g_arr = None
    c_order = 5
    c_clamp = 3.5
    if use_custom:
        c_order = int(custom_profile["order"])
        c_clamp = float(custom_profile.get("clamp", 3.5))
        c_list = [float(v) for v in custom_profile["c"][:c_order]]
        g_list = [float(v) for v in custom_profile.get("g", [])[: c_order // 2]]
        if not g_list:
            g_list = [0.0]
        c_arr = (ctypes.c_double * c_order)(*c_list)
        g_arr = (ctypes.c_double * len(g_list))(*g_list)

    if sdm_states is None or len(sdm_states) != ch:
        if sdm5 is not None and _SDM_HAS_EX:
            sdm_states = []
            for c in range(ch):
                st = _SdmStateEx()
                sdm5.sdm_init(ctypes.byref(st), 42 + c)
                sdm_states.append(st)
        elif sdm5 is not None:
            sdm_states = []
            for c in range(ch):
                st = _Sdm5State()
                sdm5.sdm5_init(ctypes.byref(st), 42 + c)
                sdm_states.append(st)
        else:
            sdm_states = [0.0] * ch

    def _run_channel(c: int) -> bytes:
        ch_sig = samples[:, c]
        out_buf = bytearray()
        if use_custom:
            st = sdm_states[c]
            for start in range(0, n_frames, chunk_pcm):
                seg = ch_sig[start : start + chunk_pcm]
                up = np.ascontiguousarray(
                    _polyphase_upsample_8x(seg, half_taps=preset["half_taps"], window=preset["window"], beta=preset["beta"]),
                    dtype=np.float64,
                )
                n_up = (len(up) // 8) * 8
                if n_up == 0:
                    continue
                out_arr = np.empty(n_up // 8, dtype=np.uint8)
                sdm5.sdm_modulate_custom(
                    ctypes.byref(st),
                    up.ctypes.data_as(ctypes.POINTER(ctypes.c_double)),
                    out_arr.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
                    n_up,
                    c_order,
                    c_arr,
                    g_arr,
                    c_clamp,
                    dither_mode,
                )
                out_buf.extend(out_arr.tobytes())
        elif sdm5 is not None and _SDM_HAS_EX:
            st = sdm_states[c]
            for start in range(0, n_frames, chunk_pcm):
                seg = ch_sig[start : start + chunk_pcm]
                up = np.ascontiguousarray(
                    _polyphase_upsample_8x(seg, half_taps=preset["half_taps"], window=preset["window"], beta=preset["beta"]),
                    dtype=np.float64,
                )
                n_up = (len(up) // 8) * 8
                if n_up == 0:
                    continue
                out_arr = np.empty(n_up // 8, dtype=np.uint8)
                sdm5.sdm_modulate_ex(
                    ctypes.byref(st),
                    up.ctypes.data_as(ctypes.POINTER(ctypes.c_double)),
                    out_arr.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
                    n_up,
                    order_mode,
                    dither_mode,
                )
                out_buf.extend(out_arr.tobytes())
        elif sdm5 is not None:
            st = sdm_states[c]
            for start in range(0, n_frames, chunk_pcm):
                seg = ch_sig[start : start + chunk_pcm]
                up = np.ascontiguousarray(
                    _polyphase_upsample_8x(seg, half_taps=preset["half_taps"], window=preset["window"], beta=preset["beta"]),
                    dtype=np.float64,
                )
                n_up = (len(up) // 8) * 8
                if n_up == 0:
                    continue
                out_arr = np.empty(n_up // 8, dtype=np.uint8)
                sdm5.sdm5_modulate(
                    ctypes.byref(st),
                    up.ctypes.data_as(ctypes.POINTER(ctypes.c_double)),
                    out_arr.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
                    n_up,
                )
                out_buf.extend(out_arr.tobytes())
        else:
            rng = np.random.default_rng(42 + c)
            carry = float(sdm_states[c])
            for start in range(0, n_frames, chunk_pcm):
                seg = ch_sig[start : start + chunk_pcm]
                up = _polyphase_upsample_8x(seg, half_taps=preset["half_taps"], window=preset["window"], beta=preset["beta"])
                if dither_mode == 3:
                    dither = 0.0
                elif dither_mode == 1:
                    dither = (rng.random(len(up)) - 0.5) * 0.0024
                else:
                    dither = (rng.random(len(up)) - rng.random(len(up))) * 0.002
                np.clip(up + dither, -0.5, 0.5, out=up)
                s = np.cumsum(up * 0.5 + 0.5) + carry
                fl = np.floor(s)
                prev_fl = np.empty_like(fl)
                prev_fl[0] = np.floor(carry)
                prev_fl[1:] = fl[:-1]
                bits = (fl > prev_fl).astype(np.uint8)
                carry = float(s[-1] - fl[-1])
                out_buf.extend(np.packbits(bits, bitorder="big").tobytes())
            sdm_states[c] = carry
        return bytes(out_buf)

    eff_workers = 1 if workers == 1 else get_parallel_workers(workers)
    if sdm5 is not None and ch > 1 and n_frames >= 35280 and eff_workers > 1:
        with ThreadPoolExecutor(max_workers=min(ch, eff_workers)) as pool:
            channel_data = list(pool.map(_run_channel, range(ch)))
    else:
        channel_data = [_run_channel(c) for c in range(ch)]

    return channel_data, sdm_states


def _measure_file_lufs(
    path: str,
    is_dsd: bool = False,
    hdcd_mode: str = "off",
    dc_block: bool = False,
    deemphasis: bool = False,
    start_sec: float = 0.0,
    end_sec: Optional[float] = None,
) -> float:
    """Measure integrated EBU R128 loudness (LUFS) with active pre-gain filters applied."""
    ffmpeg = _find_ffmpeg_tool("ffmpeg")
    steps: List[str] = []
    if not is_dsd and should_apply_hdcd(path, hdcd_mode, ffmpeg_path=ffmpeg):
        steps.append("hdcd=disable_autoconvert=0")
    if dc_block:
        steps.append("highpass=f=4:p=1")
    if is_dsd:
        steps.append("lowpass=f=30000:p=2")
    if deemphasis:
        steps.append("aresample=osr=352800")
        steps.append(deemphasis_ffmpeg_filter(352800.0))
    af_prefix = ",".join(steps) if steps else None
    li = scan_audio_loudness(
        path,
        af_prefix=af_prefix,
        ffmpeg_path=ffmpeg,
        include_dr=False,
        start_sec=start_sec,
        end_sec=end_sec,
    )
    return li.integrated_lufs


def _read_pcm(
    path: str,
    start_sec: float = 0.0,
    end_sec: Optional[float] = None,
    sdm_order: str = "5th",
    sdm_dither: str = "tpdf",
    dsd_preset: str = "balanced",
    sdm_states: Optional[list] = None,
    custom_profile: Optional[dict] = None,
    downmix_stereo: bool = False,
    dc_block: bool = False,
    phase_invert: bool = False,
    channel_map: str = "default",
    workers: int = 0,
    pre_sdm_limiter: str = "off",
    hdcd_mode: str = "off",
    deemphasis_mode: str = "off",
    gain_db: float = 0.0,
    target_lufs: Optional[float] = None,
) -> DsdTrack:
    """Decode .flac / .wav / .aiff / .m4a to 352.8 kHz float32 via ffmpeg and modulate to DSD64."""
    probed = _probe_pcm(path)
    de_m = (deemphasis_mode or "off").strip().lower()
    deemphasis_active = (de_m == "force") or (de_m == "auto" and bool(probed.pre_emphasis))
    eff_gain_db = float(gain_db or 0.0)
    if target_lufs is not None and abs(eff_gain_db) < 1e-6:
        meas_lufs = _measure_file_lufs(
            path,
            is_dsd=False,
            hdcd_mode=hdcd_mode,
            dc_block=dc_block,
            deemphasis=deemphasis_active,
            start_sec=start_sec,
            end_sec=end_sec,
        )
        eff_gain_db = compute_target_lufs_gain_db(meas_lufs, float(target_lufs))

    samples = load_pcm_float32(
        path,
        probed.channels,
        start_sec=start_sec,
        end_sec=end_sec,
        dsd_preset=dsd_preset,
        downmix_stereo=downmix_stereo,
        dc_block=dc_block,
        phase_invert=phase_invert,
        channel_map=channel_map,
        hdcd_mode=hdcd_mode,
        deemphasis=deemphasis_active,
        gain_db=eff_gain_db,
        pre_sdm_limiter=pre_sdm_limiter,
    )
    channel_data, _ = modulate_pcm_to_dsd(
        samples,
        sdm_order=sdm_order,
        sdm_dither=sdm_dither,
        dsd_preset=dsd_preset,
        sdm_states=sdm_states,
        custom_profile=custom_profile,
        workers=workers,
    )
    probed.channels = len(channel_data)
    probed.channel_data = channel_data
    probed.sample_count = len(channel_data[0]) * 8
    return probed


def _downsample_high_dsd_to_dsd64(
    path: str,
    probed: DsdTrack,
    start_sec: float = 0.0,
    end_sec: Optional[float] = None,
    sdm_order: str = "5th",
    sdm_dither: str = "tpdf",
    dsd_preset: str = "balanced",
    custom_profile: Optional[dict] = None,
    downmix_stereo: bool = False,
    dc_block: bool = False,
    phase_invert: bool = False,
    channel_map: str = "default",
    workers: int = 0,
    pre_sdm_limiter: str = "off",
    hdcd_mode: str = "off",
    deemphasis_mode: str = "off",
    gain_db: float = 0.0,
    target_lufs: Optional[float] = None,
) -> DsdTrack:
    """Downsample/DSP-process DSD (.dsf/.dff/.wv) to DSD64 via 352.8 kHz float32 + selectable SDM."""
    de_m = (deemphasis_mode or "off").strip().lower()
    deemphasis_active = (de_m == "force") or (de_m == "auto" and bool(probed.pre_emphasis))
    eff_gain_db = float(gain_db or 0.0)

    ext = os.path.splitext(path)[1].lower()
    if ext == ".wv":
        wvunpack = _find_wvunpack()
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        with tempfile.TemporaryDirectory(prefix="sacd_dsd_hi_") as tmpdir:
            tmp_dsf = os.path.join(tmpdir, "unpacked.dsf")
            res = subprocess.run([wvunpack, "--dsf", "-y", "-q", path, "-o", tmp_dsf], capture_output=True, text=True, creationflags=creation_flags)
            if res.returncode != 0 or not os.path.isfile(tmp_dsf):
                raise RuntimeError(f"Failed to unpack high-rate WavPack DSD: {(res.stderr or res.stdout).strip()}")
            if target_lufs is not None and abs(eff_gain_db) < 1e-6:
                meas_lufs = _measure_file_lufs(
                    tmp_dsf,
                    is_dsd=True,
                    hdcd_mode="off",
                    dc_block=dc_block,
                    deemphasis=deemphasis_active,
                    start_sec=start_sec,
                    end_sec=end_sec,
                )
                eff_gain_db = compute_target_lufs_gain_db(meas_lufs, float(target_lufs))
            samples = load_pcm_float32(
                tmp_dsf,
                probed.channels,
                start_sec=start_sec,
                end_sec=end_sec,
                dsd_preset=dsd_preset,
                downmix_stereo=downmix_stereo,
                dc_block=dc_block,
                phase_invert=phase_invert,
                channel_map=channel_map,
                hdcd_mode="off",
                deemphasis=deemphasis_active,
                gain_db=eff_gain_db,
                pre_sdm_limiter=pre_sdm_limiter,
            )
    else:
        if target_lufs is not None and abs(eff_gain_db) < 1e-6:
            meas_lufs = _measure_file_lufs(
                path,
                is_dsd=True,
                hdcd_mode="off",
                dc_block=dc_block,
                deemphasis=deemphasis_active,
                start_sec=start_sec,
                end_sec=end_sec,
            )
            eff_gain_db = compute_target_lufs_gain_db(meas_lufs, float(target_lufs))
        samples = load_pcm_float32(
            path,
            probed.channels,
            start_sec=start_sec,
            end_sec=end_sec,
            dsd_preset=dsd_preset,
            downmix_stereo=downmix_stereo,
            dc_block=dc_block,
            phase_invert=phase_invert,
            channel_map=channel_map,
            hdcd_mode=hdcd_mode,
            deemphasis=deemphasis_active,
            gain_db=eff_gain_db,
            pre_sdm_limiter=pre_sdm_limiter,
        )

    channel_data, _ = modulate_pcm_to_dsd(
        samples,
        sdm_order=sdm_order,
        sdm_dither=sdm_dither,
        dsd_preset=dsd_preset,
        custom_profile=custom_profile,
        workers=workers,
    )
    return DsdTrack(
        title=probed.title,
        channels=len(channel_data),
        sample_rate=2822400,
        sample_count=len(channel_data[0]) * 8,
        channel_data=channel_data,
        artist=probed.artist,
        album=probed.album,
        album_artist=probed.album_artist,
        composer=probed.composer,
        songwriter=probed.songwriter,
        arranger=probed.arranger,
        isrc=probed.isrc,
        year=probed.year,
        genre=probed.genre,
        source_path=path,
        start_sec=start_sec,
        end_sec=end_sec,
        pregap_sec=probed.pregap_sec,
        pre_emphasis=probed.pre_emphasis,
    )


def probe_cue_tracks(cue_path: str) -> List[DsdTrack]:
    """Parse a .cue sheet and return one probed DsdTrack per CUE track."""
    specs = parse_cue_sheet(cue_path)
    if not specs:
        raise ValueError(f"No tracks found in CUE sheet: {os.path.basename(cue_path)}")

    file_cache: Dict[str, DsdTrack] = {}
    tracks: List[DsdTrack] = []
    for sp in specs:
        if not os.path.isfile(sp.file_path):
            raise FileNotFoundError(f"Audio file referenced by CUE not found: {sp.file_path}")
        if sp.file_path not in file_cache:
            file_cache[sp.file_path] = probe_dsd_track(sp.file_path)
        base = file_cache[sp.file_path]
        total_dur = base.duration_seconds
        end_s = sp.end_sec if sp.end_sec is not None else total_dur
        dur_s = max(0.0, end_s - sp.start_sec)
        tracks.append(
            DsdTrack(
                title=sp.title,
                channels=base.channels,
                sample_rate=base.sample_rate,
                sample_count=int(round(dur_s * base.sample_rate)),
                channel_data=[],
                artist=sp.performer or base.artist,
                album=sp.album or base.album,
                album_artist=sp.album_artist or base.album_artist,
                composer=sp.composer or base.composer,
                songwriter=sp.songwriter or base.songwriter,
                arranger=base.arranger,
                isrc=_normalize_isrc(sp.isrc or base.isrc),
                year=sp.year or base.year,
                genre=sp.genre or base.genre,
                source_path=sp.file_path,
                start_sec=sp.start_sec,
                end_sec=sp.end_sec,
                pregap_sec=sp.pregap_sec,
                pre_emphasis=bool(sp.pre_emphasis or base.pre_emphasis),
            )
        )
    return tracks


def probe_iso_tracks(iso_path: str, area_index: Optional[int] = None) -> List[DsdTrack]:
    """Inspect an SACD ISO and return track entries suitable for lossless ISO-to-ISO authoring."""
    from sacd_studio.core.sacd_extractor import inspect_sacd_iso

    disc = inspect_sacd_iso(iso_path)
    if not disc.areas:
        raise ValueError(f"No audio areas found in SACD ISO: {os.path.basename(iso_path)}")
    a_idx = 0 if area_index is None else max(0, min(area_index, len(disc.areas) - 1))
    area = disc.areas[a_idx]
    out: List[DsdTrack] = []
    for trk in area.tracks:
        out.append(
            DsdTrack(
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
                source_path=iso_path,
                pregap_sec=trk.pregap_sec,
                iso_source_path=iso_path,
                iso_area_index=a_idx,
                iso_track_index=trk.index,
                iso_start_lsn=trk.start_lsn,
                iso_length_lsn=trk.length_lsn,
                iso_is_dst=area.is_dst,
            )
        )
    return out


def probe_dsd_track(path: str) -> DsdTrack:
    """Read only header & metadata (instant, low RAM) for UI tracklists."""
    ext = os.path.splitext(path)[1].lower()
    if ext == ".dsf":
        return _probe_dsf(path)
    elif ext == ".dff":
        return _probe_dff(path)
    elif ext == ".wv":
        return _probe_wv(path)
    elif ext in (".flac", ".wav", ".aiff", ".aif", ".m4a"):
        return _probe_pcm(path)
    raise ValueError(f"Unsupported file extension '{ext}'. Use .dsf, .dff, .wv, .flac, .wav, .aiff, .m4a, or .cue.")


def load_dsd_track(
    path: str,
    start_sec: float = 0.0,
    end_sec: Optional[float] = None,
    sdm_order: str = "5th",
    sdm_dither: str = "tpdf",
    dsd_preset: str = "balanced",
    custom_profile: Optional[dict] = None,
    downmix_stereo: bool = False,
    dc_block: bool = False,
    phase_invert: bool = False,
    channel_map: str = "default",
    workers: int = 0,
    pre_sdm_limiter: str = "off",
    hdcd_mode: str = "off",
    deemphasis_mode: str = "off",
    gain_db: float = 0.0,
    target_lufs: Optional[float] = None,
) -> DsdTrack:
    ext = os.path.splitext(path)[1].lower()
    if ext in (".flac", ".wav", ".aiff", ".aif", ".m4a"):
        trk = _read_pcm(
            path,
            start_sec=start_sec,
            end_sec=end_sec,
            sdm_order=sdm_order,
            sdm_dither=sdm_dither,
            dsd_preset=dsd_preset,
            custom_profile=custom_profile,
            downmix_stereo=downmix_stereo,
            dc_block=dc_block,
            phase_invert=phase_invert,
            channel_map=channel_map,
            workers=workers,
            pre_sdm_limiter=pre_sdm_limiter,
            hdcd_mode=hdcd_mode,
            deemphasis_mode=deemphasis_mode,
            gain_db=gain_db,
            target_lufs=target_lufs,
        )
        trk.source_path = path
        return trk

    # Check if high-rate DSD (DSD128/256/512) or Mastering DSP requires 352.8 kHz + SDM path
    probed = probe_dsd_track(path)
    de_m = (deemphasis_mode or "off").strip().lower()
    deemph_req = (de_m == "force") or (de_m == "auto" and bool(probed.pre_emphasis))
    needs_dsd_dsp = bool(
        probed.sample_rate > 2822400
        or downmix_stereo
        or dc_block
        or phase_invert
        or (channel_map or "default") != "default"
        or ((pre_sdm_limiter or "off").strip().lower() != "off")
        or deemph_req
        or abs(float(gain_db or 0.0)) > 1e-6
        or target_lufs is not None
    )
    if needs_dsd_dsp:
        return _downsample_high_dsd_to_dsd64(
            path,
            probed,
            start_sec=start_sec,
            end_sec=end_sec,
            sdm_order=sdm_order,
            sdm_dither=sdm_dither,
            dsd_preset=dsd_preset,
            custom_profile=custom_profile,
            downmix_stereo=downmix_stereo,
            dc_block=dc_block,
            phase_invert=phase_invert,
            channel_map=channel_map,
            workers=workers,
            pre_sdm_limiter=pre_sdm_limiter,
            hdcd_mode=hdcd_mode,
            deemphasis_mode=deemphasis_mode,
            gain_db=gain_db,
            target_lufs=target_lufs,
        )

    if ext == ".dsf":
        trk = _read_dsf(path)
    elif ext == ".dff":
        trk = _read_dff(path)
    elif ext == ".wv":
        trk = _read_wv(path)
    else:
        raise ValueError(f"Unsupported file extension '{ext}'. Use .dsf, .dff, .wv, .flac, .wav, .aiff, or .m4a.")

    # Slice DSD byte stream if loaded from a CUE sheet range
    if start_sec > 0.0 or end_sec is not None:
        b_start = int(round(start_sec * trk.sample_rate / 8.0))
        b_end = int(round(end_sec * trk.sample_rate / 8.0)) if end_sec is not None else None
        trk.channel_data = [ch[b_start:b_end] for ch in trk.channel_data]
        trk.sample_count = len(trk.channel_data[0]) * 8 if trk.channel_data else 0

    trk.source_path = path
    return trk


def _write_dsd64_dsf_from_track(trk: DsdTrack, out_path: str) -> None:
    dsf_blk = 4096
    ch = trk.channels
    ch_type = {2: 2, 4: 4, 5: 6, 6: 7}.get(ch, ch)
    min_b = min(len(c) for c in trk.channel_data)
    padded_b = ((min_b + dsf_blk - 1) // dsf_blk) * dsf_blk
    ch_lsb = [trk.channel_data[c][:min_b].translate(_BIT_REV).ljust(padded_b, b"\x69") for c in range(ch)]
    payload = bytearray()
    for off in range(0, padded_b, dsf_blk):
        for c in range(ch):
            payload.extend(ch_lsb[c][off : off + dsf_blk])

    # Build minimal UTF-8 ID3v2.4 tag
    frames = bytearray()

    def _txt_f(fid: str, val: str):
        if not val:
            return
        pl = b"\x03" + val.encode("utf-8", errors="replace")
        frames.extend(fid.encode("ascii") + struct.pack(">IH", len(pl), 0) + pl)

    _txt_f("TIT2", trk.title)
    _txt_f("TPE1", trk.artist)
    _txt_f("TALB", trk.album)
    _txt_f("TCOM", trk.composer)
    _txt_f("TSRC", trk.isrc)
    if trk.year:
        _txt_f("TYER", str(trk.year))
    _txt_f("TCON", trk.genre)

    id3 = b""
    if frames:
        sz = len(frames)
        ss = bytes([(sz >> 21) & 0x7F, (sz >> 14) & 0x7F, (sz >> 7) & 0x7F, sz & 0x7F])
        id3 = b"ID3\x04\x00\x00" + ss + bytes(frames)

    data_sz = 12 + len(payload)
    meta_off = (28 + 52 + data_sz) if id3 else 0
    total_sz = 28 + 52 + data_sz + len(id3)
    dsd_hdr = struct.pack("<4sQQQ", b"DSD ", 28, total_sz, meta_off)
    fmt_hdr = struct.pack("<4sQIIIIIIQII", b"fmt ", 52, 1, 0, ch_type, ch, trk.sample_rate, 1, trk.sample_count, dsf_blk, 0)
    data_hdr = struct.pack("<4sQ", b"data", data_sz)
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with open(out_path, "wb") as f:
        f.write(dsd_hdr + fmt_hdr + data_hdr + payload + id3)


class StreamingPolyphaseUpsampler8x:
    """Stateful 8x windowed-sinc polyphase FIR upsampler matching `_polyphase_upsample_8x`."""

    def __init__(self, half_taps: int = 16, window: str = "kaiser", beta: float = 9.0):
        self.up = 8
        self.half_taps = max(1, int(half_taps))
        self._branches, self._rev_mat, self._branch_stride = _get_polyphase_8x_taps(
            self.half_taps, window, float(beta)
        )
        self._buf: Optional[np.ndarray] = None
        self._started = False

    def reset(self) -> None:
        self._buf = None
        self._started = False

    def prepare_padded(
        self,
        sig: np.ndarray,
        is_last: bool = False,
    ) -> Tuple[Optional[np.ndarray], int]:
        """Update internal FIR tail buffer and return `(padded_array, emit_n)`."""
        arr = np.asarray(sig, dtype=np.float64).ravel()
        h = self.half_taps

        if arr.size > 0:
            if not self._started:
                left = np.repeat(arr[0], h)
                self._buf = np.concatenate([left, arr])
                self._started = True
            elif self._buf is not None:
                self._buf = np.concatenate([self._buf, arr])
            else:
                self._buf = arr.copy()

        if self._buf is None or self._buf.size == 0:
            return None, 0

        if is_last:
            padded = np.concatenate([self._buf, np.repeat(self._buf[-1], h)])
            emit_n = padded.size - 2 * h
            self._buf = None
            self._started = False
        else:
            if self._buf.size <= 2 * h:
                return None, 0
            padded = self._buf
            emit_n = padded.size - 2 * h
            self._buf = padded[emit_n:].copy()

        if emit_n <= 0:
            return None, 0
        return padded, emit_n

    def process_chunk(
        self,
        sig: np.ndarray,
        is_last: bool = False,
        workers: int = 1,
        pool: Optional[ThreadPoolExecutor] = None,
    ) -> np.ndarray:
        padded, emit_n = self.prepare_padded(sig, is_last=is_last)
        if padded is None or emit_n <= 0:
            return np.empty(0, dtype=np.float64)

        return _run_polyphase_8x_c(
            padded,
            emit_n,
            self._branches,
            self._rev_mat,
            self._branch_stride,
            workers=workers,
            pool=pool,
        )


class StreamingDsdModulator:
    """Stateful chunked 8x upsampler + sigma-delta modulator keeping RAM strictly bounded."""

    def __init__(
        self,
        channels: int,
        sdm_order: str = "5th",
        sdm_dither: str = "tpdf",
        dsd_preset: str = "balanced",
        sdm_states: Optional[list] = None,
        custom_profile: Optional[dict] = None,
        workers: int = 0,
    ):
        self.channels = max(1, int(channels))
        self.preset = DSD_PRESETS.get((dsd_preset or "balanced").strip().lower(), DSD_PRESETS["balanced"])
        self.order_mode = SDM_ORDER_MAP.get((sdm_order or "5th").strip().lower(), 0)
        self.dither_mode = SDM_DITHER_MAP.get((sdm_dither or "tpdf").strip().lower(), 0)
        self.sdm5 = _load_sdm5_dll()
        self.use_custom = bool(custom_profile is not None and self.sdm5 is not None and _SDM_HAS_CUSTOM)
        self.eff_workers = 1 if workers == 1 else get_parallel_workers(workers)
        self._chunk_pcm = 176400
        self._pool: Optional[ThreadPoolExecutor] = (
            ThreadPoolExecutor(max_workers=min(max(self.channels, self.eff_workers), 16))
            if (self.sdm5 is not None and self.eff_workers > 1)
            else None
        )

        self._c_arr = None
        self._g_arr = None
        self._c_order = 5
        self._c_clamp = 3.5
        if self.use_custom and custom_profile is not None:
            self._c_order = int(custom_profile["order"])
            self._c_clamp = float(custom_profile.get("clamp", 3.5))
            c_list = [float(v) for v in custom_profile["c"][: self._c_order]]
            g_list = [float(v) for v in custom_profile.get("g", [])[: self._c_order // 2]]
            if not g_list:
                g_list = [0.0]
            self._c_arr = (ctypes.c_double * self._c_order)(*c_list)
            self._g_arr = (ctypes.c_double * len(g_list))(*g_list)

        if sdm_states is not None and len(sdm_states) == self.channels:
            self.sdm_states = sdm_states
        elif self.sdm5 is not None and _SDM_HAS_EX:
            self.sdm_states = []
            for c in range(self.channels):
                st = _SdmStateEx()
                self.sdm5.sdm_init(ctypes.byref(st), 42 + c)
                self.sdm_states.append(st)
        elif self.sdm5 is not None:
            self.sdm_states = []
            for c in range(self.channels):
                st = _Sdm5State()
                self.sdm5.sdm5_init(ctypes.byref(st), 42 + c)
                self.sdm_states.append(st)
        else:
            self.sdm_states = [0.0] * self.channels

        self._rngs = [np.random.default_rng(42 + c) for c in range(self.channels)]
        self.upsamplers = [
            StreamingPolyphaseUpsampler8x(
                half_taps=self.preset["half_taps"],
                window=self.preset["window"],
                beta=self.preset["beta"],
            )
            for _ in range(self.channels)
        ]

    def reset_upsamplers(self) -> None:
        for u in self.upsamplers:
            u.reset()

    def close(self) -> None:
        if self._pool is not None:
            try:
                self._pool.shutdown(wait=False)
            except Exception:
                pass
            self._pool = None

    def __del__(self) -> None:
        self.close()

    def _run_channel(self, c: int, ch_sig: np.ndarray, is_last: bool, fir_workers: int = 1) -> bytes:
        n_frames = ch_sig.shape[0]
        out_buf = bytearray()
        upsampler = self.upsamplers[c]
        steps: List[Tuple[np.ndarray, bool]] = []
        if n_frames == 0:
            if is_last:
                steps.append((np.empty(0, dtype=np.float32), True))
        else:
            for start in range(0, n_frames, self._chunk_pcm):
                end = min(n_frames, start + self._chunk_pcm)
                steps.append((ch_sig[start:end], is_last and (end >= n_frames)))

        use_fused = (
            self.sdm5 is not None
            and fir_workers <= 1
            and (
                (self.use_custom and hasattr(self.sdm5, "sdm_upsample8x_and_modulate_custom"))
                or ((not self.use_custom) and _SDM_HAS_EX and hasattr(self.sdm5, "sdm_upsample8x_and_modulate"))
            )
        )
        for seg, seg_last in steps:
            if use_fused:
                padded, emit_n = upsampler.prepare_padded(seg, is_last=seg_last)
                if padded is None or emit_n <= 0:
                    continue
                padded_c = np.ascontiguousarray(padded, dtype=np.float64)
                out_arr = np.empty(emit_n, dtype=np.uint8)
                st = self.sdm_states[c]
                rev_ptr = upsampler._rev_mat.ctypes.data_as(ctypes.POINTER(ctypes.c_double))
                pad_ptr = padded_c.ctypes.data_as(ctypes.POINTER(ctypes.c_double))
                out_ptr = out_arr.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8))
                if self.use_custom:
                    self.sdm5.sdm_upsample8x_and_modulate_custom(
                        ctypes.byref(st),
                        pad_ptr,
                        emit_n,
                        rev_ptr,
                        upsampler._branch_stride,
                        out_ptr,
                        self._c_order,
                        self._c_arr,
                        self._g_arr,
                        self._c_clamp,
                        self.dither_mode,
                    )
                else:
                    self.sdm5.sdm_upsample8x_and_modulate(
                        ctypes.byref(st),
                        pad_ptr,
                        emit_n,
                        rev_ptr,
                        upsampler._branch_stride,
                        out_ptr,
                        self.order_mode,
                        self.dither_mode,
                    )
                out_buf.extend(out_arr.tobytes())
                del padded, padded_c, out_arr
                continue

            up = upsampler.process_chunk(
                seg,
                is_last=seg_last,
                workers=fir_workers,
                pool=self._pool if fir_workers > 1 else None,
            )
            n_up = (len(up) // 8) * 8
            if n_up == 0:
                del up
                continue
            if n_up != len(up):
                up = up[:n_up]
            if self.sdm5 is not None:
                up = np.ascontiguousarray(up, dtype=np.float64)
                out_arr = np.empty(n_up // 8, dtype=np.uint8)
                st = self.sdm_states[c]
                if self.use_custom:
                    self.sdm5.sdm_modulate_custom(
                        ctypes.byref(st),
                        up.ctypes.data_as(ctypes.POINTER(ctypes.c_double)),
                        out_arr.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
                        n_up,
                        self._c_order,
                        self._c_arr,
                        self._g_arr,
                        self._c_clamp,
                        self.dither_mode,
                    )
                elif _SDM_HAS_EX:
                    self.sdm5.sdm_modulate_ex(
                        ctypes.byref(st),
                        up.ctypes.data_as(ctypes.POINTER(ctypes.c_double)),
                        out_arr.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
                        n_up,
                        self.order_mode,
                        self.dither_mode,
                    )
                else:
                    self.sdm5.sdm5_modulate(
                        ctypes.byref(st),
                        up.ctypes.data_as(ctypes.POINTER(ctypes.c_double)),
                        out_arr.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
                        n_up,
                    )
                out_buf.extend(out_arr.tobytes())
                del up, out_arr
            else:
                rng = self._rngs[c]
                carry = float(self.sdm_states[c])
                if self.dither_mode == 3:
                    dither = 0.0
                elif self.dither_mode == 1:
                    dither = (rng.random(n_up) - 0.5) * 0.0024
                else:
                    dither = (rng.random(n_up) - rng.random(n_up)) * 0.002
                np.clip(up + dither, -0.5, 0.5, out=up)
                s = np.cumsum(up * 0.5 + 0.5) + carry
                fl = np.floor(s)
                prev_fl = np.empty_like(fl)
                prev_fl[0] = np.floor(carry)
                prev_fl[1:] = fl[:-1]
                bits = (fl > prev_fl).astype(np.uint8)
                self.sdm_states[c] = float(s[-1] - fl[-1])
                out_buf.extend(np.packbits(bits, bitorder="big").tobytes())
                del up, s, fl, prev_fl, bits

        return bytes(out_buf)

    def process_chunk(self, samples_f32: np.ndarray, is_last: bool = False) -> List[bytes]:
        arr = np.asarray(samples_f32, dtype=np.float32)
        if arr.ndim == 1:
            arr = arr[:, None]
        n_frames, ch = arr.shape
        if ch != self.channels:
            raise ValueError(f"Expected {self.channels} channels, got {ch}.")
        if n_frames == 0 and not is_last:
            return [b"" for _ in range(self.channels)]

        if self._pool is not None and ch > 1 and n_frames >= 35280 and self.eff_workers > 1:
            return list(self._pool.map(lambda c: self._run_channel(c, arr[:, c], is_last, fir_workers=1), range(ch)))
        fir_w = self.eff_workers if (ch == 1 and self.eff_workers > 1) else 1
        return [self._run_channel(c, arr[:, c], is_last, fir_workers=fir_w) for c in range(ch)]


def _read_exact(stream, n_bytes: int) -> bytes:
    buf = bytearray()
    while len(buf) < n_bytes:
        part = stream.read(n_bytes - len(buf))
        if not part:
            break
        buf.extend(part)
    return bytes(buf)


def iter_pcm_float32_chunks(
    path: str,
    channels: int,
    start_sec: float = 0.0,
    end_sec: Optional[float] = None,
    dsd_preset: str = "balanced",
    downmix_stereo: bool = False,
    dc_block: bool = False,
    phase_invert: bool = False,
    channel_map: str = "default",
    hdcd_mode: str = "off",
    deemphasis: bool = False,
    gain_db: float = 0.0,
    pre_sdm_limiter: str = "off",
    chunk_sec: float = 2.0,
    cancel_event=None,
) -> Generator[Tuple[np.ndarray, bool], None, None]:
    """Stream decoded 352.8 kHz float32 chunks `(chunk, is_last)` from FFmpeg with mastering DSP."""
    import threading

    ffmpeg = _find_ffmpeg_tool("ffmpeg")
    preset_key = (dsd_preset or "balanced").strip().lower()
    preset = DSD_PRESETS.get(preset_key, DSD_PRESETS["balanced"])
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    cmd = [ffmpeg, "-v", "error"]
    if start_sec > 0:
        cmd += ["-ss", f"{start_sec:.6f}"]
    if end_sec is not None:
        cmd += ["-to", f"{end_sec:.6f}"]
    cmd += ["-i", path]

    af_steps: List[str] = []
    if should_apply_hdcd(path, hdcd_mode, ffmpeg_path=ffmpeg):
        af_steps.append("hdcd=disable_autoconvert=0")
    if dc_block:
        af_steps.append("highpass=f=4:p=1")
    if _ffmpeg_has_soxr(ffmpeg):
        af_steps.append(f"aresample=resampler=soxr:precision={preset['soxr_prec']}:osr=352800")
    else:
        af_steps.append(f"aresample=filter_size={preset['aresample_taps']}:phase_shift=10:cutoff=0.95:osr=352800")
    if deemphasis:
        af_steps.append(deemphasis_ffmpeg_filter(352800.0))

    cmd += ["-af", ",".join(af_steps), "-ac", str(channels), "-ar", "352800", "-f", "f32le", "pipe:1"]
    chunk_frames = max(4096, int(round(max(0.1, float(chunk_sec)) * 352800)))
    bytes_per_chunk = chunk_frames * channels * 4
    limiter = StreamingPreSdmLimiter(mode=pre_sdm_limiter, sample_rate=352800) if (pre_sdm_limiter or "off").strip().lower() != "off" else None
    cmap = (channel_map or "default").strip().lower()

    def _transform_chunk(raw_b: bytes) -> Optional[np.ndarray]:
        samples = np.frombuffer(raw_b, dtype="<f4")
        n_frames = len(samples) // channels
        if n_frames == 0:
            return None
        arr = samples[: n_frames * channels].reshape(n_frames, channels).copy()
        if cmap == "swap_lr" and channels >= 2:
            order_idx = list(range(channels))
            order_idx[0], order_idx[1] = 1, 0
            arr = arr[:, order_idx]
        elif cmap in ("itu_to_smpte", "smpte_to_itu") and channels == 6:
            arr = arr[:, [0, 1, 4, 5, 2, 3]]
        if downmix_stereo and channels > 2:
            if channels >= 6:
                fl = 0.5000 * arr[:, 0] + 0.353553 * arr[:, 2] + 0.353553 * arr[:, 4]
                fr = 0.5000 * arr[:, 1] + 0.353553 * arr[:, 2] + 0.353553 * arr[:, 5]
                arr = np.column_stack([fl, fr]).astype(np.float32)
            elif channels == 5:
                fl = 0.5000 * arr[:, 0] + 0.353553 * arr[:, 2] + 0.353553 * arr[:, 3]
                fr = 0.5000 * arr[:, 1] + 0.353553 * arr[:, 2] + 0.353553 * arr[:, 4]
                arr = np.column_stack([fl, fr]).astype(np.float32)
            elif channels == 4:
                fl = 0.5858 * arr[:, 0] + 0.4142 * arr[:, 2]
                fr = 0.5858 * arr[:, 1] + 0.4142 * arr[:, 3]
                arr = np.column_stack([fl, fr]).astype(np.float32)
            else:
                arr = arr[:, :2].copy()
        if phase_invert:
            arr = -arr
        if gain_db and abs(float(gain_db)) > 1e-6:
            arr = apply_gain_db(arr, float(gain_db))
        return arr

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=creation_flags)
    stderr_chunks: List[bytes] = []

    def _drain_stderr():
        assert proc.stderr is not None
        while True:
            data = proc.stderr.read(4096)
            if not data:
                break
            stderr_chunks.append(data)

    err_thread = threading.Thread(target=_drain_stderr, daemon=True)
    err_thread.start()

    q: "queue.Queue[Tuple[str, object]]" = queue.Queue(maxsize=3)
    stop_prefetch = threading.Event()

    def _put_item(kind: str, val: object) -> bool:
        while not stop_prefetch.is_set() and (cancel_event is None or not cancel_event.is_set()):
            try:
                q.put((kind, val), timeout=0.05)
                return True
            except queue.Full:
                continue
        return False

    def _prefetch_worker():
        try:
            assert proc.stdout is not None
            pending_arr: Optional[np.ndarray] = None
            emitted = False
            while not stop_prefetch.is_set():
                if cancel_event is not None and cancel_event.is_set():
                    return
                raw_b = _read_exact(proc.stdout, bytes_per_chunk)
                if not raw_b:
                    break
                arr = _transform_chunk(raw_b)
                del raw_b
                if arr is None:
                    continue
                if pending_arr is not None:
                    out = limiter.process_chunk(pending_arr, is_last=False) if limiter is not None else pending_arr
                    if out.shape[0] > 0:
                        emitted = True
                        if not _put_item("chunk", (out, False)):
                            return
                pending_arr = arr

            if pending_arr is not None:
                out = limiter.process_chunk(pending_arr, is_last=True) if limiter is not None else pending_arr
                emitted = True
                _put_item("chunk", (out, True))

            proc.wait()
            err_thread.join(timeout=2.0)
            if cancel_event is not None and cancel_event.is_set():
                return
            if proc.returncode != 0:
                err_txt = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()
                raise RuntimeError(f"FFmpeg decode failed for '{os.path.basename(path)}': {err_txt}")
            if not emitted:
                raise ValueError(f"Decoded 0 audio samples from '{os.path.basename(path)}'.")
            _put_item("done", None)
        except Exception as exc:
            _put_item("err", exc)

    pre_thread = threading.Thread(target=_prefetch_worker, daemon=True)
    pre_thread.start()

    completed_ok = False
    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                return
            try:
                kind, val = q.get(timeout=0.05)
            except queue.Empty:
                continue
            if kind == "chunk":
                yield val  # type: ignore[misc]
            elif kind == "done":
                completed_ok = True
                break
            elif kind == "err":
                raise val  # type: ignore[misc]
    finally:
        stop_prefetch.set()
        if not completed_ok and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except Exception:
                pass
        if proc.stderr is not None:
            try:
                proc.stderr.close()
            except Exception:
                pass
        pre_thread.join(timeout=2.0)


def iter_pcm_modulated_dsd_chunks(
    path: str,
    src_channels: int,
    out_channels: int,
    start_sec: float = 0.0,
    end_sec: Optional[float] = None,
    sdm_order: str = "5th",
    sdm_dither: str = "tpdf",
    dsd_preset: str = "balanced",
    custom_profile: Optional[dict] = None,
    downmix_stereo: bool = False,
    dc_block: bool = False,
    phase_invert: bool = False,
    channel_map: str = "default",
    hdcd_mode: str = "off",
    deemphasis: bool = False,
    gain_db: float = 0.0,
    pre_sdm_limiter: str = "off",
    chunk_sec: float = 4.0,
    overlap_frames: int = 352800,
    workers: int = 0,
    cancel_event=None,
) -> Generator[Tuple[List[bytes], int], None, None]:
    """
    Decode PCM via async FFmpeg prefetch and modulate to DSD64 across multiple cores
    using overlap-warmed time slicing (1.0s FIR+SDM warm-up prefix + 32-sample FIR lookahead).
    Yields `(ch_dsd_bytes, pcm_frames_in_chunk)` in exact sample order with bounded RAM.
    """
    if workers and workers > 0:
        slice_workers = min(16, int(workers))
    else:
        slice_workers = min(16, max(1, os.cpu_count() or 4))

    if slice_workers <= 1:
        mod = StreamingDsdModulator(
            channels=out_channels,
            sdm_order=sdm_order,
            sdm_dither=sdm_dither,
            dsd_preset=dsd_preset,
            custom_profile=custom_profile,
            workers=1,
        )
        try:
            for pcm_chunk, is_last in iter_pcm_float32_chunks(
                path,
                src_channels,
                start_sec=start_sec,
                end_sec=end_sec,
                dsd_preset=dsd_preset,
                downmix_stereo=downmix_stereo,
                dc_block=dc_block,
                phase_invert=phase_invert,
                channel_map=channel_map,
                hdcd_mode=hdcd_mode,
                deemphasis=deemphasis,
                gain_db=gain_db,
                pre_sdm_limiter=pre_sdm_limiter,
                chunk_sec=chunk_sec,
                cancel_event=cancel_event,
            ):
                if cancel_event is not None and cancel_event.is_set():
                    return
                nf = pcm_chunk.shape[0]
                yield mod.process_chunk(pcm_chunk, is_last=is_last), nf
                del pcm_chunk
        finally:
            mod.close()
        return

    ov_n = max(64, int(overlap_frames))
    right_ctx_n = 64

    def _mod_slice(work_pcm: np.ndarray, warm_len: int, core_len: int) -> List[bytes]:
        m = StreamingDsdModulator(
            channels=out_channels,
            sdm_order=sdm_order,
            sdm_dither=sdm_dither,
            dsd_preset=dsd_preset,
            custom_profile=custom_profile,
            workers=1,
        )
        try:
            out_ch = m.process_chunk(work_pcm, is_last=True)
            return [c[warm_len : warm_len + core_len] for c in out_ch]
        finally:
            m.close()

    pcm_iter = iter_pcm_float32_chunks(
        path,
        src_channels,
        start_sec=start_sec,
        end_sec=end_sec,
        dsd_preset=dsd_preset,
        downmix_stereo=downmix_stereo,
        dc_block=dc_block,
        phase_invert=phase_invert,
        channel_map=channel_map,
        hdcd_mode=hdcd_mode,
        deemphasis=deemphasis,
        gain_db=gain_db,
        pre_sdm_limiter=pre_sdm_limiter,
        chunk_sec=chunk_sec,
        cancel_event=cancel_event,
    )

    prev_tail: Optional[np.ndarray] = None
    pending_cur: Optional[np.ndarray] = None
    in_flight: List[Tuple[object, int]] = []

    with ThreadPoolExecutor(max_workers=slice_workers) as pool:
        try:
            for nxt_chunk, _is_last in pcm_iter:
                if cancel_event is not None and cancel_event.is_set():
                    return
                if pending_cur is None:
                    pending_cur = nxt_chunk
                    continue

                parts: List[np.ndarray] = []
                warm_len = 0
                if prev_tail is not None and prev_tail.shape[0] > 0:
                    parts.append(prev_tail)
                    warm_len = prev_tail.shape[0]
                parts.append(pending_cur)
                right_len = min(right_ctx_n, nxt_chunk.shape[0])
                if right_len > 0:
                    parts.append(nxt_chunk[:right_len])
                work_pcm = np.concatenate(parts, axis=0) if len(parts) > 1 else pending_cur
                core_len = pending_cur.shape[0]
                in_flight.append((pool.submit(_mod_slice, work_pcm, warm_len, core_len), core_len))

                if core_len >= ov_n:
                    prev_tail = pending_cur[-ov_n:].copy()
                elif prev_tail is not None:
                    prev_tail = np.concatenate([prev_tail, pending_cur], axis=0)[-ov_n:].copy()
                else:
                    prev_tail = pending_cur.copy()
                pending_cur = nxt_chunk

                while len(in_flight) >= slice_workers:
                    fut, nf = in_flight.pop(0)
                    yield fut.result(), nf  # type: ignore[union-attr]

            if pending_cur is not None and (cancel_event is None or not cancel_event.is_set()):
                parts = []
                warm_len = 0
                if prev_tail is not None and prev_tail.shape[0] > 0:
                    parts.append(prev_tail)
                    warm_len = prev_tail.shape[0]
                parts.append(pending_cur)
                work_pcm = np.concatenate(parts, axis=0) if len(parts) > 1 else pending_cur
                core_len = pending_cur.shape[0]
                in_flight.append((pool.submit(_mod_slice, work_pcm, warm_len, core_len), core_len))
                prev_tail = None
                pending_cur = None

            while in_flight:
                if cancel_event is not None and cancel_event.is_set():
                    return
                fut, nf = in_flight.pop(0)
                yield fut.result(), nf  # type: ignore[union-attr]
        finally:
            pcm_iter.close()


def iter_dsf_planar_chunks(
    path: str,
    start_sec: float = 0.0,
    end_sec: Optional[float] = None,
    chunk_blocks: int = 256,
) -> Iterator[List[bytes]]:
    """Stream MSB-first planar DSD byte chunks `[ch0, ..., chN]` from a DSF file."""
    with open(path, "rb") as f:
        header = f.read(28)
        if header[:4] != b"DSD ":
            raise ValueError(f"Not a valid DSF file: {path}")
        if f.read(4) != b"fmt ":
            raise ValueError(f"Missing 'fmt ' chunk in DSF: {path}")
        fmt_size = struct.unpack("<Q", f.read(8))[0]
        fmt_data = f.read(fmt_size - 12)
        (_fv, _fi, _ct, channels, sample_rate, bits_per_sample, sample_count, block_size_per_ch, _res) = struct.unpack(
            "<IIIIIIQII", fmt_data[:40]
        )
        if sample_rate not in _SUPPORTED_DSD_RATES:
            raise ValueError(f"Unsupported DSD sample rate {sample_rate} Hz (expected DSD64/128/256/512)")
        if bits_per_sample != 1:
            raise ValueError(f"Expected 1-bit DSD, got {bits_per_sample}-bit")
        if f.read(4) != b"data":
            raise ValueError(f"Missing 'data' chunk in DSF: {path}")
        data_size = struct.unpack("<Q", f.read(8))[0] - 12
        data_start = f.tell()

        total_bytes_per_ch = (sample_count + 7) // 8
        stride = block_size_per_ch * channels
        if stride <= 0:
            raise ValueError(f"Invalid DSF block size in {path}")
        total_blocks_in_file = data_size // stride
        b_start = max(0, int(round(max(0.0, float(start_sec)) * sample_rate / 8.0)))
        b_end = total_bytes_per_ch if end_sec is None else min(total_bytes_per_ch, max(b_start, int(round(float(end_sec) * sample_rate / 8.0))))
        if b_end <= b_start:
            return

        start_block = b_start // block_size_per_ch
        end_block = min(total_blocks_in_file, (b_end + block_size_per_ch - 1) // block_size_per_ch)
        f.seek(data_start + start_block * stride)

        pos_ch = start_block * block_size_per_ch
        blk_step = max(1, int(chunk_blocks))
        cur_block = start_block
        while cur_block < end_block:
            read_blocks = min(blk_step, end_block - cur_block)
            raw = f.read(read_blocks * stride)
            if not raw:
                break
            actual_blocks = len(raw) // stride
            if actual_blocks == 0:
                break
            ch_bufs = [bytearray() for _ in range(channels)]
            for bi in range(actual_blocks):
                base = bi * stride
                for c in range(channels):
                    s_off = base + c * block_size_per_ch
                    ch_bufs[c].extend(raw[s_off : s_off + block_size_per_ch].translate(_BIT_REV))
            blk_bytes = actual_blocks * block_size_per_ch
            trim_l = max(0, b_start - pos_ch)
            trim_r = min(blk_bytes, b_end - pos_ch)
            if trim_r > trim_l:
                yield [bytes(buf[trim_l:trim_r]) for buf in ch_bufs]
            pos_ch += blk_bytes
            cur_block += actual_blocks


def iter_dff_planar_chunks(
    path: str,
    start_sec: float = 0.0,
    end_sec: Optional[float] = None,
    chunk_bytes: int = 4 * 1024 * 1024,
) -> Iterator[List[bytes]]:
    """Stream MSB-first planar DSD byte chunks `[ch0, ..., chN]` from an uncompressed DFF file."""
    with open(path, "rb") as f:
        if f.read(4) != b"FRM8":
            raise ValueError(f"Not a valid DFF (DSDIFF) file: {path}")
        _form_size = struct.unpack(">Q", f.read(8))[0]
        if f.read(4) != b"DSD ":
            raise ValueError(f"Not a DSDIFF file: {path}")
        channels = 2
        sample_rate = 2822400
        dsd_offset = None
        dsd_size = 0

        while True:
            hdr = f.read(12)
            if len(hdr) < 12:
                break
            ck_id = hdr[:4]
            ck_size = struct.unpack(">Q", hdr[4:12])[0]
            if ck_id == b"PROP":
                prop_end = f.tell() + ck_size
                _prop_type = f.read(4)
                while f.tell() < prop_end:
                    sub_hdr = f.read(12)
                    if len(sub_hdr) < 12:
                        break
                    sub_id = sub_hdr[:4]
                    sub_size = struct.unpack(">Q", sub_hdr[4:12])[0]
                    sub_data = f.read(sub_size)
                    if sub_size % 2 == 1:
                        f.read(1)
                    if sub_id == b"FS  ":
                        sample_rate = struct.unpack(">I", sub_data[:4])[0]
                    elif sub_id == b"CHNL":
                        channels = struct.unpack(">H", sub_data[:2])[0]
                    elif sub_id == b"CMPR" and sub_data[:4] != b"DSD ":
                        raise ValueError("Compressed DST DFF is not supported; use uncompressed DSD.")
            elif ck_id == b"DSD ":
                dsd_offset = f.tell()
                dsd_size = ck_size
                f.seek(ck_size + (ck_size % 2), os.SEEK_CUR)
            else:
                f.seek(ck_size + (ck_size % 2), os.SEEK_CUR)

        if sample_rate not in _SUPPORTED_DSD_RATES:
            raise ValueError(f"Unsupported DSD sample rate {sample_rate} Hz (expected DSD64/128/256/512)")
        if dsd_offset is None or channels <= 0:
            return

        total_bytes_per_ch = dsd_size // channels
        b_start = max(0, int(round(max(0.0, float(start_sec)) * sample_rate / 8.0)))
        b_end = total_bytes_per_ch if end_sec is None else min(total_bytes_per_ch, max(b_start, int(round(float(end_sec) * sample_rate / 8.0))))
        if b_end <= b_start:
            return

        f.seek(dsd_offset + b_start * channels)
        remaining = (b_end - b_start) * channels
        step = max(channels, (int(chunk_bytes) // channels) * channels)
        while remaining > 0:
            to_read = min(step, remaining)
            raw = f.read(to_read)
            if not raw:
                break
            usable = (len(raw) // channels) * channels
            if usable == 0:
                break
            yield [raw[:usable][c::channels] for c in range(channels)]
            remaining -= len(raw)


class StreamingDsfWriter:
    """Incremental DSF file writer accepting MSB-first planar byte chunks."""

    _DSF_BLOCK = 4096

    def __init__(self, out_path: str, channels: int, sample_rate: int = 2822400):
        self.out_path = out_path
        self.channels = max(1, int(channels))
        self.sample_rate = int(sample_rate)
        self._ch_type = {2: 2, 4: 4, 5: 6, 6: 7}.get(self.channels, self.channels)
        self._bufs = [bytearray() for _ in range(self.channels)]
        self._written_bytes_per_ch = 0
        self._data_payload_bytes = 0
        self._total_bytes_per_ch = 0
        self._f = None

    def __enter__(self) -> "StreamingDsfWriter":
        os.makedirs(os.path.dirname(os.path.abspath(self.out_path)), exist_ok=True)
        self._f = open(self.out_path, "wb")
        self._f.write(b"\x00" * (28 + 52 + 12))
        return self

    def write_planar(self, ch_chunks: List[bytes]) -> None:
        if self._f is None:
            raise RuntimeError("StreamingDsfWriter is not open.")
        if not ch_chunks:
            return
        min_len = min(len(c) for c in ch_chunks[: self.channels])
        if min_len == 0:
            return
        for c in range(self.channels):
            self._bufs[c].extend(ch_chunks[c][:min_len].translate(_BIT_REV))
        self._total_bytes_per_ch += min_len
        blk = self._DSF_BLOCK
        full_blocks = min(len(b) for b in self._bufs) // blk
        if full_blocks > 0:
            for bi in range(full_blocks):
                s = bi * blk
                e = s + blk
                for c in range(self.channels):
                    self._f.write(self._bufs[c][s:e])
            cut = full_blocks * blk
            for c in range(self.channels):
                del self._bufs[c][:cut]
            self._written_bytes_per_ch += cut
            self._data_payload_bytes += cut * self.channels

    def close(self) -> None:
        if self._f is None:
            return
        try:
            blk = self._DSF_BLOCK
            rem = max(len(b) for b in self._bufs) if self._bufs else 0
            if rem > 0:
                padded = ((rem + blk - 1) // blk) * blk
                ch_pad = [bytes(self._bufs[c]).ljust(padded, b"\x69") for c in range(self.channels)]
                for off in range(0, padded, blk):
                    for c in range(self.channels):
                        self._f.write(ch_pad[c][off : off + blk])
                self._written_bytes_per_ch += padded
                self._data_payload_bytes += padded * self.channels
                for b in self._bufs:
                    b.clear()

            data_sz = 12 + self._data_payload_bytes
            total_sz = 28 + 52 + data_sz
            sample_count = self._total_bytes_per_ch * 8
            dsd_hdr = struct.pack("<4sQQQ", b"DSD ", 28, total_sz, 0)
            fmt_hdr = struct.pack(
                "<4sQIIIIIIQII",
                b"fmt ",
                52,
                1,
                0,
                self._ch_type,
                self.channels,
                self.sample_rate,
                1,
                sample_count,
                blk,
                0,
            )
            data_hdr = struct.pack("<4sQ", b"data", data_sz)
            self._f.seek(0)
            self._f.write(dsd_hdr + fmt_hdr + data_hdr)
        finally:
            self._f.close()
            self._f = None

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()


def transcode_high_dsd_to_file(
    src_path: str,
    out_path: str,
    fmt: str = "dsf",
    sdm_order: str = "7th",
    sdm_dither: str = "tpdf",
    dsd_preset: str = "archival",
    custom_profile: Optional[dict] = None,
    workers: int = 0,
    dc_block: bool = False,
    phase_invert: bool = False,
    channel_map: str = "default",
    pre_sdm_limiter: str = "off",
    hdcd_mode: str = "off",
    deemphasis_mode: str = "off",
    gain_db: float = 0.0,
    target_lufs: Optional[float] = None,
) -> str:
    """Directly transcode DSD128/256/512 (or PCM) into DSD64 `.dsf` or `.wv` without ISO authoring."""
    fmt_clean = fmt.strip().lower()
    if fmt_clean not in ("dsf", "wv"):
        raise ValueError(f"Unsupported DSD transcode output format: {fmt} (use 'dsf' or 'wv').")
    trk = load_dsd_track(
        src_path,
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
        gain_db=gain_db,
        target_lufs=target_lufs,
    )
    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    if fmt_clean == "dsf":
        _write_dsd64_dsf_from_track(trk, out_path)
    else:
        wavpack = _find_ffmpeg_tool("wavpack")
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        with tempfile.TemporaryDirectory(prefix="sacd_trans_wv_") as tmpdir:
            tmp_dsf = os.path.join(tmpdir, "src.dsf")
            _write_dsd64_dsf_from_track(trk, tmp_dsf)
            wv_tags = ["-w", f"Title={trk.title}"]
            if trk.artist:
                wv_tags += ["-w", f"Artist={trk.artist}"]
            if trk.album:
                wv_tags += ["-w", f"Album={trk.album}"]
            if trk.isrc:
                wv_tags += ["-w", f"ISRC={trk.isrc}"]
            res = subprocess.run(
                [wavpack, "-y", "-q"] + wv_tags + [tmp_dsf, "-o", out_path],
                capture_output=True,
                text=True,
                creationflags=creation_flags,
            )
            if res.returncode != 0 or not os.path.isfile(out_path):
                raise RuntimeError(f"WavPack DSD transcode failed: {(res.stderr or res.stdout).strip()}")
    return out_path
