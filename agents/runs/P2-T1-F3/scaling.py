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


def measure_once(repo, workdir, size, run_index, timeout=STAGE_TIMEOUT_SECONDS):
    case = tempfile.mkdtemp(prefix="scale-%d-%d-" % (size, run_index), dir=workdir)
    tmp = os.path.join(case, "tmp")
    os.mkdir(tmp)
    tree = os.path.join(case, "repo")
    os.mkdir(tree)
    try:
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
        problems = []
        if res["exit"] != 0:
            problems.append("make secrets exited %s" % res["exit"])
        if reported is None or reported["scanned"] != tracked:
            problems.append("scanner scanned %s of %d tracked files" % (reported and reported["scanned"], tracked))
        if os.listdir(tmp):
            problems.append("private temp residue: %s" % sorted(os.listdir(tmp)))
        verify_scanner(repo, tree)
        return {
            "size": size, "run": run_index, "exit": res["exit"], "wall_seconds": res["seconds"],
            "scanner_reported": reported, "tracked_files": tracked, "added_files": added,
            "fixed_scanner_files": len(SCANNER_FILES), "fixed_scanner_sha256": P.hash_records(scanner),
            "corpus_template_sha256": manifest["template_sha256"], "corpus_template_bytes": manifest["template_bytes"],
            "output": text, "problems": problems,
        }
    finally:
        # Only this task-owned case directory, created above with mkdtemp inside the private workdir.
        if os.path.realpath(case).startswith(os.path.realpath(workdir) + os.sep):
            shutil.rmtree(case, ignore_errors=True)


def run_scaling(repo, output_dir, sizes=SIZES, repeats=REPEATS):
    if not (os.path.isabs(repo) and os.path.isabs(output_dir)):
        raise ScalingError("paths must be absolute")
    if os.path.exists(output_dir) and os.listdir(output_dir):
        raise ScalingError("output directory must be new or empty")
    os.makedirs(output_dir, mode=0o700, exist_ok=True)
    workdir = tempfile.mkdtemp(prefix="scaling-work-", dir=output_dir)
    results = {"schema": 1, "sizes": list(sizes), "repeats": repeats, "environment": P.environment_record(repo), "measurements": [], "failures": [], "ok": False}
    try:
        for size in sizes:
            for i in range(1, repeats + 1):
                m = measure_once(repo, workdir, size, i)
                out_name = "scale-%d-run%d.log" % (size, i)
                P.write_text_atomic(os.path.join(output_dir, out_name), m.pop("output"))
                m["output_file"] = out_name
                results["measurements"].append(m)
                results["failures"].extend("size %d run %d: %s" % (size, i, p) for p in m["problems"])
                P.write_text_atomic(os.path.join(output_dir, "results.json"), json.dumps(results, indent=1, sort_keys=True) + "\n")
        results["ok"] = not results["failures"] and len(results["measurements"]) == len(sizes) * repeats
    finally:
        left = os.listdir(workdir)
        if left:
            results["failures"].append("work directory not empty after run: %s" % sorted(left))
            results["ok"] = False
        shutil.rmtree(workdir, ignore_errors=True)
        P.write_text_atomic(os.path.join(output_dir, "results.json"), json.dumps(results, indent=1, sort_keys=True) + "\n")
    return results


def main(argv):
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", required=True)
    ap.add_argument("--output-dir", required=True)
    args = ap.parse_args(argv)
    try:
        r = run_scaling(args.repo, args.output_dir)
    except KeyboardInterrupt:
        sys.stderr.write("scaling: interrupted\n")
        return 130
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
