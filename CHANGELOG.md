# Changelog

All notable changes to AM Downloader. Version numbers follow semver.

## 0.6.6 - 2026-12-14

### Fixed
- **A failed portable auto-update can no longer leave you without a working exe.** The portable
  updater moved the running exe aside, put the download in place, deleted the old copy, and only
  then started the new build - so a download that could not launch (truncated file, wrong
  architecture, a bad onefile extract) left nothing to roll back to, and the "restore" step
  relaunched the broken file. The order is now: swap, start the new build, confirm it is still
  alive 1.5 s later, and only then delete the previous exe. If it cannot start, the previous build
  is put back and relaunched, and the update log records the failure. The installed layout already
  swapped through `install.ps1` and was not affected.
- Covered by two tests, one of which runs the generated PowerShell helper for real against an
  unstartable download and checks that the original exe is restored byte for byte.

### Tests
- `tests/unit/test_update.py`: `test_portable_swap_keeps_old_until_new_build_is_running` (ordering),
  `test_portable_swap_restores_old_exe_when_new_build_cannot_start` (real PowerShell, SHA-256
  compared). Full suite 769.

## 0.6.5 - 2026-12-14

### Fixed
- **Two downloads with the same name can no longer overwrite each other.** Destination names
  are now claimed before a download starts writing, so a second download of the same filename
  into the same folder becomes `name (1).ext` instead of sharing the first one's output and
  its `.amdl-part` working file. Previously only the *final* file was checked for existence,
  and during a download only the part file exists - so both downloads picked the same path.
- **Resume can no longer paste new bytes behind old ones.** A resume is reused only when the
  remote object's validator (ETag, or `Last-Modified` when there is no ETag) still matches the
  one saved with the part file. A same-size replacement on a server that sends only
  `Last-Modified` used to resume silently and produce a mixed file reported as successful; a
  server that sends no validator at all now restarts from byte 0 rather than guessing.
- **The first request now uses the configured proxy.** The metadata probe that decides the
  whole download ran without the proxy settings and could resolve one from the environment,
  so on a SOCKS-only network a download failed before it started.
- **HTTP 416 can no longer become a successful empty file.** A `416 Range Not Satisfiable`
  with no usable `Content-Range` is now an error; with a real total the download falls back to
  a single full stream at that size. A genuinely empty resource (`bytes */0`) still completes.
- **The CLI resumes by the same rule** (`ETag` or `Last-Modified`), and refuses a resume it
  cannot validate instead of silently restarting.

### Tooling
- `tools/verify_release.py` now exits non-zero when any asset is not `OK` or when the published
  tag does not match the built version. Previously it printed `CHECK` and exited 0.

## 0.6.4 - 2026-12-14

### Fixed
- **Right-click Remove now removes the whole selection.** Selecting several rows and choosing
  Remove from the right-click menu used to remove only the row you right-clicked, silently
  ignoring the rest of the selection, while the toolbar button and the Delete key removed them
  all. The menu item now acts on the same set as the toolbar, and its label says how many rows
  it will remove, e.g. `Remove (3)`.

## 0.6.3 - 2026-12-11

### Fixed
- **The window can no longer be lost.** Starting AM Downloader while it is already running
  (Start Menu, desktop shortcut, the login entry firing again) no longer starts a second process
  whose window you cannot find: the second launch now restores and foregrounds the running window
  and exits. If the running instance's window cannot be raised within a few seconds, the launch
  falls back to a normal start rather than exiting silently, so a launch always produces a
  visible window.
- **A minimised start maps the window before minimising it.** The login entry starts with
  `--minimized`, and the old code minimised a window that had never been mapped. The window is
  now mapped first, establishing its normal size and taskbar button, and only then minimised.
- **A degenerate geometry is no longer saved.** Closing or restarting from a minimised window
  used to persist `1x1+0+0`, because that is what a minimised Tk window reports as its geometry.
  Geometry is now saved only from a normal, restored window whose size meets the minimums.
- **The fallback launch position is explicit.** When no usable stored geometry exists, the window
  now opens centred on the primary screen at a reachable position instead of letting the window
  manager choose one.

## 0.6.2 - 2026-12-10

### Added
- **Delete from the list, or from the disk as well.** Remove now opens a dialog for one row or
  many, showing how many rows are selected and how many bytes are actually on disk. An "Also
  delete the files from disk" box starts unchecked and is disabled when there is nothing to
  delete. Ticked, it removes the finished file, the `.amdl-part` in-progress file, the stream
  checkpoint and the `.stream` spool directory. Unticked, nothing on disk is touched, exactly as
  before.
- **The Delete key.** Press Delete on the table to open the same dialog. Toolbar, right-click
  Remove and the keyboard all go through it.
- **Clear completed.** A row-menu action that removes every finished download at once, showing
  the count in the menu label. It follows the same dialog, so files stay on disk unless you say
  otherwise.
- **Open file.** A row-menu action on a finished download that launches the file itself, next to
  the existing double-click, which still opens the containing folder.
- **Click-to-sort columns.** Click any heading to sort by it, click again to reverse; the active
  column shows a single arrow. Sorting is stable, so a row never moves between two refreshes
  when the sort values are equal.
- **Filter box.** A text box above the table narrows the list as you type, matching the name,
  path, host or URL case-insensitively, combined with the category pane. Clearing it restores
  everything, and a filter that matches nothing says so instead of showing an empty table.
- **Remembered window size and position.** The window reopens where you left it. A saved size
  below the minimum, or a position that is no longer on any screen, is ignored so a stale value
  can never hide the window.

### Fixed
- **Orphaned segment rows.** Deleting a download left its resume rows in the `segments` table
  forever. They are now deleted in the same transaction as the download record. Existing
  databases are not touched; only new deletions are cascade-clean.
- **Deletion while a download is running.** Removing an active download stops its engine first
  and retries a file handle that is still open a bounded number of times, so a running download
  is deleted instead of half-deleted. A single file that cannot be removed is reported per file
  and never aborts the rest of the batch.
- **Deletion is bounded to the download's own paths.** Only paths read from that download's
  database record can be deleted. A directory found at a file slot is refused and reported, and
  the only directory ever removed recursively is the engine's own derived `.stream` spool
  directory, so a folder you chose as a destination cannot be wiped.
- The delete summary counts `item(s)` rather than `file(s)`, because the spool directory is one
  of them.

## 0.6.1 — 2026-12-10

### Added
- **Download speed limit in Settings.** Cap the total rate in kB/s (0 means unlimited). The limit
  applies to every download, segmented and single-stream, and is stored in the engine as bytes per
  second. A hand-edited or corrupt value is clamped back into range on load.
- **Finish notifications.** When a download completes or fails, play the Windows notification sound
  and show a tray balloon naming the file and its size. Turn this off in Settings if you prefer
  silence.
- **When the queue finishes.** Choose what happens once every queued download has drained: nothing,
  put the PC to sleep, shut it down (with a 30 second grace period), or quit the app. The action
  runs only when the queue empties — never for a queue that was already idle at launch.
- **Batch URL paste.** Tick "Multiple URLs (one per line)" in the Add download dialog and paste a
  whole list: each valid line is queued in order, blank lines are ignored, bad lines are reported,
  and batches over 200 URLs are truncated with a note. One summary line says what was added and
  what was skipped.
- **Duplicate URLs are visible.** Adding a URL that is already queued, downloading, or paused now
  selects that row and says so in the status bar instead of silently ignoring the request.
- **Queue control from the row menu.** Right-click any row: Start now jumps a queued or paused
  download to the front of the queue (pausing the newest active download when the slots are full),
  and Move up / Move down reorder queued items. Actions that do not apply to the row are greyed
  out and inert.
- **Retry now.** A failed or canceled download can be re-queued from the row menu; the old error
  is cleared when it goes back into the queue.
- **Visible failure reason.** Right-click → Show error on a failed row selects it, fills the
  details pane, and prints the reason in the status bar. Failure messages are scrubbed of the
  proxy password before they are stored or displayed.
- **Per-host request profiles.** Settings can store a referer, user agent and cookies for a host;
  a domain profile also matches its subdomains (the longest matching suffix wins). Downloads and
  the initial probe send the profile headers automatically. Cookie strings are DPAPI-encrypted in
  the settings file — never plaintext on disk — and masked in the dialog.
- **Auto-organise downloads.** A Settings checkbox sorts new downloads into `Video`, `Audio`,
  `Archives`, `Documents`, `Programs` or `Other` subfolders of the chosen folder, decided once by
  the final file's extension; in-flight and resumed downloads never move.
- **Start-at scheduling.** The Add dialog accepts a start time (`YYYY-MM-DD HH:MM` or `HH:MM`);
  a queued download waits until then without holding a slot, its row shows "Queued (starts ...)"
  and Start now overrides it. The schedule is stored with the download, so restarting the app
  restores waiting items with their start times still in force; Start now clears the stored value
  as well, so a jump-to-front never re-arms after a restart.
- **Segment progress for HLS/DASH streams.** Video/audio stream downloads show `12/48 segments`
  beside the percentage in the row and the details pane, so an unknown total size no longer means
  no visible progress.
- **HLS and DASH stream downloads.** Point the app at an `.m3u8` playlist or a `.mpd` manifest and
  it fetches the segments in parallel into a single file: `.ts` for HLS (and DASH MPEG-TS), `.mp4`
  for DASH fragmented-MP4. Encrypted (AES-128) streams, live broadcasts, and anything that would
  need audio/video muxing are refused with a plain sentence rather than written out broken.
- **Optional SHA-256 verification.** The Add dialog takes an expected SHA-256 — a bare digest, a
  `sha256:` tag, or a whole `sha256sum` line, all normalised to the same form. When a download that
  carries one finishes, the file is hashed and compared: a match completes it, a mismatch marks the
  download failed and names the expected and actual digests, **without deleting the file** — you
  decide what to do with a file that hashed wrong. The details pane shows the expected value with a
  **Copy SHA-256** button that computes the real digest of the finished file off the UI thread.
- **Extension capture rules.** The browser extension now runs in one of three modes: take every
  download, apply per-type rules, or off. In per-type mode you choose take, ask, or leave it to the
  browser for each file extension, and any type you have not listed is left to the browser. An
  extension that was never configured behaves exactly as it did before.

## 0.6.0 — 2026-12-09

### Added
- **Real proxy configuration in Settings.** Choose Automatic (system/environment), No proxy, or
  Manual with a proxy type, host, port, and an optional username and password.
- **HTTP, HTTPS, SOCKS4, SOCKS4a and SOCKS5 proxy types.** HTTPS means TLS to the proxy itself.
  SOCKS4a and SOCKS5 resolve the destination hostname at the proxy (remote DNS), so a hostname
  that only resolves through the proxy works.
- **Proxy authentication where the proxy asks for it.** HTTP Basic for HTTP and HTTPS proxies,
  RFC 1929 username/password for SOCKS5. SOCKS4 has no password, only a user id, so only the
  username is sent there.
- **One setting for everything.** The proxy applies to downloads and to the built-in updater —
  segmented transfers, probes, the single-stream path and update checks all honour it. There is
  no separate update-proxy setting to keep in sync.
- **The proxy password is encrypted at rest with Windows DPAPI, per user.** `config.json` does
  not contain it in readable form, and it never appears in messages, the status bar or the
  update log; the type, host, port and username are.
- **Test connection button** in Settings connects to the proxy and reports reachable or the
  reason it is not, without revealing the password.
- Default ports: 8080 for HTTP and HTTPS proxies, 1080 for SOCKS.

### Notes
- Automatic means what it did before: `HTTP_PROXY`/`HTTPS_PROXY`/`all_proxy` environment
  variables, then the Windows system proxy, then direct. An explicitly configured SOCKS proxy is
  used as the only route — the app does not silently fall back to a direct connection behind it,
  because that would defeat the point of configuring it. An explicit HTTP proxy keeps its direct
  fallback.
- The settings file gains an encrypted password field. An older build opened with the same
  config ignores that field; there is nothing to migrate by hand.

## 0.5.2 — 2026-12-09

### Added
- **Update route fallback.** The updater resolves its route in order — explicit setting,
  environment, the Windows system proxy, then direct — and retries the alternative when the
  chosen route fails. Settings has a new **Update proxy** field: blank means automatic, the word
  `direct` means never proxy, or an explicit `http://host:port`.
- **Automatic background update.** The update downloads at startup with progress in the status
  bar. A new **Install automatically** setting (off by default) decides what follows: off asks
  once to restart, on restarts and installs by itself. The install is deferred while any
  download is active, so it never interrupts a transfer.
- **Staged install with rollback.** The new build is staged and swapped, and the previous build
  is restored if anything fails. Every step is transcribed to
  `%LOCALAPPDATA%\AMDownloader\update.log`.

### Fixed
- **The self-updater is rewritten.** The old one was a single request with one 60 s timeout, no
  retry and no proxy, so it failed with WinError 10060 on networks where the release CDN is
  blocked. It now uses a short connect timeout with fail-over, a separate per-read stall
  timeout, exponential backoff with a bounded attempt budget, HTTP Range resume, and
  Content-Length verification of the finished file.
- Update failures show a plain sentence instead of a raw Python exception, and the update
  window has a **Download manually** button that opens the release page.
- The update window no longer freezes the app during the download: it shows a progress bar and
  a cancel button.

### Notes
- Versions before 0.5.2 cannot install this update themselves — their updater is the one being
  replaced — so 0.5.2 must be installed once by hand. Every update after that happens in the
  app.

## 0.5.1 — 2026-12-09

### Added
- **Multi-row selection with batch actions.** Select several downloads (Ctrl+click, Shift+click,
  or Ctrl+A for the visible rows) and Pause, Resume or Remove them together. A batch Remove asks
  for confirmation first and never touches files already on disk; the single-row path is unchanged.
- **Category sidebar** on the left: All, Active, Queued, Paused, Completed and Failed, each with a
  live count that updates on every refresh. It only filters the table and never commands the engine.
- **Connections default raised from 8 to 64** per download (`max_conns`). The automatic tuner still
  decides how many connections a download actually uses, so a server that gains nothing from more
  is not flooded.

### Fixed
- Hardened controller and download lifecycle handling, including cleanup and cancellation paths.
- Hardened HTTP connection handling: socket ownership and abort in `httpc`, and server-side
  request-body framing in `local_api`.
- Made GUI teardown more reliable by draining scheduled work and stopping background UI updates.
- **A connection dropped mid-body now resumes** from the bytes already on disk instead of failing
  after a fixed number of reconnects; a genuinely stuck connection still fails fast.

## 0.5.0 — 2026-12-04

### Added
- **`Referer` is forwarded end to end.** The extension sends the page URL (the download's referrer
  on intercept, the clicked page on the context menu), `/add` accepts it, the controller stores it
  in the existing `referer` column and sends it on both the probe and every worker request. Many
  CDNs and file hosts answer 403 to a hotlinked request without it.
- `docs/adr/0001-extension-app-boundary.md` records what each side owns and why cookies are still
  not forwarded.
- Tests: referer forwarding at the API callback, a full download through `controller.add(referer=)`
  that asserts the server received `Referer`, and the same through the real `/add` endpoint.

## 0.4.2 — 2026-12-04

### Fixed
- **The cancel guard no longer treats a missing download as an in-progress one.** 0.4.1 wrote
  `active = !found.length || found[0].state === "in_progress"`, so a download that had already
  disappeared from the list still triggered a cancel and erase attempt. It now requires a found
  entry in `in_progress`; a failed state lookup leaves the browser copy alone. Found by the critic
  pass on the 0.4.1 diff.
- The brute harness now covers the "download not found" case as well as the already-complete case.

## 0.4.1 — 2026-12-04

### Fixed
- **Browser hand-off no longer cancels a download that already finished.** The extension POSTs to
  the app asynchronously, so a small file could complete while the request was in flight; the old
  code then cancelled and erased the browser copy anyway, leaving *Failed - Canceled* plus a
  duplicate. It now re-reads the download state and only cancels/erases one that is still running.

### Added
- GUI integration tests (`tests/gui/test_main_window.py`): a real `Tk` window shows a real
  download reaching `complete`, the Settings dialog round-trips its fields, the browser API is
  served through the window, and closing the window releases the API port (checked by a connect
  attempt, because Windows `SO_REUSEADDR` can bind an in-use port and pass falsely).
- `scripts/brute_local_api.py`: 300 concurrent mixed requests (valid, bad token, malformed,
  unknown endpoint) against the hand-off API.
- `scripts/brute_extension.js`: drives the real `background.js` against mocked Chrome APIs —
  success, app-offline, non-http URLs, context menu, an already-complete download, and 200
  concurrent hand-offs.

## 0.4.0 — 2026-12-04

### Added
- **Browser hand-off, like IDM.** The app now listens on `127.0.0.1` behind a pairing token and
  accepts downloads from a Chrome/Edge/Brave extension: right-click *Download with AM Downloader*,
  or let it take over browser downloads. Settings shows the token and can close the port.
- `scripts/bump_version.py` so the five copies of the version number cannot drift.

### Notes
- The extension is unpacked (not in any store) and does not forward cookies, so sites that need a
  login session will not authenticate in the app. Both limits are documented in
  `browser-extension/README.md`.
- Loopback only, token required on every request except `/ping`.

## 0.3.0 — 2026-12-04

### Added
- **In-app updates**: the app checks GitHub once at launch (silently) and from the **Update**
  button. When a newer release exists it offers "Download and install", which fetches the
  right artifact for your shape (portable exe or setup zip), closes, swaps the files via a
  short helper script that waits for the process to exit, and restarts.
- **Single-file installer**: `AMDownloader-Setup-0.3.0.exe` bundles the app and installs it
  on double-click — no PowerShell knowledge, no unzipping.

### Notes
- The update check uses the public GitHub API, needs no token, and fails silently when
  offline. The update download is unsigned like the app, so SmartScreen may warn on the
  first launch of a freshly installed version.

## 0.2.0 — 2026-12-04

Second public build. The download engine is unchanged in how it writes bytes; what changed is
what the app tells you and what it does around the edges.

### Added
- **About window** (toolbar): author, country, version, GitHub link, licence.
- **Start with Windows**, via a per-user Run key (no admin). Starts minimised. If Windows
  refuses the registry write, the setting reverts and says so.
- **Close keeps running**: the window's X minimises to the taskbar and downloads continue.
  `Quit` is the real exit.
- **Clipboard watching** now actually works: copying an http(s) link opens the Add dialog
  pre-filled. The setting existed in 0.1.0 but nothing read it.
- **Live `Conns` column** (`active/configured`) and a connection total in the status bar.
- **Auto connection tuning**: starts at 8, tries more while speed is at its best, undoes the
  growth and lowers the ceiling if the extra connections do not buy at least 2% throughput.
- **Auto theme**: follows the Windows light/dark app setting, re-applied while running.
- **Matte light and dark palettes**; dialogs and the title bar are themed too.
- **CLI `amdl`**: `--json` (one object on stdout), `--json-progress`, exit codes
  `0/1/2/130`, `--conns` up to 999, `--no-auto`.
- **Per-user installer** (`install.ps1`) and `INSTALL.txt` for end users; the release zip
  ships the GUI, `amdl.exe` and the uninstaller.

### Fixed
- `config.json` with a UTF-8 BOM (Notepad/PowerShell) made every setting silently fall back
  to defaults — including resetting the theme and the connection limit.
- Packaging: `--windowed` builds have `sys.stdout = None`, which crashed the GUI at startup
  and the CLI on its first print.
- `DownloadResult.fetched_bytes` was always 0 (counters read after the workers were dropped).
- A 429 on the initial HEAD probe killed the download instead of being retried.
- Auto-tuning never added connections: it required throughput to exceed its own best before
  growing, which cannot happen. Measured on a throttled 48 MiB file: 8 workers / 38.5 s
  before, 31 workers / 11.1 s after.
- With `theme: auto` on a dark Windows, row text used the light palette — dark-on-dark,
  unreadable.
- Fold-back could abandon bytes while every invariant still reported "complete".
- Resume wrote two content generations into one file when the resource changed mid-download.
- Redirects forwarded `Authorization` and `Cookie` to a different host.
- Filenames derived from `Content-Disposition` could escape the download directory.

### Known limitations
- No torrent or magnet support (out of scope for v1/v2; see README).
- No browser download interception; there is no supported Windows API for it. Clipboard
  watching and the CLI are the supported paths.
- The build is unsigned, so SmartScreen warns on first run.
- Windows-only.

## 0.1.0 — 2026-12-04

First build: segmented multi-connection engine, crash-safe resume, tkinter GUI, PyInstaller
packaging.
