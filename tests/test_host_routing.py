"""SSH routing through the normal CLI, with no network or provider dependency."""
import hermetic  # noqa: F401
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time
import unittest

from test_workers import FIXTURE_CLI, FIXTURE_WORKER


class HostRoutingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.env = dict(os.environ, PATH=f"{self.base}:{os.environ['PATH']}",
                        CLAIVE_HOSTS="arm,wsl", CLAIVE_DIR=str(self.base / "local"),
                        FIXTURE_WORKER_BINARY=FIXTURE_WORKER, FIXTURE_MODE="success",
                        FIXTURE_PROMPT_OUT=str(self.base / "captured"),
                        CLAIVE_PARENT_SESSION="parent-test")
        ssh = self.base / "ssh"
        ssh.write_text(f"""#!/usr/bin/python3
import json, os, sys
from pathlib import Path
root = Path(__file__).parent
host = sys.argv[-2]
assert sys.argv[-1] == 'exec claive _host'
with (root/'connections').open('a') as log:
    print(host, file=log)
if host == 'down':
    sys.exit(255)
if host == 'old':
    print(json.dumps(dict(host_protocol=0,revision='obsolete')),flush=True)
    sys.exit(0)
if host == 'lost':
    print(json.dumps(dict(host_protocol=1,revision='test',commands=['start'])),flush=True)
    (root/'received').write_text(sys.stdin.readline())
    sys.exit(255)
os.environ['CLAIVE_DIR'] = str(root/host)
os.environ.pop('CLAIVE_PARENT_SESSION',None)
os.execv({FIXTURE_CLI!r}, [{FIXTURE_CLI!r}, '_host'])
""")
        ssh.chmod(0o755)
        self.wid = "0123456789ab"

    def seed(self, host, status="completed", **fields):
        path = self.base / host / self.wid
        path.mkdir(parents=True)
        record = dict(id=self.wid, status=status, started_at=time.time(), workspace=str(self.base),
                      label=host, phase=status, turn=1, **fields)
        (path / "state.json").write_text(json.dumps(record))
        (path.parent / "aliases.json").write_text(json.dumps({"same": self.wid}))

    def cli(self, *args, expected=0, **env):
        res = subprocess.run([FIXTURE_CLI, *args], env=dict(self.env, **env), text=True,
                             capture_output=True, timeout=60)
        self.assertEqual(res.returncode, expected, res.stderr + res.stdout)
        return res

    def test_partial_list_and_duplicate_ids(self):
        self.seed("arm")
        self.seed("wsl")
        res = self.cli("list", "--all-hosts", "--json", CLAIVE_HOSTS="arm,wsl,down", expected=1)
        data = json.loads(res.stdout)
        self.assertEqual(set(data["errors"]), {"down"})
        self.assertEqual({row["qualified_id"] for row in data["workers"]},
                         {f"arm:{self.wid}", f"wsl:{self.wid}"})
        result = self.cli("wait", "--all-hosts", "arm:@same", "wsl:@same", "--all", "--json")
        self.assertEqual({r["id"] for r in json.loads(result.stdout)["workers"]},
                         {f"arm:{self.wid}", f"wsl:{self.wid}"})

    def test_wait_deadline_ask_failures_and_cleanup(self):
        self.seed("arm", "running")
        self.seed("wsl", needs_parent={"question": "ready?"})
        res = self.cli("wait", "--all-hosts", "arm:@same", "wsl:@same", "--all",
                       "--no-fail-fast", "--json", expected=3)
        data = json.loads(res.stdout)
        self.assertEqual(data["worker"], f"wsl:{self.wid}")
        self.assertEqual(data["workers"][0]["digest"]["ask_question"], "ready?")
        res = self.cli("wait", "--host", "arm", self.wid, "--persistent", "--heartbeat",
                       "0.1", "--timeout", "1.5", "--json", expected=124)
        self.assertGreaterEqual(res.stderr.count("Still waiting"), 2)
        self.assertEqual(json.loads(res.stdout)["still_running"], [f"arm:{self.wid}"])
        self.assertFalse(list((self.base / "arm" / "watchers").glob("*.json")))
        self.assertEqual(json.loads((self.base / "arm" / self.wid / "state.json").read_text())["status"],
                         "running")

    def test_any_and_disconnected_wait(self):
        self.seed("arm", "running")
        self.seed("wsl")
        res = self.cli("wait", "--all-hosts", "arm:@same", "wsl:@same", "--any", "--json")
        self.assertEqual(json.loads(res.stdout)["worker"], f"wsl:{self.wid}")
        res = self.cli("wait", "--host", "down", self.wid, "--json", CLAIVE_HOSTS="down", expected=1)
        self.assertIn("down", json.loads(res.stdout)["error"])

    def test_unknown_ambiguous_and_nested_rejected_locally(self):
        for command in (["wait", "--all-hosts", self.wid], ["list", "--host", "missing"]):
            self.cli(*command, expected=1)
        self.cli("apply", "--host", "arm", self.wid, expected=1, CLAIVE_WORKER_ID=self.wid)
        self.assertFalse((self.base / "connections").exists())

    def test_version_refusal_and_no_launch_retry(self):
        for host in ("old", "lost"):
            res = self.cli("start", "--host", host, "--workspace", str(self.base), "--prompt", "test",
                           CLAIVE_HOSTS=host, expected=1)
            self.assertIn(host, res.stderr)
        self.assertIn("before retrying", res.stderr)
        self.assertTrue((self.base / "received").exists())
        self.assertEqual((self.base / "connections").read_text().splitlines(), ["old", "lost"])

    def test_remote_start_show_verify(self):
        workspace = self.base / "repo"
        workspace.mkdir()
        subprocess.run(["git", "init", "-q", str(workspace)], check=True)
        prompt = self.base / "prompt"
        prompt.write_text("test prompt with spaces and 'quotes'")
        res = self.cli("start", "--host", "arm", "--workspace", str(workspace), "--engine", "fixture",
                       "--prompt-file", str(prompt), "--check", "unit=true", "--require-changes")
        worker = re.search(r"Worker ([0-9a-f]{12})", res.stdout)[1]
        self.assertIn(f"claive wait --host arm {worker}", res.stdout)
        self.cli("wait", "--host", "arm", worker, "--timeout", "45")
        data = json.loads(self.cli("show", "--host", "arm", worker, "--json").stdout)
        self.assertEqual(data["qualified_id"], "arm:" + worker)
        self.assertEqual(data["parent_session"], "parent-test")
        self.assertIn(prompt.read_text(), (self.base / "captured").read_text())
        verify = self.cli("verify", "--host", "arm", worker, expected=2)
        self.assertEqual(json.loads(verify.stdout)["status"], "failed")
        self.assertFalse((self.base / "local" / worker).exists())

    def test_remote_open_answer_followup_and_close(self):
        workspace = self.base / "workspace"
        workspace.mkdir()
        result = self.cli("open", "--detach", "--host", "arm", "--engine", "fixture",
                          "--workspace", str(workspace), "--alias", "builder", "--report",
                          "--prompt", "FIXTURE_MODE=ask")
        worker = re.search(r"Worker ([0-9a-f]{12})", result.stdout)[1]
        try:
            self.assertIn(f"claive followup --host arm {worker}", result.stdout)
            self.cli("wait", "--all-hosts", "arm:@builder", "--timeout", "45", expected=3)
            self.cli("answer", "--host", "arm", "@builder", "--message", "Use B")
            self.cli("wait", "--host", "arm", worker, "--timeout", "45")
            prompt = self.base / "followup"
            prompt.write_text("Check again")
            self.cli("followup", "--host", "arm", "@builder", "--prompt-file", str(prompt))
            self.cli("wait", "--host", "arm", worker, "--timeout", "45")
            state = json.loads(self.cli("show", "--host", "arm", worker, "--json").stdout)
            self.assertEqual((state["turn"], state["status"]), (3, "idle"))
        finally:
            self.cli("close", "--host", "arm", worker)
