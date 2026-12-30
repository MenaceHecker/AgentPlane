import json
import sys
from pathlib import Path
root = Path.cwd()
sys.path[:0] = [str(root / "scripts/tests"), str(root / "scripts"),
                str(root / "scripts/lib")]
from test_fleet_retry import CommandTests
import agent_fleet
import fleet_retry


def newer(t):
    manifest = t.manifest()
    manifest["wave"] = "w3"
    for n, task in enumerate(manifest["tasks"], 1):
        task["branch"] = f"phase-2/new{n}"
    t.git("branch", "agents/w3-plan", "main")
    files = {"agents/waves/w3.json": json.dumps(manifest)}
    files.update({f"agents/plans/{task['id']}.md": "# Plan\nStatus: DRAFT\n"
                  for task in manifest["tasks"]})
    t.commit_on("agents/w3-plan", files)


for case in ("check-renewal", "synth-renewal", "unknown-renewal"):
    t = CommandTests()
    t.setUp()
    try:
        t.approved("--attempt-limit", "3")
        store = agent_fleet.Wave(t.repo, "w1").store
        if case == "check-renewal":
            assert t.go("run", "w1") == 0
            for _ in range(3):
                assert t.go("synthesize", "w1", "--check", "true",
                            check=lambda ws: 7) == 1
        elif case == "synth-renewal":
            for _ in range(3):
                assert t.go("synthesize", "w1", "--check", "true",
                            synthesizer=lambda ws: 7) == 1
        else:
            fleet_retry.reserve(store, [
                ("attempts-worker-P2-T2", "lost", "digest")], 3)
            store.write("execution-lost", {
                "task": "P2-T2", "role": "worker", "status": "starting"})
            assert t.states()[1] == "UNKNOWN"
        print(case, "old check/synth", t.used("check"), t.used("synthesizer"))
        newer(t)
        renewal = (() if case != "unknown-renewal" else
                   ("--renews", "w1", "--reason", "retry after controller crash"))
        print("approve", t.go("approve", "w3", "--yes", *renewal))
        print("work", t.go("work", "w3", "--task", "P2-T2"),
              "started", [s.role for s in t.backend.specs])
        if case == "check-renewal":
            print("run w3", t.go("run", "w3"))
            print("new check", t.go("synthesize", "w3", "--check", "true",
                                    check=lambda ws: 7),
                  [s.role for s in t.backend.specs])
        elif case == "synth-renewal":
            print("new synth", t.go("synthesize", "w3", "--check", "true",
                                    synthesizer=lambda ws: 7),
                  [s.role for s in t.backend.specs])
        print("linked", bool(agent_fleet.Wave(t.repo, "w3").store.read("renewal")))
        if case == "unknown-renewal":
            print("old unresolved", store.read("execution-lost")["status"])
    finally:
        t.doCleanups()
