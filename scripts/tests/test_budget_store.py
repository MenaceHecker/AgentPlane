"""Offline controls for scripts/test-budget-store.py (P2-T3 real-store harness).

Everything here uses STUBS ONLY: a stub `docker`, `go`, `trivy` and image scanner live in a per-test directory
that is the only thing on the harness's PATH (plus /usr/bin and /bin for git and uname). No Docker daemon,
database, registry, network or vulnerability database is touched. The production runner is driven in process
through its Config seam (the CLI exposes no override); each case then asserts the outcome that matters:
exit status, recorded evidence, the exact Docker commands that were (and were not) issued, and cleanup.

Run:  python3 -B -I -m unittest discover -s scripts/tests -p 'test_budget_store.py' -v
There are no skips in this file; the oracle test at the bottom enforces that.
"""
import copy
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, os.path.join(REPO, "scripts", "lib"))
import owned_process as op  # noqa: E402

def slurp(path, mode="r"):
    with open(path, mode) as fh:
        return fh.read()


def write_bytes(path, data):
    with open(path, "wb") as fh:
        fh.write(data)


def jlines(path):
    return [json.loads(l) for l in slurp(path).splitlines() if l.strip()]


def jload(path):
    return json.loads(slurp(path))


_spec = importlib.util.spec_from_file_location("budget_store_harness", os.path.join(REPO, "scripts", "test-budget-store.py"))
H = importlib.util.module_from_spec(_spec)
sys.modules["budget_store_harness"] = H
_spec.loader.exec_module(H)

PINS = jload(os.path.join(REPO, "scripts", "budget-store-pins.json"))

STUB = r'''#!%(py)s
import json, os, signal, sys, time
HERE = os.path.dirname(os.path.abspath(__file__))
tool = os.path.basename(sys.argv[0])
args = sys.argv[1:]
sc = json.load(open(os.path.join(HERE, "scenario.json")))
pins = json.load(open(os.path.join(HERE, "pins.json")))
SP = os.path.join(HERE, "state.json")
BINARY = %(binary)r
IMAGE_ID = sc.get("image_id", "sha256:" + "c" * 64)
CONFIG = "sha256:" + "c" * 64
def state():
    try:
        return json.load(open(SP))
    except OSError:
        return {"containers": {}, "counters": {}}
def save(s):
    json.dump(s, open(SP, "w"))
env = {k: os.environ.get(k) for k in ("DOCKER_HOST", "DOCKER_CONFIG", "GOTOOLCHAIN", "GOFLAGS", "KUBECONFIG")}
env["trivy_vars"] = sorted(k for k in os.environ if k.startswith("TRIVY_"))
cfgdir = os.environ.get("DOCKER_CONFIG")
env["config_json"] = bool(cfgdir and os.path.isfile(os.path.join(cfgdir, "config.json")))
with open(os.path.join(HERE, "calls.jsonl"), "a") as f:
    f.write(json.dumps({"tool": tool, "argv": args, "env": env, "cwd": os.getcwd()}) + "\n")
def bump(key):
    s = state(); n = s["counters"].get(key, 0) + 1; s["counters"][key] = n; save(s); return n
def act(key):
    a = sc.get("actions", {}).get(key)
    if not a:
        return None
    if a.get("sig"):
        os.kill(os.getppid(), getattr(signal, a["sig"]))
    if a.get("ignore_term"):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    if a.get("sleep"):
        end = time.time() + a["sleep"]
        while time.time() < end:
            time.sleep(0.02)
    if a.get("stdout"):
        sys.stdout.write(a["stdout"])
    if a.get("stderr"):
        sys.stderr.write(a["stderr"])
    return a.get("rc")
def done(rc):
    sys.exit(rc or 0)
def mem(text):
    return int(text[:-1]) * {"g": 1 << 30, "m": 1 << 20, "k": 1024}[text[-1]]
if tool == "trivy":
    sys.stdout.write("Version: %%s\n" %% sc.get("trivy_version", pins["trivy"]["version"]))
    done(0)
if tool == "go":
    if args[:1] == ["version"]:
        sys.stdout.write("go version go%%s linux/arm64\n" %% sc.get("go_version", pins["go"]["version"]))
        done(0)
    rc = act("go test")
    if rc:
        sys.stderr.write("stub go build failure\n"); done(rc)
    out = args[args.index("-o") + 1]
    b = dict(sc.get("binary", {}))
    code = BINARY %% {"py": sys.executable, "cfg": json.dumps(b)}
    with open(out, "w") as fh:
        fh.write(code)
    os.chmod(out, 0o755)
    done(0)
# docker
a0 = args[0] if args else ""
sub = " ".join(args[:2]) if a0 in ("context", "image", "manifest", "container") else a0
rc = act("docker " + sub)
if rc is not None and rc != 0:
    sys.stderr.write("stub docker failure for %%s\n" %% sub); done(rc)
s = state()
if sub == "context inspect":
    sys.stdout.write(sc["endpoint"] + "\n"); done(0)
if sub == "version":
    sys.stdout.write(json.dumps({"client": "27.0.0", "server": "27.0.0", "os": sc.get("daemon_os", "linux"), "arch": sc.get("daemon_arch", "arm64")}) + "\n"); done(0)
if sub == "pull":
    sys.stdout.write("pulled\n"); done(0)
if sub == "image inspect":
    plat = sc.get("image_platform", ["linux", sc.get("daemon_arch", "arm64")])
    digs = sc.get("repo_digests", [pins["postgres"]["repository"] + "@" + pins["postgres"]["manifest_digest"]])
    sys.stdout.write(json.dumps({"id": IMAGE_ID, "os": plat[0], "arch": plat[1], "repo_digests": digs}) + "\n"); done(0)
if sub == "manifest inspect":
    ref = args[2]
    if ref.endswith(pins["postgres"]["manifest_digest"]):
        kids = dict(pins["postgres"]["children"]); kids.update(sc.get("child_override", {}))
        sys.stdout.write(json.dumps({"manifests": [
            {"digest": kids["linux/amd64"], "platform": {"os": "linux", "architecture": "amd64"}},
            {"digest": kids["linux/arm64"], "platform": {"os": "linux", "architecture": "arm64", "variant": "v8"}}]}) + "\n"); done(0)
    sys.stdout.write(json.dumps({"config": {"digest": sc.get("config_digest", CONFIG)}}) + "\n"); done(0)
if sub == "create":
    name = args[args.index("--name") + 1]
    labels = {}
    for i, x in enumerate(args):
        if x == "--label":
            k, v = args[i + 1].split("=", 1); labels[k] = v
    for c in s["containers"].values():
        if c["name"] == name:
            sys.stderr.write("Conflict. The container name is already in use\n"); done(125)
    cid = sc.get("container_id", "ab" * 32)
    tm = args[args.index("--tmpfs") + 1].split(":", 1)
    s["containers"][cid] = {"id": cid, "name": name, "labels": labels, "tmpfs": {tm[0]: tm[1]},
                            "memory": mem(args[args.index("--memory") + 1]), "nano_cpus": int(float(args[args.index("--cpus") + 1]) * 1e9),
                            "pids": int(args[args.index("--pids-limit") + 1]), "restart": args[args.index("--restart") + 1], "running": False}
    save(s)
    if sc.get("create_garbage"):
        sys.stdout.write("not-an-id\n"); done(0)
    sys.stdout.write(cid + "\n"); done(0)
if sub == "container inspect":
    cid = args[-1]
    c = s["containers"].get(cid)
    if c is None:
        sys.stderr.write("Error response from daemon: No such container: %%s\n" %% cid); done(1)
    if args[2:4] == ["--format", "{{.Id}}"]:
        sys.stdout.write(cid + "\n"); done(0)
    n = bump("inspect")
    rec = {"id": cid, "image": IMAGE_ID, "name": "/" + c["name"], "labels": c["labels"], "mounts": sc.get("mounts", []), "binds": None,
           "tmpfs": c["tmpfs"], "restart": c["restart"], "memory": c["memory"], "nano_cpus": c["nano_cpus"], "pids": c["pids"]}
    if n >= sc.get("override_from", 99):
        rec.update(sc.get("inspect_override", {}))
    sys.stdout.write(json.dumps(rec) + "\n"); done(0)
if sub == "start":
    s["containers"][args[1]]["running"] = True; save(s); done(0)
if sub == "port":
    sys.stdout.write(sc.get("port_output", "127.0.0.1:55432\n")); done(0)
if sub == "exec":
    n = bump("ready")
    if n <= sc.get("ready_after", 0):
        sys.stdout.write("no response\n"); done(2)
    sys.stdout.write("accepting connections\n"); done(0)
if sub == "stop":
    done(0)
if sub == "rm":
    if not sc.get("rm_noop"):
        s["containers"].pop(args[1], None); save(s)
    done(0)
if sub == "ps":
    want = [x.split("=", 1)[1] for x in args if x.startswith("id=")][0]
    if want in s["containers"]:
        sys.stdout.write(want + "\n")
    done(0)
sys.stderr.write("stub docker: unexpected subcommand %%s\n" %% sub); done(97)
'''

BINARY = r'''#!%(py)s
import json, os, signal, stat, subprocess, sys, time
sys.stdout.reconfigure(line_buffering=True)
cfg = json.loads(%(cfg)r)
helper = None
if cfg.get("helper"):
    # A real child of the binary, like the Go suite's database client helpers; it is bounded so a forced
    # termination of the binary leaves at most a short-lived orphan, never a stray process.
    helper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(4)"])
keys = sorted(os.environ)
print("ENVKEYS " + " ".join(keys))
need = ("BUDGET_IT_HOST", "BUDGET_IT_PORT", "BUDGET_IT_ADMIN_USER", "BUDGET_IT_PASSWORD_FILE")
if any(k not in os.environ for k in need):
    print("--- FAIL: TestBudgetFixtureMissing (0.00s)"); print("FAIL"); sys.exit(1)
pw = open(os.environ["BUDGET_IT_PASSWORD_FILE"]).read().strip()
mode = stat.S_IMODE(os.stat(os.environ["BUDGET_IT_PASSWORD_FILE"]).st_mode)
print("PWFILE mode=%%o cwd_ok=%%s host=%%s port=%%s user=%%s" %% (mode, os.getcwd().endswith("internal/gateway/budget"),
      os.environ["BUDGET_IT_HOST"], os.environ["BUDGET_IT_PORT"], os.environ["BUDGET_IT_ADMIN_USER"]))
if cfg.get("leak"):
    print("dsn postgres://postgres:" + pw + "@127.0.0.1:1/x")
if cfg.get("ignore_term"):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
if cfg.get("sig"):
    os.kill(os.getppid(), getattr(signal, cfg["sig"]))
if cfg.get("sleep"):
    end = time.time() + cfg["sleep"]
    while time.time() < end:
        time.sleep(0.02)
lines = cfg.get("lines")
if lines is None:
    lines = ["=== RUN   TestBudgetReserve", "--- PASS: TestBudgetReserve (0.01s)", "=== RUN   TestBudgetSettle",
             "    --- PASS: TestBudgetSettle/sub (0.00s)", "--- PASS: TestBudgetSettle (0.02s)", "PASS", "coverage: 80.0%% of statements"]
for l in lines:
    print(l)
prof = [a for a in sys.argv if a.startswith("-test.coverprofile=")]
cover = cfg.get("cover", ["mode: atomic", "example.com/fake/internal/gateway/budget/store.go:10.2,12.3 8 1",
                          "example.com/fake/internal/gateway/budget/store.go:14.2,16.3 2 0"])
if prof and cover is not None:
    open(prof[0].split("=", 1)[1], "w").write("\n".join(cover) + "\n")
if helper is not None:
    helper.terminate(); helper.wait()
if not cfg.get("no_marker"):
    sys.stderr.write("BUDGET-IT-COLLECTED: helpers=all backends=0\n")
sys.exit(cfg.get("rc", 0))
'''

SCANNER = r'''#!%(py)s
import json, os, shutil, sys
stubs = os.path.dirname(shutil.which("docker"))
sc = json.load(open(os.path.join(stubs, "scenario.json")))
with open(os.path.join(stubs, "calls.jsonl"), "a") as f:
    f.write(json.dumps({"tool": "scan-mock-image.sh", "argv": sys.argv[1:], "env": {
        "trivy_vars": sorted(k for k in os.environ if k.startswith("TRIVY_")), "SCAN_TRIVY_VERSION": os.environ.get("SCAN_TRIVY_VERSION"),
        "DOCKER_HOST": os.environ.get("DOCKER_HOST"), "DOCKER_CONFIG": os.environ.get("DOCKER_CONFIG")}}) + "\n")
rc = sc.get("scan_rc", 0)
d = os.environ["SCAN_EVIDENCE_DIR"]
os.makedirs(d, exist_ok=True)
if rc == 0 and sc.get("scan_incomplete"):
    sys.exit(0)
if rc in (0, 1):
    json.dump({"SchemaVersion": 2, "ArtifactType": "container_image", "ArtifactName": "x", "Metadata": {"ImageID": sys.argv[1]},
               "Trivy": {"Version": "0.76.2"}, "Results": [{"Target": "t", "Class": "os-pkgs", "Type": "debian", "Vulnerabilities": (
                   [{"VulnerabilityID": "CVE-0000-0001", "PkgName": "libfoo", "InstalledVersion": "1", "FixedVersion": "2", "Severity": "HIGH"},
                    {"VulnerabilityID": "CVE-0000-0002", "PkgName": "libbar", "InstalledVersion": "1", "Severity": "CRITICAL"}] if rc == 1 else [])}]},
              open(os.path.join(d, "trivy-report.json"), "w"))
    json.dump({"Version": sc.get("scan_version", "0.76.2"), "VulnerabilityDB": {"Version": 2, "UpdatedAt": "x", "DownloadedAt": "y"}}, open(os.path.join(d, "trivy-version.json"), "w"))
    open(os.path.join(d, "scan.log"), "w").write("scan log\n")
print("image-scan: stub gate %%s" %% ("passed" if rc == 0 else "FAILED"))
sys.exit(rc)
'''


def sh(*argv, cwd=None):
    return subprocess.run(list(argv), cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, check=True, env={"PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin", "HOME": tempfile.gettempdir(),
                          "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}).stdout.decode().strip()


def write(path, text, mode=None):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        fh.write(text)
    if mode:
        os.chmod(path, mode)


def approved_disposition():
    """TEST-ONLY simulated owner approval for the stub repositories. The real disposition file stays PENDING and
    is controlled by Codex/the owner; nothing here approves anything real."""
    pg = PINS["postgres"]
    return {"schema": 1, "status": "APPROVED", "image_index": pg["reference"], "native_children": dict(pg["children"]),
            "scan_evidence": [{"simulated": "stub-test-only"}], "owner_decision": "simulated test approval",
            "approved_at": "2000-01-01T00:00:00Z", "exception": None, "fixture_creation_permitted": True}


def make_template(root):
    """A tiny git repository that has everything the harness hashes and cross-checks."""
    repo = os.path.join(root, "repo")
    os.makedirs(repo)
    sh("git", "init", "-q", cwd=repo)
    sh("git", "config", "user.email", "t@example.invalid", cwd=repo)
    sh("git", "config", "user.name", "t", cwd=repo)
    write(os.path.join(repo, "README"), "base\n")
    sh("git", "add", "README", cwd=repo)
    sh("git", "commit", "-q", "-m", "base", cwd=repo)
    base = sh("git", "rev-parse", "HEAD", cwd=repo)
    pins = copy.deepcopy(PINS)
    pins["baseline"]["sha"] = base
    write(os.path.join(repo, "scripts", "budget-store-pins.json"), json.dumps(pins, indent=2) + "\n")
    shutil.copy(os.path.join(REPO, "scripts", "test-budget-store.py"), os.path.join(repo, "scripts", "test-budget-store.py"))
    os.makedirs(os.path.join(repo, "scripts", "lib"))
    for name in ("owned_process.py", "owned_workdir.py", "evaluate_trivy.py"):
        shutil.copy(os.path.join(REPO, "scripts", "lib", name), os.path.join(repo, "scripts", "lib", name))
    os.makedirs(os.path.join(repo, "scripts"), exist_ok=True)
    shutil.copy(os.path.join(REPO, "scripts", "budget-image-candidates.json"), os.path.join(repo, "scripts", "budget-image-candidates.json"))
    write(os.path.join(repo, "agents", "plans", "P2-T3-image-disposition.json"), json.dumps(approved_disposition(), indent=2) + "\n")
    write(os.path.join(repo, "scripts", "scan-mock-image.sh"), SCANNER % {"py": sys.executable}, 0o755)
    mods = [dict(module=PINS["pgx"]["module"], version=PINS["pgx"]["version"])] + PINS["go_modules"]
    write(os.path.join(repo, "go.mod"), "module example.com/fake\n\ngo %s\n\nrequire (\n%s)\n" % (
        PINS["go"]["version"], "".join("\t%s %s\n" % (m["module"], m["version"]) for m in mods)))
    x = PINS["pgx"]
    write(os.path.join(repo, "go.sum"), "%s %s %s\n%s %s/go.mod %s\n" % (x["module"], x["version"], x["module_h1"], x["module"], x["version"], x["gomod_h1"]))
    os.makedirs(os.path.join(repo, ".github", "workflows"))
    shutil.copy(os.path.join(REPO, ".github", "workflows", "ci.yml"), os.path.join(repo, ".github", "workflows", "ci.yml"))
    shutil.copy(os.path.join(REPO, "Makefile"), os.path.join(repo, "Makefile"))
    write(os.path.join(repo, "internal", "gateway", "budget", "doc.go"), "package budget\n")
    sh("git", "add", "-A", cwd=repo)
    sh("git", "commit", "-q", "-m", "fixture", cwd=repo)
    return repo



def _make_sysbin():
    """A private directory holding symlinks to only the system tools the harness needs, so a test PATH never
    exposes a real docker, go, trivy or gitleaks that happens to live in /usr/bin on the host."""
    import atexit
    import shutil
    d = tempfile.mkdtemp(prefix="bs-sysbin-")
    atexit.register(shutil.rmtree, d, ignore_errors=True)
    for name in ("git", "uname", "sh", "bash", "env", "cat", "rm", "mkdir", "sleep", "true", "false", "id", "ls",
                 "chmod", "dirname", "basename", "head", "tail", "sed", "grep", "awk", "tr", "wc", "python3", "date", "mktemp"):
        found = shutil.which(name, path="/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin")
        if found:
            os.symlink(found, os.path.join(d, name))
    return d


SYSBIN = _make_sysbin()

class Run:
    def __init__(self, rc, out, ev, stubs, state):
        self.rc, self.out, self.ev, self.stubs = rc, out, ev, stubs
        self.state = state

    @property
    def calls(self):
        p = os.path.join(self.stubs, "calls.jsonl")
        return jlines(p) if os.path.exists(p) else []

    def docker(self):
        return [c["argv"] for c in self.calls if c["tool"] == "docker"]

    def subs(self):
        return [" ".join(a[:2]) if a and a[0] in ("context", "image", "manifest", "container") else (a[0] if a else "") for a in self.docker()]

    def result(self):
        return jload(os.path.join(self.ev, "RESULT.json"))

    def summary(self):
        return jload(os.path.join(self.ev, "fixture.json"))["cleanup_summary"]

    def log(self, name):
        for c in jload(os.path.join(self.ev, "commands.json"))["commands"]:
            if c["name"] == name:
                return slurp(os.path.join(self.ev, c["log"]), "rb")
        raise KeyError(name)

    def containers(self):
        p = os.path.join(self.stubs, "state.json")
        return jload(p)["containers"] if os.path.exists(p) else {}


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = os.path.realpath(tempfile.mkdtemp(prefix="bs-tmpl."))
        cls.template = make_template(cls.root)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root, ignore_errors=True)

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="bs-test."))
        self._sigchld = signal.getsignal(signal.SIGCHLD)
        self.addCleanup(signal.signal, signal.SIGCHLD, self._sigchld)
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.n = 0

    # ---- builders ------------------------------------------------------------------------------
    def new_repo(self):
        dest = os.path.join(self.tmp, "repo%d" % self.n)
        shutil.copytree(self.template, dest)
        return dest

    def stubs(self, scenario, pins=None):
        d = os.path.join(self.tmp, "stubs%d" % self.n)
        os.makedirs(d)
        for tool in ("docker", "go", "trivy"):
            write(os.path.join(d, tool), STUB % {"py": sys.executable, "binary": BINARY}, 0o755)
        write(os.path.join(d, "scenario.json"), json.dumps(scenario))
        write(os.path.join(d, "pins.json"), json.dumps(pins or PINS))
        return d

    def sock(self):
        d = tempfile.mkdtemp(prefix="bsk", dir="/tmp")
        self.addCleanup(shutil.rmtree, d, True)
        path = os.path.join(d, "s")
        srv = socket.socket(socket.AF_UNIX)
        srv.bind(path)
        self.addCleanup(srv.close)
        return path

    def go(self, scenario=None, env=None, evidence=None, tweak=None, pins_file=None, stubs=None, repo=None, drop_docker_host=False, mutate_repo=None, scan=None):
        self.n += 1
        scenario = dict(scenario or {})
        scenario.setdefault("binary", {})
        repo = repo or self.new_repo()
        if mutate_repo:
            mutate_repo(repo)
        stubs = stubs or self.stubs(scenario)
        sockpath = self.sock()
        scenario.setdefault("endpoint", "unix://" + sockpath)
        write(os.path.join(stubs, "scenario.json"), json.dumps(scenario))
        wd = os.path.join(self.tmp, "wd%d" % self.n)
        os.makedirs(wd)
        e = {"PATH": stubs + ":" + SYSBIN, "HOME": self.tmp, "TMPDIR": wd, "LANG": "C", "DOCKER_CONFIG": "/nonexistent/user-docker",
             "KUBECONFIG": "/nonexistent/kube", "TRIVY_SECRET": "x", "DOCKER_HOST": "unix://" + sockpath}
        if drop_docker_host:
            e.pop("DOCKER_HOST")
        e.update(env or {})
        ev = evidence or os.path.join(self.tmp, "ev%d" % self.n)
        cfg = H.Config(repo=repo, pins_path=pins_file or os.path.join(repo, "scripts", "budget-store-pins.json"), env=e, tmpdir=wd,
                       machine="arm64", out=io.StringIO())
        cfg.term, cfg.kill = 2.0, 1.0
        cfg.t.update({"pull": 20, "scan": 20, "build": 20, "test": 20, "create": 20, "git": 20, "tool": 20, "docker": 20, "manifest": 20,
                      "ready_interval": 0.01, "ready_tries": 5, "ready_each": 10, "stop": 20, "ready_tries": 5})
        if tweak:
            tweak(cfg)
        cfg.evidence = ev
        rc = H.run_scan_only(cfg, scan) if scan else H.run_lifecycle(cfg)
        r = Run(rc, cfg.out.getvalue(), ev, stubs, None)
        r.wd, r.repo, r.cfg, r.sock = wd, repo, cfg, sockpath
        return r

    def ok_run(self, **kw):
        r = self.go(**kw)
        self.assertEqual(r.rc, 0, r.out)
        return r

    def assertFailed(self, r, text=None):
        self.assertNotEqual(r.rc, 0, "a failing run must not exit 0\n" + r.out)
        if text:
            self.assertIn(text, r.out)
        if os.path.exists(os.path.join(r.ev, "RESULT.json")):
            self.assertEqual(r.result()["status"], "FAIL")

    def assertNoCreate(self, r):
        for sub in ("create", "start", "stop", "rm"):
            self.assertNotIn(sub, r.subs())
        self.assertEqual(r.containers(), {})

    def assertNoDestruction(self, r):
        self.assertNotIn("stop", r.subs())
        self.assertNotIn("rm", r.subs())

    def workdir_left(self, r):
        return [n for n in os.listdir(r.wd) if n.startswith("budget-store")]


# ======================================================================================================
class SuccessAndContractTests(Base):
    def test_complete_pass_exits_zero_and_every_control_agrees(self):
        r = self.ok_run()
        self.assertEqual(H.check_evidence(r.ev, r.cfg), [])
        cfg = H.Config(repo=r.repo, pins_path=r.cfg.pins_path, out=io.StringIO())
        self.assertEqual(H.run_check_evidence(cfg, r.ev), 0)
        self.assertEqual(r.result()["status"], "PASS")
        self.assertEqual(self.workdir_left(r), [], "the private workdir must be removed")
        self.assertEqual(r.containers(), {}, "the fixture container must be removed")
        names = [c["name"] for c in jload(os.path.join(r.ev, "commands.json"))["commands"]]
        for step in H.REQUIRED_STEPS:
            self.assertIn(step, names)

    def test_evidence_layout_extensions_and_index(self):
        r = self.ok_run()
        index = jload(os.path.join(r.ev, "INDEX.json"))
        paths = [e["path"] for e in index["files"]]
        self.assertEqual(paths, sorted(paths))
        for p in paths:
            self.assertTrue(p.endswith((".log", ".json", ".txt")), p)
            self.assertFalse(p.endswith(".out"))
        for rel in H.REQUIRED_FILES:
            self.assertIn(rel, paths)
        on_disk = {os.path.relpath(os.path.join(b, f), r.ev) for b, _, fs in os.walk(r.ev) for f in fs} - {"INDEX.json"}
        self.assertEqual(on_disk, set(paths))
        for e in index["files"]:
            raw = slurp(os.path.join(r.ev, e["path"]), "rb")
            self.assertEqual((len(raw), H.sha256_bytes(raw)), (e["bytes"], e["sha256"]))

    def test_every_failure_class_exits_nonzero_and_a_failed_run_never_reads_as_pass(self):
        cases = {
            "scan": {"scan_rc": 1}, "ready": {"ready_after": 99}, "tests": {"binary": {"rc": 1, "lines": ["--- FAIL: TestBudgetX (0.1s)", "FAIL"]}},
            "rm": {"rm_noop": True}, "arch": {"daemon_arch": "amd64"},
        }
        for name, sc in cases.items():
            with self.subTest(name):
                r = self.go(sc)
                self.assertFailed(r)
                self.assertEqual(H.run_check_evidence(H.Config(repo=r.repo, pins_path=r.cfg.pins_path, out=io.StringIO()), r.ev), 1)

    def test_cli_has_no_override_or_success_mode(self):
        for argv in (["--run"], ["--check", "--evidence", "/x"], ["--image", "postgres:latest", "--run"], ["--dsn", "x", "--check"],
                     ["--success"], ["--run", "--evidence", "/x", "--endpoint", "tcp://x"], []):
            with self.subTest(argv=argv), self.assertRaises(SystemExit) as cm:
                H.main(argv, H.Config(out=io.StringIO()))
            self.assertEqual(cm.exception.code, 2)
        src = slurp(os.path.join(REPO, "scripts", "test-budget-store.py"))
        for flag in ("--image", "--dsn", "--endpoint", "--host", "--password", "--skip", "--success"):
            self.assertNotIn('"%s"' % flag, src)


class PinTests(Base):
    def test_unmodified_pins_agree_with_the_fake_repo(self):
        self.assertEqual(H.validate_pins(PINS, self.template), [])

    def test_wrong_pins_are_rejected(self):
        def mut(f):
            p = copy.deepcopy(PINS)
            f(p)
            return p
        wrong = {
            "manifest digest not hex": mut(lambda p: p["postgres"].update(manifest_digest="sha256:" + "z" * 64)),
            "reference differs from digest": mut(lambda p: p["postgres"].update(reference=p["postgres"]["reference"].replace("1b1eb5", "1b1eb6"))),
            "tag changed": mut(lambda p: p["postgres"].update(tag="17.11", reference="docker.io/library/postgres:17.11@" + p["postgres"]["manifest_digest"])),
            "children equal": mut(lambda p: p["postgres"]["children"].update({"linux/arm64": p["postgres"]["children"]["linux/amd64"]})),
            "child is the index": mut(lambda p: p["postgres"]["children"].update({"linux/arm64": p["postgres"]["manifest_digest"]})),
            "missing platform": mut(lambda p: p["postgres"]["children"].pop("linux/arm64")),
            "extra key": mut(lambda p: p.update(image_override="x")),
            "tmpfs": mut(lambda p: p["fixture"].update(tmpfs_size="1g")),
            "memory": mut(lambda p: p["fixture"].update(memory="2g")),
            "pids": mut(lambda p: p["fixture"].update(pids_limit=1024)),
            "coverage floor": mut(lambda p: p["integration"].update(coverage_minimum_percent=10)),
            "tag": mut(lambda p: p["integration"].update(tag="other")),
            "pgx version": mut(lambda p: p["pgx"].update(version="v5.11.0")),
            "pgx checksum": mut(lambda p: p["pgx"].update(module_h1="h1:" + "A" * 43 + "=")),
            "go version": mut(lambda p: p["go"].update(version="1.27.4")),
            "gitleaks": mut(lambda p: p["gitleaks"].update(version="8.30.0")),
            "trivy": mut(lambda p: p["trivy"].update(version="0.76.1")),
            "trivy sha": mut(lambda p: p["trivy"].update(linux_amd64_archive_sha256="0" * 64)),
            "baseline": mut(lambda p: p["baseline"].update(sha="abc")),
            "x/text": mut(lambda p: p["go_modules"].__setitem__(4, {"module": "golang.org/x/text", "version": "v0.40.0"})),
        }
        for name, pins in wrong.items():
            with self.subTest(name):
                self.assertNotEqual(H.validate_pins(pins, self.template), [], name)

    def test_repository_disagreement_is_rejected(self):
        def edit(rel, old, new):
            def f(repo):
                p = os.path.join(repo, rel)
                t = slurp(p)
                self.assertIn(old, t)
                write(p, t.replace(old, new))
            return f
        cases = {
            "go.mod pgx": edit("go.mod", "pgx/v5 v5.13.0", "pgx/v5 v5.12.0"), "go.mod text": edit("go.mod", "x/text v0.41.0", "x/text v0.40.0"),
            "go.mod go": edit("go.mod", "go 1.27.5", "go 1.27.4"), "go.sum": edit("go.sum", "Hl08", "Hl09"),
            "ci scanner": edit(".github/workflows/ci.yml", 'IMAGE_SCANNER_VERSION: "0.76.2"', 'IMAGE_SCANNER_VERSION: "0.76.1"'),
            "ci sha": edit(".github/workflows/ci.yml", "bc0fc726", "bc0fc727"),
            "ci timeout": edit(".github/workflows/ci.yml", "  budget-store:\n    name: budget store\n    runs-on: ubuntu-latest\n    timeout-minutes: 17",
                               "  budget-store:\n    name: budget store\n    runs-on: ubuntu-latest\n    timeout-minutes: 30"),
            "makefile": edit("Makefile", "IMAGE_SCANNER_VERSION ?= 0.76.2", "IMAGE_SCANNER_VERSION ?= 0.76.1"),
        }
        for name, mutate in cases.items():
            with self.subTest(name):
                repo = self.new_repo()
                self.n += 1
                mutate(repo)
                self.assertNotEqual(H.validate_pins(PINS, repo), [])

    def test_run_refuses_wrong_pins_before_any_docker_call(self):
        bad = copy.deepcopy(PINS)
        bad["baseline"]["sha"] = H.load_pins(os.path.join(self.template, "scripts", "budget-store-pins.json"))[0]["baseline"]["sha"]
        bad["postgres"]["manifest_digest"] = "sha256:" + "1" * 64
        pf = os.path.join(self.tmp, "bad-pins.json")
        write(pf, json.dumps(bad))
        r = self.go(pins_file=pf)
        self.assertFailed(r, "pins")
        self.assertEqual(r.docker(), [])
        self.assertFalse(os.path.exists(r.ev) and os.listdir(r.ev))

    def test_wrong_baseline_or_dirty_tree_is_refused(self):
        r = self.go(mutate_repo=lambda repo: write(os.path.join(repo, "untracked.txt"), "x"))
        self.assertFailed(r, "not clean")
        self.assertEqual(r.docker(), [])
        bad = copy.deepcopy(H.load_pins(os.path.join(self.template, "scripts", "budget-store-pins.json"))[0])
        bad["baseline"]["sha"] = "1" * 40
        pf = os.path.join(self.tmp, "p.json")
        write(pf, json.dumps(bad))
        r = self.go(pins_file=pf)
        self.assertFailed(r)
        self.assertEqual(r.docker(), [])

    def test_wrong_platform_and_image_identity_stop_before_any_container(self):
        cases = {
            "daemon arch differs from the host": ({"daemon_arch": "amd64"}, "not native"),
            "daemon os": ({"daemon_os": "windows"}, "not native"),
            "image is another platform": ({"image_platform": ["linux", "amd64"]}, "want linux/arm64"),
            "pinned manifest digest absent": ({"repo_digests": ["docker.io/library/postgres@sha256:" + "9" * 64]}, "pinned manifest digest"),
            "registry child differs": ({"child_override": {"linux/arm64": "sha256:" + "8" * 64}}, "child is"),
            "image id matches nothing pinned": ({"image_id": "sha256:" + "7" * 64}, "matches neither"),
        }
        for name, (sc, text) in cases.items():
            with self.subTest(name):
                r = self.go(sc)
                self.assertFailed(r, text)
                self.assertNoCreate(r)
                self.assertNotIn("scan-mock-image.sh", [c["tool"] for c in r.calls])

    def test_unsupported_host_machine_is_refused(self):
        r = self.go(tweak=lambda cfg: setattr(cfg, "machine", "riscv64"))
        self.assertFailed(r, "not native")
        self.assertNoCreate(r)


class TargetSafetyTests(Base):
    def test_unsafe_evidence_destinations_are_refused(self):
        def guarded(name, make):
            with self.subTest(name):
                path = make()
                r = self.go(evidence=path)
                self.assertNotEqual(r.rc, 0, r.out)
                self.assertEqual(r.docker(), [])
        guarded("relative", lambda: "relative/ev")
        guarded("dotdot", lambda: os.path.join(self.tmp, "a", "..", "ev"))
        guarded("missing parent", lambda: os.path.join(self.tmp, "nope", "ev"))
        d = os.path.join(self.tmp, "full")
        os.makedirs(d, mode=0o700)
        write(os.path.join(d, "old.log"), "x")
        guarded("not empty", lambda: d)
        link = os.path.join(self.tmp, "link")
        os.makedirs(os.path.join(self.tmp, "real"), mode=0o700)
        os.symlink(os.path.join(self.tmp, "real"), link)
        guarded("symlink", lambda: link)
        wide = os.path.join(self.tmp, "wide")
        os.makedirs(wide)
        os.chmod(wide, 0o755)
        guarded("group/world readable", lambda: wide)
        a_file = os.path.join(self.tmp, "afile")
        write(a_file, "x")
        guarded("a file", lambda: a_file)

    def test_evidence_inside_the_checkout_is_refused(self):
        repo = self.new_repo()
        r = self.go(repo=repo, evidence=os.path.join(repo, "evidence"))
        self.assertFailed(r, "outside the checkout")
        self.assertEqual(r.docker(), [])

    def test_remote_or_non_socket_docker_endpoints_are_refused(self):
        for host in ("tcp://127.0.0.1:2375", "ssh://user@host", "npipe:////./pipe/docker_engine", "unix://relative/path", "", "unix:///nonexistent/docker.sock"):
            with self.subTest(host):
                r = self.go(env={"DOCKER_HOST": host})
                self.assertFailed(r)
                self.assertEqual(r.docker(), [])
        plain = os.path.join(self.tmp, "plainfile")
        write(plain, "x")
        r = self.go(env={"DOCKER_HOST": "unix://" + plain})
        self.assertFailed(r, "not a Unix socket")

    def test_context_endpoint_is_resolved_when_docker_host_is_unset(self):
        r = self.go({}, drop_docker_host=True)
        self.assertEqual(r.rc, 0, r.out)
        self.assertEqual(r.subs()[0], "context inspect")
        remote = self.go({"endpoint": "tcp://10.0.0.1:2376"}, drop_docker_host=True)
        self.assertFailed(remote, "Unix-socket")
        self.assertNoCreate(remote)

    def test_private_registry_config_and_pinned_endpoint_reach_every_docker_call(self):
        r = self.ok_run()
        sock = "unix://" + r.sock
        for c in r.calls:
            if c["tool"] == "docker" and c["argv"][0] != "context":
                self.assertEqual(c["env"]["DOCKER_HOST"], sock)
                self.assertNotEqual(c["env"]["DOCKER_CONFIG"], "/nonexistent/user-docker", "the user's Docker configuration must not be used")
                self.assertTrue(c["env"]["DOCKER_CONFIG"].startswith(r.wd))
                self.assertTrue(c["env"]["config_json"])
            self.assertIsNone(c["env"].get("KUBECONFIG"))
        scan = [c for c in r.calls if c["tool"] == "scan-mock-image.sh"][0]
        self.assertEqual(scan["env"]["trivy_vars"], [], "TRIVY_* from the caller must not reach the scanner")
        self.assertEqual(scan["env"]["SCAN_TRIVY_VERSION"], "0.76.2")
        self.assertEqual(scan["argv"], ["sha256:" + "c" * 64])

    def test_name_collision_never_touches_the_foreign_container(self):
        self.n += 1
        stubs = self.stubs({})
        foreign = {"id": "f" * 64, "name": "x", "labels": {}, "tmpfs": {}, "memory": 0, "nano_cpus": 0, "pids": 0, "restart": "no", "running": True}
        # the harness picks a random name, so collide by making every create "conflict" with a pre-existing container
        sc = {"actions": {"docker create": {"rc": 125, "stderr": "Conflict. The container name is already in use\n"}}}
        write(os.path.join(stubs, "state.json"), json.dumps({"containers": {foreign["id"]: foreign}, "counters": {}}))
        r = self.go(sc, stubs=stubs)
        self.assertFailed(r, "NOT removed by name")
        self.assertNoDestruction(r)
        self.assertIn(foreign["id"], r.containers())

    def test_run_ids_are_unique_and_names_carry_the_exact_prefix(self):
        a, b = self.ok_run(), self.ok_run()
        ra, rb = a.result()["run_id"], b.result()["run_id"]
        self.assertNotEqual(ra, rb)
        for r, rid in ((a, ra), (b, rb)):
            create = [x for x in r.docker() if x[:1] == ["create"]][0]
            self.assertEqual(create[create.index("--name") + 1], "agentplane-p2t3-" + rid)


class ArgvAndCredentialTests(Base):
    def test_create_argv_is_exact(self):
        r = self.ok_run()
        rid = r.result()["run_id"]
        create = [x for x in r.docker() if x[:1] == ["create"]][0]
        env_file = create[create.index("--env-file") + 1]
        self.assertEqual(os.path.basename(env_file), "fixture.env")
        self.assertTrue(env_file.startswith(r.wd))
        self.assertEqual(create, ["create", "--pull", "never", "--name", "agentplane-p2t3-" + rid,
                                  "--label", "org.agentplane.owner=p2-t3-budget-store", "--label", "org.agentplane.run-id=" + rid,
                                  "--restart", "no", "--tmpfs", "/var/lib/postgresql/data:size=512m", "--memory", "1g", "--cpus", "1",
                                  "--pids-limit", "256", "--publish", "127.0.0.1::5432", "--env-file", env_file, PINS["postgres"]["reference"]])
        for forbidden in ("--volume", "-v", "--mount", "--privileged", "--network", "-p", "--publish-all", "-P", "--rm"):
            self.assertNotIn(forbidden, create)

    def test_build_run_and_docker_argv_integrity(self):
        r = self.ok_run()
        go = [c for c in r.calls if c["tool"] == "go" and c["argv"][0] == "test"][0]
        self.assertEqual(go["argv"][:6], ["test", "-tags=budgetintegration", "-race", "-cover", "-c", "-o"])
        self.assertEqual(go["argv"][-1], "./internal/gateway/budget")
        self.assertEqual((go["env"]["GOTOOLCHAIN"], go["env"]["GOFLAGS"]), ("local", "-mod=readonly"))
        self.assertEqual(go["cwd"], r.repo)
        run = [c for c in jload(os.path.join(r.ev, "commands.json"))["commands"] if c["name"] == "test-run"][0]["argv"]
        self.assertEqual(run[1:4], ["-test.v", "-test.count=1", "-test.timeout=8m"])
        self.assertTrue(run[4].startswith("-test.coverprofile=" + r.wd))
        self.assertEqual(len(run), 5)
        cid = "ab" * 32
        self.assertEqual([x for x in r.docker() if x[:1] in (["stop"], ["rm"], ["start"])], [["start", cid], ["stop", "--time", "10", cid], ["rm", cid]])
        allowed = {"context inspect", "version", "pull", "image inspect", "manifest inspect", "create", "container inspect", "start", "port", "exec", "stop", "rm", "ps"}
        self.assertLessEqual(set(r.subs()), allowed)
        for argv in r.docker():
            for bad in ("prune", "-f", "--force", "-v", "--volumes", "run", "kill", "system", "volume", "network"):
                self.assertNotIn(bad, argv)
            if argv[:1] == ["exec"]:
                self.assertEqual(argv[1], cid)

    def test_fixture_reaches_the_test_binary_only_through_the_four_variables(self):
        r = self.ok_run()
        out = r.log("test-run").decode()
        keys = re.search(r"^ENVKEYS (.*)$", out, re.M).group(1).split()
        self.assertEqual(sorted(k for k in keys if k.startswith("BUDGET_IT_")), ["BUDGET_IT_ADMIN_USER", "BUDGET_IT_HOST", "BUDGET_IT_PASSWORD_FILE", "BUDGET_IT_PORT"])
        for leaked in ("KUBECONFIG", "TRIVY_SECRET", "DOCKER_HOST", "DOCKER_CONFIG", "POSTGRES_PASSWORD"):
            self.assertNotIn(leaked, keys)
        self.assertIn("mode=600 cwd_ok=True host=127.0.0.1 port=55432 user=postgres", out)

    def test_password_never_appears_in_argv_or_evidence(self):
        r = self.ok_run()
        # the password is random per run; recover it from nowhere: it must not be derivable from any recorded file
        for base, _, files in os.walk(r.ev):
            for f in files:
                raw = slurp(os.path.join(base, f), "rb")
                self.assertIsNone(re.search(rb"POSTGRES_PASSWORD", raw), f)
                self.assertIsNone(re.search(rb"://[^\s/:@]+:[^\s/@]+@", raw), f)
        for c in r.calls:
            for a in c["argv"]:
                self.assertNotRegex(a, r"(?i)password=|postgres://")
        fx = jload(os.path.join(r.ev, "fixture.json"))
        self.assertEqual(fx["host"], "127.0.0.1")
        self.assertNotIn("password", json.dumps(fx).lower().replace("budget_it_password_file", ""))

    def test_a_leaked_password_in_test_output_fails_the_run(self):
        r = self.go({"binary": {"leak": True}})
        self.assertFailed(r, "credential hygiene")
        self.assertEqual(r.containers(), {}, "the fixture is still removed")
        cfg = H.Config(repo=r.repo, pins_path=r.cfg.pins_path, out=io.StringIO())
        self.assertEqual(H.run_check_evidence(cfg, r.ev), 1)


class FailureFlowTests(Base):
    def test_scanner_failures_stop_before_the_database(self):
        for name, sc, text in (("gate", {"scan_rc": 1}, "did not pass"), ("incomplete", {"scan_rc": 2}, "did not pass"),
                               ("exit zero without a report", {"scan_incomplete": True}, "incomplete scan evidence"),
                               ("wrong scanner version in the record", {"scan_version": "0.76.1"}, "does not record Trivy")):
            with self.subTest(name):
                r = self.go(sc)
                self.assertFailed(r, text)
                self.assertNoCreate(r)
                self.assertNotIn("test", [c["argv"][0] for c in r.calls if c["tool"] == "go" and c["argv"]])
                self.assertEqual(jload(os.path.join(r.ev, "image-gate.json"))["status"], "fail")

    def test_build_failure_creates_no_container(self):
        r = self.go({"actions": {"go test": {"rc": 2}}})
        self.assertFailed(r, "test-build failed")
        self.assertNoCreate(r)

    def test_database_never_ready_fails_and_still_removes_the_fixture(self):
        r = self.go({"ready_after": 99})
        self.assertFailed(r, "never became ready")
        self.assertEqual(r.containers(), {})
        self.assertGreaterEqual(len([s for s in r.subs() if s == "exec"]), 5)
        self.assertEqual(self.workdir_left(r), [])

    def test_transient_unreadiness_then_ready_passes(self):
        r = self.ok_run(scenario={"ready_after": 3})
        self.assertEqual(jload(os.path.join(r.ev, "fixture.json"))["ready_attempts"], 4)

    def test_start_failure_removes_the_known_container(self):
        r = self.go({"actions": {"docker start": {"rc": 1}}})
        self.assertFailed(r, "fixture-start failed")
        self.assertEqual(r.containers(), {})
        self.assertIn("rm", r.subs())

    def test_migration_and_role_failures_keep_exact_raw_output(self):
        for name, lines in (("migration", ["=== RUN   TestBudgetMigrations", "    store_test.go:10: migration failed: syntax error", "--- FAIL: TestBudgetMigrations (0.1s)", "FAIL"]),
                            ("role", ["=== RUN   TestBudgetRoleGrants", "    roles_test.go:20: runtime role has DELETE", "--- FAIL: TestBudgetRoleGrants (0.1s)", "FAIL"])):
            with self.subTest(name):
                r = self.go({"binary": {"rc": 1, "lines": lines}})
                self.assertFailed(r, "integration test binary failed")
                raw = r.log("test-run").decode()
                # The binary's own collection marker follows its test lines; both are kept byte for byte.
                self.assertTrue(raw.endswith("\n".join(lines) + "\nBUDGET-IT-COLLECTED: helpers=all backends=0\n"), raw)
                self.assertEqual(r.containers(), {})
                self.assertEqual(H.check_evidence(r.ev, r.cfg) != [], True)

    def test_skipped_tests_a_zero_test_matrix_and_low_coverage_all_fail(self):
        cases = {
            "skip": {"lines": ["=== RUN   TestBudgetA", "--- PASS: TestBudgetA (0.0s)", "=== RUN   TestBudgetB", "--- SKIP: TestBudgetB (0.0s)", "PASS"]},
            "subtest skip": {"lines": ["=== RUN   TestBudgetA", "    --- SKIP: TestBudgetA/x (0.0s)", "--- PASS: TestBudgetA (0.0s)", "PASS"]},
            "stubbed-out matrix (no tests)": {"lines": ["PASS"]},
            "no tests warning": {"lines": ["testing: warning: no tests to run", "PASS"]},
            "silent no-op": {"lines": []},
            "missing final PASS": {"lines": ["=== RUN   TestBudgetA", "--- PASS: TestBudgetA (0.0s)"]},
            "panic": {"lines": ["=== RUN   TestBudgetA", "--- PASS: TestBudgetA (0.0s)", "panic: boom", "PASS"]},
            "unfinished": {"lines": ["=== RUN   TestBudgetA", "--- PASS: TestBudgetA (0.0s)", "=== RUN   TestBudgetB", "PASS"]},
            "low coverage": {"cover": ["mode: atomic", "example.com/fake/internal/gateway/budget/s.go:1.1,2.2 3 1", "example.com/fake/internal/gateway/budget/s.go:3.1,4.2 7 0"]},
            "no budget statements": {"cover": ["mode: atomic", "example.com/fake/other/x.go:1.1,2.2 3 1"]},
            "no profile": {"cover": None},
        }
        for name, b in cases.items():
            with self.subTest(name):
                r = self.go({"binary": b})
                self.assertFailed(r)
                cfg = H.Config(repo=r.repo, pins_path=r.cfg.pins_path, out=io.StringIO())
                self.assertEqual(H.run_check_evidence(cfg, r.ev), 1)
                self.assertEqual(r.containers(), {})

    def test_exact_coverage_boundary(self):
        edge = {"cover": ["mode: atomic", "example.com/fake/internal/gateway/budget/s.go:1.1,2.2 7 1", "example.com/fake/internal/gateway/budget/s.go:3.1,4.2 3 0"]}
        self.assertEqual(self.go({"binary": edge}).rc, 0)

    def test_aggregate_status_reports_every_failure(self):
        r = self.go({"binary": {"rc": 1, "lines": ["--- FAIL: TestBudgetA (0.0s)", "FAIL"]}, "rm_noop": True})
        self.assertFailed(r)
        failures = " | ".join(r.result()["failures"])
        self.assertIn("integration test binary failed", failures)
        self.assertIn("cleanup failed", failures)
        self.assertIn("RETAINED", failures)

    def test_missing_docker_go_or_trivy_fails(self):
        for tool in ("docker", "go", "trivy"):
            with self.subTest(tool):
                self.n += 1
                stubs = self.stubs({})
                os.unlink(os.path.join(stubs, tool))
                r = self.go(stubs=stubs)
                self.assertFailed(r, "was not found on PATH")

    def test_wrong_tool_versions_fail(self):
        self.assertFailed(self.go({"go_version": "1.27.4"}), "go identity")
        self.assertFailed(self.go({"trivy_version": "0.76.1"}), "trivy identity")


class PortAndObservationTests(Base):
    def test_published_address_must_be_one_loopback_port(self):
        for out in ("0.0.0.0:5432\n", "127.0.0.1:5432\n[::]:5432\n", "\n", "127.0.0.1:0\n", "localhost:5432\n"):
            with self.subTest(out):
                r = self.go({"port_output": out})
                self.assertFailed(r, "published address")
                self.assertEqual(r.containers(), {})

    def test_container_configuration_deviations_fail_and_are_cleaned(self):
        cases = {"mounts": {"mounts": [{"Type": "volume"}]}, "bind": {"inspect_override": {"binds": ["/etc:/etc"]}, "override_from": 1},
                 "restart": {"inspect_override": {"restart": "always"}, "override_from": 1},
                 "memory": {"inspect_override": {"memory": 0}, "override_from": 1}, "pids": {"inspect_override": {"pids": 0}, "override_from": 1},
                 "tmpfs": {"inspect_override": {"tmpfs": {"/var/lib/postgresql/data": "size=1g"}}, "override_from": 1}}
        for name, sc in cases.items():
            with self.subTest(name):
                r = self.go(sc)
                self.assertFailed(r)
                self.assertNotIn("start", r.subs())
                self.assertEqual(r.containers(), {}, "an identified, non-conforming owned container is removed")

    def test_observation_failures_fail_closed(self):
        r = self.go({"actions": {"docker container inspect": {"rc": 1}}})
        self.assertFailed(r)
        self.assertNoDestruction(r)    # cannot verify identity, so nothing is stopped or removed
        self.assertNotEqual(r.containers(), {})
        self.assertIn("NOT stopped or removed", r.out)

    def test_collection_failures_fail(self):
        r = self.go({"actions": {"docker version": {"rc": 1}}})
        self.assertFailed(r)
        self.assertNoCreate(r)
        r = self.go({"actions": {"docker manifest inspect": {"rc": 1}}})
        self.assertFailed(r)
        self.assertNoCreate(r)
        r = self.go({"actions": {"docker pull": {"rc": 1}}})
        self.assertFailed(r)
        self.assertNoCreate(r)


def commit_edit(rel, fn):
    """A mutate_repo hook that edits one tracked file and COMMITS it, so the tree stays clean."""
    def f(repo):
        path = os.path.join(repo, rel)
        write(path, fn(slurp(path) if os.path.exists(path) else ""))
        sh("git", "add", rel, cwd=repo)
        sh("git", "commit", "-q", "-m", "edit " + rel, cwd=repo)
    return f


class ImageDispositionGuardTests(Base):
    """Finding 1 safeguard: the scan always runs, but no build/container/database exists unless the owner's
    APPROVED disposition matches this exact index/child/platform. The real record is PENDING."""
    REL = "agents/plans/P2-T3-image-disposition.json"

    def edited(self, fn):
        def mutate(rec):
            fn(rec)
            return json.dumps(rec, indent=2) + "\n"
        return commit_edit(self.REL, lambda text: mutate(json.loads(text)))

    def assertGuarded(self, r, text):
        self.assertFailed(r, "owner image disposition")
        self.assertIn(text, r.out)
        self.assertNoCreate(r)
        self.assertEqual([c["argv"][0] for c in r.calls if c["tool"] == "go" and c["argv"] and c["argv"][0] != "version"], [],
                         "no test binary may even be built while the disposition is not approved")
        self.assertIn("image-scan", [c["name"] for c in jload(os.path.join(r.ev, "commands.json"))["commands"]],
                      "the unchanged gate must still run while waiting for disposition")
        self.assertEqual(jload(os.path.join(r.ev, "image-gate.json"))["disposition"]["status"], "not-approved")

    def test_the_real_disposition_is_pending_and_refused_for_both_platforms(self):
        raw = slurp(os.path.join(REPO, self.REL), "rb")
        for plat in ("linux/amd64", "linux/arm64"):
            problems = H.disposition_problems(raw, PINS, plat)
            self.assertTrue(any("not APPROVED" in x for x in problems), problems)
            self.assertTrue(any("does not permit fixture creation" in x for x in problems), problems)

    def test_pending_record_blocks_creation_even_when_the_scan_passes(self):
        r = self.go(mutate_repo=self.edited(lambda o: o.update(status="PENDING_OWNER_IMAGE_SELECTION", fixture_creation_permitted=False,
                                                              owner_decision=None, approved_at=None, scan_evidence=[])))
        self.assertGuarded(r, "not APPROVED")

    def test_missing_unreadable_and_malformed_records_block(self):
        r = self.go(mutate_repo=commit_edit(self.REL, lambda t: "{not json"))
        self.assertGuarded(r, "not valid JSON")
        def gone(repo):
            sh("git", "rm", "-q", self.REL, cwd=repo)
            sh("git", "commit", "-q", "-m", "drop", cwd=repo)
        self.n += 1
        r = self.go(mutate_repo=gone)
        self.assertNotEqual(r.rc, 0, r.out)
        self.assertNoCreate(r)

    def test_each_mismatch_or_missing_decision_blocks(self):
        other = "sha256:" + "9" * 64
        cases = {
            "wrong index": (lambda o: o.update(image_index="docker.io/library/postgres:17.12-alpine@" + other), "pinned reference"),
            "wrong child": (lambda o: o["native_children"].update({"linux/arm64": other}), "native child"),
            "missing platform": (lambda o: o["native_children"].pop("linux/arm64"), "native child"),
            "creation not permitted": (lambda o: o.update(fixture_creation_permitted=False), "does not permit"),
            "no owner decision": (lambda o: o.update(owner_decision=None), "owner decision"),
            "no approval time": (lambda o: o.update(approved_at=None), "owner decision"),
            "no scan evidence": (lambda o: o.update(scan_evidence=[]), "no scan evidence"),
            "exception recorded": (lambda o: o.update(exception={"digest": "x"}), "exception"),
            "extra key": (lambda o: o.update(unexpected=True), "exactly the keys"),
            "truthy but not true": (lambda o: o.update(fixture_creation_permitted="yes"), "does not permit"),
        }
        for name, (fn, text) in cases.items():
            with self.subTest(name):
                self.n += 1
                self.assertGuarded(self.go(mutate_repo=self.edited(fn)), text)

    def test_amd64_requires_its_own_child_not_just_the_arm64_one(self):
        r = self.go({"daemon_arch": "amd64", "image_platform": ["linux", "amd64"]}, tweak=lambda c: setattr(c, "machine", "amd64"),
                    mutate_repo=self.edited(lambda o: o["native_children"].update({"linux/amd64": "sha256:" + "8" * 64})))
        self.assertGuarded(r, "native child for linux/amd64")

    def test_an_approved_record_lets_the_run_proceed_and_is_bound_into_the_evidence(self):
        r = self.ok_run()
        disp = jload(os.path.join(r.ev, "image-gate.json"))["disposition"]
        self.assertEqual(disp["status"], "approved")
        self.assertEqual(disp["sha256"], H.sha256_file(os.path.join(r.repo, self.REL)))
        self.assertIn(self.REL, jload(os.path.join(r.ev, "source.json"))["files"])

    def test_a_failing_scan_is_still_reported_as_the_gate_even_with_approval(self):
        r = self.go({"scan_rc": 1})
        self.assertFailed(r, "did not pass")
        self.assertNoCreate(r)


class CreateAmbiguityTests(Base):
    def test_unusable_create_output_is_not_removed_by_name(self):
        r = self.go({"create_garbage": True})
        self.assertFailed(r, "NOT removed by name")
        self.assertNoDestruction(r)
        self.assertEqual(len(r.containers()), 1, "the possibly created container is left for manual inspection")
        self.assertNotEqual(self.workdir_left(r), [], "private files stay until the fixture is confirmed gone")
        self.assertIn("RETAINED for inspection", r.out)
        self.assertEqual(r.summary()["workdir"], "RETAINED")

    def test_create_timeout_is_ambiguous_and_not_removed(self):
        r = self.go({"actions": {"docker create": {"sleep": 30, "ignore_term": True}}}, tweak=lambda cfg: (cfg.t.update(create=0.3), setattr(cfg, "term", 0.2), setattr(cfg, "kill", 0.5)))
        self.assertFailed(r, "NOT removed by name")
        self.assertNoDestruction(r)
        entry = [c for c in jload(os.path.join(r.ev, "commands.json"))["commands"] if c["name"] == "fixture-create"][0]
        self.assertTrue(entry["timed_out"] and entry["escalated"])
        self.assertNotEqual(self.workdir_left(r), [])
        self.assertEqual(r.summary()["workdir"], "RETAINED")

    def test_create_failure_with_nonzero_exit_is_ambiguous_too(self):
        r = self.go({"actions": {"docker create": {"rc": 1}}})
        self.assertFailed(r, "NOT removed by name")
        self.assertNoDestruction(r)
        self.assertNotEqual(self.workdir_left(r), [])

    def test_interrupt_inside_create_is_ambiguous_and_retains_private_files(self):
        r = self.go({"actions": {"docker create": {"sig": "SIGTERM", "sleep": 30}}})
        self.assertEqual(r.rc, 143, r.out)
        self.assertNoDestruction(r)
        self.assertNotEqual(self.workdir_left(r), [])
        self.assertEqual(r.summary()["workdir"], "RETAINED")


class ForeignAndBroadDeleteTests(Base):
    def test_cleanup_refuses_when_identity_changed(self):
        cases = {
            "other run label": {"labels": {"org.agentplane.owner": "p2-t3-budget-store", "org.agentplane.run-id": "someone-else"}},
            "other owner": {"labels": {"org.agentplane.owner": "other", "org.agentplane.run-id": "x"}},
            "no labels": {"labels": {}},
            "other name": {"name": "/prod-database"},
            "other image": {"image": "sha256:" + "6" * 64},
            "other id": {"id": "e" * 64},
        }
        for name, ov in cases.items():
            with self.subTest(name):
                r = self.go({"inspect_override": ov, "override_from": 2})
                self.assertFailed(r, "NOT stopped or removed")
                self.assertNoDestruction(r)
                self.assertNotEqual(r.containers(), {})
                self.assertEqual(self.workdir_left(r) != [], True, "private files are retained when the fixture is")

    def test_no_name_label_or_filter_based_removal_ever(self):
        cid = "ab" * 32
        for sc in ({}, {"ready_after": 99}, {"rm_noop": True}, {"scan_rc": 1}):
            r = self.go(sc)
            for argv in r.docker():
                if argv[:1] in (["stop"], ["rm"]):
                    self.assertEqual(argv[-1], cid)
                    self.assertNotIn("--filter", argv)
                if argv[:1] == ["ps"]:
                    self.assertEqual(argv, ["ps", "-a", "-q", "--no-trunc", "--filter", "id=" + cid])

    def test_cleanup_step_failures_are_not_suppressed(self):
        for name, sc, text in (("stop", {"actions": {"docker stop": {"rc": 1}}}, "cleanup failed"), ("remove", {"actions": {"docker rm": {"rc": 1}}}, "cleanup failed"),
                               ("still present", {"rm_noop": True}, "NOT verified")):
            with self.subTest(name):
                r = self.go(sc)
                self.assertFailed(r, text)
                self.assertNotEqual(self.workdir_left(r), [], "private files stay while the fixture may exist")

    def test_unconfirmed_collection_retains_fixture_and_private_files(self):
        original = H.Lifecycle.run_tests

        def lose(self_):
            try:
                original(self_)
            finally:
                self_.test_child._state = op.State.LOST
                self_.test_child._lost_reason = "simulated: waitpid reported it is not our child"
        H.Lifecycle.run_tests = lose
        self.addCleanup(setattr, H.Lifecycle, "run_tests", original)
        r = self.go()
        self.assertFailed(r, "RETAINED")
        self.assertNoDestruction(r)
        self.assertNotEqual(r.containers(), {})
        self.assertNotEqual(self.workdir_left(r), [])


class CancellationTests(Base):
    def test_signals_during_each_stage_still_run_cleanup(self):
        for sig, code in (("SIGTERM", 143), ("SIGINT", 130), ("SIGHUP", 129)):
            with self.subTest(sig):
                r = self.go({"actions": {"docker exec": {"sig": sig, "sleep": 30}}, "ready_after": 0})
                self.assertEqual(r.rc, code, r.out)
                self.assertEqual(r.containers(), {}, "the fixture is removed after an interrupt")
                self.assertEqual(r.result()["status"], "FAIL")
                self.assertEqual(self.workdir_left(r), [])

    def test_interrupt_before_the_container_exists_creates_nothing(self):
        r = self.go({"actions": {"docker pull": {"sig": "SIGTERM", "sleep": 30}}})
        self.assertEqual(r.rc, 143, r.out)
        self.assertNoCreate(r)

    def test_interrupt_during_the_test_binary_collects_it_before_removal(self):
        r = self.go({"binary": {"sig": "SIGTERM", "sleep": 30}})
        self.assertEqual(r.rc, 143, r.out)
        entry = [c for c in jload(os.path.join(r.ev, "commands.json"))["commands"] if c["name"] == "test-run"][0]
        self.assertTrue(entry["interrupted"])
        self.assertEqual(entry["state"], "REAPED")
        # Reaping the binary is not proof that its helpers were collected: nothing is destroyed.
        self.assertEqual(len(r.containers()), 1)
        self.assertNotEqual(self.workdir_left(r), [])
        self.assertNotIn("stop", r.subs())
        self.assertIn("RETAINED", r.out)

    def test_deadline_kills_a_child_that_ignores_term_and_fails(self):
        r = self.go({"binary": {"sleep": 30, "ignore_term": True}}, tweak=lambda cfg: (cfg.t.update(test=0.4), setattr(cfg, "term", 0.2), setattr(cfg, "kill", 1.0)))
        self.assertFailed(r)
        entry = [c for c in jload(os.path.join(r.ev, "commands.json"))["commands"] if c["name"] == "test-run"][0]
        self.assertTrue(entry["timed_out"])
        self.assertTrue(entry["escalated"])
        self.assertEqual(entry["state"], "REAPED")
        self.assertEqual(len(r.containers()), 1, "a forcibly terminated binary cannot have collected its helpers: fixture retained")
        self.assertNotEqual(self.workdir_left(r), [])
        self.assertNotIn("stop", r.subs())
        self.assertNotIn("rm", r.subs())

    def test_forced_termination_with_a_live_helper_retains_fixture_and_private_files(self):
        r = self.go({"binary": {"helper": True, "sleep": 30, "ignore_term": True}},
                    tweak=lambda cfg: (cfg.t.update(test=0.6), setattr(cfg, "term", 0.2), setattr(cfg, "kill", 1.0)))
        self.assertFailed(r, "RETAINED")
        entry = [c for c in jload(os.path.join(r.ev, "commands.json"))["commands"] if c["name"] == "test-run"][0]
        self.assertTrue(entry["timed_out"] and entry["escalated"])
        self.assertEqual(len(r.containers()), 1)
        self.assertNotEqual(self.workdir_left(r), [])
        self.assertEqual(r.summary()["workdir"], "RETAINED")
        self.assertTrue(r.summary()["container"].startswith("RETAINED"))
        self.assertNotIn("stop", r.subs())
        self.assertNotIn("rm", r.subs())

    def test_clean_exit_without_the_collection_marker_is_not_proof(self):
        r = self.go({"binary": {"helper": True, "no_marker": True}})
        self.assertEqual(len(r.containers()), 1)
        self.assertNotEqual(self.workdir_left(r), [])
        self.assertEqual(r.summary()["workdir"], "RETAINED")
        self.assertNotEqual(r.rc, 0)

    def test_a_reported_leak_has_no_proof_and_retains_everything(self):
        # The real binary prints LEAK and exits 1 without the marker when a helper or budget session remains.
        r = self.go({"binary": {"helper": True, "no_marker": True, "rc": 1, "lines": ["--- PASS: TestBudgetX (0.1s)", "LEAK: runtime budget connections remain open"]}})
        self.assertFailed(r, "RETAINED")
        self.assertEqual(len(r.containers()), 1)
        self.assertNotEqual(self.workdir_left(r), [])
        self.assertNotIn("stop", r.subs())
        self.assertNotIn("rm", r.subs())

    def test_failing_tests_with_collected_helpers_still_clean_up(self):
        r = self.go({"binary": {"helper": True, "rc": 1, "lines": ["--- FAIL: TestBudgetX (0.1s)", "FAIL"]}})
        self.assertFailed(r)
        self.assertEqual(r.containers(), {}, "positive collection proof allows the fixture to be removed")
        self.assertEqual(self.workdir_left(r), [])

    def test_pull_deadline_stops_the_run_before_the_database(self):
        r = self.go({"actions": {"docker pull": {"sleep": 30}}}, tweak=lambda cfg: (cfg.t.update(pull=0.3), setattr(cfg, "term", 0.2)))
        self.assertFailed(r, "timed out")
        self.assertNoCreate(r)


class EvidenceControlTests(Base):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.probe = cls("test_the_generated_evidence_passes")
        cls.probe.setUp()
        cls.good = cls.probe.go()
        if cls.good.rc != 0:
            raise AssertionError(cls.good.out)
        cls.good_repo, cls.good_cfg_pins = cls.good.repo, cls.good.cfg.pins_path

    @classmethod
    def tearDownClass(cls):
        cls.probe.doCleanups()
        super().tearDownClass()

    def copy(self, name):
        dest = os.path.join(self.tmp, "ev-" + name)
        shutil.copytree(self.good.ev, dest)
        return dest

    def cfg(self):
        return H.Config(repo=self.good_repo, pins_path=self.good_cfg_pins, out=io.StringIO())

    def check(self, d):
        return H.check_evidence(d, self.cfg())

    def reindex(self, d):
        os.unlink(os.path.join(d, "INDEX.json"))
        idx = H.build_index(d, "x")
        run_id = jload(os.path.join(d, "RESULT.json"))["run_id"]
        idx["run_id"] = run_id
        write(os.path.join(d, "INDEX.json"), json.dumps(idx))

    def edit_json(self, d, rel, fn):
        p = os.path.join(d, rel)
        obj = jload(p)
        fn(obj)
        write(p, json.dumps(obj, indent=2, sort_keys=True) + "\n")

    def test_the_generated_evidence_passes(self):
        self.assertEqual(self.check(self.good.ev), [])

    def test_missing_extra_duplicate_and_truncated_files_are_detected(self):
        d = self.copy("missing")
        os.unlink(os.path.join(d, "commands", "01-source-head.log"))
        self.assertTrue(any("missing" in p for p in self.check(d)))
        d = self.copy("extra")
        write(os.path.join(d, "commands", "99-extra.log"), "x")
        self.assertTrue(any("not in INDEX" in p for p in self.check(d)))
        d = self.copy("dup")
        self.edit_json(d, "INDEX.json", lambda o: o["files"].append(dict(o["files"][0])))
        self.assertTrue(any("more than once" in p for p in self.check(d)))
        d = self.copy("trunc")
        p = os.path.join(d, "commands", "01-source-head.log")
        raw = slurp(p, "rb")
        write_bytes(p, raw[:-5])
        self.assertTrue(any("bytes" in x for x in self.check(d)))
        d = self.copy("altered")
        write_bytes(os.path.join(d, "commands", "01-source-head.log"), b"X" * len(raw))
        self.assertTrue(any("sha256" in x for x in self.check(d)))
        d = self.copy("noindex")
        os.unlink(os.path.join(d, "INDEX.json"))
        self.assertTrue(any("INDEX.json is missing" in x for x in self.check(d)))

    def test_ignored_or_unknown_extensions_are_rejected(self):
        d = self.copy("ext")
        write(os.path.join(d, "commands", "98-ignored.out"), "x")
        self.reindex(d)
        self.assertTrue(any("disallowed extension" in p for p in self.check(d)))

    def test_status_and_required_step_failures(self):
        d = self.copy("status")
        self.edit_json(d, "RESULT.json", lambda o: o.update(status="FAIL"))
        self.reindex(d)
        self.assertNotEqual(self.check(d), [])
        d = self.copy("pop")
        self.edit_json(d, "commands.json", lambda o: o["commands"].pop(5))
        self.reindex(d)
        self.assertTrue(any("sequence" in p or "required step" in p for p in self.check(d)))
        d = self.copy("exit")
        self.edit_json(d, "commands.json", lambda o: o["commands"][3].update(exit_code=1))
        self.reindex(d)
        self.assertTrue(any("exited" in p for p in self.check(d)))
        d = self.copy("esc")
        self.edit_json(d, "commands.json", lambda o: o["commands"][3].update(escalated=True))
        self.reindex(d)
        self.assertTrue(any("did not end cleanly" in p for p in self.check(d)))

    def test_evidence_without_an_approved_disposition_is_rejected(self):
        d = self.copy("disp-missing")
        self.edit_json(d, "image-gate.json", lambda o: o.pop("disposition"))
        self.reindex(d)
        self.assertTrue(any("disposition" in p for p in self.check(d)))
        d = self.copy("disp-pending")
        self.edit_json(d, "image-gate.json", lambda o: o["disposition"].update(status="not-approved"))
        self.reindex(d)
        self.assertTrue(any("disposition" in p for p in self.check(d)))
        d = self.copy("disp-hash")
        self.edit_json(d, "image-gate.json", lambda o: o["disposition"].update(sha256="0" * 64))
        self.reindex(d)
        self.assertTrue(any("differs from the one the run used" in p for p in self.check(d)))

    def test_integration_results_are_rederived_from_raw_output(self):
        for name, new in (("skip", b"--- SKIP: TestBudgetX (0.0s)\nPASS\n"), ("zero", b"PASS\n"), ("fail", b"--- FAIL: TestBudgetX (0.0s)\nFAIL\n")):
            with self.subTest(name):
                d = self.copy("raw-" + name.replace(" ", "-"))
                entry = [c for c in jload(os.path.join(d, "commands.json"))["commands"] if c["name"] == "test-run"][0]
                write_bytes(os.path.join(d, entry["log"]), new)
                self.edit_json(d, "commands.json", lambda o: [c.update(bytes=len(new)) for c in o["commands"] if c["name"] == "test-run"])
                self.reindex(d)
                self.assertNotEqual(self.check(d), [])

    def test_coverage_cleanup_gate_and_identity_failures(self):
        mutations = {
            "coverage": lambda d: write(os.path.join(d, "integration", "coverage.txt"), "mode: atomic\nexample.com/fake/internal/gateway/budget/a.go:1.1,2.2 9 0\nexample.com/fake/internal/gateway/budget/a.go:3.1,4.2 1 1\n"),
            "cleanup": lambda d: self.edit_json(d, "fixture.json", lambda o: o["cleanup"].update(absent_verified=False)),
            "stop exit": lambda d: self.edit_json(d, "fixture.json", lambda o: o["cleanup"].update(stop_exit=1)),
            "gate": lambda d: self.edit_json(d, "image-gate.json", lambda o: o.update(status="fail")),
            "image id": lambda d: self.edit_json(d, "image-gate.json", lambda o: o.update(image_id="sha256:" + "0" * 64)),
            "pinned digest": lambda d: self.edit_json(d, "pins-observed.json", lambda o: o.update(manifest_digest="sha256:" + "0" * 64)),
            "child digest": lambda d: self.edit_json(d, "pins-observed.json", lambda o: o.update(child_digest="sha256:" + "0" * 64)),
            "source head": lambda d: self.edit_json(d, "source.json", lambda o: o.update(head="0" * 40)),
            "source dirty": lambda d: self.edit_json(d, "source.json", lambda o: o.update(clean=False)),
            "source file": lambda d: self.edit_json(d, "source.json", lambda o: o["files"].update({"go.mod": "0" * 64})),
            "labels": lambda d: self.edit_json(d, "fixture.json", lambda o: o.update(labels={})),
            "port": lambda d: self.edit_json(d, "fixture.json", lambda o: o.update(host="0.0.0.0")),
            "restart": lambda d: self.edit_json(d, "fixture.json", lambda o: o.update(restart="always")),
            "tools": lambda d: self.edit_json(d, "tools.json", lambda o: o.update(go="go version go1.26.0 x")),
            "trivy": lambda d: self.edit_json(d, "scan/trivy-version.json", lambda o: o.update(Version="0.1.0")),
            "report": lambda d: write(os.path.join(d, "scan", "trivy-report.json"), "{}"),
            "env": lambda d: self.edit_json(d, "integration/results.json", lambda o: o.update(environment={})),
            "credential": lambda d: write(os.path.join(d, "scan", "scan.log"), "POSTGRES_PASSWORD=hunter2\n"),
            "dsn": lambda d: write(os.path.join(d, "scan", "scan.log"), "postgres://postgres:secret@127.0.0.1/x\n"),
        }
        for name, mut in mutations.items():
            with self.subTest(name):
                d = self.copy("m-" + name.replace(" ", "-"))
                mut(d)
                self.reindex(d)
                self.assertNotEqual(self.check(d), [], name)

    def test_cli_check_evidence_exit_codes(self):
        self.assertEqual(H.run_check_evidence(self.cfg(), self.good.ev), 0)
        d = self.copy("cli")
        os.unlink(os.path.join(d, "INDEX.json"))
        self.assertEqual(H.run_check_evidence(self.cfg(), d), 1)
        self.assertEqual(H.run_check_evidence(self.cfg(), os.path.join(self.tmp, "absent")), 1)


class CheckModeTests(Base):
    def run_check(self, scenario=None, env=None, repo=None, pins_file=None, without=()):
        self.n += 1
        stubs = self.stubs(scenario or {})
        for tool in without:
            os.unlink(os.path.join(stubs, tool))
        write(os.path.join(stubs, "scenario.json"), json.dumps(scenario or {}))
        wd = os.path.join(self.tmp, "ck%d" % self.n)
        os.makedirs(wd)
        e = {"PATH": stubs + ":" + SYSBIN, "HOME": self.tmp, "TMPDIR": wd}
        e.update(env or {})
        repo = repo or self.new_repo()
        cfg = H.Config(repo=repo, pins_path=pins_file or os.path.join(repo, "scripts", "budget-store-pins.json"), env=e, tmpdir=wd, out=io.StringIO())
        cfg.term, cfg.kill = 2.0, 1.0
        rc = H.run_check(cfg)
        calls = jlines(os.path.join(stubs, "calls.jsonl")) if os.path.exists(os.path.join(stubs, "calls.jsonl")) else []
        return rc, cfg.out.getvalue(), calls, wd

    def test_check_never_calls_docker_and_creates_nothing(self):
        rc, out, calls, wd = self.run_check()
        self.assertEqual(rc, 0, out)
        self.assertNotIn("docker", [c["tool"] for c in calls])
        self.assertIn("tool docker: present (not invoked", out)
        self.assertEqual(os.listdir(wd), [])
        self.assertIn("tool gitleaks: ABSENT", out)

    def test_check_reports_absent_tools_without_failing(self):
        rc, out, calls, _ = self.run_check(without=("docker", "go", "trivy"))
        self.assertEqual(rc, 0, out)
        self.assertIn("tool go: ABSENT", out)
        self.assertIn("tool docker: ABSENT", out)

    def test_check_fails_on_wrong_pins_and_wrong_present_tools(self):
        repo = self.new_repo()
        p = os.path.join(repo, "go.mod")
        write(p, slurp(p).replace("pgx/v5 v5.13.0", "pgx/v5 v5.9.0"))
        rc, out, _, _ = self.run_check(repo=repo)
        self.assertEqual(rc, 1)
        self.assertIn("pgx", out)
        self.assertEqual(self.run_check({"go_version": "1.20.0"})[0], 1)
        self.assertEqual(self.run_check({"trivy_version": "0.1.0"})[0], 1)


CANDS = jload(os.path.join(REPO, "scripts", "budget-image-candidates.json"))
SCAN_SUBS = {"context inspect", "version", "pull", "image inspect", "manifest inspect"}


def do_scan(case, cid="current", plat="arm64", scenario=None, **kw):
    """Run the scan-only evaluation of one candidate on one native platform inside any Base test case."""
    pg, config = H.candidate_pg(CANDS, cid, "linux/" + plat)
    pins = copy.deepcopy(PINS)
    pins["postgres"] = pg
    sc = {"daemon_arch": plat, "image_id": config, "config_digest": config, "image_platform": ["linux", plat]}
    sc.update(scenario or {})
    case.n += 1
    stubs = case.stubs(sc, pins)
    tweak = kw.pop("tweak", None)

    def t(cfg):
        cfg.machine = plat
        if tweak:
            tweak(cfg)
    return case.go(sc, stubs=stubs, tweak=t, scan=cid, **kw)


class ScanOnlyTests(Base):
    """Stage A bounded, scan-only evaluation: native platform, candidate identity, unchanged gate, no container ever."""

    def scan(self, *args, **kw):
        return do_scan(self, *args, **kw)

    def assertScanOnly(self, r):
        self.assertTrue(set(r.subs()) <= SCAN_SUBS, r.subs())
        self.assertEqual([c for c in r.calls if c["tool"] == "go"], [], "scan-only never builds or runs a test binary")
        self.assertEqual(r.containers(), {})
        res = r.result()
        self.assertEqual((res["scope"], res["database_created"], res["acceptance_eligible"]), ("scan-only", False, False))
        self.assertFalse(os.path.exists(os.path.join(r.ev, "fixture.json")))
        self.assertFalse(os.path.exists(os.path.join(r.ev, "integration")))

    def test_each_approved_candidate_and_native_platform_scans_and_verifies(self):
        for cid in H.CANDIDATE_IDS:
            for plat in ("amd64", "arm64"):
                with self.subTest("%s %s" % (cid, plat)):
                    r = self.scan(cid, plat)
                    self.assertEqual(r.rc, 0, r.out)
                    self.assertScanOnly(r)
                    self.assertEqual(H.check_scan_evidence(r.ev, r.cfg), (0, []))
                    obs = jload(os.path.join(r.ev, "candidate-observed.json"))
                    pg, config = H.candidate_pg(CANDS, cid, "linux/" + plat)
                    self.assertEqual((obs["reference"], obs["child_digest"], obs["config_digest"], obs["platform"]), (pg["reference"], pg["children"]["linux/" + plat], config, "linux/" + plat))
                    self.assertIn("scope=scan-only database_created=false acceptance_eligible=false", r.out)
                    pulls = [a for a in r.docker() if a[:1] == ["pull"]]
                    self.assertEqual(pulls, [["pull", "--platform", "linux/" + plat, pg["reference"]]], "only the approved immutable reference is pulled")
                    self.assertEqual(self.workdir_left(r), [], "private files are removed")

    def test_the_pending_disposition_does_not_matter_to_a_scan_only_run_but_still_blocks_the_full_run(self):
        pending = commit_edit("agents/plans/P2-T3-image-disposition.json", lambda t: slurp(os.path.join(REPO, "agents", "plans", "P2-T3-image-disposition.json")))
        r = self.scan("current", "arm64", mutate_repo=pending)
        self.assertEqual(r.rc, 0, r.out)
        self.n += 1
        full = self.go(mutate_repo=pending)
        self.assertFailed(full, "owner image disposition")
        self.assertNoCreate(full)

    def test_a_failing_gate_is_exit_one_with_every_byte_retained(self):
        r = self.scan("current", "amd64", {"scan_rc": 1})
        self.assertEqual(r.rc, 1, r.out)
        self.assertScanOnly(r)
        self.assertEqual(H.check_scan_evidence(r.ev, r.cfg), (1, []))
        for name in ("trivy-report.json", "trivy-version.json", "scan.log"):
            self.assertTrue(os.path.getsize(os.path.join(r.ev, "scan", name)) > 0, name)
        rep = jload(os.path.join(r.ev, "scan", "trivy-report.json"))
        ids = [v["VulnerabilityID"] for res in rep["Results"] for v in res["Vulnerabilities"]]
        self.assertEqual(ids, ["CVE-0000-0001", "CVE-0000-0002"], "every finding, fixable or not, is retained")
        self.assertEqual(r.result()["status"], "GATE-FAIL")
        self.assertIn("did not pass", r.out)
        self.assertNotEqual(H.run_check_scan_evidence(H.Config(repo=r.repo, pins_path=r.cfg.pins_path, out=io.StringIO()), r.ev), 0)

    def test_an_incomplete_scan_is_exit_two_and_keeps_partial_evidence(self):
        for name, sc in (("scanner could not finish", {"scan_rc": 2}), ("exit zero but no report", {"scan_incomplete": True})):
            with self.subTest(name):
                r = self.scan("bookworm", "arm64", sc)
                self.assertEqual(r.rc, 2, r.out)
                self.assertScanOnly(r)
                self.assertEqual(r.result()["status"], "INCOMPLETE")
                self.assertEqual(H.check_scan_evidence(r.ev, r.cfg)[0], 2)
                self.assertTrue(os.path.exists(os.path.join(r.ev, "commands", "12-image-scan.log")), "the scanner log is kept")
                self.assertTrue(r.result()["missing_scan_files"] or name == "scanner could not finish")

    def test_identity_mismatches_never_scan_and_are_incomplete(self):
        other = "sha256:" + "9" * 64
        cases = {
            "wrong native child": {"child_override": {"linux/arm64": other}},
            "wrong config": {"config_digest": other, "image_id": other},
            "image ID matches nothing pinned": {"image_id": other},
            "wrong index digest in the pulled image": {"repo_digests": ["docker.io/library/postgres@" + other]},
            "wrong object platform": {"image_platform": ["linux", "amd64"]},
            "daemon is not native": {"daemon_arch": "amd64"},
            "pull fails": {"actions": {"docker pull": {"rc": 1}}},
            "no docker socket answer": {"actions": {"docker version": {"rc": 1}}},
        }
        for name, sc in cases.items():
            with self.subTest(name):
                r = self.scan("alpine", "arm64", sc)
                self.assertEqual(r.rc, 2, r.out)
                self.assertScanOnly(r)
                self.assertEqual([c for c in r.calls if c["tool"] == "scan-mock-image.sh"], [], "a mismatched image is never scanned")
                self.assertEqual(H.check_scan_evidence(r.ev, r.cfg)[0], 2)

    def test_unapproved_candidate_or_corrupt_manifest_refuses_before_any_docker_call(self):
        r = self.go(scan="mutable-latest")
        self.assertEqual(r.rc, 2)
        self.assertEqual(r.docker(), [])
        for name, fn in {"extra candidate": lambda d: d["candidates"].update(extra=d["candidates"]["alpine"]),
                         "tag moved": lambda d: d["candidates"]["alpine"].update(tag="17.12-alpine3.99"),
                         "current differs from the runtime pin": lambda d: d["candidates"]["current"].update(index="sha256:" + "7" * 64),
                         "missing platform": lambda d: d["candidates"]["bookworm"]["platforms"].pop("linux/arm64"),
                         "shared digest": lambda d: d["candidates"]["alpine"].update(index=d["candidates"]["bookworm"]["index"])}.items():
            with self.subTest(name):
                doc = copy.deepcopy(CANDS)
                fn(doc)
                self.assertNotEqual(H.validate_candidates(doc, PINS), [])
                self.n += 1
                r = self.go(scan="current", mutate_repo=commit_edit("scripts/budget-image-candidates.json", lambda t, d=doc: json.dumps(d)))
                self.assertEqual(r.rc, 2, r.out)
                self.assertEqual(r.docker(), [])
        self.assertEqual(H.validate_candidates(CANDS, PINS), [])

    def test_the_absolute_deadline_bounds_a_slow_pull(self):
        r = self.scan("current", "arm64", {"actions": {"docker pull": {"sleep": 5}}}, tweak=lambda c: setattr(c, "scan_deadline", 1.0))
        self.assertEqual(r.rc, 2, r.out)
        self.assertScanOnly(r)
        self.assertEqual([c for c in r.calls if c["tool"] == "scan-mock-image.sh"], [])

    def test_no_create_run_start_exec_stop_rm_or_build_is_reachable(self):
        life = H.ScanOnly.__new__(H.ScanOnly)
        for argv in (["docker", "create", "x"], ["docker", "run", "x"], ["docker", "start", "c"], ["docker", "exec", "c", "true"], ["docker", "stop", "c"],
                     ["docker", "rm", "c"], ["docker", "container", "rm", "c"], ["docker", "rmi", "i"], ["docker", "system", "prune"], ["docker", "save", "i"],
                     ["docker", "ps"], ["docker", "port", "c"], ["go", "test", "./..."], ["sh", "-c", "true"], ["python3", "x.py"], []):
            with self.subTest(argv):
                with self.assertRaises(H.StepFailure):
                    life.refuse_unlisted(argv)
        for argv in (["docker", "pull", "--platform", "linux/amd64", "r"], ["docker", "image", "inspect", "i"], ["docker", "manifest", "inspect", "m"],
                     ["docker", "version"], ["docker", "context", "inspect"], ["git", "rev-parse", "HEAD"], ["trivy", "--version"], ["uname", "-srm"],
                     ["/x/scripts/scan-mock-image.sh", "sha256:" + "a" * 64]):
            life.refuse_unlisted(argv)

    def test_scan_only_evidence_can_never_satisfy_the_full_acceptance(self):
        r = self.scan("current", "arm64")
        self.assertEqual(r.rc, 0, r.out)
        self.assertNotEqual(H.check_evidence(r.ev, r.cfg), [])
        self.assertNotEqual(H.run_check_evidence(H.Config(repo=r.repo, pins_path=r.cfg.pins_path, out=io.StringIO()), r.ev), 0)
        full = self.ok_run()
        self.assertEqual(H.check_scan_evidence(full.ev, full.cfg)[0], 2, "full-run evidence is not scan-only evidence either")

    def test_cli_rules(self):
        for argv in (["--scan-only", "--evidence", "/x"], ["--scan-only", "--candidate", "current"], ["--candidate", "current", "--check"],
                     ["--scan-only", "--candidate", "latest", "--evidence", "/x"], ["--scan-only", "--run", "--candidate", "current", "--evidence", "/x"],
                     ["--check-scan-evidence"], ["--check", "--evidence", "/x"]):
            with self.subTest(argv):
                with self.assertRaises(SystemExit) as cm, contextlib_redirect_stderr():
                    H.main(argv, cfg=H.Config(out=io.StringIO()))
                self.assertEqual(cm.exception.code, 2)


class contextlib_redirect_stderr:
    def __enter__(self):
        self.old, sys.stderr = sys.stderr, io.StringIO()

    def __exit__(self, *a):
        sys.stderr = self.old


class ScanEvidenceControlTests(Base):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.probe = cls("test_the_generated_scan_evidence_passes")
        cls.probe.setUp()
        cls.good = cls.probe.scan("current", "arm64")
        if cls.good.rc != 0:
            raise AssertionError(cls.good.out)

    @classmethod
    def tearDownClass(cls):
        cls.probe.doCleanups()
        super().tearDownClass()

    def scan(self, *args, **kw):
        return do_scan(self, *args, **kw)

    copy = EvidenceControlTests.copy
    reindex = EvidenceControlTests.reindex
    edit_json = EvidenceControlTests.edit_json

    def check(self, d):
        return H.check_scan_evidence(d, H.Config(repo=self.good.repo, pins_path=self.good.cfg.pins_path, out=io.StringIO()))

    def bad(self, d, text=None):
        code, problems = self.check(d)
        self.assertEqual(code, 2, problems)
        if text:
            self.assertTrue(any(text in p for p in problems), problems)

    def test_the_generated_scan_evidence_passes(self):
        self.assertEqual(self.check(self.good.ev), (0, []))

    def test_every_tamper_is_incomplete_or_invalid_never_a_pass(self):
        ev = self.good.ev
        d = self.copy("trunc"); w = open(os.path.join(d, "scan", "trivy-report.json"), "ab"); w.write(b" "); w.close()
        self.bad(d, "bytes")
        d = self.copy("missing"); os.unlink(os.path.join(d, "scan", "scan.log")); self.reindex(d)
        self.bad(d, "scan/scan.log")
        d = self.copy("extra"); write(os.path.join(d, "extra.json"), "{}")
        self.bad(d, "not in INDEX")
        d = self.copy("badext"); write(os.path.join(d, "x.out"), "x")
        self.bad(d)
        d = self.copy("nodb"); self.edit_json(d, "scan/trivy-version.json", lambda o: o.pop("VulnerabilityDB")); self.reindex(d)
        self.bad(d, "vulnerability database")
        d = self.copy("nodl"); self.edit_json(d, "scan/trivy-version.json", lambda o: o["VulnerabilityDB"].pop("DownloadedAt")); self.reindex(d)
        self.bad(d, "vulnerability database")
        d = self.copy("ver"); self.edit_json(d, "scan/trivy-version.json", lambda o: o.update(Version="0.76.1")); self.reindex(d)
        self.bad(d, "pinned Trivy")
        d = self.copy("emptyrep"); write(os.path.join(d, "scan", "trivy-report.json"), "{}"); self.reindex(d)
        self.bad(d)
        d = self.copy("otherimage"); self.edit_json(d, "scan/trivy-report.json", lambda o: o["Metadata"].update(ImageID="sha256:" + "5" * 64)); self.reindex(d)
        self.bad(d, "different image")
        d = self.copy("verdict"); self.edit_json(d, "image-gate.json", lambda o: o.update(scanner_exit=1)); self.reindex(d)
        self.bad(d, "disagree")
        d = self.copy("flags"); self.edit_json(d, "RESULT.json", lambda o: o.update(database_created=True)); self.reindex(d)
        self.bad(d, "scope=scan-only")
        d = self.copy("elig"); self.edit_json(d, "RESULT.json", lambda o: o.update(acceptance_eligible=True)); self.reindex(d)
        self.bad(d, "scope=scan-only")
        d = self.copy("cand"); self.edit_json(d, "RESULT.json", lambda o: o.update(candidate="alpine")); self.reindex(d)
        self.bad(d, "candidate-observed.json")
        d = self.copy("child"); self.edit_json(d, "candidate-observed.json", lambda o: o.update(child_digest="sha256:" + "4" * 64)); self.reindex(d)
        self.bad(d, "child_digest")
        d = self.copy("plat"); self.edit_json(d, "tools.json", lambda o: o.update(docker_platform="linux/amd64")); self.reindex(d)
        self.bad(d, "platform")
        d = self.copy("candsha"); self.edit_json(d, "RESULT.json", lambda o: o.update(candidates_sha256="0" * 64)); self.reindex(d)
        self.bad(d, "different candidate manifest")
        d = self.copy("create"); self.edit_json(d, "commands.json", lambda o: o["commands"][7].update(argv=["docker", "create", "x"])); self.reindex(d)
        self.bad(d, "create or change a container")
        d = self.copy("tool"); self.edit_json(d, "commands.json", lambda o: o["commands"][7].update(argv=["go", "test"])); self.reindex(d)
        self.bad(d, "never runs")
        d = self.copy("exit"); self.edit_json(d, "commands.json", lambda o: o["commands"][7].update(exit_code=1)); self.reindex(d)
        self.bad(d, "exited")
        d = self.copy("step"); self.edit_json(d, "commands.json", lambda o: o["commands"].pop(8)); self.reindex(d)
        self.bad(d)
        d = self.copy("cred"); write(os.path.join(d, "scan", "scan.log"), "POSTGRES_PASSWORD=hunter2\n"); self.reindex(d)
        self.bad(d, "credential")

    def test_a_gate_failure_is_exit_one_only_with_complete_evidence(self):
        r = self.scan("current", "arm64", {"scan_rc": 1})
        d = os.path.join(self.tmp, "gate-copy")
        shutil.copytree(r.ev, d)
        cfg = H.Config(repo=r.repo, pins_path=r.cfg.pins_path, out=io.StringIO())
        self.assertEqual(H.check_scan_evidence(d, cfg), (1, []))
        os.unlink(os.path.join(d, "scan", "trivy-report.json"))
        self.reindex(d)
        self.assertEqual(H.check_scan_evidence(d, cfg)[0], 2, "losing the report turns a gate failure into incomplete evidence")


# Built at run time so no literal key-header marker is committed (the detect-private-key hook stays unchanged).
SYNTHETIC_KEY_HEADER = b"-----BEGIN " + b"RSA PRIV" + b"ATE KEY-----"


def _load_script(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(REPO, "scripts", filename))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


EXPORT = _load_script("budget_export", "export-budget-evidence.py")
REQUESTV = _load_script("budget_request", "validate-image-evaluation-request.py")


GITLEAKS = shutil.which("gitleaks")


def sentinel_token():
    """A credential that the pinned Gitleaks detects but none of the exporter's four built-in patterns do. Built at run
    time so no detectable literal is committed."""
    return "ghp_" + "wJ8nQ2xK5rT7vB1mZ4cL9dF3hG6yP0sA8eUa"


class ExportTests(Base):
    """Private-staging secret check, byte-exact curated export, strict wrapper layout; a gap is never hidden and
    unchecked bytes are never printed or uploaded."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if not GITLEAKS:
            raise AssertionError("the pinned gitleaks must be on PATH for these controls (CI installs it before the offline controls)")
        cls.probe = cls("test_cli_requires_an_absolute_gitleaks_and_new_destination")
        cls.probe.setUp()
        cls.good = do_scan(cls.probe, "current", "arm64")
        cls.failing = do_scan(cls.probe, "current", "amd64", {"scan_rc": 1})
        if cls.good.rc != 0 or cls.failing.rc != 1:
            raise AssertionError((cls.good.out, cls.failing.out))

    @classmethod
    def tearDownClass(cls):
        cls.probe.doCleanups()
        super().tearDownClass()

    def make(self, files):
        ev = os.path.join(self.tmp, "ev-src-%d" % self.n)
        self.n += 1
        for rel, data in files.items():
            os.makedirs(os.path.dirname(os.path.join(ev, rel)), exist_ok=True)
            write_bytes(os.path.join(ev, rel), data)
        return ev

    def export(self, ev, kind="scan-only", gitleaks=None):
        dest = os.path.join(self.tmp, "export-%d" % self.n)
        self.n += 1
        return EXPORT.export(kind, ev, dest, "t", gitleaks or GITLEAKS), dest

    def check(self, d):
        return H.check_scan_evidence(d, H.Config(repo=self.good.repo, pins_path=self.good.cfg.pins_path, out=io.StringIO()))

    def staging_leftovers(self):
        return [n for n in os.listdir(self.tmp) if n.startswith(".export-staging-")]

    def tree(self, root):
        out = {}
        for base, _, names in os.walk(root):
            for n in names:
                out[os.path.relpath(os.path.join(base, n), root)] = slurp(os.path.join(base, n), "rb")
        return out

    def test_a_complete_passing_scan_exports_byte_for_byte_and_rechecks_as_a_pass(self):
        m, dest = self.export(self.good.ev)
        self.assertTrue(m["complete"], m)
        self.assertEqual((m["schema"], m["secret_check"]["status"], m["secret_check"]["tool"]), (2, "passed", "gitleaks"))
        raw = self.tree(self.good.ev)
        got = self.tree(dest)
        self.assertEqual(set(got) - {"export-manifest.json"}, set(raw))
        for rel, data in raw.items():
            self.assertEqual(got[rel], data, rel)
        self.assertEqual(self.check(dest), (0, []))
        self.assertEqual(self.staging_leftovers(), [])

    def test_a_failing_gate_export_is_complete_and_rechecks_as_exit_1_never_a_pass(self):
        m, dest = self.export(self.failing.ev)
        self.assertTrue(m["complete"])
        self.assertEqual(jload(os.path.join(dest, "RESULT.json"))["status"], "GATE-FAIL")
        self.assertEqual(self.check(dest), (1, []))
        for rel, data in self.tree(self.failing.ev).items():
            self.assertEqual(slurp(os.path.join(dest, rel), "rb"), data, rel)

    def test_the_downloaded_wrapper_layout_is_strict(self):
        m, dest = self.export(self.failing.ev)

        def variant(name, fn):
            d = os.path.join(self.tmp, "var-%s-%d" % (name, self.n))
            self.n += 1
            shutil.copytree(dest, d)
            fn(d)
            return d

        def edit_manifest(fn):
            def go(d):
                path = os.path.join(d, "export-manifest.json")
                o = jload(path)
                fn(o)
                write(path, json.dumps(o))
            return go

        cases = {
            "an arbitrary extra file (the old recheck receipt)": (lambda d: write(os.path.join(d, "offline-recheck.txt"), "x"), "not in the export-manifest.json inventory"),
            "an altered payload byte": (lambda d: write_bytes(os.path.join(d, "scan", "scan.log"), slurp(os.path.join(d, "scan", "scan.log"), "rb") + b" "), "inventory entry"),
            "a missing payload file": (lambda d: os.unlink(os.path.join(d, "scan", "scan.log")), "missing from the directory"),
            "a wrong inventory hash": (edit_manifest(lambda o: o["files"][0].update(sha256="0" * 64)), "inventory entry"),
            "a wrong inventory length": (edit_manifest(lambda o: o["files"][0].update(bytes=1)), "inventory entry"),
            "a duplicated entry": (edit_manifest(lambda o: o["files"].append(dict(o["files"][0]))), "more than once"),
            "an unlisted file in the manifest": (edit_manifest(lambda o: o["files"].pop()), "not in the export-manifest.json inventory"),
            "incomplete flag": (edit_manifest(lambda o: o.update(complete=False)), "complete export"),
            "withheld entry": (edit_manifest(lambda o: o.update(withheld=[{"path": "x", "reason": "y"}])), "complete export"),
            "excluded entry": (edit_manifest(lambda o: o.update(excluded=[{"path": "x", "reason": "y"}])), "complete export"),
            "missing expected": (edit_manifest(lambda o: o.update(missing_expected=["RESULT.json"])), "complete export"),
            "another kind": (edit_manifest(lambda o: o.update(kind="budget-store")), "kind scan-only"),
            "unknown schema": (edit_manifest(lambda o: o.update(schema=3)), "schema 1 or 2"),
            "failed secret check": (edit_manifest(lambda o: o["secret_check"].update(status="failed")), "passed secret check"),
            "no secret check record": (edit_manifest(lambda o: o.pop("secret_check")), "passed secret check"),
            "not a JSON object": (lambda d: write(os.path.join(d, "export-manifest.json"), "[]"), "not a JSON object"),
        }
        for name, (fn, text) in cases.items():
            with self.subTest(name):
                code, problems = self.check(variant("v", fn))
                self.assertEqual(code, 2, (name, problems))
                self.assertTrue(any(text in x for x in problems), (name, problems))
        # the historical schema-1 wrapper (no secret-check record) stays verifiable when everything else is exact
        hist = variant("hist", edit_manifest(lambda o: (o.pop("secret_check"), o.update(schema=1))))
        self.assertEqual(self.check(hist), (1, []))
        # without the wrapper the same strictness applies: no foreign file next to a raw directory
        for extra in ("export-manifest.json", "offline-recheck.txt"):
            raw = self.copy_raw()
            write(os.path.join(raw, extra), "{}")
            code, problems = self.check(raw)
            self.assertEqual(code, 2, extra)
            want = "not in INDEX.json" if extra != "export-manifest.json" else "complete export"
            self.assertTrue(any(want in x for x in problems), (extra, problems))

    def copy_raw(self):
        d = os.path.join(self.tmp, "raw-%d" % self.n)
        self.n += 1
        shutil.copytree(self.failing.ev, d)
        return d

    def test_the_six_committed_historical_exports_verify_as_failing_gate_never_pass(self):
        base = os.path.join(REPO, "agents", "runs", "P2-T3", "image-evaluation")
        dirs = sorted(os.listdir(base))
        self.assertEqual(dirs, ["alpine-amd64", "alpine-arm64", "bookworm-amd64", "bookworm-arm64", "current-amd64", "current-arm64"])
        for name in dirs:
            with self.subTest(name):
                code, problems = H.check_scan_evidence(os.path.join(base, name), H.Config(out=io.StringIO()))
                self.assertEqual((code, problems), (1, []))
                # receipts live OUTSIDE the raw export root, so the root holds exactly the original artifact files
                self.assertNotIn("offline-recheck.txt", os.listdir(os.path.join(base, name)))

    def test_missing_partial_or_absent_evidence_is_recorded_incomplete(self):
        m, dest = self.export(os.path.join(self.tmp, "no-such-dir"))
        self.assertFalse(m["complete"])
        self.assertFalse(m["evidence_directory_present"])
        self.assertEqual(m["files"], [])
        self.assertIn("scan/trivy-report.json", m["missing_expected"])
        self.assertTrue(os.path.isfile(os.path.join(dest, "export-manifest.json")), "an upload always has at least the manifest")
        ev = self.make({"RESULT.json": b"{}", "commands/01-x.log": b"partial output\n"})
        m, dest = self.export(ev)
        self.assertFalse(m["complete"])
        self.assertIn("scan/scan.log", m["missing_expected"])
        self.assertEqual(slurp(os.path.join(dest, "commands", "01-x.log"), "rb"), b"partial output\n")
        self.assertEqual(self.check(dest)[0], 2)

    def test_credential_shaped_links_and_unlisted_files_are_never_published(self):
        ev = self.make({"RESULT.json": b"{}", "scan/scan.log": b"fine\n", "fixture.env": b"POSTGRES_PASSWORD=x\n", "admin.pw": b"x\n",
                        "config.json": b"{}", "image.tar": b"tar", "budget.test": b"bin", "leak.log": b"dsn postgres://postgres:hunter2@127.0.0.1/x\n",
                        "pw.txt": b"password=hunter2\n", "key.json": SYNTHETIC_KEY_HEADER + b"\n"})
        os.symlink("/etc/hosts", os.path.join(ev, "link.log"))
        m, dest = self.export(ev)
        exported = {e["path"] for e in m["files"]}
        self.assertEqual(exported, {"RESULT.json", "scan/scan.log"})
        self.assertEqual({w["path"] for w in m["withheld"]}, {"leak.log", "pw.txt", "key.json"})
        self.assertFalse(m["complete"])
        excluded = {e["path"] for e in m["excluded"]}
        for name in ("fixture.env", "admin.pw", "config.json", "image.tar", "budget.test", "link.log"):
            self.assertIn(name, excluded)
            self.assertFalse(os.path.exists(os.path.join(dest, name)), name)
        for leaked in ("leak.log", "pw.txt", "key.json"):
            self.assertFalse(os.path.exists(os.path.join(dest, leaked)))
        self.assertEqual(EXPORT.main(["--kind", "scan-only", "--evidence", ev, "--export", os.path.join(self.tmp, "cli-export"), "--gitleaks", GITLEAKS]), 1,
                         "withheld content makes the export step fail")

    def test_a_gitleaks_only_credential_is_neither_printed_nor_uploaded(self):
        tok = sentinel_token()
        # the control is only meaningful if the built-in patterns miss it and the pinned Gitleaks catches it
        self.assertFalse(any(p.search(tok.encode()) for p in EXPORT.CREDENTIAL_PATTERNS))
        probe = self.make({"probe.log": ("x " + tok + "\n").encode()})
        r = subprocess.run([GITLEAKS, "dir", "--redact", "--no-banner", "--exit-code", "1", probe], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(r.returncode, 1, "the sentinel must be detected by Gitleaks")
        files = dict(self.tree(self.good.ev))
        files["commands/99-note.log"] = ("a line that carries " + tok + " by mistake\n").encode()
        ev = self.make(files)
        m, dest = self.export(ev)
        published = self.tree(dest)
        self.assertEqual(set(published), {"export-manifest.json"}, "no evidence byte may be published when the secret check fails")
        for rel, data in published.items():
            self.assertNotIn(tok.encode(), data, rel)
        self.assertFalse(m["complete"])
        self.assertEqual(m["secret_check"]["status"], "failed")
        self.assertEqual(m["secret_check"]["exit_code"], 1)
        self.assertEqual(m["flagged_paths"], ["commands/99-note.log"])
        self.assertEqual(m["files"], [])
        self.assertTrue(m["withheld"] and "no evidence bytes are published" in m["withheld"][0]["reason"])
        self.assertEqual(self.staging_leftovers(), [], "the private staging copy is removed")
        self.assertEqual(self.check(dest)[0], 2, "withheld metadata is never a pass")
        out = os.path.join(self.tmp, "cli-sentinel")
        self.assertEqual(EXPORT.main(["--kind", "scan-only", "--evidence", ev, "--export", out, "--gitleaks", GITLEAKS]), 1)
        for data in self.tree(out).values():
            self.assertNotIn(tok.encode(), data)

    def test_an_unavailable_or_erroring_secret_check_fails_closed(self):
        for name, path in (("missing binary", os.path.join(self.tmp, "no-gitleaks")), ("erroring binary", self.stub_gitleaks(2))):
            with self.subTest(name):
                m, dest = self.export(self.good.ev, gitleaks=path)
                self.assertEqual(set(self.tree(dest)), {"export-manifest.json"})
                self.assertFalse(m["complete"])
                self.assertIn(m["secret_check"]["status"], ("unavailable", "failed"))
                self.assertEqual(m["files"], [])
        m, dest = self.export(self.good.ev, gitleaks=self.stub_gitleaks(0))   # a clean stub shows the gate is the exit status
        self.assertTrue(m["complete"])

    def stub_gitleaks(self, rc):
        path = os.path.join(self.tmp, "stub-gitleaks-%d-%d" % (rc, self.n))
        self.n += 1
        write(path, "#!/bin/sh\n[ \"$1\" = version ] && echo 8.30.1 && exit 0\nexit %d\n" % rc)
        os.chmod(path, 0o755)
        return path

    def test_a_harness_recorded_credential_hygiene_failure_withholds_everything(self):
        files = dict(self.tree(self.failing.ev))
        res = json.loads(files["RESULT.json"])
        res["failures"] = list(res.get("failures") or []) + ["credential hygiene failure: the fixture password appears in x.log; do not commit this evidence directory"]
        files["RESULT.json"] = json.dumps(res).encode()
        m, dest = self.export(self.make(files))
        self.assertEqual(set(self.tree(dest)), {"export-manifest.json"})
        self.assertFalse(m["complete"])
        self.assertIn("credential-hygiene", m["withheld"][0]["reason"])
        unparseable = dict(files, **{"RESULT.json": b"{not json"})
        m, dest = self.export(self.make(unparseable))
        self.assertEqual(set(self.tree(dest)), {"export-manifest.json"})

    def test_a_hygiene_failure_in_a_filtered_result_still_withholds_all_other_evidence(self):
        """r5-1: RESULT.json records the hygiene failure AND matches the preliminary credential filter, so it is itself
        withheld; a second log carries the fixture password, which generic Gitleaks does not detect."""
        # the harness's own shape (16 random bytes as hex), derived at run time so no credential-like literal is committed
        fixture_password = hashlib.sha256(b"p2t3-r5-synthetic-fixture").hexdigest()[:32]
        probe = self.make({"p.log": ("db password is " + fixture_password + "\n").encode()})
        r = subprocess.run([GITLEAKS, "dir", "--redact", "--no-banner", "--exit-code", "1", probe], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(r.returncode, 0, "precondition: generic Gitleaks must NOT detect the fixture password")
        files = dict(self.tree(self.failing.ev))
        res = json.loads(files["RESULT.json"])
        diag = "credential hygiene failure: the fixture password appears in commands/05-note.log (POSTGRES_PASSWORD=%s); do not commit this evidence directory" % fixture_password
        res["failures"] = list(res.get("failures") or []) + [diag]
        files["RESULT.json"] = json.dumps(res).encode()
        files["commands/05-note.log"] = ("connection used password=" + fixture_password + "\n").encode()
        files["scan/extra.log"] = ("harmless context " + fixture_password + "\n").encode()
        self.assertTrue(any(p.search(files["RESULT.json"]) for p in EXPORT.CREDENTIAL_PATTERNS), "the result must match the preliminary filter")
        ev = self.make(files)
        m, dest = self.export(ev)
        published = self.tree(dest)
        self.assertEqual(set(published), {"export-manifest.json"}, "no evidence byte may reach the promoted directory")
        self.assertFalse(m["complete"])
        self.assertEqual(m["files"], [])
        self.assertIn("credential-hygiene", m["withheld"][0]["reason"])
        for rel, data in published.items():
            self.assertNotIn(fixture_password.encode(), data, rel)
        # what the print step (cat of every file in the directory) and the upload step (that directory) can see
        printed = b"".join(self.tree(dest).values())
        self.assertNotIn(fixture_password.encode(), printed)
        self.assertNotIn(b"POSTGRES_PASSWORD", printed)
        self.assertEqual(self.check(dest)[0], 2)
        self.assertEqual(self.staging_leftovers(), [])
        out = os.path.join(self.tmp, "cli-hygiene")
        self.assertEqual(EXPORT.main(["--kind", "scan-only", "--evidence", ev, "--export", out, "--gitleaks", GITLEAKS]), 1)
        self.assertEqual(set(self.tree(out)), {"export-manifest.json"})
        # the verdict comes from the original private result, so it also holds when the result is not a regular file
        link_ev = self.make({k: v for k, v in files.items() if k != "RESULT.json"})
        os.symlink(os.path.join(ev, "RESULT.json"), os.path.join(link_ev, "RESULT.json"))
        m2, dest2 = self.export(link_ev)
        self.assertEqual(set(self.tree(dest2)), {"export-manifest.json"})

    def hygiene_fixture(self):
        """A private result that records the hygiene failure AND matches the credential filter, plus another log carrying
        a fixture password that generic Gitleaks does not detect."""
        pw = hashlib.sha256(b"p2t3-r6-synthetic-fixture").hexdigest()[:32]
        files = dict(self.tree(self.failing.ev))
        res = json.loads(files["RESULT.json"])
        res["failures"] = list(res.get("failures") or []) + ["credential hygiene failure: the fixture password appears in commands/05-note.log (POSTGRES_PASSWORD=%s)" % pw]
        files["RESULT.json"] = json.dumps(res).encode()
        files["commands/05-note.log"] = ("connection used " + pw + "\n").encode()
        self.assertTrue(any(p.search(files["RESULT.json"]) for p in EXPORT.CREDENTIAL_PATTERNS))
        return self.make(files), pw

    def inject_at_hygiene(self, ev, exc):
        """Let the first metadata read of the original result (collection) succeed; fail every later one (the hygiene read)."""
        target = os.path.join(ev, "RESULT.json")
        real, seen = os.lstat, []

        def lstat(path, *a, **k):
            if os.fspath(path) == target:
                seen.append(path)
                if len(seen) > 1:
                    raise exc
            return real(path, *a, **k)
        return mock.patch.object(EXPORT.os, "lstat", lstat), seen

    def test_a_metadata_error_at_the_hygiene_inspection_withholds_everything(self):
        """r6-1: collection succeeds, the result is filtered, then reading its metadata for the hygiene verdict fails."""
        for name, exc in (("permission", PermissionError(13, "Permission denied")), ("I/O", OSError(5, "Input/output error")),
                          ("generic", OSError(9, "Bad file descriptor"))):
            with self.subTest(name):
                ev, pw = self.hygiene_fixture()
                patch, seen = self.inject_at_hygiene(ev, exc)
                dest = os.path.join(self.tmp, "export-%d" % self.n)
                self.n += 1
                with patch:
                    m = EXPORT.export("scan-only", ev, dest, "t", GITLEAKS)
                self.assertGreaterEqual(len(seen), 2, "the error must be injected at the later hygiene inspection, after collection")
                self.assertEqual(set(self.tree(dest)), {"export-manifest.json"}, "no evidence byte may be promoted")
                self.assertFalse(m["complete"])
                self.assertEqual(m["files"], [])
                self.assertIn("credential-hygiene", m["withheld"][0]["reason"])
                printed = b"".join(self.tree(dest).values())
                self.assertNotIn(pw.encode(), printed)
                self.assertNotIn(b"POSTGRES_PASSWORD", printed)
                self.assertEqual(self.check(dest)[0], 2)
                self.assertEqual(self.staging_leftovers(), [])
                ev2, _ = self.hygiene_fixture()
                patch2, _ = self.inject_at_hygiene(ev2, exc)
                out = os.path.join(self.tmp, "cli-meta-%d" % self.n)
                self.n += 1
                with patch2:
                    rc = EXPORT.main(["--kind", "scan-only", "--evidence", ev2, "--export", out, "--gitleaks", GITLEAKS])
                self.assertEqual(rc, 1, "the CLI must fail")
                self.assertEqual(set(self.tree(out)), {"export-manifest.json"})

    def test_a_confirmed_absent_result_is_an_incomplete_export_not_a_hygiene_failure(self):
        """The intended behaviour: with no RESULT.json at all, hygiene cannot have been recorded as failed, so the other
        evidence that passes the secret check is published and the manifest says it is incomplete."""
        files = {k: v for k, v in self.tree(self.good.ev).items() if k != "RESULT.json"}
        m, dest = self.export(self.make(files))
        self.assertFalse(m["complete"])
        self.assertIn("RESULT.json", m["missing_expected"])
        self.assertTrue(set(self.tree(dest)) - {"export-manifest.json"}, "other checked evidence is published")
        self.assertEqual(m["secret_check"]["status"], "passed")
        self.assertEqual(self.check(dest)[0], 2, "an export without its result is never a pass")
        self.assertFalse(EXPORT.hygiene_failed(os.path.join(self.tmp, "does-not-exist")))

    def test_cli_requires_an_absolute_gitleaks_and_new_destination(self):
        ev = self.make({"RESULT.json": b"{}"})
        out = os.path.join(self.tmp, "cli-x")
        for argv in (["--kind", "scan-only", "--evidence", "rel", "--export", out, "--gitleaks", GITLEAKS],
                     ["--kind", "scan-only", "--evidence", ev, "--export", out, "--gitleaks", "gitleaks"],
                     ["--kind", "scan-only", "--evidence", self.tmp, "--export", self.tmp, "--gitleaks", GITLEAKS]):
            self.assertEqual(EXPORT.main(argv), 2)
        with self.assertRaises(SystemExit):
            EXPORT.main(["--kind", "scan-only", "--evidence", ev, "--export", out])


class RequestValidationTests(Base):
    def new_repo(self):
        repo = os.path.join(self.tmp, "rq%d" % self.n)
        self.n += 1
        os.makedirs(repo)
        sh("git", "init", "-q", cwd=repo)
        sh("git", "config", "user.email", "t@example.invalid", cwd=repo)
        sh("git", "config", "user.name", "t", cwd=repo)
        return repo

    def commit(self, repo, name, text, msg):
        write(os.path.join(repo, name), text)
        sh("git", "add", name, cwd=repo)
        sh("git", "commit", "-q", "-m", msg, cwd=repo)
        return sh("git", "rev-parse", "HEAD", cwd=repo)

    def request_body(self, plan, src, mutate=None):
        req = {"schema": 1, "task": "P2-T3", "revision": 3, "plan_commit": plan, "source_sha": src, "scope": "scan-only", "retries_permitted": False,
               "pairs": [{"candidate": c, "platform": p} for c in ("current", "bookworm", "alpine") for p in ("linux/amd64", "linux/arm64")]}
        if mutate:
            mutate(req)
        return json.dumps(req)

    def repo_with_request(self, mutate=None, extra_file=None, machine="x86_64", plan_override=None):
        """plan -> source -> request, the approved single-use shape."""
        repo = self.new_repo()
        plan = self.commit(repo, "a", "1\n", "plan")
        src = self.commit(repo, "a", "2\n", "source")
        write(os.path.join(repo, REQUESTV.REQUEST), self.request_body(plan_override or plan, src, mutate))
        sh("git", "add", REQUESTV.REQUEST, cwd=repo)
        if extra_file:
            write(os.path.join(repo, extra_file), "x")
            sh("git", "add", extra_file, cwd=repo)
        sh("git", "commit", "-q", "-m", "request", cwd=repo)
        self.plan = plan
        return repo, sh("git", "rev-parse", "HEAD", cwd=repo), machine

    def env(self, head, attempt="1", ref=REQUESTV.BRANCH, number="1", event="push"):
        return {"GITHUB_SHA": head, "GITHUB_RUN_ATTEMPT": attempt, "GITHUB_REF": ref, "GITHUB_RUN_NUMBER": number, "GITHUB_EVENT_NAME": event}

    def check(self, cand="current", plat="linux/amd64", **kw):
        env_kw = {k: kw.pop(k) for k in ("attempt", "ref", "number", "event") if k in kw}
        repo, head, machine = self.repo_with_request(**kw)
        return REQUESTV.problems(self.env(head, **env_kw), cand, plat, repo=repo, machine=machine, approved_plan=self.plan)

    def test_the_approved_request_is_accepted_for_each_pair_on_its_native_runner(self):
        for cand in ("current", "bookworm", "alpine"):
            self.assertEqual(self.check(cand, "linux/amd64"), [])
            self.assertEqual(self.check(cand, "linux/arm64", machine="aarch64"), [])

    def test_a_rerun_another_ref_or_a_non_native_runner_is_refused_before_any_pull(self):
        self.assertTrue(any("never rerun" in x for x in self.check(attempt="2")))
        self.assertTrue(any("is not refs/heads" in x for x in self.check(ref="refs/heads/other")))
        self.assertTrue(any("not the native" in x for x in self.check(plat="linux/arm64")))
        self.assertTrue(any("not the native" in x for x in self.check(plat="linux/amd64", machine="aarch64")))
        self.assertTrue(any("not one of the six" in x for x in self.check("latest")))

    def test_only_the_first_run_of_a_push_event_may_use_the_request(self):
        self.assertTrue(any("run number" in x for x in self.check(number="2")))
        self.assertTrue(any("run number" in x for x in self.check(number="")))
        self.assertTrue(any("event" in x for x in self.check(event="workflow_dispatch")))
        self.assertTrue(any("event" in x for x in self.check(event="pull_request")))

    def test_an_altered_request_or_extra_change_is_refused(self):
        bad = {
            "five pairs": lambda r: r["pairs"].pop(),
            "seventh pair": lambda r: r["pairs"].append({"candidate": "current", "platform": "linux/amd64"}),
            "emulated platform": lambda r: r["pairs"][0].update(platform="linux/386"),
            "retries": lambda r: r.update(retries_permitted=True),
            "other revision": lambda r: r.update(revision=2),
            "extra key": lambda r: r.update(extra=1),
            "bad source sha": lambda r: r.update(source_sha="abc"),
            "unrelated source": lambda r: r.update(source_sha="1" * 40),
            "unrelated plan": lambda r: r.update(plan_commit="2" * 40),
        }
        for name, fn in bad.items():
            with self.subTest(name):
                self.assertNotEqual(self.check(mutate=fn), [], name)
        self.assertTrue(any("only" in x and "may change" in x for x in self.check(extra_file="sneaky.sh")))

    def test_the_request_must_name_the_exact_approved_authorization(self):
        repo, head, machine = self.repo_with_request()
        found = REQUESTV.problems(self.env(head), "current", "linux/amd64", repo=repo, machine=machine, approved_plan="3" * 40)
        self.assertTrue(any("exact approved authorization" in x for x in found), found)
        # the shipped constant is the owner-approved Revision 3 plan commit
        self.assertEqual(REQUESTV.APPROVED_PLAN_COMMIT, "2c31369881a865a7de0601010c628514eb24c265")

    def test_a_second_fresh_request_is_refused_even_as_run_one_attempt_one(self):
        repo, head1, machine = self.repo_with_request()
        self.assertEqual(REQUESTV.problems(self.env(head1), "current", "linux/amd64", repo=repo, machine=machine, approved_plan=self.plan), [])
        # a new commit re-points the request at the consumed request commit and keeps every other field valid
        write(os.path.join(repo, REQUESTV.REQUEST), self.request_body(self.plan, head1))
        sh("git", "add", REQUESTV.REQUEST, cwd=repo); sh("git", "commit", "-q", "-m", "second request", cwd=repo)
        head2 = sh("git", "rev-parse", "HEAD", cwd=repo)
        found = REQUESTV.problems(self.env(head2), "current", "linux/amd64", repo=repo, machine=machine, approved_plan=self.plan)
        self.assertTrue(any("changed by 1 other commit" in x for x in found), found)

    def test_deleting_and_recreating_the_request_is_refused(self):
        repo, head1, machine = self.repo_with_request()
        sh("git", "rm", "-q", REQUESTV.REQUEST, cwd=repo); sh("git", "commit", "-q", "-m", "delete", cwd=repo)
        gone = sh("git", "rev-parse", "HEAD", cwd=repo)
        write(os.path.join(repo, REQUESTV.REQUEST), self.request_body(self.plan, gone))
        sh("git", "add", REQUESTV.REQUEST, cwd=repo); sh("git", "commit", "-q", "-m", "recreate", cwd=repo)
        head3 = sh("git", "rev-parse", "HEAD", cwd=repo)
        found = REQUESTV.problems(self.env(head3), "current", "linux/amd64", repo=repo, machine=machine, approved_plan=self.plan)
        self.assertTrue(any("changed by 2 other commit" in x for x in found), found)

    def test_replaying_or_reordering_the_request_onto_another_base_is_refused(self):
        repo, head, machine = self.repo_with_request()
        src = sh("git", "rev-parse", "HEAD~1", cwd=repo)
        # an unrelated commit lands between the named source and the request commit
        sh("git", "reset", "-q", "--hard", src, cwd=repo)
        other = self.commit(repo, "other", "x\n", "unrelated commit")
        write(os.path.join(repo, REQUESTV.REQUEST), self.request_body(self.plan, src))
        sh("git", "add", REQUESTV.REQUEST, cwd=repo); sh("git", "commit", "-q", "-m", "replayed request", cwd=repo)
        replay = sh("git", "rev-parse", "HEAD", cwd=repo)
        found = REQUESTV.problems(self.env(replay), "current", "linux/amd64", repo=repo, machine=machine, approved_plan=self.plan)
        self.assertTrue(any("single parent must be the request source" in x for x in found), found)
        # a merge commit that carries the request is not the intended immediate relationship either
        sh("git", "checkout", "-q", "-b", "side", src, cwd=repo)
        self.commit(repo, "side", "s\n", "side work")
        sh("git", "checkout", "-q", "-", cwd=repo)
        sh("git", "merge", "-q", "--no-ff", "-m", "merge", "side", cwd=repo)
        merged = sh("git", "rev-parse", "HEAD", cwd=repo)
        found = REQUESTV.problems(self.env(merged), "current", "linux/amd64", repo=repo, machine=machine, approved_plan=self.plan)
        self.assertNotEqual(found, [])
        self.assertNotEqual(other, src)

    def test_the_checkout_must_be_the_triggering_commit(self):
        repo, head, machine = self.repo_with_request()
        self.assertTrue(any("triggering commit" in x for x in REQUESTV.problems(self.env("0" * 40), "current", "linux/amd64", repo=repo, machine=machine, approved_plan=self.plan)))

    def test_missing_request_record_is_refused(self):
        repo, head, machine = self.repo_with_request()
        os.unlink(os.path.join(repo, REQUESTV.REQUEST))
        self.assertTrue(any("cannot be read" in x for x in REQUESTV.problems(self.env(head), "current", "linux/amd64", repo=repo, machine=machine, approved_plan=self.plan)))

    def test_the_real_repository_has_consumed_its_single_request(self):
        """The approved request was introduced once, by the commit that triggered hosted run 51117305842, directly on its source."""
        touched = sh("git", "log", "--full-history", "--format=%H", "--", REQUESTV.REQUEST, cwd=REPO).split()
        self.assertEqual(touched[-1], "ecafac05c5234772cd6b305b1b40536f56a9edf4", touched)
        record = json.loads(slurp(os.path.join(REPO, REQUESTV.REQUEST)))
        self.assertEqual(sh("git", "rev-parse", touched[-1] + "~1", cwd=REPO), record["source_sha"])
        self.assertEqual(record["plan_commit"], REQUESTV.APPROVED_PLAN_COMMIT)
        # so a fresh attempt-1 run of any later HEAD is refused on the real history, whatever its run number says
        head = sh("git", "rev-parse", "HEAD", cwd=REPO)
        if head != touched[-1]:
            found = REQUESTV.problems(self.env(head), "current", "linux/arm64", repo=REPO, machine="arm64")
            self.assertTrue(any("changed by" in x or "single parent" in x for x in found), found)


class WorkflowControlTests(unittest.TestCase):
    """Static controls on the CI text: the evaluation is bounded, native, one-time, scan-only; evidence is always kept."""
    EVAL = slurp(os.path.join(REPO, ".github", "workflows", "budget-image-evaluation.yml"))
    EVAL_CODE = "\n".join(l for l in EVAL.splitlines() if not l.lstrip().startswith("#"))   # executable lines, not prose
    CI = slurp(os.path.join(REPO, ".github", "workflows", "ci.yml"))

    @staticmethod
    def budget_job(ci):
        i = ci.index("  budget-store:\n")
        return ci[i:]

    def test_the_evaluation_trigger_and_permissions_are_minimal(self):
        w = self.EVAL
        self.assertIn("on:\n  push:\n    branches: [phase-2/budget-accounting]\n    paths:\n      - agents/runs/P2-T3/image-evaluation-request.json\n", w)
        for forbidden in ("pull_request", "workflow_dispatch", "schedule:", "workflow_run", "repository_dispatch"):
            self.assertNotIn(forbidden, w)
        self.assertIn("permissions:\n  contents: read\n", w)
        self.assertNotIn("secrets.", w)
        self.assertNotIn("continue-on-error", w)

    def test_exactly_six_native_pairs_two_at_a_time_without_fail_fast(self):
        w = self.EVAL
        self.assertIn("fail-fast: false", w)
        self.assertIn("max-parallel: 2", w)
        self.assertIn("timeout-minutes: 15", w)
        rows = re.findall(r"- \{candidate: (\w+), platform: (linux/\w+), runner: ([\w.-]+), trivy_asset: ([\w-]+), trivy_sha256: ([0-9a-f]{64}), gitleaks_asset: (\w+)\}", w)
        self.assertEqual({(c, p) for c, p, *_ in rows}, {(c, p) for c in ("current", "bookworm", "alpine") for p in ("linux/amd64", "linux/arm64")})
        self.assertEqual(len(rows), 6)
        for c, p, runner, asset, sha, gl in rows:
            want = ("ubuntu-24.04", "Linux-64bit", "bc0fc726e017b8927a62b2d3531d7a84ee01769daf5c99ed866dced54089fdbf") if p == "linux/amd64" else (
                "ubuntu-24.04-arm", "Linux-ARM64", "ab9d51f86e6a5fb936f605faff6b593ac51bc378fff4d3e8b9d58358b9c367c3")
            self.assertEqual((runner, asset, sha), want, (c, p))
        for tag in ("linux/386", "ubuntu-latest", "qemu", "binfmt", "emulat"):
            self.assertNotIn(tag, self.EVAL_CODE)

    def test_actions_are_pinned_and_the_request_check_precedes_every_pull_and_scan(self):
        for uses in re.findall(r"uses: (\S+)", self.EVAL + self.budget_job(self.CI)):
            self.assertRegex(uses, r"^actions/[a-z-]+@[0-9a-f]{40}$", uses)
        self.assertIn("actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2", self.EVAL)
        order = [self.EVAL.index(x) for x in ("Validate the one-time request", "Install Trivy and gitleaks", "Scan one candidate on its native platform")]
        self.assertEqual(order, sorted(order))
        self.assertIn("persist-credentials: false", self.EVAL)

    def test_the_evaluation_can_only_scan_and_never_creates_a_database(self):
        w = self.EVAL_CODE
        self.assertIn("--scan-only --candidate", w)
        for forbidden in ("--run", "docker run", "docker create", "docker exec", "docker start", "docker compose", "postgres:", "psql", "go test", "sudo"):
            self.assertNotIn(forbidden, w)

    def test_the_secret_check_precedes_every_print_and_upload_and_only_promoted_bytes_are_published(self):
        for text, export_dir in ((self.EVAL, "scan-export"), (self.budget_job(self.CI), "budget-store-export")):
            for name in ("Export evidence", "Show the complete retained output", "Upload evidence"):
                self.assertRegex(text, r"- name: %s\n        if: \$\{\{ always\(\)( && [^}]+)? \}\}" % re.escape(name), name)
            order = [text.index("- name: " + n) for n in ("Export evidence", "Show the complete retained output", "Upload evidence")]
            self.assertEqual(order, sorted(order), "export (with its private-staging secret check) must precede print and upload")
            export_step = text[order[0]:order[1]]
            self.assertIn('--gitleaks "${RUNNER_TEMP}/gitleaks"', export_step)
            self.assertIn("export-budget-evidence.py", export_step)
            show_step = text[order[1]:order[2]]
            self.assertIn('cd "${RUNNER_TEMP}/%s"' % export_dir, show_step)
            up = text[order[2]:]
            self.assertIn("path: ${{ runner.temp }}/%s\n" % export_dir, up)
            self.assertIn("timeout-minutes: 2", up)
            self.assertIn("retention-days: 30", up)
            self.assertIn("if-no-files-found: error", up)
            self.assertRegex(up, r"name: [\w-]+-\$\{\{ github\.sha \}\}-\$\{\{ github\.run_id \}\}-\$\{\{ github\.run_attempt \}\}")
            self.assertNotIn("Secret-check the export", text, "a check after the print is too late; the exporter performs it first")
            for forbidden in ("-evidence\n", "/scan-evidence\n", "staging"):
                self.assertNotIn("path: ${{ runner.temp }}/" + forbidden.strip(), up)
        self.assertNotIn("tail -n", self.budget_job(self.CI), "tail-only output is insufficient")
        self.assertIn("- name: Verify the export layout\n        if: ${{ always() }}", self.EVAL)
        self.assertIn("--check-scan-evidence \"${RUNNER_TEMP}/scan-export\"", self.EVAL)

    def test_the_budget_job_keeps_its_bound_and_leaves_time_for_export(self):
        job = self.budget_job(self.CI)
        self.assertRegex(job, r"(?m)^    timeout-minutes: 17$")
        total = sum(int(x) for x in re.findall(r"timeout-minutes: (\d+)", job[job.index("    steps:"):]))
        self.assertLessEqual(total, 17, "the per-step bounds must fit in the job bound so the export steps can still run")


class PrivateKeyHookControlTests(unittest.TestCase):
    """The unchanged detect-private-key hook must not be triggered by synthetic fixtures: no committed literal marker."""
    MARKERS = tuple((a + b).encode() for a, b in (("BEGIN RSA ", "PRIVATE KEY"), ("BEGIN DSA ", "PRIVATE KEY"), ("BEGIN EC ", "PRIVATE KEY"),
                    ("BEGIN OPENSSH ", "PRIVATE KEY"), ("BEGIN ", "PRIVATE KEY"), ("BEGIN PGP ", "PRIVATE KEY BLOCK"),
                    ("BEGIN ENCRYPTED ", "PRIVATE KEY"), ("PuTTY-User-", "Key-File")))

    def test_no_tracked_budget_script_or_workflow_contains_a_hook_marker(self):
        roots = [os.path.join(REPO, "scripts"), os.path.join(REPO, ".github"), os.path.join(REPO, "agents", "runs")]
        found = []
        for root in roots:
            for base, dirs, names in os.walk(root):
                dirs[:] = [d for d in dirs if d != "__pycache__"]
                for n in names:
                    path = os.path.join(base, n)
                    if os.path.islink(path):
                        continue
                    data = slurp(path, "rb")
                    found += [(os.path.relpath(path, REPO), m.decode()) for m in self.MARKERS if m in data]
        self.assertEqual(found, [])

    def test_the_export_withholding_control_builds_its_synthetic_header_at_run_time(self):
        self.assertEqual(SYNTHETIC_KEY_HEADER, b"-----".join([b"", b"BEGIN RSA " + b"PRIVATE KEY", b""]))
        self.assertTrue(any(p.search(SYNTHETIC_KEY_HEADER) for p in EXPORT.CREDENTIAL_PATTERNS))
        self.assertFalse(any(SYNTHETIC_KEY_HEADER in slurp(os.path.join(REPO, "scripts", n), "rb") for n in ("export-budget-evidence.py", "test-budget-store.py")))


class MetaTests(unittest.TestCase):
    def test_no_skips_or_expected_failures_in_this_suite(self):
        src = slurp(os.path.join(HERE, "test_budget_store.py"))
        for marker in ("unittest." + "skip", "skip" + "Test(", "expected" + "Failure"):
            self.assertNotIn(marker, src)

    def test_the_oracle_rejects_a_stubbed_out_matrix(self):
        self.assertNotEqual(H.test_output_problems(H.parse_test_output(b"PASS\n")), [])
        self.assertNotEqual(H.test_output_problems(H.parse_test_output(b"")), [])
        ok = H.parse_test_output(b"=== RUN   TestA\n--- PASS: TestA (0.00s)\nPASS\n")
        self.assertEqual(H.test_output_problems(ok), [])

    def test_coverage_arithmetic(self):
        prof = b"mode: atomic\na/internal/gateway/budget/x.go:1.1,2.2 7 1\na/internal/gateway/budget/x.go:3.1,4.2 3 0\nother/y.go:1.1,2.2 100 0\n"
        pct, total = H.coverage_of(prof, "/internal/gateway/budget/")
        self.assertEqual((round(pct, 1), total), (70.0, 10))
        self.assertEqual(H.coverage_of(b"mode: atomic\n", "/x/"), (0.0, 0))

    def test_the_existing_ownership_libraries_are_reused_unchanged(self):
        out = subprocess.run(["git", "diff", "--quiet", "HEAD", "--", "scripts/lib", "scripts/scan-mock-image.sh"], cwd=REPO).returncode
        self.assertEqual(out, 0, "scripts/lib and scripts/scan-mock-image.sh are protected")


if __name__ == "__main__":
    unittest.main()
