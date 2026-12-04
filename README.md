# AM Downloader

AM Downloader is a free, open-source download manager for Windows 10 and 11 that splits one file across several parallel HTTP Range connections, writes the pieces into a single preallocated file, and resumes after a crash.

## Download

Latest release: **https://github.com/arfan499/AM_Downloader/releases/latest**

| File | What it is |
|---|---|
| [AMDownloader-Setup.exe](https://github.com/arfan499/AM_Downloader/releases/download/v0.3.0/AMDownloader-Setup.exe) | Installer. Double-click it: Start Menu and Desktop shortcuts, uninstall entry, CLI included. |
| [AMDownloader-0.3.0-windows-portable.exe](https://github.com/arfan499/AM_Downloader/releases/download/v0.3.0/AMDownloader-0.3.0-windows-portable.exe) | Portable, single file. Run it from anywhere, including a USB stick. Nothing to install. |
| [AMDownloader-0.3.0-windows-setup.zip](https://github.com/arfan499/AM_Downloader/releases/download/v0.3.0/AMDownloader-0.3.0-windows-setup.zip) | Offline/manual install: the app, `install.ps1`, `uninstall.ps1` and `INSTALL.txt`. |
| [amdl-0.3.0-cli.exe](https://github.com/arfan499/AM_Downloader/releases/download/v0.3.0/amdl-0.3.0-cli.exe) | Command-line version with JSON output, for scripts and AI agents. |

These links are pinned to 0.3.0. Newer releases are listed at the link above.

**The build is unsigned.** Windows SmartScreen will say "Windows protected your PC" on first run: click **More info** then **Run anyway**. That is a signing-certificate cost, not a virus detection. If you would rather not trust a prebuilt binary, build it from source below — the whole project is MIT licensed.

## Why another download manager

- Many servers limit throughput per connection. A single stream leaves bandwidth unused; parallel Range requests use more of it.
- Resume is treated as a first-class case: progress lives in SQLite, every ranged request carries `If-Range`, and a changed remote file restarts the download instead of corrupting it.
- It is MIT-licensed and built on the Python standard library, so there is no account, no bundleware, and no runtime dependency.

## Status

0.x. It works and it is tested, but the interface and the state format can still change.

- 190 unit and integration tests pass: `python -m unittest discover -s tests -t . -v`
- A 64 MiB download over 4 connections completed byte-identical (SHA-256 match) in 0.44 s against the local test server.
- The Windows build is unsigned. There is no torrent support and no macOS or Linux build.

## Install and run

### About the SmartScreen warning

The executable is not code-signed, so Windows SmartScreen shows "Windows protected your PC" the first time you run it. This is a signing cost, not a detection. To continue, click **More info**, then **Run anyway**. If you would rather not trust a prebuilt binary, build it yourself with the steps below.

### Install on Windows (recommended)

Download `AMDownloader-Setup-0.3.0.exe` from the Releases page and double-click it. It installs
to `%LOCALAPPDATA%\Programs\AMDownloader`, adds Start Menu and Desktop shortcuts, registers an
entry under Settings > Apps, and starts the app. No administrator rights, no PowerShell.

Or, from a clone of this repo, after building (see below):

```
powershell -NoProfile -ExecutionPolicy Bypass -File installer\install.ps1
```

That copies the app to `%LOCALAPPDATA%\Programs\AMDownloader`, adds Start Menu and Desktop shortcuts, and registers an entry under Settings > Apps > Installed apps, so it uninstalls like any other program. No administrator rights are needed. Add `-NoDesktopShortcut` to skip the desktop icon.

To remove it: Settings > Apps > Installed apps > AM Downloader. Your settings in `%LOCALAPPDATA%\AMDownloader` are kept unless you run `uninstall.ps1 -RemoveSettings`.

### Portable use

The single-file build needs no installation at all: run `AMDownloader-portable.exe` from anywhere, including a USB stick.

### Build from source

```
git clone https://github.com/arfan499/AM_Downloader.git
cd AM_Downloader
python -m venv .venv
.venv\Scripts\pip install pyinstaller
set PYTHONPATH=src
.venv\Scripts\python -m amdownloader
```

To produce a standalone executable:

```
pyinstaller --windowed --name AMDownloader src\amdownloader\__main__.py
```

Requires Python 3.12 with tkinter. No other packages are needed at runtime.

## Features

- Multi-connection segmented download over HTTP Range requests, written directly into a preallocated file at absolute offsets.
- Resume after pause or crash from SQLite state, with `If-Range` validation and automatic restart when the remote file changes.
- Queue with pause, resume and remove.
- Per-download connection count.
- Automatic backoff and dial-down when a host answers HTTP 429.
- Safe filenames derived from the response, sanitised for Windows.
- tkinter GUI with a download list, progress, speed, ETA and a details pane.
- Closing the window minimises to the taskbar and keeps downloads running; Quit exits.
- Optional start with Windows, starting minimised.
- In-app update check with one-click install, and a single-file installer.
- Diagnostic CLI: `python -m amdownloader.cli URL -o out --conns N`

## How it gets its speed

Speed comes from concurrency, not from a faster single stream: the file is cut into byte ranges that are fetched at the same time. That only helps when the host limits each connection. Against a server throttling each connection to 1.64 MB/s, throughput measured 1.57 / 6.27 / 12.72 / 25.28 MB/s at 1 / 4 / 8 / 16 connections.

Against servers that do not throttle per connection, extra connections can be neutral or slower, and some hosts answer 429. If a download is slow, raise the connection count for that host; if it stalls or gets rate-limited, lower it.

## Not supported

- Torrents and magnet links.
- Ripping from video sites.
- macOS and Linux.

## Command line and automation

`amdl` is the same engine without a window, built for scripts and AI agents. It prints one
JSON object on stdout and sets an exit code, so a caller never has to parse prose.

```
amdl URL -o out.bin --conns 32 --json
```

```json
{"ok": true, "url": "...", "path": "C:\\...\\out.bin", "bytes": 16777216,
 "sha256": "54f36cdc...", "elapsed": 0.344, "max_connections": 32,
 "auto_tune": true, "restarts": 0, "exit_code": 0}
```

Failures answer in the same shape, never with a traceback on stdout:

```json
{"ok": false, "stage": "probe", "error": "...", "url": "...", "exit_code": 1}
```

Exit codes: `0` downloaded and verified, `1` failed, `2` bad arguments, `130` paused
(resumable with `--resume`).

Useful flags:

| Flag | Meaning |
|---|---|
| `--json` | one JSON object on stdout; progress suppressed |
| `--json-progress` | with `--json`, one JSON progress line per second on stderr |
| `--conns N` | ceiling for parallel connections (1-999, default 8) |
| `--no-auto` | use exactly `--conns` instead of tuning from measured throughput |
| `--resume` | continue a paused/crashed download recorded in the state database |
| `--header "Name: value"` | extra request header, repeatable |
| `--auth user:pass` | HTTP Basic credentials |
| `--rate-limit 2M` | cap total throughput |
| `--db PATH` | state database location |

From a source checkout, `python -m amdownloader.cli ...` is the same program.

## Development

Run the test suite (no internet access needed, all network tests use the bundled local server):

```
python -m unittest discover -s tests -t . -v
```

| Path | Contents |
|---|---|
| `src/amdownloader/` | Engine, filesystem helpers, state store, GUI, application entry points |
| `tests/` | Unit and integration tests |
| `tools/testserver/` | Local controllable HTTP server used by the tests |
| `plans/` | Design documents |
| `spike/` | Throughput experiments |

## Author

Designed and developed by **Arfan Mahmood** (Pakistan) — https://github.com/arfan499

## Licence

MIT. See `LICENSE`. The Windows builds embed Python, Tcl/Tk and the PyInstaller bootloader;
their licences are listed in `THIRD-PARTY-NOTICES.md`.
