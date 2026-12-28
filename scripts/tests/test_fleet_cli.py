"""The CLI must not be able to start an agent or a trial check."""

import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import agent_fleet  # noqa: E402

EXECUTING = ("plan", "work", "review", "run", "synthesize")


class GateTests(unittest.TestCase):
    def test_no_argument_or_environment_starts_anything(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            subprocess.run(["git", "init", "-q", str(base / "repo")], check=True)
            ran = base / "ran"
            for name in ("claude", "codex", "make", "docker"):
                marker = base / name
                marker.write_text(f"#!/bin/sh\necho {name} >> '{ran}'\n")
                marker.chmod(0o755)
            env = {**os.environ, "PATH": f"{base}{os.pathsep}{os.environ['PATH']}",
                   "REAL_RUNS_ENABLED": "1", "FLEET_REAL_RUNS_ENABLED": "1",
                   "FLEET_CLAUDE": str(base / "claude"), "FLEET_CODEX": str(base / "codex")}
            for command in EXECUTING:
                proc = subprocess.run(
                    [sys.executable, str(SCRIPTS / "agent_fleet.py"), command, "w1",
                     "--goal", "g"],
                    cwd=base / "repo", env=env, capture_output=True, text=True, timeout=60)
                self.assertEqual(proc.returncode, 1, command)
                self.assertIn("real execution is disabled", proc.stderr)
            self.assertFalse(ran.exists())

    def test_the_controller_has_no_host_launcher(self):
        self.assertFalse(agent_fleet.REAL_RUNS_ENABLED)
        source = (SCRIPTS / "agent_fleet.py").read_text()
        # The only process the controller starts is git.
        self.assertEqual(re.findall(r"subprocess\.\w+\(|os\.(?:system|exec\w*|spawn\w*)\(", source),
                         ["subprocess.run("])
        self.assertNotRegex(source, r"Popen|FLEET_CLAUDE|FLEET_CODEX")


if __name__ == "__main__":
    unittest.main()
