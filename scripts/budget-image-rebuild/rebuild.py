#!/usr/bin/env python3
"""P2-T3 Revision 4: native build-and-scan harness for the gosu-rebuilt PostgreSQL fixture image.

  python3 -I scripts/budget-image-rebuild/rebuild.py --check
  python3 -I scripts/budget-image-rebuild/rebuild.py --run --platform linux/amd64|linux/arm64 --evidence EMPTYDIR --archive-dir EMPTYDIR
  python3 -I scripts/budget-image-rebuild/rebuild.py --check-evidence EVIDENCEDIR [--archive FILE]

Scope is build-and-scan-only: it never creates, starts or runs a container of the final image, never creates a database,
never publishes to a registry and changes no runtime pin. Inputs are the exact immutable references in inputs.json,
re-derived here from the committed provenance bytes. Exit 0 pass, 1 complete gate failure, 2 incomplete or invalid.
Standard library only; the generic budget harness (scripts/test-budget-store.py) is reused but its permissions are not widened.
"""
import calendar
import decimal
import importlib.util
import json
import os
import posixpath
import re
import stat
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
INPUTS_FILE = "scripts/budget-image-rebuild/inputs.json"
DOCKERFILE = "scripts/budget-image-rebuild/Dockerfile"
PLAN_FILE = "agents/plans/P2-T3-image-revision-4.md"
AMENDMENT2_FILE = "agents/plans/P2-T3-image-revision-4-amendment-2.md"
AMENDMENT_FILE = "agents/plans/P2-T3-image-revision-4-amendment-1.md"
PROFILE_PROVENANCE = "scripts/budget-image-rebuild/exporter-profile/provenance.json"
PROVENANCE = "agents/plans/P2-T3-r4-provenance"
DISPOSITION = "agents/plans/P2-T3-image-disposition.json"
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
PLATFORMS = ("linux/amd64", "linux/arm64")
OUTPUT_TAG = "agentplane/budget-postgres:17.12-bookworm-gosu1.20-go1.27.5-r4"
ARCH = {"linux/amd64": "amd64", "linux/arm64": "arm64"}


def read(path):
    with open(path, "rb") as fh:
        return fh.read()


def sha(data):
    import hashlib
    return hashlib.sha256(data).hexdigest()


def load_inputs(repo=REPO):
    raw = read(os.path.join(repo, INPUTS_FILE))
    return json.loads(raw.decode("utf-8")), sha(raw)


def provenance_json(repo, name):
    return json.loads(read(os.path.join(repo, PROVENANCE, name)).decode("utf-8"))


def input_problems(doc, repo=REPO):
    """Offline identity controls: every pin in inputs.json is re-derived from the committed provenance bytes, the plan's
    table and the unchanged runtime pin/disposition; the Dockerfile may only do what the plan permits."""
    p = []
    if not isinstance(doc, dict) or doc.get("schema") != 1 or doc.get("id") != "P2-T3-image-rebuild-r4" or doc.get("scope") != "build-and-scan-only":
        return ["inputs.json is not the P2-T3-image-rebuild-r4 build-and-scan-only manifest"]
    if tuple(doc.get("platforms") or ()) != PLATFORMS:
        p.append("platforms must be exactly linux/amd64 and linux/arm64 (native, no emulation)")
    try:
        index = json.loads(read(os.path.join(repo, PROVENANCE, "INDEX.json")).decode("utf-8"))
        inv = {f["path"]: f for f in index["files"]}
    except (OSError, ValueError, KeyError, TypeError) as exc:
        return p + ["the provenance index cannot be read: %s" % exc]
    plan = read(os.path.join(repo, PLAN_FILE)).decode("utf-8")

    def provenance_ok(name):
        try:
            raw = read(os.path.join(repo, PROVENANCE, name))
        except OSError:
            p.append("provenance file %s is missing" % name)
            return None
        e = inv.get(name)
        if not e or e.get("bytes") != len(raw) or e.get("sha256") != sha(raw):
            p.append("provenance file %s does not match its INDEX.json entry" % name)
        return raw

    for key, prefix, repo_name, tag in (("postgres", "postgres", "docker.io/library/postgres", "17.12-bookworm"),
                                        ("golang", "golang", "docker.io/library/golang", "1.27.5-bookworm")):
        blk = doc.get(key) or {}
        if blk.get("repository") != repo_name or blk.get("tag") != tag:
            p.append("%s must be %s:%s" % (key, repo_name, tag))
        raw = provenance_ok("%s-index.json" % prefix)
        idx_digest = "sha256:" + sha(raw) if raw is not None else None
        if blk.get("index") != idx_digest or idx_digest is None or idx_digest not in plan:
            p.append("%s index digest %s is not the provenance index digest %s recorded in the plan" % (key, blk.get("index"), idx_digest))
        plats = blk.get("platforms") or {}
        if tuple(sorted(plats)) != PLATFORMS:
            p.append("%s must pin exactly the two native platforms" % key)
            continue
        try:
            children = {m["platform"]["architecture"]: m["digest"] for m in json.loads(raw.decode("utf-8"))["manifests"]
                        if m["platform"].get("os") == "linux" and m["platform"].get("architecture") in ("amd64", "arm64")}
        except (ValueError, KeyError, TypeError, AttributeError):
            p.append("%s provenance index is malformed" % key)
            continue
        for plat in PLATFORMS:
            arch, ent = ARCH[plat], plats[plat]
            man = provenance_ok("%s-%s-manifest.json" % (prefix, arch))
            cfg = provenance_ok("%s-%s-config.json" % (prefix, arch))
            if man is None or cfg is None:
                continue
            child, config = "sha256:" + sha(man), "sha256:" + sha(cfg)
            try:
                man_config = json.loads(man.decode("utf-8"))["config"]["digest"]
            except (ValueError, KeyError, TypeError):
                man_config = None
            if ent.get("child") != child or children.get(arch) != child:
                p.append("%s %s child %s is not the index entry/provenance manifest %s" % (key, plat, ent.get("child"), child))
            if ent.get("config") != config or man_config != config:
                p.append("%s %s config %s is not the manifest-referenced provenance config %s" % (key, plat, ent.get("config"), config))
            for d in (ent.get("child"), ent.get("config")):
                if not DIGEST.fullmatch(str(d)) or d not in plan:
                    p.append("%s %s digest %s is not a sha256 digest listed in the plan" % (key, plat, d))
    g = doc.get("gosu") or {}
    if g.get("tag") != "1.20" or g.get("commit") != "29b939aa5bd4dc588af765b8248f6e39150d2565" or g.get("commit") not in plan:
        p.append("gosu must be tag 1.20 at commit 29b939aa5bd4dc588af765b8248f6e39150d2565")
    arch_bytes = provenance_ok("gosu-source.tar.gz")
    if g.get("archive") != "%s/gosu-source.tar.gz" % PROVENANCE or g.get("archive_sha256") != "207a2045e890d3ca3326027c5f585733085960b401a49dbc00e3bb628c054cf8" \
            or g.get("archive_sha256") not in plan or (arch_bytes is not None and sha(arch_bytes) != g.get("archive_sha256")):
        p.append("the gosu source archive is not the plan's pinned codeload archive (sha256 207a2045...)")
    elif arch_bytes is not None:
        try:
            with tarfile.open(fileobj=__import__("io").BytesIO(arch_bytes), mode="r:gz") as t:
                gm = t.extractfile("gosu-1.20/go.mod").read()
                gs = t.extractfile("gosu-1.20/go.sum").read()
        except (tarfile.TarError, KeyError, OSError, AttributeError):
            p.append("the gosu archive lacks go.mod/go.sum")
        else:
            if sha(gm) != g.get("go_mod_sha256") or sha(gs) != g.get("go_sum_sha256"):
                p.append("go.mod/go.sum in the archive do not match the pinned hashes")
            for mod, ver in (g.get("modules") or {}).items():
                if ("%s %s" % (mod, ver)).encode() not in gm or ("%s %s h1:" % (mod, ver)).encode() not in gs:
                    p.append("module %s %s is not in the archive's go.mod/go.sum" % (mod, ver))
    if (g.get("modules") or {}) != {"github.com/moby/sys/user": "v0.4.1", "golang.org/x/sys": "v0.1.0"}:
        p.append("the module closure must be exactly moby/sys/user v0.4.1 and golang.org/x/sys v0.1.0")
    if doc.get("go_version") != "go1.27.5":
        p.append("the compiler must be go1.27.5")
    b = doc.get("build") or {}
    if b.get("env") != {"GOTOOLCHAIN": "local", "CGO_ENABLED": "0", "GOFLAGS": "-mod=readonly"} or b.get("go_build_flags") != ["-mod=readonly", "-trimpath", "-buildvcs=false"]:
        p.append("build flags must be GOTOOLCHAIN=local CGO_ENABLED=0 GOFLAGS=-mod=readonly and -mod=readonly -trimpath -buildvcs=false")
    if b.get("binary_path") != "/usr/local/bin/gosu" or b.get("binary_mode") != "0755" or b.get("binary_owner") != "0:0":
        p.append("only /usr/local/bin/gosu, root:root 0755, may be replaced")
    if doc.get("output_tag") != OUTPUT_TAG:
        p.append("the output tag is not the plan's local derived tag")
    lim = doc.get("limits") or {}
    want = {"job_deadline_seconds": 1800, "harness_deadline_seconds": 1620, "compiler_phase_seconds": 480, "source_phase_seconds": 180,
            "build_phase_seconds": 480, "final_scan_phase_seconds": 480, "reserve_seconds": 180, "archive_max_bytes": 1 << 30,
            "evidence_max_bytes": 256 << 20, "artifact_retention_days": 7, "max_builds_per_platform": 1, "max_scans_per_platform": 2,
            "max_saves_per_platform": 2}
    if lim != want:
        p.append("limits differ from the plan: %s" % sorted(k for k in set(want) | set(lim) if want.get(k) != lim.get(k)))
    elif lim["compiler_phase_seconds"] + lim["source_phase_seconds"] + lim["build_phase_seconds"] + lim["final_scan_phase_seconds"] + lim["reserve_seconds"] != lim["job_deadline_seconds"]:
        p.append("the phase budgets do not sum to the job deadline")
    p.extend(dockerfile_problems(repo))
    p.extend(unchanged_problems(repo))
    p.extend(profile_input_problems(doc, repo))
    return p


# The finite set of engines whose `docker save` this contract was derived from; an entry is added only with reviewed
# source and package provenance. No wildcard, range or "latest" matches.
EXPORTER_PROFILES = [{
    "id": "moby-28.0.4-overlay2-classic-save", "engine_version": "28.0.4", "git_commit": "6430e49", "go_version": "go1.23.7",
    "source_commit": "6430e49a55babd9b8f4d08e70ecb2b68900770fe", "storage_driver": "overlay2",
    "platforms": ["linux/amd64", "linux/arm64"], "provenance": PROFILE_PROVENANCE,
    "client": {"Version": "28.0.4", "ApiVersion": "1.48", "GitCommit": "b8034c0", "GoVersion": "go1.23.7", "Os": "linux", "Context": "default"},
    "buildx": {"version": "v0.39.1", "revision": "334b63fe2bb0f0e89a8fd067704a0d113f57ec25",
               "path": "/usr/libexec/docker/cli-plugins/docker-buildx",
               "sha256": {"amd64": "903090816da68f8bc1a2ff5346dd163a5adacfce4548d003c75df42cd47a9bf4",
                          "arm64": "05c88e0f9152825e609a1cdb391faf14d5f94d23d071eaecb87bae69d98da8b8"}},
    "buildkit_version": "v0.20.2",
}]
MAX_PLUGIN = 256 << 20


def profile_input_problems(doc, repo=REPO):
    try:
        digest = sha(read(os.path.join(repo, PROFILE_PROVENANCE)))
    except OSError:
        return ["the exporter profile provenance is missing"]
    if doc.get("exporter_profiles") != [dict(e, provenance_sha256=digest) for e in EXPORTER_PROFILES]:
        return ["exporter_profiles is not exactly the reviewed profile bound to its provenance bytes"]
    return []


PROFILE_VERSION_FMT = '{"client":{{json .Client}},"server":{{json .Server}}}'
PROFILE_INFO_FMT = '{"driver":{{json .Driver}},"driver_status":{{json .DriverStatus}},"plugins":{{json .ClientInfo.Plugins}}}'
PROFILE_ARGV = {
    "profile-version": ("docker", "version", "--format", PROFILE_VERSION_FMT),
    "profile-info": ("docker", "info", "--format", PROFILE_INFO_FMT),
    "profile-buildx-version": ("docker", "buildx", "version"),
    "profile-buildx-inspect": ("docker", "buildx", "inspect", "default"),
}
PROFILE_STEPS = tuple(PROFILE_ARGV)


def profile_argv(step):
    return list(PROFILE_ARGV[step])


def docker_json(raw):
    """The one JSON object line a fixed-format docker query printed; only the CLI's own WARNING lines may accompany it."""
    lines = [l for l in raw.decode("utf-8", "replace").splitlines() if l.strip()]
    found = [l for l in lines if l.startswith("{")]
    if len(found) != 1 or any(not l.startswith(("{", "WARNING:")) for l in lines):
        return None
    try:
        return json.loads(found[0])
    except ValueError:
        return None


def plugin_digest(path):
    """SHA-256 of the plugin executable the CLI reported, read in process; None when it is not a bounded regular file."""
    import hashlib
    h = hashlib.sha256()
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as fh:
            st = os.fstat(fh.fileno())
            if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_PLUGIN:
                return None
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
    except OSError:
        return None
    return h.hexdigest()


def plugin_problems(plugins, want):
    """Exactly one error-free, unshadowed buildx entry at the pinned path and version; no duplicate or errored plugin."""
    if not isinstance(plugins, list) or not all(isinstance(x, dict) and isinstance(x.get("Name"), str) for x in plugins):
        return ["the client plugin list is malformed"]
    names = [x["Name"] for x in plugins]
    if len(set(names)) != len(names):
        return ["a client plugin is listed more than once"]
    if any("Err" in x for x in plugins):
        return ["a client plugin reports an error"]
    found = [x for x in plugins if x["Name"] == "buildx"]
    if len(found) != 1 or "ShadowedPaths" in found[0] or found[0].get("Path") != want["path"] or found[0].get("Version") != want["version"]:
        return ["the buildx plugin is not exactly %s at %s" % (want["version"], want["path"])]
    return []


def buildx_version_problems(raw, want):
    lines = [l.strip() for l in raw.decode("utf-8", "replace").splitlines() if l.strip() and not l.startswith("WARNING:")]
    if lines != ["github.com/docker/buildx %s %s" % (want["version"], want["revision"])]:
        return ["`docker buildx version` is not exactly %s at %s" % (want["version"], want["revision"])]
    return []


INSPECT_KEYS = {"header": ("Name", "Driver", "Last Activity"), "node": ("Name", "Endpoint", "Status", "BuildKit version", "Platforms", "Labels", "Devices")}


def buildx_inspect_problems(raw, buildkit_version):
    """The `default` builder must be the engine's own: docker driver, one running node on the default endpoint with the
    reviewed BuildKit. Indented lines (labels, devices, GC rules) are detail; any other unindented key is refused."""
    bad = ["`docker buildx inspect default` is not the engine's integrated builder"]
    section, seen = "header", {"header": {}, "node": {}}
    for line in raw.decode("utf-8", "replace").splitlines():
        if not line.strip() or line[0] in " \t" or line.startswith("WARNING:"):
            if line.strip().startswith("Error:"):
                return bad
            continue
        key, sep, value = line.partition(":")
        if not sep:
            return bad
        if key == "Nodes" and section == "header" and not value.strip():
            section = "node"
            continue
        if section == "node" and re.fullmatch(r"GC Policy rule#[0-9]+", key):
            continue
        if key not in INSPECT_KEYS[section] or key in seen[section]:
            return bad
        seen[section][key] = value.strip()
    header, node = seen["header"], seen["node"]
    if section != "node" or (header.get("Name"), header.get("Driver")) != ("default", "docker") \
            or (node.get("Name"), node.get("Endpoint"), node.get("Status"), node.get("BuildKit version")) \
            != ("default", "default", "running", buildkit_version):
        return bad
    return []


def match_profile(doc, plat, version, info, buildx_version, inspect, binary):
    """(record, problems): the engine, client, plugin bytes, selected builder, platform and image store must match one
    committed entry. `version` and `info` are parsed JSON, the two buildx outputs raw bytes, `binary` the plugin's digest."""
    server, client = (version.get("server"), version.get("client")) if isinstance(version, dict) else (None, None)
    if not isinstance(server, dict) or not isinstance(client, dict) or not isinstance(info, dict):
        return None, ["the engine identity, client identity or image store could not be read"]
    comps = server.get("Components")
    engine = [c for c in comps if isinstance(c, dict) and c.get("Name") == "Engine"] if isinstance(comps, list) else []
    details = engine[0].get("Details") if len(engine) == 1 else None
    status = info.get("driver_status")
    if not isinstance(details, dict) or not isinstance(status, list) \
            or not all(isinstance(x, list) and len(x) == 2 and all(isinstance(y, str) for y in x) for x in status):
        return None, ["the engine components or image store status are malformed"]
    if any(k == "driver-type" for k, _ in status):
        return None, ["the image store is a containerd snapshotter, which no reviewed profile supports"]
    arch = ARCH[plat]
    for e in doc.get("exporter_profiles") or []:
        if not ((server.get("Version"), engine[0].get("Version")) == (e["engine_version"],) * 2
                and (server.get("GitCommit"), details.get("GitCommit")) == (e["git_commit"],) * 2
                and server.get("GoVersion") == e["go_version"] and server.get("Os") == "linux"
                and server.get("Arch") == arch and plat in e["platforms"] and info.get("driver") == e["storage_driver"]):
            continue
        want = dict(e["client"], Arch=arch)
        got = {k: client.get(k) for k in want}
        if got != want:
            return None, ["the docker client %r is not the reviewed client %r" % (got, want)]
        p = plugin_problems(info.get("plugins"), e["buildx"]) + buildx_version_problems(buildx_version, e["buildx"]) \
            + buildx_inspect_problems(inspect, e["buildkit_version"])
        if binary != e["buildx"]["sha256"][arch]:
            p.append("the buildx plugin executable is not the pinned %s binary" % arch)
        if p:
            return None, p
        return {"id": e["id"], "engine_version": e["engine_version"], "git_commit": e["git_commit"], "go_version": e["go_version"],
                "driver": e["storage_driver"], "arch": arch, "client_version": e["client"]["Version"],
                "buildx_version": e["buildx"]["version"], "buildx_sha256": binary, "buildkit_version": e["buildkit_version"]}, []
    return None, ["no reviewed exporter profile matches engine %r commit %r %r %r/%r with image store %r" % (
        server.get("Version"), server.get("GitCommit"), server.get("GoVersion"), server.get("Os"), server.get("Arch"), info.get("driver"))]


DOCKERFILE_RECIPE = (
    "ARG BASE_REF",
    "ARG GOLANG_REF",
    "FROM ${GOLANG_REF} AS modules",
    "ARG TARGETOS",
    "ARG TARGETARCH",
    "ENV GOTOOLCHAIN=local GOFLAGS=-mod=readonly CGO_ENABLED=0 GOPROXY=https://proxy.golang.org GOSUMDB=sum.golang.org GOTELEMETRY=off",
    "WORKDIR /src",
    "COPY gosu-src/go.mod gosu-src/go.sum ./",
    "RUN go version && go env GOOS GOARCH GOTOOLCHAIN GOFLAGS && go mod download -x && go mod verify && go list -m all",
    "FROM modules AS build",
    "ARG TARGETOS",
    "ARG TARGETARCH",
    "COPY gosu-src/ ./",
    "RUN --network=none GOPROXY=off GOOS=${TARGETOS} GOARCH=${TARGETARCH} go build -mod=readonly -trimpath -buildvcs=false -o /out/gosu . && go version -m /out/gosu && sha256sum /out/gosu",
    "FROM ${BASE_REF}",
    "COPY --from=build --chown=0:0 --chmod=0755 /out/gosu /usr/local/bin/gosu",
    'LABEL org.agentplane.rebuild="P2-T3-image-rebuild-r4" org.agentplane.rebuild.gosu-commit="29b939aa5bd4dc588af765b8248f6e39150d2565" org.agentplane.rebuild.go-version="go1.27.5"',
)


def dockerfile_instructions(text):
    """The Dockerfile's instructions, comments dropped, continuations joined, whitespace normalized."""
    out, cur = [], ""
    for line in text.splitlines():
        if not cur and line.lstrip().startswith("#"):
            continue
        if line.rstrip().endswith("\\"):
            cur += line.rstrip()[:-1] + " "
            continue
        cur += line
        if cur.strip():
            out.append(" ".join(cur.split()))
        cur = ""
    if cur.strip():
        out.append(" ".join(cur.split()))
    return tuple(out)


def dockerfile_problems(repo=REPO):
    p = []
    text = read(os.path.join(repo, DOCKERFILE)).decode("utf-8")
    got = dockerfile_instructions(text)
    if got != DOCKERFILE_RECIPE:
        n = next((i for i in range(min(len(got), len(DOCKERFILE_RECIPE))) if got[i] != DOCKERFILE_RECIPE[i]), min(len(got), len(DOCKERFILE_RECIPE)))
        p.append("the Dockerfile is not exactly the approved recipe: instruction %d is %r, the recipe has %r" % (
            n + 1, got[n] if n < len(got) else None, DOCKERFILE_RECIPE[n] if n < len(DOCKERFILE_RECIPE) else None))
    code = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("#"))
    froms = re.findall(r"(?m)^FROM\s+(\S+)(?:\s+AS\s+(\w+))?\s*$", code)
    if [f[0] for f in froms] != ["${GOLANG_REF}", "modules", "${BASE_REF}"]:
        p.append("the Dockerfile stages must be golang -> modules -> base, only through the immutable ARG references")
    if re.search(r"(?m)^#\s*syntax\s*=", text) or "--mount=type=cache" in code or "--mount=type=secret" in code or "--mount=type=ssh" in code:
        p.append("no external frontend, cache mount, secret or ssh mount is allowed")
    for bad in ("apt-get", "apt ", "dist-upgrade", "apk ", "pip ", "curl ", "wget ", "ADD ", "--privileged", "docker.sock", "strip ", "-ldflags", "go get", "go mod tidy", "GOTOOLCHAIN=auto"):
        if bad in code:
            p.append("the Dockerfile contains %r, which the plan forbids" % bad.strip())
    if not re.search(r"RUN --network=none GOPROXY=off GOOS=\$\{TARGETOS\} GOARCH=\$\{TARGETARCH\}\s*\\\n\s*go build -mod=readonly -trimpath -buildvcs=false -o /out/gosu \.", code):
        p.append("the compile step must run with no network, GOPROXY=off and exactly the approved build flags")
    if "ENV GOTOOLCHAIN=local GOFLAGS=-mod=readonly CGO_ENABLED=0" not in code:
        p.append("the build environment must pin GOTOOLCHAIN=local, GOFLAGS=-mod=readonly, CGO_ENABLED=0")
    finals = code[code.index("FROM ${BASE_REF}"):] if "FROM ${BASE_REF}" in code else ""
    copies = re.findall(r"(?m)^COPY .*$", finals)
    if copies != ["COPY --from=build --chown=0:0 --chmod=0755 /out/gosu /usr/local/bin/gosu"] or re.search(r"(?m)^(RUN|ADD|USER|ENTRYPOINT|CMD|ENV|VOLUME|EXPOSE|WORKDIR) ", finals):
        p.append("the final stage may only COPY the rebuilt gosu (root:root 0755) and add labels")
    return p


def unchanged_problems(repo=REPO):
    """The runtime pin, pending disposition and scanner/evaluator are not changed by this work."""
    p = []
    try:
        disp = json.loads(read(os.path.join(repo, DISPOSITION)).decode("utf-8"))
    except (OSError, ValueError):
        return ["the image disposition cannot be read"]
    if disp.get("status") != "PENDING_OWNER_IMAGE_SELECTION" or disp.get("fixture_creation_permitted") is not False \
            or disp.get("image_index") is not None or disp.get("exception") is not None or disp.get("owner_decision") is not None:
        p.append("the image disposition must stay PENDING_OWNER_IMAGE_SELECTION with no image, exception or decision and fixture creation denied")
    return p



# ======================================================================================================
# Pure analysis helpers (offline-testable on synthetic archives and byte strings)
# ======================================================================================================
NEW_LABELS = {"org.agentplane.rebuild": "P2-T3-image-rebuild-r4",
              "org.agentplane.rebuild.gosu-commit": "29b939aa5bd4dc588af765b8248f6e39150d2565",
              "org.agentplane.rebuild.go-version": "go1.27.5"}
CFG_KEYS = ("Env", "Cmd", "Entrypoint", "User", "Volumes", "ExposedPorts", "WorkingDir", "StopSignal", "Healthcheck", "OnBuild", "Shell")
GOSU_PATH = "usr/local/bin/gosu"
MAX_BINARY = 64 << 20
MAX_LAYER_SCAN = 1 << 30
ELF_MACHINE = {"amd64": 0x3E, "arm64": 0xB7}


def norm_cfg(cfg):
    cfg = cfg if isinstance(cfg, dict) else {}
    return {k: cfg[k] for k in CFG_KEYS if cfg.get(k)}


def go_sum_lines(repo=REPO):
    """The archive's own module sums, as {(module, version): h1 hash}."""
    import io
    raw = read(os.path.join(repo, PROVENANCE, "gosu-source.tar.gz"))
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as t:
        text = t.extractfile("gosu-1.20/go.sum").read().decode("utf-8")
    out = {}
    for line in text.splitlines():
        mod, ver, h = line.split()
        if not ver.endswith("/go.mod"):
            out[(mod, ver)] = h
    return out


def binary_problems(data, arch, sums):
    """The rebuilt gosu must be a static native ELF carrying the intact, unstripped Go build record of the approved build."""
    p = []
    if len(data) < 64 or data[:4] != b"\x7fELF" or data[4] != 2 or data[5] != 1:
        return ["the rebuilt gosu is not a 64-bit little-endian ELF executable"]
    if int.from_bytes(data[18:20], "little") != ELF_MACHINE.get(arch):
        p.append("the ELF machine type is not native %s" % arch)
    phoff, phentsize, phnum = int.from_bytes(data[32:40], "little"), int.from_bytes(data[54:56], "little"), int.from_bytes(data[56:58], "little")
    if phentsize < 56 or phoff + phentsize * phnum > len(data):
        p.append("the ELF program headers are malformed")
    else:
        types = {int.from_bytes(data[phoff + i * phentsize:phoff + i * phentsize + 4], "little") for i in range(phnum)}
        if 3 in types or 2 in types:
            p.append("the binary is dynamically linked (PT_INTERP/PT_DYNAMIC present); a CGO_ENABLED=0 static build is required")
    if b"\xff Go buildinf:" not in data:
        p.append("the Go build information is missing (stripped or not a Go binary)")
    want = [b"go1.27.5", b"path\tgithub.com/tianon/gosu", b"build\t-buildmode=exe", b"build\t-trimpath=true", b"build\tCGO_ENABLED=0",
            b"build\tGOOS=linux", ("build\tGOARCH=%s" % arch).encode()]
    for (mod, ver), h in sorted(sums.items()):
        want.append(("dep\t%s\t%s\t%s" % (mod, ver, h)).encode())
    for w in want:
        if w not in data:
            p.append("the Go build information lacks %r" % w.decode("ascii", "replace"))
    for bad in (b"vcs.revision", b"-ldflags", b"vcs.modified", b"build\tCGO_ENABLED=1"):
        if bad in data:
            p.append("the Go build information contains %r, which the approved build cannot produce" % bad.decode())
    if b"dep\t" in data:
        deps = set(re.findall(rb"dep\t(\S+)\t(\S+)\t", data))
        expected = {(m.encode(), v.encode()) for (m, v) in sums}
        if deps != expected:
            p.append("the module graph differs from the approved closure: %s" % sorted(d[0].decode("ascii", "replace") for d in deps ^ expected))
    return p


def open_layer_tar(blob_fh):
    head = blob_fh.read(2)
    blob_fh.seek(0)
    return tarfile.open(fileobj=blob_fh, mode="r:gz" if head == b"\x1f\x8b" else "r:")


NEW_LAYER_DIRS = ("usr", "usr/local", "usr/local/bin")
# The only spellings a new-layer entry may have, matched on the raw header name: no normalization can turn another into these.
NEW_LAYER_SPELLINGS = {(prefix + name + slash).encode(): name for prefix in ("", "./")
                       for name, slash in [(d, "/") for d in NEW_LAYER_DIRS] + [(GOSU_PATH, "")]}


TIMESTAMP = re.compile(r"[0-9]{1,12}(\.[0-9]{1,9})?")


def _exact_mtime(m):
    """The member's mtime without float rounding: the PAX text when present, else the integer header field."""
    text = m.pax_headers.get("mtime")
    if text is None:
        return decimal.Decimal(m.mtime) if type(m.mtime) is int and m.mtime >= 0 else None
    return decimal.Decimal(text) if TIMESTAMP.fullmatch(text) else None


def _directory_metadata(m):
    return {"mode": m.mode & 0o7777, "uid": m.uid, "gid": m.gid, "mtime": _exact_mtime(m)}


def _directory_allowed(was, now, window):
    """Mode, uid and gid exactly as the base proves them; mtime either the base's or inside the recorded build (S, E)."""
    if was is None or now["mtime"] is None or any(was[k] != now[k] for k in ("mode", "uid", "gid")):
        return False
    # S <= M < E + 1: both ledger stamps are truncated to the second.
    return now["mtime"] == was["mtime"] or (window is not None and window[0] <= now["mtime"] < window[1] + 1)


def _show(meta):
    return None if meta is None else "mode %o uid %d gid %d mtime %s" % (meta["mode"], meta["uid"], meta["gid"], meta["mtime"])


def base_directory_metadata(layer_files):
    """The effective metadata of the directories above gosu after applying the base layers in order. A directory that is
    absent, deleted, replaced by a non-directory or carries extended attributes, other PAX records or an unreadable
    timestamp is left out, so it can prove nothing."""
    known = {}
    for fh in layer_files:
        removed, added = set(), {}
        with tarfile.open(fileobj=fh, mode="r|*") as t:
            for m in t:
                name = posixpath.normpath("/" + m.name).lstrip("/")
                head, _, tail = name.rpartition("/")
                if tail == ".wh..wh..opq":
                    removed.update(d for d in NEW_LAYER_DIRS if not head or d.startswith(head + "/"))
                elif tail.startswith(".wh."):
                    target = posixpath.join(head, tail[4:])
                    removed.update(d for d in NEW_LAYER_DIRS if d == target or d.startswith(target + "/"))
                elif name in NEW_LAYER_DIRS:
                    proved = m.isdir() and set(m.pax_headers) <= {"mtime", "atime", "ctime"} and _exact_mtime(m) is not None
                    added[name] = _directory_metadata(m) if proved else None
                    if not m.isdir():
                        removed.update(d for d in NEW_LAYER_DIRS if d.startswith(name + "/"))
        for d in removed:
            known.pop(d, None)
        known.update(added)
    return {d: v for d, v in known.items() if v is not None}


def new_layer_problems(blob_fh, arch, sums, base_dirs=None, window=None):
    """The single new layer must hold exactly /usr/local/bin/gosu (root:root 0755, regular, not setuid) and, optionally,
    its parent directories with the mode and ownership they have in the base and either the base's mtime or one inside the
    successful build's recorded `window`. Returns (problems, binary_bytes_or_None)."""
    import io
    p, binary = [], None
    try:
        data = blob_fh.read()
        if data[:2] == b"\x1f\x8b":
            z = zlib.decompressobj(31)
            data = z.decompress(data, MAX_LAYER_SCAN)
            if not z.eof:
                return ["the new layer is truncated or unreasonably large"], None
        p.extend("the new layer " + x for x in tar_layout_problems(io.BytesIO(data)))
        t = open_layer_tar(io.BytesIO(data))
    except (tarfile.TarError, OSError, EOFError, zlib.error) as exc:
        return p + ["the new layer cannot be read: %s" % exc], None
    with t:
        files, total, seen = [], 0, set()
        for m in t:
            raw = data[m.offset_data - BLOCK:m.offset_data - BLOCK + 100].split(b"\0", 1)[0]
            total += m.size
            if total > MAX_LAYER_SCAN:
                return p + ["the new layer is unreasonably large"], None
            if raw.startswith(b".wh.") or b"/.wh." in raw:
                p.append("the new layer contains a whiteout %r: nothing may be deleted" % raw)
                continue
            name = NEW_LAYER_SPELLINGS.get(raw)
            if name is None or m.isdir() != (name in NEW_LAYER_DIRS) or not (m.isdir() or m.isreg()):
                p.append("the new layer contains %r, but only %s and its parent directories may appear" % (raw, GOSU_PATH))
                continue
            if name in seen:
                p.append("the new layer lists %r more than once" % name)
            seen.add(name)
            if m.isdir():
                was, now = (base_dirs or {}).get(name), _directory_metadata(m)
                if set(m.pax_headers) - {"mtime"}:
                    p.append("the new layer's directory %r carries metadata beyond a modification time" % name)
                if not _directory_allowed(was, now, window):
                    p.append("the new layer's directory %r is %s, which the base (%s) and the build window %s do not allow" % (
                        name, _show(now), _show(was), window))
                continue
            files.append(m)
            if m.uid != 0 or m.gid != 0 or m.mode & 0o7777 != 0o755:
                p.append("the rebuilt gosu is uid %s gid %s mode %o, want 0:0 0755 (no setuid/setgid)" % (m.uid, m.gid, m.mode & 0o7777))
            if m.size > MAX_BINARY:
                p.append("the rebuilt gosu is unreasonably large")
            else:
                binary = t.extractfile(m).read()
        if len(files) != 1:
            p.append("the new layer must contain exactly one file (%s), found %d" % (GOSU_PATH, len(files)))
    if binary is not None:
        p.extend(binary_problems(binary, arch, sums))
    return p, binary


MAX_ARCHIVE = 1 << 30
MAX_METADATA = 64 << 10
BLOCK = 512
OCI_INDEX = "application/vnd.oci.image.index.v1+json"
MANIFEST_TYPES = ("application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json")
CONFIG_TYPES = ("application/vnd.oci.image.config.v1+json", "application/vnd.docker.container.image.v1+json")
PLAIN_LAYER_TYPES = ("application/vnd.oci.image.layer.v1.tar", "application/vnd.docker.image.rootfs.diff.tar")
LAYER_TYPES = PLAIN_LAYER_TYPES + ("application/vnd.oci.image.layer.v1.tar+gzip", "application/vnd.docker.image.rootfs.diff.tar.gzip")


def _zero(data):
    return data.count(0) == len(data)


def _pax_problem(data):
    """A PAX extended header may only refine timestamps; any other record is an unparsed payload."""
    seen = set()
    while data:
        head, sp, _ = data.partition(b" ")
        if not sp or not head.isdigit() or head.startswith(b"0") or int(head) > len(data):
            return "a malformed PAX record"
        record, data = data[:int(head)], data[int(head):]
        m = re.fullmatch(rb"[0-9]+ (mtime|atime|ctime)=[0-9]{1,12}(\.[0-9]{1,9})?\n", record)
        if not m or m.group(1) in seen:
            return "a PAX record other than a single timestamp"
        seen.add(m.group(1))
    return None


def tar_layout_problems(fh):
    """Account for every byte of a tar stream: each is a validated header field, a member's data or zero padding. tarfile
    alone stops at the first end marker and ignores padding, spare header fields and most PAX records."""
    fh.seek(0, os.SEEK_END)
    size = fh.tell()
    fh.seek(0)
    pax_name = None
    while True:
        h = fh.read(BLOCK)
        if len(h) != BLOCK:
            return ["ends without the end-of-archive marker (truncated)"]
        if _zero(h):
            second = fh.read(BLOCK)
            if len(second) != BLOCK or not _zero(second):
                return ["does not end with two zero blocks, or holds data after the first"]
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                if not _zero(chunk):
                    return ["holds non-padding bytes after the logical end of the tar (trailing data or a concatenated archive)"]
            return ["has a PAX header with no member"] if pax_name is not None else []
        strings = (h[0:100], h[157:257], h[265:297], h[297:329], h[345:500])
        if any(not _zero(f[f.find(b"\0"):]) for f in strings if b"\0" in f) or not _zero(h[500:]):
            return ["has a header with bytes hidden after a string field"]
        numbers = (h[100:108], h[108:116], h[116:124], h[124:136], h[136:148], h[148:156], h[329:337], h[337:345])
        if any(not re.fullmatch(rb" *[0-7]*[ \0]*", f) for f in numbers) or h[257:265] not in (b"ustar\x0000", b"ustar  \x00"):
            return ["has a header that is not a plain ustar header"]
        value = lambda f: int(f.strip(b" \0") or b"0", 8)
        if value(h[148:156]) != sum(h[:148]) + 8 * 32 + sum(h[156:]):
            return ["has a header with a wrong checksum"]
        name, kind, length = h[0:100].rstrip(b"\0"), h[156:157], value(h[124:136])
        if kind not in (b"0", b"\0", b"5", b"x"):
            return ["has a link or special member, or an extension header: %r" % name]
        if not _zero(h[157:257]) or not _zero(h[345:500]) or value(h[329:337]) or value(h[337:345]) \
                or any(f.rstrip(b"\0") not in (b"", b"root") for f in (h[265:297], h[297:329])):
            return ["has unexpected link, owner-name, device or prefix bytes in the header of %r" % name]
        if (kind == b"5" and length) or (kind == b"x" and (length > 4096 or pax_name is not None)) or length > size - fh.tell():
            return ["has an impossible or truncated member %r" % name]
        if pax_name is not None:
            head, _, tail = name.rstrip(b"/").rpartition(b"/")
            if pax_name not in (b"././@PaxHeader", (head + b"/" if head else b"") + b"PaxHeaders.0/" + tail):
                return ["has a PAX header with an unexpected name"]
        pax_name = None
        pad = -length % BLOCK
        if kind == b"x":
            bad = _pax_problem(fh.read(length))
            if bad:
                return ["has " + bad]
            pax_name = name
        else:
            fh.seek(length, os.SEEK_CUR)
        if len(padding := fh.read(pad)) != pad or not _zero(padding):
            return ["has non-zero or truncated padding after %r" % name]


def strict_json(raw):
    """Metadata parses with nothing left over: bounded, and no duplicate key that a parser would silently drop."""
    def unique(pairs):
        d = dict(pairs)
        if len(d) != len(pairs):
            raise ValueError("duplicate JSON key")
        return d
    if len(raw) > MAX_METADATA:
        raise ValueError("oversized metadata file")
    return json.loads(raw.decode("utf-8"), object_pairs_hook=unique)


def _fields(obj, required, optional=()):
    return isinstance(obj, dict) and set(required) <= set(obj) <= set(required) | set(optional)


def _descriptor(obj, types, optional=()):
    return _fields(obj, ("mediaType", "digest", "size"), optional) and obj["mediaType"] in types \
        and bool(DIGEST.fullmatch(str(obj["digest"]))) and type(obj["size"]) is int


def index_problems(index, arch, output_tag):
    ref, tag = "docker.io/" + output_tag, output_tag.rsplit(":", 1)[1]
    if not _fields(index, ("schemaVersion", "manifests"), ("mediaType",)) or index["schemaVersion"] != 2 \
            or index.get("mediaType", OCI_INDEX) != OCI_INDEX or not isinstance(index["manifests"], list) or len(index["manifests"]) != 1:
        return ["index.json is not an OCI index of exactly one image manifest with only the permitted fields"]
    m = index["manifests"][0]
    if not _descriptor(m, MANIFEST_TYPES, ("annotations", "platform")):
        return ["index.json's descriptor is not a plain image manifest descriptor (an index or unknown fields are refused)"]
    ann = m.get("annotations", {})
    if not _fields(ann, (), ("io.containerd.image.name", "org.opencontainers.image.ref.name")) \
            or ann.get("io.containerd.image.name", ref) != ref or ann.get("org.opencontainers.image.ref.name", tag) != tag:
        return ["index.json carries annotations other than the output tag"]
    plat = m.get("platform", {"os": "linux", "architecture": arch})
    if not _fields(plat, ("os", "architecture"), ("variant",)) or plat["os"] != "linux" or plat["architecture"] != arch \
            or plat.get("variant", "v8") != "v8":
        return ["index.json names another platform"]
    return []


def manifest_problems(man):
    if not _fields(man, ("schemaVersion", "config", "layers"), ("mediaType",)) or man["schemaVersion"] != 2 \
            or man.get("mediaType", MANIFEST_TYPES[0]) not in MANIFEST_TYPES or not _descriptor(man["config"], CONFIG_TYPES) \
            or not isinstance(man["layers"], list) or not all(_descriptor(l, LAYER_TYPES) for l in man["layers"]):
        return ["the image manifest has fields or media types outside the permitted schema"]
    return []


def docker_manifest_problems(entry, output_tag, layers):
    """manifest.json: only the output tag and, if present, LayerSources restating the layers actually verified."""
    if not _fields(entry, ("Config", "RepoTags", "Layers"), ("LayerSources",)):
        return ["manifest.json has fields outside the permitted schema"]
    p = []
    if entry["RepoTags"] != (None if output_tag is None else [output_tag]):
        p.append("manifest.json tags %r, not exactly the output tag" % (entry["RepoTags"],))
    sources = entry.get("LayerSources", {})
    actual = {"sha256:" + l["uncompressed_sha256"]: l for l in layers}
    if not isinstance(sources, dict) or not all(
            k in actual and _descriptor(v, PLAIN_LAYER_TYPES) and v["digest"] == k and v["size"] == actual[k]["bytes"]
            and actual[k]["sha256"] == actual[k]["uncompressed_sha256"] for k, v in sources.items()):
        p.append("manifest.json's LayerSources do not restate the archived layers")
    return p


def _digest_of(data):
    return "sha256:" + sha(data)


def _stream_hashes(fh, gz):
    """(raw sha256, raw size, uncompressed sha256, framing problem) of a blob; the uncompressed hash is the diff_id. A gzip
    blob must be one plain member: header fields and trailing members are bytes the diff_id does not cover."""
    import hashlib
    raw, size = hashlib.sha256(), 0
    fh.seek(0)
    for chunk in iter(lambda: fh.read(1 << 20), b""):
        raw.update(chunk)
        size += len(chunk)
    if not gz:
        return raw.hexdigest(), size, raw.hexdigest(), None
    fh.seek(0)
    unc, z, problem = hashlib.sha256(), zlib.decompressobj(31), None
    head = fh.read(4)
    if len(head) < 4 or head[3]:
        problem = "carries optional gzip header fields"
    fh.seek(0)
    for chunk in iter(lambda: fh.read(1 << 20), b""):
        while chunk and not z.eof:
            unc.update(z.decompress(chunk, 1 << 20))
            chunk = z.unconsumed_tail
        if z.eof and (chunk or z.unused_data):
            problem = "holds bytes after its gzip stream"
    while not z.eof:
        more = z.decompress(b"", 1 << 20)
        if not more:
            raise EOFError("truncated gzip layer")
        unc.update(more)
    return raw.hexdigest(), size, unc.hexdigest(), problem


_LEGACY = None


def legacy():
    """The compatibility-record model, loaded by path (the harness runs with -I)."""
    global _LEGACY
    if _LEGACY is None:
        spec = importlib.util.spec_from_file_location("moby_legacy_config", os.path.join(HERE, "legacy_config.py"))
        _LEGACY = importlib.util.module_from_spec(spec)
        sys.modules["moby_legacy_config"] = _LEGACY
        spec.loader.exec_module(_LEGACY)
    return _LEGACY


def profile_shape_problems(index, man, entry, layers, names, probe=False):
    """The exact metadata shape of the one supported export (classic Moby save), narrower than what the parser can read.
    The probe saves by digest reference, which the exporter writes with no tag, annotation or repositories file."""
    p = []
    desc, ref = index["manifests"][0], "docker.io/" + OUTPUT_TAG
    notes = {} if probe else {"annotations": {"io.containerd.image.name": ref,
                                             "org.opencontainers.image.ref.name": OUTPUT_TAG.rsplit(":", 1)[1]}}
    if index.get("mediaType") != OCI_INDEX or set(desc) != {"mediaType", "digest", "size", *notes} \
            or desc["mediaType"] != MANIFEST_TYPES[0] or desc.get("annotations") != notes.get("annotations"):
        p.append("index.json is not the supported profile's single manifest descriptor")
    if man.get("mediaType") != MANIFEST_TYPES[0] or man["config"]["mediaType"] != CONFIG_TYPES[0] \
            or any(l["mediaType"] != PLAIN_LAYER_TYPES[0] for l in man["layers"]):
        p.append("the image manifest does not use the supported profile's OCI media types with plain tar layers")
    sources = (entry or {}).get("LayerSources")
    if not isinstance(sources, dict) or set(sources) != {"sha256:" + l["uncompressed_sha256"] for l in layers} \
            or any(not isinstance(v, dict) or v.get("mediaType") != PLAIN_LAYER_TYPES[0] for v in sources.values()):
        p.append("manifest.json's LayerSources do not name every layer exactly")
    for need in ("manifest.json",) if probe else ("manifest.json", "repositories"):
        if need not in names:
            p.append("the supported profile always writes %s" % need)
    if probe and "repositories" in names:
        p.append("an export by digest reference has no repositories file")
    return p


def probe_epoch(names, referenced, blob):
    """The daemon's epoch form, read from the one record that has no parent; every record is then derived from it."""
    found = set()
    for name, member in names.items():
        if not name.startswith("blobs/sha256/") or name in referenced or member.size > MAX_METADATA:
            continue
        try:
            record = json.loads(blob(name).read())
        except ValueError:
            continue
        if isinstance(record, dict) and "parent" not in record and isinstance(record.get("created"), str):
            found.add(record["created"])
    return found.pop() if len(found) == 1 else None


def analyze_archive(path, arch, base_config, sums, image_id=None, output_tag=OUTPUT_TAG, profile=True, window=None, epoch=None,
                    probe=False):
    """Validate a `docker save` archive without extracting it: the complete member inventory, every blob's real hashes and
    sizes against its descriptors and the config's diff_ids, the preserved base chain, the single new layer and (when given)
    the archive config's digest against the inspected/scanned image ID. With `profile` (always, in production) only the
    supported classic-Moby save is accepted, including its exactly derived compatibility records; profile=False exists for
    unit tests of the broader parser and clears nothing. `epoch` is the daemon's rendering of the Unix epoch.

    With `probe`, the archive is the digest-reference export of the compiler image: `base_config` is that image's exact
    config bytes, the epoch form is read from its records, and there is no new layer to judge. Returns (record, problems)."""
    import hashlib
    p, rec = [], {"archive_sha256": None, "archive_bytes": None}
    try:
        rec["archive_bytes"] = os.path.getsize(path)
        h = hashlib.sha256()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        rec["archive_sha256"] = h.hexdigest()
    except OSError as exc:
        return rec, ["the archive cannot be read: %s" % exc]
    if rec["archive_bytes"] > MAX_ARCHIVE:
        p.append("the archive exceeds the 1 GiB limit")
    t = None
    try:
        with open(path, "rb") as fh:
            p.extend("the archive " + x for x in tar_layout_problems(fh))
        t = tarfile.open(path, "r:")
        members = t.getmembers()
    except (tarfile.TarError, OSError, EOFError) as exc:
        if t is not None:
            t.close()
        return rec, p + ["the archive is not a readable, complete tar: %s" % exc]
    with t:
        names, dirs = {}, set()
        for m in members:
            name = m.name.rstrip("/")
            if not name or name.startswith("/") or ".." in name.split("/") or name.startswith("./"):
                p.append("the archive has an unsafe member name %r" % m.name)
            elif name in names or name in dirs:
                p.append("the archive lists %r more than once" % name)
            elif m.isdir():
                dirs.add(name)
            elif m.isreg():
                names[name] = m
            else:
                p.append("the archive member %r is a link or special file" % m.name)
        rec["inventory"] = sorted(names)

        def blob(name):
            return t.extractfile(names[name])

        try:
            referenced, expect = set(), {}          # expect[name] = (descriptor digest, descriptor size) where a descriptor exists
            docker_entry = None
            if "index.json" in names and "oci-layout" in names:
                rec["format"] = "oci-layout"
                root_files = {"index.json", "oci-layout", "manifest.json"} | ({"repositories"} if "manifest.json" in names else set())
                iraw = blob("index.json").read()
                rec["index_sha256"] = sha(iraw)
                index = strict_json(iraw)
                bad_index = index_problems(index, arch, output_tag)
                if bad_index:
                    return rec, p + bad_index
                if strict_json(blob("oci-layout").read()) != {"imageLayoutVersion": "1.0.0"}:
                    p.append("oci-layout is not exactly the 1.0.0 layout marker")
                desc = index["manifests"][0]
                mname = "blobs/sha256/" + desc["digest"].split(":", 1)[1]
                expect[mname] = (desc["digest"], desc["size"])
                mraw = blob(mname).read()
                man = strict_json(mraw)
                if "manifests" in man:
                    return rec, p + ["the archive's top descriptor is an index, not a single native image manifest"]
                p.extend(manifest_problems(man))
                cfg_name = "blobs/sha256/" + man["config"]["digest"].split(":", 1)[1]
                expect[cfg_name] = (man["config"]["digest"], man["config"].get("size"))
                layer_names = []
                for l in man["layers"]:
                    ln = "blobs/sha256/" + l["digest"].split(":", 1)[1]
                    layer_names.append(ln)
                    expect[ln] = (l["digest"], l.get("size"))
                referenced |= {mname, cfg_name, *layer_names}
                rec.update(manifest_digest=desc["digest"], config_descriptor=man["config"]["digest"], layer_descriptors=[l["digest"] for l in man["layers"]])
                if "manifest.json" in names:                    # Docker also writes its own manifest: it must agree
                    dm = strict_json(blob("manifest.json").read())
                    if not isinstance(dm, list) or len(dm) != 1 or dm[0].get("Config") != cfg_name or list(dm[0].get("Layers", [])) != layer_names:
                        p.append("manifest.json disagrees with the OCI manifest about the config or layers")
                    else:
                        docker_entry = dm[0]
            elif "manifest.json" in names:
                rec["format"] = "docker-archive"
                root_files = {"manifest.json", "repositories"}
                mraw = blob("manifest.json").read()
                rec["manifest_json_sha256"] = sha(mraw)
                man = strict_json(mraw)
                if not isinstance(man, list) or len(man) != 1:
                    return rec, p + ["the archive must hold exactly one image"]
                docker_entry = man[0]
                cfg_name, layer_names = man[0]["Config"], list(man[0]["Layers"])
                referenced |= {cfg_name, *layer_names}
            else:
                return rec, p + ["the archive has neither an OCI index nor a Docker manifest"]
            for name in sorted(referenced):
                if name not in names:
                    return rec, p + ["the archive lacks the referenced file %r" % name]
            if len(set(layer_names)) != len(layer_names):
                p.append("the manifest references a layer more than once")
            sidecars = []
            if profile:
                if rec["format"] != "oci-layout":
                    return rec, p + ["only the supported classic Moby save with its OCI metadata is accepted"]
                if names[cfg_name].size > MAX_METADATA:
                    return rec, p + ["the config exceeds the metadata ceiling"]
                if probe:
                    if len(layer_names) < 2:
                        return rec, p + ["a single-layer image shows nothing about the non-final records"]
                    epoch = probe_epoch(names, referenced, blob)
                    if epoch is None:
                        return rec, p + ["the probe does not show one epoch form in its parentless record"]
                    rec["epoch"] = epoch
                try:
                    sidecars = legacy().legacy_records(blob(cfg_name).read(), legacy().EPOCH if epoch is None else epoch)
                except legacy().Unreproducible as exc:
                    p.append("the compatibility records cannot be reproduced: %s" % exc)
                matched = 0
                for side in sidecars:
                    member = names.get(side["path"])
                    if member is None:
                        p.append("the archive lacks the compatibility record of layer %d" % side["layer_index"])
                    elif member.size != side["bytes"] or blob(side["path"]).read() != side["text"].encode("utf-8"):
                        p.append("the compatibility record of layer %d is not the derived bytes" % side["layer_index"])
                    else:
                        matched += 1
                if sidecars and matched == len(sidecars):
                    rec["sidecars"] = sidecars          # only verified text enters the evidence, where gitleaks clears it
            allowed = referenced | root_files | {side["path"] for side in sidecars}
            for name in sorted(set(names) - allowed):
                p.append("the archive holds %r, which the image does not reference (unreferenced payload)" % name)
            for d in sorted(dirs):
                if not any(a == d or a.startswith(d + "/") for a in allowed):
                    p.append("the archive holds the directory %r that leads to no referenced file" % d)
            if profile and names[cfg_name].size > MAX_METADATA:
                return rec, p + ["the config exceeds the metadata ceiling"]
            craw = blob(cfg_name).read()
            rec["config_sha256"] = sha(craw)
            cfg = json.loads(craw)
            if cfg_name in expect and expect[cfg_name] != (_digest_of(craw), len(craw)):
                p.append("the config blob does not match its descriptor digest and size")
            if rec["format"] == "oci-layout" and expect.get(mname) != (_digest_of(mraw), len(mraw)):
                p.append("the image manifest blob does not match its descriptor digest and size")
            diff_ids = (cfg.get("rootfs") or {}).get("diff_ids") or []
            layers = []
            for k, ln in enumerate(layer_names):
                with blob(ln) as fh:
                    head = fh.read(2)
                    rawh, size, unch, framing = _stream_hashes(fh, head == b"\x1f\x8b")
                if framing:
                    p.append("layer blob %s %s" % (ln, framing))
                layers.append({"name": ln, "sha256": rawh, "bytes": size, "uncompressed_sha256": unch})
                if ln in expect and expect[ln] != ("sha256:" + rawh, size):
                    p.append("layer blob %s does not match its descriptor digest and size" % ln)
                if k >= len(diff_ids) or diff_ids[k] != "sha256:" + unch:
                    p.append("layer %d's actual uncompressed content (sha256:%s) is not its config diff_id %s" % (k, unch, diff_ids[k] if k < len(diff_ids) else None))
            rec["layers"] = layers
            if profile:
                p.extend(profile_shape_problems(index, man, docker_entry, layers, names, probe))
            if docker_entry is not None:
                p.extend(docker_manifest_problems(docker_entry, None if probe else output_tag, layers))
            if "repositories" in names and "repositories" in root_files:      # moby: {name: {tag: hex of the top diff_id}}
                name, tag = output_tag.rsplit(":", 1)
                top = str(diff_ids[-1]).split(":", 1)[-1] if diff_ids else None
                if strict_json(blob("repositories").read()) != {name: {tag: top}}:
                    p.append("repositories is not exactly the output tag naming the top layer")
        except (KeyError, ValueError, TypeError, AttributeError, IndexError, tarfile.TarError, OSError, EOFError, zlib.error) as exc:
            return rec, p + ["the archive structure is not valid: %s: %s" % (type(exc).__name__, exc)]
        if probe:
            rec["diff_ids"] = diff_ids
            if craw != base_config:
                p.append("the probed config is not the scanned compiler image's config")
            if len(layer_names) != len(diff_ids):
                p.append("the probe does not hold every layer of the compiler image")
            if cfg.get("architecture") != arch or cfg.get("os") != "linux":
                p.append("the probed image is not native linux/%s" % arch)
            return rec, p
        base_ids = (base_config.get("rootfs") or {}).get("diff_ids") or []
        rec["diff_ids"] = diff_ids
        if image_id is not None and image_id != "sha256:" + rec["config_sha256"]:
            p.append("the archive's config digest sha256:%s is not the inspected and scanned image ID %s" % (rec["config_sha256"], image_id))
        if diff_ids[:len(base_ids)] != base_ids or len(base_ids) == 0:
            p.append("the base image's layers are not preserved unchanged at the bottom of the rebuilt image")
        if len(diff_ids) != len(base_ids) + 1 or len(layer_names) != len(diff_ids):
            p.append("the rebuilt image must add exactly one layer to the %d base layers (found %d, with %d blobs)" % (len(base_ids), len(diff_ids), len(layer_names)))
        if norm_cfg(cfg.get("config")) != norm_cfg(base_config.get("config")):
            p.append("the entrypoint, command, user, environment, volumes or ports differ from the base image")
        base_labels = dict((base_config.get("config") or {}).get("Labels") or {})
        labels = dict((cfg.get("config") or {}).get("Labels") or {})
        if labels != dict(base_labels, **NEW_LABELS):
            p.append("the labels differ from the base image plus the three provenance labels")
        if cfg.get("architecture") != arch or cfg.get("os") != "linux":
            p.append("the rebuilt image is not native linux/%s" % arch)
        if len(layer_names) == len(base_ids) + 1:
            import io
            try:
                base_dirs = base_directory_metadata(blob(ln) for ln in layer_names[:-1])
            except (tarfile.TarError, OSError, EOFError, ValueError, zlib.error) as exc:
                base_dirs, _ = {}, p.append("the base layers cannot be read: %s: %s" % (type(exc).__name__, exc))
            with blob(layer_names[-1]) as fh:
                lp, binary = new_layer_problems(io.BytesIO(fh.read()), arch, sums, base_dirs, window)
            p.extend(lp)
            if binary is not None:
                rec["binary_sha256"] = sha(binary)
                rec["binary_bytes"] = len(binary)
    return rec, p


def load_compiler(repo, plat, doc):
    """(config bytes, image ID) of the pinned compiler, from the committed provenance."""
    raw = read(os.path.join(repo, PROVENANCE, "golang-%s-config.json" % ARCH[plat]))
    image_id = doc["golang"]["platforms"][plat]["config"]
    if "sha256:" + sha(raw) != image_id:
        raise ValueError("the committed compiler config is not the pinned image")
    return raw, image_id


def probe_argv(doc, plat, private_dir):
    return ["docker", "save", "--output", os.path.join(private_dir, "exporter-probe-%s.tar" % plat.replace("/", "-")),
            pg_view(doc, "golang", plat)[0]["reference"]]


RECEIPT_KEYS = ("argv", "endpoint", "platform", "archive_bytes", "archive_sha256", "config_sha256", "epoch", "diff_ids", "sidecars")


def receipt_digest(receipt):
    return sha(json.dumps(receipt, sort_keys=True, separators=(",", ":")).encode())


def probe_receipt_problems(receipt, repo, plat, doc, private_dir, endpoint_log):
    """Re-derive what a downloaded receipt can be checked against. The probe archive is deleted by design, so its byte
    count and digest are the run's own report."""
    if not isinstance(receipt, dict) or set(receipt) != set(RECEIPT_KEYS):
        return ["the exporter probe receipt is missing or has other fields"]
    try:
        raw, _ = load_compiler(repo, plat, doc)
        records = legacy().legacy_records(raw, receipt["epoch"])
    except (OSError, ValueError) as exc:
        return ["the exporter probe cannot be re-derived: %s" % exc]
    p = []
    want = {"argv": probe_argv(doc, plat, private_dir), "platform": plat, "config_sha256": sha(raw),
            "diff_ids": json.loads(raw)["rootfs"]["diff_ids"], "sidecars": records}
    p.extend("the exporter probe receipt's %s is not the derived value" % k for k, v in want.items() if receipt[k] != v)
    if len(records) < 2:
        p.append("the compiler image has no non-final record to observe")
    endpoint = receipt["endpoint"]
    if not isinstance(endpoint, str) or not re.fullmatch(r"unix://(/[^\s\0]+)", endpoint) \
            or (endpoint_log is not None and endpoint_log.decode("utf-8", "replace").strip() != endpoint):
        p.append("the exporter probe receipt names another or no local daemon endpoint")
    if type(receipt["archive_bytes"]) is not int or not 0 < receipt["archive_bytes"] <= MAX_ARCHIVE \
            or not re.fullmatch(r"[0-9a-f]{64}", str(receipt["archive_sha256"])):
        p.append("the exporter probe receipt lacks a bounded archive size and digest")
    return p


def load_base_config(repo, plat):
    """The pinned base image config (committed provenance bytes, already identity-checked by input_problems)."""
    return json.loads(read(os.path.join(repo, PROVENANCE, "postgres-%s-config.json" % ARCH[plat])).decode("utf-8"))


# ======================================================================================================
# The native build-and-scan lifecycle (hosted use only; every command goes through its own allowlist)
# ======================================================================================================
REBUILD_TOOLS = ("git", "trivy", "uname", "docker", "scan-mock-image.sh")
REBUILD_DOCKER = (("context", "inspect"), ("version",), ("info",), ("pull",), ("image", "inspect"), ("manifest", "inspect"), ("build",),
                  ("save",))
FORBIDDEN_DOCKER = ("create", "run", "start", "exec", "stop", "rm", "kill", "restart", "rmi", "prune", "cp", "commit", "load", "push",
                    "login", "tag", "exec", "attach", "container", "buildx", "builder", "system", "network", "volume", "compose")
REBUILD_SOURCE_FILES = (
    "scripts/budget-image-rebuild/rebuild.py", "scripts/budget-image-rebuild/legacy_config.py",
    "scripts/budget-image-rebuild/inputs.json", "scripts/budget-image-rebuild/Dockerfile",
    "scripts/test-budget-store.py", "scripts/budget-store-pins.json", "scripts/scan-mock-image.sh", "scripts/lib/owned_process.py",
    "scripts/lib/owned_workdir.py", "scripts/lib/evaluate_trivy.py", "agents/plans/P2-T3-image-disposition.json", PLAN_FILE,
    "agents/plans/P2-T3-r4-provenance/INDEX.json", AMENDMENT_FILE, AMENDMENT2_FILE, PROFILE_PROVENANCE,
)
STEP_COMPILER_SCAN, STEP_BUILD, STEP_SAVE, STEP_FINAL_SCAN = "scan-compiler", "build-final", "export-archive", "scan-final"
STEP_PROBE = "exporter-probe"
REQUIRED_MIN = ("RESULT.json", "commands.json", "source.json", "tools.json", "inputs-observed.json", "compiler-observed.json",
                "image-gate-compiler.json", "scan-compiler/trivy-report.json", "scan-compiler/trivy-version.json", "scan-compiler/scan.log")
REQUIRED_BUILT = ("exporter-probe.json", "build.json", "final-observed.json", "image-gate-final.json", "build/build.log",
                  "scan-final/trivy-report.json", "scan-final/trivy-version.json", "scan-final/scan.log")
SIZE_LIMIT_EVIDENCE = 256 << 20
PROBE_TIMEOUT = 100                         # amendment 2, inside the 480 s compiler phase
BUILD_TIMEOUT, SAVE_TIMEOUT = 380, 100      # inside the 480 s build/export phase; module-level only so the offline controls can shorten them
BUILD_WINDOW_MAX = 381                      # the approved 380 s command limit plus the recorder's one-second truncation
_BASE = None


def utc_seconds(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value):
        return None
    try:
        return calendar.timegm(time.strptime(value, "%Y-%m-%dT%H:%M:%SZ"))
    except ValueError:
        return None


def build_window(ledger, phases):
    """((S, E) or None, problems) for the one successful build command, after the whole ledger's chronology holds."""
    previous = 0
    for c in ledger:
        start, end = utc_seconds(c.get("started_utc")), utc_seconds(c.get("ended_utc"))
        if start is None or end is None:
            return None, ["the ledger lacks a well-formed start and end time for step %r" % c.get("name")]
        if not previous <= start <= end:
            return None, ["the ledger's times run backwards at step %r" % c.get("name")]
        previous = end
    builds = [c for c in ledger if c.get("name") == STEP_BUILD]
    if len(builds) != 1:
        return None, ["the ledger does not hold exactly one build"]
    b = builds[0]
    if b.get("state") != "REAPED" or b.get("exit_code") != 0 or b.get("escalated") or b.get("timed_out") or b.get("interrupted"):
        return None, ["the build did not end cleanly, so it has no window"]
    start, end = utc_seconds(b["started_utc"]), utc_seconds(b["ended_utc"])
    if end - start > BUILD_WINDOW_MAX:
        return None, ["the build window of %d s is wider than the command limit allows" % (end - start)]
    stamp = lambda name: utc_seconds((((phases or {}).get(name)) or {}).get("started_utc"))
    opened, closed = stamp("build"), stamp("final-scan")
    if opened is None or opened > start or (closed is not None and closed < end):
        return None, ["the build's times disagree with the recorded phases"]
    return (start, end), []


def base():
    """The generic harness module, loaded by path so its permissions and tests are untouched."""
    global _BASE
    if _BASE is None:
        spec = importlib.util.spec_from_file_location("budget_store_harness", os.path.join(REPO, "scripts", "test-budget-store.py"))
        _BASE = importlib.util.module_from_spec(spec)
        sys.modules["budget_store_harness"] = _BASE
        spec.loader.exec_module(_BASE)
    return _BASE


def pg_view(doc, which, plat):
    blk = doc[which]
    ent = blk["platforms"][plat]
    return ({"reference": "%s:%s@%s" % (blk["repository"], blk["tag"], blk["index"]), "repository": blk["repository"],
             "manifest_digest": blk["index"], "children": {pl: e["child"] for pl, e in blk["platforms"].items()}},
            {pl: e["config"] for pl, e in blk["platforms"].items()}, ent)


def docker_command_allowed(name, argv):
    """The buildx queries are the only buildx commands ever admitted, each under its own step and in its exact form."""
    return name in PROFILE_STEPS and list(argv) == profile_argv(name)


def build_argv(doc, plat, ctx):
    """The ONE docker build command this harness may issue. It names the preflighted `default` builder and adds nothing else:
    no cache, output, secret, network or privilege options, and no external frontend."""
    pg, _, _ = pg_view(doc, "postgres", plat)
    go, _, _ = pg_view(doc, "golang", plat)
    return ["docker", "build", "--builder", "default", "--platform", plat, "--no-cache", "--progress=plain", "--file", os.path.join(ctx, "Dockerfile"),
            "--build-arg", "BASE_REF=" + pg["reference"], "--build-arg", "GOLANG_REF=" + go["reference"],
            "--tag", doc["output_tag"], ctx]


def safe_extract_gosu(archive_bytes, dest, top="gosu-1.20", created=None):
    """Validate every member, then write only regular files and directories under `dest`; each created path is appended to
    `created` so cleanup can remove exactly those paths and nothing else."""
    import io
    created = created if created is not None else []
    n = 0
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as t:
        for m in t:
            name = m.name
            if name != top and not name.startswith(top + "/") or ".." in name.split("/") or name.startswith("/"):
                raise ValueError("unsafe archive member %r" % name)
            if m.issym() and name == top + "/.dockerignore" and m.linkname == ".gitignore":
                continue       # the one upstream symlink; it is never materialised and has no part in `go build`
            if not (m.isreg() or m.isdir()):
                raise ValueError("archive member %r is not a regular file or directory" % name)
            n += m.size
            if n > 32 << 20:
                raise ValueError("the source archive expands beyond 32 MiB")
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as t:
        for m in t:
            if m.issym():
                continue
            rel = m.name[len(top):].lstrip("/")
            target = os.path.join(dest, rel) if rel else dest
            if m.isdir():
                if not os.path.isdir(target):
                    os.mkdir(target, 0o700)
                    created.append(target)
            else:
                parent = os.path.dirname(target)
                if not os.path.isdir(parent):
                    os.mkdir(parent, 0o700)
                    created.append(parent)
                fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
                created.append(target)
                try:
                    os.write(fd, t.extractfile(m).read())
                finally:
                    os.close(fd)


def make_lifecycle_class():
    B = base()

    class Rebuild(B.Lifecycle):
        source_files = REBUILD_SOURCE_FILES

        def __init__(self, cfg, pins, pins_sha, doc, doc_sha, plat, archive_dir):
            super().__init__(cfg, pins, pins_sha)
            self.doc, self.doc_sha, self.plat, self.archive_dir = doc, doc_sha, plat, archive_dir
            self.arch = None
            self.ctx = None
            self.ctx_created = []
            self.final = {}
            self.build_info = {}
            self.phases = {}
            self.absolute = None
            self.sums = None
            self.probe = None

        # ---- the allowlist: its own, never the generic harness's ----------------------------------------------
        def cmd(self, name, argv, timeout, env, cwd=None, honor=True):
            self.refuse_unlisted(name, argv)
            return super().cmd(name, argv, timeout, env, cwd, honor)

        def refuse_unlisted(self, name, argv):
            tool = os.path.basename(argv[0]) if argv else ""
            if tool not in REBUILD_TOOLS:
                raise B.StepFailure("rebuild mode refuses to run %r" % tool)
            if tool == "docker" and argv[1:2] == ["buildx"]:
                if not docker_command_allowed(name, argv):
                    raise B.StepFailure("rebuild mode refuses a buildx command that is not one of the two fixed queries")
            elif tool == "docker":
                rest = tuple(argv[1:])
                if not any(rest[:len(a)] == a for a in REBUILD_DOCKER) or any(x in FORBIDDEN_DOCKER for x in rest[:2]):
                    raise B.StepFailure("rebuild mode refuses the docker command %r" % (" ".join(rest[:2]),))
                if rest[:1] == ("info",) and (name != "profile-info" or list(argv) != profile_argv(name)):
                    raise B.StepFailure("rebuild mode refuses a docker info that is not the one profile query")
                if rest[:1] == ("version",) and not (name == "tool-docker" and list(rest) == ["version", "--format", B.VER_FMT]
                                                      or name == "profile-version" and docker_command_allowed(name, argv)):
                    raise B.StepFailure("rebuild mode refuses a docker version that is not one of the two fixed queries")
                if rest[:1] == ("build",) and (name != STEP_BUILD or list(argv) != build_argv(self.doc, self.plat, self.ctx)):
                    raise B.StepFailure("rebuild mode refuses a docker build that is not the one approved command")
                if rest[:1] == ("save",) and not (
                        name == STEP_SAVE and list(rest) == ["save", "--output", self.archive_path(), self.doc["output_tag"]]
                        or name == STEP_PROBE and list(argv) == probe_argv(self.doc, self.plat, self.wd.path)):
                    raise B.StepFailure("rebuild mode refuses a docker save that is not the probe or the one approved export")

        def archive_path(self):
            return os.path.join(self.archive_dir, "%s-%s.tar" % (self.doc["id"], self.plat.replace("/", "-")))

        def phase(self, name, seconds):
            now = time.monotonic()
            self.deadline = min(now + seconds, self.absolute)
            self.phases[name] = {"budget_seconds": seconds, "started_utc": B.utc_now()}

        # ---- stages -------------------------------------------------------------------------------------------
        def preflight(self):
            problems = input_problems(self.doc, self.cfg.repo)
            if problems:
                self.fail("the rebuild inputs failed the offline identity controls: " + "; ".join(problems))
            self.sums = go_sum_lines(self.cfg.repo)
            self.obs["inputs"] = {"inputs_sha256": self.doc_sha, "platform": self.plat, "output_tag": self.doc["output_tag"]}

        def tool_identity(self):
            B.ScanOnly.scan_tool_identity(self)

        def private_files(self):
            B.ScanOnly.scan_private_files(self)

        def private_buildx_state(self):
            """buildx keeps state beside DOCKER_CONFIG, which would leave unknown entries in the private workdir and block
            its removal. It gets its own 0700 directory, which holds no input of this run and is left to the ephemeral runner."""
            state = tempfile.mkdtemp(prefix="budget-rebuild-buildx.", dir=os.path.abspath(self.cfg.tmpdir or tempfile.gettempdir()))
            self.docker_env = dict(self.docker_env, BUILDX_CONFIG=state)
            self.cleanup_info["buildx_state"] = state

        def profile_stage(self):
            """Refuse an unreviewed exporter, client, plugin or builder before anything is pulled or built; no fallback."""
            self.private_buildx_state()
            out = {step: self.must(step, profile_argv(step), self.cfg.t["docker"], self.docker_env).output for step in PROFILE_STEPS}
            path = ((self.doc.get("exporter_profiles") or [{}])[0].get("buildx") or {}).get("path")
            record, problems = match_profile(self.doc, self.plat, docker_json(out["profile-version"]), docker_json(out["profile-info"]),
                                             out["profile-buildx-version"], out["profile-buildx-inspect"], plugin_digest(path))
            if problems:
                self.fail("unsupported exporter: " + "; ".join(problems))
            self.obs["exporter_profile"] = record

        def compiler_stage(self):
            pg, configs, ent = pg_view(self.doc, "golang", self.plat)
            self.resolve_image(pg, {self.plat: ent["config"]})
            self.obs["compiler"] = dict(self.obs["pins"], role="compiler", go_version=self.doc["go_version"])
            self.gate(STEP_COMPILER_SCAN, self.image_id, "scan-compiler", "image-gate-compiler.json")

        def gate(self, step, image, subdir, gate_name):
            c = self.cfg
            env = dict(B.pick(c.env, B.SCAN_ENV), DOCKER_HOST=self.endpoint, DOCKER_CONFIG=self.wd.path,
                       SCAN_TRIVY_VERSION=self.pins["trivy"]["version"], SCAN_EVIDENCE_DIR=os.path.join(self.root, subdir))
            res = self.cmd(step, [os.path.join(c.repo, "scripts", "scan-mock-image.sh"), image], c.t["scan"], env)
            gate = {"scanner_exit": res.code, "scanner_state": res.state, "image": image, "scanner": "scripts/scan-mock-image.sh"}
            self.obs.setdefault("gates", {})[gate_name] = gate
            if not res.ok:
                gate["status"] = "fail"
                self.fail("the unchanged image vulnerability gate did not pass for %s (%s)" % (step, res.describe()))
            for name in ("trivy-report.json", "trivy-version.json", "scan.log"):
                if not os.path.isfile(os.path.join(self.root, subdir, name)):
                    gate["status"] = "fail"
                    self.fail("the scanner exited 0 but %s/%s is missing" % (subdir, name))
            ver = B.load_json_bytes(B.read_bytes(os.path.join(self.root, subdir, "trivy-version.json")))
            if not isinstance(ver, dict) or ver.get("Version") != self.pins["trivy"]["version"]:
                gate["status"] = "fail"
                self.fail("%s/trivy-version.json does not record Trivy %s" % (subdir, self.pins["trivy"]["version"]))
            gate.update(status="pass", trivy_version=ver.get("Version"))
            self.steps_done.append(step)

        def probe_stage(self):
            """Observe this daemon's exporter on the scanned compiler image, before anything is built. The archive stays in
            the private workdir, is never uploaded and is removed whatever happens."""
            argv = probe_argv(self.doc, self.plat, self.wd.path)
            path = argv[3]
            try:
                res = self.cmd(STEP_PROBE, argv, PROBE_TIMEOUT, dict(self.docker_env))
                if not res.ok:
                    self.fail("the exporter probe save failed (%s)" % res.describe())
                config, image_id = load_compiler(self.cfg.repo, self.plat, self.doc)
                if image_id != self.image_id:
                    self.fail("the probe would not be of the scanned compiler image")
                rec, problems = analyze_archive(path, ARCH[self.plat], config, None, probe=True)
                if time.monotonic() > self.deadline:
                    problems.append("overrun: the exporter probe passed the compiler phase budget")
                if problems:
                    self.fail("the exporter probe failed: " + "; ".join(problems))
                self.probe = dict({k: rec[k] for k in ("archive_bytes", "archive_sha256", "config_sha256", "epoch", "diff_ids", "sidecars")},
                                  argv=argv, endpoint=self.endpoint, platform=self.plat)
            finally:
                try:
                    os.unlink(path)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    self.probe = None
                    self.fail("cleanup: the exporter probe archive could not be removed (%s)" % exc.strerror)
            self.steps_done.append(STEP_PROBE)

        def source_stage(self):
            raw = B.read_bytes(os.path.join(self.cfg.repo, self.doc["gosu"]["archive"]))
            if B.sha256_bytes(raw) != self.doc["gosu"]["archive_sha256"]:
                self.fail("the gosu source archive does not match the pinned SHA-256")
            self.ctx = tempfile.mkdtemp(prefix="budget-rebuild-ctx.", dir=os.path.abspath(self.cfg.tmpdir or tempfile.gettempdir()))
            self.ctx_created = []
            dest = os.path.join(self.ctx, "gosu-src")
            os.mkdir(dest, 0o700)
            self.ctx_created.append(dest)
            safe_extract_gosu(raw, dest, created=self.ctx_created)
            for name, key in (("go.mod", "go_mod_sha256"), ("go.sum", "go_sum_sha256")):
                if B.sha256_file(os.path.join(dest, name)) != self.doc["gosu"][key]:
                    self.fail("%s in the extracted source does not match the pin" % name)
            fd = os.open(os.path.join(self.ctx, "Dockerfile"), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            self.ctx_created.append(os.path.join(self.ctx, "Dockerfile"))
            try:
                os.write(fd, B.read_bytes(os.path.join(self.cfg.repo, DOCKERFILE)))
            finally:
                os.close(fd)
            self.build_info["source"] = {"archive_sha256": self.doc["gosu"]["archive_sha256"], "gosu_commit": self.doc["gosu"]["commit"],
                                         "dockerfile_sha256": B.sha256_file(os.path.join(self.ctx, "Dockerfile")),
                                         # the source phase only extracts and checks; download and verification are part of the build
                                         "module_fetch": "modules stage of the single build command, before the network-disabled compile"}
            self.steps_done.append("source-prepare")

        def build_stage(self):
            c = self.cfg
            env = dict(B.pick(c.env, B.BASE_ENV + B.NET_ENV), DOCKER_HOST=self.endpoint, DOCKER_CONFIG=self.wd.path, DOCKER_BUILDKIT="1",
                       BUILDX_CONFIG=self.docker_env["BUILDX_CONFIG"])
            res = self.cmd(STEP_BUILD, build_argv(self.doc, self.plat, self.ctx), BUILD_TIMEOUT, env)
            os.makedirs(os.path.join(self.root, "build"), exist_ok=True)
            B.write_evidence(self.root, "build/build.log", res.output)
            if not res.ok:
                self.fail("the single native build failed (%s); no retry is allowed" % res.describe())
            self.steps_done.append(STEP_BUILD)
            text = res.text()
            m = re.findall(r"([0-9a-f]{64})\s+/out/gosu", text)
            self.build_info["log_binary_sha256"] = m[-1] if m else None
            self.build_info["log_buildinfo_go"] = bool(re.search(r"/out/gosu:\s+go1\.27\.5\b", text))
            if not m or not self.build_info["log_buildinfo_go"]:
                self.fail("the build log lacks the recorded `go version -m` header or binary hash")
            rec = B.load_json_bytes(self.must("final-inspect", ["docker", "image", "inspect", "--format", B.IMG_FMT, self.doc["output_tag"]],
                                              c.t["docker"], self.docker_env).output)
            if not isinstance(rec, dict) or not B.DIGEST.fullmatch(str(rec.get("id"))) or "%s/%s" % (rec.get("os"), rec.get("arch")) != self.plat:
                self.fail("the built image is not a native %s image with a sha256 ID" % self.plat)
            self.final = {"image_id": rec["id"], "tag": self.doc["output_tag"], "platform": self.plat}

        def export_stage(self):
            c = self.cfg
            res = self.cmd(STEP_SAVE, ["docker", "save", "--output", self.archive_path(), self.doc["output_tag"]], SAVE_TIMEOUT,
                           dict(self.docker_env))
            if not res.ok:
                self.fail("exporting the native archive failed (%s)" % res.describe())
            self.steps_done.append(STEP_SAVE)
            window, window_problems = build_window(self.runner.ledger, self.phases)
            rec, problems = analyze_archive(self.archive_path(), ARCH[self.plat], load_base_config(self.cfg.repo, self.plat), self.sums,
                                            image_id=self.final["image_id"], window=window, epoch=self.probe["epoch"])
            problems.extend(window_problems)
            self.final["epoch"] = self.probe["epoch"]
            self.final.update(rec)
            self.final["analysis_problems"] = problems
            if time.monotonic() > self.deadline:
                problems.append("overrun: deriving and checking the archive passed the build/export/analysis budget")
            if rec.get("binary_sha256") != self.build_info.get("log_binary_sha256"):
                problems.append("the binary in the new layer (%s) is not the one the build recorded (%s)" % (rec.get("binary_sha256"), self.build_info.get("log_binary_sha256")))
            if problems:
                self.fail("the rebuilt image failed the identity analysis: " + "; ".join(problems))
            self.steps_done.append("archive-analysis")

        def final_stage(self):
            self.gate(STEP_FINAL_SCAN, self.final["image_id"], "scan-final", "image-gate-final.json")

        def cleanup(self):
            super().cleanup()
            self.cleanup_context()

        def cleanup_context(self):
            """Remove exactly the files and directories this run created in the build context, newest first. Anything
            unexpected, or any failure, RETAINS the directory and is reported; nothing is removed recursively."""
            if self.ctx is None:
                return
            left = []
            for path in reversed(self.ctx_created):
                try:
                    (os.rmdir if os.path.isdir(path) and not os.path.islink(path) else os.unlink)(path)
                except OSError as exc:
                    left.append("%s (%s)" % (path, exc.strerror))
            try:
                if not left and os.listdir(self.ctx) == []:
                    os.rmdir(self.ctx)
                    self.cleanup_info["context"] = "removed"
                    return
                left.append("%s still holds %s" % (self.ctx, sorted(os.listdir(self.ctx))))
            except OSError as exc:
                left.append("%s (%s)" % (self.ctx, exc.strerror))
            self.cleanup_info["context"] = "RETAINED"
            self.failures.append("cleanup incomplete: the build context was RETAINED (nothing was deleted recursively): " + "; ".join(left))

        def sequence(self):
            self.absolute = time.monotonic() + self.doc["limits"]["harness_deadline_seconds"]
            lim = self.doc["limits"]
            self.phase("compiler", lim["compiler_phase_seconds"])
            self.source_identity()
            self.preflight()
            self.tool_identity()
            self.docker_endpoint()
            self.private_files()
            self.platform_check()
            if "linux/%s" % self.arch != self.plat:
                self.fail("the runner is native linux/%s, not the requested %s: emulation is refused" % (self.arch, self.plat))
            self.profile_stage()
            self.compiler_stage()
            self.probe_stage()
            self.phase("source", lim["source_phase_seconds"])
            self.source_stage()
            self.phase("build", lim["build_phase_seconds"])
            self.build_stage()
            self.export_stage()
            self.phase("final-scan", lim["final_scan_phase_seconds"])
            self.final_stage()

        def finish(self, interrupted):
            if interrupted:
                self.failures.append("interrupted by signal %s" % self.owner.interrupted)
            try:
                self.write_evidence_files()
            except BaseException as exc:
                self.say("FAIL: could not write the evidence: %s: %s" % (type(exc).__name__, exc))
                return self.owner.interrupt_exit_code if interrupted and self.owner.interrupt_exit_code else 2
            code, problems = check_evidence(self.root, self.cfg.repo, archive=self.archive_path() if os.path.exists(self.archive_path()) else None)
            for pr in problems:
                self.say("evidence check: " + pr)
            if interrupted:
                code = self.owner.interrupt_exit_code or 2
            elif self.failures and code == 0:
                code = 2
            self.say("scope=build-and-scan-only database_created=false acceptance_eligible=false platform=%s result=%s" % (
                self.plat, {0: "PASS", 1: "GATE-FAIL", 2: "INCOMPLETE"}.get(code, code)))
            for f in self.failures:
                self.say("FAIL: " + f)
            return code

        def write_evidence_files(self):
            root, obs = self.root, self.obs
            gates = obs.get("gates", {})
            B.write_json(root, "source.json", obs["source"])
            B.write_json(root, "tools.json", obs["tools"])
            execution = {"checkout": self.cfg.repo, "evidence_dir": root, "archive_dir": self.archive_dir,
                         "context_root": os.path.dirname(self.ctx) if self.ctx else None, "context": self.ctx,
                         "private_dir": self.wd.path}
            if self.probe:
                B.write_json(root, "exporter-probe.json", self.probe)
            B.write_json(root, "inputs-observed.json", dict(obs.get("inputs", {}), phases=self.phases, execution=execution,
                                                              exporter_profile=obs.get("exporter_profile"),
                                                              probe_receipt_sha256=receipt_digest(self.probe) if self.probe else None))
            B.write_json(root, "compiler-observed.json", obs.get("compiler", {}))
            B.write_json(root, "commands.json", {"schema": 1, "commands": self.runner.ledger})
            for name in ("image-gate-compiler.json", "image-gate-final.json"):
                if name in gates:
                    B.write_json(root, name, gates[name])
            if self.final:
                B.write_json(root, "final-observed.json", self.final)
            if self.build_info or self.final:
                B.write_json(root, "build.json", dict(self.build_info, archive=os.path.basename(self.archive_path()) if os.path.exists(self.archive_path()) else None))
            cg, fg = gates.get("image-gate-compiler.json", {}), gates.get("image-gate-final.json", {})
            gate_failed = (cg.get("scanner_exit") == 1 and cg.get("status") == "fail") or (fg.get("scanner_exit") == 1 and fg.get("status") == "fail")
            status = "PASS" if not self.failures else ("GATE-FAIL" if gate_failed else "INCOMPLETE")
            B.write_json(root, "RESULT.json", {"schema": 1, "scope": "build-and-scan-only", "database_created": False, "acceptance_eligible": False,
                                              "id": self.doc["id"], "run_id": self.run_id, "platform": self.plat, "inputs_sha256": self.doc_sha,
                                              "status": status, "failures": self.failures, "steps_completed": self.steps_done,
                                              "finished_utc": B.utc_now(),
                                              "lifecycle": "no database or runtime container of the final image is created or started"})
            B.write_json(root, "INDEX.json", B.build_index(root, self.run_id))

    return Rebuild


def run_rebuild(cfg, plat, evidence, archive_dir, out=None):
    B = base()
    out = out or cfg.out
    if plat not in PLATFORMS:
        print("rebuild: %r is not an approved native platform" % plat, file=out)
        return 2
    try:
        doc, doc_sha = load_inputs(cfg.repo)
        pins, pins_sha = B.load_pins(cfg.pins_path)
    except (OSError, ValueError) as exc:
        print("rebuild: FAIL: cannot read the inputs or pins: %s" % exc, file=out)
        return 2
    problems = input_problems(doc, cfg.repo)
    if problems:
        for pr in problems:
            print("rebuild: FAIL: " + pr, file=out)
        return 2
    try:
        root = B.prepare_evidence_dir(evidence, cfg.repo, subdirs=("commands", "scan-compiler", "scan-final", "build"))
        adir = B.prepare_evidence_dir(archive_dir, cfg.repo, subdirs=())
    except (B.Refused, OSError) as exc:
        print("rebuild: FAIL: refused: %s" % exc, file=out)
        return 2
    if os.path.realpath(evidence) == os.path.realpath(archive_dir) or os.path.realpath(archive_dir).startswith(os.path.realpath(evidence) + os.sep) \
            or os.path.realpath(evidence).startswith(os.path.realpath(archive_dir) + os.sep):
        print("rebuild: FAIL: the archive and evidence directories must be separate", file=out)
        return 2
    for key, cap in (("pull", 120), ("scan", 300), ("docker", 120), ("manifest", 120)):
        cfg.t[key] = min(cfg.t[key], cap)
    life = make_lifecycle_class()(cfg, pins, pins_sha, doc, doc_sha, plat, adir)
    life.root = root
    try:
        life.wd = B.ow.Workdir.create("budget-rebuild", cfg.tmpdir)
    except (B.ow.WorkdirError, OSError) as exc:
        print("rebuild: FAIL: cannot create the private workdir: %s" % exc, file=out)
        return 2
    try:
        life.owner = B.op.Owner()
    except BaseException:
        life.wd.cleanup()
        raise
    life.runner = B.Runner(life.owner, logdir=root, term=cfg.term, kill=cfg.kill)
    life.owner.install_signal_handlers()
    try:
        return life.run()
    finally:
        life.owner.restore_signal_handlers()


# ======================================================================================================
# Evidence re-derivation (--check-evidence): exit 0 gate-pass evidence, 1 complete gate failure, 2 incomplete or invalid
# ======================================================================================================
PHASE_ORDER = ("compiler", "source", "build", "final-scan")
PHASE_LIMITS = {"compiler": "compiler_phase_seconds", "source": "source_phase_seconds", "build": "build_phase_seconds", "final-scan": "final_scan_phase_seconds"}


EXECUTION_KEYS = ("checkout", "evidence_dir", "archive_dir", "context_root", "context", "private_dir")


def _nested(a, b):
    return a == b or a.startswith(b.rstrip(os.sep) + os.sep)


def execution_problems(execution, expect=None):
    """The recorded execution roots and owned locations, checked as strings so a downloaded copy can be verified elsewhere.
    `expect` holds locations the caller knows independently (on the runner) and must match the record."""
    if not isinstance(execution, dict) or set(execution) != set(EXECUTION_KEYS):
        return ["inputs-observed.json lacks the execution roots and owned locations"]
    no_context = execution["context"] is None and execution["context_root"] is None
    for k in EXECUTION_KEYS:
        v = execution[k]
        if no_context and k.startswith("context"):
            continue
        if not isinstance(v, str) or not v.startswith("/") or v.startswith("//") or os.path.normpath(v) != v or v == "/":
            return ["the recorded %s %r is not an absolute, normalized path" % (k, v)]
    p = []
    owned = [execution["evidence_dir"], execution["archive_dir"], execution["private_dir"]]
    if not os.path.basename(execution["private_dir"]).startswith("budget-rebuild."):
        p.append("the recorded private directory is not an owned budget-rebuild workdir")
    if not no_context:
        ctx = execution["context"]
        if os.path.dirname(ctx) != execution["context_root"] or not re.fullmatch(r"budget-rebuild-ctx\.[A-Za-z0-9_]+", os.path.basename(ctx)):
            p.append("the recorded build context is not an owned budget-rebuild-ctx directory under the recorded temporary root")
        owned.append(ctx)
    for i, a in enumerate(owned):
        if _nested(a, execution["checkout"]):
            p.append("the recorded location %s is inside the checkout" % a)
        if any(_nested(a, b) or _nested(b, a) for b in owned[i + 1:]):
            p.append("the recorded evidence, archive and context locations overlap at %s" % a)
    for k, v in (expect or {}).items():
        if os.path.realpath(execution[k]) != os.path.realpath(v):
            p.append("the recorded %s %s is not the location in use here, %s" % (k, execution[k], v))
    return p


def expected_steps(doc, plat, baseline, comp_id, final_id, execution, B):
    """The approved step/argv schema, in order, with every path derived from the recorded execution locations. A None
    target (not yet known) is not compared."""
    pg, _, _ = pg_view(doc, "golang", plat)
    ref = pg["reference"]
    archive = os.path.join(execution["archive_dir"], "%s-%s.tar" % (doc["id"], plat.replace("/", "-")))
    scanner = os.path.join(execution["checkout"], "scripts", "scan-mock-image.sh")
    build = build_argv(doc, plat, execution["context"]) if execution["context"] else []   # no context: no build may appear
    steps = [
        ("source-head", ["git", "rev-parse", "HEAD"]),
        ("source-tree", ["git", "rev-parse", "HEAD^{tree}"]),
        ("source-status", ["git", "status", "--porcelain=v1", "--untracked-files=all"]),
        ("source-baseline", ["git", "merge-base", "--is-ancestor", baseline, "HEAD"]),
        ("tool-trivy", ["trivy", "--version"]),
        ("tool-uname", ["uname", "-srm"]),
        ("docker-context?", ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"]),
        ("tool-docker", ["docker", "version", "--format", B.VER_FMT]),
        *((step, profile_argv(step)) for step in PROFILE_STEPS),
        ("image-pull", ["docker", "pull", "--platform", plat, ref]),
        ("image-inspect", ["docker", "image", "inspect", "--format", B.IMG_FMT, ref]),
        ("image-manifest-index", ["docker", "manifest", "inspect", "%s@%s" % (pg["repository"], pg["manifest_digest"])]),
        ("image-manifest-child", ["docker", "manifest", "inspect", "%s@%s" % (pg["repository"], pg["children"][plat])]),
        (STEP_COMPILER_SCAN, [scanner, comp_id]),
        (STEP_PROBE, probe_argv(doc, plat, execution["private_dir"])),
        (STEP_BUILD, build),
        ("final-inspect", ["docker", "image", "inspect", "--format", B.IMG_FMT, doc["output_tag"]]),
        (STEP_SAVE, ["docker", "save", "--output", archive, doc["output_tag"]]),
        (STEP_FINAL_SCAN, [scanner, final_id]),
    ]
    return steps


def argv_matches(want, got):
    return len(want) == len(got) and all(w is None or w == g for w, g in zip(want, got))


def strict_ledger_problems(doc, plat, ledger, data, pins, comp, final, source, inputs_obs, repo, B, expect=None):
    """Re-derive the exact approved command schema from the retained ledger: names, order, every argv, scan targets, the
    recorded identities and the phase/source records. Nothing here trusts the runtime's own allowlist."""
    execution = inputs_obs.get("execution")
    p = execution_problems(execution, expect)
    if p:
        return p
    want = expected_steps(doc, plat, pins["baseline"]["sha"], comp.get("image_id"), (final or {}).get("image_id"), execution, B)
    names = [c.get("name") for c in ledger]
    i = 0
    for c in ledger:
        n, argv = c.get("name"), c.get("argv") or []
        while i < len(want) and want[i][0] == "docker-context?" and n != "docker-context":
            i += 1
        if i < len(want) and want[i][0] == "docker-context?" and n == "docker-context":
            if not argv_matches(want[i][1], argv):
                p.append("step docker-context ran an unapproved command %r" % argv[:6])
            i += 1
            continue
        if i >= len(want) or n != want[i][0]:
            p.append("step %r is not the next approved step (expected %r): extra, missing or reordered steps" % (n, want[i][0] if i < len(want) else None))
            return p
        if not argv_matches(want[i][1], argv):
            p.append("step %s ran %r, which is not the approved command" % (n, argv[:12]))
        i += 1
    # recorded identities against the commands' own logs
    def log_json(step):
        c = next((c for c in ledger if c.get("name") == step), None)
        return B.load_json_bytes(data.get(c.get("log"), b"")) if c else None
    def raw_log(step):
        c = next((c for c in ledger if c.get("name") == step), None)
        return data.get(c.get("log"), b"") if c else b""
    recorded = inputs_obs.get("exporter_profile")
    record, profile_probs = match_profile(doc, plat, docker_json(raw_log("profile-version")), docker_json(raw_log("profile-info")),
                                          raw_log("profile-buildx-version"), raw_log("profile-buildx-inspect"),
                                          recorded.get("buildx_sha256") if isinstance(recorded, dict) else None)
    p.extend(profile_probs)
    if inputs_obs.get("exporter_profile") != record:
        p.append("the recorded exporter profile is not the one the retained engine queries establish")
    inspect = log_json("image-inspect")
    if isinstance(inspect, dict) and inspect.get("id") != comp.get("image_id"):
        p.append("the compiler inspection logged image %r but the evidence records %r" % (inspect.get("id"), comp.get("image_id")))
    if final is not None:
        fin = log_json("final-inspect")
        if not isinstance(fin, dict) or fin.get("id") != final.get("image_id"):
            p.append("the final inspection logged a different image than the evidence records")
        for step, want_id in ((STEP_COMPILER_SCAN, comp.get("image_id")), (STEP_FINAL_SCAN, final.get("image_id"))):
            c = next((c for c in ledger if c.get("name") == step), None)
            if c and (len(c.get("argv") or []) != 2 or c["argv"][1] != want_id):
                p.append("%s did not scan the recorded image %s" % (step, want_id))
    # source identity against the commands' own logs and the checkout
    def text(step):
        c = next((c for c in ledger if c.get("name") == step), None)
        return data.get(c.get("log"), b"").decode("utf-8", "replace").strip() if c else None
    if source.get("clean") is not True or source.get("baseline_ancestor") is not True or source.get("baseline") != pins["baseline"]["sha"]:
        p.append("source.json does not record a clean checkout descending from the pinned baseline")
    if text("source-head") != source.get("head") or text("source-tree") != source.get("tree") or text("source-status") not in ("", None):
        p.append("source.json disagrees with the retained git command outputs")
    files = source.get("files") or {}
    if sorted(files) != sorted(REBUILD_SOURCE_FILES):
        p.append("source.json hashes the wrong set of source files")
    else:
        for rel, h in files.items():
            try:
                if sha(read(os.path.join(repo, rel))) != h:
                    p.append("source file %s differs from the one the run recorded" % rel)
            except OSError:
                p.append("source file %s cannot be read" % rel)
    ph = inputs_obs.get("phases")
    need = 4 if STEP_FINAL_SCAN in names else (3 if STEP_BUILD in names else 1)
    stamps = [ph[k].get("started_utc", "") for k in PHASE_ORDER if isinstance(ph, dict) and isinstance(ph.get(k), dict)]
    if not isinstance(ph, dict) or set(ph) != set(PHASE_ORDER[:len(ph)]) or len(ph) < need or stamps != sorted(stamps):
        p.append("the phase record is missing, out of order or shorter than the executed steps")
    else:
        for k, v in ph.items():
            if not isinstance(v, dict) or v.get("budget_seconds") != doc["limits"][PHASE_LIMITS[k]]:
                p.append("phase %s does not carry the approved %s budget" % (k, PHASE_LIMITS[k]))
    if inputs_obs.get("platform") != plat or inputs_obs.get("output_tag") != doc["output_tag"]:
        p.append("inputs-observed.json records another platform or output tag")
    return p


def check_evidence(root, repo=REPO, archive=None, expect=None):
    B = base()
    probs = []

    def bad(m):
        probs.append(m)

    data, problems = B.read_indexed(root, REQUIRED_MIN, wrapper_kind="image-rebuild")
    probs.extend(problems)
    if any("is missing" in x for x in problems) and not data:
        return 2, probs
    j = lambda rel: B.load_json_bytes(data.get(rel, b""))
    result, ledger_doc, inputs_obs, comp = j("RESULT.json"), j("commands.json"), j("inputs-observed.json"), j("compiler-observed.json")
    gate_c, tools = j("image-gate-compiler.json"), j("tools.json")
    if not all(isinstance(x, dict) for x in (result, ledger_doc, inputs_obs, comp, gate_c, tools)):
        return 2, probs + ["required evidence is not valid JSON objects"]
    try:
        doc, doc_sha = load_inputs(repo)
        pins, _ = B.load_pins(os.path.join(repo, "scripts", "budget-store-pins.json"))
    except (OSError, ValueError) as exc:
        return 2, probs + ["cannot read the committed inputs or pins: %s" % exc]
    probs.extend("inputs: " + x for x in input_problems(doc, repo))
    if result.get("scope") != "build-and-scan-only" or result.get("database_created") is not False or result.get("acceptance_eligible") is not False \
            or result.get("id") != "P2-T3-image-rebuild-r4":
        bad("RESULT.json is not a build-and-scan-only, no-database, not-acceptance-eligible record of this revision")
    plat = result.get("platform")
    if plat not in PLATFORMS:
        return 2, probs + ["RESULT.json platform %r is not an approved native platform" % (plat,)]
    arch = ARCH[plat]
    if result.get("inputs_sha256") != doc_sha or inputs_obs.get("inputs_sha256") != doc_sha:
        bad("the evidence was produced from different inputs than the committed inputs.json")
    ledger = ledger_doc.get("commands") or []
    names = [c.get("name") for c in ledger]
    if len(set(names)) != len(names) or [c.get("seq") for c in ledger] != list(range(1, len(ledger) + 1)):
        bad("commands.json repeats a step or has non-contiguous sequence numbers")
    by = {c.get("name"): c for c in ledger}
    docker_verbs = []
    for c in ledger:
        argv = c.get("argv") or []
        tool = os.path.basename(str(argv[0])) if argv else ""
        if tool not in REBUILD_TOOLS:
            bad("step %s ran %r, which rebuild mode never runs" % (c.get("name"), tool))
        if tool == "docker" and argv[1:2] == ["buildx"]:
            if not docker_command_allowed(c.get("name"), argv):
                bad("step %s ran a buildx command that is not one of the two fixed queries" % c.get("name"))
        elif tool == "docker":
            rest = tuple(str(x) for x in argv[1:])
            docker_verbs.append(rest[:1])
            if not any(rest[:len(a)] == a for a in REBUILD_DOCKER) or any(x in FORBIDDEN_DOCKER for x in rest[:2]):
                bad("step %s ran a docker command that can create, start or change a container: %r" % (c.get("name"), rest[:2]))
        log = c.get("log")
        if log not in data:
            bad("the log %r for step %s is not indexed" % (log, c.get("name")))
        elif len(data[log]) != c.get("bytes"):
            bad("the log for step %s has %d bytes, the ledger says %r" % (c.get("name"), len(data[log]), c.get("bytes")))
        if c.get("state") != "REAPED" or c.get("escalated") or c.get("timed_out") or c.get("interrupted"):
            bad("step %s did not end cleanly (state %s)" % (c.get("name"), c.get("state")))
        if c.get("name") not in (STEP_COMPILER_SCAN, STEP_FINAL_SCAN) and c.get("exit_code") != 0:
            bad("step %s exited %r" % (c.get("name"), c.get("exit_code")))
    if docker_verbs.count(("build",)) > 1 or docker_verbs.count(("save",)) > 2:
        bad("more than one build or export was run: a retry consumes the attempt and is not allowed")
    scans = [n for n in names if n in (STEP_COMPILER_SCAN, STEP_FINAL_SCAN)]
    if len(scans) > 2:
        bad("more than two scans were run")
    pos = {n: i for i, n in enumerate(names)}
    if STEP_BUILD in pos and (STEP_COMPILER_SCAN not in pos or pos[STEP_COMPILER_SCAN] > pos[STEP_BUILD]):
        bad("the build ran without a prior compiler-image scan")
    if STEP_BUILD in pos and (STEP_PROBE not in pos or not pos.get(STEP_COMPILER_SCAN, -1) < pos[STEP_PROBE] < pos[STEP_BUILD]):
        bad("the build ran without a prior exporter probe after the compiler scan")
    if STEP_FINAL_SCAN in pos and (STEP_BUILD not in pos or pos[STEP_BUILD] > pos[STEP_FINAL_SCAN]):
        bad("the final scan ran before the build")
    # --- the platform, tools and compiler identity
    want_c = {"platform": plat, "child_digest": doc["golang"]["platforms"][plat]["child"], "config_digest": doc["golang"]["platforms"][plat]["config"],
              "manifest_digest": doc["golang"]["index"]}
    src_rec = j("source.json")
    if not isinstance(src_rec, dict):
        return 2, probs + ["source.json is not a JSON object"]
    probs.extend(strict_ledger_problems(doc, plat, ledger, data, pins, comp, None, src_rec, inputs_obs, repo, B, expect))
    for k, v in want_c.items():
        if comp.get(k) != v:
            bad("compiler-observed.json %s is %r, the pinned compiler has %r" % (k, comp.get(k), v))
    if tools.get("docker_platform") != plat or not tools.get("uname") or pins["trivy"]["version"] not in str(tools.get("trivy")):
        bad("tools.json does not record this native platform, uname and the pinned Trivy")
    for need in ("scan-compiler",):
        pass

    def derive(subdir, image_id, gate_step, gate_rec):
        rep = B.load_json_bytes(data.get(subdir + "/trivy-report.json", b""))
        ver = B.load_json_bytes(data.get(subdir + "/trivy-version.json", b""))
        db = (ver or {}).get("VulnerabilityDB") if isinstance(ver, dict) else None
        if not isinstance(ver, dict) or ver.get("Version") != pins["trivy"]["version"] or not isinstance(db, dict) or not db.get("UpdatedAt") or not db.get("DownloadedAt"):
            bad("%s/trivy-version.json does not record the pinned Trivy and its database" % subdir)
        if not isinstance(rep, dict) or not rep.get("Results") or (rep.get("Metadata") or {}).get("ImageID") != image_id:
            bad("%s/trivy-report.json is missing, empty or for a different image than %s" % (subdir, image_id))
        derived = 2
        if subdir + "/trivy-report.json" in data:
            try:
                r = subprocess.run([sys.executable, "-I", os.path.join(repo, "scripts", "lib", "evaluate_trivy.py"),
                                    os.path.join(root, subdir, "trivy-report.json"), pins["trivy"]["version"]],
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120)
                derived = r.returncode
            except (OSError, subprocess.SubprocessError):
                derived = 2
        if derived not in (0, 1):
            bad("the unchanged evaluator did not accept %s as valid scan evidence" % subdir)
        if gate_rec.get("scanner_exit") != derived or by.get(gate_step, {}).get("exit_code") != derived:
            bad("the recorded exits (%r, %r) disagree with the re-derived %s verdict %r" % (gate_rec.get("scanner_exit"), by.get(gate_step, {}).get("exit_code"), subdir, derived))
        return derived

    cd = derive("scan-compiler", comp.get("image_id"), STEP_COMPILER_SCAN, gate_c)
    if probs:
        return 2, probs
    if cd == 1:
        if STEP_PROBE in by or STEP_BUILD in by or STEP_FINAL_SCAN in by or any(rel in data for rel in REQUIRED_BUILT):
            bad("the compiler image failed the gate but a probe, build or final scan exists: nothing may follow a failing compiler")
        if result.get("status") != "GATE-FAIL":
            bad("RESULT.json status %r does not match the failing compiler gate" % result.get("status"))
        return (2, probs) if probs else (1, [])
    # --- the built image
    for rel in REQUIRED_BUILT:
        if rel not in data:
            bad("required evidence file %s is missing" % rel)
    gate_f, build, final = j("image-gate-final.json"), j("build.json"), j("final-observed.json")
    if probs or not all(isinstance(x, dict) for x in (gate_f, build, final)):
        return 2, probs + ["the build evidence is incomplete"]
    receipt = j("exporter-probe.json")
    context = by.get("docker-context")
    probs.extend(probe_receipt_problems(receipt, repo, plat, doc, (inputs_obs.get("execution") or {}).get("private_dir") or "",
                                        data.get(context.get("log")) if context else None))
    if not isinstance(receipt, dict) or inputs_obs.get("probe_receipt_sha256") != receipt_digest(receipt) \
            or final.get("epoch") != receipt.get("epoch"):
        bad("the exporter probe receipt disagrees with the run's other records of it")
    for step in (STEP_PROBE, STEP_BUILD, STEP_SAVE, "final-inspect", STEP_FINAL_SCAN):
        if step not in by:
            bad("required step %s is missing" % step)
    probs.extend(x for x in strict_ledger_problems(doc, plat, ledger, data, pins, comp, final, src_rec, inputs_obs, repo, B, expect) if x not in probs)
    log = data["build/build.log"].decode("utf-8", "replace")
    m = re.findall(r"([0-9a-f]{64})\s+/out/gosu", log)
    if not m or not re.search(r"/out/gosu:\s+go1\.27\.5\b", log) or build.get("log_binary_sha256") != (m[-1] if m else None):
        bad("the retained build log lacks a consistent `go version -m` header and binary hash")
    if archive is None:
        bad("the archive was not supplied: the build cannot be verified end to end (exit 2, never a pass)")
    else:
        window, window_problems = build_window(ledger, inputs_obs.get("phases"))
        probs.extend("build window: " + x for x in window_problems)
        rec, aprobs = analyze_archive(archive, arch, load_base_config(repo, plat), go_sum_lines(repo), image_id=final.get("image_id"),
                                      window=window, epoch=receipt.get("epoch") if isinstance(receipt, dict) else None)
        probs.extend("archive: " + x for x in aprobs)
        for k in ("archive_sha256", "archive_bytes", "binary_sha256", "config_sha256", "layers", "diff_ids", "format",
                  "index_sha256", "manifest_digest", "sidecars"):
            if rec.get(k) != final.get(k):
                bad("the supplied archive's %s differs from the recorded evidence" % k)
        if rec.get("binary_sha256") != build.get("log_binary_sha256"):
            bad("the binary in the archive is not the one the build log recorded")
    fd = derive("scan-final", final.get("image_id"), STEP_FINAL_SCAN, gate_f)
    total = sum(len(v) for v in data.values())
    if total > SIZE_LIMIT_EVIDENCE:
        bad("the evidence is %d bytes, over the %d byte limit" % (total, SIZE_LIMIT_EVIDENCE))
    if probs:
        return 2, probs
    want_status = "PASS" if fd == 0 else "GATE-FAIL"
    if result.get("status") != want_status:
        bad("RESULT.json status %r does not match the re-derived %s" % (result.get("status"), want_status))
        return 2, probs
    return fd, []


def archive_eligibility(evidence, archive_dir, repo=REPO):
    """Decide whether the private archive may be published as a retained artifact. Eligibility is independent of whether the
    logs could be exported: it needs the complete re-derivation to PASS (both gates, full identity and inventory analysis of
    this exact file) and an archive directory holding exactly that one regular, unlinked file. A gate-failing or unproven
    archive is never eligible. Returns (eligible, path, problems)."""
    probs = []
    try:
        res = json.loads(read(os.path.join(evidence, "RESULT.json")).decode("utf-8"))
        plat = res.get("platform")
        if plat not in PLATFORMS:
            return False, None, ["RESULT.json has no approved platform"]
        name = "%s-%s.tar" % (res.get("id"), plat.replace("/", "-"))
        st = os.lstat(archive_dir)
        if not stat.S_ISDIR(st.st_mode):
            return False, None, ["the archive directory is not a real directory"]
        listing = sorted(os.listdir(archive_dir))
        if listing != [name]:
            return False, None, ["the archive directory must hold exactly %s, found %s" % (name, listing)]
        path = os.path.join(archive_dir, name)
        ast = os.lstat(path)
        if not stat.S_ISREG(ast.st_mode) or ast.st_nlink != 1:
            return False, None, ["the archive is not a regular, unlinked file"]
        if ast.st_size > MAX_ARCHIVE:
            return False, None, ["the archive exceeds the 1 GiB limit"]
        code, problems = check_evidence(evidence, repo, path, expect={"checkout": repo, "archive_dir": archive_dir})
    except (OSError, ValueError) as exc:
        return False, None, ["eligibility cannot be established: %s" % exc]
    if code != 0:
        probs.append("the re-derivation is %s, not a complete passing result: the archive stays private" % {1: "a gate failure", 2: "incomplete or invalid"}.get(code, code))
        probs.extend(problems)
        return False, None, probs
    return True, os.path.abspath(path), []


def run_archive_eligible(evidence, archive_dir, github_output=None, out=None):
    out = out or sys.stdout
    eligible, path, problems = archive_eligibility(evidence, archive_dir)
    for pr in problems:
        print("rebuild: archive NOT eligible: " + pr, file=out)
    print("rebuild: archive eligible=%s%s" % ("true" if eligible else "false", " path=" + path if path else ""), file=out)
    if github_output:
        with open(github_output, "a") as fh:
            fh.write("eligible=%s\npath=%s\n" % ("true" if eligible else "false", path or ""))
    return 0


def run_check(out=None):
    out = out or sys.stdout
    doc, digest = load_inputs()
    problems = input_problems(doc)
    for pr in problems:
        print("rebuild: FAIL: " + pr, file=out)
    if not problems:
        print("rebuild: --check OK (inputs sha256 %s)" % digest, file=out)
    return 2 if problems else 0


def run_check_evidence(root, archive=None, out=None, repo=REPO):
    out = out or sys.stdout
    try:
        code, problems = check_evidence(root, repo, archive)
    except (OSError, ValueError) as exc:
        code, problems = 2, ["cannot verify the evidence: %s" % exc]
    for pr in problems:
        print("rebuild: FAIL: " + pr, file=out)
    print("rebuild: evidence %s: %s" % ({0: "complete and passing", 1: "complete, the unchanged gate FAILED", 2: "INCOMPLETE or invalid"}[code], root), file=out)
    return code


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--check", action="store_true")
    g.add_argument("--run", action="store_true")
    g.add_argument("--check-evidence", metavar="DIR")
    g.add_argument("--archive-eligible", metavar="EVIDENCE_DIR")
    ap.add_argument("--github-output", metavar="FILE")
    ap.add_argument("--platform", choices=PLATFORMS)
    ap.add_argument("--evidence", metavar="DIR")
    ap.add_argument("--archive-dir", metavar="DIR")
    ap.add_argument("--archive", metavar="FILE")
    a = ap.parse_args(sys.argv[1:] if argv is None else argv)
    if a.archive_eligible:
        if not a.archive_dir or a.platform or a.evidence or a.archive:
            ap.error("--archive-eligible needs --archive-dir (and optionally --github-output) only")
        return run_archive_eligible(a.archive_eligible, a.archive_dir, a.github_output)
    if a.github_output:
        ap.error("--github-output is only for --archive-eligible")
    if a.run != bool(a.platform and a.evidence and a.archive_dir) or (not a.run and (a.platform or a.evidence or a.archive_dir)):
        ap.error("--run needs --platform, --evidence and --archive-dir, which are not allowed otherwise")
    if a.archive and not a.check_evidence:
        ap.error("--archive is only for --check-evidence")
    if a.check:
        return run_check()
    if a.check_evidence:
        return run_check_evidence(a.check_evidence, a.archive)
    os.chdir(REPO)
    return run_rebuild(base().Config(), a.platform, a.evidence, a.archive_dir)


if __name__ == "__main__":
    sys.exit(main())
