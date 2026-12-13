"""Exercise checkout verification, recovery, staging and winner retention through the CLI."""
import hermetic  # noqa: F401  (must run before claivelib reads the environment)
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import unittest
import uuid

REPO_ROOT = Path(__file__).resolve().parents[1]
ORCH = str(REPO_ROOT / "bin/claive-orch")
sys.path.insert(0, str(REPO_ROOT / "bin"))
from claivelib import orchestration as orch

GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@localhost",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@localhost"}
BROKEN = "def add(a, b):\n    return a - b\n"
FIXED = "def add(a, b):\n    return a + b\n"
TESTS = "import unittest\nfrom calc import add\n\n\nclass Calc(unittest.TestCase):\n" \
        "    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n"
BAD_TEST = "\n    def test_bad(self):\n        self.fail('checkout only')\n"


class LegacyDeliveryFolding(unittest.TestCase):
    """Old run.integrated records (result only, no delivery fields) fold to explicit outcomes."""

    def fold_delivery(self, data):
        state = orch.fold([
            {"type": "run.started", "time": 0, "data": {"config": {"arm": "A", "rounds": 1}}},
            {"type": "run.integrated", "time": 1, "data": data},
        ])
        return state

    def test_legacy_failed_delivery(self):
        state = self.fold_delivery({"commit": "c1", "result": {"passed": False}, "paths": [], "exclude": []})
        self.assertEqual(orch.delivery_outcome(orch.delivery_from_state(state)), "failed")
        self.assertFalse(orch.delivery_allows_branch_removal(state))
        self.assertEqual([d["outcome"] for d in state["deliveries"]], ["failed"])

    def test_legacy_passed_and_skipped_deliveries(self):
        passed = self.fold_delivery({"commit": "c1", "result": {"passed": True}, "paths": [], "exclude": []})
        self.assertEqual(orch.delivery_outcome(orch.delivery_from_state(passed)), "passed")
        self.assertTrue(orch.delivery_allows_branch_removal(passed))
        skipped = self.fold_delivery({"commit": "c1", "result": None, "paths": [], "exclude": []})
        self.assertEqual(orch.delivery_outcome(orch.delivery_from_state(skipped)), "skipped")
        self.assertTrue(orch.delivery_allows_branch_removal(skipped))

    def test_no_delivery(self):
        state = orch.fold([{"type": "run.started", "time": 0, "data": {"config": {"arm": "A", "rounds": 1}}}])
        self.assertIsNone(orch.delivery_from_state(state))
        self.assertFalse(orch.delivery_allows_branch_removal(state))


class DeliveryRun(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.registry = self.base / "registry"
        self.env = dict(os.environ, CLAIVE_DIR=str(self.registry), **GIT_ENV)
        self.repo = self.base / "repo"
        self.repo.mkdir()
        (self.repo / "calc.py").write_text(BROKEN)
        (self.repo / "test_calc.py").write_text(TESTS)
        (self.repo / "notes.txt").write_text("user notes\n")
        self.git("init", "-q")
        self.git("add", "-A")
        self.git("commit", "-qm", "base")
        self.task = self.base / "task.md"
        self.task.write_text("Fix add in calc.py so the tests pass.\n")

    def tearDown(self):
        self.temp.cleanup()

    def git(self, *arguments):
        return subprocess.run(["git", "-C", str(self.repo), *arguments], check=True, env=self.env,
                              capture_output=True, text=True).stdout

    def orch(self, *arguments, ok=True):
        result = subprocess.run([ORCH, *arguments], capture_output=True, text=True, env=self.env)
        if ok:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def init(self):
        output = self.orch("init", "--repo", str(self.repo), "--task-file", str(self.task), "--arm", "D",
                           "--verify", "python3 -m unittest -q").stdout
        return re.search(r"Run ([0-9a-f]{12})", output).group(1)

    def worker(self, workspace, engine, model):
        worker_id = uuid.uuid4().hex[:12]
        path = self.registry / worker_id
        (path / "requests").mkdir(parents=True)
        state = {"id": worker_id, "engine": engine, "model": model, "workspace": str(workspace),
                 "status": "completed", "started_at": time.time(), "turn": 1,
                 "launch": {"model": model, "read_only": True}}
        (path / "state.json").write_text(json.dumps(state))
        (path / "result.txt").write_text("done")
        return worker_id

    def finished(self):
        run = self.init()
        self.orch("lane", run, "a", "--engine", "muse", "--model", "muse-spark-1.3-contributor")
        lane_a = self.registry / "runs" / run / "lanes" / "a"
        implementer = self.worker(lane_a, "muse", "muse-spark-1.3-contributor")
        self.orch("worker", run, "a", "--role", "implementer", "--worker-id", implementer)
        (lane_a / "calc.py").write_text(FIXED)
        self.orch("verify", run, "a")
        self.orch("finish", run)
        return run

    def events(self, run):
        path = self.registry / "runs" / run / "events.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]

    def deliveries(self, run):
        return [e["data"] for e in self.events(run) if e["type"] == "run.integrated"]

    def report(self, run):
        return json.loads(self.orch("report", run, "--json").stdout)

    def branches(self):
        return self.git("branch", "--list", "orch/*", "--format=%(refname:short)").split()

    def stage_notes(self):
        (self.repo / "notes.txt").write_text("staged notes\n")
        self.git("add", "notes.txt")

    def assert_staging_preserved(self):
        self.assertEqual(self.git("show", ":notes.txt"), "staged notes\n",
                         "the caller's staged content survives integrate/reverify")
        self.assertEqual(self.git("diff", "--cached", "--name-only").strip(), "notes.txt")

    def fail_checkout(self):
        (self.repo / "test_calc.py").write_text(TESTS + BAD_TEST)

    def fix_checkout(self):
        self.git("checkout", "-q", "--", "test_calc.py")


    def test_failed_delivery_then_reverify_recovers_without_recopy(self):
        run = self.finished()
        self.stage_notes()
        self.fail_checkout()
        result = self.orch("integrate", run, ok=False)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("Delivery: failed", result.stdout)
        self.assertIn("reverify", result.stdout)
        # The diff was applied (unstaged) even though checkout verification failed.
        self.assertEqual((self.repo / "calc.py").read_text(), FIXED)
        self.assertEqual(self.git("diff", "--name-only").strip(), "calc.py\ntest_calc.py")
        self.assertEqual(self.git("diff", "--cached", "--name-only").strip(), "notes.txt")
        self.assert_staging_preserved()

        report = self.report(run)
        self.assertEqual(report["outcome"], "verified", "the lane outcome is preserved")
        self.assertEqual(report["winner"], "a")
        self.assertFalse(report["integrated"], "a failed delivery must not claim integrated")
        self.assertEqual(report["delivery_outcome"], "failed")
        self.assertEqual(report["delivery"]["outcome"], "failed")
        self.assertTrue(report["delivery"]["applied"])
        self.assertFalse(report["delivery_attempts"][0]["reverify"])
        human = self.orch("report", run).stdout
        self.assertIn("outcome verified", human)
        self.assertIn("Delivery: failed", human)

        # A plain second integrate must not re-copy the patch; it must point at reverify.
        again = self.orch("integrate", run, ok=False)
        self.assertEqual(again.returncode, 2, again.stdout + again.stderr)
        self.assertIn("already integrated", again.stderr)
        self.assertIn("reverify", again.stderr)
        self.assertEqual((self.repo / "calc.py").read_text(), FIXED)
        self.assert_staging_preserved()

        # Fix only the checkout (the applied fix stays). Re-applying would conflict here,
        # so a passing reverify proves recovery ran no copy/apply step.
        self.fix_checkout()
        recovered = self.orch("reverify", run)
        self.assertIn("Reverified checkout", recovered.stdout)
        self.assertIn("Delivery: passed", recovered.stdout)
        self.assertEqual((self.repo / "calc.py").read_text(), FIXED)
        self.assert_staging_preserved()

        report = self.report(run)
        self.assertEqual(report["outcome"], "verified")
        self.assertTrue(report["integrated"])
        self.assertEqual(report["delivery_outcome"], "passed")
        self.assertFalse(report["delivery"]["applied"], "reverify records applied=False")
        self.assertTrue(report["delivery"]["reverify"])
        self.assertEqual([d["outcome"] for d in report["delivery_attempts"]], ["failed", "passed"])
        self.assertIn("Delivery: passed", self.orch("report", run).stdout)

        raw = self.deliveries(run)
        self.assertEqual([(d["delivery_outcome"], d["applied"], d["reverify"]) for d in raw],
                         [("failed", True, False), ("passed", False, True)])

        # After a pass, reverify and plain integrate are both closed.
        refused = self.orch("reverify", run, ok=False)
        self.assertIn("already passed", refused.stderr)
        refused = self.orch("integrate", run, ok=False)
        self.assertIn("already integrated", refused.stderr)
        self.assert_staging_preserved()

    def test_reverify_refused_without_applied_delivery(self):
        run = self.finished()
        refused = self.orch("reverify", run, ok=False)
        self.assertEqual(refused.returncode, 2)
        self.assertIn("no applied delivery", refused.stderr)
        self.assertEqual((self.repo / "calc.py").read_text(), BROKEN)


    def test_skipped_delivery_then_reverify(self):
        run = self.finished()
        self.stage_notes()
        output = self.orch("integrate", run, "--no-verify").stdout
        self.assertIn("Delivery: skipped", output)
        self.assertEqual((self.repo / "calc.py").read_text(), FIXED)
        report = self.report(run)
        self.assertEqual(report["outcome"], "verified")
        self.assertTrue(report["integrated"], "legacy --no-verify still counts as integrated")
        self.assertEqual(report["delivery_outcome"], "skipped")
        self.assertIsNone(report["delivery"]["result"])
        self.assertIn("Delivery: skipped", self.orch("report", run).stdout)

        self.assertIn("Delivery: passed", self.orch("reverify", run).stdout)
        report = self.report(run)
        self.assertEqual(report["delivery_outcome"], "passed")
        self.assertEqual([d["outcome"] for d in report["delivery_attempts"]], ["skipped", "passed"])
        self.assertEqual((self.repo / "calc.py").read_text(), FIXED)
        self.assert_staging_preserved()


    def test_passed_delivery(self):
        run = self.finished()
        self.stage_notes()
        output = self.orch("integrate", run).stdout
        self.assertIn("Delivery: passed", output)
        self.assertEqual(self.git("diff", "--cached", "--name-only").strip(), "notes.txt")
        self.assert_staging_preserved()
        report = self.report(run)
        self.assertTrue(report["integrated"])
        self.assertEqual(report["delivery_outcome"], "passed")
        self.assertTrue(report["delivery"]["result"]["passed"])
        self.assertIn("Delivery: passed", self.orch("report", run).stdout)
        again = self.orch("integrate", run, ok=False)
        self.assertIn("already integrated", again.stderr)

    def test_no_delivery_report(self):
        run = self.finished()
        report = self.report(run)
        self.assertFalse(report["integrated"])
        self.assertIsNone(report["delivery"])
        self.assertIsNone(report["delivery_outcome"])
        self.assertEqual(report["delivery_attempts"], [])
        self.assertIn("Delivery: none", self.orch("report", run).stdout)


    def test_cleanup_and_prune_preserve_failed_winner_then_release_it(self):
        run = self.finished()
        self.fail_checkout()
        self.assertEqual(self.orch("integrate", run, ok=False).returncode, 1)
        branch = f"orch/{run}/a"
        self.assertEqual(self.branches(), [branch])

        kept = self.orch("cleanup", run, "--branches").stdout
        self.assertIn(f"Kept {branch}", kept)
        self.assertIn("winner not integrated", kept)
        self.assertIn("failed", kept)
        self.assertEqual(self.branches(), [branch], "a failed winner survives cleanup --branches")

        lane_a = self.registry / "runs" / run / "lanes" / "a"
        self.assertFalse(lane_a.exists(), "cleanup still removes the worktree")
        pruned = self.orch("prune", "--repo", str(self.repo), "--apply").stdout
        self.assertIn(f"Kept {branch}", pruned)
        self.assertEqual(self.branches(), [branch], "a failed winner survives prune --apply")

        self.fix_checkout()
        self.assertEqual(self.orch("reverify", run).returncode, 0)
        out = self.orch("prune", "--repo", str(self.repo), "--apply").stdout
        self.assertIn(f"Deleted branch {branch}", out)
        self.assertEqual(self.branches(), [])

    def test_cleanup_deletes_winner_after_skipped_delivery(self):
        # Legacy behaviour: --no-verify integration permits branch deletion.
        run = self.finished()
        self.orch("integrate", run, "--no-verify")
        self.orch("cleanup", run, "--branches")
        self.assertEqual(self.branches(), [])


if __name__ == "__main__":
    unittest.main()
