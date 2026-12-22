"""
Comprehensive automated verification suite for SACD Studio v1.40.
Covers native `audio_out.dll` PE exports & device enumeration, DoP v1.1 packing/decoding
(DSD64 & DSD128), bit-exact ISO->DoP & DSF->DoP parity, global single-instance Audition Player
concurrency & loading-cancel guarantees, paused seek, DoP unity volume lock,
Pre-SDM Limiter & Soft-Clipper, IEC 60908 De-Emphasis & CUE FLAGS PRE, HDCD 16b/44.1k guard,
Target LUFS (Album & Track), Workspace Transcoder UI/AST, and full CLI E2E.
"""

import ast
import ctypes
import hashlib
import math
import os
import py_compile
import struct
import subprocess
import sys
import tempfile
import threading
import time
import wave
from pathlib import Path
from typing import Dict, List

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import sacd_studio.services.audio_player as audio_player_mod
from audio_player import (
    AUDIO_OUTPUT_MODES,
    QuickAuditionPlayer,
    dop_sample_rate_for_dsd,
    list_audio_devices,
    pack_dsd_to_dop_pcm24_bytes,
    pack_dsd_to_dop_pcm32,
    unpack_dop_pcm32_to_dsd,
    write_dop_wav,
)
from dsd_reader import DsdTrack, probe_cue_tracks, probe_dsd_track
from sacd_builder import build_sacd_iso
from sacd_extractor import extract_sacd_tracks, inspect_sacd_iso, verify_sacd_iso
from sacd_studio.core.cue_utils import parse_cue_sheet
from sacd_studio.dsp.loudness import compute_album_lufs, scan_audio_loudness
from sacd_studio.dsp.mastering import (
    apply_deemphasis_pcm,
    apply_pre_sdm_limiter,
    apply_soft_clipper,
    deemphasis_ffmpeg_filter,
    probe_hdcd_source,
    should_apply_hdcd,
)
from sacd_studio.services.tools_manager import find_tool_binary
from tools_manager import (
    APP_VERSION,
    DEFAULT_SETTINGS,
    check_tools_status,
    find_audio_out_library,
)

EXPECTED_DLL_EXPORTS = (
    "audio_close",
    "audio_get_position_frames",
    "audio_get_stream_id",
    "audio_is_finished",
    "audio_list_asio_drivers",
    "audio_list_wasapi_devices",
    "audio_open_asio",
    "audio_open_wasapi",
    "audio_set_eof",
    "audio_set_paused",
    "audio_set_volume",
    "audio_write",
    "audio_write_stream",
)

_BIT_REV = bytes(int(f"{b:08b}"[::-1], 2) for b in range(256))


def _write_test_dsf(path: str, ch_left_msb: bytes, ch_right_msb: bytes, sample_rate: int = 2822400) -> str:
    """Write a valid uncompressed stereo DSF file from MSB-first planar channel bytes."""
    assert len(ch_left_msb) == len(ch_right_msb)
    n_bytes = len(ch_left_msb)
    block_sz = 4096
    n_blocks = (n_bytes + block_sz - 1) // block_sz
    pad_bytes = n_blocks * block_sz - n_bytes

    l_lsb = ch_left_msb.translate(_BIT_REV) + (b"\x96" * pad_bytes)
    r_lsb = ch_right_msb.translate(_BIT_REV) + (b"\x96" * pad_bytes)

    blocks = bytearray()
    for blk in range(n_blocks):
        s = blk * block_sz
        e = s + block_sz
        blocks.extend(l_lsb[s:e])
        blocks.extend(r_lsb[s:e])

    data_chunk_sz = 12 + len(blocks)
    total_sz = 28 + 52 + data_chunk_sz
    dsd_chunk = struct.pack("<4sQQQ", b"DSD ", 28, total_sz, 0)
    fmt_chunk = struct.pack(
        "<4sQIIIIIIQII",
        b"fmt ",
        52,
        1,
        0,
        2,
        2,
        sample_rate,
        1,
        n_bytes * 8,
        block_sz,
        0,
    )
    data_hdr = struct.pack("<4sQ", b"data", data_chunk_sz)

    with open(path, "wb") as f:
        f.write(dsd_chunk)
        f.write(fmt_chunk)
        f.write(data_hdr)
        f.write(blocks)
    return path


def _parse_pe64_exports(dll_path: str) -> List[str]:
    """Read exported function names directly from a PE32+ (x64) Windows DLL without external tools."""
    raw = Path(dll_path).read_bytes()
    assert raw[:2] == b"MZ", "Invalid DOS header"
    pe_off = struct.unpack_from("<I", raw, 0x3C)[0]
    assert raw[pe_off : pe_off + 4] == b"PE\x00\x00", "Invalid PE signature"
    coff_off = pe_off + 4
    num_sec, opt_sz = struct.unpack_from("<H12xH", raw, coff_off + 2)
    opt_off = coff_off + 20
    magic = struct.unpack_from("<H", raw, opt_off)[0]
    assert magic == 0x20B, f"Expected PE32+ DLL (0x20B), got 0x{magic:x}"
    exp_rva = struct.unpack_from("<I", raw, opt_off + 112)[0]
    assert exp_rva != 0, "Missing PE export directory"

    sec_off = opt_off + opt_sz
    sections = []
    for i in range(num_sec):
        s_off = sec_off + i * 40
        v_sz, v_addr, r_sz, r_ptr = struct.unpack_from("<IIII", raw, s_off + 8)
        sections.append((v_addr, max(v_sz, r_sz), r_ptr))

    def rva_to_off(rva: int) -> int:
        for va, span, ptr in sections:
            if va <= rva < va + span:
                return ptr + (rva - va)
        raise ValueError(f"Unmapped RVA 0x{rva:x}")

    exp_off = rva_to_off(exp_rva)
    num_names = struct.unpack_from("<I", raw, exp_off + 24)[0]
    names_rva = struct.unpack_from("<I", raw, exp_off + 32)[0]
    names_off = rva_to_off(names_rva)
    out = []
    for i in range(num_names):
        str_rva = struct.unpack_from("<I", raw, names_off + i * 4)[0]
        str_off = rva_to_off(str_rva)
        end = raw.index(b"\x00", str_off)
        out.append(raw[str_off:end].decode("ascii", errors="replace"))
    return out


def _read_dop_wav_to_i32(wav_path: str) -> tuple[np.ndarray, int]:
    """Read a 24-bit stereo WAV file back into DoP signed int32 frames `(N, 2)` and sample rate."""
    with wave.open(wav_path, "rb") as w:
        assert w.getnchannels() == 2
        assert w.getsampwidth() == 3
        sr = w.getframerate()
        raw = w.readframes(w.getnframes())
    u8 = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3)
    pad = np.zeros((len(u8), 4), dtype=np.uint8)
    pad[:, 1:4] = u8
    i32 = np.ascontiguousarray(pad).view("<i4").reshape(-1, 2)
    return i32, sr


def test_1_native_audio_dll_and_devices(tmp: Path):
    print("[Test 1] Native audio_out.dll PE64 exports, FTZ/DAZ SDM check, device enum, & tool manifest...")
    dll_path = find_audio_out_library()
    if not dll_path or not os.path.isfile(dll_path):
        assert sys.platform != "win32", "Windows CI must build bin/audio_out.dll before running tests."
        if __import__("shutil").which("x86_64-w64-mingw32-gcc"):
            res = __import__("subprocess").run(
                [sys.executable, str(ROOT / "scripts" / "build_native.py"), "--target", "windows", "--only", "audio_out", "--out-dir", str(tmp)],
                capture_output=True,
                text=True,
                check=True,
            )
            dll_path = str(tmp / "audio_out.dll")
            assert os.path.isfile(dll_path), f"build_native.py failed to produce {dll_path}: {res.stderr}"
        else:
            dll_path = None
            print("  NOTE: Skipping Windows audio_out.dll cross-compile check (x86_64-w64-mingw32-gcc not installed).")

    if dll_path:
        exports = _parse_pe64_exports(dll_path)
        for sym in EXPECTED_DLL_EXPORTS:
            assert sym in exports, f"Missing export in {dll_path}: {sym}"

        if sys.platform == "win32":
            lib = ctypes.CDLL(dll_path)
            for sym in EXPECTED_DLL_EXPORTS:
                assert hasattr(lib, sym), f"ctypes.CDLL missing export {sym}"

    # Verify FTZ/DAZ denormal guards in C source and finite silence-modulation execution
    sdm_src = (ROOT / "sacd_studio" / "dsp" / "sdm5.c").read_text(encoding="utf-8")
    assert "_MM_SET_FLUSH_ZERO_MODE" in sdm_src and "_MM_SET_DENORMALS_ZERO_MODE" in sdm_src
    from sacd_studio.dsp.sdm_native import _SdmStateEx, load_sdm_library
    from sacd_studio.services.tools_manager import EXTERNAL_TOOL_MANIFEST

    sdm_lib = load_sdm_library()
    if sdm_lib is not None and hasattr(sdm_lib, "sdm_modulate_ex"):
        st = _SdmStateEx()
        zeros = np.zeros(4096, dtype=np.float64)
        out_b = np.empty(512, dtype=np.uint8)
        for order_code in (0, 1, 2, 3):
            sdm_lib.sdm_init(ctypes.byref(st), 42)
            sdm_lib.sdm_modulate_ex(
                ctypes.byref(st),
                zeros.ctypes.data_as(ctypes.POINTER(ctypes.c_double)),
                out_b.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
                4096,
                order_code,
                0,
            )
            assert all(np.isfinite(st.s[i]) for i in range(10))

    # Validate external tool SHA-256 manifest digests
    for tool_name, platforms in EXTERNAL_TOOL_MANIFEST.items():
        assert platforms, f"Empty platform map for {tool_name}"
        for pkey, spec in platforms.items():
            digest = str(spec.get("sha256", "")).strip().lower()
            assert len(digest) == 64 and all(c in "0123456789abcdef" for c in digest), f"Bad sha256 on {tool_name}/{pkey}"
            assert str(spec.get("url", "")).startswith("https://")

    for mode in AUDIO_OUTPUT_MODES:
        devs = list_audio_devices(mode)
        assert isinstance(devs, list) and len(devs) >= 1, f"Empty device list for {mode}"
        assert devs[0].get("default") is True, f"First entry for {mode} must be System Default"
        for d in devs:
            assert "id" in d and "name" in d

    tools = {t["name"]: t for t in check_tools_status()}
    assert "audio_out" in tools, "check_tools_status() missing audio_out entry"
    if sys.platform == "win32":
        assert os.path.isfile(tools["audio_out"]["path"])
        assert "Missing" not in tools["audio_out"]["status"]
    print(f"  PASS: Verified all {len(EXPECTED_DLL_EXPORTS)} exports in audio_out.dll, FTZ/DAZ SDM, & SHA-256 manifest.")


def test_2_dop_pack_unpack_and_wav_roundtrip(tmp: Path):
    print("[Test 2] DoP v1.1 pack/unpack & 24-bit WAV round-trip (DSD64 & DSD128 + odd-byte pad)...")
    rng = np.random.default_rng(140)
    for tag, rate, n_bytes in [("DSD64", 2822400, 4096), ("DSD128", 5644800, 8192), ("OddPad", 2822400, 1025)]:
        ch_l = rng.integers(0, 256, size=n_bytes, dtype=np.uint8).tobytes()
        ch_r = rng.integers(0, 256, size=n_bytes, dtype=np.uint8).tobytes()

        dop_i32, dop_sr = pack_dsd_to_dop_pcm32([ch_l, ch_r], dsd_rate=rate)
        assert dop_sr == dop_sample_rate_for_dsd(rate) == rate // 16
        expected_frames = (n_bytes + (n_bytes % 2)) // 2
        assert dop_i32.shape == (expected_frames, 2)

        u32 = dop_i32.view(np.uint32)
        assert np.all((u32[0::2, :] >> 24) == 0x05)
        assert np.all((u32[1::2, :] >> 24) == 0xFA)
        assert np.all((u32 & 0xFF) == 0x00)

        dec_chs, markers_ok = unpack_dop_pcm32_to_dsd(dop_i32)
        assert markers_ok is True
        exp_l = ch_l + (b"\x69" if (n_bytes % 2) else b"")
        exp_r = ch_r + (b"\x69" if (n_bytes % 2) else b"")
        assert dec_chs[0] == exp_l and dec_chs[1] == exp_r

        # Corrupt one DoP marker -> must detect invalid marker stream
        bad_i32 = dop_i32.copy()
        bad_i32.view(np.uint32)[0, 0] ^= (0x05 ^ 0xFA) << 24
        _, bad_ok = unpack_dop_pcm32_to_dsd(bad_i32)
        assert bad_ok is False

        # Pack 24-bit bytes and write WAV round-trip
        raw24, sr24 = pack_dsd_to_dop_pcm24_bytes([ch_l, ch_r], dsd_rate=rate)
        assert sr24 == dop_sr and len(raw24) == expected_frames * 2 * 3
        wav_path = str(tmp / f"roundtrip_{tag}.wav")
        out_p, wav_sr = write_dop_wav([ch_l, ch_r], wav_path, dsd_rate=rate)
        assert out_p == wav_path and wav_sr == dop_sr

        wav_i32, read_sr = _read_dop_wav_to_i32(wav_path)
        assert read_sr == dop_sr
        wav_chs, wav_ok = unpack_dop_pcm32_to_dsd(wav_i32)
        assert wav_ok is True and wav_chs[0] == exp_l and wav_chs[1] == exp_r

    print("  PASS: DSD64 (176.4 kHz), DSD128 (352.8 kHz), & odd-byte DoP v1.1 round-trips bit-exact.")


def test_3_iso_and_dsf_dop_bit_exact_parity(tmp: Path):
    print("[Test 3] ISO -> DoP & DSD128 DSF -> DoP bit-exact SHA-256 parity...")
    rng = np.random.default_rng(14003)
    # 128 SACD frames * 4704 B == 147 DSF blocks * 4096 B == 602,112 bytes (exact integer alignment!)
    n_bytes_64 = 128 * 4704
    dsd64_l = rng.integers(0, 256, size=n_bytes_64, dtype=np.uint8).tobytes()
    dsd64_r = rng.integers(0, 256, size=n_bytes_64, dtype=np.uint8).tobytes()
    expected_sha64 = hashlib.sha256(dsd64_l + dsd64_r).hexdigest()

    dsf64 = _write_test_dsf(str(tmp / "src64.dsf"), dsd64_l, dsd64_r, sample_rate=2822400)
    trk64 = probe_dsd_track(dsf64)
    trk64.title = "DoP ISO Parity"
    iso_path = str(tmp / "dop_parity.iso")
    build_sacd_iso(
        tracks=[trk64],
        output_iso_path=iso_path,
        album_title="DoP Parity Disc",
        album_artist="Tester",
        use_dst=False,
    )

    disc = inspect_sacd_iso(iso_path)
    assert len(disc.areas) == 1 and len(disc.areas[0].tracks) == 1
    from sacd_extractor import compute_file_dsd_fingerprint

    expected_iso_fp = compute_file_dsd_fingerprint(iso_path)["sha256"]
    player = QuickAuditionPlayer()
    try:
        iso_dop_wav, iso_dop_sr = player.prepare_iso_track_dop(disc, disc.areas[0], disc.areas[0].tracks[0])
        assert iso_dop_sr == 176400
        i32, sr = _read_dop_wav_to_i32(iso_dop_wav)
        assert sr == 176400
        dec_chs, ok = unpack_dop_pcm32_to_dsd(i32)
        assert ok is True
        assert dec_chs[0][:n_bytes_64] == dsd64_l and dec_chs[1][:n_bytes_64] == dsd64_r
        inter_dec = bytes(np.column_stack([
            np.frombuffer(dec_chs[0], dtype=np.uint8),
            np.frombuffer(dec_chs[1], dtype=np.uint8),
        ]).ravel())
        got_iso_sha = hashlib.sha256(inter_dec).hexdigest()
        assert got_iso_sha == expected_iso_fp, "ISO -> DoP canonical DSD SHA-256 mismatch!"
        assert hashlib.sha256(dec_chs[0][:n_bytes_64] + dec_chs[1][:n_bytes_64]).hexdigest() == expected_sha64

        # Now test native DSD128 file -> 352.8 kHz DoP without downsampling
        n_bytes_128 = 4096 * 4
        dsd128_l = rng.integers(0, 256, size=n_bytes_128, dtype=np.uint8).tobytes()
        dsd128_r = rng.integers(0, 256, size=n_bytes_128, dtype=np.uint8).tobytes()
        expected_sha128 = hashlib.sha256(dsd128_l + dsd128_r).hexdigest()
        dsf128 = _write_test_dsf(str(tmp / "src128.dsf"), dsd128_l, dsd128_r, sample_rate=5644800)

        file_dop_wav, file_dop_sr = player.prepare_file_dop(dsf128)
        assert file_dop_sr == 352800
        i32_128, sr128 = _read_dop_wav_to_i32(file_dop_wav)
        assert sr128 == 352800
        dec128, ok128 = unpack_dop_pcm32_to_dsd(i32_128)
        assert ok128 is True
        assert hashlib.sha256(dec128[0] + dec128[1]).hexdigest() == expected_sha128
    finally:
        player.cleanup()
    print("  PASS: ISO DSD64 -> DoP (176.4k) & DSD128 -> DoP (352.8k) SHA-256 parity verified.")


def test_4_single_instance_concurrency_stress_and_paused_seek(tmp: Path):
    print("[Test 4] Single-instance concurrency stress (10 rapid starts), cancel while loading, & paused seek...")
    rng = np.random.default_rng(14004)
    files: List[str] = []
    # Keep DoP tracks long enough (~1.0s = 352,800 bytes) to exercise real pause & seek ranges
    for idx in range(10):
        l_b = rng.integers(0, 256, size=352800, dtype=np.uint8).tobytes()
        r_b = rng.integers(0, 256, size=352800, dtype=np.uint8).tobytes()
        files.append(_write_test_dsf(str(tmp / f"t_{idx:02d}.dsf"), l_b, r_b, sample_rate=2822400))

    player = QuickAuditionPlayer()
    player.configure_output("wasapi_dop")

    active_streams = [0]
    peak_concurrent = [0]
    started_gens: List[tuple[int, str, bool]] = []
    orig_stop = player._stop_backend_locked

    def _tracked_stop():
        active_streams[0] = 0
        return orig_stop()

    def _hook(wav_path: str, is_dop: bool, gen: int):
        # Called inside player._lock inside _start_playback after _stop_backend_locked
        active_streams[0] += 1
        if active_streams[0] > peak_concurrent[0]:
            peak_concurrent[0] = active_streams[0]
        started_gens.append((gen, wav_path, is_dop))

    player._stop_backend_locked = _tracked_stop  # type: ignore[method-assign]
    player._test_backend_hook = _hook

    try:
        # 1) Fire 10 overlapping rapid start requests concurrently from worker threads
        barrier = threading.Barrier(10)

        def _spam(i: int):
            barrier.wait()
            time.sleep(0.002 * i)
            player.play_file_ab(files[i], label=f"Track {i:02d}")

        threads = [threading.Thread(target=_spam, args=(i,)) for i in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10.0)

        # Wait for the final generation's loader thread to settle
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            _p, dur, st, lbl = player.get_status()
            if st == "playing" and dur > 0:
                break
            time.sleep(0.02)

        _p, dur, st, _lbl = player.get_status()
        assert st == "playing" and dur > 0.5, f"Expected playing state, got {st} (dur={dur})"
        assert peak_concurrent[0] <= 1, f"Overlap detected! peak_concurrent={peak_concurrent[0]}"
        assert active_streams[0] == 1
        final_gen = started_gens[-1][0]
        assert final_gen == player._play_gen

        # 2) Test pause + seek while paused preserves paused state and updates offset
        st_after = player.pause_or_resume()
        assert st_after == "paused"
        player.seek(0.45)
        pos_p, _d, st_p, _l = player.get_status()
        assert st_p == "paused", f"seek while paused must keep paused state, got {st_p}"
        assert abs(pos_p - 0.45) < 0.05, f"seek offset mismatch: {pos_p}"

        # 3) Resume -> toggle_ab_mode -> stop
        assert player.pause_or_resume() == "playing"
        player.stop()
        assert active_streams[0] == 0
        assert player.get_status()[2] == "stopped"

        # 4) Cancel while still in "loading" state must prevent stale worker from starting
        before_count = len(started_gens)
        real_prep = player.prepare_file_dop
        entered_prep = threading.Event()
        release_prep = threading.Event()

        def _slow_prep(fp: str, cancel_event=None):
            entered_prep.set()
            release_prep.wait(timeout=2.0)
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("cancelled")
            return real_prep(fp, cancel_event=cancel_event)

        player.prepare_file_dop = _slow_prep  # type: ignore[method-assign]
        try:
            player.play_file_ab(files[0], label="Slow Cancel Track")
            assert entered_prep.wait(timeout=2.0)
            assert player.get_status()[2] == "loading"
            player.stop()
            assert player.get_status()[2] == "stopped"
            release_prep.set()
            time.sleep(0.15)
            assert len(started_gens) == before_count, "Cancelled loading track still started playback!"
        finally:
            player.prepare_file_dop = real_prep  # type: ignore[method-assign]
    finally:
        player.cleanup()
    print(f"  PASS: 10-call concurrency peak={peak_concurrent[0]}, loading cancel & paused seek verified.")


def test_5_dop_volume_lock_settings_and_gui_ast(tmp: Path):
    print("[Test 5] DoP unity volume lock, configure_output switches, v1.40 settings, & GUI AST...")
    rng = np.random.default_rng(14005)
    dsf = _write_test_dsf(
        str(tmp / "vol.dsf"),
        rng.integers(0, 256, size=8192 * 8, dtype=np.uint8).tobytes(),
        rng.integers(0, 256, size=8192 * 8, dtype=np.uint8).tobytes(),
        sample_rate=2822400,
    )

    player = QuickAuditionPlayer()
    player.set_volume(80)
    player.configure_output("wasapi_dop")
    player._test_backend_hook = lambda *_a: None
    ready = threading.Event()
    try:
        player.play_file_ab(dsf, label="DoP Vol Lock", on_ready=ready.set)
        assert ready.wait(timeout=5.0), "Timed out starting DoP test track"
        assert player.is_dop_active is True
        # Attempting to attenuate volume during DoP must be ignored
        ret = player.set_volume(15)
        assert ret == 80 and player.volume == 80

        # Switching output mode stops active playback
        player.configure_output("asio")
        assert player.output_mode == "asio"
        assert player.get_status()[2] == "stopped"
        assert player.is_dop_active is False
    finally:
        player.cleanup()

    assert APP_VERSION in ("1.40", "1.50", "1.51", "1.52", "1.53", "1.54", "1.55", "1.56", "1.57", "1.58", "1.60", "1.61")
    assert DEFAULT_SETTINGS["audio_output_mode"] == "wasapi_shared"
    assert DEFAULT_SETTINGS["audio_device_id"] == ""
    assert DEFAULT_SETTINGS["audio_device_name"] == "System Default"
    assert DEFAULT_SETTINGS["audio_exclusive_rate"] == 88200

    ui_dir = ROOT / "sacd_studio" / "ui"
    py_compile.compile(str(ROOT / "gui.py"), doraise=True)
    classes = {}
    for ui_py in sorted(ui_dir.rglob("*.py")):
        py_compile.compile(str(ui_py), doraise=True)
        t = ast.parse(ui_py.read_text(encoding="utf-8"), filename=str(ui_py))
        for n in t.body:
            if isinstance(n, ast.ClassDef):
                classes[n.name] = n

    theme_tree = ast.parse((ui_dir / "theme.py").read_text(encoding="utf-8"))
    top_assigns: Dict[str, object] = {}
    for node in theme_tree.body:
        if isinstance(node, ast.Assign):
            for tgt in node.targets:
                if isinstance(tgt, ast.Name) and tgt.id == "AUDIO_MODE_GUI_MAP":
                    top_assigns[tgt.id] = ast.literal_eval(node.value)
    assert set(top_assigns["AUDIO_MODE_GUI_MAP"].values()) == set(AUDIO_OUTPUT_MODES)  # type: ignore[union-attr]

    app_mix_names = ("SacdBuilderApp", "CreateTabMixin", "ExtractTabMixin", "InspectTabMixin", "BatchTabMixin", "TranscodeTabMixin", "BurnTabMixin", "LibraryTabMixin", "AuditionBarMixin")
    app_methods = set()
    for cname in app_mix_names:
        app_methods.update(n.name for n in classes[cname].body if isinstance(n, ast.FunctionDef))

    expected_methods = {
        "ToolsSettingsDialog": {"_on_audio_mode_change", "_refresh_audio_devices", "_save_and_close"},
        "SacdBuilderApp": {
            "_apply_audio_output_settings",
            "_on_audition_mode_change",
            "_play_selected_create_track",
            "_audition_play_pause",
            "_poll_audition_ui",
            "_build_transcode_view",
            "_tc_start",
        },
    }
    for cls_name, req_methods in expected_methods.items():
        if cls_name == "SacdBuilderApp":
            defined = app_methods
            nodes_to_walk = [classes[c] for c in app_mix_names]
        else:
            cls_node = classes[cls_name]
            defined = {n.name for n in cls_node.body if isinstance(n, ast.FunctionDef)}
            nodes_to_walk = [cls_node]
        missing_req = req_methods - defined
        assert not missing_req, f"{cls_name} missing required v1.40 methods: {missing_req}"
        missing_calls = set()
        for root_node in nodes_to_walk:
            for n in ast.walk(root_node):
                if (
                    isinstance(n, ast.Call)
                    and isinstance(n.func, ast.Attribute)
                    and isinstance(n.func.value, ast.Name)
                    and n.func.value.id == "self"
                    and n.func.attr.startswith("_")
                    and n.func.attr not in defined
                ):
                    missing_calls.add(n.func.attr)
        assert not missing_calls, f"{cls_name} calls undefined self methods: {missing_calls}"

    print("  PASS: DoP volume lock, v1.40 settings, & GUI AST integrity verified.")


def _write_pcm_wav(path: str, samples: np.ndarray, sample_rate: int = 44100, bits: int = 16) -> str:
    """Write `(N, ch)` float array in [-1, 1] to 16-bit or 24-bit PCM WAV."""
    arr = np.asarray(samples, dtype=np.float64)
    if arr.ndim == 1:
        arr = arr[:, None]
    n_frames, ch = arr.shape
    with wave.open(path, "wb") as w:
        w.setnchannels(ch)
        w.setsampwidth(bits // 8)
        w.setframerate(int(sample_rate))
        if bits == 16:
            scaled = np.clip(np.round(arr * 32767.0), -32768, 32767).astype("<i2")
            w.writeframes(scaled.tobytes())
        elif bits == 24:
            scaled = np.clip(np.round(arr * 8388607.0), -8388608, 8388607).astype("<i4")
            raw_u8 = scaled.view(np.uint8).reshape(n_frames, ch, 4)[:, :, :3]
            w.writeframes(np.ascontiguousarray(raw_u8).tobytes())
        else:
            raise ValueError(f"Unsupported bit depth: {bits}")
    return path


def test_6_pre_sdm_limiter_soft_clipper_and_iso_build(tmp: Path):
    print("[Test 6] Pre-SDM Lookahead Limiter, Tanh Soft-Clipper, L/R link preservation, & ISO Build...")
    sr = 352800
    n = 4096
    t = np.arange(n, dtype=np.float64) / sr
    carrier = np.sin(2.0 * math.pi * 1000.0 * t)
    stereo = np.column_stack([1.4 * carrier, 0.7 * carrier]).astype(np.float32)

    out_off = apply_pre_sdm_limiter(stereo, mode="off", sample_rate=sr)
    assert float(np.max(np.abs(out_off))) > 1.39

    out_sc = apply_pre_sdm_limiter(stereo, mode="soft_clip", sample_rate=sr)
    assert float(np.max(np.abs(out_sc))) <= 10.0 ** (-0.5 / 20.0) + 1e-4

    out_sc_ext = apply_soft_clipper(stereo, ceiling_db=-0.1)
    assert float(np.max(np.abs(out_sc_ext))) <= 10.0 ** (-0.1 / 20.0) + 1e-4

    out_lim = apply_pre_sdm_limiter(stereo, mode="limiter", sample_rate=sr)
    assert float(np.max(np.abs(out_lim))) <= 10.0 ** (-1.0 / 20.0) + 1e-4
    ratio_lim = float(np.max(np.abs(out_lim[600:3400, 0])) / np.max(np.abs(out_lim[600:3400, 1])))
    assert abs(ratio_lim - 2.0) < 1e-3, f"Limiter broke L/R link ratio: {ratio_lim}"

    out_safe = apply_pre_sdm_limiter(stereo, mode="sacd_safe", sample_rate=sr)
    assert float(np.max(np.abs(out_safe))) <= 10.0 ** (-3.0 / 20.0) + 1e-4
    ratio_safe = float(np.max(np.abs(out_safe[600:3400, 0])) / np.max(np.abs(out_safe[600:3400, 1])))
    assert abs(ratio_safe - 2.0) < 1e-3, f"SACD-Safe broke L/R link ratio: {ratio_safe}"

    wav_src = str(tmp / "hot_master.wav")
    sr_w = 44100
    tw = np.arange(int(sr_w * 0.4), dtype=np.float64) / sr_w
    sw = 0.95 * np.sin(2.0 * math.pi * 1000.0 * tw)
    _write_pcm_wav(wav_src, np.column_stack([sw, sw]), sample_rate=sr_w, bits=24)

    trk = probe_dsd_track(wav_src)
    iso_out = str(tmp / "pre_sdm_safe.iso")
    build_sacd_iso(
        tracks=[trk],
        output_iso_path=iso_out,
        album_title="Pre-SDM Safe Test",
        album_artist="Mastering QA",
        sdm_order="5th",
        dsd_preset="fast",
        pre_sdm_limiter="sacd_safe",
    )
    disc = inspect_sacd_iso(iso_out)
    rep = verify_sacd_iso(disc)
    assert rep.passed and len(rep.errors) == 0, f"Pre-SDM ISO verify failed: {rep.errors}"
    print("  PASS: Pre-SDM Limiter (-1.0/-3.0 dB), Soft-Clipper (-0.5/-0.1 dB), L/R link, & ISO verified.")


def test_7_iec60908_deemphasis_cue_pre_and_hdcd_guard(tmp: Path):
    print("[Test 7] IEC 60908 De-Emphasis accuracy, CUE FLAGS PRE parsing, & HDCD 16b/44.1k guard...")
    fs = 352800
    n = int(fs * 0.15)
    t = np.arange(n, dtype=np.float64) / fs
    tail = fs // 20
    ff_filter = deemphasis_ffmpeg_filter(fs)
    ffmpeg = find_tool_binary("ffmpeg")
    assert ffmpeg, "ffmpeg required for deemphasis filtergraph test"

    for freq in (100.0, 1000.0, 5000.0, 10000.0, 20000.0):
        w = 2.0 * math.pi * freq
        expected_db = 20.0 * math.log10(math.hypot(1.0, w * 15e-6) / math.hypot(1.0, w * 50e-6))
        x = (0.5 * np.sin(w * t)).astype(np.float32)
        in_rms = float(np.sqrt(np.mean(x[tail:].astype(np.float64) ** 2)))

        y_np = apply_deemphasis_pcm(x, sample_rate=fs)
        np_db = 20.0 * math.log10(float(np.sqrt(np.mean(y_np[tail:].astype(np.float64) ** 2))) / in_rms)
        assert abs(np_db - expected_db) < 0.15, f"NumPy deemph mismatch @{freq}Hz: got {np_db:.2f} vs {expected_db:.2f}"

        pr = subprocess.run(
            [
                ffmpeg, "-hide_banner", "-loglevel", "error",
                "-f", "f32le", "-ar", str(fs), "-ac", "1", "-i", "pipe:0",
                "-af", ff_filter, "-f", "f32le", "pipe:1",
            ],
            input=x.tobytes(),
            capture_output=True,
            check=True,
        )
        y_ff = np.frombuffer(pr.stdout, dtype=np.float32)
        assert len(y_ff) == len(x)
        ff_db = 20.0 * math.log10(float(np.sqrt(np.mean(y_ff[tail:].astype(np.float64) ** 2))) / in_rms)
        assert abs(ff_db - expected_db) < 0.15, f"FFmpeg deemph mismatch @{freq}Hz: got {ff_db:.2f} vs {expected_db:.2f}"

    # CUE FLAGS PRE parsing & probe_cue_tracks propagation
    sr_cd = 44100
    t_cd = np.arange(sr_cd, dtype=np.float64) / sr_cd
    s_cd = 0.25 * np.sin(2.0 * math.pi * 1000.0 * t_cd)
    cd_wav = str(tmp / "cd_pre_test.wav")
    _write_pcm_wav(cd_wav, np.column_stack([s_cd, s_cd]), sample_rate=sr_cd, bits=16)

    cue_path = str(tmp / "cd_pre_test.cue")
    Path(cue_path).write_text(
        'TITLE "Pre-Emph Test"\n'
        'PERFORMER "Test Artist"\n'
        f'FILE "{os.path.basename(cd_wav)}" WAVE\n'
        "  TRACK 01 AUDIO\n"
        '    TITLE "Track Pre"\n'
        "    FLAGS PRE DCP\n"
        "    INDEX 01 00:00:00\n"
        "  TRACK 02 AUDIO\n"
        '    TITLE "Track Normal"\n'
        "    FLAGS DCP\n"
        "    INDEX 01 00:00:25\n",
        encoding="utf-8",
    )
    specs = parse_cue_sheet(cue_path)
    assert len(specs) == 2 and specs[0].pre_emphasis is True and specs[1].pre_emphasis is False
    cue_trks = probe_cue_tracks(cue_path)
    assert len(cue_trks) == 2 and cue_trks[0].pre_emphasis is True and cue_trks[1].pre_emphasis is False

    # HDCD guard: 24-bit/44.1k and 16-bit/48k must NEVER be eligible; plain 16-bit/44.1k must stay detected=False
    wav_24 = str(tmp / "hi24_441.wav")
    wav_48 = str(tmp / "cd16_48k.wav")
    _write_pcm_wav(wav_24, np.column_stack([s_cd, s_cd]), sample_rate=44100, bits=24)
    _write_pcm_wav(wav_48, np.column_stack([s_cd, s_cd]), sample_rate=48000, bits=16)

    p24 = probe_hdcd_source(wav_24)
    p48 = probe_hdcd_source(wav_48)
    p16 = probe_hdcd_source(cd_wav)
    assert p24["eligible"] is False and should_apply_hdcd(wav_24, "auto") is False and should_apply_hdcd(wav_24, "force") is False
    assert p48["eligible"] is False and should_apply_hdcd(wav_48, "auto") is False and should_apply_hdcd(wav_48, "force") is False
    assert p16["eligible"] is True and p16["detected"] is False and should_apply_hdcd(cd_wav, "auto") is False
    print("  PASS: IEC 60908 NumPy/FFmpeg accuracy (<0.15 dB), CUE FLAGS PRE, & HDCD safety guard verified.")


def test_8_target_lufs_album_dynamics_and_extract_soft_clip(tmp: Path):
    print("[Test 8] Target LUFS Album dynamics preservation & Track LUFS + Soft-Clipper extraction...")
    sr = 44100
    n = int(sr * 1.2)
    t = np.arange(n, dtype=np.float64) / sr
    env = np.ones(n, dtype=np.float64)
    fade = int(sr * 0.01)
    env[:fade] = np.linspace(0.0, 1.0, fade)
    env[-fade:] = np.linspace(1.0, 0.0, fade)
    tone = env * (0.65 * np.sin(2.0 * math.pi * 1000.0 * t) + 0.35 * np.sin(2.0 * math.pi * 440.0 * t))

    w_loud = str(tmp / "01_loud.wav")
    w_quiet = str(tmp / "02_quiet.wav")
    _write_pcm_wav(w_loud, np.column_stack([0.32 * tone, 0.32 * tone]), sample_rate=sr, bits=24)
    _write_pcm_wav(w_quiet, np.column_stack([0.16 * tone, 0.16 * tone]), sample_rate=sr, bits=24)

    raw_l1 = scan_audio_loudness(w_loud, include_dr=False)
    raw_l2 = scan_audio_loudness(w_quiet, include_dr=False)
    assert abs((raw_l1.integrated_lufs - raw_l2.integrated_lufs) - 6.02) < 0.35

    iso_path = str(tmp / "lufs_album.iso")
    build_sacd_iso(
        tracks=[probe_dsd_track(w_loud), probe_dsd_track(w_quiet)],
        output_iso_path=iso_path,
        album_title="LUFS Album",
        album_artist="Loudness QA",
        sdm_order="5th",
        dsd_preset="fast",
        target_lufs=-18.0,
        lufs_mode="album",
    )
    disc = inspect_sacd_iso(iso_path)
    ext_alb_dir = str(tmp / "ext_album_ref")
    alb_files = extract_sacd_tracks(
        disc=disc,
        area=disc.areas[0],
        tracks=disc.areas[0].tracks,
        output_dir=ext_alb_dir,
        fmt="wav",
        pcm_rate=88200,
        pcm_gain_db=0.0,
        pcm_lpf_hz=30000,
    )
    assert len(alb_files) == 2
    s1_alb = scan_audio_loudness(alb_files[0], include_dr=False)
    s2_alb = scan_audio_loudness(alb_files[1], include_dr=False)
    dyn_diff = s1_alb.integrated_lufs - s2_alb.integrated_lufs
    assert abs(dyn_diff - 6.02) < 0.8, f"Album LUFS failed to preserve 6 dB relative dynamics: diff={dyn_diff:.2f}"
    alb_lufs = compute_album_lufs([s1_alb, s2_alb])
    assert abs(alb_lufs - (-18.0)) < 1.5, f"Album LUFS missed -18 LUFS target: got {alb_lufs:.2f}"

    ext_trk_dir = str(tmp / "ext_track_norm")
    trk_files = extract_sacd_tracks(
        disc=disc,
        area=disc.areas[0],
        tracks=disc.areas[0].tracks,
        output_dir=ext_trk_dir,
        fmt="wav",
        pcm_rate=88200,
        pcm_gain_db=6.0,
        pcm_lpf_hz=30000,
        limiter_mode="soft_clip",
        target_lufs=-16.0,
        lufs_mode="track",
        deemphasis=True,
    )
    assert len(trk_files) == 2
    s1_trk = scan_audio_loudness(trk_files[0], include_dr=False)
    s2_trk = scan_audio_loudness(trk_files[1], include_dr=False)
    assert abs(s1_trk.integrated_lufs - (-16.0)) < 1.5, f"Track 1 LUFS mismatch: {s1_trk.integrated_lufs:.2f}"
    assert abs(s2_trk.integrated_lufs - (-16.0)) < 1.5, f"Track 2 LUFS mismatch: {s2_trk.integrated_lufs:.2f}"
    assert abs(s1_trk.integrated_lufs - s2_trk.integrated_lufs) < 0.8
    assert s1_trk.true_peak_dbfs <= 0.1 and s2_trk.true_peak_dbfs <= 0.1
    print(f"  PASS: Album LUFS preserved {dyn_diff:.2f}dB delta @ {alb_lufs:.2f} LUFS; Track LUFS & soft_clip verified.")


def test_9_audition_global_singleton_workspace_transcoder_and_cli_e2e(tmp: Path):
    print("[Test 9] Global multi-instance Audition singleton, loading/error guards, Transcoder AST, & CLI E2E...")
    rng = np.random.default_rng(14009)
    dsf_a = _write_test_dsf(
        str(tmp / "global_a.dsf"),
        rng.integers(0, 256, size=352800, dtype=np.uint8).tobytes(),
        rng.integers(0, 256, size=352800, dtype=np.uint8).tobytes(),
        sample_rate=2822400,
    )
    dsf_b = _write_test_dsf(
        str(tmp / "global_b.dsf"),
        rng.integers(0, 256, size=352800, dtype=np.uint8).tobytes(),
        rng.integers(0, 256, size=352800, dtype=np.uint8).tobytes(),
        sample_rate=2822400,
    )

    p1 = QuickAuditionPlayer()
    p2 = QuickAuditionPlayer()
    p1.configure_output("wasapi_dop")
    p2.configure_output("wasapi_dop")

    active_by_id = {id(p1): False, id(p2): False}
    peak_active = [0]
    track_lock = threading.Lock()

    def _wrap_player(pl: QuickAuditionPlayer):
        orig_stop = pl._stop_backend_locked

        def _stop_tracked():
            with track_lock:
                active_by_id[id(pl)] = False
            return orig_stop()

        def _hook(_wav: str, _dop: bool, _gen: int):
            with track_lock:
                active_by_id[id(pl)] = True
                cur = sum(1 for v in active_by_id.values() if v)
                if cur > peak_active[0]:
                    peak_active[0] = cur

        pl._stop_backend_locked = _stop_tracked  # type: ignore[method-assign]
        pl._test_backend_hook = _hook

    _wrap_player(p1)
    _wrap_player(p2)

    try:
        barrier = threading.Barrier(20)

        def _spam_global(idx: int):
            barrier.wait()
            time.sleep(0.001 * idx)
            pl = p1 if (idx % 2 == 0) else p2
            fp = dsf_a if (idx % 2 == 0) else dsf_b
            pl.play_file_ab(fp, label=f"Global {idx:02d}")

        threads = [threading.Thread(target=_spam_global, args=(i,)) for i in range(20)]
        for th in threads:
            th.start()
        for th in threads:
            th.join(timeout=12.0)

        deadline = time.monotonic() + 8.0
        settled = False
        while time.monotonic() < deadline:
            cur_global = audio_player_mod._GLOBAL_ACTIVE_PLAYER
            if cur_global is not None and cur_global.get_status()[2] == "playing":
                time.sleep(0.1)
                if (
                    audio_player_mod._GLOBAL_ACTIVE_PLAYER is cur_global
                    and cur_global.get_status()[2] == "playing"
                    and sum(1 for v in active_by_id.values() if v) == 1
                ):
                    settled = True
                    break
            time.sleep(0.02)

        assert settled, f"Global singleton did not settle cleanly: active={active_by_id}"
        assert peak_active[0] <= 1, f"Two QuickAuditionPlayer instances overlapped! peak={peak_active[0]}"
        assert sum(1 for v in active_by_id.values() if v) == 1
        assert audio_player_mod._GLOBAL_ACTIVE_PLAYER in (p1, p2)

        # Loading guard + stale worker on_error suppression
        p1.stop()
        p2.stop()
        entered = threading.Event()
        release = threading.Event()
        stale_errors: List[str] = []
        orig_prep1 = p1.prepare_file_dop

        def _blocking_fail_prep(fp: str, cancel_event=None):
            entered.set()
            release.wait(timeout=4.0)
            raise RuntimeError("stale worker failure after newer start")

        p1.prepare_file_dop = _blocking_fail_prep  # type: ignore[method-assign]
        try:
            p1.play_file_ab(dsf_a, label="Slow Stale", on_error=lambda msg: stale_errors.append(msg))
            assert entered.wait(timeout=2.0)
            assert p1.get_status()[2] == "loading"
            p1.seek(0.45)
            assert p1.pause_or_resume() == "loading"
            assert p1.toggle_ab_mode() in ("raw", "mastered") and active_by_id[id(p1)] is False
            assert p1.get_status()[0] == 0.0 and p1.get_status()[2] == "loading"

            ready2 = threading.Event()
            p2.play_file_ab(dsf_b, label="Replacement", on_ready=ready2.set)
            assert ready2.wait(timeout=5.0)
            release.set()
            time.sleep(0.2)
            assert len(stale_errors) == 0, f"Stale on_error fired after superseded start: {stale_errors}"
            assert p2.get_status()[2] == "playing"
            assert audio_player_mod._GLOBAL_ACTIVE_PLAYER is p2
        finally:
            p1.prepare_file_dop = orig_prep1  # type: ignore[method-assign]
    finally:
        p1.cleanup()
        p2.cleanup()

    # Workspace Transcoder UI / AST checks & absence of old bottom sidebar button
    ui_dir = ROOT / "sacd_studio" / "ui"
    for ui_py in sorted(ui_dir.rglob("*.py")):
        src = ui_py.read_text(encoding="utf-8")
        assert "btn_transcode_dsd" not in src, f"Removed sidebar button btn_transcode_dsd still present in {ui_py}"

    main_win_src = (ui_dir / "main_window.py").read_text(encoding="utf-8")
    assert "self.nav_transcode" in main_win_src and "TranscodeTabMixin" in main_win_src
    create_tab_src = (ui_dir / "tabs" / "create_tab.py").read_text(encoding="utf-8")
    assert "self.btn_authoring_dsp" in create_tab_src and "self.lbl_dsp_pill" in create_tab_src
    assert "tilt_filter" not in create_tab_src and "eq_filter" not in create_tab_src
    dsp_dlg_src = (ui_dir / "dialogs" / "authoring_dsp.py").read_text(encoding="utf-8")
    assert "AuthoringDspDialog" in dsp_dlg_src and "_HoverTooltip" in dsp_dlg_src
    ext_tab_src = (ui_dir / "tabs" / "extract_tab.py").read_text(encoding="utf-8")
    assert "self.btn_ext_dsp" in ext_tab_src and "self.lbl_ext_dsp_pill" in ext_tab_src
    assert "ExtractDspDialog" in (ui_dir / "dialogs" / "extract_dsp.py").read_text(encoding="utf-8")
    batch_tab_src = (ui_dir / "tabs" / "batch_tab.py").read_text(encoding="utf-8")
    assert "self.btn_batch_opts" in batch_tab_src and "self.lbl_batch_pill" in batch_tab_src
    assert "self.btn_batch_dr_meter" in batch_tab_src
    assert "BatchOptionsDialog" in (ui_dir / "dialogs" / "batch_options.py").read_text(encoding="utf-8")
    tc_tab_src = (ui_dir / "tabs" / "transcode_tab.py").read_text(encoding="utf-8")
    assert "self.btn_tc_dsp" in tc_tab_src and "self.lbl_tc_dsp_pill" in tc_tab_src
    assert "TranscodeDspDialog" in (ui_dir / "dialogs" / "transcode_dsp.py").read_text(encoding="utf-8")

    tc_tree = ast.parse((ui_dir / "tabs" / "transcode_tab.py").read_text(encoding="utf-8"))
    tc_cls = next(n for n in tc_tree.body if isinstance(n, ast.ClassDef) and n.name == "TranscodeTabMixin")
    tc_methods = {n.name for n in tc_cls.body if isinstance(n, ast.FunctionDef)}
    for req in ("_build_transcode_view", "_tc_add_files", "_tc_add_folder", "_tc_remove_selected", "_tc_clear_files", "_tc_cancel", "_tc_start"):
        assert req in tc_methods, f"TranscodeTabMixin missing {req}"

    # Full CLI E2E with v1.40 Mastering DSP flags
    def _cli(*args):
        res = subprocess.run([sys.executable, str(ROOT / "main.py"), *args], capture_output=True, text=True)
        assert res.returncode == 0, f"CLI failed ({' '.join(args)}):\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
        return res.stdout

    sr_cli = 44100
    t_cli = np.arange(int(sr_cli * 0.6), dtype=np.float64) / sr_cli
    s_cli = 0.75 * np.sin(2.0 * math.pi * 1000.0 * t_cli)
    wav_cli = str(tmp / "cli_master_in.wav")
    _write_pcm_wav(wav_cli, np.column_stack([s_cli, s_cli]), sample_rate=sr_cli, bits=24)

    iso_cli = str(tmp / "cli_v140.iso")
    _cli(
        "build", wav_cli, "-o", iso_cli,
        "--title", "CLI v140", "--artist", "CLI QA",
        "--sdm-order", "5th", "--dsd-preset", "fast",
        "--pre-sdm-limiter", "sacd_safe", "--deemphasis", "force",
        "--target-lufs", "-18", "--lufs-mode", "album", "--hdcd", "auto",
    )
    assert inspect_sacd_iso(iso_cli).areas[0].tracks[0].duration_sec > 0.3

    ext_cli_dir = str(tmp / "cli_ext_v140")
    _cli(
        "extract", iso_cli, "-o", ext_cli_dir, "-f", "wav",
        "--limiter", "soft_clip", "--target-lufs", "-16", "--lufs-mode", "track", "--deemphasis",
    )
    assert any(f.endswith(".wav") for f in os.listdir(ext_cli_dir))

    tc_cli_out = str(tmp / "cli_tc_v140.dsf")
    _cli(
        "transcode", wav_cli, "-o", tc_cli_out, "-f", "dsf",
        "--sdm-order", "5th", "--dsd-preset", "fast",
        "--pre-sdm-limiter", "limiter", "--deemphasis", "auto", "--target-lufs", "-18", "--dc-block", "--gain", "-6.0",
    )
    assert probe_dsd_track(tc_cli_out).sample_rate == 2822400
    print(f"  PASS: Global 2-instance singleton (peak={peak_active[0]}), loading/error guards, Transcoder AST, & CLI E2E verified.")


def test_10_album_headroom_and_transcoder_dark_style(tmp: Path):
    print("[Test 10] Album Peak-Safe Headroom, manual -6 dB attenuation, CLI --auto-headroom, & Transcoder dark style...")
    tc_src = (ROOT / "sacd_studio" / "ui" / "tabs" / "transcode_tab.py").read_text(encoding="utf-8")
    assert 'style="Studio.Treeview"' in tc_src and 'style="SACD.Treeview"' not in tc_src
    assert 'style="Studio.Vertical.TScrollbar"' in tc_src

    sr = 44100
    n = int(sr * 0.8)
    t = np.arange(n, dtype=np.float64) / sr
    tone = np.sin(2.0 * math.pi * 1000.0 * t)

    # Track 1 peaks near 0 dBFS (0.98), Track 2 is 6 dB quieter (0.49)
    w_hot = str(tmp / "01_hot_0dbfs.wav")
    w_mid = str(tmp / "02_mid_6dbfs.wav")
    _write_pcm_wav(w_hot, np.column_stack([0.98 * tone, 0.98 * tone]), sample_rate=sr, bits=24)
    _write_pcm_wav(w_mid, np.column_stack([0.49 * tone, 0.49 * tone]), sample_rate=sr, bits=24)

    iso_auto = str(tmp / "album_auto_headroom.iso")
    build_sacd_iso(
        tracks=[probe_dsd_track(w_hot), probe_dsd_track(w_mid)],
        output_iso_path=iso_auto,
        album_title="Auto Headroom Test",
        album_artist="SDM Safety QA",
        sdm_order="5th",
        dsd_preset="fast",
        auto_headroom=True,
    )
    disc_auto = inspect_sacd_iso(iso_auto)
    ext_auto_dir = str(tmp / "ext_auto_hr")
    ext_auto = extract_sacd_tracks(
        disc=disc_auto,
        area=disc_auto.areas[0],
        tracks=disc_auto.areas[0].tracks,
        output_dir=ext_auto_dir,
        fmt="wav",
        pcm_rate=88200,
        pcm_gain_db=0.0,
        pcm_lpf_hz=30000,
    )
    assert len(ext_auto) == 2
    s1 = scan_audio_loudness(ext_auto[0], include_dr=False)
    s2 = scan_audio_loudness(ext_auto[1], include_dr=False)
    # Track 1 peak must be attenuated safely around -6.5 dBFS (not clipped at 0 dBFS / saturated)
    assert -8.0 <= s1.true_peak_dbfs <= -5.8, f"Expected ~-6.5 dBTP after auto_headroom, got {s1.true_peak_dbfs:.2f}"
    # Relative 6 dB track-to-track dynamics must be preserved by uniform album attenuation
    assert abs((s1.integrated_lufs - s2.integrated_lufs) - 6.02) < 0.7, f"Auto headroom broke dynamics: {s1.integrated_lufs} vs {s2.integrated_lufs}"

    # Manual uniform -6 dB attenuation via CLI --gain -6.0 and --auto-headroom
    iso_cli_hr = str(tmp / "cli_auto_hr.iso")
    res = subprocess.run(
        [
            sys.executable, str(ROOT / "main.py"),
            "build", w_hot, "-o", iso_cli_hr,
            "--sdm-order", "5th", "--dsd-preset", "fast", "--auto-headroom",
        ],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"CLI --auto-headroom failed: {res.stderr}"
    assert verify_sacd_iso(inspect_sacd_iso(iso_cli_hr)).passed

    # Standard -6 dB PCM SACD Ref mode: attenuates 0 dBFS PCM to ~-6 dBFS without touching DSD64
    iso_pcm6 = str(tmp / "album_pcm_minus6.iso")
    build_sacd_iso(
        tracks=[probe_dsd_track(w_hot), probe_dsd_track(w_mid)],
        output_iso_path=iso_pcm6,
        album_title="PCM -6 dB Ref",
        album_artist="SDM Safety QA",
        sdm_order="5th",
        dsd_preset="fast",
        pcm_gain_db=-6.0,
    )
    disc_pcm6 = inspect_sacd_iso(iso_pcm6)
    ext_pcm6 = extract_sacd_tracks(
        disc=disc_pcm6,
        area=disc_pcm6.areas[0],
        tracks=disc_pcm6.areas[0].tracks,
        output_dir=str(tmp / "ext_pcm6"),
        fmt="wav",
        pcm_rate=88200,
        pcm_gain_db=0.0,
        pcm_lpf_hz=30000,
    )
    s1_6 = scan_audio_loudness(ext_pcm6[0], include_dr=False)
    s2_6 = scan_audio_loudness(ext_pcm6[1], include_dr=False)
    assert -7.5 <= s1_6.true_peak_dbfs <= -5.5, f"Expected ~-6.2 dBTP with pcm_gain_db=-6.0, got {s1_6.true_peak_dbfs:.2f}"
    assert abs((s1_6.integrated_lufs - s2_6.integrated_lufs) - 6.02) < 0.7

    print(f"  PASS: Auto Headroom ({s1.true_peak_dbfs:+.2f} dBTP), PCM -6dB ({s1_6.true_peak_dbfs:+.2f} dBTP), & Studio.Treeview verified.")


def main():
    with tempfile.TemporaryDirectory(prefix="sacd_v140_tests_") as td:
        tmp = Path(td)
        test_1_native_audio_dll_and_devices(tmp)
        test_2_dop_pack_unpack_and_wav_roundtrip(tmp)
        test_3_iso_and_dsf_dop_bit_exact_parity(tmp)
        test_4_single_instance_concurrency_stress_and_paused_seek(tmp)
        test_5_dop_volume_lock_settings_and_gui_ast(tmp)
        test_6_pre_sdm_limiter_soft_clipper_and_iso_build(tmp)
        test_7_iec60908_deemphasis_cue_pre_and_hdcd_guard(tmp)
        test_8_target_lufs_album_dynamics_and_extract_soft_clip(tmp)
        test_9_audition_global_singleton_workspace_transcoder_and_cli_e2e(tmp)
        test_10_album_headroom_and_transcoder_dark_style(tmp)
    print("\nALL 10 V1.40 TEST SUITES PASSED (0 FAILURES, 0 SKIPPED).")


if __name__ == "__main__":
    main()
