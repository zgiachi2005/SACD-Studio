"""
SACD ISO Inspector & Extractor.
Reads 2,048-byte and 2,064-byte/sector SACD ISOs (Stereo TWOCHTOC and Multichannel MULCHTOC),
both uncompressed Plain DSD and DST-compressed streams.
Outputs:
- .dsf (with embedded ID3v2.3 metadata)
- .dff (uncompressed DSDIFF with DIIN metadata)
- .flac / .wav (24-bit PCM via ffmpeg)
"""

import ctypes
import hashlib
import os
import re
import shutil
import struct
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Dict, Iterator, List, Optional, Tuple

from sacd_studio.core.cue_utils import format_single_file_cue_text, write_cue_sheet, write_single_file_cue_sheet
from sacd_studio.core.dst_encoder import _find_cladst
from sacd_studio.core.flac_utils import (
    build_flac_cuesheet_block,
    read_flac_streaminfo,
    update_apev2_tags,
    update_flac_metadata,
)
from sacd_studio.dsp.loudness import (
    LoudnessInfo,
    compute_album_lufs,
    compute_album_replaygain,
    format_rg_gain,
    format_rg_peak,
    scan_audio_loudness,
)
from sacd_studio.dsp.mastering import (
    compute_target_lufs_gain_db,
    deemphasis_ffmpeg_filter,
)
from sacd_studio.core.sacd_builder import genre_name_from_index
from sacd_studio.services.tools_manager import find_tool_binary, get_parallel_workers

_PCM_FMTS = ("flac", "wav", "wav32f", "dxd", "alac", "aiff")
_ISRC_SYNTAX_RE = re.compile(r"^[A-Z]{2}[A-Z0-9]{3}\d{7}$")


def _format_extension(fmt: str) -> str:
    f = (fmt or "dsf").strip().lower().lstrip(".")
    if f in ("wav32f", "dxd", "cd_redbook"):
        return "wav"
    if f == "alac":
        return "m4a"
    return f


_BIT_REV = bytes(int(f"{b:08b}"[::-1], 2) for b in range(256))
_DSF_BLOCK = 4096
_DSF_CH_TYPE = {2: 2, 4: 4, 5: 6, 6: 7}
_DFF_CH_IDS = {
    2: [b"SLFT", b"SRGT"],
    4: [b"SLFT", b"SRGT", b"LS  ", b"RS  "],
    5: [b"SLFT", b"SRGT", b"C   ", b"LS  ", b"RS  "],
    6: [b"SLFT", b"SRGT", b"C   ", b"LFE ", b"LS  ", b"RS  "],
}

DEFAULT_FILENAME_TEMPLATE = "{track:02d} - {title}"
FILENAME_TEMPLATE_PRESETS = [
    "{track:02d} - {title}",
    "{track:02d} - {artist} - {title}",
    "{album_artist} - {album} ({year})/{track:02d} - {title}",
    "{album}/{area}/{track:02d} - {title}",
]


@dataclass
class SacdTrackInfo:
    index: int  # 1-based
    title: str
    performer: str
    composer: str
    start_lsn: int
    length_lsn: int
    duration_sec: float
    songwriter: str = ""
    arranger: str = ""
    isrc: str = ""
    start_time_str: str = ""
    pregap_sec: float = 0.0


@dataclass
class SacdAreaInfo:
    name: str  # "Stereo 2.0" or "Multichannel 5.1"
    is_multichannel: bool
    channels: int
    sample_rate: int
    is_dst: bool
    frame_format: int
    toc_start_lsn: int
    toc_sectors: int
    audio_start_lsn: int
    audio_end_lsn: int
    tracks: List[SacdTrackInfo] = field(default_factory=list)
    toc2_start_lsn: int = 0
    total_duration_sec: float = 0.0
    total_audio_sectors: int = 0
    avg_bitrate_kbps: float = 0.0


@dataclass
class SacdDiscInfo:
    iso_path: str
    sector_size: int
    data_offset: int
    album_title: str
    album_artist: str
    catalog: str
    year: int
    areas: List[SacdAreaInfo] = field(default_factory=list)
    scarletbook_version: str = "1.20"
    file_size: int = 0
    total_sectors: int = 0
    genre: str = ""
    publisher: str = ""
    copyright_str: str = ""
    month: int = 1
    day: int = 1


def find_wavpack() -> Optional[str]:
    return find_tool_binary("wavpack")


def _decode_sacd_str(raw: bytes, charset_code: int) -> str:
    if charset_code == 7:
        try:
            return raw.decode("utf-8").strip()
        except UnicodeDecodeError:
            pass
    return raw.decode("latin-1", errors="replace").strip()


def find_ffmpeg() -> Optional[str]:
    return find_tool_binary("ffmpeg")


def find_cover_art_near(path: str) -> Optional[str]:
    """Auto-detect Cover.jpg / folder.jpg / front.jpg / cover.png in the same folder as `path`."""
    if not path:
        return None
    folder = path if os.path.isdir(path) else os.path.dirname(path)
    if not folder or not os.path.isdir(folder):
        return None
    priority = ("cover.jpg", "folder.jpg", "front.jpg", "cover.jpeg", "cover.png", "folder.png", "front.png")
    try:
        entries = {f.lower(): os.path.join(folder, f) for f in os.listdir(folder)}
    except OSError:
        return None
    for name in priority:
        if name in entries and os.path.isfile(entries[name]):
            return entries[name]
    return None


def _safe_filename(name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|]+', "_", name).strip(". ")
    return cleaned or "track"


def format_track_output_path(
    output_dir: str,
    template: str,
    disc: SacdDiscInfo,
    area: SacdAreaInfo,
    track: SacdTrackInfo,
    ext: str,
) -> str:
    """
    Render a dynamic folder/filename template safely under `output_dir`,
    sanitizing path components and preventing directory traversal (`..`).
    """
    tpl = (template or DEFAULT_FILENAME_TEMPLATE).strip() or DEFAULT_FILENAME_TEMPLATE
    tokens = {
        "track": track.index,
        "title": track.title or f"Track {track.index:02d}",
        "artist": track.performer or disc.album_artist or "Unknown Artist",
        "performer": track.performer or disc.album_artist or "Unknown Artist",
        "album": disc.album_title or "SACD Album",
        "album_artist": disc.album_artist or "Unknown Artist",
        "year": str(disc.year) if disc.year else "0000",
        "genre": disc.genre or "Unknown",
        "catalog": disc.catalog or "SACD",
        "area": area.name,
        "composer": track.composer or "",
        "isrc": track.isrc or "",
    }
    safe_tokens = {
        k: (_safe_filename(str(v)) if not isinstance(v, int) else v)
        for k, v in tokens.items()
    }
    try:
        rendered = tpl.format(**safe_tokens)
    except Exception:
        rendered = f"{track.index:02d} - {_safe_filename(track.title)}"

    parts = [p for p in re.split(r"[\\/]+", rendered) if p and p not in (".", "..")]
    if not parts:
        parts = [f"{track.index:02d} - {_safe_filename(track.title)}"]
    clean_parts = [_safe_filename(p) for p in parts]
    rel = os.path.join(*clean_parts)
    ext_clean = _format_extension(ext)
    full_path = os.path.abspath(os.path.join(output_dir, f"{rel}.{ext_clean}"))
    base_abs = os.path.abspath(output_dir)
    if os.path.commonpath([base_abs, full_path]) != base_abs:
        full_path = os.path.join(base_abs, f"{track.index:02d} - {_safe_filename(track.title)}.{ext_clean}")
    return full_path


def _read_sectors(f, sec_sz: int, data_off: int, lsn: int, count: int = 1) -> bytes:
    if sec_sz == 2048 and data_off == 0:
        f.seek(lsn * 2048)
        return f.read(count * 2048)
    buf = bytearray()
    for i in range(count):
        f.seek((lsn + i) * sec_sz + data_off)
        buf.extend(f.read(2048))
    return bytes(buf)


def inspect_sacd_iso(iso_path: str) -> SacdDiscInfo:
    if not os.path.isfile(iso_path):
        raise FileNotFoundError(f"ISO not found: {iso_path}")

    file_size = os.path.getsize(iso_path)
    with open(iso_path, "rb") as f:
        head = f.read(2 * 1024 * 1024)
        idx = head.find(b"SACDMTOC")
        if idx == 510 * 2048:
            sec_sz, data_off = 2048, 0
        elif idx == 510 * 2064 + 12:
            sec_sz, data_off = 2064, 12
        else:
            raise ValueError("Not a valid SACD ISO (SACDMTOC signature not found at LSN 510).")

        total_sectors = file_size // sec_sz
        mtoc = _read_sectors(f, sec_sz, data_off, 510, 1)
        sb_ver = f"{mtoc[8]}.{mtoc[9]:02d}"
        acat = mtoc[0x18:0x28].decode("latin-1", errors="replace").strip("\x00 ")
        g_idx = mtoc[0x2B] if mtoc[0x28] else 0
        disc_genre = genre_name_from_index(g_idx) if g_idx else ""
        yr, mo, dy = struct.unpack(">HBB", mtoc[0x78:0x7C])
        m_charset = mtoc[0x8A]
        a1_1, a1_2, a2_1, a2_2 = struct.unpack(">IIII", mtoc[0x40:0x50])
        a1_sz, a2_sz = struct.unpack(">HH", mtoc[0x54:0x58])

        mtext = _read_sectors(f, sec_sz, data_off, 511, 1)

        def _mtxt(ptr_off: int) -> str:
            ptr = struct.unpack(">H", mtext[ptr_off : ptr_off + 2])[0]
            if not ptr or ptr >= len(mtext):
                return ""
            end = mtext.find(b"\x00", ptr)
            if end == -1:
                end = len(mtext)
            return _decode_sacd_str(mtext[ptr:end], m_charset)

        album_title = _mtxt(0x10) or os.path.splitext(os.path.basename(iso_path))[0]
        album_artist = _mtxt(0x12) or "Unknown Artist"
        publisher = _mtxt(0x14)
        copyright_str = _mtxt(0x16)

        areas: List[SacdAreaInfo] = []
        for is_mch, start, toc2_lsn, sz in ((False, a1_1, a1_2, a1_sz), (True, a2_1, a2_2, a2_sz)):
            if not start or not sz:
                continue
            toc = _read_sectors(f, sec_sz, data_off, start, sz)
            if toc[:8] not in (b"TWOCHTOC", b"MULCHTOC"):
                continue
            fs = 2822400 if toc[0x14] == 4 else 2822400
            ff = toc[0x15] & 0x0F
            ch = toc[0x20]
            tcnt = toc[0x45]
            tstart, tend = struct.unpack(">II", toc[0x48:0x50])
            a_charset = toc[0x5A]
            ttxt_off = struct.unpack(">H", toc[0x80:0x82])[0]

            # Peek first audio sector to know definitively if dst_encoded == 1
            first_aud = _read_sectors(f, sec_sz, data_off, tstart, 1)
            is_dst = bool(first_aud and (first_aud[0] & 1))

            trl1 = toc[1 * 2048 : 2 * 2048]
            trl2 = toc[2 * 2048 : 3 * 2048]
            igl = toc[3 * 2048 : 5 * 2048] if sz >= 5 else b""
            ttxt = toc[ttxt_off * 2048 :] if (ttxt_off and ttxt_off < sz) else b""

            tracks: List[SacdTrackInfo] = []
            prev_end_frames = 0
            for i in range(tcnt):
                lsn_s = struct.unpack(">I", trl1[0x008 + i * 4 : 0x00C + i * 4])[0]
                lsn_l = struct.unpack(">I", trl1[0x404 + i * 4 : 0x408 + i * 4])[0]
                sm, ss, sf, _ = trl2[0x008 + i * 4 : 0x00C + i * 4]
                dm, ds, df, _ = trl2[0x404 + i * 4 : 0x408 + i * 4]
                start_frames = (sm * 60 + ss) * 75 + sf
                dur_frames = (dm * 60 + ds) * 75 + df
                pregap_frames = max(0, start_frames - prev_end_frames)
                pregap_sec = pregap_frames / 75.0
                prev_end_frames = start_frames + dur_frames
                dur = dm * 60 + ds + df / 75.0
                start_tc = f"{sm:02d}:{ss:02d}:{sf:02d}"

                isrc = ""
                if igl[:8] == b"SACD_IGL" and 0x008 + (i + 1) * 12 <= len(igl):
                    raw_isrc = igl[0x008 + i * 12 : 0x008 + (i + 1) * 12]
                    cand = raw_isrc.decode("ascii", errors="ignore").strip("\x00 ")
                    if cand and any(c.isalnum() for c in cand):
                        isrc = cand

                title = f"Track {i + 1:02d}"
                performer = album_artist
                composer = ""
                songwriter = ""
                arranger = ""
                if ttxt[:8] == b"SACDTTxt":
                    pos = struct.unpack(">H", ttxt[8 + i * 2 : 10 + i * 2])[0]
                    if pos and pos + 4 < len(ttxt):
                        icnt = ttxt[pos]
                        cur = pos + 4
                        for _ in range(icnt):
                            if cur + 2 >= len(ttxt):
                                break
                            itype = ttxt[cur]
                            end = ttxt.find(b"\x00", cur + 2)
                            if end == -1:
                                break
                            txt = _decode_sacd_str(ttxt[cur + 2 : end], a_charset)
                            if itype == 1 and txt:
                                title = txt
                            elif itype == 2 and txt:
                                performer = txt
                            elif itype == 3 and txt:
                                songwriter = txt
                            elif itype == 4 and txt:
                                composer = txt
                            elif itype == 5 and txt:
                                arranger = txt
                            cur = end + 1
                            while (cur - pos) % 4 != 0:
                                cur += 1

                tracks.append(
                    SacdTrackInfo(
                        index=i + 1,
                        title=title,
                        performer=performer,
                        composer=composer,
                        start_lsn=lsn_s,
                        length_lsn=lsn_l,
                        duration_sec=dur,
                        songwriter=songwriter,
                        arranger=arranger,
                        isrc=isrc,
                        start_time_str=start_tc,
                        pregap_sec=pregap_sec,
                    )
                )

            total_dur = sum(t.duration_sec for t in tracks)
            total_aud_sec = sum(t.length_lsn for t in tracks) or max(0, tend - tstart + 1)
            avg_kbps = (total_aud_sec * 2048 * 8) / (total_dur * 1000.0) if total_dur > 0 else 0.0

            ch_label = {2: "Stereo 2.0", 4: "Multichannel 4.0", 5: "Multichannel 5.0", 6: "Multichannel 5.1"}.get(
                ch, f"{ch}-Channel"
            )
            areas.append(
                SacdAreaInfo(
                    name=ch_label,
                    is_multichannel=is_mch,
                    channels=ch,
                    sample_rate=fs,
                    is_dst=is_dst,
                    frame_format=ff,
                    toc_start_lsn=start,
                    toc_sectors=sz,
                    audio_start_lsn=tstart,
                    audio_end_lsn=tend,
                    tracks=tracks,
                    toc2_start_lsn=toc2_lsn,
                    total_duration_sec=total_dur,
                    total_audio_sectors=total_aud_sec,
                    avg_bitrate_kbps=avg_kbps,
                )
            )

        return SacdDiscInfo(
            iso_path=iso_path,
            sector_size=sec_sz,
            data_offset=data_off,
            album_title=album_title,
            album_artist=album_artist,
            catalog=acat,
            year=yr,
            areas=areas,
            scarletbook_version=sb_ver,
            file_size=file_size,
            total_sectors=total_sectors,
            genre=disc_genre,
            publisher=publisher,
            copyright_str=copyright_str,
            month=mo or 1,
            day=dy or 1,
        )


def _iter_sector_payloads(
    f,
    sec_sz: int,
    data_off: int,
    start_lsn: int,
    count: int,
    batch_sectors: int = 512,
) -> Iterator[bytes]:
    """Yield 2048-byte sector payloads in large sequential batches (handles 2048B & 2064B ISOs)."""
    if count <= 0:
        return
    f.seek(start_lsn * sec_sz)
    remaining = count
    step = max(1, int(batch_sectors))
    if sec_sz == 2048 and data_off == 0:
        while remaining > 0:
            n = min(step, remaining)
            buf = f.read(n * 2048)
            if not buf:
                break
            got = len(buf) // 2048
            if got == 0:
                break
            mv = memoryview(buf)
            for i in range(got):
                yield mv[i * 2048 : (i + 1) * 2048].tobytes()
            remaining -= got
            if got < n:
                break
        return

    end_off = data_off + 2048
    while remaining > 0:
        n = min(step, remaining)
        buf = f.read(n * sec_sz)
        if not buf:
            break
        got = len(buf) // sec_sz
        if got == 0:
            break
        mv = memoryview(buf)
        for i in range(got):
            base = i * sec_sz
            yield mv[base + data_off : base + end_off].tobytes()
        remaining -= got
        if got < n:
            break


def _iter_raw_frames(disc: SacdDiscInfo, start_lsn: int, length_lsn: int) -> Iterator[Tuple[bytes, bool]]:
    """Stream reassembled audio frames for one track with O(1) RAM using batched sector reads."""
    cur = bytearray()
    started = False
    is_dst = False

    with open(disc.iso_path, "rb") as f:
        for i, sec in enumerate(_iter_sector_payloads(f, disc.sector_size, disc.data_offset, start_lsn, length_lsn)):
            if len(sec) < 2048:
                break
            hdr = sec[0]
            p_cnt = (hdr >> 5) & 7
            f_cnt = (hdr >> 2) & 7
            dst = bool(hdr & 1)
            if i == 0:
                is_dst = dst

            pos = 1
            pkts = []
            for _ in range(p_cnt):
                w = struct.unpack_from(">H", sec, pos)[0]
                pos += 2
                pkts.append(((w >> 15) & 1, (w >> 11) & 7, w & 0x7FF))
            pos += f_cnt * (4 if dst else 3)

            for fstart, dtype, plen in pkts:
                if pos + plen > 2048:
                    break
                chunk = sec[pos : pos + plen]
                pos += plen
                if dtype != 2:  # Only DATA_TYPE_AUDIO
                    continue
                if fstart:
                    if started and cur:
                        yield bytes(cur), is_dst
                    cur = bytearray(chunk)
                    started = True
                elif started:
                    cur.extend(chunk)

    if started and cur:
        yield bytes(cur), is_dst


def _extract_raw_frames(disc: SacdDiscInfo, start_lsn: int, length_lsn: int) -> Tuple[List[bytes], bool]:
    """Read sectors for one track and reassemble audio frames. Returns (frames, is_dst)."""
    frames: List[bytes] = []
    is_dst = False
    for idx, (frame, f_dst) in enumerate(_iter_raw_frames(disc, start_lsn, length_lsn)):
        if idx == 0:
            is_dst = f_dst
        frames.append(frame)
    return frames, is_dst


def _build_id3v2(
    title: str,
    artist: str,
    album: str,
    composer: str,
    year: int,
    track_num: int,
    total_tracks: int,
    cover_path: Optional[str] = None,
    songwriter: str = "",
    arranger: str = "",
    isrc: str = "",
) -> bytes:
    def _frm(fid: str, txt: str) -> bytes:
        if not txt:
            return b""
        payload = b"\x03" + txt.encode("utf-8", errors="replace")
        return fid.encode("ascii") + struct.pack(">IH", len(payload), 0) + payload

    body = (
        _frm("TIT2", title)
        + _frm("TPE1", artist)
        + _frm("TALB", album)
        + _frm("TCOM", composer)
        + _frm("TEXT", songwriter)
        + _frm("TPE4", arranger)
        + _frm("TSRC", isrc)
        + (_frm("TYER", str(year)) if year else b"")
        + _frm("TRCK", f"{track_num}/{total_tracks}")
    )

    if cover_path and os.path.isfile(cover_path):
        try:
            try:
                from sacd_studio.core.artwork import optimize_cover_art_bytes
                img_bytes, mime_str, _w, _h = optimize_cover_art_bytes(cover_path, max_dim=1400)
                mime = mime_str.encode("ascii")
            except Exception:
                with open(cover_path, "rb") as cf:
                    img_bytes = cf.read()
                mime = b"image/png" if cover_path.lower().endswith(".png") else b"image/jpeg"
            # APIC: encoding(0=latin1) + mime + NUL + pic_type(3=front cover) + desc(NUL) + image_data
            apic_payload = b"\x00" + mime + b"\x00\x03\x00" + img_bytes
            body += b"APIC" + struct.pack(">IH", len(apic_payload), 0) + apic_payload
        except OSError:
            pass

    sz = len(body)
    syncsafe = bytes([(sz >> 21) & 0x7F, (sz >> 14) & 0x7F, (sz >> 7) & 0x7F, sz & 0x7F])
    return b"ID3\x03\x00\x00" + syncsafe + body


def _pcm_codec_args(fmt: str, pcm_rate: int) -> Tuple[List[str], int]:
    """Return (ffmpeg_codec_args, effective_sample_rate) for supported PCM extraction formats."""
    f = (fmt or "flac").strip().lower()
    if f == "flac":
        return (["-c:a", "flac", "-sample_fmt", "s32", "-bits_per_raw_sample", "24"], pcm_rate)
    if f == "wav":
        return (["-c:a", "pcm_s24le"], pcm_rate)
    if f == "wav32f":
        return (["-c:a", "pcm_f32le"], pcm_rate)
    if f == "dxd":
        return (["-c:a", "pcm_s24le"], 352800)
    if f == "alac":
        return (["-c:a", "alac"], pcm_rate)
    if f == "aiff":
        return (["-c:a", "pcm_s24be"], pcm_rate)
    raise ValueError(f"Unsupported PCM output format: {fmt}")


def _build_pcm_af_filter(
    pcm_gain_db: float = 0.0,
    pcm_lpf_hz: Optional[int] = None,
    limiter_mode: str = "off",
    downmix_mode: str = "off",
    channels: int = 2,
    dc_block: bool = False,
    phase_invert: bool = False,
    channel_map: str = "default",
    deemphasis: bool = False,
) -> Optional[str]:
    """Build FFmpeg -af filter chain for DSD->PCM DSP, ultrasonic LPF, de-emphasis, BS.775 downmix, gain, and limiter."""
    filters: List[str] = []
    if dc_block:
        filters.append("highpass=f=4:p=1")
    if pcm_lpf_hz and pcm_lpf_hz > 0:
        # Cascaded 2-pole Butterworth low-pass (24 dB/oct) applied at 352.8 kHz prior to resampling
        hz = int(pcm_lpf_hz)
        filters.append(f"lowpass=f={hz}:p=2")
        filters.append(f"lowpass=f={hz}:p=2")
    if deemphasis:
        filters.append(deemphasis_ffmpeg_filter(352800.0))

    cmap = (channel_map or "default").strip().lower()
    if cmap == "swap_lr" and channels >= 2:
        if channels == 2:
            filters.append("pan=stereo|c0=c1|c1=c0")
        else:
            swaps = ["c0=c1", "c1=c0"] + [f"c{i}=c{i}" for i in range(2, channels)]
            filters.append(f"pan={channels}c|" + "|".join(swaps))
    elif cmap in ("itu_to_smpte", "smpte_to_itu") and channels == 6:
        filters.append("pan=6c|c0=c0|c1=c1|c2=c4|c3=c5|c4=c2|c5=c3")

    dm = (downmix_mode or "off").strip().lower()
    if dm in ("bs775", "stereo", "itu") and channels > 2:
        if channels >= 6:
            filters.append("pan=stereo|c0=0.5000*c0+0.353553*c2+0.353553*c4|c1=0.5000*c1+0.353553*c2+0.353553*c5")
        elif channels == 5:
            filters.append("pan=stereo|c0=0.5000*c0+0.353553*c2+0.353553*c3|c1=0.5000*c1+0.353553*c2+0.353553*c4")
        elif channels == 4:
            filters.append("pan=stereo|c0=0.5858*c0+0.4142*c2|c1=0.5858*c1+0.4142*c3")

    if phase_invert:
        filters.append("volume=-1")
    if pcm_gain_db and abs(pcm_gain_db) > 1e-6:
        filters.append(f"volume={pcm_gain_db:g}dB")
    lim = (limiter_mode or "off").lower()
    if lim == "limiter":
        # -0.1 dBFS ceiling (10^(-0.1/20) = 0.98855), level=0 disables automatic input pre-gain
        filters.append("alimiter=limit=0.98855:attack=1.5:release=50:level=0:asc=1")
    elif lim == "soft_clip":
        filters.append("asoftclip=type=tanh:threshold=0.80:output=0.98855")
    return ",".join(filters) if filters else None


def _append_id3_to_dsf(dsf_path: str, id3_bytes: bytes) -> None:
    if not id3_bytes:
        return
    with open(dsf_path, "r+b") as f:
        hdr = f.read(28)
        if hdr[:4] != b"DSD ":
            return
        _dsd_sz, file_sz, meta_off = struct.unpack("<QQQ", hdr[4:28])
        end_pos = meta_off if meta_off > 0 else file_sz
        f.seek(end_pos)
        f.truncate(end_pos)
        f.write(id3_bytes)
        new_file_sz = end_pos + len(id3_bytes)
        f.seek(0)
        f.write(struct.pack("<4sQQQ", b"DSD ", 28, new_file_sz, end_pos))


def _write_dsf_from_interleaved_frames(frames: List[bytes], channels: int, sample_rate: int, out_path: str, id3_bytes: bytes) -> None:
    raw = b"".join(frames)
    ch_bufs = [raw[c::channels].translate(_BIT_REV) for c in range(channels)]
    min_bytes = min(len(b) for b in ch_bufs)
    sample_count = min_bytes * 8
    padded = ((min_bytes + _DSF_BLOCK - 1) // _DSF_BLOCK) * _DSF_BLOCK
    ch_padded = [b[:min_bytes].ljust(padded, b"\x69") for b in ch_bufs]

    payload = bytearray()
    for off in range(0, padded, _DSF_BLOCK):
        for c in range(channels):
            payload.extend(ch_padded[c][off : off + _DSF_BLOCK])

    data_size = 12 + len(payload)
    meta_off = 28 + 52 + data_size if id3_bytes else 0
    file_sz = 28 + 52 + data_size + len(id3_bytes)
    ch_type = _DSF_CH_TYPE.get(channels, channels)

    dsd_ck = struct.pack("<4sQQQ", b"DSD ", 28, file_sz, meta_off)
    fmt_ck = struct.pack("<4sQIIIIIIQII", b"fmt ", 52, 1, 0, ch_type, channels, sample_rate, 1, sample_count, _DSF_BLOCK, 0)
    data_hdr = struct.pack("<4sQ", b"data", data_size)

    with open(out_path, "wb") as f:
        f.write(dsd_ck + fmt_ck + data_hdr + payload + id3_bytes)


def _write_dff(frames: List[bytes], channels: int, sample_rate: int, out_path: str, is_dst: bool, title: str = "", artist: str = "") -> None:
    def _ck(cid: bytes, payload: bytes) -> bytes:
        pad = b"\x00" if (len(payload) % 2 == 1) else b""
        return cid + struct.pack(">Q", len(payload)) + payload + pad

    fver = _ck(b"FVER", struct.pack(">I", 0x01050000))
    fs_ck = _ck(b"FS  ", struct.pack(">I", sample_rate))
    ch_ids = _DFF_CH_IDS.get(channels, [b"SLFT", b"SRGT"][:channels])
    chnl_ck = _ck(b"CHNL", struct.pack(">H", channels) + b"".join(ch_ids))
    cmpr_payload = (b"DST " + b"\x03DST") if is_dst else (b"DSD " + b"\x0enot compressed")
    cmpr_ck = _ck(b"CMPR", cmpr_payload)
    prop = _ck(b"PROP", b"SND " + fs_ck + chnl_ck + cmpr_ck)

    if is_dst:
        frte = _ck(b"FRTE", struct.pack(">IH", len(frames), 75))
        dstf_all = b"".join(_ck(b"DSTF", fr) for fr in frames)
        audio_ck = _ck(b"DST ", frte + dstf_all)
    else:
        audio_ck = _ck(b"DSD ", b"".join(frames))

    diin_sub = b""
    if artist:
        ab = artist.encode("latin-1", errors="replace")
        diin_sub += _ck(b"DIAR", struct.pack(">I", len(ab)) + ab)
    if title:
        tb = title.encode("latin-1", errors="replace")
        diin_sub += _ck(b"DITI", struct.pack(">I", len(tb)) + tb)
    diin = _ck(b"DIIN", diin_sub) if diin_sub else b""

    body = b"DSD " + fver + prop + audio_ck + diin
    with open(out_path, "wb") as f:
        f.write(b"FRM8" + struct.pack(">Q", len(body)) + body)


def _produce_dsf_from_frames(
    frames: List[bytes],
    is_dst: bool,
    channels: int,
    sample_rate: int,
    target_dsf: str,
    id3: bytes,
) -> None:
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    if not is_dst:
        _write_dsf_from_interleaved_frames(frames, channels, sample_rate, target_dsf, id3)
    else:
        cladst = _find_cladst()
        with tempfile.TemporaryDirectory(prefix="sacd_ext_") as tmp:
            tmp_dst_dff = os.path.join(tmp, "dst.dff")
            _write_dff(frames, channels, sample_rate, tmp_dst_dff, is_dst=True)
            res = subprocess.run(
                [cladst, "-d", "-f", tmp_dst_dff, target_dsf],
                capture_output=True,
                text=True,
                creationflags=creation_flags,
            )
            if res.returncode != 0 or not os.path.isfile(target_dsf):
                raise RuntimeError(f"DST decode failed: {(res.stderr or res.stdout).strip()}")
        _append_id3_to_dsf(target_dsf, id3)


def _stream_iso_track_to_dsf(
    disc: SacdDiscInfo,
    area: SacdAreaInfo,
    track: SacdTrackInfo,
    target_dsf: str,
    id3: bytes = b"",
    workers: int = 1,
) -> Tuple[int, bool]:
    """
    Stream one SACD ISO track (Plain DSD or DST) directly to a DSF file with bounded RAM.
    For DST tracks, decodes in 1,024-frame (~13.65 s) chunks (optionally parallelized).
    Returns `(frame_count, src_is_dst)`.
    """
    from sacd_studio.core.dsd_reader import StreamingDsfWriter, iter_dsf_planar_chunks

    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    ch = area.channels
    frame_iter = _iter_raw_frames(disc, track.start_lsn, track.length_lsn)
    first_item = next(frame_iter, None)
    if first_item is None:
        return 0, False
    first_frame, is_dst = first_item

    def _all_frames():
        yield first_frame
        for fb, _fd in frame_iter:
            yield fb

    frame_count = 0
    if not is_dst:
        with StreamingDsfWriter(target_dsf, ch, area.sample_rate) as dw:
            for fbytes in _all_frames():
                usable = (len(fbytes) // ch) * ch
                if usable > 0:
                    dw.write_planar([fbytes[c:usable:ch] for c in range(ch)])
                frame_count += 1
        _append_id3_to_dsf(target_dsf, id3)
        return frame_count, False

    cladst = _find_cladst()
    chunk_frames = 1024  # ~13.65 s per bounded DST decode chunk
    max_win = max(1, min(8, int(workers) if workers else 1))
    frame_bytes_per_ch = 4704

    def _decode_batch(td: str, seq_i: int, batch_frames: List[bytes]) -> Tuple[str, int]:
        tmp_dff = os.path.join(td, f"d_{seq_i}.dff")
        tmp_dsf = os.path.join(td, f"d_{seq_i}.dsf")
        try:
            _write_dff(batch_frames, ch, area.sample_rate, tmp_dff, is_dst=True)
            res = subprocess.run(
                [cladst, "-d", "-f", tmp_dff, tmp_dsf],
                capture_output=True,
                text=True,
                creationflags=creation_flags,
            )
            try:
                os.remove(tmp_dff)
            except OSError:
                pass
            if res.returncode != 0 or not os.path.isfile(tmp_dsf):
                raise RuntimeError(f"DST decode failed: {(res.stderr or res.stdout).strip()}")
            return tmp_dsf, len(batch_frames) * frame_bytes_per_ch
        except Exception:
            for p in (tmp_dff, tmp_dsf):
                if os.path.exists(p):
                    try:
                        os.remove(p)
                    except OSError:
                        pass
            raise

    def _drain_dsf(dw: StreamingDsfWriter, chunk_dsf: str, expected_per_ch: int) -> None:
        try:
            written = 0
            for ch_chunk in iter_dsf_planar_chunks(chunk_dsf):
                if not ch_chunk:
                    continue
                rem = expected_per_ch - written
                if rem <= 0:
                    break
                take = min(len(ch_chunk[0]), rem)
                if take > 0:
                    dw.write_planar([c[:take] for c in ch_chunk])
                    written += take
        finally:
            if os.path.exists(chunk_dsf):
                try:
                    os.remove(chunk_dsf)
                except OSError:
                    pass

    with tempfile.TemporaryDirectory(prefix="sacd_stdec_") as td, StreamingDsfWriter(target_dsf, ch, area.sample_rate) as dw:
        batch: List[bytes] = []
        seq = 0
        if max_win <= 1:
            for fbytes in _all_frames():
                batch.append(fbytes)
                frame_count += 1
                if len(batch) >= chunk_frames:
                    c_dsf, exp_b = _decode_batch(td, seq, batch)
                    seq += 1
                    batch.clear()
                    _drain_dsf(dw, c_dsf, exp_b)
            if batch:
                c_dsf, exp_b = _decode_batch(td, seq, batch)
                batch.clear()
                _drain_dsf(dw, c_dsf, exp_b)
        else:
            in_flight: List[object] = []
            with ThreadPoolExecutor(max_workers=max_win) as pool:
                try:
                    for fbytes in _all_frames():
                        batch.append(fbytes)
                        frame_count += 1
                        if len(batch) >= chunk_frames:
                            in_flight.append(pool.submit(_decode_batch, td, seq, list(batch)))
                            seq += 1
                            batch.clear()
                            while len(in_flight) >= max_win:
                                fut = in_flight.pop(0)
                                c_dsf, exp_b = fut.result()  # type: ignore[union-attr]
                                _drain_dsf(dw, c_dsf, exp_b)
                    if batch:
                        in_flight.append(pool.submit(_decode_batch, td, seq, list(batch)))
                        batch.clear()
                    while in_flight:
                        fut = in_flight.pop(0)
                        c_dsf, exp_b = fut.result()  # type: ignore[union-attr]
                        _drain_dsf(dw, c_dsf, exp_b)
                finally:
                    for fut in in_flight:
                        try:
                            if fut.done() and not fut.exception():  # type: ignore[union-attr]
                                c_dsf, _ = fut.result()  # type: ignore[union-attr]
                                if os.path.exists(c_dsf):
                                    os.remove(c_dsf)
                        except Exception:
                            pass

    _append_id3_to_dsf(target_dsf, id3)
    return frame_count, True


def scan_sacd_track_loudness(
    disc: SacdDiscInfo,
    area: SacdAreaInfo,
    track: SacdTrackInfo,
    pcm_lpf_hz: Optional[int] = 30000,
    downmix_mode: str = "off",
    dc_block: bool = False,
    phase_invert: bool = False,
    channel_map: str = "default",
    deemphasis: bool = False,
    include_dr: bool = True,
) -> LoudnessInfo:
    """Stream one SACD track to a temporary DSF and scan LUFS + True Peak + DR14 via FFmpeg."""
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise FileNotFoundError("ffmpeg not found (required for loudness / true-peak scanning).")
    af_prefix = _build_pcm_af_filter(
        0.0,
        pcm_lpf_hz,
        "off",
        downmix_mode=downmix_mode,
        channels=area.channels,
        dc_block=dc_block,
        phase_invert=phase_invert,
        channel_map=channel_map,
        deemphasis=deemphasis,
    )
    with tempfile.TemporaryDirectory(prefix="sacd_lufs_") as tmp:
        tmp_dsf = os.path.join(tmp, "scan.dsf")
        fcnt, _is_dst = _stream_iso_track_to_dsf(disc, area, track, tmp_dsf, b"", workers=1)
        if fcnt == 0:
            raise ValueError(f"No audio frames found for track {track.index} ({track.title}).")
        return scan_audio_loudness(tmp_dsf, af_prefix=af_prefix, ffmpeg_path=ffmpeg, include_dr=include_dr)


def scan_sacd_area_loudness(
    disc: SacdDiscInfo,
    area: SacdAreaInfo,
    tracks: List[SacdTrackInfo],
    pcm_lpf_hz: Optional[int] = 30000,
    progress_cb=None,
    cancel_event=None,
    downmix_mode: str = "off",
    dc_block: bool = False,
    phase_invert: bool = False,
    channel_map: str = "default",
    workers: int = 0,
    deemphasis: bool = False,
    include_dr: bool = True,
) -> Tuple[List[LoudnessInfo], float, float]:
    """Scan LUFS / True Peak / DR14 across multiple tracks (multi-core) and compute Album ReplayGain."""
    total = len(tracks)
    eff_workers = 1 if workers == 1 else get_parallel_workers(workers)

    def _scan_one(item: Tuple[int, SacdTrackInfo]) -> LoudnessInfo:
        _idx, trk = item
        if cancel_event is not None and cancel_event.is_set():
            raise ExtractCancelledError("Loudness scan cancelled by user.")
        return scan_sacd_track_loudness(
            disc,
            area,
            trk,
            pcm_lpf_hz=pcm_lpf_hz,
            downmix_mode=downmix_mode,
            dc_block=dc_block,
            phase_invert=phase_invert,
            channel_map=channel_map,
            deemphasis=deemphasis,
            include_dr=include_dr,
        )

    if eff_workers > 1 and total > 1:
        if progress_cb:
            progress_cb(0, total, f"Scanning LUFS / Peak / DR for {total} track(s) ({eff_workers} workers)...")
        with ThreadPoolExecutor(max_workers=min(eff_workers, total)) as pool:
            results = list(pool.map(_scan_one, enumerate(tracks)))
    else:
        results = []
        for idx, trk in enumerate(tracks):
            if cancel_event is not None and cancel_event.is_set():
                raise ExtractCancelledError("Loudness scan cancelled by user.")
            if progress_cb:
                progress_cb(idx, total, f"Scanning LUFS / Peak / DR {idx + 1}/{total}: {trk.title}")
            results.append(_scan_one((idx, trk)))

    alb_gain, alb_peak = compute_album_replaygain(results)
    if progress_cb:
        progress_cb(total, total, f"Loudness scan complete (Album RG: {alb_gain:+.2f} dB, Peak: {alb_peak:.4f}).")
    return results, alb_gain, alb_peak


def extract_sacd_track(
    disc: SacdDiscInfo,
    area: SacdAreaInfo,
    track: SacdTrackInfo,
    output_dir: str,
    fmt: str = "dsf",
    pcm_rate: int = 88200,
    cover_path: Optional[str] = None,
    pcm_gain_db: float = 0.0,
    pcm_lpf_hz: Optional[int] = None,
    limiter_mode: str = "off",
    filename_template: Optional[str] = None,
    embed_cue: bool = False,
    downmix_mode: str = "off",
    dc_block: bool = False,
    phase_invert: bool = False,
    channel_map: str = "default",
    target_lufs: Optional[float] = None,
    lufs_mode: str = "album",
    deemphasis: bool = False,
) -> str:
    """
    Extract a single track from an SACD ISO.
    fmt: 'dsf', 'dff', 'wv', 'flac', 'wav', 'wav32f', 'dxd', 'alac', or 'aiff'
    limiter_mode: 'off', 'limiter' (-0.1 dBFS ceiling), 'soft_clip' (tanh -0.1 dB), or 'auto_safe'
    Returns the output file path.
    """
    fmt = fmt.lower()
    out_path = format_track_output_path(
        output_dir, filename_template or DEFAULT_FILENAME_TEMPLATE, disc, area, track, fmt
    )
    os.makedirs(os.path.dirname(out_path), exist_ok=True)

    # Peek first frame to confirm track has audio and detect DST vs Plain DSD
    first_probe = next(_iter_raw_frames(disc, track.start_lsn, track.length_lsn), None)
    if first_probe is None:
        raise ValueError(f"No audio frames found for track {track.index} ({track.title}).")
    _first_f, is_dst = first_probe

    resolved_cover = cover_path if (cover_path and os.path.isfile(cover_path)) else find_cover_art_near(disc.iso_path)
    id3 = _build_id3v2(
        title=track.title,
        artist=track.performer or disc.album_artist,
        album=disc.album_title,
        composer=track.composer,
        year=disc.year,
        track_num=track.index,
        total_tracks=len(area.tracks),
        cover_path=resolved_cover,
        songwriter=track.songwriter,
        arranger=track.arranger,
        isrc=track.isrc,
    )

    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    if fmt == "dsf":
        _stream_iso_track_to_dsf(disc, area, track, out_path, id3, workers=0)
    elif fmt == "dff":
        if not is_dst:
            frames, _ = _extract_raw_frames(disc, track.start_lsn, track.length_lsn)
            _write_dff(frames, area.channels, area.sample_rate, out_path, is_dst=False, title=track.title, artist=track.performer)
        else:
            cladst = _find_cladst()
            frames, _ = _extract_raw_frames(disc, track.start_lsn, track.length_lsn)
            with tempfile.TemporaryDirectory(prefix="sacd_ext_") as tmp:
                tmp_dst_dff = os.path.join(tmp, "dst.dff")
                _write_dff(frames, area.channels, area.sample_rate, tmp_dst_dff, is_dst=True)
                res = subprocess.run(
                    [cladst, "-d", "-f", tmp_dst_dff, out_path],
                    capture_output=True,
                    text=True,
                    creationflags=creation_flags,
                )
                if res.returncode != 0 or not os.path.isfile(out_path):
                    raise RuntimeError(f"DST decode to DFF failed: {(res.stderr or res.stdout).strip()}")
    elif fmt == "wv":
        wavpack = find_wavpack()
        if not wavpack:
            raise FileNotFoundError("wavpack not found (required for WavPack .wv output).")
        with tempfile.TemporaryDirectory(prefix="sacd_wv_out_") as tmp:
            tmp_dsf = os.path.join(tmp, "track.dsf")
            _stream_iso_track_to_dsf(disc, area, track, tmp_dsf, id3, workers=0)
            wv_tags = [
                "-w", f"Title={track.title}",
                "-w", f"Artist={track.performer or disc.album_artist}",
                "-w", f"Album={disc.album_title}",
                "-w", f"Track={track.index}/{len(area.tracks)}",
            ]
            if disc.year:
                wv_tags += ["-w", f"Year={disc.year}"]
            if track.composer:
                wv_tags += ["-w", f"Composer={track.composer}"]
            if track.songwriter:
                wv_tags += ["-w", f"Songwriter={track.songwriter}"]
            if track.arranger:
                wv_tags += ["-w", f"Arranger={track.arranger}"]
            if track.isrc:
                wv_tags += ["-w", f"ISRC={track.isrc}"]
            res = subprocess.run(
                [wavpack, "-y", "-q"] + wv_tags + [tmp_dsf, "-o", out_path],
                capture_output=True,
                text=True,
                creationflags=creation_flags,
            )
            if res.returncode != 0 or not os.path.isfile(out_path):
                raise RuntimeError(f"WavPack encoding failed: {(res.stderr or res.stdout).strip()}")
    elif fmt in _PCM_FMTS:
        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            raise FileNotFoundError("ffmpeg not found (required for PCM output).")
        with tempfile.TemporaryDirectory(prefix="sacd_pcm_") as tmp:
            tmp_dsf = os.path.join(tmp, "track.dsf")
            _stream_iso_track_to_dsf(disc, area, track, tmp_dsf, id3, workers=0)

            eff_gain_db = pcm_gain_db
            lim_mode = (limiter_mode or "off").lower()
            if target_lufs is not None:
                lufs_prefix = _build_pcm_af_filter(
                    0.0,
                    pcm_lpf_hz,
                    "off",
                    downmix_mode=downmix_mode,
                    channels=area.channels,
                    dc_block=dc_block,
                    phase_invert=phase_invert,
                    channel_map=channel_map,
                    deemphasis=deemphasis,
                )
                li = scan_audio_loudness(tmp_dsf, af_prefix=lufs_prefix, ffmpeg_path=ffmpeg, include_dr=False)
                eff_gain_db = compute_target_lufs_gain_db(li.integrated_lufs, float(target_lufs))
                if lim_mode == "auto_safe" and eff_gain_db > 0:
                    safe_headroom = max(0.0, round(-0.1 - li.true_peak_dbfs, 2))
                    eff_gain_db = min(eff_gain_db, safe_headroom)
                    lim_mode = "off"
            elif lim_mode == "auto_safe" and eff_gain_db > 0:
                lpf_prefix = _build_pcm_af_filter(
                    0.0,
                    pcm_lpf_hz,
                    "off",
                    downmix_mode=downmix_mode,
                    channels=area.channels,
                    dc_block=dc_block,
                    phase_invert=phase_invert,
                    channel_map=channel_map,
                    deemphasis=deemphasis,
                )
                li = scan_audio_loudness(tmp_dsf, af_prefix=lpf_prefix, ffmpeg_path=ffmpeg, include_dr=False)
                safe_headroom = max(0.0, round(-0.1 - li.true_peak_dbfs, 2))
                eff_gain_db = min(eff_gain_db, safe_headroom)
                lim_mode = "off"

            codec_args, eff_rate = _pcm_codec_args(fmt, pcm_rate)
            meta_args = [
                "-metadata", f"title={track.title}",
                "-metadata", f"artist={track.performer or disc.album_artist}",
                "-metadata", f"album={disc.album_title}",
                "-metadata", f"track={track.index}/{len(area.tracks)}",
            ]
            if disc.year:
                meta_args += ["-metadata", f"date={disc.year}"]
            if disc.genre:
                meta_args += ["-metadata", f"genre={disc.genre}"]
            if track.composer:
                meta_args += ["-metadata", f"composer={track.composer}"]
            if track.songwriter:
                meta_args += ["-metadata", f"songwriter={track.songwriter}"]
            if track.arranger:
                meta_args += ["-metadata", f"arranger={track.arranger}"]
            if track.isrc:
                meta_args += ["-metadata", f"isrc={track.isrc}"]

            cmd = [ffmpeg, "-y", "-v", "error", "-i", tmp_dsf]
            if fmt in ("flac", "alac") and resolved_cover:
                eff_cov = resolved_cover
                try:
                    from sacd_studio.core.artwork import prepare_cover_for_iso_dir
                    opt_c = prepare_cover_for_iso_dir(resolved_cover, tmp, max_dim=1400)
                    if opt_c:
                        eff_cov = opt_c
                except Exception:
                    pass
                cmd += ["-i", eff_cov, "-map", "0:a", "-map", "1:v", "-c:v", "copy", "-disposition:v", "attached_pic"]
            af_chain = _build_pcm_af_filter(
                pcm_gain_db=eff_gain_db,
                pcm_lpf_hz=pcm_lpf_hz,
                limiter_mode=lim_mode,
                downmix_mode=downmix_mode,
                channels=area.channels,
                dc_block=dc_block,
                phase_invert=phase_invert,
                channel_map=channel_map,
                deemphasis=deemphasis,
            )
            if af_chain:
                cmd += ["-af", af_chain]
            cmd += ["-ar", str(eff_rate)] + codec_args + meta_args + [out_path]
            res = subprocess.run(cmd, capture_output=True, text=True, creationflags=creation_flags)
            if res.returncode != 0 or not os.path.isfile(out_path):
                raise RuntimeError(f"FFmpeg PCM conversion failed: {(res.stderr or res.stdout).strip()}")

            if fmt == "flac" and embed_cue:
                sr, _ch, _bps, total_samples = read_flac_streaminfo(out_path)
                pregap_samp = int(round((track.pregap_sec or 0.0) * sr))
                cue_txt = format_single_file_cue_text(
                    audio_filename=os.path.basename(out_path),
                    album_title=disc.album_title,
                    album_artist=disc.album_artist,
                    year=disc.year,
                    tracks=[{
                        "index": track.index,
                        "title": track.title,
                        "performer": track.performer or disc.album_artist,
                        "isrc": track.isrc,
                        "songwriter": track.songwriter,
                        "start_sec": track.pregap_sec or 0.0,
                        "pregap_sec": track.pregap_sec or 0.0,
                    }],
                    genre=disc.genre,
                    catalog=disc.catalog,
                )
                cs_blk = build_flac_cuesheet_block(
                    disc.catalog, sr, total_samples,
                    [{"number": track.index, "offset_samples": 0, "isrc": track.isrc, "pregap_samples": pregap_samp}],
                )
                update_flac_metadata(out_path, extra_vorbis_tags={"CUESHEET": cue_txt}, cuesheet_block=cs_blk)
    else:
        raise ValueError(f"Unsupported output format: {fmt}")

    return out_path


class ExtractCancelledError(Exception):
    pass


def _extract_single_file_album(
    disc: SacdDiscInfo,
    area: SacdAreaInfo,
    tracks: List[SacdTrackInfo],
    output_dir: str,
    fmt: str,
    pcm_rate: int,
    generate_cue: bool,
    progress_cb,
    cancel_event,
    resolved_cover: Optional[str],
    pcm_gain_db: float,
    pcm_lpf_hz: Optional[int],
    limiter_mode: str,
    write_replaygain: bool,
    embed_cue: bool,
    downmix_mode: str = "off",
    dc_block: bool = False,
    phase_invert: bool = False,
    channel_map: str = "default",
    target_lufs: Optional[float] = None,
    lufs_mode: str = "album",
    deemphasis: bool = False,
) -> List[str]:
    os.makedirs(output_dir, exist_ok=True)
    album_stem = _safe_filename(disc.album_title or "SACD Album")
    out_ext = _format_extension(fmt)
    out_path = os.path.join(output_dir, f"{album_stem}.{out_ext}")
    total = len(tracks) + 1

    all_frames: List[bytes] = []
    cue_specs: List[dict] = []
    cum_frames = 0
    is_dst = area.is_dst

    for idx, trk in enumerate(tracks):
        if cancel_event is not None and cancel_event.is_set():
            raise ExtractCancelledError("Extraction cancelled by user.")
        if progress_cb:
            progress_cb(idx, total, f"Reading track {idx + 1}/{len(tracks)} for gapless album: {trk.title}")
        frames, trk_dst = _extract_raw_frames(disc, trk.start_lsn, trk.length_lsn)
        if not frames:
            raise ValueError(f"No audio frames found for track {trk.index} ({trk.title}).")
        is_dst = trk_dst
        pregap_frames = int(round((trk.pregap_sec or 0.0) * 75.0))
        if pregap_frames >= len(frames):
            pregap_frames = 0
        cue_specs.append({
            "index": trk.index,
            "title": trk.title,
            "performer": trk.performer or disc.album_artist,
            "isrc": trk.isrc,
            "songwriter": trk.songwriter,
            "index00_frames": cum_frames,
            "start_sec": (cum_frames + pregap_frames) / 75.0,
            "pregap_sec": pregap_frames / 75.0,
        })
        all_frames.extend(frames)
        cum_frames += len(frames)

    if cancel_event is not None and cancel_event.is_set():
        raise ExtractCancelledError("Extraction cancelled by user.")
    if progress_cb:
        progress_cb(len(tracks), total, f"Writing gapless album .{out_ext}: {os.path.basename(out_path)}")

    id3 = _build_id3v2(
        title=disc.album_title,
        artist=disc.album_artist,
        album=disc.album_title,
        composer="",
        year=disc.year,
        track_num=1,
        total_tracks=1,
        cover_path=resolved_cover,
    )
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)

    wv_loudness = None
    if fmt == "dsf":
        _produce_dsf_from_frames(all_frames, is_dst, area.channels, area.sample_rate, out_path, id3)
    elif fmt == "dff":
        if not is_dst:
            _write_dff(all_frames, area.channels, area.sample_rate, out_path, is_dst=False, title=disc.album_title, artist=disc.album_artist)
        else:
            cladst = _find_cladst()
            with tempfile.TemporaryDirectory(prefix="sacd_ext_alb_") as tmp:
                tmp_dst = os.path.join(tmp, "dst.dff")
                _write_dff(all_frames, area.channels, area.sample_rate, tmp_dst, is_dst=True)
                res = subprocess.run([cladst, "-d", "-f", tmp_dst, out_path], capture_output=True, text=True, creationflags=creation_flags)
                if res.returncode != 0 or not os.path.isfile(out_path):
                    raise RuntimeError(f"DST decode to DFF failed: {(res.stderr or res.stdout).strip()}")
    elif fmt == "wv":
        wavpack = find_wavpack()
        if not wavpack:
            raise FileNotFoundError("wavpack not found (required for WavPack .wv output).")
        with tempfile.TemporaryDirectory(prefix="sacd_wv_alb_") as tmp:
            tmp_dsf = os.path.join(tmp, "album.dsf")
            _produce_dsf_from_frames(all_frames, is_dst, area.channels, area.sample_rate, tmp_dsf, id3)
            if write_replaygain:
                wv_loudness = scan_audio_loudness(tmp_dsf, af_prefix="lowpass=f=30000:p=2")
            wv_tags = ["-w", f"Title={disc.album_title}", "-w", f"Artist={disc.album_artist}", "-w", f"Album={disc.album_title}"]
            if disc.year:
                wv_tags += ["-w", f"Year={disc.year}"]
            res = subprocess.run([wavpack, "-y", "-q"] + wv_tags + [tmp_dsf, "-o", out_path], capture_output=True, text=True, creationflags=creation_flags)
            if res.returncode != 0 or not os.path.isfile(out_path):
                raise RuntimeError(f"WavPack encoding failed: {(res.stderr or res.stdout).strip()}")
    elif fmt in _PCM_FMTS:
        ffmpeg = find_ffmpeg()
        if not ffmpeg:
            raise FileNotFoundError("ffmpeg not found (required for PCM output).")
        with tempfile.TemporaryDirectory(prefix="sacd_pcm_alb_") as tmp:
            tmp_dsf = os.path.join(tmp, "album.dsf")
            _produce_dsf_from_frames(all_frames, is_dst, area.channels, area.sample_rate, tmp_dsf, id3)

            eff_gain = pcm_gain_db
            lim_mode = (limiter_mode or "off").lower()
            if target_lufs is not None:
                lufs_prefix = _build_pcm_af_filter(
                    0.0,
                    pcm_lpf_hz,
                    "off",
                    downmix_mode=downmix_mode,
                    channels=area.channels,
                    dc_block=dc_block,
                    phase_invert=phase_invert,
                    channel_map=channel_map,
                    deemphasis=deemphasis,
                )
                li = scan_audio_loudness(tmp_dsf, af_prefix=lufs_prefix, ffmpeg_path=ffmpeg, include_dr=False)
                eff_gain = compute_target_lufs_gain_db(li.integrated_lufs, float(target_lufs))
                if lim_mode == "auto_safe" and eff_gain > 0:
                    eff_gain = min(eff_gain, max(0.0, round(-0.1 - li.true_peak_dbfs, 2)))
                    lim_mode = "off"
            elif lim_mode == "auto_safe" and eff_gain > 0:
                lpf_prefix = _build_pcm_af_filter(
                    0.0,
                    pcm_lpf_hz,
                    "off",
                    downmix_mode=downmix_mode,
                    channels=area.channels,
                    dc_block=dc_block,
                    phase_invert=phase_invert,
                    channel_map=channel_map,
                    deemphasis=deemphasis,
                )
                li = scan_audio_loudness(tmp_dsf, af_prefix=lpf_prefix, ffmpeg_path=ffmpeg, include_dr=False)
                eff_gain = min(eff_gain, max(0.0, round(-0.1 - li.true_peak_dbfs, 2)))
                lim_mode = "off"

            codec_args, eff_rate = _pcm_codec_args(fmt, pcm_rate)
            meta_args = ["-metadata", f"title={disc.album_title}", "-metadata", f"artist={disc.album_artist}", "-metadata", f"album={disc.album_title}"]
            if disc.year:
                meta_args += ["-metadata", f"date={disc.year}"]
            if disc.genre:
                meta_args += ["-metadata", f"genre={disc.genre}"]

            cmd = [ffmpeg, "-y", "-v", "error", "-i", tmp_dsf]
            if fmt in ("flac", "alac") and resolved_cover:
                eff_cov = resolved_cover
                try:
                    from sacd_studio.core.artwork import prepare_cover_for_iso_dir
                    opt_c = prepare_cover_for_iso_dir(resolved_cover, tmp, max_dim=1400)
                    if opt_c:
                        eff_cov = opt_c
                except Exception:
                    pass
                cmd += ["-i", eff_cov, "-map", "0:a", "-map", "1:v", "-c:v", "copy", "-disposition:v", "attached_pic"]
            af_chain = _build_pcm_af_filter(
                pcm_gain_db=eff_gain,
                pcm_lpf_hz=pcm_lpf_hz,
                limiter_mode=lim_mode,
                downmix_mode=downmix_mode,
                channels=area.channels,
                dc_block=dc_block,
                phase_invert=phase_invert,
                channel_map=channel_map,
                deemphasis=deemphasis,
            )
            if af_chain:
                cmd += ["-af", af_chain]
            cmd += ["-ar", str(eff_rate)] + codec_args + meta_args + [out_path]
            res = subprocess.run(cmd, capture_output=True, text=True, creationflags=creation_flags)
            if res.returncode != 0 or not os.path.isfile(out_path):
                raise RuntimeError(f"FFmpeg PCM conversion failed: {(res.stderr or res.stdout).strip()}")
    else:
        raise ValueError(f"Unsupported output format: {fmt}")

    if resolved_cover:
        ext_img = os.path.splitext(resolved_cover)[1].lower()
        dst_cover = os.path.join(output_dir, f"Cover{ext_img}")
        if os.path.abspath(resolved_cover) != os.path.abspath(dst_cover):
            try:
                shutil.copy2(resolved_cover, dst_cover)
            except OSError:
                pass

    cue_text = format_single_file_cue_text(
        audio_filename=os.path.basename(out_path),
        album_title=disc.album_title,
        album_artist=disc.album_artist,
        year=disc.year,
        tracks=cue_specs,
        genre=disc.genre,
        catalog=disc.catalog,
    )
    if generate_cue:
        write_single_file_cue_sheet(
            os.path.join(output_dir, f"{album_stem}.cue"),
            audio_filename=os.path.basename(out_path),
            album_title=disc.album_title,
            album_artist=disc.album_artist,
            year=disc.year,
            tracks=cue_specs,
            genre=disc.genre,
            catalog=disc.catalog,
        )

    rg_tags: Dict[str, str] = {}
    if write_replaygain and fmt in ("flac", "wv"):
        li = wv_loudness if (fmt == "wv" and wv_loudness is not None) else scan_audio_loudness(out_path)
        g_str = format_rg_gain(li.replaygain_db)
        p_str = format_rg_peak(li.peak_linear)
        rg_tags = {
            "REPLAYGAIN_TRACK_GAIN": g_str,
            "REPLAYGAIN_TRACK_PEAK": p_str,
            "REPLAYGAIN_ALBUM_GAIN": g_str,
            "REPLAYGAIN_ALBUM_PEAK": p_str,
        }
        if li.dr_score > 0:
            rg_tags["DYNAMIC_RANGE"] = f"{li.dr_score:.1f}"

    if fmt == "flac":
        extra_vc = dict(rg_tags)
        cs_blk = None
        if embed_cue:
            sr, _ch, _bps, total_samples = read_flac_streaminfo(out_path)
            extra_vc["CUESHEET"] = cue_text
            blk_tracks = [
                {
                    "number": sp["index"],
                    "offset_samples": int(round((sp["index00_frames"] / 75.0) * sr)),
                    "isrc": sp["isrc"],
                    "pregap_samples": int(round(sp["pregap_sec"] * sr)),
                }
                for sp in cue_specs
            ]
            cs_blk = build_flac_cuesheet_block(disc.catalog, sr, total_samples, blk_tracks)
        if extra_vc or cs_blk is not None:
            update_flac_metadata(out_path, extra_vorbis_tags=extra_vc or None, cuesheet_block=cs_blk)
    elif fmt == "wv" and rg_tags:
        update_apev2_tags(out_path, rg_tags)

    if progress_cb:
        progress_cb(total, total, f"Extracted gapless album: {os.path.basename(out_path)}")
    return [out_path]


def extract_sacd_tracks(
    disc: SacdDiscInfo,
    area: SacdAreaInfo,
    tracks: List[SacdTrackInfo],
    output_dir: str,
    fmt: str = "dsf",
    pcm_rate: int = 88200,
    generate_cue: bool = False,
    progress_cb=None,
    cancel_event=None,
    cover_path: Optional[str] = None,
    pcm_gain_db: float = 0.0,
    pcm_lpf_hz: Optional[int] = None,
    limiter_mode: str = "off",
    filename_template: str = DEFAULT_FILENAME_TEMPLATE,
    write_replaygain: bool = False,
    embed_cue: bool = False,
    single_file_album: bool = False,
    downmix_mode: str = "off",
    dc_block: bool = False,
    phase_invert: bool = False,
    channel_map: str = "default",
    workers: int = 0,
    target_lufs: Optional[float] = None,
    lufs_mode: str = "album",
    deemphasis: bool = False,
    cd_dither: str = "tpdf",
) -> List[str]:
    """
    Extract multiple tracks with optional cover art embedding, dynamic naming templates,
    CUE sheet generation, PCM gain/LPF/limiter/soft-clipper, IEC 60908 de-emphasis,
    Target LUFS normalization, BS.775 downmix/DSP, DXD/wav32f/ALAC/AIFF/Red Book CD,
    ReplayGain + DR14 tagging, embedded FLAC CUE, single-file gapless album output, and multi-core parallelism.
    """
    os.makedirs(output_dir, exist_ok=True)
    fmt = fmt.lower()
    if fmt == "cd_redbook":
        from sacd_studio.core.cd_exporter import CdExportCancelledError, export_sacd_iso_to_redbook_cd

        a_idx = disc.areas.index(area) if area in disc.areas else 0
        t_indices = [t.index for t in tracks]
        cg = limiter_mode if (limiter_mode or "auto_safe") in ("auto_safe", "limiter", "soft_clip", "off") else "auto_safe"
        try:
            res = export_sacd_iso_to_redbook_cd(
                iso_path=disc.iso_path,
                output_dir=output_dir,
                area_index=a_idx,
                track_indices=t_indices,
                gain_db=float(pcm_gain_db),
                dither_mode=cd_dither,
                clip_guard=cg,
                generate_cue=generate_cue,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
            )
        except CdExportCancelledError as exc:
            raise ExtractCancelledError(str(exc)) from exc
        return list(res["wav_files"])  # type: ignore[arg-type]

    resolved_cover = cover_path if (cover_path and os.path.isfile(cover_path)) else find_cover_art_near(disc.iso_path)

    if single_file_album:
        return _extract_single_file_album(
            disc=disc,
            area=area,
            tracks=tracks,
            output_dir=output_dir,
            fmt=fmt,
            pcm_rate=pcm_rate,
            generate_cue=generate_cue,
            progress_cb=progress_cb,
            cancel_event=cancel_event,
            resolved_cover=resolved_cover,
            pcm_gain_db=pcm_gain_db,
            pcm_lpf_hz=pcm_lpf_hz,
            limiter_mode=limiter_mode,
            write_replaygain=write_replaygain,
            embed_cue=embed_cue,
            downmix_mode=downmix_mode,
            dc_block=dc_block,
            phase_invert=phase_invert,
            channel_map=channel_map,
            target_lufs=target_lufs,
            lufs_mode=lufs_mode,
            deemphasis=deemphasis,
        )

    out_files: List[str] = []
    cue_entries = []
    total = len(tracks)
    eff_workers = 1 if workers == 1 else get_parallel_workers(workers)

    eff_pcm_gain_db = pcm_gain_db
    eff_limiter_mode = limiter_mode
    eff_target_lufs = target_lufs
    if target_lufs is not None and fmt in _PCM_FMTS and (lufs_mode or "album").strip().lower() == "album" and tracks:
        stats, _ag, _ap = scan_sacd_area_loudness(
            disc,
            area,
            tracks,
            pcm_lpf_hz=pcm_lpf_hz,
            progress_cb=progress_cb,
            cancel_event=cancel_event,
            downmix_mode=downmix_mode,
            dc_block=dc_block,
            phase_invert=phase_invert,
            channel_map=channel_map,
            deemphasis=deemphasis,
            workers=eff_workers,
            include_dr=False,
        )
        alb_lufs = compute_album_lufs(stats)
        eff_pcm_gain_db = compute_target_lufs_gain_db(alb_lufs, float(target_lufs))
        if (limiter_mode or "off").lower() == "auto_safe" and eff_pcm_gain_db > 0:
            max_tp = max((s.true_peak_dbfs for s in stats), default=-120.0)
            eff_pcm_gain_db = min(eff_pcm_gain_db, max(0.0, round(-0.1 - max_tp, 2)))
            eff_limiter_mode = "off"
        eff_target_lufs = None

    def _extract_one(trk: SacdTrackInfo) -> str:
        if cancel_event is not None and cancel_event.is_set():
            raise ExtractCancelledError("Extraction cancelled by user.")
        return extract_sacd_track(
            disc,
            area,
            trk,
            output_dir,
            fmt=fmt,
            pcm_rate=pcm_rate,
            cover_path=resolved_cover,
            pcm_gain_db=eff_pcm_gain_db,
            pcm_lpf_hz=pcm_lpf_hz,
            limiter_mode=eff_limiter_mode,
            filename_template=filename_template,
            embed_cue=embed_cue,
            downmix_mode=downmix_mode,
            dc_block=dc_block,
            phase_invert=phase_invert,
            channel_map=channel_map,
            target_lufs=eff_target_lufs,
            lufs_mode=lufs_mode,
            deemphasis=deemphasis,
        )

    if eff_workers > 1 and total > 1:
        if progress_cb:
            progress_cb(0, total, f"Extracting {total} track(s) -> .{_format_extension(fmt)} ({eff_workers} workers)...")
        with ThreadPoolExecutor(max_workers=min(eff_workers, total)) as pool:
            out_files = list(pool.map(_extract_one, tracks))
    else:
        for idx, trk in enumerate(tracks):
            if cancel_event is not None and cancel_event.is_set():
                raise ExtractCancelledError("Extraction cancelled by user.")
            if progress_cb:
                progress_cb(idx, total, f"Extracting {idx + 1}/{total}: {trk.title} -> .{_format_extension(fmt)}")
            out_files.append(_extract_one(trk))

    for trk, out_p in zip(tracks, out_files):
        rel_cue_name = os.path.relpath(out_p, output_dir)
        cue_entries.append((
            rel_cue_name,
            trk.index,
            trk.title,
            trk.performer or disc.album_artist,
            trk.isrc,
            trk.songwriter,
            trk.pregap_sec,
        ))

    if write_replaygain and fmt in ("flac", "wv") and out_files:
        if progress_cb:
            progress_cb(total, total, f"Computing ReplayGain + DR14 tags for {len(out_files)} .{fmt} file(s)...")
        if fmt == "wv":
            stats, alb_gain, alb_peak = scan_sacd_area_loudness(disc, area, tracks, pcm_lpf_hz=30000, workers=eff_workers)
        else:
            if eff_workers > 1 and len(out_files) > 1:
                with ThreadPoolExecutor(max_workers=min(eff_workers, len(out_files))) as pool:
                    stats = list(pool.map(scan_audio_loudness, out_files))
            else:
                stats = [scan_audio_loudness(p) for p in out_files]
            alb_gain, alb_peak = compute_album_replaygain(stats)
        alb_g_str = format_rg_gain(alb_gain)
        alb_p_str = format_rg_peak(alb_peak)
        for p, li in zip(out_files, stats):
            tags = {
                "REPLAYGAIN_TRACK_GAIN": format_rg_gain(li.replaygain_db),
                "REPLAYGAIN_TRACK_PEAK": format_rg_peak(li.peak_linear),
                "REPLAYGAIN_ALBUM_GAIN": alb_g_str,
                "REPLAYGAIN_ALBUM_PEAK": alb_p_str,
            }
            if li.dr_score > 0:
                tags["DYNAMIC_RANGE"] = f"{li.dr_score:.1f}"
            if fmt == "flac":
                update_flac_metadata(p, extra_vorbis_tags=tags)
            else:
                update_apev2_tags(p, tags)

    parent_dirs = {os.path.dirname(p) for p in out_files}
    cue_dir = out_files[0] if False else (next(iter(parent_dirs)) if len(parent_dirs) == 1 else output_dir)

    if resolved_cover:
        ext_img = os.path.splitext(resolved_cover)[1].lower()
        dst_cover = os.path.join(cue_dir, f"Cover{ext_img}")
        if os.path.abspath(resolved_cover) != os.path.abspath(dst_cover):
            try:
                shutil.copy2(resolved_cover, dst_cover)
            except OSError:
                pass

    if generate_cue and cue_entries:
        cue_name = f"{_safe_filename(disc.album_title)}.cue"
        adjusted_entries = [
            (os.path.relpath(out_p, cue_dir),) + entry[1:]
            for out_p, entry in zip(out_files, cue_entries)
        ]
        write_cue_sheet(
            os.path.join(cue_dir, cue_name),
            album_title=disc.album_title,
            album_artist=disc.album_artist,
            year=disc.year,
            track_files=adjusted_entries,
            genre=disc.genre,
        )

    if progress_cb:
        progress_cb(total, total, f"Extracted {len(out_files)} track(s).")
    return out_files


# =============================================================================
# ISO INTEGRITY VERIFIER & INFO.TXT REPORT GENERATOR
# =============================================================================

@dataclass
class SacdVerifyTrackResult:
    index: int
    title: str
    sectors_checked: int
    frames_checked: int
    avg_bitrate_kbps: float
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    peak_bitrate_kbps: float = 0.0
    sha256: str = ""
    md5: str = ""


@dataclass
class SacdVerifyAreaResult:
    area_name: str
    is_dst: bool
    toc2_ok: bool
    sectors_checked: int
    frames_checked: int
    tracks: List[SacdVerifyTrackResult] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)


@dataclass
class SacdVerifyReport:
    iso_path: str
    passed: bool
    mtoc_copies_ok: bool
    sectors_checked: int
    frames_checked: int
    areas: List[SacdVerifyAreaResult] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    edc_sectors_checked: int = 0
    edc_errors: int = 0
    lint_warnings: List[str] = field(default_factory=list)


def compute_dsd_frames_fingerprint(
    frames: List[bytes],
    is_dst: bool,
    channels: int,
    sample_rate: int = 2822400,
) -> Dict[str, object]:
    """
    Compute canonical SHA-256 & MD5 over MSB-first byte-interleaved DSD audio payload.
    Yields bit-identical digests across SACD ISO <-> .dsf <-> .dff <-> .wv.
    """
    if not frames or channels <= 0:
        return {
            "sha256": hashlib.sha256(b"").hexdigest(),
            "md5": hashlib.md5(b"").hexdigest(),
            "channels": channels,
            "sample_rate": sample_rate,
            "audio_bytes": 0,
        }
    if not is_dst:
        raw = b"".join(frames)
        usable = (len(raw) // channels) * channels
        inter = raw[:usable]
        return {
            "sha256": hashlib.sha256(inter).hexdigest(),
            "md5": hashlib.md5(inter).hexdigest(),
            "channels": channels,
            "sample_rate": sample_rate,
            "audio_bytes": len(inter),
        }
    with tempfile.TemporaryDirectory(prefix="sacd_fp_") as tmp:
        tmp_dsf = os.path.join(tmp, "dec.dsf")
        _produce_dsf_from_frames(frames, True, channels, sample_rate, tmp_dsf, b"")
        return compute_file_dsd_fingerprint(tmp_dsf)


def compute_file_dsd_fingerprint(path: str) -> Dict[str, object]:
    """Compute canonical MSB-first interleaved DSD SHA-256 & MD5 for .dsf, .dff, .wv, or .iso (Area 1)."""
    ext = os.path.splitext(path)[1].lower()
    if ext == ".iso":
        disc = inspect_sacd_iso(path)
        if not disc.areas:
            raise ValueError(f"No audio areas found in '{os.path.basename(path)}'.")
        area = disc.areas[0]
        if not area.is_dst:
            ch = area.channels
            sha_h = hashlib.sha256()
            md5_h = hashlib.md5()
            audio_bytes = 0
            for trk in area.tracks:
                for fbytes, _t_dst in _iter_raw_frames(disc, trk.start_lsn, trk.length_lsn):
                    usable = (len(fbytes) // ch) * ch
                    if usable > 0:
                        sl = fbytes[:usable]
                        sha_h.update(sl)
                        md5_h.update(sl)
                        audio_bytes += usable
            return {
                "sha256": sha_h.hexdigest(),
                "md5": md5_h.hexdigest(),
                "channels": ch,
                "sample_rate": area.sample_rate,
                "audio_bytes": audio_bytes,
            }
        all_frames: List[bytes] = []
        is_dst = area.is_dst
        for trk in area.tracks:
            frs, t_dst = _extract_raw_frames(disc, trk.start_lsn, trk.length_lsn)
            is_dst = t_dst
            all_frames.extend(frs)
        return compute_dsd_frames_fingerprint(all_frames, is_dst, area.channels, area.sample_rate)

    from sacd_studio.core.dsd_reader import load_dsd_track

    trk = load_dsd_track(path)
    ch = trk.channels
    if not trk.channel_data:
        raw = b""
    else:
        min_len = min(len(c) for c in trk.channel_data)
        inter = bytearray(min_len * ch)
        for c in range(ch):
            inter[c::ch] = trk.channel_data[c][:min_len]
        raw = bytes(inter)
    return {
        "sha256": hashlib.sha256(raw).hexdigest(),
        "md5": hashlib.md5(raw).hexdigest(),
        "channels": ch,
        "sample_rate": trk.sample_rate,
        "audio_bytes": len(raw),
    }


def _verify_2064_edc(iso_path: str, total_sectors: int, cancel_event=None) -> Tuple[int, int]:
    """Validate DVD-ROM EDC CRC-32 across all 2,064-byte sectors using C DLL or Python fallback."""
    if total_sectors <= 0:
        return 0, 0
    dll = None
    try:
        from sacd_studio.dsp.sdm_native import load_sdm_library

        cand = load_sdm_library()
        if cand is not None and hasattr(cand, "dvd_edc_verify_buffer"):
            dll = cand
    except Exception:
        dll = None

    py_edc = None
    if dll is None:
        from sacd_studio.core.sacd_editor import _dvd_edc

        py_edc = _dvd_edc

    chunk_sectors = 1024
    checked = 0
    errors = 0
    with open(iso_path, "rb") as f:
        while checked < total_sectors:
            if cancel_event is not None and cancel_event.is_set():
                raise ExtractCancelledError("Verification cancelled by user.")
            want = min(chunk_sectors, total_sectors - checked)
            raw = bytearray(want * 2064)
            n_read = f.readinto(raw)
            n_sec = (n_read or 0) // 2064
            if n_sec <= 0:
                break
            if dll is not None:
                c_arr = (ctypes.c_uint8 * (n_sec * 2064)).from_buffer(raw)
                errors += int(dll.dvd_edc_verify_buffer(c_arr, n_sec))
            else:
                mv = memoryview(raw)
                for i in range(n_sec):
                    s = i * 2064
                    if bytes(mv[s + 2060 : s + 2064]) != py_edc(bytes(mv[s : s + 2060])):
                        errors += 1
            checked += n_sec
    return checked, errors


def verify_sacd_iso(
    disc: SacdDiscInfo,
    progress_cb=None,
    cancel_event=None,
    compute_fingerprints: bool = False,
) -> SacdVerifyReport:
    """
    Verify sector and frame integrity across all areas and tracks of an SACD ISO.
    Checks Master TOC backups, Area TOC backups, full 2,064B DVD-ROM EDC (C accelerated),
    sector bounds, packet framing, DST/DSD consistency, expected frame sizes/counts,
    Scarlet Book lint rules (ISRC syntax, DST peak bitrate, all-silence tracks),
    and optional canonical SHA-256/MD5 DSD fingerprints.
    """
    all_errors: List[str] = []
    all_warnings: List[str] = []
    lint_warnings: List[str] = []
    area_results: List[SacdVerifyAreaResult] = []
    total_sectors_checked = 0
    total_frames_checked = 0
    mtoc_copies_ok = True
    edc_sectors_checked = 0
    edc_errors = 0

    total_tracks = sum(len(a.tracks) for a in disc.areas) or 1
    done_tracks = 0

    if disc.sector_size == 2064 and disc.data_offset == 12:
        if progress_cb:
            progress_cb(0, total_tracks, f"Checking 2,064B DVD-ROM EDC across {disc.total_sectors:,} sectors...")
        edc_sectors_checked, edc_errors = _verify_2064_edc(disc.iso_path, disc.total_sectors, cancel_event=cancel_event)
        if edc_errors > 0:
            all_errors.append(
                f"DVD-ROM 2,064B sector EDC mismatch on {edc_errors:,} of {edc_sectors_checked:,} sector(s)."
            )

    with open(disc.iso_path, "rb") as f:
        # 1. Verify Master TOC primary and backup copies at LSN 510, 520, 530
        mtoc0 = _read_sectors(f, disc.sector_size, disc.data_offset, 510, 1)
        for backup_lsn in (520, 530):
            mb = _read_sectors(f, disc.sector_size, disc.data_offset, backup_lsn, 1)
            if mb != mtoc0:
                mtoc_copies_ok = False
                all_warnings.append(f"Master TOC backup at LSN {backup_lsn} differs from primary LSN 510.")

        # 2. Verify each area & track
        for area in disc.areas:
            a_errors: List[str] = []
            a_warnings: List[str] = []
            a_sec_checked = 0
            a_frm_checked = 0
            track_results: List[SacdVerifyTrackResult] = []

            toc1 = _read_sectors(f, disc.sector_size, disc.data_offset, area.toc_start_lsn, area.toc_sectors)
            toc2_ok = True
            if area.toc2_start_lsn:
                toc2 = _read_sectors(f, disc.sector_size, disc.data_offset, area.toc2_start_lsn, area.toc_sectors)
                if toc2 != toc1:
                    toc2_ok = False
                    a_warnings.append(f"{area.name}: Area TOC-2 (LSN {area.toc2_start_lsn}) differs from TOC-1.")

            expected_plain_frame_bytes = 4704 * area.channels

            for trk in area.tracks:
                if cancel_event is not None and cancel_event.is_set():
                    raise ExtractCancelledError("Verification cancelled by user.")
                if progress_cb:
                    progress_cb(done_tracks, total_tracks, f"Verifying {area.name} track {trk.index}/{len(area.tracks)}: {trk.title}")

                t_errors: List[str] = []
                t_warnings: List[str] = []
                t_sec = 0
                t_frames = 0
                max_frame_bytes = 0
                has_non_silence = False
                cur = bytearray()
                started = False
                sha_h = hashlib.sha256() if (compute_fingerprints and not area.is_dst) else None
                md5_h = hashlib.md5() if (compute_fingerprints and not area.is_dst) else None
                dst_frames_fp: List[bytes] = []

                if trk.isrc and not _ISRC_SYNTAX_RE.match(trk.isrc.strip().upper()):
                    lw = f"Invalid ISRC syntax '{trk.isrc}' (expected CCXXXYYNNNNN)."
                    t_warnings.append(lw)
                    lint_warnings.append(f"{area.name} Track {trk.index:02d} ({trk.title}): {lw}")

                if trk.length_lsn <= 0:
                    t_errors.append("Track has zero length_lsn in SACDTRL1.")
                elif trk.start_lsn + trk.length_lsn > disc.total_sectors:
                    t_errors.append(
                        f"Track LSN range ({trk.start_lsn}..{trk.start_lsn + trk.length_lsn - 1}) "
                        f"exceeds ISO total sectors ({disc.total_sectors})."
                    )

                def _finish_frame(buf: bytearray):
                    nonlocal t_frames, max_frame_bytes, has_non_silence
                    t_frames += 1
                    flen = len(buf)
                    if flen > max_frame_bytes:
                        max_frame_bytes = flen
                    if not area.is_dst:
                        if flen != expected_plain_frame_bytes and len(t_errors) < 5:
                            t_errors.append(
                                f"Frame #{t_frames} size {flen}B != expected {expected_plain_frame_bytes}B."
                            )
                        if not has_non_silence and len(buf.strip(b"\x69\x96")) > 0:
                            has_non_silence = True
                        if sha_h is not None and md5_h is not None:
                            usable = (flen // area.channels) * area.channels
                            b_slice = bytes(buf[:usable])
                            sha_h.update(b_slice)
                            md5_h.update(b_slice)
                    elif compute_fingerprints:
                        dst_frames_fp.append(bytes(buf))

                trk_len_safe = max(1, trk.length_lsn)
                for i, sec in enumerate(
                    _iter_sector_payloads(f, disc.sector_size, disc.data_offset, trk.start_lsn, trk.length_lsn)
                ):
                    if cancel_event is not None and (i & 255) == 0 and cancel_event.is_set():
                        raise ExtractCancelledError("Verification cancelled by user.")
                    if progress_cb and i > 0 and (i & 2047) == 0:
                        frac = min(0.99, i / trk_len_safe)
                        overall_pct = int(min(99, (done_tracks + frac) * 100.0 / total_tracks))
                        progress_cb(
                            done_tracks + frac,
                            total_tracks,
                            f"Verifying {area.name} track {trk.index}/{len(area.tracks)}: {trk.title} ({overall_pct}%)",
                        )
                    if len(sec) < 2048:
                        t_errors.append(f"Truncated sector at LSN {trk.start_lsn + i}.")
                        break
                    t_sec += 1
                    hdr = sec[0]
                    p_cnt = (hdr >> 5) & 7
                    f_cnt = (hdr >> 2) & 7
                    dst = bool(hdr & 1)

                    if dst != area.is_dst and len(t_errors) < 5:
                        t_errors.append(
                            f"LSN {trk.start_lsn + i}: DST flag mismatch (sector dst={int(dst)}, area dst={int(area.is_dst)})."
                        )

                    pos = 1
                    pkts = []
                    for _ in range(p_cnt):
                        w = struct.unpack(">H", sec[pos : pos + 2])[0]
                        pos += 2
                        pkts.append(((w >> 15) & 1, (w >> 11) & 7, w & 0x7FF))
                    pos += f_cnt * (4 if dst else 3)

                    for fstart, dtype, plen in pkts:
                        if pos + plen > 2048:
                            if len(t_errors) < 5:
                                t_errors.append(f"LSN {trk.start_lsn + i}: packet payload overflows 2048B sector.")
                            break
                        chunk = sec[pos : pos + plen]
                        pos += plen
                        if dtype != 2:
                            continue
                        if fstart:
                            if started and cur:
                                _finish_frame(cur)
                            cur = bytearray(chunk)
                            started = True
                        elif started:
                            cur.extend(chunk)

                if started and cur:
                    _finish_frame(cur)

                if t_frames == 0:
                    t_errors.append("No audio frames reassembled for track.")
                else:
                    if trk.duration_sec > 0:
                        expected_frames = int(round((trk.duration_sec + trk.pregap_sec) * 75.0))
                        if abs(t_frames - expected_frames) > 15:
                            t_warnings.append(
                                f"Frame count {t_frames} differs from TOC duration (~{expected_frames} frames)."
                            )
                    if not area.is_dst and not has_non_silence:
                        lw = "Track audio is 100% digital DSD silence."
                        t_warnings.append(lw)
                        lint_warnings.append(f"{area.name} Track {trk.index:02d} ({trk.title}): {lw}")

                peak_kbps = (max_frame_bytes * 8 * 75) / 1000.0 if max_frame_bytes > 0 else 0.0
                if area.is_dst and peak_kbps > 22600.0:
                    lw = f"Peak DST frame bitrate {peak_kbps:,.1f} kbps exceeds Scarlet Book 22,600 kbps ceiling."
                    t_warnings.append(lw)
                    lint_warnings.append(f"{area.name} Track {trk.index:02d} ({trk.title}): {lw}")

                fp_sha = ""
                fp_md5 = ""
                if compute_fingerprints:
                    if area.is_dst and dst_frames_fp:
                        fp = compute_dsd_frames_fingerprint(dst_frames_fp, True, area.channels, area.sample_rate)
                        fp_sha = str(fp["sha256"])
                        fp_md5 = str(fp["md5"])
                    elif sha_h is not None and md5_h is not None:
                        fp_sha = sha_h.hexdigest()
                        fp_md5 = md5_h.hexdigest()

                trk_kbps = (t_sec * 2048 * 8) / (trk.duration_sec * 1000.0) if trk.duration_sec > 0 else 0.0
                track_results.append(
                    SacdVerifyTrackResult(
                        index=trk.index,
                        title=trk.title,
                        sectors_checked=t_sec,
                        frames_checked=t_frames,
                        avg_bitrate_kbps=trk_kbps,
                        errors=t_errors,
                        warnings=t_warnings,
                        peak_bitrate_kbps=peak_kbps,
                        sha256=fp_sha,
                        md5=fp_md5,
                    )
                )
                a_sec_checked += t_sec
                a_frm_checked += t_frames
                for e in t_errors:
                    a_errors.append(f"{area.name} Track {trk.index:02d} ({trk.title}): {e}")
                for w in t_warnings:
                    a_warnings.append(f"{area.name} Track {trk.index:02d} ({trk.title}): {w}")
                done_tracks += 1

            total_sectors_checked += a_sec_checked
            total_frames_checked += a_frm_checked
            all_errors.extend(a_errors)
            all_warnings.extend(a_warnings)
            area_results.append(
                SacdVerifyAreaResult(
                    area_name=area.name,
                    is_dst=area.is_dst,
                    toc2_ok=toc2_ok,
                    sectors_checked=a_sec_checked,
                    frames_checked=a_frm_checked,
                    tracks=track_results,
                    errors=a_errors,
                    warnings=a_warnings,
                )
            )

    if progress_cb:
        progress_cb(total_tracks, total_tracks, "Verification complete.")

    return SacdVerifyReport(
        iso_path=disc.iso_path,
        passed=(len(all_errors) == 0),
        mtoc_copies_ok=mtoc_copies_ok,
        sectors_checked=total_sectors_checked,
        frames_checked=total_frames_checked,
        areas=area_results,
        errors=all_errors,
        warnings=all_warnings,
        edc_sectors_checked=edc_sectors_checked,
        edc_errors=edc_errors,
        lint_warnings=lint_warnings,
    )


def _fmt_dur_hms(seconds: float) -> str:
    total = int(round(seconds))
    m, s = divmod(total, 60)
    return f"{m:02d}:{s:02d}"


def format_iso_info_report(
    disc: SacdDiscInfo,
    verify_report: Optional[SacdVerifyReport] = None,
    loudness_results: Optional[Dict[Tuple[int, int], LoudnessInfo]] = None,
) -> str:
    """Generate a detailed archival info.txt report for an SACD ISO."""
    sz_mb = disc.file_size / (1024 * 1024) if disc.file_size else 0.0
    lines = [
        "================================================================================",
        "SACD Studio — SACD ISO Inspection Report",
        "================================================================================",
        f"File:                {os.path.basename(disc.iso_path)}",
        f"Path:                {disc.iso_path}",
        f"File Size:           {disc.file_size:,} bytes ({sz_mb:.2f} MB)",
        f"Scarlet Book Ver:    {disc.scarletbook_version}",
        f"Sector Layout:       {disc.sector_size} bytes/sector (payload offset +{disc.data_offset}B)",
        f"Total Sectors:       {disc.total_sectors:,}",
        "",
        "--- Disc Metadata ---",
        f"Album Title:         {disc.album_title}",
        f"Album Artist:        {disc.album_artist}",
        f"Catalog Number:      {disc.catalog or '—'}",
        f"Release Date:        {disc.year:04d}-{disc.month:02d}-{disc.day:02d}" if disc.year else "Release Date:        —",
        f"Genre:               {disc.genre or '—'}",
        f"Publisher:           {disc.publisher or '—'}",
        f"Copyright:           {disc.copyright_str or '—'}",
        f"Audio Areas:         {len(disc.areas)}",
    ]

    for a_idx, area in enumerate(disc.areas, start=1):
        codec = "DST (Lossless Compressed)" if area.is_dst else "Plain DSD64 (Uncompressed)"
        ff_str = {0: "Flexible / DST (0)", 2: "DSD 3-in-14 (2)"}.get(area.frame_format, str(area.frame_format))
        lines += [
            "",
            "================================================================================",
            f"Area {a_idx}: {area.name} ({'MULCHTOC' if area.is_multichannel else 'TWOCHTOC'})",
            "================================================================================",
            f"Channels:            {area.channels} ch @ {area.sample_rate:,} Hz (DSD64)",
            f"Encoding:            {codec}",
            f"Frame Format:        {ff_str}",
            f"Average Bitrate:     {area.avg_bitrate_kbps:,.1f} kbps ({area.avg_bitrate_kbps / 1000.0:.2f} Mbps)",
            f"Total Duration:      {_fmt_dur_hms(area.total_duration_sec)}",
            f"Area TOC-1 LSN:      {area.toc_start_lsn} ({area.toc_sectors} sectors)",
            f"Area TOC-2 LSN:      {area.toc2_start_lsn or '—'}",
            f"Audio LSN Range:     {area.audio_start_lsn:,} .. {area.audio_end_lsn:,} ({area.total_audio_sectors:,} sectors)",
            "",
            "  #  | Start    | Length | Start LSN  | Sectors  | ISRC         | Title / Credits",
            "-----+----------+--------+------------+----------+--------------+------------------------------",
        ]
        for trk in area.tracks:
            isrc_s = trk.isrc or "—"
            credits = [trk.title]
            if trk.pregap_sec > 0:
                credits.append(f"PreGap: {trk.pregap_sec:.2f}s")
            if trk.performer and trk.performer != disc.album_artist:
                credits.append(f"Perf: {trk.performer}")
            if trk.composer:
                credits.append(f"Comp: {trk.composer}")
            if trk.songwriter:
                credits.append(f"Songwriter: {trk.songwriter}")
            if trk.arranger:
                credits.append(f"Arr: {trk.arranger}")
            lines.append(
                f"  {trk.index:02d} | {trk.start_time_str or '00:00:00':8s} | {_fmt_dur_hms(trk.duration_sec):6s} "
                f"| {trk.start_lsn:10,d} | {trk.length_lsn:8,d} | {isrc_s:12s} | {'  |  '.join(credits)}"
            )

        if loudness_results:
            area_stats = [loudness_results[(a_idx - 1, t.index)] for t in area.tracks if (a_idx - 1, t.index) in loudness_results]
            if area_stats:
                alb_gain, alb_peak = compute_album_replaygain(area_stats)
                lines += [
                    "",
                    f"--- Loudness / True-Peak / DR14 / ReplayGain (Area {a_idx}, Album RG: {alb_gain:+.2f} dB, Max Peak: {alb_peak:.6f}) ---",
                ]
                for t in area.tracks:
                    li = loudness_results.get((a_idx - 1, t.index))
                    if li:
                        dr_txt = f" | DR{li.dr_score:4.1f} | Crest {li.crest_db:5.2f} dB" if li.dr_score > 0 else ""
                        lines.append(
                            f"  {t.index:02d} {t.title[:32]:32s} | {li.integrated_lufs:6.2f} LUFS | "
                            f"TP {li.true_peak_dbfs:+6.2f} dBTP | RG {li.replaygain_db:+6.2f} dB{dr_txt}"
                        )

    if verify_report is not None:
        status_txt = "PASSED (0 errors)" if verify_report.passed else f"FAILED ({len(verify_report.errors)} error(s))"
        lines += [
            "",
            "================================================================================",
            "Integrity Verification Summary",
            "================================================================================",
            f"Result:              {status_txt}",
            f"Master TOC Backups:  {'OK' if verify_report.mtoc_copies_ok else 'WARNING (mismatch)'}",
            f"Sectors Verified:    {verify_report.sectors_checked:,}",
            f"Frames Reassembled:  {verify_report.frames_checked:,}",
        ]
        if verify_report.edc_sectors_checked > 0:
            edc_status = "OK (0 errors)" if verify_report.edc_errors == 0 else f"FAILED ({verify_report.edc_errors:,} error(s))"
            lines.append(f"DVD-ROM 2064B EDC:   {edc_status} ({verify_report.edc_sectors_checked:,} sectors)")
        lint_status = "OK" if not verify_report.lint_warnings else f"{len(verify_report.lint_warnings)} warning(s)"
        lines.append(f"Scarlet Book Lint:   {lint_status}")

        for ar in verify_report.areas:
            peak_max = max((tr.peak_bitrate_kbps for tr in ar.tracks), default=0.0)
            peak_info = f", peak={peak_max:,.1f} kbps" if ar.is_dst and peak_max > 0 else ""
            lines.append(
                f"  - {ar.area_name}: {ar.sectors_checked:,} sectors, {ar.frames_checked:,} frames{peak_info}, "
                f"TOC-2={'OK' if ar.toc2_ok else 'MISMATCH'}, errors={len(ar.errors)}, warnings={len(ar.warnings)}"
            )

        fp_lines: List[str] = []
        for ar in verify_report.areas:
            for tr in ar.tracks:
                if tr.sha256:
                    fp_lines.append(
                        f"  [{ar.area_name}] {tr.index:02d} {tr.title[:26]:26s} | SHA256={tr.sha256} | MD5={tr.md5}"
                    )
        if fp_lines:
            lines.append("")
            lines.append("Canonical DSD Fingerprints (SHA-256 / MD5):")
            lines.extend(fp_lines)

        if verify_report.errors:
            lines.append("")
            lines.append("Errors:")
            for e in verify_report.errors:
                lines.append(f"  [ERROR] {e}")
        if verify_report.warnings:
            lines.append("")
            lines.append("Warnings:")
            for w in verify_report.warnings:
                lines.append(f"  [WARN]  {w}")

    lines.append("")
    return "\n".join(lines)
