"""Hostile filenames must never escape the download directory or hit a device name."""

from __future__ import annotations

import unittest
from pathlib import Path

from amdownloader.fs.naming import (
    DEFAULT_NAME,
    MAX_FILENAME,
    filename_from_content_disposition,
    filename_from_url,
    safe_target,
    sanitize_filename,
    unique_path,
)


class SanitizeFilenameTests(unittest.TestCase):
    def test_path_traversal_collapses_to_basename(self) -> None:
        cases = {
            "../../../Windows/System32/evil.dll": "evil.dll",
            "..\\..\\Windows\\System32\\evil.dll": "evil.dll",
            "/etc/passwd": "passwd",
            "C:\\Windows\\System32\\evil.dll": "evil.dll",
            "C:evil.dll": "evil.dll",
        }
        for hostile, expected in cases.items():
            self.assertEqual(sanitize_filename(hostile), expected, hostile)
            self.assertNotIn("/", sanitize_filename(hostile))
            self.assertNotIn("\\", sanitize_filename(hostile))

    def test_dot_names_fall_back_to_default(self) -> None:
        for name in (".", "..", "", "   ", ". ", None):
            self.assertEqual(sanitize_filename(name), DEFAULT_NAME)

    def test_reserved_device_names_are_escaped(self) -> None:
        self.assertEqual(sanitize_filename("CON"), "_CON")
        self.assertEqual(sanitize_filename("con"), "_con")
        self.assertEqual(sanitize_filename("CON.txt"), "_CON.txt")
        self.assertEqual(sanitize_filename("PRN.doc"), "_PRN.doc")
        self.assertEqual(sanitize_filename("AUX"), "_AUX")
        self.assertEqual(sanitize_filename("NUL"), "_NUL")
        self.assertEqual(sanitize_filename("COM1"), "_COM1")
        self.assertEqual(sanitize_filename("COM9.tar.gz"), "_COM9.tar.gz")
        self.assertEqual(sanitize_filename("LPT1"), "_LPT1")
        # Not a device name: only the exact base collides.
        self.assertEqual(sanitize_filename("CONSOLE.txt"), "CONSOLE.txt")

    def test_ntfs_alternate_data_stream_colon_is_neutralised(self) -> None:
        self.assertEqual(sanitize_filename("file.txt:evil"), "file.txt_evil")
        self.assertNotIn(":", sanitize_filename("report.pdf:stream"))

    def test_trailing_dots_and_spaces_removed(self) -> None:
        self.assertEqual(sanitize_filename("report."), "report")
        self.assertEqual(sanitize_filename("report. "), "report")
        self.assertEqual(sanitize_filename("report.txt."), "report.txt")
        self.assertEqual(sanitize_filename("report   "), "report")

    def test_illegal_characters_replaced(self) -> None:
        self.assertEqual(sanitize_filename('a<b>c:d"e|f?g*h'), "a_b_c_d_e_f_g_h")

    def test_control_characters_removed(self) -> None:
        self.assertEqual(sanitize_filename("evil\x00\x1fname.txt"), "evilname.txt")

    def test_long_names_preserve_extension_and_max_length(self) -> None:
        name = sanitize_filename("a" * 300 + ".pdf")
        self.assertLessEqual(len(name), MAX_FILENAME)
        self.assertTrue(name.endswith(".pdf"), name)
        huge_extension = sanitize_filename("x" * 10 + "." + "y" * 200)
        self.assertLessEqual(len(huge_extension), MAX_FILENAME)

    def test_unicode_is_preserved(self) -> None:
        self.assertEqual(sanitize_filename("файл-ü.txt"), "файл-ü.txt")

    def test_custom_max_length(self) -> None:
        self.assertLessEqual(len(sanitize_filename("a" * 50 + ".txt", max_length=20)), 20)


class ContentDispositionTests(unittest.TestCase):
    def test_plain_quoted(self) -> None:
        self.assertEqual(
            filename_from_content_disposition('attachment; filename="report.pdf"'),
            "report.pdf")

    def test_plain_unquoted(self) -> None:
        self.assertEqual(
            filename_from_content_disposition("attachment; filename=report.pdf"), "report.pdf")

    def test_rfc5987(self) -> None:
        self.assertEqual(
            filename_from_content_disposition(
                "attachment; filename*=UTF-8''%E2%82%AC%20rates.txt"),
            "\u20ac rates.txt")

    def test_missing_or_empty(self) -> None:
        self.assertIsNone(filename_from_content_disposition(None))
        self.assertIsNone(filename_from_content_disposition(""))
        self.assertIsNone(filename_from_content_disposition("attachment"))

    def test_hostile_value_is_caught_by_sanitizer(self) -> None:
        raw = filename_from_content_disposition(
            'attachment; filename="../../../Windows/System32/evil.dll"')
        self.assertEqual(sanitize_filename(raw), "evil.dll")


class FilenameFromUrlTests(unittest.TestCase):
    def test_percent_decoding_and_default(self) -> None:
        self.assertEqual(filename_from_url("https://h/a/My%20File.zip"), "My File.zip")
        self.assertEqual(filename_from_url("https://h/"), DEFAULT_NAME)


class SafeTargetTests(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile
        self._handle = tempfile.TemporaryDirectory(prefix="amdl-naming-")
        self.base = Path(self._handle.name).resolve()

    def tearDown(self) -> None:
        self._handle.cleanup()

    def assert_inside(self, target: Path) -> None:
        self.assertEqual(target.parent, self.base)

    def test_traversal_stays_inside(self) -> None:
        for hostile in ("../../../Windows/System32/evil.dll",
                        "..\\..\\Windows\\evil.dll",
                        "sub/dir/evil.dll",
                        "C:\\Windows\\evil.dll"):
            target = safe_target(self.base, hostile)
            self.assert_inside(target)
            self.assertEqual(target.name, "evil.dll")

    def test_device_names_stay_inside(self) -> None:
        for hostile in ("CON.txt", "COM1", "NUL", "name."):
            target = safe_target(self.base, hostile)
            self.assert_inside(target)
            self.assertNotEqual(target.name, "." )
            self.assertNotIn(target.name.split(".")[0].upper(),
                             {"CON", "PRN", "AUX", "NUL", "COM1", "LPT1"})

    def test_very_long_name_stays_inside(self) -> None:
        target = safe_target(self.base, "a" * 400 + ".bin")
        self.assert_inside(target)
        self.assertLessEqual(len(target.name), MAX_FILENAME)


class UniquePathTests(unittest.TestCase):
    def test_creates_numbered_alternative(self) -> None:
        import tempfile
        with tempfile.TemporaryDirectory(prefix="amdl-unique-") as raw:
            base = Path(raw)
            first = base / "file.txt"
            self.assertEqual(unique_path(first), first)
            first.write_bytes(b"x")
            second = unique_path(first)
            self.assertEqual(second.name, "file (1).txt")
            second.write_bytes(b"x")
            self.assertEqual(unique_path(first).name, "file (2).txt")


if __name__ == "__main__":
    unittest.main()
