"""Verify the published release: latest tag, and that every fixed-name URL resolves to 0.4.0."""

from __future__ import annotations

import json
import subprocess
import urllib.error
import urllib.request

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


tok = token()
latest = json.loads(urllib.request.urlopen(urllib.request.Request(
    "https://api.github.com/repos/arfan499/AM_Downloader/releases/latest",
    headers={"Authorization": f"Bearer {tok}", "User-Agent": "amdl"}), timeout=30).read())
print("latest tag :", latest["tag_name"])
print("published  :", latest["published_at"])
print("assets     :", ", ".join(a["name"] for a in latest["assets"]))
print()
for name in ASSETS:
    code, loc = probe("https://github.com/arfan499/AM_Downloader/releases/latest/download/"
                      + name)
    ok = "OK" if code in (302, 301) and loc else "CHECK"
    print(f"{ok:<6} {name:<42} {code} {loc.split('?')[0][:70]}")
