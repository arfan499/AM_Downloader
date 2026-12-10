"""Pure presentation formatting: bytes, speed, ETA, percentages, state labels.

No Tk is created here.  The last two tests read the module sources and assert that the
presenter and the controller really do not import tkinter.
"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path
from types import SimpleNamespace

import amdownloader.ui.presenters as presenters
from amdownloader.ui.presenters import (
    SORT_COLUMNS,
    eta_seconds,
    format_eta,
    format_size,
    format_speed,
    host_label,
    matches_filter,
    name_label,
    percent_text,
    percent_value,
    size_pair,
    sort_key,
    state_label,
    status_text,
)


def _view(**kwargs):
    """A minimal row carrying the fields sort_key/matches_filter read, with safe defaults."""
    base = dict(id="x", name="x.bin", path=r"C:\d\x.bin", url="https://example.com/x.bin",
                host="example.com", size=100, downloaded=0, state="active", conns=4)
    base.update(kwargs)
    return SimpleNamespace(**base)


def _live(**kwargs):
    base = dict(downloaded=0, total=100, speed=0.0, active_workers=0)
    base.update(kwargs)
    return SimpleNamespace(**base)


class SortKeyTestCase(unittest.TestCase):
    def test_text_columns_are_case_insensitive(self):
        # name/state/host sort by their display text, folded so case never matters.  The name
        # column comes from the path's basename, so the path is what varies here.
        self.assertLess(sort_key("name", _view(path=r"C:\d\Alpha.bin"), None),
                        sort_key("name", _view(path=r"C:\d\beta.bin"), None))
        self.assertEqual(sort_key("name", _view(path=r"C:\d\A.bin"), None),
                         sort_key("name", _view(path=r"C:\d\a.bin"), None))
        self.assertLess(sort_key("host", _view(host="a.com"), None),
                        sort_key("host", _view(host="B.com"), None))
        self.assertLess(sort_key("state", _view(state="active"), None),
                        sort_key("state", _view(state="queued"), None))

    def test_size_puts_none_last_ascending(self):
        # None is the last group in ascending order; known sizes sort by byte count.
        known = sort_key("size", _view(size=500), None)
        none = sort_key("size", _view(size=None), None)
        self.assertLess(known, none)
        self.assertLess(sort_key("size", _view(size=1), None), known)

    def test_progress_treats_unknown_total_as_zero(self):
        # An unknown total (None) is 0.0, not an error; a known fraction sorts above it.
        self.assertEqual(sort_key("progress", _view(size=None, downloaded=10),
                                  _live(total=None, downloaded=10)), (0.0,))
        self.assertLess(sort_key("progress", _view(), _live(downloaded=1, total=100)),
                        sort_key("progress", _view(), _live(downloaded=90, total=100)))

    def test_speed_and_conns_fall_back_without_a_sample(self):
        self.assertEqual(sort_key("speed", _view(), None), (0.0,))
        self.assertEqual(sort_key("speed", _view(), _live(speed=2048.0)), (2048.0,))
        # conns uses the live active workers, else the configured view.conns.
        self.assertEqual(sort_key("conns", _view(conns=8), _live(active_workers=3)), (3,))
        self.assertEqual(sort_key("conns", _view(conns=8), None), (8,))

    def test_eta_unknown_sorts_last(self):
        # No sample / unknown total / no speed all mean "unknown remaining" = +inf.
        self.assertEqual(sort_key("eta", _view(), None), (float("inf"),))
        self.assertLess(sort_key("eta", _view(), _live(downloaded=50, total=100, speed=10.0)),
                        sort_key("eta", _view(), _live(downloaded=50, total=100, speed=0.0)))

    def test_no_column_ever_raises_or_mixes_types(self):
        # Rows with None sizes, unknown totals and missing samples must be sortable together.
        rows = [
            _view(size=None, state="queued"),
            _view(size=0, state="active"),
            _view(size=10_000, state="complete"),
        ]
        lives = [None, _live(total=None, speed=None, active_workers=None),
                 _live(downloaded=1, total=10, speed=5.0, active_workers=2)]
        for column in SORT_COLUMNS:
            keys = [sort_key(column, row, lives[i % len(lives)])
                    for i, row in enumerate(rows)]
            # every key is a tuple; sorting the whole set never raises a TypeError.
            self.assertTrue(all(isinstance(k, tuple) for k in keys),
                            f"{column} must return a tuple")
            self.assertEqual(len(sorted(keys)), len(keys),
                             f"{column} produced incomparable keys")

    def test_two_different_columns_both_return_tuples(self):
        # The caller concatenates a (name, id) tiebreaker, so each key must be a tuple.
        for column in SORT_COLUMNS:
            key = sort_key(column, _view(), _live())
            self.assertIsInstance(key, tuple, f"{column} key must be a tuple")
            # concatenating with the tiebreaker stays comparable to itself.
            combined = key + ("a", "x")
            self.assertEqual(sorted([combined, combined]), [combined, combined])


class MatchesFilterTestCase(unittest.TestCase):
    def test_empty_needle_matches_everything(self):
        for needle in ("", "   ", None):
            self.assertTrue(matches_filter(_view(name="whatever"), needle))

    def test_case_insensitive_name_match(self):
        # The name column is the path's basename: matching it (case-insensitively) is enough
        # even when the host and URL do not contain the needle.
        view = _view(path=r"C:\files\Report.PDF", host="a.com", url="https://a.com/1")
        self.assertTrue(matches_filter(view, "report"))
        self.assertTrue(matches_filter(view, "REPORT.PDF"))
        self.assertTrue(matches_filter(_view(path=r"C:\d\BigFile.zip"), "bigfile"))

    def test_host_and_url_match(self):
        self.assertTrue(matches_filter(_view(host="cdn.example.com"), "EXAMPLE"))
        self.assertTrue(matches_filter(_view(url="https://a.com/deep/path?q=1"), "deep"))

    def test_path_matches_but_unrelated_does_not(self):
        self.assertTrue(matches_filter(_view(path="C:\\Downloads\\movie.mp4"), "downloads"))
        self.assertFalse(matches_filter(_view(name="a.bin", path="C:\\d\\a.bin",
                                              host="a.com", url="https://a.com/a"), "zzz"))


class SizeFormattingTestCase(unittest.TestCase):
    def test_zero_bytes(self) -> None:
        self.assertEqual(format_size(0), "0 B")

    def test_plain_bytes(self) -> None:
        self.assertEqual(format_size(1), "1 B")
        self.assertEqual(format_size(512), "512 B")
        self.assertEqual(format_size(1023), "1023 B")

    def test_kilobyte_boundary(self) -> None:
        self.assertEqual(format_size(1024), "1.0 KB")
        self.assertEqual(format_size(1536), "1.5 KB")

    def test_larger_units(self) -> None:
        self.assertEqual(format_size(10 * 1024 ** 2), "10.0 MB")
        self.assertEqual(format_size(3 * 1024 ** 3), "3.0 GB")

    def test_unknown_and_negative(self) -> None:
        self.assertEqual(format_size(None), "?")
        self.assertEqual(format_size(-5), "?")


class SpeedFormattingTestCase(unittest.TestCase):
    def test_speed_strings(self) -> None:
        self.assertEqual(format_speed(0), "0 B/s")
        self.assertEqual(format_speed(1536), "1.5 KB/s")
        self.assertEqual(format_speed(1024 ** 2), "1.0 MB/s")

    def test_unknown_speed(self) -> None:
        self.assertEqual(format_speed(None), "?")
        self.assertEqual(format_speed(-1), "?")


class EtaFormattingTestCase(unittest.TestCase):
    def test_unknown_eta(self) -> None:
        self.assertEqual(format_eta(None), "--")
        self.assertEqual(format_eta(-1), "--")

    def test_seconds_minutes_hours(self) -> None:
        self.assertEqual(format_eta(0), "0s")
        self.assertEqual(format_eta(5), "5s")
        self.assertEqual(format_eta(134), "2m 14s")
        self.assertEqual(format_eta(3600), "1h 00m")
        self.assertEqual(format_eta(3661), "1h 01m")

    def test_eta_seconds(self) -> None:
        self.assertIsNone(eta_seconds(0, None, 100))
        self.assertIsNone(eta_seconds(0, 100, None))
        self.assertIsNone(eta_seconds(0, 100, 0))
        self.assertEqual(eta_seconds(1000, 2000, 500), 2.0)
        self.assertEqual(eta_seconds(2000, 2000, 500), 0.0)


class PercentFormattingTestCase(unittest.TestCase):
    def test_percent_value(self) -> None:
        self.assertEqual(percent_value(0, 0), 0.0)
        self.assertEqual(percent_value(0, None), 0.0)
        self.assertEqual(percent_value(50, 200), 25.0)
        self.assertEqual(percent_value(300, 200), 100.0)

    def test_percent_text(self) -> None:
        self.assertEqual(percent_text(45, 100), "45.0%")
        self.assertEqual(percent_text(0, 0), "100.0%")
        self.assertEqual(percent_text(0, None), "--")

    def test_size_pair(self) -> None:
        self.assertEqual(size_pair(0, None), "0 B")
        self.assertEqual(size_pair(1024, 2048), "1.0 KB / 2.0 KB")


class LabelFormattingTestCase(unittest.TestCase):
    def test_known_states(self) -> None:
        self.assertEqual(state_label("queued"), "Queued")
        self.assertEqual(state_label("active"), "Downloading")
        self.assertEqual(state_label("paused"), "Paused")
        self.assertEqual(state_label("complete"), "Complete")
        self.assertEqual(state_label("failed"), "Failed")
        self.assertEqual(state_label("canceled"), "Canceled")

    def test_unknown_state_falls_back(self) -> None:
        self.assertEqual(state_label("odd_state"), "Odd State")
        self.assertEqual(state_label(""), "Unknown")

    def test_host_label(self) -> None:
        self.assertEqual(host_label("https://example.com/file.bin"), "example.com")
        self.assertEqual(host_label("https://example.com:8443/file.bin"),
                         "example.com:8443")
        self.assertEqual(host_label("not a url"), "?")

    def test_name_label(self) -> None:
        self.assertEqual(name_label(r"C:\Downloads\archive.zip"), "archive.zip")
        self.assertEqual(name_label("archive.zip"), "archive.zip")
        self.assertEqual(name_label("", "fallback.bin"), "fallback.bin")

    def test_status_text(self) -> None:
        text = status_text(1536, 2, 5)
        self.assertIn("1.5 KB/s", text)
        self.assertIn("2 active", text)
        self.assertIn("5 total", text)


class LayeringTestCase(unittest.TestCase):
    """The presenter and controller modules must not drag Tk into headless code."""

    @staticmethod
    def _imported_modules(module: object) -> set[str]:
        source = Path(module.__file__).read_text(encoding="utf-8")  # type: ignore[attr-defined]
        tree = ast.parse(source)
        modules: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                modules.update(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                modules.add(node.module)
        return modules

    def test_presenters_does_not_import_tkinter(self) -> None:
        modules = self._imported_modules(presenters)
        self.assertNotIn("tkinter", modules)

    def test_controller_does_not_import_tkinter(self) -> None:
        from amdownloader.app import controller

        modules = self._imported_modules(controller)
        self.assertNotIn("tkinter", modules)

    def test_connections_text_shows_live_out_of_configured(self) -> None:
        self.assertEqual(presenters.connections_text(0, 8), "0/8")
        self.assertEqual(presenters.connections_text(6, 8), "6/8")
        self.assertEqual(presenters.connections_text(8, 8), "8/8")
        # Never render a negative or nonsense count in the table.
        self.assertEqual(presenters.connections_text(-3, 8), "0/8")

    def test_status_text_includes_connection_count(self) -> None:
        text = presenters.status_text(1024.0, active=2, total=5, connections=11)
        self.assertIn("11 conns", text)
        self.assertIn("2 active", text)
        self.assertIn("5 total", text)


if __name__ == "__main__":
    unittest.main()
