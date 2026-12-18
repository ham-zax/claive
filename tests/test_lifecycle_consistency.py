"""Exercise the local lifecycle views with a reusable supervisor between turns."""
import hermetic  # noqa: F401
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from claivelib import cli, mission, status_file


class LifecycleConsistency(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        env = patch.dict(os.environ, CLAIVE_DIR=str(self.base))
        env.start()
        self.addCleanup(env.stop)
        self.job = self.base / "123456abcdef"
        self.job.mkdir()
        (self.job / "requests").mkdir()
        cli.save(self.job / "policy.json", dict(reasoning_effort=None, max_model_steps=None))
        self.state = dict(id=self.job.name, label="fixture", engine="muse", reusable=True,
                          workspace=str(self.base), started_at=time.time(), turn=2,
                          supervisor_pid=os.getpid(), supervisor_identity=cli.identity(os.getpid()),
                          steps=7, event_steps=5)
        self.mission_id = "abcdef123456"
        self.mission_data = dict(id=self.mission_id, title="Fixture", goal="Test lifecycle",
                                 status="open", links=[dict(kind="worker", id=self.job.name)])
        mission_dir = self.base / "missions" / self.mission_id
        mission_dir.mkdir(parents=True)
        cli.save(mission_dir / "mission.json", self.mission_data)

    def command(self, *args, code=0):
        output, error = StringIO(), StringIO()
        with redirect_stdout(output), redirect_stderr(error):
            result = cli.dispatch(cli.parser().parse_args(args))
        self.assertEqual(result or 0, code, output.getvalue() + error.getvalue())
        return output.getvalue()

    def test_completed_turn_settles_only_after_reusable_worker_becomes_idle(self):
        self.state.update(status="completed", phase="completed",
                          needs_parent=dict(kind="question", question="Proceed?"))
        cli.save(self.job / "state.json", self.state)

        shown = json.loads(self.command("show", self.job.name, "--json"))
        self.assertEqual((shown["status"], shown["settled"], shown["steps"], shown["event_steps"]),
                         ("completed", False, 7, 5))
        listed, = json.loads(self.command("list", "--active", "--json"))
        self.assertEqual((listed["status"], listed["settled"]), ("completed", False))
        shown_text = self.command("show", self.job.name)
        self.assertIn(f"{self.job.name} settling", shown_text)
        self.assertIn("Model steps (worker total): 7 | Event steps (this turn): 5", shown_text)
        listed_text = self.command("list", "--active")
        self.assertIn("MODEL  EVENT", listed_text)
        worker_row, = [line for line in listed_text.splitlines() if line.startswith("SETTLING")]
        self.assertEqual(worker_row.split()[3:5], ["7", "5"])

        wake = json.loads(self.command("wait", self.job.name, "--heartbeat", "0.01", "--timeout", "10",
                                       "--json", code=125))
        preview, = wake["previews"]
        disk = json.loads((self.job / "status.json").read_text())
        for projection in (preview, disk):
            self.assertEqual((projection["status"], projection["settled"],
                              projection["model_steps"], projection["step_count"]),
                             ("completed", False, 7, 5))
        preview_text = status_file.format_preview(preview)
        self.assertIn("[settling ", preview_text)
        self.assertIn("steps=7 | event_steps=5", preview_text)

        mission_view = json.loads(self.command("mission", "show", self.mission_id, "--json"))
        link, = mission_view["links"]
        self.assertEqual((link["settled"], link["code"], link["steps"], link["event_steps"]), (False, None, 7, 5))
        self.assertEqual(mission_view["next"], f"wait for {self.job.name}")

        shown.update(status="idle", phase="ready for follow-up", last_turn_status="completed")
        cli.save(self.job / "state.json", shown)
        self.assertNotIn("settled", json.loads((self.job / "state.json").read_text()))
        mission_view = json.loads(self.command("mission", "show", self.mission_id, "--json"))
        self.assertTrue(mission_view["links"][0]["settled"])
        self.assertEqual(mission_view["links"][0]["code"], 3)
        self.assertEqual(mission_view["next"], f"answer {self.job.name}: Proceed?")

    def test_queued_idle_worker_remains_pending_then_surfaces_failed_outcome(self):
        self.state.update(status="idle", phase="ready for follow-up", last_turn_status="failed", exit_code=7)
        cli.save(self.job / "state.json", self.state)
        request = self.job / "requests" / "followup.json"
        cli.save(request, {})

        state = cli.load(self.job)
        self.assertFalse(state["settled"])
        self.assertFalse(cli.is_settled_worker(state, self.job))
        self.assertIn("[queued ", status_file.format_preview(status_file.read_or_build(self.job, state)))
        self.assertEqual(mission.compute_next(self.mission_data), f"wait for {self.job.name}")
        request.unlink()
        self.assertEqual(mission.compute_next(self.mission_data), f"inspect failed {self.job.name}")

    def test_historical_counters_and_terminal_workers(self):
        self.state.update(status="failed", phase="failed", supervisor_identity="stale")
        self.state.pop("event_steps")
        cli.save(self.job / "state.json", self.state)
        state = cli.load(self.job)
        self.assertTrue(state["settled"])
        self.assertEqual(cli.step_counts(state), (7, 0))
        for kind in ("model_step", "tool_started", "tool_completed", "output_delta"):
            cli.event_update(state, dict(type=kind))
        self.assertEqual(cli.step_counts(state), (8, 2))

        state.update(phase="session closed", supervisor_identity=cli.identity(os.getpid()))
        self.assertTrue(cli.is_settled_worker(state, self.job))

    def test_status_file_surfaces_fallbacks(self):
        self.state["fallbacks"] = [
            {"model": "first-model", "failure_kind": "rate_limit", "error": "429"},
            {"model": "second-model", "failure_kind": "timeout", "error": "hung"},
        ]
        summary = status_file.build(self.job, self.state)
        self.assertEqual(summary["fallback_count"], 2)
        self.assertEqual(summary["fallbacks"], [
            {"model": "first-model", "failure_kind": "rate_limit"},
            {"model": "second-model", "failure_kind": "timeout"},
        ])
        self.assertIn("fb=2", status_file.format_preview(summary))
