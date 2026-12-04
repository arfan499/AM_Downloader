"""AM Downloader - a free, dependency-free Windows download manager.

The package is deliberately stdlib-only at runtime.  The engine (``amdownloader.engine``),
storage (``amdownloader.store``) and filesystem helpers (``amdownloader.fs``) do not import
tkinter; the GUI is a later milestone and lives under ``amdownloader.ui``.
"""

from __future__ import annotations

__all__ = ["__version__", "APP_NAME", "PART_SUFFIX"]

__version__ = "0.4.0"
APP_NAME = "AM Downloader"
PART_SUFFIX = ".amdl-part"
