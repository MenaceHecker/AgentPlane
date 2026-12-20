#!/usr/bin/env python3
"""Review r1: the original 36 mutants (unchanged ../mutation_controls.py) plus mutants for the ownership fix.

Same harness, same rules (patch, named tests, full output and exit retained per mutant; real files never edited).
Run: python3 -B -I mutation_controls_r1.py --out DIR
"""
import importlib.util
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("mutation_controls", os.path.join(HERE, "..", "mutation_controls.py"))
mc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mc)    # its main() runs only under __main__

mc.mutant("release a snapshot while one of its readers is uncollected",
          "            if group in held:\n", "            if False:\n",
          ["test_a_reader_that_cannot_be_collected_keeps_every_snapshot", "test_only_the_snapshots_with_an_uncollected_reader_are_kept",
           "test_an_uncollectable_child_keeps_the_snapshot_and_fails_the_scan"])
mc.mutant("sweep the private directory while a child is uncollected",
          "            if tmpdir is not None and guard.uncollected:\n", "            if False:\n",
          ["test_a_reader_that_cannot_be_collected_keeps_every_snapshot", "test_a_child_that_cannot_be_collected_is_reported_honestly",
           "test_a_scan_that_left_a_child_uncollected_never_reports_success"])
mc.mutant("no second attempt to collect a surviving child",
          "    if lost:\n        lost = collect_procs([p for p in procs if _poll(p) is None])\n", "    if False:\n        lost = 0\n",
          ["test_a_later_verified_collection_lets_everything_be_removed"])

if __name__ == "__main__":
    sys.exit(mc.main(sys.argv))
