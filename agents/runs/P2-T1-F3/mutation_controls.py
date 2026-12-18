"""Mutation controls for test_profile.py: each mutant is applied to a COPY of profile.py in a temp
directory; the real files are never edited. A mutant must make at least one named test fail.
Run: python3 -B -I mutation_controls.py   (prints one line per mutant, exit 1 if any survives)"""
import hashlib, os, shutil, subprocess, sys, tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
MUTANTS = [
    ("exit status ignored", 'if res["exit"] != 0:', 'if False:'),
    ("source change not a failure", 'if res["source_changed"] or not res["inventory_matches"] or not res["tree_clean"]:', 'if False:'),
    ("leaked descendants not flagged", 'if res["leaked_descendants"]:\n                    problems', 'if False:\n                    problems'),
    ("temp residue not a failure", 'if residue:\n                    problems', 'if False:\n                    problems'),
    ("missing tracked path tolerated", 'raise InventoryError("tracked path unreadable', 'continue; raise InventoryError("tracked path unreadable'),
    ("inventory count check removed", 'if len(paths) != expected:', 'if False:'),
    ("dirty tree accepted", 'if git(repo, "status", "--porcelain", "--untracked-files=all").stdout.strip():\n        raise ProfileError("checkout is not clean', 'if False:\n        raise ProfileError("checkout is not clean'),
    ("output inside checkout accepted", 'if out_real == repo_real or out_real.startswith(repo_real + os.sep):', 'if False:'),
    ("interrupt does not collect child", '        except BaseException:\n            _collect(proc)\n            raise', '        except BaseException:\n            raise'),
    ("missing executable raises/ignored", 'result["error"] = "cannot start: %s" % e', 'result["exit"] = 0; result["error"] = "cannot start: %s" % e'),
    ("aborted run reports ok", 'results["ok"] = (not results["failures"]) and not aborted', 'results["ok"] = True'),
]

def sha(p):
    return hashlib.sha256(open(p, "rb").read()).hexdigest()

def main():
    survived = 0
    before = {f: sha(os.path.join(HERE, f)) for f in ("profile.py", "scaling.py", "test_profile.py")}
    for name, old, new in MUTANTS:
        with tempfile.TemporaryDirectory() as d:
            for f in ("profile.py", "scaling.py", "test_profile.py"):
                shutil.copy(os.path.join(HERE, f), d)
            src = open(os.path.join(d, "profile.py")).read()
            if src.count(old) != 1:
                print("MUTANT NOT APPLICABLE (pattern count %d): %s" % (src.count(old), name)); survived += 1; continue
            open(os.path.join(d, "profile.py"), "w").write(src.replace(old, new))
            p = subprocess.run([sys.executable, "-B", "-I", "-m", "unittest", "discover", "-s", d, "-p", "test_profile.py"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=300)
            tail = p.stdout.decode().strip().splitlines()
            failed = [l.split(" (")[0] for l in tail if l.startswith(("FAIL:", "ERROR:"))]
            ok = p.returncode != 0 and failed
            if not ok: survived += 1
            print("%s: %s -> %s" % ("DETECTED" if ok else "SURVIVED", name, ", ".join(x.split()[-1] for x in failed) or tail[-1]))
    after = {f: sha(os.path.join(HERE, f)) for f in before}
    print("source hashes unchanged: %s" % (before == after))
    for f, h in sorted(after.items()): print("  %s %s" % (h, f))
    return 1 if survived or before != after else 0

sys.exit(main())
