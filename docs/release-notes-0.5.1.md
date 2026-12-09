## Downloads

| File | What it is |
|---|---|
| **AMDownloader-Setup.exe** | Installer. Double-click: Start Menu and Desktop shortcuts, uninstall entry, CLI included. |
| **AMDownloader-portable.exe** | Portable, single file. Run from anywhere, including a USB stick. |
| **AMDownloader-setup.zip** | Manual/offline install: the app plus `install.ps1`, `uninstall.ps1`, `INSTALL.txt`. |
| **amdl-cli.exe** | Command-line version with JSON output, for scripts and AI agents. |
| **AMDownloader-browser-extension.zip** | Chrome / Edge / Brave extension for the IDM-style browser hand-off. |

Windows 10/11, 64-bit. No runtime dependencies. Free and open source, MIT.

## New in 0.5.1 — multi-select and categories

The download table now works on more than one row at a time. Use Ctrl+click or Shift+click to
select several downloads, or Ctrl+A to take every row the current filter shows, then Pause, Resume
or Remove them as a batch. Removing several downloads asks for confirmation first and states the
count; the files already on disk are left untouched, so nothing is deleted behind your back. The
single-row actions behave exactly as before.

A category pane on the left filters the list to **All**, **Active**, **Queued**, **Paused**,
**Completed** and **Failed**, each with a live count that follows the downloads as they change. It
only filters the view and never starts or stops a transfer.

The default connection ceiling per download (`max_conns`) is raised from 8 to 64. The automatic
tuner still chooses how many connections a download actually uses, so a server that does not gain
from more connections is not flooded.

## Also in 0.5.1

- The periodic refresh re-arms even if a tick raises, and refresh/button updates are skipped once
  the window is closed, so no Tk callback touches a destroyed widget.
- Double-clicking a row opens the folder of the row under the cursor, not the first row in the
  selection order.
- The multi-row details hint sums speed only for rows that are actually downloading; a paused row's
  last sample no longer inflates the total.
- HTTP handling: socket ownership and abort are cleaned up in `httpc`, and `local_api` validates the
  server-side request body before acting on it.
- A connection dropped mid-body now resumes from the bytes already on disk instead of failing after
  a fixed number of reconnects; a genuinely stuck connection still fails fast.

## Tested before publishing

- 278 automated tests pass, including 32 GUI tests against a real window that drive the toolbar
  buttons and the category selection through their real widget events.
- The suite runs with zero `invalid command name`, `Tcl_AsyncDelete` and
  `main thread is not in main loop` errors.

## Known limits, unchanged

- Unsigned build: Windows SmartScreen warns once on first run.
- The extension is unpacked, not in a store: Chrome/Edge show the developer-mode notice.
- Cookies are not forwarded; links needing a login session will not authenticate in the app. The
  referer helps many hosts but does not replace a session.
