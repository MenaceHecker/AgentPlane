#!/usr/bin/env python3
"""Review r1 corrections to the P2-T1-F4 comparison runner (the original ../compare_runner.py is unchanged).

canary_problems() is the acceptance rule the original helper lacked: equal, nonempty finding identities are
accepted only when BOTH positive scans completed with the expected exit status 1, did not time out, reported no
detector or tool errors, accounted for every input, and left the corpus manifest unchanged. Equal partial findings
can therefore never mask an error, a timeout or an incomplete scan.

  compare_runner_r1.py canary --work W     (same corpus construction and runs as the original, then the verdict)
  compare_runner_r1.py prepare|measure|probe ...   (delegated unchanged)
"""
import importlib.util
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("compare_runner", os.path.join(HERE, "..", "compare_runner.py"))
base = importlib.util.module_from_spec(spec)
spec.loader.exec_module(base)


def canary_problems(out, expected_inputs):
    """Every reason the canary comparison cannot be accepted (empty list = accepted)."""
    problems = []
    for impl in ("baseline", "candidate"):
        run = (out.get("runs") or {}).get(impl)
        if not run:
            problems.append("%s: no run record" % impl)
            continue
        if run.get("hung"):
            problems.append("%s: timed out" % impl)
        if run.get("exit") != 1:
            problems.append("%s: exit %r, expected 1 (findings present, no tool error)" % (impl, run.get("exit")))
        d = run.get("detail") or {}
        if not d:
            problems.append("%s: no summary line" % impl)
            continue
        try:
            num = {k: int(d[k]) for k in ("listed", "scanned", "errors", "deleted", "symlinks", "submodules")}
        except (KeyError, ValueError):
            problems.append("%s: malformed summary line" % impl)
            continue
        if num["errors"] != 0:
            problems.append("%s: %d detector/tool errors" % (impl, num["errors"]))
        if num["scanned"] != expected_inputs or num["listed"] != expected_inputs:
            problems.append("%s: scanned %d of %d expected inputs (listed %d)" % (impl, num["scanned"], expected_inputs, num["listed"]))
        if num["deleted"] or num["symlinks"] or num["submodules"]:
            problems.append("%s: unexpected deleted/symlink/submodule entries" % impl)
        if "groups" in d:   # the candidate also accounts for every input exactly once
            try:
                if int(d["incomplete"]) != 0 or int(d["inputs"]) != expected_inputs:
                    problems.append("%s: incomplete=%s inputs=%s" % (impl, d["incomplete"], d["inputs"]))
            except (KeyError, ValueError):
                problems.append("%s: malformed accounting fields" % impl)
        if run.get("manifest_after") != out.get("manifest_sha256"):
            problems.append("%s: corpus manifest changed" % impl)
    if not out.get("identities_nonempty"):
        problems.append("no finding identities")
    if not out.get("identities_equal"):
        problems.append("finding identities differ")
    return problems


def cmd_canary_r1(a):
    base.cmd_canary(a)       # builds the corpus and runs both entry points; writes results/canary.json
    work = os.path.abspath(a.work)
    path = os.path.join(work, "results", "canary.json")
    with open(path) as f:
        out = json.load(f)
    expected = len(base.tracked_manifest(os.path.join(work, "canary-corpus")))
    out["expected_inputs"] = expected
    out["problems"] = canary_problems(out, expected)
    out["accepted"] = not out["problems"]
    with open(path, "w") as f:
        json.dump(out, f, indent=2, sort_keys=True)
    print("accepted=%s expected_inputs=%d problems=%s" % (out["accepted"], expected, out["problems"]))
    return 0 if out["accepted"] else 1


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "canary":
        import argparse
        ap = argparse.ArgumentParser()
        ap.add_argument("mode")
        ap.add_argument("--work", required=True)
        return cmd_canary_r1(ap.parse_args())
    return base.main()


if __name__ == "__main__":
    sys.exit(main())
