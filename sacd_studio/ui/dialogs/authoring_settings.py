"""Tabbed Authoring & DSP Settings modal dialog with Cancel/Apply/Reset staging for Create SACD ISO."""

import os
import tkinter as tk
from tkinter import filedialog, messagebox

import customtkinter as ctk

from sacd_studio.core.dsd_reader import load_sdm_profile
from sacd_studio.services.tools_manager import save_settings
from sacd_studio.ui.dialogs.authoring_dsp import attach_tooltip
from sacd_studio.ui.theme import (
    ACCENT,
    ACCENT_HOVER,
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


class AuthoringSettingsDialog(ctk.CTkToplevel):
    """Tabbed Authoring & Mastering DSP Settings dialog with Apply/Cancel staging."""

    def __init__(self, parent, app_ref):
        super().__init__(parent)
        self.app_ref = app_ref
        self.applied = False
        self.title("Authoring & DSP Settings")
        self.geometry("700x600")
        self.minsize(640, 540)
        self.configure(fg_color=BG_APP)
        self.transient(parent)
        self.grab_set()

        # Local staging variables so Cancel discards edits cleanly
        self._v_sdm_order = tk.StringVar(value=app_ref.var_sdm_order.get())
        self._v_sdm_dither = tk.StringVar(value=app_ref.var_sdm_dither.get())
        self._v_dsd_preset = tk.StringVar(value=app_ref.var_dsd_preset.get())
        self._v_album_gain = tk.StringVar(value=app_ref.var_album_gain.get())
        self._v_pre_sdm_limiter = tk.StringVar(value=app_ref.var_pre_sdm_limiter.get())
        self._v_deemph_mode = tk.StringVar(value=app_ref.var_deemph_mode.get())
        self._v_target_lufs = tk.StringVar(value=app_ref.var_target_lufs.get())
        self._v_lufs_mode = tk.StringVar(value=app_ref.var_lufs_mode.get())
        self._v_auto_downmix = tk.BooleanVar(value=bool(app_ref.var_auto_downmix.get()))
        self._v_dc_block = tk.BooleanVar(value=bool(app_ref.var_dc_block.get()))
        self._v_phase_invert = tk.BooleanVar(value=bool(app_ref.var_phase_invert.get()))
        self._v_hdcd_mode = tk.StringVar(value=app_ref.var_hdcd_mode.get())
        self._v_ch_map = tk.StringVar(value=app_ref.var_ch_map.get())
        self._v_use_dst = tk.BooleanVar(value=bool(app_ref.var_use_dst.get()))
        self._v_gapless = tk.BooleanVar(value=bool(app_ref.var_gapless.get()))
        self._v_crossfade = tk.StringVar(value=str(app_ref.var_crossfade.get()))

        self._staged_custom_profile = getattr(app_ref, "custom_sdm_profile", None)
        self._staged_custom_path = (
            app_ref.var_custom_sdm_path.get()
            if hasattr(app_ref, "var_custom_sdm_path")
            else ""
        )

        root = ctk.CTkFrame(self, fg_color="transparent")
        root.pack(fill="both", expand=True, padx=18, pady=16)
        root.columnconfigure(0, weight=1)
        root.rowconfigure(1, weight=1)

        # Header
        hdr = ctk.CTkFrame(root, fg_color="transparent")
        hdr.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        hdr.columnconfigure(0, weight=1)
        ctk.CTkLabel(
            hdr,
            text="Authoring & DSP Settings",
            font=ctk.CTkFont(family="Segoe UI", size=18, weight="bold"),
            text_color=TEXT_MAIN,
        ).grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(
            hdr,
            text="Hover over any setting for details. Click Apply to update the active DSP chain summary.",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_MUTED,
        ).grid(row=1, column=0, sticky="w", pady=(2, 0))

        # 3-tab settings container
        self.tabview = ctk.CTkTabview(
            root,
            fg_color=BG_CARD,
            border_color=BORDER,
            border_width=1,
            corner_radius=12,
            segmented_button_fg_color=BG_INPUT,
            segmented_button_selected_color=ACCENT,
            segmented_button_selected_hover_color=ACCENT_HOVER,
            segmented_button_unselected_color=BG_INPUT,
            segmented_button_unselected_hover_color=BTN_SEC,
            text_color=TEXT_MAIN,
        )
        self.tabview.grid(row=1, column=0, sticky="nsew")

        tab_sdm = self.tabview.add("Sigma-Delta & Resampling")
        tab_lufs = self.tabview.add("Loudness & Multichannel")
        tab_disc = self.tabview.add("Disc & Authoring")

        for tb in (tab_sdm, tab_lufs, tab_disc):
            tb.columnconfigure(0, weight=1)

        # --- Tab 1: Sigma-Delta & Resampling ---
        card_sdm = self._make_card(tab_sdm, 0, "1-Bit Modulation, Resampling & Pre-SDM Conditioning")
        r_ord = self._make_row(
            card_sdm, 0, "SDM Order:",
            "Noise-shaping modulator topology for PCM / DSD128+ -> DSD64:\n"
            "- 5th-Order CRFB / Gentle: Classic, highly stable SACD curves.\n"
            "- 7th-Order CRFB / 8th-Order CLANS: Deeper in-band SNR (130+ dB) with steeper ultrasonic noise shaping.\n"
            "- Custom JSON...: Load your own CRFB coefficients.",
        )
        ctk.CTkOptionMenu(
            r_ord,
            values=list(SDM_ORDER_GUI_MAP.keys()),
            variable=self._v_sdm_order,
            command=self._on_staged_sdm_change,
            width=210,
            height=30,
            corner_radius=6,
            fg_color=BTN_SEC,
            button_color=BTN_SEC_HOVER,
            button_hover_color=ACCENT,
        ).pack(side="left")

        self.lbl_custom_sdm = ctk.CTkLabel(
            r_ord,
            text=self._custom_sdm_label(),
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=BADGE_FG,
            anchor="w",
        )
        self.lbl_custom_sdm.pack(side="left", padx=(10, 0))

        r_dit = self._make_row(
            card_sdm, 1, "SDM Dither:",
            "Dither applied inside the 1-bit quantizer to eliminate idle tones:\n"
            "- TPDF / Shaped TPDF: Recommended for zero harmonic idle tones.\n"
            "- RPDF / None: Rectangular dither or undithered quantization.",
        )
        ctk.CTkOptionMenu(
            r_dit,
            values=list(SDM_DITHER_GUI_MAP.keys()),
            variable=self._v_sdm_dither,
            width=210,
            height=30,
            corner_radius=6,
            fg_color=BTN_SEC,
            button_color=BTN_SEC_HOVER,
            button_hover_color=ACCENT,
        ).pack(side="left")

        r_res = self._make_row(
            card_sdm, 2, "SoXR / Resampler:",
            "Quality of the FFmpeg SoXR + 8x polyphase FIR upsampling stage (-> 352.8 kHz -> 2.8224 MHz):\n"
            "- Balanced (SoXR): High precision, fast.\n"
            "- Archival (Max): Maximum stopband attenuation & tap length.\n"
            "- Fast: Quickest draft builds.",
        )
        ctk.CTkOptionMenu(
            r_res,
            values=list(DSD_PRESET_GUI_MAP.keys()),
            variable=self._v_dsd_preset,
            width=210,
            height=30,
            corner_radius=6,
            fg_color=BTN_SEC,
            button_color=BTN_SEC_HOVER,
            button_hover_color=ACCENT,
        ).pack(side="left")

        r_ag = self._make_row(
            card_sdm, 3, "Album Gain:",
            "Uniformly adjusts PCM input level before Sigma-Delta Modulation.\n"
            "- -6 dB (PCM SACD Ref): Scarlet Book standard so 0 dBFS PCM maps to 0 dB SACD (50% modulation) without clipping, leaving DSD64 untouched.\n"
            "- Auto (Peak-Safe): Scans album peaks and attenuates uniformly only if needed so peaks stay <= -6.5 dBFS.",
        )
        ctk.CTkOptionMenu(
            r_ag,
            values=list(ALBUM_GAIN_GUI_MAP.keys()),
            variable=self._v_album_gain,
            width=210,
            height=30,
            corner_radius=6,
            fg_color=BTN_SEC,
            button_color=BTN_SEC_HOVER,
            button_hover_color=ACCENT,
        ).pack(side="left")

        r_lim = self._make_row(
            card_sdm, 4, "Pre-SDM Limiter:",
            "Controls transient peaks at 352.8 kHz right before Sigma-Delta Modulation.\n"
            "- Soft-Clip (-0.5 dB): Smooth tanh saturation above knee.\n"
            "- Limiter (-1.0 dB): Multichannel-linked lookahead limiter.\n"
            "- SACD-Safe (-3.0 dB): Extra headroom for hot masters.",
        )
        ctk.CTkOptionMenu(
            r_lim,
            values=list(PRE_SDM_LIMITER_GUI_MAP.keys()),
            variable=self._v_pre_sdm_limiter,
            width=210,
            height=30,
            corner_radius=6,
            fg_color=BTN_SEC,
            button_color=BTN_SEC_HOVER,
            button_hover_color=ACCENT,
        ).pack(side="left")

        r_de = self._make_row(
            card_sdm, 5, "IEC De-Emphasis:",
            "Applies the exact IEC 60908 (50/15 us) bilinear de-emphasis curve at 352.8 kHz for pre-emphasized CD masters.\n"
            "- Auto (CUE/Tag): Enables automatically when CUE FLAGS PRE or pre-emphasis tags are detected.",
        )
        ctk.CTkOptionMenu(
            r_de,
            values=list(DEEMPH_MODE_GUI_MAP.keys()),
            variable=self._v_deemph_mode,
            width=210,
            height=30,
            corner_radius=6,
            fg_color=BTN_SEC,
            button_color=BTN_SEC_HOVER,
            button_hover_color=ACCENT,
        ).pack(side="left")

        # --- Tab 2: Loudness & Multichannel ---
        card_lufs = self._make_card(tab_lufs, 0, "EBU R128 Normalization, Downmix & Conditioning")
        r_lufs = self._make_row(
            card_lufs, 0, "Target LUFS:",
            "Normalizes integrated loudness (EBU R128) before DSD modulation.\n"
            "- Album LUFS: Measures the whole album and applies one uniform gain shift, preserving track-to-track dynamics.\n"
            "- Track LUFS: Normalizes each track individually to the selected target.",
        )
        ctk.CTkOptionMenu(
            r_lufs,
            values=list(TARGET_LUFS_GUI_MAP.keys()),
            variable=self._v_target_lufs,
            width=164,
            height=30,
            corner_radius=6,
            fg_color=BTN_SEC,
            button_color=BTN_SEC_HOVER,
            button_hover_color=ACCENT,
        ).pack(side="left", padx=(0, 8))
        ctk.CTkOptionMenu(
            r_lufs,
            values=list(LUFS_MODE_GUI_MAP.keys()),
            variable=self._v_lufs_mode,
            width=124,
            height=30,
            corner_radius=6,
            fg_color=BTN_SEC,
            button_color=BTN_SEC_HOVER,
            button_hover_color=ACCENT,
        ).pack(side="left")

        chk_frame = ctk.CTkFrame(card_lufs, fg_color="transparent")
        chk_frame.grid(row=2, column=0, sticky="ew", padx=16, pady=(6, 10))
        chk_dm = ctk.CTkCheckBox(
            chk_frame,
            text="Auto BS.775 2.0 Downmix",
            variable=self._v_auto_downmix,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color=TEXT_MAIN,
            fg_color=ACCENT,
            hover_color=ACCENT_HOVER,
        )
        chk_dm.pack(side="left", padx=(0, 18))
        attach_tooltip(
            chk_dm,
            "Automatically generates a Stereo 2.0 SACD area from Multichannel (4.0/5.0/5.1) tracks using ITU-R BS.775 downmix coefficients.",
        )

        chk_dc = ctk.CTkCheckBox(
            chk_frame,
            text="DC Block",
            variable=self._v_dc_block,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color=TEXT_MAIN,
            fg_color=ACCENT,
            hover_color=ACCENT_HOVER,
        )
        chk_dc.pack(side="left", padx=(0, 18))
        attach_tooltip(
            chk_dc,
            "Applies a 4 Hz 1st-order high-pass filter to remove DC offset and sub-sonic drift before Sigma-Delta Modulation.",
        )

        chk_ph = ctk.CTkCheckBox(
            chk_frame,
            text="Invert Phase (Ø)",
            variable=self._v_phase_invert,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color=TEXT_MAIN,
            fg_color=ACCENT,
            hover_color=ACCENT_HOVER,
        )
        chk_ph.pack(side="left")
        attach_tooltip(
            chk_ph,
            "Inverts absolute waveform polarity by 180 degrees on PCM conversion to correct phase-inverted masters.",
        )

        r_hdcd = self._make_row(
            card_lufs, 2, "HDCD Decode:",
            "Detects and decodes 20-bit HDCD peak-extend / low-level gain in 16-bit / 44.1 kHz Red Book PCM sources.\n"
            "Never alters or truncates >16-bit or non-44.1 kHz hi-res masters.",
        )
        ctk.CTkOptionMenu(
            r_hdcd,
            values=list(HDCD_MODE_GUI_MAP.keys()),
            variable=self._v_hdcd_mode,
            width=210,
            height=30,
            corner_radius=6,
            fg_color=BTN_SEC,
            button_color=BTN_SEC_HOVER,
            button_hover_color=ACCENT,
        ).pack(side="left")

        r_cmap = self._make_row(
            card_lufs, 3, "Channel Layout:",
            "Remaps channel order during authoring:\n"
            "- Default Layout: Keeps source channel order.\n"
            "- Swap L/R: Swaps Left and Right channels.\n"
            "- ITU -> SMPTE (5.1): Reorders 5.1 surround channels from ITU to SMPTE/Film layout.",
        )
        ctk.CTkOptionMenu(
            r_cmap,
            values=list(CH_MAP_GUI_MAP.keys()),
            variable=self._v_ch_map,
            width=210,
            height=30,
            corner_radius=6,
            fg_color=BTN_SEC,
            button_color=BTN_SEC_HOVER,
            button_hover_color=ACCENT,
        ).pack(side="left")

        # --- Tab 3: Disc & Authoring ---
        card_disc = self._make_card(tab_disc, 0, "Scarlet Book Compression & Track Transitions")
        r_dst = self._make_row(
            card_disc, 0, "DST Lossless:",
            "Compresses audio sectors losslessly with MPEG-4 DST via cladst (~45-55% smaller SACD ISO).\n"
            "Required for long dual-area (Stereo + 5.1) albums that exceed 4.7 GB DVD-R capacity.",
        )
        ctk.CTkSwitch(
            r_dst,
            text="Enable DST Lossless Compression",
            variable=self._v_use_dst,
            progress_color=ACCENT,
            button_color=TEXT_MAIN,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color=TEXT_MAIN,
        ).pack(side="left")

        r_gap = self._make_row(
            card_disc, 1, "Gapless:",
            "Maintains continuous Sigma-Delta Modulator state and sub-frame byte alignment across consecutive tracks\n"
            "so live concerts and concept albums play seamlessly with zero pops or gaps.",
        )
        ctk.CTkSwitch(
            r_gap,
            text="Enable Gapless Authoring",
            variable=self._v_gapless,
            progress_color=ACCENT,
            button_color=TEXT_MAIN,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color=TEXT_MAIN,
        ).pack(side="left")

        r_xf = self._make_row(
            card_disc, 2, "Crossfade (s):",
            "Applies an equal-power cosine/sine crossfade (in seconds) between consecutive PCM tracks\n"
            "when no INDEX 00 pre-gap is present. Set 0.0 to disable crossfading.",
        )
        ctk.CTkEntry(
            r_xf,
            textvariable=self._v_crossfade,
            width=100,
            height=30,
            corner_radius=8,
            fg_color=BG_INPUT,
            border_color=BORDER,
            text_color=TEXT_MAIN,
        ).pack(side="left")
        ctk.CTkLabel(
            r_xf,
            text="seconds (e.g. 0.0, 1.5, 3.0)",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_DIM,
        ).pack(side="left", padx=(10, 0))

        # Bottom Action Bar
        foot = ctk.CTkFrame(root, fg_color="transparent")
        foot.grid(row=2, column=0, sticky="ew", pady=(12, 0))
        foot.columnconfigure(0, weight=1)

        ctk.CTkButton(
            foot,
            text="Reset to Defaults",
            width=132,
            height=34,
            corner_radius=8,
            fg_color=BTN_SEC,
            hover_color=BTN_SEC_HOVER,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self._reset_defaults,
        ).grid(row=0, column=0, sticky="w")

        ctk.CTkButton(
            foot,
            text="Cancel",
            width=96,
            height=34,
            corner_radius=8,
            fg_color=BTN_SEC,
            hover_color=BTN_SEC_HOVER,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self._on_cancel,
        ).grid(row=0, column=1, padx=(0, 8))

        ctk.CTkButton(
            foot,
            text="Apply",
            width=106,
            height=34,
            corner_radius=8,
            fg_color=ACCENT,
            hover_color=ACCENT_HOVER,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            command=self._on_apply,
        ).grid(row=0, column=2)

        self.bind("<Escape>", lambda _e: self._on_cancel())
        self.protocol("WM_DELETE_WINDOW", self._on_cancel)

    def _custom_sdm_label(self) -> str:
        if self._v_sdm_order.get() == "Custom JSON..." and self._staged_custom_profile:
            p = self._staged_custom_profile
            return f"Loaded: {p.get('name', 'Custom')} ({p.get('order', '?')}th)"
        return ""

    def _on_staged_sdm_change(self, val: str):
        if val == "Custom JSON...":
            path = filedialog.askopenfilename(
                title="Load Custom SDM JSON Profile",
                filetypes=[("SDM JSON Profile (*.json)", "*.json"), ("All Files", "*.*")],
                parent=self,
            )
            if path and os.path.isfile(path):
                try:
                    prof = load_sdm_profile(path)
                    self._staged_custom_profile = prof
                    self._staged_custom_path = path
                except Exception as exc:
                    messagebox.showerror("Invalid SDM Profile", str(exc), parent=self)
                    self._v_sdm_order.set("5th-Order CRFB")
            elif self._staged_custom_profile is None:
                self._v_sdm_order.set("5th-Order CRFB")
        self.lbl_custom_sdm.configure(text=self._custom_sdm_label())

    def _make_card(self, parent, grid_row: int, title: str) -> ctk.CTkFrame:
        card = ctk.CTkFrame(parent, fg_color=BG_INPUT, border_color=BORDER, border_width=1, corner_radius=10)
        card.grid(row=grid_row, column=0, sticky="ew", padx=12, pady=12)
        card.columnconfigure(0, weight=1)
        ctk.CTkLabel(
            card,
            text=title,
            font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            text_color=BADGE_FG,
            anchor="w",
        ).grid(row=0, column=0, sticky="w", padx=16, pady=(12, 8))
        return card

    def _make_row(self, card: ctk.CTkFrame, offset: int, label_text: str, tooltip_text: str) -> ctk.CTkFrame:
        row = ctk.CTkFrame(card, fg_color="transparent")
        row.grid(row=offset + 1, column=0, sticky="ew", padx=16, pady=(3, 9))
        lbl = ctk.CTkLabel(
            row,
            text=label_text,
            width=142,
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
        self._v_sdm_order.set("5th-Order CRFB")
        self._v_sdm_dither.set("TPDF")
        self._v_dsd_preset.set("Balanced (SoXR)")
        self._v_album_gain.set("-6 dB (PCM SACD Ref)")
        self._v_pre_sdm_limiter.set("Off")
        self._v_deemph_mode.set("Off")
        self._v_target_lufs.set("Off")
        self._v_lufs_mode.set("Album LUFS")
        self._v_auto_downmix.set(False)
        self._v_dc_block.set(False)
        self._v_phase_invert.set(False)
        self._v_hdcd_mode.set("Off")
        self._v_ch_map.set("Default Layout")
        self._v_use_dst.set(False)
        self._v_gapless.set(True)
        self._v_crossfade.set("0.0")
        self.lbl_custom_sdm.configure(text="")

    def _on_apply(self):
        try:
            xf = float((self._v_crossfade.get() or "0").strip())
            if xf < 0.0:
                raise ValueError("negative")
        except ValueError:
            messagebox.showerror(
                "Invalid Crossfade",
                "Crossfade duration must be a non-negative number in seconds (e.g. 0.0 or 1.5).",
                parent=self,
            )
            return

        if self._v_sdm_order.get() == "Custom JSON..." and self._staged_custom_profile is None:
            messagebox.showerror(
                "Custom SDM Profile Missing",
                "Please select a valid Custom SDM JSON coefficients profile.",
                parent=self,
            )
            return

        app = self.app_ref
        app.var_sdm_order.set(self._v_sdm_order.get())
        app.var_sdm_dither.set(self._v_sdm_dither.get())
        app.var_dsd_preset.set(self._v_dsd_preset.get())
        app.var_album_gain.set(self._v_album_gain.get())
        app.var_pre_sdm_limiter.set(self._v_pre_sdm_limiter.get())
        app.var_deemph_mode.set(self._v_deemph_mode.get())
        app.var_target_lufs.set(self._v_target_lufs.get())
        app.var_lufs_mode.set(self._v_lufs_mode.get())
        app.var_auto_downmix.set(bool(self._v_auto_downmix.get()))
        app.var_dc_block.set(bool(self._v_dc_block.get()))
        app.var_phase_invert.set(bool(self._v_phase_invert.get()))
        app.var_hdcd_mode.set(self._v_hdcd_mode.get())
        app.var_ch_map.set(self._v_ch_map.get())
        app.var_use_dst.set(bool(self._v_use_dst.get()))
        app.var_gapless.set(bool(self._v_gapless.get()))
        app.var_crossfade.set(f"{xf:g}" if xf == int(xf) and xf > 0 else (f"{xf}" if xf > 0 else "0.0"))

        old_custom_path = app.var_custom_sdm_path.get() if hasattr(app, "var_custom_sdm_path") else ""
        app.custom_sdm_profile = self._staged_custom_profile
        if hasattr(app, "var_custom_sdm_path"):
            app.var_custom_sdm_path.set(self._staged_custom_path or "")
        if (self._staged_custom_path or "") != old_custom_path and hasattr(app, "settings"):
            app.settings["custom_sdm_profile"] = self._staged_custom_path or ""
            try:
                save_settings(app.settings)
            except Exception:
                pass

        try:
            app._update_dsp_pill()
        except Exception:
            pass
        self.applied = True
        self.destroy()

    def _on_cancel(self):
        self.applied = False
        self.destroy()
