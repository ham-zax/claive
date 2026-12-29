"""Isolate the suite from the host: imported first by every test module.

Host settings (a claive config.json, CLAIVE_ENGINE, the legacy CLAIVE_PI_ONLY draft, a parent
worker's CLAIVE_WORKER_ID, installed Muse/Pi binaries and ~/.pi/agent) must not change results or
be touched. Tests build their child environments from os.environ, so cleaning it here covers both
in-process and subprocess checks. Set CLAIVE_LIVE_TESTS=1 to also run the checks that drive the
real installed Muse binary.
"""
import atexit
import os
from pathlib import Path
import shutil
import tempfile

LIVE = os.environ.get("CLAIVE_LIVE_TESTS") == "1"
CODEX_MCP_LIVE = os.environ.get("CLAIVE_CODEX_MCP_LIVE") == "1"
AGY_LIVE = os.environ.get("CLAIVE_AGY_LIVE") == "1"
AGY_HOST_BINARY = os.environ.get("AGY_WORKER_BINARY") or shutil.which("agy")
HOST_HOME = Path.home()

for _name in list(os.environ):
    if _name.startswith(("CLAIVE_", "MUSE_", "PI_", "CLAUDE_WORKER_", "CODEX_WORKER_", "AGY_", "FAKE_AGY_")) or _name in {
        "TMUX", "XDG_CONFIG_HOME", "XDG_STATE_HOME",
        # Parent-harness session markers must not decide test session resolution.
        "CLAUDE_SESSION_ID", "CLAUDE_CODE_SESSION_ID", "CLAUDECODE", "CODEX_THREAD_ID",
        "CODEX_CI", "ANTIGRAVITY_CONVERSATION_ID", "OPENCODE_SESSION_ID",
    }:
        del os.environ[_name]

SANDBOX = Path(tempfile.mkdtemp(prefix="claive-tests-"))
os.environ.pop("DOT_HEAVY_ACTIVE", None)
os.environ["XDG_RUNTIME_DIR"] = str(SANDBOX)
atexit.register(shutil.rmtree, SANDBOX, True)
os.environ.update(
    CLAIVE_CONFIG=str(SANDBOX / "no-config.json"),
    CLAIVE_DIR=str(SANDBOX / "state"),
    MUSE_WORKER_BINARY=str(SANDBOX / "no-muse"),
    PI_WORKER_BINARY=str(SANDBOX / "no-pi"),
    CLAUDE_WORKER_BINARY=str(SANDBOX / "no-claude"),
    CODEX_WORKER_BINARY=str(SANDBOX / "no-codex"),
    AGY_WORKER_BINARY=str(SANDBOX / "no-agy"),
    PI_CODING_AGENT_DIR=str(SANDBOX / "pi-agent"),
    # Fixtures ignore SIGTERM to prove SIGKILL escalation; the 3 s production grace only adds waiting.
    CLAIVE_KILL_GRACE="0.3",
    CLAIVE_NO_SYSTEMD_SCOPE="1",
    # Fixture binaries are not real CLIs; test_capabilities.py turns discovery on for its own fakes.
    CLAIVE_ENGINE_DISCOVERY="0",
)
