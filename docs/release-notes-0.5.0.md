## Downloads

| File | What it is |
|---|---|
| **AMDownloader-Setup.exe** | Installer. Double-click: Start Menu and Desktop shortcuts, uninstall entry, CLI included. |
| **AMDownloader-portable.exe** | Portable, single file. Run from anywhere, including a USB stick. |
| **AMDownloader-setup.zip** | Manual/offline install: the app plus `install.ps1`, `uninstall.ps1`, `INSTALL.txt`. |
| **amdl-cli.exe** | Command-line version with JSON output, for scripts and AI agents. |
| **AMDownloader-browser-extension.zip** | Chrome / Edge / Brave extension for the IDM-style browser hand-off. |

Windows 10/11, 64-bit. No runtime dependencies. Free and open source, MIT.

## New in 0.5.0 — Referer forwarding

Many file hosts and CDNs refuse a download that arrives without a `Referer`, which is why some browser hand-offs failed even when the link itself was fine. The extension now sends the page URL, the app stores it, and both the metadata probe and every segment request carry it.

- Download intercepted in the browser: the download's own referrer is used.
- Right-click "Download with AM Downloader": the page you clicked on is used.

**If you already loaded the extension, replace the folder with the 0.5.0 `browser-extension` folder and click Reload in `edge://extensions`.** The pairing token is unchanged.

## Also in 0.5.0

- `docs/adr/0001-extension-app-boundary.md` records what the extension owns versus the app, and why cookies are deliberately still not forwarded.
- New tests: the API forwards a referer to the callback; a download started with a referer completes and the server confirms it received the header; the same through the real `/add` endpoint.

## Tested before publishing

- 214 automated tests pass, including six GUI tests against a real window.
- 300 concurrent browser-API requests return the exact expected status codes and queue exactly 100 downloads.
- Extension logic against mocked Chrome APIs: success, offline, non-http URLs ignored, context menu, already-complete, not-found, referer forwarding, and 200 concurrent hand-offs.
- Built apps: `--smoke` exit 0; a 32 MiB download over 8 connections matched its SHA-256; the GUI accepted a hand-off with a referer and stored it; 50 concurrent hand-offs all completed with the app still running.
- `AMDownloader-Setup.exe` upgraded an installed 0.4.2 to 0.5.0 (binary, Apps entry, CLI).

## Known limits, unchanged

- Unsigned build: Windows SmartScreen warns once on first run.
- The extension is unpacked, not in a store: Chrome/Edge show the developer-mode notice.
- Cookies are not forwarded; links needing a login session will not authenticate in the app. The referer helps many hosts but does not replace a session.