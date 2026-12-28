#!/usr/bin/env python3
"""Run a wave of independent AgentPlane tasks with parallel agents.

Codex orchestrates (plan), Claude workers execute in separate git worktrees,
Codex reviewers check each branch, and Codex synthesizes. The owner approves
the plan and merges. This script never pushes, merges into main, or opens PRs.
See agents/FLEET.md.
"""

import argparse
import concurrent.futures
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
import fleet_paths  # noqa: E402
import fleet_review  # noqa: E402
import fleet_state  # noqa: E402

CLAUDE_BIN = os.environ.get("FLEET_CLAUDE", "claude")
CODEX_BIN = os.environ.get("FLEET_CODEX", "codex")

# Guardrails for headless workers. They reduce accidents; they are not a
# sandbox, because allowed tools such as `go test` can run arbitrary code.
ALLOWED_TOOLS = [
    "Read", "Edit", "Write", "Glob", "Grep",
    "Bash(git status:*)", "Bash(git diff:*)", "Bash(git log:*)", "Bash(git show:*)",
    "Bash(git add:*)", "Bash(git commit:*)",
    "Bash(go:*)", "Bash(gofmt:*)", "Bash(make:*)", "Bash(python3:*)",
    "Bash(gitleaks:*)",
    # The offline prefix that plans use. Keep it this exact: a bare
    # "GOTOOLCHAIN=local:*" rule would allow any command after the assignment.
    "Bash(GOTOOLCHAIN=local GOPROXY=off GOSUMDB=off go:*)",
]
DENIED_TOOLS = [
    "Bash(git push:*)", "Bash(git merge:*)", "Bash(git rebase:*)", "Bash(git reset:*)",
    "Bash(az:*)", "Bash(terraform:*)", "Bash(kind:*)", "Bash(kubectl:*)",
    "Bash(docker:*)", "Bash(gh:*)", "Bash(make kind-up:*)", "Bash(make kind-down:*)",
    "Bash(make test-drift:*)", "Bash(make mock-image:*)",
]

REVIEW_LENSES = {
    "general": "requirements coverage, test quality, and run-report accuracy",
    "security": "security only: identity, budget accounting, audit integrity, "
                "fail-closed behavior, secrets, RBAC and network policy",
}

# Real execution stays off until both P2-T11 stages pass review and the owner
# authorizes a reviewed change. No argument, manifest or environment sets this.
REAL_RUNS_ENABLED = False
DISABLED = ("real execution is disabled (REAL_RUNS_ENABLED = False) until both "
            "P2-T11 stages pass review")
_injected_runner = None  # set only by an in-process caller of main(): the test harness

_children = set()
_children_lock = threading.Lock()
POLICY_REVISION = "p2-t11-1"
ZERO = "0" * 40


class FleetError(Exception):
    pass


def git(cwd, *args, check=True):
    return git_bytes(cwd, *args, check=check).decode().strip()


def git_bytes(cwd, *args, check=True, stdin=None, env=None):
    """Run git with hooks, fsmonitor and replace refs off, and no redirection."""
    clean = {k: v for k, v in os.environ.items()
             if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE",
                          "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
                          "GIT_CONFIG_PARAMETERS", "GIT_CONFIG_COUNT")}
    clean.update({"GIT_NO_REPLACE_OBJECTS": "1", **(env or {})})
    proc = subprocess.run(["git", "-c", "core.hooksPath=/dev/null",
                           "-c", "core.fsmonitor=false", *args],
                          cwd=cwd, input=stdin, capture_output=True, env=clean)
    if check and proc.returncode != 0:
        raise FleetError(f"git {' '.join(args)}: {proc.stderr.decode().strip()}")
    return proc.stdout


def ref_value(root, branch):
    return git(root, "rev-parse", "--verify", "-q", f"refs/heads/{branch}", check=False)


def write_commit(root, parent, files, message, replace=False):
    """Commit `files` (path -> (mode, bytes)) on `parent` without any worktree.

    With replace=True `files` is the whole tree; otherwise it is added to it.
    """
    with tempfile.TemporaryDirectory() as scratch:
        env = {"GIT_INDEX_FILE": str(Path(scratch) / "index")}
        git_bytes(root, "read-tree", "--empty" if replace else parent, env=env)
        lines = b""
        for path, (mode, data) in sorted(files.items()):
            oid = git_bytes(root, "hash-object", "-w", "--no-filters", "--stdin",
                            stdin=data).strip()
            lines += mode.encode() + b" " + oid + b"\t" + path.encode() + b"\0"
        git_bytes(root, "update-index", "-z", "--index-info", stdin=lines, env=env)
        tree = git_bytes(root, "write-tree", env=env).decode().strip()
    return git_bytes(root, "commit-tree", tree, "-p", parent,
                     stdin=message.encode()).decode().strip()


class Wave:
    def __init__(self, root, name):
        if not re.fullmatch(r"[A-Za-z0-9-]+", name):
            raise FleetError("wave name may contain only letters, digits and '-'")
        self.root = root
        self.name = name
        self.home = root.parent / f"{root.name}-fleet" / name
        self.plan_branch = f"agents/{name}-plan"
        self.synthesis_branch = f"agents/{name}-synthesis"
        self.manifest_path = f"agents/waves/{name}.json"

    def log(self, label):
        path = self.home / "logs" / f"{label}.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def worktree(self, branch, label):
        """Return the fleet worktree for an existing branch, adding it if needed."""
        path = self.home / label
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            git(self.root, "worktree", "add", str(path), branch)
        current = git(path, "branch", "--show-current")
        if current != branch:
            raise FleetError(f"{path} is on {current!r}, expected {branch!r}")
        return path

    @property
    def store(self):
        return fleet_state.Store(self.home / "state")

    def manifest(self):
        text = git(self.root, "show", f"{self.plan_branch}:{self.manifest_path}")
        return validate(json.loads(text), self.name)


def validate(manifest, name):
    if manifest.get("wave") != name:
        raise FleetError(f"manifest wave is {manifest.get('wave')!r}, expected {name!r}")
    tasks = manifest.get("tasks") or []
    if not tasks:
        raise FleetError("manifest has no tasks")
    for key in ("id", "branch"):
        values = [t.get(key) for t in tasks]
        if len(set(values)) != len(values):
            raise FleetError(f"duplicate task {key}")
    owned = []
    for task in tasks:
        tid = task.get("id", "")
        if not re.fullmatch(r"P\d+-T\d+(-F\d+)?", tid):
            raise FleetError(f"bad task id {tid!r}")
        if not re.fullmatch(r"phase-\d+/[a-z0-9-]+", task.get("branch", "")):
            raise FleetError(f"{tid}: branch must look like phase-N/slug")
        if task.get("depends_on"):
            raise FleetError(f"{tid}: a wave holds only independent tasks; "
                             "put dependent work in a later wave")
        if not task.get("owns"):
            raise FleetError(f"{tid}: 'owns' must list the paths the task may change")
        for path in task["owns"]:
            try:
                fleet_paths.check_ownership(path)
            except fleet_paths.PathError as error:
                raise FleetError(f"{tid}: {path!r} cannot be owned by a worker: {error}")
            for other_id, other in owned:
                if fleet_paths.overlaps(path, other):
                    raise FleetError(f"{tid} and {other_id} both own {path!r}/{other!r}")
        owned.extend((tid, path) for path in task["owns"])
    return manifest


def read_tree(root, commit):
    """The tree of a commit as path -> (mode, bytes), read with NUL delimiters."""
    entries = []
    for record in git_bytes(root, "ls-tree", "-r", "-z", "--full-tree", commit).split(b"\0"):
        if record:
            meta, name = record.split(b"\t", 1)
            mode, kind, oid = meta.decode().split()
            try:
                entries.append((name.decode("utf-8"), mode, kind, oid))
            except UnicodeDecodeError:
                raise FleetError(f"non-UTF-8 path in {commit}")
    wanted = "".join(f"{oid}\n" for _, _, kind, oid in entries if kind == "blob")
    output = git_bytes(root, "cat-file", "--batch", stdin=wanted.encode())
    blobs, offset = {}, 0
    while offset < len(output):
        end = output.index(b"\n", offset)
        oid, _, size = output[offset:end].decode().split()
        blobs[oid] = output[end + 1:end + 1 + int(size)]
        offset = end + 2 + int(size)
    return {name: (mode, blobs[oid] if kind == "blob" else oid.encode())
            for name, mode, kind, oid in entries}


def check_history(root, start, task, trusted):
    """Every commit since `start` must stay in the task's lane, not only the total."""
    commits = git(root, "rev-list", "--reverse", "--parents",
                  f"{start}..refs/heads/{task['branch']}").splitlines()
    previous = start
    for line in commits:
        commit, *parents = line.split()
        if parents != [previous]:
            raise fleet_paths.PathError("history is not a straight line from approval")
        if commit not in trusted:
            fleet_paths.check_change(
                read_tree(root, previous), read_tree(root, commit),
                lambda path: fleet_paths.allowed(path, task["owns"], task["id"]))
        previous = commit


def run_agent(command, cwd, log, timeout, stdin=None):
    """Run one agent in its own process group; return its exit code."""
    if _injected_runner is not None:
        return _injected_runner(command, cwd, log, timeout, stdin)
    if not REAL_RUNS_ENABLED:
        raise FleetError(DISABLED)
    with open(log, "a") as out:
        out.write(f"\n$ {command[0]} (cwd={cwd})\n")
        out.flush()
        try:
            proc = subprocess.Popen(
                command, cwd=cwd, stdout=out, stderr=subprocess.STDOUT, text=True,
                stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                start_new_session=True,
            )
        except FileNotFoundError:
            raise FleetError(f"{command[0]} is not installed")
        with _children_lock:
            _children.add(proc)
        try:
            proc.communicate(stdin, timeout=timeout)
        except subprocess.TimeoutExpired:
            stop(proc)
            out.write(f"\nfleet: stopped after {timeout}s\n")
            return 124
        finally:
            with _children_lock:
                _children.discard(proc)
    return proc.returncode


def stop(proc):
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=10)
    except ProcessLookupError:
        pass
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()


def codex(cwd, prompt, log, args, sandbox="workspace-write", output=None):
    command = [CODEX_BIN, "exec", "-s", sandbox]
    if args.codex_model:
        command += ["-m", args.codex_model]
    if output:
        command += ["-o", str(output)]
    command.append("-")
    return run_agent(command, cwd, log, args.timeout, stdin=prompt)


def claude(cwd, prompt, log, args, model=None):
    command = [CLAUDE_BIN, "-p", "--permission-mode", "acceptEdits",
               "--strict-mcp-config",
               "--allowedTools", ",".join(ALLOWED_TOOLS),
               "--disallowedTools", ",".join(DENIED_TOOLS)]
    model = model or args.claude_model
    if model:
        command += ["--model", model]
    if args.max_budget_usd:
        command += ["--max-budget-usd", str(args.max_budget_usd)]
    return run_agent(command, cwd, log, args.timeout, stdin=prompt)


def dirty(cwd):
    return git(cwd, "status", "--porcelain", "--untracked-files=all")


def changed_paths(cwd):
    """Uncommitted paths. Not parsed from porcelain: git() strips its columns."""
    return (git(cwd, "diff", "--name-only", "HEAD").splitlines()
            + git(cwd, "ls-files", "--others", "--exclude-standard").splitlines())


# --- orchestrator -----------------------------------------------------------

PLAN_PROMPT = """ACTION
Act as the ORCHESTRATOR (planner) for AgentPlane and plan wave "{wave}".

CONTEXT
- Goal from the owner: {goal}
- Base for every task branch: {base}
- Read AGENTS.md, agents/FLEET.md and docs/PROGRESS.md. Check the real state of
  task branches with git before trusting PROGRESS.md.
- Parallel Claude workers will execute your plans in separate worktrees, with no
  cluster, Docker, cloud or network services.

TASK
Pick up to {width} tasks that can be built at the same time. A task qualifies
only if all of its dependencies are merged into {base}, no owner decision blocks
it, and it changes no file another task changes. Fewer tasks is correct when the
work is sequential. Say so; do not invent tasks.

Write exactly these files and do not commit:
1. {manifest} with this shape:
   {{"wave": "{wave}", "tasks": [{{"id": "P2-T6", "branch": "phase-2/slug",
     "owns": ["internal/dir/", "path/to/file.go"], "security": true}}]}}
   "owns" lists every path the worker may change (directories end in "/").
   Never list agents/ or docs/PROGRESS.md. Shared files (go.mod, Makefile, CI,
   docs indexes) may be owned by one task at most. Reserve ADR numbers per task.
2. agents/plans/<task id>.md for each task, from agents/templates/plan.md. Every
   acceptance check must run offline. Put anything else under "Risks and open
   questions" as an owner-run follow-up.
"""


def cmd_plan(wave, args):
    git(wave.root, "rev-parse", "--verify", args.base)
    git(wave.root, "branch", wave.plan_branch, args.base)
    tree = wave.worktree(wave.plan_branch, "_plan")
    prompt = PLAN_PROMPT.format(goal=args.goal, wave=wave.name, width=args.width,
                                base=args.base, manifest=wave.manifest_path)
    code = codex(tree, prompt, wave.log("orchestrator"), args)
    if code != 0:
        raise FleetError(f"orchestrator exited {code}; see {wave.log('orchestrator')}")
    changed = changed_paths(tree)
    stray = [p for p in changed
             if p != wave.manifest_path and not p.startswith("agents/plans/")]
    if stray:
        raise FleetError(f"orchestrator wrote outside its lane in {tree}: {stray}")
    manifest = validate(json.loads((tree / wave.manifest_path).read_text()), wave.name)
    for task in manifest["tasks"]:
        if not (tree / f"agents/plans/{task['id']}.md").is_file():
            raise FleetError(f"missing plan for {task['id']}")
    git(tree, "add", "--", *changed)
    git(tree, "commit", "-m", f"docs(agents): plan wave {wave.name}")
    for task in manifest["tasks"]:
        print(f"{task['id']}  {task['branch']}  owns {task['owns']}")
    print(f"\nReview the plans in {tree}/agents/plans, then: agent_fleet.py approve {wave.name}")


def approval_tuple(wave, task, base):
    """Everything the owner approves for one task, read once from Git objects."""
    plan = git_bytes(wave.root, "show", f"{wave.plan_branch}:agents/plans/{task['id']}.md")
    return {
        "wave": wave.name,
        "task": task["id"],
        "branch": task["branch"],
        "base": git(wave.root, "rev-parse", "--verify", f"{base}^{{commit}}"),
        "manifest": fleet_state.digest(task),
        "plan": fleet_state.digest(plan),
        "owns": sorted(task["owns"]),
        "lenses": ["general", "security"] if task.get("security") else ["general"],
        "policy": POLICY_REVISION,
    }


def approve_task(wave, task, args):
    """Journal the intent, create the branch by compare-and-swap, mark approved."""
    store, tid = wave.store, task["id"]
    wanted = approval_tuple(wave, task, args.base)
    record = store.read(f"approval-{tid}")
    if record is None:
        if ref_value(wave.root, wanted["branch"]):
            raise FleetError(f"{wanted['branch']} already exists; it is not adopted")
        print(json.dumps(wanted, indent=2))
        if not args.yes and input(f"Approve {tid} exactly as above? [y/N] ").strip() != "y":
            return f"skipped {tid}"
        plan = git_bytes(wave.root, "show",
                         f"{wave.plan_branch}:agents/plans/{tid}.md").decode()
        plan = re.sub(r"(?m)^Status:.*$", "Status: PLANNED", plan, count=1)
        commit = write_commit(wave.root, wanted["base"],
                              {f"agents/plans/{tid}.md": ("100644", plan.encode())},
                              f"docs(agents): plan {tid}\n")
        record = store.write(f"approval-{tid}",
                             {"tuple": wanted, "commit": commit, "status": "intent"})
    elif record["tuple"] != wanted:
        changed = sorted(k for k in wanted if record["tuple"].get(k) != wanted[k])
        raise FleetError(f"{tid}: approval mismatch in {changed}; nothing was changed")
    if record["status"] == "approved":
        return f"{tid} already approved"
    current = ref_value(wave.root, wanted["branch"])
    if not current:
        git(wave.root, "update-ref", f"refs/heads/{wanted['branch']}", record["commit"], ZERO)
    elif current != record["commit"]:
        raise FleetError(f"{wanted['branch']} moved during approval; it is not adopted")
    store.write(f"approval-{tid}", {**record, "status": "approved"})
    return f"approved {tid}"


def cmd_approve(wave, args):
    """Owner gate: record each approval and create its task branch."""
    with wave.store.lock():
        for task in wave.manifest()["tasks"]:
            print(approve_task(wave, task, args))


# --- workers ----------------------------------------------------------------

WORK_PROMPT = """You are one of several parallel Claude WORKERS. Your task is {tid}
on branch {branch}. The owner approved agents/plans/{tid}.md. Read AGENTS.md,
CLAUDE.md and that plan, then implement it.

Fleet rules, which override the single-agent protocol:
- Change only these paths, plus agents/runs/{tid}*: {owns}
- Do NOT edit docs/PROGRESS.md; the synthesizer owns it.
- Do not push, merge, or use a cluster, Docker, cloud or network service.
- If the plan needs a path you do not own or anything above, write it under
  "Blocked" in the run report, commit that, and stop.
Finish by committing agents/runs/{tid}.md with raw check output."""

FIX_PROMPT = """You are the Claude WORKER for {tid} on branch {branch}. Codex
requested changes in {review}. Fix each blocker and major in its own commit, fix
or explicitly defer minors, rerun the affected checks, and append the raw results
to agents/runs/{tid}.md. Change only: {owns} and agents/runs/{tid}*. Do not edit
docs/PROGRESS.md, agents/plans or agents/reviews. Do not push or merge."""


def reviews(tree, tid):
    found = []
    for path in (tree / "agents/reviews").glob(f"{tid}-r*.md"):
        match = re.fullmatch(rf"{re.escape(tid)}-r(\d+)\.md", path.name)
        if match:
            found.append((int(match.group(1)), path))
    return sorted(found)


def state(wave, task, base):
    """Derive a task's state from its branch, so reruns need no state file."""
    tid = task["id"]
    approval = wave.store.read(f"approval-{tid}")
    if not approval or approval["status"] != "approved" or not ref_value(wave.root, task["branch"]):
        return "NOT_APPROVED"
    live = approval_tuple(wave, task, approval["tuple"]["base"])
    if live != approval["tuple"]:
        return "STALE_APPROVAL"
    base = approval["tuple"]["base"]
    tree = wave.worktree(task["branch"], tid)
    if dirty(tree):
        return "DIRTY"
    # Plans and reviews pass only as commits the controller recorded.
    try:
        check_history(wave.root, approval["commit"], task,
                      set(wave.store.read(f"reviews-{tid}") or []))
    except fleet_paths.PathError:
        return "OUT_OF_SCOPE"
    if not (tree / f"agents/runs/{tid}.md").is_file():
        started = git(tree, "rev-list", "--count", f"{base}..HEAD") != "1"
        return "INCOMPLETE" if started else "PLANNED"
    found = reviews(tree, tid)
    if not found:
        return "READY_FOR_REVIEW"
    latest = found[-1][1]
    reviewed_at = git(tree, "log", "-1", "--format=%H", "--", str(latest.relative_to(tree)))
    if reviewed_at != git(tree, "rev-parse", "HEAD"):
        return "READY_FOR_REVIEW"
    approved = re.search(r"(?m)^Verdict: APPROVE\s*$", latest.read_text())
    return "APPROVED" if approved else "CHANGES_REQUESTED"


def work_one(wave, task, args):
    current = state(wave, task, args.base)
    tid = task["id"]
    if current == "PLANNED":
        template = WORK_PROMPT
        review = ""
    elif current == "CHANGES_REQUESTED":
        template = FIX_PROMPT
        tree = wave.worktree(task["branch"], tid)
        review = str(reviews(tree, tid)[-1][1].relative_to(tree))
    else:
        return f"{tid}: {current}, no worker started"
    tree = wave.worktree(task["branch"], tid)
    prompt = template.format(tid=tid, branch=task["branch"], review=review,
                             owns=", ".join(task["owns"]))
    code = claude(tree, prompt, wave.log(tid), args, task.get("model"))
    return f"{tid}: worker exit {code}, now {state(wave, task, args.base)}"


# --- reviewers --------------------------------------------------------------

REVIEW_PROMPT = """ACTION
Act as an independent REVIEWER and review AgentPlane task {tid}.

CONTEXT
- Your lens: {lens}.
- Read AGENTS.md, agents/plans/{tid}.md, agents/runs/{tid}.md and
  `git diff {base}...HEAD`.
- A Claude worker wrote the code and the run report. Treat its claims as unproven.

TASK
Verify the claims against the code and run offline checks where useful. Do not
edit or create any file in the repository.

Your final message is one JSON object and nothing else, with exactly these keys:
"schema": 1, "task": "{tid}", "lens": "{name}", "reviewed_commit": "{head}",
"verdict": "APPROVE" or "CHANGES_REQUESTED", "body": your review in the shape of
agents/templates/review.md. Request changes for any blocker or major."""


def review_one(wave, task, args):
    tid = task["id"]
    current = state(wave, task, args.base)
    if current != "READY_FOR_REVIEW":
        return f"{tid}: {current}, not reviewed"
    tree = wave.worktree(task["branch"], tid)
    number = (reviews(tree, tid)[-1][0] + 1) if reviews(tree, tid) else 1
    lenses = ["general", "security"] if task.get("security") else ["general"]
    head = git(tree, "rev-parse", "HEAD")

    def one(lens):
        output = wave.home / "logs" / f"{tid}-r{number}-{lens}.md"
        output.unlink(missing_ok=True)
        prompt = REVIEW_PROMPT.format(tid=tid, lens=REVIEW_LENSES[lens], base=args.base,
                                      name=lens, head=head)
        code = codex(tree, prompt, wave.log(f"{tid}-review-{lens}"), args, output=output)
        if code != 0 or not output.is_file():
            raise FleetError(f"{tid} {lens} reviewer failed (exit {code})")
        try:
            return fleet_review.parse_review(output.read_bytes(), tid, lens, head)
        except fleet_review.ReviewError as error:
            raise FleetError(f"{tid} {lens} review rejected: {error}")

    with concurrent.futures.ThreadPoolExecutor(len(lenses)) as pool:
        results = list(pool.map(one, lenses))
    if dirty(tree) or git(tree, "rev-parse", "HEAD") != head:
        raise FleetError(f"{tid}: a reviewer changed {tree}; inspect it before continuing")

    approval = wave.store.read(f"approval-{tid}")
    digest = fleet_state.digest(approval["tuple"])
    verdict = fleet_review.combined_verdict(results, lenses)
    body = fleet_review.render(tid, number, head, digest, results, lenses)
    relative = f"agents/reviews/{tid}-r{number}.md"
    (tree / relative).parent.mkdir(parents=True, exist_ok=True)
    (tree / relative).write_text(body)
    git(tree, "add", "--", relative)
    git(tree, "commit", "-m", f"docs(agents): review {tid} r{number}")
    with wave.store.lock(f"reviews-{tid}"):
        done = wave.store.read(f"reviews-{tid}") or []
        wave.store.write(f"reviews-{tid}", done + [git(tree, "rev-parse", "HEAD")])
    return f"{tid}: {verdict} (r{number})"


def fan_out(wave, tasks, function, args):
    failed = False
    with concurrent.futures.ThreadPoolExecutor(args.jobs) as pool:
        futures = {pool.submit(function, wave, task, args): task["id"] for task in tasks}
        for future in concurrent.futures.as_completed(futures):
            try:
                print(future.result(), flush=True)
            except FleetError as error:
                failed = True
                print(f"{futures[future]}: FAILED: {error}", flush=True)
    if failed:
        raise FleetError("one or more agents failed")


def selected(wave, args):
    tasks = wave.manifest()["tasks"]
    wanted = getattr(args, "task", None)
    if wanted:
        tasks = [t for t in tasks if t["id"] in wanted]
        if len(tasks) != len(set(wanted)):
            raise FleetError("unknown task id")
    # Worktrees are created serially: concurrent `git worktree add` can race.
    for task in tasks:
        state(wave, task, args.base)
    return tasks


def cmd_work(wave, args):
    fan_out(wave, selected(wave, args), work_one, args)


def cmd_review(wave, args):
    fan_out(wave, selected(wave, args), review_one, args)


def cmd_run(wave, args):
    """Work, then review, then fix, for at most --rounds review rounds."""
    tasks = selected(wave, args)
    for round_number in range(1, args.rounds + 1):
        print(f"--- round {round_number}: workers")
        fan_out(wave, tasks, work_one, args)
        print(f"--- round {round_number}: reviewers")
        fan_out(wave, tasks, review_one, args)
        if all(state(wave, t, args.base) == "APPROVED" for t in tasks):
            break
    cmd_status(wave, args)


def cmd_status(wave, args):
    for task in wave.manifest()["tasks"]:
        print(f"{task['id']:<10} {state(wave, task, args.base):<18} {task['branch']}")


# --- synthesizer ------------------------------------------------------------

SYNTH_PROMPT = """ACTION
Act as the SYNTHESIZER and combine the results of AgentPlane wave {wave}.

CONTEXT
Task states:
{states}

Trial merge and checks:
{merge}

Read each task's plan, run report and latest review with `git show <branch>:<path>`.

TASK
Edit only these two files and do not commit:
1. {report}: per task, verdict and open findings; conflicts and cross-task
   inconsistencies (contracts, duplicated code, clashing ADR numbers, config);
   recommended merge order; owner-run checks still outstanding; what belongs in
   the next wave.
2. docs/PROGRESS.md: record these tasks' statuses. Do not mark anything MERGED
   and do not declare the phase done.
"""


def trial_merge(wave, tasks, args):
    """Merge approved branches in a detached scratch worktree and run checks."""
    tree = wave.home / "_merge"
    if tree.exists():
        git(wave.root, "worktree", "remove", "--force", str(tree))
    git(wave.root, "worktree", "add", "--detach", str(tree), args.base)
    lines = []
    for task in tasks:
        merge = subprocess.run(["git", "merge", "--no-ff", "--no-edit", task["branch"]],
                               cwd=tree, capture_output=True, text=True)
        if merge.returncode != 0:
            conflicts = git(tree, "diff", "--name-only", "--diff-filter=U")
            lines.append(f"{task['id']}: CONFLICT in {conflicts or merge.stderr.strip()}")
            git(tree, "merge", "--abort", check=False)
        else:
            lines.append(f"{task['id']}: merged cleanly")
    if tasks and args.check:
        log = wave.log("merge-checks")
        code = run_agent(["sh", "-c", args.check], tree, log, args.timeout)
        tail = "\n".join(log.read_text().splitlines()[-40:])
        lines.append(f"`{args.check}` exit {code}\n{tail}")
    return "\n".join(lines) or "no approved branches to merge"


def cmd_synthesize(wave, args):
    tasks = wave.manifest()["tasks"]
    states = {t["id"]: state(wave, t, args.base) for t in tasks}
    merge = trial_merge(wave, [t for t in tasks if states[t["id"]] == "APPROVED"], args)
    print(merge)
    if not git(wave.root, "rev-parse", "--verify", "-q",
               f"refs/heads/{wave.synthesis_branch}", check=False):
        git(wave.root, "branch", wave.synthesis_branch, args.base)
    tree = wave.worktree(wave.synthesis_branch, "_synthesis")
    report = f"agents/reviews/{wave.name}-synthesis.md"
    listing = "\n".join(f"- {t['id']} ({t['branch']}): {states[t['id']]}" for t in tasks)
    prompt = SYNTH_PROMPT.format(wave=wave.name, report=report, states=listing, merge=merge)
    code = codex(tree, prompt, wave.log("synthesizer"), args)
    changed = changed_paths(tree)
    if code != 0 or report not in changed:
        raise FleetError(f"synthesizer failed (exit {code}); see {wave.log('synthesizer')}")
    stray = [p for p in changed if p not in (report, "docs/PROGRESS.md")]
    if stray:
        raise FleetError(f"synthesizer wrote outside its lane in {tree}: {stray}")
    git(tree, "add", "--", *changed)
    git(tree, "commit", "-m", f"docs(agents): synthesize wave {wave.name}")
    print(f"report: {tree / report}")


def main(argv=None, runner=None):
    global _injected_runner
    _injected_runner = runner
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=["plan", "approve", "work", "review",
                                            "run", "status", "synthesize"])
    parser.add_argument("wave")
    parser.add_argument("--goal", help="plan: what the owner wants from this wave")
    parser.add_argument("--base", default="origin/main")
    parser.add_argument("--width", type=int, default=3, help="plan: maximum tasks")
    parser.add_argument("--jobs", type=int, default=3, help="agents at once")
    parser.add_argument("--task", action="append", help="limit to a task id (repeatable)")
    parser.add_argument("--rounds", type=int, default=3, help="run: maximum review rounds")
    parser.add_argument("--timeout", type=int, default=3600, help="seconds per agent")
    parser.add_argument("--claude-model")
    parser.add_argument("--codex-model")
    parser.add_argument("--max-budget-usd", type=float, help="per Claude worker run")
    parser.add_argument("--check", default="make fmt-check lint test",
                        help="synthesize: command run on the trial merge")
    parser.add_argument("--yes", action="store_true", help="approve without prompting")
    args = parser.parse_args(argv)
    if args.command == "plan" and not args.goal:
        parser.error("plan needs --goal")
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    try:
        if args.command not in ("approve", "status") and runner is None and not REAL_RUNS_ENABLED:
            raise FleetError(DISABLED)
        root = Path(git(Path.cwd(), "rev-parse", "--show-toplevel")).resolve()
        wave = Wave(root, args.wave)
        globals()[f"cmd_{args.command}"](wave, args)
    except (FleetError, json.JSONDecodeError) as error:
        print(f"fleet: {error}", file=sys.stderr)
        return 1
    finally:
        with _children_lock:
            leftover = list(_children)
        for proc in leftover:
            stop(proc)
    return 0


if __name__ == "__main__":
    sys.exit(main())
