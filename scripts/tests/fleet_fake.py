"""A fake isolated backend. It runs no task code and proves nothing about real
isolation; it lets tests drive the controller with hostile results."""

import dataclasses
import hashlib
import json
import re
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import fleet_paths  # noqa: E402
import fleet_sandbox as sandbox  # noqa: E402


class Workspace:
    """What a role sees and may leave behind."""

    def __init__(self, spec):
        self.spec = spec
        self.files = dict(spec.files)
        self.tree = dict(spec.files)  # last committed tree
        self.head = spec.git.head
        self.commits = []
        self.response = b""
        self.git_changes = {}

    def write(self, path, text, mode="100644"):
        self.files[path] = (mode, text.encode())

    def commit(self, message="feat: change"):
        oid = hashlib.sha1(f"{self.head}{len(self.commits)}{message}".encode()).hexdigest()
        self.commits.append(sandbox.Commit(oid, self.head, message, dict(self.files)))
        self.head, self.tree = oid, dict(self.files)

    def export(self):
        refs = tuple((name, self.head) for name, _ in self.spec.git.refs)
        git = dataclasses.replace(self.spec.git, head=self.head, refs=refs,
                                  index=fleet_paths.index_of(self.tree))
        git = dataclasses.replace(git, **self.git_changes)
        return sandbox.Export(files=self.files, git=git, commits=tuple(self.commits),
                              response=self.response)


def worker(ws):
    number = ws.spec.task[-1]
    name = "fixed" if "requested changes" in ws.spec.prompt.replace("\n", " ") else "impl"
    ws.write(f"pkg{number}/{name}", name + "\n")
    ws.write(f"agents/runs/{ws.spec.task}.md", name + "\n")
    ws.commit(f"feat: {name}")


def reviewer(ws, verdict=None):
    spec = ws.spec
    fixed = f"pkg{spec.task[-1]}/fixed" in spec.files
    verdict = verdict or ("APPROVE" if fixed or spec.task == "P2-T2" else "CHANGES_REQUESTED")
    ws.response = json.dumps({
        "schema": 1, "task": spec.task, "lens": spec.lens,
        "reviewed_commit": spec.git.head, "verdict": verdict, "body": "# Review"}).encode()


def synthesizer(ws):
    wave = re.search(r"AgentPlane wave ([\w-]+?)\.", ws.spec.prompt).group(1)
    ws.write(f"agents/reviews/{wave}-synthesis.md", ws.spec.prompt)
    ws.write("docs/PROGRESS.md", "updated\n")


def check(ws):
    """Overlay the pinned inputs; understands `true` and `test -f PATH`."""
    merged, lines = dict(ws.spec.files), []
    for task, _, tree in ws.spec.inputs:
        merged.update({p: e for p, e in tree.items() if ws.spec.files.get(p) != e})
        lines.append(f"{task}: merged cleanly")
    ws.response = "\n".join(lines).encode()
    words = ws.spec.command.split()
    if words == ["true"]:
        return 0
    return 0 if words[:2] == ["test", "-f"] and words[2] in merged else 1


def planner(ws):
    tasks = [{"id": f"P2-T{n}", "branch": f"phase-2/t{n}", "owns": [f"pkg{n}/"],
              "security": n == 1} for n in (1, 2)]
    ws.write("agents/waves/w1.json", json.dumps({"wave": "w1", "tasks": tasks}))
    for task in tasks:
        ws.write(f"agents/plans/{task['id']}.md", "# Plan\nStatus: DRAFT\n")


class Execution:
    def __init__(self, backend, spec):
        self.workspace = Workspace(spec)
        self.role = backend.roles[spec.role]

    def wait(self, timeout):
        return self.role(self.workspace) or 0

    def terminate(self, limit):
        return True

    def export(self, limit):
        return self.workspace.export()

    def dispose(self, limit):
        pass


class Backend:
    def __init__(self, **roles):
        self.roles = {"planner": planner, "worker": worker, "reviewer": reviewer,
                      "synthesizer": synthesizer, "check": check, **roles}
        self.specs = []
        self._lock = threading.Lock()

    def preflight(self, role, limit):
        return sandbox.policy(role)

    def start(self, spec, limit):
        with self._lock:
            self.specs.append(spec)
        return Execution(self, spec)
