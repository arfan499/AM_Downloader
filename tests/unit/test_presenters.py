"""Pure presentation formatting: bytes, speed, ETA, percentages, state labels.

No Tk is created here.  The last two tests read the module sources and assert that the
presenter and the controller really do not import tkinter.
"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

import amdownloader.ui.presenters as presenters
from amdownloader.ui.presenters import (
    eta_seconds,
    format_eta,
    format_size,
    format_speed,
    host_label,
    name_label,
    percent_text,
    percent_value,
    size_pair,
    state_label,
    status_text,
)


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
