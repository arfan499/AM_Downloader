## Downloads

| File | What it is |
|---|---|
| **AMDownloader-Setup.exe** | Installer. Double-click: Start Menu and Desktop shortcuts, uninstall entry, CLI included. |
| **AMDownloader-portable.exe** | Portable, single file. Run from anywhere, including a USB stick. |
| **AMDownloader-setup.zip** | Manual/offline install: the app plus `install.ps1`, `uninstall.ps1`, `INSTALL.txt`. |
| **amdl-cli.exe** | Command-line version with JSON output, for scripts and AI agents. |
| **AMDownloader-browser-extension.zip** | Chrome / Edge / Brave extension for the IDM-style browser hand-off. |

Windows 10/11, 64-bit. No runtime dependencies. Free and open source, MIT.

## New in 0.6.1 — parallel stream downloads and a faster queue

The flagship is stream downloading. A finished (VOD) HLS playlist (`.m3u8`) or DASH manifest
(`.mpd`) URL is detected by suffix or content type, its media segments are fetched in parallel,
and the result lands as one file: a concatenated `.ts` for HLS and DASH carrying MPEG-TS, a
concatenated `.mp4` for DASH with an init segment plus fMP4 media segments. There is no remuxing
and no ffmpeg; anything the engine cannot honestly write as one file is refused with a short
message rather than written as a broken one. Refused cases include encrypted HLS (AES-128 and
SAMPLE-AES: "This stream is encrypted (AES-128); AM Downloader cannot decrypt it."), live
playlists ("This is a live stream; only finished (VOD) streams are supported."), and DASH that
needs audio/video muxing ("This stream needs audio/video muxing, which requires external
tools."). Progress for stream downloads shows segment counts, so `12/48 segments` appears beside
the percentage in the row and the details pane even when the total size is unknown.

The queue gained the controls a download manager needs. Right-click any row: **Start now** jumps
a queued or paused download to the front of the queue (pausing the newest active download when
the slots are full), **Move up** and **Move down** reorder queued items, and **Retry now**
re-queues a failed or canceled download with its old error cleared. Actions that do not apply to
the selected row are greyed out. The Add dialog accepts a batch: tick "Add several URLs (one per
line)", paste a list, and each valid line becomes its own download in order. Blank lines are
ignored, bad lines are reported, batches over 200 URLs are truncated with a note, and one
summary line says what was added and what was skipped. Adding a URL that is already queued,
downloading or paused now selects that row and says so in the status bar instead of silently
ignoring the request.

A failed row can explain itself: right-click, Show error selects it, fills the details pane and
prints the reason in the status bar. Failure messages are scrubbed of the proxy password before
they are stored or displayed.

## Speed limits, notifications, and what happens when the queue drains

Settings has a download speed limit in kB/s (0 means unlimited). It applies to every download,
segmented and single-stream, and a hand-edited or corrupt value is clamped back into range on
load. When a download completes or fails, the app plays the Windows notification sound and shows
a tray balloon naming the file and its size; turn it off in Settings if you prefer silence.

"When the queue finishes" chooses what happens once every queued download has drained: nothing,
put the PC to sleep, shut it down (with a 30 second grace period you can cancel), or quit the
app. The action runs only when the queue empties, never for a queue that was already idle at
launch.

## Per-host request profiles

Settings can store a referer, user agent and cookies for a host. A domain profile also matches
its subdomains, and the longest matching suffix wins. Downloads and the initial probe send the
profile headers automatically. Cookies are typed by you per host in Settings; they are not
imported from the browser. Cookie strings are DPAPI-encrypted in the settings file, so they are
never plaintext on disk, and the dialog masks them behind a Show/Hide toggle.

## Tidier folders and scheduled starts

A Settings checkbox sorts new downloads into `Video`, `Audio`, `Archives`, `Documents`,
`Programs` or `Other` subfolders of the chosen folder, decided once by the final file's
extension. In-flight and resumed downloads never move. The Add dialog also accepts a start time
(`YYYY-MM-DD HH:MM`, or `HH:MM` for today): a queued download waits until then without holding a
slot, its row shows "Queued (starts ...)", and Start now overrides it. The start time is stored
with the download, so waiting items keep their start times across an app restart; Start now
clears the stored value, so a jump-to-front does not re-arm after a restart.

## Browser extension: capture rules

The extension moves from one on/off switch to three modes: **Take all** (every download goes to
the app), **Use the rules below** (one rule per file type: take, ask, or leave it to the
browser), and **Off**. The shipped rules take archives (`.zip .exe .msi .iso .7z .rar`) and ask
for media and PDFs (`.mp4 .mkv .mp3 .pdf`). Unlisted file types stay in the browser, and an
"ask" rule falls back to "take" where the browser offers no way to ask, so a file is never lost.
The right-click "send to AM Downloader" item ignores the rules.

## Notes

- The extension keeps its old `intercept` setting working: turning interception off before the
  update stays off after it.

## Checksum verification

The Add dialog takes an optional expected SHA-256. A bare digest, a `sha256:` tag, or a whole
`sha256sum` output line all work; they are normalised to the same form before being stored.

When a download that carries an expected digest finishes, the file is hashed and compared: a
match completes it, a mismatch marks the download failed and names the expected and actual
digests. A mismatch never deletes the file — you decide what to do with a file that hashed
wrong.

The details pane shows the expected value with a **Copy SHA-256** button that computes the real
digest of the finished file in the background, off the UI thread.

## Known limits, unchanged

- Unsigned build: Windows SmartScreen warns once on first run.
- The extension is unpacked, not in a store: Chrome/Edge show the developer-mode notice.
- Cookies must be entered per host in Settings and are not imported from the browser; hosts with
  no profile send no Cookie header.
- Stream downloads concatenate; there is no remuxing, so a stream that needs muxing or
  decryption is refused rather than downloaded wrong.
- Checksum verification is opt-in: a download added without an expected SHA-256 is never
  checked, and no digest is ever fetched from a server.
