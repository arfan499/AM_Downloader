"""Command-line downloader: the M1/M2 diagnostic front end.

    python -m amdownloader.cli URL -o out.bin --conns 4

Prints live progress on one line and, on success, the SHA-256 of the finished file.
``--resume`` continues a paused/crashed download recorded in the state database.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Sequence
from pathlib import Path

from amdownloader import __version__
from amdownloader.engine.download import (
    DownloadEngine,
    DownloadResult,
    EngineConfig,
    EngineProgress,
)
from amdownloader.engine.errors import DownloadError
from amdownloader.engine.planner import probe
from amdownloader.engine.segmenter import SegmentTask
from amdownloader.store.db import Database
from amdownloader.store.repository import (
    DownloadRecord,
    DownloadRepository,
    SegmentRecord,
    download_id_for,
)
from amdownloader.util.paths import resolve_output, state_db_path
from amdownloader.util.units import format_bytes, format_duration, format_progress, format_speed


class RepositoryProgressStore:
    """Engine progress store backed by the SQLite repository (engine thread only)."""

    def __init__(self, repository: DownloadRepository, download_id: str) -> None:
        self.repository = repository
        self.download_id = download_id

    def save(self, tasks: Sequence[SegmentTask], total_bytes: int) -> None:
        records = [SegmentRecord(idx=task.idx, start=task.start, end=task.end,
                                 pos=int(task.pos), done=bool(task.done))
                   for task in tasks]
        self.repository.save_progress(self.download_id, records, total_bytes)


def _parse_size(text: str) -> int:
    suffixes = {"k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}
    value = text.strip().lower()
    if value and value[-1] in suffixes:
        return int(float(value[:-1]) * suffixes[value[-1]])
    return int(float(value))


def _parse_headers(values: Sequence[str]) -> dict[str, str]:
    headers: dict[str, str] = {}
    for value in values:
        key, sep, header_value = value.partition(":")
        if not sep or not key.strip():
            raise SystemExit(f"bad --header {value!r}; expected 'Name: value'")
        headers[key.strip()] = header_value.strip()
    return headers


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="amdownloader.cli", description="AM Downloader command-line engine")
    parser.add_argument("url", help="http(s) URL to download")
    parser.add_argument("-o", "--output", default=".",
                        help="destination file, or a directory (default: .)")
    parser.add_argument("--conns", type=int, default=8,
                        help="maximum parallel connections (1-999, default 8)")
    parser.add_argument("--no-auto", action="store_true",
                        help="use exactly --conns instead of tuning from measured throughput")
    parser.add_argument("--resume", action="store_true",
                        help="resume the recorded download for this URL+destination")
    parser.add_argument("--restart", action="store_true",
                        help="ignore recorded progress and start from zero")
    parser.add_argument("--db", default=None, help="state database path")
    parser.add_argument("--header", action="append", default=[],
                        metavar="NAME:VALUE", help="extra request header (repeatable)")
    parser.add_argument("--auth", default=None, metavar="USER:PASS",
                        help="HTTP Basic credentials")
    parser.add_argument("--rate-limit", default=None, metavar="BYTES/S",
                        help="global rate limit, e.g. 2M")
    parser.add_argument("--timeout", type=float, default=30.0,
                        help="socket timeout in seconds (default 30)")
    parser.add_argument("--min-segment-mb", type=float, default=2.0,
                        help="minimum segment size in MiB (default 2)")
    parser.add_argument("--quiet", action="store_true", help="only print the final line")
    parser.add_argument("--json", action="store_true",
                        help="print one JSON object on stdout (machine/agent use); "
                             "progress goes to stderr and is suppressed unless --json-progress")
    parser.add_argument("--json-progress", action="store_true",
                        help="with --json, also emit one JSON progress object per second on stderr")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def _print_progress(progress: EngineProgress, quiet: bool, last: list[float]) -> None:
    if quiet:
        return
    now = time.monotonic()
    if now - last[0] < 0.2:
        return
    last[0] = now
    speed = progress.speed
    total = progress.total
    downloaded = progress.downloaded
    eta = None
    if total is not None and speed > 1024:
        eta = max(0.0, (total - downloaded) / speed)
    sys.stdout.write(
        "\r" + format_progress(downloaded, total)
        + f"  {format_speed(speed)}  ETA {format_duration(eta)}"
        + f"  {progress.active_workers} conns"
        + " " * 8)
    sys.stdout.flush()


def _load_resume_tasks(repository: DownloadRepository,
                       download_id: str) -> list[SegmentTask]:
    records = repository.reconcile_segments(download_id)
    return [SegmentTask(idx=rec.idx, start=rec.start, end=rec.end, pos=rec.pos,
                        done=rec.done) for rec in records]


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if not 1 <= args.conns <= 999:
        print("--conns must be between 1 and 999", file=sys.stderr)
        return 2
    try:
        headers = _parse_headers(args.header)
    except SystemExit as exc:
        print(str(exc), file=sys.stderr)
        return 2
    auth = None
    if args.auth:
        user, _, password = args.auth.partition(":")
        auth = (user, password)
    rate_limit = _parse_size(args.rate_limit) if args.rate_limit else None

    db = Database(args.db or os.fspath(state_db_path()))
    repository = DownloadRepository(db)
    try:
        repository.recover()

        plan = None
        try:
            plan = probe(args.url, headers=headers, auth=auth, timeout=args.timeout)
        except (DownloadError, OSError) as exc:
            # Failures before the engine exists must still answer in the format the caller
            # asked for: an agent parsing stdout cannot use a traceback on stderr.
            if args.json:
                print(json.dumps({"ok": False, "stage": "probe", "error": str(exc),
                                  "url": args.url, "exit_code": 1}))
            else:
                print(f"error: {exc}", file=sys.stderr)
            return 1
        dest = resolve_output(args.output, plan.filename)
        download_id = download_id_for(args.url, dest)
        existing = repository.get_download(download_id)
        if existing is None and args.resume:
            existing = repository.find_download(args.url, dest)

        resume_tasks: list[SegmentTask] | None = None
        existing_validator: str | None = None
        expected_size = None
        part_path = Path(str(dest) + ".amdl-part")
        if existing is not None and args.resume and not args.restart:
            resume_tasks = _load_resume_tasks(repository, existing.id)
            if resume_tasks:
                part_ok = (part_path.exists()
                           and plan.size is not None
                           and part_path.stat().st_size == plan.size)
                if not part_ok:
                    print("part file missing or wrong size; restarting from byte 0",
                          file=sys.stderr)
                    resume_tasks = None
            existing_validator = existing.etag or existing.last_modified
            expected_size = existing.size
            download_id = existing.id
            if resume_tasks and (existing_validator is None
                                 or existing_validator != plan.validator):
                print("resource changed (no matching validator); restarting from byte 0",
                      file=sys.stderr)
                resume_tasks = None

        if resume_tasks is None:
            try:
                part_path.unlink()
            except FileNotFoundError:
                pass

        record = DownloadRecord(
            id=download_id, url=args.url, final_path=os.fspath(dest),
            part_path=os.fspath(dest) + ".amdl-part", size=plan.size,
            etag=plan.etag, last_modified=plan.last_modified,
            content_type=plan.content_type, state="active", conns=args.conns)
        repository.upsert_download(record)
        if resume_tasks is None:
            repository.save_segments(download_id, [])

        store = RepositoryProgressStore(repository, download_id)
        config = EngineConfig(
            url=args.url, dest=dest, conns=args.conns, headers=headers, auth=auth,
            auto_tune=not args.no_auto,
            rate_limit=rate_limit, timeout=args.timeout,
            min_segment_bytes=int(args.min_segment_mb * 1024 * 1024))
        engine = DownloadEngine(
            config, plan=plan, resume_tasks=resume_tasks,
            expected_validator=existing_validator if resume_tasks is not None else None,
            expected_size=expected_size if resume_tasks is not None else None,
            progress_store=store)

        last = [0.0]

        def callback(progress: EngineProgress) -> None:
            if args.json:
                if not args.json_progress:
                    return
                now = time.monotonic()
                if now - last[0] < 1.0:
                    return
                last[0] = now
                print(json.dumps({
                    "event": "progress",
                    "downloaded": progress.downloaded,
                    "total": progress.total,
                    "speed": round(progress.speed, 1),
                    "connections": progress.active_workers,
                }), file=sys.stderr, flush=True)
                return
            _print_progress(progress, args.quiet, last)

        engine.progress_callback = callback
        try:
            result: DownloadResult = engine.run()
        except KeyboardInterrupt:
            engine.request_stop()
            repository.update_state(download_id, "paused")
            if not args.quiet:
                sys.stdout.write("\n")
            print("paused", file=sys.stderr)
            return 130
        except (DownloadError, OSError) as exc:
            repository.update_state(download_id, "failed", str(exc))
            if not args.quiet and not args.json:
                sys.stdout.write("\n")
            if args.json:
                print(json.dumps({"ok": False, "error": str(exc), "url": args.url,
                                  "exit_code": 1}))
            else:
                print(f"error: {exc}", file=sys.stderr)
            return 1

        if not result.complete:
            repository.update_state(download_id, "paused")
            if not args.quiet and not args.json:
                sys.stdout.write("\n")
            if args.json:
                print(json.dumps({"ok": False, "paused": True, "url": args.url,
                                  "fetched_bytes": result.fetched_bytes,
                                  "path": str(result.path), "exit_code": 130}))
            else:
                print(f"paused after {format_bytes(result.fetched_bytes)}", file=sys.stderr)
            return 130

        repository.update_state(download_id, "complete")
        if not args.json and not args.quiet:
            sys.stdout.write("\n")
        if args.json:
            print(json.dumps({
                "ok": True,
                "url": args.url,
                "path": str(result.path),
                "bytes": result.size,
                "sha256": result.sha256,
                "elapsed": round(result.elapsed, 3),
                "fetched_bytes": result.fetched_bytes,
                "max_connections": config.conns,
                "auto_tune": config.auto_tune,
                "restarts": result.restarts,
                "exit_code": 0,
            }))
            return 0
        print(f"SHA-256: {result.sha256}")
        print(f"Path: {result.path}")
        print(f"Bytes: {result.size}")
        if not args.quiet:
            print(f"Elapsed: {result.elapsed:.2f}s  fetched: "
                  f"{format_bytes(result.fetched_bytes)}  "
                  f"connections: {config.conns}  restarts: {result.restarts}")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
