"""Extract SACD ISO workspace view and PCM/DSD extraction controller mixin."""

import os
import shutil
import tempfile
import threading
from tkinter import filedialog, messagebox, ttk
from typing import Optional

import customtkinter as ctk

from sacd_studio.core.disk_check import check_disk_space, estimate_extract_bytes
from sacd_studio.core.progress import ProgressTracker
from sacd_studio.core.sacd_extractor import (
    DEFAULT_FILENAME_TEMPLATE,
    FILENAME_TEMPLATE_PRESETS,
    ExtractCancelledError,
    SacdAreaInfo,
    SacdDiscInfo,
    _extract_raw_frames,
    _format_extension,
    _produce_dsf_from_frames,
    extract_sacd_tracks,
    inspect_sacd_iso,
    scan_sacd_area_loudness,
)
from sacd_studio.dsp.analyzer import compute_dsd_spectrum_and_waveform
from sacd_studio.ui.dialogs import ExtractDspDialog, SpectrumAnalyzerDialog, attach_tooltip
from sacd_studio.ui.theme import (
    ACCENT,
    ACCENT_HOVER,
    ACCENT_SOFT,
    BADGE_FG,
    BASIC_EXT_FMTS,
    BG_CARD,
    BG_INPUT,
    BG_TABLE,
    BG_TABLE_ALT,
    BORDER,
    BTN_DANGER,
    BTN_DANGER_HOVER,
    BTN_SEC,
    BTN_SEC_HOVER,
    CD_DITHER_GUI_MAP,
    CH_MAP_GUI_MAP,
    DOWNMIX_GUI_MAP,
    EXPERT_EXT_FMTS,
    EXT_FMT_MAP,
    LUFS_MODE_GUI_MAP,
    PCM_EXT_LABELS,
    PCM_GAIN_MAP,
    PCM_LIMITER_MAP,
    PCM_LPF_MAP,
    PCM_RATE_MAP,
    TARGET_LUFS_GUI_MAP,
    TEXT_DANGER,
    TEXT_MAIN,
    TEXT_MUTED,
    _fmt_duration,
    _open_folder_in_explorer,
)


class ExtractTabMixin:
    """Extract SACD ISO view, loudness scan, spectrum preview, and track extraction."""

    def _build_extract_view(self, parent) -> ctk.CTkFrame:
        page = ctk.CTkFrame(parent, fg_color="transparent")
        page.columnconfigure(0, weight=1)
        page.rowconfigure(2, weight=1)

        header = ctk.CTkFrame(page, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=20, pady=(16, 10))
        ctk.CTkLabel(
            header, text="Extract SACD ISO", font=ctk.CTkFont(family="Segoe UI", size=20, weight="bold"), text_color=TEXT_MAIN
        ).pack(side="left")

        # ISO Source Card
        src_card = ctk.CTkFrame(page, fg_color=BG_CARD, border_color=BORDER, border_width=1, corner_radius=12)
        src_card.grid(row=1, column=0, sticky="ew", padx=20, pady=(0, 12))
        src_card.columnconfigure(0, weight=1)

        iso_row = ctk.CTkFrame(src_card, fg_color="transparent")
        iso_row.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 6))
        iso_row.columnconfigure(0, weight=1)

        ctk.CTkEntry(
            iso_row, textvariable=self.var_ext_iso, placeholder_text="Drop or select an SACD .iso image...",
            height=34, corner_radius=8, fg_color=BG_INPUT, border_color=BORDER, text_color=TEXT_MAIN,
        ).grid(row=0, column=0, sticky="ew", padx=(0, 8))
        ctk.CTkButton(
            iso_row, text="Open SACD ISO...", width=136, height=34, corner_radius=8,
            fg_color=ACCENT, hover_color=ACCENT_HOVER, font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            command=self._open_iso_for_extract,
        ).grid(row=0, column=1)

        ctk.CTkLabel(
            src_card, textvariable=self.var_ext_info, font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color=BADGE_FG, anchor="w",
        ).grid(row=1, column=0, sticky="ew", padx=14, pady=(0, 12))

        # Tracks Card
        tr_card = ctk.CTkFrame(page, fg_color=BG_CARD, border_color=BORDER, border_width=1, corner_radius=12)
        tr_card.grid(row=2, column=0, sticky="nsew", padx=20, pady=(0, 12))
        tr_card.columnconfigure(0, weight=1)
        tr_card.rowconfigure(1, weight=1)

        tbar = ctk.CTkFrame(tr_card, fg_color="transparent")
        tbar.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 10))
        tbar.columnconfigure(1, weight=1)

        self.seg_ext_area = ctk.CTkSegmentedButton(
            tbar, values=["No Area Loaded"], command=self._on_ext_area_change,
            height=30, corner_radius=8, fg_color=BG_INPUT,
            selected_color=ACCENT, selected_hover_color=ACCENT_HOVER,
            unselected_color=BG_INPUT, unselected_hover_color=BTN_SEC,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
        )
        self.seg_ext_area.set("No Area Loaded")
        self.seg_ext_area.grid(row=0, column=0, sticky="w")

        sel_btns = ctk.CTkFrame(tbar, fg_color="transparent")
        sel_btns.grid(row=0, column=2, sticky="e")
        ctk.CTkButton(
            sel_btns, text="▶ Play Track", width=92, height=30, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self._play_selected_ext_track,
        ).pack(side="left", padx=(0, 6))
        self.btn_ext_scan = ctk.CTkButton(
            sel_btns, text="Scan LUFS / DR", width=116, height=30, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self._start_ext_loudness_scan,
        )
        self.btn_ext_spectrum = ctk.CTkButton(
            sel_btns, text="Spectrum / DR", width=104, height=30, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, text_color=BADGE_FG,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            command=self._open_ext_spectrum,
        )
        self.btn_ext_sel_all = ctk.CTkButton(
            sel_btns, text="Select All", width=78, height=30, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, font=ctk.CTkFont(family="Segoe UI", size=12),
            command=lambda: self.ext_tree.selection_set(self.ext_tree.get_children()),
        )
        self.btn_ext_sel_all.pack(side="left", padx=(0, 6))
        ctk.CTkButton(
            sel_btns, text="Deselect", width=72, height=30, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, text_color=TEXT_MUTED,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            command=lambda: self.ext_tree.selection_remove(self.ext_tree.selection()),
        ).pack(side="left")

        ext_wrap = ctk.CTkFrame(tr_card, fg_color=BG_TABLE, corner_radius=8, border_width=1, border_color=BORDER)
        ext_wrap.grid(row=1, column=0, sticky="nsew", padx=14, pady=(0, 8))
        ext_wrap.columnconfigure(0, weight=1)
        ext_wrap.rowconfigure(0, weight=1)

        ecols = ("num", "title", "artist", "duration", "codec", "lsn", "loudness")
        self.ext_tree = ttk.Treeview(ext_wrap, columns=ecols, show="headings", selectmode="extended", style="Studio.Treeview")
        for cid, heading, w, anc, st in [
            ("num", "#", 40, "center", False),
            ("title", "Track Title", 240, "w", True),
            ("artist", "Performer", 160, "w", True),
            ("duration", "Length", 68, "center", False),
            ("codec", "Stream", 92, "center", False),
            ("lsn", "Sectors", 76, "center", False),
            ("loudness", "LUFS / Peak / DR", 170, "center", False),
        ]:
            self.ext_tree.heading(cid, text=heading)
            self.ext_tree.column(cid, width=w, anchor=anc, stretch=st)
        self.ext_tree.tag_configure("odd", background=BG_TABLE)
        self.ext_tree.tag_configure("even", background=BG_TABLE_ALT)

        evsb = ttk.Scrollbar(ext_wrap, orient="vertical", command=self.ext_tree.yview, style="Studio.Vertical.TScrollbar")
        self.ext_tree.configure(yscrollcommand=evsb.set)
        self.ext_tree.grid(row=0, column=0, sticky="nsew", padx=(2, 0), pady=2)
        evsb.grid(row=0, column=1, sticky="ns", pady=2, padx=(0, 2))

        self._build_audition_bar(tr_card).grid(row=2, column=0, sticky="ew", padx=14, pady=(0, 12))

        # Bottom Extraction Controls Card
        out_card = ctk.CTkFrame(page, fg_color=BG_CARD, border_color=BORDER, border_width=1, corner_radius=12)
        out_card.grid(row=3, column=0, sticky="ew", padx=20, pady=(0, 18))
        out_card.columnconfigure(0, weight=1)

        row1 = ctk.CTkFrame(out_card, fg_color="transparent")
        row1.grid(row=0, column=0, sticky="ew", padx=16, pady=(12, 6))
        row1.columnconfigure(1, weight=1)

        ctk.CTkLabel(row1, text="Output Folder", width=96, anchor="w", font=ctk.CTkFont(family="Segoe UI", size=12), text_color=TEXT_MUTED).grid(row=0, column=0, sticky="w")
        ctk.CTkEntry(
            row1, textvariable=self.var_ext_outdir, placeholder_text="Choose destination folder...",
            height=30, corner_radius=8, fg_color=BG_INPUT, border_color=BORDER, text_color=TEXT_MAIN,
        ).grid(row=0, column=1, sticky="ew", padx=(0, 8))
        ctk.CTkButton(
            row1, text="Browse", width=80, height=30, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self._browse_ext_outdir,
        ).grid(row=0, column=2)

        self.ext_tpl_row = ctk.CTkFrame(out_card, fg_color="transparent")
        self.ext_tpl_row.grid(row=1, column=0, sticky="ew", padx=16, pady=(0, 6))
        self.ext_tpl_row.columnconfigure(1, weight=1)
        ctk.CTkLabel(self.ext_tpl_row, text="Name Template", width=96, anchor="w", font=ctk.CTkFont(family="Segoe UI", size=12), text_color=TEXT_MUTED).grid(row=0, column=0, sticky="w")
        self.cbo_ext_tpl = ctk.CTkComboBox(
            self.ext_tpl_row, values=FILENAME_TEMPLATE_PRESETS, variable=self.var_ext_template,
            height=28, corner_radius=8, fg_color=BG_INPUT, border_color=BORDER,
            button_color=BTN_SEC, button_hover_color=ACCENT,
        )
        self.cbo_ext_tpl.grid(row=0, column=1, sticky="ew", padx=(0, 14))
        self.sw_ext_rg = ctk.CTkSwitch(
            self.ext_tpl_row, text="ReplayGain + DR14", variable=self.var_ext_rg,
            progress_color=ACCENT, button_color=TEXT_MAIN,
            font=ctk.CTkFont(family="Segoe UI", size=12), text_color=TEXT_MUTED,
        )
        self.sw_ext_rg.configure(state="disabled")
        self.sw_ext_rg.grid(row=0, column=2, sticky="e")

        row2 = ctk.CTkFrame(out_card, fg_color="transparent")
        row2.grid(row=2, column=0, sticky="ew", padx=16, pady=(0, 6))
        ctk.CTkLabel(row2, text="Output Format", width=96, anchor="w", font=ctk.CTkFont(family="Segoe UI", size=12), text_color=TEXT_MUTED).pack(side="left")

        self.ext_fmt_slot = ctk.CTkFrame(row2, fg_color="transparent")
        self.ext_fmt_slot.pack(side="left", padx=(0, 12))
        self.seg_ext_fmt = ctk.CTkSegmentedButton(
            self.ext_fmt_slot, values=BASIC_EXT_FMTS,
            variable=self.var_ext_fmt, command=self._on_ext_fmt_change,
            height=28, corner_radius=8, fg_color=BG_INPUT,
            selected_color=ACCENT, selected_hover_color=ACCENT_HOVER,
            unselected_color=BG_INPUT, unselected_hover_color=BTN_SEC,
            font=ctk.CTkFont(family="Segoe UI", size=11),
        )
        self.opt_ext_fmt_expert = ctk.CTkOptionMenu(
            self.ext_fmt_slot, values=EXPERT_EXT_FMTS,
            variable=self.var_ext_fmt, command=self._on_ext_fmt_change,
            width=182, height=28, corner_radius=8, fg_color=BTN_SEC, button_color=BTN_SEC_HOVER, button_hover_color=ACCENT,
        )

        self.sw_ext_cue = ctk.CTkSwitch(
            row2, text=".cue", variable=self.var_ext_cue, width=68,
            progress_color=ACCENT, button_color=TEXT_MAIN,
            font=ctk.CTkFont(family="Segoe UI", size=11), text_color=TEXT_MUTED,
        )
        self.sw_ext_cue.pack(side="left", padx=(0, 10))
        self.sw_ext_embed_cue = ctk.CTkSwitch(
            row2, text="Embed CUE", variable=self.var_ext_embed_cue, width=104,
            progress_color=ACCENT, button_color=TEXT_MAIN,
            font=ctk.CTkFont(family="Segoe UI", size=11), text_color=TEXT_MUTED,
        )
        self.sw_ext_embed_cue.configure(state="disabled")
        self.sw_ext_single = ctk.CTkSwitch(
            row2, text="Single Gapless Album", variable=self.var_ext_single_file,
            progress_color=ACCENT, button_color=TEXT_MAIN,
            font=ctk.CTkFont(family="Segoe UI", size=11), text_color=TEXT_MUTED,
        )

        self.ext_dsp_summary_row = ctk.CTkFrame(out_card, fg_color="transparent")
        self.ext_dsp_summary_row.grid(row=3, column=0, sticky="ew", padx=16, pady=(2, 8))
        self.ext_dsp_summary_row.columnconfigure(1, weight=1)

        self.btn_ext_dsp = ctk.CTkButton(
            self.ext_dsp_summary_row,
            text="⚙  PCM & DSP Settings...",
            width=168,
            height=28,
            corner_radius=8,
            fg_color=BTN_SEC,
            hover_color=BTN_SEC_HOVER,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            command=self._open_extract_dsp,
        )
        self.btn_ext_dsp.configure(state="disabled")
        self.btn_ext_dsp.grid(row=0, column=0, sticky="w", padx=(0, 10))
        attach_tooltip(
            self.btn_ext_dsp,
            "Open categorized PCM Extraction & Mastering DSP settings (Sample Rate, Gain, LPF, Target LUFS, Clip Guard, Downmix, DC Block, Phase, Channel Map, and IEC De-Emphasis).",
        )

        ext_pill_frame = ctk.CTkFrame(
            self.ext_dsp_summary_row,
            fg_color=ACCENT_SOFT,
            border_color=BORDER,
            border_width=1,
            corner_radius=12,
        )
        ext_pill_frame.grid(row=0, column=1, sticky="ew")
        self.lbl_ext_dsp_pill = ctk.CTkLabel(
            ext_pill_frame,
            textvariable=self.var_ext_dsp_pill,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            text_color=BADGE_FG,
            anchor="w",
        )
        self.lbl_ext_dsp_pill.pack(fill="x", padx=10, pady=4)
        self._ext_dsp_pill_tip_objs = attach_tooltip(
            [ext_pill_frame, self.lbl_ext_dsp_pill],
            "Active PCM & Mastering DSP settings. Click 'PCM & DSP Settings...' to configure.",
        )

        row3 = ctk.CTkFrame(out_card, fg_color="transparent")
        row3.grid(row=4, column=0, sticky="ew", padx=16, pady=(2, 6))
        row3.columnconfigure(0, weight=1)

        self.ext_progress = ctk.CTkProgressBar(row3, height=10, corner_radius=5, fg_color=BG_INPUT, progress_color=ACCENT)
        self.ext_progress.set(0)
        self.ext_progress.grid(row=0, column=0, sticky="ew", padx=(0, 10))

        self.btn_ext_burn_cd = ctk.CTkButton(
            row3, text="Send to Burn Disc", width=120, height=34, corner_radius=8, state="disabled",
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            command=self._ext_send_to_burn_disc,
        )
        self.btn_ext_burn_cd.grid(row=0, column=1, padx=(0, 6))

        self.btn_ext_open = ctk.CTkButton(
            row3, text="Open Folder", width=88, height=34, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, font=ctk.CTkFont(family="Segoe UI", size=11),
            command=lambda: _open_folder_in_explorer(self.last_ext_dir or self.var_ext_outdir.get()),
        )
        self.btn_ext_open.grid(row=0, column=2, padx=(0, 6))

        self.btn_ext_cancel = ctk.CTkButton(
            row3, text="Cancel", width=68, height=34, corner_radius=8, state="disabled",
            fg_color=BTN_DANGER, hover_color=BTN_DANGER_HOVER, text_color=TEXT_DANGER,
            font=ctk.CTkFont(family="Segoe UI", size=12), command=self._cancel_extract,
        )
        self.btn_ext_cancel.grid(row=0, column=3, padx=(0, 6))

        self.btn_ext_sel = ctk.CTkButton(
            row3, text="Extract Selected", width=120, height=34, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            command=lambda: self._start_extract(selected_only=True),
        )
        self.btn_ext_sel.grid(row=0, column=4, padx=(0, 6))

        self.btn_ext_all = ctk.CTkButton(
            row3, text="Extract All Tracks", width=136, height=34, corner_radius=8,
            fg_color=ACCENT, hover_color=ACCENT_HOVER, font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            command=lambda: self._start_extract(selected_only=False),
        )
        self.btn_ext_all.grid(row=0, column=5)

        ctk.CTkLabel(
            out_card, textvariable=self.var_ext_status, font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_MUTED, anchor="w",
        ).grid(row=5, column=0, sticky="ew", padx=16, pady=(0, 10))

        self._update_ext_dsp_pill()
        return page

    def _open_iso_for_extract(self):
        path = filedialog.askopenfilename(
            title="Open SACD ISO Image",
            filetypes=[("SACD ISO Image (*.iso)", "*.iso"), ("All Files", "*.*")],
        )
        if path:
            self._inspect_iso_path(path)

    def _inspect_iso_path(self, path: str):
        self.var_ext_iso.set(path)
        self.var_ext_status.set("Inspecting SACD ISO...")

        def worker():
            try:
                disc = inspect_sacd_iso(path)
                self.after(0, lambda: self._on_iso_loaded(disc, None))
            except Exception as exc:
                self.after(0, lambda: self._on_iso_loaded(None, exc))

        threading.Thread(target=worker, daemon=True).start()

    def _on_iso_loaded(self, disc: Optional[SacdDiscInfo], error: Optional[Exception]):
        if error or not disc:
            self.var_ext_status.set(f"Error: {error}")
            messagebox.showerror("Invalid SACD ISO", str(error))
            return

        self.ext_disc = disc
        self.ext_area_idx = 0
        self.ext_loudness_map = {}
        self.ext_album_rg_info = ""
        self.var_ext_outdir.set(os.path.splitext(disc.iso_path)[0] + "_extracted")

        yr_str = f" ({disc.year})" if disc.year else ""
        self.var_ext_info.set(
            f"{disc.album_title} — {disc.album_artist}{yr_str}  •  {disc.sector_size}B/sector  •  {len(disc.areas)} area(s)"
        )

        area_labels = [f"{a.name} ({'DST' if a.is_dst else 'DSD'}, {len(a.tracks)} trk)" for a in disc.areas]
        if area_labels:
            self.seg_ext_area.configure(values=area_labels)
            self.seg_ext_area.set(area_labels[0])
        self._refresh_ext_tree()
        self.var_ext_status.set("ISO loaded. Select tracks and click Extract (or Scan LUFS / Peak).")

    def _on_ext_area_change(self, value: str):
        if not self.ext_disc:
            return
        for idx, a in enumerate(self.ext_disc.areas):
            if value.startswith(a.name):
                self.ext_area_idx = idx
                break
        self._refresh_ext_tree()

    def _refresh_ext_tree(self):
        self.ext_tree.delete(*self.ext_tree.get_children())
        if not self.ext_disc or not self.ext_disc.areas:
            return
        area: SacdAreaInfo = self.ext_disc.areas[self.ext_area_idx]
        codec_str = "DST (Lossless)" if area.is_dst else "Plain DSD64"
        for idx, trk in enumerate(area.tracks):
            tag = "even" if idx % 2 else "odd"
            li = self.ext_loudness_map.get((self.ext_area_idx, trk.index))
            if li and getattr(li, "dr_score", 0.0) > 0:
                loud_str = f"{li.integrated_lufs:.1f} LUFS / DR{li.dr_score:.0f}"
            elif li:
                loud_str = f"{li.integrated_lufs:.1f} LUFS / {li.true_peak_dbfs:+.1f} dBTP"
            else:
                loud_str = "—"
            self.ext_tree.insert(
                "", "end", iid=str(idx), tags=(tag,),
                values=(
                    f"{trk.index:02d}",
                    trk.title,
                    trk.performer or self.ext_disc.album_artist,
                    _fmt_duration(trk.duration_sec),
                    codec_str,
                    f"{trk.length_lsn:,}",
                    loud_str,
                ),
            )

    def _browse_ext_outdir(self):
        folder = filedialog.askdirectory(title="Select Output Folder")
        if folder:
            self.var_ext_outdir.set(folder)

    def _on_ext_fmt_change(self, val: str):
        is_pcm = val in PCM_EXT_LABELS
        is_flac = (val == "FLAC (24-bit)")
        supports_rg = val in ("FLAC (24-bit)", "WV (.wv)")
        st_pcm = "normal" if is_pcm else "disabled"
        if hasattr(self, "btn_ext_dsp"):
            self.btn_ext_dsp.configure(state=st_pcm)
        if hasattr(self, "_update_ext_dsp_pill"):
            self._update_ext_dsp_pill()
        self.sw_ext_embed_cue.configure(state="normal" if is_flac else "disabled")
        self.sw_ext_rg.configure(state="normal" if supports_rg else "disabled")

    def _open_extract_dsp(self):
        ExtractDspDialog(self, self)
        self._update_ext_dsp_pill()

    def _ext_send_to_burn_disc(self):
        target = getattr(self, "last_ext_cd_cue", "") or self.last_ext_dir or self.var_ext_outdir.get().strip()
        if target and os.path.exists(target):
            self._open_burn_dialog(mode="audio_cd", source_path=target)
        else:
            self._open_burn_dialog(mode="audio_cd")

    def _update_ext_dsp_pill(self):
        if not hasattr(self, "var_ext_dsp_pill"):
            return
        fmt = self.var_ext_fmt.get()
        if fmt not in PCM_EXT_LABELS:
            summary = "DSD Direct (No PCM DSP)"
            tip = "DSD direct extraction selected. Switch format to FLAC, WAV, DXD, Audio CD, or WV to configure PCM & Mastering DSP."
        elif fmt in ("Audio CD", "Red Book Audio CD (16b/44.1k + CUE)"):
            cdd = self.var_ext_cd_dither.get() if hasattr(self, "var_ext_cd_dither") else "TPDF"
            parts = ["16b/44.1k + CUE", f"Gain {self.var_ext_gain.get()}", f"Dither {cdd}"]
            if self.var_ext_limiter.get() != "Off":
                parts.append(self.var_ext_limiter.get())
            summary = " • ".join(parts)
            tip = f"Active Red Book Audio CD settings:\n{summary}\n\nClick 'PCM & DSP Settings...' to edit."
        else:
            rate = "352.8 kHz" if fmt == "DXD (352.8k/24)" else self.var_ext_rate.get()
            parts = [rate, f"Gain {self.var_ext_gain.get()}", f"LPF {self.var_ext_lpf.get()}"]
            if self.var_ext_target_lufs.get() != "Off":
                parts.append(f"{self.var_ext_target_lufs.get()} ({self.var_ext_lufs_mode.get().replace(' LUFS', '')})")
            if self.var_ext_limiter.get() != "Off":
                parts.append(self.var_ext_limiter.get())
            if self.var_ext_downmix.get() != "Off (Native Ch)":
                parts.append(self.var_ext_downmix.get())
            if self.var_ext_dc_block.get():
                parts.append("DC Block")
            if self.var_ext_phase_invert.get():
                parts.append("Invert Ø")
            if self.var_ext_ch_map.get() != "Default Layout":
                parts.append(self.var_ext_ch_map.get())
            if self.var_ext_deemph.get():
                parts.append("IEC De-Emph")
            summary = " • ".join(parts)
            tip = f"Active PCM & Mastering DSP settings:\n{summary}\n\nClick 'PCM & DSP Settings...' to edit."
        self.var_ext_dsp_pill.set(summary)
        for obj in getattr(self, "_ext_dsp_pill_tip_objs", ()):
            obj.set_text(tip)

    def _play_selected_ext_track(self):
        if not self.ext_disc or not self.ext_disc.areas:
            messagebox.showinfo("No ISO Loaded", "Please open an SACD ISO file first.")
            return
        area = self.ext_disc.areas[self.ext_area_idx]
        if not area.tracks:
            return
        sel = self.ext_tree.selection()
        idx = int(sel[0]) if sel else 0
        idx = max(0, min(idx, len(area.tracks) - 1))
        trk = area.tracks[idx]
        self._audition_playing_key = self._selected_audition_key()
        self.audition_player.play_iso_track_ab(
            self.ext_disc,
            area,
            trk,
            label=f"{trk.index:02d} - {trk.title}",
            on_error=lambda m: self.after(0, lambda msg=m: messagebox.showerror("Audition Playback Error", msg)),
            pcm_gain_db=PCM_GAIN_MAP.get(self.var_ext_gain.get(), 6.0),
            pcm_lpf_hz=PCM_LPF_MAP.get(self.var_ext_lpf.get(), 30000),
            limiter_mode=PCM_LIMITER_MAP.get(self.var_ext_limiter.get(), "limiter"),
            downmix_mode=DOWNMIX_GUI_MAP.get(self.var_ext_downmix.get(), "off"),
            dc_block=bool(self.var_ext_dc_block.get()),
            phase_invert=bool(self.var_ext_phase_invert.get()),
            channel_map=CH_MAP_GUI_MAP.get(self.var_ext_ch_map.get(), "default"),
        )

    def _open_iso_track_spectrum(self, disc: SacdDiscInfo, area: SacdAreaInfo, trk, lpf_hz: Optional[int] = 30000):
        title = f"{trk.index:02d} - {trk.title}"
        eff_lpf = lpf_hz if lpf_hz else 30000

        def _loader():
            tmp_dir = tempfile.mkdtemp(prefix="sacd_spec_")
            try:
                dsf_path = os.path.join(tmp_dir, "track.dsf")
                frames, is_dst = _extract_raw_frames(disc, trk.start_lsn, trk.length_lsn)
                _produce_dsf_from_frames(frames, is_dst, area.channels, area.sample_rate, dsf_path, b"")
                return compute_dsd_spectrum_and_waveform(dsf_path, title=title, pcm_lpf_hz=eff_lpf)
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)

        SpectrumAnalyzerDialog(self, trk.title, _loader, lpf_cutoff_hz=eff_lpf)

    def _open_ext_spectrum(self):
        if not self.ext_disc or not self.ext_disc.areas:
            messagebox.showinfo("No ISO Loaded", "Please open an SACD ISO file first.")
            return
        area = self.ext_disc.areas[self.ext_area_idx]
        if not area.tracks:
            return
        sel = self.ext_tree.selection()
        idx = int(sel[0]) if sel else 0
        idx = max(0, min(idx, len(area.tracks) - 1))
        trk = area.tracks[idx]
        lpf_hz = PCM_LPF_MAP.get(self.var_ext_lpf.get(), 30000) or 30000
        self._open_iso_track_spectrum(self.ext_disc, area, trk, lpf_hz=lpf_hz)

    def _start_ext_loudness_scan(self):
        if self.extracting:
            return
        if not self.ext_disc or not self.ext_disc.areas:
            messagebox.showerror("No ISO Loaded", "Please open an SACD ISO file first.")
            return
        disc = self.ext_disc
        area_idx = self.ext_area_idx
        area = disc.areas[area_idx]
        lpf_hz = PCM_LPF_MAP.get(self.var_ext_lpf.get(), 30000)
        downmix_mode = DOWNMIX_GUI_MAP.get(self.var_ext_downmix.get(), "off")
        dc_block = bool(self.var_ext_dc_block.get())
        phase_invert = bool(self.var_ext_phase_invert.get())
        channel_map = CH_MAP_GUI_MAP.get(self.var_ext_ch_map.get(), "default")
        workers = self._workers()

        self.extracting = True
        self.ext_cancel.clear()
        self.btn_ext_scan.configure(state="disabled")
        self.btn_ext_spectrum.configure(state="disabled")
        self.btn_ext_sel.configure(state="disabled")
        self.btn_ext_all.configure(state="disabled")
        self.btn_ext_cancel.configure(state="normal")
        self.ext_progress.set(0)

        total_dur_sec = sum(max(0.0, float(getattr(t, "duration_sec", 0.0) or 0.0)) for t in area.tracks)
        tracker = ProgressTracker(audio_duration_sec=total_dur_sec)

        def on_prog(step, total, msg):
            frac, label = tracker.update(step, total, msg)
            self.after(0, lambda f=frac, m=label: (self.ext_progress.set(f), self.var_ext_status.set(m)))

        def worker():
            try:
                res = scan_sacd_area_loudness(
                    disc=disc,
                    area=area,
                    tracks=area.tracks,
                    pcm_lpf_hz=lpf_hz,
                    progress_cb=on_prog,
                    cancel_event=self.ext_cancel,
                    downmix_mode=downmix_mode,
                    dc_block=dc_block,
                    phase_invert=phase_invert,
                    channel_map=channel_map,
                    workers=workers,
                )
                self.after(0, lambda r=res: self._on_ext_scan_done(area_idx, area, r, None))
            except Exception as exc:
                self.after(0, lambda e=exc: self._on_ext_scan_done(area_idx, area, None, e))

        threading.Thread(target=worker, daemon=True).start()

    def _on_ext_scan_done(self, area_idx: int, area: SacdAreaInfo, res, error: Optional[Exception]):
        self.extracting = False
        self.btn_ext_scan.configure(state="normal")
        self.btn_ext_spectrum.configure(state="normal")
        self.btn_ext_sel.configure(state="normal")
        self.btn_ext_all.configure(state="normal")
        self.btn_ext_cancel.configure(state="disabled")
        if isinstance(error, ExtractCancelledError):
            self.ext_progress.set(0)
            self.var_ext_status.set("LUFS / True-Peak scan cancelled.")
        elif error or not res:
            self.var_ext_status.set(f"Scan failed: {error}")
            messagebox.showerror("Loudness Scan Failed", str(error))
        else:
            stats, alb_gain, alb_peak = res
            for trk, li in zip(area.tracks, stats):
                self.ext_loudness_map[(area_idx, trk.index)] = li
            self.ext_album_rg_info = f"Album Gain: {alb_gain:+.2f} dB  •  Max Peak: {alb_peak:.4f}"
            self._refresh_ext_tree()
            self.ext_progress.set(1.0)
            self.var_ext_status.set(f"Scan complete ({area.name}): {self.ext_album_rg_info}")

    def _cancel_extract(self):
        if self.extracting:
            self.ext_cancel.set()
            self.var_ext_status.set("Cancelling after current track...")

    def _start_extract(self, selected_only: bool):
        if self.extracting:
            return
        if not self.ext_disc or not self.ext_disc.areas:
            messagebox.showerror("No ISO Loaded", "Please open an SACD ISO file first.")
            return
        out_dir = self.var_ext_outdir.get().strip()
        if not out_dir:
            messagebox.showerror("No Output Folder", "Please select an output folder.")
            return

        area = self.ext_disc.areas[self.ext_area_idx]
        if selected_only:
            sel = [int(i) for i in self.ext_tree.selection()]
            if not sel:
                messagebox.showinfo("No Tracks Selected", "Select one or more tracks, or click 'Extract All Tracks'.")
                return
            tracks = [area.tracks[i] for i in sel]
        else:
            tracks = list(area.tracks)

        fmt = EXT_FMT_MAP.get(self.var_ext_fmt.get(), "dsf")
        pcm_rate = 352800 if fmt == "dxd" else (44100 if fmt == "cd_redbook" else PCM_RATE_MAP.get(self.var_ext_rate.get(), 88200))
        pcm_gain_db = PCM_GAIN_MAP.get(self.var_ext_gain.get(), 0.0)
        pcm_lpf_hz = PCM_LPF_MAP.get(self.var_ext_lpf.get(), None)
        limiter_mode = PCM_LIMITER_MAP.get(self.var_ext_limiter.get(), "off")
        cd_dither = CD_DITHER_GUI_MAP.get(self.var_ext_cd_dither.get(), "tpdf") if hasattr(self, "var_ext_cd_dither") else "tpdf"
        filename_template = self.var_ext_template.get().strip() or DEFAULT_FILENAME_TEMPLATE
        write_replaygain = bool(self.var_ext_rg.get())
        gen_cue = self.var_ext_cue.get()
        embed_cue = bool(self.var_ext_embed_cue.get())
        single_file_album = bool(self.var_ext_single_file.get())
        downmix_mode = DOWNMIX_GUI_MAP.get(self.var_ext_downmix.get(), "off")
        dc_block = bool(self.var_ext_dc_block.get())
        phase_invert = bool(self.var_ext_phase_invert.get())
        channel_map = CH_MAP_GUI_MAP.get(self.var_ext_ch_map.get(), "default")
        target_lufs = TARGET_LUFS_GUI_MAP.get(self.var_ext_target_lufs.get(), None)
        lufs_mode = LUFS_MODE_GUI_MAP.get(self.var_ext_lufs_mode.get(), "album")
        deemphasis = bool(self.var_ext_deemph.get())
        workers = self._workers()
        disc = self.ext_disc

        est_out, est_tmp = estimate_extract_bytes(area, tracks, fmt, pcm_rate=pcm_rate)
        dcheck = check_disk_space(out_dir, est_out, est_tmp)
        if not dcheck.ok:
            if not messagebox.askyesno("Low Disk Space Warning", f"{dcheck.message}\n\nContinue extraction anyway?"):
                return

        self.extracting = True
        self.ext_cancel.clear()
        self.btn_ext_scan.configure(state="disabled")
        self.btn_ext_spectrum.configure(state="disabled")
        self.btn_ext_sel.configure(state="disabled")
        self.btn_ext_all.configure(state="disabled", text="Extracting...")
        self.btn_ext_cancel.configure(state="normal")
        self.btn_ext_burn_cd.configure(state="disabled")
        self.ext_progress.set(0)

        total_dur_sec = sum(max(0.0, float(getattr(t, "duration_sec", 0.0) or 0.0)) for t in tracks)
        tracker = ProgressTracker(audio_duration_sec=total_dur_sec, total_bytes=est_out)

        def on_prog(step, total, msg):
            frac, label = tracker.update(step, total, msg)
            self.after(0, lambda f=frac, m=label: (self.ext_progress.set(f), self.var_ext_status.set(m)))

        def worker():
            try:
                files = extract_sacd_tracks(
                    disc=disc,
                    area=area,
                    tracks=tracks,
                    output_dir=out_dir,
                    fmt=fmt,
                    pcm_rate=pcm_rate,
                    generate_cue=gen_cue,
                    progress_cb=on_prog,
                    cancel_event=self.ext_cancel,
                    pcm_gain_db=pcm_gain_db,
                    pcm_lpf_hz=pcm_lpf_hz,
                    limiter_mode=limiter_mode,
                    filename_template=filename_template,
                    write_replaygain=write_replaygain,
                    embed_cue=embed_cue,
                    single_file_album=single_file_album,
                    downmix_mode=downmix_mode,
                    dc_block=dc_block,
                    phase_invert=phase_invert,
                    channel_map=channel_map,
                    workers=workers,
                    target_lufs=target_lufs,
                    lufs_mode=lufs_mode,
                    deemphasis=deemphasis,
                    cd_dither=cd_dither,
                )
                self.after(0, lambda: self._on_extract_done(out_dir, len(files), fmt, None))
            except Exception as exc:
                self.after(0, lambda: self._on_extract_done(out_dir, 0, fmt, exc))

        threading.Thread(target=worker, daemon=True).start()

    def _on_extract_done(self, out_dir: str, count: int, fmt: str, error: Optional[Exception]):
        self.extracting = False
        self.btn_ext_scan.configure(state="normal")
        self.btn_ext_spectrum.configure(state="normal")
        self.btn_ext_sel.configure(state="normal")
        self.btn_ext_all.configure(state="normal", text="Extract All Tracks")
        self.btn_ext_cancel.configure(state="disabled")
        if isinstance(error, ExtractCancelledError):
            self.ext_progress.set(0)
            self.var_ext_status.set("Extraction cancelled.")
        elif error:
            self.var_ext_status.set(f"Error: {error}")
            messagebox.showerror("Extraction Failed", str(error))
        else:
            self.last_ext_dir = out_dir
            if fmt == "cd_redbook":
                cue_cands = [os.path.join(out_dir, fn) for fn in os.listdir(out_dir) if fn.lower().endswith(".cue")] if os.path.isdir(out_dir) else []
                self.last_ext_cd_cue = cue_cands[0] if cue_cands else out_dir
                self.btn_ext_burn_cd.configure(state="normal")
            self.ext_progress.set(1.0)
            ext_lbl = _format_extension(fmt)
            self.var_ext_status.set(f"Extracted {count} track(s) as .{ext_lbl} to {out_dir}")
            messagebox.showinfo("Extraction Complete", f"Successfully extracted {count} track(s) (.{ext_lbl}) to:\n{out_dir}")
