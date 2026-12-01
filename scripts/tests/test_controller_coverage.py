"""Tests for scripts/controller-coverage.py (P1-T5): the per-controller statement coverage gate.

Only synthetic profiles and temporary directories are used: no Go tool, no cluster, no envtest.
The requirement: Tenant and Agent controller source are measured separately, from explicit file lists,
weighted by statements; a missing file, a malformed profile, an unassigned source file or either group
below 70 percent fails; and nothing outside the listed files can move a group's figure.
"""
import importlib.util
import io
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

_HERE = os.path.dirname(os.path.abspath(__file__))
_SPEC = importlib.util.spec_from_file_location("controller_coverage", os.path.join(_HERE, "..", "controller-coverage.py"))
cc = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(cc)

P = cc.PKG


def line(name, start, stmts, count, pkg=P):
    return "%s/%s:%d.1,%d.2 %d %d" % (pkg, name, start, start + 1, stmts, count)


def profile(*lines, mode="set"):
    return "mode: %s\n" % mode + "\n".join(lines) + "\n"


def all_files(per_file_lines):
    """Profile text where every listed controller file has the given (stmts, count) for one block."""
    out = []
    for group in cc.GROUPS.values():
        for i, name in enumerate(group):
            out.append(line(name, 10 + i, *per_file_lines))
    return profile(*out)


class ParseTests(unittest.TestCase):
    def test_accepts_all_three_modes_and_blank_lines(self):
        for mode in ("set", "count", "atomic"):
            blocks = cc.parse_profile(profile(line("tenant_status.go", 5, 3, 0), "", mode=mode))
            self.assertEqual(blocks, [(P + "/tenant_status.go", "5.1,6.2", 3, 0)])

    def test_rejects_malformed_input(self):
        bad = {
            "empty": "",
            "no mode line": line("tenant_status.go", 5, 3, 1) + "\n",
            "unknown mode": "mode: bogus\n" + line("tenant_status.go", 5, 3, 1) + "\n",
            "mode only": "mode: set\n",
            "garbage line": profile("not a coverage line"),
            "negative count": profile(P + "/tenant_status.go:1.1,2.2 3 -1"),
            "missing field": profile(P + "/tenant_status.go:1.1,2.2 3"),
            "non numeric": profile(P + "/tenant_status.go:1.1,2.2 x 1"),
            "extra field": profile(P + "/tenant_status.go:1.1,2.2 3 1 9"),
        }
        for name, text in bad.items():
            with self.assertRaises(cc.CoverageError, msg=name):
                cc.parse_profile(text, name)


class ComputeTests(unittest.TestCase):
    def merged(self, *texts):
        return cc.merge([cc.parse_profile(t) for t in texts])

    def test_each_group_is_measured_separately_from_its_own_files(self):
        t = profile(
            line("tenant_controller.go", 1, 10, 1), line("tenant_resources.go", 1, 10, 1), line("tenant_status.go", 1, 10, 0),
            line("agent_controller.go", 1, 10, 0), line("agent_resources.go", 1, 10, 0), line("agent_status.go", 1, 10, 1),
        )
        r = cc.compute(self.merged(t))
        self.assertEqual((r["tenant"]["covered"], r["tenant"]["total"]), (20, 30))
        self.assertEqual((r["agent"]["covered"], r["agent"]["total"]), (10, 30))
        self.assertAlmostEqual(r["tenant"]["percent"], 66.666, places=2)
        self.assertAlmostEqual(r["agent"]["percent"], 33.333, places=2)

    def test_the_figure_is_weighted_by_statements_not_by_blocks(self):
        # One covered block of 1 statement and one uncovered block of 99: 1 percent, not 50 percent.
        t = all_files((1, 1))
        t += line("tenant_controller.go", 100, 99, 0) + "\n"
        r = cc.compute(self.merged(t))
        self.assertEqual((r["tenant"]["covered"], r["tenant"]["total"]), (3, 102))
        self.assertLess(r["tenant"]["percent"], 5)

    def test_files_outside_the_groups_and_other_packages_never_change_a_figure(self):
        base = all_files((10, 1))
        noise = profile(
            line("zz_generated.go", 1, 1000, 1),
            line("tenant_controller.go", 1, 1000, 0, pkg=MODULE_OTHER),  # same base name, another package
            line("agent_controller.go", 1, 1000, 0, pkg=P + "/sub"),
            line("tenant_controller_test.go", 1, 1000, 0),
        ).split("\n", 1)[1]
        r1 = cc.compute(self.merged(base))
        r2 = cc.compute(self.merged(base + noise))
        self.assertEqual(r1, r2)

    def test_a_block_counts_as_covered_if_any_profile_covers_it(self):
        a = all_files((10, 0))
        b = profile(*[line(n, 10 + i, 10, 1) for g in cc.GROUPS.values() for i, n in enumerate(g)])
        r = cc.compute(self.merged(a, b))
        self.assertEqual(r["tenant"]["percent"], 100.0)
        r = cc.compute(self.merged(a))
        self.assertEqual(r["tenant"]["percent"], 0.0)

    def test_a_listed_file_with_no_statements_is_an_error(self):
        t = profile(*[line(n, 1, 5, 1) for n in cc.GROUPS["tenant"][:2]], *[line(n, 1, 5, 1) for n in cc.GROUPS["agent"]])
        with self.assertRaises(cc.CoverageError) as e:
            cc.compute(self.merged(t))
        self.assertIn("tenant_status.go", str(e.exception))

    def test_conflicting_statement_counts_for_one_block_are_an_error(self):
        a = profile(line("tenant_status.go", 1, 5, 1))
        b = profile(line("tenant_status.go", 1, 6, 1))
        with self.assertRaises(cc.CoverageError):
            self.merged(a, b)


MODULE_OTHER = "github.com/MenaceHecker/AgentPlane/internal/other"


class ReportAndGateTests(unittest.TestCase):
    def evaluate(self, texts, files=None):
        with tempfile.TemporaryDirectory() as d:
            paths = []
            for i, t in enumerate(texts):
                p = os.path.join(d, "p%d.out" % i)
                with open(p, "w", encoding="utf-8") as f:
                    f.write(t)
                paths.append(p)
            src = os.path.join(d, "src")
            os.mkdir(src)
            for name in files if files is not None else sum(cc.GROUPS.values(), []):
                open(os.path.join(src, name), "w").close()
            open(os.path.join(src, "tenant_controller_test.go"), "w").close()  # tests are not sources
            return cc.evaluate(paths, source_dir=src)

    def test_exactly_seventy_percent_passes_and_just_below_fails(self):
        def with_ratio(covered):  # tenant total 100 statements over its three files
            t = profile(
                line("tenant_controller.go", 1, 50, 1 if covered >= 50 else 0), line("tenant_resources.go", 1, covered - 50 if covered > 50 else 1, 1),
                line("tenant_status.go", 1, 100 - 50 - (covered - 50 if covered > 50 else 1), 0),
                *[line(n, 1, 10, 1) for n in cc.GROUPS["agent"]],
            )
            return t
        # tenant: 50 + 20 covered of 100 = 70.0
        text, ok = self.evaluate([with_ratio(70)])
        self.assertTrue(ok, text)
        self.assertIn("tenant: 70/100 statements covered = 70.0%", text)
        # tenant: 50 + 19 covered of 100 = 69.0
        text, ok = self.evaluate([with_ratio(69)])
        self.assertFalse(ok, text)
        self.assertIn("tenant: 69/100", text)
        self.assertIn("BELOW THRESHOLD", text)

    def test_either_group_failing_fails_independently(self):
        high, low = (10, 1), (10, 0)
        def make(tenant, agent):
            return profile(*[line(n, 1, *tenant) for n in cc.GROUPS["tenant"]], *[line(n, 1, *agent) for n in cc.GROUPS["agent"]])
        for tenant, agent, want in ((high, low, False), (low, high, False), (high, high, True), (low, low, False)):
            text, ok = self.evaluate([make(tenant, agent)])
            self.assertEqual(ok, want, text)
        text, ok = self.evaluate([make(high, low)])
        self.assertIn("tenant: 30/30 statements covered = 100.0% (threshold 70.0%) OK", text)
        self.assertIn("agent: 0/30 statements covered = 0.0% (threshold 70.0%) BELOW THRESHOLD", text)

    def test_a_missing_listed_file_or_malformed_profile_is_an_error_not_a_pass(self):
        with self.assertRaises(cc.CoverageError):
            self.evaluate([profile(*[line(n, 1, 5, 1) for n in cc.GROUPS["tenant"]])])  # no agent files measured
        with self.assertRaises(cc.CoverageError):
            self.evaluate(["mode: set\ngarbage\n"])
        with self.assertRaises(cc.CoverageError):
            cc.evaluate([])
        with self.assertRaises(cc.CoverageError):
            cc.evaluate(["/nonexistent/profile.out"])

    def test_a_source_file_in_no_group_or_a_listed_file_that_does_not_exist_is_an_error(self):
        good = all_files((10, 1))
        with self.assertRaises(cc.CoverageError) as e:
            self.evaluate([good], files=sum(cc.GROUPS.values(), []) + ["brand_new_controller.go"])
        self.assertIn("brand_new_controller.go", str(e.exception))
        with self.assertRaises(cc.CoverageError) as e:
            self.evaluate([good], files=sum(cc.GROUPS.values(), [])[:-1])
        self.assertIn("agent_status.go", str(e.exception))

    def test_a_file_listed_in_two_groups_is_an_error(self):
        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d, "x.go"), "w").close()
            with self.assertRaises(cc.CoverageError):
                cc.check_assignment(d, {"a": ["x.go"], "b": ["x.go"]})

    def test_the_real_source_directory_is_fully_assigned(self):
        repo = os.path.abspath(os.path.join(_HERE, "..", ".."))
        cc.check_assignment(os.path.join(repo, cc.PKG_DIR))


class CommandLineTests(unittest.TestCase):
    def run_main(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cc.main(["controller-coverage.py"] + argv)
        return code, out.getvalue(), err.getvalue()

    def test_usage_errors_exit_2(self):
        self.assertEqual(self.run_main([])[0], 2)
        self.assertEqual(self.run_main(["check"])[0], 2)
        self.assertEqual(self.run_main(["bogus"])[0], 2)
        self.assertEqual(self.run_main(["run", "extra"])[0], 2)

    def test_check_fails_on_a_missing_profile_and_reports_why(self):
        code, _out, err = self.run_main(["check", "/nonexistent/profile.out"])
        self.assertEqual(code, 1)
        self.assertIn("controller-coverage: FAIL", err)

    def test_the_default_profile_directory_is_ignored_by_git(self):
        repo = os.path.abspath(os.path.join(_HERE, "..", ".."))
        with open(os.path.join(repo, ".gitignore"), encoding="utf-8") as f:
            patterns = [l.strip() for l in f if l.strip() and not l.startswith("#")]
        self.assertIn("/coverage/", patterns, "the ordinary coverage profiles and the summary (coverage/) must stay untracked")


if __name__ == "__main__":
    unittest.main()
