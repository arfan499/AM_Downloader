"""Update logic: version comparison and release parsing (no network in tests)."""

from __future__ import annotations

import unittest

from amdownloader.app.update import (
    parse_release,
    parse_version,
    is_newer,
    swap_script,
)
from pathlib import Path


class VersionTests(unittest.TestCase):
    def test_parses_common_forms(self) -> None:
        self.assertEqual(parse_version("0.2.0"), (0, 2, 0))
        self.assertEqual(parse_version("v1.4.12"), (1, 4, 12))
        self.assertEqual(parse_version("V2"), (2,))

    def test_unparsable_is_treated_as_zero(self) -> None:
        for text in ("", "latest", "v", None):
            self.assertEqual(parse_version(text), (0,), text)  # type: ignore[arg-type]

    def test_newer_comparison(self) -> None:
        self.assertTrue(is_newer("0.3.0", "0.2.0"))
        self.assertTrue(is_newer("v0.2.1", "0.2.0"))
        self.assertFalse(is_newer("0.2.0", "0.2.0"))
        self.assertFalse(is_newer("0.1.9", "0.2.0"))

    def test_comparison_is_numeric_not_lexical(self) -> None:
        self.assertTrue(is_newer("0.10.0", "0.9.0"))


class ParseReleaseTests(unittest.TestCase):
    def payload(self) -> dict:
        return {
            "tag_name": "v0.3.0",
            "html_url": "https://github.com/arfan499/AM_Downloader/releases/tag/v0.3.0",
            "body": "notes",
            "assets": [
                {"name": "AMDownloader-0.3.0-windows-portable.exe",
                 "browser_download_url": "https://example/portable.exe"},
                {"name": "AMDownloader-0.3.0-windows-setup.zip",
                 "browser_download_url": "https://example/setup.zip"},
                {"name": "amdl-0.3.0-cli.exe",
                 "browser_download_url": "https://example/cli.exe"},
            ],
        }

    def test_picks_the_right_assets(self) -> None:
        release = parse_release(self.payload())
        self.assertEqual(release.version, "v0.3.0")
        self.assertEqual(release.portable_url, "https://example/portable.exe")
        self.assertEqual(release.setup_url, "https://example/setup.zip")

    def test_missing_assets_are_none_not_empty_strings(self) -> None:
        release = parse_release({"tag_name": "v9.9.9", "assets": []})
        self.assertIsNone(release.portable_url)
        self.assertIsNone(release.setup_url)


class SwapScriptTests(unittest.TestCase):
    def test_portable_script_renames_before_replacing(self) -> None:
        script = swap_script(True, Path("C:/t/new.exe"), Path("C:/t/app.exe"))
        self.assertIn("app.exe.old", script)
        self.assertIn("Move-Item", script)
        self.assertIn("Get-Process -Id", script)  # waits for the running app
        self.assertIn("Start-Process", script)

    def test_installed_script_runs_the_installer_from_the_zip(self) -> None:
        script = swap_script(False, Path("C:/t/new.zip"), Path("C:/t/app.exe"))
        self.assertIn("Expand-Archive", script)
        self.assertIn("install.ps1", script)


if __name__ == "__main__":
    unittest.main()
