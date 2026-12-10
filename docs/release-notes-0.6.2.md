## Downloads

| File | What it is |
|---|---|
| **AMDownloader-Setup.exe** | Installer. Double-click: Start Menu and Desktop shortcuts, uninstall entry, CLI included. |
| **AMDownloader-portable.exe** | Portable, single file. Run from anywhere, including a USB stick. |
| **AMDownloader-setup.zip** | Manual/offline install: the app plus `install.ps1`, `uninstall.ps1`, `INSTALL.txt`. |
| **amdl-cli.exe** | Command-line version with JSON output, for scripts and AI agents. |
| **AMDownloader-browser-extension.zip** | Chrome / Edge / Brave extension for the IDM-style browser hand-off. |

Windows 10/11, 64-bit. No runtime dependencies. Free and open source, MIT.

## New in 0.6.2 - delete what you mean, and find it faster

The headline is the one thing a download manager had no business missing: deleting a download
used to forget the row and leave every byte on disk, with no path left in the app to reach the
file again. Remove now asks.

Select one row or twenty and press Remove (or the **Delete** key, or right-click, Remove). The
dialog says how many rows you picked and how many bytes are actually sitting on disk. An
**Also delete the files from disk** box is there, unchecked by default, and greyed out when there
is nothing to delete. Leave it alone and the behaviour is exactly what it always was: the rows go,
the files stay. Tick it and the finished file, the `.amdl-part` in-progress file, the stream
checkpoint and the `.stream` spool directory all go with them.

Only paths that belong to that download get touched, and they are read from the download's own
record, never from the interface. A directory found where a file should be is refused and
reported rather than removed, and the only folder ever deleted recursively is the engine's own
derived spool directory, so a destination folder you chose can never be wiped by mistake.
Removing a download that is still running stops its engine first and retries a handle that is
still open a handful of times, then reports the one file it could not remove instead of giving up
on the rest of the batch.

**Clear completed** does the same thing to every finished download at once, with the count in the
menu label. **Open file** launches a finished file directly; double-click still opens its folder.

## Sorting and filtering

Click any column heading to sort by it and click again to reverse. The active column carries one
arrow, and the sort is stable: rows with equal values keep a fixed order, so nothing jumps around
between the one-second refreshes.

A filter box above the table narrows the list as you type, matching against the file name, path,
host and URL, and it stacks on top of the category pane rather than replacing it. If nothing
matches, the table says so instead of sitting blank, and a Clear button brings everything back.

The window also remembers its size and position now, and reopens where you left it. A saved size
below the minimum, or a position that no longer lands on any monitor, is ignored rather than
trusted, so a stale setting cannot leave the window stranded off-screen.

## Fixed

Deleting a download used to leave its resume rows behind in the `segments` table forever; they
are now removed in the same transaction as the download record. The delete summary counted the
spool directory as a "file"; it says `item(s)` now.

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
