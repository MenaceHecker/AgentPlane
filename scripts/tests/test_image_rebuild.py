"""Offline controls for scripts/budget-image-rebuild (P2-T3 Revision 4 gosu rebuild).

STUBS AND FILES ONLY: no Docker daemon, registry, network, vulnerability database, build or scan runs here.
Run:  python3 -B -I -m unittest discover -s scripts/tests -p 'test_image_rebuild.py' -v
There are no skips in this file.
"""
import copy
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, os.path.join(REPO, "scripts", "lib"))


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(REPO, rel))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


R = load("rebuild_under_test", "scripts/budget-image-rebuild/rebuild.py")
BUILDX = R.EXPORTER_PROFILES[0]["buildx"]


def slurp(path, mode="r"):
    with open(path, mode) as fh:
        return fh.read()


def git(*args):
    return subprocess.run(["git", *args], cwd=REPO, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=60).stdout.decode().strip()


class WorkRepo(unittest.TestCase):
    """A private copy of exactly the files the identity controls read, so each test can alter one byte."""
    FILES = (R.INPUTS_FILE, R.DOCKERFILE, R.PLAN_FILE, R.DISPOSITION, R.PROVENANCE, R.PROFILE_PROVENANCE)

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="rebuild-test-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo = os.path.join(self.tmp, "repo")
        for rel in self.FILES:
            src, dst = os.path.join(REPO, rel), os.path.join(self.repo, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            (shutil.copytree if os.path.isdir(src) else shutil.copy)(src, dst)
        self.doc, _ = R.load_inputs(self.repo)

    def edit(self, rel, fn, mode="r"):
        path = os.path.join(self.repo, rel)
        data = slurp(path, mode)
        with open(path, "w" if mode == "r" else "wb") as fh:
            fh.write(fn(data))


class InputIdentityTests(WorkRepo):
    def test_the_committed_inputs_pass_every_identity_control(self):
        self.assertEqual(R.input_problems(self.doc, self.repo), [])
        with open(os.devnull, "w") as sink:
            self.assertEqual(R.run_check(out=sink), 0)

    def test_every_pinned_element_is_load_bearing(self):
        def sub(path, value):
            def go(d):
                o = d
                for k in path[:-1]:
                    o = o[k]
                o[path[-1]] = value
            return go
        bad = {
            "postgres index": sub(("postgres", "index"), "sha256:" + "0" * 64),
            "postgres tag": sub(("postgres", "tag"), "17.12"),
            "postgres amd64 child": sub(("postgres", "platforms", "linux/amd64", "child"), "sha256:" + "1" * 64),
            "postgres arm64 config": sub(("postgres", "platforms", "linux/arm64", "config"), "sha256:" + "2" * 64),
            "golang index": sub(("golang", "index"), "sha256:" + "3" * 64),
            "golang tag": sub(("golang", "tag"), "latest"),
            "golang arm64 child": sub(("golang", "platforms", "linux/arm64", "child"), "sha256:" + "4" * 64),
            "golang amd64 config": sub(("golang", "platforms", "linux/amd64", "config"), "sha256:" + "5" * 64),
            "go version": sub(("go_version",), "go1.24.6"),
            "gosu tag": sub(("gosu", "tag"), "1.19"),
            "gosu commit": sub(("gosu", "commit"), "0" * 40),
            "archive hash": sub(("gosu", "archive_sha256"), "0" * 64),
            "go.mod hash": sub(("gosu", "go_mod_sha256"), "0" * 64),
            "module version": sub(("gosu", "modules", "golang.org/x/sys"), "v0.2.0"),
            "extra module": sub(("gosu", "modules", "example.invalid/x"), "v1.0.0"),
            "build env": sub(("build", "env", "GOTOOLCHAIN"), "auto"),
            "strip flag": sub(("build", "go_build_flags"), ["-mod=readonly", "-trimpath", "-buildvcs=false", "-ldflags=-s"]),
            "binary mode": sub(("build", "binary_mode"), "4755"),
            "binary path": sub(("build", "binary_path"), "/usr/bin/gosu"),
            "output tag": sub(("output_tag",), "agentplane/budget-postgres:latest"),
            "third platform": sub(("platforms",), ["linux/amd64", "linux/arm64", "linux/386"]),
            "scope": sub(("scope",), "acceptance"),
            "retry budget": sub(("limits", "max_builds_per_platform"), 2),
            "scan budget": sub(("limits", "max_scans_per_platform"), 3),
            "deadline": sub(("limits", "job_deadline_seconds"), 3600),
            "retention": sub(("limits", "artifact_retention_days"), 30),
        }
        for name, fn in bad.items():
            with self.subTest(name):
                doc = copy.deepcopy(self.doc)
                fn(doc)
                self.assertNotEqual(R.input_problems(doc, self.repo), [], name)

    def test_the_plan_table_is_the_source_of_every_digest(self):
        plan = slurp(os.path.join(REPO, R.PLAN_FILE))
        for blk in ("postgres", "golang"):
            self.assertIn(self.doc[blk]["index"], plan)
            for plat in R.PLATFORMS:
                self.assertIn(self.doc[blk]["platforms"][plat]["child"], plan)
                self.assertIn(self.doc[blk]["platforms"][plat]["config"], plan)
        self.assertIn(self.doc["gosu"]["archive_sha256"], plan)
        self.assertIn(self.doc["gosu"]["commit"], plan)
        # a digest that the plan does not list is refused even when it is internally consistent
        self.edit(R.PLAN_FILE, lambda t: t.replace(self.doc["golang"]["index"], "sha256:" + "9" * 64))
        self.assertTrue(any("golang index" in x for x in R.input_problems(self.doc, self.repo)))

    def test_provenance_tampering_is_detected(self):
        for name in ("postgres-index.json", "golang-amd64-manifest.json", "postgres-arm64-config.json", "gosu-source.tar.gz"):
            with self.subTest(name):
                shutil.rmtree(self.repo)
                self.setUp.__func__(self)
                self.edit(os.path.join(R.PROVENANCE, name), lambda b: b + b" ", mode="rb")
                self.assertNotEqual(R.input_problems(self.doc, self.repo), [], name)
        shutil.rmtree(self.repo)
        self.setUp.__func__(self)
        os.unlink(os.path.join(self.repo, R.PROVENANCE, "golang-index.json"))
        self.assertNotEqual(R.input_problems(self.doc, self.repo), [])

    def test_the_dockerfile_may_only_do_what_the_plan_permits(self):
        text = slurp(os.path.join(self.repo, R.DOCKERFILE))
        mutations = {
            "mutable base": lambda t: t.replace("FROM ${BASE_REF}", "FROM postgres:17.12-bookworm"),
            "mutable compiler": lambda t: t.replace("FROM ${GOLANG_REF} AS modules", "FROM golang:1.27.5-bookworm AS modules"),
            "network during compile": lambda t: t.replace("RUN --network=none ", "RUN "),
            "proxy during compile": lambda t: t.replace("GOPROXY=off", "GOPROXY=https://proxy.golang.org"),
            "strip": lambda t: t.replace("-buildvcs=false -o", "-buildvcs=false -ldflags=-s -o"),
            "tidy": lambda t: t.replace("go mod verify", "go mod tidy"),
            "toolchain auto": lambda t: t.replace("GOTOOLCHAIN=local", "GOTOOLCHAIN=auto"),
            "apt": lambda t: t + "\nRUN apt-get update\n",
            "extra final copy": lambda t: t + "COPY /etc/passwd /etc/passwd\n",
            "final user": lambda t: t + "USER root\n",
            "final run": lambda t: t + "RUN chmod u+s /usr/local/bin/gosu\n",
            "final entrypoint": lambda t: t + 'ENTRYPOINT ["/bin/sh"]\n',
            "setuid copy": lambda t: t.replace("--chmod=0755", "--chmod=4755"),
            "cache mount": lambda t: t.replace("RUN go version", "RUN --mount=type=cache,target=/root go version"),
            "external frontend": lambda t: "# syntax=docker/dockerfile:1\n" + t,
            "fourth stage": lambda t: t.replace("FROM modules AS build", "FROM alpine AS extra\nFROM modules AS build"),
            "extra RUN in a non-final stage": lambda t: t.replace("FROM modules AS build", "RUN printf unapproved-step\nFROM modules AS build"),
            "extra RUN in the module stage": lambda t: t.replace("WORKDIR /src", "WORKDIR /src\nRUN touch /src/x"),
            "extra ENV in the build stage": lambda t: t.replace("COPY gosu-src/ ./", "ENV EVIL=1\nCOPY gosu-src/ ./"),
            "extra COPY in the build stage": lambda t: t.replace("COPY gosu-src/ ./", "COPY gosu-src/ ./\nCOPY /etc/passwd /x"),
            "an extra command appended to the compile": lambda t: t.replace("sha256sum /out/gosu", "sha256sum /out/gosu && true"),
            "reordered instructions": lambda t: t.replace("ARG BASE_REF\nARG GOLANG_REF", "ARG GOLANG_REF\nARG BASE_REF"),
            "a dropped instruction": lambda t: t.replace("WORKDIR /src\n", ""),
            "an extra label": lambda t: t + '\nLABEL x=y\n',
        }
        for name, fn in mutations.items():
            with self.subTest(name):
                self.edit(R.DOCKERFILE, lambda _t, f=fn: f(text))
                self.assertNotEqual(R.dockerfile_problems(self.repo), [], name)
        self.edit(R.DOCKERFILE, lambda _t: text)
        self.assertEqual(R.dockerfile_problems(self.repo), [])

    def test_the_disposition_must_stay_pending(self):
        for name, fn in {
            "approved": lambda o: o.update(status="APPROVED"),
            "creation permitted": lambda o: o.update(fixture_creation_permitted=True),
            "image chosen": lambda o: o.update(image_index="sha256:" + "a" * 64),
            "exception": lambda o: o.update(exception={"x": 1}),
            "decision": lambda o: o.update(owner_decision="yes"),
        }.items():
            with self.subTest(name):
                self.edit(R.DISPOSITION, lambda t, f=fn: (lambda o: (f(o), json.dumps(o))[1])(json.loads(t)))
                self.assertNotEqual(R.unchanged_problems(self.repo), [], name)
                shutil.copy(os.path.join(REPO, R.DISPOSITION), os.path.join(self.repo, R.DISPOSITION))
        self.assertEqual(R.unchanged_problems(self.repo), [])


class UnchangedPathsTests(unittest.TestCase):
    BASE = "3d29ed8a7649426afc2b299973e49ea298ec7fe5"   # planning baseline recorded in the Revision 4 plan

    def test_the_scanner_evaluator_runtime_pins_old_evaluation_and_product_code_are_unchanged(self):
        for path in ("scripts/scan-mock-image.sh", "scripts/lib/evaluate_trivy.py", "scripts/budget-store-pins.json",
                     "scripts/budget-image-candidates.json", "agents/plans/P2-T3-image-disposition.json",
                     ".github/workflows/budget-image-evaluation.yml", "scripts/validate-image-evaluation-request.py",
                     "agents/runs/P2-T3/image-evaluation-request.json", "internal", "cmd", "api", "go.mod", "go.sum"):
            with self.subTest(path):
                self.assertEqual(git("diff", "--name-only", self.BASE, "HEAD", "--", path), "", path)

    def test_the_consumed_request_is_untouched_and_the_history_of_the_old_validator_is_intact(self):
        self.assertEqual(git("log", "--full-history", "--no-merges", "--format=%H", "--", "agents/runs/P2-T3/image-evaluation-request.json"),
                         "ecafac05c5234772cd6b305b1b40536f56a9edf4")


# ======================================================================================================
# Lifecycle controls: stub docker/trivy/scanner and synthetic `docker save` archives. No real tool runs.
# ======================================================================================================
import hashlib  # noqa: E402
import io  # noqa: E402
import socket  # noqa: E402
import tarfile  # noqa: E402
import tempfile as _tempfile  # noqa: E402
import time  # noqa: E402

sys.path.insert(0, HERE)
import test_budget_store as TB  # noqa: E402  (module only: its test classes are not imported into this namespace)

B = R.base()
DOC, DOC_SHA = R.load_inputs(REPO)
SUMS = R.go_sum_lines(REPO)
BIN_SHA_PLACEHOLDER = None

DOCKER = r'''#!%(py)s
import json, os, shutil, sys, time
HERE = os.path.dirname(os.path.abspath(__file__))
sc = json.load(open(os.path.join(HERE, "scenario.json")))
args = sys.argv[1:]
tool = os.path.basename(sys.argv[0])
with open(os.path.join(HERE, "calls.jsonl"), "a") as f:
    f.write(json.dumps({"tool": tool, "argv": args, "cwd": os.getcwd()}) + "\n")
if tool == "trivy":
    sys.stdout.write("Version: 0.76.2\n"); sys.exit(0)
a0 = args[0] if args else ""
sub = " ".join(args[:2]) if a0 in ("context", "image", "manifest") else a0
if sub == "context inspect":
    print(sc["endpoint"]); sys.exit(0)
def state():     # the real CLI's buildx leaves state beside DOCKER_CONFIG unless BUILDX_CONFIG says otherwise
    d = os.environ.get("BUILDX_CONFIG") or os.path.join(os.environ["DOCKER_CONFIG"], "buildx")
    os.makedirs(os.path.join(d, "instances"), exist_ok=True)
INSPECT = ("Name:   default\nDriver: docker\n\nNodes:\nName:             default\nEndpoint:         default\n"
           "Status:           running\nBuildKit version: v0.20.2\nPlatforms:        linux/%%s\nLabels:\n"
           " org.mobyproject.buildkit.worker.moby.host-gateway-ip: 172.17.0.1\nGC Policy rule#0:\n All:            false\n"
           " Keep Duration:  48h0m0s\n")
if args[:2] == ["buildx", "version"]:
    state()
    print(sc.get("buildx_version", "github.com/docker/buildx v0.39.1 334b63fe2bb0f0e89a8fd067704a0d113f57ec25")); sys.exit(sc.get("buildx_version_rc", 0))
if args[:2] == ["buildx", "inspect"]:
    state()
    sys.stdout.write(sc.get("inspect", INSPECT %% sc["arch"])); sys.exit(sc.get("inspect_rc", 0))
if sub == "version" and args[-1] == '{"client":{{json .Client}},"server":{{json .Server}}}':
    identity = dict({"Version": "28.0.4", "GitCommit": "6430e49", "GoVersion": "go1.23.7", "Os": "linux", "Arch": sc["arch"]}, **sc.get("server", {}))
    identity["Components"] = [{"Name": "Engine", "Version": identity["Version"], "Details": {"GitCommit": identity["GitCommit"]}},
                              {"Name": "containerd", "Version": "x", "Details": {"GitCommit": "y"}}]
    client = dict({"Version": "28.0.4", "ApiVersion": "1.48", "DefaultAPIVersion": "1.48", "GitCommit": "b8034c0", "GoVersion": "go1.23.7",
                   "Os": "linux", "Arch": sc["arch"], "BuildTime": "x", "Context": "default"}, **sc.get("client", {}))
    print(json.dumps({"client": client, "server": identity})); sys.exit(sc.get("server_rc", 0))
if sub == "version":
    print(json.dumps({"client": "28.0.0", "server": "28.0.0", "os": "linux", "arch": sc["arch"]})); sys.exit(0)
if sub == "info":
    plugins = sc.get("plugins", [{"SchemaVersion": "0.1.0", "Vendor": "Docker Inc.", "Version": "v0.39.1", "Name": "buildx",
                                  "Path": "/usr/libexec/docker/cli-plugins/docker-buildx"},
                                 {"SchemaVersion": "0.1.0", "Version": "2.38.2", "Name": "compose", "Path": "/usr/libexec/docker/cli-plugins/docker-compose"}])
    print(sc.get("info_warning", "") + json.dumps({"driver": sc.get("driver", "overlay2"), "driver_status": sc.get(
        "driver_status", [["Backing Filesystem", "extfs"], ["Native Overlay Diff", "true"]]), "plugins": plugins})); sys.exit(0)
if sub == "pull":
    print("pulled"); sys.exit(0)
if sub == "image inspect":
    ref = args[-1]
    if ref == sc["tag"]:
        print(json.dumps({"id": sc["final_id"], "os": "linux", "arch": sc["arch"], "repo_digests": []})); sys.exit(0)
    print(json.dumps({"id": sc["compiler_config"], "os": "linux", "arch": sc["arch"], "repo_digests": [sc["compiler_repo"] + "@" + sc["compiler_index"]]})); sys.exit(0)
if sub == "manifest inspect":
    ref = args[2]
    if ref.endswith(sc["compiler_index"]):
        print(json.dumps({"manifests": [{"digest": d, "platform": {"os": "linux", "architecture": a}} for a, d in sc["compiler_children"].items()]})); sys.exit(0)
    print(json.dumps({"config": {"digest": sc["compiler_config"]}})); sys.exit(0)
if sub == "build":
    state()
    if sc.get("build_sleep"):
        time.sleep(sc["build_sleep"])
    sys.stdout.write(sc.get("build_log", ""))
    sys.exit(sc.get("build_rc", 0))
if sub == "save":
    out = args[args.index("--output") + 1]
    probe = args[-1] != sc["tag"]
    if sc.get("probe_sleep") and probe:
        time.sleep(sc["probe_sleep"])
    if sc.get("probe_rc" if probe else "save_rc"):
        sys.exit(sc["probe_rc" if probe else "save_rc"])
    shutil.copy(sc["probe" if probe else "archive"], out); sys.exit(0)
sys.stderr.write("stub docker: unexpected %%s\n" %% sub); sys.exit(97)
'''

SCAN = r'''#!%(py)s
import json, os, shutil, sys
stubs = os.path.dirname(shutil.which("docker"))
sc = json.load(open(os.path.join(stubs, "scenario.json")))
d = os.environ["SCAN_EVIDENCE_DIR"]
kind = os.path.basename(d)
with open(os.path.join(stubs, "calls.jsonl"), "a") as f:
    f.write(json.dumps({"tool": "scan-mock-image.sh", "argv": sys.argv[1:], "kind": kind}) + "\n")
rc = sc.get("scan_rc", {}).get(kind, 0)
os.makedirs(d, exist_ok=True)
if rc in (0, 1):
    json.dump({"SchemaVersion": 2, "ArtifactType": "container_image", "ArtifactName": "x", "Metadata": {"ImageID": sys.argv[1]},
               "Trivy": {"Version": "0.76.2"}, "Results": [{"Target": "t", "Class": "os-pkgs", "Type": "debian", "Vulnerabilities": (
                   [{"VulnerabilityID": "CVE-0000-0001", "PkgName": "libfoo", "InstalledVersion": "1", "FixedVersion": "2", "Severity": "HIGH"}] if rc == 1 else [])}]},
              open(os.path.join(d, "trivy-report.json"), "w"))
    json.dump({"Version": "0.76.2", "VulnerabilityDB": {"Version": 2, "UpdatedAt": "x", "DownloadedAt": "y"}}, open(os.path.join(d, "trivy-version.json"), "w"))
    open(os.path.join(d, "scan.log"), "w").write("scan log\n")
sys.exit(rc)
'''


def fake_gosu(arch, strip=False, extra=b"", go=b"go1.27.5", dynamic=False, machine=None, ldflags=False, vcs=False, drop=()):
    """A minimal ELF carrying the build record the approved flags produce (real `go version -m` text, see the probe in the report)."""
    phnum = 2
    hdr = bytearray(64)
    hdr[0:4] = b"\x7fELF"
    hdr[4], hdr[5], hdr[6] = 2, 1, 1
    hdr[18:20] = (machine if machine is not None else R.ELF_MACHINE[arch]).to_bytes(2, "little")
    hdr[32:40] = (64).to_bytes(8, "little")
    hdr[54:56] = (56).to_bytes(2, "little")
    hdr[56:58] = phnum.to_bytes(2, "little")
    ph = b"".join((t).to_bytes(4, "little") + b"\0" * 52 for t in ((1, 3) if dynamic else (1, 1)))
    info = [b"path\tgithub.com/tianon/gosu", b"mod\tgithub.com/tianon/gosu\t(devel)\t"]
    for (mod, ver), h in sorted(SUMS.items()):
        info.append(("dep\t%s\t%s\t%s" % (mod, ver, h)).encode())
    info += [b"build\t-buildmode=exe", b"build\t-compiler=gc", b"build\t-trimpath=true", b"build\tCGO_ENABLED=0", b"build\tGOARCH=" + arch.encode(), b"build\tGOOS=linux"]
    if ldflags:
        info.append(b"build\t-ldflags=-s -w")
    if vcs:
        info.append(b"build\tvcs.revision=abc")
    info = [i for i in info if i not in drop]
    body = (b"" if strip else b"\xff Go buildinf:" + b"\0" * 16 + go + b"\n" + b"\n".join(info) + b"\n") + extra
    return bytes(hdr) + ph + body


def tar_bytes(members, gz=False):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz" if gz else "w") as t:
        for name, data, mode, uid, gid, kind in members:
            ti = tarfile.TarInfo(name)
            ti.mode, ti.uid, ti.gid = mode, uid, gid
            if kind == "dir":
                ti.type = tarfile.DIRTYPE
                t.addfile(ti)
            elif kind == "sym":
                ti.type, ti.linkname = tarfile.SYMTYPE, "x"
                t.addfile(ti)
            else:
                ti.size = len(data)
                t.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


def base_layer_tars(arch):
    n = len(json.loads(slurp(os.path.join(REPO, R.PROVENANCE, "postgres-%s-config.json" % arch)))["rootfs"]["diff_ids"])
    dirs = [(d + "/", b"", 0o755, 0, 0, "dir") for d in R.NEW_LAYER_DIRS]
    return [tar_bytes((dirs if i == 0 else []) + [("base%d" % i, ("base layer %d %s" % (i, arch)).encode(), 0o644, 0, 0, "file")])
            for i in range(n)]


def base_config(arch):
    """A SELF-CONSISTENT synthetic stand-in for the pinned base: the real config with diff_ids that are the true hashes of
    synthetic base layer tars. (The real base layers are not available offline.) Tests patch R.load_base_config to it."""
    cfg = json.loads(slurp(os.path.join(REPO, R.PROVENANCE, "postgres-%s-config.json" % arch)))
    cfg["rootfs"]["diff_ids"] = ["sha256:" + hashlib.sha256(t).hexdigest() for t in base_layer_tars(arch)]
    return cfg


LAST = {}
UTC = "1970-01-01T00:00:00Z"


def compiler_stand_in(arch):
    """The committed compiler config with diff_ids that are the true hashes of synthetic layers (the real ones are not
    available offline): (config bytes, layers). Tests patch R.load_compiler to return it under the pinned image ID."""
    cfg = json.loads(slurp(os.path.join(REPO, R.PROVENANCE, "golang-%s-config.json" % arch)))
    layers = [tar_bytes([("f%d" % i, b"layer %d" % i, 0o644, 0, 0, "file")]) for i in range(len(cfg["rootfs"]["diff_ids"]))]
    cfg["rootfs"] = {"type": "layers", "diff_ids": ["sha256:" + hashlib.sha256(x).hexdigest() for x in layers]}
    return json.dumps(cfg, separators=(",", ":")).encode(), layers


def make_probe(path, arch, epoch=UTC, sidecars=None, edit=None, extra_members=(), swap_layer=None, config=None, tamper=None):
    """A synthetic digest-reference export of the compiler stand-in, in the shape the real exporter's probe fixtures have."""
    craw, layers = compiler_stand_in(arch)
    if config:
        cfg = json.loads(craw)
        config(cfg)
        craw = json.dumps(cfg, separators=(",", ":")).encode()
    shipped = [(swap_layer or {}).get(i, x) for i, x in enumerate(layers)]
    digs = ["sha256:" + hashlib.sha256(x).hexdigest() for x in layers]
    ltype, cdig = "application/vnd.oci.image.layer.v1.tar", "sha256:" + hashlib.sha256(craw).hexdigest()
    man = json.dumps({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
                      "config": {"mediaType": "application/vnd.oci.image.config.v1+json", "digest": cdig, "size": len(craw)},
                      "layers": [{"mediaType": ltype, "digest": d, "size": len(x)} for d, x in zip(digs, shipped)]}).encode()
    mdig = "sha256:" + hashlib.sha256(man).hexdigest()
    at = lambda d: "blobs/sha256/" + d.split(":")[1]
    records = [(r["path"], r["text"].encode()) for r in R.legacy().legacy_records(craw, epoch)]
    out = [(at(d), x) for d, x in zip(digs, shipped)] + [(at(cdig), craw), (at(mdig), man)] + (sidecars(records) if sidecars else records)
    out += [("oci-layout", b'{"imageLayoutVersion":"1.0.0"}'),
            ("index.json", json.dumps({"schemaVersion": 2, "mediaType": "application/vnd.oci.image.index.v1+json", "manifests": [
                {"mediaType": "application/vnd.oci.image.manifest.v1+json", "digest": mdig, "size": len(man)}]}).encode()),
            ("manifest.json", json.dumps([{"Config": at(cdig), "RepoTags": None, "Layers": [at(d) for d in digs], "LayerSources": {
                d: {"mediaType": ltype, "digest": d, "size": len(x)} for d, x in zip(digs, shipped)}}]).encode())]
    out = [(n, edit[n](d)) if edit and n in edit else (n, d) for n, d in out]
    with tarfile.open(path, "w") as t:
        for name, data in out + list(extra_members):
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            t.addfile(ti, io.BytesIO(data))
    if tamper:
        raw = tamper(slurp(path, "rb"))
        with open(path, "wb") as fh:
            fh.write(raw)


def make_archive(path, arch, fmt=None, binary=None, layer_members=None, mutate_cfg=None, drop_layer=False, extra_layer=False,
                 swap_layer=None, extra_members=(), bad_desc_size=False, bad_desc_digest=False,
                 moby=False, edit=None, tamper=None, mutate_manifest=None, gzip_layer=None, layer_tar=None, sidecars=None, epoch=UTC):
    """fmt=None (the default) is the supported production profile: the classic Moby save with every compatibility record.
    "docker" and "oci" are broader shapes only the parser unit tests accept. `sidecars` rewrites the [(path, bytes)] records."""
    if fmt is None:
        fmt, moby = "oci", True
    base = base_config(arch)
    cfg = json.loads(json.dumps(base))
    cfg["config"]["Labels"] = dict(cfg["config"].get("Labels") or {}, **R.NEW_LABELS)
    binary = binary if binary is not None else fake_gosu(arch)
    members = layer_members if layer_members is not None else [
        ("usr/", b"", 0o755, 0, 0, "dir"), ("usr/local/", b"", 0o755, 0, 0, "dir"), ("usr/local/bin/", b"", 0o755, 0, 0, "dir"),
        ("usr/local/bin/gosu", binary, 0o755, 0, 0, "file")]
    unc = list(base_layer_tars(arch)) + ([] if drop_layer else [layer_tar or tar_bytes(members)]) + ([tar_bytes([("extra", b"x", 0o644, 0, 0, "file")])] if extra_layer else [])
    cfg["rootfs"] = {"type": "layers", "diff_ids": ["sha256:" + hashlib.sha256(u).hexdigest() for u in unc]}
    if mutate_cfg:
        mutate_cfg(cfg)
    shipped = list(unc)                       # what is actually archived; swap_layer changes bytes WITHOUT changing the claims
    for k, data in (swap_layer or {}).items():
        shipped[k] = data
    blobs = [tar_bytes_gz(u) if fmt == "oci" and not moby else u for u in shipped]
    if gzip_layer:
        blobs[0] = gzip_layer(blobs[0])
    craw = json.dumps(cfg).encode()
    out = []
    if fmt == "docker":
        names = ["l%d/layer.tar" % i for i in range(len(blobs))]
        out += list(zip(names, blobs))
        out.append(("cfg.json", craw))
        out.append(("manifest.json", json.dumps([{"Config": "cfg.json", "RepoTags": [R.OUTPUT_TAG], "Layers": names}]).encode()))
    else:
        digs = ["sha256:" + hashlib.sha256(d).hexdigest() for d in blobs]
        if bad_desc_digest:
            digs[0] = "sha256:" + "0" * 64
        cdig = "sha256:" + hashlib.sha256(craw).hexdigest()
        ltype = "application/vnd.oci.image.layer.v1.tar" + ("" if moby else "+gzip")
        man = {"schemaVersion": 2, "mediaType": "application/vnd.oci.image.manifest.v1+json",
                          "config": {"mediaType": "application/vnd.oci.image.config.v1+json", "digest": cdig, "size": len(craw)},
                          "layers": [{"mediaType": ltype, "digest": d, "size": len(x) + (1 if bad_desc_size else 0)} for d, x in zip(digs, blobs)]}
        if mutate_manifest:
            mutate_manifest(man)
        man = json.dumps(man).encode()
        mdig = "sha256:" + hashlib.sha256(man).hexdigest()
        out += [("blobs/sha256/" + d.split(":")[1], x) for d, x in zip(digs, blobs)]
        out += [("blobs/sha256/" + cdig.split(":")[1], craw), ("blobs/sha256/" + mdig.split(":")[1], man), ("oci-layout", b'{"imageLayoutVersion":"1.0.0"}'),
                ("index.json", json.dumps({"schemaVersion": 2, "manifests": [{"mediaType": "application/vnd.oci.image.manifest.v1+json", "digest": mdig, "size": len(man)}]}).encode())]
        if moby:            # the other files moby v28's tarexport writes, records included
            name, tag = R.OUTPUT_TAG.rsplit(":", 1)
            index = json.loads(out[-1][1])
            index["mediaType"] = "application/vnd.oci.image.index.v1+json"
            index["manifests"][0]["annotations"] = {"io.containerd.image.name": "docker.io/" + R.OUTPUT_TAG, "org.opencontainers.image.ref.name": tag}
            out[-1] = ("index.json", json.dumps(index).encode())
            out.append(("manifest.json", json.dumps([{
                "Config": "blobs/sha256/" + cdig.split(":")[1], "RepoTags": [R.OUTPUT_TAG],
                "Layers": ["blobs/sha256/" + d.split(":")[1] for d in digs],
                "LayerSources": {d: {"mediaType": ltype, "digest": d, "size": len(x)} for d, x in zip(digs, blobs)}}]).encode()))
            out.append(("repositories", json.dumps({name: {tag: cfg["rootfs"]["diff_ids"][-1].split(":")[1]}}).encode() + b"\n"))
            try:
                records = [(r["path"], r["text"].encode()) for r in R.legacy().legacy_records(craw, epoch)]
            except R.legacy().Unreproducible:
                records = []
            out += sidecars(records) if sidecars else records
    out = [(n, edit[n](d)) if edit and n in edit else (n, d) for n, d in out]
    with tarfile.open(path, "w") as t:
        for name, data in list(out) + list(extra_members):
            ti = tarfile.TarInfo(name)
            if data is None:                       # a link entry
                ti.type, ti.linkname = tarfile.SYMTYPE, "x"
                t.addfile(ti)
                continue
            ti.size = len(data)
            t.addfile(ti, io.BytesIO(data))
    if tamper:
        raw = tamper(slurp(path, "rb"))
        with open(path, "wb") as fh:
            fh.write(raw)
    LAST["config_sha256"] = hashlib.sha256(craw).hexdigest()
    return hashlib.sha256(binary).hexdigest()


def members_of(raw):
    with tarfile.open(fileobj=io.BytesIO(raw)) as t:
        return t.getmembers()


def patch_header(raw, name, start, value):
    """Overwrite header bytes of one member and repair the checksum, so only the targeted bytes are wrong."""
    off = next(m for m in members_of(raw) if m.name == name).offset
    h = bytearray(raw[off:off + 512])
    h[start:start + len(value)] = value
    h[148:156] = b" " * 8
    h[148:156] = ("%06o\0 " % sum(h)).encode()
    return raw[:off] + bytes(h) + raw[off + 512:]


def dirty_padding(raw):
    m = next(m for m in members_of(raw) if m.size % 512)
    at = m.offset_data + m.size
    return raw[:at] + b"X" + raw[at + 1:]


def with_pax(record):
    def go(raw):
        buf = io.BytesIO()
        with tarfile.open(fileobj=io.BytesIO(raw)) as src, tarfile.open(fileobj=buf, mode="w") as dst:
            for i, m in enumerate(src.getmembers()):
                if i == 0:
                    m.pax_headers = dict(record)
                dst.addfile(m, src.extractfile(m) if m.isreg() else None)
        return buf.getvalue()
    return go


def archive_bypasses():
    """(name, format, make_archive kwargs): bytes that ride in the archive outside the verified image graph."""
    name, tag = R.OUTPUT_TAG.rsplit(":", 1)
    payload = b"SYNTHETIC_UNRELATED_PAYLOAD"
    add = lambda key, value: lambda d: json.dumps(dict(json.loads(d), **{key: value})).encode()
    add_item = lambda key, value: lambda d: json.dumps([dict(json.loads(d)[0], **{key: value})]).encode()
    moby = lambda **kw: ("oci", dict(kw, moby=True))
    docker = lambda **kw: ("docker", kw)          # a shape only the parser unit tests read
    prod = lambda **kw: (None, kw)                # the supported profile
    cases = {
        "unparsed repositories payload": docker(extra_members=[("repositories", payload)]),
        "repositories naming something else": docker(extra_members=[("repositories", json.dumps({name: {tag: "a" * 64}}).encode())]),
        "moby repositories with an extra entry": moby(edit={"repositories": add("payload", {"x": "y"})}),
        "lone index.json in a docker archive": docker(extra_members=[("index.json", payload)]),
        "lone oci-layout in a docker archive": docker(extra_members=[("oci-layout", payload)]),
        "oci-layout payload": moby(edit={"oci-layout": add("payload", "x")}),
        "index.json extra field": moby(edit={"index.json": add("payload", "x")}),
        "manifest.json extra field": moby(edit={"manifest.json": add_item("Payload", "x")}),
        "manifest.json extra tag": moby(edit={"manifest.json": add_item("RepoTags", [R.OUTPUT_TAG, "payload:x"])}),
        "manifest.json bogus LayerSources": moby(edit={"manifest.json": add_item("LayerSources", {"sha256:" + "a" * 64: {}})}),
        "duplicate key": moby(edit={"oci-layout": lambda d: b'{"imageLayoutVersion":"SYNTHETIC","imageLayoutVersion":"1.0.0"}'}),
        "oversized metadata": moby(edit={"repositories": lambda d: d + b" " * (R.MAX_METADATA + 1)}),
        "image manifest extra field": moby(mutate_manifest=lambda m: m.__setitem__("annotations", {"x": "y"})),
        "trailing bytes": docker(tamper=lambda raw: raw + payload),
        "concatenated archive": docker(tamper=lambda raw: raw + tar_bytes([("x", payload, 0o644, 0, 0, "file")])),
        "profile: trailing bytes": prod(tamper=lambda raw: raw + payload),
        "profile: non-zero data padding": prod(tamper=dirty_padding),
        "profile: owner-name bytes": prod(tamper=lambda raw: patch_header(raw, "index.json", 265, b"payload")),
        "profile: bytes after a name's terminator": prod(tamper=lambda raw: patch_header(raw, "index.json", 20, b"payload")),
        "profile: header spare bytes": prod(tamper=lambda raw: patch_header(raw, "index.json", 500, b"payload")),
        "profile: PAX comment record": prod(tamper=with_pax({"comment": "SYNTHETIC"})),
        "profile: unparsed repositories payload": prod(edit={"repositories": lambda d: payload}),
        "concatenated after a moby archive": moby(tamper=lambda raw: raw + tar_bytes([("x", payload, 0o644, 0, 0, "file")])),
        "non-zero data padding": docker(tamper=dirty_padding),
        "owner-name bytes": docker(tamper=lambda raw: patch_header(raw, "cfg.json", 265, b"payload")),
        "bytes after a name's terminator": docker(tamper=lambda raw: patch_header(raw, "cfg.json", 20, b"payload")),
        "header spare bytes": docker(tamper=lambda raw: patch_header(raw, "cfg.json", 500, b"payload")),
        "PAX comment record": docker(tamper=with_pax({"comment": "SYNTHETIC"})),
        "gzip file name field": ("oci", {"gzip_layer": lambda b: b[:3] + b"\x08" + b[4:10] + b"payload\0" + b[10:]}),
        "gzip trailing bytes": ("oci", {"gzip_layer": lambda b: b + b"\0" * 8}),
    }
    return [(n, f, kw) for n, (f, kw) in cases.items()]


def tar_bytes_gz(raw):
    import gzip
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as g:
        g.write(raw)
    return buf.getvalue()


class ArchiveAnalysisTests(unittest.TestCase):
    def setUp(self):
        self.tmp = _tempfile.mkdtemp(prefix="rebuild-arch-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def analyze(self, arch="arm64", image_id="match", **kw):
        profile = kw.get("fmt") is None or bool(kw.get("moby"))
        path = os.path.join(self.tmp, "a%d.tar" % len(os.listdir(self.tmp)))
        sha = make_archive(path, arch, **kw)
        iid = "sha256:" + LAST["config_sha256"] if image_id == "match" else image_id
        rec, problems = R.analyze_archive(path, arch, base_config(arch), SUMS, image_id=iid, profile=profile)
        return rec, problems, sha

    def test_a_faithful_rebuild_passes_in_both_archive_layouts_and_both_architectures(self):
        for arch in ("amd64", "arm64"):
            for fmt in (None, "docker", "oci"):
                with self.subTest("%s %s" % (arch, fmt)):
                    rec, problems, sha = self.analyze(arch, fmt=fmt)
                    self.assertEqual(problems, [])
                    self.assertEqual(rec["binary_sha256"], sha)
                    self.assertEqual(rec["format"], "docker-archive" if fmt == "docker" else "oci-layout")
                    self.assertEqual(len(rec["layers"]), len(base_config(arch)["rootfs"]["diff_ids"]) + 1)

    def test_only_gosu_may_change(self):
        reg = lambda n, d=b"x": (n, d, 0o644, 0, 0, "file")
        good = [("usr/local/bin/gosu", fake_gosu("arm64"), 0o755, 0, 0, "file")]
        cases = {
            "another file in the layer": good + [reg("etc/passwd")],
            "a different path": [("usr/bin/gosu", fake_gosu("arm64"), 0o755, 0, 0, "file")],
            "a whiteout deleting a file": good + [reg("usr/local/bin/.wh.other")],
            "a symlink": good + [("usr/local/bin/sh", b"", 0o777, 0, 0, "sym")],
            "an extra directory": good + [("etc/", b"", 0o755, 0, 0, "dir")],
            "setuid": [("usr/local/bin/gosu", fake_gosu("arm64"), 0o4755, 0, 0, "file")],
            "not root-owned": [("usr/local/bin/gosu", fake_gosu("arm64"), 0o755, 1000, 1000, "file")],
            "group writable": [("usr/local/bin/gosu", fake_gosu("arm64"), 0o775, 0, 0, "file")],
            "two copies": good + good,
            "empty layer": [],
        }
        for name, members in cases.items():
            with self.subTest(name):
                _, problems, _ = self.analyze(layer_members=members)
                self.assertNotEqual(problems, [], name)

    def test_the_base_layers_config_and_labels_must_be_preserved(self):
        def cfgs(fn):
            return lambda c: fn(c)
        cases = {
            "entrypoint changed": cfgs(lambda c: c["config"].__setitem__("Entrypoint", ["/bin/sh"])),
            "cmd changed": cfgs(lambda c: c["config"].__setitem__("Cmd", ["x"])),
            "user changed": cfgs(lambda c: c["config"].__setitem__("User", "0")),
            "env added": cfgs(lambda c: c["config"]["Env"].append("EVIL=1")),
            "volume dropped": cfgs(lambda c: c["config"].pop("Volumes", None)),
            "extra label": cfgs(lambda c: c["config"]["Labels"].__setitem__("x", "y")),
            "label spoofed": cfgs(lambda c: c["config"]["Labels"].__setitem__("org.agentplane.rebuild.go-version", "go1.99")),
            "base layer replaced": cfgs(lambda c: c["rootfs"]["diff_ids"].__setitem__(0, "sha256:" + "d" * 64)),
            "wrong architecture": cfgs(lambda c: c.__setitem__("architecture", "amd64")),
        }
        for name, fn in cases.items():
            with self.subTest(name):
                _, problems, _ = self.analyze(mutate_cfg=fn)
                self.assertNotEqual(problems, [], name)
        for name, kw in {"no new layer": {"drop_layer": True}, "two new layers": {"extra_layer": True}}.items():
            with self.subTest(name):
                self.assertNotEqual(self.analyze(**kw)[1], [], name)

    def test_a_spoofed_stripped_or_foreign_binary_is_rejected(self):
        cases = {
            "stripped build information": fake_gosu("arm64", strip=True),
            "wrong compiler": fake_gosu("arm64", go=b"go1.24.6"),
            "wrong architecture build": fake_gosu("amd64"),
            "wrong ELF machine": fake_gosu("arm64", machine=0x3E),
            "dynamically linked": fake_gosu("arm64", dynamic=True),
            "ldflags used": fake_gosu("arm64", ldflags=True),
            "vcs stamped": fake_gosu("arm64", vcs=True),
            "trimpath missing": fake_gosu("arm64", drop=(b"build\t-trimpath=true",)),
            "cgo on": fake_gosu("arm64", drop=(b"build\tCGO_ENABLED=0",), extra=b"build\tCGO_ENABLED=1"),
            "extra dependency": fake_gosu("arm64", extra=b"dep\texample.invalid/x\tv1.0.0\th1:abc"),
            "dependency sum differs": fake_gosu("arm64").replace(b"h1:kunALQeHf1", b"h1:XXXXXXXXXX"),
            "not an ELF": b"#!/bin/sh\necho hi\n",
        }
        for name, binary in cases.items():
            with self.subTest(name):
                _, problems, _ = self.analyze("arm64", binary=binary)
                self.assertNotEqual(problems, [], name)

    def test_actual_layer_bytes_must_match_their_diff_ids_and_the_pinned_base_chain(self):
        for fmt in (None, "docker", "oci"):
            n_base = len(base_config("arm64")["rootfs"]["diff_ids"])
            other = tar_bytes([("evil", b"different bytes", 0o644, 0, 0, "file")])
            cases = {
                "base layer bytes changed, claims unchanged": {"swap_layer": {0: other}},
                "last base layer bytes changed": {"swap_layer": {n_base - 1: other}},
                "new layer bytes changed, claims unchanged": {"swap_layer": {n_base: tar_bytes([("usr/local/bin/gosu", fake_gosu("arm64", extra=b"x"), 0o755, 0, 0, "file")])}},
            }
            for name, kw in cases.items():
                with self.subTest("%s %s" % (fmt, name)):
                    _, problems, _ = self.analyze(fmt=fmt, **kw)
                    self.assertTrue(any("actual uncompressed content" in x for x in problems), problems)

    def test_the_archive_config_must_be_the_inspected_and_scanned_image(self):
        for fmt in (None, "docker", "oci"):
            with self.subTest(fmt):
                _, problems, _ = self.analyze(fmt=fmt, image_id="sha256:" + "f" * 64)
                self.assertTrue(any("inspected and scanned image ID" in x for x in problems), problems)
                self.assertEqual(self.analyze(fmt=fmt)[1], [])

    def test_oci_descriptor_digests_and_sizes_are_checked(self):
        for name, kw in {"size": {"bad_desc_size": True}, "digest": {"bad_desc_digest": True}}.items():
            for fmt, moby in (("oci", False), (None, False)):
                with self.subTest("%s %s" % (name, fmt)):
                    _, problems, _ = self.analyze(fmt=fmt, **kw)
                    self.assertNotEqual(problems, [], name)

    def test_the_whole_archive_inventory_is_validated(self):
        for fmt in (None, "docker", "oci"):
            cases = {
                "an unreferenced payload": {"extra_members": [("stray/payload.bin", b"synthetic bytes")]},
                "an unreferenced blob": {"extra_members": [("blobs/sha256/" + "a" * 64, b"synthetic")]},
                "a link entry": {"extra_members": [("link", None)]},
                "an unsafe path": {"extra_members": [("../escape", b"x")]},
                "an absolute path": {"extra_members": [("/abs", b"x")]},
                "a duplicate manifest": {"extra_members": [("manifest.json" if fmt == "docker" else "index.json", b"[]")]},
                "a duplicate blob": {"extra_members": [("oci-layout" if fmt != "docker" else "cfg.json", b"[]")]},
            }
            for name, kw in cases.items():
                with self.subTest("%s %s" % (fmt, name)):
                    self.assertNotEqual(self.analyze(fmt=fmt, **kw)[1], [], name)

    def test_moby_shaped_metadata_is_accepted(self):
        for arch in ("amd64", "arm64"):
            with self.subTest(arch):
                self.assertEqual(self.analyze(arch, fmt="oci", moby=True)[1], [])
        pax = self.analyze(tamper=with_pax({"mtime": "1.5"}))[1]
        self.assertEqual(pax, [], "a timestamp-only PAX record is ordinary tar output")

    def test_bytes_outside_the_verified_image_graph_are_rejected(self):
        self.assertEqual(self.analyze()[1], [])
        for name, fmt, kw in archive_bypasses():
            with self.subTest(name):
                self.assertNotEqual(self.analyze(fmt=fmt, **kw)[1], [], name)
        for name, tail in (("trailing bytes", b"SYNTHETIC"), ("second archive", tar_bytes([]))):
            with self.subTest("inside the new layer: " + name):
                layer = tar_bytes([("usr/local/bin/gosu", fake_gosu("arm64"), 0o755, 0, 0, "file")]) + tail + b"SYNTHETIC"
                problems, _ = R.new_layer_problems(io.BytesIO(layer), "arm64", SUMS)
                self.assertTrue(any("after the logical end" in x for x in problems), problems)

    def test_a_truncated_partial_save_is_never_accepted(self):
        path = os.path.join(self.tmp, "full.tar")
        make_archive(path, "arm64", fmt="oci")
        raw = slurp(path, "rb")
        for cut in (len(raw) // 2, 25000, 100):
            with self.subTest(cut):
                part = os.path.join(self.tmp, "part%d.tar" % cut)
                with open(part, "wb") as fh:
                    fh.write(raw[:cut])
                self.assertNotEqual(R.analyze_archive(part, "arm64", base_config("arm64"), SUMS, profile=False)[1], [])
                self.assertNotEqual(R.analyze_archive(part, "arm64", base_config("arm64"), SUMS)[1], [])

    def test_a_corrupt_or_foreign_archive_is_never_accepted(self):
        path = os.path.join(self.tmp, "bad.tar")
        for name, content in {"not a tar": b"junk" * 100, "empty tar": tar_bytes([])}.items():
            with self.subTest(name):
                with open(path, "wb") as fh:
                    fh.write(content)
                self.assertNotEqual(R.analyze_archive(path, "arm64", base_config("arm64"), SUMS)[1], [])
        self.assertNotEqual(R.analyze_archive(os.path.join(self.tmp, "missing.tar"), "arm64", base_config("arm64"), SUMS)[1], [])
        # a layer blob that does not match its descriptor digest (OCI) is detected
        p2 = os.path.join(self.tmp, "oci.tar")
        make_archive(p2, "arm64", fmt="oci")
        with tarfile.open(p2) as t:
            off = next(m.offset_data for m in t if m.name.startswith("blobs/sha256/") and m.size > 20)
        with open(p2, "r+b") as fh:
            fh.seek(off + 12)
            byte = fh.read(1)
            fh.seek(off + 12)
            fh.write(bytes([byte[0] ^ 0xFF]))
        self.assertNotEqual(R.analyze_archive(p2, "arm64", base_config("arm64"), SUMS)[1], [])


def jload(path):
    return json.loads(slurp(path))


def jlines(path):
    return [json.loads(l) for l in slurp(path).splitlines() if l.strip()]


class Life(unittest.TestCase):
    """Runs the production lifecycle in process through its Config seam, with stubs only."""

    @classmethod
    def setUpClass(cls):
        cls.root = os.path.realpath(_tempfile.mkdtemp(prefix="rebuild-tmpl."))
        repo = os.path.join(cls.root, "repo")
        for rel in R.REBUILD_SOURCE_FILES + (R.PROVENANCE, "scripts/budget-image-candidates.json"):
            src, dst = os.path.join(REPO, rel), os.path.join(repo, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if os.path.isdir(src):
                shutil.copytree(src, dst, dirs_exist_ok=True)
            else:
                shutil.copy(src, dst)
        TB.sh("git", "init", "-q", cwd=repo)
        TB.sh("git", "config", "user.email", "t@example.invalid", cwd=repo)
        TB.sh("git", "config", "user.name", "t", cwd=repo)
        TB.sh("git", "add", "-A", cwd=repo)
        TB.sh("git", "commit", "-q", "-m", "base", cwd=repo)
        base = TB.sh("git", "rev-parse", "HEAD", cwd=repo)
        pins = jload(os.path.join(repo, "scripts", "budget-store-pins.json"))
        pins["baseline"]["sha"] = base
        TB.write(os.path.join(repo, "scripts", "budget-store-pins.json"), json.dumps(pins, indent=2) + "\n")
        TB.write(os.path.join(repo, "scripts", "scan-mock-image.sh"), SCAN % {"py": sys.executable}, 0o755)
        TB.sh("git", "add", "-A", cwd=repo)
        TB.sh("git", "commit", "-q", "-m", "fixture", cwd=repo)
        cls.template = repo

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root, ignore_errors=True)

    def setUp(self):
        self.tmp = os.path.realpath(_tempfile.mkdtemp(prefix="rebuild-test."))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.n = 0
        patch = mock.patch.object(R, "load_base_config", lambda repo, plat: base_config(R.ARCH[plat]))
        patch.start()
        self.addCleanup(patch.stop)
        patch = mock.patch.object(R, "load_compiler", lambda repo, plat, doc: (
            compiler_stand_in(R.ARCH[plat])[0], doc["golang"]["platforms"][plat]["config"]))
        patch.start()
        self.addCleanup(patch.stop)
        # the pinned plugin path does not exist here; the stub runner reports the pinned digest for its architecture
        self.plugin_sha = None
        patch = mock.patch.object(R, "plugin_digest", lambda path: self.plugin_sha if path == BUILDX["path"] else None)
        patch.start()
        self.addCleanup(patch.stop)

    def scenario(self, plat, **over):
        arch = R.ARCH[plat]
        golang = DOC["golang"]
        sc = {"arch": arch, "tag": DOC["output_tag"], "final_id": "sha256:" + "f" * 64,
              "compiler_config": golang["platforms"][plat]["config"], "compiler_index": golang["index"],
              "compiler_repo": golang["repository"], "compiler_children": {R.ARCH[p]: e["child"] for p, e in golang["platforms"].items()}}
        sc.update(over)
        return sc

    def run_one(self, plat="linux/arm64", scenario=None, log_sha=None, mutate_repo=None, evidence=None, archive_dir=None, tweak=None,
                epoch=UTC, probe_kw=None, **archive_kw):
        self.n += 1
        arch = R.ARCH[plat]
        repo = os.path.join(self.tmp, "repo%d" % self.n)
        shutil.copytree(self.template, repo)
        if mutate_repo:
            mutate_repo(repo)
            TB.sh("git", "add", "-A", cwd=repo)
            TB.sh("git", "commit", "-q", "--allow-empty", "-m", "mutate", cwd=repo)
        stubs = os.path.join(self.tmp, "stubs%d" % self.n)
        os.makedirs(stubs)
        for tool in ("docker", "trivy"):
            TB.write(os.path.join(stubs, tool), DOCKER % {"py": sys.executable}, 0o755)
        arch_path = os.path.join(self.tmp, "fake%d.tar" % self.n)
        self.plugin_sha = BUILDX["sha256"][arch]
        sha = make_archive(arch_path, arch, epoch=epoch, **archive_kw)
        probe_path = os.path.join(self.tmp, "probe%d.tar" % self.n)
        make_probe(probe_path, arch, **dict({"epoch": epoch}, **(probe_kw or {})))
        sha = log_sha or sha
        log = "#9 0.5 /out/gosu: go1.27.5\n#9 0.5 \tpath\tgithub.com/tianon/gosu\n#9 0.6 %s  /out/gosu\n" % sha
        sd = os.path.join(self.tmp, "sock%d" % self.n)
        os.makedirs(sd)
        path = os.path.join(sd, "s")
        srv = socket.socket(socket.AF_UNIX)
        srv.bind(path)
        self.addCleanup(srv.close)
        sc = self.scenario(plat, archive=arch_path, probe=probe_path, build_log=log, endpoint="unix://" + path, final_id="sha256:" + LAST["config_sha256"])
        sc.update(scenario or {})
        TB.write(os.path.join(stubs, "scenario.json"), json.dumps(sc))
        wd = os.path.join(self.tmp, "wd%d" % self.n)
        os.makedirs(wd)
        env = {"PATH": stubs + ":" + TB.SYSBIN, "HOME": self.tmp, "TMPDIR": wd, "LANG": "C", "DOCKER_HOST": "unix://" + path}
        cfg = B.Config(repo=repo, pins_path=os.path.join(repo, "scripts", "budget-store-pins.json"), env=env, tmpdir=wd, machine=arch, out=io.StringIO())
        cfg.term, cfg.kill = 2.0, 1.0
        cfg.t.update({"pull": 20, "scan": 20, "git": 20, "tool": 20, "docker": 20, "manifest": 20})
        if tweak:
            tweak(cfg)
        ev = evidence or os.path.join(self.tmp, "ev%d" % self.n)
        ad = archive_dir or os.path.join(self.tmp, "ar%d" % self.n)
        rc = R.run_rebuild(cfg, plat, ev, ad)
        out = cfg.out.getvalue()
        calls = jlines(os.path.join(stubs, "calls.jsonl")) if os.path.exists(os.path.join(stubs, "calls.jsonl")) else []
        return type("Run", (), {"rc": rc, "out": out, "ev": ev, "ad": ad, "calls": calls, "repo": repo, "cfg": cfg, "wd": wd, "plat": plat, "stubs": stubs})

    def subs(self, r):
        return [(c["argv"][0] if c["argv"][0] not in ("image", "manifest", "context") else " ".join(c["argv"][:2])) for c in r.calls if c["tool"] == "docker"]

    def archive_file(self, r):
        return os.path.join(r.ad, "P2-T3-image-rebuild-r4-%s.tar" % r.plat.replace("/", "-"))

    def check(self, r, archive=True):
        return R.check_evidence(r.ev, r.repo, self.archive_file(r) if archive else None)


class LifecycleTests(Life):
    def test_a_faithful_native_build_on_each_platform_passes_with_the_exact_command_set(self):
        for plat in R.PLATFORMS:
            with self.subTest(plat):
                r = self.run_one(plat)
                self.assertEqual(r.rc, 0, r.out)
                self.assertEqual(self.check(r), (0, []))
                subs = self.subs(r)
                self.assertEqual(subs.count("build"), 1)
                self.assertEqual(subs.count("save"), 2, "the probe and the one export")
                self.assertEqual([c["kind"] for c in r.calls if c["tool"] == "scan-mock-image.sh"], ["scan-compiler", "scan-final"])
                for forbidden in R.FORBIDDEN_DOCKER:
                    if forbidden != "buildx":              # only the two fixed read-only queries below
                        self.assertNotIn(forbidden, subs)
                self.assertEqual([c["argv"] for c in r.calls if c["argv"][:1] == ["buildx"]],
                                 [["buildx", "version"], ["buildx", "inspect", "default"]])
                res = jload(os.path.join(r.ev, "RESULT.json"))
                self.assertEqual((res["scope"], res["database_created"], res["acceptance_eligible"], res["status"]),
                                 ("build-and-scan-only", False, False, "PASS"))
                self.assertIn("scope=build-and-scan-only database_created=false acceptance_eligible=false", r.out)
                build = [c for c in r.calls if c["argv"][:1] == ["build"]][0]["argv"]
                self.assertEqual(["docker"] + build, R.build_argv(DOC, plat, build[-1]))
                self.assertEqual([n for n in os.listdir(r.wd) if not n.startswith("budget-rebuild-buildx.")], [], "the private workdir is removed")
                self.assertEqual(os.stat(self.archive_file(r)).st_size > 0, True)

    def test_the_evidence_places_the_module_download_inside_the_one_build(self):
        r = self.run_one()
        self.assertIn("modules stage of the single build command", jload(os.path.join(r.ev, "build.json"))["source"]["module_fetch"])
        self.assertEqual(self.subs(r).count("build"), 1)

    def test_the_ordering_scan_compiler_then_build_then_export_then_scan_final_is_enforced(self):
        r = self.run_one()
        order = [c["name"] for c in jload(os.path.join(r.ev, "commands.json"))["commands"]]
        self.assertEqual([n for n in order if n in (R.STEP_COMPILER_SCAN, R.STEP_BUILD, R.STEP_SAVE, R.STEP_FINAL_SCAN)],
                         [R.STEP_COMPILER_SCAN, R.STEP_BUILD, R.STEP_SAVE, R.STEP_FINAL_SCAN])

    def test_a_failing_compiler_gate_prevents_the_build_and_is_exit_one(self):
        r = self.run_one(scenario={"scan_rc": {"scan-compiler": 1}})
        self.assertEqual(r.rc, 1, r.out)
        self.assertNotIn("build", self.subs(r))
        self.assertNotIn("save", self.subs(r))
        self.assertEqual(self.check(r, archive=False), (1, []))
        self.assertEqual(jload(os.path.join(r.ev, "RESULT.json"))["status"], "GATE-FAIL")
        self.assertEqual(os.listdir(r.ad), [], "no archive exists")

    def test_an_incomplete_compiler_scan_also_prevents_the_build(self):
        r = self.run_one(scenario={"scan_rc": {"scan-compiler": 2}})
        self.assertEqual(r.rc, 2, r.out)
        self.assertNotIn("build", self.subs(r))
        self.assertEqual(self.check(r, archive=False)[0], 2)

    def test_a_failing_final_gate_is_exit_one_with_everything_retained_and_selects_nothing(self):
        r = self.run_one(scenario={"scan_rc": {"scan-final": 1}})
        self.assertEqual(r.rc, 1, r.out)
        self.assertEqual(self.check(r), (1, []))
        res = jload(os.path.join(r.ev, "RESULT.json"))
        self.assertEqual((res["status"], res["acceptance_eligible"], res["database_created"]), ("GATE-FAIL", False, False))
        self.assertEqual(self.subs(r).count("build"), 1)
        self.assertNotIn("run", self.subs(r))
        disp = jload(os.path.join(r.repo, R.DISPOSITION))
        self.assertEqual((disp["status"], disp["image_index"], disp["fixture_creation_permitted"]), ("PENDING_OWNER_IMAGE_SELECTION", None, False))

    def test_an_incomplete_final_scan_is_exit_two(self):
        r = self.run_one(scenario={"scan_rc": {"scan-final": 2}})
        self.assertEqual(r.rc, 2, r.out)
        self.assertEqual(self.check(r)[0], 2)

    def test_a_failed_or_timed_out_build_is_never_retried_and_is_non_pass(self):
        r = self.run_one(scenario={"build_rc": 1})
        self.assertEqual(r.rc, 2, r.out)
        self.assertEqual(self.subs(r).count("build"), 1)
        self.assertEqual([c["name"] for c in jload(os.path.join(r.ev, "commands.json"))["commands"] if c["argv"][1:2] == ["save"]],
                         [R.STEP_PROBE], "no export after a failed build: only the earlier probe")
        self.assertEqual([c["kind"] for c in r.calls if c["tool"] == "scan-mock-image.sh"], ["scan-compiler"])
        self.assertEqual(self.check(r, archive=False)[0], 2)

        def quick(cfg):
            R.BUILD_TIMEOUT = 1
        old = R.BUILD_TIMEOUT
        self.addCleanup(setattr, R, "BUILD_TIMEOUT", old)
        r = self.run_one(scenario={"build_sleep": 30}, tweak=quick)
        self.assertEqual(r.rc, 2, r.out)
        self.assertEqual(self.subs(r).count("build"), 1, "a timeout is not retried")
        self.assertIn("timed out", r.out)
        self.assertEqual([c["kind"] for c in r.calls if c["tool"] == "scan-mock-image.sh"], ["scan-compiler"], "no final scan after an uncertain build")

    def test_a_failed_export_stops_before_the_final_scan(self):
        r = self.run_one(scenario={"save_rc": 1})
        self.assertEqual(r.rc, 2, r.out)
        self.assertEqual([c["kind"] for c in r.calls if c["tool"] == "scan-mock-image.sh"], ["scan-compiler"])

    def test_identity_failures_in_the_built_image_stop_before_the_final_scan(self):
        for name, kw in {
            "extra file": {"layer_members": [("usr/local/bin/gosu", fake_gosu("arm64"), 0o755, 0, 0, "file"), ("etc/x", b"x", 0o644, 0, 0, "file")]},
            "stripped binary": {"binary": fake_gosu("arm64", strip=True)},
            "changed entrypoint": {"mutate_cfg": lambda c: c["config"].__setitem__("Entrypoint", ["/bin/sh"])},
        }.items():
            with self.subTest(name):
                r = self.run_one(**kw)
                self.assertEqual(r.rc, 2, r.out)
                self.assertEqual([c["kind"] for c in r.calls if c["tool"] == "scan-mock-image.sh"], ["scan-compiler"], "a failed identity analysis cannot reach a pass")
                self.assertEqual(self.check(r)[0], 2)

    def test_a_scanned_image_that_is_not_the_archived_config_stops_before_the_final_scan(self):
        r = self.run_one(scenario={"final_id": "sha256:" + "f" * 64})
        self.assertEqual(r.rc, 2, r.out)
        self.assertIn("inspected and scanned image ID", r.out)
        self.assertEqual([c["kind"] for c in r.calls if c["tool"] == "scan-mock-image.sh"], ["scan-compiler"])

    def test_a_binary_that_differs_from_the_one_the_build_recorded_is_rejected(self):
        r = self.run_one(log_sha="0" * 64)
        self.assertEqual(r.rc, 2, r.out)
        self.assertIn("not the one the build recorded", r.out)

    def test_source_or_module_mismatches_stop_before_any_docker_command(self):
        def swap_source(repo):
            p = os.path.join(repo, R.PROVENANCE, "gosu-source.tar.gz")
            with open(p, "ab") as fh:
                fh.write(b"\0")

        def swap_input(repo):
            p = os.path.join(repo, R.INPUTS_FILE)
            d = json.loads(slurp(p))
            d["gosu"]["go_sum_sha256"] = "0" * 64
            TB.write(p, json.dumps(d, indent=2, sort_keys=True) + "\n")

        def swap_module(repo):
            p = os.path.join(repo, R.INPUTS_FILE)
            d = json.loads(slurp(p))
            d["gosu"]["modules"]["golang.org/x/sys"] = "v0.2.0"
            TB.write(p, json.dumps(d, indent=2, sort_keys=True) + "\n")

        def swap_compiler(repo):
            p = os.path.join(repo, R.INPUTS_FILE)
            d = json.loads(slurp(p))
            d["golang"]["index"] = "sha256:" + "1" * 64
            TB.write(p, json.dumps(d, indent=2, sort_keys=True) + "\n")
        for name, fn in {"source archive": swap_source, "go.sum pin": swap_input, "module version": swap_module, "compiler index": swap_compiler}.items():
            with self.subTest(name):
                r = self.run_one(mutate_repo=fn)
                self.assertEqual(r.rc, 2, r.out)
                self.assertEqual(r.calls, [], "nothing runs on mismatched inputs")

    def test_a_non_native_platform_is_refused_before_any_pull(self):
        r = self.run_one("linux/arm64", scenario={"arch": "amd64"})
        self.assertEqual(r.rc, 2, r.out)
        self.assertNotIn("pull", self.subs(r))
        self.assertNotIn("build", self.subs(r))

    def test_compiler_identity_mismatches_never_scan_or_build(self):
        other = "sha256:" + "9" * 64
        for name, over in {"wrong config": {"compiler_config": other}, "wrong child": {"compiler_children": {"arm64": other, "amd64": other}}}.items():
            with self.subTest(name):
                r = self.run_one(scenario=over)
                self.assertEqual(r.rc, 2, r.out)
                self.assertEqual([c for c in r.calls if c["tool"] == "scan-mock-image.sh"], [])
                self.assertNotIn("build", self.subs(r))

    def test_unsafe_destinations_are_refused_without_running_anything(self):
        base = os.path.join(self.tmp, "same")
        r = self.run_one(evidence=base, archive_dir=base)
        self.assertEqual(r.rc, 2, r.out)
        self.assertEqual(r.calls, [])
        inside = os.path.join(self.tmp, "outer")
        os.makedirs(inside, mode=0o700)
        r = self.run_one(evidence=inside, archive_dir=os.path.join(inside, "ar"))
        self.assertEqual(r.rc, 2, r.out)
        self.assertEqual(r.calls, [])
        inner = os.path.join(self.tmp, "repo%d" % (self.n + 1), "inside-the-checkout")
        r = self.run_one(evidence=inner, archive_dir=os.path.join(self.tmp, "arx"))
        self.assertEqual(r.rc, 2, r.out)
        self.assertEqual(r.calls, [])
        self.assertFalse(os.path.exists(inner))

    def test_the_command_allowlist_refuses_everything_else(self):
        r = self.run_one()
        Rb = R.make_lifecycle_class()
        life = Rb.__new__(Rb)
        life.doc, life.plat, life.archive_dir, life.ctx = DOC, "linux/arm64", self.tmp, os.path.join(self.tmp, "ctx")
        def refuse(name, argv):
            with self.assertRaises(B.StepFailure):
                life.refuse_unlisted(name, argv)
        for verb in ("run", "create", "start", "exec", "stop", "rm", "rmi", "kill", "cp", "commit", "push", "load", "login", "tag", "prune", "system", "container", "buildx"):
            with self.subTest(verb):
                refuse("x", ["docker", verb, "anything"])
        refuse("build-final", ["docker", "build", "--platform", "linux/arm64", "--privileged", life.ctx])
        for extra in (["--network", "host"], ["--secret", "id=x"], ["--cache-from", "type=registry,ref=x"], ["--output", "type=local,dest=/"], ["--push"]):
            with self.subTest(extra):
                refuse("build-final", R.build_argv(DOC, "linux/arm64", life.ctx) + extra)
        refuse("other-name", R.build_argv(DOC, "linux/arm64", life.ctx))
        refuse("export-archive", ["docker", "save", "--output", "/etc/passwd", DOC["output_tag"]])
        refuse("export-archive", ["docker", "save", "--output", life.archive_path(), "postgres:17"])
        for tool in ("sh", "python3", "go", "curl", "rm", "gitleaks"):
            refuse("x", [tool, "-c", "true"])
        life.refuse_unlisted("build-final", R.build_argv(DOC, "linux/arm64", life.ctx))
        life.refuse_unlisted("export-archive", ["docker", "save", "--output", life.archive_path(), DOC["output_tag"]])
        self.assertEqual(r.rc, 0)

    def test_the_generic_harness_permissions_are_not_widened(self):
        self.assertNotIn("build", B.SCAN_ONLY_DOCKER)
        self.assertNotIn(("build",), B.SCAN_ONLY_DOCKER)
        self.assertNotIn(("save",), B.SCAN_ONLY_DOCKER)
        self.assertIn("build", B.FORBIDDEN_DOCKER)
        self.assertIn("save", B.FORBIDDEN_DOCKER)
        self.assertEqual(tuple(sorted(B.SCAN_ONLY_TOOLS)), tuple(sorted(("git", "trivy", "uname", "docker", "scan-mock-image.sh"))))


class RetentionAndExportTests(Life):
    def setUp(self):
        super().setUp()
        self.r = self.run_one()
        self.assertEqual(self.r.rc, 0, self.r.out)

    def copy_ev(self):
        dst = os.path.join(self.tmp, "evcopy%d" % self.n)
        self.n += 1
        shutil.copytree(self.r.ev, dst)
        for d, _, fs in os.walk(dst):
            os.chmod(d, 0o700)
        return dst

    def check_copy(self, dst, archive=True):
        return R.check_evidence(dst, self.r.repo, self.archive_file(self.r) if archive else None)

    def reindex(self, dst):
        os.unlink(os.path.join(dst, "INDEX.json"))
        B.write_json(dst, "INDEX.json", B.build_index(dst, "reindexed"))

    def test_an_untouched_copy_verifies_and_every_single_alteration_invalidates_it(self):
        dst = self.copy_ev()
        self.assertEqual(self.check_copy(dst), (0, []))
        for rel in ("RESULT.json", "commands.json", "source.json", "tools.json", "inputs-observed.json", "compiler-observed.json", "final-observed.json",
                    "build.json", "image-gate-compiler.json", "image-gate-final.json", "build/build.log", "scan-compiler/trivy-report.json",
                    "scan-final/trivy-version.json", "scan-final/scan.log", "commands/01-source-head.log"):
            with self.subTest("altered " + rel):
                d2 = self.copy_ev()
                with open(os.path.join(d2, rel), "ab") as fh:
                    fh.write(b" ")
                self.assertEqual(self.check_copy(d2)[0], 2, rel)
            with self.subTest("removed " + rel):
                d2 = self.copy_ev()
                os.unlink(os.path.join(d2, rel))
                self.assertEqual(self.check_copy(d2)[0], 2, rel)
        with self.subTest("extra file"):
            d2 = self.copy_ev()
            TB.write(os.path.join(d2, "extra.json"), "{}")
            self.assertEqual(self.check_copy(d2)[0], 2)
        with self.subTest("index tampered"):
            d2 = self.copy_ev()
            idx = jload(os.path.join(d2, "INDEX.json"))
            idx["files"][0]["sha256"] = "0" * 64
            TB.write(os.path.join(d2, "INDEX.json"), json.dumps(idx))
            self.assertEqual(self.check_copy(d2)[0], 2)

    def test_the_archive_is_part_of_the_verdict(self):
        dst = self.copy_ev()
        self.assertEqual(self.check_copy(dst, archive=False)[0], 2, "a pass cannot be established without the archive")
        arc = self.archive_file(self.r)
        mod = os.path.join(self.tmp, "mod.tar")
        shutil.copy(arc, mod)
        with tarfile.open(mod) as t:
            off = next(m.offset_data for m in t if m.size > 20)
        with open(mod, "r+b") as fh:
            fh.seek(off + 12)
            byte = fh.read(1)
            fh.seek(off + 12)
            fh.write(bytes([byte[0] ^ 0xFF]))
        self.assertEqual(R.check_evidence(dst, self.r.repo, mod)[0], 2)
        other = os.path.join(self.tmp, "other.tar")
        make_archive(other, "arm64", binary=fake_gosu("arm64", extra=b"different"))
        code, problems = R.check_evidence(dst, self.r.repo, other)
        self.assertEqual(code, 2, problems)
        self.assertEqual(R.check_evidence(dst, self.r.repo, os.path.join(self.tmp, "absent.tar"))[0], 2)

    def test_an_archive_whose_content_or_config_differs_from_the_scanned_image_fails_the_downloaded_check(self):
        dst = self.copy_ev()
        self.assertEqual(self.check_copy(dst), (0, []))
        other_cfg = os.path.join(self.tmp, "other-cfg.tar")
        make_archive(other_cfg, "arm64", mutate_cfg=lambda c: c.__setitem__("created", "2000-01-01T00:00:00Z"))
        code, problems = R.check_evidence(dst, self.r.repo, other_cfg)
        self.assertEqual(code, 2, problems)
        self.assertTrue(any("scanned image ID" in x or "config_sha256" in x for x in problems), problems)
        swapped = os.path.join(self.tmp, "swapped.tar")
        n = len(base_config("arm64")["rootfs"]["diff_ids"])
        make_archive(swapped, "arm64", swap_layer={0: tar_bytes([("evil", b"x", 0o644, 0, 0, "file")])})
        self.assertEqual(R.check_evidence(dst, self.r.repo, swapped)[0], 2)

    def test_a_rewritten_verdict_cannot_turn_a_failing_gate_into_a_pass(self):
        r = self.run_one(scenario={"scan_rc": {"scan-final": 1}})
        self.assertEqual(r.rc, 1)
        dst = os.path.join(self.tmp, "forged")
        shutil.copytree(r.ev, dst)
        for d, _, _ in os.walk(dst):
            os.chmod(d, 0o700)
        res = jload(os.path.join(dst, "RESULT.json"))
        res["status"] = "PASS"
        os.unlink(os.path.join(dst, "RESULT.json"))
        B.write_json(dst, "RESULT.json", res)
        self.reindex(dst)
        code, problems = R.check_evidence(dst, r.repo, self.archive_file(r))
        self.assertEqual(code, 2, problems)
        gate = jload(os.path.join(dst, "image-gate-final.json"))
        gate["scanner_exit"] = 0
        os.unlink(os.path.join(dst, "image-gate-final.json"))
        B.write_json(dst, "image-gate-final.json", gate)
        self.reindex(dst)
        self.assertEqual(R.check_evidence(dst, r.repo, self.archive_file(r))[0], 2)

    def test_forged_scope_or_ledger_is_rejected(self):
        for name, edit in {
            "database created": lambda res: res.__setitem__("database_created", True),
            "acceptance eligible": lambda res: res.__setitem__("acceptance_eligible", True),
            "another scope": lambda res: res.__setitem__("scope", "acceptance"),
            "another platform": lambda res: res.__setitem__("platform", "linux/amd64"),
            "other inputs": lambda res: res.__setitem__("inputs_sha256", "0" * 64),
        }.items():
            with self.subTest(name):
                dst = self.copy_ev()
                res = jload(os.path.join(dst, "RESULT.json"))
                edit(res)
                os.unlink(os.path.join(dst, "RESULT.json"))
                B.write_json(dst, "RESULT.json", res)
                self.reindex(dst)
                self.assertEqual(self.check_copy(dst)[0], 2, name)
        for name, edit in {
            "a docker run": lambda cmds: cmds[3].update(argv=["docker", "run", "x"], name=cmds[3]["name"]),
            "a second build": lambda cmds: cmds.append(dict(cmds[-1], seq=len(cmds) + 1, name="build-again", argv=["docker", "build", "x"])),
            "a timed out step": lambda cmds: cmds[0].update(timed_out=True),
            "a failed step": lambda cmds: cmds[0].update(exit_code=1),
        }.items():
            with self.subTest(name):
                dst = self.copy_ev()
                led = jload(os.path.join(dst, "commands.json"))
                edit(led["commands"])
                os.unlink(os.path.join(dst, "commands.json"))
                B.write_json(dst, "commands.json", led)
                self.reindex(dst)
                self.assertEqual(self.check_copy(dst)[0], 2, name)

    def forge(self, rel, edit):
        """Copy the passing evidence, change one JSON record semantically, and RECOMPUTE INDEX so the bytes are consistent."""
        dst = self.copy_ev()
        doc = jload(os.path.join(dst, rel))
        edit(doc)
        os.unlink(os.path.join(dst, rel))
        B.write_json(dst, rel, doc)
        self.reindex(dst)
        return dst

    def test_semantic_ledger_forgeries_with_a_recomputed_index_are_rejected(self):
        def at(name):
            return lambda doc: next(c for c in doc["commands"] if c["name"] == name)
        build = at("build-final")
        forgeries = {
            "a privileged build option": lambda d: build(d)["argv"].insert(2, "--privileged"),
            "a host network build": lambda d: build(d)["argv"].insert(2, "--network=host"),
            "a build of another context": lambda d: build(d)["argv"].__setitem__(-1, "/tmp/elsewhere"),
            "a build of another platform": lambda d: build(d)["argv"].__setitem__(3, "linux/amd64"),
            "a mutable base reference": lambda d: build(d)["argv"].__setitem__(build(d)["argv"].index("--build-arg") + 1, "BASE_REF=postgres:17"),
            "a save to another tag": lambda d: at("export-archive")(d)["argv"].__setitem__(-1, "postgres:17"),
            "a save to another file name": lambda d: at("export-archive")(d)["argv"].__setitem__(-2, "/tmp/other.tar"),
            "the final scan of another image": lambda d: at("scan-final")(d)["argv"].__setitem__(1, "sha256:" + "9" * 64),
            "the compiler scan of another image": lambda d: at("scan-compiler")(d)["argv"].__setitem__(1, "sha256:" + "9" * 64),
            "a different scanner script": lambda d: at("scan-final")(d)["argv"].__setitem__(0, "/bin/true"),
            "an unapproved pull": lambda d: at("image-pull")(d)["argv"].__setitem__(-1, "docker.io/library/golang:latest"),
            "a different manifest": lambda d: at("image-manifest-child")(d)["argv"].__setitem__(-1, "docker.io/library/golang@sha256:" + "1" * 64),
            "a different baseline": lambda d: at("source-baseline")(d)["argv"].__setitem__(-2, "0" * 40),
            "an extra step": lambda d: d["commands"].insert(-1, dict(d["commands"][-1], seq=99, name="extra", argv=["git", "status"])),
            "a reordered pair": lambda d: d["commands"].__setitem__(slice(-2, None), [d["commands"][-1], d["commands"][-2]]),
            "a dropped step": lambda d: d["commands"].pop(3),
            "a repeated step": lambda d: d["commands"].append(dict(d["commands"][0], seq=len(d["commands"]) + 1)),
        }
        for name, edit in forgeries.items():
            with self.subTest(name):
                dst = self.forge("commands.json", edit)
                code, problems = self.check_copy(dst)
                self.assertEqual(code, 2, (name, problems))
        # renumbering after dropping or reordering does not hide it either
        def renumber_drop(d):
            d["commands"].pop(3)
            for i, c in enumerate(d["commands"], 1):
                c["seq"] = i
        self.assertEqual(self.check_copy(self.forge("commands.json", renumber_drop))[0], 2)

    def test_semantic_source_phase_and_identity_forgeries_are_rejected(self):
        forgeries = {
            ("source.json", "a dirty checkout"): lambda d: d.__setitem__("clean", False),
            ("source.json", "another head"): lambda d: d.__setitem__("head", "1" * 40),
            ("source.json", "another tree"): lambda d: d.__setitem__("tree", "2" * 40),
            ("source.json", "another baseline"): lambda d: d.__setitem__("baseline", "3" * 40),
            ("source.json", "a changed source file hash"): lambda d: d["files"].__setitem__("scripts/scan-mock-image.sh", "0" * 64),
            ("source.json", "a dropped source file"): lambda d: d["files"].pop("scripts/scan-mock-image.sh"),
            ("inputs-observed.json", "a shorter phase record"): lambda d: d["phases"].pop("final-scan"),
            ("inputs-observed.json", "an inflated phase budget"): lambda d: d["phases"]["build"].__setitem__("budget_seconds", 3600),
            ("inputs-observed.json", "a reversed phase order"): lambda d: (d["phases"]["compiler"].__setitem__("started_utc", "2999-01-01T00:00:00Z")),
            ("inputs-observed.json", "another output tag"): lambda d: d.__setitem__("output_tag", "postgres:17"),
            ("compiler-observed.json", "another compiler image id"): lambda d: d.__setitem__("image_id", "sha256:" + "8" * 64),
            ("final-observed.json", "another final image id"): lambda d: d.__setitem__("image_id", "sha256:" + "8" * 64),
        }
        for (rel, name), edit in forgeries.items():
            with self.subTest(name):
                dst = self.forge(rel, edit)
                self.assertEqual(self.check_copy(dst)[0], 2, name)

    def test_the_retained_command_logs_must_agree_with_the_recorded_identities(self):
        dst = self.copy_ev()
        led = jload(os.path.join(dst, "commands.json"))
        log = next(c["log"] for c in led["commands"] if c["name"] == "final-inspect")
        raw = slurp(os.path.join(dst, log), "rb").replace(b'"id": "sha256:', b'"id": "sha256:0')
        os.unlink(os.path.join(dst, log))
        TB.write(os.path.join(dst, log), raw.decode())
        led2 = jload(os.path.join(dst, "commands.json"))
        next(c for c in led2["commands"] if c["name"] == "final-inspect")["bytes"] = len(raw)
        os.unlink(os.path.join(dst, "commands.json"))
        B.write_json(dst, "commands.json", led2)
        self.reindex(dst)
        self.assertEqual(self.check_copy(dst)[0], 2)

    def test_a_secret_like_string_in_evidence_is_refused(self):
        dst = self.copy_ev()
        with open(os.path.join(dst, "build/build.log"), "ab") as fh:
            fh.write(("\nPOSTGRES_PASSWORD" + "=x\n").encode())
        self.reindex(dst)
        self.assertEqual(self.check_copy(dst)[0], 2)

    def test_the_export_wrapper_kind_is_accepted_only_when_complete(self):
        dst = self.copy_ev()
        files = {rel: os.path.join(dst, rel) for rel in jload(os.path.join(dst, "INDEX.json")) and [f["path"] for f in jload(os.path.join(dst, "INDEX.json"))["files"]] + ["INDEX.json"]}
        inv = [{"path": rel, "bytes": os.path.getsize(p), "sha256": hashlib.sha256(slurp(p, "rb")).hexdigest()} for rel, p in sorted(files.items())]
        man = {"schema": 2, "kind": "image-rebuild", "complete": True, "evidence_directory_present": True, "missing_expected": [], "withheld": [], "excluded": [],
               "secret_check": {"tool": "gitleaks", "version": "8.30.1", "status": "passed"}, "files": inv}
        TB.write(os.path.join(dst, "export-manifest.json"), json.dumps(man))
        self.assertEqual(self.check_copy(dst), (0, []))
        man["complete"] = False
        TB.write(os.path.join(dst, "export-manifest.json"), json.dumps(man))
        self.assertEqual(self.check_copy(dst)[0], 2)
        man.update(complete=True, kind="scan-only")
        TB.write(os.path.join(dst, "export-manifest.json"), json.dumps(man))
        self.assertEqual(self.check_copy(dst)[0], 2)


class CliTests(unittest.TestCase):
    def test_the_cli_requires_every_run_argument_and_runs_nothing_without_them(self):
        for argv in (["--run"], ["--run", "--platform", "linux/amd64"], ["--run", "--platform", "linux/386", "--evidence", "/x", "--archive-dir", "/y"],
                     ["--check", "--platform", "linux/amd64"], ["--check", "--archive", "x"]):
            with self.subTest(argv):
                with open(os.devnull, "w") as sink:
                    old = sys.stderr
                    sys.stderr = sink
                    try:
                        with self.assertRaises(SystemExit) as cm:
                            R.main(argv)
                    finally:
                        sys.stderr = old
                self.assertEqual(cm.exception.code, 2)

    def test_no_docker_is_ever_started_by_the_check_modes(self):
        # --check and --check-evidence never touch a tool: they must work with an empty PATH
        env = {"PATH": "/nonexistent", "HOME": "/nonexistent"}
        p = subprocess.run([sys.executable, "-I", os.path.join(REPO, "scripts", "budget-image-rebuild", "rebuild.py"), "--check"],
                           env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr.decode())


if __name__ == "__main__":
    unittest.main()


# ======================================================================================================
# The request validator, the workflow text and the exporter kind
# ======================================================================================================
def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(REPO, rel))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


V = _load("rebuild_request_validator", "scripts/validate-image-rebuild-request.py")
OLDV = _load("old_request_validator", "scripts/validate-image-evaluation-request.py")
EXP = _load("exporter_under_test", "scripts/export-budget-evidence.py")


class RequestValidatorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = os.path.realpath(_tempfile.mkdtemp(prefix="rebuild-req."))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.n = 0

    def git(self, repo, *a):
        return TB.sh("git", *a, cwd=repo)

    def commit(self, repo, name, text, msg):
        TB.write(os.path.join(repo, name), text)
        self.git(repo, "add", name)
        self.git(repo, "commit", "-q", "-m", msg)
        return self.git(repo, "rev-parse", "HEAD")

    def body(self, plan, src, mutate=None, inputs_sha=None):
        req = {"schema": 1, "id": V.REQUEST_ID, "task": "P2-T3", "revision": 4, "plan_commit": plan, "source_sha": src,
               "inputs_sha256": inputs_sha or DOC_SHA, "workflow": V.WORKFLOW, "platforms": list(V.PLATFORMS), "retries_permitted": False,
               "scope": "build-and-scan-only"}
        if mutate:
            mutate(req)
        return json.dumps(req)

    def repo_with_request(self, mutate=None, extra_file=None, inputs_sha=None, old_edit=False, plan_text="1\n"):
        self.n += 1
        repo = os.path.join(self.tmp, "r%d" % self.n)
        os.makedirs(repo)
        self.git(repo, "init", "-q")
        self.git(repo, "config", "user.email", "t@example.invalid")
        self.git(repo, "config", "user.name", "t")
        self.old = self.commit(repo, V.OLD_REQUEST, "{}\n", "old request")
        TB.write(os.path.join(repo, V.INPUTS), slurp(os.path.join(REPO, V.INPUTS)))
        self.git(repo, "add", V.INPUTS)
        plan = self.commit(repo, "a", plan_text, "plan")
        src = self.commit(repo, "a", "2\n", "source")
        if old_edit:
            src = self.commit(repo, V.OLD_REQUEST, "{\"x\":1}\n", "touch consumed request")
        TB.write(os.path.join(repo, V.REQUEST), self.body(plan, src, mutate, inputs_sha))
        self.git(repo, "add", V.REQUEST)
        if extra_file:
            TB.write(os.path.join(repo, extra_file), "x")
            self.git(repo, "add", extra_file)
        self.git(repo, "commit", "-q", "-m", "request")
        self.plan = plan
        return repo, self.git(repo, "rev-parse", "HEAD")

    def env(self, head, **kw):
        e = {"GITHUB_SHA": head, "GITHUB_RUN_ATTEMPT": "1", "GITHUB_REF": V.BRANCH, "GITHUB_RUN_NUMBER": "1", "GITHUB_EVENT_NAME": "push",
             "GITHUB_WORKFLOW_REF": "owner/repo/%s@%s" % (V.WORKFLOW, V.BRANCH)}
        e.update(kw)
        return e

    def check(self, plat="linux/amd64", machine=None, env=None, plan="default", **kw):
        repo, head = self.repo_with_request(**kw)
        machine = machine or ("x86_64" if plat == "linux/amd64" else "aarch64")
        return V.problems(self.env(head, **(env or {})), plat, repo=repo, machine=machine,
                          approved_plan=self.plan if plan == "default" else plan, old_commit=self.old)

    def test_the_shipped_constant_is_unset_so_every_request_is_refused_until_a_reviewed_commit_sets_it(self):
        self.assertIsNone(V.APPROVED_PLAN_COMMIT)
        repo, head = self.repo_with_request()
        found = V.problems(self.env(head), "linux/amd64", repo=repo, machine="x86_64", old_commit=self.old)   # the constant as shipped
        self.assertTrue(any("not set in this validator" in x for x in found), found)
        # the consumed Revision 3 constant is never reused for this revision
        self.assertNotEqual(V.APPROVED_PLAN_COMMIT, OLDV.APPROVED_PLAN_COMMIT)
        found = V.problems(self.env(head), "linux/amd64", repo=repo, machine="x86_64", approved_plan=OLDV.APPROVED_PLAN_COMMIT, old_commit=self.old)
        self.assertNotEqual(found, [])

    def test_placeholders_are_never_accepted(self):
        for ph in (None, "", "TBD", "0" * 40, "f" * 40, "a" * 40, "abc", "ab" * 20, "z" * 40, 123):
            with self.subTest(repr(ph)):
                self.assertNotEqual(self.check(plan=ph), [])

    def test_the_released_request_is_accepted_for_each_platform_on_its_native_runner(self):
        self.assertEqual(self.check("linux/amd64", plan="default", plan_text="plan one\nplan two\nplan three\n"), self.check("linux/amd64", plan_text="plan one\nplan two\nplan three\n"))
        # a real-looking plan commit is needed: the repository's own commits have at least four distinct hex digits
        for plat in V.PLATFORMS:
            self.assertEqual(self.check(plat), [], plat)

    def test_run_event_ref_workflow_and_native_runner_bindings(self):
        cases = {
            "rerun": {"GITHUB_RUN_ATTEMPT": "2"}, "second run": {"GITHUB_RUN_NUMBER": "2"}, "empty run": {"GITHUB_RUN_NUMBER": ""},
            "dispatch": {"GITHUB_EVENT_NAME": "workflow_dispatch"}, "pull request": {"GITHUB_EVENT_NAME": "pull_request"},
            "other ref": {"GITHUB_REF": "refs/heads/other"},
            "other workflow": {"GITHUB_WORKFLOW_REF": "o/r/.github/workflows/budget-image-evaluation.yml@" + V.BRANCH},
            "workflow on another ref": {"GITHUB_WORKFLOW_REF": "o/r/%s@refs/heads/other" % V.WORKFLOW},
            "no workflow ref": {"GITHUB_WORKFLOW_REF": ""},
        }
        for name, env in cases.items():
            with self.subTest(name):
                self.assertNotEqual(self.check(env=env), [], name)
        self.assertNotEqual(self.check("linux/arm64", machine="x86_64"), [])
        self.assertNotEqual(self.check("linux/amd64", machine="aarch64"), [])
        self.assertNotEqual(self.check("linux/386"), [])

    def test_an_altered_request_input_hash_or_extra_change_is_refused(self):
        bad = {
            "other id": lambda r: r.update(id="P2-T3-image-evaluation"), "other revision": lambda r: r.update(revision=3),
            "other scope": lambda r: r.update(scope="scan-only"), "retries": lambda r: r.update(retries_permitted=True),
            "one platform": lambda r: r.update(platforms=["linux/amd64"]), "third platform": lambda r: r.update(platforms=["linux/amd64", "linux/arm64", "linux/386"]),
            "reordered platforms": lambda r: r.update(platforms=["linux/arm64", "linux/amd64"]), "other workflow": lambda r: r.update(workflow=".github/workflows/ci.yml"),
            "extra key": lambda r: r.update(extra=1), "missing key": lambda r: r.pop("scope"), "bad source": lambda r: r.update(source_sha="abc"),
            "unrelated source": lambda r: r.update(source_sha="1" * 40), "unrelated plan": lambda r: r.update(plan_commit="2" * 40),
            "bad input hash format": lambda r: r.update(inputs_sha256="x"),
        }
        for name, fn in bad.items():
            with self.subTest(name):
                self.assertNotEqual(self.check(mutate=fn), [], name)
        self.assertTrue(any("input manifest hash" in x for x in self.check(inputs_sha="0" * 64)))
        self.assertTrue(any("only" in x and "may change" in x for x in self.check(extra_file="sneaky.sh")))

    def test_a_second_deleted_recreated_replayed_or_merged_request_is_refused(self):
        repo, head1 = self.repo_with_request()
        ok = lambda head: V.problems(self.env(head), "linux/amd64", repo=repo, machine="x86_64", approved_plan=self.plan, old_commit=self.old)
        self.assertEqual(ok(head1), [])
        TB.write(os.path.join(repo, V.REQUEST), self.body(self.plan, head1))
        self.git(repo, "add", V.REQUEST)
        self.git(repo, "commit", "-q", "-m", "second")
        head2 = self.git(repo, "rev-parse", "HEAD")
        self.assertTrue(any("changed by 1 other commit" in x for x in ok(head2)), ok(head2))
        self.git(repo, "rm", "-q", V.REQUEST)
        self.git(repo, "commit", "-q", "-m", "delete")
        gone = self.git(repo, "rev-parse", "HEAD")
        TB.write(os.path.join(repo, V.REQUEST), self.body(self.plan, gone))
        self.git(repo, "add", V.REQUEST)
        self.git(repo, "commit", "-q", "-m", "recreate")
        head4 = self.git(repo, "rev-parse", "HEAD")
        self.assertTrue(any("other commit" in x for x in ok(head4)), ok(head4))
        # a replay onto another base and a merge commit are refused
        repo2, h = self.repo_with_request()
        src = self.git(repo2, "rev-parse", "HEAD~1")
        self.git(repo2, "reset", "-q", "--hard", src)
        self.commit(repo2, "other", "x\n", "unrelated")
        TB.write(os.path.join(repo2, V.REQUEST), self.body(self.plan, src))
        self.git(repo2, "add", V.REQUEST)
        self.git(repo2, "commit", "-q", "-m", "replayed")
        replay = self.git(repo2, "rev-parse", "HEAD")
        found = V.problems(self.env(replay), "linux/amd64", repo=repo2, machine="x86_64", approved_plan=self.plan, old_commit=self.old)
        self.assertTrue(any("single parent must be the request source" in x for x in found), found)
        self.git(repo2, "checkout", "-q", "-b", "side", src)
        self.commit(repo2, "side", "s\n", "side")
        self.git(repo2, "checkout", "-q", "-")
        self.git(repo2, "merge", "-q", "--no-ff", "-m", "merge", "side")
        merged = self.git(repo2, "rev-parse", "HEAD")
        self.assertNotEqual(V.problems(self.env(merged), "linux/amd64", repo=repo2, machine="x86_64", approved_plan=self.plan, old_commit=self.old), [])

    def test_the_checkout_and_the_consumed_request_history_are_bound(self):
        self.assertTrue(any("triggering commit" in x for x in self.check(env={"GITHUB_SHA": "0" * 40})))
        self.assertTrue(any("Revision 3 request history" in x for x in self.check(old_edit=True)))
        repo, head = self.repo_with_request()
        os.unlink(os.path.join(repo, V.REQUEST))
        self.assertTrue(any("cannot be read" in x for x in V.problems(self.env(head), "linux/amd64", repo=repo, machine="x86_64", approved_plan=self.plan, old_commit=self.old)))

    def test_the_real_repository_has_no_request_and_the_old_request_is_still_consumed(self):
        self.assertFalse(os.path.exists(os.path.join(REPO, V.REQUEST)), "no Revision 4 request exists at this commit")
        self.assertEqual(TB.sh("git", "log", "--full-history", "--no-merges", "--format=%H", "--", V.OLD_REQUEST, cwd=REPO), V.OLD_REQUEST_COMMIT)
        self.assertEqual(TB.sh("git", "log", "--full-history", "--no-merges", "--format=%H", "--", V.REQUEST, cwd=REPO), "")
        found = V.problems(dict(os.environ, GITHUB_EVENT_NAME="push", GITHUB_RUN_NUMBER="1", GITHUB_RUN_ATTEMPT="1", GITHUB_REF=V.BRANCH), "linux/arm64", repo=REPO, machine="arm64")
        self.assertNotEqual(found, [])
        self.assertEqual(OLDV.APPROVED_PLAN_COMMIT, "2c31369881a865a7de0601010c628514eb24c265", "the consumed validator is unchanged")


class WorkflowControlTests(unittest.TestCase):
    W = slurp(os.path.join(REPO, ".github", "workflows", "budget-image-rebuild-r4.yml"))
    CODE = "\n".join(l for l in W.splitlines() if not l.lstrip().startswith("#"))

    def test_the_trigger_permissions_and_secrets_are_minimal(self):
        w = self.W
        self.assertIn("on:\n  push:\n    branches: [phase-2/budget-accounting]\n    paths:\n      - agents/runs/P2-T3/image-rebuild-r4-request.json\n", w)
        for forbidden in ("pull_request", "workflow_dispatch", "schedule:", "workflow_run", "repository_dispatch"):
            self.assertNotIn(forbidden, self.CODE)
        self.assertIn("permissions:\n  contents: read\n", w)
        self.assertEqual(w.count("permissions:"), 1)
        for forbidden in ("secrets.", "continue-on-error", "id-token", "packages:", "docker login", "docker push", "registry", "ghcr.io"):
            self.assertNotIn(forbidden, self.CODE)

    def test_exactly_two_native_jobs_two_at_a_time_with_the_plans_time_bounds(self):
        w = self.W
        self.assertIn("fail-fast: false", w)
        self.assertIn("max-parallel: 2", w)
        self.assertIn("    timeout-minutes: 30\n", w)
        rows = re.findall(r"- \{platform: (linux/\w+), runner: ([\w.-]+), trivy_asset: ([\w-]+), trivy_sha256: ([0-9a-f]{64}), gitleaks_asset: (\w+)\}", w)
        self.assertEqual(rows, [("linux/amd64", "ubuntu-24.04", "Linux-64bit", "bc0fc726e017b8927a62b2d3531d7a84ee01769daf5c99ed866dced54089fdbf", "linux_x64"),
                                ("linux/arm64", "ubuntu-24.04-arm", "Linux-ARM64", "ab9d51f86e6a5fb936f605faff6b593ac51bc378fff4d3e8b9d58358b9c367c3", "linux_arm64")])
        for tag in ("linux/386", "ubuntu-latest", "qemu", "binfmt", "emulat", "buildx", "setup-buildx", "docker/"):
            self.assertNotIn(tag, self.CODE)
        steps_total = sum(int(x) for x in re.findall(r"timeout-minutes: (\d+)", w[w.index("    steps:"):]))
        self.assertLessEqual(steps_total, 28 + 2 + 5, "the per-step bounds are the harness build step plus the two uploads")
        self.assertEqual(R.base().SCAN_DEADLINE_SECONDS, 480)
        self.assertEqual(DOC["limits"]["job_deadline_seconds"], 30 * 60)

    def test_actions_are_pinned_and_validation_precedes_every_install_pull_build_and_scan(self):
        for uses in re.findall(r"uses: (\S+)", self.W):
            self.assertRegex(uses, r"^actions/[a-z-]+@[0-9a-f]{40}$", uses)
        existing = slurp(os.path.join(REPO, ".github", "workflows", "budget-image-evaluation.yml"))
        for uses in re.findall(r"uses: (actions/\S+@[0-9a-f]{40} # \S+)", self.W):
            self.assertIn(uses, existing, "only actions already reviewed at the same full SHA are reused")
        self.assertIn("actions/upload-artifact@cf430e030ddbb5b0abf93d22962f4752f3646cd9 # v7.0.2", self.W)
        order = [self.W.index("- name: " + n) for n in ("Validate the one-time request", "Check the pinned inputs offline", "Install Trivy and gitleaks", "Build and scan on the native platform")]
        self.assertEqual(order, sorted(order))
        self.assertIn("persist-credentials: false", self.W)
        self.assertIn("python3 -I scripts/validate-image-rebuild-request.py --platform", self.W)

    def test_the_job_can_only_build_and_scan_and_never_starts_a_container_or_database(self):
        for forbidden in ("docker run", "docker create", "docker exec", "docker start", "docker compose", "psql", "go test", "sudo", "--privileged", "docker.sock", "postgres:"):
            self.assertNotIn(forbidden, self.CODE)
        self.assertEqual(len(re.findall(r"rebuild\.py --run", self.CODE)), 1)
        self.assertEqual(len(re.findall(r"--run", self.CODE)), 1, "the harness is the only thing that builds, once")

    def test_verification_and_the_secret_check_precede_every_upload_and_the_archive_needs_explicit_eligibility(self):
        w = self.W
        names = ("Re-derive the evidence and the archive", "Export evidence", "Show the complete retained output", "Verify the export layout",
                 "Decide archive publication", "Upload evidence", "Upload the native archive", "Require the archive of a passing run")
        order = [w.index("- name: " + n) for n in names]
        self.assertEqual(order, sorted(order), "required verification and the eligibility decision come BEFORE any upload")
        steps = {n: w[o:(order[k + 1] if k + 1 < len(order) else len(w))] for k, (n, o) in enumerate(zip(names, order))}
        self.assertIn("--kind image-rebuild", steps["Export evidence"])
        self.assertIn('--gitleaks "${RUNNER_TEMP}/gitleaks"', steps["Export evidence"])
        self.assertIn("id: export", steps["Export evidence"])
        self.assertIn("id: rederive", steps["Re-derive the evidence and the archive"])
        self.assertIn("--archive-eligible", steps["Decide archive publication"])
        self.assertIn("--github-output", steps["Decide archive publication"])
        self.assertIn("id: eligible", steps["Decide archive publication"])
        up = steps["Upload evidence"]
        self.assertIn("path: ${{ runner.temp }}/rebuild-export\n", up)
        self.assertIn("retention-days: 7", up)
        self.assertIn("if-no-files-found: error", up)
        arc = steps["Upload the native archive"]
        self.assertIn("steps.eligible.outputs.eligible == 'true'", arc, "publication depends on explicit eligibility, not on log export alone")
        self.assertIn("path: ${{ steps.eligible.outputs.path }}\n", arc, "only the exact cleared file is uploaded, never a directory")
        self.assertNotIn("rebuild-archive\n", arc.split("path:")[1].split("\n")[0])
        self.assertIn("retention-days: 7", arc)
        self.assertIn("if-no-files-found: error", arc)
        self.assertIn("name: image-rebuild-archive-", arc)
        self.assertIn("name: image-rebuild-evidence-", up)
        for step in ("Re-derive the evidence and the archive", "Export evidence", "Show the complete retained output", "Verify the export layout",
                     "Decide archive publication", "Upload evidence"):
            self.assertRegex(w, r"- name: %s\n(        id: \w+\n)?        if: \$\{\{ always\(\)" % re.escape(step))
        self.assertEqual(w.count("retention-days:"), 2)
        self.assertNotIn("retention-days: 30", w)

    def test_no_condition_uses_hashfiles_on_the_runner_temp_directory(self):
        # hashFiles only searches GITHUB_WORKSPACE, so a runner.temp pattern never matches and a gated upload silently skips.
        self.assertNotIn("hashFiles", self.CODE)
        self.assertNotIn("rebuild-archive/*.tar", self.CODE)

    def test_a_passing_rederivation_with_an_uncleared_archive_is_a_workflow_failure_not_a_silent_skip(self):
        w = self.W
        step = w[w.index("- name: Require the archive of a passing run"):]
        self.assertIn("steps.rederive.outcome == 'success'", step)
        self.assertIn("steps.eligible.outputs.eligible != 'true'", step)
        self.assertIn("steps.export.outcome != 'success'", step)
        self.assertIn("exit 1", step)
        self.assertNotIn("continue-on-error", w)

    def test_the_rebuild_suite_runs_in_ordinary_ci_after_gitleaks_and_before_the_image_gate(self):
        ci = slurp(os.path.join(REPO, ".github", "workflows", "ci.yml"))
        job = ci[ci.index("  budget-store:\n"):]
        names = ("Install gitleaks (checksum-verified)", "Offline harness controls", "Offline rebuild-tooling controls",
                 "Validate pins and tool identities", "Complete database matrix")
        order = [job.index("- name: " + n) for n in names]
        self.assertEqual(order, sorted(order))
        step = job[order[2]:order[3]]
        self.assertIn("python3 -B -I -m unittest discover -s scripts/tests -p 'test_image_rebuild.py' -v", step)
        self.assertNotIn("if:", step, "it runs whenever the job reaches it; the later image gate cannot skip it")
        self.assertIn("timeout-minutes: 5", step)
        for forbidden in ("rebuild.py --run", "docker build", "docker save", "budget-image-rebuild-r4", "image-rebuild-r4-request"):
            self.assertNotIn(forbidden, step)
        self.assertFalse(os.path.exists(os.path.join(REPO, V.REQUEST)))
        total = sum(int(x) for x in re.findall(r"timeout-minutes: (\d+)", job[job.index("    steps:"):]))
        self.assertLessEqual(total, 17)

    def test_the_consumed_evaluation_workflow_and_validator_are_unchanged(self):
        for path in (".github/workflows/budget-image-evaluation.yml", "scripts/validate-image-evaluation-request.py"):
            self.assertEqual(TB.sh("git", "diff", "--name-only", UnchangedPathsTests.BASE, "HEAD", "--", path, cwd=REPO), "", path)


class ArchiveEligibilityTests(Life):
    """The publication decision is independent of whether the logs could be exported, and is behavioral, not textual."""

    def decide(self, r, ad=None):
        return R.archive_eligibility(r.ev, ad or r.ad, r.repo)

    def test_only_a_complete_passing_run_with_the_one_exact_file_is_eligible(self):
        r = self.run_one()
        self.assertEqual(r.rc, 0, r.out)
        ok, path, problems = self.decide(r)
        self.assertEqual((ok, problems), (True, []))
        self.assertEqual(path, os.path.abspath(self.archive_file(r)))
        out = os.path.join(self.tmp, "gh-output")
        with open(os.devnull, "w") as sink:
            R.run_archive_eligible(r.ev, r.ad, out, sink)  # the real repo is not the temp repo: it must stay ineligible there
        self.assertIn("eligible=false", slurp(out))

    def test_failed_new_layer_analysis_never_publishes_even_though_the_log_export_succeeds(self):
        r = self.run_one(binary=fake_gosu("arm64", extra=b"tampered"), log_sha="0" * 64)
        self.assertNotEqual(r.rc, 0, r.out)
        self.assertTrue(os.path.exists(self.archive_file(r)), "the failed analysis leaves the archive in place")
        ok, path, problems = self.decide(r)
        self.assertEqual((ok, path), (False, None), problems)
        # the safe failure logs still export completely; that success must not make the archive publishable
        dest = os.path.join(self.tmp, "failed-export")
        gl = shutil.which("gitleaks")
        self.assertIsNotNone(gl, "the pinned gitleaks must be on PATH")
        m = EXP.export("image-rebuild", r.ev, dest, "failed", gl)
        self.assertEqual((m["complete"], m["secret_check"]["status"]), (True, "passed"), m)
        res = jload(os.path.join(dest, "RESULT.json"))
        self.assertEqual(res["status"], "INCOMPLETE")
        self.assertTrue(any("identity analysis" in x for x in res["failures"]), res["failures"])
        self.assertNotEqual(jload(os.path.join(dest, "final-observed.json"))["analysis_problems"], [])
        self.assertEqual(R.archive_eligibility(dest, r.ad, r.repo)[:2], (False, None))
        self.assertEqual(self.decide(r)[:2], (False, None))

    def test_an_extra_unreferenced_payload_or_second_file_makes_the_archive_ineligible(self):
        r = self.run_one()
        extra = os.path.join(self.tmp, "ar-extra")
        shutil.copytree(r.ad, extra)
        TB.write(os.path.join(extra, "second.tar"), "x")
        self.assertFalse(self.decide(r, extra)[0])
        r2 = self.run_one(extra_members=[("stray/payload.bin", b"synthetic bytes")])
        self.assertFalse(self.decide(r2)[0])

    def test_a_partial_save_a_link_or_a_missing_archive_is_ineligible(self):
        r = self.run_one()
        arc = self.archive_file(r)
        raw = slurp(arc, "rb")
        with open(arc, "wb") as fh:
            fh.write(raw[: len(raw) // 2])
        self.assertFalse(self.decide(r)[0])
        os.unlink(arc)
        self.assertFalse(self.decide(r)[0])
        os.symlink("/etc/hosts", arc)
        self.assertFalse(self.decide(r)[0])
        self.assertFalse(self.decide(r, os.path.join(self.tmp, "nonexistent"))[0])

    def test_a_forged_but_reindexed_record_is_ineligible(self):
        r = self.run_one()
        dst = os.path.join(self.tmp, "forged-ev")
        shutil.copytree(r.ev, dst)
        doc = jload(os.path.join(dst, "commands.json"))
        next(c for c in doc["commands"] if c["name"] == "build-final")["argv"].insert(2, "--privileged")
        os.unlink(os.path.join(dst, "commands.json"))
        B.write_json(dst, "commands.json", doc)
        idx = {k: v for k, v in jload(os.path.join(dst, "INDEX.json")).items()}
        os.unlink(os.path.join(dst, "INDEX.json"))
        names = sorted(f for f in os.listdir(dst))
        B.write_json(dst, "INDEX.json", B.build_index(dst, names) if hasattr(B, "build_index") else idx)
        ok, _, problems = R.archive_eligibility(dst, r.ad, r.repo)
        self.assertFalse(ok)
        self.assertTrue(any("privileged" in x or "approved command" in x for x in problems), problems)


class ArchiveClearanceTests(Life):
    """r9-1: each bypass must stay private through the live lifecycle AND the reindexed downloaded checker."""

    def test_the_live_lifecycle_never_clears_an_archive_with_unverified_bytes(self):
        for name, fmt, kw in archive_bypasses():
            with self.subTest(name):
                r = self.run_one(fmt=fmt, **kw)
                self.assertEqual(r.rc, 2, r.out)
                self.assertEqual(R.archive_eligibility(r.ev, r.ad, r.repo)[:2], (False, None))
                self.assertEqual([c["kind"] for c in r.calls if c["tool"] == "scan-mock-image.sh"], ["scan-compiler"])

    def test_a_reindexed_record_cannot_clear_a_substituted_archive(self):
        r = self.run_one()
        self.assertEqual(r.rc, 0, r.out)
        for name, fmt, kw in archive_bypasses():
            with self.subTest(name):
                arc = self.archive_file(r)
                original = slurp(arc, "rb")
                ev = os.path.join(self.tmp, "sub%d" % self.n)
                self.n += 1
                shutil.copytree(r.ev, ev)
                for d, _, _ in os.walk(ev):
                    os.chmod(d, 0o700)
                make_archive(arc, "arm64", fmt=fmt, **kw)
                raw = slurp(arc, "rb")
                final = jload(os.path.join(ev, "final-observed.json"))
                final.update(archive_sha256=hashlib.sha256(raw).hexdigest(), archive_bytes=len(raw))
                os.unlink(os.path.join(ev, "final-observed.json"))
                B.write_json(ev, "final-observed.json", final)
                os.unlink(os.path.join(ev, "INDEX.json"))
                B.write_json(ev, "INDEX.json", B.build_index(ev, "reindexed"))
                code, problems = R.check_evidence(ev, r.repo, arc)
                self.assertEqual(code, 2, problems)
                self.assertTrue(any(x.startswith("archive: ") for x in problems), problems)
                self.assertFalse(R.archive_eligibility(ev, r.ad, r.repo)[0])
                with open(arc, "wb") as fh:
                    fh.write(original)


def new_layer_defects():
    """(name, layer tar): each is a new layer whose own hashes and config can be made fully self-consistent."""
    gosu = fake_gosu("arm64")
    f = lambda name: (name, gosu, 0o755, 0, 0, "file")
    d = lambda name, mode=0o755, uid=0, gid=0: (name, b"", mode, uid, gid, "dir")
    dirs = [d("usr/"), d("usr/local/"), d("usr/local/bin/")]
    good = dirs + [f("usr/local/bin/gosu")]
    cases = {"file " + n: dirs + [f(n)] for n in (
        "../../usr/local/bin/gosu", "/usr/local/bin/gosu", "usr/../usr/local/bin/gosu", "usr/local/./bin/gosu",
        "usr//local/bin/gosu", "././usr/local/bin/gosu", "./../usr/local/bin/gosu", ".usr/local/bin/gosu")}
    cases.update({"directory " + n: [d(n), f("usr/local/bin/gosu")] for n in ("/usr/", "../usr/", "usr//", ".//usr/")})
    cases.update({
        "directory owner changed": [d("usr/", uid=42)] + good[1:],
        "directory group changed": [d("usr/", gid=42)] + good[1:],
        "directory mode opened": [d("usr/", 0o777)] + good[1:],
        "directory setgid": [d("usr/local/", 0o2755), f("usr/local/bin/gosu")],
        "directory sticky": [d("usr/local/bin/", 0o1755), f("usr/local/bin/gosu")],
        "directory listed twice": [d("usr/"), d("./usr/")] + good[1:],
    })
    out = [(n, tar_bytes(members)) for n, members in cases.items()]
    out.append(("directory mtime changed", patch_header(tar_bytes(good), "usr/local/bin", 136, b"00000000001\0")))
    return out


class NewLayerTests(Life):
    """r10-2: nothing is normalized away and parent directories may not differ from the verified base."""

    def test_the_supported_spellings_and_unchanged_directories_pass(self):
        for prefix in ("", "./"):
            with self.subTest(prefix):
                layer = tar_bytes([(prefix + n + "/", b"", 0o755, 0, 0, "dir") for n in R.NEW_LAYER_DIRS]
                                  + [(prefix + "usr/local/bin/gosu", fake_gosu("arm64"), 0o755, 0, 0, "file")])
                r = self.run_one(layer_tar=layer)
                self.assertEqual(r.rc, 0, r.out)
                self.assertEqual(self.check(r), (0, []))

    def test_the_live_lifecycle_rejects_each_defect(self):
        for name, layer in new_layer_defects():
            with self.subTest(name):
                r = self.run_one(layer_tar=layer)
                self.assertEqual(r.rc, 2, r.out)
                self.assertIn("the new layer", r.out)
                self.assertEqual(R.archive_eligibility(r.ev, r.ad, r.repo)[:2], (False, None))
                self.assertEqual([c["kind"] for c in r.calls if c["tool"] == "scan-mock-image.sh"], ["scan-compiler"])

    def test_the_checker_and_eligibility_reject_fully_self_consistent_evidence_for_each_defect(self):
        # Evidence is produced with the layer check stubbed out, so every hash, ID, log and index agrees; the real checker
        # must then reject it for the layer alone.
        permissive = lambda fh, arch, sums, base_dirs=None, window=None: ([], fake_gosu(arch))
        for name, layer in new_layer_defects():
            with self.subTest(name):
                with mock.patch.object(R, "new_layer_problems", permissive):
                    r = self.run_one(layer_tar=layer)
                    self.assertEqual(r.rc, 0, r.out)
                    self.assertEqual(self.check(r), (0, []))
                    self.assertTrue(R.archive_eligibility(r.ev, r.ad, r.repo)[0])
                code, problems = self.check(r)
                self.assertEqual(code, 2, problems)
                self.assertTrue(any(x.startswith("archive: the new layer") for x in problems), problems)
                follow_on = ("the supplied archive's binary_sha256 differs from the recorded evidence",   # no accepted gosu, so
                             "the binary in the archive is not the one the build log recorded")           # no binary to compare
                self.assertEqual([x for x in problems if not x.startswith("archive: the new layer") and x not in follow_on], [])
                self.assertFalse(R.archive_eligibility(r.ev, r.ad, r.repo)[0])

    def test_base_directory_metadata_follows_layer_semantics_and_proves_nothing_it_cannot(self):
        reg = lambda n: (n, b"", 0o644, 0, 0, "file")
        dirs = [(n + "/", b"", 0o755, 0, 0, "dir") for n in R.NEW_LAYER_DIRS]

        def derive(*layers):
            return sorted(R.base_directory_metadata(io.BytesIO(x) for x in layers))
        base = tar_bytes(dirs)
        everything = list(R.NEW_LAYER_DIRS)
        self.assertEqual(derive(base), everything)
        self.assertEqual(derive(tar_bytes_gz(base)), everything)
        self.assertEqual(derive(base, tar_bytes([reg("usr/local/.wh.bin")])), everything[:2])
        self.assertEqual(derive(base, tar_bytes([reg(".wh.usr")])), [])
        self.assertEqual(derive(base, tar_bytes([reg("usr/.wh..wh..opq")])), everything[:1])
        self.assertEqual(derive(base, tar_bytes([reg("usr/local/.wh..wh..opq")] + dirs[2:])), everything)
        self.assertEqual(derive(base, tar_bytes([("usr/local", b"", 0o777, 0, 0, "sym")])), everything[:1])
        later = R.base_directory_metadata(io.BytesIO(x) for x in (base, tar_bytes([("usr/", b"", 0o700, 5, 6, "dir")])))
        self.assertEqual((later["usr"]["mode"], later["usr"]["uid"], later["usr"]["gid"]), (0o700, 5, 6))
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as t:
            ti = tarfile.TarInfo("usr")
            ti.type, ti.pax_headers = tarfile.DIRTYPE, {"SCHILY.xattr.user.x": "y"}
            t.addfile(ti)
        self.assertEqual(derive(base, buf.getvalue()), everything[1:])


FIXED_UTC, FIXED = "2030-01-01T00:00:00Z", 1893456000       # one instant for every record, so S == E == FIXED


def dir_layer(changed, mtime, mode=0o755, uid=0, extra_pax=None, arch="arm64"):
    """The supported new layer with one directory's mtime (an int header value, or a PAX string) and metadata changed."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.PAX_FORMAT) as t:
        for name in R.NEW_LAYER_DIRS:
            ti = tarfile.TarInfo(name + "/")
            ti.type, ti.mode = tarfile.DIRTYPE, 0o755
            if name == changed:
                ti.mode, ti.uid = mode, uid
                ti.mtime = int(float(mtime))
                if isinstance(mtime, str):
                    ti.pax_headers = {"mtime": mtime}
                ti.pax_headers = dict(ti.pax_headers, **(extra_pax or {}))
            t.addfile(ti)
        data = fake_gosu(arch)
        ti = tarfile.TarInfo("usr/local/bin/gosu")
        ti.mode, ti.size = 0o755, len(data)
        t.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


class DirectoryMtimeTests(Life):
    """Amendment 1: a parent directory may keep the base mtime or carry one inside the successful build window."""

    BASE_DIRS = {n: {"mode": 0o755, "uid": 0, "gid": 0, "mtime": 0} for n in ("usr", "usr/local", "usr/local/bin")}

    def problems(self, layer, window=(1000, 1010)):
        return R.new_layer_problems(io.BytesIO(layer), "arm64", SUMS, self.BASE_DIRS, window)[0]

    def test_the_window_boundaries_are_exact(self):
        for name in R.NEW_LAYER_DIRS:
            for mtime in (0, 1000, "1000", "1000.000000001", 1010, "1010.999999999"):
                with self.subTest("allowed", name=name, mtime=mtime):
                    self.assertEqual(self.problems(dir_layer(name, mtime)), [])
            for mtime in (1, 999, "999.999999999", 1011, "1011", "1011.000000000", 10 ** 9, "0.000000001"):
                with self.subTest("refused", name=name, mtime=mtime):
                    self.assertTrue(any("do not allow" in x for x in self.problems(dir_layer(name, mtime))))
        with self.subTest("without a window only the base mtime passes"):
            self.assertEqual(self.problems(dir_layer("usr", 0), None), [])
            self.assertNotEqual(self.problems(dir_layer("usr", 1000), None), [])

    def test_an_allowed_mtime_excuses_no_other_change(self):
        for label, kw in {"mode": {"mode": 0o775}, "setgid": {"mode": 0o2755}, "owner": {"uid": 42},
                          "atime": {"extra_pax": {"atime": "1000"}}, "ctime": {"extra_pax": {"ctime": "1000"}},
                          "xattr": {"extra_pax": {"SCHILY.xattr.user.x": "y"}}}.items():
            with self.subTest(label):
                self.assertNotEqual(self.problems(dir_layer("usr/local/bin", 1005, **kw)), [])
        unproved = {k: v for k, v in self.BASE_DIRS.items() if k != "usr"}
        self.assertNotEqual(R.new_layer_problems(io.BytesIO(dir_layer("usr", 1005)), "arm64", SUMS, unproved, (1000, 1010))[0], [])

    def test_only_a_clean_bounded_chronological_build_has_a_window(self):
        at = lambda s: "2030-01-01T00:%02d:%02dZ" % divmod(s, 60)

        def ledger(start=10, end=20, **over):
            step = lambda name, a, b: {"name": name, "started_utc": at(a), "ended_utc": at(b), "state": "REAPED", "exit_code": 0}
            return [step("image-pull", 1, 5), dict(step("build-final", start, end), **over), step("final-inspect", end, end)]
        phases = {"build": {"started_utc": at(10)}}
        self.assertEqual(R.build_window(ledger(), phases), ((FIXED + 10, FIXED + 20), []))
        self.assertEqual(R.BUILD_WINDOW_MAX, R.BUILD_TIMEOUT + 1)
        self.assertEqual(R.build_window(ledger(10, 10 + 381), phases)[1], [])
        bad = {
            "overwide": (ledger(10, 10 + 382), phases), "reversed": (ledger(20, 10), phases),
            "starts before the previous step ended": (ledger(4, 20), {"build": {"started_utc": at(4)}}),
            "missing start": (ledger(started_utc=None), phases), "malformed end": (ledger(ended_utc="2030-01-01 00:00:20"), phases),
            "fractional": (ledger(ended_utc="2030-01-01T00:00:20.5Z"), phases), "impossible": (ledger(ended_utc="2030-13-01T00:00:20Z"), phases),
            "failed": (ledger(exit_code=1), phases), "not reaped": (ledger(state="UNKNOWN"), phases),
            "escalated": (ledger(escalated=True), phases), "timed out": (ledger(timed_out=True), phases),
            "interrupted": (ledger(interrupted=True), phases), "no build": (ledger()[:1], phases),
            "two builds": (ledger() + [ledger()[1] | {"started_utc": at(30), "ended_utc": at(31)}], phases),
            "no phase record": (ledger(), None), "phase opened later": (ledger(), {"build": {"started_utc": at(11)}}),
            "final scan before the build ended": (ledger(), dict(phases, **{"final-scan": {"started_utc": at(19)}})),
        }
        for name, (led, ph) in bad.items():
            with self.subTest(name):
                window, problems = R.build_window(led, ph)
                self.assertIsNone(window)
                self.assertNotEqual(problems, [])

    def fixed_run(self, layer):
        with mock.patch.object(B, "utc_now", lambda: FIXED_UTC):
            return self.run_one(layer_tar=layer)

    def test_the_lifecycle_and_downloaded_checker_apply_the_recorded_window(self):
        for name in R.NEW_LAYER_DIRS:
            with self.subTest("inside", name=name):
                r = self.fixed_run(dir_layer(name, "%d.999999999" % FIXED))
                self.assertEqual(r.rc, 0, r.out)
                self.assertEqual(self.check(r), (0, []))
                self.assertTrue(R.archive_eligibility(r.ev, r.ad, r.repo)[0])
        for label, layer in {"one second before": dir_layer("usr", FIXED - 1), "exclusive upper bound": dir_layer("usr", FIXED + 1),
                             "in window but opened": dir_layer("usr", FIXED, mode=0o777)}.items():
            with self.subTest(label):
                r = self.fixed_run(layer)
                self.assertEqual(r.rc, 2, r.out)
                self.assertEqual(R.archive_eligibility(r.ev, r.ad, r.repo)[:2], (False, None))
                self.assertEqual([c["kind"] for c in r.calls if c["tool"] == "scan-mock-image.sh"], ["scan-compiler"])

    def test_a_reindexed_ledger_cannot_move_or_widen_the_window(self):
        for label, mtime in (("changed mtime", FIXED), ("base mtime", 0)):
            with self.subTest(label):
                self.forged_windows(mtime)

    def forged_windows(self, mtime):
        r = self.fixed_run(dir_layer("usr", mtime))
        self.assertEqual(self.check(r), (0, []))

        def build(d):
            return next(c for c in d["commands"] if c["name"] == "build-final")
        edits = {
            "another instant": lambda d: [c.update(started_utc="2030-01-02T00:00:00Z", ended_utc="2030-01-02T00:00:00Z")
                                          for c in d["commands"][d["commands"].index(build(d)):]],
            "widened past the limit": lambda d: [build(d).update(ended_utc="2030-01-01T00:06:22Z")] + [
                c.update(started_utc="2030-01-01T00:06:22Z", ended_utc="2030-01-01T00:06:22Z")
                for c in d["commands"][d["commands"].index(build(d)) + 1:]],
            "reversed": lambda d: build(d).update(ended_utc="2029-12-31T23:59:59Z"),
            "missing": lambda d: build(d).pop("ended_utc"),
        }
        if mtime == 0:                  # moving the window says nothing about an unchanged directory
            del edits["another instant"]
        for label, edit in edits.items():
            with self.subTest(label, mtime=mtime):
                ev = os.path.join(self.tmp, "win%d" % self.n)
                self.n += 1
                shutil.copytree(r.ev, ev)
                for d, _, _ in os.walk(ev):
                    os.chmod(d, 0o700)
                doc = jload(os.path.join(ev, "commands.json"))
                edit(doc)
                os.unlink(os.path.join(ev, "commands.json"))
                B.write_json(ev, "commands.json", doc)
                os.unlink(os.path.join(ev, "INDEX.json"))
                B.write_json(ev, "INDEX.json", B.build_index(ev, "reindexed"))
                self.assertEqual(R.check_evidence(ev, r.repo, self.archive_file(r))[0], 2)
                self.assertFalse(R.archive_eligibility(ev, r.ad, r.repo)[0])


class ExecutionPathTests(Life):
    """r9-2: scanner, context, Dockerfile and save paths are bound to the recorded execution roots."""

    def setUp(self):
        super().setUp()
        self.r = self.run_one()
        self.assertEqual(self.r.rc, 0, self.r.out)

    def forged(self, edit):
        dst = os.path.join(self.tmp, "paths%d" % self.n)
        self.n += 1
        shutil.copytree(self.r.ev, dst)
        for d, _, _ in os.walk(dst):
            os.chmod(d, 0o700)
        led, obs = jload(os.path.join(dst, "commands.json")), jload(os.path.join(dst, "inputs-observed.json"))
        edit({c["name"]: c["argv"] for c in led["commands"]}, obs["execution"])
        for rel, doc in (("commands.json", led), ("inputs-observed.json", obs), ("INDEX.json", None)):
            os.unlink(os.path.join(dst, rel))
            B.write_json(dst, rel, doc if doc is not None else B.build_index(dst, "reindexed"))
        return dst

    def rejected(self, edit):
        dst = self.forged(edit)
        code, problems = R.check_evidence(dst, self.r.repo, self.archive_file(self.r))
        self.assertEqual(code, 2, problems)
        self.assertFalse(R.archive_eligibility(dst, self.r.ad, self.r.repo)[0])
        return problems

    def test_the_record_is_the_one_the_lifecycle_used(self):
        ex = jload(os.path.join(self.r.ev, "inputs-observed.json"))["execution"]
        self.assertEqual((ex["checkout"], ex["evidence_dir"], ex["archive_dir"], ex["context_root"]), (self.r.repo, self.r.ev, self.r.ad, self.r.wd))
        build = [c for c in self.r.calls if c["argv"][:1] == ["build"]][0]["argv"]
        self.assertEqual(build[-1], ex["context"])

    def test_a_downloaded_copy_still_verifies_from_another_directory(self):
        dst = self.forged(lambda argv, ex: None)
        moved = os.path.join(self.tmp, "downloaded.tar")
        shutil.copy(self.archive_file(self.r), moved)
        self.assertEqual(R.check_evidence(dst, self.r.repo, moved), (0, []))

    def test_substituted_ledger_paths_are_rejected(self):
        name = os.path.basename(self.archive_file(self.r))

        def context(path):
            def go(argv, ex):
                b = argv["build-final"]
                b[-1] = path
                b[b.index("--file") + 1] = path + "/Dockerfile"
            return go
        cases = {
            "scanner elsewhere (compiler)": lambda a, e: a["scan-compiler"].__setitem__(0, "/unapproved/scan-mock-image.sh"),
            "scanner elsewhere (final)": lambda a, e: a["scan-final"].__setitem__(0, "/unapproved/scripts/scan-mock-image.sh"),
            "scanner through dot segments": lambda a, e: a["scan-final"].__setitem__(0, e["checkout"] + "/scripts/../scripts/scan-mock-image.sh"),
            "save elsewhere": lambda a, e: a["export-archive"].__setitem__(-2, "/unapproved/" + name),
            "context and matching Dockerfile": context("/unapproved/budget-rebuild-ctx.anything"),
            "sibling context": lambda a, e: context(e["context_root"] + "/budget-rebuild-ctx.other")(a, e),
        }
        for label, edit in cases.items():
            with self.subTest(label):
                self.assertTrue(any("approved command" in x for x in self.rejected(edit)))

    def test_coordinated_record_and_ledger_substitutions_are_rejected(self):
        name = os.path.basename(self.archive_file(self.r))

        def context(root, path):
            def go(argv, ex):
                ex.update(context=path, context_root=root)
                b = argv["build-final"]
                b[-1] = path
                b[b.index("--file") + 1] = path + "/Dockerfile"
            return go

        def save(path):
            def go(argv, ex):
                ex["archive_dir"] = path
                argv["export-archive"][-2] = path + "/" + name
            return go

        def scanner(root):
            def go(argv, ex):
                ex["checkout"] = root
                for step in ("scan-compiler", "scan-final"):
                    argv[step][0] = root + "/scripts/scan-mock-image.sh"
            return go
        checkout = self.r.repo
        cases = {
            "context outside its root": context(self.r.wd, "/unapproved/budget-rebuild-ctx.anything"),
            "context with another name": context("/unapproved", "/unapproved/elsewhere"),
            "context inside the checkout": context(checkout, checkout + "/budget-rebuild-ctx.x"),
            "relative context": context("rel", "rel/budget-rebuild-ctx.x"),
            "unnormalized context": context("/a/../b", "/a/../b/budget-rebuild-ctx.x"),
            "archive inside the checkout": save(checkout + "/out"),
            "archive equal to the evidence directory": save(self.r.ev),
            "relative archive": save("out"),
            "a checkout containing the owned locations": scanner(self.tmp),
            "a missing record": lambda a, e: e.clear(),
        }
        for label, edit in cases.items():
            with self.subTest(label):
                self.rejected(edit)

    def test_on_the_runner_eligibility_also_matches_the_real_checkout_and_archive_directory(self):
        # self-consistent but false roots: undetectable from the artifact alone, refused where the real ones are known
        def scanner(argv, ex):
            ex["checkout"] = "/unapproved"
            for step in ("scan-compiler", "scan-final"):
                argv[step][0] = "/unapproved/scripts/scan-mock-image.sh"

        def save(argv, ex):
            ex["archive_dir"] = "/unapproved"
            argv["export-archive"][-2] = "/unapproved/" + os.path.basename(self.archive_file(self.r))
        for label, edit in {"checkout": scanner, "archive_dir": save}.items():
            with self.subTest(label):
                ok, _, problems = R.archive_eligibility(self.forged(edit), self.r.ad, self.r.repo)
                self.assertFalse(ok)
                self.assertTrue(any("not the location in use here" in x for x in problems), problems)


FIXTURES = os.path.join(HERE, "fixtures", "image-rebuild", "moby-28.0.4")


class ExporterProfileTests(Life):
    """Amendment 1: a finite engine/source/store mapping, refused before any pull when it does not match."""

    def test_the_committed_entry_is_bound_to_its_provenance_and_fixtures(self):
        prov = jload(os.path.join(REPO, R.PROFILE_PROVENANCE))
        entry = DOC["exporter_profiles"][0]
        self.assertEqual((entry["id"], entry["source_commit"]), (prov["profile"], prov["engine_source"]["commit"]))
        self.assertTrue(prov["engine_source"]["commit"].startswith(entry["git_commit"]))
        self.assertEqual(entry["go_version"], prov["engine_packages"]["dockerd_go_version"])
        self.assertEqual(entry["engine_version"], prov["engine_packages"]["dockerd_ldflags"]["dockerversion.Version"])
        self.assertEqual(sorted(os.listdir(FIXTURES)), sorted(prov["fixtures"]))
        for name, want in prov["fixtures"].items():
            raw = slurp(os.path.join(FIXTURES, name), "rb")
            self.assertEqual((len(raw), hashlib.sha256(raw).hexdigest()), (want["bytes"], want["sha256"]), name)
        for name, want in prov["reference_generator"]["files"].items():
            raw = slurp(os.path.join(REPO, "scripts", "budget-image-rebuild", "reference", name), "rb")
            self.assertEqual(hashlib.sha256(raw).hexdigest(), want, name)

    def test_any_altered_profile_element_fails_the_input_controls(self):
        for key, value in (("engine_version", "28.0.5"), ("git_commit", "0000000"), ("go_version", "go1.24.0"), ("storage_driver", "overlayfs"),
                           ("platforms", ["linux/amd64"]), ("source_commit", "0" * 40), ("provenance_sha256", "0" * 64), ("id", "latest")):
            with self.subTest(key):
                doc = copy.deepcopy(DOC)
                doc["exporter_profiles"][0][key] = value
                self.assertNotEqual(R.input_problems(doc, REPO), [])
        for name, value in {"none": [], "two": DOC["exporter_profiles"] * 2}.items():
            with self.subTest(name):
                self.assertNotEqual(R.input_problems(dict(DOC, exporter_profiles=value), REPO), [])

    def test_an_unsupported_or_ambiguous_engine_is_refused_before_any_pull_or_build(self):
        cases = {
            "newer patch": {"server": {"Version": "28.0.5"}}, "next major": {"server": {"Version": "29.4.2"}},
            "other commit": {"server": {"GitCommit": "6430e4a"}}, "other toolchain": {"server": {"GoVersion": "go1.24.1"}},
            "other platform": {"server": {"Arch": "386"}}, "windows": {"server": {"Os": "windows"}},
            "containerd store": {"driver": "overlayfs", "driver_status": [["driver-type", "io.containerd.snapshotter.v1"]]},
            "overlay2 name over containerd": {"driver_status": [["driver-type", "io.containerd.snapshotter.v1"]]},
            "vfs store": {"driver": "vfs"}, "unreadable status": {"driver_status": None},
            "failed query": {"server_rc": 1}, "unexpected output": {"info_warning": "Error: something\n"},
        }
        for name, over in cases.items():
            with self.subTest(name):
                r = self.run_one(scenario=over)
                self.assertEqual(r.rc, 2, r.out)
                self.assertFalse({"pull", "build", "save"} & set(self.subs(r)), r.out)
                self.assertEqual(R.archive_eligibility(r.ev, r.ad, r.repo)[:2], (False, None))

    def test_the_four_queries_run_once_before_the_compiler_pull_and_a_cli_warning_is_tolerated(self):
        r = self.run_one(scenario={"info_warning": "WARNING: No swap limit support\n"})
        self.assertEqual(r.rc, 0, r.out)
        self.assertEqual(self.check(r), (0, []))
        subs = self.subs(r)
        self.assertEqual((subs.count("info"), subs.count("buildx")), (1, 2))
        self.assertLess(max(i for i, s in enumerate(subs) if s in ("info", "buildx")), subs.index("pull"))
        self.assertEqual([c["argv"] for c in r.calls if c["argv"][:1] == ["buildx"]], [["buildx", "version"], ["buildx", "inspect", "default"]])
        self.assertEqual(jload(os.path.join(r.ev, "inputs-observed.json"))["exporter_profile"]["id"], DOC["exporter_profiles"][0]["id"])

    def test_a_forged_profile_record_or_query_is_rejected_downloaded(self):
        r = self.run_one()

        def forged(rel, edit):
            dst = os.path.join(self.tmp, "prof%d" % self.n)
            self.n += 1
            shutil.copytree(r.ev, dst)
            for d, _, _ in os.walk(dst):
                os.chmod(d, 0o700)
            doc = jload(os.path.join(dst, rel))
            edit(doc)
            for name, value in ((rel, doc), ("INDEX.json", None)):
                os.unlink(os.path.join(dst, name))
                B.write_json(dst, name, value if value is not None else B.build_index(dst, "reindexed"))
            return R.check_evidence(dst, r.repo, self.archive_file(r))

        def step(name):
            return lambda d: next(c for c in d["commands"] if c["name"] == name)
        for label, rel, edit in (
                ("another recorded profile", "inputs-observed.json", lambda d: d["exporter_profile"].update(engine_version="29.4.2")),
                ("a missing record", "inputs-observed.json", lambda d: d.pop("exporter_profile")),
                ("another query format", "commands.json", lambda d: step("profile-info")(d)["argv"].__setitem__(-1, "{{json .}}")),
                ("a dropped query", "commands.json", lambda d: d["commands"].remove(step("profile-version")(d)))):
            with self.subTest(label):
                self.assertEqual(forged(rel, edit)[0], 2)

    def test_the_allowlist_admits_only_the_fixed_queries(self):
        life = R.make_lifecycle_class().__new__(R.make_lifecycle_class())
        for name, argv in (("x", ["docker", "info"]), ("profile-info", ["docker", "info", "--format", "{{json .}}"]),
                           ("profile-info", R.profile_argv("profile-info") + ["--debug"]),
                           ("x", R.profile_argv("profile-info")), ("x", R.profile_argv("profile-version")),
                           ("profile-version", ["docker", "version", "--format", "{{json .}}"]), ("tool-docker", ["docker", "version"]),
                           ("x", ["docker", "buildx", "version"]), ("profile-buildx-inspect", ["docker", "buildx", "inspect", "--bootstrap"]),
                           ("profile-buildx-inspect", ["docker", "buildx", "inspect", "default", "--bootstrap"]),
                           ("profile-buildx-version", ["docker", "buildx", "build", "."]), ("x", ["docker", "buildx", "use", "default"]),
                           ("profile-buildx-inspect", ["docker", "buildx", "create"])):
            with self.subTest(argv=argv, name=name), self.assertRaises(B.StepFailure):
                life.refuse_unlisted(name, argv)
        for name in R.PROFILE_STEPS:
            life.refuse_unlisted(name, R.profile_argv(name))
        life.refuse_unlisted("tool-docker", ["docker", "version", "--format", B.VER_FMT])


class InvocationProfileTests(Life):
    """Amendment 2 (r12-2): the client, the plugin bytes and the selected builder are bound before any pull or build."""

    BX = {"SchemaVersion": "0.1.0", "Version": "v0.39.1", "Name": "buildx", "Path": BUILDX["path"]}
    GOOD = ("Name:   default\nDriver: docker\n\nNodes:\nName:             default\nEndpoint:         default\n"
            "Status:           running\nBuildKit version: v0.20.2\n")

    def cases(self):
        g = self.GOOD
        client = {"Version": "28.0.5", "ApiVersion": "1.47", "GitCommit": "0000000", "GoVersion": "go1.24.0", "Os": "darwin",
                  "Arch": "386", "Context": "remote"}
        cases = {"client " + k: {"client": {k: v}} for k, v in client.items()}
        cases.update({
            "client field missing": {"client": {"GitCommit": None}},
            "no plugins": {"plugins": []}, "null plugins": {"plugins": None}, "malformed plugins": {"plugins": ["buildx"]},
            "duplicate plugin": {"plugins": [self.BX, self.BX]},
            "another duplicate plugin": {"plugins": [self.BX, {"Name": "compose"}, {"Name": "compose"}]}, "errored plugin": {"plugins": [dict(self.BX, Err="broken")]},
            "another errored plugin": {"plugins": [self.BX, {"Name": "compose", "Err": "broken"}]},
            "shadowed": {"plugins": [dict(self.BX, ShadowedPaths=["/x"])]},
            "wrong path": {"plugins": [dict(self.BX, Path="/usr/local/bin/docker-buildx")]},
            "wrong plugin version": {"plugins": [dict(self.BX, Version="v0.39.2")]},
            "buildx version differs": {"buildx_version": "github.com/docker/buildx v0.39.2 334b63fe2bb0f0e89a8fd067704a0d113f57ec25"},
            "buildx revision differs": {"buildx_version": "github.com/docker/buildx v0.39.1 " + "0" * 40},
            "buildx version extra line": {"buildx_version": "github.com/docker/buildx v0.39.1 334b63fe2bb0f0e89a8fd067704a0d113f57ec25\nx"},
            "buildx version fails": {"buildx_version_rc": 1}, "inspect fails": {"inspect_rc": 1}, "inspect empty": {"inspect": ""},
        })
        for name, text in {
            "another builder": g.replace("Name:   default", "Name:   other"), "container driver": g.replace("docker\n", "docker-container\n"),
            "another node": g.replace("Name:             default", "Name:             other"),
            "remote endpoint": g.replace("Endpoint:         default", "Endpoint:         tcp://x:2376"),
            "not running": g.replace("running", "inactive"), "another buildkit": g.replace("v0.20.2", "v0.35.1"),
            "no buildkit": g.replace("BuildKit version: v0.20.2\n", ""), "node error": g + "Error: cannot connect\n",
            "builder error": g.replace("Driver: docker\n", "Driver: docker\nError:  x\n"),
            "two nodes": g + "\nName: default\nEndpoint: default\n", "driver options": g + "Driver Options: image=\"x\"\n",
            "daemon flags": g + "BuildKit daemon flags: --x\n", "config file": g + "File#buildkitd.toml:\n > x\n",
        }.items():
            cases["inspect: " + name] = {"inspect": text}
        return cases

    def test_the_minimal_and_detailed_builder_reports_are_accepted(self):
        for name, text in {"minimal": self.GOOD, "with detail": self.GOOD + "Platforms: linux/arm64\nLabels:\n a: b\nDevices:\n Name: x\n"}.items():
            with self.subTest(name):
                r = self.run_one(scenario={"inspect": text})
                self.assertEqual(r.rc, 0, r.out)

    def test_every_other_client_plugin_or_builder_is_refused_before_any_pull_or_build(self):
        for name, over in self.cases().items():
            with self.subTest(name):
                r = self.run_one(scenario=over)
                self.assertEqual(r.rc, 2, r.out)
                self.assertFalse({"pull", "build", "save"} & set(self.subs(r)), r.out)

    def test_a_plugin_executable_with_other_bytes_is_refused(self):
        other = {"another digest": "0" * 64, "the other architecture": BUILDX["sha256"]["amd64"], "unreadable": None}
        for name, value in other.items():
            with self.subTest(name), mock.patch.object(R, "plugin_digest", lambda path: value):
                r = self.run_one()
                self.assertEqual(r.rc, 2, r.out)
                self.assertFalse({"pull", "build", "save"} & set(self.subs(r)), r.out)

    def test_the_sole_build_names_the_preflighted_builder_exactly_once(self):
        r = self.run_one()
        builds = [c["argv"] for c in r.calls if c["argv"][:1] == ["build"]]
        self.assertEqual(len(builds), 1)
        self.assertEqual((builds[0].count("--builder"), builds[0][1:3]), (1, ["--builder", "default"]))

    def test_buildx_state_stays_out_of_the_private_workdir_so_cleanup_completes(self):
        r = self.run_one()
        self.assertEqual(r.rc, 0, r.out)
        self.assertEqual([n for n in os.listdir(r.wd) if n.startswith("budget-rebuild.")], [], r.out)
        self.assertEqual(len([n for n in os.listdir(r.wd) if n.startswith("budget-rebuild-buildx.")]), 1)

    def forge(self, r, rel, edit):
        dst = os.path.join(self.tmp, "inv%d" % self.n)
        self.n += 1
        shutil.copytree(r.ev, dst)
        for d, _, _ in os.walk(dst):
            os.chmod(d, 0o700)
        path = os.path.join(dst, rel)
        if rel.endswith(".json"):
            doc = jload(path)
            edit(doc)
            os.unlink(path)
            B.write_json(dst, rel, doc)
        else:
            raw = slurp(path, "rb")
            os.chmod(path, 0o600)
            with open(path, "wb") as fh:
                fh.write(edit(raw))
            doc = jload(os.path.join(dst, "commands.json"))
            next(c for c in doc["commands"] if c["log"] == rel)["bytes"] = os.path.getsize(path)
            os.unlink(os.path.join(dst, "commands.json"))
            B.write_json(dst, "commands.json", doc)
        os.unlink(os.path.join(dst, "INDEX.json"))
        B.write_json(dst, "INDEX.json", B.build_index(dst, "reindexed"))
        return R.check_evidence(dst, r.repo, self.archive_file(r))

    def test_reindexed_forgeries_of_every_profile_field_log_and_argv_are_rejected(self):
        r = self.run_one()
        self.assertEqual(self.check(r), (0, []))
        record = jload(os.path.join(r.ev, "inputs-observed.json"))["exporter_profile"]
        for key in record:
            with self.subTest("record", key=key):
                self.assertEqual(self.forge(r, "inputs-observed.json", lambda d: d["exporter_profile"].update({key: "forged"}))[0], 2)
        ledger = jload(os.path.join(r.ev, "commands.json"))["commands"]
        logs = {c["name"]: c["log"] for c in ledger}
        for step, old, new in (("profile-version", b'"b8034c0"', b'"0000000"'), ("profile-version", b'"6430e49"', b'"0000000"'),
                               ("profile-info", b"v0.39.1", b"v0.39.2"), ("profile-info", b"overlay2", b"vfsvfsvf"),
                               ("profile-buildx-version", b"v0.39.1", b"v0.39.2"), ("profile-buildx-inspect", b"v0.20.2", b"v0.35.1")):
            with self.subTest("log", step=step, old=old):
                self.assertEqual(self.forge(r, logs[step], lambda raw: raw.replace(old, new))[0], 2)

        def argv(name, fn):
            return lambda d: fn(next(c for c in d["commands"] if c["name"] == name)["argv"])
        for label, edit in {
            "builder dropped": argv("build-final", lambda a: a.__delitem__(slice(2, 4))),
            "another builder": argv("build-final", lambda a: a.__setitem__(3, "other")),
            "builder twice": argv("build-final", lambda a: a.__setitem__(slice(2, 2), ["--builder", "default"])),
            "bootstrap": argv("profile-buildx-inspect", lambda a: a.append("--bootstrap")),
            "dropped query": lambda d: d["commands"].remove(next(c for c in d["commands"] if c["name"] == "profile-buildx-inspect")),
        }.items():
            with self.subTest(label):
                self.assertEqual(self.forge(r, "commands.json", edit)[0], 2)


def real_archive(name):
    return os.path.join(FIXTURES, name + ".tar")


def unpack(path):
    """(config bytes, [layer bytes], {record path: bytes}) of an archive the real exporter wrote."""
    with tarfile.open(path) as t:
        files = {m.name: t.extractfile(m).read() for m in t if m.isreg()}
    entry = json.loads(files["manifest.json"])[0]
    index = json.loads(files["index.json"])
    graph = {entry["Config"], "blobs/sha256/" + index["manifests"][0]["digest"].split(":")[1], *entry["Layers"]}
    records = {n: d for n, d in files.items() if n.startswith("blobs/") and n not in graph}
    return files[entry["Config"]], [files[n] for n in entry["Layers"]], records


class LegacyRecordTests(unittest.TestCase):
    """Amendment 1: the derivation is checked against records written by the real Moby v28.0.4 exporter."""

    def records(self, config):
        return {r["path"]: r["text"].encode() for r in R.legacy().legacy_records(config)}

    def test_every_record_the_real_exporter_wrote_is_reproduced_byte_for_byte(self):
        counts = {}
        with self.subTest("built-arm64-london"):
            config, _, written = unpack(real_archive("built-arm64-london"))
            zone = "1970-01-01T01:00:00+01:00"
            self.assertEqual({r["path"]: r["text"].encode() for r in R.legacy().legacy_records(config, zone)}, written)
            self.assertNotEqual(self.records(config), written)
        for name in ("built-amd64", "built-arm64", "edge", "minimal", "sparse"):
            with self.subTest(name):
                config, layers, written = unpack(real_archive(name))
                self.assertEqual(self.records(config), written)
                counts[name] = len(written)
                self.assertEqual(len(written), len(layers))
        self.assertEqual(counts, {"built-amd64": 14, "built-arm64": 14, "edge": 3, "minimal": 2, "sparse": 1})

    def test_the_identities_are_distinct_and_the_chain_and_parents_follow_the_layer_order(self):
        config, layers, _ = unpack(real_archive("built-arm64"))
        records = R.legacy().legacy_records(config)
        diffs = ["sha256:" + hashlib.sha256(x).hexdigest() for x in layers]
        chain = diffs[0]
        for i, r in enumerate(records):
            chain = diffs[0] if i == 0 else "sha256:" + hashlib.sha256((chain + " " + diffs[i]).encode()).hexdigest()
            body = json.loads(r["text"])
            self.assertEqual((r["chain_id"], body["id"]), (chain, r["legacy_id"][7:]))
            self.assertEqual(body.get("parent"), records[i - 1]["legacy_id"][7:] if i else None)
            self.assertNotIn(r["sha256"], (body["id"], chain[7:], hashlib.sha256(config).hexdigest()))

    def test_any_change_to_the_config_the_layers_or_a_field_changes_the_records(self):
        config, _, written = unpack(real_archive("edge"))
        base = json.loads(config)

        def altered(fn):
            doc = copy.deepcopy(base)
            fn(doc)
            return self.records(json.dumps(doc, ensure_ascii=False, separators=(",", ":")).encode())
        self.assertEqual(altered(lambda d: None), written)
        for name, fn in {
            "author escaping": lambda d: d.__setitem__("author", d["author"] + "&"),
            "empty list to null": lambda d: d["config"].__setitem__("Env", None),
            "null to empty list": lambda d: d["config"].__setitem__("Cmd", []),
            "nanosecond": lambda d: d.__setitem__("created", "2026-01-02T03:04:05.000100001Z"),
            "variant dropped": lambda d: d.pop("variant"),
            "os": lambda d: d.__setitem__("os", "windows"),
            "layer order": lambda d: d["rootfs"]["diff_ids"].reverse(),
            "one layer fewer": lambda d: d["rootfs"]["diff_ids"].pop(),
        }.items():
            with self.subTest(name):
                self.assertNotEqual(altered(fn), written)

    def test_an_input_the_model_cannot_reproduce_is_refused_not_guessed(self):
        base = {"architecture": "amd64", "os": "linux", "rootfs": {"type": "layers", "diff_ids": ["sha256:" + "a" * 64]}}
        cases = {
            "unknown top key": dict(base, extra=1), "case variant of a key": dict(base, Created="2026-01-01T00:00:00Z"),
            "unknown config key": dict(base, config={"env": []}), "an id": dict(base, id="x"), "a parent": dict(base, parent="x"),
            "offset time": dict(base, created="2026-01-01T00:00:00+00:00"), "impossible time": dict(base, created="2026-13-01T00:00:00Z"),
            "float": dict(base, config={"StopTimeout": 1.5}), "number for a string": dict(base, author=1),
            "string for a list": dict(base, config={"Cmd": "sh"}), "set value": dict(base, config={"Volumes": {"/v": 1}}),
            "no layers": dict(base, rootfs={"type": "layers", "diff_ids": []}), "no os": {k: v for k, v in base.items() if k != "os"},
            "oversized": dict(base, author="x" * R.MAX_METADATA),
        }
        raw = {k: json.dumps(v).encode() for k, v in cases.items()}
        raw.update({"duplicate key": b'{"os":"linux",' + json.dumps(base).encode()[1:], "unpaired surrogate":
                    json.dumps(dict(base, author="S")).encode().replace(b'"S"', b'"\\ud800"'), "not JSON": b"{", "not UTF-8": b"\xff"})
        self.assertEqual(len(R.legacy().legacy_records(json.dumps(base).encode())), 1)
        for name, config in raw.items():
            with self.subTest(name), self.assertRaises(R.legacy().Unreproducible):
                R.legacy().legacy_records(config)


class RealExportTests(Life):
    """Complete native positives: archives written by the real exporter pass the analysis, lifecycle and checker."""

    def test_the_real_exporters_archives_pass_the_live_lifecycle_and_the_downloaded_checker(self):
        for plat, built, probe in (("linux/amd64", "built-amd64", "probe-amd64"), ("linux/arm64", "built-arm64", "probe-arm64"),
                                   ("linux/arm64", "built-arm64-london", "probe-arm64-london")):
            with self.subTest(built):
                arch = R.ARCH[plat]
                config, _, written = unpack(real_archive(built))
                r = self.run_one(plat, log_sha=hashlib.sha256(fake_gosu(arch)).hexdigest(), scenario={
                    "archive": real_archive(built), "probe": real_archive(probe), "final_id": "sha256:" + hashlib.sha256(config).hexdigest()})
                self.assertEqual(r.rc, 0, r.out)
                self.assertEqual(self.check(r), (0, []))
                self.assertTrue(R.archive_eligibility(r.ev, r.ad, r.repo)[0])
                final = jload(os.path.join(r.ev, "final-observed.json"))
                self.assertEqual({x["path"]: x["text"].encode() for x in final["sidecars"]}, written)


def sidecar_defects():
    """(name, make_archive kwargs): each changes only the compatibility records of an otherwise passing archive."""
    def at(i, fn, rename):
        def go(records):
            nonlocal i
            i %= len(records)                  # a negative index would make records[i + 1:] repeat the whole list
            path, data = records[i]
            data = fn(data)
            path = "blobs/sha256/" + hashlib.sha256(data).hexdigest() if rename else path
            return records[:i] + [(path, data)] + records[i + 1:]
        return go

    def field(key, value):
        return lambda d: json.dumps(dict(json.loads(d), **{key: value}), separators=(",", ":")).encode()
    other = ("blobs/sha256/" + hashlib.sha256(b'{"id":"x"}').hexdigest(), b'{"id":"x"}')
    cases = {
        "a missing record": lambda r: r[1:], "no records": lambda r: [], "an extra record": lambda r: r + [other],
        "a duplicate record": lambda r: r + r[:1],
        "a hash-renamed unrelated document": lambda r: [other] + r[1:],
        "a reformatted record": at(0, lambda d: json.dumps(json.loads(d)).encode(), True),
        "another id": at(0, field("id", "0" * 64), True), "another parent": at(1, field("parent", "0" * 64), True),
        "an added field": at(-1, field("comment", "x"), True), "another top config": at(-1, field("config", {}), True),
        "bytes changed under the right name": at(-1, lambda d: d.replace(b'"os":"linux"', b'"os":"linuy"'), False),
    }
    return [(n, {"sidecars": fn}) for n, fn in cases.items()]


class ProfileInventoryTests(Life):
    """Amendment 1: only the derived records, and only the supported metadata shape, through analysis, lifecycle and checker."""

    def test_each_record_defect_changes_exactly_what_it_names(self):
        records = [("blobs/sha256/" + c * 64, b'{"id":"%s","os":"linux"}' % c.encode()) for c in "abc"]
        sizes = {"a missing record": 2, "no records": 0, "an extra record": 4, "a duplicate record": 4}
        for name, kw in sidecar_defects():
            with self.subTest(name):
                got = kw["sidecars"](list(records))
                self.assertEqual(len(got), sizes.get(name, 3))
                if name not in sizes:
                    self.assertEqual(sum(x not in records for x in got), 1)

    def shapes(self):
        add = lambda fn: lambda d: (lambda o: (fn(o), json.dumps(o).encode())[1])(json.loads(d))
        return [
            ("index platform", {"edit": {"index.json": add(lambda o: o["manifests"][0].__setitem__("platform", {"os": "linux", "architecture": "arm64"}))}}),
            ("index without annotations", {"edit": {"index.json": add(lambda o: o["manifests"][0].pop("annotations"))}}),
            ("index without media type", {"edit": {"index.json": add(lambda o: o.pop("mediaType"))}}),
            ("one annotation only", {"edit": {"index.json": add(lambda o: o["manifests"][0]["annotations"].pop("io.containerd.image.name"))}}),
            ("docker manifest media type", {"mutate_manifest": lambda m: m.__setitem__("mediaType", "application/vnd.docker.distribution.manifest.v2+json")}),
            ("docker layer media type", {"mutate_manifest": lambda m: m["layers"][0].__setitem__("mediaType", "application/vnd.docker.image.rootfs.diff.tar")}),
            ("descriptor URL", {"mutate_manifest": lambda m: m["layers"][0].__setitem__("urls", ["https://example.invalid/x"])}),
            ("no LayerSources", {"edit": {"manifest.json": add(lambda o: o[0].pop("LayerSources"))}}),
            ("partial LayerSources", {"edit": {"manifest.json": add(lambda o: o[0]["LayerSources"].popitem())}}),
            ("a Parent", {"edit": {"manifest.json": add(lambda o: o[0].__setitem__("Parent", "sha256:" + "a" * 64))}}),
            ("no repositories", {"edit": {}, "sidecars": lambda r: r, "drop": "repositories"}),
            ("a config outside the model", {"mutate_cfg": lambda c: c.__setitem__("unknown.key", 1)}),
            ("gzip layers", {"fmt": "oci"}), ("a docker archive", {"fmt": "docker"}),
        ]

    def defects(self):
        out = []
        for name, kw in sidecar_defects() + self.shapes():
            if kw.get("drop"):
                kw = {"tamper": without_member(kw["drop"])}
            out.append((name, kw))
        return out

    def test_the_live_lifecycle_never_clears_an_archive_outside_the_exact_inventory(self):
        for name, kw in self.defects():
            with self.subTest(name):
                r = self.run_one(**kw)
                self.assertEqual(r.rc, 2, r.out)
                self.assertEqual(R.archive_eligibility(r.ev, r.ad, r.repo)[:2], (False, None))
                self.assertEqual([c["kind"] for c in r.calls if c["tool"] == "scan-mock-image.sh"], ["scan-compiler"])

    def test_the_downloaded_checker_rejects_each_defect_when_every_hash_and_index_agrees(self):
        # Evidence is produced with the analysis keeping its real record but reporting nothing, so the run, its records and
        # INDEX are self-consistent for every case; the real checker must then reject the archive on its own.
        real = R.analyze_archive

        def permissive(*a, **kw):
            rec = real(*a, **kw)[0]
            if not kw.get("probe") and "binary_sha256" not in rec:  # the profile stopped early: take the parser's record
                rec = real(*a, **dict(kw, profile=False))[0]
            return rec, []
        for name, kw in self.defects():
            with self.subTest(name):
                with mock.patch.object(R, "analyze_archive", permissive):
                    r = self.run_one(**kw)
                    self.assertEqual(r.rc, 0, r.out)
                    self.assertEqual(self.check(r), (0, []))
                    self.assertTrue(R.archive_eligibility(r.ev, r.ad, r.repo)[0])
                code, problems = self.check(r)
                self.assertEqual(code, 2, problems)
                self.assertTrue(any(x.startswith("archive: ") for x in problems), problems)
                self.assertFalse(R.archive_eligibility(r.ev, r.ad, r.repo)[0])

    def test_a_substituted_record_set_with_a_rewritten_inventory_is_rejected_downloaded(self):
        r = self.run_one()
        arc = self.archive_file(r)
        for name, kw in sidecar_defects():
            with self.subTest(name):
                ev = os.path.join(self.tmp, "side%d" % self.n)
                self.n += 1
                shutil.copytree(r.ev, ev)
                for d, _, _ in os.walk(ev):
                    os.chmod(d, 0o700)
                make_archive(arc, "arm64", **kw)
                raw = slurp(arc, "rb")
                final = jload(os.path.join(ev, "final-observed.json"))
                final.update(archive_sha256=hashlib.sha256(raw).hexdigest(), archive_bytes=len(raw))
                os.unlink(os.path.join(ev, "final-observed.json"))
                B.write_json(ev, "final-observed.json", final)
                os.unlink(os.path.join(ev, "INDEX.json"))
                B.write_json(ev, "INDEX.json", B.build_index(ev, "reindexed"))
                code, problems = R.check_evidence(ev, r.repo, arc)
                self.assertEqual(code, 2, problems)
                self.assertTrue(any(x.startswith("archive: ") for x in problems), problems)
                self.assertFalse(R.archive_eligibility(ev, r.ad, r.repo)[0])

    def test_a_rewritten_sidecar_record_in_the_evidence_is_rejected(self):
        r = self.run_one()
        final = jload(os.path.join(r.ev, "final-observed.json"))
        for name, fn in {"altered text": lambda f: f["sidecars"][0].__setitem__("text", "{}"), "dropped": lambda f: f.pop("sidecars"),
                         "another legacy id": lambda f: f["sidecars"][-1].__setitem__("legacy_id", "sha256:" + "0" * 64),
                         "another index hash": lambda f: f.__setitem__("index_sha256", "0" * 64)}.items():
            with self.subTest(name):
                ev = os.path.join(self.tmp, "rec%d" % self.n)
                self.n += 1
                shutil.copytree(r.ev, ev)
                for d, _, _ in os.walk(ev):
                    os.chmod(d, 0o700)
                doc = copy.deepcopy(final)
                fn(doc)
                os.unlink(os.path.join(ev, "final-observed.json"))
                B.write_json(ev, "final-observed.json", doc)
                os.unlink(os.path.join(ev, "INDEX.json"))
                B.write_json(ev, "INDEX.json", B.build_index(ev, "reindexed"))
                self.assertEqual(R.check_evidence(ev, r.repo, self.archive_file(r))[0], 2)

    def test_deriving_past_the_build_budget_is_an_explicit_overrun(self):
        real = R.analyze_archive

        def slow(*a, **kw):
            out = real(*a, **kw)
            time.sleep(1.2)
            return out

        def tight(cfg):
            doc = copy.deepcopy(DOC)
            doc["limits"]["build_phase_seconds"] = 1
            patch = mock.patch.object(R, "load_inputs", lambda repo=REPO: (doc, DOC_SHA))
            patch.start()
            self.addCleanup(patch.stop)
            ok = mock.patch.object(R, "input_problems", lambda d, repo=REPO: [])
            ok.start()
            self.addCleanup(ok.stop)
        with mock.patch.object(R, "analyze_archive", slow):
            r = self.run_one(tweak=tight)
        self.assertEqual(r.rc, 2, r.out)
        self.assertIn("overrun", r.out)


def without_member(name):
    def go(raw):
        buf = io.BytesIO()
        with tarfile.open(fileobj=io.BytesIO(raw)) as src, tarfile.open(fileobj=buf, mode="w") as dst:
            for m in src:
                if m.name != name:
                    dst.addfile(m, src.extractfile(m) if m.isreg() else None)
        return buf.getvalue()
    return go


def probe_defects():
    """(name, make_probe kwargs): each changes one thing about an otherwise passing compiler export."""
    add = lambda fn: lambda d: (lambda o: (fn(o), json.dumps(o).encode())[1])(json.loads(d))

    def record(i, key, value):
        def go(records):
            doc = dict(json.loads(records[i][1]), **{key: value})
            data = json.dumps(doc, separators=(",", ":")).encode()
            return records[:i] + [("blobs/sha256/" + hashlib.sha256(data).hexdigest(), data)] + records[i + 1:]
        return go

    def one_layer(cfg):
        cfg["rootfs"]["diff_ids"] = cfg["rootfs"]["diff_ids"][:1]
    first = lambda key, value: {"sidecars": record(0, key, value)}
    cases = {
        "missing record": {"sidecars": lambda r: r[:2] + r[3:]}, "missing final record": {"sidecars": lambda r: r[:-1]},
        "extra record": {"sidecars": lambda r: r + [("blobs/sha256/" + hashlib.sha256(b"{}").hexdigest(), b"{}")]},
        "another later record": {"sidecars": record(3, "os", "windows")}, "another first record": first("os", "windows"),
        "two epoch forms": {"sidecars": lambda r: r + [("blobs/sha256/" + hashlib.sha256(b'{"created":"x"}').hexdigest(), b'{"created":"x"}')]},
        "no parentless record": first("parent", "0" * 64),
        "epoch not the epoch": first("created", "1970-01-01T00:00:01Z"), "epoch of no zone": first("created", "1970-01-01T01:00:00Z"),
        "another config": {"config": lambda c: c["config"].__setitem__("WorkingDir", "/x")},
        "another platform": {"config": lambda c: c.__setitem__("architecture", "386")},
        "one layer": {"config": one_layer},
        "swapped layer bytes": {"swap_layer": {1: b"x" * 10240}},
        "truncated": {"tamper": lambda raw: raw[:len(raw) // 2]}, "trailing bytes": {"tamper": lambda raw: raw + b"x" * 512},
        "a repositories file": {"extra_members": [("repositories", b"{}\n")]},
        "an unknown file": {"extra_members": [("notes", b"x")]},
        "a tag": {"edit": {"manifest.json": add(lambda o: o[0].__setitem__("RepoTags", [R.OUTPUT_TAG]))}},
        "annotations": {"edit": {"index.json": add(lambda o: o["manifests"][0].__setitem__("annotations", {}))}},
        "a platform descriptor": {"edit": {"index.json": add(lambda o: o["manifests"][0].__setitem__("platform", {"os": "linux", "architecture": "arm64"}))}},
        "another descriptor digest": {"edit": {"index.json": add(lambda o: o["manifests"][0].__setitem__("digest", "sha256:" + "0" * 64))}},
        "no LayerSources": {"edit": {"manifest.json": add(lambda o: o[0].pop("LayerSources"))}},
        "partial LayerSources": {"edit": {"manifest.json": add(lambda o: o[0]["LayerSources"].popitem())}},
    }
    return list(cases.items())


class EpochProbeTests(Life):
    """Amendment 2 (r12-1): the daemon's epoch form is observed from its own exporter before the build."""

    ZONES = (UTC, "1970-01-01T01:00:00+01:00", "1969-12-31T16:00:00-08:00", "1970-01-01T05:30:00+05:30", "1969-12-31T23:15:30-00:44",
             "1970-01-01T14:00:00+14:00")

    def probe_file(self, r):
        return os.path.join(jload(os.path.join(r.ev, "inputs-observed.json"))["execution"]["private_dir"],
                            "exporter-probe-%s.tar" % r.plat.replace("/", "-"))

    def assert_no_build(self, r):
        self.assertEqual(r.rc, 2, r.out)
        self.assertNotIn("build", self.subs(r), r.out)
        self.assertFalse(os.path.exists(self.probe_file(r)), "the probe archive is removed on failure too")
        self.assertFalse(os.path.exists(os.path.join(r.ev, "exporter-probe.json")))
        self.assertEqual(R.archive_eligibility(r.ev, r.ad, r.repo)[:2], (False, None))

    def test_only_real_renderings_of_the_epoch_are_accepted(self):
        for text in self.ZONES:
            with self.subTest(text):
                self.assertTrue(R.legacy().epoch_ok(text))
        for text in ("1970-01-01T00:00:00+00:00", "1970-01-01T00:00:00-00:00", "1970-01-01T01:00:00Z", "1970-01-01T00:00:00+01:00",
                     "1970-01-01T00:00:00.0Z", "1970-01-01T15:00:00+15:00", "1969-12-31T11:00:00-13:00", "1970-01-01T01:75:00+01:75",
                     "1970-01-02T00:00:00Z", "1970-01-01T01:00:00+0100", "1970-01-01T99:00:00Z", "", None):
            with self.subTest(text):
                self.assertFalse(R.legacy().epoch_ok(text))
                with self.assertRaises(R.legacy().Unreproducible):
                    R.legacy().legacy_records(compiler_stand_in("arm64")[0], text)

    def test_every_zone_is_probed_and_the_final_records_follow_it_on_both_platforms(self):
        for plat in R.PLATFORMS:
            for epoch in self.ZONES if plat == "linux/arm64" else self.ZONES[:2]:
                with self.subTest(plat, epoch=epoch):
                    r = self.run_one(plat, epoch=epoch)
                    self.assertEqual(r.rc, 0, r.out)
                    self.assertEqual(self.check(r), (0, []))
                    receipt = jload(os.path.join(r.ev, "exporter-probe.json"))
                    self.assertEqual((receipt["epoch"], receipt["platform"]), (epoch, plat))
                    self.assertFalse(os.path.exists(receipt["argv"][3]))
                    self.assertTrue(R.archive_eligibility(r.ev, r.ad, r.repo)[0])

    def test_the_probe_runs_once_between_the_compiler_scan_and_the_build_and_leaves_nothing_behind(self):
        r = self.run_one()
        self.assertEqual(r.rc, 0, r.out)
        names = [c["name"] for c in jload(os.path.join(r.ev, "commands.json"))["commands"]]
        self.assertEqual([n for n in names if n in (R.STEP_COMPILER_SCAN, R.STEP_PROBE, R.STEP_BUILD, R.STEP_SAVE)],
                         [R.STEP_COMPILER_SCAN, R.STEP_PROBE, R.STEP_BUILD, R.STEP_SAVE])
        saves = [c["argv"] for c in r.calls if c["argv"][:1] == ["save"]]
        self.assertEqual(len(saves), 2)
        self.assertEqual(saves[0][2:], [self.probe_file(r), R.pg_view(DOC, "golang", r.plat)[0]["reference"]])
        self.assertEqual(os.listdir(r.ad), [os.path.basename(self.archive_file(r))])
        self.assertFalse([n for _, _, names in os.walk(r.ev) for n in names if n.endswith(".tar")])
        self.assertEqual([n for n in os.listdir(r.wd) if not n.startswith("budget-rebuild-buildx.")], [])

    def test_a_london_daemon_is_read_as_one_hour_ahead_even_when_its_offset_today_is_zero(self):
        config, _, _ = unpack(real_archive("probe-arm64-london"))
        rec, problems = R.analyze_archive(real_archive("probe-arm64-london"), "arm64", config, None, probe=True)
        self.assertEqual((problems, rec["epoch"]), ([], "1970-01-01T01:00:00+01:00"))
        self.assertNotEqual({r["path"] for r in R.legacy().legacy_records(config)}, {r["path"] for r in rec["sidecars"]})

    def test_the_real_exporters_digest_reference_archives_are_reproduced(self):
        for name, arch, epoch in (("probe-amd64", "amd64", UTC), ("probe-arm64", "arm64", UTC),
                                  ("probe-arm64-london", "arm64", "1970-01-01T01:00:00+01:00"),
                                  ("probe-amd64-kolkata", "amd64", "1970-01-01T05:30:00+05:30")):
            with self.subTest(name):
                config, layers, written = unpack(real_archive(name))
                self.assertEqual(config, compiler_stand_in(arch)[0])
                rec, problems = R.analyze_archive(real_archive(name), arch, config, None, probe=True)
                self.assertEqual((problems, rec["epoch"], len(rec["sidecars"])), ([], epoch, len(layers)))
                self.assertEqual({x["path"]: x["text"].encode() for x in rec["sidecars"]}, written)

    def test_the_pinned_compiler_configs_are_reproducible_by_the_model(self):
        for plat in R.PLATFORMS:
            raw = slurp(os.path.join(REPO, R.PROVENANCE, "golang-%s-config.json" % R.ARCH[plat]), "rb")
            self.assertGreaterEqual(len(R.legacy().legacy_records(raw)), 2)

    def test_each_probe_record_defect_changes_the_records(self):
        craw = compiler_stand_in("arm64")[0]
        records = [(r["path"], r["text"].encode()) for r in R.legacy().legacy_records(craw)]
        for name, kw in probe_defects():
            if "sidecars" in kw:
                with self.subTest(name):
                    self.assertNotEqual(kw["sidecars"](list(records)), records)

    def test_a_well_formed_repositories_file_is_still_refused_in_a_probe(self):
        name, tag = R.OUTPUT_TAG.rsplit(":", 1)
        top = json.loads(compiler_stand_in("arm64")[0])["rootfs"]["diff_ids"][-1].split(":")[1]
        self.assert_no_build(self.run_one(probe_kw={"extra_members": [("repositories", json.dumps({name: {tag: top}}).encode())]}))

    def test_every_defect_in_the_probe_archive_prevents_the_build(self):
        for name, kw in probe_defects():
            with self.subTest(name):
                self.assert_no_build(self.run_one(probe_kw=kw))

    def test_a_failed_timed_out_or_overrun_probe_and_a_scan_mismatch_prevent_the_build(self):
        with self.subTest("command failure"):
            self.assert_no_build(self.run_one(scenario={"probe_rc": 1}))
        with self.subTest("timeout"), mock.patch.object(R, "PROBE_TIMEOUT", 1):
            self.assert_no_build(self.run_one(scenario={"probe_sleep": 30}))
        real, clock, jump = R.analyze_archive, R.time, [0]

        def late(*a, **kw):
            out = real(*a, **kw)
            jump[0] = 10000 if kw.get("probe") else jump[0]     # only the probe's analysis runs past the budget
            return out
        fake = type("Clock", (), {"monotonic": staticmethod(lambda: clock.monotonic() + jump[0]),
                                  "strptime": staticmethod(clock.strptime), "sleep": staticmethod(clock.sleep)})
        with self.subTest("overrun"), mock.patch.object(R, "analyze_archive", late), mock.patch.object(R, "time", fake):
            r = self.run_one()
            self.assert_no_build(r)
            self.assertIn("overrun: the exporter probe", r.out)
        with self.subTest("the probe is not of the scanned image"), mock.patch.object(
                R, "load_compiler", lambda repo, plat, doc: (compiler_stand_in(R.ARCH[plat])[0], "sha256:" + "0" * 64)):
            self.assert_no_build(self.run_one())

    def test_a_probe_archive_that_cannot_be_removed_is_a_hard_failure(self):
        real = R.analyze_archive

        def then_undeletable(path, *args, **kw):
            out = real(path, *args, **kw)            # the probe itself passes; only its removal fails
            if kw.get("probe"):
                self.assertEqual(out[1], [])
                os.unlink(path)
                os.mkdir(path)
            return out
        with mock.patch.object(R, "analyze_archive", then_undeletable):
            r = self.run_one()
        self.assertEqual(r.rc, 2, r.out)
        self.assertIn("could not be removed", r.out)
        self.assertIn("RETAINED", r.out)
        self.assertNotIn("build", self.subs(r))
        self.assertFalse(os.path.exists(os.path.join(r.ev, "exporter-probe.json")))

    def test_a_failing_compiler_scan_prevents_the_probe(self):
        r = self.run_one(scenario={"scan_rc": {"scan-compiler": 1}})
        self.assertEqual(r.rc, 1, r.out)
        self.assertFalse({"save", "build"} & set(self.subs(r)))

    def test_final_records_from_another_zone_than_the_probe_are_refused(self):
        for final, probe in (("1970-01-01T01:00:00+01:00", UTC), (UTC, "1970-01-01T01:00:00+01:00")):
            with self.subTest(final=final):
                r = self.run_one(epoch=final, probe_kw={"epoch": probe})
                self.assertEqual(r.rc, 2, r.out)
                self.assertEqual(R.archive_eligibility(r.ev, r.ad, r.repo)[:2], (False, None))

    def test_the_allowlist_admits_only_the_two_exact_saves(self):
        cls = R.make_lifecycle_class()
        life = cls.__new__(cls)
        life.doc, life.plat, life.archive_dir = DOC, "linux/arm64", "/a"
        life.wd = type("W", (), {"path": "/w/budget-rebuild.x"})()
        probe = R.probe_argv(DOC, life.plat, life.wd.path)
        life.refuse_unlisted(R.STEP_PROBE, probe)
        life.refuse_unlisted(R.STEP_SAVE, ["docker", "save", "--output", life.archive_path(), DOC["output_tag"]])
        for name, argv in ((R.STEP_SAVE, probe), ("x", probe), (R.STEP_PROBE, probe + ["alpine"]),
                           (R.STEP_PROBE, probe[:3] + ["/a/x.tar", probe[4]]), (R.STEP_PROBE, probe[:4] + [DOC["output_tag"]])):
            with self.subTest(argv=argv, name=name), self.assertRaises(B.StepFailure):
                life.refuse_unlisted(name, argv)

    def forge(self, r, edits, drop=()):
        dst = os.path.join(self.tmp, "eps%d" % self.n)
        self.n += 1
        shutil.copytree(r.ev, dst)
        for d, _, _ in os.walk(dst):
            os.chmod(d, 0o700)
        for rel, fn in edits.items():
            doc = jload(os.path.join(dst, rel))
            fn(doc)
            os.unlink(os.path.join(dst, rel))
            B.write_json(dst, rel, doc)
        for rel in drop:
            os.unlink(os.path.join(dst, rel))
        os.unlink(os.path.join(dst, "INDEX.json"))
        B.write_json(dst, "INDEX.json", B.build_index(dst, "reindexed"))
        self.assertFalse(R.archive_eligibility(dst, r.ad, r.repo)[0])
        return R.check_evidence(dst, r.repo, self.archive_file(r))

    def test_reindexed_forgeries_of_every_receipt_and_record_field_are_rejected(self):
        r = self.run_one()
        self.assertEqual(self.check(r), (0, []))
        receipt = jload(os.path.join(r.ev, "exporter-probe.json"))
        other = {"argv": receipt["argv"][:4] + ["alpine"], "endpoint": "tcp://x:1", "platform": "linux/amd64",
                 "archive_bytes": receipt["archive_bytes"] + 1, "archive_sha256": "0" * 64, "config_sha256": "0" * 64,
                 "epoch": "1970-01-01T01:00:00+01:00", "diff_ids": receipt["diff_ids"][1:], "sidecars": receipt["sidecars"][1:]}
        self.assertEqual(sorted(other), sorted(receipt))
        for key, value in other.items():
            with self.subTest("receipt", key=key):
                self.assertEqual(self.forge(r, {"exporter-probe.json": lambda d: d.__setitem__(key, value)})[0], 2)
        for key in receipt["sidecars"][0]:
            with self.subTest("sidecar", key=key):
                self.assertEqual(self.forge(r, {"exporter-probe.json": lambda d: d["sidecars"][0].__setitem__(key, "forged")})[0], 2)

        def step(d):
            return next(c for c in d["commands"] if c["name"] == R.STEP_PROBE)

        def after_build(d):
            c = d["commands"]
            i = c.index(step(d))
            c[i], c[i + 1] = c[i + 1], c[i]
            for k, item in enumerate(c):
                item["seq"] = k + 1
        for label, kw in {
            "no receipt": {"edits": {}, "drop": ("exporter-probe.json",)},
            "no probe step": {"edits": {"commands.json": lambda d: d["commands"].remove(step(d))}},
            "probe after the build": {"edits": {"commands.json": after_build}},
            "probe of another image": {"edits": {"commands.json": lambda d: step(d)["argv"].__setitem__(4, "alpine")}},
            "another private dir": {"edits": {"inputs-observed.json": lambda d: d["execution"].update(private_dir="/x/budget-rebuild.y")}},
            "no receipt digest": {"edits": {"inputs-observed.json": lambda d: d.pop("probe_receipt_sha256")}},
            "another final epoch": {"edits": {"final-observed.json": lambda d: d.__setitem__("epoch", "1970-01-01T01:00:00+01:00")}},
        }.items():
            with self.subTest(label):
                self.assertEqual(self.forge(r, **kw)[0], 2)

    def coordinated(self, r, **change):
        receipt = dict(jload(os.path.join(r.ev, "exporter-probe.json")), **change)
        return self.forge(r, {"exporter-probe.json": lambda d: d.update(receipt),
                              "inputs-observed.json": lambda d: d.__setitem__("probe_receipt_sha256", R.receipt_digest(receipt))})

    def test_forged_receipts_with_an_agreeing_digest_are_rejected_by_re_derivation(self):
        r = self.run_one()
        receipt = jload(os.path.join(r.ev, "exporter-probe.json"))
        records = copy.deepcopy(receipt["sidecars"])
        records[0]["text"] = records[0]["text"].replace("linux", "linuy") + " "
        for name, change in {
            "argv": {"argv": receipt["argv"][:4] + ["alpine"]}, "platform": {"platform": "linux/amd64"},
            "config": {"config_sha256": "0" * 64}, "diff_ids": {"diff_ids": receipt["diff_ids"][1:]},
            "record text": {"sidecars": records}, "records dropped": {"sidecars": receipt["sidecars"][1:]},
            "a remote endpoint": {"endpoint": "tcp://x:2375"}, "no endpoint": {"endpoint": None},
            "empty archive": {"archive_bytes": 0}, "oversized archive": {"archive_bytes": R.MAX_ARCHIVE + 1},
            "malformed digest": {"archive_sha256": "x"},
        }.items():
            with self.subTest(name):
                self.assertEqual(self.coordinated(r, **change)[0], 2)

    def test_the_receipt_endpoint_must_be_the_one_the_context_query_logged(self):
        r = self.run_one(tweak=lambda cfg: cfg.env.pop("DOCKER_HOST"))
        self.assertEqual(r.rc, 0, r.out)
        self.assertIn("docker-context", [c["name"] for c in jload(os.path.join(r.ev, "commands.json"))["commands"]])
        self.assertEqual(self.check(r), (0, []))
        self.assertEqual(self.coordinated(r, endpoint="unix:///other/docker.sock")[0], 2)

    def test_a_coordinated_substitution_of_the_zone_across_every_copy_is_still_rejected(self):
        r = self.run_one()
        zone = "1970-01-01T01:00:00+01:00"
        raw = compiler_stand_in("arm64")[0]
        receipt = dict(jload(os.path.join(r.ev, "exporter-probe.json")), epoch=zone, sidecars=R.legacy().legacy_records(raw, zone))
        digest = R.receipt_digest(receipt)
        code, problems = self.forge(r, {
            "exporter-probe.json": lambda d: d.update(receipt),
            "inputs-observed.json": lambda d: d.__setitem__("probe_receipt_sha256", digest),
            "final-observed.json": lambda d: d.__setitem__("epoch", zone)})
        self.assertEqual(code, 2)
        self.assertTrue(any(x.startswith("archive: ") for x in problems), problems)

    def test_coordinated_substitutions_that_include_the_ledger_are_rejected(self):
        r = self.run_one()
        self.assertEqual(self.check(r), (0, []))
        receipt = jload(os.path.join(r.ev, "exporter-probe.json"))

        def step(d, name):
            return next(c for c in d["commands"] if c["name"] == name)

        def probed(change):
            new = dict(receipt, **change)
            return {"exporter-probe.json": lambda d: d.update(new),
                    "inputs-observed.json": lambda d: d.__setitem__("probe_receipt_sha256", R.receipt_digest(new)),
                    "commands.json": lambda d: step(d, R.STEP_PROBE).__setitem__("argv", new["argv"])}

        def relog(name, old, new, record):
            dst = os.path.join(self.tmp, "co%d" % self.n)
            self.n += 1
            shutil.copytree(r.ev, dst)
            for d, _, _ in os.walk(dst):
                os.chmod(d, 0o700)
            ledger = jload(os.path.join(dst, "commands.json"))
            path = os.path.join(dst, step(ledger, name)["log"])
            raw = slurp(path, "rb")
            self.assertIn(old, raw)
            os.chmod(path, 0o600)
            with open(path, "wb") as fh:
                fh.write(raw.replace(old, new))
            step(ledger, name)["bytes"] = os.path.getsize(path)
            obs = jload(os.path.join(dst, "inputs-observed.json"))
            obs["exporter_profile"].update(record)
            for rel, doc in (("commands.json", ledger), ("inputs-observed.json", obs), ("INDEX.json", None)):
                os.unlink(os.path.join(dst, rel))
                B.write_json(dst, rel, doc if doc is not None else B.build_index(dst, "reindexed"))
            return R.check_evidence(dst, r.repo, self.archive_file(r))[0]

        with self.subTest("probe of another image"):
            self.assertEqual(self.forge(r, probed({"argv": receipt["argv"][:4] + ["alpine"]}))[0], 2)
        with self.subTest("probe by another step argv"):
            self.assertEqual(self.forge(r, probed({"argv": receipt["argv"] + ["alpine"]}))[0], 2)
        with self.subTest("another buildx in the log, ledger and record"):
            self.assertEqual(relog("profile-buildx-version", b"v0.39.1", b"v0.39.2", {"buildx_version": "v0.39.2"}), 2)
        with self.subTest("another buildkit in the log, ledger and record"):
            self.assertEqual(relog("profile-buildx-inspect", b"v0.20.2", b"v0.35.1", {"buildkit_version": "v0.35.1"}), 2)

    def test_the_stated_limit_a_coordinated_probe_digest_cannot_be_re_derived(self):
        # The probe archive is deleted by design: unsigned evidence can only be self-consistent about its digest.
        r = self.run_one()
        receipt = dict(jload(os.path.join(r.ev, "exporter-probe.json")), archive_sha256="1" * 64)
        dst = os.path.join(self.tmp, "limit")
        shutil.copytree(r.ev, dst)
        for d, _, _ in os.walk(dst):
            os.chmod(d, 0o700)
        for rel, value in (("exporter-probe.json", receipt), ("inputs-observed.json", dict(
                jload(os.path.join(dst, "inputs-observed.json")), probe_receipt_sha256=R.receipt_digest(receipt))), ("INDEX.json", None)):
            os.unlink(os.path.join(dst, rel))
            B.write_json(dst, rel, value if value is not None else B.build_index(dst, "reindexed"))
        self.assertEqual(R.check_evidence(dst, r.repo, self.archive_file(r)), (0, []))


class ExporterKindTests(unittest.TestCase):
    def test_the_rebuild_kind_is_exported_with_its_required_files_and_the_unchanged_secret_gate(self):
        self.assertIn("image-rebuild", EXP.EXPECTED)
        self.assertEqual(set(EXP.EXPECTED["image-rebuild"]) - {"INDEX.json"}, set(REQUIRED_MIN_FILES))
        for kind in ("budget-store", "scan-only"):
            self.assertIn(kind, EXP.EXPECTED)


GITLEAKS = shutil.which("gitleaks")


class ExporterRoundTripTests(Life):
    def setUp(self):
        super().setUp()
        if GITLEAKS is None:
            raise AssertionError("the pinned gitleaks must be on PATH for these controls (CI installs it before the offline controls)")

    def export(self, ev, label="t"):
        dest = os.path.join(self.tmp, "export%d" % self.n)
        self.n += 1
        return EXP.export("image-rebuild", ev, dest, label, GITLEAKS), dest

    def test_a_passing_run_exports_completely_and_the_downloaded_layout_verifies_with_its_archive(self):
        r = self.run_one()
        self.assertEqual(r.rc, 0, r.out)
        m, dest = self.export(r.ev)
        self.assertEqual((m["complete"], m["secret_check"]["status"], m["missing_expected"], m["withheld"]), (True, "passed", [], []))
        self.assertEqual(R.check_evidence(dest, r.repo, self.archive_file(r)), (0, []))
        with io.StringIO() as sink:
            self.assertEqual(R.run_check_evidence(dest, self.archive_file(r), out=sink, repo=r.repo), 0)

    def test_a_failing_gate_exports_completely_and_stays_exit_one(self):
        r = self.run_one(scenario={"scan_rc": {"scan-final": 1}})
        m, dest = self.export(r.ev)
        self.assertTrue(m["complete"])
        self.assertEqual(R.check_evidence(dest, r.repo, self.archive_file(r)), (1, []))

    def test_a_withheld_or_failed_secret_check_is_never_a_pass(self):
        r = self.run_one()
        with open(os.path.join(r.ev, "build", "build.log"), "ab") as fh:
            fh.write(("\nPOSTGRES_PASSWORD" + "=x\n").encode())
        m, dest = self.export(r.ev)
        self.assertFalse(m["complete"])
        self.assertEqual(R.check_evidence(dest, r.repo, self.archive_file(r))[0], 2)

    def test_a_missing_required_file_is_an_incomplete_export(self):
        r = self.run_one()
        os.unlink(os.path.join(r.ev, "tools.json"))
        m, dest = self.export(r.ev)
        self.assertFalse(m["complete"])
        self.assertIn("tools.json", m["missing_expected"])
        self.assertEqual(R.check_evidence(dest, r.repo, self.archive_file(r))[0], 2)


REQUIRED_MIN_FILES = R.REQUIRED_MIN


class MetaTests(unittest.TestCase):
    def test_this_file_has_no_skips_and_no_expected_failures(self):
        text = slurp(os.path.abspath(__file__))
        for word in ("unittest." + "skip", "skip" + "Test", "expected" + "Failure", "@" + "skip"):
            self.assertNotIn(word, text)
