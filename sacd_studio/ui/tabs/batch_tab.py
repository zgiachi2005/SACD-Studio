"""Batch Queue & Watch Folder workspace tab mixin."""

import json
import os
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import List

import customtkinter as ctk

from sacd_studio.core.disk_check import load_batch_checkpoint, save_batch_checkpoint
from sacd_studio.core.dsd_reader import DsdTrack, probe_cue_tracks, probe_dsd_track, transcode_high_dsd_to_file
from sacd_studio.core.progress import ProgressTracker
from sacd_studio.core.sacd_builder import BuildCancelledError, build_sacd_iso
from sacd_studio.core.sacd_editor import convert_2064_to_2048_iso
from sacd_studio.core.sacd_extractor import (
    DEFAULT_FILENAME_TEMPLATE,
    ExtractCancelledError,
    extract_sacd_tracks,
    inspect_sacd_iso,
)
from sacd_studio.core.sacd_reauthor import reauthor_sacd_iso
from sacd_studio.dsp.loudness import generate_album_dr_report
from sacd_studio.services.tools_manager import save_settings
from sacd_studio.services.watch_folder import WatchFolderService
from sacd_studio.ui.dialogs import BatchOptionsDialog, attach_tooltip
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
    BatchJob,
    CH_MAP_GUI_MAP,
    DOWNMIX_GUI_MAP,
    DSD_PRESET_GUI_MAP,
    EXPERT_EXT_FMTS,
    EXT_FMT_MAP,
    OK_GREEN,
    PCM_GAIN_MAP,
    PCM_LIMITER_MAP,
    PCM_LPF_MAP,
    PCM_RATE_MAP,
    SDM_ORDER_GUI_MAP,
    SUPPORTED_AUDIO_EXTS,
    SUPPORTED_INPUT_EXTS,
    TEXT_DANGER,
    TEXT_MAIN,
    TEXT_MUTED,
)


class BatchTabMixin:
    """Unattended Batch Queue and Watch Folder management tab."""

    def _build_batch_view(self, parent) -> ctk.CTkFrame:
        page = ctk.CTkFrame(parent, fg_color="transparent")
        page.columnconfigure(0, weight=1)
        page.rowconfigure(2, weight=1)

        header = ctk.CTkFrame(page, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=20, pady=(16, 10))
        header.columnconfigure(0, weight=1)
        ctk.CTkLabel(
            header, text="Batch Queue & Watch Folder", font=ctk.CTkFont(family="Segoe UI", size=20, weight="bold"), text_color=TEXT_MAIN
        ).grid(row=0, column=0, sticky="w")
        q_io = ctk.CTkFrame(header, fg_color="transparent")
        q_io.grid(row=0, column=1, sticky="e")
        ctk.CTkButton(
            q_io, text="Load Queue...", width=104, height=30, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, font=ctk.CTkFont(family="Segoe UI", size=11),
            command=self._load_batch_queue,
        ).pack(side="left", padx=(0, 6))
        ctk.CTkButton(
            q_io, text="Save Queue...", width=104, height=30, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, font=ctk.CTkFont(family="Segoe UI", size=11),
            command=self._save_batch_queue,
        ).pack(side="left")

        # Options Card
        opt_card = ctk.CTkFrame(page, fg_color=BG_CARD, border_color=BORDER, border_width=1, corner_radius=12)
        opt_card.grid(row=1, column=0, sticky="ew", padx=20, pady=(0, 12))
        opt_card.columnconfigure(0, weight=1)

        orow1 = ctk.CTkFrame(opt_card, fg_color="transparent")
        orow1.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 6))
        ctk.CTkButton(
            orow1, text="+ Album", width=92, height=30, corner_radius=8,
            fg_color=ACCENT, hover_color=ACCENT_HOVER, font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            command=self._batch_add_author_folder,
        ).pack(side="left", padx=(0, 5))
        ctk.CTkButton(
            orow1, text="+ Multi-Album", width=102, height=30, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, font=ctk.CTkFont(family="Segoe UI", size=11),
            command=self._batch_add_parent_folder,
        ).pack(side="left", padx=(0, 5))
        ctk.CTkButton(
            orow1, text="+ Extract ISOs", width=102, height=30, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, font=ctk.CTkFont(family="Segoe UI", size=11),
            command=self._batch_add_extract_isos,
        ).pack(side="left", padx=(0, 5))
        ctk.CTkButton(
            orow1, text="+ Shrink ISOs", width=98, height=30, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, font=ctk.CTkFont(family="Segoe UI", size=11),
            command=self._batch_add_shrink_isos,
        ).pack(side="left", padx=(0, 5))
        ctk.CTkButton(
            orow1, text="+ 2064→2048", width=96, height=30, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, font=ctk.CTkFont(family="Segoe UI", size=11),
            command=self._batch_add_2064_isos,
        ).pack(side="left", padx=(0, 5))
        ctk.CTkButton(
            orow1, text="+ DSD128+", width=86, height=30, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, text_color=BADGE_FG,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            command=self._batch_add_transcode_files,
        ).pack(side="left", padx=(0, 5))
        self.btn_batch_dr_meter = ctk.CTkButton(
            orow1, text="+ DR Meter ▾", width=98, height=30, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, text_color=BADGE_FG,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            command=self._batch_add_dr_meter_menu,
        )
        self.btn_batch_dr_meter.pack(side="left", padx=(0, 6))
        attach_tooltip(
            self.btn_batch_dr_meter,
            "Queue album folders, multi-album parent folders, or SACD ISOs for Batch TT-DR14 analysis and .txt report export.",
        )

        ctk.CTkButton(
            orow1, text="Remove", width=62, height=30, corner_radius=8,
            fg_color=BTN_DANGER, hover_color=BTN_DANGER_HOVER, text_color=TEXT_DANGER,
            font=ctk.CTkFont(family="Segoe UI", size=11), command=self._batch_remove_selected,
        ).pack(side="right")
        ctk.CTkButton(
            orow1, text="Clear All", width=64, height=30, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, text_color=TEXT_MUTED,
            font=ctk.CTkFont(family="Segoe UI", size=11), command=self._batch_clear_all,
        ).pack(side="right", padx=(0, 5))
        ctk.CTkButton(
            orow1, text="Clear Done", width=72, height=30, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, text_color=TEXT_MUTED,
            font=ctk.CTkFont(family="Segoe UI", size=11), command=self._batch_clear_done,
        ).pack(side="right", padx=(0, 5))
        ctk.CTkButton(
            orow1, text="↓", width=30, height=30, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"), command=lambda: self._batch_move_selected(1),
        ).pack(side="right", padx=(0, 5))
        ctk.CTkButton(
            orow1, text="↑", width=30, height=30, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"), command=lambda: self._batch_move_selected(-1),
        ).pack(side="right", padx=(0, 4))

        self.batch_opts_summary_row = ctk.CTkFrame(opt_card, fg_color="transparent")
        self.batch_opts_summary_row.grid(row=1, column=0, sticky="ew", padx=14, pady=(2, 6))
        self.batch_opts_summary_row.columnconfigure(1, weight=1)

        self.btn_batch_opts = ctk.CTkButton(
            self.batch_opts_summary_row,
            text="⚙  Batch Job Settings...",
            width=168,
            height=28,
            corner_radius=8,
            fg_color=BTN_SEC,
            hover_color=BTN_SEC_HOVER,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            command=self._open_batch_options,
        )
        self.btn_batch_opts.grid(row=0, column=0, sticky="w", padx=(0, 10))
        attach_tooltip(
            self.btn_batch_opts,
            "Open categorized Batch Queue settings (Authoring DST/SDM/Resampler, Shrink Mode, Extraction Format/Area/Rate/Gain/LPF/Clip Guard, ReplayGain, and CUE).",
        )

        batch_pill_frame = ctk.CTkFrame(
            self.batch_opts_summary_row,
            fg_color=ACCENT_SOFT,
            border_color=BORDER,
            border_width=1,
            corner_radius=12,
        )
        batch_pill_frame.grid(row=0, column=1, sticky="ew")
        self.lbl_batch_pill = ctk.CTkLabel(
            batch_pill_frame,
            textvariable=self.var_batch_pill,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            text_color=BADGE_FG,
            anchor="w",
        )
        self.lbl_batch_pill.pack(fill="x", padx=10, pady=4)
        self._batch_pill_tip_objs = attach_tooltip(
            [batch_pill_frame, self.lbl_batch_pill],
            "Active Batch Queue settings. Click 'Batch Job Settings...' to configure.",
        )

        orow3 = ctk.CTkFrame(opt_card, fg_color="transparent")
        orow3.grid(row=2, column=0, sticky="ew", padx=14, pady=(0, 10))
        orow3.columnconfigure(1, weight=1)
        ctk.CTkLabel(orow3, text="Watch Folder:", font=ctk.CTkFont(family="Segoe UI", size=11), text_color=TEXT_MUTED).grid(row=0, column=0, padx=(0, 6))
        ctk.CTkEntry(
            orow3, textvariable=self.var_watch_dir, placeholder_text="Optional auto-ingest folder for new ISOs / albums...",
            height=26, corner_radius=6, fg_color=BG_INPUT, border_color=BORDER, text_color=TEXT_MAIN,
        ).grid(row=0, column=1, sticky="ew", padx=(0, 6))
        ctk.CTkButton(
            orow3, text="Browse", width=68, height=26, corner_radius=6,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, font=ctk.CTkFont(family="Segoe UI", size=11),
            command=self._browse_watch_dir,
        ).grid(row=0, column=2, padx=(0, 10))
        self.sw_watch_active = ctk.CTkSwitch(
            orow3, text="Watch Active", variable=self.var_watch_active,
            command=self._toggle_watch_folder, progress_color=OK_GREEN, button_color=TEXT_MAIN,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"), text_color=TEXT_MUTED,
        )
        self.sw_watch_active.grid(row=0, column=3)

        # Queue Table Card
        q_card = ctk.CTkFrame(page, fg_color=BG_CARD, border_color=BORDER, border_width=1, corner_radius=12)
        q_card.grid(row=2, column=0, sticky="nsew", padx=20, pady=(0, 12))
        q_card.columnconfigure(0, weight=1)
        q_card.rowconfigure(0, weight=1)

        qwrap = ctk.CTkFrame(q_card, fg_color=BG_TABLE, corner_radius=8, border_width=1, border_color=BORDER)
        qwrap.grid(row=0, column=0, sticky="nsew", padx=14, pady=14)
        qwrap.columnconfigure(0, weight=1)
        qwrap.rowconfigure(0, weight=1)

        qcols = ("num", "type", "source", "output", "opts", "status")
        self.batch_tree = ttk.Treeview(qwrap, columns=qcols, show="headings", selectmode="extended", style="Studio.Treeview")
        for cid, heading, w, anc, st in [
            ("num", "#", 38, "center", False),
            ("type", "Job", 84, "center", False),
            ("source", "Source", 240, "w", True),
            ("output", "Output Target", 240, "w", True),
            ("opts", "Options", 190, "w", False),
            ("status", "Status", 140, "w", False),
        ]:
            self.batch_tree.heading(cid, text=heading)
            self.batch_tree.column(cid, width=w, anchor=anc, stretch=st)
        self.batch_tree.tag_configure("odd", background=BG_TABLE)
        self.batch_tree.tag_configure("even", background=BG_TABLE_ALT)

        qvsb = ttk.Scrollbar(qwrap, orient="vertical", command=self.batch_tree.yview, style="Studio.Vertical.TScrollbar")
        self.batch_tree.configure(yscrollcommand=qvsb.set)
        self.batch_tree.grid(row=0, column=0, sticky="nsew", padx=(2, 0), pady=2)
        qvsb.grid(row=0, column=1, sticky="ns", pady=2, padx=(0, 2))

        # Bottom Controls Card
        bfoot = ctk.CTkFrame(page, fg_color=BG_CARD, border_color=BORDER, border_width=1, corner_radius=12)
        bfoot.grid(row=3, column=0, sticky="ew", padx=20, pady=(0, 18))
        bfoot.columnconfigure(0, weight=1)

        brow = ctk.CTkFrame(bfoot, fg_color="transparent")
        brow.grid(row=0, column=0, sticky="ew", padx=16, pady=(14, 6))
        brow.columnconfigure(0, weight=1)

        self.batch_progress = ctk.CTkProgressBar(brow, height=10, corner_radius=5, fg_color=BG_INPUT, progress_color=ACCENT)
        self.batch_progress.set(0)
        self.batch_progress.grid(row=0, column=0, sticky="ew", padx=(0, 10))

        self.btn_batch_cancel = ctk.CTkButton(
            brow, text="Cancel", width=76, height=34, corner_radius=8, state="disabled",
            fg_color=BTN_DANGER, hover_color=BTN_DANGER_HOVER, text_color=TEXT_DANGER,
            font=ctk.CTkFont(family="Segoe UI", size=12), command=self._cancel_batch_queue,
        )
        self.btn_batch_cancel.grid(row=0, column=1, padx=(0, 6))

        self.btn_batch_start = ctk.CTkButton(
            brow, text="Start Batch Queue", width=152, height=34, corner_radius=8,
            fg_color=ACCENT, hover_color=ACCENT_HOVER, font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            command=self._start_batch_queue,
        )
        self.btn_batch_start.grid(row=0, column=2)

        ctk.CTkLabel(
            bfoot, textvariable=self.var_batch_status, font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_MUTED, anchor="w",
        ).grid(row=1, column=0, sticky="ew", padx=16, pady=(0, 12))

        self._update_batch_pill()
        return page

    def _open_batch_options(self):
        BatchOptionsDialog(self, self)
        self._update_batch_pill()

    def _update_batch_pill(self):
        if not hasattr(self, "var_batch_pill"):
            return
        dst_lbl = "DST" if self.var_batch_dst.get() else "Plain DSD"
        sdm_short = self.var_batch_sdm.get().replace(" CRFB", "")
        fmt = self.var_batch_fmt.get()
        fmt_short = "DSF" if "DSF" in fmt else ("DFF" if "DFF" in fmt else fmt.split(" ")[0])
        parts = [
            f"Author: {dst_lbl} / {sdm_short}",
            f"Shrink: {self.var_batch_shrink.get()}",
            f"Extract: {fmt_short} ({self.var_batch_area.get()}, {self.var_batch_rate.get()}, {self.var_batch_gain.get()})",
        ]
        if self.var_batch_rg.get():
            parts.append("RG+DR")
        if self.var_batch_cue.get():
            parts.append("CUE")
        summary = " • ".join(parts)
        self.var_batch_pill.set(summary)
        tip = f"Active Batch Queue settings:\n{summary}\n\nClick 'Batch Job Settings...' to edit."
        for obj in getattr(self, "_batch_pill_tip_objs", ()):
            obj.set_text(tip)

    def _enqueue_author_folder(self, folder: str):
        folder = os.path.normpath(folder)
        out_iso = os.path.join(os.path.dirname(folder), f"{os.path.basename(folder)}.iso")
        use_dst = self.var_batch_dst.get()
        sdm_order = SDM_ORDER_GUI_MAP.get(self.var_batch_sdm.get(), "5th")
        dsd_preset = DSD_PRESET_GUI_MAP.get(self.var_batch_preset.get(), "balanced")
        self.batch_jobs.append(
            BatchJob(
                job_type="author",
                source=folder,
                output=out_iso,
                options={
                    "use_dst": use_dst,
                    "sdm_order": sdm_order,
                    "dsd_preset": dsd_preset,
                    "gapless": True,
                },
            )
        )

    def _enqueue_extract_iso(self, iso_path: str):
        out_dir = os.path.splitext(iso_path)[0] + "_extracted"
        fmt = EXT_FMT_MAP.get(self.var_batch_fmt.get(), "dsf")
        area_pref = self.var_batch_area.get().lower()
        rate = 352800 if fmt == "dxd" else PCM_RATE_MAP.get(self.var_batch_rate.get(), 88200)
        gain_db = PCM_GAIN_MAP.get(self.var_batch_gain.get(), 0.0)
        lpf_hz = PCM_LPF_MAP.get(self.var_batch_lpf.get(), None)
        limiter_mode = PCM_LIMITER_MAP.get(self.var_batch_limiter.get(), "off")
        write_rg = bool(self.var_batch_rg.get())
        gen_cue = self.var_batch_cue.get()
        tpl = self.var_ext_template.get().strip() or DEFAULT_FILENAME_TEMPLATE
        downmix_mode = DOWNMIX_GUI_MAP.get(self.var_ext_downmix.get(), "off")
        dc_block = bool(self.var_ext_dc_block.get())
        phase_invert = bool(self.var_ext_phase_invert.get())
        channel_map = CH_MAP_GUI_MAP.get(self.var_ext_ch_map.get(), "default")
        self.batch_jobs.append(
            BatchJob(
                job_type="extract",
                source=iso_path,
                output=out_dir,
                options={
                    "fmt": fmt,
                    "area": area_pref,
                    "pcm_rate": rate,
                    "pcm_gain_db": gain_db,
                    "pcm_lpf_hz": lpf_hz,
                    "limiter_mode": limiter_mode,
                    "write_replaygain": write_rg,
                    "generate_cue": gen_cue,
                    "filename_template": tpl,
                    "downmix_mode": downmix_mode,
                    "dc_block": dc_block,
                    "phase_invert": phase_invert,
                    "channel_map": channel_map,
                },
            )
        )

    def _enqueue_shrink_iso(self, iso_path: str):
        mode = self.var_batch_shrink.get()
        keep_stereo = True
        keep_mch = True
        use_dst = True
        suffix = "_dst"
        if mode == "Stereo Only":
            keep_mch = False
            suffix = "_stereo"
        elif mode == "MCH Only":
            keep_stereo = False
            suffix = "_mch"
        out_iso = os.path.splitext(iso_path)[0] + f"{suffix}.iso"
        self.batch_jobs.append(
            BatchJob(
                job_type="shrink",
                source=iso_path,
                output=out_iso,
                options={"keep_stereo": keep_stereo, "keep_mch": keep_mch, "use_dst": use_dst, "mode": mode},
            )
        )

    def _enqueue_2064_iso(self, iso_path: str):
        out_iso = os.path.splitext(iso_path)[0] + "_2048.iso"
        self.batch_jobs.append(
            BatchJob(
                job_type="clean2048",
                source=iso_path,
                output=out_iso,
                options={"mode": "2064B -> 2048B"},
            )
        )

    def _save_batch_queue(self):
        path = filedialog.asksaveasfilename(
            title="Save Batch Queue As",
            defaultextension=".sacdbatch",
            filetypes=[("SACD Batch Queue (*.sacdbatch)", "*.sacdbatch"), ("JSON (*.json)", "*.json")],
        )
        if not path:
            return
        save_batch_checkpoint(path, self.batch_jobs)
        self.var_batch_status.set(f"Saved checkpoint ({len(self.batch_jobs)} job(s)) to {os.path.basename(path)}.")

    def _load_batch_queue(self):
        if self.batch_running:
            return
        path = filedialog.askopenfilename(
            title="Load Saved Batch Queue",
            filetypes=[("SACD Batch Queue (*.sacdbatch)", "*.sacdbatch"), ("JSON (*.json)", "*.json")],
        )
        if path:
            self._load_batch_queue_from(path)

    def _load_batch_queue_from(self, path: str):
        try:
            with open(path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                items = load_batch_checkpoint(path)
            elif isinstance(raw, list):
                items = raw
            else:
                raise ValueError("Invalid .sacdbatch format (expected a JSON object or list).")
            jobs: List[BatchJob] = []
            for item in items:
                status = str(item.get("status", "Pending"))
                if status == "Running...":
                    status = "Pending"
                jobs.append(
                    BatchJob(
                        job_type=str(item["job_type"]),
                        source=str(item["source"]),
                        output=str(item["output"]),
                        options=dict(item.get("options") or {}),
                        status=status,
                    )
                )
            done_n = sum(1 for j in jobs if j.status.startswith("Done"))
            self.batch_jobs = jobs
            self._refresh_batch_tree()
            suffix = f" ({done_n} done — will skip on resume)" if done_n else ""
            self.var_batch_status.set(f"Loaded {len(jobs)} job(s) from {os.path.basename(path)}{suffix}.")
        except Exception as exc:
            messagebox.showerror("Batch Queue Load Failed", str(exc))

    def _batch_add_author_folder(self):
        folder = filedialog.askdirectory(title="Select Album Folder to Author")
        if folder:
            self._enqueue_author_folder(folder)
            self._refresh_batch_tree()
            self.var_batch_status.set(f"Queued album folder: {os.path.basename(folder)}")

    def _batch_add_parent_folder(self):
        parent = filedialog.askdirectory(title="Select Parent Folder Containing Multiple Album Subfolders")
        if not parent:
            return
        added = 0
        for name in sorted(os.listdir(parent)):
            sub = os.path.join(parent, name)
            if os.path.isdir(sub):
                has_audio = any(
                    os.path.splitext(f)[1].lower() in SUPPORTED_INPUT_EXTS
                    for f in os.listdir(sub)
                    if os.path.isfile(os.path.join(sub, f))
                )
                if has_audio:
                    self._enqueue_author_folder(sub)
                    added += 1
        self._refresh_batch_tree()
        if added:
            self.var_batch_status.set(f"Queued {added} album folder(s) from {os.path.basename(parent)}.")
        else:
            messagebox.showinfo("No Album Subfolders", "No subfolders containing supported audio or .cue files were found.")

    def _batch_add_extract_isos(self):
        paths = filedialog.askopenfilenames(
            title="Select SACD ISOs to Extract",
            filetypes=[("SACD ISO Image (*.iso)", "*.iso"), ("All Files", "*.*")],
        )
        if paths:
            for p in paths:
                self._enqueue_extract_iso(p)
            self._refresh_batch_tree()
            self.var_batch_status.set(f"Queued {len(paths)} ISO(s) for extraction.")

    def _batch_add_shrink_isos(self):
        paths = filedialog.askopenfilenames(
            title="Select SACD ISOs to Shrink / Re-author",
            filetypes=[("SACD ISO Image (*.iso)", "*.iso"), ("All Files", "*.*")],
        )
        if paths:
            for p in paths:
                self._enqueue_shrink_iso(p)
            self._refresh_batch_tree()
            self.var_batch_status.set(f"Queued {len(paths)} ISO(s) for shrink/re-authoring.")

    def _batch_add_2064_isos(self):
        paths = filedialog.askopenfilenames(
            title="Select Raw 2,064B SACD ISOs to Strip to 2,048B",
            filetypes=[("SACD ISO Image (*.iso)", "*.iso"), ("All Files", "*.*")],
        )
        if paths:
            for p in paths:
                self._enqueue_2064_iso(p)
            self._refresh_batch_tree()
            self.var_batch_status.set(f"Queued {len(paths)} raw ISO(s) for 2064B -> 2048B conversion.")

    def _batch_add_transcode_files(self):
        paths = filedialog.askopenfilenames(
            title="Select DSD128/256/512 or PCM Files to Transcode to DSD64",
            filetypes=[
                ("Audio Files (*.dsf, *.dff, *.wv, *.flac, *.wav, *.aiff, *.m4a)", "*.dsf *.dff *.wv *.flac *.wav *.aiff *.aif *.m4a"),
                ("All Files", "*.*"),
            ],
        )
        if not paths:
            return
        use_dsf = messagebox.askyesno(
            "DSD64 Container Format",
            "Transcode directly to .dsf?\n\n(Choose 'Yes' for .dsf, or 'No' for compressed WavPack DSD .wv)",
        )
        fmt = "dsf" if use_dsf else "wv"
        sdm_order = SDM_ORDER_GUI_MAP.get(self.var_batch_sdm.get(), "5th")
        dsd_preset = DSD_PRESET_GUI_MAP.get(self.var_batch_preset.get(), "balanced")
        for fp in paths:
            out_file = os.path.splitext(fp)[0] + f"_dsd64.{fmt}"
            self.batch_jobs.append(
                BatchJob(
                    job_type="transcode",
                    source=fp,
                    output=out_file,
                    options={"fmt": fmt, "sdm_order": sdm_order, "dsd_preset": dsd_preset},
                )
            )
        self._refresh_batch_tree()
        self.var_batch_status.set(f"Queued {len(paths)} file(s) for DSD64 (.{fmt}) transcoding.")

    def _batch_add_dr_meter_menu(self):
        menu = tk.Menu(
            self,
            tearoff=0,
            bg=BG_CARD,
            fg=TEXT_MAIN,
            activebackground=ACCENT,
            activeforeground="#ffffff",
            font=("Segoe UI", 10),
        )
        menu.add_command(label="Album Folder...", command=self._batch_add_dr_folder)
        menu.add_command(label="Multi-Album Parent Folder...", command=self._batch_add_dr_parent_folder)
        menu.add_command(label="SACD ISO(s)...", command=self._batch_add_dr_isos)
        try:
            x = self.btn_batch_dr_meter.winfo_rootx()
            y = self.btn_batch_dr_meter.winfo_rooty() + self.btn_batch_dr_meter.winfo_height()
            menu.tk_popup(x, y)
        finally:
            menu.grab_release()

    def _enqueue_dr_meter(self, src_path: str):
        src = os.path.normpath(src_path)
        if os.path.isfile(src) and src.lower().endswith(".iso"):
            out_txt = os.path.splitext(src)[0] + "_DR.txt"
            area_pref = self.var_batch_area.get().lower()
            opts = {"source_kind": "iso", "area": area_pref}
        else:
            out_txt = os.path.join(src, "dr_report.txt")
            opts = {"source_kind": "folder", "area": "auto"}
        self.batch_jobs.append(
            BatchJob(
                job_type="dr_meter",
                source=src,
                output=out_txt,
                options=opts,
            )
        )

    def _batch_add_dr_folder(self):
        folder = filedialog.askdirectory(title="Select Album Folder for Batch DR Meter (.txt)")
        if folder:
            self._enqueue_dr_meter(folder)
            self._refresh_batch_tree()
            self.var_batch_status.set(f"Queued '{os.path.basename(folder)}' for DR14 .txt report.")

    def _batch_add_dr_parent_folder(self):
        parent = filedialog.askdirectory(title="Select Parent Folder Containing Album Subfolders (DR Meter)")
        if not parent:
            return
        added = 0
        for name in sorted(os.listdir(parent)):
            sub = os.path.join(parent, name)
            if not os.path.isdir(sub):
                continue
            has_audio = any(
                os.path.splitext(fn)[1].lower() in (SUPPORTED_AUDIO_EXTS | {".cue"})
                for fn in os.listdir(sub)
            )
            if has_audio:
                self._enqueue_dr_meter(sub)
                added += 1
        self._refresh_batch_tree()
        self.var_batch_status.set(f"Queued {added} album folder(s) for DR14 .txt export.")

    def _batch_add_dr_isos(self):
        paths = filedialog.askopenfilenames(
            title="Select SACD ISOs for Batch DR Meter (.txt)",
            filetypes=[("SACD ISO Image (*.iso)", "*.iso"), ("All Files", "*.*")],
        )
        if paths:
            for p in paths:
                self._enqueue_dr_meter(p)
            self._refresh_batch_tree()
            self.var_batch_status.set(f"Queued {len(paths)} ISO(s) for DR14 .txt export.")

    def _browse_watch_dir(self):
        folder = filedialog.askdirectory(title="Select Watch Folder for Auto-Ingest")
        if not folder:
            return
        self.var_watch_dir.set(folder)
        self.settings["watch_folder"] = folder
        save_settings(self.settings)
        if self.watch_service is not None:
            self._toggle_watch_folder()
            self.var_watch_active.set(True)
            self._toggle_watch_folder()

    def _toggle_watch_folder(self):
        active = bool(self.var_watch_active.get())
        if active:
            wdir = self.var_watch_dir.get().strip()
            if not wdir or not os.path.isdir(wdir):
                self.var_watch_active.set(False)
                messagebox.showerror("Invalid Watch Folder", "Please select an existing folder to watch.")
                return
            if self.watch_service is not None:
                self.watch_service.stop()
                self.watch_service = None
            self.settings["watch_folder"] = wdir
            save_settings(self.settings)
            self.watch_service = WatchFolderService(
                wdir,
                on_item_ready=lambda p, k: self.after(0, self._on_watch_item, p, k),
            )
            self.watch_service.start()
            self.var_batch_status.set(f"Watching '{os.path.basename(wdir)}' for new ISOs & album folders...")
        else:
            if self.watch_service is not None:
                self.watch_service.stop()
                self.watch_service = None
            self.var_batch_status.set("Watch folder paused.")

    def _on_watch_item(self, path: str, kind: str):
        if kind == "iso":
            self._enqueue_extract_iso(path)
        else:
            self._enqueue_author_folder(path)
        self._refresh_batch_tree()
        self.var_batch_status.set(f"Watch Folder auto-queued {kind}: {os.path.basename(path)}")
        if not self.batch_running:
            self._start_batch_queue()

    def _batch_remove_selected(self):
        if self.batch_running:
            return
        for idx in sorted((int(i) for i in self.batch_tree.selection()), reverse=True):
            self.batch_jobs.pop(idx)
        self._refresh_batch_tree()

    def _batch_clear_done(self):
        if self.batch_running:
            return
        self.batch_jobs = [j for j in self.batch_jobs if not j.status.startswith("Done")]
        self._refresh_batch_tree()

    def _batch_clear_all(self):
        if self.batch_running:
            return
        self.batch_jobs.clear()
        self._refresh_batch_tree()

    def _refresh_batch_tree(self):
        self.batch_tree.delete(*self.batch_tree.get_children())
        for idx, job in enumerate(self.batch_jobs):
            tag = "even" if idx % 2 else "odd"
            if job.job_type == "author":
                t_label = "AUTHOR"
                codec = "DST" if job.options.get("use_dst") else "DSD64"
                opt_str = f"{codec} ({job.options.get('sdm_order', '5th')}, {job.options.get('dsd_preset', 'balanced')})"
            elif job.job_type == "extract":
                t_label = "EXTRACT"
                fmt = job.options.get("fmt", "dsf").upper()
                extra = ""
                if fmt in ("FLAC", "WAV", "WAV32F", "DXD", "ALAC", "AIFF"):
                    g = job.options.get("pcm_gain_db", 0.0)
                    lpf = job.options.get("pcm_lpf_hz")
                    lim = job.options.get("limiter_mode", "off")
                    rk = job.options.get("pcm_rate", 88200) / 1000.0
                    extra = f" {rk:g}k +{g:g}dB" + (f" LPF {lpf//1000}k" if lpf else "") + (f" [{lim}]" if lim != "off" else "")
                if job.options.get("write_replaygain") and fmt in ("FLAC", "WV"):
                    extra += " +RG"
                opt_str = f"{fmt} ({job.options.get('area', 'auto')}){extra}"
            elif job.job_type == "transcode":
                t_label = "TRANSCODE"
                opt_str = (
                    f"DSD64 .{job.options.get('fmt', 'dsf').upper()} "
                    f"({job.options.get('sdm_order', '5th')}, {job.options.get('dsd_preset', 'balanced')})"
                )
            elif job.job_type == "dr_meter":
                t_label = "DR METER"
                src_kind = job.options.get("source_kind", "folder")
                opt_str = f"TT-DR14 ({job.options.get('area', 'auto')}) -> .txt" if src_kind == "iso" else "TT-DR14 + LUFS -> .txt"
            elif job.job_type == "clean2048":
                t_label = "2064→2048"
                opt_str = "Strip headers/EDC"
            else:
                t_label = "SHRINK"
                opt_str = job.options.get("mode", "DST Compress")

            self.batch_tree.insert(
                "", "end", iid=str(idx), tags=(tag,),
                values=(
                    f"{idx + 1:02d}",
                    t_label,
                    os.path.basename(job.source),
                    os.path.basename(job.output),
                    opt_str,
                    job.status,
                ),
            )

    def _cancel_batch_queue(self):
        if self.batch_running:
            self.batch_cancel.set()
            self.var_batch_status.set("Cancelling batch queue...")

    def _run_single_author_folder(self, job: BatchJob, prog_cb):
        folder = job.source
        cues = sorted(
            os.path.join(folder, f)
            for f in os.listdir(folder)
            if os.path.splitext(f)[1].lower() == ".cue"
        )
        tracks: List[DsdTrack] = []
        if cues:
            for c in cues:
                tracks.extend(probe_cue_tracks(c))
        else:
            files = sorted(
                os.path.join(folder, f)
                for f in os.listdir(folder)
                if os.path.splitext(f)[1].lower() in SUPPORTED_AUDIO_EXTS
            )
            for fp in files:
                tracks.append(probe_dsd_track(fp))

        stereo = [t for t in tracks if t.channels == 2]
        mch = [t for t in tracks if t.channels > 2]
        if not stereo and not mch:
            raise ValueError("No supported audio tracks found in folder.")

        all_t = stereo + mch
        album_title = next((t.album for t in all_t if t.album), os.path.basename(folder))
        album_artist = next((t.album_artist or t.artist for t in all_t if t.album_artist or t.artist), "Unknown Artist")
        year = next((t.year for t in all_t if t.year), 2026)
        genre = next((t.genre for t in all_t if t.genre), "")

        build_sacd_iso(
            tracks=stereo or None,
            mch_tracks=mch or None,
            output_iso_path=job.output,
            album_title=album_title,
            album_artist=album_artist,
            year=year,
            genre=genre,
            use_dst=bool(job.options.get("use_dst", False)),
            progress_cb=prog_cb,
            cancel_event=self.batch_cancel,
            gapless=bool(job.options.get("gapless", True)),
            sdm_order=job.options.get("sdm_order", "5th"),
            dsd_preset=job.options.get("dsd_preset", "balanced"),
            workers=self._workers(),
        )

    def _start_batch_queue(self):
        if self.batch_running:
            return
        pending = [j for j in self.batch_jobs if not j.status.startswith("Done")]
        if not pending:
            messagebox.showinfo("Queue Empty", "Add one or more Author, Extract, Shrink, 2064->2048, or Transcode jobs first.")
            return

        self.batch_running = True
        self.batch_cancel.clear()
        self.btn_batch_start.configure(state="disabled", text="Running Queue...")
        self.btn_batch_cancel.configure(state="normal")
        self.batch_progress.set(0)
        workers = self._workers()

        def worker():
            total_jobs = len(self.batch_jobs)
            ok_count = 0
            fail_count = 0
            cancelled = False

            tracker = ProgressTracker()

            for idx, job in enumerate(self.batch_jobs):
                if job.status.startswith("Done"):
                    ok_count += 1
                    continue
                if self.batch_cancel.is_set():
                    cancelled = True
                    break

                job.status = "Running..."
                self.after(0, self._refresh_batch_tree)

                def sub_prog(step, tot, msg, j_idx=idx):
                    j_frac = max(0.0, min(1.0, float(step) / max(1.0, float(tot))))
                    frac, label = tracker.update(j_idx + j_frac, total_jobs, f"[Job {j_idx + 1}/{total_jobs}] {msg}")
                    self.after(0, lambda f=frac, lbl=label: (
                        self.batch_progress.set(f),
                        self.var_batch_status.set(lbl),
                    ))

                try:
                    if job.job_type == "author":
                        self._run_single_author_folder(job, sub_prog)
                    elif job.job_type == "extract":
                        disc = inspect_sacd_iso(job.source)
                        if not disc.areas:
                            raise ValueError("No playable audio areas in ISO.")
                        pref = job.options.get("area", "auto")
                        area = disc.areas[0]
                        if pref == "stereo":
                            area = next((a for a in disc.areas if not a.is_multichannel), area)
                        elif pref == "multichannel":
                            area = next((a for a in disc.areas if a.is_multichannel), area)
                        extract_sacd_tracks(
                            disc=disc,
                            area=area,
                            tracks=area.tracks,
                            output_dir=job.output,
                            fmt=job.options.get("fmt", "dsf"),
                            pcm_rate=job.options.get("pcm_rate", 88200),
                            generate_cue=job.options.get("generate_cue", True),
                            progress_cb=sub_prog,
                            cancel_event=self.batch_cancel,
                            pcm_gain_db=job.options.get("pcm_gain_db", 0.0),
                            pcm_lpf_hz=job.options.get("pcm_lpf_hz", None),
                            limiter_mode=job.options.get("limiter_mode", "off"),
                            filename_template=job.options.get("filename_template", DEFAULT_FILENAME_TEMPLATE),
                            write_replaygain=bool(job.options.get("write_replaygain", False)),
                            downmix_mode=job.options.get("downmix_mode", "off"),
                            dc_block=bool(job.options.get("dc_block", False)),
                            phase_invert=bool(job.options.get("phase_invert", False)),
                            channel_map=job.options.get("channel_map", "default"),
                            workers=workers,
                        )
                    elif job.job_type == "transcode":
                        fmt_t = job.options.get("fmt", "dsf")
                        sub_prog(0, 1, f"Transcoding {os.path.basename(job.source)} -> DSD64 (.{fmt_t})...")
                        transcode_high_dsd_to_file(
                            src_path=job.source,
                            out_path=job.output,
                            fmt=fmt_t,
                            sdm_order=job.options.get("sdm_order", "5th"),
                            dsd_preset=job.options.get("dsd_preset", "balanced"),
                            workers=workers,
                        )
                        sub_prog(1, 1, f"Transcoded {os.path.basename(job.output)}")
                    elif job.job_type == "clean2048":
                        convert_2064_to_2048_iso(
                            src_iso_path=job.source,
                            out_iso_path=job.output,
                            progress_cb=sub_prog,
                            cancel_event=self.batch_cancel,
                        )
                    elif job.job_type == "dr_meter":
                        res_dr = generate_album_dr_report(
                            source_path=job.source,
                            output_txt_path=job.output,
                            area_pref=job.options.get("area", "auto"),
                            workers=workers,
                            progress_cb=sub_prog,
                            cancel_event=self.batch_cancel,
                        )
                        job.status = f"Done (DR{res_dr['album_dr_rounded']})"
                        ok_count += 1
                        self.after(0, self._refresh_batch_tree)
                        continue
                    elif job.job_type == "shrink":
                        reauthor_sacd_iso(
                            src_iso_path=job.source,
                            out_iso_path=job.output,
                            keep_stereo=job.options.get("keep_stereo", True),
                            keep_mch=job.options.get("keep_mch", True),
                            use_dst=job.options.get("use_dst", True),
                            progress_cb=sub_prog,
                            cancel_event=self.batch_cancel,
                            workers=workers,
                        )
                    job.status = "Done"
                    ok_count += 1
                except (BuildCancelledError, ExtractCancelledError):
                    job.status = "Cancelled"
                    cancelled = True
                    self.after(0, self._refresh_batch_tree)
                    break
                except Exception as exc:
                    job.status = f"Error: {str(exc)[:48]}"
                    fail_count += 1
                self.after(0, self._refresh_batch_tree)

            self.after(0, lambda: self._on_batch_done(ok_count, fail_count, cancelled))

        threading.Thread(target=worker, daemon=True).start()

    def _on_batch_done(self, ok_count: int, fail_count: int, cancelled: bool):
        self.batch_running = False
        self.btn_batch_start.configure(state="normal", text="Start Batch Queue")
        self.btn_batch_cancel.configure(state="disabled")
        self._refresh_batch_tree()
        if cancelled:
            self.var_batch_status.set(f"Batch queue cancelled ({ok_count} completed, {fail_count} failed).")
        else:
            self.batch_progress.set(1.0)
            self.var_batch_status.set(f"Batch queue finished: {ok_count} completed, {fail_count} failed.")
            messagebox.showinfo(
                "Batch Queue Complete",
                f"Batch processing finished.\nCompleted: {ok_count}\nFailed: {fail_count}",
            )

    def _batch_move_selected(self, delta: int):
        if self.batch_running:
            return
        sel = sorted((int(i) for i in self.batch_tree.selection() if i.isdigit()))
        if not sel:
            return
        jobs = self.batch_jobs
        new_sel = []
        if delta < 0:
            for idx in sel:
                if idx > 0 and (idx - 1) not in new_sel:
                    jobs[idx - 1], jobs[idx] = jobs[idx], jobs[idx - 1]
                    new_sel.append(idx - 1)
                else:
                    new_sel.append(idx)
        else:
            for idx in reversed(sel):
                if idx < len(jobs) - 1 and (idx + 1) not in new_sel:
                    jobs[idx + 1], jobs[idx] = jobs[idx], jobs[idx + 1]
                    new_sel.append(idx + 1)
                else:
                    new_sel.append(idx)
        self._refresh_batch_tree()
        self.batch_tree.selection_set([str(i) for i in sorted(new_sel)])
