"""Exercise the real Claive supervisor against a deterministic Codex App Server protocol fixture."""
import hermetic  # noqa: F401
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
from claivelib.engines.codex import CodexEngine
from claivelib.engine import TurnRequest

THREAD = "01a12e77-d81b-7c61-8ceb-22cbea15eb32"
TURN = "01a12e77-d81b-7c61-8ceb-22cbea15eb33"

FIXTURE = '''#!/usr/bin/env python3
import json,os,sys,time
from pathlib import Path
THREAD="01a12e77-d81b-7c61-8ceb-22cbea15eb32"
TURN="01a12e77-d81b-7c61-8ceb-22cbea15eb33"
MODEL=os.environ.get("CODEX_FIXTURE_MODEL","gpt-6.1-terra")
assert not any("project_doc_max_bytes" in arg for arg in sys.argv)
if "CODEX_FIXTURE_USER_CONFIG" in os.environ:
 home=Path(os.environ["CODEX_HOME"])
 native=os.environ["CODEX_FIXTURE_USER_CONFIG"]=="1"
 assert (home==Path(os.environ["CODEX_FIXTURE_ORIGINAL_HOME"]))==native
 assert (home/"skills").exists()
 for name in ("config.toml", "AGENTS.md", "hooks.json", "rules"):
  assert (home/name).exists()==native, name
 assert not any(arg.startswith(("sandbox_mode=", "approval_policy=", "web_search=")) for arg in sys.argv)
def emit(v):print(json.dumps(v),flush=True)
for line in sys.stdin:
 m=json.loads(line);method=m.get("method");identifier=m.get("id")
 if method=="initialize":emit(dict(id=identifier,result={"userAgent":"fixture"}))
 if method in ("thread/start","thread/resume"):
  assert m["params"]["model"]==MODEL and m["params"]["modelProvider"]==os.environ.get("CODEX_FIXTURE_PROVIDER","openai")
  if "CODEX_FIXTURE_USER_CONFIG" in os.environ:
   assert "sandbox" not in m["params"] and "approvalPolicy" not in m["params"]
  if method=="thread/resume":assert m["params"]["threadId"]==THREAD
  if not m["params"].get("ephemeral"):
   (Path(os.environ["CODEX_HOME"])/"sessions").mkdir(parents=True,exist_ok=True)
  emit(dict(id=identifier,result={"thread":{"id":THREAD}}))
 if method=="turn/start":
  assert m["params"]["threadId"]==THREAD
  assert m["params"].get("serviceTier")==os.environ.get("CODEX_FIXTURE_TIER")
  if os.environ.get("CODEX_FIXTURE_REAP"):
   reader,writer=os.pipe()
   parent=os.fork()
   if parent==0:
    os.close(reader)
    zombie=os.fork()
    if zombie==0: os._exit(0)
    os.waitid(os.P_PID,zombie,os.WEXITED|os.WNOWAIT)
    os.write(writer,str(zombie).encode())
    os._exit(0)
   os.close(writer)
   os.waitpid(parent,0)
   zombie=int(os.read(reader,64))
   os.close(reader)
   deadline=time.monotonic()+3
   while os.path.exists(f"/proc/{zombie}") and time.monotonic()<deadline:
    time.sleep(0.01)
   assert not os.path.exists(f"/proc/{zombie}"), "App Server descendant was not reaped"
  emit(dict(id=identifier,result={"turn":{"id":TURN,"status":"inProgress"}}))
  emit(dict(method="turn/started",params={"threadId":THREAD,"turn":{"id":TURN,"status":"inProgress"}}))
  emit(dict(method="item/started",params={"threadId":THREAD,"turnId":TURN,"item":{"type":"commandExecution","id":"toolA","command":"echo running"}}))
 if method=="turn/steer":
  assert m["params"]["threadId"]==THREAD and m["params"]["expectedTurnId"]==TURN
  message=m["params"]["input"][0]["text"]
  if message=="reject":emit(dict(id=identifier,error={"code":-32602,"message":"not steerable"}));continue
  if message=="no-ack":
   emit(dict(method="turn/completed",params={"threadId":THREAD,"turn":{"id":TURN,"status":"completed"}}));break
  emit(dict(id=identifier,result={"turnId":TURN}))
  emit(dict(method="item/completed",params={"threadId":THREAD,"turnId":TURN,"item":{"type":"agentMessage","id":"messageA","text":"steered "+message}}))
  emit(dict(method="turn/completed",params={"threadId":THREAD,"turn":{"id":TURN,"status":"completed"}}));break
'''


class CodexSteeringChecks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="claive-codex-steer-")
        self.addCleanup(self.tmp.cleanup)
        self.workspace = Path(self.tmp.name)
        self.binary = self.workspace / "codex"
        self.binary.write_text(FIXTURE)
        self.binary.chmod(0o755)
        self.prompt = self.workspace / "prompt.md"
        self.prompt.write_text("work on task")
        self.home = self.workspace / "codex-home"
        self.home.mkdir()
        self.registry = self.workspace / "state"
        self.env = dict(os.environ, CLAIVE_DIR=str(self.registry), CODEX_HOME=str(self.home),
                        CODEX_WORKER_BINARY=str(self.binary))
        self.launcher = str(Path(__file__).resolve().parents[1] / "bin" / "claive")
        self.identifiers = []
        self.addCleanup(self.stop)

    def cli(self, *args):
        return subprocess.run([self.launcher, *args], env=self.env, capture_output=True, text=True, timeout=16)

    def stop(self):
        for identifier in self.identifiers:
            self.cli("cancel", identifier)
            self.cli("wait", identifier, "--timeout", "4")

    def launch(self, action="start", *extra):
        args = [action, "--engine", "codex", "--enable-steering", "--workspace", str(self.workspace),
                "--prompt-file", str(self.prompt), *extra]
        if action == "open":
            args.append("--detach")
        result = self.cli(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        identifier = re.search(r"Worker ([0-9a-f]{12})", result.stdout)[1]
        self.identifiers.append(identifier)
        for _ in range(100):
            state = json.loads(self.cli("show", identifier, "--json").stdout)
            if state.get("last_event") == "item.started" and state.get("status") == "running":
                return identifier
            time.sleep(0.03)
        self.fail(f"Codex app server turn did not start: {state}")

    def test_default_effort_for_each_codex_model(self):
        for model, effort in (("gpt-6.1-terra", "xhigh"), ("gpt-6-luna", "max"), ("gpt-6.1-sol", "medium")):
            with self.subTest(model=model):
                self.env["CODEX_FIXTURE_MODEL"] = model
                extra = () if model == "gpt-6.1-terra" else ("--model", model)
                state = json.loads(self.cli("show", self.launch("start", *extra), "--json").stdout)
                self.assertEqual((state["model"], state["reasoning_effort"]), (model, effort))
                self.assertEqual(state["command"][state["command"].index("--effort") + 1], effort)

    def test_codex_app_server_same_turn_steering(self):
        identifier = self.launch()
        result = self.cli("steer", identifier, "--message", "new requirement", "--wait", "5", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["status"], "acknowledged")
        self.assertEqual(self.cli("wait", identifier, "--timeout", "5").returncode, 0)
        self.assertIn("steered new requirement", (self.registry / identifier / "result.txt").read_text())
        state = json.loads(self.cli("show", identifier, "--json").stdout)
        self.assertEqual(state["steering"]["acknowledged"], 1)
        self.assertEqual(state["queue_depth"], 0)
        self.assertEqual(state["session_id"], THREAD)
        self.assertTrue((self.home / "sessions").is_dir())

    @unittest.skipUnless(sys.platform == "linux", "Linux subreaper")
    def test_bridge_reaps_adopted_children_before_the_turn_ends(self):
        self.env["CODEX_FIXTURE_REAP"] = "1"
        identifier = self.launch()
        result = self.cli("steer", identifier, "--message", "done", "--wait", "5")
        self.assertEqual(result.returncode, 0, result.stderr)
        result = self.cli("wait", identifier, "--timeout", "5")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_codex_rejected_steering_is_not_accepted(self):
        identifier = self.launch()
        result = self.cli("steer", identifier, "--message", "reject", "--wait", "5", "--json")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(json.loads(result.stdout)["status"], "rejected")
        self.assertEqual(json.loads(self.cli("show", identifier, "--json").stdout)["status"], "running")

    def test_codex_turn_end_before_ack_is_unconfirmed(self):
        identifier = self.launch()
        result = self.cli("steer", identifier, "--message", "no-ack", "--wait", "5", "--json")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(json.loads(result.stdout)["status"], "unconfirmed")

    def test_codex_resume_reuses_thread_with_new_receipt(self):
        configured_home = self.workspace / "configured-home"
        config = self.workspace / "config.json"
        config.write_text(json.dumps({"engines": {"codex": {
            "provider": "fixture", "service_tier": "fast", "env": {"CODEX_HOME": str(configured_home)},
        }}}))
        self.env.update(CLAIVE_CONFIG=str(config), CODEX_FIXTURE_PROVIDER="fixture", CODEX_FIXTURE_TIER="fast")
        identifier = self.launch("open")
        self.assertEqual(self.cli("steer", identifier, "--message", "first", "--wait", "5").returncode, 0)
        self.assertEqual(self.cli("wait", identifier, "--timeout", "5").returncode, 0)
        self.assertTrue((configured_home / "sessions").is_dir())
        self.assertFalse((self.home / "sessions").exists())
        rollout = configured_home / "sessions" / f"rollout-fixture-{THREAD}.jsonl"
        rollout.parent.mkdir(parents=True, exist_ok=True)
        rollout.write_text("")
        self.assertEqual(self.cli("followup", identifier, "--prompt-file", str(self.prompt)).returncode, 0)
        for _ in range(100):
            state = json.loads(self.cli("show", identifier, "--json").stdout)
            if state.get("turn") == 2 and state.get("last_event") == "item.started" and state.get("status") == "running":
                break
            time.sleep(0.03)
        self.assertEqual(state["turn"], 2)
        self.assertIn("--resume", state["command"])
        self.assertEqual(self.cli("steer", identifier, "--message", "second", "--wait", "5").returncode, 0)
        self.assertEqual(self.cli("wait", identifier, "--timeout", "5").returncode, 0)
        self.assertEqual((self.registry / identifier / "turn-0002.txt").read_text(), "steered second")
        self.assertEqual(json.loads(self.cli("show", identifier, "--json").stdout)["steering"]["acknowledged"], 1)

    def test_explicit_isolation_links_auth_sessions_and_skills(self):
        from claivelib.engines.codex_appserver import isolated_home
        source = self.workspace / "source-home"
        source.mkdir()
        (source / "auth.json").write_text("fixture auth")
        (source / "config.toml").write_text("fixture config")
        (source / "skills").mkdir()
        (source / "rules").mkdir()
        default = self.workspace / "default-home"
        default.mkdir()
        isolated_home(source, default)
        self.assertTrue((default / "auth.json").is_symlink())
        self.assertTrue((default / "sessions").is_symlink())
        self.assertTrue((default / "skills").is_symlink())
        self.assertFalse((default / "config.toml").exists())
        self.assertFalse((default / "rules").exists())

    def test_bridge_uses_the_complete_native_profile_by_default(self):
        (self.home / "skills").mkdir()
        (self.home / "rules").mkdir()
        (self.home / "config.toml").write_text("fixture config")
        (self.home / "AGENTS.md").write_text("fixture instructions")
        (self.home / "hooks.json").write_text("{}")
        config = self.workspace / "config.json"
        self.env["CLAIVE_CONFIG"] = str(config)
        self.env["CODEX_FIXTURE_ORIGINAL_HOME"] = str(self.home)
        for enabled, env_value, native in ((None, "", True), (False, "", False), (False, "1", True)):
            with self.subTest(enabled=enabled, env_value=env_value):
                policy = {} if enabled is None else {"user_config": enabled}
                config.write_text(json.dumps({"engines": {"codex": policy}}))
                self.env["CLAIVE_CODEX_USE_USER_CONFIG"] = env_value
                self.env["CODEX_FIXTURE_USER_CONFIG"] = "1" if native else "0"
                identifier = self.launch()
                result = self.cli("steer", identifier, "--message", "done", "--wait", "5")
                self.assertEqual(result.returncode, 0, result.stderr)
                result = self.cli("wait", identifier, "--timeout", "5")
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_read_only_and_ephemeral_requests_survive_transport_switch(self):
        engine = CodexEngine()
        base = dict(binary=str(self.binary), workspace=str(self.workspace), prompt_file=str(self.prompt),
                    session_id=None, provider="openai", model="gpt-6-luna", reasoning_effort="max",
                    max_model_steps=None, read_only=True, web=False, output_schema=None,
                    session_logging=False, isolation={})
        plain = engine.build_command(TurnRequest(**base))
        self.assertEqual(plain[1], "exec")
        command = engine.build_command(TurnRequest(**base, steering=True))
        self.assertIn("codex_appserver.py", command[1])
        self.assertIn("read-only", command)
        self.assertIn("--ephemeral", command)


if __name__ == "__main__":
    unittest.main()
