"""What an installed engine CLI can do, asked of the CLI itself.

Models, efforts and flags belong to the vendor and change with its releases, so Claive does not
keep its own copy. Each probe uses the vendor's machine interface (Claude Code's stream-json
"initialize" request, Codex App Server's "model/list") and never sends a prompt, so it costs no
tokens. Results are cached per binary: an upgrade changes the binary and triggers a new probe.
The terminal UI of either product is never read.

When a probe fails, the last good answer is used, then the engine's built-in fallback list.
CLAIVE_ENGINE_DISCOVERY=0 turns probing off.
"""
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import threading
import time

from claivelib.acceptance import atomic

FORMAT = 2
TTL_SECONDS = 24 * 3600     # the served catalog can change without a new binary
RETRY_SECONDS = 600         # do not repeat a failing probe on every command
PROBE_TIMEOUT = 15
_memo = {}


class ProbeError(ValueError):
    """The CLI did not answer in the expected shape."""


def _exchange(command, first, answer, env=None):
    """Write JSON lines to a child and pass each JSON reply to answer(reply, send) until it returns a value."""
    child = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             text=True, encoding="utf-8", errors="replace", start_new_session=True,
                             cwd=str(Path.home()), env=env)

    def stop():
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def send(message):
        child.stdin.write(json.dumps(message) + "\n")
        child.stdin.flush()

    timer = threading.Timer(PROBE_TIMEOUT, stop)
    timer.start()
    try:
        send(first)
        for line in child.stdout:
            try:
                reply = json.loads(line)
            except ValueError:
                continue
            result = answer(reply, send) if isinstance(reply, dict) else None
            if result is not None:
                return result
        raise ProbeError(f"{Path(command[0]).name} ended or timed out before it answered")
    except BrokenPipeError as error:
        raise ProbeError(f"{Path(command[0]).name} closed its input") from error
    finally:
        timer.cancel()
        stop()
        child.stdin.close()
        child.stdout.close()
        child.wait()


def help_flags(binary, *subcommand, env=None):
    """Every option a command's --help declares."""
    result = subprocess.run([binary, *subcommand, "--help"], capture_output=True, text=True, env=env,
                            timeout=PROBE_TIMEOUT, stdin=subprocess.DEVNULL)
    if result.returncode:
        raise ProbeError(f"{Path(binary).name} {' '.join(subcommand)} --help exited {result.returncode}")
    flags = set()
    for line in result.stdout.splitlines():
        # Declarations are indented 2-6 columns; deeper lines are prose that may mention a flag.
        declared = re.match(r" {2,6}(-\S.*)", line)
        if declared:
            flags.update(re.findall(r"(?<![\w-])--?[A-Za-z][\w-]*", re.split(r" {2,}|[<\[]", declared[1])[0]))
    return sorted(flags)


def probe_claude(binary, env=None):
    flags = help_flags(binary, env=env)
    command = [binary, "--print", "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
               "--no-session-persistence"]
    if "--safe-mode" in flags:
        command.append("--safe-mode")  # no user hooks, plugins or MCP servers for a probe

    def answer(reply, _send):
        if reply.get("type") != "control_response":
            return None
        body = reply.get("response") or {}
        if body.get("subtype") == "error":
            raise ProbeError(f"claude initialize failed: {body.get('error')}")
        return body.get("response") or {}

    info = _exchange(command, {"type": "control_request", "request_id": "claive",
                               "request": {"subtype": "initialize"}}, answer, env)
    models = {}
    for item in info.get("models") or []:
        name = item.get("resolvedModel") or item.get("value")
        if isinstance(name, str) and name != "default":
            models[name] = {"efforts": list(item.get("supportedEffortLevels") or [])}
    return {"version": info.get("claude_code_version"), "models": models, "flags": {"": flags}}


def probe_codex(binary, env=None):
    models, version = {}, None

    def answer(reply, send):
        nonlocal version
        if "error" in reply:
            raise ProbeError(f"codex app-server: {reply['error']}")
        result = reply.get("result") or {}
        if reply.get("id") == "init":
            found = re.search(r"/(\d[\w.-]*)", str(result.get("userAgent", "")))
            version = found[1] if found else None
            send({"method": "initialized"})
            send({"method": "model/list", "id": "models", "params": {}})
        elif reply.get("id") == "models":
            for item in result.get("data") or []:
                models[item["model"]] = {
                    "efforts": [effort["reasoningEffort"] for effort in item.get("supportedReasoningEfforts") or []],
                    "default_effort": item.get("defaultReasoningEffort"),
                    "fast": any(str(tier.get("name")).lower() == "fast" for tier in item.get("serviceTiers") or [])}
            if not result.get("nextCursor"):
                return True
            send({"method": "model/list", "id": "models", "params": {"cursor": result["nextCursor"]}})
        return None

    _exchange([binary, "app-server", "--listen", "stdio://"],
              {"method": "initialize", "id": "init", "params": {
                  "clientInfo": {"name": "claive", "version": "1.0"}}}, answer, env)
    return {"version": version, "models": models,
            "flags": {"exec": help_flags(binary, "exec", env=env),
                      "exec resume": help_flags(binary, "exec", "resume", env=env)}}


def codex_account(binary, home):
    """One Codex account's plan and usage limits, read without a prompt.

    "limited" is True when the account cannot start ordinary turns; "resets_at" is when every
    exhausted window has reopened, or None when Codex does not say.
    """
    replies = {}

    def answer(reply, send):
        if reply.get("id") == "init":
            send({"method": "initialized"})
            send({"method": "account/read", "id": "account", "params": {}})
            send({"method": "account/rateLimits/read", "id": "limits"})
        elif reply.get("id") in ("account", "limits"):
            replies[reply["id"]] = reply
        return True if len(replies) == 2 else None

    from claivelib import config
    _exchange([str(binary), "app-server", "--listen", "stdio://"],
              {"method": "initialize", "id": "init", "params": {"clientInfo": {"name": "claive", "version": "1.0"}}},
              answer, dict(os.environ, **config.engine_env("codex"), CODEX_HOME=str(home)))
    account = (replies["account"].get("result") or {}).get("account")
    if "error" in replies["limits"] or not account:
        message = str((replies["limits"].get("error") or {}).get("message") or "not signed in")
        return {"signed_in": bool(account) and "401" not in message, "error": " ".join(message.split())[:200]}
    result = replies["limits"].get("result") or {}
    limits = result.get("rateLimits") or {}
    windows = [window for window in (limits.get("primary"), limits.get("secondary")) if window]
    full = [window for window in windows if window.get("usedPercent", 0) >= 100]
    allowed = result.get("ordinaryUsageAllowed")
    limited = not allowed if isinstance(allowed, bool) else bool(full)
    resets = [window.get("resetsAt") for window in full]
    return {"signed_in": True, "plan": account.get("planType"), "limited": limited,
            "windows": [{"minutes": window.get("windowDurationMins"), "used_percent": window.get("usedPercent"),
                         "resets_at": window.get("resetsAt")} for window in windows],
            "resets_at": max(resets) if limited and resets and all(resets) else None}


PROBES = {"claude": probe_claude, "codex": probe_codex}


def _identity(binary):
    path = Path(os.path.realpath(binary))
    details = path.stat()
    return [str(path), details.st_size, details.st_mtime_ns]


def enabled():
    return os.environ.get("CLAIVE_ENGINE_DISCOVERY", "").lower() not in {"0", "false", "no", "off"}


def discover(name, binary, refresh=False):
    """The engine's {"version", "models", "flags", "source", "error"}, or None without a usable answer.

    source is "installed" for this binary's own answer and "stale" for an earlier one kept after a failure.
    """
    probe = PROBES.get(name)
    if probe is None or not enabled() or not (Path(binary).is_file() and os.access(binary, os.X_OK)):
        return None
    from claivelib import cli, config
    identity = _identity(binary)
    key = (name, *identity)
    if not refresh and key in _memo:
        return _memo[key]
    file = cli.root() / "engine-capabilities" / f"{name}.json"
    try:
        saved = json.loads(file.read_text(encoding="utf-8"))
        if saved.get("format") != FORMAT:
            saved = {}
    except (OSError, ValueError, AttributeError):
        saved = {}
    now = time.time()
    tried_this_binary = saved.get("tried") == identity
    limit = RETRY_SECONDS if saved.get("error") else TTL_SECONDS
    if refresh or not tried_this_binary or not 0 <= now - saved.get("checked_at", 0) < limit:
        try:
            result = probe(binary, dict(os.environ, **config.engine_env(name)))
            if not result["models"]:
                raise ProbeError(f"{name} reported no models")
            saved = dict(result, format=FORMAT, binary=identity, error=None)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError) as error:
            saved = dict(saved, format=FORMAT, error=" ".join(str(error).split())[:300] or type(error).__name__)
        saved.update(tried=identity, checked_at=now)
        file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        atomic(file, saved)
    if saved.get("models"):
        found = dict(saved, source="installed" if saved.get("binary") == identity and not saved["error"] else "stale")
    else:
        found = None
    _memo[key] = found
    return found


def last_error(name):
    """Why the most recent probe failed, or None."""
    from claivelib import cli
    try:
        return json.loads((cli.root() / "engine-capabilities" / f"{name}.json").read_text()).get("error")
    except (OSError, ValueError, AttributeError):
        return None


def models(name, binary, fallback):
    """{model: efforts} from the installed CLI, or the engine's built-in fallback."""
    found = discover(name, binary)
    if found is None:
        return {model: tuple(efforts) for model, efforts in fallback.items()}
    return {model: tuple(entry["efforts"]) for model, entry in found["models"].items()}
