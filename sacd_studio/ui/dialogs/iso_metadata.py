"""In-place Scarlet Book ISO metadata editor dialog."""

import os
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Dict, List, Optional

import customtkinter as ctk

from sacd_studio.core.sacd_builder import GENRE_CHOICES
from sacd_studio.core.sacd_editor import patch_sacd_iso_metadata
from sacd_studio.core.sacd_extractor import SacdDiscInfo
from sacd_studio.ui.dialogs.lookup import OnlineLookupDialog
from sacd_studio.ui.theme import (
    ACCENT,
    ACCENT_HOVER,
    BADGE_FG,
    BG_APP,
    BG_CARD,
    BG_INPUT,
    BORDER,
    BTN_SEC,
    BTN_SEC_HOVER,
    TEXT_DIM,
    TEXT_MAIN,
    TEXT_MUTED,
)


class EditIsoMetadataDialog(ctk.CTkToplevel):
    def __init__(self, parent, disc: SacdDiscInfo):
        super().__init__(parent)
        self.disc = disc
        self.result: Optional[SacdDiscInfo] = None
        self.title(f"Edit ISO Metadata In-Place — {os.path.basename(disc.iso_path)}")
        self.geometry("820x660")
        self.minsize(720, 580)
        self.configure(fg_color=BG_APP)
        self.transient(parent)
        self.grab_set()

        # Deep copy editable per-area track metadata dicts
        self.track_buffers: Dict[int, List[dict]] = {}
        for a_idx, area in enumerate(disc.areas):
            self.track_buffers[a_idx] = [
                {
                    "title": t.title,
                    "performer": t.performer,
                    "composer": t.composer,
                    "songwriter": t.songwriter,
                    "arranger": t.arranger,
                    "isrc": t.isrc,
                }
                for t in area.tracks
            ]
        self.cur_area_idx = 0
        self.cur_trk_idx = 0 if (disc.areas and disc.areas[0].tracks) else -1

        root = ctk.CTkFrame(self, fg_color="transparent")
        root.pack(fill="both", expand=True, padx=16, pady=16)
        root.columnconfigure(0, weight=1)
        root.rowconfigure(1, weight=1)

        # Disc Info Card
        disc_card = ctk.CTkFrame(root, fg_color=BG_CARD, border_color=BORDER, border_width=1, corner_radius=12)
        disc_card.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        disc_card.columnconfigure((1, 3), weight=1)

        dhdr = ctk.CTkFrame(disc_card, fg_color="transparent")
        dhdr.grid(row=0, column=0, columnspan=4, sticky="ew", padx=14, pady=(10, 6))
        dhdr.columnconfigure(0, weight=1)
        ctk.CTkLabel(
            dhdr, text="Disc Metadata (SACDMTOC & SACDText)",
            font=ctk.CTkFont(family="Segoe UI", size=14, weight="bold"), text_color=TEXT_MAIN,
        ).grid(row=0, column=0, sticky="w")
        ctk.CTkButton(
            dhdr, text="Lookup Online...", width=124, height=26, corner_radius=6,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, text_color=BADGE_FG,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            command=self._open_lookup,
        ).grid(row=0, column=1, sticky="e")

        self.var_title = tk.StringVar(value=disc.album_title)
        self.var_artist = tk.StringVar(value=disc.album_artist)
        self.var_catalog = tk.StringVar(value=disc.catalog)
        self.var_year = tk.StringVar(value=str(disc.year or 2026))
        self.var_genre = tk.StringVar(value=disc.genre if disc.genre in GENRE_CHOICES else GENRE_CHOICES[0])
        self.var_publisher = tk.StringVar(value=disc.publisher)
        self.var_copyright = tk.StringVar(value=disc.copyright_str)
        self.var_cover = tk.StringVar(value="")

        def _lbl(r, c, txt):
            ctk.CTkLabel(disc_card, text=txt, width=76, anchor="w", font=ctk.CTkFont(family="Segoe UI", size=12), text_color=TEXT_MUTED).grid(row=r, column=c, sticky="w", padx=(14 if c == 0 else 8, 4), pady=4)

        _lbl(1, 0, "Album Title")
        ctk.CTkEntry(disc_card, textvariable=self.var_title, height=30, corner_radius=8, fg_color=BG_INPUT, border_color=BORDER, text_color=TEXT_MAIN).grid(row=1, column=1, sticky="ew", padx=(0, 8), pady=4)
        _lbl(1, 2, "Artist")
        ctk.CTkEntry(disc_card, textvariable=self.var_artist, height=30, corner_radius=8, fg_color=BG_INPUT, border_color=BORDER, text_color=TEXT_MAIN).grid(row=1, column=3, sticky="ew", padx=(0, 14), pady=4)

        _lbl(2, 0, "Catalog No.")
        ctk.CTkEntry(disc_card, textvariable=self.var_catalog, height=30, corner_radius=8, fg_color=BG_INPUT, border_color=BORDER, text_color=TEXT_MAIN).grid(row=2, column=1, sticky="ew", padx=(0, 8), pady=4)
        _lbl(2, 2, "Publisher")
        ctk.CTkEntry(disc_card, textvariable=self.var_publisher, height=30, corner_radius=8, fg_color=BG_INPUT, border_color=BORDER, text_color=TEXT_MAIN).grid(row=2, column=3, sticky="ew", padx=(0, 14), pady=4)

        _lbl(3, 0, "Year / Genre")
        yg = ctk.CTkFrame(disc_card, fg_color="transparent")
        yg.grid(row=3, column=1, sticky="ew", padx=(0, 8), pady=4)
        yg.columnconfigure(1, weight=1)
        ctk.CTkEntry(yg, textvariable=self.var_year, width=68, height=30, corner_radius=8, fg_color=BG_INPUT, border_color=BORDER, text_color=TEXT_MAIN).grid(row=0, column=0, padx=(0, 6))
        ctk.CTkOptionMenu(yg, variable=self.var_genre, values=GENRE_CHOICES, height=30, corner_radius=8, fg_color=BG_INPUT, button_color=BTN_SEC, button_hover_color=BTN_SEC_HOVER).grid(row=0, column=1, sticky="ew")

        _lbl(3, 2, "Copyright")
        ctk.CTkEntry(disc_card, textvariable=self.var_copyright, height=30, corner_radius=8, fg_color=BG_INPUT, border_color=BORDER, text_color=TEXT_MAIN).grid(row=3, column=3, sticky="ew", padx=(0, 14), pady=4)

        _lbl(4, 0, "Cover Art")
        cov_row = ctk.CTkFrame(disc_card, fg_color="transparent")
        cov_row.grid(row=4, column=1, columnspan=3, sticky="ew", padx=(0, 14), pady=(4, 10))
        cov_row.columnconfigure(1, weight=1)
        self._cover_ctk_img = None
        self.lbl_cover_preview = ctk.CTkLabel(
            cov_row, text="No\nArt", width=56, height=56, corner_radius=8,
            fg_color=BG_INPUT, text_color=TEXT_DIM, font=ctk.CTkFont(family="Segoe UI", size=10),
        )
        self.lbl_cover_preview.grid(row=0, column=0, rowspan=2, padx=(0, 8), sticky="w")
        ctk.CTkEntry(cov_row, textvariable=self.var_cover, placeholder_text="Drop image here or browse (auto-resized <= 1400 px Cover.jpg)...", height=28, corner_radius=8, fg_color=BG_INPUT, border_color=BORDER, text_color=TEXT_MAIN).grid(row=0, column=1, sticky="ew", padx=(0, 6))
        ctk.CTkButton(cov_row, text="Browse", width=72, height=28, corner_radius=8, fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, command=self._browse_cover).grid(row=0, column=2, padx=(0, 4))
        ctk.CTkButton(cov_row, text="Optimize", width=76, height=28, corner_radius=8, fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, command=self._optimize_cover_inplace).grid(row=0, column=3)
        self.var_cover_info = tk.StringVar(value="Auto-optimized to JPEG <= 1400 px on save.")
        ctk.CTkLabel(cov_row, textvariable=self.var_cover_info, font=ctk.CTkFont(family="Segoe UI", size=10), text_color=TEXT_DIM, anchor="w").grid(row=1, column=1, columnspan=3, sticky="w", pady=(2, 0))
        self.var_cover.trace_add("write", lambda *_a: self._refresh_cover_preview())
        # Optional Windows drag-and-drop onto dialog for cover images
        try:
            import windnd
            def _on_drop(files):
                for raw in files:
                    p = raw.decode("utf-8", errors="ignore") if isinstance(raw, bytes) else str(raw)
                    if os.path.isfile(p) and os.path.splitext(p)[1].lower() in (".jpg", ".jpeg", ".png", ".webp", ".bmp"):
                        self.after(0, lambda path=p: self.var_cover.set(path))
                        break
            windnd.hook_dropfiles(self.lbl_cover_preview, func=_on_drop)
        except Exception:
            pass
        # Pre-load existing adjacent Cover.jpg/.png if present
        try:
            from sacd_studio.core.sacd_extractor import find_cover_art_near
            adj = find_cover_art_near(disc.iso_path)
            if adj and os.path.isfile(adj):
                self.var_cover.set(adj)
        except Exception:
            pass

        # Area & Track Card
        trk_card = ctk.CTkFrame(root, fg_color=BG_CARD, border_color=BORDER, border_width=1, corner_radius=12)
        trk_card.grid(row=1, column=0, sticky="nsew", pady=(0, 10))
        trk_card.columnconfigure(0, weight=1)
        trk_card.columnconfigure(1, weight=1)
        trk_card.rowconfigure(1, weight=1)

        t_hdr = ctk.CTkFrame(trk_card, fg_color="transparent")
        t_hdr.grid(row=0, column=0, columnspan=2, sticky="ew", padx=14, pady=(10, 6))
        t_hdr.columnconfigure(0, weight=1)
        ctk.CTkLabel(
            t_hdr, text="Track Metadata (SACD_IGL & SACDTTxt)",
            font=ctk.CTkFont(family="Segoe UI", size=14, weight="bold"), text_color=TEXT_MAIN,
        ).grid(row=0, column=0, sticky="w")
        if len(disc.areas) > 1:
            area_labels = [f"{i + 1}: {a.name} ({len(a.tracks)}t)" for i, a in enumerate(disc.areas)]
            self.var_area_sel = tk.StringVar(value=area_labels[0])
            ctk.CTkOptionMenu(
                t_hdr, variable=self.var_area_sel, values=area_labels, width=180, height=28,
                corner_radius=8, fg_color=BG_INPUT, button_color=BTN_SEC, button_hover_color=BTN_SEC_HOVER,
                command=self._on_area_change,
            ).grid(row=0, column=1, sticky="e")

        cols = ("num", "title", "artist", "isrc")
        self.meta_tree = ttk.Treeview(trk_card, columns=cols, show="headings", height=7, selectmode="browse", style="Studio.Treeview")
        self.meta_tree.heading("num", text="#")
        self.meta_tree.heading("title", text="Title")
        self.meta_tree.heading("artist", text="Performer")
        self.meta_tree.heading("isrc", text="ISRC")
        self.meta_tree.column("num", width=34, anchor="center", stretch=False)
        self.meta_tree.column("title", width=165, minwidth=110)
        self.meta_tree.column("artist", width=110, minwidth=80)
        self.meta_tree.column("isrc", width=105, anchor="center", stretch=False)
        self.meta_tree.grid(row=1, column=0, sticky="nsew", padx=(14, 8), pady=(0, 12))
        self.meta_tree.bind("<<TreeviewSelect>>", self._on_track_select)

        edit_pane = ctk.CTkFrame(trk_card, fg_color="transparent")
        edit_pane.grid(row=1, column=1, sticky="nsew", padx=(4, 14), pady=(0, 12))
        edit_pane.columnconfigure(1, weight=1)

        self.var_t_title = tk.StringVar()
        self.var_t_artist = tk.StringVar()
        self.var_t_composer = tk.StringVar()
        self.var_t_songwriter = tk.StringVar()
        self.var_t_arranger = tk.StringVar()
        self.var_t_isrc = tk.StringVar()

        for r, (lbl, v) in enumerate([
            ("Title", self.var_t_title),
            ("Performer", self.var_t_artist),
            ("Composer", self.var_t_composer),
            ("Songwriter", self.var_t_songwriter),
            ("Arranger", self.var_t_arranger),
            ("ISRC", self.var_t_isrc),
        ]):
            ctk.CTkLabel(edit_pane, text=lbl, width=80, anchor="w", font=ctk.CTkFont(family="Segoe UI", size=12), text_color=TEXT_MUTED).grid(row=r, column=0, sticky="w", pady=3)
            ctk.CTkEntry(edit_pane, textvariable=v, height=28, corner_radius=8, fg_color=BG_INPUT, border_color=BORDER, text_color=TEXT_MAIN).grid(row=r, column=1, sticky="ew", pady=3)

        ctk.CTkButton(
            edit_pane, text="Apply Row Edits", width=120, height=28, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, command=self._commit_current_track,
        ).grid(row=6, column=1, sticky="e", pady=(6, 0))

        # Bottom Save / Cancel bar
        btm = ctk.CTkFrame(root, fg_color="transparent")
        btm.grid(row=2, column=0, sticky="ew")
        btm.columnconfigure(0, weight=1)
        ctk.CTkLabel(
            btm,
            text=f"In-place edit ({disc.sector_size}B/sector; preserves audio & updates 2064B EDC automatically).",
            font=ctk.CTkFont(family="Segoe UI", size=11), text_color=TEXT_DIM, anchor="w",
        ).grid(row=0, column=0, sticky="w")
        ctk.CTkButton(
            btm, text="Cancel", width=88, height=32, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, command=self.destroy,
        ).grid(row=0, column=1, padx=(0, 8))
        self.btn_save = ctk.CTkButton(
            btm, text="Save Changes In-Place", width=165, height=32, corner_radius=8,
            fg_color=ACCENT, hover_color=ACCENT_HOVER, font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            command=self._save_inplace,
        )
        self.btn_save.grid(row=0, column=2)

        self._refresh_track_table()
        if self.cur_trk_idx >= 0:
            self.meta_tree.selection_set("0")
            self._load_track_fields(0)

    def _open_lookup(self):
        rows = self.track_buffers.get(self.cur_area_idx, [])
        first_isrc = next((r.get("isrc", "") for r in rows if r.get("isrc")), "")
        OnlineLookupDialog(
            self,
            album=self.var_title.get(),
            artist=self.var_artist.get(),
            catalog=self.var_catalog.get(),
            isrc=first_isrc,
            on_apply=self._apply_online_lookup,
        )

    def _apply_online_lookup(self, details: dict):
        if details.get("title"):
            self.var_title.set(details["title"])
        if details.get("artist"):
            self.var_artist.set(details["artist"])
        if details.get("year"):
            self.var_year.set(str(details["year"]))
        if details.get("catalog"):
            self.var_catalog.set(details["catalog"])
        if details.get("publisher"):
            self.var_publisher.set(details["publisher"])
        if details.get("genre") in GENRE_CHOICES:
            self.var_genre.set(details["genre"])
        if details.get("cover_path"):
            self.var_cover.set(details["cover_path"])
        mb_tracks = details.get("tracks") or []
        for _a_idx, rows in self.track_buffers.items():
            for i, row in enumerate(rows):
                if i < len(mb_tracks):
                    if mb_tracks[i].get("title"):
                        row["title"] = mb_tracks[i]["title"]
                    if mb_tracks[i].get("performer"):
                        row["performer"] = mb_tracks[i]["performer"]
                    if mb_tracks[i].get("isrc"):
                        row["isrc"] = mb_tracks[i]["isrc"]
        self._refresh_track_table()
        if self.cur_trk_idx >= 0:
            self._load_track_fields(self.cur_trk_idx)

    def _browse_cover(self):
        p = filedialog.askopenfilename(title="Select Cover Art", filetypes=[("Images", "*.jpg *.jpeg *.png *.webp *.bmp"), ("All", "*.*")])
        if p:
            self.var_cover.set(p)

    def _refresh_cover_preview(self):
        p = self.var_cover.get().strip()
        if not p or not os.path.isfile(p):
            self._cover_ctk_img = None
            self.lbl_cover_preview.configure(image=None, text="No\nArt")
            self.var_cover_info.set("Auto-optimized to JPEG <= 1400 px on save.")
            return
        try:
            from PIL import Image
            with Image.open(p) as im:
                w, h = im.size
                fmt = str(im.format or "IMG").upper()
                thumb = im.convert("RGB")
                thumb.thumbnail((54, 54), Image.Resampling.LANCZOS)
                self._cover_ctk_img = ctk.CTkImage(light_image=thumb, dark_image=thumb, size=thumb.size)
            self.lbl_cover_preview.configure(image=self._cover_ctk_img, text="")
            kb = os.path.getsize(p) / 1024.0
            note = " (will resize <= 1400 px)" if max(w, h) > 1400 else " (ready)"
            self.var_cover_info.set(f"{fmt} {w}×{h} • {kb:.0f} KB{note}")
        except Exception:
            self._cover_ctk_img = None
            self.lbl_cover_preview.configure(image=None, text="Err")
            self.var_cover_info.set("Could not preview image.")

    def _optimize_cover_inplace(self):
        p = self.var_cover.get().strip()
        if not p or not os.path.isfile(p):
            messagebox.showinfo("No Cover Selected", "Choose or drop a cover image first.", parent=self)
            return
        try:
            from sacd_studio.core.artwork import prepare_cover_for_iso_dir
            dst = prepare_cover_for_iso_dir(p, os.path.dirname(os.path.abspath(self.disc.iso_path)), max_dim=1400)
            if dst:
                self.var_cover.set(dst)
                self._refresh_cover_preview()
        except Exception as exc:
            messagebox.showerror("Cover Optimize Failed", str(exc), parent=self)

    def _commit_current_track(self):
        if self.cur_trk_idx < 0 or self.cur_area_idx not in self.track_buffers:
            return
        rows = self.track_buffers[self.cur_area_idx]
        if self.cur_trk_idx >= len(rows):
            return
        isrc_clean = "".join(c for c in self.var_t_isrc.get().strip().upper() if c.isalnum())[:12]
        rows[self.cur_trk_idx] = {
            "title": self.var_t_title.get().strip(),
            "performer": self.var_t_artist.get().strip(),
            "composer": self.var_t_composer.get().strip(),
            "songwriter": self.var_t_songwriter.get().strip(),
            "arranger": self.var_t_arranger.get().strip(),
            "isrc": isrc_clean,
        }
        iid = str(self.cur_trk_idx)
        if self.meta_tree.exists(iid):
            d = rows[self.cur_trk_idx]
            self.meta_tree.item(iid, values=(self.cur_trk_idx + 1, d["title"], d["performer"], d["isrc"]))

    def _load_track_fields(self, trk_idx: int):
        rows = self.track_buffers.get(self.cur_area_idx, [])
        if trk_idx < 0 or trk_idx >= len(rows):
            return
        self.cur_trk_idx = trk_idx
        d = rows[trk_idx]
        self.var_t_title.set(d["title"])
        self.var_t_artist.set(d["performer"])
        self.var_t_composer.set(d["composer"])
        self.var_t_songwriter.set(d["songwriter"])
        self.var_t_arranger.set(d["arranger"])
        self.var_t_isrc.set(d["isrc"])

    def _refresh_track_table(self):
        for iid in self.meta_tree.get_children():
            self.meta_tree.delete(iid)
        for i, d in enumerate(self.track_buffers.get(self.cur_area_idx, [])):
            self.meta_tree.insert("", "end", iid=str(i), values=(i + 1, d["title"], d["performer"], d["isrc"]))

    def _on_track_select(self, _evt=None):
        sel = self.meta_tree.selection()
        if not sel:
            return
        new_idx = int(sel[0])
        if new_idx != self.cur_trk_idx:
            self._commit_current_track()
            self._load_track_fields(new_idx)

    def _on_area_change(self, choice: str):
        self._commit_current_track()
        try:
            self.cur_area_idx = max(0, int(choice.split(":")[0]) - 1)
        except Exception:
            self.cur_area_idx = 0
        self.cur_trk_idx = -1
        self._refresh_track_table()
        if self.track_buffers.get(self.cur_area_idx):
            self.meta_tree.selection_set("0")
            self._load_track_fields(0)

    def _save_inplace(self):
        self._commit_current_track()
        try:
            year_val = int(self.var_year.get().strip() or "2026")
        except ValueError:
            messagebox.showerror("Invalid Year", "Please enter a valid numeric year.", parent=self)
            return

        if not messagebox.askyesno(
            "Confirm In-Place ISO Edit",
            f"Patch Scarlet Book metadata in-place in:\n{os.path.basename(self.disc.iso_path)}?\n\n"
            "Audio sectors are untouched, and 2,064B sector EDC checksums will be updated automatically.",
            parent=self,
        ):
            return

        self.btn_save.configure(state="disabled")
        kwargs = {
            "iso_path": self.disc.iso_path,
            "album_title": self.var_title.get().strip(),
            "album_artist": self.var_artist.get().strip(),
            "catalog": self.var_catalog.get().strip(),
            "year": year_val,
            "genre": self.var_genre.get().strip(),
            "publisher": self.var_publisher.get().strip(),
            "copyright_str": self.var_copyright.get().strip(),
            "area_track_updates": self.track_buffers,
            "cover_path": self.var_cover.get().strip() or None,
        }

        def worker():
            try:
                updated = patch_sacd_iso_metadata(**kwargs)
                self.after(0, lambda d=updated: self._on_save_ok(d))
            except Exception as exc:
                self.after(0, lambda m=str(exc): self._on_save_err(m))

        threading.Thread(target=worker, daemon=True).start()

    def _on_save_ok(self, updated: SacdDiscInfo):
        if not self.winfo_exists():
            return
        self.result = updated
        self.destroy()

    def _on_save_err(self, msg: str):
        if not self.winfo_exists():
            return
        self.btn_save.configure(state="normal")
        messagebox.showerror("ISO Metadata Patch Error", msg, parent=self)
