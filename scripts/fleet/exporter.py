"""Bounded export of one execution's data volume (ADR-013, Revision 3).

`write` runs in the trusted collector, after the writer is proved dead, and only
reads. `parse` runs on the host and trusts nothing it receives: it keeps the
snapshot in memory and never creates a host path. Standard library only, so the
collector image holds nothing else.

Stream: a magic line; per entry one JSON header line and `size` raw bytes; one
JSON trailer line with the counts and the SHA-256 of everything before it. The
collector stays mounted afterwards, so the end of the stream is checked only when
it is released.
"""

import base64
import hashlib
import json
import os
import stat
import time

MAGIC = b"AGENTPLANE-EXPORT 1\n"
CHUNK = 65536
LIMIT_NAMES = ("max_entries", "max_blob_bytes", "max_archive_bytes", "max_path_bytes",
               "max_depth", "max_header_bytes", "capture_seconds")


class ExportError(Exception):
    """The volume or the stream cannot be exported or accepted."""


def check_limits(limits):
    if not isinstance(limits, dict):
        raise ExportError("limits are missing")
    for name in LIMIT_NAMES:
        value = limits.get(name)
        if type(value) is not int or value < 1:
            raise ExportError(f"limit {name} is not a positive integer")


def _deadline(limits, expired):
    end = time.monotonic() + limits["capture_seconds"]

    def check():
        if time.monotonic() >= end or expired():
            raise ExportError("capture time limit reached")

    return check


# --- collector --------------------------------------------------------------

def write(root, out, limits, expired=lambda: False):
    """Stream every entry below `root`; refuse anything unsupported."""
    check_limits(limits)
    check = _deadline(limits, expired)
    digest = hashlib.sha256()
    total = {"bytes": 0, "entries": 0}

    def emit(data):
        check()
        total["bytes"] += len(data)
        if total["bytes"] > limits["max_archive_bytes"]:
            raise ExportError("archive byte limit reached")
        digest.update(data)
        out.write(data)

    def header(path, kind, mode, size):
        total["entries"] += 1
        if total["entries"] > limits["max_entries"]:
            raise ExportError("entry limit reached")
        line = json.dumps({"path": base64.b64encode(path).decode(), "type": kind,
                           "mode": mode, "size": size}).encode() + b"\n"
        if len(line) > limits["max_header_bytes"]:
            raise ExportError("header limit reached")
        emit(line)

    def inspect(info, device, path, target):
        if info.st_dev != device:
            raise ExportError(f"mount crossing at {path!r}")
        if info.st_mode & (stat.S_ISUID | stat.S_ISGID | stat.S_ISVTX):
            raise ExportError(f"special mode bits on {path!r}")
        if hasattr(os, "listxattr") and os.listxattr(target):
            raise ExportError(f"extended attributes on {path!r}")

    def walk(directory, prefix, depth, device):
        with os.scandir(directory) as found:
            names = []
            for item in found:
                check()
                names.append(os.fsencode(item.name))
                if len(names) > limits["max_entries"]:
                    raise ExportError("entry limit reached")
        for name in sorted(names):
            path = prefix + name
            if depth > limits["max_depth"]:
                raise ExportError(f"depth limit reached at {path!r}")
            if len(path) > limits["max_path_bytes"]:
                raise ExportError("path byte limit reached")
            seen = os.stat(name, dir_fd=directory, follow_symlinks=False)
            is_dir = stat.S_ISDIR(seen.st_mode)
            if not is_dir and not stat.S_ISREG(seen.st_mode):
                raise ExportError(f"symlink or special file at {path!r}")
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            fd = os.open(name, flags | (os.O_DIRECTORY if is_dir else 0), dir_fd=directory)
            try:
                info = os.fstat(fd)
                if (info.st_dev, info.st_ino, info.st_mode) != (
                        seen.st_dev, seen.st_ino, seen.st_mode):
                    raise ExportError(f"{path!r} changed while being opened")
                inspect(info, device, path, fd)
                mode = stat.S_IMODE(info.st_mode)
                if is_dir:
                    header(path, "dir", mode, 0)
                    walk(fd, path + b"/", depth + 1, device)
                    continue
                if info.st_nlink != 1:
                    raise ExportError(f"hardlink at {path!r}")
                if info.st_size > limits["max_blob_bytes"]:
                    raise ExportError(f"blob limit reached at {path!r}")
                header(path, "file", mode, info.st_size)
                left = info.st_size
                while left:
                    data = os.read(fd, min(CHUNK, left))
                    if not data:
                        raise ExportError(f"{path!r} is shorter than its size")
                    left -= len(data)
                    emit(data)
                if os.read(fd, 1):
                    raise ExportError(f"{path!r} is longer than its size")
            finally:
                os.close(fd)

    try:
        top = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            info = os.fstat(top)
            inspect(info, info.st_dev, b".", top)
            emit(MAGIC)
            walk(top, b"", 1, info.st_dev)
        finally:
            os.close(top)
    except OSError as error:  # unreadable entries fail the whole export
        raise ExportError(f"cannot read the volume: {type(error).__name__}: {error}")
    out.write(json.dumps({"end": True, "entries": total["entries"], "bytes": total["bytes"],
                          "sha256": digest.hexdigest()}).encode() + b"\n")


# --- host -------------------------------------------------------------------

def _pairs(pairs):
    keys = [key for key, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ExportError("duplicate key")
    return dict(pairs)


def _path(encoded, limits):
    if not isinstance(encoded, str):
        raise ExportError("path is not text")
    try:
        path = base64.b64decode(encoded, validate=True)
    except ValueError:
        raise ExportError("path is not base64")
    parts = path.split(b"/")
    if not path or b"\0" in path or any(part in (b"", b".", b"..") for part in parts):
        raise ExportError(f"unsafe path {path!r}")
    if len(path) > limits["max_path_bytes"] or len(parts) > limits["max_depth"]:
        raise ExportError("path or depth limit reached")
    return path


def parse(stream, limits, expired=lambda: False):
    """Return {"files": {path: (mode, bytes)}, "dirs": {path: mode}, "sha256": hex}.

    Stops at the trailer. Nothing may be published until `end_of_stream` has
    also passed, after the collector is gone.

    `expired` is checked between reads. A read that never returns is the
    caller's to interrupt, by ending the process that feeds the stream.
    """
    check_limits(limits)
    check = _deadline(limits, expired)
    digest = hashlib.sha256()
    consumed = 0
    files, dirs = {}, {}

    def line():
        check()
        data = stream.readline(limits["max_header_bytes"] + 1)
        if not data.endswith(b"\n") or len(data) > limits["max_header_bytes"]:
            raise ExportError("truncated stream or oversized header")
        return data

    def count(data):
        nonlocal consumed
        consumed += len(data)
        if consumed > limits["max_archive_bytes"]:
            raise ExportError("archive byte limit reached")
        digest.update(data)

    magic = line()
    if magic != MAGIC:
        raise ExportError("not an export stream")
    count(magic)
    while True:
        raw = line()
        try:
            header = json.loads(raw, object_pairs_hook=_pairs)
        except (ValueError, RecursionError):
            raise ExportError("malformed header")
        if not isinstance(header, dict):
            raise ExportError("malformed header")
        if "end" in header:
            break
        if set(header) != {"path", "type", "mode", "size"}:
            raise ExportError("unexpected header fields")
        count(raw)
        path = _path(header["path"], limits)
        kind, mode, size = header["type"], header["mode"], header["size"]
        if kind not in ("file", "dir") or type(mode) is not int or not 0 <= mode <= 0o777:
            raise ExportError(f"unsupported metadata on {path!r}")
        if type(size) is not int or size < 0 or (kind == "dir" and size):
            raise ExportError(f"invalid size for {path!r}")
        if size > limits["max_blob_bytes"]:
            raise ExportError(f"blob limit reached at {path!r}")
        if path in files or path in dirs:
            raise ExportError(f"duplicate entry {path!r}")
        if b"/" in path and path.rsplit(b"/", 1)[0] not in dirs:
            raise ExportError(f"{path!r} has no directory entry above it")
        if len(files) + len(dirs) >= limits["max_entries"]:
            raise ExportError("entry limit reached")
        if kind == "dir":
            dirs[path] = mode
            continue
        chunks, left = [], size
        while left:
            check()
            data = stream.read(min(CHUNK, left))
            if not data:
                raise ExportError("truncated stream")
            left -= len(data)
            count(data)
            chunks.append(data)
        files[path] = (mode, b"".join(chunks))
    wanted = {"end": True, "entries": len(files) + len(dirs), "bytes": consumed,
              "sha256": digest.hexdigest()}
    if header != wanted or header["end"] is not True:
        raise ExportError("trailer does not match the stream")
    return {"files": files, "dirs": dirs, "sha256": digest.hexdigest()}


def end_of_stream(stream):
    """Refuse anything the collector wrote after its trailer."""
    if stream.read(1):
        raise ExportError("data after the trailer")
