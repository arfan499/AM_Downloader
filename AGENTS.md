# AM Downloader — project agent notes

AM Downloader: Windows GUI download manager (IDM alternative). Many parallel connections,
bandwidth-saturating segmented downloads, resume, queue, installable desktop app.
Stack: C# / .NET 8 + WPF (recommended, pending user confirmation). Dir:
`D:\softwares\work place\downloader` (folder name is a placeholder; product name is AM Downloader).

## Always on
- `opencode-mem` — cross-session memory.
- `@tarquinen/opencode-dcp` — context compression / compaction.

## Enabled capabilities in this project
- MCP `rea` — reverse engineering / competitor research (~255 tools per request; ACTIVE now).
  Turn it off with `/project-mcp off rea` when the research task is done.
- Plugins: `security-guidance`, `opencode-lazy-loader-v2`, `opencode-parser-lazy`,
  `opencode-project-kit`.
- Skills: on demand (see below). `skill.use *` is deny; no skill is enabled at rest.

## Disabled by default (run `/project-add <name>` to enable)
- `oh-my-embedded-v2`, `opencode-embedded-plugin` (embedded tooling — not needed here)
- MCP `kitesurf` — browser automation, but NO definition exists on this machine. Supply its
  command before it can be enabled.

## Project instructions from the owner
- Research first: before designing, search the internet (use `rea`) for existing similar tools —
  aria2, Motrix, Free Download Manager, pyLoad, JDownloader, Neat Download Manager — study IDM's
  behaviour, then build our own. Do not reinvent what is already solved without saying so.
- Language/stack: pick what is recommended and least error-prone; a combination is acceptable.
  Confirm the choice with the user before writing the engine.
- Goal: maximum parallel connections and maximum usable bandwidth, better than IDM, free.
- Product name: **AM Downloader** (decided 2026-12-04, owner's initials). Folder name
  `downloader` stays as the placeholder path; use AM Downloader in all user-facing strings,
  assembly name, installer, and documentation.
- Model roles: deepseek/deepseek-flash is the brain for design, code and judgement.
  `office/qwen3-30b` (vLLM, http://192.168.1.10:8000/v1) is the preferred FREE worker for subagent
  tasks — pass `model: "office/qwen3-30b"` on the `subagent` call whenever it is reachable.
  `ollama/qwen2.5:7b-32k` (http://127.0.0.1:11434/v1) is the local fallback worker.
  Verified 2026-12-04: office server UNREACHABLE (TCP 8000 closed), ollama reachable.
  Check reachability before relying on the office server; if it is down, do not block — use ollama
  for mechanical work and deepseek for anything that must be correct.
  Measured failure mode: local-model subagents have returned empty responses before, so always
  verify a worker's output by reading the artifact, never by trusting its summary.

## Capability inventory — READ THIS BEFORE ASSUMING SOMETHING IS MISSING
- `.opencode/AVAILABLE.md` lists EVERY plugin, MCP server and skill installed on this computer,
  each marked `[on]` or `[off]` for this project.
- Never conclude "not available" without checking that file first.

## Capabilities - AUTOMATIC
- SKILLS ARE ON DEMAND. Nothing is enabled at rest. When a task needs one: add
  `{ "action": "skill.use", "resource": "<id>", "effect": "allow" }` after the `deny *` line in
  `.opencode/opencode.jsonc`, say so in one line, do the work, then delete that allow in the same
  turn you report the task done. Never write a per-skill `deny` (absence of an allow is "off").
  Skill IDs are discoverable from `~/.config/opencode/skills/`, `~/.agents/skills/` and
  `~/.config/opencode/skill-packs/`.
- NEVER WORK BLIND OR DEGRADED: if a task would clearly go better with a capability that is
  `[off]`, say so in ONE line, name it from `.opencode/AVAILABLE.md`, enable it with
  `/project-add <name>`, and continue.
- MCP SERVERS ARE DORMANT, NOT LOADED, except `rea` which was enabled for this project. An
  enabled one injects every tool schema it exposes into EVERY request. When a task needs one:
  `/project-mcp on <name>`, do the work, `/project-mcp off <name>` in the same turn you report
  done. Never leave one on "just in case". `rea` should be switched off as soon as the
  competitor-research task is finished.
- `opencode-mem` and `@tarquinen/opencode-dcp` are always on and are not removed without explicit
  insistence. `opencode-swarm` is permanently removed (global LOCKED OUT block) — never include it.

## Session memory — AUTOMATIC (never wait to be asked)
- SESSION START: `.opencode/PROGRESS.md` is auto-loaded; open with one line confirming the goal
  and next action. If it is missing, create it.
- TWO FILES: PROGRESS.md is the <= 80 line briefing; PROGRESS-FULL.md is the uncapped history and
  is NOT auto-loaded.
- AFTER EACH COMPLETED TASK: update Current state + Next and bump the `updated:` line in
  PROGRESS.md, and append a detailed entry to the TOP of PROGRESS-FULL.md `## Task log`.
- CONTEXT MISSING OR SUSPICIOUS: read `.opencode/PROGRESS-FULL.md` FIRST, then act. Never ask the
  user to re-explain what is already written there.
- WHEN WORK IS INTERRUPTED or the user signals a handoff/model switch: run `/handoff`.
- IF THE FILES AND GIT DISAGREE: trust git, fix both files, say what you corrected.
- COMMIT `.opencode/` with the project so memory survives clones.

## Working rules — AUTOMATIC (same force as above)
- VERIFY BEFORE "DONE": run the exact build/test/lint commands recorded in PROGRESS.md §Stack;
  never a guessed alternative. If they fail or cannot run, say so; never claim done untested.
- REUSE BEFORE ADDING: search the repo for an existing helper/type before writing a new one.
- SMALL COMMITS: one commit per completed task; message says what changed and why.
- LOCAL ONLY: never edit `~/.config/opencode/` from inside a project. Capability changes go
  through `/project-add` / `/project-remove`.
- NO SECRETS in tracked files — env vars only.
- Something looks off? Run `/project-check`, then `/project-doctor`.
