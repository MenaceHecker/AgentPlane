"""Cancellation, deadlines, failed collection, exit codes and the job limit.

The process-backed execution here is a test double using processes this file
owns. It exercises the controller's bookkeeping only; containing hostile
descendants is a Stage B sandbox guarantee.
"""

import os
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
import fleet_sandbox  # noqa: E402
import fleet_state  # noqa: E402
from fleet_repo import FleetRepo  # noqa: E402

# Leader that starts one child ignoring SIGTERM; argv: pidfile, mode, sentinel fd.
LEADER = """
import os, signal, subprocess, sys, time
pidfile, mode, fd = sys.argv[1], sys.argv[2], int(sys.argv[3])
code = "import signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print(flush=True); time.sleep(60)"
child = subprocess.Popen([sys.executable, "-c", code], pass_fds=[fd],
                         start_new_session=(mode == "setsid"), stdout=subprocess.PIPE)
child.stdout.readline()
if mode == "double":
    # An intermediate starts a detached grandchild and exits, orphaning it.
    child.kill()
    child.wait()
    middle = ("import subprocess,sys; p = subprocess.Popen([sys.executable, '-c', sys.argv[1]], "
              "pass_fds=[int(sys.argv[2])], start_new_session=True, stdout=subprocess.PIPE); "
              "p.stdout.readline(); print(p.pid)")
    pid = subprocess.check_output([sys.executable, "-c", middle, code, str(fd)], pass_fds=[fd])
    open(pidfile, "w").write(pid.decode().strip())
    time.sleep(60)
open(pidfile, "w").write(str(child.pid))
if mode != "exit":
    time.sleep(60)
"""


class ProcessExecution:
    """Collected only if the group is gone and every inherited sentinel closed."""

    def __init__(self, pidfile, mode):
        self.read, write = os.pipe()
        self.proc = subprocess.Popen(
            [sys.executable, "-c", LEADER, str(pidfile), mode, str(write)],
            pass_fds=[write], start_new_session=True)
        os.close(write)
        os.set_blocking(self.read, False)

    def wait(self, timeout):
        try:
            return self.proc.wait(timeout)
        except subprocess.TimeoutExpired:
            return None

    def _empty(self):
        self.proc.poll()
        try:
            os.killpg(self.proc.pid, 0)
            return False
        except ProcessLookupError:
            pass
        except PermissionError:
            return False
        try:
            return os.read(self.read, 1) == b""
        except BlockingIOError:
            return False

    def terminate(self, limit):
        for number in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(self.proc.pid, number)
            except (ProcessLookupError, PermissionError):
                pass
            end = time.monotonic() + 1
            while time.monotonic() < end:
                if self._empty():
                    os.close(self.read)
                    return True
                time.sleep(0.02)
        os.close(self.read)
        return False


class ProcessBackend:
    def __init__(self, pidfile, mode):
        self.pidfile, self.mode = pidfile, mode

    def preflight(self, role, limit):
        return fleet_sandbox.policy(role)

    def start(self, spec, limit):
        return ProcessExecution(self.pidfile, self.mode)


def terminate_self():
    """Signal this process and wait for delivery, which other threads make async."""
    os.kill(os.getpid(), signal.SIGTERM)
    time.sleep(0.2)


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def spec(identifier="e1"):
    return fleet_sandbox.RunSpec(identifier, "worker", "P2-T1", "", "", {},
                                 fleet_sandbox.GitState("h", (), ()))


class ProcessTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.pidfile = self.tmp / "pid"
        self.store = fleet_state.Store(self.tmp / "state")

    def child(self):
        return int(self.pidfile.read_text())

    def test_timeout_collects_a_term_ignoring_child(self):
        supervisor = fleet_process.Supervisor(self.store, 1, 1)
        code, export = supervisor.run(ProcessBackend(self.pidfile, "hang"), spec())
        self.assertEqual((code, export, supervisor.unresolved("P2-T1")), (124, None, []))
        self.assertFalse(alive(self.child()))

    def test_a_descendant_outside_the_group_is_retained_as_unknown(self):
        supervisor = fleet_process.Supervisor(self.store, 1, 1)
        with self.assertRaises(fleet_process.Uncollected):
            supervisor.run(ProcessBackend(self.pidfile, "setsid"), spec())
        pid = self.child()
        self.addCleanup(lambda: alive(pid) and os.kill(pid, signal.SIGKILL))
        self.assertEqual(supervisor.unresolved("P2-T1"), ["execution-e1"])

    def test_a_double_forked_descendant_is_retained_as_unknown(self):
        supervisor = fleet_process.Supervisor(self.store, 1, 2)
        with self.assertRaises(fleet_process.Uncollected):
            supervisor.run(ProcessBackend(self.pidfile, "double"), spec())
        pid = self.child()
        self.addCleanup(lambda: alive(pid) and os.kill(pid, signal.SIGKILL))
        self.assertTrue(alive(pid))
        self.assertEqual(supervisor.unresolved("P2-T1"), ["execution-e1"])

    def test_threads_see_a_signal_without_the_python_handler(self):
        with fleet_process.Supervisor(self.store, 1, 30) as supervisor:
            # Stand in for a main thread that has not yet run the handler.
            signal.signal(signal.SIGTERM, lambda number, frame: None)
            os.kill(os.getpid(), signal.SIGTERM)
            self.assertTrue(supervisor.stopping())

    def test_leader_exit_still_collects_the_child(self):
        supervisor = fleet_process.Supervisor(self.store, 1, 30)

        class Backend(ProcessBackend):
            def start(inner, spec_, limit):
                execution = ProcessExecution(inner.pidfile, "exit")
                execution.export = lambda limit: fleet_sandbox.Export({}, spec_.git)
                execution.dispose = lambda limit: None
                return execution

        code, _ = supervisor.run(Backend(self.pidfile, "exit"), spec())
        self.assertEqual(code, 0)
        self.assertFalse(alive(self.child()))

    def test_signals_cancel_before_waiting_and_leave_a_bystander(self):
        bystander = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(lambda: (bystander.kill(), bystander.wait()))
        for number in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(number):
                self.pidfile.unlink(missing_ok=True)

                def send():
                    while not (self.pidfile.exists() and self.pidfile.read_text()):
                        time.sleep(0.02)
                    os.kill(os.getpid(), number)

                sender = threading.Thread(target=send)
                sender.start()
                started = time.monotonic()
                with fleet_process.Supervisor(self.store, 1, 60) as supervisor:
                    with self.assertRaises(fleet_process.Cancelled):
                        supervisor.run(ProcessBackend(self.pidfile, "hang"),
                                       spec(f"e{number}"))
                sender.join()
                self.assertLess(time.monotonic() - started, 10)
                self.assertFalse(alive(self.child()))
                self.assertIsNone(bystander.poll())


class ControllerTests(FleetRepo):
    def approved_wave(self):
        self.seed_plan()
        self.assertEqual(self.go("approve", "w1", "--yes"), 0)

    def go(self, *argv, **roles):
        return self.main(*argv, backend=fleet_fake.Backend(**roles))

    def test_worker_failure_is_nonzero_and_publishes_nothing(self):
        self.approved_wave()
        before = self.ref("phase-2/t1")
        for code in (7, 124):
            self.assertEqual(self.go("work", "w1", worker=lambda ws, c=code: c), 1)
            self.assertEqual(self.ref("phase-2/t1"), before)
        self.go("status", "w1")
        self.assertIn("last worker exit 124", self.output.getvalue())

    def test_missing_output_crashed_reviewer_and_exhausted_rounds_are_nonzero(self):
        self.approved_wave()
        self.assertEqual(self.go("work", "w1", worker=lambda ws: 0), 1)
        self.reset()
        self.approved_wave()
        self.assertEqual(self.go("run", "w1", reviewer=lambda ws: 1), 1)
        self.assertEqual(self.go("run", "w1", "--rounds", "1", reviewer=lambda ws:
                                 fleet_fake.reviewer(ws, "CHANGES_REQUESTED")), 1)

    def test_failed_collection_blocks_the_task(self):
        self.approved_wave()

        class Stuck(fleet_fake.Backend):
            def start(self, spec_, limit):
                execution = super().start(spec_, limit)
                execution.terminate = lambda limit: False
                return execution

        self.assertEqual(self.main("work", "w1", "--task", "P2-T1", backend=Stuck()), 1)
        backend = fleet_fake.Backend()
        self.assertEqual(self.main("work", "w1", "--task", "P2-T1", backend=backend), 1)
        self.assertEqual(backend.specs, [])
        self.go("status", "w1")
        self.assertRegex(self.output.getvalue(), r"P2-T1 +UNKNOWN")

    def test_a_signal_at_any_step_publishes_nothing(self):
        for step in ("preflight", "start", "export"):
            for command in ("work", "plan"):
                with self.subTest(step=step, command=command):
                    self.reset()
                    if command == "work":
                        self.approved_wave()
                    self.signal_during(step, ["work", "w1", "--task", "P2-T2"]
                                       if command == "work" else ["plan", "w1", "--goal", "g"])

    def signal_during(self, step, argv):
        class Signalling(fleet_fake.Backend):
            def preflight(inner, role, limit):
                if step == "preflight":
                    os.kill(os.getpid(), signal.SIGTERM)
                return super().preflight(role, limit)

            def start(inner, spec_, limit):
                if step == "start":
                    os.kill(os.getpid(), signal.SIGTERM)
                execution = super().start(spec_, limit)
                if step == "export":
                    real = execution.export

                    def export(limit):
                        os.kill(os.getpid(), signal.SIGTERM)
                        return real(limit)

                    execution.export = export
                return execution

        refs = self.git("for-each-ref", "--format=%(refname) %(objectname)")
        self.assertEqual(self.main(*argv, backend=Signalling()), 128 + signal.SIGTERM)
        self.assertEqual(self.git("for-each-ref", "--format=%(refname) %(objectname)"), refs)

    def stalled(self, phase, cooperative, timeout="1"):
        """Run one worker whose backend stalls in `phase`; return the outcome."""
        class Stalling(fleet_fake.Backend):
            def stall(inner, name, limit):
                if name != phase:
                    return
                if not cooperative:
                    time.sleep(1.3)  # longer than --timeout and COLLECT_SECONDS
                    return
                if cooperative == "signal":
                    terminate_self()
                end = time.monotonic() + 30
                while time.monotonic() < end and not limit.expired():
                    time.sleep(0.01)
                limit.check()

            def preflight(inner, role, limit):
                inner.stall("preflight", limit)
                return super().preflight(role, limit)

            def start(inner, spec_, limit):
                inner.stall("start", limit)
                execution = super().start(spec_, limit)
                for name in ("terminate", "export", "dispose"):
                    real = getattr(execution, name)
                    setattr(execution, name, lambda limit, name=name, real=real: (
                        inner.stall(name, limit), real(limit))[1])
                if phase == "wait":
                    finish = execution.wait
                    execution.wait = lambda seconds: (time.sleep(1.3), finish(seconds))[1]
                return execution

        self.reset()
        self.approved_wave()
        refs, backend = self.all_refs(), Stalling()
        started = time.monotonic()
        with mock.patch.object(fleet_process, "COLLECT_SECONDS", 1):
            code = self.main("work", "w1", "--task", "P2-T2", "--timeout", timeout,
                             backend=backend)
        self.assertLess(time.monotonic() - started, 20)
        self.assertEqual(self.all_refs(), refs)
        self.go("status", "w1")
        return code, self.output.getvalue().split("P2-T2")[1].split()[0], backend

    def test_every_lifecycle_phase_is_bounded(self):
        # phase, stall honours the limit, state afterwards
        for phase, cooperative, state in (
                ("preflight", False, "PLANNED"), ("preflight", True, "PLANNED"),
                ("start", False, "PLANNED"), ("start", True, "UNKNOWN"),
                ("wait", False, "PLANNED"),
                ("terminate", False, "UNKNOWN"), ("terminate", True, "UNKNOWN"),
                ("export", False, "UNKNOWN"), ("export", True, "UNKNOWN"),
                ("dispose", False, "UNKNOWN"), ("dispose", True, "UNKNOWN")):
            with self.subTest(phase=phase, cooperative=cooperative):
                code, shown, backend = self.stalled(phase, cooperative)
                self.assertEqual((code, shown), (1, state), self.output.getvalue())
                if phase == "preflight":
                    self.assertEqual(backend.specs, [])

    def test_cancellation_interrupts_stalled_phases(self):
        for phase in ("preflight", "start", "export"):
            with self.subTest(phase):
                code = self.stalled(phase, "signal", timeout="60")[0]
                self.assertEqual(code, 128 + signal.SIGTERM, self.errors.getvalue())

    def test_a_signal_during_publication(self):
        real_commit, real_write = agent_fleet.write_commit, fleet_state.Store.write
        real_git = agent_fleet.git

        def commit(*args, **kwargs):
            made = real_commit(*args, **kwargs)
            terminate_self()
            return made

        def journal(before):
            def write(store, name, record):
                if "pending" not in record:
                    return real_write(store, name, record)
                if before:
                    terminate_self()
                written = real_write(store, name, record)
                if not before:
                    terminate_self()
                return written
            return write

        def update(cwd, *args, **kwargs):
            if args[0] == "update-ref":
                terminate_self()  # after the cutoff
            return real_git(cwd, *args, **kwargs)

        boundaries = {
            "commit": (agent_fleet, "write_commit", commit),
            "before journal": (fleet_state.Store, "write", journal(True)),
            "after journal": (fleet_state.Store, "write", journal(False)),
            "ref update": (agent_fleet, "git", update),
        }
        commands = {"plan": ["plan", "w1", "--goal", "g"],
                    "work": ["work", "w1", "--task", "P2-T2"],
                    "review": ["review", "w1", "--task", "P2-T2"],
                    "synthesize": ["synthesize", "w1", "--check", "true"]}
        for boundary, patch in boundaries.items():
            for command, argv in commands.items():
                if command == "plan" and "journal" in boundary:
                    continue  # the planner branch is created without a journal
                with self.subTest(boundary=boundary, command=command):
                    self.reset()
                    self.prepare(command)
                    refs = self.all_refs()
                    with mock.patch.object(*patch):
                        code = self.go(*argv)
                    self.assertEqual(code, 128 + signal.SIGTERM, self.errors.getvalue())
                    self.assertEqual(self.all_refs() != refs, boundary == "ref update")
                    if command != "plan":
                        self.go("status", "w1")
                        self.assertNotIn("MOVED", self.output.getvalue())
                    self.assertEqual(self.go(*argv), 1 if command == "plan"
                                     and boundary == "ref update" else 0,
                                     self.errors.getvalue())

    def prepare(self, command):
        if command == "plan":
            return
        self.approved_wave()
        if command == "review":
            self.assertEqual(self.go("work", "w1"), 0)
        if command == "synthesize":
            self.assertEqual(self.go("run", "w1"), 0)

    def all_refs(self):
        return self.git("for-each-ref", "--format=%(refname) %(objectname)")

    def test_run_exit_and_state_matrix(self):
        def once(role, failing, task="P2-T2", lens=None):
            seen = []

            def run(ws):
                if ws.spec.task == task and lens in (None, ws.spec.lens) and not seen:
                    seen.append(True)
                    return failing(ws)
                return role(ws)

            return run

        def silent(ws):
            return None  # exits 0 and returns nothing

        worker, reviewer = fleet_fake.worker, fleet_fake.reviewer
        requests = lambda ws: reviewer(ws, "CHANGES_REQUESTED")  # noqa: E731
        # name, roles, rounds, exit, final state of (P2-T1, P2-T2)
        matrix = [
            ("success", {}, 3, 0, ("APPROVED", "APPROVED")),
            ("transient worker exit", {"worker": once(worker, lambda ws: 7)}, 3, 1,
             ("APPROVED", "APPROVED")),
            ("transient worker 124", {"worker": once(worker, lambda ws: 124)}, 3, 1,
             ("APPROVED", "APPROVED")),
            ("one failed review lens",
             {"reviewer": once(reviewer, lambda ws: 7, "P2-T1", "security")}, 3, 1,
             ("APPROVED", "APPROVED")),
            ("transient missing verdict", {"reviewer": once(reviewer, silent)}, 3, 1,
             ("APPROVED", "APPROVED")),
            ("worker left nothing", {"worker": once(worker, silent)}, 3, 1,
             ("APPROVED", "INCOMPLETE")),
            ("persistent worker failure", {"worker": lambda ws: 7}, 2, 1,
             ("PLANNED", "PLANNED")),
            ("rounds exhausted", {"reviewer": requests}, 1, 1,
             ("CHANGES_REQUESTED", "CHANGES_REQUESTED")),
        ]
        for name, roles, rounds, code, states in matrix:
            with self.subTest(name):
                self.reset()
                self.approved_wave()
                self.assertEqual(self.go("run", "w1", "--rounds", str(rounds), **roles), code,
                                 self.errors.getvalue())
                self.assertEqual(self.go("status", "w1"), 0)
                shown = tuple(line.split()[1] for line in self.output.getvalue().splitlines())
                self.assertEqual(shown, states)

    def test_concurrent_status_cannot_disturb_a_publication(self):
        real = agent_fleet.git
        status = [sys.executable, str(HERE.parent / "agent_fleet.py"), "status", "w1",
                  "--base", "main"]
        for command in ("work", "review", "synthesize"):
            for moment in ("before", "after"):
                with self.subTest(command=command, moment=moment):
                    self.reset()
                    self.prepare(command)
                    argv = [command, "w1"] + (["--check", "true"] if command == "synthesize"
                                              else ["--task", "P2-T2"])
                    readers = []

                    def git(cwd, *args, **kwargs):
                        if args[0] != "update-ref":
                            return real(cwd, *args, **kwargs)
                        if moment == "after":
                            real(cwd, *args, **kwargs)
                        readers.append(subprocess.Popen(status, cwd=self.repo,
                                                        stdout=subprocess.DEVNULL))
                        if command != "synthesize":  # status does not read synthesis
                            with self.assertRaises(subprocess.TimeoutExpired):
                                readers[0].wait(3)
                        raise agent_fleet.FleetError("simulated crash")

                    with mock.patch.object(agent_fleet, "git", git):
                        self.assertEqual(self.go(*argv), 1)
                    self.assertEqual(readers[0].wait(30), 0)
                    self.assertEqual(self.go(*argv), 0, self.errors.getvalue())

    def test_a_killed_controller_leaves_the_task_unknown(self):
        self.approved_wave()
        wave = agent_fleet.Wave(self.repo, "w1")
        wave.store.write("execution-dead", {"task": "P2-T2", "role": "worker",
                                            "status": "starting"})
        backend = fleet_fake.Backend()
        self.assertEqual(self.main("work", "w1", "--task", "P2-T2", backend=backend), 1)
        self.assertEqual(backend.specs, [])

    def test_failure_outcomes_are_kept(self):
        self.approved_wave()
        self.assertEqual(self.go("work", "w1"), 0)
        self.assertEqual(self.go("review", "w1", "--task", "P2-T2", reviewer=lambda ws: 1), 1)
        self.go("status", "w1")
        self.assertIn("reviewer failed (exit 1)", self.output.getvalue())
        store = agent_fleet.Wave(self.repo, "w1").store
        outcomes = {store.read(n)["outcome"] for n in store.names("execution-")}
        self.assertEqual(outcomes, {"exit 0", "exit 1"})

    def test_jobs_counts_every_execution_including_both_lenses(self):
        self.approved_wave()
        lock, active, peak = threading.Lock(), [0], [0]

        def counted(role):
            def run(ws):
                with lock:
                    active[0] += 1
                    peak[0] = max(peak[0], active[0])
                time.sleep(0.05)
                with lock:
                    active[0] -= 1
                return role(ws)
            return run

        self.assertEqual(self.go("run", "w1", "--jobs", "1",
                                 worker=counted(fleet_fake.worker),
                                 reviewer=counted(fleet_fake.reviewer)), 0)
        self.assertEqual(peak[0], 1)

    def finished_wave(self):
        self.approved_wave()
        self.assertEqual(self.go("run", "w1"), 0)

    def synthesize(self, **roles):
        backend = fleet_fake.Backend(**roles)
        code = self.main("synthesize", "w1", "--check", "true", backend=backend)
        return code, backend.specs

    def test_identical_synthesis_is_a_noop_and_changed_inputs_run_again(self):
        self.finished_wave()
        self.assertEqual(self.synthesize()[0], 0)
        first = self.ref("agents/w1-synthesis")
        self.assertEqual(self.synthesize(), (0, []))
        self.assertEqual(self.ref("agents/w1-synthesis"), first)
        code = self.main("synthesize", "w1", "--check", "test -f pkg1/fixed",
                         backend=fleet_fake.Backend())
        self.assertEqual(code, 0)
        self.assertEqual(self.git("rev-list", "--count", "main..agents/w1-synthesis"), "2")

    def test_unrelated_synthesis_branch_is_not_adopted(self):
        self.finished_wave()
        self.git("branch", "agents/w1-synthesis", "main")
        self.assertEqual(self.synthesize(), (1, []))

    def test_a_task_branch_moving_during_synthesis_publishes_nothing(self):
        self.finished_wave()

        def moves(ws):
            fleet_fake.synthesizer(ws)
            self.commit_on("phase-2/t1", {"late.txt": "x"})

        self.assertEqual(self.synthesize(synthesizer=moves)[0], 1)
        self.assertEqual(self.ref("agents/w1-synthesis"), "")

    def test_crash_on_either_side_of_each_ref_update_resumes(self):
        for command in ("work", "review", "synthesize"):
            for moment in ("before", "after"):
                with self.subTest(command=command, moment=moment):
                    self.reset()
                    self.approved_wave()
                    if command != "work":
                        self.assertEqual(self.go("work", "w1"), 0)
                    if command == "synthesize":
                        self.assertEqual(self.go("run", "w1"), 0)
                    argv = [command, "w1"] + (["--check", "true"]
                                              if command == "synthesize" else ["--task", "P2-T2"])
                    self.crash_during(argv, moment)
                    self.assertEqual(self.go(*argv), 0, self.output.getvalue())

    def crash_during(self, argv, moment):
        real = agent_fleet.git

        def git(cwd, *args, **kwargs):
            if args[0] != "update-ref":
                return real(cwd, *args, **kwargs)
            if moment == "after":
                real(cwd, *args, **kwargs)
            raise agent_fleet.FleetError("simulated crash")

        with mock.patch.object(agent_fleet, "git", git):
            self.assertEqual(self.go(*argv), 1)


if __name__ == "__main__":
    unittest.main()
