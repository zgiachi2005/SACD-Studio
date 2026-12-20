"""
Tools Manager, Portable Settings, FFmpeg Auto-Downloader, and GitHub Release Checker.
"""

import ctypes
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
import zipfile
from typing import Dict, List, Optional, Tuple

APP_VERSION = "1.55"
GITHUB_REPO = "zgiachi2005/SACD-Studio"

DEFAULT_SETTINGS = {
    "ui_mode": "basic",
    "parallel_workers": 0,
    "custom_ffmpeg_dir": "",
    "custom_sdm_profile": "",
    "watch_folder": "",
    "default_limiter": "-0.1 dBFS Limiter",
    "default_filename_template": "{track:02d} - {title}",
    "default_replaygain": False,
    "default_sdm_order": "7th-Order CRFB",
    "default_sdm_dither": "TPDF",
    "default_dsd_preset": "Balanced (SoXR)",
    "check_updates_on_start": False,
    "audio_output_mode": "wasapi_shared",
    "audio_device_id": "",
    "audio_device_name": "System Default",
    "audio_exclusive_rate": 88200,
}

FFMPEG_DOWNLOAD_URLS = [
    "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip",
    "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl.zip",
]

EXTERNAL_TOOL_MANIFEST: Dict[str, Dict[str, dict]] = {
    "wavpack": {
        "win32": {
            "version": "5.9.0",
            "license": "BSD-3-Clause",
            "url": "https://github.com/dbry/WavPack/releases/download/5.9.0/wavpack-5.9.0-x64.zip",
            "sha256": "ad5e94bcde6f4edfc859210d98f144f225805a391c633c68f6dbb15a9e52570e",
            "binaries": ("wavpack.exe", "wvunpack.exe"),
        },
    },
    "cladst": {
        "win32": {
            "version": "0.1.0",
            "license": "GPL-3.0",
            "url": "https://github.com/KyokoMiki/cladst/releases/download/v0.1.0/cladst-x86_64-pc-windows-msvc.zip",
            "sha256": "4796226fce334deff0ba06a8370512a9fe5646786f0bb71a25874b1012499826",
            "binaries": ("cladst.exe",),
        },
        "linux": {
            "version": "0.1.0",
            "license": "GPL-3.0",
            "url": "https://github.com/KyokoMiki/cladst/releases/download/v0.1.0/cladst-x86_64-unknown-linux-gnu.tar.xz",
            "sha256": "0a522963599d458ff6c8a18491f56cdd44b60e850183780c2f32fb931c72053d",
            "binaries": ("cladst",),
        },
        "darwin_arm64": {
            "version": "0.1.0",
            "license": "GPL-3.0",
            "url": "https://github.com/KyokoMiki/cladst/releases/download/v0.1.0/cladst-aarch64-apple-darwin.tar.xz",
            "sha256": "b83d6719e17d6c665820dce532d25c2fac1c7f1cac75cd6e688cabbffb4003f1",
            "binaries": ("cladst",),
        },
        "darwin_x64": {
            "version": "0.1.0",
            "license": "GPL-3.0",
            "url": "https://github.com/KyokoMiki/cladst/releases/download/v0.1.0/cladst-x86_64-apple-darwin.tar.xz",
            "sha256": "6a03d29fafb0b3adc962f8a930025a9ac8615bc91e5a0db7d40240c41c03fc7b",
            "binaries": ("cladst",),
        },
    },
}


def get_app_root_dir() -> str:
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    here = os.path.dirname(os.path.abspath(__file__))
    if os.path.basename(here) == "services" and os.path.basename(os.path.dirname(here)) == "sacd_studio":
        return os.path.dirname(os.path.dirname(here))
    return here


def get_app_bin_dir() -> str:
    return os.path.join(get_app_root_dir(), "bin")


def get_settings_path() -> str:
    portable_path = os.path.join(get_app_root_dir(), "settings.json")
    try:
        test_dir = os.path.dirname(portable_path)
        if os.access(test_dir, os.W_OK):
            return portable_path
    except OSError:
        pass
    cfg_dir = os.path.join(os.path.expanduser("~"), ".sacd_studio")
    os.makedirs(cfg_dir, exist_ok=True)
    return os.path.join(cfg_dir, "settings.json")


def load_settings() -> dict:
    merged = dict(DEFAULT_SETTINGS)
    path = get_settings_path()
    if not os.path.isfile(path):
        return merged
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict):
                merged.update(data)
    except Exception:
        pass
    return merged


def save_settings(data: dict) -> str:
    path = get_settings_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    return path


def get_parallel_workers(requested: int = 0) -> int:
    if requested and requested > 0:
        return int(requested)
    try:
        cfg = int(load_settings().get("parallel_workers", 0) or 0)
    except (TypeError, ValueError):
        cfg = 0
    if cfg > 0:
        return cfg
    return min(8, max(1, os.cpu_count() or 4))


def find_tool_binary(name: str, extra_dirs: Optional[List[str]] = None) -> Optional[str]:
    """Locate an external CLI binary (ffmpeg, ffprobe, ffplay, wavpack, wvunpack, cladst)."""
    candidates: List[str] = []
    names = [f"{name}.exe", name] if sys.platform == "win32" else [name]

    def _add_dir(d: Optional[str]) -> None:
        if not d:
            return
        for fn in names:
            candidates.append(os.path.join(d, fn))

    if extra_dirs:
        for d in extra_dirs:
            _add_dir(d)

    if name in ("ffmpeg", "ffprobe", "ffplay"):
        custom_dir = load_settings().get("custom_ffmpeg_dir", "")
        if custom_dir:
            _add_dir(custom_dir)

    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        _add_dir(os.path.join(exe_dir, "bin"))
        _add_dir(exe_dir)
        if hasattr(sys, "_MEIPASS"):
            _add_dir(os.path.join(sys._MEIPASS, "bin"))
            _add_dir(sys._MEIPASS)

    root_dir = get_app_root_dir()
    _add_dir(os.path.join(root_dir, "bin"))
    _add_dir(root_dir)

    if sys.platform == "win32":
        _add_dir(r"C:\ffmpeg\bin")

    for c in candidates:
        if os.path.isfile(c):
            return c

    found = shutil.which(name)
    if found:
        return found
    return None


def find_sdm_library() -> Optional[str]:
    env_lib = os.environ.get("SACD_SDM_LIB", "").strip()
    if env_lib and os.path.isfile(env_lib):
        return env_lib
    if sys.platform == "win32":
        names = ("sdm5.dll",)
    elif sys.platform == "darwin":
        names = ("libsdm5.dylib", "sdm5.dylib")
    else:
        names = ("libsdm5.so", "sdm5.so")

    search_dirs: List[str] = []
    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        search_dirs.append(os.path.join(exe_dir, "bin"))
        search_dirs.append(exe_dir)
        if hasattr(sys, "_MEIPASS"):
            search_dirs.append(os.path.join(sys._MEIPASS, "bin"))
            search_dirs.append(sys._MEIPASS)

    root_dir = get_app_root_dir()
    search_dirs.extend(
        [
            os.path.join(root_dir, "bin"),
            os.path.join(root_dir, "sacd_studio", "dsp"),
            root_dir,
        ]
    )
    for d in search_dirs:
        for nm in names:
            c = os.path.join(d, nm)
            if os.path.isfile(c):
                return c
    return None


def find_audio_out_library() -> Optional[str]:
    env_lib = os.environ.get("SACD_AUDIO_OUT_LIB")
    if env_lib and os.path.isfile(env_lib):
        return env_lib
    ext = ".dll" if sys.platform == "win32" else ".so"
    candidates: List[str] = []
    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        candidates.append(os.path.join(exe_dir, "bin", f"audio_out{ext}"))
        if hasattr(sys, "_MEIPASS"):
            candidates.append(os.path.join(sys._MEIPASS, "bin", f"audio_out{ext}"))
    root_dir = get_app_root_dir()
    candidates.append(os.path.join(root_dir, "bin", f"audio_out{ext}"))
    if sys.platform != "win32":
        candidates.append(os.path.join(root_dir, "bin", "audio_out.dll"))
    for c in candidates:
        if os.path.isfile(c):
            return c
    return None


def _sdm_capabilities(lib_path: str) -> Tuple[bool, bool]:
    from sacd_studio.dsp.sdm_native import get_sdm_capabilities

    return get_sdm_capabilities(lib_path)


def check_tools_status() -> List[Dict[str, str]]:
    """Return status dicts for all external binaries and native SDM/Audio libraries."""
    results: List[Dict[str, str]] = []
    tool_specs = [
        ("cladst", "DST Encoder / Decoder", True),
        ("wavpack", "WavPack DSD Encoder", False),
        ("wvunpack", "WavPack DSD Unpacker", True),
        ("ffmpeg", "FFmpeg (PCM / ReplayGain / Player)", False),
        ("ffprobe", "FFprobe (Audio Tag Probe)", False),
        ("ffplay", "FFplay (Fallback Audition)", False),
    ]
    for name, desc, bundled in tool_specs:
        p = find_tool_binary(name)
        results.append(
            {
                "name": name,
                "description": desc,
                "status": "Available" if p else "Missing",
                "path": p or "—",
                "bundled": "Yes" if bundled else "External / bin",
            }
        )

    sdm_path = find_sdm_library()
    if sdm_path:
        has_ex, has_custom = _sdm_capabilities(sdm_path)
        if has_ex and has_custom:
            status = "Available (5th/7th/8th + Custom)"
        elif has_ex:
            status = "Available (Multi-Order 5th/7th)"
        else:
            status = "Available (Legacy 5th-Order)"
    else:
        status = "NumPy Fallback"
    results.append(
        {
            "name": "sdm5",
            "description": "Sigma-Delta Modulator + EDC C Library",
            "status": status,
            "path": sdm_path or "—",
            "bundled": "Yes",
        }
    )

    ao_path = find_audio_out_library()
    if ao_path:
        if sys.platform == "win32":
            try:
                lib = ctypes.CDLL(ao_path)
                if hasattr(lib, "audio_open_wasapi") and hasattr(lib, "audio_open_asio"):
                    ao_status = "Available (WASAPI / DoP / ASIO)"
                else:
                    ao_status = "Incomplete Exports"
            except Exception:
                ao_status = "Load Error"
        else:
            ao_status = "Windows DLL (Bundled)"
    else:
        ao_status = "Missing"
    results.append(
        {
            "name": "audio_out",
            "description": "Native Audio Engine (WASAPI / DoP / ASIO)",
            "status": ao_status,
            "path": ao_path or "—",
            "bundled": "Yes",
        }
    )
    return results


def download_ffmpeg_windows(
    target_bin_dir: Optional[str] = None,
    progress_cb=None,
    cancel_event=None,
) -> Dict[str, str]:
    """
    Download portable Windows FFmpeg essentials zip and extract
    ffmpeg.exe, ffprobe.exe, and ffplay.exe into `target_bin_dir` (default: bin/).
    """
    dest_dir = target_bin_dir or get_app_bin_dir()
    os.makedirs(dest_dir, exist_ok=True)
    needed = {"ffmpeg.exe", "ffprobe.exe", "ffplay.exe"}
    last_err: Optional[Exception] = None

    with tempfile.TemporaryDirectory(prefix="sacd_ffmpeg_dl_") as tmp:
        zip_path = os.path.join(tmp, "ffmpeg.zip")
        downloaded_ok = False

        for url in FFMPEG_DOWNLOAD_URLS:
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("Download cancelled.")
            try:
                if progress_cb:
                    progress_cb(0, 1, f"Connecting to {url.split('/')[2]}...")
                req = urllib.request.Request(url, headers={"User-Agent": f"SACD-Studio/{APP_VERSION}"})
                with urllib.request.urlopen(req, timeout=30) as resp:
                    total = int(resp.headers.get("Content-Length") or 0)
                    done = 0
                    with open(zip_path, "wb") as out:
                        while True:
                            if cancel_event is not None and cancel_event.is_set():
                                raise InterruptedError("Download cancelled.")
                            chunk = resp.read(65536)
                            if not chunk:
                                break
                            out.write(chunk)
                            done += len(chunk)
                            if progress_cb:
                                mb_done = done / (1024 * 1024)
                                mb_tot = total / (1024 * 1024) if total > 0 else 0.0
                                msg = (
                                    f"Downloading FFmpeg: {mb_done:.1f} / {mb_tot:.1f} MB"
                                    if mb_tot > 0
                                    else f"Downloading FFmpeg: {mb_done:.1f} MB"
                                )
                                progress_cb(done, total or max(done, 1), msg)
                downloaded_ok = True
                break
            except InterruptedError:
                raise
            except Exception as exc:
                last_err = exc

        if not downloaded_ok:
            raise RuntimeError(f"Failed to download FFmpeg: {last_err}")

        if progress_cb:
            progress_cb(1, 1, "Extracting ffmpeg.exe, ffprobe.exe, ffplay.exe...")

        extracted: Dict[str, str] = {}
        with zipfile.ZipFile(zip_path, "r") as zf:
            for member in zf.infolist():
                if member.is_dir():
                    continue
                base = os.path.basename(member.filename).lower()
                if base in needed and "/bin/" in member.filename.replace("\\", "/").lower():
                    target_path = os.path.join(dest_dir, base)
                    with zf.open(member, "r") as src, open(target_path, "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    extracted[base] = target_path

        if "ffmpeg.exe" not in extracted:
            raise RuntimeError("Downloaded archive did not contain bin/ffmpeg.exe.")

    return extracted


def verify_file_sha256(path: str, expected_sha256: str) -> bool:
    """Verify SHA-256 hex digest of `path` matches `expected_sha256`."""
    want = (expected_sha256 or "").strip().lower()
    if len(want) != 64:
        raise ValueError(f"Malformed expected SHA-256 digest: {expected_sha256!r}")
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower() == want


def _normalize_platform_key(platform_key: Optional[str] = None) -> str:
    if platform_key:
        return platform_key.strip().lower()
    if sys.platform == "win32":
        return "win32"
    if sys.platform == "darwin":
        mach = platform.machine().lower()
        return "darwin_arm64" if mach in ("arm64", "aarch64") else "darwin_x64"
    return "linux"


def download_and_verify_archive(
    url: str,
    expected_sha256: str,
    dest_dir: str,
    binaries: Tuple[str, ...],
    label: str = "tool",
    progress_cb=None,
    cancel_event=None,
) -> Dict[str, str]:
    """
    Download `.zip` or `.tar.xz` from `url`, verify exact SHA-256 before extraction,
    extract `binaries` cleanly into `dest_dir`, and set executable permissions on POSIX.
    """
    os.makedirs(dest_dir, exist_ok=True)
    needed = {b.lower(): b for b in binaries}
    ext = ".tar.xz" if url.lower().endswith(".tar.xz") else ".zip"

    with tempfile.TemporaryDirectory(prefix="sacd_tool_dl_") as tmp:
        arc_path = os.path.join(tmp, f"archive{ext}")
        req = urllib.request.Request(url, headers={"User-Agent": f"SACD-Studio/{APP_VERSION}"})
        h = hashlib.sha256()
        with urllib.request.urlopen(req, timeout=60) as resp:
            total = int(resp.headers.get("Content-Length") or 0)
            done = 0
            with open(arc_path, "wb") as out:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise InterruptedError(f"{label} download cancelled.")
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    out.write(chunk)
                    h.update(chunk)
                    done += len(chunk)
                    if progress_cb:
                        progress_cb(done, total or max(done, 1), f"Downloading {label}: {done / (1024 * 1024):.1f} MB")

        actual = h.hexdigest().lower()
        if actual != expected_sha256.strip().lower():
            raise ValueError(
                f"SHA-256 mismatch for {label}: expected {expected_sha256.lower()}, got {actual}"
            )

        extracted: Dict[str, str] = {}
        if ext == ".zip":
            with zipfile.ZipFile(arc_path, "r") as zf:
                for member in zf.infolist():
                    if member.is_dir():
                        continue
                    base = os.path.basename(member.filename).lower()
                    if base in needed:
                        target = os.path.join(dest_dir, needed[base])
                        with zf.open(member, "r") as src, open(target, "wb") as dst:
                            shutil.copyfileobj(src, dst)
                        if sys.platform != "win32":
                            os.chmod(target, 0o755)
                        extracted[needed[base]] = target
        else:
            with tarfile.open(arc_path, "r:xz") as tf:
                for member in tf.getmembers():
                    if not member.isfile():
                        continue
                    base = os.path.basename(member.name).lower()
                    if base in needed:
                        target = os.path.join(dest_dir, needed[base])
                        src = tf.extractfile(member)
                        if src is None:
                            continue
                        with src, open(target, "wb") as dst:
                            shutil.copyfileobj(src, dst)
                        if sys.platform != "win32":
                            os.chmod(target, 0o755)
                        extracted[needed[base]] = target

        missing = [b for b in binaries if b not in extracted]
        if missing:
            raise RuntimeError(f"Archive for {label} missing expected file(s): {missing}")
        return extracted


def download_wavpack_windows(
    target_bin_dir: Optional[str] = None,
    progress_cb=None,
    cancel_event=None,
    force: bool = False,
) -> Dict[str, str]:
    dest_dir = target_bin_dir or get_app_bin_dir()
    spec = EXTERNAL_TOOL_MANIFEST["wavpack"]["win32"]
    if not force and all(os.path.isfile(os.path.join(dest_dir, b)) for b in spec["binaries"]):
        return {b: os.path.join(dest_dir, b) for b in spec["binaries"]}
    return download_and_verify_archive(
        url=spec["url"],
        expected_sha256=spec["sha256"],
        dest_dir=dest_dir,
        binaries=spec["binaries"],
        label=f"WavPack {spec['version']}",
        progress_cb=progress_cb,
        cancel_event=cancel_event,
    )


def download_cladst(
    target_bin_dir: Optional[str] = None,
    platform_key: Optional[str] = None,
    progress_cb=None,
    cancel_event=None,
    force: bool = False,
) -> Dict[str, str]:
    dest_dir = target_bin_dir or get_app_bin_dir()
    pkey = _normalize_platform_key(platform_key)
    spec = EXTERNAL_TOOL_MANIFEST["cladst"][pkey]
    if not force and all(os.path.isfile(os.path.join(dest_dir, b)) for b in spec["binaries"]):
        return {b: os.path.join(dest_dir, b) for b in spec["binaries"]}
    return download_and_verify_archive(
        url=spec["url"],
        expected_sha256=spec["sha256"],
        dest_dir=dest_dir,
        binaries=spec["binaries"],
        label=f"cladst {spec['version']} ({pkey})",
        progress_cb=progress_cb,
        cancel_event=cancel_event,
    )


def ensure_external_tools(
    target_bin_dir: Optional[str] = None,
    platform_key: Optional[str] = None,
    progress_cb=None,
    cancel_event=None,
    force: bool = False,
) -> Dict[str, str]:
    """Ensure external CLI dependencies (`cladst` and on Windows `wavpack`/`wvunpack`) are present and SHA-256 verified."""
    dest_dir = target_bin_dir or get_app_bin_dir()
    pkey = _normalize_platform_key(platform_key)
    installed: Dict[str, str] = {}
    installed.update(
        download_cladst(
            target_bin_dir=dest_dir,
            platform_key=pkey,
            progress_cb=progress_cb,
            cancel_event=cancel_event,
            force=force,
        )
    )
    if pkey == "win32":
        installed.update(
            download_wavpack_windows(
                target_bin_dir=dest_dir,
                progress_cb=progress_cb,
                cancel_event=cancel_event,
                force=force,
            )
        )
    return installed


def _parse_ver_tuple(ver_str: str) -> Tuple[int, ...]:
    cleaned = (ver_str or "").strip().lstrip("vV")
    parts: List[int] = []
    for p in cleaned.split("."):
        digits = "".join(ch for ch in p if ch.isdigit())
        if digits:
            parts.append(int(digits))
    return tuple(parts) or (0,)


def check_for_github_update(current_version: str = APP_VERSION) -> Dict[str, object]:
    """Query GitHub Releases API for newer SACD Studio builds."""
    url = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": f"SACD-Studio/{current_version}",
            "Accept": "application/vnd.github+json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return {
                "latest_version": current_version,
                "update_available": False,
                "release_url": f"https://github.com/{GITHUB_REPO}/releases",
                "download_url": "",
                "sha256_url": "",
                "notes": "No published GitHub releases found yet.",
            }
        raise RuntimeError(f"GitHub API HTTP {exc.code}: {exc.reason}")
    except Exception as exc:
        raise RuntimeError(f"Update check failed: {exc}")

    tag = str(data.get("tag_name") or current_version)
    latest_clean = tag.lstrip("vV")

    def _norm(v: str) -> Tuple[int, int, int]:
        t = _parse_ver_tuple(v)
        if len(t) == 2 and t[1] >= 10 and t[1] % 10 == 0:
            return (t[0], t[1] // 10, 0)
        if len(t) == 2:
            return (t[0], t[1], 0)
        if len(t) >= 3:
            return (t[0], t[1], t[2])
        return (t[0], 0, 0)

    update_avail = _norm(latest_clean) > _norm(current_version)
    download_url = ""
    sha256_url = ""
    for asset in data.get("assets", []) or []:
        aname = str(asset.get("name") or "").lower()
        if aname.endswith(".exe") and not download_url:
            download_url = str(asset.get("browser_download_url") or "")
        elif aname.endswith(".sha256") and not sha256_url:
            sha256_url = str(asset.get("browser_download_url") or "")

    return {
        "latest_version": tag,
        "update_available": update_avail,
        "release_url": str(data.get("html_url") or f"https://github.com/{GITHUB_REPO}/releases"),
        "download_url": download_url,
        "sha256_url": sha256_url,
        "notes": str(data.get("body") or "").strip(),
    }


def download_and_verify_update(
    download_url: str,
    sha256_url: Optional[str],
    dest_path: str,
    progress_cb=None,
    cancel_event=None,
) -> str:
    """
    Download an update binary to `dest_path`, verify SHA-256 against `sha256_url`
    (if supplied), and return `dest_path`. Raises ValueError on checksum mismatch.
    """
    if not download_url:
        raise ValueError("Missing release download URL.")

    os.makedirs(os.path.dirname(os.path.abspath(dest_path)), exist_ok=True)
    tmp_path = dest_path + ".part"

    expected_sha256: Optional[str] = None
    if sha256_url:
        if progress_cb:
            progress_cb(0, 1, "Fetching SHA-256 checksum...")
        req_sha = urllib.request.Request(sha256_url, headers={"User-Agent": f"SACD-Studio/{APP_VERSION}"})
        with urllib.request.urlopen(req_sha, timeout=20) as resp:
            raw_sha = resp.read().decode("utf-8", errors="replace").strip()
            if raw_sha:
                token = raw_sha.split()[0].strip().lower()
                if len(token) == 64 and all(c in "0123456789abcdef" for c in token):
                    expected_sha256 = token
                else:
                    raise ValueError(f"Malformed SHA-256 file: {raw_sha!r}")

    h = hashlib.sha256()
    req_bin = urllib.request.Request(download_url, headers={"User-Agent": f"SACD-Studio/{APP_VERSION}"})
    try:
        with urllib.request.urlopen(req_bin, timeout=60) as resp:
            total = int(resp.headers.get("Content-Length") or 0)
            done = 0
            with open(tmp_path, "wb") as out:
                while True:
                    if cancel_event is not None and cancel_event.is_set():
                        raise InterruptedError("Update download cancelled.")
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    out.write(chunk)
                    h.update(chunk)
                    done += len(chunk)
                    if progress_cb:
                        mb_d = done / (1024 * 1024)
                        mb_t = total / (1024 * 1024) if total > 0 else 0.0
                        msg = (
                            f"Downloading update: {mb_d:.1f} / {mb_t:.1f} MB"
                            if mb_t > 0
                            else f"Downloading update: {mb_d:.1f} MB"
                        )
                        progress_cb(done, total or max(done, 1), msg)

        actual_sha256 = h.hexdigest().lower()
        if expected_sha256 is not None and actual_sha256 != expected_sha256:
            raise ValueError(
                f"SHA-256 verification failed: expected {expected_sha256}, got {actual_sha256}"
            )
        os.replace(tmp_path, dest_path)
    except Exception:
        if os.path.isfile(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        raise

    return dest_path


def apply_windows_self_update(new_exe_path: str) -> str:
    """
    On frozen Windows builds, stage a batch script that waits for the current
    executable PID to exit, swaps `new_exe_path` into `sys.executable`, and relaunches.
    Returns the path to the generated swapper script.
    """
    if not os.path.isfile(new_exe_path):
        raise FileNotFoundError(f"Downloaded update executable not found: {new_exe_path}")
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        raise RuntimeError("In-place EXE self-replacement is only supported in the frozen Windows .exe build.")

    cur_exe = os.path.abspath(sys.executable)
    pid = os.getpid()
    bat_fd, bat_path = tempfile.mkstemp(prefix="sacd_self_upd_", suffix=".bat")
    os.close(bat_fd)
    script = (
        "@echo off\r\n"
        ":waitloop\r\n"
        f'tasklist /FI "PID eq {pid}" 2>nul | find "{pid}" >nul\r\n'
        "if not errorlevel 1 (\r\n"
        "  timeout /t 1 /nobreak >nul\r\n"
        "  goto waitloop\r\n"
        ")\r\n"
        f'move /Y "{os.path.abspath(new_exe_path)}" "{cur_exe}" >nul\r\n'
        f'start "" "{cur_exe}"\r\n'
        'del "%~f0"\r\n'
    )
    with open(bat_path, "w", encoding="ascii", errors="ignore") as f:
        f.write(script)

    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    subprocess.Popen(["cmd.exe", "/c", bat_path], creationflags=creation_flags)
    return bat_path
