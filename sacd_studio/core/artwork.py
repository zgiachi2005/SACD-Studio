"""Cover art optimization, resizing (<= 1400 px), and metadata helpers."""

import io
import os
from typing import Optional, Tuple

from PIL import Image, ImageOps


DEFAULT_MAX_COVER_DIM = 1400
DEFAULT_COVER_JPEG_QUALITY = 92


def get_image_info(path: str) -> Tuple[int, int, str]:
    """Return `(width, height, format_str)` for an image file."""
    with Image.open(path) as img:
        return img.width, img.height, str(img.format or "IMG").upper()


def optimize_cover_art_bytes(
    src_path: str,
    max_dim: int = DEFAULT_MAX_COVER_DIM,
    jpeg_quality: int = DEFAULT_COVER_JPEG_QUALITY,
) -> Tuple[bytes, str, int, int]:
    """
    Auto-orient, convert to RGB, resize proportionally if larger than `max_dim`,
    and encode as an optimized JPEG.
    Returns `(jpeg_bytes, mime_type, out_width, out_height)`.
    """
    lim = max(64, int(max_dim))
    q = max(40, min(98, int(jpeg_quality)))
    with Image.open(src_path) as raw:
        img = ImageOps.exif_transpose(raw)
        if img.mode in ("RGBA", "LA", "PA"):
            bg = Image.new("RGB", img.size, (0, 0, 0))
            alpha = img.convert("RGBA").split()[3]
            bg.paste(img.convert("RGB"), mask=alpha)
            img = bg
        elif img.mode != "RGB":
            img = img.convert("RGB")

        w, h = img.size
        if max(w, h) > lim:
            img.thumbnail((lim, lim), Image.Resampling.LANCZOS)
            w, h = img.size

        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=q, optimize=True, progressive=True)
        return buf.getvalue(), "image/jpeg", w, h


def save_optimized_cover_art(
    src_path: str,
    dst_path: str,
    max_dim: int = DEFAULT_MAX_COVER_DIM,
    jpeg_quality: int = DEFAULT_COVER_JPEG_QUALITY,
) -> Tuple[str, int, int, int]:
    """
    Optimize `src_path` to JPEG (<= `max_dim` px) and save to `dst_path`.
    Returns `(dst_path, width, height, size_bytes)`.
    """
    data, _mime, w, h = optimize_cover_art_bytes(src_path, max_dim=max_dim, jpeg_quality=jpeg_quality)
    os.makedirs(os.path.dirname(os.path.abspath(dst_path)), exist_ok=True)
    with open(dst_path, "wb") as f:
        f.write(data)
    return dst_path, w, h, len(data)


def prepare_cover_for_iso_dir(src_cover: str, target_dir: str, max_dim: int = DEFAULT_MAX_COVER_DIM) -> Optional[str]:
    """Save an optimized `Cover.jpg` (<= 1400 px) inside `target_dir`."""
    if not src_cover or not os.path.isfile(src_cover):
        return None
    dst = os.path.join(target_dir, "Cover.jpg")
    save_optimized_cover_art(src_cover, dst, max_dim=max_dim)
    return dst
