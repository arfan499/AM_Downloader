# AVAILABLE CAPABILITIES (global inventory, 2026-12-04)
Everything below is installed on this machine. `[on]` = enabled in this project.
To enable one: `/project-add <name>`. To disable: `/project-remove <name>`.
Always on, never removed: `opencode-mem`, `@tarquinen/opencode-dcp`.

## MCP servers
- [on]      rea - reverse engineering / decompile / find similar tools (~255 tools, very heavy; ACTIVE in this project right now)
- [dormant] kitesurf - browser automation (~35 tools, heavy) - NO definition exists on this machine yet, so it cannot be enabled; supply its command to /project-mcp and add it to the registry first

MCP servers are defined but disabled (`enabled: false`): zero tokens until a task needs one.
Activate with `/project-mcp on <name>`; deactivate with `/project-mcp off <name>` when done.

## Plugins
- [on]  opencode-mem — cross-session memory (ALWAYS ON; loaded from C:/Users/Arfan Mahmood/.config/opencode-plugins/opencode-mem-local/node_modules/opencode-mem)
- [on]  @tarquinen/opencode-dcp — context compression / compaction (ALWAYS ON by policy; the global entry is currently commented out after a 2026-11-30 setup stall, so this allow is dormant until it is reinstalled)
- [on]  C:/Users/Arfan Mahmood/.config/opencode-plugins/security-guidance — security reminders
- [on]  C:/Users/Arfan Mahmood/.config/opencode-plugins/opencode-lazy-loader-v2 — lazy plugin activation
- [on]  C:/Users/Arfan Mahmood/.config/opencode-plugins/opencode-parser-lazy — document/PDF parser tool (lazy format imports)
- [on]  C:/Users/Arfan Mahmood/opencode-project-kit — /project-* commands and protocols
- [off] C:/Users/Arfan Mahmood/.config/opencode-plugins/oh-my-embedded-v2 — embedded toolchain, flashing, serial, cppcheck
- [off] C:/Users/Arfan Mahmood/.config/opencode-plugins/opencode-embedded-plugin — embedded helper

## Skills
Everything here is [on] — all skills are enabled. Two globally auto-discovered sources need no
project config (`~/.config/opencode/skills/` core and `~/.agents/skills/` agent-skills library);
packs come from the single `skills` path in the project config. Invoke any by ID with the
`skill` tool; skills bundled by plugins are listed under those plugins instead.

### Core (`~/.config/opencode/skills`, 18)
- [on]  fpga-* (8): fpga-dev-lifecycle, fpga-functional-spec, bitstream-and-bringup, cocotb-verification, functional-coverage-closure, market-order-entry-conveyor, pcap-traffic-analysis, rtl-authoring-ultrascale, simulation-workflow, synthesis-implementation-vivado, timing-closure-ultrascale, uvm-testbench-generation, ultra-low-latency-transceivers — FPGA flow
- [on]  esp32, esp32-arduino — ESP32 firmware
- [on]  skill-library-authoring — authoring Claude Code skill libraries
- [on]  references, zz-probe — local helper dirs

### Agent library (`~/.agents/skills`, 186)
- [on]  architecture-patterns, architecture-decision-records, api-design-principles, auth-implementation-patterns, error-handling-patterns, memory-safety-patterns, debugging-strategies, code-review-excellence
- [on]  python-* (20): project-structure, code-style, testing-patterns, error-handling, type-safety, packaging, performance-optimization, observability, resilience, resource-management, configuration, background-jobs, design-patterns, anti-patterns, async-patterns, uv-package-manager
- [on]  typescript-advanced-types, nextjs-app-router-patterns, react-modernization, react-state-management, nodejs-backend-patterns, javascript-testing-patterns, e2e-testing-patterns
- [on]  rust-async-patterns, go-concurrency-patterns, dotnet-backend-patterns, modern-javascript-patterns
- [on]  sql-optimization-patterns, postgresql-table-design, database-migration, redis/db/queue families
- [on]  security: sast-configuration, secrets-management, stride-analysis-patterns, threat-mitigation-mapping, attack-tree-construction, security-requirement-extraction
- [on]  desktop/GUI: responsive-design, interaction-design, visual-design-foundations, design-system-patterns, web-component-design, mobile-ios-design, mobile-android-design
- [on]  windows/packaging/CI: github-actions-templates, gitlab-ci-patterns, monorepo-management, bazel-build-optimization, dependency-upgrade, changelog-automation
- [on]  research/ops: incident-runbook-templates, postmortem-writing, on-call-handoff-patterns, slo-implementation, prometheus-configuration, grafana-dashboards, distributed-tracing
- [on]  plus the remaining library skills (agents, data, ML, cloud, web3 families) — all enabled

### Packs (`~/.config/opencode/skill-packs`, 66)
- [on]  gstack-* (62): gstack-qa, gstack-review, gstack-ship, gstack-spec, gstack-plan-*-review, gstack-design-*, gstack-ios-*, gstack-scrape, gstack-verify, gstack-learn — grouped
- [on]  karpathy-guidelines — coding discipline guidelines
- [on]  reverse-engineer-anything — REA workflow for native/managed/Electron targets
- [on]  FpgaSkills/* (14) — same IDs as the core FPGA skills; the pack copy wins by precedence
