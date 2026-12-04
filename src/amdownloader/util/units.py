"""Human-readable byte, speed and duration formatting (pure functions)."""

from __future__ import annotations

_UNITS = ("B", "KiB", "MiB", "GiB", "TiB", "PiB")


def format_bytes(value: float | int | None) -> str:
    """Format a byte count as ``1.5 MiB``; ``None`` and negatives render as ``?``."""
    if value is None or value < 0:
        return "?"
    amount = float(value)
    for unit in _UNITS:
        if amount < 1024.0 or unit == _UNITS[-1]:
            if unit == "B":
                return f"{int(amount)} B"
            return f"{amount:.1f} {unit}"
        amount /= 1024.0
    return f"{amount:.1f} {_UNITS[-1]}"  # pragma: no cover - unreachable


def format_speed(bytes_per_second: float | None) -> str:
    """Format a throughput value as ``1.5 MiB/s``."""
    if bytes_per_second is None or bytes_per_second < 0:
        return "?"
    return f"{format_bytes(bytes_per_second)}/s"


def format_duration(seconds: float | None) -> str:
    """Format seconds as ``1h 02m`` / ``3m 05s`` / ``12s``; unknown renders as ``--``."""
    if seconds is None or seconds < 0:
        return "--"
    total = int(seconds)
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}h {minutes:02d}m"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def format_progress(done: int, total: int | None) -> str:
    """Return a compact progress string, e.g. ``45.2% 4.5 MiB / 10.0 MiB``."""
    if total is None:
        return format_bytes(done)
    if total == 0:
        return "100.0%"
    percent = min(100.0, done * 100.0 / total)
    return f"{percent:5.1f}% {format_bytes(done)} / {format_bytes(total)}"
