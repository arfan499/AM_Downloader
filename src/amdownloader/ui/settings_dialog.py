"""Modal settings dialog backed by :mod:`amdownloader.app.settings`.

The dialog never writes to disk itself; it returns a new :class:`Settings` in ``result``
and the window saves it, so persistence stays in one place.

The proxy section builds the two persisted fields (:attr:`Settings.proxy`, which never holds a
password, and :attr:`Settings.proxy_password`) from three modes: automatic, direct and manual.
The manual fields are validated through :mod:`amdownloader.util.proxy`, the single owner of
proxy syntax, and the "Test connection" button dials the proxy on a worker thread whose result
is handed back to Tk through a queue the dialog polls - never through ``widget.after``.
"""

from __future__ import annotations

import queue
import socket
import threading
import time
import tkinter as tk
import urllib.parse
from tkinter import filedialog, ttk

from amdownloader.app.settings import (
    MAX_CONCURRENT,
    MAX_CONNS,
    MAX_HOST_PROFILES,
    MAX_SPEED_KBPS,
    MIN_CONCURRENT,
    MIN_CONNS,
    THEMES,
    Settings,
    valid_profile_host,
)
from amdownloader.ui.strings import TEXT
from amdownloader.ui.theme import resolve_mode, style_window
from amdownloader.util import proxy as proxy_util

#: Combobox label -> settings value.  "Auto" means "follow the Windows app theme".
THEME_LABELS = {
    "light": "Light",
    "dark": "Dark",
    "auto": "Auto (follow Windows)",
}
THEME_VALUES = {label: value for value, label in THEME_LABELS.items()}

#: Combobox label -> queue-finish action, in the order the user sees them. Same idiom as
#: THEME_LABELS: the stored value is the lowercase setting, the label is the visible string.
QUEUE_LABELS = {
    "nothing": TEXT["queue_action_nothing"],
    "sleep": TEXT["queue_action_sleep"],
    "shutdown": TEXT["queue_action_shutdown"],
    "quit": TEXT["queue_action_quit"],
}
QUEUE_VALUES = {label: value for value, label in QUEUE_LABELS.items()}

#: The three proxy modes the dialog offers; they map onto the two persisted fields.
PROXY_AUTO = "auto"
PROXY_DIRECT = "direct"
PROXY_MANUAL = "manual"
PROXY_MODES = (PROXY_AUTO, PROXY_DIRECT, PROXY_MANUAL)
PROXY_MODE_LABELS = {
    PROXY_AUTO: "settings_proxy_auto",
    PROXY_DIRECT: "settings_proxy_direct",
    PROXY_MANUAL: "settings_proxy_manual",
}

#: Combobox label -> proxy kind, in the order the user sees them.  Same idiom as THEME_LABELS.
PROXY_TYPE_LABELS = {
    "http": "HTTP",
    "https": "HTTPS",
    "socks4": "SOCKS4",
    "socks4a": "SOCKS4a",
    "socks5": "SOCKS5",
}
PROXY_TYPE_VALUES = {label: value for value, label in PROXY_TYPE_LABELS.items()}

#: Seconds a "Test connection" probe waits for the proxy to answer.
PROXY_TEST_TIMEOUT = 6.0
#: Extra seconds the dialog tolerates a probe thread that never returns before it re-enables
#: the button. A hung "Testing..." line must not outlive the socket timeout by much.
PROXY_TEST_GRACE = 2.0
#: How long the failure reason shown under the Test button may get.
_MAX_REASON_CHARS = 160


# ------------------------------------------------------------------ proxy reachability probe

def _recv_fixed(sock: socket.socket, count: int, kind: str) -> bytes:
    """Read *count* bytes of handshake, translating every socket fault into a ProxyError."""
    chunks: list[bytes] = []
    remaining = count
    while remaining > 0:
        try:
            part = sock.recv(remaining)
        except (socket.timeout, TimeoutError) as exc:
            raise proxy_util.ProxyError("the proxy stopped answering the greeting",
                                        kind=kind, phase="handshake") from exc
        except OSError as exc:
            raise proxy_util.ProxyError(f"the proxy reset the connection: {exc}",
                                        kind=kind, phase="handshake") from exc
        if not part:
            raise proxy_util.ProxyError("the proxy closed the connection without answering",
                                        kind=kind, phase="handshake")
        chunks.append(part)
        remaining -= len(part)
    return b"".join(chunks)


def _socks5_greeting_probe(sock: socket.socket, endpoint: proxy_util.ProxyEndpoint) -> bool:
    """Send the SOCKS5 method selection and read the reply.

    Returns True when the proxy answered cleanly, False when it answered but insisted on
    username/password authentication we were not asked to complete here.  Only the method list
    goes on the wire - never a credential - so this can be run from the settings dialog without
    exposing the password beyond the handshake that already happens in
    :func:`amdownloader.util.proxy.open_tunnel`.
    """
    methods = bytearray([0x00])
    if endpoint.username:
        methods.append(0x02)
    try:
        sock.sendall(bytes([0x05, len(methods)]) + bytes(methods))
        reply = _recv_fixed(sock, 2, endpoint.kind)
    except (socket.timeout, TimeoutError) as exc:
        raise proxy_util.ProxyError("the proxy stopped answering the greeting",
                                    kind=endpoint.kind, phase="handshake") from exc
    except OSError as exc:
        raise proxy_util.ProxyError(f"the proxy reset the connection: {exc}",
                                    kind=endpoint.kind, phase="handshake") from exc
    version, chosen = reply[0], reply[1]
    if version != 0x05:
        raise proxy_util.ProxyError("that server did not answer as a SOCKS5 proxy",
                                    kind=endpoint.kind, phase="handshake")
    if chosen == 0xFF:
        raise proxy_util.ProxyError("the proxy refused the authentication methods offered",
                                    kind=endpoint.kind, phase="auth")
    return chosen == 0x00


def probe_proxy(endpoint: proxy_util.ProxyEndpoint,
                timeout: float = PROXY_TEST_TIMEOUT) -> bool:
    """Dial *endpoint* and report whether it answered as the kind of proxy it claims to be.

    A successful TCP (or TLS, for an ``https`` proxy) connect is what "reachable" means for the
    HTTP kinds: issuing a ``CONNECT`` to some arbitrary host would prove nothing about the proxy
    and would usually just time out.  SOCKS5 additionally gets its greeting, because a server
    answering on port 1080 that does not speak SOCKS is worth calling out.  SOCKS4 has no
    greeting without a destination, so a connect is the whole test.

    Returns ``True`` for a clean answer, ``False`` when the proxy answered but wants
    credentials.  Raises :exc:`amdownloader.util.proxy.ProxyError` on any failure.
    """
    sock = proxy_util.connect_socket(endpoint, timeout)
    try:
        if endpoint.kind == "socks5":
            return _socks5_greeting_probe(sock, endpoint)
        return True
    finally:
        try:
            sock.close()
        except OSError:  # pragma: no cover - closing never matters here
            pass


class SettingsDialog:
    """A modal toplevel; ``result`` is ``None`` until OK is pressed."""

    def __init__(self, parent: tk.Misc, settings: Settings) -> None:
        self.result: Settings | None = None
        self.window = tk.Toplevel(parent)
        style_window(self.window)
        self.window.title(TEXT["settings_title"])
        self.window.transient(parent)
        self.window.resizable(False, False)
        self.window.protocol("WM_DELETE_WINDOW", self._on_cancel)
        self.window.columnconfigure(1, weight=1)

        self._folder_var = tk.StringVar(value=settings.default_folder)
        self._conns_var = tk.StringVar(value=str(settings.max_conns))
        self._concurrent_var = tk.StringVar(value=str(settings.max_concurrent))
        self._clipboard_var = tk.BooleanVar(value=settings.clipboard_monitor)
        self._auto_var = tk.BooleanVar(value=settings.auto_conns)
        self._startup_var = tk.BooleanVar(value=settings.start_with_windows)
        self._tray_var = tk.BooleanVar(value=settings.close_to_tray)
        self._api_var = tk.BooleanVar(value=settings.browser_api)
        self._token_var = tk.StringVar(value=settings.api_token)
        self._auto_update_var = tk.StringVar(value=settings.auto_update)
        self._speed_var = tk.StringVar(value=str(settings.max_speed_kbps))
        self._speed_hint_var = tk.StringVar()
        self._notify_var = tk.BooleanVar(value=settings.notify_on_finish)
        self._queue_action_var = tk.StringVar(
            value=QUEUE_LABELS.get(settings.on_queue_finish, QUEUE_LABELS["nothing"]))
        self._organise_var = tk.BooleanVar(value=settings.auto_organise)
        self._theme_var = tk.StringVar(value=THEME_LABELS.get(settings.theme,
                                                            TEXT["settings_theme_light"]))
        self._error_var = tk.StringVar()
        # proxy state: mode + the manual fields + one-line notes.
        self._proxy_mode_var = tk.StringVar(value=PROXY_AUTO)
        self._proxy_type_var = tk.StringVar(value=PROXY_TYPE_LABELS["http"])
        self._proxy_host_var = tk.StringVar()
        self._proxy_port_var = tk.StringVar(value=str(proxy_util.DEFAULT_PORTS["http"]))
        self._proxy_user_var = tk.StringVar()
        self._proxy_password_var = tk.StringVar()
        self._proxy_note_var = tk.StringVar()
        self._proxy_result_var = tk.StringVar()
        # Worker -> Tk hand-off for the proxy test (see _proxy_poll).
        self._proxy_q: queue.SimpleQueue = queue.SimpleQueue()
        self._proxy_poll_id: str | None = None
        self._proxy_busy = False
        self._proxy_deadline = 0.0
        self._dismissed = False
        # The port only follows the type until the user types one of their own.
        self._proxy_port_typed = False
        self._proxy_port_programmatic = False

        ttk.Label(self.window, text=TEXT["settings_folder"]).grid(
            row=0, column=0, sticky="w", padx=10, pady=(10, 4))
        ttk.Entry(self.window, textvariable=self._folder_var, width=48).grid(
            row=0, column=1, sticky="ew", pady=(10, 4))
        ttk.Button(self.window, text=TEXT["add_browse"], command=self._browse).grid(
            row=0, column=2, padx=(6, 10), pady=(10, 4))

        ttk.Label(self.window, text=TEXT["settings_conns"]).grid(
            row=1, column=0, sticky="w", padx=10, pady=4)
        ttk.Spinbox(self.window, from_=MIN_CONNS, to=MAX_CONNS, width=6,
                    textvariable=self._conns_var).grid(row=1, column=1, sticky="w", pady=4)
        ttk.Checkbutton(self.window, text=TEXT["settings_auto_conns"],
                        variable=self._auto_var).grid(row=1, column=2, sticky="w",
                                                      padx=(8, 10), pady=4)

        ttk.Label(self.window, text=TEXT["settings_concurrent"]).grid(
            row=2, column=0, sticky="w", padx=10, pady=4)
        ttk.Spinbox(self.window, from_=MIN_CONCURRENT, to=MAX_CONCURRENT, width=6,
                    textvariable=self._concurrent_var).grid(row=2, column=1, sticky="w",
                                                            pady=4)

        ttk.Checkbutton(self.window, text=TEXT["settings_clipboard"],
                        variable=self._clipboard_var).grid(
            row=3, column=0, columnspan=3, sticky="w", padx=10, pady=4)
        ttk.Checkbutton(self.window, text=TEXT["settings_startup"],
                        variable=self._startup_var).grid(
            row=4, column=0, columnspan=3, sticky="w", padx=10, pady=(0, 4))
        ttk.Checkbutton(self.window, text=TEXT["settings_close_to_tray"],
                        variable=self._tray_var).grid(
            row=5, column=0, columnspan=3, sticky="w", padx=10, pady=(0, 4))
        ttk.Checkbutton(self.window, text=TEXT["settings_browser_api"],
                        variable=self._api_var).grid(
            row=6, column=0, columnspan=3, sticky="w", padx=10, pady=(0, 4))

        ttk.Label(self.window, text=TEXT["settings_api_token"]).grid(
            row=7, column=0, sticky="w", padx=10, pady=4)
        token_entry = ttk.Entry(self.window, textvariable=self._token_var, width=40,
                                state="readonly")
        token_entry.grid(row=7, column=1, sticky="w", pady=4)
        ttk.Button(self.window, text=TEXT["settings_copy"],
                   command=self._copy_token).grid(row=7, column=2, sticky="w",
                                                  padx=(6, 10), pady=4)

        ttk.Label(self.window, text=TEXT["settings_theme"]).grid(
            row=8, column=0, sticky="w", padx=10, pady=4)
        theme_labels = list(THEME_LABELS.values())
        ttk.Combobox(self.window, textvariable=self._theme_var, values=theme_labels,
                     state="readonly", width=22).grid(row=8, column=1, sticky="w", pady=4)

        self._build_proxy_section()

        ttk.Label(self.window, text=TEXT["settings_auto_update"]).grid(
            row=10, column=0, sticky="nw", padx=10, pady=4)
        auto_update_frame = ttk.Frame(self.window)
        auto_update_frame.grid(row=10, column=1, columnspan=2, sticky="w", pady=4)
        ttk.Radiobutton(auto_update_frame, text=TEXT["settings_auto_update_ask"],
                        variable=self._auto_update_var, value="ask").grid(
            row=0, column=0, sticky="w")
        ttk.Radiobutton(auto_update_frame, text=TEXT["settings_auto_update_auto"],
                        variable=self._auto_update_var, value="auto").grid(
            row=1, column=0, sticky="w")

        ttk.Label(
            self.window,
            text=TEXT["settings_theme_current"].format(
                mode=resolve_mode(settings.theme).capitalize()),
        ).grid(row=11, column=1, columnspan=2, sticky="w", padx=(0, 10))

        self._build_speed_section()
        self._build_profile_section()

        ttk.Label(self.window, textvariable=self._error_var, foreground="#b3261e").grid(
            row=14, column=0, columnspan=3, sticky="w", padx=10, pady=(6, 0))

        buttons = ttk.Frame(self.window)
        buttons.grid(row=15, column=0, columnspan=3, sticky="e", padx=10, pady=(12, 10))
        ttk.Button(buttons, text=TEXT["settings_ok"], command=self._on_ok).grid(
            row=0, column=0, padx=(0, 6))
        ttk.Button(buttons, text=TEXT["settings_cancel"], command=self._on_cancel).grid(
            row=0, column=1)

        self._load_proxy(settings)
        self._load_profiles(settings)
        self._proxy_port_var.trace_add("write", self._proxy_port_written)
        self._speed_var.trace_add("write", self._update_speed_hint)
        self._update_speed_hint()

        self.window.bind("<Return>", lambda _event: self._on_ok())
        self.window.bind("<Escape>", lambda _event: self._on_cancel())
        self.window.grab_set()

    # -- speed and notifications section -----------------------------------

    def _build_speed_section(self) -> None:
        """The Speed and notifications group: cap, notify checkbox, queue-finish action."""
        box = ttk.LabelFrame(self.window, text=TEXT["settings_speed_group"])
        box.grid(row=12, column=0, columnspan=3, sticky="ew", padx=10, pady=(4, 2))
        box.columnconfigure(2, weight=1)
        self._speed_box = box

        ttk.Label(box, text=TEXT["settings_speed_limit"]).grid(
            row=0, column=0, sticky="w", padx=8, pady=2)
        self._speed_spin = ttk.Spinbox(box, from_=0, to=MAX_SPEED_KBPS, width=8,
                                       textvariable=self._speed_var)
        self._speed_spin.grid(row=0, column=1, sticky="w", pady=2)
        ttk.Label(box, textvariable=self._speed_hint_var).grid(
            row=0, column=2, sticky="w", padx=8, pady=2)

        ttk.Checkbutton(box, text=TEXT["settings_notify_finish"],
                        variable=self._notify_var).grid(
            row=1, column=0, columnspan=3, sticky="w", padx=8, pady=2)

        ttk.Label(box, text=TEXT["settings_queue_finish"]).grid(
            row=2, column=0, sticky="w", padx=8, pady=(2, 6))
        self._queue_action_box = ttk.Combobox(
            box, textvariable=self._queue_action_var,
            values=list(QUEUE_LABELS.values()), state="readonly", width=14)
        self._queue_action_box.grid(row=2, column=1, sticky="w", pady=(2, 6))

        # Auto-organise is a download-placement behaviour, so it lives with the other
        # download knobs rather than getting its own group.
        ttk.Checkbutton(box, text=TEXT["settings_auto_organise"],
                        variable=self._organise_var).grid(
            row=3, column=0, columnspan=3, sticky="w", padx=8, pady=(2, 6))

    # -- per-host request profiles section ----------------------------------

    def _build_profile_section(self) -> None:
        """The host-profile editor: a scrollable stack of host rows plus Add."""
        box = ttk.LabelFrame(self.window, text=TEXT["settings_host_profiles"])
        box.grid(row=13, column=0, columnspan=3, sticky="ew", padx=10, pady=(4, 2))
        box.columnconfigure(0, weight=1)
        self._profile_box = box
        self._profile_rows: list[dict] = []

        ttk.Label(box, text=TEXT["settings_host_profiles_hint"], wraplength=560).grid(
            row=0, column=0, columnspan=2, sticky="w", padx=8, pady=(4, 0))

        canvas = tk.Canvas(box, height=170, highlightthickness=0)
        canvas.grid(row=1, column=0, sticky="ew", padx=(8, 0), pady=4)
        bar = ttk.Scrollbar(box, orient="vertical", command=canvas.yview)
        bar.grid(row=1, column=1, sticky="ns", padx=(0, 8), pady=4)
        canvas.configure(yscrollcommand=bar.set)
        inner = ttk.Frame(canvas)
        self._profile_inner = inner
        self._profile_canvas_window = canvas.create_window((0, 0), window=inner, anchor="nw")
        inner.bind("<Configure>",
                   lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(
            self._profile_canvas_window, width=e.width))
        # Windows/macOS mouse wheel only reaches the canvas when the pointer is over it.
        canvas.bind("<MouseWheel>", lambda e: canvas.yview_scroll(-1 * (e.delta // 120),
                                                                  "units"))
        self._profile_canvas = canvas

        headers = (TEXT["profile_host"], TEXT["profile_referer"],
                   TEXT["profile_user_agent"], TEXT["profile_cookies"])
        for col, label in enumerate(headers):
            ttk.Label(inner, text=label).grid(row=0, column=col, sticky="w",
                                              padx=(4, 8), pady=(2, 0))

        add = ttk.Button(box, text=TEXT["profile_add"], command=self._add_profile_row)
        add.grid(row=2, column=0, columnspan=2, sticky="w", padx=8, pady=(0, 6))
        self._profile_add_button = add

    def _add_profile_row(self, values: dict | None = None, index: int | None = None) -> None:
        """Append (or insert) one editable host row, optionally pre-filled."""
        if len(self._profile_rows) >= MAX_HOST_PROFILES:
            self._error_var.set(TEXT["profile_limit"].format(max=MAX_HOST_PROFILES))
            return
        self._error_var.set("")
        values = values or {}
        frame = ttk.Frame(self._profile_inner)
        widgets: dict = {
            "frame": frame,
            "host": tk.StringVar(value=str(values.get("host", ""))),
            "referer": tk.StringVar(value=str(values.get("referer", ""))),
            "user_agent": tk.StringVar(value=str(values.get("user_agent", ""))),
            "cookies": tk.StringVar(value=str(values.get("cookies", ""))),
            "shown": False,
        }
        ttk.Entry(frame, textvariable=widgets["host"], width=18).grid(
            row=0, column=0, sticky="w", padx=(4, 8), pady=1)
        ttk.Entry(frame, textvariable=widgets["referer"], width=22).grid(
            row=0, column=1, sticky="w", padx=(0, 8), pady=1)
        ttk.Entry(frame, textvariable=widgets["user_agent"], width=22).grid(
            row=0, column=2, sticky="w", padx=(0, 8), pady=1)
        cookie_entry = ttk.Entry(frame, textvariable=widgets["cookies"], width=24,
                                 show="*")
        cookie_entry.grid(row=0, column=3, sticky="w", padx=(0, 4), pady=1)
        widgets["cookie_entry"] = cookie_entry
        widgets["toggle"] = ttk.Button(
            frame, text=TEXT["profile_show"], width=6,
            command=lambda w=widgets: self._toggle_profile_cookies(w))
        widgets["toggle"].grid(row=0, column=4, pady=1)
        ttk.Button(frame, text=TEXT["profile_remove"], width=7,
                   command=lambda w=widgets: self._remove_profile_row(w)).grid(
            row=0, column=5, padx=(4, 4), pady=1)
        if index is None:
            self._profile_rows.append(widgets)
            frame.grid(row=len(self._profile_rows), column=0, columnspan=6, sticky="ew")
        else:
            self._profile_rows.insert(index, widgets)
            frame.grid(row=index + 1, column=0, columnspan=6, sticky="ew")
            self._regrid_profile_rows()
        frame.bind("<MouseWheel>", lambda e: self._profile_canvas.yview_scroll(
            -1 * (e.delta // 120), "units"))
        for child in frame.winfo_children():
            child.bind("<MouseWheel>", lambda e: self._profile_canvas.yview_scroll(
                -1 * (e.delta // 120), "units"))

    def _regrid_profile_rows(self) -> None:
        for position, widgets in enumerate(self._profile_rows):
            widgets["frame"].grid(row=position + 1, column=0, columnspan=6, sticky="ew")

    def _toggle_profile_cookies(self, widgets: dict) -> None:
        widgets["shown"] = not widgets["shown"]
        widgets["cookie_entry"].configure(show="" if widgets["shown"] else "*")
        widgets["toggle"].configure(text=TEXT["profile_hide"] if widgets["shown"]
                                    else TEXT["profile_show"])

    def _remove_profile_row(self, widgets: dict) -> None:
        if widgets not in self._profile_rows:
            return
        self._profile_rows.remove(widgets)
        widgets["frame"].destroy()
        self._regrid_profile_rows()

    def _load_profiles(self, settings: Settings) -> None:
        """Rebuild the editor rows from settings; stored order preserved, verbatim values."""
        for widgets in getattr(self, "_profile_rows", []):
            widgets["frame"].destroy()
        self._profile_rows = []
        for host, headers in (settings.host_profiles or {}).items():
            values = dict(headers) if isinstance(headers, dict) else {}
            values["host"] = str(host)
            self._add_profile_row(values)

    def _collect_profiles(self) -> tuple[dict, str]:
        """``(host_profiles, error)`` from the editor rows.

        Fully blank rows are dropped; a typed-but-unusable host is an error naming the row;
        duplicate hosts after lowercasing are an error; untouched rows are preserved verbatim
        (the value clean-up and the count cap are then applied by Settings.normalized()).
        """
        profiles: dict[str, dict[str, str]] = {}
        for widgets in self._profile_rows:
            host = widgets["host"].get().strip().lower()
            entry = {key: widgets[key].get()
                     for key in ("referer", "user_agent", "cookies")}
            if not host and not any(value.strip() for value in entry.values()):
                continue  # blank row
            if not valid_profile_host(host):
                return {}, TEXT["profile_bad_host"]
            if host in profiles:
                return {}, TEXT["profile_duplicate"].format(host=host)
            profiles[host] = entry
        if len(profiles) > MAX_HOST_PROFILES:  # pragma: no cover - the add button guards this
            return {}, TEXT["profile_limit"].format(max=MAX_HOST_PROFILES)
        return profiles, ""

    def _update_speed_hint(self, *_args) -> None:
        """Show "0 = Unlimited" only while the cap is blank or zero; clear it otherwise."""
        text = self._speed_var.get().strip()
        try:
            unlimited = (int(text) if text else 0) <= 0
        except ValueError:
            unlimited = False
        self._speed_hint_var.set(TEXT["settings_speed_unlimited"] if unlimited else "")

    # -- proxy section -----------------------------------------------------

    def _build_proxy_section(self) -> None:
        """The Proxy group: mode radios plus the manual detail rows."""
        box = ttk.LabelFrame(self.window, text=TEXT["settings_proxy"])
        box.grid(row=9, column=0, columnspan=3, sticky="ew", padx=10, pady=4)
        box.columnconfigure(1, weight=1)
        self._proxy_box = box

        modes = ttk.Frame(box)
        modes.grid(row=0, column=0, columnspan=3, sticky="w", padx=8, pady=(6, 2))
        self._proxy_mode_buttons: dict[str, ttk.Radiobutton] = {}
        for index, mode in enumerate(PROXY_MODES):
            self._proxy_mode_buttons[mode] = ttk.Radiobutton(
                modes, text=TEXT[PROXY_MODE_LABELS[mode]],
                variable=self._proxy_mode_var, value=mode,
                command=self._proxy_mode_changed)
            self._proxy_mode_buttons[mode].grid(row=0, column=index, sticky="w",
                                                padx=(0, 16))

        self._proxy_note = ttk.Label(box, textvariable=self._proxy_note_var, wraplength=560)
        self._proxy_note.grid(row=1, column=0, columnspan=3, sticky="w", padx=8)

        detail = ttk.Frame(box)
        detail.grid(row=2, column=0, columnspan=3, sticky="w", padx=8, pady=(4, 2))
        detail.columnconfigure(1, weight=1)
        self._proxy_detail = detail

        ttk.Label(detail, text=TEXT["settings_proxy_type"]).grid(
            row=0, column=0, sticky="w", pady=2)
        self._proxy_type_box = ttk.Combobox(
            detail, textvariable=self._proxy_type_var,
            values=list(PROXY_TYPE_LABELS.values()), state="readonly", width=10)
        self._proxy_type_box.grid(row=0, column=1, columnspan=2, sticky="w", pady=2)
        self._proxy_type_box.bind("<<ComboboxSelected>>", lambda _event: self._proxy_type_changed())

        ttk.Label(detail, text=TEXT["settings_proxy_host"]).grid(
            row=1, column=0, sticky="w", pady=2)
        self._proxy_host_entry = ttk.Entry(detail, textvariable=self._proxy_host_var, width=32)
        self._proxy_host_entry.grid(row=1, column=1, columnspan=2, sticky="w", pady=2)

        ttk.Label(detail, text=TEXT["settings_proxy_port"]).grid(
            row=2, column=0, sticky="w", pady=2)
        self._proxy_port_box = ttk.Spinbox(detail, from_=1, to=65535, width=8,
                                           textvariable=self._proxy_port_var)
        self._proxy_port_box.grid(row=2, column=1, sticky="w", pady=2)

        hint = TEXT["settings_proxy_optional"]
        ttk.Label(detail, text=TEXT["settings_proxy_user"] + " " + hint).grid(
            row=3, column=0, sticky="w", pady=2)
        self._proxy_user_entry = ttk.Entry(detail, textvariable=self._proxy_user_var, width=20)
        self._proxy_user_entry.grid(row=3, column=1, columnspan=2, sticky="w", pady=2)

        ttk.Label(detail, text=TEXT["settings_proxy_password"] + " " + hint).grid(
            row=4, column=0, sticky="w", pady=2)
        self._proxy_password_entry = ttk.Entry(detail, textvariable=self._proxy_password_var,
                                               width=20, show="*")
        self._proxy_password_entry.grid(row=4, column=1, columnspan=2, sticky="w", pady=2)

        self._proxy_test_button = ttk.Button(detail, text=TEXT["settings_proxy_test"],
                                             command=self._proxy_test)
        self._proxy_test_button.grid(row=5, column=0, sticky="w", pady=(4, 6))
        ttk.Label(detail, textvariable=self._proxy_result_var, wraplength=420,
                  foreground="#b3261e").grid(row=5, column=1, columnspan=2, sticky="w",
                                            pady=(4, 6))

    def _load_proxy(self, settings: Settings) -> None:
        """Restore the three fields into the widgets; junk in the config opens as Automatic."""
        text = (settings.proxy or "").strip()
        try:
            resolved = proxy_util.parse_spec(text)
        except ValueError:
            self._proxy_mode_var.set(PROXY_AUTO)
            self._proxy_note_var.set(TEXT["settings_proxy_junk"].format(value=text))
            self._proxy_detail.grid_remove()
            return
        if resolved is None:
            self._proxy_mode_var.set(PROXY_AUTO)
            self._proxy_detail.grid_remove()
            return
        if resolved is proxy_util.DIRECT:
            self._proxy_mode_var.set(PROXY_DIRECT)
            self._proxy_detail.grid_remove()
            return
        self._proxy_mode_var.set(PROXY_MANUAL)
        self._proxy_type_var.set(PROXY_TYPE_LABELS[resolved.kind])
        self._proxy_host_var.set(resolved.host)
        self._proxy_port_programmatic = True
        self._proxy_port_var.set(str(resolved.port))
        self._proxy_port_programmatic = False
        # A port that is still the default for its type may follow the next type change.
        self._proxy_port_typed = resolved.port != proxy_util.DEFAULT_PORTS[resolved.kind]
        self._proxy_user_var.set(resolved.username or "")
        self._proxy_password_var.set(resolved.password or settings.proxy_password or "")
        self._proxy_detail.grid()

    def _proxy_mode_changed(self) -> None:
        self._proxy_result_var.set("")
        if self._proxy_mode_var.get() == PROXY_MANUAL:
            self._proxy_detail.grid()
        else:
            self._proxy_detail.grid_remove()

    def _proxy_type_changed(self) -> None:
        """New type: re-default the port, but never over one the user typed."""
        self._proxy_result_var.set("")
        kind = PROXY_TYPE_VALUES.get(self._proxy_type_var.get())
        if kind is None or self._proxy_port_typed:
            return
        self._proxy_port_programmatic = True
        self._proxy_port_var.set(str(proxy_util.DEFAULT_PORTS[kind]))
        self._proxy_port_programmatic = False

    def _proxy_port_written(self, *_args) -> None:
        if not self._proxy_port_programmatic:
            self._proxy_port_typed = True

    def _proxy_fields(self) -> tuple[str, str]:
        """``(spec, error)`` composed from the manual rows; error is a user sentence."""
        kind = PROXY_TYPE_VALUES.get(self._proxy_type_var.get())
        if kind is None:  # pragma: no cover - the combobox is read-only
            return "", TEXT["settings_proxy_bad_type"]
        host = self._proxy_host_var.get().strip()
        if not host:
            return "", TEXT["settings_proxy_no_host"]
        port_text = self._proxy_port_var.get().strip()
        if not port_text:
            port_text = str(proxy_util.DEFAULT_PORTS[kind])
        username = self._proxy_user_var.get().strip()
        userinfo = urllib.parse.quote(username, safe="") + "@" if username else ""
        return f"{kind}://{userinfo}{host}:{port_text}", ""

    def _proxy_endpoint(self, endpoint_box: list) -> str:
        """Compose and validate the manual rows.  Returns "" when usable, else an error line.

        The parsed endpoint is appended to *endpoint_box* so the caller can use it without a
        second parse - a list stands in for an out-parameter because this dialog keeps its
        state in Tk variables.
        """
        spec, error = self._proxy_fields()
        if error:
            return error
        try:
            resolved = proxy_util.parse_spec(spec)
        except ValueError as exc:
            return TEXT["settings_proxy_bad"].format(reason=exc)
        if not isinstance(resolved, proxy_util.ProxyEndpoint):  # pragma: no cover - defensive
            return TEXT["settings_proxy_bad"].format(reason=spec)
        endpoint_box.append(resolved)
        return ""

    def _proxy_test(self) -> None:
        """Probe the proxy on a worker thread; the answer arrives through _proxy_poll."""
        if self._proxy_busy:
            return
        box: list = []
        error = self._proxy_endpoint(box)
        if error:
            self._error_var.set(error)
            return
        self._error_var.set("")
        endpoint = box[0]
        # Read everything the worker needs now: it must not touch Tk or the fields later.
        secret = self._proxy_password_var.get()
        self._proxy_busy = True
        self._proxy_deadline = time.monotonic() + PROXY_TEST_TIMEOUT + PROXY_TEST_GRACE
        self._proxy_result_var.set(TEXT["settings_proxy_testing"])
        self._proxy_test_button.state(["disabled"])
        threading.Thread(target=self._proxy_test_worker, args=(endpoint, secret),
                         name="amdl-proxy-test", daemon=True).start()
        self._schedule_proxy_poll()

    def _proxy_test_worker(self, endpoint: proxy_util.ProxyEndpoint, secret: str) -> None:
        try:
            clean = probe_proxy(endpoint)
        except proxy_util.ProxyError as exc:
            # Bind exc as a default: Python deletes the name when the except block ends, and the
            # lambda only runs later on the Tk thread, where a bare ``exc`` would raise NameError.
            self._post(lambda exc=exc: self._proxy_test_failed(exc, secret))
            return
        except Exception as exc:  # noqa: BLE001 - a stuck "Testing..." line is worse than this
            self._post(lambda exc=exc: self._proxy_test_failed(exc, secret))
            return
        key = "settings_proxy_ok" if clean else "settings_proxy_ok_wants_auth"
        text = TEXT[key].format(proxy=endpoint.display)
        self._post(lambda: self._proxy_test_done(text))

    def _proxy_test_failed(self, exc: BaseException, secret: str) -> None:
        self._proxy_test_done(TEXT["settings_proxy_failed"].format(
            reason=_safe_reason(exc, secret)))

    def _proxy_test_done(self, message: str) -> None:
        if self._dismissed:
            return
        self._proxy_busy = False
        self._proxy_result_var.set(message)
        try:
            self._proxy_test_button.state(["!disabled"])
        except tk.TclError:  # pragma: no cover - window went away mid-test
            pass

    def _post(self, action) -> None:
        """Thread-safe hand-off: only enqueue, the Tk-thread poll runs the action."""
        self._proxy_q.put(action)

    def _schedule_proxy_poll(self) -> None:
        if self._dismissed or self._proxy_poll_id is not None:
            return
        try:
            self._proxy_poll_id = self.window.after(15, self._proxy_poll)
        except tk.TclError:  # pragma: no cover - window destroyed mid-schedule
            self._proxy_poll_id = None

    def _proxy_poll(self) -> None:
        self._proxy_poll_id = None
        if self._dismissed:
            return
        ran = 0
        while ran < 16:
            try:
                action = self._proxy_q.get_nowait()
            except queue.Empty:
                break
            ran += 1
            try:
                action()
            except Exception:  # pragma: no cover - a paint must never kill the loop
                pass
        if not self._proxy_busy:
            return
        if time.monotonic() > self._proxy_deadline:
            # The probe thread is wedged (a socket that ignores its timeout, say). Say so and
            # give the button back rather than polling for the rest of the dialog's life.
            self._proxy_test_done(TEXT["settings_proxy_failed"].format(
                reason="the test did not finish"))
            return
        self._schedule_proxy_poll()

    # -- actions -----------------------------------------------------------

    def _browse(self) -> None:
        chosen = filedialog.askdirectory(parent=self.window,
                                         initialdir=self._folder_var.get() or None)
        if chosen:
            self._folder_var.set(chosen)

    def _copy_token(self) -> None:
        self.window.clipboard_clear()
        self.window.clipboard_append(self._token_var.get())

    def _proxy_result(self) -> tuple[str, str, str]:
        """``(proxy, proxy_password, error)`` for the settings fields.

        Automatic and No proxy deliberately drop both the spec and the password, so an old
        secret cannot survive a mode switch.
        """
        mode = self._proxy_mode_var.get()
        if mode == PROXY_DIRECT:
            return "direct", "", ""
        if mode != PROXY_MANUAL:
            return "", "", ""
        box: list = []
        error = self._proxy_endpoint(box)
        if error:
            return "", "", error
        spec, _ = self._proxy_fields()
        return proxy_util.normalise_spec(spec), self._proxy_password_var.get(), ""

    def _on_ok(self) -> None:
        folder = self._folder_var.get().strip()
        if not folder:
            self._error_var.set(TEXT["add_error_folder"])
            return
        try:
            conns = int(self._conns_var.get())
            concurrent = int(self._concurrent_var.get())
        except ValueError:
            self._error_var.set(TEXT["settings_bad_number"])
            return
        speed_text = self._speed_var.get().strip()
        try:
            speed = int(speed_text) if speed_text else 0
        except ValueError:
            self._error_var.set(TEXT["settings_bad_number"])
            return
        theme = THEME_VALUES.get(self._theme_var.get(), "light")
        if theme not in THEMES:  # pragma: no cover - combobox is read-only
            theme = "light"
        proxy, proxy_password, proxy_error = self._proxy_result()
        if proxy_error:
            self._error_var.set(proxy_error)
            return
        host_profiles, profile_error = self._collect_profiles()
        if profile_error:
            self._error_var.set(profile_error)
            return
        self.result = Settings(
            default_folder=folder,
            max_conns=max(MIN_CONNS, min(MAX_CONNS, conns)),
            max_concurrent=max(MIN_CONCURRENT, min(MAX_CONCURRENT, concurrent)),
            clipboard_monitor=bool(self._clipboard_var.get()),
            theme=theme,
            auto_conns=bool(self._auto_var.get()),
            start_with_windows=bool(self._startup_var.get()),
            close_to_tray=bool(self._tray_var.get()),
            browser_api=bool(self._api_var.get()),
            api_token=self._token_var.get(),
            proxy=proxy,
            proxy_password=proxy_password,
            auto_update=self._auto_update_var.get(),
            max_speed_kbps=speed,
            notify_on_finish=bool(self._notify_var.get()),
            on_queue_finish=QUEUE_VALUES.get(self._queue_action_var.get(), "nothing"),
            host_profiles=host_profiles,
            auto_organise=bool(self._organise_var.get()),
        ).normalized()
        self._destroy()

    def _on_cancel(self) -> None:
        self.result = None
        self._destroy()

    def _destroy(self) -> None:
        self._dismissed = True
        if self._proxy_poll_id is not None:
            try:
                self.window.after_cancel(self._proxy_poll_id)
            except tk.TclError:  # pragma: no cover - window already gone
                pass
            self._proxy_poll_id = None
        try:
            self.window.grab_release()
        except tk.TclError:  # pragma: no cover - window already gone
            pass
        self.window.destroy()
        # Destroy widgets before releasing their Tcl variables. The dialog object may
        # outlive its Toplevel, so drop its references while the parent interpreter
        # is still alive rather than leaving Variable.__del__ to run later.
        for name in (
            "_folder_var", "_conns_var", "_concurrent_var", "_clipboard_var",
            "_auto_var", "_startup_var", "_tray_var", "_api_var", "_token_var",
            "_theme_var", "_auto_update_var", "_error_var",
            "_speed_var", "_speed_hint_var", "_notify_var", "_queue_action_var",
            "_organise_var",
            "_proxy_mode_var", "_proxy_type_var", "_proxy_host_var", "_proxy_port_var",
            "_proxy_user_var", "_proxy_password_var", "_proxy_note_var",
            "_proxy_result_var",
        ):
            setattr(self, name, None)
        for name in (
            "_proxy_box", "_proxy_detail", "_proxy_note", "_proxy_type_box",
            "_proxy_host_entry", "_proxy_port_box", "_proxy_user_entry",
            "_proxy_password_entry", "_proxy_test_button", "_proxy_mode_buttons",
            "_speed_box", "_speed_spin", "_queue_action_box",
            "_profile_box", "_profile_canvas", "_profile_inner", "_profile_add_button",
        ):
            setattr(self, name, None)
        # Each row dict holds StringVars whose Tcl widgets died with the window; drop them
        # the same way the shared variables are dropped above.
        self._profile_rows = []


def _safe_reason(exc: BaseException, secret: str) -> str:
    """A one-line failure reason for the label, with the password scrubbed and length capped."""
    text = " ".join(str(exc).split()) or exc.__class__.__name__
    if secret:
        text = text.replace(secret, "***")
        quoted = urllib.parse.quote(secret, safe="")
        if quoted != secret:
            text = text.replace(quoted, "***")
    if len(text) > _MAX_REASON_CHARS:
        text = text[:_MAX_REASON_CHARS].rstrip() + "..."
    return text


__all__ = ["SettingsDialog", "PROXY_AUTO", "PROXY_DIRECT", "PROXY_MANUAL", "PROXY_MODES",
           "PROXY_TYPE_LABELS", "PROXY_TYPE_VALUES", "PROXY_TEST_TIMEOUT", "probe_proxy"]
