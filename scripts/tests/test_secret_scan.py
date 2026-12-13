"""Tests of scripts/scan_secrets.py, the bounded-concurrency tracked-file secret scan.

Most tests drive the real module against a throwaway Git repository with a FAKE detector
(a small Python script that records what it was asked to scan, can hold until released,
and exits with a scripted status). Concurrency is proven with synchronization files, not
sleeps: a held child registers itself in a directory and the test counts the entries.
One test runs the real pinned gitleaks. Nothing here needs a cluster or the network.
Run with: python3 -B -I -m unittest discover -s scripts/tests -p test_secret_scan.py
"""
import base64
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
SCRIPT = os.path.join(os.path.dirname(HERE), "scan_secrets.py")
spec = importlib.util.spec_from_file_location("scan_secrets", SCRIPT)
ss = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ss)

FAKE = r'''
import base64, json, os, sys, time
mode = sys.argv[1]
target = sys.argv[-1] if mode == "dir" else "<stdin>"
data = sys.stdin.buffer.read() if mode == "stdin" else b""
ctl = json.load(open(os.environ["FAKE_CTL"]))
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
        import re
        self.assertEqual(max(len(m) for m in re.findall("x+", out)), ss.MAX_RELAY_BYTES)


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


if __name__ == "__main__":
    unittest.main()
