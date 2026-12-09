"""Update logic: version comparison and release parsing (no network in tests)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from amdownloader.app import update
from amdownloader.app.update import (
    parse_release,
    parse_version,
    is_newer,
    swap_script,
)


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

    def test_script_transcripts_every_step_to_update_log(self) -> None:
        script = swap_script(True, Path("C:/t/new.exe"), Path("C:/t/app.exe"))
        self.assertIn("AMDownloader\\update.log", script)
        self.assertIn("Add-Content", script)  # append-only, not overwritten
        self.assertIn("Write-UpdateLog", script)
        self.assertIn("Get-Date", script)  # each line is timestamped

    def test_failure_path_restores_old_exe_and_exits_nonzero(self) -> None:
        script = swap_script(True, Path("C:/t/new.exe"), Path("C:/t/app.exe"))
        self.assertIn("} catch {", script)
        self.assertIn("Move-Item -LiteralPath $old -Destination $target", script)
        self.assertIn("restored the previous build", script)
        self.assertIn("exit 1", script)

    def test_failure_path_restarts_the_previous_build(self) -> None:
        script = swap_script(True, Path("C:/t/new.exe"), Path("C:/t/app.exe"))
        _, catch_block = script.split("} catch {", 1)
        # The relaunch must live in the catch branch too: the user is never left without an app.
        self.assertIn("Start-Process -FilePath $target", catch_block)
        self.assertIn("restarted the previous version", catch_block)


class PendingUpdateMarkerTests(unittest.TestCase):
    """Round-trip of the ``update-pending.json`` marker.

    Every test patches ``pending_update_path`` onto a temp directory, so nothing is ever
    written under the real ``%LOCALAPPDATA%\\AMDownloader``."""

    def test_marker_round_trip_records_version_and_source(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "update-pending.json"
            with patch.object(update, "pending_update_path", return_value=marker):
                update.note_pending_update("0.5.2")
                self.assertTrue(marker.exists())
                result = update.consume_pending_update()
            # "from" is the version that scheduled the update, i.e. the running app.
            self.assertEqual(result, {"version": "0.5.2", "from": update.__version__})
            self.assertFalse(marker.exists())  # consuming clears the file

    def test_consume_returns_none_when_no_marker_exists(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "update-pending.json"
            with patch.object(update, "pending_update_path", return_value=marker):
                self.assertIsNone(update.consume_pending_update())

    def test_empty_version_writes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "update-pending.json"
            with patch.object(update, "pending_update_path", return_value=marker):
                update.note_pending_update("")
            self.assertFalse(marker.exists())

    def test_blank_version_writes_nothing(self) -> None:
        # Regression pin for the blank-version guard in note_pending_update
        # (src/amdownloader/app/update.py: `if not str(version).strip()`). The original guard was
        # `if not version:`, which let whitespace-only text through and recorded a marker; the
        # next start then treated " " as a real version and showed an "updated to <blank>"
        # message. The defect is fixed; this test pins the strip-before-falsy behaviour so it
        # cannot regress.
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "update-pending.json"
            with patch.object(update, "pending_update_path", return_value=marker):
                update.note_pending_update("   ")
            self.assertFalse(marker.exists(), "a whitespace-only version must not record a marker")

    def test_oserror_while_reading_the_marker_is_swallowed(self) -> None:
        # A directory sitting at the marker path makes read_text raise OSError
        # (PermissionError on Windows); consume must report "no marker", never crash startup.
        with tempfile.TemporaryDirectory() as directory:
            marker = Path(directory) / "update-pending.json"
            marker.mkdir()
            with patch.object(update, "pending_update_path", return_value=marker):
                self.assertIsNone(update.consume_pending_update())
            self.assertTrue(marker.is_dir())  # it was not deleted

    def test_note_swallows_oserror_from_the_write(self) -> None:
        # The marker's parent path is a file, so mkdir raises NotADirectoryError (an OSError);
        # note_pending_update is best-effort and must not raise.
        with tempfile.TemporaryDirectory() as directory:
            blocker = Path(directory) / "blocker"
            blocker.write_text("x", encoding="utf-8")
            marker = blocker / "update-pending.json"
            with patch.object(update, "pending_update_path", return_value=marker):
                update.note_pending_update("0.5.2")  # must not raise
            self.assertFalse(marker.exists())


class InstallerScriptTests(unittest.TestCase):
    """Text-level assertions on ``installer/install.ps1``.

    These read the shipped script source; they do NOT run PowerShell and do not exercise a
    real install. They pin down that the stage-then-swap rollback layout (``.new`` staging,
    ``.old`` restore, ``exit 1``) is what ships and that the old in-place removal step is
    gone."""

    REPO_ROOT = Path(__file__).resolve().parents[2]

    def script_text(self) -> str:
        return (self.REPO_ROOT / "installer" / "install.ps1").read_text(encoding="utf-8")

    def test_installer_stages_new_and_moves_old_aside(self) -> None:
        text = self.script_text()
        self.assertIn("$installDir.new", text)
        self.assertIn("$installDir.old", text)

    def test_installer_catch_restores_previous_install_and_exits_nonzero(self) -> None:
        text = self.script_text()
        self.assertIn("Move-Item -LiteralPath $oldDir -Destination $installDir", text)
        self.assertIn("restored the previous install", text)
        self.assertIn("exit 1", text)

    def test_old_removing_previous_install_step_is_gone(self) -> None:
        text = self.script_text()
        self.assertNotIn("removing previous install", text)
        self.assertNotIn("Remove-Item $installDir -Recurse -Force", text)


if __name__ == "__main__":
    unittest.main()
