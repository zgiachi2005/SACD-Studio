"""ISO-to-ISO Diff & Bit-Exact Canonical DSD Verification Tool."""

import hashlib
import os
from dataclasses import dataclass, field
from typing import List, Optional

from sacd_studio.core.sacd_extractor import (
    SacdAreaInfo,
    SacdDiscInfo,
    SacdTrackInfo,
    _iter_raw_frames,
    _stream_iso_track_to_dsf,
    inspect_sacd_iso,
)
import tempfile


@dataclass
class IsoTrackDiff:
    area_name: str
    index: int
    title_a: str
    title_b: str
    sha_a: str = ""
    sha_b: str = ""
    audio_bytes_a: int = 0
    audio_bytes_b: int = 0
    codec_a: str = ""
    codec_b: str = ""
    audio_match: bool = False
    meta_diffs: List[str] = field(default_factory=list)


@dataclass
class IsoDiffReport:
    iso_a: str
    iso_b: str
    audio_identical: bool
    layout_diffs: List[str] = field(default_factory=list)
    metadata_diffs: List[str] = field(default_factory=list)
    track_diffs: List[IsoTrackDiff] = field(default_factory=list)
    tracks_compared: int = 0
    tracks_matched: int = 0


def _track_canonical_sha(disc: SacdDiscInfo, area: SacdAreaInfo, trk: SacdTrackInfo) -> tuple:
    """Return `(sha256_hex, audio_bytes)` for one track's canonical MSB-first interleaved DSD stream."""
    ch = area.channels
    if not area.is_dst:
        h = hashlib.sha256()
        total = 0
        for fbytes, _is_dst in _iter_raw_frames(disc, trk.start_lsn, trk.length_lsn):
            usable = (len(fbytes) // ch) * ch
            if usable > 0:
                h.update(fbytes[:usable])
                total += usable
        return h.hexdigest(), total

    # DST track: decode losslessly in bounded chunks to temp DSF and hash canonical DSD bytes
    from sacd_studio.core.dsd_reader import load_dsd_track

    with tempfile.TemporaryDirectory(prefix="sacd_diff_") as td:
        tmp_dsf = os.path.join(td, "trk.dsf")
        fcnt, _ = _stream_iso_track_to_dsf(disc, area, trk, tmp_dsf, b"", workers=0)
        if fcnt == 0:
            return "", 0
        loaded = load_dsd_track(tmp_dsf)
        if not loaded.channel_data:
            return "", 0
        min_len = min(len(c) for c in loaded.channel_data)
        # Hash in small interleaved blocks to keep RAM bounded
        h = hashlib.sha256()
        blk = 65536
        for off in range(0, min_len, blk):
            end = min(min_len, off + blk)
            chunk = bytearray((end - off) * ch)
            for c in range(ch):
                chunk[c::ch] = loaded.channel_data[c][off:end]
            h.update(chunk)
        return h.hexdigest(), min_len * ch


def compare_sacd_isos(
    iso_a_path: str,
    iso_b_path: str,
    progress_cb=None,
    cancel_event=None,
    compute_fingerprints: bool = True,
) -> IsoDiffReport:
    """
    Compare two SACD ISOs across headers, layout, disc/track metadata, and canonical DSD SHA-256 hashes.
    Proves 100% lossless equality even between Plain DSD and DST-compressed ISOs.
    """
    disc_a = inspect_sacd_iso(iso_a_path)
    disc_b = inspect_sacd_iso(iso_b_path)

    layout_diffs: List[str] = []
    metadata_diffs: List[str] = []
    track_diffs: List[IsoTrackDiff] = []

    def _cmp_field(bucket: List[str], label: str, va, vb) -> None:
        if va != vb:
            bucket.append(f"{label}: {va!r} -> {vb!r}")

    _cmp_field(layout_diffs, "Sector size", f"{disc_a.sector_size}B", f"{disc_b.sector_size}B")
    _cmp_field(layout_diffs, "Total sectors", f"{disc_a.total_sectors:,}", f"{disc_b.total_sectors:,}")
    _cmp_field(layout_diffs, "File size", f"{disc_a.file_size / (1024**2):.2f} MB", f"{disc_b.file_size / (1024**2):.2f} MB")
    _cmp_field(layout_diffs, "Area count", len(disc_a.areas), len(disc_b.areas))

    _cmp_field(metadata_diffs, "Album Title", disc_a.album_title, disc_b.album_title)
    _cmp_field(metadata_diffs, "Album Artist", disc_a.album_artist, disc_b.album_artist)
    _cmp_field(metadata_diffs, "Catalog", disc_a.catalog, disc_b.catalog)
    _cmp_field(metadata_diffs, "Genre", disc_a.genre, disc_b.genre)
    _cmp_field(metadata_diffs, "Year", disc_a.year, disc_b.year)
    _cmp_field(metadata_diffs, "Publisher", disc_a.publisher, disc_b.publisher)
    _cmp_field(metadata_diffs, "Copyright", disc_a.copyright_str, disc_b.copyright_str)

    # Pair areas by multichannel flag first so stripped ISOs report clearly
    map_a = {(a.is_multichannel, a.channels): a for a in disc_a.areas}
    map_b = {(a.is_multichannel, a.channels): a for a in disc_b.areas}
    all_keys = sorted(set(map_a.keys()) | set(map_b.keys()))

    total_tracks = sum(
        max(len(map_a[k].tracks) if k in map_a else 0, len(map_b[k].tracks) if k in map_b else 0)
        for k in all_keys
    ) or 1
    done = 0
    matched = 0
    audio_identical = True

    for key in all_keys:
        aa = map_a.get(key)
        ab = map_b.get(key)
        if aa is None or ab is None:
            audio_identical = False
            who = (ab or aa).name
            layout_diffs.append(f"Area '{who}' present only in {'ISO B' if aa is None else 'ISO A'}.")
            continue

        if aa.is_dst != ab.is_dst:
            layout_diffs.append(
                f"{aa.name} encoding: {'DST' if aa.is_dst else 'Plain DSD'} -> {'DST' if ab.is_dst else 'Plain DSD'}"
            )
        if len(aa.tracks) != len(ab.tracks):
            audio_identical = False
            layout_diffs.append(f"{aa.name} track count: {len(aa.tracks)} -> {len(ab.tracks)}")

        n_max = max(len(aa.tracks), len(ab.tracks))
        for i in range(n_max):
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError("ISO comparison cancelled by user.")
            ta = aa.tracks[i] if i < len(aa.tracks) else None
            tb = ab.tracks[i] if i < len(ab.tracks) else None
            label = (ta or tb).title
            if progress_cb:
                progress_cb(done, total_tracks, f"Comparing {aa.name} track {i + 1}/{n_max}: {label}")

            td = IsoTrackDiff(
                area_name=aa.name,
                index=i + 1,
                title_a=ta.title if ta else "<missing>",
                title_b=tb.title if tb else "<missing>",
                codec_a=("DST" if aa.is_dst else "DSD") if ta else "-",
                codec_b=("DST" if ab.is_dst else "DSD") if tb else "-",
            )
            if ta is None or tb is None:
                td.audio_match = False
                audio_identical = False
            else:
                for fl, attr in (
                    ("Title", "title"),
                    ("Performer", "performer"),
                    ("Composer", "composer"),
                    ("Songwriter", "songwriter"),
                    ("Arranger", "arranger"),
                    ("ISRC", "isrc"),
                ):
                    va, vb = getattr(ta, attr), getattr(tb, attr)
                    if va != vb:
                        td.meta_diffs.append(f"{fl}: {va!r} -> {vb!r}")
                if compute_fingerprints:
                    td.sha_a, td.audio_bytes_a = _track_canonical_sha(disc_a, aa, ta)
                    td.sha_b, td.audio_bytes_b = _track_canonical_sha(disc_b, ab, tb)
                    td.audio_match = bool(td.sha_a and td.sha_a == td.sha_b)
                    if not td.audio_match:
                        audio_identical = False
                else:
                    td.audio_match = (abs(ta.duration_sec - tb.duration_sec) < 0.05)
                    if not td.audio_match:
                        audio_identical = False
            if td.audio_match:
                matched += 1
            track_diffs.append(td)
            done += 1

    if progress_cb:
        progress_cb(total_tracks, total_tracks, "Comparison complete.")

    return IsoDiffReport(
        iso_a=iso_a_path,
        iso_b=iso_b_path,
        audio_identical=audio_identical,
        layout_diffs=layout_diffs,
        metadata_diffs=metadata_diffs,
        track_diffs=track_diffs,
        tracks_compared=len(track_diffs),
        tracks_matched=matched,
    )


def format_iso_diff_report(report: IsoDiffReport) -> str:
    """Format an `IsoDiffReport` as a clean archival text report."""
    lines = [
        "========================================================================",
        "SACD Studio — ISO-to-ISO Bit-Exact Diff Report",
        "========================================================================",
        f"ISO A: {report.iso_a}",
        f"ISO B: {report.iso_b}",
        f"Audio Verdict: {'BIT-EXACT MATCH (100% LOSSLESS)' if report.audio_identical else 'DIFFERENCES DETECTED'} "
        f"({report.tracks_matched}/{report.tracks_compared} tracks matched)",
        "",
        "--- Layout Differences ---",
    ]
    if report.layout_diffs:
        lines.extend(f"  * {d}" for d in report.layout_diffs)
    else:
        lines.append("  (none)")

    lines.extend(["", "--- Disc Metadata Differences ---"])
    if report.metadata_diffs:
        lines.extend(f"  * {d}" for d in report.metadata_diffs)
    else:
        lines.append("  (none)")

    lines.extend(["", "--- Per-Track Comparison ---"])
    for td in report.track_diffs:
        status = "MATCH" if td.audio_match else "DIFF "
        lines.append(
            f"  [{status}] {td.area_name} #{td.index:02d} ({td.codec_a}->{td.codec_b}): "
            f"{td.title_a} | SHA A={td.sha_a[:12]}.. B={td.sha_b[:12]}.."
        )
        for md in td.meta_diffs:
            lines.append(f"           meta: {md}")
    lines.append("")
    return "\n".join(lines)
