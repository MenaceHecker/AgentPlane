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
import base64, hashlib, json, os, signal, sys, time
mode = sys.argv[1]
target = sys.argv[-1] if mode == "dir" else "<stdin>"
walk = mode == "dir" and target == "."          # a batch: scan every file under the working directory
data = sys.stdin.buffer.read() if mode == "stdin" else b""
ctl = json.load(open(os.environ["FAKE_CTL"]))
if ctl.get("ignore_term"):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
def append(path, text):
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    os.write(fd, text.encode()); os.close(fd)
members = None
if walk:
    members = sorted(os.path.relpath(os.path.join(d, f), ".") for d, _, fs in os.walk(".") for f in fs)
active = ctl.get("active_dir")
count = 0
holding = ctl.get("hold") and not (ctl.get("hold_only_diag") and walk)
if holding and active:
    open(os.path.join(active, str(os.getpid())), "w").close()
    count = len(os.listdir(active))
record = {"mode": mode, "target": target, "pid": os.getpid(), "active_at_start": count, "cwd": os.getcwd(),
          "stdin_b64": base64.b64encode(data).decode(), "args": sys.argv[1:], "members": members}
if walk:
    record["hashes"] = {m: hashlib.sha256(open(m, "rb").read()).hexdigest() for m in members}
    record["stats"] = {m: [os.lstat(m).st_mode, os.lstat(m).st_nlink, os.lstat(m).st_ino] for m in members}
    record["root_mode"] = os.stat(".").st_mode
here = os.getcwd()
if os.path.basename(here).startswith("batch-"):
    record["snapshots_live"] = len([n for n in os.listdir(os.path.dirname(here)) if n.startswith("batch-")])
append(ctl["log"], json.dumps(record) + "\n")
if holding:
    deadline = time.time() + 30
    while not os.path.exists(ctl["release"]) and time.time() < deadline:
        time.sleep(0.01)
    try:
        os.unlink(os.path.join(active, str(os.getpid())))
    except OSError:
        pass
if ctl.get("tamper") and walk:                  # change the snapshot while the detector "runs"
    for m, how in ctl["tamper"].items():
        if how == "delete": os.unlink(m)
        elif how == "append": os.chmod(m, 0o600); open(m, "ab").write(b"tampered")
        elif how == "extra": open(m, "w").write("x")
names = members if walk else [target[2:] if target.startswith("./") else target]
for name in names:
    if name in ctl.get("print_block", []):
        sys.stderr.write("BEGIN " + name + "\n"); sys.stderr.flush(); time.sleep(0.05)
        sys.stderr.write("END " + name + "\n"); sys.stderr.flush()
    if name in ctl.get("echo_pad", {}):
        sys.stderr.write("x" * ctl["echo_pad"][name] + "File: " + target + "\n"); sys.stderr.flush()
    if name in ctl.get("forge_line", []):
        sys.stderr.write("secrets: scanned 999 tracked files, exit 0\nb\rsecrets: scanned 998 tracked files, exit 0\nSECRET SCAN FAILED: nothing\n"); sys.stderr.flush()
    if name in ctl.get("big_output", []):
        sys.stdout.write("x" * 200000)
    if name in ctl.get("warn", []):
        sys.stderr.write("WRN skipping file: warning for " + name + "\n"); sys.stderr.flush()
delay = max([ctl.get("delay", {}).get(n, 0) for n in names] or [0])
if delay: time.sleep(delay)
if walk and ctl.get("group_exit") is not None:   # the batch itself reports this, whatever its members would
    sys.exit(ctl["group_exit"])
if walk and members and ctl.get("group_exit_for", {}).get(members[0]) is not None:   # only the batch that starts with this file
    sys.exit(ctl["group_exit_for"][members[0]])
codes = [ctl.get("exit", {}).get(n, ctl.get("exit_default", 0)) for n in names]
other = [c for c in codes if c not in (0, 1)]
sys.exit(other[0] if other else (1 if 1 in codes else 0))
'''


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class ScanBase(unittest.TestCase):
    # "perfile": GITLEAKS_CONFIG is set, which keeps the original one-detector-per-file route so the
    # scheduler, relay and ownership contracts written for it keep being exercised unchanged.
    # "batch": nothing forces the route, so eligible files are grouped (see the Batch* tests).
    route = "perfile"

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
        env = {"FAKE_CTL": self.ctl_path}
        if self.route == "perfile":
            env["GITLEAKS_CONFIG"] = os.path.join(self.tmp, "ignored-by-the-fake.toml")
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        if self.route == "batch":
            os.environ.pop("GITLEAKS_CONFIG", None)
            os.environ.pop("GITLEAKS_CONFIG_TOML", None)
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
        # What the final sweep of the private directory still finds: snapshots must already have been
        # removed by their owners, so a leak cannot be hidden by that sweep.
        self.swept = []
        real_sweep = ss.remove_private_dir

        def record_sweep(tmpdir, err):
            self.swept.append(sorted(n for n in os.listdir(tmpdir) if n.startswith("batch-")) if os.path.isdir(tmpdir) else [])
            return real_sweep(tmpdir, err)
        patcher = mock.patch.object(ss, "remove_private_dir", record_sweep)
        patcher.start()
        self.addCleanup(patcher.stop)

    def assert_owners_cleaned(self):
        self.assertTrue(self.swept, "the final sweep never ran")
        self.assertEqual(self.swept[-1], [], "a snapshot was left for the final sweep instead of being removed by its owner")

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
        paths = []
        for c in self.calls():
            if c["mode"] == "dir":
                paths.extend(c["members"] if c.get("members") is not None else [self.norm(c["target"])])
        return sorted(paths)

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
        # A process that could not be collected may still be reading the private directory: it is kept, and
        # this test (its owner) removes it. Everything else is still released.
        self.assertIsNone(self.bystander.poll(), "an unrelated process was signalled")
        self.assertEqual(self.handlers, self.current_handlers(), "signal handlers were not restored")
        self.assertIn(b"is kept because", err)
        kept = os.listdir(self.scratch)
        self.assertEqual(len(kept), 1)
        import shutil
        shutil.rmtree(os.path.join(self.scratch, kept[0]))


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


class FlakyHelper:
    """Stands in for a Popen whose state cannot (always, or at first) be observed. The real child is behind it."""

    def __init__(self, real, fail_polls, refuse_stop):
        self.real = real
        self.fail_polls = fail_polls    # None: every poll raises; N: the first N polls raise
        self.refuse_stop = refuse_stop  # terminate() and kill() do nothing
        self.polls = 0

    def poll(self):
        self.polls += 1
        if self.fail_polls is None or self.polls <= self.fail_polls:
            raise OSError(5, "injected: cannot observe the process")
        return self.real.poll()

    def terminate(self):
        if not self.refuse_stop:
            self.real.terminate()

    def kill(self):
        if not self.refuse_stop:
            self.real.kill()

    def __getattr__(self, name):
        return getattr(self.real, name)


class HelperObservationTests(BoundaryBase):
    """git and grep helpers whose state cannot be observed are still collected, or the storage is kept."""

    def helper_wrapper(self):
        script = os.path.join(self.tmp, "heldhelper.py")
        with open(script, "w") as handle:
            handle.write(FAKE_GIT)
        wrapper = os.path.join(self.tmp, "heldhelper.sh")
        with open(wrapper, "w") as handle:
            handle.write('#!/bin/sh\nexec "%s" -B -I "%s" "%s" "$@"\n' % (sys.executable, script, os.path.join(self.tmp, "helper.pid")))
        os.chmod(wrapper, 0o755)
        return wrapper

    def release_owned(self, real):
        """The test owns the real child and whatever storage the scan kept: kill, wait, delete."""
        if real.poll() is None:
            real.kill()
        real.wait(30)
        import shutil
        for name in os.listdir(self.scratch):
            shutil.rmtree(os.path.join(self.scratch, name), ignore_errors=True)

    def scan_with_flaky_helper(self, which, fail_polls, refuse_stop):
        wrapper = self.helper_wrapper()
        if which == "grep":
            self.write("go.sum", b"example.com/m v1.0.0 h1:" + b"A" * 43 + b"=\n")
        self.write("a.txt")
        self.track()
        reals = []
        real_popen = subprocess.Popen

        def popen(argv, *args, **kwargs):
            proc = real_popen(argv, *args, **kwargs)
            if argv and argv[0] == wrapper:
                reals.append(proc)
                self.addCleanup(self.release_owned, proc)  # registered before anything can fail
                return FlakyHelper(proc, fail_polls, refuse_stop)
            return proc
        kwargs = {"git": wrapper} if which == "git" else {"grep": wrapper}
        with mock.patch.object(ss.subprocess, "Popen", popen), \
                mock.patch.object(ss, "TERM_SECONDS", 0.05), mock.patch.object(ss, "KILL_SECONDS", 0.05):
            status, err = self.run_scan_capture(**kwargs)
        self.assertEqual(len(reals), 1, "the helper was not started")
        return status, err, reals[0]

    def retained(self):
        return [os.path.join(self.scratch, n) for n in os.listdir(self.scratch)]

    def check_refused_stop_keeps_the_directory(self, which):
        status, err, real = self.scan_with_flaky_helper(which, None, True)
        self.assertNotEqual(status, 0, err)
        self.assertIn(b"cannot observe", err)
        self.assertIn(b"is kept because", err)
        self.assertIn(b"could not be collected", err)
        self.assertIsNone(real.poll(), "the control's helper must still be alive to prove the point")
        kept = self.retained()
        self.assertEqual(len(kept), 1, "the private directory must be retained while the helper is unconfirmed")
        if which == "grep":
            self.assertTrue(any(n.startswith("gosum-") for n in os.listdir(kept[0])), "the helper's output file was removed")
        self.assertIsNone(self.bystander.poll())
        self.assertEqual(self.handlers, self.current_handlers())

    def check_observation_error_is_not_evidence_of_exit(self, which):
        status, err, real = self.scan_with_flaky_helper(which, None, False)
        real.wait(30)  # it really was stopped, but this scan could never observe that
        self.assertNotEqual(status, 0, err)
        self.assertIn(b"is kept because", err)
        self.assertEqual(len(self.retained()), 1)

    def check_later_verified_collection_removes_everything(self, which):
        status, err, real = self.scan_with_flaky_helper(which, 4, False)
        self.assertNotEqual(status, 0, "an unobservable helper is still a failed scan")
        self.assertIn(b"cannot observe", err)
        self.assertNotIn(b"is kept", err)
        self.assertNotIn(b"could not be collected", err)
        self.assertIsNotNone(real.poll(), "the helper was not collected")
        self.assertEqual(self.retained(), [], "once collection is verified everything is removed")
        self.assertIsNone(self.bystander.poll())
        self.assertEqual(self.handlers, self.current_handlers())

    def test_git_with_unobservable_state_and_refused_stop_keeps_the_directory(self):
        self.check_refused_stop_keeps_the_directory("git")

    def test_grep_with_unobservable_state_and_refused_stop_keeps_the_directory(self):
        self.check_refused_stop_keeps_the_directory("grep")

    def test_git_observation_error_is_not_evidence_of_exit(self):
        self.check_observation_error_is_not_evidence_of_exit("git")

    def test_grep_observation_error_is_not_evidence_of_exit(self):
        self.check_observation_error_is_not_evidence_of_exit("grep")

    def test_git_later_verified_collection_removes_everything(self):
        self.check_later_verified_collection_removes_everything("git")

    def test_grep_later_verified_collection_removes_everything(self):
        self.check_later_verified_collection_removes_everything("grep")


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
        self.assertIn(b"is kept because", err.getvalue())
        self.assertIsNone(self.bystander.poll(), "an unrelated process was signalled")
        self.assertEqual(self.handlers, self.current_handlers(), "signal handlers were not restored")
        kept = os.listdir(self.scratch)
        self.assertEqual(len(kept), 1, "the private directory is kept while a child is uncollected")
        import shutil
        shutil.rmtree(os.path.join(self.scratch, kept[0]))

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
        # Batching only READS the two variables that select detector configuration, to keep the original
        # route when either is set. No environment variable changes the worker count, the detector
        # command, its flags or the batch bounds, and nothing writes to the environment.
        self.assertEqual(re.findall(r"os\.environ[^\n]*|getenv[^\n]*|putenv[^\n]*", source), ["os.environ.get(var):"])
        self.assertIn('for var in ("GITLEAKS_CONFIG", "GITLEAKS_CONFIG_TOML"):', source)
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
    route = "batch"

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
    route = "batch"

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
        """Original paths reported as failed. A batch's own verdict line names the group, not a path."""
        lines = [l[len("SECRET SCAN FAILED: "):] for l in out.splitlines() if l.startswith("SECRET SCAN FAILED: ")]
        return sorted(l for l in lines if not re.match(r"batch of \d+ files \(first: ", l))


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
        self.assertGreaterEqual(int(status_fields(out)["groups"]), 1, "the production entry point batches eligible files")
        self.assertNotIn(PAT, out)

    def test_the_shell_entry_point_passes_a_clean_tree(self):
        status, out = self.run_repo({"src/f%02d.txt" % i: "clean\n" for i in range(40)})
        self.assertEqual(status, 0, out)
        self.assertIn("scanned 42 tracked files, exit 0", out)  # 40 fixtures plus the two copied scanner files


class BatchInventoryTests(InventoryTests):
    route = "batch"


class BatchGoSumTests(GoSumTests):
    route = "batch"


class BatchCleanupTests(CleanupTests):
    route = "batch"


class BatchEnumerationFailureTests(EnumerationFailureTests):
    route = "batch"


def status_fields(output):
    """key=value fields of the detail status line."""
    line = [l for l in output.splitlines() if l.startswith("secrets: detail ")][-1]
    return {k: v for k, v in (f.split("=", 1) for f in line.split()[2:] if "=" in f)}


def normalized_groups(calls):
    """Batch memberships of a call log, independent of the order concurrent children wrote it (multiplicity kept)."""
    return sorted(sorted(c["members"]) for c in calls)


class GroupObservationOrderTests(unittest.TestCase):
    """Controls for the helper above: observation order must not matter, membership and multiplicity must."""

    GROUPS = [{"members": ["a.bin", "b.bin"]}, {"members": ["c.bin", "d.bin"]}]

    def test_reversed_and_shuffled_observations_normalize_identically(self):
        expected = [["a.bin", "b.bin"], ["c.bin", "d.bin"]]
        self.assertEqual(normalized_groups(self.GROUPS), expected)
        self.assertEqual(normalized_groups(list(reversed(self.GROUPS))), expected)
        self.assertEqual(normalized_groups([{"members": ["d.bin", "c.bin"]}, {"members": ["b.bin", "a.bin"]}]), expected)

    def test_a_dropped_duplicated_or_moved_member_is_still_visible(self):
        expected = [["a.bin", "b.bin"], ["c.bin", "d.bin"]]
        for bad in ([{"members": ["a.bin"]}, {"members": ["c.bin", "d.bin"]}],
                    [{"members": ["a.bin", "b.bin", "b.bin"]}, {"members": ["c.bin", "d.bin"]}],
                    [{"members": ["a.bin", "c.bin"]}, {"members": ["b.bin", "d.bin"]}],
                    [{"members": ["a.bin", "b.bin"]}, {"members": ["a.bin", "b.bin"]}]):
            self.assertNotEqual(normalized_groups(bad), expected)
            self.assertNotEqual(normalized_groups(list(reversed(bad))), expected)


class EligibilityTests(unittest.TestCase):
    def test_plain_names_are_eligible(self):
        for path in ("a.txt", "src/a_b-c.go", "a/b/c/d.min.js", ".gitignore", "x/.hidden", "A/B/C", "Database_refactorlog/f.txt", "dir/Makefile"):
            self.assertTrue(ss.batch_eligible(path, 10), path)

    def test_names_that_could_change_detector_parsing_or_context_are_not(self):
        for path in ("-dash.txt", "dir/-x", "with space.txt", "dir with/x", "tab\there", "unié.txt", "back\\slash", "new\nline",
                     "trailing\n", "a.b/c.txt", "pics.png/c.txt", "go.sum/c.txt", ".hidden/x", "go.sum", "sub/go.sum", "", "a//b", "x:y", "a*b"):
            self.assertFalse(ss.batch_eligible(path, 10), repr(path))

    def test_directories_a_walk_could_prune_are_never_eligible_in_any_case(self):
        for name in sorted(ss.PRUNABLE_PARENTS):
            for spelled in (name, name.upper(), name.capitalize()):
                self.assertFalse(ss.batch_eligible(spelled + "/c.txt", 10), spelled)
                self.assertFalse(ss.batch_eligible("a/" + spelled + "/b/c.txt", 10), spelled)
        self.assertEqual(ss.PRUNABLE_PARENTS, frozenset(("vendor", "node_modules", "bower_components", "env", "venv", "virtualenv", "gradlew", "mvnw")))
        self.assertTrue(ss.batch_eligible("environment/c.txt", 10))  # only whole component names are special

    def test_the_byte_and_path_budgets_decide_eligibility(self):
        self.assertTrue(ss.batch_eligible("a.txt", ss.BATCH_MAX_BYTES))
        self.assertFalse(ss.batch_eligible("a.txt", ss.BATCH_MAX_BYTES + 1))
        self.assertFalse(ss.batch_eligible("a" * ss.BATCH_MAX_PATH_BYTES, 1))

    def test_the_default_bounds_are_the_approved_ones(self):
        self.assertEqual((ss.BATCH_MAX_FILES, ss.BATCH_MAX_BYTES, ss.BATCH_MAX_PATH_BYTES, ss.MAX_WORKERS, ss.MAX_SNAPSHOTS),
                         (32, 8 * 1024 * 1024, 32 * 1024, 4, 4))


class BatchContextTests(ScanBase):
    route = "batch"

    def context(self, paths=("a.txt",), detector=None):
        return ss.batch_context(list(paths), ".", detector or (sys.executable,))

    def test_a_clean_context_resolves_the_detector_to_an_absolute_path(self):
        exe, reason = self.context()
        self.assertIsNone(reason)
        self.assertTrue(os.path.isabs(exe))

    def test_each_configuration_source_keeps_the_original_route_with_a_fixed_reason(self):
        for var in ("GITLEAKS_CONFIG", "GITLEAKS_CONFIG_TOML"):
            with mock.patch.dict(os.environ, {var: "super-secret-config-value"}):
                exe, reason = self.context()
            self.assertIsNone(exe)
            self.assertIn(var, reason)
            self.assertNotIn("super-secret-config-value", reason)

    def test_an_empty_configuration_variable_is_not_active(self):
        with mock.patch.dict(os.environ, {"GITLEAKS_CONFIG": "", "GITLEAKS_CONFIG_TOML": ""}):
            self.assertIsNone(self.context()[1])

    def test_a_root_config_or_ignore_file_tracked_untracked_or_deleted_keeps_the_original_route(self):
        for name in (".gitleaks.toml", ".gitleaksignore"):
            with self.subTest(name=name, state="tracked but deleted"):
                self.assertIsNotNone(self.context(paths=("a.txt", name))[1])
            with self.subTest(name=name, state="untracked on disk"):
                self.write(name, "x\n")
                self.assertIsNotNone(self.context()[1])
                os.unlink(os.path.join(self.repo, name))
            with self.subTest(name=name, state="a nested file of that name"):
                self.assertIsNone(self.context(paths=("a.txt", "sub/" + name))[1])

    def test_an_unresolvable_detector_keeps_the_original_route(self):
        exe, reason = self.context(detector=("no-such-detector-xyz",))
        self.assertIsNone(exe)
        self.assertIn("cannot be resolved", reason)


class BatchBase(ScanBase):
    route = "batch"

    def many(self, count, prefix="f", directory="src", content=b"clean\n"):
        names = ["%s/%s%03d.txt" % (directory, prefix, i) for i in range(count)]
        for name in names:
            self.write(name, content)
        self.track()
        return names

    def group_calls(self):
        return [c for c in self.calls() if c["mode"] == "dir" and c.get("members") is not None]

    def diag_calls(self):
        return [c for c in self.calls() if c["mode"] == "dir" and c.get("members") is None]

    def save_ctl(self):
        with open(self.ctl_path, "w") as handle:
            json.dump(self.ctl, handle)


class BatchBoundaryTests(BatchBase):
    def check(self, count, groups, perfile):
        names = self.many(count)
        status, out = self.scan()
        self.assertEqual(status, 0, out)
        fields = status_fields(out)
        self.assertEqual((int(fields["groups"]), int(fields["perfile"]), int(fields["inputs"]), int(fields["scanned"])), (groups, perfile, count, count), out)
        self.assertEqual(int(fields["invocations"]), groups + perfile)
        self.assertEqual(self.scanned_paths(), sorted(names), "every tracked file exactly once")
        self.assertEqual(len(self.group_calls()), groups)
        self.assert_owners_cleaned()
        self.assertIn("scanned %d tracked files, exit 0" % count, out)

    def test_one_file_is_not_a_batch(self):
        self.check(1, 0, 1)

    def test_two_files_form_a_batch(self):
        self.check(2, 1, 0)

    def test_thirty_one_files_form_one_batch(self):
        self.check(31, 1, 0)

    def test_thirty_two_files_form_one_full_batch(self):
        self.check(32, 1, 0)

    def test_thirty_three_files_leave_one_for_the_original_route(self):
        self.check(33, 1, 1)

    def test_sixty_four_and_sixty_five_files(self):
        self.check(64, 2, 0)

    def test_sixty_five_files(self):
        self.check(65, 2, 1)

    def test_the_byte_budget_splits_batches_and_oversized_files_keep_the_original_route(self):
        for name, size in (("a.bin", 40), ("b.bin", 40), ("c.bin", 40), ("d.bin", 40), ("huge.bin", 150)):
            self.write(name, b"x" * size)
        self.track()
        with mock.patch.object(ss, "BATCH_MAX_BYTES", 100):
            status, out = self.scan()
        self.assertEqual(status, 0, out)
        fields = status_fields(out)
        self.assertEqual((fields["groups"], fields["batched"], fields["perfile"]), ("2", "4", "1"), out)
        # Concurrent children append to the call log in whatever order they start: compare the groups as a
        # multiset, never the log order.
        self.assertEqual(normalized_groups(self.group_calls()), [["a.bin", "b.bin"], ["c.bin", "d.bin"]])
        self.assertEqual(self.scanned_paths(), ["a.bin", "b.bin", "c.bin", "d.bin", "huge.bin"])

    def test_the_path_budget_splits_batches(self):
        names = self.many(6)
        one = len(os.fsencode(names[0])) + 1
        with mock.patch.object(ss, "BATCH_MAX_PATH_BYTES", one * 2 + 1):
            status, out = self.scan()
        self.assertEqual(status, 0, out)
        self.assertEqual([len(c["members"]) for c in self.group_calls()], [2, 2, 2])

    def test_an_ineligible_name_keeps_its_own_route_next_to_batched_neighbours(self):
        names = self.many(4)
        odd = ["with space.txt", "-dash.txt", "x.png/child.txt", "vendor/child.txt"]
        for name in odd:
            self.write(name)
        self.track()
        status, out = self.scan()
        self.assertEqual(status, 0, out)
        fields = status_fields(out)
        self.assertEqual((fields["groups"], fields["batched"], fields["perfile"]), ("1", "4", "4"), out)
        self.assertEqual(sorted(c["members"] for c in self.group_calls())[0], sorted(names))
        self.assertEqual(self.scanned_paths(), sorted(names + odd))

    def test_names_that_differ_only_by_case_are_never_in_one_snapshot(self):
        # A case-insensitive filesystem (macOS) would merge them, so this is built without touching disk.
        inv = ss.Inventory()
        for path in ("a/File.txt", "a/file.txt", "a/other.txt", "a/FILE.TXT"):
            inv.files.append(path)
            inv.identity[path] = (1, 1, 10, 1)
        tasks = ss.build_tasks(inv, ("det",), self.tmp, executable="/bin/true")
        groups = [t.group.members for t in tasks if t.kind == "group"]
        singles = sorted(t.path for t in tasks if t.kind == "file")
        for members in groups:
            self.assertEqual(len(members), len({m.lower() for m in members}))
        self.assertEqual(sorted([m for g in groups for m in g] + singles), sorted(inv.files), "every input in exactly one task")
        self.assertEqual(groups, [["a/File.txt", "a/other.txt"]])


class BatchSnapshotTests(BatchBase):
    def test_exact_membership_working_tree_bytes_and_tracked_but_ignored_files(self):
        names = self.many(5)
        self.write(".gitignore", "ignored.txt\n")
        self.write("ignored.txt", b"tracked though ignored\n")
        git(self.repo, "add", ".gitignore")
        git(self.repo, "add", "-f", "ignored.txt")
        self.write(names[2], b"modified in the working tree only\n")   # not staged
        self.write("untracked.txt", b"never scanned\n")
        status, out = self.scan()
        self.assertEqual(status, 0, out)
        self.assertEqual(self.scanned_paths(), sorted(names + [".gitignore", "ignored.txt"]))
        import hashlib
        for call in self.group_calls():
            for member, digest in call["hashes"].items():
                with open(os.path.join(self.repo, member), "rb") as handle:
                    self.assertEqual(hashlib.sha256(handle.read()).hexdigest(), digest, member)
        self.assertEqual(self.group_calls()[0]["hashes"][names[2]], hashlib.sha256(b"modified in the working tree only\n").hexdigest())

    def test_the_snapshot_is_a_private_regular_copy_at_the_same_relative_paths(self):
        names = self.many(4, directory="a/b")
        status, out = self.scan()
        self.assertEqual(status, 0, out)
        call = self.group_calls()[0]
        self.assertEqual(call["members"], sorted(n for n in names))
        self.assertEqual(call["args"][-1], ".")
        self.assertEqual(call["args"][0], "dir")
        self.assertNotEqual(os.path.realpath(call["cwd"]), os.path.realpath(self.repo))
        self.assertTrue(os.path.realpath(call["cwd"]).startswith(os.path.realpath(self.scratch) + os.sep))
        self.assertEqual(call["root_mode"] & 0o777, 0o700)
        sources = {n: os.stat(os.path.join(self.repo, n)) for n in names}
        for member, (mode, nlink, ino) in call["stats"].items():
            self.assertTrue(stat_is_regular(mode), member)
            self.assertEqual(mode & 0o777, 0o400, member)
            self.assertEqual(nlink, 1, "a hard link would share the source inode: " + member)
            self.assertNotEqual(ino, sources[member].st_ino, member)
        self.assertEqual(os.listdir(self.scratch), [])

    def test_the_detector_runs_with_the_unchanged_flags_and_a_resolved_executable(self):
        self.many(3)
        status, out = self.scan()
        self.assertEqual(status, 0, out)
        call = self.group_calls()[0]
        self.assertEqual(call["args"][1:-1], list(ss.DETECTOR_FLAGS))

    def test_a_relative_path_entry_cannot_select_a_program_inside_the_snapshot(self):
        script = "#!/bin/sh\nprintf '%s\\n' \"$0\" >> \"$FAKE_CTL.argv0\"\nexec @PY@ -B -I @FAKE@ \"$@\"\n".replace("@PY@", sys.executable).replace("@FAKE@", self.fake)
        wrapper = self.write("tools/det", script)
        os.chmod(wrapper, 0o755)
        self.many(3)
        old = os.environ["PATH"]
        with mock.patch.dict(os.environ, {"PATH": "tools" + os.pathsep + old}):
            status, out = self.scan(detector=("det",))
        self.assertEqual(status, 0, out)
        with open(self.ctl_path + ".argv0") as handle:
            argv0 = handle.read().split()
        self.assertTrue(argv0 and all(os.path.isabs(a) for a in argv0), argv0)
        self.assertTrue(all(os.path.realpath(a) == os.path.realpath(wrapper) for a in argv0), argv0)

    def test_the_snapshot_is_removed_after_a_scan_and_after_a_finding(self):
        self.many(4)
        self.assertEqual(self.scan()[0], 0)
        self.assertEqual(os.listdir(self.scratch), [])
        self.assert_owners_cleaned()
        self.ctl["exit"] = {"src/f001.txt": 1}
        self.assertEqual(self.scan()[0], 1)
        self.assertEqual(os.listdir(self.scratch), [])
        self.assert_owners_cleaned()


def stat_is_regular(mode):
    import stat as stat_module
    return stat_module.S_ISREG(mode)


class BatchConfigFallbackTests(BatchBase):
    def test_every_active_configuration_keeps_the_original_route_and_says_why_without_values(self):
        self.many(6)
        cases = ({"GITLEAKS_CONFIG": "/nonexistent-config-secret-path"}, {"GITLEAKS_CONFIG_TOML": 'title = "inline-secret-config-text"'})
        for env in cases:
            with self.subTest(env=list(env)):
                with mock.patch.dict(os.environ, env):
                    status, out = self.scan()
                self.assertEqual(status, 0, out)
                self.assertEqual(self.group_calls(), [], "no batch may run when detector configuration is active")
                self.assertIn("NOTE: batching is off for this scan (%s is set)" % list(env)[0], out)
                for value in env.values():
                    self.assertNotIn(value, out)
                self.assertEqual(status_fields(out)["groups"], "0")
                os.unlink(self.log)

    def test_root_config_and_ignore_files_keep_the_original_route(self):
        self.many(6)
        for name in (".gitleaks.toml", ".gitleaksignore"):
            with self.subTest(name=name):
                self.write(name, "x\n")
                self.track()
                status, out = self.scan()
                self.assertEqual(status, 0, out)
                self.assertEqual(self.group_calls(), [])
                self.assertIn("a root %s is present" % name, out)
                git(self.repo, "rm", "-q", "--cached", name)
                os.unlink(os.path.join(self.repo, name))
                os.unlink(self.log)

    def test_a_nested_config_looking_file_is_an_ordinary_batched_input(self):
        self.many(4)
        self.write("sub/.gitleaks.toml", "x\n")
        self.write("sub/.gitleaksignore", "x\n")
        self.track()
        status, out = self.scan()
        self.assertEqual(status, 0, out)
        self.assertEqual(len(self.group_calls()), 1)
        self.assertIn("sub/.gitleaks.toml", self.group_calls()[0]["members"])
        self.assertNotIn("NOTE: batching is off", out)


class BatchVerdictTests(BatchBase):
    def assert_accounted(self, out):
        f = status_fields(out)
        self.assertEqual(int(f["scanned"]) + int(f["incomplete"]), int(f["inputs"]), "every input completed or reported exactly once: " + out)

    def test_a_clean_batch_completes_every_member_and_exits_zero(self):
        self.many(10)
        status, out = self.scan()
        self.assertEqual(status, 0, out)
        self.assert_accounted(out)
        self.assertEqual(self.diag_calls(), [], "a clean batch needs no per-file diagnostics")

    def test_a_finding_in_a_batch_fails_and_is_attributed_to_its_member_only(self):
        self.many(10)
        self.ctl["exit"] = {"src/f004.txt": 1}
        status, out = self.scan()
        self.assertEqual(status, 1, out)
        self.assertEqual([l for l in out.splitlines() if l == "SECRET SCAN FAILED: src/f004.txt"], ["SECRET SCAN FAILED: src/f004.txt"])
        self.assertEqual(self.failed_member_lines(out), ["src/f004.txt"])
        f = status_fields(out)
        self.assertEqual((f["findings"], f["errors"], f["scanned"], f["incomplete"]), ("1", "0", "10", "0"))
        self.assertEqual(sorted(self.norm(c["target"]) for c in self.diag_calls()), sorted("src/f%03d.txt" % i for i in range(10)))
        for call in self.diag_calls():
            self.assertEqual(os.path.realpath(call["cwd"]), os.path.realpath(self.group_calls()[0]["cwd"]), "re-scans read the same snapshot")

    @staticmethod
    def failed_member_lines(out):
        return sorted(l[len("SECRET SCAN FAILED: "):] for l in out.splitlines()
                      if l.startswith("SECRET SCAN FAILED: ") and not l.startswith("SECRET SCAN FAILED: batch of"))

    def test_a_batch_finding_that_no_rescan_reproduces_still_fails_the_scan(self):
        self.many(6)
        self.ctl["group_exit"] = 1        # the batch reports a finding; every member scanned alone is clean
        status, out = self.scan()
        self.assertEqual(status, 1, out)
        self.assertIn("no per-file re-scan reproduced", out)
        f = status_fields(out)
        self.assertEqual((f["findings"], f["errors"], f["scanned"]), ("1", "0", "6"))
        self.assertTrue(len(self.diag_calls()) == 6)

    def test_a_failing_rescan_cannot_turn_the_batch_failure_into_success_and_is_counted_once(self):
        self.many(6)
        self.ctl["group_exit"] = 1
        self.ctl["exit"] = {"src/f002.txt": 2}   # the re-scan of one member itself errors
        status, out = self.scan()
        self.assertEqual(status, 1, out)
        f = status_fields(out)
        self.assertEqual((f["errors"], f["scanned"], f["incomplete"]), ("1", "5", "1"), out)
        self.assertIn("SECRET SCAN FAILED: src/f002.txt (detector error, status 2)", out)
        self.assert_accounted(out)

    def test_a_batch_that_cannot_start_a_rescan_is_still_failed(self):
        self.many(4)
        self.ctl["group_exit"] = 1
        real = ss.spawn

        def picky(argv, stdin_path, output, cwd=None):
            if argv[-1] == "src/f001.txt":
                raise OSError(8, "Exec format error")
            return real(argv, stdin_path, output, cwd=cwd)
        with mock.patch.object(ss, "spawn", picky):
            status, out = self.scan()
        self.assertEqual(status, 1, out)
        self.assertIn("SECRET SCAN FAILED: src/f001.txt (cannot start detector", out)
        self.assert_accounted(out)
        self.assertEqual(os.listdir(self.scratch), [])

    def test_a_detector_error_for_a_batch_is_an_error_not_a_pass_and_members_are_not_completed(self):
        self.many(8)
        self.ctl["group_exit"] = 2
        status, out = self.scan()
        self.assertEqual(status, 1, out)
        f = status_fields(out)
        self.assertEqual((f["errors"], f["scanned"], f["incomplete"]), ("1", "0", "8"), out)
        self.assertIn("detector error, status 2", out)
        self.assertEqual(self.diag_calls(), [])
        self.assertIn("no tracked files were scanned", out)

    def test_a_batch_killed_by_a_signal_or_exit_126_is_an_error(self):
        for code in (126, 127, 137, 255):
            with self.subTest(code=code):
                self.many(3)
                self.ctl["group_exit"] = code
                status, out = self.scan()
                self.assertEqual(status, 1, out)
                self.assertIn("status %d" % code, out)
                os.unlink(self.log)

    def test_a_late_clean_batch_never_clears_an_early_failure(self):
        self.many(70)
        self.ctl["exit"] = {"src/f001.txt": 1}
        status, out = self.scan()
        self.assertEqual(status, 1, out)
        self.assertEqual(self.failed_member_lines(out), ["src/f001.txt"])
        self.assertEqual(status_fields(out)["groups"], "3")

    def test_a_batch_finding_no_rescan_reproduces_is_not_cleared_by_later_clean_batches(self):
        self.many(70)
        self.ctl["group_exit_for"] = {"src/f000.txt": 1}     # only the first batch reports; its members re-scan clean
        status, out = self.scan()
        self.assertEqual(status, 1, out)
        self.assertIn("no per-file re-scan reproduced", out)
        f = status_fields(out)
        self.assertEqual((f["findings"], f["errors"], f["scanned"], f["groups"]), ("1", "0", "70", "3"), out)

    def test_a_batch_error_is_not_cleared_by_later_clean_batches(self):
        self.many(70)
        self.ctl["group_exit_for"] = {"src/f000.txt": 2}
        status, out = self.scan()
        self.assertEqual(status, 1, out)
        f = status_fields(out)
        self.assertEqual((f["errors"], f["incomplete"], f["scanned"]), ("1", "32", "38"), out)

    def test_a_late_failure_after_clean_batches_is_not_lost(self):
        self.many(70)
        self.ctl["exit"] = {"src/f069.txt": 1}
        status, out = self.scan()
        self.assertEqual(status, 1, out)
        self.assertEqual(self.failed_member_lines(out), ["src/f069.txt"])

    def test_diagnostics_printed_on_a_clean_exit_are_an_error(self):
        self.many(5)
        self.ctl["warn"] = ["src/f002.txt"]      # a clean exit that still printed a warning
        status, out = self.scan()
        self.assertEqual(status, 1, out)
        self.assertIn("printed output on a clean exit", out)
        f = status_fields(out)
        self.assertEqual((f["errors"], f["scanned"], f["incomplete"]), ("1", "0", "5"))

    def test_detector_output_cannot_forge_a_status_line_in_a_batch(self):
        self.many(5)
        self.ctl["forge_line"] = ["src/f001.txt"]
        self.ctl["exit"] = {"src/f001.txt": 1}
        status, out = self.scan()
        self.assertEqual(status, 1, out)
        genuine = [l for l in out.splitlines() if l.startswith("secrets: scanned")]
        self.assertEqual(genuine, ["secrets: scanned 5 tracked files, exit 1"])

    def test_every_batch_output_block_is_contiguous(self):
        self.many(8)
        self.ctl["print_block"] = ["src/f001.txt", "src/f006.txt"]
        self.ctl["exit"] = {"src/f001.txt": 1, "src/f006.txt": 1}
        status, out = self.scan()
        self.assertEqual(status, 1, out)
        lines = out.splitlines()
        for name in ("src/f001.txt", "src/f006.txt"):
            begin = lines.index("BEGIN " + name)
            self.assertEqual(lines[begin + 1], "END " + name, "a block was interleaved with other output")

    def test_a_chatty_batch_is_captured_within_the_bound_and_its_failure_is_kept(self):
        self.many(4)
        self.ctl["big_output"] = ["src/f001.txt"]
        self.ctl["exit"] = {"src/f001.txt": 1}
        seen = []
        real = ss.relay

        def watch(run, status, err):
            seen.append((run.task.kind, len(run.captured), run.dropped))
            return real(run, status, err)
        with mock.patch.object(ss, "relay", watch):
            status, out = self.scan()
        self.assertEqual(status, 1, out)
        groups = [x for x in seen if x[0] == "group"]
        self.assertTrue(groups and groups[0][1] <= ss.MAX_RELAY_BYTES + 1 and groups[0][2] > 0, seen)
        self.assertIn("[output truncated]", out)
        self.assertIn("SECRET SCAN FAILED: src/f001.txt", out)

    def test_a_scan_with_nothing_completed_never_succeeds(self):
        self.many(3)
        self.ctl["group_exit"] = 2
        self.assertEqual(self.scan()[0], 1)


class BatchLifetimeTests(BatchBase):
    def test_a_snapshot_is_removed_as_soon_as_its_last_reader_finishes(self):
        self.many(12)
        with mock.patch.object(ss, "BATCH_MAX_FILES", 4):
            status, out = self.scan(max_workers=1)
        self.assertEqual(status, 0, out)
        self.assertEqual([c["snapshots_live"] for c in self.group_calls()], [1, 1, 1], "an earlier snapshot was still present when a later batch started")
        self.assert_owners_cleaned()

    def test_a_failing_batchs_snapshot_lives_through_its_rescans_and_no_longer(self):
        self.many(8)
        self.ctl["group_exit"] = 1
        with mock.patch.object(ss, "BATCH_MAX_FILES", 4):
            status, out = self.scan(max_workers=1)
        self.assertEqual(status, 1, out)
        self.assertEqual([c.get("snapshots_live") for c in self.calls() if c["mode"] == "dir"], [1] * 10, "one snapshot at a time")
        self.assert_owners_cleaned()


class BatchIntegrityTests(BatchBase):
    def test_a_snapshot_changed_while_the_detector_ran_is_not_trusted_even_on_a_clean_exit(self):
        for how in ("delete", "append", "extra"):
            with self.subTest(how=how):
                self.many(4)
                self.ctl["tamper"] = {"src/f001.txt" if how != "extra" else "src/unexpected.txt": how}
                status, out = self.scan()
                self.assertEqual(status, 1, out)
                self.assertIn("is not trustworthy", out)
                f = status_fields(out)
                self.assertEqual((f["scanned"], f["incomplete"]), ("0", "4"))
                self.assertEqual(os.listdir(self.scratch), [])
                os.unlink(self.log)

    def test_a_tampered_snapshot_beside_a_finding_keeps_the_failure_and_adds_an_error(self):
        self.many(4)
        self.ctl["tamper"] = {"src/f001.txt": "append"}
        self.ctl["exit"] = {"src/f002.txt": 1}
        status, out = self.scan()
        self.assertEqual(status, 1, out)
        self.assertIn("is not trustworthy", out)
        f = status_fields(out)
        self.assertEqual(f["errors"], "1")
        self.assertEqual(self.diag_calls(), [], "untrusted bytes are not re-scanned")
        self.assertEqual(os.listdir(self.scratch), [])

    def test_a_source_that_changes_between_inventory_and_copy_fails_that_batch_only(self):
        self.many(66)
        real = ss.copy_member
        state = {"n": 0}

        def change(checkout, checkout_real, root, path, expected, guard, parents_ok):
            state["n"] += 1
            if state["n"] == 40:       # inside the second batch
                with open(os.path.join(self.repo, path), "ab") as handle:
                    handle.write(b"changed after the inventory")
            return real(checkout, checkout_real, root, path, expected, guard, parents_ok)
        with mock.patch.object(ss, "copy_member", change):
            status, out = self.scan()
        self.assertEqual(status, 1, out)
        self.assertIn("could not be prepared", out)
        self.assertIn("changed after it was inventoried", out)
        f = status_fields(out)
        self.assertEqual((f["errors"], f["incomplete"]), ("1", "32"))
        self.assertEqual(int(f["scanned"]), 34)
        self.assertEqual(os.listdir(self.scratch), [])

    def test_a_source_that_cannot_be_read_during_the_copy_fails_the_batch_not_silently(self):
        self.many(6)
        real = os.open

        def deny(path, flags, *a, **k):
            if str(path).endswith("src/f003.txt") and not flags & os.O_WRONLY:
                raise PermissionError(13, "Permission denied")
            return real(path, flags, *a, **k)
        with mock.patch.object(ss.os, "open", deny):
            status, out = self.scan()
        self.assertEqual(status, 1, out)
        self.assertIn("could not be prepared: cannot copy src/f003.txt: Permission denied", out)
        self.assertEqual(status_fields(out)["scanned"], "0")
        self.assertEqual(os.listdir(self.scratch), [])

    def test_a_source_replaced_by_a_symlink_is_not_copied(self):
        names = self.many(4)
        target = os.path.join(self.tmp, "outside.txt")
        with open(target, "w") as handle:
            handle.write("outside the checkout\n")
        real = ss.copy_member

        def swap(checkout, checkout_real, root, path, expected, guard, parents_ok):
            if path == names[1]:
                os.unlink(os.path.join(self.repo, path))
                os.symlink(target, os.path.join(self.repo, path))
            return real(checkout, checkout_real, root, path, expected, guard, parents_ok)
        with mock.patch.object(ss, "copy_member", swap):
            status, out = self.scan()
        self.assertEqual(status, 1, out)
        self.assertIn("could not be prepared", out)
        self.assertEqual(os.listdir(self.scratch), [])

    def test_a_snapshot_that_cannot_be_created_is_an_error_for_that_batch(self):
        self.many(4)
        real = ss.os.mkdir

        def refuse(path, *a, **k):
            if os.path.basename(str(path)).startswith("batch-"):
                raise OSError(28, "No space left on device")
            return real(path, *a, **k)
        with mock.patch.object(ss.os, "mkdir", refuse):
            status, out = self.scan()
        self.assertEqual(status, 1, out)
        self.assertIn("cannot create the private snapshot: No space left on device", out)

    def test_a_snapshot_removal_failure_is_reported_and_fails_the_scan(self):
        self.many(4)
        real = ss.remove_tree

        def fail(path):
            if os.path.basename(path).startswith("batch-"):
                return "Operation not permitted"
            return real(path)
        with mock.patch.object(ss, "remove_tree", fail):
            status, out = self.scan()
        self.assertNotEqual(status, 0, out)
        self.assertIn("could not remove the private snapshot", out)

    def test_a_silent_removal_that_leaves_the_snapshot_is_a_failure(self):
        self.many(4)
        with mock.patch.object(ss, "remove_tree", lambda path: None):
            status, out = self.scan()
        self.assertNotEqual(status, 0, out)
        self.assertIn("it still exists after removal", out)
        import shutil
        shutil.rmtree(self.scratch, ignore_errors=True)
        os.makedirs(self.scratch)


class BatchBoundsTests(BatchBase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(ss, "BATCH_MAX_FILES", 2)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_in_thread(self):
        self.save_ctl()
        box, err = {}, io.BytesIO()

        def target():
            box["status"] = ss.run_scan(detector=self.detector, err=err)
        thread = threading.Thread(target=target)
        thread.start()
        return thread, box, err

    def active_count(self):
        return len(os.listdir(self.active))

    def test_at_most_four_detector_children_and_four_snapshots_exist_at_once(self):
        names = self.many(20)          # ten batches of two
        self.ctl["hold"] = True
        thread, box, err = self.run_in_thread()
        try:
            self.assertTrue(self.wait_for(lambda: self.active_count() >= 4), "four children never became active")
            time.sleep(0.3)
            self.assertEqual(self.active_count(), 4, "a fifth detector child started while four were held")
            live = [d for d in os.listdir(self.scratch) if True]
            snaps = [n for root in live for n in os.listdir(os.path.join(self.scratch, root)) if n.startswith("batch-")]
            self.assertEqual(len(snaps), 4, "a fifth snapshot was materialized while four were in use")
        finally:
            open(self.release, "w").close()
            thread.join(60)
        self.assertEqual(box["status"], 0, err.getvalue())
        self.assertEqual(self.scanned_paths(), sorted(names))
        self.assertEqual(max(c["active_at_start"] for c in self.calls()), 4)
        self.assertEqual(max(c["snapshots_live"] for c in self.group_calls()), 4)
        fields = status_fields(err.getvalue().decode())
        self.assertEqual((fields["peak_active"], fields["peak_snapshots"], fields["groups"]), ("4", "4", "10"))
        self.assertEqual(os.listdir(self.scratch), [])

    def test_failing_batches_keep_both_bounds_while_their_members_are_rescanned(self):
        names = self.many(16)
        self.ctl["hold"] = True
        self.ctl["group_exit"] = 1
        thread, box, err = self.run_in_thread()
        try:
            self.assertTrue(self.wait_for(lambda: self.active_count() >= 4))
            time.sleep(0.3)
            self.assertEqual(self.active_count(), 4)
        finally:
            open(self.release, "w").close()
            thread.join(120)
        self.assertEqual(box["status"], 1, err.getvalue())
        calls = self.calls()
        self.assertEqual(max(c["active_at_start"] for c in calls), 4)
        self.assertEqual(max(c["snapshots_live"] for c in calls if c.get("snapshots_live")), 4)
        self.assertEqual(sorted(self.norm(c["target"]) for c in self.diag_calls()), sorted(names))
        self.assertEqual(status_fields(err.getvalue().decode())["scanned"], "16")
        self.assertEqual(os.listdir(self.scratch), [])

    def test_a_lower_worker_count_still_bounds_children_and_snapshots(self):
        self.many(12)
        self.ctl["hold"] = True
        self.save_ctl()
        box, err = {}, io.BytesIO()

        def target():
            box["status"] = ss.run_scan(detector=self.detector, err=err, max_workers=2)
        thread = threading.Thread(target=target)
        thread.start()
        try:
            self.assertTrue(self.wait_for(lambda: self.active_count() >= 2))
            time.sleep(0.3)
            self.assertEqual(self.active_count(), 2)
        finally:
            open(self.release, "w").close()
            thread.join(60)
        self.assertEqual(box["status"], 0, err.getvalue())
        self.assertLessEqual(max(c["snapshots_live"] for c in self.group_calls()), 2 + 0)  # one per running group


class BatchOwnershipBase(BoundaryBase):
    route = "batch"

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(ss, "BATCH_MAX_FILES", 2)
        patcher.start()
        self.addCleanup(patcher.stop)

    def children(self):
        return [c["pid"] for c in self.calls()]

    def reset_run(self):
        """Forget the previous subTest's calls and the pid files its killed children left behind."""
        if os.path.exists(self.log):
            os.unlink(self.log)
        for name in os.listdir(self.active):
            os.unlink(os.path.join(self.active, name))

    def assert_no_residue(self, err=b""):
        self.assertIsNone(self.bystander.poll(), "an unrelated process was signalled")
        self.assertEqual(self.handlers, self.current_handlers(), "signal handlers were not restored")
        self.assertEqual(os.listdir(self.scratch), [], "a private directory or snapshot was left behind")
        self.assert_owners_cleaned()
        self.swept.clear()
        for pid in self.children():
            self.assertTrue(self.reaped(pid), "child %d was not collected" % pid)


class BatchSignalTests(BatchOwnershipBase):
    def interrupt_when_held(self, signum, later=(), settle=0.0, expected_children=4):
        self.hold_repo(8)

        def fire():
            self.wait_for(lambda: self.active_count() >= expected_children)
            os.kill(os.getpid(), signum)
            for extra in later:
                time.sleep(settle)
                os.kill(os.getpid(), extra)
        watcher = threading.Thread(target=fire)
        watcher.start()
        status, err = self.run_scan_capture()
        watcher.join(30)
        return status, err

    def test_every_signal_during_the_group_runs_collects_every_child_and_removes_every_snapshot(self):
        for signum, code in SIGNALS:
            with self.subTest(signal=signum.name):
                status, err = self.interrupt_when_held(signum)
                self.assertEqual(status, code, err)
                self.assertIn(b"stopped and collected", err)
                self.assertEqual(len(self.children()), 4)
                self.assert_no_residue()
                self.reset_run()

    def test_repeated_signals_cannot_break_the_collection_and_the_first_decides(self):
        self.ctl["ignore_term"] = True   # the children survive TERM, so collection must wait and then KILL
        later = (signal.SIGINT, signal.SIGHUP, signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
        with mock.patch.object(ss, "TERM_SECONDS", 0.6):
            status, err = self.interrupt_when_held(signal.SIGTERM, later=later, settle=0.05)
        self.assertEqual(status, 143, err)
        self.assertIn(b"stopped and collected", err)
        self.assert_no_residue()

    def test_a_signal_during_preparation_removes_the_partial_snapshot_and_collects_running_groups(self):
        for signum, code in SIGNALS:
            with self.subTest(signal=signum.name):
                self.hold_repo(8)
                real = ss.copy_member
                state = {"n": 0}

                def copy_then_signal(*args, **kwargs):
                    state["n"] += 1
                    result = real(*args, **kwargs)
                    if state["n"] == 3:
                        os.kill(os.getpid(), signum)   # first member of the second batch is already copied
                    return result
                with mock.patch.object(ss, "copy_member", copy_then_signal):
                    status, err = self.run_scan_capture()
                self.assertEqual(status, code, err)
                self.assertIn(b"stopped and collected", err)
                self.assert_no_residue()
                self.reset_run()

    def test_a_signal_while_the_snapshot_directory_is_created_is_cleaned(self):
        self.hold_repo(8)
        real = ss.os.mkdir

        def mkdir_then_signal(path, *a, **k):
            result = real(path, *a, **k)
            if os.path.basename(str(path)) == "batch-1":
                os.kill(os.getpid(), signal.SIGTERM)    # the directory exists; nothing but the registry owns it
            return result
        with mock.patch.object(ss.os, "mkdir", mkdir_then_signal):
            status, err = self.run_scan_capture()
        self.assertEqual(status, 143, err)
        self.assert_no_residue()

    def test_a_real_signal_right_after_a_batch_child_is_created_cannot_lose_it(self):
        for signum, code in SIGNALS:
            with self.subTest(signal=signum.name):
                self.hold_repo(8)
                real = ss.spawn
                procs = []

                def spawn_then_signal(argv, stdin_path, output, cwd=None):
                    proc, handle = real(argv, stdin_path, output, cwd=cwd)
                    procs.append(proc)
                    if len(procs) == 1:
                        os.kill(os.getpid(), signum)      # the child exists; spawn has not returned yet
                    return proc, handle
                with mock.patch.object(ss, "spawn", spawn_then_signal):
                    status, err = self.run_scan_capture()
                self.assertEqual(status, code, err)
                self.assertTrue(self.reaped(procs[0].pid), "the started child is still alive")
                self.assert_no_residue()
                self.reset_run()

    def test_a_signal_during_the_per_file_diagnostics_collects_them_and_keeps_the_failure(self):
        for signum, code in SIGNALS:
            with self.subTest(signal=signum.name):
                self.hold_repo(8)
                self.ctl["hold_only_diag"] = True
                self.ctl["group_exit"] = 1
                self.save_ctl_file()

                def fire():
                    self.wait_for(lambda: self.active_count() >= 4)
                    os.kill(os.getpid(), signum)
                watcher = threading.Thread(target=fire)
                watcher.start()
                status, err = self.run_scan_capture()
                watcher.join(30)
                self.assertEqual(status, code, err)
                self.assertIn(b"stopped and collected", err)
                self.assertTrue(any(c.get("members") is None and c["mode"] == "dir" for c in self.calls()), "no per-file diagnostic had started")
                self.assert_no_residue()
                self.reset_run()

    def save_ctl_file(self):
        with open(self.ctl_path, "w") as handle:
            json.dump(self.ctl, handle)

    def test_a_signal_during_snapshot_removal_still_fails_and_removes_everything(self):
        self.write("a.txt")
        self.write("b.txt")
        self.track()
        self.save_ctl_file()
        real = ss.remove_checked
        fired = []

        def signal_then_remove(path):
            if os.path.basename(path).startswith("batch-") and not fired:
                fired.append(1)
                os.kill(os.getpid(), signal.SIGTERM)
            return real(path)
        with mock.patch.object(ss, "remove_checked", signal_then_remove):
            status, err = self.run_scan_capture()
        self.assertEqual(status, 143, err)
        self.assert_no_residue()

    def test_a_signal_after_the_last_detector_is_not_summarised_as_success_in_a_batch_scan(self):
        for name in ("a.txt", "b.txt", "c.txt"):
            self.write(name)
        self.track()
        self.save_ctl_file()
        real = ss.run_tasks

        def run_then_signal(*args, **kwargs):
            real(*args, **kwargs)
            os.kill(os.getpid(), signal.SIGTERM)
        with mock.patch.object(ss, "run_tasks", run_then_signal):
            status, err = self.run_scan_capture()
        self.assertEqual(status, 143, err)
        self.assertNotIn(b"exit 0", err)
        self.assert_no_residue()

    def test_children_are_collected_before_any_snapshot_is_removed(self):
        self.hold_repo(8)
        order = []
        real_remove = ss.remove_tree
        procs = []
        real_spawn = ss.spawn

        def spawn_record(argv, stdin_path, output, cwd=None):
            proc, handle = real_spawn(argv, stdin_path, output, cwd=cwd)
            procs.append(proc)
            return proc, handle

        def remove_record(path):
            if os.path.basename(path).startswith("batch-"):
                order.append(all(p.poll() is not None for p in procs))
            return real_remove(path)

        def fire():
            self.wait_for(lambda: self.active_count() >= 4)
            os.kill(os.getpid(), signal.SIGTERM)
        watcher = threading.Thread(target=fire)
        watcher.start()
        with mock.patch.object(ss, "spawn", spawn_record), mock.patch.object(ss, "remove_tree", remove_record):
            status, err = self.run_scan_capture()
        watcher.join(30)
        self.assertEqual(status, 143, err)
        self.assertTrue(order and all(order), "a snapshot was removed while a detector child could still be reading it: %r" % order)
        self.assert_no_residue()

    def retained_scan_dirs(self):
        return [os.path.join(self.scratch, n) for n in os.listdir(self.scratch)]

    def release_probe_resources(self, procs):
        """Explicitly kill, reap and delete everything the control left alive on purpose (test-owned only)."""
        for proc in procs:
            try:
                proc.kill()
            except OSError:
                pass
            proc.wait(30)
        import shutil
        for path in self.retained_scan_dirs():
            shutil.rmtree(path, ignore_errors=True)

    def start_four_held_groups_and_signal(self, collect):
        """Hold four real batch children, send SIGTERM, and let `collect` stand in for collect_procs."""
        self.hold_repo(8)
        real = ss.collect_procs
        real_spawn = ss.spawn
        procs_seen = []

        def spawn_owned(*args, **kwargs):
            proc, handle = real_spawn(*args, **kwargs)
            self.addCleanup(self.kill_and_wait, proc)  # owned from the moment it exists, whatever fails later
            return proc, handle

        def fire():
            self.wait_for(lambda: self.active_count() >= 4)
            os.kill(os.getpid(), signal.SIGTERM)
        watcher = threading.Thread(target=fire)
        watcher.start()
        with mock.patch.object(ss, "spawn", spawn_owned), \
                mock.patch.object(ss, "collect_procs", lambda procs: collect(real, procs, procs_seen)), \
                mock.patch.object(ss, "TERM_SECONDS", 0.05), mock.patch.object(ss, "KILL_SECONDS", 0.05):
            status, err = self.run_scan_capture()
        watcher.join(30)
        return status, err, procs_seen

    @staticmethod
    def kill_and_wait(proc):
        if proc.poll() is None:
            proc.kill()
        proc.wait(30)

    def test_a_reader_that_cannot_be_collected_keeps_every_snapshot_and_the_scan_directory(self):
        procs = []

        def refuse(real, procs, seen):
            seen.extend(procs)
            return len(procs)             # nothing is stopped and nothing is confirmed collected
        try:
            status, err, seen = self.start_four_held_groups_and_signal(refuse)
            procs = seen
            self.assertEqual(status, 143, err)
            self.assertIn(b"could not be collected", err)
            self.assertIn(b"is kept because", err)
            self.assertNotIn(b"stopped and collected", err)
            for p in procs:
                self.assertIsNone(p.poll(), "the control's child must still be alive to prove the point")
            kept = self.retained_scan_dirs()
            self.assertEqual(len(kept), 1, "the private scan directory must be retained")
            snapshots = sorted(n for n in os.listdir(kept[0]) if n.startswith("batch-"))
            self.assertEqual(len(snapshots), 4, "every snapshot with a live reader must be retained")
            for name in snapshots:
                self.assertTrue(os.listdir(os.path.join(kept[0], name)), "a retained snapshot must still hold its files")
            self.assertEqual(err.count(b"the snapshot of batch of"), 4)
        finally:
            self.release_probe_resources(procs)
        for proc in procs:
            self.assertIsNotNone(proc.poll(), "the control did not release its own child %d" % proc.pid)
        self.assertEqual(self.retained_scan_dirs(), [])

    def test_only_the_snapshots_with_an_uncollected_reader_are_kept(self):
        procs = []
        stuck = {}

        def partial(real, procs, seen):
            seen.extend(p for p in procs if p not in seen)
            if not stuck:
                stuck["procs"] = procs[:2]          # these two refuse to die; the rest are collected for real
            alive = [p for p in procs if p in stuck["procs"]]
            real([p for p in procs if p not in stuck["procs"]])
            return len(alive)
        try:
            status, err, seen = self.start_four_held_groups_and_signal(partial)
            procs = seen
            self.assertEqual(status, 143, err)
            self.assertIn(b"could not be collected", err)
            kept = self.retained_scan_dirs()
            self.assertEqual(len(kept), 1)
            snapshots = [n for n in os.listdir(kept[0]) if n.startswith("batch-")]
            self.assertEqual(len(snapshots), 2, "exactly the snapshots read by the two uncollected children")
            self.assertEqual(err.count(b"the snapshot of batch of"), 2)
            collected = [p for p in procs if p not in stuck["procs"]]
            self.assertTrue(all(p.poll() is not None for p in collected))
        finally:
            self.release_probe_resources(procs)
        self.assertEqual(self.retained_scan_dirs(), [])

    def test_a_later_verified_collection_lets_everything_be_removed_and_is_not_reported_as_a_failure(self):
        calls = []

        def fail_once(real, procs, seen):
            seen.extend(p for p in procs if p not in seen)
            calls.append(len(procs))
            if len(calls) == 1:
                return len(procs)         # the first attempt confirms nothing
            return real(procs)            # the second attempt really stops and collects them
        status, err, procs = self.start_four_held_groups_and_signal(fail_once)
        self.assertEqual(status, 143, err)
        self.assertGreaterEqual(len(calls), 2, "a second collection attempt must be made")
        self.assertIn(b"stopped and collected", err)
        self.assertNotIn(b"is kept", err)
        self.assertTrue(all(p.poll() is not None for p in procs))
        self.assertEqual(self.retained_scan_dirs(), [], "once collection is verified everything is removed")
        self.assert_owners_cleaned()

    def test_an_uncollectable_child_keeps_the_snapshot_and_fails_the_scan(self):
        self.hold_repo(4)
        stuck = Stuck()

        def spawn_stuck(argv, stdin_path, output, cwd=None):
            os.kill(os.getpid(), signal.SIGTERM)
            return stuck, None
        try:
            with mock.patch.object(ss, "spawn", spawn_stuck), \
                    mock.patch.object(ss, "TERM_SECONDS", 0.05), mock.patch.object(ss, "KILL_SECONDS", 0.05):
                status, err = self.run_scan_capture()
            self.assertEqual(status, 143, err)
            self.assertIn(b"could not be collected", err)
            self.assertIn(b"is kept", err)
            self.assertNotIn(b"stopped and collected", err)
            kept = self.retained_scan_dirs()
            self.assertEqual(len(kept), 1)
            self.assertTrue([n for n in os.listdir(kept[0]) if n.startswith("batch-")], "its snapshot must be retained")
        finally:
            self.release_probe_resources([])
        self.assertEqual(self.retained_scan_dirs(), [])

    def test_a_failing_report_stream_cannot_let_an_interrupted_batch_scan_pass_or_skip_cleanup(self):
        self.hold_repo(8)

        def fire():
            self.wait_for(lambda: self.active_count() >= 4)
            os.kill(os.getpid(), signal.SIGTERM)
        watcher = threading.Thread(target=fire)
        watcher.start()
        status = ss.run_scan(detector=self.detector, err=FailingStream())
        watcher.join(30)
        self.assertNotEqual(status, 0)
        self.assert_no_residue()

    def test_a_failure_while_scheduling_collects_children_and_removes_snapshots(self):
        self.hold_repo(8)
        real = ss.spawn
        count = {"n": 0}

        def flaky(argv, stdin_path, output, cwd=None):
            count["n"] += 1
            if count["n"] == 4:
                self.assertTrue(self.wait_for(lambda: self.active_count() >= 3))
                raise RuntimeError("simulated scheduling failure")
            return real(argv, stdin_path, output, cwd=cwd)
        with mock.patch.object(ss, "spawn", flaky):
            status, err = self.run_scan_capture()
        self.assertEqual(status, 1, err)
        self.assertIn(b"scan failed unexpectedly", err)
        self.assert_no_residue()


class BatchReportFailureTests(BatchBase):
    def failing_stream(self, kind):
        class Stream:
            def write(self, data):
                if kind == "write":
                    raise OSError(28, "No space left on device")

            def flush(self):
                if kind == "flush":
                    raise OSError(5, "Input/output error")
        return Stream()

    def scan_with(self, kind):
        self.many(4)
        self.save_ctl()
        status = ss.run_scan(detector=self.detector, err=self.failing_stream(kind))
        self.assertEqual(os.listdir(self.scratch), [], "a failed report must still release the snapshot")
        return status

    def test_a_report_write_failure_fails_the_scan(self):
        self.assertNotEqual(self.scan_with("write"), 0)

    def test_a_report_flush_failure_fails_the_scan(self):
        self.assertNotEqual(self.scan_with("flush"), 0)


class BatchAccountingTests(BatchBase):
    def test_an_input_missing_from_every_task_fails_the_scan(self):
        self.many(6)
        real = ss.build_tasks

        def lose_one(inv, detector, tmpdir, grep="grep", guard=None, executable=None):
            tasks = real(inv, detector, tmpdir, grep, guard, executable)
            tasks[-1].group.members.pop()      # a member silently dropped from its group
            return tasks
        with mock.patch.object(ss, "build_tasks", lose_one):
            status, out = self.scan()
        self.assertEqual(status, 1, out)
        self.assertIn("input accounting mismatch", out)
        self.assertEqual(os.listdir(self.scratch), [])


class RealBatchControls(RealContractBase):
    """Controls that need the real detector to be the thing that sees (or silently skips) the snapshot."""

    def test_a_real_clean_batch_is_counted_and_a_real_finding_in_a_batch_is_attributed_to_its_path(self):
        for i in range(40):
            self.write("pkg%d/file%02d.txt" % (i % 4, i), canary("hit") if i in (0, 17, 39) else "clean %d\n" % i)
        self.track()
        status, out = self.real_scan()
        self.assertEqual(status, 1, out)
        f = status_fields(out)
        self.assertEqual((f["groups"], f["batched"], f["perfile"], f["scanned"], f["findings"], f["errors"]), ("2", "40", "0", "40", "3", "0"), out)
        self.assertEqual(self.failed_paths(out), ["pkg0/file00.txt", "pkg1/file17.txt", "pkg3/file39.txt"])
        self.assertEqual(identities(out), ["pkg0/file00.txt:github-pat:1", "pkg1/file17.txt:github-pat:1", "pkg3/file39.txt:github-pat:1"])

    def test_a_snapshot_file_the_detector_cannot_read_is_never_a_silent_pass(self):
        for i in range(6):
            self.write("d/f%d.txt" % i, "clean %d\n" % i)
        self.track()
        real = ss.spawn

        def break_one(argv, stdin_path, output, cwd=None):
            victim = os.path.join(cwd, "d", "f3.txt")
            if os.geteuid() == 0:
                os.unlink(victim)           # root ignores modes: removing it is the equivalent loss
            else:
                os.chmod(victim, 0)         # the detector logs a warning and skips it, exiting 0
            return real(argv, stdin_path, output, cwd=cwd)
        with mock.patch.object(ss, "spawn", break_one):
            status, out = self.real_scan()
        self.assertEqual(status, 1, out)
        f = status_fields(out)
        self.assertEqual((f["scanned"], f["incomplete"], f["errors"]), ("0", "6", "1"), out)
        self.assertIn("is not trustworthy", out)

    def test_a_real_batch_with_a_finding_in_every_boundary_position_reports_exactly_those_paths(self):
        leaks = set()
        for i in range(70):
            leak = i in (0, 31, 32, 63, 64, 69)
            if leak:
                leaks.add("b/n%02d.txt" % i)
            self.write("b/n%02d.txt" % i, canary(str(i)) if leak else "clean\n")
        self.track()
        status, out = self.real_scan()
        self.assertEqual(status, 1, out)
        self.assertEqual(set(self.failed_paths(out)), leaks)
        self.assertEqual(status_fields(out)["findings"], str(len(leaks)))

    def test_findings_are_identical_to_the_per_file_route_on_the_same_tree(self):
        tree = {"a/one.txt": canary("1"), "a/two.txt": "clean\n", "b/three.txt": canary("3"), "c/d/four.txt": canary("4"),
                "gradlew/five.txt": canary("5"), "x.png/six.txt": canary("6"), "seven.txt": "clean\n", "e.txt": canary("8")}
        for name, content in tree.items():
            self.write(name, content)
        self.track()
        status_batch, out_batch = self.real_scan()
        # The same bytes through the original route. A root .gitleaks.toml keeps that route and, because a
        # per-file scan never loads it, leaves the detector on its built-in rules (see the config contracts).
        self.write(".gitleaks.toml", "# present only to select the original route\n")
        self.track()
        status_file, out_file = self.real_scan()
        self.assertEqual(status_batch, 1, out_batch)
        self.assertEqual(status_file, 1, out_file)
        self.assertEqual(status_fields(out_file)["groups"], "0")
        self.assertGreaterEqual(int(status_fields(out_batch)["groups"]), 1)
        self.assertEqual(identities(out_batch), identities(out_file))
        self.assertTrue(identities(out_batch))
        self.assertEqual(self.failed_paths(out_batch), self.failed_paths(out_file))


if __name__ == "__main__":
    unittest.main()
