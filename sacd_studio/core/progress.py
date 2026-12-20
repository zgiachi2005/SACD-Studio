"""Live throughput (x realtime / MB/s) and ETA progress formatting helpers."""

import time
from typing import Optional


def format_duration_eta(seconds: float) -> str:
    """Format remaining seconds as `mm:ss` or `hh:mm:ss`."""
    if seconds <= 0 or seconds != seconds:  # <= 0 or NaN
        return "00:00"
    sec = int(round(seconds))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h:02d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


class ProgressTracker:
    """Tracks EWMA speed and ETA for long-running audio authoring, shrink, extract, and batch jobs."""

    def __init__(
        self,
        audio_duration_sec: float = 0.0,
        total_bytes: int = 0,
        ewma_alpha: float = 0.25,
    ):
        self.audio_duration_sec = max(0.0, float(audio_duration_sec or 0.0))
        self.total_bytes = max(0, int(total_bytes or 0))
        self.ewma_alpha = max(0.05, min(1.0, float(ewma_alpha)))
        self.start_time = time.monotonic()
        self._last_time = self.start_time
        self._last_frac = 0.0
        self._rate_frac_per_sec: Optional[float] = None

    def reset(self, audio_duration_sec: Optional[float] = None, total_bytes: Optional[int] = None) -> None:
        if audio_duration_sec is not None:
            self.audio_duration_sec = max(0.0, float(audio_duration_sec or 0.0))
        if total_bytes is not None:
            self.total_bytes = max(0, int(total_bytes or 0))
        self.start_time = time.monotonic()
        self._last_time = self.start_time
        self._last_frac = 0.0
        self._rate_frac_per_sec = None

    def update(self, step: float, total: float, msg: str) -> tuple:
        """
        Update tracker with `(step, total, msg)` and return `(clamped_frac, formatted_label)`.
        `formatted_label` looks like:
          `42% — DST-compressing track 2/5 (42%) • 14.2x • ETA 01:48`
        """
        frac = max(0.0, min(1.0, float(step) / max(1.0, float(total))))
        pct = int(round(frac * 100.0))
        now = time.monotonic()
        elapsed = max(1e-6, now - self.start_time)

        if frac < self._last_frac - 0.05:
            # Progress restarted for a new sub-pass
            self._last_frac = frac
            self._last_time = now
            self._rate_frac_per_sec = None
        else:
            dt = now - self._last_time
            df = frac - self._last_frac
            if dt >= 0.25 and df > 0.0:
                inst_rate = df / dt
                if self._rate_frac_per_sec is None:
                    self._rate_frac_per_sec = inst_rate
                else:
                    a = self.ewma_alpha
                    self._rate_frac_per_sec = a * inst_rate + (1.0 - a) * self._rate_frac_per_sec
                self._last_time = now
                self._last_frac = frac

        # Use overall average rate if EWMA hasn't settled yet
        eff_rate = self._rate_frac_per_sec
        if eff_rate is None and frac >= 0.01 and elapsed >= 0.5:
            eff_rate = frac / elapsed

        extras = []
        if eff_rate is not None and eff_rate > 1e-9 and 0.01 <= frac < 1.0:
            if self.audio_duration_sec > 0.0:
                rt = eff_rate * self.audio_duration_sec
                extras.append(f"{rt:.1f}x")
            elif self.total_bytes > 0:
                mb_s = (eff_rate * self.total_bytes) / (1024.0 * 1024.0)
                extras.append(f"{mb_s:.1f} MB/s")
            eta_sec = (1.0 - frac) / eff_rate
            if eta_sec < 86400 * 7:
                extras.append(f"ETA {format_duration_eta(eta_sec)}")

        base = f"{pct}% — {msg}"
        if extras:
            return frac, f"{base} • {' • '.join(extras)}"
        return frac, base
