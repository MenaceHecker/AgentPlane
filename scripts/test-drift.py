#!/usr/bin/env python3
"""Measured controller drift correction on the dedicated kind cluster (P1-T6).

    python3 -I scripts/test-drift.py --cluster agentplane-p1 [--evidence-dir DIR]

This is the LIVE harness. It never creates, recreates or deletes the cluster: the cluster
`agentplane-p1` must already exist (created by `make kind-up KIND_CLUSTER_NAME=agentplane-p1`, an
owner-authorized step) and must match deploy/kind/config.yaml. It refuses every other cluster name.

What it does, serially:
  * records the user's kubectl current context, exports a PRIVATE kubeconfig for the named cluster and
    uses only that file with an explicit `--context kind-agentplane-p1` for every kubectl call, so the
    current context, $KUBECONFIG and default kubeconfig discovery are never relied on;
  * installs the repository's two CRDs (explicit files; idempotent), starts the repository's manager
    (built fresh from ./cmd/manager into the owned workdir; `--kubeconfig <private>`, webhook off) as an owned child, creates ONE uniquely named
    Tenant fixture, waits for its owned objects, then an Agent with `replicas: 0` (no Pod, no image pull)
    and an unrelated ConfigMap sentinel;
  * for every in-scope deletion and managed-field edit (the matrix below) runs three trials. A trial
    starts a monotonic clock immediately before the mutating request and stops it on the first
    independent read in which the object's managed fields equal the pre-mutation (desired) state; the
    elapsed time must be STRICTLY below the threshold (30 s) or the trial and the run fail, visibly;
  * records negative boundaries (immutable-field edits rejected by the API; an ownership-marker edit
    that the controller refuses to repair) separately: they are not repair measurements;
  * deletes only the fixture it created (verified by a run label and the recorded UID), stops the manager
    through the owned-process library and removes only its own private working directory.

Raw evidence goes to --evidence-dir (default tmp/drift/<utc>, git-ignored): trials.jsonl (one record per
trial), commands.jsonl (every command, argv, status and duration), snapshots/, preflight.json, cleanup.json,
manager.log, report.json. Exit 0 only if every trial passed within the threshold, every invariant held,
cleanup completed, the manager (and every child) was REAPED and the user's current context is unchanged.

Standard library only. The measured value includes kubectl process start-up and polling intervals; it is a
property of this host and cluster, not a general figure.
"""
import argparse
import json
import math
import os
import re
import secrets
import shutil
import socket
import sys
import time
import urllib.request
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(HERE, "lib"))
import owned_process as op  # noqa: E402
import owned_workdir as ow  # noqa: E402

AUTHORIZED_CLUSTER = "agentplane-p1"       # the only cluster this plan authorizes (P1-T6, owner authorization)
THRESHOLD_SECONDS = 30.0
TRIALS = 3
MAX_CAPTURE = 1 << 20
MAX_RECORDED_OUTPUT = 64 * 1024
GROUP = "agentplane.io"
RUN_LABEL = "agentplane.io/p1-t6-run"
LABEL_TENANT, LABEL_TENANT_UID = "agentplane.io/tenant", "agentplane.io/tenant-uid"
LABEL_AGENT, LABEL_AGENT_UID = "agentplane.io/agent", "agentplane.io/agent-uid"
CRD_FILES = ["config/crd/bases/agentplane.io_tenants.yaml", "config/crd/bases/agentplane.io_agents.yaml"]
AGENT_NAME, SENTINEL_NAME = "drift-agent", "drift-sentinel"

# The manager always runs leader election (ADR-010) and needs an explicit, EXISTING namespace for its Lease. The harness
# passes this fixed one; it is not selectable from the command line or the environment. NOTE: a live run leaves the
# Lease "agentplane-controller-manager" behind in it (the manager releases it but does not delete it, and cleanup
# deletes only Agent, ConfigMap and Tenant fixtures).
ELECTION_NAMESPACE = "default"
TOOL_KEYS = ("manager", "kindshape", "drift-delete")
TOPOLOGY_CONFIG = os.path.join(REPO, "deploy/kind/config.yaml")
TIMEOUTS = {"kind": 120.0, "kubectl": 60.0, "go-build": 600.0, "kindshape": 60.0, "drift-delete": 60.0}


class Die(Exception):
    def __init__(self, message, code=1):
        super().__init__(message)
        self.code = code


class Interrupted(Exception):
    pass


def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def within_threshold(elapsed_ns, threshold_ns):
    """STRICTLY below the threshold: exactly equal fails."""
    return elapsed_ns < threshold_ns


def jdump(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


# ---- the managed-field projection of every owned kind --------------------------------------------------
# A projection is the part of an object the controller owns: what must come back. It is read from the
# live object before any mutation, so the harness compares against what the controller actually built.

def p_quota(o):
    return o["spec"]["hard"]


def p_limitrange(o):
    return o["spec"]["limits"]


def p_netpol(o):
    s = o["spec"]
    return {"podSelector": s.get("podSelector"), "policyTypes": s.get("policyTypes"), "ingress": s.get("ingress") or [], "egress": s.get("egress") or []}


def p_role(o):
    return o["rules"]


def p_rolebinding(o):
    return {"subjects": o.get("subjects"), "roleRef": o.get("roleRef")}


def p_sa(o):
    return {"automountServiceAccountToken": o.get("automountServiceAccountToken")}


MANAGED_TEMPLATE_LABELS = (LABEL_TENANT, LABEL_TENANT_UID, LABEL_AGENT, LABEL_AGENT_UID)


def p_deployment(o):
    """The Deployment fields the controller enforces: every field and shape invariant of
    internal/controller/agent_resources.go deploymentMatches, no more and no less.

    Compared as the controller compares them: the managed Pod-template labels are checked by key (extra labels are
    tolerated), the fields that must stay empty or false are reduced to that fact (a count, a boolean), and the
    fields the API server defaults (strategy, grace period, DNS policy, restart policy, scheduler, image pull
    policy, termination message path, revision history and so on) are NOT part of it, so a default is never
    reported as drift. The selector is immutable and is included so a replaced object is noticed."""
    s = o["spec"]
    template = s.get("template") or {}
    labels = (template.get("metadata") or {}).get("labels") or {}
    pod = template.get("spec") or {}
    containers = pod.get("containers") or []
    c = containers[0] if containers else {}
    return {
        "replicas": s.get("replicas"),
        "selector": s.get("selector"),
        "templateLabels": {k: labels.get(k) for k in MANAGED_TEMPLATE_LABELS},
        # pod level
        "serviceAccountName": pod.get("serviceAccountName"),
        "automount": pod.get("automountServiceAccountToken"),
        "nodeSelector": pod.get("nodeSelector"),
        "tolerations": pod.get("tolerations"),
        "podSecurityContext": pod.get("securityContext"),
        "hostNetwork": bool(pod.get("hostNetwork")),
        "hostPID": bool(pod.get("hostPID")),
        "hostIPC": bool(pod.get("hostIPC")),
        "shareProcessNamespace": bool(pod.get("shareProcessNamespace")),
        "hasAffinity": pod.get("affinity") is not None,
        "volumes": len(pod.get("volumes") or []),
        "initContainers": len(pod.get("initContainers") or []),
        "ephemeralContainers": len(pod.get("ephemeralContainers") or []),
        "containers": len(containers),
        # the sole container
        "containerName": c.get("name"),
        "image": c.get("image"),
        "command": len(c.get("command") or []),
        "args": len(c.get("args") or []),
        "env": len(c.get("env") or []),
        "envFrom": len(c.get("envFrom") or []),
        "volumeMounts": len(c.get("volumeMounts") or []),
        "volumeDevices": len(c.get("volumeDevices") or []),
        "workingDir": c.get("workingDir") or "",
        "ports": c.get("ports"),
        "resources": c.get("resources"),
        "securityContext": c.get("securityContext"),
    }


def p_service(o):
    s = o["spec"]
    return {"type": s.get("type"), "selector": s.get("selector"),
            "ports": [{k: p.get(k) for k in ("name", "port", "targetPort", "protocol")} for p in s.get("ports", [])]}


def p_namespace(o):
    return {"labels": {k: v for k, v in (o["metadata"].get("labels") or {}).items() if k in (LABEL_TENANT, LABEL_TENANT_UID)}}


def other_quantity(current, candidates):
    for c in candidates:
        if c != current:
            return c
    return candidates[0] + "0"


def e_quota(base, ns):
    pods = str(int(base["pods"]) + 1)
    return ["merge", {"spec": {"hard": {"pods": pods}}}]


def e_limitrange(base, ns):
    limits = json.loads(json.dumps(base))
    cpu = other_quantity(limits[0]["max"]["cpu"], ["3", "2", "1"])
    limits[0]["max"]["cpu"] = cpu
    return ["merge", {"spec": {"limits": limits}}]


def e_netpol(base, ns):
    return ["merge", {"spec": {"ingress": [{}]}}]


def e_role(base, ns):
    rules = json.loads(json.dumps(base)) + [{"apiGroups": [""], "resources": ["configmaps"], "verbs": ["get"]}]
    return ["merge", {"rules": rules}]


def e_rolebinding(base, ns):
    subjects = json.loads(json.dumps(base["subjects"])) + [{"kind": "User", "apiGroup": "rbac.authorization.k8s.io", "name": "p1-t6-extra-subject"}]
    return ["merge", {"subjects": subjects}]


def e_sa(base, ns):
    return ["merge", {"automountServiceAccountToken": True}]


def e_deployment(base, ns):
    cpu = base["resources"]["requests"]["cpu"]
    return ["json", [{"op": "replace", "path": "/spec/template/spec/containers/0/resources/requests/cpu", "value": other_quantity(cpu, ["50m", "60m", "70m"])}]]


def e_service(base, ns):
    sel = dict(base["selector"])
    key = LABEL_AGENT
    return ["merge", {"spec": {"selector": {key: "tampered-by-p1-t6"}}}]


# kind -> (kubectl resource, namespaced, owner group, name, projection, edit builder or None)
KINDS = {
    "Namespace": ("namespaces", False, "tenant", None, p_namespace, None),
    "ResourceQuota": ("resourcequotas", True, "tenant", "agentplane-tenant-quota", p_quota, e_quota),
    "LimitRange": ("limitranges", True, "tenant", "agentplane-tenant-limits", p_limitrange, e_limitrange),
    "NetworkPolicy": ("networkpolicies.networking.k8s.io", True, "tenant", "default-deny-all", p_netpol, e_netpol),
    "Role": ("roles.rbac.authorization.k8s.io", True, "tenant", "agentplane-tenant-read", p_role, e_role),
    "RoleBinding": ("rolebindings.rbac.authorization.k8s.io", True, "tenant", "agentplane-tenant-read", p_rolebinding, e_rolebinding),
    "ServiceAccount": ("serviceaccounts", True, "agent", AGENT_NAME, p_sa, e_sa),
    "Deployment": ("deployments.apps", True, "agent", AGENT_NAME, p_deployment, e_deployment),
    "Service": ("services", True, "agent", AGENT_NAME, p_service, e_service),
}

# The serial order. Namespace deletion is last: the namespace controller removes everything in it.
ORDER = ["ResourceQuota", "LimitRange", "NetworkPolicy", "Role", "RoleBinding", "ServiceAccount", "Deployment", "Service"]


def scenarios():
    out = []
    for kind in ORDER:
        out.append((kind + "/delete", kind, "delete"))
        out.append((kind + "/edit", kind, "edit"))
    out.append(("Namespace/delete", "Namespace", "delete"))
    return out


AGENT_API_VERSION = "agentplane.io/v1alpha1"


def owned_ok(kind, obj, ids):
    """The object carries the same ownership proof the controllers require (internal/controller IsOwnedBy and
    IsOwnedByAgent): the Tenant name and UID labels, with a non-empty Tenant UID; for an Agent child also the
    Agent name and UID labels and EXACTLY ONE controller ownerReference that names this Agent: its UID, name,
    kind and apiVersion, with controller true. Anything else is not ours and is never accepted as a repair."""
    labels = obj["metadata"].get("labels") or {}
    if not ids.get("tenant_uid"):
        return False
    if kind == "Namespace" or KINDS[kind][2] == "tenant":
        return labels.get(LABEL_TENANT) == ids["tenant"] and labels.get(LABEL_TENANT_UID) == ids["tenant_uid"]
    if not ids.get("agent_uid"):
        return False
    want = {LABEL_TENANT: ids["tenant"], LABEL_TENANT_UID: ids["tenant_uid"], LABEL_AGENT: AGENT_NAME, LABEL_AGENT_UID: ids["agent_uid"]}
    if any(labels.get(k) != v for k, v in want.items()):
        return False
    refs = [r for r in (obj["metadata"].get("ownerReferences") or []) if r.get("controller") is True]
    if len(refs) != 1:
        return False
    r = refs[0]
    return (r.get("uid") == ids["agent_uid"] and r.get("name") == AGENT_NAME and r.get("kind") == "Agent"
            and r.get("apiVersion") == AGENT_API_VERSION)


class Result:
    def __init__(self, child, stdout, stderr, duration_ns):
        self.state, self.code = child.state, child.exit_code
        self.stdout, self.stderr = stdout, stderr
        self.duration_ns = duration_ns

    @property
    def ok(self):
        return self.state == op.State.REAPED and self.code == 0


class Drift:
    def __init__(self, args, out, err, mono_ns=time.monotonic_ns, sleep=time.sleep, tool_overrides=None):
        self.args, self.out, self.err = args, out, err
        self.mono_ns, self.sleep = mono_ns, sleep
        self.cluster = args.cluster
        self.ctx = "kind-" + args.cluster
        self.owner = None
        self.wd = None
        self.counter = 0
        self.kubeconfig = None
        self.manager = None
        self.run_id = secrets.token_hex(4)
        self.tenant = "p1t6-" + self.run_id
        self.ns = self.tenant
        self.ids = {"tenant": self.tenant, "tenant_uid": "", "agent_uid": ""}
        self.base = {}                     # kind -> baseline projection
        self.base_uid = {}
        self.created = []                  # fixture objects this run created: (kind, name, uid)
        self.failures = []
        self.results = []                  # trial records
        self.negatives = []
        self.user_ctx_before = None
        self.evidence = None
        self.trials_f = self.commands_f = None
        self.cleanup_info = {}
        self.cleaning = False
        self.delete_helper = ""
        self.manager_bin = ""
        self.kindshape_bin = ""
        # TEST-ONLY seam: an in-process constructor argument, never populated from the command line or the
        # environment. The live path (main() from the CLI) passes none, so it builds all three tools itself.
        self.tool_overrides = dict(tool_overrides or {})
        bad = sorted(set(self.tool_overrides) - set(TOOL_KEYS))
        if bad:
            raise ValueError("tool_overrides accepts only %s (got %s)" % (", ".join(TOOL_KEYS), ", ".join(bad)))
        self.hold_cleanup = None            # set when an identity check refused an operation: nothing more is deleted

    # ---- output ------------------------------------------------------------------------------
    def say(self, msg):
        try:
            self.out.write(msg + "\n")
            self.out.flush()
        except (OSError, ValueError):
            pass

    def warn(self, msg):
        try:
            self.err.write(msg + "\n")
            self.err.flush()
        except (OSError, ValueError):
            pass

    def die(self, msg, code=1):
        raise Die("test-drift: ERROR: " + msg, code)

    def check_interrupt(self):
        if self.owner.interrupted is not None and not self.cleaning:
            raise Interrupted()

    # ---- commands (argv only, owned children, absolute deadlines) -------------------------------
    def timeout_for(self, label):
        if self.args.command_timeout:
            return self.args.command_timeout
        return TIMEOUTS[label.split(":")[0]]

    def child_env(self):
        env = {k: v for k, v in os.environ.items() if k not in ("KUBECONFIG", "KUBERNETES_SERVICE_HOST", "KUBERNETES_SERVICE_PORT", "GOFLAGS")}
        return env

    GO_BUILD_ENV = {"GOWORK": "off", "GOTOOLCHAIN": "local", "GOENV": "off"}

    def go_build_env(self):
        """The environment of the three `go build` steps. This is NOT a hermetic build.
        The runner controls exactly these variables: it starts from the caller's environment with KUBECONFIG,
        KUBERNETES_SERVICE_HOST, KUBERNETES_SERVICE_PORT and GOFLAGS removed, then sets GOWORK=off (no Go
        workspace), GOTOOLCHAIN=local (an insufficient local Go fails instead of downloading another) and
        GOENV=off (the Go env file written by `go env -w` is ignored). The build also runs from the repository
        root (`go -C`) and names its output with -o, so GOBIN plays no part.
        Everything else is inherited from the host and can still change the compiled program: PATH (which `go`
        and which C compiler are found), GOPATH, GOMODCACHE, GOCACHE, GOPROXY, GONOSUMDB, GOPRIVATE, GOOS,
        GOARCH and the architecture-level variables, GOEXPERIMENT, CGO_ENABLED and the CGO_* flags, CC and CXX.
        The acceptance run therefore records the Go toolchain version it used; it does not prove bit-identical
        builds."""
        env = self.child_env()
        env.update(self.GO_BUILD_ENV)
        return env

    def run(self, label, argv, stdin_text=None, honor_interrupt=True, env=None):
        self.counter += 1
        stem = "%04d-%s" % (self.counter, re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-"))
        out_fd = err_fd = in_fd = None
        try:
            out_fd = self.wd.create_file(stem + ".out")
            err_fd = self.wd.create_file(stem + ".err")
            if stdin_text is not None:
                tmp_fd = self.wd.create_file(stem + ".in")
                os.write(tmp_fd, stdin_text.encode("utf-8"))
                os.close(tmp_fd)
                in_fd = self.wd.open_read(stem + ".in")
            t0 = self.mono_ns()
            child = self.owner.spawn(argv, log_fd=out_fd, name=label, stdin_fd=in_fd, stderr_fd=err_fd, env=env if env is not None else self.child_env())
        finally:
            for fd in (out_fd, err_fd, in_fd):
                if fd is not None:
                    os.close(fd)
        deadline = time.monotonic() + self.timeout_for(label)
        while True:
            self.owner.poll(child)
            if child.done:
                break
            if honor_interrupt and not self.cleaning and self.owner.interrupted is not None:
                self.owner.shutdown(self.args.term_seconds, self.args.kill_seconds, children=[child])
                raise Interrupted()
            if time.monotonic() >= deadline:
                self.owner.shutdown(self.args.term_seconds, self.args.kill_seconds, children=[child])
                self.record_command(label, argv, child, None, None, self.mono_ns() - t0)
                self.die("%s did not finish within %.0f s and was stopped%s" % (" ".join(argv[:3]), self.timeout_for(label), "" if child.done else "; it could not be collected, so cleanup is incomplete"))
            self.sleep(0.005)
        dur = self.mono_ns() - t0
        stdout = self.owner.log_tail(child, MAX_CAPTURE)
        stderr = self.owner.log_tail(child, MAX_CAPTURE, stream="stderr")
        self.record_command(label, argv, child, stdout, stderr, dur)
        return Result(child, stdout, stderr, dur)

    def record_command(self, label, argv, child, stdout, stderr, dur):
        if self.commands_f is None:
            return
        rec = {"n": self.counter, "label": label, "argv": argv, "utc": utc_now(), "state": child.state, "exit": child.exit_code,
               "duration_ns": dur, "stdout": (stdout or "")[:MAX_RECORDED_OUTPUT], "stderr": (stderr or "")[:MAX_RECORDED_OUTPUT]}
        self.commands_f.write(jdump(rec) + "\n")
        self.commands_f.flush()

    def kubectl_argv(self, *args):
        """Every cluster-touching kubectl call: the private kubeconfig AND an explicit context."""
        return ["kubectl", "--kubeconfig", self.kubeconfig, "--context", self.ctx] + list(args)

    def kubectl(self, label, *args, stdin_text=None, honor_interrupt=True):
        return self.run("kubectl:" + label, self.kubectl_argv(*args), stdin_text=stdin_text, honor_interrupt=honor_interrupt)

    def get_json(self, kind, name=None, namespace=None, label="get"):
        """Return (object or None when NotFound, error text or None). A failure that is not NotFound is
        an error, never 'absent'."""
        res = KINDS[kind][0] if kind in KINDS else kind
        args = ["get", res] + ([name] if name else []) + ((["-n", namespace]) if namespace else []) + ["-o", "json"]
        r = self.kubectl(label, *args)
        if r.ok:
            try:
                return json.loads(r.stdout), None
            except ValueError:
                return None, "unparseable JSON from kubectl get"
        if "NotFound" in r.stderr or "not found" in r.stderr:
            return None, "NotFound"
        return None, r.stderr.strip().replace("\n", " ")[:300]

    # ---- evidence ----------------------------------------------------------------------------
    def write_json(self, rel, obj):
        path = os.path.join(self.evidence, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "x", encoding="utf-8") as f:
            json.dump(obj, f, indent=2, sort_keys=True)
            f.write("\n")

    # ---- preflight ---------------------------------------------------------------------------
    def user_env(self):
        """The environment of the ONE read-only audit of the user's current context: unchanged, so an effective
        KUBECONFIG override is honored and the context reported is the one the user actually has. Every
        cluster-touching command uses child_env() instead, which has no KUBECONFIG, and passes its own
        private --kubeconfig and an explicit --context."""
        return dict(os.environ)

    def read_user_context(self):
        r = self.run("kubectl:user-context", ["kubectl", "config", "view", "-o", "jsonpath={.current-context}"], honor_interrupt=False, env=self.user_env())
        if not r.ok:
            return None
        return r.stdout.rstrip("\n")

    def live_tool(self, key, package):
        """The executable for `key`: the in-process test override if one was injected, else a fresh `go build`
        of `package` into the owned workdir, adopted so cleanup removes (or retains) exactly this file."""
        if key in self.tool_overrides:
            return self.tool_overrides[key]
        path = self.wd.file_path(key)
        # `go -C <repo>` runs the build from the repository root without a shell cd, whatever the caller's cwd
        b = self.run("go-build:" + key, ["go", "-C", REPO, "build", "-o", path, package], env=self.go_build_env())
        if not b.ok:
            self.die("could not build %s: %s" % (package, b.stderr.strip()[:200]))
        self.wd.adopt_file(key)
        return path

    def preflight(self):
        if self.cluster != AUTHORIZED_CLUSTER:
            self.die("only the cluster '%s' is authorized for P1-T6 (got '%s'); refusing." % (AUTHORIZED_CLUSTER, self.cluster))
        for tool in ("kind", "kubectl"):
            if shutil.which(tool) is None:
                self.die("%s not found." % tool)
        self.user_ctx_before = self.read_user_context()
        if self.user_ctx_before is None:
            self.die("cannot read your kubectl current context; refusing to touch anything.")
        r = self.run("kind:get-clusters", ["kind", "get", "clusters"])
        if not r.ok:
            self.die("'kind get clusters' failed; refusing to guess whether '%s' exists: %s" % (self.cluster, (r.stderr or r.stdout).strip()[:200]))
        if self.cluster not in r.stdout.split("\n"):
            self.die("the kind cluster '%s' does not exist. This harness never creates it: run 'make kind-up KIND_CLUSTER_NAME=%s' first (owner-authorized)." % (self.cluster, self.cluster))
        self.kubeconfig = self.wd.file_path("kubeconfig")
        e = self.run("kind:export", ["kind", "export", "kubeconfig", "--name", self.cluster, "--kubeconfig", self.kubeconfig])
        if not e.ok:
            self.die("could not export a private kubeconfig for '%s': %s" % (self.cluster, e.stderr.strip()[:200]))
        self.wd.adopt_file("kubeconfig")
        os.chmod(self.kubeconfig, 0o600)
        # topology and version: the committed shape, read from the cluster itself
        # The three programs this run executes are built fresh into this run's owned workdir and adopted; nothing
        # on the command line or in the environment selects an executable (tests inject stubs in-process only).
        shape = self.live_tool("kindshape", "./cmd/kindshape")
        self.delete_helper = self.live_tool("drift-delete", "./cmd/drift-delete")      # sends the UID precondition kubectl cannot
        self.manager_bin = self.live_tool("manager", "./cmd/manager")
        nodes = self.kubectl("nodes", "get", "nodes", "-o", "json")
        if not nodes.ok:
            self.die("cannot read the nodes of '%s' through context '%s': %s" % (self.cluster, self.ctx, nodes.stderr.strip()[:200]))
        c = self.run("kindshape:nodes", [shape, "check-nodes", "--config", TOPOLOGY_CONFIG], stdin_text=nodes.stdout)
        if not c.ok:
            self.die("the nodes of '%s' do not match %s; never recreating it: %s" % (self.cluster, TOPOLOGY_CONFIG, (c.stdout + c.stderr).strip()[:300]))
        v = self.kubectl("version", "version", "-o", "json")
        version = None
        if v.ok:
            try:
                version = json.loads(v.stdout)["serverVersion"]["gitVersion"]
            except (ValueError, KeyError):
                version = None
        if not version or not version.startswith("v1.35."):
            self.die("the API server version is '%s'; Kubernetes v1.35.x (deploy/kind/config.yaml) is required." % version)
        # the CRDs this run needs, as explicit files (idempotent); the cluster itself is never changed otherwise
        for f in CRD_FILES:
            a = self.kubectl("apply-crd", "apply", "-f", os.path.join(REPO, f))
            if not a.ok:
                self.die("could not apply %s: %s" % (f, a.stderr.strip()[:200]))
        for crd in ("tenants.agentplane.io", "agents.agentplane.io"):
            w = self.kubectl("wait-crd", "wait", "--for=condition=Established", "--timeout=60s", "crd/" + crd)
            if not w.ok:
                self.die("the CRD %s did not become Established: %s" % (crd, w.stderr.strip()[:200]))
        pre = {"cluster": self.cluster, "context": self.ctx, "user_current_context_before": self.user_ctx_before, "server_version": version,
               "nodes_checked_with": os.path.basename(shape), "run_id": self.run_id, "tenant": self.tenant, "threshold_seconds": self.args.threshold_seconds,
               "trials_per_scenario": self.args.trials, "partial": bool(self.partial_reasons()), "poll_seconds": self.args.poll_seconds, "crd_files": CRD_FILES, "started_utc": utc_now()}
        self.write_json("preflight.json", pre)
        # cluster-wide pre-run picture, for the "nothing else changed" check
        self.others_before = self.outside_picture()

    def outside_picture(self):
        """Names and UIDs of Tenants and Namespaces other than this run's fixture."""
        pic = {}
        for kind, res in (("tenants", "tenants.agentplane.io"), ("namespaces", "namespaces")):
            r = self.kubectl("picture-" + kind, "get", res, "-o", "json")
            if not r.ok:
                self.die("cannot list %s: %s" % (res, r.stderr.strip()[:200]))
            items = json.loads(r.stdout).get("items", [])
            pic[kind] = {i["metadata"]["name"]: i["metadata"]["uid"] for i in items if i["metadata"]["name"] != self.ns}
        return pic

    # ---- manager -----------------------------------------------------------------------------
    def free_port(self):
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        return port

    def start_manager(self):
        self.health = "127.0.0.1:%d" % self.free_port()
        self.metrics = "127.0.0.1:%d" % self.free_port()
        argv = [self.manager_bin, "--kubeconfig", self.kubeconfig, "--leader-election-namespace", ELECTION_NAMESPACE, "--metrics-bind-address", self.metrics, "--health-probe-bind-address", self.health]
        fd = self.wd.create_file("manager.log")
        try:
            self.manager = self.owner.spawn(argv, log_fd=fd, name="manager", env=self.child_env())
        finally:
            os.close(fd)
        if self.commands_f:
            self.commands_f.write(jdump({"n": 0, "label": "manager:start", "argv": argv, "utc": utc_now()}) + "\n")
            self.commands_f.flush()
        deadline = time.monotonic() + self.args.manager_ready_seconds
        while time.monotonic() < deadline:
            self.owner.poll(self.manager)
            if self.manager.done:
                self.die("the manager exited early (status %s): %s" % (self.manager.exit_code, self.owner.log_tail(self.manager, 600)))
            self.check_interrupt()
            try:
                with urllib.request.urlopen("http://%s/readyz" % self.health, timeout=2) as resp:
                    if resp.status == 200:
                        return
            except OSError:
                pass
            time.sleep(0.2)
        self.die("the manager did not become ready within %.0f s" % self.args.manager_ready_seconds)

    # ---- fixture -----------------------------------------------------------------------------
    def apply_json(self, label, obj):
        r = self.kubectl(label, "apply", "-f", "-", "-o", "json", stdin_text=json.dumps(obj))
        if not r.ok:
            self.die("%s failed: %s" % (label, r.stderr.strip()[:300]))
        return json.loads(r.stdout)

    def wait_for(self, what, predicate, seconds):
        deadline = time.monotonic() + seconds
        last = None
        while time.monotonic() < deadline:
            self.check_interrupt()
            ok, last = predicate()
            if ok:
                return last
            time.sleep(0.5)
        self.die("timed out after %.0f s waiting for %s (last: %s)" % (seconds, what, str(last)[:200]))

    def create_fixture(self):
        tenant = {"apiVersion": "agentplane.io/v1alpha1", "kind": "Tenant", "metadata": {"name": self.tenant, "labels": {RUN_LABEL: self.run_id}},
                  "spec": {"displayName": "P1-T6 drift fixture", "quota": {"cpu": "4", "memory": "8Gi", "pods": 10},
                           "budget": {"tokensPerDay": 100000, "requestsPerMinute": 60}, "egress": {"allowedTools": []}}}
        t = self.apply_json("create-tenant", tenant)
        self.ids["tenant_uid"] = t["metadata"]["uid"]
        self.created.append(("Tenant", self.tenant, t["metadata"]["uid"]))

        def tenant_ready():
            obj, err = self.get_json("tenants.agentplane.io", self.tenant, label="tenant-ready")
            if obj is None:
                return False, err
            c = [x for x in (obj.get("status") or {}).get("conditions", []) if x["type"] == "Ready"]
            return (bool(c) and c[0]["status"] == "True" and obj["status"].get("observedGeneration") == obj["metadata"]["generation"]), c
        self.wait_for("the Tenant to be Ready", tenant_ready, self.args.fixture_seconds)
        agent = {"apiVersion": "agentplane.io/v1alpha1", "kind": "Agent", "metadata": {"name": AGENT_NAME, "namespace": self.ns, "labels": {RUN_LABEL: self.run_id}},
                 "spec": {"image": "registry.example.invalid/p1t6/agent:0", "model": "mock-large", "replicas": 0,
                          "budget": {"tokensPerDay": 5000, "requestsPerMinute": 10},
                          "resources": {"requests": {"cpu": "100m", "memory": "128Mi"}, "limits": {"cpu": "500m", "memory": "256Mi"}}}}
        a = self.apply_json("create-agent", agent)
        self.ids["agent_uid"] = a["metadata"]["uid"]
        self.created.append(("Agent", AGENT_NAME, a["metadata"]["uid"]))

        def agent_reconciled():
            obj, err = self.get_json("agents.agentplane.io", AGENT_NAME, self.ns, label="agent-ready")
            if obj is None:
                return False, err
            c = [x for x in (obj.get("status") or {}).get("conditions", []) if x["type"] == "Reconciled"]
            return (bool(c) and c[0]["status"] == "True" and obj["status"].get("observedGeneration") == obj["metadata"]["generation"]), c
        self.wait_for("the Agent to be Reconciled", agent_reconciled, self.args.fixture_seconds)
        sentinel = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": SENTINEL_NAME, "namespace": self.ns, "labels": {RUN_LABEL: self.run_id}}, "data": {"purpose": "P1-T6 sentinel", "run": self.run_id}}
        s = self.apply_json("create-sentinel", sentinel)
        self.created.append(("ConfigMap", SENTINEL_NAME, s["metadata"]["uid"]))
        self.sentinel_before = s
        # baseline: the desired managed fields, read from the objects the controllers built
        for kind, (res, namespaced, owner, name, proj, edit) in KINDS.items():
            obj, err = self.read_kind(kind)
            if obj is None:
                self.die("fixture baseline: %s is missing (%s)" % (kind, err))
            if not owned_ok(kind, obj, self.ids):
                self.die("fixture baseline: %s does not carry the exact ownership proof" % kind)
            self.base[kind] = proj(obj)
            self.base_uid[kind] = obj["metadata"]["uid"]
        self.write_json("snapshots/baseline.json", {"base": self.base, "uids": self.base_uid, "ids": self.ids})

    def read_kind(self, kind, label="read"):
        res, namespaced, owner, name, proj, edit = KINDS[kind]
        if kind == "Namespace":
            return self.get_json("namespaces", self.ns, label=label)
        return self.get_json(res, name, self.ns, label=label)

    def full_snapshot(self):
        """(uid, resourceVersion) of every test-owned object, the Tenant, the Agent, and the sentinel's data."""
        snap = {}
        for kind in KINDS:
            obj, err = self.read_kind(kind, label="snap")
            snap[kind] = None if obj is None else {"uid": obj["metadata"]["uid"], "rv": obj["metadata"]["resourceVersion"]}
        t, _ = self.get_json("tenants.agentplane.io", self.tenant, label="snap")
        a, _ = self.get_json("agents.agentplane.io", AGENT_NAME, self.ns, label="snap")
        c, _ = self.get_json("configmaps", SENTINEL_NAME, self.ns, label="snap")
        snap["Tenant"] = None if t is None else {"uid": t["metadata"]["uid"], "rv": t["metadata"]["resourceVersion"]}
        snap["Agent"] = None if a is None else {"uid": a["metadata"]["uid"], "rv": a["metadata"]["resourceVersion"]}
        snap["Sentinel"] = None if c is None else {"uid": c["metadata"]["uid"], "rv": c["metadata"]["resourceVersion"], "data": c.get("data")}
        return snap

    # ---- one trial ---------------------------------------------------------------------------
    def settle(self, kind):
        """Before a trial: the target is at its baseline, and the fixture is quiet (two snapshots a second apart
        are identical), so a late status write from an earlier trial cannot be mistaken for churn."""
        def at_baseline():
            obj, err = self.read_kind(kind, label="settle")
            if obj is None:
                return False, err
            return (RES_PROJ(kind)(obj) == self.base[kind] and owned_ok(kind, obj, self.ids) and not obj["metadata"].get("deletionTimestamp")), None
        self.wait_for("%s to be at its baseline" % kind, at_baseline, self.args.fixture_seconds)
        deadline = time.monotonic() + self.args.fixture_seconds
        prev = None
        while time.monotonic() < deadline:
            self.check_interrupt()
            cur = self.full_snapshot()
            if cur == prev:
                return cur
            prev = cur
            time.sleep(self.args.settle_seconds)
        self.die("the fixture did not become quiet within %.0f s before the %s trial" % (self.args.fixture_seconds, kind))

    def trial(self, scenario, kind, operation, n):
        res, namespaced, owner, name, proj, edit = KINDS[kind]
        snap_before = self.settle(kind)        # the fixture is quiet: this IS the picture before the mutation
        before_obj, _ = self.read_kind(kind, label="pre")
        uid_before, rv_before = before_obj["metadata"]["uid"], before_obj["metadata"]["resourceVersion"]
        if snap_before[kind] is None or snap_before[kind]["uid"] != uid_before or snap_before[kind]["rv"] != rv_before:
            self.die("the %s changed between the quiet snapshot and the pre-mutation read; refusing to measure" % kind)
        rec = {"scenario": scenario, "trial": n, "kind": kind, "group_version": before_obj.get("apiVersion"), "namespace": None if kind == "Namespace" else self.ns,
               "name": before_obj["metadata"]["name"], "operation": operation, "uid_before": uid_before, "resource_version_before": rv_before,
               "threshold_seconds": self.args.threshold_seconds}
        res_arg = res
        if operation == "delete":
            # kubectl delete supports only `-o name`: the acceptance record is the exit status and that line; the
            # object's uid and resourceVersion come from the read immediately before the request.
            argv = ["delete", res_arg, rec["name"]] + ([] if kind == "Namespace" else ["-n", self.ns]) + ["--wait=false", "-o", "name"]
        else:
            mode, payload = edit(self.base[kind], self.ns)
            argv = ["patch", res_arg, rec["name"], "-n", self.ns, "--type", "merge" if mode == "merge" else "json", "-p", json.dumps(payload), "-o", "json"]
            rec["mutation"] = payload
        threshold_ns = int(self.args.threshold_seconds * 1e9)
        rec["request_utc"] = utc_now()
        t0 = self.mono_ns()
        m = self.kubectl("mutate", *argv)
        t_accept = self.mono_ns()
        rec["accept_utc"] = utc_now()
        rec["accept_elapsed_ns"] = t_accept - t0
        rec["mutation_response"] = (m.stdout or "")[:MAX_RECORDED_OUTPUT]
        if not m.ok:
            rec.update(outcome="FAIL", reason="the API server did not accept the mutation: " + m.stderr.strip()[:300], elapsed_ns=None)
            return rec, snap_before, None
        try:
            resp = json.loads(m.stdout)
        except ValueError:
            resp = {}
        rec["uid_accepted"] = resp.get("metadata", {}).get("uid")
        rec["resource_version_accepted"] = resp.get("metadata", {}).get("resourceVersion")
        if operation == "edit" and resp.get("metadata") is not None:
            try:
                if proj(resp) == self.base[kind]:
                    rec.update(outcome="FAIL", reason="INVALID TRIAL: the accepted mutation did not change the managed fields", elapsed_ns=None)
                    return rec, snap_before, None
            except (KeyError, TypeError):
                pass
        saw_gone = False
        last = None
        while True:
            self.check_interrupt()
            obj, err = self.read_kind(kind, label="poll")
            now = self.mono_ns()
            elapsed = now - t0
            if obj is None and err == "NotFound":
                saw_gone = True
            elif obj is None:
                last = err
            else:
                last = None
                restored = (proj(obj) == self.base[kind] and owned_ok(kind, obj, self.ids) and not obj["metadata"].get("deletionTimestamp"))
                if operation == "delete":
                    # A new UID, with no deletionTimestamp, proves the old object is gone: the Terminating
                    # namespace keeps its UID and is never counted. A read that saw NotFound is recorded too.
                    restored = restored and obj["metadata"]["uid"] != uid_before
                else:
                    restored = restored and obj["metadata"]["uid"] == uid_before
                if restored:
                    rec.update(read_utc=utc_now(), elapsed_ns=elapsed, elapsed_seconds=elapsed / 1e9, uid_after=obj["metadata"]["uid"],
                               resource_version_after=obj["metadata"]["resourceVersion"], desired_state_matches=True, saw_not_found=saw_gone)
                    if within_threshold(elapsed, threshold_ns):
                        rec["outcome"] = "PASS"
                    else:
                        rec.update(outcome="FAIL", reason="repaired, but not strictly under %.3f s" % self.args.threshold_seconds)
                    return rec, snap_before, obj
            if elapsed >= threshold_ns:
                rec.update(outcome="FAIL", reason="not repaired within %.3f s (last read: %s)" % (self.args.threshold_seconds, last or "object not at desired state"),
                           elapsed_ns=elapsed, elapsed_seconds=elapsed / 1e9, desired_state_matches=False, saw_not_found=saw_gone)
                return rec, snap_before, None
            self.sleep(self.args.poll_seconds)

    def check_unchanged(self, kind, operation, before, after, rec):
        """Only the target may differ. Namespace deletion removes its contents by design and is exempt."""
        problems = []
        if kind == "Namespace":
            return problems
        for k in list(before):
            if k == kind:
                continue
            if before[k] != after[k]:
                problems.append("%s changed during the %s of %s: %s -> %s" % (k, operation, kind, before[k], after[k]))
        return problems

    def capture_changed(self, scenario, n, target, before, after):
        """For every non-target object whose uid or resourceVersion moved, keep the object as it is now, with its
        managedFields (who wrote it and when), so a failure can be explained from the evidence."""
        for k in before:
            if k == target or before[k] == after.get(k):
                continue
            if k in KINDS:
                res, namespaced, owner, name, proj, edit = KINDS[k]
                args = ["get", res, self.ns if k == "Namespace" else name] + ([] if k == "Namespace" else ["-n", self.ns])
            elif k == "Tenant":
                args = ["get", "tenants.agentplane.io", self.tenant]
            elif k == "Agent":
                args = ["get", "agents.agentplane.io", AGENT_NAME, "-n", self.ns]
            else:
                args = ["get", "configmaps", SENTINEL_NAME, "-n", self.ns]
            r = self.kubectl("changed-object", *(args + ["-o", "json", "--show-managed-fields"]))
            try:
                body = json.loads(r.stdout) if r.ok else {"error": r.stderr.strip()[:300]}
            except ValueError:
                body = {"error": "unparseable"}
            self.write_json("snapshots/%s-%d-changed-%s.json" % (scenario.replace("/", "-"), n, k), {"before": before[k], "after": after.get(k), "object_now": body})

    def run_scenarios(self, phase):
        for scenario, kind, operation in scenarios():
            if (kind == "Namespace") != (phase == "namespace"):
                continue
            if self.args.only and scenario not in self.args.only:
                continue
            self.say("test-drift: scenario %s" % scenario)
            for n in range(1, self.args.trials + 1):
                rec, before, obj = self.trial(scenario, kind, operation, n)
                after = None
                if rec["outcome"] == "PASS":
                    after = self.full_snapshot()
                    probs = self.check_unchanged(kind, operation, before, after, rec)
                    if probs:
                        self.capture_changed(scenario, n, kind, before, after)
                    if kind == "Namespace":
                        self.wait_for("the Tenant to be Ready again", self.tenant_ready_again, self.args.fixture_seconds)
                        rec["full_set_restored_note"] = "Tenant Ready again after the namespace was recreated (informational, not a pass criterion)"
                    if probs:
                        rec.update(outcome="FAIL", reason="; ".join(probs))
                    else:
                        rec["unrelated_objects_unchanged"] = True
                self.trials_f.write(jdump(rec) + "\n")
                self.trials_f.flush()
                self.write_json("snapshots/%s-%d.json" % (scenario.replace("/", "-"), n), {"before": before, "after": after})
                self.results.append(rec)
                self.say("test-drift:   trial %d %s %s" % (n, rec["outcome"], ("%.3f s" % rec["elapsed_seconds"]) if rec.get("elapsed_ns") is not None else rec.get("reason", "")))
                if rec["outcome"] != "PASS":
                    self.failures.append("%s trial %d: %s" % (scenario, n, rec.get("reason", "failed")))
                    return          # state is unknown: stop, keep the evidence, go to cleanup

    def tenant_ready_again(self):
        obj, err = self.get_json("tenants.agentplane.io", self.tenant, label="tenant-ready-again")
        if obj is None:
            return False, err
        c = [x for x in (obj.get("status") or {}).get("conditions", []) if x["type"] == "Ready"]
        return (bool(c) and c[0]["status"] == "True"), c

    # ---- negative boundaries (not repair measurements) -------------------------------------------------
    def negatives_run(self):
        if self.args.only and not self.args.with_negatives:
            return
        self.say("test-drift: negative boundaries (not repair measurements)")
        # (1) immutable field edits are rejected by the API; the object is unchanged
        for label, argv in (
            ("Deployment spec.selector", ["patch", "deployments.apps", AGENT_NAME, "-n", self.ns, "--type", "merge", "-p", json.dumps({"spec": {"selector": {"matchLabels": {"app": "other"}}}})]),
            ("RoleBinding roleRef", ["patch", "rolebindings.rbac.authorization.k8s.io", "agentplane-tenant-read", "-n", self.ns, "--type", "merge", "-p", json.dumps({"roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": "view"}})]),
        ):
            kind = "Deployment" if label.startswith("Deployment") else "RoleBinding"
            before, _ = self.read_kind(kind, label="neg-before")
            r = self.kubectl("neg-immutable", *argv)
            after, _ = self.read_kind(kind, label="neg-after")
            rejected = (not r.ok) and ("immutable" in r.stderr.lower() or "invalid" in r.stderr.lower())
            unchanged = before is not None and after is not None and before["metadata"]["resourceVersion"] == after["metadata"]["resourceVersion"]
            rec = {"scenario": "negative/immutable/" + label, "outcome": "PASS" if (rejected and unchanged) else "FAIL", "api_rejected": rejected,
                   "object_unchanged": unchanged, "stderr": r.stderr.strip()[:400], "note": "a boundary, not a repair measurement"}
            self.negatives.append(rec)
            self.trials_f.write(jdump(rec) + "\n")
            self.trials_f.flush()
            if rec["outcome"] != "PASS":
                self.failures.append("negative boundary %s failed" % label)
                return
        # (2) an ownership-marker edit is refused, not repaired: the tampered child stays, the Agent says why
        obj, _ = self.read_kind("Service", label="neg-marker-before")
        tampered_rv = None
        p = self.kubectl("neg-marker", "patch", "services", AGENT_NAME, "-n", self.ns, "--type", "merge", "-p", json.dumps({"metadata": {"labels": {LABEL_AGENT_UID: "tampered"}}}), "-o", "json")
        rec = {"scenario": "negative/ownership-marker/Service", "note": "a refusal boundary, not a repair measurement"}
        try:
            if not p.ok:
                rec.update(outcome="FAIL", reason="could not apply the marker mutation: " + p.stderr.strip()[:200])
            else:
                tampered_rv = json.loads(p.stdout)["metadata"]["resourceVersion"]
                deadline = time.monotonic() + self.args.refusal_seconds
                refused = False
                while time.monotonic() < deadline:
                    a, _ = self.get_json("agents.agentplane.io", AGENT_NAME, self.ns, label="neg-marker-agent")
                    c = [x for x in (a.get("status") or {}).get("conditions", []) if x["type"] == "Reconciled"] if a else []
                    if c and c[0]["status"] == "False" and c[0]["reason"] == "OwnershipConflict":
                        refused = True
                        break
                    time.sleep(0.5)
                now_obj, _ = self.read_kind("Service", label="neg-marker-after")
                untouched = now_obj is not None and now_obj["metadata"]["resourceVersion"] == tampered_rv and (now_obj["metadata"].get("labels") or {}).get(LABEL_AGENT_UID) == "tampered"
                rec.update(outcome="PASS" if (refused and untouched) else "FAIL", conflict_reported=refused, tampered_child_left_untouched=untouched)
        finally:
            # Restore only our own mutation. The verification read fixes the exact object instance (uid and
            # resourceVersion); the PATCH carries that resourceVersion, so the API server itself rejects it
            # (409 Conflict) if the object was replaced or changed in between. A conflict is a failure that
            # leaves the replacement alone and holds all cleanup (the Tenant's namespace would take it along).
            cur, _ = self.read_kind("Service", label="neg-marker-restore-check")
            if cur is not None and cur["metadata"]["uid"] == obj["metadata"]["uid"] and (cur["metadata"].get("labels") or {}).get(LABEL_AGENT_UID) == "tampered":
                patch = {"metadata": {"resourceVersion": cur["metadata"]["resourceVersion"], "labels": {LABEL_AGENT_UID: self.ids["agent_uid"]}}}
                rr = self.kubectl("neg-marker-restore", "patch", "services", AGENT_NAME, "-n", self.ns, "--type", "merge", "-p", json.dumps(patch))
                rec["restored"] = rr.ok
                if not rr.ok:
                    rec["restore_refused"] = rr.stderr.strip()[:300]
                    self.hold_cleanup = "the marker restoration was refused by the API server (%s)" % rr.stderr.strip()[:160]
                    self.failures.append("could not restore the marker label of the Service it tampered with: %s; the object was left as it is and all cleanup is held" % rr.stderr.strip()[:200])
            else:
                rec["restored"] = False
                self.hold_cleanup = "the Service is no longer the object the marker test tampered with"
                self.failures.append("the Service no longer matches the object the marker test tampered with; not restoring it, and all cleanup is held")
        self.negatives.append(rec)
        self.trials_f.write(jdump(rec) + "\n")
        self.trials_f.flush()
        if rec.get("outcome") != "PASS":
            self.failures.append("ownership-marker refusal boundary failed")
            return
        self.wait_for("the Agent to be Reconciled again after the marker was restored", lambda: self.agent_ok(), self.args.fixture_seconds)

    def agent_ok(self):
        a, err = self.get_json("agents.agentplane.io", AGENT_NAME, self.ns, label="agent-ok")
        if a is None:
            return False, err
        c = [x for x in (a.get("status") or {}).get("conditions", []) if x["type"] == "Reconciled"]
        return (bool(c) and c[0]["status"] == "True"), c

    # ---- cleanup: only what this run created, identity verified ---------------------------------------
    HELPER_KINDS = {"agents.agentplane.io": "Agent", "configmaps": "ConfigMap", "tenants.agentplane.io": "Tenant"}

    def delete_verified(self, kind_res, name, namespace, expect_uid):
        """Delete one object this run created, only if it is provably that object. Two layers:
        a preflight read (this run's label AND the UID recorded at creation) that refuses early, and the
        DELETE itself, sent by cmd/drift-delete with the recorded UID as a precondition in the request, so
        the API server rejects it atomically if a same-name replacement stands there (exit 3). There is no
        other delete path for cleanup. Returns (ok, message); a refusal is a failure, never a skip. NotFound
        (at the read or at the DELETE) is successful cleanup."""
        obj, err = self.get_json(kind_res, name, namespace, label="cleanup-verify")
        if obj is None:
            return err == "NotFound", "absent" if err == "NotFound" else err
        if (obj["metadata"].get("labels") or {}).get(RUN_LABEL) != self.run_id:
            return False, "the object does not carry this run's label; refusing to delete it"
        if obj["metadata"].get("uid") != expect_uid:
            return False, "the object's UID %s is not the UID this run recorded when it created it (%s); refusing to delete it" % (obj["metadata"].get("uid"), expect_uid)
        kind = self.HELPER_KINDS[kind_res]
        argv = [self.delete_helper, "--kubeconfig", self.kubeconfig, "--context", self.ctx, "--kind", kind, "--name", name]
        if namespace:
            argv += ["--namespace", namespace]
        argv += ["--uid", expect_uid]
        r = self.run("drift-delete:" + kind, argv, honor_interrupt=False)
        if r.ok:
            return True, r.stdout.strip().split("\n")[0][:200] or "deleted"
        if r.code == 3:
            return False, "the API server rejected the delete: its UID precondition shows the object is not the one this run created (%s)" % r.stderr.strip()[:200]
        return False, (r.stderr or r.stdout).strip()[:200]

    def cleanup_fixture(self):
        info = {"actions": []}
        self.cleanup_info = info
        if not self.created:
            return
        if self.hold_cleanup:
            # Deleting the Tenant would delete its namespace and everything in it, including any object that
            # replaced one of ours. Keep the fixture, the manager's evidence and the cluster state as they are.
            info["kept"] = self.tenant
            info["held"] = self.hold_cleanup
            self.failures.append("cleanup held, nothing was deleted: %s; the fixture Tenant %s remains in the cluster" % (self.hold_cleanup, self.tenant))
            return
        if self.manager is None or self.manager.done:
            self.failures.append("the manager is not running, so the Tenant finalizer cannot be released; the fixture Tenant %s was kept" % self.tenant)
            info["kept"] = self.tenant
            return
        for kind, name, uid in reversed(self.created):
            if kind == "Tenant":
                continue
            res = {"Agent": "agents.agentplane.io", "ConfigMap": "configmaps"}[kind]
            ok, msg = self.delete_verified(res, name, self.ns, uid)
            info["actions"].append({"delete": kind, "name": name, "ok": ok, "msg": msg})
            if not ok:
                # Fail closed: deleting the Tenant would delete its namespace and everything in it, including
                # whatever stands where our object should be. Keep the Tenant and the evidence.
                self.failures.append("cleanup: %s %s: %s; the Tenant %s was NOT deleted" % (kind, name, msg, self.tenant))
                info["kept"] = self.tenant
                return
        t_uid = [u for k, n, u in self.created if k == "Tenant"]
        if t_uid:
            ok, msg = self.delete_verified("tenants.agentplane.io", self.tenant, None, t_uid[0])
            info["actions"].append({"delete": "Tenant", "name": self.tenant, "ok": ok, "msg": msg})
            if not ok:
                self.failures.append("cleanup: Tenant %s: %s" % (self.tenant, msg))
                return
            deadline = time.monotonic() + self.args.cleanup_seconds
            gone = False
            while time.monotonic() < deadline:
                obj, err = self.get_json("tenants.agentplane.io", self.tenant, label="cleanup-wait")
                if obj is None and err == "NotFound":
                    gone = True
                    break
                time.sleep(1)
            info["tenant_gone"] = gone
            if not gone:
                self.failures.append("cleanup: Tenant %s still exists after %.0f s (its finalizer waits for the namespace); evidence kept, nothing forced" % (self.tenant, self.args.cleanup_seconds))
                return
            ns_obj, err = self.get_json("namespaces", self.ns, label="cleanup-ns")
            info["namespace_absent"] = ns_obj is None and err == "NotFound"
            if not info["namespace_absent"]:
                self.failures.append("cleanup: namespace %s still exists after the Tenant was released" % self.ns)
            after = self.outside_picture()
            info["outside_unchanged"] = after == self.others_before
            if after != self.others_before:
                self.failures.append("objects outside the fixture changed during the run: %s -> %s" % (jdump(self.others_before), jdump(after)))

    # ---- orchestration -----------------------------------------------------------------------------
    def operate(self):
        self.preflight()
        self.check_interrupt()
        self.start_manager()
        self.create_fixture()
        self.run_scenarios("repair")
        if not self.failures:
            self.negatives_run()
        if not self.failures:
            self.run_scenarios("namespace")

    def partial_reasons(self):
        """Why this run is not the full acceptance matrix (empty: it is)."""
        reasons = []
        if self.args.only:
            reasons.append("--only selected %s" % ", ".join(sorted(self.args.only)))
        if self.args.trials < TRIALS:
            reasons.append("--trials %d is below the required %d" % (self.args.trials, TRIALS))
        return reasons

    def finish_report(self):
        passed = [r for r in self.results if r.get("outcome") == "PASS"]
        per = {}
        timed = [r["elapsed_ns"] for r in self.results if r.get("elapsed_ns") is not None]
        for r in self.results:
            if r.get("elapsed_ns") is not None:
                per.setdefault(r["scenario"], []).append(r["elapsed_ns"])
        counts = {}
        for r in self.results:
            counts[r["scenario"]] = counts.get(r["scenario"], 0) + 1
        reasons = self.partial_reasons()
        report = {"cluster": self.cluster, "context": self.ctx, "run_id": self.run_id, "tenant": self.tenant, "trials": len(self.results),
                  "partial": bool(reasons), "partial_reasons": reasons, "trials_per_scenario": self.args.trials,
                  "required_trials_per_scenario": TRIALS, "scenarios_run": sorted(counts), "trial_counts": counts,
                  "passed": len(passed), "failed": len(self.results) - len(passed), "threshold_seconds": self.args.threshold_seconds,
                  "max_elapsed_ns": max(timed) if timed else None,
                  "per_scenario_elapsed_ns": per, "negatives": self.negatives, "partial_only_filter": self.args.only or None,
                  "failures": list(self.failures), "cleanup": self.cleanup_info, "finished_utc": utc_now()}
        if report["max_elapsed_ns"] is not None:
            report["max_elapsed_seconds"] = report["max_elapsed_ns"] / 1e9
        try:
            self.write_json("report.json", report)
        except OSError as exc:
            self.failures.append("could not write report.json: %s" % exc)
        return report

    def copy_manager_log(self):
        if self.manager is None:
            return
        dest = os.path.join(self.evidence, "manager.log")
        try:
            with open(dest, "xb") as f:
                offset = 0
                while True:
                    data = self.owner.log_read(self.manager, offset, 65536)
                    if not data:
                        break
                    f.write(data)
                    offset += len(data)
        except OSError as exc:
            self.failures.append("could not copy the manager log: %s" % exc)

    def main(self):
        state = {"code": 0, "interrupted": False}
        try:
            try:
                self.setup()
                self.operate()
            except Interrupted:
                state["interrupted"] = True
            except Die as exc:
                self.warn(str(exc))
                self.failures.append(str(exc))
                state["code"] = exc.code
            except BaseException as exc:
                self.failures.append("unexpected %s: %s" % (type(exc).__name__, exc))
                state["code"] = 1
        finally:
            self.finish(state)
        return self.exit_code(state)

    def setup(self):
        self.owner = op.Owner()
        self.owner.install_signal_handlers()
        self.wd = ow.Workdir.create("p1t6-drift", self.args.tmpdir)
        self.evidence = self.args.evidence_dir
        os.makedirs(self.evidence, mode=0o700, exist_ok=False)
        self.trials_f = open(os.path.join(self.evidence, "trials.jsonl"), "x", encoding="utf-8")
        self.commands_f = open(os.path.join(self.evidence, "commands.jsonl"), "x", encoding="utf-8")

    def finish(self, state):
        try:
            self.cleaning = True
            try:
                if self.created:
                    self.cleanup_fixture()
            except Die as exc:
                self.failures.append(str(exc))
            except BaseException as exc:
                self.failures.append("cleanup raised %s: %s" % (type(exc).__name__, exc))
            try:
                self.owner.shutdown(self.args.term_seconds, self.args.kill_seconds)
                for c in self.owner.children:
                    if c.state == op.State.LOST:
                        self.failures.append("%s: lost ownership (%s); it may still be running" % (c.name, c.lost_reason))
                    elif c.state != op.State.REAPED:
                        self.failures.append("%s: not collected within the reap deadline; cleanup is incomplete" % c.name)
                    elif c.escalated:
                        self.failures.append("%s ignored SIGTERM and had to be killed" % c.name)
                if self.manager is not None and self.manager.state == op.State.REAPED and self.manager.exit_code not in (0, None):
                    self.failures.append("the manager exited with status %s after SIGTERM" % self.manager.exit_code)
            except BaseException as exc:
                self.failures.append("shutdown raised %s: %s" % (type(exc).__name__, exc))
            try:
                if self.user_ctx_before is not None:
                    after = self.read_user_context()
                    self.cleanup_info["user_current_context_after"] = after
                    if after != self.user_ctx_before:
                        self.failures.append("the user's kubectl current context changed from '%s' to '%s'" % (self.user_ctx_before, after))
                    self.owner.shutdown(self.args.term_seconds, self.args.kill_seconds)
            except BaseException as exc:
                self.failures.append("context check raised %s: %s" % (type(exc).__name__, exc))
        finally:
            self.copy_manager_log()
            children = self.owner.children if self.owner else ()
            all_reaped = all(c.state == op.State.REAPED for c in children)
            if self.owner is not None:
                try:
                    self.owner.close()
                except BaseException as exc:
                    self.failures.append("closing capture descriptors raised %s: %s" % (type(exc).__name__, exc))
            self.finish_report()
            for f in (self.trials_f, self.commands_f):
                if f is not None:
                    try:
                        f.close()
                    except OSError:
                        pass
            if self.wd is not None:
                try:
                    if all_reaped:
                        result = self.wd.cleanup()
                        if not result.ok:
                            self.failures.extend(result.failures)
                    else:
                        self.failures.append("some child is lost or uncollected, so the private workdir %s was kept" % self.wd.path)
                except BaseException as exc:
                    self.failures.append("workdir cleanup raised %s: %s" % (type(exc).__name__, exc))
                finally:
                    self.wd._close_all()

    def exit_code(self, state):
        for f in self.failures:
            self.warn("test-drift: FAIL: " + f)
        if state["interrupted"] or (self.owner is not None and self.owner.interrupted is not None):
            return self.owner.interrupt_exit_code if self.owner and self.owner.interrupted is not None else 130
        if state["code"]:
            return state["code"]
        if self.failures:
            return 1
        ok = self.results and all(r.get("outcome") == "PASS" for r in self.results)
        if not ok:
            return 1
        reasons = self.partial_reasons()
        self.say("test-drift: %sall %d repair trials passed strictly under %.3f s%s; evidence: %s" % (
            "PARTIAL diagnostic run, NOT the acceptance matrix: " if reasons else "", len(self.results), self.args.threshold_seconds,
            " (" + "; ".join(reasons) + ")" if reasons else "", self.evidence))
        return 0


def RES_PROJ(kind):
    return KINDS[kind][4]


def positive(text):
    try:
        v = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError("%r is not a number" % text)
    if not math.isfinite(v) or v <= 0:
        raise argparse.ArgumentTypeError("%r must be a finite number > 0" % text)
    return v


def threshold(text):
    v = positive(text)
    if v > THRESHOLD_SECONDS:
        raise argparse.ArgumentTypeError("%r exceeds the %g s maximum; the threshold can only be lowered" % (text, THRESHOLD_SECONDS))
    return v


def build_parser():
    ap = argparse.ArgumentParser(prog="test-drift.py", description=__doc__.split("\n")[0])
    ap.add_argument("--cluster", required=True, help="must be exactly '%s'" % AUTHORIZED_CLUSTER)
    ap.add_argument("--evidence-dir", default=None)
    ap.add_argument("--tmpdir", default=os.environ.get("TMPDIR") or None)
    ap.add_argument("--threshold-seconds", type=threshold, default=THRESHOLD_SECONDS, help="at most %g; lower values only make a run stricter" % THRESHOLD_SECONDS)
    ap.add_argument("--trials", type=int, default=TRIALS)
    ap.add_argument("--poll-seconds", type=positive, default=0.1)
    ap.add_argument("--settle-seconds", type=float, default=2.0)
    ap.add_argument("--fixture-seconds", type=positive, default=180.0)
    ap.add_argument("--cleanup-seconds", type=positive, default=240.0)
    ap.add_argument("--refusal-seconds", type=positive, default=40.0)
    ap.add_argument("--manager-ready-seconds", type=positive, default=60.0)
    ap.add_argument("--command-timeout", type=positive, default=None)
    ap.add_argument("--term-seconds", type=positive, default=10.0)
    ap.add_argument("--kill-seconds", type=positive, default=5.0)
    ap.add_argument("--only", action="append", default=[], help="run only this scenario (the report says it is partial)")
    ap.add_argument("--with-negatives", action="store_true", help="with --only: still run the negative boundaries")
    return ap


def main(argv=None, out=None, err=None, tool_overrides=None):
    args = build_parser().parse_args(argv)
    if args.trials < 1:
        print("test-drift: --trials must be at least 1", file=sys.stderr)
        return 2
    if args.evidence_dir is None:
        args.evidence_dir = os.path.join(REPO, "tmp", "drift", datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"))
    d = Drift(args, out or sys.stdout, err or sys.stderr, tool_overrides=tool_overrides)
    return d.main()


if __name__ == "__main__":
    sys.exit(main())
