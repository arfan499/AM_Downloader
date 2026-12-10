"""Confirm-removal dialog: untrack from the list, optionally deleting the files too.

The dialog never decides what gets deleted: it only collects the user's choice and the
controller re-derives every path from the record's own stored fields.  The on-disk probe
here exists purely so the checkbox can tell the truth (greyed out when nothing for these
downloads is on disk), never to pick paths.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Iterable, Sequence

import tkinter as tk
from tkinter import ttk

from amdownloader.app.controller import DownloadView
from amdownloader.ui.strings import TEXT
from amdownloader.ui.theme import style_window
from amdownloader.util.paths import part_path


@dataclass(frozen=True, slots=True)
class RemoveTarget:
    """One row about to be removed, plus whether its file is visible on disk."""

    download_id: str
    name: str
    on_disk: bool


def summarise_targets(views: Iterable[DownloadView | None]) -> list[RemoveTarget]:
    """Turn snapshot rows into dialog targets.  Pure (no Tk), so tests cover it directly.

    A target counts as on disk when the final file or the derived part file exists.
    """
    targets: list[RemoveTarget] = []
    for view in views:
        if view is None:
            continue
        path = str(view.path or "")
        on_disk = False
        if path:
            try:
                on_disk = (os.path.lexists(path)
                           or os.path.lexists(os.fspath(part_path(path))))
            except OSError:  # an unusable path simply counts as "not on disk"
                on_disk = False
        targets.append(RemoveTarget(download_id=view.id,
                                    name=view.name or path or view.id,
                                    on_disk=on_disk))
    return targets


class RemoveDialog:
    """A modal toplevel; ``result`` is ``None`` until Remove is pressed.

    On confirmation ``result`` is ``{"delete_files": bool}``.  Escape and the window
    close button mean cancel: no choice is recorded and the caller does nothing.
    """

    def __init__(self, parent: tk.Misc, targets: Sequence[RemoveTarget]) -> None:
        self.result: dict[str, object] | None = None
        self._targets = list(targets)
        self.window = tk.Toplevel(parent)
        style_window(self.window)
        self.window.title(TEXT["remove_title"])
        self.window.transient(parent)
        self.window.resizable(False, False)
        self.window.protocol("WM_DELETE_WINDOW", self._on_cancel)
        self.window.columnconfigure(0, weight=1)

        count = len(self._targets)
        if count == 1:
            prompt = TEXT["remove_prompt_single"].format(name=self._targets[0].name)
        else:
            prompt = TEXT["remove_prompt_many"].format(count=count)
        ttk.Label(self.window, text=prompt).grid(
            row=0, column=0, sticky="w", padx=12, pady=(12, 4))

        self._delete_var = tk.BooleanVar(master=self.window, value=False)
        check = ttk.Checkbutton(self.window, text=TEXT["remove_delete_files"],
                                variable=self._delete_var)
        check.grid(row=1, column=0, sticky="w", padx=12, pady=(2, 0))
        self._delete_check = check
        if not any(target.on_disk for target in self._targets):
            check.configure(state="disabled")
            ttk.Label(self.window, text=TEXT["remove_no_files"]).grid(
                row=2, column=0, sticky="w", padx=12, pady=(2, 0))

        buttons = ttk.Frame(self.window)
        buttons.grid(row=3, column=0, sticky="e", padx=12, pady=(12, 12))
        cancel = ttk.Button(buttons, text=TEXT["remove_cancel"], command=self._on_cancel)
        cancel.grid(row=0, column=0, padx=(0, 6))
        ok = ttk.Button(buttons, text=TEXT["remove_ok"], command=self._on_ok)
        ok.grid(row=0, column=1)

        self.window.bind("<Escape>", lambda _event: self._on_cancel())
        self.window.grab_set()
        ok.focus_set()

    # -- results -----------------------------------------------------------

    def _on_ok(self) -> None:
        delete_files = bool(self._delete_var.get()) and str(
            self._delete_check.cget("state")) != "disabled"
        self.result = {"delete_files": delete_files}
        self.window.destroy()

    def _on_cancel(self) -> None:
        self.result = None
        self.window.destroy()
