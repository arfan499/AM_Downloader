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

PALETTES: dict[str, dict[str, str]] = {    "light": {
        "bg": "#eef0f3",
        "fg": "#1f262e",
        "field": "#fbfcfd",
        "accent": "#4a6d8c",
        "select_bg": "#c6d6e4",
        "select_fg": "#161c23",
        "border": "#c3cad2",
        "status_bg": "#e3e6ea",
        "state_active": "#1f262e",
        "state_complete": "#2f6b4f",
        "state_paused": "#7a5a1e",
        "state_failed": "#9b3b34",
        "state_canceled": "#5c6672",
        "state_queued": "#44515f",
    },
    "dark": {
        "bg": "#22262b",
        "fg": "#d6dce3",
        "field": "#2b3037",
        "accent": "#7a9cbe",
        "select_bg": "#3a4a5b",
        "select_fg": "#eef3f8",
        "border": "#39404a",
        "status_bg": "#1b1f24",
        "state_active": "#d6dce3",
        "state_complete": "#7fbf95",
        "state_paused": "#d3ae6a",
        "state_failed": "#e08880",
        "state_canceled": "#98a2ae",
        "state_queued": "#9fb0c2",
    },
}

_FONT_SIZES = {"TkDefaultFont": 10, "TkTextFont": 10, "TkMenuFont": 10,
               "TkHeadingFont": 10, "TkTooltipFont": 10}
#: Keeps copies of created fonts alive; Tk fonts are garbage collected otherwise.
_KEPT_FONTS: list[tkfont.Font] = []
#: Palette of the most recently applied theme, so new windows (dialogs) match it.
_CURRENT: dict[str, str] = PALETTES["light"]
_CURRENT_MODE = "light"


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


def detect_system_mode(default: str = "dark") -> str:
    """Return ``"dark"`` or ``"light"`` from the Windows app-theme preference.

    That is the setting under Settings > Personalisation > Colours ("Choose your default app
    mode"), which is the one that governs app chrome. Anything unexpected (not Windows, no
    key, an odd value) falls back to *default* rather than guessing.
    """
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as key:
            value, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
        return "light" if int(value) == 1 else "dark"
    except Exception:  # pragma: no cover - not Windows, or the key is absent
        return default


def resolve_mode(mode: str) -> str:
    """Turn a settings value (``light``/``dark``/``auto``) into a concrete palette name."""
    mode = (mode or "").strip().lower()
    if mode == "auto":
        return detect_system_mode()
    return mode if mode in PALETTES else "light"


def apply_theme(root: tk.Misc, mode: str = "light") -> Theme:
    """Apply the clam theme, DPI scaling and palette; return the :class:`Theme`."""
    mode = resolve_mode(mode)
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
    style.configure("AboutTitle.TLabel", background=palette["bg"], foreground=palette["fg"],
                    font=heading_font)
    style.configure("Link.TLabel", background=palette["bg"], foreground=palette["accent"])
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
    global _CURRENT, _CURRENT_MODE
    _CURRENT = palette
    _CURRENT_MODE = mode
    _set_titlebar_dark(root, mode == "dark")
    return Theme(scale=scale, mode=mode, palette=palette, base_font=base_font,
                 heading_font=heading_font)


def _set_titlebar_dark(window: tk.Misc, dark: bool) -> None:
    """Ask DWM for a dark title bar (Windows 10 2004+ / 11); harmless elsewhere.

    The title bar is drawn by Windows, so no ttk style reaches it. Attribute 20 is the
    documented one; 19 is what 1809-1909 accepted.
    """
    try:
        import ctypes

        hwnd = ctypes.windll.user32.GetParent(window.winfo_id())
        value = ctypes.c_int(1 if dark else 0)
        for attribute in (20, 19):
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                hwnd, attribute, ctypes.byref(value), ctypes.sizeof(value))
    except Exception:  # pragma: no cover - not Windows, or DWM refused
        pass


def style_window(window: tk.Misc) -> None:
    """Give a plain ``tk.Toplevel`` the current palette's background and title bar.

    ttk widgets take their colours from the global style, but the toplevel itself is a
    classic tk widget: without this, dialogs stay native-light and their dark ttk children
    float on a cream background.
    """
    try:
        window.configure(background=_CURRENT["bg"])
    except tk.TclError:  # pragma: no cover - window already destroyed
        pass
    _set_titlebar_dark(window, _CURRENT_MODE == "dark")


def tag_colors(mode: str = "light") -> dict[str, str]:
    """Map a download state to the Treeview row foreground colour.

    ``"auto"`` must be resolved first: passing it through to ``PALETTES.get`` silently
    returned the light palette, which paints dark text on the dark table (invisible rows).
    """
    palette = PALETTES.get(resolve_mode(mode), PALETTES["light"])
    return {
        "active": palette["state_active"],
        "queued": palette["state_queued"],
        "paused": palette["state_paused"],
        "complete": palette["state_complete"],
        "failed": palette["state_failed"],
        "canceled": palette["state_canceled"],
    }


__all__ = ["PALETTES", "Theme", "apply_theme", "detect_system_mode", "dpi_scale",
           "resolve_mode", "style_window", "tag_colors"]
