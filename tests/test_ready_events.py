"""Reusable-worker readiness: a wake must only fire once the worker can take work.

Regression cover for the race where the reusable supervisor published the
turn event (including slow notification sinks) before it durably marked the
worker idle. A wait that woke from that event then failed its followup
because the worker was still in its transient `completed` state.
"""
import hermetic  # noqa: F401  (must run before claivelib reads the environment)
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import time
import unittest

from test_workers import FIXTURE_CLI, FIXTURE_WORKER, module

SINK = """#!/usr/bin/python3
import sys, time
from pathlib import Path
mark = Path(sys.argv[1])
delay = float(sys.argv[2])
payload = sys.stdin.read()
if not payload.endswith("\\n"):
    payload += "\\n"
with (mark / "started.log").open("a") as stream:
    stream.write(payload)
time.sleep(delay)
with (mark / "delivered.log").open("a") as stream:
    stream.write(payload)
"""


class ReadyEventChecks(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="claive-ready-events-")
        self.path = Path(self.temp.name)
        self.registry = self.path / "registry"
        self.mark = self.path / "sink-mark"
        self.mark.mkdir()
        self.sink = self.path / "sink.py"
        self.sink.write_text(SINK)
        self.sink.chmod(0o700)
        self.env = dict(os.environ, CLAIVE_DIR=str(self.registry), TERM="dumb",
                        FIXTURE_WORKER_BINARY=FIXTURE_WORKER, FIXTURE_MODE="success",
                        FIXTURE_PROMPT_OUT=str(self.path / "captured.txt"),
                        FIXTURE_ENV_OUT=str(self.path / "env.jsonl"))
        for name in ("CLAIVE_WORKER_ID", "CLAIVE_ALLOW_NESTED", "CLAIVE_MISSION",
                     "CLAIVE_NOTIFY_CMD", "CLAIVE_PARENT_SESSION", "FIXTURE_TEXT_FILE"):
            self.env.pop(name, None)
        self.prompt = self.prompt_file("task", "PLAIN TASK")

    def tearDown(self):
        if self.registry.exists():
            for folder in self.registry.iterdir():
                if (folder / "state.json").exists():
                    state = json.loads((folder / "state.json").read_text())
                    for field in ("worker", "supervisor"):
                        pid = state.get(field + "_pid")
                        if pid and module.identity(pid) == state.get(field + "_identity"):
                            try:
                                os.killpg(pid, signal.SIGKILL)
                            except ProcessLookupError:
                                pass
        self.temp.cleanup()

    def prompt_file(self, name, text):
        path = self.path / f"{name}.md"
        path.write_text(text)
        return path

    def cli(self, *args, timeout=30, **env):
        return subprocess.run([FIXTURE_CLI, *args], env=dict(self.env, **env), text=True,
                              capture_output=True, timeout=timeout)

    def popen_wait(self, *args, **env):
        return subprocess.Popen([FIXTURE_CLI, "wait", *args], env=dict(self.env, **env),
                                text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def launch(self, *extra, prompt=None, **env):
        result = self.cli("open", "--detach", "--engine", "fixture", "--workspace", str(self.path),
                          "--prompt-file", str(prompt or self.prompt), *extra, **env)
        found = re.search(r"Worker ([0-9a-f]{12})", result.stdout)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIsNotNone(found, result.stdout)
        return found.group(1)

    def state(self, job):
        return json.loads((self.registry / job / "state.json").read_text())

    def eventually(self, predicate, message, seconds=25):
        deadline = time.time() + seconds
        while time.time() < deadline:
            value = predicate()
            if value:
                return value
            time.sleep(0.05)
        self.fail(message)

    def sink_command(self, delay):
        return f"{os.environ.get('PYTHON') or 'python3'} {self.sink} {self.mark} {delay}"

    def logged_turns(self, name, job):
        log = self.mark / name
        if not log.exists():
            return []
        events = []
        for line in log.read_text().splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get("type") == "turn" and event.get("id") == job:
                events.append(event)
        return events

    def inbox_turns(self, job):
        inbox = self.registry / "inbox.jsonl"
        if not inbox.exists():
            return []
        return [json.loads(line) for line in inbox.read_text().splitlines()
                if line.strip() and json.loads(line).get("type") == "turn"
                and json.loads(line).get("id") == job]

    def close_worker(self, job):
        self.cli("close", job)
        self.eventually(lambda: self.state(job)["status"] not in module.ACTIVE,
                        "worker did not close")

    def test_explicit_wait_with_consumer_waits_for_durable_readiness(self):
        job = self.launch(CLAIVE_NOTIFY_CMD=self.sink_command(3))
        waiting = self.popen_wait(job, "--inbox", "readyops", "--json", "--timeout", "60")
        # The sink has the durable event payload and is now sleeping inside
        # notification delivery. The wait must not report readiness tied to a
        # worker that cannot queue the next turn yet.
        self.eventually(lambda: self.logged_turns("started.log", job),
                        "notification sink never started")
        out, err = waiting.communicate(timeout=60)
        self.assertEqual(waiting.returncode, 0, out + err)
        self.assertEqual(self.state(job)["status"], "idle")
        follow = self.prompt_file("follow", "QUEUED DURING NOTIFY")
        queued = self.cli("followup", job, "--prompt-file", str(follow))
        self.assertEqual(queued.returncode, 0, queued.stdout + queued.stderr)
        self.assertEqual(self.cli("wait", job).returncode, 0)
        self.assertEqual(self.state(job)["turn"], 2)
        events = self.inbox_turns(job)
        self.assertEqual([(event["turn"], event["status"]) for event in events],
                         [(1, "completed"), (2, "completed")])
        self.eventually(lambda: len(self.logged_turns("delivered.log", job)) == 2,
                        "both turn notifications must be delivered exactly once")
        self.close_worker(job)

    def test_session_wait_waits_for_durable_readiness(self):
        job = self.launch(CLAIVE_NOTIFY_CMD=self.sink_command(3),
                          CLAIVE_PARENT_SESSION="ready-parent")
        waiting = self.popen_wait("--session", "ready-parent", "--json", "--timeout", "60")
        self.eventually(lambda: self.logged_turns("started.log", job),
                        "notification sink never started")
        out, err = waiting.communicate(timeout=60)
        self.assertEqual(waiting.returncode, 0, out + err)
        result = json.loads(out)
        self.assertEqual(result["event"], "inbox")
        self.assertEqual([event["id"] for event in result["inbox_events"]], [job])
        self.assertEqual(self.state(job)["status"], "idle")
        follow = self.prompt_file("follow", "SESSION FOLLOW UP")
        queued = self.cli("followup", job, "--prompt-file", str(follow))
        self.assertEqual(queued.returncode, 0, queued.stdout + queued.stderr)
        self.assertEqual(self.cli("wait", job).returncode, 0)
        self.assertEqual(self.state(job)["turn"], 2)
        events = self.inbox_turns(job)
        self.assertEqual([(event["turn"], event["status"]) for event in events],
                         [(1, "completed"), (2, "completed")])
        self.eventually(lambda: len(self.logged_turns("delivered.log", job)) == 2,
                        "both turn notifications must be delivered exactly once")
        self.close_worker(job)

    def test_failure_publishes_exactly_one_failed_event(self):
        prompt = self.prompt_file("fail", "FIXTURE_MODE=terminal-failure")
        job = self.launch(prompt=prompt, CLAIVE_NOTIFY_CMD=self.sink_command(0))
        waited = self.cli("wait", job)
        self.assertEqual(waited.returncode, 1, waited.stdout + waited.stderr)
        events = self.inbox_turns(job)
        self.assertEqual([(event["turn"], event["status"]) for event in events],
                         [(1, "failed")])
        self.eventually(lambda: len(self.logged_turns("delivered.log", job)) == 1,
                        "failure notification must be delivered exactly once")
        self.close_worker(job)

    def test_ask_publishes_one_event_then_answer_turn_publishes_one(self):
        prompt = self.prompt_file("ask", "FIXTURE_MODE=ask")
        job = self.launch("--report", prompt=prompt, CLAIVE_NOTIFY_CMD=self.sink_command(0))
        waited = self.cli("wait", job)
        self.assertEqual(waited.returncode, 3, waited.stdout + waited.stderr)
        state = self.state(job)
        self.assertTrue(state.get("needs_parent"))
        events = self.inbox_turns(job)
        self.assertEqual([(event["turn"], event["status"]) for event in events],
                         [(1, "completed")])
        self.assertTrue(events[0].get("needs_parent"))
        answered = self.cli("answer", job, "--message", "Use B")
        self.assertEqual(answered.returncode, 0, answered.stdout + answered.stderr)
        self.assertEqual(self.cli("wait", job).returncode, 0)
        events = self.inbox_turns(job)
        self.assertEqual([(event["turn"], event["status"]) for event in events],
                         [(1, "completed"), (2, "completed")])
        self.assertIsNone(events[1].get("needs_parent"))
        self.eventually(lambda: len(self.logged_turns("delivered.log", job)) == 2,
                        "ask and answer notifications must each be delivered once")
        self.close_worker(job)

    def test_cancel_publishes_exactly_one_cancelled_event(self):
        job = self.launch(FIXTURE_MODE="slow", CLAIVE_NOTIFY_CMD=self.sink_command(0))
        self.eventually(lambda: self.state(job)["status"] == "running", "worker never ran")
        cancelled = self.cli("cancel", job)
        self.assertEqual(cancelled.returncode, 0, cancelled.stdout + cancelled.stderr)
        waited = self.cli("wait", job)
        self.assertEqual(waited.returncode, 130, waited.stdout + waited.stderr)
        events = self.inbox_turns(job)
        self.assertEqual([(event["turn"], event["status"]) for event in events],
                         [(1, "cancelled")])
        self.eventually(lambda: len(self.logged_turns("delivered.log", job)) == 1,
                        "cancel notification must be delivered exactly once")


if __name__ == "__main__":
    unittest.main()
