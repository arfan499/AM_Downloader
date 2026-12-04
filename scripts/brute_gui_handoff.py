"""Stress the real GUI with many concurrent browser hand-offs and wait for all of them.

Usage: python scripts/brute_gui_handoff.py URL_TEMPLATE COUNT [--wait SECONDS]
URL_TEMPLATE must contain {i}; e.g. http://127.0.0.1:8142/file.bin?n={i}
Exit 0 only when every row reaches state=complete.
"""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

base_dir = Path(os.environ["LOCALAPPDATA"], "AMDownloader")
cfg = json.loads((base_dir / "config.json").read_text(encoding="utf-8-sig"))
base = f"http://127.0.0.1:{cfg['api_port']}"
token = cfg["api_token"]

template = sys.argv[1]
count = int(sys.argv[2])
limit = 180
if "--wait" in sys.argv:
    limit = int(sys.argv[sys.argv.index("--wait") + 1])

urls = [template.format(i=i) for i in range(count)]


def hand_off(item: tuple[int, str]) -> int:
    index, url = item
    payload = json.dumps({"url": url, "filename": f"stress-{index}.bin"}).encode()
    req = urllib.request.Request(
        base + "/add", data=payload, method="POST",
        headers={"Content-Type": "application/json", "X-AMDL-Token": token})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status
    except Exception as exc:  # noqa: BLE001 - report, never hide
        print("hand-off failed:", url, exc)
        return 0


with ThreadPoolExecutor(max_workers=16) as pool:
    statuses = list(pool.map(hand_off, enumerate(urls)))
print(f"accepted: {statuses.count(200)}/{count}")

deadline = time.time() + limit
states: dict[str, str] = {}
while time.time() < deadline:
    db = sqlite3.connect(base_dir / "state.db", timeout=10)
    placeholders = ",".join("?" * len(urls))
    rows = db.execute(
        f"select url, state from downloads where url in ({placeholders})", urls).fetchall()
    db.close()
    states = dict(rows)
    done = sum(1 for state in states.values() if state in ("complete", "failed"))
    if done == count:
        break
    time.sleep(0.5)

complete = sum(1 for state in states.values() if state == "complete")
failed = [u for u, s in states.items() if s == "failed"]
missing = [u for u in urls if u not in states]
print(f"complete={complete} failed={len(failed)} missing={len(missing)}")
if failed:
    print("first failures:", failed[:3])
ok = complete == count
print("RESULT:", "PASS" if ok else "FAIL")
raise SystemExit(0 if ok else 1)
