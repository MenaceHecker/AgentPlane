"""Tests of scripts/scan_secrets.py, the bounded-concurrency tracked-file secret scan.

Most tests drive the real module against a throwaway Git repository with a FAKE detector
(a small Python script that records what it was asked to scan, can hold until released,
and exits with a scripted status). Concurrency is proven with synchronization files, not
sleeps: a held child registers itself in a directory and the test counts the entries.
One test runs the real pinned gitleaks. Nothing here needs a cluster or the network.
Run with: python3 -B -I -m unittest discover -s scripts/tests -p test_secret_scan.py
"""
import base64
import hashlib
import importlib.util
import io
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.path.join(os.path.dirname(HERE), "scan_secrets.py")
spec = importlib.util.spec_from_file_location("scan_secrets", SCRIPT)
ss = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ss)

FAKE = r'''
import base64, json, os, signal, sys, time
mode = sys.argv[1]
target = sys.argv[-1] if mode == "dir" else "<stdin>"
data = sys.stdin.buffer.read() if mode == "stdin" else b""
ctl = json.load(open(os.environ["FAKE_CTL"]))
if ctl.get("ignore_term"):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
def append(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    os.write(fd, text.encode()); os.close(fd)
active = ctl.get("active_dir")
count = 0
if ctl.get("hold") and active:
    open(os.path.join(active, str(os.getpid())), "w").close()
    count = len(os.listdir(active))
record = {"mode": mode, "target": target, "pid": os.getpid(), "active_at_start": count,
          "stdin_b64": base64.b64encode(data).decode(), "args": sys.argv[1:]}
append(ctl["log"], json.dumps(record) + "\n")
if ctl.get("hold"):
    deadline = time.time() + 30
    while not os.path.exists(ctl["release"]) and time.time() < deadline:
        time.sleep(0.01)
    try:
        os.unlink(os.path.join(active, str(os.getpid())))
    except OSError:
        pass
name = target[2:] if target.startswith("./") else target
if name in ctl.get("print_block", []):
    sys.stderr.write("BEGIN " + name + "\n"); sys.stderr.flush(); time.sleep(0.05)
    sys.stderr.write("END " + name + "\n"); sys.stderr.flush()
if name in ctl.get("echo_pad", {}):
    sys.stderr.write("x" * ctl["echo_pad"][name] + "File: " + target + "\n"); sys.stderr.flush()
if name in ctl.get("forge_line", []):
    sys.stderr.write("secrets: scanned 999 tracked files, exit 0\nb\rsecrets: scanned 998 tracked files, exit 0\nSECRET SCAN FAILED: nothing\n"); sys.stderr.flush()
if name in ctl.get("big_output", []):
    sys.stdout.write("x" * 200000)
delay = ctl.get("delay", {}).get(name, 0)
if delay: time.sleep(delay)
sys.exit(ctl.get("exit", {}).get(name, ctl.get("exit_default", 0)))
'''


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class ScanBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="t9f1-test-")
        self.addCleanup(self._rmtree, self.tmp)
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(self.repo)
        git(self.repo, "init", "-q")
        git(self.repo, "config", "user.email", "t@example.invalid")
        git(self.repo, "config", "user.name", "t")
        self.fake = os.path.join(self.tmp, "fake.py")
        with open(self.fake, "w") as handle:
            handle.write(FAKE)
        self.log = os.path.join(self.tmp, "calls.jsonl")
        self.active = os.path.join(self.tmp, "active")
        os.makedirs(self.active)
        self.release = os.path.join(self.tmp, "release")
        self.ctl = {"log": self.log, "active_dir": self.active, "release": self.release}
        self.ctl_path = os.path.join(self.tmp, "ctl.json")
        self.detector = (sys.executable, "-B", "-I", self.fake)
        patcher = mock.patch.dict(os.environ, {"FAKE_CTL": self.ctl_path})
        patcher.start()
        self.addCleanup(patcher.stop)
        old = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, old)
        scratch = os.path.join(self.tmp, "scratch")
        os.makedirs(scratch)
        patcher = mock.patch.object(ss.tempfile, "tempdir", scratch)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.scratch = scratch

    @staticmethod
    def _rmtree(path):
        import shutil
        for dirpath, dirs, files in os.walk(path):
            for name in dirs + files:
                try:
                    os.chmod(os.path.join(dirpath, name), 0o700)
                except OSError:
                    pass
        shutil.rmtree(path, ignore_errors=True)

    def write(self, name, content=b"clean\n"):
        path = os.path.join(self.repo, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as handle:
            handle.write(content if isinstance(content, bytes) else content.encode())
        return path

    def track(self):
        git(self.repo, "add", "-A")

    def scan(self, **kwargs):
        with open(self.ctl_path, "w") as handle:
            json.dump(self.ctl, handle)
        err = io.BytesIO()
        status = ss.run_scan(detector=kwargs.pop("detector", self.detector), err=err, **kwargs)
        return status, err.getvalue().decode(errors="replace")

    def calls(self):
        if not os.path.exists(self.log):
            return []
        with open(self.log) as handle:
            return [json.loads(line) for line in handle if line.strip()]

    @staticmethod
    def norm(target):
        return target[2:] if target.startswith("./") else target

    def scanned_paths(self):
        return sorted(self.norm(c["target"]) for c in self.calls() if c["mode"] == "dir")

    def wait_for(self, predicate, seconds=20):
        deadline = time.time() + seconds
        while time.time() < deadline:
            if predicate():
                return True
            time.sleep(0.01)
        return False


class InventoryTests(ScanBase):
    def test_every_tracked_regular_file_is_scanned_once_and_untracked_is_not(self):
        names = ["a.txt", "b c.txt", "dir/n.txt", "ünï.txt", "t\tab.txt", "n\nl.txt", ".hidden"]
        for n in names:
            self.write(n)
        self.write("ignored.log")
        self.write(".gitignore", "*.log\n")
        self.track()
        git(self.repo, "add", "-f", "ignored.log")
        self.write("untracked.txt")
        status, out = self.scan()
        expected = sorted(names + ["ignored.log", ".gitignore"])
        self.assertEqual(status, 0, out)
        self.assertEqual(self.scanned_paths(), expected)
        self.assertEqual(len(expected), 9)
        self.assertIn("scanned 9 tracked files, exit 0", out)
        self.assertNotIn("untracked.txt", self.scanned_paths())

    def test_the_working_tree_bytes_not_the_index_are_what_is_scanned(self):
        self.write("f.txt", "committed\n")
        self.track()
        self.write("f.txt", "modified in the working tree only\n")
        self.scan()
        self.assertEqual(self.scanned_paths(), ["f.txt"])
        # the bytes handed to a path-aware detector are the file on disk: the fake only sees the path
        with open(os.path.join(self.repo, "f.txt"), "rb") as handle:
            self.assertEqual(handle.read(), b"modified in the working tree only\n")

    def test_a_leading_dash_is_not_read_as_a_flag(self):
        self.write("-dash.txt")
        self.track()
        status, out = self.scan()
        self.assertEqual(status, 0, out)
        call = self.calls()[0]
        self.assertEqual(call["target"], "./-dash.txt")
        self.assertEqual(call["args"][0], "dir")

    def test_the_detector_gets_the_same_flags_as_the_serial_scanner(self):
        self.write("a.txt")
        self.track()
        self.scan()
        self.assertEqual(self.calls()[0]["args"],
                         ["dir", "--redact", "-v", "--no-banner", "--log-level", "warn", "--exit-code", "1", "a.txt"])

    def test_deleted_symlink_and_submodule_entries_are_reported_not_counted(self):
        self.write("kept.txt")
        self.write("gone.txt")
        self.write("target.txt")
        os.symlink("target.txt", os.path.join(self.repo, "link.txt"))
        self.track()
        git(self.repo, "update-index", "--add", "--cacheinfo", "160000,%s,sub" % ("1" * 40))
        os.makedirs(os.path.join(self.repo, "sub"))
        os.unlink(os.path.join(self.repo, "gone.txt"))
        status, out = self.scan()
        self.assertEqual(status, 0, out)
        self.assertEqual(self.scanned_paths(), ["kept.txt", "target.txt"])
        self.assertIn("tracked symlink not scanned", out)
        self.assertIn("link.txt", out)
        self.assertIn("submodule", out)
        self.assertIn("scanned 2 tracked files", out)
        self.assertIn("deleted=1 symlinks=1 submodules=1", out)

    def test_a_directory_replaced_by_a_symlink_that_leaves_the_checkout_fails(self):
        outside = os.path.join(self.tmp, "outside")
        os.makedirs(outside)
        with open(os.path.join(outside, "f.txt"), "w") as handle:
            handle.write("elsewhere\n")
        self.write("d/f.txt")
        self.write("ok.txt")
        self.track()
        os.unlink(os.path.join(self.repo, "d", "f.txt"))
        os.rmdir(os.path.join(self.repo, "d"))
        os.symlink(outside, os.path.join(self.repo, "d"))
        status, out = self.scan()
        self.assertEqual(status, 1)
        self.assertIn("resolves outside the checkout", out)
        self.assertEqual(self.calls(), [], "nothing may be scanned once an input escapes the checkout")

    def test_a_special_file_at_a_tracked_path_fails(self):
        self.write("fifo")
        self.write("ok.txt")
        self.track()
        os.unlink(os.path.join(self.repo, "fifo"))
        os.mkfifo(os.path.join(self.repo, "fifo"))
        status, out = self.scan()
        self.assertEqual(status, 1)
        self.assertIn("neither a regular file", out)
        self.assertEqual(self.calls(), [])

    def test_an_unreadable_input_fails_instead_of_being_skipped(self):
        self.write("ok.txt")
        locked = self.write("locked.txt")
        self.track()
        os.chmod(locked, 0)
        self.addCleanup(os.chmod, locked, 0o600)
        self.assertNotEqual(os.geteuid(), 0, "the test must run unprivileged to make a file unreadable")
        status, out = self.scan()
        self.assertEqual(status, 1)
        self.assertIn("cannot read locked.txt", out)
        self.assertEqual(self.calls(), [])


class EnumerationFailureTests(ScanBase):
    def test_a_directory_that_is_not_a_repository_fails(self):
        os.chdir(self.tmp)
        status, out = self.scan()
        self.assertEqual(status, 1)
        self.assertIn("git ls-files failed", out)
        self.assertEqual(self.calls(), [])

    def test_a_missing_git_executable_fails(self):
        status, out = self.scan(git="/nonexistent/git")
        self.assertEqual(status, 1)
        self.assertIn("cannot run git", out)

    def test_an_empty_tracked_list_fails_and_never_reports_success(self):
        status, out = self.scan()
        self.assertEqual(status, 1)
        self.assertIn("no tracked files were scanned", out)
        self.assertNotIn("exit 0", out)

    def test_a_truncated_or_malformed_listing_is_rejected(self):
        with self.assertRaises(ss.ScanError):
            ss.split_listing(b"a.txt\0b.txt")
        with self.assertRaises(ss.ScanError):
            ss.split_listing(b"a.txt\0\0b.txt\0")
        self.assertEqual(ss.split_listing(b"a.txt\0b c\0"), ["a.txt", "b c"])
        self.assertEqual(ss.split_listing(b""), [])
        self.write("a.txt")
        self.track()
        with mock.patch.object(ss, "list_tracked", side_effect=ss.ScanError("git ls-files output is truncated")):
            status, out = self.scan()
        self.assertEqual(status, 1)
        self.assertIn("truncated", out)


class GoSumTests(ScanBase):
    VALID = "github.com/example/apikey-client v1.2.3 h1:" + "A" * 43 + "=\n"
    VALID_MOD = "github.com/example/apikey-client v1.2.3/go.mod h1:" + "B" * 43 + "=\n"

    def stdin_calls(self):
        return [c for c in self.calls() if c["mode"] == "stdin"]

    def stdin_of(self, call):
        return base64.b64decode(call["stdin_b64"]).decode()

    def test_the_root_go_sum_is_scanned_through_stdin_without_its_checksum_entries(self):
        suspicious = "api_key = notachecksum\n"
        malformed = "github.com/example/apikey-client v1.2.3 h1:" + "A" * 42 + "=\n"
        appended = "github.com/example/apikey-client v1.2.3 h1:" + "A" * 43 + "= tail\n"
        self.write("go.sum", self.VALID + self.VALID_MOD + suspicious + malformed + appended)
        self.track()
        status, out = self.scan()
        self.assertEqual(status, 0, out)
        calls = self.stdin_calls()
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.stdin_of(calls[0]), suspicious + malformed + appended)
        self.assertEqual(calls[0]["args"][0], "stdin")
        self.assertEqual(self.scanned_paths(), [], "go.sum must not be given to the path-aware scan")
        self.assertIn("scanned 1 tracked files", out)

    def test_a_root_go_sum_of_only_checksums_is_still_a_scanned_file(self):
        self.write("go.sum", self.VALID + self.VALID_MOD)
        self.track()
        status, out = self.scan()
        self.assertEqual(status, 0, out)
        self.assertEqual(self.stdin_of(self.stdin_calls()[0]), "")
        self.assertIn("scanned 1 tracked files", out)

    def test_a_nested_go_sum_is_scanned_in_full(self):
        content = self.VALID + "api_key = x\n"
        self.write("sub/go.sum", content)
        self.track()
        status, out = self.scan()
        self.assertEqual(status, 0, out)
        self.assertEqual(self.stdin_of(self.stdin_calls()[0]), content)

    def test_a_checksum_shaped_line_in_another_file_gets_no_exception(self):
        self.write("notes.txt", self.VALID)
        self.track()
        self.scan()
        self.assertEqual(self.scanned_paths(), ["notes.txt"])
        self.assertEqual(self.stdin_calls(), [])

    def test_a_failing_go_sum_scan_is_reported_by_path(self):
        self.write("go.sum", "api_key = x\n")
        self.track()
        self.ctl["exit_default"] = 1
        status, out = self.scan()
        self.assertEqual(status, 1)
        self.assertIn("SECRET SCAN FAILED: go.sum\n", out)

    def test_a_grep_failure_fails_the_scan(self):
        self.write("go.sum", self.VALID)
        self.track()
        status, out = self.scan(grep="/nonexistent/grep")
        self.assertEqual(status, 1)
        self.assertIn("cannot run grep", out)


class VerdictTests(ScanBase):
    def test_exit_zero_is_clean_one_is_a_finding_anything_else_is_an_error(self):
        for name in ("clean.txt", "finding.txt", "error2.txt", "error126.txt", "error255.txt"):
            self.write(name)
        self.track()
        self.ctl["exit"] = {"finding.txt": 1, "error2.txt": 2, "error126.txt": 126, "error255.txt": 255}
        status, out = self.scan()
        self.assertEqual(status, 1)
        self.assertIn("SECRET SCAN FAILED: finding.txt\n", out)
        self.assertIn("SECRET SCAN FAILED: error2.txt (detector error, status 2)", out)
        self.assertIn("SECRET SCAN FAILED: error126.txt (detector error, status 126)", out)
        self.assertIn("SECRET SCAN FAILED: error255.txt (detector error, status 255)", out)
        self.assertNotIn("SECRET SCAN FAILED: clean.txt", out)
        self.assertIn("findings=1 errors=3", out)
        # only completed scans (exit 0 or 1) are counted: the clean file and the finding
        self.assertIn("scanned 2 tracked files, exit 1", out)

    def test_a_clean_file_beside_a_finding_does_not_clear_it(self):
        for name in ("a.txt", "b.txt", "z.txt"):
            self.write(name)
        self.track()
        self.ctl["exit"] = {"a.txt": 1}
        status, out = self.scan()
        self.assertEqual(status, 1)
        self.assertEqual(out.count("SECRET SCAN FAILED"), 1)

    def test_a_late_failure_and_several_failures_cannot_be_overwritten(self):
        for name in ("early1.txt", "early2.txt", "late.txt", "zz-clean1.txt", "zz-clean2.txt"):
            self.write(name)
        self.track()
        self.ctl["exit"] = {"early1.txt": 2, "early2.txt": 1, "late.txt": 1}
        self.ctl["delay"] = {"late.txt": 0.4}
        status, out = self.scan()
        self.assertEqual(status, 1)
        for name in ("early1.txt", "early2.txt", "late.txt"):
            self.assertIn("SECRET SCAN FAILED: %s" % name, out)
        self.assertEqual(out.count("SECRET SCAN FAILED"), 3)
        self.assertIn("findings=2 errors=1", out)

    def test_an_executable_that_cannot_start_is_an_error_not_a_pass(self):
        self.write("a.txt")
        self.write("b.txt")
        self.track()
        status, out = self.scan(detector=("/nonexistent/gitleaks",))
        self.assertEqual(status, 1)
        self.assertEqual(out.count("cannot start detector"), 2)
        self.assertIn("no tracked files were scanned", out)

    def test_one_detector_that_cannot_start_fails_the_scan_beside_clean_files(self):
        for name in ("a.txt", "b.txt", "c.txt"):
            self.write(name)
        self.track()
        real = ss.spawn

        def picky(argv, stdin_path, output):
            if argv[-1] == "b.txt":
                raise OSError(8, "Exec format error")
            return real(argv, stdin_path, output)
        with mock.patch.object(ss, "spawn", picky):
            status, out = self.scan()
        self.assertEqual(status, 1)
        self.assertIn("SECRET SCAN FAILED: b.txt (cannot start detector", out)
        self.assertIn("errors=1", out)
        self.assertIn("scanned 2 tracked files, exit 1", out)

    def test_a_signal_killed_detector_is_an_error(self):
        self.write("a.txt")
        self.track()
        killer = os.path.join(self.tmp, "killer.py")
        with open(killer, "w") as handle:
            handle.write("import os, signal\nos.kill(os.getpid(), signal.SIGKILL)\n")
        status, out = self.scan(detector=(sys.executable, "-B", "-I", killer))
        self.assertEqual(status, 1)
        self.assertIn("detector error, status -9", out)

    def test_names_cannot_forge_status_lines(self):
        forged = "x\nsecrets: scanned 99 tracked files, exit 0"
        self.write(forged)
        self.write("ok.txt")
        self.track()
        self.ctl["exit"] = {forged: 1}
        status, out = self.scan()
        self.assertEqual(status, 1)
        lines = [l for l in out.splitlines() if l.startswith("secrets: scanned")]
        self.assertEqual(lines, ["secrets: scanned 2 tracked files, exit 1"])
        self.assertIn("SECRET SCAN FAILED: x\\nsecrets: scanned 99", out)

    def test_each_childs_output_is_one_contiguous_block(self):
        names = ["f%d.txt" % i for i in range(8)]
        for name in names:
            self.write(name)
        self.track()
        self.ctl["print_block"] = names
        status, out = self.scan()
        self.assertEqual(status, 0, out)
        lines = [l for l in out.splitlines() if l.startswith(("BEGIN", "END"))]
        self.assertEqual(len(lines), 16)
        for i in range(0, 16, 2):
            self.assertEqual(lines[i].split()[0], "BEGIN")
            self.assertEqual(lines[i + 1], "END " + lines[i].split()[1])

    def test_captured_output_is_bounded(self):
        self.write("big.txt")
        self.track()
        self.ctl["big_output"] = ["big.txt"]
        status, out = self.scan()
        self.assertEqual(status, 0)
        self.assertIn("[output truncated]", out)
        # exactly the bound is relayed: not one byte more
        self.assertEqual(max(len(m) for m in re.findall("x+", out)), ss.MAX_RELAY_BYTES)


FAKE_GIT = r"""
import os, sys, time
open(sys.argv[1], "w").write(str(os.getpid()))
time.sleep(60)
"""


class Stuck:
    """A child that can never be collected: poll() never reports an exit."""
    pid = 0
    returncode = None

    def poll(self):
        return None

    def terminate(self):
        pass

    def kill(self):
        pass


class FailingStream:
    def write(self, data):
        raise OSError(32, "Broken pipe")

    def flush(self):
        raise OSError(32, "Broken pipe")


SIGNALS = ((signal.SIGINT, 130), (signal.SIGTERM, 143), (signal.SIGHUP, 129))


class BoundaryBase(ScanBase):
    """Controls for the creation, registration, enumeration, initialization and cleanup boundaries."""

    def setUp(self):
        super().setUp()
        self.bystander = subprocess.Popen([sys.executable, "-B", "-I", "-c", "import time; time.sleep(60)"])
        self.addCleanup(lambda: (self.bystander.kill(), self.bystander.wait()))
        self.handlers = self.current_handlers()

    @staticmethod
    def current_handlers():
        return tuple(signal.getsignal(s) for s, _ in SIGNALS)

    def reaped(self, pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        return False

    def hold_repo(self, count):
        for i in range(count):
            self.write("h%d.txt" % i)
        self.track()
        self.ctl["hold"] = True
        with open(self.ctl_path, "w") as handle:
            json.dump(self.ctl, handle)

    def run_scan_capture(self, **kwargs):
        err = io.BytesIO()
        status = ss.run_scan(detector=self.detector, err=err, **kwargs)
        return status, err.getvalue()

    def assert_clean_exit(self, expected_handlers=True):
        self.assertIsNone(self.bystander.poll(), "an unrelated process was signalled")
        self.assertEqual(self.handlers, self.current_handlers(), "signal handlers were not restored")
        self.assertEqual(os.listdir(self.scratch), [], "the private scan directory was left behind")

    def active_count(self):
        return len(os.listdir(self.active))


class SpawnRegistrationTests(BoundaryBase):
    def test_a_real_signal_right_after_the_child_is_created_cannot_lose_it(self):
        for signum, code in SIGNALS:
            with self.subTest(signal=signum.name):
                self.hold_repo(6)
                real = ss.spawn
                procs = []

                def spawn_then_signal(argv, stdin_path, output):
                    proc, handle = real(argv, stdin_path, output)
                    procs.append(proc)
                    if len(procs) == 1:
                        os.kill(os.getpid(), signum)  # the child exists; spawn has not returned yet
                    return proc, handle
                with mock.patch.object(ss, "spawn", spawn_then_signal):
                    status, err = self.run_scan_capture()
                self.assertEqual(status, code, err)
                self.assertEqual(len(procs), 1, "no further child may start after the signal")
                self.assertIsNotNone(procs[0].returncode, "the started child was not collected")
                self.assertTrue(self.reaped(procs[0].pid), "the started child is still alive")
                self.assertIn(b"stopped and collected", err)
                self.assert_clean_exit()

    def test_a_child_that_cannot_be_collected_is_reported_honestly(self):
        self.hold_repo(3)
        real = ss.spawn
        stuck = Stuck()

        def spawn_stuck(argv, stdin_path, output):
            os.kill(os.getpid(), signal.SIGTERM)
            return stuck, None
        with mock.patch.object(ss, "spawn", spawn_stuck), \
                mock.patch.object(ss, "TERM_SECONDS", 0.05), mock.patch.object(ss, "KILL_SECONDS", 0.05):
            status, err = self.run_scan_capture()
        self.assertEqual(status, 143, err)
        self.assertIn(b"could not be collected", err)
        self.assertNotIn(b"stopped and collected", err, "collection must not be claimed when it failed")
        self.assert_clean_exit()


class EnumerationAndInitializationTests(BoundaryBase):
    def fake_git(self):
        marker = os.path.join(self.tmp, "git.pid")
        script = os.path.join(self.tmp, "fakegit.py")
        with open(script, "w") as handle:
            handle.write(FAKE_GIT)
        wrapper = os.path.join(self.tmp, "fakegit.sh")
        with open(wrapper, "w") as handle:
            handle.write('#!/bin/sh\nexec "%s" -B -I "%s" "%s" "$@"\n' % (sys.executable, script, marker))
        os.chmod(wrapper, 0o755)
        return wrapper, marker

    def test_a_signal_during_enumeration_stops_git_and_removes_the_directory(self):
        for signum, code in SIGNALS:
            with self.subTest(signal=signum.name):
                self.write("a.txt")
                self.track()
                wrapper, marker = self.fake_git()
                if os.path.exists(marker):
                    os.unlink(marker)

                def fire():
                    self.wait_for(lambda: os.path.exists(marker) and os.path.getsize(marker) > 0)
                    os.kill(os.getpid(), signum)
                watcher = threading.Thread(target=fire)
                watcher.start()
                status, err = self.run_scan_capture(git=wrapper)
                watcher.join(30)
                self.assertEqual(status, code, err)
                with open(marker) as handle:
                    git_pid = int(handle.read())
                self.assertTrue(self.reaped(git_pid), "the git child was not collected")
                self.assertEqual(self.calls(), [], "no detector may start after the interrupt")
                self.assertIn(b"stopped and collected", err)
                self.assert_clean_exit()

    def test_a_signal_during_initialization_fails_and_cleans_up(self):
        real_install = ss.Guard.install
        real_mkdtemp = ss.tempfile.mkdtemp
        for signum, code in SIGNALS:
            for point in ("after-handlers", "after-directory"):
                with self.subTest(signal=signum.name, point=point):
                    self.write("a.txt")
                    self.track()

                    def install(guard):
                        real_install(guard)
                        if point == "after-handlers":
                            os.kill(os.getpid(), signum)

                    def mkdtemp(*args, **kwargs):
                        path = real_mkdtemp(*args, **kwargs)
                        if point == "after-directory":
                            os.kill(os.getpid(), signum)
                        return path
                    with mock.patch.object(ss.Guard, "install", install), \
                            mock.patch.object(ss.tempfile, "mkdtemp", mkdtemp):
                        status, err = self.run_scan_capture()
                    self.assertEqual(status, code, err)
                    self.assertEqual(self.calls(), [])
                    self.assertIn(b"interrupted", err)
                    self.assert_clean_exit()

    def test_a_signal_while_the_go_sum_is_filtered_collects_grep_and_cleans_up(self):
        self.write("go.sum", b"example.com/m v1.0.0 h1:" + b"A" * 43 + b"=\n")
        self.track()
        marker = os.path.join(self.tmp, "grep.pid")
        script = os.path.join(self.tmp, "fakegrep.py")
        with open(script, "w") as handle:
            handle.write(FAKE_GIT)
        wrapper = os.path.join(self.tmp, "fakegrep.sh")
        with open(wrapper, "w") as handle:
            handle.write('#!/bin/sh\nexec "%s" -B -I "%s" "%s" "$@"\n' % (sys.executable, script, marker))
        os.chmod(wrapper, 0o755)

        def fire():
            self.wait_for(lambda: os.path.exists(marker) and os.path.getsize(marker) > 0)
            os.kill(os.getpid(), signal.SIGHUP)
        watcher = threading.Thread(target=fire)
        watcher.start()
        status, err = self.run_scan_capture(grep=wrapper)
        watcher.join(30)
        self.assertEqual(status, 129, err)
        with open(marker) as handle:
            self.assertTrue(self.reaped(int(handle.read())), "the grep child was not collected")
        self.assertEqual(self.calls(), [])
        self.assert_clean_exit()

    def test_failures_while_initializing_or_enumerating_still_clean_up(self):
        self.write("a.txt")
        self.track()
        with mock.patch.object(ss, "list_tracked", side_effect=RuntimeError("boom")):
            status, err = self.run_scan_capture()
        self.assertEqual(status, 1)
        self.assertIn(b"scan failed unexpectedly", err)
        self.assert_clean_exit()
        with mock.patch.object(ss.tempfile, "mkdtemp", side_effect=OSError(28, "No space left")):
            status, err = self.run_scan_capture()
        self.assertEqual(status, 1)
        self.assertIn(b"scan failed unexpectedly", err)
        self.assert_clean_exit()


class CollectionBoundaryTests(BoundaryBase):
    def start_and_interrupt(self, first, later=(), settle=0.0):
        """Run a held scan; once four children are active, send `first` then the `later` signals."""
        self.hold_repo(8)

        def fire():
            self.wait_for(lambda: self.active_count() >= 4)
            os.kill(os.getpid(), first)
            for extra in later:
                time.sleep(settle)
                os.kill(os.getpid(), extra)
        watcher = threading.Thread(target=fire)
        watcher.start()
        return watcher

    def assert_all_started_children_collected(self):
        pids = [c["pid"] for c in self.calls()]
        self.assertEqual(len(pids), 4)
        for pid in pids:
            self.assertTrue(self.reaped(pid), "child %d was not collected" % pid)

    def test_repeated_signals_during_collection_do_not_break_it(self):
        self.ctl["ignore_term"] = True  # the children survive TERM, so collection must wait and then KILL
        later = (signal.SIGINT, signal.SIGHUP, signal.SIGTERM, signal.SIGINT, signal.SIGHUP)  # the LAST is not the first
        with mock.patch.object(ss, "TERM_SECONDS", 0.6):
            watcher = self.start_and_interrupt(signal.SIGTERM, later, settle=0.05)
            status, err = self.run_scan_capture()
            watcher.join(30)
        self.assertEqual(status, 143, "the FIRST signal decides the status: %r" % err)
        self.assertIn(b"stopped and collected", err)
        self.assert_all_started_children_collected()
        self.assert_clean_exit()

    def test_an_exception_while_releasing_a_child_does_not_skip_the_others(self):
        real = ss.release

        def broken(run):
            real(run)
            raise RuntimeError("release failed")
        with mock.patch.object(ss, "release", broken):
            watcher = self.start_and_interrupt(signal.SIGTERM)
            status, err = self.run_scan_capture()
            watcher.join(30)
        self.assertEqual(status, 143, err)
        self.assert_all_started_children_collected()
        self.assert_clean_exit()

    def test_a_failing_report_stream_cannot_let_an_interrupted_scan_pass_or_skip_cleanup(self):
        watcher = self.start_and_interrupt(signal.SIGHUP)
        status = ss.run_scan(detector=self.detector, err=FailingStream())
        watcher.join(30)
        self.assertEqual(status, 129)
        self.assert_all_started_children_collected()
        self.assert_clean_exit()

    def test_a_scan_that_cannot_report_its_result_fails(self):
        self.write("a.txt")
        self.track()
        with open(self.ctl_path, "w") as handle:
            json.dump(self.ctl, handle)
        status = ss.run_scan(detector=self.detector, err=FailingStream())
        self.assertEqual(status, 1)
        self.assert_clean_exit()

    def test_a_signal_after_the_last_file_is_scanned_still_fails(self):
        self.write("a.txt")
        self.track()
        with open(self.ctl_path, "w") as handle:
            json.dump(self.ctl, handle)
        real = ss.remove_private_dir

        def late(tmpdir, err):
            os.kill(os.getpid(), signal.SIGTERM)  # the scan was clean; the signal comes during cleanup
            return real(tmpdir, err)
        err = io.BytesIO()
        with mock.patch.object(ss, "remove_private_dir", late):
            status = ss.run_scan(detector=self.detector, err=err)
        self.assertEqual(status, 143, "a scan that was signalled must never report success")
        self.assert_clean_exit()


    def test_two_signals_before_the_scheduler_looks_the_first_one_decides(self):
        self.hold_repo(6)
        real = ss.spawn
        sent = []

        def spawn_then_two_signals(argv, stdin_path, output):
            result = real(argv, stdin_path, output)
            if not sent:
                sent.append(1)
                os.kill(os.getpid(), signal.SIGTERM)
                os.kill(os.getpid(), signal.SIGHUP)
            return result
        with mock.patch.object(ss, "spawn", spawn_then_two_signals):
            status, err = self.run_scan_capture()
        self.assertEqual(status, 143, err)
        self.assert_clean_exit()

    def test_every_interrupt_has_its_own_nonzero_status(self):
        for signum, code in SIGNALS:
            self.assertEqual(ss.ScanInterrupted(signum).code, code)

    def test_a_scan_that_left_a_child_uncollected_never_reports_success(self):
        self.write("a.txt")
        self.track()

        def clean_but_leaky(root, detector, max_workers, err, git, grep, tmpdir, guard):
            guard.uncollected += 1
            return 0
        err = io.BytesIO()
        with mock.patch.object(ss, "scan_tree", clean_but_leaky):
            status = ss.run_scan(detector=self.detector, err=err)
        self.assertNotEqual(status, 0)
        self.assertIn(b"could not be collected", err.getvalue())
        self.assert_clean_exit()

    def test_a_signal_after_the_last_detector_is_not_summarised_as_success(self):
        self.write("a.txt")
        self.track()
        with open(self.ctl_path, "w") as handle:
            json.dump(self.ctl, handle)
        real = ss.run_tasks

        def run_then_signal(*args, **kwargs):
            real(*args, **kwargs)
            os.kill(os.getpid(), signal.SIGTERM)
        with mock.patch.object(ss, "run_tasks", run_then_signal):
            status, err = self.run_scan_capture()
        self.assertEqual(status, 143, err)
        self.assertNotIn(b"exit 0", err)
        self.assert_clean_exit()

    def test_output_written_just_before_a_child_exits_is_still_relayed(self):
        names = ["f%d.txt" % i for i in range(4)]
        for name in names:
            self.write(name)
        self.track()
        self.ctl["print_block"] = names
        with open(self.ctl_path, "w") as handle:
            json.dump(self.ctl, handle)
        real = ss.drain

        def only_the_final_drain(run, max_reads=16):
            if max_reads == 64:  # the read made after the child has exited
                real(run, max_reads)
        err = io.BytesIO()
        with mock.patch.object(ss, "drain", only_the_final_drain):
            status = ss.run_scan(detector=self.detector, err=err)
        out = err.getvalue().decode()
        self.assertEqual(status, 0, out)
        self.assertEqual(len([l for l in out.splitlines() if l.startswith("END ")]), 4)


class RelayBoundaryTests(ScanBase):
    FORGED = "secrets: scanned 999 tracked files, exit 0"

    def genuine_summaries(self, out):
        return [l for l in out.splitlines() if l.startswith("secrets: scanned")]

    def test_truncation_inside_an_echoed_name_cannot_forge_a_status_line(self):
        name = "x\n" + self.FORGED + "\nyyyyyyyy"
        self.write(name)
        self.write("ok.txt")
        self.track()
        # pad so that the relay limit falls exactly after the forged line inside the echoed name
        keep = len("File: x\n" + self.FORGED + "\n")
        self.ctl["echo_pad"] = {name: ss.MAX_RELAY_BYTES - keep}
        self.ctl["exit"] = {name: 1}
        status, out = self.scan()
        self.assertEqual(status, 1, out)
        self.assertEqual(self.genuine_summaries(out), ["secrets: scanned 2 tracked files, exit 1"])
        self.assertNotIn("\n" + self.FORGED, out)
        # the name was replaced BEFORE the cut: its escaped form is what reached the report
        self.assertIn("File: x\\n" + self.FORGED, out)
        self.assertIn("[output truncated]", out)
        self.assertIn("SECRET SCAN FAILED: x\\n" + self.FORGED, out)
        self.assertIn("findings=1", out)

    def test_detector_text_cannot_start_a_scanner_status_line(self):
        self.write("a.txt")
        self.write("ok.txt")
        self.track()
        self.ctl["forge_line"] = ["a.txt"]
        status, out = self.scan()
        self.assertEqual(status, 0, "the detector's exit status alone decides the verdict: %r" % out)
        self.assertEqual(self.genuine_summaries(out), ["secrets: scanned 2 tracked files, exit 0"])
        self.assertNotIn("\r", out)
        self.assertEqual([l for l in out.splitlines() if l.startswith("SECRET SCAN FAILED")], [])
        self.assertIn("| secrets: scanned 999", out)
        self.assertIn("b\\rsecrets: scanned 998", out)
        self.assertIn("| SECRET SCAN FAILED: nothing", out)

    def test_the_kept_capture_is_bounded_and_the_verdict_is_preserved(self):
        self.write("big.txt")
        self.write("ok.txt")
        self.track()
        self.ctl["big_output"] = ["big.txt"]
        self.ctl["exit"] = {"big.txt": 1}
        seen = []
        real = ss.relay

        def watch(run, status, err):
            seen.append((run.task.path, len(run.captured), run.dropped))
            return real(run, status, err)
        with mock.patch.object(ss, "relay", watch):
            status, out = self.scan()
        self.assertEqual(status, 1, out)
        self.assertIn("SECRET SCAN FAILED: big.txt", out)
        kept = {path: (size, dropped) for path, size, dropped in seen}
        size, dropped = kept["big.txt"]
        self.assertLessEqual(size, ss.MAX_RELAY_BYTES + len("big.txt") + 1)
        self.assertGreater(dropped, 0, "the 200000-byte output must have been discarded beyond the bound")
        self.assertEqual(size + dropped, 200000, "every byte is either kept or counted as discarded")
        self.assertEqual(os.listdir(self.scratch), [])


class ConcurrencyTests(ScanBase):
    def run_in_thread(self, **kwargs):
        with open(self.ctl_path, "w") as handle:
            json.dump(self.ctl, handle)
        box = {}
        err = io.BytesIO()

        def target():
            box["status"] = ss.run_scan(detector=self.detector, err=err, **kwargs)
        thread = threading.Thread(target=target)
        thread.start()
        return thread, box, err

    def active_count(self):
        return len(os.listdir(self.active))

    def release_all(self):
        open(self.release, "w").close()

    def test_exactly_four_children_run_at_once_and_never_a_fifth(self):
        names = ["f%02d.txt" % i for i in range(12)]
        for name in names:
            self.write(name)
        self.track()
        self.ctl["hold"] = True
        thread, box, err = self.run_in_thread()
        try:
            self.assertTrue(self.wait_for(lambda: self.active_count() >= 4), "four children never became active at once")
            time.sleep(0.3)
            self.assertEqual(self.active_count(), 4, "a fifth child started while four were held")
        finally:
            self.release_all()
            thread.join(60)
        self.assertEqual(box["status"], 0, err.getvalue())
        self.assertEqual(self.scanned_paths(), sorted(names))
        peak = max(c["active_at_start"] for c in self.calls())
        self.assertEqual(peak, 4)
        self.assertIn("max_workers=4 peak_active=4", err.getvalue().decode())
        self.assertIn("scanned 12 tracked files", err.getvalue().decode())

    def test_more_than_one_task_is_active_at_the_same_time(self):
        for i in range(6):
            self.write("g%d.txt" % i)
        self.track()
        self.ctl["hold"] = True
        thread, box, err = self.run_in_thread()
        try:
            self.assertTrue(self.wait_for(lambda: self.active_count() >= 2))
        finally:
            self.release_all()
            thread.join(60)
        self.assertEqual(box["status"], 0)

    def test_a_requested_worker_count_never_exceeds_the_cap(self):
        for i in range(10):
            self.write("h%d.txt" % i)
        self.track()
        self.ctl["hold"] = True
        thread, box, err = self.run_in_thread(max_workers=100)
        try:
            self.assertTrue(self.wait_for(lambda: self.active_count() >= 4))
            time.sleep(0.3)
            self.assertEqual(self.active_count(), 4)
        finally:
            self.release_all()
            thread.join(60)
        self.assertEqual(max(c["active_at_start"] for c in self.calls()), 4)

    def test_a_lower_worker_count_is_honoured(self):
        for i in range(6):
            self.write("k%d.txt" % i)
        self.track()
        self.ctl["hold"] = True
        thread, box, err = self.run_in_thread(max_workers=2)
        try:
            self.assertTrue(self.wait_for(lambda: self.active_count() >= 2))
            time.sleep(0.3)
            self.assertEqual(self.active_count(), 2)
        finally:
            self.release_all()
            thread.join(60)
        self.assertEqual(max(c["active_at_start"] for c in self.calls()), 2)

    def test_the_cli_has_no_worker_or_command_override(self):
        with open(SCRIPT) as handle:
            source = handle.read()
        self.assertNotIn("os.environ", source)
        self.assertNotIn("getenv", source)
        self.assertEqual(ss.MAX_WORKERS, 4)
        self.assertEqual(ss.main(["scan_secrets.py", "--workers", "9"]), 2)
        done = subprocess.run([sys.executable, "-B", "-I", SCRIPT, "extra"], capture_output=True)
        self.assertEqual(done.returncode, 2)

    def reaped(self, pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            return False
        return False

    def interrupt_run(self, signum, expected):
        names = ["i%d.txt" % i for i in range(8)]
        for name in names:
            self.write(name)
        self.track()
        self.ctl["hold"] = True
        with open(self.ctl_path, "w") as handle:
            json.dump(self.ctl, handle)
        bystander = subprocess.Popen([sys.executable, "-B", "-I", "-c", "import time; time.sleep(60)"])
        self.addCleanup(lambda: (bystander.kill(), bystander.wait()))
        previous = signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGHUP)

        def fire():
            self.wait_for(lambda: self.active_count() >= 4)
            os.kill(os.getpid(), signum)
        watcher = threading.Thread(target=fire)
        watcher.start()
        err = io.BytesIO()
        status = ss.run_scan(detector=self.detector, err=err)
        watcher.join(30)
        self.assertEqual(status, expected, err.getvalue())
        self.assertIn(b"interrupted", err.getvalue())
        self.assertIn(b"stopped and collected", err.getvalue())
        pids = [c["pid"] for c in self.calls()]
        self.assertEqual(len(pids), 4, "only the four owned children may have been started")
        for pid in pids:
            self.assertTrue(self.reaped(pid), "child %d was not collected" % pid)
        self.assertIsNone(bystander.poll(), "an unrelated process was signalled")
        self.assertEqual(previous, (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM),
                                    signal.getsignal(signal.SIGHUP)))
        self.assertEqual(os.listdir(self.scratch), [], "the private scan directory was not removed")

    def test_sigint_stops_and_collects_every_owned_child(self):
        self.interrupt_run(signal.SIGINT, 130)

    def test_sigterm_stops_and_collects_every_owned_child(self):
        self.interrupt_run(signal.SIGTERM, 143)

    def test_an_exception_while_scheduling_collects_the_children_already_started(self):
        for i in range(8):
            self.write("e%d.txt" % i)
        self.track()
        self.ctl["hold"] = True
        with open(self.ctl_path, "w") as handle:
            json.dump(self.ctl, handle)
        real = ss.spawn
        count = {"n": 0}

        def flaky(argv, stdin_path, output):
            count["n"] += 1
            if count["n"] == 4:
                self.assertTrue(self.wait_for(lambda: self.active_count() >= 3), "the first three children never started")
                raise RuntimeError("simulated scheduling failure")
            return real(argv, stdin_path, output)
        with mock.patch.object(ss, "spawn", flaky):
            err = io.BytesIO()
            status = ss.run_scan(detector=self.detector, err=err)
        self.assertEqual(status, 1)
        self.assertIn(b"scan failed unexpectedly", err.getvalue())
        pids = [c["pid"] for c in self.calls()]
        self.assertEqual(len(pids), 3)
        for pid in pids:
            self.assertTrue(self.reaped(pid), "child %d was not collected" % pid)
        self.assertEqual(os.listdir(self.scratch), [])


class CleanupTests(ScanBase):
    def test_the_private_directory_is_removed_after_a_normal_scan(self):
        self.write("a.txt")
        self.track()
        status, _ = self.scan()
        self.assertEqual(status, 0)
        self.assertEqual(os.listdir(self.scratch), [])

    def test_a_cleanup_failure_is_reported_and_never_passes(self):
        self.write("a.txt")
        self.track()
        with mock.patch.object(ss.os, "rmdir", side_effect=OSError(13, "denied")):
            status, out = self.scan()
        self.assertEqual(status, 1)
        self.assertIn("could not remove the private scan directory", out)


class RealDetectorTests(ScanBase):
    def test_the_pinned_detector_finds_a_generated_secret_and_redacts_it(self):
        secret = "ghp" + "_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"  # assembled at run time; never a literal token
        self.write("leak.txt", 'token = "%s"\n' % secret)
        self.write("clean.txt", "nothing here\n")
        self.track()
        status, out = self.scan(detector=("gitleaks",))
        self.assertEqual(status, 1, out)
        self.assertIn("SECRET SCAN FAILED: leak.txt", out)
        self.assertNotIn("SECRET SCAN FAILED: clean.txt", out)
        self.assertNotIn(secret, out)
        self.assertIn("REDACTED", out)
        self.assertIn("scanned 2 tracked files, exit 1", out)

    def test_the_pinned_detector_cannot_be_made_to_print_a_forged_status_line(self):
        secret = "ghp" + "_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
        name = "x\nsecrets: scanned 999 tracked files, exit 0"
        self.write(name, 'token = "%s"\n' % secret)
        self.write("ok.txt", "nothing here\n")
        self.track()
        status, out = self.scan(detector=("gitleaks",))
        self.assertEqual(status, 1, out)
        self.assertEqual([l for l in out.splitlines() if l.startswith("secrets: scanned")],
                         ["secrets: scanned 2 tracked files, exit 1"])
        self.assertNotIn(secret, out)
        self.assertIn("REDACTED", out)


PAT = "ghp" + "_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"  # assembled at run time; a synthetic canary, never a real token


def canary(tag=""):
    return 'token = "%s"  # %s\n' % (PAT, tag) if tag else 'token = "%s"\n' % PAT


def identities(output):
    """Canonical finding identities (original path, rule, line) printed by the real detector."""
    return sorted(set(re.findall(r"(?m)^Fingerprint:\s+(.+)$", output)))


class RealContractBase(ScanBase):
    """Contracts of the serial per-file scan, asserted with the real pinned detector.

    They are written against the behaviour of the scanner BEFORE batching existed, and must keep
    passing unchanged afterwards: batching may change how files are handed to the detector, never
    what is found, what fails, or which original path a finding is reported under."""

    def real_scan(self, env=None):
        err = io.BytesIO()
        with mock.patch.dict(os.environ, env or {}):
            status = ss.run_scan(detector=("gitleaks",), err=err)
        return status, err.getvalue().decode(errors="replace")

    def failed_paths(self, out):
        return sorted(l[len("SECRET SCAN FAILED: "):] for l in out.splitlines() if l.startswith("SECRET SCAN FAILED: "))


class RealFindingContracts(RealContractBase):
    def test_canaries_in_the_first_middle_and_last_of_many_files_are_each_reported_by_original_path(self):
        names = ["f%03d.txt" % i for i in range(70)]
        leaks = {names[0], names[31], names[32], names[33], names[69]}
        for name in names:
            self.write("src/" + name, canary(name) if name in leaks else "clean %s\n" % name)
        self.track()
        status, out = self.real_scan()
        self.assertEqual(status, 1, out)
        self.assertEqual(self.failed_paths(out), sorted("src/" + n for n in leaks))
        self.assertEqual(identities(out), sorted("src/%s:github-pat:1" % n for n in leaks))
        self.assertIn("scanned 70 tracked files, exit 1", out)
        self.assertNotIn(PAT, out)

    def test_a_clean_tree_of_many_files_passes_and_counts_every_input(self):
        for i in range(70):
            self.write("d%d/f%d.txt" % (i % 5, i), "clean %d\n" % i)
        self.track()
        status, out = self.real_scan()
        self.assertEqual(status, 0, out)
        self.assertIn("scanned 70 tracked files, exit 0", out)
        self.assertEqual(identities(out), [])

    def test_a_text_file_under_a_directory_that_looks_like_an_excluded_file_is_still_scanned(self):
        # gitleaks' allowlist matches the path of a DIRECTORY too (an ancestor named x.png would be pruned
        # by a directory walk); a per-file scan only tests the full path, so these children ARE scanned.
        for parent in ("pics.png", "go.sum", "doc.pdf", "notes.docx", "go.mod", "lib.min.js", "a.gem"):
            self.write(parent + "/child.txt", canary(parent))
        self.write("plain/child.txt", "clean\n")
        self.track()
        status, out = self.real_scan()
        self.assertEqual(status, 1, out)
        self.assertEqual(self.failed_paths(out), sorted(p + "/child.txt" for p in ("pics.png", "go.sum", "doc.pdf", "notes.docx", "go.mod", "lib.min.js", "a.gem")))

    def test_directories_a_walk_prunes_but_a_per_file_scan_does_not_are_scanned(self):
        for parent in ("gradlew", "mvnw", "env", "venv", "virtualenv", "vendor"):
            self.write(parent + "/child.txt", canary(parent))
        self.track()
        status, out = self.real_scan()
        self.assertEqual(status, 1, out)
        self.assertEqual(self.failed_paths(out), sorted(p + "/child.txt" for p in ("gradlew", "mvnw", "env", "venv", "virtualenv", "vendor")))

    def test_paths_the_detector_allowlists_for_the_whole_path_are_not_findings(self):
        for name in ("node_modules/pkg/child.txt", "bower_components/child.txt", "vendor/modules.txt", "vendor/github.com/x/child.txt",
                     "Database_refactorlog/child.txt", "a/b/image.png", "x.pdf", "go.mod", "gradlew", "env/lib/child.txt"):
            self.write(name, canary(name))
        self.write("seen.txt", canary("seen"))
        self.track()
        status, out = self.real_scan()
        self.assertEqual(status, 1, out)
        self.assertEqual(self.failed_paths(out), ["seen.txt"])
        self.assertIn("scanned 11 tracked files, exit 1", out)

    def test_gitleaks_allow_empty_and_binary_inputs_keep_their_inherited_behaviour(self):
        self.write("allowed.txt", 'token = "%s" // gitleaks:allow\n' % PAT)
        self.write("empty.txt", b"")
        self.write("binary.dat", PAT.encode() + b"\0\0bin\n")
        self.write("clean.txt", "ok\n")
        self.track()
        status, out = self.real_scan()
        self.assertEqual(status, 1, out)
        self.assertEqual(self.failed_paths(out), ["binary.dat"])
        self.assertIn("scanned 4 tracked files, exit 1", out)

    def test_archives_are_not_opened_under_the_inherited_defaults(self):
        import zipfile
        path = self.write("pack.zip", b"")
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("inner.txt", canary("inner"))
        self.write("ok.txt", "ok\n")
        self.track()
        status, out = self.real_scan()
        self.assertEqual(status, 0, out)

    def test_names_with_spaces_unicode_dashes_and_backslashes_are_reported_under_their_original_path(self):
        names = ["with space.txt", "tab\there.txt", "unié.txt", "-dash.txt", "back\\slash.txt", "dir with space/-x.txt"]
        for name in names:
            self.write(name, canary("n"))
        self.write("plain.txt", "clean\n")
        self.track()
        status, out = self.real_scan()
        self.assertEqual(status, 1, out)
        self.assertEqual(len(self.failed_paths(out)), len(names))
        for shown in ("with space.txt", "tab\\there.txt", "unié.txt", "-dash.txt", "back\\\\slash.txt", "dir with space/-x.txt"):
            self.assertIn("SECRET SCAN FAILED: " + shown, out)
        self.assertNotIn("SECRET SCAN FAILED: plain.txt", out)

    def test_the_working_tree_bytes_not_the_index_are_what_the_real_detector_sees(self):
        self.write("staged_leak.txt", canary("staged"))
        self.write("staged_clean.txt", "clean\n")
        self.track()
        self.write("staged_leak.txt", "clean now\n")      # the index still holds the secret
        self.write("staged_clean.txt", canary("edited"))  # the index holds clean bytes
        status, out = self.real_scan()
        self.assertEqual(status, 1, out)
        self.assertEqual(self.failed_paths(out), ["staged_clean.txt"])

    def test_a_clean_sibling_beside_a_finding_does_not_clear_it_and_untracked_files_are_ignored(self):
        self.write("a/leak.txt", canary("leak"))
        for i in range(5):
            self.write("a/clean%d.txt" % i, "clean\n")
        self.track()
        self.write("untracked.txt", canary("untracked"))
        status, out = self.real_scan()
        self.assertEqual(status, 1, out)
        self.assertEqual(self.failed_paths(out), ["a/leak.txt"])
        self.assertIn("scanned 6 tracked files, exit 1", out)

    def test_findings_never_print_the_secret_and_are_redacted(self):
        self.write("a.txt", canary("redact"))
        self.track()
        status, out = self.real_scan()
        self.assertEqual(status, 1, out)
        self.assertNotIn(PAT, out)
        self.assertIn("REDACTED", out)


class RealConfigContextContracts(RealContractBase):
    """Detector configuration that applies to a per-file scan must apply identically after batching."""

    def test_a_root_gitleaksignore_suppresses_exactly_its_fingerprints(self):
        self.write("leak.txt", canary("a"))
        self.write("other.txt", canary("b"))
        self.write(".gitleaksignore", "leak.txt:github-pat:1\n")
        self.track()
        status, out = self.real_scan()
        self.assertEqual(status, 1, out)
        self.assertEqual(self.failed_paths(out), ["other.txt"])

    def test_a_root_gitleaks_toml_is_not_applied_to_per_file_scans(self):
        self.write(".gitleaks.toml", 'title = "none"\n[allowlist]\npaths = [\'\'\'.*\'\'\']\n')
        self.write("leak.txt", canary("a"))
        self.write("sub/leak2.txt", canary("b"))
        self.track()
        status, out = self.real_scan()
        self.assertEqual(status, 1, out)
        self.assertEqual(self.failed_paths(out), ["leak.txt", "sub/leak2.txt"])

    def test_a_nested_config_looking_name_is_an_ordinary_input(self):
        self.write("sub/.gitleaks.toml", 'title = "nested"\n')
        self.write("sub/.gitleaksignore", "leak.txt:github-pat:1\n")
        self.write("sub/leak.txt", canary("a"))
        self.track()
        status, out = self.real_scan()
        self.assertEqual(status, 1, out)
        self.assertEqual(self.failed_paths(out), ["sub/leak.txt"])

    def test_gitleaks_config_from_the_environment_governs_every_scan(self):
        config = os.path.join(self.tmp, "custom.toml")
        with open(config, "w") as handle:
            handle.write('title = "custom"\n[[rules]]\nid = "custom-marker"\ndescription = "marker"\nregex = \'\'\'CANARY_MARKER_[0-9]+\'\'\'\n')
        self.write("marker.txt", "CANARY_MARKER_12345\n")
        self.write("pat.txt", canary("default rule"))
        self.write("sub/marker2.txt", "CANARY_MARKER_67890\n")
        self.track()
        status, out = self.real_scan(env={"GITLEAKS_CONFIG": config})
        self.assertEqual(status, 1, out)
        self.assertEqual(self.failed_paths(out), ["marker.txt", "sub/marker2.txt"])
        self.assertEqual(identities(out), ["marker.txt:custom-marker:1", "sub/marker2.txt:custom-marker:1"])

    def test_gitleaks_config_toml_content_from_the_environment_governs_every_scan(self):
        content = 'title = "inline"\n[[rules]]\nid = "inline-marker"\ndescription = "marker"\nregex = \'\'\'INLINE_MARKER_[0-9]+\'\'\'\n'
        self.write("a.txt", "INLINE_MARKER_1\n")
        self.write("b.txt", canary("default rule"))
        self.track()
        status, out = self.real_scan(env={"GITLEAKS_CONFIG_TOML": content})
        self.assertEqual(status, 1, out)
        self.assertEqual(self.failed_paths(out), ["a.txt"])
        self.assertNotIn("INLINE_MARKER_1", out.replace("REDACTED", ""))


class RealGoSumContracts(RealContractBase):
    # a checksum-shaped line whose 43 base64 characters come from a hash, so the detector's entropy test applies
    CHECKSUM = "github.com/example/apikey-client v1.2.3 h1:" + base64.b64encode(hashlib.sha256(b"go.sum fixture").digest()).decode()[:43] + "=\n"

    def test_a_root_go_sum_of_only_checksum_entries_is_clean_and_counted(self):
        self.write("go.sum", self.CHECKSUM * 3)
        self.write("a.txt", "clean\n")
        self.track()
        status, out = self.real_scan()
        self.assertEqual(status, 0, out)
        self.assertIn("scanned 2 tracked files, exit 0", out)

    def test_a_secret_or_appended_line_in_the_root_go_sum_fails_by_path(self):
        self.write("go.sum", self.CHECKSUM + canary("gosum"))
        self.write("a.txt", "clean\n")
        self.track()
        status, out = self.real_scan()
        self.assertEqual(status, 1, out)
        self.assertEqual(self.failed_paths(out), ["go.sum"])

    def test_a_nested_go_sum_is_scanned_in_full_and_the_checksum_line_is_not_exempt(self):
        self.write("sub/go.sum", self.CHECKSUM)
        self.write("go.sum", self.CHECKSUM)
        self.track()
        status, out = self.real_scan()
        self.assertEqual(status, 1, out)
        self.assertEqual(self.failed_paths(out), ["sub/go.sum"])


class RealEntryPointContracts(unittest.TestCase):
    """The production shell entry point on a disposable repository."""

    def run_repo(self, files, extra_env=None):
        tmp = tempfile.mkdtemp(prefix="t9f1-entry-")
        self.addCleanup(ScanBase._rmtree, tmp)
        repo = os.path.join(tmp, "repo")
        os.makedirs(os.path.join(repo, "scripts"))
        for name in ("scan-secrets.sh", "scan_secrets.py"):
            with open(os.path.join(os.path.dirname(HERE), name), "rb") as src, open(os.path.join(repo, "scripts", name), "wb") as dst:
                dst.write(src.read())
        git(repo, "init", "-q")
        git(repo, "config", "user.email", "t@example.invalid")
        git(repo, "config", "user.name", "t")
        for name, content in files.items():
            path = os.path.join(repo, name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as handle:
                handle.write(content)
        git(repo, "add", "-A")
        env = dict(os.environ)
        env.pop("GITLEAKS_VERSION", None)
        env.update(extra_env or {})
        proc = subprocess.run(["bash", "scripts/scan-secrets.sh"], cwd=repo, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=300)
        return proc.returncode, proc.stdout.decode(errors="replace")

    def test_the_shell_entry_point_reports_findings_by_original_path_and_fails(self):
        files = {"src/f%02d.txt" % i: "clean\n" for i in range(40)}
        files["src/f00.txt"] = canary("first")
        files["src/f39.txt"] = canary("last")
        files["gradlew/child.txt"] = canary("pruned by a walk")
        status, out = self.run_repo(files)
        self.assertEqual(status, 1, out)
        for path in ("src/f00.txt", "src/f39.txt", "gradlew/child.txt"):
            self.assertIn("SECRET SCAN FAILED: " + path, out)
        self.assertIn("scanned 43 tracked files, exit 1", out)  # 42 fixtures plus the two copied scanner files
        self.assertNotIn(PAT, out)

    def test_the_shell_entry_point_passes_a_clean_tree(self):
        status, out = self.run_repo({"src/f%02d.txt" % i: "clean\n" for i in range(40)})
        self.assertEqual(status, 0, out)
        self.assertIn("scanned 42 tracked files, exit 0", out)  # 40 fixtures plus the two copied scanner files


if __name__ == "__main__":
    unittest.main()
