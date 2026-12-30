"""Negative controls for the r4 fixes, plus every earlier B0 and r3 control against
the new code: break one protection in a temporary copy and expect a test to fail."""
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[5] / "scripts"
RETRY, CONTROLLER = "lib/fleet_retry.py", "agent_fleet.py"
SUPERVISOR, STATE = "lib/fleet_process.py", "lib/fleet_state.py"

# The r3 list (which includes B0's), read from its script without running it.
earlier = Path(__file__).resolve().parents[1] / "r3-fixes" / "mutations.py"
source = earlier.read_text()
namespace = {"__file__": str(earlier), "Path": Path}
exec(source[source.index('RETRY, CONTROLLER = '):source.index("\nsurvivors = 0")], namespace)

LOCK = 'fleet_state.Store(wave.home.parent).lock("lineage", LINEAGE_WAIT_SECONDS, check)'
RECHECK = ('        if specs[0].role == "planner":  # again: it may have been used up since\n'
           '            check_planner(wave, wave.store.read("plan-intent")["goal"], linked)\n')

# The same protections, where the r4 fixes moved them.
MOVED = {
    "planner renewal not required": (
        CONTROLLER, 'if (intent and intent["goal"] == goal and name not in linked',
        "if (False", "planner_is_counted"),
    "R3-1 no recheck before backend": (
        CONTROLLER, "        lineage(wave, tasks, linked)\n        if specs",
        "        if specs", "exhaustion_after_approval"),
    "R3-2 no recheck before backend": (
        CONTROLLER, "        lineage(wave, tasks, linked)\n        if specs",
        "        if specs", "after_an_unlinked_approval"),
    "R3-2 no check at approval": (
        CONTROLLER,
        '            lineage(wave, [t["id"] for t in snapshot.manifest["tasks"]], linked)\n',
        "            pass\n", "blocks_a_new_approval"),
    "R3-2 no lock across waves": (
        CONTROLLER, LOCK, '__import__("contextlib").nullcontext()', "cannot_claim_one_task"),
}

R4 = [
    ("R4-1 planner not rechecked", CONTROLLER, RECHECK, "", "planner_exhausted_while_waiting"),
    ("R4-2 links without the lock", CONTROLLER, LOCK,
     '__import__("contextlib").nullcontext()', "concurrent"),
    ("R4-2 approval resolves the graph before the lock", CONTROLLER,
     "        with lineage_lock(wave):  # no link can appear between the check and the write\n"
     "            linked = linked_waves(wave, args)\n",
     "        linked = linked_waves(wave, args)\n"
     "        with lineage_lock(wave):\n", "concurrent"),
    ("R4-2 cycle accepted", CONTROLLER,
     '        if link["wave"] == wave.name and found:\n',
     '        if link["wave"] == wave.name and found:\n            break\n'
     '        if False:\n', "cycle"),
    ("R4-3 wait ignores cancellation", STATE,
     "                    if check:\n                        check()\n                    try:",
     "                    try:", "signal_ends_the_lock_wait"),
    ("R4-3 wait is unbounded", STATE,
     "                        if time.monotonic() >= deadline:",
     "                        if time.monotonic() >= deadline + 10:", "lock_wait_is_bounded"),
    ("R4-3 wait blocks", CONTROLLER, LOCK,
     'fleet_state.Store(wave.home.parent).lock("lineage")', "signal_ends_the_lock_wait"),
    ("R4-3 no check before charging", CONTROLLER,
     "        wave.supervisor.check()  # the last point where cancelling costs nothing\n", "",
     "rechecked_after_the_lineage_check"),
]

MUTATIONS = [(name, *MOVED.get(name, rest)) for name, *rest in namespace["MUTATIONS"]] + R4

survivors = 0
for name, target, old, new, only in MUTATIONS:
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "scripts"
        shutil.copytree(SCRIPTS, copy, ignore=shutil.ignore_patterns("__pycache__"))
        text = (copy / target).read_text()
        if text.count(old) != 1:
            sys.exit(f"{name}: mutation anchor found {text.count(old)} times")
        (copy / target).write_text(text.replace(old, new))
        run = subprocess.run(
            [sys.executable, "-I", "-m", "unittest", "discover", "-s", str(copy / "tests"),
             "-p", "test_fleet_retry.py", "-k", only],
            capture_output=True, text=True, timeout=900)
        if "Ran 0 tests" in run.stderr:
            sys.exit(f"{name}: filter {only!r} matched no test")
        caught = run.returncode != 0
        survivors += not caught
        print(f"{'CAUGHT ' if caught else 'SURVIVED'} exit={run.returncode} {name} :: "
              f"{' '.join(run.stderr.strip().splitlines()[-3:])}", flush=True)
print(f"mutations={len(MUTATIONS)} survivors={survivors}")
