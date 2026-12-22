"""
Cross-platform ctypes wrapper for the native C Sigma-Delta Modulator & DVD-ROM EDC library (`sdm5`).
Loads `sdm5.dll` (Windows), `libsdm5.so`/`sdm5.so` (Linux), or `libsdm5.dylib`/`sdm5.dylib` (macOS),
falling back cleanly to pure-Python NumPy when the native library is not yet compiled.
"""

import ctypes
import os
import sys
import threading
from typing import List, Optional, Tuple

from sacd_studio.services.tools_manager import find_sdm_library


class _Sdm5State(ctypes.Structure):
    _fields_ = [
        ("s1", ctypes.c_double),
        ("s2", ctypes.c_double),
        ("s3", ctypes.c_double),
        ("s4", ctypes.c_double),
        ("s5", ctypes.c_double),
        ("rng", ctypes.c_uint32),
    ]


class _SdmStateEx(ctypes.Structure):
    _fields_ = [
        ("s", ctypes.c_double * 10),
        ("prev_dither", ctypes.c_double),
        ("rng", ctypes.c_uint32),
    ]


_LOCK = threading.Lock()
_SDM_DLL: Optional[ctypes.CDLL] = None
_SDM_HAS_EX = False
_SDM_HAS_CUSTOM = False
_SDM_HAS_EDC = False
_WARNED_MISSING = False


def load_sdm_details() -> Tuple[Optional[ctypes.CDLL], bool, bool, bool]:
    """Load the native SDM library once and return `(dll, has_ex, has_custom, has_edc)`."""
    global _SDM_DLL, _SDM_HAS_EX, _SDM_HAS_CUSTOM, _SDM_HAS_EDC, _WARNED_MISSING
    with _LOCK:
        if _SDM_DLL is not None:
            return _SDM_DLL, _SDM_HAS_EX, _SDM_HAS_CUSTOM, _SDM_HAS_EDC

        candidates: List[str] = []
        env_lib = os.environ.get("SACD_SDM_LIB", "").strip()
        if env_lib and os.path.isfile(env_lib):
            candidates.append(env_lib)
        found = find_sdm_library()
        if found and found not in candidates:
            candidates.append(found)

        for c in candidates:
            if not os.path.isfile(c):
                continue
            try:
                dll = ctypes.CDLL(c)
            except OSError as exc:
                if not _WARNED_MISSING:
                    _WARNED_MISSING = True
                    print(
                        f"[SACD Studio] Warning: Could not load native SDM library '{c}' ({exc}); "
                        "using pure-Python NumPy fallback.",
                        file=sys.stderr,
                    )
                continue

            dll.sdm5_init.argtypes = [ctypes.POINTER(_Sdm5State), ctypes.c_uint32]
            dll.sdm5_modulate.argtypes = [
                ctypes.POINTER(_Sdm5State),
                ctypes.POINTER(ctypes.c_double),
                ctypes.POINTER(ctypes.c_uint8),
                ctypes.c_size_t,
            ]
            has_ex = False
            has_custom = False
            has_edc = False
            if hasattr(dll, "sdm_init") and hasattr(dll, "sdm_modulate_ex"):
                dll.sdm_init.argtypes = [ctypes.POINTER(_SdmStateEx), ctypes.c_uint32]
                dll.sdm_modulate_ex.argtypes = [
                    ctypes.POINTER(_SdmStateEx),
                    ctypes.POINTER(ctypes.c_double),
                    ctypes.POINTER(ctypes.c_uint8),
                    ctypes.c_size_t,
                    ctypes.c_int,
                    ctypes.c_int,
                ]
                has_ex = True
            if hasattr(dll, "sdm_modulate_custom"):
                dll.sdm_modulate_custom.argtypes = [
                    ctypes.POINTER(_SdmStateEx),
                    ctypes.POINTER(ctypes.c_double),
                    ctypes.POINTER(ctypes.c_uint8),
                    ctypes.c_size_t,
                    ctypes.c_int,
                    ctypes.POINTER(ctypes.c_double),
                    ctypes.POINTER(ctypes.c_double),
                    ctypes.c_double,
                    ctypes.c_int,
                ]
                has_custom = True
            if hasattr(dll, "dvd_edc_verify_buffer") and hasattr(dll, "dvd_edc_sector"):
                dll.dvd_edc_sector.restype = ctypes.c_uint32
                dll.dvd_edc_sector.argtypes = [ctypes.POINTER(ctypes.c_uint8)]
                dll.dvd_edc_verify_buffer.restype = ctypes.c_size_t
                dll.dvd_edc_verify_buffer.argtypes = [ctypes.POINTER(ctypes.c_uint8), ctypes.c_size_t]
                has_edc = True
            if hasattr(dll, "sdm_polyphase_upsample_8x"):
                dll.sdm_polyphase_upsample_8x.restype = None
                dll.sdm_polyphase_upsample_8x.argtypes = [
                    ctypes.POINTER(ctypes.c_double),
                    ctypes.c_size_t,
                    ctypes.POINTER(ctypes.c_double),
                    ctypes.c_int,
                    ctypes.POINTER(ctypes.c_double),
                ]
            if hasattr(dll, "sdm_upsample8x_and_modulate"):
                dll.sdm_upsample8x_and_modulate.restype = None
                dll.sdm_upsample8x_and_modulate.argtypes = [
                    ctypes.POINTER(_SdmStateEx),
                    ctypes.POINTER(ctypes.c_double),
                    ctypes.c_size_t,
                    ctypes.POINTER(ctypes.c_double),
                    ctypes.c_int,
                    ctypes.POINTER(ctypes.c_uint8),
                    ctypes.c_int,
                    ctypes.c_int,
                ]
            if hasattr(dll, "sdm_upsample8x_and_modulate_custom"):
                dll.sdm_upsample8x_and_modulate_custom.restype = None
                dll.sdm_upsample8x_and_modulate_custom.argtypes = [
                    ctypes.POINTER(_SdmStateEx),
                    ctypes.POINTER(ctypes.c_double),
                    ctypes.c_size_t,
                    ctypes.POINTER(ctypes.c_double),
                    ctypes.c_int,
                    ctypes.POINTER(ctypes.c_uint8),
                    ctypes.c_int,
                    ctypes.POINTER(ctypes.c_double),
                    ctypes.POINTER(ctypes.c_double),
                    ctypes.c_double,
                    ctypes.c_int,
                ]
            if hasattr(dll, "sdm_interleave_bytes"):
                dll.sdm_interleave_bytes.restype = None
                dll.sdm_interleave_bytes.argtypes = [
                    ctypes.POINTER(ctypes.POINTER(ctypes.c_uint8)),
                    ctypes.c_int,
                    ctypes.c_size_t,
                    ctypes.POINTER(ctypes.c_uint8),
                ]
            if hasattr(dll, "sdm_deinterleave_bytes"):
                dll.sdm_deinterleave_bytes.restype = None
                dll.sdm_deinterleave_bytes.argtypes = [
                    ctypes.POINTER(ctypes.c_uint8),
                    ctypes.c_int,
                    ctypes.c_size_t,
                    ctypes.POINTER(ctypes.POINTER(ctypes.c_uint8)),
                ]
            if hasattr(dll, "sdm_pack_stereo_3_in_14"):
                dll.sdm_pack_stereo_3_in_14.restype = None
                dll.sdm_pack_stereo_3_in_14.argtypes = [
                    ctypes.POINTER(ctypes.c_uint8),
                    ctypes.POINTER(ctypes.c_uint8),
                    ctypes.c_uint32,
                    ctypes.POINTER(ctypes.c_uint8),
                ]
            if hasattr(dll, "dvd_strip_2064_to_2048_verify"):
                dll.dvd_strip_2064_to_2048_verify.restype = ctypes.c_size_t
                dll.dvd_strip_2064_to_2048_verify.argtypes = [
                    ctypes.POINTER(ctypes.c_uint8),
                    ctypes.POINTER(ctypes.c_uint8),
                    ctypes.c_size_t,
                    ctypes.c_int,
                ]
            if hasattr(dll, "dsd_stage1_lut_decimate8"):
                dll.dsd_stage1_lut_decimate8.restype = None
                dll.dsd_stage1_lut_decimate8.argtypes = [
                    ctypes.POINTER(ctypes.c_uint8),
                    ctypes.c_size_t,
                    ctypes.POINTER(ctypes.c_double),
                    ctypes.c_int,
                    ctypes.POINTER(ctypes.c_double),
                ]
            if hasattr(dll, "fir_decimate_f64"):
                dll.fir_decimate_f64.restype = None
                dll.fir_decimate_f64.argtypes = [
                    ctypes.POINTER(ctypes.c_double),
                    ctypes.c_size_t,
                    ctypes.POINTER(ctypes.c_double),
                    ctypes.c_int,
                    ctypes.c_int,
                    ctypes.c_size_t,
                    ctypes.POINTER(ctypes.c_double),
                ]
            if hasattr(dll, "redbook_dither_shaped_i16"):
                dll.redbook_dither_shaped_i16.restype = None
                dll.redbook_dither_shaped_i16.argtypes = [
                    ctypes.POINTER(ctypes.c_double),
                    ctypes.POINTER(ctypes.c_double),
                    ctypes.c_size_t,
                    ctypes.POINTER(ctypes.c_double),
                    ctypes.POINTER(ctypes.c_double),
                    ctypes.POINTER(ctypes.c_int16),
                ]

            _SDM_DLL = dll
            _SDM_HAS_EX = has_ex
            _SDM_HAS_CUSTOM = has_custom
            _SDM_HAS_EDC = has_edc
            return _SDM_DLL, _SDM_HAS_EX, _SDM_HAS_CUSTOM, _SDM_HAS_EDC

        if not _WARNED_MISSING:
            _WARNED_MISSING = True
            print(
                "[SACD Studio] Native sdm5 library not found; using pure-Python NumPy fallback "
                "(run `python scripts/build_native.py` to compile).",
                file=sys.stderr,
            )
        return None, False, False, False


def load_sdm_library() -> Optional[ctypes.CDLL]:
    """Return the loaded native SDM library handle, or None if unavailable."""
    dll, _ex, _cust, _edc = load_sdm_details()
    return dll


def get_sdm_capabilities(lib_path: str) -> Tuple[bool, bool]:
    """Return `(has_extended_orders, has_custom_profiles)` for a native `sdm5` shared library."""
    try:
        lib = ctypes.CDLL(lib_path)
        return hasattr(lib, "sdm_modulate_ex"), hasattr(lib, "sdm_modulate_custom")
    except Exception:
        return False, False
