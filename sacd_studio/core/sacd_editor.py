"""
SACD In-Place ISO Metadata Editor & 2,064-byte -> 2,048-byte Clean ISO Converter.
- Patch disc metadata (Title, Artist, Genre, Year, Catalog, Publisher, Copyright, Cover Art)
  and per-track metadata (Title, Performer, Composer, Songwriter, Arranger, ISRC)
  directly in-place inside an existing 2,048B or 2,064B SACD ISO without touching audio sectors.
- Convert 2,064-byte raw sector SACD ISOs (12B header + 2048B payload + 4B EDC) into
  clean 2,048-byte Scarlet Book ISOs losslessly at disk speed.
"""

import ctypes
import os
import queue
import shutil
import struct
import threading
from typing import Dict, List, Optional

import numpy as np

from sacd_studio.dsp.sdm_native import load_sdm_library

from sacd_studio.core.sacd_builder import (
    BuildCancelledError,
    SECTOR_SIZE,
    _genre_index,
)
from sacd_studio.core.sacd_extractor import (
    SacdDiscInfo,
    _read_sectors,
    inspect_sacd_iso,
)

# Precompute DVD-ROM EDC CRC-32 lookup table (polynomial 0x80000011, big-endian)
def _build_edc_table() -> List[int]:
    poly = 0x80000011
    tbl: List[int] = []
    for i in range(256):
        c = i << 24
        for _ in range(8):
            c = ((c << 1) ^ poly) if (c & 0x80000000) else (c << 1)
            c &= 0xFFFFFFFF
        tbl.append(c)
    return tbl


_EDC_TABLE = _build_edc_table()


def _dvd_edc(sector_2060: bytes) -> bytes:
    """Compute 4-byte DVD-ROM EDC over 12-byte sector header + 2048-byte user data."""
    crc = 0
    tbl = _EDC_TABLE
    for b in sector_2060:
        crc = ((crc << 8) ^ tbl[((crc >> 24) ^ b) & 0xFF]) & 0xFFFFFFFF
    return struct.pack(">I", crc)


def _write_sector(f, sec_sz: int, data_off: int, lsn: int, payload_2048: bytes) -> None:
    if len(payload_2048) != SECTOR_SIZE:
        raise ValueError(f"Expected 2048B sector payload, got {len(payload_2048)}B.")
    if sec_sz == 2048 and data_off == 0:
        f.seek(lsn * 2048)
        f.write(payload_2048)
        return
    if sec_sz == 2064 and data_off == 12:
        base = lsn * 2064
        f.seek(base)
        hdr12 = f.read(12)
        if len(hdr12) < 12:
            raise IOError(f"Truncated 2064B sector header at LSN {lsn}.")
        sec2060 = hdr12 + payload_2048
        edc4 = _dvd_edc(sec2060)
        f.seek(base)
        f.write(sec2060 + edc4)
        return
    raise ValueError(f"Unsupported sector layout ({sec_sz}B, offset +{data_off}B) for in-place write.")


def _write_sectors(f, sec_sz: int, data_off: int, start_lsn: int, data: bytes) -> None:
    if len(data) % SECTOR_SIZE != 0:
        raise ValueError("Sector block size must be a multiple of 2048 bytes.")
    count = len(data) // SECTOR_SIZE
    for i in range(count):
        chunk = data[i * SECTOR_SIZE : (i + 1) * SECTOR_SIZE]
        _write_sector(f, sec_sz, data_off, start_lsn + i, chunk)


def _build_patched_ttxt(tracks_meta: List[dict], album_artist: str, ttxt_total_bytes: int) -> bytes:
    """Serialize SACDTTxt entries into an existing allocation size, validating bounds first."""
    ttxt_entries = bytearray()
    raw_offsets: List[int] = []
    for trk in tracks_meta:
        raw_offsets.append(len(ttxt_entries))
        title = (trk.get("title") or "").strip() or "Track"
        items = [(0x01, title)]
        performer = (trk.get("performer") or "").strip() or album_artist
        if performer:
            items.append((0x02, performer))
        songwriter = (trk.get("songwriter") or "").strip()
        if songwriter:
            items.append((0x03, songwriter))
        composer = (trk.get("composer") or "").strip()
        if composer:
            items.append((0x04, composer))
        arranger = (trk.get("arranger") or "").strip()
        if arranger:
            items.append((0x05, arranger))

        entry = bytearray([len(items), 0, 0, 0])
        for itype, text in items:
            text_b = text.encode("utf-8", errors="replace")
            entry.extend(bytes([itype, 0x20]) + text_b + b"\x00")
            while len(entry) % 4:
                entry.append(0)
        ttxt_entries.extend(entry)

    min_table_end = 8 + len(tracks_meta) * 2
    if ttxt_total_bytes >= 0x1000 + len(ttxt_entries) and min_table_end <= 0x1000:
        str_base = 0x1000
    else:
        str_base = ((min_table_end + 15) // 16) * 16
        if str_base + len(ttxt_entries) > ttxt_total_bytes:
            raise ValueError(
                f"Updated track metadata ({str_base + len(ttxt_entries)}B) exceeds the ISO's "
                f"allocated SACDTTxt space ({ttxt_total_bytes}B). Use Re-author ISO to rebuild TOC."
            )

    buf = bytearray(ttxt_total_bytes)
    buf[0:8] = b"SACDTTxt"
    for i, rel_off in enumerate(raw_offsets):
        struct.pack_into(">H", buf, 8 + i * 2, str_base + rel_off)
    buf[str_base : str_base + len(ttxt_entries)] = ttxt_entries
    return bytes(buf)


def patch_sacd_iso_metadata(
    iso_path: str,
    album_title: Optional[str] = None,
    album_artist: Optional[str] = None,
    catalog: Optional[str] = None,
    year: Optional[int] = None,
    month: Optional[int] = None,
    day: Optional[int] = None,
    genre: Optional[str] = None,
    publisher: Optional[str] = None,
    copyright_str: Optional[str] = None,
    area_track_updates: Optional[Dict[int, List[dict]]] = None,
    cover_path: Optional[str] = None,
) -> SacdDiscInfo:
    """
    Patch Scarlet Book disc & track metadata directly inside an existing SACD ISO
    (both 2,048B and 2,064B sector formats) without touching audio sectors.
    `area_track_updates`: optional dict `{area_index: [{"title": ..., "performer": ..., "composer": ..., "songwriter": ..., "arranger": ..., "isrc": ...}, ...]}`.
    """
    disc = inspect_sacd_iso(iso_path)
    new_title = disc.album_title if album_title is None else album_title
    new_artist = disc.album_artist if album_artist is None else album_artist
    new_catalog = disc.catalog if catalog is None else catalog
    new_year = disc.year if year is None else int(year)
    new_month = disc.month if month is None else int(month)
    new_day = disc.day if day is None else int(day)
    new_genre = disc.genre if genre is None else genre
    new_publisher = disc.publisher if publisher is None else publisher
    new_copyright = disc.copyright_str if copyright_str is None else copyright_str

    with open(iso_path, "r+b") as f:
        # 1. Prepare patched SACDMTOC & SACDText
        mtoc = bytearray(_read_sectors(f, disc.sector_size, disc.data_offset, 510, 1))
        cat_b = (new_catalog or "").encode("ascii", errors="replace")[:16].ljust(16, b" ")
        mtoc[0x18:0x28] = cat_b
        mtoc[0x58:0x68] = cat_b

        g_idx = _genre_index(new_genre)
        genre_bytes = bytes([1 if g_idx else 0, 0, 0, g_idx])
        mtoc[0x28:0x2C] = genre_bytes
        mtoc[0x68:0x6C] = genre_bytes

        struct.pack_into(">HBB", mtoc, 0x78, max(0, new_year), max(1, min(12, new_month)), max(1, min(31, new_day)))
        mtoc[0x80] = 1
        mtoc[0x88:0x8B] = b"en\x07"  # UTF-8

        mtext = bytearray(SECTOR_SIZE)
        mtext[0:8] = b"SACDText"
        entries = [
            (0x10, new_title),
            (0x12, new_artist),
            (0x14, new_publisher),
            (0x16, new_copyright),
            (0x20, new_title),
            (0x22, new_artist),
            (0x24, new_publisher),
            (0x26, new_copyright),
        ]
        cursor = 0x40
        for ptr_off, text in entries:
            if text:
                encoded = text.encode("utf-8", errors="replace") + b"\x00"
                if cursor + len(encoded) > SECTOR_SIZE:
                    raise ValueError("Combined disc metadata text exceeds 1 sector (SACDText 2048B limit).")
                struct.pack_into(">H", mtext, ptr_off, cursor)
                mtext[cursor : cursor + len(encoded)] = encoded
                cursor += len(encoded)

        # 2. Pre-build and validate all Area TOC updates BEFORE writing anything
        prepared_areas: List[tuple] = []  # (area, patched_toc_bytes)
        if area_track_updates:
            for a_idx, trk_list in area_track_updates.items():
                if a_idx < 0 or a_idx >= len(disc.areas):
                    raise IndexError(f"Area index {a_idx} out of range.")
                area = disc.areas[a_idx]
                if len(trk_list) != len(area.tracks):
                    raise ValueError(
                        f"Expected {len(area.tracks)} track entries for {area.name}, got {len(trk_list)}."
                    )
                toc = bytearray(_read_sectors(f, disc.sector_size, disc.data_offset, area.toc_start_lsn, area.toc_sectors))
                toc[0x50] = 1
                toc[0x58:0x5B] = b"en\x07"

                # Patch SACD_IGL ISRCs (sector +3)
                if area.toc_sectors >= 5:
                    igl = 3 * SECTOR_SIZE
                    if toc[igl : igl + 8] != b"SACD_IGL":
                        toc[igl : igl + 8] = b"SACD_IGL"
                    for i, trk_meta in enumerate(trk_list[:255]):
                        isrc_clean = "".join(ch for ch in (trk_meta.get("isrc") or "").upper() if ch.isalnum())[:12]
                        if isrc_clean:
                            isrc_b = isrc_clean.encode("ascii", errors="replace").ljust(12, b" ")
                        else:
                            isrc_b = b"\x00" * 12
                        toc[igl + 0x008 + i * 12 : igl + 0x008 + (i + 1) * 12] = isrc_b

                # Patch SACDTTxt
                ttxt_off = struct.unpack(">H", toc[0x80:0x82])[0]
                if ttxt_off and ttxt_off < area.toc_sectors:
                    ttxt_start = ttxt_off * SECTOR_SIZE
                    ttxt_len = (area.toc_sectors - ttxt_off) * SECTOR_SIZE
                    patched_ttxt = _build_patched_ttxt(trk_list, new_artist, ttxt_len)
                    toc[ttxt_start : ttxt_start + ttxt_len] = patched_ttxt

                prepared_areas.append((area, bytes(toc)))

        # 3. Commit all writes (Master TOC + backups, then Area TOC-1 + TOC-2)
        for mt_lsn in (510, 520, 530):
            cur = _read_sectors(f, disc.sector_size, disc.data_offset, mt_lsn, 1)
            if mt_lsn == 510 or cur[:8] == b"SACDMTOC":
                _write_sector(f, disc.sector_size, disc.data_offset, mt_lsn, bytes(mtoc))

        for tx_lsn in (511, 521, 531):
            cur = _read_sectors(f, disc.sector_size, disc.data_offset, tx_lsn, 1)
            if tx_lsn == 511 or cur[:8] == b"SACDText":
                _write_sector(f, disc.sector_size, disc.data_offset, tx_lsn, bytes(mtext))

        for area, patched_toc in prepared_areas:
            _write_sectors(f, disc.sector_size, disc.data_offset, area.toc_start_lsn, patched_toc)
            if area.toc2_start_lsn:
                cur_t2 = _read_sectors(f, disc.sector_size, disc.data_offset, area.toc2_start_lsn, 1)
                if cur_t2[:8] in (b"TWOCHTOC", b"MULCHTOC"):
                    _write_sectors(f, disc.sector_size, disc.data_offset, area.toc2_start_lsn, patched_toc)

    if cover_path and os.path.isfile(cover_path):
        iso_dir = os.path.dirname(os.path.abspath(iso_path))
        try:
            from sacd_studio.core.artwork import prepare_cover_for_iso_dir
            prepare_cover_for_iso_dir(cover_path, iso_dir, max_dim=1400)
        except Exception:
            dst_cov = os.path.join(iso_dir, f"Cover{os.path.splitext(cover_path)[1].lower()}")
            if os.path.abspath(cover_path) != os.path.abspath(dst_cov):
                try:
                    shutil.copy2(cover_path, dst_cov)
                except OSError:
                    pass

    return inspect_sacd_iso(iso_path)


def convert_2064_to_2048_iso(
    src_iso_path: str,
    out_iso_path: str,
    progress_cb=None,
    cancel_event=None,
    verify_edc: bool = False,
) -> Dict[str, int]:
    """
    Strip 12-byte sector headers and 4-byte EDC from a raw 2,064-byte/sector SACD ISO
    to produce a clean 2,048-byte/sector Scarlet Book ISO losslessly.
    Uses overlapped async read prefetch and native C single-pass stripping + optional EDC verification.
    """
    if not os.path.isfile(src_iso_path):
        raise FileNotFoundError(f"ISO not found: {src_iso_path}")
    if os.path.abspath(src_iso_path) == os.path.abspath(out_iso_path):
        raise ValueError("Output ISO path must be different from the source ISO path.")

    disc = inspect_sacd_iso(src_iso_path)
    if disc.sector_size != 2064 or disc.data_offset != 12:
        raise ValueError(
            f"'{os.path.basename(src_iso_path)}' already uses {disc.sector_size}B/sector "
            f"(only 2,064-byte/sector raw rips need conversion)."
        )

    src_size = os.path.getsize(src_iso_path)
    total_sectors = src_size // 2064
    chunk_sectors = 4096
    chunk_bytes = chunk_sectors * 2064
    sectors_done = 0
    edc_errors = 0
    dll = load_sdm_library()
    has_c_strip = bool(dll is not None and hasattr(dll, "dvd_strip_2064_to_2048_verify"))
    want_verify = 1 if verify_edc else 0

    os.makedirs(os.path.dirname(os.path.abspath(out_iso_path)), exist_ok=True)
    read_q: "queue.Queue[object]" = queue.Queue(maxsize=3)
    stop_flag = threading.Event()
    reader_err: List[Exception] = []
    _EOF = object()

    def _prefetch_reader() -> None:
        try:
            with open(src_iso_path, "rb") as src:
                while not stop_flag.is_set():
                    if cancel_event is not None and cancel_event.is_set():
                        break
                    raw = src.read(chunk_bytes)
                    if not raw:
                        break
                    while not stop_flag.is_set():
                        try:
                            read_q.put(raw, timeout=0.1)
                            break
                        except queue.Full:
                            continue
        except Exception as exc:
            reader_err.append(exc)
        finally:
            while True:
                try:
                    read_q.put(_EOF, timeout=0.1)
                    break
                except queue.Full:
                    if stop_flag.is_set():
                        break

    reader_t = threading.Thread(target=_prefetch_reader, daemon=True)
    reader_t.start()
    out_buf = (ctypes.c_uint8 * (chunk_sectors * 2048))() if has_c_strip else None

    try:
        with open(out_iso_path, "wb") as dst:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    raise BuildCancelledError("2064B -> 2048B conversion cancelled by user.")
                item = read_q.get()
                if item is _EOF:
                    break
                raw = item  # type: ignore[assignment]
                n_sec = len(raw) // 2064
                if n_sec == 0:
                    break
                if has_c_strip and out_buf is not None:
                    src_ptr = ctypes.cast(raw, ctypes.POINTER(ctypes.c_uint8))
                    errs = dll.dvd_strip_2064_to_2048_verify(src_ptr, out_buf, n_sec, want_verify)
                    edc_errors += int(errs)
                    dst.write(memoryview(out_buf)[: n_sec * 2048])
                else:
                    arr = np.frombuffer(raw[: n_sec * 2064], dtype=np.uint8).reshape(n_sec, 2064)
                    if want_verify:
                        mv_raw = memoryview(raw)
                        for s_i in range(n_sec):
                            base = s_i * 2064
                            if _dvd_edc(mv_raw[base : base + 2060].tobytes()) != mv_raw[base + 2060 : base + 2064].tobytes():
                                edc_errors += 1
                    dst.write(np.ascontiguousarray(arr[:, 12:2060]).tobytes())
                sectors_done += n_sec
                if progress_cb:
                    pct = int(min(100, sectors_done * 100 / max(1, total_sectors)))
                    ver_tag = f" • EDC err: {edc_errors}" if want_verify else ""
                    progress_cb(
                        sectors_done,
                        max(1, total_sectors),
                        f"Stripping 2064B headers/EDC: {sectors_done:,}/{total_sectors:,} sectors ({pct}%){ver_tag}",
                    )
        if reader_err:
            raise reader_err[0]
    except Exception:
        stop_flag.set()
        if os.path.isfile(out_iso_path):
            try:
                os.remove(out_iso_path)
            except OSError:
                pass
        raise
    finally:
        stop_flag.set()
        reader_t.join(timeout=2.0)

    # Copy adjacent cover art if present
    from sacd_studio.core.sacd_extractor import find_cover_art_near

    cov = find_cover_art_near(src_iso_path)
    if cov and os.path.isfile(cov):
        dst_cov = os.path.join(os.path.dirname(os.path.abspath(out_iso_path)), f"Cover{os.path.splitext(cov)[1].lower()}")
        if os.path.abspath(cov) != os.path.abspath(dst_cov):
            try:
                shutil.copy2(cov, dst_cov)
            except OSError:
                pass

    out_size = os.path.getsize(out_iso_path)
    return {
        "sectors_converted": sectors_done,
        "src_size": src_size,
        "out_size": out_size,
        "saved_bytes": src_size - out_size,
        "edc_errors": edc_errors,
    }
