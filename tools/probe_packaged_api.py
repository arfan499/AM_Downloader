"""Probe the packaged AM Downloader's browser API: ping, pair, add, verify completion."""

from __future__ import annotations

import json
import os
import sqlite3
import time
import urllib.request
from pathlib import Path

cfg = json.loads(Path(os.environ["LOCALAPPDATA"], "AMDownloader", "config.json")
                 .read_text(encoding="utf-8-sig"))
token = cfg["api_token"]
port = cfg.get("api_port", 47823)
base = f"http://127.0.0.1:{port}"

print("ping:", json.loads(urllib.request.urlopen(base + "/ping", timeout=5).read()))
pair = urllib.request.Request(base + "/pair", headers={"X-AMDL-Token": token})
print("pair:", json.loads(urllib.request.urlopen(pair, timeout=5).read()))

body = json.dumps({"url": "http://127.0.0.1:8136/file.bin", "filename": "packaged.bin"}).encode()
req = urllib.request.Request(base + "/add", data=body, method="POST",
                             headers={"Content-Type": "application/json",
                                      "X-AMDL-Token": token})
print("add :", json.loads(urllib.request.urlopen(req, timeout=5).read()))

time.sleep(6)
db = sqlite3.connect(os.fspath(Path(os.environ["LOCALAPPDATA"], "AMDownloader", "state.db")))
rows = db.execute("select url, state, size, conns from downloads").fetchall()
for row in rows:
    print("row:", row)
