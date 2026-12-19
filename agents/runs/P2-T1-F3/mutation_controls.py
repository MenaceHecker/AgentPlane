"""Mutation controls for test_profile.py: each mutant is applied to a COPY of profile.py or scaling.py
in a temp directory; the real files are never edited. A mutant must make at least one named test fail.
Run: python3 -B -I mutation_controls.py [name-substring ...]
(prints one line per mutant, exit 1 if any survives; with arguments only matching mutants run)

The first eleven mutants are the originals from commit 8ae157a; their search patterns were updated
only where the code they target moved (the mutated behaviour is the same). The rest cover the review
r1 paths: spawn boundary, signals, verified collection, cleanup, inventory validation, scaling verdicts."""
import hashlib, os, shutil, signal, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
PF, SF = "profile.py", "scaling.py"
COUNT_OLD = 'if len(paths) != expected:\n        raise InventoryError("inventory has %d paths but git ls-files -z lists %d" % (len(paths), expected))\n    if len(set(paths)) != len(paths) or set(paths) != set(tracked):'
MUTANTS = [
    # --- original eleven (8ae157a) ---
    ("exit status ignored", PF, 'if res["exit"] != 0:', 'if False:'),
    ("source change not a failure", PF, 'if not post["ok"]:\n                        problems.append', 'if False:\n                        problems.append'),
    ("leaked descendants not flagged", PF, 'if res["leaked_descendants"]:\n                        problems', 'if False:\n                        problems'),
    ("temp residue not a failure", PF, 'if residue:\n                        problems', 'if False:\n                        problems'),
    ("missing tracked path tolerated", PF, 'raise InventoryError("tracked path unreadable', 'continue; raise InventoryError("tracked path unreadable'),
    ("inventory count and membership checks removed", PF, COUNT_OLD, 'if False:\n        raise InventoryError("x")\n    if False:'),
    ("dirty tree accepted", PF, 'if git(repo, "status", "--porcelain", "--untracked-files=all").stdout.strip():\n        raise ProfileError("checkout is not clean', 'if False:\n        raise ProfileError("checkout is not clean'),
    ("output inside checkout accepted", PF, 'if out_real == repo_real or out_real.startswith(repo_real + os.sep):', 'if False:'),
    ("interrupt does not collect child (claims it did)", PF, 'exc.collection = _collect(proc)', 'exc.collection = {"outcome": "collected"}'),
    ("missing executable raises/ignored", PF, 'result["error"] = "cannot start: %s" % e', 'result["exit"] = 0; result["error"] = "cannot start: %s" % e'),
    ("aborted run reports ok", PF, 'results["ok"] = (not results["failures"]) and not aborted', 'results["ok"] = True'),
    # --- review r1: profiler ownership ---
    ("spawn window unprotected", PF, 'with _GATE.deferred():\n                    try:\n                        proc = subprocess.Popen', 'if True:\n                    try:\n                        proc = subprocess.Popen'),
    ("collection outcome not attached to exception", PF, 'exc.collection = _collect(proc)', '_collect(proc)'),
    ("permission error treated as absence", PF, 'return "indeterminate"\n        return "alive" if any', 'return "absent"\n        return "alive" if any'),
    ("collect always claims collected", PF, 'if state == "absent" and info["direct_child_reaped"]:', 'if True:'),
    ("later signals can replace the first", PF, 'self.tripped = True\n        _raise_for(signum)', '_raise_for(signum)'),
    ("private temp never removed", PF, 'err = _remove_tree(private_tmp)', 'err = None'),
    ("removal not verified", PF, 'if os.path.lexists(path):\n        return', 'if False:\n        return'),
    ("private temp cleanup failure ignored", PF, 'if err:\n                        res["failures"].append("private temp cleanup failed', 'if False:\n                        res["failures"].append("private temp cleanup failed'),
    ("final results write failure swallowed", PF, 'if save_error is not None and not in_flight:', 'if False:'),
    ("per-stage precheck removed", PF, 'if not pre["ok"]:', 'if False:'),
    ("unverified collection still exits as a clean interrupt", PF, 'if c is not None and not collection_ok(c):\n        return 3', 'if False:\n        return 3'),
    ("interrupt message claims collection unconditionally", PF, 'elif collection_ok(c):\n        detail', 'elif True:\n        detail'),
    # --- review r1: inventory integrity ---
    ("duplicate inventory path accepted", PF, 'if e["path"] in seen:', 'if False:'),
    ("inventory membership against checkout not enforced", PF, 'if paths != tracked:', 'if False:'),
    ("inventory count against run summary not enforced", PF, 'if "total_paths" in summary and summary["total_paths"] != len(entries):', 'if False:'),
    ("inventory digest against run summary not enforced", PF, 'if "inventory_sha256" in summary and summary["inventory_sha256"] != digest:', 'if False:'),
    ("inventory() accepts duplicate or substituted paths", PF, 'if len(set(paths)) != len(paths) or set(paths) != set(tracked):', 'if False:'),
    # --- review r1: scaling verdicts ---
    ("scaling ignores leaked descendants", SF, 'if res.get("leaked_descendants"):', 'if False:'),
    ("scaling ignores unconfirmed collection", SF, 'if res.get("group_after_exit") not in (None, "absent")', 'if False'),
    ("scaling ignores timeouts", SF, 'if res.get("timed_out"):\n        problems.append("%s timed out"', 'if False:\n        problems.append("%s timed out"'),
    ("scaling ignores case-directory cleanup failure", SF, 'if err:\n        measurement["problems"]', 'if False:\n        measurement["problems"]'),
    ("scaling ignores work-directory cleanup failure", SF, 'if err:\n                    res["failures"].append("work directory cleanup failed', 'if False:\n                    res["failures"].append("work directory cleanup failed'),
    ("scaling does not record unverified ownership", SF, 'if not P.collection_ok(collection):\n                    results["failures"]', 'if False:\n                    results["failures"]'),
    # --- review r2: allocation ownership and finalization verdicts ---
    ("profile allocation not deferred", PF, 'with _GATE.deferred():\n                os.makedirs(output_dir, mode=0o700, exist_ok=True)', 'if True:\n                os.makedirs(output_dir, mode=0o700, exist_ok=True)'),
    ("scaling work allocation not deferred", SF, 'with P._GATE.deferred():\n                os.makedirs(output_dir, mode=0o700, exist_ok=True)', 'if True:\n                os.makedirs(output_dir, mode=0o700, exist_ok=True)'),
    ("scaling case allocation not deferred", SF, 'with P._GATE.deferred():\n            case = tempfile.mkdtemp', 'if True:\n            case = tempfile.mkdtemp'),
    ("finalization signal not recorded as failure", PF, 'if sig is not None and not in_flight and late is None:', 'if False:'),
    ("finalization signal replaces the first interrupt", PF, 'if sig is not None and not in_flight and late is None:', 'if sig is not None and late is None:'),
    ("finalization ignores pending signal", PF, 'sig = _GATE.claim_pending()', 'sig = None'),
    ("no provisional record before the final save", PF, 'if results["ok"]:\n            results["status"], results["ok"] = "finalizing", False', 'if False:\n            results["status"], results["ok"] = "finalizing", False'),
    ("signal during the final save not re-saved", PF, 'if not _GATE.pending or _GATE.tripped:', 'if True:'),
]


def sha(p):
    return hashlib.sha256(open(p, "rb").read()).hexdigest()


def run_mutant(spec, files):
    name, target, old, new = spec
    with tempfile.TemporaryDirectory() as d:
        for f in files:
            shutil.copy(os.path.join(HERE, f), d)
        src = open(os.path.join(d, target)).read()
        if src.count(old) != 1:
            return False, "MUTANT NOT APPLICABLE (pattern count %d): %s" % (src.count(old), name)
        open(os.path.join(d, target), "w").write(src.replace(old, new))
        # Own session so a hung mutant (an infinite loop is a legitimate outcome of a broken runner) is
        # stopped by killing exactly this group, never by name; output goes to a file so a child that
        # inherits the pipe cannot stall the drain.
        out_path = os.path.join(d, "out.txt")
        with open(out_path, "wb") as out:
            p = subprocess.Popen([sys.executable, "-B", "-I", "-W", "ignore", "-m", "unittest", "discover", "-s", d, "-p", "test_profile.py"], stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
            try:
                p.wait(timeout=600)
            except subprocess.TimeoutExpired:
                os.killpg(p.pid, signal.SIGKILL)
                p.wait()
                return True, "DETECTED (HUNG, stopped after 600 s): [%s] %s" % (target, name)
        with open(out_path, "rb") as f:
            raw = f.read()
    tail = raw.decode().strip().splitlines()
    failed = [l.split(" (")[0] for l in tail if l.startswith(("FAIL:", "ERROR:"))]
    ok = bool(p.returncode != 0 and failed)
    names = ", ".join(x.split()[-1] for x in failed[:4]) + (" (+%d more)" % (len(failed) - 4) if len(failed) > 4 else "")
    return ok, "%s: [%s] %s -> %s" % ("DETECTED" if ok else "SURVIVED", target, name, names or tail[-1])


def main():
    from concurrent.futures import ThreadPoolExecutor
    files = ("profile.py", "scaling.py", "test_profile.py")
    before = {f: sha(os.path.join(HERE, f)) for f in files}
    chosen = [m for m in MUTANTS if not sys.argv[1:] or any(a in m[0] for a in sys.argv[1:])]
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda m: run_mutant(m, files), chosen))
    survived = 0
    for ok, line in results:
        print(line)
        survived += 0 if ok else 1
    after = {f: sha(os.path.join(HERE, f)) for f in before}
    print("mutants: %d, detected: %d, survived or not applicable: %d" % (len(results), len(results) - survived, survived))
    print("source hashes unchanged: %s" % (before == after))
    for f, h in sorted(after.items()): print("  %s %s" % (h, f))
    return 1 if survived or before != after else 0

sys.exit(main())
