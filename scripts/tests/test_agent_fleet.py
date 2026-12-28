"""Offline tests of the agent fleet: real git in a temp repo, stub agents."""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "agent_fleet.py"
sys.path.insert(0, str(SCRIPT.parent))
import agent_fleet  # noqa: E402

CODEX_STUB = r'''#!/usr/bin/env python3
import json, pathlib, re, sys
prompt = sys.stdin.read()
def write(path, text):
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
if "ORCHESTRATOR" in prompt:
    tasks = [{"id": "P2-T%d" % n, "branch": "phase-2/t%d" % n, "owns": ["pkg%d/" % n],
              "security": n == 1} for n in (1, 2)]
    write("agents/waves/w1.json", json.dumps({"wave": "w1", "tasks": tasks}))
    for task in tasks:
        write("agents/plans/%s.md" % task["id"], "# Plan\nStatus: DRAFT\n")
elif "REVIEWER" in prompt:
    tid = re.search(r"task (P\d-T\d)", prompt).group(1)
    fixed = pathlib.Path("pkg%s/fixed" % tid[-1]).exists()
    verdict = "APPROVE" if fixed or tid == "P2-T2" else "CHANGES_REQUESTED"
    write(sys.argv[sys.argv.index("-o") + 1], json.dumps({
        "schema": 1, "task": tid, "lens": re.search(r'"lens": "(\w+)"', prompt).group(1),
        "reviewed_commit": re.search(r'"reviewed_commit": "(\w+)"', prompt).group(1),
        "verdict": verdict, "body": "# Review"}))
else:
    write("agents/reviews/w1-synthesis.md", prompt)
    write("docs/PROGRESS.md", "updated\n")
'''

CLAUDE_STUB = r'''#!/usr/bin/env python3
import pathlib, re, subprocess, sys
prompt = sys.stdin.read()
tid = re.search(r"P\d-T\d", prompt).group(0)
name = "fixed" if "requested changes" in prompt.replace("\n", " ") else "impl"
paths = ["pkg%s/%s" % (tid[-1], name), "agents/runs/%s.md" % tid]
for path in map(pathlib.Path, paths):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as out:
        out.write(name + "\n")
subprocess.run(["git", "add", *paths], check=True)
subprocess.run(["git", "commit", "-qm", "feat: " + name], check=True)
'''


# The CLI cannot start agents. This in-process harness injects the stub runner.
DRIVER = """
import subprocess, sys
sys.path.insert(0, sys.argv[1])
import agent_fleet

def runner(command, cwd, log, timeout, stdin):
    with open(log, "a") as out:
        return subprocess.run(command, cwd=cwd, input=stdin, stdout=out,
                              stderr=subprocess.STDOUT, text=True, timeout=timeout).returncode

sys.exit(agent_fleet.main(sys.argv[2:], runner=runner))
"""


class ManifestTests(unittest.TestCase):
    def manifest(self, *owns, **extra):
        tasks = [{"id": f"P2-T{i}", "branch": f"phase-2/t{i}", "owns": o, **extra}
                 for i, o in enumerate(owns, 1)]
        return {"wave": "w1", "tasks": tasks}

    def test_overlapping_ownership_is_refused(self):
        for owns in ((["a/"], ["a/b.go"]), (["go.mod"], ["go.mod"])):
            with self.assertRaises(agent_fleet.FleetError):
                agent_fleet.validate(self.manifest(*owns), "w1")

    def test_dependencies_and_protected_paths_are_refused(self):
        for bad in (self.manifest(["a/"], depends_on=["P2-T3"]),
                    self.manifest(["docs/PROGRESS.md"]),
                    self.manifest(["agents/plans/"]),
                    self.manifest([])):
            with self.assertRaises(agent_fleet.FleetError):
                agent_fleet.validate(bad, "w1")

    def test_outside_owns(self):
        changed = ["a/x.go", "agents/runs/P2-T1.md", "agents/runs/P2-T10.md", "ab/y.go"]
        outside = [p for p in changed
                   if not agent_fleet.fleet_paths.allowed(p, ["a/"], "P2-T1")]
        self.assertEqual(outside, ["agents/runs/P2-T10.md", "ab/y.go"])


class WaveTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.repo = base / "repo"
        self.repo.mkdir()
        self.env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull,
                    "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                    "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
        for name, body, var in (("codex", CODEX_STUB, "FLEET_CODEX"),
                                ("claude", CLAUDE_STUB, "FLEET_CLAUDE")):
            stub = base / name
            stub.write_text(body)
            stub.chmod(0o755)
            self.env[var] = str(stub)
        self.git("init", "-q", "-b", "main")
        (self.repo / "docs").mkdir()
        (self.repo / "docs/PROGRESS.md").write_text("progress\n")
        self.git("add", "docs/PROGRESS.md")
        self.git("commit", "-qm", "init")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, env=self.env, check=True,
                              capture_output=True, text=True).stdout

    def fleet(self, *args):
        proc = subprocess.run(
            [sys.executable, "-c", DRIVER, str(SCRIPT.parent), *args, "--base", "main"],
            cwd=self.repo, env=self.env, capture_output=True, text=True, timeout=120)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        return proc.stdout

    def test_worker_cannot_approve_itself(self):
        self.fleet("plan", "w1", "--goal", "two tasks")
        self.fleet("approve", "w1", "--yes")
        self.fleet("status", "w1")  # creates the task worktree
        tree = self.repo.parent / "repo-fleet/w1/P2-T2"
        for name, text in (("runs/P2-T2.md", "done\n"),
                           ("reviews/P2-T2-r1.md", "Verdict: APPROVE\n")):
            path = tree / "agents" / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        subprocess.run(["git", "add", "agents"], cwd=tree, env=self.env, check=True)
        subprocess.run(["git", "commit", "-qm", "docs(agents): review P2-T2 r1"],
                       cwd=tree, env=self.env, check=True)
        self.assertIn("P2-T2      OUT_OF_SCOPE", self.fleet("status", "w1"))

    def test_full_wave(self):
        self.fleet("plan", "w1", "--goal", "two tasks")
        self.fleet("approve", "w1", "--yes")
        out = self.fleet("run", "w1")
        self.assertIn("P2-T1: CHANGES_REQUESTED (r1)", out)
        self.assertIn("P2-T1: APPROVE (r2)", out)
        self.assertIn("P2-T2: APPROVE (r1)", out)
        review = self.git("show", "phase-2/t1:agents/reviews/P2-T1-r1.md")
        self.assertIn("## Lens: security", review)
        out = self.fleet("synthesize", "w1", "--check", "test -f pkg1/fixed")
        self.assertIn("P2-T1: merged cleanly", out)
        self.assertIn("P2-T2: merged cleanly", out)
        self.assertIn("exit 0", out)
        self.assertEqual(self.git("show", "agents/w1-synthesis:docs/PROGRESS.md"), "updated\n")
        # The owner merges: the script must leave main where it was.
        self.assertEqual(self.git("rev-list", "--count", "main").strip(), "1")


if __name__ == "__main__":
    unittest.main()
