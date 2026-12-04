## Downloads

| File | What it is |
|---|---|
| **AMDownloader-Setup.exe** | Installer. Double-click: Start Menu and Desktop shortcuts, uninstall entry, CLI included. |
| **AMDownloader-portable.exe** | Portable, single file. Run from anywhere, including a USB stick. |
| **AMDownloader-setup.zip** | Manual/offline install: the app plus `install.ps1`, `uninstall.ps1`, `INSTALL.txt`. |
| **amdl-cli.exe** | Command-line version with JSON output, for scripts and AI agents. |
| **AMDownloader-browser-extension.zip** | Chrome / Edge / Brave extension for the IDM-style browser hand-off. |

Windows 10/11, 64-bit. No runtime dependencies. Free and open source, MIT.

## Fixed in 0.4.1

**The browser hand-off no longer cancels a download that already finished.** The extension asks the app to take over a download asynchronously. For a small file the browser copy could complete while that request was still in flight, and the old code then cancelled and erased it anyway: you got *Failed - Canceled* in the browser plus a duplicate in the app. The extension now re-reads the download state and only cancels and erases a download that is still running.

If you already loaded the 0.4.0 extension, replace the folder with the 0.4.1 `browser-extension` folder and click **Reload** on the extension card in `edge://extensions`.

## Tested before publishing

- 211 automated tests pass, including a new GUI suite that opens a real window, downloads a real file to `complete`, round-trips the Settings dialog, and confirms closing the window releases the browser API port.
- 300 concurrent browser-API requests: correct 200/400/404 codes, exactly 100 queued downloads, server still healthy afterwards.
- Extension logic exercised against mocked Chrome APIs: success, app offline, `blob:`/`data:`/localhost ignored, right-click menu, already-complete download, and 200 concurrent hand-offs.
- Built apps: `--smoke` exit 0; a 32 MiB download over 8 connections matched its SHA-256; the GUI accepted a hand-off through its API and completed a 6 MiB file.
- `AMDownloader-Setup.exe` upgraded an installed 0.4.0 to 0.4.1: binary, Apps entry and CLI all report 0.4.1.

## Known limits, unchanged

- The build is unsigned, so Windows SmartScreen warns once on first run.
- The extension is unpacked and not in a store; Chrome/Edge show the developer-mode notice.
- Cookies are not forwarded, so links that require a login session will not authenticate in the app.
- No referer is sent yet, so a few hosts that require one may still refuse the download.