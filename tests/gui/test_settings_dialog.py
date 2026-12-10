"""The Settings dialog's proxy section: three modes, five types, one secret that stays put.

These drive the real widgets (radios, combobox, entries, the Test button) and assert on the two
persisted fields, because the whole point of the section is that
:attr:`amdownloader.app.settings.Settings.proxy` never carries a password while
:attr:`~amdownloader.app.settings.Settings.proxy_password` does.  The network half is patched at
:func:`amdownloader.util.proxy.connect_socket`, which is the one door the probe uses, so the
suite stays offline and can still prove the probe ran off the Tk thread.

Profile guard: nothing here may write the real ``%LOCALAPPDATA%\\AMDownloader\\config.json``.
The dialog never saves (the window does), but :func:`amdownloader.app.settings.config_path` is
redirected into a temp dir anyway, so a regression that made OK write would be caught here
rather than on the developer's own machine.
"""

from __future__ import annotations

import gc
import tempfile
import threading
import time
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import patch

from amdownloader.app import settings as settings_mod
from amdownloader.app.settings import Settings
from amdownloader.ui import settings_dialog as dialog_mod
from amdownloader.ui.settings_dialog import (
    PROXY_AUTO,
    PROXY_DIRECT,
    PROXY_MANUAL,
    PROXY_TYPE_LABELS,
    SettingsDialog,
    probe_proxy,
)
from amdownloader.ui.strings import TEXT
from amdownloader.util import proxy as proxy_util

SECRET = "hunter2-s3cret"


class FakeSocket:
    """A socket stand-in for the probe: fixed greeting reply, records everything written."""

    def __init__(self, reply: bytes = b"") -> None:
        self.reply = reply
        self.written = bytearray()
        self.closed = False
        self.timeout: float | None = None

    def settimeout(self, value: float) -> None:
        self.timeout = value

    def sendall(self, data: bytes) -> None:
        self.written += data

    def recv(self, count: int) -> bytes:
        chunk, self.reply = self.reply[:count], self.reply[count:]
        return chunk

    def close(self) -> None:
        self.closed = True


def endpoint(kind: str = "http", host: str = "proxy.test", port: int = 8080,
             username: str | None = None, password: str | None = None
             ) -> proxy_util.ProxyEndpoint:
    return proxy_util.ProxyEndpoint(kind=kind, host=host, port=port,
                                    username=username, password=password)


class ProbeTests(unittest.TestCase):
    """The reachability probe is plain functions, so it runs without Tk at all."""

    def _patch_connect(self, sock, recorder=None, error=None):
        def fake(endpoint_arg, timeout):
            if recorder is not None:
                recorder.append((endpoint_arg, timeout, threading.get_ident()))
            if error is not None:
                raise error
            return sock

        patcher = patch.object(proxy_util, "connect_socket", fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        return fake

    def test_http_proxy_is_reachable_on_a_bare_connect(self):
        sock = FakeSocket()
        seen: list = []
        self._patch_connect(sock, recorder=seen)
        self.assertTrue(probe_proxy(endpoint("http"), timeout=6.0))
        # Nothing is written: a bare CONNECT to some arbitrary host would prove nothing.
        self.assertEqual(bytes(sock.written), b"")
        self.assertTrue(sock.closed, "the probe leaked its socket")
        self.assertEqual(seen[0][1], 6.0)

    def test_every_kind_closes_the_socket(self):
        for kind in PROXY_TYPE_LABELS:
            sock = FakeSocket(b"\x05\x00")
            self._patch_connect(sock)
            self.assertTrue(probe_proxy(endpoint(kind)), kind)
            self.assertTrue(sock.closed, kind)

    def test_socks5_greeting_offers_no_auth_and_accepts_the_reply(self):
        sock = FakeSocket(b"\x05\x00")
        self._patch_connect(sock)
        self.assertTrue(probe_proxy(endpoint("socks5", port=1080)))
        self.assertEqual(bytes(sock.written), b"\x05\x01\x00")

    def test_socks5_greeting_offers_user_pass_only_with_a_username(self):
        sock = FakeSocket(b"\x05\x02")
        self._patch_connect(sock)
        # A proxy that insists on credentials answered; the password is NOT sent by the probe.
        self.assertFalse(probe_proxy(endpoint("socks5", port=1080, username="amy")))
        self.assertEqual(bytes(sock.written), b"\x05\x02\x00\x02")

    def test_socks5_greeting_without_a_username_offers_nothing_to_authenticate_with(self):
        sock = FakeSocket(b"\x05\x00")
        self._patch_connect(sock)
        self.assertTrue(probe_proxy(endpoint("socks5", port=1080)))
        self.assertEqual(bytes(sock.written), b"\x05\x01\x00")

    def test_a_server_that_does_not_answer_as_socks5_is_a_failure(self):
        sock = FakeSocket(b"\x04\x00")
        self._patch_connect(sock)
        with self.assertRaises(proxy_util.ProxyError) as caught:
            probe_proxy(endpoint("socks5", port=1080))
        self.assertIn("SOCKS5", str(caught.exception))
        self.assertTrue(sock.closed)

    def test_method_none_is_reported_as_refused(self):
        sock = FakeSocket(b"\x05\xff")
        self._patch_connect(sock)
        with self.assertRaises(proxy_util.ProxyError) as caught:
            probe_proxy(endpoint("socks5", port=1080, username="amy"))
        self.assertEqual(caught.exception.phase, "auth")

    def test_a_proxy_that_closes_during_the_greeting_is_a_failure(self):
        sock = FakeSocket(b"")
        self._patch_connect(sock)
        with self.assertRaises(proxy_util.ProxyError) as caught:
            probe_proxy(endpoint("socks5", port=1080))
        self.assertIn("closed", str(caught.exception))

    def test_the_connect_failure_from_the_transport_is_passed_through(self):
        failure = proxy_util.ProxyError("connection refused", kind="socks5", phase="connect")
        self._patch_connect(FakeSocket(), error=failure)
        with self.assertRaises(proxy_util.ProxyError) as caught:
            probe_proxy(endpoint("socks5", port=1080))
        self.assertIs(caught.exception, failure)

    def test_reason_text_scrubs_the_password_and_caps_the_length(self):
        long_message = "x" * 400
        text = dialog_mod._safe_reason(RuntimeError(f"{long_message} {SECRET}"), SECRET)
        self.assertNotIn(SECRET, text)
        self.assertTrue(len(text) <= dialog_mod._MAX_REASON_CHARS + 3, text)
        # An exception with no message at all still names something the user can read.
        self.assertEqual(dialog_mod._safe_reason(ValueError(""), SECRET), "ValueError")
        # A percent-encoded form of the secret is scrubbed too, because specs are URL-encoded.
        self.assertNotIn("a%20b", dialog_mod._safe_reason(
            RuntimeError("proxy a%20b rejected us"), "a b"))


class SettingsDialogProxyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tk.Tk()
        self.root.withdraw()
        self.main_ident = threading.get_ident()
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        config = Path(self._temp.name) / "config.json"
        guard = patch.object(settings_mod, "config_path", return_value=config)
        guard.start()
        self.addCleanup(guard.stop)
        self._dialogs: list[SettingsDialog] = []
        self.addCleanup(self._teardown)

    def _teardown(self) -> None:
        for dialog in self._dialogs:
            try:
                if dialog.window.winfo_exists():
                    dialog._destroy()
            except tk.TclError:
                pass
        self._drain()
        try:
            self.root.destroy()
        except tk.TclError:
            pass
        gc.collect()

    def _drain(self, seconds=1.5) -> None:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.root.update()
            try:
                pending = self.root.tk.splitlist(self.root.tk.call("after", "info"))
            except tk.TclError:
                break
            if not pending:
                break
            time.sleep(0.01)

    def _wait_for(self, predicate, seconds=5.0) -> bool:
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            self.root.update()
            if predicate():
                return True
            time.sleep(0.01)
        return predicate()

    def _settings(self, **changes) -> Settings:
        values = dict(default_folder=str(Path(self._temp.name) / "downloads"),
                      max_conns=6, max_concurrent=2, theme="light", api_port=47823,
                      api_token="test-token")
        values.update(changes)
        return Settings(**values).normalized()

    def _dialog(self, **changes) -> SettingsDialog:
        dialog = SettingsDialog(self.root, self._settings(**changes))
        self._dialogs.append(dialog)
        return dialog

    def _pick_type(self, dialog: SettingsDialog, kind: str) -> None:
        """Drive the real combobox: set the value, then generate the selection event."""
        dialog._proxy_type_box.set(PROXY_TYPE_LABELS[kind])
        dialog._proxy_type_box.event_generate("<<ComboboxSelected>>")
        self.root.update()

    def _fill_manual(self, dialog: SettingsDialog, *, kind: str = "http",
                     host: str = "proxy.test", port: str | None = None,
                     user: str = "", password: str = "") -> None:
        dialog._proxy_mode_buttons[PROXY_MANUAL].invoke()
        self._pick_type(dialog, kind)
        dialog._proxy_host_var.set(host)
        if port is not None:
            dialog._proxy_port_var.set(port)
        if user:
            dialog._proxy_user_var.set(user)
        if password:
            dialog._proxy_password_var.set(password)

    # -- mode selection ----------------------------------------------------

    def test_automatic_mode_writes_an_empty_spec_and_forgets_the_password(self):
        dialog = self._dialog(proxy="socks5://amy@proxy.test:1080", proxy_password=SECRET)
        dialog._proxy_mode_buttons[PROXY_AUTO].invoke()
        self.assertEqual(dialog._proxy_mode_var.get(), PROXY_AUTO)
        dialog._on_ok()
        self.assertIsNotNone(dialog.result)
        self.assertEqual(dialog.result.proxy, "")
        self.assertEqual(dialog.result.proxy_password, "",
                         "switching to Automatic left the old secret behind")

    def test_no_proxy_mode_writes_direct(self):
        dialog = self._dialog()
        dialog._proxy_mode_buttons[PROXY_DIRECT].invoke()
        dialog._on_ok()
        self.assertEqual(dialog.result.proxy, "direct")
        self.assertEqual(dialog.result.proxy_password, "")

    def test_manual_mode_writes_the_expected_spec_for_every_type(self):
        expected = {
            "http": "http://proxy.test:8080",
            "https": "https://proxy.test:8080",
            "socks4": "socks4://proxy.test:1080",
            "socks4a": "socks4a://proxy.test:1080",
            "socks5": "socks5://proxy.test:1080",
        }
        for kind, spec in expected.items():
            with self.subTest(kind=kind):
                dialog = self._dialog()
                self._fill_manual(dialog, kind=kind)
                # The default port followed the type all by itself.
                self.assertEqual(dialog._proxy_port_var.get(),
                                 str(proxy_util.DEFAULT_PORTS[kind]), kind)
                dialog._on_ok()
                self.assertIsNotNone(dialog.result, kind)
                self.assertEqual(dialog.result.proxy, spec, kind)
                self.assertFalse(dialog.window.winfo_exists())

    def test_a_username_is_percent_encoded_into_the_spec(self):
        dialog = self._dialog()
        self._fill_manual(dialog, kind="socks5", user="amy@example.com", password=SECRET)
        dialog._on_ok()
        self.assertEqual(dialog.result.proxy, "socks5://amy%40example.com@proxy.test:1080")
        self.assertEqual(dialog.result.proxy_password, SECRET)

    def test_a_blank_port_uses_the_default_for_the_type(self):
        dialog = self._dialog()
        self._fill_manual(dialog, kind="https", port="")
        dialog._on_ok()
        self.assertEqual(dialog.result.proxy, "https://proxy.test:8080")

    def test_the_port_follows_the_type_until_the_user_types_one(self):
        dialog = self._dialog()
        self._fill_manual(dialog, kind="http")
        self.assertEqual(dialog._proxy_port_var.get(), "8080")
        self._pick_type(dialog, "socks5")
        self.assertEqual(dialog._proxy_port_var.get(), "1080",
                         "switching to SOCKS5 kept the HTTP default")
        dialog._proxy_port_var.set("3128")  # stands in for the user typing it
        self._pick_type(dialog, "https")
        self.assertEqual(dialog._proxy_port_var.get(), "3128",
                         "a port the user typed was overwritten")

    def test_the_detail_rows_are_hidden_until_manual(self):
        dialog = self._dialog()
        self.assertEqual(dialog._proxy_detail.winfo_manager(), "",
                         "the manual rows were shown for automatic mode")
        dialog._proxy_mode_buttons[PROXY_MANUAL].invoke()
        self.assertEqual(dialog._proxy_detail.winfo_manager(), "grid")
        dialog._proxy_mode_buttons[PROXY_AUTO].invoke()
        self.assertEqual(dialog._proxy_detail.winfo_manager(), "")

    # -- the secret --------------------------------------------------------

    def test_the_password_never_reaches_the_spec_and_the_entry_is_masked(self):
        dialog = self._dialog()
        self._fill_manual(dialog, kind="http", user="amy", password=SECRET)
        self.assertEqual(dialog._proxy_password_entry.cget("show"), "*")
        dialog._on_ok()
        self.assertEqual(dialog.result.proxy, "http://amy@proxy.test:8080")
        self.assertNotIn(SECRET, dialog.result.proxy)
        self.assertEqual(dialog.result.proxy_password, SECRET)

    def test_reopening_restores_type_host_port_user_and_password(self):
        dialog = self._dialog()
        self._fill_manual(dialog, kind="socks4a", host="10.0.0.5", port="1111",
                          user="amy", password=SECRET)
        dialog._on_ok()
        saved = dialog.result
        self.assertEqual(saved.proxy, "socks4a://amy@10.0.0.5:1111")

        again = self._dialog(proxy=saved.proxy, proxy_password=saved.proxy_password)
        self.assertEqual(again._proxy_mode_var.get(), PROXY_MANUAL)
        self.assertEqual(again._proxy_type_var.get(), "SOCKS4a")
        self.assertEqual(again._proxy_host_var.get(), "10.0.0.5")
        self.assertEqual(again._proxy_port_var.get(), "1111")
        self.assertEqual(again._proxy_user_var.get(), "amy")
        self.assertEqual(again._proxy_password_var.get(), SECRET)
        self.assertEqual(again._proxy_password_entry.cget("show"), "*",
                         "a restored password would be readable on screen")
        self.assertEqual(again._proxy_note_var.get(), "")
        # A restored port that is not the default for its type stays put across a type change.
        self._pick_type(again, "socks5")
        self.assertEqual(again._proxy_port_var.get(), "1111")

    def test_junk_in_the_config_opens_as_automatic_with_an_explanation(self):
        # A bare host is a valid HTTP proxy to parse_spec, so the junk has to be a string the
        # parser genuinely rejects; an unsupported scheme is the simplest one.
        dialog = self._dialog(proxy="ftp://not-a-proxy.invalid:21", proxy_password=SECRET)
        self.assertEqual(dialog._proxy_mode_var.get(), PROXY_AUTO)
        self.assertIn("ftp://not-a-proxy.invalid:21", dialog._proxy_note_var.get())
        self.assertEqual(dialog._proxy_detail.winfo_manager(), "")
        self.assertEqual(dialog._proxy_password_var.get(), "")
        dialog._on_ok()
        self.assertEqual(dialog.result.proxy, "")
        self.assertEqual(dialog.result.proxy_password, "")

    def test_direct_word_in_any_case_restores_no_proxy(self):
        dialog = self._dialog(proxy="Direct")
        self.assertEqual(dialog._proxy_mode_var.get(), PROXY_DIRECT)

    # -- validation --------------------------------------------------------

    def test_blank_host_keeps_the_dialog_open_and_saves_nothing(self):
        dialog = self._dialog(proxy="socks5://amy@proxy.test:1080", proxy_password=SECRET)
        self.assertEqual(dialog._proxy_mode_var.get(), PROXY_MANUAL)
        dialog._proxy_host_var.set("   ")
        dialog._proxy_test_button.invoke()
        self.assertEqual(dialog._error_var.get(), TEXT["settings_proxy_no_host"])
        dialog._on_ok()
        self.assertIsNone(dialog.result)
        self.assertTrue(dialog.window.winfo_exists())
        self.assertEqual(dialog._error_var.get(), TEXT["settings_proxy_no_host"])
        # Nothing half-filled was written back into the fields either.
        self.assertEqual(dialog._proxy_mode_var.get(), PROXY_MANUAL)

    def test_a_bad_port_keeps_the_dialog_open_with_the_parser_reason(self):
        for port, hint in (("0", "range"), ("70000", "range"), ("abc", "number"),
                           ("", None)):
            with self.subTest(port=port):
                dialog = self._dialog()
                self._fill_manual(dialog, kind="http", port=port)
                dialog._on_ok()
                if hint is None:
                    # An empty port is not junk, it is "use the default".
                    self.assertIsNotNone(dialog.result, port)
                    self.assertEqual(dialog.result.proxy, "http://proxy.test:8080")
                    continue
                self.assertIsNone(dialog.result, port)
                self.assertTrue(dialog.window.winfo_exists(), port)
                self.assertIn(hint, dialog._error_var.get(), port)
                self.assertNotEqual(dialog._error_var.get(), "", port)

    def test_a_host_with_spaces_is_rejected(self):
        dialog = self._dialog()
        self._fill_manual(dialog, host="proxy test")
        dialog._on_ok()
        self.assertIsNone(dialog.result)
        self.assertIn("whitespace", dialog._error_var.get())

    # -- the test button ---------------------------------------------------

    def _patch_probe(self, *, error=None, sock=None, blocker=None):
        seen: list = []

        def fake(endpoint_arg, timeout):
            seen.append({"endpoint": endpoint_arg, "timeout": timeout,
                         "thread": threading.current_thread().name,
                         "ident": threading.get_ident()})
            if blocker is not None:
                blocker.wait(5.0)
            if error is not None:
                raise error
            return sock if sock is not None else FakeSocket(b"\x05\x00")

        patcher = patch.object(proxy_util, "connect_socket", fake)
        patcher.start()
        self.addCleanup(patcher.stop)
        return seen

    def test_connection_test_reports_a_refusal_off_the_main_thread_without_the_password(self):
        dialog = self._dialog()
        self._fill_manual(dialog, kind="socks5", user="amy", password=SECRET)
        seen = self._patch_probe(error=proxy_util.ProxyError("refused", phase="connect"))
        dialog._proxy_test_button.invoke()
        self.assertEqual(dialog._proxy_result_var.get(), TEXT["settings_proxy_testing"])
        self.assertIn("disabled", dialog._proxy_test_button.state())
        self.assertTrue(self._wait_for(lambda: not dialog._proxy_busy),
                        "the proxy test never came back to the Tk thread")
        self.assertEqual(dialog._proxy_result_var.get(),
                         TEXT["settings_proxy_failed"].format(reason="refused"))
        self.assertNotIn(SECRET, dialog._proxy_result_var.get())
        self.assertEqual(len(seen), 1)
        self.assertNotEqual(seen[0]["ident"], self.main_ident,
                            "the proxy probe ran on the Tk thread")
        self.assertNotEqual(seen[0]["thread"], "MainThread")
        self.assertEqual(seen[0]["timeout"], dialog_mod.PROXY_TEST_TIMEOUT)
        # The endpoint handed to the transport carries no password in its display form.
        self.assertEqual(seen[0]["endpoint"].display, "socks5://proxy.test:1080")
        self.assertNotIn(SECRET, seen[0]["endpoint"].display)
        self.assertNotIn(SECRET, dialog._error_var.get())
        self.assertNotIn("disabled", dialog._proxy_test_button.state(),
                         "the button stayed disabled after the failure")

    def test_connection_test_reports_a_reachable_proxy(self):
        dialog = self._dialog()
        self._fill_manual(dialog, kind="http")
        seen = self._patch_probe(sock=FakeSocket())
        dialog._proxy_test_button.invoke()
        self.assertTrue(self._wait_for(lambda: not dialog._proxy_busy))
        self.assertEqual(dialog._proxy_result_var.get(),
                         TEXT["settings_proxy_ok"].format(proxy="http://proxy.test:8080"))
        self.assertNotIn(SECRET, dialog._proxy_result_var.get())
        self.assertNotEqual(seen[0]["ident"], self.main_ident)

    def test_connection_test_reports_a_socks5_proxy_that_wants_credentials(self):
        dialog = self._dialog()
        self._fill_manual(dialog, kind="socks5", user="amy")
        self._patch_probe(sock=FakeSocket(b"\x05\x02"))
        dialog._proxy_test_button.invoke()
        self.assertTrue(self._wait_for(lambda: not dialog._proxy_busy))
        self.assertEqual(dialog._proxy_result_var.get(),
                         TEXT["settings_proxy_ok_wants_auth"].format(
                             proxy="socks5://proxy.test:1080"))

    def test_connection_test_validates_before_it_dials_anything(self):
        dialog = self._dialog()
        self._fill_manual(dialog, kind="http", host="", port="99999")
        seen = self._patch_probe(sock=FakeSocket())
        dialog._proxy_test_button.invoke()
        self.assertEqual(seen, [], "the probe ran for an invalid proxy")
        self.assertEqual(dialog._proxy_result_var.get(), "")
        self.assertEqual(dialog._error_var.get(), TEXT["settings_proxy_no_host"])
        self.assertFalse(dialog._proxy_busy)

    def test_an_unexpected_exception_still_comes_back_as_a_failure_line(self):
        dialog = self._dialog()
        self._fill_manual(dialog, kind="http", password=SECRET)
        self._patch_probe(error=RuntimeError(f"boom {SECRET}"))
        dialog._proxy_test_button.invoke()
        self.assertTrue(self._wait_for(lambda: not dialog._proxy_busy))
        text = dialog._proxy_result_var.get()
        self.assertEqual(text, TEXT["settings_proxy_failed"].format(reason="boom ***"))
        self.assertNotIn(SECRET, text, text)

    def test_closing_while_a_test_is_in_flight_leaves_no_pending_work(self):
        dialog = self._dialog()
        self._fill_manual(dialog, kind="http")
        release = threading.Event()
        self._patch_probe(sock=FakeSocket(), blocker=release)
        dialog._proxy_test_button.invoke()
        self.assertTrue(self._wait_for(lambda: dialog._proxy_busy))
        self.assertIsNotNone(dialog._proxy_poll_id, "the poll was never scheduled")
        dialog._on_cancel()
        self.assertIsNone(dialog._proxy_poll_id)
        self.assertIsNone(dialog._proxy_result_var)
        release.set()
        self._drain()
        self.assertEqual(self.root.tk.splitlist(self.root.tk.call("after", "info")), (),
                         "the proxy test left an after() timer behind")

    def test_a_wedged_probe_thread_is_eventually_given_up_on(self):
        """A worker that never returns must not leave the dialog polling forever."""
        dialog = self._dialog()
        self._fill_manual(dialog, kind="http")
        release = threading.Event()
        self._patch_probe(sock=FakeSocket(), blocker=release)
        with patch.object(dialog_mod, "PROXY_TEST_TIMEOUT", 0.0), \
                patch.object(dialog_mod, "PROXY_TEST_GRACE", 0.0):
            dialog._proxy_test_button.invoke()
            self.assertTrue(self._wait_for(lambda: not dialog._proxy_busy),
                            "the dialog never gave up on a wedged probe thread")
        self.assertIn(TEXT["settings_proxy_failed"].format(reason="the test did not finish"),
                      dialog._proxy_result_var.get())
        self.assertNotIn("disabled", dialog._proxy_test_button.state())
        release.set()
        self._drain()
        self.assertEqual(self.root.tk.splitlist(self.root.tk.call("after", "info")), ())

    def test_destroy_releases_the_new_variables(self):
        dialog = self._dialog()
        self._fill_manual(dialog, kind="socks5", user="amy", password=SECRET)
        dialog._on_ok()
        for name in ("_proxy_mode_var", "_proxy_type_var", "_proxy_host_var",
                     "_proxy_port_var", "_proxy_user_var", "_proxy_password_var",
                     "_proxy_note_var", "_proxy_result_var"):
            self.assertIsNone(getattr(dialog, name), name)
        gc.collect()

    def test_other_settings_still_round_trip(self):
        dialog = self._dialog()
        dialog._folder_var.set(str(Path(self._temp.name) / "other"))
        dialog._conns_var.set("12")
        dialog._concurrent_var.set("4")
        dialog._theme_var.set("Dark")
        dialog._on_ok()
        self.assertEqual(dialog.result.max_conns, 12)
        self.assertEqual(dialog.result.max_concurrent, 4)
        self.assertEqual(dialog.result.theme, "dark")
        self.assertEqual(dialog.result.api_token, "test-token")
        self.assertEqual(dialog.result.proxy, "")

    # -- v0.6.1: speed limit, finish notifications, queue-finish action -------

    def test_speed_zero_renders_as_unlimited(self) -> None:
        dialog = self._dialog(max_speed_kbps=0)
        self.assertEqual(dialog._speed_var.get(), "0")
        self.assertEqual(dialog._speed_hint_var.get(), TEXT["settings_speed_unlimited"])
        dialog._speed_var.set("250")
        self.assertEqual(dialog._speed_hint_var.get(), "")

    def test_speed_round_trips_through_a_reopen(self) -> None:
        dialog = self._dialog(max_speed_kbps=0)
        dialog._speed_var.set("250")
        dialog._on_ok()
        self.assertEqual(dialog.result.max_speed_kbps, 250)

        again = self._dialog(max_speed_kbps=dialog.result.max_speed_kbps)
        self.assertEqual(again._speed_var.get(), "250")
        self.assertEqual(again._speed_hint_var.get(), "")

    def test_every_queue_finish_option_persists(self) -> None:
        from amdownloader.ui.settings_dialog import QUEUE_LABELS
        for value, label in QUEUE_LABELS.items():
            with self.subTest(value=value):
                dialog = self._dialog()
                dialog._queue_action_var.set(label)
                dialog._on_ok()
                self.assertEqual(dialog.result.on_queue_finish, value)
                # And it reopens showing the same label.
                again = self._dialog(on_queue_finish=value)
                self.assertEqual(again._queue_action_var.get(), label)

    def test_notify_toggle_persists_both_ways(self) -> None:
        dialog = self._dialog()
        dialog._notify_var.set(False)
        dialog._on_ok()
        self.assertIs(dialog.result.notify_on_finish, False)

        dialog = self._dialog(notify_on_finish=False)
        self.assertFalse(dialog._notify_var.get())
        dialog._notify_var.set(True)
        dialog._on_ok()
        self.assertIs(dialog.result.notify_on_finish, True)

    # -- v0.6.1: per-host request profiles ------------------------------------

    def test_auto_organise_checkbox_round_trips(self) -> None:
        dialog = self._dialog()
        self.assertIs(dialog._organise_var.get(), False)  # default off
        dialog._organise_var.set(True)
        dialog._on_ok()
        self.assertIs(dialog.result.auto_organise, True)
        again = self._dialog(auto_organise=True)
        self.assertTrue(again._organise_var.get())

    def test_profile_rows_round_trip_untouched(self) -> None:
        profiles = {
            "a.com": {"referer": "https://ref-a", "user_agent": "UA-a",
                      "cookies": "sid=1; theme=dark"},
            "b.org": {"user_agent": "only-ua"},
        }
        dialog = self._dialog(host_profiles=profiles)
        # Two rows were rebuilt from settings, in stored order, values verbatim.
        self.assertEqual([row["host"].get() for row in dialog._profile_rows],
                         ["a.com", "b.org"])
        first = dialog._profile_rows[0]
        self.assertEqual(first["referer"].get(), "https://ref-a")
        self.assertEqual(first["user_agent"].get(), "UA-a")
        self.assertEqual(first["cookies"].get(), "sid=1; theme=dark")
        dialog._on_ok()
        self.assertEqual(dialog.result.host_profiles, profiles)
        # Destroy released the rows like every other variable in this dialog.
        self.assertEqual(dialog._profile_rows, [])
        self.assertIsNone(dialog._profile_inner)

    def test_profile_cookies_are_masked_and_the_toggle_reveals_them(self) -> None:
        dialog = self._dialog(host_profiles={"a.com": {"cookies": SECRET}})
        row = dialog._profile_rows[0]
        self.assertEqual(row["cookie_entry"].cget("show"), "*",
                         "a restored cookie would be readable on screen")
        row["toggle"].invoke()  # Show
        self.assertEqual(row["cookie_entry"].cget("show"), "")
        self.assertEqual(row["toggle"].cget("text"), TEXT["profile_hide"])
        row["toggle"].invoke()  # Hide again
        self.assertEqual(row["cookie_entry"].cget("show"), "*")
        self.assertEqual(row["toggle"].cget("text"), TEXT["profile_show"])
        # Masking is display only: the saved value survives intact.
        dialog._on_ok()
        self.assertEqual(dialog.result.host_profiles["a.com"]["cookies"], SECRET)

    def test_fully_blank_rows_are_dropped_on_save(self) -> None:
        dialog = self._dialog(host_profiles={"keep.com": {"referer": "https://k"}})
        dialog._add_profile_row()          # empty row via the Add button path
        dialog._add_profile_row()          # and a second one
        self.assertEqual(len(dialog._profile_rows), 3)
        dialog._on_ok()
        self.assertIsNotNone(dialog.result)
        self.assertEqual(dialog.result.host_profiles, {"keep.com": {"referer": "https://k"}})

    def test_a_malformed_host_blocks_ok_with_the_inline_message(self) -> None:
        for bad in ("http://x.com", "bad host", "host:8080", "path/host"):
            with self.subTest(bad=bad):
                dialog = self._dialog()
                dialog._add_profile_row({"host": bad, "referer": "https://r"})
                dialog._on_ok()
                self.assertIsNone(dialog.result, bad)
                self.assertTrue(dialog.window.winfo_exists(), bad)
                self.assertEqual(dialog._error_var.get(), TEXT["profile_bad_host"])

    def test_duplicate_hosts_block_ok(self) -> None:
        dialog = self._dialog()
        dialog._add_profile_row({"host": "dup.com", "referer": "https://one"})
        dialog._add_profile_row({"host": "DUP.com", "user_agent": "two"})
        dialog._on_ok()
        self.assertIsNone(dialog.result)
        self.assertIn("dup.com", dialog._error_var.get())
        self.assertEqual(dialog._error_var.get(), TEXT["profile_duplicate"].format(
            host="dup.com"))

    def test_adding_to_the_dialog_and_removing_a_row_works(self) -> None:
        dialog = self._dialog(host_profiles={"gone.com": {"referer": "https://g"}})
        (row,) = dialog._profile_rows
        dialog._remove_profile_row(row)
        self.assertEqual(dialog._profile_rows, [])
        dialog._add_profile_row({"host": "new.io", "cookies": "c=1"})
        dialog._on_ok()
        self.assertEqual(dialog.result.host_profiles, {"new.io": {"cookies": "c=1"}})


if __name__ == "__main__":
    unittest.main()
