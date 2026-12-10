"""Modal "add download" dialog: one URL, or a batch of URLs, one per line.

Validation is pure (``urlutil.split_url``): the OK button stays disabled until the URL (single
mode) is fetchable, or until the multi-line box holds at least one fetchable URL (batch mode).
The dialog owns its widgets and exposes ``result`` once the parent's ``wait_window`` returns;
in batch mode ``result`` carries a ``"urls"`` list instead of ``"url"`` so the window can route
it to :meth:`DownloadController.add_many`.
"""

from __future__ import annotations

import time
import tkinter as tk
from datetime import date, datetime
from tkinter import filedialog, ttk

from amdownloader.app.controller import MAX_BATCH
from amdownloader.app.settings import MAX_CONNS, MIN_CONNS, organise_folder
from amdownloader.fs.naming import filename_from_url
from amdownloader.ui.strings import TEXT
from amdownloader.ui.theme import style_window
from amdownloader.util.hashutil import normalise_digest
from amdownloader.util.urlutil import split_url


def parse_start_at(text: str, now: float | None = None) -> float | None:
    """Turn a "Start at" input into epoch seconds, or None for "start now".

    Accepted: ``YYYY-MM-DD HH:MM``, or ``HH:MM`` (today's local date).  Blank means now.
    A time in the past also means now (the dialog's contract).  Raises ``ValueError``
    with the user-facing message for anything unparseable.  Pure, so tests cover it
    without Tk.
    """
    raw = (text or "").strip()
    if not raw:
        return None
    moment = time.time() if now is None else now
    parsed = None
    for fmt in ("%Y-%m-%d %H:%M", "%H:%M"):
        try:
            parsed = datetime.strptime(raw, fmt)
            break
        except ValueError:
            continue
    if parsed is None:
        raise ValueError(TEXT["add_start_at_bad"])
    if fmt == "%H:%M":
        parsed = datetime.combine(date.today(), parsed.time())
    epoch = parsed.timestamp()
    # Past (or exactly now) means start now: the contract, and never a silently-passed date.
    return epoch if epoch > moment else None


def parse_url_block(text: str) -> tuple[list[str], list[tuple[str, str]], bool]:
    """Split a pasted block into ``(urls, skipped, truncated)``.

    ``urls`` are the usable http(s) lines in file order, capped at ``MAX_BATCH``;
    ``skipped`` pairs each rejected line with its reason; ``truncated`` says whether lines
    were dropped by the cap.  Blank lines are ignored, not errors.  Pure, so tests and the
    dialog share exactly the same rules.
    """
    urls: list[str] = []
    skipped: list[tuple[str, str]] = []
    truncated = False
    for line in (text or "").splitlines():
        candidate = line.strip()
        if not candidate:
            continue
        try:
            split_url(candidate)
        except ValueError as exc:
            skipped.append((candidate, str(exc)))
            continue
        if len(urls) >= MAX_BATCH:
            truncated = True
            continue
        urls.append(candidate)
    return urls, skipped, truncated


class AddDialog:
    """A modal toplevel; ``result`` is ``None`` until OK is pressed."""

    def __init__(self, parent: tk.Misc, default_folder: str = "",
                 max_conns: int = 8, initial_url: str = "",
                 auto_organise: bool = False) -> None:
        self.result: dict[str, object] | None = None
        self._auto_organise = bool(auto_organise)
        self.window = tk.Toplevel(parent)
        style_window(self.window)
        self.window.title(TEXT["add_title"])
        self.window.transient(parent)
        self.window.resizable(False, False)
        self.window.protocol("WM_DELETE_WINDOW", self._on_cancel)
        self.window.columnconfigure(1, weight=1)

        self._url_var = tk.StringVar(master=self.window, value=initial_url)
        self._multi_var = tk.BooleanVar(master=self.window, value=False)
        self._filename_var = tk.StringVar(master=self.window)
        self._folder_var = tk.StringVar(master=self.window, value=default_folder)
        self._conns_var = tk.StringVar(master=self.window, value=str(max_conns))
        self._start_var = tk.StringVar(master=self.window)
        self._sha_var = tk.StringVar(master=self.window)
        self._error_var = tk.StringVar(master=self.window)

        ttk.Label(self.window, text=TEXT["add_url"]).grid(
            row=0, column=0, sticky="w", padx=10, pady=(10, 2))
        url_entry = ttk.Entry(self.window, textvariable=self._url_var, width=52)
        url_entry.grid(row=0, column=1, columnspan=2, sticky="ew", padx=(0, 10), pady=(10, 2))
        self._url_entry = url_entry
        self._url_hint = ttk.Label(self.window, text=TEXT["add_url_hint"])
        self._url_hint.grid(row=1, column=1, columnspan=2, sticky="w", padx=(0, 10))

        self._multi_check = ttk.Checkbutton(
            self.window, text=TEXT["add_multi_toggle"], variable=self._multi_var,
            command=self._toggle_multi)
        self._multi_check.grid(row=2, column=1, columnspan=2, sticky="w",
                               padx=(0, 10), pady=(6, 0))
        self._urls_text = tk.Text(self.window, width=52, height=9, wrap="none")
        self._urls_text.grid(row=3, column=1, columnspan=2, sticky="nsew",
                             padx=(0, 10), pady=(4, 0))
        self._multi_hint = ttk.Label(self.window, text=TEXT["add_multi_hint"])
        self._multi_hint.grid(row=4, column=1, columnspan=2, sticky="w", padx=(0, 10))
        # A newline inside the box must stay a newline: intercept Return before the
        # toplevel binding that submits the dialog.
        self._urls_text.bind("<Return>", self._insert_newline)
        self._urls_text.grid_remove()
        self._multi_hint.grid_remove()

        self._filename_label = ttk.Label(self.window, text=TEXT["add_filename"])
        self._filename_label.grid(row=5, column=0, sticky="w", padx=10, pady=(8, 2))
        self._filename_entry = ttk.Entry(self.window, textvariable=self._filename_var)
        self._filename_entry.grid(row=5, column=1, columnspan=2, sticky="ew",
                                  padx=(0, 10), pady=(8, 2))
        self._filename_hint = ttk.Label(self.window, text=TEXT["add_filename_hint"])
        self._filename_hint.grid(row=6, column=1, columnspan=2, sticky="w", padx=(0, 10))

        ttk.Label(self.window, text=TEXT["add_folder"]).grid(
            row=7, column=0, sticky="w", padx=10, pady=(8, 2))
        ttk.Entry(self.window, textvariable=self._folder_var).grid(
            row=7, column=1, sticky="ew", pady=(8, 2))
        ttk.Button(self.window, text=TEXT["add_browse"], command=self._browse).grid(
            row=7, column=2, padx=(6, 10), pady=(8, 2))

        ttk.Label(self.window, text=TEXT["add_conns"]).grid(
            row=8, column=0, sticky="w", padx=10, pady=(8, 2))
        ttk.Spinbox(self.window, from_=MIN_CONNS, to=MAX_CONNS, width=6,
                    textvariable=self._conns_var).grid(
            row=8, column=1, sticky="w", pady=(8, 2))

        # "Start at" (feature): blank = now; unparseable blocks OK with an inline message.
        ttk.Label(self.window, text=TEXT["add_start_at"]).grid(
            row=9, column=0, sticky="w", padx=10, pady=(8, 2))
        start_entry = ttk.Entry(self.window, textvariable=self._start_var, width=22)
        start_entry.grid(row=9, column=1, sticky="w", pady=(8, 2))
        ttk.Label(self.window, text=TEXT["add_start_at_hint"]).grid(
            row=9, column=2, sticky="w", padx=(8, 10), pady=(8, 2))

        # Expected SHA-256 (feature: checksum verification).  Blank = no verification; a
        # malformed value blocks OK with an inline message (the dialog stays open).  Hidden
        # in batch mode: one digest for many URLs is meaningless.
        self._sha_label = ttk.Label(self.window, text=TEXT["add_expected_sha"])
        self._sha_label.grid(row=10, column=0, sticky="w", padx=10, pady=(8, 2))
        sha_entry = ttk.Entry(self.window, textvariable=self._sha_var, width=40)
        sha_entry.grid(row=10, column=1, sticky="ew", padx=(0, 10), pady=(8, 2))
        self._sha_entry = sha_entry
        self._sha_hint = ttk.Label(self.window, text=TEXT["add_expected_hint"])
        self._sha_hint.grid(row=10, column=2, sticky="w", padx=(8, 10), pady=(8, 2))

        # Auto-organise hint: where THIS file will land, single mode only (a batch mixes
        # categories, so one folder would be a lie).
        self._organise_hint = ttk.Label(self.window, text="", wraplength=380)
        if self._auto_organise:
            self._organise_hint.grid(row=11, column=0, columnspan=3, sticky="w",
                                     padx=10, pady=(8, 0))

        self._error_label = ttk.Label(self.window, textvariable=self._error_var,
                                      foreground="#b3261e", wraplength=380)
        self._error_label.grid(row=12, column=0, columnspan=3, sticky="w",
                               padx=10, pady=(8, 0))

        buttons = ttk.Frame(self.window)
        buttons.grid(row=13, column=0, columnspan=3, sticky="e", padx=10, pady=(12, 10))
        self._ok_button = ttk.Button(buttons, text=TEXT["add_ok"], command=self._on_ok)
        self._ok_button.grid(row=0, column=0, padx=(0, 6))
        ttk.Button(buttons, text=TEXT["add_cancel"], command=self._on_cancel).grid(
            row=0, column=1)

        self._url_var.trace_add("write", lambda *_args: (self._validate(),
                                                         self._refresh_organise_hint()))
        self._filename_var.trace_add("write", lambda *_args: self._refresh_organise_hint())
        self._folder_var.trace_add("write", lambda *_args: self._refresh_organise_hint())
        self._urls_text.bind("<<Modified>>", lambda *_args: self._validate_from_text())
        self.window.bind("<Return>", lambda _event: self._on_ok())
        self.window.bind("<Escape>", lambda _event: self._on_cancel())
        self._validate()
        self.window.grab_set()
        url_entry.focus_set()

    # -- batch mode ----------------------------------------------------------

    def _toggle_multi(self) -> None:
        """Swap the single URL entry for the multi-line box (and the ignored name field)."""
        if self._multi_var.get():
            self._url_entry.grid_remove()
            self._url_hint.grid_remove()
            self._filename_label.grid_remove()
            self._filename_entry.grid_remove()
            self._filename_hint.grid_remove()
            # One expected digest cannot cover a batch of different files.
            self._sha_label.grid_remove()
            self._sha_entry.grid_remove()
            self._sha_hint.grid_remove()
            self._urls_text.grid()
            self._multi_hint.grid()
            self._urls_text.focus_set()
            # Seed the box with whatever was typed in the single field.
            seed = self._url_var.get().strip()
            if seed and not self._urls_text.get("1.0", "end").strip():
                self._urls_text.insert("1.0", seed)
        else:
            first, _ = parse_url_block(self._urls_text.get("1.0", "end"))
            self._urls_text.grid_remove()
            self._multi_hint.grid_remove()
            self._url_entry.grid()
            self._url_hint.grid()
            self._filename_label.grid()
            self._filename_entry.grid()
            self._filename_hint.grid()
            self._sha_label.grid()
            self._sha_entry.grid()
            self._sha_hint.grid()
            if first and not self._url_var.get().strip():
                self._url_var.set(first[0])
        self._refresh_organise_hint()
        self._validate()

    def _refresh_organise_hint(self) -> None:
        """Show where auto-organise will file THIS single download (blank when unknown)."""
        if not self._auto_organise or self._multi_var.get():
            self._organise_hint.configure(text="")
            return
        url, error = self._validate()
        folder = self._folder_var.get().strip()
        if error or not url or not folder:
            self._organise_hint.configure(text="")
            return
        name = self._filename_var.get().strip() or filename_from_url(url)
        self._organise_hint.configure(
            text=TEXT["add_organise_hint"].format(folder=organise_folder(name, folder, True)))

    def _insert_newline(self, _event: object) -> str:
        self._urls_text.insert(tk.INSERT, "\n")
        return "break"  # never submit the dialog from inside the box

    # -- validation ----------------------------------------------------------

    def _validate(self) -> tuple[str | None, str | None]:
        """Return ``(url, error)``; error is a user-facing message for the label."""
        if self._multi_var.get():
            return None, None  # batch validity lives in _validate_from_text()
        text = self._url_var.get().strip()
        if not text:
            return None, None
        try:
            split_url(text)
        except ValueError as exc:
            message = str(exc)
            if "scheme" in message:
                return None, TEXT["add_error_scheme"]
            if "host" in message:
                return None, TEXT["add_error_host"]
            return None, message
        return text, None

    def _validate_from_text(self) -> bool:
        """Enable OK only while the box holds at least one usable URL."""
        raw = self._urls_text.get("1.0", "end")
        # Reset first: with the flag left raised, the next keystroke would never fire
        # <<Modified>> again and the OK state would freeze.
        self._urls_text.edit_modified(False)
        urls, _skipped, truncated = parse_url_block(raw)
        if not urls:
            self._error_var.set(TEXT["add_batch_empty"] if raw.strip() else "")
            self._ok_button.state(["disabled"])
            return False
        self._error_var.set(TEXT["add_batch_too_many"].format(max=MAX_BATCH)
                            if truncated else "")
        self._ok_button.state(["!disabled"])
        return True

    def _valid(self) -> bool:
        if self._multi_var.get():
            return self._validate_from_text()
        url, error = self._validate()
        self._error_var.set(error or "")
        if url is None:
            self._ok_button.state(["disabled"])
            return False
        self._ok_button.state(["!disabled"])
        return True

    # -- actions -------------------------------------------------------------

    def _browse(self) -> None:
        chosen = filedialog.askdirectory(parent=self.window,
                                         initialdir=self._folder_var.get() or None)
        if chosen:
            self._folder_var.set(chosen)

    def _on_ok(self) -> None:
        if not self._valid():
            return
        folder = self._folder_var.get().strip()
        if not folder:
            self._error_var.set(TEXT["add_error_folder"])
            return
        try:
            conns = max(MIN_CONNS, min(MAX_CONNS, int(self._conns_var.get())))
        except ValueError:
            conns = MAX_CONNS
        try:
            start_at = parse_start_at(self._start_var.get())
        except ValueError as exc:
            self._error_var.set(str(exc))
            return  # unparseable time: block OK, say why, keep the dialog open
        if self._multi_var.get():
            urls, _skipped, _truncated = parse_url_block(self._urls_text.get("1.0", "end"))
            self.result = {
                "urls": urls,
                "folder": folder,
                "filename": None,
                "conns": conns,
                "start_at": start_at,
            }
        else:
            # Feature: checksum verification.  Blank = None (no verification); a malformed
            # digest blocks OK with an inline message and keeps the dialog open, because
            # quietly dropping a mistyped checksum would promise a verification that never
            # runs.  normalise_digest also accepts "sha256:..." tags and sha256sum lines.
            digest: str | None = None
            raw_sha = self._sha_var.get().strip()
            if raw_sha:
                try:
                    digest = normalise_digest(raw_sha)
                except ValueError:
                    self._error_var.set(TEXT["add_expected_bad"])
                    return
            url, _ = self._validate()
            self.result = {
                "url": url,
                "folder": folder,
                "filename": self._filename_var.get().strip() or None,
                "conns": conns,
                "start_at": start_at,
                "expected_sha256": digest,
            }
        self._destroy()

    def _on_cancel(self) -> None:
        self.result = None
        self._destroy()

    def _destroy(self) -> None:
        try:
            self.window.grab_release()
        except tk.TclError:  # pragma: no cover - window already gone
            pass
        self.window.destroy()


__all__ = ["AddDialog", "parse_start_at", "parse_url_block"]
