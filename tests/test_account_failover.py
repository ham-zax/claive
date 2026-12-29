"""Hermetic tests for per-engine account profile failover (6 Codex + 3 AGY slots)."""
import hermetic  # noqa: F401  (must run before claivelib reads the environment)
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "bin"))

from claivelib import accounts, config, telemetry
from claivelib.engines import get_engine
from claivelib.engines.codex import CODEX_MODEL

FAKE_CODEX = r"""#!/usr/bin/python3
import json, os, sys
from pathlib import Path

home = Path(os.environ.get("CODEX_HOME", ""))
log_path = Path(os.environ["FAKE_PROFILE_LOG"])
behavior_path = Path(os.environ["FAKE_PROFILE_BEHAVIOR"])
behaviors = json.loads(behavior_path.read_text())
profile = home.name
args = sys.argv[1:]
resume_id = None
if "resume" in args:
    idx = args.index("resume")
    for token in args[idx + 1:]:
        if token == "--":
            break
        if not token.startswith("-"):
            resume_id = token

model = args[args.index("-m") + 1] if "-m" in args else None
effort = None
for i, token in enumerate(args[:-1]):
    if token == "-c" and args[i + 1].startswith("model_reasoning_effort="):
        effort = args[i + 1].split("=", 1)[1].strip('"')

with log_path.open("a", encoding="utf-8") as stream:
    stream.write(json.dumps({
        "engine": "codex",
        "profile": profile,
        "home": str(home),
        "model": model,
        "effort": effort,
        "resume": resume_id,
    }) + "\n")

key = f"{profile}:t2" if resume_id and f"{profile}:t2" in behaviors else f"{profile}:{model}" if f"{profile}:{model}" in behaviors else profile
spec = behaviors.get(key, {"mode": "success"})
mode = spec["mode"]
thread_id = resume_id or spec.get("thread_id", f"11111111-1111-4111-8111-{abs(hash(profile)) % 10**12:012d}")

def emit(obj):
    print(json.dumps(obj), flush=True)

if mode == "credits_out":
    emit({"type": "thread.started", "thread_id": thread_id})
    emit({"type": "turn.started"})
    emit({"type": "turn.failed", "error": {"message": "Your workspace is out of credits."}})
    sys.exit(1)
if mode == "usage_limit":
    emit({"type": "thread.started", "thread_id": thread_id})
    emit({"type": "turn.started"})
    emit({"type": "turn.failed", "error": {"message": spec.get("message", "You have hit your usage limit.")}})
    sys.exit(1)
if mode == "model_access":
    emit({"type": "thread.started", "thread_id": thread_id})
    emit({"type": "turn.started"})
    emit({"type": "turn.failed", "error": {"message": "Your account does not have access to model " + str(model)}})
    sys.exit(1)
if mode == "policy_refusal":
    emit({"type": "thread.started", "thread_id": thread_id})
    emit({"type": "turn.started"})
    emit({"type": "turn.failed", "error": {"message": "Blocked by content policy violation"}})
    sys.exit(1)
if mode == "tool_then_usage_limit":
    emit({"type": "thread.started", "thread_id": thread_id})
    emit({"type": "turn.started"})
    emit({"type": "item.started", "item": {"id": "cmd-1", "type": "command_execution", "command": "echo hi"}})
    emit({"type": "item.completed", "item": {"id": "cmd-1", "type": "command_execution", "command": "echo hi", "exit_code": 0}})
    emit({"type": "turn.failed", "error": {"message": "You have hit your usage limit."}})
    sys.exit(1)
if mode == "output_then_credits_out":
    emit({"type": "thread.started", "thread_id": thread_id})
    emit({"type": "turn.started"})
    emit({"type": "item.completed", "item": {"id": "msg-1", "type": "agent_message", "text": "partial answer"}})
    emit({"type": "turn.failed", "error": {"message": "Your workspace is out of credits."}})
    sys.exit(1)
if mode == "generic_error":
    emit({"type": "thread.started", "thread_id": thread_id})
    emit({"type": "turn.started"})
    emit({"type": "turn.failed", "error": {"message": "unexpected internal failure"}})
    sys.exit(1)
if mode == "secret_auth_error":
    emit({"type": "thread.started", "thread_id": thread_id})
    emit({"type": "turn.started"})
    sys.stderr.write("HTTP 401 unauthorized token=sk-secretvalue1234567890abcdef\n")
    sys.stderr.flush()
    emit({"type": "turn.failed", "error": {"message": "HTTP 401 Unauthorized"}})
    sys.exit(1)
if mode == "success":
    rollout = home / "sessions" / "2026" / "12" / "19" / f"rollout-2026-12-19T00-00-00-{thread_id}.jsonl"
    rollout.parent.mkdir(parents=True, exist_ok=True)
    rollout.write_text("", encoding="utf-8")
    emit({"type": "thread.started", "thread_id": thread_id})
    emit({"type": "turn.started"})
    emit({"type": "item.completed", "item": {"id": "msg-1", "type": "agent_message", "text": f"ok:{profile}:{model}:{effort}"}})
    emit({"type": "turn.completed"})
    sys.exit(0)
sys.exit(2)
"""

FAKE_AGY = r"""#!/usr/bin/python3
import argparse, json, os, sys
from pathlib import Path

home = Path(os.environ.get("GEMINI_HOME", ""))
log_path = Path(os.environ["FAKE_PROFILE_LOG"])
behaviors = json.loads(Path(os.environ["FAKE_PROFILE_BEHAVIOR"]).read_text())
parser = argparse.ArgumentParser()
parser.add_argument("--output-format")
parser.add_argument("--model")
parser.add_argument("--conversation")
parser.add_argument("--json-schema")
parser.add_argument("--dangerously-skip-permissions", action="store_true")
parser.add_argument("-p", "--print", dest="prompt")
args = parser.parse_args()

profile = home.name
with log_path.open("a", encoding="utf-8") as stream:
    stream.write(json.dumps({
        "engine": "agy",
        "profile": profile,
        "home": str(home),
        "model": args.model,
        "conversation": args.conversation,
    }) + "\n")

key = f"{profile}:{args.model}" if f"{profile}:{args.model}" in behaviors else profile
spec = behaviors.get(key, {"mode": "success"})
mode = spec["mode"]
conv_id = args.conversation or spec.get("conv_id", f"conv-{profile}")

def emit(event, body, conv=None):
    row = {"event": event, event: body}
    if conv is not None:
        row["conversation_id"] = conv
    print(json.dumps(row), flush=True)

if mode == "rate_limit_stderr":
    sys.stderr.write("AGY_ERROR: " + json.dumps({"code": 429, "short_error": "Rate limit exceeded; retry-after: 120"}) + "\n")
    sys.stderr.flush()
    emit("init", {"model": args.model, "cwd": str(Path.cwd()), "tools": []}, conv=conv_id)
    emit("result", {"conversation_id": conv_id, "status": "ERROR", "finished_reason": "error", "response": "", "usage": None})
    sys.exit(1)
if mode == "model_access":
    sys.stderr.write("AGY_ERROR: " + json.dumps({"code": 403, "short_error": "Model not available for your account"}) + "\n")
    sys.stderr.flush()
    emit("init", {"model": args.model, "cwd": str(Path.cwd()), "tools": []}, conv=conv_id)
    emit("result", {"conversation_id": conv_id, "status": "ERROR", "finished_reason": "error", "response": "", "usage": None})
    sys.exit(1)
if mode == "model_step_then_quota":
    emit("init", {"model": args.model, "cwd": str(Path.cwd()), "tools": []}, conv=conv_id)
    usage = {"input_tokens": 10, "output_tokens": 5, "thinking_tokens": 0, "cache_read_tokens": 0, "total_tokens": 15}
    emit("step_update", {"conversation_id": conv_id, "step_index": 0, "state": "DONE", "step_type": "agent_response", "usage": usage})
    sys.stderr.write("AGY_ERROR: " + json.dumps({"code": 429, "short_error": "quota exceeded"}) + "\n")
    sys.stderr.flush()
    emit("result", {"conversation_id": conv_id, "status": "ERROR", "finished_reason": "error", "response": "", "usage": usage})
    sys.exit(1)
if mode == "success":
    emit("init", {"model": args.model, "cwd": str(Path.cwd()), "tools": []}, conv=conv_id)
    usage = {"input_tokens": 20, "output_tokens": 8, "thinking_tokens": 0, "cache_read_tokens": 0, "total_tokens": 28}
    answer = f"agy-ok:{profile}:{args.model}"
    emit("step_update", {"conversation_id": conv_id, "step_index": 0, "state": "ACTIVE", "step_type": "agent_response", "text_delta": answer})
    emit("step_update", {"conversation_id": conv_id, "step_index": 0, "state": "DONE", "step_type": "agent_response", "usage": usage})
    emit("result", {"conversation_id": conv_id, "status": "SUCCESS", "finished_reason": "completed", "response": answer, "usage": usage})
    sys.exit(0)
sys.exit(2)
"""


class AccountFailoverTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="claive-account-failover-")
        self.root = Path(self.temp.name)
        self.registry = self.root / "registry"
        self.workspace = self.root / "work"
        self.workspace.mkdir()
        self.prompt = self.root / "task.md"
        self.prompt.write_text("do narrow task\n", encoding="utf-8")
        self.cfg_path = self.root / "claive.json"
        self.call_log = self.root / "calls.jsonl"
        self.behaviors_file = self.root / "behaviors.json"
        self.behaviors_file.write_text("{}", encoding="utf-8")

        self.codex_bin = self.root / "fake-codex"
        self.codex_bin.write_text(FAKE_CODEX, encoding="utf-8")
        self.codex_bin.chmod(0o755)
        self.agy_bin = self.root / "fake-agy"
        self.agy_bin.write_text(FAKE_AGY, encoding="utf-8")
        self.agy_bin.chmod(0o755)

        self.codex_homes = []
        for idx in range(1, 7):
            home = self.root / f"codex-{idx}"
            home.mkdir()
            self.codex_homes.append({"id": f"codex-{idx}", "home": str(home)})

        self.agy_homes = []
        for idx in range(1, 4):
            home = self.root / f"agy-{idx}"
            home.mkdir()
            self.agy_homes.append({"id": f"agy-{idx}", "home": str(home)})

        self.env = {
            key: value for key, value in os.environ.items()
            if key not in {"CODEX_HOME", "GEMINI_HOME"}
        }
        self.env.update(
            CLAIVE_DIR=str(self.registry),
            CLAIVE_CONFIG=str(self.cfg_path),
            CODEX_WORKER_BINARY=str(self.codex_bin),
            AGY_WORKER_BINARY=str(self.agy_bin),
            FAKE_PROFILE_LOG=str(self.call_log),
            FAKE_PROFILE_BEHAVIOR=str(self.behaviors_file),
        )
        self.write_config()

    def tearDown(self):
        if self.registry.exists():
            import signal
            for folder in self.registry.iterdir():
                state_file = folder / "state.json"
                if not state_file.is_file():
                    continue
                try:
                    state = json.loads(state_file.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    continue
                for field in ("worker_pid", "supervisor_pid"):
                    if state.get(field) and state.get("status") in ("running", "cancelling", "starting", "idle"):
                        try:
                            os.killpg(state[field], signal.SIGKILL)
                        except (ProcessLookupError, PermissionError):
                            pass
        self.temp.cleanup()

    def write_config(self, *, codex_extra=None, agy_extra=None, codex_profiles=None, agy_profiles=None):
        codex_pool = {"cooldown_seconds": 900, "profiles": self.codex_homes if codex_profiles is None else codex_profiles}
        if codex_extra:
            codex_pool.update(codex_extra)
        agy_pool = {"cooldown_seconds": 900, "profiles": self.agy_homes if agy_profiles is None else agy_profiles}
        if agy_extra:
            agy_pool.update(agy_extra)
        data = {
            "engines": {
                "codex": {"account_profiles": codex_pool},
                "agy": {"account_profiles": agy_pool},
            }
        }
        self.cfg_path.write_text(json.dumps(data), encoding="utf-8")

    def set_behaviors(self, mapping):
        self.behaviors_file.write_text(json.dumps(mapping), encoding="utf-8")

    def calls(self):
        if not self.call_log.exists():
            return []
        return [json.loads(line) for line in self.call_log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def reset_calls(self):
        if self.call_log.exists():
            self.call_log.unlink()

    def run_cli(self, *args, env_extra=None, timeout=20):
        env = dict(self.env)
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [str(REPO / "bin/claive"), *args],
            env=env, text=True, capture_output=True, timeout=timeout,
        )

    def read_state(self, worker_id):
        return json.loads((self.registry / worker_id / "state.json").read_text(encoding="utf-8"))

    def worker_id_from(self, output):
        import re
        match = re.search(r"Worker ([0-9a-f]{12})", output)
        self.assertIsNotNone(match, f"no worker id in: {output!r}")
        return match.group(1)

    # ------------------------------------------------------- config validation

    def test_config_validation_accepts_six_codex_and_three_agy(self):
        loaded = config.validate(json.loads(self.cfg_path.read_text(encoding="utf-8")), self.cfg_path)
        self.assertEqual(len(loaded["engines"]["codex"]["account_profiles"]["profiles"]), 6)
        self.assertEqual(len(loaded["engines"]["agy"]["account_profiles"]["profiles"]), 3)

    def test_config_validation_rejects_credentials_duplicates_and_other_engines(self):
        base_home = str(self.root / "extra-a")
        other_home = str(self.root / "extra-b")
        invalid_cases = [
            {"engines": {"claude": {"account_profiles": {"profiles": [{"id": "c1", "home": base_home}]}}}},
            {"engines": {"pi": {"account_profiles": {"profiles": [{"id": "p1", "home": base_home}]}}}},
            {"engines": {"muse": {"account_profiles": {"profiles": [{"id": "m1", "home": base_home}]}}}},
            {"engines": {"codex": {"account_profiles": {"unknown": True, "profiles": [{"id": "c1", "home": base_home}]}}}},
            {"engines": {"codex": {"account_profiles": {"profiles": [{"id": "c1", "home": base_home, "api_key": "nope"}]}}}},
            {"engines": {"codex": {"account_profiles": {"profiles": [{"id": "c1", "home": base_home, "token": "nope"}]}}}},
            {"engines": {"codex": {"account_profiles": {"profiles": []}}}},
            {"engines": {"codex": {"account_profiles": {"profiles": [{"id": "c1", "home": "relative/path"}]}}}},
            {"engines": {"codex": {"account_profiles": {"profiles": [{"id": "c1", "home": base_home}, {"id": "C1", "home": other_home}]}}}},
            {"engines": {"codex": {"account_profiles": {"profiles": [{"id": "c1", "home": base_home}, {"id": "c2", "home": base_home}]}}}},
            {"engines": {"codex": {"account_profiles": {"cooldown_seconds": 0, "profiles": [{"id": "c1", "home": base_home}]}}}},
            {"engines": {"codex": {"account_profiles": {"cooldown_seconds": True, "profiles": [{"id": "c1", "home": base_home}]}}}},
            {"engines": {"codex": {"account_profiles": {"max_attempts": 0, "profiles": [{"id": "c1", "home": base_home}]}}}},
            {"engines": {"codex": {"account_profiles": {"max_attempts": True, "profiles": [{"id": "c1", "home": base_home}]}}}},
            {"engines": {"codex": {"account_profiles": {"enabled": "yes", "profiles": [{"id": "c1", "home": base_home}]}}}},
        ]
        for payload in invalid_cases:
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError):
                    config.validate(payload, self.cfg_path)

    # ---------------------------------------------------- 6 Codex live pattern

    def test_codex_six_slots_credits_out_then_succeeds_and_skips_cooling(self):
        # Mirrors live probes: 1-3 out of credits (steps=1, no output/tools), 4-5 ok, 6 usage limit.
        self.set_behaviors({
            "codex-1": {"mode": "credits_out"},
            "codex-2": {"mode": "credits_out"},
            "codex-3": {"mode": "credits_out"},
            "codex-4": {"mode": "success"},
            "codex-5": {"mode": "success"},
            "codex-6": {"mode": "usage_limit"},
        })
        result = self.run_cli(
            "run", "--engine", "codex", "--workspace", str(self.workspace),
            "--prompt-file", str(self.prompt), "--model", CODEX_MODEL,
            "--reasoning-effort", "low", "--no-fallback",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        wid = self.worker_id_from(result.stdout)
        state = self.read_state(wid)
        self.assertEqual(state["status"], "completed")
        self.assertEqual(state["model"], CODEX_MODEL)
        self.assertEqual(state["reasoning_effort"], "low")
        self.assertEqual(state["launch"]["account_profile"]["id"], "codex-4")
        self.assertEqual(state["launch"]["session_dir"], str(self.root / "codex-4/sessions"))
        self.assertFalse(state.get("fallbacks"))
        self.assertFalse(state.get("quota_exhausted"))
        self.assertEqual(
            [(c["profile"], c["model"], c["effort"]) for c in self.calls()],
            [
                ("codex-1", CODEX_MODEL, "low"),
                ("codex-2", CODEX_MODEL, "low"),
                ("codex-3", CODEX_MODEL, "low"),
                ("codex-4", CODEX_MODEL, "low"),
            ],
        )
        self.assertEqual(
            [(f["from_profile"], f["to_profile"], f["reason"]) for f in state["account_failovers"]],
            [
                ("codex-1", "codex-2", "quota"),
                ("codex-2", "codex-3", "quota"),
                ("codex-3", "codex-4", "quota"),
            ],
        )
        # Cooldown file permissions and privacy: no raw home paths or credentials.
        cd_file = self.registry / accounts.COOLDOWN_FILENAME
        self.assertEqual(stat.S_IMODE(cd_file.stat().st_mode), 0o600)
        cd_text = cd_file.read_text(encoding="utf-8")
        for item in self.codex_homes:
            self.assertNotIn(item["home"], cd_text)
        # Second launch skips cooling profiles 1-3 and goes straight to codex-4.
        self.reset_calls()
        second = self.run_cli(
            "run", "--engine", "codex", "--workspace", str(self.workspace),
            "--prompt-file", str(self.prompt), "--model", CODEX_MODEL, "--reasoning-effort", "low",
        )
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        self.assertEqual([c["profile"] for c in self.calls()], ["codex-4"])

        # Now codex-4 and codex-6 hit usage limit -> codex-5 succeeds.
        self.reset_calls()
        self.set_behaviors({
            "codex-4": {"mode": "usage_limit"},
            "codex-5": {"mode": "success"},
            "codex-6": {"mode": "usage_limit"},
        })
        third = self.run_cli(
            "run", "--engine", "codex", "--workspace", str(self.workspace),
            "--prompt-file", str(self.prompt), "--model", CODEX_MODEL, "--reasoning-effort", "low",
        )
        self.assertEqual(third.returncode, 0, third.stdout + third.stderr)
        self.assertEqual([c["profile"] for c in self.calls()], ["codex-4", "codex-5"])

        # Now codex-5 also hits usage limit -> codex-6 hits usage limit -> exhausted cleanly.
        self.reset_calls()
        self.set_behaviors({
            "codex-5": {"mode": "usage_limit"},
            "codex-6": {"mode": "usage_limit"},
        })
        exhausted = self.run_cli(
            "run", "--engine", "codex", "--workspace", str(self.workspace),
            "--prompt-file", str(self.prompt), "--model", CODEX_MODEL, "--reasoning-effort", "low",
        )
        self.assertNotEqual(exhausted.returncode, 0)
        self.assertEqual([c["profile"] for c in self.calls()], ["codex-5", "codex-6"])
        ex_id = self.worker_id_from(exhausted.stdout)
        ex_state = self.read_state(ex_id)
        self.assertTrue(ex_state["quota_exhausted"])
        self.assertEqual(ex_state["failure_kind"], "quota")
        self.assertEqual(ex_state["account_failover_exhausted"]["attempted"], ["codex-5", "codex-6"])
        self.assertEqual(ex_state["account_failover_exhausted"]["skipped_cooling"],
                         ["codex-1", "codex-2", "codex-3", "codex-4"])

        # All 6 cooling -> launch refuses immediately without touching any profile or default ~/.codex.
        self.reset_calls()
        blocked = self.run_cli(
            "run", "--engine", "codex", "--workspace", str(self.workspace),
            "--prompt-file", str(self.prompt), "--model", CODEX_MODEL, "--reasoning-effort", "low",
        )
        self.assertNotEqual(blocked.returncode, 0)
        self.assertIn("account profiles exhausted for codex", blocked.stderr)
        self.assertEqual(self.calls(), [])

        # Verify show and engines output stay concise and safe.
        shown = self.run_cli("show", wid).stdout
        self.assertIn("Account profile: codex-4 (CODEX_HOME)", shown)
        self.assertIn("Account failover codex-1 -> codex-2: quota", shown)
        engines_out = self.run_cli("engines", "--json").stdout
        codex_row = next(r for r in json.loads(engines_out)["engines"] if r["engine"] == "codex")
        self.assertEqual(codex_row["account_profiles"]["count"], 6)
        self.assertEqual(codex_row["account_profiles"]["env"], "CODEX_HOME")

    def test_codex_max_attempts_bounds_failover_and_expiry_reenables_profile(self):
        self.write_config(codex_extra={"max_attempts": 2, "cooldown_seconds": 1})
        self.set_behaviors({f"codex-{i}": {"mode": "credits_out"} for i in range(1, 7)})
        result = self.run_cli(
            "run", "--engine", "codex", "--workspace", str(self.workspace),
            "--prompt-file", str(self.prompt), "--model", CODEX_MODEL, "--reasoning-effort", "low",
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual([c["profile"] for c in self.calls()], ["codex-1", "codex-2"])
        wid = self.worker_id_from(result.stdout)
        ex = self.read_state(wid)["account_failover_exhausted"]
        self.assertEqual(ex["max_attempts"], 2)
        self.assertEqual(ex["attempted"], ["codex-1", "codex-2"])

        # After cooldown expires, codex-1 is eligible again.
        time.sleep(1.1)
        self.reset_calls()
        self.set_behaviors({"codex-1": {"mode": "success"}})
        recovered = self.run_cli(
            "run", "--engine", "codex", "--workspace", str(self.workspace),
            "--prompt-file", str(self.prompt), "--model", CODEX_MODEL, "--reasoning-effort", "low",
        )
        self.assertEqual(recovered.returncode, 0, recovered.stdout + recovered.stderr)
        self.assertEqual([c["profile"] for c in self.calls()], ["codex-1"])

    def test_missing_profile_home_skips_without_spawn(self):
        missing = self.root / "codex-missing"
        profiles = [{"id": "codex-missing", "home": str(missing)}, *self.codex_homes[:2]]
        self.write_config(codex_profiles=profiles)
        self.set_behaviors({"codex-1": {"mode": "success"}})
        result = self.run_cli(
            "run", "--engine", "codex", "--workspace", str(self.workspace),
            "--prompt-file", str(self.prompt), "--model", CODEX_MODEL, "--reasoning-effort", "low",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual([c["profile"] for c in self.calls()], ["codex-1"])
        state = self.read_state(self.worker_id_from(result.stdout))
        self.assertEqual(state["account_failovers"][0]["reason"], "profile_missing")

    # ---------------------------------------------------- 3 AGY Hydrogen Low

    def test_agy_three_slots_hydrogen_low_failover_and_model_scoped_cooldown(self):
        self.set_behaviors({
            "agy-1": {"mode": "rate_limit_stderr"},
            "agy-2:gemini-4-hydrogen-low": {"mode": "model_access"},
            "agy-2:gemini-3.8-flash-low": {"mode": "success"},
            "agy-3": {"mode": "success"},
        })
        result = self.run_cli(
            "run", "--engine", "agy", "--workspace", str(self.workspace),
            "--prompt-file", str(self.prompt), "--model", "gemini-4-hydrogen-low", "--no-fallback",
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        wid = self.worker_id_from(result.stdout)
        state = self.read_state(wid)
        self.assertEqual(state["model"], "gemini-4-hydrogen-low")
        self.assertEqual(state["reasoning_effort"], "low")
        self.assertEqual(state["launch"]["account_profile"]["id"], "agy-3")
        self.assertEqual(
            [(c["profile"], c["model"]) for c in self.calls()],
            [
                ("agy-1", "gemini-4-hydrogen-low"),
                ("agy-2", "gemini-4-hydrogen-low"),
                ("agy-3", "gemini-4-hydrogen-low"),
            ],
        )
        # retry-after: 120 should bound agy-1 cooldown below default 900s.
        entries = accounts.read_cooldowns(base=self.registry)
        cd1 = entries["agy:agy-1"]
        self.assertLessEqual(cd1["until"] - cd1["recorded_at"], 125)
        # model_access cooldown on agy-2 is scoped to gemini-4-hydrogen-low, not gemini-3.8-flash-low.
        self.reset_calls()
        other_model = self.run_cli(
            "run", "--engine", "agy", "--workspace", str(self.workspace),
            "--prompt-file", str(self.prompt), "--model", "gemini-3.8-flash-low",
        )
        self.assertEqual(other_model.returncode, 0, other_model.stdout + other_model.stderr)
        self.assertEqual([c["profile"] for c in self.calls()], ["agy-2"])

    def test_agy_all_three_hydrogen_low_slots_pass_when_pinned(self):
        self.set_behaviors({f"agy-{i}": {"mode": "success"} for i in range(1, 4)})
        for item in self.agy_homes:
            self.reset_calls()
            result = self.run_cli(
                "run", "--engine", "agy", "--workspace", str(self.workspace),
                "--prompt-file", str(self.prompt), "--model", "gemini-4-hydrogen-low",
                env_extra={"GEMINI_HOME": item["home"]},
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual([c["home"] for c in self.calls()], [item["home"]])
            state = self.read_state(self.worker_id_from(result.stdout))
            self.assertIn("GEMINI_HOME", state["account_pinned"])

    # ------------------------------------------------- pinning & no-replay

    def test_env_override_pins_codex_and_blocks_failover(self):
        pinned_home = self.root / "codex-1"
        self.set_behaviors({"codex-1": {"mode": "credits_out"}, "codex-2": {"mode": "success"}})
        result = self.run_cli(
            "run", "--engine", "codex", "--workspace", str(self.workspace),
            "--prompt-file", str(self.prompt), "--model", CODEX_MODEL, "--reasoning-effort", "low",
            env_extra={"CODEX_HOME": str(pinned_home)},
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual([c["home"] for c in self.calls()], [str(pinned_home)])
        state = self.read_state(self.worker_id_from(result.stdout))
        self.assertIn("CODEX_HOME", state["account_pinned"])

    def test_config_env_override_and_chatgpt_web_pin(self):
        pin = accounts.pinned_reason("codex", env={}, engine_env={"CODEX_HOME": "/tmp/x"}, model=CODEX_MODEL)
        self.assertIn("engines.codex.env.CODEX_HOME", pin)
        pin_web = accounts.pinned_reason("codex", env={}, engine_env={}, model="chatgpt-web")
        self.assertIn("chatgpt-web", pin_web)
        pin_fork = accounts.pinned_reason("codex", env={}, engine_env={}, model=CODEX_MODEL, fork_session_id="abc")
        self.assertIn("fork", pin_fork)
        pin_sid = accounts.pinned_reason("codex", env={}, engine_env={}, model=CODEX_MODEL, session_id="abc")
        self.assertIn("session", pin_sid)

    def test_no_replay_after_tool_output_or_model_completion_or_ambiguous_errors(self):
        cases = [
            ("codex", "tool_then_usage_limit", True),
            ("codex", "output_then_credits_out", True),
            ("codex", "policy_refusal", False),
            ("codex", "generic_error", False),
        ]
        for engine, mode, expect_cooldown in cases:
            with self.subTest(engine=engine, mode=mode):
                cd_file = self.registry / accounts.COOLDOWN_FILENAME
                if cd_file.exists():
                    cd_file.unlink()
                self.reset_calls()
                self.set_behaviors({"codex-1": {"mode": mode}, "codex-2": {"mode": "success"}})
                res = self.run_cli(
                    "run", "--engine", "codex", "--workspace", str(self.workspace),
                    "--prompt-file", str(self.prompt), "--model", CODEX_MODEL, "--reasoning-effort", "low",
                )
                self.assertNotEqual(res.returncode, 0)
                self.assertEqual([c["profile"] for c in self.calls()], ["codex-1"])
                entries = accounts.read_cooldowns(base=self.registry)
                self.assertEqual("codex:codex-1" in entries, expect_cooldown)

        # AGY completed model_step followed by quota error must not replay, but must cool down.
        self.reset_calls()
        self.set_behaviors({"agy-1": {"mode": "model_step_then_quota"}, "agy-2": {"mode": "success"}})
        res = self.run_cli(
            "run", "--engine", "agy", "--workspace", str(self.workspace),
            "--prompt-file", str(self.prompt), "--model", "gemini-4-hydrogen-low",
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual([c["profile"] for c in self.calls()], ["agy-1"])
        self.assertIn("agy:agy-1", accounts.read_cooldowns(base=self.registry))

    def test_shared_policy_restriction_is_not_bypassed(self):
        data = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        data["engines"]["codex"]["disabled_models"] = [CODEX_MODEL]
        self.cfg_path.write_text(json.dumps(data), encoding="utf-8")
        res = self.run_cli(
            "run", "--engine", "codex", "--workspace", str(self.workspace),
            "--prompt-file", str(self.prompt), "--model", CODEX_MODEL,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("explicitly disabled", res.stderr)
        self.assertEqual(self.calls(), [])

    # --------------------------------------- reusable worker & retention

    def test_reusable_codex_worker_is_not_carried_over_a_different_transcript(self):
        self.set_behaviors({
            "codex-1": {"mode": "credits_out"},
            "codex-2": {"mode": "credits_out"},
            "codex-3": {"mode": "credits_out"},
            "codex-4": {"mode": "success", "thread_id": "44444444-4444-4444-8444-444444444444"},
            "codex-4:t2": {"mode": "usage_limit"},
            "codex-5": {"mode": "success"},
        })
        opened = self.run_cli(
            "open", "--detach", "--engine", "codex", "--workspace", str(self.workspace),
            "--prompt-file", str(self.prompt), "--model", CODEX_MODEL, "--reasoning-effort", "low",
        )
        self.assertEqual(opened.returncode, 0, opened.stdout + opened.stderr)
        wid = self.worker_id_from(opened.stdout)
        waited = self.run_cli("wait", wid)
        self.assertEqual(waited.returncode, 0, waited.stdout + waited.stderr)
        state = self.read_state(wid)
        self.assertEqual(state["launch"]["account_profile"]["id"], "codex-4")
        self.assertEqual(state["session_id"], "44444444-4444-4444-8444-444444444444")

        # codex-5 holds another version of this conversation, so turn 2 must fail on codex-4.
        name = "sessions/2026/12/19/rollout-2026-12-19T00-00-00-44444444-4444-4444-8444-444444444444.jsonl"
        conflict = Path(self.codex_homes[4]["home"]) / name
        conflict.parent.mkdir(parents=True, exist_ok=True)
        conflict.write_text("another conversation\n")
        self.reset_calls()
        follow = self.run_cli("followup", wid, "--prompt", "next turn")
        self.assertEqual(follow.returncode, 0, follow.stdout + follow.stderr)
        waited2 = self.run_cli("wait", wid)
        self.assertNotEqual(waited2.returncode, 0)
        self.assertEqual(
            [(c["profile"], c["resume"]) for c in self.calls()],
            [("codex-4", "44444444-4444-4444-8444-444444444444")],
        )
        after = self.read_state(wid)
        self.assertEqual(after["launch"]["account_profile"]["id"], "codex-4")
        self.assertEqual(after["session_id"], "44444444-4444-4444-8444-444444444444")
        self.assertIn("could not change account", after["error"])
        self.assertEqual(conflict.read_text(), "another conversation\n")
        self.assertIn("codex:codex-4", accounts.read_cooldowns(base=self.registry))
        self.run_cli("close", wid)

    def test_reusable_codex_worker_carries_its_session_to_the_next_account(self):
        thread = "44444444-4444-4444-8444-444444444444"
        self.set_behaviors({
            "codex-1": {"mode": "success", "thread_id": thread},
            "codex-1:t2": {"mode": "usage_limit"},
            "codex-2": {"mode": "success", "thread_id": thread},
        })
        homes = {item["id"]: Path(item["home"]) for item in self.codex_homes}
        relative = Path("sessions/2026/12/19") / f"rollout-2026-12-19T00-00-00-{thread}.jsonl"
        opened = self.run_cli(
            "open", "--detach", "--engine", "codex", "--workspace", str(self.workspace),
            "--prompt-file", str(self.prompt), "--model", CODEX_MODEL, "--reasoning-effort", "low",
        )
        wid = self.worker_id_from(opened.stdout)
        self.run_cli("wait", wid)
        transcript = homes["codex-1"] / relative
        transcript.write_text("first turn\n")

        self.reset_calls()
        self.run_cli("followup", wid, "--prompt", "next turn")
        waited = self.run_cli("wait", wid)
        self.assertEqual(waited.returncode, 0, waited.stdout + waited.stderr)
        self.assertEqual([(c["profile"], c["resume"]) for c in self.calls()],
                         [("codex-1", thread), ("codex-2", thread)])
        after = self.read_state(wid)
        self.assertEqual((after["launch"]["account_profile"]["id"], after["session_id"]), ("codex-2", thread))
        self.assertTrue((homes["codex-2"] / relative).is_file())

        # Once codex-2 is known to be cooling, the next turn moves before it is sent.
        accounts.clear_cooldown("codex", {"id": "codex-1"}, base=self.registry)
        accounts.record_cooldown("codex", {"id": "codex-2", "home": str(homes["codex-2"])}, "quota", 600,
                                 base=self.registry)
        (homes["codex-2"] / relative).write_text("first turn\nsecond turn\n")
        self.set_behaviors({"codex-1": {"mode": "success", "thread_id": thread}})
        self.reset_calls()
        self.run_cli("followup", wid, "--prompt", "third turn")
        self.assertEqual(self.run_cli("wait", wid).returncode, 0)
        self.assertEqual([(c["profile"], c["resume"]) for c in self.calls()], [("codex-1", thread)])
        self.run_cli("close", wid)

    def test_carrying_a_session_replaces_an_older_copy(self):
        thread = "44444444-4444-4444-8444-444444444444"
        name = f"sessions/rollout-x-{thread}.jsonl"
        one, two = self.root / "one", self.root / "two"
        (one / "sessions").mkdir(parents=True)
        for text in ("a\n", "a\nb\n"):
            (one / name).write_text(text)
            get_engine("codex").carry_session(thread, one, two)
            self.assertEqual((two / name).read_text(), text)
        self.assertEqual([item.name for item in (two / "sessions").iterdir()], [Path(name).name])

    def test_carrying_a_session_never_overwrites_a_different_transcript(self):
        thread = "44444444-4444-4444-8444-444444444444"
        name = f"sessions/rollout-x-{thread}.jsonl"
        one, two = self.root / "one", self.root / "two"
        for home, text in ((one, "a\nb\n"), (two, "a\nX\n")):
            (home / "sessions").mkdir(parents=True)
            (home / name).write_text(text)
        with self.assertRaisesRegex(ValueError, "different transcript"):
            get_engine("codex").carry_session(thread, one, two)
        self.assertEqual((two / name).read_text(), "a\nX\n")

    def test_reusable_agy_worker_retains_winning_profile(self):
        self.set_behaviors({
            "agy-1": {"mode": "rate_limit_stderr"},
            "agy-2": {"mode": "success", "conv_id": "conv-agy-2"},
            "agy-3": {"mode": "success"},
        })
        opened = self.run_cli(
            "open", "--detach", "--engine", "agy", "--workspace", str(self.workspace),
            "--prompt-file", str(self.prompt), "--model", "gemini-4-hydrogen-low",
        )
        self.assertEqual(opened.returncode, 0, opened.stdout + opened.stderr)
        wid = self.worker_id_from(opened.stdout)
        waited = self.run_cli("wait", wid)
        self.assertEqual(waited.returncode, 0, waited.stdout + waited.stderr)
        self.assertEqual(self.read_state(wid)["launch"]["account_profile"]["id"], "agy-2")
        self.assertEqual(self.read_state(wid)["session_id"], "conv-agy-2")

        self.reset_calls()
        follow = self.run_cli("followup", wid, "--prompt", "next agy turn")
        self.assertEqual(follow.returncode, 0, follow.stdout + follow.stderr)
        waited2 = self.run_cli("wait", wid)
        self.assertEqual(waited2.returncode, 0, waited2.stdout + waited2.stderr)
        self.assertEqual(
            [(c["profile"], c["model"], c["conversation"]) for c in self.calls()],
            [("agy-2", "gemini-4-hydrogen-low", "conv-agy-2")],
        )
        self.run_cli("close", wid)

    # --------------------------------------- coordination with fallback_models

    def test_model_fallback_runs_only_after_model_access_exhaustion_not_quota_exhaustion(self):
        # model_access exhausted on m1 across all 3 AGY profiles -> falls back to m2 on agy-1!
        self.set_behaviors({
            f"agy-{i}:gemini-4-hydrogen-low": {"mode": "model_access"} for i in range(1, 4)
        } | {f"agy-{i}:gemini-3.8-flash-low": {"mode": "success"} for i in range(1, 4)})
        res = self.run_cli(
            "run", "--engine", "agy", "--workspace", str(self.workspace),
            "--prompt-file", str(self.prompt), "--model", "gemini-4-hydrogen-low",
            "--fallback-models", "gemini-3.8-flash-low",
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        state = self.read_state(self.worker_id_from(res.stdout))
        self.assertEqual(state["model"], "gemini-3.8-flash-low")
        self.assertEqual(state["launch"]["account_profile"]["id"], "agy-1")
        self.assertEqual([f["model"] for f in state["fallbacks"]], ["gemini-4-hydrogen-low"])

        # quota exhaustion across all Codex profiles suppresses same-engine fallback_models.
        self.reset_calls()
        self.set_behaviors({f"codex-{i}": {"mode": "usage_limit"} for i in range(1, 7)})
        res_q = self.run_cli(
            "run", "--engine", "codex", "--workspace", str(self.workspace),
            "--prompt-file", str(self.prompt), "--model", CODEX_MODEL,
            "--reasoning-effort", "low", "--fallback-models", "gpt-6.1-sol",
        )
        self.assertNotEqual(res_q.returncode, 0)
        q_state = self.read_state(self.worker_id_from(res_q.stdout))
        self.assertFalse(q_state.get("fallbacks"))
        self.assertEqual(len(self.calls()), 6)

    # ------------------------------------------------- safe telemetry

    def test_telemetry_redacts_secrets_and_omits_paths(self):
        secret = "sk-secretvalue1234567890abcdef"
        self.set_behaviors({"codex-1": {"mode": "secret_auth_error"}, "codex-2": {"mode": "success"}})
        res = self.run_cli(
            "run", "--engine", "codex", "--workspace", str(self.workspace),
            "--prompt-file", str(self.prompt), "--model", CODEX_MODEL, "--reasoning-effort", "low",
        )
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        events = telemetry.read_events(base=self.registry, event_type="account_failover")
        self.assertEqual(len(events), 1)
        raw = json.dumps(events[0])
        self.assertNotIn(secret, raw)
        self.assertNotIn(str(self.root / "codex-1"), raw)
        self.assertEqual(events[0]["from_profile"], "codex-1")
        self.assertEqual(events[0]["to_profile"], "codex-2")
        self.assertEqual(events[0]["reason"], "auth")
        summary = telemetry.summarize(telemetry.read_events(base=self.registry))
        self.assertEqual(summary["account_failover_events"], 1)
        self.assertIn("account_failovers 1", telemetry.format_summary(summary))
        tail = self.run_cli("telemetry", "tail", "--event", "account_failover")
        self.assertEqual(tail.returncode, 0, tail.stderr)
        self.assertIn("codex-1 -> codex-2 (auth)", tail.stdout)

    def test_classify_failure_workspace_unavailable_and_ambiguous(self):
        self.assertEqual(
            accounts.classify_failure("codex", state={"terminal_reason": "Workspace is unavailable"}),
            "workspace_unavailable",
        )
        self.assertEqual(
            accounts.classify_failure("codex", state={"terminal_reason": "Your workspace is out of credits."}),
            "quota",
        )
        self.assertEqual(
            accounts.classify_failure("agy", state={"terminal_reason": "Rate limit exceeded; retry-after: 120"}),
            "rate_limit",
        )
        blocked_messages = (
            "provider-wide rate limit",
            "organization policy: model unavailable",
            "request timed out after rate limit",
            "global rate limit across all accounts",
            "request timed out after usage limit",
            "shared quota exhausted across all accounts",
            "admin policy blocked model access",
            "deadline exceeded while waiting for rate limit",
        )
        for engine in ("codex", "agy"):
            for msg in blocked_messages:
                with self.subTest(engine=engine, msg=msg):
                    self.assertIsNone(
                        accounts.classify_failure(engine, state={"terminal_reason": msg}),
                    )
        # Even if quota_exhausted was already flagged, ambiguous/shared/policy markers still block failover.
        self.assertIsNone(
            accounts.classify_failure(
                "codex",
                state={"quota_exhausted": True, "terminal_reason": "request timed out after usage limit"},
            ),
        )
        self.assertIsNone(
            accounts.classify_failure("codex", state={"failure_kind": "timeout", "terminal_reason": "usage limit"}),
        )
        self.assertIsNone(
            accounts.classify_failure("codex", state={"malformed_events": 1, "terminal_reason": "usage limit"}),
        )
        self.assertIsNone(
            accounts.classify_failure("agy", state={"terminal_reason": "context length exceeded"}),
        )


if __name__ == "__main__":
    unittest.main()
