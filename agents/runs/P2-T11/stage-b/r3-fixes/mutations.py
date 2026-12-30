"""Negative controls for the r3 fixes, plus the B0 controls against the new code:
break one protection in a temporary copy and expect the named test to fail."""
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[5] / "scripts"
RETRY, CONTROLLER = "lib/fleet_retry.py", "agent_fleet.py"
SUPERVISOR = "lib/fleet_process.py"

# The B0 list, read from its script without running it.
b0 = (Path(__file__).resolve().parents[1] / "mutations.py").read_text()
namespace = {"RETRY": RETRY, "CONTROLLER": CONTROLLER}
exec(b0[b0.index("MUTATIONS = ["):b0.index("survivors = 0")], namespace)

# The same protections, where the fixes moved them.
MOVED = {
    "no reservation": (CONTROLLER, "        fleet_retry.reserve(wave.store, [",
                       "        (lambda *a: None)(wave.store, [", "default_of_three"),
    "renewal not required": (CONTROLLER, "        if spent:\n", "        if False:\n",
                             "linked_wave_and_a_new_branch"),
    "renewal may reuse a branch": (
        CONTROLLER,
        'if approval and approval["tuple"]["branch"] == task["branch"]:', "if False:",
        "linked_wave_and_a_new_branch"),
}

R3 = [
    ("R3-1 wave counters ignored", CONTROLLER,
     "        if shared and fleet_retry.exhausted(store, wave_roles):",
     "        if False:", "exhaustion_needs_a_linked_wave"),
    ("R3-1 check counter ignored", CONTROLLER,
     '[fleet_retry.counter("check"), fleet_retry.counter("synthesizer")]',
     '[fleet_retry.counter("synthesizer")]', "test_check_exhaustion_needs"),
    ("R3-1 synthesizer counter ignored", CONTROLLER,
     '[fleet_retry.counter("check"), fleet_retry.counter("synthesizer")]',
     '[fleet_retry.counter("check")]', "synthesizer_exhaustion_needs"),
    ("R3-1 no recheck before backend", CONTROLLER,
     "        lineage(wave, tasks, linked_waves(wave))\n", "",
     "exhaustion_after_approval"),
    ("R3-1 busy loop on refusal", CONTROLLER,
     "in PENDING and permitted(wave, t)", "in PENDING", "exhaustion_after_approval"),
    ("R3-2 uncollected ignored", CONTROLLER,
     "    check_collected(wave, tasks, linked)\n    wave_roles",
     "    wave_roles", "unknown"),
    ("R3-2 no check at approval", CONTROLLER,
     '            lineage(wave, [t["id"] for t in snapshot.manifest["tasks"]], linked)\n',
     "            pass\n", "blocks_a_new_approval"),
    ("R3-2 no recheck before backend", CONTROLLER,
     "        lineage(wave, tasks, linked_waves(wave))\n", "", "after_an_unlinked_approval"),
    ("R3-2 task match ignored", CONTROLLER,
     'name in linked or record["task"] in tasks', "name in linked", "unlinked_approval_stops"),
    ("R3-2 wave roles ignored", CONTROLLER,
     '                    or record["task"] == "" and related):', "                    ):",
     "wave_unknown_after_an_unlinked"),
    ("R3-2 lineage ignored", CONTROLLER,
     'name in linked or record["task"] in tasks', 'record["task"] in tasks',
     "indirect_lineage"),
    ("R3-2 same goal ignored", CONTROLLER,
     "                   or goal is not None\n"
     '                   and goal == (store.read("plan-intent") or {}).get("goal"))',
     "                   )", "planner_blocks_planning"),
    ("R3-2 no claim before preflight", CONTROLLER,
     "                wave.supervisor.register(spec)\n", "                pass\n",
     "claim_is_recorded"),
    ("R3-2 no lock across waves", CONTROLLER,
     'return fleet_state.Store(wave.home.parent).lock("lineage")',
     'return __import__("contextlib").nullcontext()', "cannot_claim_one_task"),
    ("R3-2 never-started stays unknown", SUPERVISOR,
     "            self.abandon(spec)\n", "            pass\n", "never_started"),
    ("R3-2 queued stays unknown", SUPERVISOR,
     "            self.abandon(spec)\n", "            pass\n", "queued_execution"),
]

MUTATIONS = [(name, *MOVED.get(name, rest)) for name, *rest in namespace["MUTATIONS"]] + R3

survivors = 0
for name, target, old, new, only in MUTATIONS:
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "scripts"
        shutil.copytree(SCRIPTS, copy, ignore=shutil.ignore_patterns("__pycache__"))
        source = (copy / target).read_text()
        if source.count(old) != 1:
            sys.exit(f"{name}: mutation anchor found {source.count(old)} times")
        (copy / target).write_text(source.replace(old, new))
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
