"""Negative controls: remove one protection in a temporary copy, expect red."""
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[4] / "scripts"
CONTROLLER, PATHS = "agent_fleet.py", "lib/fleet_paths.py"
R = "test_fleet_regressions.py"
# name, file, original text, replacement, test file, test filter
MUTATIONS = [
    ("F1 trust any branch tip", CONTROLLER,
     'if ref_value(wave.root, task["branch"]) != record["tip"]:', "if False:", R, "f01"),
    ("F2 run repository hooks", CONTROLLER,
     '"-c", "core.hooksPath=/dev/null",', "", R, "f02"),
    ("F2 drop protected-path check in the lane", PATHS,
     "    if any(overlaps(path, p) for p in PROTECTED):\n        return False\n", "", R, "f02"),
    ("F2 same removal, against the path tests", PATHS,
     "    if any(overlaps(path, p) for p in PROTECTED):\n        return False\n", "",
     "test_fleet_paths.py", "protected"),
    ("F3 ignore approval drift", CONTROLLER,
     'if approval_tuple(wave, task, approval["tuple"]["base"]) != approval["tuple"]:',
     "if False:", R, "f03"),
    ("F4 skip per-commit lane check", PATHS,
     "check_change(previous, commit.tree, permitted)\n", "pass\n", R, "f04"),
    ("F5 accept symlink modes", PATHS,
     "if path in tree and tree[path][0] not in REGULAR:", "if False:", R, "f05"),
    ("F6 search the review text for approval", CONTROLLER,
     'state = "APPROVED" if verdict == "APPROVE" else',
     'state = "APPROVED" if "Verdict: APPROVE" in body else', R, "f06"),
    ("F6 accept duplicate keys", "lib/fleet_review.py",
     "if len(set(keys)) != len(keys):", "if False:", R, "f06"),
    ("F7 ignore index flags", PATHS, "if final.index_flags:", "if False:", R, "f07"),
    ("F8 accept role commits", PATHS,
     "if export.commits or final.head != staged_git.head or final.refs != staged_git.refs:",
     "if False:", R, "f08"),
    ("F9 ignore unproved termination", "lib/fleet_process.py",
     "if not collected:", "if False:", R, "f09"),
    ("F10 ignore signals", "lib/fleet_process.py",
     "self.cancelled.set()", "pass", R, "f10"),
    ("F11 refuse any existing branch", CONTROLLER,
     '    record = store.read(f"approval-{tid}")\n',
     '    record = store.read(f"approval-{tid}")\n'
     '    if ref_value(wave.root, wanted["branch"]):\n        raise FleetError("exists")\n',
     R, "f11"),
    ("F12 swallow worker failure", CONTROLLER,
     'raise FleetError("one or more workers did not succeed")', "pass", R, "f12"),
    ("F13 no protected ownership check", PATHS,
     "if overlaps(owned, protected):", "if False:", R, "f13"),
    ("F14 no synthesis reuse", CONTROLLER,
     'if record and record["key"] == key:', "if False:", R, "f14"),
    ("E1 run the check on the host", CONTROLLER,
     "    inputs = tuple((tid, commit, read_tree",
     "    subprocess.run(args.check, shell=True, cwd=wave.root)\n"
     "    inputs = tuple((tid, commit, read_tree", R, "e01"),
    ("F10 planner publishes after cancel", CONTROLLER,
     "    wave.supervisor.check()  # never publish after cancellation\n", "",
     "test_fleet_recovery.py", "signal_at_any_step"),
    ("F10 threads wait for the main-thread handler", "lib/fleet_process.py",
     "        wakeup = self._wakeup\n", "        wakeup = None\n",
     "test_fleet_recovery.py", "signal_at_any_step"),
    ("S request: accept any launch policy", "lib/fleet_sandbox.py",
     "if not isinstance(effective, dict) or effective != wanted:", "if False:",
     "test_fleet_isolation.py", "weakened"),
]

survivors = 0
for name, target, old, new, tests, only in MUTATIONS:
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "scripts"
        shutil.copytree(SCRIPTS, copy, ignore=shutil.ignore_patterns("__pycache__"))
        source = (copy / target).read_text()
        if source.count(old) != 1:
            sys.exit(f"{name}: mutation anchor found {source.count(old)} times")
        (copy / target).write_text(source.replace(old, new))
        run = subprocess.run(
            [sys.executable, "-I", "-m", "unittest", "discover", "-s", str(copy / "tests"),
             "-p", tests, "-k", only], capture_output=True, text=True, timeout=600)
        summary = " ".join(run.stderr.strip().splitlines()[-3:])
        caught = run.returncode != 0
        survivors += not caught
        print(f"{'CAUGHT ' if caught else 'SURVIVED'} exit={run.returncode} {name} :: {summary}",
              flush=True)
print(f"mutations={len(MUTATIONS)} survivors={survivors}")
