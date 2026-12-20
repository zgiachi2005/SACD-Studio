"""Inspect, Verify, Edit Metadata & Shrink SACD ISO workspace tab mixin."""

import os
import threading
from tkinter import filedialog, messagebox, ttk
from typing import Optional

import customtkinter as ctk

from sacd_studio.core.sacd_builder import BuildCancelledError
from sacd_studio.core.sacd_editor import convert_2064_to_2048_iso
from sacd_studio.core.sacd_extractor import (
    ExtractCancelledError,
    SacdDiscInfo,
    SacdVerifyReport,
    format_iso_info_report,
    inspect_sacd_iso,
    verify_sacd_iso,
)
from sacd_studio.core.sacd_reauthor import reauthor_sacd_iso
from sacd_studio.ui.dialogs import EditIsoMetadataDialog
from sacd_studio.ui.theme import (
    ACCENT,
    ACCENT_HOVER,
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
    TEXT_DANGER,
    TEXT_MAIN,
    TEXT_MUTED,
    _fmt_duration,
    _open_folder_in_explorer,
)


class InspectTabMixin:
    """ISO Inspector, frame/EDC verifier, 2064->2048 converter, and DST/Area Shrink tab."""

    def _build_inspect_view(self, parent) -> ctk.CTkFrame:
        page = ctk.CTkFrame(parent, fg_color="transparent")
        page.columnconfigure(0, weight=1)
        page.rowconfigure(2, weight=1)

        header = ctk.CTkFrame(page, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=20, pady=(16, 10))
        ctk.CTkLabel(
            header, text="ISO Inspector, Verifier & Shrink", font=ctk.CTkFont(family="Segoe UI", size=20, weight="bold"), text_color=TEXT_MAIN
        ).pack(side="left")

        # ISO Source & Scarlet Book Summary Card
        src_card = ctk.CTkFrame(page, fg_color=BG_CARD, border_color=BORDER, border_width=1, corner_radius=12)
        src_card.grid(row=1, column=0, sticky="ew", padx=20, pady=(0, 12))
        src_card.columnconfigure(0, weight=1)

        iso_row = ctk.CTkFrame(src_card, fg_color="transparent")
        iso_row.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 6))
        iso_row.columnconfigure(0, weight=1)

        ctk.CTkEntry(
            iso_row, textvariable=self.var_insp_iso, placeholder_text="Drop or select an SACD .iso image to inspect...",
            height=34, corner_radius=8, fg_color=BG_INPUT, border_color=BORDER, text_color=TEXT_MAIN,
        ).grid(row=0, column=0, sticky="ew", padx=(0, 8))
        ctk.CTkButton(
            iso_row, text="Open SACD ISO...", width=136, height=34, corner_radius=8,
            fg_color=ACCENT, hover_color=ACCENT_HOVER, font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            command=self._open_iso_for_inspect,
        ).grid(row=0, column=1)

        ctk.CTkLabel(
            src_card, textvariable=self.var_insp_summary, font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            text_color=BADGE_FG, anchor="w",
        ).grid(row=1, column=0, sticky="ew", padx=14, pady=(2, 2))
        ctk.CTkLabel(
            src_card, textvariable=self.var_insp_details, font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_MUTED, anchor="w",
        ).grid(row=2, column=0, sticky="ew", padx=14, pady=(0, 10))

        # Track LSN Map Card
        map_card = ctk.CTkFrame(page, fg_color=BG_CARD, border_color=BORDER, border_width=1, corner_radius=12)
        map_card.grid(row=2, column=0, sticky="nsew", padx=20, pady=(0, 12))
        map_card.columnconfigure(0, weight=1)
        map_card.rowconfigure(1, weight=1)

        mbar = ctk.CTkFrame(map_card, fg_color="transparent")
        mbar.grid(row=0, column=0, sticky="ew", padx=14, pady=(12, 10))
        mbar.columnconfigure(1, weight=1)

        self.seg_insp_area = ctk.CTkSegmentedButton(
            mbar, values=["No Area Loaded"], command=self._on_insp_area_change,
            height=30, corner_radius=8, fg_color=BG_INPUT,
            selected_color=ACCENT, selected_hover_color=ACCENT_HOVER,
            unselected_color=BG_INPUT, unselected_hover_color=BTN_SEC,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
        )
        self.seg_insp_area.set("No Area Loaded")
        self.seg_insp_area.grid(row=0, column=0, sticky="w")

        vbtns = ctk.CTkFrame(mbar, fg_color="transparent")
        vbtns.grid(row=0, column=2, sticky="e")
        ctk.CTkButton(
            vbtns, text="▶ Play", width=62, height=30, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self._play_selected_insp_track,
        ).pack(side="left", padx=(0, 5))
        self.btn_insp_spec = ctk.CTkButton(
            vbtns, text="Spectrum / DR", width=98, height=30, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, text_color=BADGE_FG,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            command=self._open_insp_spectrum,
        )
        self.btn_insp_spec.pack(side="left", padx=(0, 5))
        self.btn_edit_meta = ctk.CTkButton(
            vbtns, text="Edit Meta...", width=90, height=30, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, font=ctk.CTkFont(family="Segoe UI", size=11),
            command=self._open_edit_iso_metadata,
        )
        self.btn_edit_meta.pack(side="left", padx=(0, 5))
        self.btn_to_2048 = ctk.CTkButton(
            vbtns, text="2064→2048", width=86, height=30, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, font=ctk.CTkFont(family="Segoe UI", size=11),
            command=self._convert_iso_2064_to_2048,
        )
        self.btn_to_2048.pack(side="left", padx=(0, 6))
        ctk.CTkCheckBox(
            vbtns, text="SHA-256", variable=self.var_insp_fingerprints, width=78,
            font=ctk.CTkFont(family="Segoe UI", size=11), text_color=TEXT_MUTED, fg_color=ACCENT, hover_color=ACCENT_HOVER,
        ).pack(side="left", padx=(0, 5))
        self.btn_verify = ctk.CTkButton(
            vbtns, text="✓ Verify Integrity", width=112, height=30, corner_radius=8,
            fg_color=ACCENT, hover_color=ACCENT_HOVER, font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            command=self._start_verify_iso,
        )
        self.btn_verify.pack(side="left", padx=(0, 5))
        self.btn_export_info = ctk.CTkButton(
            vbtns, text="info.txt...", width=76, height=30, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, font=ctk.CTkFont(family="Segoe UI", size=11),
            command=self._export_info_txt,
        )
        self.btn_export_info.pack(side="left", padx=(0, 5))
        self.btn_compare_iso = ctk.CTkButton(
            vbtns, text="Compare...", width=82, height=30, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, text_color=BADGE_FG,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
            command=self._open_iso_diff_dialog,
        )
        self.btn_compare_iso.pack(side="left")

        insp_wrap = ctk.CTkFrame(map_card, fg_color=BG_TABLE, corner_radius=8, border_width=1, border_color=BORDER)
        insp_wrap.grid(row=1, column=0, sticky="nsew", padx=14, pady=(0, 8))
        insp_wrap.columnconfigure(0, weight=1)
        insp_wrap.rowconfigure(0, weight=1)

        icols = ("num", "title", "isrc", "start_lsn", "sectors", "duration", "credits", "verify")
        self.insp_tree = ttk.Treeview(insp_wrap, columns=icols, show="headings", selectmode="browse", style="Studio.Treeview")
        for cid, heading, w, anc, st in [
            ("num", "#", 40, "center", False),
            ("title", "Track Title", 200, "w", True),
            ("isrc", "ISRC", 104, "center", False),
            ("start_lsn", "Start LSN", 84, "center", False),
            ("sectors", "Sectors", 76, "center", False),
            ("duration", "Length", 64, "center", False),
            ("credits", "Credits (Perf / Comp / Song / Arr)", 190, "w", True),
            ("verify", "Integrity / SHA-256", 150, "center", False),
        ]:
            self.insp_tree.heading(cid, text=heading)
            self.insp_tree.column(cid, width=w, anchor=anc, stretch=st)
        self.insp_tree.tag_configure("odd", background=BG_TABLE)
        self.insp_tree.tag_configure("even", background=BG_TABLE_ALT)

        ivsb = ttk.Scrollbar(insp_wrap, orient="vertical", command=self.insp_tree.yview, style="Studio.Vertical.TScrollbar")
        self.insp_tree.configure(yscrollcommand=ivsb.set)
        self.insp_tree.grid(row=0, column=0, sticky="nsew", padx=(2, 0), pady=2)
        ivsb.grid(row=0, column=1, sticky="ns", pady=2, padx=(0, 2))

        self._build_audition_bar(map_card).grid(row=2, column=0, sticky="ew", padx=14, pady=(0, 12))

        # Bottom Card: 1-Click ISO Shrink / Re-authoring & Progress
        shrink_card = ctk.CTkFrame(page, fg_color=BG_CARD, border_color=BORDER, border_width=1, corner_radius=12)
        shrink_card.grid(row=3, column=0, sticky="ew", padx=20, pady=(0, 18))
        shrink_card.columnconfigure(0, weight=1)

        srow1 = ctk.CTkFrame(shrink_card, fg_color="transparent")
        srow1.grid(row=0, column=0, sticky="ew", padx=16, pady=(12, 8))
        ctk.CTkLabel(
            srow1, text="ISO Shrink / Re-author", font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"), text_color=TEXT_MAIN
        ).pack(side="left", padx=(0, 12))

        self.seg_shrink_mode = ctk.CTkSegmentedButton(
            srow1, values=["DST Compress (~50%)", "Strip to Stereo 2.0", "Strip to Multichannel"],
            variable=self.var_shrink_mode, command=self._on_shrink_mode_change,
            height=30, corner_radius=8, fg_color=BG_INPUT,
            selected_color=ACCENT, selected_hover_color=ACCENT_HOVER,
            unselected_color=BG_INPUT, unselected_hover_color=BTN_SEC,
            font=ctk.CTkFont(family="Segoe UI", size=12),
        )
        self.seg_shrink_mode.pack(side="left", padx=(0, 12))

        self.sw_shrink_dst = ctk.CTkSwitch(
            srow1, text="DST Lossless", variable=self.var_shrink_dst,
            progress_color=ACCENT, button_color=TEXT_MAIN,
            font=ctk.CTkFont(family="Segoe UI", size=12), text_color=TEXT_MUTED,
        )
        self.sw_shrink_dst.pack(side="left", padx=(0, 12))

        ctk.CTkCheckBox(
            srow1, text="Auto-Verify", variable=self.var_auto_verify, width=88,
            checkbox_width=16, checkbox_height=16, fg_color=ACCENT, hover_color=ACCENT_HOVER,
            font=ctk.CTkFont(family="Segoe UI", size=11), text_color=TEXT_MUTED,
        ).pack(side="left", padx=(0, 8))
        ctk.CTkCheckBox(
            srow1, text="Save Reports", variable=self.var_auto_verify_reports, width=96,
            checkbox_width=16, checkbox_height=16, fg_color=ACCENT, hover_color=ACCENT_HOVER,
            font=ctk.CTkFont(family="Segoe UI", size=11), text_color=TEXT_MUTED,
        ).pack(side="left")

        srow2 = ctk.CTkFrame(shrink_card, fg_color="transparent")
        srow2.grid(row=1, column=0, sticky="ew", padx=16, pady=(2, 6))
        srow2.columnconfigure(0, weight=1)

        self.insp_progress = ctk.CTkProgressBar(srow2, height=10, corner_radius=5, fg_color=BG_INPUT, progress_color=ACCENT)
        self.insp_progress.set(0)
        self.insp_progress.grid(row=0, column=0, sticky="ew", padx=(0, 10))

        self.btn_reauth_open = ctk.CTkButton(
            srow2, text="Open Folder", width=92, height=34, corner_radius=8,
            fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, font=ctk.CTkFont(family="Segoe UI", size=11),
            command=lambda: _open_folder_in_explorer(self.last_reauth_iso or self.var_insp_iso.get()),
        )
        self.btn_reauth_open.grid(row=0, column=1, padx=(0, 6))

        self.btn_insp_cancel = ctk.CTkButton(
            srow2, text="Cancel", width=70, height=34, corner_radius=8, state="disabled",
            fg_color=BTN_DANGER, hover_color=BTN_DANGER_HOVER, text_color=TEXT_DANGER,
            font=ctk.CTkFont(family="Segoe UI", size=12), command=self._cancel_inspect_job,
        )
        self.btn_insp_cancel.grid(row=0, column=2, padx=(0, 6))

        self.btn_reauthor = ctk.CTkButton(
            srow2, text="Re-author ISO...", width=142, height=34, corner_radius=8,
            fg_color=ACCENT, hover_color=ACCENT_HOVER, font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            command=self._start_reauthor_iso,
        )
        self.btn_reauthor.grid(row=0, column=3)

        ctk.CTkLabel(
            shrink_card, textvariable=self.var_insp_status, font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_MUTED, anchor="w",
        ).grid(row=2, column=0, sticky="ew", padx=16, pady=(0, 12))

        return page

    def _open_iso_for_inspect(self):
        path = filedialog.askopenfilename(
            title="Open SACD ISO Image to Inspect",
            filetypes=[("SACD ISO Image (*.iso)", "*.iso"), ("All Files", "*.*")],
        )
        if path:
            self._load_iso_for_inspect(path)

    def _load_iso_for_inspect(self, path: str):
        self.var_insp_iso.set(path)
        self.var_insp_status.set("Inspecting Scarlet Book headers...")
        self.insp_report = None

        def worker():
            try:
                disc = inspect_sacd_iso(path)
                self.after(0, lambda: self._on_insp_iso_loaded(disc, None))
            except Exception as exc:
                self.after(0, lambda: self._on_insp_iso_loaded(None, exc))

        threading.Thread(target=worker, daemon=True).start()

    def _on_insp_iso_loaded(self, disc: Optional[SacdDiscInfo], error: Optional[Exception]):
        if error or not disc:
            self.var_insp_status.set(f"Error: {error}")
            messagebox.showerror("Invalid SACD ISO", str(error))
            return

        self.insp_disc = disc
        self.insp_area_idx = 0
        self.insp_report = None

        sz_mb = disc.file_size / (1024 * 1024)
        yr_str = f" ({disc.year})" if disc.year else ""
        self.var_insp_summary.set(
            f"{disc.album_title} — {disc.album_artist}{yr_str}  •  Scarlet Book v{disc.scarletbook_version}  •  "
            f"{disc.sector_size}B/sector (+{disc.data_offset}B)  •  {sz_mb:.1f} MB ({disc.total_sectors:,} sectors)"
        )
        meta_parts = []
        if disc.catalog:
            meta_parts.append(f"Catalog: {disc.catalog}")
        if disc.genre:
            meta_parts.append(f"Genre: {disc.genre}")
        if disc.publisher:
            meta_parts.append(f"Publisher: {disc.publisher}")
        if disc.copyright_str:
            meta_parts.append(f"Copyright: {disc.copyright_str}")
        self.var_insp_details.set("  •  ".join(meta_parts) if meta_parts else "No additional disc text fields.")

        area_labels = [
            f"{a.name} ({'DST' if a.is_dst else 'DSD'} • {a.avg_bitrate_kbps:,.0f} kbps)"
            for a in disc.areas
        ]
        if area_labels:
            self.seg_insp_area.configure(values=area_labels)
            self.seg_insp_area.set(area_labels[0])
        self._refresh_insp_tree()
        self.insp_progress.set(0)
        self.var_insp_status.set("ISO loaded. Click 'Verify Integrity' to scan all sectors, 'Export info.txt', or 'Re-author ISO'.")

    def _on_insp_area_change(self, value: str):
        if not self.insp_disc:
            return
        for idx, a in enumerate(self.insp_disc.areas):
            if value.startswith(a.name):
                self.insp_area_idx = idx
                break
        self._refresh_insp_tree()

    def _refresh_insp_tree(self):
        self.insp_tree.delete(*self.insp_tree.get_children())
        if not self.insp_disc or not self.insp_disc.areas:
            return
        area = self.insp_disc.areas[self.insp_area_idx]
        verify_area = None
        if self.insp_report and self.insp_area_idx < len(self.insp_report.areas):
            verify_area = self.insp_report.areas[self.insp_area_idx]

        for idx, trk in enumerate(area.tracks):
            tag = "even" if idx % 2 else "odd"
            cred_parts = []
            if trk.performer and trk.performer != self.insp_disc.album_artist:
                cred_parts.append(f"Perf: {trk.performer}")
            if trk.composer:
                cred_parts.append(f"Comp: {trk.composer}")
            if trk.songwriter:
                cred_parts.append(f"Song: {trk.songwriter}")
            if trk.arranger:
                cred_parts.append(f"Arr: {trk.arranger}")
            credits_str = " | ".join(cred_parts) if cred_parts else (trk.performer or "—")

            v_str = "—"
            if verify_area and idx < len(verify_area.tracks):
                vt = verify_area.tracks[idx]
                if vt.errors:
                    v_str = f"ERR ({len(vt.errors)})"
                elif vt.warnings:
                    v_str = f"WARN ({len(vt.warnings)})"
                else:
                    v_str = f"OK ({vt.frames_checked}f)"
                if getattr(vt, "sha256", ""):
                    v_str += f" • {vt.sha256[:8]}"

            self.insp_tree.insert(
                "", "end", iid=str(idx), tags=(tag,),
                values=(
                    f"{trk.index:02d}",
                    trk.title,
                    trk.isrc or "—",
                    f"{trk.start_lsn:,}",
                    f"{trk.length_lsn:,}",
                    _fmt_duration(trk.duration_sec),
                    credits_str,
                    v_str,
                ),
            )

    def _set_insp_busy(self, busy: bool):
        self.insp_busy = busy
        st = "disabled" if busy else "normal"
        self.btn_verify.configure(state=st)
        self.btn_reauthor.configure(state=st)
        self.btn_edit_meta.configure(state=st)
        self.btn_to_2048.configure(state=st)
        self.btn_insp_spec.configure(state=st)
        self.btn_export_info.configure(state=st)
        self.btn_insp_cancel.configure(state="normal" if busy else "disabled")

    def _cancel_inspect_job(self):
        if self.insp_busy:
            self.insp_cancel.set()
            self.var_insp_status.set("Cancelling...")

    def _play_selected_insp_track(self):
        if not self.insp_disc or not self.insp_disc.areas:
            messagebox.showinfo("No ISO Loaded", "Please open an SACD ISO file first.")
            return
        area = self.insp_disc.areas[self.insp_area_idx]
        if not area.tracks:
            return
        sel = self.insp_tree.selection()
        idx = int(sel[0]) if sel else 0
        idx = max(0, min(idx, len(area.tracks) - 1))
        trk = area.tracks[idx]
        self._audition_playing_key = self._selected_audition_key()
        self.audition_player.play_iso_track_ab(
            self.insp_disc,
            area,
            trk,
            label=f"{trk.index:02d} - {trk.title}",
            on_error=lambda m: self.after(0, lambda msg=m: messagebox.showerror("Audition Playback Error", msg)),
        )

    def _open_insp_spectrum(self):
        if not self.insp_disc or not self.insp_disc.areas:
            messagebox.showinfo("No ISO Loaded", "Please open an SACD ISO file first.")
            return
        area = self.insp_disc.areas[self.insp_area_idx]
        if not area.tracks:
            return
        sel = self.insp_tree.selection()
        idx = int(sel[0]) if sel else 0
        idx = max(0, min(idx, len(area.tracks) - 1))
        self._open_iso_track_spectrum(self.insp_disc, area, area.tracks[idx], lpf_hz=30000)

    def _open_edit_iso_metadata(self):
        if self.insp_busy:
            return
        if not self.insp_disc or not self.insp_disc.areas:
            messagebox.showinfo("No ISO Loaded", "Please open an SACD ISO file first.")
            return
        dlg = EditIsoMetadataDialog(self, self.insp_disc)
        self.wait_window(dlg)
        if dlg.result:
            updated = dlg.result
            self._on_insp_iso_loaded(updated, None)
            self.var_insp_status.set("In-place metadata updated.")
            if (
                self.ext_disc is not None
                and os.path.abspath(self.ext_disc.iso_path) == os.path.abspath(updated.iso_path)
            ):
                self._on_iso_loaded(updated, None)

    def _convert_iso_2064_to_2048(self):
        if self.insp_busy:
            return
        if not self.insp_disc:
            messagebox.showerror("No ISO Loaded", "Please open an SACD ISO file first.")
            return
        if self.insp_disc.sector_size != 2064:
            messagebox.showinfo(
                "Already Clean 2,048B ISO",
                f"'{os.path.basename(self.insp_disc.iso_path)}' already uses {self.insp_disc.sector_size}B/sector "
                "(only raw 2,064-byte/sector SACD ISOs need header/EDC stripping).",
            )
            return

        src_iso = self.insp_disc.iso_path
        stem = os.path.splitext(os.path.basename(src_iso))[0]
        out_iso = filedialog.asksaveasfilename(
            title="Save Clean 2,048B SACD ISO As",
            initialdir=os.path.dirname(src_iso),
            initialfile=f"{stem}_2048.iso",
            defaultextension=".iso",
            filetypes=[("SACD ISO Image (*.iso)", "*.iso"), ("All Files", "*.*")],
        )
        if not out_iso:
            return

        self._set_insp_busy(True)
        self.insp_cancel.clear()
        self.insp_progress.set(0)
        from sacd_studio.core.progress import ProgressTracker
        tracker = ProgressTracker(total_bytes=os.path.getsize(src_iso))

        def on_prog(step, total, msg):
            frac, label = tracker.update(step, total, msg)
            self.after(0, lambda f=frac, m=label: (self.insp_progress.set(f), self.var_insp_status.set(m)))

        def worker():
            try:
                res = convert_2064_to_2048_iso(
                    src_iso_path=src_iso,
                    out_iso_path=out_iso,
                    progress_cb=on_prog,
                    cancel_event=self.insp_cancel,
                    verify_edc=True,
                )
                self.after(0, lambda: self._on_2064_done(out_iso, res, None))
            except Exception as exc:
                self.after(0, lambda: self._on_2064_done(out_iso, None, exc))

        threading.Thread(target=worker, daemon=True).start()

    def _open_iso_diff_dialog(self):
        from sacd_studio.ui.dialogs.iso_diff_dialog import IsoDiffDialog
        IsoDiffDialog(
            self,
            iso_a=self.var_insp_iso.get().strip(),
            iso_b=(self.last_reauth_iso or "").strip(),
        )

    def _on_2064_done(self, out_iso: str, res: Optional[dict], error: Optional[Exception]):
        self._set_insp_busy(False)
        if isinstance(error, BuildCancelledError):
            self.insp_progress.set(0)
            self.var_insp_status.set("2064B -> 2048B conversion cancelled.")
        elif error or not res:
            self.var_insp_status.set(f"Error: {error}")
            messagebox.showerror("2064B -> 2048B Conversion Failed", str(error))
        else:
            self.last_reauth_iso = out_iso
            self.insp_progress.set(1.0)
            saved_mb = res["saved_bytes"] / (1024 * 1024)
            out_mb = res["out_size"] / (1024 * 1024)
            edc_err = int(res.get("edc_errors", 0))
            edc_note = f" • EDC err: {edc_err}"
            self.var_insp_status.set(
                f"100% — Converted to clean 2,048B ISO: {os.path.basename(out_iso)} ({out_mb:.1f} MB, {saved_mb:.1f} MB stripped{edc_note})"
            )
            messagebox.showinfo(
                "2064B -> 2048B Conversion Complete",
                f"Created clean 2,048B Scarlet Book ISO:\n{out_iso}\n\n"
                f"Sectors: {res['sectors_converted']:,}  •  Saved: {saved_mb:.2f} MB  •  EDC Errors: {edc_err}",
            )

    def _start_verify_iso(self):
        if self.insp_busy:
            return
        if not self.insp_disc:
            messagebox.showerror("No ISO Loaded", "Please open an SACD ISO file first.")
            return

        disc = self.insp_disc
        want_fp = bool(self.var_insp_fingerprints.get())
        self._set_insp_busy(True)
        self.insp_cancel.clear()
        self.insp_progress.set(0)
        from sacd_studio.core.progress import ProgressTracker
        tracker = ProgressTracker(total_bytes=disc.file_size)

        def on_prog(step, total, msg):
            frac, label = tracker.update(step, total, msg)
            self.after(0, lambda f=frac, m=label: (self.insp_progress.set(f), self.var_insp_status.set(m)))

        def worker():
            try:
                report = verify_sacd_iso(
                    disc,
                    progress_cb=on_prog,
                    cancel_event=self.insp_cancel,
                    compute_fingerprints=want_fp,
                )
                self.after(0, lambda: self._on_verify_done(report, None))
            except Exception as exc:
                self.after(0, lambda: self._on_verify_done(None, exc))

        threading.Thread(target=worker, daemon=True).start()

    def _on_verify_done(self, report: Optional[SacdVerifyReport], error: Optional[Exception]):
        self._set_insp_busy(False)
        if isinstance(error, ExtractCancelledError):
            self.insp_progress.set(0)
            self.var_insp_status.set("Verification cancelled.")
        elif error or not report:
            self.var_insp_status.set(f"Verification error: {error}")
            messagebox.showerror("Verification Failed", str(error))
        else:
            self.insp_report = report
            self.insp_progress.set(1.0)
            self._refresh_insp_tree()
            edc_note = (
                f", EDC {report.edc_sectors_checked:,} sec ({report.edc_errors} err)"
                if getattr(report, "edc_sectors_checked", 0) > 0
                else ""
            )
            lint_cnt = len(getattr(report, "lint_warnings", []) or [])
            if report.passed:
                self.var_insp_status.set(
                    f"PASSED — {report.sectors_checked:,} sectors, {report.frames_checked:,} frames{edc_note} "
                    f"(0 errors, {len(report.warnings)} warning(s), {lint_cnt} lint)."
                )
                messagebox.showinfo(
                    "Integrity Check Passed",
                    f"All {report.sectors_checked:,} sectors and {report.frames_checked:,} audio frames passed integrity verification!\n"
                    f"EDC Checked: {getattr(report, 'edc_sectors_checked', 0):,} sectors ({getattr(report, 'edc_errors', 0)} errors)\n"
                    f"Warnings: {len(report.warnings)}  •  Lint Notices: {lint_cnt}",
                )
            else:
                self.var_insp_status.set(
                    f"FAILED — {len(report.errors)} error(s){edc_note}, {len(report.warnings)} warning(s)."
                )
                preview = "\n".join(report.errors[:8])
                messagebox.showwarning(
                    "Integrity Issues Found",
                    f"Found {len(report.errors)} error(s) across {report.sectors_checked:,} sectors:\n\n{preview}",
                )

    def _export_info_txt(self):
        if not self.insp_disc:
            messagebox.showerror("No ISO Loaded", "Please open an SACD ISO file first.")
            return
        default_name = os.path.splitext(os.path.basename(self.insp_disc.iso_path))[0] + "_info.txt"
        out_path = filedialog.asksaveasfilename(
            title="Export SACD ISO Info Report",
            initialdir=os.path.dirname(self.insp_disc.iso_path),
            initialfile=default_name,
            defaultextension=".txt",
            filetypes=[("Text Report (*.txt)", "*.txt"), ("All Files", "*.*")],
        )
        if not out_path:
            return
        text = format_iso_info_report(self.insp_disc, verify_report=self.insp_report)
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(text)
        self.var_insp_status.set(f"Exported report: {os.path.basename(out_path)}")
        messagebox.showinfo("Report Exported", f"Saved info report to:\n{out_path}")

    def _on_shrink_mode_change(self, val: str):
        if val.startswith("DST Compress"):
            self.var_shrink_dst.set(True)

    def _start_reauthor_iso(self):
        if self.insp_busy:
            return
        if not self.insp_disc:
            messagebox.showerror("No ISO Loaded", "Please open an SACD ISO file first.")
            return

        mode = self.var_shrink_mode.get()
        keep_stereo = True
        keep_mch = True
        suffix = "_dst"
        if mode.startswith("Strip to Stereo"):
            keep_mch = False
            suffix = "_stereo"
        elif mode.startswith("Strip to Multichannel"):
            keep_stereo = False
            suffix = "_mch"
        use_dst = True if mode.startswith("DST Compress") else self.var_shrink_dst.get()
        workers = self._workers()

        src_iso = self.insp_disc.iso_path
        stem = os.path.splitext(os.path.basename(src_iso))[0]
        out_iso = filedialog.asksaveasfilename(
            title="Save Re-authored SACD ISO As",
            initialdir=os.path.dirname(src_iso),
            initialfile=f"{stem}{suffix}.iso",
            defaultextension=".iso",
            filetypes=[("SACD ISO Image (*.iso)", "*.iso"), ("All Files", "*.*")],
        )
        if not out_iso:
            return

        from sacd_studio.core.disk_check import check_disk_space, estimate_reauthor_bytes
        from sacd_studio.core.progress import ProgressTracker

        est_out, est_tmp = estimate_reauthor_bytes(self.insp_disc, keep_stereo, keep_mch, use_dst)
        dcheck = check_disk_space(out_iso, est_out, est_tmp)
        if not dcheck.ok:
            if not messagebox.askyesno("Low Disk Space Warning", f"{dcheck.message}\n\nContinue anyway?"):
                return

        total_dur = 0.0
        for a in self.insp_disc.areas:
            if a.is_multichannel and not keep_mch:
                continue
            if (not a.is_multichannel) and not keep_stereo:
                continue
            total_dur += sum(max(0.0, float(t.duration_sec or 0.0)) for t in a.tracks)
        want_verify = bool(self.var_auto_verify.get())
        want_reports = bool(self.var_auto_verify_reports.get())

        self._set_insp_busy(True)
        self.insp_cancel.clear()
        self.insp_progress.set(0)
        tracker = ProgressTracker(audio_duration_sec=total_dur, total_bytes=est_out)

        def on_prog(step, total, msg):
            frac, label = tracker.update(step, total, msg)
            self.after(0, lambda f=frac, m=label: (self.insp_progress.set(f), self.var_insp_status.set(m)))

        def worker():
            try:
                res = reauthor_sacd_iso(
                    src_iso_path=src_iso,
                    out_iso_path=out_iso,
                    keep_stereo=keep_stereo,
                    keep_mch=keep_mch,
                    use_dst=use_dst,
                    progress_cb=on_prog,
                    cancel_event=self.insp_cancel,
                    workers=workers,
                )
                extra_note = ""
                if want_verify or want_reports:
                    self.after(0, lambda: self.var_insp_status.set("Auto-verifying re-authored SACD ISO..."))
                    out_disc = inspect_sacd_iso(out_iso)
                    rep = verify_sacd_iso(out_disc, cancel_event=self.insp_cancel, compute_fingerprints=False)
                    extra_note = f" • Verify: {'PASSED' if rep.passed else f'FAILED ({len(rep.errors)} err)'}"
                    if want_reports:
                        out_stem = os.path.splitext(out_iso)[0]
                        with open(f"{out_stem}_info.txt", "w", encoding="utf-8") as fh:
                            fh.write(format_iso_info_report(out_disc, verify_report=rep))
                        try:
                            from sacd_studio.dsp.loudness import generate_album_dr_report
                            generate_album_dr_report(out_iso, f"{out_stem}_DR.txt", workers=workers, cancel_event=self.insp_cancel)
                            extra_note += " • Saved _info.txt + _DR.txt"
                        except Exception:
                            extra_note += " • Saved _info.txt"
                self.after(0, lambda en=extra_note: self._on_reauthor_done(out_iso, res, None, en))
            except Exception as exc:
                self.after(0, lambda e=exc: self._on_reauthor_done(out_iso, None, e, ""))

        threading.Thread(target=worker, daemon=True).start()

    def _on_reauthor_done(self, out_iso: str, summary: Optional[dict], error: Optional[Exception], extra_note: str = ""):
        self._set_insp_busy(False)
        if isinstance(error, BuildCancelledError):
            self.insp_progress.set(0)
            self.var_insp_status.set("Re-authoring cancelled.")
        elif error or not summary:
            self.var_insp_status.set(f"Error: {error}")
            messagebox.showerror("Re-authoring Failed", str(error))
        else:
            self.last_reauth_iso = out_iso
            self.insp_progress.set(1.0)
            src_mb = summary["src_size"] / (1024 * 1024)
            out_mb = summary["out_size"] / (1024 * 1024)
            pct = summary["saved_pct"]
            self.var_insp_status.set(
                f"100% — Re-authored {os.path.basename(out_iso)}: {src_mb:.1f} MB -> {out_mb:.1f} MB ({pct:+.1f}% saved){extra_note}"
            )
            messagebox.showinfo(
                "Re-authoring Complete",
                f"Created: {out_iso}\n"
                f"Areas kept: {', '.join(summary['areas_kept'])}\n"
                f"Size: {src_mb:.2f} MB -> {out_mb:.2f} MB ({pct:.1f}% reduction){extra_note}",
            )
