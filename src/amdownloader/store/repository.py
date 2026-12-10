"""CRUD and progress persistence for downloads and segments.

All writes go through :class:`Database`'s lock.  The engine thread calls
:meth:`DownloadRepository.flush_progress` only after the part file has been flushed and
``fsync``-ed, so a recorded ``pos`` never claims bytes that are not durable.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import os
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from amdownloader.store.db import Database

STATES = frozenset({"queued", "active", "paused", "complete", "failed", "canceled"})
_ACTIVE_OR_PAUSED = ("active", "paused")


def utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()


def download_id_for(url: str, final_path: str | os.PathLike[str]) -> str:
    """Stable id for a (url, destination) pair, so ``--resume`` finds its row."""
    digest = hashlib.sha256(f"{url}\n{os.fspath(final_path)}".encode("utf-8")).hexdigest()
    return digest[:16]


@dataclass(slots=True)
class DownloadRecord:
    id: str
    url: str
    final_path: str
    part_path: str
    size: int | None
    etag: str | None
    last_modified: str | None
    content_type: str | None
    state: str
    conns: int
    total_bytes: int = 0
    error: str | None = None
    referer: str | None = None
    user_agent: str | None = None
    expected_sha256: str | None = None
    not_before: str | None = None
    created_at: str = ""
    updated_at: str = ""

    def __post_init__(self) -> None:
        if self.state not in STATES:
            raise ValueError(f"unknown download state {self.state!r}")


@dataclass(slots=True)
class SegmentRecord:
    idx: int
    start: int
    end: int
    pos: int
    done: bool = False

    def __post_init__(self) -> None:
        if self.start < 0 or self.end < self.start:
            raise ValueError(f"invalid segment {self.start}-{self.end}")
        if not (self.start <= self.pos <= self.end + 1):
            raise ValueError(f"pos {self.pos} outside {self.start}..{self.end + 1}")


class DownloadRepository:
    """The only object that runs SQL against a :class:`Database`."""

    def __init__(self, db: Database) -> None:
        self.db = db

    # -- downloads ---------------------------------------------------------

    def upsert_download(self, record: DownloadRecord) -> None:
        now = utc_now_iso()
        created = record.created_at or now
        updated = record.updated_at or now
        self.db.execute(
            """
            INSERT INTO downloads(
                id, url, final_path, part_path, size, etag, last_modified, content_type,
                state, conns, total_bytes, error, referer, user_agent,
                expected_sha256, not_before, created_at, updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(id) DO UPDATE SET
                url=excluded.url, final_path=excluded.final_path, part_path=excluded.part_path,
                size=excluded.size, etag=excluded.etag, last_modified=excluded.last_modified,
                content_type=excluded.content_type, state=excluded.state, conns=excluded.conns,
                total_bytes=excluded.total_bytes, error=excluded.error, referer=excluded.referer,
                user_agent=excluded.user_agent, expected_sha256=excluded.expected_sha256,
                not_before=excluded.not_before, updated_at=excluded.updated_at
            """,
            (record.id, record.url, record.final_path, record.part_path, record.size,
             record.etag, record.last_modified, record.content_type, record.state,
             record.conns, record.total_bytes, record.error, record.referer,
             record.user_agent, record.expected_sha256, record.not_before, created, updated),
        )

    def get_download(self, download_id: str) -> DownloadRecord | None:
        row = self.db.query_one("SELECT * FROM downloads WHERE id=?", (download_id,))
        return _download_from_row(row) if row is not None else None

    def find_download(self, url: str, final_path: str | os.PathLike[str]) -> DownloadRecord | None:
        row = self.db.query_one(
            "SELECT * FROM downloads WHERE url=? AND final_path=? ORDER BY updated_at DESC LIMIT 1",
            (url, os.fspath(final_path)),
        )
        return _download_from_row(row) if row is not None else None

    def list_downloads(self, state: str | None = None) -> list[DownloadRecord]:
        if state is None:
            rows = self.db.query("SELECT * FROM downloads ORDER BY created_at, id")
        else:
            rows = self.db.query(
                "SELECT * FROM downloads WHERE state=? ORDER BY created_at, id", (state,))
        return [_download_from_row(row) for row in rows]

    def update_state(self, download_id: str, state: str, error: str | None = None) -> None:
        if state not in STATES:
            raise ValueError(f"unknown download state {state!r}")
        self.db.execute(
            "UPDATE downloads SET state=?, error=?, updated_at=? WHERE id=?",
            (state, error, utc_now_iso(), download_id),
        )

    def set_total_bytes(self, download_id: str, total_bytes: int) -> None:
        self.db.execute(
            "UPDATE downloads SET total_bytes=?, updated_at=? WHERE id=?",
            (total_bytes, utc_now_iso(), download_id),
        )

    def set_expected_sha256(self, download_id: str, value: str | None) -> None:
        """Pin/clear the checksum a completed file must match. Touches only that column."""
        self.db.execute(
            "UPDATE downloads SET expected_sha256=?, updated_at=? WHERE id=?",
            (value, utc_now_iso(), download_id),
        )

    def set_not_before(self, download_id: str, value: str | None) -> None:
        """Schedule/clear a start time. Touches only that column. A sibling controller calls it."""
        self.db.execute(
            "UPDATE downloads SET not_before=?, updated_at=? WHERE id=?",
            (value, utc_now_iso(), download_id),
        )

    def delete_download(self, download_id: str) -> None:
        # Delete the segment rows explicitly in the same transaction: schemas
        # created before foreign keys were enabled may lack ON DELETE CASCADE,
        # and relying on the cascade would orphan rows in those databases.
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM segments WHERE download_id=?", (download_id,))
            conn.execute("DELETE FROM downloads WHERE id=?", (download_id,))

    # -- segments ----------------------------------------------------------

    def save_segments(self, download_id: str, segments: Iterable[SegmentRecord]) -> None:
        rows = [(download_id, seg.idx, seg.start, seg.end, seg.pos, int(seg.done))
                for seg in segments]
        with self.db.transaction() as conn:
            conn.execute("DELETE FROM segments WHERE download_id=?", (download_id,))
            if rows:
                conn.executemany(
                    "INSERT INTO segments(download_id, idx, start, end, pos, done) "
                    "VALUES(?,?,?,?,?,?)", rows)

    def load_segments(self, download_id: str) -> list[SegmentRecord]:
        rows = self.db.query(
            "SELECT idx, start, end, pos, done FROM segments "
            "WHERE download_id=? ORDER BY idx", (download_id,))
        return [SegmentRecord(idx=row["idx"], start=row["start"], end=row["end"],
                              pos=row["pos"], done=bool(row["done"])) for row in rows]

    def flush_progress(self, download_id: str, positions: Mapping[int, int],
                       total_bytes: int) -> None:
        """Persist per-segment cursors and the aggregate byte count in one transaction."""
        if total_bytes < 0:
            raise ValueError("total_bytes must be >= 0")
        now = utc_now_iso()
        with self.db.transaction() as conn:
            for idx, pos in positions.items():
                conn.execute(
                    "UPDATE segments SET pos=?, "
                    "done=CASE WHEN ? > end THEN 1 ELSE 0 END "
                    "WHERE download_id=? AND idx=?",
                    (pos, pos, download_id, idx),
                )
            conn.execute(
                "UPDATE downloads SET total_bytes=?, updated_at=? WHERE id=?",
                (total_bytes, now, download_id),
            )

    def save_progress(self, download_id: str, segments: Iterable[SegmentRecord],
                      total_bytes: int) -> None:
        """Upsert the full segment plan *and* its cursors, then the aggregate count.

        The first checkpoint must insert the segment rows: a download paused before
        writing anything still has a resumable plan, and UPDATE-only persistence left the
        table empty so ``--resume`` silently restarted from byte 0.
        """
        if total_bytes < 0:
            raise ValueError("total_bytes must be >= 0")
        rows = [(download_id, seg.idx, seg.start, seg.end, seg.pos, int(seg.done))
                for seg in segments]
        now = utc_now_iso()
        with self.db.transaction() as conn:
            if rows:
                conn.executemany(
                    "INSERT INTO segments(download_id, idx, start, end, pos, done) "
                    "VALUES(?,?,?,?,?,?) "
                    "ON CONFLICT(download_id, idx) DO UPDATE SET "
                    "start=excluded.start, end=excluded.end, pos=excluded.pos, "
                    "done=excluded.done",
                    rows,
                )
            conn.execute(
                "UPDATE downloads SET total_bytes=?, updated_at=? WHERE id=?",
                (total_bytes, now, download_id),
            )

    # -- recovery ----------------------------------------------------------

    def recover(self) -> list[str]:
        """Startup recovery.

        Every ``active`` row becomes ``paused`` (a live process died).  Segment cursors
        are clamped into their range and marked done when ``pos > end``.  Returns the
        ids that were paused.
        """
        paused = [row["id"] for row in self.db.query(
            "SELECT id FROM downloads WHERE state='active' ORDER BY created_at, id")]
        with self.db.transaction() as conn:
            for download_id in paused:
                conn.execute(
                    "UPDATE segments SET "
                    "pos=CASE WHEN pos<start THEN start WHEN pos>end+1 THEN end+1 ELSE pos END, "
                    "done=CASE WHEN pos>end THEN 1 ELSE 0 END "
                    "WHERE download_id=?",
                    (download_id,),
                )
                conn.execute(
                    "UPDATE downloads SET state='paused', updated_at=? WHERE id=?",
                    (utc_now_iso(), download_id),
                )
        return paused

    def reconcile_segments(self, download_id: str) -> list[SegmentRecord]:
        """Clamp cursors after a crash and return the corrected segments."""
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE segments SET "
                "pos=CASE WHEN pos<start THEN start WHEN pos>end+1 THEN end+1 ELSE pos END, "
                "done=CASE WHEN pos>end THEN 1 ELSE 0 END "
                "WHERE download_id=?",
                (download_id,),
            )
        return self.load_segments(download_id)

    # -- settings ----------------------------------------------------------

    def get_setting(self, key: str, default: str | None = None) -> str | None:
        row = self.db.query_one("SELECT value FROM settings WHERE key=?", (key,))
        return row["value"] if row is not None else default

    def set_setting(self, key: str, value: str) -> None:
        self.db.execute(
            "INSERT INTO settings(key, value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


def _optional_column(row: object, key: str) -> object | None:
    """Read *key* from a :class:`sqlite3.Row`, tolerating a column that is absent.

    ``sqlite3.Row.__getitem__`` raises ``IndexError`` for an unknown column (it has no
    ``.get``).  The two checksum/schedule columns are guaranteed by the migration, but a row
    selected from an older projection or a not-yet-migrated handle must still load, so we
    fall back to ``None`` rather than crash.
    """
    try:
        return row[key]  # type: ignore[index]
    except (IndexError, KeyError):
        return None


def _download_from_row(row: object) -> DownloadRecord:
    return DownloadRecord(
        id=row["id"], url=row["url"], final_path=row["final_path"],  # type: ignore[index]
        part_path=row["part_path"],  # type: ignore[index]
        size=row["size"], etag=row["etag"],  # type: ignore[index]
        last_modified=row["last_modified"],  # type: ignore[index]
        content_type=row["content_type"], state=row["state"],  # type: ignore[index]
        conns=row["conns"], total_bytes=row["total_bytes"],  # type: ignore[index]
        error=row["error"], referer=row["referer"],  # type: ignore[index]
        user_agent=row["user_agent"],  # type: ignore[index]
        expected_sha256=_optional_column(row, "expected_sha256"),
        not_before=_optional_column(row, "not_before"),
        created_at=row["created_at"],  # type: ignore[index]
        updated_at=row["updated_at"],  # type: ignore[index]
    )


__all__ = [
    "DownloadRecord",
    "DownloadRepository",
    "STATES",
    "SegmentRecord",
    "download_id_for",
    "utc_now_iso",
]
