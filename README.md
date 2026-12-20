# SACD Studio v1.56 — Mastering, Archival & Disc Authoring Suite

[![Support on Ko-fi](https://img.shields.io/badge/Ko--fi-Support%20SACD%20Studio-FF5E5B?style=for-the-badge&logo=ko-fi&logoColor=white)](https://ko-fi.com/zgiachi)

A dark-studio desktop application (CustomTkinter GUI + full CLI) for legitimate **SACD Scarlet Book ISO authoring**, **Red Book Audio CD conversion**, **cross-platform disc burning (`SACD-R` & `Audio CD`)**, **track extraction**, **ultrasonic spectrum / TT-DR14 / L-R channel DR / EBU R128 analysis**, **streaming lossless DST shrinking & re-authoring**, **bit-exact ISO-to-ISO diff & DSD SHA-256 verification**, **2,064 B DVD-ROM EDC validation**, and **bit-exact DoP v1.1 / WASAPI Exclusive / ASIO playback**.

> **Full Reference Manual:** See [`docs/SACD_Studio_Manual.tex`](docs/SACD_Studio_Manual.tex) for the complete LaTeX user guide and an in-depth technical chapter covering the entire internal audio pipeline (native AVX2/FMA polyphase FIR, fused C Sigma-Delta Modulators, Scarlet Book 3-in-14 sector packing, DST chunking, Red Book decimation, DoP v1.1, and EDC math).

---

## Core Capabilities

### Authoring & Mastering DSP
- **Create SACD ISO:** Author 2.0 Stereo (`TWOCHTOC`), 4.0/5.0/5.1 Multichannel (`MULCHTOC`), or Dual-Area Scarlet Book SACD ISOs from `.dsf`, `.dff`, `.wv`, `.flac`, `.wav`, `.aiff`, `.m4a`, `.cue`, or lossless ISO track selections.
- **Compact `Output & Authoring` Panel + Tabbed Settings:** Advanced controls live in the tabbed **`Authoring & DSP Settings`** modal (Sigma-Delta & Resampling, Loudness & Multichannel, Disc & Authoring) with a clickable live DSP-chain summary pill, `Cancel` / `Apply` / `Reset to Defaults` staging, and Basic/Expert mode gating.
- **PCM-to-DSD64 Defaults & Safety:** Defaults to `-6 dB (PCM SACD Ref)` album headroom to match Scarlet Book reference modulation depth and avoid saturating the delta-sigma modulator on hot 0 dBFS PCM masters.
- **Native C Mastering Engine (`sdm5.c`):** Runtime-dispatched **AVX2/FMA** 8× polyphase FIR upsampler (`352.8 kHz → 2.8224 MHz`), **fused cache-resident upsample + CRFB modulation** (256-sample L1-resident blocks, zero huge `float64` buffer), **FTZ/DAZ denormal protection**, **native C planar-to-interleaved byte interleaving**, **native C stereo 3-in-14 Scarlet Book sector packer**, and **single-pass 2,064 B → 2,048 B header/EDC stripper**.
- **Modulators & Profiles:** `5th-Order CRFB`, `5th-Order Gentle`, `7th-Order CRFB`, `8th-Order CLANS`, and custom JSON CRFB profiles (orders 3–8), with `TPDF`, `RPDF`, `Shaped TPDF`, or `None` dither and `Fast` / `Balanced` / `Archival` SoXR + polyphase FIR presets.
- **Pre-SDM Mastering Chain:** Lookahead peak limiter (`-1.0 dBFS` / `SACD-Safe -3.0 dBFS`) & `tanh` soft-clipper (`-0.5 dBFS`), **HDCD 16-bit/44.1 kHz auto-decode gate**, **IEC 60908 (50/15 µs) CD de-emphasis + CUE `FLAGS PRE`**, and **EBU R128 Target LUFS** (`Album` or `Track`).
- **Multi-Core Throughput & Bounded RAM:** Overlap-warmed multi-core SDM slicing (1.0 s warm-up prefix + 32-sample lookahead), async FFmpeg chunk prefetch, streaming chunked authoring & DST encoding (`8 × 128 = 1,024` frames ≈ `13.65 s` per bounded parallel chunk), and explicit post-track buffer cleanup.

### Extraction, Red Book CD Export & Workspace Transcoder
- **Streaming SACD Extraction:** Extract ISOs to `.dsf`, `.dff`, `.wv`, `FLAC`, `WAV` (24-bit or 32-bit float), `DXD (352.8 kHz/24)`, `ALAC (.m4a)`, `AIFF`, or **Red Book Audio CD (`16-bit / 44.1 kHz + CUE`)**, with selectable gain (`+0/+3/+6 dB`), ultrasonic LPF (`24/30/40 kHz`), true-peak Clip Guard / soft-clipper, Target LUFS (`Album`/`Track`), IEC 60908 de-emphasis, ITU-R BS.775 2.0 downmix, DC block, phase invert, channel remap, CUE sheets (external/embedded), ReplayGain 2.0, and `DYNAMIC_RANGE` tags.
- **Audiophile DSD → Red Book CD Pipeline (`dsd_to_cd.py`):** Multi-stage `float64` Kaiser linear-phase FIR decimation (`>120 dB` stopband attenuation by `22.05 kHz`: 128-tap byte-LUT ÷8 → optional intermediate stage for DSD128–512 → BS.775 2.0 downmix → 97-tap ÷4 → 513-tap ÷2), 4× oversampled True Peak clip guard, stateful `TPDF` / 2nd-order noise-shaped `TPDF` dithering, and exact `588-sample` (`1/75 s`) CD-DA sector alignment with `SACD-Text` / `ISRC` `.cue` generation.
- **Workspace DSD Transcoder (`⇄ DSD Transcoder`):** Dedicated Expert tab for batch transcoding DSD128/256/512, hi-res PCM, HDCD, and Pre-Emphasis sources into DSD64 (`.dsf` / `.wv`) or Red Book Audio CD, with one-click **Send to Burn Disc**.

### Direct Disc Burning (`SACD-R` & `Audio CD`)
- **Cross-Platform Burner (`disc_burner.py` & `Burn Disc...`):** Enumerates optical drives, detects media type and free capacity (validating `4.7 GB DVD-R` / `8.5 GB DVD+R DL` and `74 / 80 min CD-R` limits), and burns Disc-At-Once (DAO) images with selectable speed (`Auto`, `2x`, `4x`, `8x`), finalize, optional verify, and eject.
- **Zero Bundled Binaries:** Uses native **Windows IMAPI2 COM** (via PowerShell), **Linux** `growisofs` / `cdrdao` / `wodim`, and **macOS** `hdiutil` / `drutil`.

### Archival Inspector, Bit-Exact Verification, Cover Art & Automation
- **Streaming ISO Inspector & Shrink:** Inspect Scarlet Book layout, DST vs Plain DSD bitrate, track LSN map, verify frame integrity, run streaming DST compression / area stripping with bounded RAM, and convert `2,064 B → 2,048 B` in a single C pass with optional DVD-ROM EDC verification (`CRC-32`, polynomial `0x80000011`).
- **ISO-to-ISO Diff / Bit-Exact Verification (`Compare...`):** Compare two SACD ISOs across sector layout, disc/track metadata, and canonical MSB-first interleaved DSD **SHA-256** fingerprints—proving 100% lossless audio equality even between Plain DSD and DST-compressed ISOs—and export a diff report.
- **Auto-Verify After Build / Shrink:** Optional toggle to run `verify_sacd_iso` automatically after authoring or shrinking, optionally saving `<stem>_info.txt` and `<stem>_DR.txt` reports alongside the ISO.
- **Live Speed, ETA & Disk-Space Pre-Check:** `ProgressTracker` displays percentage, live throughput (`x` realtime or `MB/s`), and `ETA mm:ss` across Create, Inspect/Shrink, Extract, Batch, and ISO Diff. Pre-flight `shutil.disk_usage` checks warn before authoring, shrinking, extracting, or CD export if output or temp volumes lack free space.
- **Batch Queue, Checkpoints, DR Meter & Watch Folder:** Unattended `.sacdbatch` queue with atomic JSON checkpoint save/load (resumes cleanly by skipping completed jobs), **Batch TT-DR14 Meter** (overall track DR + **per-channel L/R DR** + **L/R Peak dBFS** exported to `.txt`), and auto-ingesting Watch Folder.
- **Embedded Cover Art & Artwork Manager:** Auto-orients, flattens RGBA→RGB, and optimizes cover art to progressive JPEG (`<= 1400 px`, `q=92`) when saving `Cover.jpg` alongside ISOs or embedding into DSF ID3v2 / FLAC / ALAC, plus 56×56 preview thumbnail, dimensions/size readout, `Optimize` button, and drag-and-drop in the metadata editor.
- **Single-Instance Audition Player:** Thread-safe global singleton supporting **WASAPI Shared**, **WASAPI Exclusive**, **WASAPI DoP v1.1** (unity gain lock, alternating `0x05`/`0xFA` markers), native **Windows ASIO** (`audio_out.c`), and Expert **A/B Master vs Raw** auditioning.

---

## Repository Architecture

```text
SACD-Studio/
├── main.py                        # CLI & desktop GUI entry point
├── gui.py                         # Compatibility launcher for sacd_studio.ui.main_window
├── docs/
│   └── SACD_Studio_Manual.tex     # Complete LaTeX user & audiophile internals manual
├── sacd_studio/
│   ├── core/                      # ISO builder, extractor, reauthor, editor, cd_exporter, iso_diff,
│   │                              # artwork, disk_check, progress, DSD/DST/CUE/FLAC engines
│   ├── dsp/                       # C sigma-delta/SIMD/packer/EDC (sdm5.c), mastering, dsd_to_cd,
│   │                              # analyzer (spectrum/waveform), loudness (EBU R128 + L/R TT-DR14)
│   ├── services/                  # Single-instance player + WASAPI/ASIO (audio_out.c), disc_burner,
│   │                              # MusicBrainz lookup, tools_manager, watch_folder
│   └── ui/                        # CustomTkinter dark theme, tabs (Create, Extract, Inspect, Batch,
│                                  # Transcoder), dialogs (Authoring & DSP Settings, Burn Disc,
│                                  # ISO Diff, Metadata + Cover Preview, Tools, Spectrum), widgets
├── scripts/
│   ├── build_native.py            # Build C shared libraries (sdm5 + Windows audio_out.dll)
│   └── fetch_tools.py             # Download & SHA-256 verify cladst and WavPack binaries
├── tests/                         # Automated test suites (test_v120, test_v130, test_v140, test_v145)
├── LICENSE                        # MIT License
└── THIRD_PARTY_LICENSES.md        # Upstream licenses (cladst GPL-3.0, WavPack BSD-3-Clause, FFmpeg, etc.)
```

*(Root compatibility shims are kept at top level so existing imports and scripts resolve cleanly while source code lives inside `sacd_studio/`.)*

---

## Building from Source & Development Setup

This repository intentionally stores **no precompiled binaries** (`.exe`, `.dll`, `.so`, `.dylib`). Build the native C libraries and fetch optional CLI dependencies cleanly in two steps:

### 1. Install Python Dependencies
```bash
pip install -r requirements.txt
pip install pytest   # for running tests
```

### 2. Compile Native C Libraries (`sdm5` + Windows `audio_out.dll`)
Requires GCC (`gcc` / MinGW-w64), Clang, or MSVC Build Tools:
```bash
python scripts/build_native.py
```
Outputs go into the gitignored `bin/` directory (`libsdm5.so` on Linux, `libsdm5.dylib` on macOS, `sdm5.dll` + `audio_out.dll` on Windows). If the native SDM library is not built yet, SACD Studio automatically falls back to pure-Python NumPy modulation.

### 3. Fetch Verified External CLI Tools (`cladst`, `wavpack`/`wvunpack`)
```bash
python scripts/fetch_tools.py
```
Downloads official release archives into `bin/` and enforces SHA-256 verification prior to extraction.
On Linux/macOS you can alternatively install `wavpack`, `wvunpack`, and `ffmpeg`/`ffprobe`/`ffplay` via your OS package manager (`apt install wavpack ffmpeg` or `brew install wavpack ffmpeg`). On Windows, `FFmpeg` can also be installed directly from **Tools & Settings → Download FFmpeg**.

### 4. Run Application, CLI & Tests
```bash
# Launch Desktop GUI
python main.py

# CLI subcommands: extract, inspect, shrink, edit-meta, clean2048,
#                  transcode, cd-export, analyze, lookup, watch, check-tools
python main.py check-tools
python main.py inspect album.iso --verify --fingerprints --loudness --report info.txt
python main.py cd-export album.iso -o ./audio_cd --gain 6 --dither tpdf_shaped

# Run full pytest suite
pytest -v
```

### 5. Compile the LaTeX Manual (Optional)
```bash
pdflatex docs/SACD_Studio_Manual.tex
pdflatex docs/SACD_Studio_Manual.tex   # second pass for table of contents & cross-references
```

---

## Windows SmartScreen & Checksum Verification

The portable `SACD.Studio.exe` distributed on GitHub Releases is built directly from this repository via GitHub Actions (on release tags `v*` or manual `workflow_dispatch`), and is not signed with a paid Authenticode certificate. As a result, Windows Defender SmartScreen may show **"Windows protected your PC"** on first launch.

1. **Verify the file hash** against `SACD.Studio.exe.sha256` from the GitHub Release:
   ```powershell
   Get-FileHash .\SACD.Studio.exe -Algorithm SHA256
   ```
2. **Allow execution:**
   - In the SmartScreen prompt: click **More info** → **Run anyway**, **or**
   - Right-click `SACD.Studio.exe` → **Properties** → check **Unblock** → **Apply / OK**, **or**
   - In PowerShell: `Unblock-File -Path ".\SACD.Studio.exe"`
3. *(Optional)* You can also inspect the source and run directly via `python main.py`.

---

## Disclaimer & Intended Use

**SACD Studio** is intended strictly for **legitimate Super Audio CD authoring from user-owned masters (PCM/DSD)** and **personal archival / format preservation**.
It contains **no copy-protection circumvention, DRM bypass, cryptography keys, or hardware/console exploit mechanisms** (such as PS3/Blu-ray dumping or proprietary decryption routines), and works exclusively with unencrypted Scarlet Book `.iso` images and standard audio formats. Users are responsible for complying with applicable copyright laws.

---

## Support the Project

If you find SACD Studio useful, you can support its development on Ko-fi:

- **Ko-fi:** [https://ko-fi.com/zgiachi](https://ko-fi.com/zgiachi)

---

## License

- SACD Studio source code: **MIT License** — see [LICENSE](LICENSE).
- External third-party tools and libraries: see [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md).
