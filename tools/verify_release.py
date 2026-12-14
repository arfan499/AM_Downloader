"""Verify the published release: latest tag matches the app version, every asset resolves.

A row that is not ``OK``, or a latest tag that is not the version in
``src/amdownloader/__init__.py``, makes the process exit non-zero: the release routine reads
the printed lines, but it is the exit code that decides whether the release is done.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
REPO = "arfan499/AM_Downloader"
LATEST_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
ASSET_BASE = f"https://github.com/{REPO}/releases/latest/download/"

ASSETS = [
    "AMDownloader-Setup.exe",
    "AMDownloader-portable.exe",
    "AMDownloader-setup.zip",
    "amdl-cli.exe",
    "AMDownloader-browser-extension.zip",
]


def token() -> str:
    out = subprocess.run(["git", "credential", "fill"],
                         input="protocol=https\nhost=github.com\n\n",
                         capture_output=True, text=True, check=True).stdout
    return [ln.split("=", 1)[1] for ln in out.splitlines() if ln.startswith("password=")][0]


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def probe(url: str) -> tuple[int, str]:
    opener = urllib.request.build_opener(NoRedirect)
    try:
        with opener.open(urllib.request.Request(url, headers={"User-Agent": "amdl"}),
                         timeout=30) as resp:
            return resp.status, resp.headers.get("Location", "")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers.get("Location", "")


def local_version() -> str:
    """The version this checkout publishes, read from the package (no import needed)."""
    text = (ROOT / "src" / "amdownloader" / "__init__.py").read_text(encoding="utf-8-sig")
    match = re.search(r'__version__\s*=\s*"([0-9.]+)"', text)
    if match is None:
        raise ValueError("no __version__ in src/amdownloader/__init__.py")
    return match.group(1)


def fetch_latest() -> dict[str, Any]:
    request = urllib.request.Request(
        LATEST_URL, headers={"Authorization": f"Bearer {token()}", "User-Agent": "amdl"})
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read())


def check(latest: dict[str, Any], *, probe_fn: Callable[[str], tuple[int, str]] = probe,
          version: str | None = None) -> int:
    """Print the release report and return the process exit code (0 = all good).

    The printed format is the one the release routine reads, so it is unchanged: a header
    block, then one fixed-width row per asset.  The tag-mismatch note is appended after the
    rows, and a failing row never stops the remaining assets from being probed.
    """
    tag = str(latest["tag_name"])
    local = version if version is not None else local_version()
    failed = False
    print("latest tag :", tag)
    print("published  :", latest["published_at"])
    print("assets     :", ", ".join(a["name"] for a in latest["assets"]))
    print()
    for name in ASSETS:
        code, loc = probe_fn(ASSET_BASE + name)
        ok = "OK" if code in (302, 301) and loc else "CHECK"
        if ok != "OK":
            failed = True
        # The redirect target carries a signed query string; only the path is reportable.
        print(f"{ok:<6} {name:<42} {code} {loc.split('?')[0][:70]}")
    tag_version = tag[1:] if tag.startswith("v") else tag
    if tag_version != local:
        print(f"MISMATCH latest tag {tag} != local version {local}")
        failed = True
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    return check(fetch_latest())


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
