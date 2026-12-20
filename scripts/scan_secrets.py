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

Batching (bounded, path-preserving, conservative)
  Ordinary files are grouped (at most 32 files, 8 MiB of content and 32 KiB of relative-path
  bytes per group) and scanned by ONE detector run, `gitleaks dir ... .`, whose working
  directory is a private 0700 snapshot holding byte copies of the members at their original
  repository-relative paths. A path is batched only when its name is plain (parent components
  `[A-Za-z0-9_-]+`, leaf `[A-Za-z0-9_.][A-Za-z0-9_.-]*`) and no parent component is one gitleaks'
  built-in allowlist could prune as a DIRECTORY (vendor, node_modules, bower_components, env,
  venv, virtualenv, gradlew, mvnw, case-insensitively). Everything else, every go.sum, every
  file over the byte budget, a lone leftover file, and the whole scan when GITLEAKS_CONFIG,
  GITLEAKS_CONFIG_TOML, a root .gitleaks.toml or a root .gitleaksignore is present, keeps the
  original one-detector-per-file route. Nothing is excluded to fit a budget.
  A group that exits 0 completes its members only if it printed nothing and its snapshot is
  still byte-identical to what was copied. A group that exits 1 FAILS THE SCAN and its members
  are re-scanned one by one (same detector, same flags, same snapshot bytes) so each finding
  is reported under its own path; a clean re-scan never clears the group failure. Any other
  group status, a preparation failure or an unexpected clean-exit diagnostic is an error.

Concurrency. At most MAX_WORKERS (4) detector child processes exist at once, and at most
MAX_SNAPSHOTS (4) batch snapshots exist at once. There is no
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
import hashlib
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time

MAX_WORKERS = 4
MAX_RELAY_BYTES = 64 * 1024
BATCH_MAX_FILES = 32
BATCH_MAX_BYTES = 8 * 1024 * 1024
BATCH_MAX_PATH_BYTES = 32 * 1024
MAX_SNAPSHOTS = 4
COPY_CHUNK = 1024 * 1024
LABEL_PATH_CHARS = 120
TERM_SECONDS = 5.0
KILL_SECONDS = 5.0
POLL_SECONDS = 0.002

DETECTOR = ("gitleaks",)
DETECTOR_FLAGS = ("--redact", "-v", "--no-banner", "--log-level", "warn", "--exit-code", "1")

# A structurally valid go.sum entry (extended regular expression); identical to scan-secrets.sh.
GOSUM_ENTRY = r"^[A-Za-z0-9._~/-]+ v[0-9][A-Za-z0-9.+-]*(/go\.mod)? h1:[A-Za-z0-9+/]{43}=$"

INTERRUPT_CODES = {signal.SIGINT: 130, signal.SIGTERM: 143, signal.SIGHUP: 129}

# Directory names gitleaks' built-in path allowlist can prune when it walks a directory (it tests
# every directory prefix, a per-file scan tests only the whole path). Compared case-insensitively.
PRUNABLE_PARENTS = frozenset(("vendor", "node_modules", "bower_components", "env", "venv",
                              "virtualenv", "gradlew", "mvnw"))
PARENT_NAME = re.compile(r"[A-Za-z0-9_-]+\Z")
LEAF_NAME = re.compile(r"[A-Za-z0-9_.][A-Za-z0-9_.-]*\Z")
ROOT_CONFIG_NAMES = (".gitleaks.toml", ".gitleaksignore")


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
        self.cleanup_failures = 0  # private snapshots/directories that could not be removed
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
        while True:
            try:
                status = proc.poll()
            except Exception as exc:
                # Not being able to observe the child is not evidence that it exited.
                raise ScanError("cannot observe %s: %s" % (what, exc))
            if status is not None:
                return status
            guard.check()
            time.sleep(POLL_SECONDS)
    finally:
        # Collection is always attempted; a child whose exit cannot be confirmed stays counted as uncollected.
        if _poll(proc) is None:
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
        self.identity = {}     # path -> (device, inode, size, mtime_ns) when classified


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
        inv.identity[path] = (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)
    return inv


class Task:
    """One detector run. kind: "file" (one input, the original route), "group" (a batch), "diag" (one
    member of a failed batch, re-scanned alone against the same snapshot bytes)."""

    def __init__(self, path, argv, stdin_path=None, kind="file", group=None, cwd=None):
        self.path = path
        self.argv = argv
        self.stdin_path = stdin_path
        self.kind = kind
        self.group = group
        self.cwd = cwd


class Group:
    """A batch of plain-named inputs scanned together from one private snapshot."""

    def __init__(self, members):
        self.members = members
        self.snapshot_root = None   # set when the snapshot is registered, before it exists
        self.records = {}           # path -> (size, sha256) of the bytes copied
        self.readers = 0            # detector runs (the group run, then re-scans) still using the snapshot
        self.verdict = None         # "finding" once the group run exits 1
        self.diag_findings = 0
        self.released = False

    def label(self):
        first = safe_name(self.members[0])
        if len(first) > LABEL_PATH_CHARS:
            first = first[:LABEL_PATH_CHARS] + "..."
        return "batch of %d files (first: %s)" % (len(self.members), first)


class BatchPrepError(Exception):
    """A snapshot could not be prepared faithfully. The group is an ERROR; its members are not scanned."""


def detector_path_arg(path):
    # A relative path that starts with "-" would be read by gitleaks as a flag.
    return "./" + path if path.startswith("-") else path


def batch_eligible(path, size):
    """True only for a plain relative path whose directory prefixes cannot be pruned by the detector."""
    if size > BATCH_MAX_BYTES or os.path.basename(path) == "go.sum":
        return False
    parts = path.split("/")
    if parts[-1] in (".", "..") or not LEAF_NAME.match(parts[-1]) or len(os.fsencode(path)) + 1 > BATCH_MAX_PATH_BYTES:
        return False
    return all(PARENT_NAME.match(p) and p.lower() not in PRUNABLE_PARENTS for p in parts[:-1])


def resolve_executable(name):
    """Absolute path of the detector, found in the ORIGINAL context (a relative PATH entry or a
    relative name must not be re-resolved from inside snapshot data). None if it cannot be found."""
    found = name if os.sep in name else shutil.which(name)
    if not found:
        return None
    found = os.path.abspath(found)
    return found if os.path.isfile(found) and os.access(found, os.X_OK) else None


def batch_context(paths, root, detector):
    """Returns (resolved detector executable, None) when batching is safe for this scan, else (None, reason).

    The reason is a fixed phrase: never a configuration value."""
    for var in ("GITLEAKS_CONFIG", "GITLEAKS_CONFIG_TOML"):
        if os.environ.get(var):
            return None, "%s is set" % var
    tracked = set(paths)
    for name in ROOT_CONFIG_NAMES:
        if name in tracked or os.path.lexists(os.path.join(root, name)):
            return None, "a root %s is present" % name
    exe = resolve_executable(detector[0])
    if exe is None:
        return None, "the detector executable cannot be resolved"
    return exe, None


def file_task(path, detector):
    return Task(path, list(detector) + ["dir"] + list(DETECTOR_FLAGS) + [detector_path_arg(path)])


def build_tasks(inv, detector, tmpdir, grep="grep", guard=None, executable=None):
    """Tasks for every classified input, each input in exactly one task. `executable` (the resolved
    detector) enables batching; without it every input keeps the original one-run-per-file route."""
    tasks = []
    state = {"members": [], "bytes": 0, "pbytes": 0, "keys": set()}

    def flush():
        members = state["members"]
        if len(members) >= 2:
            argv = [executable] + list(detector[1:]) + ["dir"] + list(DETECTOR_FLAGS) + ["."]
            group = Group(list(members))
            tasks.append(Task(group.label(), argv, kind="group", group=group))
        else:
            tasks.extend(file_task(m, detector) for m in members)
        state.update(members=[], bytes=0, pbytes=0, keys=set())

    for path in inv.files:
        if os.path.basename(path) == "go.sum":
            source = filter_go_sum(path, tmpdir, grep, guard) if path == "go.sum" else path
            tasks.append(Task(path, list(detector) + ["stdin"] + list(DETECTOR_FLAGS), stdin_path=source))
            continue
        size = inv.identity[path][2]
        if executable is None or not batch_eligible(path, size):
            tasks.append(file_task(path, detector))
            continue
        pbytes = len(os.fsencode(path)) + 1
        if (len(state["members"]) + 1 > BATCH_MAX_FILES or state["bytes"] + size > BATCH_MAX_BYTES
                or state["pbytes"] + pbytes > BATCH_MAX_PATH_BYTES):
            flush()
        key = path.lower()   # a case-insensitive filesystem would merge two such names in a snapshot
        if key in state["keys"]:
            tasks.append(file_task(path, detector))
            continue
        state["members"].append(path)
        state["keys"].add(key)
        state["bytes"] += size
        state["pbytes"] += pbytes
    flush()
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


def spawn(argv, stdin_path, output, cwd=None):
    """Start one detector child; `output` is the write end of its output pipe. A seam for tests.
    `cwd` is only given for a batch (its private snapshot); the executable is already absolute."""
    stdin_handle = open(stdin_path, "rb") if stdin_path else None
    try:
        proc = subprocess.Popen(argv, stdin=stdin_handle if stdin_handle else subprocess.DEVNULL,
                                stdout=output, stderr=subprocess.STDOUT, close_fds=True, cwd=cwd)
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
    """Stop and collect every started child, then release its handles. Returns the number not collected.

    A child that survives the first attempt gets one more; only a child confirmed collected is counted as
    collected, and nothing that child could still be reading may be removed otherwise (see uncollected_groups)."""
    procs = [r.proc for r in active if r.proc is not None]
    lost = collect_procs(procs)
    if lost:
        lost = collect_procs([p for p in procs if _poll(p) is None])
    for run in active:
        try:
            release(run)
        except Exception:
            pass
    return lost


def uncollected_groups(active):
    """Groups with a detector run (the batch itself or a re-scan) that is not confirmed collected."""
    return {r.task.group for r in active if r.task.group is not None and r.proc is not None and _poll(r.proc) is None}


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
    task = run.task
    shown = task.path if task.kind == "group" else safe_name(task.path)   # a group label is already printable
    chunk = bytes(run.captured)
    if task.kind != "group" and shown != task.path:
        # The detector prints the path it was given. Replace it BEFORE cutting: the capture
        # keeps len(path) extra bytes so a name that straddles the cut is still replaced whole.
        chunk = chunk.replace(os.fsencode(task.path), shown.encode())
    truncated = run.dropped > 0 or len(chunk) > MAX_RELAY_BYTES
    chunk = chunk[:MAX_RELAY_BYTES].replace(b"\r", b"\\r")
    chunk = OWNED_LINE.sub(b"| ", chunk)  # detector text can never start a line like a scanner status line
    if truncated:
        chunk += b"\n[output truncated]"
    if chunk and not chunk.endswith(b"\n"):
        chunk += b"\n"
    if status == 0:
        verdict = b""
    elif status == 1 and task.kind == "group":
        verdict = ("SECRET SCAN FAILED: %s reported a finding; each member is re-scanned below\n" % shown).encode()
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
        self.peak_snapshots = 0
        self.inputs = 0             # classified inputs (each counted once)
        self.incomplete = 0         # inputs NOT completed: errored runs, groups or preparation
        self.batched = 0            # inputs that went through a group run
        self.perfile = 0            # inputs that kept the one-run-per-file route
        self.groups = 0
        self.invocations = 0        # detector runs started (group, per-file, re-scan, go.sum)
        self.group_failures = 0     # groups whose run exited 1: a sticky failure
        self.unattributed = 0       # of those, groups no per-file re-scan reproduced
        self.fallback_reason = None
        self.enumerate_seconds = 0.0
        self.scan_seconds = 0.0


def remove_tree(path):
    """Remove a directory THIS scan created, never following a symbolic link.

    Returns None when `path` no longer exists, else a short description of what failed."""
    try:
        for name in os.listdir(path):
            full = os.path.join(path, name)
            if stat.S_ISDIR(os.lstat(full).st_mode):
                problem = remove_tree(full)
                if problem:
                    return problem
            else:
                os.unlink(full)
        os.rmdir(path)
    except FileNotFoundError:
        return None
    except OSError as exc:
        return str(exc)
    return None


def remove_checked(path):
    """remove_tree, then confirm. Returns None on success, else the problem."""
    problem = remove_tree(path)
    if problem is None and os.path.lexists(path):
        problem = "it still exists after removal"
    return problem


def _identity(st):
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns)


def copy_member(checkout, checkout_real, snapshot_root, path, expected, guard, parents_ok):
    """Copy one tracked file into the snapshot at the same relative path. Returns (size, sha256).

    The source is the regular file that was classified: a different type, a link, a parent that
    leaves the checkout, or any change of size/identity/mtime seen before, during or after the
    copy is a BatchPrepError. This detects observed changes only; it is not an atomic snapshot."""
    shown = safe_name(path)
    full = os.path.join(checkout, path)
    try:
        before = os.lstat(full)
        if not stat.S_ISREG(before.st_mode) or _identity(before) != expected:
            raise BatchPrepError("%s changed after it was inventoried" % shown)
        parent = os.path.dirname(full) or checkout
        if parent not in parents_ok:
            real = os.path.realpath(parent)
            parents_ok[parent] = real == checkout_real or real.startswith(checkout_real + os.sep)
        if not parents_ok[parent]:
            raise BatchPrepError("%s resolves outside the checkout" % shown)
        directory = snapshot_root
        for part in path.split("/")[:-1]:
            directory = os.path.join(directory, part)
            try:
                os.mkdir(directory, 0o700)
            except FileExistsError:
                pass
        nofollow = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        src = os.open(full, os.O_RDONLY | nofollow)
        try:
            if _identity(os.fstat(src)) != expected:
                raise BatchPrepError("%s changed while it was opened" % shown)
            dst = os.open(os.path.join(directory, path.split("/")[-1]), os.O_WRONLY | os.O_CREAT | os.O_EXCL | nofollow, 0o600)
            try:
                digest = hashlib.sha256()
                total = 0
                while True:
                    guard.check()
                    chunk = os.read(src, COPY_CHUNK)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > expected[2]:
                        raise BatchPrepError("%s grew while it was copied" % shown)
                    digest.update(chunk)
                    view = memoryview(chunk)
                    while view:
                        view = view[os.write(dst, view):]
                os.fchmod(dst, 0o400)
            finally:
                os.close(dst)
        finally:
            os.close(src)
        if total != expected[2] or _identity(os.lstat(full)) != expected:
            raise BatchPrepError("%s changed while it was copied" % shown)
        return total, digest.hexdigest()
    except OSError as exc:
        raise BatchPrepError("cannot copy %s: %s" % (shown, exc.strerror or exc))


def materialize(group, identity, checkout, guard):
    """Create the group's private snapshot (already registered) and copy every member into it."""
    try:
        os.mkdir(group.snapshot_root, 0o700)
    except OSError as exc:
        raise BatchPrepError("cannot create the private snapshot: %s" % (exc.strerror or exc))
    checkout_real = os.path.realpath(checkout)
    parents_ok = {}
    for path in group.members:
        guard.check()
        group.records[path] = copy_member(checkout, checkout_real, group.snapshot_root, path, identity[path], guard, parents_ok)


def verify_snapshot(group):
    """Problems (a short list) if the snapshot is not exactly the bytes that were copied."""
    problems = []
    seen = set()
    try:
        stack = [("", group.snapshot_root)]
        while stack:
            rel, directory = stack.pop()
            for name in os.listdir(directory):
                full = os.path.join(directory, name)
                relname = rel + name
                mode = os.lstat(full).st_mode
                if stat.S_ISDIR(mode):
                    stack.append((relname + "/", full))
                elif not stat.S_ISREG(mode):
                    problems.append("unexpected entry %s in the snapshot" % safe_name(relname))
                else:
                    seen.add(relname)
                    record = group.records.get(relname)
                    if record is None:
                        problems.append("unexpected file %s in the snapshot" % safe_name(relname))
                        continue
                    digest = hashlib.sha256()
                    total = 0
                    with open(full, "rb") as handle:
                        for chunk in iter(lambda: handle.read(COPY_CHUNK), b""):
                            total += len(chunk)
                            digest.update(chunk)
                    if (total, digest.hexdigest()) != record:
                        problems.append("%s no longer matches the bytes copied" % safe_name(relname))
    except OSError as exc:
        problems.append("the snapshot cannot be read back: %s" % (exc.strerror or exc))
    for path in group.members:
        if path not in seen:
            problems.append("%s is missing from the snapshot" % safe_name(path))
    return problems[:3]


def run_tasks(tasks, tmpdir, max_workers, err, result, guard=None, checkout=".", identity=None):
    guard = guard or Guard()
    identity = identity or {}
    pending = collections.deque(tasks)
    active = []
    live = []            # groups whose snapshot is registered and not yet released
    serial = [0]

    def emit(text):
        err.write(text.encode())
        err.flush()

    def release_group(group):
        if group.released:
            return
        group.released = True
        if group in live:
            live.remove(group)
        problem = remove_checked(group.snapshot_root) if group.snapshot_root else None
        if problem:
            guard.cleanup_failures += 1
            emit("ERROR: could not remove the private snapshot of %s: %s\n" % (group.label(), problem))

    def finalize(group):
        if group.verdict == "finding":
            problems = verify_snapshot(group)
            if problems:
                result.errors += 1
                emit("SECRET SCAN FAILED: the snapshot of %s changed during the re-scan (%s)\n" % (group.label(), "; ".join(problems)))
            if group.diag_findings == 0:
                result.unattributed += 1
                emit("SECRET SCAN FAILED: %s reported a finding that no per-file re-scan reproduced; the batch failure stands\n" % group.label())
        release_group(group)

    def reader_done(group):
        group.readers -= 1
        if group.readers == 0:
            finalize(group)

    def pick():
        for i, task in enumerate(pending):
            if task.kind != "group" or len(live) < MAX_SNAPSHOTS:
                del pending[i]
                return task
        return None

    def account_error(task, reason):
        result.errors += 1
        group = task.group
        if task.kind == "group":
            result.incomplete += len(group.members)
            emit("SECRET SCAN FAILED: %s %s\n" % (group.label(), reason))
            release_group(group)
        else:
            result.incomplete += 1
            emit("SECRET SCAN FAILED: %s %s\n" % (safe_name(task.path), reason))
            if task.kind == "diag":
                reader_done(group)

    def start(task):
        """Start one task. Returns False when it could not be started (already accounted for)."""
        group = task.group
        cwd = task.cwd
        if task.kind == "group":
            serial[0] += 1
            group.snapshot_root = os.path.join(tmpdir, "batch-%d" % serial[0])
            group.readers = 1
            live.append(group)   # registered BEFORE the directory exists: cleanup always knows it
            result.peak_snapshots = max(result.peak_snapshots, len(live))
            try:
                materialize(group, identity, checkout, guard)
            except BatchPrepError as exc:
                result.errors += 1
                result.incomplete += len(group.members)
                emit("SECRET SCAN FAILED: %s could not be prepared: %s\n" % (group.label(), exc))
                release_group(group)
                return False
            cwd = group.snapshot_root
        rfd, wfd = os.pipe()
        try:
            os.set_blocking(rfd, False)
        except BaseException:
            os.close(rfd)
            os.close(wfd)
            raise
        run = Running(task, rfd, MAX_RELAY_BYTES + (1 if task.kind == "group" else len(os.fsencode(task.path)) + 1))
        active.append(run)  # registered before the child exists: nothing can lose it
        try:
            result.invocations += 1
            run.proc, run.stdin_handle = spawn(task.argv, task.stdin_path, wfd, **({"cwd": cwd} if cwd else {}))
        except BaseException as exc:
            active.remove(run)
            release(run)
            if not isinstance(exc, OSError):
                raise
            account_error(task, "(cannot start detector: %s)" % (exc.strerror or exc))
            return False
        finally:
            os.close(wfd)
        result.peak_active = max(result.peak_active, len(active))
        return True

    def conclude_group(run, status):
        task = run.task
        group = task.group
        count = len(group.members)
        problems = verify_snapshot(group) if status in (0, 1) else []
        if status == 0:
            if run.captured or run.dropped:
                problems.insert(0, "the detector printed output on a clean exit")
            if problems:
                result.errors += 1
                result.incomplete += count
                emit("SECRET SCAN FAILED: %s is not trustworthy: %s\n" % (group.label(), "; ".join(problems)))
            else:
                result.scanned += count
            release_group(group)
        elif status == 1:
            group.verdict = "finding"
            result.group_failures += 1   # sticky: nothing that follows can clear it
            if problems:
                result.errors += 1
                result.incomplete += count
                emit("SECRET SCAN FAILED: the snapshot of %s is not trustworthy: %s\n" % (group.label(), "; ".join(problems)))
                release_group(group)
                return
            group.readers = count
            head = task.argv[:-1]
            for member in reversed(group.members):
                pending.appendleft(Task(member, head + [member], kind="diag", group=group, cwd=group.snapshot_root))
        else:
            result.errors += 1
            result.incomplete += count
            release_group(group)

    def conclude(run, status):
        task = run.task
        relay(run, status, err)
        release(run)
        if task.kind == "group":
            conclude_group(run, status)
        elif status in (0, 1):
            result.scanned += 1
            if status == 1:
                result.findings += 1
            if task.kind == "diag":
                if status == 1:
                    task.group.diag_findings += 1
                reader_done(task.group)
        else:
            result.errors += 1
            result.incomplete += 1
            if task.kind == "diag":
                reader_done(task.group)

    try:
        while pending or active:
            guard.check()
            while pending and len(active) < max_workers:
                guard.check()
                task = pick()
                if task is None:
                    break
                start(task)
            if not active and pending:
                raise ScanError("internal scheduling stall: tasks are pending but none can start")
            for run in active:
                drain(run)
            finished = [r for r in active if r.proc is not None and r.proc.poll() is not None]
            if not finished:
                time.sleep(POLL_SECONDS)
                continue
            for run in finished:
                active.remove(run)
                drain(run, 64)  # whatever it wrote before it exited
                conclude(run, run.proc.returncode)
    except BaseException:
        guard.uncollected += stop_and_collect(active)
        held = uncollected_groups(active)
        for group in list(live):   # only a snapshot none of whose readers could still be running
            if group in held:
                guard.cleanup_failures += 1
                emit("ERROR: the snapshot of %s is kept: a detector process reading it could not be collected\n" % group.label())
            else:
                release_group(group)
        raise


def remove_private_dir(tmpdir, err):
    """Remove the private directory and anything left in it. Returns False (after reporting) if that failed."""
    problem = remove_checked(tmpdir)
    if problem:
        err.write(("ERROR: could not remove the private scan directory %s: %s\n" % (tmpdir, problem)).encode())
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
            if tmpdir is not None and guard.uncollected:
                # A process this scan started may still be reading something in it: nothing is removed.
                out.write(("ERROR: the private scan directory %s is kept because %d process(es) that may still read it "
                           "could not be collected; remove it only after they are gone.\n" % (tmpdir, guard.uncollected)).encode())
                removed = False
            elif tmpdir is not None:
                removed = remove_private_dir(tmpdir, out)
        finally:
            guard.restore()
    if guard.uncollected:
        out.write(("ERROR: %d process(es) could not be collected; cleanup is incomplete.\n" % guard.uncollected).encode())
    out.flush()
    if guard.signum is not None and status == 0:
        status = INTERRUPT_CODES.get(guard.signum, 1)  # a signal arrived: never report success
    if not removed or out.failed or guard.uncollected or guard.cleanup_failures:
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
    executable, result.fallback_reason = batch_context(paths, root, detector)
    if result.fallback_reason:
        err.write(("NOTE: batching is off for this scan (%s); every input uses its own detector run\n" % result.fallback_reason).encode())
        err.flush()
    tasks = build_tasks(inv, detector, tmpdir, grep, guard, executable)
    result.inputs = len(inv.files)
    result.groups = sum(1 for t in tasks if t.kind == "group")
    result.batched = sum(len(t.group.members) for t in tasks if t.kind == "group")
    result.perfile = result.inputs - result.batched
    run_tasks(tasks, tmpdir, max_workers, err, result, guard, root, inv.identity)
    guard.check()
    result.scan_seconds = time.monotonic() - start
    if result.scanned + result.incomplete != result.inputs:   # every input is completed or reported, exactly once
        result.errors += 1
        err.write(("ERROR: input accounting mismatch: %d inputs, %d completed, %d incomplete.\n"
                   % (result.inputs, result.scanned, result.incomplete)).encode())
    fail = 1 if (result.findings or result.errors or result.group_failures) else 0
    err.write(("secrets: detail listed=%d scanned=%d findings=%d errors=%d deleted=%d symlinks=%d submodules=%d "
               "max_workers=%d peak_active=%d enumerate_seconds=%.3f scan_seconds=%.3f "
               "inputs=%d batched=%d perfile=%d groups=%d invocations=%d incomplete=%d peak_snapshots=%d\n"
               % (len(paths), result.scanned, result.findings + result.unattributed, result.errors, inv.deleted,
                  len(inv.symlinks), len(inv.submodules), max_workers, result.peak_active,
                  result.enumerate_seconds, result.scan_seconds, result.inputs, result.batched, result.perfile,
                  result.groups, result.invocations, result.incomplete, result.peak_snapshots)).encode())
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
