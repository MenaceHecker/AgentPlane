"""Controls for the P2-T1-F3 profiling runner and scaling generator. Standard library only.

Run: python3 -B -I -m unittest discover -s agents/runs/P2-T1-F3 -p 'test_profile.py' -v

Every control uses temporary Git repos and harmless temporary subprocesses. No real secret or
scanner is involved. Each test names the way a broken runner would still look successful.
"""

import contextlib
import functools
import importlib.util
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, filename))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def load_json(path):
    with open(path) as f:
        return json.load(f)


P = load("agentplane_profile", "profile.py")
S = load("agentplane_scaling", "scaling.py")


def sh(cwd, *argv):
    subprocess.run(argv, cwd=cwd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def make_repo(root, name="repo"):
    repo = os.path.join(root, name)
    os.makedirs(os.path.join(repo, "scripts"))
    for rel, body in (("scripts/scan_secrets.py", "# scanner\n"), ("Makefile", "all:\n"), ("a.txt", "a\n"), ("dir/b.txt", "b\n")):
        p = os.path.join(repo, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(body)
    sh(repo, "git", "init", "-q")
    sh(repo, "git", "config", "user.email", "t@example.invalid")
    sh(repo, "git", "config", "user.name", "t")
    sh(repo, "git", "add", "-A")
    sh(repo, "git", "commit", "-q", "-m", "init")
    return repo


def pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def group_gone(pgid):
    """True when no non-zombie process remains in the group (uses the runner's own verified check)."""
    return P.group_state(pgid) == "absent"


def read_text(path):
    with open(path) as f:
        return f.read()


def wait_for(path, seconds=20):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if os.path.exists(path) and read_text(path).strip():
            return True
        time.sleep(0.02)
    return False


def kill_group_if_alive(pgid):
    """Test-owned cleanup: only ever a process group this test created."""
    if pgid:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = os.path.realpath(self._tmp.name)
        self.repo = make_repo(self.root)
        self.out = os.path.join(self.root, "evidence")
        self.addCleanup(self._tmp.cleanup)

    def run_stages(self, stages, repeats=1):
        return P.run_profile(self.repo, self.out, repeats, stages=stages, stage_timeout=30)


class StageVerdicts(Base):
    def test_all_success_is_ok_and_retains_every_stage(self):
        r = self.run_stages((("one", ("true",)), ("two", ("sh", "-c", "echo hi"))), repeats=2)
        self.assertTrue(r["ok"], r["failures"])
        self.assertEqual([s["name"] for run in r["runs"] for s in run["stages"]], ["one", "two", "one", "two"])
        for run in r["runs"]:
            for s in run["stages"]:
                self.assertEqual(s["exit"], 0)
                self.assertGreaterEqual(s["seconds"], 0)
                self.assertTrue(os.path.isfile(os.path.join(self.out, s["output_file"])))
        self.assertTrue(os.path.isfile(os.path.join(self.out, "results.json")))

    def test_nonzero_stage_amid_successes_fails_run_but_is_retained_and_later_stages_run(self):
        stages = (("ok1", ("true",)), ("bad", ("sh", "-c", "echo nope; sleep 0.2; exit 7")), ("ok2", ("sh", "-c", "echo after")))
        r = self.run_stages(stages)
        self.assertFalse(r["ok"])
        got = {s["name"]: s for s in r["runs"][0]["stages"]}
        self.assertEqual(got["bad"]["exit"], 7)
        self.assertGreaterEqual(got["bad"]["seconds"], 0.2)
        self.assertEqual(got["ok2"]["exit"], 0, "diagnosis of later stages is permitted")
        with open(os.path.join(self.out, got["bad"]["output_file"])) as f:
            self.assertIn("nope", f.read())
        self.assertTrue(any("exited 7" in x for x in r["failures"]))
        saved = load_json(os.path.join(self.out, "results.json"))
        self.assertFalse(saved["ok"])

    def test_missing_executable_is_a_failed_stage_not_a_success(self):
        r = self.run_stages((("missing", ("/nonexistent/agentplane-no-such-tool",)), ("ok", ("true",))))
        self.assertFalse(r["ok"])
        s = r["runs"][0]["stages"][0]
        self.assertIsNone(s["exit"])
        self.assertIn("cannot start", s["error"])
        self.assertEqual(r["runs"][0]["stages"][1]["exit"], 0)

    def test_stage_left_descendant_is_flagged_failed_and_collected(self):
        pidfile = os.path.join(self.root, "grandchild.pid")
        script = "sleep 60 & echo $! > %s; exit 0" % pidfile
        r = self.run_stages((("leaky", ("sh", "-c", script)),))
        self.assertFalse(r["ok"])
        self.assertTrue(r["runs"][0]["stages"][0]["leaked_descendants"])
        pid = int(open(pidfile).read())
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_private_temp_residue_fails_the_run_and_is_removed(self):
        r = self.run_stages((("residue", ("sh", "-c", 'mkdir "$TMPDIR/left-behind"')),))
        self.assertFalse(r["ok"])
        self.assertEqual(r["runs"][0]["stages"][0]["tmp_residue"], ["left-behind"])
        self.assertFalse([d for d in os.listdir(self.out) if d.startswith("profile-tmp-")], "private temp must be gone")

    def test_timeout_stops_the_stage_and_fails(self):
        r = P.run_profile(self.repo, self.out, 1, stages=(("slow", ("sleep", "30")),), stage_timeout=0.3)
        s = r["runs"][0]["stages"][0]
        self.assertFalse(r["ok"])
        self.assertTrue(s["timed_out"])
        self.assertLess(s["seconds"], 10)


class Interrupts(Base):
    def setUp(self):
        super().setUp()
        # A job started in the background inherits SIGINT as ignored, and Python then installs no
        # KeyboardInterrupt handler; make the controls independent of how the suite was launched.
        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, previous)

    def test_interrupt_collects_the_child_and_its_descendant(self):
        pidfile = os.path.join(self.root, "child.pids")
        script = "sleep 60 & echo $$ $! > %s; wait" % pidfile
        raw = os.path.join(self.root, "raw")

        def send():
            for _ in range(200):
                if os.path.exists(pidfile) and open(pidfile).read().strip().count(" ") == 1:
                    break
                time.sleep(0.02)
            os.kill(os.getpid(), signal.SIGINT)

        t = threading.Thread(target=send)
        t.start()
        try:
            with self.assertRaises(KeyboardInterrupt):
                P.run_stage(("sh", "-c", script), self.repo, dict(os.environ), raw, 60)
        finally:
            t.join()
        shell_pid, sleep_pid = (int(x) for x in open(pidfile).read().split())
        for pid in (shell_pid, sleep_pid):
            with self.assertRaises(ProcessLookupError, msg="pid %d must be collected" % pid):
                os.kill(pid, 0)

    def test_interrupt_in_run_profile_writes_partial_failed_results_and_cleans_temp(self):
        pidfile = os.path.join(self.root, "c.pid")

        def send():
            for _ in range(200):
                if os.path.exists(pidfile) and open(pidfile).read().strip():
                    break
                time.sleep(0.02)
            os.kill(os.getpid(), signal.SIGINT)

        t = threading.Thread(target=send)
        t.start()
        try:
            with self.assertRaises(KeyboardInterrupt):
                P.run_profile(self.repo, self.out, 1, stages=(("hang", ("sh", "-c", "echo $$ > %s; sleep 60" % pidfile)),), stage_timeout=60)
        finally:
            t.join()
        saved = load_json(os.path.join(self.out, "results.json"))
        self.assertFalse(saved["ok"])
        self.assertIn("interrupted", saved["status"])
        self.assertFalse([d for d in os.listdir(self.out) if d.startswith("profile-tmp-")])
        with self.assertRaises(ProcessLookupError):
            os.kill(int(open(pidfile).read()), 0)


class OwnershipBase(Base):
    def setUp(self):
        super().setUp()
        # Baseline handlers that do nothing: a signal that arrives when the runner under test is
        # broken (outside its gate) must fail a named test, not kill or abort the test runner itself.
        for sig in (signal.SIGINT, signal.SIGTERM):
            previous = signal.signal(sig, lambda *a: None)
            self.addCleanup(signal.signal, sig, previous)
        self.test_pgids = []
        self.addCleanup(lambda: [kill_group_if_alive(g) for g in self.test_pgids])


class SpawnBoundary(OwnershipBase):
    """A signal landing exactly between the child existing and the runner owning it."""

    def _run_with_signal_at_spawn(self, signum):
        orig = subprocess.Popen
        state = {"n": 0, "pid": None}

        def spawn(*a, **k):
            p = orig(*a, **k)
            state["n"] += 1
            if state["n"] == 1:
                state["pid"] = p.pid
                self.test_pgids.append(p.pid)
                os.kill(os.getpid(), signum)  # the handler runs HERE, before spawn() returns
            return p

        raw = os.path.join(self.root, "raw")
        with mock.patch.object(P.subprocess, "Popen", spawn):
            try:
                P.run_stage(("sleep", "60"), self.repo, dict(os.environ), raw, 60)
            except BaseException as e:  # the exception type is the assertion
                return state, e
        self.fail("no exception was delivered")

    def test_sigint_at_spawn_boundary_still_collects_the_child(self):
        state, exc = self._run_with_signal_at_spawn(signal.SIGINT)
        self.assertIsInstance(exc, KeyboardInterrupt)
        self.assertEqual(exc.collection["outcome"], "collected")
        self.assertTrue(group_gone(state["pid"]), "child created at the boundary must not survive")

    def test_sigterm_at_spawn_boundary_still_collects_the_child(self):
        state, exc = self._run_with_signal_at_spawn(signal.SIGTERM)
        self.assertIsInstance(exc, P.Interrupted)
        self.assertEqual(exc.signum, signal.SIGTERM)
        self.assertEqual(exc.collection["outcome"], "collected")
        self.assertTrue(group_gone(state["pid"]))

    def test_signal_during_private_state_setup_cleans_private_directories(self):
        real = P.inventory

        def inventory_then_sigterm(*a, **k):
            os.kill(os.getpid(), signal.SIGTERM)  # after the private dirs exist, before any stage
            return real(*a, **k)

        with mock.patch.object(P, "inventory", inventory_then_sigterm):
            with self.assertRaises(P.Interrupted):
                self.run_stages((("one", ("true",)),))
        self.assertFalse([d for d in os.listdir(self.out) if d.startswith("profile-tmp-")], "private temp must be removed")
        saved = load_json(os.path.join(self.out, "results.json"))
        self.assertFalse(saved["ok"])
        self.assertIn("interrupted", saved["status"])


class RepeatedAndRealSignals(OwnershipBase):
    def test_repeated_interrupts_during_collection_do_not_abandon_it(self):
        ready = os.path.join(self.root, "ready")
        raw = os.path.join(self.root, "raw")
        sent = []
        real_killpg = P._killpg

        def spying_killpg(pgid, sig):
            r = real_killpg(pgid, sig)
            if sig == signal.SIGTERM:
                sent.append(pgid)
            return r

        def helper():
            if not wait_for(ready):
                return
            os.kill(os.getpid(), signal.SIGTERM)  # first: delivered, starts collection
            deadline = time.monotonic() + 20
            while not sent and time.monotonic() < deadline:  # collection has sent TERM (child ignores it)
                time.sleep(0.01)
            os.kill(os.getpid(), signal.SIGINT)  # repeated while collection is waiting
            os.kill(os.getpid(), signal.SIGTERM)

        script = 'trap "" TERM; echo $$ > %s; while :; do sleep 1; done' % ready
        t = threading.Thread(target=helper)
        t.start()
        caught = None
        try:
            with mock.patch.object(P, "_killpg", spying_killpg), mock.patch.object(P, "TERM_GRACE_SECONDS", 0.6):
                try:
                    P.run_stage(("sh", "-c", script), self.repo, dict(os.environ), raw, 60)
                except BaseException as e:  # whatever escapes is the assertion, even a stray KeyboardInterrupt
                    caught = e
        finally:
            t.join()
        pgid = int(read_text(ready))
        self.test_pgids.append(pgid)
        self.assertIsInstance(caught, P.Interrupted, "the FIRST signal (SIGTERM) must be the one delivered")

        class _CM:  # keep the assertions below readable
            exception = caught
        cm = _CM
        self.assertEqual(cm.exception.collection["outcome"], "collected")
        self.assertTrue(group_gone(pgid))
        self.assertEqual(len(P._GATE.received), 3, "all three signals were seen and counted")
        self.assertIn("KILL:sent", cm.exception.collection["signals"], "TERM was ignored, so collection had to escalate")

    def _run_driver(self, signum):
        pidfile = os.path.join(self.root, "stage.pid")
        driver = os.path.join(self.root, "driver.py")
        with open(driver, "w") as f:
            f.write(
                "import functools, importlib.util, sys\n"
                "spec = importlib.util.spec_from_file_location('p', %r)\n"
                "P = importlib.util.module_from_spec(spec); spec.loader.exec_module(P)\n"
                "stages = (('hang', ('sh', '-c', 'echo $$ > %s; sleep 60')),)\n"
                "P.run_profile = functools.partial(P.run_profile, stages=stages, stage_timeout=120)\n"
                "sys.exit(P.main(['--repo', %r, '--output-dir', %r, '--repeats', '1']))\n" % (os.path.join(HERE, "profile.py"), pidfile, self.repo, self.out)
            )
        p = subprocess.Popen([sys.executable, "-B", "-I", driver], stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        try:
            self.assertTrue(wait_for(pidfile), "stage never started")
            stage_pid = int(read_text(pidfile))
            self.test_pgids.append(stage_pid)
            os.kill(p.pid, signum)
            out, err = p.communicate(timeout=60)
        finally:
            if p.poll() is None:
                os.killpg(p.pid, signal.SIGKILL)  # the driver's own session, created above
                p.communicate()
        return p.returncode, err.decode(), stage_pid

    def test_real_sigterm_to_the_profiler_process_collects_the_stage_group(self):
        rc, err, stage_pid = self._run_driver(signal.SIGTERM)
        self.assertEqual(rc, 143, err)
        self.assertIn("confirmed collected", err)
        self.assertTrue(group_gone(stage_pid), "SIGTERM to the profiler must not leave its stage group running")
        saved = load_json(os.path.join(self.out, "results.json"))
        self.assertFalse(saved["ok"])
        self.assertEqual(saved["interrupted_stage"]["collection"]["outcome"], "collected")
        self.assertFalse([d for d in os.listdir(self.out) if d.startswith("profile-tmp-")])

    def test_real_sigint_to_the_profiler_process_collects_the_stage_group(self):
        rc, err, stage_pid = self._run_driver(signal.SIGINT)
        self.assertEqual(rc, 130, err)
        self.assertTrue(group_gone(stage_pid))


class CollectionVerdicts(OwnershipBase):
    def _fast_fail(self):
        stack = contextlib.ExitStack()
        stack.enter_context(mock.patch.object(P, "_killpg", return_value="sent"))
        for name in ("TERM_GRACE_SECONDS", "KILL_GRACE_SECONDS", "REAP_SECONDS"):
            stack.enter_context(mock.patch.object(P, name, 0.2))
        return stack

    def test_group_state_distinguishes_absence_from_permission_failure(self):
        with mock.patch.object(P.os, "killpg", side_effect=ProcessLookupError):
            self.assertEqual(P.group_state(4242), "absent")
        with mock.patch.object(P.os, "killpg", side_effect=PermissionError):
            with mock.patch.object(P, "_group_members", return_value=None):
                self.assertEqual(P.group_state(4242), "indeterminate", "EPERM with no way to look is NOT absence")
            with mock.patch.object(P, "_group_members", return_value=[(9, "S"), (10, "Z")]):
                self.assertEqual(P.group_state(4242), "alive")
            with mock.patch.object(P, "_group_members", return_value=[(10, "Z"), (11, "Z+")]):
                self.assertEqual(P.group_state(4242), "absent", "zombie-only group: macOS answers EPERM")
        with mock.patch.object(P.os, "killpg", return_value=None):
            self.assertEqual(P.group_state(4242), "alive")

    def test_group_members_parses_ps_and_refuses_garbage(self):
        class R:
            returncode = 0
            stdout = b"  10  4242 S\n  11  4242 Z+\n  12  1 Ss\n"
        with mock.patch.object(P.subprocess, "run", return_value=R()):
            self.assertEqual(P._group_members(4242), [(10, "S"), (11, "Z+")])
        R.stdout = b"garbage line\n"
        with mock.patch.object(P.subprocess, "run", return_value=R()):
            self.assertIsNone(P._group_members(4242))

    def _child(self):
        p = subprocess.Popen(["sleep", "60"], start_new_session=True)
        self.test_pgids.append(p.pid)
        self.addCleanup(p.wait)
        return p

    def test_collect_reports_survivors_when_the_group_cannot_be_killed(self):
        p = self._child()
        with self._fast_fail():
            info = P._collect(p)
        self.assertEqual(info["outcome"], "survivors")
        self.assertFalse(P.collection_ok(info))
        self.assertFalse(group_gone(p.pid), "the control really left a live group")

    def test_collect_reports_indeterminate_when_the_group_cannot_be_inspected(self):
        p = self._child()
        with mock.patch.object(P, "group_state", return_value="indeterminate"):
            info = P._collect(p)
        self.assertEqual(info["outcome"], "indeterminate")
        self.assertFalse(P.collection_ok(info))

    def test_collect_confirms_a_real_group(self):
        p = self._child()
        info = P._collect(p)
        self.assertEqual(info["outcome"], "collected")
        self.assertTrue(info["direct_child_reaped"])

    def test_leaked_group_that_cannot_be_collected_fails_the_run_and_names_it(self):
        pidfile = os.path.join(self.root, "g.pid")
        script = "sleep 60 & echo $! > %s; exit 0" % pidfile
        with self._fast_fail():
            r = self.run_stages((("leaky", ("sh", "-c", script)),))
        s = r["runs"][0]["stages"][0]
        self.test_pgids.append(s["collection"]["pgid"])
        self.assertFalse(r["ok"])
        self.assertEqual(s["collection"]["outcome"], "survivors")
        self.assertTrue(any("not confirmed collected" in x for x in r["failures"]), r["failures"])
        self.assertFalse(load_json(os.path.join(self.out, "results.json"))["ok"])

    def test_interrupt_with_failed_collection_keeps_evidence_and_says_so(self):
        pidfile = os.path.join(self.root, "h.pid")

        def send():
            wait_for(pidfile)
            os.kill(os.getpid(), signal.SIGINT)

        t = threading.Thread(target=send)
        t.start()
        try:
            with self._fast_fail():
                with self.assertRaises(KeyboardInterrupt) as cm:
                    self.run_stages((("hang", ("sh", "-c", "echo $$ > %s; sleep 60" % pidfile)),))
        finally:
            t.join()
        self.test_pgids.append(int(read_text(pidfile)))
        self.assertEqual(cm.exception.collection["outcome"], "survivors")
        saved = load_json(os.path.join(self.out, "results.json"))
        self.assertFalse(saved["ok"])
        self.assertTrue(any("OWNERSHIP NOT CONFIRMED" in x for x in saved["failures"]), saved["failures"])
        self.assertEqual(saved["interrupted_stage"]["name"], "hang")
        self.assertEqual(P.interrupt_exit_code(cm.exception), 3)
        self.assertIn("NOT CONFIRMED COLLECTED", P._interrupt_message("profile", cm.exception))

    def test_interrupt_message_is_conditional_on_verified_collection(self):
        ok = KeyboardInterrupt()
        ok.collection = {"outcome": "collected"}
        none = KeyboardInterrupt()
        bad = P.Interrupted(signal.SIGTERM)
        bad.collection = {"outcome": "indeterminate", "pgid": 7}
        self.assertIn("owned process group confirmed collected", P._interrupt_message("x", ok))
        self.assertIn("no child was being collected", P._interrupt_message("x", none))
        self.assertIn("NOT CONFIRMED", P._interrupt_message("x", bad))
        self.assertEqual((P.interrupt_exit_code(ok), P.interrupt_exit_code(none), P.interrupt_exit_code(bad)), (130, 130, 3))


class FinalWrite(Base):
    def test_failed_final_results_write_raises_and_leaves_no_ok_true_file(self):
        real = P.write_text_atomic
        calls = {"n": 0}

        def flaky(path, text):
            if os.path.basename(path) == "results.json" and '"status": "complete"' in text:
                calls["n"] += 1
                raise OSError("disk full")  # exactly the write that would carry the success verdict
            return real(path, text)

        with mock.patch.object(P, "write_text_atomic", flaky):
            with self.assertRaises(OSError):
                self.run_stages((("one", ("true",)),))
        self.assertGreaterEqual(calls["n"], 1)
        saved = load_json(os.path.join(self.out, "results.json"))
        self.assertFalse(saved["ok"])
        self.assertEqual(saved["status"], "finalizing", "the provisional record must be what is left on disk")

    def test_private_temp_removal_failure_fails_the_run(self):
        real = P._remove_tree

        def failing(path):
            if os.path.basename(path).startswith("profile-tmp-"):
                return "cannot remove %s: busy" % os.path.basename(path)
            return real(path)

        with mock.patch.object(P, "_remove_tree", failing):
            r = self.run_stages((("one", ("true",)),))
        self.assertFalse(r["ok"])
        self.assertTrue(any("private temp cleanup failed" in f for f in r["failures"]), r["failures"])
        self.assertFalse(load_json(os.path.join(self.out, "results.json"))["ok"])

    def test_silent_private_temp_removal_that_leaves_it_is_a_failure(self):
        with mock.patch.object(P.shutil, "rmtree", lambda *a, **k: None):
            r = self.run_stages((("one", ("true",)),))
        self.assertFalse(r["ok"])
        self.assertTrue(any("still exists after removal" in f for f in r["failures"]), r["failures"])


class AllocationBoundaries(OwnershipBase):
    """A real signal delivered right after a private directory is created, before the runner owns it."""

    def _signal_after(self, module, name, match, signum=signal.SIGTERM):
        real = getattr(module, name)
        fired = {"n": 0}

        def wrapper(*a, **k):
            r = real(*a, **k)
            if match(a, k):
                fired["n"] += 1
                os.kill(os.getpid(), signum)  # the handler runs HERE: the resource exists, nothing owns it yet
            return r

        return mock.patch.object(module, name, wrapper), fired

    def _assert_failed_initialization(self, exc, fired):
        self.assertEqual(fired["n"], 1, "the boundary was not exercised")
        self.assertIsInstance(exc, P.Interrupted)
        self.assertFalse([d for d in os.listdir(self.out) if d.startswith("profile-tmp-")], "private temp must not outlive the failed run")
        saved = load_json(os.path.join(self.out, "results.json"))
        self.assertFalse(saved["ok"])
        self.assertIn("interrupted", saved["status"])
        self.assertEqual(saved["signals_received"], [signal.SIGTERM])
        self.assertTrue(any("Interrupted" in f for f in saved["failures"]), saved["failures"])

    def _run(self, patcher):
        with patcher:
            with self.assertRaises(P.Interrupted) as cm:
                self.run_stages((("one", ("true",)),))
        return cm.exception

    def test_signal_after_private_temp_creation_is_cleaned_and_recorded(self):
        patcher, fired = self._signal_after(P.tempfile, "mkdtemp", lambda a, k: k.get("prefix") == "profile-tmp-")
        self._assert_failed_initialization(self._run(patcher), fired)

    def test_signal_after_output_directory_creation_is_recorded(self):
        patcher, fired = self._signal_after(P.os, "makedirs", lambda a, k: a and a[0] == self.out)
        self._assert_failed_initialization(self._run(patcher), fired)

    def test_signal_after_stage_directory_creation_is_cleaned_and_recorded(self):
        patcher, fired = self._signal_after(P.os, "mkdir", lambda a, k: a and str(a[0]).endswith("stage-output"))
        self._assert_failed_initialization(self._run(patcher), fired)

    def test_allocation_error_is_recorded_as_failed_initialization(self):
        def boom(*a, **k):
            raise OSError("no space for a temporary directory")

        with mock.patch.object(P.tempfile, "mkdtemp", boom):
            with self.assertRaises(OSError):
                self.run_stages((("one", ("true",)),))
        saved = load_json(os.path.join(self.out, "results.json"))
        self.assertFalse(saved["ok"])
        self.assertTrue(any("OSError" in f for f in saved["failures"]), saved["failures"])


class FinalizationSignals(OwnershipBase):
    """The first signal arriving during final removal or the final save must produce a failed terminal state."""

    def _removal_signal(self, signums):
        real = P._remove_tree

        def wrapper(path):
            r = real(path)
            if os.path.basename(path).startswith("profile-tmp-"):
                for s in signums:
                    os.kill(os.getpid(), s)
            return r

        return mock.patch.object(P, "_remove_tree", wrapper)

    def _assert_terminal_failure(self, saved, signums):
        self.assertFalse(saved["ok"], "a signal during finalization must not leave a success verdict")
        self.assertIn("interrupted", saved["status"])
        self.assertEqual(saved["signals_received"], list(signums))
        self.assertTrue(any("during finalization" in f for f in saved["failures"]), saved["failures"])
        self.assertFalse([d for d in os.listdir(self.out) if d.startswith("profile-tmp-")], "removal had succeeded and stays recorded as done")

    def test_signal_during_final_removal_fails_the_saved_verdict_and_raises(self):
        with self._removal_signal([signal.SIGTERM]):
            with self.assertRaises(P.Interrupted) as cm:
                self.run_stages((("one", ("true",)),))
        self._assert_terminal_failure(load_json(os.path.join(self.out, "results.json")), [signal.SIGTERM])
        self.assertFalse(cm.exception.results["ok"], "the exception carries the same failed verdict")

    def test_signal_during_final_save_fails_the_saved_verdict_and_raises(self):
        real = P.write_text_atomic
        state = {"fired": 0, "complete_writes": 0}

        def wrapper(path, text):
            if os.path.basename(path) == "results.json" and '"status": "complete"' in text:
                state["complete_writes"] += 1
                if not state["fired"]:
                    state["fired"] = 1
                    os.kill(os.getpid(), signal.SIGTERM)  # during the save that would record success
            return real(path, text)

        with mock.patch.object(P, "write_text_atomic", wrapper):
            with self.assertRaises(P.Interrupted):
                self.run_stages((("one", ("true",)),))
        self.assertEqual(state["complete_writes"], 1, "the stale success record was written once, then superseded")
        self._assert_terminal_failure(load_json(os.path.join(self.out, "results.json")), [signal.SIGTERM])

    def test_earlier_failures_and_first_signal_survive_repeated_signals(self):
        with self._removal_signal([signal.SIGTERM, signal.SIGINT]):
            with self.assertRaises(P.Interrupted):  # the FIRST signal (SIGTERM) is the one delivered
                self.run_stages((("bad", ("sh", "-c", "exit 3")),))
        saved = load_json(os.path.join(self.out, "results.json"))
        self._assert_terminal_failure(saved, [signal.SIGTERM, signal.SIGINT])
        self.assertTrue(any("exited 3" in f for f in saved["failures"]), "the earlier stage failure must be kept")

    def test_signal_during_finalization_after_an_interrupt_keeps_the_first_and_the_collection(self):
        pidfile = os.path.join(self.root, "fin.pid")

        def send():
            wait_for(pidfile)
            os.kill(os.getpid(), signal.SIGINT)

        t = threading.Thread(target=send)
        t.start()
        try:
            with self._removal_signal([signal.SIGTERM]):
                with self.assertRaises(KeyboardInterrupt):  # the first interrupt stays the one delivered
                    self.run_stages((("hang", ("sh", "-c", "echo $$ > %s; sleep 60" % pidfile)),))
        finally:
            t.join()
        self.test_pgids.append(int(read_text(pidfile)))
        saved = load_json(os.path.join(self.out, "results.json"))
        self.assertFalse(saved["ok"])
        self.assertEqual(saved["signals_received"], [signal.SIGINT, signal.SIGTERM])
        self.assertEqual(saved["interrupted_stage"]["collection"]["outcome"], "collected")

    def test_signal_during_finalization_does_not_replace_an_internal_error_in_flight(self):
        def broken_stage(*a, **k):
            raise RuntimeError("internal runner error")

        with mock.patch.object(P, "run_stage", broken_stage), self._removal_signal([signal.SIGTERM]):
            with self.assertRaises(RuntimeError):  # the original error stays the one raised
                self.run_stages((("one", ("true",)),))
        saved = load_json(os.path.join(self.out, "results.json"))
        self.assertFalse(saved["ok"])
        self.assertEqual(saved["signals_received"], [signal.SIGTERM], "the late signal is still counted")
        self.assertTrue(any("RuntimeError" in f for f in saved["failures"]), saved["failures"])
        self.assertFalse(any("during finalization" in f for f in saved["failures"]), "the error in flight owns the verdict")

    def test_cli_exit_and_saved_results_agree_for_a_signal_during_finalization(self):
        stages = (("one", ("true",)),)
        err = io.StringIO()
        with mock.patch.object(P, "run_profile", functools.partial(P.run_profile, stages=stages, stage_timeout=30)):
            with self._removal_signal([signal.SIGTERM]), contextlib.redirect_stderr(err):
                rc = P.main(["--repo", self.repo, "--output-dir", self.out, "--repeats", "1"])
        self.assertEqual(rc, 128 + signal.SIGTERM)
        self.assertIn("interrupted", err.getvalue())
        self.assertFalse(load_json(os.path.join(self.out, "results.json"))["ok"])

    def test_clean_run_still_ends_complete_and_ok(self):
        r = self.run_stages((("one", ("true",)),))
        self.assertTrue(r["ok"])
        saved = load_json(os.path.join(self.out, "results.json"))
        self.assertEqual((saved["ok"], saved["status"], saved["signals_received"]), (True, "complete", []))


class Prechecks(Base):
    def test_checkout_drift_between_stages_skips_the_next_stage(self):
        marker = os.path.join(self.root, "stage2-ran")
        real = P._checkout_state
        calls = {"n": 0}

        def drifting(repo, base_src, base_inv):
            r = real(repo, base_src, base_inv)
            calls["n"] += 1
            if calls["n"] == 2:  # just after stage 1's own post-check, before stage 2's precheck
                with open(os.path.join(repo, "scripts/scan_secrets.py"), "a") as f:
                    f.write("# drift\n")
            return r

        with mock.patch.object(P, "_checkout_state", drifting):
            r = self.run_stages((("one", ("true",)), ("two", ("sh", "-c", "echo x > %s" % marker))))
        self.assertFalse(r["ok"])
        self.assertFalse(os.path.exists(marker), "stage two must not run on a drifted checkout")
        two = r["runs"][0]["stages"][1]
        self.assertEqual(two["skipped"], "precheck failed")
        self.assertEqual(two["precheck"]["source_changed"], ["scripts/scan_secrets.py"])
        self.assertEqual(r["status"], "aborted-source-mutation")

    def test_every_stage_records_a_passing_precheck(self):
        r = self.run_stages((("one", ("true",)), ("two", ("true",))))
        self.assertTrue(r["ok"], r["failures"])
        for s in r["runs"][0]["stages"]:
            self.assertTrue(s["precheck"]["ok"])


class InventoryValidation(Base):
    def _profile_pair(self):
        clone = os.path.join(self.root, "clone")
        sh(self.root, "git", "clone", "-q", "--no-hardlinks", self.repo, clone)
        out2 = os.path.join(self.root, "evidence2")
        P.run_profile(self.repo, self.out, 1, stages=(("one", ("true",)),))
        P.run_profile(clone, out2, 1, stages=(("one", ("true",)),))
        return clone, out2

    def _rewrite(self, directory, fn):
        path = os.path.join(directory, "inventory.json")
        doc = load_json(path)
        fn(doc["entries"])
        with open(path, "w") as f:
            json.dump(doc, f, indent=1, sort_keys=True)

    def test_inventory_rejects_equal_length_duplicate_and_substituted_paths(self):
        tracked = P.tracked_paths(self.repo)
        with open(os.path.join(self.repo, "extra.txt"), "w") as f:
            f.write("untracked\n")
        dup = [tracked[0], tracked[0]] + tracked[2:]
        self.assertEqual(len(dup), len(tracked))
        with self.assertRaises(P.InventoryError):
            P.inventory(self.repo, paths=dup)
        swapped = tracked[:-1] + [b"extra.txt"]
        self.assertEqual(len(swapped), len(tracked))
        with self.assertRaises(P.InventoryError):
            P.inventory(self.repo, paths=swapped)

    def test_compare_rejects_duplicate_entry_even_when_both_inventories_have_equal_length(self):
        clone, out2 = self._profile_pair()
        a, b = os.path.join(self.out, "inventory.json"), os.path.join(out2, "inventory.json")
        self.assertTrue(P.compare_inventories(a, b)["identical"])
        for d in (self.out, out2):
            os.unlink(os.path.join(d, "results.json"))  # no run summary to cross-check: uniqueness alone must catch it
            self._rewrite(d, lambda e: e.__setitem__(1, dict(e[0])))
        with self.assertRaises(P.InventoryError):
            P.compare_inventories(a, b)

    def test_compare_rejects_substituted_entry_via_run_digest_and_via_membership(self):
        clone, out2 = self._profile_pair()
        a, b = os.path.join(self.out, "inventory.json"), os.path.join(out2, "inventory.json")
        for d in (self.out, out2):
            self._rewrite(d, lambda e: e[1].__setitem__("path", "ghost.txt"))
        with self.assertRaises(P.InventoryError):
            P.compare_inventories(a, b)  # sibling results.json digest no longer matches
        for d in (self.out, out2):
            os.unlink(os.path.join(d, "results.json"))  # no run summary: only membership can catch it
        self.assertTrue(P.compare_inventories(a, b)["identical"], "both equally wrong and nothing to check against")
        with self.assertRaises(P.InventoryError):
            P.compare_inventories(a, b, self.repo, clone)

    def test_compare_rejects_count_mismatch_with_the_runs_own_summary(self):
        clone, out2 = self._profile_pair()
        a, b = os.path.join(self.out, "inventory.json"), os.path.join(out2, "inventory.json")
        self._rewrite(self.out, lambda e: e.append(dict(e[0], path="extra-one.txt")))
        res_path = os.path.join(self.out, "results.json")
        res = load_json(res_path)
        res["inventory_summary"]["inventory_sha256"] = P.inventory_digest(load_json(a)["entries"])  # digest consistent, count stale
        with open(res_path, "w") as f:
            json.dump(res, f)
        with self.assertRaises(P.InventoryError):
            P.compare_inventories(a, b)

    def test_compare_checks_exact_membership_against_the_checkouts(self):
        clone, out2 = self._profile_pair()
        a, b = os.path.join(self.out, "inventory.json"), os.path.join(out2, "inventory.json")
        r = P.compare_inventories(a, b, self.repo, clone)
        self.assertTrue(r["identical"])
        self.assertTrue(r["membership_checked_against_checkouts"])
        self.assertEqual(r["first_inventory_sha256"], r["second_inventory_sha256"])

    def test_malformed_inventory_documents_are_rejected(self):
        h = "0" * 64
        bad_docs = [
            [], {"entries": "x"}, {"entries": [], "extra": 1}, {"entries": [{"path": "a"}]},
            {"entries": [{"path": "a", "kind": "weird", "size": 1, "mode": "0o644", "sha256": h}]},
            {"entries": [{"path": "a", "kind": "file", "size": -1, "mode": "0o644", "sha256": h}]},
            {"entries": [{"path": "a", "kind": "file", "size": 1, "mode": "644", "sha256": h}]},
            {"entries": [{"path": "a", "kind": "file", "size": 1, "mode": "0o644", "sha256": "xyz"}]},
            {"entries": [{"path": "a", "kind": "other", "size": 1, "mode": "0o644", "sha256": h}]},
            {"entries": [{"path": "", "kind": "file", "size": 1, "mode": "0o644", "sha256": h}]},
        ]
        for doc in bad_docs:
            with self.subTest(doc=str(doc)[:60]):
                with self.assertRaises(P.InventoryError):
                    P._validate_inventory(doc, "t")
        good = {"entries": [{"path": "a", "kind": "file", "size": 1, "mode": "0o644", "sha256": h}, {"path": "d", "kind": "other", "size": 0, "mode": "0o755", "sha256": ""}]}
        self.assertEqual(len(P._validate_inventory(good, "t")), 2)

    def test_compare_cli_fails_closed_on_a_malformed_manifest(self):
        clone, out2 = self._profile_pair()
        a, b = os.path.join(self.out, "inventory.json"), os.path.join(out2, "inventory.json")
        self._rewrite(self.out, lambda e: e.append(dict(e[0])))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(P.main(["--compare", a, b]), 1)
        self.assertIn("FAILED", err.getvalue())


class Integrity(Base):
    def test_failed_output_write_cannot_yield_success(self):
        with mock.patch.object(P, "write_text_atomic", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.run_stages((("one", ("true",)),))

    def test_failed_write_of_stage_output_fails_via_cli_with_nonzero_exit(self):
        with mock.patch.object(P, "write_text_atomic", side_effect=OSError("disk full")):
            rc = P.main(["--repo", self.repo, "--output-dir", self.out, "--repeats", "1"])
        self.assertEqual(rc, 1)

    def test_unexpected_source_mutation_fails_and_stops_further_stages(self):
        touch = ("sh", "-c", "echo '# changed' >> scripts/scan_secrets.py")
        r = self.run_stages((("mutate", touch), ("later", ("true",))))
        self.assertFalse(r["ok"])
        s = r["runs"][0]["stages"]
        self.assertEqual(len(s), 1, "no further stage may run on a mutated tree")
        self.assertEqual(s[0]["source_changed"], ["scripts/scan_secrets.py"])
        self.assertEqual(r["status"], "aborted-source-mutation")

    def test_new_untracked_file_in_checkout_counts_as_mutation(self):
        r = self.run_stages((("creates", ("sh", "-c", "echo x > stray.txt")), ("later", ("true",))))
        self.assertFalse(r["ok"])
        self.assertFalse(r["runs"][0]["stages"][0]["tree_clean"])

    def test_modified_tracked_content_changes_inventory_hash(self):
        r = self.run_stages((("edit", ("sh", "-c", "echo more >> a.txt")),))
        self.assertFalse(r["ok"])
        self.assertFalse(r["runs"][0]["stages"][0]["inventory_matches"])

    def test_incomplete_inventory_missing_tracked_file_is_refused(self):
        os.unlink(os.path.join(self.repo, "a.txt"))
        with self.assertRaises(P.InventoryError):
            P.inventory(self.repo)

    def test_inventory_count_mismatch_is_refused(self):
        paths = P.tracked_paths(self.repo)[:-1]
        with self.assertRaises(P.InventoryError):
            P.inventory(self.repo, paths=paths)

    def test_dirty_checkout_is_refused_before_any_stage(self):
        with open(os.path.join(self.repo, "a.txt"), "a") as f:
            f.write("dirty\n")
        with self.assertRaises(P.ProfileError):
            self.run_stages((("one", ("true",)),))
        self.assertFalse(os.path.exists(os.path.join(self.out, "results.json")))

    def test_output_inside_the_checkout_is_refused(self):
        with self.assertRaises(P.ProfileError):
            P.run_profile(self.repo, os.path.join(self.repo, "evidence"), 1, stages=(("one", ("true",)),))

    def test_nonempty_output_dir_and_relative_paths_are_refused(self):
        os.makedirs(self.out)
        open(os.path.join(self.out, "x"), "w").close()
        with self.assertRaises(P.ProfileError):
            self.run_stages((("one", ("true",)),))
        with self.assertRaises(P.ProfileError):
            P.run_profile("relative/repo", self.out, 1)

    def test_results_do_not_use_scanner_file_names_as_json_keys(self):
        r = self.run_stages((("one", ("true",)),))
        text = open(os.path.join(self.out, "results.json")).read()
        self.assertNotIn('"scripts/scan_secrets.py":', text, "file names next to hashes trip the repo's own generic-api-key rule")
        self.assertIn({"path": "scripts/scan_secrets.py", "sha256": P.sha256_bytes(b"# scanner\n")}, r["source_hashes_before_run"])
        self.assertEqual(r["source_hashes_before_run"], r["source_hashes_after_run"])

    def test_output_dir_is_private(self):
        self.run_stages((("one", ("true",)),))
        self.assertEqual(os.stat(self.out).st_mode & 0o777, 0o700)

    def test_inventory_records_counts_bytes_and_escapes_odd_names(self):
        odd = os.path.join(self.repo, "we ird\tname")
        with open(odd, "w") as f:
            f.write("zz")
        sh(self.repo, "git", "add", "--", "we ird\tname")
        sh(self.repo, "git", "commit", "-q", "-m", "odd")
        inv = P.inventory(self.repo)
        self.assertEqual(inv["total_paths"], 5)
        self.assertEqual(inv["regular_files"], 5)
        self.assertIn("we ird\tname", [e["path"] for e in inv["entries"]])
        text = json.dumps({"entries": inv["entries"]})
        self.assertNotIn("\t", text, "control characters must be JSON-escaped")
        self.assertEqual(sum(inv["size_distribution_ge_bytes"].values()), 5)

    def test_symlink_is_hashed_by_target_not_followed(self):
        os.symlink("a.txt", os.path.join(self.repo, "link"))
        sh(self.repo, "git", "add", "link")
        sh(self.repo, "git", "commit", "-q", "-m", "link")
        inv = {e["path"]: e for e in P.inventory(self.repo)["entries"]}
        self.assertEqual(inv["link"]["kind"], "symlink")
        self.assertEqual(inv["link"]["sha256"], P.sha256_bytes(b"a.txt"))

    def test_compare_inventories_reports_every_kind_of_difference(self):
        a = P.run_profile(self.repo, self.out, 1, stages=(("one", ("true",)),))
        clone = os.path.join(self.root, "clone")
        sh(self.root, "git", "clone", "-q", "--no-hardlinks", self.repo, clone)
        out2 = os.path.join(self.root, "evidence2")
        P.run_profile(clone, out2, 1, stages=(("one", ("true",)),))
        same = P.compare_inventories(os.path.join(self.out, "inventory.json"), os.path.join(out2, "inventory.json"))
        self.assertTrue(same["identical"], same)
        self.assertTrue(a["ok"])
        with open(os.path.join(clone, "a.txt"), "a") as f:
            f.write("changed\n")
        sh(clone, "git", "commit", "-q", "-am", "edit")
        os.unlink(os.path.join(clone, "dir/b.txt"))
        sh(clone, "git", "rm", "-q", "--cached", "dir/b.txt")
        sh(clone, "git", "commit", "-q", "-m", "rm")
        out3 = os.path.join(self.root, "evidence3")
        P.run_profile(clone, out3, 1, stages=(("one", ("true",)),))
        diff = P.compare_inventories(os.path.join(self.out, "inventory.json"), os.path.join(out3, "inventory.json"))
        self.assertFalse(diff["identical"])
        self.assertEqual(diff["only_in_first"], ["dir/b.txt"])
        self.assertEqual(diff["content_or_mode_differs"], ["a.txt"])

    def test_output_redacts_checkout_path(self):
        r = self.run_stages((("pwd", ("pwd",)),))
        with open(os.path.join(self.out, r["runs"][0]["stages"][0]["output_file"])) as f:
            text = f.read()
        self.assertNotIn(self.repo, text)
        self.assertIn("<REPO>", text)

    def test_default_stages_are_exactly_the_four_ci_commands(self):
        self.assertEqual(
            [a for _, a in P.STAGES],
            [("gitleaks", "git", "--redact", "--no-banner", "--log-opts=--all", "."), ("make", "secrets"), ("make", "secrets-history"), ("make", "secrets-selftest")],
        )

    def test_refs_inventory_counts_reachable_commits(self):
        refs = P.refs_inventory(self.repo)
        self.assertEqual(refs["commits_reachable_from_all_refs"], 1)
        self.assertEqual(len(refs["refs"]), refs["ref_count"])


class ScalingCorpus(unittest.TestCase):
    def test_corpus_is_deterministic_and_counts_are_exact(self):
        with tempfile.TemporaryDirectory() as d:
            a, b = os.path.join(d, "a"), os.path.join(d, "b")
            ma = S.write_corpus(a, 100)
            mb = S.write_corpus(b, 100)
            self.assertEqual(ma, mb)
            self.assertEqual(ma["files"], 100)
            self.assertEqual(len(ma["entries"]), 100)
            self.assertEqual(sum(1 for _, _, fs in os.walk(a) for _ in fs), 100)
            self.assertEqual(ma["template_sha256"], P.sha256_bytes(S.TEMPLATE))
            self.assertEqual(len({e["sha256"] for e in ma["entries"]}), 1, "constant content; only count varies")

    def test_sizes_are_the_planned_three_and_template_is_harmless(self):
        self.assertEqual(S.SIZES, (100, 500, 1000))
        text = S.TEMPLATE.decode()
        for needle in ("key", "token", "secret", "password", "BEGIN"):
            self.assertNotIn(needle, text.lower() if needle != "BEGIN" else text)

    def test_refuses_to_reuse_a_nonempty_directory(self):
        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d, "x"), "w").close()
            with self.assertRaises(S.ScalingError):
                S.write_corpus(d, 5)

    def test_scanner_copy_is_byte_identical_or_refused(self):
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "src")
            os.makedirs(os.path.join(src, "scripts"))
            for rel in S.SCANNER_FILES:
                os.makedirs(os.path.dirname(os.path.join(src, rel)), exist_ok=True)
                with open(os.path.join(src, rel), "w") as f:
                    f.write("x " + rel)
            dst = os.path.join(d, "dst")
            os.makedirs(dst)
            hashes = S.copy_scanner(src, dst)
            for rel in S.SCANNER_FILES:
                self.assertEqual(hashes[rel], P.sha256_file(os.path.join(dst, rel)))
            with open(os.path.join(dst, S.SCANNER_FILES[0]), "a") as f:
                f.write("tamper")
            with self.assertRaises(S.ScalingError):
                S.verify_scanner(src, dst)


class ScalingIntegration(unittest.TestCase):
    """measure_once / run_scaling with the scanner stage replaced by a controllable fake.

    Everything else is real: the disposable Git repository, the scanner-file copy, the work and
    case directories, the verdict logic and the result writes. The fake never scans anything.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = os.path.realpath(self._tmp.name)
        self.repo = os.path.join(self.root, "prod")
        for rel in S.SCANNER_FILES:
            p = os.path.join(self.repo, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "w") as f:
                f.write("# production stand-in %s\n" % rel)
        sh(self.repo, "git", "init", "-q")
        sh(self.repo, "git", "config", "user.email", "t@example.invalid")
        sh(self.repo, "git", "config", "user.name", "t")
        sh(self.repo, "git", "add", "-A")
        sh(self.repo, "git", "commit", "-q", "-m", "stand-in")
        self.out = os.path.join(self.root, "evidence")
        self.work_root = os.path.join(self.root, "work")
        os.makedirs(self.work_root)
        self.stage_calls = []
        for sig in (signal.SIGINT, signal.SIGTERM):  # no-op baselines: a stray signal must fail a test, not kill the runner
            previous = signal.signal(sig, lambda *a: None)
            self.addCleanup(signal.signal, sig, previous)

    def fake_stage(self, **overrides):
        base = {"exit": 0, "error": None, "timed_out": False, "leaked_descendants": False, "group_after_exit": "absent", "collection": None, "seconds": 1.5}
        base.update(overrides)

        def run_stage(argv, cwd, env, raw_path, timeout=0):
            self.stage_calls.append(argv)
            tracked = len([p for p in subprocess.run(("git", "ls-files", "-z"), cwd=cwd, stdout=subprocess.PIPE, check=True).stdout.split(b"\0") if p])
            with open(raw_path, "w") as f:
                f.write("secrets: detail listed=%d scanned=%d peak_active=4 scan_seconds=1.0\n" % (tracked, tracked))
            return dict(base, argv=list(argv))

        return mock.patch.object(S.P, "run_stage", run_stage)

    def run_all(self, **stage):
        with self.fake_stage(**stage):
            return S.run_scaling(self.repo, self.out, sizes=(3,), repeats=2)

    def test_clean_run_is_ok_and_leaves_nothing_behind(self):
        r = self.run_all()
        self.assertTrue(r["ok"], r["failures"])
        self.assertEqual(len(r["measurements"]), 2)
        self.assertEqual([m["cleanup"]["case_directory_removed"] for m in r["measurements"]], [True, True])
        self.assertFalse([d for d in os.listdir(self.out) if d.startswith("scaling-work-")])
        self.assertTrue(load_json(os.path.join(self.out, "results.json"))["ok"])

    def test_leaked_descendants_make_the_run_fail(self):
        r = self.run_all(leaked_descendants=True, group_after_exit="alive", collection={"outcome": "collected"})
        self.assertFalse(r["ok"])
        self.assertTrue(any("left descendant processes" in f for f in r["failures"]), r["failures"])
        self.assertFalse(load_json(os.path.join(self.out, "results.json"))["ok"])

    def test_uncollected_group_makes_the_run_fail_even_without_a_leak_flag(self):
        r = self.run_all(group_after_exit="indeterminate", collection={"outcome": "indeterminate"})
        self.assertFalse(r["ok"])
        self.assertTrue(any("not confirmed collected" in f for f in r["failures"]), r["failures"])

    def test_timeout_and_error_outcomes_make_the_run_fail(self):
        r = self.run_all(timed_out=True, error="stage exceeded 3600 s and was stopped", collection={"outcome": "collected"})
        self.assertFalse(r["ok"])
        joined = " ".join(r["failures"])
        self.assertIn("timed out", joined)
        self.assertIn("error:", joined)
        r2 = S.stage_problems({"exit": None, "error": "cannot start: x", "timed_out": False})
        self.assertTrue(any("exited None" in p for p in r2) and any("cannot start" in p for p in r2))

    def test_nonzero_exit_makes_the_run_fail(self):
        self.assertFalse(self.run_all(exit=2)["ok"])

    def test_case_directory_removal_failure_is_reported_not_suppressed(self):
        real = S.P._remove_tree

        def failing(path):
            if os.path.basename(path).startswith("scale-"):
                return "cannot remove %s: Operation not permitted" % os.path.basename(path)
            return real(path)

        with mock.patch.object(S.P, "_remove_tree", failing):
            r = self.run_all()
        self.assertFalse(r["ok"])
        self.assertTrue(any("case directory cleanup failed" in f for f in r["failures"]), r["failures"])
        self.assertTrue(any("work directory not empty" in f for f in r["failures"]), r["failures"])

    def test_silent_removal_that_leaves_the_directory_is_still_a_failure(self):
        # rmtree "succeeds" without removing anything: only verification can notice.
        with mock.patch.object(S.P.shutil, "rmtree", lambda *a, **k: None):
            r = self.run_all()
        self.assertFalse(r["ok"])
        self.assertTrue(any("still exists after removal" in f for f in r["failures"]), r["failures"])

    def test_final_work_directory_removal_failure_never_yields_ok(self):
        real = S.P._remove_tree

        def failing(path):
            if os.path.basename(path).startswith("scaling-work-"):
                return "cannot remove %s: Operation not permitted" % os.path.basename(path)
            return real(path)

        with mock.patch.object(S.P, "_remove_tree", failing):
            r = self.run_all()
        self.assertFalse(r["ok"])
        self.assertTrue(any("work directory cleanup failed" in f for f in r["failures"]), r["failures"])
        self.assertFalse(load_json(os.path.join(self.out, "results.json"))["ok"])

    def test_failed_final_write_raises_and_leaves_no_ok_true_file(self):
        real = S.P.write_text_atomic
        calls = {"n": 0}

        def flaky(path, text):
            if os.path.basename(path) == "results.json" and '"status": "complete"' in text:
                calls["n"] += 1
                raise OSError("disk full")  # exactly the write that would carry the success verdict
            return real(path, text)

        with mock.patch.object(S.P, "write_text_atomic", flaky):
            with self.assertRaises(OSError):
                self.run_all()
        self.assertGreaterEqual(calls["n"], 1)
        saved = load_json(os.path.join(self.out, "results.json"))
        self.assertFalse(saved["ok"], "the last file on disk must not claim success")
        self.assertEqual(saved["status"], "finalizing")

    def test_failed_measurement_log_write_raises(self):
        real = S.P.write_text_atomic

        def flaky(path, text):
            if path.endswith(".log"):
                raise OSError("disk full")
            return real(path, text)

        with mock.patch.object(S.P, "write_text_atomic", flaky):
            with self.assertRaises(OSError):
                self.run_all()
        self.assertFalse(load_json(os.path.join(self.out, "results.json"))["ok"])

    def test_cli_exits_nonzero_for_each_failure(self):
        with self.fake_stage(leaked_descendants=True, group_after_exit="alive", collection={"outcome": "collected"}), contextlib.redirect_stdout(io.StringIO()):
            rc = S.main(["--repo", self.repo, "--output-dir", os.path.join(self.root, "cli-out")])
        self.assertEqual(rc, 1)

    def test_interrupt_mid_run_keeps_partial_evidence_and_cleans_up(self):
        n = {"calls": 0}

        def stage(argv, cwd, env, raw_path, timeout=0):
            n["calls"] += 1
            if n["calls"] == 2:
                os.kill(os.getpid(), signal.SIGINT)  # during the second measurement
            with open(raw_path, "w") as f:
                f.write("secrets: detail listed=1 scanned=1 peak_active=4 scan_seconds=1.0\n")
            return {"exit": 0, "error": None, "timed_out": False, "leaked_descendants": False, "group_after_exit": "absent", "collection": None, "seconds": 1.0}

        with mock.patch.object(S.P, "run_stage", stage):
            with self.assertRaises(KeyboardInterrupt) as cm:
                S.run_scaling(self.repo, self.out, sizes=(3,), repeats=3)
        saved = load_json(os.path.join(self.out, "results.json"))
        self.assertFalse(saved["ok"])
        self.assertIn("interrupted", saved["status"])
        self.assertEqual(len(saved["measurements"]), 1, "the completed measurement is kept")
        self.assertIsNone(getattr(cm.exception, "cleanup_error", None))
        self.assertFalse([d for d in os.listdir(self.out) if d.startswith("scaling-work-")])

    def test_interrupt_with_failed_case_removal_is_recorded(self):
        real = S.P._remove_tree

        def failing(path):
            if os.path.basename(path).startswith("scale-"):
                return "cannot remove %s: busy" % os.path.basename(path)
            return real(path)

        def stage(argv, cwd, env, raw_path, timeout=0):
            os.kill(os.getpid(), signal.SIGINT)
            return {}

        with mock.patch.object(S.P, "run_stage", stage), mock.patch.object(S.P, "_remove_tree", failing):
            with self.assertRaises(KeyboardInterrupt):
                S.run_scaling(self.repo, self.out, sizes=(3,), repeats=1)
        saved = load_json(os.path.join(self.out, "results.json"))
        self.assertFalse(saved["ok"])
        self.assertTrue(any("case directory cleanup failed" in f for f in saved["failures"]), saved["failures"])

    def test_interrupt_with_unverified_collection_is_recorded_and_exits_3(self):
        def stage(argv, cwd, env, raw_path, timeout=0):
            e = KeyboardInterrupt()
            e.collection = {"outcome": "survivors", "pgid": 99}
            raise e

        with mock.patch.object(S.P, "run_stage", stage):
            with self.assertRaises(KeyboardInterrupt) as cm:
                S.run_scaling(self.repo, self.out, sizes=(3,), repeats=1)
            rc = S.P.interrupt_exit_code(cm.exception)
        saved = load_json(os.path.join(self.out, "results.json"))
        self.assertFalse(saved["ok"])
        self.assertTrue(any("OWNERSHIP NOT CONFIRMED" in f for f in saved["failures"]), saved["failures"])
        self.assertEqual(rc, 3)

    # ---- review r2: allocation boundaries and finalization signals ----

    def _signal_after(self, module, name, match, signum=signal.SIGTERM):
        real = getattr(module, name)
        fired = {"n": 0}

        def wrapper(*a, **k):
            r = real(*a, **k)
            if match(a, k):
                fired["n"] += 1
                os.kill(os.getpid(), signum)  # the handler runs HERE: the resource exists, nothing owns it yet
            return r

        return mock.patch.object(module, name, wrapper), fired

    def _assert_failed_scaling_state(self, saved, fired, signums=(signal.SIGTERM,)):
        self.assertEqual(fired["n"], 1, "the boundary was not exercised")
        self.assertFalse(saved["ok"])
        self.assertIn("interrupted", saved["status"])
        self.assertEqual(saved["signals_received"], list(signums))
        left = [d for d in os.listdir(self.out) if d.startswith("scaling-work-")]
        self.assertFalse(left, "work directory must not outlive the failed run: %s" % left)

    def test_signal_after_work_directory_creation_is_cleaned_and_recorded(self):
        patcher, fired = self._signal_after(S.tempfile, "mkdtemp", lambda a, k: k.get("prefix") == "scaling-work-")
        with self.fake_stage(), patcher:
            with self.assertRaises(S.P.Interrupted):
                S.run_scaling(self.repo, self.out, sizes=(3,), repeats=1)
        self._assert_failed_scaling_state(load_json(os.path.join(self.out, "results.json")), fired)

    def test_signal_after_output_directory_creation_is_recorded(self):
        patcher, fired = self._signal_after(S.os, "makedirs", lambda a, k: a and a[0] == self.out)
        with self.fake_stage(), patcher:
            with self.assertRaises(S.P.Interrupted):
                S.run_scaling(self.repo, self.out, sizes=(3,), repeats=1)
        self._assert_failed_scaling_state(load_json(os.path.join(self.out, "results.json")), fired)

    def test_signal_after_case_directory_creation_removes_the_case_and_records_it(self):
        patcher, fired = self._signal_after(S.tempfile, "mkdtemp", lambda a, k: str(k.get("prefix", "")).startswith("scale-"))
        with self.fake_stage(), patcher:
            with self.assertRaises(S.P.Interrupted) as cm:
                S.run_scaling(self.repo, self.out, sizes=(3,), repeats=1)
        self.assertEqual(self.stage_calls, [], "the signal fired before any stage could start")
        saved = load_json(os.path.join(self.out, "results.json"))
        self._assert_failed_scaling_state(saved, fired)
        self.assertIsNone(getattr(cm.exception, "cleanup_error", "unset") or None, "case removal was verified")

    def test_allocation_error_is_recorded_as_failed_initialization(self):
        def boom(*a, **k):
            raise OSError("no space")

        with self.fake_stage(), mock.patch.object(S.tempfile, "mkdtemp", boom):
            with self.assertRaises(OSError):
                S.run_scaling(self.repo, self.out, sizes=(3,), repeats=1)
        saved = load_json(os.path.join(self.out, "results.json"))
        self.assertFalse(saved["ok"])
        self.assertTrue(any("OSError" in f for f in saved["failures"]), saved["failures"])

    def _removal_signal(self, prefix, signums):
        real = S.P._remove_tree

        def wrapper(path):
            r = real(path)
            if os.path.basename(path).startswith(prefix):
                for s in signums:
                    os.kill(os.getpid(), s)
            return r

        return mock.patch.object(S.P, "_remove_tree", wrapper)

    def test_signal_during_final_work_directory_removal_fails_the_saved_verdict(self):
        with self.fake_stage(), self._removal_signal("scaling-work-", [signal.SIGTERM]):
            with self.assertRaises(S.P.Interrupted) as cm:
                S.run_scaling(self.repo, self.out, sizes=(3,), repeats=2)
        saved = load_json(os.path.join(self.out, "results.json"))
        self._assert_failed_scaling_state(saved, {"n": 1})
        self.assertEqual(len(saved["measurements"]), 2, "completed measurements are kept")
        self.assertTrue(any("during finalization" in f for f in saved["failures"]), saved["failures"])
        self.assertFalse(cm.exception.results["ok"])

    def test_signal_during_final_save_fails_the_saved_verdict(self):
        real = S.P.write_text_atomic
        state = {"fired": 0, "complete_writes": 0}

        def wrapper(path, text):
            if os.path.basename(path) == "results.json" and '"status": "complete"' in text:
                state["complete_writes"] += 1
                if not state["fired"]:
                    state["fired"] = 1
                    os.kill(os.getpid(), signal.SIGTERM)
            return real(path, text)

        with self.fake_stage(), mock.patch.object(S.P, "write_text_atomic", wrapper):
            with self.assertRaises(S.P.Interrupted):
                S.run_scaling(self.repo, self.out, sizes=(3,), repeats=1)
        self.assertEqual(state["complete_writes"], 1)
        self._assert_failed_scaling_state(load_json(os.path.join(self.out, "results.json")), {"n": 1})

    def test_earlier_failures_and_first_signal_survive_repeated_signals(self):
        with self.fake_stage(leaked_descendants=True, group_after_exit="alive", collection={"outcome": "collected"}), self._removal_signal("scaling-work-", [signal.SIGTERM, signal.SIGINT]):
            with self.assertRaises(S.P.Interrupted):
                S.run_scaling(self.repo, self.out, sizes=(3,), repeats=1)
        saved = load_json(os.path.join(self.out, "results.json"))
        self._assert_failed_scaling_state(saved, {"n": 1}, (signal.SIGTERM, signal.SIGINT))
        self.assertTrue(any("left descendant processes" in f for f in saved["failures"]), "the earlier failure must be kept")

    def test_cli_exit_and_saved_results_agree_for_a_signal_during_finalization(self):
        err = io.StringIO()
        real = S.run_scaling
        with self.fake_stage(), self._removal_signal("scaling-work-", [signal.SIGTERM]), mock.patch.object(S, "run_scaling", functools.partial(real, sizes=(3,), repeats=1)):
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                rc = S.main(["--repo", self.repo, "--output-dir", self.out])
        self.assertEqual(rc, 128 + signal.SIGTERM)
        self.assertIn("interrupted", err.getvalue())
        self.assertFalse(load_json(os.path.join(self.out, "results.json"))["ok"])

    def test_refuses_to_remove_a_path_outside_the_work_directory(self):
        outside = os.path.join(self.root, "precious")
        os.makedirs(outside)
        self.assertIn("refusing", S._safe_remove(outside, self.work_root))
        self.assertTrue(os.path.isdir(outside))


if __name__ == "__main__":
    unittest.main()
