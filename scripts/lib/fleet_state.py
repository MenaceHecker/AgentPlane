"""Controller-owned durable records. Agents never receive this directory.

Records are written atomically (exclusive temporary file, fsync, rename, directory
fsync) under one lock per wave. Nothing an agent returns is stored as authority.
"""

import contextlib
import fcntl
import hashlib
import json
import os
import secrets
import stat
import time
from pathlib import Path


class StateError(Exception):
    pass


class Busy(StateError):
    """A bounded lock wait ran out."""


LOCK_POLL_SECONDS = 0.05
LOCK_WAIT_SECONDS = 30  # an implementation limit on each contended lock wait


def digest(value):
    """SHA-256 of bytes, or of the canonical JSON of anything else."""
    if not isinstance(value, bytes):
        value = json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(value).hexdigest()


class Store:
    check = None  # raises to abandon a contended lock wait

    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = os.lstat(self.directory)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise StateError(f"{self.directory} must be a real directory owned by you")
        os.chmod(self.directory, 0o700)

    @contextlib.contextmanager
    def lock(self, name="wave", wait=None, check=None):
        """Hold an exclusive lock, waiting a bounded time for it.

        Raise Busy after `wait` seconds. While someone else holds it, `check` may
        raise to abandon the wait; a free lock is taken even after cancellation, so
        that the outcome can still be recorded.
        """
        wait = LOCK_WAIT_SECONDS if wait is None else wait
        check = check or self.check
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
        fd = os.open(self.directory / f"{name}.lock", flags, 0o600)
        try:
            deadline = time.monotonic() + wait
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if check:
                        check()
                    if time.monotonic() >= deadline:
                        raise Busy(f"the {name} lock was not free within {wait} "
                                   "seconds; find the controller holding it")
                    time.sleep(LOCK_POLL_SECONDS)
            yield
        finally:
            os.close(fd)

    def _path(self, name):
        if "/" in name or name.startswith("."):
            raise StateError(f"bad record name {name!r}")
        return self.directory / f"{name}.json"

    def read(self, name):
        try:
            fd = os.open(self._path(name), os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "rb") as handle:
            data = handle.read()
        try:
            wrapper = json.loads(data)
            record = wrapper["record"]
            intact = wrapper["digest"] == digest(record)
        except (ValueError, KeyError, TypeError):
            intact = False
        if not intact:
            raise StateError(f"record {name!r} is corrupt; inspect it before continuing")
        return record

    def write(self, name, record):
        target = self._path(name)
        temporary = self.directory / f".{name}.{secrets.token_hex(8)}"
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        fd = os.open(temporary, flags, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump({"record": record, "digest": digest(record)}, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target)
        directory = os.open(self.directory, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
        return record

    def names(self, prefix):
        return sorted(p.stem for p in self.directory.glob(f"{prefix}*.json"))


def transaction(store):
    """The one lock around every reconcile, task record write and ref update.

    It is held briefly, unlike the run and approval locks, so `status` can read
    during a run. It is not reentrant.
    """
    return store.lock("state")


def advance(store, name, record, updated, move_ref, check):
    """Journal a ref transition so that a crash on either side of it resumes.

    `check` raises on cancellation. Its last call, just before the ref moves, is
    the cutoff: a cancellation seen by then publishes nothing, and one arriving
    later lets this transition finish.
    """
    with transaction(store):
        check()
        store.write(name, {**record, "pending": updated})
        try:
            check()
        except BaseException:
            store.write(name, record)
            raise
        move_ref()
        store.write(name, updated)


def reconcile(store, name, current_tip):
    """Settle an interrupted transition; return (record, ref value) as one view.

    `current_tip` reads the ref. It is called under the lock, so an update still
    in flight is never mistaken for an interrupted one.
    """
    with transaction(store):
        tip = current_tip()
        record = store.read(name)
        if not record or "pending" not in record:
            return record, tip
        pending = record.pop("pending")
        if tip == pending["tip"]:
            return store.write(name, pending), tip
        if tip == record["tip"]:
            return store.write(name, record), tip
        return record, tip  # the ref is somewhere else: leave it for the owner
