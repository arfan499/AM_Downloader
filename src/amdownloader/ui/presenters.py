"""PURE view-model formatting for the GUI (no tkinter import, unit-tested).

Every function takes plain numbers/strings and returns a display string.  Keeping the
formatting here means the widgets stay dumb and the edge cases (zero, missing size,
unknown ETA) are testable without a display.
"""

from __future__ import annotations

import time
import urllib.parse
from pathlib import Path

from amdownloader.ui.strings import STATE_LABELS, TEXT

_UNITS = ("B", "KB", "MB", "GB", "TB", "PB")
UNKNOWN_SIZE = "?"
UNKNOWN_ETA = "--"
UNKNOWN_PERCENT = "--"


def format_size(value: float | int | None) -> str:
    """Render a byte count as ``12.3 MB``; ``None``/negative render as ``?``."""
    if value is None or value < 0:
        return UNKNOWN_SIZE
    amount = float(value)
    for unit in _UNITS:
        if amount < 1024.0 or unit == _UNITS[-1]:
            if unit == "B":
                return f"{int(amount)} B"
            return f"{amount:.1f} {unit}"
        amount /= 1024.0
    return f"{amount:.1f} {_UNITS[-1]}"  # pragma: no cover - unreachable


def format_speed(bytes_per_second: float | None) -> str:
    """Render throughput as ``1.5 MB/s``."""
    if bytes_per_second is None or bytes_per_second < 0:
        return UNKNOWN_SIZE
    return f"{format_size(bytes_per_second)}/s"


def format_eta(seconds: float | None) -> str:
    """Render seconds remaining as ``2m 14s`` / ``1h 01m`` / ``12s``."""
    if seconds is None or seconds < 0:
        return UNKNOWN_ETA
    total = int(seconds)
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def eta_seconds(downloaded: int, total: int | None, speed: float | None) -> float | None:
    """Seconds remaining, or ``None`` when it cannot be known yet."""
    if total is None or speed is None or speed <= 0:
        return None
    remaining = total - downloaded
    if remaining <= 0:
        return 0.0
    return remaining / speed


def percent_value(downloaded: int, total: int | None) -> float:
    """Progress in 0..100; 0 when the total length is unknown."""
    if total is None or total <= 0:
        return 0.0
    return max(0.0, min(100.0, downloaded * 100.0 / total))


def percent_text(downloaded: int, total: int | None) -> str:
    """Render the progress column, e.g. ``45.2%``, or ``--`` for unknown length."""
    if total is None or total <= 0:
        if total == 0:
            return "100.0%"
        return UNKNOWN_PERCENT
    return f"{percent_value(downloaded, total):.1f}%"


def size_pair(downloaded: int, total: int | None) -> str:
    """Render ``4.5 MB / 10.0 MB`` (or just the downloaded bytes when unknown)."""
    if total is None or total < 0:
        return format_size(downloaded)
    return f"{format_size(downloaded)} / {format_size(total)}"


def state_label(state: str) -> str:
    """Human label for a lifecycle state; unknown states are title-cased."""
    label = STATE_LABELS.get(state)
    if label is not None:
        return label
    return state.replace("_", " ").strip().title() or "Unknown"


def host_label(url: str) -> str:
    """Host (with port when non-default) for the host column."""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return UNKNOWN_SIZE
    if not parts.hostname:
        return UNKNOWN_SIZE
    if parts.port is not None:
        return f"{parts.hostname}:{parts.port}"
    return parts.hostname


def name_label(path: str, fallback: str = "") -> str:
    """File name for the name column, with a fallback for an empty path."""
    try:
        name = Path(path).name
    except (TypeError, ValueError):
        return fallback
    return name or fallback


def status_text(total_speed: float, active: int, total: int,
                connections: int = 0) -> str:
    """Status bar line: aggregate speed, active connections, download counts."""
    return (f"{format_speed(total_speed)}  |  {connections} conns"
            f"  |  {active} active  |  {total} total")


def connections_text(active: int, configured: int) -> str:
    """``4/8`` style cell: connections working right now out of the configured count."""
    active = max(0, int(active))
    configured = max(0, int(configured))
    return f"{active}/{configured}"


def segments_text(segments_done: int | None, segments_total: int | None) -> str | None:
    """``12/48 segments`` for a stream download; None when the counts are absent or nonsense."""
    if segments_done is None or segments_total is None:
        return None
    try:
        done = max(0, int(segments_done))
        total = int(segments_total)
    except (TypeError, ValueError):
        return None
    if total <= 0:
        return None
    return TEXT["segments_progress"].format(done=done, total=total)


def digest_text(value: str | None, keep: int = 12) -> str:
    """Short, human-readable form of a hex digest for the details pane; "" when absent.

    A 64-character wall of hex is unreadable in a two-column pane; the first ``keep``
    characters identify a digest well enough to eyeball (and to compare against the
    verification log line).  The full value reaches the user through Copy SHA-256.
    """
    if not value:
        return ""
    return value[:keep] + "…"


def queued_start_label(not_before: float | None, now: float | None = None) -> str | None:
    """Row text for a queued download with a future start time, or None when not scheduled.

    Times later than today show the date too, so "starts 08:00" can never be read as today.
    """
    if not not_before or not_before <= 0:
        return None
    moment = time.time() if now is None else now
    if not_before <= moment:
        return None
    formatted = time.strftime("%H:%M" if time.localtime(not_before)[:3] ==
                              time.localtime(moment)[:3] else "%Y-%m-%d %H:%M",
                              time.localtime(not_before))
    return TEXT["queued_starts_at"].format(time=formatted)


__all__ = [
    "STATE_LABELS",
    "UNKNOWN_ETA",
    "UNKNOWN_PERCENT",
    "UNKNOWN_SIZE",
    "connections_text",
    "digest_text",
    "eta_seconds",
    "format_eta",
    "format_size",
    "format_speed",
    "host_label",
    "name_label",
    "percent_text",
    "percent_value",
    "queued_start_label",
    "segments_text",
    "size_pair",
    "state_label",
    "status_text",
]
