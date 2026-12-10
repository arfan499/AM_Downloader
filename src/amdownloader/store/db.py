"""SQLite connection, WAL pragmas and schema.

One :class:`Database` owns exactly one connection.  It is created with
``check_same_thread=False`` because the composition root may open it on one thread and
use it on the controller thread, but every method serialises through an explicit lock.
Workers never call SQLite: they push positions to the engine thread, which owns all
writes.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from typing import Any

SCHEMA_VERSION = 2

# Columns that migrations add to the ``downloads`` table, in the order each migration
# introduced them.  The ``CREATE TABLE`` below already carries the full v2 set, so this
# list only drives ``ALTER TABLE`` for databases that were created before a given version.
#   v1 -> v2 (checksum + scheduled-start feature): expected_sha256, not_before
_MIGRATION_ADDED_COLUMNS: tuple[tuple[str, str], ...] = (
    ("expected_sha256", "TEXT"),
    ("not_before", "TEXT"),
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS downloads(
  id TEXT PRIMARY KEY, url TEXT NOT NULL, final_path TEXT NOT NULL, part_path TEXT NOT NULL,
  size INTEGER, etag TEXT, last_modified TEXT, content_type TEXT,
  state TEXT NOT NULL,
  conns INTEGER NOT NULL, total_bytes INTEGER NOT NULL DEFAULT 0,
  error TEXT, referer TEXT, user_agent TEXT,
  expected_sha256 TEXT, not_before TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS segments(
  download_id TEXT NOT NULL REFERENCES downloads(id) ON DELETE CASCADE,
  idx INTEGER NOT NULL, start INTEGER NOT NULL, end INTEGER NOT NULL,
  pos INTEGER NOT NULL, done INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (download_id, idx));

CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE INDEX IF NOT EXISTS idx_downloads_state ON downloads(state);
"""


class Database:
    """Thread-safe wrapper around one SQLite connection."""

    def __init__(self, path: str | os.PathLike[str] = ":memory:",
                 timeout: float = 30.0) -> None:
        self.path = os.fspath(path)
        if self.path != ":memory:":
            parent = os.path.dirname(os.path.abspath(self.path))
            if parent:
                os.makedirs(parent, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, timeout=timeout, check_same_thread=False,
                                     isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._closed = False
        self._configure()
        self.init_schema()

    @property
    def connection(self) -> sqlite3.Connection:
        return self._conn

    def _configure(self) -> None:
        with self._lock:
            cursor = self._conn.cursor()
            try:
                cursor.execute("PRAGMA journal_mode=WAL")
                cursor.execute("PRAGMA synchronous=NORMAL")
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.execute("PRAGMA busy_timeout=30000")
            finally:
                cursor.close()

    def init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(SCHEMA)
            self._migrate()
            self._conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")

    def _migrate(self) -> None:
        """Bring a pre-v2 database up to :data:`SCHEMA_VERSION` without losing rows.

        ``SCHEMA`` uses ``CREATE TABLE IF NOT EXISTS`` so a fresh database already has the
        v2 columns (``PRAGMA user_version`` is 0, but ``table_info`` shows them present); a
        v1 database is missing them and must be altered.  We therefore never recreate or
        drop anything: we read the stored version, and only when it is below the target do
        we add the *missing* columns, re-checking ``table_info`` so a fresh v2 file is never
        altered twice.

        The connection runs with ``isolation_level=None`` (autocommit).  Rather than open an
        explicit transaction around ``ALTER TABLE`` — which SQLite permits but which is
        awkward because :meth:`executescript` has already committed the ``CREATE`` — the
        migration is a short sequence of individually autocommitted statements executed
        inside the instance lock.  Each ``ADD COLUMN`` commits on its own, so an interrupted
        migration is recoverable: the next open re-reads ``table_info`` and adds only what is
        still absent.  Added columns are nullable with no default, so every existing row
        keeps its values and simply reads ``NULL`` for the new fields.
        """
        row = self._conn.execute("PRAGMA user_version").fetchone()
        version = int(row[0]) if row is not None else 0
        if version >= SCHEMA_VERSION:
            return
        table = self._conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='downloads'"
        ).fetchone()
        if table is None:
            # No downloads table at all: nothing to migrate (SCHEMA just created it fresh).
            return
        existing = {r[1] for r in self._conn.execute("PRAGMA table_info(downloads)")}
        for name, sql_type in _MIGRATION_ADDED_COLUMNS:
            if name not in existing:
                self._conn.execute(f"ALTER TABLE downloads ADD COLUMN {name} {sql_type}")

    def execute(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, params)

    def executemany(self, sql: str, rows: Sequence[Sequence[Any]]) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.executemany(sql, rows)

    def query(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            cursor = self._conn.execute(sql, params)
            try:
                return cursor.fetchall()
            finally:
                cursor.close()

    def query_one(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Row | None:
        with self._lock:
            cursor = self._conn.execute(sql, params)
            try:
                return cursor.fetchone()
            finally:
                cursor.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Serialise a multi-statement write; rolls back on any exception."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            else:
                self._conn.execute("COMMIT")

    def close(self) -> None:
        """Close the connection (idempotent)."""
        if self._closed:
            return
        self._closed = True
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                 tb: object) -> None:
        self.close()


def get_setting(db: Database, key: str, default: str | None = None) -> str | None:
    row = db.query_one("SELECT value FROM settings WHERE key=?", (key,))
    return row["value"] if row is not None else default


def set_setting(db: Database, key: str, value: str) -> None:
    db.execute(
        "INSERT INTO settings(key, value) VALUES(?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, value),
    )


def all_settings(db: Database) -> Mapping[str, str]:
    return {row["key"]: row["value"] for row in db.query("SELECT key, value FROM settings")}


__all__ = [
    "Database",
    "SCHEMA_VERSION",
    "all_settings",
    "get_setting",
    "set_setting",
]
