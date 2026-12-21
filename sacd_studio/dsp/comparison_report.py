"""Side-by-side Before vs. After DSD/PCM Spectral & Mastering Quality Comparison Report (NumPy + Pillow)."""

import math
import os
from typing import Dict, Optional, Tuple

import numpy as np
from PIL import Image, ImageDraw, ImageFont

from sacd_studio.dsp.analyzer import compute_file_analysis


def _arr_max(arr, default: float) -> float:
    if arr is None or len(arr) == 0:
        return default
    return float(np.max(arr))


def _load_font(size: int, bold: bool = False):
    candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "C:/Windows/Fonts/segoeuib.ttf" if bold else "C:/Windows/Fonts/segoeui.ttf",
        "C:/Windows/Fonts/arialbd.ttf" if bold else "C:/Windows/Fonts/arial.ttf",
    ]
    for p in candidates:
        if os.path.isfile(p):
            try:
                return ImageFont.truetype(p, size)
            except OSError:
                pass
    return ImageFont.load_default()


def _fmt_db(v: Optional[float], unit: str = "dB") -> str:
    if v is None or (isinstance(v, float) and (math.isnan(v) or math.isinf(v))):
        return "—"
    if v <= -115.0:
        return "-inf"
    return f"{v:+.2f} {unit}" if unit == "LUFS" else f"{v:.2f} {unit}"


def _draw_polyline(draw: ImageDraw.ImageDraw, xs, ys, x0: int, y0: int, w: int, h: int, x_max: float, y_min: float, y_max: float, color, width: int = 2):
    if len(xs) < 2 or len(ys) < 2:
        return
    pts = []
    span_y = max(1e-6, y_max - y_min)
    span_x = max(1e-6, x_max)
    for xv, yv in zip(xs, ys):
        px = x0 + (min(x_max, max(0.0, float(xv))) / span_x) * w
        py = y0 + h - ((min(y_max, max(y_min, float(yv))) - y_min) / span_y) * h
        pts.append((px, py))
    draw.line(pts, fill=color, width=width)


def _draw_waveform_panel(draw: ImageDraw.ImageDraw, box: Tuple[int, int, int, int], w_min, w_max, w_rms, clips, title: str, color_env, color_rms, f_lbl):
    x0, y0, x1, y1 = box
    w = x1 - x0
    h = y1 - y0
    mid = y0 + h * 0.5
    draw.rectangle(box, fill="#111827", outline="#283548", width=1)
    draw.line([(x0, mid), (x1, mid)], fill="#2A3649", width=1)
    draw.text((x0 + 8, y0 + 5), title, fill="#CBD5E1", font=f_lbl)
    n = len(w_min)
    if n <= 0:
        return
    step = max(1, n // max(1, w))
    for i in range(0, n, step):
        px = x0 + int((i / max(1, n - 1)) * (w - 1))
        lo = mid - max(-1.0, min(1.0, float(w_min[i]))) * (h * 0.44)
        hi = mid - max(-1.0, min(1.0, float(w_max[i]))) * (h * 0.44)
        rms = min(1.0, float(w_rms[i])) * (h * 0.44)
        draw.line([(px, lo), (px, hi)], fill=color_env, width=1)
        draw.line([(px, mid - rms), (px, mid + rms)], fill=color_rms, width=1)
    if clips is not None and len(clips) > 0:
        for ci in clips[:400]:
            px = x0 + int((ci / max(1, n - 1)) * (w - 1))
            draw.line([(px, y0 + 2), (px, y0 + 10)], fill="#EF4444", width=1)


def generate_comparison_report(
    src_path: str,
    dst_path: str,
    out_png_path: str,
    max_sec: float = 20.0,
    src_label: str = "Source (Before)",
    dst_label: str = "Processed (After)",
) -> Dict[str, object]:
    """
    Analyze two audio files (e.g. source PCM vs authored DSD64) and render a side-by-side
    PNG comparison report with overlaid ultrasonic spectrum, waveforms, and DR/LUFS/True-Peak table.
    """
    a_src = compute_file_analysis(src_path, max_sec=max_sec)
    a_dst = compute_file_analysis(dst_path, max_sec=max_sec)

    from sacd_studio.dsp.loudness import scan_audio_loudness

    def _m(path: str, d: dict) -> dict:
        li = scan_audio_loudness(path, include_dr=True)
        return {
            "sample_rate": int(d.get("sample_rate", 0) or 0),
            "channels": int(d.get("channels", 2) or 2),
            "dr_score": float(d.get("dr_score", 0.0) or (getattr(li, "dr_score", 0.0) if li else 0.0)),
            "crest_db": float(d.get("crest_db", 0.0) or (getattr(li, "crest_db", 0.0) if li else 0.0)),
            "lufs": float(d.get("lufs", float("nan"))) if d.get("lufs") is not None else (float(li.integrated_lufs) if li else float("nan")),
            "tp_db": float(d.get("true_peak_dbfs", float("nan"))) if d.get("true_peak_dbfs") is not None else (float(li.true_peak_dbfs) if li else float("nan")),
            "dr_left": float(getattr(li, "dr_left", 0.0) or 0.0) if li is not None else 0.0,
            "dr_right": float(getattr(li, "dr_right", 0.0) or 0.0) if li is not None else 0.0,
            "pk_left": float(getattr(li, "peak_left_dbfs", -120.0) if li is not None else -120.0),
            "pk_right": float(getattr(li, "peak_right_dbfs", -120.0) if li is not None else -120.0),
            "clips": len(d.get("clip_indices", ()) or ()),
        }

    m_src = _m(src_path, a_src)
    m_dst = _m(dst_path, a_dst)

    # Render crisp dark-studio 1600x980 PNG
    W, H = 1600, 980
    img = Image.new("RGB", (W, H), "#0B1120")
    draw = ImageDraw.Draw(img)
    f_title = _load_font(26, bold=True)
    f_sub = _load_font(15, bold=False)
    f_hdr = _load_font(16, bold=True)
    f_lbl = _load_font(13, bold=False)
    f_mono = _load_font(14, bold=True)

    # Header
    draw.rectangle([0, 0, W, 80], fill="#111827")
    draw.line([(0, 80), (W, 80)], fill="#1F2937", width=2)
    draw.text((30, 16), "SACD Studio — Before vs. After Mastering Comparison", fill="#F8FAFC", font=f_title)
    draw.text(
        (30, 50),
        f"{src_label}: {os.path.basename(src_path)}   vs.   {dst_label}: {os.path.basename(dst_path)}",
        fill="#94A3B8",
        font=f_sub,
    )

    # Spectrum overlay panel
    sx0, sy0, sx1, sy1 = 70, 118, W - 40, 495
    sw, sh = sx1 - sx0, sy1 - sy0
    draw.rectangle([sx0, sy0, sx1, sy1], fill="#111827", outline="#283548", width=1)
    max_hz = max(_arr_max(a_src.get("freqs_hz"), 44100.0), _arr_max(a_dst.get("freqs_hz"), 100000.0))
    max_hz = max(24000.0, min(120000.0, max_hz))
    y_min, y_max = -150.0, 0.0

    # Grid lines
    for db in range(-140, 1, 20):
        py = sy0 + sh - ((db - y_min) / (y_max - y_min)) * sh
        draw.line([(sx0, py), (sx1, py)], fill="#1E293B", width=1)
        draw.text((16, py - 7), f"{db:4d} dB", fill="#64748B", font=f_lbl)
    step_khz = 10 if max_hz <= 60000 else 20
    khz = 0
    while khz * 1000 <= max_hz:
        px = sx0 + (khz * 1000.0 / max_hz) * sw
        draw.line([(px, sy0), (px, sy1)], fill="#1E293B", width=1)
        draw.text((px - 16, sy1 + 6), f"{khz} kHz", fill="#64748B", font=f_lbl)
        khz += step_khz
    # Highlight 20 kHz audible boundary
    if max_hz >= 22000.0:
        px20 = sx0 + (20000.0 / max_hz) * sw
        draw.line([(px20, sy0), (px20, sy1)], fill="#475569", width=1)
        draw.text((px20 + 4, sy0 + 6), "20 kHz", fill="#94A3B8", font=f_lbl)

    draw.text((sx0 + 12, sy0 - 24), "Overlaid PSD Spectrum (Welch Hann FFT)", fill="#E2E8F0", font=f_hdr)
    # Legend
    draw.rectangle([sx1 - 360, sy0 - 24, sx1 - 342, sy0 - 12], fill="#38BDF8")
    draw.text((sx1 - 335, sy0 - 26), src_label[:22], fill="#CBD5E1", font=f_lbl)
    draw.rectangle([sx1 - 175, sy0 - 24, sx1 - 157, sy0 - 12], fill="#F59E0B")
    draw.text((sx1 - 150, sy0 - 26), dst_label[:22], fill="#CBD5E1", font=f_lbl)

    _draw_polyline(draw, a_src.get("freqs_hz", []), a_src.get("mag_db", []), sx0, sy0, sw, sh, max_hz, y_min, y_max, "#38BDF8", width=2)
    _draw_polyline(draw, a_dst.get("freqs_hz", []), a_dst.get("mag_db", []), sx0, sy0, sw, sh, max_hz, y_min, y_max, "#F59E0B", width=2)

    # Side-by-side / stacked waveforms
    _draw_waveform_panel(
        draw,
        (70, 540, 930, 730),
        a_src.get("wave_min", []),
        a_src.get("wave_max", []),
        a_src.get("wave_rms", []),
        a_src.get("clip_indices", []),
        f"{src_label} — Waveform Envelope",
        "#0284C7",
        "#38BDF8",
        f_lbl,
    )
    _draw_waveform_panel(
        draw,
        (70, 748, 930, 938),
        a_dst.get("wave_min", []),
        a_dst.get("wave_max", []),
        a_dst.get("wave_rms", []),
        a_dst.get("clip_indices", []),
        f"{dst_label} — Waveform Envelope",
        "#B45309",
        "#F59E0B",
        f_lbl,
    )

    # Metrics comparison table on the right
    tx0, ty0, tx1, ty1 = 960, 540, W - 40, 938
    draw.rectangle([tx0, ty0, tx1, ty1], fill="#111827", outline="#283548", width=1)
    draw.text((tx0 + 18, ty0 + 14), "Quality & Loudness Metrics", fill="#F8FAFC", font=f_hdr)
    col_x = (tx0 + 18, tx0 + 210, tx0 + 350, tx0 + 490)
    hy = ty0 + 48
    draw.text((col_x[0], hy), "Metric", fill="#94A3B8", font=f_lbl)
    draw.text((col_x[1], hy), "Before", fill="#38BDF8", font=f_lbl)
    draw.text((col_x[2], hy), "After", fill="#F59E0B", font=f_lbl)
    draw.text((col_x[3], hy), "Delta", fill="#94A3B8", font=f_lbl)
    draw.line([(tx0 + 14, hy + 22), (tx1 - 14, hy + 22)], fill="#283548", width=1)

    rows = [
        ("Sample Rate", f"{m_src['sample_rate']:,} Hz", f"{m_dst['sample_rate']:,} Hz", "—"),
        ("Channels", f"{m_src['channels']} ch", f"{m_dst['channels']} ch", "—"),
        ("Track DR (TT-DR14)", f"DR{m_src['dr_score']:.1f}", f"DR{m_dst['dr_score']:.1f}", f"{m_dst['dr_score'] - m_src['dr_score']:+.1f}"),
        ("L / R DR", f"{m_src['dr_left']:.1f} / {m_src['dr_right']:.1f}", f"{m_dst['dr_left']:.1f} / {m_dst['dr_right']:.1f}", "—"),
        ("Integrated LUFS", _fmt_db(m_src["lufs"], "LUFS"), _fmt_db(m_dst["lufs"], "LUFS"), f"{m_dst['lufs'] - m_src['lufs']:+.2f}" if not (math.isnan(m_src["lufs"]) or math.isnan(m_dst["lufs"])) else "—"),
        ("True Peak (dBTP)", _fmt_db(m_src["tp_db"], "dB"), _fmt_db(m_dst["tp_db"], "dB"), f"{m_dst['tp_db'] - m_src['tp_db']:+.2f}" if not (math.isnan(m_src["tp_db"]) or math.isnan(m_dst["tp_db"])) else "—"),
        ("L / R Peak (dBFS)", f"{m_src['pk_left']:.1f} / {m_src['pk_right']:.1f}", f"{m_dst['pk_left']:.1f} / {m_dst['pk_right']:.1f}", "—"),
        ("Crest Factor", f"{m_src['crest_db']:.2f} dB", f"{m_dst['crest_db']:.2f} dB", f"{m_dst['crest_db'] - m_src['crest_db']:+.2f}"),
        ("Clip Bins (>=0.988)", f"{m_src['clips']}", f"{m_dst['clips']}", f"{m_dst['clips'] - m_src['clips']:+d}"),
    ]
    ry = hy + 32
    for label, v_before, v_after, v_delta in rows:
        draw.text((col_x[0], ry), label, fill="#CBD5E1", font=f_lbl)
        draw.text((col_x[1], ry), v_before, fill="#E0F2FE", font=f_mono)
        draw.text((col_x[2], ry), v_after, fill="#FEF3C7", font=f_mono)
        draw.text((col_x[3], ry), v_delta, fill="#A7F3D0" if v_delta.startswith("+") else "#94A3B8", font=f_mono)
        ry += 34

    os.makedirs(os.path.dirname(os.path.abspath(out_png_path)), exist_ok=True)
    img.save(out_png_path, format="PNG")
    return {"output_png": out_png_path, "before": m_src, "after": m_dst}
