# Cross-host workers

This proposal covers ARM and WSL coordination. The commands below are proposed syntax.

```sh
claive start --host arm --workspace /home/ubuntu/repo/project --prompt-file ./repair.md
claive list --all-hosts --active --json
claive wait --all-hosts arm:abc123456789 wsl:123456789abc --all --heartbeat 600 --persistent --timeout 1800
claive verify --host arm abc123456789
```

## Routing and identity

Keep the existing local registry on each machine. Resolve host names through a configured
list of SSH aliases. Reserve `local` for the caller. Commands without a selector keep
their current local behavior. Return the host and canonical worker ID in every remote
result, including errors. Resolve aliases on their owning host. Reject ambiguous bare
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

## Acceptance tests

Use two isolated registries and a fake SSH transport. Cover identical IDs and aliases,
an unavailable host, a mismatched runtime, a lost launch acknowledgement, and a timeout
after several previews. Confirm that verification reads the selected host's snapshot
and that an early return leaves no remote waiter behind.
