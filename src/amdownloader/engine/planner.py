"""Probe a URL and turn its headers into a :class:`DownloadPlan`.

Strategy (plan A7): ``HEAD`` first.  If the method is rejected or the length is missing,
retry with ``GET`` + ``Range: bytes=0-0``.  A ``206`` proves range support even when the
server omitted ``Accept-Ranges``; a ``200`` proves the server ignores ranges and the
engine must use a single stream.  Probe bodies are never downloaded.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Mapping
from dataclasses import dataclass, replace

from amdownloader.engine import playlist
from amdownloader.engine.errors import AuthError, PermanentError, RateLimited, TransientError
from amdownloader.engine.httpc import (
    DEFAULT_TIMEOUT,
    HttpConnection,
    Response,
    strip_sensitive_headers,
)
from amdownloader.engine.retry import compute_delay, parse_retry_after
from amdownloader.fs.naming import (
    filename_from_content_disposition,
    sanitize_filename,
)
from amdownloader.util.urlutil import split_url, url_filename

_CONTENT_RANGE_RE = re.compile(r"bytes\s+(?:(\d+)-(\d+)|\*)/(\d+|\*)", re.IGNORECASE)
_HEAD_UNSUPPORTED = frozenset({405, 501})

DEFAULT_FILENAME = "download"
MAX_PROBE_ATTEMPTS = 4
PROBE_RETRY_CAP = 5.0


@dataclass(frozen=True, slots=True)
class DownloadPlan:
    """What the engine needs to know before writing bytes."""

    size: int | None
    ranges_ok: bool
    etag: str | None
    last_modified: str | None
    filename: str
    final_url: str
    content_type: str | None = None
    # False when a redirect left the original origin; callers must then drop the user's
    # ``Authorization``/``Cookie`` before talking to ``final_url``.
    credentials_allowed: bool = True
    #: Set when the URL is an HLS/DASH manifest instead of a single file.  The engine
    #: diverts to the playlist execution path; every byte-range field above then only
    #: describes the manifest document itself.  ``None`` keeps the classic path identical.
    stream: playlist.StreamPlan | None = None

    @property
    def validator(self) -> str | None:
        """The strong validator to send in ``If-Range`` (ETag wins over Last-Modified)."""
        return self.etag or self.last_modified


def _parse_content_range(value: str | None) -> tuple[int | None, int | None, int | None]:
    """Return ``(start, end, total)`` from a ``Content-Range`` header; ``None`` per field."""
    if not value:
        return (None, None, None)
    match = _CONTENT_RANGE_RE.search(value)
    if not match:
        return (None, None, None)
    start = int(match.group(1)) if match.group(1) is not None else None
    end = int(match.group(2)) if match.group(2) is not None else None
    total = int(match.group(3)) if match.group(3) != "*" else None
    return (start, end, total)


def _status_error(response: Response) -> Exception:
    retry_after = parse_retry_after(response.header("Retry-After"))
    if response.status in (401, 403):
        return AuthError(f"HTTP {response.status} {response.reason} for {response.url}")
    if response.status == 429:
        return RateLimited(
            f"HTTP 429 for {response.url}", retry_after=retry_after, status=429)
    if response.status >= 500:
        return TransientError(f"HTTP {response.status} {response.reason} for {response.url}")
    return PermanentError(f"HTTP {response.status} {response.reason} for {response.url}")


def _header(response: Response, name: str) -> str | None:
    return response.header(name)


def _accept_ranges(value: str | None) -> bool:
    return bool(value) and "bytes" in value.lower()


def _plan_from_headers(response: Response, final_url: str, size: int | None,
                       ranges_ok: bool) -> DownloadPlan:
    disposition = _header(response, "Content-Disposition")
    name = filename_from_content_disposition(disposition) if disposition else None
    if not name:
        name = url_filename(final_url)
    return DownloadPlan(
        size=size,
        ranges_ok=ranges_ok,
        etag=_header(response, "ETag"),
        last_modified=_header(response, "Last-Modified"),
        filename=sanitize_filename(name),
        final_url=final_url,
        content_type=_header(response, "Content-Type"),
    )


def _probe_head(connection: HttpConnection, url: str,
                headers: Mapping[str, str] | None,
                auth: tuple[str, str] | None) -> DownloadPlan | None:
    """``HEAD`` probe; ``None`` means "fall back to the ranged GET probe"."""
    try:
        response = connection.request("HEAD", url, headers=headers, auth=auth)
    except TransientError:
        return None
    try:
        if response.status in _HEAD_UNSUPPORTED:
            return None
        if response.status != 200:
            raise _status_error(response)
        length_header = response.header("Content-Length")
        try:
            size: int | None = int(length_header) if length_header is not None else None
        except ValueError:
            size = None
        if size is None:
            return None
        ranges_ok = _accept_ranges(response.header("Accept-Ranges"))
        plan = _plan_from_headers(response, response.url, size, ranges_ok)
        if ranges_ok:
            return plan
        # Advertises no ranges: the ranged GET probe decides whether it is telling the truth.
        return None
    finally:
        response.close()


def _probe_get(connection: HttpConnection, url: str,
               headers: Mapping[str, str] | None,
               auth: tuple[str, str] | None) -> DownloadPlan:
    request_headers = dict(headers or {})
    request_headers["Range"] = "bytes=0-0"
    response = connection.request("GET", url, headers=request_headers, auth=auth)
    try:
        if response.status == 206:
            start, end, total = _parse_content_range(response.header("Content-Range"))
            if total is None:
                length = response.header("Content-Length")
                total = int(length) if length and length.isdigit() else None
            return _plan_from_headers(response, response.url, total, True)
        if response.status == 200:
            length_header = response.header("Content-Length")
            try:
                size = int(length_header) if length_header is not None else None
            except ValueError:
                size = None
            return _plan_from_headers(response, response.url, size, False)
        if response.status == 416:
            _, _, total = _parse_content_range(response.header("Content-Range"))
            if total is None:
                # ``416`` with no usable ``Content-Range`` says nothing about the resource.
                # Guessing size 0 here would let the engine commit a zero-byte file and call
                # the download complete, so the answer must stay an error.
                raise _status_error(response)
            # ``bytes */0`` is a genuinely empty resource; ``bytes */N`` means the server
            # rejected the ``bytes=0-0`` probe on an N-byte resource, so the plan keeps the
            # real size and turns ranges off (single stream).
            return _plan_from_headers(response, response.url, total, False)
        raise _status_error(response)
    finally:
        response.close()


def _read_manifest(url: str, headers: Mapping[str, str] | None,
                   auth: tuple[str, str] | None, timeout: float,
                   proxy: str, proxy_password: str,
                   stop_event: threading.Event | None,
                   register_connection, unregister_connection) -> str:
    """GET one manifest document as text (bounded by ``playlist.MAX_MANIFEST_BYTES``)."""
    if stop_event is not None and stop_event.is_set():
        raise TransientError("download stopped")
    connection = HttpConnection(timeout=timeout, proxy=proxy,
                                proxy_password=proxy_password)
    registered = False
    try:
        if register_connection is not None:
            if not register_connection(connection):
                raise TransientError("download stopped")
            registered = True
        response = connection.request("GET", url, headers=headers, auth=auth)
        try:
            if response.status != 200:
                raise _status_error(response)
            chunks: list[bytes] = []
            total = 0
            while True:
                data = response.read(64 * 1024)
                if not data:
                    break
                total += len(data)
                if total > playlist.MAX_MANIFEST_BYTES:
                    raise PermanentError("The manifest file is too large to parse")
                chunks.append(data)
        finally:
            response.close()
    finally:
        try:
            connection.close()
        finally:
            if registered and unregister_connection is not None:
                unregister_connection(connection)
    return playlist._decode_manifest_bytes(b"".join(chunks), url)


def fetch_stream(kind: str, url: str, headers: Mapping[str, str] | None = None,
                 auth: tuple[str, str] | None = None, timeout: float = DEFAULT_TIMEOUT,
                 proxy: str = "", proxy_password: str = "",
                 stop_event: threading.Event | None = None,
                 register_connection=None, unregister_connection=None) -> playlist.StreamPlan:
    """Fetch and parse an HLS or DASH manifest into a :class:`playlist.StreamPlan`.

    Raises :class:`PermanentError` for the honest refusals (encrypted, live, muxing)
    and the usual typed errors for transport failures.
    """
    def read(target: str) -> str:
        return _read_manifest(target, headers, auth, timeout, proxy, proxy_password,
                              stop_event, register_connection, unregister_connection)

    text = read(url)
    if kind == playlist.HLS:
        return playlist.parse_hls(text, url, read)
    return playlist.parse_dash(text, url)


def probe(url: str, headers: Mapping[str, str] | None = None,
          auth: tuple[str, str] | None = None, timeout: float = DEFAULT_TIMEOUT,
          user_agent: str | None = None,
          environ: Mapping[str, str] | None = None,
          stop_event: threading.Event | None = None,
          proxy: str = "", proxy_password: str = "",
          register_connection=None, unregister_connection=None) -> DownloadPlan:
    """Probe *url* and return a :class:`DownloadPlan`.

    A ``HEAD`` supplies metadata, then a ``GET`` with ``Range: bytes=0-0`` *always*
    confirms range support.  Trusting ``Accept-Ranges`` alone lets a lying server send us
    a 200 mid-download, which is indistinguishable from a validator change.

    Raises :class:`AuthError`, :class:`PermanentError`, :class:`TransientError` or
    :class:`RateLimited` for non-success responses.
    """
    stop_event = stop_event or threading.Event()
    connection = HttpConnection(timeout=timeout, environ=environ,
                                proxy=proxy, proxy_password=proxy_password)
    registered = False
    try:
        if register_connection is not None:
            if not register_connection(connection):
                raise TransientError("download stopped")
            registered = True
        head_plan: DownloadPlan | None = None
        attempt = 0
        while True:
            if stop_event.is_set():
                raise TransientError("download stopped")
            attempt += 1
            try:
                head_plan = _probe_head(connection, url, headers, auth)
                break
            except RateLimited as exc:
                # A host that throttles the very first request must not fail the download:
                # honour Retry-After, back off, and try again a bounded number of times.
                if attempt >= MAX_PROBE_ATTEMPTS:
                    raise
                connection.close()
                delay = compute_delay(attempt - 1, exc.retry_after, cap=PROBE_RETRY_CAP)
                if delay > 0:
                    if stop_event.wait(delay):
                        raise TransientError("download stopped")
        attempt = 0
        while True:
            if stop_event.is_set():
                raise TransientError("download stopped")
            attempt += 1
            try:
                get_plan = _probe_get(connection, url, headers, auth)
                break
            except RateLimited as exc:
                if attempt >= MAX_PROBE_ATTEMPTS:
                    raise
                connection.close()
                delay = compute_delay(attempt - 1, exc.retry_after, cap=PROBE_RETRY_CAP)
                if delay > 0:
                    if stop_event.wait(delay):
                        raise TransientError("download stopped")
    finally:
        try:
            connection.close()
        finally:
            if registered and unregister_connection is not None:
                unregister_connection(connection)
    if head_plan is not None and get_plan.size is None:
        get_plan = DownloadPlan(
            size=head_plan.size,
            ranges_ok=get_plan.ranges_ok,
            etag=get_plan.etag or head_plan.etag,
            last_modified=get_plan.last_modified or head_plan.last_modified,
            filename=get_plan.filename,
            final_url=get_plan.final_url,
            content_type=get_plan.content_type or head_plan.content_type,
        )
    same_origin = split_url(url).origin == split_url(get_plan.final_url).origin
    plan = replace(get_plan, credentials_allowed=same_origin)
    kind = (playlist.kind_from_url(url)
            or playlist.kind_from_url(plan.final_url)
            or playlist.kind_from_content(plan.content_type))
    if kind is None:
        return plan
    # A redirect to another origin means the user's credentials belong to the host they
    # typed, not this one; the manifest must not leak them either.
    stream_headers = dict(headers or {})
    stream_auth = auth
    if not same_origin:
        stream_headers = strip_sensitive_headers(stream_headers)
        stream_auth = None
    stream = fetch_stream(kind, plan.final_url, headers=stream_headers, auth=stream_auth,
                          timeout=timeout, proxy=proxy, proxy_password=proxy_password,
                          stop_event=stop_event,
                          register_connection=register_connection,
                          unregister_connection=unregister_connection)
    return replace(plan, stream=stream, filename=stream.filename)


__all__ = ["DEFAULT_FILENAME", "DownloadPlan", "fetch_stream", "probe"]
