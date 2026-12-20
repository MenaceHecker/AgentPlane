#!/usr/bin/env python3
"""Baseline-versus-candidate runner for the secret scan (P2-T1-F4). Retained evidence tool, not product code.

It runs each implementation's ORIGINAL entry point (`bash <impl>/scripts/scan-secrets.sh`) from outside the
frozen corpus checkout, with cwd = that checkout, the same pinned gitleaks and the same environment, and records
the command, the real exit status, wall time, the full output, and the corpus manifest before and after.
No synthetic secret is ever written to a retained file: canary corpora live only in disposable repositories under
the work directory, and every retained output is checked for the generated credential before it is kept.

  compare_runner.py prepare  --work W --repo R --baseline-ref REF --candidate-ref REF
  compare_runner.py measure  --work W --samples 3          (interleaved baseline/candidate on the frozen corpus)
  compare_runner.py probe    --work W --samples 3 --sizes 100,500,1000
  compare_runner.py canary   --work W                       (finding equivalence on a canary corpus)
Results go to W/results/*.json and W/results/logs/*.log. Standard library only.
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
import time

PAT = "ghp" + "_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"   # synthetic canary, assembled at run time
TIMEOUT = 3300


def sh(argv, cwd=None, env=None, check=True):
    p = subprocess.run(argv, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if check and p.returncode != 0:
        raise SystemExit("command failed %r: %s" % (argv, p.stderr.decode(errors="replace")))
    return p.stdout.decode(errors="replace").strip()


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def tracked_manifest(repo):
    raw = subprocess.run(["git", "ls-files", "-z", "--cached", "--deduplicate"], cwd=repo, stdout=subprocess.PIPE, check=True).stdout
    records = []
    for p in sorted(x for x in raw.split(b"\0") if x):
        full = os.path.join(repo.encode(), p)
        if os.path.islink(full) or not os.path.isfile(full):
            records.append({"path": os.fsdecode(p), "sha256": None})
        else:
            records.append({"path": os.fsdecode(p), "sha256": sha256_file(full)})
    return records


def digest(records):
    return hashlib.sha256(json.dumps(records, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def load_state():
    tot = subprocess.run(["ps", "-A", "-o", "pcpu="], stdout=subprocess.PIPE).stdout.decode().split()
    return {"loadavg": list(os.getloadavg()), "cpus": os.cpu_count(), "total_cpu_percent_all_processes": round(sum(float(x) for x in tot), 1),
            "time": time.strftime("%Y-%m-%dT%H:%M:%S%z")}


def host_record():
    gl = shutil.which("gitleaks")
    return {"platform": platform.platform(), "machine": platform.machine(), "python": sys.version.split()[0], "cpus": os.cpu_count(),
            "gitleaks_path": gl, "gitleaks_sha256": sha256_file(gl) if gl else None,
            "gitleaks_version": sh([gl, "version"]) if gl else None, "git": sh(["git", "--version"]),
            "bash": sh(["bash", "--version"]).splitlines()[0]}


def parse_detail(text):
    lines = [l for l in text.splitlines() if l.startswith("secrets: detail ")]
    if not lines:
        return {}
    return {k: v for k, v in (f.split("=", 1) for f in lines[-1].split()[2:] if "=" in f)}


def run_entry(impl, corpus, log_path, label):
    """Run the implementation's own wrapper; returns the measurement record."""
    wrapper = os.path.join(impl, "scripts", "scan-secrets.sh")
    argv = ["bash", wrapper]
    before_state = load_state()
    t0 = time.monotonic()
    proc = subprocess.Popen(argv, cwd=corpus, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)
    hung = False
    try:
        out, _ = proc.communicate(timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        hung = True
        os.killpg(proc.pid, signal.SIGKILL)       # our own session group only
        out, _ = proc.communicate()
    wall = time.monotonic() - t0
    text = out.decode(errors="replace")
    if PAT in text:
        raise SystemExit("generated credential present in output of %s; refusing to retain it" % label)
    with open(log_path, "w") as f:
        f.write(text)
    detail = parse_detail(text)
    return {"label": label, "command": "cd <corpus> && bash <%s>/scripts/scan-secrets.sh" % os.path.basename(impl), "exit": proc.returncode,
            "hung": hung, "wall_seconds": round(wall, 3), "detail": detail, "output_sha256": hashlib.sha256(out).hexdigest(),
            "output_bytes": len(out), "load_before": before_state, "load_after": load_state()}


def counts(record, corpus_files):
    d = record["detail"]
    listed = int(d.get("listed", 0)); scanned = int(d.get("scanned", 0))
    if "groups" in d:
        return {"inputs": int(d["inputs"]), "batched": int(d["batched"]), "per_file_fallback": int(d["perfile"]), "groups": int(d["groups"]),
                "detector_invocations": int(d["invocations"]), "scanned": scanned, "listed": listed}
    runs = scanned + int(d.get("errors", 0))      # the baseline starts one detector per input it could classify
    return {"inputs": runs, "batched": 0, "per_file_fallback": runs, "groups": 0, "detector_invocations": runs, "scanned": scanned, "listed": listed}


def cmd_prepare(a):
    work = os.path.abspath(a.work)
    os.makedirs(work, exist_ok=True)
    for sub in ("impl/baseline/scripts", "impl/candidate/scripts", "results/logs"):
        os.makedirs(os.path.join(work, sub), exist_ok=True)
    info = {"host": host_record(), "baseline_ref": a.baseline_ref, "candidate_ref": a.candidate_ref, "scanner_files": {}}
    for name, ref in (("baseline", a.baseline_ref), ("candidate", a.candidate_ref)):
        for rel in ("scripts/scan-secrets.sh", "scripts/scan_secrets.py"):
            data = subprocess.run(["git", "show", "%s:%s" % (ref, rel)], cwd=a.repo, stdout=subprocess.PIPE, check=True).stdout
            dest = os.path.join(work, "impl", name, rel)
            with open(dest, "wb") as f:
                f.write(data)
            os.chmod(dest, 0o755 if rel.endswith(".sh") else 0o644)
            info["scanner_files"]["%s:%s" % (name, rel)] = {"git_object": sh(["git", "rev-parse", "%s:%s" % (ref, rel)], cwd=a.repo),
                                                           "sha256": hashlib.sha256(data).hexdigest()}
    corpus = os.path.join(work, "corpus")
    if os.path.exists(corpus):
        raise SystemExit("corpus already exists: refusing to reuse a possibly changed checkout")
    sh(["git", "clone", "-q", "--no-hardlinks", "--no-checkout", a.repo, corpus])
    sh(["git", "checkout", "-q", "--detach", a.corpus_ref], cwd=corpus)
    info["corpus_head"] = sh(["git", "rev-parse", "HEAD"], cwd=corpus)
    info["corpus_status_porcelain"] = sh(["git", "status", "--porcelain", "--untracked-files=all"], cwd=corpus)
    man = tracked_manifest(corpus)
    info["corpus_files"] = len(man)
    info["corpus_manifest_sha256"] = digest(man)
    with open(os.path.join(work, "results", "corpus-manifest.json"), "w") as f:
        json.dump(man, f, separators=(",", ":"))
    with open(os.path.join(work, "results", "prepare.json"), "w") as f:
        json.dump(info, f, indent=2, sort_keys=True)
    print(json.dumps({k: info[k] for k in ("corpus_head", "corpus_files", "corpus_manifest_sha256", "corpus_status_porcelain")}, indent=2))


def measure_on(work, corpus, tag, samples, order=("baseline", "candidate")):
    results = {"tag": tag, "samples": []}
    before = digest(tracked_manifest(corpus))
    results["manifest_before"] = before
    for i in range(1, samples + 1):
        for impl in order:
            log = os.path.join(work, "results", "logs", "%s-%s-%d.log" % (tag, impl, i))
            rec = run_entry(os.path.join(work, "impl", impl), corpus, log, "%s/%s/%d" % (tag, impl, i))
            rec["impl"] = impl
            rec["sample"] = i
            rec["manifest_after"] = digest(tracked_manifest(corpus))
            rec["status_porcelain_after"] = sh(["git", "status", "--porcelain", "--untracked-files=all"], cwd=corpus)
            rec["counts"] = counts(rec, None)
            rec["valid"] = rec["exit"] == 0 and not rec["hung"] and rec["manifest_after"] == before and rec["status_porcelain_after"] == ""
            results["samples"].append(rec)
            print("%s %s #%d exit=%s wall=%.1fs valid=%s load=%.1f" % (tag, impl, i, rec["exit"], rec["wall_seconds"], rec["valid"], rec["load_before"]["loadavg"][0]), flush=True)
    return results


def cmd_measure(a):
    work = os.path.abspath(a.work)
    res = measure_on(work, os.path.join(work, "corpus"), "tree", a.samples)
    with open(os.path.join(work, "results", "measure.json"), "w") as f:
        json.dump(res, f, indent=2, sort_keys=True)


def make_probe(path, n):
    os.makedirs(path)
    sh(["git", "init", "-q"], cwd=path)
    sh(["git", "config", "user.email", "probe@example.invalid"], cwd=path)
    sh(["git", "config", "user.name", "probe"], cwd=path)
    for i in range(n):
        d = os.path.join(path, "dir%02d" % (i % 10))
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "file%05d.txt" % i), "w") as f:
            f.write("".join("harmless line %d of file %d\n" % (j, i) for j in range(5)))
    sh(["git", "add", "-A"], cwd=path)
    sh(["git", "commit", "-q", "-m", "probe"], cwd=path)


def cmd_probe(a):
    work = os.path.abspath(a.work)
    allres = {}
    for n in [int(x) for x in a.sizes.split(",")]:
        path = os.path.join(work, "probe-%d" % n)
        if os.path.exists(path):
            shutil.rmtree(path)
        make_probe(path, n)
        allres["n%d" % n] = measure_on(work, path, "probe%d" % n, a.samples)
        allres["n%d" % n]["generated_files"] = n
    with open(os.path.join(work, "results", "probe.json"), "w") as f:
        json.dump(allres, f, indent=2, sort_keys=True)


def identities(text):
    return sorted(set(re.findall(r"(?m)^Fingerprint:\s+(.+)$", text)))


def cmd_canary(a):
    """Finding-set equivalence on a canary corpus built from the frozen tree plus awkward shapes."""
    work = os.path.abspath(a.work)
    src = os.path.join(work, "corpus")
    cc = os.path.join(work, "canary-corpus")
    if os.path.exists(cc):
        shutil.rmtree(cc)
    sh(["git", "clone", "-q", "--no-hardlinks", src, cc])
    sh(["git", "config", "user.email", "probe@example.invalid"], cwd=cc)
    sh(["git", "config", "user.name", "probe"], cwd=cc)
    dirs = sorted({os.path.dirname(p["path"]) for p in tracked_manifest(cc)})
    canary_line = 'token = "%s"\n' % PAT
    injected = []
    for n, d in enumerate(dirs):
        rel = os.path.join(d, "f4_canary_%03d.txt" % n) if d else "f4_canary_root.txt"
        with open(os.path.join(cc, rel), "w") as f:
            f.write(canary_line)
        injected.append(rel)
    special = ["zz/gradlew/c.txt", "zz/mvnw/c.txt", "zz/x.png/c.txt", "zz/go.sum/c.txt", "zz/vendor/c.txt", "zz/node_modules/c.txt",
               "zz/vendor/github.com/x/c.txt", "zz/env/c.txt", "zz/env/lib/c.txt", "zz/bower_components/c.txt", "zz/Database_refactorlog/c.txt",
               "zz/with space.txt", "zz/-dash.txt", "zz/unié.txt", "zz/tab\there.txt", "zz/a.png", "zz/a.pdf", "zz/ok.txt", "zz/.hidden/c.txt"]
    for rel in special:
        os.makedirs(os.path.dirname(os.path.join(cc, rel)), exist_ok=True)
        with open(os.path.join(cc, rel), "w") as f:
            f.write(canary_line)
    for i in range(70):         # a run of files so that group boundaries fall at varied positions
        rel = "zz/seq/n%03d.txt" % i
        os.makedirs(os.path.dirname(os.path.join(cc, rel)), exist_ok=True)
        with open(os.path.join(cc, rel), "w") as f:
            f.write(canary_line if i in (0, 31, 32, 63, 64, 69) else "clean %d\n" % i)
    sh(["git", "add", "-A"], cwd=cc)
    sh(["git", "commit", "-q", "-m", "canary corpus"], cwd=cc)
    before = digest(tracked_manifest(cc))
    out = {"injected_directory_canaries": len(injected), "special_paths": len(special), "manifest_sha256": before, "runs": {}}
    sets = {}
    for impl in ("baseline", "candidate"):
        log = os.path.join(work, "results", "logs", "canary-%s.log" % impl)
        rec = run_entry(os.path.join(work, "impl", impl), cc, log, "canary/" + impl)
        with open(log) as f:
            text = f.read()
        sets[impl] = identities(text)
        rec["finding_identities"] = len(sets[impl])
        rec["manifest_after"] = digest(tracked_manifest(cc))
        out["runs"][impl] = rec
        print("canary %s exit=%s wall=%.1fs identities=%d" % (impl, rec["exit"], rec["wall_seconds"], len(sets[impl])), flush=True)
    out["identities_equal"] = sets["baseline"] == sets["candidate"]
    out["identities_nonempty"] = bool(sets["baseline"])
    out["only_in_baseline"] = sorted(set(sets["baseline"]) - set(sets["candidate"]))
    out["only_in_candidate"] = sorted(set(sets["candidate"]) - set(sets["baseline"]))
    out["identities"] = sets["baseline"]
    out["manifest_unchanged"] = all(r["manifest_after"] == before for r in out["runs"].values())
    with open(os.path.join(work, "results", "canary.json"), "w") as f:
        json.dump(out, f, indent=2, sort_keys=True)
    print("equal=%s nonempty=%s baseline=%d candidate=%d" % (out["identities_equal"], out["identities_nonempty"], len(sets["baseline"]), len(sets["candidate"])))
    return 0 if out["identities_equal"] and out["identities_nonempty"] and out["manifest_unchanged"] else 1


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["prepare", "measure", "probe", "canary"])
    ap.add_argument("--work", required=True)
    ap.add_argument("--repo")
    ap.add_argument("--baseline-ref")
    ap.add_argument("--candidate-ref")
    ap.add_argument("--corpus-ref")
    ap.add_argument("--samples", type=int, default=3)
    ap.add_argument("--sizes", default="100,500,1000")
    a = ap.parse_args()
    return {"prepare": cmd_prepare, "measure": cmd_measure, "probe": cmd_probe, "canary": cmd_canary}[a.mode](a) or 0


if __name__ == "__main__":
    sys.exit(main())
