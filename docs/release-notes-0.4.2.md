## Downloads

| File | What it is |
|---|---|
| **AMDownloader-Setup.exe** | Installer. Double-click: Start Menu and Desktop shortcuts, uninstall entry, CLI included. |
| **AMDownloader-portable.exe** | Portable, single file. Run from anywhere, including a USB stick. |
| **AMDownloader-setup.zip** | Manual/offline install: the app plus `install.ps1`, `uninstall.ps1`, `INSTALL.txt`. |
| **amdl-cli.exe** | Command-line version with JSON output, for scripts and AI agents. |
| **AMDownloader-browser-extension.zip** | Chrome / Edge / Brave extension for the IDM-style browser hand-off. |

Windows 10/11, 64-bit. No runtime dependencies. Free and open source, MIT.

## Fixed in 0.4.2

A reviewer pass over the 0.4.1 fix found a logic error in the cancel guard. 0.4.1 cancelled the browser download when the lookup said "not found"; it now cancels only when the lookup returns a download that is still `in_progress`. If the lookup fails, the browser copy is left alone. Nothing changes for the normal case: a running browser download is still cancelled and replaced by the app's download.

**If you loaded the 0.4.1 extension, replace the folder with the 0.4.2 `browser-extension` folder and click Reload in `edge://extensions`.** The pairing token is unchanged.

## Tested before publishing

- 211 automated tests pass, including the GUI suite that opens a real window and downloads a real file to `complete`.
- 300 concurrent browser-API requests return exact expected codes (200/400/401/404) and exactly 100 queued downloads.
- Extension logic against mocked Chrome APIs: success, app offline, `blob:`/`data:`/localhost ignored, right-click menu, already-complete download, download not found, and 200 concurrent hand-offs.
- Built apps: `--smoke` exit 0; a 32 MiB download over 8 connections matched its SHA-256; the GUI accepted a hand-off and completed a 6 MiB file; 50 concurrent hand-offs all completed with the app still running.
- `AMDownloader-Setup.exe` upgraded an installed 0.4.1 to 0.4.2 (binary, Apps entry, CLI).

## Known limits, unchanged

- Unsigned build: Windows SmartScreen warns once on first run.
- The extension is unpacked, not in a store: Chrome/Edge show the developer-mode notice.
- Cookies are not forwarded; links needing a login session will not authenticate in the app.
- No referer header yet; a few hosts that require one may still refuse the download.