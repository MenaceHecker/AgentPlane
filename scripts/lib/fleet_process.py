"""Supervise backend executions: register, bound, cancel, and prove collection.

A backend execution provides wait(seconds) -> exit code or None, terminate() ->
True only when its whole execution domain is proven empty, export() and
dispose(). This module never starts a host process.
"""

import os
import signal
import threading
import time

POLL_SECONDS = 0.05
STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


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
        execution, code, outcome = None, None, "error"
        try:
            execution = backend.start(spec)
            deadline = time.monotonic() + self.timeout
            while not self.stopping() and time.monotonic() < deadline:
                code = execution.wait(POLL_SECONDS)
                if code is not None:
                    break
            if self.stopping():
                outcome = "cancelled"
            else:
                outcome = "timeout" if code is None else f"exit {code}"
        finally:
            try:
                collected = execution is not None and execution.terminate() is True
            except Exception:
                collected = False
            status = "collected" if collected else "unknown"
            self.store.write(name, {**record, "status": status, "outcome": outcome})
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
