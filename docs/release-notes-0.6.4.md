## Downloads

| File | What it is |
|---|---|
| **AMDownloader-Setup.exe** | Installer. Double-click: Start Menu and Desktop shortcuts, uninstall entry, CLI included. |
| **AMDownloader-portable.exe** | Portable, single file. Run from anywhere, including a USB stick. |
| **AMDownloader-setup.zip** | Manual/offline install: the app plus `install.ps1`, `uninstall.ps1`, `INSTALL.txt`. |
| **amdl-cli.exe** | Command-line version with JSON output, for scripts and AI agents. |
| **AMDownloader-browser-extension.zip** | Chrome / Edge / Brave extension for the IDM-style browser hand-off. |

Windows 10/11, 64-bit. No runtime dependencies. Free and open source, MIT.

## New in 0.6.4 - right-click Remove takes the whole selection

A one-item fix. Selecting several downloads with Ctrl+click or Shift+click and then choosing
**Remove** from the right-click menu removed only the row you right-clicked; the rest of the
selection was quietly ignored, even though the same selection worked from the toolbar button and
from the Delete key. The menu now removes exactly what the toolbar would, and the item is labelled
with the count - `Remove (3)` - so it is obvious how many rows are about to go before you click it.
The confirmation dialog is unchanged: one dialog for the whole batch, files left on disk unless
you tick the box.

Everything else about selection is untouched: Ctrl+click adds rows, Shift+click selects a range,
Ctrl+A selects everything visible, the selection survives the one-second refresh and sorting, and
Pause / Resume still apply to every selected row.

## Unchanged

All of 0.6.3 - single instance with the running window raised, the mapped-then-minimised login
start, and the geometry guards - plus everything from 0.6.2.

## Known limits, unchanged

- Unsigned build: Windows SmartScreen warns once on first run.
- The extension is unpacked, not in a store: Chrome/Edge show the developer-mode notice.
- Cookies must be entered per host in Settings and are not imported from the browser; hosts with
  no profile send no Cookie header.
- Stream downloads concatenate; there is no remuxing, so a stream that needs muxing or
  decryption is refused rather than downloaded wrong.
- Checksum verification is opt-in: a download added without an expected SHA-256 is never
  checked, and no digest is ever fetched from a server.
- Deleting files from disk is permanent. There is no recycle bin and no undo.
