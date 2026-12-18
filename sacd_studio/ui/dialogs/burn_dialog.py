"""Cross-platform Burn Disc modal dialog for SACD-R (.iso) and Red Book Audio CD (.cue / WAV folder)."""

import os
import threading
import tkinter as tk
from tkinter import filedialog, messagebox
from typing import List, Optional

import customtkinter as ctk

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
    OK_GREEN,
    TEXT_DANGER,
    TEXT_DIM,
    TEXT_MAIN,
    TEXT_MUTED,
    WARN_AMBER,
)

MODE_ISO_LABEL = "SACD-R Image (.iso)"
MODE_CD_LABEL = "Red Book Audio CD (.cue / WAV)"


class BurnDiscDialog(ctk.CTkToplevel):
    """Modal dialog for burning SACD-R DVD images or Red Book Audio CDs."""

    def __init__(self, parent, initial_mode: str = "sacd_iso", initial_path: str = ""):
        super().__init__(parent)
        self.title("Burn Optical Disc — SACD-R & Red Book Audio CD")
        self.geometry("690x620")
        self.minsize(640, 560)
        self.configure(fg_color=BG_CARD)
        self.transient(parent)
        self.grab_set()

        self._drives: List[OpticalDriveInfo] = []
        self._burning = False
        self._cancel_event = threading.Event()
        self._tools_info = check_burn_tools()

        init_cd = (initial_mode or "sacd_iso").strip().lower() in ("audio_cd", "cd", "cd_redbook")
        self.var_mode = tk.StringVar(value=MODE_CD_LABEL if init_cd else MODE_ISO_LABEL)
        self.var_source = tk.StringVar(value=initial_path or "")
        self.var_drive = tk.StringVar(value="Scanning optical drives...")
        self.var_speed = tk.StringVar(value="Auto")
        self.var_finalize = tk.BooleanVar(value=True)
        self.var_verify = tk.BooleanVar(value=False)
        self.var_eject = tk.BooleanVar(value=True)
        self.var_capacity = tk.StringVar(value="Select a source file or folder to verify disc capacity.")
        self.var_status = tk.StringVar(value=f"Backend: {self._tools_info.get('summary', '')}")

        self._build_ui()
        self._update_capacity()
        self._refresh_drives()
        self.protocol("WM_DELETE_WINDOW", self._on_close)

    def _mode_key(self) -> str:
        return "audio_cd" if self.var_mode.get() == MODE_CD_LABEL else "sacd_iso"

    def _build_ui(self):
        self.columnconfigure(0, weight=1)
        self.rowconfigure(4, weight=1)

        # Header + mode toggle
        hdr = ctk.CTkFrame(self, fg_color="transparent")
        hdr.grid(row=0, column=0, sticky="ew", padx=20, pady=(16, 8))
        hdr.columnconfigure(0, weight=1)
        ctk.CTkLabel(
            hdr,
            text="Burn Optical Disc",
            font=ctk.CTkFont(family="Segoe UI", size=19, weight="bold"),
            text_color=TEXT_MAIN,
        ).grid(row=0, column=0, sticky="w")
        self.seg_mode = ctk.CTkSegmentedButton(
            hdr,
            values=[MODE_ISO_LABEL, MODE_CD_LABEL],
            variable=self.var_mode,
            command=lambda _v: self._on_mode_change(),
            height=30,
            corner_radius=8,
            fg_color=BG_INPUT,
            selected_color=ACCENT,
            selected_hover_color=ACCENT_HOVER,
            unselected_color=BG_INPUT,
            unselected_hover_color=BTN_SEC,
            font=ctk.CTkFont(family="Segoe UI", size=11, weight="bold"),
        )
        self.seg_mode.grid(row=1, column=0, sticky="ew", pady=(10, 0))
        attach_tooltip(
            hdr,
            "Choose SACD-R (.iso to DVD-R/DVD+R/DVD+R DL) or Red Book Audio CD (.cue sheet or folder of 16-bit / 44.1 kHz WAV files).",
        )

        # Source & capacity card
        src_card = ctk.CTkFrame(self, fg_color=BG_INPUT, corner_radius=10, border_width=1, border_color=BORDER)
        src_card.grid(row=1, column=0, sticky="ew", padx=20, pady=(6, 8))
        src_card.columnconfigure(1, weight=1)

        self.lbl_src = ctk.CTkLabel(
            src_card, text="ISO Image:", font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"), text_color=TEXT_MAIN
        )
        self.lbl_src.grid(row=0, column=0, padx=(12, 8), pady=(12, 6), sticky="w")
        self.ent_src = ctk.CTkEntry(
            src_card, textvariable=self.var_source, height=32, fg_color=BG_CARD, border_color=BORDER, text_color=TEXT_MAIN
        )
        self.ent_src.grid(row=0, column=1, padx=(0, 8), pady=(12, 6), sticky="ew")
        self.var_source.trace_add("write", lambda *_a: self._update_capacity())
        self.btn_browse_src = ctk.CTkButton(
            src_card,
            text="Browse...",
            width=90,
            height=32,
            corner_radius=7,
            fg_color=BTN_SEC,
            hover_color=BTN_SEC_HOVER,
            command=self._browse_source,
        )
        self.btn_browse_src.grid(row=0, column=2, padx=(0, 12), pady=(12, 6))

        self.lbl_capacity = ctk.CTkLabel(
            src_card,
            textvariable=self.var_capacity,
            font=ctk.CTkFont(family="Segoe UI", size=11),
            text_color=TEXT_MUTED,
            anchor="w",
        )
        self.lbl_capacity.grid(row=1, column=0, columnspan=3, padx=12, pady=(0, 10), sticky="ew")

        # Drive & options card
        opt_card = ctk.CTkFrame(self, fg_color=BG_INPUT, corner_radius=10, border_width=1, border_color=BORDER)
        opt_card.grid(row=2, column=0, sticky="ew", padx=20, pady=(0, 8))
        opt_card.columnconfigure(1, weight=1)

        ctk.CTkLabel(
            opt_card, text="Optical Drive:", font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"), text_color=TEXT_MAIN
        ).grid(row=0, column=0, padx=(12, 8), pady=(12, 8), sticky="w")
        self.opt_drive = ctk.CTkOptionMenu(
            opt_card,
            variable=self.var_drive,
            values=["Scanning optical drives..."],
            height=32,
            fg_color=BG_CARD,
            button_color=BTN_SEC,
            button_hover_color=BTN_SEC_HOVER,
            command=lambda _v: self._update_capacity(),
        )
        self.opt_drive.grid(row=0, column=1, padx=(0, 8), pady=(12, 8), sticky="ew")
        self.btn_refresh_drives = ctk.CTkButton(
            opt_card,
            text="Refresh Drives",
            width=110,
            height=32,
            corner_radius=7,
            fg_color=BTN_SEC,
            hover_color=BTN_SEC_HOVER,
            command=self._refresh_drives,
        )
        self.btn_refresh_drives.grid(row=0, column=2, padx=(0, 12), pady=(12, 8))

        opts_row = ctk.CTkFrame(opt_card, fg_color="transparent")
        opts_row.grid(row=1, column=0, columnspan=3, padx=12, pady=(0, 12), sticky="ew")

        ctk.CTkLabel(opts_row, text="Write Speed:", font=ctk.CTkFont(size=12), text_color=TEXT_MUTED).pack(side="left", padx=(0, 6))
        self.opt_speed = ctk.CTkOptionMenu(
            opts_row,
            variable=self.var_speed,
            values=list(BURN_SPEED_OPTIONS),
            width=84,
            height=28,
            fg_color=BG_CARD,
            button_color=BTN_SEC,
        )
        self.opt_speed.pack(side="left", padx=(0, 14))
        attach_tooltip(self.opt_speed, "Lower speeds (2x–4x) reduce read errors on older standalone SACD/CD players.")

        self.chk_finalize = ctk.CTkCheckBox(
            opts_row,
            text="Finalize Disc (DAO)",
            variable=self.var_finalize,
            font=ctk.CTkFont(size=12),
            text_color=TEXT_MAIN,
        )
        self.chk_finalize.pack(side="left", padx=(0, 14))
        attach_tooltip(self.chk_finalize, "Disc-At-Once finalization is required for standalone SACD-R and Audio CD hardware players.")

        self.chk_verify = ctk.CTkCheckBox(
            opts_row,
            text="Verify After Burn",
            variable=self.var_verify,
            font=ctk.CTkFont(size=12),
            text_color=TEXT_MAIN,
        )
        self.chk_verify.pack(side="left", padx=(0, 14))
        attach_tooltip(self.chk_verify, "Reads back the burned disc and checks SHA-256 integrity against the source image.")

        self.chk_eject = ctk.CTkCheckBox(
            opts_row,
            text="Eject When Done",
            variable=self.var_eject,
            font=ctk.CTkFont(size=12),
            text_color=TEXT_MAIN,
        )
        self.chk_eject.pack(side="left")
        attach_tooltip(self.chk_eject, "Automatically opens the optical drive tray once burning completes.")

        # Progress + status
        prog_box = ctk.CTkFrame(self, fg_color="transparent")
        prog_box.grid(row=3, column=0, sticky="ew", padx=20, pady=(2, 6))
        prog_box.columnconfigure(0, weight=1)
        self.progress_bar = ctk.CTkProgressBar(prog_box, height=10, progress_color=ACCENT, fg_color=BG_INPUT)
        self.progress_bar.grid(row=0, column=0, sticky="ew")
        self.progress_bar.set(0.0)
        self.lbl_status = ctk.CTkLabel(
            prog_box, textvariable=self.var_status, font=ctk.CTkFont(size=11), text_color=BADGE_FG, anchor="w"
        )
        self.lbl_status.grid(row=1, column=0, sticky="ew", pady=(4, 0))

        # Log output
        self.txt_log = ctk.CTkTextbox(
            self,
            fg_color=BG_INPUT,
            border_color=BORDER,
            border_width=1,
            text_color=TEXT_MAIN,
            font=ctk.CTkFont(family="Consolas", size=11),
        )
        self.txt_log.grid(row=4, column=0, sticky="nsew", padx=20, pady=(0, 10))
        self._append_log(f"Burn backend: {self._tools_info.get('summary', 'Ready.')}")

        # Footer buttons
        footer = ctk.CTkFrame(self, fg_color="transparent")
        footer.grid(row=5, column=0, sticky="ew", padx=20, pady=(0, 16))
        self.btn_close = ctk.CTkButton(
            footer,
            text="Close",
            width=96,
            height=34,
            corner_radius=8,
            fg_color=BTN_SEC,
            hover_color=BTN_SEC_HOVER,
            command=self._on_close,
        )
        self.btn_close.pack(side="right")

        self.btn_cancel = ctk.CTkButton(
            footer,
            text="Cancel Burn",
            width=116,
            height=34,
            corner_radius=8,
            fg_color=BTN_DANGER,
            hover_color=BTN_DANGER_HOVER,
            text_color=TEXT_DANGER,
            state="disabled",
            command=self._cancel_burn,
        )
        self.btn_cancel.pack(side="right", padx=(0, 8))

        self.btn_start = ctk.CTkButton(
            footer,
            text="Start Burn",
            width=136,
            height=34,
            corner_radius=8,
            fg_color=ACCENT,
            hover_color=ACCENT_HOVER,
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._start_burn,
        )
        self.btn_start.pack(side="right", padx=(0, 8))

        self._on_mode_change()

    def _on_mode_change(self):
        if self._mode_key() == "audio_cd":
            self.lbl_src.configure(text="CUE / WAV:")
        else:
            self.lbl_src.configure(text="ISO Image:")
        self._update_capacity()

    def _browse_source(self):
        if self._mode_key() == "audio_cd":
            path = filedialog.askopenfilename(
                parent=self,
                title="Select Audio CD CUE Sheet",
                filetypes=[("CUE Sheets & WAV", "*.cue *.wav"), ("All Files", "*.*")],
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
            self.var_source.set(path)

    def _selected_drive(self) -> Optional[OpticalDriveInfo]:
        sel = self.var_drive.get()
        for d in self._drives:
            if d.display_label == sel:
                return d
        return self._drives[0] if self._drives else None

    def _update_capacity(self):
        src = self.var_source.get().strip()
        if not src:
            self.var_capacity.set("Select a source file or folder to verify disc capacity.")
            self.lbl_capacity.configure(text_color=TEXT_DIM)
            return
        ok, msg = check_media_capacity(src, self._mode_key(), self._selected_drive())
        self.var_capacity.set(msg)
        self.lbl_capacity.configure(text_color=OK_GREEN if ok else WARN_AMBER)

    def _refresh_drives(self):
        self.btn_refresh_drives.configure(state="disabled")
        self.opt_drive.configure(values=["Scanning optical drives..."])
        self.var_drive.set("Scanning optical drives...")

        def worker():
            drives = list_optical_drives()
            if self.winfo_exists():
                self.after(0, lambda d=drives: self._on_drives_loaded(d))

        threading.Thread(target=worker, daemon=True).start()

    def _on_drives_loaded(self, drives: List[OpticalDriveInfo]):
        self._drives = drives
        self.btn_refresh_drives.configure(state="normal")
        if not drives:
            self.opt_drive.configure(values=["No optical drives detected"])
            self.var_drive.set("No optical drives detected")
            self._append_log("No physical optical drives detected.")
        else:
            labels = [d.display_label for d in drives]
            self.opt_drive.configure(values=labels)
            self.var_drive.set(labels[0])
            self._append_log(f"Detected {len(drives)} optical drive(s): " + "; ".join(labels))
        self._update_capacity()

    def _append_log(self, msg: str):
        self.txt_log.insert("end", msg + "\n")
        self.txt_log.see("end")

    def _set_busy(self, busy: bool):
        self._burning = busy
        state_idle = "disabled" if busy else "normal"
        self.btn_start.configure(state=state_idle)
        self.btn_refresh_drives.configure(state=state_idle)
        self.btn_browse_src.configure(state=state_idle)
        self.seg_mode.configure(state=state_idle)
        self.btn_cancel.configure(state="normal" if busy else "disabled")

    def _cancel_burn(self):
        self._cancel_event.set()
        self.var_status.set("Cancelling burn...")

    def _start_burn(self):
        src = self.var_source.get().strip()
        mode = self._mode_key()
        ok, msg = check_media_capacity(src, mode, self._selected_drive())
        if not ok:
            messagebox.showwarning("Disc Capacity / Source Error", msg, parent=self)
            return
        drive = self._selected_drive()
        drive_id = drive.id if drive else ""
        if not drive_id:
            if not messagebox.askyesno(
                "No Optical Drive Detected",
                "No optical drive was automatically detected.\nAttempt burning using the default system drive anyway?",
                parent=self,
            ):
                return

        self._cancel_event.clear()
        self._set_busy(True)
        self.progress_bar.set(0.0)
        self.var_status.set("Starting burn...")
        speed = self.var_speed.get()
        finalize = bool(self.var_finalize.get())
        verify = bool(self.var_verify.get())
        eject = bool(self.var_eject.get())

        def progress_cb(frac: float, text: str):
            if self.winfo_exists():
                self.after(0, lambda f=frac, t=text: (self.progress_bar.set(max(0.0, min(1.0, f))), self.var_status.set(t)))

        def status_cb(text: str):
            if self.winfo_exists():
                self.after(0, lambda t=text: self.var_status.set(t))

        def log_cb(text: str):
            if self.winfo_exists():
                self.after(0, lambda t=text: self._append_log(t))

        def worker():
            try:
                if mode == "audio_cd":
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
                        cancel_event=self._cancel_event,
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
                        cancel_event=self._cancel_event,
                    )
                if self.winfo_exists():
                    self.after(0, lambda r=res: self._on_burn_done(r))
            except BurnCancelledError as exc:
                if self.winfo_exists():
                    self.after(0, lambda m=str(exc): self._on_burn_error(m, cancelled=True))
            except Exception as exc:
                if self.winfo_exists():
                    self.after(0, lambda m=str(exc): self._on_burn_error(m, cancelled=False))

        threading.Thread(target=worker, daemon=True).start()

    def _on_burn_done(self, res):
        self._set_busy(False)
        self.var_status.set(res.message)
        self._append_log(res.message)
        if res.success:
            self.progress_bar.set(1.0)
            messagebox.showinfo("Burn Complete", res.message, parent=self)
        else:
            messagebox.showerror("Burn Failed", res.message, parent=self)

    def _on_burn_error(self, err: str, cancelled: bool = False):
        self._set_busy(False)
        self.var_status.set(err)
        self._append_log(err)
        if not cancelled:
            messagebox.showerror("Burn Error", err, parent=self)

    def _on_close(self):
        if self._burning:
            if not messagebox.askyesno("Burn In Progress", "A disc burn is currently running. Cancel and close?", parent=self):
                return
            self._cancel_event.set()
        self.destroy()
