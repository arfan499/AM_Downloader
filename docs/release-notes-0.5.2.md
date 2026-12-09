## Downloads

| File | What it is |
|---|---|
| **AMDownloader-Setup.exe** | Installer. Double-click: Start Menu and Desktop shortcuts, uninstall entry, CLI included. |
| **AMDownloader-portable.exe** | Portable, single file. Run from anywhere, including a USB stick. |
| **AMDownloader-setup.zip** | Manual/offline install: the app plus `install.ps1`, `uninstall.ps1`, `INSTALL.txt`. |
| **amdl-cli.exe** | Command-line version with JSON output, for scripts and AI agents. |
| **AMDownloader-browser-extension.zip** | Chrome / Edge / Brave extension for the IDM-style browser hand-off. |

Windows 10/11, 64-bit. No runtime dependencies. Free and open source, MIT.

**Install this release by hand.** Versions before 0.5.2 cannot install it themselves, because
their updater is the one being replaced. After this one, every update happens inside the app.

## New in 0.5.2 — updates that survive a blocked network

The self-updater was one HTTP request with a single 60-second timeout, no retries and no proxy
support. On a network where the GitHub API host is reachable but the release download is not, the
check said "update available" and the download then died with a timeout (WinError 10060). That is
rewritten: a short connect timeout with fast fail-over, a separate per-read stall timeout,
exponential backoff with a bounded attempt budget, and resume via HTTP Range — a partial file
continues where it stopped, and restarts cleanly if the server ignores the range request. The
finished file is verified against `Content-Length` before it is used.

Update downloads now resolve a route in order: explicit setting, environment variables, the
Windows system proxy, then direct — and retry the alternative when the chosen route fails. A
machine whose direct route to the release CDN is dead falls over to a working local proxy
automatically. Settings has a new **Update proxy** field: blank means automatic, the word
`direct` disables proxying, or an explicit `http://host:port`. Proxy passwords are never shown in
messages or logs.

Updates download in the background at startup with no dialog, showing progress in the status bar.
A new **Install automatically** setting decides what happens when the download is ready: off (the
default), the app asks once — "restart to finish the update"; on, the app restarts and installs by
itself. Either way it never interrupts an active download: if something is transferring, the
install waits until the queue is idle.

## The installer can no longer leave you without an app

An automatic update stages the new build, swaps the folder, and restores the previous install if
anything fails, then restarts the old build. A failed automatic update is reported on the next
start with the log path, `%LOCALAPPDATA%\AMDownloader\update.log`, instead of failing silently.

## Also in 0.5.2

- Failures show a plain sentence ("Could not reach the update server" and similar) instead of a
  raw Python exception, and the update window has a **Download manually** button that opens the
  release page.
- The update window no longer freezes the app while it downloads; it has a progress bar and a
  cancel button.

## Known limits, unchanged

- Unsigned build: Windows SmartScreen warns once on first run.
- The extension is unpacked, not in a store: Chrome/Edge show the developer-mode notice.
- Cookies are not forwarded; links needing a login session will not authenticate in the app.
