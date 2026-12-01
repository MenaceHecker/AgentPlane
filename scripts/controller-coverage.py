#!/usr/bin/env python3
"""Per-controller statement coverage gate (P1-T5).

Reads Go coverage profiles and computes, for each controller, covered statements divided by total
statements over an explicit list of source files:

    tenant: tenant_controller.go tenant_resources.go tenant_status.go
    agent:  agent_controller.go  agent_resources.go  agent_status.go

Each group must reach THRESHOLD percent on its own. The figure is statement-weighted (a block counts
as many statements as it has, not as one block), blocks of any other file are ignored (so another file
or package can never raise or lower a group), a block counts as covered if ANY given profile covers it,
and nothing passes silently: a listed file with no measured statements, a group with no statements, a
malformed profile line, a missing mode line, a profile without any block, a source file in the controller
directory that belongs to no group (or to two), and either group below the threshold are all failures.

Usage:
    python3 -I scripts/controller-coverage.py run          # run the tests with coverage, then check
    python3 -I scripts/controller-coverage.py check P...   # check existing profile files

`run` writes ordinary profiles under coverage/ (git-ignored) and a summary next to them. It runs the
controller package's own tests and the envtest suite (which drives the controllers through a real API
server) in one measurement; no live cluster is used. The standard library only.
"""
import os
import re
import subprocess
import sys

MODULE = "github.com/MenaceHecker/AgentPlane"
PKG_DIR = "internal/controller"
PKG = MODULE + "/" + PKG_DIR
THRESHOLD = 70.0

GROUPS = {
    "tenant": ["tenant_controller.go", "tenant_resources.go", "tenant_status.go"],
    "agent": ["agent_controller.go", "agent_resources.go", "agent_status.go"],
}

PROFILE_DIR = "coverage"
ENVTEST_VERSION = "1.35.0"

_LINE = re.compile(r"^(?P<file>.+):(?P<sl>\d+)\.(?P<sc>\d+),(?P<el>\d+)\.(?P<ec>\d+) (?P<stmts>\d+) (?P<count>\d+)$")


class CoverageError(Exception):
    """A malformed profile, a missing file, or an unusable group."""


def parse_profile(text, name="profile"):
    """Return a list of (file, range, numstmt, count) blocks; raise CoverageError if malformed."""
    lines = text.splitlines()
    if not lines or not lines[0].startswith("mode: "):
        raise CoverageError("%s: the first line must be 'mode: set|count|atomic'" % name)
    mode = lines[0][len("mode: "):].strip()
    if mode not in ("set", "count", "atomic"):
        raise CoverageError("%s: unknown coverage mode %r" % (name, mode))
    blocks = []
    for n, line in enumerate(lines[1:], start=2):
        if not line.strip():
            continue
        m = _LINE.match(line)
        if not m:
            raise CoverageError("%s:%d: malformed profile line %r" % (name, n, line))
        rng = "%s.%s,%s.%s" % (m["sl"], m["sc"], m["el"], m["ec"])
        blocks.append((m["file"], rng, int(m["stmts"]), int(m["count"])))
    if not blocks:
        raise CoverageError("%s: the profile contains no coverage blocks" % name)
    return blocks


def merge(profiles):
    """Merge parsed profiles: a block is covered if any profile covers it. Returns {(file, range): (stmts, covered)}."""
    merged = {}
    for blocks in profiles:
        for file, rng, stmts, count in blocks:
            key = (file, rng)
            if key in merged and merged[key][0] != stmts:
                raise CoverageError("block %s %s has two different statement counts (%d and %d)" % (file, rng, merged[key][0], stmts))
            prev = merged[key][1] if key in merged else False
            merged[key] = (stmts, prev or count > 0)
    return merged


def compute(merged, groups=None, pkg=PKG):
    """Per group: {'files': {name: (covered, total)}, 'covered', 'total', 'percent'}. Raises CoverageError."""
    groups = groups or GROUPS
    result = {}
    for group, files in groups.items():
        per_file = {}
        for name in files:
            path = pkg + "/" + name
            total = covered = 0
            for (file, _rng), (stmts, hit) in merged.items():
                if file == path:
                    total += stmts
                    if hit:
                        covered += stmts
            if total == 0:
                raise CoverageError("no statements measured for %s (a listed source file is missing from the profile)" % name)
            per_file[name] = (covered, total)
        total = sum(t for _, t in per_file.values())
        covered = sum(c for c, _ in per_file.values())
        if total == 0:
            raise CoverageError("group %s has no statements" % group)
        result[group] = {"files": per_file, "covered": covered, "total": total, "percent": 100.0 * covered / total}
    return result


def check_assignment(source_dir, groups=None):
    """Every non-test .go file of the controller package belongs to exactly one group."""
    groups = groups or GROUPS
    problems = []
    listed = {}
    for group, files in groups.items():
        for f in files:
            listed.setdefault(f, []).append(group)
    for f, gs in sorted(listed.items()):
        if len(gs) > 1:
            problems.append("%s is listed in more than one group (%s)" % (f, ", ".join(gs)))
    try:
        present = sorted(f for f in os.listdir(source_dir) if f.endswith(".go") and not f.endswith("_test.go"))
    except OSError as e:
        raise CoverageError("cannot list %s: %s" % (source_dir, e))
    for f in present:
        if f not in listed:
            problems.append("%s is a controller source file that belongs to no coverage group; assign it to exactly one" % f)
    for f in sorted(listed):
        if f not in present:
            problems.append("%s is listed in a coverage group but does not exist in %s" % (f, source_dir))
    if problems:
        raise CoverageError("; ".join(problems))


def report(result, threshold=THRESHOLD):
    """Return (text, ok)."""
    out, ok = [], True
    for group in sorted(result):
        r = result[group]
        verdict = "OK" if r["percent"] >= threshold else "BELOW THRESHOLD"
        if r["percent"] < threshold:
            ok = False
        out.append("%s: %d/%d statements covered = %.1f%% (threshold %.1f%%) %s" % (group, r["covered"], r["total"], r["percent"], threshold, verdict))
        for name, (c, t) in sorted(r["files"].items()):
            out.append("  %s: %d/%d = %.1f%%" % (name, c, t, 100.0 * c / t))
    return "\n".join(out), ok


def evaluate(paths, source_dir=PKG_DIR, groups=None, pkg=PKG, threshold=THRESHOLD):
    profiles = []
    for p in paths:
        try:
            with open(p, encoding="utf-8") as f:
                profiles.append(parse_profile(f.read(), p))
        except OSError as e:
            raise CoverageError("cannot read %s: %s" % (p, e))
    if not profiles:
        raise CoverageError("no coverage profile was given")
    check_assignment(source_dir, groups)
    result = compute(merge(profiles), groups, pkg)
    return report(result, threshold)


def _run(cmd, env=None):
    print("+ " + " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True, env=env)


def cmd_run():
    os.makedirs(PROFILE_DIR, exist_ok=True)
    unit = os.path.abspath(os.path.join(PROFILE_DIR, "controller-unit.out"))
    envtest = os.path.abspath(os.path.join(PROFILE_DIR, "controller-envtest.out"))
    for p in (unit, envtest):
        if os.path.exists(p):
            os.remove(p)
    # 1) the controller package's own tests
    _run(["go", "test", "-count=1", "-coverpkg=" + PKG, "-coverprofile=" + unit, "./" + PKG_DIR + "/"])
    # 2) the envtest suite, which runs the controllers through a real API server. It goes through
    #    `make test-envtest` so the pinned assets, their SHA-512 check, the loopback-only cluster guard and
    #    the leftover-process check all apply unchanged; GOFLAGS adds only the coverage options.
    env = dict(os.environ)
    extra = "-coverpkg=%s -coverprofile=%s" % (PKG, envtest)
    env["GOFLAGS"] = (env.get("GOFLAGS", "") + " " + extra).strip()
    _run(["make", "test-envtest", "ENVTEST_K8S_VERSION=" + ENVTEST_VERSION], env=env)
    text, ok = evaluate([unit, envtest])
    summary = os.path.join(PROFILE_DIR, "controller-coverage-summary.txt")
    with open(summary, "w", encoding="utf-8") as f:
        f.write(text + "\n")
    print(text)
    print("profiles: %s %s" % (unit, envtest))
    print("summary: " + summary)
    return 0 if ok else 1


def main(argv):
    if len(argv) >= 2 and argv[1] == "run" and len(argv) == 2:
        try:
            return cmd_run()
        except CoverageError as e:
            print("controller-coverage: FAIL: %s" % e, file=sys.stderr)
            return 1
        except subprocess.CalledProcessError as e:
            print("controller-coverage: FAIL: %s exited %d" % (e.cmd[0], e.returncode), file=sys.stderr)
            return 1
    if len(argv) >= 3 and argv[1] == "check":
        try:
            text, ok = evaluate(argv[2:])
        except CoverageError as e:
            print("controller-coverage: FAIL: %s" % e, file=sys.stderr)
            return 1
        print(text)
        return 0 if ok else 1
    print("usage: controller-coverage.py run | check PROFILE [PROFILE...]", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
