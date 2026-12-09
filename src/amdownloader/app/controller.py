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
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from amdownloader.app.events import EventBus, Failed, Finished, LogLine, Progress, StateChanged
from amdownloader.app.settings import MAX_CONCURRENT, MAX_CONNS, MIN_CONCURRENT, MIN_CONNS, Settings
from amdownloader.app.settings import default_settings
from amdownloader.engine.download import (
    DownloadEngine,
    DownloadResult,
    EngineConfig,
    EngineProgress,
)
from amdownloader.engine.planner import DownloadPlan, probe
from amdownloader.engine.segmenter import SegmentTask
from amdownloader.fs.naming import filename_from_url, safe_target, sanitize_filename, unique_path
from amdownloader.store.db import Database
from amdownloader.store.repository import (
    DownloadRecord,
    DownloadRepository,
    SegmentRecord,
    download_id_for,
)
from amdownloader.util.paths import part_path, state_db_path
from amdownloader.util.urlutil import split_url

PROBE_TIMEOUT = 30.0
SHUTDOWN_TIMEOUT = 5.0
_LISTEN_INTERVAL = 0.05
_DB_BATCH = 200
#: UI-only pseudo state published by :meth:`DownloadController.remove`.
STATE_REMOVED = "removed"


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


class _ProgressSink:
    """Engine progress store that forwards checkpoints to the controller thread."""

    def __init__(self, ops: queue.SimpleQueue[tuple[Any, ...]], download_id: str) -> None:
        self._ops = ops
        self._download_id = download_id

    def save(self, tasks: Any, total_bytes: int) -> None:
        rows = [(int(task.idx), int(task.start), int(task.end), int(task.pos), bool(task.done))
                for task in tasks]
        self._ops.put(("progress", self._download_id, rows, int(total_bytes)))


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
        self._views: dict[str, DownloadView] = {}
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
            conns: int | None = None, referer: str | None = None) -> None:
        """Queue a new download.  Raises ``ValueError`` for an unusable URL."""
        cleaned = (url or "").strip()
        split_url(cleaned)  # pure validation; raises for non-http(s) or hostless URLs
        with self._lifecycle_lock:
            if self._closing or self._closed:
                raise RuntimeError("controller is closing")
            self._commands.put(("add", {
                "url": cleaned,
                "folder": folder or self._settings.default_folder,
                "filename": filename or None,
                "conns": conns,
                "referer": referer or None,
            }))

    def pause(self, download_id: str) -> None:
        self._commands.put(("pause", download_id))

    def resume(self, download_id: str) -> None:
        self._commands.put(("resume", download_id))

    def cancel(self, download_id: str) -> None:
        self._commands.put(("cancel", download_id))

    def remove(self, download_id: str) -> None:
        self._commands.put(("remove", download_id))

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
            elif kind == "remove":
                self._cmd_remove(item[1])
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
        folder = Path(folder_text).expanduser()
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self.bus.publish(LogLine(f"cannot use folder {folder}: {exc}"))
            return

        conns = payload.get("conns")
        if conns is None:
            conns = self._settings.max_conns
        conns = max(MIN_CONNS, min(MAX_CONNS, int(conns)))

        base_name = sanitize_filename(filename) if filename else filename_from_url(url)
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
            self.bus.publish(StateChanged(download_id, self._links[download_id].state))
            return

        if existing is None:
            record = DownloadRecord(
                id=download_id, url=url, final_path=os.fspath(target),
                part_path=os.fspath(part_path(target)), size=None, etag=None,
                last_modified=None, content_type=None, state="queued", conns=conns,
                referer=referer)
        else:
            record = existing
            record.url = url
            record.conns = conns
            record.referer = referer or record.referer
            record.state = "queued"
        self._repo.upsert_download(record)

        link = _Link(id=download_id, record=record, folder=os.fspath(folder),
                     filename=filename, conns=conns, stop=threading.Event(),
                     state="queued", resume=resumable)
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

    def _cmd_remove(self, download_id: str) -> None:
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
        link.state = "complete"
        link.record.size = result.size
        link.record.total_bytes = result.size
        self._repo.update_state(download_id, "complete")
        self._set_view(link, size=result.size, downloaded=result.size, path=result.path)
        self.bus.publish(Finished(download_id=download_id, path=result.path, size=result.size,
                                  sha256=result.sha256, elapsed=result.elapsed,
                                  fetched_bytes=result.fetched_bytes))
        self.bus.publish(StateChanged(download_id, "complete"))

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
        active = sum(1 for link in self._links.values() if link.running)
        while self._pending and active < self._max_concurrent:
            download_id = self._pending.pop(0)
            link = self._links.get(download_id)
            if link is None or link.running:
                continue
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
        thread = threading.Thread(target=self._runner_main, args=(link,),
                                  name=f"amdl-dl-{link.id[:8]}", daemon=True)
        link.thread = thread
        thread.start()

    # -- runner thread (never touches SQLite) ------------------------------

    def _runner_main(self, link: _Link) -> None:
        engine: DownloadEngine | None = None
        try:
            referer = link.record.referer
            headers = {"Referer": referer} if referer else None
            plan = probe(link.record.url, headers=headers, timeout=PROBE_TIMEOUT)
            dest = self._resume_destination(link, plan)
            if dest is None:
                folder = Path(link.folder)
                name = sanitize_filename(link.filename) if link.filename else plan.filename
                dest = safe_target(folder, name)
                if dest.exists():
                    dest = unique_path(dest)
            if link.stop.is_set():
                self._post("stopped", link.id)
                return
            self._post("prepared", link.id, plan, os.fspath(dest))
            config = EngineConfig(url=link.record.url, dest=dest, conns=link.conns,
                                  auto_tune=self._settings.auto_conns,
                                  headers=headers or {},
                                  part_path=part_path(dest),
                                  proxy=self._settings.proxy,
                                  proxy_password=getattr(self._settings, "proxy_password", ""))
            engine = DownloadEngine(
                config, plan=plan, resume_tasks=link.resume_tasks,
                expected_etag=link.record.etag if link.resume_tasks else None,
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
                                  elapsed=progress.elapsed))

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
                         state=record.state)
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
        )
        with self._lock:
            self._views[link.id] = view


def _host_of(url: str) -> str:
    try:
        return split_url(url).host
    except ValueError:
        return ""


def _describe(exc: BaseException) -> str:
    text = str(exc).strip()
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


__all__ = [
    "DownloadController",
    "DownloadView",
    "STATE_REMOVED",
]
