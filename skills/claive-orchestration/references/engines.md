# Engines and Policy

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

## After a Claude Code or Codex upgrade

- Models and efforts come from the installed CLI. A new model needs no Claive change, only the user's `engines.<name>.models` allowlist.
- Run `claive engine check`. It reports retired models and removed options, and lists options reachable through `extra_args`. Add `--live` for one small real turn per engine.
