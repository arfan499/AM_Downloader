"""Turn URLs and ``Content-Disposition`` values into safe Windows filenames.

The threat model is a hostile server: a filename must never escape the chosen download
directory, must never be a device name, and must survive NTFS rules about trailing dots
and spaces.  All functions are pure.
"""

from __future__ import annotations

import os
import re
import urllib.parse
from pathlib import Path

DEFAULT_NAME = "download"
MAX_FILENAME = 120

_ILLEGAL = set('<>:"/\\|?*')
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_DRIVE = re.compile(r"^[A-Za-z]:")
_RESERVED = {"CON", "PRN", "AUX", "NUL"} | {f"COM{i}" for i in range(1, 10)} | {
    f"LPT{i}" for i in range(1, 10)
}
_FILENAME_STAR = re.compile(r"filename\*\s*=\s*([^;]+)", re.IGNORECASE)
_FILENAME_PLAIN = re.compile(r'filename\s*=\s*("(?:[^"\\]|\\.)*"|[^;]+)', re.IGNORECASE)


def _basename(value: str) -> str:
    text = value.replace("\\", "/")
    return text.rsplit("/", 1)[-1]


def _split_extension(name: str) -> tuple[str, str]:
    stem, ext = os.path.splitext(name)
    if len(ext) > 1 and len(ext) <= 16:
        return stem, ext
    return name, ""


def _strip_trailing(name: str) -> str:
    return name.rstrip(" .")


def sanitize_filename(name: str | None, max_length: int = MAX_FILENAME,
                      default: str = DEFAULT_NAME) -> str:
    """Return a safe single-component Windows filename.

    Neutralises path traversal and drive/UNC prefixes, strips illegal characters,
    removes trailing dots/spaces, escapes reserved device names, and enforces
    *max_length* while preserving the extension.
    """
    if not name:
        return default
    text = str(name).replace("\\", "/")
    text = _basename(text)
    text = _DRIVE.sub("", text)
    text = _CONTROL.sub("", text)
    text = "".join("_" if char in _ILLEGAL else char for char in text)
    text = text.strip()
    text = _strip_trailing(text)
    if text in ("", ".", ".."):
        return default

    stem, ext = _split_extension(text)
    stem = _strip_trailing(stem) or default
    if stem.split(".")[0].upper() in _RESERVED:
        stem = "_" + stem
    name = stem + ext
    if len(name) > max_length:
        keep = max(1, max_length - len(ext))
        if len(ext) + 1 >= max_length:
            ext = ""
            keep = max(1, max_length)
        stem = _strip_trailing(stem[:keep]) or default[:keep]
        name = (stem + ext)[:max_length]
        name = _strip_trailing(name)
    if not name or name in (".", ".."):
        return default
    return name


def filename_from_content_disposition(header: str | None) -> str | None:
    """Extract ``filename*`` (RFC 5987) or ``filename`` from a header value."""
    if not header:
        return None
    match = _FILENAME_STAR.search(header)
    if match:
        raw = match.group(1).strip().strip('"')
        parts = raw.split("'", 2)
        if len(parts) == 3:
            _charset, _language, encoded = parts
            try:
                decoded = urllib.parse.unquote(encoded, encoding="utf-8", errors="strict")
            except (UnicodeDecodeError, LookupError):
                decoded = urllib.parse.unquote(encoded)
            if decoded:
                return decoded
        else:
            decoded = urllib.parse.unquote(raw)
            if decoded:
                return decoded
    match = _FILENAME_PLAIN.search(header)
    if match:
        value = match.group(1).strip()
        if value.startswith('"') and value.endswith('"') and len(value) >= 2:
            value = value[1:-1].replace('\\"', '"').replace("\\\\", "\\")
        return value or None
    return None


def filename_from_url(url: str) -> str:
    """Best-effort filename from a URL path (percent-decoded), sanitised."""
    parsed = urllib.parse.urlsplit(url)
    name = urllib.parse.unquote(parsed.path.rsplit("/", 1)[-1])
    return sanitize_filename(name)


def safe_target(directory: str | os.PathLike[str], name: str,
                max_length: int = MAX_FILENAME) -> Path:
    """Join a sanitised *name* onto *directory* and prove the result stays inside it."""
    base = Path(directory).resolve()
    clean = sanitize_filename(name, max_length=max_length)
    target = (base / clean).resolve()
    if target == base or base not in target.parents:
        raise ValueError(f"filename {name!r} escapes {base}")
    return target


def unique_path(path: str | os.PathLike[str]) -> Path:
    """Return *path* or ``name (1).ext``, ``name (2).ext`` ... so an existing file is kept."""
    candidate = Path(path)
    if not candidate.exists():
        return candidate
    stem, ext = _split_extension(candidate.name)
    parent = candidate.parent
    counter = 1
    while True:
        alternative = parent / f"{stem} ({counter}){ext}"
        if not alternative.exists():
            return alternative
        counter += 1


__all__ = [
    "DEFAULT_NAME",
    "MAX_FILENAME",
    "filename_from_content_disposition",
    "filename_from_url",
    "safe_target",
    "sanitize_filename",
    "unique_path",
]
