## Downloads

| File | What it is |
|---|---|
| **AMDownloader-Setup.exe** | Installer. Double-click: Start Menu and Desktop shortcuts, uninstall entry, CLI included. |
| **AMDownloader-portable.exe** | Portable, single file. Run from anywhere, including a USB stick. |
| **AMDownloader-setup.zip** | Manual/offline install: the app plus `install.ps1`, `uninstall.ps1`, `INSTALL.txt`. |
| **amdl-cli.exe** | Command-line version with JSON output, for scripts and AI agents. |
| **AMDownloader-browser-extension.zip** | Chrome / Edge / Brave extension for the IDM-style browser hand-off. |

Windows 10/11, 64-bit. No runtime dependencies. Free and open source, MIT.

## New in 0.6.6 - a failed update can no longer brick a portable install

Portable builds update themselves: the running exe is moved aside as `.old`, the download is moved
into place, and the new build is started. That sequence had the rollback copy deleted *before* the
new exe was ever launched. If the download could not start - truncated, wrong architecture, a bad
onefile extract - the recovery branch found nothing to restore and relaunched the broken file. You
were left with an exe that does nothing and no `.old` beside it to rename back.

The order is now: swap, start the new build with its process id captured, wait 1.5 s and confirm it
is still alive, and only then delete the previous exe. A build that cannot start throws before the
rollback copy is gone, so the previous build is moved back into place and relaunched, and the update
log records the failure with the reason. Two tests cover it, one of which runs the generated
PowerShell helper for real against an unstartable download and checks that the original exe comes
back byte for byte.

The installed layout was never affected: it updates by running `install.ps1`, which stages the new
build in a sibling folder and swaps directories, with its own rollback. Only the portable
single-exe path had this ordering problem.

## Unchanged

All of 0.6.5 - destination reservations, validator-based resume, the proxy-aware probe, 416
handling, and the `verify_release.py` exit codes - and everything before it.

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
