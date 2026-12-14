"""Unit tests for ``amdownloader.ui.tray``.

None of these construct a real window or notify icon: the Windows-gated paths are exercised
with the platform predicate patched off, and the pure helpers are checked directly.  A real,
on-Windows tray lifecycle is covered by the headless gate run outside the suite.
"""

import ctypes
import unittest
from unittest.mock import patch

from amdownloader.ui import tray
from amdownloader.ui.tray import (
    TrayIcon,
    WM_APP,
    WM_CLOSE,
    WM_CONTEXTMENU,
    WM_DESTROY,
    WM_LBUTTONDBLCLK,
    WM_LBUTTONUP,
    WM_NULL,
    WM_RBUTTONUP,
    WM_TIMER,
    WM_USER,
    _NotifyIconDataW,
    _WndClassExW,
    _on_windows,
    command_for_event,
)


class CommandForEventTests(unittest.TestCase):
    def test_left_button_restores(self):
        self.assertEqual(command_for_event(WM_LBUTTONUP), "restore")
        self.assertEqual(command_for_event(WM_LBUTTONDBLCLK), "restore")

    def test_right_button_and_context_open_menu(self):
        self.assertEqual(command_for_event(WM_RBUTTONUP), "menu")
        self.assertEqual(command_for_event(WM_CONTEXTMENU), "menu")

    def test_other_events_ignored(self):
        # A representative unknown plus several known non-mouse messages.
        self.assertIsNone(command_for_event(WM_USER))
        self.assertIsNone(command_for_event(WM_APP))
        self.assertIsNone(command_for_event(WM_CLOSE))
        self.assertIsNone(command_for_event(WM_DESTROY))
        self.assertIsNone(command_for_event(WM_NULL))
        self.assertIsNone(command_for_event(WM_TIMER))
        self.assertIsNone(command_for_event(0xDEAD))


class StructureLayoutTests(unittest.TestCase):
    def test_sizes_non_zero_and_cbsize_fields_align(self):
        for cls in (_NotifyIconDataW, _WndClassExW):
            size = ctypes.sizeof(cls)
            self.assertGreater(size, 0)
            # The first field must be a uint32 cbSize at offset 0, so callers can stamp it.
            cb = getattr(cls, "cbSize")
            self.assertEqual(cb.offset, 0)
            self.assertIsInstance(size, int)

    def test_cbsize_round_trips(self):
        for cls in (_NotifyIconDataW, _WndClassExW):
            inst = cls()
            inst.cbSize = ctypes.sizeof(inst)
            self.assertEqual(inst.cbSize, ctypes.sizeof(cls))


class TrayIconLifecycleTests(unittest.TestCase):
    def test_start_is_false_off_windows_and_alive_stays_false(self):
        with patch.object(tray, "_on_windows", return_value=False):
            t = TrayIcon()
            self.assertFalse(t.start())
            self.assertFalse(t.alive)
            # A second start on a dead tray is still False, and stop is safe.
            self.assertFalse(t.start())

    def test_stop_twice_is_safe_without_a_started_thread(self):
        t = TrayIcon()
        t.stop()
        t.stop()
        self.assertFalse(t.alive)

    def test_drain_events_returns_in_order_and_empties(self):
        t = TrayIcon()
        t._events.put("restore")
        t._events.put("quit")
        t._events.put("restore")
        self.assertEqual(t.drain_events(), ["restore", "quit", "restore"])
        self.assertEqual(t.drain_events(), [])

    def test_show_balloon_false_when_not_alive(self):
        t = TrayIcon()
        self.assertFalse(t.alive)
        self.assertFalse(t.show_balloon("t", "b"))


@unittest.skipUnless(_on_windows(), "Windows-only: a real notify icon is what proves the fix")
class RealTrayTests(unittest.TestCase):
    """The regression suite for the x64 HWND bug (a masked HWND_MESSAGE == 1400 ERROR_INVALID_WINDOW_HANDLE).

    This is the ONLY test that can catch a pointer-width/handle-mangling defect, because a fake
    or a mocked window class never calls the real Shell_NotifyIconW.  It briefly places a genuine
    icon in the notification area on purpose; ``stop()`` is registered as cleanup BEFORE the first
    assertion so an assertion failure can never leave the icon behind.
    """

    def test_real_tray_lifecycle(self):
        t = TrayIcon(tip="AM Downloader (tray proof)")
        self.addCleanup(t.stop)
        self.assertTrue(t.start(), "real TrayIcon.start() returned False")
        self.assertTrue(t.alive, "real TrayIcon is not alive after a successful start")
        self.assertTrue(t.show_balloon("AM Downloader", "tray proof"),
                        "show_balloon() failed against a live tray")
        self.assertIsInstance(t.drain_events(), list)
        t.stop()
        self.assertFalse(t.alive, "tray is still alive after stop()")
        t.stop()  # a second stop() must be safe


if __name__ == "__main__":
    unittest.main()
