"""Focused unit tests for compact read-only team status."""
import hermetic  # noqa: F401  (must run before claivelib reads the environment)
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "bin"))
from claivelib import idle_sessions, team_status


class TeamStatusTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="team-status-test-")
        self.root = Path(self.temp.name)
        self.registry = self.root / "registry"
        self.registry.mkdir()
        self.config = self.root / "config.json"
        self.workspace = self.root / "workspace"
        self.workspace.mkdir()
        self._saved_env = {
            "CLAIVE_DIR": os.environ.get("CLAIVE_DIR"),
            "CLAIVE_CONFIG": os.environ.get("CLAIVE_CONFIG"),
        }
        os.environ["CLAIVE_DIR"] = str(self.registry)
        os.environ["CLAIVE_CONFIG"] = str(self.config)

    def tearDown(self):
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.temp.cleanup()

    def write_config(self, teams_map):
        self.config.write_text(
            json.dumps({
                "roles": {
                    "worker": {"engine": "pi", "read_only": False, "preamble": "w"},
                },
                "teams": teams_map,
            }),
            encoding="utf-8",
        )

    def write_aliases(self, mapping):
        (self.registry / "aliases.json").write_text(json.dumps(mapping), encoding="utf-8")

    def create_worker(self, worker_id, state, *, evidence=None, files=None):
        job_dir = self.registry / worker_id
        job_dir.mkdir(parents=True, exist_ok=True)
        record = {
            "id": worker_id,
            "engine": "pi",
            "model": "mimo-v2.6-flash-free",
            "workspace": str(self.workspace),
            "started_at": time.time() - 60,
            "turn": 1,
            "reusable": True,
            "status": "idle",
            "last_turn_status": "completed",
            "supervisor_pid": os.getpid(),
            "supervisor_identity": self._own_identity(),
        }
        record.update(state)
        (job_dir / "state.json").write_text(json.dumps(record), encoding="utf-8")
        if evidence:
            turn_dir = job_dir / "evidence" / f"turn-{record.get('turn', 1):04}"
            turn_dir.mkdir(parents=True, exist_ok=True)
            for name, payload in evidence.items():
                (turn_dir / f"{name}.json").write_text(json.dumps(payload), encoding="utf-8")
        if files:
            for rel, content in files.items():
                target = job_dir / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
        return job_dir

    def _own_identity(self):
        from claivelib import cli

        return cli.identity(os.getpid())

    def call(self, name, json_output=False):
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = team_status.team_status(name, json_output=json_output)
        return code, buf.getvalue()

    def test_unknown_team_raises(self):
        self.write_config({"alpha": {"members": {"dev": "worker"}}})
        with self.assertRaisesRegex(ValueError, "unknown team: missing"):
            team_status.team_status("missing")

    def test_rebound_alias_does_not_suggest_reuse(self):
        self.write_config({"alpha": {"members": {"dev": "worker"}}})
        self.create_worker("000000000001", {
            "status": "idle", "reusable": True,
            "team": {"name": "other", "member": "dev", "role": "worker"},
        })
        self.write_aliases({"alpha-dev": "000000000001"})
        _, raw = self.call("alpha", json_output=True)
        member = json.loads(raw)["members"][0]
        self.assertEqual(member["reuse"]["action"], "hold")
        self.assertIn("different team", member["reuse"]["reason"])

    def test_clean_idle_unbound_fallback_and_text_output(self):
        self.write_config({
            "alpha": {
                "members": {
                    "dev": "worker",
                    "rev": "reviewer",
                    "idle_new": "oracle",
                }
            }
        })
        self.create_worker(
            "000000000001",
            {
                "model": "resolved-model-b",
                "fallbacks": [{"model": "initial-model-a", "failure_kind": "rate_limit"}],
                "acceptance_contract": {"checks": [{"name": "tests", "required": True}]},
            },
            evidence={
                "execution": {"execution": "completed", "turn": 1, "changed_paths": ["a.py"]},
                "verification": {"status": "passed", "checks": [{"name": "tests", "status": "passed"}]},
                "acceptance": {"status": "accepted"},
            },
        )
        self.create_worker(
            "000000000002",
            {"status": "idle", "reusable": True, "model": "big-pickle"},
        )
        self.write_aliases({
            "alpha-dev": "000000000001",
            "alpha-rev": "000000000002",
        })

        code, raw = self.call("alpha", json_output=True)
        self.assertEqual(code, 0)
        data = json.loads(raw)
        self.assertEqual(data["name"], "alpha")
        by_alias = {m["alias"]: m for m in data["members"]}

        dev = by_alias["@alpha-dev"]
        self.assertEqual(dev["model"], "resolved-model-b")
        self.assertEqual(dev["fallback_count"], 1)
        self.assertEqual(dev["fallback_from"], "initial-model-a")
        self.assertEqual(dev["state"], "idle")
        self.assertEqual(dev["verification"], "passed")
        self.assertEqual(dev["acceptance"], "accepted")
        self.assertEqual(dev["blockers"], [])
        self.assertEqual(dev["reuse"]["action"], "reuse")
        self.assertTrue(dev["reuse"]["safe"])

        rev = by_alias["@alpha-rev"]
        self.assertEqual(rev["state"], "idle")
        self.assertEqual(rev["verification"], "not_run")
        self.assertEqual(rev["acceptance"], "pending")
        self.assertEqual(rev["blockers"], [])
        self.assertEqual(rev["reuse"]["action"], "reuse")
        self.assertTrue(rev["reuse"]["safe"])

        oracle = by_alias["@alpha-idle_new"]
        self.assertIsNone(oracle["worker_id"])
        self.assertIsNone(oracle["model"])
        self.assertEqual(oracle["state"], "none")
        self.assertIsNone(oracle["verification"])
        self.assertIsNone(oracle["acceptance"])
        self.assertEqual(oracle["blockers"], [])
        self.assertEqual(oracle["reuse"]["action"], "launch")
        self.assertFalse(oracle["reuse"]["safe"])

        code, text = self.call("alpha", json_output=False)
        self.assertEqual(code, 0)
        self.assertIn("Team alpha", text)
        self.assertIn("@alpha-dev | model=resolved-model-b (fb=1 from=initial-model-a)", text)
        self.assertIn("verify=passed | accept=accepted | blockers=none | reuse=reuse", text)
        self.assertIn("@alpha-idle_new | model=none | state=none | verify=none | accept=none", text)

        # Read-only guarantee: no status.json created for synthetic workers.
        self.assertFalse((self.registry / "000000000001" / "status.json").exists())

    def test_conservative_idle_reuse_blocks(self):
        retained = self.root / "wt"
        retained.mkdir()
        self.write_config({
            "beta": {
                "members": {
                    "q": "worker",
                    "wt": "worker",
                    "fail": "worker",
                    "ttl": "worker",
                    "mon": "worker",
                    "ver": "worker",
                    "nonreuse": "worker",
                    "rej": "worker",
                    "own": "worker",
                    "park": "worker",
                }
            }
        })
        self.create_worker("000000000011", {"needs_parent": "confirm scope"})
        self.create_worker("000000000012", {"retained_worktree": str(retained)})
        self.create_worker("000000000013", {"last_turn_status": "failed"})
        self.create_worker(
            "000000000014",
            {"status": "completed", "phase": idle_sessions.PHASE, "reusable": True},
        )
        self.create_worker("000000000015", {}, files={"monitors/m1.json": "{}"})
        self.create_worker(
            "000000000016",
            {"acceptance_contract": {"checks": [{"name": "unit", "required": True}]}},
            evidence={
                "execution": {"execution": "completed", "turn": 1, "changed_paths": []},
                "verification": {"status": "failed", "checks": [{"name": "unit", "status": "failed"}]},
                "acceptance": {"status": "pending"},
            },
        )
        self.create_worker("000000000017", {"status": "idle", "reusable": False})
        self.create_worker(
            "000000000018",
            {},
            evidence={"acceptance": {"status": "rejected"}},
        )
        self.create_worker(
            "000000000019",
            {"acceptance_contract": {"owned_paths": ["src/"]}},
            evidence={
                "execution": {"execution": "completed", "turn": 1, "changed_paths": ["other/x.py"]},
                "acceptance": {"status": "accepted"},
            },
        )
        self.create_worker("00000000001a", {}, files={"parked.json": "{}"})

        self.write_aliases({
            "beta-q": "000000000011",
            "beta-wt": "000000000012",
            "beta-fail": "000000000013",
            "beta-ttl": "000000000014",
            "beta-mon": "000000000015",
            "beta-ver": "000000000016",
            "beta-nonreuse": "000000000017",
            "beta-rej": "000000000018",
            "beta-own": "000000000019",
            "beta-park": "00000000001a",
        })

        _, raw = self.call("beta", json_output=True)
        by_name = {m["name"]: m for m in json.loads(raw)["members"]}

        for member_name in ("q", "wt", "fail", "ttl", "mon", "ver", "nonreuse", "rej", "own"):
            self.assertFalse(by_name[member_name]["reuse"]["safe"], member_name)
            self.assertEqual(by_name[member_name]["reuse"]["action"], "hold", member_name)
        self.assertIn("awaiting parent or closing", by_name["q"]["blockers"])
        self.assertIn("unaccepted worktree", by_name["wt"]["blockers"])
        self.assertIn("last turn failed", by_name["fail"]["blockers"])
        self.assertIn("idle session suspended (ttl closed)", by_name["ttl"]["blockers"])
        self.assertIn("attached monitor", by_name["mon"]["blockers"])
        self.assertIn("verification failed", by_name["ver"]["blockers"])
        self.assertIn("turn rejected", by_name["rej"]["blockers"])
        self.assertTrue(any("ownership violation" in b for b in by_name["own"]["blockers"]))
        self.assertEqual(by_name["park"]["reuse"]["action"], "wait")
        self.assertFalse(by_name["park"]["reuse"]["safe"])
        self.assertIn("parked", by_name["park"]["blockers"])

    def test_queued_running_terminal_missing_and_unreadable(self):
        self.write_config({
            "gamma": {
                "members": {
                    "queued": "worker",
                    "running": "worker",
                    "done": "worker",
                    "failed": "worker",
                    "gone": "worker",
                    "bad": "worker",
                }
            }
        })
        self.create_worker(
            "000000000021",
            {"status": "idle"},
            files={"requests/0001.json": json.dumps({"request_id": "0001"})},
        )
        self.create_worker("000000000022", {"status": "running", "model": "\x1b[31mfast\nmodel"})
        self.create_worker("000000000023", {"status": "completed", "reusable": False})
        self.create_worker(
            "000000000024",
            {"status": "failed", "reusable": False, "failure_kind": "timeout"},
        )
        bad_dir = self.registry / "000000000026"
        bad_dir.mkdir()
        (bad_dir / "state.json").write_text("{corrupt", encoding="utf-8")

        self.write_aliases({
            "gamma-queued": "000000000021",
            "gamma-running": "000000000022",
            "gamma-done": "000000000023",
            "gamma-failed": "000000000024",
            "gamma-gone": "000000000025",
            "gamma-bad": "000000000026",
        })

        _, raw = self.call("gamma", json_output=True)
        by_name = {m["name"]: m for m in json.loads(raw)["members"]}

        self.assertEqual(by_name["queued"]["state"], "queued")
        self.assertEqual(by_name["queued"]["reuse"]["action"], "wait")
        self.assertIn("queued work", by_name["queued"]["blockers"])

        self.assertEqual(by_name["running"]["state"], "running")
        self.assertEqual(by_name["running"]["reuse"]["action"], "wait")

        self.assertEqual(by_name["done"]["state"], "completed")
        self.assertEqual(by_name["done"]["reuse"]["action"], "fresh")
        self.assertFalse(by_name["done"]["reuse"]["safe"])

        self.assertEqual(by_name["failed"]["state"], "failed")
        self.assertEqual(by_name["failed"]["reuse"]["action"], "fresh")
        self.assertIn("failed: timeout", by_name["failed"]["blockers"])

        self.assertEqual(by_name["gone"]["state"], "missing")
        self.assertEqual(by_name["gone"]["reuse"]["action"], "fresh")

        self.assertEqual(by_name["bad"]["state"], "unreadable")
        self.assertEqual(by_name["bad"]["reuse"]["action"], "hold")

        _, text = self.call("gamma", json_output=False)
        self.assertNotIn("\x1b", text)
        self.assertIn("model=fastmodel", text)

    def test_required_verification_overrides_stale_summary_status(self):
        self.write_config({"delta": {"members": {"dev": "worker"}}})
        self.create_worker(
            "000000000031",
            {"acceptance_contract": {"checks": [{"name": "lint", "required": True}]}},
            evidence={
                "execution": {"execution": "completed", "turn": 1, "changed_paths": []},
                "verification": {"status": "passed", "checks": []},
                "acceptance": {"status": "accepted"},
            },
        )
        self.write_aliases({"delta-dev": "000000000031"})

        _, raw = self.call("delta", json_output=True)
        dev = json.loads(raw)["members"][0]
        self.assertEqual(dev["verification"], "not_run")
        self.assertIn("verification not_run", dev["blockers"])
        self.assertEqual(dev["reuse"]["action"], "hold")
        self.assertFalse(dev["reuse"]["safe"])

    def test_malformed_verification_checks_and_terminal_pending_contract(self):
        self.write_config({"eps": {"members": {"m": "worker", "t": "worker"}}})
        self.create_worker(
            "000000000041",
            {},
            evidence={
                "verification": {"status": "passed", "checks": [{"bad": 1}]},
            },
        )
        self.create_worker(
            "000000000042",
            {
                "status": "completed",
                "reusable": False,
                "acceptance_contract": {"checks": [{"name": "unit", "required": True}]},
            },
            evidence={
                "execution": {"execution": "completed", "turn": 1, "changed_paths": []},
                "verification": {"status": "passed", "checks": [{"name": "unit", "status": "passed"}]},
                "acceptance": {"status": "pending"},
            },
        )
        self.write_aliases({"eps-m": "000000000041", "eps-t": "000000000042"})

        _, raw = self.call("eps", json_output=True)
        by_name = {m["name"]: m for m in json.loads(raw)["members"]}
        self.assertEqual(by_name["m"]["verification"], "blocked")
        self.assertIn("verification evidence is malformed", by_name["m"]["blockers"])
        self.assertEqual(by_name["m"]["reuse"]["action"], "hold")
        self.assertIn("acceptance pending", by_name["t"]["blockers"])
        self.assertEqual(by_name["t"]["reuse"]["action"], "hold")


if __name__ == "__main__":
    unittest.main()
