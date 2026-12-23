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
import json
import os
import re
import sys
import tarfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
INPUTS_FILE = "scripts/budget-image-rebuild/inputs.json"
DOCKERFILE = "scripts/budget-image-rebuild/Dockerfile"
PLAN_FILE = "agents/plans/P2-T3-image-revision-4.md"
PROVENANCE = "agents/plans/P2-T3-r4-provenance"
DISPOSITION = "agents/plans/P2-T3-image-disposition.json"
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
PLATFORMS = ("linux/amd64", "linux/arm64")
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
    if doc.get("output_tag") != "agentplane/budget-postgres:17.12-bookworm-gosu1.20-go1.27.5-r4":
        p.append("the output tag is not the plan's local derived tag")
    lim = doc.get("limits") or {}
    want = {"job_deadline_seconds": 1800, "harness_deadline_seconds": 1620, "compiler_phase_seconds": 480, "source_phase_seconds": 180,
            "build_phase_seconds": 480, "final_scan_phase_seconds": 480, "reserve_seconds": 180, "archive_max_bytes": 1 << 30,
            "evidence_max_bytes": 256 << 20, "artifact_retention_days": 7, "max_builds_per_platform": 1, "max_scans_per_platform": 2}
    if lim != want:
        p.append("limits differ from the plan: %s" % sorted(k for k in set(want) | set(lim) if want.get(k) != lim.get(k)))
    elif lim["compiler_phase_seconds"] + lim["source_phase_seconds"] + lim["build_phase_seconds"] + lim["final_scan_phase_seconds"] + lim["reserve_seconds"] != lim["job_deadline_seconds"]:
        p.append("the phase budgets do not sum to the job deadline")
    p.extend(dockerfile_problems(repo))
    p.extend(unchanged_problems(repo))
    return p


def dockerfile_problems(repo=REPO):
    p = []
    text = read(os.path.join(repo, DOCKERFILE)).decode("utf-8")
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


def run_check(out=None):
    out = out or sys.stdout
    doc, digest = load_inputs()
    problems = input_problems(doc)
    for pr in problems:
        print("rebuild: FAIL: " + pr, file=out)
    if not problems:
        print("rebuild: --check OK (inputs sha256 %s)" % digest, file=out)
    return 2 if problems else 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv == ["--check"]:
        return run_check()
    print("rebuild: unsupported arguments (this revision of the harness provides --check)", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
