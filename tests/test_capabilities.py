import hermetic  # noqa: F401  (must run before claivelib reads the environment)
"""Models, efforts and flags come from the installed CLI, and a vendor change stays contained."""
import contextlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "bin"))
from claivelib import capabilities, cli, config, enginecheck
from claivelib.engine import TurnRequest
from claivelib.engines import get_engine

CLAUDE = '''#!/usr/bin/env python3
import json, os, sys, time
root = os.path.dirname(os.path.realpath(__file__))
spec = json.load(open(os.path.join(root, "spec.json")))
if "--help" in sys.argv:
    print("Options:\\n" + "\\n".join("  " + flag + " <value>  text --not-a-flag" for flag in spec["flags"]))
    sys.exit()
open(os.path.join(root, "probes"), "a").write(json.dumps(sys.argv[1:]) + "\\n")
if spec.get("fail"):
    sys.exit(3)
time.sleep(spec.get("sleep", 0))
request = json.loads(sys.stdin.readline())
assert request["request"]["subtype"] == "initialize"
print("a banner line")
print(json.dumps({"type": "system", "subtype": "future_event"}))
print(json.dumps({"type": "control_response", "response": {"subtype": "success", "response": {
    "claude_code_version": spec["version"],
    "models": [{"value": "default", "resolvedModel": spec["models"][0]}] + [
        {"value": "alias", "resolvedModel": name, "supportedEffortLevels": ["low", "high"]}
        for name in spec["models"]]}}}), flush=True)
sys.stdin.read()
'''
CODEX = '''#!/usr/bin/env python3
import json, sys
if "--help" in sys.argv:
    print("  -c, --config <key=value>\\n          prose --model\\n  -m, --model <MODEL>\\n      --json")
    if "exec" in sys.argv:
        print("      --effort <LEVEL>\\n      --web-search <MODE>")
        if "resume" not in sys.argv:
            print("      --service-tier <TIER>")
    sys.exit()
pages = {None: ("gpt-a", ["low", "max"], "next"), "next": ("gpt-b", ["low", "turbo"], None)}
for line in sys.stdin:
    message = json.loads(line)
    if message["method"] == "initialize":
        print(json.dumps({"id": message["id"], "result": {"userAgent": "claive/9.1.0 (Linux)"}}), flush=True)
        print(json.dumps({"method": "some/notification", "params": {}}), flush=True)
    elif message["method"] == "model/list":
        name, efforts, cursor = pages[message["params"].get("cursor")]
        print(json.dumps({"id": message["id"], "result": {"nextCursor": cursor, "data": [
            {"model": name, "supportedReasoningEfforts": [{"reasoningEffort": e} for e in efforts],
             "serviceTiers": [{"id": "priority", "name": "Fast"}] if name == "gpt-a" else []}]}}), flush=True)
'''
FLAGS = ["--print", "--output-format", "--verbose", "--model", "--effort", "--resume", "--fork-session",
         "--session-id", "--no-session-persistence", "--json-schema", "--input-format",
         "--replay-user-messages", "--agents"]


class CapabilityChecks(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="claive-capabilities-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.claude = self.root / "claude"
        self.claude.write_text(CLAUDE)
        self.claude.chmod(0o755)
        self.codex = self.root / "codex"
        self.codex.write_text(CODEX)
        self.codex.chmod(0o755)
        self.config = self.root / "config.json"
        env = patch.dict(os.environ, CLAIVE_ENGINE_DISCOVERY="1", CLAIVE_DIR=str(self.root / "state"),
                         CLAIVE_CONFIG=str(self.config), CLAUDE_WORKER_BINARY=str(self.claude),
                         CODEX_WORKER_BINARY=str(self.codex))
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(capabilities._memo.clear)
        self.spec()

    def spec(self, models=("claude-new-9",), version="9.0.0", flags=FLAGS, **extra):
        (self.root / "spec.json").write_text(json.dumps(dict(models=models, version=version, flags=flags, **extra)))
        capabilities._memo.clear()

    def upgrade(self):
        self.claude.write_text(self.claude.read_text() + "#\n")
        capabilities._memo.clear()

    def probes(self):
        file = self.root / "probes"
        return len(file.read_text().splitlines()) if file.exists() else 0

    def models(self):
        return sorted(get_engine("claude").supported_models())

    def policy(self, **engines):
        self.config.write_text(json.dumps({"engines": engines}))

    def test_a_new_model_works_without_a_claive_change(self):
        self.policy(claude={"default_model": "claude-new-9", "models": {"claude-new-9": {"efforts": ["high"]}}})
        cli.check_engine_policy("claude", "claude-new-9", "high")
        cli.check_engine_policy(None)
        with self.assertRaisesRegex(ValueError, "not in the models allowlist"):
            cli.check_engine_policy("claude", "claude-opus-5-6")

    def test_answers_are_cached_until_the_binary_changes_or_the_answer_ages(self):
        self.assertEqual(self.models(), ["claude-new-9"])
        self.spec(models=["claude-new-10"])
        self.assertEqual(self.models(), ["claude-new-9"])
        self.assertEqual(self.probes(), 1)
        self.upgrade()
        self.assertEqual(self.models(), ["claude-new-10"])
        self.assertEqual(self.probes(), 2)
        self.spec(models=["claude-new-11"])
        with patch.object(capabilities.time, "time", return_value=time.time() + capabilities.TTL_SECONDS + 1):
            self.assertEqual(self.models(), ["claude-new-11"])

    def test_a_failed_probe_keeps_the_last_good_answer_and_is_not_repeated_at_once(self):
        self.assertEqual(self.models(), ["claude-new-9"])
        self.spec(fail=True)
        self.upgrade()
        self.assertEqual(self.models(), ["claude-new-9"])
        capabilities._memo.clear()
        self.assertEqual(self.models(), ["claude-new-9"])
        self.assertEqual(self.probes(), 2)
        self.assertEqual(capabilities.discover("claude", str(self.claude))["source"], "stale")

    def test_without_any_answer_the_built_in_list_applies(self):
        for extra in ({"fail": True}, {"sleep": 30}):
            with self.subTest(extra=extra), patch.object(capabilities, "PROBE_TIMEOUT", 1):
                self.spec(**extra)
                started = time.monotonic()
                self.assertEqual(self.models(), ["claude-haiku-5-5", "claude-opus-5-6", "claude-sonnet-5-6"])
                self.assertLess(time.monotonic() - started, 10)
                (self.root / "state/engine-capabilities/claude.json").unlink()

    def test_probe_isolates_user_settings_only_when_the_cli_supports_it(self):
        self.models()
        self.spec(flags=[*FLAGS, "--safe-mode"])
        self.upgrade()
        self.models()
        first, second = [json.loads(line) for line in (self.root / "probes").read_text().splitlines()]
        self.assertNotIn("--safe-mode", first)
        self.assertIn("--safe-mode", second)

    def test_codex_catalog_follows_pages_and_efforts(self):
        engine = get_engine("codex")
        catalog = engine.supported_models()
        self.assertEqual((catalog["gpt-a"], catalog["gpt-b"]), (("low", "max"), ("low", "turbo")))
        self.assertIn("chatgpt-web", catalog)
        self.assertEqual(engine.default_effort_for("gpt-a"), "max")  # its xhigh default is not offered
        self.assertEqual(capabilities.discover("codex", str(self.codex))["version"], "9.1.0")

    def test_codex_models_show_efforts_fast_mode_and_the_block_list(self):
        self.policy(codex={"service_tier": "fast", "disabled_models": {"GPT-B": "too slow"},
                           "disabled_model_efforts": {"gpt-a": ["max"]},
                           "extra_models": {"gpt-old": {"efforts": ["low"]}}})
        tiers = config.model_tiers("codex", get_engine("codex"))
        self.assertNotIn("gpt-b", tiers["allowed"] + tiers["extra"])
        self.assertEqual(tiers["disabled"], {"GPT-B": "too slow"})
        self.assertEqual(tiers["models"]["gpt-a"], {"efforts": ["low"], "fast": True})
        self.assertEqual(tiers["not_offered"], ["gpt-old"])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            cli.models_report("codex")
        for text in ("gpt-a: low | fast\n", "gpt-old: low | from config, not offered by the installed CLI",
                     "blocked: GPT-B (too slow)", "service tier: fast"):
            self.assertIn(text, output.getvalue())
        with self.assertRaisesRegex(ValueError, "explicitly disabled by the user"):
            cli.check_engine_policy("codex", "gpt-b")
        self.policy(codex={"models": {"gpt-a": {"efforts": ["low"]}}})
        tiers = config.model_tiers("codex", get_engine("codex"))
        self.assertEqual(tiers["allowed"], ["gpt-a"])
        self.assertIn("gpt-b", tiers["extra"])
        with self.assertRaisesRegex(ValueError, "not in the models allowlist"):
            cli.check_engine_policy("codex", "gpt-b")

    def test_a_retired_model_does_not_stop_other_models_or_engines(self):
        self.policy(claude={"models": {"claude-new-9": {}, "claude-retired": {}}},
                    codex={"models": {"gpt-a": {}}})
        cli.check_engine_policy("claude", "claude-new-9")
        cli.check_engine_policy("codex", "gpt-a")
        for engine, model in (("claude", "claude-retired"), (None, None)):
            with self.subTest(engine=engine), self.assertRaisesRegex(ValueError, "claude-retired not supported"):
                cli.check_engine_policy(engine, model)

    def test_help_parser_reads_declarations_not_prose(self):
        self.assertEqual(capabilities.help_flags(str(self.codex), "exec"), ["--config", "--effort", "--json", "--model", "--service-tier", "--web-search", "-c", "-m"])

    def test_codex_uses_an_option_only_where_the_installed_cli_declares_it(self):
        self.policy(codex={"service_tier": "fast"})
        thread = "00000000-0000-4000-8000-000000000000"
        (self.root / f"rollout-x-{thread}.jsonl").write_text("")
        prompt = self.root / "prompt.md"
        prompt.write_text("hi")

        def command(session=None, model="gpt-a"):
            return get_engine("codex").build_command(TurnRequest(
                binary=str(self.codex), workspace=str(self.root), prompt_file=str(prompt), session_id=session,
                provider="openai", model=model, reasoning_effort="low", max_model_steps=None, read_only=False,
                web=True, output_schema=None, session_logging=True, isolation={}, session_dir=str(self.root)))

        tier, tier_key = ["--service-tier", "fast"], ["-c", 'service_tier="fast"']
        common = [["--effort", "low"], ["--web-search", "live"]]
        for session, expected in ((None, [tier, *common]), (thread, [tier_key, *common])):
            sent = command(session)
            for pair in expected:
                self.assertIn(pair, [sent[index:index + 2] for index in range(len(sent))])
        self.assertNotIn("--service-tier", command(thread))
        with patch.dict(os.environ, CLAIVE_ENGINE_DISCOVERY="0"):
            sent = command(model="gpt-6.1-sol")
        self.assertFalse({"--effort", "--service-tier", "--web-search"} & set(sent))
        self.assertIn('model_reasoning_effort="low"', sent)

    def test_engine_check_passes_and_lists_unused_options(self):
        self.policy(claude={"default_model": "claude-new-9"})
        report = enginecheck.check("claude")
        self.assertEqual((report["ok"], report["problems"]), (True, []))
        self.assertEqual(report["options"], ["--agents"])

    def test_engine_check_names_a_removed_flag_and_a_retired_model(self):
        self.policy(claude={"default_model": "claude-new-9", "models": {"claude-new-9": {}, "claude-retired": {}}})
        self.spec(flags=[flag for flag in FLAGS if flag != "--replay-user-messages"])
        report = enginecheck.check("claude")
        self.assertFalse(report["ok"])
        text = "\n".join(report["problems"])
        self.assertIn("no longer declares --replay-user-messages", text)
        self.assertIn("claude-retired is configured but not offered", text)

    def test_removed_budget_key_is_refused_unless_it_says_off(self):
        for value in (False, {"enabled": False}):
            self.policy(claude={"budget": value})
            config.load()
        for value in (True, {"models": {}}):
            self.policy(claude={"budget": value})
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "budget is removed"):
                config.load()


if __name__ == "__main__":
    unittest.main()
