"""Negative controls for the r1 fixes: the Stage A list with moved anchors
updated, plus one or more controls per finding. Each removes a protection in a
temporary copy and expects the named test to fail."""
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parents[4] / "scripts"

earlier = (HERE.parent / "mutations.py").read_text().split("survivors = 0")[0]
scope = {"__file__": str(HERE.parent / "mutations.py")}
exec(compile(earlier, "stage-a/mutations.py", "exec"), scope)
CONTROLLER, PATHS, R = scope["CONTROLLER"], scope["PATHS"], scope["R"]
PROCESS, STATE = "lib/fleet_process.py", "lib/fleet_state.py"
REC, APPROVAL = "test_fleet_recovery.py", "test_fleet_state.py"

# The same protections, where the fixes moved the text.
MOVED = {
    "F1 trust any branch tip": ('if tip != record["tip"]:', "if False:"),
    "F3 ignore approval drift": (
        'if snapshot.task(tid) != task or approval_tuple(', 'if False and approval_tuple('),
    "F10 planner publishes after cancel": (
        "    wave.supervisor.check()  # the cutoff: never publish after cancellation\n", ""),
    "F10 threads wait for the main-thread handler": (
        "            wakeup = self._wakeup\n", "            wakeup = None\n"),
}
# Controls whose protection is now exercised by a newer, more direct test.
RETARGETED = {
    "F10 planner publishes after cancel": (REC, "signal_during_publication"),
    "F10 threads wait for the main-thread handler": (REC, "without_the_python_handler"),
}
MUTATIONS = [(m[0], m[1], *MOVED.get(m[0], m[2:4]), *RETARGETED.get(m[0], m[4:]))
             for m in scope["MUTATIONS"]]
MUTATIONS += [
    ("R1 reread the plan branch for the task commit", CONTROLLER,
     ", plan, count=1)",
     ', git_bytes(wave.root, "show", f"{wave.plan_branch}:agents/plans/{tid}.md"), count=1)',
     APPROVAL, "plan_branch_moving"),
    ("R2 no cutoff check after the journal write", STATE,
     "            check()\n        except BaseException:",
     "            pass\n        except BaseException:", REC, "signal_during_publication"),
    ("R3 no state lock", STATE, 'return store.lock("state")',
     "return contextlib.nullcontext()", REC, "concurrent_status"),
    ("R4 forget earlier round failures", CONTROLLER,
     "    if failed:\n", "    if False:\n", REC, "run_exit_and_state_matrix"),
    ("R5 controller bypasses review validation", CONTROLLER,
     "return fleet_review.parse_review(export.response, tid, lens, head)",
     'return json.loads(export.response.decode("utf-8"), '
     "object_pairs_hook=fleet_review._unique, "
     "parse_constant=fleet_review._refuse_constant)",
     "test_fleet_review.py", "wrong_or_malformed"),
    ("R5 no recheck before publishing a review", CONTROLLER,
     "if state_of(wave, task) != current:", "if False:",
     "test_fleet_review.py", "drifts_during_review"),
    ("R6 accept a late exit", PROCESS,
     "            if limit.expired():\n                code = None",
     "            if False:\n                code = None", REC, "every_lifecycle_phase"),
    ("R6 preflight outside the deadline", PROCESS,
     "            return 124, None  # nothing was started", "            pass",
     REC, "every_lifecycle_phase"),
    ("R6 ignore terminate overrun", PROCESS,
     "\n                             and not bound.overdue())", ")",
     REC, "every_lifecycle_phase"),
    ("R6 ignore export and dispose overrun", PROCESS,
     'problem = "overran its bound" if limit.overdue() else None', "problem = None",
     REC, "every_lifecycle_phase"),
    ("R6 cancellation not passed to the backend", PROCESS,
     "fleet_sandbox.Limit(self.timeout, self.stopping)",
     "fleet_sandbox.Limit(self.timeout)", REC, "cancellation_interrupts"),
    ("R7 synthesis without source inputs", CONTROLLER,
     ",\n                           inputs=tuple(inputs))", ")",
     "test_fleet_roles.py", "approved_sources"),
    ("R8 bind only the task entry", CONTROLLER,
     '"manifest": fleet_state.digest(manifest),', '"manifest": fleet_state.digest(task),',
     APPROVAL, "wave_level_change"),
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
             "-p", tests, "-k", only], capture_output=True, text=True, timeout=900)
        lines = run.stderr.strip().splitlines()
        if "Ran 0 tests" in run.stderr:
            sys.exit(f"{name}: filter {only!r} matched no test")
        caught = run.returncode != 0
        survivors += not caught
        print(f"{'CAUGHT ' if caught else 'SURVIVED'} exit={run.returncode} {name} :: "
              f"{' '.join(lines[-3:])}", flush=True)
print(f"mutations={len(MUTATIONS)} survivors={survivors}")
