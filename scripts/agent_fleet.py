#!/usr/bin/env python3
"""Run a wave of independent AgentPlane tasks with parallel agents.

The controller owns approvals, reviews and publishing. Every agent role and
trial check runs in an isolated backend that receives data and returns data.
No real backend exists yet, and real execution is disabled. This script never
pushes, merges into main, or opens PRs. See agents/FLEET.md.
"""

import argparse
import concurrent.futures
import contextlib
import dataclasses
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "lib"))
import fleet_paths  # noqa: E402
import fleet_process  # noqa: E402
import fleet_retry  # noqa: E402
import fleet_review  # noqa: E402
import fleet_sandbox  # noqa: E402
import fleet_state  # noqa: E402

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
EXECUTING = ("plan", "work", "review", "run", "synthesize")
POLICY_REVISION = "p2-t11-2"  # 2: approvals seal an attempt limit
ZERO = "0" * 40
MAX_MESSAGE = 4096
LINEAGE_WAIT_SECONDS = 30  # holders only read records and write a few


class FleetError(Exception):
    pass


# --- git plumbing (no worktrees, hooks or filters) --------------------------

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
            oid = data if mode == "160000" else git_bytes(
                root, "hash-object", "-w", "--no-filters", "--stdin", stdin=data).strip()
            lines += mode.encode() + b" " + oid + b"\t" + path.encode() + b"\0"
        git_bytes(root, "update-index", "-z", "--index-info", stdin=lines, env=env)
        tree = git_bytes(root, "write-tree", env=env).decode().strip()
    return git_bytes(root, "commit-tree", tree, "-p", parent,
                     stdin=message.encode()).decode().strip()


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


# --- wave and manifest ------------------------------------------------------

def wave_names(fleet):
    """Directory entries, spelled exactly; a filesystem may ignore letter case."""
    return os.listdir(fleet) if fleet.is_dir() else []


class Wave:
    def __init__(self, root, name, backend=None):
        if not re.fullmatch(r"[A-Za-z0-9-]+", name):
            raise FleetError("wave name may contain only letters, digits and '-'")
        self.root = root
        self.name = name
        self.backend = backend
        self.home = root.parent / f"{root.name}-fleet" / name
        if any(other.lower() == name.lower() and other != name
               for other in wave_names(self.home.parent)):
            raise FleetError(f"wave {name!r} differs only in letter case from an "
                             "existing wave")
        self.plan_branch = f"agents/{name}-plan"
        self.synthesis_branch = f"agents/{name}-synthesis"
        self.manifest_path = f"agents/waves/{name}.json"
        self.supervisor = None  # set for commands that execute

    @property
    def store(self):
        store = fleet_state.Store(self.home / "state")
        if self.supervisor:  # so that no lock wait outlasts a cancellation
            store.check = self.supervisor.check
        return store

    def snapshot(self):
        """Resolve the plan branch once; everything read later is immutable."""
        commit = git(self.root, "rev-parse", "--verify",
                     f"refs/heads/{self.plan_branch}^{{commit}}")
        text = git(self.root, "show", f"{commit}:{self.manifest_path}")
        return Snapshot(self.root, commit, validate(json.loads(text), self.name))

    def manifest(self):
        return self.snapshot().manifest


@dataclasses.dataclass(frozen=True)
class Snapshot:
    root: Path
    commit: str
    manifest: dict

    def task(self, tid):
        return next((t for t in self.manifest["tasks"] if t["id"] == tid), None)

    def plan(self, tid):
        return git_bytes(self.root, "show", f"{self.commit}:agents/plans/{tid}.md")


def validate(manifest, name):
    if not isinstance(manifest, dict) or manifest.get("wave") != name:
        raise FleetError(f"manifest is not for wave {name!r}")
    tasks = manifest.get("tasks") or []
    if not tasks:
        raise FleetError("manifest has no tasks")
    for key in ("id", "branch"):
        values = [t.get(key) for t in tasks]
        if len(set(values)) != len(values):
            raise FleetError(f"duplicate task {key}")
    owned = []
    if "attempt_limit" in manifest or any("attempt_limit" in t for t in tasks):
        raise FleetError("a manifest cannot set attempt_limit; only the owner seals it")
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


# --- isolated execution -----------------------------------------------------

def make_spec(role, task, prompt, files, git_state, lens="", inputs=(), command=""):
    return fleet_sandbox.RunSpec(secrets.token_hex(16), role, task, lens, prompt,
                                 dict(files), git_state, inputs, command)


def input_digest(spec):
    return fleet_state.digest([
        spec.prompt, spec.command,
        sorted([path, mode, fleet_state.digest(data)]
               for path, (mode, data) in spec.files.items()),
        [[name, commit] for name, commit, _ in spec.inputs]])


def reserve(wave, limit, *specs):
    """Charge every spec one attempt before any of them reaches the backend."""
    wave.supervisor.check()
    with lineage_lock(wave):
        claim(wave, limit, *specs)


def claim(wave, limit, *specs):
    """Validate lineage, charge and record the executions. Needs the lineage lock."""
    tasks = sorted({s.task for s in specs if s.task})
    planner = specs[0].role == "planner"
    if not tasks and not planner:  # a wave role repeats every task
        tasks = [t["id"] for t in wave.manifest()["tasks"]]
    linked = linked_waves(wave)
    lineage(wave, tasks, linked)
    if planner:  # again: it may have been used up since
        check_planner(wave, wave.store.read("plan-intent")["goal"], linked)
    wave.supervisor.check()  # the last point where cancelling costs nothing
    fleet_retry.reserve(wave.store, [
        (fleet_retry.counter(s.role, s.task, s.lens), s.execution_id, input_digest(s))
        for s in specs], limit)
    try:  # visible to other waves before the lock is released
        for spec in specs:
            wave.supervisor.register(spec)
    except BaseException:
        for spec in specs:
            wave.supervisor.abandon(spec)
        raise


def execute(wave, spec):
    """Run one reserved role; return (exit code, frozen export or None)."""
    return wave.supervisor.run(wave.backend, spec)


def wave_limit(wave):
    return fleet_retry.load(wave.store, POLICY_REVISION)["attempt_limit"]


# --- owner intent and renewal ----------------------------------------------

def linked_waves(wave, args=None):
    """The earlier waves the owner has linked this one to, directly or not."""
    link = wave.store.read("renewal")
    if getattr(args, "renews", None):
        if link and link["wave"] != args.renews:
            raise FleetError(f"this wave already renews {link['wave']!r}")
        link = link or {"wave": args.renews, "reason": args.reason}
    found = set()
    while link and link["wave"] not in found:
        state = wave.home.parent / link["wave"] / "state"
        if link["wave"] == wave.name and found:
            raise FleetError(f"renewing this way would make {wave.name!r} its own "
                             "predecessor")
        # An exact name, so that one wave cannot appear in the graph under two.
        if (link["wave"] == wave.name or link["wave"] not in wave_names(wave.home.parent)
                or not re.fullmatch(r"[A-Za-z0-9-]+", link["wave"])
                or not (state / "intent.json").is_file()):
            raise FleetError(f"--renews {link['wave']!r} is not an earlier wave")
        found.add(link["wave"])
        link = fleet_state.Store(state).read("renewal")
    return found


def other_waves(wave):
    for state in sorted(wave.home.parent.glob("*/state")):
        if state.parent.name != wave.name and (state / "intent.json").is_file():
            yield state.parent.name, fleet_state.Store(state)


def record_renewal(wave, args):
    """Persist the link. The caller holds the lineage lock since linked_waves()."""
    if getattr(args, "renews", None) and not wave.store.read("renewal"):
        prior = fleet_state.Store(wave.home.parent / args.renews / "state")
        with fleet_state.transaction(wave.store):
            wave.store.write("renewal", {
                "wave": args.renews, "reason": args.reason,
                "intent": fleet_state.digest(prior.read("intent"))})


@contextlib.contextmanager
def lineage_lock(wave):
    """One lock across all waves, around lineage checks, links and reservations.

    The wait ends on cancellation or after a bound; nothing is written first.
    """
    check = wave.supervisor.check if wave.supervisor else None
    try:
        with fleet_state.Store(wave.home.parent).lock("lineage", LINEAGE_WAIT_SECONDS, check):
            if check:
                check()  # before anything is read or written under the lock
            yield
    except fleet_state.Busy as error:
        raise FleetError(str(error))


def check_collected(wave, tasks, linked, goal=None):
    """Refuse to repeat work while another wave may still be running it.

    A linked wave blocks on any uncollected execution. Another wave blocks on one
    for these tasks, or on a wave role if it approved one of them or planned the
    same goal. Nothing here clears a record.
    """
    goal = goal or (wave.store.read("plan-intent") or {}).get("goal")
    for state in sorted(wave.home.parent.glob("*/state")):
        name = state.parent.name
        if name == wave.name:
            continue
        store = fleet_state.Store(state)
        related = (any(store.read(f"approval-{tid}") for tid in tasks)
                   or goal is not None
                   and goal == (store.read("plan-intent") or {}).get("goal"))
        for execution in store.names("execution-"):
            record = store.read(execution)
            if record["status"] != "collected" and (
                    name in linked or record["task"] in tasks
                    or record["task"] == "" and related):
                raise FleetError(f"wave {name!r} has an execution not proved over "
                                 f"({execution}); inspect it before continuing")


def lineage(wave, tasks, linked, goal=None):
    """Refuse to repeat another wave's work unless its records allow it.

    First, nothing it may still be running. Then, exhausted work needs the
    owner's link.

    A task's own counters follow it. The trial check and synthesizer counters of
    a wave follow every task that wave approved.
    """
    check_collected(wave, tasks, linked, goal)
    wave_roles = [fleet_retry.counter("check"), fleet_retry.counter("synthesizer")]
    for name, store in other_waves(wave):
        if name in linked:
            continue
        shared = [tid for tid in tasks if store.read(f"approval-{tid}")]
        spent = [tid for tid in tasks if fleet_retry.exhausted(store, [
            fleet_retry.counter("worker", tid),
            *(fleet_retry.counter("reviewer", tid, lens) for lens in REVIEW_LENSES)])]
        if shared and fleet_retry.exhausted(store, wave_roles):
            spent += shared
        if spent:
            raise FleetError(f"{spent[0]} is in wave {name!r}, which exhausted its attempts; "
                             f"continuing needs --renews {name} --reason")


def check_planner(wave, goal, linked):
    """An exhausted planner goal returns only in a linked wave."""
    for name, store in other_waves(wave):
        intent = store.read("plan-intent")
        if (intent and intent["goal"] == goal and name not in linked
                and fleet_retry.exhausted(store, [fleet_retry.counter("planner")])):
            raise FleetError(f"wave {name!r} exhausted its planner attempts for this goal; "
                             f"planning it again needs --renews {name} --reason")


def check_new_branch(wave, task, linked):
    for name in sorted(linked):
        state = wave.home.parent / name / "state"
        approval = fleet_state.Store(state).read(f"approval-{task['id']}")
        if approval and approval["tuple"]["branch"] == task["branch"]:
            raise FleetError(f"{task['id']}: a renewal needs a branch name that "
                             f"{name!r} did not use")


def staged(branch, head, files):
    return fleet_sandbox.GitState(head=head, refs=((f"refs/heads/{branch}", head),),
                                  index=fleet_paths.index_of(files))


# --- planner and owner approval ---------------------------------------------

PLAN_PROMPT = """ACTION
Act as the ORCHESTRATOR (planner) for AgentPlane and plan wave "{wave}".

CONTEXT
- Goal from the owner: {goal}
- Base for every task branch: {base}
- Read AGENTS.md, agents/FLEET.md and docs/PROGRESS.md.
- You are in a private copy of the repository with no network. Parallel workers
  will execute your plans in their own copies.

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
    base = git(wave.root, "rev-parse", "--verify", f"{args.base}^{{commit}}")
    if ref_value(wave.root, wave.plan_branch):
        raise FleetError(f"{wave.plan_branch} already exists")
    wanted = {"base": base, "goal": args.goal, "width": args.width}
    files = read_tree(wave.root, base)
    state = staged(wave.plan_branch, base, files)
    prompt = PLAN_PROMPT.format(goal=args.goal, wave=wave.name, width=args.width,
                                base=base, manifest=wave.manifest_path)
    spec = make_spec("planner", "", prompt, files, state)
    # One hold from the first check to the durable claim, so no related wave can
    # act in between. Nothing is written if a check refuses.
    with lineage_lock(wave):
        linked = linked_waves(wave, args)
        lineage(wave, [], linked, args.goal)
        check_planner(wave, args.goal, linked)
        limit = fleet_retry.seal(wave.store, wave.name, POLICY_REVISION,
                                 args.attempt_limit)["attempt_limit"]
        with fleet_state.transaction(wave.store):
            sealed = wave.store.read("plan-intent")
            if sealed is None:
                wave.store.write("plan-intent", wanted)
            elif sealed != wanted:
                changed = sorted(k for k in wanted if sealed.get(k) != wanted[k])
                raise FleetError(f"planning intent is sealed and differs in {changed}; "
                                 "use a new wave")
        record_renewal(wave, args)
        claim(wave, limit, spec)
    print(f"attempt limit {limit} sealed for wave {wave.name}")
    code, export = execute(wave, spec)  # job slot and preflight are outside the lock
    if code != 0:
        raise FleetError(f"planner exited {code}")
    changed = fleet_paths.check_role_export(
        files, state, export,
        lambda p: p == wave.manifest_path or p.startswith("agents/plans/"))
    if wave.manifest_path not in export.files:
        raise FleetError("planner wrote no manifest")
    manifest = validate(json.loads(export.files[wave.manifest_path][1]), wave.name)
    plans = {f"agents/plans/{t['id']}.md" for t in manifest["tasks"]}
    if set(changed) != plans | {wave.manifest_path}:
        raise FleetError("planner output must be the manifest and exactly its task plans")
    commit = write_commit(wave.root, base, {p: export.files[p] for p in changed},
                          f"docs(agents): plan wave {wave.name}\n")
    wave.supervisor.check()  # the cutoff: never publish after cancellation
    git(wave.root, "update-ref", f"refs/heads/{wave.plan_branch}", commit, ZERO)
    for task in manifest["tasks"]:
        print(f"{task['id']}  {task['branch']}  owns {task['owns']}")
    print(f"\nRead the plans with git show {wave.plan_branch}:agents/plans/<id>.md, then: "
          f"agent_fleet.py approve {wave.name}")


def approval_tuple(wave, manifest, task, base, plan):
    """Everything the owner approves for one task; `plan` is the plan file's bytes."""
    intent = fleet_retry.load(wave.store, POLICY_REVISION)
    return {
        "wave": wave.name,
        "task": task["id"],
        "branch": task["branch"],
        "base": git(wave.root, "rev-parse", "--verify", f"{base}^{{commit}}"),
        "manifest": fleet_state.digest(manifest),  # whole wave, canonical
        "plan": fleet_state.digest(plan),
        "owns": sorted(task["owns"]),
        "lenses": ["general", "security"] if task.get("security") else ["general"],
        "policy": POLICY_REVISION,
        "attempt_limit": intent["attempt_limit"],
        "intent": fleet_state.digest([intent, wave.store.read("plan-intent")]),
    }


def approve_task(wave, snapshot, task, args):
    """Journal the intent, create the branch by compare-and-swap, mark approved."""
    store, tid = wave.store, task["id"]
    plan = snapshot.plan(tid)  # the same bytes are hashed and committed
    wanted = approval_tuple(wave, snapshot.manifest, task, args.base, plan)
    record = store.read(f"approval-{tid}")
    if record is None:
        if ref_value(wave.root, wanted["branch"]):
            raise FleetError(f"{wanted['branch']} already exists; it is not adopted")
        print(json.dumps(wanted, indent=2))
        if not args.yes and input(f"Approve {tid} exactly as above? [y/N] ").strip() != "y":
            return f"skipped {tid}"
        planned = re.sub(rb"(?m)^Status:[^\r\n]*", b"Status: PLANNED", plan, count=1)
        commit = write_commit(wave.root, wanted["base"],
                              {f"agents/plans/{tid}.md": ("100644", planned)},
                              f"docs(agents): plan {tid}\n")
        record = store.write(f"approval-{tid}",
                             {"tuple": wanted, "commit": commit, "status": "intent"})
    elif record["tuple"] != wanted:
        changed = sorted(k for k in wanted if record["tuple"].get(k) != wanted[k])
        raise FleetError(f"{tid}: approval mismatch in {changed}; nothing was changed")
    if record["status"] == "approved":
        return f"{tid} already approved"
    with fleet_state.transaction(store):
        current = ref_value(wave.root, wanted["branch"])
        if not current:
            git(wave.root, "update-ref", f"refs/heads/{wanted['branch']}", record["commit"],
                ZERO)
        elif current != record["commit"]:
            raise FleetError(f"{wanted['branch']} moved during approval; it is not adopted")
        store.write(f"task-{tid}", {"tip": record["commit"], "state": "PLANNED", "reviews": 0,
                                    "note": ""})
        store.write(f"approval-{tid}", {**record, "status": "approved"})
    return f"approved {tid}"


def cmd_approve(wave, args):
    """Owner gate: record each approval and create its task branch."""
    with wave.store.lock():
        snapshot = wave.snapshot()
        with lineage_lock(wave):  # no link can appear between the check and the write
            linked = linked_waves(wave, args)
            lineage(wave, [t["id"] for t in snapshot.manifest["tasks"]], linked)
            for task in snapshot.manifest["tasks"]:
                if not wave.store.read(f"approval-{task['id']}"):
                    check_new_branch(wave, task, linked)
            fleet_retry.seal(wave.store, wave.name, POLICY_REVISION,
                             getattr(args, "attempt_limit", None))
            record_renewal(wave, args)
        for task in snapshot.manifest["tasks"]:
            print(approve_task(wave, snapshot, task, args))


# --- task state -------------------------------------------------------------

def load_task(wave, task):
    """Return (state, approval, record). Only controller records grant anything."""
    tid = task["id"]
    approval = wave.store.read(f"approval-{tid}")
    if not approval or approval["status"] != "approved":
        return "NOT_APPROVED", None, None
    record, tip = fleet_state.reconcile(wave.store, f"task-{tid}",
                                        lambda: ref_value(wave.root, task["branch"]))
    if wave.supervisor and wave.supervisor.unresolved(tid):
        return "UNKNOWN", approval, record
    snapshot = wave.snapshot()
    try:  # without a sealed policy nothing is current
        current = snapshot.task(tid) == task and approval_tuple(
            wave, snapshot.manifest, task, approval["tuple"]["base"],
            snapshot.plan(tid)) == approval["tuple"]
    except fleet_retry.Refused:
        current = False
    if not current:
        return "STALE_APPROVAL", approval, record
    if tip != record["tip"]:
        return "MOVED", approval, record
    return record["state"], approval, record


DONE = ("APPROVED",)


def state_of(wave, task):
    return load_task(wave, task)[0]


PENDING = ("PLANNED", "CHANGES_REQUESTED", "READY_FOR_REVIEW")


def pending_counters(task, state, approval):
    """The counters the next action on a task in this state would charge."""
    if state == "READY_FOR_REVIEW":
        return [fleet_retry.counter("reviewer", task["id"], lens)
                for lens in approval["tuple"]["lenses"]]
    return [fleet_retry.counter("worker", task["id"])] if state in PENDING else []


def schedulable(wave, task):
    """load_task, but a pending action with no allowance shows RETRY_EXHAUSTED.

    Publication rechecks use load_task: the last reserved attempt may publish.
    """
    state, approval, record = load_task(wave, task)
    if state in PENDING:
        limit = approval["tuple"]["attempt_limit"]
        if not all(fleet_retry.remaining(wave.store, name, limit)
                   for name in pending_counters(task, state, approval)):
            state = "RETRY_EXHAUSTED"
    return state, approval, record


def permitted(wave, task):
    try:
        lineage(wave, [task["id"]], linked_waves(wave))
    except FleetError:
        return False
    return True


def publish(wave, task, record, commit, **changes):
    """Advance the task branch from the recorded tip and record the result."""
    def move():
        if commit != record["tip"]:
            git(wave.root, "update-ref", f"refs/heads/{task['branch']}", commit, record["tip"])

    fleet_state.advance(wave.store, f"task-{task['id']}", record,
                        {**record, "tip": commit, **changes}, move, wave.supervisor.check)


def note(wave, tid, record, **changes):
    with fleet_state.transaction(wave.store):
        wave.store.write(f"task-{tid}", {**record, **changes})


# --- workers ----------------------------------------------------------------

WORK_PROMPT = """You are one of several parallel Claude WORKERS. Your task is {tid}
on branch {branch}, in a private copy of the repository. The owner approved
agents/plans/{tid}.md. Read AGENTS.md, CLAUDE.md and that plan, then implement it.

Fleet rules, which override the single-agent protocol:
- Change only these paths, plus agents/runs/{tid}*: {owns}
- Do NOT edit docs/PROGRESS.md; the synthesizer owns it.
- You have no cluster, Docker, cloud or network. Leave nothing uncommitted.
- If the plan needs a path you do not own or anything above, write it under
  "Blocked" in the run report, commit that, and stop.
Finish by committing agents/runs/{tid}.md with raw check output."""

FIX_PROMPT = """You are the Claude WORKER for {tid} on branch {branch}. Codex
requested changes in {review}. Fix each blocker and major in its own commit, fix
or explicitly defer minors, rerun the affected checks, and append the raw results
to agents/runs/{tid}.md. Change only: {owns} and agents/runs/{tid}*. Do not edit
docs/PROGRESS.md, agents/plans or agents/reviews. Leave nothing uncommitted."""


def work_one(wave, task, args):
    tid = task["id"]
    current, approval, record = schedulable(wave, task)
    if current not in ("PLANNED", "CHANGES_REQUESTED"):
        return f"{tid}: {current}, no worker started", current in ("READY_FOR_REVIEW",) + DONE
    template = WORK_PROMPT if current == "PLANNED" else FIX_PROMPT
    prompt = template.format(tid=tid, branch=task["branch"], owns=", ".join(task["owns"]),
                             review=f"agents/reviews/{tid}-r{record['reviews']}.md")
    files = read_tree(wave.root, record["tip"])
    git_state = staged(task["branch"], record["tip"], files)
    spec = make_spec("worker", tid, prompt, files, git_state)
    reserve(wave, approval["tuple"]["attempt_limit"], spec)
    code, export = execute(wave, spec)
    if code != 0:
        note(wave, tid, record, note=f"last worker exit {code}")
        return f"{tid}: worker exit {code}, nothing imported", False
    try:
        result = fleet_paths.check_worker_export(
            files, git_state, export,
            lambda p: fleet_paths.allowed(p, task["owns"], tid))
    except fleet_paths.PathError as error:
        note(wave, tid, record, state="OUT_OF_SCOPE", note=str(error))
        return f"{tid}: OUT_OF_SCOPE: {error}", False
    wave.supervisor.check()  # never import after cancellation
    tip = record["tip"]
    for commit in export.commits:
        message = commit.message.replace("\0", "")[:MAX_MESSAGE]
        tip = write_commit(wave.root, tip, commit.tree, message, replace=True)
    complete = export.commits and f"agents/runs/{tid}.md" in result
    state = "READY_FOR_REVIEW" if complete else "INCOMPLETE"
    publish(wave, task, record, tip, state=state, note="")
    return f"{tid}: worker exit 0, now {state}", bool(complete)


# --- reviewers --------------------------------------------------------------

REVIEW_PROMPT = """ACTION
Act as an independent REVIEWER and review AgentPlane task {tid}.

CONTEXT
- Your lens: {lens}.
- Read AGENTS.md, agents/plans/{tid}.md, agents/runs/{tid}.md and compare the
  files with the approved base {base}.
- A Claude worker wrote the code and the run report. Treat its claims as unproven.

TASK
Verify the claims against the code and run offline checks where useful. Do not
edit, create or commit any file.

Your final message is one JSON object and nothing else, with exactly these keys:
"schema": 1, "task": "{tid}", "lens": "{name}", "reviewed_commit": "{head}",
"verdict": "APPROVE" or "CHANGES_REQUESTED", "body": your review in the shape of
agents/templates/review.md. Request changes for any blocker or major."""


def review_one(wave, task, args):
    tid = task["id"]
    current, approval, record = schedulable(wave, task)
    if current != "READY_FOR_REVIEW":
        return f"{tid}: {current}, not reviewed", current in ("CHANGES_REQUESTED",) + DONE
    head = record["tip"]
    files = read_tree(wave.root, head)
    lenses = approval["tuple"]["lenses"]

    git_state = staged(task["branch"], head, files)
    specs = {lens: make_spec(
        "reviewer", tid, REVIEW_PROMPT.format(
            tid=tid, lens=REVIEW_LENSES[lens], name=lens, head=head,
            base=approval["tuple"]["base"]), files, git_state, lens=lens)
        for lens in lenses}
    reserve(wave, approval["tuple"]["attempt_limit"], *specs.values())  # all lenses or none

    def one(lens):
        code, export = execute(wave, specs[lens])
        if code != 0:
            raise FleetError(f"{tid} {lens} reviewer failed (exit {code})")
        try:
            fleet_paths.check_role_export(files, git_state, export, lambda p: False)
            return fleet_review.parse_review(export.response, tid, lens, head)
        except (fleet_paths.PathError, fleet_review.ReviewError) as error:
            raise FleetError(f"{tid} {lens} review rejected: {error}")

    with concurrent.futures.ThreadPoolExecutor(len(lenses)) as pool:
        results = list(pool.map(one, lenses))
    wave.supervisor.check()
    if state_of(wave, task) != current:  # approval or branch changed during the review
        raise FleetError(f"{tid}: inputs changed during review; nothing was published")
    number = record["reviews"] + 1
    verdict = fleet_review.combined_verdict(results, lenses)
    body = fleet_review.render(tid, number, head, fleet_state.digest(approval["tuple"]),
                               results, lenses)
    commit = write_commit(wave.root, head,
                          {f"agents/reviews/{tid}-r{number}.md": ("100644", body.encode())},
                          f"docs(agents): review {tid} r{number}\n")
    state = "APPROVED" if verdict == "APPROVE" else "CHANGES_REQUESTED"
    publish(wave, task, record, commit, state=state, reviews=number, reviewed=head)
    return f"{tid}: {verdict} (r{number})", True


def record_failure(wave, tid, text):
    """Keep why a task failed; it changes no state and grants nothing."""
    record = wave.store.read(f"task-{tid}")
    if record:
        try:
            note(wave, tid, record, note=text[:500])
        except (fleet_state.Busy, fleet_process.Cancelled):
            pass  # a note grants nothing; do not wait or fail for it


def fan_out(wave, tasks, function, args):
    """Run one function per task; return False if any of them did not succeed."""
    succeeded = True
    with concurrent.futures.ThreadPoolExecutor(max(1, len(tasks))) as pool:
        pending = {pool.submit(function, wave, task, args): task["id"] for task in tasks}
        while pending:
            # A bounded wait keeps the main thread able to handle signals.
            done, _ = concurrent.futures.wait(pending, timeout=0.1)
            for future in done:
                tid = pending.pop(future)
                try:
                    message, ok = future.result()
                    print(message, flush=True)
                    succeeded = succeeded and ok
                except fleet_process.Cancelled:
                    succeeded = False
                    record_failure(wave, tid, "cancelled")
                    print(f"{tid}: cancelled", flush=True)
                except (FleetError, fleet_sandbox.Unavailable, fleet_process.Failed,
                        fleet_retry.Refused, fleet_state.Busy) as error:
                    succeeded = False
                    record_failure(wave, tid, str(error))
                    print(f"{tid}: FAILED: {error}", flush=True)
    wave.supervisor.check()
    return succeeded


def selected(wave, args):
    tasks = wave.manifest()["tasks"]
    wanted = getattr(args, "task", None)
    if wanted:
        tasks = [t for t in tasks if t["id"] in wanted]
        if len(tasks) != len(set(wanted)):
            raise FleetError("unknown task id")
    return tasks


def cmd_work(wave, args):
    if not fan_out(wave, selected(wave, args), work_one, args):
        raise FleetError("one or more workers did not succeed")


def cmd_review(wave, args):
    if not fan_out(wave, selected(wave, args), review_one, args):
        raise FleetError("one or more reviews did not succeed")


def cmd_run(wave, args):
    """Work, then review, then fix, for at most --rounds review rounds."""
    tasks = selected(wave, args)
    failed = False  # sticky: a later success does not erase this run's failure
    for round_number in range(1, args.rounds + 1):
        print(f"--- round {round_number}: workers")
        failed |= not fan_out(wave, tasks, work_one, args)
        print(f"--- round {round_number}: reviewers")
        failed |= not fan_out(wave, tasks, review_one, args)
        if not any(schedulable(wave, t)[0] in PENDING and permitted(wave, t)
                   for t in tasks):
            break  # all approved, or nothing left that may run
    cmd_status(wave, args)
    unresolved = [t["id"] for t in tasks if state_of(wave, t) not in DONE]
    if unresolved:
        raise FleetError(f"unresolved after {args.rounds} rounds: {', '.join(unresolved)}")
    if failed:
        raise FleetError("a worker or reviewer failed during this run")


def cmd_status(wave, args):
    for task in wave.manifest()["tasks"]:
        state, _, record = schedulable(wave, task)
        note_text = f"  ({record['note']})" if record and record["note"] else ""
        print(f"{task['id']:<10} {state:<18} {task['branch']}{note_text}")


# --- synthesizer ------------------------------------------------------------

SYNTH_PROMPT = """ACTION
Act as the SYNTHESIZER and combine the results of AgentPlane wave {wave}.

CONTEXT
Task states:
{states}

Trial merge and checks:
{merge}

The plans, run reports and latest reviews of approved tasks are in your copy.
The source changes are not: compare them in these read-only input snapshots, a
reviewed tip and the base it was approved against for each task.
{inputs}

TASK
Edit only these two files and do not commit:
1. {report}: per task, verdict and open findings; conflicts and cross-task
   inconsistencies (contracts, duplicated code, clashing ADR numbers, config);
   recommended merge order; owner-run checks still outstanding; what belongs in
   the next wave.
2. docs/PROGRESS.md: record these tasks' statuses. Do not mark anything MERGED
   and do not declare the phase done.
"""


def trial_merge(wave, args, base, approved):
    """Merge the approved commits and run --check inside an isolated runtime."""
    if not approved:
        return "no approved branches to merge"
    inputs = tuple((tid, commit, read_tree(wave.root, commit)) for tid, commit in approved)
    files = read_tree(wave.root, base)
    spec = make_spec("check", "", "", files, staged("integration", base, files),
                     inputs=inputs, command=args.check)
    reserve(wave, wave_limit(wave), spec)
    code, export = execute(wave, spec)
    output = export.response.decode("utf-8", "replace")[-20000:] if export else "timed out"
    if code != 0:
        raise FleetError(f"trial merge or check failed (exit {code}):\n{output}")
    return f"{output}\n`{args.check}` exit {code}"


def cmd_synthesize(wave, args):
    base = git(wave.root, "rev-parse", "--verify", f"{args.base}^{{commit}}")
    limit = wave_limit(wave)
    tasks = wave.manifest()["tasks"]
    loaded = {t["id"]: load_task(wave, t) for t in tasks}
    approved = [(tid, record["tip"]) for tid, (state, _, record) in loaded.items()
                if state == "APPROVED"]
    record, previous = fleet_state.reconcile(
        wave.store, "synthesis", lambda: ref_value(wave.root, wave.synthesis_branch))
    if previous != (record["tip"] if record else ""):
        raise FleetError(f"{wave.synthesis_branch} is not where this controller left it")
    states = {tid: entry[0] for tid, entry in loaded.items()}
    key = fleet_state.digest({
        "base": base, "approved": approved, "states": states, "check": args.check,
        "approvals": [fleet_state.digest(e[1]["tuple"]) for e in loaded.values() if e[1]]})
    report = f"agents/reviews/{wave.name}-synthesis.md"
    if record and record["key"] == key:
        print(f"unchanged: git show {wave.synthesis_branch}:{report}")
        return
    # Do not spend a check when the synthesis after it could not run.
    fleet_retry.require(wave.store, [fleet_retry.counter("synthesizer")], limit)
    merge = trial_merge(wave, args, base, approved)
    print(merge)
    head = previous or base
    files = read_tree(wave.root, head)
    for tid, commit in approved:
        own = re.compile(rf"agents/(plans|runs|reviews)/{re.escape(tid)}(\.md$|/|-r\d+\.md$)")
        files.update({p: e for p, e in read_tree(wave.root, commit).items() if own.match(p)})
    git_state = staged(wave.synthesis_branch, head, files)
    listing = "\n".join(f"- {t['id']} ({t['branch']}): {loaded[t['id']][0]}" for t in tasks)
    inputs = []
    for tid, commit in approved:
        start = loaded[tid][1]["tuple"]["base"]
        inputs += [(tid, commit, read_tree(wave.root, commit)),
                   (f"{tid}@base", start, read_tree(wave.root, start))]
    prompt = SYNTH_PROMPT.format(
        wave=wave.name, report=report, states=listing, merge=merge,
        inputs="\n".join(f"- {name}: {commit}" for name, commit, _ in inputs) or "- none")
    spec = make_spec("synthesizer", "", prompt, files, git_state, inputs=tuple(inputs))
    reserve(wave, limit, spec)
    code, export = execute(wave, spec)
    if code != 0:
        raise FleetError(f"synthesizer exited {code}")
    fleet_paths.check_role_export(
        files, git_state, export, lambda p: p in (report, "docs/PROGRESS.md"))
    if report not in export.files:
        raise FleetError("synthesizer wrote no report")
    outputs = {p: export.files[p] for p in (report, "docs/PROGRESS.md") if p in export.files}
    commit = head
    if any(files.get(p) != entry for p, entry in outputs.items()) or not previous:
        commit = write_commit(wave.root, head, outputs,
                              f"docs(agents): synthesize wave {wave.name}\n")
    wave.supervisor.check()
    if any(state_of(wave, t) != states[t["id"]] for t in tasks) or any(
            ref_value(wave.root, t["branch"]) != tip
            for t in tasks for tid, tip in approved if tid == t["id"]):
        raise FleetError("task inputs changed during synthesis; nothing was published")

    def move():
        if commit != previous:
            git(wave.root, "update-ref", f"refs/heads/{wave.synthesis_branch}", commit,
                previous or ZERO)

    fleet_state.advance(wave.store, "synthesis", record or {"tip": "", "key": ""},
                        {"tip": commit, "key": key}, move, wave.supervisor.check)
    print(f"report: git show {wave.synthesis_branch}:{report}")


def run_supervised(wave, command, args):
    """Hold the wave's run lock and handle signals while anything executes."""
    wave.supervisor = fleet_process.Supervisor(wave.store, args.jobs, args.timeout)
    with wave.supervisor:  # handlers first: waiting for the lock is cancellable
        with wave.store.lock("run"):
            if args.command in ("plan", "synthesize") and wave.supervisor.unresolved(""):
                raise FleetError("an earlier execution was not proved over; inspect "
                                 f"{wave.store.directory} before continuing")
            try:
                command(wave, args)
            except (FleetError, fleet_sandbox.Unavailable, fleet_process.Failed,
                    fleet_retry.Refused) as error:
                if wave.supervisor.stopping():
                    print(f"fleet: {error}", file=sys.stderr)
                wave.supervisor.check()  # a signal decides the exit status
                raise
            wave.supervisor.check()


def main(argv=None, backend=None):
    """CLI entry. A backend can be passed only by an in-process caller (tests)."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=["plan", "approve", "work", "review",
                                            "run", "status", "synthesize"])
    parser.add_argument("wave")
    parser.add_argument("--goal", help="plan: what the owner wants from this wave")
    parser.add_argument("--base", default="origin/main")
    parser.add_argument("--width", type=int, default=3, help="plan: maximum tasks")
    parser.add_argument("--jobs", type=int, default=3, help="executions at once")
    parser.add_argument("--task", action="append", help="limit to a task id (repeatable)")
    parser.add_argument("--rounds", type=int, default=3, help="run: maximum review rounds")
    parser.add_argument("--timeout", type=int, default=3600, help="seconds per execution")
    parser.add_argument("--check", default="make fmt-check lint test",
                        help="synthesize: command run on the trial merge")
    parser.add_argument("--yes", action="store_true", help="approve without prompting")
    parser.add_argument("--attempt-limit", type=int,
                        help="plan/approve: attempts per role and task, sealed once "
                             f"(default {fleet_retry.DEFAULT_LIMIT})")
    parser.add_argument("--renews", help="plan/approve: earlier wave this one continues")
    parser.add_argument("--reason", help="why the earlier wave is being renewed")
    args = parser.parse_args(argv)
    sealing = (args.attempt_limit, args.renews, args.reason)
    if args.command not in ("plan", "approve") and any(v is not None for v in sealing):
        parser.error("--attempt-limit, --renews and --reason belong to plan and approve")
    if args.attempt_limit is not None and args.attempt_limit < 1:
        parser.error("--attempt-limit must be a positive integer")
    if bool(args.renews) != bool(args.reason and args.reason.strip()):
        parser.error("--renews and --reason go together")
    if args.command == "plan" and not args.goal:
        parser.error("plan needs --goal")
    if args.jobs < 1 or args.rounds < 1 or args.timeout < 1:
        parser.error("--jobs, --rounds and --timeout must be positive")
    try:
        if args.command in EXECUTING and backend is None:
            raise FleetError(DISABLED if not REAL_RUNS_ENABLED
                             else "no isolated execution backend is implemented")
        root = Path(git(Path.cwd(), "rev-parse", "--show-toplevel")).resolve()
        wave = Wave(root, args.wave, backend)
        command = globals()[f"cmd_{args.command}"]
        if args.command == "status":
            wave.supervisor = fleet_process.Supervisor(wave.store, 1, args.timeout)
        if args.command not in EXECUTING:
            command(wave, args)
        else:
            run_supervised(wave, command, args)
    except fleet_process.Cancelled:
        print("fleet: cancelled", file=sys.stderr)
        return 128 + wave.supervisor.signal_number
    except (FleetError, fleet_sandbox.Unavailable, fleet_process.Failed,
            fleet_retry.Refused, fleet_state.StateError,
            fleet_paths.PathError, json.JSONDecodeError) as error:
        print(f"fleet: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
