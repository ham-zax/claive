# Engines, Policy, and Claude Budget Recovery

Check `claive engines --json` and `claive engine config NAME` before launching; do not hardcode models or efforts.

## Capability matrix

Workers load each engine's configured tools and profile.

| Engine | Read-only | Web | Steering | Fork | Step cap | `extra_args` |
|---|---|---|---|---|---|---|
| `claude` | Soft instruction | Native settings | Stream JSON | Yes | Refused | Yes |
| `codex` | Read-only sandbox | Native settings or `--web` | App Server | Yes | Refused | Exec only |
| `pi` | Soft instruction | `--web` refused | RPC | Yes | Refused | Yes |
| `agy` | Soft instruction | Refused | Refused | Refused | Refused | Yes |
| `muse` | `:read-only` profile, `--disable-write` | Native settings | Refused | Refused | Opt-in | Yes |

## Engine-specific notes

- **Use `--require-read-only`** when read-only enforcement is a hard requirement (Claude, Pi, and AGY use soft instructions without hard write barriers).
- **Claude** loads native permissions, hooks, tools, and instructions.
- **Codex** loads the selected profile by default. `CLAIVE_CODEX_USE_USER_CONFIG=0` requests isolation and overrides `engines.codex.user_config`. The App Server bridge rejects interactive approvals. Steering and fork require empty `extra_args`.
- **Pi** loads its configured extensions and tools. `--model` selects a model for that worker and its follow-ups.
- **AGY:** Accepts full slugs or family stem + `--effort` (`--model gemini-4-hydrogen --effort high`). Usage totals are aggregate telemetry, not discrete model calls.
- **`extra_args`:** Accepts nonempty strings (refuses `--` and Claive-owned flags).

## Claude budget mode and recovery

- Set `engines.claude.budget: true` to enable Claude context budgeting. `--output-schema` turns it off for that launch.
- At the stop limit, Claive denies further tool calls via `PreToolUse`, captures a `[claive-handoff]` (requires a nonblank `## Owed to the parent` section), and continues silently (`wake: false` on `budget_handoff`) up to `max_handoffs`, after which it exits `3` (`budget_limit`).
- **On `exit 3` (`budget_limit` / `budget_recovery`):**
  1. Read `claive show ID --json` for artifact paths and restore any missing or corrupt inputs.
  2. Resume a reusable worker with `claive answer ID` or `followup`, or launch a fresh worker from the saved handoff context.
  3. An unanswered `ask` stays open across a budget pause: retry the same question ID and schema after recovery (its original deadline still applies).
  4. Treat intermediate handoffs as recovery state, not final answers; verify claims before accepting.
