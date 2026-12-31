"""Kill the probe at a late boundary, then recover. Pass the scripts directory
whose fleet_validate.py is under test (with this tree's tests)."""
import pickle, sys
scripts = sys.argv[1]
sys.path[:0] = [scripts, scripts + "/tests"]
import test_fleet_validation as t
import fleet_validate

for verb, nth in (("create", 6), ("start", 12), ("capture", 3)):
    case = t.ReconciliationTests("test_a_completed_run_reconciles_every_intent_and_removes_nothing")
    case.setUp()
    case.plant_bystander("late")
    case.process("late", at=[verb, "after", nth, "SIGKILL"])
    run = case.process("late", recover=True)
    state = case.daemon("late")
    print(f"killed after {verb} #{nth}: recovery exit {run.returncode}; "
          f"left containers {len(state['containers']) - 1}, volumes {len(state['volumes']) - 1}; "
          f"{run.stderr.strip()}")
    case.doCleanups()
