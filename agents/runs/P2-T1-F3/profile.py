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
  * the checkout must be a clean Git work tree; scanner/workflow/config bytes and the NUL-safe
    tracked-file inventory are hashed before and after every stage, and any change fails the run;
  * a failed stage keeps its exit status, duration and output and makes the whole run fail, but later
    stages are still measured;
  * every child runs in its own session; it and any descendant left behind are collected on normal,
    error and interrupt paths (by the owned process group, never by process name);
  * a stage that leaves anything in its private TMPDIR fails the run;
  * an inventory that is incomplete (a listed path missing) or whose count disagrees with
    `git ls-files -z` cannot produce a successful report;
  * the report is written atomically; a write failure is a failed run.
Only the standard library is used. Output contains no file contents; paths are JSON-escaped.
"""

import argparse
import hashlib
import json
import os
import platform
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
    expected = len(tracked_paths(repo))
    if len(paths) != expected:
        raise InventoryError("inventory has %d paths but git ls-files -z lists %d" % (len(paths), expected))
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
    try:
        os.killpg(pgid, sig)
        return True
    except (ProcessLookupError, PermissionError):
        # macOS reports EPERM for a group whose only members are zombies awaiting reaping by init.
        return False


def _group_alive(pgid):
    try:
        os.killpg(pgid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def _collect(proc):
    """Stop the owned group: TERM, wait, KILL, reap the direct child."""
    pgid = proc.pid
    _killpg(pgid, signal.SIGTERM)
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        _killpg(pgid, signal.SIGKILL)
        proc.wait()
    deadline = time.monotonic() + 5
    while _group_alive(pgid) and time.monotonic() < deadline:
        _killpg(pgid, signal.SIGKILL)
        time.sleep(0.01)


def run_stage(argv, cwd, env, raw_path, timeout=STAGE_TIMEOUT_SECONDS):
    """Run one stage command. Returns a result dict; raises only for interrupts/internal errors.

    The child runs in its own session. The raw (unredacted) output goes to raw_path; the caller
    redacts and retains it. A missing executable is a failed stage, not an exception.
    """
    result = {"argv": list(argv), "exit": None, "error": None, "seconds": None, "leaked_descendants": False, "timed_out": False}
    with open(raw_path, "wb") as out:
        t0 = time.monotonic()
        try:
            proc = subprocess.Popen(list(argv), cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        except OSError as e:
            result["error"] = "cannot start: %s" % e
            result["seconds"] = time.monotonic() - t0
            return result
        try:
            try:
                result["exit"] = proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                result["timed_out"] = True
                result["error"] = "stage exceeded %d s and was stopped" % timeout
                _collect(proc)
                result["exit"] = proc.returncode
            result["seconds"] = time.monotonic() - t0
            if _group_alive(proc.pid):
                result["leaked_descendants"] = True
                _collect(proc)
        except BaseException:
            _collect(proc)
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


def run_profile(repo, output_dir, repeats, stages=STAGES, stage_timeout=STAGE_TIMEOUT_SECONDS):
    """Profile `stages` `repeats` times. Returns the results dict; results["ok"] is the verdict."""
    if repeats < 1:
        raise ProfileError("repeats must be at least 1")
    _check_dirs(repo, output_dir)
    os.makedirs(output_dir, mode=0o700, exist_ok=True)
    os.chmod(output_dir, 0o700)
    stages_dir = os.path.join(output_dir, "stage-output")
    os.mkdir(stages_dir, 0o700)
    private_tmp = tempfile.mkdtemp(prefix="profile-tmp-", dir=output_dir)
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "LC_ALL", "USER") if k in os.environ}
    env["TMPDIR"] = private_tmp

    base_inv = inventory(repo)
    base_src = source_hashes(repo)
    results = {
        "schema": 1,
        "repo": "<REPO>",
        "repeats": repeats,
        "ok": False,
        "status": "running",
        "environment": environment_record(repo),
        "refs": refs_inventory(repo),
        "inventory_summary": {k: v for k, v in base_inv.items() if k != "entries"},
        "source_hashes_before_run": hash_records(base_src),
        "runs": [],
        "failures": [],
    }
    inv_path = os.path.join(output_dir, "inventory.json")
    write_text_atomic(inv_path, json.dumps({"entries": base_inv["entries"]}, indent=1, sort_keys=True) + "\n")
    results_path = os.path.join(output_dir, "results.json")

    def save():
        write_text_atomic(results_path, json.dumps(results, indent=1, sort_keys=True) + "\n")

    aborted = False
    try:
        save()
        for rep in range(1, repeats + 1):
            run = {"repeat": rep, "stages": []}
            results["runs"].append(run)
            for name, argv in stages:
                if aborted:
                    break
                raw = os.path.join(stages_dir, "r%d-%s.raw" % (rep, name))
                res = run_stage(argv, repo, env, raw, stage_timeout)
                res["name"] = name
                res["repeat"] = rep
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
                after_src = source_hashes(repo)
                res["source_changed"] = sorted(k for k in base_src if base_src[k] != after_src[k])
                try:
                    after_inv = inventory(repo)
                    res["inventory_matches"] = after_inv["inventory_sha256"] == base_inv["inventory_sha256"]
                except InventoryError as e:
                    res["inventory_matches"] = False
                    res["inventory_error"] = str(e)
                res["tree_clean"] = not git(repo, "status", "--porcelain", "--untracked-files=all").stdout.strip()
                residue = sorted(os.listdir(private_tmp))
                res["tmp_residue"] = residue
                for item in residue:
                    p = os.path.join(private_tmp, item)
                    shutil.rmtree(p) if os.path.isdir(p) and not os.path.islink(p) else os.unlink(p)
                problems = []
                if res["exit"] != 0:
                    problems.append("stage %s repeat %d exited %s%s" % (name, rep, res["exit"], " (%s)" % res["error"] if res["error"] else ""))
                if res["leaked_descendants"]:
                    problems.append("stage %s repeat %d left descendant processes (collected)" % (name, rep))
                if residue:
                    problems.append("stage %s repeat %d left %d private temp entries (removed)" % (name, rep, len(residue)))
                if res["source_changed"] or not res["inventory_matches"] or not res["tree_clean"]:
                    problems.append("stage %s repeat %d changed the measured checkout" % (name, rep))
                    aborted = True
                res["problems"] = problems
                results["failures"].extend(problems)
                run["stages"].append(res)
                save()
        results["source_hashes_after_run"] = hash_records(source_hashes(repo))
        results["status"] = "aborted-source-mutation" if aborted else "complete"
        results["ok"] = (not results["failures"]) and not aborted
    except BaseException as e:
        results["status"] = "interrupted-or-error: %s" % type(e).__name__
        results["ok"] = False
        results["failures"].append(results["status"])
        try:
            save()
        except OSError:
            pass
        raise
    finally:
        try:
            shutil.rmtree(private_tmp)
        except OSError as e:
            results["failures"].append("private temp cleanup failed: %s" % e)
            results["ok"] = False
    save()
    return results


def compare_inventories(a_path, b_path):
    """Compare two inventory.json files; returns a dict. Parity requires identical entries."""
    with open(a_path) as f:
        a = json.load(f)["entries"]
    with open(b_path) as f:
        b = json.load(f)["entries"]
    ia = {e["path"]: e for e in a}
    ib = {e["path"]: e for e in b}
    only_a = sorted(set(ia) - set(ib))
    only_b = sorted(set(ib) - set(ia))
    differ = sorted(p for p in set(ia) & set(ib) if ia[p] != ib[p])
    return {"identical": not (only_a or only_b or differ), "only_in_first": only_a, "only_in_second": only_b, "content_or_mode_differs": differ, "first_count": len(a), "second_count": len(b)}


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--repo")
    ap.add_argument("--output-dir")
    ap.add_argument("--repeats", type=int, default=3)
    ap.add_argument("--compare", nargs=2, metavar=("A", "B"))
    ap.add_argument("--output")
    args = ap.parse_args(argv)
    if args.compare:
        cmp = compare_inventories(*args.compare)
        text = json.dumps(cmp, indent=1, sort_keys=True) + "\n"
        if args.output:
            write_text_atomic(args.output, text)
        sys.stdout.write(text)
        return 0 if cmp["identical"] else 1
    if not (args.repo and args.output_dir):
        ap.error("--repo and --output-dir are required")
    try:
        results = run_profile(args.repo, args.output_dir, args.repeats)
    except KeyboardInterrupt:
        sys.stderr.write("profile: interrupted; owned children collected\n")
        return 130
    except (ProfileError, OSError) as e:
        sys.stderr.write("profile: FAILED: %s\n" % e)
        return 1
    for run in results["runs"]:
        for s in run["stages"]:
            sys.stdout.write("repeat=%d stage=%s exit=%s seconds=%.3f\n" % (s["repeat"], s["name"], s["exit"], s["seconds"]))
    for f in results["failures"]:
        sys.stdout.write("FAILURE: %s\n" % f)
    sys.stdout.write("profile: %s\n" % ("ok" if results["ok"] else "FAILED (%s)" % results["status"]))
    return 0 if results["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
