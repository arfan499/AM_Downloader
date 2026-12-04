"""One preallocated part file, written at absolute offsets by per-worker handles.

Why per-worker handles: a single shared buffered file object would serialise seeks and
writes and make ``seek``+``write`` racy across threads.  Each :class:`SegmentWriter`
opens its own handle, keeps a 256 KiB buffer and writes only its own contiguous region,
so no two threads ever share a file position and no lock is needed in the write path.

Durability order (plan M2): ``flush()`` the data, then the caller records ``pos`` in
SQLite.  A crash can therefore lose at most one flush interval, never claim bytes that
are not on disk.
"""

from __future__ import annotations

import os
from pathlib import Path
from types import TracebackType

from amdownloader.fs.prealloc import ensure_preallocated, preallocate
from amdownloader.util.paths import part_path

BUFFER_BYTES = 256 * 1024


class PartFileError(OSError):
    """The part file is in an invalid state (size mismatch, closed writer)."""


class SegmentWriter:
    """A positioned writer owned by exactly one worker thread."""

    def __init__(self, handle: "os.FileIO", start_offset: int = 0) -> None:
        self._handle = handle
        self._buffer = bytearray()
        self._buffer_offset = start_offset
        self._next_offset = start_offset
        self._closed = False

    @property
    def next_offset(self) -> int:
        """Offset of the next byte to write."""
        return self._next_offset

    def reposition(self, offset: int) -> None:
        """Start a new contiguous run at *offset* (used when a worker takes a new task)."""
        if self._closed:
            raise PartFileError("writer is closed")
        if offset < 0:
            raise ValueError("offset must be >= 0")
        self._flush_buffer()
        self._next_offset = offset
        self._buffer_offset = offset

    def write(self, offset: int, data: bytes) -> None:
        """Write *data* at absolute *offset*; offsets must be contiguous per writer."""
        if self._closed:
            raise PartFileError("writer is closed")
        if offset < 0:
            raise ValueError("offset must be >= 0")
        if offset != self._next_offset:
            # A gap means a bug in the caller (or a server that skipped bytes).  Flushing
            # and repositioning would create a hole that looks like valid data, so refuse.
            raise PartFileError(
                f"non-contiguous write: expected offset {self._next_offset}, got {offset}")
        if not data:
            return
        if not self._buffer:
            self._buffer_offset = offset
        self._buffer.extend(data)
        self._next_offset = offset + len(data)
        if len(self._buffer) >= BUFFER_BYTES:
            self._flush_buffer()

    def _flush_buffer(self) -> None:
        if not self._buffer:
            return
        self._handle.seek(self._buffer_offset)
        self._handle.write(bytes(self._buffer))
        self._handle.flush()
        self._buffer.clear()

    def flush(self, durable: bool = False) -> None:
        """Push buffered bytes to the OS; with *durable* also ``fsync``."""
        if self._closed:
            return
        self._flush_buffer()
        self._handle.flush()
        if durable:
            os.fsync(self._handle.fileno())

    def close(self, durable: bool = False) -> None:
        if self._closed:
            return
        try:
            self.flush(durable=durable)
        finally:
            self._handle.close()
            self._closed = True

    def __enter__(self) -> "SegmentWriter":
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                 tb: TracebackType | None) -> None:
        self.close()


class PartFile:
    """The single ``*.amdl-part`` file for one download.

    ``size=None`` means the length is unknown (chunked response): the file is created
    empty and writers append at explicit offsets; completion truncates it to the bytes
    actually received.
    """

    def __init__(self, path: str | os.PathLike[str], size: int | None,
                 flush_interval: float = 1.0) -> None:
        self.path = Path(path)
        self.size = size
        self.flush_interval = flush_interval
        self._writers: list[SegmentWriter] = []
        self._closed = False
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if size is None:
            with self.path.open("wb"):
                pass
        else:
            ensure_preallocated(self.path, size)

    def writer(self, start_offset: int = 0) -> SegmentWriter:
        """Open a new positioned writer.  Each call is a new OS file handle."""
        if self._closed:
            raise PartFileError("part file is closed")
        handle = self.path.open("r+b", buffering=0)
        writer = SegmentWriter(handle, start_offset=start_offset)
        self._writers.append(writer)
        return writer

    def flush(self, durable: bool = False) -> None:
        for writer in self._writers:
            writer.flush(durable=durable)

    def fsync(self) -> None:
        """Flush the part file's data to disk without touching a worker's handle.

        Opening a separate descriptor avoids racing a worker's buffered file position;
        FlushFileBuffers/fsync applies to the file, so every worker's written bytes are
        covered.
        """
        if not self.path.exists():
            raise PartFileError(f"part file disappeared: {self.path}")
        descriptor = os.open(self.path, os.O_RDWR)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def close(self) -> None:
        """Flush and close every writer (idempotent)."""
        if self._closed:
            return
        self._closed = True
        for writer in self._writers:
            writer.close()
        self._writers.clear()

    def commit(self, final_path: str | os.PathLike[str], expected_size: int | None = None) -> Path:
        """Flush, size-check and atomically move the part file to *final_path*."""
        self.close()
        if expected_size is not None:
            actual = self.path.stat().st_size
            if actual != expected_size:
                raise PartFileError(
                    f"part file is {actual} bytes, expected {expected_size}")
        elif self.size is not None:
            actual = self.path.stat().st_size
            if actual != self.size:
                raise PartFileError(f"part file is {actual} bytes, expected {self.size}")
        final = Path(final_path)
        final.parent.mkdir(parents=True, exist_ok=True)
        # ``os.fsync`` on Windows needs a descriptor opened for writing; a read-only
        # handle raises EBADF.  Use an explicit O_RDWR descriptor and always close it.
        descriptor = os.open(self.path, os.O_RDWR)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        os.replace(self.path, final)
        return final

    def __enter__(self) -> "PartFile":
        return self

    def __exit__(self, exc_type: type[BaseException] | None, exc: BaseException | None,
                 tb: TracebackType | None) -> None:
        self.close()


def part_file_for(final_path: str | os.PathLike[str], size: int | None,
                  flush_interval: float = 1.0) -> PartFile:
    """Create/open the conventional part file next to *final_path*."""
    return PartFile(part_path(final_path), size, flush_interval=flush_interval)


__all__ = [
    "BUFFER_BYTES",
    "PartFile",
    "PartFileError",
    "SegmentWriter",
    "part_file_for",
    "preallocate",
]
