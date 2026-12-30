"""PID 1 of the trusted collector. It keeps the volume mounted and reads nothing
until the controller asks, on its own stdin, after proving the writer dead. It
exits when that channel closes or its lease ends, whichever comes first."""

import importlib.util
import json
import os
import sys
import threading
from pathlib import Path

REQUEST_BYTES = 65536


def _exporter():
    spec = importlib.util.spec_from_file_location(
        "fleet_exporter", Path(__file__).resolve().with_name("exporter.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def serve(stdin, stdout, root):
    """At most one export. Return the process exit code."""
    request = stdin.readline(REQUEST_BYTES + 1)
    if not request:
        return 0  # released without a capture
    exporter = _exporter()
    try:
        message = json.loads(request)
        if not request.endswith(b"\n") or set(message) != {"command", "limits"} \
                or message["command"] != "export":
            raise ValueError("unknown request")
        exporter.write(root, stdout, message["limits"])
        stdout.flush()
    except (ValueError, TypeError, exporter.ExportError) as error:
        print(f"export refused: {error}"[:500], file=sys.stderr)
        return 1
    while stdin.read(REQUEST_BYTES):  # stay mounted until released
        pass
    return 0


def main(argv, root="/data"):
    if len(argv) != 1 or not argv[0].isdigit() or int(argv[0]) < 1:
        print("usage: entrypoint.py LEASE_SECONDS", file=sys.stderr)
        return 2
    lease = threading.Timer(int(argv[0]), os._exit, (124,))  # also ends a stalled write
    lease.daemon = True
    lease.start()
    try:
        return serve(sys.stdin.buffer, sys.stdout.buffer, root)
    finally:
        lease.cancel()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
