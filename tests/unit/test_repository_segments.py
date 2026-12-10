"""delete_download must sweep its segment rows (repository.py does it explicitly, in
one transaction, independent of any ON DELETE CASCADE the schema may or may not have).

Fixture idiom follows tests/unit/test_repository_checksum.py: hermetic temp database,
only the repository's own API, never the real %LOCALAPPDATA%\\AMDownloader\\ profile.
"""

from __future__ import annotations

from amdownloader.store.db import Database
from amdownloader.store.repository import (
    DownloadRecord,
    DownloadRepository,
    SegmentRecord,
)
from tests.support import TemporaryDirTestCase


def make_record(download_id: str, **overrides: object) -> DownloadRecord:
    data: dict[str, object] = {
        "id": download_id,
        "url": f"http://127.0.0.1:1/{download_id}.bin",
        "final_path": f"C:/tmp/{download_id}.bin",
        "part_path": f"C:/tmp/{download_id}.bin.amdl-part",
        "size": 300,
        "etag": None,
        "last_modified": None,
        "content_type": None,
        "state": "active",
        "conns": 3,
    }
    data.update(overrides)
    return DownloadRecord(**data)  # type: ignore[arg-type]


def make_segments(count: int) -> list[SegmentRecord]:
    return [SegmentRecord(idx=i, start=i * 100, end=i * 100 + 99,
                          pos=i * 100 + (50 if i else 0), done=bool(i))
            for i in range(count)]


class DeleteDownloadSegmentsTests(TemporaryDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.db = Database(self.tmp / "state.db")
        self.addCleanup(self.db.close)
        self.repo = DownloadRepository(self.db)

    def test_delete_download_removes_only_its_own_segments(self) -> None:
        self.repo.upsert_download(make_record("victim"))
        self.repo.upsert_download(make_record("survivor"))
        self.repo.save_segments("victim", make_segments(4))
        self.repo.save_segments("survivor", make_segments(3))
        self.assertEqual(len(self.repo.load_segments("victim")), 4)
        self.assertEqual(len(self.repo.load_segments("survivor")), 3)

        self.repo.delete_download("victim")

        self.assertIsNone(self.repo.get_download("victim"),
                          "the download row itself must be gone")
        self.assertEqual(self.repo.load_segments("victim"), [],
                         "delete_download must sweep its segment rows, not orphan them")
        # The neighbour keeps its row and every segment cursor, untouched.
        neighbour = self.repo.get_download("survivor")
        self.assertIsNotNone(neighbour)
        self.assertEqual([s.idx for s in self.repo.load_segments("survivor")], [0, 1, 2])
        self.assertEqual([s.pos for s in self.repo.load_segments("survivor")],
                         [0, 150, 250])

    def test_delete_download_sweeps_segments_written_by_save_progress(self) -> None:
        # save_progress is the live checkpoint path; rows it inserts must die too.
        self.repo.upsert_download(make_record("cp"))
        self.repo.save_progress("cp", make_segments(2), 120)
        self.assertEqual(len(self.repo.load_segments("cp")), 2)
        self.repo.delete_download("cp")
        self.assertEqual(self.repo.load_segments("cp"), [])
        self.assertIsNone(self.repo.get_download("cp"))

    def test_delete_download_is_idempotent_for_unknown_ids(self) -> None:
        # The controller may replay a removal (batch paths, restarts); it must not raise.
        self.repo.delete_download("ghost")
        self.repo.delete_download("ghost")
        self.assertEqual(self.repo.list_downloads(), [])


if __name__ == "__main__":
    unittest.main()
