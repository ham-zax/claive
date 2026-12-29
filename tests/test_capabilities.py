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
from claivelib import accounts, capabilities, cli, config, enginecheck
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
import json, os, sys
if "generate-json-schema" in sys.argv:
    fields = json.load(open(os.path.join(os.path.dirname(os.path.realpath(__file__)), "schema.json")))
    for name, keys in fields.items():
        with open(os.path.join(sys.argv[-1], name + ".json"), "w") as out:
            json.dump({"properties": {key: {} for key in keys}}, out)
    sys.exit()
if "--help" in sys.argv:
    print("  -c, --config <key=value>\\n          prose --model\\n  -m, --model <MODEL>\\n      --json")
    if "exec" in sys.argv:
        print("      --effort <LEVEL>\\n      --web-search <MODE>")
        if "resume" not in sys.argv:
            print("      --service-tier <TIER>\\n  -s, --sandbox <MODE>\\n  -C, --cd <DIR>\\n"
                  "      --skip-git-repo-check\\n      --ephemeral")
    sys.exit()
pages = {None: ("gpt-a", ["low", "max"], "next"), "next": ("gpt-b", ["low", "turbo"], None)}
for line in sys.stdin:
    message = json.loads(line)
    if message["method"] == "initialize":
        print(json.dumps({"id": message["id"], "result": {"userAgent": "claive/9.1.0 (Linux)"}}), flush=True)
        print(json.dumps({"method": "some/notification", "params": {}}), flush=True)
    elif message["method"] == "account/read":
        print(json.dumps({"id": message["id"], "result": {"account": {"planType": "team"}}}), flush=True)
    elif message["method"] == "account/rateLimits/read":
        account = json.load(open(os.path.join(os.environ["CODEX_HOME"], "limits.json")))
        print(json.dumps(dict(account, id=message["id"])), flush=True)
    elif message["method"] == "model/list":
        name, efforts, cursor = pages[message["params"].get("cursor")]
        print(json.dumps({"id": message["id"], "result": {"nextCursor": cursor, "data": [
            {"model": name, "supportedReasoningEfforts": [{"reasoningEffort": e} for e in efforts],
             "serviceTiers": [{"id": "priority", "name": "Fast"}] if name == "gpt-a" else []}]}}), flush=True)
'''
FLAGS = ["--print", "--output-format", "--verbose", "--model", "--effort", "--resume", "--fork-session",
         "--session-id", "--no-session-persistence", "--json-schema", "--input-format",
         "--replay-user-messages", "--agents"]


THREAD = "00000000-0000-4000-8000-000000000000"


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
        self.assertEqual(capabilities.help_flags(str(self.codex), "exec"), ["--cd", "--config", "--effort", "--ephemeral", "--json", "--model", "--sandbox",
                          "--service-tier", "--skip-git-repo-check", "--web-search", "-C", "-c", "-m", "-s"])

    def codex_command(self, session=None, model="gpt-a", read_only=True):
        home = self.root / "home"
        (home / "sessions").mkdir(parents=True, exist_ok=True)
        (home / f"sessions/rollout-x-{THREAD}.jsonl").write_text("")
        prompt = self.root / "prompt.md"
        prompt.write_text("hi")
        return get_engine("codex").build_command(TurnRequest(
            binary=str(self.codex), workspace=str(self.root), prompt_file=str(prompt), session_id=session,
            provider="openai", model=model, reasoning_effort="low", max_model_steps=None, read_only=read_only,
            web=True, output_schema=None, session_logging=True, isolation={}, session_dir=str(home / "sessions")))

    def test_codex_new_turn_uses_options_instead_of_deprecated_overrides(self):
        self.policy(codex={"service_tier": "fast"})
        (self.root / "home").mkdir()
        user = self.root / "home/config.toml"
        user.write_text('approval_policy = "never"\n')
        self.assertEqual(self.codex_command()[1:-1], [
            "exec", "--json", "--skip-git-repo-check", "-m", "gpt-a", "--service-tier", "fast", "--effort", "low",
            "--sandbox", "read-only", "--web-search", "live", "--cd", str(self.root), "--"])
        with patch.dict(os.environ, CLAIVE_ENGINE_DISCOVERY="0"):
            sent = self.codex_command(model="gpt-6.1-sol")
        self.assertFalse({"--effort", "--service-tier", "--web-search", "--sandbox"} & set(sent))
        self.assertIn('sandbox_mode="read-only"', sent)

    def test_codex_overrides_stay_when_the_user_config_could_change_the_turn(self):
        approval, provider = 'approval_policy="never"', 'model_provider="openai"'
        user, project = self.root / "home/config.toml", self.root / ".codex/config.toml"
        user.parent.mkdir()
        for text, expected in (("", {approval}), ('approval_policy = "on-request"', {approval}),
                               ('approval_policy = "never"\nmodel_provider = "other"', {provider}),
                               ('approval_policy = "never"\nprofile = "p"', {approval, provider}),
                               ("broken = [", {approval, provider})):
            user.write_text(text)
            with self.subTest(text=text):
                self.assertEqual({approval, provider} & set(self.codex_command()), expected)
        user.write_text('approval_policy = "never"')
        project.parent.mkdir()
        project.write_text('approval_policy = "on-request"')
        self.assertLessEqual({approval, provider}, set(self.codex_command()))

    def test_codex_resume_uses_the_app_server_without_overrides(self):
        self.policy(codex={"service_tier": "fast"})
        sent = self.codex_command(THREAD)
        self.assertTrue(sent[1].endswith("codex_appserver.py"))
        self.assertNotIn("-c", sent)
        pairs = [sent[index:index + 2] for index in range(len(sent))]
        for pair in (["--resume", THREAD], ["--sandbox", "read-only"], ["--service-tier", "fast"],
                     ["--effort", "low"], ["--initial-prompt-file", str(self.root / "prompt.md")]):
            self.assertIn(pair, pairs)
        self.policy(codex={"extra_args": ["--strict-config"]})
        self.assertEqual(self.codex_command(THREAD)[1:3], ["exec", "resume"])

    def test_engine_check_names_a_field_the_app_server_dropped(self):
        schema = {name: sorted(keys) for name, keys in enginecheck.APP_SERVER_PARAMS.items()}
        (self.root / "schema.json").write_text(json.dumps(schema))
        self.policy(codex={"default_model": "gpt-a"})
        self.assertEqual(enginecheck.check("codex")["problems"], [])
        schema["TurnStartParams"].remove("effort")
        (self.root / "schema.json").write_text(json.dumps(schema))
        self.assertEqual(enginecheck.check("codex")["problems"], ["codex app-server TurnStartParams no longer has effort"])

    def test_accounts_report_reads_limits_and_corrects_cooldowns(self):
        reset = int(time.time()) + 7200
        window = {"usedPercent": 100, "windowDurationMins": 300, "resetsAt": reset}
        answers = {"full": {"result": {"ordinaryUsageAllowed": False, "rateLimits": {"primary": window}}},
                   "open": {"result": {"ordinaryUsageAllowed": True, "rateLimits": {"primary": dict(window, usedPercent=3)}}},
                   "expired": {"error": {"message": "failed: 401 Unauthorized"}}}
        pool = []
        for name, answer in answers.items():
            home = self.root / name
            home.mkdir()
            (home / "limits.json").write_text(json.dumps(answer))
            pool.append({"id": name, "home": str(home)})
        self.policy(codex={"account_profiles": {"profiles": pool}})
        accounts.record_cooldown("codex", pool[1], "quota", 900)
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(enginecheck.accounts_report(True), 0)
        rows = {row["id"]: row for row in json.loads(output.getvalue())["accounts"]}
        self.assertEqual({name: row["status"] for name, row in rows.items()},
                         {"full": "limit reached", "open": "ready", "expired": "sign-in needed"})
        cooling = accounts.read_cooldowns()
        self.assertEqual(list(cooling), ["codex:full"])
        self.assertAlmostEqual(cooling["codex:full"]["until"], reset, delta=2)
        self.assertEqual(accounts.reported_reset("codex", pool[0], "quota", str(self.codex)), reset)
        self.assertIsNone(accounts.reported_reset("codex", pool[0], "auth", str(self.codex)))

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
