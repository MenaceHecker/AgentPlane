"""Supervise backend executions: register, bound, cancel, and prove collection.

A backend execution provides wait(seconds) -> exit code or None, terminate() ->
True only when its whole execution domain is proven empty, export() and
dispose(). This module never starts a host process.
"""

import signal
import threading
import time

POLL_SECONDS = 0.05


class Cancelled(Exception):
    pass


class Uncollected(Exception):
    """Termination was not proved: keep everything and block reuse."""


class Supervisor:
    def __init__(self, store, jobs, timeout):
        self.store = store
        self.timeout = timeout
        self.slots = threading.BoundedSemaphore(jobs)
        self.cancelled = threading.Event()
        self.signal_number = None
        self._saved = {}

    def __enter__(self):
        if threading.current_thread() is threading.main_thread():
            for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
                self._saved[number] = signal.signal(number, self._interrupt)
        return self

    def __exit__(self, *exc):
        for number, handler in self._saved.items():
            signal.signal(number, handler)

    def _interrupt(self, number, frame):
        # Only set flags: the threads polling an execution do the stopping.
        self.signal_number = self.signal_number or number
        self.cancelled.set()

    def check(self):
        if self.cancelled.is_set():
            raise Cancelled("cancelled")

    def unresolved(self, task):
        """Executions of `task` ('' for planner, synthesizer, check) not proved over."""
        return [name for name in self.store.names("execution-")
                if (record := self.store.read(name))["task"] == task
                and record["status"] != "collected"]

    def run(self, backend, spec):
        """Return (exit code, export). The export is None unless the role finished."""
        while not self.slots.acquire(timeout=POLL_SECONDS):
            self.check()
        try:
            return self._run(backend, spec)
        finally:
            self.slots.release()

    def _run(self, backend, spec):
        self.check()
        name = f"execution-{spec.execution_id}"
        record = {"task": spec.task, "role": spec.role, "status": "starting"}
        self.store.write(name, record)  # registered before anything is spawned
        execution, code = None, None
        try:
            execution = backend.start(spec)
            deadline = time.monotonic() + self.timeout
            while not self.cancelled.is_set() and time.monotonic() < deadline:
                code = execution.wait(POLL_SECONDS)
                if code is not None:
                    break
        finally:
            try:
                collected = execution is not None and execution.terminate() is True
            except Exception:
                collected = False
            status = "collected" if collected else "unknown"
            self.store.write(name, {**record, "status": status})
            if not collected:
                raise Uncollected(f"{spec.role} {spec.task}: termination not proved; "
                                  f"record {name} is retained")
        self.check()
        if code is None:
            return 124, None
        export = execution.export()
        if not export.frozen:
            raise Uncollected(f"{spec.role} {spec.task}: export was not frozen")
        execution.dispose()
        return code, export
