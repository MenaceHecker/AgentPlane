"""Every role's leftovers are checked before anything reaches the repository."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fleet_fake  # noqa: E402
import fleet_sandbox  # noqa: E402
from fleet_repo import FleetRepo  # noqa: E402

TAMPERING = {
    "commit": lambda ws: (ws.write("hidden.txt", "x"), ws.commit()),
    "residue": lambda ws: ws.write("hidden.txt", "x"),
    "ignored": lambda ws: ws.write("pkg1/.cache", "x"),
    "info/exclude": lambda ws: ws.git_changes.update(info=b"hidden.txt\n"),
    "assume-unchanged": lambda ws: ws.git_changes.update(index_flags=("assume-unchanged",)),
    "skip-worktree": lambda ws: ws.git_changes.update(index_flags=("skip-worktree",)),
    "sparse": lambda ws: ws.git_changes.update(index_flags=("sparse",)),
    "config": lambda ws: ws.git_changes.update(config=b"[core]\n\tfsmonitor = evil\n"),
    "hooks": lambda ws: ws.git_changes.update(hooks=("post-commit",)),
    "extra ref": lambda ws: ws.git_changes.update(refs=ws.spec.git.refs + (("refs/x", "y"),)),
    "moved head": lambda ws: ws.git_changes.update(head="f" * 40),
    "index": lambda ws: ws.git_changes.update(index=()),
}


def after(role, tamper):
    def run(ws):
        result = role(ws)
        tamper(ws)
        return result
    return run


class RoleTests(FleetRepo):
    def refs(self):
        return self.git("for-each-ref", "--format=%(refname) %(objectname)")

    def go(self, *argv, **roles):
        return self.main(*argv, backend=fleet_fake.Backend(**roles))

    def approved_wave(self):
        self.seed_plan()
        self.assertEqual(self.go("approve", "w1", "--yes"), 0)

    def test_planner(self):
        for name, tamper in TAMPERING.items():
            with self.subTest(name):
                self.reset()
                before = self.refs()
                code = self.go("plan", "w1", "--goal", "g",
                               planner=after(fleet_fake.planner, tamper))
                self.assertEqual((code, self.refs()), (1, before))

    def test_reviewer(self):
        self.approved_wave()
        self.assertEqual(self.go("work", "w1"), 0)
        before = self.refs()
        for name, tamper in TAMPERING.items():
            with self.subTest(name):
                code = self.go("review", "w1", reviewer=after(fleet_fake.reviewer, tamper))
                self.assertEqual((code, self.refs()), (1, before))

    def test_synthesizer(self):
        self.approved_wave()
        self.assertEqual(self.go("run", "w1"), 0)
        before = self.refs()
        for name, tamper in TAMPERING.items():
            with self.subTest(name):
                code = self.go("synthesize", "w1", "--check", "true",
                               synthesizer=after(fleet_fake.synthesizer, tamper))
                self.assertEqual((code, self.refs()), (1, before))

    def test_worker_metadata_and_residue(self):
        for name in ("residue", "info/exclude", "assume-unchanged", "config", "hooks",
                     "moved head", "index"):
            with self.subTest(name):
                self.reset()
                self.approved_wave()
                before = self.refs()
                self.go("work", "w1", worker=after(fleet_fake.worker, TAMPERING[name]))
                self.assertEqual(self.refs(), before)

    def test_failed_check_publishes_nothing(self):
        self.approved_wave()
        self.assertEqual(self.go("run", "w1"), 0)
        before = self.refs()
        self.assertEqual(self.go("synthesize", "w1", "--check", "test -f nowhere"), 1)
        self.assertEqual(self.refs(), before)

    def test_synthesizer_receives_the_approved_sources(self):
        self.approved_wave()
        self.assertEqual(self.go("run", "w1"), 0)
        backend = fleet_fake.Backend()
        self.assertEqual(self.main("synthesize", "w1", "--check", "true", backend=backend), 0)
        spec = next(s for s in backend.specs if s.role == "synthesizer")
        inputs = {name: (commit, tree) for name, commit, tree in spec.inputs}
        for task, branch, path in (("P2-T1", "phase-2/t1", "pkg1/fixed"),
                                   ("P2-T2", "phase-2/t2", "pkg2/impl")):
            commit, tree = inputs[task]
            self.assertEqual(commit, self.ref(branch))
            self.assertIn(path, tree)
            start, before = inputs[f"{task}@base"]
            self.assertEqual(start, self.ref("main"))
            self.assertNotIn(path, before)
            self.assertNotIn(path, spec.files)  # inputs are not a writable copy
            self.assertIn(commit, spec.prompt)

    def test_unavailable_isolation_starts_nothing(self):
        class Weak(fleet_fake.Backend):
            def preflight(self, role, limit):
                return {**fleet_sandbox.policy(role), "network": "bridge"}

        self.approved_wave()
        for argv in (("work", "w1"), ("plan", "w2", "--goal", "g"),
                     ("synthesize", "w1", "--check", "true")):
            backend = Weak()
            self.assertEqual(self.main(*argv, backend=backend), 1, argv)
            self.assertEqual(backend.specs, [], argv)


if __name__ == "__main__":
    unittest.main()
