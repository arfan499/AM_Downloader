"""Double-click installer for AM Downloader.

Bundles the release zip inside this exe, unpacks it to a temp folder, runs the real
installer silently, then launches the app. One file, no console, no PowerShell knowledge
needed from the user.

Built with:
    pyinstaller --onefile --windowed --name AMDownloader-Setup \
        --add-data "dist\\AMDownloader-0.3.0-windows-setup.zip;." installer\\packaged_installer.py
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import tkinter as tk
import zipfile
from pathlib import Path
from tkinter import ttk

APP_TITLE = "AM Downloader Setup"
INSTALL_DIR = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "AMDownloader"
EXE_NAME = "AMDownloader.exe"


def bundled_zip() -> Path:
    """The release zip packed into this exe, or a sibling copy when run from source."""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).parent))
    candidates = sorted(base.glob("*setup.zip")) + sorted(
        (Path(__file__).parent.parent / "dist").glob("*setup.zip"))
    if not candidates:
        raise FileNotFoundError("no setup zip found next to the installer")
    return candidates[0]


class SetupWindow:
    def __init__(self) -> None:
        self.root = tk.Tk()
        self.root.title(APP_TITLE)
        self.root.resizable(False, False)
        self.root.geometry("460x170")
        self.status = tk.StringVar(value="Preparing...")
        ttk.Label(self.root, text="AM Downloader", font=("Segoe UI", 14, "bold")).pack(
            anchor="w", padx=18, pady=(18, 2))
        ttk.Label(self.root, textvariable=self.status, wraplength=420).pack(
            anchor="w", padx=18, pady=(0, 10))
        self.progress = ttk.Progressbar(self.root, mode="indeterminate", length=420)
        self.progress.pack(padx=18, pady=(0, 12))
        self.progress.start(12)
        self.root.after(200, self.install)

    def install(self) -> None:
        try:
            archive = bundled_zip()
            temp = Path(tempfile.mkdtemp(prefix="amdl-setup-"))
            self.status.set("Extracting...")
            self.root.update_idletasks()
            with zipfile.ZipFile(archive) as zf:
                zf.extractall(temp)

            script = temp / "install.ps1"
            source = temp / "AMDownloader"
            if not script.exists() or not source.exists():
                raise FileNotFoundError("the package is incomplete")

            self.status.set("Installing...")
            self.root.update_idletasks()
            result = subprocess.run(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                 "-File", os.fspath(script), "-Source", os.fspath(source)],
                capture_output=True, text=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if result.returncode != 0:
                raise RuntimeError((result.stderr or result.stdout or "").strip()
                                   or f"installer exited {result.returncode}")

            self.status.set("Starting AM Downloader...")
            self.root.update_idletasks()
            target = INSTALL_DIR / EXE_NAME
            if target.exists():
                subprocess.Popen([os.fspath(target)], close_fds=True)
            shutil.rmtree(temp, ignore_errors=True)
            self.root.after(600, self.root.destroy)
        except Exception as exc:
            self.progress.stop()
            self.status.set(f"Installation failed: {exc}")
            ttk.Button(self.root, text="Close", command=self.root.destroy).pack(
                anchor="e", padx=18, pady=(0, 12))

    def run(self) -> int:
        self.root.mainloop()
        return 0


if __name__ == "__main__":
    raise SystemExit(SetupWindow().run())
