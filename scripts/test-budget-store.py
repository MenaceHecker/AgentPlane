#!/usr/bin/env python3
"""Real-store acceptance harness for the P2-T3 PostgreSQL budget ledger.

  python3 -I scripts/test-budget-store.py --check
  python3 -I scripts/test-budget-store.py --run --evidence <absolute-private-dir>
  python3 -I scripts/test-budget-store.py --check-evidence <dir>

There is no other option: no endpoint, DSN, image, tool path or "success" mode can be supplied. Every
identity comes from scripts/budget-store-pins.json and is compared with the repository (go.mod, go.sum, the
CI file, the Makefile) before anything is created.

--check      Validates the pins and their agreement with the repository and reports local tool identities.
             It never calls Docker, never uses the network and creates nothing but a private temporary file
             directory that it removes. A missing tool is reported, a present tool with the wrong identity
             or any wrong pin fails.
--run        The one lifecycle (plan P2-T3, "Local database lifecycle"): validate pins, platform and the
             local Unix-socket Docker endpoint; pull only the pinned public image with a private registry
             configuration; verify the manifest, platform child and image identity; scan the image ID with the
             unchanged scripts/scan-mock-image.sh (stop before any database exists when that fails); require the
             owner's APPROVED agents/plans/P2-T3-image-disposition.json to match this exact index, native child
             and platform (a pending, missing or mismatched record stops here, after the scan ran); build the
             tagged integration test binary; create ONE labelled disposable container with tmpfs data, limits
             and a loopback-only daemon-assigned port; run the directly owned test binary against it; stop
             and remove ONLY the recorded container after verifying its labels and image; verify absence;
             write nonsensitive evidence.
--check-evidence
             Verifies an evidence directory end to end: the index (path, byte length, sha256 of every file,
             no missing, extra, duplicate or truncated file), statuses, step names, exit codes, source and
             tool identity, image gate, test counts re-derived from the raw output (no skips, at least one
             test, final PASS), budget-package coverage, cleanup verification and credential hygiene.

Exit status: 0 only when everything required passed and the evidence is complete. 1 for any failed required
check, failed or uncertain cleanup, or incomplete evidence. 2 for a usage error. 129/130/143 when HUP/INT/TERM
interrupted the run (cleanup still ran; a cleanup failure is reported as well). There is no path that exits 0
after a failure.

Ownership (ADR-007): one single-threaded foreground process starts, signals and collects every child through
scripts/lib/owned_process.py; private files live in a descriptor-owned scripts/lib/owned_workdir.py directory.
There is no shell, no PID/ps/process-group lookup, no container name or label based removal and no prune. A
container whose creation outcome is ambiguous (no recorded ID) is never removed by name: the run fails and says
it may exist. Limits (ADR-007, accepted): if THIS process is killed, children and the container can outlive
it; the Go build tool's own descendants are not tracked.

Evidence files use .log, .json and .txt only (.out is git-ignored). Produced logs are written by the child
itself and never edited afterwards; secrets are kept out of argv, files indexed as evidence and inspection
output by construction, and a post-run scan fails the run if the fixture password appears anywhere.
Standard library only; run with python3 -I.
"""
import argparse
import contextlib
import datetime
import hashlib
import json
import os
import platform
import re
import secrets
import shutil
import stat
import subprocess
import sys
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(HERE, "lib"))
import owned_process as op  # noqa: E402
import owned_workdir as ow  # noqa: E402

PINS_FILE = os.path.join(HERE, "budget-store-pins.json")
SOURCE_FILES = (
    "scripts/test-budget-store.py", "scripts/budget-store-pins.json", "scripts/scan-mock-image.sh",
    "scripts/lib/owned_process.py", "scripts/lib/owned_workdir.py", "scripts/lib/evaluate_trivy.py",
    "go.mod", "go.sum", ".github/workflows/ci.yml", "agents/plans/P2-T3-image-disposition.json",
)
DISPOSITION_FILE = "agents/plans/P2-T3-image-disposition.json"
CANDIDATES_FILE = "scripts/budget-image-candidates.json"
CANDIDATE_IDS = ("current", "bookworm", "alpine")
CANDIDATE_TAGS = {"current": "17.12", "bookworm": "17.12-bookworm", "alpine": "17.12-alpine"}
PLATFORMS = ("linux/amd64", "linux/arm64")
# Scan-only: every command the harness itself may issue. No create/run/start/exec/stop/rm and no go build/test.
SCAN_ONLY_TOOLS = ("git", "trivy", "uname", "docker", "scan-mock-image.sh")
SCAN_ONLY_DOCKER = (("context", "inspect"), ("version",), ("pull",), ("image", "inspect"), ("manifest", "inspect"))
FORBIDDEN_DOCKER = ("create", "run", "start", "exec", "stop", "rm", "kill", "restart", "rmi", "prune", "cp", "commit", "build", "load", "save")
SCAN_STEPS = ("source-head", "source-tree", "source-status", "source-baseline", "tool-trivy", "tool-uname", "tool-docker",
              "image-pull", "image-inspect", "image-manifest-index", "image-manifest-child", "image-scan")
SCAN_REQUIRED_FILES = ("RESULT.json", "commands.json", "source.json", "tools.json", "candidate-observed.json", "image-gate.json",
                       "scan/trivy-report.json", "scan/trivy-version.json", "scan/scan.log")
SCAN_DEADLINE_SECONDS = 480    # the whole scan-only command: pull <= 120 s, scanner <= 300 s, rest inside it
EVIDENCE_SUFFIXES = (".log", ".json", ".txt")
BASE_ENV = ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL")
NET_ENV = ("HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "no_proxy", "SSL_CERT_FILE", "SSL_CERT_DIR")
GO_ENV = BASE_ENV + NET_ENV + ("GOPATH", "GOMODCACHE", "GOCACHE", "GOPROXY", "GOSUMDB", "GONOSUMDB", "GONOPROXY", "GOPRIVATE", "GOROOT", "CC", "CXX")
SCAN_ENV = BASE_ENV + NET_ENV + ("TRIVY_CACHE_DIR", "TRIVY_NO_PROGRESS")

VER_FMT = '{"client":{{json .Client.Version}},"server":{{json .Server.Version}},"os":{{json .Server.Os}},"arch":{{json .Server.Arch}}}'
IMG_FMT = '{"id":{{json .Id}},"os":{{json .Os}},"arch":{{json .Architecture}},"repo_digests":{{json .RepoDigests}}}'
CTR_FMT = ('{"id":{{json .Id}},"image":{{json .Image}},"name":{{json .Name}},"labels":{{json .Config.Labels}},'
           '"mounts":{{json .Mounts}},"binds":{{json .HostConfig.Binds}},"tmpfs":{{json .HostConfig.Tmpfs}},'
           '"restart":{{json .HostConfig.RestartPolicy.Name}},"memory":{{json .HostConfig.Memory}},'
           '"nano_cpus":{{json .HostConfig.NanoCpus}},"pids":{{json .HostConfig.PidsLimit}}}')

REQUIRED_STEPS = (
    "source-head", "source-tree", "source-status", "source-baseline",
    "tool-go", "tool-trivy", "tool-uname", "tool-docker",
    "image-pull", "image-inspect", "image-manifest-index", "image-manifest-child", "image-scan",
    "test-build", "fixture-create", "fixture-inspect", "fixture-start", "fixture-port",
    "test-run", "fixture-verify", "fixture-stop", "fixture-remove", "fixture-absent", "fixture-absent-list",
)
REQUIRED_FILES = (
    "RESULT.json", "commands.json", "source.json", "tools.json", "pins-observed.json", "image-gate.json",
    "fixture.json", "integration/results.json", "integration/coverage.txt",
    "scan/trivy-report.json", "scan/trivy-version.json", "scan/scan.log",
)
SHA = re.compile(r"[0-9a-f]{64}")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
CREDENTIAL_PATTERNS = (
    re.compile(rb"POSTGRES_PASSWORD\s*="),
    re.compile(rb"postgres(?:ql)?://[^\s/:@]+:[^\s/@]+@"),
    re.compile(rb"(?i)\bpassword=\S"),
)


class StepFailure(Exception):
    pass


class Interrupted(Exception):
    pass


class Refused(Exception):
    """A request the harness will not act on (unsafe target, ambiguity). Nothing was created."""


# ======================================================================================================
# Small helpers
# ======================================================================================================
def utc_now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def read_bytes(path):
    with open(path, "rb") as fh:
        return fh.read()


def read_text(path):
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


def pick(env, keys):
    return {k: env[k] for k in keys if k in env}


def norm_arch(machine):
    m = (machine or "").lower()
    return {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(m, "")


def parse_size(text):
    m = re.fullmatch(r"(\d+)([kKmMgG]?)[bB]?", str(text))
    if not m:
        return None
    return int(m.group(1)) * {"": 1, "k": 1024, "m": 1 << 20, "g": 1 << 30}[m.group(2).lower()]


def load_json_bytes(data):
    try:
        return json.loads(data.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None


@contextlib.contextmanager
def chdir(path):
    old = os.getcwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(old)


# ======================================================================================================
# Pins
# ======================================================================================================
def load_pins(path=PINS_FILE):
    with open(path, "rb") as fh:
        raw = fh.read()
    pins = json.loads(raw.decode("utf-8"))
    return pins, sha256_bytes(raw)


def _find_job(ci_text, job):
    m = re.search(r"^  %s:\n((?:(?:    .*|)\n)+)" % re.escape(job), ci_text, re.M)
    return m.group(1) if m else None


def validate_pins(pins, repo):
    """Return a list of problems (empty means the pins are well formed and agree with the repository)."""
    p = []
    top = {"schema", "baseline", "go", "gitleaks", "trivy", "pgx", "go_modules", "postgres", "fixture", "integration"}
    if not isinstance(pins, dict) or set(pins) != top:
        return ["the pins file does not have exactly the keys %s" % ", ".join(sorted(top))]
    if pins["schema"] != 1:
        p.append("pins schema must be 1")

    def sect(name, keys):
        s = pins.get(name)
        if not isinstance(s, dict) or set(s) != set(keys):
            p.append("pins.%s must have exactly the keys %s" % (name, ", ".join(sorted(keys))))
            return None
        return s

    b = sect("baseline", ["sha"])
    if b and not re.fullmatch(r"[0-9a-f]{40}", str(b["sha"])):
        p.append("baseline sha is not a 40-hex commit")
    g = sect("go", ["version"])
    gl = sect("gitleaks", ["version"])
    t = sect("trivy", ["version", "linux_amd64_archive_sha256"])
    if t and not SHA.fullmatch(str(t["linux_amd64_archive_sha256"])):
        p.append("trivy archive sha256 is malformed")
    x = sect("pgx", ["module", "version", "commit", "module_h1", "gomod_h1"])
    if x:
        if x["module"] != "github.com/jackc/pgx/v5":
            p.append("pgx module is not github.com/jackc/pgx/v5")
        if not re.fullmatch(r"[0-9a-f]{40}", str(x["commit"])):
            p.append("pgx commit is malformed")
        for k in ("module_h1", "gomod_h1"):
            if not re.fullmatch(r"h1:[A-Za-z0-9+/]{43}=", str(x[k])):
                p.append("pgx %s is malformed" % k)
    mods = pins.get("go_modules")
    if not isinstance(mods, list) or not mods or not all(isinstance(m, dict) and set(m) == {"module", "version"} for m in mods):
        p.append("go_modules must be a non-empty list of {module, version}")
        mods = []
    pg = sect("postgres", ["repository", "tag", "manifest_digest", "children", "reference", "data_path"])
    if pg:
        if not DIGEST.fullmatch(str(pg["manifest_digest"])):
            p.append("postgres manifest digest is malformed")
        kids = pg["children"]
        if not isinstance(kids, dict) or set(kids) != {"linux/amd64", "linux/arm64"} or not all(DIGEST.fullmatch(str(v)) for v in kids.values()):
            p.append("postgres children must be exactly linux/amd64 and linux/arm64 digests")
        elif len(set(kids.values())) != 2 or pg["manifest_digest"] in kids.values():
            p.append("postgres child digests must be distinct from each other and from the manifest digest")
        if pg["repository"] != "docker.io/library/postgres" or pg["tag"] != "17.12":
            p.append("postgres must be docker.io/library/postgres:17.12")
        if pg["reference"] != "%s:%s@%s" % (pg["repository"], pg["tag"], pg["manifest_digest"]):
            p.append("postgres reference is not repository:tag@manifest-digest")
        if pg["data_path"] != "/var/lib/postgresql/data":
            p.append("postgres data path is not /var/lib/postgresql/data")
    f = sect("fixture", ["name_prefix", "owner_label", "owner_value", "run_label", "tmpfs_size", "memory", "cpus", "pids_limit"])
    if f and (f["name_prefix"] != "agentplane-p2t3-" or f["tmpfs_size"] != "512m" or f["memory"] != "1g" or f["cpus"] != "1" or f["pids_limit"] != 256):
        p.append("fixture limits/names differ from the approved plan (512m tmpfs, 1g, 1 CPU, 256 PIDs, agentplane-p2t3-)")
    i = sect("integration", ["package", "tag", "test_timeout", "coverage_package_suffix", "coverage_minimum_percent"])
    if i and (i["package"] != "./internal/gateway/budget" or i["tag"] != "budgetintegration" or i["test_timeout"] != "8m"
              or not isinstance(i["coverage_minimum_percent"], (int, float)) or i["coverage_minimum_percent"] < 70):
        p.append("integration package/tag/timeout/coverage floor differ from the approved plan")
    if p:
        return p

    def need_file(rel):
        try:
            return read_text(os.path.join(repo, rel))
        except OSError as exc:
            p.append("cannot read %s: %s" % (rel, exc.strerror))
            return ""

    gomod, gosum, ci, mk = need_file("go.mod"), need_file("go.sum"), need_file(".github/workflows/ci.yml"), need_file("Makefile")
    m = re.search(r"^go (\S+)$", gomod, re.M)
    if not m or m.group(1) != g["version"]:
        p.append("go.mod declares go %s, pins say %s" % (m.group(1) if m else "(none)", g["version"]))
    for mod in [{"module": x["module"], "version": x["version"]}] + mods:
        mm = re.search(r"^\s*(?:require\s+)?%s (\S+)" % re.escape(mod["module"]), gomod, re.M)
        if not mm:
            p.append("go.mod does not require %s" % mod["module"])
        elif mm.group(1) != mod["version"]:
            p.append("go.mod requires %s %s, pins say %s" % (mod["module"], mm.group(1), mod["version"]))
    for suffix, key in (("", "module_h1"), ("/go.mod", "gomod_h1")):
        line = "%s %s%s %s" % (x["module"], x["version"], suffix, x[key])
        if line not in gosum.splitlines():
            p.append("go.sum lacks the pinned pgx checksum line for %s%s" % (x["version"], suffix))
    for var, want in (("GITLEAKS_VERSION", gl["version"]), ("IMAGE_SCANNER_VERSION", t["version"]), ("IMAGE_SCANNER_LINUX_SHA256", t["linux_amd64_archive_sha256"])):
        mm = re.search(r'^  %s: "([^"]*)"$' % var, ci, re.M)
        if not mm or mm.group(1) != want:
            p.append("ci.yml %s is %s, pins say %s" % (var, mm.group(1) if mm else "(missing)", want))
    for var, want in (("GITLEAKS_VERSION", gl["version"]), ("IMAGE_SCANNER_VERSION", t["version"])):
        mm = re.search(r"^%s \?= (\S+)$" % var, mk, re.M)
        if not mm or mm.group(1) != want:
            p.append("Makefile %s is %s, pins say %s" % (var, mm.group(1) if mm else "(missing)", want))
    job = _find_job(ci, "budget-store")
    if job is None:
        p.append("ci.yml has no budget-store job")
    elif not re.search(r"^    timeout-minutes: 15$", job, re.M):
        p.append("the ci.yml budget-store job does not have timeout-minutes: 15")
    return p


def disposition_problems(raw, pins, plat):
    """Return the reasons the owner-controlled image disposition does NOT permit creating a fixture for this
    pinned image on this native platform. An empty list means an APPROVED record matches exactly. The record is
    approval metadata that only Codex/the owner write; this harness only reads it and never decides for them.
    A recorded exception is refused here: executing under an exception needs a separately approved amendment."""
    rec = load_json_bytes(raw)
    if rec is None:
        return ["the image disposition record is not valid JSON"]
    keys = {"schema", "status", "image_index", "native_children", "scan_evidence", "owner_decision", "approved_at",
            "exception", "fixture_creation_permitted"}
    if not isinstance(rec, dict) or set(rec) != keys:
        return ["the image disposition record does not have exactly the keys %s" % ", ".join(sorted(keys))]
    pg, p = pins["postgres"], []
    if rec["schema"] != 1:
        p.append("disposition schema must be 1")
    if rec["status"] != "APPROVED":
        p.append("the image disposition status is %r, not APPROVED" % (rec["status"],))
    if rec["fixture_creation_permitted"] is not True:
        p.append("the image disposition does not permit fixture creation")
    if rec["image_index"] != pg["reference"]:
        p.append("the disposition image index %r is not the pinned reference" % (rec["image_index"],))
    kids = rec["native_children"]
    if not isinstance(kids, dict) or kids.get(plat) != pg["children"].get(plat):
        p.append("the disposition does not name the pinned native child for %s" % plat)
    if not isinstance(rec["scan_evidence"], list) or not rec["scan_evidence"]:
        p.append("the disposition records no scan evidence")
    if not rec["owner_decision"] or not rec["approved_at"]:
        p.append("the disposition has no recorded owner decision and approval time")
    if rec["exception"] is not None:
        p.append("a recorded gate exception cannot be executed without a separately approved plan amendment")
    return p


def load_candidates(path):
    with open(path, "rb") as fh:
        raw = fh.read()
    doc = load_json_bytes(raw)
    if not isinstance(doc, dict):
        raise ValueError("%s is not a JSON object" % path)
    return doc, sha256_bytes(raw)


def validate_candidates(doc, pins):
    """Return problems with the approved candidate manifest (empty means exactly the three approved candidates)."""
    p = []
    if not isinstance(doc, dict) or set(doc) != {"schema", "scope", "candidates"} or doc.get("schema") != 1 or doc.get("scope") != "scan-only":
        return ["the candidate manifest must have exactly schema 1, scope scan-only and candidates"]
    cands = doc["candidates"]
    if not isinstance(cands, dict) or set(cands) != set(CANDIDATE_IDS):
        return ["the candidate manifest must contain exactly the candidates %s" % ", ".join(CANDIDATE_IDS)]
    seen = set()
    for cid in CANDIDATE_IDS:
        c = cands[cid]
        if not isinstance(c, dict) or set(c) != {"repository", "tag", "index", "platforms"}:
            p.append("candidate %s has the wrong keys" % cid)
            continue
        if c["repository"] != "docker.io/library/postgres" or c["tag"] != CANDIDATE_TAGS[cid]:
            p.append("candidate %s is not the approved official tag" % cid)
        if not DIGEST.fullmatch(str(c["index"])):
            p.append("candidate %s index digest is malformed" % cid)
        plats = c["platforms"]
        if not isinstance(plats, dict) or set(plats) != set(PLATFORMS):
            p.append("candidate %s must name exactly linux/amd64 and linux/arm64" % cid)
            continue
        ids = [c["index"]]
        for plat in PLATFORMS:
            d = plats[plat]
            if not isinstance(d, dict) or set(d) != {"child", "config"} or not DIGEST.fullmatch(str(d["child"])) or not DIGEST.fullmatch(str(d["config"])):
                p.append("candidate %s %s needs well-formed child and config digests" % (cid, plat))
                continue
            ids += [d["child"], d["config"]]
        if len(set(ids)) != len(ids):
            p.append("candidate %s reuses a digest for different objects" % cid)
        if seen & set(ids):
            p.append("candidate %s shares a digest with another candidate" % cid)
        seen |= set(ids)
    cur = cands.get("current") or {}
    pg = pins["postgres"]
    if isinstance(cur, dict) and isinstance(cur.get("platforms"), dict):
        same = (cur.get("index") == pg["manifest_digest"] and all(
            (cur["platforms"].get(plat) or {}).get("child") == pg["children"].get(plat) for plat in PLATFORMS))
        if not same:
            p.append("candidate current must be exactly the pinned runtime image")
    return p


def candidate_pg(doc, cid, plat):
    """The postgres pin section and pinned config digest describing one candidate on one platform."""
    c = doc["candidates"][cid]
    pg = {"repository": c["repository"], "tag": c["tag"], "manifest_digest": c["index"],
          "children": {pl: c["platforms"][pl]["child"] for pl in PLATFORMS},
          "reference": "%s:%s@%s" % (c["repository"], c["tag"], c["index"]), "data_path": "/var/lib/postgresql/data"}
    return pg, c["platforms"][plat]["config"]


def go_version_ok(text, want):
    return re.search(r"\bgo%s\b" % re.escape(want), text) is not None


# ======================================================================================================
# Command runner: every child is owned; every command is recorded
# ======================================================================================================
class Result:
    def __init__(self, name, argv, child, output, timed_out, interrupted):
        self.name = name
        self.argv = list(argv)
        self.state = child.state
        self.code = child.exit_code
        self.signal = child.signal_number
        self.escalated = child.escalated
        self.lost_reason = child.lost_reason
        self.output = output
        self.timed_out = timed_out
        self.interrupted = interrupted
        self.child = child

    @property
    def ok(self):
        return self.state == op.State.REAPED and self.code == 0 and not self.timed_out and not self.escalated and not self.interrupted

    def text(self):
        return self.output.decode("utf-8", "replace")

    def describe(self):
        if self.timed_out:
            return "timed out (state %s)" % self.state
        if self.interrupted:
            return "interrupted"
        if self.state != op.State.REAPED:
            return "not collected (%s)" % (self.lost_reason or self.state)
        return "exit %s%s" % (self.code, " after SIGKILL" if self.escalated else "")


class Runner:
    MAX_CAPTURE = 64 << 20

    def __init__(self, owner, logdir=None, workdir=None, term=op.DEFAULT_TERM_SECONDS, kill=op.DEFAULT_KILL_SECONDS):
        if (logdir is None) == (workdir is None):
            raise ValueError("exactly one of logdir or workdir")
        self.owner, self.logdir, self.workdir = owner, logdir, workdir
        self.term, self.kill = term, kill
        self.ledger = []

    def run(self, name, argv, timeout, env, cwd=None, honor_interrupt=True):
        if not re.fullmatch(r"[a-z0-9-]+", name):
            raise ValueError("bad step name %r" % name)
        seq = len(self.ledger) + 1
        rel = "commands/%02d-%s.log" % (seq, name)
        started = utc_now()
        if self.logdir is not None:
            spawn_kw = {"log_path": os.path.join(self.logdir, rel)}
            fd = None
        else:
            fd = self.workdir.create_file("%02d-%s.log" % (seq, name))
            spawn_kw = {"log_fd": fd}
        try:
            with chdir(cwd) if cwd else contextlib.nullcontext():
                child = self.owner.spawn(list(argv), name=name, env=env, **spawn_kw)
        finally:
            if fd is not None:
                os.close(fd)
        timed_out = interrupted = False
        deadline = time.monotonic() + timeout
        while True:
            self.owner.poll(child)
            if child.done:
                break
            if honor_interrupt and self.owner.interrupted is not None:
                interrupted = True
                break
            if time.monotonic() >= deadline:
                timed_out = True
                break
            time.sleep(0.01)
        if not child.done:
            self.owner.shutdown(self.term, self.kill, children=[child])
        output = self._read_all(child)
        res = Result(name, argv, child, output, timed_out, interrupted)
        self.ledger.append({
            "seq": seq, "name": name, "argv": list(argv), "log": rel, "bytes": len(output),
            "exit_code": res.code, "signal": res.signal, "state": res.state, "escalated": res.escalated,
            "timed_out": timed_out, "interrupted": interrupted, "started_utc": started, "ended_utc": utc_now(),
        })
        if interrupted:
            raise Interrupted()
        return res

    def _read_all(self, child):
        chunks, off = [], 0
        while off < self.MAX_CAPTURE:
            block = self.owner.log_read(child, off, 1 << 20)
            if not block:
                break
            chunks.append(block)
            off += len(block)
        return b"".join(chunks)


# ======================================================================================================
# Evidence parsing (shared by the run and --check-evidence, always re-derived from raw bytes)
# ======================================================================================================
COLLECTED_MARKER = "BUDGET-IT-COLLECTED: helpers=all backends=0"


def parse_test_output(data):
    text = data.decode("utf-8", "replace")
    top = {"PASS": [], "FAIL": [], "SKIP": []}
    sub = {"PASS": 0, "FAIL": 0, "SKIP": 0}
    started, final_pass, final_fail, no_tests, panic = set(), False, False, False, False
    for line in text.splitlines():
        m = re.match(r"^=== RUN\s+(\S+)$", line)
        if m and "/" not in m.group(1):
            started.add(m.group(1))
        m = re.match(r"^--- (PASS|FAIL|SKIP): (\S+) \(", line)
        if m:
            top[m.group(1)].append(m.group(2))
            continue
        m = re.match(r"^\s+--- (PASS|FAIL|SKIP): (\S+) \(", line)
        if m:
            sub[m.group(1)] += 1
            continue
        if line == "PASS":
            final_pass = True
        elif line == "FAIL":
            final_fail = True
        if "testing: warning: no tests to run" in line:
            no_tests = True
        if line.startswith("panic:") or line.startswith("fatal error:"):
            panic = True
    finished = set(top["PASS"]) | set(top["FAIL"]) | set(top["SKIP"])
    m = re.search(r"coverage: ([0-9.]+)% of statements", text)
    return {
        "tests_passed": len(top["PASS"]), "tests_failed": len(top["FAIL"]), "tests_skipped": len(top["SKIP"]),
        "subtests_passed": sub["PASS"], "subtests_failed": sub["FAIL"], "subtests_skipped": sub["SKIP"],
        "unfinished": sorted(started - finished), "passed_names": sorted(top["PASS"]),
        "final_pass": final_pass and not final_fail, "no_tests_warning": no_tests, "panic": panic,
        "reported_coverage_percent": float(m.group(1)) if m else None,
    }


def test_output_problems(r):
    p = []
    if r["tests_passed"] < 1:
        p.append("no test passed (a matrix that ran zero tests is not a pass)")
    if r["tests_failed"] or r["subtests_failed"]:
        p.append("%d test(s) and %d subtest(s) failed" % (r["tests_failed"], r["subtests_failed"]))
    if r["tests_skipped"] or r["subtests_skipped"]:
        p.append("%d test(s) and %d subtest(s) were skipped; skips are failures" % (r["tests_skipped"], r["subtests_skipped"]))
    if r["unfinished"]:
        p.append("tests started but did not finish: %s" % ", ".join(r["unfinished"][:5]))
    if not r["final_pass"]:
        p.append("the test binary did not print a final PASS")
    if r["no_tests_warning"]:
        p.append("the test binary reported that there were no tests to run")
    if r["panic"]:
        p.append("the test output contains a panic or fatal error")
    return p


def coverage_of(profile, suffix):
    total = covered = 0
    for line in profile.decode("utf-8", "replace").splitlines():
        m = re.match(r"^(.+):\d+\.\d+,\d+\.\d+ (\d+) (\d+)$", line)
        if m and suffix in m.group(1):
            total += int(m.group(2))
            if int(m.group(3)) > 0:
                covered += int(m.group(2))
    return (100.0 * covered / total if total else 0.0), total


# ======================================================================================================
# Evidence directory
# ======================================================================================================
def prepare_evidence_dir(path, repo, subdirs=("commands", "scan", "integration")):
    if not isinstance(path, str) or not os.path.isabs(path) or path != os.path.normpath(path):
        raise Refused("the evidence directory must be an absolute, normalized path")
    parent = os.path.dirname(path)
    try:
        pst = os.stat(parent)
    except OSError:
        raise Refused("the parent of the evidence directory does not exist")
    if not stat.S_ISDIR(pst.st_mode):
        raise Refused("the parent of the evidence directory is not a directory")
    real, real_repo = os.path.join(os.path.realpath(parent), os.path.basename(path)), os.path.realpath(repo)
    if real == real_repo or real.startswith(real_repo + os.sep):
        raise Refused("the evidence directory must be outside the checkout")
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        st = None
    if st is not None:
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise Refused("the evidence destination exists and is a symlink or not a directory")
        if st.st_uid != os.getuid() or st.st_mode & 0o077:
            raise Refused("the evidence directory must be owned by the current user with no group/other access")
        if os.listdir(path):
            raise Refused("the evidence directory is not empty; a new run needs a fresh private destination")
    else:
        os.mkdir(path, 0o700)
    for sub in subdirs:
        os.mkdir(os.path.join(path, sub), 0o700)
    return real


def write_evidence(root, rel, data):
    if rel.startswith("/") or ".." in rel.split("/") or not rel.endswith(EVIDENCE_SUFFIXES):
        raise ValueError("bad evidence name %r" % rel)
    fd = os.open(os.path.join(root, rel), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view):]
    finally:
        os.close(fd)


def write_json(root, rel, obj):
    write_evidence(root, rel, (json.dumps(obj, indent=2, sort_keys=True) + "\n").encode("utf-8"))


def walk_files(root):
    found, problems = {}, []
    for base, dirs, files in os.walk(root, followlinks=False):
        for d in list(dirs):
            if os.path.islink(os.path.join(base, d)):
                problems.append("symlinked directory %s" % os.path.relpath(os.path.join(base, d), root))
                dirs.remove(d)
        for f in files:
            full = os.path.join(base, f)
            st = os.lstat(full)
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            if not stat.S_ISREG(st.st_mode):
                problems.append("%s is not a regular file" % rel)
            else:
                found[rel] = full
    return found, problems


def build_index(root, run_id):
    files, problems = walk_files(root)
    if problems:
        raise StepFailure("; ".join(problems))
    entries = []
    for rel in sorted(files):
        if rel == "INDEX.json":
            continue
        entries.append({"path": rel, "bytes": os.path.getsize(files[rel]), "sha256": sha256_file(files[rel])})
    return {"schema": 1, "run_id": run_id, "file_count": len(entries), "files": entries}


# ======================================================================================================
# Configuration (the test seam; the CLI exposes none of it)
# ======================================================================================================
class Config:
    def __init__(self, repo=REPO, pins_path=PINS_FILE, evidence=None, env=None, tmpdir=None, machine=None, out=None):
        self.repo = repo
        self.pins_path = pins_path
        self.evidence = evidence
        self.env = dict(os.environ) if env is None else dict(env)
        self.tmpdir = tmpdir
        self.machine = machine if machine is not None else platform.machine()
        self.out = out or sys.stdout
        self.term = op.DEFAULT_TERM_SECONDS
        self.kill = op.DEFAULT_KILL_SECONDS
        self.scan_deadline = SCAN_DEADLINE_SECONDS
        self.t = {"git": 60, "tool": 60, "docker": 120, "pull": 900, "manifest": 180, "scan": 1500, "build": 1200,
                  "test": 600, "create": 120, "ready_interval": 2.0, "ready_tries": 45, "ready_each": 20, "stop": 90}


# ======================================================================================================
# The lifecycle
# ======================================================================================================
class Lifecycle:
    def __init__(self, cfg, pins, pins_sha):
        self.cfg, self.pins, self.pins_sha = cfg, pins, pins_sha
        self.out = cfg.out
        self.owner = None
        self.wd = None
        self.runner = None
        self.root = None
        self.failures = []
        self.steps_done = []
        self.run_id = "%s-%s" % (datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d%H%M%S"), secrets.token_hex(4))
        self.docker_env = None
        self.arch = None
        self.endpoint_kind = None
        self.password = secrets.token_hex(16)
        self.image_id = None
        self.container = None            # recorded 64-hex container ID
        self.container_name = "%s%s" % (pins["fixture"]["name_prefix"], self.run_id)
        self.created_ambiguous = False
        self.deadline = None
        self.port = None
        self.test_child = None
        self.test_started = False
        self.test_output = ''
        self.obs = {"source": {}, "tools": {}, "pins": {}, "gate": {"status": "not-run"}, "fixture": {}, "integration": {}}
        self.cleanup_info = {"container": "none", "workdir": "none"}
        self.output_failed = False

    # ---- plumbing ------------------------------------------------------------------------
    def say(self, msg):
        try:
            print("budget-store: " + msg, file=self.out, flush=True)
        except (OSError, ValueError):
            self.output_failed = True

    def fail(self, msg):
        raise StepFailure(msg)

    def check_interrupt(self):
        if self.owner.interrupted is not None:
            raise Interrupted()

    source_files = SOURCE_FILES

    def cmd(self, name, argv, timeout, env, cwd=None, honor=True):
        self.check_interrupt() if honor else None
        if self.deadline is not None:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                self.fail("the absolute deadline passed before %s; the evidence is incomplete" % name)
            timeout = min(timeout, remaining)
        res = self.runner.run(name, argv, timeout, env, cwd=cwd, honor_interrupt=honor)
        return res

    def must(self, name, argv, timeout, env, cwd=None):
        res = self.cmd(name, argv, timeout, env, cwd)
        if not res.ok:
            tail = res.text().strip()[-600:]
            self.fail("%s failed: %s: %s" % (name, res.describe(), tail))
        self.steps_done.append(name)
        return res

    def base_env(self):
        return pick(self.cfg.env, BASE_ENV)

    # ---- stages ---------------------------------------------------------------------------
    def source_identity(self):
        c = self.cfg
        env, t = self.base_env(), c.t["git"]
        head = self.must("source-head", ["git", "rev-parse", "HEAD"], t, env, c.repo).text().strip()
        tree = self.must("source-tree", ["git", "rev-parse", "HEAD^{tree}"], t, env, c.repo).text().strip()
        status = self.must("source-status", ["git", "status", "--porcelain=v1", "--untracked-files=all"], t, env, c.repo).text()
        if status.strip():
            self.fail("the checkout is not clean; the tested source must be exactly a commit")
        base = self.pins["baseline"]["sha"]
        self.must("source-baseline", ["git", "merge-base", "--is-ancestor", base, "HEAD"], t, env, c.repo)
        if not re.fullmatch(r"[0-9a-f]{40}", head) or not re.fullmatch(r"[0-9a-f]{40}", tree):
            self.fail("git returned a malformed head or tree identity")
        files = {rel: sha256_file(os.path.join(c.repo, rel)) for rel in self.source_files}
        self.obs["source"] = {"head": head, "tree": tree, "clean": True, "baseline": base, "baseline_ancestor": True,
                              "pins_sha256": self.pins_sha, "files": files}

    def tool_identity(self):
        c = self.cfg
        env = self.base_env()
        goenv = dict(pick(c.env, GO_ENV), GOTOOLCHAIN="local", GOFLAGS="-mod=readonly")
        t = c.t["tool"]
        for tool in ("go", "trivy", "docker"):
            if shutil.which(tool, path=env.get("PATH")) is None:
                self.fail("required tool %r was not found on PATH" % tool)
        goout = self.must("tool-go", ["go", "version"], t, goenv, c.repo).text().strip()
        if not go_version_ok(goout, self.pins["go"]["version"]):
            self.fail("go identity %r does not match the pinned %s" % (goout, self.pins["go"]["version"]))
        tv = self.must("tool-trivy", ["trivy", "--version"], t, env).text()
        if not re.search(r"^Version:\s*%s\s*$" % re.escape(self.pins["trivy"]["version"]), tv, re.M):
            self.fail("trivy identity does not match the pinned %s" % self.pins["trivy"]["version"])
        un = self.must("tool-uname", ["uname", "-srm"], t, env).text().strip()
        bins = {}
        for tool in ("go", "trivy", "docker", "gitleaks"):
            found = shutil.which(tool, path=env.get("PATH"))
            if found:
                bins[tool] = {"sha256": sha256_file(found)}
        self.obs["tools"] = {"go": goout, "trivy": tv.strip().splitlines()[0] if tv.strip() else "", "uname": un,
                             "python": sys.version.split()[0], "binaries": bins}
        self.goenv = goenv

    def docker_endpoint(self):
        c = self.cfg
        env = pick(c.env, BASE_ENV + ("DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG"))
        host = env.get("DOCKER_HOST")
        if host is None:
            host = self.must("docker-context", ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
                             c.t["docker"], env).text().strip()
        m = re.fullmatch(r"unix://(/[^\s\0]+)", host or "")
        if not m:
            self.fail("the Docker endpoint is not a local absolute Unix-socket path; remote endpoints are refused")
        try:
            mode = os.stat(m.group(1)).st_mode
        except OSError:
            self.fail("the Docker socket does not exist")
        if not stat.S_ISSOCK(mode):
            self.fail("the Docker endpoint path is not a Unix socket")
        self.endpoint = host
        self.endpoint_kind = "unix-socket"

    def private_files(self):
        wd = self.wd
        for name, body in (("config.json", b"{}\n"), ("fixture.env", ("POSTGRES_PASSWORD=%s\n" % self.password).encode()),
                           ("admin.pw", (self.password + "\n").encode())):
            fd = wd.create_file(name)
            try:
                os.write(fd, body)
            finally:
                os.close(fd)
        self.docker_env = dict(self.base_env(), DOCKER_HOST=self.endpoint, DOCKER_CONFIG=wd.path)
        self.docker_env.pop("DOCKER_CONTEXT", None)

    def platform_check(self):
        c, d = self.cfg, self.docker_env
        raw = self.must("tool-docker", ["docker", "version", "--format", VER_FMT], c.t["docker"], d).text()
        v = load_json_bytes(raw.encode())
        if not isinstance(v, dict):
            self.fail("docker version output is not the expected record")
        arch = norm_arch(c.machine)
        if v.get("os") != "linux" or v.get("arch") not in ("amd64", "arm64") or v.get("arch") != arch:
            self.fail("the Docker daemon platform %s/%s is not native linux/%s; translated or unknown platforms are refused" % (
                v.get("os"), v.get("arch"), arch or c.machine))
        self.arch = arch
        self.obs["tools"]["docker_client"] = v.get("client")
        self.obs["tools"]["docker_server"] = v.get("server")
        self.obs["tools"]["docker_platform"] = "linux/%s" % arch

    def image_stage(self):
        plat = self.resolve_image(self.pins["postgres"])
        self.scan_image()
        self.disposition_guard(plat)

    def resolve_image(self, pg, configs=None):
        """Pull the pinned reference for this native platform and verify its index, native child and config identity.
        Returns the platform. `configs`, when given, maps a platform to the config digest it must have."""
        c, d = self.cfg, self.docker_env
        ref, plat = pg["reference"], "linux/%s" % self.arch
        self.must("image-pull", ["docker", "pull", "--platform", plat, ref], c.t["pull"], d)
        rec = load_json_bytes(self.must("image-inspect", ["docker", "image", "inspect", "--format", IMG_FMT, ref], c.t["docker"], d).output)
        if not isinstance(rec, dict) or not DIGEST.fullmatch(str(rec.get("id"))):
            self.fail("image inspection did not return a sha256 image ID")
        if "%s/%s" % (rec.get("os"), rec.get("arch")) != plat:
            self.fail("the pulled image is %s/%s, want %s" % (rec.get("os"), rec.get("arch"), plat))
        digests = rec.get("repo_digests") or []
        if not any(isinstance(x, str) and x.endswith("@" + pg["manifest_digest"]) for x in digests):
            self.fail("the pulled image does not carry the pinned manifest digest %s" % pg["manifest_digest"])
        idx = load_json_bytes(self.must("image-manifest-index", ["docker", "manifest", "inspect", "%s@%s" % (pg["repository"], pg["manifest_digest"])],
                                        c.t["manifest"], d).output)
        child = None
        for m in (idx or {}).get("manifests", []) if isinstance(idx, dict) else []:
            pf = m.get("platform", {}) if isinstance(m, dict) else {}
            if pf.get("os") == "linux" and pf.get("architecture") == self.arch:
                child = m.get("digest")
                break
        if child != pg["children"][plat]:
            self.fail("the registry's %s child is %s, pinned %s" % (plat, child, pg["children"][plat]))
        cm = load_json_bytes(self.must("image-manifest-child", ["docker", "manifest", "inspect", "%s@%s" % (pg["repository"], child)],
                                       c.t["manifest"], d).output)
        config_digest = ((cm or {}).get("config") or {}).get("digest") if isinstance(cm, dict) else None
        kind = {config_digest: "config-digest", child: "child-manifest-digest", pg["manifest_digest"]: "index-digest"}.get(rec["id"])
        if not DIGEST.fullmatch(str(config_digest)) or kind is None:
            self.fail("the local image ID %s matches neither the pinned config, child nor manifest identity" % rec["id"])
        if configs is not None and config_digest != configs.get(plat):
            self.fail("the registry's %s config is %s, pinned %s" % (plat, config_digest, configs.get(plat)))
        self.image_id = rec["id"]
        self.obs["pins"] = {"reference": ref, "manifest_digest": pg["manifest_digest"], "platform": plat, "child_digest": child,
                            "config_digest": config_digest, "image_id": rec["id"], "image_id_matches": kind,
                            "repo_digests": digests, "pins_sha256": self.pins_sha}
        return plat

    def disposition_guard(self, plat):
        """After the unchanged gate passed and before ANYTHING (build, container, database) is created, require the
        owner's APPROVED disposition for exactly this index/child/platform. Pending, missing or mismatched means
        no fixture; the scan is never skipped while waiting."""
        path = os.path.join(self.cfg.repo, DISPOSITION_FILE)
        try:
            raw = read_bytes(path)
            problems = disposition_problems(raw, self.pins, plat)
            digest = sha256_bytes(raw)
        except OSError as exc:
            problems, digest = ["the image disposition record cannot be read: %s" % exc.strerror], None
        self.obs["gate"]["disposition"] = {"file": DISPOSITION_FILE, "sha256": digest, "status": "approved" if not problems else "not-approved"}
        if problems:
            self.fail("the owner image disposition does not permit creating a database; none was created: " + "; ".join(problems))
        self.steps_done.append("image-disposition")

    def scan_image(self):
        c = self.cfg
        env = dict(pick(c.env, SCAN_ENV), DOCKER_HOST=self.endpoint, DOCKER_CONFIG=self.wd.path,
                   SCAN_TRIVY_VERSION=self.pins["trivy"]["version"], SCAN_EVIDENCE_DIR=os.path.join(self.root, "scan"))
        res = self.cmd("image-scan", [os.path.join(c.repo, "scripts", "scan-mock-image.sh"), self.image_id], c.t["scan"], env)
        self.obs["gate"] = {"scanner_exit": res.code, "scanner_state": res.state}
        if not res.ok:
            self.obs["gate"]["status"] = "fail"
            self.fail("the image vulnerability gate did not pass (%s); no database was created: %s" % (res.describe(), res.text().strip()[-600:]))
        for name in ("trivy-report.json", "trivy-version.json", "scan.log"):
            if not os.path.isfile(os.path.join(self.root, "scan", name)):
                self.obs["gate"]["status"] = "fail"
                self.fail("the scanner exited 0 but scan/%s is missing: incomplete scan evidence" % name)
        ver = load_json_bytes(read_bytes(os.path.join(self.root, "scan", "trivy-version.json")))
        if not isinstance(ver, dict) or ver.get("Version") != self.pins["trivy"]["version"]:
            self.obs["gate"]["status"] = "fail"
            self.fail("scan/trivy-version.json does not record Trivy %s" % self.pins["trivy"]["version"])
        self.obs["gate"].update({"status": "pass", "image_id": self.image_id, "scanner": "scripts/scan-mock-image.sh",
                                 "trivy_version": ver.get("Version")})
        self.steps_done.append("image-scan")

    def build_test_binary(self):
        c = self.cfg
        i = self.pins["integration"]
        binary = self.wd.file_path("budget.test")
        self.binary = binary
        self.must("test-build", ["go", "test", "-tags=" + i["tag"], "-race", "-cover", "-c", "-o", binary, i["package"]],
                  c.t["build"], self.goenv, c.repo)
        try:
            self.wd.adopt_file("budget.test")
        except (OSError, ow.WorkdirError) as exc:
            self.fail("the test binary was not produced: %s" % exc)

    def create_fixture(self):
        c, d, f = self.cfg, self.docker_env, self.pins["fixture"]
        argv = ["docker", "create", "--pull", "never", "--name", self.container_name,
                "--label", "%s=%s" % (f["owner_label"], f["owner_value"]), "--label", "%s=%s" % (f["run_label"], self.run_id),
                "--restart", "no", "--tmpfs", "%s:size=%s" % (self.pins["postgres"]["data_path"], f["tmpfs_size"]),
                "--memory", f["memory"], "--cpus", f["cpus"], "--pids-limit", str(f["pids_limit"]),
                "--publish", "127.0.0.1::5432", "--env-file", self.wd.file_path("fixture.env"), self.pins["postgres"]["reference"]]
        # Ambiguous until a usable ID is recorded: an interrupt or crash inside docker create must not look like "no fixture".
        self.created_ambiguous = True
        res = self.cmd("fixture-create", argv, c.t["create"], d)
        out = res.text().strip()
        if not res.ok or not re.fullmatch(r"[0-9a-f]{64}", out):
            self.fail("docker create gave no usable container ID (%s); the container %s may exist and is NOT removed by name; inspect it manually" % (
                res.describe(), self.container_name))
        self.container = out
        self.created_ambiguous = False
        self.steps_done.append("fixture-create")
        info = self.inspect_container("fixture-inspect", honor=True)
        self.verify_container(info, creating=True)
        self.must("fixture-start", ["docker", "start", self.container], c.t["docker"], d)

    def inspect_container(self, name, honor=True):
        c = self.cfg
        res = self.cmd(name, ["docker", "container", "inspect", "--format", CTR_FMT, self.container], c.t["docker"], self.docker_env, honor=honor)
        info = load_json_bytes(res.output) if res.ok else None
        if not isinstance(info, dict):
            raise StepFailure("%s failed: %s" % (name, res.describe()))
        return info

    def identity_problems(self, info):
        f = self.pins["fixture"]
        bad = []
        labels = info.get("labels") or {}
        if info.get("id") != self.container:
            bad.append("the container ID changed")
        if info.get("name") != "/" + self.container_name:
            bad.append("the container name is not the one this run created")
        if labels.get(f["owner_label"]) != f["owner_value"] or labels.get(f["run_label"]) != self.run_id:
            bad.append("the owner/run labels do not match this run")
        if info.get("image") != self.image_id:
            bad.append("the container image is not the verified image")
        return bad

    def verify_container(self, info, creating=False):
        f = self.pins["fixture"]
        bad = self.identity_problems(info)
        if info.get("mounts"):
            bad.append("the container has mounts or volumes")
        if info.get("binds"):
            bad.append("the container has host binds")
        tmpfs = info.get("tmpfs") or {}
        opts = tmpfs.get(self.pins["postgres"]["data_path"], "")
        mm = re.search(r"(?:^|,)size=([^,]+)", opts)
        if set(tmpfs) != {self.pins["postgres"]["data_path"]} or not mm or parse_size(mm.group(1)) != 512 << 20:
            bad.append("the data directory is not exactly one 512 MiB tmpfs")
        if info.get("restart") not in ("", "no", None):
            bad.append("a restart policy is set")
        if info.get("memory") != 1 << 30 or info.get("nano_cpus") != 10 ** 9 or info.get("pids") != 256:
            bad.append("memory/CPU/PID limits differ from 1 GiB / 1 CPU / 256")
        if bad:
            raise StepFailure("; ".join(bad))
        self.obs["fixture"].update({"container_id": self.container, "name": self.container_name, "run_id": self.run_id,
                                    "labels": {f["owner_label"]: f["owner_value"], f["run_label"]: self.run_id},
                                    "image_id": self.image_id, "tmpfs": {self.pins["postgres"]["data_path"]: "512 MiB"},
                                    "limits": {"memory": "1 GiB", "cpus": 1, "pids": 256}, "mounts": [], "restart": "no"})

    def start_and_ready(self):
        c, d = self.cfg, self.docker_env
        res = self.must("fixture-port", ["docker", "port", self.container, "5432/tcp"], c.t["docker"], d)
        lines = [l.strip() for l in res.text().splitlines() if l.strip()]
        m = re.fullmatch(r"127\.0\.0\.1:(\d+)", lines[0]) if len(lines) == 1 else None
        if not m or not (0 < int(m.group(1)) < 65536):
            self.fail("the published address is not exactly one 127.0.0.1 daemon-assigned port: %r" % lines)
        self.port = int(m.group(1))
        self.obs["fixture"]["host"], self.obs["fixture"]["port"] = "127.0.0.1", self.port
        for n in range(1, c.t["ready_tries"] + 1):
            r = self.cmd("fixture-ready-%02d" % n, ["docker", "exec", self.container, "pg_isready", "-h", "127.0.0.1", "-p", "5432", "-U", "postgres"],
                         c.t["ready_each"], d)
            if r.ok:
                self.obs["fixture"]["ready_attempts"] = n
                self.steps_done.append("fixture-ready")
                return
            if r.state != op.State.REAPED:
                self.fail("a readiness probe was not collected (%s)" % r.describe())
            time.sleep(c.t["ready_interval"])
        self.fail("the database never became ready")

    def run_tests(self):
        c, i = self.cfg, self.pins["integration"]
        profile = self.wd.file_path("budget.cover")
        env = dict(self.base_env(), BUDGET_IT_HOST="127.0.0.1", BUDGET_IT_PORT=str(self.port), BUDGET_IT_ADMIN_USER="postgres",
                   BUDGET_IT_PASSWORD_FILE=self.wd.file_path("admin.pw"))
        self.obs["integration"]["environment"] = {k: v for k, v in env.items() if k.startswith("BUDGET_IT_")}
        argv = [self.binary, "-test.v", "-test.count=1", "-test.timeout=" + i["test_timeout"], "-test.coverprofile=" + profile]
        self.test_started = True
        res = self.cmd("test-run", argv, c.t["test"], env, os.path.join(c.repo, *i["package"][2:].split("/")))
        self.test_child = res.child
        self.test_output = res.text()
        parsed = parse_test_output(res.output)
        self.obs["integration"]["parsed"] = parsed
        try:
            self.wd.adopt_file("budget.cover")
            fd = self.wd.open_read("budget.cover")
            with os.fdopen(fd, "rb") as fh:
                profile_bytes = fh.read()
            write_evidence(self.root, "integration/coverage.txt", profile_bytes)
            pct, total = coverage_of(profile_bytes, i["coverage_package_suffix"])
            self.obs["integration"]["coverage"] = {"percent": round(pct, 2), "statements": total, "minimum": i["coverage_minimum_percent"]}
        except (OSError, ow.WorkdirError) as exc:
            self.obs["integration"]["coverage"] = {"error": str(exc)}
            pct, total = 0.0, 0
        if not res.ok:
            self.fail("the integration test binary failed: %s" % res.describe())
        problems = test_output_problems(parsed)
        if total == 0:
            problems.append("the coverage profile has no budget-package statements")
        elif pct < i["coverage_minimum_percent"]:
            problems.append("budget-package coverage %.1f%% is below %.1f%%" % (pct, i["coverage_minimum_percent"]))
        if problems:
            self.fail("integration matrix not accepted: " + "; ".join(problems))
        self.steps_done.append("test-run")

    # ---- cleanup --------------------------------------------------------------------------
    def helpers_confirmed_collected(self):
        """The test binary spawns its own database clients (helper processes). Destroying the fixture or the private
        files is safe only on positive proof that it collected them: the binary exited by itself (never signalled or
        escalated) and its TestMain printed the collection marker after its leak check passed. Reaping the binary alone
        proves nothing about helpers it could not reap itself after a forced termination."""
        if not self.test_started:
            return True
        tc = self.test_child
        if tc is None or tc.state != op.State.REAPED or tc.escalated or tc.signal_number is not None:
            return False
        return COLLECTED_MARKER in (self.test_output or "")

    def cleanup(self):
        info = self.cleanup_info
        c, d = self.cfg, self.docker_env
        try:
            self.owner.shutdown(self.cfg.term, self.cfg.kill)
            for ch in self.owner.children:
                if ch.state == op.State.LOST:
                    self.failures.append("cleanup: %s lost ownership (%s); it was not signalled again and may still be running" % (ch.name, ch.lost_reason))
                elif ch.state != op.State.REAPED:
                    self.failures.append("cleanup: %s was not collected; cleanup is incomplete and it may still be running" % ch.name)
        except BaseException as exc:
            self.failures.append("cleanup: shutdown raised %s: %s" % (type(exc).__name__, exc))
        children = self.owner.children
        all_reaped = all(ch.state == op.State.REAPED for ch in children)
        readers_collected = all_reaped and self.helpers_confirmed_collected()
        removed = True
        if self.container is not None:
            removed = False
            if not readers_collected:
                info["container"] = "RETAINED: test readers/writers not confirmed collected"
                self.failures.append("cleanup incomplete: the test process was not confirmed collected, so the fixture container %s and the private files were RETAINED for inspection" % self.container)
            else:
                removed = self.remove_fixture()
        elif self.created_ambiguous:
            removed = False
            info["container"] = "ambiguous: creation outcome unknown, not removed by name"
            self.failures.append("cleanup incomplete: docker create did not give a confirmed container ID, so a fixture named %s may exist; the private files were RETAINED for inspection and nothing was removed by name" % self.container_name)
        try:
            self.owner.close()
        except BaseException as exc:
            self.failures.append("cleanup: closing capture descriptors raised %s" % exc)
        if self.wd is not None:
            try:
                if all_reaped and removed:
                    r = self.wd.cleanup()
                    info["workdir"] = "removed" if r.ok else "RETAINED"
                    if not r.ok:
                        self.failures.extend("cleanup: " + x for x in r.failures)
                else:
                    info["workdir"] = "RETAINED"
                    self.failures.append("cleanup incomplete: private working directory %s was RETAINED (a child or the fixture is not confirmed gone)" % self.wd.path)
            except BaseException as exc:
                self.failures.append("cleanup: workdir raised %s: %s" % (type(exc).__name__, exc))
            finally:
                self.wd._close_all()

    def remove_fixture(self):
        c, d, info = self.cfg, self.docker_env, self.cleanup_info
        fx = self.obs["fixture"]
        try:
            current = self.inspect_container("fixture-verify", honor=False)
            bad = self.identity_problems(current)
            if bad:
                raise StepFailure("; ".join(bad))
        except BaseException as exc:
            info["container"] = "RETAINED: identity not verified"
            self.failures.append("cleanup refused: the container %s could not be verified as this run's fixture (%s); it was NOT stopped or removed" % (self.container, exc))
            return False
        stop = self.cmd("fixture-stop", ["docker", "stop", "--time", "10", self.container], c.t["stop"], d, honor=False)
        rm = self.cmd("fixture-remove", ["docker", "rm", self.container], c.t["stop"], d, honor=False)
        absent = self.cmd("fixture-absent", ["docker", "container", "inspect", "--format", "{{.Id}}", self.container], c.t["docker"], d, honor=False)
        lst = self.cmd("fixture-absent-list", ["docker", "ps", "-a", "-q", "--no-trunc", "--filter", "id=" + self.container], c.t["docker"], d, honor=False)
        gone = (absent.state == op.State.REAPED and absent.code not in (0, None) and "no such" in absent.text().lower()
                and lst.ok and not lst.text().strip())
        fx["cleanup"] = {"stop_exit": stop.code, "remove_exit": rm.code, "absent_inspect_exit": absent.code,
                         "absent_list_empty": bool(lst.ok and not lst.text().strip()), "absent_verified": bool(gone and stop.ok and rm.ok)}
        if stop.ok and rm.ok and gone:
            info["container"] = "removed and absence verified"
            return True
        info["container"] = "RETAINED or unverified"
        self.failures.append("cleanup failed: stop %s, remove %s, absence %s; fixture container %s may still exist" % (
            stop.describe(), rm.describe(), "verified" if gone else "NOT verified", self.container))
        return False

    # ---- orchestration -----------------------------------------------------------------------
    def sequence(self):
        self.source_identity()
        self.tool_identity()
        self.docker_endpoint()
        self.private_files()
        self.platform_check()
        self.image_stage()
        self.build_test_binary()
        self.create_fixture()
        self.start_and_ready()
        self.run_tests()

    def run(self):
        interrupted = False
        try:
            try:
                self.sequence()
            except Interrupted:
                interrupted = True
            except StepFailure as exc:
                self.failures.append(str(exc))
            except BaseException as exc:
                self.failures.append("unexpected %s: %s" % (type(exc).__name__, exc))
                self.say("unexpected error:\n" + "".join(traceback.format_exception(type(exc), exc, exc.__traceback__)))
        finally:
            self.cleanup()
        return self.finish(interrupted)

    def finish(self, interrupted):
        if interrupted:
            self.failures.append("interrupted by signal %s" % self.owner.interrupted)
        status = "PASS" if not self.failures else "FAIL"
        try:
            status = self.write_all(status)
        except BaseException as exc:
            self.say("FAIL: could not write the evidence: %s: %s" % (type(exc).__name__, exc))
            return self.owner.interrupt_exit_code if interrupted and self.owner.interrupt_exit_code else 1
        self.say("%s: %s" % (status, "; ".join(self.failures) if self.failures else "all required steps passed"))
        code = 0 if status == "PASS" else (self.owner.interrupt_exit_code if interrupted else 1)
        if self.output_failed:
            return code if code else 1
        if status == "PASS":
            problems = check_evidence(self.root, self.cfg, require_head=True)
            if problems:
                for pr in problems:
                    self.say("evidence check: " + pr)
                return 1
            self.say("evidence verified: %s" % self.root)
        return code

    def write_all(self, status):
        root = self.root
        self.integration_results()
        write_json(root, "source.json", self.obs["source"])
        write_json(root, "tools.json", self.obs["tools"])
        write_json(root, "pins-observed.json", self.obs["pins"])
        write_json(root, "image-gate.json", self.obs["gate"])
        fx = dict(self.obs["fixture"], cleanup_summary=self.cleanup_info)
        fx.setdefault("cleanup", {"absent_verified": False})
        write_json(root, "fixture.json", fx)
        write_json(root, "commands.json", {"schema": 1, "commands": self.runner.ledger})
        leak = self.credential_scan()
        if leak:
            self.failures.append(leak)
            status = "FAIL"
        write_json(root, "RESULT.json", {"schema": 1, "run_id": self.run_id, "status": status, "failures": self.failures,
                                         "steps_completed": self.steps_done, "finished_utc": utc_now(),
                                         "lifecycle": "1 of the 2 approved local lifecycles is consumed by any run that reaches docker create"})
        write_json(root, "INDEX.json", build_index(root, self.run_id))
        return status

    def integration_results(self):
        ig = self.obs["integration"]
        write_json(self.root, "integration/results.json", {"schema": 1, "parsed": ig.get("parsed"), "coverage": ig.get("coverage"),
                                                           "environment": ig.get("environment")})
        if not os.path.exists(os.path.join(self.root, "integration", "coverage.txt")):
            pass   # absent on failure paths: the run is FAIL and --check-evidence reports the missing file

    def credential_scan(self):
        files, _ = walk_files(self.root)
        needle = self.password.encode()
        for rel, full in sorted(files.items()):
            with open(full, "rb") as fh:
                data = fh.read()
            if needle in data:
                return "credential hygiene failure: the fixture password appears in %s; do not commit this evidence directory" % rel
        return None


# ======================================================================================================
# Evidence verification
# ======================================================================================================
EXPORT_WRAPPER = "export-manifest.json"
EXPORT_SECRET_CHECK_FIELDS = {"tool", "version", "status"}


def verify_export_wrapper(root, files, kind):
    """The one permitted wrapper around a raw evidence directory is export-manifest.json written by
    scripts/export-budget-evidence.py. It must describe a complete export of this kind, and its inventory must name
    exactly the other files on disk with their byte lengths and SHA-256 values (strict: no extra, missing, duplicate or
    altered file, no withheld or excluded entry). Schema 1 is the historical layout (no secret-check record); schema 2
    must also record a passed secret check. Returns problems."""
    problems = []
    m = load_json_bytes(read_bytes(files[EXPORT_WRAPPER]))
    if not isinstance(m, dict):
        return ["%s is not a JSON object" % EXPORT_WRAPPER]
    if m.get("schema") not in (1, 2) or m.get("kind") != kind:
        problems.append("%s is not a schema 1 or 2 export of kind %s" % (EXPORT_WRAPPER, kind))
    if m.get("complete") is not True or m.get("evidence_directory_present") is not True or m.get("missing_expected") != [] \
            or m.get("withheld") != [] or m.get("excluded") != []:
        problems.append("%s does not describe a complete export (complete, nothing missing, withheld or excluded)" % EXPORT_WRAPPER)
    if m.get("schema") == 2:
        sc = m.get("secret_check")
        if not isinstance(sc, dict) or set(sc) != EXPORT_SECRET_CHECK_FIELDS or sc.get("status") != "passed":
            problems.append("%s does not record a passed secret check" % EXPORT_WRAPPER)
    inv = m.get("files")
    if not isinstance(inv, list):
        return problems + ["%s has no file inventory" % EXPORT_WRAPPER]
    listed, seen = {}, set()
    for e in inv:
        if not isinstance(e, dict) or set(e) != {"path", "bytes", "sha256"} or not isinstance(e["path"], str):
            problems.append("%s has a malformed inventory entry" % EXPORT_WRAPPER)
            continue
        if e["path"] in seen:
            problems.append("%s lists %s more than once" % (EXPORT_WRAPPER, e["path"]))
        seen.add(e["path"])
        listed[e["path"]] = e
    on_disk = set(files) - {EXPORT_WRAPPER}
    for path in sorted(on_disk - set(listed)):
        problems.append("%s exists but is not in the %s inventory" % (path, EXPORT_WRAPPER))
    for path in sorted(set(listed) - on_disk):
        problems.append("%s is in the %s inventory but missing from the directory" % (path, EXPORT_WRAPPER))
    for path in sorted(on_disk & set(listed)):
        raw = read_bytes(files[path])
        if listed[path]["bytes"] != len(raw) or listed[path]["sha256"] != sha256_bytes(raw):
            problems.append("%s does not match its %s inventory entry (altered or truncated)" % (path, EXPORT_WRAPPER))
    return problems


def read_indexed(root, required, wrapper_kind=None):
    """Verify an evidence directory against its INDEX.json (path, byte length, sha256 of every file; no missing, extra,
    duplicate, truncated or disallowed file; no credential-shaped content) and return ({path: bytes}, problems).
    With wrapper_kind, a downloaded export is accepted: export-manifest.json is verified strictly (see
    verify_export_wrapper) and is then the only file allowed outside INDEX.json."""
    problems = []

    def bad(msg):
        problems.append(msg)

    if not os.path.isabs(root) or not os.path.isdir(root) or os.path.islink(root):
        return {}, ["the evidence directory %r is not an absolute real directory" % root]
    files, walk_problems = walk_files(root)
    problems.extend(walk_problems)
    wrapped = {EXPORT_WRAPPER} if wrapper_kind and EXPORT_WRAPPER in files else set()
    if wrapped:
        problems.extend(verify_export_wrapper(root, files, wrapper_kind))
    idx_path = os.path.join(root, "INDEX.json")
    if "INDEX.json" not in files:
        return {}, problems + ["INDEX.json is missing: the evidence is incomplete"]
    index = load_json_bytes(read_bytes(idx_path))
    if not isinstance(index, dict) or index.get("schema") != 1 or not isinstance(index.get("files"), list):
        return {}, problems + ["INDEX.json is malformed"]
    indexed, seen = {}, set()
    for e in index["files"]:
        if not isinstance(e, dict) or set(e) != {"path", "bytes", "sha256"} or not isinstance(e["path"], str):
            bad("INDEX.json has a malformed entry")
            continue
        path = e["path"]
        if path in seen:
            bad("INDEX.json lists %s more than once" % path)
        seen.add(path)
        if path.startswith("/") or ".." in path.split("/") or path == "INDEX.json" or path != os.path.normpath(path):
            bad("INDEX.json lists an unsafe path %r" % path)
            continue
        if not path.endswith(EVIDENCE_SUFFIXES):
            bad("%s has a disallowed extension (only .log, .json, .txt are accepted evidence; .out is git-ignored)" % path)
        indexed[path] = e
    if index.get("file_count") != len(index["files"]):
        bad("INDEX.json file_count does not match its entries")
    for path in sorted(set(files) - set(indexed) - {"INDEX.json"} - wrapped):
        bad("%s exists but is not in INDEX.json" % path)
    for path in sorted(set(indexed) - set(files)):
        bad("%s is in INDEX.json but missing from the directory" % path)
    data = {}
    for path in sorted(set(indexed) & set(files)):
        e = indexed[path]
        raw = read_bytes(files[path])
        data[path] = raw
        if not isinstance(e["bytes"], int) or len(raw) != e["bytes"]:
            bad("%s has %d bytes, the index says %r (truncated or altered)" % (path, len(raw), e["bytes"]))
        if sha256_bytes(raw) != e["sha256"]:
            bad("%s sha256 does not match the index" % path)
        for pat in CREDENTIAL_PATTERNS:
            if pat.search(raw):
                bad("%s contains credential-shaped content" % path)
    for rel in required:
        if rel not in data:
            bad("required evidence file %s is missing" % rel)
    return data, problems


def check_evidence(root, cfg=None, require_head=True):
    cfg = cfg or Config()
    pins, pins_sha = load_pins(cfg.pins_path)
    problems = []

    def bad(msg):
        problems.append(msg)

    data, problems = read_indexed(root, REQUIRED_FILES, wrapper_kind="budget-store")
    if problems:
        return problems

    def js(rel):
        v = load_json_bytes(data[rel])
        if not isinstance(v, dict):
            bad("%s is not a JSON object" % rel)
            return {}
        return v

    result, cmds = js("RESULT.json"), js("commands.json")
    if result.get("status") != "PASS" or result.get("failures"):
        bad("RESULT.json status is %r with failures %r" % (result.get("status"), result.get("failures")))
    index = load_json_bytes(read_bytes(os.path.join(root, "INDEX.json"))) or {}
    if index.get("run_id") != result.get("run_id"):
        bad("INDEX.json and RESULT.json disagree about the run")
    ledger = cmds.get("commands")
    if not isinstance(ledger, list) or not ledger:
        return problems + ["commands.json has no commands"]
    names = [c.get("name") for c in ledger]
    if len(set(names)) != len(names):
        bad("commands.json repeats a step name")
    if [c.get("seq") for c in ledger] != list(range(1, len(ledger) + 1)):
        bad("commands.json sequence numbers are not contiguous")
    for step in REQUIRED_STEPS:
        if step not in names:
            bad("required step %s is missing" % step)
    by = {c.get("name"): c for c in ledger}
    ready = [c for c in ledger if str(c.get("name", "")).startswith("fixture-ready-")]
    if not ready or ready[-1].get("exit_code") != 0:
        bad("the database never reported ready")
    for c in ledger:
        log = c.get("log")
        if log not in data:
            bad("the log %r for step %s is not indexed" % (log, c.get("name")))
        elif len(data[log]) != c.get("bytes"):
            bad("the log for step %s has %d bytes, the ledger says %r" % (c.get("name"), len(data[log]), c.get("bytes")))
        if c.get("state") != "REAPED" or c.get("escalated") or c.get("timed_out") or c.get("interrupted"):
            bad("step %s did not end cleanly (state %s)" % (c.get("name"), c.get("state")))
        nm = str(c.get("name"))
        if nm.startswith("fixture-ready-") and c is not ready[-1]:
            continue
        if nm == "fixture-absent":
            if c.get("exit_code") in (0, None) or b"no such" not in data.get(log, b"").lower():
                bad("the post-removal inspect did not prove the container is gone")
        elif c.get("exit_code") != 0:
            bad("step %s exited %r" % (nm, c.get("exit_code")))
    if data.get("commands/%02d-fixture-absent-list.log" % by.get("fixture-absent-list", {}).get("seq", 0), b"x").strip():
        bad("the post-removal container listing was not empty")

    # source and tool identity
    source, tools, obs, gate, fx = js("source.json"), js("tools.json"), js("pins-observed.json"), js("image-gate.json"), js("fixture.json")
    if source.get("clean") is not True or source.get("baseline_ancestor") is not True or source.get("baseline") != pins["baseline"]["sha"]:
        bad("source identity: tree not clean or baseline ancestry not proven")
    if source.get("pins_sha256") != pins_sha:
        bad("the pins file changed since the run")
    for rel, want in (source.get("files") or {}).items():
        try:
            if sha256_file(os.path.join(cfg.repo, rel)) != want:
                bad("source file %s differs from the tested source" % rel)
        except OSError:
            bad("source file %s cannot be read" % rel)
    if set(source.get("files") or {}) != set(SOURCE_FILES):
        bad("source.json does not hash exactly the required source files")
    if require_head:
        try:
            head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=cfg.repo, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=60, check=True).stdout.decode().strip()
        except (OSError, subprocess.SubprocessError):
            head = None
        if head != source.get("head"):
            bad("the evidence was produced at %s, this checkout is at %s" % (source.get("head"), head))
    if not go_version_ok(str(tools.get("go")), pins["go"]["version"]):
        bad("tools.json go identity does not match the pin")
    if pins["trivy"]["version"] not in str(tools.get("trivy")):
        bad("tools.json trivy identity does not match the pin")
    if not tools.get("uname") or tools.get("docker_platform") not in ("linux/amd64", "linux/arm64"):
        bad("tools.json lacks the uname or a native daemon platform")
    pg = pins["postgres"]
    if obs.get("reference") != pg["reference"] or obs.get("manifest_digest") != pg["manifest_digest"]:
        bad("pins-observed.json does not record the pinned image reference/manifest digest")
    if obs.get("platform") != tools.get("docker_platform") or obs.get("child_digest") != pg["children"].get(str(obs.get("platform"))):
        bad("pins-observed.json child digest/platform does not match the pins")
    if not DIGEST.fullmatch(str(obs.get("image_id"))) or not DIGEST.fullmatch(str(obs.get("config_digest"))):
        bad("pins-observed.json lacks the image ID / config digest")
    if gate.get("status") != "pass" or gate.get("scanner_exit") != 0 or gate.get("image_id") != obs.get("image_id"):
        bad("the image vulnerability gate is not recorded as passing for the verified image ID")
    disp = gate.get("disposition")
    if not isinstance(disp, dict) or disp.get("status") != "approved" or disp.get("file") != DISPOSITION_FILE or not SHA.fullmatch(str(disp.get("sha256"))):
        bad("the image gate record lacks an approved owner image disposition")
    else:
        try:
            if sha256_file(os.path.join(cfg.repo, DISPOSITION_FILE)) != disp["sha256"]:
                bad("the image disposition record differs from the one the run used")
        except OSError:
            bad("the image disposition record cannot be read")
    if by.get("image-scan", {}).get("exit_code") != 0:
        bad("the image scan step did not exit 0")
    ver = load_json_bytes(data["scan/trivy-version.json"])
    if not isinstance(ver, dict) or ver.get("Version") != pins["trivy"]["version"]:
        bad("scan/trivy-version.json does not record the pinned Trivy")
    rep = load_json_bytes(data["scan/trivy-report.json"])
    if not isinstance(rep, dict) or not rep.get("Results") or (rep.get("Metadata") or {}).get("ImageID") != obs.get("image_id"):
        bad("scan/trivy-report.json is missing, empty or for a different image")
    # fixture
    cid, f = fx.get("container_id"), pins["fixture"]
    if not re.fullmatch(r"[0-9a-f]{64}", str(cid)):
        bad("fixture.json lacks the recorded container ID")
    if fx.get("labels") != {f["owner_label"]: f["owner_value"], f["run_label"]: result.get("run_id")} or fx.get("name") != f["name_prefix"] + str(result.get("run_id")):
        bad("fixture.json labels/name do not carry the exact owner and run identity")
    if fx.get("host") != "127.0.0.1" or not isinstance(fx.get("port"), int):
        bad("fixture.json does not record a loopback published port")
    if fx.get("mounts") != [] or fx.get("restart") != "no":
        bad("fixture.json records mounts or a restart policy")
    cl = fx.get("cleanup") or {}
    if cl.get("absent_verified") is not True or cl.get("stop_exit") != 0 or cl.get("remove_exit") != 0:
        bad("cleanup is not verified (stop/remove/absence)")
    for nm, tail in (("fixture-stop", ["stop", "--time", "10", cid]), ("fixture-remove", ["rm", cid]), ("fixture-start", ["start", cid])):
        if (by.get(nm) or {}).get("argv") != ["docker"] + tail:
            bad("step %s did not act on exactly the recorded container ID" % nm)
    create = (by.get("fixture-create") or {}).get("argv") or []
    for forbidden in ("--volume", "-v", "--mount", "--privileged", "--network", "--publish-all", "-P", "--restart=always"):
        if forbidden in create:
            bad("fixture-create argv contains %s" % forbidden)
    allowed = {("context", "inspect"), ("version",), ("pull",), ("image", "inspect"), ("manifest", "inspect"), ("create",),
               ("container", "inspect"), ("start",), ("port",), ("exec",), ("stop",), ("rm",), ("ps",)}
    for c in ledger:
        argv = c.get("argv") or []
        if argv[:1] == ["docker"]:
            sub = tuple(argv[1:3]) if argv[1:2] in (["context"], ["image"], ["manifest"], ["container"]) else tuple(argv[1:2])
            if sub not in allowed or any(a in ("prune", "-f", "--force", "-v", "--volumes") for a in argv):
                bad("step %s used a Docker operation outside the approved set: %s" % (c.get("name"), " ".join(argv[:3])))
            if sub == ("exec",) and argv[2:3] != [cid]:
                bad("step %s executed in a container other than the recorded fixture" % c.get("name"))
    # integration
    run_log = by.get("test-run") or {}
    parsed = parse_test_output(data.get(run_log.get("log"), b""))
    for p in test_output_problems(parsed):
        bad("integration matrix: " + p)
    res = js("integration/results.json")
    if res.get("parsed") != parsed:
        bad("integration/results.json does not match a fresh parse of the raw test output")
    pct, total = coverage_of(data["integration/coverage.txt"], pins["integration"]["coverage_package_suffix"])
    if total == 0 or pct < pins["integration"]["coverage_minimum_percent"]:
        bad("budget-package coverage is %.1f%% over %d statements (minimum %.1f%%)" % (pct, total, pins["integration"]["coverage_minimum_percent"]))
    env = ((res.get("environment")) or {})
    if set(env) != {"BUDGET_IT_HOST", "BUDGET_IT_PORT", "BUDGET_IT_ADMIN_USER", "BUDGET_IT_PASSWORD_FILE"} or env.get("BUDGET_IT_HOST") != "127.0.0.1":
        bad("integration/results.json does not record the four fixture environment variables")
    return problems


# ======================================================================================================
# check mode and the CLI
# ======================================================================================================
def run_check(cfg):
    out = cfg.out
    failures = []
    try:
        pins, _ = load_pins(cfg.pins_path)
    except (OSError, ValueError) as exc:
        print("budget-store: FAIL: cannot read the pins: %s" % exc, file=out)
        return 1
    for pr in validate_pins(pins, cfg.repo):
        failures.append("pins: " + pr)
    owner = op.Owner()
    wd = ow.Workdir.create("budget-store-check", cfg.tmpdir)
    owner.install_signal_handlers()
    try:
        runner = Runner(owner, workdir=wd, term=cfg.term, kill=cfg.kill)
        env = pick(cfg.env, BASE_ENV)
        goenv = dict(pick(cfg.env, GO_ENV), GOTOOLCHAIN="local", GOFLAGS="-mod=readonly")
        probes = (("go", ["go", "version"], goenv, lambda t: go_version_ok(t, pins["go"]["version"]), pins["go"]["version"]),
                  ("trivy", ["trivy", "--version"], env, lambda t: re.search(r"^Version:\s*%s\s*$" % re.escape(pins["trivy"]["version"]), t, re.M) is not None, pins["trivy"]["version"]),
                  ("gitleaks", ["gitleaks", "version"], env, lambda t: re.search(r"(?<![0-9.])%s(?![0-9])" % re.escape(pins["gitleaks"]["version"]), t) is not None, pins["gitleaks"]["version"]))
        for tool, argv, e, ok, want in probes:
            found = shutil.which(tool, path=env.get("PATH"))
            if not found:
                print("budget-store: tool %s: ABSENT (pinned %s; required by --run)" % (tool, want), file=out)
                continue
            res = runner.run("tool-" + tool, argv, cfg.t["tool"], e, honor_interrupt=False)
            text = res.text().strip().splitlines()
            verdict = "ok" if res.ok and ok(res.text()) else "WRONG"
            print("budget-store: tool %s: %s (pinned %s) %s sha256=%s" % (tool, verdict, want, text[0] if text else "", sha256_file(found)), file=out)
            if verdict != "ok":
                failures.append("tool %s does not match its pin %s" % (tool, want))
        found = shutil.which("docker", path=env.get("PATH"))
        print("budget-store: tool docker: %s (not invoked by --check)" % ("present" if found else "ABSENT"), file=out)
        print("budget-store: pins sha256=%s" % sha256_file(cfg.pins_path), file=out)
    finally:
        owner.restore_signal_handlers()
        owner.close()
        r = wd.cleanup()
        wd._close_all()
        if not r.ok:
            failures.extend(r.failures)
    for f in failures:
        print("budget-store: FAIL: " + f, file=out)
    if failures:
        return 1
    print("budget-store: --check OK", file=out)
    return 0


def run_lifecycle(cfg):
    if not cfg.evidence:
        print("budget-store: --run needs --evidence", file=sys.stderr)
        return 2
    try:
        pins, pins_sha = load_pins(cfg.pins_path)
    except (OSError, ValueError) as exc:
        print("budget-store: FAIL: cannot read the pins: %s" % exc, file=cfg.out)
        return 1
    problems = validate_pins(pins, cfg.repo)
    if problems:
        for pr in problems:
            print("budget-store: FAIL: pins: " + pr, file=cfg.out)
        return 1
    try:
        root = prepare_evidence_dir(cfg.evidence, cfg.repo)
    except (Refused, OSError) as exc:
        print("budget-store: FAIL: refused: %s" % exc, file=cfg.out)
        return 1
    life = Lifecycle(cfg, pins, pins_sha)
    life.root = root
    try:
        life.wd = ow.Workdir.create("budget-store", cfg.tmpdir)
    except (ow.WorkdirError, OSError) as exc:
        print("budget-store: FAIL: cannot create the private workdir: %s" % exc, file=cfg.out)
        return 1
    try:
        life.owner = op.Owner()
    except BaseException:
        life.wd.cleanup()
        raise
    life.runner = Runner(life.owner, logdir=root, term=cfg.term, kill=cfg.kill)
    life.owner.install_signal_handlers()
    try:
        return life.run()
    finally:
        life.owner.restore_signal_handlers()



# ======================================================================================================
# Scan-only image evaluation (plan P2-T3 Revision 3, Stage A): resolve ONE approved candidate on the NATIVE platform,
# verify its identity, scan it with the unchanged gate, keep every byte. It can never create a container.
# ======================================================================================================
class ScanOnly(Lifecycle):
    source_files = tuple(f for f in SOURCE_FILES if f != DISPOSITION_FILE) + (CANDIDATES_FILE,)

    def __init__(self, cfg, pins, pins_sha, doc, cand_id, cand_sha):
        super().__init__(cfg, pins, pins_sha)
        self.doc, self.cand_id, self.cand_sha = doc, cand_id, cand_sha
        self.platform = None

    def cmd(self, name, argv, timeout, env, cwd=None, honor=True):
        self.refuse_unlisted(argv)
        return super().cmd(name, argv, timeout, env, cwd, honor)

    def refuse_unlisted(self, argv):
        tool = os.path.basename(argv[0]) if argv else ""
        if tool not in SCAN_ONLY_TOOLS:
            raise StepFailure("scan-only mode refuses to run %r" % tool)
        if tool == "docker":
            rest = tuple(argv[1:])
            if not any(rest[:len(a)] == a for a in SCAN_ONLY_DOCKER) or any(x in FORBIDDEN_DOCKER for x in rest[:2]):
                raise StepFailure("scan-only mode refuses the docker command %r: it can never create or change a container" % (" ".join(rest[:2]),))

    def scan_tool_identity(self):
        c, env, t = self.cfg, self.base_env(), self.cfg.t["tool"]
        for tool in ("trivy", "docker"):
            if shutil.which(tool, path=env.get("PATH")) is None:
                self.fail("required tool %r was not found on PATH" % tool)
        tv = self.must("tool-trivy", ["trivy", "--version"], t, env).text()
        if not re.search(r"^Version:\s*%s\s*$" % re.escape(self.pins["trivy"]["version"]), tv, re.M):
            self.fail("trivy identity does not match the pinned %s" % self.pins["trivy"]["version"])
        un = self.must("tool-uname", ["uname", "-srm"], t, env).text().strip()
        bins = {tool: {"sha256": sha256_file(shutil.which(tool, path=env.get("PATH")))} for tool in ("trivy", "docker")}
        self.obs["tools"] = {"trivy": tv.strip().splitlines()[0] if tv.strip() else "", "uname": un, "python": sys.version.split()[0], "binaries": bins}

    def scan_private_files(self):
        fd = self.wd.create_file("config.json")        # an empty registry configuration: no credential helper, no auth
        try:
            os.write(fd, b"{}\n")
        finally:
            os.close(fd)
        self.docker_env = dict(self.base_env(), DOCKER_HOST=self.endpoint, DOCKER_CONFIG=self.wd.path)
        self.docker_env.pop("DOCKER_CONTEXT", None)

    def sequence(self):
        self.source_identity()
        self.scan_tool_identity()
        self.docker_endpoint()
        self.scan_private_files()
        self.platform_check()
        pg, config = candidate_pg(self.doc, self.cand_id, "linux/%s" % self.arch)
        self.pins = dict(self.pins, postgres=pg)
        self.platform = self.resolve_image(pg, {"linux/%s" % self.arch: config})
        self.obs["pins"]["candidate"] = self.cand_id
        self.scan_image()

    def finish(self, interrupted):
        if interrupted:
            self.failures.append("interrupted by signal %s" % self.owner.interrupted)
        try:
            self.write_scan_evidence()
        except BaseException as exc:
            self.say("FAIL: could not write the evidence: %s: %s" % (type(exc).__name__, exc))
            return self.owner.interrupt_exit_code if interrupted and self.owner.interrupt_exit_code else 2
        code, problems = check_scan_evidence(self.root, self.cfg)
        for pr in problems:
            self.say("evidence check: " + pr)
        if interrupted:
            code = self.owner.interrupt_exit_code or 2
        elif self.failures and code == 0:
            code = 2
        self.say("scope=scan-only database_created=false acceptance_eligible=false candidate=%s platform=%s gate_exit=%s result=%s" % (
            self.cand_id, self.platform, self.obs["gate"].get("scanner_exit"), {0: "PASS", 1: "GATE-FAIL", 2: "INCOMPLETE"}.get(code, code)))
        for f in self.failures:
            self.say("FAIL: " + f)
        return code

    def write_scan_evidence(self):
        root = self.root
        have = {rel for rel in SCAN_REQUIRED_FILES if os.path.isfile(os.path.join(root, rel))}
        write_json(root, "source.json", self.obs["source"])
        write_json(root, "tools.json", self.obs["tools"])
        write_json(root, "candidate-observed.json", self.obs["pins"])
        write_json(root, "image-gate.json", self.obs["gate"])
        write_json(root, "commands.json", {"schema": 1, "commands": self.runner.ledger})
        gate = self.obs["gate"].get("scanner_exit")
        status = "PASS" if not self.failures else ("GATE-FAIL" if gate == 1 and self.obs["gate"].get("status") == "fail" else "INCOMPLETE")
        missing = [rel for rel in SCAN_REQUIRED_FILES if rel not in have and rel not in ("RESULT.json", "commands.json", "source.json", "tools.json", "candidate-observed.json", "image-gate.json")]
        write_json(root, "RESULT.json", {"schema": 1, "scope": "scan-only", "database_created": False, "acceptance_eligible": False,
                                        "run_id": self.run_id, "candidate": self.cand_id, "platform": self.platform or ("linux/%s" % self.arch if self.arch else None),
                                        "candidates_sha256": self.cand_sha, "status": status, "failures": self.failures,
                                        "missing_scan_files": missing, "steps_completed": self.steps_done, "finished_utc": utc_now(),
                                        "lifecycle": "no local database lifecycle is consumed: this mode cannot create a container"})
        write_json(root, "INDEX.json", build_index(root, self.run_id))


def check_scan_evidence(root, cfg=None):
    """Re-derive a scan-only evidence directory. Returns (code, problems): 0 complete and passing, 1 complete and the
    unchanged gate failed, 2 incomplete or invalid (never a pass)."""
    cfg = cfg or Config()
    data, problems = read_indexed(root, SCAN_REQUIRED_FILES, wrapper_kind="scan-only")

    def bad(msg):
        problems.append(msg)

    if not data and problems:
        return 2, problems

    def js(rel):
        v = load_json_bytes(data[rel]) if rel in data else None
        if not isinstance(v, dict):
            bad("%s is missing or not a JSON object" % rel)
            return {}
        return v

    result, tools, obs, gate, source = js("RESULT.json"), js("tools.json"), js("candidate-observed.json"), js("image-gate.json"), js("source.json")
    ledger = (js("commands.json").get("commands") or [])
    if result.get("scope") != "scan-only" or result.get("database_created") is not False or result.get("acceptance_eligible") is not False:
        bad("RESULT.json does not declare scope=scan-only database_created=false acceptance_eligible=false")
    try:
        pins, _ = load_pins(cfg.pins_path)
        doc, cand_sha = load_candidates(os.path.join(cfg.repo, CANDIDATES_FILE))
    except (OSError, ValueError) as exc:
        return 2, problems + ["cannot read the pins or the candidate manifest: %s" % exc]
    bad_cands = validate_candidates(doc, pins)
    problems.extend(bad_cands)
    cid, plat = result.get("candidate"), result.get("platform")
    if bad_cands or cid not in CANDIDATE_IDS or plat not in PLATFORMS:
        return 2, problems + ["the candidate or platform in RESULT.json is not an approved pair"]
    if result.get("candidates_sha256") != cand_sha or (source.get("files") or {}).get(CANDIDATES_FILE) != cand_sha:
        bad("the evidence was produced against a different candidate manifest")
    pg, config = candidate_pg(doc, cid, plat)
    want = {"reference": pg["reference"], "manifest_digest": pg["manifest_digest"], "platform": plat, "child_digest": pg["children"][plat],
            "config_digest": config, "candidate": cid}
    for k, v in want.items():
        if obs.get(k) != v:
            bad("candidate-observed.json %s is %r, the approved candidate has %r" % (k, obs.get(k), v))
    if not DIGEST.fullmatch(str(obs.get("image_id"))):
        bad("candidate-observed.json lacks the image ID")
    if tools.get("docker_platform") != plat or not tools.get("uname"):
        bad("tools.json lacks the uname or records a different native platform than the evidence")
    if pins["trivy"]["version"] not in str(tools.get("trivy")):
        bad("tools.json trivy identity does not match the pin")
    names = [c.get("name") for c in ledger]
    if len(set(names)) != len(names) or [c.get("seq") for c in ledger] != list(range(1, len(ledger) + 1)):
        bad("commands.json repeats a step or has non-contiguous sequence numbers")
    by = {c.get("name"): c for c in ledger}
    for step in SCAN_STEPS:
        if step not in by:
            bad("required step %s is missing" % step)
    for c in ledger:
        argv = c.get("argv") or []
        if os.path.basename(str(argv[0])) not in SCAN_ONLY_TOOLS:
            bad("step %s ran %r, which scan-only mode never runs" % (c.get("name"), argv[:1]))
        if argv and os.path.basename(str(argv[0])) == "docker" and any(x in FORBIDDEN_DOCKER for x in argv[1:3]):
            bad("step %s ran a docker command that can create or change a container" % c.get("name"))
        log = c.get("log")
        if log not in data:
            bad("the log %r for step %s is not indexed" % (log, c.get("name")))
        elif len(data[log]) != c.get("bytes"):
            bad("the log for step %s has %d bytes, the ledger says %r" % (c.get("name"), len(data[log]), c.get("bytes")))
        if c.get("state") != "REAPED" or c.get("escalated") or c.get("timed_out") or c.get("interrupted"):
            bad("step %s did not end cleanly (state %s)" % (c.get("name"), c.get("state")))
        if c.get("name") != "image-scan" and c.get("exit_code") != 0:
            bad("step %s exited %r" % (c.get("name"), c.get("exit_code")))
    if str(by.get("image-scan", {}).get("exit_code")) not in ("0", "1"):
        bad("the scanner did not finish with a gate verdict (exit %r): incomplete scan" % by.get("image-scan", {}).get("exit_code"))
    ver = load_json_bytes(data.get("scan/trivy-version.json", b""))
    db = (ver or {}).get("VulnerabilityDB") if isinstance(ver, dict) else None
    if not isinstance(ver, dict) or ver.get("Version") != pins["trivy"]["version"]:
        bad("scan/trivy-version.json does not record the pinned Trivy")
    elif not isinstance(db, dict) or not db.get("UpdatedAt") or not db.get("DownloadedAt"):
        bad("scan/trivy-version.json lacks the vulnerability database metadata")
    rep = load_json_bytes(data.get("scan/trivy-report.json", b""))
    if not isinstance(rep, dict) or not rep.get("Results") or (rep.get("Metadata") or {}).get("ImageID") != obs.get("image_id"):
        bad("scan/trivy-report.json is missing, empty or for a different image")
    # Re-derive the verdict with the UNCHANGED evaluator from the retained bytes.
    derived = 2
    if "scan/trivy-report.json" in data:
        evaluator = os.path.join(cfg.repo, "scripts", "lib", "evaluate_trivy.py")
        tmp = os.path.join(root, "scan", "trivy-report.json")
        try:
            r = subprocess.run([sys.executable, "-I", evaluator, tmp, pins["trivy"]["version"]], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120)
            derived = r.returncode
        except (OSError, subprocess.SubprocessError):
            derived = 2
    if derived not in (0, 1):
        bad("the unchanged evaluator did not accept the report as valid scan evidence")
    if gate.get("scanner_exit") not in (0, 1) or gate.get("scanner_exit") != derived or by.get("image-scan", {}).get("exit_code") != derived:
        bad("the recorded scanner exit %r and the step exit %r disagree with the re-derived verdict %r" % (
            gate.get("scanner_exit"), by.get("image-scan", {}).get("exit_code"), derived))
    if problems:
        return 2, problems
    return derived, []


def run_scan_only(cfg, cand_id):
    if not cfg.evidence:
        print("budget-store: --scan-only needs --evidence", file=sys.stderr)
        return 2
    try:
        pins, pins_sha = load_pins(cfg.pins_path)
        doc, cand_sha = load_candidates(os.path.join(cfg.repo, CANDIDATES_FILE))
    except (OSError, ValueError) as exc:
        print("budget-store: FAIL: cannot read the pins or the candidate manifest: %s" % exc, file=cfg.out)
        return 2
    problems = validate_pins(pins, cfg.repo) + validate_candidates(doc, pins)
    if cand_id not in CANDIDATE_IDS:
        problems.append("%r is not an approved candidate" % cand_id)
    if problems:
        for pr in problems:
            print("budget-store: FAIL: " + pr, file=cfg.out)
        return 2
    try:
        root = prepare_evidence_dir(cfg.evidence, cfg.repo, subdirs=("commands", "scan"))
    except (Refused, OSError) as exc:
        print("budget-store: FAIL: refused: %s" % exc, file=cfg.out)
        return 2
    for key, cap in (("pull", 120), ("scan", 300), ("docker", 120), ("manifest", 120)):
        cfg.t[key] = min(cfg.t[key], cap)
    life = ScanOnly(cfg, pins, pins_sha, doc, cand_id, cand_sha)
    life.root = root
    try:
        life.wd = ow.Workdir.create("budget-store-scan", cfg.tmpdir)
    except (ow.WorkdirError, OSError) as exc:
        print("budget-store: FAIL: cannot create the private workdir: %s" % exc, file=cfg.out)
        return 2
    try:
        life.owner = op.Owner()
    except BaseException:
        life.wd.cleanup()
        raise
    life.runner = Runner(life.owner, logdir=root, term=cfg.term, kill=cfg.kill)
    life.deadline = time.monotonic() + cfg.scan_deadline
    life.owner.install_signal_handlers()
    try:
        return life.run()
    finally:
        life.owner.restore_signal_handlers()


def run_check_scan_evidence(cfg, root):
    try:
        code, problems = check_scan_evidence(root, cfg)
    except (OSError, ValueError) as exc:
        code, problems = 2, ["cannot verify the evidence: %s" % exc]
    for pr in problems:
        print("budget-store: FAIL: " + pr, file=cfg.out)
    print("budget-store: scan evidence %s: %s" % ({0: "complete and passing", 1: "complete, the unchanged gate FAILED", 2: "INCOMPLETE or invalid"}[code], root), file=cfg.out)
    return code


def run_check_evidence(cfg, root):
    try:
        problems = check_evidence(root, cfg)
    except (OSError, ValueError) as exc:
        problems = ["cannot verify the evidence: %s" % exc]
    for pr in problems:
        print("budget-store: FAIL: " + pr, file=cfg.out)
    if problems:
        return 1
    print("budget-store: evidence OK: %s" % root, file=cfg.out)
    return 0


def main(argv=None, cfg=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--check", action="store_true")
    g.add_argument("--run", action="store_true")
    g.add_argument("--scan-only", action="store_true")
    g.add_argument("--check-evidence", metavar="DIR")
    g.add_argument("--check-scan-evidence", metavar="DIR")
    p.add_argument("--evidence", metavar="DIR")
    p.add_argument("--candidate", choices=CANDIDATE_IDS)
    args = p.parse_args(sys.argv[1:] if argv is None else argv)
    if (args.evidence is not None) != (args.run or args.scan_only):
        p.error("--evidence is required with --run or --scan-only and not allowed otherwise")
    if (args.candidate is not None) != args.scan_only:
        p.error("--candidate is required with --scan-only and not allowed otherwise")
    cfg = cfg or Config()
    cfg.evidence = args.evidence
    if args.check:
        return run_check(cfg)
    if args.run:
        return run_lifecycle(cfg)
    if args.scan_only:
        return run_scan_only(cfg, args.candidate)
    if args.check_scan_evidence:
        return run_check_scan_evidence(cfg, args.check_scan_evidence)
    return run_check_evidence(cfg, args.check_evidence)


if __name__ == "__main__":
    os.chdir(REPO)
    sys.exit(main())
