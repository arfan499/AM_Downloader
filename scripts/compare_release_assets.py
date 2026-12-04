"""Compare every release asset's size on GitHub with the local dist file.

Used when the download redirect host is unreachable from this machine: the API still tells us
what was uploaded, and the size is the honest check that the upload matches the build.
"""

from __future__ import annotations

import json
import subprocess
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NAMES = [
    "AMDownloader-Setup.exe",
    "AMDownloader-portable.exe",
    "AMDownloader-setup.zip",
    "amdl-cli.exe",
    "AMDownloader-browser-extension.zip",
]
TAG = ""


def token() -> str:
    out = subprocess.run(["git", "credential", "fill"],
                         input="protocol=https\nhost=github.com\n\n",
                         capture_output=True, text=True, check=True).stdout
    return [ln.split("=", 1)[1] for ln in out.splitlines() if ln.startswith("password=")][0]


endpoint = (f"https://api.github.com/repos/arfan499/AM_Downloader/releases/tags/{TAG}"
            if TAG else
            "https://api.github.com/repos/arfan499/AM_Downloader/releases/latest")
req = urllib.request.Request(
    endpoint,
    headers={"Authorization": f"Bearer {token()}", "User-Agent": "amdl"})
release = json.loads(urllib.request.urlopen(req, timeout=60).read())
remote = {a["name"]: a["size"] for a in release["assets"]}

ok = True
for name in NAMES:
    local_file = ROOT / "dist" / name
    local = local_file.stat().st_size if local_file.exists() else -1
    got = remote.get(name)
    match = got == local
    ok = ok and match
    print(f"{'OK  ' if match else 'FAIL'} {name:<42} local={local:<10} remote={got}")
print("tag:", release["tag_name"], "| assets:", len(release["assets"]))
print("RESULT:", "PASS" if ok else "FAIL")
raise SystemExit(0 if ok else 1)
