"""Flat-schema MCP server and zero-shell status.json tests."""
from concurrent.futures import ThreadPoolExecutor
import hermetic  # noqa: F401
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from threading import Event
import unittest
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "bin"))
from claivelib import cli, hooks, inbox, mcp_server

CLI_MCP = str(REPO / "bin/claive-mcp")


class McpServerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="claive-mcp-test-")
        self.base = Path(self.temp.name)
        self.registry = self.base / "registry"
        self.workspace = self.base / "repo"
        self.workspace.mkdir()
        subprocess.run(["git", "init", "-q", str(self.workspace)], check=True)
        (self.workspace / "app.py").write_text("x = 1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(self.workspace), "add", "."], check=True)
        subprocess.run(
            ["git", "-C", str(self.workspace), "-c", "user.name=Test", "-c", "user.email=t@e.invalid",
             "commit", "-qm", "init"],
            check=True,
        )
        self.worker_bin = self.base / "fake_claude.py"
        self.worker_bin.write_text(
            "#!/usr/bin/python3\n"
            "import json\n"
            "from pathlib import Path\n"
            "Path('app.py').write_text('x = 2\\n')\n"
            "report = {'status': 'done', 'summary': 'updated app.py', 'changed_files': ['app.py'], 'verification': [], 'risks': []}\n"
            "ans = 'Done.\\n```claive-report\\n' + json.dumps(report) + '\\n```'\n"
            "print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 's1'}), flush=True)\n"
            "print(json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'tool_use', 'id': 'u1', 'name': 'Edit', 'input': {'file_path': str(Path('app.py').resolve())}}]}}), flush=True)\n"
            "print(json.dumps({'type': 'user', 'message': {'content': [{'type': 'tool_result', 'tool_use_id': 'u1', 'content': 'ok'}]}}), flush=True)\n"
            "print(json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': ans}]}}), flush=True)\n"
            "print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': ans}), flush=True)\n",
            encoding="utf-8",
        )
        self.worker_bin.chmod(0o755)
        self.env = dict(
            os.environ,
            CLAIVE_DIR=str(self.registry),
            CLAUDE_WORKER_BINARY=str(self.worker_bin),
        )

    def tearDown(self):
        self.temp.cleanup()

    def list_workers(self, **arguments):
        result = mcp_server.dispatch_tool("claive_list", arguments)
        self.assertFalse(result["isError"], result)
        return json.loads(result["content"][0]["text"])

    def test_attention_filter_finds_current_session_decisions_before_applying_limit(self):
        question = {"kind": "needs_decision", "question": "Approve schema change?"}

        def worker(n, status, **updates):
            worker_id = f"{n:012x}"
            path = self.registry / worker_id
            path.mkdir(parents=True)
            state = dict(id=worker_id, status=status, started_at=10_000 + n,
                         supervisor_pid=os.getpid(), supervisor_identity=cli.identity(os.getpid()),
                         parent_session="codex-test", turn=2)
            state.update(updates)
            (path / "state.json").write_text(json.dumps(state), encoding="utf-8")
            return path

        failed = worker(1, "failed")
        lost = worker(2, "interrupted", needs_parent=question)
        idle_failed = worker(3, "idle", last_turn_status="failed")
        ask = worker(4, "idle", last_turn_status="completed", needs_parent=question)
        for path, turn in [(ask, 1), (worker(5, "idle", needs_parent=question), 2)]:
            (path / "requests").mkdir()
            (path / "requests/answer.json").write_text(json.dumps({"answer_for_turn": turn}))
        worker(6, "idle", needs_parent=question).joinpath("close.request").touch()
        worker(7, "completed", phase="session closed", needs_parent=question)
        worker(8, "idle", last_turn_status="completed", failure_kind="rejected")
        worker(9, "running", last_turn_status="failed")
        other = worker(10, "idle", parent_session="codex-other", needs_parent=question)
        for n in range(11, 16):
            worker(n, "completed")

        settling = worker(16, "failed", phase="failed", reusable=True, needs_parent=question)
        args = {"parent_session": "codex-test", "attention_only": True}
        with mock.patch.dict(os.environ, {"CLAIVE_DIR": str(self.registry)}):
            inbox.append({"type": "turn", "id": failed.name, "parent_session": "codex-test"})
            self.assertEqual(self.list_workers(limit=1)["workers"][0]["id"], settling.name)
            self.assertFalse(self.list_workers(active_only=True, limit=1)["workers"][0]["settled"])
            self.assertEqual([w["id"] for w in self.list_workers(attention_only=True, limit=4)["workers"]],
                             [other.name, ask.name, idle_failed.name, lost.name])
            result = self.list_workers(**args, limit=1)
            self.assertEqual([(w["id"], w["attention"]) for w in result["workers"]],
                             [(ask.name, "ask")])
            self.assertEqual(result["workers"][0]["needs_parent"], question)
            self.assertEqual([event["id"] for event in result["inbox_events"]], [failed.name])
            self.assertEqual([(w["id"], w["attention"]) for w in self.list_workers(**args)["workers"]],
                             [(ask.name, "ask"), (idle_failed.name, "failed"),
                              (lost.name, "interrupted"), (failed.name, "failed")])
            self.assertEqual([w["id"] for w in self.list_workers(**args, active_only=True)["workers"]],
                             [ask.name, idle_failed.name])
            self.assertNotIn("attention", self.list_workers(parent_session="codex-test")["workers"][0])

    def test_session_list_preserves_hook_events_and_explicit_consumers(self):
        session = "codex-test"
        with mock.patch.dict(os.environ, {"CLAIVE_DIR": str(self.registry)}):
            inbox.append({"type": "turn", "id": "worker", "parent_session": session})
            first = self.list_workers(parent_session=session)
            self.assertEqual([event["id"] for event in first["inbox_events"]], ["worker"])
            self.assertEqual(self.list_workers(parent_session=session), first)
            _, hook_output = hooks.run_pre_turn(session=session, harness="codex", as_json=True, env={})
            self.assertEqual(json.loads(hook_output)["events"], first["inbox_events"])

            inbox.append({"type": "turn", "id": "second", "parent_session": session})
            second = self.list_workers(parent_session=session, peek_inbox=False)
            self.assertEqual([event["id"] for event in second["inbox_events"]], ["second"])
            self.assertEqual(self.list_workers(parent_session=session)["inbox_events"], [])

            named = {"parent_session": session, "inbox_consumer": "observer"}
            observed = self.list_workers(**named, peek_inbox=True)["inbox_events"]
            self.assertEqual([event["id"] for event in observed], ["worker", "second"])
            self.assertEqual(self.list_workers(**named)["inbox_events"], observed)
            self.assertEqual(self.list_workers(**named)["inbox_events"], [])

    def test_replay_checkpoint_cannot_skip_an_inflight_append(self):
        session = "codex-test"
        reserved = Event()
        finish_append = Event()
        allocate = inbox._next_seq_locked
        flock = inbox.fcntl.flock

        def pause_after_reservation(base, path):
            seq = allocate(base, path)
            reserved.set()
            if not finish_append.wait(timeout=5):
                raise TimeoutError("append was never released")
            return seq

        def release_on_checkpoint(fd, operation):
            if operation == inbox.fcntl.LOCK_SH:
                finish_append.set()
            return flock(fd, operation)

        with (
            mock.patch.dict(os.environ, {"CLAIVE_DIR": str(self.registry)}),
            mock.patch.object(inbox, "_next_seq_locked", side_effect=pause_after_reservation),
            mock.patch.object(inbox.fcntl, "flock", side_effect=release_on_checkpoint),
            ThreadPoolExecutor(max_workers=1) as executor,
        ):
            writer = executor.submit(inbox.append, {"type": "turn", "id": "worker", "parent_session": session})
            try:
                self.assertTrue(reserved.wait(timeout=5))
                first = self.list_workers(parent_session=session, since_seq=0)
            finally:
                finish_append.set()
            written = writer.result(timeout=5)
            next_read = self.list_workers(parent_session=session, since_seq=first["latest_seq"])
            self.assertEqual(first["inbox_events"] + next_read["inbox_events"], [written])

    def test_replay_checkpoint_stays_in_sequence_range_with_legacy_history(self):
        self.registry.mkdir()
        legacy = {"id": "legacy", "type": "turn", "seq": 1_700_000_000_000_000_000}
        (self.registry / "inbox.jsonl").write_text(json.dumps(legacy) + "\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"CLAIVE_DIR": str(self.registry)}):
            first = self.list_workers(since_seq=0)
            self.assertEqual(first["inbox_events"], [legacy])
            self.assertEqual(first["latest_seq"], 1)
            inbox.append({"type": "turn", "id": "worker"})
            replay = self.list_workers(since_seq=first["latest_seq"])
            self.assertIn("worker", [event["id"] for event in replay["inbox_events"]])

    def test_flat_schemas_have_zero_combinators_or_constraints(self):
        names = mcp_server.validate_flat_schemas()
        self.assertEqual(
            names,
            ["claive_start", "claive_peek", "claive_steer", "claive_wait",
             "claive_cancel", "claive_verify", "claive_list",
             "claive_followup", "claive_apply", "claive_close"],
        )
        serialized = json.dumps(mcp_server.TOOL_DEFINITIONS)
        for forbidden in mcp_server.FORBIDDEN_SCHEMA_KEYS:
            self.assertNotIn(f'"{forbidden}"', serialized)
        with self.assertRaisesRegex(ValueError, "forbidden JSON Schema keywords"):
            mcp_server._validate_schema_node({"anyOf": [{"type": "string"}]}, "test")
        with self.assertRaisesRegex(ValueError, "scalar string"):
            mcp_server._validate_schema_node({"type": ["string", "null"]}, "test")

    def test_nested_worker_guard(self):
        blocked = subprocess.run(
            [CLI_MCP],
            env=dict(self.env, CLAIVE_WORKER_ID="abcdef012345"),
            input="",
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(blocked.returncode, 1)
        self.assertIn("not permitted inside a claive worker turn", blocked.stderr)

        allowed_check = subprocess.run(
            [CLI_MCP, "--check", "--json"],
            env=dict(self.env, CLAIVE_WORKER_ID="abcdef012345"),
            capture_output=True,
            text=True,
            timeout=5,
        )
        self.assertEqual(allowed_check.returncode, 0, allowed_check.stderr)
        self.assertTrue(json.loads(allowed_check.stdout)["flat_schemas"])

    def test_stdio_ndjson_and_lsp_end_to_end_with_status_json(self):
        proc = subprocess.Popen(
            [CLI_MCP],
            env=self.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            def send_ndjson(payload):
                proc.stdin.write((json.dumps(payload) + "\n").encode("utf-8"))
                proc.stdin.flush()
                line = proc.stdout.readline()
                self.assertTrue(line)
                return json.loads(line.decode("utf-8"))

            def send_lsp(payload):
                raw = json.dumps(payload).encode("utf-8")
                proc.stdin.write(f"Content-Length: {len(raw)}\r\n\r\n".encode("ascii") + raw)
                proc.stdin.flush()
                header = proc.stdout.readline().decode("ascii")
                self.assertTrue(header.lower().startswith("content-length:"))
                length = int(header.split(":", 1)[1].strip())
                blank = proc.stdout.readline()
                self.assertEqual(blank, b"\r\n")
                body = proc.stdout.read(length)
                return json.loads(body.decode("utf-8"))

            init_resp = send_ndjson({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
            self.assertEqual(init_resp["result"]["serverInfo"]["name"], "claive-mcp")
            proc.stdin.write((json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n").encode("utf-8"))
            proc.stdin.flush()

            tools_resp = send_lsp({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            self.assertEqual(len(tools_resp["result"]["tools"]), 10)

            start_resp = send_ndjson({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "claive_start",
                    "arguments": {
                        "workspace": str(self.workspace),
                        "prompt": "Update app.py",
                        "engine": "claude",
                        "alias": "mcp-worker",
                        "report": True,
                        "enable_steering": False,
                        "check": f"unit={sys.executable} -c 'import pathlib; assert \"x = 2\" in pathlib.Path(\"app.py\").read_text()'",
                        "verify_in_worktree": True,
                        "fit_checked": True,
                    },
                },
            })
            self.assertFalse(start_resp["result"]["isError"], start_resp)
            started_data = json.loads(start_resp["result"]["content"][0]["text"])
            worker_id = started_data["worker"]["id"]
            self.assertEqual(started_data["worker"]["alias"], "mcp-worker")

            wait_resp = send_ndjson({
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "claive_wait", "arguments": {"id": "@mcp-worker", "timeout": 10}},
            })
            self.assertFalse(wait_resp["result"]["isError"], wait_resp)
            waited_data = json.loads(wait_resp["result"]["content"][0]["text"])
            self.assertEqual(waited_data["worker_status"]["status"], "completed")

            status_path = self.registry / worker_id / "status.json"
            self.assertTrue(status_path.is_file())
            disk_status = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(disk_status["id"], worker_id)
            self.assertEqual(disk_status["alias"], "mcp-worker")
            self.assertEqual(disk_status["status"], "completed")
            self.assertIn("app.py", disk_status["changed_files"])
            self.assertEqual(disk_status["report"]["summary"], "updated app.py")

            peek_resp = send_ndjson({
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "claive_peek", "arguments": {"id": worker_id, "steps": 5}},
            })
            self.assertFalse(peek_resp["result"]["isError"])
            peek_data = json.loads(peek_resp["result"]["content"][0]["text"])
            self.assertGreaterEqual(peek_data["total_steps"], 1)

            verify_resp = send_lsp({
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "claive_verify", "arguments": {"id": worker_id}},
            })
            self.assertFalse(verify_resp["result"]["isError"], verify_resp)
            verify_data = json.loads(verify_resp["result"]["content"][0]["text"])
            self.assertEqual(verify_data["status"], "passed")
            disk_after_verify = json.loads(status_path.read_text(encoding="utf-8"))
            self.assertEqual(disk_after_verify["verification_status"], "passed")

            list_resp = send_ndjson({
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "claive_list", "arguments": {"limit": 5}},
            })
            self.assertFalse(list_resp["result"]["isError"])
            listed = json.loads(list_resp["result"]["content"][0]["text"])
            self.assertEqual(listed["workers"][0]["id"], worker_id)
        finally:
            proc.stdin.close()
            proc.wait(timeout=5)
            proc.stdout.close()
            proc.stderr.close()

    def test_start_require_changes_flag_and_noop_verification(self):
        tools_by_name = {t["name"]: t for t in mcp_server.TOOL_DEFINITIONS}
        self.assertIn("require_changes", tools_by_name["claive_start"]["inputSchema"]["properties"])
        self.assertIn("persistent", tools_by_name["claive_wait"]["inputSchema"]["properties"])

        noop_bin = self.base / "noop_claude.py"
        noop_bin.write_text(
            "#!/usr/bin/python3\n"
            "import json\n"
            "print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 's_noop'}), flush=True)\n"
            "print(json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'No edits.'}]}}), flush=True)\n"
            "print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'No edits.'}), flush=True)\n",
            encoding="utf-8",
        )
        noop_bin.chmod(0o755)
        with (
            mock.patch.object(cli, "launcher_path", return_value=str(REPO / "bin" / "claive")),
            mock.patch.dict(os.environ, {"CLAIVE_DIR": str(self.registry), "CLAUDE_WORKER_BINARY": str(noop_bin)}),
        ):
            bad = mcp_server.dispatch_tool("claive_start", {
                "workspace": str(self.workspace),
                "prompt": "Read only",
                "engine": "claude",
                "read_only": True,
                "require_changes": True,
                "fit_checked": True,
            })
            self.assertTrue(bad["isError"])
            self.assertIn("incompatible with --read-only", json.loads(bad["content"][0]["text"])["error"])

            started = mcp_server.dispatch_tool("claive_start", {
                "workspace": str(self.workspace),
                "prompt": "Edit something",
                "engine": "claude",
                "require_changes": True,
                "check": "existing=true",
                "fit_checked": True,
            })
            self.assertFalse(started["isError"], started)
            worker_id = json.loads(started["content"][0]["text"])["worker"]["id"]

            waited = mcp_server.dispatch_tool("claive_wait", {"id": worker_id, "timeout": 15})
            self.assertFalse(waited["isError"], waited)
            self.assertEqual(json.loads(waited["content"][0]["text"])["worker_status"]["status"], "completed")

            verified = mcp_server.dispatch_tool("claive_verify", {"id": worker_id})
            self.assertFalse(verified["isError"], verified)
            ver_data = json.loads(verified["content"][0]["text"])
            self.assertEqual(ver_data["status"], "failed")
            self.assertEqual(
                {c["name"]: c["status"] for c in ver_data["checks"]},
                {"existing": "passed", "workspace-changes": "failed"},
            )

    def test_wait_persistent_bounded_and_one_shot_heartbeat_compatibility(self):
        slow_bin = self.base / "slow_mcp_wait.py"
        release_file = self.base / "release_wait"
        slow_bin.write_text(
            "#!/usr/bin/python3\n"
            "import json, time\n"
            "from pathlib import Path\n"
            "print(json.dumps({'type': 'system', 'subtype': 'init', 'session_id': 's_wait'}), flush=True)\n"
            "deadline = time.monotonic() + 120\n"
            f"while not Path({str(release_file)!r}).exists() and time.monotonic() < deadline:\n"
            "    time.sleep(0.05)\n"
            "print(json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'Done.'}]}}), flush=True)\n"
            "print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'result': 'Done.'}), flush=True)\n",
            encoding="utf-8",
        )
        slow_bin.chmod(0o755)
        with (
            mock.patch.object(cli, "launcher_path", return_value=str(REPO / "bin" / "claive")),
            mock.patch.dict(os.environ, {"CLAIVE_DIR": str(self.registry), "CLAUDE_WORKER_BINARY": str(slow_bin)}),
        ):
            started = mcp_server.dispatch_tool("claive_start", {
                "workspace": str(self.workspace),
                "prompt": "Slow wait task",
                "engine": "claude",
                "fit_checked": True,
            })
            self.assertFalse(started["isError"], started)
            worker_id = json.loads(started["content"][0]["text"])["worker"]["id"]

            # Ordinary one-shot heartbeat retains exit_code=125 behavior + continuation guidance.
            hb_res = mcp_server.dispatch_tool("claive_wait", {"id": worker_id, "heartbeat": 0.2, "timeout": 10})
            self.assertFalse(hb_res["isError"], hb_res)
            hb_data = json.loads(hb_res["content"][0]["text"])
            self.assertEqual(hb_data["event"], "heartbeat")
            self.assertEqual(hb_data["exit_code"], 125)
            self.assertIn(worker_id, hb_data["still_running"])
            self.assertEqual(hb_data["continuation"]["action"], "rearm_wait")
            self.assertIn("persistent=true", hb_data["guidance"])

            # Persistent bounded wait stays attached past heartbeat intervals until timeout (exit 124).
            p_timeout = mcp_server.dispatch_tool("claive_wait", {
                "id": worker_id,
                "persistent": True,
                "heartbeat": 0.1,
                "timeout": 2.0,
            })
            self.assertFalse(p_timeout["isError"], p_timeout)
            p_data = json.loads(p_timeout["content"][0]["text"])
            self.assertEqual(p_data["event"], "timeout")
            self.assertEqual(p_data["exit_code"], 124)
            self.assertTrue(p_data["persistent"])
            self.assertEqual(p_data["still_running"], [worker_id])
            self.assertGreaterEqual(len(p_data["progress_updates"]), 2)
            self.assertIn("do not relaunch duplicates", p_data["guidance"])
            self.assertEqual(p_data["continuation"]["action"], "rearm_wait")
            self.assertEqual(p_data["continuation"]["recommended_wait"]["persistent"], True)
            self.assertEqual(p_data["continuation"]["recommended_wait"]["heartbeat"], 0.1)

            # Invalid heartbeat with persistent=True is rejected.
            bad_hb = mcp_server.dispatch_tool("claive_wait", {
                "id": worker_id,
                "persistent": True,
                "heartbeat": 0,
            })
            self.assertTrue(bad_hb["isError"])

            # Persistent wait settles cleanly once worker completes.
            release_file.touch()
            p_done = mcp_server.dispatch_tool("claive_wait", {
                "id": worker_id,
                "persistent": True,
                "heartbeat": 0.1,
                "timeout": 10,
            })
            self.assertFalse(p_done["isError"], p_done)
            done_data = json.loads(p_done["content"][0]["text"])
            self.assertEqual(done_data["event"], "worker")
            self.assertEqual(done_data["exit_code"], 0)
            self.assertTrue(done_data["persistent"])
            self.assertEqual(done_data["worker_status"]["status"], "completed")

    def test_wait_persistent_caps_timeout_and_guides_empty_inbox_timeout(self):
        recorded = []

        def fake_wait_cli(cmd, timeout=60.0):
            recorded.append((cmd, timeout))
            payload = {
                "event": "timeout",
                "worker": None,
                "code": 124,
                "inbox_events": [],
                "still_running": ["aaaa1111bbbb"],
                "previews": [],
            }
            return 124, json.dumps(payload), "Progress after 30s:\n  aaaa1111bbbb running\n"

        with mock.patch.object(mcp_server, "_run_cli", side_effect=fake_wait_cli):
            res = mcp_server.dispatch_tool("claive_wait", {
                "id": "aaaa1111bbbb",
                "persistent": True,
                "timeout": 900,
            })
        self.assertFalse(res["isError"], res)
        cmd, sub_timeout = recorded[0]
        self.assertIn("--timeout", cmd)
        self.assertEqual(cmd[cmd.index("--timeout") + 1], "300.0")
        self.assertIn("--persistent", cmd)
        self.assertIn("--heartbeat", cmd)
        self.assertEqual(sub_timeout, 315.0)
        data = json.loads(res["content"][0]["text"])
        self.assertTrue(data["timeout_capped"])
        self.assertIn("MCP cap 300s", data["guidance"])
        self.assertEqual(data["progress_updates"], ["Progress after 30s:\n  aaaa1111bbbb running"])

        def fake_empty_timeout(cmd, timeout=60.0):
            return 124, json.dumps({"event": "timeout", "worker": None, "code": 124, "inbox_events": []}), ""

        with mock.patch.object(mcp_server, "_run_cli", side_effect=fake_empty_timeout):
            empty_res = mcp_server.dispatch_tool("claive_wait", {"inbox_consumer": "ops", "timeout": 5})
        self.assertFalse(empty_res["isError"], empty_res)
        empty_data = json.loads(empty_res["content"][0]["text"])
        self.assertEqual(empty_data["continuation"]["action"], "check_list_or_rearm")
        self.assertIn("claive_list", empty_data["guidance"])

    def test_worker_exit_code_is_not_a_timer_event(self):
        for code in (124, 125):
            reply = json.dumps(dict(event="worker", worker=None, code=code))
            with mock.patch.object(mcp_server, "_run_cli", return_value=(code, reply, "")):
                result = mcp_server._tool_wait({"id": "aaaa1111bbbb", "timeout": 900})
            self.assertNotIn("continuation", result)
            self.assertNotIn("timeout_capped", result)

    def test_apply_does_not_fallback_to_worktree_apply(self):
        calls = []

        def fake_cli(cmd, timeout=60.0):
            calls.append(cmd)
            return 2, "", "claive: error: argument action: invalid choice: 'apply'\n"

        with mock.patch.object(mcp_server, "_run_cli", side_effect=fake_cli):
            res = mcp_server.dispatch_tool("claive_apply", {"id": "aaaa1111bbbb", "close": True})
        self.assertTrue(res["isError"])
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "apply")
        self.assertNotIn("worktree", calls[0])
        self.assertIn("invalid choice", json.loads(res["content"][0]["text"])["error"])

        # Top-level gate enforcement failure (unverified worker) must also refuse without fallback.
        with (
            mock.patch.object(cli, "launcher_path", return_value=str(REPO / "bin" / "claive")),
            mock.patch.dict(os.environ, {"CLAIVE_DIR": str(self.registry), "CLAUDE_WORKER_BINARY": str(self.worker_bin)}),
        ):
            started = mcp_server.dispatch_tool("claive_start", {
                "workspace": str(self.workspace),
                "prompt": "Update app.py",
                "engine": "claude",
                "worktree": True,
                "require_changes": True,
                "fit_checked": True,
            })
            self.assertFalse(started["isError"], started)
            worker_id = json.loads(started["content"][0]["text"])["worker"]["id"]
            waited = mcp_server.dispatch_tool("claive_wait", {"id": worker_id, "timeout": 15})
            self.assertFalse(waited["isError"], waited)
            unverified_apply = mcp_server.dispatch_tool("claive_apply", {"id": worker_id})
            self.assertTrue(unverified_apply["isError"])
            self.assertIn("claive verify", json.loads(unverified_apply["content"][0]["text"])["error"])


if __name__ == "__main__":
    unittest.main()
