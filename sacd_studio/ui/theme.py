"""Visual palette constants, UI mapping dictionaries, shared UI dataclasses, and formatting helpers."""

import os
import subprocess
import sys
from dataclasses import dataclass
from typing import Optional

from sacd_studio.core.dsd_reader import DsdTrack
from sacd_studio.services.tools_manager import get_app_root_dir

SUPPORTED_INPUT_EXTS = (".dsf", ".dff", ".wv", ".flac", ".wav", ".aiff", ".aif", ".m4a", ".cue")
SUPPORTED_AUDIO_EXTS = (".dsf", ".dff", ".wv", ".flac", ".wav", ".aiff", ".aif", ".m4a")

# Dark Studio Palette
BG_APP = "#0d1016"
BG_SIDEBAR = "#111520"
BG_CARD = "#161b26"
BG_INPUT = "#0f131c"
BG_TABLE = "#11151f"
BG_TABLE_ALT = "#151a26"
BG_HEADER = "#1c2231"
BORDER = "#242b3d"
ACCENT = "#3b82f6"
ACCENT_HOVER = "#2563eb"
ACCENT_SOFT = "#17253d"
BTN_SEC = "#212838"
BTN_SEC_HOVER = "#2c354a"
BTN_DANGER = "#2b1a22"
BTN_DANGER_HOVER = "#412330"
TEXT_MAIN = "#f3f4f6"
TEXT_MUTED = "#94a3b8"
TEXT_DIM = "#64748b"
TEXT_DANGER = "#f87171"
BADGE_FG = "#38bdf8"
OK_GREEN = "#34d399"
WARN_AMBER = "#fbbf24"

PCM_GAIN_MAP = {"+0 dB": 0.0, "+3 dB": 3.0, "+6 dB": 6.0}
PCM_LPF_MAP = {"24 kHz": 24000, "30 kHz": 30000, "40 kHz": 40000, "Off": None}
PCM_RATE_MAP = {
    "44.1 kHz": 44100,
    "88.2 kHz": 88200,
    "96 kHz": 96000,
    "176.4 kHz": 176400,
    "352.8 kHz (DXD)": 352800,
}
BASIC_EXT_FMTS = ["DSF (.dsf)", "DFF (.dff)", "WV (.wv)", "FLAC (24-bit)", "WAV (24-bit)", "Audio CD"]
EXPERT_EXT_FMTS = [
    "DSF (.dsf)",
    "DFF (.dff)",
    "WV (.wv)",
    "FLAC (24-bit)",
    "WAV (24-bit)",
    "WAV (32-bit float)",
    "DXD (352.8k/24)",
    "ALAC (.m4a)",
    "AIFF (24-bit)",
    "Red Book Audio CD (16b/44.1k + CUE)",
]
EXT_FMT_MAP = {
    "DSF (.dsf)": "dsf",
    "DFF (.dff)": "dff",
    "WV (.wv)": "wv",
    "FLAC (24-bit)": "flac",
    "WAV (24-bit)": "wav",
    "Audio CD": "cd_redbook",
    "WAV (32-bit float)": "wav32f",
    "DXD (352.8k/24)": "dxd",
    "ALAC (.m4a)": "alac",
    "AIFF (24-bit)": "aiff",
    "Red Book Audio CD (16b/44.1k + CUE)": "cd_redbook",
}
PCM_EXT_LABELS = {
    "FLAC (24-bit)",
    "WAV (24-bit)",
    "Audio CD",
    "WAV (32-bit float)",
    "DXD (352.8k/24)",
    "ALAC (.m4a)",
    "AIFF (24-bit)",
    "Red Book Audio CD (16b/44.1k + CUE)",
}
CD_DITHER_GUI_MAP = {"TPDF": "tpdf", "Noise-Shaped TPDF": "tpdf_shaped", "None": "none"}
CD_GAIN_GUI_MAP = {
    "+0 dB": 0.0,
    "+1 dB": 1.0,
    "+2 dB": 2.0,
    "+3 dB": 3.0,
    "+4 dB": 4.0,
    "+5 dB": 5.0,
    "+6 dB (SACD Ref)": 6.0,
}
CD_CLIP_GUARD_GUI_MAP = {
    "Auto-Safe Gain (-0.1 dBTP)": "auto_safe",
    "Limiter (-0.1 dBFS)": "limiter",
    "Soft-Clip (-0.1 dB)": "soft_clip",
    "Off": "off",
}
PCM_LIMITER_MAP = {
    "Off": "off",
    "-0.1 dBFS Limiter": "limiter",
    "Soft-Clip (-0.1 dB)": "soft_clip",
    "Auto-Safe Gain": "auto_safe",
}
PRE_SDM_LIMITER_GUI_MAP = {
    "Off": "off",
    "Soft-Clip (-0.5 dB)": "soft_clip",
    "Limiter (-1.0 dB)": "limiter",
    "SACD-Safe (-3.0 dB)": "sacd_safe",
}
HDCD_MODE_GUI_MAP = {"Off": "off", "Auto (16b/44.1k)": "auto", "Force": "force"}
DEEMPH_MODE_GUI_MAP = {"Off": "off", "Auto (CUE/Tag)": "auto", "Force": "force"}
TARGET_LUFS_GUI_MAP = {
    "Off": None,
    "-23 LUFS (EBU)": -23.0,
    "-18 LUFS": -18.0,
    "-16 LUFS": -16.0,
    "-14 LUFS": -14.0,
}
LUFS_MODE_GUI_MAP = {"Album LUFS": "album", "Track LUFS": "track"}
ALBUM_GAIN_GUI_MAP = {
    "-6 dB (PCM SACD Ref)": "pcm_-6",
    "Auto (Peak-Safe)": "auto",
    "0 dB (Unity)": 0.0,
    "-1 dB": -1.0,
    "-2 dB": -2.0,
    "-3 dB": -3.0,
    "-4 dB": -4.0,
    "-6 dB (All Tracks)": -6.0,
    "-9 dB": -9.0,
    "-12 dB": -12.0,
}
DOWNMIX_GUI_MAP = {"Off (Native Ch)": "off", "ITU BS.775 -> 2.0": "bs775"}
CH_MAP_GUI_MAP = {"Default Layout": "default", "Swap L/R": "swap_lr", "ITU -> SMPTE (5.1)": "itu_to_smpte"}
SDM_ORDER_GUI_MAP = {
    "5th-Order CRFB": "5th",
    "5th-Order Gentle": "5th_gentle",
    "7th-Order CRFB": "7th",
    "8th-Order CLANS": "8th",
    "Custom JSON...": "custom",
}
SDM_DITHER_GUI_MAP = {"TPDF": "tpdf", "RPDF": "rpdf", "Shaped TPDF": "shaped", "None": "none"}
DSD_PRESET_GUI_MAP = {"Balanced (SoXR)": "balanced", "Archival (Max)": "archival", "Fast": "fast"}
WORKERS_GUI_MAP = {"Auto (Multi-Core)": 0, "1 Worker": 1, "2 Workers": 2, "4 Workers": 4, "8 Workers": 8}
AUDIO_MODE_GUI_MAP = {
    "WASAPI Shared": "wasapi_shared",
    "WASAPI Exclusive": "wasapi_exclusive",
    "WASAPI DoP (DSD)": "wasapi_dop",
    "ASIO (Native/DoP)": "asio",
}
AUDIO_MODE_INV_MAP = {v: k for k, v in AUDIO_MODE_GUI_MAP.items()}


@dataclass
class TrackEntry:
    path: str
    track: DsdTrack


@dataclass
class BatchJob:
    job_type: str  # "author", "extract", "shrink", "clean2048", "transcode"
    source: str
    output: str
    options: dict
    status: str = "Pending"


def _fmt_duration(seconds: float) -> str:
    total = int(round(seconds))
    m, s = divmod(total, 60)
    return f"{m:02d}:{s:02d}"


def _fmt_channels(ch: int) -> str:
    return {2: "2.0", 4: "4.0", 5: "5.0", 6: "5.1"}.get(ch, f"{ch}ch")


def _find_icon_path() -> Optional[str]:
    candidates = []
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        candidates.append(os.path.join(sys._MEIPASS, "icon.ico"))
    candidates.append(os.path.join(get_app_root_dir(), "icon.ico"))
    for c in candidates:
        if os.path.isfile(c):
            return c
    return None


def _open_folder_in_explorer(path: str):
    if not path:
        return
    folder = path if os.path.isdir(path) else os.path.dirname(path)
    if folder and os.path.isdir(folder):
        if hasattr(os, "startfile"):
            os.startfile(folder)

