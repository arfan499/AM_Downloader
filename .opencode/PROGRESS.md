# PROGRESS — AM Downloader
full: .opencode/PROGRESS-FULL.md — detailed history (not auto-loaded; read it when a detail here is missing)
updated: 2026-12-04 · deepseek/deepseek-flash

## Goal
AM Downloader: Windows GUI download manager in the spirit of IDM but faster and free — many
parallel connections, saturate available bandwidth, installable desktop app, clean resume/queue UI.

## Current state
RELEASE CANDIDATE. AM Downloader v0.1.0 builds, runs and downloads correctly.
Verified by the orchestrator, not taken from a child:
- `python -m unittest discover -s tests -t .` -> 163 tests, OK (unit + integration, no internet)
- `dist\AMDownloader\AMDownloader.exe --smoke` -> 0; `dist\AMDownloader-portable.exe --smoke` -> 0
- both exes downloaded a 32 MiB file from the local test server, `--conns 4`, exit 0, SHA-256 matched
- sizes: onedir 27 MB, onefile 11.5 MB; `compileall` clean
Two packaging bugs found and fixed by running the exe (not by reading the build log):
PyInstaller `--windowed` sets `sys.stdout = None`, which crashed the GUI at startup and the CLI on
its first print. `_ensure_streams()` now falls back to `os.devnull`.
Commits: `74c8f95` (engine), `4463097` (GUI + packaging + docs), `201c41f` (memory),
`18c8b91` (probe 429 retry). Branch `main`, tree clean.
Release artifacts built from the final engine and re-verified after the last change:
- `dist\AMDownloader\` (onedir) and `dist\AMDownloader-0.1.0-windows-onedir.zip` (950 entries, zip test clean)
- `dist\AMDownloader-portable.exe` and `dist\AMDownloader-0.1.0-windows-portable.exe` (11.5 MB)
Both exes: `--smoke` exit 0, and a 32 MiB download at `--conns 4` exit 0 with SHA-256 match.
Final suite: 164 tests, OK on two consecutive runs, ~8 s.

## Next action
1. BLOCKED ON OWNER: create the empty GitHub repo `am-downloader` (or give a token), then
   `git remote add origin git@github.com:arfan499/am-downloader.git && git push -u origin main`.
2. Then: attach `dist\AMDownloader-portable.exe` and the onedir zip to a GitHub Release.
3. Optional polish: socket ResourceWarning at `engine/worker.py:181`; the CLI summary line prints
   "fetched: 0 B" (display bug only).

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
