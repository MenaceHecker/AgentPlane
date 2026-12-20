#!/usr/bin/env python3
"""Review r2: the 39 mutants of review r1 (unchanged ../review-r1/mutation_controls_r1.py) plus mutants for the helper-ownership fix.

Run: python3 -B -I mutation_controls_r2.py --out DIR
"""
import importlib.util
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("mutation_controls_r1", os.path.join(HERE, "..", "review-r1", "mutation_controls_r1.py"))
mc1 = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mc1)
mc = mc1.mc

HELPER_TESTS = [
    "test_git_with_unobservable_state_and_refused_stop_keeps_the_directory",
    "test_grep_with_unobservable_state_and_refused_stop_keeps_the_directory",
    "test_git_observation_error_is_not_evidence_of_exit",
    "test_grep_observation_error_is_not_evidence_of_exit",
    "test_git_later_verified_collection_removes_everything",
    "test_grep_later_verified_collection_removes_everything",
]
mc.mutant("helper finalization polls raw (an observation error skips collection)",
          "        if _poll(proc) is None:\n            guard.uncollected += collect_procs([proc])\n",
          "        if proc.poll() is None:\n            guard.uncollected += collect_procs([proc])\n", HELPER_TESTS)
mc.mutant("helper is never collected on exit",
          "        if _poll(proc) is None:\n            guard.uncollected += collect_procs([proc])\n",
          "        if False:\n            guard.uncollected += collect_procs([proc])\n", HELPER_TESTS)
mc.mutant("helper observation error is not reported",
          "                raise ScanError(\"cannot observe %s: %s\" % (what, exc))\n",
          "                return 0\n", HELPER_TESTS)
mc.mutant("an unconfirmed helper is not counted as uncollected",
          "        if _poll(proc) is None:\n            guard.uncollected += collect_procs([proc])\n",
          "        if _poll(proc) is None:\n            collect_procs([proc])\n", HELPER_TESTS)

if __name__ == "__main__":
    sys.exit(mc.main(sys.argv))
