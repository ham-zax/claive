import hermetic  # noqa: F401  (must run before claivelib reads the environment)
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "bin"))
from claivelib import cli
from claivelib.engine import TurnRequest
from claivelib.engines import get_engine
from claivelib.engines.codex import CODEX_MODEL, CodexEngine

THREAD = "01a1184e-d220-7891-95de-8dee4b56367e"
YOLO = "--dangerously-bypass-approvals-and-sandbox"


class CodexChecks(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="codex-engine-check-")
        self.root = Path(self.temp.name)
        self.prompt = self.root / "task.md"
        self.prompt.write_text("--do the thing\n")
        self.binary = self.root / "codex"
        self.binary.write_text("#!/bin/sh\n")
        self.binary.chmod(0o755)
        self.previous = os.environ.get("CODEX_HOME")
        os.environ["CODEX_HOME"] = str(self.root / "home")
        self.previous_yolo = os.environ.pop("CLAIVE_CODEX_YOLO", None)
        self.engine = CodexEngine()

    def tearDown(self):
        if self.previous is None:
            os.environ.pop("CODEX_HOME")
        else:
            os.environ["CODEX_HOME"] = self.previous
        if self.previous_yolo is None:
            os.environ.pop("CLAIVE_CODEX_YOLO", None)
        else:
            os.environ["CLAIVE_CODEX_YOLO"] = self.previous_yolo
        self.temp.cleanup()

    def write_rollout(self):
        rollout = self.root / f"home/sessions/2026/10/08/rollout-2026-10-08T00-00-00-{THREAD}.jsonl"
        rollout.parent.mkdir(parents=True, exist_ok=True)
        rollout.write_text("")
        return rollout

    def test_resume_uses_recorded_codex_home_and_worktree(self):
        env = dict(os.environ, CODEX_WORKER_BINARY=str(self.binary), CLAIVE_DIR=str(self.root / "registry"))
        args = ["run", "--engine", "codex", "--workspace", str(self.root),
                "--prompt-file", str(self.prompt), "--read-only"]
        with patch.dict(os.environ, env):
            path, state = cli.create_job(cli.parser().parse_args(args))
        workspace = self.root / "worker's checkout"
        workspace.mkdir()
        self.write_rollout()
        state.update(session_id=THREAD, actual_workspace=str(workspace), status="idle", reusable=True)
        cli.save(path / "state.json", state)

        def resume(*options):
            return subprocess.run([str(REPO / "bin/claive"), "resume", state["id"], *options],
                                  env=dict(env, CODEX_HOME=str(self.root / "different home")),
                                  cwd="/", capture_output=True, text=True, timeout=10)

        busy = resume("--print")
        self.assertNotEqual(busy.returncode, 0)
        self.assertIn(f"claive close {state['id']} --keep-worktree", busy.stderr)
        self.assertEqual(busy.stdout, "")
        state.update(status="completed")
        cli.save(path / "state.json", state)

        result = resume("--print")
        self.assertEqual(result.returncode, 0, result.stderr)
        command = shlex.split(result.stdout)
        self.assertEqual(command[:6], ["env", f"CODEX_HOME={self.root / 'home'}", str(self.binary),
                                       "resume", "--cd", str(workspace)])
        self.assertEqual(command[-4:], ["--sandbox", "danger-full-access", "--", THREAD])
        self.assertFalse(any(arg.startswith(("sandbox_mode=", "approval_policy=")) for arg in command))
        self.binary.write_text('#!/bin/sh\nprintf "%s\\n" "$CODEX_HOME" "$@"\n')
        opened = resume()
        self.assertEqual(opened.returncode, 0, opened.stderr)
        self.assertEqual(opened.stdout.splitlines(), [str(self.root / "home"), *command[3:]])

        self.write_rollout().unlink()
        missing = resume("--print")
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("retained Codex session", missing.stderr)

    def test_show_reports_explicit_overrides_and_current_native_permissions(self):
        registry = self.root / "state"
        config_file = self.root / "claive.json"
        config_file.write_text(json.dumps({"engines": {"codex": {"extra_args": [
            "-c", 'sandbox_mode="workspace-write"',
            '--config=mcp_servers.satori.tools.read_file.approval_mode="approve"',
            "-c", 'unrelated_value="private"',
        ]}}}))
        env = dict(os.environ, CODEX_WORKER_BINARY=str(self.binary), CLAIVE_DIR=str(registry),
                   CLAIVE_CONFIG=str(config_file))
        with patch.dict(os.environ, env):
            args = ["run", "--engine", "codex", "--workspace", str(self.root),
                    "--prompt-file", str(self.prompt)]
            path, state = cli.create_job(cli.parser().parse_args(args))
        self.write_rollout().write_text(json.dumps({
            "timestamp": "2026-10-08T00:00:00.000Z", "type": "turn_context",
            "payload": {"sandbox_policy": {"type": "workspace-write"}, "approval_policy": "never"},
        }) + "\n")
        state.update(session_id=THREAD, status="completed", turn_started_at=1)
        cli.save(path / "state.json", state)

        def show():
            result = subprocess.run([str(REPO / "bin/claive"), "show", state["id"], "--json"],
                                    env=env, capture_output=True, text=True, timeout=10, check=True)
            return json.loads(result.stdout)["codex_permissions"]

        expected = {
            "profile_home": str(self.root / "home"), "inherits_user_config": True,
            "explicit_overrides": {"sandbox_mode": "workspace-write",
                                   "mcp_servers.satori.tools.read_file.approval_mode": "approve"},
            "effective": {"sandbox_mode": "workspace-write", "approval_policy": "never"},
        }
        self.assertEqual(show(), expected)
        state["turn_started_at"] = 1800000000
        cli.save(path / "state.json", state)
        self.assertEqual(show(), {**expected, "effective": None})

    def test_observed_permissions_scans_past_256k_tail_and_respects_turn_start(self):
        rollout = self.write_rollout()
        directory = str(self.root / "home/sessions")
        context = json.dumps({
            "timestamp": "2026-11-30T10:15:08.795Z", "type": "turn_context",
            "payload": {"sandbox_policy": {"type": "danger-full-access"}, "approval_policy": "never"},
        }).encode() + b"\n"
        padding_event = b'{"type":"padding"}\n'
        for padding_size in (320 * 1024, 256 * 1024 - 20):
            with self.subTest(padding_size=padding_size):
                count, remainder = divmod(padding_size, len(padding_event))
                rollout.write_bytes(context + b" " * remainder + padding_event * count)
                self.assertEqual(self.engine._observed_permissions(THREAD, directory, 1796033701.0),
                                 {"sandbox_mode": "danger-full-access", "approval_policy": "never"})
                self.assertIsNone(self.engine._observed_permissions(THREAD, directory, 1796034000.0))

    def test_permission_diagnostics_reports_appserver_sandbox_approval_override(self):
        for read_only, yolo, expected in (
            (True, "", {"sandbox_mode": "read-only", "approval_policy": "never"}),
            (False, "1", {"sandbox_mode": "danger-full-access", "approval_policy": "never"}),
            (False, "", {}),
        ):
            with self.subTest(read_only=read_only, yolo=yolo), patch.dict(os.environ, CLAIVE_CODEX_YOLO=yolo):
                command = self.engine.build_command(self.request(steering=True, read_only=read_only))
                diagnostics = self.engine.permission_diagnostics({
                    "command": command,
                    "workspace": str(self.root),
                    "launch": {"model": CODEX_MODEL, "session_dir": str(self.root / "home/sessions"),
                               "session_logging": True},
                })
                self.assertEqual(diagnostics["explicit_overrides"], expected)

    def request(self, **overrides):
        values = dict(binary=str(self.binary), workspace=str(self.root), prompt_file=str(self.prompt),
                      session_id=None, provider="openai", model=CODEX_MODEL,
                      reasoning_effort="max", max_model_steps=None, read_only=False, web=False,
                      output_schema=None, session_logging=True, isolation={})
        values.update(overrides)
        return TurnRequest(**values)

    def test_registry_resolves_the_engine(self):
        self.assertIsInstance(get_engine("codex"), CodexEngine)
        self.assertEqual(self.engine.default_reasoning_effort, "xhigh")
        for model, effort in ((None, "xhigh"), ("gpt-6-luna", "max"), ("gpt-6.1-sol", "medium"), ("gpt-6.1-terra", "xhigh")):
            with self.subTest(model=model):
                self.assertEqual(self.engine.default_effort_for(model), effort)

    def test_turn_budget_preserves_exec_policy_unless_steering_is_explicit(self):
        with patch.dict(os.environ, {"CODEX_WORKER_BINARY": str(self.binary),
                                    "CLAIVE_DIR": str(self.root / "state")}):
            args = ["run", "--engine", "codex", "--workspace", str(self.root),
                    "--prompt-file", str(self.prompt), "--turn-timeout", "10"]
            path, state = cli.create_job(cli.parser().parse_args(args))
            self.assertFalse(state["launch"]["steering"])
            self.assertNotIn("--ignore-rules", state["command"])
            self.assertIn("--skip-git-repo-check", state["command"])
            state["status"] = "completed"
            cli.save(path / "state.json", state)
            _, enabled = cli.create_job(cli.parser().parse_args([*args, "--enable-steering"]))
            self.assertTrue(enabled["launch"]["steering"])
            self.assertTrue(any("codex_appserver.py" in arg for arg in enabled["command"]))

    def test_model_and_effort_are_locked(self):
        launch = dict(self.engine.resolve_launch(), binary=str(self.binary))
        self.assertEqual(launch["model"], "gpt-6.1-terra")
        self.engine.validate_launch(launch)
        for model in ("gpt-5.6-luna", "gpt-6-sol", None):
            with self.subTest(model=model):
                with self.assertRaisesRegex(ValueError, "installed Codex offers"):
                    self.engine.validate_launch(dict(launch, model=model))
                with self.assertRaisesRegex(ValueError, "installed Codex offers"):
                    self.engine.build_command(self.request(model=model))
        for effort in ("low", "high", "xhigh", "ultra"):
            with self.subTest(effort=effort):
                with self.assertRaisesRegex(ValueError, "locked"):
                    self.engine.build_command(self.request(model="gpt-6-luna", reasoning_effort=effort))

    def test_luna_accepts_medium_and_max(self):
        for effort in ("medium", "max"):
            for steering in (False, True):
                with self.subTest(effort=effort, steering=steering):
                    command = self.engine.build_command(
                        self.request(model="gpt-6-luna", reasoning_effort=effort, steering=steering))
                    flag = "--model" if steering else "-m"
                    self.assertEqual(command[command.index(flag) + 1], "gpt-6-luna")
                    self.assertIn(effort if steering else f'model_reasoning_effort="{effort}"', command)

    def test_sol_runs_at_low_to_xhigh_only(self):
        launch = dict(self.engine.resolve_launch(model="gpt-6.1-sol"), binary=str(self.binary))
        self.assertEqual(launch["model"], "gpt-6.1-sol")
        self.engine.validate_launch(launch)
        for effort in ("low", "medium", "high", "xhigh"):
            with self.subTest(effort=effort):
                command = self.engine.build_command(self.request(model="gpt-6.1-sol", reasoning_effort=effort))
                self.assertEqual(command[command.index("-m") + 1], "gpt-6.1-sol")
                self.assertIn(f'model_reasoning_effort="{effort}"', command)
                self.assertNotIn('model_reasoning_effort="max"', command)
                steered = self.engine.build_command(
                    self.request(model="gpt-6.1-sol", reasoning_effort=effort, steering=True))
                self.assertEqual(steered[steered.index("--effort") + 1], effort)
        for effort in ("max", "ultra"):
            with self.subTest(effort=effort):
                with self.assertRaisesRegex(ValueError, "locked to reasoning effort low or medium or high or xhigh "
                                                        "for gpt-6.1-sol"):
                    self.engine.build_command(self.request(model="gpt-6.1-sol", reasoning_effort=effort))
                with self.assertRaisesRegex(ValueError, "locked"):
                    self.engine.build_command(self.request(model="gpt-6.1-sol", reasoning_effort=effort, steering=True))

    def test_terra_launches_with_supported_efforts(self):
        model = "gpt-6.1-terra"
        self.engine.validate_launch(dict(self.engine.resolve_launch(model=model), binary=str(self.binary)))
        for effort in ("low", "medium", "high", "xhigh", "max", "ultra"):
            with self.subTest(effort=effort):
                for steering in (False, True):
                    command = self.engine.build_command(
                        self.request(model=model, reasoning_effort=effort, steering=steering))
                    flag = "--model" if steering else "-m"
                    self.assertEqual(command[command.index(flag) + 1], model)
                    self.assertIn(effort if steering else f'model_reasoning_effort="{effort}"', command)
        with self.assertRaisesRegex(ValueError, "locked"):
            self.engine.build_command(self.request(model=model, reasoning_effort="invalid"))

    def test_unsupported_options_are_rejected(self):
        launch = dict(self.engine.resolve_launch(), binary=str(self.binary))
        with self.assertRaises(ValueError):
            self.engine.validate_launch(dict(launch, output_schema="/x.json"))
        self.engine.validate_launch(dict(launch, isolation={"mode": "create"}))
        with self.assertRaises(ValueError):
            self.engine.validate_turn(self.request(max_model_steps=5))
        with self.assertRaises(ValueError):
            self.engine.validate_turn(self.request(provider="opencode2api"))

    def test_command_leaves_compaction_alone_and_resumes_a_known_thread(self):
        command = self.engine.build_command(self.request(read_only=True))
        self.assertNotIn("resume", command)
        self.assertFalse([part for part in command if "compact" in part])
        self.assertIn('model_reasoning_effort="max"', command)
        self.assertIn('sandbox_mode="read-only"', command)
        self.assertNotIn('web_search="live"', command)
        self.assertEqual(command[-2:], ["--", "--do the thing\n"])
        writer = self.engine.build_command(self.request(web=True))
        self.assertNotIn(YOLO, writer)
        self.assertIn('web_search="live"', writer)
        rollout = self.root / f"home/sessions/2026/10/08/rollout-2026-10-08T00-00-00-{THREAD}.jsonl"
        rollout.parent.mkdir(parents=True)
        rollout.write_text("")
        resumed = self.engine.build_command(self.request(session_id=THREAD))
        self.assertEqual(resumed[1:3], ["exec", "resume"])
        self.assertIn(THREAD, resumed)
        self.assertNotIn('web_search="live"', resumed)
        self.assertIn("--ephemeral", self.engine.build_command(
            self.request(session_id=None, session_logging=False)))

    def test_missing_requested_session_is_rejected(self):
        for steering in (False, True):
            with self.subTest(steering=steering):
                with self.assertRaisesRegex(ValueError, f"retained Codex session {THREAD} is unavailable"):
                    self.engine.build_command(self.request(session_id=THREAD, steering=steering))

    def test_configured_home_is_pinned_for_resume_and_usage(self):
        config_file = self.root / "config.json"
        home = self.root / "configured"
        sessions = home / "sessions"
        sessions.mkdir(parents=True)
        (sessions / f"rollout-fixture-{THREAD}.jsonl").write_text("")
        policy = {"binary": str(self.binary), "env": {"CODEX_HOME": str(home)}}
        config_file.write_text(json.dumps({"engines": {"codex": policy}}))
        with patch.dict(os.environ, CLAIVE_CONFIG=str(config_file), CLAIVE_DIR=str(self.root / "state")):
            args = cli.parser().parse_args(["run", "--engine", "codex", "--workspace", str(self.root),
                                            "--prompt-file", str(self.prompt), "--session-id", THREAD])
            _, state = cli.create_job(args)
            self.assertEqual(state["command"][1:3], ["exec", "resume"])
            policy["env"]["CODEX_HOME"] = str(self.root / "other")
            config_file.write_text(json.dumps({"engines": {"codex": policy}}))
            request = cli.turn_request(state)
            self.assertEqual(self.engine.child_env_for_turn(request)["CODEX_HOME"], str(home))
            self.assertEqual(self.engine.build_command(request)[1:3], ["exec", "resume"])
            self.assertEqual(self.engine.session_usage(state)["model_calls"], 0)

    def test_exec_applies_configured_provider_and_fast_mode(self):
        config_file = self.root / "config.json"
        config_file.write_text(json.dumps({"engines": {"codex": {"provider": "fixture", "service_tier": "fast"}}}))
        self.write_rollout()
        with patch.dict(os.environ, CLAIVE_CONFIG=str(config_file)):
            for session in (None, THREAD):
                command = self.engine.build_command(self.request(provider="fixture", session_id=session))
                self.assertIn('model_provider="fixture"', command)
                self.assertIn('service_tier="fast"', command)

    def test_fork_uses_app_server_thread_fork_for_both_turn_modes(self):
        forked = self.engine.build_command(self.request(fork_session_id=THREAD))
        self.assertIn("--fork", forked)
        self.assertEqual(forked[forked.index("--fork") + 1], THREAD)
        self.assertIn("--initial-prompt-file", forked)
        self.assertNotIn("--resume", forked)

        steered = self.engine.build_command(self.request(fork_session_id=THREAD, steering=True))
        self.assertIn("--fork", steered)
        self.assertNotIn("--resume", steered)
        self.assertNotIn("--initial-prompt-file", steered)

    def test_extra_args_are_refused_on_app_server_turns(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "config.json"
            config.write_text(json.dumps({"engines": {"codex": {"extra_args": ["--profile", "p"]}}}))
            with patch.dict(os.environ, {"CLAIVE_CONFIG": str(config)}):
                command = cli.build_command(self.engine, self.request())
                self.assertLess(command.index("--profile"), command.index("--"))
                with self.assertRaisesRegex(ValueError, "codex exec turns only"):
                    cli.build_command(self.engine, self.request(steering=True))

    def test_default_command_uses_native_permissions_and_web_settings(self):
        expected = [str(self.binary), "exec", "--json", "--skip-git-repo-check",
                    "-m", CODEX_MODEL, "-c", 'model_provider="openai"',
                    "-c", 'model_reasoning_effort="max"',
                    "--cd", str(self.root), "--", "--do the thing\n"]
        for value in ("", "0", "no", "off", "FALSE"):
            with self.subTest(value=value), patch.dict(os.environ, CLAIVE_CODEX_YOLO=value):
                self.assertEqual(self.engine.build_command(self.request()), expected)
        self.assertIn('web_search="live"', self.engine.build_command(self.request(web=True)))
        self.assertIn("--web", self.engine.build_command(self.request(web=True, steering=True)))

    def assert_yolo_is_explicit(self, shape):
        request = self.request(session_id=THREAD if "resume" in shape else None)
        plain = self.engine.build_command(request)
        self.assertEqual(plain[1:1 + len(shape)], shape)
        self.assertNotIn(YOLO, plain)
        for value in ("1", "on"):
            with self.subTest(value=value), patch.dict(os.environ, CLAIVE_CODEX_YOLO=value):
                yolo = self.engine.build_command(request)
                self.assertIn(YOLO, yolo)
                self.assertEqual([arg for arg in yolo if arg != YOLO], plain)

    def test_user_config_environment_overrides_policy_on_both_paths(self):
        config = self.root / "config.json"
        for enabled, env_value, use_profile in (
                (None, "", True), (None, "0", False), (False, "", False), (True, "", True),
                (True, "0", False), (True, "off", False), (False, "1", True), (False, "ON", True)):
            policy = {} if enabled is None else {"user_config": enabled}
            config.write_text(json.dumps({"engines": {"codex": policy}}))
            with self.subTest(enabled=enabled, env_value=env_value), patch.dict(
                    os.environ, CLAIVE_CONFIG=str(config), CLAIVE_CODEX_USE_USER_CONFIG=env_value):
                plain = self.engine.build_command(self.request())
                self.assertEqual("--ignore-user-config" not in plain, use_profile)
                self.assertEqual("--ignore-rules" not in plain, use_profile)
                steered = self.engine.build_command(self.request(steering=True))
                self.assertEqual("--ignore-user-config" not in steered, use_profile)

    def test_yolo_write_turn_bypasses_sandbox_on_exec(self):
        self.assert_yolo_is_explicit(["exec"])

    def test_yolo_write_turn_bypasses_sandbox_on_resume(self):
        self.write_rollout()
        self.assert_yolo_is_explicit(["exec", "resume"])

    def test_yolo_read_only_turn_stays_sandboxed(self):
        os.environ["CLAIVE_CODEX_YOLO"] = "1"
        for resumable in (False, True):
            with self.subTest(resume=resumable):
                if resumable:
                    self.write_rollout()
                command = self.engine.build_command(self.request(read_only=True, session_id=THREAD if resumable else None))
                self.assertIn('sandbox_mode="read-only"', command)
                self.assertIn('approval_policy="never"', command)
                self.assertNotIn(YOLO, command)

    def test_successful_check_replaces_earlier_failure(self):
        state = {"workspace": str(self.root)}
        for exit_code, status in ((1, "fail"), (0, "pass")):
            event = {"type": "item.completed", "item": {"type": "command_execution", "id": "check",
                     "command": "pytest tests/test_sample.py", "exit_code": exit_code}}
            for normalized in self.engine.normalize_event(event):
                cli.event_update(state, normalized)
            self.assertEqual(state["last_check"]["status"], status)
        self.assertEqual(state["turn_task_failures"], 1)

    def test_events_normalize_and_bind_the_thread(self):
        events = [
            {"type": "thread.started", "thread_id": THREAD},
            {"type": "item.completed", "item": {"type": "error", "message": "bad agent file"}},
            {"type": "turn.started"},
            {"type": "item.started", "item": {"type": "command_execution", "command": "cat a.txt"}},
            {"type": "item.completed", "item": {"type": "command_execution", "exit_code": 1}},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "banana"}},
            {"type": "turn.completed", "usage": {}},
        ]
        normalized = [item for event in events for item in self.engine.normalize_event(event)]
        self.assertEqual([item["type"] for item in normalized],
                         ["session_bound", "activity", "model_step", "tool_started", "task_warning",
                          "output_delta", "terminal_completed"])
        self.assertEqual(normalized[0]["session_id"], THREAD)
        self.assertEqual(normalized[-1]["text"], "banana")
        state = {"session_id": "claive-made", "steps": 0, "task_failures": 0}
        cli.event_update(state, normalized[0])
        self.assertEqual(state["session_id"], THREAD)

    def test_failed_turn_and_usage_limit(self):
        failed = self.engine.normalize_event({"type": "turn.failed", "error": {"message": "boom"}})
        self.assertEqual([item["type"] for item in failed], ["terminal_failed"])
        limited = self.engine.normalize_event(
            {"type": "turn.failed", "error": {"message": "You've hit your usage limit"}})
        self.assertEqual([item["type"] for item in limited], ["terminal_failed", "quota_exhausted"])


@unittest.skipUnless(hermetic.CODEX_MCP_LIVE, "set CLAIVE_CODEX_MCP_LIVE=1 with a native Satori profile")
class CodexNativeMcpChecks(unittest.TestCase):
    def test_model_can_read_source_with_inherited_codex_permissions(self):
        binary = hermetic.HOST_HOME / ".local/bin/codex"
        with tempfile.TemporaryDirectory(prefix="claive-codex-mcp-live-") as registry:
            env = dict(os.environ, CLAIVE_DIR=registry, CODEX_WORKER_BINARY=str(binary))
            prompt = (
                f"Call native Satori read_file exactly once on {REPO / 'bin/claivelib/engines/codex.py'}, "
                "start_line=1, end_line=1. Use no other tool and do not change any files. "
                "Return the exact source line or the actual MCP error."
            )
            for transport in ([], ["--enable-steering"]):
                with self.subTest(transport=transport):
                    command = [str(REPO / "bin/claive"), "run", "--engine", "codex",
                               "--workspace", str(REPO), "--turn-timeout", "45", "--prompt", prompt, *transport]
                    result = subprocess.run(command, env=env, text=True, capture_output=True, timeout=70)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    match = re.search(r"Worker ([a-f0-9]{12})", result.stdout)
                    self.assertIsNotNone(match, result.stdout)
                    worker_id = match.group(1)
                    job = Path(registry) / worker_id
                    events = [json.loads(line) for line in (job / "events.jsonl").read_text().splitlines()]
                    calls = [event.get("item", {}) for event in events if event.get("type") == "item.completed"]
                    self.assertTrue(any(call.get("type") == "mcp_tool_call" and call.get("server") == "satori"
                                        and call.get("tool") == "read_file" and call.get("status") == "completed"
                                        for call in calls), calls)
                    self.assertIn("Codex CLI engine", (job / "result.txt").read_text())
                    shown = subprocess.run([command[0], "show", worker_id, "--json"], env=env, text=True,
                                           capture_output=True, timeout=10, check=True)
                    permissions = json.loads(shown.stdout)["codex_permissions"]
                    self.assertTrue(permissions["inherits_user_config"])
                    self.assertEqual(permissions["explicit_overrides"], {})
                    self.assertIsNotNone(permissions["effective"])


if __name__ == "__main__":
    unittest.main()
