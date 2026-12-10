"""Schema migration v1 -> v2: non-destructive, idempotent, adds the two new columns."""

from __future__ import annotations

import sqlite3
import unittest

from amdownloader.store.db import SCHEMA_VERSION, Database
from tests.support import TemporaryDirTestCase

# The exact ``downloads`` definition as it shipped in schema version 1 (no checksum or
# schedule columns).  Written out here so the test drives a real v1 file, independent of the
# current ``SCHEMA`` string.
_V1_DOWNLOADS = """
CREATE TABLE downloads(
  id TEXT PRIMARY KEY, url TEXT NOT NULL, final_path TEXT NOT NULL, part_path TEXT NOT NULL,
  size INTEGER, etag TEXT, last_modified TEXT, content_type TEXT,
  state TEXT NOT NULL,
  conns INTEGER NOT NULL, total_bytes INTEGER NOT NULL DEFAULT 0,
  error TEXT, referer TEXT, user_agent TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
"""


class DatabaseMigrationTests(TemporaryDirTestCase):
    def _make_v1_file(self) -> sqlite3.Connection:
        path = self.tmp / "state.db"
        conn = sqlite3.connect(path)
        try:
            conn.execute(_V1_DOWNLOADS)
            conn.execute(
                "INSERT INTO downloads(id, url, final_path, part_path, size, etag, "
                "last_modified, content_type, state, conns, total_bytes, error, referer, "
                "user_agent, created_at, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                ("d1", "http://host/a.bin", "C:/a.bin", "C:/a.bin.amdl-part", 4200,
                 '"e"', None, "application/octet-stream", "complete", 8, 4200, None,
                 None, None, "2026-01-01T00:00:00+00:00", "2026-01-02T00:00:00+00:00"),
            )
            conn.execute("PRAGMA user_version=1")
            conn.commit()
        finally:
            conn.close()
        return sqlite3.connect(path)

    def _columns(self, conn: sqlite3.Connection) -> list[str]:
        return [row[1] for row in conn.execute("PRAGMA table_info(downloads)")]

    def test_v1_db_upgrades_adds_columns_keeps_rows(self) -> None:
        # Hand-built v1 file, then opened by v2 code.
        self._make_v1_file().close()

        db = Database(self.tmp / "state.db")
        self.addCleanup(db.close)

        cols = [row[1] for row in db.query("PRAGMA table_info(downloads)")]
        self.assertIn("expected_sha256", cols)
        self.assertIn("not_before", cols)

        # Version bumped to 2.
        self.assertEqual(db.query_one("PRAGMA user_version")[0], SCHEMA_VERSION)
        self.assertEqual(SCHEMA_VERSION, 2)

        # The existing row survives with its original values; new columns read NULL.
        row = db.query_one("SELECT * FROM downloads WHERE id='d1'")
        self.assertIsNotNone(row)
        assert row is not None
        self.assertEqual(row["url"], "http://host/a.bin")
        self.assertEqual(row["final_path"], "C:/a.bin")
        self.assertEqual(row["size"], 4200)
        self.assertEqual(row["state"], "complete")
        self.assertEqual(row["conns"], 8)
        self.assertEqual(row["total_bytes"], 4200)
        self.assertIsNone(row["expected_sha256"])
        self.assertIsNone(row["not_before"])

    def test_second_open_is_a_no_op(self) -> None:
        self._make_v1_file().close()

        first = Database(self.tmp / "state.db")
        first_columns = [row[1] for row in first.query("PRAGMA table_info(downloads)")]
        first.close()

        # Reopening must not error and must not duplicate the added columns.
        second = Database(self.tmp / "state.db")
        self.addCleanup(second.close)
        second_columns = [row[1] for row in second.query("PRAGMA table_info(downloads)")]
        self.assertEqual(second_columns, first_columns)
        self.assertEqual(second_columns.count("expected_sha256"), 1)
        self.assertEqual(second_columns.count("not_before"), 1)
        self.assertEqual(second.query_one("PRAGMA user_version")[0], SCHEMA_VERSION)
        self.assertEqual(len(second.query("SELECT id FROM downloads")), 1)

    def test_fresh_db_has_columns_without_alter(self) -> None:
        # A brand-new database already has the v2 columns from CREATE TABLE; migration must
        # add nothing (no "duplicate column" error) yet still stamp user_version = 2.
        db = Database(self.tmp / "fresh.db")
        self.addCleanup(db.close)
        cols = [row[1] for row in db.query("PRAGMA table_info(downloads)")]
        self.assertIn("expected_sha256", cols)
        self.assertIn("not_before", cols)
        self.assertEqual(cols.count("expected_sha256"), 1)
        self.assertEqual(db.query_one("PRAGMA user_version")[0], SCHEMA_VERSION)

    def test_in_memory_db_upgrades(self) -> None:
        db = Database(":memory:")
        self.addCleanup(db.close)
        self.assertEqual(db.query_one("PRAGMA user_version")[0], SCHEMA_VERSION)


if __name__ == "__main__":
    unittest.main()
