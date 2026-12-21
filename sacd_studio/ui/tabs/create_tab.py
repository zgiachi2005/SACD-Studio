"""Create SACD ISO workspace view and authoring controller mixin."""

import json
import os
import shutil
import tempfile
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import List, Optional

import customtkinter as ctk
from PIL import Image

from sacd_studio.core.dsd_reader import (
    DsdTrack,
    load_sdm_profile,
    probe_cue_tracks,
    probe_dsd_track,
)
from sacd_studio.core.sacd_builder import BuildCancelledError, GENRE_CHOICES, build_sacd_iso
from sacd_studio.core.sacd_extractor import (
    _extract_raw_frames,
    _produce_dsf_from_frames,
    find_cover_art_near,
    inspect_sacd_iso,
)
from sacd_studio.dsp.analyzer import compute_dsd_spectrum_and_waveform, compute_file_analysis
from sacd_studio.services.tools_manager import save_settings
from sacd_studio.ui.dialogs import (
    AuthoringSettingsDialog,
    EditTrackDialog,
    OnlineLookupDialog,
    PickIsoTracksDialog,
    SpectrumAnalyzerDialog,
    attach_tooltip,
)
from sacd_studio.ui.theme import (
    ACCENT,
    ACCENT_HOVER,
    ACCENT_SOFT,
    ALBUM_GAIN_GUI_MAP,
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
    CH_MAP_GUI_MAP,
    DEEMPH_MODE_GUI_MAP,
    DSD_PRESET_GUI_MAP,
    HDCD_MODE_GUI_MAP,
    LUFS_MODE_GUI_MAP,
    PRE_SDM_LIMITER_GUI_MAP,
    SDM_DITHER_GUI_MAP,
    SDM_ORDER_GUI_MAP,
    SUPPORTED_AUDIO_EXTS,
    TARGET_LUFS_GUI_MAP,
    TEXT_DANGER,
    TEXT_DIM,
    TEXT_MAIN,
    TEXT_MUTED,
    TrackEntry,
    _fmt_channels,
    _fmt_duration,
    _open_folder_in_explorer,
)


class CreateTabMixin:
    """Create SACD ISO view, tracklist/metadata management, and ISO build workflow."""

    def _build_create_view(self, parent) -> ctk.CTkFrame:
        page = ctk.CTkFrame(parent, fg_color="transparent")
        page.columnconfigure(0, weight=1)
        page.rowconfigure(1, weight=1)

        header = ctk.CTkFrame(page, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=20, pady=(16, 10))
        header.columnconfigure(1, weight=1)

        ctk.CTkLabel(
            header, text="Create SACD ISO", font=ctk.CTkFont(family="Segoe UI", size=20, weight="bold"), text_color=TEXT_MAIN
        ).grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(
            header, textvariable=self.var_summary, font=ctk.CTkFont(family="Segoe UI", size=12),
            fg_color=BG_CARD, text_color=TEXT_MUTED, corner_radius=8, height=30, padx=12,
        ).grid(row=0, column=2, sticky="e")

        # Tracklist Card
        track_card = ctk.CTkFrame(page, fg_color=BG_CARD, border_color=BORDER, border_width=1, corner_radius=12)
        track_card.grid(row=1, column=0, sticky="nsew", padx=20, pady=(0, 12))
        track_card.columnconfigure(0, weight=1)
        track_card.rowconfigure(1, weight=1)

        bar = ctk.CTkFrame(track_card, fg_color="transparent")
        bar.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 10))
        bar.columnconfigure(1, weight=1)

        self.seg_area = ctk.CTkSegmentedButton(
            bar, values=["Stereo 2.0 (0)", "Multichannel 5.0 / 5.1 (0)"], command=self._on_tab_change,
            height=32, corner_radius=8, fg_color=BG_INPUT,
            selected_color=ACCENT, selected_hover_color=ACCENT_HOVER,
            unselected_color=BG_INPUT, unselected_hover_color=BTN_SEC,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
        )
        self.seg_area.set("Stereo 2.0 (0)")
        self.seg_area.grid(row=0, column=0, sticky="w")

        actions = ctk.CTkFrame(bar, fg_color="transparent")
        actions.grid(row=0, column=2, sticky="e")

        ctk.CTkButton(
            actions, text="+ Add Files", width=90, height=32, corner_radius=8,
            fg_color=ACCENT, hover_color=ACCENT_HOVER, font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            command=self._add_files,
        ).pack(side="left", padx=(0, 6))
        self.btn_add_folder = ctk.CTkButton(
            actions, text="+ Folder", width=76, height=32, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self._add_folder,
        )
        self.btn_add_folder.pack(side="left", padx=(0, 6))
        self.btn_add_iso = ctk.CTkButton(
            actions, text="+ From ISO", width=84, height=32, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self._add_from_iso,
        )
        self.btn_lookup_online = ctk.CTkButton(
            actions, text="Lookup Online", width=98, height=32, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, text_color=BADGE_FG,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            command=self._open_create_lookup,
        )
        self.btn_create_spec = ctk.CTkButton(
            actions, text="Spectrum / DR", width=100, height=32, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self._open_create_spectrum,
        )
        self.btn_preflight = ctk.CTkButton(
            actions, text="Pre-Flight", width=78, height=32, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, text_color=BADGE_FG,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            command=self._run_create_preflight,
        )
        self.btn_preflight.pack(side="left", padx=(0, 6))
        ctk.CTkButton(
            actions, text="↑", width=30, height=32, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, command=lambda: self._move_selected(-1),
        ).pack(side="left", padx=(4, 4))
        ctk.CTkButton(
            actions, text="↓", width=30, height=32, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, command=lambda: self._move_selected(1),
        ).pack(side="left", padx=(0, 8))
        ctk.CTkButton(
            actions, text="Edit", width=52, height=32, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self._edit_selected,
        ).pack(side="left", padx=(0, 6))
        ctk.CTkButton(
            actions, text="Remove", width=66, height=32, corner_radius=8,
            fg_color=BTN_DANGER, hover_color=BTN_DANGER_HOVER, text_color=TEXT_DANGER,
            font=ctk.CTkFont(family="Segoe UI", size=12), command=self._remove_selected,
        ).pack(side="left", padx=(0, 6))
        ctk.CTkButton(
            actions, text="Clear", width=52, height=32, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, text_color=TEXT_MUTED,
            font=ctk.CTkFont(family="Segoe UI", size=12), command=self._clear_tab,
        ).pack(side="left")

        table_wrap = ctk.CTkFrame(track_card, fg_color=BG_TABLE, corner_radius=8, border_width=1, border_color=BORDER)
        table_wrap.grid(row=1, column=0, sticky="nsew", padx=14, pady=(0, 14))
        table_wrap.columnconfigure(0, weight=1)
        table_wrap.rowconfigure(0, weight=1)

        cols = ("num", "title", "artist", "ch", "fmt", "duration", "file")
        self.tree = ttk.Treeview(table_wrap, columns=cols, show="headings", selectmode="extended", style="Studio.Treeview")
        for cid, heading, w, anc, st in [
            ("num", "#", 42, "center", False),
            ("title", "Track Title", 240, "w", True),
            ("artist", "Performer / Artist", 170, "w", True),
            ("ch", "Ch", 48, "center", False),
            ("fmt", "Src", 54, "center", False),
            ("duration", "Length", 68, "center", False),
            ("file", "Source File", 210, "w", True),
        ]:
            self.tree.heading(cid, text=heading)
            self.tree.column(cid, width=w, anchor=anc, stretch=st)

        self.tree.tag_configure("odd", background=BG_TABLE)
        self.tree.tag_configure("even", background=BG_TABLE_ALT)

        vsb = ttk.Scrollbar(table_wrap, orient="vertical", command=self.tree.yview, style="Studio.Vertical.TScrollbar")
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew", padx=(2, 0), pady=2)
        vsb.grid(row=0, column=1, sticky="ns", pady=2, padx=(0, 2))
        self.tree.bind("<Double-1>", lambda _e: self._edit_selected())
        self.tree.bind("<ButtonPress-1>", self._on_tree_drag_start)
        self.tree.bind("<B1-Motion>", self._on_tree_drag_motion)
        self.tree.bind("<ButtonRelease-1>", self._on_tree_drag_end)

        # Bottom Two-Column Cards
        bottom_grid = ctk.CTkFrame(page, fg_color="transparent")
        bottom_grid.grid(row=2, column=0, sticky="ew", padx=20, pady=(0, 18))
        bottom_grid.columnconfigure(0, weight=1)
        bottom_grid.columnconfigure(1, weight=1)

        # Left Card: Album Metadata
        meta_card = ctk.CTkFrame(bottom_grid, fg_color=BG_CARD, border_color=BORDER, border_width=1, corner_radius=12)
        meta_card.grid(row=0, column=0, sticky="nsew", padx=(0, 8))
        meta_card.columnconfigure(1, weight=1)

        meta_hdr = ctk.CTkFrame(meta_card, fg_color="transparent")
        meta_hdr.grid(row=0, column=0, columnspan=2, sticky="ew", padx=16, pady=(12, 6))
        ctk.CTkLabel(
            meta_hdr, text="Album Metadata", font=ctk.CTkFont(family="Segoe UI", size=14, weight="bold"), text_color=TEXT_MAIN
        ).pack(side="left")
        ctk.CTkButton(
            meta_hdr, text="Set Cover...", width=86, height=24, corner_radius=6,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, text_color=TEXT_MUTED,
            font=ctk.CTkFont(family="Segoe UI", size=11), command=self._choose_cover,
        ).pack(side="right")

        meta_body = ctk.CTkFrame(meta_card, fg_color="transparent")
        meta_body.grid(row=1, column=0, columnspan=2, sticky="ew", padx=16, pady=(0, 12))
        meta_body.columnconfigure(1, weight=1)

        self.lbl_cover = ctk.CTkLabel(
            meta_body, text="No\nCover", width=96, height=96, corner_radius=8,
            fg_color=BG_INPUT, text_color=TEXT_DIM, font=ctk.CTkFont(family="Segoe UI", size=11),
        )
        self.lbl_cover.grid(row=0, column=0, rowspan=4, sticky="nw", padx=(0, 12), pady=3)

        fields_col = ctk.CTkFrame(meta_body, fg_color="transparent")
        fields_col.grid(row=0, column=1, rowspan=4, sticky="nsew")
        fields_col.columnconfigure(1, weight=1)

        self._add_meta_row(fields_col, 0, "Album Title", self.var_album, "Auto-filled from tags")
        self._add_meta_row(fields_col, 1, "Album Artist", self.var_artist, "Auto-filled from tags")

        sub_row1 = ctk.CTkFrame(fields_col, fg_color="transparent")
        sub_row1.grid(row=2, column=0, columnspan=2, sticky="ew", pady=3)
        sub_row1.columnconfigure(1, weight=1)
        ctk.CTkLabel(sub_row1, text="Genre", width=78, anchor="w", font=ctk.CTkFont(family="Segoe UI", size=12), text_color=TEXT_MUTED).grid(row=0, column=0, sticky="w")
        ctk.CTkOptionMenu(
            sub_row1, values=GENRE_CHOICES, variable=self.var_genre, height=30, corner_radius=8,
            fg_color=BG_INPUT, button_color=BTN_SEC, button_hover_color=ACCENT,
        ).grid(row=0, column=1, sticky="ew", padx=(0, 8))
        ctk.CTkLabel(sub_row1, text="Year", anchor="w", font=ctk.CTkFont(family="Segoe UI", size=12), text_color=TEXT_MUTED).grid(row=0, column=2, sticky="w", padx=(0, 6))
        ctk.CTkEntry(
            sub_row1, textvariable=self.var_year, width=64, height=30, corner_radius=8,
            fg_color=BG_INPUT, border_color=BORDER, text_color=TEXT_MAIN,
        ).grid(row=0, column=3, sticky="e")

        self.meta_pub_cat_row = ctk.CTkFrame(fields_col, fg_color="transparent")
        self.meta_pub_cat_row.grid(row=3, column=0, columnspan=2, sticky="ew", pady=3)
        self.meta_pub_cat_row.columnconfigure(1, weight=1)
        self.meta_pub_cat_row.columnconfigure(3, weight=1)
        ctk.CTkLabel(self.meta_pub_cat_row, text="Publisher", width=78, anchor="w", font=ctk.CTkFont(family="Segoe UI", size=12), text_color=TEXT_MUTED).grid(row=0, column=0, sticky="w")
        ctk.CTkEntry(
            self.meta_pub_cat_row, textvariable=self.var_publisher, placeholder_text="Label", height=30, corner_radius=8,
            fg_color=BG_INPUT, border_color=BORDER, text_color=TEXT_MAIN,
        ).grid(row=0, column=1, sticky="ew", padx=(0, 8))
        ctk.CTkLabel(self.meta_pub_cat_row, text="Catalog", anchor="w", font=ctk.CTkFont(family="Segoe UI", size=12), text_color=TEXT_MUTED).grid(row=0, column=2, sticky="w", padx=(0, 6))
        ctk.CTkEntry(
            self.meta_pub_cat_row, textvariable=self.var_catalog, width=96, height=30, corner_radius=8,
            fg_color=BG_INPUT, border_color=BORDER, text_color=TEXT_MAIN,
        ).grid(row=0, column=3, sticky="e")

        # Right Card: Output & Authoring
        out_card = ctk.CTkFrame(bottom_grid, fg_color=BG_CARD, border_color=BORDER, border_width=1, corner_radius=12)
        out_card.grid(row=0, column=1, sticky="nsew", padx=(8, 0))
        out_card.columnconfigure(0, weight=1)

        ctk.CTkLabel(
            out_card, text="Output & Authoring", font=ctk.CTkFont(family="Segoe UI", size=14, weight="bold"), text_color=TEXT_MAIN
        ).grid(row=0, column=0, sticky="w", padx=16, pady=(12, 6))

        out_row = ctk.CTkFrame(out_card, fg_color="transparent")
        out_row.grid(row=1, column=0, sticky="ew", padx=16, pady=4)
        out_row.columnconfigure(0, weight=1)
        ctk.CTkEntry(
            out_row, textvariable=self.var_output, placeholder_text="Select output .iso path...",
            height=32, corner_radius=8, fg_color=BG_INPUT, border_color=BORDER, text_color=TEXT_MAIN,
        ).grid(row=0, column=0, sticky="ew", padx=(0, 8))
        ctk.CTkButton(
            out_row, text="Browse", width=78, height=32, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self._browse_output,
        ).grid(row=0, column=1)

        self.create_cp_row = ctk.CTkFrame(out_card, fg_color="transparent")
        self.create_cp_row.grid(row=2, column=0, sticky="ew", padx=16, pady=3)
        self.create_cp_row.columnconfigure(1, weight=1)
        ctk.CTkLabel(self.create_cp_row, text="Copyright", width=74, anchor="w", font=ctk.CTkFont(family="Segoe UI", size=12), text_color=TEXT_MUTED).grid(row=0, column=0, sticky="w")
        ctk.CTkEntry(
            self.create_cp_row, textvariable=self.var_copyright, placeholder_text="Optional copyright notice",
            height=30, corner_radius=8, fg_color=BG_INPUT, border_color=BORDER, text_color=TEXT_MAIN,
        ).grid(row=0, column=1, sticky="ew")

        self.create_dsp_summary_row = ctk.CTkFrame(out_card, fg_color="transparent")
        self.create_dsp_summary_row.grid(row=3, column=0, sticky="ew", padx=16, pady=(6, 6))
        self.create_dsp_summary_row.columnconfigure(1, weight=1)

        self.btn_authoring_dsp = ctk.CTkButton(
            self.create_dsp_summary_row,
            text="⚙  Authoring & DSP Settings...",
            width=198,
            height=28,
            corner_radius=8,
            fg_color=BTN_SEC,
            hover_color=BTN_SEC_HOVER,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            command=self._open_authoring_dsp,
        )
        self.btn_authoring_dsp.grid(row=0, column=0, sticky="w", padx=(0, 10))
        attach_tooltip(
            self.btn_authoring_dsp,
            "Open tabbed Authoring & DSP Settings (Sigma-Delta & Resampling, Loudness & Multichannel, DST Lossless, Gapless, and Crossfade).",
        )

        pill_frame = ctk.CTkFrame(
            self.create_dsp_summary_row,
            fg_color=ACCENT_SOFT,
            border_color=BORDER,
            border_width=1,
            corner_radius=12,
            cursor="hand2",
        )
        pill_frame.grid(row=0, column=1, sticky="ew")
        self.lbl_dsp_pill = ctk.CTkLabel(
            pill_frame,
            textvariable=self.var_dsp_pill,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            text_color=BADGE_FG,
            anchor="w",
            cursor="hand2",
        )
        self.lbl_dsp_pill.pack(fill="x", padx=10, pady=4)
        pill_frame.bind("<Button-1>", lambda _e: self._open_authoring_dsp())
        self.lbl_dsp_pill.bind("<Button-1>", lambda _e: self._open_authoring_dsp())
        self._dsp_pill_tip_objs = attach_tooltip(
            [pill_frame, self.lbl_dsp_pill],
            "Active Authoring & DSP chain. Click to open Authoring & DSP Settings.",
        )

        auto_row = ctk.CTkFrame(out_card, fg_color="transparent")
        auto_row.grid(row=4, column=0, sticky="ew", padx=16, pady=(2, 2))
        ctk.CTkCheckBox(
            auto_row, text="Auto-verify integrity after build",
            variable=self.var_auto_verify, height=22, checkbox_width=16, checkbox_height=16,
            fg_color=ACCENT, hover_color=ACCENT_HOVER,
            font=ctk.CTkFont(family="Segoe UI", size=11), text_color=TEXT_MUTED,
        ).pack(side="left", padx=(0, 14))
        ctk.CTkCheckBox(
            auto_row, text="Save _info.txt + DR report alongside ISO",
            variable=self.var_auto_verify_reports, height=22, checkbox_width=16, checkbox_height=16,
            fg_color=ACCENT, hover_color=ACCENT_HOVER,
            font=ctk.CTkFont(family="Segoe UI", size=11), text_color=TEXT_MUTED,
        ).pack(side="left")

        build_row = ctk.CTkFrame(out_card, fg_color="transparent")
        build_row.grid(row=5, column=0, sticky="ew", padx=16, pady=(2, 4))
        build_row.columnconfigure(0, weight=1)

        self.progress = ctk.CTkProgressBar(build_row, height=10, corner_radius=5, fg_color=BG_INPUT, progress_color=ACCENT)
        self.progress.set(0)
        self.progress.grid(row=0, column=0, sticky="ew", padx=(0, 10))

        self.btn_build_open = ctk.CTkButton(
            build_row, text="Open Folder", width=88, height=34, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, font=ctk.CTkFont(family="Segoe UI", size=11),
            command=lambda: _open_folder_in_explorer(self.last_built_iso or self.var_output.get()),
        )
        self.btn_build_open.grid(row=0, column=1, padx=(0, 6))

        self.btn_build_burn = ctk.CTkButton(
            build_row, text="Burn ISO...", width=86, height=34, corner_radius=8, state="disabled",
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, text_color=BADGE_FG,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            command=self._burn_last_built_iso,
        )
        self.btn_build_burn.grid(row=0, column=2, padx=(0, 6))
        attach_tooltip(self.btn_build_burn, "Burn the built SACD-R ISO image directly to a blank DVD-R / DVD+R disc.")

        self.btn_build_cancel = ctk.CTkButton(
            build_row, text="Cancel", width=66, height=34, corner_radius=8, state="disabled",
            fg_color=BTN_DANGER, hover_color=BTN_DANGER_HOVER, text_color=TEXT_DANGER,
            font=ctk.CTkFont(family="Segoe UI", size=12), command=self._cancel_build,
        )
        self.btn_build_cancel.grid(row=0, column=3, padx=(0, 6))

        self.btn_build = ctk.CTkButton(
            build_row, text="Build SACD ISO", width=132, height=34, corner_radius=8,
            fg_color=ACCENT, hover_color=ACCENT_HOVER, font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            command=self._start_build,
        )
        self.btn_build.grid(row=0, column=4)

        ctk.CTkLabel(
            out_card, textvariable=self.var_status, font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_MUTED, anchor="w",
        ).grid(row=6, column=0, sticky="ew", padx=16, pady=(0, 10))

        self._update_dsp_pill()
        return page

    def _open_authoring_dsp(self):
        AuthoringSettingsDialog(self, self)

    def _burn_last_built_iso(self):
        iso_path = self.last_built_iso or self.var_output.get().strip()
        if iso_path and os.path.isfile(iso_path):
            self._open_burn_dialog(mode="sacd_iso", source_path=iso_path)
        else:
            self._open_burn_dialog(mode="sacd_iso", source_path="")

    def _update_dsp_pill(self):
        gain_lbl = self.var_album_gain.get()
        gain_short = {
            "-6 dB (PCM SACD Ref)": "-6 dB PCM",
            "Auto (Peak-Safe)": "Auto Safe",
            "0 dB (Unity)": "0 dB",
            "-6 dB (All Tracks)": "-6 dB All",
        }.get(gain_lbl, gain_lbl)

        sdm_short = {
            "5th-Order CRFB": "5th CRFB",
            "5th-Order Gentle": "5th Gentle",
            "7th-Order CRFB": "7th CRFB",
            "8th-Order CLANS": "8th CLANS",
            "Custom JSON...": "Custom SDM",
        }.get(self.var_sdm_order.get(), self.var_sdm_order.get())

        dither = self.var_sdm_dither.get()
        preset = self.var_dsd_preset.get()
        preset_short = {
            "Balanced (SoXR)": "SoXR Balanced",
            "Archival (Max)": "SoXR Archival",
            "Fast": "Fast",
        }.get(preset, preset)

        parts = [sdm_short, dither, preset_short, gain_short]
        if self.var_use_dst.get():
            parts.append("DST On")
        if not self.var_gapless.get():
            parts.append("Non-Gapless")
        xf_raw = (self.var_crossfade.get() or "0").strip()
        try:
            xf_val = float(xf_raw)
        except ValueError:
            xf_val = 0.0
        if xf_val > 0.0:
            parts.append(f"Xfade {xf_val:g}s")
        lim = self.var_pre_sdm_limiter.get()
        if lim != "Off":
            parts.append(lim.split(" (")[0])
        lufs = self.var_target_lufs.get()
        if lufs != "Off":
            parts.append(f"{lufs.split(' (')[0]} ({self.var_lufs_mode.get().split()[0]})")
        if self.var_auto_downmix.get():
            parts.append("BS.775 2.0")
        if self.var_dc_block.get():
            parts.append("DC Block")
        if self.var_phase_invert.get():
            parts.append("Invert Ø")
        cmap = self.var_ch_map.get()
        if cmap != "Default Layout":
            parts.append(cmap)
        hdcd = self.var_hdcd_mode.get()
        if hdcd != "Off":
            parts.append(f"HDCD:{hdcd.split(' ')[0]}")
        de = self.var_deemph_mode.get()
        if de != "Off":
            parts.append(f"DeEmph:{de.split(' ')[0]}")

        summary = " • ".join(parts)
        if len(summary) > 78:
            summary = summary[:75].rstrip() + "…"
        self.var_dsp_pill.set(summary)
        if getattr(self, "_dsp_pill_tip_objs", None):
            full_tip = (
                f"Active Authoring & DSP Chain (click to edit):\n"
                f"• SDM: {self.var_sdm_order.get()}  |  Dither: {dither}  |  Resampler: {preset}\n"
                f"• Album Gain: {gain_lbl}  |  Pre-SDM Limiter: {lim}\n"
                f"• Target LUFS: {lufs} ({self.var_lufs_mode.get()})\n"
                f"• Disc: DST={'On' if self.var_use_dst.get() else 'Off'}, "
                f"Gapless={'On' if self.var_gapless.get() else 'Off'}, Crossfade={xf_val:g}s\n"
                f"• Conditioning: BS.775={'On' if self.var_auto_downmix.get() else 'Off'}, "
                f"DC Block={'On' if self.var_dc_block.get() else 'Off'}, "
                f"Invert Ø={'On' if self.var_phase_invert.get() else 'Off'}, Map={cmap}\n"
                f"• Decoders: HDCD={hdcd}, De-Emph={de}"
            )
            for tip_obj in getattr(self, "_dsp_pill_tip_objs", []):
                tip_obj.set_text(full_tip)

    def _add_meta_row(self, parent, row: int, label: str, var: tk.StringVar, placeholder: str):
        f = ctk.CTkFrame(parent, fg_color="transparent")
        f.grid(row=row, column=0, columnspan=2, sticky="ew", pady=3)
        f.columnconfigure(1, weight=1)
        ctk.CTkLabel(f, text=label, width=78, anchor="w", font=ctk.CTkFont(family="Segoe UI", size=12), text_color=TEXT_MUTED).grid(row=0, column=0, sticky="w")
        ctk.CTkEntry(
            f, textvariable=var, placeholder_text=placeholder, height=30, corner_radius=8,
            fg_color=BG_INPUT, border_color=BORDER, text_color=TEXT_MAIN,
        ).grid(row=0, column=1, sticky="ew")

    def _set_cover_preview(self, path: Optional[str]):
        self.var_cover.set(path or "")
        if path and os.path.isfile(path):
            try:
                im = Image.open(path).convert("RGB")
                self.cover_ctk_img = ctk.CTkImage(light_image=im, dark_image=im, size=(92, 92))
                self.lbl_cover.configure(image=self.cover_ctk_img, text="")
                return
            except Exception:
                pass
        self.cover_ctk_img = None
        self.lbl_cover.configure(image=None, text="No\nCover")

    def _choose_cover(self):
        path = filedialog.askopenfilename(
            title="Select Album Cover Art",
            filetypes=[("Image Files (*.jpg, *.jpeg, *.png)", "*.jpg *.jpeg *.png"), ("All Files", "*.*")],
        )
        if path:
            self._set_cover_preview(path)

    def _save_project(self):
        path = filedialog.asksaveasfilename(
            title="Save SACD Project", defaultextension=".sacdproj",
            filetypes=[("SACD Studio Project (*.sacdproj)", "*.sacdproj"), ("JSON (*.json)", "*.json")],
        )
        if not path:
            return
        def _ser(entries: List[TrackEntry]):
            return [
                {
                    "path": e.path,
                    "title": e.track.title,
                    "artist": e.track.artist,
                    "composer": e.track.composer,
                    "songwriter": e.track.songwriter,
                    "arranger": e.track.arranger,
                    "isrc": e.track.isrc,
                    "channels": e.track.channels,
                    "sample_rate": e.track.sample_rate,
                    "sample_count": e.track.sample_count,
                    "start_sec": e.track.start_sec,
                    "end_sec": e.track.end_sec,
                    "pregap_sec": float(getattr(e.track, "pregap_sec", 0.0) or 0.0),
                    "iso_source_path": getattr(e.track, "iso_source_path", ""),
                    "iso_area_index": int(getattr(e.track, "iso_area_index", 0) or 0),
                    "iso_track_index": int(getattr(e.track, "iso_track_index", 0) or 0),
                    "iso_start_lsn": int(getattr(e.track, "iso_start_lsn", 0) or 0),
                    "iso_length_lsn": int(getattr(e.track, "iso_length_lsn", 0) or 0),
                    "iso_is_dst": bool(getattr(e.track, "iso_is_dst", False)),
                    "pre_emphasis": bool(getattr(e.track, "pre_emphasis", False)),
                }
                for e in entries
            ]
        data = {
            "album": self.var_album.get(),
            "artist": self.var_artist.get(),
            "year": self.var_year.get(),
            "catalog": self.var_catalog.get(),
            "genre": self.var_genre.get(),
            "publisher": self.var_publisher.get(),
            "copyright": self.var_copyright.get(),
            "output": self.var_output.get(),
            "cover": self.var_cover.get(),
            "use_dst": self.var_use_dst.get(),
            "sdm_order": self.var_sdm_order.get(),
            "sdm_dither": self.var_sdm_dither.get(),
            "dsd_preset": self.var_dsd_preset.get(),
            "custom_sdm_path": self.var_custom_sdm_path.get(),
            "auto_downmix": bool(self.var_auto_downmix.get()),
            "dc_block": bool(self.var_dc_block.get()),
            "phase_invert": bool(self.var_phase_invert.get()),
            "ch_map": self.var_ch_map.get(),
            "pre_sdm_limiter": self.var_pre_sdm_limiter.get(),
            "target_lufs": self.var_target_lufs.get(),
            "lufs_mode": self.var_lufs_mode.get(),
            "hdcd_mode": self.var_hdcd_mode.get(),
            "deemph_mode": self.var_deemph_mode.get(),
            "album_gain": self.var_album_gain.get(),
            "gapless": self.var_gapless.get(),
            "crossfade": self.var_crossfade.get(),
            "stereo": _ser(self.stereo_entries),
            "mch": _ser(self.mch_entries),
        }
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        self.var_status.set(f"Saved project: {os.path.basename(path)}")

    def _open_project(self):
        path = filedialog.askopenfilename(
            title="Open SACD Project",
            filetypes=[("SACD Studio Project (*.sacdproj)", "*.sacdproj"), ("JSON (*.json)", "*.json")],
        )
        if path:
            self._load_project_from(path)

    def _load_project_from(self, path: str):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self.var_album.set(data.get("album", ""))
            self.var_artist.set(data.get("artist", ""))
            self.var_year.set(str(data.get("year", "2026")))
            self.var_catalog.set(data.get("catalog", "SACD-0001"))
            self.var_genre.set(data.get("genre", "Not Specified"))
            self.var_publisher.set(data.get("publisher", ""))
            self.var_copyright.set(data.get("copyright", ""))
            self.var_output.set(data.get("output", ""))
            self.var_use_dst.set(bool(data.get("use_dst", False)))
            if data.get("custom_sdm_path"):
                csp = data["custom_sdm_path"]
                self.var_custom_sdm_path.set(csp)
                if os.path.isfile(csp):
                    try:
                        self.custom_sdm_profile = load_sdm_profile(csp)
                    except Exception:
                        self.custom_sdm_profile = None
            if data.get("sdm_order") in SDM_ORDER_GUI_MAP:
                self.var_sdm_order.set(data["sdm_order"])
            if data.get("sdm_dither") in SDM_DITHER_GUI_MAP:
                self.var_sdm_dither.set(data["sdm_dither"])
            if data.get("dsd_preset") in DSD_PRESET_GUI_MAP:
                self.var_dsd_preset.set(data["dsd_preset"])
            if "auto_downmix" in data:
                self.var_auto_downmix.set(bool(data["auto_downmix"]))
            if "dc_block" in data:
                self.var_dc_block.set(bool(data["dc_block"]))
            if "phase_invert" in data:
                self.var_phase_invert.set(bool(data["phase_invert"]))
            if data.get("ch_map") in CH_MAP_GUI_MAP:
                self.var_ch_map.set(data["ch_map"])
            if data.get("pre_sdm_limiter") in PRE_SDM_LIMITER_GUI_MAP:
                self.var_pre_sdm_limiter.set(data["pre_sdm_limiter"])
            if data.get("target_lufs") in TARGET_LUFS_GUI_MAP:
                self.var_target_lufs.set(data["target_lufs"])
            if data.get("lufs_mode") in LUFS_MODE_GUI_MAP:
                self.var_lufs_mode.set(data["lufs_mode"])
            if data.get("hdcd_mode") in HDCD_MODE_GUI_MAP:
                self.var_hdcd_mode.set(data["hdcd_mode"])
            if data.get("deemph_mode") in DEEMPH_MODE_GUI_MAP:
                self.var_deemph_mode.set(data["deemph_mode"])
            if data.get("album_gain") in ALBUM_GAIN_GUI_MAP:
                self.var_album_gain.set(data["album_gain"])
            if "gapless" in data:
                self.var_gapless.set(bool(data["gapless"]))
            if "crossfade" in data:
                self.var_crossfade.set(str(data["crossfade"]))
            self._set_cover_preview(data.get("cover", ""))

            def _deser(items):
                out = []
                for it in items or []:
                    trk = DsdTrack(
                        title=it["title"],
                        channels=int(it["channels"]),
                        sample_rate=int(it["sample_rate"]),
                        sample_count=int(it["sample_count"]),
                        channel_data=[],
                        artist=it.get("artist", ""),
                        composer=it.get("composer", ""),
                        songwriter=it.get("songwriter", ""),
                        arranger=it.get("arranger", ""),
                        isrc=it.get("isrc", ""),
                        source_path=it["path"],
                        start_sec=float(it.get("start_sec", 0.0)),
                        end_sec=it.get("end_sec"),
                        pregap_sec=float(it.get("pregap_sec", 0.0) or 0.0),
                        iso_source_path=it.get("iso_source_path", ""),
                        iso_area_index=int(it.get("iso_area_index", 0) or 0),
                        iso_track_index=int(it.get("iso_track_index", 0) or 0),
                        iso_start_lsn=int(it.get("iso_start_lsn", 0) or 0),
                        iso_length_lsn=int(it.get("iso_length_lsn", 0) or 0),
                        iso_is_dst=bool(it.get("iso_is_dst", False)),
                        pre_emphasis=bool(it.get("pre_emphasis", False)),
                    )
                    out.append(TrackEntry(path=it["path"], track=trk))
                return out

            self.stereo_entries = _deser(data.get("stereo"))
            self.mch_entries = _deser(data.get("mch"))
            self.active_tab = "mch" if (self.mch_entries and not self.stereo_entries) else "stereo"
            self._refresh_tree()
            self.var_status.set(f"Loaded project: {os.path.basename(path)}")
        except Exception as exc:
            messagebox.showerror("Project Load Failed", str(exc))

    def _active_entries(self) -> List[TrackEntry]:
        return self.stereo_entries if self.active_tab == "stereo" else self.mch_entries

    def _on_tab_change(self, value: str):
        self.active_tab = "stereo" if value.startswith("Stereo") else "mch"
        self._refresh_tree()

    def _on_sdm_order_change(self, val: str):
        if val == "Custom JSON...":
            p = filedialog.askopenfilename(
                title="Load Custom SDM JSON Coefficients Profile",
                filetypes=[("SDM JSON Profile (*.json)", "*.json"), ("All Files", "*.*")],
            )
            if p:
                try:
                    prof = load_sdm_profile(p)
                    self.custom_sdm_profile = prof
                    self.var_custom_sdm_path.set(p)
                    self.settings["custom_sdm_profile"] = p
                    save_settings(self.settings)
                    self.var_status.set(f"Loaded custom {prof['order']}-order SDM profile: {prof['name']}")
                except Exception as exc:
                    messagebox.showerror("Invalid SDM Profile", str(exc))
                    self.var_sdm_order.set("5th-Order CRFB")
            elif self.custom_sdm_profile is None:
                self.var_sdm_order.set("5th-Order CRFB")

    def _on_tree_drag_start(self, evt):
        row = self.tree.identify_row(evt.y)
        self._drag_src_idx = int(row) if row and row.isdigit() else None

    def _on_tree_drag_motion(self, evt):
        if self._drag_src_idx is None:
            return
        row = self.tree.identify_row(evt.y)
        if not row or not row.isdigit():
            return
        dst = int(row)
        entries = self._active_entries()
        if 0 <= self._drag_src_idx < len(entries) and 0 <= dst < len(entries) and dst != self._drag_src_idx:
            item = entries.pop(self._drag_src_idx)
            entries.insert(dst, item)
            self._drag_src_idx = dst
            self._refresh_tree()
            self.tree.selection_set(str(dst))

    def _on_tree_drag_end(self, _evt):
        self._drag_src_idx = None

    def _refresh_tree(self):
        s_label = f"Stereo 2.0 ({len(self.stereo_entries)})"
        m_label = f"Multichannel 5.0 / 5.1 ({len(self.mch_entries)})"
        self.seg_area.configure(values=[s_label, m_label])
        self.seg_area.set(s_label if self.active_tab == "stereo" else m_label)

        entries = self._active_entries()
        self.tree.delete(*self.tree.get_children())
        for idx, entry in enumerate(entries):
            t = entry.track
            if getattr(t, "iso_source_path", ""):
                ext = "ISO-DST" if getattr(t, "iso_is_dst", False) else "ISO-DSD"
                src_name = os.path.basename(t.iso_source_path)
            else:
                ext = os.path.splitext(entry.path)[1].lstrip(".").upper()
                src_name = os.path.basename(entry.path)
            tag = "even" if idx % 2 else "odd"
            self.tree.insert(
                "", "end", iid=str(idx), tags=(tag,),
                values=(
                    f"{idx + 1:02d}",
                    t.title,
                    t.artist or self.var_artist.get() or "—",
                    _fmt_channels(t.channels),
                    ext,
                    _fmt_duration(t.duration_seconds),
                    src_name,
                ),
            )

        total_tracks = len(self.stereo_entries) + len(self.mch_entries)
        total_dur = sum(e.track.duration_seconds for e in (self.stereo_entries or self.mch_entries))
        areas = []
        if self.stereo_entries:
            areas.append("2.0")
        if self.mch_entries:
            areas.append(_fmt_channels(self.mch_entries[0].track.channels))
        area_str = " + ".join(areas) if areas else "No areas"
        self.var_summary.set(f"{area_str}  •  {total_tracks} track(s)  •  {_fmt_duration(total_dur)}")

    def _add_from_iso(self):
        if self.building:
            return
        iso_path = filedialog.askopenfilename(
            title="Select Source SACD ISO to Import Tracks From",
            filetypes=[("SACD ISO Image (*.iso)", "*.iso"), ("All Files", "*.*")],
        )
        if not iso_path:
            return
        dlg = PickIsoTracksDialog(self, iso_path)
        self.wait_window(dlg)
        if not dlg.selected_tracks:
            return
        added_mch = False
        added_stereo = False
        for trk in dlg.selected_tracks:
            ent = TrackEntry(path=trk.iso_source_path or iso_path, track=trk)
            if trk.channels == 2:
                self.stereo_entries.append(ent)
                added_stereo = True
            else:
                self.mch_entries.append(ent)
                added_mch = True
        if dlg.disc:
            if not self.var_album.get() and dlg.disc.album_title:
                self.var_album.set(dlg.disc.album_title)
            if not self.var_artist.get() and dlg.disc.album_artist:
                self.var_artist.set(dlg.disc.album_artist)
            if dlg.disc.year and self.var_year.get() == "2026":
                self.var_year.set(str(dlg.disc.year))
            if not self.var_catalog.get() or self.var_catalog.get() == "SACD-0001":
                if dlg.disc.catalog:
                    self.var_catalog.set(dlg.disc.catalog)
        if added_mch and not added_stereo:
            self.active_tab = "mch"
        elif added_stereo and not added_mch:
            self.active_tab = "stereo"
        if not self.var_output.get():
            folder = os.path.dirname(iso_path)
            name = (self.var_album.get() or "sacd_compilation").strip()
            safe_name = "".join(c if c not in r'\/:*?"<>|' else "_" for c in name)
            self.var_output.set(os.path.join(folder, f"{safe_name}.iso"))
        self._refresh_tree()
        self.var_status.set(f"Imported {len(dlg.selected_tracks)} track(s) losslessly from {os.path.basename(iso_path)}.")

    def _open_create_lookup(self):
        first_isrc = next((e.track.isrc for e in self._active_entries() if getattr(e.track, "isrc", "")), "")
        OnlineLookupDialog(
            self,
            album=self.var_album.get(),
            artist=self.var_artist.get(),
            catalog=self.var_catalog.get(),
            isrc=first_isrc,
            on_apply=self._apply_create_lookup,
        )

    def _apply_create_lookup(self, details: dict):
        if details.get("title"):
            self.var_album.set(details["title"])
        if details.get("artist"):
            self.var_artist.set(details["artist"])
        if details.get("year"):
            self.var_year.set(str(details["year"]))
        if details.get("catalog"):
            self.var_catalog.set(details["catalog"])
        if details.get("publisher"):
            self.var_publisher.set(details["publisher"])
        if details.get("genre"):
            g = str(details["genre"])
            for choice in GENRE_CHOICES:
                if choice.lower() == g.lower() or g.lower() in choice.lower():
                    self.var_genre.set(choice)
                    break
        if details.get("cover_path"):
            self._set_cover_preview(details["cover_path"])
        mb_tracks = details.get("tracks") or []
        for entries in (self.stereo_entries, self.mch_entries):
            for idx, ent in enumerate(entries):
                if idx < len(mb_tracks):
                    mt = mb_tracks[idx]
                    if mt.get("title"):
                        ent.track.title = mt["title"]
                    if mt.get("performer"):
                        ent.track.artist = mt["performer"]
                    if mt.get("isrc"):
                        ent.track.isrc = mt["isrc"]
        self._refresh_tree()
        self.var_status.set("Applied online metadata & cover art from MusicBrainz.")

    def _open_create_spectrum(self):
        entries = self._active_entries()
        if not entries:
            messagebox.showinfo("No Tracks", "Add a track first to analyze its spectrum & DR14.")
            return
        sel = self.tree.selection()
        idx = int(sel[0]) if sel else 0
        if idx < 0 or idx >= len(entries):
            return
        entry = entries[idx]
        trk = entry.track
        if getattr(trk, "iso_source_path", ""):
            iso_p = trk.iso_source_path
            a_idx = trk.iso_area_index
            t_idx = trk.iso_track_index
            title = trk.title
            def _loader():
                disc = inspect_sacd_iso(iso_p)
                area = disc.areas[a_idx]
                iso_trk = area.tracks[t_idx]
                tmp_dir = tempfile.mkdtemp(prefix="sacd_spec_")
                try:
                    dsf_path = os.path.join(tmp_dir, "track.dsf")
                    frames, is_dst = _extract_raw_frames(disc, iso_trk.start_lsn, iso_trk.length_lsn)
                    _produce_dsf_from_frames(frames, is_dst, area.channels, area.sample_rate, dsf_path, b"")
                    return compute_dsd_spectrum_and_waveform(dsf_path, title=title, pcm_lpf_hz=30000)
                finally:
                    shutil.rmtree(tmp_dir, ignore_errors=True)
            SpectrumAnalyzerDialog(self, title, _loader, lpf_cutoff_hz=30000)
        else:
            p = entry.path
            title = trk.title
            SpectrumAnalyzerDialog(self, title, lambda fp=p, nm=title: compute_file_analysis(fp, title=nm))

    def _load_paths(self, paths: List[str]):
        if not paths or self.building:
            return
        self.var_status.set(f"Scanning {len(paths)} file(s)...")
        self.progress.set(0)

        def worker():
            loaded: List[TrackEntry] = []
            errors: List[str] = []
            total = len(paths)
            for idx, p in enumerate(paths):
                fname = os.path.basename(p)
                self.after(0, lambda i=idx, fn=fname: (
                    self.progress.set(i / max(1, total)),
                    self.var_status.set(f"Scanning {i + 1}/{total}: {fn}"),
                ))
                try:
                    if os.path.splitext(p)[1].lower() == ".cue":
                        for trk in probe_cue_tracks(p):
                            if trk.channels not in (2, 4, 5, 6):
                                raise ValueError(f"Unsupported channel count: {trk.channels}ch")
                            loaded.append(TrackEntry(path=trk.source_path, track=trk))
                    else:
                        trk = probe_dsd_track(p)
                        if trk.channels not in (2, 4, 5, 6):
                            raise ValueError(f"Unsupported channel count: {trk.channels}ch (expected 2, 4, 5, or 6)")
                        loaded.append(TrackEntry(path=p, track=trk))
                except Exception as exc:
                    errors.append(f"{fname}: {exc}")
            self.after(0, lambda: self._finish_load_paths(loaded, errors))

        threading.Thread(target=worker, daemon=True).start()

    def _finish_load_paths(self, loaded: List[TrackEntry], errors: List[str]):
        added_mch = False
        added_stereo = False
        for entry in loaded:
            trk = entry.track
            if trk.channels == 2:
                self.stereo_entries.append(entry)
                added_stereo = True
            else:
                self.mch_entries.append(entry)
                added_mch = True

            if not self.var_album.get() and trk.album:
                self.var_album.set(trk.album)
            if not self.var_artist.get() and (trk.album_artist or trk.artist):
                self.var_artist.set(trk.album_artist or trk.artist)
            if trk.year and self.var_year.get() == "2026":
                self.var_year.set(str(trk.year))
            if trk.genre and self.var_genre.get() == "Not Specified":
                for choice in GENRE_CHOICES:
                    if choice.lower() in trk.genre.lower() or trk.genre.lower() in choice.lower():
                        self.var_genre.set(choice)
                        break

        if added_mch and not added_stereo:
            self.active_tab = "mch"
        elif added_stereo and not added_mch:
            self.active_tab = "stereo"

        first_entry = (self.stereo_entries or self.mch_entries or [None])[0]
        if first_entry:
            src_ref = first_entry.track.iso_source_path or first_entry.path
            if not self.var_cover.get():
                found_cov = find_cover_art_near(src_ref)
                if found_cov:
                    self._set_cover_preview(found_cov)
            if not self.var_output.get():
                folder = os.path.dirname(src_ref)
                name = (self.var_album.get() or "sacd_album").strip()
                safe_name = "".join(c if c not in r'\/:*?"<>|' else "_" for c in name)
                self.var_output.set(os.path.join(folder, f"{safe_name}.iso"))

        self.progress.set(0)
        self._refresh_tree()
        if loaded:
            self.var_status.set(f"Loaded {len(loaded)} track(s).")
        elif errors:
            self.var_status.set("No valid audio files loaded.")
        if errors:
            messagebox.showwarning("Some Files Skipped", "\n".join(errors))

    def _add_files(self):
        paths = filedialog.askopenfilenames(
            title="Select Audio Files or CUE Sheet",
            filetypes=[
                ("All Supported (*.dsf, *.dff, *.wv, *.flac, *.wav, *.aiff, *.m4a, *.cue)", "*.dsf *.dff *.wv *.flac *.wav *.aiff *.aif *.m4a *.cue"),
                ("DSD Audio (*.dsf, *.dff, *.wv)", "*.dsf *.dff *.wv"),
                ("PCM Audio (*.flac, *.wav, *.aiff, *.m4a)", "*.flac *.wav *.aiff *.aif *.m4a"),
                ("CUE Sheet (*.cue)", "*.cue"),
                ("All Files", "*.*"),
            ],
        )
        if paths:
            self._load_paths(list(paths))

    def _add_folder(self):
        folder = filedialog.askdirectory(title="Select Folder Containing Audio Files")
        if not folder:
            return
        files = sorted(
            os.path.join(folder, f)
            for f in os.listdir(folder)
            if os.path.splitext(f)[1].lower() in SUPPORTED_AUDIO_EXTS
        )
        if not files:
            messagebox.showinfo("No Supported Files", "No .dsf, .dff, .wv, .flac, .wav, .aiff, or .m4a files found.")
            return
        self._load_paths(files)

    def _move_selected(self, delta: int):
        entries = self._active_entries()
        sel = [int(i) for i in self.tree.selection()]
        if not sel:
            return
        if delta < 0:
            for idx in sel:
                if idx > 0:
                    entries[idx - 1], entries[idx] = entries[idx], entries[idx - 1]
            new_sel = [max(0, i - 1) for i in sel]
        else:
            for idx in reversed(sel):
                if idx < len(entries) - 1:
                    entries[idx + 1], entries[idx] = entries[idx], entries[idx + 1]
            new_sel = [min(len(entries) - 1, i + 1) for i in sel]
        self._refresh_tree()
        self.tree.selection_set([str(i) for i in new_sel])

    def _edit_selected(self):
        entries = self._active_entries()
        sel = self.tree.selection()
        if not sel:
            return
        idx = int(sel[0])
        entry = entries[idx]
        dlg = EditTrackDialog(self, entry)
        self.wait_window(dlg)
        if dlg.result:
            title, artist, composer, songwriter, arranger, isrc, pregap = dlg.result
            if title:
                entry.track.title = title
            entry.track.artist = artist
            entry.track.composer = composer
            entry.track.songwriter = songwriter
            entry.track.arranger = arranger
            entry.track.isrc = isrc
            entry.track.pregap_sec = pregap
            self._refresh_tree()
            self.tree.selection_set(str(idx))

    def _remove_selected(self):
        entries = self._active_entries()
        for idx in sorted((int(i) for i in self.tree.selection()), reverse=True):
            entries.pop(idx)
        self._refresh_tree()

    def _clear_tab(self):
        self._active_entries().clear()
        self._refresh_tree()

    def _browse_output(self):
        path = filedialog.asksaveasfilename(
            title="Save SACD ISO As", defaultextension=".iso",
            filetypes=[("SACD ISO Image (*.iso)", "*.iso"), ("All Files", "*.*")],
        )
        if path:
            self.var_output.set(path)

    def _cancel_build(self):
        if self.building:
            self.build_cancel.set()
            self.var_status.set("Cancelling after current track...")

    def _start_build(self):
        if self.building:
            return
        if not self.stereo_entries and not self.mch_entries:
            messagebox.showerror("No Tracks", "Please add at least one Stereo or Multichannel track.")
            return
        out_path = self.var_output.get().strip()
        if not out_path:
            messagebox.showerror("No Output File", "Please choose an output .iso file path.")
            return
        try:
            year = int(self.var_year.get().strip() or "2026")
        except ValueError:
            messagebox.showerror("Invalid Year", "Release year must be a number (e.g. 2026).")
            return
        try:
            crossfade_sec = max(0.0, float(self.var_crossfade.get().strip() or "0"))
        except ValueError:
            messagebox.showerror("Invalid Crossfade", "Crossfade duration must be a number (seconds, e.g. 0.0).")
            return

        sdm_order = SDM_ORDER_GUI_MAP.get(self.var_sdm_order.get(), "5th")
        if sdm_order == "custom" and self.custom_sdm_profile is None:
            messagebox.showerror("Custom SDM Profile Missing", "Select a valid Custom SDM JSON coefficients profile.")
            return

        album_title = self.var_album.get().strip() or "SACD Album"
        album_artist = self.var_artist.get().strip() or "Unknown Artist"
        catalog = self.var_catalog.get().strip() or "SACD-0001"
        genre = self.var_genre.get().strip()
        publisher = self.var_publisher.get().strip()
        copyright_str = self.var_copyright.get().strip()
        use_dst = self.var_use_dst.get()
        gapless = bool(self.var_gapless.get())
        sdm_dither = SDM_DITHER_GUI_MAP.get(self.var_sdm_dither.get(), "tpdf")
        dsd_preset = DSD_PRESET_GUI_MAP.get(self.var_dsd_preset.get(), "balanced")
        auto_downmix = bool(self.var_auto_downmix.get())
        dc_block = bool(self.var_dc_block.get())
        phase_invert = bool(self.var_phase_invert.get())
        channel_map = CH_MAP_GUI_MAP.get(self.var_ch_map.get(), "default")
        pre_sdm_limiter = PRE_SDM_LIMITER_GUI_MAP.get(self.var_pre_sdm_limiter.get(), "off")
        target_lufs = TARGET_LUFS_GUI_MAP.get(self.var_target_lufs.get(), None)
        lufs_mode = LUFS_MODE_GUI_MAP.get(self.var_lufs_mode.get(), "album")
        hdcd_mode = HDCD_MODE_GUI_MAP.get(self.var_hdcd_mode.get(), "off")
        deemphasis_mode = DEEMPH_MODE_GUI_MAP.get(self.var_deemph_mode.get(), "off")
        sel_gain = ALBUM_GAIN_GUI_MAP.get(self.var_album_gain.get(), "pcm_-6")
        auto_headroom = (sel_gain == "auto")
        pcm_gain_db = -6.0 if sel_gain == "pcm_-6" else 0.0
        album_gain_db = 0.0 if sel_gain in ("auto", "pcm_-6") else float(sel_gain)
        workers = self._workers()
        custom_profile = self.custom_sdm_profile if sdm_order == "custom" else None
        stereo_tracks = [e.track for e in self.stereo_entries]
        mch_tracks = [e.track for e in self.mch_entries]

        from sacd_studio.core.disk_check import check_disk_space, estimate_iso_build_bytes
        from sacd_studio.core.progress import ProgressTracker

        est_out, est_tmp = estimate_iso_build_bytes(stereo_tracks, mch_tracks, use_dst)
        dcheck = check_disk_space(out_path, est_out, est_tmp)
        if not dcheck.ok:
            if not messagebox.askyesno("Low Disk Space Warning", f"{dcheck.message}\n\nContinue anyway?"):
                return

        total_audio_sec = sum(max(0.0, float(t.duration_seconds or 0.0)) for t in stereo_tracks) + sum(
            max(0.0, float(t.duration_seconds or 0.0)) for t in mch_tracks
        )
        want_verify = bool(self.var_auto_verify.get())
        want_reports = bool(self.var_auto_verify_reports.get())

        self.building = True
        self.build_cancel.clear()
        self.btn_build.configure(state="disabled", text="Building...")
        self.btn_build_cancel.configure(state="normal")
        self.progress.set(0)
        tracker = ProgressTracker(audio_duration_sec=total_audio_sec, total_bytes=est_out)

        def on_progress(step, total, msg):
            frac, label = tracker.update(step, total, msg)
            self.after(0, lambda f=frac, m=label: (self.progress.set(f), self.var_status.set(m)))

        def worker():
            try:
                build_sacd_iso(
                    tracks=stereo_tracks or None,
                    mch_tracks=mch_tracks or None,
                    output_iso_path=out_path,
                    album_title=album_title,
                    album_artist=album_artist,
                    catalog=catalog,
                    year=year,
                    genre=genre,
                    publisher=publisher,
                    copyright_str=copyright_str,
                    progress_cb=on_progress,
                    use_dst=use_dst,
                    cancel_event=self.build_cancel,
                    gapless=gapless,
                    crossfade_sec=crossfade_sec,
                    sdm_order=sdm_order,
                    sdm_dither=sdm_dither,
                    dsd_preset=dsd_preset,
                    custom_profile=custom_profile,
                    auto_stereo_downmix=auto_downmix,
                    dc_block=dc_block,
                    phase_invert=phase_invert,
                    channel_map=channel_map,
                    workers=workers,
                    pre_sdm_limiter=pre_sdm_limiter,
                    hdcd_mode=hdcd_mode,
                    deemphasis_mode=deemphasis_mode,
                    target_lufs=target_lufs,
                    lufs_mode=lufs_mode,
                    gain_db=album_gain_db,
                    auto_headroom=auto_headroom,
                    pcm_gain_db=pcm_gain_db,
                )
                extra_note = ""
                if want_verify or want_reports:
                    from sacd_studio.core.sacd_extractor import format_iso_info_report, inspect_sacd_iso, verify_sacd_iso
                    self.after(0, lambda: self.var_status.set("Auto-verifying built SACD ISO..."))
                    built_disc = inspect_sacd_iso(out_path)
                    rep = verify_sacd_iso(built_disc, cancel_event=self.build_cancel, compute_fingerprints=False)
                    extra_note = f" • Verify: {'PASSED' if rep.passed else f'FAILED ({len(rep.errors)} err)'}"
                    if want_reports:
                        stem = os.path.splitext(out_path)[0]
                        info_p = f"{stem}_info.txt"
                        with open(info_p, "w", encoding="utf-8") as fh:
                            fh.write(format_iso_info_report(built_disc, verify_report=rep))
                        try:
                            from sacd_studio.dsp.loudness import generate_album_dr_report
                            dr_p = f"{stem}_DR.txt"
                            generate_album_dr_report(out_path, dr_p, workers=workers, cancel_event=self.build_cancel)
                            extra_note += " • Saved _info.txt + _DR.txt"
                        except Exception:
                            extra_note += " • Saved _info.txt"
                self.after(0, lambda en=extra_note: self._on_build_done(out_path, None, en))
            except Exception as exc:
                self.after(0, lambda e=exc: self._on_build_done(out_path, e, ""))

        threading.Thread(target=worker, daemon=True).start()

    def _on_build_done(self, out_path: str, error: Optional[Exception], extra_note: str = ""):
        self.building = False
        self.btn_build.configure(state="normal", text="Build SACD ISO")
        self.btn_build_cancel.configure(state="disabled")
        if isinstance(error, BuildCancelledError):
            self.progress.set(0)
            self.var_status.set("Build cancelled.")
        elif error:
            self.var_status.set(f"Error: {error}")
            messagebox.showerror("Build Failed", str(error))
        else:
            self.last_built_iso = out_path
            if hasattr(self, "btn_build_burn"):
                self.btn_build_burn.configure(state="normal")
            # Save optimized Cover.jpg (<= 1400 px) alongside the authored ISO
            cov = self.var_cover.get().strip()
            if cov and os.path.isfile(cov):
                iso_dir = os.path.dirname(os.path.abspath(out_path))
                try:
                    from sacd_studio.core.artwork import prepare_cover_for_iso_dir
                    prepare_cover_for_iso_dir(cov, iso_dir, max_dim=1400)
                except Exception:
                    dst_cov = os.path.join(iso_dir, f"Cover{os.path.splitext(cov)[1].lower()}")
                    if os.path.abspath(cov) != os.path.abspath(dst_cov):
                        try:
                            shutil.copy2(cov, dst_cov)
                        except OSError:
                            pass
            self.progress.set(1.0)
            sz_mb = os.path.getsize(out_path) / (1024 * 1024)
            self.var_status.set(f"100% — Built {os.path.basename(out_path)} ({sz_mb:.2f} MB){extra_note}")
            messagebox.showinfo("Success", f"SACD ISO created successfully:\n{out_path}{extra_note}")

    def _run_create_preflight(self):
        if self.building:
            return
        entries = self.stereo_entries if self.active_tab == "stereo" else self.mch_entries
        if not entries:
            messagebox.showinfo("No Tracks", "Add one or more tracks before running the Pre-Flight check.", parent=self)
            return
        from sacd_studio.dsp.preflight import format_preflight_report, run_tracks_preflight

        tracks = [e.track for e in entries if getattr(e, "track", None) is not None]
        self.btn_preflight.configure(state="disabled", text="Checking...")
        self.var_status.set("Running Pre-Flight loudness / True-Peak / DC offset check...")

        def on_prog(step, total, msg):
            pct = int(round(100.0 * float(step) / max(1.0, float(total))))
            if self.winfo_exists():
                self.after(0, lambda p=pct, m=msg: self.var_status.set(f"{p}% — {m}"))

        def worker():
            try:
                rep = run_tracks_preflight(tracks, progress_cb=on_prog)
                txt = format_preflight_report(rep)
                if self.winfo_exists():
                    self.after(0, lambda r=rep, t=txt: _show(r, t))
            except Exception as exc:
                if self.winfo_exists():
                    self.after(0, lambda e=str(exc): _show_err(e))

        def _show(rep, txt):
            self.btn_preflight.configure(state="normal", text="Pre-Flight")
            self.var_status.set(
                f"Pre-Flight complete: {'CLEAN (0 warnings)' if rep.passed else f'{rep.warning_count} warning(s) found'}."
            )
            win = ctk.CTkToplevel(self)
            win.title("Pre-Flight Loudness & True-Peak Report")
            win.geometry("820x480")
            win.configure(fg_color=BG_CARD)
            win.transient(self)
            box = ctk.CTkTextbox(win, fg_color=BG_INPUT, border_color=BORDER, border_width=1, text_color=TEXT_MAIN, font=ctk.CTkFont(family="Consolas", size=11))
            box.pack(fill="both", expand=True, padx=14, pady=(14, 10))
            box.insert("1.0", txt)
            box.configure(state="disabled")
            ctk.CTkButton(win, text="Close", width=96, height=30, corner_radius=8, fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, command=win.destroy).pack(pady=(0, 12))

        def _show_err(err):
            self.btn_preflight.configure(state="normal", text="Pre-Flight")
            self.var_status.set(f"Pre-Flight failed: {err}")
            messagebox.showerror("Pre-Flight Error", err, parent=self)

        threading.Thread(target=worker, daemon=True).start()
