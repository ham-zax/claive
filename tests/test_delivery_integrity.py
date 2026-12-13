"""Regression tests for the managed worktree delivery boundary."""
import hermetic  # noqa: F401
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "bin"))

from claivelib import acceptance, cli
from claivelib.engine import WorkerEngine


class DeliveryIntegrityTests(unittest.TestCase):
    worker = "123456abcdef"

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        home = Path(temp.name)
        self.repo = home / "repo"
        self.repo.mkdir()
        self.registry = home / "registry"
        self.job = self.registry / self.worker
        self.job.mkdir(parents=True)
        self.git("init", "-q")
        for path, content in {
            ".gitignore": "dist/\n",
            "implementation": "baseline\n",
            "dependency": "baseline\n",
        }.items():
            (self.repo / path).write_text(content)
        self.git("add", ".")
        self.git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-qm", "base")
        self.env = dict(os.environ, CLAIVE_DIR=str(self.registry))
        self.env.pop("CLAIVE_WORKER_ID", None)
        self.state = {
            "schema_version": 2, "id": self.worker, "workspace": str(self.repo),
            "turn": 1, "status": "running", "started_at": 1, "engine": "fixture",
        }

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True,
                              capture_output=True, text=True).stdout

    def begin(self, owned=None, checks=None, carry_dirty=False, link_deps=False):
        with mock.patch.dict(os.environ, self.env):
            launch = WorkerEngine().prepare_isolation(
                {"isolation": {"mode": "create", "carry_dirty": carry_dirty, "link_deps": link_deps}},
                str(self.repo), str(self.job),
            )
        self.tree = Path(launch["isolation"]["existing_path"])
        self.state.update(
            launch=launch, actual_workspace=str(self.tree), retained_worktree=str(self.tree),
            acceptance_contract={"owned_paths": owned, "checks": checks or []},
        )
        acceptance.begin(self.job, self.state)

    def finish(self, status="completed", **state):
        self.state.update(status=status, **state)
        acceptance.finish(self.job, self.state)
        cli.save(self.job / "state.json", self.state)

    def command(self, *args):
        argv = [str(ROOT / "bin" / "claive"), *args]
        stdout, stderr = StringIO(), StringIO()
        umask = os.umask(0o077)
        try:
            with (mock.patch.dict(os.environ, self.env, clear=True), mock.patch.object(sys, "argv", argv),
                  redirect_stdout(stdout), redirect_stderr(stderr)):
                code = cli.entrypoint(Path(argv[0]))
        finally:
            os.umask(umask)
        return subprocess.CompletedProcess(argv, code, stdout.getvalue(), stderr.getvalue())

    def run_ok(self, *args):
        result = self.command(*args)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def verify(self):
        return json.loads(self.run_ok("verify", self.worker))

    def assert_blocked(self, reason):
        preview = json.loads(self.run_ok("apply", self.worker, "--dry-run", "--json"))
        self.assertIn(reason, "\n".join(preview["gate_blockers"]))
        result = self.command("apply", self.worker, "--close", "--json")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        refused = json.loads(result.stdout)
        self.assertEqual(refused["gate_blockers"], preview["gate_blockers"])
        self.assertFalse(refused["closed"])
        self.assertFalse((self.job / "close.request").exists())
        self.assertTrue(self.tree.exists())
        self.assertEqual((self.repo / "implementation").read_text(), "baseline\n")
        self.assertEqual(self.git("diff", "--cached"), "")

    def test_application_refuses_stale_worktree_even_after_explicit_acceptance(self):
        self.begin(checks=[{"name": "unit", "command": ["true"]}])
        (self.tree / "implementation").write_text("verified\n")
        self.finish()
        self.verify()
        self.run_ok("accept", self.worker)
        (self.tree / "implementation").write_text("changed after acceptance\n")
        self.assert_blocked("stale")

    def test_application_refuses_rejected_work_but_force_is_recorded(self):
        self.begin()
        (self.tree / "implementation").write_text("reviewed\n")
        self.finish()
        self.run_ok("accept", self.worker, "--reject", "--reason", "Design changed")
        self.assert_blocked("explicitly rejected")
        result = json.loads(self.run_ok("apply", self.worker, "--force", "--json"))
        self.assertTrue(result["forced"])
        delivery = acceptance.directory(self.job, self.state) / "delivery.json"
        self.assertTrue(json.loads(delivery.read_text())["forced"])
        self.assertEqual(acceptance.view(self.job, self.state)["acceptance"]["status"], "rejected")

    def test_application_refuses_missing_snapshot(self):
        self.begin()
        (self.tree / "implementation").write_text("unbound\n")
        self.finish()
        (acceptance.directory(self.job, self.state) / "after.json").unlink()
        self.assert_blocked("no workspace snapshot")

    def test_application_refuses_failed_execution_and_missing_report(self):
        self.begin()
        (self.tree / "implementation").write_text("partial\n")
        self.finish("failed", report_contract=True, report_state="missing")
        self.assert_blocked("normally completed execution")
        self.assert_blocked("worker report is missing")

    def test_scope_amendment_preserves_audit_and_allows_verified_delivery(self):
        self.begin(owned=["dependency"], checks=[{
            "name": "unit", "command": ["grep", "-qx", "edited", "implementation"],
        }])
        (self.tree / "implementation").write_text("edited\n")
        self.finish()
        self.verify()
        self.assert_blocked("ownership violation")
        self.run_ok("scope", self.worker, "--owned-path", "implementation", "--reason", "Approved")
        self.run_ok("accept", self.worker)
        result = json.loads(self.run_ok("apply", self.worker, "--close", "--json"))
        self.assertEqual(result["applied"], ["implementation"])
        self.assertTrue(result["closed"])
        self.assertEqual((self.repo / "implementation").read_text(), "edited\n")
        execution = acceptance.view(self.job, self.state)["execution"]
        self.assertEqual(execution["ownership_violations"], ["implementation"])

    def test_require_changes_refuses_ignored_artifact_even_when_owned(self):
        self.begin(owned=["dist/"], checks=[{"name": "workspace-changes", "builtin": "changes"}])
        (self.tree / "dist").mkdir()
        (self.tree / "dist" / "result").write_text("built\n")
        self.finish()
        result = self.command("verify", self.worker)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        record = json.loads(result.stdout)["checks"][0]
        self.assertEqual(record["status"], "failed")
        self.assertIn("0 eligible", record["reason"])
        self.assert_blocked("verification status is 'failed'")

    def test_require_changes_ignores_turn_that_reverts_previous_work(self):
        self.begin(owned=["implementation"], checks=[{"name": "workspace-changes", "builtin": "changes"}])
        (self.tree / "implementation").write_text("first turn\n")
        self.finish()
        self.state.update(turn=2, status="running")
        acceptance.begin(self.job, self.state)
        (self.tree / "implementation").write_text("baseline\n")
        self.finish()
        result = self.command("verify", self.worker)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("0 eligible", result.stdout)

    def test_earlier_out_of_scope_dependency_prevents_cumulative_delivery(self):
        self.begin(owned=["implementation"], checks=[{
            "name": "unit", "command": ["cmp", "implementation", "dependency"],
        }])
        (self.tree / "dependency").write_text("enabled\n")
        self.finish()
        self.state.update(turn=2, status="running")
        acceptance.begin(self.job, self.state)
        (self.tree / "implementation").write_text("enabled\n")
        self.finish()
        self.verify()
        self.run_ok("accept", self.worker)
        self.assert_blocked("differs from the verified worktree: dependency")
        self.assertEqual((self.repo / "dependency").read_text(), "baseline\n")

    def test_changed_parent_dependency_invalidates_delivery(self):
        self.begin(checks=[{
            "name": "unit", "command": ["grep", "-qx", "baseline", "dependency"],
        }])
        (self.tree / "implementation").write_text("ready\n")
        self.finish()
        self.verify()
        self.run_ok("accept", self.worker)
        (self.repo / "dependency").write_text("disabled\n")
        self.assert_blocked("differs from the verified worktree: dependency")
        self.assertEqual((self.repo / "dependency").read_text(), "disabled\n")

    def test_in_worktree_check_is_also_evaluated_on_parent_branch(self):
        worker_branch = f"claive/{self.worker}"
        self.begin(checks=[{
            "name": "branch", "command": ["bash", "-c", f'test "$(git branch --show-current)" = {worker_branch}'],
            "in_worktree": True,
        }])
        (self.tree / "implementation").write_text("only passes in the worker\n")
        self.finish()
        evidence = self.verify()
        self.assertIn("delivery_error", evidence["checks"][0])
        self.assert_blocked("could not pass in the parent Git context")

    def test_delivery_binds_linked_parent_dependency_contents(self):
        dependency = self.repo / "node_modules" / "version"
        dependency.parent.mkdir()
        dependency.write_text("supported\n")
        self.begin(link_deps=True, checks=[{
            "name": "dependency", "command": ["grep", "-qx", "supported", "node_modules/version"],
            "in_worktree": True,
        }])
        (self.tree / "implementation").write_text("implementation\n")
        self.finish()
        self.verify()
        preview = json.loads(self.run_ok("apply", self.worker, "--dry-run", "--json"))
        self.assertEqual(preview["gate_blockers"], [])
        dependency.write_text("unsupported\n")
        self.assert_blocked("delivery inputs for verification check 'dependency' are missing or stale")

    def test_applies_positive_candidate_without_changing_parent_index(self):
        (self.repo / "dependency").write_text("carried\n")
        self.git("add", "dependency")
        self.begin(owned=["implementation"], carry_dirty=True, checks=[
            {"name": "workspace-changes", "builtin": "changes"},
            {"name": "unit", "command": ["cmp", "implementation", "dependency"]},
        ])
        (self.tree / "implementation").write_text("carried\n")
        self.finish()
        self.verify()
        staged = self.git("diff", "--cached")
        preview = json.loads(self.run_ok("apply", self.worker, "--dry-run", "--json"))
        self.assertEqual(preview["gate_blockers"], [])
        self.assertEqual(preview["applied"], ["implementation"])
        result = json.loads(self.run_ok("apply", self.worker, "--json"))
        self.assertEqual(result["applied"], preview["applied"])
        self.assertEqual((self.repo / "implementation").read_text(), "carried\n")
        self.assertEqual(self.git("diff", "--cached"), staged)
        self.assertEqual(acceptance.view(self.job, self.state)["acceptance"]["status"], "accepted")
