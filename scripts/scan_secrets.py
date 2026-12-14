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
handle; nothing is discovered by name or number). A child is registered in the scheduler's
active list BEFORE it is created, so no point between creation and registration exists
at which an interrupt could lose it.

Interrupts. SIGINT, SIGTERM and SIGHUP never raise out of arbitrary code: the handler only
records the FIRST signal (later ones are ignored, so repeated signals cannot break the
collection already under way). The scheduler checks the record between steps, then stops
(TERM, then KILL) and collects every child it owns, git and grep included, removes the
private directory and restores the previous handlers, in that order, whatever happened.
The scan then exits 130 (SIGINT), 143 (SIGTERM) or 129 (SIGHUP). The report says the
children were collected only when every one was; otherwise it says which were not and the
status stays non-zero. Unrelated processes are never touched.

Output. Each child's combined stdout and stderr (gitleaks writes findings with the secret
redacted) is read through a pipe by the single scheduler thread. At most
MAX_RELAY_BYTES + len(path) + 1 bytes of it are KEPT in memory (the rest is read and
discarded, so a verbose detector can neither block nor grow the scanner); at most
MAX_RELAY_BYTES are written, in one piece when the child finishes, so diagnostics of
different files never interleave. A file name is replaced by its escaped form in the
detector's output BEFORE the cut (the extra bytes kept are what make that exact at the
boundary), carriage returns are escaped, and any line that would begin like a status line
this scanner writes is marked, so detector output cannot impersonate a verdict. The
private temporary directory (go.sum filtering only) is removed after every child has been
collected; a failure to remove it, or to write the report, fails the scan.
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


class Guard:
    """Records the first interrupt signal; the handler itself never raises."""

    def __init__(self):
        self.signum = None
        self.uncollected = 0   # child processes that could not be collected
        self.previous = {}

    def _handler(self, signum, frame):
        if self.signum is None:
            self.signum = signum

    def install(self):
        if threading.current_thread() is not threading.main_thread():
            return
        for sig in INTERRUPT_CODES:
            self.previous[sig] = signal.signal(sig, self._handler)

    def restore(self):
        for sig, old in list(self.previous.items()):
            try:
                signal.signal(sig, old if old is not None else signal.SIG_DFL)
            except (OSError, ValueError, TypeError):
                pass
        self.previous.clear()

    def check(self):
        if self.signum is not None:
            raise ScanInterrupted(self.signum)


class Reporter:
    """Writes the report; a failed write is remembered (and fails the scan), never raised."""

    def __init__(self, stream):
        self.stream = stream
        self.failed = False

    def write(self, data):
        try:
            self.stream.write(data)
        except (OSError, ValueError):
            self.failed = True

    def flush(self):
        try:
            self.stream.flush()
        except (OSError, ValueError):
            self.failed = True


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


def list_tracked(git="git", guard=None):
    """Git-tracked paths as str. A failed or truncated listing raises ScanError."""
    guard = guard or Guard()
    with tempfile.TemporaryFile() as listing:
        status = run_owned([git, "ls-files", "-z", "--cached", "--deduplicate"], guard, listing, "git")
        if status != 0:
            raise ScanError("git ls-files failed with status %d" % status)
        listing.seek(0)
        data = listing.read()
    return split_listing(data)


def run_owned(argv, guard, stdout, what):
    """Run one short helper child to completion. It is stopped and collected on any exit."""
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=stdout, close_fds=True)
    except OSError as exc:
        raise ScanError("cannot run %s: %s" % (what, exc.strerror or exc))
    try:
        while proc.poll() is None:
            guard.check()
            time.sleep(POLL_SECONDS)
        return proc.returncode
    finally:
        if proc.poll() is None:
            guard.uncollected += collect_procs([proc])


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


def build_tasks(files, detector, tmpdir, grep="grep", guard=None):
    tasks = []
    for path in files:
        if os.path.basename(path) != "go.sum":
            tasks.append(Task(path, list(detector) + ["dir"] + list(DETECTOR_FLAGS) + [detector_path_arg(path)]))
            continue
        source = path
        if path == "go.sum":
            source = filter_go_sum(path, tmpdir, grep, guard)
        tasks.append(Task(path, list(detector) + ["stdin"] + list(DETECTOR_FLAGS), stdin_path=source))
    return tasks


def filter_go_sum(path, tmpdir, grep, guard=None):
    """Write the root go.sum without its exact checksum entries (same grep -Ev as the shell scanner)."""
    guard = guard or Guard()
    fd, out_path = tempfile.mkstemp(dir=tmpdir, prefix="gosum-")
    with os.fdopen(fd, "wb") as out:
        status = run_owned([grep, "-Ev", GOSUM_ENTRY, "--", path], guard, out, "grep to filter go.sum")
    if status not in (0, 1):  # 1 = every line was a checksum entry; anything else is an error
        raise ScanError("filtering go.sum failed with status %d" % status)
    return out_path


class Running:
    def __init__(self, task, rfd, limit):
        self.task = task
        self.proc = None            # set right after the child is created
        self.rfd = rfd              # read end of the output pipe
        self.stdin_handle = None
        self.limit = limit          # most bytes of output kept
        self.captured = bytearray()
        self.dropped = 0            # bytes read and discarded beyond the limit
        self.eof = False


def spawn(argv, stdin_path, output):
    """Start one detector child; `output` is the write end of its output pipe. A seam for tests."""
    stdin_handle = open(stdin_path, "rb") if stdin_path else None
    try:
        proc = subprocess.Popen(argv, stdin=stdin_handle if stdin_handle else subprocess.DEVNULL,
                                stdout=output, stderr=subprocess.STDOUT, close_fds=True)
    except BaseException:
        if stdin_handle:
            stdin_handle.close()
        raise
    return proc, stdin_handle


def _poll(proc):
    try:
        return proc.poll()
    except Exception:
        return None  # cannot establish that it was collected


def collect_procs(procs):
    """TERM, then KILL, every process still running and wait. Returns how many are NOT collected.

    Every step is attempted for every process whatever happens to the others."""
    def each(action):
        for proc in procs:
            try:
                action(proc)
            except Exception:
                pass

    def alive():
        return any(_poll(p) is None for p in procs)

    each(lambda p: p.terminate() if _poll(p) is None else None)
    deadline = time.monotonic() + TERM_SECONDS
    while alive() and time.monotonic() < deadline:
        time.sleep(POLL_SECONDS)
    each(lambda p: p.kill() if _poll(p) is None else None)
    deadline = time.monotonic() + KILL_SECONDS
    while alive() and time.monotonic() < deadline:
        time.sleep(POLL_SECONDS)
    return sum(1 for p in procs if _poll(p) is None)


def stop_and_collect(active):
    """Stop and collect every started child, then release its handles. Returns the number not collected."""
    lost = collect_procs([r.proc for r in active if r.proc is not None])
    for run in active:
        try:
            release(run)
        except Exception:
            pass
    return lost


def release(run):
    handle, run.stdin_handle = run.stdin_handle, None
    rfd, run.rfd = run.rfd, None
    try:
        if handle:
            handle.close()
    finally:
        if rfd is not None:
            os.close(rfd)


def drain(run, max_reads=16):
    """Read what the child has written so far; keep at most run.limit bytes, discard the rest."""
    if run.rfd is None or run.eof:
        return
    for _ in range(max_reads):
        try:
            chunk = os.read(run.rfd, 65536)
        except BlockingIOError:
            return
        except OSError:
            run.eof = True
            return
        if not chunk:
            run.eof = True
            return
        room = max(0, run.limit - len(run.captured))
        run.captured += chunk[:room]
        run.dropped += len(chunk) - min(room, len(chunk))


OWNED_LINE = re.compile(rb"(?m)^(?=secrets:|SECRET SCAN FAILED|ERROR:|NOTE:)")


def relay(run, status, err):
    """Write one finished child's output in a single piece, then its verdict line."""
    shown = safe_name(run.task.path)
    chunk = bytes(run.captured)
    if shown != run.task.path:
        # The detector prints the path it was given. Replace it BEFORE cutting: the capture
        # keeps len(path) extra bytes so a name that straddles the cut is still replaced whole.
        chunk = chunk.replace(os.fsencode(run.task.path), shown.encode())
    truncated = run.dropped > 0 or len(chunk) > MAX_RELAY_BYTES
    chunk = chunk[:MAX_RELAY_BYTES].replace(b"\r", b"\\r")
    chunk = OWNED_LINE.sub(b"| ", chunk)  # detector text can never start a line like a scanner status line
    if truncated:
        chunk += b"\n[output truncated]"
    if chunk and not chunk.endswith(b"\n"):
        chunk += b"\n"
    if status == 0:
        verdict = b""
    elif status == 1:
        verdict = ("SECRET SCAN FAILED: %s\n" % shown).encode()
    else:
        verdict = ("SECRET SCAN FAILED: %s (detector error, status %d)\n" % (shown, status)).encode()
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


def run_tasks(tasks, tmpdir, max_workers, err, result, guard=None):
    guard = guard or Guard()
    pending = collections.deque(tasks)
    active = []
    try:
        while pending or active:
            guard.check()
            while pending and len(active) < max_workers:
                guard.check()
                task = pending.popleft()
                rfd, wfd = os.pipe()
                try:
                    os.set_blocking(rfd, False)
                except BaseException:
                    os.close(rfd)
                    os.close(wfd)
                    raise
                run = Running(task, rfd, MAX_RELAY_BYTES + len(os.fsencode(task.path)) + 1)
                active.append(run)  # registered before the child exists: nothing can lose it
                try:
                    run.proc, run.stdin_handle = spawn(task.argv, task.stdin_path, wfd)
                except BaseException as exc:
                    active.remove(run)
                    release(run)
                    if not isinstance(exc, OSError):
                        raise
                    result.errors += 1
                    err.write(("SECRET SCAN FAILED: %s (cannot start detector: %s)\n"
                               % (safe_name(task.path), exc.strerror or exc)).encode())
                    err.flush()
                    continue
                finally:
                    os.close(wfd)
                result.peak_active = max(result.peak_active, len(active))
            for run in active:
                drain(run)
            finished = [r for r in active if r.proc is not None and r.proc.poll() is not None]
            if not finished:
                time.sleep(POLL_SECONDS)
                continue
            for run in finished:
                active.remove(run)
                drain(run, 64)  # whatever it wrote before it exited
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
        guard.uncollected += stop_and_collect(active)
        raise


def remove_private_dir(tmpdir, err):
    """Remove the private directory. Returns False (after reporting) if that failed."""
    try:
        for name in os.listdir(tmpdir):
            os.unlink(os.path.join(tmpdir, name))
        os.rmdir(tmpdir)
    except OSError as exc:
        err.write(("ERROR: could not remove the private scan directory %s: %s\n" % (tmpdir, exc)).encode())
        err.flush()
        return False
    return True


def run_scan(root=".", detector=DETECTOR, max_workers=MAX_WORKERS, err=None, git="git", grep="grep"):
    """Scan the tracked working tree under `root` (the current directory). Returns the exit status."""
    out = Reporter(err if err is not None else sys.stderr.buffer)
    max_workers = max(1, min(max_workers, MAX_WORKERS))
    guard = Guard()
    tmpdir = None
    status = 1
    removed = True
    try:
        try:
            guard.install()
            guard.check()
            tmpdir = tempfile.mkdtemp(prefix="secret-scan.")
            guard.check()
            status = scan_tree(root, detector, max_workers, out, git, grep, tmpdir, guard)
        except ScanInterrupted as exc:
            out.write(b"ERROR: scan interrupted before any detector was started.\n")
            status = exc.code
        except Exception as exc:  # fail closed on anything unexpected
            out.write(("ERROR: scan failed unexpectedly: %s: %s\n" % (type(exc).__name__, exc)).encode())
            status = 1
    finally:
        # Unconditional, in this order: the directory is removed while the handlers still
        # defer any further signal, then the previous handlers are put back.
        try:
            if tmpdir is not None:
                removed = remove_private_dir(tmpdir, out)
        finally:
            guard.restore()
    if guard.uncollected:
        out.write(("ERROR: %d process(es) could not be collected; cleanup is incomplete.\n" % guard.uncollected).encode())
    out.flush()
    if guard.signum is not None and status == 0:
        status = INTERRUPT_CODES.get(guard.signum, 1)  # a signal arrived: never report success
    if not removed or out.failed or guard.uncollected:
        status = status or 1  # a cleanup or reporting failure never lets a scan pass
    return status


def scan_tree(root, detector, max_workers, err, git, grep, tmpdir, guard):
    try:
        return scan_phases(root, detector, max_workers, err, git, grep, tmpdir, guard)
    except ScanError as exc:
        err.write(("ERROR: %s\n" % exc).encode())
        err.flush()
        return 1
    except ScanInterrupted as exc:
        if guard.uncollected:
            err.write(("ERROR: scan interrupted; %d process(es) could not be collected.\n" % guard.uncollected).encode())
        else:
            err.write(b"ERROR: scan interrupted; every process this scan started was stopped and collected.\n")
        err.flush()
        return exc.code
    except Exception as exc:  # fail closed on anything unexpected
        err.write(("ERROR: scan failed unexpectedly: %s: %s\n" % (type(exc).__name__, exc)).encode())
        err.flush()
        return 1


def scan_phases(root, detector, max_workers, err, git, grep, tmpdir, guard):
    result = Result()
    start = time.monotonic()
    paths = list_tracked(git, guard)
    inv = classify(paths, root)
    guard.check()
    result.enumerate_seconds = time.monotonic() - start
    for path in inv.symlinks:
        err.write(("NOTE: tracked symlink not scanned (its target is not followed): %s\n" % safe_name(path)).encode())
    for path in inv.submodules:
        err.write(("NOTE: tracked directory entry (submodule) not scanned: %s\n" % safe_name(path)).encode())
    err.flush()
    start = time.monotonic()
    tasks = build_tasks(inv.files, detector, tmpdir, grep, guard)
    run_tasks(tasks, tmpdir, max_workers, err, result, guard)
    guard.check()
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
