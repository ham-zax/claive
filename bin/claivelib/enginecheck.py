"""`claive engine check`: does the installed Claude Code or Codex still fit Claive's adapter?

The free part compares what the adapter sends with what the CLI declares. The commands are the
adapter's own build_command output, so there is no second list of flags to maintain. --live also
runs one small real worker through the normal launch path and checks the events it produced.
"""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import time

from claivelib import accounts, capabilities, config
from claivelib.engine import TurnRequest
from claivelib.engines import get_engine

CHECKED = tuple(capabilities.PROBES)
SESSION = "00000000-0000-4000-8000-000000000000"


def _sent_flags(name, engine, model, binary):
    """{subcommand: flags} over the launch shapes the adapter can build."""
    shapes = ({}, {"read_only": True}, {"web": True}, {"steering": True}, {"schema": True},
              {"session_logging": False, "session_id": None}, {"fork_session_id": SESSION}, {"resume": True})
    sent = {}
    with tempfile.TemporaryDirectory(prefix="claive-engine-check-") as directory:
        base = Path(directory)
        prompt = base / "prompt.md"
        prompt.write_text("check\n")
        schema = base / "schema.json"
        schema.write_text("{}")
        (base / f"rollout-check-{SESSION}.jsonl").write_text("")
        for shape in shapes:
            shape = dict(shape)
            if shape.pop("schema", False):
                if name == "codex":
                    continue  # refused by the adapter
                shape["output_schema"] = str(schema)
            resume = shape.pop("resume", False)
            session = SESSION if name == "claude" or resume else None
            values = dict(binary=binary, workspace=directory, prompt_file=str(prompt), session_id=session,
                          provider=config.engine_setting(name, "provider", engine.defaults()["provider"]),
                          model=model, reasoning_effort=next(iter((config.supported_models(name, engine) or {})[model]), None), max_model_steps=None,
                          read_only=False, web=False, output_schema=None, session_logging=True, isolation={},
                          session_dir=directory)
            values.update(shape)
            command = engine.build_command(TurnRequest(**values))
            if command[0] != binary:
                continue  # Codex steering, forks and resumes speak the App Server protocol, not flags
            options = command[1:command.index("--")] if "--" in command else command[1:]
            subcommand = ""
            if name == "codex":
                subcommand = "exec resume" if options[1] == "resume" else "exec"
            sent.setdefault(subcommand, set()).update(
                item.split("=", 1)[0] for item in options if re.match(r"--?[A-Za-z]", item))
        if name == "claude":
            sent[""].update({"--effort", "--resume"})  # effort is optional; a resume needs a real transcript
    return sent


# What codex_appserver.py sends, by schema type. codex_account() also uses the two account methods.
APP_SERVER_PARAMS = {
    "ThreadStartParams": {"cwd", "model", "modelProvider", "sandbox", "approvalPolicy", "config", "ephemeral"},
    "ThreadResumeParams": {"threadId", "cwd", "model", "modelProvider", "sandbox", "approvalPolicy", "config"},
    "ThreadForkParams": {"threadId", "cwd", "model", "modelProvider", "sandbox", "approvalPolicy", "config"},
    "TurnStartParams": {"threadId", "input", "model", "effort", "serviceTier"},
    "TurnSteerParams": {"threadId", "expectedTurnId", "input"},
}


def _app_server_problems(binary):
    """Fields Claive sends that the installed App Server's own schema no longer has."""
    with tempfile.TemporaryDirectory(prefix="claive-codex-schema-") as directory:
        try:
            subprocess.run([binary, "app-server", "generate-json-schema", "--out", directory], check=True,
                           capture_output=True, timeout=30, stdin=subprocess.DEVNULL)
            schemas = {name: json.loads(next(Path(directory).rglob(f"{name}.json")).read_text())
                       for name in APP_SERVER_PARAMS}
        except (OSError, ValueError, StopIteration, subprocess.SubprocessError) as error:
            return [f"codex app-server schema could not be read: {type(error).__name__}"]
    return [f"codex app-server {name} no longer has {', '.join(sorted(missing))}"
            for name, sent in APP_SERVER_PARAMS.items()
            if (missing := sent - set(schemas[name].get("properties", {})))]


def accounts_report(json_output=False):
    """Each pooled Codex account: signed in, usage, and whether Claive will use it.

    The vendor's answer also corrects the cooldowns, so a reset or topped-up account is used at once.
    """
    pool = accounts.load_pool("codex")
    if pool is None:
        raise ValueError("no Codex account pool; set engines.codex.account_profiles")
    engine = get_engine("codex")
    binary = config.engine_setting("codex", "binary", engine.defaults()["binary"])

    def read(profile):
        try:
            return capabilities.codex_account(binary, profile["home"])
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
            return {"signed_in": None, "error": " ".join(str(error).split())[:200]}

    with ThreadPoolExecutor(3) as workers:
        rows = [dict(found, id=profile["id"])
                for profile, found in zip(pool["profiles"], workers.map(read, pool["profiles"]))]
    for profile, row in zip(pool["profiles"], rows):
        if row.get("limited"):
            accounts.record_cooldown("codex", profile, "quota", (row["resets_at"] or 0) - time.time()
                                     if row["resets_at"] else pool["cooldown_seconds"])
        elif "limited" in row:
            accounts.clear_cooldown("codex", profile)
        cooling = accounts.active_cooldown("codex", profile)
        row["status"] = ("sign-in needed" if row["signed_in"] is False else "unknown" if row["signed_in"] is None
                         else "limit reached" if row["limited"] else "cooling" if cooling else "ready")
        row["available_at"] = accounts.format_iso(cooling["until"]) if cooling else None
    if json_output:
        print(json.dumps({"accounts": rows}, indent=2))
    else:
        for profile, row in zip(pool["profiles"], rows):
            used = ", ".join(f"{window['used_percent']}% of {(window['minutes'] or 0) / 60:g}h"
                             for window in row.get("windows", []))
            print(f"{row['id']}: {row['status']}" + (f" | {row['plan']} | used {used}" if used else "")
                  + (f" | again at {row['available_at']}" if row["available_at"] else ""))
            if row["signed_in"] is False:
                print(f"  sign in: CODEX_HOME={shlex.quote(profile['home'])} codex login")
            elif row.get("error"):
                print(f"  {row['error']}")
    return 0 if any(row["status"] == "ready" for row in rows) else 1


def check(name, model=None, live=False):
    """One engine's report. "ok" covers only what would break a launch."""
    engine = get_engine(name)
    binary = config.engine_setting(name, "binary", engine.defaults()["binary"])
    found = capabilities.discover(name, binary, refresh=True)
    policy = config.engine_policy(name)
    catalog = config.supported_models(name, engine) or {}
    report = dict(engine=name, binary=str(binary), version=(found or {}).get("version"),
                  catalog=(found or {}).get("source", "built-in"), problems=[], options=[],
                  models={key: list(value) for key, value in catalog.items()})
    problems = report["problems"]
    if found is None or found["source"] != "installed":
        problems.append("discovery failed: " + (capabilities.last_error(name) or "disabled or binary missing"))
    default = policy.get("default_model") or engine.default_model
    for listed in dict.fromkeys([default, *(policy.get("models") or {})]):
        if listed not in catalog:
            problems.append(f"model {listed} is configured but not offered by the installed CLI")
    if found:
        for subcommand, flags in _sent_flags(name, engine, next(iter(catalog)), str(binary)).items():
            declared = set(found["flags"].get(subcommand) or [])
            missing = sorted(flags - declared)
            if missing:
                problems.append(f"{name} {subcommand}".strip() + f" no longer declares {', '.join(missing)}")
            owned = config.OWNED_FLAGS[name] | flags | {"-h", "--help", "-V", "-v", "--version"}
            report["options"] = sorted(set(report["options"]) | {
                flag for flag in declared - owned if flag.startswith("--")})
        if name == "codex":
            problems.extend(_app_server_problems(str(binary)))
    if live and not problems:
        report["live"] = _live(name, model or default)
        if not report["live"]["ok"]:
            problems.append("live turn: " + report["live"]["detail"])
    report["ok"] = not problems
    return report


def _live(name, model):
    """One real write turn through `claive run`: tool use, file edit, final answer and session binding."""
    from claivelib import cli
    with tempfile.TemporaryDirectory(prefix="claive-engine-live-") as directory:
        subprocess.run(["git", "init", "-q", directory], check=True, capture_output=True)
        prompt = ("Use the shell to create the file check.txt containing exactly CLAIVE. "
                  "Then reply with the single word DONE.")
        command = [cli.launcher_path(), "run", "--engine", name, "--model", model, "--effort", "low",
                   "--allow-model", model, "--no-fallback", "--fit-checked", "--label", "engine-check",
                   "--turn-timeout", "180", "--workspace", directory, "--prompt", prompt]
        if name == "codex":
            command.append("--disable-steering")
        result = subprocess.run(command, capture_output=True, text=True, timeout=240, stdin=subprocess.DEVNULL)
        output = result.stdout + result.stderr
        worker = re.search(r"\bWorker ([0-9a-f]{12})\b", output)
        if not worker:
            return dict(ok=False, model=model, detail=" ".join(output.split())[-300:] or "no worker started")
        path = cli.job_path(worker[1])
        state = json.loads((path / "state.json").read_text())
        answer = (path / "result.txt").read_text() if (path / "result.txt").is_file() else ""
        created = Path(directory) / "check.txt"
        wrote = created.is_file() and created.read_text().strip() == "CLAIVE"
    failures = [text for bad, text in (
        (result.returncode != 0 or state.get("status") != "completed",
         f"ended {state.get('status')}: {state.get('error')}"),
        (state.get("malformed_events"), f"{state.get('malformed_events')} malformed events"),
        (not state.get("session_id"), "no session was bound"),
        (not state.get("last_tool"), "no tool event was recognised"),
        (not wrote, "the requested file was not written"),
        ("DONE" not in answer, "the final answer was not captured")) if bad]
    return dict(ok=not failures, model=model, worker=worker[1], detail="; ".join(failures) or "completed")


def report(name=None, model=None, live=False, json_output=False):
    if name is not None and name not in CHECKED:
        raise ValueError(f"engine check covers {', '.join(CHECKED)}, not {name}")
    if model is not None and (name is None or not live):
        raise ValueError("--model needs an engine name and --live")
    names = [name] if name else [item for item in CHECKED if config.engine_policy(item).get("enabled", True)]
    rows = [check(item, model, live) for item in names]
    if json_output:
        print(json.dumps({"ok": all(row["ok"] for row in rows), "engines": rows}, indent=2))
    else:
        for row in rows:
            print(f"{row['engine']} {row['version'] or 'unknown version'}: {'ok' if row['ok'] else 'PROBLEM'}"
                  f" | catalog {row['catalog']}, {len(row['models'])} models"
                  + (f" | live {row['live']['model']} {row['live']['detail']}" if row.get("live") else ""))
            for problem in row["problems"]:
                print(f"  problem: {problem}")
            print("  models: " + ", ".join(row["models"]))
            print(f"  other options, usable through engines.{row['engine']}.extra_args: "
                  + (" ".join(row["options"]) or "none"))
    return 0 if all(row["ok"] for row in rows) else 1
