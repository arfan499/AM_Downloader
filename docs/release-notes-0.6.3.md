## Downloads

| File | What it is |
|---|---|
| **AMDownloader-Setup.exe** | Installer. Double-click: Start Menu and Desktop shortcuts, uninstall entry, CLI included. |
| **AMDownloader-portable.exe** | Portable, single file. Run from anywhere, including a USB stick. |
| **AMDownloader-setup.zip** | Manual/offline install: the app plus `install.ps1`, `uninstall.ps1`, `INSTALL.txt`. |
| **amdl-cli.exe** | Command-line version with JSON output, for scripts and AI agents. |
| **AMDownloader-browser-extension.zip** | Chrome / Edge / Brave extension for the IDM-style browser hand-off. |

Windows 10/11, 64-bit. No runtime dependencies. Free and open source, MIT.

## New in 0.6.3 - the window is always reachable

This is a focused fix release. The app could end up running with no window you could bring up:
it starts minimised at login, and clicking the shortcut again simply started a second copy that
never showed the first one. That is gone.

**One instance, always surfaced.** AM Downloader now takes a single-instance lock at startup.
Open it again from the Start Menu, the desktop shortcut, or the browser hand-off while it is
already running, and the second launch restores and focuses the running window and exits. The
window you were looking for comes to the front instead of a new process starting somewhere you
cannot see. If the running window cannot be raised within a few seconds (a slow machine, a login
entry still starting up), the new launch falls back to a normal, visible start rather than
exiting silently - a launch always gives you a window.

**The login start minimises a real window.** The entry that runs at login starts the app with
`--minimized`, and it used to minimise a window that had never been mapped. The window is now
mapped first, so its normal size and its taskbar button exist, and only then is it minimised.

**Geometry is saved only when it is real.** A minimised Tk window reports its size as `1x1+0+0`,
and the app was saving exactly that whenever it closed or restarted from a minimised state. The
size and position are now written only from a normal, restored window whose size meets the
minimums. When there is no usable saved geometry, the window opens centred on the primary screen
at a position that is always on-screen.

## Unchanged

Everything from 0.6.2 - delete-from-disk, Clear completed, Open file, sortable columns, the filter
box, remembered window geometry - is still here.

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
