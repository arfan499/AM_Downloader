"""URL helpers: parsing, origin keys, filename suggestion, redirect resolution."""

from __future__ import annotations

import posixpath
import urllib.parse
from dataclasses import dataclass

SUPPORTED_SCHEMES = ("http", "https")
_DEFAULT_PORTS = {"http": 80, "https": 443}


@dataclass(frozen=True, slots=True)
class UrlParts:
    """A parsed absolute HTTP(S) URL."""

    scheme: str
    host: str
    port: int
    path: str
    query: str = ""

    @property
    def origin(self) -> tuple[str, str, int]:
        return (self.scheme, self.host.lower(), self.port)

    @property
    def request_target(self) -> str:
        """Origin-form request target: path plus query."""
        return self.path + (f"?{self.query}" if self.query else "")

    def absolute(self) -> str:
        netloc = self.host if _is_default_port(self.scheme, self.port) else f"{self.host}:{self.port}"
        return f"{self.scheme}://{netloc}{self.request_target}"


def _is_default_port(scheme: str, port: int) -> bool:
    return _DEFAULT_PORTS.get(scheme) == port


def split_url(url: str) -> UrlParts:
    """Parse *url* and reject non-HTTP(S) schemes or missing hosts.

    Raises ``ValueError`` for anything this downloader cannot fetch.
    """
    parsed = urllib.parse.urlsplit(url)
    scheme = parsed.scheme.lower()
    if scheme not in SUPPORTED_SCHEMES:
        raise ValueError(f"unsupported URL scheme {parsed.scheme!r}; only http and https")
    host = parsed.hostname
    if not host:
        raise ValueError(f"URL has no host: {url!r}")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError(f"invalid port in URL {url!r}") from exc
    if port is None:
        port = _DEFAULT_PORTS[scheme]
    path = parsed.path or "/"
    return UrlParts(scheme=scheme, host=host, port=port, path=path, query=parsed.query)


def host_key(url: str) -> tuple[str, str, int]:
    """Return ``(scheme, host, port)`` used for per-host connection budgets."""
    parts = split_url(url)
    return (parts.scheme, parts.host.lower(), parts.port)


def resolve_redirect(base_url: str, location: str) -> str:
    """Resolve a ``Location`` header against the URL that produced it.

    Scheme is restricted to http/https.
    """
    resolved = urllib.parse.urljoin(base_url, location)
    parts = split_url(resolved)  # validates scheme/host
    return parts.absolute()


def url_filename(url: str) -> str:
    """Best-effort filename from the URL path (percent-decoded); never empty."""
    parts = urllib.parse.urlsplit(url)
    name = posixpath.basename(urllib.parse.unquote(parts.path))
    return name or "download"


def strip_credentials(url: str) -> str:
    """Return *url* without user-info, for logs and database rows."""
    parsed = urllib.parse.urlsplit(url)
    if "@" not in parsed.netloc:
        return url
    host = parsed.netloc.rsplit("@", 1)[1]
    return urllib.parse.urlunsplit((parsed.scheme, host, parsed.path, parsed.query, parsed.fragment))


def is_http_url(text: str) -> bool:
    """True when *text* is a fetchable http(s) URL with a host.

    Used by the clipboard watcher, which sees arbitrary text and must not open a dialog
    for every copied word.
    """
    candidate = (text or "").strip()
    if not candidate or any(ch.isspace() for ch in candidate):
        return False
    try:
        parts = split_url(candidate)
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and bool(parts.host)
