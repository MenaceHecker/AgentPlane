#!/usr/bin/env python3
"""Curate the nonsensitive evidence of a budget-store run for upload, keeping every original byte.

  python3 -I scripts/export-budget-evidence.py --kind budget-store|scan-only|image-rebuild --evidence DIR --export NEWDIR --gitleaks ABSPATH [--label TEXT]

The evidence directory is the harness's own output (never the private working directory, Docker configuration, image
archives, test binaries or caches). Only regular files named *.log, *.json or *.txt are copied, byte for byte; links,
other names and the registry config.json are excluded and recorded. A missing or partial evidence directory is not an
error to hide: export-manifest.json lists the expected files that are absent and says complete=false.

Nothing is published before it is checked. The curated copy is built in a private staging directory (never the upload
path), the pinned Gitleaks scans that staging copy, and only a passing result is promoted to the export directory. If
Gitleaks reports a finding, cannot run or fails, or the harness itself recorded a credential-hygiene failure, NO evidence
bytes are published: the export directory then holds only export-manifest.json with complete=false, the withholding
reason, the Gitleaks exit status and the paths (never contents) it flagged. The built-in credential patterns are an
additional first filter, not a replacement for Gitleaks. The manifest (schema 2) carries the run identity, the
secret-check record, and an inventory of byte lengths and SHA-256 values of every exported file.

Exit status: 0 the export was written and passed the secret check (see "complete" for missing evidence); 1 anything was
withheld or the secret check did not pass; 2 usage. Standard library only.
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile

HYGIENE_MARKER = "credential hygiene failure"   # recorded by scripts/test-budget-store.py when the fixture password is found
GITLEAKS_TIMEOUT = 120
SUFFIXES = (".log", ".json", ".txt")
DENY_NAMES = {"config.json"}
MAX_BYTES = 32 * 1024 * 1024
CREDENTIAL_PATTERNS = (
    re.compile(rb"POSTGRES_PASSWORD\s*="),
    re.compile(rb"postgres(?:ql)?://[^\s/:@]+:[^\s/@]+@"),
    re.compile(rb"(?i)\bpassword=\S"),
    re.compile(rb"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
)
EXPECTED = {
    "budget-store": ("RESULT.json", "commands.json", "source.json", "tools.json", "pins-observed.json", "image-gate.json", "fixture.json",
                     "integration/results.json", "scan/trivy-report.json", "scan/trivy-version.json", "scan/scan.log", "INDEX.json"),
    "image-rebuild": ("RESULT.json", "commands.json", "source.json", "tools.json", "inputs-observed.json", "compiler-observed.json",
                      "image-gate-compiler.json", "scan-compiler/trivy-report.json", "scan-compiler/trivy-version.json", "scan-compiler/scan.log",
                      "INDEX.json"),
    "scan-only": ("RESULT.json", "commands.json", "source.json", "tools.json", "candidate-observed.json", "image-gate.json",
                  "scan/trivy-report.json", "scan/trivy-version.json", "scan/scan.log", "INDEX.json"),
}
RUN_ENV = ("GITHUB_SHA", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_REF", "GITHUB_WORKFLOW", "GITHUB_JOB", "RUNNER_ARCH", "RUNNER_OS")


def sha(data):
    return hashlib.sha256(data).hexdigest()


def collect(evidence):
    """Return (files {rel: fullpath}, excluded [{path, reason}])."""
    files, excluded = {}, []
    for base, dirs, names in os.walk(evidence, followlinks=False):
        dirs.sort()
        for d in list(dirs):
            if os.path.islink(os.path.join(base, d)):
                excluded.append({"path": os.path.relpath(os.path.join(base, d), evidence), "reason": "symlinked directory"})
                dirs.remove(d)
        for n in sorted(names):
            full = os.path.join(base, n)
            rel = os.path.relpath(full, evidence)
            st = os.lstat(full)
            if not stat.S_ISREG(st.st_mode):
                excluded.append({"path": rel, "reason": "not a regular file"})
            elif n in DENY_NAMES or not n.endswith(SUFFIXES) or n.startswith("."):
                excluded.append({"path": rel, "reason": "name is not a curated evidence file"})
            elif st.st_size > MAX_BYTES:
                excluded.append({"path": rel, "reason": "larger than %d bytes" % MAX_BYTES})
            else:
                files[rel] = full
    return files, excluded


def run_gitleaks(gitleaks, target, report):
    """Run the pinned Gitleaks over the private staging copy. Returns (status, exit_code, version, flagged_paths) where
    status is passed, failed or unavailable. Only relative paths are ever read from its report, never matched text."""
    version = None
    try:
        v = subprocess.run([gitleaks, "version"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30, env={"PATH": os.environ.get("PATH", "")})
        version = v.stdout.decode("utf-8", "replace").strip()[:40] or None
        r = subprocess.run([gitleaks, "dir", "--redact", "--no-banner", "--exit-code", "1", "--report-format", "json", "--report-path", report, target],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=GITLEAKS_TIMEOUT, env={"PATH": os.environ.get("PATH", "")})
    except (OSError, subprocess.SubprocessError):
        return "unavailable", None, version, []
    flagged = []
    if r.returncode != 0:
        try:
            with open(report, "rb") as fh:
                for f in json.loads(fh.read().decode("utf-8")) or []:
                    rel = os.path.relpath(str(f.get("File", "")), target)
                    if not rel.startswith("..") and rel not in flagged:
                        flagged.append(rel)
        except (OSError, ValueError, AttributeError):
            pass
    return ("passed" if r.returncode == 0 else "failed"), r.returncode, version, sorted(flagged)


def hygiene_failed(evidence):
    """True when the harness recorded that the known fixture credential appeared in its own evidence. Read from the
    ORIGINAL private RESULT.json, before any filtering, so the verdict survives even when that file is itself withheld
    from the export (for example because it also matches a credential pattern). Only a CONFIRMED absence (the file does
    not exist) is not a failure: an absent result is an incomplete export, which the manifest already records. Any other
    inability to observe it (permission or I/O error on the metadata, a link, oversize, an unreadable or unparseable
    body) cannot vouch for hygiene and fails closed."""
    path = os.path.join(evidence, "RESULT.json")
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_BYTES:
        return True
    try:
        with open(path, "rb") as fh:
            res = json.loads(fh.read().decode("utf-8"))
    except (OSError, ValueError):
        return True
    return isinstance(res, dict) and any(HYGIENE_MARKER in str(f) for f in (res.get("failures") or []))


def export(kind, evidence, dest, label, gitleaks):
    present = os.path.isdir(evidence) and not os.path.islink(evidence)
    files, excluded = collect(evidence) if present else ({}, [])
    stage_root = tempfile.mkdtemp(prefix=".export-staging-", dir=os.path.dirname(dest))
    try:
        payload = os.path.join(stage_root, "payload")
        os.makedirs(payload, mode=0o700)
        inventory, withheld = [], []
        for rel in sorted(files):
            with open(files[rel], "rb") as fh:
                raw = fh.read()
            if any(p.search(raw) for p in CREDENTIAL_PATTERNS):
                withheld.append({"path": rel, "reason": "credential-shaped content; not published"})
                continue
            out = os.path.join(payload, rel)
            os.makedirs(os.path.dirname(out), exist_ok=True)
            with open(out, "wb") as fh:
                fh.write(raw)
            inventory.append({"path": rel, "bytes": len(raw), "sha256": sha(raw)})
        status, rc, version, flagged = run_gitleaks(gitleaks, payload, os.path.join(stage_root, "gitleaks-report.json"))
        reasons = []
        if status != "passed":
            reasons.append("secret check %s (gitleaks exit %s)" % (status, rc))
        if present and hygiene_failed(evidence):
            reasons.append("the harness recorded a credential-hygiene failure")
        run = {k: os.environ.get(k) for k in RUN_ENV}
        secret = {"tool": "gitleaks", "version": version, "status": status}
        if reasons:
            os.makedirs(dest, mode=0o700)
            manifest = {
                "schema": 2, "kind": kind, "label": label, "evidence_directory_present": present, "run": run, "complete": False,
                "missing_expected": [], "withheld": [{"path": "*", "reason": "; ".join(reasons) + "; no evidence bytes are published"}],
                "flagged_paths": flagged, "secret_check": dict(secret, exit_code=rc), "excluded": [], "files": [],
                "note": "evidence is withheld and the gate is not waived: it stays in the private run workspace for the owner",
            }
        else:
            have = {e["path"] for e in inventory}
            missing = [rel for rel in EXPECTED[kind] if rel not in have]
            manifest = {
                "schema": 2, "kind": kind, "label": label, "evidence_directory_present": present, "run": run,
                "complete": present and not missing and not withheld, "missing_expected": missing, "withheld": withheld,
                "excluded": excluded, "files": inventory, "secret_check": secret,
                "note": "complete=false means required evidence is absent or withheld: it is not a pass and the gate is not waived",
            }
        target = dest if reasons else payload
        with open(os.path.join(target, "export-manifest.json"), "w") as fh:
            json.dump(manifest, fh, indent=2, sort_keys=True)
            fh.write("\n")
        if not reasons:
            os.rename(payload, dest)       # promotion: only checked bytes ever reach the export (upload) directory
        return manifest
    finally:
        shutil.rmtree(stage_root, ignore_errors=True)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--kind", required=True, choices=sorted(EXPECTED))
    p.add_argument("--evidence", required=True)
    p.add_argument("--export", required=True)
    p.add_argument("--gitleaks", required=True, help="absolute path of the pinned gitleaks binary used for the secret check")
    p.add_argument("--label", default="")
    a = p.parse_args(argv)
    for name in (a.evidence, a.export, a.gitleaks):
        if not os.path.isabs(name) or name != os.path.normpath(name):
            print("export: paths must be absolute and normalized", file=sys.stderr)
            return 2
    if os.path.lexists(a.export):
        print("export: the export directory must not exist yet", file=sys.stderr)
        return 2
    m = export(a.kind, a.evidence, a.export, a.label, a.gitleaks)
    print("export: %d file(s) exported, complete=%s, secret_check=%s, missing=%s, withheld=%s" % (
        len(m["files"]), m["complete"], m["secret_check"]["status"], m["missing_expected"], [w["path"] for w in m["withheld"]]))
    return 1 if m["withheld"] or m["secret_check"]["status"] != "passed" else 0


if __name__ == "__main__":
    sys.exit(main())
