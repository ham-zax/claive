"""Opt-in independent verification after successful local explicit worker waits.

This module never accepts a worker turn (``acceptance.decide`` is never called).
It validates wait arguments up front, re-checks settled turn evidence immediately
before invoking ``acceptance.verify``, and fails closed on missing checks,
ambiguous wait modes, stale/changed turns, or verification errors.
"""
from pathlib import Path
import subprocess

from claivelib import acceptance, ansi

ACTIVE_STATUSES = frozenset({"starting", "running", "cancelling"})
VERIFY_FAILED_EXIT_CODE = 2
NESTED_MESSAGE = "claive wait --verify requires a parent process (CLAIVE_WORKER_ID is set)"
_AGGREGATE_PRECEDENCE = ("failed", "blocked", "not_run")


def _default_check_nested(message=NESTED_MESSAGE):
    from claivelib import cli
    cli.check_nested(message)


def _default_state_loader(path):
    from claivelib import cli
    return cli.load(path)


def _default_outcome_code(state):
    from claivelib import cli
    return cli.outcome_code(state)


def _default_verifier(path, state):
    return acceptance.verify(path, state)


def _check_nested(check_nested):
    fn = _default_check_nested if check_nested is None else check_nested
    fn(NESTED_MESSAGE)


def _combine_statuses(statuses):
    values = list(statuses)
    for status in _AGGREGATE_PRECEDENCE:
        if status in values:
            return status
    return "passed" if values else "blocked"


def validate_wait_options(
    *,
    ids,
    host=None,
    all_hosts=False,
    inbox=None,
    parent_session=None,
    since_seq=None,
    any_mode=False,
    all_workers=False,
    check_nested=None,
):
    """Validate arguments for ``claive wait --verify`` before starting any wait."""
    _check_nested(check_nested)
    if host is not None or all_hosts:
        raise ValueError("claive wait --verify is only supported for local waits (cannot use --host or --all-hosts)")
    if inbox is not None or parent_session is not None or since_seq is not None:
        raise ValueError("claive wait --verify cannot be combined with --inbox, --session, or --since-seq")
    id_list = list(ids)
    if not id_list:
        raise ValueError("claive wait --verify requires explicit local worker ID(s)")
    if any(not isinstance(item, str) or not item.strip() for item in id_list):
        raise ValueError("claive wait --verify requires valid explicit local worker ID(s)")
    if any_mode:
        raise ValueError("claive wait --verify cannot be used with --any; wait for a single worker or use --all")
    if len(id_list) > 1 and not all_workers:
        raise ValueError("claive wait --verify with multiple workers requires --all")


def validate_wait_targets(canonical_ids):
    """Reject duplicate or invalid canonical worker IDs after alias/prefix resolution."""
    seen = set()
    for worker_id in canonical_ids:
        if not isinstance(worker_id, str) or not worker_id.strip():
            raise ValueError("claive wait --verify requires valid explicit local worker ID(s)")
        if worker_id in seen:
            raise ValueError(f"claive wait --verify does not accept duplicate worker ID '{worker_id}'")
        seen.add(worker_id)


def _validate_contract_checks(contract):
    if contract is None:
        return None, "no verification checks declared for this worker"
    if not isinstance(contract, dict):
        return None, "invalid acceptance_contract; verification cannot run"
    checks = contract.get("checks")
    if not isinstance(checks, list) or not checks:
        return None, "no verification checks declared for this worker"
    names = set()
    for item in checks:
        if not isinstance(item, dict):
            return None, "invalid acceptance_contract check entry"
        name = item.get("name")
        if not isinstance(name, str) or not name.strip():
            return None, "invalid acceptance_contract check name"
        if name in names:
            return None, f"duplicate check name '{name}' in acceptance_contract"
        if not isinstance(item.get("required", True), bool):
            return None, f"check '{name}' required flag must be boolean"
        names.add(name)
    return checks, None


def _acceptance_status(evidence):
    if not isinstance(evidence, dict):
        return "unknown"
    acc = evidence.get("acceptance")
    if isinstance(acc, dict) and isinstance(acc.get("status"), str) and acc["status"]:
        return acc["status"]
    return "pending"


def _blocked_record(worker_id, turn, reason, *, acceptance_status="pending", checks=()):
    return {
        "worker": worker_id,
        "status": "blocked",
        "code": VERIFY_FAILED_EXIT_CODE,
        "turn": turn,
        "checks": list(checks),
        "acceptance_status": acceptance_status,
        "reason": reason,
    }


def _valid_turn(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def _safe_acceptance_status(path, state):
    try:
        return _acceptance_status(acceptance.view(path, state))
    except (OSError, ValueError):
        return "unknown"


def verify_worker(
    path,
    observed_state,
    *,
    state_loader=None,
    verifier=None,
    check_nested=None,
    outcome_code_fn=None,
):
    """Run independent verification for one settled, completed worker turn.

    Returns ``(record, state)`` where ``record`` is JSON-serializable and
    ``state`` is the latest loaded worker state (or ``observed_state`` on load failure).
    Never calls ``acceptance.decide``.
    """
    _check_nested(check_nested)
    loader = _default_state_loader if state_loader is None else state_loader
    run_verify = _default_verifier if verifier is None else verifier
    code_fn = _default_outcome_code if outcome_code_fn is None else outcome_code_fn

    job_dir = Path(path)
    worker_id = job_dir.name
    expected_turn = observed_state.get("turn", 1) if isinstance(observed_state, dict) else None
    if not _valid_turn(expected_turn):
        return _blocked_record(worker_id, expected_turn, "worker turn metadata is invalid"), observed_state

    try:
        fresh = loader(job_dir)
    except (OSError, ValueError) as error:
        return _blocked_record(worker_id, expected_turn, f"could not load worker state: {error}"), observed_state
    if not isinstance(fresh, dict):
        return _blocked_record(worker_id, expected_turn, "worker state is invalid"), observed_state

    if fresh.get("id") is not None and fresh.get("id") != worker_id:
        return _blocked_record(worker_id, expected_turn, "worker state ID does not match registry directory"), fresh
    if fresh.get("turn", 1) != expected_turn:
        return _blocked_record(worker_id, expected_turn, "worker advanced to a new turn before verification"), fresh

    queue_depth = fresh.get("queue_depth", 0)
    if (
        fresh.get("settled") is False
        or fresh.get("status") in ACTIVE_STATUSES
        or isinstance(queue_depth, bool)
        or not isinstance(queue_depth, int)
        or queue_depth != 0
    ):
        return _blocked_record(worker_id, expected_turn, "worker is no longer settled for verification"), fresh

    effective_status = fresh.get("last_turn_status") if fresh.get("status") == "idle" else fresh.get("status")
    if effective_status != "completed" or fresh.get("needs_parent") or code_fn(fresh) != 0:
        return _blocked_record(worker_id, expected_turn, "verification requires a completed turn with exit code 0"), fresh

    try:
        acceptance.settled(job_dir, fresh)
        evidence_view = acceptance.view(job_dir, fresh)
    except (OSError, ValueError) as error:
        return _blocked_record(worker_id, expected_turn, str(error)), fresh

    acc_status = _acceptance_status(evidence_view)
    execution = evidence_view.get("execution")
    if (
        not isinstance(execution, dict)
        or execution.get("execution") != "completed"
        or execution.get("turn") != expected_turn
    ):
        return _blocked_record(
            worker_id,
            expected_turn,
            "settled execution evidence is not a completed record for this turn",
            acceptance_status=acc_status,
        ), fresh

    checks, check_error = _validate_contract_checks(fresh.get("acceptance_contract"))
    if check_error is not None:
        return _blocked_record(worker_id, expected_turn, check_error, acceptance_status=acc_status), fresh

    try:
        result = run_verify(job_dir, fresh)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return _blocked_record(
            worker_id,
            expected_turn,
            str(error),
            acceptance_status=_safe_acceptance_status(job_dir, fresh),
        ), fresh

    if not isinstance(result, dict):
        return _blocked_record(
            worker_id,
            expected_turn,
            "verification returned invalid evidence",
            acceptance_status=_safe_acceptance_status(job_dir, fresh),
        ), fresh
    raw_status = result.get("status")
    raw_checks = result.get("checks")
    if (
        raw_status not in acceptance.OUTCOMES
        or not isinstance(raw_checks, list)
        or not raw_checks
        or any(
            not isinstance(item, dict)
            or not isinstance(item.get("name"), str)
            or not item["name"]
            or item.get("status") not in acceptance.OUTCOMES
            for item in raw_checks
        )
    ):
        return _blocked_record(
            worker_id,
            expected_turn,
            "verification returned invalid check outcomes",
            acceptance_status=_safe_acceptance_status(job_dir, fresh),
        ), fresh

    required = [item["name"] for item in checks if item.get("required", True)]
    expected_status = acceptance.aggregate(raw_checks, required)
    if raw_status != expected_status:
        return _blocked_record(
            worker_id,
            expected_turn,
            f"verification status '{raw_status}' did not match check outcomes '{expected_status}'",
            acceptance_status=_safe_acceptance_status(job_dir, fresh),
            checks=raw_checks,
        ), fresh

    post_state = fresh
    try:
        reloaded = loader(job_dir)
    except (OSError, ValueError) as error:
        if raw_status == "passed":
            return _blocked_record(
                worker_id,
                expected_turn,
                f"could not reload worker state after verification: {error}",
                acceptance_status=_safe_acceptance_status(job_dir, fresh),
                checks=raw_checks,
            ), fresh
    else:
        if isinstance(reloaded, dict):
            post_state = reloaded

    post_acc_status = _safe_acceptance_status(job_dir, post_state)
    record = {
        "worker": worker_id,
        "status": raw_status,
        "code": 0 if raw_status == "passed" else VERIFY_FAILED_EXIT_CODE,
        "turn": expected_turn,
        "checks": list(raw_checks),
        "acceptance_status": post_acc_status,
    }
    warning = result.get("warning")
    if isinstance(warning, str) and warning.strip():
        record["warning"] = warning
    if raw_status != "passed":
        detail = next(
            (item.get("reason") for item in raw_checks if item.get("status") == raw_status and item.get("reason")),
            None,
        )
        record["reason"] = str(detail) if detail else f"verification {raw_status}"
    return record, post_state


def verify_targets(
    targets,
    *,
    pending_ids=(),
    wait_code=0,
    state_loader=None,
    verifier=None,
    check_nested=None,
    outcome_code_fn=None,
):
    """Verify every settled target from a successful local explicit wait.

    Returns ``(summary, states)`` where ``summary`` is JSON-serializable and
    ``states`` maps canonical worker IDs to the latest loaded state dicts.
    """
    _check_nested(check_nested)
    target_list = list(targets)
    if wait_code != 0:
        return {
            "status": "blocked",
            "code": VERIFY_FAILED_EXIT_CODE,
            "workers": {},
            "reason": f"verification requires a successful wait (got exit {wait_code})",
        }, {}
    if pending_ids:
        return {
            "status": "blocked",
            "code": VERIFY_FAILED_EXIT_CODE,
            "workers": {},
            "reason": "verification requires all waited workers to settle",
        }, {}
    if not target_list:
        return {
            "status": "blocked",
            "code": VERIFY_FAILED_EXIT_CODE,
            "workers": {},
            "reason": "no settled workers to verify",
        }, {}

    canonical_ids = [Path(path).name for _req_id, path, _state in target_list]
    if len(set(canonical_ids)) != len(canonical_ids):
        return {
            "status": "blocked",
            "code": VERIFY_FAILED_EXIT_CODE,
            "workers": {},
            "reason": "duplicate worker IDs in verification targets",
        }, {}

    records = {}
    states = {}
    for _req_id, path, observed_state in target_list:
        record, fresh = verify_worker(
            path,
            observed_state,
            state_loader=state_loader,
            verifier=verifier,
            check_nested=check_nested,
            outcome_code_fn=outcome_code_fn,
        )
        worker_id = record["worker"]
        records[worker_id] = record
        states[worker_id] = fresh

    overall = _combine_statuses(record["status"] for record in records.values())
    summary = {
        "status": overall,
        "code": 0 if overall == "passed" else VERIFY_FAILED_EXIT_CODE,
        "workers": records,
    }
    return summary, states


def format_text(summary, *, all_workers=False):
    """Format a control-stripped human summary for ``claive wait --verify``."""
    def clean(text):
        return ansi.strip_controls(str(text))

    workers = summary.get("workers") or {}
    if not all_workers and len(workers) == 1:
        record = next(iter(workers.values()))
        status = clean(record.get("status", "blocked"))
        acc = clean(record.get("acceptance_status", "unknown"))
        line = f"Wait verification: {status}"
        if record.get("reason") and status != "passed":
            line += f" — {clean(record['reason'])}"
        line += f" (acceptance: {acc})"
        lines = [line]
        if record.get("warning"):
            lines.append(f"Wait verification warning: {clean(record['warning'])}")
        return "\n".join(lines)

    status = clean(summary.get("status", "blocked"))
    header = f"Wait verification: {status}"
    if summary.get("reason"):
        header += f" — {clean(summary['reason'])}"
    lines = [header]
    for worker_id, record in workers.items():
        w_status = clean(record.get("status", "blocked"))
        acc = clean(record.get("acceptance_status", "unknown"))
        line = f"  {clean(worker_id)}: {w_status}"
        if record.get("reason") and w_status != "passed":
            line += f" — {clean(record['reason'])}"
        line += f" (acceptance: {acc})"
        lines.append(line)
        if record.get("warning"):
            lines.append(f"    warning: {clean(record['warning'])}")
    return "\n".join(lines)
