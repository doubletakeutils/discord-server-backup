"""Tk front-end for dbk.

The UI owns no engine logic: it builds CLI-equivalent option namespaces
(:mod:`dbk.jobs`), starts a :class:`~dbk.jobs.JobRunner` on a worker thread, and
renders progress events plus log records that arrive through a queue.

Everything here runs on the Tk thread except:
  * ``JobRunner`` (one worker thread, own event loop),
  * the log handler, which only pushes into the queue,
  * the confirm bridge, which blocks the worker until the operator answers.
"""

from __future__ import annotations

import logging
import os
import queue
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any, Dict, List, Optional
from tkinter import filedialog, messagebox, ttk
from tkinter import font as tkfont
import tkinter as tk
from tkinter.scrolledtext import ScrolledText

from . import __version__, appdata, jobs, theme
from .backup_core import DEFAULT_INCLUDE
from .backupdir import BackupDir, BackupReadError
from .config import ConfigError, resolve_guild_id, resolve_token
from .jobs import JobRunner
from .util import get_logger, human_bytes

PAD = 10
LOG_LIMIT = 4000


class QueueLogHandler(logging.Handler):
    """Forward log records to the Tk thread without touching widgets here."""

    def __init__(self, sink: "queue.Queue[Any]") -> None:
        super().__init__()
        self.queue = sink
        self.setFormatter(logging.Formatter("%(asctime)s  %(message)s", datefmt="%H:%M:%S"))

    def emit(self, record: logging.LogRecord) -> None:  # noqa: D102 - logging API
        try:
            self.queue.put(("log", record.levelno, self.format(record)))
        except Exception:  # pragma: no cover - never let logging kill a job
            pass


class App(tk.Tk):
    """Main window."""

    def __init__(self, prefs: Optional[appdata.Prefs] = None) -> None:
        super().__init__()
        self.prefs = prefs or appdata.load_prefs()
        self.queue: "queue.Queue[Any]" = queue.Queue()
        self.job = JobRunner(self.queue.put)
        self._backups: List[dict] = []
        self._backup_labels: Dict[str, dict] = {}
        self._log_lines = 0
        self._log_handler: Optional[QueueLogHandler] = None
        self.theme_key = theme.key_of(self.prefs.options.get("theme"))
        self._pill_text = "Ready"
        self._pill_state = "idle"
        self._theming = False
        self._scroll_canvases: List[tk.Canvas] = []
        self._scroll_bars: List[ttk.Scrollbar] = []
        self._pump_id: Optional[str] = None
        self._tick_id: Optional[str] = None
        self._refresh_id: Optional[str] = None

        self.title(appdata.APP_TITLE)
        self.geometry("1100x820")
        self.minsize(900, 620)
        self._create_vars()
        self._build_style()
        self._build_layout()
        self._size_window()
        self._apply_theme(self.theme_key)
        self.bind_all("<MouseWheel>", self._on_wheel)
        self._attach_log_handler()
        self._bind_prefs()
        self._set_running(False)
        self._status("Ready", "idle")
        self._pump_id = self.after(120, self._pump)
        self._tick_id = self.after(1000, self._tick)
        self.protocol("WM_DELETE_WINDOW", self._on_close)
        self._refresh_id = self.after(60, self._refresh_backups)

    # ------------------------------------------------------------------ #
    # construction
    # ------------------------------------------------------------------ #
    def _build_style(self) -> None:
        # clam only: the native Windows themes ignore background colours, which
        # would make the palette switcher a no-op.
        self.style = ttk.Style(self)
        try:
            self.style.theme_use("clam")
        except tk.TclError:  # pragma: no cover - clam ships with Tk
            pass

        for name in ("TkDefaultFont", "TkTextFont", "TkMenuFont", "TkHeadingFont"):
            try:
                tkfont.nametofont(name).configure(family="Segoe UI", size=9)
            except tk.TclError:
                pass

        self.style.configure("Card.TLabelframe", padding=(PAD, 8))
        self.style.configure("Card.TLabelframe.Label", font=("Segoe UI", 9, "bold"))
        self.style.configure("Accent.TButton", font=("Segoe UI", 9, "bold"), padding=(14, 7))
        self.style.configure("TButton", padding=(10, 5))
        self.style.configure("Treeview", rowheight=22)
        self.style.configure("Status.TLabel", padding=(8, 3))

    def _build_layout(self) -> None:
        self.rowconfigure(1, weight=3)
        self.rowconfigure(2, weight=1)
        self.columnconfigure(0, weight=1)

        self._build_header()

        self.notebook = ttk.Notebook(self)
        self.notebook.grid(row=1, column=0, sticky="nsew", padx=PAD, pady=(0, 6))
        self.tab_backup = ttk.Frame(self.notebook, padding=PAD)
        self.tab_restore = ttk.Frame(self.notebook, padding=PAD)
        self.tab_backups = ttk.Frame(self.notebook, padding=PAD)
        self.tab_settings = ttk.Frame(self.notebook, padding=PAD)
        self.tab_compare = ttk.Frame(self.notebook, padding=PAD)
        self.tab_wipe = ttk.Frame(self.notebook, padding=PAD)
        self.tab_verify = ttk.Frame(self.notebook, padding=PAD)
        self.notebook.add(self.tab_backup, text="  1. Back up  ")
        self.notebook.add(self.tab_restore, text="  2. Restore  ")
        self.notebook.add(self.tab_backups, text="  Saved backups  ")
        self.notebook.add(self.tab_compare, text="  Compare  ")
        self.notebook.add(self.tab_wipe, text="  Wipe  ")
        self.notebook.add(self.tab_verify, text="  Verify  ")
        self.notebook.add(self.tab_settings, text="  Settings  ")
        for frame in (self.tab_backup, self.tab_restore, self.tab_backups, self.tab_compare,
                      self.tab_wipe, self.tab_verify, self.tab_settings):
            frame.columnconfigure(0, weight=1)

        self._build_backup_tab()
        self._build_restore_tab()
        self._build_backups_tab()
        self._build_compare_tab()
        self._build_wipe_tab()
        self._build_verify_tab()
        self._build_settings_tab()
        self._build_log()
        self._build_statusbar()

    # -- scrolling form tabs --------------------------------------------- #
    def _size_window(self) -> None:
        """Use the screen, not a fixed guess: form tabs need the height on 125% displays."""
        try:
            screen_w, screen_h = self.winfo_screenwidth(), self.winfo_screenheight()
        except tk.TclError:  # pragma: no cover
            return
        width = max(900, min(1180, int(screen_w * 0.74)))
        height = max(620, min(960, int(screen_h * 0.88)))
        x = max(0, (screen_w - width) // 2)
        y = max(0, (screen_h - height) // 3)
        self.geometry(f"{width}x{height}+{x}+{y}")

    def _scrolled_tab(self, tab: ttk.Frame) -> ttk.Frame:
        """Split a form tab into a scrolling card area (returned) and a fixed footer.

        The footer keeps the Start buttons and the progress bar on screen at any
        DPI or window size; only the option cards scroll.
        """
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(0, weight=1)

        canvas = tk.Canvas(tab, highlightthickness=0, borderwidth=0, height=390, yscrollincrement=24)
        canvas.grid(row=0, column=0, sticky="nsew")
        bar = ttk.Scrollbar(tab, orient="vertical", command=canvas.yview)
        bar.grid(row=0, column=1, sticky="ns")
        canvas.configure(yscrollcommand=bar.set)

        body = ttk.Frame(canvas)
        window = canvas.create_window((0, 0), window=body, anchor="nw")
        body.columnconfigure(0, weight=1)

        def resize(_event: Any = None) -> None:
            canvas.configure(scrollregion=canvas.bbox("all"))
            canvas.itemconfigure(window, width=canvas.winfo_width())

        body.bind("<Configure>", resize)
        canvas.bind("<Configure>", resize)

        self._scroll_canvases.append(canvas)
        self._scroll_bars.append(bar)
        return body

    def _on_wheel(self, event: Any) -> Optional[str]:
        """Scroll whichever form tab the pointer is over, and nothing else."""
        try:
            widget: Any = self.winfo_containing(event.x_root, event.y_root)
        except (tk.TclError, KeyError):  # pragma: no cover - pointer outside
            return None
        while widget is not None:
            if widget in self._scroll_canvases:
                widget.yview_scroll(-1 * int(event.delta / 120), "units")
                return "break"
            widget = getattr(widget, "master", None)
        return None

    def _build_header(self) -> None:
        header = ttk.Frame(self, padding=(PAD, PAD, PAD, 6))
        header.grid(row=0, column=0, sticky="ew")
        header.columnconfigure(1, weight=1)

        title = ttk.Frame(header)
        title.grid(row=0, column=0, sticky="w")
        ttk.Label(title, text=appdata.APP_NAME, font=("Segoe UI", 14, "bold")).grid(row=0, column=0, sticky="w")
        ttk.Label(
            title, text=f"- {appdata.APP_BYLINE}", style="Hint.TLabel", font=("Segoe UI", 9, "italic")
        ).grid(row=0, column=1, sticky="s", padx=(8, 0), pady=(0, 3))
        ttk.Label(
            header,
            text="Back up a server you own, rebuild it anywhere. Nothing leaves this PC unless you restore it.",
            style="Hint.TLabel",
            wraplength=560,
            justify="left",
        ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(2, 0))

        right = ttk.Frame(header)
        right.grid(row=0, column=2, rowspan=2, sticky="e")

        # palette slider, left of the status pill
        looks = ttk.Frame(right)
        looks.grid(row=0, column=0, padx=(0, 12))
        self.theme_label = tk.Label(
            looks, text=theme.label_of(self.theme_key), padx=8, pady=2, font=("Segoe UI", 8, "bold"), bd=0
        )
        self.theme_label.grid(row=0, column=0, sticky="e")
        self.theme_scale = tk.Scale(
            looks,
            from_=0,
            to=len(theme.ORDER) - 1,
            orient="horizontal",
            showvalue=0,
            resolution=1,
            length=128,
            sliderlength=16,
            width=8,
            bd=0,
            relief="flat",
            highlightthickness=0,
            takefocus=0,
            cursor="hand2",
            command=self._on_theme_slider,
        )
        self.theme_scale.grid(row=0, column=1, padx=(4, 0))
        try:
            self.theme_scale.set(theme.ORDER.index(self.theme_key))
        except ValueError:  # pragma: no cover - key_of guarantees membership
            self.theme_scale.set(0)

        self.pill = tk.Label(right, text="Ready", padx=10, pady=3, font=("Segoe UI", 9, "bold"))
        self.pill.grid(row=0, column=1, padx=(0, 8))
        ttk.Button(right, text="Open viewer", command=self._open_viewer).grid(row=0, column=2, padx=2)
        ttk.Button(right, text="Setup guide", command=self._show_help).grid(row=0, column=3, padx=2)

    # -- backup tab ------------------------------------------------------ #
    def _build_backup_tab(self) -> None:
        tab = self.tab_backup
        body = self._scrolled_tab(tab)
        footer = ttk.Frame(tab)
        footer.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(PAD, 0))
        footer.columnconfigure(0, weight=1)

        # Consent warning banner
        consent_banner = ttk.LabelFrame(body, text="Before you start", style="Card.TLabelframe")
        consent_banner.grid(row=0, column=0, sticky="ew", pady=(0, PAD))
        consent_banner.columnconfigure(0, weight=1)
        ttk.Label(
            consent_banner,
            text=(
                "Only back up servers you own where ALL members have consented to having their "
                "messages and data downloaded. Mass downloading user content may violate Discord's "
                "Terms of Service and privacy laws. See DISCLAIMER.md."
            ),
            style="Hint.TLabel",
            wraplength=800,
            justify="left",
            foreground="#b45309",
        ).grid(row=0, column=0, sticky="w", padx=(4, 4), pady=(4, 4))
        ttk.Checkbutton(
            consent_banner,
            text="I own this server and all members have consented (saved — only needed once)",
            variable=self.var_consent,
        ).grid(row=1, column=0, sticky="w", padx=(4, 0), pady=(0, 4))

        source = ttk.LabelFrame(body, text="Server to back up", style="Card.TLabelframe")
        source.grid(row=1, column=0, sticky="ew", pady=(0, PAD))
        source.columnconfigure(1, weight=1)
        ttk.Label(source, text="Server ID").grid(row=0, column=0, sticky="w", padx=(0, 8))
        ttk.Entry(source, textvariable=self.var_source, width=26).grid(row=0, column=1, sticky="w")
        ttk.Label(
            source,
            text="Discord → Settings → Advanced → Developer Mode on, then right-click the server → Copy Server ID.",
            style="Hint.TLabel",
            wraplength=620,
            justify="left",
        ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(6, 0))

        target = ttk.LabelFrame(body, text="Save the backup to", style="Card.TLabelframe")
        target.grid(row=2, column=0, sticky="ew", pady=(0, PAD))
        target.columnconfigure(0, weight=1)
        ttk.Entry(target, textvariable=self.var_backups).grid(row=0, column=0, sticky="ew")
        ttk.Button(target, text="Browse…", command=self._browse_backups_root).grid(row=0, column=1, padx=(6, 0))
        ttk.Label(
            target,
            text="Each run creates its own dated folder inside this one. Re-running resumes an interrupted backup.",
            style="Hint.TLabel",
        ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(6, 0))

        options = ttk.LabelFrame(body, text="What to download", style="Card.TLabelframe")
        options.grid(row=3, column=0, sticky="ew", pady=(0, PAD))
        for column in (1, 3):
            options.columnconfigure(column, weight=1)

        ttk.Checkbutton(
            options, text="Attachments, emojis and stickers (media files)", variable=self.var_media
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=2)
        ttk.Checkbutton(options, text="Member list", variable=self.var_members).grid(
            row=1, column=0, sticky="w", pady=2
        )
        ttk.Checkbutton(
            options, text="Who reacted (slower: one request per reaction)", variable=self.var_reaction_users
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=2)

        ttk.Label(options, text="Max messages per channel").grid(row=0, column=2, sticky="e", padx=(20, 6))
        ttk.Spinbox(options, from_=0, to=1_000_000, increment=500, width=9, textvariable=self.var_max_messages).grid(
            row=0, column=3, sticky="w"
        )
        ttk.Label(options, text="0 = everything", style="Hint.TLabel").grid(row=0, column=4, sticky="w", padx=(6, 0))

        ttk.Label(options, text="Parallel downloads").grid(row=1, column=2, sticky="e", padx=(20, 6))
        ttk.Spinbox(options, from_=1, to=10, width=9, textvariable=self.var_concurrency).grid(
            row=1, column=3, sticky="w"
        )
        ttk.Label(options, text="3–5 is safe", style="Hint.TLabel").grid(row=1, column=4, sticky="w", padx=(6, 0))

        ttk.Checkbutton(options, text="Verbose logging (troubleshooting)", variable=self.var_verbose).grid(
            row=3, column=0, columnspan=2, sticky="w", pady=(6, 0)
        )

        # Encryption options
        encryption = ttk.LabelFrame(body, text="Encryption (optional)", style="Card.TLabelframe")
        encryption.grid(row=4, column=0, sticky="ew", pady=(0, PAD))
        encryption.columnconfigure(1, weight=1)
        ttk.Checkbutton(
            encryption, text="Encrypt backup with AES-256 after download", variable=self.var_encrypt_backup
        ).grid(row=0, column=0, columnspan=2, sticky="w", pady=2)
        ttk.Label(encryption, text="Passphrase").grid(row=1, column=0, sticky="w", padx=(0, 8), pady=(4, 0))
        ttk.Entry(encryption, textvariable=self.var_encrypt_passphrase, show="•", width=30).grid(
            row=1, column=1, sticky="w", pady=(4, 0)
        )
        ttk.Label(
            encryption,
            text="Minimum 8 characters. You will need this passphrase to read the backup later. "
                 "Use encrypt.py to decrypt. Leave blank to skip encryption.",
            style="Hint.TLabel",
            wraplength=700,
            justify="left",
        ).grid(row=2, column=0, columnspan=2, sticky="w", pady=(6, 0))

        actions = ttk.Frame(footer)
        actions.grid(row=0, column=0, sticky="ew", pady=(0, PAD))
        actions.columnconfigure(3, weight=1)
        self.btn_backup = ttk.Button(actions, text="Start backup", style="Accent.TButton", command=self._start_backup)
        self.btn_backup.grid(row=0, column=0)
        self.btn_cancel = ttk.Button(actions, text="Cancel", command=self._cancel)
        self.btn_cancel.grid(row=0, column=1, padx=6)
        ttk.Button(actions, text="Open folder", command=self._open_backups_root).grid(row=0, column=2)

        progress = ttk.Frame(footer)
        progress.grid(row=1, column=0, sticky="ew")
        progress.columnconfigure(0, weight=1)
        self.progress = ttk.Progressbar(progress, mode="determinate", maximum=100)
        self.progress.grid(row=0, column=0, sticky="ew")
        self.progress_label = ttk.Label(progress, text="Nothing running.", style="Detail.TLabel")
        self.progress_label.grid(row=1, column=0, sticky="w", pady=(4, 0))

    # -- restore tab ----------------------------------------------------- #
    def _build_restore_tab(self) -> None:
        tab = self.tab_restore
        body = self._scrolled_tab(tab)
        footer = ttk.Frame(tab)
        footer.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(PAD, 0))
        footer.columnconfigure(0, weight=1)

        source = ttk.LabelFrame(body, text="Backup to restore", style="Card.TLabelframe")
        source.grid(row=0, column=0, sticky="ew", pady=(0, PAD))
        source.columnconfigure(0, weight=1)
        self.combo_backup = ttk.Combobox(source, state="readonly", textvariable=self.var_selected_backup)
        self.combo_backup.grid(row=0, column=0, sticky="ew")
        self.combo_backup.bind("<<ComboboxSelected>>", lambda _event: self._update_backup_details())
        ttk.Button(source, text="Refresh", command=self._refresh_backups).grid(row=0, column=1, padx=(6, 0))
        ttk.Button(source, text="Browse…", command=self._browse_backup_folder).grid(row=0, column=2, padx=(6, 0))
        self.detail_label = ttk.Label(source, text="", style="Detail.TLabel", justify="left", wraplength=760)
        self.detail_label.grid(row=1, column=0, columnspan=3, sticky="w", pady=(6, 0))

        target = ttk.LabelFrame(body, text="Target server", style="Card.TLabelframe")
        target.grid(row=1, column=0, sticky="ew", pady=(0, PAD))
        target.columnconfigure(1, weight=1)
        ttk.Label(target, text="Server ID").grid(row=0, column=0, sticky="w", padx=(0, 8))
        ttk.Entry(target, textvariable=self.var_target, width=26).grid(row=0, column=1, sticky="w")
        ttk.Label(
            target,
            text="Use an empty server you own. The bot must already be a member, and it refuses to "
            "restore onto the server the backup came from.",
            style="Hint.TLabel",
            wraplength=700,
            justify="left",
        ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(6, 0))

        mode = ttk.LabelFrame(body, text="How much to restore", style="Card.TLabelframe")
        mode.grid(row=2, column=0, sticky="ew", pady=(0, PAD))
        ttk.Radiobutton(
            mode,
            text="Structure only — roles, channels, permissions (fast, no message spam)",
            value="structure-only",
            variable=self.var_mode,
        ).grid(row=0, column=0, sticky="w", pady=2)
        ttk.Radiobutton(
            mode,
            text="Full — also replay the message history through webhooks",
            value="full",
            variable=self.var_mode,
        ).grid(row=1, column=0, sticky="w", pady=2)
        self.wipe_check = ttk.Checkbutton(
            mode,
            text="Delete existing channels and roles in the target first",
            variable=self.var_wipe,
            style="Danger.TCheckbutton",
        )
        self.wipe_check.grid(row=2, column=0, sticky="w", pady=(6, 0))

        options = ttk.LabelFrame(body, text="Replay options", style="Card.TLabelframe")
        options.grid(row=3, column=0, sticky="ew", pady=(0, PAD))
        for column in (1, 3):
            options.columnconfigure(column, weight=1)
        ttk.Checkbutton(options, text="Prefix original timestamps", variable=self.var_timestamps).grid(
            row=0, column=0, sticky="w", pady=2
        )
        ttk.Checkbutton(options, text="Re-add reactions (slower)", variable=self.var_reactions).grid(
            row=1, column=0, sticky="w", pady=2
        )
        ttk.Checkbutton(options, text="Also replay system messages", variable=self.var_system).grid(
            row=2, column=0, sticky="w", pady=2
        )
        ttk.Checkbutton(options, text="Force exact role order", variable=self.var_hierarchy).grid(
            row=0, column=2, sticky="w", pady=2
        )
        ttk.Checkbutton(
            options, text="Overwrite @everyone permissions", variable=self.var_everyone
        ).grid(row=1, column=2, sticky="w", pady=2)
        ttk.Label(
            options,
            text="Careful: a wrong @everyone value can lock the bot out of the server.",
            style="Hint.TLabel",
            wraplength=280,
            justify="left",
        ).grid(row=2, column=2, sticky="w", padx=(0, 0))
        ttk.Label(options, text="Webhooks per channel").grid(row=3, column=0, sticky="e", pady=(8, 0))
        ttk.Spinbox(options, from_=1, to=10, width=6, textvariable=self.var_webhooks).grid(
            row=3, column=1, sticky="w", pady=(8, 0)
        )
        ttk.Label(options, text="Delay between messages (s)").grid(row=3, column=2, sticky="e", pady=(8, 0))
        ttk.Spinbox(options, from_=0.0, to=5.0, increment=0.1, width=6, textvariable=self.var_msg_delay).grid(
            row=3, column=3, sticky="w", pady=(8, 0)
        )

        actions = ttk.Frame(footer)
        actions.grid(row=0, column=0, sticky="ew", pady=(0, PAD))
        self.btn_restore = ttk.Button(
            actions, text="Start restore", style="Accent.TButton", command=self._start_restore
        )
        self.btn_restore.grid(row=0, column=0)
        self.btn_preview = ttk.Button(actions, text="Preview backup", command=self._preview_backup)
        self.btn_preview.grid(row=0, column=1, padx=6)

        progress = ttk.Frame(footer)
        progress.grid(row=1, column=0, sticky="ew")
        progress.columnconfigure(0, weight=1)
        self.restore_progress = ttk.Progressbar(progress, mode="determinate", maximum=100)
        self.restore_progress.grid(row=0, column=0, sticky="ew")
        self.restore_status = ttk.Label(progress, text="Nothing running.", style="Detail.TLabel")
        self.restore_status.grid(row=1, column=0, sticky="w", pady=(4, 0))

    # -- backups tab ----------------------------------------------------- #
    def _build_backups_tab(self) -> None:
        tab = self.tab_backups
        tab.rowconfigure(1, weight=1)

        bar = ttk.Frame(tab)
        bar.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        bar.columnconfigure(4, weight=1)
        ttk.Button(bar, text="Refresh", command=self._refresh_backups).grid(row=0, column=0)
        ttk.Button(bar, text="Open folder", command=self._open_backups_root).grid(row=0, column=1, padx=6)
        ttk.Button(bar, text="Open in viewer", command=self._open_viewer).grid(row=0, column=2)
        ttk.Button(bar, text="Use for restore", command=self._use_selected_for_restore).grid(
            row=0, column=3, padx=6
        )

        columns = ("when", "guild", "messages", "channels", "threads", "media", "state")
        self.tree = ttk.Treeview(tab, columns=columns, show="headings", selectmode="browse")
        headings = {
            "when": ("Backed up", 140),
            "guild": ("Server", 220),
            "messages": ("Messages", 90),
            "channels": ("Channels", 80),
            "threads": ("Threads", 70),
            "media": ("Media", 90),
            "state": ("State", 90),
        }
        for key, (title, width) in headings.items():
            self.tree.heading(key, text=title)
            anchor = "w" if key == "guild" else "center"
            self.tree.column(key, width=width, anchor=anchor, stretch=(key == "guild"))
        self.tree.grid(row=1, column=0, sticky="nsew")
        self.tree.bind("<<TreeviewSelect>>", lambda _event: self._update_backup_details())
        self.tree.bind("<Double-1>", lambda _event: self._use_selected_for_restore())

        scroll = ttk.Scrollbar(tab, orient="vertical", command=self.tree.yview)
        scroll.grid(row=1, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=scroll.set)

        self.tree_details = ttk.Label(tab, text="Select a backup to see details.", style="Detail.TLabel")
        self.tree_details.grid(row=2, column=0, columnspan=2, sticky="w", pady=(8, 0))

    # -- compare tab ----------------------------------------------------- #
    def _build_compare_tab(self) -> None:
        tab = self.tab_compare
        body = self._scrolled_tab(tab)
        footer = ttk.Frame(tab)
        footer.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(PAD, 0))
        footer.columnconfigure(0, weight=1)

        # Mode selection
        mode_frame = ttk.LabelFrame(body, text="What to compare", style="Card.TLabelframe")
        mode_frame.grid(row=0, column=0, sticky="ew", pady=(0, PAD))
        mode_frame.columnconfigure(0, weight=1)

        modes = [
            ("A", "Diff two backups", "Compare two backup folders — what changed between two points in time. Offline, no token needed."),
            ("B", "Verify a restore", "Compare a backup against the live target server after a restore — confirms nothing was lost."),
            ("C", "Backup vs. live server", "Compare a backup against the current live server — shows how far it has drifted."),
            ("D", "Two live servers", "Compare two live servers side by side — structure and content differences."),
        ]
        for i, (key, title, desc) in enumerate(modes):
            row_frame = ttk.Frame(mode_frame)
            row_frame.grid(row=i, column=0, sticky="ew", pady=2)
            row_frame.columnconfigure(1, weight=1)
            ttk.Radiobutton(row_frame, text=f"  {title}", value=key, variable=self.var_compare_mode).grid(row=0, column=0, sticky="w")
            ttk.Label(row_frame, text=desc, style="Hint.TLabel", wraplength=700, justify="left").grid(row=0, column=1, sticky="w", padx=(8, 0))

        # Mode A: two backup folders
        self.compare_frame_a = ttk.LabelFrame(body, text="Mode A — two backup folders", style="Card.TLabelframe")
        self.compare_frame_a.grid(row=1, column=0, sticky="ew", pady=(0, PAD))
        self.compare_frame_a.columnconfigure(0, weight=1)

        ttk.Label(self.compare_frame_a, text="Baseline (older)").grid(row=0, column=0, sticky="w", padx=(0, 8))
        ttk.Entry(self.compare_frame_a, textvariable=self.var_compare_backup_a, width=50).grid(row=0, column=1, sticky="ew")
        ttk.Button(self.compare_frame_a, text="Browse…", command=lambda: self._browse_compare_backup(self.var_compare_backup_a)).grid(row=0, column=2, padx=(6, 0))

        ttk.Label(self.compare_frame_a, text="Target (newer)").grid(row=1, column=0, sticky="w", padx=(0, 8), pady=(6, 0))
        ttk.Entry(self.compare_frame_a, textvariable=self.var_compare_backup_b, width=50).grid(row=1, column=1, sticky="ew", pady=(6, 0))
        ttk.Button(self.compare_frame_a, text="Browse…", command=lambda: self._browse_compare_backup(self.var_compare_backup_b)).grid(row=1, column=2, padx=(6, 0), pady=(6, 0))

        # Mode B/C: one backup + one live server
        self.compare_frame_bc = ttk.LabelFrame(body, text="Modes B & C — backup + live server", style="Card.TLabelframe")
        self.compare_frame_bc.grid(row=2, column=0, sticky="ew", pady=(0, PAD))
        self.compare_frame_bc.columnconfigure(1, weight=1)

        ttk.Label(self.compare_frame_bc, text="Backup folder").grid(row=0, column=0, sticky="w", padx=(0, 8))
        ttk.Entry(self.compare_frame_bc, textvariable=self.var_compare_backup, width=50).grid(row=0, column=1, sticky="ew")
        ttk.Button(self.compare_frame_bc, text="Browse…", command=lambda: self._browse_compare_backup(self.var_compare_backup)).grid(row=0, column=2, padx=(6, 0))

        ttk.Label(self.compare_frame_bc, text="Live server ID").grid(row=1, column=0, sticky="w", padx=(0, 8), pady=(6, 0))
        ttk.Entry(self.compare_frame_bc, textvariable=self.var_compare_live_guild, width=26).grid(row=1, column=1, sticky="w", pady=(6, 0))
        ttk.Label(self.compare_frame_bc, text="Mode B: target server after restore  ·  Mode C: same server, current state", style="Hint.TLabel").grid(row=2, column=0, columnspan=3, sticky="w", pady=(4, 0))

        # Mode D: two live servers
        self.compare_frame_d = ttk.LabelFrame(body, text="Mode D — two live servers", style="Card.TLabelframe")
        self.compare_frame_d.grid(row=3, column=0, sticky="ew", pady=(0, PAD))
        self.compare_frame_d.columnconfigure(1, weight=1)

        ttk.Label(self.compare_frame_d, text="Server A ID").grid(row=0, column=0, sticky="w", padx=(0, 8))
        ttk.Entry(self.compare_frame_d, textvariable=self.var_compare_live_a, width=26).grid(row=0, column=1, sticky="w")

        ttk.Label(self.compare_frame_d, text="Server B ID").grid(row=1, column=0, sticky="w", padx=(0, 8), pady=(6, 0))
        ttk.Entry(self.compare_frame_d, textvariable=self.var_compare_live_b, width=26).grid(row=1, column=1, sticky="w", pady=(6, 0))

        # Options
        options = ttk.LabelFrame(body, text="Options", style="Card.TLabelframe")
        options.grid(row=4, column=0, sticky="ew", pady=(0, PAD))
        options.columnconfigure(0, weight=1)

        ttk.Checkbutton(options, text="Include message comparison (slower on large servers)", variable=self.var_compare_messages).grid(row=0, column=0, sticky="w", pady=2)

        msg_opts = ttk.Frame(options)
        msg_opts.grid(row=1, column=0, sticky="w", pady=(4, 0))
        ttk.Label(msg_opts, text="Message samples per channel").grid(row=0, column=0, sticky="w", padx=(0, 6))
        ttk.Spinbox(msg_opts, from_=1, to=50, width=6, textvariable=self.var_compare_sample_limit).grid(row=0, column=1, sticky="w")

        # Actions
        actions = ttk.Frame(footer)
        actions.grid(row=0, column=0, sticky="ew", pady=(0, PAD))
        self.btn_compare = ttk.Button(actions, text="Start comparison", style="Accent.TButton", command=self._start_compare)
        self.btn_compare.grid(row=0, column=0)
        self.btn_compare_cancel = ttk.Button(actions, text="Cancel", command=self._cancel)
        self.btn_compare_cancel.grid(row=0, column=1, padx=6)
        ttk.Button(actions, text="Open last report", command=self._open_last_compare_report).grid(row=0, column=2)

        progress = ttk.Frame(footer)
        progress.grid(row=1, column=0, sticky="ew")
        progress.columnconfigure(0, weight=1)
        self.compare_progress = ttk.Progressbar(progress, mode="indeterminate", maximum=100)
        self.compare_progress.grid(row=0, column=0, sticky="ew")
        self.compare_status = ttk.Label(progress, text="Nothing running.", style="Detail.TLabel")
        self.compare_status.grid(row=1, column=0, sticky="w", pady=(4, 0))

    # -- wipe tab -------------------------------------------------------- #
    def _build_wipe_tab(self) -> None:
        tab = self.tab_wipe
        body = self._scrolled_tab(tab)
        footer = ttk.Frame(tab)
        footer.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(PAD, 0))
        footer.columnconfigure(0, weight=1)

        # Danger warning banner
        warning = ttk.LabelFrame(body, text="Danger zone", style="Card.TLabelframe")
        warning.grid(row=0, column=0, sticky="ew", pady=(0, PAD))
        warning.columnconfigure(0, weight=1)
        ttk.Label(
            warning,
            text=(
                "Wiping permanently deletes data from a Discord server. This cannot be undone.\n"
                "Always run a dry-run first to see the plan. See DISCLAIMER.md."
            ),
            style="Hint.TLabel",
            wraplength=800,
            justify="left",
            foreground="#b91c1c",
        ).grid(row=0, column=0, sticky="w", padx=(4, 4), pady=(4, 4))

        # Target server
        target = ttk.LabelFrame(body, text="Server to wipe", style="Card.TLabelframe")
        target.grid(row=1, column=0, sticky="ew", pady=(0, PAD))
        target.columnconfigure(1, weight=1)
        ttk.Label(target, text="Server ID").grid(row=0, column=0, sticky="w", padx=(0, 8))
        ttk.Entry(target, textvariable=self.var_wipe_guild, width=26).grid(row=0, column=1, sticky="w")
        ttk.Label(
            target,
            text="The bot must be a member with Administrator. You must own this server.",
            style="Hint.TLabel",
            wraplength=700,
            justify="left",
        ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(6, 0))

        # Wipe mode
        mode = ttk.LabelFrame(body, text="What to delete", style="Card.TLabelframe")
        mode.grid(row=2, column=0, sticky="ew", pady=(0, PAD))
        mode.columnconfigure(0, weight=1)

        modes = [
            ("content", "Content only", "Delete all messages. Keep channels, roles, emojis, members."),
            ("channels", "Content + channels", "Delete messages and channels/categories. Keep roles and emojis."),
            ("full", "Everything", "Delete messages, channels, roles, emojis, stickers, webhooks. Keeps server shell and members."),
            ("custom", "Custom", "Pick exactly what to delete using the checkboxes below."),
        ]
        for i, (key, title, desc) in enumerate(modes):
            row_frame = ttk.Frame(mode)
            row_frame.grid(row=i, column=0, sticky="ew", pady=2)
            row_frame.columnconfigure(1, weight=1)
            ttk.Radiobutton(row_frame, text=f"  {title}", value=key, variable=self.var_wipe_mode).grid(row=0, column=0, sticky="w")
            ttk.Label(row_frame, text=desc, style="Hint.TLabel", wraplength=650, justify="left").grid(row=0, column=1, sticky="w", padx=(8, 0))

        # Custom delete targets
        custom = ttk.LabelFrame(body, text="Custom mode — pick what to delete", style="Card.TLabelframe")
        custom.grid(row=3, column=0, sticky="ew", pady=(0, PAD))
        custom.columnconfigure(0, weight=1)
        targets = [
            ("messages", "Messages", self.var_wipe_del_messages),
            ("channels", "Channels", self.var_wipe_del_channels),
            ("categories", "Categories", self.var_wipe_del_categories),
            ("roles", "Roles", self.var_wipe_del_roles),
            ("emojis", "Emojis", self.var_wipe_del_emojis),
            ("stickers", "Stickers", self.var_wipe_del_stickers),
            ("webhooks", "Webhooks", self.var_wipe_del_webhooks),
        ]
        for i, (key, label, var) in enumerate(targets):
            ttk.Checkbutton(custom, text=label, variable=var).grid(
                row=i // 4, column=i % 4, sticky="w", padx=(0, 20), pady=2
            )

        # Options
        options = ttk.LabelFrame(body, text="Options", style="Card.TLabelframe")
        options.grid(row=4, column=0, sticky="ew", pady=(0, PAD))
        options.columnconfigure(0, weight=1)
        ttk.Checkbutton(
            options, text="Dry run — show the plan without deleting anything", variable=self.var_wipe_dry_run
        ).grid(row=0, column=0, sticky="w", pady=2)
        delay_frame = ttk.Frame(options)
        delay_frame.grid(row=1, column=0, sticky="w", pady=(4, 0))
        ttk.Label(delay_frame, text="Delay between deletions (s)").grid(row=0, column=0, sticky="w", padx=(0, 6))
        ttk.Spinbox(delay_frame, from_=0.0, to=5.0, increment=0.1, width=6, textvariable=self.var_wipe_delay).grid(row=0, column=1, sticky="w")

        # Actions
        actions = ttk.Frame(footer)
        actions.grid(row=0, column=0, sticky="ew", pady=(0, PAD))
        self.btn_wipe = ttk.Button(actions, text="Start wipe", style="Accent.TButton", command=self._start_wipe)
        self.btn_wipe.grid(row=0, column=0)
        self.btn_wipe_cancel = ttk.Button(actions, text="Cancel", command=self._cancel)
        self.btn_wipe_cancel.grid(row=0, column=1, padx=6)

        progress = ttk.Frame(footer)
        progress.grid(row=1, column=0, sticky="ew")
        progress.columnconfigure(0, weight=1)
        self.wipe_progress = ttk.Progressbar(progress, mode="indeterminate", maximum=100)
        self.wipe_progress.grid(row=0, column=0, sticky="ew")
        self.wipe_status = ttk.Label(progress, text="Nothing running.", style="Detail.TLabel")
        self.wipe_status.grid(row=1, column=0, sticky="w", pady=(4, 0))

    # -- verify tab ------------------------------------------------------ #
    def _build_verify_tab(self) -> None:
        tab = self.tab_verify
        body = self._scrolled_tab(tab)
        footer = ttk.Frame(tab)
        footer.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(PAD, 0))
        footer.columnconfigure(0, weight=1)

        # Info banner
        info = ttk.LabelFrame(body, text="Backup integrity", style="Card.TLabelframe")
        info.grid(row=0, column=0, sticky="ew", pady=(0, PAD))
        info.columnconfigure(0, weight=1)
        ttk.Label(
            info,
            text=(
                "SHA-256 checksums detect corrupted or tampered backup files.\n"
                "Generate a checksums manifest after a backup, then verify anytime."
            ),
            style="Hint.TLabel",
            wraplength=800,
            justify="left",
        ).grid(row=0, column=0, sticky="w", padx=(4, 4), pady=(4, 4))

        # Backup selection
        source = ttk.LabelFrame(body, text="Backup to verify", style="Card.TLabelframe")
        source.grid(row=1, column=0, sticky="ew", pady=(0, PAD))
        source.columnconfigure(0, weight=1)
        ttk.Entry(source, textvariable=self.var_verify_backup, width=60).grid(row=0, column=0, sticky="ew")
        ttk.Button(source, text="Browse…", command=self._browse_verify_backup).grid(row=0, column=1, padx=(6, 0))
        ttk.Label(
            source,
            text="Pick the dated backup folder (the one containing manifest.json).",
            style="Hint.TLabel",
        ).grid(row=1, column=0, columnspan=2, sticky="w", pady=(6, 0))

        # Actions
        actions = ttk.Frame(footer)
        actions.grid(row=0, column=0, sticky="ew", pady=(0, PAD))
        self.btn_verify = ttk.Button(actions, text="Verify backup", style="Accent.TButton", command=self._start_verify)
        self.btn_verify.grid(row=0, column=0)
        self.btn_verify_gen = ttk.Button(actions, text="Generate checksums", command=self._start_verify_generate)
        self.btn_verify_gen.grid(row=0, column=1, padx=6)

        progress = ttk.Frame(footer)
        progress.grid(row=1, column=0, sticky="ew")
        progress.columnconfigure(0, weight=1)
        self.verify_progress = ttk.Progressbar(progress, mode="indeterminate", maximum=100)
        self.verify_progress.grid(row=0, column=0, sticky="ew")
        self.verify_status = ttk.Label(progress, text="Nothing running.", style="Detail.TLabel")
        self.verify_status.grid(row=1, column=0, sticky="w", pady=(4, 0))

    # -- settings tab ---------------------------------------------------- #
    def _build_settings_tab(self) -> None:
        tab = self.tab_settings

        token = ttk.LabelFrame(tab, text="Bot token", style="Card.TLabelframe")
        token.grid(row=0, column=0, sticky="ew", pady=(0, PAD))
        token.columnconfigure(0, weight=1)
        self.entry_token = ttk.Entry(token, textvariable=self.var_token, show="•")
        self.entry_token.grid(row=0, column=0, sticky="ew")
        ttk.Checkbutton(token, text="Show", variable=self.var_show_token, command=self._toggle_token).grid(
            row=0, column=1, padx=(6, 0)
        )
        self.btn_probe = ttk.Button(token, text="Test connection", command=self._probe)
        self.btn_probe.grid(row=0, column=2, padx=(6, 0))
        ttk.Label(
            token,
            text="Bot → Reset Token in the Discord Developer Portal. The token is encrypted for this "
            "Windows user with DPAPI and stored in your user profile, never in the app folder.",
            style="Hint.TLabel",
            wraplength=800,
            justify="left",
        ).grid(row=1, column=0, columnspan=3, sticky="w", pady=(6, 0))
        ttk.Checkbutton(token, text="Remember the token on this PC", variable=self.var_remember).grid(
            row=2, column=0, columnspan=2, sticky="w", pady=(6, 0)
        )

        paths = ttk.LabelFrame(tab, text="Folders", style="Card.TLabelframe")
        paths.grid(row=1, column=0, sticky="ew", pady=(0, PAD))
        paths.columnconfigure(0, weight=1)
        ttk.Entry(paths, textvariable=self.var_backups).grid(row=0, column=0, sticky="ew")
        ttk.Button(paths, text="Browse…", command=self._browse_backups_root).grid(row=0, column=1, padx=(6, 0))
        self.storage_label = ttk.Label(paths, text="", style="Hint.TLabel", wraplength=800, justify="left")
        self.storage_label.grid(row=1, column=0, columnspan=2, sticky="w", pady=(6, 0))

        actions = ttk.Frame(tab)
        actions.grid(row=2, column=0, sticky="ew", pady=(0, PAD))
        ttk.Button(actions, text="Save settings", style="Accent.TButton", command=self._save_and_report).grid(
            row=0, column=0
        )
        ttk.Button(actions, text="Open log folder", command=lambda: self._open_folder(appdata.log_dir())).grid(
            row=0, column=1, padx=6
        )
        ttk.Button(actions, text="Setup guide", command=self._show_help).grid(row=0, column=2)

        about = ttk.LabelFrame(tab, text="Sharing this app", style="Card.TLabelframe")
        about.grid(row=3, column=0, sticky="ew")
        about.columnconfigure(0, weight=1)
        ttk.Label(
            about,
            text=(
                "Each person needs their own bot: it must be invited to the servers they want to back up, "
                "with Administrator and the three privileged intents enabled.\n\n"
                "Never share your token, and do not pass on a backup folder — it contains every message, "
                "member name and attachment from that server."
            ),
            style="Detail.TLabel",
            wraplength=820,
            justify="left",
        ).grid(row=0, column=0, sticky="w")

    # -- log + status ---------------------------------------------------- #
    def _build_log(self) -> None:
        frame = ttk.LabelFrame(self, text="Activity", style="Card.TLabelframe")
        frame.grid(row=2, column=0, sticky="nsew", padx=PAD, pady=(0, 6))
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)

        # Text + ttk scrollbar rather than ScrolledText: the classic scrollbar
        # keeps Windows' light arrows and cannot be recoloured.
        box = ttk.Frame(frame)
        box.grid(row=0, column=0, sticky="nsew")
        box.rowconfigure(0, weight=1)
        box.columnconfigure(0, weight=1)
        self.log_text = tk.Text(
            box, height=6, wrap="word", state="disabled", font=("Consolas", 9), borderwidth=0, highlightthickness=0
        )
        self.log_text.grid(row=0, column=0, sticky="nsew")
        self.log_scroll = ttk.Scrollbar(box, orient="vertical", command=self.log_text.yview)
        self.log_scroll.grid(row=0, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=self.log_scroll.set)
        self.log_text.tag_configure("warn", foreground="#b45309")
        self.log_text.tag_configure("error", foreground="#b91c1c")
        self.log_text.tag_configure("ok", foreground="#15803d")

        buttons = ttk.Frame(frame)
        buttons.grid(row=1, column=0, sticky="e", pady=(6, 0))
        ttk.Button(buttons, text="Copy", command=self._copy_log).grid(row=0, column=0, padx=2)
        ttk.Button(buttons, text="Clear", command=self._clear_log).grid(row=0, column=1, padx=2)
        ttk.Button(buttons, text="Open log file", command=self._open_log_file).grid(row=0, column=2, padx=2)

    def _build_statusbar(self) -> None:
        bar = ttk.Frame(self)
        bar.grid(row=3, column=0, sticky="ew", padx=PAD, pady=(0, 6))
        bar.columnconfigure(0, weight=1)
        self.status_text = ttk.Label(bar, text="Ready", style="Status.TLabel")
        self.status_text.grid(row=0, column=0, sticky="w")
        self.byline_text = ttk.Label(
            bar, text=f"{appdata.APP_NAME} {__version__} - {appdata.APP_BYLINE}", style="Hint.TLabel"
        )
        self.byline_text.grid(row=0, column=1, sticky="e", padx=(0, 12))
        self.elapsed_text = ttk.Label(bar, text="", style="Hint.TLabel")
        self.elapsed_text.grid(row=0, column=2, sticky="e")

    # ------------------------------------------------------------------ #
    # state / variables
    # ------------------------------------------------------------------ #
    def _attach_log_handler(self) -> None:
        logger = logging.getLogger("dbk")
        level = logging.DEBUG if getattr(self.prefs, "verbose", False) else logging.INFO
        logger.setLevel(logging.DEBUG if level == logging.DEBUG else logging.INFO)
        handler = QueueLogHandler(self.queue)
        handler.setLevel(level)
        logger.addHandler(handler)
        self._log_handler = handler

    def _create_vars(self) -> None:
        """Create every Tk variable before any widget refers to it."""
        prefs = self.prefs
        options = prefs.options or {}

        self.var_token = tk.StringVar(self, value=prefs.token())
        self.var_source = tk.StringVar(self, value=prefs.source_guild_id)
        self.var_target = tk.StringVar(self, value=prefs.target_guild_id)
        self.var_backups = tk.StringVar(self, value=prefs.backups_root or appdata.default_backups_root())
        self.var_remember = tk.BooleanVar(self, value=bool(prefs.remember_token))
        self.var_verbose = tk.BooleanVar(self, value=bool(prefs.verbose))
        self.var_show_token = tk.BooleanVar(self, value=False)

        self.var_media = tk.BooleanVar(self, value=bool(options.get("media", True)))
        self.var_members = tk.BooleanVar(self, value=bool(options.get("members", True)))
        self.var_reaction_users = tk.BooleanVar(self, value=bool(options.get("reaction_users", False)))
        self.var_max_messages = tk.StringVar(self, value=str(options.get("max_messages", 0)))
        self.var_concurrency = tk.StringVar(self, value=str(options.get("concurrency", 5)))
        self.var_consent = tk.BooleanVar(self, value=bool(prefs.consent_acknowledged))
        self.var_encrypt_backup = tk.BooleanVar(self, value=bool(options.get("encrypt_backup", False)))
        self.var_encrypt_passphrase = tk.StringVar(self, value="")

        self.var_selected_backup = tk.StringVar(self, value="")
        self.var_mode = tk.StringVar(self, value=str(options.get("mode", "structure-only")))
        self.var_wipe = tk.BooleanVar(self, value=False)
        self.var_timestamps = tk.BooleanVar(self, value=not bool(options.get("no_timestamps", False)))
        self.var_reactions = tk.BooleanVar(self, value=bool(options.get("replay_reactions", False)))
        self.var_system = tk.BooleanVar(self, value=bool(options.get("replay_system", False)))
        self.var_hierarchy = tk.BooleanVar(self, value=bool(options.get("exact_hierarchy", False)))
        self.var_everyone = tk.BooleanVar(self, value=False)
        self.var_webhooks = tk.StringVar(self, value=str(options.get("webhooks", 1)))
        self.var_msg_delay = tk.StringVar(self, value=str(options.get("msg_delay", 0.0)))

        # Compare tab
        self.var_compare_mode = tk.StringVar(self, value=str(options.get("compare_mode", "A")))
        self.var_compare_backup_a = tk.StringVar(self, value="")
        self.var_compare_backup_b = tk.StringVar(self, value="")
        self.var_compare_backup = tk.StringVar(self, value="")
        self.var_compare_live_guild = tk.StringVar(self, value="")
        self.var_compare_live_a = tk.StringVar(self, value="")
        self.var_compare_live_b = tk.StringVar(self, value="")
        self.var_compare_messages = tk.BooleanVar(self, value=bool(options.get("compare_messages", True)))
        self.var_compare_sample_limit = tk.StringVar(self, value=str(options.get("compare_sample_limit", 5)))

        # Wipe tab
        self.var_wipe_guild = tk.StringVar(self, value=str(options.get("wipe_guild", "")))
        self.var_wipe_mode = tk.StringVar(self, value=str(options.get("wipe_mode", "content")))
        self.var_wipe_dry_run = tk.BooleanVar(self, value=True)
        self.var_wipe_delay = tk.StringVar(self, value=str(options.get("wipe_delay", 0.5)))
        self.var_wipe_del_messages = tk.BooleanVar(self, value=True)
        self.var_wipe_del_channels = tk.BooleanVar(self, value=False)
        self.var_wipe_del_categories = tk.BooleanVar(self, value=False)
        self.var_wipe_del_roles = tk.BooleanVar(self, value=False)
        self.var_wipe_del_emojis = tk.BooleanVar(self, value=False)
        self.var_wipe_del_stickers = tk.BooleanVar(self, value=False)
        self.var_wipe_del_webhooks = tk.BooleanVar(self, value=False)

        # Verify tab
        self.var_verify_backup = tk.StringVar(self, value="")

    def _bind_prefs(self) -> None:
        """Refresh the widgets that show where things live."""
        self.storage_label.configure(
            text=appdata.describe_storage() + "  ·  token storage: " + appdata.secret.describe()
        )

    def _collect_options(self) -> Dict[str, Any]:
        return {
            "media": bool(self.var_media.get()),
            "members": bool(self.var_members.get()),
            "reaction_users": bool(self.var_reaction_users.get()),
            "max_messages": self._int(self.var_max_messages, 0),
            "concurrency": self._int(self.var_concurrency, 5),
            "mode": self.var_mode.get(),
            "no_timestamps": not bool(self.var_timestamps.get()),
            "replay_reactions": bool(self.var_reactions.get()),
            "replay_system": bool(self.var_system.get()),
            "exact_hierarchy": bool(self.var_hierarchy.get()),
            "webhooks": self._int(self.var_webhooks, 1),
            "msg_delay": self._float(self.var_msg_delay, 0.0),
            "theme": self.theme_key,
            "compare_mode": self.var_compare_mode.get(),
            "compare_messages": bool(self.var_compare_messages.get()),
            "compare_sample_limit": self._int(self.var_compare_sample_limit, 5),
            "wipe_guild": self.var_wipe_guild.get().strip(),
            "wipe_mode": self.var_wipe_mode.get(),
            "wipe_delay": self._float(self.var_wipe_delay, 0.5),
            "encrypt_backup": bool(self.var_encrypt_backup.get()),
        }

    @staticmethod
    def _int(var: Any, default: int) -> int:
        try:
            return max(0, int(str(var.get()).strip()))
        except (ValueError, tk.TclError):
            return default

    @staticmethod
    def _float(var: Any, default: float) -> float:
        try:
            return max(0.0, float(str(var.get()).strip().replace(",", ".")))
        except (ValueError, tk.TclError):
            return default

    # ------------------------------------------------------------------ #
    # queue pump
    # ------------------------------------------------------------------ #
    def _pump(self) -> None:
        try:
            while True:
                item = self.queue.get_nowait()
                if isinstance(item, tuple) and item and item[0] == "log":
                    self._append_log(item[2], item[1])
                elif isinstance(item, dict):
                    if item.get("kind") == "confirm":
                        self._resolve_confirm(item["payload"])
                    elif item.get("kind") == "wipe_confirm":
                        self._resolve_wipe_confirm(item["payload"])
                    else:
                        self._handle_event(item)
        except queue.Empty:
            pass
        except Exception:  # pragma: no cover - a UI error must not stop the pump
            get_logger("gui").exception("error while handling a UI event")
        if self._alive():
            self._pump_id = self.after(120, self._pump)

    def _tick(self) -> None:
        if self.job.running():
            try:
                self.elapsed_text.configure(text=f"{int(self.job.elapsed())}s elapsed")
            except tk.TclError:  # pragma: no cover - closing
                return
        if self._alive():
            self._tick_id = self.after(1000, self._tick)

    def _alive(self) -> bool:
        """False once the window is being destroyed, so timers stop rescheduling."""
        try:
            return bool(self.winfo_exists())
        except tk.TclError:  # pragma: no cover
            return False

    def destroy(self) -> None:
        """Cancel the pump/tick timers so Tk does not fire them after teardown."""
        for attr in ("_pump_id", "_tick_id", "_refresh_id"):
            timer = getattr(self, attr, None)
            if timer is not None:
                try:
                    self.after_cancel(timer)
                except tk.TclError:  # pragma: no cover
                    pass
                setattr(self, attr, None)
        super().destroy()

    def _append_log(self, text: str, level: int = logging.INFO) -> None:
        tag = ""
        if level >= logging.ERROR:
            tag = "error"
        elif level >= logging.WARNING:
            tag = "warn"
        self.log_text.configure(state="normal")
        self.log_text.insert("end", text.rstrip() + "\n", tag)
        self._log_lines += 1
        if self._log_lines > LOG_LIMIT:
            self.log_text.delete("1.0", "200.0")
            self._log_lines -= 199
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _copy_log(self) -> None:
        self.clipboard_clear()
        self.clipboard_append(self.log_text.get("1.0", "end-1c"))
        self._status("Log copied to clipboard", "ok")

    def _clear_log(self) -> None:
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")
        self._log_lines = 0

    def _open_log_file(self) -> None:
        self._open_folder(appdata.log_dir())

    # ------------------------------------------------------------------ #
    # events
    # ------------------------------------------------------------------ #
    def _handle_event(self, event: Dict[str, Any]) -> None:
        kind = event.get("kind")
        if kind == "phase":
            index, total = event.get("index"), event.get("total")
            label = event.get("label") or event.get("phase") or ""
            if isinstance(index, int) and isinstance(total, int) and total:
                self._progress(index / total * 100.0, f"{label} ({index}/{total})")
            else:
                self._progress(None, str(label))
        elif kind == "progress":
            done, total = event.get("done"), event.get("total")
            if isinstance(total, int) and total:
                self._progress(done / total * 100.0, f"channel {done}/{total} — {event.get('label')}")
        elif kind == "tick":
            self._progress_text(f"#{event.get('channel')} — {int(event.get('scanned') or 0):,} messages scanned")
        elif kind == "channel_done":
            self._progress_text(f"#{event.get('channel')} done — {int(event.get('messages') or 0):,} messages")
        elif kind == "item":
            done, total = event.get("done"), event.get("total")
            if isinstance(total, int) and total:
                self._progress(done / total * 100.0, f"{event.get('name')} ({done}/{total})")
        elif kind == "stats":
            self._refresh_backups()
        elif kind == "wipe_start":
            self._status("Wiping…", "running")
            self.wipe_status.configure(text=f"wiping {event.get('guild', '?')} (mode: {event.get('mode', '?')})")
        elif kind == "wipe_plan":
            plan_text = event.get("plan", "")
            for line in plan_text.splitlines():
                self._append_log(line, logging.INFO)
        elif kind == "wipe_phase":
            index, total = event.get("index"), event.get("total")
            label = event.get("label") or event.get("phase") or ""
            if isinstance(index, int) and isinstance(total, int) and total:
                self.wipe_progress.stop()
                self.wipe_progress.configure(mode="determinate")
                self.wipe_progress.configure(value=index / total * 100.0)
                self.wipe_status.configure(text=f"{event.get('phase', '?')}: {label} ({index}/{total})")
        elif kind == "wipe_done":
            result = event.get("result")
            if result is not None:
                for line in result.summary().splitlines():
                    self._append_log(line, logging.INFO)
        elif kind == "job_started":
            self._status("Running", "running")
            self._progress(0, event.get("label") or "starting…")
        elif kind == "job_cancelling":
            self._status("Cancelling…", "warn")
        elif kind in ("job_finished", "job_failed", "job_aborted", "job_cancelled"):
            self._job_finished(event)

    def _job_finished(self, event: Dict[str, Any]) -> None:
        self._set_running(False)
        kind = event.get("kind")
        seconds = event.get("seconds")
        suffix = f" ({seconds}s)" if seconds else ""

        if kind == "job_finished":
            self._progress(100, "Finished" + suffix)
            self._status("Finished", "ok")
            self._append_log(f"job finished{suffix}", logging.INFO)
            result = event.get("result")
            if isinstance(result, dict) and result.get("guilds") is not None:
                self._show_probe_result(result)
            elif result is not None and type(result).__name__ == "CompareReport":
                self._show_compare_result(result)
            elif result is not None and type(result).__name__ == "WipeResult":
                self._show_wipe_result(result)
            elif isinstance(result, dict) and "checked" in result:
                self._show_verify_result(result)
            elif isinstance(result, dict) and "file_count" in result:
                self._show_verify_generate_result(result)
            self._refresh_backups()

            # Post-backup encryption: if the backup tab requested it, encrypt the newest backup
            if (self.var_encrypt_backup.get() and self.var_encrypt_passphrase.get()
                    and self.notebook.index("current") == 0):
                self._encrypt_newest_backup()
        elif kind == "job_cancelled":
            self._progress(0, "Cancelled" + suffix)
            self._status("Cancelled", "warn")
            self._append_log(
                "job cancelled. A partial backup is kept and resumes on the next run.", logging.WARNING
            )
        elif kind == "job_aborted":
            self._progress(0, "Cancelled")
            self._status("Not started", "warn")
            message = event.get("message") or event.get("error") or "the job was cancelled"
            messagebox.showwarning("Cancelled", message, parent=self)
        else:
            self._progress(0, "Failed")
            self._status("Failed", "error")
            message = event.get("message") or event.get("error") or "unknown error"
            self._append_log(message, logging.ERROR)
            messagebox.showerror("Something went wrong", message, parent=self)

    def _encrypt_newest_backup(self) -> None:
        """Encrypt the most recent backup folder after a backup completes."""
        passphrase = self.var_encrypt_passphrase.get()
        if len(passphrase) < 8:
            self._append_log("encryption skipped: passphrase too short (min 8 chars)", logging.WARNING)
            return
        if not self._backups:
            self._append_log("encryption skipped: no backups found", logging.WARNING)
            return

        newest = self._backups[0]  # list_backups returns newest first
        backup_path = newest["path"]
        self._append_log(f"encrypting backup: {backup_path.name}", logging.INFO)
        self._status("Encrypting…", "running")

        try:
            from .crypto import encrypt_folder, format_result
            result = encrypt_folder(Path(backup_path), passphrase)
            text = format_result(result, "encryption")
            for line in text.splitlines():
                self._append_log(line, logging.INFO)
            if result["ok"]:
                self._status("Backup encrypted", "ok")
                messagebox.showinfo("Backup encrypted", text, parent=self)
            else:
                self._status("Encryption failed", "error")
                messagebox.showerror("Encryption failed", text, parent=self)
        except Exception as exc:
            self._append_log(f"encryption failed: {exc}", logging.ERROR)
            self._status("Encryption failed", "error")
            messagebox.showerror("Encryption failed", str(exc), parent=self)
        finally:
            self.var_encrypt_passphrase.set("")  # clear passphrase from memory

    def _show_probe_result(self, result: Dict[str, Any]) -> None:
        guilds = result.get("guilds") or []
        lines = [f"Connected as {result.get('user')} (id {result.get('id')})."]
        if guilds:
            lines.append("")
            lines.append("Servers this bot can see — copy the ID next to the one you need:")
            for name, guild_id in guilds[:40]:
                lines.append(f"  {guild_id}   {name}")
            if len(guilds) > 40:
                lines.append(f"  … and {len(guilds) - 40} more")
        else:
            lines.append("")
            lines.append("The bot is not in any server yet — invite it with the OAuth2 URL from the portal.")
        text = "\n".join(lines)
        for line in text.splitlines():
            self._append_log(line, logging.INFO)
        messagebox.showinfo("Connection OK", text, parent=self)
        self._status("Connection OK", "ok")

    def _show_compare_result(self, report: Any) -> None:
        """Display a CompareReport in the log pane and save an HTML report."""
        from .compare import render_text, write_html_report
        from .util import folder_stamp

        self.compare_progress.stop()
        self.compare_progress.configure(mode="determinate")

        # Render text summary into the log pane
        text = render_text(report, verbose=False)
        for line in text.splitlines():
            self._append_log(line, logging.INFO)

        # Save HTML report
        stamp = folder_stamp()
        html_path = Path.cwd() / f"compare-report-{report.mode}-{stamp}.html"
        try:
            write_html_report(report, html_path)
            self._append_log(f"HTML report saved to {html_path}", logging.INFO)
        except OSError as exc:
            self._append_log(f"could not save HTML report: {exc}", logging.WARNING)
            html_path = None

        # Summary dialog
        if report.has_changes:
            summary = (
                f"Found differences:\n\n"
                f"  Entities: {report.total_entity_changes} changes\n"
                f"  Messages: {report.total_message_changes:,} changes\n\n"
                f"Full report saved to:\n{html_path}"
            )
            self.compare_status.configure(text=f"Done — {report.total_entity_changes} entity + {report.total_message_changes:,} message changes")
            self._status("Differences found", "warn")
        else:
            summary = "No differences — both sides are identical."
            self.compare_status.configure(text="Done — no differences")
            self._status("Identical", "ok")

        messagebox.showinfo(f"Compare complete (mode {report.mode})", summary, parent=self)

        # Offer to open the HTML report
        if html_path and html_path.exists():
            if messagebox.askyesno("Open report?", "Open the HTML report in your browser?", parent=self):
                try:
                    os.startfile(str(html_path))  # type: ignore[attr-defined]
                except AttributeError:
                    import webbrowser
                    webbrowser.open(html_path.as_uri())
                except OSError:
                    pass

    def _show_wipe_result(self, result: Any) -> None:
        """Display a WipeResult summary."""
        self.wipe_progress.stop()
        self.wipe_progress.configure(mode="determinate")
        self.wipe_progress.configure(value=100)

        summary = result.summary()
        for line in summary.splitlines():
            self._append_log(line, logging.INFO)

        dry = getattr(result, "dry_run", False)
        total = getattr(result, "total_deleted", 0)
        errors = len(getattr(result, "errors", []))
        if dry:
            self.wipe_status.configure(text=f"Dry run complete — {total} items would be deleted")
            self._status("Dry run complete", "ok")
            messagebox.showinfo("Dry run complete", summary, parent=self)
        elif errors:
            self.wipe_status.configure(text=f"Done with {errors} error(s) — {total} deleted")
            self._status("Completed with errors", "warn")
            messagebox.showwarning("Wipe completed with errors", summary, parent=self)
        else:
            self.wipe_status.configure(text=f"Done — {total} items deleted")
            self._status("Wipe complete", "ok")
            messagebox.showinfo("Wipe complete", summary, parent=self)

    def _show_verify_result(self, result: Dict[str, Any]) -> None:
        """Display a verify_backup result."""
        from .verify import format_verify_result
        self.verify_progress.stop()
        self.verify_progress.configure(mode="determinate")

        text = format_verify_result(result, "Backup")
        for line in text.splitlines():
            self._append_log(line, logging.INFO)

        if result.get("error"):
            self.verify_progress.configure(value=0)
            self.verify_status.configure(text=f"ERROR: {result['error']}")
            self._status("Verification failed", "error")
            messagebox.showerror("Verification error", result["error"], parent=self)
        elif result.get("ok"):
            self.verify_progress.configure(value=100)
            self.verify_status.configure(text=f"PASS — {result.get('checked', 0)} files verified")
            self._status("Verification passed", "ok")
            messagebox.showinfo("Verification passed", text, parent=self)
        else:
            self.verify_progress.configure(value=100)
            missing = len(result.get("missing", []))
            corrupted = len(result.get("corrupted", []))
            self.verify_status.configure(text=f"FAIL — {missing} missing, {corrupted} corrupted")
            self._status("Verification failed", "error")
            messagebox.showwarning("Verification failed", text, parent=self)

    def _show_verify_generate_result(self, result: Dict[str, Any]) -> None:
        """Display a generate_checksums result."""
        self.verify_progress.stop()
        self.verify_progress.configure(mode="determinate")
        self.verify_progress.configure(value=100)

        count = result.get("file_count", 0)
        size = result.get("total_bytes", 0)
        text = f"Checksums generated:\n  Files: {count}\n  Size: {size:,} bytes"
        for line in text.splitlines():
            self._append_log(line, logging.INFO)
        self.verify_status.configure(text=f"Checksums generated — {count} files")
        self._status("Checksums generated", "ok")
        messagebox.showinfo("Checksums generated", text, parent=self)

    # ------------------------------------------------------------------ #
    # progress helpers
    # ------------------------------------------------------------------ #
    def _active_progress(self) -> ttk.Progressbar:
        idx = self.notebook.index("current")
        if idx == 0:
            return self.progress
        if idx == 1:
            return self.restore_progress
        if idx == 3:
            return self.compare_progress
        if idx == 4:
            return self.wipe_progress
        if idx == 5:
            return self.verify_progress
        return self.progress

    def _active_label(self) -> ttk.Label:
        idx = self.notebook.index("current")
        if idx == 0:
            return self.progress_label
        if idx == 1:
            return self.restore_status
        if idx == 3:
            return self.compare_status
        if idx == 4:
            return self.wipe_status
        if idx == 5:
            return self.verify_status
        return self.progress_label

    def _progress(self, percent: Optional[float], text: Optional[str] = None) -> None:
        bar, label = self._active_progress(), self._active_label()
        if percent is None:
            if str(bar["mode"]) != "indeterminate":
                bar.configure(mode="indeterminate")
                bar.start(60)
        else:
            if str(bar["mode"]) == "indeterminate":
                bar.stop()
                bar.configure(mode="determinate")
            bar.configure(value=max(0.0, min(100.0, float(percent))))
        if text:
            label.configure(text=text)

    def _progress_text(self, text: str) -> None:
        self._active_label().configure(text=text)

    def _status(self, text: str, level: str = "idle") -> None:
        self._pill_text = text
        self._pill_state = level
        pills = theme.pills(self.theme_key)
        background, foreground = pills.get(level, pills["idle"])
        # the pill sits in the header row: keep long messages in the status bar only
        short = text if len(text) <= 26 else text[:25].rstrip() + "…"
        self.pill.configure(text=short, bg=background, fg=foreground)
        self.status_text.configure(text=text)
        self.update_idletasks()

    # ------------------------------------------------------------------ #
    # theme / palette
    # ------------------------------------------------------------------ #
    def _on_theme_slider(self, raw: Any) -> None:
        """Slider moved: switch palette. Called by Tk, including during build."""
        try:
            index = int(round(float(raw)))
        except (TypeError, ValueError):
            return
        index = max(0, min(len(theme.ORDER) - 1, index))
        key = theme.ORDER[index]
        if key == self.theme_key or self._theming:
            return
        self._apply_theme(key)
        self._persist_theme()

    def _persist_theme(self) -> None:
        """Save only the palette, leaving unsaved form edits alone."""
        try:
            options = dict(self.prefs.options or {})
            options["theme"] = self.theme_key
            self.prefs.options = options
            appdata.save_prefs(self.prefs)
        except Exception:  # pragma: no cover - a palette must never break the UI
            get_logger().debug("could not persist the theme", exc_info=True)

    def _apply_theme(self, key: object) -> None:
        """Restyle every widget for ``key``; no widget is recreated."""
        self._theming = True
        try:
            self.theme_key = theme.key_of(key)
            pal = theme.get(self.theme_key)

            try:
                theme.style_ttk(self.style, self.theme_key)
            except tk.TclError:  # pragma: no cover - style engine busy
                pass

            self.configure(bg=pal["window"])
            self.log_text.configure(
                bg=pal["log_bg"],
                fg=pal["log_fg"],
                insertbackground=pal["accent"],
                selectbackground=pal["select_bg"],
                selectforeground=pal["select_fg"],
            )
            self.log_text.tag_configure("warn", foreground=pal["warn"])
            self.log_text.tag_configure("error", foreground=pal["error"])
            self.log_text.tag_configure("ok", foreground=pal["ok"])

            for canvas in self._scroll_canvases:
                try:
                    canvas.configure(bg=pal["window"], highlightbackground=pal["window"])
                except tk.TclError:  # pragma: no cover
                    pass
            try:
                self.theme_label.configure(bg=pal["window"], fg=pal["accent"])
            except tk.TclError:  # pragma: no cover
                pass
            try:
                self.theme_scale.configure(
                    bg=pal["window"],
                    fg=pal["muted"],
                    troughcolor=pal["panel_alt"],
                    activebackground=pal["accent"],
                    highlightbackground=pal["window"],
                    highlightcolor=pal["accent"],
                )
            except tk.TclError:  # pragma: no cover
                pass
            try:
                self.theme_label.configure(text=theme.label_of(self.theme_key))
                position = theme.ORDER.index(self.theme_key)
                if int(round(float(self.theme_scale.get()))) != position:
                    self.theme_scale.set(position)
            except (tk.TclError, ValueError):  # pragma: no cover
                pass

            self._status(self._pill_text, self._pill_state)
        finally:
            self._theming = False

    def _set_running(self, running: bool) -> None:
        state = "disabled" if running else "normal"
        for button in (self.btn_backup, self.btn_restore, self.btn_probe, self.btn_preview,
                        self.btn_compare, self.btn_wipe, self.btn_verify, self.btn_verify_gen):
            try:
                button.configure(state=state)
            except tk.TclError:  # pragma: no cover - widget already destroyed
                pass
        self.btn_cancel.configure(state="normal" if running else "disabled")
        if not running:
            for bar in (self.progress, self.restore_progress, self.compare_progress,
                        self.wipe_progress, self.verify_progress):
                try:
                    if str(bar["mode"]) == "indeterminate":
                        bar.stop()
                        bar.configure(mode="determinate")
                except tk.TclError:  # pragma: no cover
                    pass
            self.elapsed_text.configure(text="")

    # ------------------------------------------------------------------ #
    # confirmation bridge (worker thread -> Tk thread)
    # ------------------------------------------------------------------ #
    def _confirm_bridge(self, guild_name: str, need_wipe: bool) -> bool:
        payload = {
            "guild_name": guild_name,
            "need_wipe": bool(need_wipe),
            "event": threading.Event(),
            "result": False,
        }
        self.queue.put({"kind": "confirm", "payload": payload})
        if not payload["event"].wait(timeout=900):
            return False
        return bool(payload["result"])

    def _resolve_confirm(self, payload: Dict[str, Any]) -> None:
        try:
            payload["result"] = self._confirm_dialog(payload.get("guild_name") or "", bool(payload.get("need_wipe")))
        except Exception:  # pragma: no cover
            payload["result"] = False
        finally:
            payload["event"].set()

    def _confirm_dialog(self, guild_name: str, need_wipe: bool) -> bool:
        pal = theme.get(self.theme_key)
        dialog = tk.Toplevel(self)
        dialog.title("Confirm restore")
        dialog.configure(bg=pal["window"])
        dialog.transient(self)
        dialog.resizable(False, False)
        dialog.grab_set()

        frame = ttk.Frame(dialog, padding=16)
        frame.grid(row=0, column=0, sticky="nsew")

        ttk.Label(frame, text="Restore into this server? Check the name carefully.", font=("Segoe UI", 10, "bold")).grid(
            row=0, column=0, sticky="w"
        )
        ttk.Label(frame, text=guild_name, font=("Segoe UI", 12, "bold"), foreground=pal["accent"]).grid(
            row=1, column=0, sticky="w", pady=(4, 12)
        )
        ttk.Label(frame, text="Type the server name to confirm:").grid(row=2, column=0, sticky="w")
        entry = ttk.Entry(frame, width=44)
        entry.grid(row=3, column=0, sticky="ew", pady=(4, 8))
        entry.focus_set()

        wipe_entry: Optional[ttk.Entry] = None
        if need_wipe:
            ttk.Label(
                frame,
                text='This also DELETES the existing channels and roles. Type WIPE to allow it:',
                foreground=pal["error"],
            ).grid(row=4, column=0, sticky="w")
            wipe_entry = ttk.Entry(frame, width=16)
            wipe_entry.grid(row=5, column=0, sticky="w", pady=(4, 8))

        state: Dict[str, bool] = {"ok": False}
        buttons = ttk.Frame(frame)
        buttons.grid(row=6, column=0, sticky="e", pady=(8, 0))

        def submit() -> None:
            if entry.get().strip().casefold() != guild_name.strip().casefold():
                messagebox.showwarning("Name does not match", "Type the server name exactly as shown.", parent=dialog)
                return
            if wipe_entry is not None and wipe_entry.get().strip().upper() != "WIPE":
                messagebox.showwarning("Wipe not confirmed", 'Type WIPE to allow deleting channels and roles.', parent=dialog)
                return
            state["ok"] = True
            dialog.destroy()

        ttk.Button(buttons, text="Cancel", command=dialog.destroy).grid(row=0, column=0, padx=(0, 6))
        ttk.Button(buttons, text="Restore now", style="Accent.TButton", command=submit).grid(row=0, column=1)
        dialog.bind("<Return>", lambda _event: submit())
        dialog.bind("<Escape>", lambda _event: dialog.destroy())

        self.wait_window(dialog)
        return state["ok"]

    def _resolve_wipe_confirm(self, payload: Dict[str, Any]) -> None:
        try:
            payload["result"] = self._wipe_confirm_dialog(payload.get("guild_name") or "")
        except Exception:  # pragma: no cover
            payload["result"] = False
        finally:
            payload["event"].set()

    def _wipe_confirm_dialog(self, guild_name: str) -> bool:
        """Confirmation dialog for wipe — type the server name to confirm."""
        pal = theme.get(self.theme_key)
        dialog = tk.Toplevel(self)
        dialog.title("Confirm wipe")
        dialog.configure(bg=pal["window"])
        dialog.transient(self)
        dialog.resizable(False, False)
        dialog.grab_set()

        frame = ttk.Frame(dialog, padding=16)
        frame.grid(row=0, column=0, sticky="nsew")

        ttk.Label(frame, text="WARNING: This will permanently delete data.", font=("Segoe UI", 10, "bold"), foreground=pal["error"]).grid(
            row=0, column=0, sticky="w"
        )
        ttk.Label(frame, text="Wipe this server? Check the name carefully.", font=("Segoe UI", 10, "bold")).grid(
            row=1, column=0, sticky="w", pady=(4, 0)
        )
        ttk.Label(frame, text=guild_name, font=("Segoe UI", 12, "bold"), foreground=pal["accent"]).grid(
            row=2, column=0, sticky="w", pady=(4, 12)
        )
        ttk.Label(frame, text="Type the server name to confirm:").grid(row=3, column=0, sticky="w")
        entry = ttk.Entry(frame, width=44)
        entry.grid(row=4, column=0, sticky="ew", pady=(4, 8))
        entry.focus_set()

        state: Dict[str, bool] = {"ok": False}
        buttons = ttk.Frame(frame)
        buttons.grid(row=5, column=0, sticky="e", pady=(8, 0))

        def submit() -> None:
            if entry.get().strip().casefold() != guild_name.strip().casefold():
                messagebox.showwarning("Name does not match", "Type the server name exactly as shown.", parent=dialog)
                return
            state["ok"] = True
            dialog.destroy()

        ttk.Button(buttons, text="Cancel", command=dialog.destroy).grid(row=0, column=0, padx=(0, 6))
        ttk.Button(buttons, text="Wipe now", style="Accent.TButton", command=submit).grid(row=0, column=1)
        dialog.bind("<Return>", lambda _event: submit())
        dialog.bind("<Escape>", lambda _event: dialog.destroy())

        self.wait_window(dialog)
        return state["ok"]

    # ------------------------------------------------------------------ #
    # backup
    # ------------------------------------------------------------------ #
    def _start_backup(self) -> None:
        if self.job.running():
            return
        try:
            token = self._require_token()
            guild_id = self._require_guild_id(self.var_source.get(), "source")
            root = self._require_backups_root()
        except ConfigError as exc:
            messagebox.showerror("Cannot start the backup", str(exc), parent=self)
            return

        include = list(DEFAULT_INCLUDE)
        if not self.var_members.get():
            include = [section for section in include if section != "members"]

        # Consent gate: downloading messages or member data requires explicit consent
        downloads_user_data = "messages" in include or "members" in include
        if downloads_user_data and not self.var_consent.get():
            messagebox.showwarning(
                "Consent required",
                "Downloading messages or member data requires consent.\n\n"
                "Tick the checkbox at the top of this tab to confirm you own this "
                "server and all members have consented to having their data downloaded.\n\n"
                "See DISCLAIMER.md for details.",
                parent=self,
            )
            return

        args = jobs.build_backup_args(
            guild_id=guild_id,
            output=str(root),
            backup_dir=None,
            include=include,
            channel_ids=None,
            max_messages=self._int(self.var_max_messages, 0),
            with_reaction_users=bool(self.var_reaction_users.get()),
            media=bool(self.var_media.get()),
            media_concurrency=max(1, self._int(self.var_concurrency, 5)),
            max_attachment_mb=0,
            page_delay=0.25,
            resume=True,
            verbose=bool(self.var_verbose.get()),
        )

        self._save_prefs(silent=True)
        self.notebook.select(self.tab_backup)
        self._append_log(f"starting backup of guild {guild_id} into {root}", logging.INFO)
        self._status("Starting…", "running")
        self._progress(0, "connecting to Discord…")
        try:
            self.job.start_backup(args, token)
            self._set_running(True)
        except jobs.JobError as exc:
            messagebox.showerror("Cannot start the backup", str(exc), parent=self)
            self._set_running(False)

    # ------------------------------------------------------------------ #
    # restore
    # ------------------------------------------------------------------ #
    def _start_restore(self) -> None:
        if self.job.running():
            return
        row = self._selected_backup()
        if row is None:
            messagebox.showerror("No backup selected", "Pick a backup in the list (or use Browse…).", parent=self)
            return
        try:
            token = self._require_token()
            target = self._require_guild_id(self.var_target.get(), "target")
        except ConfigError as exc:
            messagebox.showerror("Cannot start the restore", str(exc), parent=self)
            return

        try:
            backup = BackupDir(row["path"])
        except BackupReadError as exc:
            messagebox.showerror("Backup unreadable", str(exc), parent=self)
            return

        if backup.guild_id and str(backup.guild_id) == str(target):
            messagebox.showerror(
                "Same server",
                "That backup was taken from this very server. Create an empty server and restore into "
                "that one instead.",
                parent=self,
            )
            return

        mode = "full" if self.var_mode.get() == "full" else "structure-only"
        args = jobs.build_restore_args(
            target_guild_id=target,
            mode=mode,
            full=(mode == "full"),
            skip=[],
            wipe=bool(self.var_wipe.get()),
            confirm_wipe=None,
            interactive=False,
            dry_run=False,
            webhooks_per_channel=max(1, min(10, self._int(self.var_webhooks, 1))),
            msg_delay=self._float(self.var_msg_delay, 0.0),
            no_timestamps=not bool(self.var_timestamps.get()),
            replay_reactions=bool(self.var_reactions.get()),
            replay_system=bool(self.var_system.get()),
            exact_hierarchy=bool(self.var_hierarchy.get()),
            apply_everyone_permissions=bool(self.var_everyone.get()),
            keep_webhooks=False,
            verbose=bool(self.var_verbose.get()),
        )

        self._save_prefs(silent=True)
        self.notebook.select(self.tab_restore)
        self._append_log(
            f"restoring {backup.path.name} ({mode}) into guild {target}"
            + (", wiping first" if self.var_wipe.get() else ""),
            logging.INFO,
        )
        self._status("Starting…", "running")
        self._progress(0, "connecting to Discord…")
        try:
            self.job.start_restore(args, token, backup, confirm=self._confirm_bridge)
            self._set_running(True)
        except jobs.JobError as exc:
            messagebox.showerror("Cannot start the restore", str(exc), parent=self)
            self._set_running(False)

    def _preview_backup(self) -> None:
        row = self._selected_backup()
        if row is None:
            messagebox.showinfo("Preview", "Pick a backup first.", parent=self)
            return
        messagebox.showinfo(f"Backup: {row.get('guild_name')}", jobs.backup_details(row), parent=self)

    # ------------------------------------------------------------------ #
    # compare
    # ------------------------------------------------------------------ #
    def _start_compare(self) -> None:
        if self.job.running():
            return

        mode = self.var_compare_mode.get()
        include_messages = bool(self.var_compare_messages.get())
        sample_limit = max(1, self._int(self.var_compare_sample_limit, 5))

        try:
            if mode == "A":
                backup_a = self.var_compare_backup_a.get().strip()
                backup_b = self.var_compare_backup_b.get().strip()
                if not backup_a or not backup_b:
                    raise ConfigError("Pick both backup folders for mode A.")
                self.job.start_compare(
                    mode, backup_a=backup_a, backup_b=backup_b,
                    include_messages=include_messages, sample_limit=sample_limit,
                )
            elif mode in ("B", "C"):
                token = self._require_token()
                backup = self.var_compare_backup.get().strip()
                live_guild = self.var_compare_live_guild.get().strip()
                if not backup:
                    raise ConfigError("Pick a backup folder.")
                if not live_guild:
                    raise ConfigError("Enter the live server ID.")
                self.job.start_compare(
                    mode, token=token, backup=backup,
                    live_guild=live_guild, verify_live=live_guild,
                    include_messages=include_messages, sample_limit=sample_limit,
                )
            elif mode == "D":
                token = self._require_token()
                live_a = self.var_compare_live_a.get().strip()
                live_b = self.var_compare_live_b.get().strip()
                if not live_a or not live_b:
                    raise ConfigError("Enter both server IDs for mode D.")
                self.job.start_compare(
                    mode, token=token, live_a=live_a, live_b=live_b,
                    include_messages=include_messages, sample_limit=sample_limit,
                )
            else:
                raise ConfigError(f"Unknown compare mode: {mode}")
        except ConfigError as exc:
            messagebox.showerror("Cannot start the comparison", str(exc), parent=self)
            return

        self._save_prefs(silent=True)
        self.notebook.select(self.tab_compare)
        self._append_log(f"starting comparison (mode {mode})", logging.INFO)
        self._status("Comparing…", "running")
        self.compare_progress.start(10)
        self.compare_status.configure(text="running comparison…")
        self._set_running(True)

    def _browse_compare_backup(self, var: tk.StringVar) -> None:
        """Pick a backup folder for a compare source field."""
        initial = var.get().strip() or self.var_backups.get().strip() or str(Path.home())
        chosen = filedialog.askdirectory(parent=self, title="Choose a backup folder", initialdir=initial)
        if not chosen:
            return
        path = Path(chosen)
        if (path / "manifest.json").is_file():
            var.set(str(path))
        else:
            candidates = [c for c in path.iterdir() if (c / "manifest.json").is_file()] if path.is_dir() else []
            if candidates:
                var.set(str(sorted(candidates, key=lambda p: p.name)[-1]))
            else:
                messagebox.showerror(
                    "Not a backup folder",
                    "That folder has no manifest.json — pick the dated folder created by a backup.",
                    parent=self,
                )

    def _open_last_compare_report(self) -> None:
        """Open the most recent compare HTML report."""
        import glob
        reports = sorted(
            glob.glob(str(Path.cwd() / "compare-report-*.html")),
            key=lambda p: Path(p).stat().st_mtime if Path(p).exists() else 0,
            reverse=True,
        )
        if not reports:
            messagebox.showinfo("No report", "No compare report found. Run a comparison first.", parent=self)
            return
        try:
            os.startfile(reports[0])  # type: ignore[attr-defined]
        except AttributeError:
            import webbrowser
            webbrowser.open(Path(reports[0]).as_uri())
        except OSError as exc:
            messagebox.showerror("Cannot open the report", str(exc), parent=self)

    # ------------------------------------------------------------------ #
    # wipe
    # ------------------------------------------------------------------ #
    def _start_wipe(self) -> None:
        if self.job.running():
            return
        try:
            token = self._require_token()
            guild_id = self._require_guild_id(self.var_wipe_guild.get(), "wipe target")
        except ConfigError as exc:
            messagebox.showerror("Cannot start the wipe", str(exc), parent=self)
            return

        mode = self.var_wipe_mode.get()
        dry_run = bool(self.var_wipe_dry_run.get())

        # Build custom deletes set
        custom_deletes = None
        if mode == "custom":
            custom_deletes = set()
            if self.var_wipe_del_messages.get():
                custom_deletes.add("messages")
            if self.var_wipe_del_channels.get():
                custom_deletes.add("channels")
            if self.var_wipe_del_categories.get():
                custom_deletes.add("categories")
            if self.var_wipe_del_roles.get():
                custom_deletes.add("roles")
            if self.var_wipe_del_emojis.get():
                custom_deletes.add("emojis")
            if self.var_wipe_del_stickers.get():
                custom_deletes.add("stickers")
            if self.var_wipe_del_webhooks.get():
                custom_deletes.add("webhooks")
            if not custom_deletes:
                messagebox.showerror(
                    "Nothing selected",
                    "Custom mode requires at least one delete target.",
                    parent=self,
                )
                return

        # Consent gate for destructive operations
        if not dry_run and not self.var_consent.get():
            messagebox.showwarning(
                "Consent required",
                "Wiping a server is destructive and requires consent.\n\n"
                "Tick the consent checkbox on the Back up tab first.",
                parent=self,
            )
            return

        args = jobs.build_wipe_args(
            guild_id=guild_id,
            mode=mode,
            custom_deletes=custom_deletes,
            dry_run=dry_run,
            page_delay=self._float(self.var_wipe_delay, 0.5),
        )

        self._save_prefs(silent=True)
        self.notebook.select(self.tab_wipe)
        action = "dry-run wipe" if dry_run else "wipe"
        self._append_log(f"starting {action} of guild {guild_id} (mode: {mode})", logging.INFO)
        self._status("Starting…", "running")
        self.wipe_progress.start(10)
        self.wipe_status.configure(text=f"starting {action}…")
        try:
            self.job.start_wipe(args, token, confirm=self._wipe_confirm_bridge)
            self._set_running(True)
        except jobs.JobError as exc:
            messagebox.showerror("Cannot start the wipe", str(exc), parent=self)
            self._set_running(False)

    def _wipe_confirm_bridge(self, guild_name: str) -> bool:
        """Confirmation dialog for wipe — type the server name."""
        payload = {
            "guild_name": guild_name,
            "event": threading.Event(),
            "result": False,
        }
        self.queue.put({"kind": "wipe_confirm", "payload": payload})
        if not payload["event"].wait(timeout=900):
            return False
        return bool(payload["result"])

    # ------------------------------------------------------------------ #
    # verify
    # ------------------------------------------------------------------ #
    def _start_verify(self) -> None:
        if self.job.running():
            return
        backup_path = self.var_verify_backup.get().strip()
        if not backup_path:
            messagebox.showerror("No backup selected", "Pick a backup folder first.", parent=self)
            return
        if not (Path(backup_path) / "manifest.json").is_file():
            messagebox.showerror(
                "Not a backup folder",
                "That folder has no manifest.json — pick the dated folder created by a backup.",
                parent=self,
            )
            return

        self.notebook.select(self.tab_verify)
        self._append_log(f"verifying backup: {backup_path}", logging.INFO)
        self._status("Verifying…", "running")
        self.verify_progress.start(10)
        self.verify_status.configure(text="verifying checksums…")
        try:
            self.job.start_verify(backup_path, generate=False)
            self._set_running(True)
        except jobs.JobError as exc:
            messagebox.showerror("Cannot start verification", str(exc), parent=self)
            self._set_running(False)

    def _start_verify_generate(self) -> None:
        if self.job.running():
            return
        backup_path = self.var_verify_backup.get().strip()
        if not backup_path:
            messagebox.showerror("No backup selected", "Pick a backup folder first.", parent=self)
            return
        if not (Path(backup_path) / "manifest.json").is_file():
            messagebox.showerror(
                "Not a backup folder",
                "That folder has no manifest.json — pick the dated folder created by a backup.",
                parent=self,
            )
            return

        self.notebook.select(self.tab_verify)
        self._append_log(f"generating checksums for: {backup_path}", logging.INFO)
        self._status("Generating…", "running")
        self.verify_progress.start(10)
        self.verify_status.configure(text="generating checksums…")
        try:
            self.job.start_verify(backup_path, generate=True)
            self._set_running(True)
        except jobs.JobError as exc:
            messagebox.showerror("Cannot generate checksums", str(exc), parent=self)
            self._set_running(False)

    def _browse_verify_backup(self) -> None:
        """Pick a backup folder for the verify tab."""
        initial = self.var_verify_backup.get().strip() or self.var_backups.get().strip() or str(Path.home())
        chosen = filedialog.askdirectory(parent=self, title="Choose a backup folder", initialdir=initial)
        if not chosen:
            return
        path = Path(chosen)
        if (path / "manifest.json").is_file():
            self.var_verify_backup.set(str(path))
        else:
            candidates = [c for c in path.iterdir() if (c / "manifest.json").is_file()] if path.is_dir() else []
            if candidates:
                self.var_verify_backup.set(str(sorted(candidates, key=lambda p: p.name)[-1]))
            else:
                messagebox.showerror(
                    "Not a backup folder",
                    "That folder has no manifest.json — pick the dated folder created by a backup.",
                    parent=self,
                )

    def _cancel(self) -> None:
        if not self.job.running():
            return
        if not messagebox.askyesno(
            "Cancel the running job?",
            "A cancelled backup keeps what it has and resumes next time.\n"
            "A cancelled restore leaves the target server half-built.",
            parent=self,
        ):
            return
        self.job.cancel()

    def _probe(self) -> None:
        if self.job.running():
            return
        try:
            token = self._require_token()
        except ConfigError as exc:
            messagebox.showerror("Cannot test the token", str(exc), parent=self)
            return
        self.notebook.select(self.tab_settings)
        self._append_log("testing the bot token…", logging.INFO)
        self._status("Testing…", "running")
        self._progress(None, "connecting to Discord…")
        try:
            self.job.start_probe(token)
            self._set_running(True)
        except jobs.JobError as exc:
            messagebox.showerror("Cannot test the token", str(exc), parent=self)
            self._set_running(False)

    # ------------------------------------------------------------------ #
    # backups list
    # ------------------------------------------------------------------ #
    def _refresh_backups(self) -> None:
        root = self.var_backups.get().strip() or appdata.default_backups_root()
        try:
            self._backups = jobs.list_backups(root)
        except OSError as exc:
            self._append_log(f"cannot read {root}: {exc}", logging.WARNING)
            self._backups = []

        current = self.var_selected_backup.get()
        self.tree.delete(*self.tree.get_children())
        labels: Dict[str, dict] = {}
        for row in self._backups:
            label = jobs.backup_label(row)
            if label in labels:
                label = f"{label} ({row['name']})"
            labels[label] = row
            self.tree.insert(
                "",
                "end",
                values=(
                    (row.get("created_at") or "")[:16].replace("T", " "),
                    row.get("guild_name") or "?",
                    f"{row['messages']:,}" if isinstance(row.get("messages"), int) else "?",
                    row.get("channels") if isinstance(row.get("channels"), int) else "?",
                    row.get("threads") if isinstance(row.get("threads"), int) else "?",
                    human_bytes(row.get("media_bytes")) if isinstance(row.get("media_bytes"), (int, float)) else "?",
                    row.get("state") or "?",
                ),
            )

        self._backup_labels = labels
        self.combo_backup.configure(values=list(labels))
        if current in labels:
            self.var_selected_backup.set(current)
        elif labels:
            self.var_selected_backup.set(next(iter(labels)))
        else:
            self.var_selected_backup.set("")
        self._update_backup_details()

    def _selected_backup(self) -> Optional[dict]:
        return self._backup_labels.get(self.var_selected_backup.get())

    def _update_backup_details(self) -> None:
        row = self._selected_backup()
        selection = self.tree.selection()
        if row is None and selection:
            index = self.tree.index(selection[0])
            if 0 <= index < len(self._backups):
                row = self._backups[index]
        if row is None:
            self.detail_label.configure(text="No backup selected. Run a backup first, or use Browse…")
            self.tree_details.configure(text="Select a backup to see details.")
            return
        text = jobs.backup_details(row)
        self.detail_label.configure(text=text)
        self.tree_details.configure(text=text.replace("\n", "   ·   "))

    def _use_selected_for_restore(self) -> None:
        selection = self.tree.selection()
        if selection:
            index = self.tree.index(selection[0])
            if 0 <= index < len(self._backups):
                row = self._backups[index]
                for label, candidate in self._backup_labels.items():
                    if candidate["path"] == row["path"]:
                        self.var_selected_backup.set(label)
                        break
        if self._selected_backup() is None:
            messagebox.showinfo("Restore", "Select a backup first.", parent=self)
            return
        self._update_backup_details()
        self.notebook.select(self.tab_restore)
        if not self.var_target.get().strip():
            self._append_log("set the target server ID before starting the restore", logging.INFO)

    # ------------------------------------------------------------------ #
    # settings / dialogs
    # ------------------------------------------------------------------ #
    def _toggle_token(self) -> None:
        self.entry_token.configure(show="" if self.var_show_token.get() else "•")

    def _save_prefs(self, silent: bool = False) -> None:
        prefs = self.prefs
        prefs.remember_token = bool(self.var_remember.get())
        prefs.set_token(self.var_token.get() if prefs.remember_token else "")
        prefs.source_guild_id = self.var_source.get().strip()
        prefs.target_guild_id = self.var_target.get().strip()
        prefs.backups_root = self.var_backups.get().strip()
        prefs.verbose = bool(self.var_verbose.get())
        prefs.consent_acknowledged = bool(self.var_consent.get())
        prefs.options = self._collect_options()
        path = appdata.save_prefs(prefs)
        if not silent:
            self._status(f"Settings saved to {path}", "ok")
            self._append_log(f"settings saved to {path} (token: {appdata.secret.describe()})", logging.INFO)

    def _save_and_report(self) -> None:
        self._save_prefs(silent=False)

    def _require_token(self) -> str:
        try:
            return resolve_token(self.var_token.get())
        except ConfigError as exc:
            raise ConfigError(
                "Paste your bot token in Settings → Bot token.\n\n"
                "Discord Developer Portal → your app → Bot → Reset Token."
            ) from exc

    def _require_guild_id(self, value: str, which: str) -> int:
        text = (value or "").strip()
        if not text:
            raise ConfigError(
                f"Paste the {which} server ID.\n\n"
                "In Discord: Settings → Advanced → Developer Mode, then right-click the server → "
                "Copy Server ID."
            )
        try:
            return resolve_guild_id(text, "SOURCE_GUILD_ID")
        except ConfigError as exc:
            raise ConfigError(f"That {which} server ID does not look right — it should be a long number.") from exc

    def _require_backups_root(self) -> Path:
        raw = self.var_backups.get().strip()
        if not raw:
            raw = appdata.default_backups_root()
            self.var_backups.set(raw)
        path = Path(raw).expanduser()
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise ConfigError(f"cannot use that folder: {exc}") from exc
        return path

    # ------------------------------------------------------------------ #
    # filesystem / browser helpers
    # ------------------------------------------------------------------ #
    def _browse_backups_root(self) -> None:
        initial = self.var_backups.get().strip() or str(Path.home())
        chosen = filedialog.askdirectory(parent=self, title="Choose where backups are stored", initialdir=initial)
        if chosen:
            self.var_backups.set(chosen)
            self._refresh_backups()

    def _browse_backup_folder(self) -> None:
        initial = self.var_backups.get().strip() or str(Path.home())
        chosen = filedialog.askdirectory(parent=self, title="Choose a backup folder", initialdir=initial)
        if not chosen:
            return
        path = Path(chosen)
        if (path / "manifest.json").is_file():
            candidates = [path]
        else:
            candidates = [child for child in path.iterdir() if (child / "manifest.json").is_file()] if path.is_dir() else []
        if not candidates:
            messagebox.showerror(
                "Not a backup folder",
                "That folder has no manifest.json — pick the dated folder created by a backup.",
                parent=self,
            )
            return
        chosen_path = sorted(candidates, key=lambda item: item.name)[-1]
        row = next(
            (item for item in jobs.list_backups(chosen_path.parent) if item["path"] == chosen_path), None
        )
        if row is not None:
            self._backups = jobs.list_backups(chosen_path.parent)
            self._refresh_backups()
            for label, candidate in self._backup_labels.items():
                if candidate["path"] == chosen_path:
                    self.var_selected_backup.set(label)
                    break
            self._update_backup_details()

    def _open_folder(self, path: Path) -> None:
        target = Path(path)
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        try:
            os.startfile(str(target))  # type: ignore[attr-defined]
        except (AttributeError, OSError) as exc:
            messagebox.showerror("Cannot open the folder", f"{target}\n\n{exc}", parent=self)

    def _open_backups_root(self) -> None:
        try:
            self._open_folder(self._require_backups_root())
        except ConfigError as exc:
            messagebox.showerror("Cannot open the folder", str(exc), parent=self)

    def _open_viewer(self) -> None:
        path = appdata.viewer_path()
        if path is None:
            messagebox.showerror(
                "Viewer not found",
                "viewer.html is missing — it must sit next to the app (or be bundled into the build).",
                parent=self,
            )
            return
        try:
            os.startfile(str(path))  # type: ignore[attr-defined]
        except AttributeError:  # non-Windows
            webbrowser.open(path.as_uri())
        except OSError as exc:
            messagebox.showerror("Cannot open the viewer", str(exc), parent=self)
            return
        self._append_log(f"opened the offline viewer: {path}", logging.INFO)
        self._status("In the viewer, click 'Open backup folder' and pick a backup", "ok")

    def _show_help(self) -> None:
        pal = theme.get(self.theme_key)
        dialog = tk.Toplevel(self)
        dialog.title(f"Setup guide - {appdata.APP_NAME}")
        dialog.configure(bg=pal["window"])
        dialog.transient(self)
        dialog.geometry("720x520")
        dialog.grab_set()

        frame = ttk.Frame(dialog, padding=14)
        frame.grid(row=0, column=0, sticky="nsew")
        dialog.rowconfigure(0, weight=1)
        dialog.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        frame.columnconfigure(0, weight=1)

        text = ScrolledText(frame, wrap="word", height=20)
        text.configure(
            bg=pal["log_bg"],
            fg=pal["log_fg"],
            insertbackground=pal["accent"],
            selectbackground=pal["select_bg"],
            selectforeground=pal["select_fg"],
            relief="flat",
            borderwidth=0,
            highlightthickness=1,
            highlightbackground=pal["border"],
            highlightcolor=pal["accent"],
        )
        text.grid(row=0, column=0, columnspan=3, sticky="nsew")
        text.insert(
            "1.0",
            "One-time setup (about five minutes)\n\n"
            "1. Open https://discord.com/developers/applications and click New Application.\n"
            "2. Go to the Bot tab and click Reset Token. Copy the token into Settings → Bot token.\n"
            "3. On the same Bot tab, under Privileged Gateway Intents, enable:\n"
            "      MESSAGE CONTENT INTENT\n"
            "      SERVER MEMBERS INTENT\n"
            "      PRESENCE INTENT\n"
            "4. Open OAuth2 → URL Generator: tick the 'bot' scope, give it Administrator, open the URL\n"
            "   and invite the bot to the server you want to back up (and to the empty server you\n"
            "   want to restore into).\n"
            "5. In Discord: Settings → Advanced → Developer Mode, then right-click a server →\n"
            "   Copy Server ID to fill the ID fields.\n\n"
            "Backing up\n\n"
            "Paste the source server ID, choose a folder, press Start backup. Big servers take a while;\n"
            "the tool pauses between requests on purpose. If you stop it, running the same backup again\n"
            "continues where it left off instead of starting over.\n\n"
            "Restoring\n\n"
            "Use an empty server. Pick a backup, paste the target server ID, choose Structure only (roles,\n"
            "channels, permissions) or Full (also replays messages through webhooks, which keeps the\n"
            "original author names and puts the original UTC timestamp in each message).\n"
            "You will be asked to type the target server's name — nothing is touched until you do.\n\n"
            "What cannot be restored\n\n"
            "Message IDs, reply links, pins and audit-log history do not exist in a rebuilt server.\n"
            "Emoji and sticker slots, private threads and upload limits depend on the target server's\n"
            "Boost level; anything that does not fit is skipped and listed in the report.\n",
        )
        text.configure(state="disabled")

        ttk.Button(frame, text="Open Developer Portal", command=lambda: webbrowser.open("https://discord.com/developers/applications")).grid(
            row=1, column=0, sticky="w", pady=(10, 0)
        )
        ttk.Button(frame, text="Close", style="Accent.TButton", command=dialog.destroy).grid(
            row=1, column=2, sticky="e", pady=(10, 0)
        )

    # ------------------------------------------------------------------ #
    def _on_close(self) -> None:
        if self.job.running():
            if not messagebox.askyesno(
                "A job is still running",
                "Quit anyway? The running job will be cancelled and a partial backup is kept.",
                parent=self,
            ):
                return
            self.job.cancel()
            deadline = time.monotonic() + 10.0
            while self.job.running() and time.monotonic() < deadline:
                self.update()
                time.sleep(0.05)
        try:
            self._save_prefs(silent=True)
        except Exception:  # pragma: no cover
            pass
        if self._log_handler is not None:
            logging.getLogger("dbk").removeHandler(self._log_handler)
        self.destroy()


def main() -> int:
    """Launch the GUI (used by ``gui.py`` and the packaged executable)."""
    app = App()
    app.mainloop()
    return 0
