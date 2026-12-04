# PROGRESS-FULL — downloader
Detailed, uncapped history. NOT auto-loaded. Read this when the briefing is thin or a decision
has no rationale recorded.

updated: 2026-12-04 · engine M1/M2 green (143 tests, 64 MiB E2E byte-exact)

## Decisions

### 2026-12-04 — Project scaffolded
- User request: "Windows application GUI based similar to IDM, but IDM is slow and paid. I want
  my own, it can connect as many as possible and give as much available bandwidth. Language — use
  whichever is recommended and better and less error-prone, or a combination."
- Interview answers (verbatim intent, not cleaned up):
  - Presets: user ticked none, web, python, docs and ios together, saying "it is a software based
    project and I want an installable software". Treated as "no restriction"; only the `web`
    preset had real effect and it adds nothing beyond MCP kitesurf, which is not defined on this
    machine. `embedded` was deliberately NOT selected, so embedded plugins stay off.
  - MCP: kitesurf + rea. rea is defined in the registry and was written into this project's `mcp`
    block with `enabled: true`. kitesurf has NO definition anywhere on the machine
    (`commands/project-mcp.md` registry documents only `rea`), so it could not be enabled without
    inventing a command. Deferred, not silently dropped.
  - Plugins: security-guidance, opencode-lazy-loader-v2, opencode-parser-lazy,
    opencode-project-kit. Deliberately excluded: oh-my-embedded-v2, opencode-embedded-plugin.
  - Model: "use deepseek as brain, ollama and office as workers" -> project pins
    deepseek/deepseek-flash and records the worker models for subagent use.
  - Instructions: research the internet first (use rea) for similar existing tools, look at IDM,
    then develop our own. Product name undecided; must be catchy.
- Stack recommendation (inferred, not verified by benchmark): C# .NET 8 + WPF for the shell, with
  a segmented HTTP engine on SocketsHttpHandler. Rationale: GUI cost is the dominant risk for a
  polished installable Windows app; managed async I/O is sufficient for bandwidth saturation at
  consumer line rates; C++/Rust adds build and memory-safety cost for no measured gain.
  Must be confirmed by the user before implementation.

### 2026-12-04 — Product name: AM Downloader
- Owner chose **AM Downloader** after a naming shortlist (advisor: Winch, Bellows, Capstan were
  the shortlist; AM Downloader is the owner's own pick — initials-based, no collision research
  was requested or performed).
- Consequence: user-facing strings, assembly name, installer product name, window title, docs and
  winget package ID use "AM Downloader". The repository folder `downloader` is only a path and is
  not renamed; renaming it later is a cheap git move but unnecessary now.
- Unverified: whether "AM Downloader" collides with an existing product or registrable domain.
  Not checked, because the owner decided without asking for a search.

## Task log

### 2026-12-04 — Engine M1/M2 green (agent: builder)
Files: `src\amdownloader\**` (engine, fs, store, util, cli), `tools\testserver\server.py`,
`tests\{support.py,unit\*,integration\*}`, `.gitignore`.
Commands run (verified in this session):
- `.\.venv\Scripts\python.exe -m compileall -q src` -> exit 0.
- `.\.venv\Scripts\python.exe -m unittest discover -s tests -t . -v` -> `Ran 143 tests`, `OK`,
  exit 0 (119 unit + 24 integration; integration had 0 failures).
- E2E: testserver 64 MiB, `amdownloader.cli URL -o out.bin --conns 4 --db s.db --quiet` ->
  exit 0, expected == actual SHA-256 `2384eda71bfebfc4cbb9077db7fe9879616a4f51c308b8814c99ccac487a9fac`,
  size 67108864.
Must-test cases now present and passing: fold-back byte-exactness (claimed-neighbour refusal +
`test_unclaimed_fold_is_byte_exact` + aggressive-fold engine run), validator change mid-flight
(`test_validator_change_mid_flight_restarts_with_the_new_payload`, restart >= 1, new payload
byte-exact), lying server (Content-Range +500, truncated body, Content-Encoding on a ranged
response; engine ends in `PermanentError` and never creates the destination), cross-host redirect
(`test_redirect_target_never_sees_origin_credentials`: origin sees creds, target sees none),
hostile `Content-Disposition` (`test_hostile_content_disposition_stays_inside_target`).
Defects found and fixed while finishing:
1. `fs/partfile.py commit()`: `os.fsync` on a `"rb"` handle -> `EBADF` on Windows at 100%. Now
   `os.open(..., os.O_RDWR)` + try/finally `os.close`; regression test
   `test_commit_fsyncs_with_writable_descriptor`.
2. `engine/worker.py _transfer()`: a validation failure left the response body unread, so the
   next attempt on the reused keep-alive socket parsed body bytes as a status line
   (`TransientError` with binary in the message; flaky). Now any failure closes the connection.
3. `engine/httpc.py` + `planner.DownloadPlan.credentials_allowed` + `download.py`: redirects
   dropped credentials only while following a redirect; workers later re-sent origin
   `Authorization`/`Cookie` to the redirect target. The engine now strips them when the plan's
   final URL is a different origin.
4. Test harness only: `tests/support.py ROOT` had one `.parent` too many, so the CLI subprocess
   got a bad `PYTHONPATH` and `No module named amdownloader`; resume test could never progress.
Test expectations corrected (not source): `sanitize_filename("/etc/passwd") == "passwd"`;
`scheduler.dial_down(1)` returns True when only worker 0 remains (`worker_id >= allowed_workers`).
Deviations: `engine/download.py` is an orchestrator module not in the plan map; added because
scheduler/worker stay network/queue focused while download owns lifetime, checkpoints and
restarts. Nothing committed (not a git repo here).

### 2026-12-04 — Spike verdict (agent: builder, verified by orchestrator)
Files: `spike\range_server.py`, `spike\bench.py`, `spike\test_spike.py` (stdlib only).
Orchestrator re-ran both gates itself:
- `.\.venv\Scripts\python.exe -m unittest discover -s spike` -> `Ran 14 tests ... OK`, exit 0.
- `.\.venv\Scripts\python.exe spike\bench.py --size-mb 32 --delay-ms 40` -> full GET 1.59 MB/s,
  1 conn 1.57, 4 conn 6.27, 8 conn 12.72, 16 conn 25.28 MB/s; `hash verification: 5/5 runs
  byte-identical`; exit 0. At 10 ms throttle the same run reached 90.22 MB/s at 16 connections.
FINDING THAT CHANGES THE ENGINE: `socketserver.TCPServer.request_queue_size` defaults to 5, so 16
simultaneous connects overflow the listen backlog and each dropped SYN costs ~500 ms (Windows SYN
retransmit). The first 16-connection run was 15x SLOWER for this reason alone. Consequence for the
real app: stagger connection establishment and retry on connect timeout; do not open 16 sockets in
one burst. A real server with a small backlog will stall the same way.
Second finding: on an unthrottled loopback more connections stop helping and then hurt (best at 8,
16 worse than 4). Connection count must come from measured per-connection throughput, never a
hardcoded default of 16.

### 2026-12-04 — Name recorded (agent: orchestrator)
Files changed:
- `.opencode/PROGRESS.md` — title and Goal now "AM Downloader"; Current state records the name
  decision and that the folder name stays `downloader`.
- `.opencode/PROGRESS-FULL.md` — decision entry added.
- `AGENTS.md` — header updated; owner instruction line now states the fixed product name.
Verified: `Get-Content` line counts unchanged in shape; no code exists, so no build to run.

### 2026-12-04 — Scaffold (agent: orchestrator)
Files created:
- `.opencode/opencode.jsonc` — policies: plugin.use deny *, always-on allows (opencode-mem,
  @tarquinen/opencode-dcp), then the four chosen plugin paths; mcp.use deny * + allow rea; skill.use
  deny * only (skills on demand); skills path = skill-packs parent; instructions = PROGRESS.md;
  project-local `mcp.rea` definition (enabled: true); model deepseek/deepseek-flash.
- `.opencode/AVAILABLE.md` — inventory (1 MCP, 8 plugins, 18 core skills, 186 agent skills,
  66 pack skills).
- `.opencode/PROGRESS.md` — briefing, under the 80-line cap.
- `.opencode/PROGRESS-FULL.md` — this file.
- `AGENTS.md` — project rules.

Verified: directory was empty before scaffolding (0 entries). Global config read from
`~/.config/opencode/opencode.json` and `.jsonc`. Skill counts measured with Get-ChildItem.

Known defects / carried uncertainty:
- `@tarquinen/opencode-dcp` is in the always-on policy but its global entry is commented out in
  `opencode.json` `_disabled_plugins` after a 2026-11-30 setup stall that caused 503s. The allow
  is dormant until it is reinstalled. Not removed from the project because the protocol makes it
  always-on.
- `kitesurf` MCP: no definition exists, so no allow was written. Needs a command array from the
  user, added to the `project-mcp.md` registry.
- No build/test commands exist yet; PROGRESS.md §Verification is TBD on purpose.

## Gotchas

### KNOWN FLAKE (CLOSED 2026-12-04)
`test_429_dials_down_and_still_completes` was non-deterministic: it relied on two sockets
overlapping, so it took up to 63 s and failed 2 of 3 runs. It is now deterministic.
Two things were wrong, and only one was the test:
1. TEST: replaced the concurrency-dependent setup with a server knob that answers the first N
   *ranged* GETs with 429 (`--fail-429-ranges`), skipping the probe's `bytes=0-0`. 5/5 passes
   in 0.4 s each.
2. ENGINE, a real defect: `planner.probe()` had no retry, so a 429 on the very first request
   raised `RateLimited` straight out of `Download.run()` and killed the download. Any host that
   throttles your first request was un-downloadable. Fixed with a bounded retry
   (`MAX_PROBE_ATTEMPTS = 4`, honouring Retry-After, capped at 5 s), and covered by a new
   regression test `test_429_on_the_probe_is_retried_not_fatal`.
Suite is now 164 tests, ~8 s, green on two consecutive full runs.
Still open: `ResourceWarning: unclosed <socket ...>` at `engine/worker.py:181` on the retry path.

- Windows GUI distribution: single-file publish requires `--self-contained` for machines without
  .NET; MSIX needs a signing certificate. Decide packaging before the first release build.
- Bandwidth saturation is usually limited by server-side per-connection limits, not by the client;
  segmentation count must be tunable and adaptive, not hardcoded.
- Antivirus and Windows Defender can halve write throughput on many small segment writes; batch
  writes and use preallocated files.

## Archived session log
(none yet)

## Handoffs
(none yet)
