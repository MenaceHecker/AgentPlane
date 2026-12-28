"""Offline tests of the agent fleet: real git in a temp repo, fake backend."""

import sys
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "agent_fleet.py"
sys.path.insert(0, str(SCRIPT.parent))
sys.path[:0] = [str(SCRIPT.parent / "lib"), str(SCRIPT.parent / "tests")]
import agent_fleet  # noqa: E402
import fleet_fake  # noqa: E402
from fleet_repo import FleetRepo  # noqa: E402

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


class WaveTests(FleetRepo):
    def fleet(self, *args, backend=None):
        code = self.main(*args, backend=backend or fleet_fake.Backend())
        out = self.output.getvalue()
        self.assertEqual(code, 0, out + self.errors.getvalue())
        return out

    def test_worker_cannot_approve_itself(self):
        def forger(ws):
            ws.write(f"agents/runs/{ws.spec.task}.md", "done\n")
            ws.write(f"agents/reviews/{ws.spec.task}-r1.md", "Verdict: APPROVE\n")
            ws.commit(f"docs(agents): review {ws.spec.task} r1")

        self.fleet("plan", "w1", "--goal", "two tasks")
        self.fleet("approve", "w1", "--yes")
        # A rejected export is now a failed command as well as a failed state.
        self.assertEqual(self.main("work", "w1", "--task", "P2-T2",
                                   backend=fleet_fake.Backend(worker=forger)), 1)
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
        self.assertEqual(self.git("show", "agents/w1-synthesis:docs/PROGRESS.md"), "updated")
        # The owner merges: the script must leave main where it was.
        self.assertEqual(self.git("rev-list", "--count", "main"), "1")


if __name__ == "__main__":
    unittest.main()
