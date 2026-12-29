"""Immutable approval records: tamper evidence, resume and refusal."""

import contextlib
import io
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(SCRIPTS), str(SCRIPTS / "lib"), str(SCRIPTS / "tests")]
import agent_fleet  # noqa: E402
import fleet_state  # noqa: E402
from fleet_repo import FleetRepo  # noqa: E402


class StoreTests(unittest.TestCase):
    def test_round_trip_and_tamper(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = fleet_state.Store(Path(tmp) / "s")
            store.write("a", {"x": 1})
            self.assertEqual(store.read("a"), {"x": 1})
            path = Path(tmp) / "s" / "a.json"
            path.write_text(path.read_text().replace('"x": 1', '"x": 2'))
            with self.assertRaises(fleet_state.StateError):
                store.read("a")

    def test_symlinked_record_and_directory_are_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "real").mkdir()
            (base / "link").symlink_to(base / "real")
            with self.assertRaises((fleet_state.StateError, OSError)):
                fleet_state.Store(base / "link")
            store = fleet_state.Store(base / "s")
            (base / "victim").write_text("{}")
            (base / "s" / "a.json").symlink_to(base / "victim")
            with self.assertRaises(OSError):
                store.read("a")


class ApprovalTests(FleetRepo):
    def test_skipped_tasks_can_be_approved_later(self):
        self.seed_plan()
        answers = iter(["y", "n", "y"])
        with mock.patch("builtins.input", lambda *_: next(answers)):
            self.assertEqual(self.main("approve", "w1"), 0)
            self.assertEqual(self.ref("phase-2/t2"), "")
            self.assertEqual(self.main("approve", "w1"), 0)
        self.assertNotEqual(self.ref("phase-2/t2"), "")

    def test_concurrent_approvals_serialize(self):
        self.seed_plan()
        args = type("Args", (), {"base": "main", "yes": True})
        errors = []

        def approve():
            try:
                agent_fleet.cmd_approve(agent_fleet.Wave(self.repo, "w1"), args)
            except Exception as error:
                errors.append(error)

        with contextlib.redirect_stdout(io.StringIO()):
            threads = [threading.Thread(target=approve) for _ in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(self.git("rev-list", "--count", "main..phase-2/t1"), "1")

    def test_interruption_at_each_durable_step_resumes(self):
        for failing in ("update-ref", "approved"):
            with self.subTest(failing):
                self.reset()
                self.seed_plan()
                real_git, real_write = agent_fleet.git, fleet_state.Store.write

                def git(cwd, *args, **kw):
                    if failing == "update-ref" and args[0] == "update-ref":
                        raise KeyboardInterrupt
                    return real_git(cwd, *args, **kw)

                def write(store, name, record):
                    if failing == "approved" and record.get("status") == "approved":
                        raise KeyboardInterrupt
                    return real_write(store, name, record)

                with mock.patch.object(agent_fleet, "git", git), \
                        mock.patch.object(fleet_state.Store, "write", write), \
                        self.assertRaises(KeyboardInterrupt):
                    self.main("approve", "w1", "--yes")
                self.assertEqual(self.main("approve", "w1", "--yes"), 0)
                self.assertNotEqual(self.ref("phase-2/t1"), "")

    def test_a_plan_branch_moving_during_approval_cannot_swap_the_plan(self):
        self.seed_plan()
        real, original = agent_fleet.git_bytes, self.ref("agents/w1-plan")
        moved = []

        def git_bytes(cwd, *args, **kwargs):
            out = real(cwd, *args, **kwargs)
            if not moved and args[0] == "show" and args[1].endswith(":agents/plans/P2-T1.md"):
                moved.append(True)
                self.commit_on("agents/w1-plan", {"agents/plans/P2-T1.md": "# UNAPPROVED\n"})
            return out

        with mock.patch.object(agent_fleet, "git_bytes", git_bytes):
            self.assertEqual(self.main("approve", "w1", "--yes"), 0)
        self.assertEqual(self.git("show", "phase-2/t1:agents/plans/P2-T1.md"),
                         "# Plan\nStatus: PLANNED")
        self.main("status", "w1")
        self.assertIn("STALE_APPROVAL", self.output.getvalue())
        self.git("update-ref", "refs/heads/agents/w1-plan", original)
        self.main("status", "w1")
        self.assertNotIn("STALE_APPROVAL", self.output.getvalue())

    def test_any_wave_level_change_is_refused(self):
        self.seed_plan()
        self.assertEqual(self.main("approve", "w1", "--yes"), 0)
        manifest = self.manifest()
        manifest["note"] = "added after approval"
        self.commit_on("agents/w1-plan", {"agents/waves/w1.json": json.dumps(manifest)})
        self.main("status", "w1")
        self.assertEqual(self.output.getvalue().count("STALE_APPROVAL"), 2)
        self.assertEqual(self.main("approve", "w1", "--yes"), 1)
        self.assertIn("manifest", self.errors.getvalue())

    def test_unrelated_branch_is_not_adopted(self):
        self.seed_plan()
        self.git("branch", "phase-2/t1", "main")
        self.assertEqual(self.main("approve", "w1", "--yes"), 1)

    def test_changed_ownership_plan_lens_or_base_is_refused(self):
        for change in ("owns", "security", "plan", "base"):
            with self.subTest(change):
                self.reset()
                self.seed_plan()
                self.assertEqual(self.main("approve", "w1", "--yes"), 0)
                before = self.ref("phase-2/t1")
                if change == "base":
                    self.commit_on("main", {"later.txt": "x\n"})
                else:
                    manifest = self.manifest()
                    files = {}
                    if change == "owns":
                        manifest["tasks"][0]["owns"].append("extra.txt")
                    elif change == "security":
                        manifest["tasks"][0]["security"] = False
                    else:
                        files["agents/plans/P2-T1.md"] = "# Another plan\n"
                    files["agents/waves/w1.json"] = json.dumps(manifest)
                    self.commit_on("agents/w1-plan", files)
                self.assertEqual(self.main("approve", "w1", "--yes"), 1)
                self.assertEqual(self.ref("phase-2/t1"), before)


if __name__ == "__main__":
    unittest.main()
