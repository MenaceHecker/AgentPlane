#!/usr/bin/env python3
"""Bounded file-count scaling probe for the unchanged tracked-tree secret scan (P2-T1-F3).

For each of 100, 500 and 1000 files, three sequential times: build a disposable Git repository in a
private work directory, copy the production scanner entry points unchanged (Makefile,
scripts/scan-secrets.sh, scripts/scan_secrets.py), add N harmless files that all have identical
content, and time the real `make secrets`. Only the file count varies. The fixed scanner inputs are
recorded separately. No credential-shaped bytes are used. Diagnostic artifact; not wired into CI.

    python3 -B -I scaling.py --repo <absolute checkout> --output-dir <private dir outside it>
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import importlib.util

HERE = os.path.dirname(os.path.abspath(__file__))
_spec = importlib.util.spec_from_file_location("agentplane_profile_for_scaling", os.path.join(HERE, "profile.py"))
P = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(P)

SIZES = (100, 500, 1000)
REPEATS = 3
SCANNER_FILES = ("Makefile", "scripts/scan-secrets.sh", "scripts/scan_secrets.py")
TEMPLATE = b"# harmless scaling placeholder\nThis file only exists to add one tracked path.\nline 3\nline 4\nline 5\n"
STAGE_TIMEOUT_SECONDS = 3600


class ScalingError(Exception):
    pass


def write_corpus(directory, count):
    """Write `count` identical harmless files into a new/empty directory; return the manifest."""
    if os.path.exists(directory) and os.listdir(directory):
        raise ScalingError("corpus directory must be new or empty: %s" % directory)
    os.makedirs(directory, exist_ok=True)
    digest = P.sha256_bytes(TEMPLATE)
    entries = []
    for i in range(count):
        rel = "d%03d/f%05d.txt" % (i // 100, i)
        full = os.path.join(directory, rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "wb") as f:
            f.write(TEMPLATE)
        entries.append({"path": rel, "sha256": digest, "size": len(TEMPLATE)})
    return {"files": count, "template_sha256": digest, "template_bytes": len(TEMPLATE), "entries": entries}


def copy_scanner(src, dst):
    """Copy the scanner entry points byte-for-byte; return their hashes."""
    hashes = {}
    for rel in SCANNER_FILES:
        s = os.path.join(src, rel)
        d = os.path.join(dst, rel)
        os.makedirs(os.path.dirname(d), exist_ok=True)
        shutil.copy2(s, d)
        hashes[rel] = P.sha256_file(d)
    verify_scanner(src, dst)
    return hashes


def verify_scanner(src, dst):
    for rel in SCANNER_FILES:
        if P.sha256_file(os.path.join(src, rel)) != P.sha256_file(os.path.join(dst, rel)):
            raise ScalingError("scanner copy differs from production bytes: %s" % rel)


def _git(cwd, *args):
    p = subprocess.run(("git", "-c", "user.email=t@example.invalid", "-c", "user.name=t", "-c", "commit.gpgsign=false") + args, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if p.returncode != 0:
        raise ScalingError("git %s failed: %s" % (" ".join(args), p.stdout.decode("utf-8", "replace")))
    return p.stdout


def _safe_remove(path, workdir):
    """Remove a task-owned case directory inside workdir and verify it is gone; error text or None."""
    if not os.path.realpath(path).startswith(os.path.realpath(workdir) + os.sep):
        return "refusing to remove %s: not inside the private work directory" % os.path.basename(path)
    return P._remove_tree(path)


def stage_problems(res, label="make secrets"):
    """Every ownership/timeout/error outcome of the stage that must make a measurement fail."""
    problems = []
    if res["exit"] != 0:
        problems.append("%s exited %s" % (label, res["exit"]))
    if res.get("error"):
        problems.append("%s error: %s" % (label, res["error"]))
    if res.get("timed_out"):
        problems.append("%s timed out" % label)
    if res.get("leaked_descendants"):
        problems.append("%s left descendant processes (collection: %s)" % (label, (res.get("collection") or {}).get("outcome")))
    if res.get("group_after_exit") not in (None, "absent") and not P.collection_ok(res.get("collection")):
        problems.append("%s process group not confirmed collected (group %s, collection %s)" % (label, res.get("group_after_exit"), (res.get("collection") or {}).get("outcome")))
    elif res.get("timed_out") and not P.collection_ok(res.get("collection")):
        problems.append("%s timed-out group not confirmed collected" % label)
    return problems


def _measure(repo, case, size, run_index, timeout):
    tmp = os.path.join(case, "tmp")
    os.mkdir(tmp)
    tree = os.path.join(case, "repo")
    os.mkdir(tree)
    _git(tree, "init", "-q")
    scanner = copy_scanner(repo, tree)
    manifest = write_corpus(os.path.join(tree, "corpus"), size)
    _git(tree, "add", "-A")
    _git(tree, "commit", "-q", "-m", "scaling corpus %d" % size)
    tracked = len([p for p in _git(tree, "ls-files", "-z").split(b"\0") if p])
    added = len([p for p in _git(tree, "ls-files", "-z", "--", "corpus").split(b"\0") if p])
    if added != size:
        raise ScalingError("expected %d added files, found %d" % (size, added))
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "LC_ALL", "USER") if k in os.environ}
    env["TMPDIR"] = tmp
    raw = os.path.join(case, "out.raw")
    res = P.run_stage(("make", "secrets"), tree, env, raw, timeout)
    with open(raw, "rb") as f:
        text = P.redact(f.read().decode("utf-8", "replace"), tree)
    m = re.search(r"scanned=(\d+).*scan_seconds=([0-9.]+)", text)
    reported = {"scanned": int(m.group(1)), "scan_seconds": float(m.group(2))} if m else None
    problems = stage_problems(res)
    if reported is None or reported["scanned"] != tracked:
        problems.append("scanner scanned %s of %d tracked files" % (reported and reported["scanned"], tracked))
    residue = os.listdir(tmp)
    if residue:
        problems.append("private temp residue: %s" % sorted(residue))
    verify_scanner(repo, tree)
    return {
        "size": size, "run": run_index, "exit": res["exit"], "wall_seconds": res["seconds"],
        "scanner_reported": reported, "tracked_files": tracked, "added_files": added,
        "stage_outcome": {k: res.get(k) for k in ("error", "timed_out", "leaked_descendants", "group_after_exit", "collection")},
        "fixed_scanner_files": len(SCANNER_FILES), "fixed_scanner_sha256": P.hash_records(scanner),
        "corpus_template_sha256": manifest["template_sha256"], "corpus_template_bytes": manifest["template_bytes"],
        "output": text, "problems": problems,
    }


def measure_once(repo, workdir, size, run_index, timeout=STAGE_TIMEOUT_SECONDS):
    """One measurement. Ownership, timeout, error and cleanup outcomes all land in `problems`.

    Removal of the case directory is verified, never suppressed. If the measurement is interrupted
    the exception propagates with `.cleanup_error` (None when removal was verified).
    """
    case = None
    try:
        # Allocation is deferred so a signal cannot land between the directory existing and `case`
        # owning it; a pending signal is raised at the end of this block, inside the try.
        with P._GATE.deferred():
            case = tempfile.mkdtemp(prefix="scale-%d-%d-" % (size, run_index), dir=workdir)
        measurement = _measure(repo, case, size, run_index, timeout)
    except BaseException as exc:
        if case is not None:
            with P._GATE.deferred():
                exc.cleanup_error = _safe_remove(case, workdir)
        raise
    with P._GATE.deferred():
        err = _safe_remove(case, workdir)
    measurement["cleanup"] = {"case_directory_removed": err is None, "error": err}
    if err:
        measurement["problems"].append("case directory cleanup failed: %s" % err)
    return measurement


def run_scaling(repo, output_dir, sizes=SIZES, repeats=REPEATS):
    if not (os.path.isabs(repo) and os.path.isabs(output_dir)):
        raise ScalingError("paths must be absolute")
    if os.path.exists(output_dir) and os.listdir(output_dir):
        raise ScalingError("output directory must be new or empty")
    with P._GATE:
        results_path = os.path.join(output_dir, "results.json")
        workdir = None
        results = {"schema": 3, "sizes": list(sizes), "repeats": repeats, "status": "initializing", "measurements": [], "failures": [], "ok": False}

        def save():
            if not os.path.isdir(output_dir):
                return  # nothing was allocated yet
            results["signals_received"] = list(P._GATE.received)
            P.write_text_atomic(results_path, json.dumps(results, indent=1, sort_keys=True) + "\n")

        try:
            # Allocation is deferred and inside the try: a signal cannot land between a directory
            # existing and `workdir` owning it, and failed initialization is recorded below.
            with P._GATE.deferred():
                os.makedirs(output_dir, mode=0o700, exist_ok=True)
                workdir = tempfile.mkdtemp(prefix="scaling-work-", dir=output_dir)
            results["status"] = "running"
            results["environment"] = P.environment_record(repo)
            for size in sizes:
                for i in range(1, repeats + 1):
                    m = measure_once(repo, workdir, size, i)
                    out_name = "scale-%d-run%d.log" % (size, i)
                    P.write_text_atomic(os.path.join(output_dir, out_name), m.pop("output"))
                    m["output_file"] = out_name
                    results["measurements"].append(m)
                    results["failures"].extend("size %d run %d: %s" % (size, i, p) for p in m["problems"])
                    save()
            results["status"] = "complete"
            results["ok"] = not results["failures"] and len(results["measurements"]) == len(sizes) * repeats
        except BaseException as e:
            results["status"] = "interrupted-or-error: %s" % type(e).__name__
            results["ok"] = False
            results["failures"].append(results["status"])
            collection = getattr(e, "collection", None)
            if collection is not None:
                results["interrupted_collection"] = collection
                if not P.collection_ok(collection):
                    results["failures"].append("OWNERSHIP NOT CONFIRMED: collection outcome %s" % collection.get("outcome"))
            if getattr(e, "cleanup_error", None):
                results["failures"].append("case directory cleanup failed: %s" % e.cleanup_error)
            e.results = results
            raise
        finally:
            in_flight = sys.exc_info()[0] is not None  # captured BEFORE any except block below

            def cleanup(res):
                if workdir is None:
                    return
                left = sorted(os.listdir(workdir)) if os.path.isdir(workdir) else []
                if left:
                    res["failures"].append("work directory not empty after run: %s" % left)
                    res["ok"] = False
                err = P._remove_tree(workdir)
                if err:
                    res["failures"].append("work directory cleanup failed: %s" % err)
                    res["ok"] = False

            final_exc = P.finalize_run(results, save, cleanup, in_flight)
            if final_exc is not None:
                raise final_exc
        return results


def main(argv):
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", required=True)
    ap.add_argument("--output-dir", required=True)
    args = ap.parse_args(argv)
    try:
        r = run_scaling(args.repo, args.output_dir)
    except (KeyboardInterrupt, P.Interrupted) as e:
        sys.stderr.write(P._interrupt_message("scaling", e))
        return P.interrupt_exit_code(e)
    except (ScalingError, P.ProfileError, OSError) as e:
        sys.stderr.write("scaling: FAILED: %s\n" % e)
        return 1
    for m in r["measurements"]:
        sys.stdout.write("size=%d run=%d exit=%s wall=%.3f scanner_seconds=%s tracked=%d\n" % (m["size"], m["run"], m["exit"], m["wall_seconds"], m["scanner_reported"] and m["scanner_reported"]["scan_seconds"], m["tracked_files"]))
    for f in r["failures"]:
        sys.stdout.write("FAILURE: %s\n" % f)
    return 0 if r["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
