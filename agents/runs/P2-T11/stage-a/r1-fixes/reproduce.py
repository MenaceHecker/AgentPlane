"""Offline reproductions of P2-T11-r1 findings R1-R4 and R6-R8.

Drives the production controller with the fake backend in throwaway
repositories. Signals go only to this process. Exit 1 if any finding shows.
Backend doubles accept extra arguments so the script also runs after the fix.
"""

import json
import os
import signal
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[5] / "scripts"
sys.path[:0] = [str(SCRIPTS / "tests"), str(SCRIPTS), str(SCRIPTS / "lib")]
import agent_fleet  # noqa: E402
import fleet_fake  # noqa: E402
import fleet_state  # noqa: E402
from fleet_repo import FleetRepo  # noqa: E402

FOUND = []


def report(finding, shown, detail):
    FOUND.append(shown)
    print(f"{finding} {'REPRODUCED' if shown else 'not reproduced'}: {detail}", flush=True)


class Case(FleetRepo):
    def runTest(self):
        pass

    def go(self, *argv, **roles):
        self.backend = fleet_fake.Backend(**roles)
        return self.main(*argv, backend=self.backend)

    def fresh(self, approve=True):
        self.reset()
        self.seed_plan()
        if approve:
            assert self.go("approve", "w1", "--yes") == 0, self.errors.getvalue()

    def refs(self):
        return self.git("for-each-ref", "--format=%(refname) %(objectname)")

    def states(self):
        self.go("status", "w1")
        return " | ".join(" ".join(line.split()[:2])
                          for line in self.output.getvalue().splitlines())


def r1(case):
    case.fresh(approve=False)
    real, reads = agent_fleet.git_bytes, []
    original = case.ref("agents/w1-plan")

    def git_bytes(cwd, *args, **kwargs):
        out = real(cwd, *args, **kwargs)
        if args[0] == "show" and args[1].endswith(":agents/plans/P2-T1.md"):
            reads.append(args[1])
            if len(reads) == 1:
                case.commit_on("agents/w1-plan", {"agents/plans/P2-T1.md": "# UNAPPROVED\n"})
        return out

    with mock.patch.object(agent_fleet, "git_bytes", git_bytes):
        code = case.go("approve", "w1", "--yes")
    case.git("update-ref", "refs/heads/agents/w1-plan", original)
    plan = case.git("show", "phase-2/t1:agents/plans/P2-T1.md")
    report("R1", "UNAPPROVED" in plan,
           f"approve exit {code}, plan reads {len(reads)}, task plan {plan!r}")


def r2(case):
    real_commit, real_write = agent_fleet.write_commit, fleet_state.Store.write

    def signalled_commit(*args, **kwargs):
        commit = real_commit(*args, **kwargs)
        os.kill(os.getpid(), signal.SIGTERM)
        return commit

    def signalled_journal(store, name, record):
        if "pending" in record:
            os.kill(os.getpid(), signal.SIGTERM)
        return real_write(store, name, record)

    for boundary, patch in (("after commit creation",
                             mock.patch.object(agent_fleet, "write_commit", signalled_commit)),
                            ("before journal write",
                             mock.patch.object(fleet_state.Store, "write", signalled_journal))):
        for command in ("plan", "work", "review", "synthesize"):
            if boundary == "before journal write" and command == "plan":
                continue
            case.fresh(approve=command != "plan")
            if command == "plan":
                case.git("update-ref", "-d", "refs/heads/agents/w1-plan")
            if command == "review":
                assert case.go("work", "w1") == 0
            if command == "synthesize":
                assert case.go("run", "w1") == 0
            argv = {"plan": ["plan", "w1", "--goal", "g"],
                    "synthesize": ["synthesize", "w1", "--check", "true"]}.get(
                        command, [command, "w1", "--task", "P2-T2"])
            before = case.refs()
            with patch:
                code = case.go(*argv)
            report("R2", case.refs() != before,
                   f"SIGTERM {boundary}, {command}: exit {code}, "
                   f"refs changed {case.refs() != before}")


def r3(case):
    case.fresh()
    real = agent_fleet.git
    seen = {}

    def git(cwd, *args, **kwargs):
        if args[0] != "update-ref":
            return real(cwd, *args, **kwargs)
        status = subprocess.Popen(
            [sys.executable, str(SCRIPTS / "agent_fleet.py"), "status", "w1", "--base", "main"],
            cwd=case.repo, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        seen["status"] = status
        try:
            status.wait(3)
            seen["blocked"] = False
        except subprocess.TimeoutExpired:
            seen["blocked"] = True
        real(cwd, *args, **kwargs)
        raise agent_fleet.FleetError("simulated crash after update-ref")

    with mock.patch.object(agent_fleet, "git", git):
        first = case.go("work", "w1", "--task", "P2-T2")
    seen["status"].wait(30)
    after = case.states()
    resume = case.go("work", "w1", "--task", "P2-T2")
    report("R3", "MOVED" in after or resume != 0,
           f"crashed work exit {first}, concurrent status blocked {seen['blocked']}, "
           f"then {after}, resume exit {resume}")


def r4(case):
    case.fresh()
    attempts = []

    def flaky(ws):
        attempts.append(ws.spec.task)
        if ws.spec.task == "P2-T2" and attempts.count("P2-T2") == 1:
            return 7
        return fleet_fake.worker(ws)

    code = case.go("run", "w1", worker=flaky)
    report("R4", code == 0, f"one worker exit 7, run exit {code}, {case.states()}")


def r6(case):
    case.fresh()

    class Slow(fleet_fake.Backend):
        def start(self, spec, *limit):
            time.sleep(1.2)
            return super().start(spec, *limit)

    started = time.monotonic()
    code = case.main("work", "w1", "--task", "P2-T2", "--timeout", "1", backend=Slow())
    elapsed = time.monotonic() - started
    states = case.states()
    report("R6", code == 0, f"1.2 s start with --timeout 1: exit {code}, "
                            f"{elapsed:.2f} s, {states}")


def r7(case):
    case.fresh()
    assert case.go("run", "w1") == 0
    code = case.go("synthesize", "w1", "--check", "true")
    spec = next(s for s in case.backend.specs if s.role == "synthesizer")
    visible = set(spec.files)
    for _, _, tree in spec.inputs:
        visible |= set(tree)
    missing = sorted({"pkg1/fixed", "pkg2/impl"} - visible)
    report("R7", bool(missing), f"synthesize exit {code}, inputs {len(spec.inputs)}, "
                                f"task sources missing {missing}")


def r8(case):
    case.fresh()
    manifest = case.manifest()
    manifest["note"] = "added after approval"
    case.commit_on("agents/w1-plan", {"agents/waves/w1.json": json.dumps(manifest)})
    states = case.states()
    report("R8", "STALE_APPROVAL" not in states, f"wave-level field added: {states}")


if __name__ == "__main__":
    print("source", subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=SCRIPTS,
                                            text=True).strip())
    case = Case()
    case.setUp()
    try:
        for scenario in (r1, r2, r3, r4, r6, r7, r8):
            scenario(case)
    finally:
        case.doCleanups()
    print(f"reproduced {sum(FOUND)} of {len(FOUND)} probes")
    sys.exit(1 if any(FOUND) else 0)
