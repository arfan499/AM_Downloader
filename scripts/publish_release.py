"""Create the GitHub release for the current version and upload the built assets.

Authenticates with the token Git Credential Manager already stores for github.com, read through
`git credential fill`. The token is never printed and never written to disk.

Usage:
    python scripts/publish_release.py            # upload everything in dist\
    python scripts/publish_release.py --dry-run

Idempotent: an existing release with the same tag is reused, and an asset whose name already
exists on it is deleted and re-uploaded, so re-running after a rebuild is safe.
"""

from __future__ import annotations

import json
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OWNER, REPO = "arfan499", "AM_Downloader"
API = "https://api.github.com"

#: Fixed names — README links use /releases/latest/download/<name>.
ASSETS = [
    "AMDownloader-Setup.exe",
    "AMDownloader-portable.exe",
    "AMDownloader-setup.zip",
    "amdl-cli.exe",
    "AMDownloader-browser-extension.zip",
]


def token() -> str:
    result = subprocess.run(
        ["git", "credential", "fill"],
        input="protocol=https\nhost=github.com\n\n",
        capture_output=True, text=True, check=True, cwd=ROOT)
    for line in result.stdout.splitlines():
        if line.startswith("password="):
            return line.split("=", 1)[1]
    raise SystemExit("no GitHub token in the credential store")


def call(method: str, path: str, tok: str, payload: dict | None = None) -> dict:
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(
        API + path, data=data, method=method,
        headers={"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json",
                 "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "amdl-release"})
    if data:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            body = r.read()
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")
        raise SystemExit(f"{method} {path} -> {exc.code}: {detail[:500]}") from exc


def upload(tok: str, release: dict, path: Path) -> None:
    upload_url = release["upload_url"].split("{")[0]
    for asset in release.get("assets", []):
        if asset["name"] == path.name:
            print(f"  removing existing {path.name}")
            call("DELETE", f"/repos/{OWNER}/{REPO}/releases/assets/{asset['id']}", tok)

    size = path.stat().st_size
    req = urllib.request.Request(
        f"{upload_url}?name={urllib.parse.quote(path.name)}",
        data=path.read_bytes(), method="POST",
        headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/octet-stream",
                 "Content-Length": str(size), "User-Agent": "amdl-release"})
    try:
        with urllib.request.urlopen(req, timeout=900) as r:
            info = json.loads(r.read())
    except urllib.error.HTTPError as exc:
        raise SystemExit(f"upload {path.name} -> {exc.code}: "
                         f"{exc.read().decode(errors='replace')[:500]}") from exc
    print(f"  uploaded {path.name}  {size / (1024 * 1024):.1f} MB  (state {info.get('state')})")


def main(argv: list[str]) -> int:
    dry = "--dry-run" in argv
    sys.path.insert(0, str(ROOT / "src"))
    import amdownloader

    version = amdownloader.__version__
    tag = f"v{version}"
    notes_file = ROOT / "docs" / f"release-notes-{version}.md"
    body = notes_file.read_text(encoding="utf-8") if notes_file.exists() else (
        f"AM Downloader {version}. See CHANGELOG.md.")

    missing = [n for n in ASSETS if not (ROOT / "dist" / n).exists()]
    if missing:
        raise SystemExit("missing artifacts in dist\\: " + ", ".join(missing))

    if dry:
        print(f"would publish {tag} with: {', '.join(ASSETS)}")
        return 0

    tok = token()
    try:
        release = call("GET", f"/repos/{OWNER}/{REPO}/releases/tags/{tag}", tok)
        print(f"reusing release {tag} (id {release['id']})")
        release = call("PATCH", f"/repos/{OWNER}/{REPO}/releases/{release['id']}", tok,
                       {"body": body, "name": f"AM Downloader {version}"})
    except SystemExit:
        release = call("POST", f"/repos/{OWNER}/{REPO}/releases", tok, {
            "tag_name": tag, "name": f"AM Downloader {version}", "body": body,
            "draft": False, "prerelease": False})
        print(f"created release {tag} (id {release['id']})")

    for name in ASSETS:
        print(f"  uploading {name}")
        upload(tok, release, ROOT / "dist" / name)

    final = call("GET", f"/repos/{OWNER}/{REPO}/releases/tags/{tag}", tok)
    print(f"\n{final['html_url']}")
    for asset in final["assets"]:
        print(f"  {asset['name']:<42} {asset['size'] / (1024 * 1024):6.1f} MB  {asset['state']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
