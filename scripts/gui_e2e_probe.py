"""End-to-end probe against the running GUI: hand off a URL through the browser API and wait.

Usage: python scripts/gui_e2e_probe.py URL [filename]
Exit 0 when the row reaches state=complete, 1 otherwise.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
import urllib.request
from pathlib import Path

base_dir = Path(os.environ["LOCALAPPDATA"], "AMDownloader")
cfg = json.loads((base_dir / "config.json").read_text(encoding="utf-8-sig"))
base = f"http://127.0.0.1:{cfg['api_port']}"
token = cfg["api_token"]

url = sys.argv[1]
filename = sys.argv[2] if len(sys.argv) > 2 else None

print("ping:", urllib.request.urlopen(base + "/ping", timeout=5).read().decode())
pair = urllib.request.Request(base + "/pair", headers={"X-AMDL-Token": token})
print("pair:", urllib.request.urlopen(pair, timeout=5).read().decode())

payload = {"url": url}
if filename:
    payload["filename"] = filename
if "--referer" in sys.argv:
    payload["referer"] = sys.argv[sys.argv.index("--referer") + 1]
req = urllib.request.Request(
    base + "/add", data=json.dumps(payload).encode(), method="POST",
    headers={"Content-Type": "application/json", "X-AMDL-Token": token})
print("add:", urllib.request.urlopen(req, timeout=5).read().decode())

deadline = time.time() + 90
row = None
while time.time() < deadline:
    db = sqlite3.connect(base_dir / "state.db", timeout=5)
    row = db.execute(
        "select state, size, total_bytes, conns, error, referer from downloads "
        "where url = ? order by created_at desc limit 1", (url,)).fetchone()
    db.close()
    if row and row[0] in ("complete", "failed"):
        break
    time.sleep(0.5)

print("row:", row)
ok = bool(row) and row[0] == "complete" and (row[2] or 0) > 0
print("RESULT:", "PASS" if ok else "FAIL")
raise SystemExit(0 if ok else 1)
