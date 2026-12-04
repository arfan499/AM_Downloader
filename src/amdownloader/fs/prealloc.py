"""Part-file preallocation and the free-space guard.

Uses ``truncate`` (aria2's ``trunc``), never Windows' ``SetFileValidData``: Microsoft's
own documentation calls that API unsuitable for general use and describes the
uninitialised-data exposure it creates.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path


class PreallocError(OSError):
    """The part file could not be created or sized."""


class InsufficientSpaceError(PreallocError):
    """There is not enough free space for the requested part file."""

    def __init__(self, path: str, needed: int, free: int) -> None:
        super().__init__(
            f"not enough free space for {path}: need {needed} bytes, {free} available")
        self.needed = needed
        self.free = free


def free_space(path: str | os.PathLike[str]) -> int:
    """Free bytes on the volume that holds *path* (path itself need not exist)."""
    probe = Path(path)
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    return shutil.disk_usage(probe).free


def require_space(path: str | os.PathLike[str], needed: int) -> None:
    """Raise :class:`InsufficientSpaceError` unless *needed* bytes are free."""
    if needed < 0:
        raise ValueError("needed must be >= 0")
    available = free_space(path)
    if available < needed:
        raise InsufficientSpaceError(os.fspath(path), needed, available)


def preallocate(path: str | os.PathLike[str], size: int) -> Path:
    """Create/truncate *path* to exactly *size* bytes."""
    if size < 0:
        raise ValueError("size must be >= 0")
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        with target.open("wb"):
            os.truncate(target, size)
    except OSError as exc:
        raise PreallocError(f"cannot preallocate {target}: {exc}") from exc
    return target


def ensure_preallocated(path: str | os.PathLike[str], size: int) -> Path:
    """Make sure *path* exists with at least *size* bytes; trim stale bytes above it.

    Returns the path.  A part file shorter than the expected size is extended; a longer
    one (left over from an aborted download of a different resource) is truncated.
    """
    if size < 0:
        raise ValueError("size must be >= 0")
    target = Path(path)
    if not target.exists():
        return preallocate(target, size)
    current = target.stat().st_size
    if current < size:
        try:
            with target.open("r+b") as handle:
                handle.truncate(size)
        except OSError as exc:
            raise PreallocError(f"cannot extend {target}: {exc}") from exc
    elif current > size:
        try:
            with target.open("r+b") as handle:
                handle.truncate(size)
        except OSError as exc:
            raise PreallocError(f"cannot trim {target}: {exc}") from exc
    return target


__all__ = [
    "InsufficientSpaceError",
    "PreallocError",
    "ensure_preallocated",
    "free_space",
    "preallocate",
    "require_space",
]
