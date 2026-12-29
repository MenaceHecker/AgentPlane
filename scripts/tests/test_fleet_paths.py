"""Ownership, mode and path-syntax validation on in-memory trees."""

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import fleet_paths as paths  # noqa: E402

FILE = ("100644", b"x")


def lane(path):
    return paths.allowed(path, ["pkg/"], "P2-T1")


class PathTests(unittest.TestCase):
    def refused(self, old, new):
        with self.assertRaises(paths.PathError):
            paths.check_change(old, new, lane)

    def test_owned_changes_and_run_report_pass(self):
        paths.check_change({}, {"pkg/a.go": FILE, "agents/runs/P2-T1.md": FILE}, lane)

    def test_rename_from_outside_is_a_refused_deletion(self):
        self.refused({"outside.txt": FILE}, {"pkg/moved.txt": FILE})

    def test_deletion_and_mode_change_outside_the_lane(self):
        self.refused({"other": FILE}, {})
        self.refused({"other": FILE}, {"other": ("100755", b"x")})

    def test_symlinks_submodules_and_symlink_ancestors(self):
        for mode in ("120000", "160000"):
            self.refused({}, {"pkg/l": (mode, b"../../victim")})
        self.refused({"pkg/d": ("120000", b"/tmp")}, {"pkg/d": ("120000", b"/tmp"),
                                                      "pkg/d/x": FILE})

    def test_ambiguous_names_and_collisions(self):
        for name in ("pkg/../x", "pkg/./x", "/pkg/x", "pkg//x", "pkg/.git/config",
                     "pkg/.GIT/x", "pkg/a.", "pkg/a\nb", "pkg/e\u0301", "pkg\\x"):
            with self.subTest(name):
                self.refused({}, {name: FILE})
        self.refused({}, {"pkg/A": FILE, "pkg/a": FILE})
        self.refused({}, {"pkg/D/x": FILE, "pkg/d/y": FILE})
        self.refused({}, {"pkg/a": FILE, "pkg/a/b": FILE})

    def test_export_bounds(self):
        with mock.patch.object(paths, "MAX_FILES", 1):
            self.refused({}, {"pkg/a": FILE, "pkg/b": FILE})
        with mock.patch.object(paths, "MAX_FILE_BYTES", 1):
            self.refused({}, {"pkg/a": ("100644", b"xx")})
        with mock.patch.object(paths, "MAX_TOTAL_BYTES", 1):
            self.refused({}, {"pkg/a": FILE, "pkg/b": FILE})

    def test_protected_paths_cannot_be_owned_through_ancestors_or_aliases(self):
        for owned in ("docs/", "docs/progress.md", "Agents/", "agents/plans/", "CLAUDE.md",
                      ".claude/", "pkg/../agents/", "./pkg/", ""):
            with self.subTest(owned), self.assertRaises(paths.PathError):
                paths.check_ownership(owned)
        paths.check_ownership("docs/gateway/")
        self.assertFalse(paths.allowed("docs/PROGRESS.md", ["docs/"], "P2-T1"))
        self.assertFalse(paths.allowed("agents/runs/P2-T10.md", [], "P2-T1"))


if __name__ == "__main__":
    unittest.main()
