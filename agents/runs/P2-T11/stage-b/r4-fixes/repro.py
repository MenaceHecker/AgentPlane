import argparse
import os
import select
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest import mock

root = Path.cwd()
paths = [str(root / "scripts/tests"), str(root / "scripts"),
         str(root / "scripts/lib")]
sys.path[:0] = paths
from test_fleet_retry import CommandTests, Counting
import agent_fleet


def planner(t):
    real = agent_fleet.reserve
    first, second = Counting(planner=lambda ws: 7), Counting(planner=lambda ws: 7)
    earlier = []

    def interleave(wave, limit, *specs):
        if wave.name == "w3":
            earlier.append(t.main("plan", "w1", "--goal", "same",
                                  "--attempt-limit", "1", backend=first))
        return real(wave, limit, *specs)

    with mock.patch.object(agent_fleet, "reserve", interleave):
        later = t.main("plan", "w3", "--goal", "same",
                       "--attempt-limit", "1", backend=second)
    print("R4-1 codes", earlier, later, "preflights", first.preflights, second.preflights)
    print("used", t.used("planner"), t.used("planner", wave="w3"),
          "renewal", agent_fleet.Wave(t.repo, "w3").store.read("renewal"))


def cycle(t):
    t.approved()
    t.newer("w3")
    assert t.go("approve", "w3", "--yes") == 0
    real, ready, errors = agent_fleet.linked_waves, threading.Barrier(2), []

    def snapshot(wave, args=None):
        result = real(wave, args)
        if args is not None:
            try:  # the lock now admits one approval at a time
                ready.wait(timeout=2)
            except threading.BrokenBarrierError:
                pass
        return result

    def renew(name, prior):
        try:
            args = argparse.Namespace(base="main", yes=True, attempt_limit=None,
                                      renews=prior, reason="join prior work")
            agent_fleet.cmd_approve(agent_fleet.Wave(t.repo, name), args)
        except BaseException as error:
            errors.append(repr(error))

    with mock.patch.object(agent_fleet, "linked_waves", snapshot):
        threads = [threading.Thread(target=renew, args=pair)
                   for pair in (("w1", "w3"), ("w3", "w1"))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        assert not any(thread.is_alive() for thread in threads)
    print("R4-2 errors", errors)
    for name in ("w1", "w3"):
        print(name, "renewal", agent_fleet.Wave(t.repo, name).store.read("renewal"))
        print("work", t.go("work", name, "--task", "P2-T2"),
              "preflights", t.backend.preflights, t.output.getvalue().strip())


def lock(t):
    t.approved()
    code = '''import sys
from unittest import mock
sys.path[:0] = sys.argv[1:]
from test_fleet_retry import Counting
import agent_fleet
real = agent_fleet.lineage_lock
def marked(wave):
    print("WAITING", flush=True)
    return real(wave)
with mock.patch.object(agent_fleet, "lineage_lock", marked):
    result = agent_fleet.main(["work", "w1", "--task", "P2-T2", "--base", "main"],
                              backend=Counting())
sys.exit(result)
'''
    proc = None
    try:
        with agent_fleet.lineage_lock(agent_fleet.Wave(t.repo, "w1")):
            proc = subprocess.Popen([sys.executable, "-I", "-c", code, *paths],
                                    cwd=t.repo, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True)
            assert select.select([proc.stdout], [], [], 10)[0]
            assert proc.stdout.readline().strip() == "WAITING"
            os.kill(proc.pid, signal.SIGTERM)
            time.sleep(0.5)
            print("R4-3 while held", proc.poll(), "used", t.used("worker", "P2-T2"))
        proc.communicate(timeout=10)
        print("after release", proc.returncode, "used", t.used("worker", "P2-T2"))
    finally:
        if proc is not None and proc.poll() is None:
            proc.kill()
            proc.communicate(timeout=5)


for probe in (planner, cycle, lock):
    t = CommandTests()
    t.setUp()
    try:
        probe(t)
    finally:
        t.doCleanups()
