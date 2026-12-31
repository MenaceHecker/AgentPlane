"""Interrupt or fail the probe at every point, then recover. Fake Docker only."""
import collections, concurrent.futures, json, signal, sys
sys.path[:0] = ["scripts", "scripts/tests"]
import test_fleet_validation as t
import fleet_validate

NAME = "test_a_completed_run_reconciles_every_intent_and_removes_nothing"


def trial(spec):
    label, at, faults = spec
    case = t.ReconciliationTests(NAME)
    case.setUp()
    try:
        case.plant_bystander("s")
        run = case.process("s", at=at, faults=faults)
        first = case.process("s", recover=True)
        state = case.daemon("s")
        left = sorted(c["name"] for k, c in state["containers"].items() if k != "other")
        left += sorted(v for v in state["volumes"] if v != "theirs")
        again = case.process("s", recover=True)
        safe = ("other" in state["containers"] and state["containers"]["other"]["running"]
                and "theirs" in state["volumes"])
        if not (case.tmp / "evidence-s/journal.jsonl").exists():
            # Nothing was ever asked for: recovery refuses, and nothing may exist.
            return label, safe and not left and first.returncode == 2, \
                f"no journal; recover {first.returncode} left {left}"
        kept = sorted(fleet_validate.journaled(case.tmp / "evidence-s"))
        unanswered = bool(at) and at[1] == "before" and at[3] == "SIGKILL" \
            and at[0] in ("create", "volume-create")
        ok = (safe and not left and again.returncode == first.returncode
              and first.returncode == (1 if unanswered else 0)
              and len(kept) == (1 if unanswered else 0))
        if at and at[3] == "SIGKILL":
            ok = ok and run.returncode == -signal.SIGKILL
        else:
            ok = ok and run.returncode in (0, 1)
        return label, ok, f"run {run.returncode} recover {first.returncode} left {left} " \
                          f"{first.stderr.strip()[-200:]}"
    finally:
        case.doCleanups()


def main():
    case = t.ReconciliationTests(NAME)
    case.setUp()
    case.plant_bystander("count")
    assert case.process("count").returncode == 0
    history = case.daemon("count")["history"]
    counts = collections.Counter(history)
    counts["capture"] = (case.tmp / "evidence-count/journal.jsonl").read_text().count(
        '"snapshot_ready"')
    case.doCleanups()
    specs = []
    for verb in ("volume-create", "create", "start", "capture", "kill", "rm", "volume-rm"):
        for nth in range(1, counts[verb] + 1):
            for when in ("before", "after"):
                for number in ("SIGKILL", "SIGTERM"):
                    specs.append((f"{number} {when} {verb} #{nth}", [verb, when, nth, number], {}))
    specs += [(f"daemon failure at call #{i}", None, {"break_at": i})
              for i in range(1, len(history) + 1)]
    with concurrent.futures.ThreadPoolExecutor(6) as pool:
        results = list(pool.map(trial, specs))
    print("boundary counts:", json.dumps({v: counts[v] for v in sorted(counts)}))
    bad = [r for r in results if not r[1]]
    for label, _, detail in bad:
        print("FAIL", label, detail)
    print(f"{len(results)} trials, {len(bad)} failed")
    sys.exit(1 if bad else 0)


main()
