"""ttk theme (``clam``) and DPI scaling.

``clam`` is chosen because the native ``vista`` theme cannot be recoloured, so a dark
palette would be impossible.  Scaling is derived from the real display DPI
(``winfo_fpixels('1i') / 96``) and applied both to ``tk scaling`` and to pixel sizes that
Tk does not scale itself (Treeview row height, fixed widths).
"""

from __future__ import annotations

import tkinter as tk
from dataclasses import dataclass
from tkinter import font as tkfont
from tkinter import ttk

PALETTES: dict[str, dict[str, str]] = {
    "light": {
        "bg": "#f2f4f7",
        "fg": "#1c2530",
        "field": "#ffffff",
        "accent": "#2f6fd0",
        "select_bg": "#cfe2ff",
        "select_fg": "#101820",
        "border": "#c9d2dc",
        "status_bg": "#e6eaf0",
        "state_active": "#1c2530",
        "state_complete": "#1d7a3c",
        "state_paused": "#8a5b00",
        "state_failed": "#b3261e",
        "state_canceled": "#5f6b7a",
        "state_queued": "#44556a",
    },
    "dark": {
        "bg": "#1f242b",
        "fg": "#e6ebf2",
        "field": "#2a313a",
        "accent": "#5b9bff",
        "select_bg": "#35506f",
        "select_fg": "#f4f8ff",
        "border": "#3a434e",
        "status_bg": "#171b21",
        "state_active": "#e6ebf2",
        "state_complete": "#5ed07e",
        "state_paused": "#e2b45a",
        "state_failed": "#ff6b60",
        "state_canceled": "#9aa6b4",
        "state_queued": "#9fb3c8",
    },
}

_FONT_SIZES = {"TkDefaultFont": 10, "TkTextFont": 10, "TkMenuFont": 10,
               "TkHeadingFont": 10, "TkTooltipFont": 10}
#: Keeps copies of created fonts alive; Tk fonts are garbage collected otherwise.
_KEPT_FONTS: list[tkfont.Font] = []


@dataclass(frozen=True, slots=True)
class Theme:
    """What the widgets need to know after the theme is applied."""

    scale: float
    mode: str
    palette: dict[str, str]
    base_font: tkfont.Font
    heading_font: tkfont.Font

    def px(self, value: float) -> int:
        """Scale a pixel value for the current display DPI."""
        return int(round(value * self.scale))


def dpi_scale(root: tk.Misc) -> float:
    """Return the display scale factor (1.0 at 100 %, 1.5 at 150 %)."""
    try:
        pixels = float(root.winfo_fpixels("1i"))
    except (tk.TclError, ValueError):
        return 1.0
    return max(1.0, round(pixels / 96.0, 2))


def apply_theme(root: tk.Misc, mode: str = "light") -> Theme:
    """Apply the clam theme, DPI scaling and palette; return the :class:`Theme`."""
    mode = mode if mode in PALETTES else "light"
    palette = PALETTES[mode]
    scale = dpi_scale(root)
    try:
        root.tk.call("tk", "scaling", scale * 96.0 / 72.0)
    except tk.TclError:  # pragma: no cover - Tk always supports this call
        pass

    base_font = tkfont.nametofont("TkDefaultFont")
    for name, size in _FONT_SIZES.items():
        try:
            tkfont.nametofont(name).configure(size=size)
        except tk.TclError:  # pragma: no cover - font always exists
            continue
    heading_font = base_font.copy()
    heading_font.configure(weight="bold")
    _KEPT_FONTS.append(heading_font)

    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except tk.TclError:  # pragma: no cover - clam ships with Tk
        pass

    # ttk widgets cover most of the window, but not all of it: the root's own background
    # shows through padding and in any plain tk widget, and stays light without this.
    try:
        root.configure(background=palette["bg"])
    except tk.TclError:  # pragma: no cover - headless Tk
        pass

    style.configure(".", background=palette["bg"], foreground=palette["fg"],
                    font=base_font, borderwidth=0, focuscolor=palette["accent"])
    style.configure("TFrame", background=palette["bg"])
    style.configure("TLabel", background=palette["bg"], foreground=palette["fg"])
    style.configure("TButton", padding=(scale * 8, scale * 3))
    style.configure("TEntry", fieldbackground=palette["field"], foreground=palette["fg"],
                    insertcolor=palette["fg"])
    style.configure("TSpinbox", fieldbackground=palette["field"], foreground=palette["fg"],
                    arrowcolor=palette["fg"])
    style.configure("TCombobox", fieldbackground=palette["field"], foreground=palette["fg"])
    style.configure("TCheckbutton", background=palette["bg"], foreground=palette["fg"])
    style.configure("TLabelframe", background=palette["bg"], bordercolor=palette["border"])
    style.configure("TLabelframe.Label", background=palette["bg"], foreground=palette["fg"],
                    font=heading_font)
    style.configure("Treeview", background=palette["field"], fieldbackground=palette["field"],
                    foreground=palette["fg"], bordercolor=palette["border"],
                    rowheight=int(round(24 * scale)), font=base_font)
    style.configure("Treeview.Heading", background=palette["status_bg"],
                    foreground=palette["fg"], font=heading_font,
                    padding=(scale * 4, scale * 2))
    style.map("Treeview", background=[("selected", palette["select_bg"])],
              foreground=[("selected", palette["select_fg"])])
    style.map("Treeview.Heading", background=[("active", palette["bg"])])
    style.configure("Status.TLabel", background=palette["status_bg"],
                    foreground=palette["fg"], padding=(scale * 8, scale * 4))
    style.configure("Toolbar.TFrame", background=palette["bg"])
    style.configure("TButton", background=palette["field"], foreground=palette["fg"],
                    bordercolor=palette["border"], lightcolor=palette["field"],
                    darkcolor=palette["border"])
    style.map("TButton",
              background=[("disabled", palette["bg"]), ("pressed", palette["select_bg"]),
                          ("active", palette["select_bg"])],
              foreground=[("disabled", palette["state_canceled"]),
                          ("active", palette["select_fg"])])
    for orient in ("Vertical", "Horizontal"):
        style.configure(f"{orient}.TScrollbar",
                        background=palette["field"], troughcolor=palette["bg"],
                        bordercolor=palette["border"], arrowcolor=palette["fg"],
                        lightcolor=palette["field"], darkcolor=palette["border"])
        style.map(f"{orient}.TScrollbar",
                  background=[("active", palette["select_bg"])],
                  arrowcolor=[("active", palette["select_fg"])])
    style.configure("TCombobox", fieldbackground=palette["field"], background=palette["field"],
                    foreground=palette["fg"], arrowcolor=palette["fg"])
    style.map("TCombobox",
              fieldbackground=[("readonly", palette["field"])],
              foreground=[("readonly", palette["fg"])])
    try:
        root.option_add("*TCombobox*Listbox.background", palette["field"])
        root.option_add("*TCombobox*Listbox.foreground", palette["fg"])
        root.option_add("*TCombobox*Listbox.selectBackground", palette["select_bg"])
        root.option_add("*TCombobox*Listbox.selectForeground", palette["select_fg"])
    except tk.TclError:  # pragma: no cover - headless Tk
        pass
    style.configure("Progressbar.Horizontal.TProgressbar", background=palette["accent"],
                    troughcolor=palette["field"], bordercolor=palette["border"])
    return Theme(scale=scale, mode=mode, palette=palette, base_font=base_font,
                 heading_font=heading_font)


def tag_colors(mode: str = "light") -> dict[str, str]:
    """Map a download state to the Treeview row foreground colour."""
    palette = PALETTES.get(mode, PALETTES["light"])
    return {
        "active": palette["state_active"],
        "queued": palette["state_queued"],
        "paused": palette["state_paused"],
        "complete": palette["state_complete"],
        "failed": palette["state_failed"],
        "canceled": palette["state_canceled"],
    }


__all__ = ["PALETTES", "Theme", "apply_theme", "dpi_scale", "tag_colors"]
