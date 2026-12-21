"""Expert Workspace DSD128+ / High-Res PCM -> DSD64 Mastering Transcoder tab mixin."""

import os
import threading
from tkinter import filedialog, messagebox, ttk
from typing import List

import customtkinter as ctk

from sacd_studio.core.cd_exporter import export_files_to_redbook_cd
from sacd_studio.core.disk_check import check_disk_space, estimate_cd_export_bytes
from sacd_studio.core.dsd_reader import (
    load_sdm_profile,
    probe_dsd_track,
    transcode_high_dsd_to_file,
)
from sacd_studio.core.sacd_extractor import inspect_sacd_iso
from sacd_studio.services.tools_manager import save_settings
from sacd_studio.ui.dialogs import TranscodeDspDialog, attach_tooltip
from sacd_studio.ui.dialogs.transcode_dsp import TC_FMT_GUI_MAP, TC_GAIN_GUI_MAP
from sacd_studio.ui.theme import (
    ACCENT,
    ACCENT_HOVER,
    ACCENT_SOFT,
    BADGE_FG,
    BG_CARD,
    BG_INPUT,
    BG_TABLE,
    BG_TABLE_ALT,
    BORDER,
    BTN_DANGER,
    BTN_DANGER_HOVER,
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
    SUPPORTED_AUDIO_EXTS,
    TARGET_LUFS_GUI_MAP,
    TEXT_DANGER,
    TEXT_DIM,
    TEXT_MAIN,
    TEXT_MUTED,
    _fmt_channels,
    _fmt_duration,
    _open_folder_in_explorer,
)


class TranscodeTabMixin:
    """Expert Workspace tab for batch transcoding DSD128+ / Hi-Res PCM to DSD64."""

    def _build_transcode_view(self, parent) -> ctk.CTkFrame:
        page = ctk.CTkFrame(parent, fg_color="transparent")
        page.columnconfigure(0, weight=1)
        page.rowconfigure(2, weight=1)

        # Header
        header = ctk.CTkFrame(page, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=20, pady=(16, 10))
        header.columnconfigure(0, weight=1)
        ctk.CTkLabel(
            header,
            text="DSD128+ → DSD64 Mastering Transcoder",
            font=ctk.CTkFont(family="Segoe UI", size=20, weight="bold"),
            text_color=TEXT_MAIN,
        ).grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(
            header,
            text="Convert high-rate DSD (DSD128–512) or hi-res PCM / HDCD / Pre-Emphasis audio to SACD-compliant DSD64",
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color=TEXT_MUTED,
        ).grid(row=1, column=0, sticky="w", pady=(2, 0))

        # Toolbar card
        tb_card = ctk.CTkFrame(page, fg_color=BG_CARD, border_color=BORDER, border_width=1, corner_radius=12)
        tb_card.grid(row=1, column=0, sticky="ew", padx=20, pady=(0, 12))
        tb_card.columnconfigure(4, weight=1)

        ctk.CTkButton(
            tb_card, text="+ Add Files", width=102, height=32, corner_radius=8,
            fg_color=ACCENT, hover_color=ACCENT_HOVER,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            command=self._tc_add_files,
        ).grid(row=0, column=0, padx=(14, 6), pady=10)
        ctk.CTkButton(
            tb_card, text="+ Folder", width=92, height=32, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self._tc_add_folder,
        ).grid(row=0, column=1, padx=4, pady=10)
        ctk.CTkButton(
            tb_card, text="Remove", width=82, height=32, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self._tc_remove_selected,
        ).grid(row=0, column=2, padx=4, pady=10)
        ctk.CTkButton(
            tb_card, text="Clear", width=74, height=32, corner_radius=8,
            fg_color=BTN_DANGER, hover_color=BTN_DANGER_HOVER, text_color=TEXT_DANGER,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self._tc_clear_files,
        ).grid(row=0, column=3, padx=4, pady=10)
        ctk.CTkButton(
            tb_card, text="↑", width=32, height=32, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            command=lambda: self._tc_move_selected(-1),
        ).grid(row=0, column=4, padx=(6, 2), pady=10)
        ctk.CTkButton(
            tb_card, text="↓", width=32, height=32, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            command=lambda: self._tc_move_selected(1),
        ).grid(row=0, column=5, padx=(2, 6), pady=10)

        self.var_tc_count = getattr(self, "var_tc_count", None) or ctk.StringVar(value="0 file(s) queued")
        ctk.CTkLabel(
            tb_card,
            textvariable=self.var_tc_count,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            text_color=BADGE_FG,
            anchor="e",
        ).grid(row=0, column=6, sticky="e", padx=(8, 16), pady=10)

        # Queued Files Treeview card
        tbl_card = ctk.CTkFrame(page, fg_color=BG_CARD, border_color=BORDER, border_width=1, corner_radius=12)
        tbl_card.grid(row=2, column=0, sticky="nsew", padx=20, pady=(0, 12))
        tbl_card.columnconfigure(0, weight=1)
        tbl_card.rowconfigure(0, weight=1)

        tc_wrap = ctk.CTkFrame(tbl_card, fg_color=BG_TABLE, corner_radius=8, border_width=1, border_color=BORDER)
        tc_wrap.grid(row=0, column=0, sticky="nsew", padx=12, pady=12)
        tc_wrap.columnconfigure(0, weight=1)
        tc_wrap.rowconfigure(0, weight=1)

        cols = ("num", "file", "rate", "ch", "dur", "fmt")
        self.transcode_tree = ttk.Treeview(
            tc_wrap, columns=cols, show="headings", selectmode="extended", style="Studio.Treeview"
        )
        self.transcode_tree.heading("num", text="#")
        self.transcode_tree.heading("file", text="Source File")
        self.transcode_tree.heading("rate", text="Sample Rate")
        self.transcode_tree.heading("ch", text="Channels")
        self.transcode_tree.heading("dur", text="Duration")
        self.transcode_tree.heading("fmt", text="Codec / Path")

        self.transcode_tree.column("num", width=44, anchor="center", stretch=False)
        self.transcode_tree.column("file", width=260, anchor="w")
        self.transcode_tree.column("rate", width=110, anchor="center", stretch=False)
        self.transcode_tree.column("ch", width=95, anchor="center", stretch=False)
        self.transcode_tree.column("dur", width=80, anchor="e", stretch=False)
        self.transcode_tree.column("fmt", width=240, anchor="w")

        self.transcode_tree.tag_configure("odd", background=BG_TABLE)
        self.transcode_tree.tag_configure("even", background=BG_TABLE_ALT)

        tc_scroll = ttk.Scrollbar(tc_wrap, orient="vertical", command=self.transcode_tree.yview, style="Studio.Vertical.TScrollbar")
        self.transcode_tree.configure(yscrollcommand=tc_scroll.set)
        self.transcode_tree.grid(row=0, column=0, sticky="nsew", padx=(2, 0), pady=2)
        tc_scroll.grid(row=0, column=1, sticky="ns", pady=2, padx=(0, 2))

        # Output & Mastering DSP Settings Card
        out_card = ctk.CTkFrame(page, fg_color=BG_CARD, border_color=BORDER, border_width=1, corner_radius=12)
        out_card.grid(row=3, column=0, sticky="ew", padx=20, pady=(0, 16))
        out_card.columnconfigure(0, weight=1)

        # Row 0: Output Folder
        r0 = ctk.CTkFrame(out_card, fg_color="transparent")
        r0.grid(row=0, column=0, sticky="ew", padx=16, pady=(12, 6))
        r0.columnconfigure(1, weight=1)
        ctk.CTkLabel(
            r0, text="Output Folder:", font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            text_color=TEXT_MAIN, width=102, anchor="w",
        ).grid(row=0, column=0, sticky="w", padx=(0, 8))
        self.ent_tc_outdir = ctk.CTkEntry(
            r0, textvariable=self.var_tc_outdir, height=30,
            fg_color=BG_INPUT, border_color=BORDER, text_color=TEXT_MAIN,
            placeholder_text="Leave blank to save beside each source file (*_dsd64.dsf / .wv)...",
            font=ctk.CTkFont(family="Segoe UI", size=12),
        )
        self.ent_tc_outdir.grid(row=0, column=1, sticky="ew", padx=(0, 8))
        ctk.CTkButton(
            r0, text="Browse...", width=86, height=30, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self._tc_browse_outdir,
        ).grid(row=0, column=2, sticky="e")

        self.tc_dsp_summary_row = ctk.CTkFrame(out_card, fg_color="transparent")
        self.tc_dsp_summary_row.grid(row=1, column=0, sticky="ew", padx=16, pady=(2, 8))
        self.tc_dsp_summary_row.columnconfigure(1, weight=1)

        self.btn_tc_dsp = ctk.CTkButton(
            self.tc_dsp_summary_row,
            text="⚙  Transcoder & DSP...",
            width=168,
            height=28,
            corner_radius=8,
            fg_color=BTN_SEC,
            hover_color=BTN_SEC_HOVER,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            command=self._open_transcode_dsp,
        )
        self.btn_tc_dsp.grid(row=0, column=0, sticky="w", padx=(0, 10))
        attach_tooltip(
            self.btn_tc_dsp,
            "Open categorized Transcoder & Mastering DSP settings (Target Format, SDM Order/Dither, Resampler, Gain, Pre-SDM Limiter, Target LUFS, Channel Conditioning, HDCD, and De-Emphasis).",
        )

        tc_pill_frame = ctk.CTkFrame(
            self.tc_dsp_summary_row,
            fg_color=ACCENT_SOFT,
            border_color=BORDER,
            border_width=1,
            corner_radius=12,
        )
        tc_pill_frame.grid(row=0, column=1, sticky="ew")
        self.lbl_tc_dsp_pill = ctk.CTkLabel(
            tc_pill_frame,
            textvariable=self.var_tc_dsp_pill,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            text_color=BADGE_FG,
            anchor="w",
        )
        self.lbl_tc_dsp_pill.pack(fill="x", padx=10, pady=4)
        self._tc_pill_tip_objs = attach_tooltip(
            [tc_pill_frame, self.lbl_tc_dsp_pill],
            "Active Transcoder & Mastering DSP settings. Click 'Transcoder & DSP...' to configure.",
        )

        # Row 2: Progress bar + action buttons
        act_row = ctk.CTkFrame(out_card, fg_color="transparent")
        act_row.grid(row=2, column=0, sticky="ew", padx=16, pady=(2, 4))
        act_row.columnconfigure(0, weight=1)

        self.tc_progress = ctk.CTkProgressBar(act_row, height=12, progress_color=ACCENT)
        self.tc_progress.set(0.0)
        self.tc_progress.grid(row=0, column=0, sticky="ew", padx=(0, 12))

        self.btn_tc_burn_cd = ctk.CTkButton(
            act_row, text="Send to Burn Disc", width=128, height=34, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, font=ctk.CTkFont(size=12, weight="bold"),
            state="disabled", command=self._tc_send_to_burn_disc,
        )
        self.btn_tc_burn_cd.grid(row=0, column=1, padx=(0, 8))

        self.btn_tc_open_out = ctk.CTkButton(
            act_row, text="Open Folder", width=98, height=34, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, font=ctk.CTkFont(size=12),
            command=self._tc_open_outdir,
        )
        self.btn_tc_open_out.grid(row=0, column=2, padx=(0, 8))

        self.btn_tc_cancel = ctk.CTkButton(
            act_row, text="Cancel", width=80, height=34, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, font=ctk.CTkFont(size=12),
            state="disabled", command=self._tc_cancel,
        )
        self.btn_tc_cancel.grid(row=0, column=3, padx=(0, 8))

        self.btn_tc_start = ctk.CTkButton(
            act_row, text="Transcode to DSD64", width=174, height=34, corner_radius=8,
            fg_color=ACCENT, hover_color=ACCENT_HOVER,
            font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            command=self._tc_start,
        )
        self.btn_tc_start.grid(row=0, column=4)

        # Row 3: Status line
        ctk.CTkLabel(
            out_card, textvariable=self.var_tc_status, font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_MUTED, anchor="w",
        ).grid(row=3, column=0, sticky="ew", padx=16, pady=(0, 10))

        self._refresh_transcode_tree()
        self._update_tc_dsp_pill()
        return page

    def _open_transcode_dsp(self):
        TranscodeDspDialog(self, self)
        self._update_tc_dsp_pill()

    def _tc_send_to_burn_disc(self):
        target = getattr(self, "last_tc_cd_cue", "") or self.var_tc_outdir.get().strip()
        if target and os.path.exists(target):
            self._open_burn_dialog(mode="audio_cd", source_path=target)
        else:
            self._open_burn_dialog(mode="audio_cd")

    def _update_tc_dsp_pill(self):
        if not hasattr(self, "var_tc_dsp_pill"):
            return
        fmt_key = TC_FMT_GUI_MAP.get(self.var_tc_fmt.get(), "dsf")
        if fmt_key == "cd_redbook":
            cd_g = self.var_tc_cd_gain.get() if hasattr(self, "var_tc_cd_gain") else "+6 dB (SACD Ref)"
            cd_d = self.var_tc_cd_dither.get() if hasattr(self, "var_tc_cd_dither") else "TPDF"
            cd_cg = self.var_tc_cd_clip_guard.get() if hasattr(self, "var_tc_cd_clip_guard") else "Auto-Safe Gain (-0.1 dBTP)"
            parts = ["Audio CD 16b/44.1k + CUE", f"Gain {cd_g.replace(' (SACD Ref)', '')}", cd_d, cd_cg.split(" (")[0]]
            summary = " • ".join(parts)
            tip = f"Active Red Book Audio CD settings:\n{summary}\n\nClick 'Transcoder & DSP...' to edit."
            if hasattr(self, "btn_tc_start"):
                self.btn_tc_start.configure(text="Export Audio CD + CUE")
        else:
            fmt_short = "DSF" if fmt_key == "dsf" else "WV"
            sdm_short = self.var_tc_sdm_order.get().replace(" CRFB", "").replace("Custom JSON...", "Custom JSON")
            parts = [fmt_short, sdm_short, self.var_tc_sdm_dither.get(), self.var_tc_dsd_preset.get()]
            gain = self.var_tc_gain.get()
            if gain != "0 dB":
                parts.append(f"Gain {gain}")
            lufs = self.var_tc_target_lufs.get()
            if lufs != "Off":
                parts.append(lufs)
            lim = self.var_tc_pre_sdm_limiter.get()
            if lim != "Off":
                parts.append(lim)
            if self.var_tc_hdcd.get() != "Off":
                parts.append(f"HDCD: {self.var_tc_hdcd.get()}")
            if self.var_tc_deemph.get() != "Off":
                parts.append(f"De-Emph: {self.var_tc_deemph.get()}")
            if self.var_tc_dc_block.get():
                parts.append("DC Block")
            if self.var_tc_phase_invert.get():
                parts.append("Invert Ø")
            if self.var_tc_ch_map.get() != "Default Layout":
                parts.append(self.var_tc_ch_map.get())
            summary = " • ".join(parts)
            tip = f"Active Transcoder & Mastering DSP settings:\n{summary}\n\nClick 'Transcoder & DSP...' to edit."
            if hasattr(self, "btn_tc_start"):
                self.btn_tc_start.configure(text="Transcode to DSD64")
        self.var_tc_dsp_pill.set(summary)
        for obj in getattr(self, "_tc_pill_tip_objs", ()):
            obj.set_text(tip)

    def _on_tc_sdm_order_change(self, val: str):
        if val == "Custom JSON...":
            p = filedialog.askopenfilename(
                title="Load Custom SDM JSON Coefficients Profile",
                filetypes=[("SDM JSON Profile (*.json)", "*.json"), ("All Files", "*.*")],
            )
            if p:
                try:
                    prof = load_sdm_profile(p)
                    self.tc_custom_sdm_profile = prof
                    self.custom_sdm_profile = prof
                    self.var_custom_sdm_path.set(p)
                    self.settings["custom_sdm_profile"] = p
                    save_settings(self.settings)
                    self.var_tc_status.set(f"Loaded custom {prof['order']}-order SDM profile: {prof['name']}")
                except Exception as exc:
                    messagebox.showerror("Invalid SDM Profile", str(exc))
                    self.var_tc_sdm_order.set("7th-Order CRFB")
            elif getattr(self, "tc_custom_sdm_profile", None) is None and getattr(self, "custom_sdm_profile", None) is None:
                self.var_tc_sdm_order.set("7th-Order CRFB")

    def _tc_append_paths(self, paths: List[str]):
        if self.transcoding:
            return
        existing = {item["path"] for item in self.transcode_items}
        added = 0
        allowed_exts = SUPPORTED_AUDIO_EXTS + (".iso",)
        for raw_p in paths:
            p = os.path.abspath(raw_p)
            if os.path.isdir(p):
                for root, _dirs, files in os.walk(p):
                    for fn in sorted(files):
                        fp = os.path.abspath(os.path.join(root, fn))
                        ext = os.path.splitext(fp)[1].lower()
                        if ext in SUPPORTED_AUDIO_EXTS and fp not in existing:
                            try:
                                trk = probe_dsd_track(fp)
                                self.transcode_items.append({
                                    "path": fp,
                                    "title": trk.title or os.path.basename(fp),
                                    "rate": f"{trk.sample_rate:,} Hz",
                                    "channels": _fmt_channels(trk.channels),
                                    "duration": _fmt_duration(trk.duration_seconds),
                                    "fmt": f"{os.path.splitext(fp)[1].lstrip('.').upper()}  •  {os.path.dirname(fp)}",
                                })
                                existing.add(fp)
                                added += 1
                            except Exception:
                                pass
            elif os.path.isfile(p):
                ext = os.path.splitext(p)[1].lower()
                if ext == ".iso" and p not in existing:
                    try:
                        disc = inspect_sacd_iso(p)
                        a0 = disc.areas[0] if disc.areas else None
                        dur = sum(t.duration_sec for t in a0.tracks) if a0 else 0.0
                        self.transcode_items.append({
                            "path": p,
                            "title": disc.album_title or os.path.basename(p),
                            "rate": "2,822,400 Hz" if a0 else "SACD ISO",
                            "channels": _fmt_channels(a0.channels) if a0 else "—",
                            "duration": _fmt_duration(dur),
                            "fmt": f"SACD ISO  •  {os.path.dirname(p)}",
                        })
                        existing.add(p)
                        added += 1
                    except Exception as exc:
                        messagebox.showwarning("Invalid SACD ISO", f"Could not inspect {os.path.basename(p)}:\n{exc}")
                elif ext in allowed_exts and p not in existing:
                    try:
                        trk = probe_dsd_track(p)
                        self.transcode_items.append({
                            "path": p,
                            "title": trk.title or os.path.basename(p),
                            "rate": f"{trk.sample_rate:,} Hz",
                            "channels": _fmt_channels(trk.channels),
                            "duration": _fmt_duration(trk.duration_seconds),
                            "fmt": f"{ext.lstrip('.').upper()}  •  {os.path.dirname(p)}",
                        })
                        existing.add(p)
                        added += 1
                    except Exception as exc:
                        messagebox.showwarning("Unsupported Audio File", f"Could not probe {os.path.basename(p)}:\n{exc}")
        if added:
            self._refresh_transcode_tree()
            self.var_tc_status.set(f"Queued {added} file(s) for transcoding / CD export.")

    def _tc_add_files(self):
        if self.transcoding:
            return
        paths = filedialog.askopenfilenames(
            title="Select DSD128+, Hi-Res PCM, or SACD ISO Files",
            filetypes=[
                ("Audio & SACD ISO Files", "*.dsf *.dff *.wv *.flac *.wav *.aiff *.aif *.m4a *.ape *.ofr *.iso"),
                ("All Files", "*.*"),
            ],
        )
        if paths:
            self._tc_append_paths(list(paths))

    def _tc_add_folder(self):
        if self.transcoding:
            return
        folder = filedialog.askdirectory(title="Select Folder Containing Audio Files")
        if folder:
            self._tc_append_paths([folder])

    def _tc_remove_selected(self):
        if self.transcoding:
            return
        sel = [int(i) for i in self.transcode_tree.selection() if i.isdigit()]
        if not sel:
            return
        for idx in sorted(sel, reverse=True):
            if 0 <= idx < len(self.transcode_items):
                self.transcode_items.pop(idx)
        self._refresh_transcode_tree()

    def _tc_clear_files(self):
        if self.transcoding:
            return
        self.transcode_items.clear()
        self._refresh_transcode_tree()
        self.tc_progress.set(0.0)
        self.var_tc_status.set("Queue cleared.")

    def _refresh_transcode_tree(self):
        self.transcode_tree.delete(*self.transcode_tree.get_children())
        for idx, item in enumerate(self.transcode_items):
            tag = "even" if idx % 2 else "odd"
            self.transcode_tree.insert(
                "",
                "end",
                iid=str(idx),
                tags=(tag,),
                values=(
                    f"{idx + 1:02d}",
                    item["title"],
                    item["rate"],
                    item["channels"],
                    item["duration"],
                    item["fmt"],
                ),
            )
        self.var_tc_count.set(f"{len(self.transcode_items)} file(s) queued")

    def _tc_browse_outdir(self):
        folder = filedialog.askdirectory(title="Select Output Folder for Transcoded Files")
        if folder:
            self.var_tc_outdir.set(folder)

    def _tc_open_outdir(self):
        out_dir = self.var_tc_outdir.get().strip()
        if not out_dir and self.transcode_items:
            out_dir = os.path.dirname(self.transcode_items[0]["path"])
        if out_dir and os.path.isdir(out_dir):
            _open_folder_in_explorer(out_dir)

    def _tc_cancel(self):
        self.transcode_cancel.set()
        self.var_tc_status.set("Cancelling after current operation completes...")

    def _tc_start(self):
        if self.transcoding:
            return
        if not self.transcode_items:
            messagebox.showinfo("No Files Queued", "Add one or more DSD128+, hi-res PCM, or SACD ISO files first.")
            return

        fmt = TC_FMT_GUI_MAP.get(self.var_tc_fmt.get(), "dsf")
        out_dir = self.var_tc_outdir.get().strip()
        if fmt == "cd_redbook":
            paths = [x["path"] for x in self.transcode_items]
            eff_out = out_dir or os.path.join(os.path.dirname(paths[0]), "RedBook_Audio_CD")

            def _parse_dur(val: str) -> float:
                parts = [p.strip() for p in str(val or "").split(":")]
                try:
                    nums = [float(p) for p in parts]
                    if len(nums) == 3:
                        return nums[0] * 3600.0 + nums[1] * 60.0 + nums[2]
                    if len(nums) == 2:
                        return nums[0] * 60.0 + nums[1]
                    return nums[0] if nums else 0.0
                except ValueError:
                    return 0.0

            durs = [_parse_dur(x.get("duration", "0:00")) for x in self.transcode_items]
            est_out, est_tmp = estimate_cd_export_bytes(sum(durs), max(durs, default=0.0))
            dcheck = check_disk_space(eff_out, est_out, est_tmp)
            if not dcheck.ok:
                if not messagebox.askyesno("Low Disk Space Warning", f"{dcheck.message}\n\nContinue CD export anyway?"):
                    return

            os.makedirs(eff_out, exist_ok=True)
            cd_gain = CD_GAIN_GUI_MAP.get(self.var_tc_cd_gain.get(), 6.0)
            cd_dither = CD_DITHER_GUI_MAP.get(self.var_tc_cd_dither.get(), "tpdf")
            cd_cg = CD_CLIP_GUARD_GUI_MAP.get(self.var_tc_cd_clip_guard.get(), "auto_safe")

            self.transcoding = True
            self.transcode_cancel.clear()
            self.btn_tc_start.configure(state="disabled")
            self.btn_tc_cancel.configure(state="normal")
            self.btn_tc_burn_cd.configure(state="disabled")
            self.tc_progress.set(0.0)
            self.var_tc_status.set("Exporting Red Book Audio CD (16-bit / 44.1 kHz + CUE)...")

            def cd_worker():
                try:
                    res = export_files_to_redbook_cd(
                        paths=paths,
                        output_dir=eff_out,
                        gain_db=cd_gain,
                        dither_mode=cd_dither,
                        clip_guard=cd_cg,
                        generate_cue=True,
                        progress_cb=lambda i, tot, msg: (
                            lambda f: self.after(
                                0,
                                lambda fr=f, p=int(round(f * 100.0)), m=msg: (
                                    self.tc_progress.set(fr),
                                    self.var_tc_status.set(f"{p}% — {m}"),
                                ),
                            )
                        )(max(0.0, min(1.0, float(i) / max(1.0, float(tot))))),
                        cancel_event=self.transcode_cancel,
                    )
                    cue_p = str(res.get("cue_path") or eff_out)
                    cnt = len(res.get("wav_files", []))
                    self.after(
                        0,
                        lambda cp=cue_p, n=cnt, edb=res.get("effective_gain_db", 0.0): (
                            setattr(self, "last_tc_cd_cue", cp),
                            self.btn_tc_burn_cd.configure(state="normal"),
                            self.tc_progress.set(1.0),
                            self.var_tc_status.set(f"Exported {n} Red Book CD track(s) ({edb:+.2f} dB) + CUE to {eff_out}"),
                        ),
                    )
                except Exception as exc:
                    self.after(
                        0,
                        lambda err=str(exc): (
                            self.var_tc_status.set(f"Audio CD export failed: {err}"),
                            messagebox.showerror("Audio CD Export Failed", err),
                        ),
                    )
                finally:
                    self.after(
                        0,
                        lambda: (
                            setattr(self, "transcoding", False),
                            self.btn_tc_start.configure(state="normal"),
                            self.btn_tc_cancel.configure(state="disabled"),
                        ),
                    )

            threading.Thread(target=cd_worker, daemon=True).start()
            return

        ext = f".{fmt}"
        if out_dir:
            os.makedirs(out_dir, exist_ok=True)

        sdm_order = SDM_ORDER_GUI_MAP.get(self.var_tc_sdm_order.get(), "7th")
        custom_prof = getattr(self, "tc_custom_sdm_profile", None) or getattr(self, "custom_sdm_profile", None)
        if sdm_order == "custom" and not custom_prof:
            messagebox.showwarning("Missing Custom Profile", "Please choose a custom SDM JSON profile first.")
            return
        sdm_dither = SDM_DITHER_GUI_MAP.get(self.var_tc_sdm_dither.get(), "tpdf")
        dsd_preset = DSD_PRESET_GUI_MAP.get(self.var_tc_dsd_preset.get(), "archival")
        pre_sdm_limiter = PRE_SDM_LIMITER_GUI_MAP.get(self.var_tc_pre_sdm_limiter.get(), "off")
        target_lufs = TARGET_LUFS_GUI_MAP.get(self.var_tc_target_lufs.get(), None)
        hdcd_mode = HDCD_MODE_GUI_MAP.get(self.var_tc_hdcd.get(), "off")
        deemph_mode = DEEMPH_MODE_GUI_MAP.get(self.var_tc_deemph.get(), "off")
        dc_block = bool(self.var_tc_dc_block.get())
        phase_invert = bool(self.var_tc_phase_invert.get())
        ch_map = CH_MAP_GUI_MAP.get(self.var_tc_ch_map.get(), "default")
        gain_db = TC_GAIN_GUI_MAP.get(self.var_tc_gain.get(), 0.0)
        workers = self._workers()

        items = [dict(x) for x in self.transcode_items]
        self.transcoding = True
        self.transcode_cancel.clear()
        self.btn_tc_start.configure(state="disabled")
        self.btn_tc_cancel.configure(state="normal")
        self.tc_progress.set(0.0)
        self.var_tc_status.set(f"Transcoding 0 / {len(items)} file(s) to DSD64 ({fmt.upper()})...")

        def worker():
            ok_count = 0
            try:
                total = len(items)
                for idx, item in enumerate(items):
                    if self.transcode_cancel.is_set():
                        self.after(0, lambda: self.var_tc_status.set(f"Transcode cancelled ({ok_count}/{total} completed)."))
                        return
                    src_p = item["path"]
                    base = os.path.splitext(os.path.basename(src_p))[0]
                    dst_dir = out_dir or os.path.dirname(src_p)
                    out_p = os.path.join(dst_dir, f"{base}_dsd64{ext}")
                    if os.path.abspath(out_p) == os.path.abspath(src_p):
                        out_p = os.path.join(dst_dir, f"{base}_dsd64_out{ext}")
                    self.after(
                        0,
                        lambda i=idx, tot=total, nm=os.path.basename(src_p): (
                            self.tc_progress.set(i / max(1, tot)),
                            self.var_tc_status.set(f"{int(round((i / max(1, tot)) * 100.0))}% — Transcoding ({i + 1}/{tot}): {nm}"),
                        ),
                    )
                    transcode_high_dsd_to_file(
                        src_p,
                        out_p,
                        fmt=fmt,
                        sdm_order=sdm_order,
                        sdm_dither=sdm_dither,
                        dsd_preset=dsd_preset,
                        custom_profile=custom_prof if sdm_order == "custom" else None,
                        workers=workers,
                        dc_block=dc_block,
                        phase_invert=phase_invert,
                        channel_map=ch_map,
                        pre_sdm_limiter=pre_sdm_limiter,
                        hdcd_mode=hdcd_mode,
                        deemphasis_mode=deemph_mode,
                        gain_db=gain_db,
                        target_lufs=target_lufs,
                    )
                    ok_count += 1
                    self.after(
                        0,
                        lambda done_c=ok_count, tot=total: (
                            self.tc_progress.set(done_c / max(1, tot)),
                            self.var_tc_status.set(f"{int(round((done_c / max(1, tot)) * 100.0))}% — Completed {done_c}/{tot} file(s)"),
                        ),
                    )
                self.after(
                    0,
                    lambda tot=total: self.var_tc_status.set(f"100% — Completed {tot} / {tot} DSD64 file(s)!"),
                )
            except Exception as exc:
                self.after(
                    0,
                    lambda err=str(exc): (
                        self.var_tc_status.set(f"Transcode failed: {err}"),
                        messagebox.showerror("Transcode Failed", err),
                    ),
                )
            finally:
                def _done():
                    self.transcoding = False
                    self.btn_tc_start.configure(state="normal")
                    self.btn_tc_cancel.configure(state="disabled")
                self.after(0, _done)

        threading.Thread(target=worker, daemon=True).start()

    def _tc_move_selected(self, delta: int):
        if self.transcoding:
            return
        sel = sorted((int(i) for i in self.transcode_tree.selection() if i.isdigit()))
        if not sel:
            return
        items = self.transcode_items
        new_sel = []
        if delta < 0:
            for idx in sel:
                if idx > 0 and (idx - 1) not in new_sel:
                    items[idx - 1], items[idx] = items[idx], items[idx - 1]
                    new_sel.append(idx - 1)
                else:
                    new_sel.append(idx)
        else:
            for idx in reversed(sel):
                if idx < len(items) - 1 and (idx + 1) not in new_sel:
                    items[idx + 1], items[idx] = items[idx], items[idx + 1]
                    new_sel.append(idx + 1)
                else:
                    new_sel.append(idx)
        self._refresh_transcode_tree()
        self.transcode_tree.selection_set([str(i) for i in sorted(new_sel)])
