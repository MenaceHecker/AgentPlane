"""Shared fixture: a throwaway repository with a seeded two-task wave."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(SCRIPTS), str(SCRIPTS / "lib")]
import agent_fleet  # noqa: E402

IDENTITY = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid"}


class FleetRepo(unittest.TestCase):
    # Sealed for suites that are not about quotas, so that a case aimed at another
    # protection is never satisfied by running out of attempts.
    budget = 20
    expect_exhaustion = False

    def setUp(self):
        saved = {k: os.environ.get(k) for k in IDENTITY}
        os.environ.update(IDENTITY)
        self.addCleanup(lambda: [os.environ.pop(k) if v is None else os.environ.__setitem__(k, v)
                                 for k, v in saved.items()])
        self.reset()

    def reset(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name).resolve() / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.commit_on("main", {"docs/PROGRESS.md": "progress\n", "outside.txt": "keep\n" * 20})

    def git(self, *args, stdin=None):
        return subprocess.run(["git", *args], cwd=self.repo, check=True, input=stdin,
                              capture_output=True, text=True).stdout.strip()

    def ref(self, branch):
        return agent_fleet.ref_value(self.repo, branch)

    def commit_on(self, branch, files):
        parent = self.ref(branch)
        if not parent:
            for name, text in files.items():
                path = self.repo / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text)
            self.git("add", "-A")
            self.git("commit", "-qm", "init")
            return self.ref(branch)
        commit = agent_fleet.write_commit(
            self.repo, parent, {n: ("100644", t.encode()) for n, t in files.items()}, "change\n")
        self.git("update-ref", f"refs/heads/{branch}", commit, parent)
        return commit

    def manifest(self):
        return json.loads(self.git("show", "agents/w1-plan:agents/waves/w1.json"))

    def seed_plan(self):
        tasks = [{"id": f"P2-T{n}", "branch": f"phase-2/t{n}", "owns": [f"pkg{n}/"],
                  "security": n == 1} for n in (1, 2)]
        files = {"agents/waves/w1.json": json.dumps({"wave": "w1", "tasks": tasks})}
        for task in tasks:
            files[f"agents/plans/{task['id']}.md"] = "# Plan\nStatus: DRAFT\n"
        self.git("branch", "agents/w1-plan", "main")
        self.commit_on("agents/w1-plan", files)

    def main(self, *argv, **kwargs):
        """Run the controller in-process; return its exit code."""
        if self.budget and argv[0] in ("plan", "approve") and "--attempt-limit" not in argv:
            argv = (*argv, "--attempt-limit", str(self.budget))
        previous = os.getcwd()
        os.chdir(self.repo)
        self.output, self.errors = io.StringIO(), io.StringIO()
        try:
            with contextlib.redirect_stdout(self.output), contextlib.redirect_stderr(self.errors):
                code = agent_fleet.main([*argv, "--base", "main"], **kwargs)
        finally:
            os.chdir(previous)
        if not self.expect_exhaustion:
            self.assertNotIn("RETRY_EXHAUSTED",
                             self.output.getvalue() + self.errors.getvalue())
        return code
