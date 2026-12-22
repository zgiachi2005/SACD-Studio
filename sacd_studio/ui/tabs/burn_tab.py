"""Integrated Burn Optical Disc workspace tab mixin (SACD-R .iso & Red Book Audio CD)."""

import os
import tempfile
import threading
from tkinter import filedialog, messagebox
from typing import List, Optional

import customtkinter as ctk

from sacd_studio.core.cd_exporter import CdExportCancelledError, export_sacd_iso_to_redbook_cd
from sacd_studio.core.disk_check import check_disk_space, estimate_cd_export_bytes
from sacd_studio.core.progress import ProgressTracker
from sacd_studio.core.sacd_extractor import inspect_sacd_iso
from sacd_studio.services.disc_burner import (
    BURN_SPEED_OPTIONS,
    BurnCancelledError,
    OpticalDriveInfo,
    burn_audio_cd,
    burn_sacd_iso,
    check_burn_tools,
    check_media_capacity,
    list_optical_drives,
)
from sacd_studio.ui.dialogs.authoring_dsp import attach_tooltip
from sacd_studio.ui.theme import (
    ACCENT,
    ACCENT_HOVER,
    BADGE_FG,
    BG_CARD,
    BG_INPUT,
    BORDER,
    BTN_DANGER,
    BTN_DANGER_HOVER,
    BTN_SEC,
    BTN_SEC_HOVER,
    CD_CLIP_GUARD_GUI_MAP,
    CD_DITHER_GUI_MAP,
    CD_GAIN_GUI_MAP,
    OK_GREEN,
    TEXT_DANGER,
    TEXT_DIM,
    TEXT_MAIN,
    TEXT_MUTED,
    WARN_AMBER,
)

BURN_MODE_ISO_LABEL = "SACD-R Image (.iso)"
BURN_MODE_CD_LABEL = "Red Book Audio CD (.cue / WAV)"


class BurnTabMixin:
    """Integrated workspace tab for burning SACD-R DVD images and Red Book Audio CDs."""

    def _build_burn_view(self, parent) -> ctk.CTkFrame:
        page = ctk.CTkFrame(parent, fg_color="transparent")
        page.columnconfigure(0, weight=1)
        page.rowconfigure(3, weight=1)

        self._burn_drives: List[OpticalDriveInfo] = []
        self._burn_drives_loaded_once = False
        self._burn_tools_info = check_burn_tools()
        self.var_burn_status.set(f"Ready — {self._burn_tools_info.get('summary', '')}")

        # Header
        header = ctk.CTkFrame(page, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=20, pady=(16, 10))
        header.columnconfigure(0, weight=1)

        title_row = ctk.CTkFrame(header, fg_color="transparent")
        title_row.grid(row=0, column=0, sticky="ew")
        title_row.columnconfigure(0, weight=1)
        ctk.CTkLabel(
            title_row,
            text="Burn Optical Disc",
            font=ctk.CTkFont(family="Segoe UI", size=20, weight="bold"),
            text_color=TEXT_MAIN,
        ).grid(row=0, column=0, sticky="w")
        ctk.CTkLabel(
            title_row,
            text=f"Backend: {self._burn_tools_info.get('summary', 'Ready')}",
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_MUTED,
        ).grid(row=0, column=1, sticky="e")

        self.seg_burn_mode = ctk.CTkSegmentedButton(
            header,
            values=[BURN_MODE_ISO_LABEL, BURN_MODE_CD_LABEL],
            variable=self.var_burn_mode,
            command=lambda _v: self._on_burn_mode_change(),
            height=32,
            corner_radius=8,
            fg_color=BG_INPUT,
            selected_color=ACCENT,
            selected_hover_color=ACCENT_HOVER,
            unselected_color=BG_INPUT,
            unselected_hover_color=BTN_SEC,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
        )
        self.seg_burn_mode.grid(row=1, column=0, sticky="ew", pady=(10, 0))
        attach_tooltip(
            header,
            "Choose SACD-R (.iso to DVD-R/DVD+R/DVD+R DL) or Red Book Audio CD (.cue sheet or folder of 16-bit / 44.1 kHz WAV files).",
        )

        # Source & capacity card
        src_card = ctk.CTkFrame(page, fg_color=BG_CARD, border_color=BORDER, border_width=1, corner_radius=12)
        src_card.grid(row=1, column=0, sticky="ew", padx=20, pady=(0, 10))
        src_card.columnconfigure(1, weight=1)

        self.lbl_burn_src = ctk.CTkLabel(
            src_card,
            text="ISO Image:",
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            text_color=TEXT_MAIN,
        )
        self.lbl_burn_src.grid(row=0, column=0, padx=(16, 10), pady=(14, 6), sticky="w")
        self.ent_burn_src = ctk.CTkEntry(
            src_card,
            textvariable=self.var_burn_source,
            placeholder_text="Select an SACD .iso image (or switch above for Audio CD .cue / WAV folder)...",
            height=32,
            corner_radius=7,
            fg_color=BG_INPUT,
            border_color=BORDER,
            text_color=TEXT_MAIN,
        )
        self.ent_burn_src.grid(row=0, column=1, padx=(0, 8), pady=(14, 6), sticky="ew")
        self.var_burn_source.trace_add("write", lambda *_a: self._update_burn_capacity())
        self.btn_burn_browse_src = ctk.CTkButton(
            src_card,
            text="Browse...",
            width=96,
            height=32,
            corner_radius=8,
            fg_color=BTN_SEC,
            hover_color=BTN_SEC_HOVER,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self._burn_browse_source,
        )
        self.btn_burn_browse_src.grid(row=0, column=2, padx=(0, 16), pady=(14, 6))

        self.lbl_burn_capacity = ctk.CTkLabel(
            src_card,
            textvariable=self.var_burn_capacity,
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_DIM,
            anchor="w",
        )
        self.lbl_burn_capacity.grid(row=1, column=0, columnspan=3, padx=16, pady=(0, 8), sticky="ew")

        self.burn_iso_cd_row = ctk.CTkFrame(src_card, fg_color="transparent")
        self.burn_iso_cd_row.grid(row=2, column=0, columnspan=3, padx=16, pady=(0, 12), sticky="ew")
        ctk.CTkLabel(
            self.burn_iso_cd_row, text="Auto-Convert ISO → Red Book CD:",
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"), text_color=BADGE_FG,
        ).pack(side="left", padx=(0, 10))
        ctk.CTkLabel(self.burn_iso_cd_row, text="Gain:", font=ctk.CTkFont(size=11), text_color=TEXT_MUTED).pack(side="left", padx=(0, 4))
        self.opt_burn_cd_gain = ctk.CTkOptionMenu(
            self.burn_iso_cd_row, variable=self.var_burn_cd_gain,
            values=list(CD_GAIN_GUI_MAP.keys()), width=136, height=26, fg_color=BG_INPUT, button_color=BTN_SEC,
        )
        self.opt_burn_cd_gain.pack(side="left", padx=(0, 10))
        ctk.CTkLabel(self.burn_iso_cd_row, text="Dither:", font=ctk.CTkFont(size=11), text_color=TEXT_MUTED).pack(side="left", padx=(0, 4))
        self.opt_burn_cd_dither = ctk.CTkOptionMenu(
            self.burn_iso_cd_row, variable=self.var_burn_cd_dither,
            values=list(CD_DITHER_GUI_MAP.keys()), width=116, height=26, fg_color=BG_INPUT, button_color=BTN_SEC,
        )
        self.opt_burn_cd_dither.pack(side="left", padx=(0, 10))
        ctk.CTkLabel(self.burn_iso_cd_row, text="Clip Guard:", font=ctk.CTkFont(size=11), text_color=TEXT_MUTED).pack(side="left", padx=(0, 4))
        self.opt_burn_cd_cg = ctk.CTkOptionMenu(
            self.burn_iso_cd_row, variable=self.var_burn_cd_clip_guard,
            values=list(CD_CLIP_GUARD_GUI_MAP.keys()), width=164, height=26, fg_color=BG_INPUT, button_color=BTN_SEC,
        )
        self.opt_burn_cd_cg.pack(side="left")
        self.burn_iso_cd_row.grid_remove()

        # Optical drive & burn options card
        opt_card = ctk.CTkFrame(page, fg_color=BG_CARD, border_color=BORDER, border_width=1, corner_radius=12)
        opt_card.grid(row=2, column=0, sticky="ew", padx=20, pady=(0, 10))
        opt_card.columnconfigure(1, weight=1)

        ctk.CTkLabel(
            opt_card,
            text="Optical Drive:",
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            text_color=TEXT_MAIN,
        ).grid(row=0, column=0, padx=(16, 10), pady=(14, 8), sticky="w")
        self.opt_burn_drive = ctk.CTkOptionMenu(
            opt_card,
            variable=self.var_burn_drive,
            values=["Click Refresh Drives or open tab to scan..."],
            height=32,
            fg_color=BG_INPUT,
            button_color=BTN_SEC,
            button_hover_color=BTN_SEC_HOVER,
            command=lambda _v: self._update_burn_capacity(),
        )
        self.opt_burn_drive.grid(row=0, column=1, padx=(0, 8), pady=(14, 8), sticky="ew")
        self.btn_burn_refresh_drives = ctk.CTkButton(
            opt_card,
            text="Refresh Drives",
            width=116,
            height=32,
            corner_radius=8,
            fg_color=BTN_SEC,
            hover_color=BTN_SEC_HOVER,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self._refresh_burn_drives,
        )
        self.btn_burn_refresh_drives.grid(row=0, column=2, padx=(0, 16), pady=(14, 8))

        opts_row = ctk.CTkFrame(opt_card, fg_color="transparent")
        opts_row.grid(row=1, column=0, columnspan=3, padx=16, pady=(0, 14), sticky="ew")

        ctk.CTkLabel(
            opts_row, text="Write Speed:", font=ctk.CTkFont(family="Segoe UI", size=12), text_color=TEXT_MUTED
        ).pack(side="left", padx=(0, 6))
        self.opt_burn_speed = ctk.CTkOptionMenu(
            opts_row,
            variable=self.var_burn_speed,
            values=list(BURN_SPEED_OPTIONS),
            width=88,
            height=28,
            fg_color=BG_INPUT,
            button_color=BTN_SEC,
            button_hover_color=BTN_SEC_HOVER,
        )
        self.opt_burn_speed.pack(side="left", padx=(0, 16))
        attach_tooltip(self.opt_burn_speed, "Lower speeds (2x–4x) reduce read errors on older standalone SACD/CD players.")

        self.chk_burn_finalize = ctk.CTkCheckBox(
            opts_row,
            text="Finalize Disc (DAO)",
            variable=self.var_burn_finalize,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color=TEXT_MAIN,
        )
        self.chk_burn_finalize.pack(side="left", padx=(0, 16))
        attach_tooltip(
            self.chk_burn_finalize,
            "Disc-At-Once finalization is required for standalone SACD-R and Audio CD hardware players.",
        )

        self.chk_burn_verify = ctk.CTkCheckBox(
            opts_row,
            text="Verify After Burn",
            variable=self.var_burn_verify,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color=TEXT_MAIN,
        )
        self.chk_burn_verify.pack(side="left", padx=(0, 16))
        attach_tooltip(
            self.chk_burn_verify,
            "Reads back the burned disc and verifies SHA-256 integrity against the source ISO before ejecting.",
        )

        self.chk_burn_eject = ctk.CTkCheckBox(
            opts_row,
            text="Eject When Done",
            variable=self.var_burn_eject,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            text_color=TEXT_MAIN,
        )
        self.chk_burn_eject.pack(side="left")
        attach_tooltip(self.chk_burn_eject, "Automatically opens the optical drive tray once burning completes.")

        # Live burn log card
        log_card = ctk.CTkFrame(page, fg_color=BG_CARD, border_color=BORDER, border_width=1, corner_radius=12)
        log_card.grid(row=3, column=0, sticky="nsew", padx=20, pady=(0, 10))
        log_card.columnconfigure(0, weight=1)
        log_card.rowconfigure(1, weight=1)

        log_hdr = ctk.CTkFrame(log_card, fg_color="transparent")
        log_hdr.grid(row=0, column=0, sticky="ew", padx=16, pady=(10, 4))
        log_hdr.columnconfigure(0, weight=1)
        ctk.CTkLabel(
            log_hdr,
            text="Live Burn Log",
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            text_color=TEXT_MUTED,
        ).grid(row=0, column=0, sticky="w")
        ctk.CTkButton(
            log_hdr,
            text="Clear Log",
            width=76,
            height=24,
            corner_radius=6,
            fg_color=BTN_SEC,
            hover_color=BTN_SEC_HOVER,
            text_color=TEXT_MUTED,
            font=ctk.CTkFont(family="Segoe UI", size=11),
            command=self._burn_clear_log,
        ).grid(row=0, column=1, sticky="e")

        self.txt_burn_log = ctk.CTkTextbox(
            log_card,
            fg_color=BG_INPUT,
            border_color=BORDER,
            border_width=1,
            text_color=TEXT_MAIN,
            font=ctk.CTkFont(family="Consolas", size=11),
        )
        self.txt_burn_log.grid(row=1, column=0, sticky="nsew", padx=16, pady=(0, 14))
        self._burn_append_log(f"Burn backend: {self._burn_tools_info.get('summary', 'Ready.')}")

        # Integrated progress & action footer card
        bfoot = ctk.CTkFrame(page, fg_color=BG_CARD, border_color=BORDER, border_width=1, corner_radius=12)
        bfoot.grid(row=4, column=0, sticky="ew", padx=20, pady=(0, 18))
        bfoot.columnconfigure(0, weight=1)

        brow = ctk.CTkFrame(bfoot, fg_color="transparent")
        brow.grid(row=0, column=0, sticky="ew", padx=16, pady=(14, 6))
        brow.columnconfigure(0, weight=1)

        self.burn_progress = ctk.CTkProgressBar(
            brow, height=12, corner_radius=6, fg_color=BG_INPUT, progress_color=ACCENT
        )
        self.burn_progress.set(0.0)
        self.burn_progress.grid(row=0, column=0, sticky="ew", padx=(0, 10))

        self.lbl_burn_pct = ctk.CTkLabel(
            brow,
            textvariable=self.var_burn_pct,
            width=46,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"),
            text_color=BADGE_FG,
            anchor="e",
        )
        self.lbl_burn_pct.grid(row=0, column=1, padx=(0, 12))

        self.btn_burn_cancel = ctk.CTkButton(
            brow,
            text="Cancel Burn",
            width=110,
            height=34,
            corner_radius=8,
            state="disabled",
            fg_color=BTN_DANGER,
            hover_color=BTN_DANGER_HOVER,
            text_color=TEXT_DANGER,
            font=ctk.CTkFont(family="Segoe UI", size=12),
            command=self._cancel_burn,
        )
        self.btn_burn_cancel.grid(row=0, column=2, padx=(0, 6))

        self.btn_burn_start = ctk.CTkButton(
            brow,
            text="Start Burn",
            width=140,
            height=34,
            corner_radius=8,
            fg_color=ACCENT,
            hover_color=ACCENT_HOVER,
            font=ctk.CTkFont(family="Segoe UI", size=13, weight="bold"),
            command=self._start_burn,
        )
        self.btn_burn_start.grid(row=0, column=3)

        self.lbl_burn_status = ctk.CTkLabel(
            bfoot,
            textvariable=self.var_burn_status,
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=BADGE_FG,
            anchor="w",
        )
        self.lbl_burn_status.grid(row=1, column=0, sticky="ew", padx=16, pady=(0, 12))

        self._on_burn_mode_change()
        return page

    def _burn_mode_key(self) -> str:
        return "audio_cd" if self.var_burn_mode.get() == BURN_MODE_CD_LABEL else "sacd_iso"

    def _on_burn_mode_change(self):
        if self._burn_mode_key() == "audio_cd":
            self.lbl_burn_src.configure(text="CUE / WAV / ISO:")
        else:
            self.lbl_burn_src.configure(text="ISO Image:")
        self._update_burn_capacity()

    def _burn_clear_log(self):
        self.txt_burn_log.delete("1.0", "end")

    def _burn_append_log(self, msg: str):
        self.txt_burn_log.insert("end", msg + "\n")
        self.txt_burn_log.see("end")

    def _burn_browse_source(self):
        if self._burn_mode_key() == "audio_cd":
            path = filedialog.askopenfilename(
                parent=self,
                title="Select Audio CD CUE Sheet, WAV, or SACD ISO",
                filetypes=[("CUE, WAV & SACD ISO", "*.cue *.wav *.iso"), ("All Files", "*.*")],
            )
            if not path:
                path = filedialog.askdirectory(parent=self, title="Or Select WAV Folder for Audio CD")
        else:
            path = filedialog.askopenfilename(
                parent=self,
                title="Select SACD-R ISO Image",
                filetypes=[("ISO Images", "*.iso"), ("All Files", "*.*")],
            )
        if path:
            self.var_burn_source.set(path)

    def _selected_burn_drive(self) -> Optional[OpticalDriveInfo]:
        sel = self.var_burn_drive.get()
        for d in self._burn_drives:
            if d.display_label == sel:
                return d
        return self._burn_drives[0] if self._burn_drives else None

    def _is_burn_iso_to_cd(self) -> bool:
        src = self.var_burn_source.get().strip().lower()
        return self._burn_mode_key() == "audio_cd" and src.endswith(".iso")

    def _update_burn_capacity(self):
        src = self.var_burn_source.get().strip()
        is_iso_cd = self._is_burn_iso_to_cd()
        if hasattr(self, "burn_iso_cd_row"):
            if is_iso_cd:
                self.burn_iso_cd_row.grid()
            else:
                self.burn_iso_cd_row.grid_remove()
        if not src:
            self.var_burn_capacity.set("Select a source file or folder to verify disc capacity.")
            self.lbl_burn_capacity.configure(text_color=TEXT_DIM)
            return
        if is_iso_cd:
            if not os.path.isfile(src):
                self.var_burn_capacity.set("SACD ISO file not found.")
                self.lbl_burn_capacity.configure(text_color=WARN_AMBER)
            else:
                sz_gb = os.path.getsize(src) / (1024 ** 3)
                self.var_burn_capacity.set(
                    f"SACD ISO ({sz_gb:.2f} GiB) — will auto-convert to Red Book Audio CD (16-bit / 44.1 kHz + CUE) before burning."
                )
                self.lbl_burn_capacity.configure(text_color=OK_GREEN)
            return
        ok, msg = check_media_capacity(src, self._burn_mode_key(), self._selected_burn_drive())
        self.var_burn_capacity.set(msg)
        self.lbl_burn_capacity.configure(text_color=OK_GREEN if ok else WARN_AMBER)

    def _refresh_burn_drives(self):
        if self.burning_disc:
            return
        self.btn_burn_refresh_drives.configure(state="disabled")
        self.opt_burn_drive.configure(values=["Scanning optical drives..."])
        self.var_burn_drive.set("Scanning optical drives...")

        def worker():
            drives = list_optical_drives()
            if self.winfo_exists():
                self.after(0, lambda d=drives: self._on_burn_drives_loaded(d))

        threading.Thread(target=worker, daemon=True).start()

    def _on_burn_drives_loaded(self, drives: List[OpticalDriveInfo]):
        self._burn_drives = drives
        self._burn_drives_loaded_once = True
        self.btn_burn_refresh_drives.configure(state="normal" if not self.burning_disc else "disabled")
        if not drives:
            self.opt_burn_drive.configure(values=["No optical drives detected"])
            self.var_burn_drive.set("No optical drives detected")
            self._burn_append_log("No physical optical drives detected.")
        else:
            labels = [d.display_label for d in drives]
            self.opt_burn_drive.configure(values=labels)
            self.var_burn_drive.set(labels[0])
            self._burn_append_log(f"Detected {len(drives)} optical drive(s): " + "; ".join(labels))
        self._update_burn_capacity()

    def _set_burn_busy(self, busy: bool):
        self.burning_disc = busy
        state_idle = "disabled" if busy else "normal"
        self.btn_burn_start.configure(state=state_idle, text="Burning..." if busy else "Start Burn")
        self.btn_burn_refresh_drives.configure(state=state_idle)
        self.btn_burn_browse_src.configure(state=state_idle)
        self.seg_burn_mode.configure(state=state_idle)
        self.btn_burn_cancel.configure(state="normal" if busy else "disabled")
        if not busy and hasattr(self, "nav_burn"):
            self.nav_burn.configure(text="  ◉   Burn Disc")

    def _cancel_burn(self):
        if self.burning_disc:
            self.burn_cancel.set()
            self.var_burn_status.set("Cancelling burn...")

    def _start_burn(self):
        if self.burning_disc:
            return
        src = self.var_burn_source.get().strip()
        mode = self._burn_mode_key()
        is_iso_cd = self._is_burn_iso_to_cd()
        drive = self._selected_burn_drive()

        if is_iso_cd:
            if not os.path.isfile(src):
                messagebox.showwarning("Source Not Found", f"SACD ISO not found:\n{src}", parent=self)
                return
            try:
                disc = inspect_sacd_iso(src)
                if not disc.areas:
                    raise ValueError("No playable audio areas found in SACD ISO.")
                area = next((a for a in disc.areas if not a.is_multichannel), disc.areas[0])
                durs = [float(getattr(t, "duration_sec", 0.0) or 0.0) for t in area.tracks]
                tot_d = sum(durs)
                if tot_d > 80.0 * 60.0:
                    if not messagebox.askyesno(
                        "CD-R Length Warning",
                        f"Selected area is {tot_d / 60.0:.1f} min long, which exceeds a standard 80-minute CD-R.\nContinue converting anyway?",
                        parent=self,
                    ):
                        return
                est_out, est_tmp = estimate_cd_export_bytes(tot_d, max(durs, default=0.0))
                dcheck = check_disk_space(tempfile.gettempdir(), est_out + est_tmp, 0)
                if not dcheck.ok:
                    if not messagebox.askyesno("Low Disk Space Warning", f"{dcheck.message}\n\nContinue anyway?", parent=self):
                        return
            except Exception as exc:
                messagebox.showerror("Invalid SACD ISO", str(exc), parent=self)
                return
        else:
            ok, msg = check_media_capacity(src, mode, drive)
            if not ok:
                messagebox.showwarning("Disc Capacity / Source Error", msg, parent=self)
                return

        drive_id = drive.id if drive else ""
        if not drive_id:
            if not messagebox.askyesno(
                "No Optical Drive Detected",
                "No optical drive was automatically detected.\nAttempt burning using the default system drive anyway?",
                parent=self,
            ):
                return

        self.burn_cancel.clear()
        self._set_burn_busy(True)
        self.burn_progress.set(0.0)
        self.var_burn_pct.set("0%")
        self.var_burn_status.set("Converting SACD ISO to Red Book CD..." if is_iso_cd else "Starting burn...")
        speed = self.var_burn_speed.get()
        finalize = bool(self.var_burn_finalize.get())
        verify = bool(self.var_burn_verify.get())
        eject = bool(self.var_burn_eject.get())
        cd_gain = CD_GAIN_GUI_MAP.get(self.var_burn_cd_gain.get(), 6.0)
        cd_dither = CD_DITHER_GUI_MAP.get(self.var_burn_cd_dither.get(), "tpdf")
        cd_cg = CD_CLIP_GUARD_GUI_MAP.get(self.var_burn_cd_clip_guard.get(), "auto_safe")

        def progress_cb(frac: float, text: str):
            clamped = max(0.0, min(1.0, float(frac)))
            pct = int(round(clamped * 100.0))
            if self.winfo_exists():
                self.after(
                    0,
                    lambda f=clamped, p=pct, t=text: (
                        self.burn_progress.set(f),
                        self.var_burn_pct.set(f"{p}%"),
                        self.var_burn_status.set(f"{p}% — {t}"),
                        self.nav_burn.configure(text=f"  ◉   Burn Disc ({p}%)") if self.burning_disc else None,
                    ),
                )

        def status_cb(text: str):
            if self.winfo_exists():
                self.after(0, lambda t=text: self.var_burn_status.set(t))

        def log_cb(text: str):
            if self.winfo_exists():
                self.after(0, lambda t=text: self._burn_append_log(t))

        def worker():
            try:
                if is_iso_cd:
                    log_cb(f"Auto-converting SACD ISO -> Red Book Audio CD (16-bit / 44.1 kHz, {cd_gain:+.0f} dB, dither={cd_dither})...")
                    with tempfile.TemporaryDirectory(prefix="sacd_burncd_") as tmp_cd:
                        conv_dur = 0.0
                        try:
                            d_info = inspect_sacd_iso(src)
                            if d_info.areas:
                                st_a = next((a for a in d_info.areas if not a.is_multichannel), d_info.areas[0])
                                conv_dur = sum(max(0.0, float(getattr(t, "duration_sec", 0.0) or 0.0)) for t in st_a.tracks)
                        except Exception:
                            conv_dur = 0.0
                        conv_tracker = ProgressTracker(audio_duration_sec=conv_dur)

                        def _on_conv_prog(s, tot, m):
                            fr, lbl = conv_tracker.update(s, tot, m)
                            clean = lbl.split(" — ", 1)[1] if " — " in lbl and lbl.split(" — ", 1)[0].endswith("%") else lbl
                            progress_cb(0.45 * fr, f"[Convert] {clean}")

                        exp = export_sacd_iso_to_redbook_cd(
                            iso_path=src,
                            output_dir=tmp_cd,
                            gain_db=cd_gain,
                            dither_mode=cd_dither,
                            clip_guard=cd_cg,
                            generate_cue=True,
                            progress_cb=_on_conv_prog,
                            cancel_event=self.burn_cancel,
                        )
                        cue_p = str(exp.get("cue_path") or tmp_cd)
                        ok_cd, cap_msg = check_media_capacity(cue_p, "audio_cd", drive)
                        log_cb(f"Conversion complete ({len(exp.get('wav_files', []))} track(s), {exp.get('effective_gain_db', 0.0):+.2f} dB): {cap_msg}")
                        if not ok_cd:
                            raise ValueError(cap_msg)
                        res = burn_audio_cd(
                            cue_p,
                            drive_id=drive_id,
                            speed=speed,
                            finalize=finalize,
                            verify=verify,
                            eject=eject,
                            progress_cb=lambda f, m: progress_cb(0.45 + 0.55 * float(f), m),
                            status_cb=status_cb,
                            log_cb=log_cb,
                            cancel_event=self.burn_cancel,
                        )
                elif mode == "audio_cd":
                    res = burn_audio_cd(
                        src,
                        drive_id=drive_id,
                        speed=speed,
                        finalize=finalize,
                        verify=verify,
                        eject=eject,
                        progress_cb=progress_cb,
                        status_cb=status_cb,
                        log_cb=log_cb,
                        cancel_event=self.burn_cancel,
                    )
                else:
                    res = burn_sacd_iso(
                        src,
                        drive_id=drive_id,
                        speed=speed,
                        finalize=finalize,
                        verify=verify,
                        eject=eject,
                        progress_cb=progress_cb,
                        status_cb=status_cb,
                        log_cb=log_cb,
                        cancel_event=self.burn_cancel,
                    )
                if self.winfo_exists():
                    self.after(0, lambda r=res: self._on_burn_done(r))
            except (BurnCancelledError, CdExportCancelledError) as exc:
                if self.winfo_exists():
                    self.after(0, lambda m=str(exc): self._on_burn_error(m, cancelled=True))
            except Exception as exc:
                if self.winfo_exists():
                    self.after(0, lambda m=str(exc): self._on_burn_error(m, cancelled=False))

        threading.Thread(target=worker, daemon=True).start()

    def _on_burn_done(self, res):
        self._set_burn_busy(False)
        self.var_burn_status.set(res.message)
        self._burn_append_log(res.message)
        if res.success:
            self.burn_progress.set(1.0)
            self.var_burn_pct.set("100%")
            messagebox.showinfo("Burn Complete", res.message, parent=self)
        else:
            messagebox.showerror("Burn Failed", res.message, parent=self)

    def _on_burn_error(self, err: str, cancelled: bool = False):
        self._set_burn_busy(False)
        self.var_burn_status.set(err)
        self._burn_append_log(err)
        if cancelled:
            self.var_burn_pct.set("0%")
            self.burn_progress.set(0.0)
        else:
            messagebox.showerror("Burn Error", err, parent=self)
