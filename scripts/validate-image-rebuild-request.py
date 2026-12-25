#!/usr/bin/env python3
"""Validate the single, owner-released Revision 4 image-rebuild request before anything is pulled or built.

  python3 -I scripts/validate-image-rebuild-request.py --platform linux/amd64|linux/arm64

Environment (from GitHub Actions): GITHUB_SHA, GITHUB_REF, GITHUB_EVENT_NAME, GITHUB_RUN_NUMBER, GITHUB_RUN_ATTEMPT,
GITHUB_WORKFLOW_REF.

The bounded build-and-scan is released exactly once: two native platforms, one build and at most two scans each, no
retries. A request is CONSUMED by the run it triggers, so this refuses (exit 1) anything that is not that single first use.
It binds, and fails closed unless every one holds:
  * THIS revision's owner-approved plan commit (APPROVED_PLAN_COMMIT). The constant is deliberately UNSET in the reviewed
    source: until the owner/Codex record the approved plan commit here in a reviewed commit, every request is refused.
    No value is inferred from the consumed Revision 3 validator and no placeholder is ever accepted;
  * the exact workflow path and ref (the run's workflow ref must be the Revision 4 workflow on the task branch);
  * request schema/ID P2-T3-image-rebuild-r4, the scope build-and-scan-only, the exact input manifest SHA-256 (the
    inputs.json at the request commit) and exactly the two native platforms, no retries;
  * a push event, run number 1 and run attempt 1, a checkout equal to the triggering commit, a native runner;
  * the request commit's single parent equals the request source, the source descends from the approved plan, only the
    request path changes between them, and the path's whole history is its introduction at HEAD (so a second request, a
    changed record, a deletion followed by recreation, a replay or a reorder is refused).
The consumed Revision 3 evaluation request must still be exactly the one commit that introduced it. Nothing is pulled,
built or scanned here. Standard library only.
"""
import argparse
import hashlib
import json
import os
import platform as host
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
REQUEST = "agents/runs/P2-T3/image-rebuild-r4-request.json"
OLD_REQUEST = "agents/runs/P2-T3/image-evaluation-request.json"
OLD_REQUEST_COMMIT = "ecafac05c5234772cd6b305b1b40536f56a9edf4"
INPUTS = "scripts/budget-image-rebuild/inputs.json"
WORKFLOW = ".github/workflows/budget-image-rebuild-r4.yml"
BRANCH = "refs/heads/phase-2/budget-accounting"
REQUEST_ID = "P2-T3-image-rebuild-r4"
# THIS revision's owner-approved plan commit. UNSET on purpose: no placeholder is accepted at execution, and the old
# Revision 3 constant is never reused. Recorded by a reviewed commit once the owner approves the plan commit.
APPROVED_PLAN_COMMIT = None
PLATFORMS = ("linux/amd64", "linux/arm64")
KEYS = {"schema", "id", "task", "revision", "plan_commit", "source_sha", "inputs_sha256", "workflow", "platforms", "retries_permitted", "scope"}
SHA40 = re.compile(r"[0-9a-f]{40}")
SHA64 = re.compile(r"[0-9a-f]{64}")


def run(repo, *args):
    return subprocess.run(["git", *args], cwd=repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)


def problems(env, platform, repo=REPO, machine=None, approved_plan=APPROVED_PLAN_COMMIT, old_commit=OLD_REQUEST_COMMIT):
    p = []
    if not isinstance(approved_plan, str) or not SHA40.fullmatch(approved_plan):
        p.append("the owner-approved Revision 4 plan commit is not set in this validator: no request can be accepted until a reviewed commit records it")
    elif len(set(approved_plan)) <= 3:
        p.append("the Revision 4 plan commit constant %s is a placeholder, not a commit: it is refused" % approved_plan)
    if env.get("GITHUB_EVENT_NAME") != "push":
        p.append("event %r: the rebuild is triggered only by the request push" % env.get("GITHUB_EVENT_NAME"))
    if env.get("GITHUB_RUN_NUMBER") != "1":
        p.append("run number %r: the released request is consumed by the first run of this workflow; any later run is refused" % env.get("GITHUB_RUN_NUMBER"))
    if env.get("GITHUB_RUN_ATTEMPT") != "1":
        p.append("run attempt %r: the rebuild is never rerun (only attempt 1 may pull or build)" % env.get("GITHUB_RUN_ATTEMPT"))
    if env.get("GITHUB_REF") != BRANCH:
        p.append("ref %r is not %s" % (env.get("GITHUB_REF"), BRANCH))
    if not str(env.get("GITHUB_WORKFLOW_REF", "")).endswith("/%s@%s" % (WORKFLOW, BRANCH)):
        p.append("workflow ref %r is not %s on the task branch" % (env.get("GITHUB_WORKFLOW_REF"), WORKFLOW))
    native = {"x86_64": "linux/amd64", "amd64": "linux/amd64", "aarch64": "linux/arm64", "arm64": "linux/arm64"}.get((machine or host.machine()).lower())
    if platform not in PLATFORMS or native != platform:
        p.append("this runner is %s, not the native %s approved for this job (no emulation or translation)" % (native, platform))
    try:
        with open(os.path.join(repo, REQUEST), "rb") as fh:
            req = json.loads(fh.read().decode("utf-8"))
    except (OSError, ValueError) as exc:
        return p + ["the request record cannot be read: %s" % exc]
    if not isinstance(req, dict) or set(req) != KEYS:
        return p + ["the request record does not have exactly the keys %s" % ", ".join(sorted(KEYS))]
    if req["schema"] != 1 or req["id"] != REQUEST_ID or req["task"] != "P2-T3" or req["revision"] != 4 or req["scope"] != "build-and-scan-only" \
            or req["retries_permitted"] is not False or req["workflow"] != WORKFLOW or req["platforms"] != list(PLATFORMS):
        p.append("the request record is not the released P2-T3 Revision 4 build-and-scan-only request for the two native platforms with no retries")
    for k in ("plan_commit", "source_sha"):
        if not SHA40.fullmatch(str(req[k])):
            p.append("%s is not a 40-hex commit" % k)
    if not SHA64.fullmatch(str(req["inputs_sha256"])):
        p.append("inputs_sha256 is not a SHA-256")
    if p:
        return p
    head = run(repo, "rev-parse", "HEAD").stdout.decode().strip()
    if env.get("GITHUB_SHA") != head:
        p.append("the checkout %s is not the triggering commit %s" % (head, env.get("GITHUB_SHA")))
    src, plan = req["source_sha"], req["plan_commit"]
    if plan != approved_plan:
        p.append("the request plan commit %s is not the exact approved authorization %s" % (plan, approved_plan))
    try:
        with open(os.path.join(repo, INPUTS), "rb") as fh:
            if hashlib.sha256(fh.read()).hexdigest() != req["inputs_sha256"]:
                p.append("the request's input manifest hash is not the SHA-256 of %s at this commit" % INPUTS)
    except OSError as exc:
        p.append("the input manifest cannot be read: %s" % exc)
    parents = run(repo, "rev-list", "--parents", "-n", "1", head).stdout.decode().split()[1:]
    if parents != [src]:
        p.append("the request commit's single parent must be the request source %s, found %s" % (src, parents))
    touched = run(repo, "log", "--full-history", "--format=%H", "--", REQUEST).stdout.decode().split()
    if touched != [head]:
        p.append("the request record was changed by %d other commit(s) %s: it may be introduced once and never changed, deleted or re-added"
                 % (len([c for c in touched if c != head]), [c[:12] for c in touched if c != head]))
    old = run(repo, "log", "--full-history", "--format=%H", "--", OLD_REQUEST).stdout.decode().split()
    if old != [old_commit]:
        p.append("the consumed Revision 3 request history is not exactly its one introduction %s: %s" % (old_commit[:12], [c[:12] for c in old]))
    if run(repo, "merge-base", "--is-ancestor", src, head).returncode != 0:
        p.append("the request source %s is not an ancestor of the request commit" % src)
    elif run(repo, "merge-base", "--is-ancestor", plan, src).returncode != 0:
        p.append("the approved plan commit %s is not an ancestor of the request source" % plan)
    else:
        diff = run(repo, "diff", "--name-only", src, head).stdout.decode().split()
        if diff != [REQUEST]:
            p.append("between the request source and the request commit only %s may change, found %s" % (REQUEST, diff))
    return p


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--platform", required=True, choices=PLATFORMS)
    a = ap.parse_args(argv)
    found = problems(dict(os.environ), a.platform)
    for f in found:
        print("request: REFUSED: " + f, file=sys.stderr)
    if found:
        return 1
    print("request: OK for %s" % a.platform)
    return 0


if __name__ == "__main__":
    sys.exit(main())
