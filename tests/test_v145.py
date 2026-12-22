"""Comprehensive unit & integration tests for SACD Studio v1.50 upgrades."""

import gc
import io
import os
import subprocess
import sys
import tempfile
import tracemalloc
import wave

import numpy as np

from sacd_studio.core.cd_exporter import export_files_to_redbook_cd, export_sacd_iso_to_redbook_cd
from sacd_studio.core.cue_utils import parse_cue_sheet
from sacd_studio.core.dsd_reader import (
    DsdTrack,
    StreamingDsdModulator,
    StreamingDsfWriter,
    StreamingPolyphaseUpsampler8x,
    _polyphase_upsample_8x,
    iter_dsf_planar_chunks,
    iter_pcm_float32_chunks,
    iter_pcm_modulated_dsd_chunks,
    probe_dsd_track,
)
from sacd_studio.core.sacd_builder import (
    _pack_and_write_dst_frames_streaming,
    _pack_dst_frames,
    build_sacd_iso,
)
from sacd_studio.core.sacd_extractor import _format_extension, extract_sacd_tracks, inspect_sacd_iso
from sacd_studio.dsp.dsd_to_cd import (
    CD_SECTOR_FRAMES,
    RedBookDitherer,
    StreamingDsdToCdDecimator,
    apply_sacd_cd_gain_and_clip_guard,
    decimate_dsd_bytes_to_pcm44k,
    design_kaiser_lowpass_fir,
    downmix_to_stereo_bs775,
    measure_true_peak_4x,
    measure_true_peak_dbfs,
    pad_to_cd_sector_boundary,
    resample_pcm_to_44k_float64,
)
from sacd_studio.dsp.mastering import (
    StreamingDeemphasisFilter,
    StreamingPreSdmLimiter,
    apply_deemphasis_pcm,
    apply_gain_db,
)
from sacd_studio.services.disc_burner import (
    DVD_DUAL_LAYER_BYTES,
    DVD_SINGLE_LAYER_BYTES,
    OpticalDriveInfo,
    build_linux_cd_burn_cmd,
    build_linux_dvd_burn_cmd,
    build_macos_dvd_burn_cmd,
    build_windows_imapi2_cd_script,
    build_windows_imapi2_iso_script,
    check_burn_tools,
    check_media_capacity,
    list_optical_drives,
)
from sacd_studio.ui.dialogs import AuthoringDspDialog, AuthoringSettingsDialog, BurnDiscDialog

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _make_wav(path: str, sr: int, channels: int, duration_sec: float, freq_hz: float = 1000.0, amp: float = 0.25) -> str:
    n = int(round(sr * duration_sec))
    t = np.arange(n, dtype=np.float64) / sr
    sig = amp * np.sin(2.0 * np.pi * freq_hz * t)
    arr = np.column_stack([sig * (1.0 - 0.05 * c) for c in range(channels)])
    pcm = np.clip(np.rint(arr * 32767.0), -32768, 32767).astype("<i2")
    with wave.open(path, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())
    return path


def _make_dsd_track(title: str, channels: int, frames: int = 12, seed: int = 7, isrc: str = "USRC12345678") -> DsdTrack:
    n_bytes = frames * 4704
    rng = np.random.default_rng(seed)
    t = np.arange(n_bytes * 8, dtype=np.float64) / 2822400.0
    sig = 0.22 * np.sin(2.0 * np.pi * 1000.0 * t)
    # 1st-order sigma-delta modulation for clean synthetic DSD64 sine
    ch_data = []
    for c in range(channels):
        acc = 0.0
        s = sig + (rng.random(len(sig)) - rng.random(len(sig))) * 0.002
        # Vectorized cumulative-sum 1st-order PDM for speed
        cs = np.cumsum(s * 0.5 + 0.5)
        fl = np.floor(cs)
        prev = np.empty_like(fl)
        prev[0] = 0.0
        prev[1:] = fl[:-1]
        bits = (fl > prev).astype(np.uint8)
        ch_data.append(np.packbits(bits, bitorder="big").tobytes())
        _ = acc
    return DsdTrack(
        title=title,
        channels=channels,
        sample_rate=2822400,
        sample_count=n_bytes * 8,
        channel_data=ch_data,
        artist="Test Artist",
        album="Test SACD",
        isrc=isrc,
    )


def test_1_authoring_settings_dialog_and_create_tab_declutter():
    assert AuthoringSettingsDialog is not None
    assert AuthoringDspDialog is not None
    assert BurnDiscDialog is not None

    create_tab_src = open(os.path.join(REPO_ROOT, "sacd_studio", "ui", "tabs", "create_tab.py"), encoding="utf-8").read()
    main_win_src = open(os.path.join(REPO_ROOT, "sacd_studio", "ui", "main_window.py"), encoding="utf-8").read()
    dlg_src = open(os.path.join(REPO_ROOT, "sacd_studio", "ui", "dialogs", "authoring_settings.py"), encoding="utf-8").read()

    # Decluttered create_tab invariants
    assert "self.btn_authoring_dsp" in create_tab_src
    assert "self.lbl_dsp_pill" in create_tab_src
    assert "self.btn_build_burn" in create_tab_src
    assert "AuthoringSettingsDialog" in create_tab_src
    assert "self.sw_gapless" not in create_tab_src
    assert "self.xfade_wrap" not in create_tab_src
    assert "self.sw_gapless" not in main_win_src
    assert "self.xfade_wrap" not in main_win_src

    # AuthoringSettingsDialog 3-tab structure & Cancel/Apply/Reset buttons
    for label in ("Sigma-Delta & Resampling", "Loudness & Multichannel", "Disc & Authoring", "Reset to Defaults", "Cancel", "Apply"):
        assert label in dlg_src, f"Missing '{label}' in AuthoringSettingsDialog"

    # Integrated Burn Disc tab & sidebar button + opener
    from sacd_studio.ui.tabs import BurnTabMixin
    assert BurnTabMixin is not None
    burn_tab_src = open(os.path.join(REPO_ROOT, "sacd_studio", "ui", "tabs", "burn_tab.py"), encoding="utf-8").read()
    assert "self.nav_burn" in main_win_src
    assert "self.view_burn = self._build_burn_view" in main_win_src
    assert '"burn": (self.view_burn, self.nav_burn)' in main_win_src
    assert "def _open_burn_dialog" in main_win_src
    assert "self.burn_progress" in burn_tab_src and "self.var_burn_pct" in burn_tab_src and "self.var_burn_status" in burn_tab_src
    assert "attach_tooltip(\n            self.seg_burn_mode" not in burn_tab_src
    dsp_src = open(os.path.join(REPO_ROOT, "sacd_studio", "ui", "dialogs", "authoring_dsp.py"), encoding="utf-8").read()
    assert "except NotImplementedError:" in dsp_src


def test_2_streaming_memory_optimization_and_chunk_parity():
    # 1. Exact parity of StreamingPolyphaseUpsampler8x vs _polyphase_upsample_8x
    rng = np.random.default_rng(123)
    sig = rng.uniform(-0.5, 0.5, size=500).astype(np.float64)
    ref = _polyphase_upsample_8x(sig, half_taps=16, window="kaiser", beta=9.0)
    for splits in ([1, 7, 15, 16, 33, 100], [17, 17, 17, 17, 17]):
        up = StreamingPolyphaseUpsampler8x(half_taps=16, window="kaiser", beta=9.0)
        parts = []
        pos = 0
        for sz in splits:
            if pos >= len(sig):
                break
            nxt = min(len(sig), pos + sz)
            parts.append(up.process_chunk(sig[pos:nxt], is_last=(nxt == len(sig))))
            pos = nxt
        if pos < len(sig):
            parts.append(up.process_chunk(sig[pos:], is_last=True))
        got = np.concatenate(parts)
        assert len(got) == len(ref)
        assert np.max(np.abs(got - ref)) < 1e-12

    # 1b. Parallel C 8x FIR parity on large signal
    big_sig = rng.uniform(-0.5, 0.5, size=80000).astype(np.float64)
    ref_big = _polyphase_upsample_8x(big_sig, half_taps=16, window="kaiser", beta=9.0, workers=1)
    par_big = _polyphase_upsample_8x(big_sig, half_taps=16, window="kaiser", beta=9.0, workers=4)
    assert len(par_big) == len(ref_big)
    assert np.max(np.abs(par_big - ref_big)) < 1e-12

    # 2. StreamingDeemphasisFilter parity
    pcm = rng.uniform(-0.4, 0.4, size=(4096, 2)).astype(np.float32)
    de_ref = apply_deemphasis_pcm(pcm, sample_rate=352800.0)
    de_s = StreamingDeemphasisFilter(sample_rate=352800.0, channels=2)
    de_got = np.concatenate([de_s.process_chunk(pcm[i : i + 777]) for i in range(0, len(pcm), 777)], axis=0)
    assert np.max(np.abs(de_got - de_ref)) < 1e-5

    # 3. StreamingPreSdmLimiter ceiling enforcement across chunks
    hot = (np.sin(2.0 * np.pi * 1000.0 * np.arange(8000) / 352800.0) * 1.5).astype(np.float32)
    hot = np.column_stack([hot, -hot])
    lim = StreamingPreSdmLimiter(mode="limiter", sample_rate=352800)
    parts = [lim.process_chunk(hot[:3000], is_last=False), lim.process_chunk(hot[3000:6000], is_last=False), lim.process_chunk(hot[6000:], is_last=True)]
    lim_out = np.concatenate(parts, axis=0)
    assert lim_out.shape == hot.shape
    assert float(np.max(np.abs(lim_out))) <= 10.0 ** (-1.0 / 20.0) + 1e-5

    # 4. Bounded apply_gain_db check
    gained = apply_gain_db(pcm, -6.0)
    assert np.allclose(gained, pcm * np.float32(10.0 ** (-6.0 / 20.0)), atol=1e-6)

    # 5. Streaming DST packetizer parity with _pack_dst_frames
    fake_dst_frames = [bytes([i % 256]) * (400 + (i * 197) % 3500) for i in range(25)]
    dst_ref, fcnt_ref = _pack_dst_frames(fake_dst_frames, channels=2, start_frame_idx=10)
    bio = io.BytesIO()
    slen_got, fcnt_got = _pack_and_write_dst_frames_streaming(bio, iter(fake_dst_frames), channels=2, start_frame_idx=10)
    assert fcnt_got == fcnt_ref
    assert slen_got * 2048 == len(dst_ref)
    assert bio.getvalue() == dst_ref

    with tempfile.TemporaryDirectory(prefix="sacd_v145_mem_") as tmp:
        # 6. StreamingDsfWriter + iter_dsf_planar_chunks exact round-trip
        dsf_p = os.path.join(tmp, "roundtrip.dsf")
        orig_ch = [bytes(range(256)) * 50, bytes(range(255, -1, -1)) * 50]
        with StreamingDsfWriter(dsf_p, channels=2, sample_rate=2822400) as dw:
            dw.write_planar([orig_ch[0][:5000], orig_ch[1][:5000]])
            dw.write_planar([orig_ch[0][5000:], orig_ch[1][5000:]])
        rt = [bytearray(), bytearray()]
        for chunk in iter_dsf_planar_chunks(dsf_p, chunk_blocks=2):
            rt[0].extend(chunk[0])
            rt[1].extend(chunk[1])
        assert bytes(rt[0]) == orig_ch[0]
        assert bytes(rt[1]) == orig_ch[1]

        # 7. iter_pcm_float32_chunks emits is_last only on final chunk
        wav_51 = _make_wav(os.path.join(tmp, "mch51.wav"), 48000, 6, 0.35, 440.0, 0.3)
        chunks_meta = [(c.shape, last) for c, last in iter_pcm_float32_chunks(wav_51, 6, chunk_sec=0.1, dsd_preset="fast")]
        assert len(chunks_meta) >= 2
        assert all(not last for _, last in chunks_meta[:-1])
        assert chunks_meta[-1][1] is True

        # 8. StreamingDsdModulator produces exact expected byte count
        mod = StreamingDsdModulator(channels=2, dsd_preset="fast")
        pcm_tiny = np.zeros((1000, 2), dtype=np.float32)
        b1 = mod.process_chunk(pcm_tiny[:400], is_last=False)
        b2 = mod.process_chunk(pcm_tiny[400:], is_last=True)
        mod.close()
        assert len(b1[0]) + len(b2[0]) == 1000

        # 8b. Overlap-warmed multi-core SDM slicing exact byte count & parity
        wav_st = _make_wav(os.path.join(tmp, "st_slice.wav"), 44100, 2, 0.9, 1000.0, 0.25)
        seq_frames = sum(c.shape[0] for c, _ in iter_pcm_float32_chunks(wav_st, 2, chunk_sec=0.25, dsd_preset="fast"))
        sliced_chunks = list(
            iter_pcm_modulated_dsd_chunks(
                wav_st,
                src_channels=2,
                out_channels=2,
                dsd_preset="fast",
                chunk_sec=0.25,
                overlap_frames=8820,
                workers=4,
            )
        )
        assert len(sliced_chunks) >= 3
        assert sum(nf for _, nf in sliced_chunks) == seq_frames
        assert sum(len(ch[0]) for ch, _ in sliced_chunks) == seq_frames
        assert sum(len(ch[1]) for ch, _ in sliced_chunks) == seq_frames

        # 9. Multi-track 5.1 -> Dual-Area ISO streaming build + memory baseline check
        t1 = probe_dsd_track(wav_51)
        t2 = probe_dsd_track(wav_51)
        t1.title = "Track One"
        t2.title = "Track Two"
        iso_out = os.path.join(tmp, "dual_stream.iso")
        gc.collect()
        tracemalloc.start()
        base_cur, _ = tracemalloc.get_traced_memory()
        build_sacd_iso(
            mch_tracks=[t1, t2],
            output_iso_path=iso_out,
            album_title="Stream Test",
            album_artist="Tester",
            auto_stereo_downmix=True,
            dsd_preset="fast",
            gain_db=-6.0,
        )
        gc.collect()
        end_cur, peak_mem = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        assert os.path.isfile(iso_out)
        disc = inspect_sacd_iso(iso_out)
        assert len(disc.areas) == 2
        assert disc.areas[0].channels == 2 and len(disc.areas[0].tracks) == 2
        assert disc.areas[1].channels == 6 and len(disc.areas[1].tracks) == 2
        # Residual Python RAM should drop right back near baseline (< 20 MB delta)
        assert (end_cur - base_cur) < 20 * 1024 * 1024, f"RAM leak: {(end_cur - base_cur) / 1e6:.2f} MB"
        assert peak_mem < 200 * 1024 * 1024


def test_3_disc_burner_drive_detection_capacity_and_commands():
    tools = check_burn_tools()
    assert "os" in tools and "summary" in tools

    drives = list_optical_drives()
    assert isinstance(drives, list)

    with tempfile.TemporaryDirectory(prefix="sacd_v145_burn_") as tmp:
        # Simulate capacities using sparse files (zero disk usage on Linux)
        iso_sl = os.path.join(tmp, "sl.iso")
        with open(iso_sl, "wb") as f:
            f.truncate(1024 * 1024 * 100)  # 100 MB
        ok, msg = check_media_capacity(iso_sl, "sacd_iso")
        assert ok and "single-layer DVD" in msg

        iso_dl = os.path.join(tmp, "dl.iso")
        with open(iso_dl, "wb") as f:
            f.truncate(DVD_SINGLE_LAYER_BYTES + 10_000_000)
        ok, msg = check_media_capacity(iso_dl, "sacd_iso")
        assert ok and "DVD+R DL" in msg

        iso_too_big = os.path.join(tmp, "big.iso")
        with open(iso_too_big, "wb") as f:
            f.truncate(DVD_DUAL_LAYER_BYTES + 10_000_000)
        ok, msg = check_media_capacity(iso_too_big, "sacd_iso")
        assert not ok and "exceeds" in msg

        # Drive free-space override
        tiny_drive = OpticalDriveInfo(id="/dev/sr0", name="Test", device_path="/dev/sr0", free_bytes=50 * 1024 * 1024)
        ok, _ = check_media_capacity(iso_sl, "sacd_iso", drive=tiny_drive)
        assert not ok

        # Linux / macOS / Windows command builders
        dvd_cmd = build_linux_dvd_burn_cmd(iso_sl, "/dev/sr0", speed="4x", finalize=True, verify=True, eject=True)
        assert dvd_cmd[0] == "growisofs"
        assert "-dvd-compat" in dvd_cmd
        assert "-speed=4" in dvd_cmd
        assert f"/dev/sr0={iso_sl}" in dvd_cmd

        cdrdao_cmd = build_linux_cd_burn_cmd("/tmp/a.cue", "/dev/sr0", speed="2x", finalize=True, eject=True, tool="cdrdao")
        assert cdrdao_cmd[0] == "cdrdao" and "--speed" in cdrdao_cmd and "--eject" in cdrdao_cmd

        wodim_cmd = build_linux_cd_burn_cmd("/tmp/a.cue", "/dev/sr0", speed="Auto", finalize=True, eject=False, tool="wodim")
        assert wodim_cmd[0] == "wodim" and "-dao" in wodim_cmd and "cuefile=/tmp/a.cue" in wodim_cmd

        mac_cmd = build_macos_dvd_burn_cmd(iso_sl, speed="4x", verify=True, eject=False)
        assert mac_cmd[:2] == ["hdiutil", "burn"] and "-verifyburn" in mac_cmd and "-noeject" in mac_cmd

        ps_iso = build_windows_imapi2_iso_script(r"C:\test\album.iso", "drive-id", speed="4x", finalize=True, verify=True, eject=True)
        assert "IMAPI2.MsftDiscFormat2Data" in ps_iso and "$fmt.ForceMediaToBeClosed = $true" in ps_iso
        assert "EmitProgress" in ps_iso and "Console.Out.Flush()" in ps_iso
        assert "$stream.Dispose()" in ps_iso and "-WarningAction SilentlyContinue" in ps_iso
        assert "VERIFIED:OK:" in ps_iso and "OutputEncoding = [System.Text.Encoding]::UTF8" in ps_iso

        ps_cd = build_windows_imapi2_cd_script([r"C:\t1.wav", r"C:\t2.wav"], "drive-id", speed="2x", finalize=True)
        assert "IMAPI2.MsftDiscFormat2TrackAtOnce" in ps_cd and "$tao.AddAudioTrack" in ps_cd
        assert "-WarningAction SilentlyContinue" in ps_cd and "OutputEncoding = [System.Text.Encoding]::UTF8" in ps_cd

        # Audio CD capacity check on WAV folder
        cd_dir = os.path.join(tmp, "cd_wavs")
        os.makedirs(cd_dir)
        _make_wav(os.path.join(cd_dir, "01.wav"), 44100, 2, 1.0)
        ok, msg = check_media_capacity(cd_dir, "audio_cd")
        assert ok and "CD-R" in msg

    # CLI burn-drives smoke check
    cli_burn = subprocess.run(
        [sys.executable, os.path.join(REPO_ROOT, "main.py"), "burn-drives"],
        capture_output=True,
        text=True,
    )
    assert cli_burn.returncode == 0, f"CLI burn-drives failed: {cli_burn.stderr}"
    assert "Optical Burning Backend" in cli_burn.stdout


def test_4_dsd_to_cd_anti_aliasing_dither_and_redbook_export():
    # 1. Stopband attenuation of Stage 3 Kaiser FIR (513 taps, fc=21kHz @ 88.2kHz) > 100 dB for >=22.05 kHz
    h3 = design_kaiser_lowpass_fir(513, 21000.0, 88200.0, beta=12.0)
    nfft = 16384
    H = np.abs(np.fft.rfft(h3, n=nfft))
    freqs = np.fft.rfftfreq(nfft, d=1.0 / 88200.0)
    pb_db = 20.0 * np.log10(np.maximum(H[freqs <= 19900.0], 1e-12))
    sb_db = 20.0 * np.log10(np.maximum(H[freqs >= 22050.0], 1e-12))
    assert float(np.max(np.abs(pb_db))) < 0.05
    assert float(np.max(sb_db)) < -100.0, f"Expected < -100 dB stopband, got {np.max(sb_db):.1f} dB"

    # 2. Ultrasonic alias rejection on 88.2 kHz -> 44.1 kHz decimation
    n88 = 17640
    t88 = np.arange(n88, dtype=np.float64) / 88200.0
    sig_in = np.sin(2.0 * np.pi * 1000.0 * t88) + np.sin(2.0 * np.pi * 30000.0 * t88)
    dec44 = resample_pcm_to_44k_float64(np.column_stack([sig_in, sig_in]), 88200)
    # 30 kHz aliases to 14.1 kHz if unfiltered; verify strong suppression
    win = np.hanning(len(dec44) - 1024)
    spec = np.abs(np.fft.rfft(dec44[512:-512, 0] * win))
    f44 = np.fft.rfftfreq(len(win), d=1.0 / 44100.0)
    p_1k = float(np.max(spec[(f44 >= 900) & (f44 <= 1100)]))
    p_alias = float(np.max(spec[(f44 >= 13900) & (f44 <= 14300)]))
    assert 20.0 * np.log10(max(p_alias, 1e-12) / max(p_1k, 1e-12)) < -95.0

    # 3. 4x True Peak catches inter-sample peak above sample peak + auto_safe guards ceiling
    n_isp = 4000
    t_isp = np.arange(n_isp, dtype=np.float64)
    # 11.025 kHz sine shifted by 45 degrees hits sample peak 0.707 but true peak 1.0!
    isp_sig = np.sin(2.0 * np.pi * t_isp / 4.0 + np.pi / 4.0) * 0.99
    assert float(np.max(np.abs(isp_sig))) < 0.75
    assert measure_true_peak_4x(isp_sig) > 0.96
    guarded = apply_sacd_cd_gain_and_clip_guard(np.column_stack([isp_sig, isp_sig]), gain_db=6.0, clip_guard="auto_safe", ceiling_dbfs=-0.1)
    assert measure_true_peak_dbfs(guarded) <= -0.05

    # 4. BS.775 downmix sanity
    mch = np.zeros((10, 6), dtype=np.float64)
    mch[:, 2] = 1.0  # Center only
    dm = downmix_to_stereo_bs775(mch)
    assert dm.shape == (10, 2) and np.allclose(dm[:, 0], dm[:, 1]) and np.allclose(dm[:, 0], 0.35355339, atol=1e-5)

    # 5. Noise-shaped TPDF has lower 1-5 kHz noise and higher >16 kHz noise than flat TPDF
    zero_in = np.zeros((65536, 1), dtype=np.float64)
    q_flat = RedBookDitherer("tpdf", channels=1, seed=42).process(zero_in)[:, 0].astype(np.float64)
    q_shp = RedBookDitherer("tpdf_shaped", channels=1, seed=42).process(zero_in)[:, 0].astype(np.float64)
    q_none = RedBookDitherer("none", channels=1, seed=42).process(zero_in)[:, 0].astype(np.float64)
    assert np.all(q_none == 0.0)
    f_d = np.fft.rfftfreq(len(zero_in), d=1.0 / 44100.0)
    s_flat = np.abs(np.fft.rfft(q_flat)) ** 2
    s_shp = np.abs(np.fft.rfft(q_shp)) ** 2
    mid_mask = (f_d >= 1000.0) & (f_d <= 5000.0)
    hi_mask = (f_d >= 16000.0) & (f_d <= 21500.0)
    assert float(np.mean(s_shp[mid_mask])) < float(np.mean(s_flat[mid_mask])) * 0.5
    assert float(np.mean(s_shp[hi_mask])) > float(np.mean(s_flat[hi_mask])) * 2.0

    # 6. Exact 588-sample CD-DA sector boundary alignment
    unaligned = np.zeros((1000, 2), dtype="<i2")
    padded = pad_to_cd_sector_boundary(unaligned)
    assert padded.shape == (1176, 2) and padded.shape[0] % CD_SECTOR_FRAMES == 0

    # 7. _format_extension mapping
    assert _format_extension("cd_redbook") == "wav"

    # 8. End-to-end Stereo ISO & Multichannel-only ISO -> Red Book CD WAV + CUE
    with tempfile.TemporaryDirectory(prefix="sacd_v145_cd_") as tmp:
        # Stereo ISO
        st_iso = os.path.join(tmp, "stereo.iso")
        st_trks = [_make_dsd_track("Alpha", 2, frames=12, seed=1, isrc="ITAB12600001"), _make_dsd_track("Beta", 2, frames=15, seed=2, isrc="ITAB12600002")]
        build_sacd_iso(tracks=st_trks, output_iso_path=st_iso, album_title="RedBook Test", album_artist="Synth")

        cd_out = os.path.join(tmp, "cd_out")
        res = export_sacd_iso_to_redbook_cd(st_iso, cd_out, gain_db=6.0, dither_mode="tpdf_shaped", clip_guard="auto_safe")
        assert not res["downmixed"]
        assert len(res["wav_files"]) == 2
        assert os.path.isfile(res["cue_path"])
        for wp in res["wav_files"]:
            with wave.open(wp, "rb") as wf:
                assert wf.getnchannels() == 2
                assert wf.getsampwidth() == 2
                assert wf.getframerate() == 44100
                assert wf.getnframes() % CD_SECTOR_FRAMES == 0
        cue_specs = parse_cue_sheet(res["cue_path"])
        assert len(cue_specs) == 2
        assert cue_specs[0].title == "Alpha"
        assert cue_specs[0].isrc == "ITAB12600001"

        # extract_sacd_tracks delegation
        disc = inspect_sacd_iso(st_iso)
        ext_cd_out = os.path.join(tmp, "ext_cd")
        wavs = extract_sacd_tracks(disc, disc.areas[0], disc.areas[0].tracks, ext_cd_out, fmt="cd_redbook", pcm_gain_db=3.0, cd_dither="tpdf", generate_cue=True)
        assert len(wavs) == 2 and all(w.endswith(".wav") for w in wavs)

        # CLI cd-export smoke check
        cli_cd_dir = os.path.join(tmp, "cli_cd_out")
        cli_cd = subprocess.run(
            [sys.executable, os.path.join(REPO_ROOT, "main.py"), "cd-export", st_iso, "-o", cli_cd_dir],
            capture_output=True,
            text=True,
        )
        assert cli_cd.returncode == 0, f"CLI cd-export failed: {cli_cd.stderr}"
        assert any(fn.endswith(".wav") for fn in os.listdir(cli_cd_dir))
        assert any(fn.endswith(".cue") for fn in os.listdir(cli_cd_dir))

        # Multichannel-only ISO -> automatic BS.775 2.0 downmix
        mch_iso = os.path.join(tmp, "mch_only.iso")
        build_sacd_iso(mch_tracks=[_make_dsd_track("Surround", 6, frames=12, seed=5)], output_iso_path=mch_iso, album_title="MCH CD")
        mch_cd_out = os.path.join(tmp, "mch_cd_out")
        res_mch = export_sacd_iso_to_redbook_cd(mch_iso, mch_cd_out, gain_db=0.0, dither_mode="tpdf")
        assert res_mch["downmixed"] is True
        assert len(res_mch["wav_files"]) == 1
        with wave.open(res_mch["wav_files"][0], "rb") as wf:
            assert wf.getnchannels() == 2 and wf.getframerate() == 44100 and wf.getnframes() % CD_SECTOR_FRAMES == 0

        # export_files_to_redbook_cd from direct DSD bytes -> DSF -> WAV+CUE
        dsf_p = os.path.join(tmp, "single.dsf")
        with StreamingDsfWriter(dsf_p, 2, 2822400) as dw:
            dw.write_planar(st_trks[0].channel_data)
        res_files = export_files_to_redbook_cd([dsf_p], os.path.join(tmp, "files_cd"), album_title="DSF CD")
        assert len(res_files["wav_files"]) == 1 and os.path.isfile(res_files["cue_path"])

        # Sanity check direct helper decimate_dsd_bytes_to_pcm44k
        pcm44 = decimate_dsd_bytes_to_pcm44k(st_trks[0].channel_data, sample_rate=2822400)
        assert pcm44.ndim == 2 and pcm44.shape[1] == 2 and pcm44.shape[0] > 5000


def test_5_chunked_dst_encoding_bounded_ram_and_alignment():
    """Verify DST chunked encoding slices DSF on exact LCM(4096, 4704) boundaries with bounded temp files."""
    from unittest.mock import patch
    from sacd_studio.core import dst_encoder

    # 2 quanta + half quantum = 2 * 602,112 + 301,056 bytes/ch -> 3 chunks with chunk_quanta=1
    q_bytes = dst_encoder._DSF_QUANTUM_BYTES_PER_CH
    total_per_ch = q_bytes * 2 + (q_bytes // 2)
    ch0 = bytes([0xAA]) * total_per_ch
    ch1 = bytes([0x55]) * total_per_ch

    seen_calls = []

    def _fake_encode(in_dsf: str, out_dff: str, title: str = "") -> str:
        ch, _ct, sr, sc, bs, _off, payload_b = dst_encoder._read_dsf_header(in_dsf)
        seen_calls.append((ch, sr, sc, bs, payload_b))
        with open(out_dff, "wb") as f:
            f.write(b"FAKE")
        return out_dff

    def _fake_iter(path: str):
        yield b"\x01\x02"

    prog_vals = []
    with tempfile.TemporaryDirectory(prefix="sacd_v152_dst_") as tmp:
        big_dsf = os.path.join(tmp, "big.dsf")
        with StreamingDsfWriter(big_dsf, 2, 2822400) as dw:
            dw.write_planar([ch0, ch1])

        with patch.object(dst_encoder, "encode_dsf_file_to_dst_dff", side_effect=_fake_encode), \
             patch.object(dst_encoder, "iter_dst_frames_from_dff", side_effect=_fake_iter):
            frames = list(
                dst_encoder.iter_dst_frames_from_dsf_chunked(
                    big_dsf,
                    title="Long Track",
                    chunk_quanta=1,
                    progress_cb=prog_vals.append,
                )
            )

        assert len(frames) == 3
        assert len(seen_calls) == 3
        # Non-final chunks are exact multiples of LCM(4096, 4704) = 602,112 B/ch
        assert seen_calls[0] == (2, 2822400, q_bytes * 8, 4096, q_bytes * 2)
        assert seen_calls[1] == (2, 2822400, q_bytes * 8, 4096, q_bytes * 2)
        assert seen_calls[2][0] == 2 and seen_calls[2][3] == 4096
        assert prog_vals[-1] == 1.0 and all(a <= b for a, b in zip(prog_vals, prog_vals[1:]))

        # Also verify encode_planar_chunk_to_dst_frames cleans up temp files
        work_sub = os.path.join(tmp, "work")
        os.makedirs(work_sub, exist_ok=True)
        with patch.object(dst_encoder, "encode_dsf_file_to_dst_dff", side_effect=_fake_encode), \
             patch.object(dst_encoder, "iter_dst_frames_from_dff", side_effect=_fake_iter):
            c_frames = list(
                dst_encoder.encode_planar_chunk_to_dst_frames(
                    [b"\x69" * 4704, b"\x69" * 4704],
                    sample_rate=2822400,
                    title="Tail",
                    tmp_dir=work_sub,
                )
            )
        assert c_frames == [b"\x01\x02"]
        assert os.listdir(work_sub) == []


def test_6_streaming_reauthor_bounded_ram_and_percentages():
    """Verify streaming reauthor_sacd_iso emits chunk-level DST progress and never buffers whole ISOs."""
    from unittest.mock import patch
    from sacd_studio.core import sacd_reauthor
    from sacd_studio.core.sacd_extractor import inspect_sacd_iso, verify_sacd_iso

    with tempfile.TemporaryDirectory(prefix="sacd_v153_reauth_") as tmp:
        src_iso = os.path.join(tmp, "src.iso")
        plain_out = os.path.join(tmp, "out_plain.iso")
        dst_out = os.path.join(tmp, "out_dst.iso")

        # 2 tracks x 300 frames = ~4s each (enough to verify multi-track streaming & progress)
        t1 = _make_dsd_track("First", 2, frames=300, seed=11)
        t2 = _make_dsd_track("Second", 2, frames=300, seed=22)
        build_sacd_iso(tracks=[t1, t2], output_iso_path=src_iso, album_title="Reauth Stream")

        # 1. Plain streaming repack preserves integrity & emits incremental percentages
        prog_plain = []
        sacd_reauthor.reauthor_sacd_iso(
            src_iso,
            plain_out,
            keep_stereo=True,
            keep_mch=False,
            use_dst=False,
            workers=4,
            progress_cb=lambda s, t, m: prog_plain.append((s, t, m)),
        )
        assert verify_sacd_iso(inspect_sacd_iso(plain_out)).passed
        assert any("%" in m for _, _, m in prog_plain), f"Expected percentage in progress messages: {prog_plain}"
        assert prog_plain[-1][0] == prog_plain[-1][1]

        # 2. DST streaming compression encodes in bounded parallel chunks (mocked cladst) and emits % progress
        from sacd_studio.core import dst_encoder
        seen_chunk_bytes = []

        def _fake_dsf_enc(in_dsf: str, out_dff: str, title: str = "") -> str:
            _ch, _ct, _sr, sc, _bs, _off, _pb = dst_encoder._read_dsf_header(in_dsf)
            seen_chunk_bytes.append(sc // 8)
            with open(out_dff, "wb") as f:
                f.write(b"FAKE")
            return out_dff

        def _fake_iter_dff(path: str):
            for _ in range(100):
                yield b"\xAA\xBB\xCC\xDD"

        prog_dst = []
        with patch.object(sacd_reauthor, "DST_CHUNK_BYTES_PER_CH", 4704 * 100), \
             patch.object(dst_encoder, "encode_dsf_file_to_dst_dff", side_effect=_fake_dsf_enc), \
             patch.object(dst_encoder, "iter_dst_frames_from_dff", side_effect=_fake_iter_dff):
            res_dst = sacd_reauthor.reauthor_sacd_iso(
                src_iso,
                dst_out,
                keep_stereo=True,
                keep_mch=False,
                use_dst=True,
                workers=4,
                progress_cb=lambda s, t, m: prog_dst.append((s, t, m)),
            )

        assert res_dst["use_dst"] is True
        assert os.path.isfile(dst_out)
        # Each track (300 frames) must be split into 3 bounded chunks of 100 frames
        assert len(seen_chunk_bytes) == 6
        assert all(b == 4704 * 100 for b in seen_chunk_bytes)
        assert any("(33%)" in m or "(66%)" in m for _, _, m in prog_dst), f"Expected chunk % in: {prog_dst}"
        # Monotonic overall step progression
        steps = [s for s, _, _ in prog_dst]
        assert all(a <= b for a, b in zip(steps, steps[1:]))

        # 3. Ensure inspect_tab.py tracks overall percentage/ETA in all 3 progress callbacks
        with open("sacd_studio/ui/tabs/inspect_tab.py", "r", encoding="utf-8") as fh:
            inspect_tab_src = fh.read()
        assert inspect_tab_src.count("tracker.update(step, total, msg)") == 3


def test_7_v154_simd_fused_sdm_interleave_and_io():
    """Verify AVX2 FIR, fused C upsample+modulate parity, C interleaver/de-interleaver, buffered DFF, and batched ISO reads."""
    import ctypes
    import struct
    from unittest.mock import patch
    from sacd_studio.core import dst_encoder
    from sacd_studio.core.sacd_extractor import _iter_sector_payloads, _read_sectors
    from sacd_studio.dsp.sdm_native import _SdmStateEx, load_sdm_library

    dll = load_sdm_library()
    assert dll is not None, "Native libsdm5 must be compiled for v1.54 parity checks"

    # 1. Fused C upsample8x + modulate bit-exact parity vs separate FIR + sdm_modulate_ex
    rng = np.random.default_rng(154)
    sig = (0.3 * np.sin(np.linspace(0, 40 * np.pi, 1024)) + 0.05 * rng.standard_normal(1024)).astype(np.float32)

    m_sep = StreamingDsdModulator(channels=1, sdm_order="7th", sdm_dither="tpdf", dsd_preset="fast", workers=2)
    m_fus = StreamingDsdModulator(channels=1, sdm_order="7th", sdm_dither="tpdf", dsd_preset="fast", workers=1)
    try:
        # Force separate path for m_sep (fir_workers=2) and fused path for m_fus (fir_workers=1)
        out_sep = m_sep._run_channel(0, sig, is_last=True, fir_workers=2)
        out_fus = m_fus._run_channel(0, sig, is_last=True, fir_workers=1)
    finally:
        m_sep.close()
        m_fus.close()
    assert len(out_sep) == 1024 and out_fus == out_sep

    # 2. Native C interleave/de-interleave exact round-trip for 2ch and 6ch
    for ch in (2, 6):
        n_b = 4704
        planes = [rng.integers(0, 256, size=n_b, dtype=np.uint8).tobytes() for _ in range(ch)]
        in_ptrs = (ctypes.POINTER(ctypes.c_uint8) * ch)(
            *(ctypes.cast(p, ctypes.POINTER(ctypes.c_uint8)) for p in planes)
        )
        inter = (ctypes.c_uint8 * (n_b * ch))()
        dll.sdm_interleave_bytes(in_ptrs, ch, n_b, inter)
        inter_b = bytes(inter)
        for c in range(ch):
            assert inter_b[c::ch] == planes[c]

        out_bufs = [(ctypes.c_uint8 * n_b)() for _ in range(ch)]
        out_ptrs = (ctypes.POINTER(ctypes.c_uint8) * ch)(*out_bufs)
        dll.sdm_deinterleave_bytes(inter, ch, n_b, out_ptrs)
        for c in range(ch):
            assert bytes(out_bufs[c]) == planes[c]

    with tempfile.TemporaryDirectory(prefix="sacd_v154_io_") as tmp:
        # 3. Buffered iter_dst_frames_from_dff handles odd-sized DSTF payloads with pad byte
        def _ck(cid: bytes, payload: bytes) -> bytes:
            pad = b"\x00" if (len(payload) % 2 == 1) else b""
            return cid + struct.pack(">Q", len(payload)) + payload + pad

        expected_frames = [b"\x01\x02\x03", b"\x04\x05\x06\x07", b"\xAA\xBB\xCC\xDD\xEE"]
        dst_body = b"".join(_ck(b"DSTF", fr) for fr in expected_frames)
        dff_data = b"FRM8" + struct.pack(">Q", 4 + len(dst_body) + 12) + b"DSD " + _ck(b"DST ", dst_body)
        dff_path = os.path.join(tmp, "odd.dff")
        with open(dff_path, "wb") as f:
            f.write(dff_data)
        assert list(dst_encoder.iter_dst_frames_from_dff(dff_path)) == expected_frames

        # 4. Batched _iter_sector_payloads matches _read_sectors byte-for-byte on 2048B & 2064B files
        raw_2048 = rng.integers(0, 256, size=100 * 2048, dtype=np.uint8).tobytes()
        p2048 = os.path.join(tmp, "s2048.bin")
        with open(p2048, "wb") as f:
            f.write(raw_2048)
        with open(p2048, "rb") as f:
            batched = list(_iter_sector_payloads(f, 2048, 0, 5, 70, batch_sectors=16))
            expected = [_read_sectors(f, 2048, 0, 5 + i, 1) for i in range(70)]
        assert batched == expected

        sec2064_list = [b"\x11" * 12 + raw_2048[i * 2048 : (i + 1) * 2048] + b"\x22" * 4 for i in range(100)]
        p2064 = os.path.join(tmp, "s2064.bin")
        with open(p2064, "wb") as f:
            f.write(b"".join(sec2064_list))
        with open(p2064, "rb") as f:
            batched_64 = list(_iter_sector_payloads(f, 2064, 12, 3, 65, batch_sectors=13))
            expected_64 = [_read_sectors(f, 2064, 12, 3 + i, 1) for i in range(65)]
        assert batched_64 == expected_64

        # 5. Parallel iter_dst_frames_from_dsf_chunked preserves exact chunk order & cleans temp files
        q_b = dst_encoder._DSF_QUANTUM_BYTES_PER_CH
        big_dsf = os.path.join(tmp, "par.dsf")
        with StreamingDsfWriter(big_dsf, 2, 2822400) as dw:
            dw.write_planar([bytes([0x69]) * (q_b * 5), bytes([0x96]) * (q_b * 5)])

        order_map = {}

        def _mock_enc(in_dsf: str, out_dff: str, title: str = "") -> str:
            idx_tag = os.path.basename(in_dsf).encode("ascii")
            order_map[out_dff] = idx_tag
            with open(out_dff, "wb") as f:
                f.write(b"X")
            return out_dff

        def _mock_iter(path: str):
            yield order_map[path]

        with patch.object(dst_encoder, "encode_dsf_file_to_dst_dff", side_effect=_mock_enc), \
             patch.object(dst_encoder, "iter_dst_frames_from_dff", side_effect=_mock_iter):
            got = list(dst_encoder.iter_dst_frames_from_dsf_chunked(big_dsf, chunk_quanta=1, workers=4))
        assert got == [f"sub_{i}.dsf".encode("ascii") for i in range(5)]


def test_8_v155_packer_stripper_streaming_and_ui_pct():
    """Verify v1.55 C stereo 3-in-14 packer parity, 2064B strip+verify, streaming fingerprint/extract, UI %, and CI."""
    import ctypes
    from sacd_studio.core.sacd_builder import (
        DSD_FRAME_BYTES_PER_CH,
        SECTOR_SIZE,
        _frames_to_msf,
        _make_audio_sector,
    )
    from sacd_studio.core.sacd_editor import _dvd_edc, convert_2064_to_2048_iso
    from sacd_studio.core.sacd_extractor import (
        _stream_iso_track_to_dsf,
        compute_file_dsd_fingerprint,
        inspect_sacd_iso,
        verify_sacd_iso,
    )
    from sacd_studio.dsp.sdm_native import load_sdm_library

    dll = load_sdm_library()
    assert dll is not None

    # 1. Native C stereo 3-in-14 sector packer byte-exact parity vs Python _make_audio_sector
    rng = np.random.default_rng(155)
    ch0 = rng.integers(0, 256, size=3 * DSD_FRAME_BYTES_PER_CH, dtype=np.uint8).tobytes()
    ch1 = rng.integers(0, 256, size=3 * DSD_FRAME_BYTES_PER_CH, dtype=np.uint8).tobytes()
    for base_idx in (0, 74, 4499, 12345):
        out_c = (ctypes.c_uint8 * (14 * SECTOR_SIZE))()
        dll.sdm_pack_stereo_3_in_14(
            ctypes.cast(ch0, ctypes.POINTER(ctypes.c_uint8)),
            ctypes.cast(ch1, ctypes.POINTER(ctypes.c_uint8)),
            base_idx,
            out_c,
        )
        frames = []
        for fi in range(3):
            s = fi * DSD_FRAME_BYTES_PER_CH
            e = s + DSD_FRAME_BYTES_PER_CH
            inter = bytearray(2 * DSD_FRAME_BYTES_PER_CH)
            inter[0::2] = ch0[s:e]
            inter[1::2] = ch1[s:e]
            frames.append(bytes(inter))
        f0, f1, f2 = frames
        tc0, tc1, tc2 = _frames_to_msf(base_idx), _frames_to_msf(base_idx + 1), _frames_to_msf(base_idx + 2)
        py_14 = b"".join([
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
        ])
        assert bytes(out_c) == py_14

    with tempfile.TemporaryDirectory(prefix="sacd_v155_") as tmp:
        # 2. Streaming ISO extract & streaming canonical fingerprint parity
        iso_2048 = os.path.join(tmp, "clean.iso")
        t1 = _make_dsd_track("One", 2, frames=30, seed=101)
        build_sacd_iso(tracks=[t1], output_iso_path=iso_2048, album_title="V155 Test")
        disc = inspect_sacd_iso(iso_2048)
        assert verify_sacd_iso(disc).passed
        dsf_out = os.path.join(tmp, "one.dsf")
        fcnt, is_dst = _stream_iso_track_to_dsf(disc, disc.areas[0], disc.areas[0].tracks[0], dsf_out)
        assert fcnt == 30 and not is_dst
        fp_iso = compute_file_dsd_fingerprint(iso_2048)
        fp_dsf = compute_file_dsd_fingerprint(dsf_out)
        assert fp_iso["sha256"] == fp_dsf["sha256"]

        # 3. Single-pass 2064B -> 2048B C stripper + EDC verification
        with open(iso_2048, "rb") as f:
            raw_clean = f.read()
        n_sec = len(raw_clean) // 2048
        iso_2064 = os.path.join(tmp, "raw2064.iso")
        iso_2064_bad = os.path.join(tmp, "raw2064_bad.iso")
        with open(iso_2064, "wb") as f_ok, open(iso_2064_bad, "wb") as f_bad:
            for i in range(n_sec):
                s2060 = b"\x00" * 12 + raw_clean[i * 2048 : (i + 1) * 2048]
                edc = _dvd_edc(s2060)
                f_ok.write(s2060 + edc)
                bad_edc = bytes([edc[0] ^ 0xFF]) + edc[1:] if i in (5, 20) else edc
                f_bad.write(s2060 + bad_edc)

        res_ok = convert_2064_to_2048_iso(iso_2064, os.path.join(tmp, "strip_ok.iso"), verify_edc=True)
        assert res_ok["edc_errors"] == 0 and res_ok["sectors_converted"] == n_sec
        res_bad = convert_2064_to_2048_iso(iso_2064_bad, os.path.join(tmp, "strip_bad.iso"), verify_edc=True)
        assert res_bad["edc_errors"] == 2

        # 4. UI live percentage/ETA formatting present in Extract, Batch, and Transcode tabs
        with open("sacd_studio/ui/tabs/extract_tab.py", "r", encoding="utf-8") as fh:
            assert fh.read().count("tracker.update(step, total, msg)") == 2
        with open("sacd_studio/ui/tabs/batch_tab.py", "r", encoding="utf-8") as fh:
            assert "tracker.update(j_idx + j_frac, total_jobs" in fh.read()
        with open("sacd_studio/ui/tabs/transcode_tab.py", "r", encoding="utf-8") as fh:
            tc_src = fh.read()
            assert "cd_tracker.update(s, tot, m)" in tc_src and "100% — Completed" in tc_src

        # 5. CI workflow deduplicates branch/tag EXE builds with concurrency
        with open(".github/workflows/build-exe.yml", "r", encoding="utf-8") as fh:
            yml = fh.read()
            assert "concurrency:" in yml
            assert "startsWith(github.ref, 'refs/tags/v') || github.event_name == 'workflow_dispatch'" in yml


def test_9_v156_eta_diskcheck_artwork_and_isodiff():
    """Verify ProgressTracker ETA/speed, disk checks & checkpoints, cover optimization, and ISO-to-ISO diff."""
    import io
    import shutil
    import time
    from PIL import Image

    from sacd_studio.core.artwork import (
        DEFAULT_MAX_COVER_DIM,
        get_image_info,
        optimize_cover_art_bytes,
        prepare_cover_for_iso_dir,
        save_optimized_cover_art,
    )
    from sacd_studio.core.disk_check import (
        check_disk_space,
        estimate_cd_export_bytes,
        estimate_extract_bytes,
        estimate_iso_build_bytes,
        estimate_reauthor_bytes,
        load_batch_checkpoint,
        save_batch_checkpoint,
    )
    from sacd_studio.core.iso_diff import compare_sacd_isos, format_iso_diff_report
    from sacd_studio.core.progress import ProgressTracker, format_duration_eta
    from sacd_studio.core.sacd_editor import patch_sacd_iso_metadata
    from sacd_studio.ui.theme import BatchJob

    # 1. ProgressTracker formatting (realtime x, MB/s, and ETA)
    assert format_duration_eta(0) == "00:00"
    assert format_duration_eta(125) == "02:05"
    assert format_duration_eta(3661) == "01:01:01"

    tr_rt = ProgressTracker(audio_duration_sec=100.0)
    tr_rt.start_time = time.monotonic() - 1.0
    frac_rt, lbl_rt = tr_rt.update(25, 100, "Encoding")
    assert abs(frac_rt - 0.25) < 1e-6
    assert "25% — Encoding" in lbl_rt
    assert "x • ETA " in lbl_rt

    tr_mb = ProgressTracker(total_bytes=100 * 1024 * 1024)
    tr_mb.start_time = time.monotonic() - 2.0
    frac_mb, lbl_mb = tr_mb.update(50, 100, "Copying")
    assert abs(frac_mb - 0.5) < 1e-6
    assert "MB/s • ETA " in lbl_mb

    with tempfile.TemporaryDirectory(prefix="sacd_v156_") as tmp:
        # 2. Disk-space pre-check & estimators + batch checkpoint round-trip
        ok_res = check_disk_space(tmp, 1024, 1024)
        assert ok_res.ok and "Disk OK" in ok_res.message
        low_res = check_disk_space(tmp, 1024 ** 6, 0)
        assert not low_res.ok and "Low disk space" in low_res.message

        t1 = _make_dsd_track("Track A", 2, frames=25, seed=11)
        t2 = _make_dsd_track("Track B", 2, frames=25, seed=22)
        out_b, tmp_b = estimate_iso_build_bytes([t1, t2], [], use_dst=False)
        out_dst, tmp_dst = estimate_iso_build_bytes([t1, t2], [], use_dst=True)
        assert out_b > out_dst > 0 and tmp_dst >= tmp_b > 0

        cd_out, cd_tmp = estimate_cd_export_bytes(600.0, 200.0)
        assert cd_out > 0 and cd_tmp > 0

        ckpt = os.path.join(tmp, "queue.sacdbatch")
        jobs = [
            BatchJob(job_type="author", source="/a", output="/a.iso", options={"use_dst": True}, status="Done"),
            BatchJob(job_type="extract", source="/b.iso", output="/b", options={"fmt": "dsf"}, status="Pending"),
        ]
        save_batch_checkpoint(ckpt, jobs)
        loaded = load_batch_checkpoint(ckpt)
        assert len(loaded) == 2
        assert loaded[0]["status"] == "Done" and loaded[0]["options"]["use_dst"] is True
        assert loaded[1]["job_type"] == "extract" and loaded[1]["status"] == "Pending"

        # 3. Artwork optimization (2000x1600 RGBA PNG -> <=1400 px RGB JPEG)
        big_png = os.path.join(tmp, "big_cover.png")
        img = Image.new("RGBA", (2000, 1600), (40, 120, 200, 180))
        img.save(big_png, format="PNG")
        opt_bytes, mime, ow, oh = optimize_cover_art_bytes(big_png, max_dim=DEFAULT_MAX_COVER_DIM)
        assert mime == "image/jpeg" and (ow, oh) == (1400, 1120)
        with Image.open(io.BytesIO(opt_bytes)) as opt_im:
            assert opt_im.mode == "RGB"
            assert max(opt_im.size) <= DEFAULT_MAX_COVER_DIM
            assert opt_im.size == (1400, 1120)

        out_jpg = os.path.join(tmp, "opt_cover.jpg")
        saved_p, sw, sh, sbytes = save_optimized_cover_art(big_png, out_jpg, max_dim=1400)
        assert saved_p == out_jpg and (sw, sh) == (1400, 1120) and sbytes > 0
        iw, ih, ifmt = get_image_info(out_jpg)
        assert (iw, ih) == (1400, 1120) and ifmt == "JPEG"

        cov_dir = os.path.join(tmp, "iso_dir")
        os.makedirs(cov_dir, exist_ok=True)
        iso_cov = prepare_cover_for_iso_dir(big_png, cov_dir, max_dim=1400)
        assert iso_cov and os.path.basename(iso_cov) == "Cover.jpg" and os.path.isfile(iso_cov)

        # 4. ISO-to-ISO Diff / Bit-Exact verification
        iso_a = os.path.join(tmp, "iso_a.iso")
        iso_b_meta = os.path.join(tmp, "iso_b_meta.iso")
        iso_c_diff = os.path.join(tmp, "iso_c_diff.iso")
        build_sacd_iso(tracks=[t1, t2], output_iso_path=iso_a, album_title="Original Album", album_artist="Artist A")
        shutil.copy2(iso_a, iso_b_meta)
        patch_sacd_iso_metadata(iso_b_meta, album_title="Renamed Album", album_artist="Artist A")

        t2_alt = _make_dsd_track("Track B", 2, frames=25, seed=99)
        build_sacd_iso(tracks=[t1, t2_alt], output_iso_path=iso_c_diff, album_title="Original Album", album_artist="Artist A")

        disc_a = inspect_sacd_iso(iso_a)
        re_out, re_tmp = estimate_reauthor_bytes(disc_a, keep_stereo=True, keep_mch=False, use_dst=True)
        assert re_out > 0 and re_tmp > 0
        ex_out, ex_tmp = estimate_extract_bytes(disc_a.areas[0], disc_a.areas[0].tracks, "flac", pcm_rate=88200)
        assert ex_out > 0 and ex_tmp > 0

        diff_same = compare_sacd_isos(iso_a, iso_a, compute_fingerprints=True)
        assert diff_same.audio_identical is True
        assert diff_same.metadata_diffs == []

        diff_meta = compare_sacd_isos(iso_a, iso_b_meta, compute_fingerprints=True)
        assert diff_meta.audio_identical is True
        assert any("Title" in d or "Renamed Album" in d for d in diff_meta.metadata_diffs)
        txt = format_iso_diff_report(diff_meta)
        assert "BIT-EXACT MATCH (100% LOSSLESS)" in txt and "Renamed Album" in txt

        diff_audio = compare_sacd_isos(iso_a, iso_c_diff, compute_fingerprints=True)
        assert diff_audio.audio_identical is False
        assert sum(1 for td in diff_audio.track_diffs if td.audio_match is True) == 1
        assert sum(1 for td in diff_audio.track_diffs if td.audio_match is False) == 1


def test_10_v160_library_preflight_report_c_decimator_and_ci():
    """Verify all 8 v1.60 additions: native C decimator, ISO library, pre-flight, comparison report, Burn ISO->CD, queue reorder, smoke test, and multi-OS CI."""
    import ctypes
    import wave
    from PIL import Image

    from sacd_studio.core.iso_library import (
        filter_library_entries,
        load_library_cache,
        save_library_cache,
        scan_iso_library,
    )
    from sacd_studio.dsp.comparison_report import generate_comparison_report
    from sacd_studio.dsp.dsd_to_cd import _build_dsd_stage1_byte_lut
    from sacd_studio.dsp.preflight import (
        analyze_pcm_preflight_array,
        format_preflight_report,
        run_tracks_preflight,
    )
    from sacd_studio.dsp.sdm_native import load_sdm_library

    # 1. Native C multi-stage decimator parity (dsd_stage1_lut_decimate8 & fir_decimate_f64)
    dll = load_sdm_library()
    assert dll is not None, "Native libsdm5 must be compiled for v1.60 decimator checks"
    lut_c = np.ascontiguousarray(_build_dsd_stage1_byte_lut(16, 0.0496, 12.0), dtype=np.float64)
    n_bytes = 256
    pad_bytes = 16
    rng = np.random.default_rng(160)
    raw = rng.integers(0, 256, size=pad_bytes + n_bytes, dtype=np.uint8)
    out_c = np.zeros(n_bytes, dtype=np.float64)
    dll.dsd_stage1_lut_decimate8(
        raw.ctypes.data_as(ctypes.POINTER(ctypes.c_uint8)),
        n_bytes,
        lut_c.ctypes.data_as(ctypes.POINTER(ctypes.c_double)),
        16,
        out_c.ctypes.data_as(ctypes.POINTER(ctypes.c_double)),
    )
    # Reference NumPy calculation
    k_idx = np.arange(16, dtype=np.intp)[None, :] + np.arange(n_bytes, dtype=np.intp)[:, None]
    out_ref = np.sum(lut_c[np.arange(16, dtype=np.intp)[None, :], raw[k_idx]], axis=1)
    assert float(np.max(np.abs(out_c - out_ref))) < 1e-12

    taps = np.linspace(-0.05, 0.15, 65, dtype=np.float64)
    rev_taps = np.ascontiguousarray(taps[::-1], dtype=np.float64)
    x = rng.standard_normal(400).astype(np.float64)
    decim = 4
    n_out = (len(x) - len(taps)) // decim + 1
    y_c = np.zeros(n_out, dtype=np.float64)
    dll.fir_decimate_f64(
        x.ctypes.data_as(ctypes.POINTER(ctypes.c_double)),
        n_out,
        rev_taps.ctypes.data_as(ctypes.POINTER(ctypes.c_double)),
        len(rev_taps),
        decim,
        0,
        y_c.ctypes.data_as(ctypes.POINTER(ctypes.c_double)),
    )
    y_ref = np.array([float(np.dot(x[i * decim : i * decim + len(taps)], rev_taps)) for i in range(n_out)])
    assert float(np.max(np.abs(y_c - y_ref))) < 1e-12

    with tempfile.TemporaryDirectory(prefix="sacd_v160_") as tmp:
        # 2. ISO Library scanner, sidecars (_DR.txt, Cover.jpg), filtering, and cache round-trip
        lib_a = os.path.join(tmp, "album_a")
        lib_b = os.path.join(tmp, "album_b")
        os.makedirs(lib_a, exist_ok=True)
        os.makedirs(lib_b, exist_ok=True)
        iso_st = os.path.join(lib_a, "blue_lines.iso")
        iso_mc = os.path.join(lib_b, "surround_live.iso")
        build_sacd_iso(
            tracks=[_make_dsd_track("Safe From Harm", 2, frames=20, seed=31)],
            output_iso_path=iso_st,
            album_title="Blue Lines",
            album_artist="Massive Attack",
        )
        build_sacd_iso(
            mch_tracks=[_make_dsd_track("Live Intro", 6, frames=20, seed=32)],
            output_iso_path=iso_mc,
            album_title="Live 5.1",
            album_artist="Demo Quartet",
        )
        with open(os.path.join(lib_a, "blue_lines_DR.txt"), "w", encoding="utf-8") as f:
            f.write("Official DR value: DR12\n")
        Image.new("RGB", (64, 64), (20, 80, 140)).save(os.path.join(lib_a, "Cover.jpg"), format="JPEG")
        with open(os.path.join(lib_a, "blue_lines_info.txt"), "w", encoding="utf-8") as f:
            f.write("Integrity: OK\n")

        entries = scan_iso_library([tmp])
        assert len(entries) == 2
        st_e = next(e for e in entries if e.album_title == "Blue Lines")
        mc_e = next(e for e in entries if e.album_title == "Live 5.1")
        assert st_e.dr_score == 12 and st_e.verified_status == "Verified" and st_e.cover_path.endswith("Cover.jpg")
        assert st_e.has_stereo and not st_e.has_mch
        assert mc_e.has_mch and not mc_e.has_stereo
        assert len(filter_library_entries(entries, query="massive")) == 1
        assert len(filter_library_entries(entries, area_filter="mch")) == 1
        assert len(filter_library_entries(entries, codec_filter="plain")) == 2

        cache_path = os.path.join(tmp, "lib_cache.json")
        save_library_cache(cache_path, entries)
        reloaded = load_library_cache(cache_path)
        assert len(reloaded) == 2 and {e.album_title for e in reloaded} == {"Blue Lines", "Live 5.1"}
        rescanned = scan_iso_library([tmp], existing_cache=reloaded)
        assert len(rescanned) == 2 and next(e for e in rescanned if e.album_title == "Blue Lines").dr_score == 12

        # 3. Pre-Flight Loudness / True-Peak / DC / Clipping / Mixed-Rate checks
        sr = 44100
        t = np.arange(sr, dtype=np.float64) / sr
        hot_clipped_dc = np.clip(1.3 * np.sin(2.0 * np.pi * 997.0 * t) + 0.05, -1.0, 1.0)
        hot_stereo = np.column_stack([hot_clipped_dc, hot_clipped_dc])
        pf_hot = analyze_pcm_preflight_array(hot_stereo, sr, title="HotTrack")
        assert pf_hot.true_peak_dbfs > 0.0
        assert pf_hot.clipped_samples > 0
        assert pf_hot.dc_offset > 0.005
        assert len(pf_hot.warnings) >= 3

        wav_a = os.path.join(tmp, "a_44k.wav")
        wav_b = os.path.join(tmp, "b_48k.wav")
        for wp, wsr, amp in ((wav_a, 44100, 0.35), (wav_b, 48000, 0.99)):
            tt = np.arange(wsr, dtype=np.float64) / wsr
            sig = amp * np.sin(2.0 * np.pi * 1000.0 * tt)
            pcm16 = np.clip(np.round(np.column_stack([sig, sig]) * 32767.0), -32768, 32767).astype("<i2")
            with wave.open(wp, "wb") as wf:
                wf.setnchannels(2)
                wf.setsampwidth(2)
                wf.setframerate(wsr)
                wf.writeframes(pcm16.tobytes())

        class _MockTrk:
            def __init__(self, p, s, title):
                self.source_path = p
                self.sample_rate = s
                self.channels = 2
                self.title = title

        rep = run_tracks_preflight(
            [_MockTrk(wav_a, 44100, "Clean 44k"), _MockTrk(wav_b, 48000, "Hot 48k")],
            scan_lufs=False,
        )
        assert not rep.passed
        assert any("Mixed sample rates" in w for w in rep.album_warnings)
        rep_txt = format_preflight_report(rep)
        assert "Pre-Flight Loudness" in rep_txt and "Hot 48k" in rep_txt

        # 4. Before vs. After spectral & quality comparison report PNG
        out_png = os.path.join(tmp, "compare.png")
        comp = generate_comparison_report(wav_a, wav_b, out_png, max_sec=1.0, src_label="Clean", dst_label="Hot")
        assert os.path.isfile(out_png) and comp["output_png"] == out_png
        with Image.open(out_png) as cim:
            assert cim.size == (1600, 980)

    # 5. Burn Disc ISO->CD, Queue reordering, headless smoke test script, and multi-OS CI workflow
    burn_src = open("sacd_studio/ui/tabs/burn_tab.py", "r", encoding="utf-8").read()
    assert "_is_burn_iso_to_cd" in burn_src and "export_sacd_iso_to_redbook_cd" in burn_src
    batch_src = open("sacd_studio/ui/tabs/batch_tab.py", "r", encoding="utf-8").read()
    assert "_batch_move_selected" in batch_src
    tc_src = open("sacd_studio/ui/tabs/transcode_tab.py", "r", encoding="utf-8").read()
    assert "_tc_move_selected" in tc_src
    diff_src = open("sacd_studio/ui/dialogs/iso_diff_dialog.py", "r", encoding="utf-8").read()
    assert "_hook_dnd" in diff_src
    assert os.path.isfile("scripts/gui_smoke_test.py")

    yml = open(".github/workflows/build-exe.yml", "r", encoding="utf-8").read()
    assert "gui_smoke_test.py" in yml
    assert "build-linux:" in yml
    assert "build-macos:" in yml
    assert "publish-release:" in yml


def test_11_parallel_cd_decimator_c_dither_and_progress():
    """Verify native C shaped TPDF dither, parallel overlap-warmed CD decimation parity, and smooth intra-track progress."""
    import wave
    from sacd_studio.core.cd_exporter import export_files_to_redbook_cd
    from sacd_studio.dsp.dsd_to_cd import RedBookDitherer, decimate_dsd_bytes_to_pcm44k

    rng = np.random.default_rng(161)

    # 1. Native C 2nd-order noise-shaped TPDF bit-exact parity vs Python fallback
    pcm = (0.4 * np.sin(np.linspace(0, 200 * np.pi, 44100))[:, None] * np.array([[1.0, -0.7]])).astype(np.float64)
    dc = RedBookDitherer("tpdf_shaped", channels=2, seed=99)
    assert dc._shaped_fn is not None, "Native libsdm5 must expose redbook_dither_shaped_i16"
    dp = RedBookDitherer("tpdf_shaped", channels=2, seed=99)
    dp._shaped_fn = None
    assert np.array_equal(dc.process(pcm), dp.process(pcm))

    # 2. Overlap-warmed parallel decimation exact parity (DSD64 2ch, DSD64 6ch, DSD128 2ch)
    for sr, ch, nb in ((2822400, 2, 300_000), (2822400, 6, 200_000), (5644800, 2, 300_000)):
        data = [rng.integers(0, 256, size=nb, dtype=np.uint8).tobytes() for _ in range(ch)]
        ref = decimate_dsd_bytes_to_pcm44k(data, sample_rate=sr, chunk_bytes=65536, workers=1)
        par = decimate_dsd_bytes_to_pcm44k(data, sample_rate=sr, chunk_bytes=65536, workers=4)
        assert ref.shape == par.shape and float(np.max(np.abs(ref - par))) < 1e-13

    # 3. Single-track DSF -> Red Book WAV byte-exact parity & smooth monotonic progress
    with tempfile.TemporaryDirectory(prefix="sacd_cd_par_") as tmp:
        dsf = os.path.join(tmp, "single_10s.dsf")
        n_b = int(2822400 // 8 * 10)
        ch0 = rng.integers(0, 256, size=n_b, dtype=np.uint8).tobytes()
        ch1 = rng.integers(0, 256, size=n_b, dtype=np.uint8).tobytes()
        with StreamingDsfWriter(dsf, 2, 2822400) as dw:
            dw.write_planar([ch0, ch1])

        ev = []
        r1 = export_files_to_redbook_cd([dsf], os.path.join(tmp, "o1"), dither_mode="tpdf_shaped", workers=1)
        rp = export_files_to_redbook_cd(
            [dsf],
            os.path.join(tmp, "op"),
            dither_mode="tpdf_shaped",
            workers=4,
            progress_cb=lambda s, t, m: ev.append((float(s) / float(t), m)),
        )
        with wave.open(r1["wav_files"][0], "rb") as w1, wave.open(rp["wav_files"][0], "rb") as wp:
            assert w1.readframes(w1.getnframes()) == wp.readframes(wp.getnframes())
        fracs = [f for f, _ in ev]
        assert fracs[0] == 0.0 and fracs[-1] == 1.0
        assert any(0.05 < f < 0.85 for f in fracs), f"Expected intra-track Pass 1 progress, got {fracs}"
        assert all(a <= b for a, b in zip(fracs, fracs[1:]))

    # 4. Burn Disc & Transcoder wrap CD export progress with ProgressTracker
    assert "ProgressTracker" in open("sacd_studio/ui/tabs/burn_tab.py", "r", encoding="utf-8").read()
    assert "ProgressTracker" in open("sacd_studio/ui/tabs/transcode_tab.py", "r", encoding="utf-8").read()


