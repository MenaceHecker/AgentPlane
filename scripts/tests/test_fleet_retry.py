"""Owner-sealed attempt allowances: reserved before preflight, never refunded."""

import argparse
import contextlib
import io
import json
import os
import select
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent), str(HERE.parent / "lib")]
import agent_fleet  # noqa: E402
import fleet_fake  # noqa: E402
import fleet_process  # noqa: E402
import fleet_retry  # noqa: E402
import fleet_state  # noqa: E402
from fleet_repo import FleetRepo  # noqa: E402


class Counting(fleet_fake.Backend):
    def __init__(self, **roles):
        super().__init__(**roles)
        self.preflights = []

    def preflight(self, role, limit):
        self.preflights.append(role)
        return super().preflight(role, limit)


def changes_requested(ws):
    fleet_fake.reviewer(ws, "CHANGES_REQUESTED")


class StoreTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = fleet_state.Store(Path(tmp.name) / "state")

    def test_only_positive_integers_seal_a_limit(self):
        for limit in (0, -1, 1.5, float("inf"), "3", True):
            with self.subTest(limit=limit), self.assertRaises(fleet_retry.Refused):
                fleet_retry.seal(self.store, "w1", "p", limit)
        self.assertEqual(fleet_retry.seal(self.store, "w1", "p")["attempt_limit"], 3)
        with self.assertRaises(fleet_retry.Refused):
            fleet_retry.seal(self.store, "w1", "p", 4)
        self.assertEqual(fleet_retry.seal(self.store, "w1", "p")["attempt_limit"], 3)

    def test_missing_or_legacy_policy_is_refused(self):
        for intent in (None, {"policy": "old", "attempt_limit": 3}, {"policy": "p"},
                       {"policy": "p", "attempt_limit": 0}):
            if intent:
                self.store.write("intent", intent)
            with self.subTest(intent=intent), self.assertRaises(fleet_retry.Refused):
                fleet_retry.load(self.store, "p")

    def test_concurrent_reservations_cannot_exceed_the_limit(self):
        real = fleet_state.Store.read
        granted, refused = [], []

        def slow_read(store, name):
            record = real(store, name)
            time.sleep(0.02)  # widen the window an unlocked reservation would hit
            return record

        def attempt(number):
            try:
                fleet_retry.reserve(self.store, [("attempts-check", str(number), "d")], 3)
                granted.append(number)
            except fleet_retry.Exhausted:
                refused.append(number)

        with mock.patch.object(fleet_state.Store, "read", slow_read):
            threads = [threading.Thread(target=attempt, args=(n,)) for n in range(8)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual((len(granted), len(refused)), (3, 5))
        entries = self.store.read("attempts-check")["entries"]
        self.assertEqual([e["ordinal"] for e in entries], [1, 2, 3])

    def test_reserving_an_execution_again_is_not_charged(self):
        for _ in range(3):
            fleet_retry.reserve(self.store, [("attempts-check", "same", "d")], 1)
        self.assertEqual(fleet_retry.used(self.store, "attempts-check"), 1)

    def test_a_group_is_reserved_entirely_or_not_at_all(self):
        fleet_retry.reserve(self.store, [("attempts-b", "x", "d")], 1)
        with self.assertRaises(fleet_retry.Exhausted):
            fleet_retry.reserve(self.store, [("attempts-a", "y", "d"),
                                             ("attempts-b", "z", "d")], 1)
        self.assertEqual(fleet_retry.used(self.store, "attempts-a"), 0)


class CommandTests(FleetRepo):
    budget = None  # these tests seal their own limits
    expect_exhaustion = True

    def go(self, *argv, **roles):
        self.backend = Counting(**roles)
        return self.main(*argv, backend=self.backend)

    def approved(self, *extra):
        self.seed_plan()
        self.assertEqual(self.go("approve", "w1", "--yes", *extra), 0, self.errors.getvalue())

    def used(self, *name, wave="w1"):
        return fleet_retry.used(agent_fleet.Wave(self.repo, wave).store,
                                fleet_retry.counter(*name))

    def states(self, wave="w1"):
        self.go("status", wave)
        return [line.split()[1] for line in self.output.getvalue().splitlines()]

    def refs(self):
        return self.git("for-each-ref", "--format=%(refname) %(objectname)")

    def assert_untouched(self, *argv):
        before = self.refs()
        self.assertEqual(self.go(*argv), 1)
        self.assertEqual((self.backend.preflights, self.backend.specs), ([], []))
        self.assertEqual(self.refs(), before)
        self.assertIn("RETRY_EXHAUSTED", self.output.getvalue() + self.errors.getvalue())

    def test_default_of_three_across_separate_invocations(self):
        self.approved()
        self.assertIn('"attempt_limit": 3', self.output.getvalue())
        for attempt in (1, 2, 3):
            self.assertEqual(self.go("work", "w1", "--task", "P2-T1", worker=lambda ws: 7), 1)
            self.assertEqual(self.used("worker", "P2-T1"), attempt)
        self.assertEqual(self.states()[0], "RETRY_EXHAUSTED")
        self.assert_untouched("work", "w1", "--task", "P2-T1")
        self.assert_untouched("run", "w1", "--task", "P2-T1", "--rounds", "1000")
        self.assertEqual(self.used("worker", "P2-T2"), 0)

    def test_the_sealed_limit_cannot_be_changed_or_set_by_a_manifest(self):
        self.approved("--attempt-limit", "1")
        self.assertEqual(self.go("approve", "w1", "--yes", "--attempt-limit", "5"), 1)
        self.assertIn("sealed at 1", self.errors.getvalue())
        for bad in ("0", "-1", "1.5", "inf"):
            with self.subTest(bad), self.assertRaises(SystemExit):
                self.main("approve", "w1", "--yes", "--attempt-limit", bad)
        with self.assertRaises(SystemExit):
            self.main("work", "w1", "--attempt-limit", "9", backend=Counting())
        for where in ("wave", "task"):
            manifest = self.manifest()
            (manifest if where == "wave" else manifest["tasks"][0])["attempt_limit"] = 9
            with self.subTest(where), self.assertRaises(agent_fleet.FleetError):
                agent_fleet.validate(manifest, "w1")

    def test_a_code_change_and_review_rounds_reset_nothing(self):
        self.approved("--attempt-limit", "2")
        self.assertEqual(self.go("run", "w1", "--task", "P2-T2", "--rounds", "9",
                                 reviewer=changes_requested), 1)
        self.assertEqual([s.role for s in self.backend.specs],
                         ["worker", "reviewer", "worker", "reviewer"])
        self.assertEqual(self.output.getvalue().count(": workers"), 2)  # no busy loop
        self.assertEqual(self.states()[1], "RETRY_EXHAUSTED")
        self.assert_untouched("work", "w1", "--task", "P2-T2")

    def test_the_last_attempt_may_still_publish(self):
        self.approved("--attempt-limit", "1")
        self.assertEqual(self.go("run", "w1", "--task", "P2-T2"), 0, self.errors.getvalue())
        self.assertEqual(self.states()[1], "APPROVED")

    def test_every_role_and_lens_has_its_own_counter(self):
        self.approved()
        self.assertEqual(self.go("run", "w1"), 0)
        self.assertEqual(self.go("synthesize", "w1", "--check", "true"), 0)
        self.assertEqual(
            [self.used("worker", "P2-T1"), self.used("worker", "P2-T2"),
             self.used("reviewer", "P2-T1", "general"),
             self.used("reviewer", "P2-T1", "security"),
             self.used("reviewer", "P2-T2", "general"),
             self.used("check"), self.used("synthesizer"), self.used("planner")],
            [2, 1, 2, 2, 1, 1, 1, 0])

    def test_failures_and_cancellation_consume_an_attempt(self):
        def unavailable(role, limit):
            raise OSError("daemon down")

        def interrupted(ws):
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(0.2)

        cases = {
            "preflight": (1, lambda b: setattr(b, "preflight", unavailable)),
            "start": (1, lambda b: setattr(b, "start", mock.Mock(side_effect=OSError("no")))),
            "exit": (1, lambda b: b.roles.update(worker=lambda ws: 7)),
            "timeout": (1, lambda b: b.roles.update(worker=lambda ws: 124)),
            "rejected export": (1, lambda b: b.roles.update(
                worker=lambda ws: ws.write("outside.txt", "x"))),
            "signal": (128 + signal.SIGTERM, lambda b: b.roles.update(worker=interrupted)),
        }
        for name, (code, break_it) in cases.items():
            with self.subTest(name):
                self.reset()
                self.approved()
                backend = Counting()
                break_it(backend)
                self.assertEqual(self.main("work", "w1", "--task", "P2-T2",
                                           backend=backend), code, self.errors.getvalue())
                self.assertEqual(self.used("worker", "P2-T2"), 1)

    def test_a_crash_after_reserving_stays_charged(self):
        self.approved()
        real = fleet_state.Store.write

        def crash(store, name, record):
            if name.startswith("execution-"):
                raise fleet_state.StateError("disk gone")
            return real(store, name, record)

        with mock.patch.object(fleet_state.Store, "write", crash):
            self.assertEqual(self.go("work", "w1", "--task", "P2-T2"), 1)
        self.assertEqual(self.backend.specs, [])
        self.assertEqual(self.used("worker", "P2-T2"), 1)

    def test_reservation_precedes_preflight(self):
        self.approved()
        seen = []

        def preflight(role, limit):
            seen.append(self.used("worker", "P2-T2"))
            return fleet_fake.sandbox.policy(role)

        backend = Counting()
        backend.preflight = preflight
        self.assertEqual(self.main("work", "w1", "--task", "P2-T2", backend=backend), 0)
        self.assertEqual(seen, [1])

    def test_a_signal_before_reserving_charges_nothing(self):
        self.approved()
        real = agent_fleet.read_tree

        def read_tree(*args):
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(0.2)
            return real(*args)

        with mock.patch.object(agent_fleet, "read_tree", read_tree):
            self.assertEqual(self.go("work", "w1", "--task", "P2-T2"), 128 + signal.SIGTERM)
        self.assertEqual(self.used("worker", "P2-T2"), 0)

    def test_an_exhausted_lens_leaves_the_other_uncharged(self):
        self.approved("--attempt-limit", "1")
        self.assertEqual(self.go("work", "w1", "--task", "P2-T1"), 0)
        store = agent_fleet.Wave(self.repo, "w1").store
        fleet_retry.reserve(
            store, [(fleet_retry.counter("reviewer", "P2-T1", "security"), "x", "d")], 1)
        self.assert_untouched("review", "w1", "--task", "P2-T1")
        self.assertEqual(self.used("reviewer", "P2-T1", "general"), 0)

    def test_status_skips_and_unchanged_synthesis_charge_nothing(self):
        self.approved()
        self.assertEqual(self.go("run", "w1"), 0)
        self.assertEqual(self.go("synthesize", "w1", "--check", "true"), 0)
        for argv in (("synthesize", "w1", "--check", "true"), ("work", "w1"),
                     ("review", "w1"), ("status", "w1")):
            self.assertEqual(self.go(*argv), 0, argv)
            self.assertEqual(self.backend.specs, [], argv)
        self.assertEqual((self.used("check"), self.used("synthesizer")), (1, 1))
        self.assertEqual(self.go("synthesize", "w1", "--check", "test -f pkg1/fixed"), 0)
        self.assertEqual((self.used("check"), self.used("synthesizer")), (2, 2))

    def test_synthesis_refuses_before_spending_a_check(self):
        self.approved("--attempt-limit", "2")
        self.assertEqual(self.go("run", "w1"), 0)
        store = agent_fleet.Wave(self.repo, "w1").store
        for execution in ("x", "y"):
            fleet_retry.reserve(store, [("attempts-synthesizer", execution, "d")], 2)
        self.assert_untouched("synthesize", "w1", "--check", "true")
        self.assertEqual(self.used("check"), 0)

    def test_unknown_stays_blocked_with_allowance_left(self):
        self.approved()
        agent_fleet.Wave(self.repo, "w1").store.write(
            "execution-dead", {"task": "P2-T2", "role": "worker", "status": "starting"})
        self.assertEqual(self.go("work", "w1", "--task", "P2-T2"), 1)
        self.assertEqual(self.backend.preflights, [])
        self.assertEqual((self.states()[1], self.used("worker", "P2-T2")), ("UNKNOWN", 0))

    def test_approvals_without_a_sealed_policy_start_nothing(self):
        self.approved()
        state = self.repo.parent / "repo-fleet/w1/state"
        (state / "intent.json").unlink()
        self.assertEqual(self.go("work", "w1"), 1)
        self.assertEqual(self.backend.preflights, [])
        self.assertEqual(self.states(), ["STALE_APPROVAL"] * 2)

    def test_the_planner_is_counted_and_its_intent_sealed(self):
        def broken(ws):
            return 7

        for _ in range(2):
            self.assertEqual(self.go("plan", "w1", "--goal", "g", "--attempt-limit", "2",
                                     planner=broken), 1)
        self.assert_untouched("plan", "w1", "--goal", "g")
        self.assertEqual(self.go("plan", "w1", "--goal", "other"), 1)
        self.assertIn("goal", self.errors.getvalue())
        self.assertEqual(self.backend.preflights, [])
        self.assert_refused_without_backend("plan", "w3", "--goal", "g")
        self.assertIn("--renews w1", self.errors.getvalue())
        self.assertEqual(self.go("plan", "w3", "--goal", "g", "--renews", "w1",
                                 "--reason", "planner fixed", planner=broken), 1)
        self.assertEqual(len(self.backend.preflights), 1)
        self.assertEqual(self.used("planner"), 2)

    def assert_refused_without_backend(self, *argv):
        self.assertEqual(self.go(*argv), 1)
        self.assertEqual(self.backend.preflights, [])

    def test_an_exhausted_task_needs_a_linked_wave_and_a_new_branch(self):
        self.approved("--attempt-limit", "1")
        self.assertEqual(self.go("work", "w1", "--task", "P2-T1", worker=lambda ws: 7), 1)
        manifest = self.manifest()
        manifest["wave"] = "w3"
        files = {"agents/plans/P2-T1.md": "# Plan\n", "agents/plans/P2-T2.md": "# Plan\n"}
        self.git("branch", "agents/w3-plan", "main")

        def publish():
            self.commit_on("agents/w3-plan",
                           {**files, "agents/waves/w3.json": json.dumps(manifest)})

        publish()
        self.assertEqual(self.go("approve", "w3", "--yes"), 1)
        self.assertIn("--renews w1", self.errors.getvalue())
        renew = ("approve", "w3", "--yes", "--renews", "w1", "--reason", "split the task")
        self.git("branch", "-D", "phase-2/t1", "phase-2/t2")
        self.assertEqual(self.go(*renew), 1)
        self.assertIn("did not use", self.errors.getvalue())
        for number, task in enumerate(manifest["tasks"], 1):
            task["branch"] = f"phase-2/retry{number}"
        publish()
        self.assertEqual(self.go(*renew), 0, self.errors.getvalue())
        self.assertEqual(self.go("work", "w3", "--task", "P2-T1"), 0, self.errors.getvalue())
        link = agent_fleet.Wave(self.repo, "w3").store.read("renewal")
        self.assertEqual((link["wave"], link["reason"]), ("w1", "split the task"))
        self.assertEqual(self.used("worker", "P2-T1"), 1)  # the old evidence remains

    def newer(self, name, branch="new", ids=("P2-T1", "P2-T2")):
        """Publish a second plan, by default for the same tasks on new branches."""
        manifest = self.manifest()
        manifest["wave"] = name
        for number, (task, tid) in enumerate(zip(manifest["tasks"], ids), 1):
            task.update(id=tid, branch=f"phase-2/{branch}{number}")
        files = {f"agents/plans/{tid}.md": "# Plan\n" for tid in ids}
        files[f"agents/waves/{name}.json"] = json.dumps(manifest)
        if not self.ref(f"agents/{name}-plan"):
            self.git("branch", f"agents/{name}-plan", "main")
        self.commit_on(f"agents/{name}-plan", files)

    def counters(self, wave="w1"):
        store = agent_fleet.Wave(self.repo, wave).store
        return {name: store.read(name) for name in store.names("attempts-")}

    def assert_refused(self, *argv, needle="--renews w1"):
        before = self.refs()
        self.assertEqual(self.go(*argv), 1, self.output.getvalue())
        self.assertEqual((self.backend.preflights, self.backend.specs), ([], []))
        self.assertEqual(self.refs(), before)
        self.assertIn(needle, self.output.getvalue() + self.errors.getvalue())

    def exhausted_counters(self, limit, wave="w1"):
        """The only counters used up, so no other protection explains a refusal."""
        return sorted(name for name, record in self.counters(wave).items()
                      if len(record["entries"]) >= limit)

    def exhaust_check(self):
        self.assertEqual(self.go("run", "w1"), 0, self.errors.getvalue())
        for _ in range(3):
            self.assertEqual(self.go("synthesize", "w1", "--check", "true",
                                     check=lambda ws: 7), 1)
        self.assertEqual(self.exhausted_counters(3), ["attempts-check"])

    def exhaust_synthesizer(self, limit=2):
        for _ in range(limit):  # nothing is approved, so no check runs
            self.assertEqual(self.go("synthesize", "w1", "--check", "true",
                                     synthesizer=lambda ws: 7), 1)
        self.assertEqual(self.exhausted_counters(limit), ["attempts-synthesizer"])

    def check_linked_recovery(self, exhaust, limit):
        self.approved("--attempt-limit", str(limit))
        exhaust()
        kept = self.counters()
        renew = ("--renews", "w1", "--reason", "fixed the failing role")
        self.newer("w3")
        self.assert_refused("approve", "w3", "--yes")
        self.newer("w3", branch="t")  # the branches w1 used
        for task in self.manifest()["tasks"]:
            self.git("branch", "-D", task["branch"])
        self.assert_refused("approve", "w3", "--yes", *renew, needle="did not use")
        self.newer("w3")
        self.assertEqual(self.go("approve", "w3", "--yes", *renew), 0, self.errors.getvalue())
        self.assertEqual(self.go("run", "w3"), 0, self.errors.getvalue())
        self.assertEqual(self.go("synthesize", "w3", "--check", "true"), 0,
                         self.errors.getvalue())
        self.assertEqual(self.counters(), kept)

    def test_check_exhaustion_needs_a_linked_wave(self):
        self.check_linked_recovery(self.exhaust_check, 3)

    def test_synthesizer_exhaustion_needs_a_linked_wave(self):
        self.check_linked_recovery(self.exhaust_synthesizer, 2)

    def test_exhaustion_after_approval_stops_the_other_wave(self):
        self.approved("--attempt-limit", "2")
        self.newer("w3")
        self.assertEqual(self.go("approve", "w3", "--yes"), 0, self.errors.getvalue())
        self.exhaust_synthesizer()
        self.assert_refused("work", "w3")
        self.assert_refused("synthesize", "w3", "--check", "true")
        self.assert_refused("run", "w3", "--rounds", "50")
        self.assertEqual(self.output.getvalue().count(": workers"), 1)
        self.assertEqual(self.counters("w3"), {})
        self.assertEqual(self.go("approve", "w3", "--yes", "--renews", "w1",
                                 "--reason", "continue"), 0, self.errors.getvalue())
        self.assertEqual(self.go("work", "w3"), 0, self.errors.getvalue())

    def test_exhaustion_follows_tasks_not_unrelated_work(self):
        self.approved("--attempt-limit", "2")
        self.exhaust_synthesizer()
        self.newer("w3", ids=("P2-T7", "P2-T8"))
        self.assertEqual(self.go("approve", "w3", "--yes"), 0, self.errors.getvalue())

    RENEW = ("--renews", "w1", "--reason", "retry after controller crash")

    def lose(self, task, role="worker", wave="w1"):
        """Leave the record a controller crash leaves behind a charged execution."""
        store = agent_fleet.Wave(self.repo, wave).store
        fleet_retry.reserve(store, [(fleet_retry.counter(role, task), "lost", "d")], 3)
        store.write("execution-lost", {"task": task, "role": role, "status": "starting"})

    def collect(self, wave="w1"):
        """Stand in for the owner's trusted proof that the execution is over."""
        store = agent_fleet.Wave(self.repo, wave).store
        store.write("execution-lost", {**store.read("execution-lost"), "status": "collected"})

    def lost_status(self, wave="w1"):
        return agent_fleet.Wave(self.repo, wave).store.read("execution-lost")["status"]

    def check_unknown_refuses_approval(self, task, role):
        self.approved()
        self.lose(task, role)
        kept = self.counters()
        self.newer("w3")
        for renewal in ((), self.RENEW):
            with self.subTest(renewal=renewal):
                self.assert_refused("approve", "w3", "--yes", *renewal,
                                    needle="not proved over")
        self.assertEqual((self.counters(), self.lost_status()), (kept, "starting"))
        self.collect()
        self.assertEqual(self.go("approve", "w3", "--yes", *self.RENEW), 0,
                         self.errors.getvalue())
        self.assertEqual(self.go("run", "w3"), 0, self.errors.getvalue())
        self.assertEqual(self.counters(), kept)

    def test_an_unknown_task_execution_blocks_a_new_approval(self):
        self.check_unknown_refuses_approval("P2-T2", "worker")

    def test_an_unknown_wave_execution_blocks_a_new_approval(self):
        self.check_unknown_refuses_approval("", "check")

    def check_unknown_after_approval(self, task, role, renewal):
        self.approved()
        self.newer("w3")
        self.assertEqual(self.go("approve", "w3", "--yes", *renewal), 0,
                         self.errors.getvalue())
        self.lose(task, role)
        self.assert_refused("work", "w3", "--task", task or "P2-T2", needle="not proved over")
        self.assert_refused("run", "w3", "--rounds", "1000", "--task", task or "P2-T2",
                            needle="not proved over")
        self.assertEqual(self.output.getvalue().count(": workers"), 1)
        self.assert_refused("synthesize", "w3", "--check", "true", needle="not proved over")
        self.assertEqual((self.counters("w3"), self.lost_status()), ({}, "starting"))
        self.collect()
        self.assertEqual(self.go("run", "w3"), 0, self.errors.getvalue())

    def test_a_task_unknown_after_a_linked_approval_stops_execution(self):
        self.check_unknown_after_approval("P2-T2", "worker", self.RENEW)

    def test_a_task_unknown_after_an_unlinked_approval_stops_execution(self):
        self.check_unknown_after_approval("P2-T2", "worker", ())

    def test_a_wave_unknown_after_an_unlinked_approval_stops_execution(self):
        self.check_unknown_after_approval("", "synthesizer", ())

    def test_an_unknown_follows_indirect_lineage(self):
        self.approved()
        self.newer("w3", ids=("P2-T7", "P2-T8"))
        self.assertEqual(self.go("approve", "w3", "--yes", *self.RENEW), 0,
                         self.errors.getvalue())
        self.lose("", "check")
        self.newer("w4", branch="later", ids=("P2-T9", "P2-T10"))
        indirect = ("approve", "w4", "--yes", "--renews", "w3", "--reason", "again")
        self.assert_refused(*indirect, needle="'w1' has an execution")
        self.assert_refused("work", "w3", needle="not proved over")
        self.collect()
        self.assertEqual(self.go(*indirect), 0, self.errors.getvalue())

    def test_an_unknown_planner_blocks_planning_the_same_goal(self):
        def broken(ws):
            return 7

        self.assertEqual(self.go("plan", "w1", "--goal", "g", planner=broken), 1)
        self.lose("", "planner")
        self.assert_refused("plan", "w3", "--goal", "g", needle="not proved over")
        self.assert_refused("plan", "w4", "--goal", "other", "--renews", "w1",
                            "--reason", "r", needle="not proved over")
        self.assertEqual(self.counters("w3"), {})
        self.collect()
        self.assertEqual(self.go("plan", "w3", "--goal", "g", planner=broken), 1)
        self.assertEqual(self.backend.preflights, ["planner"])

    def test_an_unproved_termination_blocks_the_next_wave(self):
        self.approved()
        with mock.patch.object(fleet_fake.Execution, "terminate", lambda *a: False):
            self.assertEqual(self.go("work", "w1", "--task", "P2-T2"), 1)
        self.newer("w3")
        self.assert_refused("approve", "w3", "--yes", *self.RENEW, needle="not proved over")

    def executions(self, wave="w1"):
        store = agent_fleet.Wave(self.repo, wave).store
        return [store.read(name) for name in store.names("execution-")]

    def test_an_execution_that_never_started_does_not_block(self):
        self.approved()
        backend = Counting()
        backend.preflight = mock.Mock(side_effect=OSError("daemon down"))
        self.assertEqual(self.main("work", "w1", "--task", "P2-T2", backend=backend), 1)
        self.assertEqual([(e["status"], e["outcome"]) for e in self.executions()],
                         [("collected", "not started")])
        self.newer("w3")
        self.assertEqual(self.go("approve", "w3", "--yes"), 0, self.errors.getvalue())
        self.assertEqual(self.go("work", "w3", "--task", "P2-T2"), 0, self.errors.getvalue())

    def test_cancelling_a_queued_execution_leaves_nothing_unknown(self):
        self.approved()
        self.assertEqual(self.go("work", "w1", "--task", "P2-T1"), 0)

        def interrupted(ws):
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(0.5)

        # both lenses are claimed together; with one slot the second only queues
        self.assertEqual(self.go("review", "w1", "--task", "P2-T1", "--jobs", "1",
                                 reviewer=interrupted), 128 + signal.SIGTERM)
        self.assertEqual(len(self.backend.specs), 1)
        reviews = [e for e in self.executions() if e["role"] == "reviewer"]
        self.assertEqual([e["status"] for e in reviews], ["collected"] * 2)
        self.assertIn("not started", [e["outcome"] for e in reviews])

    def test_the_claim_is_recorded_before_preflight(self):
        self.approved()
        seen = []

        def preflight(role, limit):
            seen.append([e["status"] for e in self.executions()])
            return fleet_fake.sandbox.policy(role)

        backend = Counting()
        backend.preflight = preflight
        self.assertEqual(self.main("work", "w1", "--task", "P2-T2", backend=backend), 0)
        self.assertEqual(seen, [["reserved"]])

    def test_two_waves_cannot_claim_one_task_at_once(self):
        self.approved()
        self.newer("w3")
        self.assertEqual(self.go("approve", "w3", "--yes"), 0, self.errors.getvalue())
        real = agent_fleet.check_collected
        claimed, refused = [], []

        def slow(*args):
            real(*args)
            time.sleep(0.3)  # widen the window an unlocked claim would hit

        def claim(name):
            wave = agent_fleet.Wave(self.repo, name)
            wave.supervisor = agent_fleet.fleet_process.Supervisor(wave.store, 1, 10)
            spec = agent_fleet.make_spec("worker", "P2-T2", "p", {}, None)
            try:
                agent_fleet.reserve(wave, 3, spec)
                claimed.append(name)
            except agent_fleet.FleetError:
                refused.append(name)

        with mock.patch.object(agent_fleet, "check_collected", slow):
            threads = [threading.Thread(target=claim, args=(n,)) for n in ("w1", "w3")]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual((len(claimed), len(refused)), (1, 1))

    def test_a_planner_exhausted_while_waiting_needs_a_linked_wave(self):
        def broken(ws):
            return 7

        real = agent_fleet.lineage_lock
        first, second = Counting(planner=broken), Counting(planner=broken)
        done = []

        def interleave(wave):
            if wave.name == "w3" and not done:  # set up, about to take the lock
                done.append(True)
                mine = self.output, self.errors
                self.assertEqual(self.main("plan", "w1", "--goal", "same",
                                           "--attempt-limit", "1", backend=first), 1)
                self.output, self.errors = mine
            return real(wave)

        with mock.patch.object(agent_fleet, "lineage_lock", interleave):
            self.assertEqual(self.main("plan", "w3", "--goal", "same",
                                       "--attempt-limit", "1", backend=second), 1)
        self.assertIn("--renews w1", self.errors.getvalue())
        self.assertEqual((first.preflights, second.preflights), (["planner"], []))
        self.assertEqual((self.used("planner"), self.used("planner", wave="w3")), (1, 0))
        self.assertEqual(self.executions("w3"), [])
        self.assertEqual(self.go("plan", "w3", "--goal", "same", "--attempt-limit", "1",
                                 "--renews", "w1", "--reason", "planner fixed",
                                 planner=broken), 1)
        self.assertEqual(self.backend.preflights, ["planner"])
        self.assertEqual((self.used("planner"), self.used("planner", wave="w3")), (1, 1))

    def link(self, wave):
        record = agent_fleet.Wave(self.repo, wave).store.read("renewal")
        return record and record["wave"]

    def approvals(self, wave):
        store = agent_fleet.Wave(self.repo, wave).store
        return {name: store.read(name) for name in store.names("approval-")}

    def renew(self, name, prior):
        return self.go("approve", name, "--yes", "--renews", prior, "--reason", "r")

    def three_waves(self):
        self.approved()
        for name, branch, first in (("w3", "new", 7), ("w4", "later", 9)):
            self.newer(name, branch=branch, ids=(f"P2-T{first}", f"P2-T{first + 1}"))
            self.assertEqual(self.go("approve", name, "--yes"), 0, self.errors.getvalue())

    def assert_no_cycle(self, *names):
        for name in names:
            agent_fleet.linked_waves(agent_fleet.Wave(self.repo, name))

    def together(self, *calls):
        """Run controller calls at once, holding open the window before a link lands."""
        real = agent_fleet.record_renewal
        errors = []

        def slow(wave, args):
            time.sleep(0.5)
            real(wave, args)

        def approve(name, prior):
            args = argparse.Namespace(base="main", yes=True, attempt_limit=None,
                                      renews=prior, reason="join prior work")
            try:
                agent_fleet.cmd_approve(agent_fleet.Wave(self.repo, name), args)
            except agent_fleet.FleetError as error:
                errors.append(str(error))

        with mock.patch.object(agent_fleet, "record_renewal", slow), \
                contextlib.redirect_stdout(io.StringIO()):
            threads = [threading.Thread(target=approve, args=call) for call in calls]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=60)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        return errors

    def test_concurrent_opposite_links_cannot_form_a_cycle(self):
        self.approved()
        self.newer("w3")
        self.assertEqual(self.go("approve", "w3", "--yes"), 0, self.errors.getvalue())
        before = self.approvals("w1"), self.approvals("w3"), self.refs()
        errors = self.together(("w1", "w3"), ("w3", "w1"))
        self.assertEqual(len(errors), 1, errors)
        self.assertIn("own predecessor", errors[0])
        self.assertEqual(sorted([self.link("w1"), self.link("w3")], key=str),
                         sorted([None, "w3" if self.link("w1") else "w1"], key=str))
        self.assert_no_cycle("w1", "w3")
        self.assertEqual((self.approvals("w1"), self.approvals("w3"), self.refs()), before)
        self.assertEqual(self.go("work", "w1", "--task", "P2-T2"), 0, self.errors.getvalue())

    def test_a_longer_cycle_is_refused_before_it_is_written(self):
        self.three_waves()
        self.assertEqual(self.renew("w1", "w3"), 0, self.errors.getvalue())
        self.assertEqual(self.renew("w3", "w4"), 0, self.errors.getvalue())
        self.assertEqual(self.renew("w4", "w1"), 1)
        self.assertIn("own predecessor", self.errors.getvalue())
        self.assertEqual([self.link(n) for n in ("w1", "w3", "w4")], ["w3", "w4", None])
        self.assertEqual(self.renew("w3", "w1"), 1)  # an existing link is immutable
        self.assertEqual(self.link("w3"), "w4")

    def test_concurrent_links_cannot_close_a_longer_cycle(self):
        self.three_waves()
        self.assertEqual(self.renew("w1", "w3"), 0, self.errors.getvalue())
        errors = self.together(("w3", "w4"), ("w4", "w1"))
        self.assertEqual(len(errors), 1, errors)
        self.assertEqual(self.link("w1"), "w3")
        self.assertEqual([self.link("w3"), self.link("w4")].count(None), 1)
        self.assert_no_cycle("w1", "w3", "w4")

    def test_planning_cannot_close_a_cycle(self):
        def broken(ws):
            return 7

        self.approved()
        self.assertEqual(self.go("plan", "w3", "--goal", "g", planner=broken), 1)
        self.assertEqual(self.renew("w1", "w3"), 0, self.errors.getvalue())
        self.assertEqual(self.go("plan", "w3", "--goal", "g", "--renews", "w1",
                                 "--reason", "r", planner=broken), 1)
        self.assertIn("own predecessor", self.errors.getvalue())
        self.assertEqual((self.backend.preflights, self.link("w3")), ([], None))
        self.assertEqual(self.used("planner", wave="w3"), 1)

    CHILD = """import sys
from unittest import mock
sys.path[:0] = sys.argv[1:4]
from test_fleet_retry import Counting
import agent_fleet
real = agent_fleet.lineage_lock
def marked(wave):
    print("WAITING", flush=True)
    return real(wave)
backend = Counting()
with mock.patch.object(agent_fleet, "lineage_lock", marked):
    code = agent_fleet.main([*sys.argv[4:], "--base", "main"], backend=backend)
print("PREFLIGHTS", len(backend.preflights), "SPECS", len(backend.specs))
sys.exit(code)
"""

    def cancelled_while_locked(self, number, *argv):
        """Signal an owned controller process that is waiting for the held lock."""
        paths = [str(HERE), str(HERE.parent), str(HERE.parent / "lib")]
        process = None
        try:
            with agent_fleet.lineage_lock(agent_fleet.Wave(self.repo, "w1")):
                process = subprocess.Popen(
                    [sys.executable, "-I", "-c", self.CHILD, *paths, *argv], cwd=self.repo,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                self.assertTrue(select.select([process.stdout], [], [], 30)[0])
                seen = process.stdout.readline()
                while seen and seen.strip() != "WAITING":
                    seen = process.stdout.readline()
                self.assertEqual(seen.strip(), "WAITING")
                time.sleep(0.2)
                self.assertIsNone(process.poll())  # it is really waiting
                process.send_signal(number)
                # it must finish while this process still holds the lock
                output, errors = process.communicate(timeout=20)
            self.assertEqual(process.returncode, 128 + number, errors)
            self.assertIn("PREFLIGHTS 0 SPECS 0", output)
        finally:
            if process and process.poll() is None:
                process.kill()
                process.communicate(timeout=10)

    def test_a_signal_ends_the_lock_wait_without_charging(self):
        self.approved()
        for number in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(number.name):
                self.cancelled_while_locked(number, "work", "w1", "--task", "P2-T2")
                self.assertEqual(self.counters(), {})
                self.assertEqual(self.executions(), [])
                self.cancelled_while_locked(number, "plan", "w3", "--goal", "g")
                self.assertEqual(self.counters("w3"), {})
                self.assertIsNone(agent_fleet.Wave(self.repo, "w3").store.read("intent"))

    def test_the_lock_wait_is_bounded(self):
        self.approved()
        with mock.patch.object(agent_fleet, "LINEAGE_WAIT_SECONDS", 0.3):
            holder = fleet_state.Store(self.repo.parent / "repo-fleet")
            with holder.lock("lineage"):
                for argv in (("work", "w1", "--task", "P2-T2"), ("approve", "w1", "--yes")):
                    started = time.monotonic()
                    self.assert_refused(*argv, needle="not free")
                    # far above the 0.3s bound, far below a bound that was ignored
                    self.assertLess(time.monotonic() - started, 8, argv)
        self.assertEqual((self.counters(), self.executions()), ({}, []))
        self.assertEqual(self.go("work", "w1", "--task", "P2-T2"), 0, self.errors.getvalue())

    def test_cancellation_is_rechecked_after_the_lineage_check(self):
        self.approved()
        real = agent_fleet.lineage

        def interrupted(*args):
            real(*args)
            os.kill(os.getpid(), signal.SIGTERM)
            time.sleep(0.2)

        with mock.patch.object(agent_fleet, "lineage", interrupted):
            self.assertEqual(self.go("work", "w1", "--task", "P2-T2"), 128 + signal.SIGTERM)
        self.assertEqual((self.backend.preflights, self.counters()), ([], {}))

    def broken_plan(self, name, prior=None):
        renewal = ("--renews", prior, "--reason", "r") if prior else ()
        return self.go("plan", name, "--goal", "g", *renewal, planner=lambda ws: 7)

    def assert_edge_refused(self, name, prior, needle="own predecessor"):
        links = {n: self.link(n) for n in ("w1", "w3", "w4")}
        self.assertEqual(self.broken_plan(name, prior), 1)
        self.assertIn(needle, self.errors.getvalue())
        self.assertEqual(self.backend.preflights, [])
        self.assertEqual({n: self.link(n) for n in links}, links)

    def test_planning_refuses_a_direct_or_longer_cycle(self):
        self.approved()
        self.assertEqual(self.broken_plan("w3"), 1)
        self.assertEqual(self.broken_plan("w4"), 1)
        self.assertEqual(self.renew("w1", "w3"), 0, self.errors.getvalue())
        self.assert_edge_refused("w3", "w1")
        self.broken_plan("w3", "w4")
        self.assertEqual(self.link("w3"), "w4")
        self.assert_edge_refused("w4", "w1")

    def test_a_concurrent_plan_and_approval_cannot_form_a_cycle(self):
        self.approved()
        self.assertEqual(self.broken_plan("w3"), 1)
        real, errors = agent_fleet.record_renewal, []

        def slow(wave, args):
            time.sleep(0.5)
            real(wave, args)

        def call(command, name, prior):
            args = argparse.Namespace(base="main", yes=True, attempt_limit=None, goal="g",
                                      width=3, renews=prior, reason="r")
            wave = agent_fleet.Wave(self.repo, name, Counting(planner=lambda ws: 7))
            wave.supervisor = agent_fleet.fleet_process.Supervisor(wave.store, 1, 30)
            try:
                command(wave, args)
            except agent_fleet.FleetError as error:
                errors.append(str(error))

        with mock.patch.object(agent_fleet, "record_renewal", slow), \
                contextlib.redirect_stdout(io.StringIO()):
            threads = [
                threading.Thread(target=call, args=(agent_fleet.cmd_plan, "w3", "w1")),
                threading.Thread(target=call, args=(agent_fleet.cmd_approve, "w1", "w3"))]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=60)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual([self.link("w1"), self.link("w3")].count(None), 1, errors)
        self.assertTrue(any("own predecessor" in error for error in errors), errors)
        self.assert_no_cycle("w1", "w3")

    def test_a_wave_cannot_be_named_twice_by_letter_case(self):
        self.approved()
        self.assertEqual(self.broken_plan("w3"), 1)
        self.assertEqual(self.go("approve", "w1", "--yes", "--renews", "W3",
                                 "--reason", "r"), 1)
        self.assertIn("not an earlier wave", self.errors.getvalue())
        self.assertIsNone(self.link("w1"))
        self.assertEqual(self.go("status", "W1"), 1)
        self.assertIn("letter case", self.errors.getvalue())

    def planner_wave(self, name, backend):
        wave = agent_fleet.Wave(self.repo, name, backend)
        wave.supervisor = agent_fleet.fleet_process.Supervisor(wave.store, 1, 30)
        return wave

    def planner_args(self, renews=None):
        return argparse.Namespace(base="main", yes=True, attempt_limit=None, goal="g",
                                  width=3, renews=renews, reason=renews and "r")

    def test_related_planners_cannot_overlap(self):
        """Hold w1 between planner setup and its charge while w3 tries the same goal."""
        entered, release = threading.Barrier(2), threading.Event()
        real = agent_fleet.claim
        backends = {name: Counting(planner=lambda ws: 7) for name in ("w1", "w3")}
        running, overlapped, errors = [], [], {}
        finish = threading.Event()

        def role(ws):
            overlapped.extend(running)
            running.append(ws.spec.execution_id)
            finish.wait(10)
            running.pop()
            return 7

        def paused(wave, limit, *specs):
            if wave.name == "w1":
                entered.wait(timeout=10)  # intent sealed, nothing charged yet
                release.wait(timeout=10)
            return real(wave, limit, *specs)

        def plan(name):
            backends[name].roles["planner"] = role
            try:
                agent_fleet.cmd_plan(self.planner_wave(name, backends[name]),
                                     self.planner_args())
            except agent_fleet.FleetError as error:
                errors[name] = str(error)

        with mock.patch.object(agent_fleet, "claim", paused), \
                contextlib.redirect_stdout(io.StringIO()):
            first = threading.Thread(target=plan, args=("w1",))
            second = threading.Thread(target=plan, args=("w3",))
            first.start()
            entered.wait(timeout=10)
            second.start()
            second.join(timeout=1)
            self.assertTrue(second.is_alive())  # it cannot pass w1's setup
            self.assertEqual(backends["w3"].preflights, [])
            release.set()
            second.join(timeout=20)  # refused while w1 is still running
            refused_while_running = dict(errors)
            finish.set()
            first.join(timeout=20)
        self.assertFalse(first.is_alive() or second.is_alive())
        self.assertIn("not proved over", refused_while_running["w3"])
        self.assertEqual(overlapped, [])
        self.assertEqual((backends["w3"].preflights, self.used("planner", wave="w3")), ([], 0))
        self.assertIsNone(agent_fleet.Wave(self.repo, "w3").store.read("intent"))

    def test_the_claim_exists_as_soon_as_the_planner_releases_the_lock(self):
        real = agent_fleet.lineage_lock
        second = Counting(planner=lambda ws: 7)
        seen = []

        @contextlib.contextmanager
        def watched(wave):
            with real(wave):
                yield
            if wave.name == "w1" and not seen:  # w1's first release, nothing started
                seen.append(True)
                mine = self.output, self.errors
                self.assertEqual(self.main("plan", "w3", "--goal", "g", backend=second), 1)
                seen.append(self.errors.getvalue())
                self.output, self.errors = mine

        with mock.patch.object(agent_fleet, "lineage_lock", watched):
            self.assertEqual(self.broken_plan("w1"), 1)
        self.assertIn("not proved over", seen[1])
        self.assertEqual((second.preflights, self.used("planner", wave="w3")), ([], 0))
        self.assertEqual(self.backend.preflights, ["planner"])

    def test_the_lock_is_free_during_preflight(self):
        holder = fleet_state.Store(self.repo.parent / "repo-fleet")
        backend = Counting(planner=lambda ws: 7)

        def preflight(role, limit):
            with holder.lock("lineage", wait=0):
                backend.preflights.append(role)
            return fleet_fake.sandbox.policy(role)

        backend.preflight = preflight
        self.assertEqual(self.main("plan", "w1", "--goal", "g", backend=backend), 1)
        self.assertEqual(backend.preflights, ["planner"])

    def crash_planning(self, at, *prior):
        """A simulated crash on the write of one record: locks drop, no cleanup."""
        real = fleet_state.Store.write

        def crash(store, name, record):
            if name.startswith(at):
                raise KeyboardInterrupt(name)
            return real(store, name, record)

        with mock.patch.object(fleet_state.Store, "write", crash), \
                mock.patch.object(fleet_process.Supervisor, "abandon", lambda *a: None), \
                self.assertRaises(KeyboardInterrupt):
            self.main("plan", "w1", "--goal", "g", "--attempt-limit", "2", *prior,
                      backend=Counting())

    def test_a_crash_during_planner_setup_cannot_skip_the_claim(self):
        cases = {"intent": 0, "plan-intent": 0, "renewal": 0, "attempts-planner": 0,
                 "execution-": 1}  # record whose write dies -> attempts already charged
        for at, charged in cases.items():
            with self.subTest(at):
                self.reset()
                prior = ()
                if at == "renewal":
                    self.assertEqual(self.broken_plan("w0"), 1)
                    prior = ("--renews", "w0", "--reason", "r")
                self.crash_planning(at, *prior)
                self.assertEqual(self.used("planner"), charged)
                self.assertEqual(self.executions(), [])
                # a related wave may go first: w1 started nothing
                self.assertEqual(self.broken_plan("w3"), 1)
                self.assertEqual(self.backend.preflights, ["planner"])
                self.lose("", "planner", wave="w3")
                before = self.used("planner")
                # resuming w1 goes through the claim again and sees w3
                self.assertEqual(self.go("plan", "w1", "--goal", "g", "--attempt-limit", "2",
                                         *prior), 1)
                self.assertIn("not proved over", self.errors.getvalue())
                self.assertEqual((self.backend.preflights, self.used("planner")), ([], before))
                self.collect("w3")
                self.assertEqual(self.go("plan", "w1", "--goal", "g", "--attempt-limit", "2",
                                         *prior, planner=lambda ws: 7), 1)
                self.assertEqual(self.backend.preflights, ["planner"])
                self.assertEqual(self.used("planner"), charged + 1)

    LOCK_CHILD = """import sys
sys.path[:0] = sys.argv[1:4]
from test_fleet_retry import Counting
import agent_fleet
import fleet_state
target, argv = sys.argv[4], sys.argv[5:]
real = fleet_state.Store.lock
def marked(store, name="wave", *args, **kwargs):
    if name == target:
        print("WAITING", flush=True)
    return real(store, name, *args, **kwargs)
fleet_state.Store.lock = marked
backend = Counting()
code = 1
try:
    code = agent_fleet.main([*argv, "--base", "main"], backend=backend)
finally:
    print("PREFLIGHTS", len(backend.preflights), "SPECS", len(backend.specs), flush=True)
sys.exit(code)
"""

    def journals(self):
        fleet = self.repo.parent / "repo-fleet"
        return {str(p.relative_to(fleet)): p.read_bytes() for p in fleet.rglob("*.json")}

    def cancel_waiting_child(self, lock, number, *argv):
        """Signal an owned controller while it waits on a lock this process holds."""
        paths = [str(HERE), str(HERE.parent), str(HERE.parent / "lib")]
        process = None
        before = self.journals(), self.refs()
        try:
            with agent_fleet.Wave(self.repo, "w1").store.lock(lock):
                process = subprocess.Popen(
                    [sys.executable, "-I", "-c", self.LOCK_CHILD, *paths, lock, *argv],
                    cwd=self.repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                self.assertTrue(select.select([process.stdout], [], [], 30)[0])
                seen = process.stdout.readline()
                while seen and seen.strip() != "WAITING":
                    seen = process.stdout.readline()
                self.assertEqual(seen.strip(), "WAITING")
                time.sleep(0.2)
                self.assertIsNone(process.poll())  # it is really waiting
                process.send_signal(number)
                output, errors = process.communicate(timeout=15)  # still held
            self.assertEqual((self.journals(), self.refs()), before)
            return process.returncode, output, errors
        finally:
            if process and process.poll() is None:
                process.kill()
                process.communicate(timeout=10)

    def test_a_signal_ends_a_run_or_state_lock_wait(self):
        self.approved()
        cases = [("run", ("work", "w1", "--task", "P2-T2")),
                 ("state", ("work", "w1", "--task", "P2-T2")),
                 ("run", ("review", "w1"))]
        for lock, argv in cases:
            for number in (signal.SIGINT, signal.SIGTERM):
                with self.subTest(lock=lock, argv=argv, signal=number.name):
                    code, output, errors = self.cancel_waiting_child(lock, number, *argv)
                    self.assertEqual(code, 128 + number, errors)
                    self.assertIn("PREFLIGHTS 0 SPECS 0", output)

    def test_a_signal_ends_a_planners_state_lock_wait(self):
        for number in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(number.name):
                code, output, errors = self.cancel_waiting_child(
                    "state", number, "plan", "w1", "--goal", "g")
                self.assertEqual(code, 128 + number, errors)
                self.assertIn("PREFLIGHTS 0 SPECS 0", output)

    def test_a_signal_ends_an_approval_lock_wait(self):
        self.seed_plan()
        for number in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(number.name):
                # approve keeps the default signal handling, so its prompt stays
                # interruptible: the process ends by the signal itself
                code, _, errors = self.cancel_waiting_child(
                    "wave", number, "approve", "w1", "--yes")
                self.assertEqual(code, -number, errors)

    def test_every_lock_wait_is_bounded(self):
        self.approved()
        store = agent_fleet.Wave(self.repo, "w1").store
        with mock.patch.object(fleet_state, "LOCK_WAIT_SECONDS", 0.3):
            for lock, argv in (("run", ("work", "w1", "--task", "P2-T2")),
                               ("state", ("work", "w1", "--task", "P2-T2")),
                               ("state", ("status", "w1")),
                               ("wave", ("approve", "w1", "--yes"))):
                with self.subTest(lock=lock, argv=argv), store.lock(lock):
                    before = self.journals(), self.refs()
                    started = time.monotonic()
                    self.assert_refused(*argv, needle=f"the {lock} lock was not free")
                    self.assertLess(time.monotonic() - started, 8)
                    self.assertEqual((self.journals(), self.refs()), before)
        self.assertEqual(self.go("work", "w1", "--task", "P2-T2"), 0, self.errors.getvalue())

    def test_a_signal_while_publishing_waits_leaves_the_journal_intact(self):
        self.approved()
        store = agent_fleet.Wave(self.repo, "w1").store
        held = store.lock("state")
        timers = []

        def hold(ws):
            fleet_fake.worker(ws)
            held.__enter__()  # publication will have to wait for this
            timers.append(threading.Timer(0.5, os.kill, (os.getpid(), signal.SIGTERM)))
            timers[0].start()

        tip = self.ref("phase-2/t2")
        try:
            started = time.monotonic()
            self.assertEqual(self.go("work", "w1", "--task", "P2-T2", worker=hold),
                             128 + signal.SIGTERM, self.errors.getvalue())
            self.assertLess(time.monotonic() - started, 15)
        finally:
            for timer in timers:
                timer.join()
                held.__exit__(None, None, None)
        record = store.read("task-P2-T2")
        self.assertEqual((record["state"], record["tip"], "pending" in record),
                         ("PLANNED", tip, False))
        self.assertEqual(self.ref("phase-2/t2"), tip)
        self.assertEqual(self.used("worker", "P2-T2"), 1)  # no refund

    def test_renewal_needs_a_reason_and_a_real_wave(self):
        self.seed_plan()
        with self.assertRaises(SystemExit):
            self.main("approve", "w1", "--yes", "--renews", "w0")
        self.assertEqual(self.go("approve", "w1", "--yes", "--renews", "w0",
                                 "--reason", "r"), 1)
        self.assertIn("not an earlier wave", self.errors.getvalue())


if __name__ == "__main__":
    unittest.main()
