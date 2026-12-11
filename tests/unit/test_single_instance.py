"""single_instance: the pure window matcher and the Windows single-instance guard.

Stdlib only, Windows-first, must never raise. The Windows-only assertions are skipped off-nt;
the pure matcher and the fail-open paths run everywhere.
"""

from __future__ import annotations

import os
import unittest

from amdownloader.app import single_instance


class MatcherTests(unittest.TestCase):
    """The window-selection rule, pinned without any real window."""

    def test_tk_toplevel_with_exact_title_matches(self):
        self.assertTrue(single_instance._matches("TkTopLevel", "AM Downloader", "AM Downloader"))

    def test_different_title_does_not_match(self):
        self.assertFalse(single_instance._matches("TkTopLevel", "AM Downloader - Add", "AM Downloader"))

    def test_different_class_does_not_match(self):
        self.assertFalse(single_instance._matches("Button", "AM Downloader", "AM Downloader"))

    def test_empty_title_does_not_match_nonempty_wanted(self):
        self.assertFalse(single_instance._matches("TkTopLevel", "", "AM Downloader"))


class CandidatePreferenceTests(unittest.TestCase):
    """The visible-beats-minimised selection rule, pinned with no real window.

    These cover the v0.6.2 dialog title-collision fix: the update-restart prompt shares the main
    window's class and title, so among matching windows a shown window must outrank a minimised one,
    while a minimised match is still restored when nothing is visible.
    """

    wanted = "AM Downloader"

    def test_normal_candidate_beats_iconic(self):
        # Iconic first, visible second: the visible one wins despite Z-order.
        candidates = [("TkTopLevel", self.wanted, True), ("TkTopLevel", self.wanted, False)]
        self.assertEqual(single_instance._select_candidate(candidates, self.wanted), 1)

    def test_only_iconic_candidates_returns_first(self):
        # Nothing visible: the first (minimised) match is still chosen so it gets restored.
        candidates = [("TkTopLevel", self.wanted, True), ("TkTopLevel", self.wanted, True)]
        self.assertEqual(single_instance._select_candidate(candidates, self.wanted), 0)

    def test_non_matching_candidates_are_skipped(self):
        # A wrong-class and a wrong-title window must never be selected, even if visible.
        candidates = [("Button", self.wanted, False), ("TkTopLevel", "Other", False),
                      ("TkTopLevel", self.wanted, True)]
        self.assertEqual(single_instance._select_candidate(candidates, self.wanted), 2)

    def test_empty_candidates_returns_none(self):
        self.assertIsNone(single_instance._select_candidate([], self.wanted))

    def test_no_match_at_all_returns_none(self):
        self.assertIsNone(single_instance._select_candidate(
            [("Button", "Nope", False)], self.wanted))

    def test_prefers_true_for_visible_match(self):
        self.assertTrue(single_instance._prefers("TkTopLevel", self.wanted, self.wanted, False))

    def test_prefers_false_for_iconic_match(self):
        self.assertFalse(single_instance._prefers("TkTopLevel", self.wanted, self.wanted, True))

    def test_prefers_false_for_non_match(self):
        self.assertFalse(single_instance._prefers("Button", "Nope", self.wanted, False))


class ActivateExistingTests(unittest.TestCase):
    """activate_existing must never raise and reports False when nothing matches."""

    def test_impossible_title_returns_false_without_raising(self):
        result = single_instance.activate_existing("AMDL no such window title 5b1f9c")
        self.assertIs(result, False)

    def test_impossible_title_after_foreground_rewrite_returns_false(self):
        """The foreground-escalation rewrite must still sweep, find nothing, and return False.

        The escalation lives in _raise_to_front, which is only reached when a window matched; a
        title no window has means the sweep finds zero candidates and the whole new path is
        skipped. This pins that the rewrite did not break the no-match contract.
        """
        self.assertIs(single_instance.activate_existing("AMDL missing window 7d2c40"), False)


class ImportNoSideEffectsTests(unittest.TestCase):
    """Importing the module must touch no Win32 API: every ctypes call is lazy and guarded."""

    def test_no_win32_binding_at_module_level(self):
        # ctypes / the DLL handles are imported *inside* the functions, so the module namespace
        # carries none of them - proof that import is a no-op on any platform, Windows or not.
        for name in ("ctypes", "wintypes", "user32", "kernel32"):
            self.assertFalse(hasattr(single_instance, name),
                             f"module bound {name!r} at import time (side effect)")


@unittest.skipUnless(os.name == "nt", "the foreground escalation is a Win32-only code path")
class RaiseToFrontTests(unittest.TestCase):
    """_raise_to_front must be fail-safe: a user32 that raises on everything never propagates."""

    class _Boom:
        def __getattr__(self, _name):
            raise OSError("no such user32 call")

    def test_every_call_failing_still_returns_false_without_raising(self):
        self.assertIs(single_instance._raise_to_front(self._Boom(), 12345), False)


@unittest.skipUnless(os.name == "nt", "single-instance mutexes are a Windows construct")
class AcquireWindowsTests(unittest.TestCase):
    """On Windows the guard is real: a second call in the SAME process is still 'us'."""

    def setUp(self):
        # A process-unique name so this test never collides with the app or another test, and so
        # the mutex it takes is one this process did not already hold.
        self.name = f"AMDL.UNIT.ACQUIRE.{os.getpid()}"

    def test_second_acquire_same_process_is_true_both_times(self):
        # Raw CreateMutexW returns ERROR_ALREADY_EXISTS (183) even for a second call from the *same*
        # process, so a naive acquire() would wrongly report another instance. The _HELD_NAMES guard
        # in single_instance must keep the second same-process call True.
        first = single_instance.acquire(self.name)
        second = single_instance.acquire(self.name)
        self.assertTrue(first, "first acquire of a fresh name should succeed")
        self.assertTrue(second, "same-process re-acquire must not be treated as another instance")

    def test_raw_second_mutex_reports_already_exists(self):
        # Documents why the guard exists: verified on this machine that the OS reports 183 for a
        # same-process second CreateMutexW of the same name.
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        mutex = f"Local\\AMDL.UNIT.RAW.{os.getpid()}"
        handle1 = kernel32.CreateMutexW(None, False, mutex)
        error1 = ctypes.get_last_error()
        handle2 = kernel32.CreateMutexW(None, False, mutex)
        error2 = ctypes.get_last_error()
        for handle in (handle1, handle2):
            if handle:
                kernel32.CloseHandle(handle)
        self.assertEqual(error1, 0, "first creation should not report already-exists")
        self.assertEqual(error2, single_instance._ERROR_ALREADY_EXISTS,
                         "same-process second call must report ERROR_ALREADY_EXISTS (183)")


@unittest.skipUnless(os.name != "nt", "fail-open path only reachable where the guard is absent")
class FailOpenNonWindowsTests(unittest.TestCase):
    """Off Windows there is no mutex/user32: acquire() disables the guard, never blocks startup."""

    def test_acquire_fails_open(self):
        self.assertTrue(single_instance.acquire("AMDL.UNIT.NONNT"))

    def test_activate_existing_reports_not_found(self):
        self.assertIs(single_instance.activate_existing("whatever"), False)


if __name__ == "__main__":
    unittest.main()
