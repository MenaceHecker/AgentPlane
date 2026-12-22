#!/usr/bin/env python3
"""Validate the single, owner-approved image-evaluation request before any image is pulled.

  python3 -I scripts/validate-image-evaluation-request.py --candidate ID --platform linux/amd64|linux/arm64

Environment (from GitHub Actions): GITHUB_SHA, GITHUB_REF, GITHUB_RUN_ATTEMPT.

The evaluation is approved exactly once: six candidate/native-platform attempts, no retries. This refuses (exit 1):
a run attempt other than 1, a ref other than the task branch, a request record that is not exactly the approved shape,
a (candidate, platform) pair outside the six, a source commit that is not an ancestor of the checked-out request commit,
a plan commit that is not an ancestor of the source, and any change between source and request commit other than the
request record itself. Nothing is pulled or scanned here. Standard library only.
"""
import argparse
import json
import os
import platform as host
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
REQUEST = "agents/runs/P2-T3/image-evaluation-request.json"
BRANCH = "refs/heads/phase-2/budget-accounting"
CANDIDATES = ("current", "bookworm", "alpine")
PLATFORMS = ("linux/amd64", "linux/arm64")
SIX = {(c, p) for c in CANDIDATES for p in PLATFORMS}
KEYS = {"schema", "task", "revision", "plan_commit", "source_sha", "pairs", "retries_permitted", "scope"}
SHA40 = re.compile(r"[0-9a-f]{40}")


def git(*args):
    return subprocess.run(["git", *args], cwd=REPO, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)


def problems(env, candidate, platform, repo=REPO, machine=None):
    p = []
    native = {"x86_64": "linux/amd64", "amd64": "linux/amd64", "aarch64": "linux/arm64", "arm64": "linux/arm64"}.get((machine or host.machine()).lower())
    if native != platform:
        p.append("this runner is %s, not the native %s required for the pair (no emulation or translation)" % (native, platform))
    if env.get("GITHUB_RUN_ATTEMPT") != "1":
        p.append("run attempt %r: the approved evaluation is never rerun (only attempt 1 may pull an image)" % env.get("GITHUB_RUN_ATTEMPT"))
    if env.get("GITHUB_REF") != BRANCH:
        p.append("ref %r is not %s" % (env.get("GITHUB_REF"), BRANCH))
    if (candidate, platform) not in SIX:
        p.append("(%s, %s) is not one of the six approved pairs" % (candidate, platform))
    try:
        with open(os.path.join(repo, REQUEST), "rb") as fh:
            req = json.loads(fh.read().decode("utf-8"))
    except (OSError, ValueError) as exc:
        return p + ["the request record cannot be read: %s" % exc]
    if not isinstance(req, dict) or set(req) != KEYS:
        return p + ["the request record does not have exactly the keys %s" % ", ".join(sorted(KEYS))]
    if req["schema"] != 1 or req["task"] != "P2-T3" or req["revision"] != 3 or req["scope"] != "scan-only" or req["retries_permitted"] is not False:
        p.append("the request record is not the approved P2-T3 Revision 3 scan-only request with no retries")
    for k in ("plan_commit", "source_sha"):
        if not SHA40.fullmatch(str(req[k])):
            p.append("%s is not a 40-hex commit" % k)
    pairs = req["pairs"]
    if not isinstance(pairs, list) or len(pairs) != 6 or {(x.get("candidate"), x.get("platform")) if isinstance(x, dict) else None for x in pairs} != SIX:
        p.append("the request must name exactly the six approved candidate/platform pairs")
    if p:
        return p
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, stdout=subprocess.PIPE, timeout=60).stdout.decode().strip()
    if env.get("GITHUB_SHA") != head:
        p.append("the checkout %s is not the triggering commit %s" % (head, env.get("GITHUB_SHA")))
    src, plan = req["source_sha"], req["plan_commit"]
    if subprocess.run(["git", "merge-base", "--is-ancestor", src, head], cwd=repo, timeout=60).returncode != 0:
        p.append("the request source %s is not an ancestor of the request commit" % src)
    elif subprocess.run(["git", "merge-base", "--is-ancestor", plan, src], cwd=repo, timeout=60).returncode != 0:
        p.append("the approved plan commit %s is not an ancestor of the request source" % plan)
    else:
        diff = subprocess.run(["git", "diff", "--name-only", src, head], cwd=repo, stdout=subprocess.PIPE, timeout=60).stdout.decode().split()
        if diff != [REQUEST]:
            p.append("between the request source and the request commit only %s may change, found %s" % (REQUEST, diff))
    return p


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--candidate", required=True, choices=CANDIDATES)
    ap.add_argument("--platform", required=True, choices=PLATFORMS)
    a = ap.parse_args(argv)
    found = problems(dict(os.environ), a.candidate, a.platform)
    for f in found:
        print("request: REFUSED: " + f, file=sys.stderr)
    if found:
        return 1
    print("request: OK for %s on %s" % (a.candidate, a.platform))
    return 0


if __name__ == "__main__":
    sys.exit(main())
