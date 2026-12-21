"""
Cross-platform optical disc burning service for SACD-R (.iso to DVD-R/DVD+R)
and Red Book Audio CD (.cue / WAV folder to CD-R) with zero bundled binaries.

Backends:
- Windows: Native IMAPI2 COM via PowerShell (MsftDiscMaster2 / MsftDiscFormat2Data / MsftDiscFormat2TrackAtOnce)
- Linux:   growisofs (DVD ISO), cdrdao / wodim (Audio CD)
- macOS:   hdiutil / drutil
"""

import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import tempfile
import wave
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

from sacd_studio.core.cue_utils import parse_cue_sheet

DVD_SINGLE_LAYER_BYTES = 4_700_372_992  # Standard 4.7 GB (4.377 GiB) DVD-R / DVD+R
DVD_DUAL_LAYER_BYTES = 8_543_666_176    # Standard 8.5 GB (7.957 GiB) DVD+R DL
CD_AUDIO_SECTOR_BYTES = 2352            # 588 stereo 16-bit samples = 1/75 sec
CD_AUDIO_WARN_SECTORS = 333_000         # 74:00 nominal Red Book length
CD_AUDIO_MAX_SECTORS = 360_000          # 80:00 standard CD-R maximum
BURN_SPEED_OPTIONS = ("Auto", "2x", "4x", "8x")

_CREATION_FLAGS = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class BurnCancelledError(Exception):
    """Raised when an active optical burn operation is cancelled by the user."""


@dataclass
class OpticalDriveInfo:
    id: str
    name: str
    device_path: str
    media_type: str = "Unknown"
    is_writable: bool = True
    free_bytes: Optional[int] = None
    total_bytes: Optional[int] = None
    supports_dvd: bool = True
    supports_cd: bool = True
    raw_info: str = ""

    @property
    def display_label(self) -> str:
        media = f" [{self.media_type}]" if self.media_type and self.media_type != "Unknown" else ""
        if self.free_bytes and self.free_bytes > 0:
            free_str = f" — {_fmt_gb(self.free_bytes)} free"
        else:
            free_str = ""
        return f"{self.name} ({self.device_path}){media}{free_str}"


@dataclass
class BurnResult:
    success: bool
    mode: str
    drive_id: str
    bytes_written: int = 0
    verified: bool = False
    message: str = ""
    log: str = ""


def _fmt_gb(num_bytes: int) -> str:
    return f"{num_bytes / 1_000_000_000:.2f} GB ({num_bytes / (1024 ** 3):.2f} GiB)"


def _parse_speed_int(speed: str) -> Optional[int]:
    s = (speed or "Auto").strip().lower()
    if not s or s == "auto":
        return None
    m = re.search(r"(\d+)", s)
    return int(m.group(1)) if m else None


def _ps_quote(value: str) -> str:
    return "'" + str(value or "").replace("'", "''") + "'"


def check_burn_tools() -> Dict[str, object]:
    """Return available burning backend tools for the current operating system."""
    sys_name = platform.system()
    if sys_name == "Windows":
        ps = shutil.which("powershell") or shutil.which("pwsh")
        return {
            "os": "Windows",
            "powershell": bool(ps),
            "imapi2": bool(ps),
            "dvd_ready": bool(ps),
            "cd_ready": bool(ps),
            "summary": "Windows IMAPI2 (built-in, no external binaries required)" if ps else "PowerShell not found",
        }
    if sys_name == "Darwin":
        hdiutil = shutil.which("hdiutil")
        drutil = shutil.which("drutil")
        return {
            "os": "macOS",
            "hdiutil": bool(hdiutil),
            "drutil": bool(drutil),
            "dvd_ready": bool(hdiutil),
            "cd_ready": bool(drutil),
            "summary": "macOS hdiutil/drutil ready" if (hdiutil or drutil) else "hdiutil/drutil not found",
        }
    growisofs = shutil.which("growisofs")
    cdrdao = shutil.which("cdrdao")
    wodim = shutil.which("wodim") or shutil.which("cdrecord")
    parts = []
    if growisofs:
        parts.append("growisofs (DVD)")
    if cdrdao:
        parts.append("cdrdao (CD DAO)")
    elif wodim:
        parts.append(f"{os.path.basename(wodim)} (CD)")
    summary = ", ".join(parts) if parts else "Install growisofs (dvd+rw-tools) for SACD-R DVD and cdrdao/wodim for Audio CD."
    return {
        "os": "Linux",
        "growisofs": bool(growisofs),
        "cdrdao": bool(cdrdao),
        "wodim": bool(wodim),
        "dvd_ready": bool(growisofs),
        "cd_ready": bool(cdrdao or wodim),
        "summary": summary,
    }


def _list_drives_windows() -> List[OpticalDriveInfo]:
    ps = shutil.which("powershell") or shutil.which("pwsh")
    if not ps:
        return []
    script = r"""
$ErrorActionPreference = 'SilentlyContinue'
$results = @()
try {
    $master = New-Object -ComObject IMAPI2.MsftDiscMaster2
    if (-not $master.IsSupportedEnvironment) { '[]'; exit 0 }
    for ($i = 0; $i -lt $master.Count; $i++) {
        $id = $master.Item($i)
        $rec = New-Object -ComObject IMAPI2.MsftDiscRecorder2
        $rec.InitializeDiscRecorder($id)
        $vol = ($rec.VolumePathNames -join ', ').Trim()
        if (-not $vol) { $vol = $id }
        $name = ("$($rec.VendorId) $($rec.ProductId)").Trim()
        if (-not $name) { $name = "Optical Drive #$($i + 1)" }
        $media = 'Unknown'
        $free = $null
        $total = $null
        try {
            $fmt = New-Object -ComObject IMAPI2.MsftDiscFormat2Data
            $fmt.Recorder = $rec
            if ($fmt.IsCurrentMediaSupported($rec)) {
                $media = [string]$fmt.CurrentPhysicalMediaType
                $free = [int64]$fmt.FreeSectorsOnMedia * 2048
                $total = [int64]$fmt.TotalSectorsOnMedia * 2048
            }
        } catch {}
        $results += [PSCustomObject]@{
            id = [string]$id
            name = [string]$name
            device_path = [string]$vol
            media_type = [string]$media
            is_writable = $true
            free_bytes = $free
            total_bytes = $total
        }
    }
} catch {}
$results | ConvertTo-Json -Compress
"""
    try:
        res = subprocess.run(
            [ps, "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=_CREATION_FLAGS,
        )
        raw = (res.stdout or "").strip()
        if not raw:
            return []
        data = json.loads(raw)
        if isinstance(data, dict):
            data = [data]
        drives: List[OpticalDriveInfo] = []
        for item in data:
            drives.append(
                OpticalDriveInfo(
                    id=str(item.get("id") or ""),
                    name=str(item.get("name") or "Optical Drive"),
                    device_path=str(item.get("device_path") or item.get("id") or ""),
                    media_type=str(item.get("media_type") or "Unknown"),
                    is_writable=bool(item.get("is_writable", True)),
                    free_bytes=int(item["free_bytes"]) if item.get("free_bytes") is not None else None,
                    total_bytes=int(item["total_bytes"]) if item.get("total_bytes") is not None else None,
                )
            )
        return drives
    except Exception:
        return []


def _list_drives_linux() -> List[OpticalDriveInfo]:
    drives: List[OpticalDriveInfo] = []
    cdrom_caps: Dict[str, dict] = {}
    info_path = "/proc/sys/dev/cdrom/info"
    if os.path.isfile(info_path):
        try:
            with open(info_path, "r", encoding="utf-8", errors="replace") as f:
                rows: Dict[str, List[str]] = {}
                for line in f:
                    if ":" in line:
                        k, v = line.split(":", 1)
                        rows[k.strip().lower()] = v.strip().split()
            names = rows.get("drive name", [])
            for idx, nm in enumerate(names):
                def _flag(key: str) -> bool:
                    vals = rows.get(key, [])
                    return idx < len(vals) and vals[idx] == "1"
                cdrom_caps[nm] = {
                    "supports_cd": _flag("can write cd-r") or _flag("can write cd-rw"),
                    "supports_dvd": _flag("can write dvd-r") or _flag("can write dvd-ram"),
                }
        except Exception:
            pass

    sys_block = "/sys/class/block"
    sr_entries = sorted(e for e in os.listdir(sys_block) if e.startswith("sr")) if os.path.isdir(sys_block) else []
    mediainfo_bin = shutil.which("dvd+rw-mediainfo")
    for sr in sr_entries:
        dev_path = f"/dev/{sr}"
        vendor = ""
        model = ""
        for sub, target in (("device/vendor", "v"), ("device/model", "m")):
            p = os.path.join(sys_block, sr, sub)
            if os.path.isfile(p):
                try:
                    txt = open(p, "r", encoding="utf-8", errors="replace").read().strip()
                    if target == "v":
                        vendor = txt
                    else:
                        model = txt
                except Exception:
                    pass
        name = " ".join(p for p in (vendor, model) if p) or f"Optical Drive ({sr})"
        caps = cdrom_caps.get(sr, {})
        media_type = "Unknown"
        free_bytes: Optional[int] = None
        total_bytes: Optional[int] = None
        if mediainfo_bin:
            try:
                mr = subprocess.run(
                    [mediainfo_bin, dev_path],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    creationflags=_CREATION_FLAGS,
                )
                out = (mr.stdout or "") + "\n" + (mr.stderr or "")
                m_med = re.search(r"Mounted Media:\s*[^\s,]+,\s*(.+)", out)
                if m_med:
                    media_type = m_med.group(1).strip()
                m_free = re.search(r"Free Blocks:\s*(\d+)\*2KB", out)
                if m_free:
                    free_bytes = int(m_free.group(1)) * 2048
                m_cap = re.search(r"Track Size:\s*(\d+)\*2KB", out)
                if m_cap:
                    total_bytes = int(m_cap.group(1)) * 2048
            except Exception:
                pass
        drives.append(
            OpticalDriveInfo(
                id=dev_path,
                name=name,
                device_path=dev_path,
                media_type=media_type,
                is_writable=bool(caps.get("supports_dvd", True) or caps.get("supports_cd", True)),
                free_bytes=free_bytes,
                total_bytes=total_bytes,
                supports_dvd=bool(caps.get("supports_dvd", True)),
                supports_cd=bool(caps.get("supports_cd", True)),
            )
        )
    return drives


def _list_drives_macos() -> List[OpticalDriveInfo]:
    drutil = shutil.which("drutil")
    if not drutil:
        return []
    drives: List[OpticalDriveInfo] = []
    try:
        res = subprocess.run([drutil, "list"], capture_output=True, text=True, timeout=10, creationflags=_CREATION_FLAGS)
        for line in (res.stdout or "").splitlines():
            m = re.match(r"^\s*(\d+)\s+(\S+.*?)\s{2,}(\S+.*?)\s*$", line)
            if not m:
                continue
            idx, vendor, product = m.group(1), m.group(2).strip(), m.group(3).strip()
            media_type = "Unknown"
            free_bytes: Optional[int] = None
            try:
                st = subprocess.run([drutil, "-drive", idx, "status"], capture_output=True, text=True, timeout=5)
                st_out = st.stdout or ""
                mm = re.search(r"Type:\s*([^\n]+)", st_out)
                if mm:
                    media_type = mm.group(1).strip()
                mf = re.search(r"Free Space:\s*([\d.]+)\s*(GB|MB)", st_out, re.IGNORECASE)
                if mf:
                    val = float(mf.group(1))
                    unit = mf.group(2).upper()
                    free_bytes = int(val * (1_000_000_000 if unit == "GB" else 1_000_000))
            except Exception:
                pass
            drives.append(
                OpticalDriveInfo(
                    id=idx,
                    name=f"{vendor} {product}".strip(),
                    device_path=f"drive:{idx}",
                    media_type=media_type,
                    free_bytes=free_bytes,
                )
            )
    except Exception:
        return []
    return drives


def list_optical_drives() -> List[OpticalDriveInfo]:
    """Enumerate physical optical drives without raising if none are present."""
    try:
        sys_name = platform.system()
        if sys_name == "Windows":
            return _list_drives_windows()
        if sys_name == "Darwin":
            return _list_drives_macos()
        return _list_drives_linux()
    except Exception:
        return []


def _wav_sector_count(path: str) -> int:
    try:
        with wave.open(path, "rb") as wf:
            n_frames = wf.getnframes()
            sr = wf.getframerate() or 44100
            if sr <= 0:
                return 0
            frames_44k = int(round(n_frames * (44100.0 / sr)))
            return (frames_44k + 587) // 588
    except Exception:
        return max(0, (os.path.getsize(path) + CD_AUDIO_SECTOR_BYTES - 1) // CD_AUDIO_SECTOR_BYTES)


def _estimate_audio_cd_sectors(source_path: str) -> Tuple[int, int, List[str]]:
    """Return (total_sectors, approx_bytes, wav_files) for a `.cue` sheet or WAV folder."""
    if os.path.isdir(source_path):
        wavs = [
            os.path.join(source_path, fn)
            for fn in sorted(os.listdir(source_path))
            if fn.lower().endswith(".wav") and os.path.isfile(os.path.join(source_path, fn))
        ]
        sectors = sum(_wav_sector_count(w) for w in wavs)
        return sectors, sectors * CD_AUDIO_SECTOR_BYTES, wavs

    ext = os.path.splitext(source_path)[1].lower()
    if ext == ".cue":
        specs = parse_cue_sheet(source_path)
        if not specs:
            return 0, 0, []
        file_order: List[str] = []
        seen = set()
        for sp in specs:
            if sp.file_path not in seen and os.path.isfile(sp.file_path):
                seen.add(sp.file_path)
                file_order.append(sp.file_path)
        sectors = 0
        for sp in specs:
            if sp.end_sec is not None:
                dur = max(0.0, sp.end_sec - sp.start_sec)
                sectors += int((dur * 75.0) + 0.999)
            elif os.path.isfile(sp.file_path):
                total_sec = _wav_sector_count(sp.file_path)
                start_sec = int(round(sp.start_sec * 75.0))
                sectors += max(0, total_sec - start_sec)
        return sectors, sectors * CD_AUDIO_SECTOR_BYTES, file_order

    if ext == ".wav" and os.path.isfile(source_path):
        sectors = _wav_sector_count(source_path)
        return sectors, sectors * CD_AUDIO_SECTOR_BYTES, [source_path]

    return 0, 0, []


def check_media_capacity(
    source_path: str,
    mode: str,
    drive: Optional[OpticalDriveInfo] = None,
) -> Tuple[bool, str]:
    """Validate whether `source_path` fits on the target optical disc media."""
    m = (mode or "sacd_iso").strip().lower()
    if not source_path or not os.path.exists(source_path):
        return False, "Select a valid source file or folder."

    if m == "sacd_iso":
        if not os.path.isfile(source_path):
            return False, "SACD-R source must be an .iso file."
        size = os.path.getsize(source_path)
        if size == 0:
            return False, "ISO file is empty (0 bytes)."
        if drive and drive.free_bytes and drive.free_bytes > 0:
            if size > drive.free_bytes:
                return False, f"Image {_fmt_gb(size)} exceeds inserted disc free space {_fmt_gb(drive.free_bytes)}."
            return True, f"Fits inserted media: {_fmt_gb(size)} / {_fmt_gb(drive.free_bytes)} free."
        if size <= DVD_SINGLE_LAYER_BYTES:
            pct = (size / DVD_SINGLE_LAYER_BYTES) * 100.0
            return True, f"Fits single-layer DVD-R/DVD+R ({_fmt_gb(size)} — {pct:.1f}% of 4.7 GB)."
        if size <= DVD_DUAL_LAYER_BYTES:
            pct = (size / DVD_DUAL_LAYER_BYTES) * 100.0
            return True, f"Requires DVD+R DL ({_fmt_gb(size)} — {pct:.1f}% of 8.5 GB dual-layer)."
        return False, f"Image {_fmt_gb(size)} exceeds DVD+R DL maximum capacity (8.5 GB / 7.96 GiB)."

    sectors, approx_bytes, wavs = _estimate_audio_cd_sectors(source_path)
    if sectors <= 0 or not wavs:
        return False, "No Red Book WAV audio tracks found in the selected source."
    mins = sectors // (75 * 60)
    secs = (sectors // 75) % 60
    if drive and drive.free_bytes and drive.free_bytes > 0 and approx_bytes > drive.free_bytes:
        return False, f"Audio CD program ({mins:02d}:{secs:02d}, {_fmt_gb(approx_bytes)}) exceeds inserted disc free space."
    if sectors > CD_AUDIO_MAX_SECTORS:
        return False, f"Audio CD program ({mins:02d}:{secs:02d}) exceeds standard 80-minute CD-R capacity."
    if sectors > CD_AUDIO_WARN_SECTORS:
        return True, f"Fits 80-min CD-R ({len(wavs)} file(s), {mins:02d}:{secs:02d}; exceeds 74-min nominal)."
    return True, f"Fits 74/80-min CD-R ({len(wavs)} file(s), {mins:02d}:{secs:02d})."


def build_linux_dvd_burn_cmd(
    iso_path: str,
    device_path: str,
    speed: str = "Auto",
    finalize: bool = True,
    verify: bool = False,
    eject: bool = True,
) -> List[str]:
    """Construct the Linux `growisofs` command for burning an SACD-R ISO to DVD-R/DVD+R."""
    _ = verify  # Performed via readback SHA-256 verification after burn completes.
    cmd = ["growisofs", "-use-the-force-luke=tty"]
    if finalize:
        cmd.append("-dvd-compat")
    sp = _parse_speed_int(speed)
    if sp is not None:
        cmd.append(f"-speed={sp}")
    if not eject:
        cmd.append("-use-the-force-luke=notray")
    cmd += ["-Z", f"{device_path}={iso_path}"]
    return cmd


def build_linux_cd_burn_cmd(
    cue_path: str,
    device_path: str,
    speed: str = "Auto",
    finalize: bool = True,
    eject: bool = True,
    tool: str = "cdrdao",
) -> List[str]:
    """Construct the Linux `cdrdao` or `wodim` command for Red Book Audio CD DAO burning."""
    sp = _parse_speed_int(speed)
    t = (tool or "cdrdao").strip().lower()
    if t == "cdrdao":
        cmd = ["cdrdao", "write", "--device", device_path, "--driver", "generic-mmc"]
        if sp is not None:
            cmd += ["--speed", str(sp)]
        if eject:
            cmd.append("--eject")
        if not finalize:
            cmd.append("--multi")
        cmd.append(cue_path)
        return cmd

    bin_name = "cdrecord" if t == "cdrecord" else "wodim"
    cmd = [bin_name, f"dev={device_path}", "-v"]
    if finalize:
        cmd.append("-dao")
    else:
        cmd.append("-multi")
    if sp is not None:
        cmd.append(f"speed={sp}")
    if eject:
        cmd.append("-eject")
    cmd += [f"cuefile={cue_path}"]
    return cmd


def build_macos_dvd_burn_cmd(
    iso_path: str,
    device_path: str = "",
    speed: str = "Auto",
    verify: bool = True,
    eject: bool = True,
) -> List[str]:
    """Construct the macOS `hdiutil burn` command for DVD ISO burning."""
    cmd = ["hdiutil", "burn", iso_path]
    cmd.append("-verifyburn" if verify else "-noverifyburn")
    sp = _parse_speed_int(speed)
    if sp is not None:
        cmd += ["-speed", str(sp)]
    if not eject:
        cmd.append("-noeject")
    if device_path and not device_path.startswith("drive:"):
        cmd += ["-device", device_path]
    return cmd


def build_windows_imapi2_iso_script(
    iso_path: str,
    drive_id: str,
    speed: str = "Auto",
    finalize: bool = True,
    verify: bool = False,
    eject: bool = True,
) -> str:
    """Build a PowerShell script burning an ISO image using native Windows IMAPI2 COM with live progress."""
    norm_iso = os.path.normpath(iso_path)
    sp = _parse_speed_int(speed)
    # DVD 1x = 1385 KB/s = ~676 sectors/sec (2048 B/sector)
    speed_line = (
        f"try {{ $fmt.SetWriteSpeed({sp * 676}, $false); Write-Output 'PROGRESS:4:Write speed set to {sp}x.' }} "
        f"catch {{ Write-Output 'LOG:Requested {sp}x speed not supported by drive/media; using Auto speed.' }}"
        if sp is not None
        else "Write-Output 'PROGRESS:4:Using Auto write speed.'"
    )
    drive_lookup = (
        f"$recId = {_ps_quote(drive_id)}"
        if drive_id
        else "$recId = $master.Item(0)"
    )
    finalize_bool = "$true" if finalize else "$false"
    eject_line = "try { $rec.EjectMedia() } catch {}" if eject else ""
    verify_block = (
        "\n".join(
            [
                "Write-Output 'PROGRESS:97:Verifying written disc SHA-256...'",
                "try {",
                "    $vols = @($rec.VolumePathNames)",
                "    $drvLetter = $null",
                "    foreach ($v in $vols) { if ($v -match '^([A-Za-z]):') { $drvLetter = $Matches[1]; break } }",
                "    if ($drvLetter) {",
                "        $rawPath = \"\\\\.\\$($drvLetter):\"",
                "        $shaSrc = [System.Security.Cryptography.SHA256]::Create()",
                "        $shaDst = [System.Security.Cryptography.SHA256]::Create()",
                "        $fsSrc = [System.IO.File]::OpenRead($isoPath)",
                "        $fsDst = [System.IO.File]::Open($rawPath, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::ReadWrite)",
                "        try {",
                "            $bufSrc = New-Object byte[] 1048576",
                "            $bufDst = New-Object byte[] 1048576",
                "            [int64]$totalLen = $fsSrc.Length",
                "            [int64]$done = 0",
                "            while ($done -lt $totalLen) {",
                "                $toRead = [int][Math]::Min($bufSrc.Length, $totalLen - $done)",
                "                $r1 = $fsSrc.Read($bufSrc, 0, $toRead)",
                "                if ($r1 -le 0) { break }",
                "                $r2 = $fsDst.Read($bufDst, 0, $r1)",
                "                if ($r2 -ne $r1) { throw \"Disc readback truncated at $done bytes.\" }",
                "                [void]$shaSrc.TransformBlock($bufSrc, 0, $r1, $null, 0)",
                "                [void]$shaDst.TransformBlock($bufDst, 0, $r2, $null, 0)",
                "                $done += $r1",
                "            }",
                "            [void]$shaSrc.TransformFinalBlock([byte[]]@(), 0, 0)",
                "            [void]$shaDst.TransformFinalBlock([byte[]]@(), 0, 0)",
                "            $h1 = [BitConverter]::ToString($shaSrc.Hash).Replace('-', '')",
                "            $h2 = [BitConverter]::ToString($shaDst.Hash).Replace('-', '')",
                "            if ($h1 -eq $h2) { Write-Output \"VERIFIED:OK:$($h1.Substring(0,16))\" } else { Write-Output \"VERIFIED:FAIL:SHA-256 mismatch (src=$($h1.Substring(0,12)) disc=$($h2.Substring(0,12)))\" }",
                "        } finally { $fsSrc.Dispose(); $fsDst.Dispose(); $shaSrc.Dispose(); $shaDst.Dispose() }",
                "    } else {",
                "        Write-Output 'VERIFIED:SKIP:Could not determine drive letter for readback verify.'",
                "    }",
                "} catch {",
                "    Write-Output \"VERIFIED:SKIP:$($_.Exception.Message)\"",
                "}",
            ]
        )
        if verify
        else ""
    )
    return "\n".join(
        [
            "$ErrorActionPreference = 'Stop'",
            "try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}",
            f"$isoPath = {_ps_quote(norm_iso)}",
            "Write-Output 'PROGRESS:1:Initializing IMAPI2 disc recorder...'",
            "$master = New-Object -ComObject IMAPI2.MsftDiscMaster2",
            "if ($master.Count -eq 0) { throw 'No optical disc recorder detected.' }",
            drive_lookup,
            "$rec = New-Object -ComObject IMAPI2.MsftDiscRecorder2",
            "$rec.InitializeDiscRecorder($recId)",
            "Write-Output 'PROGRESS:2:Checking inserted media compatibility...'",
            "$fmt = New-Object -ComObject IMAPI2.MsftDiscFormat2Data",
            "$fmt.Recorder = $rec",
            "$fmt.ClientName = 'SACD Studio'",
            f"$fmt.ForceMediaToBeClosed = {finalize_bool}",
            "if (-not $fmt.IsCurrentMediaSupported($rec)) { throw 'Inserted disc media is not supported or not writable.' }",
            speed_line,
            "Write-Output 'PROGRESS:4:Preparing ISO stream reader...'",
            "Add-Type -WarningAction SilentlyContinue -TypeDefinition @'",
            "using System;",
            "using System.Diagnostics;",
            "using System.IO;",
            "using System.Runtime.InteropServices;",
            "using System.Runtime.InteropServices.ComTypes;",
            "public static class SacdIsoStreamHelper {",
            "    public class ManagedIStream : IStream, IDisposable {",
            "        private readonly FileStream _fs;",
            "        private readonly long _totalBytes;",
            "        private readonly Stopwatch _sw;",
            "        private long _lastReportMs;",
            "        private int _lastPct;",
            "        private bool _reportedFinalize;",
            "        public ManagedIStream(string path) {",
            "            _fs = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.Read, 1048576);",
            "            _totalBytes = _fs.Length;",
            "            _sw = Stopwatch.StartNew();",
            "            _lastReportMs = -1000;",
            "            _lastPct = -1;",
            "            _reportedFinalize = false;",
            "        }",
            "        private void EmitProgress(bool force) {",
            "            if (_totalBytes <= 0) return;",
            "            long pos = _fs.Position;",
            "            double frac = Math.Min(1.0, Math.Max(0.0, (double)pos / (double)_totalBytes));",
            "            int pct = (int)Math.Round(5.0 + frac * 90.0);",
            "            long nowMs = _sw.ElapsedMilliseconds;",
            "            if (!force && pct == _lastPct && (nowMs - _lastReportMs) < 750) return;",
            "            if (!force && (nowMs - _lastReportMs) < 350) return;",
            "            _lastPct = pct;",
            "            _lastReportMs = nowMs;",
            "            double mbDone = pos / 1048576.0;",
            "            double mbTotal = _totalBytes / 1048576.0;",
            "            double secs = Math.Max(0.001, _sw.Elapsed.TotalSeconds);",
            "            double mbps = mbDone / secs;",
            "            string etaTxt = \"\";",
            "            if (mbps > 0.05 && pos < _totalBytes) {",
            "                int etaSec = (int)Math.Round((mbTotal - mbDone) / mbps);",
            "                etaTxt = string.Format(\" • ETA {0:D2}:{1:D2}\", etaSec / 60, etaSec % 60);",
            "            }",
            "            Console.WriteLine(string.Format(\"PROGRESS:{0}:Writing ISO ({1:F0} / {2:F0} MB • {3:F1} MB/s{4})\", pct, mbDone, mbTotal, mbps, etaTxt));",
            "            Console.Out.Flush();",
            "            if (!_reportedFinalize && pos >= _totalBytes) {",
            "                _reportedFinalize = true;",
            "                Console.WriteLine(\"PROGRESS:96:Finalizing disc (writing lead-out)...\");",
            "                Console.Out.Flush();",
            "            }",
            "        }",
            "        public void Read(byte[] pv, int cb, IntPtr pcbRead) {",
            "            int r = _fs.Read(pv, 0, cb);",
            "            if (pcbRead != IntPtr.Zero) Marshal.WriteInt32(pcbRead, r);",
            "            if (r > 0) EmitProgress(false);",
            "            else if (!_reportedFinalize) EmitProgress(true);",
            "        }",
            "        public void Seek(long dlibMove, int dwOrigin, IntPtr plibNewPosition) {",
            "            long p = _fs.Seek(dlibMove, (SeekOrigin)dwOrigin);",
            "            if (plibNewPosition != IntPtr.Zero) Marshal.WriteInt64(plibNewPosition, p);",
            "        }",
            "        public void Stat(out System.Runtime.InteropServices.ComTypes.STATSTG pstatstg, int grfStatFlag) {",
            "            pstatstg = new System.Runtime.InteropServices.ComTypes.STATSTG { cbSize = _totalBytes, type = 2 };",
            "        }",
            "        public void Dispose() { _fs.Dispose(); }",
            "        public void Write(byte[] pv, int cb, IntPtr pcbWritten) { throw new NotSupportedException(); }",
            "        public void SetSize(long libNewSize) { throw new NotSupportedException(); }",
            "        public void CopyTo(IStream pstm, long cb, IntPtr pcbRead, IntPtr pcbWritten) { throw new NotSupportedException(); }",
            "        public void Commit(int grfCommitFlags) {}",
            "        public void Revert() {}",
            "        public void LockRegion(long libOffset, long cb, int dwLockType) {}",
            "        public void UnlockRegion(long libOffset, long cb, int dwLockType) {}",
            "        public void Clone(out IStream ppstm) { throw new NotSupportedException(); }",
            "    }",
            "}",
            "'@",
            "$stream = New-Object SacdIsoStreamHelper+ManagedIStream($isoPath)",
            "try {",
            "    Write-Output 'PROGRESS:5:Starting IMAPI2 ISO burn (lead-in & buffer fill)...'",
            "    $fmt.Write($stream)",
            "    Write-Output 'PROGRESS:96:Lead-out & finalization complete.'",
            "} finally {",
            "    $stream.Dispose()",
            "}",
            verify_block,
            eject_line,
            "Write-Output 'PROGRESS:100:Burn complete.'",
        ]
    )


def build_windows_imapi2_cd_script(
    wav_paths: List[str],
    drive_id: str,
    speed: str = "Auto",
    finalize: bool = True,
    verify: bool = False,
    eject: bool = True,
) -> str:
    """Build a PowerShell script burning Red Book Audio CD tracks via Windows IMAPI2 TrackAtOnce."""
    _ = verify
    norm_paths = [os.path.normpath(p) for p in wav_paths]
    sp = _parse_speed_int(speed)
    speed_line = (
        f"try {{ $tao.SetWriteSpeed({sp * 75}, $false) }} "
        f"catch {{ Write-Output 'LOG:Requested {sp}x speed not supported; using Auto speed.' }}"
        if sp is not None
        else ""
    )
    drive_lookup = (
        f"$recId = {_ps_quote(drive_id)}"
        if drive_id
        else "$recId = $master.Item(0)"
    )
    arr_items = ", ".join(_ps_quote(p) for p in norm_paths)
    close_line = "$tao.DoNotFinalizeMedia = $false" if finalize else "$tao.DoNotFinalizeMedia = $true"
    eject_line = "try { $rec.EjectMedia() } catch {}" if eject else ""
    return "\n".join(
        [
            "$ErrorActionPreference = 'Stop'",
            "try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}",
            f"$tracks = @({arr_items})",
            "if ($tracks.Count -eq 0) { throw 'No audio tracks provided.' }",
            "Write-Output 'PROGRESS:1:Initializing IMAPI2 Audio CD recorder...'",
            "$master = New-Object -ComObject IMAPI2.MsftDiscMaster2",
            "if ($master.Count -eq 0) { throw 'No optical disc recorder detected.' }",
            drive_lookup,
            "$rec = New-Object -ComObject IMAPI2.MsftDiscRecorder2",
            "$rec.InitializeDiscRecorder($recId)",
            "$tao = New-Object -ComObject IMAPI2.MsftDiscFormat2TrackAtOnce",
            "$tao.Recorder = $rec",
            "$tao.ClientName = 'SACD Studio'",
            close_line,
            "if (-not $tao.IsCurrentMediaSupported($rec)) { throw 'Inserted CD-R media is not supported or not blank.' }",
            speed_line,
            "Add-Type -WarningAction SilentlyContinue -TypeDefinition @'",
            "using System;",
            "using System.IO;",
            "using System.Runtime.InteropServices;",
            "using System.Runtime.InteropServices.ComTypes;",
            "public static class SacdCdStreamHelper {",
            "    public class WavPcmIStream : IStream {",
            "        private readonly byte[] _data;",
            "        private int _pos;",
            "        public WavPcmIStream(string path) {",
            "            byte[] raw = File.ReadAllBytes(path);",
            "            int off = 44;",
            "            if (raw.Length > 12 && raw[0]=='R' && raw[1]=='I' && raw[2]=='F' && raw[3]=='F') {",
            "                int p = 12;",
            "                while (p + 8 <= raw.Length) {",
            "                    int sz = BitConverter.ToInt32(raw, p + 4);",
            "                    if (raw[p]=='d' && raw[p+1]=='a' && raw[p+2]=='t' && raw[p+3]=='a') { off = p + 8; break; }",
            "                    p += 8 + sz + (sz & 1);",
            "                }",
            "            }",
            "            int pcmLen = Math.Max(0, raw.Length - off);",
            "            int aligned = ((pcmLen + 2351) / 2352) * 2352;",
            "            _data = new byte[aligned];",
            "            Buffer.BlockCopy(raw, off, _data, 0, pcmLen);",
            "        }",
            "        public void Read(byte[] pv, int cb, IntPtr pcbRead) { int r = Math.Min(cb, _data.Length - _pos); if (r > 0) { Buffer.BlockCopy(_data, _pos, pv, 0, r); _pos += r; } if (pcbRead != IntPtr.Zero) Marshal.WriteInt32(pcbRead, r); }",
            "        public void Seek(long dlibMove, int dwOrigin, IntPtr plibNewPosition) { long np = dwOrigin==0 ? dlibMove : (dwOrigin==1 ? _pos + dlibMove : _data.Length + dlibMove); _pos = (int)Math.Max(0, Math.Min(_data.Length, np)); if (plibNewPosition != IntPtr.Zero) Marshal.WriteInt64(plibNewPosition, _pos); }",
            "        public void Stat(out System.Runtime.InteropServices.ComTypes.STATSTG pstatstg, int grfStatFlag) { pstatstg = new System.Runtime.InteropServices.ComTypes.STATSTG { cbSize = _data.Length, type = 2 }; }",
            "        public void Write(byte[] pv, int cb, IntPtr pcbWritten) { throw new NotSupportedException(); }",
            "        public void SetSize(long libNewSize) { throw new NotSupportedException(); }",
            "        public void CopyTo(IStream pstm, long cb, IntPtr pcbRead, IntPtr pcbWritten) { throw new NotSupportedException(); }",
            "        public void Commit(int grfCommitFlags) {}",
            "        public void Revert() {}",
            "        public void LockRegion(long libOffset, long cb, int dwLockType) {}",
            "        public void UnlockRegion(long libOffset, long cb, int dwLockType) {}",
            "        public void Clone(out IStream ppstm) { throw new NotSupportedException(); }",
            "    }",
            "}",
            "'@",
            "$tao.PrepareMedia()",
            "try {",
            "    $n = $tracks.Count",
            "    for ($i = 0; $i -lt $n; $i++) {",
            "        $pct = [int](8 + (86.0 * $i / $n))",
            "        Write-Output \"PROGRESS:$($pct):Burning track $($i + 1)/$n...\"",
            "        $s = New-Object SacdCdStreamHelper+WavPcmIStream($tracks[$i])",
            "        $tao.AddAudioTrack($s)",
            "    }",
            "    Write-Output 'PROGRESS:96:Finalizing Audio CD...'",
            "} finally {",
            "    $tao.ReleaseMedia()",
            "}",
            eject_line,
            "Write-Output 'PROGRESS:100:Audio CD burn complete.'",
        ]
    )


def _prepare_cue_for_wav_folder(folder_path: str, tmp_dir: str) -> str:
    wavs = [
        os.path.join(folder_path, fn)
        for fn in sorted(os.listdir(folder_path))
        if fn.lower().endswith(".wav") and os.path.isfile(os.path.join(folder_path, fn))
    ]
    if not wavs:
        raise ValueError(f"No .wav files found in folder: {folder_path}")
    cue_path = os.path.join(tmp_dir, "generated_cd.cue")
    lines = ['TITLE "Audio CD"', 'PERFORMER "Unknown Artist"']
    for idx, wp in enumerate(wavs, start=1):
        title = os.path.splitext(os.path.basename(wp))[0].replace('"', "'")
        lines.append(f'FILE "{wp}" WAVE')
        lines.append(f"  TRACK {idx:02d} AUDIO")
        lines.append(f'    TITLE "{title}"')
        lines.append("    INDEX 01 00:00:00")
    with open(cue_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return cue_path


def _run_streaming_cmd(
    cmd: List[str],
    progress_cb: Optional[Callable[[float, str], None]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
    cancel_event=None,
    base_pct: float = 0.0,
    span_pct: float = 1.0,
) -> Tuple[int, str]:
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        creationflags=_CREATION_FLAGS,
    )
    lines: List[str] = []
    try:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            if cancel_event is not None and cancel_event.is_set():
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except Exception:
                    proc.kill()
                raise BurnCancelledError("Disc burn cancelled by user.")
            line = raw_line.strip()
            if not line:
                continue
            lines.append(line)
            if log_cb:
                display = line[4:].strip() if line.startswith("LOG:") else line
                log_cb(display)
            if progress_cb:
                m_ps = re.match(r"^PROGRESS:(\d+(?:\.\d+)?):(.*)$", line)
                if m_ps:
                    frac = max(0.0, min(1.0, float(m_ps.group(1)) / 100.0))
                    progress_cb(base_pct + frac * span_pct, m_ps.group(2).strip())
                    continue
                if line.startswith("VERIFIED:OK:"):
                    progress_cb(base_pct + 0.99 * span_pct, f"SHA-256 verified OK ({line[12:]}...).")
                    continue
                if line.startswith("VERIFIED:SKIP:"):
                    progress_cb(base_pct + 0.99 * span_pct, f"Verify skipped: {line[14:].strip()}")
                    continue
                m_pct = re.search(r"(\d+(?:\.\d+)?)\s*%", line)
                if m_pct:
                    frac = max(0.0, min(1.0, float(m_pct.group(1)) / 100.0))
                    progress_cb(base_pct + frac * span_pct, line[:90])
                    continue
                m_mb = re.search(r"(\d+)\s+of\s+(\d+)\s*MB", line, re.IGNORECASE)
                if m_mb and int(m_mb.group(2)) > 0:
                    frac = max(0.0, min(1.0, float(m_mb.group(1)) / float(m_mb.group(2))))
                    progress_cb(base_pct + frac * span_pct, line[:90])
        proc.wait()
        return proc.returncode, "\n".join(lines)
    finally:
        if proc.stdout is not None:
            try:
                proc.stdout.close()
            except Exception:
                pass


def _verify_iso_readback_linux(
    iso_path: str,
    device_path: str,
    progress_cb: Optional[Callable[[float, str], None]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
    cancel_event=None,
) -> Tuple[bool, str]:
    total = os.path.getsize(iso_path)
    src_hash = hashlib.sha256()
    dst_hash = hashlib.sha256()
    read_so_far = 0
    chunk_sz = 1024 * 1024
    if log_cb:
        log_cb(f"Verifying disc readback SHA-256 against {os.path.basename(iso_path)}...")
    with open(iso_path, "rb") as sf, open(device_path, "rb") as df:
        while read_so_far < total:
            if cancel_event is not None and cancel_event.is_set():
                raise BurnCancelledError("Disc verification cancelled.")
            to_read = min(chunk_sz, total - read_so_far)
            sb = sf.read(to_read)
            db = df.read(len(sb))
            if len(db) != len(sb):
                return False, f"Verification truncated at byte {read_so_far + len(db)} of {total}."
            src_hash.update(sb)
            dst_hash.update(db)
            read_so_far += len(sb)
            if progress_cb and total > 0:
                frac = read_so_far / total
                progress_cb(0.85 + 0.15 * frac, f"Verifying disc ({frac * 100:.1f}%)...")
    if src_hash.digest() != dst_hash.digest():
        return False, f"SHA-256 mismatch! Source={src_hash.hexdigest()[:12]} Disc={dst_hash.hexdigest()[:12]}"
    return True, f"SHA-256 verified OK ({src_hash.hexdigest()[:16]}...)."


def burn_sacd_iso(
    iso_path: str,
    drive_id: str = "",
    speed: str = "Auto",
    finalize: bool = True,
    verify: bool = False,
    eject: bool = True,
    progress_cb: Optional[Callable[[float, str], None]] = None,
    status_cb: Optional[Callable[[str], None]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
    cancel_event=None,
) -> BurnResult:
    """Burn an SACD-R `.iso` image to DVD-R / DVD+R / DVD+R DL."""
    if not iso_path or not os.path.isfile(iso_path):
        raise FileNotFoundError(f"SACD ISO not found: {iso_path}")
    iso_size = os.path.getsize(iso_path)
    ok_cap, cap_msg = check_media_capacity(iso_path, "sacd_iso")
    if not ok_cap:
        raise ValueError(cap_msg)

    sys_name = platform.system()
    if status_cb:
        status_cb("Preparing SACD-R ISO burn...")
    if log_cb:
        log_cb(f"Source ISO: {iso_path} ({_fmt_gb(iso_size)})")
        log_cb(cap_msg)

    if sys_name == "Windows":
        ps = shutil.which("powershell") or shutil.which("pwsh")
        if not ps:
            raise RuntimeError("PowerShell is required for Windows IMAPI2 burning.")
        script = build_windows_imapi2_iso_script(iso_path, drive_id, speed=speed, finalize=finalize, verify=verify, eject=eject)
        with tempfile.TemporaryDirectory(prefix="sacd_psburn_") as tmp_ps:
            ps_path = os.path.join(tmp_ps, "burn_iso.ps1")
            with open(ps_path, "w", encoding="utf-8-sig") as fh:
                fh.write(script)
            cmd = [ps, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", ps_path]
            rc, log = _run_streaming_cmd(cmd, progress_cb=progress_cb, log_cb=log_cb, cancel_event=cancel_event)
        ok = (rc == 0)
        verified_ok = "VERIFIED:OK:" in log
        v_fail = next((ln[14:].strip() for ln in log.splitlines() if ln.startswith("VERIFIED:FAIL:")), "")
        v_skip = next((ln[14:].strip() for ln in log.splitlines() if ln.startswith("VERIFIED:SKIP:")), "")
        if ok and v_fail:
            return BurnResult(success=False, mode="sacd_iso", drive_id=drive_id, bytes_written=iso_size, verified=False, message=f"Burn finished but verification FAILED: {v_fail}", log=log)
        if not ok:
            msg = f"IMAPI2 burn failed (exit {rc})."
        elif verified_ok:
            msg = "SACD-R ISO burned and SHA-256 verified via IMAPI2."
        elif verify and v_skip:
            msg = f"SACD-R ISO burned via IMAPI2 (verify skipped: {v_skip})."
        else:
            msg = "SACD-R ISO burned successfully via IMAPI2."
        return BurnResult(success=ok, mode="sacd_iso", drive_id=drive_id, bytes_written=iso_size if ok else 0, verified=verified_ok, message=msg, log=log)

    if sys_name == "Darwin":
        if not shutil.which("hdiutil"):
            raise RuntimeError("macOS 'hdiutil' tool not found.")
        cmd = build_macos_dvd_burn_cmd(iso_path, device_path=drive_id, speed=speed, verify=verify, eject=eject)
        if log_cb:
            log_cb("Command: " + " ".join(cmd))
        rc, log = _run_streaming_cmd(cmd, progress_cb=progress_cb, log_cb=log_cb, cancel_event=cancel_event)
        ok = (rc == 0)
        msg = "SACD-R ISO burned successfully via hdiutil." if ok else f"hdiutil burn failed (exit {rc})."
        return BurnResult(success=ok, mode="sacd_iso", drive_id=drive_id, bytes_written=iso_size if ok else 0, verified=bool(ok and verify), message=msg, log=log)

    # Linux
    if not shutil.which("growisofs"):
        raise RuntimeError(
            "Linux DVD burning requires 'growisofs' (package: dvd+rw-tools). "
            "Install it with: sudo apt-get install dvd+rw-tools"
        )
    device_path = drive_id or "/dev/sr0"
    cmd = build_linux_dvd_burn_cmd(iso_path, device_path, speed=speed, finalize=finalize, verify=verify, eject=eject)
    if log_cb:
        log_cb("Command: " + " ".join(cmd))
    span = 0.85 if verify else 1.0
    rc, log = _run_streaming_cmd(cmd, progress_cb=progress_cb, log_cb=log_cb, cancel_event=cancel_event, base_pct=0.0, span_pct=span)
    if rc != 0:
        return BurnResult(success=False, mode="sacd_iso", drive_id=device_path, bytes_written=0, verified=False, message=f"growisofs failed (exit {rc}).", log=log)

    verified_ok = False
    if verify:
        if status_cb:
            status_cb("Verifying written disc SHA-256...")
        verified_ok, v_msg = _verify_iso_readback_linux(iso_path, device_path, progress_cb=progress_cb, log_cb=log_cb, cancel_event=cancel_event)
        log += "\n" + v_msg
        if not verified_ok:
            return BurnResult(success=False, mode="sacd_iso", drive_id=device_path, bytes_written=iso_size, verified=False, message=v_msg, log=log)
    if progress_cb:
        progress_cb(1.0, "SACD-R burn complete.")
    return BurnResult(
        success=True,
        mode="sacd_iso",
        drive_id=device_path,
        bytes_written=iso_size,
        verified=verified_ok,
        message="SACD-R ISO burned and verified." if verified_ok else "SACD-R ISO burned successfully.",
        log=log,
    )


def burn_audio_cd(
    source_path: str,
    drive_id: str = "",
    speed: str = "Auto",
    finalize: bool = True,
    verify: bool = False,
    eject: bool = True,
    progress_cb: Optional[Callable[[float, str], None]] = None,
    status_cb: Optional[Callable[[str], None]] = None,
    log_cb: Optional[Callable[[str], None]] = None,
    cancel_event=None,
) -> BurnResult:
    """Burn a Red Book Audio CD from a `.cue` sheet or a folder of `.wav` tracks."""
    ok_cap, cap_msg = check_media_capacity(source_path, "audio_cd")
    if not ok_cap:
        raise ValueError(cap_msg)
    sectors, approx_bytes, wav_files = _estimate_audio_cd_sectors(source_path)

    sys_name = platform.system()
    if status_cb:
        status_cb("Preparing Red Book Audio CD burn...")
    if log_cb:
        log_cb(f"Audio CD source: {source_path} ({sectors} sectors)")
        log_cb(cap_msg)

    with tempfile.TemporaryDirectory(prefix="sacd_cdburn_") as tmp_dir:
        cue_path = source_path
        if os.path.isdir(source_path):
            cue_path = _prepare_cue_for_wav_folder(source_path, tmp_dir)

        if sys_name == "Windows":
            ps = shutil.which("powershell") or shutil.which("pwsh")
            if not ps:
                raise RuntimeError("PowerShell is required for Windows IMAPI2 Audio CD burning.")
            if not wav_files:
                raise ValueError("No WAV files found for Audio CD burn.")
            script = build_windows_imapi2_cd_script(wav_files, drive_id, speed=speed, finalize=finalize, verify=verify, eject=eject)
            ps_path = os.path.join(tmp_dir, "burn_cd.ps1")
            with open(ps_path, "w", encoding="utf-8-sig") as fh:
                fh.write(script)
            cmd = [ps, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", ps_path]
            rc, log = _run_streaming_cmd(cmd, progress_cb=progress_cb, log_cb=log_cb, cancel_event=cancel_event)
            ok = (rc == 0)
            msg = "Red Book Audio CD burned successfully via IMAPI2." if ok else f"IMAPI2 Audio CD burn failed (exit {rc})."
            return BurnResult(success=ok, mode="audio_cd", drive_id=drive_id, bytes_written=approx_bytes if ok else 0, verified=False, message=msg, log=log)

        if sys_name == "Darwin":
            drutil = shutil.which("drutil")
            if not drutil:
                raise RuntimeError("macOS 'drutil' tool not found.")
            cmd = [drutil, "burn", "-audio"]
            sp = _parse_speed_int(speed)
            if sp is not None:
                cmd += ["-speed", str(sp)]
            if not eject:
                cmd.append("-noeject")
            if verify:
                cmd.append("-verify")
            cmd.append(source_path if os.path.isdir(source_path) else os.path.dirname(os.path.abspath(cue_path)))
            if log_cb:
                log_cb("Command: " + " ".join(cmd))
            rc, log = _run_streaming_cmd(cmd, progress_cb=progress_cb, log_cb=log_cb, cancel_event=cancel_event)
            ok = (rc == 0)
            msg = "Red Book Audio CD burned successfully via drutil." if ok else f"drutil Audio CD burn failed (exit {rc})."
            return BurnResult(success=ok, mode="audio_cd", drive_id=drive_id, bytes_written=approx_bytes if ok else 0, verified=bool(ok and verify), message=msg, log=log)

        # Linux: prefer cdrdao for true DAO Red Book CUE sheets, else wodim / cdrecord
        if shutil.which("cdrdao"):
            tool = "cdrdao"
        elif shutil.which("wodim"):
            tool = "wodim"
        elif shutil.which("cdrecord"):
            tool = "cdrecord"
        else:
            raise RuntimeError(
                "Linux Audio CD burning requires 'cdrdao' or 'wodim'. "
                "Install with: sudo apt-get install cdrdao wodim"
            )
        device_path = drive_id or "/dev/sr0"
        cmd = build_linux_cd_burn_cmd(cue_path, device_path, speed=speed, finalize=finalize, eject=eject, tool=tool)
        if log_cb:
            log_cb("Command: " + " ".join(cmd))
        rc, log = _run_streaming_cmd(cmd, progress_cb=progress_cb, log_cb=log_cb, cancel_event=cancel_event)
        ok = (rc == 0)
        msg = "Red Book Audio CD burned successfully." if ok else f"{tool} failed (exit {rc})."
        return BurnResult(success=ok, mode="audio_cd", drive_id=device_path, bytes_written=approx_bytes if ok else 0, verified=False, message=msg, log=log)
