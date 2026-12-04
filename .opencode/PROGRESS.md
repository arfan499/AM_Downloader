# PROGRESS — AM Downloader
full: .opencode/PROGRESS-FULL.md — detailed history (not auto-loaded; read it when a detail here is missing)
updated: 2026-12-04 · deepseek/deepseek-flash

## Goal
AM Downloader: Windows GUI download manager in the spirit of IDM but faster and free — many
parallel connections, saturate available bandwidth, installable desktop app, clean resume/queue UI.

## Current state
Engine M1/M2 COMPLETE and verified. Name DECIDED: AM Downloader.
`python -m unittest discover -s tests -t . -v` -> `Ran 143 tests ... OK`, exit 0 (unit +
integration, no internet; all network tests use `tools\testserver`).
E2E: 64 MiB from the local testserver, `--conns 4`, CLI exit 0, SHA-256 matches the served
payload (`2384eda7...487a9fac`). `python -m compileall -q src` exit 0.
P0/P1 fixes landed: fold-back hole (claimed neighbour refused), `If-Range` on every ranged
request + `ResourceChanged` restart, strict Content-Range/Length/Encoding validation, redirect
credential drop (now also applied by the engine to the final URL), single-writer SQLite,
`shutdown(SHUT_RDWR)`, filename safety, `halve_largest` floor, fsync-before-persist.
Integration tests also caught two real defects, fixed: `os.fsync` on a read-only handle
(EBADF at commit) and keep-alive reuse after an unconsumed error body (desynced socket).
Spike numbers still prove MECHANICS only, not "beats IDM".
Plan: `plans/am-downloader.plan.md` (931 lines, M0-M5). Deviation: `engine/download.py` is an
extra orchestrator module not in the plan module map (probe -> part -> workers -> commit,
restart policy, checkpoints).

## Next action
1. GUI (M3) -> packaging (`--onedir` + `--onefile`) -> README/LICENSE polish -> github push.
2. Optional: replace the fixed `--conns` default with measured per-connection throughput
   (spike finding: more connections can hurt on an unthrottled host / after HTTP 429).

## Stack (DECIDED 2026-12-04, forced by the machine)
- **Python 3.12 + tkinter/ttk** GUI, stdlib-only engine (threading + http.client), SQLite state,
  PyInstaller `--onefile --windowed` for the portable exe.
- Why not C#/.NET: `dotnet`, `msbuild`, `csc` are all absent (verified); VS2019 Professional has no
  MSBuild; the shell is not elevated so a winget SDK install cannot complete unattended.
- Verified present: Python 3.12 (`C:\Program Files\Python312\python.exe`), pip 25.0.1, tkinter 8.6,
  Node.js, git 2.56, winget 1.29.
- Rejected: Electron (payload/memory for an I/O-bound app), Go/Rust (no toolchain), C++/Qt (no
  compiler and weeks of GUI work for zero throughput gain).
- Release: MIT license, portable exe, unsigned (SmartScreen warning must be documented).

## Verification commands
- tests: `python -m unittest discover -s <dir> -v`
- spike bench: `python spike\bench.py --size-mb 32`
- build (exe): `pyinstaller --onefile --windowed --name AMDownloader src\amdownloader\__main__.py`

## Memory model
- Brain: deepseek/deepseek-flash (this project's pinned model) — design, code, judgement.
- Free workers, preferred in this order (owner instruction: use the free server as much as possible,
  including inside subagents):
  1. `office-brain/qwen3-122b` — :8004, heavy judgement. Verified UP 2026-12-04.
  2. `office-worker/qwen3-30b` — :8000, bulk extraction/classification. Verified UP.
  3. `ollama/qwen2.5:7b-32k` — http://127.0.0.1:11434/v1, local fallback. Verified reachable.
  Provider ids are already declared in the global config — pass one as the `model` on a `subagent`
  call; no config change is needed. Health check (all five endpoints incl. bge-m3, bge-reranker,
  qwen3-vl): `powershell -NoProfile -File ~/.config/opencode/scripts/models-health.ps1`
  Manual: `~/.config/opencode/free-models.md`. Cold start 25-120 s, so allow a 300 s timeout; the
  host loads only ONE chat model at a time; send `enable_thinking=false` for structured output.
- Rule: mechanical/bulk subtasks go to a free model; anything whose correctness matters stays on
  deepseek. Always verify a worker's artifact by reading the file.

## Notes
- `rea` MCP is ACTIVE in this project (~255 tools per request). Turn it off with
  `/project-mcp off rea` once the competitor research is finished.
- Capability inventory: `.opencode/AVAILABLE.md`. Never claim a tool is missing without reading it.
