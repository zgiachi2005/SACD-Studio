"""Categorized Mastering & DSP Settings modal dialog with hover tooltips for Create SACD ISO."""

import tkinter as tk
import customtkinter as ctk

from sacd_studio.ui.theme import (
    ACCENT,
    ACCENT_HOVER,
    ACCENT_SOFT,
    ALBUM_GAIN_GUI_MAP,
    BADGE_FG,
    BG_APP,
    BG_CARD,
    BG_INPUT,
    BORDER,
    BTN_SEC,
    BTN_SEC_HOVER,
    CH_MAP_GUI_MAP,
    DEEMPH_MODE_GUI_MAP,
    DSD_PRESET_GUI_MAP,
    HDCD_MODE_GUI_MAP,
    LUFS_MODE_GUI_MAP,
    PRE_SDM_LIMITER_GUI_MAP,
    SDM_DITHER_GUI_MAP,
    SDM_ORDER_GUI_MAP,
    TARGET_LUFS_GUI_MAP,
    TEXT_DIM,
    TEXT_MAIN,
    TEXT_MUTED,
)


class _HoverTooltip:
    """Lightweight dark-studio hover tooltip for settings widgets."""

    def __init__(self, widget, text: str, delay_ms: int = 220):
        self.widget = widget
        self.text = text
        self.delay_ms = delay_ms
        self._after_id = None
        self._tip_win = None
        try:
            widget.bind("<Enter>", self._schedule, add="+")
            widget.bind("<Leave>", self._hide, add="+")
            widget.bind("<ButtonPress>", self._hide, add="+")
            widget.bind("<Destroy>", self._hide, add="+")
        except NotImplementedError:
            pass

    def set_text(self, text: str):
        self.text = text

    def _schedule(self, _evt=None):
        self._cancel()
        self._after_id = self.widget.after(self.delay_ms, self._show)

    def _cancel(self):
        if self._after_id is not None:
            try:
                self.widget.after_cancel(self._after_id)
            except Exception:
                pass
            self._after_id = None

    def _show(self):
        if self._tip_win is not None or not self.widget.winfo_exists():
            return
        try:
            x = self.widget.winfo_rootx() + 14
            y = self.widget.winfo_rooty() + self.widget.winfo_height() + 6
        except Exception:
            return
        win = tk.Toplevel(self.widget)
        win.wm_overrideredirect(True)
        win.wm_geometry(f"+{x}+{y}")
        try:
            win.attributes("-topmost", True)
        except Exception:
            pass
        frame = tk.Frame(win, bg="#1E293B", highlightbackground="#38BDF8", highlightthickness=1, bd=0)
        frame.pack()
        lbl = tk.Label(
            frame,
            text=self.text,
            justify="left",
            wraplength=520,
            bg="#1E293B",
            fg="#F1F5F9",
            font=("Segoe UI", 15),
            padx=16,
            pady=12,
        )
        lbl.pack()
        self._tip_win = win

    def _hide(self, _evt=None):
        self._cancel()
        if self._tip_win is not None:
            try:
                self._tip_win.destroy()
            except Exception:
                pass
            self._tip_win = None


def attach_tooltip(widgets, text: str):
    """Attach a hover tooltip to one or more widgets."""
    if not isinstance(widgets, (list, tuple)):
        widgets = [widgets]
    return [_HoverTooltip(w, text) for w in widgets]


class AuthoringDspDialog(ctk.CTkToplevel):
    """Categorized Mastering & DSP Settings window for Create SACD ISO."""

    def __init__(self, parent, app_ref):
        super().__init__(parent)
        self.app_ref = app_ref
        self.title("Authoring Mastering & DSP Settings")
        self.geometry("680x640")
        self.minsize(620, 560)
        self.configure(fg_color=BG_APP)
        self.transient(parent)
        self.grab_set()

        root = ctk.CTkFrame(self, fg_color="transparent")
        root.pack(fill="both", expand=True, padx=18, pady=16)
        root.columnconfigure(0, weight=1)
        root.rowconfigure(1, weight=1)

        # Header
        hdr = ctk.CTkFrame(root, fg_color="transparent")
        hdr.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        hdr.columnconfigure(0, weight=1)
        ctk.CTkLabel(
            hdr,
            text="Authoring Mastering & DSP Settings",
            font=ctk.CTkFont(family="Segoe UI", size=18, weight="bold"),
            text_color=TEXT_MAIN,
        ).grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(
            hdr,
            text="Hover over any setting to see what it does. Changes apply immediately to the current project.",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_MUTED,
        ).grid(row=1, column=0, sticky="w", pady=(2, 0))

        # Scrollable Categories Container
        scroll = ctk.CTkScrollableFrame(root, fg_color="transparent")
        scroll.grid(row=1, column=0, sticky="nsew")
        scroll.columnconfigure(0, weight=1)

        # --- Category 1: Gain & Loudness ---
        cat_gain = self._make_category(scroll, 0, "1. Gain, Headroom & Loudness")
        r_ag = self._make_row(
            cat_gain,
            0,
            "Album Gain:",
            "Uniformly adjusts PCM input level before Sigma-Delta Modulation.\n"
            "• -6 dB (PCM SACD Ref): Scarlet Book standard so 0 dBFS PCM maps to 0 dB SACD (50% modulation) without clipping, leaving DSD64 files untouched.\n"
            "• Auto (Peak-Safe): Scans album peaks and attenuates uniformly only if needed so peaks stay ≤ -6.5 dBFS.",
        )
        ctk.CTkOptionMenu(
            r_ag,
            values=list(ALBUM_GAIN_GUI_MAP.keys()),
            variable=app_ref.var_album_gain,
            width=180,
            height=28,
            corner_radius=6,
            fg_color=BTN_SEC,
            button_color=BTN_SEC_HOVER,
            button_hover_color=ACCENT,
        ).pack(side="left")

        r_lufs = self._make_row(
            cat_gain,
            1,
            "Target LUFS:",
            "Normalizes integrated loudness (EBU R128) before DSD modulation.\n"
            "• Album LUFS: Measures the whole album and applies one uniform gain shift, preserving track-to-track dynamics.\n"
            "• Track LUFS: Normalizes each track individually to the selected target.",
        )
        ctk.CTkOptionMenu(
            r_lufs,
            values=list(TARGET_LUFS_GUI_MAP.keys()),
            variable=app_ref.var_target_lufs,
            width=142,
            height=28,
            corner_radius=6,
            fg_color=BTN_SEC,
            button_color=BTN_SEC_HOVER,
            button_hover_color=ACCENT,
        ).pack(side="left", padx=(0, 8))
        ctk.CTkOptionMenu(
            r_lufs,
            values=list(LUFS_MODE_GUI_MAP.keys()),
            variable=app_ref.var_lufs_mode,
            width=116,
            height=28,
            corner_radius=6,
            fg_color=BTN_SEC,
            button_color=BTN_SEC_HOVER,
            button_hover_color=ACCENT,
        ).pack(side="left")

        r_lim = self._make_row(
            cat_gain,
            2,
            "Pre-SDM Limiter:",
            "Controls transient peaks at 352.8 kHz right before Sigma-Delta Modulation.\n"
            "• Soft-Clip (-0.5 dB): Smooth tanh saturation above knee.\n"
            "• Limiter (-1.0 dB): Multichannel-linked lookahead limiter.\n"
            "• SACD-Safe (-3.0 dB): Extra headroom for hot masters.",
        )
        ctk.CTkOptionMenu(
            r_lim,
            values=list(PRE_SDM_LIMITER_GUI_MAP.keys()),
            variable=app_ref.var_pre_sdm_limiter,
            width=180,
            height=28,
            corner_radius=6,
            fg_color=BTN_SEC,
            button_color=BTN_SEC_HOVER,
            button_hover_color=ACCENT,
        ).pack(side="left")

        # --- Category 2: Sigma-Delta Modulator & Resampling ---
        cat_sdm = self._make_category(scroll, 1, "2. Sigma-Delta Modulator & Resampling")
        r_ord = self._make_row(
            cat_sdm,
            0,
            "SDM Order:",
            "Noise-shaping modulator topology for PCM / DSD128+ → DSD64:\n"
            "• 5th-Order CRFB / Gentle: Classic, highly stable SACD curves.\n"
            "• 7th-Order CRFB / 8th-Order CLANS: Deeper in-band SNR (130+ dB) with steeper ultrasonic noise shaping.\n"
            "• Custom JSON...: Load your own CRFB coefficients.",
        )
        ctk.CTkOptionMenu(
            r_ord,
            values=list(SDM_ORDER_GUI_MAP.keys()),
            variable=app_ref.var_sdm_order,
            command=app_ref._on_sdm_order_change,
            width=180,
            height=28,
            corner_radius=6,
            fg_color=BTN_SEC,
            button_color=BTN_SEC_HOVER,
            button_hover_color=ACCENT,
        ).pack(side="left")

        r_dit = self._make_row(
            cat_sdm,
            1,
            "SDM Dither:",
            "Dither applied inside the 1-bit quantizer to eliminate idle tones:\n"
            "• TPDF / Shaped TPDF: Recommended for zero harmonic idle tones.\n"
            "• RPDF / None: Rectangular dither or undithered quantization.",
        )
        ctk.CTkOptionMenu(
            r_dit,
            values=list(SDM_DITHER_GUI_MAP.keys()),
            variable=app_ref.var_sdm_dither,
            width=180,
            height=28,
            corner_radius=6,
            fg_color=BTN_SEC,
            button_color=BTN_SEC_HOVER,
            button_hover_color=ACCENT,
        ).pack(side="left")

        r_res = self._make_row(
            cat_sdm,
            2,
            "Resampler Preset:",
            "Quality of the FFmpeg SoXR + 8× polyphase FIR upsampling stage (→ 352.8 kHz → 2.8224 MHz):\n"
            "• Balanced (SoXR): High precision, fast.\n"
            "• Archival (Max): Maximum stopband attenuation & tap length.\n"
            "• Fast: Quickest draft builds.",
        )
        ctk.CTkOptionMenu(
            r_res,
            values=list(DSD_PRESET_GUI_MAP.keys()),
            variable=app_ref.var_dsd_preset,
            width=180,
            height=28,
            corner_radius=6,
            fg_color=BTN_SEC,
            button_color=BTN_SEC_HOVER,
            button_hover_color=ACCENT,
        ).pack(side="left")

        # --- Category 3: Channel & Signal Conditioning ---
        cat_sig = self._make_category(scroll, 2, "3. Channel & Signal Conditioning")
        r_chk = ctk.CTkFrame(cat_sig, fg_color="transparent")
        r_chk.grid(row=1, column=0, sticky="ew", padx=14, pady=(2, 8))

        chk_dm = ctk.CTkCheckBox(
            r_chk,
            text="Auto BS.775 2.0",
            variable=app_ref.var_auto_downmix,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color=TEXT_MAIN,
            fg_color=ACCENT,
            hover_color=ACCENT_HOVER,
        )
        chk_dm.pack(side="left", padx=(0, 16))
        attach_tooltip(
            chk_dm,
            "Automatically generates a Stereo 2.0 SACD area from Multichannel (4.0/5.0/5.1) tracks using ITU-R BS.775 downmix coefficients.",
        )

        chk_dc = ctk.CTkCheckBox(
            r_chk,
            text="DC Block",
            variable=app_ref.var_dc_block,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color=TEXT_MAIN,
            fg_color=ACCENT,
            hover_color=ACCENT_HOVER,
        )
        chk_dc.pack(side="left", padx=(0, 16))
        attach_tooltip(
            chk_dc,
            "Applies a 4 Hz 1st-order high-pass filter to remove DC offset and sub-sonic drift before Sigma-Delta Modulation.",
        )

        chk_ph = ctk.CTkCheckBox(
            r_chk,
            text="Invert Ø (180°)",
            variable=app_ref.var_phase_invert,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color=TEXT_MAIN,
            fg_color=ACCENT,
            hover_color=ACCENT_HOVER,
        )
        chk_ph.pack(side="left")
        attach_tooltip(
            chk_ph,
            "Inverts absolute waveform polarity by 180° on PCM conversion to correct phase-inverted masters.",
        )

        r_cmap = self._make_row(
            cat_sig,
            2,
            "Channel Map:",
            "Remaps channel order during authoring:\n"
            "• Default Layout: Keeps source channel order.\n"
            "• Swap L/R: Swaps Left and Right channels.\n"
            "• ITU → SMPTE (5.1): Reorders 5.1 surround channels from ITU to SMPTE/Film layout.",
        )
        ctk.CTkOptionMenu(
            r_cmap,
            values=list(CH_MAP_GUI_MAP.keys()),
            variable=app_ref.var_ch_map,
            width=180,
            height=28,
            corner_radius=6,
            fg_color=BTN_SEC,
            button_color=BTN_SEC_HOVER,
            button_hover_color=ACCENT,
        ).pack(side="left")

        # --- Category 4: CD / Mastering Decoders ---
        cat_dec = self._make_category(scroll, 3, "4. CD & Mastering Decoders")
        r_hdcd = self._make_row(
            cat_dec,
            0,
            "HDCD Decode:",
            "Detects and decodes 20-bit HDCD peak-extend / low-level gain in 16-bit / 44.1 kHz Red Book PCM sources.\n"
            "Never alters or truncates >16-bit or non-44.1 kHz hi-res masters.",
        )
        ctk.CTkOptionMenu(
            r_hdcd,
            values=list(HDCD_MODE_GUI_MAP.keys()),
            variable=app_ref.var_hdcd_mode,
            width=180,
            height=28,
            corner_radius=6,
            fg_color=BTN_SEC,
            button_color=BTN_SEC_HOVER,
            button_hover_color=ACCENT,
        ).pack(side="left")

        r_de = self._make_row(
            cat_dec,
            1,
            "IEC De-Emphasis:",
            "Applies the exact IEC 60908 (50/15 µs) bilinear de-emphasis curve at 352.8 kHz for pre-emphasized CD masters.\n"
            "• Auto (CUE/Tag): Enables automatically when CUE FLAGS PRE or pre-emphasis tags are detected.",
        )
        ctk.CTkOptionMenu(
            r_de,
            values=list(DEEMPH_MODE_GUI_MAP.keys()),
            variable=app_ref.var_deemph_mode,
            width=180,
            height=28,
            corner_radius=6,
            fg_color=BTN_SEC,
            button_color=BTN_SEC_HOVER,
            button_hover_color=ACCENT,
        ).pack(side="left")

        # Bottom Action Bar
        foot = ctk.CTkFrame(root, fg_color="transparent")
        foot.grid(row=2, column=0, sticky="ew", pady=(10, 0))
        foot.columnconfigure(0, weight=1)

        ctk.CTkLabel(
            foot,
            text="Active summary updates automatically in Output & Authoring.",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_DIM,
        ).grid(row=0, column=0, sticky="w")

        ctk.CTkButton(
            foot,
            text="Reset Defaults",
            width=116,
            height=32,
            corner_radius=8,
            fg_color=BTN_SEC,
            hover_color=BTN_SEC_HOVER,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self._reset_defaults,
        ).grid(row=0, column=1, padx=(0, 8))

        ctk.CTkButton(
            foot,
            text="Done",
            width=96,
            height=32,
            corner_radius=8,
            fg_color=ACCENT,
            hover_color=ACCENT_HOVER,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            command=self._on_close,
        ).grid(row=0, column=2)

        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _make_category(self, parent, grid_row: int, title: str) -> ctk.CTkFrame:
        card = ctk.CTkFrame(parent, fg_color=BG_CARD, border_color=BORDER, border_width=1, corner_radius=10)
        card.grid(row=grid_row, column=0, sticky="ew", pady=(0, 10))
        card.columnconfigure(0, weight=1)
        ctk.CTkLabel(
            card,
            text=title,
            font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            text_color=BADGE_FG,
            anchor="w",
        ).grid(row=0, column=0, sticky="w", padx=14, pady=(10, 6))
        return card

    def _make_row(self, card: ctk.CTkFrame, offset: int, label_text: str, tooltip_text: str) -> ctk.CTkFrame:
        row = ctk.CTkFrame(card, fg_color="transparent")
        row.grid(row=offset + 1, column=0, sticky="ew", padx=14, pady=(2, 8))
        lbl = ctk.CTkLabel(
            row,
            text=label_text,
            width=132,
            anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color=TEXT_MUTED,
        )
        lbl.pack(side="left", padx=(0, 8))
        ctrl_wrap = ctk.CTkFrame(row, fg_color="transparent")
        ctrl_wrap.pack(side="left", fill="x", expand=True)
        attach_tooltip([row, lbl], tooltip_text)
        return ctrl_wrap

    def _reset_defaults(self):
        self.app_ref.var_album_gain.set("-6 dB (PCM SACD Ref)")
        self.app_ref.var_target_lufs.set("Off")
        self.app_ref.var_lufs_mode.set("Album LUFS")
        self.app_ref.var_pre_sdm_limiter.set("Off")
        self.app_ref.var_sdm_order.set("5th-Order CRFB")
        self.app_ref.var_sdm_dither.set("TPDF")
        self.app_ref.var_dsd_preset.set("Balanced (SoXR)")
        self.app_ref.var_auto_downmix.set(False)
        self.app_ref.var_dc_block.set(False)
        self.app_ref.var_phase_invert.set(False)
        self.app_ref.var_ch_map.set("Default Layout")
        self.app_ref.var_hdcd_mode.set("Off")
        self.app_ref.var_deemph_mode.set("Off")

    def _on_close(self):
        try:
            self.app_ref._update_dsp_pill()
        except Exception:
            pass
        self.destroy()
