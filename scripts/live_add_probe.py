"""Live probe: POST /add to the running app and confirm the row reaches state.db."""

from __future__ import annotations

import json
import os
import sqlite3
import time
import urllib.request
from pathlib import Path

base_dir = Path(os.environ["LOCALAPPDATA"], "AMDownloader")
cfg = json.loads((base_dir / "config.json").read_text(encoding="utf-8-sig"))
base = f"http://127.0.0.1:{cfg['api_port']}"
url = "http://127.0.0.1:9/unreachable-test.bin"

payload = json.dumps({"url": url, "filename": "probe-unreachable.bin"}).encode()
req = urllib.request.Request(
    base + "/add", data=payload, method="POST",
    headers={"Content-Type": "application/json", "X-AMDL-Token": cfg["api_token"]})
print("add:", urllib.request.urlopen(req, timeout=5).read().decode())

time.sleep(3)
db = sqlite3.connect(base_dir / "state.db")
print("row:", db.execute(
    "select url, state, substr(coalesce(error,''),1,80) from downloads "
    "where url like '%unreachable-test%' order by created_at desc limit 1").fetchall())
