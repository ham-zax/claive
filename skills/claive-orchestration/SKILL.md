---
name: claive-orchestration
description: Operate Claive workers across Pi, Codex, Claude Code, OpenCode, and Antigravity. Use plain claive for bounded delegation or fan-out; use claive-orch for verifier-gated refinement. Covers worker lifecycle, reuse, engines, waiting/notifications, and verification.
---

# Claive orchestration

Use Claive only when authorized by the host and assignment. The parent verifies the worker’s evidence within its delegated role. In Conductra the Director retains architecture and final integration. Resolve model and effort from the explicit request, live engine support and applicable Conductra profile. Report conflicts before substitution.

Checkout and docs live at `/home/hamza/repo/claive` (laptop) or `/home/ubuntu/repo/claive` (ARM). Paths such as `docs/...` and `reference/...` resolve there; paths under `references/...` belong to this skill.

## When to delegate, and worker reuse

- Respect your host's delegation rule (ask first if your `AGENTS.md` or `CLAUDE.md` requires it).
- Delegate when isolated execution, parallel coverage, or an independent check clearly beats doing the work inline. Keep small, tightly coupled, or design-fluid work inline.
- **3-question routing gate before orchestrating:** (1) Can a cheap model or `jevify` pass **solo**? If yes, run it directly instead of wrapping it in an orchestrator. (2) Is the work **parallelizable/independent**, **quota-constrained**, or a **hidden-procedure task with an objective check** where cheap solo produces plausible-looking failures? If no, keep it **solo frontier** (line count alone is a poor gate). (3) When handing off across separate CLIs (no shared trajectory or prompt cache), pass a **concrete repro/first-edit diff + exact `file:line` pointers + executable check** (and keep bulk reading cheap-first), not a prose `plan.md` postcard. Reserve mid-trajectory `/prewalk` swaps for same-provider harnesses that keep the conversation and cache.
- Before launching, verify the deliverable, the check that proves it, and why delegation beats inline work. When the user explicitly asks to delegate, do not refuse over ceremony; surface missing checks or risks and proceed.
- **Reuse for context and prompt caching:** Reuse an active worker (`claive followup`, `send`) when its loaded context and prompt cache still serve the scope, especially across continuous work or short interruptions. Start fresh only when the repo or task shifts substantially, stale assumptions interfere, or heavy compaction clouds it.
- Batch coherent slices into one brief with all target files, checks, and acceptance criteria instead of dripping micro-follow-ups. If a worker needs more than ~10 follow-ups, reassess the slice.

## Engines, models, and config

- Never rely on hardcoded model rosters. Run `claive engines --json`, `claive models NAME`, and `claive config check` for live enabled engines, defaults, per-model efforts (`default_model_efforts`, `disabled_model_efforts`), and `fallback_models`.
- Config lives at `$CLAIVE_CONFIG`, else `config.yaml|yml|json` in `~/.config/claive/`. Do not edit the shared file while another agent runs: copy it and export `CLAIVE_CONFIG` for isolated parallel waves, or pass `--set '{...}'` for single-worker overrides.
- Passing `--model` on Pi remembers it as Pi's global default; AGY also accepts a family stem plus `--effort` (e.g. `--model gemini-4-hydrogen --effort high`).
- Check cost with `claive usage --all --since 12h` (host) and `claive usage ID --json` (worker). Pass `--no-fallback` to suppress configured `fallback_models` (`--enable-steering` and non-default `--provider` suppress them automatically).

## Launch, wait, and wake reliably

- **T3 Code:** Follow the host’s required route and wait instructions first. Only where direct CLI is permitted, use `claive run` in a managed shell command for one-shot work and yield so T3 can wake the parent when the command exits. For reusable or detached workers, track a persistent `claive wait ID --heartbeat 600 --persistent --timeout 1800` for each assigned turn. See [host wait mechanics](references/hosts-and-waits.md#t3-code-direct-cli).
- **Identity and scoping:** Pass `--alias NAME` (`--reuse-alias` safely rebinds a settled alias with no open `ASK` or unaccepted dirty worktree). Launches auto-tag `parent_session` from harness env (`$CLAUDE_SESSION_ID`, `$CODEX_THREAD_ID`, `$ANTIGRAVITY_CONVERSATION_ID`, `$OPENCODE_SESSION_ID`, `$PI_SESSION_ID`) or `--session S`.
- **Detached launches do not auto-wake idle turns:** `claive start`, `open --detach`, and `batch start` exit `0` in ~50ms. Before ending a turn with active non-parked workers, arm a background `claive wait` (reactive harnesses) or wait in-turn (non-reactive harnesses); otherwise use `claive park ID` (`--park`) for intentional handoffs.
- **Choose persistent vs reactive `--heartbeat` waits:** `inotify` wakes in `<5ms` on settlement (`0` done, `1` failed, `3` `ASK`). On reactive background commands (`AGY`, `Claude Code`), omit `--persistent` (`claive wait ID1 ID2 ... --all --heartbeat 600 --timeout 1800`, `--any` for first settled) so `exit 125` wakes the idle turn with a compact progress preview (`phase`, `steps`, `changed_files`, `active_tool`) and the exact `Re-arm wait:` command. On managed-shell or in-turn CLI waits (`T3 Code`, `Codex`, foreground shells), add `--persistent` (`claive wait ... --heartbeat 600 --persistent --timeout 1800`) to stream previews to `stderr` until settlement or `--timeout` (`124`) without exiting `125`.
- **Inspect without fighting sandboxes:** Use `claive show ID --json`, `claive list --active`, `claive inbox --session S [--since-seq N]`, `claive peek ID`, or `claive-mcp` (`claive_wait` with bounded `timeout <= 300` and optional `persistent: true` or one-shot `heartbeat`, plus `claive_list`). Do not call `read_file` on `~/.local/state/claive/.../status.json` from workspace-sandboxed sessions.
- **Bound and rescue turns:** Always pass `--turn-timeout`. Use `--tool-idle-timeout SECONDS` or `claive interrupt-tool ID` to abort only a hung silent child tool so the worker recovers. Never `cancel` a working worker blindly: `claive steer` or `send` for a summary first.
- **Questions (`exit 3`):** An `ASK` turn pauses with `needs_parent`; reply on reusable workers with `claive answer ID --message ...`. Workers cannot launch claive workers (`CLAIVE_WORKER_ID` guard).

## Team and account selection

For configured teams, inspect `claive team status NAME --json` and confirm the workspace and session before sending a related follow-up. A rebound alias can point to a different worker. Check the installed commands before using these options on another host.

For local Codex or AGY launches, use only authorized profiles. The optional `account_profiles` pool can change the account before execution while preserving model and effort. `--no-fallback` controls model choice only. A Codex follow-up moves to the next account with its conversation; `claive engine accounts` shows usage and resets without using tokens. Pin the launch with `CODEX_HOME` or `GEMINI_HOME` when account choice must stay fixed. Inspect the outcome before any retry.

## Worktrees, checks, and acceptance

For explicit local IDs with configured checks, `claive wait ID --verify` or `claive wait ID1 ID2 --all --verify` runs verification on successful settlement. Inspect the verification result before acceptance. Skip a duplicate verify when the same turn and inputs already passed.

- **One writer per isolated worktree:** Pass `--worktree` (all engines). Add `--carry-dirty` to copy uncommitted parent edits without committing, `--link-deps` to symlink `.venv`/`node_modules`, and `--worktree-setup CMD` for one-time setup. Clean up with `claive worktree list` / `clean --dry-run`.
- **Declare checks and ownership at launch:** Pass `--check NAME=CMD` (pipelines/`cd` auto-wrap in `bash -lc`) or `--checks-file` (`[...]` or `{"checks": [...]}` with `"command"` or `"shell"`), plus repeated `--owned-path`. For implementation/edit tasks, also pass `--require-changes` (or `require_changes: true` in `claive_start`) so `claive verify ID` runs the built-in `workspace-changes` check and fails silent no-op turns (cannot be bypassed by `--check` manual attestation; incompatible with `--read-only`). Add `--verify-in-worktree` when checks need `.git`, `node_modules`, or `.venv` (newly created gitignored build outputs like `dist/` do not fail mutation checks).
- **Separate execution, verification, and acceptance:** After settlement, inspect `claive show ID --json`, run `claive verify ID`, and integrate/accept with `claive apply ID --close` (or `claive accept ID`). `claive apply` and MCP `claive_apply` enforce verification and ownership gates; do not bypass them with `worktree apply` or invent `--exception` to pass a failed mandatory check.

## References (load only when needed)

- `references/hosts-and-waits.md` — Per-harness wait/hook recipes (`AGY`, `Claude`, `Codex`, `Pi`, `OpenCode`, `T3 Code`), `claive hook`, push sinks (`--notify-worker`, `notifications.sinks`), `claive-mcp`, and peer/scheduled messaging (`send`, `ask`, `conversation`, `schedule`).
- `references/engines.md` — Engine capability table (`claude`, `codex`, `pi`, `agy`, `muse`), sandbox/config flags, `extra_args`, and the check to run after a CLI upgrade.
- `references/ladder.md` — `claive-orch` verifier-gated ladder (`init`, `next`, `integrate`, `cleanup`), parallel fan-out, `claive-memcap`, and quota fallbacks.
