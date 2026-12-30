import sys
from pathlib import Path
root = Path.cwd()
sys.path[:0] = [str(root / "scripts/tests"), str(root / "scripts"), str(root / "scripts/lib")]
from test_fleet_retry import CommandTests
import agent_fleet

def broken(ws):
    return 7

def link(t, name):
    record = agent_fleet.Wave(t.repo, name).store.read("renewal")
    return record and record["wave"]

def plan(t, name, prior):
    return t.go("plan", name, "--goal", "g", "--renews", prior, "--reason", "r", planner=broken)

def direct(t):
    t.approved()
    t.go("plan", "w3", "--goal", "g", planner=broken)
    print("direct: approve w1 --renews w3 ->", t.renew("w1", "w3"))
    print("direct: plan w3 --renews w1 ->", plan(t, "w3", "w1"), "|", t.errors.getvalue().strip(),
          "| w3 link", link(t, "w3"))

def longer(t):
    t.approved()
    for n in ("w3", "w4"):
        t.go("plan", n, "--goal", "g", planner=broken)
    print("longer: w1->w3", t.renew("w1", "w3"), "w3->w4", plan(t, "w3", "w4"), link(t, "w3"))
    print("longer: plan w4 --renews w1 ->", plan(t, "w4", "w1"), "|", t.errors.getvalue().strip(),
          "| w4 link", link(t, "w4"))

def case(t):
    t.approved()
    t.go("plan", "w3", "--goal", "g", planner=broken)
    print("case: approve w1 --renews W3 ->", t.renew("w1", "W3"), "link", link(t, "w1"))
    print("case: plan w3 --renews w1 ->", plan(t, "w3", "w1"), "| w3 link", link(t, "w3"))

for probe in (direct, longer, case):
    t = CommandTests(); t.setUp()
    try:
        probe(t)
    finally:
        t.doCleanups()
