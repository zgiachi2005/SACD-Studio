"""Categorized PCM & DSP Settings modal dialog with hover tooltips for Extract SACD ISO."""

import customtkinter as ctk

from sacd_studio.ui.dialogs.authoring_dsp import attach_tooltip
from sacd_studio.ui.theme import (
    ACCENT,
    ACCENT_HOVER,
    BADGE_FG,
    BG_APP,
    BG_CARD,
    BORDER,
    BTN_SEC,
    BTN_SEC_HOVER,
    CD_DITHER_GUI_MAP,
    CH_MAP_GUI_MAP,
    DOWNMIX_GUI_MAP,
    LUFS_MODE_GUI_MAP,
    PCM_EXT_LABELS,
    PCM_LIMITER_MAP,
    TARGET_LUFS_GUI_MAP,
    TEXT_DIM,
    TEXT_MAIN,
    TEXT_MUTED,
)


class ExtractDspDialog(ctk.CTkToplevel):
    """Categorized PCM & Mastering DSP Settings window for Extract SACD ISO."""

    def __init__(self, parent, app_ref):
        super().__init__(parent)
        self.app_ref = app_ref
        self.title("Extract PCM & DSP Settings")
        self.geometry("680x620")
        self.minsize(620, 540)
        self.configure(fg_color=BG_APP)
        self.transient(parent)
        self.grab_set()

        fmt_val = app_ref.var_ext_fmt.get()
        is_pcm = fmt_val in PCM_EXT_LABELS
        is_dxd = (fmt_val == "DXD (352.8k/24)")
        is_cd = fmt_val in ("Audio CD", "Red Book Audio CD (16b/44.1k + CUE)")
        st_pcm = "normal" if is_pcm else "disabled"
        rates = (
            ["44.1 kHz", "88.2 kHz", "96 kHz", "176.4 kHz", "352.8 kHz (DXD)"]
            if app_ref.ui_mode == "expert"
            else ["44.1 kHz", "88.2 kHz", "96 kHz", "176.4 kHz"]
        )

        root = ctk.CTkFrame(self, fg_color="transparent")
        root.pack(fill="both", expand=True, padx=18, pady=16)
        root.columnconfigure(0, weight=1)
        root.rowconfigure(1, weight=1)

        hdr = ctk.CTkFrame(root, fg_color="transparent")
        hdr.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        hdr.columnconfigure(0, weight=1)
        ctk.CTkLabel(
            hdr,
            text="Extract PCM & Mastering DSP Settings",
            font=ctk.CTkFont(family="Segoe UI", size=18, weight="bold"),
            text_color=TEXT_MAIN,
        ).grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(
            hdr,
            text="Hover over any setting to see what it does. Applies when extracting to PCM formats.",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_MUTED,
        ).grid(row=1, column=0, sticky="w", pady=(2, 0))

        scroll = ctk.CTkScrollableFrame(root, fg_color="transparent")
        scroll.grid(row=1, column=0, sticky="nsew")
        scroll.columnconfigure(0, weight=1)

        # --- Category 1: PCM Output & Filtering ---
        cat_pcm = self._make_category(scroll, 0, "1. PCM Output & Ultrasonic Filtering")
        r_rate = self._make_row(
            cat_pcm, 0, "Sample Rate:",
            "Target PCM sample rate when decoding DSD64 (2.8224 MHz) to FLAC, WAV, ALAC, or AIFF.\n"
            "• 88.2 kHz / 176.4 kHz: Clean integer decimation from 2.8224 MHz.\n"
            "• 352.8 kHz (DXD): Full 1/8 DSD64 rate.",
        )
        opt_rate = ctk.CTkOptionMenu(
            r_rate, values=rates, variable=app_ref.var_ext_rate,
            width=180, height=28, corner_radius=6,
            fg_color=BTN_SEC, button_color=BTN_SEC_HOVER, button_hover_color=ACCENT,
        )
        opt_rate.configure(state="normal" if (is_pcm and not is_dxd and not is_cd) else "disabled")
        opt_rate.pack(side="left")

        r_gain = self._make_row(
            cat_pcm, 1, "PCM Gain:",
            "Linear gain boost applied during DSD → PCM conversion.\n"
            "SACD is mastered 6 dB quieter than 0 dBFS PCM, so +6 dB restores standard PCM playback volume.",
        )
        opt_gain = ctk.CTkOptionMenu(
            r_gain, values=["+0 dB", "+3 dB", "+6 dB"], variable=app_ref.var_ext_gain,
            width=180, height=28, corner_radius=6,
            fg_color=BTN_SEC, button_color=BTN_SEC_HOVER, button_hover_color=ACCENT,
        )
        opt_gain.configure(state=st_pcm)
        opt_gain.pack(side="left")

        r_lpf = self._make_row(
            cat_pcm, 2, "Ultrasonic LPF:",
            "Cascaded 24 dB/oct Butterworth low-pass filter at 352.8 kHz to remove ultrasonic DSD sigma-delta noise.\n"
            "• 30 kHz: Recommended transparent cutoff for 88.2+ kHz PCM.",
        )
        opt_lpf = ctk.CTkOptionMenu(
            r_lpf, values=["24 kHz", "30 kHz", "40 kHz", "Off"], variable=app_ref.var_ext_lpf,
            width=180, height=28, corner_radius=6,
            fg_color=BTN_SEC, button_color=BTN_SEC_HOVER, button_hover_color=ACCENT,
        )
        opt_lpf.configure(state=st_pcm)
        opt_lpf.pack(side="left")

        # --- Category 2: Loudness, Clip Guard & CD ---
        cat_loud = self._make_category(scroll, 1, "2. Loudness, Clip Guard & CD")
        r_lim = self._make_row(
            cat_loud, 0, "Clip Guard:",
            "Protects PCM peaks from clipping when +3/+6 dB gain or LUFS boost is applied:\n"
            "• -0.1 dBFS Limiter: Lookahead peak limiter.\n"
            "• Soft-Clip (-0.1 dB): Smooth tanh saturation.\n"
            "• Auto-Safe Gain: Caps linear album gain below -0.1 dBTP.",
        )
        opt_lim = ctk.CTkOptionMenu(
            r_lim, values=list(PCM_LIMITER_MAP.keys()), variable=app_ref.var_ext_limiter,
            width=180, height=28, corner_radius=6,
            fg_color=BTN_SEC, button_color=BTN_SEC_HOVER, button_hover_color=ACCENT,
        )
        opt_lim.configure(state=st_pcm)
        opt_lim.pack(side="left")

        r_lufs = self._make_row(
            cat_loud, 1, "Target LUFS:",
            "Normalizes extracted PCM loudness to an EBU R128 target.\n"
            "• Album LUFS: Uniform shift across all tracks, preserving album dynamics.\n"
            "• Track LUFS: Normalizes each track independently.",
        )
        opt_lufs = ctk.CTkOptionMenu(
            r_lufs, values=list(TARGET_LUFS_GUI_MAP.keys()), variable=app_ref.var_ext_target_lufs,
            width=142, height=28, corner_radius=6,
            fg_color=BTN_SEC, button_color=BTN_SEC_HOVER, button_hover_color=ACCENT,
        )
        opt_lufs.configure(state=st_pcm)
        opt_lufs.pack(side="left", padx=(0, 8))
        opt_lmode = ctk.CTkOptionMenu(
            r_lufs, values=list(LUFS_MODE_GUI_MAP.keys()), variable=app_ref.var_ext_lufs_mode,
            width=116, height=28, corner_radius=6,
            fg_color=BTN_SEC, button_color=BTN_SEC_HOVER, button_hover_color=ACCENT,
        )
        opt_lmode.configure(state=st_pcm)
        opt_lmode.pack(side="left")

        r_de = ctk.CTkFrame(cat_loud, fg_color="transparent")
        r_de.grid(row=3, column=0, sticky="ew", padx=14, pady=(2, 8))
        chk_de = ctk.CTkCheckBox(
            r_de, text="IEC 60908 De-Emphasis (50/15 µs)", variable=app_ref.var_ext_deemph,
            font=ctk.CTkFont(family="Segoe UI", size=12), text_color=TEXT_MAIN,
            fg_color=ACCENT, hover_color=ACCENT_HOVER,
        )
        chk_de.configure(state=st_pcm)
        chk_de.pack(side="left")
        attach_tooltip(
            chk_de,
            "Applies the exact IEC 60908 (50/15 µs) Red Book de-emphasis curve when extracting PCM from pre-emphasized transfers.",
        )

        r_cdd = self._make_row(
            cat_loud, 3, "CD Dither (16-bit):",
            "Dither mode used when exporting Red Book Audio CD (16-bit / 44.1 kHz + CUE):\n• TPDF: Flat triangular dither.\n• Noise-Shaped TPDF: Pushes noise above 15 kHz.\n• None: Direct rounding.",
        )
        opt_cdd = ctk.CTkOptionMenu(
            r_cdd, values=list(CD_DITHER_GUI_MAP.keys()), variable=app_ref.var_ext_cd_dither,
            width=180, height=28, corner_radius=6,
            fg_color=BTN_SEC, button_color=BTN_SEC_HOVER, button_hover_color=ACCENT,
        )
        opt_cdd.configure(state="normal" if is_cd else "disabled")
        opt_cdd.pack(side="left")

        # --- Category 3: Channel & Signal Conditioning ---
        cat_sig = self._make_category(scroll, 2, "3. Channel & Signal Conditioning")
        r_dm = self._make_row(
            cat_sig, 0, "Multichannel Downmix:",
            "Downmixes 4.0 / 5.0 / 5.1 SACD areas to Stereo 2.0 during PCM extraction using ITU-R BS.775 coefficients.",
        )
        opt_dm = ctk.CTkOptionMenu(
            r_dm, values=list(DOWNMIX_GUI_MAP.keys()), variable=app_ref.var_ext_downmix,
            width=180, height=28, corner_radius=6,
            fg_color=BTN_SEC, button_color=BTN_SEC_HOVER, button_hover_color=ACCENT,
        )
        opt_dm.configure(state=st_pcm)
        opt_dm.pack(side="left")

        r_chk = ctk.CTkFrame(cat_sig, fg_color="transparent")
        r_chk.grid(row=2, column=0, sticky="ew", padx=14, pady=(2, 8))
        chk_dc = ctk.CTkCheckBox(
            r_chk, text="DC Block", variable=app_ref.var_ext_dc_block,
            font=ctk.CTkFont(family="Segoe UI", size=12), text_color=TEXT_MAIN,
            fg_color=ACCENT, hover_color=ACCENT_HOVER,
        )
        chk_dc.configure(state=st_pcm)
        chk_dc.pack(side="left", padx=(0, 16))
        attach_tooltip(chk_dc, "Applies a 4 Hz high-pass filter to remove DC offset and sub-sonic drift from extracted PCM.")

        chk_ph = ctk.CTkCheckBox(
            r_chk, text="Invert Ø (180°)", variable=app_ref.var_ext_phase_invert,
            font=ctk.CTkFont(family="Segoe UI", size=12), text_color=TEXT_MAIN,
            fg_color=ACCENT, hover_color=ACCENT_HOVER,
        )
        chk_ph.configure(state=st_pcm)
        chk_ph.pack(side="left")
        attach_tooltip(chk_ph, "Inverts absolute waveform polarity by 180° in extracted PCM files.")

        r_cmap = self._make_row(
            cat_sig, 2, "Channel Map:",
            "Remaps channel order during PCM extraction (Default Layout, Swap L/R, or ITU → SMPTE 5.1).",
        )
        opt_cmap = ctk.CTkOptionMenu(
            r_cmap, values=list(CH_MAP_GUI_MAP.keys()), variable=app_ref.var_ext_ch_map,
            width=180, height=28, corner_radius=6,
            fg_color=BTN_SEC, button_color=BTN_SEC_HOVER, button_hover_color=ACCENT,
        )
        opt_cmap.configure(state=st_pcm)
        opt_cmap.pack(side="left")

        # Bottom bar
        foot = ctk.CTkFrame(root, fg_color="transparent")
        foot.grid(row=2, column=0, sticky="ew", pady=(10, 0))
        foot.columnconfigure(0, weight=1)
        ctk.CTkLabel(
            foot, text="Active summary updates automatically in Extract SACD ISO.",
            font=ctk.CTkFont(family="Segoe UI", size=11), text_color=TEXT_DIM,
        ).grid(row=0, column=0, sticky="w")
        ctk.CTkButton(
            foot, text="Reset Defaults", width=116, height=32, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self._reset_defaults,
        ).grid(row=0, column=1, padx=(0, 8))
        ctk.CTkButton(
            foot, text="Done", width=96, height=32, corner_radius=8,
            fg_color=ACCENT, hover_color=ACCENT_HOVER, font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            command=self._on_close,
        ).grid(row=0, column=2)

        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _make_category(self, parent, grid_row: int, title: str) -> ctk.CTkFrame:
        card = ctk.CTkFrame(parent, fg_color=BG_CARD, border_color=BORDER, border_width=1, corner_radius=10)
        card.grid(row=grid_row, column=0, sticky="ew", pady=(0, 10))
        card.columnconfigure(0, weight=1)
        ctk.CTkLabel(
            card, text=title, font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            text_color=BADGE_FG, anchor="w",
        ).grid(row=0, column=0, sticky="w", padx=14, pady=(10, 6))
        return card

    def _make_row(self, card: ctk.CTkFrame, offset: int, label_text: str, tooltip_text: str) -> ctk.CTkFrame:
        row = ctk.CTkFrame(card, fg_color="transparent")
        row.grid(row=offset + 1, column=0, sticky="ew", padx=14, pady=(2, 8))
        lbl = ctk.CTkLabel(
            row, text=label_text, width=142, anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=12), text_color=TEXT_MUTED,
        )
        lbl.pack(side="left", padx=(0, 8))
        ctrl_wrap = ctk.CTkFrame(row, fg_color="transparent")
        ctrl_wrap.pack(side="left", fill="x", expand=True)
        attach_tooltip([row, lbl], tooltip_text)
        return ctrl_wrap

    def _reset_defaults(self):
        self.app_ref.var_ext_rate.set("88.2 kHz")
        self.app_ref.var_ext_gain.set("+6 dB")
        self.app_ref.var_ext_lpf.set("30 kHz")
        self.app_ref.var_ext_limiter.set("-0.1 dBFS Limiter")
        self.app_ref.var_ext_target_lufs.set("Off")
        self.app_ref.var_ext_lufs_mode.set("Album LUFS")
        self.app_ref.var_ext_deemph.set(False)
        self.app_ref.var_ext_downmix.set("Off (Native Ch)")
        self.app_ref.var_ext_dc_block.set(False)
        self.app_ref.var_ext_phase_invert.set(False)
        self.app_ref.var_ext_ch_map.set("Default Layout")
        self.app_ref.var_ext_cd_dither.set("TPDF")

    def _on_close(self):
        try:
            self.app_ref._update_ext_dsp_pill()
        except Exception:
            pass
        self.destroy()
