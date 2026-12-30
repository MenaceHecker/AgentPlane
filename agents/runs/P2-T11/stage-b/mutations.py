"""B0 negative controls: break one part of the attempt limit in a temporary copy
and expect the named test to fail."""
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[4] / "scripts"
RETRY, CONTROLLER = "lib/fleet_retry.py", "agent_fleet.py"

# name, file, original text, replacement, test filter
MUTATIONS = [
    ("no reservation", CONTROLLER,
     "    wave.supervisor.check()\n    fleet_retry.reserve(wave.store, [",
     "    wave.supervisor.check()\n    (lambda *a: None)(wave.store, [",
     "default_of_three"),
    ("no lock around reservation", RETRY,
     '''    with fleet_state.transaction(store):
        updates = []''', '''    with __import__("contextlib").nullcontext():
        updates = []''', "concurrent_reservations"),
    ("failures refunded", CONTROLLER,
     "    return wave.supervisor.run(wave.backend, spec)\n",
     "    code, export = wave.supervisor.run(wave.backend, spec)\n"
     "    if code:\n"
     "        name = fleet_retry.counter(spec.role, spec.task, spec.lens)\n"
     "        entries = wave.store.read(name)['entries'][:-1]\n"
     "        wave.store.write(name, {'entries': entries})\n"
     "    return code, export\n",
     "failures_and_cancellation"),
    ("counters not persisted", RETRY,
     "            store.write(name, record)\n", "            pass\n", "separate_invocations"),
    ("limit can be raised", RETRY,
     'if limit is not None and limit != intent["attempt_limit"]:', "if False:",
     "sealed_limit_cannot"),
    ("manifest may set the limit", CONTROLLER,
     'if "attempt_limit" in manifest or any("attempt_limit" in t for t in tasks):',
     "if False:", "sealed_limit_cannot"),
    ("legacy policy accepted", RETRY,
     'if (not intent or intent.get("policy") != revision\n'
     '            or not valid(intent.get("attempt_limit"))):\n'
     '        raise', 'if False:\n        raise', "missing_or_legacy"),
    ("no exhaustion state", CONTROLLER,
     'state = "RETRY_EXHAUSTED"', "pass", "default_of_three"),
    ("lenses reserved one at a time", RETRY,
     '''                raise Exhausted(f"RETRY_EXHAUSTED: {name} used {len(entries)} of {limit}")''',
     '''                break''', "group_is_reserved"),
    ("synthesis spends a check first", CONTROLLER,
     '    fleet_retry.require(wave.store, [fleet_retry.counter("synthesizer")], limit)\n', "",
     "before_spending_a_check"),
    ("renewal not required", CONTROLLER,
     "if fleet_retry.exhausted(store, names) and name not in linked:", "if False:",
     "linked_wave_and_a_new_branch"),
    ("renewal may reuse a branch", CONTROLLER,
     'if name in linked and approval and approval["tuple"]["branch"] == task["branch"]:',
     "if False:", "linked_wave_and_a_new_branch"),
    ("planner renewal not required", CONTROLLER,
     'if (intent and intent["goal"] == args.goal and name not in linked',
     "if (False", "planner_is_counted"),
]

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
