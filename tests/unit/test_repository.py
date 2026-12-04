"""SQLite persistence: CRUD, segment upserts, crash recovery and settings."""

from __future__ import annotations

import unittest

from amdownloader.store.db import Database
from amdownloader.store.repository import (
    DownloadRecord,
    DownloadRepository,
    SegmentRecord,
    download_id_for,
)
from tests.support import TemporaryDirTestCase


def make_record(download_id: str = "abc123", **overrides: object) -> DownloadRecord:
    data: dict[str, object] = {
        "id": download_id,
        "url": "http://127.0.0.1:1/file.bin",
        "final_path": "C:/tmp/file.bin",
        "part_path": "C:/tmp/file.bin.amdl-part",
        "size": 100,
        "etag": '"v1"',
        "last_modified": None,
        "content_type": "application/octet-stream",
        "state": "active",
        "conns": 4,
    }
    data.update(overrides)
    return DownloadRecord(**data)  # type: ignore[arg-type]


class RepositoryTestCase(TemporaryDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.db = Database(self.tmp / "state.db")
        self.addCleanup(self.db.close)
        self.repo = DownloadRepository(self.db)


class SegmentRecordTests(unittest.TestCase):
    def test_validation(self) -> None:
        with self.assertRaises(ValueError):
            SegmentRecord(idx=0, start=5, end=4, pos=5)
        with self.assertRaises(ValueError):
            SegmentRecord(idx=0, start=-1, end=4, pos=0)
        with self.assertRaises(ValueError):
            SegmentRecord(idx=0, start=0, end=9, pos=11)
        # ``pos == end + 1`` is the only valid "done" representation.
        SegmentRecord(idx=0, start=0, end=9, pos=10, done=True)


class DownloadIdTests(unittest.TestCase):
    def test_stable_and_path_sensitive(self) -> None:
        a = download_id_for("http://h/x", "C:/a.bin")
        b = download_id_for("http://h/x", "C:/a.bin")
        c = download_id_for("http://h/x", "C:/b.bin")
        self.assertEqual(a, b)
        self.assertNotEqual(a, c)
        self.assertEqual(len(a), 16)


class DownloadCrudTests(RepositoryTestCase):
    def test_upsert_get_find_list_update_delete(self) -> None:
        record = make_record()
        self.repo.upsert_download(record)

        loaded = self.repo.get_download("abc123")
        assert loaded is not None
        self.assertEqual(loaded.url, record.url)
        self.assertEqual(loaded.final_path, record.final_path)
        self.assertEqual(loaded.state, "active")
        self.assertEqual(loaded.size, 100)

        found = self.repo.find_download(record.url, record.final_path)
        assert found is not None
        self.assertEqual(found.id, "abc123")
        self.assertIsNone(self.repo.find_download("http://other/x", record.final_path))

        self.assertEqual([r.id for r in self.repo.list_downloads()], ["abc123"])
        self.assertEqual([r.id for r in self.repo.list_downloads("active")], ["abc123"])
        self.assertEqual(self.repo.list_downloads("paused"), [])

        self.repo.update_state("abc123", "paused", "user pause")
        updated = self.repo.get_download("abc123")
        assert updated is not None
        self.assertEqual(updated.state, "paused")
        self.assertEqual(updated.error, "user pause")

        with self.assertRaises(ValueError):
            self.repo.update_state("abc123", "nonsense")

        self.repo.delete_download("abc123")
        self.assertIsNone(self.repo.get_download("abc123"))
        self.assertEqual(self.repo.load_segments("abc123"), [])

    def test_upsert_keeps_one_row_per_id(self) -> None:
        self.repo.upsert_download(make_record())
        self.repo.upsert_download(make_record(state="paused", conns=2))
        self.assertEqual(len(self.repo.list_downloads()), 1)
        loaded = self.repo.get_download("abc123")
        assert loaded is not None
        self.assertEqual(loaded.state, "paused")
        self.assertEqual(loaded.conns, 2)

    def test_invalid_state_rejected(self) -> None:
        with self.assertRaises(ValueError):
            make_record(state="bogus")


class SegmentPersistenceTests(RepositoryTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.repo.upsert_download(make_record())

    def test_save_and_load_segments(self) -> None:
        self.repo.save_segments("abc123", [
            SegmentRecord(idx=0, start=0, end=49, pos=10),
            SegmentRecord(idx=1, start=50, end=99, pos=50),
        ])
        loaded = self.repo.load_segments("abc123")
        self.assertEqual([(s.idx, s.start, s.end, s.pos, s.done) for s in loaded],
                         [(0, 0, 49, 10, False), (1, 50, 99, 50, False)])

    def test_save_progress_inserts_on_first_checkpoint(self) -> None:
        # The bug this pins: UPDATE-only progress left the segment table empty, so a
        # paused-before-first-byte download could not resume.
        self.repo.save_progress("abc123", [
            SegmentRecord(idx=0, start=0, end=49, pos=0),
            SegmentRecord(idx=1, start=50, end=99, pos=50),
        ], total_bytes=0)
        loaded = self.repo.load_segments("abc123")
        self.assertEqual(len(loaded), 2)
        self.assertEqual([s.pos for s in loaded], [0, 50])
        download = self.repo.get_download("abc123")
        assert download is not None
        self.assertEqual(download.total_bytes, 0)

    def test_save_progress_updates_cursors_and_done(self) -> None:
        self.repo.save_progress("abc123", [
            SegmentRecord(idx=0, start=0, end=49, pos=0),
            SegmentRecord(idx=1, start=50, end=99, pos=50),
        ], total_bytes=0)
        self.repo.save_progress("abc123", [
            SegmentRecord(idx=0, start=0, end=49, pos=50, done=True),
            SegmentRecord(idx=1, start=50, end=99, pos=75),
        ], total_bytes=75)
        loaded = self.repo.load_segments("abc123")
        self.assertTrue(loaded[0].done)
        self.assertEqual(loaded[0].pos, 50)
        self.assertFalse(loaded[1].done)
        self.assertEqual(loaded[1].pos, 75)
        download = self.repo.get_download("abc123")
        assert download is not None
        self.assertEqual(download.total_bytes, 75)

    def test_flush_progress_updates_existing_rows_only(self) -> None:
        self.repo.save_progress("abc123", [
            SegmentRecord(idx=0, start=0, end=49, pos=0),
            SegmentRecord(idx=1, start=50, end=99, pos=50),
        ], total_bytes=0)
        self.repo.flush_progress("abc123", {0: 20}, total_bytes=20)
        loaded = self.repo.load_segments("abc123")
        self.assertEqual(loaded[0].pos, 20)
        self.assertFalse(loaded[0].done)
        self.assertEqual(loaded[1].pos, 50)
        download = self.repo.get_download("abc123")
        assert download is not None
        self.assertEqual(download.total_bytes, 20)

    def test_flush_progress_rejects_negative_total(self) -> None:
        with self.assertRaises(ValueError):
            self.repo.flush_progress("abc123", {}, total_bytes=-1)
        with self.assertRaises(ValueError):
            self.repo.save_progress("abc123", [], total_bytes=-1)


class RecoveryTests(RepositoryTestCase):
    def test_recover_pauses_active_and_clamps_out_of_range_cursor(self) -> None:
        self.repo.upsert_download(make_record(state="active"))
        self.repo.save_segments("abc123", [SegmentRecord(idx=0, start=0, end=49, pos=10)])
        # Simulate a crash/corruption with a cursor past the range, bypassing the dataclass.
        self.db.execute(
            "INSERT INTO segments(download_id, idx, start, end, pos, done) "
            "VALUES(?,?,?,?,?,?)", ("abc123", 1, 50, 99, 250, 0))

        paused = self.repo.recover()
        self.assertEqual(paused, ["abc123"])

        download = self.repo.get_download("abc123")
        assert download is not None
        self.assertEqual(download.state, "paused")

        loaded = self.repo.load_segments("abc123")
        self.assertEqual(loaded[0].pos, 10)
        self.assertEqual(loaded[1].pos, 100)  # clamped to end + 1
        self.assertTrue(loaded[1].done)

    def test_reconcile_clamps_without_changing_state(self) -> None:
        self.repo.upsert_download(make_record(state="active"))
        self.db.execute(
            "INSERT INTO segments(download_id, idx, start, end, pos, done) "
            "VALUES(?,?,?,?,?,?)", ("abc123", 0, 0, 99, -5, 0))
        segments = self.repo.reconcile_segments("abc123")
        self.assertEqual(segments[0].pos, 0)
        download = self.repo.get_download("abc123")
        assert download is not None
        self.assertEqual(download.state, "active")


class SettingsTests(RepositoryTestCase):
    def test_set_and_get(self) -> None:
        self.assertIsNone(self.repo.get_setting("missing"))
        self.assertEqual(self.repo.get_setting("missing", "fallback"), "fallback")
        self.repo.set_setting("conns", "8")
        self.repo.set_setting("conns", "16")
        self.assertEqual(self.repo.get_setting("conns"), "16")


if __name__ == "__main__":
    unittest.main()
