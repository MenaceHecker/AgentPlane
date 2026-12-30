"""Supervise backend executions: register, bound, cancel, and prove collection.

A backend execution provides wait(seconds) -> exit code or None, terminate(limit)
-> True only when its whole execution domain is proven empty, export(limit) and
dispose(limit). See fleet_sandbox for the limit contract. This module never
starts a host process.
"""

import os
import signal
import threading

import fleet_sandbox

POLL_SECONDS = 0.05
COLLECT_SECONDS = 30  # separate bound for each of terminate, export and dispose
STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


class Cancelled(Exception):
    pass


class Failed(Exception):
    """An execution gave no usable result."""


class Uncollected(Failed):
    """Collection was not proved: keep everything and block reuse."""


class Supervisor:
    def __init__(self, store, jobs, timeout):
        self.store = store
        self.timeout = timeout
        self.collect = COLLECT_SECONDS
        self.slots = threading.BoundedSemaphore(jobs)
        self.cancelled = threading.Event()
        self._reading = threading.Lock()
        self.signal_number = None
        self._saved = {}
        self._wakeup = None  # (read fd, write fd, previous wakeup fd)

    def __enter__(self):
        if threading.current_thread() is threading.main_thread():
            # The Python handler waits for the main thread. The wakeup descriptor
            # is written at delivery, so other threads see a signal at once.
            read, write = os.pipe()
            os.set_blocking(read, False)
            os.set_blocking(write, False)
            self._wakeup = (read, write, signal.set_wakeup_fd(write))
            for number in STOP_SIGNALS:
                self._saved[number] = signal.signal(number, self._interrupt)
        return self

    def __exit__(self, *exc):
        for number, handler in self._saved.items():
            signal.signal(number, handler)
        if self._wakeup:
            read, write, previous = self._wakeup
            signal.set_wakeup_fd(previous)
            self._wakeup = None
            os.close(read)
            os.close(write)

    def _interrupt(self, number, frame):
        # Only set flags: the threads polling an execution do the stopping.
        self.signal_number = self.signal_number or number
        self.cancelled.set()

    def stopping(self):
        with self._reading:
            wakeup = self._wakeup
            if wakeup and not self.cancelled.is_set():
                try:
                    for number in os.read(wakeup[0], 64):
                        if number in STOP_SIGNALS:
                            self._interrupt(number, None)
                except (BlockingIOError, OSError):
                    pass
            return self.cancelled.is_set()

    def check(self):
        if self.stopping():
            raise Cancelled("cancelled")

    def unresolved(self, task):
        """Executions of `task` ('' for planner, synthesizer, check) not proved over."""
        return [name for name in self.store.names("execution-")
                if (record := self.store.read(name))["task"] == task
                and record["status"] != "collected"]

    def register(self, spec):
        """Record an execution before any backend access, so other waves see it."""
        self.store.write(f"execution-{spec.execution_id}",
                         {"task": spec.task, "role": spec.role, "status": "reserved"})

    def abandon(self, spec):
        """Close a record whose execution this controller never started."""
        name = f"execution-{spec.execution_id}"
        record = self.store.read(name)
        if record and record["status"] == "reserved":
            self.store.write(name, {**record, "status": "collected", "outcome": "not started"})

    def run(self, backend, spec):
        """Return (exit code, export). The export is None unless the role finished."""
        try:
            while not self.slots.acquire(timeout=POLL_SECONDS):
                self.check()
            try:
                return self._run(backend, spec)
            finally:
                self.slots.release()
        finally:
            self.abandon(spec)

    def _run(self, backend, spec):
        self.check()
        limit = fleet_sandbox.Limit(self.timeout, self.stopping)  # preflight to exit
        try:
            fleet_sandbox.preflight(backend, spec.role, limit)
        except fleet_sandbox.Unavailable:
            if not limit.expired():
                raise
        self.check()
        if limit.expired():
            return 124, None  # nothing was started
        name = f"execution-{spec.execution_id}"
        record = {"task": spec.task, "role": spec.role, "status": "starting"}
        self.store.write(name, record)  # registered before anything is spawned
        execution, code, outcome, failure = None, None, "error", None
        try:
            execution = backend.start(spec, limit)
            while not limit.expired():
                code = execution.wait(min(POLL_SECONDS, limit.remaining()))
                if code is not None:
                    break
            if limit.expired():
                code = None  # a finish after the deadline is not a finish
            if self.stopping():
                outcome = "cancelled"
            else:
                outcome = "timeout" if code is None else f"exit {code}"
        except Exception as error:
            failure = f"{type(error).__name__}: {error}"
        finally:
            bound = fleet_sandbox.Limit(self.collect)  # cancelling must not stop this
            try:
                collected = (execution is not None and execution.terminate(bound) is True
                             and not bound.overdue())
            except Exception:
                collected = False
            record = {**record, "status": "collected" if collected else "unknown",
                      "outcome": outcome}
            self.store.write(name, record)
            if not collected:
                raise Uncollected(f"{spec.role} {spec.task}: termination not proved; "
                                  f"record {name} is retained")
        self.check()
        if failure:
            raise Failed(f"{spec.role} {spec.task}: {failure}")
        if code is None:
            return 124, None
        export = self._bounded(name, record, "export", execution.export,
                               fleet_sandbox.Limit(self.collect, self.stopping))
        self._bounded(name, record, "dispose", execution.dispose,
                      fleet_sandbox.Limit(self.collect))
        return code, export

    def _bounded(self, name, record, phase, operation, limit):
        """Run export or dispose; a failure or overrun retains the execution."""
        try:
            result = operation(limit)
            problem = "overran its bound" if limit.overdue() else None
            if phase == "export" and not result.frozen:
                problem = "was not frozen"
        except Exception as error:
            result, problem = None, f"failed: {type(error).__name__}"
        self.check()  # termination is already proven, so cancelling retains nothing
        if problem:
            problem = f"{phase} {problem}"
            self.store.write(name, {**record, "status": "unknown", "outcome": problem})
            raise Uncollected(f"{record['role']} {record['task']}: {problem}; "
                              f"record {name} is retained")
        return result
