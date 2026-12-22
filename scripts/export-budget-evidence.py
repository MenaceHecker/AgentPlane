#!/usr/bin/env python3
"""Curate the nonsensitive evidence of a budget-store run for upload, keeping every original byte.

  python3 -I scripts/export-budget-evidence.py --kind budget-store|scan-only --evidence DIR --export NEWDIR [--label TEXT]

The evidence directory is the harness's own output (never the private working directory, Docker configuration, image
archives, test binaries or caches). Only regular files named *.log, *.json or *.txt are copied, byte for byte; links,
other names and the registry config.json are excluded and recorded. A missing or partial evidence directory is not an
error to hide: export-manifest.json lists the expected files that are absent and says complete=false. Credential-shaped
content is never published: the file is withheld, recorded, and the exit status is 1. The manifest carries the source
commit, run identity, and an inventory of byte lengths and SHA-256 values of every exported file.

Exit status: 0 the export was written (check export-manifest.json "complete"); 1 something was withheld or could not be
exported; 2 usage. Standard library only.
"""
import argparse
import hashlib
import json
import os
import re
import stat
import sys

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


def export(kind, evidence, dest, label):
    present = os.path.isdir(evidence) and not os.path.islink(evidence)
    files, excluded = collect(evidence) if present else ({}, [])
    os.makedirs(dest, mode=0o700)
    inventory, withheld = [], []
    for rel in sorted(files):
        with open(files[rel], "rb") as fh:
            raw = fh.read()
        if any(p.search(raw) for p in CREDENTIAL_PATTERNS):
            withheld.append({"path": rel, "reason": "credential-shaped content; not published"})
            continue
        out = os.path.join(dest, rel)
        os.makedirs(os.path.dirname(out), exist_ok=True)
        with open(out, "wb") as fh:
            fh.write(raw)
        with open(out, "rb") as fh:
            if sha(fh.read()) != sha(raw):
                withheld.append({"path": rel, "reason": "copy did not match the original bytes"})
                os.unlink(out)
                continue
        inventory.append({"path": rel, "bytes": len(raw), "sha256": sha(raw)})
    have = {e["path"] for e in inventory}
    missing = [rel for rel in EXPECTED[kind] if rel not in have]
    manifest = {
        "schema": 1, "kind": kind, "label": label, "evidence_directory_present": present,
        "run": {k: os.environ.get(k) for k in RUN_ENV},
        "complete": present and not missing and not withheld,
        "missing_expected": missing, "withheld": withheld, "excluded": excluded, "files": inventory,
        "note": "complete=false means required evidence is absent or withheld: it is not a pass and the gate is not waived",
    }
    with open(os.path.join(dest, "export-manifest.json"), "w") as fh:
        json.dump(manifest, fh, indent=2, sort_keys=True)
        fh.write("\n")
    return manifest


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--kind", required=True, choices=sorted(EXPECTED))
    p.add_argument("--evidence", required=True)
    p.add_argument("--export", required=True)
    p.add_argument("--label", default="")
    a = p.parse_args(argv)
    for name in (a.evidence, a.export):
        if not os.path.isabs(name) or name != os.path.normpath(name):
            print("export: paths must be absolute and normalized", file=sys.stderr)
            return 2
    if os.path.lexists(a.export):
        print("export: the export directory must not exist yet", file=sys.stderr)
        return 2
    m = export(a.kind, a.evidence, a.export, a.label)
    print("export: %d file(s) exported, complete=%s, missing=%s, withheld=%s" % (len(m["files"]), m["complete"], m["missing_expected"], [w["path"] for w in m["withheld"]]))
    return 1 if m["withheld"] else 0


if __name__ == "__main__":
    sys.exit(main())
