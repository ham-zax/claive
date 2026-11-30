import hermetic  # noqa: F401  (must run before claivelib reads the environment)
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "bin"))
from claivelib import runtime

GOOD_CODEX = (
    'import os\n'
    'ignore_user_config = os.environ.get("CLAIVE_CODEX_USE_USER_CONFIG", "").lower()'
    ' not in {"1", "true", "yes"}\n'
    'shared = ["--json"] + (["--ignore-user-config"] if ignore_user_config else [])'
    ' + ["--ignore-rules"]\n'
)

PACKAGE_FILES = {
    "__init__.py": "",
    "cli.py": "print('cli')\n",
    "engines/__init__.py": "",
}

LAUNCHERS = {
    "claive": "#!/usr/bin/python3\nprint('claive')\n",
    "claive-worker": "#!/usr/bin/env bash\nexit 0\n",
}


class RuntimeChecks(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="runtime-check-")
        self.root = Path(self.temp.name)
        self.source = self.root / "src"
        self.installed_bin = self.root / "bin"
        self.installed = self.installed_bin / "claivelib"
        files = dict(PACKAGE_FILES)
        files["engines/codex.py"] = GOOD_CODEX
        for base, extra in ((self.source / "bin" / "claivelib", files),
                            (self.installed, files)):
            for name, text in extra.items():
                path = base / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
        for base in (self.source / "bin", self.installed_bin):
            for name, text in LAUNCHERS.items():
                path = base / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
        record = runtime.build_provenance(self.source)
        (self.installed / runtime.PROVENANCE_FILENAME).write_text(
            json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    def tearDown(self):
        self.temp.cleanup()

    def drift(self, source=None):
        return runtime.check_drift(self.source if source is None else source, self.installed)

    def test_clean_install_has_no_drift_and_passes_smoke(self):
        # Caches and the generated provenance must not count as drift.
        cache = self.installed / "__pycache__"
        cache.mkdir(exist_ok=True)
        (cache / "cli.cpython-314.pyc").write_bytes(b"\0")
        result = self.drift()
        self.assertEqual(result["status"], "clean")
        self.assertTrue(result["ok"])
        self.assertEqual((result["changed"], result["deleted"], result["extra"]), ([], [], []))
        self.assertTrue(runtime.smoke_check(self.installed)["ok"])
        # Without an explicit source, the provenance path is reused read-only.
        inferred = runtime.check_drift(None, self.installed)
        self.assertEqual(inferred["status"], "clean")

    def test_changed_file_is_reported(self):
        (self.installed / "cli.py").write_text("print('patched')\n", encoding="utf-8")
        result = self.drift()
        self.assertEqual(result["status"], "drifted")
        self.assertFalse(result["ok"])
        self.assertEqual(result["changed"], ["cli.py"])
        self.assertEqual((result["deleted"], result["extra"]), ([], []))

    def test_deleted_file_is_reported(self):
        (self.installed / "cli.py").unlink()
        result = self.drift()
        self.assertEqual(result["status"], "drifted")
        self.assertFalse(result["ok"])
        self.assertEqual(result["deleted"], ["cli.py"])

    def test_extra_file_is_reported(self):
        (self.installed / "extra_tool.py").write_text("print('extra')\n", encoding="utf-8")
        result = self.drift()
        self.assertEqual(result["status"], "drifted")
        self.assertFalse(result["ok"])
        self.assertEqual(result["extra"], ["extra_tool.py"])

    def test_changed_launcher_is_reported(self):
        (self.installed_bin / "claive").write_text("#!/usr/bin/python3\nprint('patched')\n",
                                                   encoding="utf-8")
        result = self.drift()
        self.assertEqual(result["status"], "drifted")
        self.assertFalse(result["ok"])
        self.assertEqual(result["changed"], ["bin/claive"])

    def test_missing_provenance_warns_without_crashing(self):
        (self.installed / runtime.PROVENANCE_FILENAME).unlink()
        self.assertIsNone(runtime.load_provenance(self.installed))
        smoke = runtime.smoke_check(self.installed)
        self.assertFalse(smoke["ok"])
        self.assertTrue(any(runtime.PROVENANCE_FILENAME in failure for failure in smoke["failures"]))
        # Live content still matches, so drift stays clean without provenance.
        self.assertEqual(self.drift()["status"], "clean")
        checks = runtime.doctor_checks(str(self.source), self.installed)
        self.assertEqual([item["name"] for item in checks],
                         ["runtime_provenance", "runtime_drift", "runtime_smoke"])
        self.assertTrue(all(item["required"] is False for item in checks))
        self.assertFalse(checks[0]["ok"])

    def test_smoke_rejects_unconditional_codex(self):
        (self.installed / "engines" / "codex.py").write_text(
            'shared = ["--json", "--ignore-user-config", "--ignore-rules"]\n', encoding="utf-8")
        smoke = runtime.smoke_check(self.installed)
        self.assertFalse(smoke["ok"])
        self.assertTrue(any("CLAIVE_CODEX_USE_USER_CONFIG control" in failure for failure in smoke["failures"]))
        self.assertIn("--ignore-rules", (self.installed / "engines" / "codex.py").read_text())
        self.assertEqual(self.drift()["changed"], ["engines/codex.py"])

    def test_missing_source_is_advisory(self):
        result = runtime.check_drift(self.root / "no-such-checkout", self.installed)
        self.assertEqual(result["status"], "unknown")
        self.assertTrue(result["ok"])

    def test_malformed_provenance_never_crashes(self):
        for payload in ("[]", "true", "42", '"just a string"'):
            with self.subTest(payload=payload):
                (self.installed / runtime.PROVENANCE_FILENAME).write_text(
                    payload + "\n", encoding="utf-8")
                self.assertIsNone(runtime.load_provenance(self.installed))
                smoke = runtime.smoke_check(self.installed)
                self.assertFalse(smoke["ok"])
                drift = runtime.check_drift(self.root / "no-such-checkout", self.installed)
                self.assertEqual(drift["status"], "unknown")
                checks = runtime.doctor_checks(self.root / "no-such-checkout", self.installed)
                self.assertEqual([item["name"] for item in checks],
                                 ["runtime_provenance", "runtime_drift", "runtime_smoke"])
                self.assertFalse(checks[0]["ok"])
        # A dict with wrong value types still loads, but smoke flags the
        # malformed fingerprint maps instead of crashing on them.
        (self.installed / runtime.PROVENANCE_FILENAME).write_text(
            '{"source_dir": 7, "files": [], "launchers": "x"}\n', encoding="utf-8")
        smoke = runtime.smoke_check(self.installed)
        self.assertFalse(smoke["ok"])
        self.assertTrue(any("malformed" in failure for failure in smoke["failures"]))
        drift = runtime.check_drift(self.root / "no-such-checkout", self.installed)
        self.assertEqual(drift["status"], "unknown")

    def test_tampered_install_fails_smoke_without_source(self):
        # Provenance fingerprints catch a hand-edited install even when the
        # source checkout is unavailable, where drift can only report unknown.
        (self.installed / "cli.py").write_text("print('patched')\n", encoding="utf-8")
        drift = runtime.check_drift(self.root / "no-such-checkout", self.installed)
        self.assertEqual(drift["status"], "unknown")
        smoke = runtime.smoke_check(self.installed)
        self.assertFalse(smoke["ok"])
        self.assertTrue(any("cli.py" in failure and runtime.PROVENANCE_FILENAME in failure
                            for failure in smoke["failures"]))
        checks = runtime.doctor_checks(self.root / "no-such-checkout", self.installed)
        smoke_check = next(item for item in checks if item["name"] == "runtime_smoke")
        self.assertFalse(smoke_check["ok"])

    def test_extra_file_fails_smoke_without_source(self):
        (self.installed / "extra_tool.py").write_text("print('extra')\n", encoding="utf-8")
        smoke = runtime.smoke_check(self.installed)
        self.assertFalse(smoke["ok"])
        self.assertTrue(any("extra_tool.py" in failure for failure in smoke["failures"]))

    def scratch_env(self, tag):
        scratch = self.root / tag
        homes = {}
        for key, env_var in (("bin", "CLAIVE_BIN_DIR"), ("codex", "CODEX_HOME"),
                             ("claude", "CLAUDE_HOME"), ("state", "XDG_STATE_HOME"),
                             ("pi-agent", "PI_CODING_AGENT_DIR")):
            homes[env_var] = str(scratch / key)
        return scratch, dict(os.environ, **homes)

    @unittest.skipUnless(sys.platform.startswith("linux"), "dashboard auto-install is Linux-only")
    def test_installer_linux_includes_prebuilt_dashboard_by_default(self):
        scratch, env = self.scratch_env("installer-dashboard")
        scratch.mkdir()
        binary = scratch / "prebuilt-claive-tui"
        binary.write_text("#!/bin/sh\ntest \"$1\" = --version\n", encoding="utf-8")
        binary.chmod(0o755)
        env["CLAIVE_TUI_SOURCE"] = str(binary)
        install = str(REPO / "install.sh")
        installed = scratch / "bin" / "claive-tui"

        result = subprocess.run([install, "--dry-run"], env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(installed.exists())
        result = subprocess.run([install], env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(installed.read_bytes(), binary.read_bytes())
        self.assertTrue(os.access(installed, os.X_OK))

    @unittest.skipUnless(
        sys.platform.startswith("linux") and platform.machine() in {"aarch64", "x86_64"},
        "release assets are available on ARM64 and x86-64 Linux",
    )
    def test_installer_downloads_tagged_dashboard_and_checks_digest(self):
        scratch, env = self.scratch_env("installer-release")
        source = scratch / "source"
        source.mkdir(parents=True)
        shutil.copy2(REPO / "install.sh", source)
        shutil.copytree(REPO / "bin", source / "bin")
        subprocess.run(["git", "init", "-q", str(source)], check=True)
        subprocess.run(
            ["git", "-C", str(source), "-c", "user.name=Test", "-c", "user.email=test@example.com",
             "commit", "--allow-empty", "-qm", "Test release"], check=True,
        )
        subprocess.run(["git", "-C", str(source), "tag", "v0.1.0"], check=True)
        tools = scratch / "tools"
        tools.mkdir()
        asset = scratch / f"claive-tui-linux-{platform.machine()}"
        asset.write_text("#!/bin/sh\ntest \"$1\" = --version\n", encoding="utf-8")
        checksum = scratch / f"{asset.name}.sha256"
        checksum.write_bytes(subprocess.check_output(["sha256sum", asset.name], cwd=scratch))
        curl = tools / "curl"
        curl.write_text(
            '#!/bin/bash\n'
            'out=${@: -2:1}\n'
            'url=${@: -1}\n'
            '[[ "$url" == https://github.com/ham-zax/claive/releases/download/v0.1.0/* ]] || exit 1\n'
            'cp "$RELEASE_FIXTURE/${url##*/}" "$out"\n',
            encoding="utf-8",
        )
        curl.chmod(0o755)
        env.update(RELEASE_FIXTURE=str(scratch), PATH=f"{tools}:{env['PATH']}")
        cmd = [str(source / "install.sh"), "--runtime-only", "--with-tui"]
        installed = scratch / "bin" / "claive-tui"

        dry = subprocess.run([*cmd, "--dry-run"], env=env, capture_output=True, text=True)
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("Would fetch the verified claive-tui v0.1.0", dry.stdout)
        self.assertFalse(installed.exists())
        result = subprocess.run(cmd, env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(installed.read_bytes(), asset.read_bytes())

        asset.write_text("different contents\n", encoding="utf-8")
        result = subprocess.run(cmd, env=env, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Checksum verification failed", result.stderr)
        self.assertTrue(installed.read_bytes().startswith(b"#!/bin/sh"))

        checksum.unlink()
        cargo = tools / "cargo"
        cargo.write_text(
            "#!/bin/sh\n"
            "mkdir -p tui/target/release\n"
            "printf '#!/bin/sh\\nexit 0\\n' > tui/target/release/claive-tui\n"
            "chmod +x tui/target/release/claive-tui\n",
            encoding="utf-8",
        )
        cargo.chmod(0o755)
        result = subprocess.run(cmd, env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(installed.read_bytes(), b"#!/bin/sh\nexit 0\n")

    def test_installer_runtime_only_skips_divergent_managed_skill(self):
        # Skillshare owns skill destinations: a divergent managed skill link
        # must fail the default install yet never block a runtime-only repair.
        scratch, env = self.scratch_env("installer-skills")
        bin_dir = scratch / "bin"
        managed_source = scratch / "managed-src"
        managed_source.mkdir(parents=True)
        (managed_source / "SKILL.md").write_text("divergent managed skill\n", encoding="utf-8")
        link_parent = scratch / "codex" / "skills"
        link_parent.mkdir(parents=True)
        (link_parent / "claive-routing-codex").symlink_to(
            managed_source, target_is_directory=True)
        install = str(REPO / "install.sh")
        default = subprocess.run([install], env=env, capture_output=True, text=True)
        self.assertNotEqual(default.returncode, 0)
        self.assertIn("Managed skill link differs", default.stderr)
        self.assertFalse((bin_dir / "claive").exists())
        self.assertEqual((managed_source / "SKILL.md").read_text(encoding="utf-8"),
                         "divergent managed skill\n")
        repaired = subprocess.run([install, "--runtime-only"], env=env,
                                  capture_output=True, text=True)
        self.assertEqual(repaired.returncode, 0, repaired.stderr)
        installed = bin_dir / "claivelib"
        self.assertTrue((bin_dir / "claive").is_file())
        self.assertTrue((installed / "runtime.py").is_file())
        record = json.loads((installed / runtime.PROVENANCE_FILENAME).read_text(
            encoding="utf-8"))
        self.assertIsInstance(record, dict)
        self.assertIn("files", record)
        # Skill destinations are left untouched by the runtime-only repair.
        self.assertTrue((link_parent / "claive-routing-codex").is_symlink())
        self.assertEqual((managed_source / "SKILL.md").read_text(encoding="utf-8"),
                         "divergent managed skill\n")
        self.assertTrue(runtime.smoke_check(installed)["ok"])
        self.assertEqual(runtime.check_drift(REPO, installed)["status"], "clean")

    def test_installer_preserves_unrelated_matching_launcher_link(self):
        scratch, env = self.scratch_env("installer-unrelated-link")
        bin_dir = scratch / "bin"
        bin_dir.mkdir(parents=True)
        unrelated = scratch / "user-owned-launcher"
        unrelated.write_bytes((REPO / "bin" / "claive").read_bytes())
        (bin_dir / "claive").symlink_to(unrelated)
        result = subprocess.run([str(REPO / "install.sh"), "--runtime-only"], env=env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((bin_dir / "claive").is_symlink())
        self.assertEqual((bin_dir / "claive").resolve(), unrelated)

    def test_installer_migrates_own_launcher_link_without_touching_source(self):
        scratch, env = self.scratch_env("installer-project-link")
        bin_dir = scratch / "bin"
        bin_dir.mkdir(parents=True)
        launcher = REPO / "bin" / "claive"
        before = launcher.read_bytes()
        (bin_dir / "claive").symlink_to(launcher)
        dry = subprocess.run([str(REPO / "install.sh"), "--runtime-only", "--dry-run"], env=env, capture_output=True, text=True)
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertTrue((bin_dir / "claive").is_symlink())
        done = subprocess.run([str(REPO / "install.sh"), "--runtime-only"], env=env, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertFalse((bin_dir / "claive").is_symlink())
        self.assertEqual(launcher.read_bytes(), before)
        backups = list((scratch / "state" / "claive-install" / "backups").glob("*/claive"))
        self.assertEqual(len(backups), 1)
        self.assertTrue(backups[0].is_symlink())
        run = subprocess.run([str(bin_dir / "claive"), "runtime", "--source-dir", str(REPO), "--json"], env=env, capture_output=True, text=True)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertEqual(json.loads(run.stdout)["drift"]["status"], "clean")

    def test_installer_scratch_clean_reinstall_dryrun_smoke_drift(self):
        scratch, env = self.scratch_env("installer-clean")
        bin_dir = scratch / "bin"
        install = str(REPO / "install.sh")
        dry = subprocess.run([install, "--runtime-only", "--dry-run"], env=env,
                             capture_output=True, text=True)
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertFalse((bin_dir / "claive").exists())
        self.assertFalse((bin_dir / "claivelib" / runtime.PROVENANCE_FILENAME).exists())
        done = subprocess.run([install, "--runtime-only"], env=env,
                              capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        installed = bin_dir / "claivelib"
        self.assertTrue(runtime.smoke_check(installed)["ok"])
        drift = runtime.check_drift(REPO, installed)
        self.assertEqual(drift["status"], "clean")
        self.assertTrue(drift["ok"])
        # A tampered install fails smoke, then a reinstall backs it up and is clean.
        (installed / "cli.py").write_text("print('patched')\n", encoding="utf-8")
        self.assertFalse(runtime.smoke_check(installed)["ok"])
        repaired = subprocess.run([install, "--runtime-only"], env=env,
                                  capture_output=True, text=True)
        self.assertEqual(repaired.returncode, 0, repaired.stderr)
        backups = list((scratch / "state" / "claive-install" / "backups").glob("*/claivelib"))
        self.assertEqual(len(backups), 1)
        self.assertTrue(runtime.smoke_check(installed)["ok"])
        self.assertEqual(runtime.check_drift(REPO, installed)["status"], "clean")


if __name__ == "__main__":
    unittest.main()
