"""Pure retry policy: classification, ``Retry-After`` parsing, jittered backoff.

Semantics
---------
``attempt`` is the number of consecutive failures already observed for the same byte
range, starting at 0.  A range is retried while ``attempt < MAX_ATTEMPTS``; i.e. at most
five attempts total including the original one.
"""

from __future__ import annotations

import datetime as _dt
import email.utils
import http.client
import random
import ssl

from amdownloader.engine.errors import (
    AuthError,
    PermanentError,
    RateLimited,
    TransientError,
)

MAX_ATTEMPTS = 5
BASE_DELAY = 0.5
MAX_DELAY = 30.0

# Safety valve against livelock.  A connection that dies mid-body after advancing the task
# is retried with a fresh budget (the bytes are real progress, not a stuck range).  A
# pathological server that advances the task by a single byte per connection would then
# never exhaust ``MAX_ATTEMPTS``, so cap the total reconnects for one task.  A slow link
# that keeps making progress needs only a handful of reconnects per stalled segment, so a
# few hundred is generous while still bounding a one-byte-per-connection drip.
MAX_TASK_RECONNECTS = 200

TRANSIENT = "transient"
PERMANENT = "permanent"
RATE_LIMITED = "rate_limited"

_TRANSIENT_STATUSES = frozenset({408, 425, 500, 502, 503, 504})
_PERMANENT_STATUSES = frozenset({400, 401, 403, 404, 405, 409, 410, 412, 416, 451})
_RATE_LIMIT_STATUSES = frozenset({429})


def classify_status(status: int) -> str:
    """Map an HTTP status to ``transient`` / ``permanent`` / ``rate_limited``."""
    if status in _RATE_LIMIT_STATUSES:
        return RATE_LIMITED
    if status in _TRANSIENT_STATUSES or status >= 500:
        return TRANSIENT
    if status in _PERMANENT_STATUSES or 400 <= status < 500:
        return PERMANENT
    return PERMANENT


def classify_exception(exc: BaseException) -> str:
    """Map an exception to the retry category."""
    if isinstance(exc, RateLimited):
        return RATE_LIMITED
    if isinstance(exc, AuthError):
        return PERMANENT
    if isinstance(exc, PermanentError):
        return PERMANENT
    if isinstance(exc, TransientError):
        return TRANSIENT
    if isinstance(exc, (TimeoutError, ConnectionError, OSError, ssl.SSLError,
                        http.client.HTTPException)):
        return TRANSIENT
    return PERMANENT


def parse_retry_after(value: str | None,
                      now: _dt.datetime | None = None) -> float | None:
    """Parse a ``Retry-After`` header as delay seconds.

    Accepts delay-seconds and HTTP-date.  Returns ``None`` for a missing or malformed
    value and never returns a negative delay.
    """
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    if text.isdigit():
        return float(text)
    try:
        parsed = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_dt.timezone.utc)
    reference = now or _dt.datetime.now(_dt.timezone.utc)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=_dt.timezone.utc)
    return max(0.0, (parsed - reference).total_seconds())


def backoff_delay(attempt: int, base: float = BASE_DELAY, cap: float = MAX_DELAY,
                  rng: random.Random | None = None) -> float:
    """Full-jitter exponential backoff: ``uniform(0, min(cap, base * 2**attempt))``."""
    if attempt < 0:
        raise ValueError("attempt must be >= 0")
    if base <= 0 or cap <= 0:
        raise ValueError("base and cap must be > 0")
    ceiling = min(cap, base * (2 ** attempt))
    generator = rng or random.Random()
    return generator.uniform(0.0, ceiling)


def compute_delay(attempt: int, retry_after: float | None = None,
                  base: float = BASE_DELAY, cap: float = MAX_DELAY,
                  rng: random.Random | None = None) -> float:
    """Delay before the next attempt: server ``Retry-After`` wins, else jittered backoff."""
    if retry_after is not None:
        return max(0.0, float(retry_after))
    return backoff_delay(attempt, base=base, cap=cap, rng=rng)


def can_retry(attempt: int, max_attempts: int = MAX_ATTEMPTS) -> bool:
    """True while another attempt is allowed.  ``attempt`` counts failures so far."""
    return attempt < max_attempts


__all__ = [
    "BASE_DELAY",
    "MAX_ATTEMPTS",
    "MAX_DELAY",
    "MAX_TASK_RECONNECTS",
    "PERMANENT",
    "RATE_LIMITED",
    "TRANSIENT",
    "backoff_delay",
    "can_retry",
    "classify_exception",
    "classify_status",
    "compute_delay",
    "parse_retry_after",
]
