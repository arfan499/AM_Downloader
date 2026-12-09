"""Path helpers: application data directory, part-file naming, output resolution."""

from __future__ import annotations

import os
from pathlib import Path

from amdownloader import PART_SUFFIX

APP_DIR_NAME = "AMDownloader"


def appdata_dir(create: bool = True) -> Path:
    """Return ``%LOCALAPPDATA%\\AMDownloader`` (created on demand).

    Falls back to ``~/.amdownloader`` when ``LOCALAPPDATA`` is unavailable so the engine
    stays usable under a stripped environment.  ``create=False`` resolves the path without
    touching the filesystem (for read-only probes such as the update marker).
    """
    base = os.environ.get("LOCALAPPDATA")
    root = Path(base) if base else Path.home() / (".amdownloader")
    root = root / APP_DIR_NAME if base else root
    if create:
        root.mkdir(parents=True, exist_ok=True)
    return root


def default_download_dir() -> Path:
    """Return the user's Downloads folder, or the home directory."""
    candidate = Path.home() / "Downloads"
    return candidate if candidate.is_dir() else Path.home()


def state_db_path() -> Path:
    """Default location of the persistent state database."""
    return appdata_dir() / "state.db"


def part_path(final_path: str | os.PathLike[str]) -> Path:
    """Return the working ``*.amdl-part`` path for a final destination."""
    return Path(str(final_path) + PART_SUFFIX)


def resolve_output(output: str | os.PathLike[str], suggested_name: str) -> Path:
    """Turn a CLI ``-o`` value into an absolute destination path.

    An existing directory, or a value ending in a path separator, means "put the file
    inside this directory using the suggested name".  Anything else is taken as the
    destination file path.
    """
    text = os.fspath(output)
    if text.endswith(("/", "\\")):
        return Path(text).resolve() / suggested_name
    path = Path(text)
    if path.is_dir():
        return path.resolve() / suggested_name
    return path.resolve()


def ensure_parent_dir(path: str | os.PathLike[str]) -> None:
    """Create the parent directory of *path* if it does not exist."""
    parent = Path(path).parent
    parent.mkdir(parents=True, exist_ok=True)
