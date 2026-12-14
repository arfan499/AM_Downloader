## Downloads

| File | What it is |
|---|---|
| **AMDownloader-Setup.exe** | Installer. Double-click: Start Menu and Desktop shortcuts, uninstall entry, CLI included. |
| **AMDownloader-portable.exe** | Portable, single file. Run from anywhere, including a USB stick. |
| **AMDownloader-setup.zip** | Manual/offline install: the app plus `install.ps1`, `uninstall.ps1`, `INSTALL.txt`. |
| **amdl-cli.exe** | Command-line version with JSON output, for scripts and AI agents. |
| **AMDownloader-browser-extension.zip** | Chrome / Edge / Brave extension for the IDM-style browser hand-off. |

Windows 10/11, 64-bit. No runtime dependencies. Free and open source, MIT.

## New in 0.7.0 - the X button now leaves the app in the notification area

Closing the window used to minimise AM Downloader to the taskbar, where it sat among every
other open program and was easy to lose track of. 0.7.0 gives the app a real, persistent
notification-area icon (the small icon beside the clock). With "Closing the window keeps it
running in the notification area" on - the default - the X now hides the window entirely and
the tray icon is the way back: left click or double click restores the window, right click
opens a menu with "Show AM Downloader" and "Quit". If the icon could not be created, the old
taskbar-minimise behaviour is kept and the status bar says so.

The icon itself is new: `assets/amdl.ico`, a 16x16 and 32x32 pair written by a standard-library
script and embedded into the built exe files through PyInstaller's `--icon`, for the onedir and
portable builds alike. The tray shows the icon embedded in the running exe; when none is
available it falls back to the stock Windows application icon, and the tooltip and menu keep
working either way.

Completion and failure balloons now attach to the persistent icon. The old transient
message-only window remains only as a fallback, because a message-only window with no
persistent icon often fails to surface a balloon on modern Windows.

Start with Windows is unchanged - it has written a per-user Run key since 0.2.0, and the
Settings checkbox is the switch - but the `--minimized` flag its login entry passes now starts
the app hidden in the notification area instead of minimised to the taskbar, so a login launch
leaves nothing in the taskbar either. The icon also re-registers itself when Explorer restarts
the taskbar (the `TaskbarCreated` broadcast), so a shell restart does not lose it.

One defect was caught during development and fixed before release: the first version of the
tray passed the message-only-window parent as a handle truncated to 32 bits, which is invalid
on x64 (`CreateWindowExW` failed with error 1400), so `start()` quietly returned False and every
caller fell back to the taskbar. The handle is now passed sign-extended, and a Windows-only test
creates a real notification-area icon so this class of bug cannot hide behind a fake again.

## Unchanged

All of 0.6.6 - the portable self-updater's swap-start-confirm ordering - and everything before
it, including Start with Windows itself, which 0.7.0 did not extend: no new auto-start
mechanism was added, only the way its login launch presents the window.

## Known limits

- The notification-area icon is Windows-only. On a non-Windows platform no tray is created,
  `start()` returns False, and the app behaves exactly as it did before.
- Unsigned build: Windows SmartScreen warns once on first run.
- The extension is unpacked, not in a store: Chrome/Edge show the developer-mode notice.
- Cookies must be entered per host in Settings and are not imported from the browser; hosts with
  no profile send no Cookie header.
- Stream downloads concatenate; there is no remuxing, so a stream that needs muxing or
  decryption is refused rather than downloaded wrong.
- Checksum verification is opt-in: a download added without an expected SHA-256 is never
  checked, and no digest is ever fetched from a server.
- Deleting files from disk is permanent. There is no recycle bin and no undo.
