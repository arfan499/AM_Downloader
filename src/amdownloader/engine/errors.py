"""Typed engine errors.

The categories exist so retry/backoff can be decided by type instead of by matching
strings.  ``Retry-After`` on a 429/503 travels on :class:`RateLimited`.
"""

from __future__ import annotations


class DownloadError(Exception):
    """Base class for every engine-level failure."""


class EngineStuckError(DownloadError):
    """One or more network workers survived bounded shutdown joins."""


class TransientError(DownloadError):
    """A failure worth retrying: timeout, reset, incomplete body, 5xx."""


class PermanentError(DownloadError):
    """A failure that will not improve by retrying: 404, 410, bad protocol state."""


class AuthError(PermanentError):
    """401/403 (or missing credentials).  Retrying cannot fix credentials."""


class RangeIgnored(DownloadError):
    """The server answered 200 to a ranged request that carried no validator.

    The engine degrades to a single stream instead of writing at invalid offsets.
    """


class ResourceChanged(DownloadError):
    """A ranged request carrying ``If-Range`` was answered ``200``.

    The remote resource changed (or the server refuses conditional ranges).  The
    part file must be discarded and the download restarted from byte 0; continuing
    would mix two generations of the file.
    """


class ResponseMismatch(TransientError):
    """A 206 response did not match the requested range (offset, length or encoding)."""


class RateLimited(TransientError):
    """HTTP 429 (or 503) with an optional server-supplied ``Retry-After``."""

    def __init__(self, message: str, retry_after: float | None = None,
                 status: int = 429) -> None:
        super().__init__(message)
        self.retry_after = retry_after
        self.status = status
