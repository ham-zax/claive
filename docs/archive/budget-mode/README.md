# Claude context budget mode (archived 2026-12-29)

Budget mode warned a Claude worker as its context grew, stopped it at a limit, made it write a
handoff, and continued in a new session to save tokens. It was off by default and is now removed
from the runtime. Claude Code manages its own context.

- [design.md](design.md): full specification.
- [live-test.md](live-test.md): live evidence and procedure.

The last commit with the working code is `bd34274`. The main parts there are
`bin/claivelib/budget.py`, the `budget` paths in `cli.py`, `config.py`, `asking.py`, `steering.py`,
`inbox.py` and `engines/claude.py`, and `tests/test_claude_budget.py` and `tests/test_budget_config.py`.
To read one file: `git show bd34274:bin/claivelib/budget.py`.

Before a restore, recheck the compaction arithmetic (measured on Claude Code 2.1.300) and
whether Claude Code's own compaction already meets the need.
