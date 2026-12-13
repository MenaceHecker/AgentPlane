#!/usr/bin/env python3
"""Scan every Git-tracked working-tree file with gitleaks, a bounded number at a time.

Entry point behind scripts/scan-secrets.sh (which checks the pinned detector version
and handles --go-sum-history). Standard library only; Python 3.8 or newer on POSIX.

What is scanned (unchanged from the serial scanner this replaces)
  * Every path in `git ls-files -z --cached --deduplicate`, read from the WORKING TREE
    (a modification that is not staged is scanned; committed-only bytes are not).
  * A normal file: `gitleaks dir --redact -v --no-banner --log-level warn --exit-code 1 PATH`.
  * Root go.sum: only lines that are not an exact go.sum checksum entry (filtered by
    `grep -Ev`, the same expression as the shell scanner), scanned through
    `gitleaks stdin`. Any other go.sum (a subdirectory) is scanned in full through stdin.
    gitleaks' built-in configuration allowlists the path "go.sum" for path-aware scans,
    which is why stdin is used; see scan-secrets.sh for the full explanation.

What is NOT scanned, and is reported rather than hidden
  * Tracked entries that are missing from the working tree (deleted, not yet staged).
  * Tracked symbolic links: gitleaks does not follow them, so the TARGET IS NOT SCANNED.
  * Tracked directories (submodule entries): their contents are not scanned.
  Each is counted and the symlinks and submodules are listed in the output. They never
  raise the "scanned" count.

Fails closed
  * Only detector exit status 0 is clean; 1 is a finding; anything else (2, a crash, a
    signal, an executable that cannot start) is an error and fails the scan.
  * A failed or truncated `git ls-files`, zero scanned files, an existing input that
    cannot be read, an entry that is neither a regular file, a symlink nor a directory,
    and a path whose real parent directory lies outside the checkout all fail.
  * Findings and errors from every task are aggregated; a later clean task never
    overwrites an earlier failure.

Concurrency. At most MAX_WORKERS (4) detector child processes exist at once. There is no
option, argument or environment variable that changes this or the command run. A single
thread starts, polls and collects every child it starts (Popen objects are the only
handle; nothing is discovered by name or number). On an exception or an interrupt
(SIGINT, SIGTERM, SIGHUP) every child that is still running is stopped and collected
before the scan returns a non-zero status. Unrelated processes are never touched.

Output. Each child's combined stdout and stderr (gitleaks writes findings with the
secret redacted) is captured in a private temporary file, bounded to MAX_RELAY_BYTES, and
written to stderr in one piece when the child finishes, so diagnostics of different files
never interleave. Names are printed with control characters escaped, so a file name
cannot forge a status line. The temporary directory is removed after every child has
been collected; a failure to remove it is reported.
"""
import collections
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time

MAX_WORKERS = 4
MAX_RELAY_BYTES = 64 * 1024
TERM_SECONDS = 5.0
KILL_SECONDS = 5.0
POLL_SECONDS = 0.002

DETECTOR = ("gitleaks",)
DETECTOR_FLAGS = ("--redact", "-v", "--no-banner", "--log-level", "warn", "--exit-code", "1")

# A structurally valid go.sum entry (extended regular expression); identical to scan-secrets.sh.
GOSUM_ENTRY = r"^[A-Za-z0-9._~/-]+ v[0-9][A-Za-z0-9.+-]*(/go\.mod)? h1:[A-Za-z0-9+/]{43}=$"

INTERRUPT_CODES = {signal.SIGINT: 130, signal.SIGTERM: 143, signal.SIGHUP: 129}


class ScanInterrupted(Exception):
    def __init__(self, signum):
        super().__init__("interrupted by signal %d" % signum)
        self.code = INTERRUPT_CODES.get(signum, 1)


class ScanError(Exception):
    """A condition that must fail the scan (never reported as clean)."""


def safe_name(name):
    """Printable form of a path: control and undecodable characters and backslashes escaped."""
    out = []
    for ch in name:
        if ch == "\\":
            out.append("\\\\")
        elif ch.isprintable():
            out.append(ch)
        else:
            out.append(ch.encode("unicode_escape").decode("ascii"))
    return "".join(out)


def list_tracked(git="git"):
    """Git-tracked paths as str. A failed or truncated listing raises ScanError."""
    try:
        proc = subprocess.run([git, "ls-files", "-z", "--cached", "--deduplicate"],
                              stdout=subprocess.PIPE, stdin=subprocess.DEVNULL, check=False)
    except OSError as exc:
        raise ScanError("cannot run git: %s" % (exc.strerror or exc))
    if proc.returncode != 0:
        raise ScanError("git ls-files failed with status %d" % proc.returncode)
    return split_listing(proc.stdout)


def split_listing(data):
    if data and not data.endswith(b"\0"):
        raise ScanError("git ls-files output is truncated (no terminating NUL)")
    parts = data.split(b"\0")[:-1] if data else []
    if any(p == b"" for p in parts):
        raise ScanError("git ls-files output contains an empty path")
    return [os.fsdecode(p) for p in parts]


class Inventory:
    def __init__(self):
        self.files = []        # regular files to scan
        self.deleted = 0
        self.symlinks = []
        self.submodules = []


def classify(paths, root):
    """Split tracked paths into scannable files and explicitly reported exclusions."""
    inv = Inventory()
    root_real = os.path.realpath(root)
    checked_dirs = {}
    for path in paths:
        full = os.path.join(root, path)
        try:
            st = os.lstat(full)
        except (FileNotFoundError, NotADirectoryError):
            inv.deleted += 1
            continue
        except OSError as exc:
            raise ScanError("cannot stat %s: %s" % (safe_name(path), exc.strerror or exc))
        if stat.S_ISLNK(st.st_mode):
            inv.symlinks.append(path)
            continue
        if stat.S_ISDIR(st.st_mode):
            inv.submodules.append(path)
            continue
        if not stat.S_ISREG(st.st_mode):
            raise ScanError("%s is neither a regular file, a symlink nor a directory" % safe_name(path))
        parent = os.path.dirname(full) or root
        if parent not in checked_dirs:
            real_parent = os.path.realpath(parent)
            checked_dirs[parent] = real_parent == root_real or real_parent.startswith(root_real + os.sep)
        if not checked_dirs[parent]:
            raise ScanError("%s resolves outside the checkout" % safe_name(path))
        try:
            with open(full, "rb"):
                pass
        except OSError as exc:
            raise ScanError("cannot read %s: %s" % (safe_name(path), exc.strerror or exc))
        inv.files.append(path)
    return inv


class Task:
    def __init__(self, path, argv, stdin_path=None):
        self.path = path
        self.argv = argv
        self.stdin_path = stdin_path


def detector_path_arg(path):
    # A relative path that starts with "-" would be read by gitleaks as a flag.
    return "./" + path if path.startswith("-") else path


def build_tasks(files, detector, tmpdir, grep="grep"):
    tasks = []
    for path in files:
        if os.path.basename(path) != "go.sum":
            tasks.append(Task(path, list(detector) + ["dir"] + list(DETECTOR_FLAGS) + [detector_path_arg(path)]))
            continue
        source = path
        if path == "go.sum":
            source = filter_go_sum(path, tmpdir, grep)
        tasks.append(Task(path, list(detector) + ["stdin"] + list(DETECTOR_FLAGS), stdin_path=source))
    return tasks


def filter_go_sum(path, tmpdir, grep):
    """Write the root go.sum without its exact checksum entries (same grep -Ev as the shell scanner)."""
    fd, out_path = tempfile.mkstemp(dir=tmpdir, prefix="gosum-")
    try:
        with os.fdopen(fd, "wb") as out:
            proc = subprocess.run([grep, "-Ev", GOSUM_ENTRY, "--", path],
                                  stdout=out, stdin=subprocess.DEVNULL, check=False)
    except OSError as exc:
        raise ScanError("cannot run grep to filter go.sum: %s" % (exc.strerror or exc))
    if proc.returncode not in (0, 1):  # 1 = every line was a checksum entry; anything else is an error
        raise ScanError("filtering go.sum failed with status %d" % proc.returncode)
    return out_path


class Running:
    def __init__(self, task, proc, output, stdin_handle):
        self.task = task
        self.proc = proc
        self.output = output
        self.stdin_handle = stdin_handle


def spawn(argv, stdin_path, output):
    """Start one detector child. A seam for tests; the only place a child is created."""
    stdin_handle = open(stdin_path, "rb") if stdin_path else None
    try:
        proc = subprocess.Popen(argv, stdin=stdin_handle if stdin_handle else subprocess.DEVNULL,
                                stdout=output, stderr=subprocess.STDOUT, close_fds=True)
    except BaseException:
        if stdin_handle:
            stdin_handle.close()
        raise
    return proc, stdin_handle


def stop_and_collect(active):
    """TERM, then KILL, every child still running; wait for all. Returns the number not collected."""
    for run in active:
        if run.proc.poll() is None:
            try:
                run.proc.terminate()
            except OSError:
                pass
    deadline = time.monotonic() + TERM_SECONDS
    while time.monotonic() < deadline and any(r.proc.poll() is None for r in active):
        time.sleep(POLL_SECONDS)
    for run in active:
        if run.proc.poll() is None:
            try:
                run.proc.kill()
            except OSError:
                pass
    deadline = time.monotonic() + KILL_SECONDS
    while time.monotonic() < deadline and any(r.proc.poll() is None for r in active):
        time.sleep(POLL_SECONDS)
    lost = 0
    for run in active:
        if run.proc.poll() is None:
            lost += 1
        else:
            release(run)
    return lost


def release(run):
    if run.stdin_handle:
        run.stdin_handle.close()
        run.stdin_handle = None
    if run.output:
        run.output.close()
        run.output = None


def relay(run, status, err):
    """Write one finished child's captured output in a single piece, then its verdict line."""
    run.output.seek(0)
    data = run.output.read(MAX_RELAY_BYTES + 1)
    chunk = data[:MAX_RELAY_BYTES]
    shown = safe_name(run.task.path)
    if shown != run.task.path:
        # The detector prints the path it was given; do not let a file name with line breaks
        # or control characters write forged lines into the report.
        chunk = chunk.replace(os.fsencode(run.task.path), shown.encode())
    if len(data) > MAX_RELAY_BYTES:
        chunk += b"\n[output truncated]\n"
    if status == 0:
        verdict = b""
    elif status == 1:
        verdict = ("SECRET SCAN FAILED: %s\n" % safe_name(run.task.path)).encode()
    else:
        verdict = ("SECRET SCAN FAILED: %s (detector error, status %d)\n" % (safe_name(run.task.path), status)).encode()
    err.write(chunk + verdict)
    err.flush()


class Result:
    def __init__(self):
        self.scanned = 0
        self.findings = 0
        self.errors = 0
        self.peak_active = 0
        self.enumerate_seconds = 0.0
        self.scan_seconds = 0.0


def run_tasks(tasks, tmpdir, max_workers, err, result):
    pending = collections.deque(tasks)
    active = []
    try:
        while pending or active:
            while pending and len(active) < max_workers:
                task = pending.popleft()
                output = tempfile.TemporaryFile(dir=tmpdir)
                try:
                    proc, stdin_handle = spawn(task.argv, task.stdin_path, output)
                except BaseException as exc:
                    output.close()
                    if not isinstance(exc, OSError):
                        raise
                    result.errors += 1
                    err.write(("SECRET SCAN FAILED: %s (cannot start detector: %s)\n"
                               % (safe_name(task.path), exc.strerror or exc)).encode())
                    err.flush()
                    continue
                active.append(Running(task, proc, output, stdin_handle))
                result.peak_active = max(result.peak_active, len(active))
            finished = [r for r in active if r.proc.poll() is not None]
            if not finished:
                time.sleep(POLL_SECONDS)
                continue
            for run in finished:
                active.remove(run)
                status = run.proc.returncode
                relay(run, status, err)
                release(run)
                if status == 0:
                    result.scanned += 1
                elif status == 1:
                    result.scanned += 1
                    result.findings += 1
                else:
                    result.errors += 1
    except BaseException:
        lost = stop_and_collect(active)
        if lost:
            err.write(("ERROR: %d detector process(es) could not be collected; cleanup is incomplete.\n" % lost).encode())
            err.flush()
        raise


def install_interrupt_handlers():
    if threading.current_thread() is not threading.main_thread():
        return {}
    def handler(signum, frame):
        raise ScanInterrupted(signum)
    previous = {}
    for sig in INTERRUPT_CODES:
        previous[sig] = signal.signal(sig, handler)
    return previous


def restore_handlers(previous):
    for sig, old in previous.items():
        signal.signal(sig, old)


def run_scan(root=".", detector=DETECTOR, max_workers=MAX_WORKERS, err=None, git="git", grep="grep"):
    """Scan the tracked working tree under `root` (the current directory). Returns the exit status."""
    err = err if err is not None else sys.stderr.buffer
    max_workers = max(1, min(max_workers, MAX_WORKERS))
    previous = install_interrupt_handlers()
    tmpdir = tempfile.mkdtemp(prefix="secret-scan.")
    try:
        status = scan_tree(root, detector, max_workers, err, git, grep, tmpdir)
    finally:
        restore_handlers(previous)
    try:
        for name in os.listdir(tmpdir):
            os.unlink(os.path.join(tmpdir, name))
        os.rmdir(tmpdir)
    except OSError as exc:
        err.write(("ERROR: could not remove the private scan directory %s: %s\n" % (tmpdir, exc)).encode())
        err.flush()
        return status or 1  # a cleanup failure never lets a scan pass
    return status


def scan_tree(root, detector, max_workers, err, git, grep, tmpdir):
    result = Result()
    start = time.monotonic()
    try:
        paths = list_tracked(git)
        inv = classify(paths, root)
    except ScanError as exc:
        err.write(("ERROR: %s\n" % exc).encode())
        err.flush()
        return 1
    result.enumerate_seconds = time.monotonic() - start
    for path in inv.symlinks:
        err.write(("NOTE: tracked symlink not scanned (its target is not followed): %s\n" % safe_name(path)).encode())
    for path in inv.submodules:
        err.write(("NOTE: tracked directory entry (submodule) not scanned: %s\n" % safe_name(path)).encode())
    err.flush()
    start = time.monotonic()
    try:
        tasks = build_tasks(inv.files, detector, tmpdir, grep)
        run_tasks(tasks, tmpdir, max_workers, err, result)
    except ScanError as exc:
        err.write(("ERROR: %s\n" % exc).encode())
        err.flush()
        return 1
    except ScanInterrupted as exc:
        err.write(b"ERROR: scan interrupted; running detector processes were stopped and collected.\n")
        err.flush()
        return exc.code
    except Exception as exc:  # fail closed on anything unexpected
        err.write(("ERROR: scan failed unexpectedly: %s: %s\n" % (type(exc).__name__, exc)).encode())
        err.flush()
        return 1
    result.scan_seconds = time.monotonic() - start
    fail = 1 if (result.findings or result.errors) else 0
    err.write(("secrets: detail listed=%d scanned=%d findings=%d errors=%d deleted=%d symlinks=%d submodules=%d "
               "max_workers=%d peak_active=%d enumerate_seconds=%.3f scan_seconds=%.3f\n"
               % (len(paths), result.scanned, result.findings, result.errors, inv.deleted,
                  len(inv.symlinks), len(inv.submodules), max_workers, result.peak_active,
                  result.enumerate_seconds, result.scan_seconds)).encode())
    if result.scanned == 0:
        err.write(b"ERROR: no tracked files were scanned; refusing to report success.\n")
        err.flush()
        return 1
    err.write(("secrets: scanned %d tracked files, exit %d\n" % (result.scanned, fail)).encode())
    err.flush()
    return fail


def main(argv):
    if len(argv) != 1:
        sys.stderr.write("usage: scan_secrets.py (takes no arguments)\n")
        return 2
    return run_scan()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
