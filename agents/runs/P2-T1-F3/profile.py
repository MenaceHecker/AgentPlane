#!/usr/bin/env python3
"""Diagnostic profiler for the repository's four unchanged secret-scan stages (P2-T1-F3).

This is an evidence artifact, not product code and not wired into CI. It runs, sequentially and
unmodified, the four stage commands of the CI `gitleaks` job against one checkout, measuring wall
time with a monotonic clock, and records the real exit status and output of each. It does not wrap
or substitute the detector, and it never edits the checkout.

    python3 -B -I profile.py --repo <absolute checkout> --output-dir <private dir> --repeats 3
    python3 -B -I profile.py --compare <results-a.json> <results-b.json> --output <file>

Rules the runner enforces (each has a control in test_profile.py):
  * the output directory is private (0700), new or empty, and outside the measured checkout, so
    evidence creation never changes an input set;
  * the checkout must be a clean Git work tree; before AND after every stage the scanner/workflow/config
    bytes, the NUL-safe tracked-file inventory and `git status` are re-checked, and any change fails
    the run (a failed precheck skips the stage; the whole-run before/after hashes are kept too);
  * a failed stage keeps its exit status, duration and output and makes the whole run fail, but later
    stages are still measured;
  * every child runs in its own session; spawn-to-registration and collection are protected from
    SIGINT/SIGTERM/SIGHUP (recorded, delivered afterwards; repeats are counted, never abandon cleanup);
    the child and any descendant are collected by the owned process group, never by process name, and
    the outcome is VERIFIED: `collected`, `survivors` or `indeterminate` (a permission error is absence
    only when `ps` shows a zombie-only group). Anything but `collected` fails the run and is reported;
  * a stage that leaves anything in its private TMPDIR fails the run;
  * an inventory that is incomplete (a listed path missing), whose paths are not exactly the tracked
    set, or that is malformed/duplicated in a saved manifest cannot produce a successful report or
    parity result;
  * the report is written atomically; a write failure is a failed run.
Only the standard library is used. Output contains no file contents; paths are JSON-escaped.
"""

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time

STAGES = (
    ("history", ("gitleaks", "git", "--redact", "--no-banner", "--log-opts=--all", ".")),
    ("working-tree", ("make", "secrets")),
    ("go-sum-history", ("make", "secrets-history")),
    ("selftest", ("make", "secrets-selftest")),
)

# Scanner, workflow and configuration bytes whose identity must not change while measuring.
SOURCE_FILES = (
    "scripts/scan_secrets.py",
    "scripts/scan-secrets.sh",
    "scripts/test-secrets.sh",
    "scripts/tests/test_secret_scan.py",
    "Makefile",
    ".github/workflows/ci.yml",
    ".gitleaks.toml",
    ".pre-commit-config.yaml",
)

SIZE_BUCKETS = (0, 1024, 10 * 1024, 100 * 1024, 1024 * 1024, 10 * 1024 * 1024)
STAGE_TIMEOUT_SECONDS = 3600
TERM_GRACE_SECONDS = 5
KILL_GRACE_SECONDS = 5
REAP_SECONDS = 10


class Interrupted(BaseException):
    """SIGTERM or SIGHUP arrived. (SIGINT is delivered as KeyboardInterrupt.)"""

    def __init__(self, signum):
        super().__init__("signal %d" % signum)
        self.signum = signum


class _SignalGate:
    """Re-entrant handler for SIGINT/SIGTERM/SIGHUP.

    Outside a deferred section the first signal raises (KeyboardInterrupt / Interrupted). Inside one
    it is only recorded and delivered when the outermost deferred section exits without another
    exception in flight. Once one has been delivered, later signals are only counted, so repeated
    interrupts cannot abandon cleanup. A signal whose disposition was already SIG_IGN at install time
    is left ignored (a background job's choice). Handlers can only be installed from the main thread.
    """

    SIGNALS = tuple(getattr(signal, n) for n in ("SIGINT", "SIGTERM", "SIGHUP") if hasattr(signal, n))

    def __init__(self):
        self.depth = 0
        self.defer = 0
        self.tripped = False
        self.pending = []
        self.received = []
        self.previous = {}

    def _handler(self, signum, frame):
        self.received.append(signum)
        if self.defer or self.tripped:
            if not self.tripped:
                self.pending.append(signum)
            return
        self.tripped = True
        _raise_for(signum)

    def __enter__(self):
        if self.depth == 0:
            self.tripped = False
            self.pending = []
            self.received = []
            for sig in self.SIGNALS:
                try:
                    prev = signal.getsignal(sig)
                    if prev == signal.SIG_IGN:
                        continue
                    signal.signal(sig, self._handler)
                    self.previous[sig] = prev
                except ValueError:  # not the main thread: no handler, no protection claimed
                    self.previous = {}
                    break
        self.depth += 1
        return self

    def __exit__(self, exc_type, exc, tb):
        self.depth -= 1
        if self.depth == 0:
            for sig, prev in self.previous.items():
                signal.signal(sig, prev)
            self.previous = {}
            if exc_type is None and self.pending and not self.tripped:
                self.tripped = True
                _raise_for(self.pending.pop(0))
        return False

    def deferred(self, deliver=True):
        """Defer signal delivery. With deliver=False the exit never raises: the caller decides what a
        pending signal means (used by finalize_run so the saved verdict and the exception agree)."""
        return _Deferred(self, deliver)

    def claim_pending(self):
        """Take the first undelivered signal (marking it delivered by the caller); None if none."""
        if self.pending and not self.tripped:
            self.tripped = True
            first = self.pending[0]
            self.pending = []  # the rest are only counted (they remain in `received`)
            return first
        return None


class _Deferred:
    def __init__(self, gate, deliver=True):
        self.gate = gate
        self.deliver = deliver

    def __enter__(self):
        self.gate.defer += 1
        return self

    def __exit__(self, exc_type, exc, tb):
        g = self.gate
        g.defer -= 1
        if self.deliver and g.defer == 0 and exc_type is None and g.pending and not g.tripped:
            g.tripped = True
            _raise_for(g.pending.pop(0))
        return False


def _make_exc(signum):
    return KeyboardInterrupt() if signum == signal.SIGINT else Interrupted(signum)


def _raise_for(signum):
    raise _make_exc(signum)


_GATE = _SignalGate()


class ProfileError(Exception):
    """The run cannot produce a trustworthy report."""


class InventoryError(ProfileError):
    pass


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def git(repo, *args, check=True):
    p = subprocess.run(("git", "-C", repo) + args, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if check and p.returncode != 0:
        raise ProfileError("git %s failed (%d): %s" % (" ".join(args), p.returncode, p.stderr.decode("utf-8", "replace").strip()))
    return p


def tracked_paths(repo):
    out = git(repo, "ls-files", "-z").stdout
    return [p for p in out.split(b"\0") if p]


def inventory(repo, paths=None):
    """Hash every tracked path. Fails if any path cannot be read or the count is inconsistent."""
    repo_b = os.fsencode(repo)
    if paths is None:
        paths = tracked_paths(repo)
    tracked = tracked_paths(repo)
    expected = len(tracked)
    if len(paths) != expected:
        raise InventoryError("inventory has %d paths but git ls-files -z lists %d" % (len(paths), expected))
    if len(set(paths)) != len(paths) or set(paths) != set(tracked):
        raise InventoryError("inventory paths are not exactly the tracked paths (duplicate or substituted entry)")
    entries = []
    regular = 0
    regular_bytes = 0
    buckets = [0] * len(SIZE_BUCKETS)
    categories = {}
    for rel in paths:
        full = os.path.join(repo_b, rel)
        try:
            st = os.lstat(full)
        except OSError as e:
            raise InventoryError("tracked path unreadable: %s: %s" % (json.dumps(os.fsdecode(rel)), e))
        if os.path.islink(full):
            kind, digest = "symlink", sha256_bytes(os.fsencode(os.readlink(full)))
        elif os.path.isfile(full):
            kind, digest = "file", sha256_file(full)
        else:
            kind, digest = "other", ""
        name = os.fsdecode(rel)
        top = name.split("/", 1)[0] if "/" in name else "(root)"
        cat = categories.setdefault(top, {"files": 0, "bytes": 0})
        cat["files"] += 1
        cat["bytes"] += st.st_size
        if kind == "file":
            regular += 1
            regular_bytes += st.st_size
            idx = max(i for i, b in enumerate(SIZE_BUCKETS) if st.st_size >= b)
            buckets[idx] += 1
        entries.append({"path": name, "kind": kind, "size": st.st_size, "mode": oct(st.st_mode & 0o7777), "sha256": digest})
    canonical = json.dumps(entries, sort_keys=True, ensure_ascii=True).encode("ascii")
    dist = {"ge_%d" % b: n for b, n in zip(SIZE_BUCKETS, buckets)}
    return {
        "total_paths": len(entries),
        "regular_files": regular,
        "regular_bytes": regular_bytes,
        "size_distribution_ge_bytes": dist,
        "categories": dict(sorted(categories.items())),
        "inventory_sha256": sha256_bytes(canonical),
        "entries": entries,
    }


def source_hashes(repo, files=SOURCE_FILES):
    out = {}
    for rel in files:
        p = os.path.join(repo, rel)
        out[rel] = sha256_file(p) if os.path.isfile(p) else "ABSENT"
    return out


def hash_records(hashes):
    """Serialize path->sha256 as records, not as JSON keys: a key such as scan-secrets.sh next to a
    hex value is what the repository's own generic-api-key rule flags (P2-T1-F3 first attempt)."""
    return [{"path": k, "sha256": v} for k, v in sorted(hashes.items())]


def refs_inventory(repo):
    refs = git(repo, "for-each-ref", "--format=%(refname) %(objectname)").stdout.decode("utf-8", "replace").splitlines()
    count = git(repo, "rev-list", "--all", "--count").stdout.decode().strip()
    return {
        "ref_count": len(refs),
        "refs_sha256": sha256_bytes("\n".join(sorted(refs)).encode()),
        "commits_reachable_from_all_refs": int(count),
        "refs": sorted(r.split(" ")[0] for r in refs),
    }


def redact(text, repo):
    text = text.replace(repo, "<REPO>")
    home = os.path.expanduser("~")
    if home and home != "/":
        text = text.replace(home, "<HOME>")
    return text


def write_text_atomic(path, text):
    tmp = path + ".part"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _killpg(pgid, sig):
    """Signal the owned group. Returns "sent", "absent" (no such group) or "denied" (EPERM)."""
    try:
        os.killpg(pgid, sig)
        return "sent"
    except ProcessLookupError:
        return "absent"
    except PermissionError:
        return "denied"


def _group_members(pgid):
    """[(pid, stat)] of the processes in the group according to `ps`, or None if ps is unusable."""
    try:
        p = subprocess.run(("ps", "-A", "-o", "pid=,pgid=,stat="), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    if p.returncode != 0:
        return None
    members = []
    for line in p.stdout.decode("utf-8", "replace").splitlines():
        parts = line.split()
        if not parts:
            continue
        if len(parts) < 3 or not parts[0].isdigit() or not parts[1].isdigit():
            return None
        if int(parts[1]) == pgid:
            members.append((int(parts[0]), parts[2]))
    return members


def group_state(pgid):
    """"absent" (confirmed), "alive" or "indeterminate".

    ESRCH is confirmed absence. macOS also answers EPERM for a group whose only members are zombies,
    so EPERM is absence only if `ps` lists no non-zombie member; if ps cannot say, it is indeterminate.
    """
    try:
        os.killpg(pgid, 0)
        return "alive"
    except ProcessLookupError:
        return "absent"
    except PermissionError:
        members = _group_members(pgid)
        if members is None:
            return "indeterminate"
        return "alive" if any(not stat.startswith("Z") for _, stat in members) else "absent"


def _collect(proc):
    """Stop the owned group (TERM, grace, KILL) and verify. Never raises for process errors.

    Returns {"outcome": "collected"|"survivors"|"indeterminate", "direct_child_reaped": bool,
    "signals": [...], "final_state": ...}. Only "collected" means the group is confirmed gone and the
    direct child reaped. Runs with signal delivery deferred, so repeated interrupts cannot abandon it.
    """
    pgid = proc.pid
    info = {"pgid": pgid, "signals": [], "direct_child_reaped": False, "outcome": None, "final_state": None}

    def send(name, sig):
        info["signals"].append("%s:%s" % (name, _killpg(pgid, sig)))

    with _GATE.deferred():
        send("TERM", signal.SIGTERM)
        try:
            proc.wait(timeout=TERM_GRACE_SECONDS)
            info["direct_child_reaped"] = True
        except subprocess.TimeoutExpired:
            send("KILL", signal.SIGKILL)
            try:
                proc.wait(timeout=REAP_SECONDS)
                info["direct_child_reaped"] = True
            except subprocess.TimeoutExpired:
                pass
        state = group_state(pgid)
        deadline = time.monotonic() + KILL_GRACE_SECONDS
        while state == "alive" and time.monotonic() < deadline:
            send("KILL", signal.SIGKILL)
            time.sleep(0.01)
            state = group_state(pgid)
        info["final_state"] = state
    if state == "absent" and info["direct_child_reaped"]:
        info["outcome"] = "collected"
    elif state == "indeterminate":
        info["outcome"] = "indeterminate"
    else:
        info["outcome"] = "survivors"
    return info


def collection_ok(info):
    return info is not None and info.get("outcome") == "collected"


def run_stage(argv, cwd, env, raw_path, timeout=STAGE_TIMEOUT_SECONDS):
    """Run one stage command. Returns a result dict; raises only for interrupts/internal errors.

    The child runs in its own session. Spawn through registration is protected from signals, so a
    signal can never be handled between the child existing and it being owned; any exception that
    leaves with a child alive carries `.collection` (the verified outcome). The raw (unredacted)
    output goes to raw_path; the caller redacts and retains it. A missing executable is a failed
    stage, not an exception.
    """
    result = {"argv": list(argv), "exit": None, "error": None, "seconds": None, "leaked_descendants": False, "timed_out": False, "group_after_exit": None, "collection": None}
    with _GATE:
        with open(raw_path, "wb") as out:
            t0 = time.monotonic()
            proc = None
            try:
                with _GATE.deferred():
                    try:
                        proc = subprocess.Popen(list(argv), cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
                    except OSError as e:
                        result["error"] = "cannot start: %s" % e
                        result["seconds"] = time.monotonic() - t0
                        return result
                try:
                    result["exit"] = proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    result["timed_out"] = True
                    result["error"] = "stage exceeded %d s and was stopped" % timeout
                    result["collection"] = _collect(proc)
                    result["exit"] = proc.returncode
                result["seconds"] = time.monotonic() - t0
                with _GATE.deferred():
                    state = group_state(proc.pid)
                    result["group_after_exit"] = state
                    if state != "absent":
                        result["leaked_descendants"] = state == "alive"
                        result["collection"] = _collect(proc)
            except BaseException as exc:
                if proc is not None:
                    try:
                        exc.collection = _collect(proc)
                    except Exception as e2:  # attach evidence even if collection itself broke
                        exc.collection = {"outcome": "indeterminate", "error": repr(e2)}
                raise
    return result


def environment_record(repo):
    def first_line(argv):
        try:
            p = subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30)
            return p.stdout.decode("utf-8", "replace").splitlines()[0] if p.stdout else ""
        except (OSError, subprocess.SubprocessError):
            return "UNAVAILABLE"

    gl = shutil.which("gitleaks")
    cpu = ""
    if sys.platform == "darwin":
        cpu = first_line(["sysctl", "-n", "machdep.cpu.brand_string"])
    elif os.path.exists("/proc/cpuinfo"):
        with open("/proc/cpuinfo") as f:
            for line in f:
                if line.startswith("model name"):
                    cpu = line.split(":", 1)[1].strip()
                    break
    return {
        "platform": platform.platform(),
        "machine": platform.machine(),
        "python": sys.version.split()[0],
        "cpu_count": os.cpu_count(),
        "cpu_model": cpu,
        "gitleaks_path": gl,
        "gitleaks_sha256": sha256_file(gl) if gl else None,
        "gitleaks_version": first_line(["gitleaks", "version"]) if gl else None,
        "git_version": first_line(["git", "--version"]),
        "make_version": first_line(["make", "--version"]),
        "source_head": git(repo, "rev-parse", "HEAD").stdout.decode().strip(),
        "cache_state": "not controlled: no cache purge and no cold-start claim; stage order is fixed, repeats are sequential on one machine",
    }


def _check_dirs(repo, output_dir):
    if not os.path.isabs(repo) or not os.path.isabs(output_dir):
        raise ProfileError("--repo and --output-dir must be absolute")
    if not os.path.isdir(repo):
        raise ProfileError("repo is not a directory: %s" % repo)
    top = git(repo, "rev-parse", "--show-toplevel").stdout.decode().strip()
    if os.path.realpath(top) != os.path.realpath(repo):
        raise ProfileError("repo is not the top of a Git work tree")
    out_real = os.path.realpath(output_dir)
    repo_real = os.path.realpath(repo)
    if out_real == repo_real or out_real.startswith(repo_real + os.sep):
        raise ProfileError("output directory must be outside the measured checkout")
    if os.path.exists(output_dir) and os.listdir(output_dir):
        raise ProfileError("output directory must be new or empty")
    if git(repo, "status", "--porcelain", "--untracked-files=all").stdout.strip():
        raise ProfileError("checkout is not clean; refusing to measure a dirty tree")


def _checkout_state(repo, base_src, base_inv_sha):
    """Re-check what a measurement depends on: source bytes, tracked inventory, git status."""
    src = source_hashes(repo)
    state = {"source_changed": sorted(k for k in base_src if base_src[k] != src[k])}
    try:
        state["inventory_matches"] = inventory(repo)["inventory_sha256"] == base_inv_sha
    except InventoryError as e:
        state["inventory_matches"] = False
        state["inventory_error"] = str(e)
    state["tree_clean"] = not git(repo, "status", "--porcelain", "--untracked-files=all").stdout.strip()
    state["ok"] = not state["source_changed"] and state["inventory_matches"] and state["tree_clean"]
    return state


def _remove_tree(path):
    """Remove a task-owned directory and VERIFY it is gone. Returns an error string or None."""
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        pass
    except OSError as e:
        return "cannot remove %s: %s" % (os.path.basename(path), e)
    if os.path.lexists(path):
        return "%s still exists after removal" % os.path.basename(path)
    return None


def finalize_run(results, save, cleanup, in_flight):
    """Final cleanup and result saves with signal delivery deferred AND decided here.

    A first signal that arrives during cleanup or a save turns the saved verdict into the failed
    terminal state (status interrupted, ok=false, failure recorded) and is re-raised by the caller
    from the returned exception, so the saved results, the CLI exit and the cleanup claims agree.
    Earlier failures, the first-signal rule and repeat counting are preserved. Before the final
    save a provisional non-success record is written, so a failed final save can never leave a
    success verdict on disk. Returns the exception to raise (or None); never raises itself.
    """
    late = None
    save_error = None
    with _GATE.deferred(deliver=False):
        cleanup(results)
        verdict = (results["status"], results["ok"])
        if results["ok"]:
            results["status"], results["ok"] = "finalizing", False
            try:
                save()
            except OSError:
                pass
            results["status"], results["ok"] = verdict
        for _ in range(5):  # bounded: a claim ends the loop, so five passes is already generous
            sig = _GATE.claim_pending()
            if sig is not None and not in_flight and late is None:
                late = _make_exc(sig)
                results["status"] = "interrupted-or-error: %s" % type(late).__name__
                results["ok"] = False
                results["failures"].append("%s (signal %d arrived during finalization; cleanup outcome is recorded in the failures above or absent because it succeeded)" % (results["status"], sig))
            try:
                save()
                save_error = None
            except OSError as e:
                results["ok"] = False
                save_error = e
            if not _GATE.pending or _GATE.tripped:
                break
        _GATE.tripped = True  # nothing further is delivered: the verdict on disk is final
    if late is not None:
        late.results = results
        return late
    if save_error is not None and not in_flight:
        return save_error
    return None


def run_profile(repo, output_dir, repeats, stages=STAGES, stage_timeout=STAGE_TIMEOUT_SECONDS):
    """Profile `stages` `repeats` times. Returns the results dict; results["ok"] is the verdict.

    The signal gate and the cleanup cover everything after the private directories exist, not just
    stage waits. An interrupted run raises with the partial results saved (ok=False) and
    `exc.collection` set when a child was being collected.
    """
    if repeats < 1:
        raise ProfileError("repeats must be at least 1")
    with _GATE:
        _check_dirs(repo, output_dir)
        results = {
            "schema": 2, "repo": "<REPO>", "repeats": repeats, "ok": False, "status": "initializing",
            "runs": [], "failures": [], "signals_received": [],
        }
        stages_dir = os.path.join(output_dir, "stage-output")
        results_path = os.path.join(output_dir, "results.json")
        private_tmp = None

        def save():
            if not os.path.isdir(output_dir):
                return  # nothing was allocated yet: there is nowhere to record anything
            results["signals_received"] = list(_GATE.received)
            write_text_atomic(results_path, json.dumps(results, indent=1, sort_keys=True) + "\n")

        aborted = False
        current = None
        try:
            # Allocation is deferred so a signal cannot land between a resource existing and
            # `private_tmp` owning it; a pending signal is raised at the end of this block, INSIDE
            # the try, where the finalization below cleans up and records the failed state.
            with _GATE.deferred():
                os.makedirs(output_dir, mode=0o700, exist_ok=True)
                os.chmod(output_dir, 0o700)
                os.mkdir(stages_dir, 0o700)
                private_tmp = tempfile.mkdtemp(prefix="profile-tmp-", dir=output_dir)
            env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "LC_ALL", "USER") if k in os.environ}
            env["TMPDIR"] = private_tmp
            base_inv = inventory(repo)
            base_src = source_hashes(repo)
            results.update({
                "status": "running",
                "environment": environment_record(repo),
                "refs": refs_inventory(repo),
                "inventory_summary": {k: v for k, v in base_inv.items() if k != "entries"},
                "source_hashes_before_run": hash_records(base_src),
            })
            write_text_atomic(os.path.join(output_dir, "inventory.json"), json.dumps({"entries": base_inv["entries"]}, indent=1, sort_keys=True) + "\n")
            save()
            for rep in range(1, repeats + 1):
                run = {"repeat": rep, "stages": []}
                results["runs"].append(run)
                for name, argv in stages:
                    if aborted:
                        break
                    current = {"name": name, "repeat": rep}
                    pre = _checkout_state(repo, base_src, base_inv["inventory_sha256"])
                    if not pre["ok"]:
                        msg = "stage %s repeat %d NOT RUN: checkout changed before it started" % (name, rep)
                        run["stages"].append({"name": name, "repeat": rep, "argv": [redact(a, repo) for a in argv], "exit": None, "seconds": None, "skipped": "precheck failed", "precheck": pre, "problems": [msg]})
                        results["failures"].append(msg)
                        aborted = True
                        save()
                        break
                    raw = os.path.join(stages_dir, "r%d-%s.raw" % (rep, name))
                    res = run_stage(argv, repo, env, raw, stage_timeout)
                    res["name"] = name
                    res["repeat"] = rep
                    res["precheck"] = pre
                    with open(raw, "rb") as f:
                        data = f.read()
                    os.unlink(raw)
                    text = redact(data.decode("utf-8", "replace"), repo)
                    out_name = "r%d-%s.log" % (rep, name)
                    write_text_atomic(os.path.join(stages_dir, out_name), text)
                    res["output_file"] = "stage-output/" + out_name
                    res["output_bytes"] = len(text.encode("utf-8"))
                    res["output_sha256"] = sha256_bytes(text.encode("utf-8"))
                    res["argv"] = [redact(a, repo) for a in res["argv"]]
                    # Integrity after the stage: nothing the measurement depends on may have moved.
                    post = _checkout_state(repo, base_src, base_inv["inventory_sha256"])
                    res["source_changed"] = post["source_changed"]
                    res["inventory_matches"] = post["inventory_matches"]
                    if "inventory_error" in post:
                        res["inventory_error"] = post["inventory_error"]
                    res["tree_clean"] = post["tree_clean"]
                    residue = sorted(os.listdir(private_tmp))
                    res["tmp_residue"] = residue
                    cleanup_errors = []
                    for item in residue:
                        p = os.path.join(private_tmp, item)
                        if os.path.isdir(p) and not os.path.islink(p):
                            err = _remove_tree(p)
                        else:
                            try:
                                os.unlink(p)
                                err = None
                            except FileNotFoundError:
                                err = None
                            except OSError as e:
                                err = "cannot remove %s: %s" % (item, e)
                        if err:
                            cleanup_errors.append(err)
                    problems = []
                    if res["exit"] != 0:
                        problems.append("stage %s repeat %d exited %s%s" % (name, rep, res["exit"], " (%s)" % res["error"] if res["error"] else ""))
                    if res["leaked_descendants"]:
                        problems.append("stage %s repeat %d left descendant processes (collection: %s)" % (name, rep, (res["collection"] or {}).get("outcome")))
                    if res["group_after_exit"] not in (None, "absent") and not collection_ok(res["collection"]):
                        problems.append("stage %s repeat %d: process group not confirmed collected (group %s, collection %s)" % (name, rep, res["group_after_exit"], (res["collection"] or {}).get("outcome")))
                    elif res["timed_out"] and not collection_ok(res["collection"]):
                        problems.append("stage %s repeat %d: timed-out group not confirmed collected (%s)" % (name, rep, (res["collection"] or {}).get("outcome")))
                    if residue:
                        problems.append("stage %s repeat %d left %d private temp entries (%s)" % (name, rep, len(residue), "removed" if not cleanup_errors else "REMOVAL FAILED: " + "; ".join(cleanup_errors)))
                    if not post["ok"]:
                        problems.append("stage %s repeat %d changed the measured checkout" % (name, rep))
                        aborted = True
                    res["problems"] = problems
                    results["failures"].extend(problems)
                    run["stages"].append(res)
                    current = None
                    save()
            results["source_hashes_after_run"] = hash_records(source_hashes(repo))
            results["status"] = "aborted-source-mutation" if aborted else "complete"
            results["ok"] = (not results["failures"]) and not aborted
        except BaseException as e:
            results["status"] = "interrupted-or-error: %s" % type(e).__name__
            results["ok"] = False
            results["failures"].append(results["status"])
            collection = getattr(e, "collection", None)
            if current is not None:
                results["interrupted_stage"] = dict(current, collection=collection)
            if collection is not None and not collection_ok(collection):
                results["failures"].append("OWNERSHIP NOT CONFIRMED: stage %s collection outcome %s" % ((current or {}).get("name"), collection.get("outcome")))
            e.results = results
            raise
        finally:
            in_flight = sys.exc_info()[0] is not None  # captured BEFORE any except block below

            def cleanup(res):
                if private_tmp is not None:
                    err = _remove_tree(private_tmp)
                    if err:
                        res["failures"].append("private temp cleanup failed: %s" % err)
                        res["ok"] = False

            final_exc = finalize_run(results, save, cleanup, in_flight)
            if final_exc is not None:
                raise final_exc
        return results


def _validate_inventory(doc, label):
    """Strict schema check of a saved inventory.json. Returns the entries or raises InventoryError."""
    if not isinstance(doc, dict) or set(doc) != {"entries"} or not isinstance(doc["entries"], list):
        raise InventoryError("%s: not an inventory document ({entries: [...]})" % label)
    seen = set()
    for i, e in enumerate(doc["entries"]):
        if not isinstance(e, dict) or set(e) != {"path", "kind", "size", "mode", "sha256"}:
            raise InventoryError("%s: entry %d has the wrong shape" % (label, i))
        if not isinstance(e["path"], str) or not e["path"]:
            raise InventoryError("%s: entry %d has no path" % (label, i))
        if e["path"] in seen:
            raise InventoryError("%s: duplicate path %s" % (label, json.dumps(e["path"])))
        seen.add(e["path"])
        if e["kind"] not in ("file", "symlink", "other"):
            raise InventoryError("%s: entry %d has unknown kind" % (label, i))
        if not isinstance(e["size"], int) or isinstance(e["size"], bool) or e["size"] < 0:
            raise InventoryError("%s: entry %d has an invalid size" % (label, i))
        if not isinstance(e["mode"], str) or not re.fullmatch(r"0o[0-7]+", e["mode"]):
            raise InventoryError("%s: entry %d has an invalid mode" % (label, i))
        want_digest = e["kind"] != "other"
        if not isinstance(e["sha256"], str) or bool(re.fullmatch(r"[0-9a-f]{64}", e["sha256"])) != want_digest or (not want_digest and e["sha256"] != ""):
            raise InventoryError("%s: entry %d has an invalid sha256 for kind %s" % (label, i, e["kind"]))
    return doc["entries"]


def inventory_digest(entries):
    return sha256_bytes(json.dumps(entries, sort_keys=True, ensure_ascii=True).encode("ascii"))


def _load_inventory(path, repo=None):
    label = os.path.basename(os.path.dirname(os.path.abspath(path))) + "/" + os.path.basename(path)
    with open(path) as f:
        entries = _validate_inventory(json.load(f), label)
    digest = inventory_digest(entries)
    sibling = os.path.join(os.path.dirname(os.path.abspath(path)), "results.json")
    if os.path.isfile(sibling):
        with open(sibling) as f:
            summary = json.load(f).get("inventory_summary") or {}
        if "total_paths" in summary and summary["total_paths"] != len(entries):
            raise InventoryError("%s: %d entries but the run recorded total_paths=%s" % (label, len(entries), summary["total_paths"]))
        if "inventory_sha256" in summary and summary["inventory_sha256"] != digest:
            raise InventoryError("%s: entries do not hash to the run's recorded inventory_sha256" % label)
    if repo is not None:
        tracked = {os.fsdecode(p) for p in tracked_paths(repo)}
        paths = {e["path"] for e in entries}
        if paths != tracked:
            raise InventoryError("%s: paths are not exactly the tracked paths of %s (%d missing, %d extra)" % (label, "<checkout>", len(tracked - paths), len(paths - tracked)))
    return entries, digest


def compare_inventories(a_path, b_path, repo_a=None, repo_b=None):
    """Compare two inventory.json files after validating each. Parity requires identical entries.

    Validation: schema, unique paths, entry count and digest against the run's own results.json when
    it sits beside the file, and (when repo_a/repo_b are given) exact tracked-path membership.
    """
    a, da = _load_inventory(a_path, repo_a)
    b, db = _load_inventory(b_path, repo_b)
    ia = {e["path"]: e for e in a}
    ib = {e["path"]: e for e in b}
    only_a = sorted(set(ia) - set(ib))
    only_b = sorted(set(ib) - set(ia))
    differ = sorted(p for p in set(ia) & set(ib) if ia[p] != ib[p])
    identical = not (only_a or only_b or differ) and len(a) == len(b)
    return {"identical": identical, "only_in_first": only_a, "only_in_second": only_b, "content_or_mode_differs": differ,
            "first_count": len(a), "second_count": len(b), "first_inventory_sha256": da, "second_inventory_sha256": db,
            "membership_checked_against_checkouts": repo_a is not None and repo_b is not None}


def _interrupt_message(what, e):
    c = getattr(e, "collection", None)
    if c is None:
        detail = "no child was being collected"
    elif collection_ok(c):
        detail = "owned process group confirmed collected"
    else:
        detail = "OWNED PROCESS GROUP NOT CONFIRMED COLLECTED (%s); check pgid %s by hand" % (c.get("outcome"), c.get("pgid"))
    return "%s: interrupted by %s; %s\n" % (what, type(e).__name__ if not isinstance(e, Interrupted) else "signal %d" % e.signum, detail)


def interrupt_exit_code(e):
    c = getattr(e, "collection", None)
    if c is not None and not collection_ok(c):
        return 3
    return 130 if isinstance(e, KeyboardInterrupt) else 128 + getattr(e, "signum", 15)


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--repo")
    ap.add_argument("--output-dir")
    ap.add_argument("--repeats", type=int, default=3)
    ap.add_argument("--compare", nargs=2, metavar=("A", "B"))
    ap.add_argument("--repo-a", help="with --compare: checkout whose tracked paths inventory A must match exactly")
    ap.add_argument("--repo-b", help="with --compare: checkout whose tracked paths inventory B must match exactly")
    ap.add_argument("--output")
    args = ap.parse_args(argv)
    if args.compare:
        try:
            cmp = compare_inventories(args.compare[0], args.compare[1], args.repo_a, args.repo_b)
        except (InventoryError, ProfileError, OSError, ValueError) as e:
            sys.stderr.write("compare: FAILED: %s\n" % e)
            return 1
        text = json.dumps(cmp, indent=1, sort_keys=True) + "\n"
        if args.output:
            write_text_atomic(args.output, text)
        sys.stdout.write(text)
        return 0 if cmp["identical"] else 1
    if not (args.repo and args.output_dir):
        ap.error("--repo and --output-dir are required")
    try:
        results = run_profile(args.repo, args.output_dir, args.repeats)
    except (KeyboardInterrupt, Interrupted) as e:
        sys.stderr.write(_interrupt_message("profile", e))
        return interrupt_exit_code(e)
    except (ProfileError, OSError) as e:
        sys.stderr.write("profile: FAILED: %s\n" % e)
        return 1
    for run in results["runs"]:
        for s in run["stages"]:
            if s.get("skipped"):
                sys.stdout.write("repeat=%d stage=%s SKIPPED (%s)\n" % (s["repeat"], s["name"], s["skipped"]))
            else:
                sys.stdout.write("repeat=%d stage=%s exit=%s seconds=%.3f\n" % (s["repeat"], s["name"], s["exit"], s["seconds"]))
    for f in results["failures"]:
        sys.stdout.write("FAILURE: %s\n" % f)
    sys.stdout.write("profile: %s\n" % ("ok" if results["ok"] else "FAILED (%s)" % results["status"]))
    return 0 if results["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
