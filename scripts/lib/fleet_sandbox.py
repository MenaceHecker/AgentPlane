"""Contract between the fleet controller and an isolated execution backend.

The controller hands a backend immutable data and receives immutable data back.
It never runs task code itself and has no host fallback. Stage A ships no real
backend; tests inject a fake one. See ADR-013.

Lifecycle: preflight(role, limit), start(spec, limit), wait(seconds),
terminate(limit), export(limit) and dispose(limit). Every call must return or
raise by the limit's deadline and promptly once limit.expired(). The controller
checks the limit after each call but cannot preempt one that ignores it.

Revision 3 (the export contract below) inserts quiesce(limit) between wait and
export: it proves the writer dead while the collector lives. terminate keeps its
meaning, the whole domain empty. The controller does not call quiesce and no
backend implements it until the gated commits 11d and 12.
"""

import json
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path

DATA = "/data"  # the only data mount
USER = "10001:10001"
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
    inputs: tuple = ()    # read-only (name, commit id, tree): check and synthesizer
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
        "mounts": (("volume", DATA, "rw"),),  # the execution's own volume
        "ipc": "none",  # no /dev/shm: nothing writable outside the export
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


# --- finite limits ----------------------------------------------------------

LIMITS = (
    "size_bytes", "inode_limit", "max_entries", "max_blob_bytes", "max_archive_bytes",
    "max_path_bytes", "max_depth", "max_header_bytes", "capture_seconds",
    "lease_seconds", "writer_memory_bytes", "writer_cpus", "writer_pids",
    "collector_memory_bytes", "collector_cpus", "collector_pids",
    "max_executions", "total_storage_bytes", "total_memory_bytes",
)


def parse_limits(values):
    """Every limit present, a positive integer, and consistent; nothing else."""
    if not isinstance(values, dict) or set(values) != set(LIMITS):
        got = set(values) if isinstance(values, dict) else set()
        raise Unavailable(f"limits missing {sorted(set(LIMITS) - got)}, "
                          f"unknown {sorted(got - set(LIMITS))}")
    bad = sorted(k for k, v in values.items() if type(v) is not int or v < 1)
    if bad:
        raise Unavailable(f"limits must be positive integers: {bad}")
    for smaller, larger in (("max_blob_bytes", "max_archive_bytes"),
                            ("max_archive_bytes", "size_bytes"),
                            ("max_entries", "inode_limit"),
                            ("size_bytes", "total_storage_bytes"),
                            ("writer_memory_bytes", "total_memory_bytes")):
        if values[smaller] > values[larger]:
            raise Unavailable(f"{smaller} exceeds {larger}")
    return dict(values)


def parse_policy(source):
    """Return (limits, owner approved) from a policy's bytes. A proposal is not
    approved for runtime."""
    try:
        document = json.loads(source)
        if set(document) != {"schema", "status", "limits", "rationale"} or (
                document["schema"] != 1 or document["status"] not in ("proposed", "approved")
                or set(document["rationale"]) != set(LIMITS)):
            raise ValueError("unexpected policy shape")
    except (ValueError, TypeError) as error:
        raise Unavailable(f"runtime policy unusable: {error}")
    return parse_limits(document["limits"]), document["status"] == "approved"


def load_policy(path):
    """parse_policy of a file, read once."""
    try:
        source = Path(path).read_bytes()
    except OSError as error:
        raise Unavailable(f"runtime policy unusable: {error}")
    return parse_policy(source)


class Admission:
    """Aggregate resource reservations, serialized across waves and processes.

    `store` is a controller state store shared by every wave. A reservation
    stays until its execution is proved disposed, so unknown resources keep it.
    """

    def __init__(self, store, limits):
        self.store, self.limits = store, limits

    def _held(self):
        return (self.store.read("admission") or {"held": {}})["held"]

    def reserve(self, execution_id):
        limits = self.limits
        need = {"storage": limits["size_bytes"],
                "memory": limits["writer_memory_bytes"] + limits["collector_memory_bytes"]}
        with self.store.lock("admission"):
            held = self._held()
            if execution_id in held:
                raise Unavailable(f"{execution_id} already holds resources")
            after = [*held.values(), need]
            for name, used, allowed in (
                    ("executions", len(after), limits["max_executions"]),
                    ("storage", sum(h["storage"] for h in after), limits["total_storage_bytes"]),
                    ("memory", sum(h["memory"] for h in after), limits["total_memory_bytes"])):
                if used > allowed:
                    raise Unavailable(f"aggregate {name} limit reached")
            self.store.write("admission", {"held": {**held, execution_id: need}})

    def release(self, execution_id):
        with self.store.lock("admission"):
            held = self._held()
            held.pop(execution_id, None)
            self.store.write("admission", {"held": held})

    def held(self):
        return sorted(self._held())


# --- attestation ------------------------------------------------------------

LABEL = "agentplane.fleet"


def volume_spec(execution_id, limits):
    """A fresh tmpfs volume; no caller chooses a driver, source or option."""
    uid, gid = USER.split(":")
    return {
        "name": f"agentplane-export-{secrets.token_hex(16)}",
        "driver": "local",
        "options": {"type": "tmpfs", "device": "tmpfs",
                    "o": f"size={limits['size_bytes']},nr_inodes={limits['inode_limit']},"
                         f"uid={uid},gid={gid},mode=0700,nosuid,nodev"},
        "labels": {LABEL: "export", f"{LABEL}.execution": execution_id},
    }


def container_spec(kind, image, volume, limits):
    """What a writer or collector must effectively be."""
    if kind not in ("writer", "collector"):
        raise Unavailable(f"unknown container kind {kind!r}")
    return {
        "image": image,
        "user": USER,
        "network": "none",
        "read_only_root": True,
        "privileged": False,
        "capabilities_added": (),
        "capabilities_dropped": ("ALL",),
        "security_options": ("no-new-privileges",),  # seccomp stays the default
        "pid_mode": "",
        "ipc_mode": "none",
        "devices": (),
        "binds": (),
        "tmpfs": (),
        "ports": (),
        "restart": "no",
        "memory": limits[f"{kind}_memory_bytes"],
        "memory_swap": limits[f"{kind}_memory_bytes"],
        "nano_cpus": limits[f"{kind}_cpus"] * 10**9,
        "pids": limits[f"{kind}_pids"],
        "mounts": (("volume", volume, DATA, kind == "writer", True),),  # rw, nocopy
    }


def attest(what, wanted, effective):
    """Refuse unless the effective settings equal the requested ones exactly."""
    got = effective if isinstance(effective, dict) else {}
    bad = sorted(k for k in set(wanted) | set(got)
                 if wanted.get(k, "<absent>") != got.get(k, "<absent>"))
    if bad:
        raise Unavailable(f"{what} differs in {bad}")


# --- writer quiesce and whole-domain termination ----------------------------

STOPPED = {"status": "exited", "running": False, "paused": False, "restarting": False,
           "pid": 0, "exec_sessions": 0, "restart": "no"}


def check_quiesced(writer_id, collector_id, evidence):
    """The writer is proved dead and unrestartable; only the collector remains."""
    if not isinstance(evidence, dict):
        raise Unavailable("writer state is unknown")
    attest("writer", {"writer": writer_id, **STOPPED}, evidence.get("writer"))
    collector = evidence.get("collector") or {}
    if collector.get("collector") != collector_id or collector.get("running") is not True:
        raise Unavailable("the collector is not holding the volume")
    if sorted(evidence.get("volume_users") or ()) != sorted([writer_id, collector_id]):
        raise Unavailable("another container can reach the volume")


def check_empty(writer_id, collector_id, evidence):
    """Every process of the execution is gone, the collector included."""
    for name, identity in (("writer", writer_id), ("collector", collector_id)):
        state = (evidence or {}).get(name) or {}
        if state.get(name) != identity or state.get("status") not in ("exited", "absent") \
                or state.get("running") is not False:
            raise Unavailable(f"the {name} is not proved terminated")


PHASES = ("allocated", "attested", "writer_quiesced", "snapshot_ready", "collected",
          "disposed")


class ExportSession:
    """Journaled order of one export. Nothing is published before disposal.

    Every step takes evidence observed by the caller. `journal(record)` must
    persist before it returns. A failed session can still be collected and
    disposed, but never yields a snapshot.
    """

    def __init__(self, execution_id, limits, admission, journal):
        self.execution_id, self.limits = execution_id, limits
        self.admission, self.journal = admission, journal
        self.phase, self.failed = None, ""
        self.volume, self.writer, self.collector = None, None, None
        self._snapshot = None

    def record(self):
        return {"execution": self.execution_id, "phase": self.phase, "failed": self.failed,
                "volume": self.volume and self.volume["name"],
                "writer": self.writer, "collector": self.collector}

    @classmethod
    def resume(cls, record, limits, admission, journal):
        """After a controller death the snapshot is lost; only cleanup remains."""
        session = cls(record["execution"], limits, admission, journal)
        session.phase = record["phase"]
        session.failed = record["failed"] or "resumed after an interruption"
        session.volume = {"name": record["volume"]}
        session.writer, session.collector = record["writer"], record["collector"]
        return session

    def _at(self, *phases):
        if self.phase not in phases:
            raise Unavailable(f"export step not allowed in phase {self.phase!r}")

    def _enter(self, phase):
        self.phase = phase
        self.journal(self.record())

    def fail(self, reason):
        self.failed = self.failed or reason[:200]
        self._snapshot = None
        self.journal(self.record())

    def allocate(self):
        """Reserve resources and name the volume, before anything is created."""
        self._at(None)
        self.admission.reserve(self.execution_id)
        self.volume = volume_spec(self.execution_id, self.limits)
        self._enter("allocated")
        return self.volume

    def created(self, writer=None, collector=None):
        """Record immutable container ids as they become known."""
        self.writer, self.collector = writer or self.writer, collector or self.collector
        self.journal(self.record())

    def attest(self, image, volume, writer, collector, users):
        self._at("allocated")
        if not self.writer or not self.collector or self.writer == self.collector:
            raise Unavailable("container identities are not established")
        attest("volume", self.volume, volume)
        for kind, effective in (("writer", writer), ("collector", collector)):
            attest(kind, container_spec(kind, image, self.volume["name"], self.limits),
                   effective)
        if sorted(users) != sorted([self.writer, self.collector]):
            raise Unavailable("the volume is shared or not mounted by both containers")
        self._enter("attested")

    def quiesced(self, evidence):
        self._at("attested")
        check_quiesced(self.writer, self.collector, evidence)
        self._enter("writer_quiesced")

    def capture(self, read, observe):
        """Read once, with the writer proved dead both before and after."""
        self._at("writer_quiesced")
        if self.failed:
            raise Unavailable(f"the export has failed: {self.failed}")
        try:
            check_quiesced(self.writer, self.collector, observe())
            snapshot = read()
            check_quiesced(self.writer, self.collector, observe())
        except BaseException as error:
            self.fail(f"capture: {type(error).__name__}: {error}")
            raise
        self._snapshot = snapshot
        self._enter("snapshot_ready")

    def emptied(self, evidence):
        self._at("allocated", "attested", "writer_quiesced", "snapshot_ready")
        check_empty(self.writer, self.collector, evidence)
        if self.phase != "snapshot_ready":
            self.fail("terminated without a snapshot")
        self._enter("collected")

    def disposed(self, evidence):
        """`evidence` shows the volume and both containers absent."""
        self._at("collected")
        if evidence != {"volume": "absent", "writer": "absent", "collector": "absent"}:
            self.fail("disposal not proved")
            raise Unavailable("disposal is not proved; resources stay reserved")
        self.admission.release(self.execution_id)
        self._enter("disposed")

    def result(self):
        if self.phase != "disposed" or self.failed or self._snapshot is None:
            raise Unavailable(f"nothing to publish: phase {self.phase!r} {self.failed}")
        return self._snapshot
