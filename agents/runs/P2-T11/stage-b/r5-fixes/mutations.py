"""Negative controls for the r5 fixes, plus every earlier B0, r3 and r4 control
against the new code: break one protection in a temporary copy, expect a failure."""
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[5] / "scripts"
RETRY, CONTROLLER = "lib/fleet_retry.py", "agent_fleet.py"
SUPERVISOR, STATE = "lib/fleet_process.py", "lib/fleet_state.py"

# The r4 list (which includes the earlier ones), read without running it.
earlier = Path(__file__).resolve().parents[1] / "r4-fixes" / "mutations.py"
source = earlier.read_text()
namespace = {"__file__": str(earlier), "Path": Path}
exec(source[source.index("RETRY, CONTROLLER = "):source.index("\nsurvivors = 0")], namespace)

LOCKED = "    with lineage_lock(wave):\n        linked = linked_waves(wave, args)\n"
CHECKS = ("        lineage(wave, [], linked, args.goal)\n"
          "        check_planner(wave, args.goal, linked)\n")
AFTER = ('    print(f"attempt limit {limit} sealed for wave {wave.name}")\n'
         "    code, export = execute(wave, spec)  "
         "# job slot and preflight are outside the lock\n")
CONTENDED = ("                    if check:\n                        check()\n"
             "                    if time.monotonic()")
DEADLINE = "                    if time.monotonic() >= deadline:"

# The same protections, where the r5 fixes moved them.
MOVED = {
    "no reservation": (CONTROLLER, "    fleet_retry.reserve(wave.store, [",
                       "    (lambda *a: None)(wave.store, [", "default_of_three"),
    "R3-1 no recheck before backend": (
        CONTROLLER, "    lineage(wave, tasks, linked)\n", "", "exhaustion_after_approval"),
    "R3-2 no recheck before backend": (
        CONTROLLER, "    lineage(wave, tasks, linked)\n", "", "after_an_unlinked_approval"),
    "R3-2 uncollected ignored": (
        CONTROLLER, "    check_collected(wave, tasks, linked, goal)\n", "", "unknown"),
    "R3-2 no claim before preflight": (
        CONTROLLER, "            wave.supervisor.register(spec)\n",
        "            pass\n", "claim_is_recorded"),
    "R4-1 planner not rechecked": (
        CONTROLLER, LOCKED + CHECKS,
        "    check_planner(wave, args.goal, linked_waves(wave, args))\n" + LOCKED
        + "        lineage(wave, [], linked, args.goal)\n",
        "planner_exhausted_while_waiting"),
    "R4-3 wait ignores cancellation": (
        STATE, CONTENDED, "                    if time.monotonic()",
        "signal_ends_the_lock_wait"),
    "R4-3 wait is unbounded": (
        STATE, DEADLINE, "                    if time.monotonic() >= deadline + 10:",
        "lock_wait_is_bounded"),
    "R4-3 no check before charging": (
        CONTROLLER,
        "    wave.supervisor.check()  # the last point where cancelling costs nothing\n", "",
        "rechecked_after_the_lineage_check"),
}

R5 = [
    ("R5-1 link name not exact", CONTROLLER,
     ' or link["wave"] not in wave_names(wave.home.parent)', "", "letter_case"),
    ("R5-1 wave alias accepted", CONTROLLER,
     "        if any(other.lower() == name.lower() and other != name\n"
     "               for other in wave_names(self.home.parent)):",
     "        if False:", "letter_case"),
    ("R5-1 plan accepts a descendant", CONTROLLER,
     '        if link["wave"] == wave.name and found:\n',
     '        if link["wave"] == wave.name and found:\n            break\n'
     "        if False:\n", "planning_refuses_a_direct"),
    ("R5-1 plan resolves the graph before the lock", CONTROLLER, LOCKED,
     "    linked = linked_waves(wave, args)\n    with lineage_lock(wave):\n",
     "concurrent_plan_and_approval"),
    ("R5-2 claim in a second section", CONTROLLER,
     "        record_renewal(wave, args)\n        claim(wave, limit, spec)\n",
     "        record_renewal(wave, args)\n    reserve(wave, limit, spec)\n",
     "claim_exists_as_soon"),
    ("R5-2 writes before the collection check", CONTROLLER,
     "        lineage(wave, [], linked, args.goal)\n", "", "related_planners_cannot_overlap"),
    ("R5-2 lock held into preflight", CONTROLLER,
     "        claim(wave, limit, spec)\n" + AFTER,
     "        claim(wave, limit, spec)\n"
     + "".join("    " + line + "\n" for line in AFTER.splitlines()),
     "lock_is_free_during_preflight"),
    ("R5-3 per-wave waits block", STATE,
     "            deadline = time.monotonic() + wait\n",
     '            if name != "lineage":\n'
     "                fcntl.flock(fd, fcntl.LOCK_EX)\n"
     "            deadline = time.monotonic() + wait\n",
     "signal_ends_a_run_or_state"),
    ("R5-3 per-wave waits unbounded", STATE, DEADLINE,
     "                    if time.monotonic() >= deadline + 10:", "every_lock_wait"),
    ("R5-3 state lock ignores cancellation", CONTROLLER,
     "            store.check = self.supervisor.check\n", "            pass\n",
     "signal_ends_a_run_or_state"),
    ("R5-3 publication wait ignores cancellation", CONTROLLER,
     "            store.check = self.supervisor.check\n", "            pass\n",
     "publishing_waits"),
    ("R5-3 run lock taken before the handlers", CONTROLLER,
     "    with wave.supervisor:  # handlers first: waiting for the lock is cancellable\n"
     '        with wave.store.lock("run"):\n',
     '    with wave.store.lock("run"):\n        with wave.supervisor:\n',
     "signal_ends_a_run_or_state"),
]

MUTATIONS = [(name, *MOVED.get(name, rest)) for name, *rest in namespace["MUTATIONS"]] + R5

survivors = 0
for name, target, old, new, only in MUTATIONS:
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "scripts"
        shutil.copytree(SCRIPTS, copy, ignore=shutil.ignore_patterns("__pycache__"))
        text = (copy / target).read_text()
        if text.count(old) != 1:
            sys.exit(f"{name}: mutation anchor found {text.count(old)} times")
        (copy / target).write_text(text.replace(old, new))
        try:
            run = subprocess.run(
                [sys.executable, "-I", "-m", "unittest", "discover",
                 "-s", str(copy / "tests"), "-p", "test_fleet_retry.py", "-k", only],
                capture_output=True, text=True, timeout=600)
        except subprocess.TimeoutExpired:
            sys.exit(f"{name}: the test did not finish")
        if "Ran 0 tests" in run.stderr:
            sys.exit(f"{name}: filter {only!r} matched no test")
        compile_error = "SyntaxError" in run.stderr or "IndentationError" in run.stderr
        if compile_error:
            sys.exit(f"{name}: the mutation does not compile")
        caught = run.returncode != 0
        survivors += not caught
        print(f"{'CAUGHT ' if caught else 'SURVIVED'} exit={run.returncode} {name} :: "
              f"{' '.join(run.stderr.strip().splitlines()[-3:])}", flush=True)
print(f"mutations={len(MUTATIONS)} survivors={survivors}")
