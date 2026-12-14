"""Download orchestration for the GUI: commands in, events out, no tkinter.

Threading contract (the part that decides whether the UI freezes):

* **The controller thread** owns the SQLite database and is the only thread that writes to
  it.  It drains a command queue, applies database work, and schedules downloads.
* **One runner thread per running download.**  It owns a :class:`DownloadEngine`, probes
  the URL, and posts lifecycle messages back to the command queue.  It never touches
  SQLite: engine checkpoints are forwarded through a queue to the controller thread.
* **The Tk main thread** only calls :meth:`list` (a lock-protected copy of an in-memory
  snapshot) and the command methods, all of which are non-blocking.
"""

from __future__ import annotations

import os
import queue
import shutil
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from amdownloader.app.events import EventBus, Failed, Finished, LogLine, Progress, StateChanged
from amdownloader.app.settings import MAX_CONCURRENT, MAX_CONNS, MIN_CONCURRENT, MIN_CONNS, Settings
from amdownloader.app.settings import default_settings, host_profile_for, organise_folder
from amdownloader.engine.download import (
    DownloadEngine,
    DownloadResult,
    EngineConfig,
    EngineProgress,
)
from amdownloader.engine.httpc import _redact_password
from amdownloader.engine.planner import DownloadPlan, probe
from amdownloader.engine.playlist import stream_paths
from amdownloader.engine.segmenter import SegmentTask
from amdownloader.fs.naming import _split_extension  # shared with unique_path: one rule only
from amdownloader.fs.naming import filename_from_url, safe_target, sanitize_filename, unique_path
from amdownloader.store.db import Database
from amdownloader.store.repository import (
    DownloadRecord,
    DownloadRepository,
    SegmentRecord,
    download_id_for,
)
from amdownloader.util.hashutil import normalise_digest, sha256_file
from amdownloader.util.paths import part_path, state_db_path
from amdownloader.util.urlutil import split_url

PROBE_TIMEOUT = 30.0
SHUTDOWN_TIMEOUT = 5.0
_LISTEN_INTERVAL = 0.05
_DB_BATCH = 200
#: Upper bound on how many URLs a single batch add may queue (a sane cap on a paste dump).
MAX_BATCH = 200
#: How many :class:`AddResult` notices the controller retains for the UI to drain.
_ADD_RESULTS_CAP = 512
#: UI-only pseudo state published by :meth:`DownloadController.remove`.
STATE_REMOVED = "removed"
#: Attempts made to delete one path before giving up.  A runner thread winding
#: down can hold a Windows file lock for a short while after the stop request,
#: so a first-pass ``PermissionError`` is transient, not fatal.
_DELETE_ATTEMPTS = 10
#: Seconds between delete attempts (read at call time so tests can shrink it).
_DELETE_RETRY_DELAY = 0.1


def _remove_path_with_retry(path: str, is_tree: bool = False) -> str | None:
    """Delete one path, retrying transient locks.  Never raises.

    Returns ``None`` when the path is gone afterwards (including when it never
    existed: an absent file is nothing to do, not a failure) and a
    ``"TypeName: message"`` reason string when it could not be removed.  With
    ``is_tree`` the path is removed recursively, but only if it is a real
    directory: a symlink there is refused, never followed.
    """
    attempts = max(1, int(_DELETE_ATTEMPTS))
    delay = max(0.0, float(_DELETE_RETRY_DELAY))
    reason: str | None = None
    for attempt in range(attempts):
        try:
            if is_tree:
                if os.path.islink(path):
                    return "refusing to delete a symlinked directory"
                if not os.path.isdir(path):
                    if not os.path.lexists(path):
                        return None
                    return "refusing to delete: expected a directory"
                shutil.rmtree(path)
            else:
                os.unlink(path)
            return None
        except FileNotFoundError:
            return None
        except OSError as exc:
            reason = f"{type(exc).__name__}: {exc}"
        if attempt + 1 < attempts and delay:
            time.sleep(delay)
    return reason


def _record_file_targets(record: DownloadRecord) -> list[tuple[str, bool]]:
    """Every path a record owns, in delete order, as ``(path, is_tree)``.

    Built only from the record's own stored paths — never from UI-supplied
    text — so a tampered view cannot aim deletion elsewhere.  The stream spool
    directory and checkpoint are derived from the part path; when the record
    never got one, the derived names would be meaningless, so they are skipped.
    """
    candidates: list[tuple[str, bool]] = []
    if record.final_path:
        candidates.append((str(record.final_path), False))
    if record.part_path:
        candidates.append((str(record.part_path), False))
        spool_dir, checkpoint = stream_paths(record.part_path)
        candidates.append((str(spool_dir), True))
        candidates.append((str(checkpoint), False))
    targets: list[tuple[str, bool]] = []
    seen: set[str] = set()
    for path, is_tree in candidates:
        key = os.path.normcase(os.path.abspath(path))
        if key in seen:
            continue
        seen.add(key)
        targets.append((path, is_tree))
    return targets


@dataclass(frozen=True, slots=True)
class AddResult:
    """Outcome of one URL on the add path, drained by the UI.

    ``kind`` is one of ``"added"`` (freshly queued), ``"duplicate"`` (already tracked in the
    list, so nothing was re-queued), ``"bad"`` (the URL failed validation) or ``"truncated"``
    (the batch exceeded :data:`MAX_BATCH`).  This is how an add returns a result without the
    Tk thread blocking on the controller thread.
    """

    kind: str
    download_id: str | None = None
    url: str | None = None
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class DownloadView:
    """An immutable snapshot row the UI can render without touching SQLite."""

    id: str
    name: str
    path: str
    url: str
    host: str
    size: int | None
    downloaded: int
    state: str
    conns: int
    error: str | None = None
    #: Epoch seconds before which this download must not start (0 = no schedule).  Persisted
    #: with the download record (UTC ISO text), so a restart restores the gate; the view
    #: carries it back as an epoch float for the "Queued (starts ...)" label.
    not_before: float = 0.0
    #: Lowercase hex digest the finished file must match (None = no verification).  Feature:
    #: checksum verification; shown (truncated) in the details pane.
    expected_sha256: str | None = None


@dataclass(slots=True)
class _Link:
    """Mutable bookkeeping for one download, owned by the controller thread."""

    id: str
    record: DownloadRecord
    folder: str
    filename: str | None
    conns: int
    stop: threading.Event
    state: str = "queued"
    running: bool = False
    resume: bool = False
    resume_wanted: bool = False
    resume_tasks: list[SegmentTask] | None = None
    engine: DownloadEngine | None = None
    thread: threading.Thread | None = None
    started: int = 0
    #: Epoch seconds this download may not start before (0 = now).  Persisted as UTC ISO text
    #: on the record and restored at startup; cleared in storage by start-now, which is
    #: exactly its purpose (feature: per-download "start at").
    not_before: float = 0.0


class _ProgressSink:
    """Engine progress store that forwards checkpoints to the controller thread."""

    def __init__(self, ops: queue.SimpleQueue[tuple[Any, ...]], download_id: str) -> None:
        self._ops = ops
        self._download_id = download_id

    def save(self, tasks: Any, total_bytes: int) -> None:
        rows = [(int(task.idx), int(task.start), int(task.end), int(task.pos), bool(task.done))
                for task in tasks]
        self._ops.put(("progress", self._download_id, rows, int(total_bytes)))


def _delete_record_files(record: DownloadRecord) -> tuple[int, list[str]]:
    """Delete every file the record owns; returns ``(removed_count, failures)``.

    ``failures`` holds ``"path: reason"`` strings.  A directory at one of the
    file slots is refused rather than deleted: only the stream spool directory
    derived from the part path may be removed as a tree.
    """
    removed = 0
    failures: list[str] = []
    for path, is_tree in _record_file_targets(record):
        if not is_tree and os.path.isdir(path) and not os.path.islink(path):
            failures.append(f"{path}: refusing to delete an unexpected directory")
            continue
        existed = os.path.lexists(path)
        reason = _remove_path_with_retry(path, is_tree=is_tree)
        if reason is None:
            if existed:
                removed += 1
        else:
            failures.append(f"{path}: {reason}")
    return removed, failures


class DownloadController:
    """Owns downloads, the state database and the command thread."""

    def __init__(self, bus: EventBus, settings: Settings | None = None,
                 db_path: str | os.PathLike[str] | None = None) -> None:
        self.bus = bus
        self._settings = (settings or default_settings()).normalized()
        self._db_path = os.fspath(db_path) if db_path is not None else os.fspath(state_db_path())
        self._commands: queue.Queue[tuple[Any, ...]] = queue.Queue()
        self._db_ops: queue.SimpleQueue[tuple[Any, ...]] = queue.SimpleQueue()
        self._links: dict[str, _Link] = {}
        self._pending: list[str] = []
        #: Destination paths claimed by live runner threads, canonical and case-folded.
        #: A download owns ``dest`` *and* ``dest + PART_SUFFIX``; two runners resolving the
        #: same name in the same folder would share both, and the part-file ``os.replace``
        #: commit would hand one download the other's bytes.  On-disk existence is not
        #: enough to see that: while a download runs only the part file exists.
        self._reserved_dests: set[str] = set()
        self._reserved_lock = threading.Lock()
        self._views: dict[str, DownloadView] = {}
        self._add_results: deque[AddResult] = deque(maxlen=_ADD_RESULTS_CAP)
        self._start_counter = 0
        self._lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._max_concurrent = self._settings.max_concurrent
        self._db: Database | None = None
        self._repo: DownloadRepository | None = None
        self._closing = False
        self._closed = False

    # -- public API (callable from any thread, never blocks) ----------------

    @property
    def settings(self) -> Settings:
        return self._settings

    def start(self) -> None:
        """Start the controller thread (idempotent)."""
        with self._lifecycle_lock:
            if self._closed:
                raise RuntimeError("controller is closed")
            if self._thread is not None:
                return
            self._thread = threading.Thread(target=self._run, name="amdl-controller", daemon=True)
            self._thread.start()

    def add(self, url: str, folder: str | None = None, filename: str | None = None,
            conns: int | None = None, referer: str | None = None,
            start_at: float | None = None,
            expected_sha256: str | None = None) -> None:
        """Queue a new download.  Raises ``ValueError`` for an unusable URL.

        ``start_at`` is an epoch-seconds gate (feature: per-download start-at scheduling): the
        item stays queued and its slot stays free until then.  It is persisted, so a restart
        restores the gate, and :meth:`start_now` clears the stored value too.

        ``expected_sha256`` (feature: checksum verification) is normalised here, on the
        caller's thread: a malformed value is dropped with a log line rather than raised,
        because a bad expected digest must never block the download itself.
        """
        cleaned = (url or "").strip()
        split_url(cleaned)  # pure validation; raises for non-http(s) or hostless URLs
        digest: str | None = None
        if expected_sha256:
            try:
                digest = normalise_digest(expected_sha256)
            except ValueError as exc:
                self.bus.publish(LogLine(f"ignoring unusable expected checksum: {exc}"))
        with self._lifecycle_lock:
            if self._closing or self._closed:
                raise RuntimeError("controller is closing")
            self._commands.put(("add", {
                "url": cleaned,
                "folder": folder or self._settings.default_folder,
                "filename": filename or None,
                "conns": conns,
                "referer": referer or None,
                "start_at": _epoch_or_none(start_at),
                "expected_sha256": digest,
            }))

    def pause(self, download_id: str) -> None:
        self._commands.put(("pause", download_id))

    def resume(self, download_id: str) -> None:
        self._commands.put(("resume", download_id))

    def cancel(self, download_id: str) -> None:
        self._commands.put(("cancel", download_id))

    def start_now(self, download_id: str) -> None:
        """Jump the queue: start this download next, yielding a slot if the queue is full."""
        self._commands.put(("start_now", download_id))

    def move(self, download_id: str, delta: int) -> None:
        """Shift a queued download within the pending queue by ``delta`` places (-1 up)."""
        self._commands.put(("move", download_id, int(delta)))

    def retry(self, download_id: str) -> None:
        """Queue a failed or canceled download again (continues from its part file when valid)."""
        self._commands.put(("retry", download_id))

    def add_many(self, urls: list[str], folder: str | None = None,
                 filename: str | None = None, conns: int | None = None,
                 referer: str | None = None,
                 start_at: float | None = None) -> list[AddResult]:
        """Queue one download per pasted line, in the order given (batch add support).

        Blank lines are ignored; lines that are not usable http(s) URLs and lines beyond
        :data:`MAX_BATCH` are reported in the returned list and never block the rest of the
        batch.  ``filename`` is accepted for symmetry with :meth:`add` and ignored: a batch
        names every file from its own URL.  ``start_at`` (epoch seconds) applies to every
        URL in the batch, like the other shared fields.  Duplicates cannot be judged here
        (only the controller thread owns the live list), so they surface later through
        :meth:`take_add_results`.
        """
        del filename  # a batch takes one name per URL, not one name for all
        reports: list[AddResult] = []
        with self._lifecycle_lock:
            if self._closing or self._closed:
                raise RuntimeError("controller is closing")
            target_folder = folder or self._settings.default_folder
            queued = 0
            for line in urls:
                cleaned = (line or "").strip()
                if not cleaned:
                    continue
                try:
                    split_url(cleaned)
                except ValueError as exc:
                    reports.append(AddResult("bad", None, cleaned, str(exc)))
                    continue
                if queued >= MAX_BATCH:
                    reports.append(
                        AddResult("truncated", None, cleaned,
                                  f"batch limited to {MAX_BATCH} URLs"))
                    continue
                queued += 1
                self._commands.put(("add", {
                    "url": cleaned,
                    "folder": target_folder,
                    "filename": None,
                    "conns": conns,
                    "referer": referer or None,
                    "start_at": _epoch_or_none(start_at),
                }))
                reports.append(AddResult("added", None, cleaned))
        return reports

    def take_add_results(self) -> list[AddResult]:
        """Pop the add-path notices (duplicates) the UI has not shown yet."""
        with self._lock:
            if not self._add_results:
                return []
            drained = list(self._add_results)
            self._add_results.clear()
            return drained

    def _note_add(self, result: AddResult) -> None:
        with self._lock:
            self._add_results.append(result)

    def _scrub(self, message: str) -> str:
        """Strip the proxy password from an engine message before it is stored or shown.

        The engine scrubs its own exceptions, but any other failure text (an OS error,
        a third-party traceback string) could still carry the credential from the proxy
        spec, so every failure message passes through here as one choke point.
        """
        try:
            return _redact_password(message,
                                    getattr(self._settings, "proxy_password", ""),
                                    getattr(self._settings, "proxy", ""))
        except Exception:  # pragma: no cover - scrubbing must never swallow the failure
            return message

    def remove(self, download_id: str, delete_files: bool = False) -> None:
        """Untrack a download; with ``delete_files`` also remove its own files."""
        self._commands.put(("remove", download_id, bool(delete_files)))

    def set_max_concurrent(self, value: int) -> None:
        self._commands.put(("max_concurrent", int(value)))

    def apply_settings(self, settings: Settings) -> None:
        """Adopt new settings without a restart (the dialog saves, then calls this)."""
        self._settings = settings.normalized()
        self._commands.put(("max_concurrent", self._settings.max_concurrent))

    def list(self) -> list[DownloadView]:
        """Return the current snapshot rows in insertion order (no database access)."""
        with self._lock:
            return list(self._views.values())

    def is_running(self, download_id: str) -> bool:
        with self._lock:
            view = self._views.get(download_id)
        return view is not None and view.state == "active"

    # -- lifecycle ---------------------------------------------------------

    def close(self, timeout: float = SHUTDOWN_TIMEOUT) -> None:
        """Stop every engine, persist final states and close the database."""
        with self._lifecycle_lock:
            if self._closed:
                return
            self._closed = True
            self._closing = True
            self._commands.put(("shutdown",))
        thread = self._thread
        if thread is None:
            return
        thread.join(timeout=max(0.1, timeout))
        if thread.is_alive():
            # Abandon the controller; daemon threads die with the process and the part
            # files stay resumable.  Never block the UI longer than the caller allowed.
            return
        if self._db is not None:
            self._db.close()

    # -- controller thread -------------------------------------------------

    def _run(self) -> None:
        db = Database(self._db_path)
        repo = DownloadRepository(db)
        self._db, self._repo = db, repo
        try:
            repo.recover()
            self._load_existing(repo)
            while True:
                try:
                    item = self._commands.get(timeout=_LISTEN_INTERVAL)
                except queue.Empty:
                    item = None
                if item is not None:
                    if not self._handle(item):
                        break
                    self._drain_commands()
                self._drain_db_ops()
                self._schedule()
        finally:
            self._shutdown_links(repo)

    def _drain_commands(self) -> None:
        for _ in range(_DB_BATCH):
            try:
                item = self._commands.get_nowait()
            except queue.Empty:
                return
            if not self._handle(item):
                self._closing = True
                return

    def _handle(self, item: tuple[Any, ...]) -> bool:
        kind = item[0]
        try:
            if kind == "shutdown":
                return False
            if kind == "add":
                self._cmd_add(item[1])
            elif kind == "pause":
                self._cmd_pause(item[1])
            elif kind == "resume":
                self._cmd_resume(item[1])
            elif kind == "cancel":
                self._cmd_cancel(item[1])
            elif kind == "start_now":
                self._cmd_start_now(item[1])
            elif kind == "move":
                self._cmd_move(item[1], item[2])
            elif kind == "retry":
                self._cmd_retry(item[1])
            elif kind == "remove":
                self._cmd_remove(item[1], item[2] if len(item) > 2 else False)
            elif kind == "max_concurrent":
                self._max_concurrent = max(MIN_CONCURRENT,
                                           min(MAX_CONCURRENT, int(item[1])))
            elif kind == "prepared":
                self._cmd_prepared(item[1], item[2], item[3])
            elif kind == "finished":
                self._cmd_finished(item[1], item[2])
            elif kind == "stopped":
                self._cmd_stopped(item[1])
            elif kind == "failed":
                self._cmd_failed(item[1], item[2])
        except Exception as exc:  # a bad command must never kill the controller thread
            self.bus.publish(LogLine(f"controller: {type(exc).__name__}: {exc}"))
        return True

    # -- commands ----------------------------------------------------------

    def _cmd_add(self, payload: dict[str, Any]) -> None:
        assert self._repo is not None
        url = str(payload["url"])
        folder_text = str(payload["folder"] or self._settings.default_folder)
        filename = payload.get("filename")
        referer = payload.get("referer")
        start_at = _epoch_or_none(payload.get("start_at"))
        # Feature: checksum verification.  add() normalises, but hand-built commands (local
        # API tests, replays) can still carry junk, and one bad digest must not lose the
        # download: drop it with a log line instead of raising inside the controller thread.
        expected = payload.get("expected_sha256")
        if expected:
            try:
                expected = normalise_digest(str(expected))
            except ValueError:
                self.bus.publish(LogLine("ignoring unusable expected checksum"))
                expected = None
        schedule = _iso_from_epoch(start_at)  # feature: persisted "start at"
        base_name = sanitize_filename(filename) if filename else filename_from_url(url)
        # Auto-organise (feature): sort by the FINAL file name's extension into a category
        # subfolder, decided ONCE here at add time - a resumed or in-flight download keeps its
        # recorded path, so files never move mid-flight.
        folder = Path(organise_folder(base_name, folder_text,
                                      self._settings.auto_organise)).expanduser()
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.bus.publish(LogLine(f"cannot use folder {folder}: {exc}"))
            return

        conns = payload.get("conns")
        if conns is None:
            conns = self._settings.max_conns
        conns = max(MIN_CONNS, min(MAX_CONNS, int(conns)))

        # Same URL already live in the list: report it to the UI instead of quietly
        # queueing a second copy under a different file name.
        tracked = self._tracked_link_for(url)
        if tracked is not None:
            self._note_add(AddResult("duplicate", tracked.id, url))
            self.bus.publish(StateChanged(tracked.id, tracked.state))
            return

        target = safe_target(folder, base_name)
        download_id = download_id_for(url, os.fspath(target))
        existing = self._repo.get_download(download_id)
        resumable = (existing is not None
                     and existing.state in ("queued", "active", "paused", "failed")
                     and Path(existing.part_path).is_file())
        if existing is not None and not resumable:
            target = unique_path(target)
            download_id = download_id_for(url, os.fspath(target))
            existing = None
        elif existing is None and target.exists():
            target = unique_path(target)
            download_id = download_id_for(url, os.fspath(target))

        if download_id in self._links:
            self._note_add(AddResult("duplicate", download_id, url))
            self.bus.publish(StateChanged(download_id, self._links[download_id].state))
            return

        if existing is None:
            record = DownloadRecord(
                id=download_id, url=url, final_path=os.fspath(target),
                part_path=os.fspath(part_path(target)), size=None, etag=None,
                last_modified=None, content_type=None, state="queued", conns=conns,
                referer=referer, expected_sha256=expected, not_before=schedule)
        else:
            record = existing
            record.url = url
            record.conns = conns
            record.referer = referer or record.referer
            record.state = "queued"
            # Re-adding a resumable row replaces its expectations with the new ones.
            record.expected_sha256 = expected
            record.not_before = schedule
        # The in-memory record must carry both values BEFORE any upsert: later full-row
        # upserts (e.g. _cmd_prepared) would otherwise write NULL over the columns.
        self._repo.upsert_download(record)
        # Pin the contract on the repo's dedicated setters too (cheap redundant UPDATE,
        # and keeps the persistence path exercised even if the record fields drift).
        self._repo.set_expected_sha256(download_id, expected)
        self._repo.set_not_before(download_id, schedule)

        link = _Link(id=download_id, record=record, folder=os.fspath(folder),
                     filename=filename, conns=conns, stop=threading.Event(),
                     state="queued", resume=resumable,
                     not_before=start_at or 0.0)
        self._links[download_id] = link
        if download_id not in self._pending:
            self._pending.append(download_id)
        self._set_view(link)
        self.bus.publish(StateChanged(download_id, "queued"))

    def _cmd_pause(self, download_id: str) -> None:
        assert self._repo is not None
        link = self._links.get(download_id)
        if link is None or link.state == "complete":
            return
        link.resume_wanted = False
        if link.running:
            link.stop.set()
            if link.engine is not None:
                link.engine.request_stop()
        if download_id in self._pending:
            self._pending.remove(download_id)
        link.state = "paused"
        self._repo.update_state(download_id, "paused")
        self._set_view(link)
        self.bus.publish(StateChanged(download_id, "paused"))

    def _cmd_resume(self, download_id: str) -> None:
        assert self._repo is not None
        link = self._links.get(download_id)
        if link is None or link.state == "complete":
            return
        if link.running:
            # The engine is still winding down from a pause; resume as soon as the runner
            # reports that it stopped, instead of dropping the user's command.
            link.resume_wanted = True
            return
        part = Path(link.record.part_path)
        link.resume = (link.record.size is not None and part.is_file()
                       and part.stat().st_size == link.record.size)
        link.state = "queued"
        self._repo.update_state(download_id, "queued")
        if download_id not in self._pending:
            self._pending.append(download_id)
        self._set_view(link)
        self.bus.publish(StateChanged(download_id, "queued"))

    def _tracked_link_for(self, url: str) -> _Link | None:
        """The live link already downloading (or queued for) this URL, if any."""
        for link in self._links.values():
            if link.record.url == url and link.state in ("queued", "active", "paused"):
                return link
        return None

    def _cmd_start_now(self, download_id: str) -> None:
        """Jump this download to the head of the queue, yielding a slot if all are busy."""
        assert self._repo is not None
        link = self._links.get(download_id)
        if link is None or link.running or link.state in ("active", "complete"):
            return
        link.not_before = 0.0  # "start now" overrides a scheduled start time
        # ... in storage as well: a start-now item that never survived to its time must not
        # re-arm its gate after a restart.
        link.record.not_before = None
        self._repo.set_not_before(download_id, None)
        self._set_view(link)  # drop the "starts ..." label from the row right away
        if download_id in self._pending:
            self._pending.remove(download_id)
        self._pending.insert(0, download_id)
        if link.state != "queued":
            # A paused row re-arms like a resume: continue from its part file when valid.
            part = Path(link.record.part_path)
            link.resume = (link.record.size is not None and part.is_file()
                           and part.stat().st_size == link.record.size)
            link.state = "queued"
            self._repo.update_state(download_id, "queued")
            self._set_view(link)
            self.bus.publish(StateChanged(download_id, "queued"))
        active = [candidate for candidate in self._links.values() if candidate.running]
        if len(active) >= self._max_concurrent:
            # Free a slot now: the newest active download yields its place to this one.
            victim = max(active, key=lambda candidate: candidate.started)
            self._cmd_pause(victim.id)

    def _cmd_move(self, download_id: str, delta: int) -> None:
        """Swap a queued download with its neighbour in the pending queue, and in the rows."""
        if download_id not in self._pending:
            return
        index = self._pending.index(download_id)
        target = index + delta
        if target < 0 or target >= len(self._pending):
            return
        neighbour = self._pending[target]
        self._pending[index], self._pending[target] = neighbour, download_id
        # The table shows the snapshot order, so the two rows must swap there too; the
        # UI's row reconcile then moves the tree item on the next tick.
        with self._lock:
            ids = list(self._views)
            if download_id in ids and neighbour in ids:
                first, second = ids.index(download_id), ids.index(neighbour)
                ids[first], ids[second] = ids[second], ids[first]
                self._views = {key: self._views[key] for key in ids}
        state = self._links[download_id].state if download_id in self._links else "queued"
        self.bus.publish(StateChanged(download_id, state))

    def _cmd_retry(self, download_id: str) -> None:
        """Re-queue a failed or canceled download and clear its recorded error."""
        assert self._repo is not None
        link = self._links.get(download_id)
        if link is None or link.running or link.state not in ("failed", "canceled"):
            return
        part = Path(link.record.part_path)
        link.resume = (link.record.size is not None and part.is_file()
                       and part.stat().st_size == link.record.size)
        link.resume_wanted = False
        link.record.error = None
        link.state = "queued"
        # update_state writes error=None, so the stored row loses the old failure text too.
        self._repo.update_state(download_id, "queued")
        link.record.error = None
        if download_id not in self._pending:
            self._pending.append(download_id)
        self._set_view(link)
        self.bus.publish(StateChanged(download_id, "queued"))

    def _cmd_cancel(self, download_id: str) -> None:
        assert self._repo is not None
        link = self._links.get(download_id)
        if link is None:
            return
        if link.running:
            link.stop.set()
            if link.engine is not None:
                link.engine.request_stop()
        if download_id in self._pending:
            self._pending.remove(download_id)
        link.state = "canceled"
        self._repo.update_state(download_id, "canceled")
        self._set_view(link)
        self.bus.publish(StateChanged(download_id, "canceled"))

    def _cmd_remove(self, download_id: str, delete_files: bool = False) -> None:
        assert self._repo is not None
        link = self._links.pop(download_id, None)
        if link is None:
            return
        if link.running:
            link.stop.set()
            if link.engine is not None:
                link.engine.request_stop()
        if download_id in self._pending:
            self._pending.remove(download_id)
        # Files are deleted before the row so the record's own paths are still
        # the source of truth; a failed delete never blocks untracking.
        if delete_files:
            removed, failures = _delete_record_files(link.record)
            name = os.path.basename(str(link.record.final_path)) or download_id
            summary = f"remove {name}: deleted {removed} item(s)"
            if failures:
                summary += f", {len(failures)} failed: " + "; ".join(failures)
            self.bus.publish(LogLine(self._scrub(summary), download_id))
        self._repo.delete_download(download_id)
        with self._lock:
            self._views.pop(download_id, None)
        self.bus.publish(StateChanged(download_id, STATE_REMOVED))

    def _cmd_prepared(self, download_id: str, plan: DownloadPlan, dest: str) -> None:
        assert self._repo is not None
        link = self._links.get(download_id)
        if link is None or link.stop.is_set():
            return
        record = link.record
        record.final_path = dest
        record.part_path = os.fspath(part_path(dest))
        record.size = plan.size
        record.etag = plan.etag
        record.last_modified = plan.last_modified
        record.content_type = plan.content_type
        record.state = "active"
        self._repo.upsert_download(record)
        link.state = "active"
        self._set_view(link)
        self.bus.publish(StateChanged(download_id, "active"))

    def _cmd_finished(self, download_id: str, result: DownloadResult) -> None:
        assert self._repo is not None
        link = self._links.get(download_id)
        if link is None:
            return
        link.running = False
        link.engine = None
        link.resume_tasks = None
        link.resume = False
        link.resume_wanted = False
        link.record.size = result.size
        link.record.total_bytes = result.size
        # Feature: checksum verification.  Hashing the final file runs here, on the controller
        # thread, never on the Tk thread; a multi-GB file therefore costs the UI nothing.  A
        # mismatch is a FAILURE, and the file is NEVER deleted - the user decides what to do
        # with a file that hashed wrong, not us.
        expected = link.record.expected_sha256
        if expected:
            try:
                actual = sha256_file(result.path)
            except OSError as exc:
                self._reject_checksum(download_id, link, result,
                                     f"could not read the finished file to verify: {exc}")
                return
            if actual != expected:
                self._reject_checksum(
                    download_id, link, result,
                    f"checksum did not match: expected {expected[:12]}…, got {actual[:12]}…")
                return
        link.state = "complete"
        self._repo.update_state(download_id, "complete")
        self._set_view(link, size=result.size, downloaded=result.size, path=result.path)
        self.bus.publish(Finished(download_id=download_id, path=result.path, size=result.size,
                                  sha256=result.sha256, elapsed=result.elapsed,
                                  fetched_bytes=result.fetched_bytes))
        if expected:
            self.bus.publish(LogLine(f"checksum verified: {actual[:12]}…", download_id))
        self.bus.publish(StateChanged(download_id, "complete"))

    def _reject_checksum(self, download_id: str, link: _Link, result: DownloadResult,
                         message: str) -> None:
        """Finish path when the checksum cannot be honoured: fail the row, keep the file."""
        message = self._scrub(message)
        link.state = "failed"
        link.record.error = message
        self._repo.update_state(download_id, "failed", message)
        self._set_view(link, size=result.size, downloaded=result.size, path=result.path,
                       error=message)
        self.bus.publish(LogLine(f"checksum check failed: {message}", download_id))
        self.bus.publish(Failed(download_id, message))
        self.bus.publish(StateChanged(download_id, "failed"))

    def _cmd_stopped(self, download_id: str) -> None:
        assert self._repo is not None
        link = self._links.get(download_id)
        if link is None:
            return
        link.running = False
        link.engine = None
        link.resume_tasks = None
        if link.resume_wanted:
            # Pause followed by resume while the engine was still winding down.
            link.resume_wanted = False
            self._cmd_resume(download_id)
            return
        if link.state in ("active", "queued"):
            link.state = "paused"
            self._repo.update_state(download_id, "paused")
            self._set_view(link)
            self.bus.publish(StateChanged(download_id, "paused"))

    def _cmd_failed(self, download_id: str, message: str) -> None:
        assert self._repo is not None
        link = self._links.get(download_id)
        if link is None:
            return
        # One choke point: nothing that reaches storage, the rows or the UI carries a
        # proxy password.
        message = self._scrub(message)
        link.running = False
        link.engine = None
        link.resume_tasks = None
        link.resume_wanted = False
        link.state = "failed"
        self._repo.update_state(download_id, "failed", message)
        self._set_view(link, error=message)
        self.bus.publish(Failed(download_id, message))
        self.bus.publish(StateChanged(download_id, "failed"))

    # -- scheduling --------------------------------------------------------

    def _schedule(self) -> None:
        """Fill free slots with the first DUE queued items, in queue order.

        Index scan instead of pop(0): an item held back by its start-at gate must stay in
        the queue untouched (pop-then-reappend would shuffle it behind items added later).
        Dead or already-running ids are removed in place, like the old pop path did.
        """
        active = sum(1 for link in self._links.values() if link.running)
        now = time.time()
        index = 0
        while index < len(self._pending) and active < self._max_concurrent:
            download_id = self._pending[index]
            link = self._links.get(download_id)
            if link is None or link.running:
                del self._pending[index]
                continue
            if link.not_before and link.not_before > now:
                index += 1
                continue
            del self._pending[index]
            self._start(link)
            active += 1

    def _start(self, link: _Link) -> None:
        assert self._repo is not None
        tasks: list[SegmentTask] | None = None
        if link.resume:
            try:
                records = self._repo.reconcile_segments(link.id)
            except Exception:
                records = []
            tasks = [SegmentTask(idx=rec.idx, start=rec.start, end=rec.end, pos=rec.pos,
                                 done=rec.done) for rec in records] or None
            if tasks is None:
                link.resume = False
        link.resume_tasks = tasks
        link.stop = threading.Event()
        link.running = True
        # Book the start order so "start now" knows which active download is the newest.
        self._start_counter += 1
        link.started = self._start_counter
        thread = threading.Thread(target=self._runner_main, args=(link,),
                                  name=f"amdl-dl-{link.id[:8]}", daemon=True)
        link.thread = thread
        thread.start()

    # -- runner thread (never touches SQLite) ------------------------------

    def _runner_main(self, link: _Link) -> None:
        engine: DownloadEngine | None = None
        reserved: Path | None = None
        try:
            headers = self._request_headers(link)
            # The probe is a real network request and it decides the plan for every byte
            # that follows, so it must go through the proxy the owner configured - not the
            # one the environment happens to advertise.  ``proxy=""`` is passed explicitly
            # for the same reason: an omitted keyword means "resolve from the environment".
            plan = probe(link.record.url, headers=headers, timeout=PROBE_TIMEOUT,
                         proxy=self._settings.proxy,
                         proxy_password=getattr(self._settings, "proxy_password", ""))
            dest = self._resume_destination(link, plan)
            if dest is None:
                folder = Path(link.folder)
                name = sanitize_filename(link.filename) if link.filename else plan.filename
                dest = self._reserve_destination(folder, name)
            else:
                # A resumed download owns the path it already wrote to; claim it, never
                # rename it, so a fresh download with the same name routes around it.
                dest = self._claim_destination(dest)
            reserved = dest
            if link.stop.is_set():
                self._post("stopped", link.id)
                return
            self._post("prepared", link.id, plan, os.fspath(dest))
            # A 0 cap means unlimited (EngineConfig.rate_limit stays None); the token bucket is
            # bytes/s and the setting is kB/s, so scale by 1024 - the same contract the CLI uses.
            cap_kbps = getattr(self._settings, "max_speed_kbps", 0) or 0
            rate_limit = float(cap_kbps * 1024) if cap_kbps > 0 else None
            config = EngineConfig(url=link.record.url, dest=dest, conns=link.conns,
                                  auto_tune=self._settings.auto_conns,
                                  headers=headers or {},
                                  part_path=part_path(dest),
                                  proxy=self._settings.proxy,
                                  rate_limit=rate_limit,
                                  proxy_password=getattr(self._settings, "proxy_password", ""))
            engine = DownloadEngine(
                config, plan=plan, resume_tasks=link.resume_tasks,
                # The whole persisted validator, not just the ETag: an ETag-less server
                # identifies the object by Last-Modified, and resume is only safe against
                # the object the saved bytes belong to.
                expected_validator=((link.record.etag or link.record.last_modified)
                                    if link.resume_tasks else None),
                expected_size=link.record.size if link.resume_tasks else None,
                progress_store=_ProgressSink(self._db_ops, link.id),
                progress_callback=lambda progress: self._publish_progress(link.id, progress),
                stop_event=link.stop)
            link.engine = engine
            result = engine.run()
            if result.complete:
                self._post("finished", link.id, result)
            else:
                self._post("stopped", link.id)
        except BaseException as exc:
            link.engine = None
            self._post("failed", link.id, _describe(exc))
        finally:
            # Every exit path - success, stop, removal, exception - frees the name, so a
            # finished or failed download never shadows the next one of the same name.
            self._release_destination(reserved)

    # -- destination reservations (runner threads, lock serialised) -----------

    @staticmethod
    def _dest_key(path: str | os.PathLike[str]) -> str:
        """Canonical identity of a destination: case-, symlink- and 8.3-folded.

        ``normpath`` alone is not enough on Windows: the same file can be spelled with a
        short (``ARFANM~1``) or long directory name, and ``safe_target`` resolves to the
        long form, so a resume path handed over verbatim would otherwise look like a
        different destination from a freshly resolved one.  ``realpath`` is what
        :meth:`pathlib.Path.resolve` uses, so both spellings collapse to one key.
        """
        return os.path.normcase(os.path.realpath(os.fspath(path)))

    def _reserve_destination(self, folder: str | os.PathLike[str],
                             name: str) -> Path:
        """Claim a free destination for *name* in *folder*; the claim is held by the caller.

        Serialises through ``_reserved_lock`` so two runners that start at the same moment
        cannot both be handed the same path: the second sees the first one's entry and moves
        on to ``name (1).ext``, exactly the rule :func:`~amdownloader.fs.naming.unique_path`
        applies to files that already exist on disk.
        """
        base = safe_target(folder, name)
        with self._reserved_lock:
            candidate = base
            counter = 1
            while candidate.exists() or self._dest_key(candidate) in self._reserved_dests:
                stem, ext = _split_extension(base.name)
                candidate = base.parent / f"{stem} ({counter}){ext}"
                counter += 1
            self._reserved_dests.add(self._dest_key(candidate))
        return candidate

    def _claim_destination(self, path: Path) -> Path:
        """Register a destination chosen elsewhere (a resume), without renaming it."""
        with self._reserved_lock:
            self._reserved_dests.add(self._dest_key(path))
        return path

    def _release_destination(self, path: str | os.PathLike[str] | None) -> None:
        """Free a claimed destination.  Idempotent: releasing twice is not an error."""
        if not path:
            return
        with self._reserved_lock:
            self._reserved_dests.discard(self._dest_key(path))

    def _request_headers(self, link: _Link) -> dict[str, str] | None:
        """Merge the per-record referer with the host profile for this URL (feature: per-host
        profiles).  The record's own referer wins; the profile supplies a referer only when the
        record has none, plus any user-agent and cookie header.  Returns None when there is
        nothing to send.  Cookie values never leave this method: they are not logged or shown.
        """
        try:
            host = split_url(link.record.url).host
        except ValueError:
            host = ""
        profile = host_profile_for(getattr(self._settings, "host_profiles", None), host)
        headers: dict[str, str] = {}
        referer = link.record.referer or profile.get("referer")
        if referer:
            headers["Referer"] = str(referer)
        if profile.get("user_agent"):
            headers["User-Agent"] = profile["user_agent"]
        if profile.get("cookies"):
            headers["Cookie"] = profile["cookies"]
        return headers or None

    def _resume_destination(self, link: _Link, plan: DownloadPlan) -> Path | None:
        """Return the recorded destination when the part file can really be resumed."""
        if not link.resume:
            return None
        recorded = Path(link.record.final_path)
        part = Path(link.record.part_path)
        size = plan.size
        if size is not None and part.is_file() and part.stat().st_size == size:
            return recorded
        link.resume = False
        link.resume_tasks = None
        try:
            part.unlink()
        except OSError:
            pass
        return None

    def _publish_progress(self, download_id: str, progress: EngineProgress) -> None:
        self.bus.publish(Progress(download_id=download_id, downloaded=progress.downloaded,
                                  total=progress.total, speed=progress.speed,
                                  active_workers=progress.active_workers,
                                  elapsed=progress.elapsed,
                                  # HLS/DASH segment counts (None for plain segmented files -
                                  # the UI then shows nothing extra).
                                  segments_done=getattr(progress, "segments_done", None),
                                  segments_total=getattr(progress, "segments_total", None)))

    def _post(self, kind: str, *payload: Any) -> None:
        self._commands.put((kind, *payload))

    # -- database work (controller thread only) ----------------------------

    def _drain_db_ops(self) -> None:
        for _ in range(_DB_BATCH):
            try:
                op = self._db_ops.get_nowait()
            except queue.Empty:
                return
            if op[0] != "progress":
                continue
            _, download_id, rows, total = op
            link = self._links.get(download_id)
            if link is None or self._repo is None:
                continue
            try:
                records = [SegmentRecord(idx=idx, start=start, end=end, pos=pos, done=done)
                           for idx, start, end, pos, done in rows]
                self._repo.save_progress(download_id, records, int(total))
            except Exception as exc:
                self.bus.publish(LogLine(f"progress save failed: {exc}", download_id))
                continue
            link.record.total_bytes = int(total)
            self._set_view(link, downloaded=int(total))

    def _load_existing(self, repo: DownloadRepository) -> None:
        for record in repo.list_downloads():
            if record.state in ("active", "queued"):
                record.state = "paused"
                repo.update_state(record.id, "paused")
            link = _Link(id=record.id, record=record,
                         folder=os.fspath(Path(record.final_path).parent),
                         filename=None, conns=record.conns, stop=threading.Event(),
                         state=record.state,
                         # Feature: persisted "start at".  The stored ISO gate survives the
                         # restart; a junk value restores as no gate, never as a crash.
                         not_before=_epoch_from_iso(record.not_before))
            self._links[record.id] = link
            self._set_view(link)

    def _shutdown_links(self, repo: DownloadRepository) -> None:
        """Final pass on the controller thread: stop, drain checkpoints, mark paused."""
        deadline = time.monotonic() + SHUTDOWN_TIMEOUT
        for link in list(self._links.values()):
            if link.running:
                link.stop.set()
                if link.engine is not None:
                    link.engine.request_stop()
        for link in list(self._links.values()):
            thread = link.thread
            if thread is None:
                continue
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
        self._drain_db_ops()
        for link in list(self._links.values()):
            if link.state in ("active", "queued") or link.running:
                try:
                    repo.update_state(link.id, "paused")
                except Exception:
                    pass
                link.state = "paused"
                self._set_view(link)
        self._pending.clear()

    # -- view snapshots ----------------------------------------------------

    def _set_view(self, link: _Link, *, size: int | None = None,
                  downloaded: int | None = None, path: str | None = None,
                  error: str | None = None) -> None:
        record = link.record
        final_path = path if path is not None else record.final_path
        view = DownloadView(
            id=link.id,
            name=Path(final_path).name,
            path=final_path,
            url=record.url,
            host=_host_of(record.url),
            size=record.size if size is None else size,
            downloaded=record.total_bytes if downloaded is None else downloaded,
            state=link.state,
            conns=link.conns,
            error=error if error is not None else record.error,
            not_before=link.not_before,
            expected_sha256=record.expected_sha256,
        )
        with self._lock:
            self._views[link.id] = view


def _host_of(url: str) -> str:
    try:
        return split_url(url).host
    except ValueError:
        return ""


def _epoch_or_none(value: object) -> float | None:
    """Coerce a start-at input to a positive epoch float, or None for anything unusable."""
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _iso_from_epoch(epoch: float | None) -> str | None:
    """Store a start-at gate the way the database keeps it: UTC ISO text, or None."""
    if not epoch or epoch <= 0:
        return None
    return datetime.fromtimestamp(epoch, timezone.utc).isoformat(timespec="seconds")


def _epoch_from_iso(value: object) -> float:
    """Inverse of :func:`_iso_from_epoch`; absent, unparseable or past values become 0.0.

    A naive stamp is assumed UTC (that is all we write).  A negative or broken value must
    never hold a restored download forever: it degrades to "no gate", the pre-feature
    behaviour, and never raises on the controller thread.
    """
    if not value or not isinstance(value, str):
        return 0.0
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return 0.0
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return max(0.0, moment.timestamp())


def _describe(exc: BaseException) -> str:
    text = str(exc).strip()
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


__all__ = [
    "DownloadController",
    "DownloadView",
    "AddResult",
    "MAX_BATCH",
    "STATE_REMOVED",
]
