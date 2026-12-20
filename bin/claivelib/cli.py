#!/usr/bin/python3
"""Track reusable coding workers and display their progress beside any parent agent. No dependencies."""

import argparse
import contextlib
import dataclasses
import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import re
import selectors
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid

from claivelib import config, provider, acceptance, steering, procname, runtime_limits, procgroup
from claivelib.ansi import strip_controls
from claivelib.engine import SOFT_READ_NOTE, TurnRequest, entry_for_path
from claivelib.engines import DEFAULT_ENGINE, ENGINE_NAMES, default_engine, engine_binary, get_engine
from claivelib.roles import ROLES, resolved_roles
from claivelib.state import SCHEMA_VERSION, launch_config, session_id as worker_session_id


ACTIVE = {"starting", "running", "cancelling", "idle"}
# Seconds between SIGTERM and SIGKILL for a worker process group that is being stopped.
KILL_GRACE_SECONDS = float(os.environ.get("CLAIVE_KILL_GRACE", "3"))
SCRIPT = None
REPORT_CONTRACT = (
    "End your final answer with exactly one fenced block tagged claive-report "
    "containing one JSON object:\n"
    '{"status": "done" | "blocked" | "needs_decision", '
    '"summary": "<one or two sentences>", '
    '"changed_files": ["path", ...], '
    '"commands_run": [{"command": "...", "exit_code": 0}], '
    '"residual_risks": ["..."], '
    '"question": "<required when status is blocked or needs_decision>"}\n'
    "Use needs_decision instead of guessing when a choice would change design, "
    "public behaviour, data formats, scope, or acceptance criteria."
)
def disallowed_model(model):
    name = str(model or "").lower()
    return "nemotron" in name or name.startswith("ling-3.1-flash")


def check_model_policy(model):
    if model and disallowed_model(model):
        raise ValueError(f"model {model} is disallowed by claive policy")


def split_pi_model(model, provider):
    """Resolve Pi's provider/model identity into (provider, model).

    A bare model keeps the given provider. A provider/model names both, and a
    --provider that disagrees is refused rather than silently overridden.
    """
    if not model or "/" not in model:
        return provider, model
    prefix, _, rest = model.partition("/")
    if not prefix or not rest:
        raise ValueError(f"invalid Pi model {model!r}; use provider/model")
    if provider and provider != prefix:
        raise ValueError(f"--provider {provider} disagrees with model {model}; name one provider")
    return prefix, rest


def check_engine_policy(engine_name, model=None, reasoning_effort=None, allow=()):
    """Enforce the user's engines policy; a misspelt engine name must not silently disable nothing."""
    for name, policy in config.load().get("engines", {}).items():
        try:
            supported = config.supported_models(name, get_engine(name))
        except ValueError as error:
            raise ValueError(f"invalid claive config {config.config_path()}: engines.{name}: {error}") from error
        # The allowlist may only narrow the engine's own limits, never widen them.
        for listed, entry in (policy.get("models") or {}).items() if supported is not None else ():
            extra = [listed] if listed not in supported else [
                effort for effort in entry.get("efforts", []) if effort not in supported[listed]]
            if extra:
                raise ValueError(f"invalid claive config {config.config_path()}: engines.{name}.models: "
                                 f"{', '.join(extra)} not supported by the engine for "
                                 f"{listed if listed in supported else 'any model'}")
        # A configured default effort must exist for that model and stay inside the allowlist.
        allowlist = policy.get("models")
        for listed, effort in (policy.get("default_model_efforts") or {}).items():
            if supported is not None and listed in supported and effort not in supported[listed]:
                raise ValueError(f"invalid claive config {config.config_path()}: "
                                 f"engines.{name}.default_model_efforts.{listed}: "
                                 f"{effort} not supported by the engine")
            allowed = (allowlist.get(listed) or {}).get("efforts") if allowlist is not None else None
            if allowed and effort not in allowed:
                raise ValueError(f"invalid claive config {config.config_path()}: "
                                 f"engines.{name}.default_model_efforts.{listed}: {effort} is not in the "
                                 "models allowlist efforts")
        # A disabled effort must exist for that model, and must leave it one usable effort.
        for listed, entry in (policy.get("disabled_model_efforts") or {}).items():
            names = entry if isinstance(entry, list) else list(entry)
            if supported is not None and listed in supported:
                unknown = [effort for effort in names if effort not in supported[listed]]
                if unknown:
                    raise ValueError(f"invalid claive config {config.config_path()}: "
                                     f"engines.{name}.disabled_model_efforts.{listed}: "
                                     f"{', '.join(unknown)} not supported by the engine")
            if allowlist is not None:
                remaining = [effort for effort in (allowlist.get(listed) or {}).get("efforts", [])
                             if config.effort_disabled(name, listed, effort) is None]
                if (allowlist.get(listed) or {}).get("efforts") and not remaining:
                    raise ValueError(f"invalid claive config {config.config_path()}: "
                                     f"engines.{name}.disabled_model_efforts.{listed} disables every allowed "
                                     "effort; use disabled_models")
            elif supported is not None and listed in supported and supported[listed]:
                remaining = [effort for effort in supported[listed]
                             if config.effort_disabled(name, listed, effort) is None]
                if not remaining:
                    raise ValueError(f"invalid claive config {config.config_path()}: "
                                     f"engines.{name}.disabled_model_efforts.{listed} disables every effort "
                                     "the engine supports; use disabled_models")
    config.check_engine(engine_name, model, reasoning_effort, allow)


def build_command(engine, request):
    """The engine's command plus the user's engines.<name>.extra_args, placed before any '--'."""
    validate_turn(engine.name, request)
    request = soft_read_request(engine, request)
    command = engine.build_command(request)
    extra = config.engine_policy(engine.name).get("extra_args") or []
    if not extra:
        return command
    if engine.name == "codex" and (request.steering or request.fork_session_id):
        raise ValueError("engines.codex.extra_args apply to codex exec turns only, not to steering or fork turns")
    split = command.index("-p") if engine.name == "agy" else command.index("--") if "--" in command else len(command)
    return command[:split] + list(extra) + command[split:]


def soft_read_request(engine, request):
    if not request.read_only or engine.read_only_enforced or engine.handles_read_only_prompt:
        return request
    import hashlib
    text = SOFT_READ_NOTE + "\n\n" + Path(request.prompt_file).read_text(encoding="utf-8") + "\n\n" + SOFT_READ_NOTE
    directory = root() / "read-prompts"
    directory.mkdir(exist_ok=True, mode=0o700)
    prompt = directory / (hashlib.sha256(text.encode()).hexdigest() + ".md")
    prompt.write_text(text, encoding="utf-8")
    return dataclasses.replace(request, prompt_file=str(prompt))


def read_mode(state):
    if not isinstance(state.get("launch"), dict) and not state.get("command"):
        return "unknown"
    if not launch_config(state).get("read_only"):
        return "write"
    try:
        engine = get_engine(state.get("engine") or DEFAULT_ENGINE)
    except ValueError:
        return "unknown"
    return "enforced" if engine.read_only_enforced else "soft"


def load_policy(path, state):
    """State is authoritative for new workers; historical workers keep their policy file."""
    if isinstance(state.get("turn_policy"), dict):
        try:
            projection = json.loads((path / "policy.json").read_text())
        except (OSError, ValueError):
            projection = {}
        if not isinstance(projection, dict):
            projection = {}
        if projection.get("override_for_model") == state.get("model") and "override_for_model" in projection:
            return {key: projection.get(key, state["turn_policy"].get(key))
                    for key in ("reasoning_effort", "max_model_steps")}
        return dict(state["turn_policy"])
    return json.loads((path / "policy.json").read_text())


def save_policy(path, state, policy):
    """Commit defaults with the launch atomically, then update the compatibility projection."""
    policy = {key: policy[key] for key in ("reasoning_effort", "max_model_steps")}
    state["turn_policy"] = dict(policy)
    state.pop("policy_projection_error", None)
    save(path / "state.json", state)
    try:
        save(path / "policy.json", policy)
    except OSError as error:
        state["policy_projection_error"] = str(error)
        save(path / "state.json", state)


def validate_turn(engine_name, request):
    """Apply the user's engines policy, then the engine's own turn rules."""
    check_engine_policy(engine_name, request.model, request.reasoning_effort, request.allowed_models)
    config.check_model_named(engine_name, request.model)
    engine = get_engine(engine_name)
    engine.validate_turn(request)
    config.check_provider(engine_name, request.provider)
    directories = [request.workspace]
    if request.isolation.get("existing_path"):
        directories.append(request.isolation["existing_path"])
    config.check_workspace(directories, request.read_only and engine.read_only_enforced)


def parse_turn_timeout(raw):
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise ValueError("--turn-timeout must be a positive number")
    try:
        value = float(raw) if isinstance(raw, str) else float(raw)
    except (TypeError, ValueError):
        raise ValueError("--turn-timeout must be a positive number")
    if not value > 0:
        raise ValueError("--turn-timeout must be a positive number")
    if value != value or value in (float("inf"), float("-inf")):
        raise ValueError("--turn-timeout must be a positive number")
    if float(value).is_integer():
        return int(value)
    return float(value)


def parse_fallback_models(raw):
    if raw is None:
        return []
    if isinstance(raw, (list, tuple)):
        models = [str(item).strip() for item in raw]
    else:
        models = [part.strip() for part in str(raw).split(",")]
    models = [model for model in models if model]
    for model in models:
        check_model_policy(model)
    return models


def _report_steer(path, receipt, args):
    deadline = time.monotonic() + args.wait
    while receipt["status"] in {"pending", "sent"} and time.monotonic() < deadline:
        time.sleep(0.05)
        receipt = steering.receipt(path, receipt["id"])
    print(json.dumps(receipt, indent=2) if args.json else
          f"Steering {receipt['id']}: {receipt['status']} (provider acknowledgement does not prove consumption)")
    return 1 if receipt["status"] in {"rejected", "not_delivered", "unconfirmed"} else 124 if args.wait and receipt["status"] in {"pending", "sent"} else 0


def check_nested(message="claive workers may not launch workers (CLAIVE_WORKER_ID is set)"):
    if os.environ.get("CLAIVE_WORKER_ID") and os.environ.get("CLAIVE_ALLOW_NESTED") != "1":
        raise ValueError(message)


def _report_status(state):
    if state.get("report_state") == "ok":
        return (state.get("report") or {}).get("status")
    return None


def _write_turn_event(state):
    try:
        from claivelib import inbox as inbox_mod
        status = state.get("status")
        if status == "idle":
            status = state.get("last_turn_status", "failed")
        event = inbox_mod.turn_event(state["id"], state.get("label", ""), state.get("turn", 1),
                                     status, outcome_code(state), state.get("failure_kind"),
                                     state.get("needs_parent"), _report_status(state),
                                     state.get("batch"), state.get("mission"),
                                     parent_session=state.get("parent_session"))
        evidence = acceptance.view(job_path(state["id"]), state)
        event.update(verification=evidence["verification"]["status"],
                     acceptance=evidence["acceptance"]["status"], turn_task_failures=state.get("turn_task_failures"))
        event["digest"] = inbox_mod.build_digest(event, state=state)
        inbox_mod.append(event)
        from claivelib import telemetry
        telemetry.record_turn(state, job_dir=job_path(state["id"]), evidence=evidence)
    except Exception:
        pass


def parse_report(text):
    blocks = re.findall(r"```claive-report(.*?)```", text or "", re.S)
    if not blocks:
        return "missing", None, None
    try:
        raw = json.loads(blocks[-1].strip())
    except ValueError:
        return "invalid", None, "report is not valid JSON"
    if not isinstance(raw, dict):
        return "invalid", None, "report is not a JSON object"
    status = raw.get("status")
    if status not in {"done", "blocked", "needs_decision"}:
        return "invalid", None, "invalid report status"
    summary = raw.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        return "invalid", None, "summary must be a non-empty string"
    for field in ("changed_files", "residual_risks"):
        if field in raw:
            value = raw[field]
            if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
                return "invalid", None, f"{field} must be a list of strings"
    if "commands_run" in raw:
        commands = raw["commands_run"]
        if not isinstance(commands, list):
            return "invalid", None, "commands_run must be a list"
        for item in commands:
            if (not isinstance(item, dict) or not isinstance(item.get("command"), str)
                    or not isinstance(item.get("exit_code"), int)
                    or isinstance(item.get("exit_code"), bool)):
                return "invalid", None, "commands_run entries need command and exit_code"
    question = raw.get("question")
    if status != "done":
        if not isinstance(question, str) or not question.strip():
            return "invalid", None, "question is required unless done"
    elif question is not None and not isinstance(question, str):
        return "invalid", None, "question must be a string"
    report = dict(status=status, summary=summary,
                  changed_files=list(raw.get("changed_files") or []),
                  commands_run=list(raw.get("commands_run") or []),
                  residual_risks=list(raw.get("residual_risks") or []),
                  question=raw.get("question") if "question" in raw else None)
    return "ok", report, None


def record_report(state, answer):
    text = answer if isinstance(answer, str) else json.dumps(answer)
    report_state, parsed, reason = parse_report(text)
    state["report_state"] = report_state
    if report_state == "ok":
        state["report"] = parsed
        if parsed["status"] in {"needs_decision", "blocked"}:
            state["needs_parent"] = {"kind": parsed["status"], "question": parsed["question"]}
    elif report_state == "invalid":
        state["report_error"] = reason


def set_launcher_path(path):
    global SCRIPT
    SCRIPT = str(Path(path).resolve())


def launcher_path():
    if not SCRIPT:
        raise ValueError("claive launcher path is not configured")
    return SCRIPT


def turn_request(state, prompt_file=None, reasoning_effort=None, max_model_steps=None, isolation=None):
    launch = launch_config(state)
    return TurnRequest(
        binary=launch["binary"],
        workspace=(state.get("actual_workspace") or state["workspace"])
        if get_engine(state.get("engine") or DEFAULT_ENGINE).cwd_is_worktree else state["workspace"],
        prompt_file=prompt_file or state["prompt_file"],
        session_id=worker_session_id(state),
        provider=launch["provider"],
        model=launch.get("model"),
        reasoning_effort=reasoning_effort or state["reasoning_effort"],
        max_model_steps=state.get("max_model_steps", 100) if max_model_steps is None else max_model_steps,
        read_only=bool(launch.get("read_only")),
        web=bool(launch.get("web")),
        output_schema=launch.get("output_schema"),
        session_logging=bool(launch.get("session_logging", True)),
        isolation=isolation if isolation is not None else dict(launch.get("isolation") or {}),
        session_dir=launch.get("session_dir"), steering=bool(launch.get("steering")),
        budget=launch.get("budget"),
        allowed_models=tuple(launch.get("allowed_models") or ()),
        account_home=(launch["account_profile"].get("home")
                      if isinstance(launch.get("account_profile"), dict) else None),
    )


def root(create=True):
    base = Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state")))
    path = Path(os.environ.get("CLAIVE_DIR", str(base / "claive")))
    if not path.is_absolute():
        raise ValueError("CLAIVE_DIR must be absolute")
    if create:
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def run_due_monitors():
    """Run one parent-owned monitor pass; serve uses the same delivery path."""
    from claivelib import monitor_runner
    return monitor_runner.run_due()


def save(path, data):
    if path.name == "state.json":
        # These are read views of other canonical records, not supervisor-owned state.
        data = {key: value for key, value in data.items()
                if key not in {"queue_depth", "pending_instructions", "evidence", "steering", "settled"}}
    fd, temporary = tempfile.mkstemp(prefix=".state-", dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(data, stream, ensure_ascii=True)
            stream.write("\n")
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    if path.name == "state.json" and isinstance(data, dict) and "id" in data and "status" in data:
        try:
            from claivelib import status_file
            status_file.write(path.parent, data)
        except Exception:
            pass


def identity(pid):
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        if fields[0] == "Z":
            return None
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        return f"{boot}:{fields[19]}"
    except (OSError, IndexError):
        return None


def job_path(job_id):
    if job_id == "":
        raise ValueError("empty worker ID")
    if not isinstance(job_id, str):
        raise ValueError("invalid worker ID")
    if isinstance(job_id, str) and job_id.startswith("@"):
        from claivelib import aliases
        job_id = aliases.resolve(job_id)
    if re.fullmatch(r"[0-9a-f]{4,11}", job_id):
        matches = sorted(path for path in root().iterdir()
                         if path.name.startswith(job_id) and (path / "state.json").is_file())
        if len(matches) > 1:
            descriptions = []
            for path in matches:
                state = json.loads((path / "state.json").read_text())
                descriptions.append(f"{path.name} ({state.get('status', '')}, {state.get('label', '')})")
            raise ValueError(f"worker ID prefix '{job_id}' is ambiguous: {', '.join(descriptions)}; "
                             "use the full ID or an @alias")
        if matches:
            return matches[0]
        raise ValueError(f"unknown worker '{job_id}'; run claive list")
    if not re.fullmatch(r"[0-9a-f]{12}", job_id):
        raise ValueError("invalid worker ID")
    path = root() / job_id
    if not (path / "state.json").is_file():
        raise ValueError(f"unknown worker '{job_id}'; run claive list")
    return path


def load(path, check_alive=True):
    state = json.loads((path / "state.json").read_text())
    if check_alive and state["status"] in ACTIVE:
        pid = state.get("supervisor_pid")
        if pid and identity(pid) != state.get("supervisor_identity"):
            state["status"] = "interrupted"
            state["error"] = "worker supervisor exited without a final result"
            state["failure_kind"] = "interrupted"
        elif not pid:
            spawn_path = path / "spawn.json"
            if spawn_path.exists():
                spawn = json.loads(spawn_path.read_text())
                pid, recorded = spawn["pid"], spawn["identity"]
                if recorded is None and isinstance(pid, int) and pid > 0:
                    try:
                        os.kill(pid, 0)
                        gone = False
                    except ProcessLookupError:
                        gone = True
                    except PermissionError:
                        gone = False
                else:
                    gone = identity(pid) != recorded
            else:
                gone = time.time() - state["started_at"] > 300
            if gone:
                if (path / "cancel.request").exists():
                    state["status"] = "cancelled"
                    state["error"] = "worker cancelled before its supervisor started"
                else:
                    state["status"] = "interrupted"
                    state["error"] = "worker supervisor did not start"
                    state["failure_kind"] = "interrupted"
    if (path / "parked.json").is_file():
        state["parked"] = True
    state["evidence"] = acceptance.view(path, state)
    state["steering"] = steering.summary(path, state)
    state["budget"] = None
    if state.get("engine") == "claude":
        launch = state.get("launch") if isinstance(state.get("launch"), dict) else {}
        values = launch.get("budget")
        values = values if isinstance(values, dict) else None
        state["budget"] = dict(enabled=values is not None, values=values,
                               off_reason=launch.get("budget_off_reason"))
        for key in ("context_tokens", "handoffs", "turn_handoffs", "budget_missed"):
            state.setdefault(key, 0)
        # Public reads expose a null value without restoring a cleared marker on internal reads.
        if check_alive:
            state.setdefault("pending_handoff", None)
            state.setdefault("budget_warning", None)
    requests = sorted((path / "requests").glob("*.json"))
    state["queue_depth"] = len(requests)
    pending_instructions = []
    for item in requests:
        try:
            request = json.loads(item.read_text())
            pending_instructions.append(dict(request_id=request.get("request_id", item.stem),
                                             label=request.get("label"), prompt_file=request.get("prompt_file")))
        except (OSError, ValueError, AttributeError):
            pending_instructions.append(dict(request_id=item.stem, status="unreadable"))
    state["pending_instructions"] = pending_instructions
    if check_alive:
        state["settled"] = is_settled_worker(state, path, queue_depth=state["queue_depth"])
        state.setdefault("steps", 0)
        state.setdefault("event_steps", 0)
    return state


def jobs(limit=20):
    records = []
    for path in root().iterdir():
        if path.is_dir() and re.fullmatch(r"[0-9a-f]{12}", path.name):
            try:
                records.append(load(path))
            except (OSError, ValueError, KeyError):
                continue
    records.sort(key=lambda item: item.get("started_at", 0), reverse=True)
    active = [item for item in records if is_active_record(item)]
    finished = [item for item in records if not is_active_record(item)]
    return active + (finished if limit is None else finished[:limit])


def clean(value):
    return "".join(char for char in strip_controls(str(value)) if char.isprintable())


def duration(seconds):
    seconds = max(0, int(seconds))
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h{minutes:02}m" if hours else f"{minutes}m{seconds:02}s"


def job_timestamp(state):
    return state.get("finished_at") or state.get("updated_at") or state["started_at"]


def short_age(seconds):
    seconds = max(0, int(seconds))
    if seconds >= 86400:
        return f"{seconds // 86400}d"
    if seconds >= 3600:
        return f"{seconds // 3600}h"
    return f"{seconds // 60}m"


def prune_interrupted(older_than, dry_run=False, json_output=False):
    from claivelib import aliases, wakes
    age = wakes.parse_duration(older_than)
    if age is None:
        raise ValueError("--older-than must be a positive unit-suffixed duration such as 24h")
    now = time.time()
    records = []
    deleted = []
    for child in sorted(root().iterdir()):
        if not child.is_dir() or not re.fullmatch(r"[0-9a-f]{12}", child.name):
            continue
        try:
            state = load(child)
            if state.get("status") != "interrupted" or now - job_timestamp(state) <= age:
                continue
        except (OSError, ValueError, KeyError):
            continue
        if state.get("retained_worktree") or (child / "worktree").is_dir():
            records.append({"id": child.name, "action": "kept", "reason": "worktree"})
        elif dry_run:
            records.append({"id": child.name, "action": "would delete"})
        else:
            shutil.rmtree(child)
            deleted.append(child.name)
            records.append({"id": child.name, "action": "deleted"})
    if deleted:
        aliases.remove_workers(set(deleted))
    if json_output:
        print(json.dumps({"jobs": records, "total": len(records)}, indent=2))
    else:
        for record in records:
            detail = ": worktree (run claive worktree clean)" if record.get("reason") else ""
            print(f"{record['action']} {record['id']}{detail}")
        print(f"Total: {len(records)}")
    return 0


def summary(records):
    statuses = [worker_display_status(item) for item in records]
    running_statuses = (ACTIVE - {"idle"}) | {"queued", "settling"}
    running = sum(status in running_statuses for status in statuses)
    idle = statuses.count("idle")
    done = statuses.count("completed")
    failed = sum(status in {"failed", "interrupted"} for status in statuses)
    stopped = statuses.count("cancelled")
    needy = sum(1 for item in records if item.get("needs_parent") and item.get("settled") is not False)
    idle_text = f" | {idle} idle" if idle else ""
    text = f"Workers: {running} running{idle_text} | {done} done | {failed} failed | {stopped} stopped"
    return f"{text} | {needy} need you" if needy else text


def _live_terminal_size():
    try:
        return os.get_terminal_size(sys.stdout.fileno())
    except (OSError, ValueError):
        return None


def terminal_size():
    # tmux may leave COLUMNS/LINES at the detached session's original size.
    return _live_terminal_size() or os.terminal_size((100, 25))


def compact_view(records, color=False, width=None, height=5):
    width = width or terminal_size().columns
    height = max(1, height)
    badges = {"starting": "WAIT", "running": "RUN", "cancelling": "STOPPING", "idle": "IDLE",
              "completed": "OK", "failed": "FAIL", "interrupted": "LOST", "cancelled": "STOP"}
    palette = {"running": "36", "starting": "36", "idle": "36", "cancelling": "33", "completed": "32",
               "failed": "31", "interrupted": "31", "cancelled": "33"}

    def fit(text):
        return text if len(text) <= width else text[:max(0, width - 1)] + "…"

    lines = [fit(summary(records))]
    capacity = max(0, height - 2)
    for state in records[:capacity]:
        status = worker_display_status(state)
        age = duration(state.get("ended_at", time.time()) - state["started_at"])
        ask = state.get("needs_parent") and state.get("settled") is not False
        badge = "ASK" if ask else badges.get(status, status.upper())
        # Nonzero tool exits are routine (a failing test before its fix): name them, not a worker failure.
        warning = f" [exit≠0 {state.get('turn_task_failures', state.get('task_failures', 0))} turn/{state['task_failures']} total]" if state.get("task_failures") else ""
        phase = " | " + clean(state.get("phase", "working")) if is_active_record(state) else ""
        line = fit(f"{badge:7} {state['id']} {age:7} {clean(state['label'])}{warning}"
                   f" [{clean(Path(state['workspace']).name)}]{phase}")
        if color:
            line = f"\033[{palette.get(status, '0')}m{line}\033[0m"
        lines.append(line)
    hidden = max(0, len(records) - capacity)
    if height > 1:
        hint = f"+{hidden} more | " if hidden else ""
        lines.append(fit(hint + "claive: show ID | logs ID | cancel ID | list"))
    return "\n".join(lines)


def render(records, color=False, height=None, width=None):
    if width is None:
        live = _live_terminal_size()
        width = live.columns if live is not None else None
    palette = {"running": "36", "starting": "36", "idle": "36", "cancelling": "33",
               "completed": "32", "failed": "31", "interrupted": "31",
               "cancelled": "33"}
    lines = [summary(records), "STATE        ID            ELAPSED   MODEL  EVENT  TASK / WORKSPACE"]
    hidden = 0
    for index, state in enumerate(records):
        active = is_active_record(state)
        needed = 2 if active else 1
        if height is not None and len(lines) + needed > max(2, height - 3):
            hidden = len(records) - index
            break
        status = worker_display_status(state)
        age = duration(state.get("ended_at", time.time()) - state["started_at"])
        ask = state.get("needs_parent") and state.get("settled") is not False
        shown = "ASK" if ask else status.upper()
        badge = shown.ljust(12)
        if color:
            badge = f"\033[{palette.get(status, '0')}m{badge}\033[0m"
        label = clean(state["label"])
        delta = state.get("workspace_delta") or {}
        if delta.get("files"):
            label += f" [workspace +{delta['added']}/-{delta['deleted']}, {delta['files']} files]"
        if state.get("task_failures"):
            reasons = state.get("task_failure_reasons") or []
            if reasons:
                last = str(reasons[-1])
                if len(last) > 60:
                    last = last[:60] + "..."
                label += f" [exit≠0 {state.get('turn_task_failures', '?')} turn/{state['task_failures']} total: {clean(last)}]"
            else:
                label += f" [exit≠0 {state.get('turn_task_failures', '?')} turn/{state['task_failures']} total]"
        workspace = clean(Path(state["workspace"]).name)
        model_steps, event_steps = step_counts(state)
        columns = f" {state['id']}  {age:8}  {model_steps:5}  {event_steps:5}  "
        detail = f"{label} / {workspace}"
        if width is not None:
            detail = detail[:max(8, width - 12 - len(columns))]
        lines.append(f"{badge}{columns}{detail}")
        if active:
            idle = duration(time.time() - state.get("last_activity", state["started_at"]))
            status_line = f"  {clean(state.get('phase', 'starting'))} | last event {idle} ago | queued {state.get('queue_depth', 0)}"
            lines.append(status_line[:width] if width is not None else status_line)
    if not records:
        lines.append("No tracked workers yet. Jobs launched through claive appear here.")
    lines.extend([f"{hidden} more: claive list" if hidden else "Active + 20 recent results; done = CLI completed, verify the work.",
                  "claive: show ID | logs ID | cancel ID | wait ID"])
    return "\n".join(lines)


TASK_FAILURE_REASONS = 5


MUTATING_FILE_TOOLS = frozenset({
    "write", "edit", "multiedit", "write_file", "write_to_file", "edit_file",
    "replace_file_content", "multi_replace_file_content", "sed_file",
    "notebook_edit", "apply_patch",
})


def _record_touched_path(state, raw_path, tool_name=None):
    if tool_name and str(tool_name).lower() not in MUTATING_FILE_TOOLS:
        return
    if not isinstance(raw_path, str) or not raw_path.strip():
        return
    candidate = raw_path.strip()
    workspace = state.get("actual_workspace") or state.get("workspace")
    if workspace and Path(candidate).is_absolute():
        try:
            rel = Path(candidate).resolve(strict=False).relative_to(Path(workspace).resolve(strict=False))
            candidate = rel.as_posix()
        except ValueError:
            pass
    touched = state.setdefault("touched_files", [])
    if candidate not in touched and len(touched) < 200:
        touched.append(candidate)


def _tool_detail(event):
    for key in ("command", "path"):
        value = event.get(key)
        if isinstance(value, str) and value.strip():
            return " ".join(value.split())[:200]
    return ""


def _update_progress_signals(state, kind, event):
    """Maintain bounded live progress signals (`activity`, `last_check`, `latest_intent`)."""
    from claivelib import intent as intent_mod
    from claivelib import progress, redaction

    if kind in {"tool_started", "tool_completed", "tool_probe", "task_warning"}:
        tool = str(event.get("tool") or (state.get("last_tool") or {}).get("tool") or "tool")
        info = progress.classify_tool_action(
            tool,
            command=event.get("command"),
            path=event.get("path"),
            workspace=state.get("actual_workspace") or state.get("workspace"),
        )
        prev = state.get("activity") if isinstance(state.get("activity"), dict) else {}
        targets = list(prev.get("targets") or [])
        tgt = info.get("target")
        if tgt:
            if tgt in targets:
                targets.remove(tgt)
            targets.insert(0, tgt)
            targets = targets[:3]
        state["activity"] = {
            "stage": info["stage"],
            "label": redaction.redact(info["label"])[:100],
            "targets": targets,
        }
        if kind in {"tool_completed", "task_warning"} and info["category"] in {"test", "build"}:
            status_val = "fail" if kind == "task_warning" else "pass"
            summary = str(event.get("reason") or ("failed" if status_val == "fail" else "passed"))
            state["last_check"] = {
                "command": redaction.redact(info["summary"])[:100],
                "status": status_val,
                "summary": redaction.redact(summary)[:100],
            }
    elif kind in {"output_delta", "terminal_completed"}:
        text = event.get("text")
        if isinstance(text, str) and text.strip():
            extracted = intent_mod.intent_from_steps([{"kind": "text", "text": text}])
            if extracted:
                state["latest_intent"] = redaction.redact(extracted)[:140]


def event_update(state, event):
    if state.get("attempt_failed"):
        return
    kind = event.get("type", "activity")
    state["last_event"] = event.get("native_kind", kind)
    state["last_activity"] = time.time()
    state["last_observed_activity"] = event.get("native_kind", kind)
    try:
        _update_progress_signals(state, kind, event)
    except Exception:
        pass
    command = event.get("command")
    if kind in {"task_warning", "tool_completed", "tool_probe"} and isinstance(command, str) and command:
        results = state.setdefault("turn_command_results", {})
        results.pop(command, None)
        results[command] = "fail" if kind == "task_warning" else "ok"
        while len(results) > 20:
            results.pop(next(iter(results)))
    if kind in {"model_step", "tool_started"}:
        state["event_steps"] = state.get("event_steps", 0) + 1
    if kind == "model_step":
        state["steps"] = state.get("steps", 0) + 1
        state["phase"] = "model working"
    elif kind == "tool_started":
        tool = str(event.get("tool", "tool"))
        state["last_tool"] = {"tool": tool, "detail": _tool_detail(event), "status": "running"}
        _record_touched_path(state, event.get("path"), tool)
        active = state.setdefault("active_tools", {})
        identifier = event.get("tool_id") or f"uncorrelated:{len(active)}:{tool}"
        active[identifier] = tool
        state["phase"] = "tool: " + ", ".join(active.values())
    elif kind in {"tool_completed", "tool_probe"}:
        prev_tool = state.get("last_tool") if isinstance(state.get("last_tool"), dict) else {}
        tool = str(event.get("tool") or prev_tool.get("tool") or "tool")
        state["last_tool"] = {
            "tool": tool,
            "detail": _tool_detail(event) or str(prev_tool.get("detail") or "")[:200],
            "status": "ok",
        }
        _record_touched_path(state, event.get("path"), tool)
        active = state.setdefault("active_tools", {})
        identifier = event.get("tool_id")
        if identifier:
            active.pop(identifier, None)
        elif len(active) == 1 and next(iter(active)).startswith("uncorrelated:"):
            active.clear()
        elif active:
            state["phase"] = "unknown after uncorrelated tool completion"
            return
        state["phase"] = "tool: " + ", ".join(active.values()) if active else "waiting for model"
    elif kind == "output_delta":
        state["phase"] = "producing answer"
    elif kind == "task_warning":
        state["task_failures"] = state.get("task_failures", 0) + 1
        state["turn_task_failures"] = state.get("turn_task_failures", 0) + 1
        prev_tool = state.get("last_tool") if isinstance(state.get("last_tool"), dict) else {}
        tool = str(event.get("tool") or prev_tool.get("tool") or "tool")
        detail_text = _tool_detail(event) or " ".join(str(event.get("reason") or "").split())[:200]
        state["last_tool"] = {"tool": tool, "detail": detail_text, "status": "error"}
        _record_touched_path(state, event.get("path"), tool)
        warning = dict(turn=state.get("turn", 1), observed_at=time.time(),
                       tool=event.get("tool"), reason=event.get("reason"),
                       command=event.get("command"), native_kind=event.get("native_kind"))
        state.setdefault("turn_failure_details", []).append(warning)
        active = state.setdefault("active_tools", {})
        if event.get("tool_id"):
            active.pop(event["tool_id"], None)
        elif len(active) == 1 and next(iter(active)).startswith("uncorrelated:"):
            active.clear()
        state["phase"] = "tool: " + ", ".join(active.values()) if active else "task failure reported"
        detail = " ".join(str(event.get("reason") or "").split())
        if event.get("tool"):
            detail = f"{event['tool']}: {detail}" if detail else str(event["tool"])
        if detail:
            recent = state.get("task_failure_reasons", [])[-(TASK_FAILURE_REASONS - 1):]
            state["task_failure_reasons"] = recent + [detail[:300]]
    elif kind in {"terminal_completed", "terminal_failed"}:
        if event.get("usage_cumulative"):
            if state.get("terminal"):
                state.update(terminal="failed", terminal_reason="duplicate AGY result",
                             failure_kind="protocol", attempt_failed=True, answer="")
                return
            from claivelib.usage import record_cumulative
            try:
                record_cumulative(state, event)
            except ValueError as error:
                state.update(terminal="failed", terminal_reason=str(error), failure_kind="protocol",
                             attempt_failed=True, answer="", phase="finishing")
                return
        state["terminal"] = event.get("terminal")
        state["terminal_reason"] = event.get("reason")
        state["answer"] = event.get("text", "")
        state["phase"] = "finishing"
        if event.get("failure_kind") in FALLBACKABLE_FAILURES:
            state["failure_kind"] = event["failure_kind"]
        if kind == "terminal_failed" and event.get("usage_cumulative"):
            state["attempt_failed"] = True
    elif kind == "session_bound":
        launch = state.get("launch") if isinstance(state.get("launch"), dict) else {}
        if launch.get("session_logging", state.get("session_logging", True)):
            if event.get("strict") and state.get("session_id") not in (None, event["session_id"]):
                state.update(terminal="failed", terminal_reason="AGY conversation id changed",
                             failure_kind="protocol", attempt_failed=True, answer="", phase="finishing")
                return
            state["session_id"] = event["session_id"]  # engines that choose their own session ID
    elif kind == "quota_exhausted":
        state["quota_exhausted"] = True
        state["fallback_requires_user_approval"] = True
        if event.get("reset_at"):
            state["quota_reset_at"] = event["reset_at"]


FALLBACKABLE_FAILURES = {"timeout", "stall_timeout", "tool_idle_timeout", "output_truncated", "quota", "worker", "protocol"}

PER_TURN_RESET_KEYS = ("ended_at", "error", "terminal", "terminal_reason", "budget_warning", "quota_exhausted",
                       "quota_reset_at", "fallback_requires_user_approval", "report", "report_state",
                       "report_error", "needs_parent", "failure_kind", "active_tools", "turn_command_results",
                       "attempt_failed", "turn_usage", "workspace_delta", "time_wrap_up_sent",
                       "time_wrap_up_error", "consecutive_truncations", "truncation_hint_sent",
                       "truncation_steering_error", "time_wrap_up_attempted", "shutdown_error",
                       "event_steps", "last_tool", "touched_files", "turn_started_at",
                       "last_tool_interrupt", "worker_cgroup",
                       "latest_intent", "activity", "last_check", "account_failover_exhausted")


def context_overflow_reason(reason):
    """Recognize provider errors that say the request context could not continue."""
    text = str(reason or "").casefold()
    markers = ("autocompact", "context window", "context length", "context_length_exceeded",
               "maximum context", "prompt is too long")
    return any(marker in text for marker in markers)


def previous_turn_incident(state):
    """Format the prior reusable-turn failure once for the next model prompt."""
    status = state.get("status")
    if status not in {"failed", "cancelled", "timed_out"}:
        status = state.get("last_turn_status")
    if status not in {"failed", "cancelled", "timed_out"}:
        return None
    turn = state.get("turn")
    if isinstance(turn, bool) or not isinstance(turn, int) or turn < 1:
        return None
    if state.get("incident_noted_turn") == turn:
        return None
    default_kind = {"failed": "worker", "cancelled": "cancelled", "timed_out": "timeout"}[status]
    failure_kind = " ".join(str(state.get("failure_kind") or default_kind).split()) or default_kind
    error = " ".join(str(state.get("terminal_reason") or state.get("error") or "").split())
    error = error[:200] if error else "unknown error"
    return (f"[claive] The previous turn ({turn}) ended {status} ({failure_kind}): {error}. "
            "This message did not cause it.")


def rebuild_for_account_failover(state, engine, profile):
    """Rebuild launch and command on another account profile, preserving exact model and effort."""
    launch = launch_config(state)
    workspace = ((state.get("actual_workspace") or state["workspace"])
                 if engine.cwd_is_worktree else state["workspace"])
    effort = state["reasoning_effort"]
    steps = state.get("max_model_steps")
    fresh_launch = engine.resolve_launch(
        provider=launch.get("provider"), model=launch.get("model"), reasoning_effort=effort,
        read_only=bool(launch.get("read_only")), web=bool(launch.get("web")),
        output_schema=launch.get("output_schema"),
        session_logging=bool(launch.get("session_logging", True)),
        isolation=dict(launch.get("isolation") or {}), session_id=None,
        session_root=str(root() / "sessions"), workspace=workspace,
        steering=bool(launch.get("steering")), account_profile=profile,
    )
    fresh_launch["read_mode"] = launch.get("read_mode", "write")
    fresh_launch["allowed_models"] = list(launch.get("allowed_models") or [])
    for key in ("worktree_setup", "notify_cmd", "notify_worker"):
        if key in launch:
            fresh_launch[key] = launch[key]
    engine.validate_launch(fresh_launch)
    request = TurnRequest(
        binary=fresh_launch["binary"], workspace=workspace, prompt_file=state["prompt_file"],
        session_id=None, provider=fresh_launch["provider"], model=fresh_launch["model"],
        reasoning_effort=effort, max_model_steps=steps,
        read_only=fresh_launch["read_only"], web=fresh_launch["web"],
        output_schema=fresh_launch["output_schema"],
        session_logging=fresh_launch["session_logging"], isolation=fresh_launch["isolation"],
        session_dir=fresh_launch.get("session_dir"), steering=bool(fresh_launch.get("steering")),
        allowed_models=tuple(fresh_launch["allowed_models"]),
        account_home=profile["home"],
    )
    check_engine_policy(engine.name, request.model, request.reasoning_effort, request.allowed_models)
    validate_turn(engine.name, request)
    command = build_command(engine, request)
    return fresh_launch, command


def rebuild_for_fallback(state, engine, new_model):
    launch = launch_config(state)
    provider = launch.get("provider")
    if engine.name == "pi" and "/" in new_model:
        provider, new_model = split_pi_model(new_model, None)
    read_only = bool(launch.get("read_only"))
    web = bool(launch.get("web"))
    output_schema = launch.get("output_schema")
    session_logging = bool(launch.get("session_logging", True))
    isolation = dict(launch.get("isolation") or {})
    workspace = ((state.get("actual_workspace") or state["workspace"])
                 if engine.cwd_is_worktree else state["workspace"])
    prompt_file = state["prompt_file"]
    effort = engine.fallback_effort_for(new_model, state["reasoning_effort"])
    steps = state.get("max_model_steps")
    fresh_session = engine.resolve_session_id(None, session_logging)
    account_profile = launch.get("account_profile") if isinstance(launch.get("account_profile"), dict) else None
    if not state.get("account_pinned") and engine.name in {"codex", "agy"}:
        from claivelib import accounts
        pool = accounts.load_pool(engine.name, policy=config.engine_policy(engine.name))
        if pool is not None:
            selected, _skipped = accounts.next_available(pool, model=new_model)
            if selected is not None:
                account_profile = selected
    fresh_launch = engine.resolve_launch(
        provider=provider, model=new_model, read_only=read_only, web=web,
        output_schema=output_schema, session_logging=session_logging,
        isolation=isolation, session_id=fresh_session,
        session_root=str(root() / "sessions"), workspace=workspace,
        steering=bool(launch.get("steering")), account_profile=account_profile,
    )
    fresh_launch["allowed_models"] = list(launch.get("allowed_models") or [])
    if "read_mode" in launch:
        fresh_launch["read_mode"] = launch["read_mode"]
    engine.validate_launch(fresh_launch)
    request = TurnRequest(
        binary=fresh_launch["binary"], workspace=workspace, prompt_file=prompt_file,
        session_id=fresh_session, provider=fresh_launch["provider"], model=fresh_launch["model"],
        reasoning_effort=effort, max_model_steps=steps,
        read_only=fresh_launch["read_only"], web=fresh_launch["web"],
        output_schema=fresh_launch["output_schema"],
        session_logging=fresh_launch["session_logging"], isolation=fresh_launch["isolation"],
        session_dir=fresh_launch.get("session_dir"), steering=bool(fresh_launch.get("steering")),
        allowed_models=tuple(fresh_launch["allowed_models"]),
        account_home=(fresh_launch["account_profile"].get("home")
                      if isinstance(fresh_launch.get("account_profile"), dict) else None),
    )
    check_engine_policy(engine.name, request.model, request.reasoning_effort, request.allowed_models)
    validate_turn(engine.name, request)
    fresh_launch["reasoning_effort"] = effort
    command = build_command(engine, request)
    return fresh_launch, command, fresh_session


def supervise(job_id, control=None):
    from claivelib import accounts, budget, inbox as inbox_mod
    started = time.time()
    path = job_path(job_id)
    try:
        started = json.loads((path / "spawn.json").read_text())["spawned_at"]
    except (OSError, ValueError, KeyError):
        pass

    def progress(step):
        print(f"claive: +{time.time() - started:.2f}s {step}", flush=True)

    progress("supervisor entered")
    state = load(path, check_alive=False)
    progress("state loaded")
    for key in PER_TURN_RESET_KEYS:
        state.pop(key, None)
    state["malformed_events"] = 0
    state["turn_task_failures"] = 0
    state["turn_failure_details"] = []
    state["turn_handoffs"] = 0
    state["turn_prompt_file"] = state["prompt_file"]
    state.setdefault("handoffs", 0)
    state.setdefault("budget_missed", 0)
    (path / "result.txt").unlink(missing_ok=True)
    engine = get_engine(state.get("engine", DEFAULT_ENGINE))
    if not isinstance(state.get("fallbacks"), list):
        state["fallbacks"] = []
    if not isinstance(state.get("fallback_models"), list):
        fallback_raw = state.get("fallback_models")
        state["fallback_models"] = parse_fallback_models(fallback_raw) if fallback_raw else []
    stopping = (path / "cancel.request").exists()
    child = None
    transport = None
    timed_out = False
    timeout_start = None
    last_event_monotonic = time.monotonic()
    limit_failure = None
    limit_error = None
    budget_values = None
    gate = {"stop": None, "seen": []}
    subreaper_pid = os.getpid() if procgroup.subreaper_active() else None
    child_exit_pending = True
    cgroup_dir = None
    scope_unit = None
    infra_snapshot = set()
    seen_first_tool = False
    tool_last_activity = time.monotonic()
    tool_idle_strikes = 0
    attempt_had_prior_session = bool(worker_session_id(state))
    attempt_seen_tool = False
    attempt_seen_output = False
    attempt_seen_model_completion = False
    account_pool = (
        accounts.load_pool(engine.name, policy=config.engine_policy(engine.name))
        if (not state.get("account_pinned") and engine.name in accounts.PROFILE_ENV_VARS)
        else None
    )
    attempted_profiles = []
    if account_pool is not None and not isinstance(state.get("account_failovers"), list):
        state["account_failovers"] = []

    def stop_requested(_signum, _frame):
        nonlocal stopping
        stopping = True
        if control is not None:
            control["stopping"] = True

    def note_child_exit(_signum, _frame):
        nonlocal child_exit_pending
        child_exit_pending = True

    def reap_adopted_children(process):
        nonlocal child_exit_pending
        if subreaper_pid and child_exit_pending:
            # Popen owns the direct child's exit status. Only reap other zombies.
            child_exit_pending = False
            procgroup.reap_reparented({process.pid})

    signal.signal(signal.SIGTERM, stop_requested)
    signal.signal(signal.SIGINT, stop_requested)
    # A foreground run whose terminal closes gets SIGHUP; stop the worker (it is in its own
    # session and would outlive us) and release the worktree instead of dying mid-turn.
    signal.signal(signal.SIGHUP, stop_requested)

    contract = state.get("acceptance_contract") or {}
    isolation_info = launch_config(state).get("isolation") or {}
    will_snapshot = (contract.get("owned_paths") is not None
                     or bool(contract.get("checks"))
                     or isolation_info.get("owner") == "claive")
    state.update(
        supervisor_pid=os.getpid(),
        supervisor_identity=identity(os.getpid()),
        status="running",
        phase="snapshotting workspace" if will_snapshot else "launching worker",
        turn_started_at=time.time(),
        request_receipts=True,
    )
    save(path / "state.json", state)
    acceptance.begin(path, state)
    progress("acceptance ready")
    if (path / "cancel.request").exists():
        stopping = True
    if not stopping:
        state["phase"] = "launching worker"
        save(path / "state.json", state)

    def update_budget(event):
        if budget_values is None or state.get("terminal"):
            return
        message = None
        if event.get("type") == "context_compacted":
            state["budget_missed"] += 1
            state["budget_phase"] = "none"
            gate["stop"] = None
            message = budget.compaction_message(state["workspace"])
        elif event.get("type") == "context_usage":
            tokens = state["context_tokens"] = event["tokens"]
            phase = state["budget_phase"]
            if tokens >= budget_values["stop"] and phase != "stopping":
                message = budget.stop_message(tokens, budget_values, with_template=phase == "none")
                state["budget_phase"] = "stopping"
                # The gate denies tool calls early; stdin still delivers the stop if the gate fails.
                gate["stop"] = budget.gate_deny_message(tokens, budget_values)
            elif tokens >= budget_values["warn"] and phase == "none":
                message = budget.warn_message(tokens, budget_values)
                state["budget_phase"] = "warned"
        if message is not None:
            save(path / "state.json", state)
            try:
                steering.submit(path, message, source="budget")
            except ValueError as error:
                state["budget_error"] = str(error)

    def close_transport():
        if transport:
            try:
                transport.close()
            except (OSError, steering.ReceiptError) as error:
                if budget_values is None:
                    raise
                state["budget_context_error"] = str(error)

    def refresh_cgroup():
        nonlocal cgroup_dir
        if cgroup_dir is None and scope_unit and child is not None:
            cgroup_dir = procgroup.cgroup_scope_dir(child.pid, scope_unit)
            if cgroup_dir:
                state["worker_cgroup"] = str(cgroup_dir)
        return cgroup_dir

    def apply_events(normalized):
        """Apply one native event; then publish its tool calls and any stop change to the budget gate."""
        nonlocal last_event_monotonic, limit_failure, limit_error
        nonlocal seen_first_tool, tool_last_activity, tool_idle_strikes
        nonlocal attempt_seen_tool, attempt_seen_output, attempt_seen_model_completion
        refresh_cgroup()
        tool_ids = [item["tool_id"] for item in normalized if item.get("type") == "tool_started" and item.get("tool_id")]
        stop_before = gate["stop"]
        for normalized_event in normalized:
            if normalized_event.get("type") != "control_response":
                now_mono = time.monotonic()
                last_event_monotonic = now_mono
                tool_last_activity = now_mono
            if normalized_event.get("type") == "tool_started":
                seen_first_tool = True
                attempt_seen_tool = True
                tool_last_activity = time.monotonic()
            elif normalized_event.get("type") in {"tool_completed", "tool_probe", "task_warning"}:
                attempt_seen_tool = True
            elif normalized_event.get("type") == "output_delta" and normalized_event.get("text"):
                attempt_seen_output = True
            elif (normalized_event.get("type") == "model_step"
                  and normalized_event.get("native_kind") != "turn.started"):
                attempt_seen_model_completion = True
            event_update(state, normalized_event)
            if not state.get("active_tools"):
                tool_idle_strikes = 0
            if normalized_event.get("native_kind") == "tool_output_truncated":
                state["consecutive_truncations"] = state.get("consecutive_truncations", 0) + 1
                if not state.get("truncation_hint_sent") and transport:
                    state["truncation_hint_sent"] = True
                    save(path / "state.json", state)
                    try:
                        steering.submit(path, runtime_limits.TRUNCATION_HINT, source="truncation")
                    except (OSError, ValueError) as error:
                        state["truncation_steering_error"] = str(error)
                if state["consecutive_truncations"] >= 3:
                    limit_failure = "output_truncated"
                    limit_error = "three tool calls hit the output token limit without a successful tool; split the calls or choose another model"
            elif normalized_event.get("type") in {"tool_completed", "tool_probe"}:
                state["consecutive_truncations"] = 0
            update_budget(normalized_event)
            if budget_values is not None:
                try:
                    budget.observe_entry(path, state, normalized_event)
                except (OSError, ValueError) as error:
                    state["budget_context_error"] = str(error)
            if transport:
                try:
                    transport.observe(normalized_event)
                except steering.ReceiptError as error:
                    if budget_values is None:
                        raise
                    state["budget_context_error"] = str(error)
                if state.get("terminal"):
                    close_transport()
        if budget_values is not None and (tool_ids or gate["stop"] != stop_before):
            gate["seen"] = (gate["seen"] + tool_ids)[-budget.GATE_IDS:]
            try:
                budget.write_gate(path, gate["stop"], gate["seen"])
            except OSError as error:
                state["budget_error"] = str(error)

    def consume_line(line):
        nonlocal seen_init
        try:
            event = json.loads(line)
        except (ValueError, UnicodeDecodeError):
            if engine.allows_startup_banner and not seen_init:
                apply_events([dict(type="activity", native_kind="startup_banner")])
                return
            event = None
        try:
            if not isinstance(event, dict):
                raise ValueError("event is not an object")
            normalized = engine.normalize_event(event)
            seen_init = True  # Any valid event ends startup-banner tolerance.
            apply_events(normalized)
        except (ValueError, UnicodeDecodeError):
            state["malformed_events"] += 1
            if engine.name == "agy":
                state.update(attempt_failed=True, terminal="failed", failure_kind="protocol",
                             terminal_reason="malformed AGY event", answer="")

    attempt = 0
    previous_child_handler = signal.signal(signal.SIGCHLD, note_child_exit) if subreaper_pid else None
    try:
        setup_failed = False
        setup = launch_config(state).get("worktree_setup")
        if setup and state.get("turn", 1) == 1 and not stopping:
            from claivelib import memcap
            setup_log = path / "worktree-setup.log"
            setup_timeout = config.launch_setting("worktree_setup_timeout", 900)
            setup_exit = None
            try:
                with memcap.hold_lock("heavy", cancelled=lambda: stopping), setup_log.open("w") as log:
                    if not stopping:
                        process = subprocess.Popen(["/bin/sh", "-c", setup], cwd=state["actual_workspace"],
                                                   env=dict(os.environ, DOT_HEAVY_ACTIVE="claive-setup"),
                                                   stdout=log, stderr=log, start_new_session=True)
                        deadline = time.monotonic() + setup_timeout
                        while process.poll() is None and not stopping and time.monotonic() < deadline:
                            reap_adopted_children(process)
                            try:
                                process.wait(timeout=min(0.1, max(0.001, deadline - time.monotonic())))
                            except subprocess.TimeoutExpired:
                                pass
                        if process.poll() is None:
                            procgroup.terminate_tree(
                                process.pid, grace=0.2,
                                subreaper_pid=subreaper_pid, reap_exclude={process.pid},
                            )
                            process.wait()
                            setup_exit = memcap.TIMEOUT_EXIT
                        else:
                            setup_exit = process.returncode
            except memcap.LockCancelled:
                pass
            if stopping:
                setup_failed = True
                state.update(status="cancelled", exit_code=130)
            elif setup_exit:
                setup_failed = True
                state.update(status="failed", failure_kind="worktree_setup", exit_code=setup_exit,
                             error=f"worktree setup failed (exit {setup_exit}); see {setup_log}")
        elif stopping:
            setup_failed = True
            state.update(status="cancelled", exit_code=130)
        if not setup_failed and engine.name == "claude" and isinstance(launch_config(state).get("budget"), dict):
            budget.begin_turn(path, state)
        while True:
            if setup_failed:
                break
            if stopping:
                state.update(status="cancelled", exit_code=130)
                break
            seen_init = False
            state["attempt"] = attempt + 1
            values = launch_config(state).get("budget")
            budget_values = values if engine.name == "claude" and isinstance(values, dict) else None
            state["context_tokens"] = 0
            state["budget_phase"] = "none"
            gate.update(stop=None, seen=[])
            if budget_values is not None:
                budget.write_gate(path, None, [])
            if attempt > 0:
                for key in PER_TURN_RESET_KEYS:
                    if key not in {"time_wrap_up_sent", "time_wrap_up_attempted", "time_wrap_up_error", "truncation_hint_sent"}:
                        state.pop(key, None)
                state.pop("answer", None)
                state.pop("exit_code", None)
                state["malformed_events"] = 0
                (path / "result.txt").unlink(missing_ok=True)
                state.update(status="running", phase="launching worker", turn_started_at=time.time())
                save(path / "state.json", state)
            turn_timeout = state.get("turn_timeout")
            if turn_timeout is not None:
                try:
                    turn_timeout = parse_turn_timeout(turn_timeout)
                except ValueError:
                    turn_timeout = None
            tool_idle_timeout = state.get("tool_idle_timeout")
            if tool_idle_timeout is not None:
                try:
                    tool_idle_timeout = runtime_limits.seconds(tool_idle_timeout, "tool_idle_timeout", 0)
                except ValueError:
                    tool_idle_timeout = 0
            else:
                tool_idle_timeout = 0
            log_mode = "a" if (state.get("reusable") or attempt > 0) else "w"
            child = None
            timed_out = False
            limit_failure = None
            limit_error = None
            state["consecutive_truncations"] = 0
            kill_at = None
            sigkill_sent_at = None
            cgroup_dir = None
            scope_unit = None
            infra_snapshot = set()
            seen_first_tool = False
            attempt_seen_tool = False
            attempt_seen_output = False
            attempt_seen_model_completion = False
            account_launch_error = None
            tool_last_activity = time.monotonic()
            tool_idle_strikes = 0
            active_profile = (launch_config(state).get("account_profile")
                              if isinstance(launch_config(state).get("account_profile"), dict) else None)
            if account_pool is not None and not attempt_had_prior_session and attempt == 0:
                if active_profile is None or accounts.active_cooldown(
                        engine.name, active_profile, model=state.get("model")) is not None:
                    prev_id = active_profile["id"] if active_profile else None
                    replacement, skipped = accounts.next_available(
                        account_pool, model=state.get("model"), exclude_ids=attempted_profiles)
                    if replacement is None:
                        earliest = min((item["until"] for item in skipped), default=None)
                        exhausted = accounts.exhaustion_record(
                            reason="cooldown", attempted=attempted_profiles, skipped=skipped,
                            max_attempts=account_pool["max_attempts"], earliest_until=earliest)
                        msg = accounts.format_exhaustion(
                            engine.name, reason="cooldown", attempted=attempted_profiles, skipped=skipped,
                            max_attempts=account_pool["max_attempts"], earliest_until=earliest)
                        state["session_id"] = None
                        state["account_failover_exhausted"] = exhausted
                        state.update(status="failed", failure_kind="account_exhausted", error=msg)
                        from claivelib import telemetry
                        telemetry.record_account_failover(
                            state, from_profile=prev_id, to_profile=None, reason="cooldown",
                            env_var=account_pool["env"], model=state.get("model"),
                            effort=state.get("reasoning_effort"), attempt=state["attempt"],
                            exhausted=True, attempted_count=len(attempted_profiles),
                            skipped_cooling=[item["id"] for item in skipped])
                        break
                    try:
                        fresh_launch, fresh_command = rebuild_for_account_failover(state, engine, replacement)
                    except Exception as error:
                        state.update(status="failed", failure_kind="launch", error=str(error))
                        break
                    if prev_id and prev_id != replacement["id"]:
                        from claivelib import telemetry
                        state.setdefault("account_failovers", []).append({
                            "from_profile": prev_id, "to_profile": replacement["id"],
                            "reason": "cooldown", "model": state.get("model"),
                            "effort": state.get("reasoning_effort"), "attempt": state["attempt"],
                        })
                        telemetry.record_account_failover(
                            state, from_profile=prev_id, to_profile=replacement["id"],
                            reason="cooldown", env_var=account_pool["env"],
                            model=state.get("model"), effort=state.get("reasoning_effort"),
                            attempt=state["attempt"])
                    state["launch"] = fresh_launch
                    state["command"] = fresh_command
                    state["session_id"] = None
                    active_profile = fresh_launch["account_profile"]
                    save(path / "state.json", state)
            if account_pool is not None and active_profile is not None:
                if active_profile["id"] not in attempted_profiles:
                    attempted_profiles.append(active_profile["id"])
                if not Path(active_profile["home"]).is_dir():
                    account_launch_error = "profile_missing"
            stderr_path = path / "stderr.log"
            try:
                attempt_stderr_start = stderr_path.stat().st_size if (log_mode == "a" and stderr_path.is_file()) else 0
            except OSError:
                attempt_stderr_start = 0
            if account_launch_error == "profile_missing":
                state["exit_code"] = None
                state["terminal"] = "failed"
                state["terminal_reason"] = f"account profile {active_profile['id']} home directory is missing"
                state["answer"] = ""
            else:
                exec_cmd, scope_unit = procgroup.wrap_scoped_command(
                    state["command"],
                    f"claive-{job_id}-t{state.get('turn', 1)}-a{state['attempt']}",
                )
                child_env = dict(os.environ, CLAIVE_WORKER_ID=job_id, CLAIVE_BIN=launcher_path(), **engine.child_env_for_turn(turn_request(state)))
                if state.get("engine") == "pi":
                    # Rebuilt every turn so models.json edits and config changes take effect.
                    overlay = provider.overlay_agent_dir(root())
                    if overlay:
                        child_env["PI_CODING_AGENT_DIR"] = overlay
                        state["provider_base_url"] = provider.override_url()
                    else:
                        state.pop("provider_base_url", None)
                with (path / "events.jsonl").open(log_mode) as events, (path / "stderr.log").open(log_mode) as errors:
                    if budget_values is not None:
                        try:
                            initial_input = engine.initial_input(soft_read_request(engine, turn_request(state)))
                            initial_input = budget.initial_input(path, state, engine, initial_input)
                        except (OSError, ValueError) as error:
                            budget.recovery_failure(path, state, "", str(error))
                            break
                    else:
                        initial_input = engine.initial_input(soft_read_request(engine, turn_request(state)))
                    child = subprocess.Popen(exec_cmd, stdout=subprocess.PIPE, stderr=errors,
                                             stdin=subprocess.PIPE if initial_input is not None else subprocess.DEVNULL,
                                             bufsize=0, start_new_session=True,
                                             cwd=(state.get("actual_workspace") or state["workspace"])
                                             if engine.cwd_is_worktree else state["workspace"],
                                             env=child_env)
                    os.set_blocking(child.stdout.fileno(), False)
                    progress("worker process started")
                    transport = steering.Transport(path, state, child.stdin, initial_input) if initial_input is not None else None
                    if timeout_start is None:
                        timeout_start = time.monotonic()
                    now_started = time.monotonic()
                    last_event_monotonic = now_started
                    tool_last_activity = now_started
                    refresh_cgroup()
                    infra_snapshot = procgroup.snapshot_infra(
                        child.pid, subreaper_pid=subreaper_pid, cgroup_dir=cgroup_dir
                    )
                    state["worker_pid"] = child.pid
                    state["worker_identity"] = identity(child.pid)
                    state["phase"] = "waiting for first event"
                    save(path / "state.json", state)
                    pending = b""
                    last_save = 0

                    def _drain_stdout(fd):
                        nonlocal pending, infra_snapshot
                        eof = False
                        lines_batch = []
                        while True:
                            try:
                                chunk = os.read(fd, 65536)
                            except (BlockingIOError, OSError):
                                break
                            if not chunk:
                                eof = True
                                break
                            events.write(chunk.decode("utf-8", errors="replace"))
                            pending += chunk
                            while b"\n" in pending:
                                line, pending = pending.split(b"\n", 1)
                                if line.strip():
                                    lines_batch.append(line)
                        events.flush()
                        was_pre_tool = not seen_first_tool
                        for line in lines_batch:
                            consume_line(line)
                        if lines_batch and was_pre_tool and not seen_first_tool and child is not None:
                            refresh_cgroup()
                            infra_snapshot |= procgroup.snapshot_infra(
                                child.pid, subreaper_pid=subreaper_pid, cgroup_dir=cgroup_dir
                            )
                        return eof

                    def _poll_interrupt_tool():
                        nonlocal tool_last_activity
                        req_dir = path / "interrupt-tool" / "requests"
                        if not req_dir.is_dir():
                            return
                        for req_file in sorted(req_dir.glob("*.json")):
                            try:
                                req_data = json.loads(req_file.read_text(encoding="utf-8"))
                            except (OSError, ValueError):
                                req_data = {}
                            req_file.unlink(missing_ok=True)
                            req_id = req_data.get("id") or req_file.stem
                            refresh_cgroup()
                            killed = procgroup.interrupt_tool_children(
                                child.pid, infra_snapshot, grace=0.5,
                                subreaper_pid=subreaper_pid, cgroup_dir=cgroup_dir,
                            )
                            tool_last_activity = time.monotonic()
                            steered = False
                            steer_error = None
                            steer_msg = req_data.get("message")
                            if transport and launch_config(state).get("steering") and not state.get("terminal"):
                                extra = (" " + steer_msg.strip()) if isinstance(steer_msg, str) and steer_msg.strip() else ""
                                try:
                                    steering.submit(
                                        path,
                                        runtime_limits.TOOL_INTERRUPTED_NOTE.format(extra=extra),
                                        source="tool_interrupt",
                                    )
                                    transport.pump()
                                    steered = True
                                except (OSError, ValueError) as error:
                                    steer_error = str(error)
                            receipt = {
                                "id": req_id,
                                "status": "completed",
                                "killed_pids": killed,
                                "steered": steered,
                                "steer_error": steer_error,
                                "at": time.time(),
                            }
                            state["last_tool_interrupt"] = receipt
                            (path / "interrupt-tool" / "receipts").mkdir(parents=True, exist_ok=True)
                            save(path / "interrupt-tool" / "receipts" / f"{req_id}.json", receipt)
                            save(path / "state.json", state)

                    with selectors.DefaultSelector() as selector:
                        selector.register(child.stdout, selectors.EVENT_READ)
                        while selector.get_map() or child.poll() is None:
                            reap_adopted_children(child)
                            now = time.monotonic()
                            if transport and not stopping and not timed_out and not state.get("terminal"):
                                transport.pump()
                            if not stopping and not timed_out and not state.get("terminal") and child.poll() is None:
                                _poll_interrupt_tool()
                            action = runtime_limits.turn_action(
                                now - timeout_start, now - last_event_monotonic, state.get("active_tools"),
                                turn_timeout, state.get("stall_timeout", 180), state.get("turn_grace", 0),
                                bool(state.get("time_wrap_up_attempted") or state.get("time_wrap_up_sent")),
                                tool_idle=tool_idle_timeout, tool_inactive=now - tool_last_activity,
                                streaming_final=bool(not state.get("active_tools") and state.get("steps", 0) > 0),
                            )
                            if action == "wrap_up" and not timed_out and not stopping and not state.get("terminal"):
                                state["time_wrap_up_attempted"] = True
                                save(path / "state.json", state)
                                if transport:
                                    try:
                                        steering.submit(path, runtime_limits.WRAP_UP, source="time_budget")
                                        state["time_wrap_up_sent"] = True
                                        transport.pump()
                                    except (OSError, ValueError) as error:
                                        state["time_wrap_up_error"] = str(error)
                                else:
                                    state["time_wrap_up_error"] = "no steering transport; wrap-up was not delivered"
                            if (action == "tool_idle_timeout" and not timed_out and not stopping
                                    and not state.get("terminal") and child.poll() is None):
                                if tool_idle_strikes == 0:
                                    tool_idle_strikes = 1
                                    refresh_cgroup()
                                    killed = procgroup.interrupt_tool_children(
                                        child.pid, infra_snapshot, grace=0.5,
                                        subreaper_pid=subreaper_pid, cgroup_dir=cgroup_dir,
                                    )
                                    tool_last_activity = time.monotonic()
                                    if killed:
                                        steered = False
                                        steer_error = None
                                        if transport and launch_config(state).get("steering"):
                                            try:
                                                steering.submit(
                                                    path,
                                                    runtime_limits.TOOL_IDLE_WRAP_UP.format(seconds=tool_idle_timeout),
                                                    source="tool_idle_timeout",
                                                )
                                                transport.pump()
                                                steered = True
                                            except (OSError, ValueError) as error:
                                                steer_error = str(error)
                                        state["last_tool_interrupt"] = {
                                            "source": "tool_idle_timeout",
                                            "killed_pids": killed,
                                            "steered": steered,
                                            "steer_error": steer_error,
                                            "at": time.time(),
                                        }
                                        save(path / "state.json", state)
                                    else:
                                        limit_failure = "tool_idle_timeout"
                                        limit_error = f"active tool stalled for {tool_idle_timeout:g}s without output"
                                else:
                                    limit_failure = "tool_idle_timeout"
                                    limit_error = f"active tool stalled for {tool_idle_timeout:g}s without output"
                            if (not timed_out and not stopping and child.poll() is None
                                    and (limit_failure or action in {"timeout", "stall_timeout"})):
                                if not limit_failure:
                                    limit_failure = action
                                    limit_error = (f"turn stream stalled for {state.get('stall_timeout', 180):g}s"
                                                   if action == "stall_timeout" else
                                                   f"turn timed out after {turn_timeout:g}s")
                                timed_out = True
                                state["status"] = "cancelling"
                                state["phase"] = "stopping worker"
                                save(path / "state.json", state)
                                kill_at = now
                                refresh_cgroup()
                                procgroup.signal_tree(
                                    child.pid, signal.SIGTERM,
                                    subreaper_pid=subreaper_pid, cgroup_dir=cgroup_dir,
                                )
                            elif stopping and kill_at is None:
                                state["status"] = "cancelling"
                                state["phase"] = "stopping worker"
                                save(path / "state.json", state)
                                kill_at = time.monotonic()
                                refresh_cgroup()
                                procgroup.signal_tree(
                                    child.pid, signal.SIGTERM,
                                    subreaper_pid=subreaper_pid, cgroup_dir=cgroup_dir,
                                )
                            if kill_at is not None and time.monotonic() - kill_at > KILL_GRACE_SECONDS:
                                if sigkill_sent_at is None or time.monotonic() - sigkill_sent_at >= 0.25:
                                    refresh_cgroup()
                                    procgroup.terminate_tree(
                                        child.pid, grace=0.0,
                                        subreaper_pid=subreaper_pid, cgroup_dir=cgroup_dir,
                                        reap_exclude={child.pid},
                                    )
                                    sigkill_sent_at = time.monotonic()
                            for key, _mask in selector.select(0.01 if transport and transport.pending else 0.25):
                                if _drain_stdout(key.fd):
                                    selector.unregister(key.fileobj)
                            if child.poll() is not None and selector.get_map():
                                for key, _mask in selector.select(0.05):
                                    if _drain_stdout(key.fd):
                                        selector.unregister(key.fileobj)
                                if selector.get_map():
                                    refresh_cgroup()
                                    procgroup.terminate_tree(
                                        child.pid, grace=0.2 if kill_at is None else 0.0,
                                        subreaper_pid=subreaper_pid, cgroup_dir=cgroup_dir,
                                        reap_exclude={child.pid},
                                    )
                                    _drain_stdout(child.stdout.fileno())
                                    try:
                                        selector.unregister(child.stdout)
                                    except (KeyError, ValueError):
                                        pass
                                    break
                            if time.monotonic() - last_save > 0.25:
                                save(path / "state.json", state)
                                last_save = time.monotonic()
                    if pending.strip():
                        consume_line(pending)
                    close_transport()
                    state["exit_code"] = child.wait()
                    refresh_cgroup()
                    procgroup.terminate_tree(
                        child.pid, grace=0.0,
                        subreaper_pid=subreaper_pid, cgroup_dir=cgroup_dir,
                        reap_exclude={child.pid},
                    )
                    child.stdout.close()
            if engine.name == "agy" and not account_launch_error:
                from claivelib.usage import record_cumulative
                record_cumulative(state)
            stderr_text_all = (path / "stderr.log").read_text(errors="replace") if (path / "stderr.log").is_file() else ""
            actual = engine.discover_workspace(state["command"], stderr_text_all)
            if actual:
                state["actual_workspace"] = actual
            answer = state.pop("answer", "")
            final_text = answer if isinstance(answer, str) else json.dumps(answer)
            from claivelib import messaging
            messaging._write_text(path / "result.txt", final_text)
            messaging._write_text(path / "results" / f"turn-{state['turn']:04}.txt", final_text)
            if state.get("reusable"):
                (path / f"turn-{state['turn']:04}.txt").write_text(
                    answer if isinstance(answer, str) else json.dumps(answer))
            if stopping:
                state["status"] = "cancelled"
            elif timed_out or limit_failure:
                state["status"] = "failed"
                state["failure_kind"] = limit_failure or "timeout"
                state["error"] = limit_error or f"turn timed out after {'%g' % turn_timeout}s"
            elif state["exit_code"] != 0 or state.get("terminal") != "completed" or state["malformed_events"]:
                state["status"] = "failed"
                state["error"] = (f"exit={state['exit_code']}; terminal={state.get('terminal', 'missing')}; "
                                  f"malformed events={state['malformed_events']}")
                if state.get("terminal_reason"):
                    state["error"] += "; " + str(state["terminal_reason"])
                if state.get("quota_exhausted"):
                    state["failure_kind"] = "quota"
                elif state.get("failure_kind") in FALLBACKABLE_FAILURES:
                    pass
                elif context_overflow_reason(state.get("terminal_reason")):
                    state["failure_kind"] = "context_overflow"
                elif state.get("malformed_events") or state.get("terminal") is None:
                    state["failure_kind"] = "protocol"
                else:
                    state["failure_kind"] = "worker"
            else:
                state["status"] = "completed"
            if state["status"] == "completed" and budget_values is not None:
                if state.get("budget_context_error"):
                    budget.recovery_failure(path, state, final_text, state.pop("budget_context_error"))
                    break
                previous_handoffs = state["handoffs"]
                outcome = budget.transition(path, state, final_text, engine.resolve_session_id(
                    None, launch_config(state).get("session_logging", True)), budget_values)
                if outcome:
                    if outcome == "continue":
                        state["command"] = build_command(engine, turn_request(state))
                        (path / "steering" / f"turn-{state['turn']:04}.closed").unlink(missing_ok=True)
                    save(path / "state.json", state)
                    if state["handoffs"] > previous_handoffs:
                        inbox_mod.append(inbox_mod.budget_event(
                            job_id, state.get("label", ""), state["turn"], state["turn_handoffs"],
                            state["handoffs"], state["context_tokens"], state["session_id"],
                            budget.next_step(final_text), parent_session=state.get("parent_session")))
                    if outcome == "paused":
                        break
                    attempt += 1
                    continue
            if state.get("report_contract"):
                record_report(state, answer)
            attempt_seen_output = attempt_seen_output or bool(final_text.strip())
            block_model_fallback = False
            if state["status"] == "failed" and not stopping and account_pool is not None and active_profile is not None:
                attempt_stderr = ("" if account_launch_error
                                  else accounts.read_stderr_tail(stderr_path, attempt_stderr_start))
                reason = accounts.classify_failure(
                    engine.name, state=state, stderr_text=attempt_stderr,
                    launch_error=account_launch_error,
                )
                execution_started = bool(
                    attempt_seen_tool or attempt_seen_output or attempt_seen_model_completion
                )
                can_replay_profile = (
                    not attempt_had_prior_session
                    and not execution_started
                    and reason in accounts.ELIGIBLE_REASONS
                )
                should_cooldown = (
                    reason in accounts.COOLDOWN_ALWAYS_REASONS
                    or (can_replay_profile and reason in accounts.ELIGIBLE_REASONS)
                )
                cooldown_rec = None
                if should_cooldown:
                    duration = accounts.parse_cooldown_seconds(
                        account_pool["cooldown_seconds"], state=state, stderr_text=attempt_stderr,
                    )
                    cooldown_rec = accounts.record_cooldown(
                        engine.name, active_profile, reason, duration, model=state.get("model"),
                    )
                cooldown_until = accounts.format_iso(cooldown_rec["until"]) if cooldown_rec else None
                if can_replay_profile:
                    from claivelib import telemetry
                    if len(attempted_profiles) < account_pool["max_attempts"]:
                        next_profile, skipped = accounts.next_available(
                            account_pool, model=state.get("model"), exclude_ids=attempted_profiles,
                        )
                    else:
                        next_profile = None
                        _, skipped = accounts.next_available(
                            account_pool, model=state.get("model"), exclude_ids=attempted_profiles,
                        )
                    if next_profile is not None:
                        try:
                            fresh_launch, fresh_command = rebuild_for_account_failover(
                                state, engine, next_profile,
                            )
                        except Exception as error:
                            state["account_failover_error"] = str(error)
                            block_model_fallback = True
                        else:
                            state.setdefault("account_failovers", []).append({
                                "from_profile": active_profile["id"],
                                "to_profile": next_profile["id"],
                                "reason": reason,
                                "model": state.get("model"),
                                "effort": state.get("reasoning_effort"),
                                "attempt": attempt + 1,
                                "cooldown_until": cooldown_until,
                            })
                            telemetry.record_account_failover(
                                state,
                                from_profile=active_profile["id"],
                                to_profile=next_profile["id"],
                                reason=reason,
                                env_var=account_pool["env"],
                                model=state.get("model"),
                                effort=state.get("reasoning_effort"),
                                attempt=attempt + 1,
                                cooldown_until=cooldown_until,
                            )
                            state["launch"] = fresh_launch
                            state["command"] = fresh_command
                            state["session_id"] = None
                            state.update(status="running", phase="launching worker")
                            save(path / "state.json", state)
                            attempt += 1
                            continue
                    else:
                        earliest = min((item["until"] for item in skipped), default=None)
                        state["session_id"] = None
                        state["account_failover_exhausted"] = accounts.exhaustion_record(
                            reason=reason, attempted=attempted_profiles, skipped=skipped,
                            max_attempts=account_pool["max_attempts"], earliest_until=earliest,
                        )
                        note = accounts.format_exhaustion(
                            engine.name, reason=reason, attempted=attempted_profiles, skipped=skipped,
                            max_attempts=account_pool["max_attempts"], earliest_until=earliest,
                        )
                        state["error"] = f"{state.get('error', '')}; {note}".lstrip("; ")
                        telemetry.record_account_failover(
                            state,
                            from_profile=active_profile["id"],
                            to_profile=None,
                            reason=reason,
                            env_var=account_pool["env"],
                            model=state.get("model"),
                            effort=state.get("reasoning_effort"),
                            attempt=attempt + 1,
                            cooldown_until=cooldown_until,
                            exhausted=True,
                            attempted_count=len(attempted_profiles),
                            skipped_cooling=[item["id"] for item in skipped],
                        )
                        if reason == "quota":
                            state["quota_exhausted"] = True
                            state["failure_kind"] = "quota"
                        if reason != "model_access":
                            block_model_fallback = True
                elif reason in accounts.COOLDOWN_ALWAYS_REASONS:
                    from claivelib import telemetry
                    blocked_reason = ("retained_session_pinned" if attempt_had_prior_session
                                      else "execution_started" if execution_started else None)
                    if blocked_reason:
                        state["account_failover_exhausted"] = accounts.exhaustion_record(
                            reason=reason, attempted=attempted_profiles, skipped=(),
                            max_attempts=account_pool["max_attempts"],
                            blocked_reason=blocked_reason, profile_id=active_profile["id"],
                        )
                        note = accounts.format_exhaustion(
                            engine.name, reason=reason, attempted=attempted_profiles, skipped=(),
                            max_attempts=account_pool["max_attempts"],
                            blocked_reason=blocked_reason, profile_id=active_profile["id"],
                        )
                        state["error"] = f"{state.get('error', '')}; {note}".lstrip("; ")
                        telemetry.record_account_failover(
                            state,
                            from_profile=active_profile["id"],
                            to_profile=None,
                            reason=reason,
                            env_var=account_pool["env"],
                            model=state.get("model"),
                            effort=state.get("reasoning_effort"),
                            attempt=attempt + 1,
                            cooldown_until=cooldown_until,
                            exhausted=True,
                            blocked_reason=blocked_reason,
                            attempted_count=len(attempted_profiles),
                        )
                        if reason == "quota":
                            state["quota_exhausted"] = True
                            state["failure_kind"] = "quota"
                        block_model_fallback = True
            if (state["status"] == "failed" and not stopping and not block_model_fallback
                    and state.get("failure_kind") in FALLBACKABLE_FAILURES):
                fallbacks = state.get("fallbacks")
                if not isinstance(fallbacks, list):
                    fallbacks = []
                    state["fallbacks"] = fallbacks
                fallback_models = state.get("fallback_models") or []
                if len(fallbacks) < len(fallback_models):
                    next_model = fallback_models[len(fallbacks)]
                    try:
                        fresh_launch, fresh_command, fresh_session = rebuild_for_fallback(
                            state, engine, next_model)
                    except Exception as error:
                        state["fallback_error"] = str(error)
                        break
                    prev_model = state.get("model")
                    fallbacks.append({"model": prev_model,
                                      "failure_kind": state.get("failure_kind"),
                                      "error": state.get("error")})
                    from claivelib import telemetry
                    telemetry.record_fallback(
                        state,
                        from_model=prev_model,
                        to_model=fresh_launch.get("model"),
                        failure_kind=state.get("failure_kind"),
                        error=state.get("error"),
                        attempt=attempt,
                    )
                    state["fallbacks"] = fallbacks
                    state["model"] = fresh_launch.get("model")
                    state["launch"] = fresh_launch
                    state["command"] = fresh_command
                    state["session_id"] = fresh_session
                    state.pop("truncation_hint_sent", None)
                    state["reasoning_effort"] = fresh_launch["reasoning_effort"]
                    timeout_start = None
                    state.update(status="running", phase="launching worker")
                    policy = load_policy(path, state)
                    policy["reasoning_effort"] = fresh_launch["reasoning_effort"]
                    save_policy(path, state, policy)
                    attempt += 1
                    continue
            break
    except Exception as error:
        if (timed_out or limit_failure) and not stopping:
            state["status"] = "failed"
            state["failure_kind"] = limit_failure or "timeout"
            state["error"] = limit_error or "worker stopped after its runtime limit"
            state["shutdown_error"] = str(error)
            if state.get("report_contract"):
                record_report(state, state.get("answer", ""))
        elif budget_values is not None and isinstance(error, steering.ReceiptError) and not stopping:
            budget.recovery_failure(path, state, state.get("answer", ""), str(error))
        else:
            state["status"] = "cancelled" if stopping else "failed"
            state["error"] = str(error)
            if engine.name == "agy" and isinstance(error, OSError) and error.errno == 7:
                state["error"] = "AGY process launch exceeds the OS argument limit (E2BIG); reduce the prompt size"
            if state["status"] == "failed":
                state["failure_kind"] = "supervisor" if child is not None else "launch"
                if state.get("report_contract"):
                    record_report(state, state.get("answer", ""))
        if child is not None:
            refresh_cgroup()
            procgroup.terminate_tree(
                child.pid, grace=0.0,
                subreaper_pid=subreaper_pid, cgroup_dir=cgroup_dir,
                reap_exclude={child.pid},
            )
            try:
                child.wait()
            except Exception:
                pass
    finally:
        if subreaper_pid:
            signal.signal(signal.SIGCHLD, previous_child_handler)
    try:
        close_transport()
    except (OSError, ValueError) as error:
        state["shutdown_error"] = str(error)
        if state["status"] not in {"failed", "cancelled"}:
            state.update(status="failed", failure_kind="supervisor", error=str(error))
    if not (path / "result.txt").exists():
        from claivelib import messaging
        text = state.get("answer", "")
        text = text if isinstance(text, str) else json.dumps(text)
        messaging._write_text(path / "result.txt", text)
        messaging._write_text(path / "results" / f"turn-{state['turn']:04}.txt", text)
    state.pop("answer", None)
    state["ended_at"] = time.time()
    state["phase"] = state["status"]
    acceptance.finish(path, state)
    acceptance.atomic(acceptance.directory(path, state) / "warnings.json",
                      {"count": state.get("turn_task_failures", 0), "details": state.get("turn_failure_details", [])})
    if control is None or stopping:
        release_worktree(state)
    from claivelib import turns
    turns.complete(path, state)
    save(path / "state.json", state)
    if (not stopping and state.get("status") in {"failed", "idle"}
            and state.get("failure_kind") in {"timeout", "stall", "tool_idle_timeout"}):
        iso = launch_config(state).get("isolation") or {}
        contract = state.get("acceptance_contract") or {}
        if iso.get("owner") == "claive" and contract.get("verify_in_worktree") and contract.get("checks"):
            try:
                exec_ev = acceptance.view(path, state)["execution"]
                if exec_ev.get("changed_paths") and not exec_ev.get("ownership_violations"):
                    acceptance.verify(path, state, in_worktree=True)
            except Exception:
                pass
    if control is None:
        # A reusable supervisor publishes only after it durably marks the
        # worker idle (see reusable_worker), so no wait can wake in the gap
        # where an immediate followup would still fail.
        _write_turn_event(state)
    return outcome_code(state)


def _reusable_settling(st):
    # True while a reusable supervisor still owes the durable idle marker for
    # a finished turn; the worker cannot accept followups in this gap.
    return bool(st.get("reusable") and st.get("status") in {"completed", "failed"}
                and st.get("phase") == st["status"] and st.get("supervisor_pid")
                and st.get("supervisor_identity")
                and identity(st["supervisor_pid"]) == st["supervisor_identity"])


def is_settled_worker(st, p, *, queue_depth=None):
    """Return whether wait can report a worker's turn outcome."""
    if _reusable_settling(st):
        return False
    status = st.get("status")
    if status == "idle":
        return queue_depth == 0 if queue_depth is not None else not any((p / "requests").glob("*.json"))
    return status not in ACTIVE


def is_active_record(state):
    # Idle sessions remain active in the worker registry even after a turn settles.
    return state["status"] in ACTIVE or state.get("settled") is False


def worker_display_status(state):
    """Name transitional states for text output without changing the saved status."""
    status = state.get("status") or "unknown"
    if state.get("settled") is False:
        if status in {"completed", "failed"}:
            return "settling"
        if status == "idle":
            return "queued"
    return status


def step_counts(state):
    """Return lifetime model steps and current-turn event steps in that order."""
    return state.get("steps", 0), state.get("event_steps", 0)


def outcome_code(state):
    if state["status"] == "idle":
        state = dict(state, status=state.get("last_turn_status", "failed"))
    if state["status"] == "completed":
        return 3 if state.get("needs_parent") else 0
    if state["status"] == "cancelled":
        return 130
    code = state.get("exit_code")
    return min(code, 255) if isinstance(code, int) and code > 0 else 1


def _wait_result(event, worker, code, inbox_events=(), **extra):
    payload = dict(event=event, worker=worker, code=code, inbox_events=list(inbox_events))
    payload.update(extra)
    print(json.dumps(payload, indent=2))
    return code


def _wait_inbox(events, as_json):
    # Same text as `claive inbox`; an event that needs the parent takes precedence over a plain exit 0.
    code = 3 if any(event.get("needs_parent") for event in events) else 0
    if as_json:
        return _wait_result("inbox", None, code, events)
    from claivelib import inbox as inbox_mod
    print(strip_controls(inbox_mod.format_text(events)))
    return code


def _worktree_git(cwd, *args):
    return subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=120)


def _read_carried_baseline(target, job_dir=None):
    candidate_dirs = []
    if job_dir is not None:
        candidate_dirs.append(Path(job_dir))
    target_path = Path(target)
    if target_path.name == "worktree":
        candidate_dirs.append(target_path.parent)
    for directory in candidate_dirs:
        baseline_file = directory / "carried-baseline.json"
        if baseline_file.is_file():
            try:
                loaded = json.loads(baseline_file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and isinstance(loaded.get("dirty_files"), dict):
                    return loaded
            except (OSError, ValueError):
                return None
    return None


def _normalized_entry(entry):
    if not isinstance(entry, list) or not entry:
        return None
    if entry[0] == "file" and len(entry) >= 3:
        return ("file", entry[1], bool(entry[2] & 0o100))
    return tuple(entry[:2])


def _read_linked_deps(target, job_dir=None):
    candidate_dirs = []
    if job_dir is not None:
        candidate_dirs.append(Path(job_dir))
    target_path = Path(target)
    if target_path.name == "worktree":
        candidate_dirs.append(target_path.parent)
    for directory in candidate_dirs:
        deps_file = directory / "linked-deps.json"
        if deps_file.is_file():
            try:
                loaded = json.loads(deps_file.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and isinstance(loaded.get("linked"), list):
                    return {str(item).strip("/") for item in loaded["linked"] if isinstance(item, str) and item.strip("/")}
            except (OSError, ValueError):
                return set()
    return set()


def _is_linked_dep_relpath(rel_path, linked_deps):
    if not linked_deps or not rel_path:
        return False
    clean_rel = rel_path.strip('"').strip("/")
    return any(clean_rel == dep or clean_rel.startswith(dep + "/") for dep in linked_deps)


def _is_byproduct_relpath(rel_path):
    from claivelib.orchestration import BYPRODUCT_DIRS
    clean_rel = rel_path.strip('"').rstrip("/")
    parts = clean_rel.split("/")
    return bool(set(parts) & BYPRODUCT_DIRS) or acceptance._is_verifier_byproduct(clean_rel)


def _git_status_z(target, *extra_args):
    res = subprocess.run(
        ["git", "-C", str(target), "status", "--porcelain=v1", "-z", *extra_args],
        capture_output=True, timeout=120,
    )
    if res.returncode:
        return None
    items = []
    entries = iter(res.stdout.split(b"\0"))
    for raw in entries:
        if not raw:
            continue
        code = os.fsdecode(raw[:2])
        rel = os.fsdecode(raw[3:])
        extra = os.fsdecode(next(entries, b"")) if ("R" in code or "C" in code) else None
        items.append((code, rel, extra))
    return items


def _worktree_changes(target, base_commit, branch=None, job_dir=None):
    """Return why a writer worktree must be kept, or None when it holds nothing new.

    Untracked and ignored files count, except tool caches; carried dirty baselines are
    subtracted so untouched `--carry-dirty` worktrees clean up cleanly.
    """
    baseline = _read_carried_baseline(target, job_dir)
    linked_deps = _read_linked_deps(target, job_dir)
    if baseline is None:
        items = _git_status_z(target, "--untracked-files=all", "--ignored")
        if items is None:
            return "git status failed"
        for code, rel, _extra in items:
            if code in {"!!", "??"} and _is_linked_dep_relpath(rel, linked_deps):
                continue
            if code == "!!" and _is_byproduct_relpath(rel):
                continue
            return "has changes"
        for ref in ("HEAD", f"refs/heads/{branch}") if branch else ("HEAD",):
            ahead = _worktree_git(target, "rev-list", "--count", f"{base_commit}..{ref}")
            if ahead.returncode or ahead.stdout.strip() != "0":
                return "has new commits"
        return None

    for ref in ("HEAD", f"refs/heads/{branch}") if branch else ("HEAD",):
        ahead = _worktree_git(target, "rev-list", "--count", f"{base_commit}..{ref}")
        if ahead.returncode or ahead.stdout.strip() != "0":
            return "has new commits"
    items = _git_status_z(target, "--untracked-files=all", "--ignored")
    if items is None:
        return "git status failed"
    dirty_files = baseline["dirty_files"]
    status_paths = set()
    for code, rel, extra in items:
        if code in {"!!", "??"} and _is_linked_dep_relpath(rel, linked_deps):
            continue
        if code == "!!" and _is_byproduct_relpath(rel):
            continue
        if rel:
            status_paths.add(rel)
        if extra:
            status_paths.add(extra)
    target_root = Path(target)
    for rel in sorted(set(dirty_files) | status_paths):
        if _is_byproduct_relpath(rel) or _is_linked_dep_relpath(rel, linked_deps):
            continue
        if _normalized_entry(entry_for_path(target_root / rel)) != _normalized_entry(dirty_files.get(rel)):
            return "has changes"
    return None


def remove_worktree(isolation, force=True):
    """Remove a claive-created worktree (and its branch); return an error string when git refuses."""
    target, source, branch = isolation["existing_path"], isolation["source"], isolation.get("branch")
    removed = _worktree_git(source, "worktree", "remove", *(["--force"] if force else []), target)
    if removed.returncode:
        return (removed.stderr or removed.stdout).strip() or "git worktree remove failed"
    if branch:
        _worktree_git(source, "branch", "-D", branch)
    return None


def active_worktree_user(target, exclude=None):
    """Find another live worker or batch whose workspace lies in this worktree."""
    from claivelib import worktrees
    batch = worktrees.active_batch_user(target)
    if batch:
        return f"batch {batch}"
    target = Path(target).resolve()
    for state in jobs():
        if state.get("status") not in ACTIVE or state.get("id") == exclude:
            continue
        try:
            isolation = launch_config(state).get("isolation") or {}
        except (KeyError, TypeError, ValueError):
            isolation = {}
        for workspace in (state.get("workspace"), state.get("actual_workspace"), isolation.get("existing_path")):
            if isinstance(workspace, str) and workspace and Path(workspace).resolve().is_relative_to(target):
                return state["id"]
    return None


def worktree_rows(job_id=None):
    from claivelib import worktrees
    now = time.time()
    rows = []
    for item in worktrees.current():
        job = item.get("job", "")
        if not isinstance(job, str) or not re.fullmatch(r"[0-9a-f]{12}", job):
            continue
        if job_id is not None and job != job_id:
            continue
        try:
            state = load(root() / job)
            status = state["status"]
        except FileNotFoundError:
            status = "missing"
        except (OSError, ValueError, KeyError):
            status = "unknown"
        try:
            reason = _worktree_changes(item["path"], item.get("base_commit", ""), item.get("branch"))
        except (OSError, ValueError, subprocess.SubprocessError):
            reason = "git status failed"
        rows.append(dict(item, status=status, age=max(0, now - item.get("at", now)),
                         size=worktrees.size(item["path"]), changed=reason is not None, change_reason=reason))
    return rows


def safe_contained_path(root, rel):
    """Return a path that does not traverse symlinked parent directories."""
    from claivelib import integration
    return integration.safe_path(Path(root), rel)


def _apply_worktree_changes(source, target, transfer):
    from claivelib import integration
    with contextlib.ExitStack() as staged:
        replacements = {}
        for rel in transfer.applied:
            src = integration.safe_path(target, rel)
            dst = integration.safe_path(source, rel)
            dst.parent.mkdir(parents=True, exist_ok=True)
            folder = staged.enter_context(tempfile.TemporaryDirectory(prefix=".claive-apply-", dir=dst.parent))
            entry = Path(folder) / "entry"
            shutil.copy2(src, entry, follow_symlinks=False)
            expected = transfer.changes[rel]
            if expected[0] == "file" and not entry.is_symlink():
                entry.chmod(expected[2])
            if entry_for_path(entry) != expected:
                raise ValueError(f"worktree path changed before application: {rel}")
            replacements[rel] = entry
        for rel, expected in transfer.parent_entries.items():
            path = integration.safe_path(source, rel)
            if entry_for_path(path) != expected or (expected is None and os.path.lexists(path)):
                raise ValueError(f"parent path changed before application: {rel}")
        for rel, entry in replacements.items():
            os.replace(entry, integration.safe_path(source, rel))
    for rel in transfer.deleted:
        dst = integration.safe_path(source, rel)
        dst.unlink(missing_ok=True)
        parent = dst.parent
        while parent != source:
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent


def _close_applied_worktree(job_dir, state, isolation):
    from claivelib import worktrees
    if state.get("reusable") and state["status"] in ACTIVE:
        save(job_dir / "close.request", {"requested_at": time.time()})
        return True
    if state["status"] not in ACTIVE:
        error = remove_worktree(isolation, force=True)
        if error is not None:
            print(f"claive apply could not close the worktree: {error}", file=sys.stderr)
            return False
        worktrees.record_isolation("removed", job_dir.name, isolation, reason="closed after apply")
        stored = json.loads((job_dir / "state.json").read_text(encoding="utf-8"))
        stored.pop("retained_worktree", None)
        save(job_dir / "state.json", stored)
        return True
    return False


def worktree_apply_command(job_id, dry_run=False, force=False, json_output=False, close_after=False):
    """Apply a settled worker's managed worktree edits back into its source repository."""
    check_nested("claive apply requires parent approval (CLAIVE_WORKER_ID is set). "
                 "Report the worker ID to the parent for review and application.")
    from claivelib import integration, turns, worktrees
    job_dir = job_path(job_id)
    # Idle expiry takes these locks in this order. Request admission stays
    # closed until the transfer is complete or the close request is written.
    with turns.request_lock(job_dir), worktrees.lifecycle_lock(), contextlib.ExitStack() as locks:
        state = load(job_dir)
        evidence_dir = acceptance.directory(job_dir, state)
        if evidence_dir.is_dir():
            locks.enter_context(acceptance.parent_lock(job_dir, state))
            state = load(job_dir)
        isolation = launch_config(state).get("isolation") or {}
        if isolation.get("owner") != "claive":
            raise ValueError("worker does not own a claive-managed worktree"
                             + worktree_owner_hint(isolation))
        target_str = state.get("retained_worktree") or isolation.get("existing_path")
        source_str = isolation.get("source") or state.get("workspace")
        if not target_str or not Path(target_str).is_dir():
            raise ValueError(f"worker worktree does not exist: {target_str}")
        if not source_str or not Path(source_str).is_dir():
            raise ValueError(f"source workspace does not exist: {source_str}")
        target, source = Path(target_str).resolve(), Path(source_str).resolve()
        evidence = state["evidence"]
        gate_blockers = []
        transfer = integration.Plan()
        if state["status"] in {"starting", "running", "cancelling"} or acceptance.directory(job_dir, state) != evidence_dir:
            gate_blockers.append("worktree apply requires a settled worker")
        elif state["queue_depth"] or (job_dir / "close.request").exists():
            gate_blockers.append("worktree apply requires a worker with no queued follow-up or close request")
        elif not is_settled_worker(state, job_dir):
            gate_blockers.append("reusable worker has not become ready after the completed turn")
        elif user := active_worktree_user(target, exclude=state["id"]):
            gate_blockers.append(f"worktree is in use by worker {user}")
        else:
            target_snapshot = source_snapshot = None
            try:
                if not force:
                    target_snapshot = acceptance.snapshot(target)
                    gate_blockers.extend(acceptance.application_blockers(
                        job_dir, state, evidence, target_snapshot, target,
                    ))
                    required, records, _ = acceptance.required_verification(state, evidence)
                    manifest = (state.get("acceptance_contract") or {}).get("checks", [])
                    check_names = [check["name"] for check in manifest
                                   if check["name"] in required and not check.get("builtin")]
                    if check_names and not gate_blockers:
                        source_snapshot = acceptance.snapshot(source)
                owned = acceptance.effective_ownership(state, evidence) if not force else None
                transfer = integration.plan(
                    job_dir, source, target, isolation.get("base_commit"), owned,
                    source_snapshot=source_snapshot, target_snapshot=target_snapshot,
                )
                if not force and not gate_blockers and any(
                        check.get("builtin") == "changes" and check["name"] in required for check in manifest):
                    execution_paths = evidence["execution"].get("changed_paths") or []
                    if not any(rel in transfer.changes for rel in execution_paths):
                        gate_blockers.append("no eligible changes from the verified turn remain to apply")
                if source_snapshot is not None:
                    gate_blockers.extend(integration.candidate_blockers(
                        source, target, transfer, source_snapshot, target_snapshot,
                        [records[name] for name in check_names],
                    ))
                    if not dry_run and not gate_blockers and (
                            acceptance.snapshot(source) != source_snapshot or acceptance.snapshot(target) != target_snapshot):
                        gate_blockers.append("workspace inputs changed while planning delivery; retry the preview")
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                gate_blockers.append(str(error))

        conflict = bool(transfer.conflicts and not force)
        blocked = conflict or bool(gate_blockers)
        closed_worker = False
        if not dry_run and not blocked:
            _apply_worktree_changes(source, target, transfer)
            acceptance.atomic(acceptance.directory(job_dir, state) / "delivery.json", {
                "turn": state.get("turn", 1), "source": str(source), "forced": force,
                "applied": transfer.applied, "deleted": transfer.deleted, "applied_at": time.time(),
            })
            if not force and evidence["acceptance"]["status"] == "pending":
                acceptance.record_decision(job_dir, state, reason="applied via claive apply")
            if close_after:
                closed_worker = _close_applied_worktree(
                    job_dir, state, {**isolation, "existing_path": str(target), "source": str(source)},
                )

        payload = {
            "id": state["id"],
            "source": str(source),
            "worktree": str(target),
            "applied": transfer.applied,
            "deleted": transfer.deleted,
            "conflicts": transfer.conflicts,
            "gate_blockers": gate_blockers,
            "dry_run": dry_run,
            "forced": bool(force),
            "closed": closed_worker,
            "status": "conflict" if conflict else "dry_run" if dry_run else "blocked" if blocked else "applied",
        }
        if json_output:
            print(json.dumps(payload, indent=2))
        if not json_output or (not dry_run and gate_blockers):
            if gate_blockers:
                print("claive worktree apply blocked by " + "\n".join(gate_blockers), file=sys.stderr)
            if conflict and not json_output:
                print(
                    f"claive worktree apply refused due to {len(transfer.conflicts)} conflict(s) in {source}: "
                    + ", ".join(transfer.conflicts[:10])
                    + " (re-run with --force to overwrite)",
                    file=sys.stderr,
                )
            elif not blocked and not json_output:
                if dry_run:
                    print(f"Dry run for {state['id']}: would apply {len(transfer.applied)} file(s), "
                          f"delete {len(transfer.deleted)} file(s) in {source}")
                else:
                    print(f"Applied {len(transfer.applied)} file(s), deleted {len(transfer.deleted)} file(s) from {target} into {source}"
                          + (f" (overwrote {len(transfer.conflicts)} conflict(s) with --force)" if transfer.conflicts else ""))
        return 1 if conflict or (blocked and not dry_run) else 0


def worktree_owner_hint(isolation):
    from claivelib import worktrees
    if isolation.get("existing_path"):
        target = Path(isolation["existing_path"]).resolve()
        for item in worktrees.current():
            job = item.get("job")
            if isinstance(job, str) and re.fullmatch(r"[0-9a-f]{12}", job) and Path(item["path"]).resolve() == target:
                return f"; use the creator worker ID {job}"
    return ""


def worktree_command(action, older_than=None, dry_run=False, discard_changed=False, json_output=False,
                     job_id=None, force=False):
    from claivelib import worktrees
    if action == "apply":
        return worktree_apply_command(job_id, dry_run=dry_run, force=force, json_output=json_output)
    job_dir = job_path(job_id) if action == "clean" and job_id is not None else None
    rows = worktree_rows(job_dir.name if job_dir else None)
    if job_dir and not rows:
        isolation = launch_config(load(job_dir)).get("isolation") or {}
        raise ValueError(f"worker {job_dir.name} has no managed worktree to clean"
                         + worktree_owner_hint(isolation))
    if older_than is None:
        older_than = "0s" if job_dir else "24h"
    with worktrees.lifecycle_lock() if action == "clean" else contextlib.nullcontext():
        return _worktree_command(action, older_than, dry_run, discard_changed, json_output, rows)


def _worktree_command(action, older_than, dry_run, discard_changed, json_output, rows):
    from claivelib import wakes, worktrees
    age_limit = wakes.parse_duration(older_than, allow_zero=True)
    if age_limit is None:
        raise ValueError("--older-than must be a unit-suffixed duration such as 24h or 0s")
    if action == "list":
        if json_output:
            print(json.dumps(rows, indent=2))
        else:
            for row in rows:
                print(f"{row['job']} {row['status']} {short_age(row['age'])} {row['size']} bytes "
                      f"branch {clean(row.get('branch') or 'detached')} changed {'yes' if row['changed'] else 'no'} "
                      f"source {clean(row.get('source', ''))} path {clean(row['path'])}")
        return 0
    results = []
    freed = 0
    registry = root().resolve()
    for row in rows:
        job, target = row["job"], Path(row["path"])
        if age_limit and row["age"] <= age_limit:
            continue
        resolved = target.resolve()
        expected = (registry / job / "worktree").resolve()
        branch = row.get("branch")
        if (not resolved.is_relative_to(registry) or resolved != expected
                or branch not in (None, f"claive/{job}") or target.is_symlink()):
            results.append(dict(job=job, action="kept", reason="outside managed layout"))
            continue
        if row["status"] in ACTIVE or row["status"] == "unknown":
            results.append(dict(job=job, action="kept", reason="active"))
            continue
        if row["status"] == "missing":
            results.append(dict(job=job, action="kept", reason="missing job state"))
            continue
        if row["changed"] and not discard_changed:
            results.append(dict(job=job, action="kept", reason="changes (use --discard-changed)"))
            continue
        try:
            latest_state = load(root() / job)
            latest_status = latest_state["status"]
        except FileNotFoundError:
            latest_state = None
            latest_status = "missing"
        except (OSError, ValueError, KeyError):
            latest_state = None
            latest_status = "unknown"
        if latest_status in ACTIVE or latest_status == "unknown":
            results.append(dict(job=job, action="kept", reason="active"))
            continue
        if latest_status == "missing":
            results.append(dict(job=job, action="kept", reason="missing job state"))
            continue
        user = active_worktree_user(target, exclude=job)
        if user:
            results.append(dict(job=job, action="kept", reason=f"in use by worker {user}"))
            continue
        if latest_state and acceptance.pending_worktree(latest_state):
            results.append(dict(job=job, action="kept", reason="pending acceptance"))
            continue
        if dry_run:
            results.append(dict(job=job, action="would clean", bytes=row["size"]))
            continue
        with contextlib.ExitStack() as locks:
            if latest_state and acceptance.directory(root() / job, latest_state).is_dir():
                locks.enter_context(acceptance.parent_lock(root() / job, latest_state))
                latest_state = load(root() / job)
                if latest_state["status"] in ACTIVE or acceptance.pending_worktree(latest_state):
                    results.append(dict(job=job, action="kept", reason="active or pending acceptance"))
                    continue
            if (target.is_symlink() or not target.resolve().is_relative_to(registry)
                    or target.resolve() != (registry / job / "worktree").resolve()
                    or not any(item.get("path") == row["path"] and item.get("at") == row.get("at")
                               and item.get("job") == job for item in worktrees.current())):
                results.append(dict(job=job, action="kept", reason="outside managed layout"))
                continue
            if not discard_changed:
                try:
                    reason = _worktree_changes(str(target), row.get("base_commit", ""), branch)
                except (OSError, ValueError, subprocess.SubprocessError):
                    reason = "git status failed"
                if reason:
                    results.append(dict(job=job, action="kept", reason="changes (use --discard-changed)"))
                    continue
            source = row.get("source")
            if not isinstance(source, str) or not source:
                results.append(dict(job=job, action="kept", reason="missing source"))
                continue
            if not Path(source).is_dir():
                shutil.rmtree(target)
                error = None
            else:
                error = remove_worktree(dict(existing_path=str(target), source=source, branch=branch),
                                        force=discard_changed)
            if error:
                results.append(dict(job=job, action="kept", reason=error))
                continue
            worktrees.record("cleaned", job=job, path=row["path"], branch=branch,
                             source=source, base_commit=row.get("base_commit"))
            state_path = root() / job / "state.json"
            if latest_state and latest_state.get("retained_worktree") == str(target):
                stored = json.loads(state_path.read_text())
                if stored.get("retained_worktree") == str(target):
                    stored.pop("retained_worktree")
                    save(state_path, stored)
            freed += row["size"]
            results.append(dict(job=job, action="cleaned", bytes=row["size"]))
    if json_output:
        print(json.dumps(dict(worktrees=results, total=len(results), freed_bytes=freed), indent=2))
    else:
        for result in results:
            reason = f": {result['reason']}" if result.get("reason") else ""
            print(f"{result['action']} {result['job']}{reason}")
        print(f"Total: {len(results)}; freed {freed} bytes")
    return 0


def release_worktree(state, *, keep=False):
    isolation = launch_config(state).get("isolation") or {}
    if isolation.get("owner") != "claive":
        return
    from claivelib import worktrees
    with worktrees.lifecycle_lock():
        return _release_worktree(state, keep=keep)


def _release_worktree(state, *, keep=False):
    """Remove the worktree claive created for this worker (see MuseEngine.prepare_isolation).

    Runs before the worker's terminal state is saved, so `claive wait` sees `retained_worktree`.
    Worktrees are kept when they have changes or new commits, or git refuses to remove them.
    """
    isolation = launch_config(state).get("isolation") or {}
    if (isolation.get("owner") != "claive" or state.get("retained_worktree")
            or not Path(isolation.get("existing_path") or "").is_dir()):
        return
    target, source, branch = isolation["existing_path"], isolation["source"], isolation.get("branch")
    from claivelib import worktrees
    contract = state.get("acceptance_contract", {})
    user = active_worktree_user(target, exclude=state["id"])
    reason = ("is retained for interactive resume" if keep
              else f"is in use by worker {user}" if user
              else "is retained for parent verification/acceptance" if contract.get("checks") or contract.get("owned_paths") is not None
              else _worktree_changes(target, isolation["base_commit"], branch))
    if reason is None:
        error = remove_worktree(isolation, force=bool(isolation.get("carried_dirty")))
        if error is None:
            worktrees.record_isolation("removed", state["id"], isolation)
            return
        reason = f"could not be removed ({error})"
    state["retained_worktree"] = target
    worktrees.record_isolation("kept", state["id"], isolation, reason=reason)
    label = f"worktree {target}" + (f" (branch {branch})" if branch else "")
    try:
        print(f"Worker {state['id']}: {label} {reason} and is kept; remove it with: "
              f"git -C {shlex.quote(source)} worktree remove {shlex.quote(target)}", flush=True)
    except OSError:
        pass  # the terminal may be gone (SIGHUP); retained_worktree records it anyway


def run_supervisor(job_id, reusable, resume_idle=False):
    procname.set_supervisor_process_name(job_id)
    procgroup.enable_subreaper()
    try:
        record = json.loads((job_path(job_id) / "state.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        record = {}
    if isinstance(record, dict) and record.get("config_overrides"):
        config.set_overrides(record["config_overrides"])
    try:
        return reusable_worker(job_id, resume_idle=resume_idle) if reusable else supervise(job_id)
    finally:
        # Normal exits released the worktree already; this covers a supervisor that raised.
        # A failure here must not replace the supervisor's own result or exception.
        try:
            path = job_path(job_id)
            state = load(path, check_alive=False)
            before = state.get("retained_worktree")
            if state.get("supervisor_pid") == os.getpid():
                release_worktree(state)
            if state.get("retained_worktree") != before:
                save(path / "state.json", state)
        except Exception as error:
            print(f"Worker {job_id}: worktree cleanup failed: {error}", file=sys.stderr, flush=True)


def _remove_withdrawn_ask_marker(path, request):
    message_id = request.get("message_id") if isinstance(request, dict) else None
    if not isinstance(message_id, str) or not re.fullmatch(r"[0-9a-f]{32}", message_id):
        return
    stop_file = path / "messages" / "asks" / f"{message_id}.withdrawn"
    if request.get("stop_file") == str(stop_file):
        stop_file.unlink(missing_ok=True)


def reusable_worker(job_id, resume_idle=False):
    """Keep one supervisor and durable worker session available between turns."""
    from claivelib import budget
    path = job_path(job_id)
    control = {"stopping": False}
    if resume_idle:
        def stop_idle(_signum, _frame):
            control["stopping"] = True
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            signal.signal(sig, stop_idle)
    while True:
        # supervise defers its turn event while a control dict is passed, so
        # the durable idle marker below lands before any waiter can wake.
        turn_ran = not resume_idle
        if turn_ran:
            supervise(job_id, control)
        state = load(path, check_alive=False)
        if control["stopping"] or state["status"] == "cancelled":
            if turn_ran:
                _write_turn_event(state)
            return 130
        if turn_ran:
            state["last_turn_status"] = state["status"]
            state["last_turn_ended_at"] = state.pop("ended_at")
        resume_idle = False
        state.update(status="idle", phase=f"turn {state['turn']} {state['last_turn_status']}; ready for follow-up")
        state.update(supervisor_pid=os.getpid(), supervisor_identity=identity(os.getpid()))
        save(path / "state.json", state)
        if turn_ran:
            _write_turn_event(state)
        identifier = worker_session_id(state)
        session_label = f"in session {identifier}" if identifier else "without a retained session"
        print(f"Worker {job_id}: turn {state['turn']} {state['last_turn_status']}; idle {session_label}", flush=True)
        report(state)
        idle_started = time.monotonic()
        while not control["stopping"]:
            from claivelib import wakes
            wake_result = wakes.deliver_due(path)
            for error in wake_result["errors"]:
                print(f"Worker {job_id}: scheduled wake deferred: {clean(error)}", file=sys.stderr, flush=True)
            pending = sorted((path / "requests").glob("*.json"))
            if pending:
                from claivelib import turns
                request = None
                try:
                    request = json.loads(pending[0].read_text())
                    turns.validate(request)
                except ValueError as error:
                    state.update(last_turn_status="failed", error=str(error), failure_kind="rejected",
                                 phase="invalid queued follow-up; ready for another assignment")
                    save(path / "state.json", state)
                    request_id = request.get("request_id") if isinstance(request, dict) else None
                    turns.complete(path, state, request_id, str(error))
                    pending[0].unlink()
                    _write_turn_event(state)
                    print(f"Worker {job_id}: follow-up rejected: {clean(error)}", flush=True)
                    continue
                if request.get("request_id") and (path / "responses" / f"{request['request_id']}.json").exists():
                    pending[0].unlink()
                    _remove_withdrawn_ask_marker(path, request)
                    print(f"Worker {job_id}: already completed request {request['request_id']} ignored", flush=True)
                    continue
                if request.get("stop_file") and Path(request["stop_file"]).exists():
                    turns.complete(path, state, request.get("request_id"), "conversation stopped before delivery")
                    pending[0].unlink()
                    _remove_withdrawn_ask_marker(path, request)
                    continue
                if request.get("requires_no_parent") and state.get("needs_parent"):
                    turns.complete(path, state, request.get("request_id"), "worker is waiting for a parent decision", 3)
                    pending[0].unlink()
                    continue
                if request.get("expires_at") is not None and time.time() >= request["expires_at"]:
                    turns.complete(path, state, request.get("request_id"), "queued follow-up expired before delivery", 124)
                    pending[0].unlink()
                    continue
                if not Path(request["prompt_file"]).is_file():
                    state["phase"] = "follow-up prompt missing; ready for another assignment"
                    state.update(last_turn_status="failed", error="queued follow-up prompt disappeared",
                                 failure_kind="rejected")
                    save(path / "state.json", state)
                    turns.complete(path, state, request.get("request_id"), "queued follow-up prompt disappeared")
                    pending[0].unlink()
                    _write_turn_event(state)
                    print(f"Worker {job_id}: rejected missing prompt {clean(request['prompt_file'])}", flush=True)
                    continue
                policy = load_policy(path, state)
                effort = request.get("reasoning_effort") or policy["reasoning_effort"]
                engine = get_engine(state.get("engine", DEFAULT_ENGINE))
                if "queued_model" in request and request["queued_model"] != state.get("model"):
                    effort = engine.fallback_effort_for(state.get("model"), effort)
                steps = request.get("max_model_steps") or policy["max_model_steps"]
                isolation = dict((launch_config(state).get("isolation") or {}))
                if isolation.get("mode") == "create":
                    actual = state.get("actual_workspace", "")
                    if not actual or not Path(actual).is_dir():
                        state.update(phase="cannot identify isolated worktree; follow-up rejected",
                                     last_turn_status="failed", error="actual worktree is unknown",
                                     failure_kind="rejected")
                        save(path / "state.json", state)
                        turns.complete(path, state, request.get("request_id"), "actual worktree is unknown")
                        pending[0].unlink()
                        _write_turn_event(state)
                        print(f"Worker {job_id}: follow-up rejected; actual worktree is unknown", flush=True)
                        continue
                    isolation = {"mode": "existing", "base": None, "existing_path": actual}
                    state["actual_workspace"] = actual
                engine = get_engine(state.get("engine", DEFAULT_ENGINE))
                new_turn = state["turn"] + 1
                incident = previous_turn_incident(state)
                effective = request["prompt_file"]
                source = None
                from claivelib import messaging
                with messaging.lock(path):
                    if request.get("stop_file") and Path(request["stop_file"]).exists():
                        turns.complete(path, state, request.get("request_id"), "conversation stopped before delivery")
                        pending[0].unlink()
                        _remove_withdrawn_ask_marker(path, request)
                        continue
                    if request.get("expires_at") is not None and time.time() >= request["expires_at"]:
                        turns.complete(path, state, request.get("request_id"), "queued follow-up expired before delivery", 124)
                        pending[0].unlink()
                        continue
                    notes = messaging.pending_messages(path)
                    pending_handoff = state.get("pending_handoff")
                    has_handoff = bool(pending_handoff or state.get("pending_budget_context"))
                    if state.get("report_contract"):
                        source = request["prompt_file"]
                    if state.get("report_contract") or notes or incident or has_handoff:
                        effective = str(path / f"prompt-{new_turn:04}.md")
                        prompt = Path(request["prompt_file"]).read_text()
                        block = messaging.format_block(notes, already_in_prompt=(request.get("message_id"),))
                        content = f"{block}\n\n{prompt}" if block else prompt
                        if incident:
                            content = f"{incident}\n\n{content}"
                        if state.get("report_contract"):
                            content += "\n\n" + REPORT_CONTRACT
                        Path(effective).write_text(content)
                    try:
                        if has_handoff:
                            effective = budget.resume(path, state, content, new_turn)
                        next_turn = turn_request(state, prompt_file=effective,
                                                 reasoning_effort=effort, max_model_steps=steps,
                                                 isolation=isolation)
                        validate_turn(state.get("engine", DEFAULT_ENGINE), next_turn)
                        command = build_command(engine, next_turn)
                    except ValueError as error:
                        state.update(last_turn_status="completed" if has_handoff else "failed", error=str(error),
                                     phase="follow-up rejected; ready for another assignment",
                                     failure_kind="rejected")
                        if has_handoff:
                            state["needs_parent"] = dict(kind="budget_recovery", question=(
                                f"Cannot resume budget context: {error}. Restore the named inputs, "
                                "then answer again, or start a new worker with a fresh assignment."))
                        save(path / "state.json", state)
                        turns.complete(path, state, request.get("request_id"), str(error))
                        pending[0].unlink()
                        print(f"Worker {job_id}: follow-up rejected: {clean(error)}", flush=True)
                        _write_turn_event(state)
                        continue
                    state["previous_turn_task_failures"] = state.get("turn_task_failures", 0)
                    if incident:
                        state["incident_noted_turn"] = state["turn"]
                    state.update(prompt_file=effective, reasoning_effort=effort,
                                 max_model_steps=steps, command=command,
                                 label=request.get("label") or state["label"], turn=new_turn,
                                 status="running", phase="starting related follow-up", event_steps=0)
                    # Legacy queued requests have no ID; never carry a preceding ID
                    # into their outcome or overwrite an earlier delivery receipt.
                    state.pop("request_id", None)
                    if request.get("request_id"):
                        state["request_id"] = request["request_id"]
                    if source:
                        state["source_prompt_file"] = source
                    if has_handoff:
                        state.pop("pending_handoff", None)
                        state.pop("pending_budget_context", None)
                    save(path / "state.json", state)
                    messaging.mark_delivered(path, notes, new_turn)
                    pending[0].unlink()
                break
            if (path / "close.request").exists():
                state.pop("needs_parent", None)
                state.pop("pending_handoff", None)
                state.pop("pending_budget_context", None)
                state.update(status=state["last_turn_status"], phase="session closed", ended_at=time.time())
                try:
                    keep_worktree = json.loads((path / "close.request").read_text()).get("keep_worktree", False)
                except (OSError, ValueError, AttributeError):
                    keep_worktree = False
                release_worktree(state, keep=keep_worktree)
                save(path / "state.json", state)
                identifier = worker_session_id(state)
                retained = f"; durable session {identifier} retained" if identifier else ""
                print(f"Worker {job_id} closed{retained}", flush=True)
                return outcome_code(state)
            from claivelib import idle_sessions
            idle_age = time.monotonic() - idle_started
            ttl = state.get("idle_ttl", config.launch_setting("idle_ttl", 7200))
            if ttl and idle_age >= ttl and idle_sessions.expire(path, idle_age):
                print(f"Worker {job_id}: idle TTL closed; durable session retained", flush=True)
                return outcome_code(load(path, check_alive=False))
            time.sleep(0.5)
        if control["stopping"]:
            state.update(status="cancelled", phase="cancelled", ended_at=time.time())
            release_worktree(state)
            save(path / "state.json", state)
            return 130


def resume_codex_worker(state, print_command):
    if state.get("engine", DEFAULT_ENGINE) != "codex":
        raise ValueError("interactive resume is available for Codex workers")
    job_id = state["id"]
    status = state["status"]
    if status in ACTIVE:
        if state.get("reusable"):
            next_step = f"run 'claive close {job_id} --keep-worktree' and retry after closure"
        else:
            next_step = f"run 'claive wait {job_id}' and retry after the turn settles"
        raise ValueError(f"worker {job_id} is {status}; {next_step}")
    if (status == "interrupted" and state.get("worker_pid") and state.get("worker_identity")
            and identity(state["worker_pid"]) == state["worker_identity"]):
        raise ValueError(f"worker {job_id} still has a live process; stop it with 'claive cancel {job_id}' first")

    workspace = state.get("actual_workspace") or state.get("retained_worktree") or state.get("workspace")
    if not workspace or not Path(workspace).is_absolute() or not Path(workspace).is_dir():
        raise ValueError(f"worker checkout is unavailable: {workspace or 'no recorded path'}")
    command = get_engine("codex").interactive_resume_command(state, workspace)
    if print_command:
        print(shlex.join(command))
        return 0
    os.execvp(command[0], command)


def create_fork(args):
    """Create a reusable worker from a native copy of an idle reusable worker's session."""
    source_path = job_path(args.id)
    source = json.loads((source_path / "state.json").read_text())
    source_id = source_path.name
    status = source.get("status")
    if status in {"starting", "running", "cancelling"}:
        raise ValueError(f"worker {source_id} is running; fork works only on an idle worker")
    if status != "idle":
        raise ValueError(f"worker {source_id} is {status or 'unknown'}; fork works only on an idle worker")
    if not source.get("reusable"):
        raise ValueError(f"worker {source_id} is not a reusable worker; fork works only on an idle worker")
    if list((source_path / "requests").glob("*.json")) or (source_path / "close.request").exists():
        raise ValueError(f"worker {source_id} has queued work; fork works only on an idle worker")

    engine_name = source.get("engine", DEFAULT_ENGINE)
    try:
        engine = get_engine(engine_name)
    except ValueError as error:
        raise ValueError(f"engine {engine_name} cannot fork a session; start a new worker") from error
    if not getattr(engine, "supports_fork", False):
        raise ValueError(f"engine {engine_name} cannot fork a session; start a new worker")
    launch = launch_config(source)
    source_session_id = worker_session_id(source)
    if not launch.get("session_logging", True) or not source_session_id:
        raise ValueError(f"worker {source_id} has no retained session to fork")
    try:
        policy = load_policy(source_path, source)
    except (OSError, ValueError):
        policy = {}

    workspace = source.get("actual_workspace") or source["workspace"]
    fork_worktree = getattr(args, "worktree", False)
    prompt_text = args.prompt if args.prompt is not None else None
    prompt_file = None if prompt_text is not None else args.prompt_file
    inherited = argparse.Namespace(
        action="open", workspace=workspace, prompt_file=prompt_file, prompt_text=prompt_text,
        label=args.label or f"{source.get('label') or source_id} fork", engine=engine_name, role=None,
        enable_steering=bool(launch.get("steering")), checks_file=None, owned_path=None,
        report=bool(source.get("report_contract")),
        reasoning_effort=policy.get("reasoning_effort", source.get("reasoning_effort")),
        max_model_steps=policy.get("max_model_steps", source.get("max_model_steps")),
        read_only=bool(launch.get("read_only")), worktree=fork_worktree, carry_dirty=fork_worktree,
        worktree_existing=None,
        worktree_base=None, web=bool(launch.get("web")),
        model=launch.get("model") or source.get("model"), session_id=None,
        output_schema=launch.get("output_schema"), no_session_log=False,
        provider=launch.get("provider"), mission=source.get("mission"),
        turn_timeout=source.get("turn_timeout"), fallback_models=None, no_fallback=False,
        stall_timeout=source.get("stall_timeout"), idle_ttl=source.get("idle_ttl"),
        turn_grace=source.get("turn_grace"), tool_idle_timeout=source.get("tool_idle_timeout"),
        verify_in_worktree=bool((source.get("acceptance_contract") or {}).get("verify_in_worktree")),
        fork_session_id=source_session_id, fork_session_dir=launch.get("session_dir"),
        forked_from=source_id,
        context_file=getattr(args, "context_file", []),
        inherit_budget=engine_name == "claude" and "budget" in launch,
        budget=launch.get("budget"), budget_off_reason=launch.get("budget_off_reason"),
        allow_model=list(launch.get("allowed_models") or []),
    )
    path, state = create_job(inherited)

    latest = json.loads((source_path / "state.json").read_text())
    if (latest.get("status") != "idle" or latest.get("turn") != source.get("turn")
            or list((source_path / "requests").glob("*.json"))
            or (source_path / "close.request").exists()):
        discard_job(path, launch_config(state))
        if latest.get("status") in {"starting", "running", "cancelling"}:
            raise ValueError(f"worker {source_id} is running; fork works only on an idle worker")
        raise ValueError(f"worker {source_id} is no longer idle; fork works only on an idle worker")
    return path, state


def warn_dirty_worktree(workspace, isolation):
    timeout = config.launch_setting("git_timeout", 30)
    result = subprocess.run(["git", "-C", str(workspace), "status", "--porcelain=v1", "-z", "--untracked-files=normal"],
                            capture_output=True, timeout=timeout, check=True)
    entries = iter(result.stdout.split(b"\0"))
    statuses, paths = [], []
    for entry in entries:
        if not entry:
            continue
        status = os.fsdecode(entry[:2])
        statuses.append(status)
        paths.append(os.fsdecode(entry[3:]))
        if "R" in status or "C" in status:
            paths.append(os.fsdecode(next(entries)))
    if not statuses:
        return
    staged = sum(status[0] not in " ?" for status in statuses)
    unstaged = sum(status[1] not in " ?" for status in statuses)
    untracked = sum(status == "??" for status in statuses)
    paths = list(dict.fromkeys(paths))
    base = isolation["base_commit"][:7]
    print(f"warning: the worktree starts from {base} and lacks {len(statuses)} uncommitted paths in {workspace} "
          f"(staged {staged}, unstaged {unstaged}, untracked {untracked}): "
          f"{', '.join(clean(path) for path in paths[:10])}", file=sys.stderr)
    print("To carry uncommitted edits into the isolated worktree without committing, "
          "relaunch with --worktree --carry-dirty.", file=sys.stderr)


def create_job(args):
    from claivelib import worktrees
    registry = root().resolve()
    workspace = Path(args.workspace).resolve()
    existing = Path(args.worktree_existing).resolve() if args.worktree_existing else None
    managed = args.worktree or workspace.is_relative_to(registry) or (existing and existing.is_relative_to(registry))
    with worktrees.lifecycle_lock() if managed else contextlib.nullcontext():
        return _create_job(args)


def _create_job(args):
    workspace = Path(args.workspace)
    if not workspace.is_absolute() or not workspace.is_dir():
        raise ValueError("--workspace must be an existing absolute directory")
    prompt_text = getattr(args, "prompt_text", None)
    if prompt_text is None and getattr(args, "prompt", None) is not None:
        prompt_text = args.prompt
    if prompt_text is None and getattr(args, "prompt_file", None) == "-":
        prompt_text = sys.stdin.read()
        if not prompt_text.strip():
            raise ValueError("--prompt-file - received empty stdin; pipe nonblank UTF-8 prompt text")
    if prompt_text is None:
        prompt = Path(args.prompt_file)
        if not prompt.is_absolute() or not prompt.is_file() or not prompt.stat().st_size:
            raise ValueError("--prompt-file must be an existing nonempty absolute file")
    else:
        if not isinstance(prompt_text, str) or not prompt_text.strip():
            raise ValueError("--prompt must not be empty")
        prompt = None
    if args.max_model_steps is not None and args.max_model_steps < 1:
        raise ValueError("--max-model-steps must be positive")
    turn_timeout = parse_turn_timeout(getattr(args, "turn_timeout", None))
    stall_timeout = runtime_limits.seconds(getattr(args, "stall_timeout", None), "--stall-timeout",
                                          config.launch_setting("stall_timeout", 180))
    idle_ttl = runtime_limits.seconds(getattr(args, "idle_ttl", None), "--idle-ttl",
                                     config.launch_setting("idle_ttl", 7200))
    turn_grace = runtime_limits.seconds(getattr(args, "turn_grace", None), "--turn-grace", 0)
    tool_idle_timeout = runtime_limits.seconds(
        getattr(args, "tool_idle_timeout", None),
        "--tool-idle-timeout",
        config.launch_setting("tool_idle_timeout", 0),
    )
    cli_fallback_raw = getattr(args, "fallback_models", None)
    no_fallback = bool(getattr(args, "no_fallback", False))
    if no_fallback and cli_fallback_raw is not None:
        raise ValueError("--no-fallback cannot be combined with --fallback-models")
    if args.action == "open" and args.no_session_log:
        raise ValueError("reusable workers require session logging to preserve follow-up history")
    if args.session_id and args.no_session_log:
        raise ValueError("--session-id requires retained session logging")

    from claivelib import prompts, teams
    config_data = config.load()
    roles = resolved_roles(config_data)  # validates the whole claive config, even without --role
    team_plan = teams.prepare_launch(
        getattr(args, "team", None), getattr(args, "member", None),
        getattr(args, "role", None), getattr(args, "project_file", None), config_data=config_data)
    role = team_plan["role"] if team_plan else getattr(args, "role", None)
    role_def = roles.get(role) if role else None
    if role is not None and role_def is None:
        raise ValueError(f"unknown role: {role}")
    context_layers, context_files = prompts.read_context_files(getattr(args, "context_file", []))
    role_prompt = None
    if role_def:
        role_prompt = (prompts.read_role_prompt(role, role_def["prompt_file"])
                       if role_def.get("prompt_file") else role_def.get("preamble"))
    report_contract = bool(getattr(args, "report", False) or role)
    composed_prompt, has_prompt_layers = prompts.compose_first_prompt(
        prompt_text, body_file=prompt, role_prompt=role_prompt,
        team_header=team_plan["header"] if team_plan else None,
        collaboration=team_plan["collaboration"] if team_plan else None,
        project=team_plan["project"] if team_plan else None,
        context_layers=context_layers,
        report_contract=REPORT_CONTRACT if report_contract else None,
    )
    engine_name = getattr(args, "engine", None) or (role_def["engine"] if role_def else None) or default_engine()
    if args.action == "open" and cli_fallback_raw is not None and engine_name != "agy":
        raise ValueError("--fallback-models requires single-turn workers (run/start), except for AGY open workers")
    engine = get_engine(engine_name)
    check_engine_policy(engine_name)
    policy = config.engine_policy(engine_name)
    session_id = engine.resolve_session_id(args.session_id, not args.no_session_log)
    requested_provider, requested_model = (split_pi_model(args.model, args.provider)
                                           if engine_name == "pi" else (args.provider, args.model))
    if cli_fallback_raw is not None and getattr(args, "enable_steering", False):
        if parse_fallback_models(cli_fallback_raw):
            raise ValueError("steering cannot be combined with --fallback-models")
    if no_fallback:
        fallback_models = []
    elif cli_fallback_raw is not None:
        fallback_models = parse_fallback_models(cli_fallback_raw)
    elif args.action != "open" or engine_name == "agy":
        config_fallbacks = parse_fallback_models(policy.get("fallback_models"))
        default_provider = config.pi_default_provider() if engine_name == "pi" else None
        if config_fallbacks and getattr(args, "enable_steering", False):
            fallback_models = []
            print("claive: note: config fallback_models suppressed because --enable-steering is active",
                  file=sys.stderr)
        elif config_fallbacks and requested_provider and default_provider and requested_provider != default_provider:
            same_provider = [
                m for m in config_fallbacks
                if "/" in m and m.split("/", 1)[0] == requested_provider
            ]
            fallback_models = same_provider
            if len(same_provider) < len(config_fallbacks):
                print(
                    f"claive: note: config fallback_models suppressed because --provider {requested_provider} "
                    f"overrides default_provider {default_provider}",
                    file=sys.stderr,
                )
        else:
            fallback_models = config_fallbacks
    else:
        fallback_models = []
    effective_model = (requested_model or (role_def.get("model") if role_def else None)
                       or policy.get("default_model") or getattr(engine, "default_model", None))
    if engine_name == "agy" and effective_model:
        from claivelib.engines.agy import AGY_MODEL_FAMILIES, resolve_agy_model
        if effective_model in AGY_MODEL_FAMILIES:
            requested_eff = args.reasoning_effort or (role_def.get("reasoning_effort") if role_def else None)
            effective_model = resolve_agy_model(effective_model, requested_eff)
    effort = (args.reasoning_effort or (role_def.get("reasoning_effort") if role_def else None)
              or (policy.get("default_model_efforts") or {}).get(effective_model)
              or engine.default_effort_for(effective_model))
    if args.max_model_steps is not None:
        steps = args.max_model_steps
    elif role_def and role not in ROLES:
        steps = role_def.get("max_model_steps")
    elif role_def and role_def.get("max_model_steps") is not None and engine.supports_max_model_steps:
        steps = role_def["max_model_steps"]
    else:
        steps = engine.default_max_model_steps
    require_read_only = bool(getattr(args, "require_read_only", False))
    read_only = bool(args.read_only or require_read_only or (role_def and role_def.get("read_only")))
    if require_read_only and not engine.read_only_enforced:
        raise ValueError(f"{engine_name} cannot enforce read-only; --require-read-only is unsupported")
    config.check_workspace([workspace] + ([Path(args.worktree_existing)] if args.worktree_existing else []),
                           read_only and engine.read_only_enforced)
    check_model_policy(effective_model)
    isolation = dict(mode="create" if args.worktree else "existing" if args.worktree_existing else "none",
                     base=args.worktree_base, existing_path=args.worktree_existing)
    carry_dirty = bool(getattr(args, "carry_dirty", False))
    if carry_dirty and isolation["mode"] != "create":
        raise ValueError("--carry-dirty requires --worktree")
    if carry_dirty:
        isolation["carry_dirty"] = True
        if getattr(args, "forked_from", None):
            isolation["carry_index"] = True
    link_deps = bool(getattr(args, "link_deps", False))
    if link_deps and isolation["mode"] != "create":
        raise ValueError("--link-deps requires --worktree")
    if link_deps:
        isolation["link_deps"] = True
    worktree_setup = getattr(args, "worktree_setup", None)
    if worktree_setup is not None and isolation["mode"] != "create":
        raise ValueError("--worktree-setup requires --worktree")
    budget_options = {}
    requested_steering = (False if getattr(args, "steering_disabled", False)
                          else getattr(args, "enable_steering", None))
    default_steering = not fallback_models and (
        (engine_name == "pi" and not read_only) or bool(turn_timeout and engine_name == "claude"))
    if engine_name == "claude":
        if getattr(args, "inherit_budget", False):
            budget, off_reason = args.budget, args.budget_off_reason
        else:
            budget, off_reason = config.claude_budget(effective_model or engine.default_model, data=config_data)
            if off_reason is None:
                if args.output_schema:
                    budget, off_reason = None, "output schema"
                elif fallback_models:
                    budget, off_reason = None, "fallback models"
        budget_options = dict(budget=budget, budget_off_reason=off_reason)
        if getattr(args, "steering_disabled", False):
            budget_options = dict(budget=None, budget_off_reason="steering disabled")
    from claivelib import accounts
    selected_account_profile, account_pin = accounts.select_initial(
        engine_name,
        policy=policy,
        model=effective_model,
        env=os.environ,
        engine_env=config.engine_env(engine_name),
        session_id=session_id,
        fork_session_id=getattr(args, "fork_session_id", None),
        fork_session_dir=getattr(args, "fork_session_dir", None),
    )
    launch = engine.resolve_launch(
        provider=requested_provider, model=effective_model, reasoning_effort=effort,
        read_only=read_only, web=args.web,
        output_schema=args.output_schema, session_logging=not args.no_session_log,
        isolation=isolation, session_id=session_id, session_root=str(root() / "sessions"),
        steering=bool(requested_steering if requested_steering is not None else default_steering),
        workspace=str(workspace),
        fork_session_dir=getattr(args, "fork_session_dir", None),
        account_profile=selected_account_profile,
        **budget_options,
    )
    launch["read_mode"] = "enforced" if read_only and engine.read_only_enforced else "soft" if read_only else "write"
    # Recorded on the launch so every follow-up keeps the same explicit permission.
    launch["allowed_models"] = list(getattr(args, "allow_model", None) or [])
    if worktree_setup is not None:
        launch["worktree_setup"] = worktree_setup
    notify_cmd = getattr(args, "notify_cmd", None)
    if notify_cmd is not None:
        if not str(notify_cmd).strip():
            raise ValueError("--notify-cmd must not be empty")
        launch["notify_cmd"] = str(notify_cmd)
    notify_worker = getattr(args, "notify_worker", None)
    if notify_worker is not None:
        if not str(notify_worker).strip():
            raise ValueError("--notify-worker must not be empty")
        launch["notify_worker"] = str(notify_worker).strip()
    check_model_policy(launch.get("model"))
    if getattr(args, "enable_steering", False) and not engine.steering_capability().supported:
        raise ValueError(engine.steering_capability().reason)
    engine.validate_launch(launch)
    initial_turn = TurnRequest(
        binary=launch["binary"], workspace=str(workspace), prompt_file=str(prompt or ""),
        session_id=session_id, provider=launch["provider"], model=launch["model"],
        reasoning_effort=effort, max_model_steps=steps,
        read_only=launch["read_only"], web=launch["web"], output_schema=launch["output_schema"],
        session_logging=launch["session_logging"], isolation=launch["isolation"],
        session_dir=launch.get("session_dir"), steering=bool(launch.get("steering")),
        budget=launch.get("budget"),
        fork_session_id=getattr(args, "fork_session_id", None),
        fork_session_dir=getattr(args, "fork_session_dir", None),
        allowed_models=tuple(launch["allowed_models"]),
        account_home=(launch["account_profile"].get("home")
                      if isinstance(launch.get("account_profile"), dict) else None),
    )
    validate_turn(engine_name, initial_turn)
    for fallback_model in fallback_models:
        engine.validate_turn(dataclasses.replace(initial_turn, model=fallback_model,
            reasoning_effort=engine.fallback_effort_for(fallback_model, effort)))
    engine.validate_prompt(composed_prompt if has_prompt_layers else prompt_text if prompt is None
                           else prompt.read_text(encoding="utf-8"), read_only)
    from claivelib import inbox as inbox_mod
    parent_session = inbox_mod.resolve_parent_session(getattr(args, "parent_session", None), workspace=str(workspace))
    parent_harness = inbox_mod.infer_parent_harness()
    mission_id = getattr(args, "mission", None) or os.environ.get("CLAIVE_MISSION") or None
    if mission_id:
        from claivelib import mission as mission_mod
        mission_mod.require_open(mission_id)
    check_manifest = acceptance.manifest(getattr(args, "checks_file", None))
    for inline in getattr(args, "check", None) or []:
        name, separator, command = inline.partition("=")
        if not separator or not name.strip() or not command.strip():
            raise ValueError("--check must be NAME=COMMAND with a nonempty name and command")
        check_manifest.append({"name": name.strip(), "command": acceptance.parse_inline_check_command(command), "required": True})
    check_manifest = acceptance.validate_manifest(check_manifest)
    if getattr(args, "require_changes", False):
        if read_only:
            raise ValueError("--require-changes is incompatible with --read-only")
        if any(check["name"] == "workspace-changes" for check in check_manifest):
            raise ValueError("--require-changes reserves the check name workspace-changes")
        check_manifest.append(dict(name="workspace-changes", required=True, builtin="changes"))
    ownership = getattr(args, "owned_path", None)
    if ownership is not None:
        ownership = acceptance.owned_paths(ownership)
    effective_label = args.label or (prompt.stem if prompt is not None else "prompt-input")
    target_workspace = Path(args.worktree_existing or workspace).resolve()
    if not (read_only and engine.read_only_enforced):
        for other in jobs():
            if (other["status"] == "starting" and other.get("label") == effective_label
                    and read_mode(other) != "enforced"
                    and Path(other.get("actual_workspace") or other["workspace"]).resolve() == target_workspace):
                raise ValueError(f"worker {other['id']} (label {effective_label}) has not confirmed its start "
                                 f"in this workspace; run claive show {other['id']} before any relaunch, "
                                 "cancel it, or pass another --label")
    # Check both sides: a later writer must not bypass an existing ownership lane.
    if not (read_only and engine.read_only_enforced) and isolation["mode"] == "none":
        warned_shared_writer = False
        for other in jobs():
            if (other["status"] in ACTIVE
                    and (ownership is not None or other.get("acceptance_contract", {}).get("owned_paths") is not None)
                    and Path(other.get("actual_workspace") or other["workspace"]).resolve() == workspace.resolve()
                    and read_mode(other) != "enforced"):
                mode = read_mode(other)
                detail = " (instruction only, can still write)" if mode == "soft" else ""
                raise ValueError(
                    f"owned concurrent writers require isolated worktrees: worker {other['id']} "
                    f"({other['status']}, read_mode={mode}{detail}) targets {workspace.resolve()}. "
                    f"Inspect with claive show {other['id']}, wait for it to finish and close "
                    "any reusable session, or launch the new worker with --worktree."
                )
            if (not warned_shared_writer and other["status"] in {"starting", "running", "cancelling"}
                    and Path(other.get("actual_workspace") or other["workspace"]).resolve() == workspace.resolve()
                    and read_mode(other) != "enforced"):
                print(f"warning: writer {other['id']} also targets {workspace}; use --worktree "
                      "to isolate parallel edits", file=sys.stderr)
                warned_shared_writer = True
    if ownership is not None or check_manifest:
        if root().resolve().is_relative_to(Path(args.worktree_existing or str(workspace)).resolve()):
            raise ValueError("ownership/check contracts require CLAIVE_DIR outside the workspace")
        acceptance.validate_workspace(args.worktree_existing or str(workspace))
    job_id = uuid.uuid4().hex[:12]
    path = root() / job_id
    path.mkdir(mode=0o700)
    (path / "requests").mkdir(mode=0o700)
    try:
        if prompt is None:
            prompt = path / "prompt-input.md"
            prompt.write_text(prompt_text, encoding="utf-8")
        launch = engine.prepare_isolation(launch, str(workspace), str(path))
        if isolation["mode"] == "create" and not carry_dirty:
            warn_dirty_worktree(workspace, launch["isolation"])
    except BaseException:
        discard_job(path, launch, _locked=True)
        raise
    try:
        turn_workspace = (launch["isolation"].get("existing_path") or str(workspace)) if engine.cwd_is_worktree else str(workspace)
        initial_turn = dataclasses.replace(initial_turn, prompt_file=str(prompt), isolation=launch["isolation"],
                                           workspace=turn_workspace)
        save(path / "policy.json", dict(reasoning_effort=effort, max_model_steps=steps))
        effective_prompt, source_prompt = str(prompt), None
        if has_prompt_layers:
            source_prompt = str(prompt)
            (path / "prompt-0001.md").write_text(composed_prompt, encoding="utf-8")
            effective_prompt = str(path / "prompt-0001.md")
            initial_turn = TurnRequest(
                binary=launch["binary"], workspace=turn_workspace, prompt_file=effective_prompt,
                session_id=session_id, provider=launch["provider"], model=launch["model"],
                reasoning_effort=effort, max_model_steps=steps,
                read_only=launch["read_only"], web=launch["web"], output_schema=launch["output_schema"],
                session_logging=launch["session_logging"], isolation=launch["isolation"],
                session_dir=launch.get("session_dir"), steering=bool(launch.get("steering")),
                budget=launch.get("budget"),
                fork_session_id=getattr(args, "fork_session_id", None),
                fork_session_dir=getattr(args, "fork_session_dir", None),
                allowed_models=tuple(launch["allowed_models"]),
                account_home=(launch["account_profile"].get("home")
                              if isinstance(launch.get("account_profile"), dict) else None),
            )
        command = build_command(engine, initial_turn)
        state = dict(schema_version=SCHEMA_VERSION, engine=engine_name, session_id=session_id,
                     id=job_id, label=effective_label, workspace=str(workspace), log_dir=str(path),
                     prompt_file=effective_prompt, command=command, launch=launch, status="starting", phase="starting",
                     started_at=time.time(), steps=0, task_failures=0, malformed_events=0,
                     model=launch.get("model"), reasoning_effort=effort, max_model_steps=steps,
                     reusable=args.action == "open", turn=1,
                     fallback_models=fallback_models, fallbacks=[])
        if account_pin:
            state["account_pinned"] = account_pin
        elif selected_account_profile:
            state["account_failovers"] = []
        state["turn_policy"] = dict(reasoning_effort=effort, max_model_steps=steps)
        if config.overrides():
            state["config_overrides"] = config.overrides()
        state["read_mode"] = launch["read_mode"]
        state["acceptance_contract"] = {"checks": check_manifest}
        if getattr(args, "verify_in_worktree", False):
            state["acceptance_contract"]["verify_in_worktree"] = True
        if getattr(args, "fit_checked", False):
            state["fit_checked"] = True
        if ownership is not None:
            state["acceptance_contract"]["owned_paths"] = ownership
        if turn_timeout is not None:
            state["turn_timeout"] = turn_timeout
        if tool_idle_timeout > 0:
            state["tool_idle_timeout"] = tool_idle_timeout
        state.update(stall_timeout=stall_timeout, idle_ttl=idle_ttl, turn_grace=turn_grace)
        if report_contract:
            state["report_contract"] = True
        if role:
            state["role"] = role
        state["context_files"] = context_files
        if team_plan:
            state["team"] = team_plan["state"]
        if getattr(args, "forked_from", None):
            state["forked_from"] = args.forked_from
        if source_prompt:
            state["source_prompt_file"] = source_prompt
        if launch["isolation"].get("mode") == "existing":
            state["actual_workspace"] = launch["isolation"]["existing_path"]
        if mission_id:
            state["mission"] = mission_id
        if parent_session:
            state["parent_session"] = parent_session
        if parent_harness:
            state["parent_harness"] = parent_harness
        if getattr(args, "park", False):
            state["parked"] = True
            save(path / "parked.json", {"parked": True, "at": time.time()})
        save(path / "state.json", state)
        if mission_id:
            from claivelib import mission as mission_mod
            mission_mod.link_auto(mission_id, "worker", job_id)
    except BaseException:
        discard_job(path, launch, _locked=True)
        raise
    return path, state


def discard_job(path, launch, _locked=False):
    """Undo a job no supervisor ever ran: its claive-created worktree, branch and job dir."""
    isolation = launch.get("isolation") or {}
    if isolation.get("owner") == "claive":
        from claivelib import worktrees
        if not _locked:
            with worktrees.lifecycle_lock():
                return discard_job(path, launch, _locked=True)
        user = active_worktree_user(isolation["existing_path"], exclude=path.name)
        if user:
            error = f"in use by worker {user}"
        else:
            try:
                error = _worktree_changes(isolation["existing_path"], isolation["base_commit"], isolation.get("branch"))
            except (OSError, ValueError, subprocess.SubprocessError) as failure:
                error = str(failure)
            if error is None:
                error = remove_worktree(isolation, force=bool(isolation.get("carried_dirty")))
        if error is not None:
            if not (path / "state.json").exists():
                save(path / "state.json", dict(schema_version=SCHEMA_VERSION, id=path.name,
                     label="failed launch", status="failed", started_at=time.time(),
                     workspace=isolation["source"], launch=launch,
                     retained_worktree=isolation["existing_path"], error=str(error)))
            worktrees.record_isolation("kept", path.name, isolation, reason=f"could not be removed ({error})")
            print(f"Worker {path.name}: worktree kept because it could not be removed: {error}", file=sys.stderr)
            return
        if error is None:
            worktrees.record_isolation("removed", path.name, isolation)
    shutil.rmtree(path, ignore_errors=True)


def spawn_supervisor(path, state, entry):
    """Start a detached supervisor and wait for its PID; discard the job if Popen fails."""
    load = os.getloadavg()
    limit = config.launch_setting("start_timeout", min(60, max(5, 5 * load[0] / (os.cpu_count() or 1))))
    process = None
    try:
        with (path / "supervisor.log").open("w") as log:
            print(f"claive: spawn at {datetime.datetime.now().astimezone().isoformat()} "
                  f"load {load[0]:.2f} {load[1]:.2f} {load[2]:.2f}", file=log, flush=True)
        with (path / "supervisor.log").open("a") as log:
            args = [f"claive-supervisor {state['id']}", launcher_path(), entry, state["id"]]
            process = subprocess.Popen(args, executable=sys.executable,
                                       stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                                       start_new_session=True)
            save(path / "spawn.json", {"pid": process.pid, "identity": identity(process.pid),
                                       "spawned_at": time.time()})
            print(f"claive: supervisor pid {process.pid}", file=log, flush=True)
    except BaseException:
        if process is None and entry != "_reusable_idle":
            discard_job(path, launch_config(state))
        raise

    def supervisor_pid():
        try:
            saved = json.loads((path / "state.json").read_text())
        except (OSError, ValueError):
            return None
        return saved.get("supervisor_pid") if isinstance(saved, dict) else None

    def failed(reason):
        try:
            log_lines = (path / "supervisor.log").read_text(errors="replace").splitlines()[-20:]
        except OSError:
            log_lines = []
        log_tail = "\n".join(log_lines)
        raise ValueError(f"worker supervisor did not start ({reason}); see {path / 'supervisor.log'}\n"
                         f"{log_tail}")

    deadline = time.monotonic() + limit
    while True:
        if supervisor_pid():
            return
        returncode = process.poll()
        if returncode is not None:
            if supervisor_pid():
                return
            failed(f"exited with code {returncode}")
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if supervisor_pid():
                return
            returncode = process.poll()
            if returncode is not None:
                if supervisor_pid():
                    return
                failed(f"exited with code {returncode}")
            print(f"warning: start not confirmed after {limit:g} s (load {load[0]:.2f}); "
                  f"supervisor process {process.pid} is alive. Run claive show {state['id']} "
                  "before any relaunch.", file=sys.stderr)
            return
        time.sleep(min(0.05, remaining))


def report(state):
    path = job_path(state["id"])
    if "settled" not in state:
        queue_depth = len(list((path / "requests").glob("*.json")))
        state = dict(state, queue_depth=queue_depth, settled=is_settled_worker(state, path, queue_depth=queue_depth))
    print(f"{state['id']} {worker_display_status(state)} | {clean(state['label'])}")
    mode = read_mode(state)
    print(f"Read mode: {mode}" + (" (instruction only; not enforced)" if mode == "soft" else ""))
    session = worker_session_id(state)
    if session:
        print(f"Session: {session} | {state.get('engine', DEFAULT_ENGINE)} | {state.get('model')} | {state['reasoning_effort']}")
    if permissions := state.get("codex_permissions"):
        profile = "native" if permissions["inherits_user_config"] else "isolated"
        print(f"Codex profile: {profile} | home {clean(permissions['profile_home'])}")
        if effective := permissions["effective"]:
            print(f"Codex permissions: sandbox {clean(effective['sandbox_mode'] or 'unknown')} | "
                  f"approval {clean(str(effective['approval_policy'] or 'unknown'))}")
        else:
            print("Codex permissions: awaiting retained rollout evidence")
        if overrides := permissions["explicit_overrides"]:
            print("Codex permission overrides: " + clean(json.dumps(overrides, sort_keys=True)))
    if state.get("retained_worktree"):
        print(f"Changed worktree kept: {clean(state['retained_worktree'])}")
    if state.get("provider_base_url"):
        print(f"Provider override: {clean(state['provider_base_url'])} "
              f"(claive config providers.{clean(state.get('provider') or provider.PROVIDER)})")
    if state.get("error"):
        print(clean(state["error"]))
    delta = state.get("workspace_delta")
    if delta:
        if delta.get("error"):
            print("Workspace evidence unavailable: " + clean(delta["error"]))
        else:
            print(f"Workspace changes: +{delta['added']}/-{delta['deleted']} in {delta['files']} files "
                  f"({delta['untracked']} untracked; includes pre-existing changes)")
    evidence = state.get("evidence") or acceptance.view(path, state)
    print(f"Verification: {evidence['verification']['status']} | Acceptance: {evidence['acceptance']['status']}")
    if evidence.get("freshness"):
        print(f"Evidence freshness: {evidence['freshness']['status']} ({clean(evidence['freshness']['reason'])})")
    outside = evidence.get("execution", {}).get("ownership_violations", [])
    if evidence.get("execution", {}).get("ownership_validation") == "blocked":
        print("Ownership validation blocked: " + clean(evidence["execution"].get("reason", "unknown")))
    if outside:
        print("Ownership violations: " + clean(", ".join(outside)))
    for check in evidence["verification"]["checks"]:
        print(f"Check {clean(check['name'])}: {check['status']} {clean(check.get('reason', ''))}")
    print(f"Current phase: {clean(state.get('phase', 'unknown'))} | last observed: {clean(state.get('last_observed_activity', 'unknown'))}")
    model_steps, event_steps = step_counts(state)
    print(f"Model steps (worker total): {model_steps} | Event steps (this turn): {event_steps}")
    if state.get("status") == "running" and state.get("intent") is not None:
        print(f"Intent: {clean(state['intent'])}")
    steering_state = steering.summary(path, state)
    print(f"Live steering: {steering_state['enabled']} | pending {steering_state['pending']} | acknowledged {steering_state['acknowledged']}")
    if state.get("engine") == "claude":
        launch = state.get("launch") if isinstance(state.get("launch"), dict) else {}
        values = launch.get("budget")
        if isinstance(values, dict):
            print(f"Context budget: on | context {state.get('context_tokens', 0) // 1000}k | "
                  f"warn {values['warn'] // 1000}k | stop {values['stop'] // 1000}k | "
                  f"compact {values['compact'] // 1000}k | handoffs {state.get('handoffs', 0)} "
                  f"(this turn {state.get('turn_handoffs', 0)}) | missed {state.get('budget_missed', 0)}")
            if state.get("budget_warning"):
                print(f"Budget warning: {clean(state['budget_warning'])}")
        else:
            reason = launch.get("budget_off_reason") or "not set at launch"
            print(f"Context budget: off ({clean(reason)})")
        if state.get("pending_handoff"):
            print(f"Pending handoff: {clean(state['pending_handoff'])} (answer or followup continues from it)")
        if state.get("pending_budget_context"):
            print(f"Pending context: {clean(state['pending_budget_context'])} (restore missing inputs before recovery)")
    print(f"Queued follow-ups: {state['queue_depth']} (delivered between turns)")
    if state.get("task_failures"):
        print(f"Command failures during the turn (attempts, not the final result): {state['task_failures']} cumulative; "
              f"{state.get('turn_task_failures', 'unknown')} this turn; "
              f"{state.get('previous_turn_task_failures', 'unknown')} previous turn")
        for detail in state.get("task_failure_reasons", []):
            print(f"  - {clean(detail)}")
    if state.get("quota_exhausted"):
        print(f"Worker engine quota exhausted ({state.get('engine', DEFAULT_ENGINE)}). Reset: {state.get('quota_reset_at', 'not reported')}.")
        try:
            fallback_provider = config.pi_default_provider()
        except ValueError:
            fallback_provider = provider.PROVIDER
        print(f"Pre-approved fallback: Pi muse-spark-1.3-contributor-free ({fallback_provider}) "
              "for the affected lane; tell the user. Any other fallback needs their approval; "
              "this manager never switches automatically.")
    if state.get("failure_kind"):
        print(f"Failure kind: {state['failure_kind']}")
    for entry in state.get("fallbacks") or []:
        print(f"Fallback from {clean(entry.get('model', ''))}: {clean(entry.get('failure_kind', ''))} "
              f"({clean(entry.get('error', ''))})")
    launch_info = state.get("launch") if isinstance(state.get("launch"), dict) else {}
    acct = launch_info.get("account_profile")
    if isinstance(acct, dict) and acct.get("id"):
        print(f"Account profile: {clean(acct['id'])} ({clean(acct.get('env') or '')})")
    elif state.get("account_pinned"):
        print(f"Account profile: pinned ({clean(state['account_pinned'])})")
    for entry in state.get("account_failovers") or []:
        dest = entry.get("to_profile") or "none"
        cd = f" cooldown until {clean(entry['cooldown_until'])}" if entry.get("cooldown_until") else ""
        print(f"Account failover {clean(entry.get('from_profile', ''))} -> {clean(dest)}: "
              f"{clean(entry.get('reason', ''))}{cd}")
    exhausted = state.get("account_failover_exhausted")
    if isinstance(exhausted, dict):
        from claivelib import accounts
        print("Account failover: " + clean(accounts.format_exhaustion(
            state.get("engine", DEFAULT_ENGINE),
            reason=exhausted.get("reason", "exhausted"),
            attempted=exhausted.get("attempted") or (),
            skipped=[{"id": pid} for pid in (exhausted.get("skipped_cooling") or ())],
            max_attempts=exhausted.get("max_attempts") or 0,
            blocked_reason=exhausted.get("blocked_reason"),
            profile_id=exhausted.get("profile_id"),
        )) + (f" (earliest retry {clean(exhausted['earliest_reset_at'])})"
              if exhausted.get("earliest_reset_at") else ""))
    report_state = state.get("report_state")
    if report_state == "missing":
        print("Report missing: no claive-report block in final answer")
    elif report_state == "invalid":
        print(f"Report invalid: {clean(state.get('report_error', ''))}")
    elif report_state == "ok":
        parsed = state.get("report") or {}
        print(f"Report: {clean(parsed.get('summary', ''))}")
        if parsed.get("changed_files"):
            print(f"Changed files: {clean(', '.join(parsed['changed_files']))}")
        for item in parsed.get("commands_run") or []:
            print(f"Ran: {clean(item.get('command', ''))} (exit {item.get('exit_code')})")
        if parsed.get("residual_risks"):
            print(f"Risks: {clean('; '.join(parsed['residual_risks']))}")
        if parsed.get("question"):
            print(f"Question: {clean(parsed['question'])}")
    needs = state.get("needs_parent")
    if needs and state["settled"]:
        print(f"Needs parent ({needs.get('kind')}): {clean(needs.get('question', ''))}")
        if state.get("reusable"):
            print(f"Answer: claive answer {state['id']} --message ...")
        else:
            print("Answering needs a reusable worker (open --session-id ...); this was a single-turn run.")
    print(f"Logs: {path}")
    result = path / "result.txt"
    if result.exists():
        from claivelib import messaging
        text = result.read_text()
        print(strip_controls(messaging.human_parent_message(text) or text))
    sys.stdout.flush()


def pi_models_needed():
    """Models claive may ask Pi for: its configured default, Pi's remembered default, and Pi roles."""
    from claivelib.engines.pi import PiEngine
    settings = PiEngine._settings()
    chosen = config.pi_default_provider()
    remembered = settings.get("defaultModel") if settings.get("defaultProvider") == chosen else None
    configured = config.engine_policy("pi").get("default_model")
    needed = [configured or remembered or provider.FALLBACK_MODEL]
    for role in resolved_roles().values():
        if role.get("engine") == "pi" and role.get("model") and role["model"] not in needed:
            needed.append(role["model"])
    return needed


def live_ping(timeout=120):
    """One real read-only Pi turn with no session, the way claive launches Pi; return (ok, detail)."""
    from claivelib.engines.pi import PiEngine, default_binary
    engine = PiEngine()
    settings = engine._settings()
    chosen = config.pi_default_provider()
    remembered = settings.get("defaultModel") if settings.get("defaultProvider") == chosen else None
    model = remembered or provider.FALLBACK_MODEL
    env = dict(os.environ)
    overlay = provider.overlay_agent_dir(root())
    if overlay:
        env["PI_CODING_AGENT_DIR"] = overlay
    with tempfile.TemporaryDirectory(prefix="claive-ping-") as directory:
        prompt = Path(directory) / "ping.md"
        prompt.write_text("Reply with the single word OK. Do not use tools.\n")
        request = TurnRequest(binary=default_binary(), workspace=directory, prompt_file=str(prompt),
                              session_id=None, provider=chosen, model=model,
                              reasoning_effort="minimal", max_model_steps=None, read_only=True, web=False,
                              output_schema=None, session_logging=False, isolation={})
        started = time.monotonic()
        try:
            completed = subprocess.run(engine.build_command(request), cwd=directory, env=env, text=True,
                                       capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL)
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            return False, f"{model}: {error}"[:200]
        seconds = time.monotonic() - started
    outcome = None
    for line in completed.stdout.splitlines():
        try:
            event = json.loads(line)
            for normalized in engine.normalize_event(event) if isinstance(event, dict) else []:
                if normalized["type"].startswith("terminal_"):
                    outcome = normalized
        except ValueError:
            continue
    if completed.returncode == 0 and outcome and outcome["terminal"] == "completed":
        return True, f"{model} answered in {seconds:.1f}s" + (" via override" if overlay else "")
    reason = (outcome or {}).get("reason") or completed.stderr.strip()[-160:] or f"exit {completed.returncode}"
    return False, f"{model}: {reason}"[:200]


def doctor_checks(live=False):
    checks = []

    def add(name, ok, required, detail):
        checks.append(dict(name=name, ok=bool(ok), required=bool(required), detail=str(detail)))

    add("python", sys.version_info >= (3, 10), True, sys.version.split()[0])
    try:
        base = Path(os.environ.get("XDG_STATE_HOME", str(Path.home() / ".local/state")))
        directory = Path(os.environ.get("CLAIVE_DIR", str(base / "claive")))
        if not directory.is_absolute():
            add("state_dir", False, True, f"{directory} is not absolute")
        else:
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd, temporary = tempfile.mkstemp(prefix=".doctor-", dir=directory)
            try:
                with os.fdopen(fd, "w") as stream:
                    stream.write("ok")
                Path(temporary).unlink()
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)
            add("state_dir", True, True, str(directory))
    except Exception as error:
        add("state_dir", False, True, str(error)[:200])
    try:
        resolved_roles()
        engine = default_engine()
        path = config.config_path()
        source = (f"{path} ({config.config_format(path) or 'by content'})" if path.is_file()
                  else "built-in defaults")
        allowed = config.load().get("workspaces")
        scope = ("any workspace" if allowed is None else
                 f"workspaces allowlist: {len(allowed)} entries, {sum(1 for e in allowed if e.get('write'))} writable")
        add("config", True, True, f"{source}; default engine {engine}; {scope}")
    except ValueError as error:
        add("config", False, True, str(error)[:200])
    try:
        default = default_engine()
    except ValueError:
        default = None
    results = {}
    try:
        policies = config.load().get("engines", {})
    except ValueError:
        policies = {}
    for name in ENGINE_NAMES:
        if policies.get(name, {}).get("enabled") is False:
            results[name] = False
            reason = policies[name].get("reason")
            add(name, name != default, name == default,
                "disabled by user" + (f": {reason}" if reason else ""))
            continue
        try:
            binary = engine_binary(name)
        except (ImportError, KeyError):
            results[name] = False
            add(name, False, name == default, "engine module not installed")
            continue
        except ValueError:
            # The config check above carries the root cause; do not repeat it per engine.
            results[name] = False
            add(name, False, name == default, "configuration error; see the config check")
            continue
        ok = Path(binary).is_file() and os.access(binary, os.X_OK)
        detail = binary if ok else f"missing or not executable: {binary}"
        if ok and name == "pi":
            # Proves the launcher and its Node runtime work, not only that the file exists.
            try:
                version = subprocess.run([binary, "--version"], capture_output=True, text=True, timeout=20,
                                         stdin=subprocess.DEVNULL)
                ok = version.returncode == 0
                detail = (f"{binary} ({version.stdout.strip()[:40]})" if ok else
                          f"{binary} --version exited {version.returncode}: {version.stderr.strip()[:120]}")
            except (OSError, subprocess.TimeoutExpired) as error:
                ok, detail = False, f"{binary} --version failed: {error}"[:200]
        results[name] = ok
        add(name, ok, name == default, detail)
    available = [name for name, ok in results.items() if ok]
    add("engines", bool(available), True, ", ".join(available) + (" ok" if len(available) == 1 else " available")
        if available else "no engine binary found")
    try:
        chosen = config.pi_default_provider()
    except ValueError:
        chosen = provider.PROVIDER
    # Everything Pi can serve: models.json plus its built-in catalog. A built-in provider has
    # no models.json entry, so checking one file would wrongly call it missing.
    rows = pi_provider_rows()
    known = {model for row in rows for model in row["models"]}
    try:
        needed = pi_models_needed()
    except ValueError:
        needed = []  # the config check already reports why the file is unusable
    missing = [model for model in needed if model not in known]
    detail = f"{provider.models_file()}: {len(rows)} providers, {len(known)} models"
    if missing:
        detail += f"; not listed: {', '.join(missing)}"
    add("pi_provider", not missing, default == "pi", detail)
    entry = None
    try:
        _data, entry = provider.read_models(name=chosen)
    except ValueError:
        entry = None
    if entry is None:
        source = next((row["source"] for row in rows if row["provider"] == chosen), None)
        if source == "built-in":
            # A built-in provider has no models.json entry, so there is nothing to probe.
            add(chosen, True, False, f"built-in {chosen}; no models.json entry to probe")
        else:
            add(chosen, False, default == "pi",
                f"{chosen} is not configured in {provider.models_file()}")
    else:
        try:
            override = provider.override_url(chosen)
            parts, used = [], None
            for label, url in (("models.json", entry["baseUrl"]), ("override", override)):
                if not url:
                    continue
                result = provider.probe(url, entry)
                used = result
                parts.append(f"{label} {url}: " + (f"{result['ms']} ms, {len(result['ids'])} models"
                                                   if result["ok"] else result["error"]))
            if override:
                parts.append("Pi turns use the override")
            unserved = [name for name in needed if name not in used["ids"]] if used["ok"] else []
            if unserved:
                parts.append(f"not served: {', '.join(unserved)}")
            add(chosen, used["ok"] and not unserved, default == "pi", "; ".join(parts))
        except Exception as error:
            add(chosen, False, False, str(error)[:200])
    # Per-provider readiness is advisory: an older Pi without `auth check` must not fail doctor.
    for row in rows:
        label = f"pi:{row['provider']}"
        if not row["enabled"]:
            add(label, True, False, "disabled by policy" + (f": {row['reason']}" if row["reason"] else ""))
        elif row["ready"] is None:
            add(label, False, False, "auth readiness unknown")
        else:
            add(label, row["ready"], False,
                f"{'ready' if row['ready'] else 'not authenticated'} ({row['auth_type'] or 'unknown'})")
    if live:
        ok, detail = live_ping()
        add("live", ok, True, detail)
    git = shutil.which("git")
    add("git", bool(git), False, git or "not on PATH")
    try:
        registry = root()
        now = time.time()
        found = None
        for child in registry.iterdir():
            if not child.is_dir() or not re.fullmatch(r"[0-9a-f]{12}", child.name):
                continue
            state_file = child / "state.json"
            if not state_file.is_file():
                continue
            try:
                record = json.loads(state_file.read_text())
            except (OSError, ValueError):
                continue
            if not record.get("quota_exhausted"):
                continue
            reset = record.get("quota_reset_at")
            if not isinstance(reset, str):
                continue
            try:
                moment = datetime.datetime.fromisoformat(reset.replace("Z", "+00:00") if reset.endswith("Z") else reset)
                if moment.tzinfo is None:
                    moment = moment.replace(tzinfo=datetime.timezone.utc)
            except ValueError:
                continue
            if moment.timestamp() > now and (found is None or moment.timestamp() > found[2]):
                found = (record.get("engine", "unknown"), reset, moment.timestamp())
        if found:
            add("quota", False, False,
                f"{found[0]} quota until {found[1]}; pre-approved fallback: Pi muse-spark-1.3-contributor-free")
        else:
            add("quota", True, False, "no exhausted quota")
    except Exception as error:
        add("quota", True, False, f"registry unreadable: {error}"[:200])
    try:
        registry = root()
        lost = []
        now = time.time()
        for child in registry.iterdir():
            if not child.is_dir() or not re.fullmatch(r"[0-9a-f]{12}", child.name):
                continue
            try:
                record = load(child)
            except (OSError, ValueError, KeyError):
                continue
            if record.get("status") == "interrupted":
                lost.append((job_timestamp(record), record.get("id", child.name), record.get("label", "")))
        lost.sort(reverse=True)
        older = sum(now - stamp >= 86400 for stamp, _, _ in lost)
        suffix = f"{older} older than 24h; run claive prune --interrupted"
        detail = "interrupted: "
        for stamp, identifier, label in lost[:5]:
            remaining = 200 - len(detail) - len(suffix) - 2
            age = short_age(now - stamp)
            label_room = remaining - len(identifier) - len(age) - 2
            if label_room < 1:
                break
            detail += f"{identifier} {clean(label)[:label_room]} {age}, "
        detail = detail.rstrip(", ") + "; " + suffix
        add("interrupted", not any(now - stamp < 86400 for stamp, _, _ in lost), False,
            "no interrupted workers" if not lost else detail)
    except Exception as error:
        add("interrupted", True, False, f"registry unreadable: {error}"[:200])
    try:
        from claivelib import worktrees
        current = worktrees.current()
        total = sum(worktrees.size(item["path"]) for item in current)
        old = sum(time.time() - item.get("at", time.time()) > 86400 for item in current)
        add("worktrees", True, False, f"{len(current)} worktrees, {total} bytes, {old} older than 24h")
    except Exception as error:
        add("worktrees", True, False, f"worktree log unreadable: {error}"[:200])
    from claivelib import runtime
    checks.extend(runtime.doctor_checks())
    return checks


def pi_provider_rows():
    """Pi providers with policy state and readiness, for `engines` and `doctor`.

    Discovery is best-effort: an unreadable models.json or an unavailable Pi binary
    degrades the report and never blocks a launch.
    """
    try:
        discovered = provider.list_providers()
    except Exception:
        discovered = []
    known = {row["provider"]: row for row in discovered}
    try:
        policy = config.engine_policy("pi").get("providers") or {}
    except ValueError:
        policy = {}
    rows = []
    for name in sorted(set(known) | set(policy)):
        row = dict(known.get(name) or dict(provider=name, source="policy", base_url=None, api=None,
                                             models=[], ready=None, auth_type=None))
        entry = policy.get(name) or {}
        row["enabled"] = entry.get("enabled", True)
        row["reason"] = entry.get("reason", "")
        rows.append(row)
    return rows


def pi_provider_list(json_output=False):
    """Every provider Pi knows, with its source, model count and readiness."""
    rows = pi_provider_rows()
    try:
        default = config.pi_default_provider()
    except ValueError:
        default = provider.PROVIDER
    if json_output:
        print(json.dumps({"default": default, "providers": rows}, indent=2))
        return 0
    if not rows:
        print("No Pi providers found.")
        return 0
    for row in rows:
        state = ("disabled" if not row["enabled"] else
                 "ready" if row["ready"] else "not ready" if row["ready"] is False else "unknown")
        detail = f"{row['source']}, {len(row['models'])} models, {state}"
        if row["reason"]:
            detail += f": {row['reason']}"
        print(f"{row['provider']}{' (default)' if row['provider'] == default else ''} | {detail}")
    return 0


def pi_provider_add(args):
    entry = provider.add_provider(args.name, args.base_url, args.api, args.models,
                                  api_key_env=args.api_key_env, display_name=args.display_name,
                                  replace=args.replace)
    print(f"Provider {args.name} written to {provider.models_file()}: "
          f"{len(entry['models'])} models, api {entry['api']}")
    if entry.get("apiKey"):
        print(f"Credential: {entry['apiKey']} (Pi reads it from the environment; claive stores no key)")
    return 0


def pi_provider_remove(args):
    builtin = provider.remove_provider(args.name)
    print(f"Provider {args.name} removed from {provider.models_file()}")
    if builtin:
        print(f"Note: Pi still serves {args.name} from its built-in catalog.")
    return 0


def pi_provider_check(name, json_output=False):
    rows = {row["provider"]: row for row in provider.list_providers()}
    row = rows.get(name)
    if row is None:
        raise ValueError(f"unknown Pi provider: {name}; run claive pi provider list")
    result = dict(provider=name, ready=row["ready"], auth_type=row["auth_type"],
                  source=row["source"], base_url=row["base_url"], models=len(row["models"]))
    if row["base_url"]:
        try:
            _data, entry = provider.read_models(name=name)
            result["endpoint"] = provider.probe(row["base_url"], entry)
        except ValueError as error:
            result["endpoint"] = dict(ok=False, ms=None, ids=[], error=str(error)[:200])
    if json_output:
        print(json.dumps(result, indent=2))
        return 0 if result["ready"] else 1
    print(f"{name}: {'ready' if result['ready'] else 'not ready' if result['ready'] is False else 'unknown'}"
          f" ({result['auth_type'] or 'unknown'}), {result['source']}, {result['models']} models")
    endpoint = result.get("endpoint")
    if endpoint:
        print("Endpoint: " + (f"{endpoint['ms']} ms, {len(endpoint['ids'])} models"
                              if endpoint["ok"] else endpoint["error"]))
    return 0 if result["ready"] else 1


def engines_report(json_output=False):
    """What a parent may launch: the user's policy and the effective defaults for every engine."""
    check_engine_policy(None)
    default, rows = default_engine(), []
    for name in ENGINE_NAMES:
        policy = config.engine_policy(name)
        row = dict(engine=name, enabled=policy.get("enabled", True), reason=policy.get("reason", ""),
                   default=name == default,
                   disabled_models=policy.get("disabled_models", []),
                   disabled_model_efforts=policy.get("disabled_model_efforts", {}),
                   fallback_models=policy.get("fallback_models", []))
        try:
            engine = get_engine(name)
            capability = engine.steering_capability()
            row.update(models=config.allowed_models(name, config.supported_models(name, engine)),
                       tiers=config.model_tiers(name, engine),
                       default_model=policy.get("default_model") or getattr(engine, "default_model", None),
                       default_reasoning_effort=(
                           (policy.get("default_model_efforts") or {}).get(
                               policy.get("default_model") or getattr(engine, "default_model", None))
                           or engine.default_effort_for(policy.get("default_model")
                                                        or getattr(engine, "default_model", None))),
                       steering=capability.mechanism if capability.supported else None,
                       read_only_enforced=engine.read_only_enforced, soft_read=not engine.read_only_enforced,
                       config=config.engine_effective(name, engine))
        except ValueError as error:
            row.update(enabled=False, reason=row["reason"] or str(error))
        if name == "pi":
            row["providers"] = pi_provider_rows()
            row["default_provider"] = config.pi_default_provider()
        if name in {"codex", "agy"}:
            from claivelib import accounts
            acct_summary = accounts.pool_summary(name, policy=policy)
            if acct_summary is not None:
                row["account_profiles"] = acct_summary
        rows.append(row)
    if json_output:
        print(json.dumps({"engines": rows}, indent=2))
        return 0
    for row in rows:
        if not row["enabled"]:
            print(f"{row['engine']} DISABLED" + (f" ({clean(row['reason'])})" if row["reason"] else ""))
            continue
        blocked = [f"no model {', '.join(row['disabled_models'])}"] if row["disabled_models"] else []
        for model, efforts in row["disabled_model_efforts"].items():
            names = efforts if isinstance(efforts, list) else list(efforts)
            blocked.append(f"no effort {', '.join(names)} for {model}")
        models = row.get("models")
        allowed = "" if models is None else "; models " + (", ".join(
            f"{model}[{','.join(efforts) or 'any'}]" for model, efforts in models.items()) or "none")
        print(f"{row['engine']}{' (default)' if row['default'] else ''} model {row['default_model'] or 'engine default'}"
              f" effort {row['default_reasoning_effort'] or 'model default'} steering {row['steering'] or 'no'}"
              f" read {'enforced' if row.get('read_only_enforced') else 'soft (not enforced)'}"
              + allowed + "".join(f"; {item}" for item in blocked))
        binary = (row.get("config") or {}).get("binary")
        if binary:
            print(f"  binary {binary['value']} ({binary['source']})")
        if row.get("fallback_models"):
            print("  fallbacks " + ", ".join(row["fallback_models"]))
        if row.get("account_profiles"):
            ap = row["account_profiles"]
            print(f"  account_profiles {ap['count']} slots ({ap['env']}, "
                  f"cooldown {ap['cooldown_seconds']:g}s, max_attempts {ap['max_attempts']})")
        if row.get("providers"):
            print(f"  providers (default {row['default_provider']}): " + ", ".join(
                f"{item['provider']} ({'ready' if item['ready'] else 'not ready' if item['ready'] is False else 'unknown'}"
                f"{', disabled' if not item['enabled'] else ''})" for item in row["providers"]))
    return 0


def engine_config_report(name=None, json_output=False):
    """Every effective setting for one engine (or all), with its source.

    Read-only and non-interactive: it never launches a worker, never writes, and
    never prompts, so a headless host can audit its engine configuration.
    """
    if name is not None and name not in ENGINE_NAMES:
        raise ValueError(f"unknown worker engine: {name}; choose {', '.join(ENGINE_NAMES)}")
    rows = {}
    for engine_name in [name] if name else list(ENGINE_NAMES):
        try:
            rows[engine_name] = config.engine_effective(engine_name, get_engine(engine_name))
        except ValueError as error:
            rows[engine_name] = {"error": str(error)}
    if json_output:
        print(json.dumps({"engines": rows}, indent=2))
        return 0
    for engine_name, settings in rows.items():
        print(f"{engine_name}:")
        if "error" in settings:
            print(f"  unavailable: {settings['error']}")
            continue
        for key in sorted(settings):
            entry = settings[key]
            value = entry["value"]
            if key == "binary" and value:
                state = "executable" if Path(value).is_file() and os.access(value, os.X_OK) else "missing or not executable"
                print(f"  binary = {value} ({entry['source']}, {state})")
                continue
            if isinstance(value, (dict, list)):
                value = json.dumps(value)
            print(f"  {key} = {'none' if value is None else value} ({entry['source']})")
    return 0


def models_report(name=None, json_output=False):
    """The three model tiers per engine: the default, the allowed set, and the extra set.

    Read-only and non-interactive. An extra model needs an explicit opt-in, so the
    report names the flag and the config edit that allow it.
    """
    if name is not None and name not in ENGINE_NAMES:
        raise ValueError(f"unknown worker engine: {name}; choose {', '.join(ENGINE_NAMES)}")
    rows = {}
    for engine_name in [name] if name else list(ENGINE_NAMES):
        try:
            rows[engine_name] = config.model_tiers(engine_name, get_engine(engine_name))
        except ValueError as error:
            rows[engine_name] = {"error": str(error)}
    if json_output:
        print(json.dumps({"engines": rows}, indent=2))
        return 0
    for engine_name, tiers in rows.items():
        if "error" in tiers:
            print(f"{engine_name}: unavailable: {tiers['error']}")
            continue
        allowed = tiers["allowed"]
        print(f"{engine_name}: default {tiers['default'] or 'engine default'}")
        print("  allowed: " + ("any model" if allowed is None else ", ".join(allowed) or "none"))
        print("  extra: " + (", ".join(tiers["extra"]) or "none"))
        if tiers["extra"]:
            print(f"  to run an extra model: pass --allow-model MODEL, or add it to "
                  f"engines.{engine_name}.models")
    return 0


def config_path_report():
    """The active config file, one line, so a script can read it."""
    print(config.config_path())
    return 0


def config_check_report(json_output=False):
    """Parse and validate the active config, and run the cross-checks a launch runs."""
    path = config.config_path()
    try:
        data = config.load()
        check_engine_policy(None)
    except ValueError as error:
        if json_output:
            print(json.dumps({"ok": False, "path": str(path), "error": str(error)}, indent=2))
        else:
            print(f"FAIL {error}")
        return 1
    summary = {"ok": True, "path": str(path), "exists": path.is_file(),
               "format": config.config_format(path) or "by content",
               "default_engine": data.get("default_engine"),
               "engines": sorted(data.get("engines", {})),
               "roles": sorted(data.get("roles", {}))}
    shadowed = config.config_files()[1:]
    if json_output:
        print(json.dumps(dict(summary, shadowed=[str(item) for item in shadowed]), indent=2))
    elif not path.is_file():
        print(f"ok {path} (missing; built-in defaults apply)")
    else:
        print(f"ok {path} ({summary['format']}, {len(summary['engines'])} engines, "
              f"{len(summary['roles'])} roles)")
    if shadowed and not json_output:
        print("shadowed: " + ", ".join(str(item) for item in shadowed))
    return 0


def config_show_report(json_output=False):
    """The active config file: its text, or the parsed object as JSON."""
    path = config.config_path()
    if not path.is_file():
        raise ValueError(f"no claive config file at {path}; run `claive config init`")
    data = config.load()
    if json_output:
        print(json.dumps(data, indent=2))
    else:
        print(path.read_text(encoding="utf-8").rstrip())
    return 0


def config_init(force=False):
    """Write the commented YAML template, after validating it and refusing to overwrite."""
    target = config.config_target()
    if config.config_format(target) == "json":
        raise ValueError(f"config init writes YAML but {target} is a JSON path; unset CLAIVE_CONFIG "
                         "or name a .yaml file, then run `claive config migrate`")
    existing = [item for item in config.config_files() if item != target]
    if existing and not force:
        raise ValueError(f"{existing[0]} already exists; run `claive config migrate` to convert it, "
                         "or pass --force to write a fresh template beside it")
    if target.exists() and not force:
        raise ValueError(f"{target} already exists; pass --force to replace it")
    data = config.load_text(config.TEMPLATE, target)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.tmp-{os.getpid()}")
    temporary.write_text(config.TEMPLATE, encoding="utf-8")
    os.replace(temporary, target)
    print(f"wrote {target} ({len(data.get('engines', {}))} engines; every key is listed as a comment)")
    return 0


def config_migrate(force=False):
    """Write the active config as YAML, then keep the old file as a timestamped backup."""
    source = config.config_path()
    if not source.is_file():
        raise ValueError(f"no claive config file at {source}")
    if config.config_format(source) == "yaml":
        raise ValueError(f"{source} is already YAML")
    target = config.config_target()
    if target == source:
        raise ValueError("the YAML target would replace the source file; unset CLAIVE_CONFIG and retry")
    if target.exists() and not force:
        raise ValueError(f"{target} already exists; pass --force to replace it")
    text = config.dump_yaml(config.load())
    config.load_text(text, target)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f".{target.name}.tmp-{os.getpid()}")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, target)
    backup = source.with_name(f"{source.name}.bak-{datetime.datetime.now().strftime('%Y%m%d-%H%M%S')}")
    source.rename(backup)
    print(f"wrote {target}; kept {backup}")
    return 0


def parse_hours(raw):
    """Parse a --since value: 12, 12h or 1.5."""
    text = str(raw).strip().lower()
    if text.endswith("h"):
        text = text[:-1]
    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected hours such as 12h, not {raw!r}") from None
    if value <= 0:
        raise argparse.ArgumentTypeError("hours must be positive")
    return value


def usage_all_report(since_hours=None, json_output=False):
    """Sum retained provider usage across workers, optionally limited to a time window."""
    cutoff = time.time() - since_hours * 3600 if since_hours is not None else None
    rows, skipped = [], 0
    for path in sorted(root().glob("*/state.json")):
        try:
            state = load(path.parent, check_alive=False)
        except (OSError, ValueError):
            continue
        last = max(state.get("ended_at") or 0, state.get("last_activity") or 0,
                   state.get("started_at") or 0)
        if cutoff is not None and last < cutoff:
            continue
        try:
            usage = get_engine(state.get("engine", DEFAULT_ENGINE)).session_usage(state)
        except (OSError, ValueError, KeyError):
            skipped += 1
            continue
        totals = usage.get("totals") or {}
        rows.append({"id": state.get("id") or path.parent.name, "label": state.get("label"),
                     "engine": state.get("engine"), "model": state.get("model"),
                     "turn": state.get("turn"), "status": state.get("status"),
                     "last_activity": last, "model_calls": usage.get("model_calls"),
                     "input_tokens": totals.get("input_tokens"),
                     "cached_tokens": totals.get("cached_tokens"),
                     "cache_write_tokens": totals.get("cache_write_tokens"),
                     "output_tokens": totals.get("output_tokens"),
                     "cache_hit_ratio": usage.get("cache_hit_ratio")})
    totals = {key: sum(row[key] for row in rows if isinstance(row.get(key), int))
              for key in ("input_tokens", "cached_tokens", "output_tokens")}
    if any(isinstance(row.get("cache_write_tokens"), int) for row in rows):
        totals["cache_write_tokens"] = sum(
            row["cache_write_tokens"] for row in rows if isinstance(row.get("cache_write_tokens"), int)
        )
    inputs = totals.get("input_tokens", 0)
    cached = totals.get("cached_tokens", 0)
    uncached = inputs - cached if "cached_tokens" in totals and cached <= inputs else None
    ratio = cached / inputs if inputs and "cached_tokens" in totals else None
    result = {"workers": rows, "totals": totals, "uncached_input_tokens": uncached,
              "cache_hit_ratio": ratio, "skipped": skipped, "since_hours": since_hours}
    if json_output:
        print(json.dumps(result, indent=2))
        return 0
    window = f" in the last {since_hours:g}h" if since_hours is not None else ""
    print(f"Workers{window}: {len(rows)}" + (f" | {skipped} without retained usage" if skipped else ""))
    cache_write_note = (f" | Cache write: {totals['cache_write_tokens']:,}"
                        if "cache_write_tokens" in totals else "")
    print(f"Input: {totals.get('input_tokens', 0):,} | Cached: {totals.get('cached_tokens', 0):,} | "
          f"Output: {totals.get('output_tokens', 0):,}{cache_write_note}")
    if uncached is not None:
        print(f"Uncached input: {uncached:,}")
    if ratio is not None:
        print(f"Reported input served from cache: {ratio:.1%}")
    for row in sorted(rows, key=lambda item: item.get("input_tokens") or 0, reverse=True):
        print(f"{row['id']} {clean(row.get('label') or '')[:38]:38} {(row.get('engine') or ''):7} "
              f"{(row.get('model') or '')[:28]:28} in {row.get('input_tokens') or 0:,} "
              f"cached {row.get('cached_tokens') or 0:,} out {row.get('output_tokens') or 0:,}")
    return 0


def doctor(json_output=False, live=False):
    checks = doctor_checks(live)
    ok = all(item["ok"] for item in checks if item["required"])
    if json_output:
        print(json.dumps({"ok": ok, "checks": checks}, indent=2))
    else:
        for item in checks:
            label = "ok" if item["ok"] else "FAIL" if item["required"] else "warn"
            print(f"{label} {item['name']} {clean(item['detail'])}")
    return 0 if ok else 1


def find_tui_binary():
    """Locate the compiled claive-tui binary without requiring Cargo at runtime."""
    explicit = (os.environ.get("CLAIVE_TUI_BIN") or "").strip()
    if explicit:
        candidate = Path(explicit)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
        raise ValueError(f"CLAIVE_TUI_BIN is not an executable file: {explicit}")
    candidates = []
    if SCRIPT:
        launcher = Path(SCRIPT).resolve()
        candidates.append(launcher.with_name("claive-tui"))
        repo_root = launcher.parent.parent
        candidates.append(repo_root / "tui" / "target" / "release" / "claive-tui")
        candidates.append(repo_root / "tui" / "target" / "debug" / "claive-tui")
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    found = shutil.which("claive-tui")
    if found:
        return found
    raise ValueError(
        "claive-tui binary not found; build it with 'just dash-build' "
        "(or use 'claive watch' for the built-in Python view)"
    )


def run_dash(args, replace=False):
    """Launch the Ratatui dashboard binary with resolved CLAIVE_DIR and CLAIVE_BIN."""
    binary = find_tui_binary()
    argv = [binary]
    if getattr(args, "compact", False):
        argv.append("--compact")
    if getattr(args, "triage", False):
        argv.append("--triage")
    if getattr(args, "all", False):
        argv.append("--all")
    if getattr(args, "actions", False) and not getattr(args, "read_only", False):
        argv.append("--actions")
    if getattr(args, "read_only", False):
        argv.append("--read-only")
    session = getattr(args, "session", None)
    if session:
        argv.extend(["--session", session])
    workspace = getattr(args, "workspace", None)
    if workspace:
        argv.extend(["--workspace", workspace])
    focus = getattr(args, "focus", None)
    if focus:
        try:
            focus = job_path(focus).name
        except ValueError:
            pass
        argv.extend(["--focus", focus])
    env = dict(os.environ)
    env["CLAIVE_DIR"] = str(root(create=False))
    if SCRIPT:
        env["CLAIVE_BIN"] = launcher_path()
    if replace:
        os.execvpe(binary, argv, env)
    return subprocess.call(argv, env=env)


def tmux_view(arguments):
    if not shutil.which("tmux") or not shutil.which("codex"):
        raise ValueError("tmux and codex must be installed")
    session = "claive-" + uuid.uuid4().hex[:8]
    codex_args = arguments[1:] if arguments[:1] == ["--"] else arguments
    codex_command = "exec " + shlex.join(["env", f"CLAIVE_DIR={root()}",
                                         shutil.which("codex"), *codex_args])
    if os.environ.get("CLAIVE_TMUX_TUI") == "1":
        try:
            find_tui_binary()
            dashboard_command = "exec " + shlex.join([launcher_path(), "dash", "--compact"])
        except ValueError:
            dashboard_command = "exec " + shlex.join([launcher_path(), "watch", "--compact"])
    else:
        dashboard_command = "exec " + shlex.join([launcher_path(), "watch", "--compact"])
    environment = {"CLAIVE_DIR": str(root())}
    try:
        created = subprocess.run(["tmux", "new-session", "-d", "-P", "-F", "#{pane_id}",
                                  "-s", session, "-c", os.getcwd(), codex_command],
                                 check=True, capture_output=True, text=True)
        pane = created.stdout.strip()
        for key, value in environment.items():
            subprocess.run(["tmux", "set-environment", "-t", session, key, value], check=True)
        subprocess.run(["tmux", "set-option", "-t", session, "status", "on"], check=True)
        subprocess.run(["tmux", "set-option", "-t", session, "status-left", "Codex "], check=True)
        subprocess.run(["tmux", "set-option", "-t", session, "status-right-length", "90"], check=True)
        subprocess.run(["tmux", "set-option", "-t", session, "status-interval", "1"], check=True)
        status_command = shlex.join(["env", f"CLAIVE_DIR={root()}", launcher_path(), "status-line"])
        subprocess.run(["tmux", "set-option", "-t", session, "status-right",
                        "#[fg=cyan]#(" + status_command + ")#[default]"], check=True)
        dashboard = subprocess.run(["tmux", "split-window", "-v", "-l", "5", "-P", "-F",
                                    "#{pane_id}", "-t", pane, "-c", os.getcwd(), dashboard_command],
                                   check=True, capture_output=True, text=True).stdout.strip()
        for hook in ("client-attached", "client-resized", "after-resize-window"):
            subprocess.run(["tmux", "set-hook", "-t", session, hook + "[90]",
                            shlex.join(["resize-pane", "-t", dashboard, "-y", "5"])], check=True)
        subprocess.run(["tmux", "select-pane", "-t", pane], check=True)
    except subprocess.CalledProcessError:
        subprocess.run(["tmux", "kill-session", "-t", session], stderr=subprocess.DEVNULL)
        raise
    command = "switch-client" if os.environ.get("TMUX") else "attach-session"
    print(f"Worker view: {session}", flush=True)
    return subprocess.call(["tmux", command, "-t", session])


def parser():
    result = argparse.ArgumentParser(description=__doc__)
    commands = result.add_subparsers(dest="action", required=True)
    for action in ("run", "start", "open"):
        descriptions = {"run": "run one tracked worker turn", "start": "detach one tracked worker turn",
                        "open": "keep a worker available for related follow-up turns"}
        launch = commands.add_parser(action, help=descriptions[action])
        launch.add_argument("--workspace", required=True)
        launch_prompt = launch.add_mutually_exclusive_group(required=True)
        launch_prompt.add_argument("--prompt-file", help="existing absolute prompt file, or '-' to read from stdin")
        launch_prompt.add_argument("--prompt", "-p", help="inline UTF-8 prompt text")
        launch.add_argument("--context-file", action="append", default=[],
                            help="add a bounded UTF-8 context layer to the first prompt (repeatable)")
        launch.add_argument("--label")
        launch.add_argument("--alias", help="bind @NAME to the new worker (must be unused unless --reuse-alias); "
                            "default: a name derived from --label")
        launch.add_argument("--reuse-alias", "--replace-completed-alias", action="store_true", dest="reuse_alias",
                            help="rebind --alias automatically when the prior worker is settled, has no open ASK, and has no unaccepted dirty worktree")
        launch.add_argument("--engine", default=None)
        launch.add_argument("--role")
        launch.add_argument("--team")
        launch.add_argument("--member")
        launch.add_argument("--project-file", help="override the team's project context for this launch")
        duplex = launch.add_mutually_exclusive_group()
        duplex.add_argument("--enable-steering", action="store_true", default=None,
                            help="enable duplex provider transport (default for Pi writers and time-bounded Claude turns)")
        duplex.add_argument("--disable-steering", action="store_true", dest="steering_disabled")
        launch.add_argument("--checks-file", help="absolute JSON required-check manifest for parent verification")
        launch.add_argument("--check", action="append", help="required check as NAME=COMMAND (repeatable)")
        launch.add_argument("--fit-checked", action="store_true", help="skip delegation fit and scope reminders")
        launch.add_argument("--require-changes", action="store_true",
                            help="require a recorded workspace change for verification and acceptance")
        launch.add_argument("--owned-path", action="append", help="workspace-relative allowed path or glob (repeatable)")
        launch.add_argument("--report", action="store_true", help="request a structured claive-report block")
        launch.add_argument("--reasoning-effort", "--effort", help="engine-specific effort; defaults to xhigh (Muse), max (Pi), xhigh (Claude) or xhigh (Codex)")
        launch.add_argument("--max-model-steps", type=int, help="engine step cap, when supported")
        launch.add_argument("--read-only", action="store_true")
        launch.add_argument("--require-read-only", action="store_true",
                            help="require native write prevention; refuse soft read mode")
        isolation = launch.add_mutually_exclusive_group()
        isolation.add_argument("--worktree", action="store_true")
        isolation.add_argument("--worktree-existing", help="resume a lane in its existing absolute worktree path")
        launch.add_argument("--carry-dirty", action="store_true",
                            help="copy uncommitted changes (staged, unstaged, untracked, deletions) into --worktree at HEAD")
        launch.add_argument("--link-deps", action="store_true",
                            help="symlink dependency directories into --worktree (skips pnpm workspace node_modules)")
        launch.add_argument("--worktree-base")
        launch.add_argument("--worktree-setup", help="shell command run once in a new worktree")
        launch.add_argument("--verify-in-worktree", action="store_true",
                            help="run verification checks directly in the worktree (fails on mutations)")
        launch.add_argument("--web", action="store_true",
                            help="request live web search in Codex; accepted by Claude and Muse")
        launch.add_argument("--model")
        launch.add_argument("--set", action="append", default=[], dest="overrides", metavar="YAML",
                            help="temporarily override any config key for this worker (repeatable); "
                                 "value is a YAML or JSON object, e.g. '{engines: {pi: {default_model: x}}}'")
        launch.add_argument("--allow-model", action="append", default=[], metavar="MODEL",
                            help="run a model outside the allowed tier for this worker (repeatable); "
                                 "the permission is recorded on the launch and kept for follow-ups")
        launch.add_argument("--session-id", help="reuse this engine's session ID with the same workspace and policy")
        launch.add_argument("--output-schema")
        launch.add_argument("--no-session-log", action="store_true")
        launch.add_argument("--provider")
        launch.add_argument("--mission", help="link the new worker to a mission")
        launch.add_argument("--session", "--parent-session", dest="parent_session",
                            help="parent session token for scoped inbox and watcher tracking")
        launch.add_argument("--park", action="store_true",
                            help="mark worker as intentionally parked (exempt from Stop-hook orphan block)")
        launch.add_argument("--notify-cmd", help="shell command run when worker events enter the inbox")
        launch.add_argument("--notify-worker", help="reusable @worker or ID woken when this worker settles")
        launch.add_argument("--turn-timeout", "--turn-budget",
                            help="fail a turn that runs longer than SECONDS (positive number)")
        launch.add_argument("--tool-idle-timeout",
                            help="kill silent active tool child processes after SECONDS without output (default 0; disables)")
        launch.add_argument("--stall-timeout", help="stream inactivity limit in seconds (default 180; 0 disables)")
        launch.add_argument("--turn-grace", help="extra wrap-up seconds after the turn budget (default 0)")
        launch.add_argument("--idle-ttl", help="close idle reusable supervisors after SECONDS (default 7200; 0 disables)")
        launch.add_argument("--fallback-models",
                            help="comma-separated fallback models for run/start, and reusable AGY open workers")
        launch.add_argument("--no-fallback", action="store_true",
                            help="disable configured fallback_models for this worker")
        if action == "open":
            launch.add_argument("--detach", action="store_true", help="run the reusable loop in the background")
    fork = commands.add_parser("fork", help="start an independent reusable worker from an idle session")
    fork.add_argument("id", help="idle reusable source worker ID")
    fork.add_argument("--label")
    fork.add_argument("--worktree", action="store_true",
                      help="fork into a new worktree and carry the source checkout's current edits")
    fork_prompt = fork.add_mutually_exclusive_group(required=True)
    fork_prompt.add_argument("--prompt", help="initial prompt text for the fork")
    fork_prompt.add_argument("--prompt-file", help="absolute file containing the initial prompt")
    fork.add_argument("--context-file", action="append", default=[],
                      help="add a bounded UTF-8 context layer to the fork's first prompt (repeatable)")
    monitor = commands.add_parser("monitor", help="manage parent-owned read-only worker monitors")
    monitor_sub = monitor.add_subparsers(dest="monitor_action", required=True)
    monitor_add = monitor_sub.add_parser("add", help="watch a worker workspace with a read-only command")
    monitor_add.add_argument("id", help="open reusable worker ID or alias")
    monitor_add.add_argument("--command", required=True,
                             help="read-only command only; runs with bash -c on the parent host in the worker workspace")
    monitor_add.add_argument("--every", required=True, help="interval from 30s through 24h (for example 5m)")
    monitor_add.add_argument("--label", help="short name shown in change and failure messages")
    monitor_list = monitor_sub.add_parser("list", help="list a worker's monitors")
    monitor_list.add_argument("id", nargs="?", help="worker ID or alias; omit to list all workers")
    monitor_list.add_argument("--json", action="store_true")
    monitor_cancel = monitor_sub.add_parser("cancel", help="stop one monitor by its ID")
    monitor_cancel.add_argument("monitor_id")
    monitor_sub.add_parser("run-due", help="run one pass of all due monitors")
    send = commands.add_parser("send", help="send a parent message, or a peer message through an open channel")
    send.add_argument("id")
    send.add_argument("--mode", choices=("note", "wake", "now"), default="note")
    message = send.add_mutually_exclusive_group(required=True)
    message.add_argument("--message")
    message.add_argument("--message-file")
    send.add_argument("--id", dest="message_id", help="32 lowercase hexadecimal message ID")
    send.add_argument("--at", help="schedule a wake for an ISO-8601 time or +duration such as +30m")
    send.add_argument("--every", help="repeat a scheduled wake at this duration, such as 1h")
    send.add_argument("--json", action="store_true")
    channel = commands.add_parser("channel", help="open a bounded peer channel between workers")
    channel_sub = channel.add_subparsers(dest="channel_action", required=True)
    channel_open = channel_sub.add_parser("open")
    channel_open.add_argument("name")
    channel_open.add_argument("members", nargs="+")
    channel_open.add_argument("--max-messages", type=int, default=20)
    channel_open.add_argument("--max-per-pair", type=int, default=6)
    channel_open.add_argument("--timeout", type=int, default=900)
    channel_open.add_argument("--json", action="store_true")
    channel_show = channel_sub.add_parser("show")
    channel_show.add_argument("name")
    channel_show.add_argument("--json", action="store_true")
    channel_close = channel_sub.add_parser("close")
    channel_close.add_argument("name")
    pi_cmd = commands.add_parser("pi", help="inspect and edit Pi's provider configuration")
    pi_sub = pi_cmd.add_subparsers(dest="pi_action", required=True)
    pi_provider = pi_sub.add_parser("provider", help="list, add, remove or check a Pi provider")
    pi_provider_sub = pi_provider.add_subparsers(dest="pi_provider_action", required=True)
    pi_provider_list = pi_provider_sub.add_parser("list", help="every provider Pi knows, with readiness")
    pi_provider_list.add_argument("--json", action="store_true")
    pi_provider_add = pi_provider_sub.add_parser("add", help="add or replace a provider in models.json")
    pi_provider_add.add_argument("name")
    pi_provider_add.add_argument("--base-url", required=True)
    pi_provider_add.add_argument("--api", required=True,
                                 help="one of " + ", ".join(provider.APIS))
    pi_provider_add.add_argument("--model", action="append", default=[], dest="models",
                                 help="model id this provider serves; repeat the flag")
    pi_provider_add.add_argument("--api-key-env", help="environment variable holding the key")
    pi_provider_add.add_argument("--display-name")
    pi_provider_add.add_argument("--replace", action="store_true")
    pi_provider_remove = pi_provider_sub.add_parser("remove", help="remove a provider from models.json")
    pi_provider_remove.add_argument("name")
    pi_provider_check = pi_provider_sub.add_parser("check", help="report auth readiness and endpoint latency")
    pi_provider_check.add_argument("name")
    pi_provider_check.add_argument("--json", action="store_true")
    engine_cmd = commands.add_parser("engine", help="inspect an engine's effective configuration")
    engine_sub = engine_cmd.add_subparsers(dest="engine_action", required=True)
    engine_config = engine_sub.add_parser("config", help="effective settings and their source")
    engine_config.add_argument("name", nargs="?", help="engine name; omit for every engine")
    engine_config.add_argument("--json", action="store_true")
    models_cmd = commands.add_parser("models", help="the default, allowed and extra model tiers")
    models_cmd.add_argument("name", nargs="?", help="engine name; omit for every engine")
    models_cmd.add_argument("--json", action="store_true")
    config_cmd = commands.add_parser("config", help="inspect, validate or create the claive config file")
    config_sub = config_cmd.add_subparsers(dest="config_action", required=True)
    config_sub.add_parser("path", help="print the active config file")
    config_check = config_sub.add_parser("check", help="parse and validate the config file")
    config_check.add_argument("--json", action="store_true")
    config_show = config_sub.add_parser("show", help="print the active config file")
    config_show.add_argument("--json", action="store_true")
    config_init_cmd = config_sub.add_parser("init", help="write a commented YAML config template")
    config_init_cmd.add_argument("--force", action="store_true")
    config_migrate_cmd = config_sub.add_parser("migrate", help="convert the active config to YAML")
    config_migrate_cmd.add_argument("--force", action="store_true")
    schedule = commands.add_parser("schedule", help="list or cancel scheduled wakes for a worker")
    schedule_commands = schedule.add_subparsers(dest="schedule_action", required=True)
    schedule_list = schedule_commands.add_parser("list", help="list a worker's scheduled wakes")
    schedule_list.add_argument("id")
    schedule_list.add_argument("--json", action="store_true")
    schedule_cancel = schedule_commands.add_parser("cancel", help="cancel one scheduled wake")
    schedule_cancel.add_argument("id")
    schedule_cancel.add_argument("schedule_id")
    schedule_cancel.add_argument("--json", action="store_true")
    ask = commands.add_parser("ask", help="ask a worker a question and wait for its answer")
    ask.add_argument("id")
    message = ask.add_mutually_exclusive_group(required=True)
    message.add_argument("--message")
    message.add_argument("--message-file")
    ask.add_argument("--timeout", type=float, default=120)
    ask.add_argument("--id", dest="message_id", help="32 lowercase hexadecimal message ID")
    ask.add_argument("--schema", help="existing absolute JSON schema file for the reply")
    ask.add_argument("--json", action="store_true")
    reply = commands.add_parser("reply", help="record an answer to a parent's question")
    reply.add_argument("id")
    message = reply.add_mutually_exclusive_group(required=True)
    message.add_argument("--message")
    message.add_argument("--message-file")
    steer = commands.add_parser("steer", help="send input to a running supported provider, distinct from follow-up")
    steer.add_argument("id")
    message = steer.add_mutually_exclusive_group(required=True)
    message.add_argument("--message")
    message.add_argument("--message-file")
    steer.add_argument("--wait", type=float, default=0, help="wait up to SECONDS for a provider acknowledgement")
    steer.add_argument("--json", action="store_true")
    interrupt_tool = commands.add_parser("interrupt-tool", help="kill only active hung tool child processes of a running worker")
    interrupt_tool.add_argument("id")
    it_msg = interrupt_tool.add_mutually_exclusive_group()
    it_msg.add_argument("-m", "--message")
    it_msg.add_argument("--message-file")
    it_wait = interrupt_tool.add_mutually_exclusive_group()
    it_wait.add_argument("--wait", dest="wait", action="store_true", default=True)
    it_wait.add_argument("--no-wait", dest="wait", action="store_false")
    interrupt_tool.add_argument("--timeout", type=float, default=10.0)
    interrupt_tool.add_argument("--json", action="store_true")
    handoff = commands.add_parser("handoff", help="ask a running Claude budget worker for a handoff and a fresh session now")
    handoff.add_argument("id")
    handoff.add_argument("--note", help="text the worker must keep in the handoff")
    handoff.add_argument("--wait", type=float, default=0, help="wait up to SECONDS for a provider acknowledgement")
    handoff.add_argument("--json", action="store_true")
    runtime_cmd = commands.add_parser("runtime", help="report runtime provenance, drift and installed smoke checks")
    runtime_cmd.add_argument("--source-dir", help="source checkout to compare against this runtime")
    runtime_cmd.add_argument("--json", action="store_true")
    mcp_cmd = commands.add_parser("mcp", help="run or check the flat-schema MCP stdio server")
    mcp_cmd.add_argument("--check", action="store_true", help="validate flat tool schemas and print registered tools")
    mcp_cmd.add_argument("--json", action="store_true")
    verifying = commands.add_parser("verify", help="independently verify a settled turn in scratch storage")
    verifying.add_argument("id")
    verifying.add_argument("--check")
    verifying.add_argument("--status", choices=sorted(acceptance.OUTCOMES))
    verifying.add_argument("--reason")
    verifying.add_argument("--environment")
    verifying.add_argument("--verify-in-worktree", dest="in_worktree", action="store_true", default=None,
                           help="run checks directly in the worktree (fails on mutations)")
    decision = commands.add_parser("accept", help="record parent acceptance; never implied by worker completion")
    decision.add_argument("id")
    decision.add_argument("--reject", action="store_true")
    decision.add_argument("--reason")
    decision.add_argument("--exception", help="explicit parent exception for blocked or unrun mandatory checks")
    scope = commands.add_parser("scope", help="explicit parent change to a settled turn's write ownership")
    scope.add_argument("id")
    scope.add_argument("--owned-path", action="append", required=True)
    scope.add_argument("--reason", required=True)
    listing = commands.add_parser("list", help="list active workers and recent results")
    listing.add_argument("--json", action="store_true")
    listing.add_argument("--limit", type=int, help="maximum matching workers, newest first")
    listing.add_argument("--active", action="store_true", help="only starting, running, cancelling, or idle workers")
    worktree = commands.add_parser("worktree", help="list and clean managed worktrees")
    worktree_sub = worktree.add_subparsers(dest="worktree_action", required=True)
    worktree_list = worktree_sub.add_parser("list")
    worktree_list.add_argument("--json", action="store_true")
    worktree_clean = worktree_sub.add_parser("clean")
    worktree_clean.add_argument("id", nargs="?", help="clean only the worktree created by this worker ID or @alias")
    worktree_clean.add_argument("--older-than", help="minimum age (defaults to 24h for a sweep or 0s with an ID)")
    worktree_clean.add_argument("--dry-run", action="store_true")
    worktree_clean.add_argument("--discard-changed", action="store_true")
    worktree_clean.add_argument("--json", action="store_true")
    worktree_apply = worktree_sub.add_parser("apply", help="apply settled worker edits from its worktree back into source")
    worktree_apply.add_argument("id")
    worktree_apply.add_argument("--dry-run", action="store_true")
    worktree_apply.add_argument("--force", action="store_true")
    worktree_apply.add_argument("--json", action="store_true")
    apply_cmd = commands.add_parser("apply", help="apply a settled worker's verified worktree edits back into workspace")
    apply_cmd.add_argument("id")
    apply_cmd.add_argument("--dry-run", action="store_true")
    apply_cmd.add_argument("--force", action="store_true")
    apply_cmd.add_argument("--close", action="store_true", help="close reusable worker or remove settled worktree after clean apply")
    apply_cmd.add_argument("--json", action="store_true")
    prune = commands.add_parser("prune", help="remove old interrupted workers")
    prune_mode = prune.add_mutually_exclusive_group(required=True)
    prune_mode.add_argument("--interrupted", action="store_true")
    prune_mode.add_argument("--idle-older-than", help="close reusable supervisors idle for a duration such as 2h")
    prune.add_argument("--older-than", default="24h")
    prune.add_argument("--dry-run", action="store_true")
    prune.add_argument("--json", action="store_true")
    cleanup = commands.add_parser("cleanup", help="close old idle reusable supervisors without deleting history")
    cleanup.add_argument("--idle-older-than", default="2h")
    cleanup.add_argument("--dry-run", action="store_true")
    cleanup.add_argument("--json", action="store_true")
    alias = commands.add_parser("alias", help="give workers persistent names, referenced as @name")
    alias_sub = alias.add_subparsers(dest="alias_action", required=True)
    alias_set = alias_sub.add_parser("set", help="bind a name to an existing worker")
    alias_set.add_argument("name")
    alias_set.add_argument("id")
    alias_set.add_argument("--replace", action="store_true", help="explicitly replace an existing binding")
    alias_set.add_argument("--reuse-alias", "--replace-completed-alias", action="store_true", dest="reuse_alias",
                           help="rebind safely only when prior worker is settled and accepted")
    alias_list = alias_sub.add_parser("list", help="show bindings and current worker status")
    alias_list.add_argument("--json", action="store_true")
    alias_sub.add_parser("remove", help="remove a binding; keep its worker and history").add_argument("name")
    team_cmd = commands.add_parser("team", help="show configured launch teams and member aliases")
    team_sub = team_cmd.add_subparsers(dest="team_action", required=True)
    team_list = team_sub.add_parser("list")
    team_list.add_argument("--json", action="store_true")
    team_show = team_sub.add_parser("show")
    team_show.add_argument("name")
    team_show.add_argument("--json", action="store_true")
    team_status = team_sub.add_parser("status", help="summarize configured members and current worker outcomes")
    team_status.add_argument("name")
    team_status.add_argument("--json", action="store_true")
    conversation = commands.add_parser("conversation", help="bounded exchanges between existing workers")
    conversation_sub = conversation.add_subparsers(dest="conversation_action", required=True)
    conversation_start = conversation_sub.add_parser("start")
    conversation_start.add_argument("workers", nargs="+")
    topic = conversation_start.add_mutually_exclusive_group(required=True)
    topic.add_argument("--message")
    topic.add_argument("--message-file")
    conversation_start.add_argument("--rounds", type=int, default=2, help="rounds of replies per participant (1..8; default 2)")
    conversation_start.add_argument("--timeout", default="300", help="total scheduling/wait budget in seconds (default 300)")
    conversation_start.add_argument("--json", action="store_true")
    conversation_show = conversation_sub.add_parser("show")
    conversation_show.add_argument("id")
    conversation_show.add_argument("--json", action="store_true")
    for action in ("show", "logs", "cancel", "close", "usage"):
        command = commands.add_parser(action, aliases=["status"] if action == "show" else [])
        command.add_argument("id", nargs="?" if action == "usage" else None)
        if action in {"show", "usage"}:
            command.add_argument("--json", action="store_true")
        if action == "usage":
            command.add_argument("--all", action="store_true", dest="all_workers",
                                 help="sum every worker with retained usage")
            command.add_argument("--since", type=parse_hours, metavar="HOURS",
                                 help="only workers active in the last HOURS, such as 12h or 24h")
        if action == "logs":
            command.add_argument("--stderr", action="store_true")
            command.add_argument("--lines", type=int, default=20)
        if action == "close":
            command.add_argument("--keep-worktree", action="store_true",
                                 help="retain the worktree after closing for interactive resume")
    resume = commands.add_parser("resume", help="open a retained Codex worker session in your terminal")
    resume.add_argument("id")
    resume.add_argument("--print", action="store_true", help="print the native Codex command without running it")
    peek = commands.add_parser("peek", help="read a worker's recent steps without interrupting it")
    peek.add_argument("id")
    peek.add_argument("--steps", type=int, default=5)
    peek.add_argument("--start", type=int, help="first step number to show (pages forward)")
    peek.add_argument("--json", action="store_true")
    peek.add_argument("--structured", action="store_true",
                      help="with --json, include provider-ID-paired actions and narrative milestones")
    waiting = commands.add_parser("wait")
    waiting.add_argument("--verify", action="store_true",
                         help="run independent checks after successful local worker settlement (never accept)")
    waiting.add_argument("id", nargs="*")
    wait_mode = waiting.add_mutually_exclusive_group()
    wait_mode.add_argument("--any", action="store_true", help="return as soon as any listed worker settles")
    wait_mode.add_argument("--all", action="store_true", dest="all_workers",
                           help="wait until every listed worker settles (short-circuits early on ASK or failure)")
    waiting.add_argument("--no-fail-fast", action="store_true",
                         help="with --all, wait for remaining workers even after a worker fails")
    waiting.add_argument("--timeout", type=float)
    waiting.add_argument("--heartbeat", "--preview-after", dest="heartbeat", type=float, metavar="SECONDS",
                         help="wake early after SECONDS (exit 125) with a live progress preview if still running")
    waiting.add_argument("--persistent", action="store_true",
                         help="stream repeated --heartbeat previews to stderr and keep waiting")
    waiting.add_argument("--inbox", metavar="CONSUMER", help="also return on new inbox events for CONSUMER")
    waiting.add_argument("--session", "--parent-session", dest="parent_session", metavar="SESSION",
                         help="return on new wake events scoped to parent SESSION")
    waiting.add_argument("--since-seq", type=int, metavar="SEQ",
                         help="return on wake events with monotonic seq > SEQ")
    waiting.add_argument("--json", action="store_true", help="print one JSON object with the event that ended the wait")
    waiting.set_defaults(wait_parser=waiting)
    inbox_cmd = commands.add_parser("inbox", help="show turn and batch events since the consumer cursor")
    inbox_cmd.add_argument("--consumer", default=None)
    inbox_cmd.add_argument("--session", "--parent-session", dest="parent_session", metavar="SESSION",
                           help="read unread events scoped to parent SESSION")
    inbox_cmd.add_argument("--mission", help="filter events by mission ID")
    inbox_cmd.add_argument("--since-seq", type=int, metavar="SEQ",
                           help="stateless read of events with monotonic seq > SEQ")
    inbox_cmd.add_argument("--wake-only", action="store_true",
                           help="exclude silent progress events such as automatic budget handoffs")
    inbox_cmd.add_argument("--peek", action="store_true")
    inbox_cmd.add_argument("--json", action="store_true")
    park_cmd = commands.add_parser("park", help="mark or unmark a worker as intentionally parked")
    park_cmd.add_argument("id")
    park_cmd.add_argument("--unpark", action="store_true", help="clear parked flag")
    park_cmd.add_argument("--reason", help="optional reason note")
    park_cmd.add_argument("--json", action="store_true")
    hook_cmd = commands.add_parser("hook", help="zero-LLM lifecycle hooks for parent harnesses")
    hook_cmd.add_argument("hook_event", choices=("pre-turn", "post-tool", "stop", "status"))
    hook_cmd.add_argument("--session", "--parent-session", dest="parent_session",
                          help="parent session token (auto-detected from harness env when omitted)")
    hook_cmd.add_argument("--harness", choices=("generic", "claude", "agy", "codex", "pi", "opencode"),
                          help="parent harness kind (auto-detected when omitted)")
    hook_cmd.add_argument("--mode", choices=("block", "warn"), default="block",
                          help="stop-hook enforcement mode (default: block)")
    hook_cmd.add_argument("--peek", action="store_true", help="do not advance inbox cursor on pre-turn/post-tool")
    hook_cmd.add_argument("--all-sessions", action="store_true", help="inspect workers across all parent sessions")
    hook_cmd.add_argument("--agy-hook", action="store_true", help="emit Antigravity PreInvocation injectSteps JSON envelope")
    hook_cmd.add_argument("--json", action="store_true")
    notif_cmd = commands.add_parser("notifications", help="list recent push notification delivery receipts")
    notif_cmd.add_argument("--limit", type=int, default=50)
    notif_cmd.add_argument("--json", action="store_true")
    batch_cmd = commands.add_parser("batch", help="run multi-worker plans")
    batch_sub = batch_cmd.add_subparsers(dest="batch_action", required=True)
    batch_validate = batch_sub.add_parser("validate")
    batch_validate.add_argument("plan")
    batch_start = batch_sub.add_parser("start")
    batch_start.add_argument("plan")
    batch_start.add_argument("--json", action="store_true")
    batch_status = batch_sub.add_parser("status")
    batch_status.add_argument("id")
    batch_status.add_argument("--json", action="store_true")
    batch_wait = batch_sub.add_parser("wait")
    batch_wait.add_argument("id")
    batch_wait.add_argument("--timeout", type=float)
    batch_cancel = batch_sub.add_parser("cancel")
    batch_cancel.add_argument("id")
    batch_retry = batch_sub.add_parser("retry")
    batch_retry.add_argument("id")
    batch_list = batch_sub.add_parser("list")
    batch_list.add_argument("--json", action="store_true")
    mission_cmd = commands.add_parser("mission", help="track goals across workers and batches")
    mission_sub = mission_cmd.add_subparsers(dest="mission_action", required=True)
    mission_new = mission_sub.add_parser("new")
    mission_new.add_argument("--title", required=True)
    mission_goal = mission_new.add_mutually_exclusive_group(required=True)
    mission_goal.add_argument("--goal")
    mission_goal.add_argument("--goal-file")
    mission_note = mission_sub.add_parser("note")
    mission_note.add_argument("id")
    mission_note.add_argument("text")
    mission_link = mission_sub.add_parser("link")
    mission_link.add_argument("id")
    mission_target = mission_link.add_mutually_exclusive_group(required=True)
    mission_target.add_argument("--worker")
    mission_target.add_argument("--batch")
    mission_target.add_argument("--run")
    mission_show = mission_sub.add_parser("show")
    mission_show.add_argument("id")
    mission_show.add_argument("--json", action="store_true")
    mission_list = mission_sub.add_parser("list")
    mission_list.add_argument("--all", dest="all_missions", action="store_true")
    mission_list.add_argument("--json", action="store_true")
    mission_close = mission_sub.add_parser("close")
    mission_close.add_argument("id")
    goal_cmd = commands.add_parser("goal", help="durable goal queue worked by claive serve")
    goal_sub = goal_cmd.add_subparsers(dest="goal_action", required=True)
    goal_add = goal_sub.add_parser("add", help="queue a goal; read-only unless --write")
    goal_add.add_argument("--title", required=True)
    goal_add.add_argument("--prompt-file", required=True)
    goal_add.add_argument("--workspace", required=True)
    goal_add.add_argument("--role")
    goal_add.add_argument("--engine")
    goal_add.add_argument("--model")
    goal_add.add_argument("--write", action="store_true", help="let the worker edit the workspace")
    goal_add.add_argument("--budget", help="wall-clock budget: seconds, or 30m / 2h (default 2h)")
    goal_add.add_argument("--max-attempts", type=int, help="attempts before the goal fails (default 3)")
    goal_list = goal_sub.add_parser("list")
    goal_list.add_argument("--all", action="store_true", dest="all_goals", help="include finished goals")
    goal_list.add_argument("--json", action="store_true")
    goal_show = goal_sub.add_parser("show")
    goal_show.add_argument("id")
    goal_show.add_argument("--json", action="store_true")
    goal_answer = goal_sub.add_parser("answer", help="answer a parked goal's question")
    goal_answer.add_argument("id")
    goal_answer.add_argument("--message", required=True)
    for name in ("cancel", "retry"):
        goal_sub.add_parser(name).add_argument("id")
    serve_cmd = commands.add_parser("serve", help="work the goal queue in the foreground (for systemd)")
    serve_mode = serve_cmd.add_mutually_exclusive_group()
    serve_mode.add_argument("--stop", action="store_true", help="set the stop switch and return")
    serve_mode.add_argument("--resume", action="store_true", help="clear the stop switch and return")
    serve_mode.add_argument("--status", action="store_true", help="print serve, stop switch and queue state")
    serve_mode.add_argument("--once", action="store_true", help="run one pass and exit")
    serve_cmd.add_argument("--interval", type=float, default=5.0, help="seconds between passes (default 5)")
    serve_cmd.add_argument("--max-parallel", type=int, default=1, help="goals run at once (default 1)")
    followup = commands.add_parser("followup", help="submit related work to an existing reusable worker")
    followup.add_argument("id")
    followup_prompt = followup.add_mutually_exclusive_group(required=True)
    followup_prompt.add_argument("--prompt-file", help="existing absolute prompt file, or '-' to read from stdin")
    followup_prompt.add_argument("--prompt", "-p", help="inline UTF-8 prompt text")
    followup.add_argument("--label")
    followup.add_argument("--reasoning-effort", "--effort", help="override this turn; otherwise use worker policy")
    followup.add_argument("--max-model-steps", type=int, help="override this turn's step cap")
    effort = commands.add_parser("effort", help="change a reusable worker's default effort for future turns")
    effort.add_argument("id")
    effort.add_argument("--reasoning-effort", "--effort", required=True)
    effort.add_argument("--max-model-steps", type=int)
    watch = commands.add_parser("watch", help="live dashboard; Ctrl-C stops the view, not workers")
    watch.add_argument("--interval", type=float, default=1.0)
    watch.add_argument("--once", action="store_true")
    watch.add_argument("--no-color", action="store_true")
    watch.add_argument("--compact", action="store_true", help="at most five lines; one row per worker")
    watch.add_argument("--tui", action="store_true", help="launch the Ratatui terminal dashboard (claive-tui)")
    watch.add_argument("--triage", action="store_true", help="with --tui, start in exception-only triage mode")
    watch.add_argument("--session", help="with --tui, scope to a specific parent session")
    watch.add_argument("--workspace", help="with --tui, filter to a workspace path")
    watch.add_argument("--focus", help="with --tui, focus a worker ID or @alias on open")
    watch.add_argument("--all", action="store_true", help="with --tui, show all sessions")
    watch.add_argument("--actions", action="store_true", help="with --tui, enable interactive operator actions")
    dash = commands.add_parser("dash", help="Ratatui terminal triage dashboard (claive-tui)")
    dash.add_argument("--compact", action="store_true", help="five-row passive tmux pane layout")
    dash.add_argument("--triage", action="store_true", help="show only actionable workers (ASK, UNWATCHED, LOST, FAIL, REVIEW)")
    dash.add_argument("--session", help="scope to a specific parent session")
    dash.add_argument("--workspace", help="filter to a workspace path")
    dash.add_argument("--focus", help="focus a worker ID or @alias on open")
    dash.add_argument("--all", action="store_true", help="show workers across all parent sessions")
    dash.add_argument("--actions", action="store_true", help="enable interactive operator actions (answer/send/steer/park/verify/apply/cancel/close)")
    dash.add_argument("--read-only", action="store_true", help="enforce read-only mode (overrides --actions)")
    commands.add_parser("status-line", help="one-line summary for tmux or shell status bars")
    engines_cmd = commands.add_parser("engines", help="list each engine's user policy, defaults and steering support")
    engines_cmd.add_argument("--json", action="store_true")
    examined = commands.add_parser("doctor", help="read-only health check; launches a model only with --live")
    examined.add_argument("--json", action="store_true")
    examined.add_argument("--live", action="store_true",
                          help="also send one tiny read-only Pi turn (no session) and time it")
    answer = commands.add_parser("answer", help="answer a reusable worker waiting for a parent decision")
    answer.add_argument("id")
    message = answer.add_mutually_exclusive_group(required=True)
    message.add_argument("--message")
    message.add_argument("--message-file")
    answer.add_argument("--expected-turn", type=int, help="refuse if the worker's current turn does not match")
    answer.add_argument("--expected-question-hash", help="refuse if SHA-256 of needs_parent.question does not match this hex prefix (>=8 chars)")
    answer.add_argument("--idempotency-key", help="optional caller key to prevent duplicate answer queueing")
    tmux = commands.add_parser("tmux", help="open Codex with a live worker pane and status bar")
    tmux.add_argument("codex_args", nargs=argparse.REMAINDER)
    tel = commands.add_parser("telemetry", help="inspect compact local telemetry logs (summary, tail, path, clear)")
    tel_sub = tel.add_subparsers(dest="telemetry_action")
    tel_sum = tel_sub.add_parser("summary", help="summarize turns, model reliability, and top failure signatures")
    tel_sum.add_argument("--days", type=float, help="limit to the last N days")
    tel_sum.add_argument("--engine", help="filter by engine name")
    tel_sum.add_argument("--json", action="store_true")
    tel_tail = tel_sub.add_parser("tail", help="show recent telemetry events")
    tel_tail.add_argument("-n", "--lines", type=int, default=20, help="number of recent events (default 20)")
    tel_tail.add_argument("--days", type=float, help="limit to the last N days")
    tel_tail.add_argument("--engine", help="filter by engine name")
    tel_tail.add_argument("--event", choices=("turn", "fallback", "account_failover", "cli_error"), help="filter by event type")
    tel_tail.add_argument("--failures", action="store_true", help="only failed turns, fallbacks, and CLI errors")
    tel_tail.add_argument("--json", action="store_true")
    tel_sub.add_parser("path", help="print telemetry log file path and size")
    tel_sub.add_parser("clear", help="delete local telemetry log files")
    tel.add_argument("--days", type=float, help="limit summary to the last N days")
    tel.add_argument("--engine", help="filter summary by engine name")
    tel.add_argument("--json", action="store_true")
    from claivelib.runtime import HOST_COMMANDS
    for name in HOST_COMMANDS:
        target = commands.choices[name]
        selector = target.add_mutually_exclusive_group()
        selector.add_argument("--host", help="execute on local or an SSH alias listed in CLAIVE_HOSTS")
        if name in {"list", "wait"}:
            selector.add_argument("--all-hosts", action="store_true",
                                  help="list configured registries or wait for explicit host:worker IDs")
    return result


def run_budget_gate():
    """PreToolUse hook of a budget-mode Claude worker. An error allows the call."""
    from claivelib import budget
    try:
        sys.stdout.write(budget.gate_output(job_path(os.environ["CLAIVE_WORKER_ID"]), sys.stdin.read()))
    except Exception as error:  # A gate failure must not stop the worker's tool calls.
        print(f"claive budget gate: {error}", file=sys.stderr)
    return 0


def main(launcher=None):
    if launcher is not None:
        set_launcher_path(launcher)
    if len(sys.argv) == 3 and sys.argv[1] == "_supervise":
        return run_supervisor(sys.argv[2], reusable=False)
    if len(sys.argv) == 3 and sys.argv[1] == "_reusable":
        return run_supervisor(sys.argv[2], reusable=True)
    if len(sys.argv) == 3 and sys.argv[1] == "_reusable_idle":
        return run_supervisor(sys.argv[2], reusable=True, resume_idle=True)
    if len(sys.argv) == 2 and sys.argv[1] == "_budget_gate":
        return run_budget_gate()
    if len(sys.argv) == 3 and sys.argv[1] == "_batch":
        from claivelib import batch as batch_mod
        return batch_mod.runner(sys.argv[2])
    if sys.argv[1:] == ["_host"]:
        from claivelib import hosts
        return hosts.serve()
    args = parser().parse_args()
    if args.action == "status":
        args.action = "show"
    if getattr(args, "host", None) is not None or getattr(args, "all_hosts", False):
        if args.action == "wait" and args.verify:
            raise ValueError("wait --verify requires local workers without host routing")
        import asyncio
        from claivelib import hosts
        return asyncio.run(hosts.route(args, sys.argv[1:]))
    return dispatch(args)


def dispatch(args):
    overrides = getattr(args, "overrides", None) or []
    if overrides:
        try:
            config.set_overrides(*[config.parse_override(text) for text in overrides])
        except ValueError as error:
            raise ValueError(f"--set: {error}") from error
        print(f"Config overrides (this worker only): {json.dumps(config.overrides(), sort_keys=True)}",
              file=sys.stderr)
    if args.action == "monitor" and args.monitor_action in {"add", "cancel", "run-due"}:
        check_nested()
    if args.action == "monitor" and args.monitor_action in {"add", "list"} and args.id:
        args.id = job_path(args.id).name
    # Resolve once per command so a concurrent rebind cannot redirect later reads
    # or writes in the same operation. Persisted links and output keep canonical IDs.
    worker_actions = {"show", "logs", "cancel", "close", "resume", "usage", "followup", "effort", "answer", "verify", "accept", "scope", "steer", "interrupt-tool", "send", "peek", "ask", "schedule", "fork", "handoff"}
    if args.action in worker_actions and args.id and (args.id.startswith("@") or not re.fullmatch(r"[0-9a-f]{12}", args.id)):
        args.id = job_path(args.id).name
    elif args.action == "worktree" and getattr(args, "worktree_action", None) == "apply" and args.id:
        args.id = job_path(args.id).name
    elif args.action == "wait":
        args.id = [job_path(value).name if value.startswith("@") or not re.fullmatch(r"[0-9a-f]{12}", value)
                   else value for value in args.id]
    if args.action in {"followup", "effort", "fork", "steer", "ask", "handoff"}:
        try:
            stored = json.loads((job_path(args.id) / "state.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            stored = {}
        if isinstance(stored, dict) and stored.get("config_overrides"):
            config.set_overrides(stored["config_overrides"])
    if args.action in {"run", "start", "open"}:
        check_nested()
        from claivelib import aliases
        reuse_alias = bool(getattr(args, "reuse_alias", False))
        if args.alias:
            aliases.validate_name(args.alias)
            existing_binding = aliases.binding(args.alias)
            if existing_binding:
                if reuse_alias:
                    ok, reason = aliases.can_reuse_worker(existing_binding["id"])
                    if not ok:
                        raise ValueError(f"@{args.alias} cannot be auto-rebound: {reason}")
                else:
                    raise ValueError(f"@{args.alias} already names a worker; pick another --alias or pass --reuse-alias")
        path, state = create_job(args)
        if state.get("team"):
            from claivelib import teams
            teams.bind_worker(state["team"], state["id"])
        print(f"Worker {state['id']} | {clean(state['label'])} | {path}", flush=True)
        try:
            if args.alias and reuse_alias:
                import io
                aliases.update(args.alias, state["id"], reuse_completed=True, output=io.StringIO())
                bound = args.alias
            else:
                base = args.alias or aliases.slug(args.label)
                bound = aliases.assign(base, state["id"], suffix=not args.alias) if base else None
        except ValueError as error:
            print(f"warning: no alias set: {error}", file=sys.stderr, flush=True)
        else:
            if bound:
                print(f"Alias: @{bound}", flush=True)
        from claivelib import advice
        prompt_size = Path(state["prompt_file"]).stat().st_size if Path(state["prompt_file"]).is_file() else 0
        for note in advice.launch_notes(state, prompt_size):
            print(note, file=sys.stderr, flush=True)
        if args.action == "open" and getattr(args, "detach", False):
            spawn_supervisor(path, state, "_reusable")
            print(f"Wait: claive wait {state['id']} --heartbeat 600 --persistent\nFollow-up: claive followup {state['id']} --prompt-file ...\n"
                  f"Answer: claive answer {state['id']} --message ...\nClose: claive close {state['id']}")
            return 0
        if args.action in {"run", "open"}:
            code = run_supervisor(state["id"], reusable=args.action == "open")
            report(load(path))
            return code
        spawn_supervisor(path, state, "_supervise")
        print(f"Wait:    claive wait {state['id']} --heartbeat 600 --persistent\nInspect: claive show {state['id']}\nCancel:  claive cancel {state['id']}")
        return 0
    if args.action == "fork":
        check_nested()
        path, state = create_fork(args)
        print(f"Worker {state['id']} | {clean(state['label'])} | {path}", flush=True)
        from claivelib import advice
        prompt_size = (len(args.prompt.encode("utf-8")) if args.prompt is not None
                       else Path(args.prompt_file).stat().st_size)
        for note in advice.launch_notes(state, prompt_size):
            print(note, file=sys.stderr, flush=True)
        spawn_supervisor(path, state, "_reusable")
        print(f"Wait: claive wait {state['id']}\nFollow-up: claive followup {state['id']} --prompt-file ...\n"
              f"Answer: claive answer {state['id']} --message ...\nClose: claive close {state['id']}")
        return 0
    if args.action == "monitor":
        from claivelib import monitor_runner
        if args.monitor_action == "add":
            item = monitor_runner.add(args.id, args.command, args.every, args.label)
            print(f"Monitor {item['id']} added to worker {item['worker_id']} ({item['interval_seconds']}s)")
            return 0
        if args.monitor_action == "list":
            rows = (monitor_runner.list_for(args.id) if args.id else monitor_runner.list_all())
            if args.json:
                print(json.dumps(rows, indent=2))
            elif not rows:
                print("No monitors")
            else:
                for item in rows:
                    print(f"{item['id']} worker={item['worker_id']} every={item['interval_seconds']}s "
                          f"{clean(item.get('label') or '')}: {clean(item.get('command') or '')}")
            return 0
        if args.monitor_action == "cancel":
            monitor_id = monitor_runner.cancel(args.monitor_id)
            print(f"Monitor {monitor_id} cancelled")
            return 0
        result = run_due_monitors()
        print("Monitors checked: {checked}, changes: {changed}, failures: {failed}, skipped: {skipped}".format(**result))
        return 0
    if args.action == "conversation":
        from claivelib import conversation
        if args.conversation_action == "start":
            return conversation.start(args.workers, args.message, args.message_file,
                                      args.rounds, args.timeout, args.json)
        return conversation.show(args.id, args.json)
    elif args.action == "channel":
        check_nested()
        from claivelib import channels
        if args.channel_action == "open":
            record = channels.open_channel(args.name, args.members, args.max_messages,
                                           args.max_per_pair, args.timeout)
            if args.json:
                print(json.dumps(record, indent=2))
            else:
                print(f"Opened channel {record['name']} for {', '.join(record['members'])}")
            return 0
        if args.channel_action == "show":
            record, channel_summary = channels.show_channel(args.name)
            if args.json:
                output = dict(record)
                if channel_summary is not None:
                    output["summary"] = channel_summary
                print(json.dumps(output, indent=2))
            else:
                counts = record.get("counts", {})
                line = f"Channel {record['name']}: {record['status']}; {counts.get('total', 0)} messages"
                if record.get("status") == "open":
                    from claivelib.wakes import format_time
                    line += f"; deadline {format_time(record['deadline'])}"
                else:
                    line += f"; reason {record.get('close_reason')}"
                print(line)
            return 0
        record, channel_summary = channels.close_channel(args.name)
        print(f"Closed channel {record['name']}: {channel_summary['close_reason']}; "
              f"{channel_summary['counts']['total']} messages; {channel_summary['duration']:.1f}s")
        return 0
    elif args.action == "worktree":
        return worktree_command(args.worktree_action, getattr(args, "older_than", None),
                                getattr(args, "dry_run", False), getattr(args, "discard_changed", False), args.json,
                                job_id=getattr(args, "id", None), force=getattr(args, "force", False))
    elif args.action == "apply":
        return worktree_apply_command(args.id, dry_run=args.dry_run, force=args.force,
                                      json_output=args.json, close_after=args.close)
    elif args.action == "prune":
        if args.idle_older_than:
            from claivelib import idle_sessions
            return idle_sessions.cleanup(args.idle_older_than, args.dry_run, args.json)
        return prune_interrupted(args.older_than, args.dry_run, args.json)
    elif args.action == "cleanup":
        from claivelib import idle_sessions
        return idle_sessions.cleanup(args.idle_older_than, args.dry_run, args.json)
    elif args.action == "alias":
        from claivelib import aliases
        if args.alias_action == "set":
            return aliases.update(args.name, args.id, args.replace, reuse_completed=getattr(args, "reuse_alias", False))
        if args.alias_action == "remove":
            return aliases.update(args.name)
        return aliases.listing(args.json)
    elif args.action == "team":
        from claivelib import teams
        if args.team_action == "list":
            return teams.listing(args.json)
        if args.team_action == "status":
            from claivelib.team_status import team_status
            return team_status(args.name, args.json)
        return teams.show(args.name, args.json)
    elif args.action == "list":
        if args.limit is not None and args.limit < 1:
            raise ValueError("--limit must be positive")
        records = jobs(limit=None if args.limit is not None else 20)
        if args.active:
            records = [record for record in records if is_active_record(record)]
        if args.limit is not None:
            records = sorted(records, key=lambda record: record.get("started_at", 0), reverse=True)[:args.limit]
        print(json.dumps(records, indent=2) if args.json else render(records, sys.stdout.isatty()))
    elif args.action == "status-line":
        print(summary(jobs()))
    elif args.action == "dash":
        return run_dash(args, replace=True)
    elif args.action == "watch":
        if getattr(args, "tui", False):
            return run_dash(args, replace=True)
        if args.interval < 0.2:
            raise ValueError("--interval must be at least 0.2 seconds")
        while True:
            if sys.stdout.isatty() and not args.once:
                print("\033[H\033[2J", end="")
            tty = sys.stdout.isatty()
            size = terminal_size()
            color = tty and not args.no_color
            if args.compact:
                view = compact_view(jobs(), color, size.columns, min(5, size.lines))
            else:
                view = render(jobs(), color, size.lines if tty else None)
            # A newline after the last pane row would scroll the summary away.
            print(view, end="" if tty and not args.once else "\n", flush=True)
            if args.once:
                break
            time.sleep(args.interval)
    elif args.action == "show":
        path = job_path(args.id)
        state = load(path)
        state["read_mode"] = read_mode(state)
        from claivelib import peek
        try:
            engine = get_engine(state.get("engine", DEFAULT_ENGINE))
        except ValueError:
            state["intent"] = None
        else:
            state["intent"] = peek.latest_intent(path, engine, human_output=not args.json)
            if engine.name == "codex":
                state["codex_permissions"] = engine.permission_diagnostics(state)
        if state["evidence"]["acceptance"]["status"] == "accepted":
            state["evidence"]["freshness"] = acceptance.check_freshness(path, state, state["evidence"])
        if state.get("reusable"):
            state["next_turn_defaults"] = load_policy(path, state)
        print(json.dumps(state, indent=2)) if args.json else report(state)
    elif args.action == "resume":
        return resume_codex_worker(load(job_path(args.id)), args.print)
    elif args.action == "peek":
        from claivelib import peek
        return peek.show(args.id, args.steps, args.json, args.start, structured=args.structured)
    elif args.action == "steer":
        check_nested()
        path = job_path(args.id)
        if args.message_file:
            filename = Path(args.message_file)
            if not filename.is_absolute() or not filename.is_file():
                raise ValueError("--message-file must be an existing absolute file")
            message = filename.read_text()
        else:
            message = args.message
        if not 0 <= args.wait <= 3600:
            raise ValueError("--wait must be between 0 and 3600 seconds")
        return _report_steer(path, steering.submit(path, message), args)
    elif args.action == "interrupt-tool":
        check_nested()
        path = job_path(args.id)
        state = load(path)
        if state["status"] != "running" or state.get("terminal") or not state.get("worker_pid"):
            raise ValueError("interrupt-tool requires an actively running worker")
        if args.message_file:
            filename = Path(args.message_file)
            if not filename.is_absolute() or not filename.is_file():
                raise ValueError("--message-file must be an existing absolute file")
            message = filename.read_text(encoding="utf-8")
        else:
            message = args.message
        if message is not None and not launch_config(state).get("steering"):
            raise ValueError("worker was not launched with --enable-steering; --message requires steering")
        if not 0 <= args.timeout <= 3600:
            raise ValueError("--timeout must be between 0 and 3600 seconds")
        req_id = uuid.uuid4().hex
        req_dir = path / "interrupt-tool" / "requests"
        req_dir.mkdir(parents=True, exist_ok=True)
        save(req_dir / f"{time.time_ns():020}-{req_id}.json",
             {"id": req_id, "message": message, "requested_at": time.time()})
        receipt_path = path / "interrupt-tool" / "receipts" / f"{req_id}.json"
        receipt = None
        if args.wait:
            deadline = time.monotonic() + args.timeout
            while time.monotonic() < deadline:
                if receipt_path.is_file():
                    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
                    break
                cur = load(path)
                if cur["status"] != "running" or cur.get("terminal"):
                    break
                time.sleep(0.05)
        payload = receipt if receipt is not None else {
            "id": req_id,
            "status": "pending" if args.wait else "queued",
            "killed_pids": [],
        }
        if args.json:
            print(json.dumps(payload, indent=2))
        elif receipt is not None:
            killed = receipt.get("killed_pids") or []
            print(f"Interrupted tool children for {args.id}: {killed or 'none active'}"
                  + (" (steered)" if receipt.get("steered") else ""))
        else:
            print(f"interrupt-tool request {req_id} {payload['status']} for {args.id}")
        return 0
    elif args.action == "mcp":
        from claivelib import mcp_server
        return mcp_server.main_from_args(check=args.check, json_output=args.json)
    elif args.action == "handoff":
        check_nested()
        path = job_path(args.id)
        state = load(path)
        if state.get("engine") != "claude" or not isinstance(launch_config(state).get("budget"), dict):
            raise ValueError("claive handoff needs a Claude worker launched with budget mode")
        if not 0 <= args.wait <= 3600:
            raise ValueError("--wait must be between 0 and 3600 seconds")
        from claivelib import budget
        message = budget.manual_message(state.get("context_tokens", 0), args.note)
        return _report_steer(path, steering.submit(path, message, source="budget"), args)
    elif args.action in {"send", "ask"}:
        path = job_path(args.id)
        worker_sender = os.environ.get("CLAIVE_WORKER_ID")
        if worker_sender == path.name:
            raise ValueError("a worker cannot message itself; put the note in your own answer")
        peer_send = False
        if worker_sender and args.action == "send":
            try:
                job_path(worker_sender)
            except ValueError:
                check_nested("workers cannot send messages to workers; report to the parent in your final answer")
            peer_send = True
        if peer_send:
            if args.mode not in {"note", "wake"} or args.at is not None or args.every is not None:
                raise ValueError("workers can send only note or wake to a peer")
        else:
            check_nested("workers cannot send messages to workers; report to the parent in your final answer")
        if args.action == "ask":
            from claivelib import ask_schema, asking
            asking.validate_timeout(args.timeout)
            schema = ask_schema.load_schema(args.schema) if args.schema else None
        if args.message_file:
            filename = Path(args.message_file)
            if not filename.is_absolute() or not filename.is_file():
                raise ValueError("--message-file must be an existing absolute file")
            message_text = filename.read_text()
        else:
            message_text = args.message
        if args.action == "ask":
            record, code, notice = asking.ask(path, message_text, args.timeout, args.message_id,
                                              schema=schema)
            if args.json:
                output = dict(record)
                if code and notice:
                    output["error"] = notice
                print(json.dumps(output, indent=2))
            else:
                print(notice)
            return code
        if peer_send:
            from claivelib import channels
            receipt, duplicate = channels.send_peer(path, message_text, args.mode, args.message_id)
            output = dict(receipt)
            if duplicate:
                output.update(duplicate=True, notice="duplicate: original receipt returned")
            print(json.dumps(output, indent=2) if args.json else
                  ("duplicate: original receipt returned\n" + json.dumps(receipt, indent=2) if duplicate else
                   f"Message {receipt['id']}: {receipt['result']}"))
            return 0
        if args.at is not None or args.every is not None:
            if args.at is None:
                raise ValueError("--every requires --at")
            if args.mode == "now":
                raise ValueError("--at cannot be combined with --mode now")
            from claivelib import wakes
            record = wakes.create(path, message_text, args.at, args.every, args.message_id)
            if args.json:
                print(json.dumps(record, indent=2))
            else:
                repeat = f"; every {wakes.format_duration(record['every'])}" if record["every"] else ""
                print(f"Scheduled wake {record['id']} for {wakes.format_time(record['next_at'])}{repeat}")
            return 0
        from claivelib import messaging
        receipt, duplicate = messaging.send(path, message_text, args.mode, args.message_id)
        output = dict(receipt)
        if duplicate:
            output.update(duplicate=True, notice="duplicate: original receipt returned")
        print(json.dumps(output, indent=2) if args.json else
              ("duplicate: original receipt returned\n" + json.dumps(receipt, indent=2) if duplicate else
               f"Message {receipt['id']}: {receipt['result']}"))
        return 0
    elif args.action == "schedule":
        from claivelib import wakes
        path = job_path(args.id)
        if args.schedule_action == "list":
            schedules = wakes.list_schedules(path)
            if args.json:
                print(json.dumps(schedules, indent=2))
            elif not schedules:
                print("No scheduled wakes.")
            else:
                for item in schedules:
                    repeat = f"; every {wakes.format_duration(item['every'])}" if item.get("every") else ""
                    print(f"{item['id']} {item['status']} at {wakes.format_time(item['next_at'])}"
                          f"{repeat}: {item['message']}")
            return 0
        record = wakes.cancel(path, args.schedule_id)
        print(json.dumps(record, indent=2) if args.json else f"Cancelled scheduled wake {record['id']}.")
        return 0
    elif args.action == "runtime":
        from claivelib import runtime
        drift = runtime.check_drift(args.source_dir)
        smoke = runtime.smoke_check()
        result = dict(provenance=runtime.load_provenance(), drift=drift, smoke=smoke, capabilities=runtime.capabilities())
        if args.json:
            print(json.dumps(result, indent=2))
        else:
            print("Runtime: " + str(runtime.package_dir()))
            provenance = result["provenance"] or {}
            print(f"Provenance: {provenance.get('source_revision', 'unknown')} from "
                  f"{provenance.get('source_dir', 'unknown')} at {provenance.get('installed_at', 'unknown')}")
            print("Drift: " + drift["status"] + " — " + drift["detail"])
            print("Smoke: " + smoke["detail"])
            print(f"Host protocol {runtime.HOST_PROTOCOL} | persistent wait | required changes")
        return 2 if not drift["ok"] or not smoke["ok"] else 3 if drift["status"] == "unknown" else 0
    elif args.action in {"verify", "accept", "scope"}:
        check_nested()  # Workers cannot attest to or accept their own work.
        path = job_path(args.id)
        state = load(path)
        if args.action == "verify":
            value = acceptance.verify(path, state, args.check, args.status, args.reason, args.environment,
                                      in_worktree=args.in_worktree)
            print(json.dumps(value, indent=2))
            return 0 if value["status"] == "passed" else 2
        if args.action == "scope":
            acceptance.scope(path, state, args.owned_path, args.reason)
            print("Scope change recorded; acceptance pending")
        else:
            print(json.dumps(acceptance.decide(path, state, args.reject, args.reason, args.exception), indent=2))
    elif args.action == "usage":
        if args.all_workers:
            if args.id:
                raise ValueError("pass a worker ID or --all, not both")
            return usage_all_report(args.since, args.json)
        if not args.id:
            raise ValueError("pass a worker ID or --all")
        state = load(job_path(args.id))
        usage = get_engine(state.get("engine", DEFAULT_ENGINE)).session_usage(state)
        from claivelib.usage import recent_usage
        usage["recent"] = recent_usage(usage.get("calls", []))
        if args.json:
            print(json.dumps(usage, indent=2))
        elif usage.get("granularity") == "attempt":
            total = usage["totals"]
            print(f"Session usage: {len(usage['aggregates'])} attempt aggregates | model calls unknown | "
                  f"{total.get('input_tokens', 'unknown')} input | {total.get('output_tokens', 'unknown')} output")
            turn = usage["turn"]
            cache_suffix = (f" | {turn['native_cache_read_tokens']} cache_read"
                            if "native_cache_read_tokens" in turn else "")
            print(f"Turn {turn['index']}: {turn.get('input_tokens', 'unknown')} input | "
                  f"{turn.get('output_tokens', 'unknown')} output{cache_suffix} | "
                  f"{'complete' if turn['complete'] else 'incomplete'} usage; cache ratio unknown")
            if not usage["usage_complete"]:
                print("Session totals are incomplete; missing usage is unknown.")
            print("Provider counters across retained attempts; not context size or an invoice.")
        elif not usage["model_calls"]:
            print("No provider token usage recorded; cache hits are unknown.")
        else:
            total = usage["totals"]
            cw = total.get("cache_write_tokens")
            cw_suffix = f" | {cw} cache write" if isinstance(cw, int) and cw > 0 else ""
            print(f"Session usage: {usage['model_calls']} model calls | "
                  f"{total.get('input_tokens', 'unknown')} input | "
                  f"{total.get('cached_tokens', 'unknown')} cached{cw_suffix} | "
                  f"{total.get('output_tokens', 'unknown')} output")
            if usage["cache_hit_ratio"] is not None:
                print(f"Reported input served from cache: {usage['cache_hit_ratio']:.1%}")
            recent = usage["recent"]
            from claivelib import advice
            note = advice.heavy_call_note(usage.get("calls", []))
            if note:
                print(note)
            print(f"Latest call input: {recent['input_tokens']} | cache: {recent['cache_percent']} | "
                  f"input growth: {recent['growth_tokens']} tokens ({recent['trend']})")
            print("Provider counters across retained session; not context size or an invoice. Cache reuse does not prove context efficiency.")
    elif args.action == "logs":
        if args.lines < 1:
            raise ValueError("--lines must be positive")
        from collections import deque
        log = job_path(args.id) / ("stderr.log" if args.stderr else "events.jsonl")
        if not log.exists():
            print("No log output yet.")
        else:
            from claivelib import messaging
            with log.open(errors="replace") as stream:
                for line in deque(stream, maxlen=args.lines):
                    line = messaging.human_log_line(line, args.stderr)
                    sys.stdout.write(strip_controls(line) if args.stderr else line)
    elif args.action == "wait":
        ids = args.id
        if args.verify:
            from claivelib import wait_verify
            wait_verify.validate_wait_options(
                ids=ids, inbox=args.inbox, parent_session=args.parent_session,
                since_seq=args.since_seq, any_mode=args.any, all_workers=args.all_workers,
            )
        from claivelib import inbox as inbox_mod, watchers
        eff_session = inbox_mod.resolve_parent_session(args.parent_session) if args.parent_session is not None else None
        eff_consumer = args.inbox
        if eff_consumer is not None:
            inbox_mod.check_consumer(eff_consumer)
        elif eff_session is not None and args.since_seq is None:
            eff_consumer = inbox_mod.session_consumer(eff_session)
        if args.since_seq is not None and args.since_seq < 0:
            raise ValueError("--since-seq must be >= 0")
        if not ids and eff_consumer is None and args.since_seq is None:
            args.wait_parser.error("the following arguments are required: id (or --inbox, --session, or --since-seq)")
        if len(ids) > 1 and not args.any and not args.all_workers:
            raise ValueError("use --any or --all to wait for several workers")
        if args.timeout is not None and args.timeout <= 0:
            raise ValueError("--timeout must be > 0")
        if args.persistent and args.heartbeat is None:
            raise ValueError("--persistent requires --heartbeat SECONDS")
        if args.heartbeat is not None and (args.heartbeat <= 0 or not math.isfinite(args.heartbeat)):
            raise ValueError("--heartbeat must be finite and > 0")
        paths = [job_path(job_id) for job_id in ids]
        canonical_ids = [p.name for p in paths]
        if args.verify:
            wait_verify.validate_wait_targets(canonical_ids)
        watch_session = eff_session or inbox_mod.resolve_parent_session()
        start = time.monotonic()
        next_heartbeat = args.heartbeat

        def _wait_targets():
            # Explicit ids win; otherwise scan unsettled, unparked workers in the resolved session.
            if ids:
                return list(zip(ids, paths))
            scope = eff_session if eff_session is not None else watch_session
            if scope is None:
                return []
            targets = []
            for st in jobs(limit=None):
                if st["settled"] or st.get("parked"):
                    continue
                if st.get("parent_session") != scope:
                    continue
                wid = st.get("id")
                if wid:
                    targets.append((wid, root() / wid))
            return targets

        with watchers.watching(worker_ids=canonical_ids, inbox_consumer=eff_consumer,
                               parent_session=watch_session, timeout=args.timeout):
            with watchers.FsWatcher([root(), root() / "inbox.jsonl", *paths]) as fs_watcher:
                while True:
                    if args.all_workers and ids:
                        settled_rows = []
                        pending_ids = []
                        for job_id, path in zip(ids, paths):
                            state = load(path)
                            if state["settled"]:
                                settled_rows.append((job_id, path, state, outcome_code(state)))
                            else:
                                pending_ids.append(job_id)
                        early_ask = next((row for row in settled_rows if row[3] == 3), None)
                        early_fail = None if args.no_fail_fast else next((row for row in settled_rows if row[3] not in (0, 3)), None)
                        early = early_ask or early_fail
                        if early is not None or not pending_ids:
                            if early is not None:
                                final_code = early[3]
                                trigger_id = early[0]
                            elif any(row[3] == 3 for row in settled_rows):
                                final_code = 3
                                trigger_id = next(row[0] for row in settled_rows if row[3] == 3)
                            elif any(row[3] != 0 for row in settled_rows):
                                final_row = next(row for row in settled_rows if row[3] != 0)
                                final_code = final_row[3]
                                trigger_id = final_row[0]
                            else:
                                final_code = 0
                                trigger_id = settled_rows[-1][0]
                            extra = {}
                            if args.verify and final_code == 0 and not pending_ids:
                                summary_result, fresh = wait_verify.verify_targets(
                                    [(jid, p, st) for jid, p, st, _ in settled_rows],
                                    pending_ids=pending_ids, wait_code=final_code)
                                settled_rows = [(jid, p, fresh.get(p.name, st), c)
                                                for jid, p, st, c in settled_rows]
                                final_code = summary_result["code"]
                                extra["verification"] = summary_result
                                print(wait_verify.format_text(summary_result, all_workers=True),
                                      file=sys.stderr if args.json else sys.stdout)
                            if args.json:
                                with contextlib.redirect_stdout(sys.stderr):
                                    for _jid, _p, st, _c in settled_rows:
                                        report(st)
                                workers_out = [
                                    {
                                        "id": st["id"],
                                        "requested_id": jid,
                                        "status": st.get("status"),
                                        "code": c,
                                        "digest": inbox_mod.build_digest(
                                            {"id": st["id"], "status": st.get("status"), "code": c,
                                             "needs_parent": st.get("needs_parent"), "label": st.get("label", "")},
                                            state=st,
                                        ),
                                    }
                                    for jid, _p, st, c in settled_rows
                                ]
                                print(json.dumps({
                                    "event": "workers",
                                    "worker": trigger_id,
                                    "workers": workers_out,
                                    "pending_workers": pending_ids,
                                    **extra,
                                    "code": final_code,
                                    "inbox_events": [],
                                }, indent=2))
                                return final_code
                            for idx, (_jid, _p, st, _c) in enumerate(settled_rows):
                                if idx > 0:
                                    print("---")
                                report(st)
                            if pending_ids:
                                print(f"Short-circuited early; still running: {' '.join(pending_ids)}")
                            return final_code
                    else:
                        for job_id, path in zip(ids, paths):
                            state = load(path)
                            if state["settled"]:
                                code = outcome_code(state)
                                extra = {}
                                if args.verify and code == 0:
                                    result, fresh = wait_verify.verify_targets(
                                        [(job_id, path, state)], pending_ids=[], wait_code=code)
                                    state = fresh.get(path.name, state)
                                    code = result["code"]
                                    extra["verification"] = result
                                    print(wait_verify.format_text(result),
                                          file=sys.stderr if args.json else sys.stdout)
                                if args.json:
                                    # The human report goes to stderr so stdout stays one JSON object.
                                    with contextlib.redirect_stdout(sys.stderr):
                                        report(state)
                                    return _wait_result("worker", job_id, code, **extra)
                                report(state)
                                return code
                    if args.since_seq is not None and eff_consumer is None:
                        if inbox_mod.has_since(args.since_seq, parent_session=eff_session, wake_only=True):
                            events = inbox_mod.read_since(args.since_seq, parent_session=eff_session, wake_only=True)
                            if events:
                                return _wait_inbox(events, args.json)
                    elif eff_consumer is not None and inbox_mod.has_unread(
                            eff_consumer, parent_session=eff_session, since_seq=args.since_seq, wake_only=True):
                        events = inbox_mod.read_new(
                            eff_consumer, parent_session=eff_session, since_seq=args.since_seq, wake_only=True)
                        if events:
                            return _wait_inbox(events, args.json)
                    elapsed = time.monotonic() - start
                    if args.heartbeat is not None and elapsed >= next_heartbeat and (args.timeout is None or elapsed < args.timeout):
                        from claivelib import status_file
                        previews = []
                        still_running = []
                        for job_id, p in _wait_targets():
                            st = load(p)
                            if not st["settled"]:
                                still_running.append(job_id)
                                preview = status_file.read_or_build(p, st)
                                previews.append(preview)
                        if args.persistent:
                            if still_running:
                                print(f"Progress after {elapsed:g}s:", file=sys.stderr)
                                for preview in previews:
                                    print("  " + status_file.format_preview(preview), file=sys.stderr, flush=True)
                            next_heartbeat = elapsed + args.heartbeat
                        elif not ids and not still_running:
                            # Nothing to preview yet; keep waiting for inbox/wake events.
                            next_heartbeat = elapsed + args.heartbeat
                        else:
                            if args.json:
                                return _wait_result(
                                    "heartbeat",
                                    still_running[0] if len(still_running) == 1 else None,
                                    125,
                                    elapsed_s=round(elapsed, 2),
                                    still_running=still_running,
                                    previews=previews,
                                )
                            print(f"Progress preview after {'%g' % args.heartbeat}s (still running: {' '.join(still_running) or 'none'}):")
                            for preview in previews:
                                print("  " + status_file.format_preview(preview))
                            if still_running:
                                parts = ["claive", "wait", *ids]
                                if args.all_workers:
                                    parts.append("--all")
                                    if args.no_fail_fast:
                                        parts.append("--no-fail-fast")
                                elif args.any:
                                    parts.append("--any")
                                if eff_session is not None:
                                    parts.extend(["--session", eff_session])
                                if args.inbox is not None:
                                    parts.extend(["--inbox", args.inbox])
                                if args.since_seq is not None:
                                    parts.extend(["--since-seq", str(args.since_seq)])
                                parts.extend(["--heartbeat", '%g' % args.heartbeat])
                                if args.timeout is not None:
                                    parts.extend(["--timeout", '%g' % args.timeout])
                                print(f"Re-arm wait: {shlex.join(parts)}")
                            return 125
                    if args.timeout is not None and elapsed >= args.timeout:
                        from claivelib import status_file
                        timeout_targets = _wait_targets()
                        running_summaries = []
                        for job_id, p in timeout_targets:
                            st = load(p)
                            if not st["settled"]:
                                running_summaries.append((job_id, status_file.read_or_build(p, st)))
                        if args.json:
                            extra_timeout = {}
                            if running_summaries:
                                extra_timeout = {
                                    "still_running": [jid for jid, _ in running_summaries],
                                    "previews": [s for _, s in running_summaries],
                                }
                            return _wait_result("timeout", None, 124, **extra_timeout)
                        if ids or running_summaries:
                            still_running = [jid for jid, _ in running_summaries] or list(ids)
                            print(f"Timed out after {'%g' % args.timeout}s; still running: {' '.join(still_running)}")
                            for _jid, preview in running_summaries:
                                print("  " + status_file.format_preview(preview))
                        elif args.since_seq is not None and eff_consumer is None:
                            print(f"Timed out after {'%g' % args.timeout}s; no new inbox events since seq {args.since_seq}")
                        else:
                            print(f"Timed out after {'%g' % args.timeout}s; no new inbox events for {eff_consumer}")
                        from claivelib import advice
                        for job_id, path in timeout_targets:
                            state = load(path)
                            try:
                                calls = get_engine(state.get("engine", DEFAULT_ENGINE)).session_usage(state).get("calls", [])
                            except Exception:  # a reminder must never break the wait
                                continue
                            note = advice.heavy_call_note(calls)
                            if note:
                                print(f"{job_id}: {note}")
                        return 124
                    next_wake = 0.25
                    if args.timeout is not None:
                        next_wake = min(next_wake, max(0.01, args.timeout - elapsed))
                    if args.heartbeat is not None:
                        next_wake = min(next_wake, max(0.01, next_heartbeat - elapsed))
                    fs_watcher.wait(next_wake)
    elif args.action == "followup":
        path = job_path(args.id)
        from claivelib import messaging, turns
        fu_prompt_file = args.prompt_file
        if getattr(args, "prompt", None) is not None or fu_prompt_file == "-":
            fu_text = args.prompt if getattr(args, "prompt", None) is not None else sys.stdin.read()
            if not isinstance(fu_text, str) or not fu_text.strip():
                raise ValueError("follow-up prompt must not be empty")
            generated = path / f"followup-{time.time_ns()}.md"
            messaging._write_text(generated, fu_text)
            fu_prompt_file = str(generated)
        _request_id, state = turns.queue(path, fu_prompt_file, args.label,
                                         args.reasoning_effort, args.max_model_steps)
        print(f"Follow-up queued for {args.id} in session {worker_session_id(state)}")
    elif args.action == "effort":
        path = job_path(args.id)
        state = load(path)
        if not state.get("reusable") or state["status"] not in ACTIVE or (path / "close.request").exists():
            raise ValueError("worker is not available for policy changes")
        if args.max_model_steps is not None and args.max_model_steps < 1:
            raise ValueError("--max-model-steps must be positive")
        policy = load_policy(path, state)
        validate_turn(state.get("engine", DEFAULT_ENGINE), turn_request(
            state, reasoning_effort=args.reasoning_effort,
            max_model_steps=args.max_model_steps if args.max_model_steps is not None else policy["max_model_steps"],
        ))
        policy["reasoning_effort"] = args.reasoning_effort
        if args.max_model_steps is not None:
            policy["max_model_steps"] = args.max_model_steps
        # An explicit command is a model-scoped override. Do not overwrite a
        # concurrently running supervisor's state to change next-turn defaults.
        if isinstance(state.get("turn_policy"), dict):
            policy["override_for_model"] = state.get("model")
        save(path / "policy.json", policy)
        print(f"Worker {args.id}: default effort {args.reasoning_effort} for future turns; current request unchanged.")
    elif args.action == "close":
        path = job_path(args.id)
        state = load(path)
        if state.get("phase") == "idle ttl closed":
            state["phase"] = "session closed"
            save(path / "state.json", state)
            print(f"Worker {args.id} closed; durable session retained.")
            return 0
        if not state.get("reusable") or state["status"] not in ACTIVE:
            print(f"Worker is already {state['status']} or is not reusable.")
            return 0
        close_request = path / "close.request"
        if args.keep_worktree or not close_request.exists():
            save(close_request, {"requested_at": time.time(), "keep_worktree": args.keep_worktree})
        print(f"Worker {args.id} will close after its assigned turns; history is retained.")
    elif args.action == "cancel":
        path = job_path(args.id)
        state = load(path)
        if state["status"] == "interrupted":
            worker = state.get("worker_pid")
            if worker and identity(worker) == state.get("worker_identity"):
                procgroup.terminate_tree(worker, grace=0.2, cgroup_dir=state.get("worker_cgroup"))
                state.update(status="cancelled", ended_at=time.time(), phase="cancelled",
                             error="orphaned worker stopped after supervisor interruption")
                save(path / "state.json", state)
                print(f"Orphaned worker {args.id} stopped.")
                return 0
            raise ValueError("worker interrupted; no matching live process to cancel")
        if state["status"] not in ACTIVE:
            print(f"Worker is already {state['status']}.")
            return 0
        pid = state.get("supervisor_pid")
        if not pid:
            try:
                spawn = json.loads((path / "spawn.json").read_text())
                spawned_pid, spawned_identity = spawn["pid"], spawn["identity"]
            except (OSError, ValueError, KeyError, TypeError):
                spawned_pid, spawned_identity = None, None
            if (isinstance(spawned_pid, int) and spawned_pid > 0 and spawned_identity
                    and identity(spawned_pid) == spawned_identity):
                save(path / "cancel.request", {"requested_at": time.time()})
                try:
                    os.killpg(spawned_pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
                print(f"Cancellation requested for {args.id}. Check with claive wait {args.id}.")
                return 0
            for _attempt in range(20):
                time.sleep(0.1)
                state = load(path)
                pid = state.get("supervisor_pid")
                if pid or state["status"] not in ACTIVE:
                    break
        if not pid or identity(pid) != state.get("supervisor_identity"):
            raise ValueError("no matching live supervisor; no signal sent")
        save(path / "cancel.request", {"requested_at": time.time()})
        os.kill(pid, signal.SIGTERM)
        print(f"Cancellation requested for {args.id}. Check with claive wait {args.id}.")
    elif args.action == "engines":
        return engines_report(args.json)
    elif args.action == "doctor":
        return doctor(args.json, args.live)
    elif args.action == "reply":
        from claivelib import asking
        worker_id = os.environ.get("CLAIVE_WORKER_ID")
        if not worker_id:
            raise ValueError("claive reply works only inside a worker turn")
        path = job_path(worker_id)
        if args.message_file:
            filename = Path(args.message_file)
            if not filename.is_absolute() or not filename.is_file():
                raise ValueError("--message-file must be an existing absolute file")
            message_text = filename.read_text()
        else:
            message_text = args.message
        asking.reply(path, args.id, message_text)
        print(f"Reply recorded for {args.id}")
        return 0
    elif args.action == "answer":
        import fcntl
        path = job_path(args.id)
        if args.message is not None:
            decision = args.message
        else:
            prompt = Path(args.message_file)
            if not prompt.is_absolute() or not prompt.is_file() or not prompt.stat().st_size:
                raise ValueError("--message-file must be an existing nonempty absolute file")
            decision = prompt.read_text()
        lock_fd = os.open(path / ".answer.lock", os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            with os.fdopen(lock_fd, "w") as lock_stream:
                fcntl.flock(lock_stream, fcntl.LOCK_EX)
                state = load(path)
                if (not state.get("reusable") or state["status"] not in ACTIVE
                        or (path / "close.request").exists() or not state.get("needs_parent")):
                    raise ValueError("worker is not waiting for a parent decision")
                current_turn = state.get("turn", 1)
                expected_turn = getattr(args, "expected_turn", None)
                if expected_turn is not None and current_turn != expected_turn:
                    raise ValueError(
                        f"worker turn changed (expected {expected_turn}, actual {current_turn})"
                    )
                question = state.get("needs_parent", {}).get("question", "")
                expected_hash = getattr(args, "expected_question_hash", None)
                if expected_hash is not None:
                    norm = str(expected_hash).strip().lower()
                    if len(norm) < 8 or not re.fullmatch(r"[0-9a-f]+", norm):
                        raise ValueError("--expected-question-hash must be at least 8 lowercase hex characters")
                    actual_hash = hashlib.sha256(question.encode("utf-8")).hexdigest()
                    if not actual_hash.startswith(norm):
                        raise ValueError(
                            f"worker question changed (expected hash {norm}, actual {actual_hash[:len(norm)]})"
                        )
                idem_key = getattr(args, "idempotency_key", None)
                req_dir = path / "requests"
                if req_dir.is_dir():
                    for existing_req in sorted(req_dir.glob("*.json")):
                        try:
                            existing = json.loads(existing_req.read_text(encoding="utf-8"))
                        except (OSError, ValueError):
                            continue
                        if not isinstance(existing, dict):
                            continue
                        if existing.get("answer_for_turn") == current_turn:
                            raise ValueError(f"answer already queued for turn {current_turn}")
                        if idem_key and existing.get("idempotency_key") == idem_key:
                            raise ValueError(f"answer already queued for idempotency key '{idem_key}'")
                answer_file = path / f"answer-{time.time_ns()}.md"
                answer_file.write_text(f"Parent question was:\n{question}\n\nParent decision:\n{decision}\n\n"
                                       "Continue the assignment with this decision.\n")
                policy = load_policy(path, state)
                validate_turn(state.get("engine", DEFAULT_ENGINE), turn_request(
                    state, prompt_file=str(answer_file),
                    reasoning_effort=policy["reasoning_effort"], max_model_steps=policy["max_model_steps"],
                ))
                request = f"{time.time_ns():020}-{uuid.uuid4().hex}.json"
                req_payload = dict(
                    prompt_file=str(answer_file),
                    label=None,
                    reasoning_effort=None,
                    max_model_steps=None,
                    answer_for_turn=current_turn,
                )
                if idem_key:
                    req_payload["idempotency_key"] = idem_key
                save(req_dir / request, req_payload)
        except Exception:
            raise
        print(f"Answer queued for {args.id}")
    elif args.action == "tmux":
        return tmux_view(args.codex_args)
    elif args.action == "inbox":
        from claivelib import inbox as inbox_mod
        eff_session = inbox_mod.resolve_parent_session(args.parent_session) if args.parent_session is not None else None
        if args.since_seq is not None and args.consumer is None:
            events = inbox_mod.read_since(
                args.since_seq,
                parent_session=eff_session,
                mission=args.mission,
                wake_only=bool(args.wake_only),
            )
        else:
            consumer = args.consumer or (inbox_mod.session_consumer(eff_session) if eff_session else "default")
            events = inbox_mod.read_new(
                consumer,
                peek=args.peek,
                parent_session=eff_session,
                mission=args.mission,
                since_seq=args.since_seq,
                wake_only=bool(args.wake_only),
            )
        print(json.dumps(events, indent=2) if args.json else strip_controls(inbox_mod.format_text(events)))
    elif args.action == "park":
        from claivelib import status_file
        path = job_path(args.id)
        parked = not bool(args.unpark)
        reason = str(args.reason).strip()[:300] if args.reason else None
        if parked:
            save(path / "parked.json", {"parked": True, "reason": reason, "at": time.time()})
        else:
            (path / "parked.json").unlink(missing_ok=True)
        state = json.loads((path / "state.json").read_text(encoding="utf-8"))
        state["parked"] = parked
        if reason:
            state["park_reason"] = reason
        elif args.unpark:
            state.pop("park_reason", None)
        save(path / "state.json", state)
        status_file.write(path, load(path))
        if args.json:
            print(json.dumps({"id": state["id"], "parked": parked, "reason": state.get("park_reason")}, indent=2))
        else:
            verb = "Parked" if parked else "Unparked"
            print(f"{verb} worker {state['id']}")
    elif args.action == "hook":
        from claivelib import hooks as hooks_mod
        stdin_text = None
        if args.hook_event in {"pre-turn", "post-tool", "stop"} and not sys.stdin.isatty():
            try:
                import select as _select
                if _select.select([sys.stdin], [], [], 0.02)[0]:
                    stdin_text = sys.stdin.read(65536)
            except Exception:
                stdin_text = None
        if args.hook_event == "pre-turn":
            code, out = hooks_mod.run_pre_turn(session=args.parent_session, harness=args.harness,
                                               peek=args.peek, as_json=args.json, stdin_payload=stdin_text,
                                               agy_hook=args.agy_hook)
        elif args.hook_event == "post-tool":
            code, out = hooks_mod.run_post_tool(session=args.parent_session, harness=args.harness,
                                                peek=args.peek, as_json=args.json, stdin_payload=stdin_text,
                                                agy_hook=args.agy_hook)
        elif args.hook_event == "stop":
            code, out = hooks_mod.run_stop(session=args.parent_session, harness=args.harness,
                                           mode=args.mode, as_json=args.json, all_sessions=args.all_sessions,
                                           stdin_payload=stdin_text)
        else:
            code, out = hooks_mod.run_status(session=args.parent_session, harness=args.harness,
                                             as_json=args.json, all_sessions=args.all_sessions)
        if out:
            # Plain-text exit 2 hooks in Claude Code / Codex feed stderr back to the model.
            stream = sys.stderr if (code == 2 and not args.json) else sys.stdout
            print(out, file=stream)
        return code
    elif args.action == "notifications":
        from claivelib import notifications as notif_mod
        if args.limit < 0:
            raise ValueError("--limit must be >= 0")
        receipts = notif_mod.list_receipts(limit=args.limit)
        if args.json:
            print(json.dumps(receipts, indent=2))
        elif not receipts:
            print("No notification receipts")
        else:
            for item in receipts:
                err = f" ({item['error']})" if item.get("error") else ""
                print(f"{item.get('at', '')} | {item.get('sink')} [{item.get('kind')}] | "
                      f"{item.get('event_type')} {item.get('event_id')} -> {item.get('status')}{err}")
    elif args.action == "batch":
        from claivelib import batch as batch_mod
        if args.batch_action == "validate":
            return batch_mod.cmd_validate(args.plan)
        if args.batch_action == "start":
            return batch_mod.cmd_start(args.plan, json_output=args.json)
        if args.batch_action == "status":
            return batch_mod.cmd_status(args.id, json_output=args.json)
        if args.batch_action == "wait":
            return batch_mod.cmd_wait(args.id, timeout=args.timeout)
        if args.batch_action == "cancel":
            return batch_mod.cmd_cancel(args.id)
        if args.batch_action == "retry":
            return batch_mod.cmd_retry(args.id)
        if args.batch_action == "list":
            return batch_mod.cmd_list(json_output=args.json)
    elif args.action == "goal":
        from claivelib import serve as serve_mod
        if args.goal_action == "add":
            return serve_mod.cmd_add(args)
        if args.goal_action == "list":
            return serve_mod.cmd_list(args.json, args.all_goals)
        if args.goal_action == "show":
            return serve_mod.cmd_show(args.id, args.json)
        if args.goal_action == "answer":
            return serve_mod.cmd_answer(args.id, args.message)
        if args.goal_action == "cancel":
            return serve_mod.cmd_cancel(args.id)
        if args.goal_action == "retry":
            return serve_mod.cmd_retry(args.id)
    elif args.action == "pi":
        if args.pi_provider_action in {"add", "remove"}:
            check_nested()
        if args.pi_provider_action == "list":
            return pi_provider_list(args.json)
        if args.pi_provider_action == "add":
            return pi_provider_add(args)
        if args.pi_provider_action == "remove":
            return pi_provider_remove(args)
        if args.pi_provider_action == "check":
            return pi_provider_check(args.name, args.json)
    elif args.action == "engine":
        if args.engine_action == "config":
            return engine_config_report(args.name, args.json)
    elif args.action == "models":
        return models_report(args.name, args.json)
    elif args.action == "config":
        if args.config_action == "path":
            return config_path_report()
        if args.config_action == "check":
            return config_check_report(args.json)
        if args.config_action == "show":
            return config_show_report(args.json)
        if args.config_action == "init":
            return config_init(args.force)
        if args.config_action == "migrate":
            return config_migrate(args.force)
    elif args.action == "serve":
        from claivelib import serve as serve_mod
        return serve_mod.cmd_serve(args)
    elif args.action == "mission":
        from claivelib import mission as mission_mod
        if args.mission_action == "new":
            return mission_mod.cmd_new(args.title, goal=args.goal, goal_file=args.goal_file)
        if args.mission_action == "note":
            return mission_mod.cmd_note(args.id, args.text)
        if args.mission_action == "link":
            return mission_mod.cmd_link(args.id, worker=args.worker, batch=args.batch, run=args.run)
        if args.mission_action == "show":
            return mission_mod.cmd_show(args.id, json_output=args.json)
        if args.mission_action == "list":
            return mission_mod.cmd_list(all_missions=args.all_missions, json_output=args.json)
        if args.mission_action == "close":
            return mission_mod.cmd_close(args.id)
    elif args.action == "telemetry":
        from claivelib import telemetry
        sub = getattr(args, "telemetry_action", None) or "summary"
        if sub == "path":
            cur = telemetry.telemetry_path(create=False)
            arch = telemetry.archive_path(create=False)
            cur_sz = cur.stat().st_size if cur.is_file() else 0
            arch_sz = arch.stat().st_size if arch.is_file() else 0
            print(f"{cur} ({cur_sz} B)" + (f" | archive: {arch} ({arch_sz} B)" if arch_sz else ""))
            return 0
        if sub == "clear":
            removed = telemetry.clear()
            print(f"Cleared {len(removed)} telemetry file(s)." if removed else "No telemetry files to clear.")
            return 0
        if sub == "tail":
            if args.lines < 1:
                raise ValueError("--lines must be positive")
            events = telemetry.read_events(
                since_days=args.days,
                engine=args.engine,
                event_type=args.event,
                failures_only=args.failures,
            )[-args.lines:]
            if args.json:
                print(json.dumps(events, indent=2))
            elif not events:
                print("No matching telemetry events.")
            else:
                for item in events:
                    print(telemetry.format_tail_line(item))
            return 0
        events = telemetry.read_events(since_days=args.days, engine=args.engine)
        tel_summary = telemetry.summarize(events)
        print(json.dumps(tel_summary, indent=2) if args.json else telemetry.format_summary(tel_summary))
        return 0
    return 0


def entrypoint(launcher):
    os.umask(0o077)
    try:
        return main(launcher)
    except KeyboardInterrupt:
        return 130
    except (ValueError, OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        try:
            from claivelib import telemetry
            action = next((arg for arg in sys.argv[1:] if not arg.startswith("-")), "unknown")
            telemetry.record_cli_error(action, error)
        except Exception:
            pass
        print(f"claive: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(entrypoint(Path(sys.argv[0]).resolve()))
