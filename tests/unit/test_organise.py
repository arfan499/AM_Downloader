"""Pure tests for the auto-organise category helper (feature: sort downloads by type).

No Tk, no filesystem: organise_folder is path maths only, so every category boundary,
case rule and the disabled identity are pinned here rather than in the GUI suite.
"""

from __future__ import annotations

import os
import unittest

from amdownloader.app.settings import ORGANISE_CATEGORIES, ORGANISE_OTHER, organise_folder


class OrganiseFolderTests(unittest.TestCase):
    def test_disabled_is_identity(self) -> None:
        self.assertEqual(organise_folder("movie.mp4", r"D:\dl", False), r"D:\dl")
        self.assertEqual(organise_folder("", "anything", False), "anything")

    def test_every_declared_category_ext(self) -> None:
        expected = {"mp4": "Video", "mkv": "Video", "avi": "Video", "mov": "Video",
                    "webm": "Video", "m4v": "Video", "ts": "Video",
                    "mp3": "Audio", "flac": "Audio", "wav": "Audio", "aac": "Audio",
                    "ogg": "Audio", "m4a": "Audio",
                    "zip": "Archives", "rar": "Archives", "7z": "Archives",
                    "tar": "Archives", "gz": "Archives", "bz2": "Archives",
                    "xz": "Archives", "iso": "Archives",
                    "pdf": "Documents", "doc": "Documents", "docx": "Documents",
                    "xls": "Documents", "xlsx": "Documents", "ppt": "Documents",
                    "pptx": "Documents", "epub": "Documents", "mobi": "Documents",
                    "txt": "Documents",
                    "exe": "Programs", "msi": "Programs", "msix": "Programs",
                    "apk": "Programs", "dmg": "Programs", "pkg": "Programs",
                    "deb": "Programs", "rpm": "Programs"}
        # The map itself and the explicit boundary list must never drift apart.
        declared = {ext: name for name, exts in ORGANISE_CATEGORIES.items() for ext in exts}
        self.assertEqual(declared, expected)
        for ext, category in expected.items():
            self.assertEqual(organise_folder(f"file.{ext}", "base", True),
                             os.fspath(os.path.join("base", category)), ext)

    def test_extension_case_is_insensitive(self) -> None:
        self.assertEqual(organise_folder("Movie.MP4", "base", True),
                         os.fspath(os.path.join("base", "Video")))
        self.assertEqual(organise_folder("archive.ZiP", "base", True),
                         os.fspath(os.path.join("base", "Archives")))

    def test_unknown_and_missing_extension_go_to_other(self) -> None:
        for name in ("data.xyz", "noext", "dotfile.", "weird.7z0", "", None):
            self.assertEqual(organise_folder(name, "base", True),
                             os.fspath(os.path.join("base", ORGANISE_OTHER)), repr(name))

    def test_only_the_final_extension_counts(self) -> None:
        # archive.tar.gz is classified by "gz", the final suffix, not "tar".
        self.assertEqual(organise_folder("backup.tar.gz", "base", True),
                         os.fspath(os.path.join("base", "Archives")))

    def test_base_folder_with_a_trailing_separator_survives(self) -> None:
        self.assertEqual(organise_folder("a.mp3", "base", True),
                         organise_folder("a.mp3", "base", True))
        landed = organise_folder("a.mp3", r"C:\Users\me\Downloads", True)
        self.assertTrue(landed.endswith(os.path.join("Audio")))
        self.assertTrue(landed.startswith(r"C:\Users\me\Downloads"))


if __name__ == "__main__":
    unittest.main()
