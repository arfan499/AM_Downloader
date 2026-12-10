"""Checksum helpers for verifying a finished download.

Standard library only (``hashlib``); no third-party dependency.

Threading and cost note
------------------------
These are called on the controller thread *after* a download has completed, not from the
segmented download workers and not from a per-chunk hot loop.  Hashing a whole file is
CPU-bound and synchronous: ``sha256_file`` reads the file straight through.  A later
UI/controller pass must invoke it once, after the final file is closed, off any UI render
path (or via a worker), so a multi-gigabyte file does not stall the interface.  Do not call
it inside a tight loop over bytes.

The module never prints and never swallows :class:`OSError`: a file that cannot be read
(missing, locked, permission denied) raises the original ``OSError`` to the caller so the
controller can decide how to surface it.
"""

from __future__ import annotations

import hashlib
import os
import re

# Default 1 MiB read window: large enough for throughput, small enough to bound memory.
DEFAULT_CHUNK_SIZE = 1024 * 1024

# An optional ``sha256``-style algorithm tag before the digest, e.g. ``SHA256:``/``sha256=``,
# with optional surrounding whitespace.  Matched only at the very start of the value.
_PREFIX_RE = re.compile(r"^sha256\s*[:=]\s*", re.IGNORECASE)

_HEX = frozenset("0123456789abcdef")
_DIGEST_LEN = 64


def sha256_file(path: str | os.PathLike[str], *, chunk_size: int = DEFAULT_CHUNK_SIZE) -> str:
    """Return the lowercase hex SHA-256 of *path*, streamed chunk by chunk.

    The file is never loaded into memory in full.  ``OSError`` (including
    ``FileNotFoundError``) from opening or reading propagates upward unchanged.

    Raises ``ValueError`` if *chunk_size* is not positive.
    """
    if chunk_size <= 0:
        raise ValueError("chunk_size must be a positive number of bytes")
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def normalise_digest(value: str) -> str:
    """Reduce a user-supplied checksum to a bare lowercase 64-character hex digest.

    Accepts the shapes a human or a tool produces:
      * a bare digest, upper or lower case;
      * an optional leading algorithm tag, ``sha256:`` or ``sha256=`` (case-insensitive,
        any whitespace around the separator);
      * a ``sha256sum`` output line, i.e. the digest followed by whitespace and a name
        (the text-mode double space or the binary-mode ``* name`` form).

    Surrounding whitespace is stripped before and after.  A value that is not exactly 64
    hexadecimal characters once the tag and trailing name are removed raises ``ValueError``
    so a malformed expectation never silently matches or silently passes.
    """
    if not isinstance(value, str):
        raise ValueError("expected checksum must be a string")
    text = value.strip()
    if not text:
        raise ValueError("expected checksum is empty")
    text = _PREFIX_RE.sub("", text, count=1).strip()
    # Take the first whitespace-delimited token: that is the digest, dropping any
    # ``  filename`` / `` * filename`` suffix produced by sha256sum-style output.
    parts = text.split()
    if not parts:
        raise ValueError("expected checksum contains no digest")
    candidate = parts[0].lower()
    if len(candidate) != _DIGEST_LEN or any(ch not in _HEX for ch in candidate):
        raise ValueError(
            f"expected checksum is not a 64-character sha256 hex digest: {value!r}"
        )
    return candidate


def verify_file(path: str | os.PathLike[str], expected: str) -> tuple[bool, str]:
    """Hash *path* and compare it to *expected*.

    Returns ``(matches, actual_hex)``.  *expected* is run through :func:`normalise_digest`
    first, so a malformed expectation raises ``ValueError`` *before* the file is touched; a
    file that cannot be read raises the original ``OSError`` from :func:`sha256_file`.
    """
    want = normalise_digest(expected)
    actual = sha256_file(path)
    return (actual == want, actual)


__all__ = ["DEFAULT_CHUNK_SIZE", "sha256_file", "normalise_digest", "verify_file"]
