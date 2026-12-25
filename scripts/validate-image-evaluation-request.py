#!/usr/bin/env python3
"""Validate the single, owner-approved image-evaluation request before any image is pulled.

  python3 -I scripts/validate-image-evaluation-request.py --candidate ID --platform linux/amd64|linux/arm64

Environment (from GitHub Actions): GITHUB_SHA, GITHUB_REF, GITHUB_EVENT_NAME, GITHUB_RUN_NUMBER, GITHUB_RUN_ATTEMPT.

The evaluation is approved exactly once: six candidate/native-platform attempts, no retries. A request is CONSUMED by the
run it triggers, so this refuses (exit 1) anything that is not that single first use:
  * a run attempt other than 1, a run number other than 1 (the server-side count of this workflow's runs: the approved
    run has already used it, so any later push is refused whatever its history), an event other than push, or a ref
    other than the task branch;
  * a request whose plan commit is not the exact approved authorization (APPROVED_PLAN_COMMIT), or whose source commit
    is not the request commit's single parent (the intended immediate source/request relationship: replaying or
    reordering the request onto another base fails);
  * a request record that is not the exact approved shape, or a pair outside the six;
  * any history in which the request path was touched by another commit: the request commit must be the ONLY commit that
    ever changed the path, (which makes it the introduction), so a second request, a changed record, a deletion followed by
    recreation, or a re-added copy is refused;
  * any change between source and request commit other than the request record itself.
A further evaluation needs a new explicit owner disposition, recorded as a new reviewed authorization constant or
workflow. Nothing is pulled or scanned here. Standard library only.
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
# The owner-approved Revision 3 authorization (decisions 1-3 at this plan commit). A different value is refused.
APPROVED_PLAN_COMMIT = "2c31369881a865a7de0601010c628514eb24c265"
CANDIDATES = ("current", "bookworm", "alpine")
PLATFORMS = ("linux/amd64", "linux/arm64")
SIX = {(c, p) for c in CANDIDATES for p in PLATFORMS}
KEYS = {"schema", "task", "revision", "plan_commit", "source_sha", "pairs", "retries_permitted", "scope"}
SHA40 = re.compile(r"[0-9a-f]{40}")


def git(*args):
    return subprocess.run(["git", *args], cwd=REPO, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)


def problems(env, candidate, platform, repo=REPO, machine=None, approved_plan=APPROVED_PLAN_COMMIT):
    p = []
    if env.get("GITHUB_EVENT_NAME") != "push":
        p.append("event %r: the evaluation is triggered only by the request push" % env.get("GITHUB_EVENT_NAME"))
    if env.get("GITHUB_RUN_NUMBER") != "1":
        p.append("run number %r: the approved request is consumed by the first run of this workflow; any later run is refused" % env.get("GITHUB_RUN_NUMBER"))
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
    if plan != approved_plan:
        p.append("the request plan commit %s is not the exact approved authorization %s" % (plan, approved_plan))
    parents = subprocess.run(["git", "rev-list", "--parents", "-n", "1", head], cwd=repo, stdout=subprocess.PIPE, timeout=60).stdout.decode().split()[1:]
    if parents != [src]:
        p.append("the request commit's single parent must be the request source %s, found %s" % (src, parents))
    touched = subprocess.run(["git", "log", "--full-history", "--format=%H", "--", REQUEST], cwd=repo, stdout=subprocess.PIPE, timeout=60).stdout.decode().split()
    if touched != [head]:
        p.append("the request record was changed by %d other commit(s) %s: it may be introduced once and never changed, deleted or re-added"
                 % (len([c for c in touched if c != head]), [c[:12] for c in touched if c != head]))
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
