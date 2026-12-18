"""Read-only compact team status with conservative idle reuse guidance."""
import json
from pathlib import Path

from claivelib import acceptance, aliases, idle_sessions, redaction, status_file, teams


_REUSE_CLEAN_REASON = (
    "idle and clean; reuse only for closely scoped follow-up "
    "(start fresh if scope shifted or heavily compacted)"
)
_BLOCKER_MAX_LEN = 140


def _compact(text, limit=_BLOCKER_MAX_LEN):
    from claivelib import cli

    cleaned = " ".join(cli.clean(redaction.redact(str(text))).split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: limit - 3].rstrip() + "..."


def _add_blocker(blockers, text):
    item = _compact(text)
    if item and item not in blockers:
        blockers.append(item)


def _model_info(state, summary):
    launch = state.get("launch") if isinstance(state.get("launch"), dict) else {}
    model = summary.get("model") or launch.get("model") or None
    raw_fallbacks = state.get("fallbacks") if isinstance(state.get("fallbacks"), list) else []
    fallback_count = summary.get("fallback_count")
    if not isinstance(fallback_count, int) or isinstance(fallback_count, bool):
        fallback_count = len(raw_fallbacks)
    fallback_from = None
    if raw_fallbacks and isinstance(raw_fallbacks[0], dict):
        orig = raw_fallbacks[0].get("model")
        if isinstance(orig, str) and orig.strip():
            fallback_from = _compact(orig, 80)
    return model, fallback_count, fallback_from


def _verification_status(state, evidence, summary):
    contract = state.get("acceptance_contract") if isinstance(state.get("acceptance_contract"), dict) else {}
    contract_checks = contract.get("checks") if isinstance(contract.get("checks"), list) else []
    required = [
        item["name"] for item in contract_checks
        if isinstance(item, dict) and item.get("required", True) and isinstance(item.get("name"), str)
    ]
    ver_doc = evidence.get("verification") if isinstance(evidence.get("verification"), dict) else {}
    raw_checks = ver_doc.get("checks")
    checks_present = raw_checks is not None
    checks_valid = isinstance(raw_checks, list) and all(
        isinstance(item, dict) and isinstance(item.get("name"), str) and isinstance(item.get("status"), str)
        for item in raw_checks
    )
    if (checks_present or required) and not checks_valid:
        return "blocked", bool(required), True
    if required or raw_checks:
        _, _, agg = acceptance.required_verification(state, evidence)
        return agg, bool(required), False
    return str(summary.get("verification_status") or "not_run"), bool(required), False


def _collect_blockers(job_dir, state, summary, verification, has_required_checks, malformed_checks):
    blockers = []
    status = state.get("status")
    phase = state.get("phase")
    evidence = state.get("evidence") if isinstance(state.get("evidence"), dict) else {}
    execution = evidence.get("execution") if isinstance(evidence.get("execution"), dict) else {}
    acceptance_status = str(summary.get("acceptance_status") or "pending")
    contract = state.get("acceptance_contract") if isinstance(state.get("acceptance_contract"), dict) else {}
    has_contract = bool(contract.get("checks") or contract.get("owned_paths") is not None)
    suspended = phase == idle_sessions.PHASE

    if malformed_checks:
        _add_blocker(blockers, "verification evidence is malformed")
    if status in {"failed", "cancelled", "interrupted"}:
        detail = state.get("failure_kind") or state.get("error")
        _add_blocker(blockers, f"{status}: {detail}" if detail else status)
    elif status == "idle":
        last_turn = state.get("last_turn_status")
        if last_turn and last_turn != "completed":
            _add_blocker(blockers, f"last turn {last_turn}")
    if suspended:
        _add_blocker(blockers, "idle session suspended (ttl closed)")
    if state.get("parked"):
        _add_blocker(blockers, "parked")
    if status == "idle" or phase == idle_sessions.PHASE:
        protected_reason = idle_sessions.protected(job_dir, state)
        if protected_reason:
            _add_blocker(blockers, protected_reason)
    elif state.get("needs_parent"):
        _add_blocker(blockers, "needs_parent")
    elif (job_dir / "close.request").exists():
        _add_blocker(blockers, "closing")
    if state.get("queue_depth") and not any(item == "queued work" for item in blockers):
        _add_blocker(blockers, f"queued requests ({state['queue_depth']})")

    if status not in {"starting", "running", "cancelling"}:
        report = state.get("report")
        report_bad = bool(
            state.get("report_contract")
            and (state.get("report_state") != "ok" or not isinstance(report, dict) or report.get("status") != "done")
        )
        if execution or has_contract:
            for reason in acceptance._execution_blockers(state, execution):
                if reason == "worker report is missing, invalid, or requires parent action" and (
                    state.get("needs_parent") and "awaiting parent or closing" in blockers
                ):
                    if report_bad:
                        _add_blocker(blockers, reason)
                    continue
                _add_blocker(blockers, reason)
        elif report_bad:
            _add_blocker(blockers, "worker report is missing, invalid, or requires parent action")
        ownership = acceptance._ownership_blocker(state, evidence)
        if ownership:
            _add_blocker(blockers, ownership)

    if verification in {"failed", "blocked"} or (has_required_checks and verification != "passed"):
        _add_blocker(blockers, f"verification {verification}")
    if acceptance_status == "rejected":
        _add_blocker(blockers, "turn rejected")
    elif acceptance.pending_worktree(state):
        _add_blocker(blockers, "acceptance pending")
    retained = state.get("retained_worktree")
    if retained and acceptance_status == "pending" and Path(retained).exists():
        _add_blocker(blockers, "unaccepted worktree")

    return blockers


def _reuse_guidance(worker_id, state, display_state, blockers):
    from claivelib import cli

    status = state.get("status")
    phase = state.get("phase")
    if state.get("parked"):
        return {"action": "wait", "safe": False, "reason": "worker is parked"}
    if status in {"starting", "running", "cancelling"} or state.get("settled") is False:
        return {"action": "wait", "safe": False, "reason": f"worker is {display_state}"}
    if phase == idle_sessions.PHASE:
        return {
            "action": "hold",
            "safe": False,
            "reason": "idle session suspended (ttl closed); inspect or resume explicitly",
        }
    if status == "idle":
        if not state.get("reusable"):
            return {"action": "hold", "safe": False, "reason": "idle worker is not marked reusable"}
        if blockers:
            return {"action": "hold", "safe": False, "reason": f"{blockers[0]}; inspect before reusing"}
        return {"action": "reuse", "safe": True, "reason": _REUSE_CLEAN_REASON}
    if status not in cli.ACTIVE:
        ok, rebind_reason = aliases.can_reuse_worker(worker_id)
        if not ok:
            return {"action": "hold", "safe": False, "reason": _compact(rebind_reason)}
        if acceptance.pending_worktree(state):
            return {"action": "hold", "safe": False, "reason": "acceptance pending; review before replacing"}
        if blockers:
            return {"action": "fresh", "safe": False, "reason": f"worker is {display_state}; start a fresh worker"}
        return {
            "action": "fresh",
            "safe": False,
            "reason": "turn finished; start a fresh worker (alias can be rebound)",
        }
    return {"action": "hold", "safe": False, "reason": f"worker state {display_state}; inspect before reusing"}


def _member_record(team_name, member_name, role):
    from claivelib import cli

    alias_name = f"{team_name}-{member_name}"
    binding = aliases.binding(alias_name)
    base = {
        "name": member_name,
        "role": role,
        "alias": f"@{alias_name}",
        "worker_id": binding["id"] if binding else None,
        "engine": None,
        "model": None,
        "fallback_count": 0,
        "state": "none",
        "verification": None,
        "acceptance": None,
        "blockers": [],
        "reuse": {"action": "launch", "safe": False, "reason": "no bound worker"},
    }
    if not binding:
        return base

    worker_id = binding["id"]
    job_dir = cli.root(create=False) / worker_id
    state_path = job_dir / "state.json"
    if not state_path.is_file():
        base["state"] = "missing"
        base["blockers"] = ["worker state.json is missing"]
        base["reuse"] = {"action": "fresh", "safe": False, "reason": "bound worker state missing"}
        return base

    try:
        state = cli.load(job_dir, check_alive=True)
        summary = status_file.read_or_build(job_dir, state)
    except (OSError, ValueError, KeyError, TypeError):
        base["state"] = "unreadable"
        base["blockers"] = ["worker state.json is unreadable"]
        base["reuse"] = {
            "action": "hold",
            "safe": False,
            "reason": "bound worker state unreadable; inspect before replacing",
        }
        return base

    evidence = state.get("evidence") if isinstance(state.get("evidence"), dict) else {}
    model, fallback_count, fallback_from = _model_info(state, summary)
    display_state = cli.worker_display_status(summary)
    verification, has_required_checks, malformed_checks = _verification_status(state, evidence, summary)
    acceptance_status = str(summary.get("acceptance_status") or "pending")
    blockers = _collect_blockers(
        job_dir, state, summary, verification, has_required_checks, malformed_checks
    )
    reuse = _reuse_guidance(worker_id, state, display_state, blockers)
    # An alias can outlive a role change or be rebound outside this team.
    assigned = state.get("team")
    if assigned and assigned != {"name": team_name, "member": member_name, "role": role}:
        reason = "bound worker belongs to a different team assignment"
        blockers.append(reason)
        reuse = {"action": "hold", "safe": False, "reason": reason}

    base.update(
        engine=summary.get("engine") or None,
        model=model,
        fallback_count=fallback_count,
        state=display_state,
        verification=verification,
        acceptance=acceptance_status,
        blockers=blockers,
        reuse=reuse,
    )
    if fallback_from is not None:
        base["fallback_from"] = fallback_from
    return base


def _format_member(member):
    from claivelib import cli

    model = cli.clean(member["model"]) if member["model"] else "none"
    if member["fallback_count"]:
        fb = f"fb={member['fallback_count']}"
        if member.get("fallback_from"):
            fb += f" from={cli.clean(member['fallback_from'])}"
        model = f"{model} ({fb})"
    verify = cli.clean(member["verification"]) if member["verification"] is not None else "none"
    accept = cli.clean(member["acceptance"]) if member["acceptance"] is not None else "none"
    blockers = ", ".join(cli.clean(b) for b in member["blockers"]) if member["blockers"] else "none"
    reuse = member["reuse"]
    reuse_text = f"{cli.clean(reuse['action'])} ({cli.clean(reuse['reason'])})"
    return (
        f"- {cli.clean(member['alias'])} | model={model} | state={cli.clean(member['state'])} | "
        f"verify={verify} | accept={accept} | blockers={blockers} | reuse={reuse_text}"
    )


def team_status(name, json_output=False):
    """Print compact read-only status for one configured team."""
    from claivelib import cli

    team = teams._team_data().get(name)
    if team is None:
        raise ValueError(f"unknown team: {name}")
    members = [
        _member_record(name, member_name, role)
        for member_name, role in team["members"].items()
    ]
    result = {
        "name": name,
        "collaboration": team.get("collaboration"),
        "project": team.get("project"),
        "members": members,
    }
    if json_output:
        print(json.dumps(result, indent=2))
    else:
        print(f"Team {cli.clean(name)}")
        if not members:
            print("No members.")
        for member in members:
            print(_format_member(member))
    return 0
