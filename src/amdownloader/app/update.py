"""Update checking and self-update.

Two shapes exist and both are handled:

* **portable** - one exe. The update swaps the file: the running image is renamed to
  ``.old``, the download is moved into place, and the new exe is started.
* **installed** - ``%LOCALAPPDATA%\\Programs\\AMDownloader``. The update downloads the
  release ``setup.zip`` and re-runs its installer, which replaces the folder.

Windows will not let a running exe be overwritten, so the swap is done by a short helper
script that waits for this process to exit. That helper is the only moving part; everything
else here is pure and testable.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from amdownloader import __version__

RELEASES_API = "https://api.github.com/repos/arfan499/AM_Downloader/releases/latest"
USER_AGENT = f"AMDownloader/{__version__}"


@dataclass(frozen=True, slots=True)
class Release:
    """What the update check found."""

    version: str
    page_url: str
    portable_url: str | None
    setup_url: str | None
    notes: str = ""

    @property
    def is_newer(self) -> bool:
        return is_newer(self.version, __version__)


def parse_version(text: str) -> tuple[int, ...]:
    """``v0.2.0`` -> ``(0, 2, 0)``; anything unparsable counts as ``(0,)``."""
    cleaned = (text or "").strip().lstrip("vV")
    parts: list[int] = []
    for piece in cleaned.split("."):
        digits = "".join(ch for ch in piece if ch.isdigit())
        if not digits:
            break
        parts.append(int(digits))
    return tuple(parts) or (0,)


def is_newer(candidate: str, current: str) -> bool:
    """True when *candidate* is a higher version than *current*."""
    return parse_version(candidate) > parse_version(current)


def _pick_asset(assets: list[dict], suffix: str) -> str | None:
    for asset in assets:
        name = str(asset.get("name", ""))
        if name.endswith(suffix):
            return str(asset.get("browser_download_url") or "") or None
    return None


def parse_release(payload: dict) -> Release:
    """Turn a GitHub release JSON object into :class:`Release` (pure)."""
    assets = payload.get("assets") or []
    return Release(
        version=str(payload.get("tag_name") or ""),
        page_url=str(payload.get("html_url") or ""),
        portable_url=_pick_asset(assets, "portable.exe"),
        setup_url=_pick_asset(assets, "setup.zip"),
        notes=str(payload.get("body") or "")[:2000],
    )


def check(timeout: float = 10.0) -> Release | None:
    """Ask GitHub for the latest release. Returns None when offline or rate-limited."""
    request = urllib.request.Request(RELEASES_API, headers={
        "User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return parse_release(json.loads(response.read().decode("utf-8")))
    except Exception:
        return None


def is_portable() -> bool:
    """A one-file build has no ``_internal`` folder beside it."""
    if not getattr(sys, "frozen", False):
        return False
    return not (Path(sys.executable).parent / "_internal").exists()


def install_dir() -> Path | None:
    """The install folder when this copy lives where install.ps1 puts it."""
    if not getattr(sys, "frozen", False):
        return None
    candidate = Path(sys.executable).parent
    expected = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "AMDownloader"
    return candidate if candidate == expected else None


def download(url: str, destination: Path, timeout: float = 60.0) -> Path:
    """Download *url* to *destination*; raises on any failure."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    destination.parent.mkdir(parents=True, exist_ok=True)
    with urllib.request.urlopen(request, timeout=timeout) as response, \
            open(destination, "wb") as handle:
        while True:
            chunk = response.read(256 * 1024)
            if not chunk:
                break
            handle.write(chunk)
    return destination


def swap_script(portable: bool, downloaded: Path, target_exe: Path) -> str:
    """PowerShell that replaces the app after this process exits."""
    if portable:
        action = f"""
Move-Item -LiteralPath '{target_exe}' -Destination '{target_exe}.old' -Force
Move-Item -LiteralPath '{downloaded}' -Destination '{target_exe}' -Force
Remove-Item -LiteralPath '{target_exe}.old' -Force -ErrorAction SilentlyContinue
Start-Process -FilePath '{target_exe}'
"""
    else:
        action = f"""
$tmp = Join-Path $env:TEMP ('amdl-update-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $tmp -Force | Out-Null
Expand-Archive -LiteralPath '{downloaded}' -DestinationPath $tmp -Force
& (Join-Path $tmp 'install.ps1') -Source (Join-Path $tmp 'AMDownloader')
Start-Process -FilePath '{target_exe}'
Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
"""
    return (
        "$ErrorActionPreference = 'Stop'\n"
        f"$parent = {os.getpid()}\n"
        "for ($i = 0; $i -lt 120; $i++) {\n"
        "    if (-not (Get-Process -Id $parent -ErrorAction SilentlyContinue)) { break }\n"
        "    Start-Sleep -Milliseconds 500\n"
        "}\n"
        "Start-Sleep -Milliseconds 300\n"
        + action
    )


def apply(release: Release) -> str:
    """Download the right artifact and schedule the swap.

    Returns the path of the helper script that was started. The caller should exit
    immediately afterwards.
    """
    portable = is_portable()
    url = release.portable_url if portable else release.setup_url
    if not url:
        raise RuntimeError("the release does not contain the needed file")
    target = Path(sys.executable)
    downloaded = Path(tempfile.gettempdir()) / (
        "AMDownloader-update.exe" if portable else "AMDownloader-update.zip")
    download(url, downloaded)
    script = Path(tempfile.gettempdir()) / "amdl-apply-update.ps1"
    script.write_text(swap_script(portable, downloaded, target), encoding="utf-8")
    subprocess.Popen(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-WindowStyle", "Hidden",
         "-File", os.fspath(script)],
        close_fds=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return os.fspath(script)


__all__ = [
    "RELEASES_API",
    "Release",
    "apply",
    "check",
    "download",
    "install_dir",
    "is_newer",
    "is_portable",
    "parse_release",
    "parse_version",
    "swap_script",
]
