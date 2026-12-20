"""Controls for canary_problems(): equal partial findings must never mask an error, timeout or incomplete scan."""
import copy
import importlib.util
import os
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("compare_runner_r1", os.path.join(HERE, "compare_runner_r1.py"))
r1 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(r1)

N = 100


def good():
    base = {"exit": 1, "hung": False, "manifest_after": "m", "detail": {"listed": str(N), "scanned": str(N), "errors": "0", "deleted": "0", "symlinks": "0", "submodules": "0"}}
    cand = copy.deepcopy(base)
    cand["detail"].update(groups="4", inputs=str(N), incomplete="0")
    return {"runs": {"baseline": base, "candidate": cand}, "manifest_sha256": "m", "identities_equal": True, "identities_nonempty": True}


class CanaryVerdictTests(unittest.TestCase):
    def test_a_complete_equal_nonempty_comparison_is_accepted(self):
        self.assertEqual(r1.canary_problems(good(), N), [])

    def mutated(self, impl, **fields):
        out = good()
        out["runs"][impl].update(fields)
        return out

    def test_equal_partial_findings_cannot_mask_a_nonstandard_exit(self):
        for impl in ("baseline", "candidate"):
            for code in (0, 2, 3, 143, None):
                self.assertTrue(r1.canary_problems(self.mutated(impl, exit=code), N), (impl, code))

    def test_equal_partial_findings_cannot_mask_a_timeout(self):
        for impl in ("baseline", "candidate"):
            self.assertIn("%s: timed out" % impl, r1.canary_problems(self.mutated(impl, hung=True), N))

    def test_the_reviewers_injection_is_rejected(self):
        out = good()
        for impl in ("baseline", "candidate"):
            out["runs"][impl].update(exit=2, hung=True)
        problems = r1.canary_problems(out, N)
        self.assertGreaterEqual(len(problems), 4)

    def test_tool_errors_incomplete_and_short_scans_are_rejected(self):
        for field, value in (("errors", "1"), ("scanned", str(N - 1)), ("listed", str(N + 1)), ("deleted", "1"), ("symlinks", "1")):
            for impl in ("baseline", "candidate"):
                out = good()
                out["runs"][impl]["detail"][field] = value
                self.assertTrue(r1.canary_problems(out, N), (impl, field))
        for field, value in (("incomplete", "3"), ("inputs", str(N - 3))):
            out = good()
            out["runs"]["candidate"]["detail"][field] = value
            self.assertTrue(r1.canary_problems(out, N), field)

    def test_missing_or_malformed_records_are_rejected(self):
        out = good()
        del out["runs"]["candidate"]
        self.assertTrue(r1.canary_problems(out, N))
        out = good()
        out["runs"]["baseline"]["detail"] = {}
        self.assertTrue(r1.canary_problems(out, N))
        out = good()
        out["runs"]["baseline"]["detail"]["scanned"] = "many"
        self.assertTrue(r1.canary_problems(out, N))

    def test_a_changed_manifest_empty_or_unequal_identities_are_rejected(self):
        out = good(); out["runs"]["candidate"]["manifest_after"] = "x"
        self.assertTrue(r1.canary_problems(out, N))
        out = good(); out["identities_nonempty"] = False
        self.assertTrue(r1.canary_problems(out, N))
        out = good(); out["identities_equal"] = False
        self.assertTrue(r1.canary_problems(out, N))


if __name__ == "__main__":
    unittest.main()
