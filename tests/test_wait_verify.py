"""Focused hermetic tests for bin/claivelib/wait_verify.py."""
import hermetic  # noqa: F401
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
from claivelib import acceptance as a, wait_verify


def _init_repo(workspace: Path) -> None:
    workspace.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", str(workspace)], check=True)
    (workspace / "app.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(workspace), "add", "."], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(workspace),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "init",
        ],
        check=True,
    )


class WaitVerifyOptionTests(unittest.TestCase):
    def test_accepts_single_and_all_explicit_local_ids(self):
        noop = lambda _msg: None
        wait_verify.validate_wait_options(ids=["abc123def456"], check_nested=noop)
        wait_verify.validate_wait_options(ids=["abc123def456", "fedcba654321"], all_workers=True, check_nested=noop)
        wait_verify.validate_wait_targets(["abc123def456", "fedcba654321"])

    def test_rejects_nested_remote_ambiguous_and_non_explicit_waits(self):
        def deny(msg):
            raise ValueError(msg)

        noop = lambda _msg: None
        with self.assertRaisesRegex(ValueError, "CLAIVE_WORKER_ID"):
            wait_verify.validate_wait_options(ids=["abc123def456"], check_nested=deny)
        for kwargs, pattern in (
            (dict(ids=["abc123def456"], host="remote"), "local"),
            (dict(ids=["abc123def456"], host="local"), "local"),
            (dict(ids=["abc123def456"], all_hosts=True), "local"),
            (dict(ids=[], inbox="ops"), "inbox"),
            (dict(ids=["abc123def456"], inbox="ops"), "inbox"),
            (dict(ids=["abc123def456"], parent_session="sess-1"), "session"),
            (dict(ids=["abc123def456"], since_seq=3), "since-seq"),
            (dict(ids=[]), "explicit"),
            (dict(ids=["   "]), "valid explicit"),
            (dict(ids=["abc123def456"], any_mode=True), "--any"),
            (dict(ids=["abc123def456", "fedcba654321"], any_mode=True), "--any"),
            (dict(ids=["abc123def456", "fedcba654321"], all_workers=False), "--all"),
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaisesRegex(ValueError, pattern):
                    wait_verify.validate_wait_options(check_nested=noop, **kwargs)

        with self.assertRaisesRegex(ValueError, "duplicate"):
            wait_verify.validate_wait_targets(["abc123def456", "abc123def456"])
        with self.assertRaisesRegex(ValueError, "valid explicit"):
            wait_verify.validate_wait_targets([""])


class WaitVerifyExecutionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="claive-wait-verify-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.noop_nested = lambda _msg: None

    def _make_worker(self, worker_id, *, checks=None, status="completed", last_turn_status=None,
                     turn=1, needs_parent=False, mutate=None, write_execution=True, queue_depth=0):
        workspace = self.root / f"ws-{worker_id}"
        _init_repo(workspace)
        job = self.root / worker_id
        job.mkdir(parents=True, exist_ok=True)
        contract = {}
        if checks is not None:
            contract["checks"] = checks
        state = {
            "id": worker_id,
            "status": "running",
            "workspace": str(workspace),
            "turn": turn,
            "acceptance_contract": contract,
            "needs_parent": needs_parent,
            "queue_depth": queue_depth,
            "settled": True,
        }
        a.begin(job, state)
        if mutate is not None:
            mutate(workspace)
        state["status"] = status
        if last_turn_status is not None:
            state["last_turn_status"] = last_turn_status
        if write_execution:
            a.finish(job, state)
        (job / "state.json").write_text(json.dumps(state), encoding="utf-8")
        return job, workspace, state

    def _loader(self, job):
        return json.loads((job / "state.json").read_text(encoding="utf-8"))

    def test_passed_check_verifies_and_never_auto_accepts(self):
        checks = [{"name": "ok", "command": [sys.executable, "-c", "print('checked')"]}]
        job, workspace, state = self._make_worker(
            "aaaa11112222",
            checks=checks,
            mutate=lambda ws: (ws / "app.txt").write_text("edited\n", encoding="utf-8"),
        )
        summary, states = wait_verify.verify_targets(
            [(state["id"], job, state)],
            state_loader=self._loader,
            check_nested=self.noop_nested,
        )
        self.assertEqual(summary["status"], "passed")
        self.assertEqual(summary["code"], 0)
        record = summary["workers"]["aaaa11112222"]
        self.assertEqual(record["status"], "passed")
        self.assertEqual(record["code"], 0)
        self.assertEqual(record["acceptance_status"], "pending")
        self.assertEqual(record["checks"][0]["status"], "passed")
        self.assertEqual(a.view(job, states["aaaa11112222"])["acceptance"]["status"], "pending")
        self.assertEqual(a.view(job, state)["verification"]["status"], "passed")
        text = wait_verify.format_text(summary)
        self.assertIn("Wait verification: passed (acceptance: pending)", text)
        self.assertTrue((workspace / "app.txt").exists())

    def test_reusable_idle_completed_turn_verifies(self):
        checks = [{"name": "ok", "command": [sys.executable, "-c", "print('ok')"]}]
        job, _ws, state = self._make_worker(
            "bbbb11112222",
            checks=checks,
            status="idle",
            last_turn_status="completed",
            write_execution=False,
        )
        exec_state = dict(state, status="completed")
        a.finish(job, exec_state)
        (job / "state.json").write_text(json.dumps(state), encoding="utf-8")

        summary, _ = wait_verify.verify_targets(
            [(state["id"], job, state)],
            state_loader=self._loader,
            check_nested=self.noop_nested,
        )
        self.assertEqual(summary["status"], "passed")
        self.assertEqual(summary["code"], 0)
        self.assertEqual(summary["workers"]["bbbb11112222"]["acceptance_status"], "pending")

    def test_default_check_nested_rejects_worker_env(self):
        with mock.patch.dict(os.environ, {"CLAIVE_WORKER_ID": "111122223333"}, clear=False):
            os.environ.pop("CLAIVE_ALLOW_NESTED", None)
            with self.assertRaisesRegex(ValueError, "CLAIVE_WORKER_ID"):
                wait_verify.validate_wait_options(ids=["abc123def456"])
        with mock.patch.dict(os.environ, {"CLAIVE_WORKER_ID": "111122223333", "CLAIVE_ALLOW_NESTED": "1"}, clear=False):
            wait_verify.validate_wait_options(ids=["abc123def456"])

    def test_missing_or_invalid_checks_fail_closed_without_mutating_evidence(self):
        for idx, checks in enumerate((None, [], [{"name": "", "command": ["true"]}], "not-a-list")):
            with self.subTest(checks=checks):
                worker_id = f"cccc0000000{idx}"
                job, _ws, state = self._make_worker(worker_id, checks=None)
                if checks is not None:
                    state["acceptance_contract"] = {"checks": checks}
                    (job / "state.json").write_text(json.dumps(state), encoding="utf-8")
                before_ver = (a.directory(job, state) / "verification.json").read_text(encoding="utf-8")
                before_acc = (a.directory(job, state) / "acceptance.json").read_text(encoding="utf-8")
                called = False

                def should_not_run(_path, _state):
                    nonlocal called
                    called = True
                    raise AssertionError("verifier must not be called when checks are missing/invalid")

                summary, _ = wait_verify.verify_targets(
                    [(worker_id, job, state)],
                    state_loader=self._loader,
                    verifier=should_not_run,
                    check_nested=self.noop_nested,
                )
                self.assertFalse(called)
                self.assertEqual(summary["status"], "blocked")
                self.assertEqual(summary["code"], 2)
                self.assertEqual(summary["workers"][worker_id]["acceptance_status"], "pending")
                self.assertEqual((a.directory(job, state) / "verification.json").read_text(encoding="utf-8"), before_ver)
                self.assertEqual((a.directory(job, state) / "acceptance.json").read_text(encoding="utf-8"), before_acc)

    def test_missing_or_non_completed_execution_record_fails_closed(self):
        checks = [{"name": "ok", "command": [sys.executable, "-c", "print('ok')"]}]
        missing_job, _ws1, missing_state = self._make_worker("c11111112222", checks=checks, write_execution=False)
        called = False

        def should_not_run(_path, _state):
            nonlocal called
            called = True
            raise AssertionError("verifier must not run without completed execution.json")

        missing_summary, _ = wait_verify.verify_targets(
            [(missing_state["id"], missing_job, missing_state)],
            state_loader=self._loader,
            verifier=should_not_run,
            check_nested=self.noop_nested,
        )
        self.assertFalse(called)
        self.assertEqual(missing_summary["status"], "blocked")
        self.assertEqual(missing_summary["code"], 2)

        failed_exec_job, _ws2, failed_exec_state = self._make_worker(
            "c22222222222", checks=checks, write_execution=False
        )
        a.finish(failed_exec_job, dict(failed_exec_state, status="failed"))
        failed_summary, _ = wait_verify.verify_targets(
            [(failed_exec_state["id"], failed_exec_job, failed_exec_state)],
            state_loader=self._loader,
            verifier=should_not_run,
            check_nested=self.noop_nested,
        )
        self.assertFalse(called)
        self.assertEqual(failed_summary["status"], "blocked")
        self.assertIn("not a completed record", failed_summary["workers"]["c22222222222"]["reason"])

    def test_failed_check_and_blocked_check_return_exit_2(self):
        fail_job, _ws1, fail_state = self._make_worker(
            "dddd11112222",
            checks=[{"name": "boom", "command": [sys.executable, "-c", "raise SystemExit(1)"]}],
        )
        fail_summary, _ = wait_verify.verify_targets(
            [(fail_state["id"], fail_job, fail_state)],
            state_loader=self._loader,
            check_nested=self.noop_nested,
        )
        self.assertEqual(fail_summary["status"], "failed")
        self.assertEqual(fail_summary["code"], 2)
        self.assertEqual(fail_summary["workers"]["dddd11112222"]["acceptance_status"], "pending")

        blk_job, _ws2, blk_state = self._make_worker(
            "eeee11112222",
            checks=[{"name": "missing", "command": ["/nonexistent/claive-check-bin"]}],
        )
        blk_summary, _ = wait_verify.verify_targets(
            [(blk_state["id"], blk_job, blk_state)],
            state_loader=self._loader,
            check_nested=self.noop_nested,
        )
        self.assertEqual(blk_summary["status"], "blocked")
        self.assertEqual(blk_summary["code"], 2)

    def test_stale_workspace_and_turn_drift_and_queue_depth_fail_closed(self):
        checks = [{"name": "ok", "command": [sys.executable, "-c", "print('ok')"]}]
        stale_job, stale_ws, stale_state = self._make_worker("f11111112222", checks=checks)
        (stale_ws / "app.txt").write_text("changed after finish\n", encoding="utf-8")
        stale_summary, _ = wait_verify.verify_targets(
            [(stale_state["id"], stale_job, stale_state)],
            state_loader=self._loader,
            check_nested=self.noop_nested,
        )
        self.assertEqual(stale_summary["status"], "blocked")
        self.assertEqual(stale_summary["code"], 2)
        self.assertIn("changed since execution", stale_summary["workers"]["f11111112222"]["reason"])

        turn_job, _ws, turn_state = self._make_worker("f22222222222", checks=checks)
        advanced = dict(turn_state, turn=2)
        (turn_job / "state.json").write_text(json.dumps(advanced), encoding="utf-8")
        turn_summary, _ = wait_verify.verify_targets(
            [(turn_state["id"], turn_job, turn_state)],
            state_loader=self._loader,
            check_nested=self.noop_nested,
        )
        self.assertEqual(turn_summary["status"], "blocked")
        self.assertIn("new turn", turn_summary["workers"]["f22222222222"]["reason"])

        q_job, _ws, q_state = self._make_worker("f33333332222", checks=checks, queue_depth=1)
        q_summary, _ = wait_verify.verify_targets(
            [(q_state["id"], q_job, q_state)],
            state_loader=self._loader,
            check_nested=self.noop_nested,
        )
        self.assertEqual(q_summary["status"], "blocked")
        self.assertIn("no longer settled", q_summary["workers"]["f33333332222"]["reason"])

    def test_mismatched_verifier_status_fails_closed(self):
        checks = [{"name": "req", "command": [sys.executable, "-c", "print('ok')"], "required": True}]
        job, _ws, state = self._make_worker("f44444442222", checks=checks)
        summary, _ = wait_verify.verify_targets(
            [(state["id"], job, state)],
            state_loader=self._loader,
            verifier=lambda _p, _s: {"status": "passed", "checks": [{"name": "req", "status": "failed"}]},
            check_nested=self.noop_nested,
        )
        self.assertEqual(summary["status"], "blocked")
        self.assertEqual(summary["code"], 2)
        self.assertIn("did not match", summary["workers"]["f44444442222"]["reason"])

    def test_multi_worker_all_verifies_every_worker_and_fails_on_any_non_pass(self):
        pass_job, _ws1, pass_state = self._make_worker(
            "a00000000001",
            checks=[{"name": "ok", "command": [sys.executable, "-c", "print('ok')"]}],
        )
        fail_job, _ws2, fail_state = self._make_worker(
            "a00000000002",
            checks=[{"name": "bad", "command": [sys.executable, "-c", "raise SystemExit(1)"]}],
        )
        summary, _ = wait_verify.verify_targets(
            [(pass_state["id"], pass_job, pass_state), (fail_state["id"], fail_job, fail_state)],
            state_loader=self._loader,
            check_nested=self.noop_nested,
        )
        self.assertEqual(summary["status"], "failed")
        self.assertEqual(summary["code"], 2)
        self.assertEqual(summary["workers"]["a00000000001"]["status"], "passed")
        self.assertEqual(summary["workers"]["a00000000002"]["status"], "failed")
        formatted = wait_verify.format_text(summary, all_workers=True)
        self.assertIn("Wait verification: failed", formatted)
        self.assertIn("a00000000001: passed", formatted)
        self.assertIn("a00000000002: failed", formatted)

        pending_summary, _ = wait_verify.verify_targets(
            [(pass_state["id"], pass_job, pass_state)],
            pending_ids=["a00000000002"],
            state_loader=self._loader,
            check_nested=self.noop_nested,
        )
        self.assertEqual(pending_summary["status"], "blocked")
        self.assertEqual(pending_summary["code"], 2)

        nonzero_summary, _ = wait_verify.verify_targets(
            [(pass_state["id"], pass_job, pass_state)],
            wait_code=3,
            state_loader=self._loader,
            check_nested=self.noop_nested,
        )
        self.assertEqual(nonzero_summary["status"], "blocked")
        self.assertEqual(nonzero_summary["code"], 2)

        dup_summary, _ = wait_verify.verify_targets(
            [(pass_state["id"], pass_job, pass_state), ("@alias", pass_job, pass_state)],
            state_loader=self._loader,
            check_nested=self.noop_nested,
        )
        self.assertEqual(dup_summary["status"], "blocked")
        self.assertIn("duplicate", dup_summary["reason"])

    def test_format_text_strips_terminal_controls(self):
        summary = {
            "status": "blocked",
            "code": 2,
            "workers": {
                "a00000000009": {
                    "worker": "a00000000009",
                    "status": "blocked",
                    "acceptance_status": "pending",
                    "reason": "bad\x1b[2Jreason\x07",
                    "warning": "warn\x1b[31mtext",
                }
            },
        }
        rendered = wait_verify.format_text(summary)
        self.assertNotIn("\x1b", rendered)
        self.assertNotIn("\x07", rendered)
        self.assertIn("badreason", rendered)
        self.assertIn("warntext", rendered)


if __name__ == "__main__":
    unittest.main()
