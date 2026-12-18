"""Categorized DSD128+ -> DSD64 Transcoder & Mastering DSP modal dialog with hover tooltips."""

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
    CD_CLIP_GUARD_GUI_MAP,
    CD_DITHER_GUI_MAP,
    CD_GAIN_GUI_MAP,
    CH_MAP_GUI_MAP,
    DEEMPH_MODE_GUI_MAP,
    DSD_PRESET_GUI_MAP,
    HDCD_MODE_GUI_MAP,
    PRE_SDM_LIMITER_GUI_MAP,
    SDM_DITHER_GUI_MAP,
    SDM_ORDER_GUI_MAP,
    TARGET_LUFS_GUI_MAP,
    TEXT_DIM,
    TEXT_MAIN,
    TEXT_MUTED,
)

TC_FMT_GUI_MAP = {
    "DSF (.dsf)": "dsf",
    "WavPack (.wv)": "wv",
    "Red Book Audio CD (16-bit / 44.1 kHz + CUE)": "cd_redbook",
}
TC_GAIN_GUI_MAP = {
    "0 dB": 0.0,
    "-1 dB": -1.0,
    "-2 dB": -2.0,
    "-3 dB": -3.0,
    "-4 dB": -4.0,
    "-6 dB (SACD Ref)": -6.0,
    "-9 dB": -9.0,
    "-12 dB": -12.0,
    "+3 dB": 3.0,
    "+6 dB": 6.0,
}


class TranscodeDspDialog(ctk.CTkToplevel):
    """Categorized Transcoder & Mastering DSP Settings window for DSD Transcoder tab."""

    def __init__(self, parent, app_ref):
        super().__init__(parent)
        self.app_ref = app_ref
        self.title("DSD Transcoder & Mastering Settings")
        self.geometry("680x640")
        self.minsize(620, 560)
        self.configure(fg_color=BG_APP)
        self.transient(parent)
        self.grab_set()

        root = ctk.CTkFrame(self, fg_color="transparent")
        root.pack(fill="both", expand=True, padx=18, pady=16)
        root.columnconfigure(0, weight=1)
        root.rowconfigure(1, weight=1)

        hdr = ctk.CTkFrame(root, fg_color="transparent")
        hdr.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        hdr.columnconfigure(0, weight=1)
        ctk.CTkLabel(
            hdr,
            text="DSD Transcoder & Mastering DSP Settings",
            font=ctk.CTkFont(family="Segoe UI", size=18, weight="bold"),
            text_color=TEXT_MAIN,
        ).grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(
            hdr,
            text="Hover over any setting to see what it does. Applies to all queued DSD128+ and hi-res PCM files.",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_MUTED,
        ).grid(row=1, column=0, sticky="w", pady=(2, 0))

        scroll = ctk.CTkScrollableFrame(root, fg_color="transparent")
        scroll.grid(row=1, column=0, sticky="nsew")
        scroll.columnconfigure(0, weight=1)

        # --- Category 1: Output & Sigma-Delta Modulator ---
        cat_sdm = self._make_category(scroll, 0, "1. Output Format & Sigma-Delta Modulator")
        r_fmt = self._make_row(
            cat_sdm, 0, "Target Format:",
            "Output DSD64 container format:\n• DSF (.dsf): Uncompressed Sony DSD Stream File with ID3v2 tags.\n• WavPack (.wv): Losslessly compressed DSD64 (~50% smaller).",
        )
        ctk.CTkOptionMenu(
            r_fmt, values=list(TC_FMT_GUI_MAP.keys()), variable=app_ref.var_tc_fmt,
            width=180, height=28, corner_radius=6,
            fg_color=BTN_SEC, button_color=BTN_SEC_HOVER, button_hover_color=ACCENT,
        ).pack(side="left")

        r_ord = self._make_row(
            cat_sdm, 1, "SDM Order:",
            "Noise-shaping modulator topology (5th CRFB, 5th Gentle, 7th CRFB, 8th CLANS, or Custom JSON).",
        )
        ctk.CTkOptionMenu(
            r_ord, values=list(SDM_ORDER_GUI_MAP.keys()), variable=app_ref.var_tc_sdm_order,
            command=app_ref._on_tc_sdm_order_change,
            width=180, height=28, corner_radius=6,
            fg_color=BTN_SEC, button_color=BTN_SEC_HOVER, button_hover_color=ACCENT,
        ).pack(side="left")

        r_dit = self._make_row(
            cat_sdm, 2, "SDM Dither:",
            "Quantizer dither mode (TPDF / Shaped TPDF recommended to eliminate idle tones).",
        )
        ctk.CTkOptionMenu(
            r_dit, values=list(SDM_DITHER_GUI_MAP.keys()), variable=app_ref.var_tc_sdm_dither,
            width=180, height=28, corner_radius=6,
            fg_color=BTN_SEC, button_color=BTN_SEC_HOVER, button_hover_color=ACCENT,
        ).pack(side="left")

        r_res = self._make_row(
            cat_sdm, 3, "Resampler Preset:",
            "Quality of FFmpeg SoXR + 8× polyphase FIR upsampling before DSD64 modulation.",
        )
        ctk.CTkOptionMenu(
            r_res, values=list(DSD_PRESET_GUI_MAP.keys()), variable=app_ref.var_tc_dsd_preset,
            width=180, height=28, corner_radius=6,
            fg_color=BTN_SEC, button_color=BTN_SEC_HOVER, button_hover_color=ACCENT,
        ).pack(side="left")

        # --- Category 2: Gain, Headroom & Loudness ---
        cat_gain = self._make_category(scroll, 1, "2. Gain, Headroom & Loudness")
        r_gain = self._make_row(
            cat_gain, 0, "Input Gain:",
            "Linear gain or attenuation applied before Sigma-Delta Modulation.\n"
            "Use -6 dB (SACD Ref) when transcoding hot 0 dBFS PCM/FLAC masters to prevent SDM saturation.",
        )
        ctk.CTkOptionMenu(
            r_gain, values=list(TC_GAIN_GUI_MAP.keys()), variable=app_ref.var_tc_gain,
            width=180, height=28, corner_radius=6,
            fg_color=BTN_SEC, button_color=BTN_SEC_HOVER, button_hover_color=ACCENT,
        ).pack(side="left")

        r_lim = self._make_row(
            cat_gain, 1, "Pre-SDM Limiter:",
            "Limits transient peaks at 352.8 kHz right before Sigma-Delta Modulation (Soft-Clip -0.5 dB, Limiter -1.0 dB, or SACD-Safe -3.0 dB).",
        )
        ctk.CTkOptionMenu(
            r_lim, values=list(PRE_SDM_LIMITER_GUI_MAP.keys()), variable=app_ref.var_tc_pre_sdm_limiter,
            width=180, height=28, corner_radius=6,
            fg_color=BTN_SEC, button_color=BTN_SEC_HOVER, button_hover_color=ACCENT,
        ).pack(side="left")

        r_lufs = self._make_row(
            cat_gain, 2, "Target LUFS:",
            "Normalizes each transcoded track to an EBU R128 integrated loudness target before modulation.",
        )
        ctk.CTkOptionMenu(
            r_lufs, values=list(TARGET_LUFS_GUI_MAP.keys()), variable=app_ref.var_tc_target_lufs,
            width=180, height=28, corner_radius=6,
            fg_color=BTN_SEC, button_color=BTN_SEC_HOVER, button_hover_color=ACCENT,
        ).pack(side="left")

        # --- Category 3: Signal Conditioning & CD Decoders ---
        cat_sig = self._make_category(scroll, 2, "3. Signal Conditioning & CD Decoders")
        r_chk = ctk.CTkFrame(cat_sig, fg_color="transparent")
        r_chk.grid(row=1, column=0, sticky="ew", padx=14, pady=(2, 8))
        chk_dc = ctk.CTkCheckBox(
            r_chk, text="DC Block", variable=app_ref.var_tc_dc_block,
            font=ctk.CTkFont(family="Segoe UI", size=12), text_color=TEXT_MAIN,
            fg_color=ACCENT, hover_color=ACCENT_HOVER,
        )
        chk_dc.pack(side="left", padx=(0, 16))
        attach_tooltip(chk_dc, "Applies a 4 Hz high-pass filter to remove DC offset and sub-sonic drift before DSD64 modulation.")

        chk_ph = ctk.CTkCheckBox(
            r_chk, text="Invert Phase (180°)", variable=app_ref.var_tc_phase_invert,
            font=ctk.CTkFont(family="Segoe UI", size=12), text_color=TEXT_MAIN,
            fg_color=ACCENT, hover_color=ACCENT_HOVER,
        )
        chk_ph.pack(side="left")
        attach_tooltip(chk_ph, "Inverts absolute waveform polarity by 180° during transcoding.")

        r_cmap = self._make_row(
            cat_sig, 1, "Channel Map:",
            "Remaps channel order during transcoding (Default Layout, Swap L/R, or ITU → SMPTE 5.1).",
        )
        ctk.CTkOptionMenu(
            r_cmap, values=list(CH_MAP_GUI_MAP.keys()), variable=app_ref.var_tc_ch_map,
            width=180, height=28, corner_radius=6,
            fg_color=BTN_SEC, button_color=BTN_SEC_HOVER, button_hover_color=ACCENT,
        ).pack(side="left")

        r_hdcd = self._make_row(
            cat_sig, 2, "HDCD Decode:",
            "Detects and decodes 20-bit HDCD peak-extend in 16-bit / 44.1 kHz Red Book PCM sources (never truncates >16-bit).",
        )
        ctk.CTkOptionMenu(
            r_hdcd, values=list(HDCD_MODE_GUI_MAP.keys()), variable=app_ref.var_tc_hdcd,
            width=180, height=28, corner_radius=6,
            fg_color=BTN_SEC, button_color=BTN_SEC_HOVER, button_hover_color=ACCENT,
        ).pack(side="left")

        r_de = self._make_row(
            cat_sig, 3, "IEC De-Emphasis:",
            "Applies IEC 60908 (50/15 µs) de-emphasis at 352.8 kHz for pre-emphasized CD masters.",
        )
        ctk.CTkOptionMenu(
            r_de, values=list(DEEMPH_MODE_GUI_MAP.keys()), variable=app_ref.var_tc_deemph,
            width=180, height=28, corner_radius=6,
            fg_color=BTN_SEC, button_color=BTN_SEC_HOVER, button_hover_color=ACCENT,
        ).pack(side="left")

        # --- Category 4: Red Book Audio CD (16-bit / 44.1 kHz) ---
        cat_cd = self._make_category(scroll, 3, "4. Red Book Audio CD (16-bit / 44.1 kHz)")
        r_cd_g = self._make_row(
            cat_cd, 0, "CD Gain Boost:",
            "SACD masters sit 6 dB quieter than standard 0 dBFS CD PCM. Choose +0 dB to +6 dB when exporting Red Book Audio CD WAVs.",
        )
        ctk.CTkOptionMenu(
            r_cd_g, values=list(CD_GAIN_GUI_MAP.keys()), variable=app_ref.var_tc_cd_gain,
            width=180, height=28, corner_radius=6,
            fg_color=BTN_SEC, button_color=BTN_SEC_HOVER, button_hover_color=ACCENT,
        ).pack(side="left")

        r_cd_d = self._make_row(
            cat_cd, 1, "CD Dither:",
            "Red Book 16-bit quantization dither:\n• TPDF: Flat triangular dither (zero harmonic distortion).\n• Noise-Shaped TPDF: Pushes quantization noise above 15 kHz.\n• None: Direct truncation/rounding.",
        )
        ctk.CTkOptionMenu(
            r_cd_d, values=list(CD_DITHER_GUI_MAP.keys()), variable=app_ref.var_tc_cd_dither,
            width=180, height=28, corner_radius=6,
            fg_color=BTN_SEC, button_color=BTN_SEC_HOVER, button_hover_color=ACCENT,
        ).pack(side="left")

        r_cd_cg = self._make_row(
            cat_cd, 2, "CD Clip Guard:",
            "True Peak clip protection during Red Book CD export:\n• Auto-Safe Gain (-0.1 dBTP): Uniform album scaling preserving dynamics.\n• Limiter / Soft-Clip: Prevents inter-sample clipping above -0.1 dBFS.",
        )
        ctk.CTkOptionMenu(
            r_cd_cg, values=list(CD_CLIP_GUARD_GUI_MAP.keys()), variable=app_ref.var_tc_cd_clip_guard,
            width=210, height=28, corner_radius=6,
            fg_color=BTN_SEC, button_color=BTN_SEC_HOVER, button_hover_color=ACCENT,
        ).pack(side="left")

        # Bottom bar
        foot = ctk.CTkFrame(root, fg_color="transparent")
        foot.grid(row=2, column=0, sticky="ew", pady=(10, 0))
        foot.columnconfigure(0, weight=1)
        ctk.CTkLabel(
            foot, text="Active summary updates automatically in DSD Transcoder.",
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
        self.app_ref.var_tc_fmt.set("DSF (.dsf)")
        self.app_ref.var_tc_sdm_order.set("7th-Order CRFB")
        self.app_ref.var_tc_sdm_dither.set("TPDF")
        self.app_ref.var_tc_dsd_preset.set("Archival (Max)")
        self.app_ref.var_tc_gain.set("0 dB")
        self.app_ref.var_tc_pre_sdm_limiter.set("Off")
        self.app_ref.var_tc_target_lufs.set("Off")
        self.app_ref.var_tc_dc_block.set(False)
        self.app_ref.var_tc_phase_invert.set(False)
        self.app_ref.var_tc_ch_map.set("Default Layout")
        self.app_ref.var_tc_hdcd.set("Off")
        self.app_ref.var_tc_deemph.set("Off")
        self.app_ref.var_tc_cd_gain.set("+6 dB (SACD Ref)")
        self.app_ref.var_tc_cd_dither.set("TPDF")
        self.app_ref.var_tc_cd_clip_guard.set("Auto-Safe Gain (-0.1 dBTP)")

    def _on_close(self):
        try:
            self.app_ref._update_tc_dsp_pill()
        except Exception:
            pass
        self.destroy()
