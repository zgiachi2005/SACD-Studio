"""ISO Library / Collection Manager scanner, metadata cache, and search/filter engine."""

import json
import os
import re
from dataclasses import asdict, dataclass
from typing import Iterable, List, Optional

from sacd_studio.core.sacd_extractor import inspect_sacd_iso

_COVER_NAMES = ("cover.jpg", "cover.jpeg", "cover.png", "folder.jpg", "folder.png", "front.jpg", "front.png")


@dataclass
class IsoLibraryEntry:
    path: str
    album_title: str = ""
    album_artist: str = ""
    genre: str = ""
    year: int = 0
    catalog: str = ""
    areas_summary: str = ""
    has_stereo: bool = False
    has_mch: bool = False
    is_dst: bool = False
    sector_size: int = 2048
    file_size: int = 0
    track_count: int = 0
    duration_sec: float = 0.0
    cover_path: str = ""
    dr_score: Optional[int] = None
    verified_status: str = "Unverified"
    sha256_short: str = ""
    mtime: float = 0.0
    error: str = ""


def _find_adjacent_cover(iso_path: str) -> str:
    d = os.path.dirname(os.path.abspath(iso_path))
    stem = os.path.splitext(os.path.basename(iso_path))[0].lower()
    if not os.path.isdir(d):
        return ""
    try:
        entries = os.listdir(d)
    except OSError:
        return ""
    lower_map = {fn.lower(): fn for fn in entries}
    for ext in (".jpg", ".jpeg", ".png"):
        cand = stem + ext
        if cand in lower_map:
            return os.path.join(d, lower_map[cand])
    for name in _COVER_NAMES:
        if name in lower_map:
            return os.path.join(d, lower_map[name])
    return ""


def _read_sidecar_dr(iso_path: str) -> Optional[int]:
    stem_path = os.path.splitext(os.path.abspath(iso_path))[0]
    for suffix in ("_DR.txt", "_dr.txt", ".dr.txt"):
        p = stem_path + suffix
        if os.path.isfile(p):
            try:
                with open(p, "r", encoding="utf-8", errors="replace") as f:
                    txt = f.read(8192)
                m = re.search(r"Official\s+DR\s+value:\s*DR(\d+)", txt, re.IGNORECASE)
                if not m:
                    m = re.search(r"Album\s+DR\s*[:=]\s*DR?(\d+)", txt, re.IGNORECASE)
                if m:
                    return int(m.group(1))
            except OSError:
                pass
    return None


def _read_sidecar_sha(iso_path: str) -> str:
    for cand in (iso_path + ".sha256", os.path.splitext(iso_path)[0] + ".sha256"):
        if os.path.isfile(cand):
            try:
                with open(cand, "r", encoding="utf-8", errors="replace") as f:
                    token = f.read(256).strip().split()[0]
                if len(token) >= 12 and all(ch in "0123456789abcdefABCDEF" for ch in token):
                    return token[:12].lower()
            except (OSError, IndexError):
                pass
    return ""


def _entry_from_iso(iso_path: str) -> IsoLibraryEntry:
    abs_p = os.path.abspath(iso_path)
    st = os.stat(abs_p)
    cover = _find_adjacent_cover(abs_p)
    dr_val = _read_sidecar_dr(abs_p)
    sha_short = _read_sidecar_sha(abs_p)
    try:
        disc = inspect_sacd_iso(abs_p)
    except Exception as exc:
        return IsoLibraryEntry(
            path=abs_p,
            album_title=os.path.splitext(os.path.basename(abs_p))[0],
            file_size=int(st.st_size),
            mtime=float(st.st_mtime),
            cover_path=cover,
            dr_score=dr_val,
            verified_status="Error",
            sha256_short=sha_short,
            error=str(exc),
        )

    has_st = any(not a.is_multichannel for a in disc.areas)
    has_mc = any(a.is_multichannel for a in disc.areas)
    is_dst = any(a.is_dst for a in disc.areas)
    tags: List[str] = []
    if has_st:
        tags.append("2.0")
    if has_mc:
        mch_area = next(a for a in disc.areas if a.is_multichannel)
        tags.append(f"{mch_area.channels}ch" if mch_area.channels != 6 else "5.1")
    if is_dst:
        tags.append("DST")
    else:
        tags.append("DSD")

    primary = disc.areas[0] if disc.areas else None
    track_count = len(primary.tracks) if primary else 0
    dur = sum(float(getattr(t, "duration_sec", 0.0) or 0.0) for t in primary.tracks) if primary else 0.0

    # Check if sidecar _info.txt indicates verified pass
    v_status = "Unverified"
    info_p = os.path.splitext(abs_p)[0] + "_info.txt"
    if os.path.isfile(info_p):
        try:
            with open(info_p, "r", encoding="utf-8", errors="replace") as f:
                head = f.read(4096)
            if "PASS" in head or "Integrity: OK" in head:
                v_status = "Verified"
        except OSError:
            pass
    elif sha_short:
        v_status = "Has SHA-256"

    return IsoLibraryEntry(
        path=abs_p,
        album_title=disc.album_title or os.path.splitext(os.path.basename(abs_p))[0],
        album_artist=disc.album_artist or "Unknown Artist",
        genre=disc.genre or "",
        year=int(disc.year or 0),
        catalog=disc.catalog or "",
        areas_summary=" / ".join(tags),
        has_stereo=has_st,
        has_mch=has_mc,
        is_dst=is_dst,
        sector_size=int(disc.sector_size or 2048),
        file_size=int(st.st_size),
        track_count=track_count,
        duration_sec=dur,
        cover_path=cover,
        dr_score=dr_val,
        verified_status=v_status,
        sha256_short=sha_short,
        mtime=float(st.st_mtime),
    )


def scan_iso_library(
    root_dirs: Iterable[str],
    existing_cache: Optional[List[IsoLibraryEntry]] = None,
    progress_cb=None,
    cancel_event=None,
) -> List[IsoLibraryEntry]:
    """Recursively scan `root_dirs` for SACD `.iso` files, reusing unchanged cache entries."""
    cache_map = {os.path.abspath(e.path): e for e in (existing_cache or ())}
    found_paths: List[str] = []
    seen = set()
    for root in root_dirs:
        if not root or not os.path.isdir(root):
            continue
        for dirpath, _dirnames, filenames in os.walk(root):
            for fn in sorted(filenames):
                if fn.lower().endswith(".iso"):
                    ap = os.path.abspath(os.path.join(dirpath, fn))
                    if ap not in seen:
                        seen.add(ap)
                        found_paths.append(ap)

    results: List[IsoLibraryEntry] = []
    total = max(1, len(found_paths))
    for i, path in enumerate(found_paths):
        if cancel_event is not None and cancel_event.is_set():
            break
        if progress_cb:
            progress_cb(i, total, f"Scanning {os.path.basename(path)}...")
        try:
            st = os.stat(path)
        except OSError:
            continue
        cached = cache_map.get(path)
        if cached and cached.file_size == int(st.st_size) and abs(cached.mtime - float(st.st_mtime)) < 1e-3 and not cached.error:
            # Refresh lightweight sidecars (cover/DR/SHA) without re-parsing ISO headers
            cached.cover_path = _find_adjacent_cover(path)
            dr_now = _read_sidecar_dr(path)
            if dr_now is not None:
                cached.dr_score = dr_now
            sha_now = _read_sidecar_sha(path)
            if sha_now:
                cached.sha256_short = sha_now
            results.append(cached)
        else:
            results.append(_entry_from_iso(path))
    if progress_cb:
        progress_cb(total, total, f"Indexed {len(results)} ISO(s).")
    results.sort(key=lambda e: (e.album_artist.lower(), e.album_title.lower(), e.path.lower()))
    return results


def filter_library_entries(
    entries: Iterable[IsoLibraryEntry],
    query: str = "",
    area_filter: str = "all",
    codec_filter: str = "all",
) -> List[IsoLibraryEntry]:
    """Filter library entries by free-text query, area (`all`/`stereo`/`mch`/`dual`), and codec (`all`/`dst`/`plain`)."""
    q = (query or "").strip().lower()
    af = (area_filter or "all").strip().lower()
    cf = (codec_filter or "all").strip().lower()
    out: List[IsoLibraryEntry] = []
    for e in entries:
        if af == "stereo" and not e.has_stereo:
            continue
        if af == "mch" and not e.has_mch:
            continue
        if af == "dual" and not (e.has_stereo and e.has_mch):
            continue
        if cf == "dst" and not e.is_dst:
            continue
        if cf == "plain" and e.is_dst:
            continue
        if q:
            hay = " ".join([e.album_title, e.album_artist, e.genre, e.catalog, str(e.year or ""), os.path.basename(e.path)]).lower()
            if q not in hay:
                continue
        out.append(e)
    return out


def save_library_cache(path: str, entries: List[IsoLibraryEntry]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"version": 1, "entries": [asdict(e) for e in entries]}, f, indent=2)
    os.replace(tmp, path)


def load_library_cache(path: str) -> List[IsoLibraryEntry]:
    if not path or not os.path.isfile(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    raw = data.get("entries", []) if isinstance(data, dict) else []
    out: List[IsoLibraryEntry] = []
    for item in raw:
        if not isinstance(item, dict) or not item.get("path"):
            continue
        valid = {k: item[k] for k in IsoLibraryEntry.__dataclass_fields__ if k in item}
        out.append(IsoLibraryEntry(**valid))
    return out
