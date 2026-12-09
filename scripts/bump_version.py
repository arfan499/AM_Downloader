"""Bump the version in every place that carries one.

Used at release time so the four copies cannot drift (package, pyproject, installer, INSTALL.txt).
Reads/writes as UTF-8 without BOM: a BOM in pyproject.toml breaks tomllib.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def replace_once(path: Path, pattern: str, replacement: str) -> bool:
    # newline="" on both ends preserves the file's exact line endings: the managed files are
    # mixed (the PowerShell/toml sources are CRLF, docs/index.html is LF), and the default
    # text-mode translation would rewrite a whole LF file to CRLF on Windows.
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        text = handle.read()
    new_text, count = re.subn(pattern, replacement, text, count=1)
    if count == 0:
        print(f"MISS  {path}  ({pattern})")
        return False
    with path.open("w", encoding="utf-8", newline="") as handle:
        handle.write(new_text)
    print(f"ok    {path}")
    return True


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: bump_version.py 0.4.0")
        return 2
    version = argv[1]
    ok = True
    ok &= replace_once(ROOT / "src/amdownloader/__init__.py",
                       r'__version__ = "[0-9.]+"', f'__version__ = "{version}"')
    ok &= replace_once(ROOT / "pyproject.toml",
                       r'(?m)^version = "[0-9.]+"', f'version = "{version}"')
    ok &= replace_once(ROOT / "installer/install.ps1",
                       r"\$Version\s*=\s*'[0-9.]+'", f"$Version    = '{version}'")
    ok &= replace_once(ROOT / "installer/INSTALL.txt",
                       r"AM Downloader [0-9.]+ - Windows", f"AM Downloader {version} - Windows")
    ok &= replace_once(ROOT / "browser-extension/manifest.json",
                       r'"version": "[0-9.]+"', f'"version": "{version}"')
    ok &= replace_once(ROOT / "docs/index.html",
                       r'"softwareVersion": "[0-9.]+"', f'"softwareVersion": "{version}"')
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
