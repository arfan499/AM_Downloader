"""Read-only diagnostic: is the browser API up and does the stored token pair?"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from pathlib import Path

config = Path(os.environ["LOCALAPPDATA"], "AMDownloader", "config.json")
settings = json.loads(config.read_text(encoding="utf-8-sig"))
base = f"http://127.0.0.1:{settings['api_port']}"

try:
    print("ping:", urllib.request.urlopen(base + "/ping", timeout=5).read().decode())
except (urllib.error.URLError, OSError) as exc:
    print("ping FAILED:", type(exc).__name__, exc)

try:
    req = urllib.request.Request(base + "/pair",
                                 headers={"X-AMDL-Token": settings["api_token"]})
    print("pair:", urllib.request.urlopen(req, timeout=5).read().decode())
except urllib.error.HTTPError as exc:
    print("pair FAILED:", exc.code, exc.read().decode())
except (urllib.error.URLError, OSError) as exc:
    print("pair FAILED:", type(exc).__name__, exc)
