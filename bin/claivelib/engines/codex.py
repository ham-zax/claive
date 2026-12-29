"""Codex CLI engine (`codex exec --json`); models and efforts come from the installed Codex."""
import json
import os
import shutil
import sys
import tomllib
from urllib.parse import urlsplit
from pathlib import Path
import uuid
from datetime import datetime

from claivelib import capabilities, config
from claivelib.engine import SteeringCapability, WorkerEngine
from claivelib.config import engine_policy
from claivelib.state import launch_config, session_id

CODEX_MODEL = "gpt-6.1-terra"
CODEX_PROVIDER = "openai"
CODEX_EFFORT = "xhigh"
# Explicit opt-in: no native Codex model routes through ChatGPT Web.
CODEX_WEB_ALIAS = "chatgpt-web"
CODEX_WEB_MODELS = {
    CODEX_WEB_ALIAS: ("medium", "high", "xhigh"),
    "chatgpt-web/gpt-6-sol": ("medium", "high", "xhigh"),
    "chatgpt-web/gpt-6-sol-instant": ("low",),
    "chatgpt-web/gpt-5.6-sol": ("medium", "high", "xhigh"),
    "chatgpt-web/gpt-5.6-sol-instant": ("low",),
    "chatgpt-web/gpt-6-pro": ("max",),
    "chatgpt-web/gpt-5.6-pro": ("max",),
}
# Native models and efforts used only when the installed Codex cannot be asked (see claivelib.capabilities).
CODEX_FALLBACK_EFFORTS = {"gpt-6-luna": ("medium", "max"), "gpt-6.1-sol": ("low", "medium", "high", "xhigh"),
                          CODEX_MODEL: ("low", "medium", "high", "xhigh", "max", "ultra")}
# Effort for a turn that names a model but no effort; other models keep the engine default.
CODEX_DEFAULT_EFFORTS = {"gpt-6-luna": "max", "gpt-6.1-sol": "medium",
                        **{model: efforts[1] if "high" in efforts and len(efforts) > 1
                           else efforts[0] for model, efforts in CODEX_WEB_MODELS.items()}}


def default_binary():
    """CODEX_WORKER_BINARY, else ~/.local/bin/codex, else the pinned nvm install, else PATH."""
    local = Path.home() / ".local/bin/codex"
    pinned = Path.home() / ".nvm/versions/node/v24.19.0/bin/codex"
    found = next((path for path in (local, pinned) if path.is_file()), None)
    return os.environ.get("CODEX_WORKER_BINARY", str(found or shutil.which("codex") or local))


def _web_model(model):
    return model in CODEX_WEB_MODELS


def _canonical_model(model):
    return "chatgpt-web/gpt-6-sol" if model == CODEX_WEB_ALIAS else model


def _web_home():
    return Path(os.environ.get("CLAIVE_CODEX_WEB_HOME",
                               str(Path.home() / ".local/share/claive/codex-web-home"))).expanduser().resolve()


def _home(model=None, workspace=None, env=None):
    if _web_model(model):
        return _web_home()
    env = config.engine_env("codex") if env is None else env
    home = env.get("CODEX_HOME", os.environ.get("CODEX_HOME"))
    path = Path(home).expanduser() if home else Path(env.get("HOME") or Path.home()) / ".codex"
    return (Path(workspace or Path.cwd()) / path).resolve()


def _session_dir(model, workspace=None):
    return _home(model, workspace) / "sessions"


def _yolo(request):
    """Bypass the native policy only when explicitly requested."""
    if _web_model(request.model):
        return not request.read_only and os.environ.get("CLAIVE_CODEX_WEB_YOLO") == "1"
    return not request.read_only and os.environ.get("CLAIVE_CODEX_YOLO", "").lower() in {"1", "true", "yes", "on"}


def _use_user_config():
    value = os.environ.get("CLAIVE_CODEX_USE_USER_CONFIG", "").lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    return engine_policy("codex").get("user_config", True)


def _tool_failure(item):
    if item.get("type") == "command_execution" and item.get("exit_code") not in (None, 0):
        return f"exit {item['exit_code']}"
    status = item.get("status")
    if status in ("failed", "declined", "error"):
        error = item.get("error")
        if isinstance(error, dict):
            error = error.get("message")
        return str(error or status)
    return None


class CodexEngine(WorkerEngine):
    read_only_enforced = True
    name = "codex"
    supports_fork = True
    carries_sessions = True
    default_model = CODEX_MODEL
    default_reasoning_effort = CODEX_EFFORT

    def default_effort_for(self, model):
        preferred = CODEX_DEFAULT_EFFORTS.get(model, CODEX_EFFORT)
        efforts = self._catalog().get(model)
        return preferred if not efforts or preferred in efforts else efforts[-1]

    def supported_models(self):
        native = capabilities.models(self.name, config.engine_setting(self.name, "binary", default_binary()),
                                     CODEX_FALLBACK_EFFORTS)
        return {**native, **CODEX_WEB_MODELS}

    def steering_capability(self):
        return SteeringCapability(True, "codex-app-server", notes=(
            "Requires --enable-steering; input is accepted for the active turn ID only.",
            "App Server acknowledgement does not establish model consumption.",))

    def child_env_for_turn(self, request):
        env = super().child_env_for_turn(request)
        directory = getattr(request, "session_dir", None)
        account_home = getattr(request, "account_home", None)
        if account_home and not _web_model(request.model):
            env["CODEX_HOME"] = str(account_home)
        elif directory:
            env["CODEX_HOME"] = str(Path(directory).parent)
        elif _web_model(request.model) or "CODEX_HOME" in env:
            env["CODEX_HOME"] = str(_home(request.model, getattr(request, "workspace", None), env))
        return env

    def defaults(self):
        return dict(super().defaults(), binary=default_binary(), provider=CODEX_PROVIDER,
                    default_model=CODEX_MODEL)

    def initial_input(self, request):
        if not request.steering:
            return None
        return json.dumps({"type": "prompt", "id": "claive-initial",
                           "message": Path(request.prompt_file).read_text()}) + "\n"

    def __init__(self):
        self._last_text = ""
        self._peek_message = None

    def resolve_session_id(self, value, session_logging=True):
        return str(uuid.UUID(value)) if value and session_logging else None

    def resolve_launch(self, **options):
        model = options.get("model") or CODEX_MODEL
        account_profile = options.get("account_profile")
        if _web_model(model):
            account_profile = None
        fork_dir = options.get("fork_session_dir")
        if fork_dir:
            session_dir = str(fork_dir)
        elif isinstance(account_profile, dict) and account_profile.get("home"):
            session_dir = str(Path(account_profile["home"]) / "sessions")
        else:
            session_dir = str(_session_dir(model, options.get("workspace")))
        launch = {
            "binary": config.engine_setting(self.name, "binary", default_binary()),
            "steering": bool(options.get("steering")),
            "provider": options.get("provider") or config.engine_setting(self.name, "provider", CODEX_PROVIDER),
            "model": model,
            "read_only": bool(options.get("read_only")),
            "web": bool(options.get("web")),
            "output_schema": options.get("output_schema"),
            "session_logging": bool(options.get("session_logging", True)),
            "session_dir": session_dir,
            "isolation": dict(options.get("isolation") or {}),
        }
        if isinstance(account_profile, dict) and account_profile.get("id") and account_profile.get("home"):
            launch["account_profile"] = {
                "id": account_profile["id"],
                "home": str(account_profile["home"]),
                "env": "CODEX_HOME",
            }
        return launch

    def validate_launch(self, launch):
        binary = Path(launch["binary"])
        if not binary.is_absolute() or not binary.is_file() or not os.access(binary, os.X_OK):
            raise ValueError("Codex binary must be an absolute executable file")
        self._check_model(launch.get("model"))
        if _web_model(launch.get("model")):
            home = Path(launch["session_dir"]).parent if launch.get("session_dir") else _web_home()
            native = (Path.home() / ".codex").resolve()
            if home in {native, _home()}:
                raise ValueError("ChatGPT Web needs an isolated CODEX_HOME; native Codex must remain untouched")
            path = home / "config.toml"
            if not path.is_file():
                raise ValueError(f"ChatGPT Web setup is incomplete: {path} is missing; open codex-web-gpt and finish Setup")
            try:
                route = tomllib.loads(path.read_text()).get("openai_base_url")
            except (OSError, ValueError) as error:
                raise ValueError(f"ChatGPT Web Codex config cannot be read: {path}") from error
            try:
                parsed = urlsplit(route) if isinstance(route, str) else None
                safe = (parsed is not None and parsed.scheme == "http"
                        and parsed.hostname == "127.0.0.1" and parsed.port is not None
                        and parsed.path == "/v1" and not parsed.username and not parsed.password
                        and not parsed.query and not parsed.fragment)
            except ValueError:
                safe = False
            if not safe:
                raise ValueError("ChatGPT Web Codex profile has no loopback Responses proxy; finish bridge setup")
        if launch.get("output_schema"):
            raise ValueError("Codex does not support --output-schema in this adapter")
        self.validate_isolation(launch)

    def _catalog(self):
        """The codex catalog: the built-in efforts extended by engines.codex.extra_models."""
        return config.supported_models(self.name, self) or {}

    def _check_model(self, model):
        catalog = self._catalog()
        if model not in catalog:
            raise ValueError(f"the installed Codex offers {', '.join(catalog)}, not {model}")

    def validate_turn(self, request):
        self._check_model(request.model)
        expected = config.engine_setting(self.name, "provider", CODEX_PROVIDER)
        if request.provider != expected:
            raise ValueError(f"the codex engine supports only the {expected} provider")
        efforts = self._catalog()[request.model]
        if request.reasoning_effort is not None and request.reasoning_effort not in efforts:
            raise ValueError(f"the codex engine is locked to reasoning effort {' or '.join(efforts)} for {request.model}")
        if request.max_model_steps is not None:
            raise ValueError("Codex does not support --max-model-steps")

    @staticmethod
    def _session_file(identifier, directory):
        """The retained rollout for a Codex thread, or None before its first turn has run."""
        matches = sorted(Path(directory).glob(f"**/rollout-*-{identifier}.jsonl"))
        return matches[0] if matches else None

    @staticmethod
    def _permission_options(state):
        command = state.get("command") or []
        options = command[:command.index("--")] if "--" in command else command
        is_appserver = any(Path(part).name == "codex_appserver.py" for part in options[:3])
        overrides = {}
        bypass = False
        inherits_user_config = True
        index = 0
        while index < len(options):
            option = options[index]
            flag, joined, value = option.partition("=")
            index += 1
            if flag not in {"--sandbox", "-s", "--ask-for-approval", "-a", "--profile", "-p", "-c", "--config"}:
                if option == "--dangerously-bypass-approvals-and-sandbox":
                    bypass = True
                elif option == "--ignore-user-config":
                    inherits_user_config = False
                continue
            if not joined and index < len(options):
                value = options[index]
                index += 1
            if flag in {"--sandbox", "-s"}:
                overrides["sandbox_mode"] = value
            elif flag in {"--ask-for-approval", "-a"}:
                overrides["approval_policy"] = value
            elif flag in {"--profile", "-p"}:
                overrides["profile"] = value
            else:
                key, separator, raw = value.partition("=")
                if separator and (key in {"sandbox_mode", "approval_policy"}
                                  or (key.startswith("mcp_servers.")
                                      and key.endswith((".approval_mode", ".default_tools_approval_mode")))):
                    try:
                        overrides[key] = tomllib.loads("value = " + raw)["value"]
                    except tomllib.TOMLDecodeError:
                        overrides[key] = raw
        if bypass:
            overrides.update(sandbox_mode="danger-full-access", approval_policy="never")
        if is_appserver and "sandbox_mode" in overrides and "approval_policy" not in overrides:
            overrides["approval_policy"] = "never"
        return inherits_user_config, overrides

    def permission_diagnostics(self, state):
        launch = launch_config(state)
        directory = launch.get("session_dir") or _session_dir(launch.get("model"), state.get("workspace"))
        inherits_user_config, overrides = self._permission_options(state)
        result = {
            "profile_home": str(Path(directory).parent),
            "inherits_user_config": inherits_user_config,
            "explicit_overrides": overrides,
            "effective": None,
        }
        identifier = session_id(state)
        if identifier and launch.get("session_logging", True):
            result["effective"] = self._observed_permissions(identifier, directory, state.get("turn_started_at"))
        return result

    def interactive_resume_command(self, state, workspace):
        launch = launch_config(state)
        identifier = self.resolve_session_id(session_id(state), launch.get("session_logging", True))
        if not identifier:
            raise ValueError("Codex resume needs a retained session")
        inherits_user_config, overrides = self._permission_options(state)
        if not inherits_user_config:
            raise ValueError("Interactive Codex resume does not support isolated user configuration")
        model = launch.get("model") or state.get("model")
        directory = Path(launch.get("session_dir") or _session_dir(model, workspace))
        if self._session_file(identifier, directory) is None:
            raise ValueError(f"retained Codex session {identifier} is unavailable in {directory}")

        binary = launch.get("binary") or default_binary()
        command = ["env", f"CODEX_HOME={directory.parent}", binary, "resume", "--cd", workspace]
        if model:
            command.extend(["--model", _canonical_model(model)])
        if provider := launch.get("provider") or state.get("provider"):
            command.extend(["-c", f"model_provider={json.dumps(provider)}"])
        if effort := state.get("reasoning_effort"):
            command.extend(["-c", f"model_reasoning_effort={json.dumps(effort)}"])
        if profile := overrides.get("profile"):
            command.extend(["--profile", profile])
        command.extend(["--sandbox", "danger-full-access", "--", identifier])
        return command

    def _observed_permissions(self, identifier, directory, started_at):
        """Read recent native evidence only. A resumed session can contain older policies."""
        try:
            rollout = self._session_file(str(uuid.UUID(identifier)), directory)
            if rollout is None:
                return None
            chunk_size = 256 * 1024
            carry = b""
            with rollout.open("rb") as stream:
                pos = stream.seek(0, os.SEEK_END)
                while pos > 0:
                    read_start = max(0, pos - chunk_size)
                    stream.seek(read_start)
                    data = stream.read(pos - read_start) + carry
                    parts = data.split(b"\n")
                    if read_start > 0:
                        carry = parts[0]
                        candidates = parts[1:]
                    else:
                        carry = b""
                        candidates = parts
                    for line in reversed(candidates):
                        if not line or b'"turn_context"' not in line:
                            continue
                        try:
                            record = json.loads(line)
                            if not isinstance(record, dict) or record.get("type") != "turn_context":
                                continue
                            if started_at and datetime.fromisoformat(record["timestamp"]).timestamp() < started_at:
                                return None
                            context = record["payload"]
                            return {
                                "sandbox_mode": (context.get("sandbox_policy") or {}).get("type"),
                                "approval_policy": context.get("approval_policy"),
                            }
                        except (AttributeError, KeyError, TypeError, ValueError):
                            continue
                    pos = read_start
        except (OSError, TypeError, ValueError):
            return None
        return None

    @staticmethod
    def _settled(request, use_user_config):
        """Settings the user's own Codex config is certain to give this turn, so no override is needed.

        A profile or a project config can change them, so either one leaves nothing settled.
        """
        if not use_user_config:
            return {"model_provider": CODEX_PROVIDER}
        home = getattr(request, "account_home", None)
        directory = getattr(request, "session_dir", None)
        home = Path(home) if home else Path(directory).parent if directory else _home(request.model, request.workspace)
        user_file = home / "config.toml"
        workspace = Path(request.workspace).resolve()
        native = (user_file.resolve(), (Path.home() / ".codex/config.toml").resolve())
        for folder in (workspace, *workspace.parents):
            project = folder / ".codex/config.toml"
            if project.exists() and project.resolve() not in native:
                return {}
        try:
            data = tomllib.loads(user_file.read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = {}
        except (OSError, ValueError):
            return {}
        if "profile" in data:
            return {}
        return {"model_provider": data.get("model_provider", CODEX_PROVIDER),
                "approval_policy": data.get("approval_policy")}

    def carry_session(self, identifier, source_home, target_home):
        """Copy a retained thread to another account's home so that account can resume it.

        An older copy left there by an earlier move is replaced only when the source extends it.
        """
        source_root, target_root = Path(source_home) / "sessions", Path(target_home) / "sessions"
        source = self._session_file(str(uuid.UUID(identifier)), source_root)
        if source is None:
            raise ValueError(f"retained Codex session {identifier} has no transcript to carry")
        target = self._session_file(identifier, target_root) or target_root / source.relative_to(source_root)
        if target.exists():
            if target.resolve() == source.resolve():
                return
            with source.open("rb") as new, target.open("rb") as old:
                while block := old.read(1 << 20):
                    if new.read(len(block)) != block:
                        raise ValueError(f"Codex session {identifier} has a different transcript on the other account")
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        staged = target.with_name(f".{target.name}.{os.getpid()}.tmp")
        try:
            shutil.copy2(source, staged)
            os.replace(staged, target)
        finally:
            staged.unlink(missing_ok=True)

    def build_command(self, request):
        self.validate_turn(request)
        model = _canonical_model(request.model)
        is_web = _web_model(request.model)
        use_user_config = is_web or _use_user_config()
        tier = None if is_web else config.engine_setting(self.name, "service_tier")
        session = request.session_id if not request.fork_session_id else None
        if session:
            directory = request.session_dir or _session_dir(request.model, request.workspace)
            if not self._session_file(session, directory):
                raise ValueError(f"retained Codex session {session} is unavailable in {directory}")
        sandbox = "read-only" if request.read_only else None
        # Codex deprecated its -c overrides. `codex exec` has an option for each setting of a new
        # turn; `codex exec resume` does not, so a resume uses the App Server, which takes them as
        # parameters. New turns stay on exec: App Server threads appear in the user's own history.
        found = None if is_web else capabilities.discover(self.name, request.binary)
        extra_args = config.engine_policy(self.name).get("extra_args")
        if request.steering or request.fork_session_id or (session and found and not extra_args):
            if _yolo(request):
                sandbox = "danger-full-access"
            wrapper = Path(__file__).with_name("codex_appserver.py")
            command = [sys.executable, str(wrapper), "--binary", request.binary,
                       "--cwd", request.workspace, "--model", model, "--provider", request.provider]
            if sandbox is not None:
                command += ["--sandbox", sandbox]
            if tier is not None:
                command += ["--service-tier", tier]
            if request.reasoning_effort is not None:
                command += ["--effort", request.reasoning_effort]
            if not request.steering:
                command.extend(["--initial-prompt-file", request.prompt_file])
            if request.fork_session_id:
                command.extend(["--fork", request.fork_session_id])
            elif session:
                command.extend(["--resume", session])
            if not request.session_logging:
                command.append("--ephemeral")
            if not use_user_config:
                command.append("--ignore-user-config")
            if request.web:
                command.append("--web")
            return command
        declared = (found or {}).get("flags", {}).get("exec resume" if session else "exec", ())
        settled = self._settled(request, use_user_config) if found else {}

        def setting(key, flag, value):
            return [flag, value] if flag in declared else ["-c", f"{key}={json.dumps(value)}"]

        shared = [
            "--json", "--skip-git-repo-check",
            *(["--ignore-user-config", "--ignore-rules"] if not use_user_config else []),
            "-m", model,
            *(["-c", f"model_provider={json.dumps(request.provider)}"]
              if settled.get("model_provider") != request.provider else []),
            *(setting("service_tier", "--service-tier", tier) if tier is not None else []),
            *(setting("model_reasoning_effort", "--effort", request.reasoning_effort)
              if request.reasoning_effort is not None else []),
        ]
        if request.read_only:
            shared += setting("sandbox_mode", "--sandbox", "read-only")
            if settled.get("approval_policy") != "never":
                shared += ["-c", 'approval_policy="never"']
        elif _yolo(request):
            shared.append("--dangerously-bypass-approvals-and-sandbox")
        if request.web:
            shared += setting("web_search", "--web-search", "live")
        if not request.session_logging:
            shared += ["--ephemeral"]
        prompt = Path(request.prompt_file).read_text(encoding="utf-8")
        # Codex picks its own thread ID. The supervisor swaps it into the job's session_id on
        # thread.started, so a follow-up carries a real thread whose rollout exists to resume.
        if session:
            return [request.binary, "exec", "resume", *shared, session, "--", prompt]
        return [request.binary, "exec", *shared, "--cd", request.workspace, "--", prompt]

    def dedupe_key(self, event):
        """Collapse Codex's repeated adjacent agent_message completion event."""
        item = event.get("item") if isinstance(event.get("item"), dict) else {}
        if event.get("type") != "item.completed" or item.get("type") != "agent_message":
            self._peek_message = None
            return None
        text = item.get("text")
        if not isinstance(text, str):
            self._peek_message = None
            return None
        identifier = item.get("id")
        identifier = identifier if isinstance(identifier, str) else None
        previous = self._peek_message
        if (previous is not None and previous[0] == text
                and (previous[1] is None or identifier is None or previous[1] == identifier)):
            return previous[2]
        key = (text, identifier)
        self._peek_message = (text, identifier, key)
        return key

    def describe_event(self, event) -> list[dict]:
        from claivelib.peek import compact

        kind = event.get("type")
        if not isinstance(kind, str):
            return super().describe_event(event)
        item = event.get("item")
        if isinstance(item, dict):
            item_kind = item.get("type")
            if kind == "item.completed" and item_kind == "agent_message" and isinstance(item.get("text"), str):
                return [{"kind": "text", "text": item["text"]}]
            if kind == "item.completed" and item_kind == "error":
                return [{"kind": "error", "text": str(item.get("message") or "Codex item failed")}]
            if item_kind in {"command_execution", "mcp_tool_call", "file_change"}:
                details = {key: value for key, value in item.items() if key not in {"id", "type"}}
                if kind == "item.started":
                    return [{"kind": "tool_call", "text":
                             ("shell" if item_kind == "command_execution" else item_kind) + " " + compact(details)}]
                if kind == "item.completed":
                    failed = _tool_failure(item)
                    return [{"kind": "tool_result", "text": ("error: " if failed else "") + compact(details)}]
        if kind == "turn.failed":
            error = event.get("error")
            return [{"kind": "error", "text": str(error.get("message") or "Codex turn failed")
                     if isinstance(error, dict) else "Codex turn failed"}]
        if kind in {"thread.started", "turn.started", "turn.completed"}:
            return []
        return super().describe_event(event)

    def normalize_event(self, event):
        kind = event.get("type")
        if not isinstance(kind, str):
            raise ValueError("Codex event has no string type")
        item = event.get("item") if isinstance(event.get("item"), dict) else {}
        item_kind = item.get("type")
        if kind == "control_response":
            return [{"type": "control_response", "native_kind": kind,
                     "id": event.get("id"), "command": event.get("command"),
                     "success": event.get("success"), "data": event.get("data"),
                     "error": event.get("error")}]
        if kind == "thread.started" and isinstance(event.get("thread_id"), str):
            self._last_text = ""
            return [{"type": "session_bound", "native_kind": kind, "session_id": event["thread_id"]}]
        if kind == "turn.started":
            self._last_text = ""
            return [{"type": "model_step", "native_kind": kind}]
        if kind == "item.started" and item_kind in {"command_execution", "mcp_tool_call", "file_change"}:
            entry = {"type": "tool_started", "native_kind": kind,
                     "tool": item.get("command") or item_kind, "tool_id": item.get("id")}
            if isinstance(item.get("command"), str) and item["command"]:
                entry["command"] = item["command"]
            return [entry]
        if kind == "item.completed":
            if item_kind == "agent_message" and isinstance(item.get("text"), str):
                self._last_text = item["text"]
                return [{"type": "output_delta", "native_kind": kind, "text": item["text"]}]
            if item_kind in {"command_execution", "mcp_tool_call", "file_change"}:
                reason = _tool_failure(item)
                if reason:
                    return [{"type": "task_warning", "native_kind": kind,
                             "tool": "shell" if item_kind == "command_execution" else item_kind,
                             "tool_id": item.get("id"), "command": item.get("command"), "reason": reason}]
                return [{"type": "tool_completed", "native_kind": kind, "tool": item_kind,
                         "tool_id": item.get("id"), "command": item.get("command")}]
        if kind == "turn.completed":
            return [{"type": "terminal_completed", "native_kind": kind, "terminal": "completed",
                     "reason": None, "text": self._last_text}]
        if kind == "turn.failed":
            error = event.get("error") if isinstance(event.get("error"), dict) else {}
            reason = str(error.get("message") or "Codex turn failed")
            result = [{"type": "terminal_failed", "native_kind": kind, "terminal": "failed",
                       "reason": reason, "text": ""}]
            if "usage limit" in reason.lower():
                result.append({"type": "quota_exhausted", "native_kind": kind})
            return result
        return [{"type": "activity", "native_kind": kind}]

    def session_usage(self, state):
        identifier = session_id(state)
        if not identifier or not launch_config(state).get("session_logging", True):
            raise ValueError("Codex usage needs a retained session")
        launch = launch_config(state)
        directory = launch.get("session_dir") or _session_dir(launch.get("model"), state.get("workspace"))
        path = self._session_file(identifier, directory)
        if path is None:
            raise ValueError("retained Codex session file is unavailable")
        calls, total = [], None
        model = launch_config(state).get("model") or CODEX_MODEL
        with path.open() as stream:
            for line in stream:
                record = json.loads(line)
                payload = record.get("payload") if isinstance(record, dict) else None
                info = payload.get("info") if isinstance(payload, dict) and payload.get("type") == "token_count" else None
                if not isinstance(info, dict):
                    continue
                total = info.get("total_token_usage")
                last = info.get("last_token_usage")
                if isinstance(last, dict):
                    calls.append(dict(model=model, **self._counters(last)))
        totals = self._counters(total) if isinstance(total, dict) else {}
        inputs = totals.get("input_tokens", 0)
        ratio = totals["cached_tokens"] / inputs if inputs and "cached_tokens" in totals else None
        return dict(model_calls=len(calls), calls=calls, totals=totals, cache_hit_ratio=ratio)

    @staticmethod
    def _counters(usage):
        mapping = {"input_tokens": "input_tokens", "cached_input_tokens": "cached_tokens",
                   "output_tokens": "output_tokens", "reasoning_output_tokens": "reasoning_tokens",
                   "cache_write_input_tokens": "cache_write_tokens"}
        return {target: usage[source] for source, target in mapping.items()
                if isinstance(usage.get(source), int) and not isinstance(usage.get(source), bool)
                and usage[source] >= 0}
