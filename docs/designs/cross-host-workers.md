# Cross-host workers

Configure SSH aliases on the parent machine. Each machine needs a compatible
`claive` on its noninteractive SSH path and its own engine configuration and checkout.
Use `claive runtime --host arm --json` to check the revision, drift and capabilities.
The selector uses batch SSH and never installs software or synchronizes repositories.

```sh
export CLAIVE_HOSTS=arm,wsl
claive start --host arm --workspace /home/ubuntu/repo/project --prompt-file ./repair.md
claive list --all-hosts --active --json
claive wait --all-hosts arm:abc123456789 wsl:123456789abc --all --heartbeat 600 --persistent --timeout 1800
claive verify --host arm abc123456789
```

## Routing and identity

Keep the existing local registry on each machine. Resolve host names through a configured
list of SSH aliases. Reserve `local` for the caller. Commands without a selector keep
their current local behavior. Use the canonical `host:id` printed at launch in waits. A routed
`list --json` returns `workers` with `host` and `qualified_id` plus an `errors` object keyed by
host. A single global limit applies after sorting the merged results by start time. Resolve aliases on their owning host. Reject ambiguous bare
IDs in waits spanning multiple hosts.

Resolve workspaces on the selected machine. Read the prompt on the caller and send its
contents over stdin. Reject unsupported file-valued options until their transfer semantics
are defined. Preserve the parent session and worker restrictions across the boundary.
Run ownership checks, verification and application on the machine that owns the workspace.

## Failure handling

- Report each machine's runtime revision and capabilities before dispatch. Refuse an
  unsupported option before creating a worker. Show a host-specific diagnostic for drift.
- Fan out list and wait calls concurrently. Keep one monotonic deadline at the caller.
  Include host names in heartbeat previews and preserve the single final JSON result.
- Treat a lost connection as an unknown outcome. Keep successful list results and report
  unreachable hosts with a nonzero exit. Never retry a launch automatically after losing
  its acknowledgement. Reconcile against the remote registry first.
- Stop outstanding waiters when a wait ends. Leave workers running. Keep existing
  `--any`, `--all`, ASK and failure semantics.

## Test coverage

`tests/test_host_routing.py` uses isolated registries and a fake SSH transport to cover identical IDs and aliases,
an unavailable host, a mismatched runtime, a lost launch acknowledgement, and a timeout
after several previews. It checks that verification reads the selected host's snapshot
and that an early return leaves no remote waiter behind.

## Future improvement (deferred)

Keep each installation independent. Each machine owns its workers, logs, worktrees,
engine settings and verification. The parent can run on either machine and contact
the other over SSH on demand. Keep host selection explicit and transfer code with
Git. This needs no shared database, background coordinator or registry sync.

The released selectors above require `claive` on the noninteractive SSH path.
For example, an interactive WSL shell may find `~/.local/bin/claive` while SSH
from ARM cannot. A future change could resolve a configured executable or check
the default install path during the same SSH handshake. Before enabling it, test
both directions with a restricted path, missing and incompatible runtimes, and a
disconnect after launch. Reconcile uncertain launches before any retry.
