"""Path, mode and ownership validation over in-memory trees.

Trees map a repository path to (mode, bytes). Comparing two trees never detects
renames, so a rename is checked as a deletion plus an addition.
"""

import hashlib
import unicodedata

MAX_FILES = 20000
MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_TOTAL_BYTES = 200 * 1024 * 1024
REGULAR = ("100644", "100755")
# Never writable by a task, whatever the manifest says.
PROTECTED = ("agents", "docs/PROGRESS.md", ".git", ".claude", ".codex", ".gitattributes",
             ".gitmodules", ".mcp.json", "AGENTS.md", "CLAUDE.md")


class PathError(Exception):
    pass


def parts(path):
    """Split a normalized relative path, rejecting anything ambiguous."""
    if not isinstance(path, str) or not path or path.startswith("/") or "\\" in path:
        raise PathError(f"unsupported path {path!r}")
    if any(ord(c) < 32 or ord(c) == 127 for c in path):
        raise PathError(f"control character in {path!r}")
    if unicodedata.normalize("NFC", path) != path:
        raise PathError(f"path is not NFC normalized: {path!r}")
    pieces = path.split("/")
    for piece in pieces:
        if piece in ("", ".", "..") or piece != piece.rstrip(". ") or piece.casefold() == ".git":
            raise PathError(f"unsupported component in {path!r}")
    return pieces


def key(path):
    """Collision key: what a case-insensitive, normalizing filesystem would see."""
    return tuple(unicodedata.normalize("NFC", p).casefold() for p in path.split("/"))


def overlaps(a, b):
    """True when either path equals, contains or is contained by the other."""
    a, b = key(a.rstrip("/")), key(b.rstrip("/"))
    size = min(len(a), len(b))
    return a[:size] == b[:size]


def check_ownership(owned):
    parts(owned[:-1] if owned.endswith("/") else owned)
    for protected in PROTECTED:
        if overlaps(owned, protected):
            raise PathError(f"{owned!r} overlaps protected {protected!r}")


def allowed(path, owns, task_id):
    """Whether a task may write `path`. Exact case: aliases are not owned."""
    if path == f"agents/runs/{task_id}.md" or path.startswith(f"agents/runs/{task_id}/"):
        return True
    if any(overlaps(path, p) for p in PROTECTED):
        return False
    return any(path.startswith(o) if o.endswith("/") else path == o for o in owns)


def check_tree(tree):
    """Bounds, path syntax, case collisions and file/directory conflicts."""
    if len(tree) > MAX_FILES:
        raise PathError("too many files")
    total, seen, directories = 0, {}, {}
    for path, (mode, data) in tree.items():
        pieces = parts(path)
        total += len(data)
        if len(data) > MAX_FILE_BYTES or total > MAX_TOTAL_BYTES:
            raise PathError(f"export too large at {path!r}")
        for depth in range(1, len(pieces)):
            directory = "/".join(pieces[:depth])
            if directories.setdefault(key(directory), directory) != directory:
                raise PathError(f"case collision between directories at {path!r}")
        if seen.setdefault(key(path), path) != path:
            raise PathError(f"case or Unicode collision at {path!r}")
    clash = set(seen) & set(directories)
    if clash:
        raise PathError(f"file and directory share a name: {sorted(clash)[0]}")


def changes(old, new):
    """Paths whose mode or content differ, including deletions and additions."""
    return sorted(p for p in set(old) | set(new) if old.get(p) != new.get(p))


def check_change(old, new, permitted):
    """Validate one step from tree `old` to `new`; `permitted(path)` is the lane."""
    check_tree(new)
    links = {p for t in (old, new) for p, (mode, _) in t.items() if mode == "120000"}
    for path in changes(old, new):
        parts(path)
        if not permitted(path):
            raise PathError(f"changes {path!r}, which is outside its lane")
        for tree in (old, new):
            if path in tree and tree[path][0] not in REGULAR:
                raise PathError(f"{path!r} is a symlink, submodule or unsupported mode")
        pieces = path.split("/")
        for depth in range(1, len(pieces)):
            if "/".join(pieces[:depth]) in links:
                raise PathError(f"{path!r} passes through a symlink")


def index_of(tree):
    """What an index that exactly matches `tree` looks like."""
    return tuple(sorted((p, mode, hashlib.sha256(data).hexdigest())
                        for p, (mode, data) in tree.items()))


def _check_metadata(staged, final):
    if final.index_flags:
        raise PathError(f"index flags or extensions are set: {list(final.index_flags)}")
    for name in ("config", "hooks", "info"):
        if getattr(staged, name) != getattr(final, name):
            raise PathError(f"private Git {name} changed")


def check_role_export(staged_files, staged_git, export, permitted):
    """A planner, reviewer or synthesizer may only leave permitted files."""
    final = export.git
    _check_metadata(staged_git, final)
    if export.commits or final.head != staged_git.head or final.refs != staged_git.refs:
        raise PathError("the role committed or moved a ref")
    if final.index != staged_git.index:
        raise PathError("the role changed the index")
    check_change(staged_files, export.files, permitted)
    return changes(staged_files, export.files)


def check_worker_export(staged_files, staged_git, export, permitted):
    """Every private commit stays in the lane and nothing is left uncommitted."""
    final = export.git
    _check_metadata(staged_git, final)
    previous, head = staged_files, staged_git.head
    for commit in export.commits:
        if commit.parent != head:
            raise PathError("history is not a straight line from the staged commit")
        check_change(previous, commit.tree, permitted)
        previous, head = commit.tree, commit.oid
    expected_refs = tuple((name, head) for name, _ in staged_git.refs)
    if final.head != head or final.refs != expected_refs:
        raise PathError("head or refs do not match the reported commits")
    if export.files != previous or final.index != index_of(previous):
        raise PathError("uncommitted, untracked or ignored files were left behind")
    return previous
