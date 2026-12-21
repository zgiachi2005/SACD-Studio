"""Main window shell for SACD Studio integrating all workspace tabs, dialogs, shortcuts, and Drag & Drop."""

import os
import threading
import tkinter as tk
import webbrowser
from tkinter import messagebox
from typing import List, Optional

import customtkinter as ctk

try:
    import windnd
except ImportError:
    windnd = None

from sacd_studio.core.dsd_reader import load_sdm_profile
from sacd_studio.core.sacd_extractor import DEFAULT_FILENAME_TEMPLATE, SacdDiscInfo, SacdVerifyReport
from sacd_studio.services.audio_player import QuickAuditionPlayer
from sacd_studio.services.tools_manager import (
    APP_VERSION,
    check_for_github_update,
    get_parallel_workers,
    load_settings,
    save_settings,
)
from sacd_studio.services.watch_folder import WatchFolderService
from sacd_studio.ui.dialogs import (
    EditIsoMetadataDialog,
    EditTrackDialog,
    OnlineLookupDialog,
    PickIsoTracksDialog,
    SpectrumAnalyzerDialog,
    ToolsSettingsDialog,
    attach_tooltip,
)
from sacd_studio.ui.tabs import (
    BatchTabMixin,
    BurnTabMixin,
    CreateTabMixin,
    ExtractTabMixin,
    InspectTabMixin,
    LibraryTabMixin,
    TranscodeTabMixin,
)
from sacd_studio.ui.theme import *  # noqa: F403
from sacd_studio.ui.theme import _find_icon_path, _fmt_channels, _fmt_duration, _open_folder_in_explorer
from sacd_studio.ui.widgets import AuditionBarMixin, configure_treeview_style


class SacdBuilderApp(
    CreateTabMixin,
    ExtractTabMixin,
    InspectTabMixin,
    BatchTabMixin,
    TranscodeTabMixin,
    BurnTabMixin,
    LibraryTabMixin,
    AuditionBarMixin,
    ctk.CTk,
):
    def __init__(self):
        super().__init__()
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")

        self.settings = load_settings()
        self.ui_mode = "expert" if str(self.settings.get("ui_mode", "basic")).strip().lower() == "expert" else "basic"
        self.var_ui_mode = tk.StringVar(value="Expert Mode" if self.ui_mode == "expert" else "Basic Mode")

        self.title(f"SACD Studio v{APP_VERSION} — Mastering & Archival Suite")
        self.geometry("1280x880")
        self.minsize(1100, 760)
        self.configure(fg_color=BG_APP)

        ico = _find_icon_path()
        if ico:
            try:
                self.iconbitmap(ico)
            except Exception:
                pass

        # Authoring state
        self.stereo_entries: List[TrackEntry] = []
        self.mch_entries: List[TrackEntry] = []
        self.active_tab = "stereo"
        self.building = False
        self.build_cancel = threading.Event()
        self.last_built_iso = ""
        self._drag_src_idx: Optional[int] = None

        self.var_album = tk.StringVar(value="")
        self.var_artist = tk.StringVar(value="")
        self.var_year = tk.StringVar(value="2026")
        self.var_catalog = tk.StringVar(value="SACD-0001")
        self.var_genre = tk.StringVar(value="Not Specified")
        self.var_publisher = tk.StringVar(value="")
        self.var_copyright = tk.StringVar(value="")
        self.var_output = tk.StringVar(value="")
        self.var_cover = tk.StringVar(value="")
        self.cover_ctk_img = None
        self.var_use_dst = tk.BooleanVar(value=False)
        self.var_sdm_order = tk.StringVar(value=self.settings.get("default_sdm_order", "5th-Order CRFB"))
        self.var_sdm_dither = tk.StringVar(value=self.settings.get("default_sdm_dither", "TPDF"))
        self.var_dsd_preset = tk.StringVar(value=self.settings.get("default_dsd_preset", "Balanced (SoXR)"))
        self.custom_sdm_profile: Optional[dict] = None
        self.var_custom_sdm_path = tk.StringVar(value=self.settings.get("custom_sdm_profile", ""))
        if self.var_custom_sdm_path.get() and os.path.isfile(self.var_custom_sdm_path.get()):
            try:
                self.custom_sdm_profile = load_sdm_profile(self.var_custom_sdm_path.get())
            except Exception:
                self.custom_sdm_profile = None
        self.var_auto_downmix = tk.BooleanVar(value=False)
        self.var_dc_block = tk.BooleanVar(value=False)
        self.var_phase_invert = tk.BooleanVar(value=False)
        self.var_ch_map = tk.StringVar(value="Default Layout")
        self.var_gapless = tk.BooleanVar(value=True)
        self.var_crossfade = tk.StringVar(value="0.0")
        self.var_pre_sdm_limiter = tk.StringVar(value="Off")
        self.var_target_lufs = tk.StringVar(value="Off")
        self.var_lufs_mode = tk.StringVar(value="Album LUFS")
        self.var_hdcd_mode = tk.StringVar(value="Off")
        self.var_deemph_mode = tk.StringVar(value="Off")
        self.var_album_gain = tk.StringVar(value="-6 dB (PCM SACD Ref)")
        self.var_dsp_pill = tk.StringVar(value="-6 dB PCM • 5th CRFB")
        for _dsp_v in (
            self.var_sdm_order,
            self.var_sdm_dither,
            self.var_dsd_preset,
            self.var_auto_downmix,
            self.var_dc_block,
            self.var_phase_invert,
            self.var_ch_map,
            self.var_pre_sdm_limiter,
            self.var_target_lufs,
            self.var_lufs_mode,
            self.var_hdcd_mode,
            self.var_deemph_mode,
            self.var_album_gain,
            self.var_use_dst,
            self.var_gapless,
            self.var_crossfade,
        ):
            _dsp_v.trace_add("write", lambda *_a: self._update_dsp_pill() if hasattr(self, "lbl_dsp_pill") else None)
        self.var_status = tk.StringVar(value="Ready — Drop files/folders/.cue/.sacdproj here, or click + Add Files.")
        self.var_summary = tk.StringVar(value="No areas  •  0 track(s)  •  00:00")

        # Extractor state
        self.ext_disc: Optional[SacdDiscInfo] = None
        self.ext_area_idx: int = 0
        self.extracting = False
        self.ext_cancel = threading.Event()
        self.last_ext_dir = ""
        self.last_ext_cd_cue = ""
        self.ext_loudness_map: dict = {}
        self.ext_album_rg_info = ""

        self.var_ext_iso = tk.StringVar(value="")
        self.var_ext_outdir = tk.StringVar(value="")
        self.var_ext_cover = tk.StringVar(value="")
        self.var_ext_fmt = tk.StringVar(value="DSF (.dsf)")
        self.var_ext_rate = tk.StringVar(value="88.2 kHz")
        self.var_ext_gain = tk.StringVar(value="+6 dB")
        self.var_ext_lpf = tk.StringVar(value="30 kHz")
        self.var_ext_limiter = tk.StringVar(value=self.settings.get("default_limiter", "-0.1 dBFS Limiter"))
        self.var_ext_template = tk.StringVar(value=self.settings.get("default_filename_template", DEFAULT_FILENAME_TEMPLATE))
        self.var_ext_rg = tk.BooleanVar(value=bool(self.settings.get("default_replaygain", False)))
        self.var_ext_cue = tk.BooleanVar(value=True)
        self.var_ext_embed_cue = tk.BooleanVar(value=False)
        self.var_ext_single_file = tk.BooleanVar(value=False)
        self.var_ext_downmix = tk.StringVar(value="Off (Native Ch)")
        self.var_ext_dc_block = tk.BooleanVar(value=False)
        self.var_ext_phase_invert = tk.BooleanVar(value=False)
        self.var_ext_ch_map = tk.StringVar(value="Default Layout")
        self.var_ext_target_lufs = tk.StringVar(value="Off")
        self.var_ext_lufs_mode = tk.StringVar(value="Album LUFS")
        self.var_ext_deemph = tk.BooleanVar(value=False)
        self.var_ext_cd_dither = tk.StringVar(value="TPDF")
        self.var_ext_dsp_pill = tk.StringVar(value="DSD Direct (No PCM DSP)")
        for _ext_v in (
            self.var_ext_fmt,
            self.var_ext_rate,
            self.var_ext_gain,
            self.var_ext_lpf,
            self.var_ext_limiter,
            self.var_ext_downmix,
            self.var_ext_dc_block,
            self.var_ext_phase_invert,
            self.var_ext_ch_map,
            self.var_ext_target_lufs,
            self.var_ext_lufs_mode,
            self.var_ext_deemph,
            self.var_ext_cd_dither,
        ):
            _ext_v.trace_add("write", lambda *_a: self._update_ext_dsp_pill() if hasattr(self, "lbl_ext_dsp_pill") else None)
        self.var_ext_info = tk.StringVar(value="Drop an SACD .iso file here or click Open SACD ISO...")
        self.var_ext_status = tk.StringVar(value="Ready.")

        # Inspector & Shrink state
        self.insp_disc: Optional[SacdDiscInfo] = None
        self.insp_area_idx: int = 0
        self.insp_report: Optional[SacdVerifyReport] = None
        self.insp_busy = False
        self.insp_cancel = threading.Event()
        self.last_reauth_iso = ""

        self.var_insp_iso = tk.StringVar(value="")
        self.var_insp_summary = tk.StringVar(value="Open an SACD .iso to inspect Scarlet Book layout, bitrate, LSN map, verify integrity, or shrink.")
        self.var_insp_details = tk.StringVar(value="")
        self.var_insp_status = tk.StringVar(value="Ready.")
        self.var_shrink_mode = tk.StringVar(value="DST Compress (~50%)")
        self.var_shrink_dst = tk.BooleanVar(value=True)
        self.var_insp_fingerprints = tk.BooleanVar(value=True)
        self.var_auto_verify = tk.BooleanVar(value=False)
        self.var_auto_verify_reports = tk.BooleanVar(value=False)

        # Batch Queue & Watch Folder state
        self.batch_jobs: List[BatchJob] = []
        self.batch_running = False
        self.batch_cancel = threading.Event()
        self.watch_service: Optional[WatchFolderService] = None
        self.var_batch_dst = tk.BooleanVar(value=False)
        self.var_batch_sdm = tk.StringVar(value="5th-Order CRFB")
        self.var_batch_preset = tk.StringVar(value="Balanced (SoXR)")
        self.var_batch_fmt = tk.StringVar(value="DSF (.dsf)")
        self.var_batch_area = tk.StringVar(value="Auto")
        self.var_batch_rate = tk.StringVar(value="88.2 kHz")
        self.var_batch_gain = tk.StringVar(value="+6 dB")
        self.var_batch_lpf = tk.StringVar(value="30 kHz")
        self.var_batch_limiter = tk.StringVar(value="-0.1 dBFS Limiter")
        self.var_batch_rg = tk.BooleanVar(value=False)
        self.var_batch_cue = tk.BooleanVar(value=True)
        self.var_batch_shrink = tk.StringVar(value="DST Compress")
        self.var_batch_pill = tk.StringVar(value="")
        for _batch_v in (
            self.var_batch_dst,
            self.var_batch_sdm,
            self.var_batch_preset,
            self.var_batch_fmt,
            self.var_batch_area,
            self.var_batch_rate,
            self.var_batch_gain,
            self.var_batch_lpf,
            self.var_batch_limiter,
            self.var_batch_rg,
            self.var_batch_cue,
            self.var_batch_shrink,
        ):
            _batch_v.trace_add("write", lambda *_a: self._update_batch_pill() if hasattr(self, "lbl_batch_pill") else None)
        self.var_watch_dir = tk.StringVar(value=self.settings.get("watch_folder", ""))
        self.var_watch_active = tk.BooleanVar(value=False)
        self.var_batch_status = tk.StringVar(value="Ready — Queue album folders, ISOs, or DSD128+ transcodes.")

        # Expert Workspace Transcoder state
        self.transcode_items: List[dict] = []
        self.transcoding = False
        self.transcode_cancel = threading.Event()
        self.last_tc_cd_cue = ""
        self.tc_custom_sdm_profile = self.custom_sdm_profile
        self.var_tc_outdir = tk.StringVar(value="")
        self.var_tc_fmt = tk.StringVar(value="DSF (.dsf)")
        self.var_tc_sdm_order = tk.StringVar(value="7th-Order CRFB")
        self.var_tc_sdm_dither = tk.StringVar(value="TPDF")
        self.var_tc_dsd_preset = tk.StringVar(value="Archival (Max)")
        self.var_tc_pre_sdm_limiter = tk.StringVar(value="Off")
        self.var_tc_target_lufs = tk.StringVar(value="Off")
        self.var_tc_hdcd = tk.StringVar(value="Off")
        self.var_tc_deemph = tk.StringVar(value="Off")
        self.var_tc_dc_block = tk.BooleanVar(value=False)
        self.var_tc_phase_invert = tk.BooleanVar(value=False)
        self.var_tc_ch_map = tk.StringVar(value="Default Layout")
        self.var_tc_gain = tk.StringVar(value="0 dB")
        self.var_tc_cd_gain = tk.StringVar(value="+6 dB (SACD Ref)")
        self.var_tc_cd_dither = tk.StringVar(value="TPDF")
        self.var_tc_cd_clip_guard = tk.StringVar(value="Auto-Safe Gain (-0.1 dBTP)")
        self.var_tc_dsp_pill = tk.StringVar(value="")
        for _tc_v in (
            self.var_tc_fmt,
            self.var_tc_sdm_order,
            self.var_tc_sdm_dither,
            self.var_tc_dsd_preset,
            self.var_tc_pre_sdm_limiter,
            self.var_tc_target_lufs,
            self.var_tc_hdcd,
            self.var_tc_deemph,
            self.var_tc_dc_block,
            self.var_tc_phase_invert,
            self.var_tc_ch_map,
            self.var_tc_gain,
            self.var_tc_cd_gain,
            self.var_tc_cd_dither,
            self.var_tc_cd_clip_guard,
        ):
            _tc_v.trace_add("write", lambda *_a: self._update_tc_dsp_pill() if hasattr(self, "lbl_tc_dsp_pill") else None)
        self.var_tc_count = tk.StringVar(value="0 file(s) queued")
        self.var_tc_status = tk.StringVar(value="Ready — Drop DSD128+ or hi-res PCM files here, or click + Add Files.")

        # Integrated Burn Disc state
        self.burning_disc = False
        self.burn_cancel = threading.Event()
        self.var_burn_mode = tk.StringVar(value="SACD-R Image (.iso)")
        self.var_burn_source = tk.StringVar(value="")
        self.var_burn_drive = tk.StringVar(value="Click Refresh Drives or open tab to scan...")
        self.var_burn_speed = tk.StringVar(value="Auto")
        self.var_burn_finalize = tk.BooleanVar(value=True)
        self.var_burn_verify = tk.BooleanVar(value=False)
        self.var_burn_eject = tk.BooleanVar(value=True)
        self.var_burn_capacity = tk.StringVar(value="Select a source file or folder to verify disc capacity.")
        self.var_burn_pct = tk.StringVar(value="0%")
        self.var_burn_status = tk.StringVar(value="Ready.")
        self.var_burn_cd_gain = tk.StringVar(value="+6 dB (SACD Ref)")
        self.var_burn_cd_dither = tk.StringVar(value="TPDF")
        self.var_burn_cd_clip_guard = tk.StringVar(value="Auto-Safe Gain (-0.1 dBTP)")

        # ISO Library / Collection Manager state
        self.var_lib_query = tk.StringVar(value="")
        self.var_lib_area = tk.StringVar(value="All")
        self.var_lib_codec = tk.StringVar(value="All")
        self.var_lib_selected = tk.StringVar(value="Click '+ Add Folder...' to index your SACD ISO collection.")
        self.var_lib_status = tk.StringVar(value="Ready.")

        # Quick Audition Player state
        self.audition_player = QuickAuditionPlayer()
        self.var_play_status = tk.StringVar(value="Audition: Idle (select a track and click Play)")
        self.var_play_time = tk.StringVar(value="00:00 / 00:00")
        self.var_play_vol = tk.IntVar(value=85)
        self.var_ab_label = tk.StringVar(value="A/B: Master")
        self.var_audio_mode = tk.StringVar(
            value=AUDIO_MODE_INV_MAP.get(str(self.settings.get("audio_output_mode", "wasapi_shared")), "WASAPI Shared")
        )
        self._audition_seek_dragging = False
        self._audition_playing_key = None
        self._apply_audio_output_settings()

        self.current_view = "create"

        self._configure_treeview_style()
        self._build_layout()
        self._apply_ui_mode()
        self._show_view("create")
        self._bind_shortcuts()
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self.after(250, self._poll_audition_ui)
        if self.settings.get("check_updates_on_start", False):
            self.after(2500, self._bg_startup_update_check)

        if windnd is not None:
            try:
                windnd.hook_dropfiles(self, func=self._on_drop_files)
            except Exception:
                pass

    def _workers(self) -> int:
        return get_parallel_workers(int(self.settings.get("parallel_workers", 0) or 0))

    def _bind_shortcuts(self):
        def _is_text_focus() -> bool:
            fw = self.focus_get()
            if fw is None:
                return False
            return fw.winfo_class() in ("Entry", "TEntry", "Text", "TCombobox")

        def _on_space(_evt):
            if _is_text_focus():
                return None
            self._audition_play_pause()
            return "break"

        def _on_delete(_evt):
            if _is_text_focus():
                return None
            if self.current_view == "create" and self.tree.selection():
                self._remove_selected()
                return "break"
            if self.current_view == "batch" and self.batch_tree.selection():
                self._batch_remove_selected()
                return "break"
            if self.current_view == "transcode" and self.transcode_tree.selection():
                self._tc_remove_selected()
                return "break"
            return None

        def _on_open(_evt):
            if self.current_view == "create" and self.ui_mode == "expert":
                self._open_project()
            elif self.current_view == "inspect":
                self._open_iso_for_inspect()
            elif self.current_view == "extract":
                self._open_iso_for_extract()
            elif self.current_view == "transcode":
                self._tc_add_files()
            else:
                self._add_files()
            return "break"

        def _on_save(_evt):
            if self.current_view == "create" and self.ui_mode == "expert":
                self._save_project()
            elif self.current_view == "inspect" and self.insp_disc:
                self._export_info_txt()
            elif self.current_view == "batch":
                self._save_batch_queue()
            return "break"

        self.bind("<space>", _on_space)
        self.bind("<Delete>", _on_delete)
        self.bind("<Control-o>", _on_open)
        self.bind("<Control-s>", _on_save)

    def _on_drop_files(self, raw_files):
        paths = []
        for item in raw_files:
            p = item.decode("mbcs", errors="replace") if isinstance(item, bytes) else str(item)
            if os.path.exists(p):
                paths.append(p)
        if not paths:
            return

        # If a single .sacdbatch is dropped, switch to Expert Batch view & load it
        if len(paths) == 1 and os.path.isfile(paths[0]) and paths[0].lower().endswith(".sacdbatch"):
            self._set_ui_mode("expert", persist=True)
            self._show_view("batch")
            self._load_batch_queue_from(paths[0])
            return

        # If currently on ISO Library tab, add dropped folders (or parent folder of dropped ISO)
        if self.current_view == "library":
            added_dir = False
            for p in paths:
                if os.path.isdir(p):
                    self._lib_add_folder_path(p)
                    added_dir = True
                elif os.path.isfile(p) and p.lower().endswith(".iso"):
                    self._lib_add_folder_path(os.path.dirname(p))
                    added_dir = True
            if added_dir:
                return

        # If currently on Burn Disc tab, load dropped .iso / .cue / .wav / folder directly
        if self.current_view == "burn" and not getattr(self, "burning_disc", False):
            p0 = paths[0]
            if os.path.isfile(p0) and p0.lower().endswith((".iso", ".cue", ".wav")):
                self.var_burn_source.set(p0)
                if p0.lower().endswith((".cue", ".wav")):
                    self.var_burn_mode.set("Red Book Audio CD (.cue / WAV)")
                self._on_burn_mode_change()
                return
            if os.path.isdir(p0):
                self.var_burn_mode.set("Red Book Audio CD (.cue / WAV)")
                self.var_burn_source.set(p0)
                self._on_burn_mode_change()
                return

        # If currently on Batch Queue tab, enqueue dropped folders/ISOs directly
        if self.current_view == "batch":
            added = 0
            for p in paths:
                if os.path.isdir(p):
                    self._enqueue_author_folder(p)
                    added += 1
                elif os.path.isfile(p) and p.lower().endswith(".iso"):
                    self._enqueue_extract_iso(p)
                    added += 1
            if added:
                self._refresh_batch_tree()
                self.var_batch_status.set(f"Queued {added} item(s) via drag & drop.")
                return

        # If a single .sacdproj is dropped, load project
        if len(paths) == 1 and os.path.isfile(paths[0]) and paths[0].lower().endswith(".sacdproj"):
            self._set_ui_mode("expert", persist=True)
            self._show_view("create")
            self._load_project_from(paths[0])
            return

        # If a single .iso is dropped, route to Inspector if active, else Extractor
        if len(paths) == 1 and os.path.isfile(paths[0]) and paths[0].lower().endswith(".iso"):
            if self.current_view == "inspect":
                self._load_iso_for_inspect(paths[0])
            else:
                self._show_view("extract")
                self._inspect_iso_path(paths[0])
            return

        # If currently on Workspace Transcoder tab, add dropped audio files / folders there
        if self.current_view == "transcode":
            self._tc_append_paths(paths)
            return

        # Expand dropped folders into supported audio/cue files
        expanded: List[str] = []
        for p in paths:
            if os.path.isdir(p):
                for fn in sorted(os.listdir(p)):
                    if os.path.splitext(fn)[1].lower() in SUPPORTED_INPUT_EXTS:
                        expanded.append(os.path.join(p, fn))
            elif os.path.splitext(p)[1].lower() in SUPPORTED_INPUT_EXTS:
                expanded.append(p)
        if expanded:
            self._show_view("create")
            self._load_paths(expanded)

    def _configure_treeview_style(self):
        configure_treeview_style(self)

    def _build_layout(self):
        self.columnconfigure(1, weight=1)
        self.rowconfigure(0, weight=1)

        # --- Left Sidebar ---
        sidebar = ctk.CTkFrame(self, width=222, fg_color=BG_SIDEBAR, corner_radius=0, border_width=0)
        sidebar.grid(row=0, column=0, sticky="nsew")
        sidebar.grid_propagate(False)
        sidebar.rowconfigure(10, weight=1)

        div = ctk.CTkFrame(sidebar, width=1, fg_color=BORDER, corner_radius=0)
        div.place(relx=1.0, rely=0, relheight=1.0, anchor="ne")

        brand = ctk.CTkFrame(sidebar, fg_color="transparent")
        brand.grid(row=0, column=0, sticky="ew", padx=16, pady=(18, 12))
        ctk.CTkLabel(
            brand, text="SACD Studio", font=ctk.CTkFont(family="Segoe UI", size=20, weight="bold"), text_color=TEXT_MAIN
        ).pack(anchor="w")
        self.lbl_brand_sub = ctk.CTkLabel(
            brand,
            text=f"v{APP_VERSION} • {'Expert Mastering' if self.ui_mode == 'expert' else 'Basic Mode'}",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            text_color=BADGE_FG,
        )
        self.lbl_brand_sub.pack(anchor="w", pady=(2, 0))

        self.seg_ui_mode = ctk.CTkSegmentedButton(
            sidebar,
            values=["Basic Mode", "Expert Mode"],
            variable=self.var_ui_mode,
            command=self._on_ui_mode_change,
            height=28,
            corner_radius=8,
            fg_color=BG_INPUT,
            selected_color=ACCENT,
            selected_hover_color=ACCENT_HOVER,
            unselected_color=BG_INPUT,
            unselected_hover_color=BTN_SEC,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
        )
        self.seg_ui_mode.grid(row=1, column=0, sticky="ew", padx=12, pady=(0, 14))

        ctk.CTkLabel(
            sidebar, text="WORKSPACE", font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"), text_color=TEXT_DIM
        ).grid(row=2, column=0, sticky="w", padx=18, pady=(0, 6))

        self.nav_create = ctk.CTkButton(
            sidebar, text="  ⊕   Create SACD ISO", anchor="w", height=38, corner_radius=8,
            font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            command=lambda: self._show_view("create"),
        )
        self.nav_create.grid(row=3, column=0, sticky="ew", padx=12, pady=3)

        self.nav_extract = ctk.CTkButton(
            sidebar, text="  ⇩   Extract SACD ISO", anchor="w", height=38, corner_radius=8,
            font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            command=lambda: self._show_view("extract"),
        )
        self.nav_extract.grid(row=4, column=0, sticky="ew", padx=12, pady=3)

        self.nav_inspect = ctk.CTkButton(
            sidebar, text="  ◎   Inspect & Shrink", anchor="w", height=38, corner_radius=8,
            font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            command=lambda: self._show_view("inspect"),
        )
        self.nav_inspect.grid(row=5, column=0, sticky="ew", padx=12, pady=3)

        self.nav_batch = ctk.CTkButton(
            sidebar, text="  ☰   Batch Queue", anchor="w", height=38, corner_radius=8,
            font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            command=lambda: self._show_view("batch"),
        )
        self.nav_batch.grid(row=6, column=0, sticky="ew", padx=12, pady=3)

        self.nav_transcode = ctk.CTkButton(
            sidebar, text="  ⇄   DSD Transcoder", anchor="w", height=38, corner_radius=8,
            font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            command=lambda: self._show_view("transcode"),
        )
        self.nav_transcode.grid(row=7, column=0, sticky="ew", padx=12, pady=3)

        self.nav_burn = ctk.CTkButton(
            sidebar, text="  ◉   Burn Disc", anchor="w", height=38, corner_radius=8,
            fg_color="transparent", hover_color=BTN_SEC, text_color=TEXT_MUTED,
            font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            command=lambda: self._show_view("burn"),
        )
        self.nav_burn.grid(row=8, column=0, sticky="ew", padx=12, pady=(8, 3))

        self.nav_library = ctk.CTkButton(
            sidebar, text="  ▤   ISO Library", anchor="w", height=38, corner_radius=8,
            fg_color="transparent", hover_color=BTN_SEC, text_color=TEXT_MUTED,
            font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            command=lambda: self._show_view("library"),
        )
        self.nav_library.grid(row=9, column=0, sticky="ew", padx=12, pady=3)

        # Bottom Project & Settings section
        proj_box = ctk.CTkFrame(sidebar, fg_color="transparent")
        proj_box.grid(row=11, column=0, sticky="ew", padx=12, pady=(0, 18))
        self.lbl_proj_hdr = ctk.CTkLabel(
            proj_box, text="PROJECT & TOOLS", font=ctk.CTkFont(family="Segoe UI", size=10, weight="bold"), text_color=TEXT_DIM
        )
        self.lbl_proj_hdr.pack(anchor="w", padx=6, pady=(0, 6))
        self.btn_proj_open = ctk.CTkButton(
            proj_box, text="  Open Project...", anchor="w", height=30, corner_radius=8,
            fg_color="transparent", hover_color=BTN_SEC, text_color=TEXT_MUTED,
            font=ctk.CTkFont(family="Segoe UI", size=12), command=self._open_project,
        )
        self.btn_proj_open.pack(fill="x", pady=2)
        self.btn_proj_save = ctk.CTkButton(
            proj_box, text="  Save Project...", anchor="w", height=30, corner_radius=8,
            fg_color="transparent", hover_color=BTN_SEC, text_color=TEXT_MUTED,
            font=ctk.CTkFont(family="Segoe UI", size=12), command=self._save_project,
        )
        self.btn_proj_save.pack(fill="x", pady=2)
        ctk.CTkButton(
            proj_box, text="  ⚙  Tools & Settings...", anchor="w", height=32, corner_radius=8,
            fg_color="transparent", hover_color=BTN_SEC, text_color=BADGE_FG,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"), command=self._open_tools_settings,
        ).pack(fill="x", pady=(6, 0))
        self.btn_kofi = ctk.CTkButton(
            proj_box,
            text="  ☕  Support on Ko-fi",
            anchor="w",
            height=26,
            corner_radius=8,
            fg_color="transparent",
            hover_color=BTN_SEC,
            text_color=TEXT_DIM,
            font=ctk.CTkFont(family="Segoe UI", size=11),
            command=lambda: webbrowser.open("https://ko-fi.com/zgiachi"),
        )
        self.btn_kofi.pack(fill="x", pady=(4, 0))
        attach_tooltip(
            self.btn_kofi,
            "Support SACD Studio development on Ko-fi (opens ko-fi.com/zgiachi in your browser).",
        )

        # --- Content Container ---
        self._audition_ui_refs: List[dict] = []
        self.content = ctk.CTkFrame(self, fg_color=BG_APP, corner_radius=0)
        self.content.grid(row=0, column=1, sticky="nsew")
        self.content.columnconfigure(0, weight=1)
        self.content.rowconfigure(0, weight=1)

        self.view_create = self._build_create_view(self.content)
        self.view_extract = self._build_extract_view(self.content)
        self.view_inspect = self._build_inspect_view(self.content)
        self.view_batch = self._build_batch_view(self.content)
        self.view_transcode = self._build_transcode_view(self.content)
        self.view_burn = self._build_burn_view(self.content)
        self.view_library = self._build_library_view(self.content)

    def _on_ui_mode_change(self, val: str):
        mode = "expert" if val.lower().startswith("expert") else "basic"
        self._set_ui_mode(mode, persist=True)

    def _set_ui_mode(self, mode: str, persist: bool = True):
        mode_clean = "expert" if str(mode).strip().lower() == "expert" else "basic"
        self.ui_mode = mode_clean
        self.var_ui_mode.set("Expert Mode" if mode_clean == "expert" else "Basic Mode")
        if hasattr(self, "lbl_brand_sub"):
            self.lbl_brand_sub.configure(
                text=f"v{APP_VERSION} • {'Expert Mastering' if mode_clean == 'expert' else 'Basic Mode'}"
            )
        if persist:
            s = load_settings()
            s["ui_mode"] = mode_clean
            save_settings(s)
            self.settings = s
        self._apply_ui_mode()

    def _apply_ui_mode(self):
        is_exp = (self.ui_mode == "expert")
        # Sidebar
        if is_exp:
            self.nav_inspect.grid(row=5, column=0, sticky="ew", padx=12, pady=3)
            self.nav_batch.grid(row=6, column=0, sticky="ew", padx=12, pady=3)
            self.nav_transcode.grid(row=7, column=0, sticky="ew", padx=12, pady=3)
            self.lbl_proj_hdr.pack(anchor="w", padx=6, pady=(0, 6))
            self.btn_proj_open.pack(fill="x", pady=2)
            self.btn_proj_save.pack(fill="x", pady=2)
        else:
            self.nav_inspect.grid_remove()
            self.nav_batch.grid_remove()
            self.nav_transcode.grid_remove()
            self.btn_proj_open.pack_forget()
            self.btn_proj_save.pack_forget()
            self.lbl_proj_hdr.pack_forget()
            if self.current_view in ("inspect", "batch", "transcode"):
                self._show_view("create")

        # Audition bar A/B & audio output mode controls
        for ref in getattr(self, "_audition_ui_refs", []):
            for key in ("ab_btn", "mode_opt"):
                w = ref.get(key)
                if w is not None:
                    if is_exp:
                        w.grid()
                    else:
                        w.grid_remove()

        # View 1: Create SACD ISO
        if hasattr(self, "btn_add_iso"):
            for b in (self.btn_add_iso, self.btn_lookup_online, self.btn_create_spec):
                b.pack_forget()
            if is_exp:
                self.btn_add_iso.pack(side="left", padx=(0, 6), after=self.btn_add_folder)
                self.btn_lookup_online.pack(side="left", padx=(0, 6), after=self.btn_add_iso)
                self.btn_create_spec.pack(side="left", padx=(0, 8), after=self.btn_lookup_online)

        if hasattr(self, "meta_pub_cat_row"):
            if is_exp:
                self.meta_pub_cat_row.grid()
                self.create_cp_row.grid()
                if hasattr(self, "create_dsp_summary_row"):
                    self.create_dsp_summary_row.grid()
            else:
                self.meta_pub_cat_row.grid_remove()
                self.create_cp_row.grid_remove()
                if hasattr(self, "create_dsp_summary_row"):
                    self.create_dsp_summary_row.grid_remove()

        # View 2: Extract SACD ISO
        if hasattr(self, "btn_ext_scan"):
            if is_exp:
                self.btn_ext_scan.pack(side="left", padx=(0, 6), before=self.btn_ext_sel_all)
                self.btn_ext_spectrum.pack(side="left", padx=(0, 6), after=self.btn_ext_scan)
                self.ext_tpl_row.grid()
                self.seg_ext_fmt.pack_forget()
                self.opt_ext_fmt_expert.pack(side="left")
                if self.var_ext_fmt.get() == "Audio CD":
                    self.var_ext_fmt.set("Red Book Audio CD (16b/44.1k + CUE)")
                self.sw_ext_embed_cue.pack(side="left", padx=(0, 10))
                self.sw_ext_single.pack(side="left")
                if hasattr(self, "ext_dsp_summary_row"):
                    self.ext_dsp_summary_row.grid()
            else:
                self.btn_ext_scan.pack_forget()
                self.btn_ext_spectrum.pack_forget()
                self.ext_tpl_row.grid_remove()
                self.opt_ext_fmt_expert.pack_forget()
                self.seg_ext_fmt.pack(side="left")
                if self.var_ext_fmt.get() == "Red Book Audio CD (16b/44.1k + CUE)":
                    self.var_ext_fmt.set("Audio CD")
                if self.var_ext_fmt.get() not in BASIC_EXT_FMTS:
                    self.var_ext_fmt.set("FLAC (24-bit)")
                self.sw_ext_embed_cue.pack_forget()
                self.sw_ext_single.pack_forget()
                if hasattr(self, "ext_dsp_summary_row"):
                    self.ext_dsp_summary_row.grid_remove()
                if self.var_ext_rate.get() == "352.8 kHz (DXD)":
                    self.var_ext_rate.set("88.2 kHz")
            self._on_ext_fmt_change(self.var_ext_fmt.get())

    def _open_transcoder(self):
        self._set_ui_mode("expert", persist=True)
        self._show_view("transcode")

    def _on_close(self):
        if getattr(self, "burning_disc", False):
            if not messagebox.askyesno(
                "Burn In Progress",
                "A disc burn is currently running. Cancel the burn and close SACD Studio?",
                parent=self,
            ):
                return
        try:
            self.build_cancel.set()
            self.ext_cancel.set()
            self.insp_cancel.set()
            self.batch_cancel.set()
            self.transcode_cancel.set()
            self.burn_cancel.set()
            if hasattr(self, "_lib_cancel"):
                self._lib_cancel.set()
            if self.watch_service is not None:
                self.watch_service.stop()
            self.audition_player.cleanup()
        except Exception:
            pass
        self.destroy()

    def _open_tools_settings(self):
        ToolsSettingsDialog(self, self)

    def _open_burn_dialog(self, mode: str = "sacd_iso", source_path: str = ""):
        if not getattr(self, "burning_disc", False):
            init_cd = (mode or "sacd_iso").strip().lower() in ("audio_cd", "cd", "cd_redbook")
            self.var_burn_mode.set("Red Book Audio CD (.cue / WAV)" if init_cd else "SACD-R Image (.iso)")
            if source_path:
                self.var_burn_source.set(source_path)
            self._on_burn_mode_change()
        self._show_view("burn")

    def _bg_startup_update_check(self):
        def worker():
            try:
                info = check_for_github_update(APP_VERSION)
                if info.get("update_available") and self.winfo_exists():
                    self.after(
                        0,
                        lambda ver=info.get("latest_version"), url=info.get("release_url"): self._notify_update_available(ver, url),
                    )
            except Exception:
                pass

        threading.Thread(target=worker, daemon=True).start()

    def _notify_update_available(self, ver, url):
        if not self.winfo_exists():
            return
        msg = f"Update {ver} is available (installed v{APP_VERSION})."
        self.var_status.set(msg)
        if url and messagebox.askyesno("SACD Studio Update Available", f"{msg}\n\nOpen GitHub Releases page now?"):
            webbrowser.open(url)


    def _show_view(self, name: str):
        self.current_view = name
        views = {
            "create": (self.view_create, self.nav_create),
            "extract": (self.view_extract, self.nav_extract),
            "inspect": (self.view_inspect, self.nav_inspect),
            "batch": (self.view_batch, self.nav_batch),
            "transcode": (self.view_transcode, self.nav_transcode),
            "burn": (self.view_burn, self.nav_burn),
            "library": (self.view_library, self.nav_library),
        }
        for key, (view, btn) in views.items():
            if key == name:
                view.grid(row=0, column=0, sticky="nsew")
                btn.configure(fg_color=ACCENT_SOFT, hover_color=ACCENT_SOFT, text_color=BADGE_FG)
            else:
                view.grid_forget()
                btn.configure(fg_color="transparent", hover_color=BTN_SEC, text_color=TEXT_MUTED)
        if name == "burn" and not getattr(self, "_burn_drives_loaded_once", False) and not getattr(self, "burning_disc", False):
            self._refresh_burn_drives()


def launch_gui() -> None:
    app = SacdBuilderApp()
    app.mainloop()


if __name__ == "__main__":
    launch_gui()
