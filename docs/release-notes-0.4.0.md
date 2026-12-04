## Downloads

| File | What it is |
|---|---|
| **AMDownloader-Setup.exe** | Installer. Double-click: Start Menu and Desktop shortcuts, uninstall entry, CLI included. |
| **AMDownloader-portable.exe** | Portable, single file. Run from anywhere, including a USB stick. |
| **AMDownloader-setup.zip** | Manual/offline install: the app plus `install.ps1`, `uninstall.ps1`, `INSTALL.txt`. |
| **amdl-cli.exe** | Command-line version with JSON output, for scripts and AI agents. |
| **AMDownloader-browser-extension.zip** | Chrome / Edge / Brave extension for the IDM-style browser hand-off. |

Windows 10/11, 64-bit. No runtime dependencies. Free and open source, MIT.

## New in 0.4.0 — browser hand-off, like IDM

The app now accepts downloads from the browser. It listens on `127.0.0.1` only, behind a pairing
token, and refuses every request without it.

1. AM Downloader → **Settings** → tick *Accept downloads from the browser extension*, then **Copy**
   the pairing token.
2. `chrome://extensions` (or `edge://extensions`) → **Developer mode** → **Load unpacked** → select
   the unpacked `AMDownloader-browser-extension` folder.
3. Extension **Options** → paste the token → **Save**. It reports *Paired with AM Downloader 0.4.0*.
4. Right-click any link → **Download with AM Downloader**, or let it take over downloads started in
   the browser.

Honest limits, all documented in `browser-extension/README.md`: the extension is unpacked (not in
any store, so Chrome shows the usual developer-mode notice), Chrome/Edge/Brave only, `http`/`https`
only, and your cookies are **not** forwarded — sites that need a login session will not
authenticate in the app. That last one is deliberate.

## Also in this release

- `scripts/build_release.ps1` builds and smoke-tests every artifact in one command.
- `scripts/bump_version.py` keeps the five copies of the version number in sync.
- Release asset names are fixed and the README links point at `/releases/latest/download/`, so the
  download table no longer rots at each version.

## Upgrade

Run **AMDownloader-Setup.exe** over an existing install; settings and download history are kept.
The portable build needs no installation — replace the old exe.

**Verified before publishing:** 207 tests pass; onedir and portable `--smoke` exit 0; a 32 MiB
download over 8 connections completed byte-identical (SHA-256 match); the packaged app served
`/ping`, `/pair` and `/add` and completed the queued file; `Setup.exe` upgraded an installed 0.3.0
to 0.4.0 with the Apps entry, CLI and launch all correct.
