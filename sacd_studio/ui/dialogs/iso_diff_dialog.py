"""ISO-to-ISO Bit-Exact Diff & Canonical DSD Verification Dialog."""

import os
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Optional

import customtkinter as ctk

from sacd_studio.core.iso_diff import IsoDiffReport, compare_sacd_isos, format_iso_diff_report
from sacd_studio.core.progress import ProgressTracker
from sacd_studio.ui.theme import (
    ACCENT,
    ACCENT_HOVER,
    BADGE_FG,
    BG_APP,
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
    TEXT_DIM,
    TEXT_MAIN,
    TEXT_MUTED,
)


class IsoDiffDialog(ctk.CTkToplevel):
    """Compare two SACD ISOs using canonical DSD SHA-256 hashes and highlight metadata/layout diffs."""

    def __init__(self, parent, iso_a: str = "", iso_b: str = ""):
        super().__init__(parent)
        self.title("Compare SACD ISOs — Bit-Exact Diff Tool")
        self.geometry("920x660")
        self.minsize(780, 560)
        self.configure(fg_color=BG_APP)
        self.transient(parent)

        self.var_iso_a = tk.StringVar(value=iso_a)
        self.var_iso_b = tk.StringVar(value=iso_b)
        self.var_fp = tk.BooleanVar(value=True)
        self.var_status = tk.StringVar(value="Select two SACD .iso files to verify lossless audio equality.")
        self.var_verdict = tk.StringVar(value="READY")
        self._cancel = threading.Event()
        self._running = False
        self._report: Optional[IsoDiffReport] = None

        root = ctk.CTkFrame(self, fg_color="transparent")
        root.pack(fill="both", expand=True, padx=16, pady=16)
        root.columnconfigure(0, weight=1)
        root.rowconfigure(2, weight=1)
        self._hook_dnd()

        # File pickers card
        top = ctk.CTkFrame(root, fg_color=BG_CARD, border_color=BORDER, border_width=1, corner_radius=12)
        top.grid(row=0, column=0, sticky="ew", pady=(0, 10))
        top.columnconfigure(1, weight=1)

        ctk.CTkLabel(top, text="ISO A", width=56, anchor="w", text_color=TEXT_MUTED, font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold")).grid(row=0, column=0, padx=(14, 6), pady=(12, 4), sticky="w")
        ctk.CTkEntry(top, textvariable=self.var_iso_a, height=30, corner_radius=8, fg_color=BG_INPUT, border_color=BORDER, text_color=TEXT_MAIN).grid(row=0, column=1, sticky="ew", pady=(12, 4), padx=(0, 8))
        ctk.CTkButton(top, text="Browse", width=78, height=30, corner_radius=8, fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, command=lambda: self._browse(self.var_iso_a)).grid(row=0, column=2, padx=(0, 14), pady=(12, 4))

        ctk.CTkLabel(top, text="ISO B", width=56, anchor="w", text_color=TEXT_MUTED, font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold")).grid(row=1, column=0, padx=(14, 6), pady=(4, 10), sticky="w")
        ctk.CTkEntry(top, textvariable=self.var_iso_b, height=30, corner_radius=8, fg_color=BG_INPUT, border_color=BORDER, text_color=TEXT_MAIN).grid(row=1, column=1, sticky="ew", pady=(4, 10), padx=(0, 8))
        ctk.CTkButton(top, text="Browse", width=78, height=30, corner_radius=8, fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, command=lambda: self._browse(self.var_iso_b)).grid(row=1, column=2, padx=(0, 14), pady=(4, 10))

        # Action bar
        bar = ctk.CTkFrame(root, fg_color=BG_CARD, border_color=BORDER, border_width=1, corner_radius=12)
        bar.grid(row=1, column=0, sticky="ew", pady=(0, 10))
        bar.columnconfigure(1, weight=1)

        ctk.CTkCheckBox(
            bar, text="Full Canonical DSD SHA-256 (proves lossless DST/DSD equality)",
            variable=self.var_fp, fg_color=ACCENT, hover_color=ACCENT_HOVER,
            font=ctk.CTkFont(family="Segoe UI", size=12), text_color=TEXT_MUTED,
        ).grid(row=0, column=0, padx=14, pady=10, sticky="w")

        self.lbl_verdict = ctk.CTkLabel(
            bar, textvariable=self.var_verdict,
            font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"), text_color=BADGE_FG,
        )
        self.lbl_verdict.grid(row=0, column=1, padx=8, sticky="e")

        btns = ctk.CTkFrame(bar, fg_color="transparent")
        btns.grid(row=0, column=2, padx=14, pady=8, sticky="e")
        self.btn_export = ctk.CTkButton(btns, text="Export Report...", width=110, height=30, corner_radius=8, state="disabled", fg_color=BTN_SEC, hover_color=BTN_SEC_HOVER, command=self._export_report)
        self.btn_export.pack(side="left", padx=(0, 6))
        self.btn_cancel = ctk.CTkButton(btns, text="Cancel", width=70, height=30, corner_radius=8, state="disabled", fg_color=BTN_DANGER, hover_color=BTN_DANGER_HOVER, text_color=TEXT_DANGER, command=self._cancel.set)
        self.btn_cancel.pack(side="left", padx=(0, 6))
        self.btn_run = ctk.CTkButton(btns, text="Compare ISOs", width=118, height=30, corner_radius=8, fg_color=ACCENT, hover_color=ACCENT_HOVER, font=ctk.CTkFont(family="Segoe UI", size=12, weight="bold"), command=self._start_compare)
        self.btn_run.pack(side="left")

        # Results card: summary diffs + per-track table
        res_card = ctk.CTkFrame(root, fg_color=BG_CARD, border_color=BORDER, border_width=1, corner_radius=12)
        res_card.grid(row=2, column=0, sticky="nsew", pady=(0, 10))
        res_card.columnconfigure(0, weight=1)
        res_card.rowconfigure(0, weight=1)
        res_card.rowconfigure(1, weight=2)

        self.txt_diffs = ctk.CTkTextbox(res_card, height=120, corner_radius=8, fg_color=BG_TABLE, border_width=1, border_color=BORDER, text_color=TEXT_MAIN, font=ctk.CTkFont(family="Consolas", size=11))
        self.txt_diffs.grid(row=0, column=0, sticky="nsew", padx=14, pady=(12, 8))
        self.txt_diffs.insert("1.0", "Layout & metadata differences will appear here.")
        self.txt_diffs.configure(state="disabled")

        twrap = ctk.CTkFrame(res_card, fg_color=BG_TABLE, corner_radius=8, border_width=1, border_color=BORDER)
        twrap.grid(row=1, column=0, sticky="nsew", padx=14, pady=(0, 12))
        twrap.columnconfigure(0, weight=1)
        twrap.rowconfigure(0, weight=1)

        cols = ("area", "num", "title", "codec", "sha_a", "sha_b", "result")
        self.tree = ttk.Treeview(twrap, columns=cols, show="headings", style="Studio.Treeview")
        for cid, heading, w, anc, st in [
            ("area", "Area", 96, "center", False),
            ("num", "#", 36, "center", False),
            ("title", "Track Title", 200, "w", True),
            ("codec", "Codec", 80, "center", False),
            ("sha_a", "SHA-256 A", 118, "center", False),
            ("sha_b", "SHA-256 B", 118, "center", False),
            ("result", "Status", 120, "center", False),
        ]:
            self.tree.heading(cid, text=heading)
            self.tree.column(cid, width=w, anchor=anc, stretch=st)
        self.tree.tag_configure("odd", background=BG_TABLE)
        self.tree.tag_configure("even", background=BG_TABLE_ALT)
        vsb = ttk.Scrollbar(twrap, orient="vertical", command=self.tree.yview, style="Studio.Vertical.TScrollbar")
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew", padx=(2, 0), pady=2)
        vsb.grid(row=0, column=1, sticky="ns", pady=2, padx=(0, 2))

        # Progress footer
        foot = ctk.CTkFrame(root, fg_color="transparent")
        foot.grid(row=3, column=0, sticky="ew")
        foot.columnconfigure(0, weight=1)
        self.prog = ctk.CTkProgressBar(foot, height=10, corner_radius=5, fg_color=BG_INPUT, progress_color=ACCENT)
        self.prog.set(0)
        self.prog.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        ctk.CTkLabel(foot, textvariable=self.var_status, font=ctk.CTkFont(family="Segoe UI", size=11), text_color=TEXT_DIM, anchor="w").grid(row=1, column=0, sticky="ew")

    def _browse(self, target_var: tk.StringVar):
        p = filedialog.askopenfilename(title="Select SACD ISO", filetypes=[("SACD ISO (*.iso)", "*.iso"), ("All Files", "*.*")], parent=self)
        if p:
            target_var.set(p)

    def _start_compare(self):
        if self._running:
            return
        pa = self.var_iso_a.get().strip()
        pb = self.var_iso_b.get().strip()
        if not pa or not os.path.isfile(pa) or not pb or not os.path.isfile(pb):
            messagebox.showerror("Missing ISO", "Please select two valid SACD .iso files.", parent=self)
            return

        self._running = True
        self._cancel.clear()
        self._report = None
        self.btn_run.configure(state="disabled")
        self.btn_cancel.configure(state="normal")
        self.btn_export.configure(state="disabled")
        self.var_verdict.set("COMPARING...")
        self.lbl_verdict.configure(text_color=BADGE_FG)
        self.prog.set(0)
        total_bytes = os.path.getsize(pa) + os.path.getsize(pb)
        tracker = ProgressTracker(total_bytes=total_bytes)

        def on_prog(step, total, msg):
            frac, label = tracker.update(step, total, msg)
            self.after(0, lambda f=frac, m=label: (self.prog.set(f), self.var_status.set(m)))

        def worker():
            try:
                rep = compare_sacd_isos(
                    pa, pb,
                    progress_cb=on_prog,
                    cancel_event=self._cancel,
                    compute_fingerprints=bool(self.var_fp.get()),
                )
                self.after(0, lambda r=rep: self._on_done(r, None))
            except Exception as exc:
                self.after(0, lambda e=exc: self._on_done(None, e))

        threading.Thread(target=worker, daemon=True).start()

    def _on_done(self, rep: Optional[IsoDiffReport], error: Optional[Exception]):
        if not self.winfo_exists():
            return
        self._running = False
        self.btn_run.configure(state="normal")
        self.btn_cancel.configure(state="disabled")
        if error or rep is None:
            self.var_verdict.set("ERROR")
            self.lbl_verdict.configure(text_color=TEXT_DANGER)
            self.var_status.set(f"Error: {error}")
            return

        self._report = rep
        self.btn_export.configure(state="normal")
        self.prog.set(1.0)
        if rep.audio_identical:
            self.var_verdict.set(f"✓ BIT-EXACT MATCH ({rep.tracks_matched}/{rep.tracks_compared})")
            self.lbl_verdict.configure(text_color="#4ADE80")
        else:
            self.var_verdict.set(f"✗ DIFFERENCES ({rep.tracks_matched}/{rep.tracks_compared} match)")
            self.lbl_verdict.configure(text_color=TEXT_DANGER)

        self.txt_diffs.configure(state="normal")
        self.txt_diffs.delete("1.0", "end")
        lines = []
        if rep.layout_diffs:
            lines.append("Layout / Encoding Differences:")
            lines.extend(f"  • {d}" for d in rep.layout_diffs)
        else:
            lines.append("Layout: Identical")
        lines.append("")
        if rep.metadata_diffs:
            lines.append("Disc Metadata Differences:")
            lines.extend(f"  • {d}" for d in rep.metadata_diffs)
        else:
            lines.append("Disc Metadata: Identical")
        self.txt_diffs.insert("1.0", "\n".join(lines))
        self.txt_diffs.configure(state="disabled")

        for iid in self.tree.get_children():
            self.tree.delete(iid)
        for idx, td in enumerate(rep.track_diffs):
            st_lbl = "✓ MATCH" if td.audio_match else "✗ DIFF"
            if td.meta_diffs:
                st_lbl += f" ({len(td.meta_diffs)} meta)"
            tag = "even" if idx % 2 else "odd"
            self.tree.insert(
                "", "end", tags=(tag,),
                values=(
                    td.area_name,
                    td.index,
                    td.title_a,
                    f"{td.codec_a}→{td.codec_b}",
                    (td.sha_a[:10] + "…") if td.sha_a else "-",
                    (td.sha_b[:10] + "…") if td.sha_b else "-",
                    st_lbl,
                ),
            )
        self.var_status.set(f"100% — Compared {rep.tracks_compared} track(s): {'bit-exact lossless match' if rep.audio_identical else 'differences found'}.")

    def _export_report(self):
        if not self._report:
            return
        stem = os.path.splitext(os.path.basename(self._report.iso_a))[0]
        out = filedialog.asksaveasfilename(
            title="Save ISO Diff Report",
            initialdir=os.path.dirname(self._report.iso_a),
            initialfile=f"{stem}_diff.txt",
            defaultextension=".txt",
            filetypes=[("Text Report (*.txt)", "*.txt"), ("All Files", "*.*")],
            parent=self,
        )
        if not out:
            return
        with open(out, "w", encoding="utf-8") as f:
            f.write(format_iso_diff_report(self._report))
        self.var_status.set(f"Exported diff report: {os.path.basename(out)}")

    def _hook_dnd(self):
        try:
            import windnd
        except ImportError:
            return

        def _on_drop(raw_files):
            isos = []
            for item in raw_files:
                p = item.decode("mbcs", errors="replace") if isinstance(item, bytes) else str(item)
                if os.path.isfile(p) and p.lower().endswith(".iso"):
                    isos.append(p)
            if not isos:
                return
            if len(isos) >= 2:
                self.var_iso_a.set(isos[0])
                self.var_iso_b.set(isos[1])
            elif not self.var_iso_a.get().strip():
                self.var_iso_a.set(isos[0])
            else:
                self.var_iso_b.set(isos[0])

        try:
            windnd.hook_dropfiles(self, func=_on_drop)
        except Exception:
            pass
