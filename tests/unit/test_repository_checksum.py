"""Repository support for the checksum + schedule columns (own file; additive)."""

from __future__ import annotations

import dataclasses
import unittest

from amdownloader.store.db import Database
from amdownloader.store.repository import DownloadRecord, DownloadRepository
from tests.support import TemporaryDirTestCase


def make_record(download_id: str = "chk1", **overrides: object) -> DownloadRecord:
    data: dict[str, object] = {
        "id": download_id,
        "url": "http://127.0.0.1:1/file.bin",
        "final_path": "C:/tmp/file.bin",
        "part_path": "C:/tmp/file.bin.amdl-part",
        "size": 100,
        "etag": '"v1"',
        "last_modified": None,
        "content_type": "application/octet-stream",
        "state": "complete",
        "conns": 4,
        "referer": "http://ref/",
        "user_agent": "amdl/1.0",
    }
    data.update(overrides)
    return DownloadRecord(**data)  # type: ignore[arg-type]


class ChecksumRepositoryTests(TemporaryDirTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.db = Database(self.tmp / "state.db")
        self.addCleanup(self.db.close)
        self.repo = DownloadRepository(self.db)

    def _diff_fields(self, a: DownloadRecord, b: DownloadRecord) -> set[str]:
        """Field names whose values differ between two records."""
        da, db = dataclasses.asdict(a), dataclasses.asdict(b)
        return {key for key in da if da[key] != db[key]}

    def test_round_trip_both_fields(self) -> None:
        digest = "a" * 64
        stamp = "2026-05-01T10:00:00+00:00"
        self.repo.upsert_download(make_record(expected_sha256=digest, not_before=stamp))
        loaded = self.repo.get_download("chk1")
        assert loaded is not None
        self.assertEqual(loaded.expected_sha256, digest)
        self.assertEqual(loaded.not_before, stamp)

    def test_null_reads_back_as_none(self) -> None:
        self.repo.upsert_download(make_record())  # both default None
        loaded = self.repo.get_download("chk1")
        assert loaded is not None
        self.assertIsNone(loaded.expected_sha256)
        self.assertIsNone(loaded.not_before)

    def test_upsert_update_overwrites_both(self) -> None:
        self.repo.upsert_download(make_record(expected_sha256="b" * 64, not_before="x"))
        self.repo.upsert_download(make_record(expected_sha256="c" * 64, not_before="y"))
        self.assertEqual(len(self.repo.list_downloads()), 1)
        loaded = self.repo.get_download("chk1")
        assert loaded is not None
        self.assertEqual(loaded.expected_sha256, "c" * 64)
        self.assertEqual(loaded.not_before, "y")

    def test_set_expected_sha256_touches_only_that_column(self) -> None:
        self.repo.upsert_download(make_record(expected_sha256=None, not_before="2026-01-01T00:00:00+00:00"))
        before = self.repo.get_download("chk1")
        assert before is not None

        self.repo.set_expected_sha256("chk1", "d" * 64)
        after = self.repo.get_download("chk1")
        assert after is not None

        self.assertEqual(after.expected_sha256, "d" * 64)
        # Only the target column (and the updated_at timestamp, which may fall in the same
        # second) may differ; nothing else in the record changes.
        changed = self._diff_fields(before, after)
        self.assertTrue(changed <= {"expected_sha256", "updated_at"}, changed)
        self.assertIn("expected_sha256", changed)
        # In particular not_before (the sibling's column) is untouched.
        self.assertEqual(after.not_before, before.not_before)

    def test_set_not_before_touches_only_that_column(self) -> None:
        self.repo.upsert_download(make_record(expected_sha256="e" * 64, not_before=None))
        before = self.repo.get_download("chk1")
        assert before is not None

        self.repo.set_not_before("chk1", "2026-06-06T06:06:06+00:00")
        after = self.repo.get_download("chk1")
        assert after is not None

        self.assertEqual(after.not_before, "2026-06-06T06:06:06+00:00")
        changed = self._diff_fields(before, after)
        self.assertTrue(changed <= {"not_before", "updated_at"}, changed)
        self.assertIn("not_before", changed)
        # checksum column untouched
        self.assertEqual(after.expected_sha256, before.expected_sha256)

    def test_helpers_can_clear_value(self) -> None:
        self.repo.upsert_download(make_record(expected_sha256="f" * 64, not_before="when"))
        self.repo.set_expected_sha256("chk1", None)
        self.repo.set_not_before("chk1", None)
        loaded = self.repo.get_download("chk1")
        assert loaded is not None
        self.assertIsNone(loaded.expected_sha256)
        self.assertIsNone(loaded.not_before)

    def test_list_downloads_carries_both_fields(self) -> None:
        self.repo.upsert_download(make_record(download_id="r1", expected_sha256="1" * 64,
                                               not_before="2026-01-01T00:00:00+00:00"))
        self.repo.upsert_download(make_record(download_id="r2", expected_sha256=None,
                                               not_before=None))
        rows = {r.id: r for r in self.repo.list_downloads()}
        self.assertEqual(rows["r1"].expected_sha256, "1" * 64)
        self.assertEqual(rows["r1"].not_before, "2026-01-01T00:00:00+00:00")
        self.assertIsNone(rows["r2"].expected_sha256)
        self.assertIsNone(rows["r2"].not_before)

    def test_find_download_carries_both_fields(self) -> None:
        self.repo.upsert_download(make_record(expected_sha256="9" * 64, not_before="soon"))
        found = self.repo.find_download("http://127.0.0.1:1/file.bin", "C:/tmp/file.bin")
        assert found is not None
        self.assertEqual(found.expected_sha256, "9" * 64)
        self.assertEqual(found.not_before, "soon")


if __name__ == "__main__":
    unittest.main()
