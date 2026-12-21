"""ISO Library / Collection Manager workspace tab mixin."""

import os
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import List, Optional

import customtkinter as ctk
from PIL import Image

from sacd_studio.core.iso_library import (
    IsoLibraryEntry,
    filter_library_entries,
    load_library_cache,
    save_library_cache,
    scan_iso_library,
)
from sacd_studio.services.tools_manager import get_settings_path, save_settings
from sacd_studio.ui.dialogs import IsoDiffDialog
from sacd_studio.ui.theme import (
    ACCENT,
    ACCENT_HOVER,
    BADGE_FG,
    BG_CARD,
    BG_INPUT,
    BG_TABLE,
    BG_TABLE_ALT,
    BORDER,
    BTN_SEC,
    BTN_SEC_HOVER,
    TEXT_DIM,
    TEXT_MAIN,
    TEXT_MUTED,
    _fmt_duration,
)


def _library_cache_path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(get_settings_path())), "iso_library_cache.json")


class LibraryTabMixin:
    """Searchable SACD ISO collection manager with cover preview and one-click actions."""

    def _build_library_view(self, parent) -> ctk.CTkFrame:
        page = ctk.CTkFrame(parent, fg_color="transparent")
        page.columnconfigure(0, weight=1)
        page.rowconfigure(2, weight=1)

        self._lib_entries: List[IsoLibraryEntry] = []
        self._lib_filtered: List[IsoLibraryEntry] = []
        self._lib_scanning = False
        self._lib_cancel = threading.Event()
        self._lib_cover_img = None

        saved_roots = self.settings.get("library_folders", []) if isinstance(getattr(self, "settings", None), dict) else []
        self._lib_roots: List[str] = [str(p) for p in saved_roots if p]
        try:
            self._lib_entries = load_library_cache(_library_cache_path())
        except Exception:
            self._lib_entries = []

        # Header
        header = ctk.CTkFrame(page, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=20, pady=(16, 10))
        header.columnconfigure(0, weight=1)
        ctk.CTkLabel(
            header,
            text="ISO Library & Collection",
            font=ctk.CTkFont(family="Segoe UI", size=20, weight="bold"),
            text_color=TEXT_MAIN,
        ).grid(row=0, column=0, sticky="w")
        hbtns = ctk.CTkFrame(header, fg_color="transparent")
        hbtns.grid(row=0, column=1, sticky="e")
        ctk.CTkButton(
            hbtns, text="+ Add Folder...", width=116, height=30, corner_radius=8,
            fg_color=ACCENT, hover_color=ACCENT_HOVER, font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            command=self._lib_add_folder,
        ).pack(side="left", padx=(0, 6))
        self.btn_lib_scan = ctk.CTkButton(
            hbtns, text="Rescan", width=82, height=30, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self._lib_start_scan,
        )
        self.btn_lib_scan.pack(side="left", padx=(0, 6))
        ctk.CTkButton(
            hbtns, text="Clear", width=66, height=30, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, text_color=TEXT_MUTED,
            font=ctk.CTkFont(family="Segoe UI", size=11), command=self._lib_clear,
        ).pack(side="left")

        # Search & filter card
        fcard = ctk.CTkFrame(page, fg_color=BG_CARD, border_color=BORDER, border_width=1, corner_radius=12)
        fcard.grid(row=1, column=0, sticky="ew", padx=20, pady=(0, 10))
        fcard.columnconfigure(0, weight=1)

        frow = ctk.CTkFrame(fcard, fg_color="transparent")
        frow.grid(row=0, column=0, sticky="ew", padx=14, pady=10)
        frow.columnconfigure(0, weight=1)

        self.ent_lib_search = ctk.CTkEntry(
            frow,
            textvariable=self.var_lib_query,
            placeholder_text="Search album, artist, genre, catalog, or filename...",
            height=30,
            corner_radius=7,
            fg_color=BG_INPUT,
            border_color=BORDER,
            text_color=TEXT_MAIN,
        )
        self.ent_lib_search.grid(row=0, column=0, sticky="ew", padx=(0, 10))
        self.var_lib_query.trace_add("write", lambda *_a: self._lib_refresh_tree())

        ctk.CTkLabel(frow, text="Area:", font=ctk.CTkFont(size=11), text_color=TEXT_MUTED).grid(row=0, column=1, padx=(0, 4))
        self.opt_lib_area = ctk.CTkOptionMenu(
            frow,
            variable=self.var_lib_area,
            values=["All", "Stereo 2.0", "Multichannel", "Dual Area"],
            width=116,
            height=28,
            fg_color=BG_INPUT,
            button_color=BTN_SEC,
            command=lambda _v: self._lib_refresh_tree(),
        )
        self.opt_lib_area.grid(row=0, column=2, padx=(0, 10))

        ctk.CTkLabel(frow, text="Codec:", font=ctk.CTkFont(size=11), text_color=TEXT_MUTED).grid(row=0, column=3, padx=(0, 4))
        self.opt_lib_codec = ctk.CTkOptionMenu(
            frow,
            variable=self.var_lib_codec,
            values=["All", "DST", "Plain DSD"],
            width=98,
            height=28,
            fg_color=BG_INPUT,
            button_color=BTN_SEC,
            command=lambda _v: self._lib_refresh_tree(),
        )
        self.opt_lib_codec.grid(row=0, column=4)

        # Table card
        tcard = ctk.CTkFrame(page, fg_color=BG_CARD, border_color=BORDER, border_width=1, corner_radius=12)
        tcard.grid(row=2, column=0, sticky="nsew", padx=20, pady=(0, 10))
        tcard.columnconfigure(0, weight=1)
        tcard.rowconfigure(0, weight=1)

        twrap = ctk.CTkFrame(tcard, fg_color=BG_TABLE, corner_radius=8, border_width=1, border_color=BORDER)
        twrap.grid(row=0, column=0, sticky="nsew", padx=14, pady=12)
        twrap.columnconfigure(0, weight=1)
        twrap.rowconfigure(0, weight=1)

        cols = ("artist", "title", "year", "areas", "tracks", "dur", "size", "dr", "status")
        self.lib_tree = ttk.Treeview(twrap, columns=cols, show="headings", selectmode="browse", style="Studio.Treeview")
        for cid, heading, w, anc, st in [
            ("artist", "Artist", 170, "w", True),
            ("title", "Album Title", 220, "w", True),
            ("year", "Year", 56, "center", False),
            ("areas", "Areas / Codec", 110, "center", False),
            ("tracks", "Trks", 46, "center", False),
            ("dur", "Length", 62, "center", False),
            ("size", "Size", 74, "center", False),
            ("dr", "DR", 52, "center", False),
            ("status", "Status", 94, "center", False),
        ]:
            self.lib_tree.heading(cid, text=heading)
            self.lib_tree.column(cid, width=w, anchor=anc, stretch=st)
        self.lib_tree.tag_configure("odd", background=BG_TABLE)
        self.lib_tree.tag_configure("even", background=BG_TABLE_ALT)
        self.lib_tree.bind("<<TreeviewSelect>>", lambda _e: self._lib_update_selection_preview())

        lvsb = ttk.Scrollbar(twrap, orient="vertical", command=self.lib_tree.yview, style="Studio.Vertical.TScrollbar")
        self.lib_tree.configure(yscrollcommand=lvsb.set)
        self.lib_tree.grid(row=0, column=0, sticky="nsew", padx=(2, 0), pady=2)
        lvsb.grid(row=0, column=1, sticky="ns", pady=2, padx=(0, 2))

        # Bottom detail & action bar
        foot = ctk.CTkFrame(page, fg_color=BG_CARD, border_color=BORDER, border_width=1, corner_radius=12)
        foot.grid(row=3, column=0, sticky="ew", padx=20, pady=(0, 18))
        foot.columnconfigure(1, weight=1)

        self.lbl_lib_cover = ctk.CTkLabel(
            foot, text="No\nCover", width=72, height=72, fg_color=BG_INPUT,
            corner_radius=8, text_color=TEXT_DIM, font=ctk.CTkFont(size=10),
        )
        self.lbl_lib_cover.grid(row=0, column=0, rowspan=2, padx=(14, 12), pady=12)

        ctk.CTkLabel(
            foot, textvariable=self.var_lib_selected, anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"), text_color=TEXT_MAIN,
        ).grid(row=0, column=1, sticky="ew", pady=(14, 2))

        self.lib_progress = ctk.CTkProgressBar(foot, height=8, corner_radius=4, fg_color=BG_INPUT, progress_color=ACCENT)
        self.lib_progress.set(0.0)
        self.lib_progress.grid(row=1, column=1, sticky="ew", padx=(0, 14), pady=(2, 4))

        ctk.CTkLabel(
            foot, textvariable=self.var_lib_status, anchor="w",
            font=ctk.CTkFont(family="Segoe UI", size=11), text_color=TEXT_MUTED,
        ).grid(row=2, column=0, columnspan=3, sticky="ew", padx=14, pady=(0, 10))

        act_btns = ctk.CTkFrame(foot, fg_color="transparent")
        act_btns.grid(row=0, column=2, rowspan=2, padx=(0, 14), pady=12, sticky="e")
        ctk.CTkButton(
            act_btns, text="Extract", width=78, height=30, corner_radius=8,
            fg_color=ACCENT, hover_color=ACCENT_HOVER, font=ctk.CTkFont(size=11, weight="bold"),
            command=self._lib_send_extract,
        ).pack(side="left", padx=(0, 6))
        ctk.CTkButton(
            act_btns, text="Inspect", width=76, height=30, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, font=ctk.CTkFont(size=11),
            command=self._lib_send_inspect,
        ).pack(side="left", padx=(0, 6))
        ctk.CTkButton(
            act_btns, text="Compare...", width=84, height=30, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, text_color=BADGE_FG, font=ctk.CTkFont(size=11, weight="bold"),
            command=self._lib_send_compare,
        ).pack(side="left", padx=(0, 6))
        ctk.CTkButton(
            act_btns, text="Burn Disc", width=84, height=30, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, font=ctk.CTkFont(size=11),
            command=self._lib_send_burn,
        ).pack(side="left")

        self._lib_refresh_tree()
        return page

    def _lib_add_folder(self):
        folder = filedialog.askdirectory(parent=self, title="Add Folder Containing SACD ISOs to Library")
        if folder:
            self._lib_add_folder_path(folder)

    def _lib_add_folder_path(self, folder: str):
        norm = os.path.normpath(folder)
        if norm not in self._lib_roots:
            self._lib_roots.append(norm)
            self.settings["library_folders"] = list(self._lib_roots)
            save_settings(self.settings)
        self._lib_start_scan()

    def _lib_clear(self):
        if self._lib_scanning:
            return
        self._lib_roots.clear()
        self._lib_entries.clear()
        self.settings["library_folders"] = []
        save_settings(self.settings)
        try:
            save_library_cache(_library_cache_path(), [])
        except Exception:
            pass
        self._lib_refresh_tree()
        self.var_lib_status.set("Library cleared. Click '+ Add Folder...' to index your SACD ISO collection.")

    def _lib_start_scan(self):
        if self._lib_scanning:
            return
        if not self._lib_roots:
            self.var_lib_status.set("No library folders configured. Click '+ Add Folder...' first.")
            return
        self._lib_scanning = True
        self._lib_cancel.clear()
        self.btn_lib_scan.configure(state="disabled", text="Scanning...")
        self.lib_progress.set(0.0)
        roots = list(self._lib_roots)
        existing = list(self._lib_entries)

        def on_prog(step, total, msg):
            frac = max(0.0, min(1.0, float(step) / max(1.0, float(total))))
            pct = int(round(frac * 100.0))
            if self.winfo_exists():
                self.after(0, lambda f=frac, m=f"{pct}% — {msg}": (self.lib_progress.set(f), self.var_lib_status.set(m)))

        def worker():
            try:
                res = scan_iso_library(roots, existing_cache=existing, progress_cb=on_prog, cancel_event=self._lib_cancel)
                try:
                    save_library_cache(_library_cache_path(), res)
                except Exception:
                    pass
                if self.winfo_exists():
                    self.after(0, lambda r=res: self._lib_on_scan_done(r, None))
            except Exception as exc:
                if self.winfo_exists():
                    self.after(0, lambda e=exc: self._lib_on_scan_done([], e))

        threading.Thread(target=worker, daemon=True).start()

    def _lib_on_scan_done(self, entries: List[IsoLibraryEntry], error: Optional[Exception]):
        self._lib_scanning = False
        self.btn_lib_scan.configure(state="normal", text="Rescan")
        if error:
            self.var_lib_status.set(f"Library scan failed: {error}")
            messagebox.showerror("Library Scan Failed", str(error), parent=self)
            return
        self._lib_entries = entries
        self.lib_progress.set(1.0)
        self._lib_refresh_tree()
        self.var_lib_status.set(f"Indexed {len(entries)} SACD ISO(s) across {len(self._lib_roots)} folder(s).")

    def _lib_refresh_tree(self):
        area_map = {"All": "all", "Stereo 2.0": "stereo", "Multichannel": "mch", "Dual Area": "dual"}
        codec_map = {"All": "all", "DST": "dst", "Plain DSD": "plain"}
        self._lib_filtered = filter_library_entries(
            self._lib_entries,
            query=self.var_lib_query.get(),
            area_filter=area_map.get(self.var_lib_area.get(), "all"),
            codec_filter=codec_map.get(self.var_lib_codec.get(), "all"),
        )
        self.lib_tree.delete(*self.lib_tree.get_children())
        for idx, e in enumerate(self._lib_filtered):
            tag = "even" if idx % 2 else "odd"
            size_gb = f"{e.file_size / (1024 ** 3):.2f} GB" if e.file_size >= 1024 ** 3 else f"{e.file_size / (1024 ** 2):.0f} MB"
            dr_txt = f"DR{e.dr_score}" if e.dr_score is not None else "—"
            self.lib_tree.insert(
                "", "end", iid=str(idx), tags=(tag,),
                values=(
                    e.album_artist,
                    e.album_title,
                    str(e.year) if e.year else "",
                    e.areas_summary,
                    str(e.track_count) if e.track_count else "",
                    _fmt_duration(e.duration_sec) if e.duration_sec > 0 else "",
                    size_gb,
                    dr_txt,
                    e.verified_status,
                ),
            )
        self._lib_update_selection_preview()

    def _lib_selected_entry(self) -> Optional[IsoLibraryEntry]:
        sel = self.lib_tree.selection()
        if not sel:
            return None
        try:
            idx = int(sel[0])
            return self._lib_filtered[idx]
        except (ValueError, IndexError):
            return None

    def _lib_update_selection_preview(self):
        e = self._lib_selected_entry()
        if not e:
            self.var_lib_selected.set(f"{len(self._lib_filtered)} ISO(s) shown — select an album for actions.")
            self.lbl_lib_cover.configure(image=None, text="No\nCover")
            self._lib_cover_img = None
            return
        self.var_lib_selected.set(f"{e.album_artist} — {e.album_title}  •  {e.path}")
        if e.cover_path and os.path.isfile(e.cover_path):
            try:
                with Image.open(e.cover_path) as im:
                    im_copy = im.convert("RGB")
                    im_copy.thumbnail((72, 72), Image.Resampling.LANCZOS)
                    self._lib_cover_img = ctk.CTkImage(light_image=im_copy, dark_image=im_copy, size=im_copy.size)
                self.lbl_lib_cover.configure(image=self._lib_cover_img, text="")
                return
            except Exception:
                pass
        self.lbl_lib_cover.configure(image=None, text="No\nCover")
        self._lib_cover_img = None

    def _lib_send_extract(self):
        e = self._lib_selected_entry()
        if e and os.path.isfile(e.path):
            self._show_view("extract")
            self._inspect_iso_path(e.path)

    def _lib_send_inspect(self):
        e = self._lib_selected_entry()
        if e and os.path.isfile(e.path):
            self._set_ui_mode("expert", persist=True)
            self._show_view("inspect")
            self._load_iso_for_inspect(e.path)

    def _lib_send_compare(self):
        e = self._lib_selected_entry()
        if e and os.path.isfile(e.path):
            IsoDiffDialog(self, iso_a=e.path)

    def _lib_send_burn(self):
        e = self._lib_selected_entry()
        if e and os.path.isfile(e.path):
            self._open_burn_dialog(mode="sacd_iso", source_path=e.path)
