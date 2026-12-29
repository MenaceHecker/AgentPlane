"""Contract between the fleet controller and an isolated execution backend.

The controller hands a backend immutable data and receives immutable data back.
It never runs task code itself and has no host fallback. Stage A ships no real
backend; tests inject a fake one. See ADR-013.

Lifecycle: preflight(role, limit), start(spec, limit), wait(seconds),
terminate(limit), export(limit) and dispose(limit). Every call must return or
raise by the limit's deadline and promptly once limit.expired(). The controller
checks the limit after each call but cannot preempt one that ignores it.
"""

import time
from dataclasses import dataclass, field

ROLES = ("planner", "worker", "reviewer", "synthesizer", "check")


class Unavailable(Exception):
    """Isolation cannot be provided or does not match the requested policy."""


class Expired(Exception):
    """A backend call stopped because its deadline passed or it was cancelled."""


class Limit:
    def __init__(self, seconds, cancelled=lambda: False):
        self.deadline = time.monotonic() + seconds
        self._cancelled = cancelled

    def remaining(self):
        return max(0.0, self.deadline - time.monotonic())

    def overdue(self):
        return self.remaining() == 0

    def expired(self):
        return self._cancelled() or self.overdue()

    def check(self):
        if self.expired():
            raise Expired("deadline passed or cancelled")


@dataclass(frozen=True)
class Entry:
    mode: str  # Git file mode: 100644, 100755, 120000 or 160000
    data: bytes


@dataclass(frozen=True)
class GitState:
    """The private repository's metadata, as data."""
    head: str
    refs: tuple           # sorted (name, object id) pairs
    index: tuple          # sorted (path, mode, sha256 of the staged bytes)
    index_flags: tuple = ()  # assume-unchanged, skip-worktree, sparse, extensions
    config: bytes = b""
    hooks: tuple = ()
    info: bytes = b""     # .git/info: excludes and attributes


@dataclass(frozen=True)
class Commit:
    oid: str
    parent: str
    message: str
    tree: dict            # path -> Entry


@dataclass(frozen=True)
class RunSpec:
    execution_id: str
    role: str
    task: str
    lens: str
    prompt: str
    files: dict           # staged working tree: path -> Entry
    git: GitState
    inputs: tuple = ()    # check role: (task id, commit id, tree) per approved task
    command: str = ""     # check role only


@dataclass(frozen=True)
class Export:
    """A frozen snapshot of everything the execution left behind."""
    files: dict
    git: GitState
    commits: tuple = ()
    response: bytes = b""
    frozen: bool = True
    extra: dict = field(default_factory=dict)


def policy(role):
    """The launch policy a backend must attest before it may start a role."""
    if role not in ROLES:
        raise Unavailable(f"unknown role {role!r}")
    return {
        "platform": "linux/arm64",
        "network": "none",
        "mounts": (),
        "devices": (),
        "privileged": False,
        "host_namespaces": (),
        "capabilities": (),
        "no_new_privileges": True,
        "read_only_root": True,
        "non_root": True,
        "environment": (),
        "inference_relay": role != "check",
    }


def preflight(backend, role, limit):
    """Refuse unless the backend's effective policy equals the requested one."""
    if backend is None:
        raise Unavailable("no isolated execution backend is available")
    try:
        effective = backend.preflight(role, limit)
    except Unavailable:
        raise
    except Exception as error:  # any doubt about isolation is a refusal
        raise Unavailable(f"preflight failed: {type(error).__name__}: {error}")
    wanted = policy(role)
    if not isinstance(effective, dict) or effective != wanted:
        got = effective if isinstance(effective, dict) else {}
        bad = sorted(k for k in set(wanted) | set(got)
                     if wanted.get(k, "<absent>") != got.get(k, "<absent>"))
        raise Unavailable(f"{role}: effective policy differs in {bad}")
    return effective
