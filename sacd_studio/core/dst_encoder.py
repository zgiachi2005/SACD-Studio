"""
DST (Direct Stream Transfer) encoder wrapper using cladst.exe.
Encodes any DsdTrack (2ch stereo or 4/5/6ch multichannel) into a list of raw MPEG-4 DST frames
by encoding to a temporary DST-compressed DSDIFF (.dff) and extracting its DSTF chunks.
"""

import os
import struct
import subprocess
import tempfile
from typing import Iterator, List

from sacd_studio.core.dsd_reader import DsdTrack
from sacd_studio.services.tools_manager import find_tool_binary

_BIT_REV = bytes(int(f"{b:08b}"[::-1], 2) for b in range(256))
_DSF_BLOCK = 4096

# DSF channel_type codes: 2=Stereo, 4=Quad, 6=5ch, 7=5.1ch
_DSF_CH_TYPE = {2: 2, 4: 4, 5: 6, 6: 7}


def _find_cladst() -> str:
    found = find_tool_binary("cladst")
    if found:
        return found
    raise FileNotFoundError(
        "cladst executable not found. Run `python scripts/fetch_tools.py` or add cladst to PATH."
    )


def _write_temp_dsf(track: DsdTrack, path: str) -> None:
    ch = track.channels
    ch_type = _DSF_CH_TYPE.get(ch, ch)
    min_bytes = min(len(c) for c in track.channel_data)
    padded_bytes = ((min_bytes + _DSF_BLOCK - 1) // _DSF_BLOCK) * _DSF_BLOCK

    # Convert MSB-first planar bytes back to LSB-first 4096-byte interleaved blocks for DSF
    ch_lsb = [
        track.channel_data[c][:min_bytes].translate(_BIT_REV).ljust(padded_bytes, b"\x69")
        for c in range(ch)
    ]
    payload = bytearray()
    for off in range(0, padded_bytes, _DSF_BLOCK):
        for c in range(ch):
            payload.extend(ch_lsb[c][off : off + _DSF_BLOCK])

    data_size = 12 + len(payload)
    fmt_chunk = struct.pack(
        "<4sQIIIIIIQII",
        b"fmt ",
        52,
        1,
        0,
        ch_type,
        ch,
        track.sample_rate,
        1,
        track.sample_count,
        _DSF_BLOCK,
        0,
    )
    dsd_chunk = struct.pack("<4sQQQ", b"DSD ", 28, 28 + 52 + data_size, 0)
    data_hdr = struct.pack("<4sQ", b"data", data_size)
    with open(path, "wb") as f:
        f.write(dsd_chunk + fmt_chunk + data_hdr + payload)


def iter_dst_frames_from_dff(path: str) -> Iterator[bytes]:
    """Stream raw DSTF frame payloads from a DST-compressed DSDIFF (.dff) file."""
    yielded = 0
    with open(path, "rb") as f:
        if f.read(4) != b"FRM8":
            raise ValueError("Invalid DST DFF output from cladst (missing FRM8).")
        _form_size = struct.unpack(">Q", f.read(8))[0]
        if f.read(4) != b"DSD ":
            raise ValueError("Invalid DST DFF output from cladst (missing DSD ).")

        while True:
            hdr = f.read(12)
            if len(hdr) < 12:
                break
            ck_id = hdr[:4]
            ck_size = struct.unpack(">Q", hdr[4:12])[0]
            if ck_id == b"DST ":
                dst_end = f.tell() + ck_size
                while f.tell() < dst_end:
                    sub = f.read(12)
                    if len(sub) < 12:
                        break
                    sub_id = sub[:4]
                    sub_size = struct.unpack(">Q", sub[4:12])[0]
                    if sub_id == b"DSTF":
                        payload = f.read(sub_size)
                        if sub_size % 2 == 1:
                            f.read(1)
                        yielded += 1
                        yield payload
                    else:
                        f.seek(sub_size + (sub_size % 2), os.SEEK_CUR)
                break
            else:
                f.seek(ck_size + (ck_size % 2), os.SEEK_CUR)

    if yielded == 0:
        raise ValueError("No DSTF frames found in cladst output.")


def _extract_dst_frames_from_dff(path: str) -> List[bytes]:
    """Parse a DST-compressed DSDIFF (.dff) and return all raw DSTF frame payloads."""
    return list(iter_dst_frames_from_dff(path))


def encode_dsf_file_to_dst_dff(in_dsf: str, out_dff: str, title: str = "") -> str:
    """Encode an existing DSF file on disk to a DST-compressed DSDIFF (.dff) file via cladst."""
    cladst = _find_cladst()
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    res = subprocess.run(
        [cladst, "-f", in_dsf, out_dff],
        capture_output=True,
        text=True,
        creationflags=creation_flags,
    )
    if res.returncode != 0 or not os.path.isfile(out_dff):
        err = (res.stderr or res.stdout or "").strip()
        label = title or os.path.basename(in_dsf)
        raise RuntimeError(f"DST encoding failed for '{label}': {err}")
    return out_dff


def encode_track_to_dst(track: DsdTrack) -> List[bytes]:
    """Encode a DsdTrack into a list of raw DST frames using cladst.exe."""
    with tempfile.TemporaryDirectory(prefix="sacd_dst_") as tmpdir:
        in_dsf = os.path.join(tmpdir, "input.dsf")
        out_dff = os.path.join(tmpdir, "output.dff")
        _write_temp_dsf(track, in_dsf)
        encode_dsf_file_to_dst_dff(in_dsf, out_dff, title=track.title)
        return list(iter_dst_frames_from_dff(out_dff))
