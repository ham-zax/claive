import hermetic  # noqa: F401
import fcntl
import os
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path
from claivelib.memcap import hold_lock, LockTimeout


class DotSlot(unittest.TestCase):
    def test_common_slot(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, XDG_RUNTIME_DIR=d, CLAIVE_DIR=d):
            os.environ.pop("DOT_HEAVY_ACTIVE", None)
            with (Path(d) / "dot-heavy.lock").open("w") as fd:
                fcntl.flock(fd, fcntl.LOCK_EX)
                with self.assertRaises(LockTimeout), hold_lock("heavy", timeout=.05):
                    self.fail()
                with hold_lock("other", timeout=.1):
                    pass
                fcntl.flock(fd, fcntl.LOCK_UN)
                with hold_lock("heavy", timeout=.2), self.assertRaises(BlockingIOError):
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                os.environ["DOT_HEAVY_ACTIVE"] = "1"
                with self.assertRaises(ValueError), hold_lock("heavy"):
                    self.fail()

    def test_nested_command_cannot_wait_for_own_lock(self):
        from subprocess import run
        cmd = str(Path(__file__).resolve().parents[1] / "bin/claive-memcap")
        base = [cmd, "256M", "--lock", "heavy", "--"]
        result = run(base + base + ["true"], capture_output=True, timeout=5)
        self.assertEqual(result.returncode, 2)
        self.assertIn(b"nested heavy lock", result.stderr)
