# Status

AM Downloader is a Windows 10/11 download manager: it splits one file across several parallel
HTTP Range connections, writes them into a single preallocated file, and resumes interrupted
downloads. The download engine uses only the Python standard library, the GUI is tkinter/ttk,
and download state is SQLite. Version 0.6.6, released 2026-12-14, is complete: feature-complete
and frozen for its stated purpose, with no roadmap. That is an owner decision to stop
development, not a claim of zero defects. Residual risk is listed below as known limits,
verification debt and accepted risk.

## What works

- Segmented parallel HTTP Range downloads into one preallocated file.
- Resume after crash or restart with `If-Range`, restarting instead of appending when the remote file has changed, with download and segment state in SQLite.
- Queue with concurrency limit and scheduling.
- Proxy support for HTTP, HTTPS, SOCKS4, SOCKS4a and SOCKS5, configured in the GUI.
- HLS/DASH manifests downloaded and concatenated.
- Opt-in SHA-256 verification.
- IDM-style browser hand-off through an unpacked Chrome/Edge/Brave extension.
- Automatic updates.
- A CLI (`amdl`) with JSON output.
- Multi-select GUI with sortable and filterable columns; single-instance behaviour that raises the running window.

## Closed in the final two releases

These two releases closed the project.

0.6.5:

- Destination reservation: two same-named concurrent downloads can no longer share one output file and one `.amdl-part`.
- Resume identity generalised from ETag to `ETag or Last-Modified`, with a restart when no validator can be compared.
- The metadata probe now uses the configured proxy.
- HTTP 416 can no longer become a successful zero-byte file.
- `tools/verify_release.py` exits non-zero when an asset check fails or the tag does not match the built version.

0.6.6:

- The portable self-updater no longer deletes its rollback copy before the new build has been seen running; a build that cannot start is rolled back and relaunched.
- The installed layout was never affected by that defect: it updates through `install.ps1`, which swaps directories with its own rollback.

## Known limits

These are product scope, not defects.

- The build is unsigned, so Windows SmartScreen warns once on first run.
- The browser extension is unpacked, not published to a store, so Chrome/Edge show the developer-mode notice.
- Cookies are entered per host in Settings and are not imported from the browser; hosts with no profile send no Cookie header.
- Stream downloads are concatenated; there is no remuxing, so a stream needing muxing or decryption is refused instead of downloaded wrong.
- Checksum verification is opt-in: a download added without an expected SHA-256 is never checked, and no digest is fetched from a server.
- Deleting files from disk is permanent: no recycle bin, no undo.

## Verification debt

Each item has automated coverage for its logic but has not been exercised end to end by a human.

- A real download through a SOCKS5 proxy: not exercised end to end by a human.
- A real browser hand-off from the loaded extension: not exercised end to end by a human.
- A download from a live CDN using a real `.m3u8` VOD URL, with the result played back: not exercised end to end by a human.
- Delete-with-files on a genuinely locked file: not exercised end to end by a human.
- A manual delete through a live window: not exercised end to end by a human.
- `tools/verify_release.py` has never had a clean run on the development host: that host's DNS resolves `github.com` to an address that black-holes, so the script's download-URL probes cannot pass. Release assets were verified instead through `api.github.com`: the release is latest, not draft, not prerelease, and all five asset sizes match the build output.

## Accepted risk

Each item below was reviewed and none has a demonstrated failure or an observed trigger. All are deliberately not fixed.

- Deleting a download while its writer may still hold the file: no reproducer exists, so the behaviour is unverified either way.
- The uninstaller removes the "Apps & features" entry before the program folder, always prints success, and leaves the per-user autostart value behind.
- A chunked 206 response is rejected because an exact `Content-Length` is required, so a server that chunk-encodes a range reply fails that request.
- Publishing creates the GitHub release as non-draft before uploads begin, so a failed upload leaves a visible incomplete release.
- Opening a database written by a newer schema writes `PRAGMA user_version` back to the current value.
- The release build stages `uninstall.ps1` with errors suppressed, and its archive check does not verify that file.

## How this state was verified

At the 0.6.6 release the automated suites were green: 769 tests in `tests/` (2 skipped by
design, covering Windows-only paths), 151 GUI tests in `tests/gui/`, and a small Node test
file for the browser extension. A scan of both suite runs found zero Tk thread errors. Each
of the last two releases ran build, smoke, publish, install and a relaunch check. Because of
the DNS problem recorded under Verification debt, release asset integrity was confirmed
through the GitHub API instead of `tools/verify_release.py`.
