"""Pure part of the remove dialog: target summarisation, no Tk instance involved.

Imports exactly what :mod:`amdownloader.ui.remove_dialog` exports for this
(``RemoveTarget`` and ``summarise_targets``).  The product rule pinned here is that a
target counts as on disk when the FINAL file **or** the derived ``*.amdl-part`` file
exists (remove_dialog.py:46-47), and that ``None`` snapshots are skipped so the
generator in ``MainWindow._confirm_remove`` can hand it misses directly.
"""

from __future__ import annotations

import os
import unittest

from amdownloader.app.controller import DownloadView
from amdownloader.ui.remove_dialog import RemoveTarget, summarise_targets
from amdownloader.util.paths import part_path
from tests.support import TemporaryDirTestCase


def _view(download_id: str, folder: str, **overrides: object) -> DownloadView:
    data: dict[str, object] = {
        "id": download_id,
        "name": f"{download_id}.bin",
        "path": os.path.join(folder, f"{download_id}.bin"),
        "url": f"https://example.com/{download_id}.bin",
        "host": "example.com",
        "size": 4096,
        "downloaded": 4096,
        "state": "complete",
        "conns": 4,
    }
    data.update(overrides)
    return DownloadView(**data)  # type: ignore[arg-type]


def _write(path: str) -> None:
    with open(path, "wb") as handle:
        handle.write(b"x")


class SummariseTargetsTests(TemporaryDirTestCase):
    def test_final_file_on_disk_marks_target(self) -> None:
        view = _view("a", str(self.tmp))
        _write(view.path)
        (target,) = summarise_targets([view])
        self.assertIsInstance(target, RemoveTarget)
        self.assertEqual(target.download_id, "a")
        self.assertTrue(target.on_disk)

    def test_missing_file_leaves_target_off_disk(self) -> None:
        view = _view("b", str(self.tmp))  # path never created
        (target,) = summarise_targets([view])
        self.assertFalse(target.on_disk)

    def test_part_file_counts_as_on_disk(self) -> None:
        # A half-finished download is exactly what the checkbox must be allowed to name:
        # the summary counts the derived part file as well as the final file.
        view = _view("c", str(self.tmp))
        _write(os.fspath(part_path(view.path)))
        (target,) = summarise_targets([view])
        self.assertTrue(target.on_disk, "the part file must count as on-disk")

    def test_mixed_list_reports_one_target_per_row_in_order(self) -> None:
        on_final = _view("d1", str(self.tmp))
        on_part = _view("d2", str(self.tmp))
        missing = _view("d3", str(self.tmp))
        _write(on_final.path)
        _write(os.fspath(part_path(on_part.path)))
        targets = summarise_targets([on_final, None, on_part, missing])
        self.assertEqual([t.download_id for t in targets], ["d1", "d2", "d3"],
                         "None snapshots are skipped, order is preserved")
        self.assertEqual([t.on_disk for t in targets], [True, True, False])
        self.assertEqual([t.name for t in targets], ["d1.bin", "d2.bin", "d3.bin"])

    def test_empty_list_yields_no_targets(self) -> None:
        self.assertEqual(summarise_targets([]), [])

    def test_view_without_a_path_is_never_on_disk(self) -> None:
        # An empty path must not probe the filesystem; the name falls back to the id.
        view = _view("e", str(self.tmp), path="", name="")
        (target,) = summarise_targets([view])
        self.assertFalse(target.on_disk)
        self.assertEqual(target.name, "e")


if __name__ == "__main__":
    unittest.main()
