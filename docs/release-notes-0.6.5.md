## Downloads

| File | What it is |
|---|---|
| **AMDownloader-Setup.exe** | Installer. Double-click: Start Menu and Desktop shortcuts, uninstall entry, CLI included. |
| **AMDownloader-portable.exe** | Portable, single file. Run from anywhere, including a USB stick. |
| **AMDownloader-setup.zip** | Manual/offline install: the app plus `install.ps1`, `uninstall.ps1`, `INSTALL.txt`. |
| **amdl-cli.exe** | Command-line version with JSON output, for scripts and AI agents. |
| **AMDownloader-browser-extension.zip** | Chrome / Edge / Brave extension for the IDM-style browser hand-off. |

Windows 10/11, 64-bit. No runtime dependencies. Free and open source, MIT.

## New in 0.6.5 - four ways a download could come out wrong

No new features. This release closes four defects where the app could finish, report success, and
still be wrong about the file on disk. Each one needed a specific situation to trigger, and each one
is now covered by a test that fails on the old code.

**Two same-named downloads could overwrite each other.** A destination name is now claimed *before*
the download starts writing, not guessed from what exists on disk at the moment it starts. Two URLs
that resolve to `video.mp4` in the same folder now become `video.mp4` and `video (1).mp4`, each with
its own `.amdl-part` working file. Before, both downloads picked the same final path and the same
part file - the final file does not exist yet while a download is running, so the existence check
both of them performed said the name was free - and the outcome was interleaved writes and one
download's bytes landing in the other's file.

**A resume could paste new bytes behind old ones.** Resume is now reused only when the remote
object's validator still matches the one saved with the part file - the ETag if the server sends
one, otherwise its `Last-Modified`. A server that serves a same-size replacement with only
`Last-Modified` used to resume silently: the old bytes stayed, the new bytes were appended, and the
result was reported as a completed download. A server that sends no validator at all now restarts
from byte 0 instead of guessing. The CLI resumes by the same rule and says so on stderr when it
refuses.

**A download on a SOCKS-only network failed before it started.** The metadata probe - the first
request, the one that decides the whole download - ran without the proxy settings and could pick up
one from the environment instead. It now uses the same proxy and credentials as the transfer. If you
configure a proxy in Settings, the probe goes through it.

**HTTP 416 could become a "successful" empty file.** A `416 Range Not Satisfiable` reply with no
usable `Content-Range` used to be turned into a size of zero, and a zero-byte file was committed as
complete and marked done. It is now an error. When the server does report a total, the download
falls back to a single full stream at that size. A genuinely empty resource (`Content-Range:
bytes */0`) still completes normally.

Also in this release, one tooling fix: `tools/verify_release.py` printed `CHECK` and exited 0, so a
release check that found a bad asset could still look green. It now exits non-zero when any asset is
not `OK` or when the published tag does not match the built version.

## Unchanged

All of 0.6.4 - right-click Remove acting on the whole selection - and everything before it: the
single-instance window raise, the mapped-then-minimised login start, the geometry guards, the
multi-select model, and the 0.6.2 cascade delete.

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
