# AM Downloader — Project Plan

Status: executable plan, no open design decisions. Prepared 2026-12-04.
Owner: solo developer. Target: public GitHub release, free, MIT.
Evidence labels follow `agent-rules/evidence.md`: **verified** (observed this session, with the
artifact named), **inferred** (follows from something verified), **assumed** (guessing, with the
test that would settle it).

---

## EXECUTIVE SUMMARY (10 lines)

1. The stack is fixed by the machine, not by preference: no `dotnet`, `msbuild`, `csc`, `rustc`,
   `cargo`, `go` or `cmake` exist here, and the shell is not elevated. Python 3.12.10 + tkinter/ttk
   + stdlib `http.client` + SQLite + PyInstaller is the only toolchain that works today.
2. Runtime dependencies: **zero**. Build-time: PyInstaller only. Tests: stdlib `unittest`.
3. The speed thesis is "N parallel HTTP/1.1 range requests beat one stream". It is mechanically
   sound (per-connection congestion window, RFC 5681) but **not universally true in practice**:
   my own probe measured 8 connections *slower* than 1 on a public host, with HTTP 429.
4. Therefore milestone 0 is a measurement rig, not code, and the "beats IDM" claim has an explicit
   kill criterion instead of a promise.
5. Architecture: persistent connection workers that reuse one socket for successive range requests
   (IDM's documented behaviour), dynamic in-half segment splitting, one preallocated part file
   written at absolute offsets, SQLite WAL state, atomic rename on completion.
6. Six milestones, each independently shippable, ordered so throughput is proven first and pretty
   UI last.
7. v1 scope is broad as the owner asked: engine, queue UI, clipboard capture, `amdown://` handoff,
   speed limiting, batch + retry.
8. One pushback: BitTorrent/magnet and video-site ripping are excluded from v1 and parked in a
   written v2 backlog. Reasons: a second protocol engine, and a legal/maintenance treadmill.
9. Distribution: unsigned portable build, MIT, README states the SmartScreen warning verbatim and
   how to verify the SHA-256. No installer, no telemetry, no cloud.
10. Honest total: 17–31 focused dev-days. The spread is dominated by tkinter UI work and by
    real-world throughput tuning, not by the engine's core logic.

---

## DELTA FROM THE PREVIOUS DRAFT (read this before the rest)

The previous PROGRESS.md recommended C# / .NET 8 + WPF. Two independent facts killed it, and the
owner has since fixed the replacement. I am recording the delta rather than silently rewriting.

Removed:
- C# / .NET 8 + WPF recommendation, `SocketsHttpHandler`, MSIX/installer path, `dotnet build`/`test`
  verification commands.
- Any plan step that assumes a compiler or SDK exists on this machine.

Added:
- Python 3.12 + tkinter/ttk, stdlib-only engine, SQLite state, PyInstaller packaging.
- A measurement milestone (M0) before any product code, because the stack change makes the
  throughput question cheaper to answer in a throwaway script than in a product.

Changed assumptions (each labelled below):
- ".NET 8 is the right baseline" → false twice over: no SDK on the machine (verified), and .NET 8
  reached end of support on 2026-11-10, so it was already the wrong baseline; .NET 10 LTS runs to
  2028-11-14 (verified, dotnet.microsoft.com support policy).
- "The engine language decides throughput" → false. The engine is I/O-bound; Python's GIL is not on
  the critical path (verified reasoning in ASSUMPTIONS A4). Connection count and server behaviour
  decide throughput.
- "Ship a single .exe" → **changed by me, needs the owner's nod**: recommend `--onedir` zip as the
  primary artifact, `--onefile` as a secondary asset. Evidence and reasoning in
  PUBLIC RELEASE REQUIREMENTS, item 3. This is the one place I am proposing to move a locked
  decision, so it is repeated in DECISIONS I NEED FROM THE OWNER.

What did not change: MIT license, portable/no-installer, no code signing, broad v1 scope, and the
single pushback on torrents and video ripping.

---

## GOAL

Build AM Downloader, a free MIT-licensed Windows GUI download manager that matches or beats Internet
Download Manager's throughput on the owner's own connections while staying dependency-free and
resumable.

Success condition, observable, all four must hold:

1. `bench/bench.json` shows, over 5 runs per configuration, single-stream vs 8-connection throughput
   on a local server capped at 1 MiB/s per connection, a speedup of at least 3.0x (proves the engine
   actually parallelises).
2. Against the owner's real ISP, on the 7-URL matrix in M0, AM Downloader's median throughput is
   within 5% of IDM (30-day trial, same URLs, same machine) on at least 5 of 7 URLs and strictly
   better on at least 3 of 7.
3. Every completed download's SHA-256 equals a byte-exact copy of the same URL fetched by an
   independent tool (`curl -L`), on 10 of 10 files including one > 1 GiB.
4. Killing the process with `taskkill /F` during a download, then relaunching and resuming, finishes
   the file byte-exact, with at most 8 MiB re-downloaded per interrupted download.

If (2) cannot be met on a server that imposes a global rate limit, the product is still a success on
(1), (3), (4) — but the public README must then stop claiming "faster than IDM" and claim "as fast,
freer, resumable, no ads". That is the honest fallback and it is decided now, not later.

---

## CONTEXT AND CONSTRAINTS

### Machine inventory (all verified this session)

| Item | Value | How verified |
|---|---|---|
| OS | Windows 11 Pro, build 26200 | `Get-CimInstance Win32_OperatingSystem` |
| Shell | PowerShell 5.1.26100.9818 (no pwsh) | `$PSVersionTable` |
| CPU / RAM / NIC | i9-14900HX, 24C/32T, 15.6 GB, Realtek 1 Gbps up | `Win32_Processor`, `Win32_ComputerSystem`, `Get-NetAdapter` |
| Python | 3.12.10, `C:\Program Files\Python312\python.exe` | `python -c "import sys..."` |
| Tk / Tcl | 8.6 / 8.6 | `import tkinter` |
| ttk themes present | `winnative, clam, alt, default, classic, vista, xpnative` (current: `vista`) | `ttk.Style().theme_names()` |
| SQLite | 3.49.1 (bundled) | `import sqlite3` |
| OpenSSL | 3.0.16, system cert store works without certifi | `ssl.OPENSSL_VERSION` + live HTTPS 206 in probe |
| `requests` | **not installed** | `ModuleNotFoundError` |
| `pyinstaller` | **not installed** | `pip show` |
| `dotnet`, `msbuild`, `csc`, `rustc`, `cargo`, `go`, `cmake` | **absent** | `Get-Command` sweep |
| VS2019 Professional | installed, no MSBuild.exe, no C# compiler | `vswhere.exe -format json`, `Get-ChildItem` |
| Node.js / npm / git / winget | v26.13.0 / 12.2.2 / present / present | `Get-Command` |
| Sleep granularity | `time.sleep(0.001)` averages **1.65 ms** | 200-iteration probe |
| Repo state | only `.opencode/` + `AGENTS.md`; **not a git repo** | `Get-ChildItem -Force` |
| Write authority for this agent | `plans/` and `*.plan.md` only; `docs/PLAN.md` was refused | `write` → `Permission denied: edit` |

### Fixed constraints

- Windows-only desktop, x64. No cross-platform promise in v1.
- No paid services, no telemetry by default, no cloud dependency, no installer.
- Product name **AM Downloader**; assembly/exe name `AMDownloader.exe`; folder stays `downloader`.
- License MIT (owner decision). Portable distribution, unsigned (owner decision).
- No compiler may be assumed. `pip install pyinstaller` is the only install step, and it needs the
  network once (verified: not currently installed).

---

## RESEARCH FINDINGS

### R1. How IDM actually gets its speed (verified, from the vendor's own page)

Source: <https://www.internetdownloadmanager.com/support/segmentation.html> and
<https://www.internetdownloadmanager.com/features2.html>. Quoted text from those pages:

- "Dynamic file segmentation that uses in-half division rule".
- "When new connection becomes available IDM finds the largest segment to download and divide it in
  half. Thus new connection starts downloading file from the half of the largest file segment."
- "Full reuse of connections that have finished downloading of assigned segments without additional
  connect and login stages".
- "If the next connection has started to downloaded its segment, first connection helps other slowly
  working connections by dividing the largest segment in half."
- "IDM saves all file positions several times per minute." (resume after power loss)
- "When connections have finished downloading all segments, IDM will assemble segments into one
  file." → IDM writes segments separately and **merges at the end**.
- Marketing claim on the features page: "accelerate downloads by up to 8 times".

The "32 connections" figure often repeated for IDM is **unverified**: it does not appear on either
page I fetched. Do not build a plan on it. What is verified is that the number of connections is
user-selectable ("Selectable timeout time and number of connections").

Design consequences, all cheap to adopt:
- Dynamic splitting is not a gimmick; it is the difference between "wasted connection at the tail"
  and "all connections finish together". Adopt halving.
- Connection reuse across segments matters: a fresh connection costs TCP + TLS handshakes.
- IDM's end-of-download merge is a design we can **avoid** by writing at absolute offsets into one
  preallocated part file. That removes one full pass over the data and the 2x peak disk space.

### R2. What aria2 does, with hard defaults (verified)

Source: <https://aria2.github.io/manual/en/html/aria2c.html>. Quoted defaults:

- `-x, --max-connection-per-server` … "Default: 1".
- `-s, --split` … "Default: 5".
- `-k, --min-split-size` … "aria2 does not split less than 2*SIZE byte range" … "Default: 20M",
  "Possible Values: 1M -1024M".
- `--file-allocation` … default `prealloc`; `trunc` warning: "it sets file length metadata in file
  system, and does not allocate disk space at all. This means that it does not help avoiding
  fragmentation."
- `--disk-cache` … "Default: 16M" … "reduce the disk I/O because the data are written in larger unit
  and **reordered by the offset of the file**".
- `--auto-save-interval` … "Save a control file(*.aria2) every SEC seconds" … "Default: 60".
- `--enable-http-pipelining` … "There is usually no performance gain from enabling this option."
- `--stream-piece-selector` supports `default/inorder/random/geom`; `default` "Select a piece to
  reduce the number of connections established. This is reasonable default behavior because
  establishing a connection is an expensive operation."

Lessons taken: (a) aria2 is conservative by default — 1 connection per server, 20 MiB minimum split
— which is why "aria2 is slower than IDM" is a configuration artefact, not an engine limit; (b) the
minimum split size is the single most important knob and must scale with round-trip time, not be a
constant; (c) their 60-second control-file interval is too lossy for us — we flush progress about
once a second (see M2); (d) pipelining is explicitly not worth it, so do not build it.

### R3. The actual physics of throughput (verified mechanics, unverified magnitude)

- Congestion control is **per TCP connection**: RFC 5681 defines `cwnd` as "A TCP state variable that
  limits the amount of data a TCP can send" (verified, rfc-editor.org/rfc/rfc5681.txt). N connections
  therefore get N independent windows; one connection cannot grow beyond one window's worth in
  flight. This is the entire reason multi-connection downloading works when a server is not
  bandwidth-limiting *per client*.
- HTTP/2 puts every request on **one** TCP connection, so its streams share one `cwnd`; that is a
  win for many small objects and a non-goal for one large file. Corollary decision: do not negotiate
  `h2` (do not set ALPN), so the server answers over HTTP/1.1 and each worker gets its own socket
  (inferred from the ssl/http.client contract; guarded by test T6).
- A server may simply refuse: RFC 9110 says "A server MAY ignore the Range header field" (verified,
  rfc-editor.org/rfc/rfc9110.txt). So a 200 response to a ranged request is normal and must degrade
  to single-stream, not error.
- TLS 1.3 handshakes cost roughly one round trip plus TCP's one; with 8–32 fresh connections this is
  real latency on small files and noise on big ones. Mitigation is connection reuse for segments, plus
  scaling connection count with file size (rule in ARCHITECTURE).
- Disk: writing N interleaved streams to one file turns sequential writes into interleaved ones. Each
  segment's writes are still sequential *in its own offset region*, and NTFS allocates extents per
  region, so the fragmentation cost is bounded and small; the real cost is AV interception per write
  call, which is why write buffers are large (256 KiB) and fsync is about once per second, not per
  chunk. (inferred; measured indirectly in M0 step 6.)

### R4. My own throughput probe on this machine (verified, and it is a warning)

Probe: `http.client` + threads, `Range: bytes=a-b`, 24 MiB window, 64 KiB reads, against
`https://proof.ovh.net/files/100Mb.dat` (answered `accept-ranges: bytes`, `206 Partial Content`).

| Configuration | Throughput | Bytes moved | Status codes seen |
|---|---|---|---|
| 1 connection | **2.55 MiB/s** | 24.0 MiB in 9.41 s | 206 |
| 8 connections | **1.93 MiB/s** | 9.0 MiB in 4.67 s | 206 **and 429** |

Four further hosts failed to yield data: `ash-speed.hetzner.com` closed the connection, and three
guessed mirror URLs returned 403/404 (my URLs were wrong or blocked — that is a defect in my probe,
not evidence about the servers). So the sample is one host.

What this legitimately proves:
- Parallel ranges are **not automatically faster**; this host rate-limited aggressively (429) and the
  aggregate was *worse*.
- The engine must treat `429`/`503` as a first-class signal with `Retry-After` handling and automatic
  connection dial-down. Without that, "more connections" makes the product slower than a browser.
- Public-host benchmarking is non-reproducible; the measurement instrument must be a **local,
  controllable** server, with the real internet used only as a final sanity matrix.

What it does not prove: anything about servers that do not rate-limit. That is what M0's local rig
answers deterministically, and what the owner's real-world matrix answers for their ISP.

### R5. Current open-source competitors (verified where cited)

| Project | Stack / status | Lesson for us |
|---|---|---|
| aria2 | C++, CLI + RPC, mature; defaults in R2 | The config surface is the product; our defaults must be better than theirs, and our UI exists so users never see them. |
| Gopeed | Go engine + Flutter UI, HTTP/BitTorrent/Magnet/HLS/FTP/ed2k, actively developed (<https://github.com/GopeedLab/gopeed>) | The "modern GUI over a solid engine" shape is proven. Flutter is a heavy runtime; we get the same shape with tkinter at ~1/20th the payload. |
| Xtreme Download Manager (XDM) | Java, open source, 8.0.29, since 2013 (<https://github.com/subhra74/xdm>) | Most relevant competitor. It now advertises torrents and yt-dlp integration — i.e. it *delegates* video extraction to an external tool rather than implementing it. Supports my v1 scope cut. |
| Motrix | Electron GUI over an aria2 core | Proof that GUI-over-engine packaging wins users, and that Electron's footprint is the tax. |
| Free Download Manager, Neat Download Manager | Closed source (not re-verified this session) | They prove demand; they contribute nothing to the throughput question, so I did not spend budget on them. |
| JDownloader, pyLoad | Java / Python respectively, plugin-driven, aimed at one-click hosts and captchas (**not verified this session; treat as background**) | Their value is link-decryption plugins, a different product. Deliberate non-goal. |

### R6. Platform facts that change design decisions (verified)

- `SetFileValidData` (the fast preallocation API) is **not** to be used: Microsoft's own page says it
  "is not recommended for general purpose use" and describes a privacy/security hazard where the
  extended area's data can be exposed (<https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-setfilevaliddata>).
  Use `file.truncate(size)` instead — the same thing aria2 calls `trunc`.
- Unsigned executables get a SmartScreen warning, verbatim per Microsoft: with no signature the
  first-download behaviour is "Warning — 'Windows protected your PC'; User must choose 'Run anyway'
  before the app can run. Enterprise policy can prevent continuation entirely."
  (<https://learn.microsoft.com/en-us/windows/apps/package-and-deploy/smartscreen-reputation>).
  Since 2024, EV certificates no longer buy instant reputation either (reported; MS docs describe the
  reputation model, third-party posts describe the 2024 change). **Budget is zero, so the plan is:
  document it, publish hashes, do not fight it.**
- PyInstaller `--onefile` extracts on every launch: the bootloader "creates a temporary folder …
  named `_MEI xxxxxx`", uncompresses support files into it, and "That is why a one-file app is a
  little slower to start than a one-folder app"
  (<https://pyinstaller.org/en/stable/operating-mode.html>).
- PyInstaller's licence is compatible with shipping MIT binaries: "The executable bundles generated
  by PyInstaller from your source code can be shipped with whatever license you want"
  (<https://pyinstaller.org/en/stable/license.html>). This matters because MIT on the app with a GPL
  bootloader would otherwise be a trap.
- `winget` submission is possible for a zip: manifests are validated with `winget validate` and
  submitted to `microsoft/winget-pkgs`, and every installer entry requires `InstallerSha256`
  (<https://learn.microsoft.com/en-us/windows/package-manager/package/repository>). Zip/portable
  installer support arrived as experimental in winget 1.4 (**acceptance of a zip-only package is
  unverified**; treat winget as a stretch release task, not a blocker).

### R7. tkinter realities on this machine (verified where noted)

- Themes available: `winnative, clam, alt, default, classic, vista, xpnative`; default `vista`
  (verified). `vista`/`xpnative` are drawn by Windows and **cannot be recoloured**, so any dark theme
  requires `clam` + a manually maintained palette. Decision: default `vista` (native look, zero
  effort), offer a "Dark" toggle that switches to `clam` with our palette.
- No native dark-mode following of the Windows setting without ctypes `DwmSetWindowAttribute` on the
  title bar plus full manual widget recolouring. v1: manual toggle only (documented limitation).
- `time.sleep(0.001)` really costs ~1.65 ms (verified), so rate limiting must pace in ≥2 ms steps and
  use a burst allowance, or it will undershoot the target rate.
- Treeview cannot embed per-row progress bars or arbitrary widgets. v1 shows progress as a numeric
  column plus a text bar, with a real `ttk.Progressbar` in the details pane for the selected item.
- DPI: Tk 8.6 is not per-monitor DPI aware. Must call
  `ctypes.windll.shcore.SetProcessDpiAwareness(1)` before creating the root (inferred; verified as a
  required Windows API call, will be re-verified visually on a HiDPI display in M3).

---

## ASSUMPTIONS

Each one is a thing I did not prove. Cost if false is stated, because that is what makes it a risk
rather than a note.

| # | Assumption | Cost if false | How it gets settled |
|---|---|---|---|
| A1 | For most real download hosts (mirrors, CDNs, package repos), more connections raise aggregate throughput. | The entire product premise; "faster than IDM" becomes "as fast, nicer". | M0 local rig (deterministic) + 7-URL real matrix + IDM A/B. |
| A2 | Users' real bottleneck is a per-connection or per-flow limit, not a hard account-level cap. | Extra connections do nothing; keepalive reuse and resume become the differentiators. | Same measurement; owner reports their ISP tier. |
| A3 | 8–16 connections is the practical sweet spot and beyond ~32 gains nothing while tripping rate limits. | Wrong default → slower than a browser on strict hosts. | M0 sweep at 1/2/4/8/16/32; keep the sweep as a shipped diagnostic. |
| A4 | The GIL is not a throughput limit here: `socket.recv`, `ssl` read/write and `os.write` release it, and the workload is I/O-bound. | Rework to multiprocessing or asyncio; ~1 week. | M1 measures CPU% at 32 connections on a 1 MiB/s-per-connection local server; >70% single-core saturated is the alarm. |
| A5 | Writing at absolute offsets into one preallocated file costs less than merging per-segment files. | Revert to IDM's model (segment files + merge pass); ~2 days. | M1 compares wall time on a 4 GiB local download, both shapes. |
| A6 | SQLite WAL with ~1 s progress flushes loses ≤8 MiB per crash. | More re-download after crash; worst case a full restart. | M2 kill-test measures actual loss. |
| A7 | Servers that omit `Accept-Ranges` usually still honour a probe `Range: 0-0` with 206. | Some hosts lose segmentation; graceful single-stream fallback covers it. | Integration test T4 against the local server in both modes; real matrix records it. |
| A8 | Users accept an unsigned exe plus a documented SmartScreen prompt. | Adoption stalls on enterprise machines. | Owner decision (fixed: no signing budget). Mitigate with hashes + a `winget` entry. |
| A9 | Python startup for an `--onedir` build is acceptable (target < 400 ms to first window). | Perceived as sluggish; would push toward `--onefile`+splash or a compiled shim. | M5 measures cold start on this machine. |

---

## OPTIONS

The stack is already fixed by the owner and by the machine. I am recording the comparison only
because the plan must show the decision survived contact with reality.

| Option | GUI cost | Packaging | Throughput ceiling | Contributor pool | Verdict |
|---|---|---|---|---|---|
| **A. Python 3.12 + tkinter/ttk (chosen)** | Medium: no widgets for free, but a download manager is a list plus a form | PyInstaller `--onedir` 25–40 MB, `--onefile` similar | Equal to anything else: blocked on sockets, GIL released | Very large; any Python dev can patch it | **Chosen** — only toolchain that exists here |
| B. C# / .NET 8 + WPF | Low–medium: XAML is good for this UI | Single-file self-contained ~70–150 MB | Equal | Large on Windows | Rejected: no SDK; .NET 8 EOL 2026-11-10 (verified) |
| C. C# / .NET 10 + WinUI 3 | Medium: modern controls, heavier XAML | MSIX or self-contained; Windows App SDK dependency | Equal | Medium | Rejected: no SDK; WinUI 3 adds packaging complexity for zero throughput |
| D. Rust + Tauri | High: web UI + IPC + Rust engine | Small exe + WebView2 dependency | Equal or better | Small but enthusiastic | Rejected: no toolchain; two languages and a WebView for an I/O-bound problem |
| E. C++ / Qt | Very high: Qt build system, licences (LGPL), deployment | ~40 MB with windeployqt | Equal | Medium but shrinking | Rejected: no compiler; weeks of GUI work buys nothing |
| F. Electron | Low | 120–200 MB + Chromium | Equal, more RAM than the rest combined | Very large | Rejected: memory and payload for a list of downloads |

RECOMMENDATION: **A**, already fixed. What would make me change my mind: if Python's startup or
tkinter's look turns out unacceptable in M3/M5 (A9 fails by a wide margin), the honest escape is not
another stack but shipping the engine as a CLI and the UI as a thin local web page over the same
localhost RPC — that reuses 100% of the engine and costs ~3 days, versus a full rewrite.

---

## APPROACH

One process, one tkinter main thread, N connection worker threads, one SQLite database, one part
file per download.

The engine is a small deterministic core with the network and the disk pushed to the edges, because
that is the only way to unit-test segment math, scheduling and resume without a network. The
scheduler hands out `SegmentTask(start, end)` objects; workers hold a socket and pull tasks; a
`SegmentWriter` turns bytes into positioned writes; a `ProgressRecorder` writes state to SQLite about
once a second. Every one of those boundaries is a `typing.Protocol` so tests substitute fakes.

Specifically out of scope for v1 (listed again with reasons at the end): BitTorrent, video-site
ripping, browser extension, FTP/SFTP, Metalink, multi-mirror downloads, tray icon, auto-update,
scheduled time windows, IPv6 tuning, non-Windows.

### The throughput design, concretely

1. **Probe once, then decide.** `HEAD`; if that fails or lacks length, `GET` with `Range: bytes=0-0`.
   Capture size, `Accept-Ranges`, `ETag`, `Last-Modified`, `Content-Disposition`, `Content-Type`,
   final URL after redirects. If ranges are unavailable, disable segmentation and say so in the UI.
2. **Choose the initial split from size, not from a constant.** aria2's fixed 20 MiB floor is the
   wrong shape: the honest floor is "enough bytes per connection to amortise one handshake plus a
   slow-start ramp". Rule:
   `conns = clamp(floor(size / 16 MiB), 1, per_host_cap)`, `per_host_cap` default 8, max 32.
   No segment smaller than 2 MiB, ever.
3. **Dynamic halving, not static splitting.** When a worker becomes free and unfinished bytes remain,
   it takes the largest in-flight task and halves its *remaining* range; the owner notices its `end`
   moved at the next chunk boundary and stops there. If the freed worker's new task is unclaimed after
   2 s, fold it back. This is IDM's documented "in-half division rule" implemented as an atomic
   mutation, which makes it a pure function over a task list and therefore unit-testable.
4. **Persistent connections.** A worker keeps its socket and issues the next `Range` on the same
   connection. One handshake per worker per download, not per segment. Idle workers are kept alive
   for 30 s then closed.
5. **Rate limiting in the write path.** Global token bucket, bucket capacity `0.05 s × rate`, minimum
   sleep 2 ms (because `sleep(1 ms)` costs 1.65 ms here). Also per-download caps.
6. **Host budget.** `per_host_cap` connections per (scheme, host, port) across *all* downloads, so 5
   parallel downloads on one host do not open 40 connections. Default 8 total per host.
7. **429/503 discipline.** Honour `Retry-After`; halve the effective connection count for that host for
   60 s; never retry the same range more than 5 times with exponential backoff plus full jitter.
8. **No HTTP/2.** Do not set ALPN; force HTTP/1.1 so every worker has its own socket and its own
   congestion window. (A server that only speaks h2 does not exist in practice for file hosting;
   test T6 asserts we never accidentally negotiate h2.)

### The disk design, concretely

- Target path `name.ext`, working path `name.ext.amdl-part`. Write only to the part file; on success
  flush, `os.replace(part, final)` so a partial file can never be mistaken for a finished one.
- Preallocate with `truncate(size)` (the equivalent of aria2's `trunc`), never `SetFileValidData`.
- One file handle **per worker** (not one shared handle), each doing `seek(offset)` + `write(frame)`,
  so there is no cross-thread seek/write race on a shared buffered object. 256 KiB frame buffer per
  worker; flush when the buffer fills or 1 s passes.
- Durability order: `file.flush()` → record `pos` in SQLite → continue. Recorded progress therefore
  never claims bytes that are not on disk; a crash re-downloads at most one flush interval.
- If size is unknown (chunked response), fall back to a single append-only stream and no preallocation.

---

## ARCHITECTURE

### Module map and dependency direction

Dependencies point downward only. `ui` may import `app`, `engine`, `store`, `fs`; `engine` must never
import `ui`; `store` and `fs` know nothing about HTTP; `util` is a leaf.

```
src/amdownloader/
  __main__.py              DPI awareness, single-instance mutex, config load, AppContext, run loop
  app/
    context.py             composition root; owns the shutdown sequence
    controller.py          DownloadController: commands in, Events out (no tkinter import)
    events.py              frozen Event dataclasses + EventBus(thread-safe Queue)
    settings.py            config.json load/save, portable-mode detection
  engine/
    planner.py             probe: HEAD/GET, redirects, capability flags -> DownloadPlan
    segmenter.py           PURE: initial split, halve-largest, fold-back, coverage invariants
    scheduler.py           PURE policy + StateLock: task queue, priority, per-host budget, fairness
    worker.py              ConnectionWorker: socket loop, keep-alive reuse, backoff, 429 discipline
    ratelimit.py           TokenBucket (pure math) + Sleeper protocol
    retry.py               PURE: error classification, backoff with jitter, Retry-After parsing
    httpc.py               thin http.client wrapper: request building, 206/200/416, proxy, auth, TLS
    errors.py              typed errors: Transient/Permanent/Auth/RangeIgnored/RateLimited
  store/
    db.py                  schema + migrations + WAL pragmas
    repository.py          DownloadRepository: CRUD, progress flush, startup recovery
  fs/
    prealloc.py            truncate-to-size, sparse check, free-space guard
    partfile.py            PartFile: per-worker handles, positioned writes, flush cadence
    naming.py              Content-Disposition/URL -> safe Windows filename, collision handling
  ui/
    main_window.py         ttk shell: toolbar, Treeview, details pane, status bar
    add_dialog.py          URL + filename + auth + headers, batch paste
    settings_dialog.py     connections, per-host cap, rate limit, clipboard, protocol registration
    theme.py               vista/clam palettes, DPI, Treeview tag styles
    presenters.py          PURE view-model formatting (bytes, ETA, state labels) -> unit-tested
    pump.py                queue drain on root.after(50) with progress coalescing
  integrations/
    clipboard.py           poll clipboard on the Tk thread, URL detect, debounce, prompt
    protocol.py            HKCU\Software\Classes\amdown register/unregister
    rpc.py                 127.0.0.1 JSON-RPC, token file, add/pause/status
    updatecheck.py         user-triggered GitHub Releases GET only
  util/
    paths.py, logging.py, urlutil.py, units.py, winapi.py
tools/
  testserver/server.py     controllable HTTP(S) server (the measurement instrument)
  bench/bench.py           dev-only benchmark harness, writes bench.json
tests/
  unit/ integration/ fixtures/
```

### Contract boundaries (the four that matter)

1. `SegmentSink` — `write(offset: int, data: bytes)`, `flush()`. Implemented by `PartFile`, faked in
   tests to assert exact byte coverage.
2. `Clock` — `now()`, `sleep(seconds)`. Lets rate-limiter and backoff tests run in microseconds
   without touching real time.
3. `Transport` — `open(url, headers) -> Response(status, headers, read)`. Implemented by `httpc`,
   faked by a scripted responder for 206/200/416/429/401/flaky cases with no sockets.
4. `Repository` — the only thing that touches SQLite. Tests use in-memory SQLite.

### Threading model (the part that decides whether the UI freezes)

- 1 tkinter main thread. It owns every widget and every `after()` callback. It never blocks on a
  socket, never touches SQLite during a scroll, never joins a worker.
- 1 controller thread, or none: commands from the UI go into a `queue.Queue` that the scheduler
  drains; worker results come back as `Event` objects on another `queue.Queue`.
- N worker threads, `N = sum(per-download conns)` bounded by the global cap (hard ceiling 64, alarm
  above 40). Each worker is normally blocked in `recv`, which releases the GIL.
- UI pump: `root.after(50, pump)` drains up to 500 events per tick and coalesces progress to at most
  10 updates/second per download, so a 32-connection download cannot flood the event loop.
- Shutdown: set `stop_event`, close sockets (an in-flight `recv` returns), `join(timeout=5)` workers,
  flush part files, commit SQLite, then destroy the root. Anything not joined in 5 s is abandoned with
  the part file left resumable — never `os._exit` before the DB commit.

### Persistence schema

```sql
PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; PRAGMA foreign_keys=ON;

CREATE TABLE downloads(
  id TEXT PRIMARY KEY, url TEXT NOT NULL, final_path TEXT NOT NULL, part_path TEXT NOT NULL,
  size INTEGER, etag TEXT, last_modified TEXT, content_type TEXT,
  state TEXT NOT NULL,            -- queued|active|paused|complete|failed|canceled
  conns INTEGER NOT NULL, total_bytes INTEGER NOT NULL DEFAULT 0,
  error TEXT, referer TEXT, user_agent TEXT,
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL);

CREATE TABLE segments(
  download_id TEXT NOT NULL REFERENCES downloads(id) ON DELETE CASCADE,
  idx INTEGER NOT NULL, start INTEGER NOT NULL, end INTEGER NOT NULL,
  pos INTEGER NOT NULL, done INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (download_id, idx));

CREATE TABLE settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
```

Startup recovery: any row in `active` becomes `paused` with a "resume?" flag. `pos` is authoritative;
segments whose `pos > end` are marked done.

---

## PHASES

Six milestones. Each is independently shippable and has a checkable done-condition. Order is
deliberate: the thing that can kill the product is measured in M0/M1, and the thing that merely takes
effort (UI polish) is last.

### M0 — Measurement rig and the throughput verdict (no product code)

Steps
1. Create the repo skeleton exactly as in ARCHITECTURE (empty packages, `README.md`, `LICENSE`,
   `.gitignore`, `pyproject.toml` for tooling only — still zero runtime deps).
2. Write `tools/testserver/server.py`: `ThreadingHTTPServer` with knobs `--size`, `--per-conn-bps`,
   `--chunk-bytes`, `--no-ranges`, `--ignore-range`, `--fail-after`, `--flaky N`, `--redirect N`,
   `--auth user:pass`, `--etag`, `--honor-if-range`, `--rate-limit-global N` (returns 429), plus an
   HTTPS mode using a checked-in test-only self-signed cert valid to 2126.
3. Write `tools/bench/bench.py`: given a URL and a list of connection counts, run each configuration
   interference-free (fresh connections, fixed byte window), record MiB/s, TTFB, and status codes to
   `bench/bench.json`. Never use it in tests.
4. Run the local gate: 64 MiB file, server capped at 1 MiB/s per connection, sweep 1/2/4/8/16/32.
5. Run the real matrix: 7 URLs (Debian/Ubuntu mirror ISO, a GitHub release asset, OVH, Cloudflare
   speed endpoint, one large vendor driver, one small vendor ZIP, one host known to 429). Record
   `Accept-Ranges`, throughput per connection count, and every non-206 status.
6. Disk-shape comparison on this machine: 1 GiB local download writing at absolute offsets into one
   preallocated file vs N part files plus merge. Record wall time and peak disk usage.
7. Owner runs IDM trial on the same 7 URLs, same machine, same time window; record IDM's MiB/s and its
   connection setting in the same JSON.

Done when
- `bench/bench.json` contains local + real + IDM runs, with connection sweep.
- The local 1 MiB/s-per-connection test shows ≥3.0x from 8 connections versus 1, or the plan is
  formally stopped per KILL CRITERIA.
- A short `bench/VERDICT.md` states, for each of the 7 URLs, whether N>1 helped, was neutral, or hurt,
  and which hosts punish concurrency.
- Zero product code exists yet. If this milestone is skipped, the rest of the plan is guesswork.

Depends on: nothing.

### M1 — Engine that moves bytes (CLI, no GUI)

Steps
1. `httpc.py`: build/parse requests via `http.client`, TLS via `ssl.create_default_context()`,
   redirects (max 10, cross-host aware), proxy from environment/system, Basic auth, custom headers,
   `Accept-Encoding: identity`, no ALPN.
2. `planner.py`: produce a `DownloadPlan(size, ranges_ok, etag, last_modified, filename, final_url)`;
   handle `HEAD` rejected, `Range` ignored (200), `416`.
3. `segmenter.py`: pure functions `initial_tasks(size, conns)`, `halve_largest(tasks, claimer)`,
   `fold_back(tasks)`, `coverage(tasks)` returning sorted disjoint intervals; assert full coverage.
4. `scheduler.py`: task queue, per-host budget, fair share across downloads, dynamic halving hook.
5. `worker.py`: keep-alive loop, reuse socket for the next range, read 64 KiB frames, hand to sink,
   classify errors, backoff.
6. `fs/partfile.py` + `prealloc.py`: per-worker handles, positioned writes, flush cadence, `os.replace`.
7. `ratelimit.py` + `retry.py`.
8. `python -m amdownloader.cli URL -o out --conns N` prints live throughput; hidden from the public
   release (documented as a diagnostic in `docs/ARCHITECTURE.md`).
9. Record CPU% and thread count at 32 connections (assumption A4 gate).

Done when
- 200 MiB real download is byte-exact versus `curl -L` output (SHA-256 equal).
- Local 1 MiB/s-per-connection server: `--conns 8` ≥ 3x `--conns 1` median of 5 runs.
- A host that returns 200 to a ranged request still completes correctly in single-stream mode.
- A host that returns 429 causes the worker count to dial down and the download to still finish.
- CPU above 70% of one core at 32 connections would fail this milestone (A4).
- Direct file-write model chosen from M0 step 6 evidence, recorded in `docs/DECISIONS.md`.

Depends on: M0.

### M2 — Resume, crash safety, retry, queue persistence

Steps
1. `store/db.py` + `repository.py`: schema, migrations, WAL, progress flush every 1 s or 4 MiB.
2. Startup recovery: `active` → `paused`, segment `pos` reconciliation.
3. Resume validation: send `If-Range: <etag or last-modified>`; on a changed resource, restart from 0
   with a clear UI/CLI message rather than silently corrupting.
4. Part-file continuation: verify the part file's length is ≥ size, else re-preallocate; verify a
   sentinel checksum of the first `min(1 MiB, size)` bytes written earlier if available.
5. Retry policy: transient (timeout, reset, 5xx) vs permanent (403, 404 after N tries); exponential
   backoff with full jitter, cap 30 s; `Retry-After` honoured; max 5 attempts per byte range.
6. Queue persistence: `queued` downloads survive restart in order; `max_concurrent` enforced.

Done when
- `taskkill /F` mid-download, relaunch, resume → byte-exact file, ≤8 MiB re-downloaded, measured.
- Kill 5 times at random points in one download; still byte-exact.
- A 30% flaky local server (drops after random bytes) still completes one 128 MiB download.
- Server that changes `ETag` between pause and resume produces a restart, not a corrupt file.
- All recovery paths pass with an in-memory DB and a scripted `Transport` fake, no sockets.

Depends on: M1.

### M3 — GUI: the queue, and it must not freeze

Steps
1. `__main__.py`: DPI awareness before root creation, single-instance mutex (`CreateMutexW`), forward
   second-instance args via RPC, config load.
2. `ui/main_window.py`: toolbar (Add, Pause, Resume, Remove, Settings), `Treeview` columns
   (name, size, progress, speed, ETA, state, host), details pane with a real `ttk.Progressbar`
   and a segment-map canvas, status bar with global speed and active count.
3. `ui/theme.py`: `vista` default, optional Dark via `clam` + palette; `Treeview` row tags for state
   colours; DPI scaling of fonts.
4. `app/controller.py` + `pump.py`: command queue in, event queue out, 50 ms pump, 10 Hz coalescing.
5. `add_dialog.py`: single URL and multi-line batch paste; filename override; per-download auth and
   headers; validation feedback for unsupported schemes.
6. Settings: connection count, per-host cap, global rate limit, default folder, clipboard on/off.
7. Minimal derived view-model in `presenters.py`, unit-tested without Tk.

Done when
- 8 downloads × 8 connections running while scrolling the list: UI stays responsive (manual check,
  no freeze > 200 ms, measured by a debug build that logs pump gaps).
- Progress renders 10 Hz per download without CPU above 5% of one core.
- Window is correct at 100%, 150% and 200% display scaling (manual, on this machine).
- A 2 000-row list loads and scrolls without visible stutter; documented limit is ~2 000 rows.
- Every user-visible string comes from one place (no scattered literals) — checked by grep in review.

Depends on: M2.

### M4 — Integrations: clipboard, protocol handoff, RPC, limits, batch

Steps
1. `clipboard.py`: 500 ms poll on the Tk thread via `root.clipboard_get()`, `TclError`-safe, URL
   detection, de-duplication, and a non-modal "Download this?" prompt. Never auto-start.
2. `protocol.py`: register `amdown://` under `HKCU\Software\Classes` (no admin), self-healing path
   rewriting on launch if the exe moved, explicit Unregister in settings, README documents exactly
   which registry keys are written.
3. `rpc.py`: JSON-RPC 2.0 on `127.0.0.1` only, port from config (default 47823), bearer token in
   `%LOCALAPPDATA%\AMDownloader\rpc-token` created with a restrictive ACL, methods
   `add_uri/tell_status/pause/unpause/remove/get_version`. This is the seam a v2 browser extension
   will use; ship it now because it costs ~120 lines.
4. `ratelimit` UI wiring: global and per-download caps applied live without restarting transfers.
5. Batch: paste many URLs, apply a shared folder and connection setting, sequential by default.
6. `logging.py`: rotating file log in `%LOCALAPPDATA%\AMDownloader\logs`, Authorization headers and
   URL query strings redacted, cookies never logged.

Done when
- Copying a URL shows exactly one prompt, and a second copy of the same URL shows none.
- `amdown://https://host/file` opens the app, pre-fills the dialog, and works after moving the folder
  and relaunching (path self-heal verified).
- A `curl` call to the RPC adds a download that appears in the UI within 1 s.
- The RPC rejects requests without the token and refuses non-loopback binds (tested).
- Setting a 2 MiB/s cap yields 2 MiB/s ±10% measured over 30 s, enforced globally.
- 20 URLs pasted at once queue correctly and respect `max_concurrent`.

Depends on: M3.

### M5 — Release hardening

Steps
1. PyInstaller spec: `--onedir` zip (primary) and `--onefile` exe (secondary), `--windowed`, icon
   (`assets/amdownloader.ico`), version resource, no console.
2. `LICENSE` (MIT), `README.md` (see PUBLIC RELEASE), `CONTRIBUTING.md`, `docs/ARCHITECTURE.md`,
   `docs/DECISIONS.md` (the M0/M1 verdicts), `CHANGELOG.md`.
3. `.gitignore` covering `*.amdl-part`, `*.db`, `dist/`, `build/`, `bench/bench.json`, `__pycache__`.
4. CI: GitHub Actions on `windows-latest`, Python 3.12, `python -m unittest discover -s tests -v`,
   plus a build job that produces both artifacts.
5. `SHA256SUMS.txt` per release; release checklist in `docs/RELEASING.md`.
6. Cold-start measurement for both build shapes; publish whichever the README recommends.
7. Optional/stretch: winget manifest (`winget validate` then `microsoft/winget-pkgs` PR).

Done when
- A clean clone builds both artifacts with two documented commands.
- The zip artifact runs from a folder copied to a different machine (no Python installed) and
  downloads a 200 MiB file byte-exact.
- Cold start measured and recorded for both shapes; the README recommendation matches the measurement.
- `README.md` contains the exact SmartScreen wording and verification instructions.
- Test suite passes from a clean clone on `windows-latest`.

Depends on: M4.

---

## TEST STRATEGY

### Unit-testable with no network (fast, deterministic, run on every commit)

| Target | Assertion |
|---|---|
| `segmenter.initial_tasks` | intervals are disjoint, cover `[0,size)`, count == requested, no segment < 2 MiB unless the file is smaller |
| `segmenter.halve_largest` | largest task shrinks by exactly `remaining//2`, new task is adjacent, coverage invariant preserved, idempotent under repeated calls |
| `segmenter.fold_back` | removes exactly the unclaimed task, coverage unchanged |
| `segmenter.coverage` | reordering a task list yields identical coverage |
| `scheduler` policy | with `max_concurrent=2` and 5 downloads, exactly 2 are active; per-host cap is respected across downloads; a paused download releases its budget within one tick |
| `ratelimit.TokenBucket` | with a fake clock, N bytes at rate R completes in `N/R` ±1 tick; burst never exceeds 0.05 s × R |
| `retry` classification | 403/404 permanent; timeout/reset/500/503 transient; `Retry-After: 7` honoured; jitter stays inside `[base, 2*base]` |
| `httpc` request building | header set exact (no `Accept-Encoding: gzip`), Range format, redirect resolution, auth encoding |
| `retry`/`worker` with `Transport` fake | scripted `[429, 206, 206, 200]` sequence ends in the expected state |
| `repository` (in-memory SQLite) | crash simulation: insert active row, run recovery, expect paused with correct `pos` |
| `presenters` formatting | bytes/ETA/state labels for edge inputs (0, unknown size, 400 days) |
| `naming` | `Content-Disposition` parsing, Windows reserved names (`CON`, `NUL`, trailing dot/space), collision suffixes |

Rules: no test may sleep more than 50 ms; no test may use the network; no test may assert a
wall-clock throughput number (that is the bench harness's job, and it is not a test).

### Needs the local HTTP test server (`tools/testserver`)

Design: one file, `ThreadingHTTPServer`, one `BaseHTTPRequestHandler` subclass whose behaviour comes
from a JSON config, plus a `--https` mode with a checked-in self-signed cert/key
(`tests/fixtures/testcert.pem`, CN=localhost, valid to 2126, generated once, documented as
test-only material — this is a deliberate, disclosed exception to "no keys in repos", and it is not
a secret because it is only ever trusted by our own tests).

Knobs and the tests they enable:

| Knob | Test |
|---|---|
| `--per-conn-bps` + `--size` | T1: 8 connections overlap in time (measure concurrent open sockets) |
| `--no-ranges` | T2: engines falls back to single stream, file still correct |
| `--ignore-range` (200 full body) | T3: no corruption, no duplicate writes, single-stream fallback |
| `--fail-after N` | T4: mid-stream disconnect, retry resumes at the right offset, no gap |
| `--flaky 0.3` | T5: 30% of connections die; download still completes |
| HTTPS mode | T6: TLS works with our context; ALPN never negotiates `h2`; hostname mismatch is rejected |
| `--redirect 3` | T7: redirect chain followed, final URL recorded |
| `--auth user:pass` | T8: 401 prompts; wrong creds fail permanently; headers not logged |
| `--rate-limit-global` | T9: 429 with `Retry-After` causes dial-down, not failure |
| `--etag` toggle between pause/resume | T10: resume restarts when the resource changed |
| `--chunk-bytes 1` + slow | T11: tiny reads do not corrupt or deadlock the writer |
| `--size 0` | T12: empty file completes cleanly |
| no `Content-Length` | T13: chunked response takes the append-only path |

Timing test exception: exactly one test is allowed to assert throughput, and it is
`tests/integration/test_parallel_gain.py` — 16 MiB at 1 MiB/s per connection, assert 8 connections
finish in less than 55% of the single-connection time. The margin is wide on purpose (it fails only if
parallelism is broken, not if the machine is busy).

### Manual verification only (documented in `docs/MANUAL-QA.md`, run before each release)

- SmartScreen prompt on a fresh Windows VM.
- DPI at 100/150/200%, multi-monitor move, mixed-DPI.
- Windows Defender real-time on vs excluded: throughput delta on a 1 GiB download (records the AV tax
  for the README).
- Sleep/resume of the laptop mid-download.
- VPN on/off (interface change mid-download).
- Registry registration/unregistration of `amdown://` and its removal on uninstall (there is no
  uninstaller, so the README must say how to clean up).
- 2 000-row queue responsiveness.
- Real-world 7-URL matrix re-run for the release notes.

---

## PUBLIC RELEASE REQUIREMENTS

1. **License: MIT.** Decided by the owner; also the correct choice here: the app is a tool, not a
   library, and MIT maximises reuse. No GPL code is bundled, so MIT is coherent. Verified that
   PyInstaller's GPL-with-exception permits shipping MIT binaries
   (<https://pyinstaller.org/en/stable/license.html>). Constraint to remember: the day a future
   version bundles aria2 (GPLv2) or links Qt (LGPL), the licence story changes — the v2 backlog notes
   this.
2. **Distribution: portable, no installer.** Primary: `AMDownloader-<version>-win64.zip` containing a
   `--onedir` build. Secondary: `AMDownloader-<version>-win64-onefile.exe`. Both unsigned.
   "Portable" is preserved either way: no install, no admin, no services, config in
   `%LOCALAPPDATA%` **or** next to the exe if a `portable.flag` file is present.
3. **Why I am recommending `--onedir` as the headline artifact** (this deviates from "single .exe";
   the owner's nod is requested). Verified PyInstaller behaviour: onefile extracts a `_MEI xxxxxx`
   folder on every launch and the docs state it "is a little slower to start than a one-folder app"
   (<https://pyinstaller.org/en/stable/operating-mode.html>). For an *unsigned* build, every launch
   that unpacks a fresh ~25–40 MB payload into `%TEMP%` is also the shape most likely to be quarantined
   by heuristic AV and to trip corporate temp-folder execution policies. `--onedir` removes both
   problems at zero architectural cost. Cost of staying onefile-only: 1–3 s cold start and a higher
   false-positive rate. This is a distribution decision, not an engine one — the build flag is a
   one-line change either way.
4. **What SmartScreen will do, stated plainly for the README.** Verified wording from Microsoft: with
   no signature, the first-download experience is "Warning — 'Windows protected your PC'; User must
   choose 'Run anyway' before the app can run. Enterprise policy can prevent continuation entirely."
   (<https://learn.microsoft.com/en-us/windows/apps/package-and-deploy/smartscreen-reputation>).
   The README must say, in this order: (a) this build is unsigned and Windows will warn — that is
   expected; (b) click "More info" then "Run anyway"; (c) verify the download with
   `Get-FileHash .\AMDownloader-x.y.z-win64.zip -Algorithm SHA256` against the release's
   `SHA256SUMS.txt`; (d) if your organisation blocks it, do not fight policy — build from source, the
   commands are three lines. It must also say that reputation accrues over time and that no EV
   certificate is being bought, so the warning will persist for new versions.
5. **No auto-update in v1.** A "Check for updates" menu item does one HTTPS GET to the GitHub Releases
   API on explicit click, and nothing else ever phones home. That keeps "no telemetry by default"
   literally true and is checkable by a user watching their firewall.
6. **winget:** stretch goal for the release milestone, not a blocker. Requires `winget validate` and a
   `microsoft/winget-pkgs` PR with `InstallerSha256`
   (<https://learn.microsoft.com/en-us/windows/package-manager/package/repository>). Zip-only
   packages were experimental as of winget 1.4 — acceptance is unverified, so the release must not
   depend on it.
7. **Third-party dependency review: none at runtime.** Runtime = Python 3.12 stdlib only
   (`http.client`, `ssl`, `sqlite3`, `tkinter`, `threading`, `queue`, `ctypes`, `json`, `hashlib`).
   Build-time = PyInstaller. This is a public-repo asset: no dependabot noise, no supply chain, no
   licence audit. `requests` was rejected deliberately — see the note below.
8. **Never commit:** downloaded content or part files (`*.amdl-part`), the state DB, `bench.json`
   (environment-specific), logs, `rpc-token`, any cookie jar, any user auth header, `dist/`, `build/`.
   The single exception is the test-only TLS certificate, and it must be labelled as such in its own
   fixture README.
9. **README must contain, minimum:** what it is, screenshot, the SmartScreen block, install/run, the
   three build-from-source commands, the benchmark table from M0 with an honest statement of where
   the product is *not* faster, configuration (connections, per-host cap, rate limit), what registry
   keys the protocol handler writes and how to remove them, the licence, and a "no telemetry" claim
   with the file paths it writes.

### Note on `requests` vs stdlib (a decision, not a question)

Chosen: **stdlib only**. Reasons, in order of weight: (a) segmented downloading needs direct control
of per-connection sockets, timeouts, and `setsockopt`, which `urllib3`'s pooled `PoolManager`
actively gets in the way of (it also caps pool size and silently drops connections beyond it);
(b) zero runtime dependencies is the strongest possible answer to "why should I trust this unsigned
exe"; (c) `ssl.create_default_context()` already validates against the Windows certificate store —
verified empirically, an HTTPS `206` was obtained on this machine with no `certifi` installed; (d)
redirect/proxy/auth logic is ~350 lines and it is precisely the part this project must own and test.
Cost: we write and test that 350 lines. Accepted.

---

## RISKS AND FAILURE MODES

| # | Risk | Likelihood | Impact | Mitigation | Early signal |
|---|---|---|---|---|---|
| 1 | Servers cap throughput per *client*, not per connection; more connections do nothing. | Medium | Product premise weakens; "beats IDM" claim dies | M0 measures before code; adaptive dial-down; keep resume/UI/queue as the real differentiators | Local rig fine but real matrix flat (already seen once: 8 conns slower + 429) |
| 2 | Aggressive concurrency triggers 429/ASN-level throttling and is *slower* than one stream. | **High** — observed | Users perceive the app as broken | Default 8 not 32; honour `Retry-After`; per-host budget; automatic dial-down; UI shows "server limits connections" | Any non-206 status in `bench.json` |
| 3 | "More connections than IDM" turns out to mean nothing on the owner's ISP because the line is the limit. | Medium | No headline speed win | Re-frame success on (1),(3),(4) of GOAL; the fallback wording is decided in advance | Real matrix saturates at line rate with 1 connection |
| 4 | GIL/thread overhead at 32+ connections (TLS + Python frames) eats the gain. | Low–Medium | Ceiling below IDM's C++ engine | Measure CPU in M1; frame size 64 KiB; if saturated, move to `asyncio` (same architecture, different driver) | >70% of one core at 32 conns |
| 5 | Interleaved writes to one file cause fragmentation or AV-induced stalls. | Medium | Slower on HDDs, stutter on big files | 256 KiB frames; 1 s fsync; M0 step 6 compares one-file vs part-files; document the AV tax | Write time dominating `bench.json` |
| 6 | Resume after a hard kill corrupts a file. | Low | Worst possible bug for a download manager | Write-ahead ordering (flush → record pos); `If-Range` validation; 5x kill test in M2 | Kill test shows a SHA mismatch |
| 7 | Unsigned exe is quarantined by Defender or blocked by policy. | **High** | Adoption friction, support burden | `--onedir` primary; publish hashes; README guidance; build-from-source path; no obfuscation tricks | Users report AV hits; submit false-positive reports to Microsoft per release |
| 8 | tkinter UI cannot express progress well enough to look credible. | Medium | Product looks amateur; contributors bounce | Numeric progress + details-pane Progressbar + segment map; dark palette via `clam`; if it fails, escape hatch in OPTIONS (web UI over the same RPC) | M3 manual QA verdict |
| 9 | PyInstaller build breaks on a future Python/pyinstaller combination. | Low–Medium | Release blocked | Pin `pyinstaller` version in `requirements-build.txt`; CI builds on every push so breakage is caught immediately | CI red on the build job |
| 10 | Scope creep from "everything together" delays a shippable v1. | **High** | Never ships publicly | Hard milestone gates; v2 backlog file exists from day one; each milestone is independently shippable | M3 not started by day ~12 (see effort note) |
| 11 | Legal exposure if torrents/video ripping slip into v1. | Medium if scope slips | Takedown/DMCA exposure for a public repo | Explicit non-goal section; no magnet/BT code anywhere; yt-dlp-class functionality is a documented non-goal | Any PR touching `magnet`/`torrent`/`m3u8` |

### KILL CRITERIA

Stop or pivot when:
- **K1.** On the local rig, 8 connections at 1 MiB/s per connection delivers < 1.5x the
  single-connection throughput. That means the engine itself is broken or the machine cannot sustain
  the parallelism; fix or abandon before M1.
- **K2.** On the 7-URL real matrix, N>1 is neutral or worse on 5 of 7 URLs, *and* the owner's ISP is
  not the limiter. Then the "faster than IDM" thesis is dead: pivot the product positioning to
  "as fast, free, resumable, clean UI, no ads" and keep building — do not chase a broken premise.
- **K3.** Any host returns 429 for the default 8 connections more than half the time across the
  matrix. Lower the default to 4 and make the first-run experience conservative; if even 4 trips it,
  ship single-stream-by-default with an opt-in "aggressive mode" and say so in the README.
- **K4.** Crash-kill testing cannot reach byte-exactness after 5 attempts. Do not ship resume at all —
  omit the feature and say so — because a download manager that corrupts files is worse than one that
  restarts them.
- **K5.** At the end of M3 the UI is judged unusable by its own author on the 2 000-row test. Then
  switch to the web-UI-over-RPC escape hatch rather than rebuilding in another toolkit.

---

## EXPLICIT NON-GOALS FOR v1

Ruthless list. Each one is either a different product or a legal/maintenance liability.

Not in v1, and no partial support that implies it:
- BitTorrent, magnet links, DHT, seeding, ed2k.
- Video-site ripping or stream extraction (no YouTube, no `m3u8`/HLS reassembly, no DRM-adjacent
  anything).
- A browser extension (the `amdown://` protocol handler and the localhost RPC are the seams it will
  use; the extension itself is v2).
- FTP/SFTP, Metalink, multi-mirror parallel downloads from several URLs.
- Tray icon and native notification toasts (needs a Win32 `Shell_NotifyIcon` shim or a third-party
  package; the taskbar window is enough for v1).
- Auto-update, any background service, any cloud account, any telemetry, any analytics, any crash
  reporting endpoint.
- Scheduled downloads and time windows, bandwidth profiles per hour, site-specific rules.
- Dark mode that follows the OS setting automatically (manual toggle only).
- Per-row embedded progress bars in the list (tkinter cannot; numeric column + details pane instead).
- Digest authentication, client certificates, SOCKS proxies (system/HTTP proxy and Basic auth only).
- Cross-platform anything. Non-Windows code paths are not written, not tested, not promised.
- Download acceleration via DNS tricks, TCP window registry hacks, or disabling Windows features.
  No registry "tweaks" that claim to speed up networking: they do not work and they damage the
  user's machine. This is a stated anti-goal so nobody adds it later.

### The one pushback: exclude torrents and video ripping from v1

Recommendation: exclude both, and say so in the README as a documented decision rather than leaving a
hole. Reasoning, briefly: (a) a BitTorrent implementation is not a feature, it is a second engine —
tracker protocol, DHT, peer wire protocol, piece picker, choking algorithm, seeding/ratio semantics —
comparable in effort to the entire HTTP engine, and it drags a public repo into the legal posture of a
torrent client; (b) video-site ripping is a permanent treadmill against signature/cipher changes, it
breaks YouTube's and most sites' terms of service, and circumventing technical protection measures is
separately actionable under 17 U.S.C. §1201 in the US (statute reference; not legal advice — get
counsel if the owner disagrees). The strongest evidence is competitive, not legal: XDM, the most
direct open-source rival, chose to *delegate* video downloading to yt-dlp rather than implement it
(<https://github.com/subhra74/xdm>). Taken together, these two items would roughly double the schedule
and add the only real legal exposure in the product.

### v2 backlog (written down, not silently dropped)

1. Browser extension + native messaging over the existing JSON-RPC (highest user value per day of
   work).
2. Torrent/magnet support — revisit only with a clear legal posture and a separate engine module
   (`engine/bittorrent/`), never in the same process before v2.
3. Video extraction by shelling out to yt-dlp as an optional, user-installed external tool with an
   explicit warning. Do not bundle it (licence + legal posture).
4. FTP/SFTP, Metalink, multi-mirror.
5. Tray icon, OS-native notifications, Windows toast integration.
6. Scheduler with time windows and bandwidth profiles.
7. Digest auth, SOCKS5, client certificates.
8. Optional code signing if the project ever earns it; `winget` promotion.
9. Web UI over the existing RPC (also the escape hatch in K5).

---

## EFFORT

Ranges, with the uncertainty named rather than hidden behind a number.

| Milestone | Optimistic | Pessimistic | What drives the spread |
|---|---|---|---|
| M0 measurement rig + verdict | 1.5 d | 3 d | Writing a knob-rich test server; finding 7 URLs that actually cooperate |
| M1 engine (CLI) | 4 d | 8 d | Protocol edge cases (206/200/416/redirects/auth); throughput tuning |
| M2 resume/crash/retry | 2 d | 4 d | Getting kill-test byte-exactness on the first design |
| M3 GUI | 5 d | 10 d | tkinter layout/theme/Dpi work is the single biggest unknown |
| M4 integrations + limits | 3 d | 6 d | RPC + registry + clipboard edge cases |
| M5 release hardening | 3 d | 5 d | CI on `windows-latest`, artifact testing on a clean VM |
| **Total** | **18.5 d** | **36 d** | |

Not a calendar promise. The two unknowns that could each add days without warning: real-world
throughput tuning (bounded by K1–K3) and tkinter UI polish (bounded by K5).

---

## OPEN QUESTIONS

None block M0. Each is assigned to the milestone that needs the answer, and each has a default I will
proceed with if nobody answers.

| Question | Needed by | Default if unanswered |
|---|---|---|
| Does the owner's ISP cap aggregate bandwidth regardless of connection count? | M0 step 5 | Assumed no; measured by the matrix |
| Which 7 URLs does the owner actually download from (they matter more than mine)? | M0 step 5 | My proposed matrix: Debian ISO mirror, GitHub release asset, OVH, Cloudflare, a vendor driver, a small vendor ZIP, one hostile 429 host |
| Will the owner install the IDM 30-day trial for a fair A/B? | M0 step 7 | Without it, success condition (2) is unmeasurable and the README must avoid a comparative claim |
| Target download folder default and whether config lives next to the exe | M3 | `%USERPROFILE%\Downloads`, config in `%LOCALAPPDATA%` unless `portable.flag` exists |
| Minimum Windows version to support | M5 | Windows 10 1809+ (Python 3.12's own floor); state it in the README |

---

## DECISIONS I NEED FROM THE OWNER

Only three, and only these because they are genuinely the owner's call.

1. **Packaging shape (conflicts with the locked "single .exe").** I recommend shipping `--onedir` zip
   as the headline artifact and `--onefile` exe as a secondary asset, for the AV and cold-start
   reasons in PUBLIC RELEASE item 3. Confirm, or state "onefile only" and I will build to that with
   the cost documented in the README.
2. **The torrent/video-ripping exclusion.** I recommend excluding both from v1 and listing them in
   the v2 backlog. Confirm the exclusion (one word), or overrule it and accept roughly double the
   schedule plus the legal exposure described above.
3. **Whether the "faster than IDM" claim may be dropped from the README** if K2 triggers. I recommend
   pre-approving the fallback wording now, because discovering it after the benchmark means rewriting
   the front page of a public repo under time pressure.

Everything else in this plan is decided: stack, module boundaries, defaults, milestones, test
approach, licence, distribution and v1 scope.
