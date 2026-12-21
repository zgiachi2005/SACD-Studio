"""
CLI entry point for SACD Studio v1.30 (Build + Extract + Inspect/Verify + Shrink + Edit-Meta + Clean2048 + Transcode + Analyze + Lookup + Watch).

Build Usage:
    python main.py -o output.iso [--dst] [--sdm-order 8th] [--sdm-dither shaped] [--dsd-preset archival] track1.dsf track2.wav
    python main.py -o hybrid.iso --auto-downmix mch_51.flac
    python main.py -o compilation.iso source1.iso source2.iso

Extract Usage:
    python main.py extract album.iso -o output_dir --format dsf --cue
    python main.py extract album.iso -o output_dir --format dxd --gain 6 --downmix bs775 --dc-block --workers 4

Inspect / Verify Usage:
    python main.py inspect album.iso --verify --fingerprints --loudness --report info.txt

Transcode / Analyze / Lookup / Watch Usage:
    python main.py transcode dsd128.dsf -o dsd64.dsf --sdm-order 8th --dsd-preset archival
    python main.py analyze album.iso --area 0 --track 1 --png spectrum.png --overlay-sdm
    python main.py lookup --album "Kind of Blue" --artist "Miles Davis"
    python main.py watch ./drop_folder --once --dry-run

Toolchain Check Usage:
    python main.py check-tools
"""

import argparse
import os
import shutil
import sys
import tempfile
import time

from sacd_studio.dsp.analyzer import (
    compute_dsd_spectrum_and_waveform,
    compute_file_analysis,
    compute_sdm_comparison_curves,
    render_analysis_image,
)
from sacd_studio.core.dsd_reader import (
    load_sdm_profile,
    probe_cue_tracks,
    probe_dsd_track,
    probe_iso_tracks,
    transcode_high_dsd_to_file,
)
from sacd_studio.services.metadata_lookup import search_musicbrainz_releases
from sacd_studio.core.sacd_builder import build_sacd_iso
from sacd_studio.core.sacd_editor import convert_2064_to_2048_iso, patch_sacd_iso_metadata
from sacd_studio.core.sacd_extractor import (
    DEFAULT_FILENAME_TEMPLATE,
    _extract_raw_frames,
    _produce_dsf_from_frames,
    extract_sacd_tracks,
    format_iso_info_report,
    inspect_sacd_iso,
    scan_sacd_area_loudness,
    verify_sacd_iso,
)
from sacd_studio.core.sacd_reauthor import reauthor_sacd_iso
from sacd_studio.services.tools_manager import APP_VERSION, check_tools_status
from sacd_studio.services.watch_folder import WatchFolderService


def _probe_list(paths):
    tracks = []
    for path in paths:
        if not os.path.isfile(path):
            print(f"Error: File not found: {path}", file=sys.stderr)
            sys.exit(1)
        ext = os.path.splitext(path)[1].lower()
        if ext == ".cue":
            cue_trks = probe_cue_tracks(path)
            for t in cue_trks:
                print(f"CUE {os.path.basename(path)} ({t.channels}ch) -> {t.title}")
            tracks.extend(cue_trks)
        elif ext == ".iso":
            iso_trks = probe_iso_tracks(path)
            for t in iso_trks:
                print(f"ISO {os.path.basename(path)} Trk {t.iso_track_index + 1} ({t.channels}ch) -> {t.title}")
            tracks.extend(iso_trks)
        else:
            trk = probe_dsd_track(path)
            meta_info = f"{trk.title}" + (f" - {trk.artist}" if trk.artist else "")
            print(f"Loaded {os.path.basename(path)} ({trk.channels}ch) -> {meta_info}")
            tracks.append(trk)
    return tracks


def _run_extract(argv):
    parser = argparse.ArgumentParser(prog="main.py extract", description="Extract tracks from an SACD ISO image.")
    parser.add_argument("iso", help="Input SACD .iso file")
    parser.add_argument("-o", "--output", required=True, help="Output directory")
    parser.add_argument(
        "-f", "--format",
        choices=["dsf", "dff", "wv", "flac", "wav", "wav32f", "dxd", "alac", "aiff", "cd_redbook"],
        default="dsf",
        help="Output format",
    )
    parser.add_argument("--area", choices=["auto", "stereo", "mch"], default="auto", help="Which SACD area to extract")
    parser.add_argument("--rate", type=int, default=88200, help="PCM sample rate (default: 88200; DXD uses 352800)")
    parser.add_argument("--gain", type=float, choices=[0, 3, 6], default=0, help="PCM gain boost in dB (+0/+3/+6)")
    parser.add_argument("--lpf", type=int, choices=[0, 24000, 30000, 40000], default=0, help="Ultrasonic LPF cutoff in Hz")
    parser.add_argument("--limiter", choices=["off", "limiter", "soft_clip", "auto_safe"], default="off", help="True-peak clip protection")
    parser.add_argument("--cd-dither", choices=["tpdf", "tpdf_shaped", "none"], default="tpdf", help="16-bit dither for cd_redbook export")
    parser.add_argument("--downmix", choices=["off", "bs775"], default="off", help="ITU-R BS.775 5.1/5.0/4.0 -> 2.0 downmix")
    parser.add_argument("--dc-block", action="store_true", help="Apply 4 Hz high-pass DC offset blocker")
    parser.add_argument("--phase-invert", action="store_true", help="Invert waveform polarity by 180 degrees")
    parser.add_argument("--channel-map", choices=["default", "swap_lr", "itu_to_smpte"], default="default", help="Channel remap preset")
    parser.add_argument("--target-lufs", type=float, default=None, help="Normalize extracted PCM to target integrated LUFS (e.g. -18.0)")
    parser.add_argument("--lufs-mode", choices=["album", "track"], default="album", help="LUFS normalization scope (album preserves dynamics)")
    parser.add_argument("--deemphasis", action="store_true", help="Apply IEC 60908 50/15us de-emphasis to PCM output")
    parser.add_argument("--template", default=DEFAULT_FILENAME_TEMPLATE, help="Dynamic output filename/subfolder template")
    parser.add_argument("--replaygain", action="store_true", help="Write ReplayGain 2.0 + DYNAMIC_RANGE tags (.flac/.wv)")
    parser.add_argument("--cue", action="store_true", help="Generate a .cue sheet in the output directory")
    parser.add_argument("--embed-cue", action="store_true", help="Embed CUESHEET metadata in extracted .flac files")
    parser.add_argument("--single-file", action="store_true", help="Extract entire area as a single gapless image + CUE")
    parser.add_argument("--workers", type=int, default=0, help="Parallel worker count (0 = Auto Multi-Core)")
    args = parser.parse_args(argv)

    disc = inspect_sacd_iso(args.iso)
    print(f"ISO: {disc.album_title} — {disc.album_artist} ({disc.sector_size}B/sector, {len(disc.areas)} area(s))")
    if not disc.areas:
        print("Error: No playable audio areas found in ISO.", file=sys.stderr)
        sys.exit(1)

    area = disc.areas[0]
    if args.area == "stereo":
        area = next((a for a in disc.areas if not a.is_multichannel), area)
    elif args.area == "mch":
        area = next((a for a in disc.areas if a.is_multichannel), area)

    pcm_rate = 352800 if args.format == "dxd" else (44100 if args.format == "cd_redbook" else args.rate)
    print(f"Extracting {area.name} ({'DST' if area.is_dst else 'Plain DSD'}, {len(area.tracks)} track(s)) -> .{args.format}")
    extract_sacd_tracks(
        disc=disc,
        area=area,
        tracks=area.tracks,
        output_dir=args.output,
        fmt=args.format,
        pcm_rate=pcm_rate,
        generate_cue=args.cue,
        progress_cb=lambda i, tot, msg: print(f"  [{i}/{tot}] {msg}"),
        pcm_gain_db=args.gain,
        pcm_lpf_hz=(args.lpf or None),
        limiter_mode=args.limiter,
        filename_template=args.template,
        write_replaygain=args.replaygain,
        embed_cue=args.embed_cue,
        single_file_album=args.single_file,
        downmix_mode=args.downmix,
        dc_block=args.dc_block,
        phase_invert=args.phase_invert,
        channel_map=args.channel_map,
        workers=args.workers,
        target_lufs=args.target_lufs,
        lufs_mode=args.lufs_mode,
        deemphasis=args.deemphasis,
        cd_dither=args.cd_dither,
    )
    print("Done.")


def _run_inspect(argv):
    parser = argparse.ArgumentParser(prog="main.py inspect", description="Inspect and verify an SACD ISO image.")
    parser.add_argument("iso", help="Input SACD .iso file")
    parser.add_argument("--verify", action="store_true", help="Verify sector, frame, 2064B EDC, and Scarlet Book lint rules")
    parser.add_argument("--fingerprints", action="store_true", help="Compute canonical MSB-first DSD SHA-256 & MD5 fingerprints")
    parser.add_argument("--loudness", action="store_true", help="Scan EBU R128 loudness, True Peak, and TT-DR14 across all areas")
    parser.add_argument("--report", default=None, help="Export full info.txt report to this path")
    parser.add_argument("--workers", type=int, default=0, help="Parallel worker count (0 = Auto Multi-Core)")
    args = parser.parse_args(argv)

    disc = inspect_sacd_iso(args.iso)
    report = None
    if args.verify:
        report = verify_sacd_iso(
            disc,
            progress_cb=lambda i, tot, msg: print(f"  [{i}/{tot}] {msg}"),
            compute_fingerprints=args.fingerprints,
        )
    loudness_results = None
    if args.loudness:
        loudness_results = {}
        for a_idx, area in enumerate(disc.areas):
            stats, _alb_g, _alb_p = scan_sacd_area_loudness(
                disc, area, area.tracks,
                progress_cb=lambda i, tot, msg: print(f"  [{i}/{tot}] {msg}"),
                workers=args.workers,
            )
            for trk, li in zip(area.tracks, stats):
                loudness_results[(a_idx, trk.index)] = li
    text = format_iso_info_report(disc, verify_report=report, loudness_results=loudness_results)
    print(text)
    if args.report:
        with open(args.report, "w", encoding="utf-8") as f:
            f.write(text)
        print(f"Saved report to {args.report}")
    if report is not None and not report.passed:
        sys.exit(2)


def _run_shrink(argv):
    parser = argparse.ArgumentParser(prog="main.py shrink", description="Shrink (DST compress) or strip areas of an SACD ISO.")
    parser.add_argument("iso", help="Input SACD .iso file")
    parser.add_argument("-o", "--output", required=True, help="Output .iso file path")
    parser.add_argument("--dst", dest="use_dst", action="store_true", default=True, help="Apply DST lossless compression (default)")
    parser.add_argument("--no-dst", dest="use_dst", action="store_false", help="Output uncompressed Plain DSD")
    parser.add_argument("--strip-mch", action="store_true", help="Strip Multichannel area (keep Stereo 2.0 only)")
    parser.add_argument("--strip-stereo", action="store_true", help="Strip Stereo 2.0 area (keep Multichannel only)")
    parser.add_argument("--workers", type=int, default=0, help="Parallel worker count (0 = Auto Multi-Core)")
    args = parser.parse_args(argv)

    if args.strip_mch and args.strip_stereo:
        parser.error("Cannot specify both --strip-mch and --strip-stereo.")

    summary = reauthor_sacd_iso(
        src_iso_path=args.iso,
        out_iso_path=args.output,
        keep_stereo=not args.strip_stereo,
        keep_mch=not args.strip_mch,
        use_dst=args.use_dst,
        progress_cb=lambda i, tot, msg: print(f"  [{i}/{tot}] {msg}"),
        workers=args.workers,
    )
    src_mb = summary["src_size"] / (1024 * 1024)
    out_mb = summary["out_size"] / (1024 * 1024)
    print(f"Done: {args.output} ({src_mb:.2f} MB -> {out_mb:.2f} MB, {summary['saved_pct']:.1f}% saved)")


def _run_edit_meta(argv):
    parser = argparse.ArgumentParser(prog="main.py edit-meta", description="Patch Scarlet Book metadata in-place in a 2048B or 2064B SACD ISO.")
    parser.add_argument("iso", help="SACD .iso file to edit in-place")
    parser.add_argument("--title", default=None, help="New album title")
    parser.add_argument("--artist", default=None, help="New album artist")
    parser.add_argument("--catalog", default=None, help="New catalog number (max 16 chars)")
    parser.add_argument("--year", type=int, default=None, help="New release year")
    parser.add_argument("--genre", default=None, help="New album genre")
    parser.add_argument("--publisher", default=None, help="New publisher")
    parser.add_argument("--copyright", dest="copyright_str", default=None, help="New copyright notice")
    parser.add_argument("--cover", default=None, help="Optional cover image path to save beside the ISO")
    args = parser.parse_args(argv)

    updated = patch_sacd_iso_metadata(
        iso_path=args.iso,
        album_title=args.title,
        album_artist=args.artist,
        catalog=args.catalog,
        year=args.year,
        genre=args.genre,
        publisher=args.publisher,
        copyright_str=args.copyright_str,
        cover_path=args.cover,
    )
    print(f"Updated in-place: '{updated.album_title}' by '{updated.album_artist}' ({updated.year}) [{updated.sector_size}B/sector]")


def _run_clean2048(argv):
    parser = argparse.ArgumentParser(prog="main.py clean2048", description="Convert a raw 2,064-byte SACD ISO to a clean 2,048-byte Scarlet Book ISO.")
    parser.add_argument("iso", help="Input raw 2,064-byte/sector .iso file")
    parser.add_argument("-o", "--output", required=True, help="Output clean 2,048-byte/sector .iso file")
    args = parser.parse_args(argv)

    res = convert_2064_to_2048_iso(
        src_iso_path=args.iso,
        out_iso_path=args.output,
        progress_cb=lambda i, tot, msg: print(f"  [{i}/{tot}] {msg}"),
    )
    saved_mb = res["saved_bytes"] / (1024 * 1024)
    print(f"Done: {args.output} ({res['sectors_converted']:,} sectors converted, {saved_mb:.2f} MB stripped)")


def _run_transcode(argv):
    parser = argparse.ArgumentParser(prog="main.py transcode", description="Directly transcode DSD128/256/512 or PCM into DSD64 .dsf or .wv.")
    parser.add_argument("input", help="Source audio file (.dsf, .dff, .wv, .flac, .wav, .aiff, .m4a)")
    parser.add_argument("-o", "--output", required=True, help="Output DSD64 file path (.dsf or .wv)")
    parser.add_argument("-f", "--format", choices=["dsf", "wv"], default="dsf", help="Output DSD container format")
    parser.add_argument("--sdm-order", choices=["5th", "5th_gentle", "7th", "8th", "custom"], default="7th", help="SDM modulator order")
    parser.add_argument("--sdm-dither", choices=["tpdf", "rpdf", "shaped", "none"], default="tpdf", help="SDM dither mode")
    parser.add_argument("--dsd-preset", choices=["fast", "balanced", "archival"], default="archival", help="Downsampling precision preset")
    parser.add_argument("--custom-sdm", default=None, help="Path to custom SDM JSON coefficients profile")
    parser.add_argument("--dc-block", action="store_true", help="Apply 4 Hz high-pass DC offset blocker")
    parser.add_argument("--phase-invert", action="store_true", help="Invert polarity by 180 degrees")
    parser.add_argument("--channel-map", choices=["default", "swap_lr", "itu_to_smpte"], default="default", help="Channel remap preset")
    parser.add_argument("--pre-sdm-limiter", choices=["off", "soft_clip", "limiter", "sacd_safe"], default="off", help="Pre-SDM peak limiter/soft-clipper")
    parser.add_argument("--hdcd", choices=["off", "auto", "force"], default="off", help="HDCD 16-bit decode mode")
    parser.add_argument("--deemphasis", choices=["off", "auto", "force"], default="off", help="IEC 60908 50/15us de-emphasis mode")
    parser.add_argument("--target-lufs", type=float, default=None, help="Target integrated LUFS normalization (e.g. -18.0)")
    parser.add_argument("--gain", type=float, default=0.0, help="Linear gain/attenuation in dB (e.g. -6.0 to avoid SDM saturation)")
    parser.add_argument("--workers", type=int, default=0, help="Parallel worker count (0 = Auto Multi-Core)")
    args = parser.parse_args(argv)

    custom_profile = load_sdm_profile(args.custom_sdm) if args.custom_sdm else None
    sdm_order = "custom" if custom_profile is not None else args.sdm_order
    if sdm_order == "custom" and custom_profile is None:
        parser.error("--sdm-order custom requires --custom-sdm <path.json>.")

    out_path = transcode_high_dsd_to_file(
        src_path=args.input,
        out_path=args.output,
        fmt=args.format,
        sdm_order=sdm_order,
        sdm_dither=args.sdm_dither,
        dsd_preset=args.dsd_preset,
        custom_profile=custom_profile,
        workers=args.workers,
        dc_block=args.dc_block,
        phase_invert=args.phase_invert,
        channel_map=args.channel_map,
        pre_sdm_limiter=args.pre_sdm_limiter,
        hdcd_mode=args.hdcd,
        deemphasis_mode=args.deemphasis,
        gain_db=args.gain,
        target_lufs=args.target_lufs,
    )
    sz_mb = os.path.getsize(out_path) / (1024 * 1024)
    print(f"Done: {out_path} ({sz_mb:.2f} MB)")


def _run_analyze(argv):
    parser = argparse.ArgumentParser(prog="main.py analyze", description="Analyze spectrum (0-120 kHz), waveform, and DR14 dynamics.")
    parser.add_argument("source", help="Input audio file or SACD .iso image")
    parser.add_argument("--area", type=int, default=0, help="ISO area index (default: 0)")
    parser.add_argument("--track", type=int, default=1, help="ISO 1-based track number (default: 1)")
    parser.add_argument("--png", default=None, help="Optional output PNG chart path")
    parser.add_argument("--overlay-sdm", action="store_true", help="Overlay 5th / 5th Gentle / 7th / 8th CLANS noise-shaping curves")
    parser.add_argument("--lpf", type=int, default=30000, help="Reference LPF marker frequency in Hz (default: 30000)")
    args = parser.parse_args(argv)

    lpf_hz = args.lpf or None
    if args.source.lower().endswith(".iso"):
        disc = inspect_sacd_iso(args.source)
        if not disc.areas or args.area >= len(disc.areas):
            parser.error(f"Invalid area index {args.area} for ISO.")
        area = disc.areas[args.area]
        trk_idx = args.track - 1
        if trk_idx < 0 or trk_idx >= len(area.tracks):
            parser.error(f"Invalid track number {args.track} for area '{area.name}'.")
        trk = area.tracks[trk_idx]
        tmp_dir = tempfile.mkdtemp(prefix="sacd_cli_spec_")
        try:
            dsf_path = os.path.join(tmp_dir, "track.dsf")
            frames, is_dst = _extract_raw_frames(disc, trk.start_lsn, trk.length_lsn)
            _produce_dsf_from_frames(frames, is_dst, area.channels, area.sample_rate, dsf_path, b"")
            analysis = compute_dsd_spectrum_and_waveform(dsf_path, title=trk.title, pcm_lpf_hz=lpf_hz)
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
    else:
        analysis = compute_file_analysis(args.source, title=os.path.basename(args.source), pcm_lpf_hz=lpf_hz)

    freqs = analysis.get("freqs_hz")
    mags = analysis.get("mag_db")
    ultra_db = -120.0
    if freqs is not None and mags is not None and len(freqs) > 0:
        mask = freqs >= 24000.0
        if mask.any():
            ultra_db = float(mags[mask].max())
    print(
        f"Analysis: {analysis.get('title', 'Track')}\n"
        f"  Sample Rate : {analysis.get('sample_rate', 0):,} Hz ({analysis.get('duration_sec', 0.0):.2f} s)\n"
        f"  Loudness    : {analysis.get('lufs', -70.0):.2f} LUFS (LRA {analysis.get('lra_lu', 0.0):.1f} LU)\n"
        f"  True Peak   : {analysis.get('true_peak_dbfs', -120.0):+.2f} dBTP\n"
        f"  TT-DR14     : DR{analysis.get('dr_score', 0.0):.1f}\n"
        f"  Crest Factor: {analysis.get('crest_db', 0.0):.2f} dB\n"
        f"  Ultrasonic  : {ultra_db:.1f} dB (peak >= 24 kHz)"
    )
    if args.png:
        curves = compute_sdm_comparison_curves() if args.overlay_sdm else None
        im = render_analysis_image(
            analysis,
            lpf_cutoff_hz=(args.lpf or 30000),
            overlay_curves=curves,
        )
        os.makedirs(os.path.dirname(os.path.abspath(args.png)), exist_ok=True)
        im.save(args.png, "PNG")
        print(f"Saved PNG chart to {args.png}")


def _run_lookup(argv):
    parser = argparse.ArgumentParser(prog="main.py lookup", description="Search MusicBrainz releases & Cover Art Archive metadata.")
    parser.add_argument("--album", default="", help="Album title query")
    parser.add_argument("--artist", default="", help="Artist query")
    parser.add_argument("--catalog", default="", help="Catalog number query")
    parser.add_argument("--isrc", default="", help="ISRC query")
    parser.add_argument("--limit", type=int, default=5, help="Maximum results")
    args = parser.parse_args(argv)

    releases = search_musicbrainz_releases(
        album=args.album,
        artist=args.artist,
        catalog=args.catalog,
        isrc=args.isrc,
        limit=args.limit,
    )
    if not releases:
        print("No matching MusicBrainz releases found.")
        return
    for r in releases:
        print(f"{r.get('date', '----'):10s} | {r.get('artist', ''):24s} | {r.get('title', ''):28s} | {r.get('catalog', ''):12s} | {r.get('mbid', '')}")


def _run_watch(argv):
    parser = argparse.ArgumentParser(prog="main.py watch", description="Monitor a folder for new SACD ISOs or album folders.")
    parser.add_argument("watch_dir", help="Directory to watch")
    parser.add_argument("--mode", choices=["auto", "extract", "author"], default="auto", help="Action mode")
    parser.add_argument("--format", default="dsf", help="Extract output format when auto-extracting ISOs")
    parser.add_argument("--interval", type=float, default=2.0, help="Polling interval in seconds")
    parser.add_argument("--once", action="store_true", help="Run a settled single-pass scan and exit")
    parser.add_argument("--dry-run", action="store_true", help="Detect and report ready items without running builds/extracts")
    parser.add_argument("--workers", type=int, default=0, help="Parallel worker count (0 = Auto Multi-Core)")
    args = parser.parse_args(argv)

    detected = []

    def _on_item(item_path: str, kind: str):
        detected.append((item_path, kind))
        print(f"[WATCH] Detected {kind}: {item_path}")
        if args.dry_run:
            return
        if kind == "iso" and args.mode in ("auto", "extract"):
            disc = inspect_sacd_iso(item_path)
            if disc.areas:
                out_dir = os.path.splitext(item_path)[0] + "_extracted"
                extract_sacd_tracks(disc=disc, area=disc.areas[0], tracks=disc.areas[0].tracks, output_dir=out_dir, fmt=args.format, workers=args.workers)
        elif kind in ("album_folder", "folder") and args.mode in ("auto", "author"):
            files = sorted(
                os.path.join(item_path, f)
                for f in os.listdir(item_path)
                if os.path.splitext(f)[1].lower() in (".dsf", ".dff", ".wv", ".flac", ".wav", ".aiff", ".aif", ".m4a")
            )
            if files:
                trks = [probe_dsd_track(f) for f in files]
                out_iso = os.path.join(os.path.dirname(item_path), f"{os.path.basename(item_path)}.iso")
                build_sacd_iso(tracks=trks, output_iso_path=out_iso, workers=args.workers)

    svc = WatchFolderService(args.watch_dir, on_item_ready=_on_item, poll_interval=args.interval, settle_checks=2)
    if args.once:
        svc.scan_once()
        svc.scan_once()
        print(f"Watch scan complete: {len(detected)} ready item(s).")
        return

    svc.start()
    print(f"Watching '{args.watch_dir}' (Ctrl+C to stop)...")
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        svc.stop()
        print("Stopped.")


def _run_check_tools(_argv):
    print(f"SACD Studio v{APP_VERSION} — Toolchain Diagnostics")
    print("-" * 78)
    for item in check_tools_status():
        print(f"  {item['name']:10s} | {item['status']:28s} | {item['path']}")


def _run_build(argv):
    parser = argparse.ArgumentParser(
        description="Build a Stereo, Multichannel, or Dual-Area SACD ISO from audio, .cue, or .iso files."
    )
    parser.add_argument("inputs", nargs="*", help="Input audio, .cue, or .iso files (auto-routed to Stereo or Multichannel)")
    parser.add_argument("--mch", nargs="+", default=[], help="Explicit Multichannel (4/5/6ch) input files for Area 2")
    parser.add_argument("-o", "--output", required=True, help="Output .iso file path")
    parser.add_argument("--title", default=None, help="Album title (defaults to embedded metadata)")
    parser.add_argument("--artist", default=None, help="Album artist (defaults to embedded metadata)")
    parser.add_argument("--year", type=int, default=None, help="Release year (defaults to embedded metadata)")
    parser.add_argument("--genre", default=None, help="Album genre (defaults to embedded metadata)")
    parser.add_argument("--publisher", default="", help="Album publisher")
    parser.add_argument("--copyright", dest="copyright_str", default="", help="Album copyright")
    parser.add_argument("--catalog", default="SACD-0001", help="Catalog number (max 16 chars)")
    parser.add_argument("--dst", action="store_true", help="Enable lossless DST compression (via cladst)")
    parser.add_argument("--sdm-order", choices=["5th", "5th_gentle", "7th", "8th", "custom"], default="5th", help="DSD sigma-delta modulator order")
    parser.add_argument("--custom-sdm", default=None, help="Path to custom SDM JSON coefficients profile")
    parser.add_argument("--sdm-dither", choices=["tpdf", "rpdf", "shaped", "none"], default="tpdf", help="SDM dither mode")
    parser.add_argument("--dsd-preset", choices=["fast", "balanced", "archival"], default="balanced", help="PCM/DSD128+ mastering filter quality")
    parser.add_argument("--auto-downmix", action="store_true", help="Auto-generate BS.775 Stereo 2.0 area from multichannel tracks")
    parser.add_argument("--dc-block", action="store_true", help="Apply 4 Hz DC offset blocker during PCM conversion")
    parser.add_argument("--phase-invert", action="store_true", help="Invert PCM polarity by 180 degrees during conversion")
    parser.add_argument("--channel-map", choices=["default", "swap_lr", "itu_to_smpte"], default="default", help="Channel remap preset")
    parser.add_argument("--pre-sdm-limiter", choices=["off", "soft_clip", "limiter", "sacd_safe"], default="off", help="Pre-SDM peak limiter/soft-clipper")
    parser.add_argument("--hdcd", choices=["off", "auto", "force"], default="off", help="HDCD 16-bit decode mode")
    parser.add_argument("--deemphasis", choices=["off", "auto", "force"], default="off", help="IEC 60908 50/15us de-emphasis mode")
    parser.add_argument("--target-lufs", type=float, default=None, help="Target integrated LUFS normalization (e.g. -18.0)")
    parser.add_argument("--lufs-mode", choices=["album", "track"], default="album", help="LUFS normalization scope (album preserves dynamics)")
    parser.add_argument("--gain", type=float, default=0.0, help="Uniform album gain/attenuation in dB (e.g. -6.0 to avoid SDM saturation)")
    parser.add_argument("--auto-headroom", action="store_true", help="Automatically attenuate entire album uniformly so loudest PCM peak stays <= -6.5 dBFS")
    parser.add_argument("--no-gapless", dest="gapless", action="store_false", default=True, help="Disable gapless frame/SDM continuity")
    parser.add_argument("--crossfade", type=float, default=0.0, help="Equal-power PCM crossfade duration in seconds")
    parser.add_argument("--workers", type=int, default=0, help="Parallel worker count (0 = Auto Multi-Core)")
    args = parser.parse_args(argv)

    if not args.inputs and not args.mch:
        parser.error("Provide at least one input file (positional or via --mch).")

    custom_profile = load_sdm_profile(args.custom_sdm) if args.custom_sdm else None
    sdm_order = "custom" if custom_profile is not None else args.sdm_order
    if sdm_order == "custom" and custom_profile is None:
        parser.error("--sdm-order custom requires --custom-sdm <path.json>.")

    primary_tracks = _probe_list(args.inputs)
    mch_tracks = _probe_list(args.mch)
    if not mch_tracks and any(t.channels > 2 for t in primary_tracks):
        stereo_only = [t for t in primary_tracks if t.channels == 2]
        mch_tracks = [t for t in primary_tracks if t.channels > 2]
        primary_tracks = stereo_only

    all_tracks = primary_tracks + mch_tracks
    album_title = args.title or next((t.album for t in all_tracks if t.album), "SACD Album")
    album_artist = args.artist or next((t.album_artist or t.artist for t in all_tracks if t.album_artist or t.artist), "Unknown Artist")
    year = args.year or next((t.year for t in all_tracks if t.year), 2026)
    genre = args.genre if args.genre is not None else next((t.genre for t in all_tracks if t.genre), "")

    mode_str = "DST-compressed" if args.dst else "Uncompressed DSD64"
    print(
        f"Building {mode_str} SACD ISO ({sdm_order}/{args.sdm_dither}, {args.dsd_preset}): "
        f"'{album_title}' by '{album_artist}' ({year}) -> {args.output}"
    )
    build_sacd_iso(
        tracks=primary_tracks if primary_tracks else None,
        mch_tracks=mch_tracks if mch_tracks else None,
        output_iso_path=args.output,
        album_title=album_title,
        album_artist=album_artist,
        catalog=args.catalog,
        year=year,
        genre=genre,
        publisher=args.publisher,
        copyright_str=args.copyright_str,
        use_dst=args.dst,
        progress_cb=lambda i, tot, msg: print(f"  [{i}/{tot}] {msg}"),
        gapless=args.gapless,
        crossfade_sec=args.crossfade,
        sdm_order=sdm_order,
        sdm_dither=args.sdm_dither,
        dsd_preset=args.dsd_preset,
        custom_profile=custom_profile,
        auto_stereo_downmix=args.auto_downmix,
        dc_block=args.dc_block,
        phase_invert=args.phase_invert,
        channel_map=args.channel_map,
        workers=args.workers,
        pre_sdm_limiter=args.pre_sdm_limiter,
        hdcd_mode=args.hdcd,
        deemphasis_mode=args.deemphasis,
        target_lufs=args.target_lufs,
        lufs_mode=args.lufs_mode,
        gain_db=args.gain,
        auto_headroom=args.auto_headroom,
    )
    print("Done.")


def _run_cd_export(argv):
    from sacd_studio.core.cd_exporter import export_files_to_redbook_cd

    parser = argparse.ArgumentParser(
        prog="main.py cd-export",
        description="Convert an SACD ISO, DSF/DFF/WV, or PCM files to Red Book Audio CD (16-bit / 44.1 kHz WAV + CUE).",
    )
    parser.add_argument("inputs", nargs="+", help="Input SACD .iso or audio files")
    parser.add_argument("-o", "--output", required=True, help="Output directory for Red Book WAV + CUE")
    parser.add_argument("--gain", type=float, default=6.0, help="SACD-to-CD gain boost in dB (default: +6.0)")
    parser.add_argument("--dither", choices=["tpdf", "tpdf_shaped", "none"], default="tpdf", help="16-bit dither mode")
    parser.add_argument("--clip-guard", choices=["auto_safe", "limiter", "soft_clip", "off"], default="auto_safe", help="True Peak clip guard mode")
    parser.add_argument("--no-cue", dest="cue", action="store_false", default=True, help="Skip writing .cue sheet")
    args = parser.parse_args(argv)

    res = export_files_to_redbook_cd(
        paths=args.inputs,
        output_dir=args.output,
        gain_db=args.gain,
        dither_mode=args.dither,
        clip_guard=args.clip_guard,
        generate_cue=args.cue,
        progress_cb=lambda i, tot, msg: print(f"  [{i}/{tot}] {msg}"),
    )
    print(
        f"Done: {len(res['wav_files'])} Red Book WAV track(s) "
        f"(gain {res['effective_gain_db']:+.2f} dB, album peak {res['album_true_peak_dbfs']:+.2f} dBTP, "
        f"{res['total_sectors']} CD sectors)"
    )
    if res.get("cue_path"):
        print(f"CUE : {res['cue_path']}")


def _run_burn_drives(_argv):
    from sacd_studio.services.disc_burner import check_burn_tools, list_optical_drives

    tools = check_burn_tools()
    print(f"Optical Burning Backend ({tools.get('os')}): {tools.get('summary')}")
    drives = list_optical_drives()
    if not drives:
        print("No optical drives detected.")
        return
    for d in drives:
        print(f"  - {d.display_label}")


def _run_compare_report(argv):
    parser = argparse.ArgumentParser(prog="main.py compare-report", description="Generate a Before vs. After spectral & quality comparison PNG.")
    parser.add_argument("source", help="Before / source audio file (e.g. FLAC/WAV)")
    parser.add_argument("target", help="After / processed audio file (e.g. DSF/FLAC)")
    parser.add_argument("-o", "--output", required=True, help="Output PNG report path")
    parser.add_argument("--max-sec", type=float, default=20.0, help="Analysis slice length in seconds (default: 20)")
    args = parser.parse_args(argv)
    from sacd_studio.dsp.comparison_report import generate_comparison_report

    res = generate_comparison_report(args.source, args.target, args.output, max_sec=args.max_sec)
    print(f"Saved comparison report to {res['output_png']}")


def _run_preflight(argv):
    parser = argparse.ArgumentParser(prog="main.py preflight", description="Run batch True-Peak, DC offset, clipping & LUFS pre-flight check.")
    parser.add_argument("inputs", nargs="+", help="Audio files to check")
    args = parser.parse_args(argv)
    from sacd_studio.dsp.preflight import format_preflight_report, run_tracks_preflight

    tracks = _probe_list(args.inputs)
    rep = run_tracks_preflight(tracks)
    print(format_preflight_report(rep))
    if not rep.passed:
        sys.exit(0)


def main():
    if len(sys.argv) <= 1:
        from sacd_studio.ui.main_window import launch_gui

        launch_gui()
        return

    cmd = sys.argv[1].lower()
    if cmd == "extract":
        _run_extract(sys.argv[2:])
    elif cmd == "inspect":
        _run_inspect(sys.argv[2:])
    elif cmd == "shrink":
        _run_shrink(sys.argv[2:])
    elif cmd == "edit-meta":
        _run_edit_meta(sys.argv[2:])
    elif cmd == "clean2048":
        _run_clean2048(sys.argv[2:])
    elif cmd == "transcode":
        _run_transcode(sys.argv[2:])
    elif cmd == "cd-export":
        _run_cd_export(sys.argv[2:])
    elif cmd == "burn-drives":
        _run_burn_drives(sys.argv[2:])
    elif cmd == "analyze":
        _run_analyze(sys.argv[2:])
    elif cmd == "compare-report":
        _run_compare_report(sys.argv[2:])
    elif cmd == "preflight":
        _run_preflight(sys.argv[2:])
    elif cmd == "lookup":
        _run_lookup(sys.argv[2:])
    elif cmd == "watch":
        _run_watch(sys.argv[2:])
    elif cmd == "check-tools":
        _run_check_tools(sys.argv[2:])
    elif cmd == "build":
        _run_build(sys.argv[2:])
    else:
        _run_build(sys.argv[1:])


if __name__ == "__main__":
    main()
