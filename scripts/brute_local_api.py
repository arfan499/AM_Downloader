"""Brute test for the browser hand-off API: 300 concurrent mixed requests.

Checks auth, payload validation, unknown endpoints, callback count, and that the server stays
up afterwards. Uses a port allocated by the OS; no network access and no state.db writes.
"""

from __future__ import annotations

import concurrent.futures
import json
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from amdownloader.app.local_api import TOKEN_HEADER, LocalApi, new_token  # noqa: E402


def main() -> int:
    token = new_token()
    added: list[tuple[str, str | None, str | None]] = []
    lock = threading.Lock()

    def on_add(url: str, filename: str | None, folder: str | None,
               referer: str | None = None) -> None:
        with lock:
            added.append((url, filename, folder, referer))

    api = LocalApi(token, on_add=on_add, port=0)
    if not api.start():
        print("could not start API:", api.last_error)
        return 1

    def call(method: str, path: str, data: bytes | None,
             tok: str | None) -> tuple[int, bytes]:
        headers = {"Content-Type": "application/json"}
        if tok is not None:
            headers[TOKEN_HEADER] = tok
        req = urllib.request.Request(api.base_url + path, data=data,
                                     headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, r.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    good = json.dumps({"url": "https://example.com/f.bin",
                       "filename": "f.bin"}).encode()
    bad_token = "definitely-not-the-token"
    tasks = []
    for _ in range(100):
        tasks.append(("POST", "/add", good, token))
    for _ in range(100):
        tasks.append(("POST", "/add", good, bad_token))
    for _ in range(50):
        tasks.append(("POST", "/add", b"{not json", token))
    for _ in range(50):
        tasks.append(("GET", "/bogus", None, token))

    with concurrent.futures.ThreadPoolExecutor(max_workers=32) as pool:
        results = list(pool.map(lambda t: call(*t)[0], tasks))

    counts = {code: results.count(code) for code in (200, 400, 401, 404)}
    ping, _ = call("GET", "/ping", None, None)
    api.stop()

    ok = (counts == {200: 100, 400: 50, 401: 100, 404: 50}
          and len(added) == 100 and ping == 200)
    print(f"requests={len(results)} codes={counts} callbacks={len(added)} "
          f"ping_after={ping} -> {'PASS' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
