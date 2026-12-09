"""Local API for browser integration.

A browser extension cannot start a desktop app, but it can POST to it. This exposes a tiny
HTTP server bound to 127.0.0.1 only, guarded by a token the user copies into the extension
once. Nothing listens on a public interface and nothing is accepted without the token.

Endpoints
    GET  /ping                     -> {"app", "version"} (no token; identity only)
    POST /add   {"url", "filename", "folder"}
                                   -> {"ok": true, "id": null}; requires X-AMDL-Token
"""

from __future__ import annotations

import json
import secrets
import socket
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from amdownloader import APP_NAME, __version__

DEFAULT_PORT = 47823
TOKEN_HEADER = "X-AMDL-Token"
MAX_BODY_BYTES = 64 * 1024


def new_token() -> str:
    """A token long enough that guessing it is not worth anyone's time."""
    return secrets.token_urlsafe(32)


def _extract(payload: dict[str, Any]) -> tuple[str, str | None, str | None, str | None]:
    url = str(payload.get("url") or "").strip()
    if not url:
        raise ValueError("url is required")
    filename = payload.get("filename")
    folder = payload.get("folder")
    referer = payload.get("referer")
    return (url,
            str(filename).strip() if filename else None,
            str(folder).strip() if folder else None,
            str(referer).strip() if referer else None)


class LocalApi:
    """Threaded HTTP server for one purpose: accept "download this" from the browser."""

    def __init__(self, token: str,
                 on_add: Callable[[str, str | None, str | None, str | None], None],
                 port: int = DEFAULT_PORT, host: str = "127.0.0.1") -> None:
        self.token = token
        self._on_add = on_add
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = port
        self.host = host
        self.last_error: str | None = None

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> bool:
        """Bind and serve. Returns False when the port is taken or blocked."""
        if self._server is not None:
            return True
        api = self

        class Handler(BaseHTTPRequestHandler):
            server_version = f"AMDownloader/{__version__}"

            def log_message(self, *args: Any) -> None:  # noqa: D401 - silence stderr spam
                pass

            def _json(self, status: int, payload: dict[str, Any]) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                if self.close_connection:
                    self.send_header("Connection", "close")
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                # Any extension origin may preflight; the token is the actual gate.
                self.send_header("Access-Control-Allow-Origin", "*")
                self.send_header("Access-Control-Allow-Headers",
                                 f"Content-Type, {TOKEN_HEADER}")
                self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                self.end_headers()
                self.wfile.write(body)

            def do_OPTIONS(self) -> None:  # noqa: N802 - http.server API
                self._json(204, {})

            def do_GET(self) -> None:  # noqa: N802
                path = self.path.split("?")[0]
                if path == "/ping":
                    self._json(200, {"app": APP_NAME, "version": __version__})
                    return
                if path == "/pair":
                    # Validation without side effects: the options page uses this instead of
                    # posting a real download just to see whether the token works.
                    if self.headers.get(TOKEN_HEADER, "") != api.token:
                        self._json(401, {"ok": False, "error": "bad or missing token"})
                        return
                    self._json(200, {"ok": True, "app": APP_NAME, "version": __version__})
                    return
                self._json(404, {"ok": False, "error": "unknown endpoint"})

            def do_POST(self) -> None:  # noqa: N802
                lengths = self.headers.get_all("Content-Length", [])
                transfer_encodings = self.headers.get_all("Transfer-Encoding", [])
                if (transfer_encodings or len(lengths) > 1
                        or (lengths and ("," in lengths[0]
                                         or not lengths[0].isascii()
                                         or not lengths[0].isdecimal()))):
                    self.close_connection = True
                    return
                raw_length = lengths[0] if lengths else None
                digits = raw_length.lstrip("0") if raw_length is not None else ""
                if len(digits) > len(str(MAX_BODY_BYTES)) or (
                        len(digits) == len(str(MAX_BODY_BYTES))
                        and digits > str(MAX_BODY_BYTES)):
                    length = MAX_BODY_BYTES + 1
                else:
                    length = int(digits) if digits else 0
                is_add = self.path.split("?")[0] == "/add"
                if not is_add:
                    self.close_connection = True
                    if length > MAX_BODY_BYTES:
                        self._json(404, {"ok": False, "error": "unknown endpoint"})
                        return
                elif length <= 0 or length > MAX_BODY_BYTES:
                    self.close_connection = True
                    self._json(400, {"ok": False, "error": "body missing or too large"})
                    return
                raw_body = b""
                if length:
                    old_timeout = self.connection.gettimeout()
                    deadline = time.monotonic() + 2.0
                    try:
                        body = bytearray()
                        while len(body) < length:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                self.close_connection = True
                                return
                            self.connection.settimeout(remaining)
                            # read1 performs at most one underlying read; read(n) may
                            # issue multiple recv calls under the same socket timeout.
                            chunk = self.rfile.read1(min(4096, length - len(body)))
                            if not chunk:
                                self.close_connection = True
                                return
                            body.extend(chunk)
                        raw_body = bytes(body)
                    except (socket.timeout, OSError):
                        self.close_connection = True
                        return
                    finally:
                        try:
                            self.connection.settimeout(old_timeout)
                        except OSError:
                            self.close_connection = True
                    if len(raw_body) != length:
                        self.close_connection = True
                        return
                if not is_add:
                    self._json(404, {"ok": False, "error": "unknown endpoint"})
                    return
                # Drain a complete /add body before replying, including on auth failure.
                if self.headers.get(TOKEN_HEADER, "") != api.token:
                    self._json(401, {"ok": False, "error": "bad or missing token"})
                    return
                try:
                    payload = json.loads(raw_body.decode("utf-8"))
                    url, filename, folder, referer = _extract(payload)
                except (ValueError, UnicodeDecodeError) as exc:
                    self._json(400, {"ok": False, "error": str(exc)})
                    return
                try:
                    api._on_add(url, filename, folder, referer)
                except Exception as exc:  # never leak a traceback to the browser
                    api.last_error = str(exc)
                    self._json(400, {"ok": False, "error": str(exc)})
                    return
                self._json(200, {"ok": True})

        try:
            self._server = ThreadingHTTPServer((self.host, self.port), Handler)
            self._server.daemon_threads = True
        except OSError as exc:
            self.last_error = str(exc)
            self._server = None
            return False
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever,
                                        name="amdl-local-api", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        server, self._server = self._server, None
        if server is not None:
            server.shutdown()
            server.server_close()
        self._thread = None

    @property
    def running(self) -> bool:
        return self._server is not None

    @property
    def base_url(self) -> str:
        return f"http://{self.host}:{self.port}"


__all__ = ["DEFAULT_PORT", "LocalApi", "TOKEN_HEADER", "new_token"]
