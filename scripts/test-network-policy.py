#!/usr/bin/env python3
"""P1-T8 runner. Live operations are limited to the separately authorized named kind cluster."""

import argparse
import hashlib
import io
import ipaddress
import json
import os
import platform
import re
import signal
import sys
import tarfile
import time
import urllib.error
from urllib.parse import urlparse
import urllib.request
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(HERE, "lib"))
import owned_process as op  # noqa: E402
import owned_workdir as ow  # noqa: E402

AUTHORIZED_CLUSTER = "agentplane-p1-netpol"
CONTEXT = "kind-agentplane-p1-netpol"
RUN_LABEL = "agentplane.io/p1-t8-run"
LABEL_TENANT = "agentplane.io/tenant"
LABEL_TENANT_UID = "agentplane.io/tenant-uid"
NETWORK_POLICY_NAME = "default-deny-all"
DEFAULT_PROBE_DOCKERFILE = "deploy/kind/netpol/Dockerfile"
PHASE1_AGENT_DOCKERFILE = "deploy/kind/netpol/phase1-agent.Dockerfile"
PHASE1_AGENT_PORT = 8080
MANUAL_PROBE_PORT = 18080
LABEL_AGENT = "agentplane.io/agent"
LABEL_AGENT_UID = "agentplane.io/agent-uid"
KIND_AGENT = "agents.agentplane.io"
AGENT_API_VERSION = "agentplane.io/v1alpha1"
APPS_API_VERSION = "apps/v1"
# Fixture settings for the synthetic Agent (not measured results).
AGENT_RESOURCES = {"requests": {"cpu": "10m", "memory": "16Mi"}, "limits": {"cpu": "100m", "memory": "64Mi"}}
AGENT_BUDGET = {"tokensPerDay": 1000, "requestsPerMinute": 10}
AGENT_MODEL = "mock-large"
AGENT_WAIT_SECONDS = 180
DRIFT_PORT = 18081
DRIFT_LIMIT_SECONDS = 30.0   # strictly less than: 30.000 s or more fails
DRIFT_POLL_SECONDS = 0.25
CLEANUP_WAIT_SECONDS = 180
EXPECTED_PHASE1_TRIALS = 13  # four restored baselines plus nine acceptance rows
SENSITIVITY_PATHS = ("control-to-tenant", "tenant-to-control", "agent-to-control", "control-to-agent")
POD_CIDR = "10.244.0.0/16"
CHART_VERSION = "1.20.5"
CHART_DIGEST = "sha256:873a782bf1064b08fbb05f64c4ed50fcb66d6f05f981f817bddd91f038b69935"
AGENT_IMAGE = "quay.io/cilium/cilium:v1.20.5@sha256:aa72499f075ad729947ea91b026218aceba24f1a8e4534bf36b8368c7c561526"
OPERATOR_IMAGE = "quay.io/cilium/operator-generic:v1.20.5@sha256:c6e7de6665aa9701db86c4fe46828a75a0d167afe084a9ffb5bce34b2c4fa8c4"
ALLOWED_TOOLS = {"kind", "docker", "kubectl", "helm", "go", "manager", "cleanup"}
TIMEOUTS = {"kind": 300.0, "docker": 60.0, "kubectl": 60.0, "helm": 360.0, "go-build": 600.0, "manager": 30.0, "cleanup": 60.0}
MAX_CAPTURE = 4 << 20


class RunError(Exception):
    pass


class IdentityMismatch(RunError):
    """A re-read fixture is not the object this run created (different UID or run label); fail closed at once."""


class Interrupted(Exception):
    pass


class CommandResult:
    def __init__(self, label, argv, code, stdout, stderr, duration_ns, log_names):
        self.label = label
        self.argv = argv
        self.code = code
        self.stdout = stdout
        self.stderr = stderr
        self.duration_ns = duration_ns
        self.log_names = log_names


def utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_kind_clusters(output):
    return {line.strip() for line in output.splitlines() if line.strip()}


def require_cluster_absent(output):
    if AUTHORIZED_CLUSTER in parse_kind_clusters(output):
        raise RunError("authorized cluster name already exists; refusing to reuse or modify it")


def kubectl_argv(kubeconfig, *args):
    return ["kubectl", "--kubeconfig", kubeconfig, "--context", CONTEXT, *args]


def helm_argv(kubeconfig, *args):
    return ["helm", *args, "--kubeconfig", kubeconfig, "--kube-context", CONTEXT]


def verify_private_kubeconfig_view(raw):
    """Validate kubectl's JSON view without returning any credential material."""
    try:
        cfg = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise RunError("private kubeconfig view is not valid JSON: %s" % exc)
    if cfg.get("current-context") != CONTEXT:
        raise RunError("private kubeconfig current-context is not the authorized context")
    contexts = cfg.get("contexts") or []
    clusters = cfg.get("clusters") or []
    users = cfg.get("users") or []
    if len(contexts) != 1 or len(clusters) != 1 or len(users) != 1:
        raise RunError("private kubeconfig must contain exactly one context, cluster and user")
    context = contexts[0].get("name")
    if context != CONTEXT:
        raise RunError("private kubeconfig contains an unexpected context")
    cluster_names = {item.get("name") for item in clusters}
    user_names = {item.get("name") for item in users}
    context_body = contexts[0].get("context") or {}
    if cluster_names != {CONTEXT} or context_body.get("cluster") != CONTEXT or context_body.get("user") not in user_names:
        raise RunError("private context does not reference its sole cluster and user")
    server = ((clusters[0].get("cluster") or {}).get("server"))
    parsed = urlparse(server or "")
    if parsed.scheme != "https" or parsed.hostname not in ("127.0.0.1", "localhost", "::1"):
        raise RunError("private kubeconfig API server is not a loopback HTTPS endpoint")
    if (clusters[0].get("cluster") or {}).get("proxy-url"):
        raise RunError("private kubeconfig must not route through a proxy")
    auth = users[0].get("user") or {}
    if "exec" in auth or "auth-provider" in auth:
        raise RunError("private kubeconfig unexpectedly uses external credential execution")
    return {"context": CONTEXT, "contexts": 1, "clusters": 1, "users": 1}


def is_local_docker_endpoint(endpoint):
    parsed = urlparse(endpoint or "")
    return parsed.scheme == "unix" and not parsed.netloc and parsed.path.startswith("/") and ".." not in parsed.path.split("/")


def parse_nodes(raw):
    try:
        doc = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise RunError("NodeList is not valid JSON: %s" % exc)
    nodes = doc.get("items")
    if not isinstance(nodes, list) or len(nodes) != 3:
        raise RunError("dedicated topology requires exactly three nodes")
    pools = {}
    for node in nodes:
        metadata = node.get("metadata") or {}
        labels = metadata.get("labels") or {}
        version = ((node.get("status") or {}).get("nodeInfo") or {}).get("kubeletVersion")
        if version != "v1.35.0":
            raise RunError("node %s has unexpected kubelet version %r" % (metadata.get("name"), version))
        if "node-role.kubernetes.io/control-plane" in labels:
            pools["control-plane"] = metadata.get("name")
        else:
            pool = labels.get("agentplane.io/pool")
            if pool not in ("system", "tenant") or pool in pools:
                raise RunError("unexpected or duplicate worker pool label %r" % pool)
            pools[pool] = metadata.get("name")
            if pool == "tenant":
                taints = (node.get("spec") or {}).get("taints") or []
                if not any(t.get("key") == "agentplane.io/pool" and t.get("value") == "tenant"
                           and t.get("effect") == "NoSchedule" for t in taints):
                    raise RunError("tenant worker lacks the approved NoSchedule taint")
        if (node.get("status") or {}).get("conditions") is None:
            raise RunError("node has no Ready condition data")
        ready = next((c.get("status") for c in node["status"]["conditions"] if c.get("type") == "Ready"), None)
        if ready != "True":
            raise RunError("node %s is not Ready" % metadata.get("name"))
    if set(pools) != {"control-plane", "system", "tenant"}:
        raise RunError("nodes do not match control-plane/system/tenant topology")
    return pools


def kernel_at_least_510(version):
    match = re.match(r"^(\d+)\.(\d+)(?:\.(\d+))?", version or "")
    return bool(match and (int(match.group(1)), int(match.group(2))) >= (5, 10))


def classify_connectivity(code, stdout, stderr, expected_allow, listener_healthy, positives_passed):
    """Classify probe outcomes without treating arbitrary exec/listener errors as policy denies."""
    output = stdout + "\n" + stderr
    if not listener_healthy or not positives_passed:
        raise RunError("connectivity result is invalid: listener health or same-run positive control failed")
    if expected_allow:
        if code == 0 and "TCP_OK" in output:
            return "PASS_ALLOW"
        raise RunError("expected TCP allow did not complete a successful probe exchange")
    if code == 0:
        raise RunError("expected TCP deny, but the probe connected successfully")
    if "DIAL_CONNECT_FAILED:" in output:
        return "PASS_DENY"
    if "DIAL_RESPONSE_FAILED:" in output:
        raise RunError("TCP connected but listener response was unhealthy; this is not a policy deny")
    raise RunError("TCP denial is unclassified; refusing to count an arbitrary command failure")


def classify_dns(code, stdout, stderr, expected_allow, positives_passed):
    output = stdout + "\n" + stderr
    if not positives_passed:
        raise RunError("DNS result is invalid: same-run positive DNS control failed")
    if expected_allow:
        if code == 0 and "DNS_TCP_OK" in output:
            return "PASS_ALLOW"
        raise RunError("expected TCP DNS exchange did not succeed")
    if code == 0:
        raise RunError("expected DNS deny, but the exchange succeeded")
    if "DNS_CONNECT_FAILED:" in output:
        return "PASS_DENY"
    if "DNS_RESPONSE_FAILED:" in output:
        raise RunError("DNS TCP connected but response failed; this is not a policy deny")
    raise RunError("DNS denial is unclassified; refusing to count an arbitrary command failure")


def require_created_identity(obj, kind, name, created_uid, run_id):
    """Require a re-read object to be the exact object CREATE returned, owned by this run."""
    meta = (obj or {}).get("metadata") or {}
    if meta.get("uid") != created_uid:
        raise IdentityMismatch("%s %s is not the object this run created: UID %r differs from the created UID %r"
                               % (kind, name, meta.get("uid"), created_uid))
    if (meta.get("labels") or {}).get(RUN_LABEL) != run_id:
        raise IdentityMismatch("%s %s does not carry this run's label" % (kind, name))


def require_namespace_identity(obj, name, expected_uid, run_id=None, tenant=None):
    """Require a Namespace to be the recorded one: same UID and, as applicable, this run's label or the exact Tenant markers."""
    meta = (obj or {}).get("metadata") or {}
    labels = meta.get("labels") or {}
    if not meta.get("uid"):
        raise IdentityMismatch("Namespace %s has no UID" % name)
    if expected_uid is not None and meta.get("uid") != expected_uid:
        raise IdentityMismatch("Namespace %s is not the recorded namespace: UID %r differs from %r"
                               % (name, meta.get("uid"), expected_uid))
    if meta.get("name") not in (None, name):
        raise IdentityMismatch("Namespace read returned a different name than %s" % name)
    if run_id is not None and labels.get(RUN_LABEL) != run_id:
        raise IdentityMismatch("Namespace %s does not carry this run's label" % name)
    if tenant is not None:
        if labels.get(LABEL_TENANT) != tenant["name"] or labels.get(LABEL_TENANT_UID) != tenant["uid"]:
            raise IdentityMismatch("Namespace %s lacks the exact ownership markers of Tenant %s (%s)"
                                   % (name, tenant["name"], tenant["uid"]))


def verify_tenant_policy(obj, tenant_name, tenant_uid):
    meta = obj.get("metadata") or {}
    labels = meta.get("labels") or {}
    spec = obj.get("spec") or {}
    if meta.get("name") != NETWORK_POLICY_NAME or meta.get("namespace") != tenant_name:
        raise RunError("controller policy has an unexpected name or namespace")
    if labels.get(LABEL_TENANT) != tenant_name or labels.get(LABEL_TENANT_UID) != tenant_uid:
        raise RunError("controller policy ownership labels do not match the recorded Tenant")
    if spec.get("podSelector") not in ({}, {"matchLabels": {}}, {"matchExpressions": []}):
        raise RunError("controller policy is not the empty all-Pod selector")
    if set(spec.get("policyTypes") or []) != {"Ingress", "Egress"}:
        raise RunError("controller policy must include both Ingress and Egress")
    if spec.get("ingress") or spec.get("egress"):
        raise RunError("controller default-deny policy unexpectedly contains allow rules")
    return {"uid": meta.get("uid"), "name": meta["name"], "namespace": meta["namespace"]}


def runtime_image_ids(pod, pinned_image, what):
    """Verify a Cilium Pod against its exact digest-pinned image reference.

    The Pod spec reference is the requested identity. Each container must be running
    and report a non-empty runtime `imageID`. That value is runtime-specific diagnostic
    evidence (for containerd it is not the OCI index digest) and is never compared to the pin.
    """
    containers = (pod.get("spec") or {}).get("containers") or []
    if not containers or any(c.get("image") != pinned_image for c in containers):
        raise RunError("%s Pod spec does not use the exact pinned image" % what)
    states = (pod.get("status") or {}).get("containerStatuses") or []
    if len(states) != len(containers):
        raise RunError("%s Pod does not report a status for every container" % what)
    ids = []
    for state in states:
        if "running" not in (state.get("state") or {}):
            raise RunError("%s container is not running" % what)
        image_id = state.get("imageID")
        if not isinstance(image_id, str) or not image_id.strip():
            raise RunError("%s container has no runtime-reported imageID" % what)
        ids.append(image_id)
    return ids


def agent_label_set(tenant, agent_name, agent_uid):
    """The four labels the Agent controller puts on every child and every generated Pod."""
    return {LABEL_TENANT: tenant["name"], LABEL_TENANT_UID: tenant["uid"],
            LABEL_AGENT: agent_name, LABEL_AGENT_UID: agent_uid}


def label_selector(labels):
    return ",".join("%s=%s" % (key, labels[key]) for key in sorted(labels))


def require_identity(obj, what, name, uid, namespace=None):
    """The object is the recorded one: it has a UID (equal to the recorded one when given), the expected
    name and namespace, and is not terminating. A different UID is a replacement and is never adopted."""
    meta = (obj or {}).get("metadata") or {}
    if not meta.get("uid"):
        raise IdentityMismatch("%s has no UID" % what)
    if uid is not None and meta["uid"] != uid:
        raise IdentityMismatch("%s was replaced: UID %r differs from the recorded %r" % (what, meta["uid"], uid))
    if name is not None and meta.get("name") != name:
        raise IdentityMismatch("%s has name %r, expected %r" % (what, meta.get("name"), name))
    if namespace is not None and meta.get("namespace") not in (None, namespace):
        raise IdentityMismatch("%s is in namespace %r, expected %r" % (what, meta.get("namespace"), namespace))
    if meta.get("deletionTimestamp"):
        raise IdentityMismatch("%s is terminating" % what)


def controller_ref(obj, what):
    refs = (obj.get("metadata") or {}).get("ownerReferences") or []
    controllers = [ref for ref in refs if ref.get("controller") is True]
    if len(controllers) != 1:
        raise IdentityMismatch("%s has %d controller owner references, expected exactly one" % (what, len(controllers)))
    return controllers[0]


def require_controller_owner(obj, what, kind, api_version, name, uid):
    """One controller ownerReference naming the expected kind, name and UID (a matching name alone is not ownership)."""
    ref = controller_ref(obj, what)
    if (not uid or ref.get("kind") != kind or ref.get("apiVersion") != api_version or ref.get("uid") != uid
            or (name is not None and ref.get("name") != name)):
        raise IdentityMismatch("%s is not controlled by %s %s (%s)" % (what, kind, name, uid))


def require_labels(obj, what, expected):
    labels = (obj.get("metadata") or {}).get("labels") or {}
    for key, value in expected.items():
        if labels.get(key) != value:
            raise IdentityMismatch("%s lacks label %s=%s" % (what, key, value))


def verify_workload_pod_spec(pod, agent_name, image, resources=None):
    """The generated Pod keeps the ADR-009 contract: hardened, token-less, tenant-pool, image entrypoint, exact resources."""
    resources = AGENT_RESOURCES if resources is None else resources
    spec = pod.get("spec") or {}
    for flag in ("hostNetwork", "hostPID", "hostIPC"):
        if spec.get(flag):
            raise IdentityMismatch("workload Pod sets %s" % flag)
    if spec.get("serviceAccountName") != agent_name or spec.get("automountServiceAccountToken") is not False:
        raise IdentityMismatch("workload Pod does not use its own token-less ServiceAccount")
    if spec.get("initContainers") or spec.get("ephemeralContainers"):
        raise IdentityMismatch("workload Pod has init or ephemeral containers; the fixture is a single process")
    for volume in spec.get("volumes") or []:
        if "hostPath" in volume:
            raise IdentityMismatch("workload Pod mounts a host path")
        # A ServiceAccount token is recognized by what the volume projects, never by what it is called.
        sources = (volume.get("projected") or {}).get("sources") or []
        if any("serviceAccountToken" in source for source in sources) or str(volume.get("name", "")).startswith("kube-api-access"):
            raise IdentityMismatch("workload Pod mounts a ServiceAccount API token")
    pod_context = spec.get("securityContext") or {}
    if pod_context.get("runAsNonRoot") is not True or (pod_context.get("seccompProfile") or {}).get("type") != "RuntimeDefault":
        raise IdentityMismatch("workload Pod security context is not the hardened baseline")
    if (spec.get("nodeSelector") or {}).get("agentplane.io/pool") != "tenant":
        raise IdentityMismatch("workload Pod does not select the tenant pool")
    containers = spec.get("containers") or []
    if len(containers) != 1:
        raise IdentityMismatch("workload Pod must have exactly one container")
    container = containers[0]
    if container.get("image") != image:
        raise IdentityMismatch("workload Pod image is not the run's Agent image")
    if container.get("command") or container.get("args"):
        raise IdentityMismatch("workload Pod command/args must stay unset (the image entrypoint runs)")
    for port in container.get("ports") or []:
        if port.get("hostPort"):
            raise IdentityMismatch("workload container publishes a host port")
    for mount in container.get("volumeMounts") or []:
        if str(mount.get("mountPath", "")).rstrip("/").startswith("/var/run/secrets/kubernetes.io/serviceaccount"):
            raise IdentityMismatch("workload container mounts the ServiceAccount token path")
    context = container.get("securityContext") or {}
    if (context.get("capabilities") or {}).get("add"):
        raise IdentityMismatch("workload container adds Linux capabilities")
    if (context.get("runAsNonRoot") is not True or context.get("readOnlyRootFilesystem") is not True
            or context.get("allowPrivilegeEscalation") is not False or context.get("privileged")
            or (context.get("capabilities") or {}).get("drop") != ["ALL"]
            or (context.get("seccompProfile") or {}).get("type") != "RuntimeDefault"):
        raise IdentityMismatch("workload container security context is not the hardened baseline")
    declared = container.get("resources") or {}
    if {key: declared.get(key) for key in ("requests", "limits")} != resources or set(declared) - {"requests", "limits"}:
        raise IdentityMismatch("workload container resources differ from the Agent fixture")


def service_managed_state(service, labels):
    """True when the Service has exactly its controller-managed fields: ClusterIP, the four-label selector and
    the single TCP port 8080 targeting 8080 (the fields the drift edit changes and the controller must restore)."""
    spec = service.get("spec") or {}
    ports = [{k: p.get(k) for k in ("name", "port", "protocol", "targetPort")} for p in spec.get("ports") or []]
    return (spec.get("type") == "ClusterIP" and spec.get("selector") == labels
            and ports == [{"name": "http", "port": PHASE1_AGENT_PORT, "protocol": "TCP", "targetPort": PHASE1_AGENT_PORT}])


def cilium_install_set_args():
    """The plan's pinned Cilium --set arguments. The chart renders image@<digest>, so the digest values
    must keep their "sha256:" prefix (a bare hex digest renders an invalid image reference)."""
    return ["--set", "ipam.mode=kubernetes", "--set", "kubeProxyReplacement=false",
            "--set", "operator.replicas=1", "--set", "envoy.enabled=false",
            "--set", "hubble.enabled=false", "--set", "image.useDigest=true",
            "--set", "image.digest=" + AGENT_IMAGE.split("@", 1)[1],
            "--set", "operator.image.useDigest=true",
            "--set", "operator.image.genericDigest=" + OPERATOR_IMAGE.split("@", 1)[1]]


def evidence_task(phase1):
    """Task id and evidence root name for a run mode (P1-T9 only in the opt-in Phase 1 exit mode)."""
    return "P1-T9" if phase1 else "P1-T8"


def evidence_base(phase1):
    return os.path.join(REPO, "agents", "runs", evidence_task(phase1))


def image_context(dockerfile_rel, probe_bin):
    """A minimal tar build context: exactly one Dockerfile and the locally built probe, nothing else.

    Never stream the private workdir (kubeconfig, logs) to Docker.
    """
    context = io.BytesIO()
    with tarfile.open(fileobj=context, mode="w") as archive:
        for name, path in ((dockerfile_rel, os.path.join(REPO, dockerfile_rel)), ("bin/netpol-probe", probe_bin)):
            with open(path, "rb") as source:
                data = source.read()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755 if name == "bin/netpol-probe" else 0o644
            archive.addfile(info, io.BytesIO(data))
    return context.getvalue()


def child_environment(base=None):
    env = dict(os.environ if base is None else base)
    for key in ("KUBECONFIG", "KUBERNETES_SERVICE_HOST", "KUBERNETES_SERVICE_PORT", "KUBERNETES_SERVICE_PORT_HTTPS",
                "DOCKER_HOST", "DOCKER_CONTEXT"):
        env.pop(key, None)
    return env


def probe_goarch(machine=None):
    """Linux GOARCH for the probe image: Docker Desktop runs a Linux VM of the host's architecture."""
    machine = (machine or platform.machine()).lower()
    mapping = {"arm64": "arm64", "aarch64": "arm64", "x86_64": "amd64", "amd64": "amd64"}
    if machine not in mapping:
        raise RunError("unsupported host architecture for the probe image: %r" % machine)
    return mapping[machine]


def probe_build_environment(machine=None):
    """The probe runs in a Linux scratch image, so it must be a static linux binary, not a host (Mach-O) build."""
    env = go_build_environment()
    env["GOOS"] = "linux"
    env["GOARCH"] = probe_goarch(machine)
    env["CGO_ENABLED"] = "0"
    return env


def go_build_environment():
    env = child_environment()
    env.pop("GOFLAGS", None)
    env.pop("GOWORK", None)
    env.pop("GOENV", None)
    env["GOTOOLCHAIN"] = "local"
    env["GOWORK"] = "off"
    env["GOENV"] = "off"
    return env


class NetworkPolicyRun:
    """One foreground owner of every command and manager process in a P1-T8 run."""

    # Class-level defaults: the default (P1-T8) mode is the behavior of a run that never opts in.
    phase1 = False
    task = "P1-T8"
    workload_image = None
    workload_image_id = None
    agent = None            # accepted snapshot of the Agent, its children and its generated Pod
    agent_created = None
    agent_verified = False
    drift_verified = False
    agent_cleanup_verified = False
    sensitivity_confirmed = False   # the policy's absence was observed after the DELETE (attempted is sensitivity_mutated)
    sensitivity_results = ()
    dns_ip = None

    def __init__(self, args, out, err, tool_overrides=None, mono=time.monotonic, sleep=time.sleep):
        if args.cluster != AUTHORIZED_CLUSTER:
            raise RunError("only the owner-authorized cluster %s is permitted" % AUTHORIZED_CLUSTER)
        self.args, self.out, self.err = args, out, err
        self.phase1 = bool(getattr(args, "phase1_exit", False))
        self.task = evidence_task(self.phase1)
        self.workload_image = None
        self.workload_image_id = None
        self.mono, self.sleep = mono, sleep
        self.tool_overrides = dict(tool_overrides or {})
        unknown = set(self.tool_overrides) - ALLOWED_TOOLS
        if unknown:
            raise RunError("tool_overrides contains unsupported keys: %s" % ", ".join(sorted(unknown)))
        self.owner = None
        self.wd = None
        self.evidence = None
        self.commands = []
        self.trials = []
        self.command_counter = 0
        self.children = []
        self.manager = None
        self.cluster_created = False
        self.fixtures = []
        self.failures = []
        self.cleanup_refused = False
        self.cleaning = False
        self.output_failed = False
        self.user_context_before = None
        self.user_context_after = None
        self.kubeconfig = None
        self.run_id = None
        self.image = None
        self.image_id = None
        self.tenant_records = {}
        self.namespaces = {}
        self.pods = {}
        self.control_namespace = None
        self.control_namespace_uid = None
        self.started_ns = time.time_ns()
        self.matrix_complete = False
        self.cleanup_complete = False
        self.cluster_deleted = False
        self.sensitivity_mutated = False   # set before the sensitivity policy DELETE is issued
        self.restoration_verified = False  # set only after the controller policy is back, new UID, ownership verified
        self.outcome = "INCOMPLETE"

    def say(self, message):
        try:
            self.out.write("p1-t8: " + message + "\n")
            self.out.flush()
        except (OSError, ValueError):
            self.output_failed = True

    def warn(self, message):
        try:
            self.err.write("p1-t8: ERROR: " + message + "\n")
            self.err.flush()
        except (OSError, ValueError):
            self.output_failed = True

    def check_interrupt(self):
        if self.owner is not None and self.owner.interrupted is not None and not self.cleaning:
            raise Interrupted()

    def argv(self, tool, *args):
        if tool in ("manager", "cleanup") and self.wd is not None:
            default = self.wd.file_path(tool)
        else:
            default = tool
        exe = self.tool_overrides.get(tool, default)
        return [exe, *args]

    def command_timeout(self, tool, label):
        if label.startswith("go-build:"):
            return TIMEOUTS["go-build"]
        return TIMEOUTS.get(tool, TIMEOUTS["kubectl"])

    def run_command(self, tool, label, args, timeout=None, env=None, stdin_bytes=None, keep_output=True):
        if self.owner is None or self.wd is None:
            raise RunError("runner is not initialized")
        self.command_counter += 1
        stem = "%04d-%s" % (self.command_counter, re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-"))
        out_name, err_name = stem + ".out", stem + ".err"
        out_fd = self.wd.create_file(out_name)
        err_fd = self.wd.create_file(err_name)
        in_fd = None
        try:
            if stdin_bytes is not None:
                in_name = stem + ".in"
                in_fd = self.wd.create_file(in_name)
                view = memoryview(stdin_bytes)
                while view:
                    written = os.write(in_fd, view)
                    view = view[written:]
                os.close(in_fd)
                in_fd = self.wd.open_read(in_name)
            command_args = list(args)
            if command_args and os.path.basename(command_args[0]) == tool:
                command_args.pop(0)
            argv = self.argv(tool, *command_args)
            start = time.monotonic_ns()
            child = self.owner.spawn(argv, log_fd=out_fd, stderr_fd=err_fd, stdin_fd=in_fd, name=label,
                                     env=child_environment() if env is None else env)
            self.children.append(child)
        finally:
            for fd in (out_fd, err_fd, in_fd):
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
        end = self.mono() + (timeout if timeout is not None else self.command_timeout(tool, label))
        while True:
            self.owner.poll(child)
            if child.done:
                break
            if self.owner.interrupted is not None and not self.cleaning:
                self.owner.shutdown(10.0, 5.0, children=[child])
                self.persist_child_logs(stem, self.read_child_log(child, "stdout"), self.read_child_log(child, "stderr"))
                self.flush_jsonl("commands.jsonl", {"n": self.command_counter, "label": label,
                                   "argv": argv, "state": child.state, "exit": child.exit_code,
                                   "interrupted": True})
                raise Interrupted()
            if self.mono() >= end:
                self.owner.shutdown(10.0, 5.0, children=[child])
                self.persist_child_logs(stem, self.read_child_log(child, "stdout"), self.read_child_log(child, "stderr"))
                self.flush_jsonl("commands.jsonl", {"n": self.command_counter, "label": label,
                                   "argv": argv, "state": child.state, "exit": child.exit_code,
                                   "timed_out": True})
                raise RunError("%s timed out after %.1f seconds (state %s)" % (label, timeout or self.command_timeout(tool, label), child.state))
            self.sleep(0.02)
        elapsed = time.monotonic_ns() - start
        stdout = self.read_child_log(child, "stdout")
        stderr = self.read_child_log(child, "stderr")
        if keep_output:
            self.persist_child_logs(stem, stdout, stderr)
        record = {"n": self.command_counter, "label": label, "argv": argv, "state": child.state,
                  "exit": child.exit_code, "duration_ns": elapsed,
                  "stdout_sha256": hashlib.sha256(stdout).hexdigest(),
                  "stderr_sha256": hashlib.sha256(stderr).hexdigest(),
                  "stdout_bytes": len(stdout), "stderr_bytes": len(stderr)}
        self.commands.append(record)
        self.flush_jsonl("commands.jsonl", record)
        return CommandResult(label, argv, child.exit_code, stdout.decode("utf-8", "replace"),
                             stderr.decode("utf-8", "replace"), elapsed, (out_name, err_name))

    def read_child_log(self, child, stream):
        chunks = []
        offset = 0
        while True:
            data = self.owner.log_read(child, offset, 65536, stream=stream)
            if not data:
                break
            chunks.append(data)
            offset += len(data)
            if offset > MAX_CAPTURE:
                raise RunError("%s output exceeded the %d-byte capture limit" % (child.name, MAX_CAPTURE))
        return b"".join(chunks)

    def persist_child_logs(self, stem, stdout, stderr):
        os.makedirs(os.path.join(self.evidence, "commands"), mode=0o700, exist_ok=True)
        for suffix, data in (("out", stdout), ("err", stderr)):
            path = os.path.join(self.evidence, "commands", stem + "." + suffix)
            with open(path, "xb") as stream:
                stream.write(data)

    def flush_jsonl(self, name, record):
        path = os.path.join(self.evidence, name)
        with open(path, "a", encoding="utf-8") as stream:
            stream.write(json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n")
            stream.flush()

    def init(self):
        self.owner = op.Owner()
        self.owner.install_signal_handlers()
        self.wd = ow.Workdir.create("p1t8-netpol")
        self.run_id = os.urandom(4).hex()
        base = evidence_base(self.phase1)
        os.makedirs(base, mode=0o700, exist_ok=True)
        self.evidence = os.path.join(base, "live-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + self.run_id)
        os.mkdir(self.evidence, 0o700)
        for name in ("commands.jsonl", "trials.jsonl", "preflight.json", "cleanup.json", "report.json"):
            with open(os.path.join(self.evidence, name), "x", encoding="utf-8"):
                pass
        kube_fd = self.wd.create_file("kubeconfig")
        os.close(kube_fd)
        self.kubeconfig = self.wd.file_path("kubeconfig")
        self.image = "agentplane/p1-t8-probe:" + self.run_id
        if self.phase1:
            self.workload_image = "agentplane/p1-t9-agent:" + self.run_id

    def read_user_context(self):
        """Read only the user's effective current context, preserving ambient KUBECONFIG; store a hash only."""
        result = self.run_command("kubectl", "user-context-read", ["kubectl", "config", "view", "--minify", "-o", "jsonpath={.current-context}"],
                                  timeout=15.0, env=dict(os.environ), keep_output=False)
        if result.code != 0:
            raise RunError("could not read the user's current kubectl context (exit %s)" % result.code)
        value = result.stdout
        if not value:
            raise RunError("the user's current kubectl context is empty; refusing an unverifiable context-preservation run")
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    def explicit_kubectl(self, *args):
        return kubectl_argv(self.kubeconfig, *args)

    def command(self, tool, label, args, timeout=None, env=None, stdin_bytes=None,
                allowed=(0,), keep_output=True):
        result = self.run_command(tool, label, args, timeout=timeout, env=env,
                                  stdin_bytes=stdin_bytes, keep_output=keep_output)
        if result.code not in allowed:
            raise RunError("%s exited %s; see %s" % (label, result.code, ", ".join(result.log_names)))
        return result

    def kubectl(self, label, *args, **kwargs):
        return self.command("kubectl", label, self.explicit_kubectl(*args), **kwargs)

    def helm(self, label, *args, **kwargs):
        return self.command("helm", label, helm_argv(self.kubeconfig, *args), **kwargs)

    def json_command(self, label, *args, **kwargs):
        result = self.kubectl(label, *args, **kwargs)
        try:
            return json.loads(result.stdout)
        except ValueError as exc:
            raise RunError("%s returned invalid JSON: %s" % (label, exc))

    def write_jsonl(self, name, record):
        self.flush_jsonl(name, record)

    def wait_until(self, label, predicate, timeout=180.0, interval=2.0):
        end = self.mono() + timeout
        last = None
        while self.mono() < end:
            self.check_interrupt()
            try:
                last = predicate()
                if last:
                    return last
            except IdentityMismatch:
                raise
            except RunError as exc:
                last = str(exc)
            self.sleep(interval)
        raise RunError("timed out waiting for %s; last observation: %r" % (label, last))

    def save_json(self, name, value):
        path = os.path.join(self.evidence, name)
        with open(path, "w", encoding="utf-8") as stream:
            json.dump(value, stream, sort_keys=True, indent=2)
            stream.write("\n")
            stream.flush()

    def preflight(self):
        self.user_context_before = self.read_user_context()
        env = child_environment()
        result = self.command("kind", "cluster-inventory-before", ["get", "clusters"], env=env, keep_output=False)
        require_cluster_absent(result.stdout)
        docker_context = self.command("docker", "docker-context-endpoint", ["context", "inspect", "--format", "{{.Endpoints.docker.Host}}"], env=env, keep_output=False)
        endpoint = docker_context.stdout.strip()
        if not is_local_docker_endpoint(endpoint):
            raise RunError("Docker context endpoint is not a local Unix socket; refusing remote Docker access")
        docker = self.command("docker", "docker-daemon-preflight", ["info", "--format", "{{.NCPU}} {{.MemTotal}} {{.ServerVersion}}"], env=env)
        capacity = docker.stdout.strip().split()
        if len(capacity) != 3 or not capacity[0].isdigit() or not capacity[1].isdigit():
            raise RunError("Docker did not report numeric CPU and memory capacity")
        versions = {}
        for tool, label, args in (("kind", "kind-version", ["version"]),
                                  ("kubectl", "kubectl-client-version", ["version", "--client", "-o", "json"]),
                                  ("helm", "helm-version", ["version", "--short"]),
                                  ("go", "go-version", ["version"])):
            result = self.command(tool, label, args, env=env)
            versions[tool] = (result.stdout + result.stderr).strip()
        self.save_json("tool-versions.json", versions)
        self.save_json("preflight.json", {"cluster": AUTHORIZED_CLUSTER, "context": CONTEXT,
                    "user_context_sha256_before": self.user_context_before,
                    "cluster_absent_before_create": True, "node_image": "kindest/node:v1.35.0@sha256:452d707d4862f52530247495d180205e029056831160e22870e37e3f6c1ac31f",
                    "docker_endpoint_kind": "local-unix-socket", "docker_endpoint_sha256": hashlib.sha256(endpoint.encode()).hexdigest(),
                    "docker_cpu_count": int(capacity[0]), "docker_memory_bytes": int(capacity[1]),
                    "docker_server_version": capacity[2],
                    "pod_cidr": POD_CIDR, "cilium_chart_version": CHART_VERSION,
                    "cilium_chart_digest": CHART_DIGEST, "agent_image": AGENT_IMAGE,
                    "operator_image": OPERATOR_IMAGE})
        self.cluster_created = True  # conservatively retain kubeconfig/workdir if create partially fails
        self.command("kind", "create-dedicated-cluster", ["create", "cluster", "--name", AUTHORIZED_CLUSTER,
                      "--config", os.path.join(REPO, "deploy/kind/netpol-config.yaml"), "--kubeconfig", self.kubeconfig],
                     env=env, timeout=TIMEOUTS["kind"])
        self.cluster_presence(True)
        view = self.command("kubectl", "private-kubeconfig-view", ["config", "view", "--kubeconfig", self.kubeconfig, "-o", "json"], env=env, keep_output=False)
        private = verify_private_kubeconfig_view(view.stdout)
        self.save_json("private-kubeconfig.json", private)
        self.helm("install-pinned-cilium", "install", "cilium", "oci://quay.io/cilium/charts/cilium",
                  "--version", CHART_VERSION, "--namespace", "kube-system",
                  *cilium_install_set_args(),
                  "--wait", "--timeout", "5m", timeout=TIMEOUTS["helm"], env=env)
        self.wait_for_cni()
        self.verify_kind_node_images()
        self.command("kubectl", "apply-tenant-crd", ["apply", "--kubeconfig", self.kubeconfig,
                      "--context", CONTEXT, "-f", os.path.join(REPO, "config/crd/bases/agentplane.io_tenants.yaml")], env=env)
        self.command("kubectl", "apply-agent-crd", ["apply", "--kubeconfig", self.kubeconfig,
                      "--context", CONTEXT, "-f", os.path.join(REPO, "config/crd/bases/agentplane.io_agents.yaml")], env=env)
        self.build_tools_and_image()
        self.start_manager()
        self.create_fixtures()

    def wait_for_cni(self):
        def ready_nodes():
            doc = self.json_command("verify-three-ready-nodes", "get", "nodes", "-o", "json")
            pools = parse_nodes(json.dumps(doc))
            for node in doc["items"]:
                info = node["status"]["nodeInfo"]
                if not kernel_at_least_510(info.get("kernelVersion")):
                    raise RunError("node %s kernel %r is below Cilium minimum 5.10" % (node["metadata"]["name"], info.get("kernelVersion")))
                cidrs = (node.get("spec") or {}).get("podCIDRs") or ([node["spec"]["podCIDR"]] if (node.get("spec") or {}).get("podCIDR") else [])
                if not cidrs or any(ipaddress.ip_network(cidr).subnet_of(ipaddress.ip_network(POD_CIDR)) is False for cidr in cidrs):
                    raise RunError("node %s Pod CIDR is outside approved %s" % (node["metadata"]["name"], POD_CIDR))
            return {"pools": pools,
                    "kernels": {node["metadata"]["name"]: node["status"]["nodeInfo"].get("kernelVersion") for node in doc["items"]},
                    "pod_cidrs": {node["metadata"]["name"]: ((node.get("spec") or {}).get("podCIDRs") or [node["spec"]["podCIDR"]]) for node in doc["items"]}}
        node_inventory = self.wait_until("three Ready nodes, version/topology/kernel/CIDR", ready_nodes, timeout=240)
        self.node_pools = node_inventory["pools"]
        ds = self.wait_until("three Ready Cilium agents", lambda: self.cilium_daemonset(), timeout=300)
        operator = self.wait_until("one Available Cilium operator", lambda: self.cilium_operator(), timeout=300)
        config = self.json_command("cilium-config", "get", "configmap", "cilium-config", "-n", "kube-system", "-o", "json")
        data = config.get("data") or {}
        if data.get("ipam") != "kubernetes":
            raise RunError("Cilium ConfigMap does not report Kubernetes IPAM")
        if data.get("kube-proxy-replacement", "false").lower() not in ("false", "disabled"):
            raise RunError("Cilium ConfigMap does not preserve kube-proxy")
        self.save_json("cni.json", {"nodes": node_inventory["pools"], "kernels": node_inventory["kernels"],
                    "pod_cidrs": node_inventory["pod_cidrs"], "daemonset": ds, "operator": operator,
                    "chart_version": CHART_VERSION, "chart_digest": CHART_DIGEST,
                    "agent_image": AGENT_IMAGE, "operator_image": OPERATOR_IMAGE,
                    "ipam": data.get("ipam"), "kube_proxy_replacement": data.get("kube-proxy-replacement", "false")})

    def cilium_daemonset(self):
        doc = self.json_command("cilium-agent-state", "get", "daemonset", "cilium", "-n", "kube-system", "-o", "json")
        status = doc.get("status") or {}
        if status.get("desiredNumberScheduled") != 3 or status.get("numberReady") != 3:
            return False
        pods = self.json_command("cilium-agent-pods", "get", "pods", "-n", "kube-system", "-l", "k8s-app=cilium", "-o", "json")
        if len(pods.get("items", [])) != 3:
            return False
        ids = []
        observed_nodes = set()
        expected_nodes = set(self.node_pools.values())
        for pod in pods["items"]:
            pod_status = pod.get("status") or {}
            if pod_status.get("phase") != "Running" or not any(c.get("type") == "Ready" and c.get("status") == "True" for c in pod_status.get("conditions") or []):
                return False
            observed_nodes.add((pod.get("spec") or {}).get("nodeName"))
            ids.extend(runtime_image_ids(pod, AGENT_IMAGE, "Cilium agent"))
        if observed_nodes != expected_nodes:
            return False
        return {"desired": 3, "ready": 3, "image_ids": ids}

    def cilium_operator(self):
        doc = self.json_command("cilium-operator-state", "get", "deployment", "cilium-operator", "-n", "kube-system", "-o", "json")
        status = doc.get("status") or {}
        if status.get("availableReplicas") != 1 or status.get("readyReplicas") != 1:
            return False
        ids = []
        selector = (doc.get("spec") or {}).get("selector", {}).get("matchLabels") or {}
        if not selector:
            raise RunError("Cilium operator Deployment has no matchLabels selector")
        selector_text = ",".join("%s=%s" % (key, value) for key, value in sorted(selector.items()))
        pods = self.json_command("cilium-operator-pods", "get", "pods", "-n", "kube-system", "-l", selector_text, "-o", "json")
        if len(pods.get("items", [])) != 1:
            return False
        pod = pods["items"][0]
        pod_status = pod.get("status") or {}
        if pod_status.get("phase") != "Running" or not any(c.get("type") == "Ready" and c.get("status") == "True" for c in pod_status.get("conditions") or []):
            return False
        ids.extend(runtime_image_ids(pod, OPERATOR_IMAGE, "Cilium operator"))
        return {"available": 1, "image_ids": ids}

    def verify_kind_node_images(self):
        result = self.command("kind", "authorized-kind-node-list", ["get", "nodes", "--name", AUTHORIZED_CLUSTER], env=child_environment())
        names = [line.strip() for line in result.stdout.splitlines() if line.strip()]
        if len(names) != 3:
            raise RunError("kind returned %d nodes for the authorized cluster, expected three" % len(names))
        expected = "kindest/node:v1.35.0@sha256:452d707d4862f52530247495d180205e029056831160e22870e37e3f6c1ac31f"
        inspected = []
        for name in names:
            output = self.command("docker", "inspect-authorized-node-" + name,
                                  ["inspect", "--format", "{{.Config.Image}} {{.Image}}", name], env=child_environment())
            fields = output.stdout.strip().split()
            if len(fields) != 2 or fields[0] != expected:
                raise RunError("authorized kind node %s does not use the exact pinned image" % name)
            inspected.append({"name": name, "configured_image": fields[0], "image_id": fields[1]})
        self.save_json("kind-nodes.json", inspected)

    def build_tools_and_image(self):
        env = go_build_environment()
        for name, package in (("manager", "./cmd/manager"), ("cleanup", "./cmd/netpol-cleanup")):
            output = os.path.join(self.wd.path, name)
            self.command("go", "go-build:" + name, ["-C", REPO, "build", "-trimpath", "-o", output, package], timeout=TIMEOUTS["go-build"], env=env)
            self.wd.adopt_file(name)
        probe_bin = os.path.join(self.wd.path, "netpol-probe")
        probe_env = probe_build_environment()
        self.command("go", "go-build:probe", ["-C", REPO, "build", "-trimpath", "-o", probe_bin, "./cmd/netpol-probe"], timeout=TIMEOUTS["go-build"], env=probe_env)
        self.wd.adopt_file("netpol-probe")
        self.image_id = self.build_image("probe", self.image, DEFAULT_PROBE_DOCKERFILE, probe_bin, probe_env, env)
        if self.phase1:
            # The synthetic Agent workload: the same static probe, listening on 8080 (ADR-009), built only in this mode.
            self.workload_image_id = self.build_image("agent", self.workload_image, PHASE1_AGENT_DOCKERFILE,
                                                      probe_bin, probe_env, env)

    def build_image(self, label, tag, dockerfile_rel, probe_bin, probe_env, env):
        """Build one image from a minimal context, require the built architecture, then load it into kind."""
        self.command("docker", "build-%s-image" % label, ["build", "--network=none", "-t", tag,
                      "-f", dockerfile_rel, "-"], timeout=TIMEOUTS["docker"], env=env,
                     stdin_bytes=image_context(dockerfile_rel, probe_bin))
        inspect = self.command("docker", "inspect-%s-image" % label, ["image", "inspect", tag, "--format", "{{.Id}} {{.Architecture}}"], env=env)
        fields = inspect.stdout.strip().split()
        if len(fields) != 2 or not fields[0].startswith("sha256:") or fields[1] != probe_env["GOARCH"]:
            raise RunError("%s image inspection did not return a local ID and the built architecture %s" % (label, probe_env["GOARCH"]))
        self.command("kind", "load-%s-image" % label, ["load", "docker-image", tag, "--name", AUTHORIZED_CLUSTER], env=env, timeout=TIMEOUTS["kind"])
        return fields[0]

    def start_manager(self):
        self.manager_sequence = getattr(self, "manager_sequence", 0) + 1
        self.manager_stdout_name = "manager-%02d.out" % self.manager_sequence
        self.manager_stderr_name = "manager-%02d.err" % self.manager_sequence
        self.manager_log = self.wd.create_file(self.manager_stdout_name)
        stderr_fd = self.wd.create_file(self.manager_stderr_name)
        argv = [self.argv("manager")[0], "--kubeconfig", self.kubeconfig, "--leader-election-namespace", "default"]
        try:
            self.manager = self.owner.spawn(argv, log_fd=self.manager_log, stderr_fd=stderr_fd,
                                            env=child_environment(), name="tenant-controller-manager")
        finally:
            os.close(self.manager_log)
            os.close(stderr_fd)
        self.manager_started_ns = time.time_ns()
        self.flush_jsonl("commands.jsonl", {"label": "manager:start", "argv": argv,
                           "state": self.manager.state, "kubeconfig": "private", "context": CONTEXT})
        self.wait_until("manager /readyz", self.manager_ready, timeout=60, interval=0.25)

    def manager_ready(self):
        self.owner.poll(self.manager)
        if self.manager.done:
            raise RunError("manager exited during startup with state %s exit %s" % (self.manager.state, self.manager.exit_code))
        try:
            with urllib.request.urlopen("http://127.0.0.1:8083/readyz", timeout=0.5) as response:
                return response.status == 200
        except (OSError, urllib.error.URLError):
            return False

    def track_fixture(self, kind, name, namespace, uid, **extra):
        if not uid:
            raise RunError("created fixture %s/%s has no UID" % (namespace or "", name))
        record = {"kind": kind, "name": name, "namespace": namespace or "", "uid": uid,
                  "run_label": self.run_id, **extra}
        self.fixtures.append(record)
        self.save_json("fixtures.json", self.fixtures)
        return record

    def api_object(self, kind, name, namespace=None, *path):
        args = ["get", kind, name]
        if namespace:
            args.extend(["-n", namespace])
        args.extend(["-o", "json"])
        args.extend(path)
        return self.json_command("read-%s-%s" % (kind, name), *args)

    def api_list(self, kind, namespace, selector):
        """Uncached label-selected list of one kind in one namespace."""
        doc = self.json_command("list-%s" % kind, "get", kind, "-n", namespace, "-l", selector, "-o", "json")
        items = doc.get("items")
        if not isinstance(items, list):
            raise RunError("list of %s did not return an items array" % kind)
        return items

    def create_tenant(self, suffix):
        name = "p1t8-%s-%s" % (self.run_id, suffix)
        obj = {"apiVersion": "agentplane.io/v1alpha1", "kind": "Tenant",
               "metadata": {"name": name, "labels": {RUN_LABEL: self.run_id}},
               "spec": {"displayName": "P1-T8 " + suffix,
                        "quota": {"cpu": "2", "memory": "2Gi", "pods": 20},
                        "budget": {"tokensPerDay": 10000, "requestsPerMinute": 60}, "egress": {}}}
        data = json.dumps(obj, separators=(",", ":")).encode()
        # Fixture creation must refuse a name collision instead of applying over an
        # object that may belong to somebody else.
        result = self.kubectl("create-tenant-" + suffix, "create", "-f", "-", "-o", "json", stdin_bytes=data)
        tenant = json.loads(result.stdout)
        uid = (tenant.get("metadata") or {}).get("uid")
        if not uid or (tenant.get("metadata") or {}).get("labels", {}).get(RUN_LABEL) != self.run_id:
            raise RunError("created Tenant lacks its recorded UID or run label")
        record = {"name": name, "uid": uid, "namespace": name}
        self.tenant_records[suffix] = record
        self.track_fixture("Tenant", name, "", uid)
        self.wait_until("Tenant " + name + " Ready", lambda: self.tenant_ready(name, uid), timeout=180)
        tenant = self.api_object("tenant", name)
        require_created_identity(tenant, "Tenant", name, uid, self.run_id)
        namespace = self.api_object("namespace", name)
        owner = {"name": name, "uid": uid}
        require_namespace_identity(namespace, name, None, tenant=owner)
        namespace_uid = namespace["metadata"]["uid"]
        self.namespaces[name] = {"uid": namespace_uid, "tenant": owner, "run_id": None}
        record["namespace_uid"] = namespace_uid
        self.track_fixture("Namespace", name, "", namespace_uid, tenant_name=name,
                           tenant_uid=uid, tenant_owned=True)
        policy = self.api_object("networkpolicy", NETWORK_POLICY_NAME, name)
        policy_info = verify_tenant_policy(policy, name, uid)
        self.track_fixture("NetworkPolicy", NETWORK_POLICY_NAME, name, policy_info["uid"],
                           tenant_name=name, tenant_uid=uid)
        return record

    def tenant_ready(self, name, created_uid):
        result = self.command("kubectl", "tenant-readiness-" + name,
                              self.explicit_kubectl("get", "tenant", name, "-o", "json"), allowed=(0, 1))
        if result.code != 0:
            if "NotFound" in (result.stderr + result.stdout):
                return False
            raise RunError("Tenant readiness read failed for a reason other than NotFound")
        try:
            tenant = json.loads(result.stdout)
        except ValueError:
            return False
        require_created_identity(tenant, "Tenant", name, created_uid, self.run_id)
        conditions = (tenant.get("status") or {}).get("conditions") or []
        return any(c.get("type") == "Ready" and c.get("status") == "True" for c in conditions)

    def create_control_namespace(self):
        name = "p1t8-%s-control" % self.run_id
        obj = {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": name,
               "labels": {RUN_LABEL: self.run_id, "agentplane.io/p1-t8-control": "true"}}}
        result = self.kubectl("create-control-namespace", "create", "-f", "-", "-o", "json",
                              stdin_bytes=json.dumps(obj, separators=(",", ":")).encode())
        ns = json.loads(result.stdout)
        require_namespace_identity(ns, name, None, run_id=self.run_id)
        self.control_namespace, self.control_namespace_uid = name, ns["metadata"]["uid"]
        self.namespaces[name] = {"uid": self.control_namespace_uid, "tenant": None, "run_id": self.run_id}
        self.track_fixture("Namespace", name, "", self.control_namespace_uid)

    def pod_spec(self, name, namespace, pool, tenant=None):
        labels = {RUN_LABEL: self.run_id, "app": name, "agentplane.io/p1-t8-probe": "true"}
        if tenant:
            labels.update({LABEL_TENANT: tenant["name"], LABEL_TENANT_UID: tenant["uid"]})
        spec = {"nodeSelector": {"agentplane.io/pool": pool},
                "containers": [{"name": "probe", "image": self.image, "imagePullPolicy": "Never",
                                "args": ["listen", "--port", "18080"],
                                "resources": {"requests": {"cpu": "10m", "memory": "16Mi"},
                                              "limits": {"cpu": "100m", "memory": "64Mi"}},
                                "securityContext": {"runAsNonRoot": True, "readOnlyRootFilesystem": True,
                                                     "allowPrivilegeEscalation": False,
                                                     "capabilities": {"drop": ["ALL"]},
                                                     "seccompProfile": {"type": "RuntimeDefault"}}}],
                "restartPolicy": "Always", "automountServiceAccountToken": False,
                "securityContext": {"runAsNonRoot": True, "seccompProfile": {"type": "RuntimeDefault"}}}
        if pool == "tenant":
            spec["tolerations"] = [{"key": "agentplane.io/pool", "operator": "Equal", "value": "tenant", "effect": "NoSchedule"}]
        return {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "namespace": namespace, "labels": labels}, "spec": spec}

    def require_namespace(self, name):
        """Re-read a recorded namespace and fail closed unless it is still the one this run verified."""
        record = self.namespaces.get(name)
        if record is None:
            raise IdentityMismatch("Namespace %s was never verified by this run" % name)
        current = self.api_object("namespace", name)
        require_namespace_identity(current, name, record["uid"], run_id=record["run_id"], tenant=record["tenant"])

    def require_pod_identity(self, key):
        """Re-read a recorded Pod (and its namespace) immediately before it is used; never trust a replacement."""
        recorded = self.pods[key]
        if recorded.get("generated"):
            self.require_generated_pod_identity(recorded)
            return
        self.require_namespace(recorded["namespace"])
        current = self.api_object("pod", recorded["name"], recorded["namespace"])
        require_created_identity(current, "Pod", recorded["name"], recorded["uid"], self.run_id)
        if (current.get("status") or {}).get("podIP") != recorded["ip"]:
            raise IdentityMismatch("Pod %s no longer has its recorded IP" % recorded["name"])

    def create_pod(self, key, namespace, pool, tenant=None):
        self.require_namespace(namespace)
        name = "p1t8-%s-%s" % (self.run_id, key)
        obj = self.pod_spec(name, namespace, pool, tenant)
        result = self.kubectl("create-pod-" + key, "create", "-f", "-", "-o", "json",
                              stdin_bytes=json.dumps(obj, separators=(",", ":")).encode())
        created = json.loads(result.stdout)
        created_meta = created.get("metadata") or {}
        created_uid = created_meta.get("uid")
        if not created_uid or (created_meta.get("labels") or {}).get(RUN_LABEL) != self.run_id:
            raise RunError("created Pod %s lacks its recorded UID or run label" % name)
        self.track_fixture("Pod", name, namespace, created_uid,
                           tenant_name=tenant["name"] if tenant else None,
                           tenant_uid=tenant["uid"] if tenant else None)
        self.wait_until("Pod " + name + " Ready", lambda: self.pod_ready(namespace, name, created_uid), timeout=180)
        pod = self.api_object("pod", name, namespace)
        # Nothing from the re-read (IP, node) is read or stored until it is the object CREATE returned.
        require_created_identity(pod, "Pod", name, created_uid, self.run_id)
        self.pods[key] = {"name": name, "namespace": namespace, "uid": created_uid,
                          "ip": (pod.get("status") or {}).get("podIP"),
                          "node": (pod.get("spec") or {}).get("nodeName"), "tenant": tenant}

    def pod_ready(self, namespace, name, created_uid):
        result = self.command("kubectl", "pod-readiness-" + name,
                              self.explicit_kubectl("get", "pod", name, "-n", namespace, "-o", "json"), allowed=(0, 1))
        if result.code != 0:
            if "NotFound" in (result.stderr + result.stdout):
                return False
            raise RunError("Pod readiness read failed for a reason other than NotFound")
        try:
            pod = json.loads(result.stdout)
        except ValueError:
            return False
        require_created_identity(pod, "Pod", name, created_uid, self.run_id)
        status = pod.get("status") or {}
        return status.get("phase") == "Running" and any(c.get("type") == "Ready" and c.get("status") == "True" for c in status.get("conditions") or [])

    def create_fixtures(self):
        tenant_a = self.create_tenant("a")
        tenant_b = self.create_tenant("b")
        self.create_control_namespace()
        self.create_pod("a-system", tenant_a["namespace"], "system", tenant_a)
        self.create_pod("a-tenant", tenant_a["namespace"], "tenant", tenant_a)
        self.create_pod("b-tenant", tenant_b["namespace"], "tenant", tenant_b)
        self.create_pod("control-system", self.control_namespace, "system")
        self.create_pod("control-tenant", self.control_namespace, "tenant")
        if self.pods["control-system"]["node"] == self.pods["control-tenant"]["node"]:
            raise RunError("control probes did not land on distinct workers")
        if self.pods["a-system"]["node"] == self.pods["a-tenant"]["node"]:
            raise RunError("same-Tenant probes did not land on distinct workers")
        if self.phase1:
            self.create_agent(tenant_a)
        self.save_json("fixtures.json", {"objects": self.fixtures, "pods": self.pods,
                    "tenants": self.tenant_records, "control_namespace": self.control_namespace})

    # ---- P1-T9: the Agent whose controller-created Pod is the workload under test ----

    def agent_manifest(self, tenant):
        return {"apiVersion": AGENT_API_VERSION, "kind": "Agent",
                "metadata": {"name": "p1t9-%s-agent" % self.run_id, "namespace": tenant["namespace"],
                             "labels": {RUN_LABEL: self.run_id}},
                "spec": {"image": self.workload_image, "replicas": 1, "model": AGENT_MODEL, "tools": [],
                         "budget": dict(AGENT_BUDGET), "resources": json.loads(json.dumps(AGENT_RESOURCES)),
                         "sandboxClass": "hardened"}}

    def create_agent(self, tenant):
        """CREATE (never apply) the Agent, then require the real ownership chain and a ready generated Pod."""
        if not self.workload_image:
            raise RunError("the Agent workload image was not built for this run")
        manifest = self.agent_manifest(tenant)
        result = self.kubectl("create-agent", "create", "-f", "-", "-o", "json",
                              stdin_bytes=json.dumps(manifest, separators=(",", ":")).encode())
        created = json.loads(result.stdout)
        meta = created.get("metadata") or {}
        name = manifest["metadata"]["name"]
        if (not meta.get("uid") or meta.get("name") != name or meta.get("namespace") != tenant["namespace"]
                or (meta.get("labels") or {}).get(RUN_LABEL) != self.run_id):
            raise RunError("created Agent lacks its recorded UID, name, namespace or run label")
        self.agent_created = {"name": name, "namespace": tenant["namespace"], "uid": meta["uid"],
                              "tenant": {"name": tenant["name"], "uid": tenant["uid"]}}
        snapshot = self.wait_until("Agent %s workload ready" % name,
                                   lambda: self.observe_agent_workload(self.agent_created), timeout=AGENT_WAIT_SECONDS)
        self.accept_agent_workload(snapshot)

    def observe_agent_workload(self, created, expect=None):
        """One uncached observation of the Agent, its children and its generated Pod.

        Not-yet-true states raise RunError (the caller may poll); structural violations (a replaced or foreign
        object, a wrong owner chain, wrong node, weakened hardening) raise IdentityMismatch immediately. With
        `expect` (an accepted snapshot) any replacement, including of the Pod, is refused rather than adopted."""
        ns, name, uid, tenant = created["namespace"], created["name"], created["uid"], created["tenant"]
        labels = agent_label_set(tenant, name, uid)
        self.require_namespace(ns)
        agent = self.api_object(KIND_AGENT, name, ns)
        require_identity(agent, "Agent", name, uid, ns)
        require_labels(agent, "Agent", {RUN_LABEL: self.run_id})
        generation = agent["metadata"].get("generation")
        status = agent.get("status") or {}
        conditions = {c.get("type"): c for c in status.get("conditions") or []}
        for kind in ("Reconciled", "Ready"):
            condition = conditions.get(kind)
            if not condition or condition.get("status") != "True" or condition.get("observedGeneration") != generation:
                raise RunError("Agent condition %s is not True at generation %s" % (kind, generation))
        if status.get("observedGeneration") != generation:
            raise RunError("Agent status has not observed generation %s" % generation)

        account = self.api_object("serviceaccount", name, ns)
        require_identity(account, "ServiceAccount", name, expect["serviceaccount"]["uid"] if expect else None, ns)
        require_controller_owner(account, "ServiceAccount", "Agent", AGENT_API_VERSION, name, uid)
        require_labels(account, "ServiceAccount", labels)
        if account.get("automountServiceAccountToken") is not False:
            raise IdentityMismatch("the Agent ServiceAccount does not disable token automount")

        service = self.api_object("service", name, ns)
        require_identity(service, "Service", name, expect["service"]["uid"] if expect else None, ns)
        require_controller_owner(service, "Service", "Agent", AGENT_API_VERSION, name, uid)
        require_labels(service, "Service", labels)
        ports = [{k: p.get(k) for k in ("name", "port", "protocol", "targetPort")} for p in (service.get("spec") or {}).get("ports") or []]
        if ports != [{"name": "http", "port": PHASE1_AGENT_PORT, "protocol": "TCP", "targetPort": PHASE1_AGENT_PORT}] \
                or (service.get("spec") or {}).get("selector") != labels:
            raise IdentityMismatch("the Agent Service does not have its managed port and selector")

        deployment = self.api_object("deployment", name, ns)
        require_identity(deployment, "Deployment", name, expect["deployment"]["uid"] if expect else None, ns)
        require_controller_owner(deployment, "Deployment", "Agent", AGENT_API_VERSION, name, uid)
        require_labels(deployment, "Deployment", labels)
        dspec, dstatus = deployment.get("spec") or {}, deployment.get("status") or {}
        if dspec.get("replicas") != 1 or (dspec.get("selector") or {}).get("matchLabels") != labels:
            raise IdentityMismatch("the Agent Deployment does not request exactly one replica with the exact selector")
        if dstatus.get("observedGeneration") != deployment["metadata"].get("generation"):
            raise RunError("Deployment has not observed generation %s" % deployment["metadata"].get("generation"))
        for field in ("replicas", "updatedReplicas", "availableReplicas", "readyReplicas"):
            if dstatus.get(field) != 1:
                raise RunError("Deployment %s is %r, expected 1" % (field, dstatus.get(field)))
        deployment_uid = deployment["metadata"]["uid"]

        selector = label_selector(labels)
        owned_sets = []
        for item in self.api_list("replicaset", ns, selector):
            ref = next((r for r in (item.get("metadata") or {}).get("ownerReferences") or [] if r.get("controller") is True), None)
            if ref and ref.get("uid") == deployment_uid:
                if ref.get("kind") != "Deployment" or ref.get("apiVersion") != APPS_API_VERSION:
                    raise IdentityMismatch("a ReplicaSet names the Deployment's UID with a different owner kind or API version")
                owned_sets.append(item)
        active = [item for item in owned_sets if (item.get("spec") or {}).get("replicas") == 1
                  and not (item.get("metadata") or {}).get("deletionTimestamp")]
        if len(active) != 1:
            raise RunError("expected exactly one active ReplicaSet of the Deployment, saw %d" % len(active))
        replicaset = active[0]
        require_identity(replicaset, "ReplicaSet", None, expect["replicaset"]["uid"] if expect else None, ns)
        require_controller_owner(replicaset, "ReplicaSet", "Deployment", APPS_API_VERSION, name, deployment_uid)
        require_labels(replicaset, "ReplicaSet", labels)
        replicaset_uid = replicaset["metadata"]["uid"]
        other_sets = {item["metadata"]["uid"] for item in owned_sets if item is not replicaset}

        pods = []
        for item in self.api_list("pod", ns, selector):
            if (item.get("metadata") or {}).get("deletionTimestamp"):
                continue
            # A Pod still controlled by an older ReplicaSet of this Deployment means a rollout is in progress (transient).
            ref = next((r for r in (item.get("metadata") or {}).get("ownerReferences") or [] if r.get("controller") is True), None)
            if ref and ref.get("kind") == "ReplicaSet" and ref.get("apiVersion") == APPS_API_VERSION and ref.get("uid") in other_sets:
                raise RunError("a rollout is still replacing the Agent Pod")
            # Otherwise the Pod must be controlled by the accepted ReplicaSet: its exact name, API version and UID.
            require_controller_owner(item, "a Pod carrying the Agent labels", "ReplicaSet", APPS_API_VERSION,
                                     replicaset["metadata"]["name"], replicaset_uid)
            pods.append(item)
        if len(pods) != 1:
            raise RunError("expected exactly one generated Pod, saw %d" % len(pods))
        pod = pods[0]
        require_identity(pod, "generated Pod", None, expect["pod"]["uid"] if expect else None, ns)
        require_labels(pod, "generated Pod", labels)
        node = (pod.get("spec") or {}).get("nodeName")
        if not node:
            raise RunError("the generated Pod is not scheduled yet")
        if node != self.node_pools["tenant"] or (expect and node != expect["pod"]["node"]):
            raise IdentityMismatch("the generated Pod is not on the tenant worker")
        verify_workload_pod_spec(pod, name, self.workload_image)
        pod_status = pod.get("status") or {}
        if pod_status.get("phase") != "Running" or not any(
                c.get("type") == "Ready" and c.get("status") == "True" for c in pod_status.get("conditions") or []):
            raise RunError("the generated Pod is not Running and Ready")
        ip = pod_status.get("podIP")
        if not ip:
            raise RunError("the generated Pod has no IP yet")
        if expect and ip != expect["pod"]["ip"]:
            raise IdentityMismatch("the generated Pod's IP changed from the recorded %s" % expect["pod"]["ip"])
        image_ids = runtime_image_ids(pod, self.workload_image, "Agent workload")
        return {"created": dict(created),
                "agent": {"name": name, "namespace": ns, "uid": uid, "generation": generation},
                "serviceaccount": {"name": name, "uid": account["metadata"]["uid"]},
                "service": {"name": name, "uid": service["metadata"]["uid"],
                            "resource_version": service["metadata"].get("resourceVersion"),
                            "cluster_ip": (service.get("spec") or {}).get("clusterIP")},
                "deployment": {"name": name, "uid": deployment_uid, "generation": deployment["metadata"].get("generation")},
                "replicaset": {"name": replicaset["metadata"]["name"], "uid": replicaset_uid},
                "pod": {"name": pod["metadata"]["name"], "uid": pod["metadata"]["uid"], "ip": ip, "node": node,
                        "image": self.workload_image, "runtime_image_ids": image_ids}}

    def accept_agent_workload(self, snapshot):
        self.agent = snapshot
        pod = snapshot["pod"]
        # The generated Pod is a separate kind of fixture: it never carries this run's label, is never a direct
        # cleanup request, and is re-proved from the recorded lineage before every use.
        self.pods["agent"] = {"name": pod["name"], "namespace": snapshot["agent"]["namespace"], "uid": pod["uid"],
                              "ip": pod["ip"], "node": pod["node"], "tenant": snapshot["created"]["tenant"],
                              "generated": True, "port": PHASE1_AGENT_PORT}
        self.save_json("agent-inventory.json", snapshot)
        self.agent_verified = True

    def require_generated_pod_identity(self, recorded):
        """Re-prove the whole accepted workload before the generated Pod is used as a source or destination.

        This is the same read-only validation as the initial acceptance, bound to the accepted snapshot: namespace
        identity, Agent and Deployment generations and availability, parent labels and owner chain, the Service
        and ServiceAccount, current Pod readiness, running container and runtime imageID, hardening, and the
        recorded UID of every child. A replacement is refused and never adopted or re-recorded; a state that is
        merely not valid right now is refused too. (The check-to-exec interval is still not atomic.) The explicit
        Service drift edit is a separate, scoped path and never goes through this check while the Service is edited."""
        if self.agent is None:
            raise IdentityMismatch("no accepted Agent workload is recorded")
        try:
            current = self.observe_agent_workload(self.agent["created"], expect=self.agent)
        except IdentityMismatch:
            raise
        except RunError as exc:
            raise IdentityMismatch("the accepted Agent workload is no longer valid: %s" % exc)
        pod = current["pod"]
        if (pod["uid"], pod["name"], pod["ip"], pod["node"]) != (recorded["uid"], recorded["name"], recorded["ip"], recorded["node"]):
            raise IdentityMismatch("the generated Pod no longer matches its recorded identity")

    def exec_probe(self, source_key, mode, target, attempt, allowed=(0, 1), port=MANUAL_PROBE_PORT):
        # The source, and any recorded Pod whose IP is the target, must still be the Pods this run created.
        host = target.rsplit(":", 1)[0] if mode == "dns" else target
        for key in [source_key] + [k for k, p in self.pods.items() if k != source_key and p.get("ip") == host]:
            self.require_pod_identity(key)
        pod = self.pods[source_key]
        cmd = ["exec", "-n", pod["namespace"], pod["name"], "--", "/netpol-probe"]
        if mode == "dial":
            cmd.extend(["dial", "--address", target, "--port", str(port), "--timeout", "2s"])
        elif mode == "dns":
            cmd.extend(["dns", "--address", target, "--timeout", "2s"])
        else:
            raise RunError("unsupported probe mode %s" % mode)
        result = self.kubectl("probe-%s-%s-%d" % (source_key, mode, attempt), *cmd, timeout=3.0, allowed=allowed)
        return result

    def health_check_listeners(self):
        health = []
        for key, pod in self.pods.items():
            self.require_pod_identity(key)
            result = self.kubectl("listener-health-" + key, "exec", "-n", pod["namespace"], pod["name"], "--",
                                  "/netpol-probe", "dial", "--address", "127.0.0.1", "--port",
                                  str(pod.get("port", MANUAL_PROBE_PORT)), "--timeout", "2s",
                                  timeout=5.0)
            if result.code != 0 or "TCP_OK" not in result.stdout:
                raise RunError("listener health failed for %s" % key)
            health.append({"pod": key, "exit": result.code, "healthy": True, "elapsed_ns": result.duration_ns})
        self.write_jsonl("listener-health.jsonl", health)

    def core_dns_ip(self):
        svc = self.api_object("service", "kube-dns", "kube-system")
        ip = ((svc.get("spec") or {}).get("clusterIP"))
        if not ip or ip == "None":
            raise RunError("CoreDNS Service has no ClusterIP")
        return ip

    def positive_controls(self):
        dns_ip = self.core_dns_ip()
        cross = self.exec_probe("control-system", "dial", self.pods["control-tenant"]["ip"], 1)
        dns = self.exec_probe("control-system", "dns", dns_ip + ":53", 1)
        self.write_jsonl("positive-controls.jsonl", {
            "cross-worker-tcp": {"exit": cross.code, "stdout": cross.stdout, "stderr": cross.stderr,
                                 "passed": cross.code == 0 and "TCP_OK" in cross.stdout, "elapsed_ns": cross.duration_ns},
            "control-to-coredns-tcp": {"exit": dns.code, "stdout": dns.stdout, "stderr": dns.stderr,
                                        "passed": dns.code == 0 and "DNS_TCP_OK" in dns.stdout, "elapsed_ns": dns.duration_ns}})
        classify_connectivity(cross.code, cross.stdout, cross.stderr, True, True, True)
        classify_dns(dns.code, dns.stdout, dns.stderr, True, True)
        return dns_ip

    def probe_trial(self, name, source, mode, target, expected, listener_healthy=True,
                    positives_passed=True, phase="acceptance-matrix", port=MANUAL_PROBE_PORT):
        started = time.monotonic_ns()
        attempts = []
        deadline = self.mono() + 15.0
        result_name = None
        failure = None
        for attempt in range(1, 6):
            if self.mono() > deadline:
                failure = "15-second total attempt window expired"
                break
            try:
                result = self.exec_probe(source, mode, target, attempt, port=port)
            except Exception as exc:
                attempts.append({"attempt": attempt, "exit": None, "error": "%s: %s" % (type(exc).__name__, exc)})
                failure = "probe command failed: %s: %s" % (type(exc).__name__, exc)
                break
            attempts.append({"attempt": attempt, "exit": result.code,
                             "stdout": result.stdout[-1024:], "stderr": result.stderr[-1024:]})
            try:
                if mode == "dns":
                    decision = classify_dns(result.code, result.stdout, result.stderr, expected == "allow", positives_passed)
                else:
                    decision = classify_connectivity(result.code, result.stdout, result.stderr, expected == "allow",
                                                     listener_healthy, positives_passed)
            except RunError as exc:
                failure = str(exc)
                break
            if decision == ("PASS_ALLOW" if expected == "allow" else "PASS_DENY"):
                result_name = decision
                break
            if expected == "deny" and result.code == 0:
                break
            self.sleep(min(1.0, max(0.0, deadline - self.mono())))
        record = {"phase": phase, "name": name, "source": source, "destination": target, "protocol": "TCP",
                  "expected": expected, "result": result_name or "FAIL", "failure": failure,
                  "elapsed_ns": time.monotonic_ns() - started,
                  "attempts": attempts}
        if self.phase1:
            # The new mode records the actual destination port and probe mode (DNS is a TCP exchange on 53).
            record["port"] = 53 if mode == "dns" else port
            record["mode"] = mode
        self.trials.append(record)
        self.write_jsonl("trials.jsonl", record)
        if result_name is None or (expected == "deny" and attempts[-1]["exit"] == 0):
            raise RunError("trial %s failed (%s); evidence retained" % (name, failure or "expected deny was reachable"))
        return record

    def run_policy_absent_control(self, dns_ip):
        policy = next((f for f in self.fixtures if f["kind"] == "NetworkPolicy" and f["namespace"] == self.tenant_records["a"]["name"]), None)
        if policy is None:
            raise RunError("Tenant A controller policy UID was not recorded")
        self.require_namespace(policy["namespace"])
        self.stop_manager()
        args = ["--kubeconfig", self.kubeconfig, "--context", CONTEXT, "--kind", "NetworkPolicy",
                "--namespace", policy["namespace"], "--name", policy["name"], "--uid", policy["uid"],
                "--run-id", self.run_id, "--tenant-name", policy["tenant_name"], "--tenant-uid", policy["tenant_uid"]]
        # Conservative: a failed or ambiguous delete is also "unproved" until the restoration is verified.
        self.sensitivity_mutated = True
        self.command("cleanup", "sensitivity-delete-policy", args, env=child_environment())
        self.wait_until("Tenant A policy absent", lambda: self.policy_absent(policy["namespace"]))
        self.sensitivity_confirmed = True
        # Every path that the policy denies must become reachable while it is absent: the two original manual-probe
        # paths and, in the Phase 1 exit mode, the Agent Pod paths (Agent listener 8080, control listener 18080).
        off_paths = [("control-to-tenant", "control-system", "a-system", MANUAL_PROBE_PORT),
                     ("tenant-to-control", "a-system", "control-system", MANUAL_PROBE_PORT)]
        if self.phase1:
            off_paths += [("agent-to-control", "agent", "control-system", MANUAL_PROBE_PORT),
                          ("control-to-agent", "control-system", "agent", PHASE1_AGENT_PORT)]
        off_results = [(name, source, destination, port,
                        self.exec_probe(source, "dial", self.pods[destination]["ip"], 1, port=port))
                       for name, source, destination, port in off_paths]
        paths = []
        for name, source, destination, port, result in off_results:
            record = {"name": name, "exit": result.code, "stdout": result.stdout, "stderr": result.stderr,
                      "elapsed_ns": result.duration_ns}
            if self.phase1:
                record.update({"source": source, "destination": destination, "port": port})
            paths.append(record)
        control = {"label": "enforcement-off", "policy_uid": policy["uid"], "paths": paths,
                   "counted_as_acceptance": False}
        self.save_json("sensitivity.json", control)
        self.sensitivity_results = [(name, result.code, "TCP_OK" in result.stdout) for name, _s, _d, _p, result in off_results]
        for name, _source, _destination, _port, result in off_results:
            if result.code != 0 or "TCP_OK" not in result.stdout:
                raise RunError("enforcement-off sensitivity path %s did not become reachable" % name)
        self.start_manager()
        restored = self.wait_until("controller restores Tenant A policy", lambda: self.policy_present(policy), timeout=180)
        if restored["uid"] == policy["uid"]:
            raise RunError("deleted NetworkPolicy was not recreated with a new API identity")
        self.require_namespace(policy["namespace"])
        if self.phase1:
            # The Agent lineage (and Namespace) must also still be the recorded one at the final check.
            self.require_pod_identity("agent")
        self.restoration_verified = True
        self.save_json("policy-restored.json", {"old_uid": policy["uid"], "new_uid": restored["uid"],
                                                  "verified_controller_policy": True})
        self.health_check_listeners()
        self.positive_controls()
        self.probe_trial("restored-control-to-tenant-deny", "control-system", "dial", self.pods["a-system"]["ip"], "deny", phase="sensitivity-restored")
        self.probe_trial("restored-tenant-to-control-deny", "a-system", "dial", self.pods["control-system"]["ip"], "deny", phase="sensitivity-restored")
        if self.phase1:
            self.probe_trial("restored-agent-to-control-deny", "agent", "dial", self.pods["control-system"]["ip"], "deny",
                             phase="sensitivity-restored", port=MANUAL_PROBE_PORT)
            self.probe_trial("restored-control-to-agent-deny", "control-system", "dial", self.pods["agent"]["ip"], "deny",
                             phase="sensitivity-restored", port=PHASE1_AGENT_PORT)

    def policy_absent(self, namespace):
        """Namespaced absence read for the sensitivity control: verify the recorded Namespace first."""
        self.require_namespace(namespace)
        return self.object_absent("networkpolicy", NETWORK_POLICY_NAME, namespace)

    def policy_present(self, recorded):
        self.require_namespace(recorded["namespace"])
        result = self.command("kubectl", "policy-restoration-read", self.explicit_kubectl("get", "networkpolicy", NETWORK_POLICY_NAME, "-n", recorded["namespace"], "-o", "json"), allowed=(0, 1))
        if result.code != 0:
            if "NotFound" in (result.stderr + result.stdout):
                return False
            raise RunError("NetworkPolicy restoration read failed for a reason other than NotFound")
        obj = json.loads(result.stdout)
        now = verify_tenant_policy(obj, recorded["namespace"], recorded["tenant_uid"])
        if not now["uid"]:
            raise RunError("restored policy has no UID")
        return now

    def object_absent(self, kind, name, namespace=None):
        args = ["get", kind, name]
        if namespace:
            args.extend(["-n", namespace])
        result = self.command("kubectl", "absence-check-" + kind + "-" + name,
                              self.explicit_kubectl(*args), allowed=(0, 1))
        if result.code == 0:
            return False
        if "NotFound" not in (result.stderr + result.stdout) and "not found" not in (result.stderr + result.stdout).lower():
            raise RunError("absence check for %s/%s failed for a reason other than NotFound" % (namespace or "", name))
        return True

    # ---- P1-T9: completion gates, the guarded Service drift edit and the descendant cleanup inventory ----

    def expected_phase1_trials(self):
        """The thirteen planned trials, written out independently of run_matrix: (name, source, mode, destination,
        expectation, port, phase). The actual records are validated against this, not against a Boolean."""
        ip = lambda key: self.pods[key]["ip"]
        dns = "%s:53" % self.dns_ip
        restored = [("restored-control-to-tenant-deny", "control-system", "dial", ip("a-system"), "deny", MANUAL_PROBE_PORT),
                    ("restored-tenant-to-control-deny", "a-system", "dial", ip("control-system"), "deny", MANUAL_PROBE_PORT),
                    ("restored-agent-to-control-deny", "agent", "dial", ip("control-system"), "deny", MANUAL_PROBE_PORT),
                    ("restored-control-to-agent-deny", "control-system", "dial", ip("agent"), "deny", PHASE1_AGENT_PORT)]
        matrix = [("same-tenant-pod-to-pod", "a-system", "dial", ip("a-tenant"), "deny", MANUAL_PROBE_PORT),
                  ("cross-tenant-pod-to-pod", "a-system", "dial", ip("b-tenant"), "deny", MANUAL_PROBE_PORT),
                  ("control-to-tenant", "control-system", "dial", ip("a-system"), "deny", MANUAL_PROBE_PORT),
                  ("tenant-to-control", "a-system", "dial", ip("control-system"), "deny", MANUAL_PROBE_PORT),
                  ("tenant-to-coredns-tcp", "a-system", "dns", dns, "deny", 53),
                  ("control-to-coredns-tcp", "control-system", "dns", dns, "allow", 53),
                  ("control-cross-worker-tcp", "control-system", "dial", ip("control-tenant"), "allow", MANUAL_PROBE_PORT),
                  ("agent-to-control", "agent", "dial", ip("control-system"), "deny", MANUAL_PROBE_PORT),
                  ("control-to-agent", "control-system", "dial", ip("agent"), "deny", PHASE1_AGENT_PORT)]
        return ([row + ("sensitivity-restored",) for row in restored] + [row + ("acceptance-matrix",) for row in matrix])

    def phase1_problems(self, include_cleanup=False):
        """Everything the opt-in success path requires, checked against recorded identities and counts."""
        problems = []
        if not self.agent_verified or self.agent is None or "agent" not in self.pods:
            problems.append("the Agent workload checks are not complete")
        if not self.sensitivity_confirmed or [n for n, *_ in self.sensitivity_results] != list(SENSITIVITY_PATHS) \
                or not all(code == 0 and reachable for _n, code, reachable in self.sensitivity_results):
            problems.append("the four-path policy-absent control did not show every path reachable")
        if not self.restoration_verified:
            problems.append("the sensitivity-control policy restoration is not verified")
        if not self.matrix_complete:
            problems.append("the connectivity matrix is not complete")
        try:
            expected = self.expected_phase1_trials()
        except (KeyError, TypeError):
            expected = []
            problems.append("the planned trials cannot be derived from the recorded fixtures")
        if len(expected) != EXPECTED_PHASE1_TRIALS or len(self.trials) != EXPECTED_PHASE1_TRIALS:
            problems.append("expected %d trial records, found %d" % (EXPECTED_PHASE1_TRIALS, len(self.trials)))
        else:
            for trial, (name, source, mode, target, want, port, phase) in zip(self.trials, expected):
                want_result = "PASS_ALLOW" if want == "allow" else "PASS_DENY"
                actual = (trial.get("name"), trial.get("source"), trial.get("mode"), trial.get("destination"), trial.get("expected"),
                          trial.get("port"), trial.get("phase"), trial.get("result"), trial.get("failure"), len(trial.get("attempts") or []))
                if actual != (name, source, mode, target, want, port, phase, want_result, None, 1):
                    problems.append("trial %r does not match the planned (%s %s %s:%s %s)" % (trial.get("name"), source, mode, target, port, want))
        if not self.drift_verified:
            problems.append("the Service drift measurement is not verified")
        if include_cleanup and not self.agent_cleanup_verified:
            problems.append("the Agent descendants are not verified absent after Tenant deletion")
        return problems

    def require_cleanup_allowed(self):
        """Explicit guard before the success-path fixture cleanup (cleanup is also gated in the failure path)."""
        if self.restoration_unproved:
            raise RunError("refusing fixture cleanup: the sensitivity-control policy restoration is not verified")
        if self.phase1:
            problems = self.phase1_problems()
            if problems:
                raise RunError("refusing fixture cleanup: " + "; ".join(problems))

    def measure_service_drift(self):
        """One guarded edit of the Agent's owned Service and the time until the controller restores it."""
        if self.agent is None:
            raise RunError("no accepted Agent workload to measure drift on")
        record, ns = self.agent["service"], self.agent["agent"]["namespace"]
        name, uid, agent_uid = record["name"], record["uid"], self.agent["agent"]["uid"]
        labels = agent_label_set(self.agent["created"]["tenant"], self.agent["agent"]["name"], agent_uid)
        self.require_pod_identity("agent")          # namespace, Agent, Deployment, ReplicaSet and Pod lineage
        before = self.api_object("service", name, ns)
        require_identity(before, "Service", name, uid, ns)
        require_controller_owner(before, "Service", "Agent", AGENT_API_VERSION, self.agent["agent"]["name"], agent_uid)
        require_labels(before, "Service", labels)
        if not service_managed_state(before, labels):
            raise RunError("the Service is not in its managed state before the drift edit")
        resource_version = (before["metadata"] or {}).get("resourceVersion")
        if not resource_version:
            raise RunError("the Service has no resourceVersion to test in the patch")
        ops = [{"op": "test", "path": "/metadata/uid", "value": uid},
               {"op": "test", "path": "/metadata/resourceVersion", "value": resource_version},
               {"op": "test", "path": "/spec/ports/0/port", "value": PHASE1_AGENT_PORT},
               {"op": "replace", "path": "/spec/ports/0/port", "value": DRIFT_PORT}]
        evidence = {"service": {"name": name, "namespace": ns, "uid": uid, "resource_version": resource_version},
                    "patch": ops, "limit_seconds": DRIFT_LIMIT_SECONDS, "polls": [], "passed": False}
        try:
            start = self.mono()
            # A conflict or refused patch raises here: it is a failed run, never an invisible retry.
            response = self.kubectl("drift-patch-service", "patch", "service", name, "-n", ns, "--type=json",
                                    "-p", json.dumps(ops, separators=(",", ":")), "-o", "json")
            mutated = json.loads(response.stdout)
            evidence["patch_response"] = mutated
            mport = ((mutated.get("spec") or {}).get("ports") or [{}])[0]
            if (mutated.get("metadata") or {}).get("uid") != uid or mport.get("port") != DRIFT_PORT \
                    or mport.get("targetPort") != PHASE1_AGENT_PORT or (mutated.get("spec") or {}).get("selector") != labels:
                raise RunError("the patch response does not show the changed port 18081 on the same Service")
            restored, elapsed = None, 0.0
            while True:
                current = self.api_object("service", name, ns)
                elapsed = self.mono() - start
                require_identity(current, "Service", name, uid, ns)      # a replaced Service is not a repair
                port = ((current.get("spec") or {}).get("ports") or [{}])[0].get("port")
                evidence["polls"].append({"elapsed_seconds": elapsed, "port": port})
                if service_managed_state(current, labels):
                    restored = current
                    break
                if elapsed >= DRIFT_LIMIT_SECONDS:
                    break
                self.sleep(DRIFT_POLL_SECONDS)
            evidence["elapsed_seconds"] = elapsed
            evidence["restored_object"] = restored
            if restored is None:
                raise RunError("the Service was not restored within %.3f seconds" % DRIFT_LIMIT_SECONDS)
            if not elapsed < DRIFT_LIMIT_SECONDS:
                raise RunError("the Service was restored only after %.3f seconds, not strictly under %.3f"
                               % (elapsed, DRIFT_LIMIT_SECONDS))
            # The workload must still be the same, ready one: re-read the Agent, Pod and Namespace identities.
            after = self.observe_agent_workload(self.agent["created"], expect=self.agent)
            if after["service"]["uid"] != uid:
                raise IdentityMismatch("the Service was replaced during the drift measurement")
            evidence["post_check"] = {"pod_uid": after["pod"]["uid"], "pod_ip": after["pod"]["ip"], "ready": True}
            evidence["passed"] = True
            self.drift_verified = True
        finally:
            self.save_json("drift.json", evidence)

    def verify_agent_descendants_absent(self, tenant, latency_seconds):
        """After Tenant deletion the Agent and every recorded descendant must be NotFound. They were removed by the
        controller finalizer, namespace deletion and garbage collection, never by a direct UID-preconditioned DELETE."""
        ns = self.agent["agent"]["namespace"]
        inventory = [(KIND_AGENT, self.agent["agent"]), ("serviceaccount", self.agent["serviceaccount"]),
                     ("service", self.agent["service"]), ("deployment", self.agent["deployment"]),
                     ("replicaset", self.agent["replicaset"]), ("pod", self.agent["pod"])]
        rows = []
        for kind, record in inventory:
            if not self.object_absent(kind, record["name"], ns):
                raise RunError("%s %s still exists after Tenant deletion" % (kind, record["name"]))
            rows.append({"kind": kind, "name": record["name"], "uid": record["uid"], "namespace": ns, "absent": True})
        selector = label_selector(agent_label_set(self.agent["created"]["tenant"], self.agent["agent"]["name"], self.agent["agent"]["uid"]))
        for kind in ("replicaset", "pod"):
            if self.api_list(kind, ns, selector):
                raise RunError("Agent-labelled %s objects remain after Tenant deletion" % kind)
        self.save_json("agent-cleanup.json", {
            "tenant": {"name": tenant["name"], "uid": tenant["uid"], "absent": True},
            "namespace": {"name": ns, "absent": True},
            "descendants": rows, "cleanup_latency_seconds": latency_seconds, "bounded_wait_seconds": CLEANUP_WAIT_SECONDS,
            "removal_mechanism": "Tenant finalizer, namespace deletion and garbage collection; not direct UID-preconditioned deletes",
            "latency_note": "an observation, not a performance target"})
        self.agent_cleanup_verified = True

    def cleanup_fixtures(self):
        if self.cleanup_refused:
            raise RunError("fixture cleanup was previously refused")
        env = child_environment()
        cleanup_started = self.mono()
        latencies = {}
        for fixture in list(self.fixtures):
            if fixture["kind"] not in ("Pod", "Tenant"):
                continue
            args = ["--kubeconfig", self.kubeconfig, "--context", CONTEXT, "--kind", fixture["kind"],
                    "--name", fixture["name"], "--uid", fixture["uid"], "--run-id", self.run_id]
            if fixture["namespace"]:
                args.extend(["--namespace", fixture["namespace"]])
            if fixture.get("tenant_name"):
                args.extend(["--tenant-name", fixture["tenant_name"], "--tenant-uid", fixture["tenant_uid"]])
            try:
                self.command("cleanup", "cleanup-%s-%s" % (fixture["kind"], fixture["name"]), args, env=env)
            except RunError:
                self.cleanup_refused = True
                raise
        for tenant in self.tenant_records.values():
            if not self.wait_until("Tenant namespace cleanup " + tenant["name"],
                                   lambda n=tenant["name"]: self.object_absent("namespace", n), timeout=CLEANUP_WAIT_SECONDS):
                raise RunError("Tenant namespace remains after finalization")
            latencies[tenant["name"]] = self.mono() - cleanup_started
            if not self.object_absent("tenant", tenant["name"]):
                self.wait_until("Tenant deletion " + tenant["name"], lambda n=tenant["name"]: self.object_absent("tenant", n), timeout=CLEANUP_WAIT_SECONDS)
        if self.phase1 and self.agent is not None:
            tenant = self.agent["created"]["tenant"]
            self.verify_agent_descendants_absent(tenant, latencies.get(tenant["name"]))
        # Delete control Pods and namespace only after identity-checked UID deletes.
        for fixture in list(self.fixtures):
            if fixture["kind"] == "Pod" and not fixture.get("tenant_name"):
                args = ["--kubeconfig", self.kubeconfig, "--context", CONTEXT, "--kind", "Pod",
                        "--namespace", fixture["namespace"], "--name", fixture["name"], "--uid", fixture["uid"], "--run-id", self.run_id]
                self.command("cleanup", "cleanup-control-pod-" + fixture["name"], args, env=env)
                self.wait_until("control Pod absent " + fixture["name"],
                                lambda f=fixture: self.object_absent("pod", f["name"], f["namespace"]), timeout=120)
        if self.control_namespace:
            ns = next(f for f in self.fixtures if f["kind"] == "Namespace" and f["name"] == self.control_namespace)
            args = ["--kubeconfig", self.kubeconfig, "--context", CONTEXT, "--kind", "Namespace",
                    "--name", ns["name"], "--uid", ns["uid"], "--run-id", self.run_id]
            self.command("cleanup", "cleanup-control-namespace", args, env=env)
            self.wait_until("control namespace absent", lambda: self.object_absent("namespace", self.control_namespace), timeout=120)
        self.save_json("cleanup.json", {"complete": True, "fixtures_verified_absent": True,
                    "objects": self.fixtures, "refused": False})

    def run_matrix(self, dns_ip):
        self.health_check_listeners()
        self.positive_controls()
        rows = [
            ("same-tenant-pod-to-pod", "a-system", "dial", self.pods["a-tenant"]["ip"], "deny", MANUAL_PROBE_PORT),
            ("cross-tenant-pod-to-pod", "a-system", "dial", self.pods["b-tenant"]["ip"], "deny", MANUAL_PROBE_PORT),
            ("control-to-tenant", "control-system", "dial", self.pods["a-system"]["ip"], "deny", MANUAL_PROBE_PORT),
            ("tenant-to-control", "a-system", "dial", self.pods["control-system"]["ip"], "deny", MANUAL_PROBE_PORT),
            ("tenant-to-coredns-tcp", "a-system", "dns", dns_ip + ":53", "deny", MANUAL_PROBE_PORT),
            ("control-to-coredns-tcp", "control-system", "dns", dns_ip + ":53", "allow", MANUAL_PROBE_PORT),
            ("control-cross-worker-tcp", "control-system", "dial", self.pods["control-tenant"]["ip"], "allow", MANUAL_PROBE_PORT),
        ]
        if self.phase1:
            rows += [
                ("agent-to-control", "agent", "dial", self.pods["control-system"]["ip"], "deny", MANUAL_PROBE_PORT),
                ("control-to-agent", "control-system", "dial", self.pods["agent"]["ip"], "deny", PHASE1_AGENT_PORT),
            ]
        for name, source, mode, target, expected, port in rows:
            self.probe_trial(name, source, mode, target, expected, port=port)

    def stop_manager(self):
        if self.manager is None or self.manager.done:
            if self.manager is not None:
                self.owner.poll(self.manager)
                self.save_manager_logs()
            if self.manager is not None and (self.manager.state != op.State.REAPED or self.manager.exit_code != 0):
                raise RunError("manager did not exit successfully and REAPED: state=%s exit=%s" % (self.manager.state, self.manager.exit_code))
            return
        report = self.owner.shutdown(10.0, 5.0, children=[self.manager])
        self.save_manager_logs()
        if not report.ok or self.manager.state != op.State.REAPED or self.manager.exit_code != 0 or self.manager.escalated:
            raise RunError("manager shutdown was not a graceful REAPED exit: %r" % report.failures)
        self.flush_jsonl("commands.jsonl", {"label": "manager:stop", "state": self.manager.state,
                           "exit": self.manager.exit_code, "escalated": self.manager.escalated})

    def cluster_presence(self, expected):
        if not isinstance(expected, bool):
            raise RunError("cluster presence expectation must be a bool")
        label = "cluster-inventory-" + ("present" if expected else "absent")
        result = self.command("kind", label, ["get", "clusters"], env=child_environment(), keep_output=False)
        present = AUTHORIZED_CLUSTER in parse_kind_clusters(result.stdout)
        self.write_jsonl("cluster-checks.jsonl", {"cluster": AUTHORIZED_CLUSTER,
                                                   "expected_present": expected,
                                                   "observed_present": present,
                                                   "passed": present == expected})
        if present != expected:
            raise RunError("authorized cluster presence was %s, expected %s" % (present, expected))

    @property
    def restoration_unproved(self):
        """True once the sensitivity control may have removed the policy and a safe restoration is not yet verified."""
        return self.sensitivity_mutated and not self.restoration_verified

    def require_teardown_ready(self):
        """Refuse the evidence-before-teardown report and the cluster deletion unless the run is complete."""
        problems = []
        if not self.cluster_created:
            problems.append("the authorized cluster was not created by this run")
        if not self.matrix_complete:
            problems.append("the connectivity matrix is not complete")
        if self.restoration_unproved:
            problems.append("the sensitivity-control policy restoration is not verified")
        if not self.cleanup_complete or self.cleanup_refused:
            problems.append("fixture cleanup is not verified complete")
        if self.phase1:
            problems.extend(self.phase1_problems(include_cleanup=True))
        if self.manager is None or self.manager.state != op.State.REAPED or self.manager.exit_code != 0:
            problems.append("the manager is not REAPED after a successful exit")
        if problems:
            raise RunError("refusing teardown: " + "; ".join(problems))

    def report(self, status, error=None):
        self.outcome = status
        body = {"task": self.task, "mode": "phase1-exit" if self.phase1 else "default",
                "status": status, "cluster": AUTHORIZED_CLUSTER,
                "context": CONTEXT, "run_id": self.run_id, "started_utc_ns": self.started_ns,
                "user_context_sha256_before": self.user_context_before,
                "user_context_sha256_after": self.user_context_after,
                "user_context_unchanged": (self.user_context_before == self.user_context_after
                                            if self.user_context_before and self.user_context_after else None),
                "fixtures": self.fixtures, "trial_count": len(self.trials),
                "matrix_complete": self.matrix_complete, "cleanup_complete": self.cleanup_complete,
                # sensitivity_policy_deleted keeps its conservative meaning: a DELETE was attempted / may have mutated.
                "sensitivity_policy_deleted": self.sensitivity_mutated,
                "sensitivity_policy_delete_attempted": self.sensitivity_mutated,
                "sensitivity_policy_delete_confirmed": self.sensitivity_confirmed,
                "restoration_verified": self.restoration_verified,
                **({"agent_verified": self.agent_verified, "drift_verified": self.drift_verified,
                    "agent_cleanup_verified": self.agent_cleanup_verified} if self.phase1 else {}),
                "cluster_deleted": self.cluster_deleted, "manager_state": self.manager.state if self.manager else None,
                "manager_exit": self.manager.exit_code if self.manager else None,
                "probe_image": self.image, "probe_image_id": self.image_id,
                **({"workload_image": self.workload_image, "workload_image_id": self.workload_image_id}
                   if self.phase1 else {}),
                "commands_jsonl": "commands.jsonl", "trials_jsonl": "trials.jsonl",
                "failure": error, "limitations": [
                    "local kind with Cilium v1.20.5 only", "enumerated TCP and TCP DNS paths only",
                    "no AKS/production or universal-isolation claim", "no ICMP or gateway-egress claim"]
                + (["the Agent workload is a synthetic TCP listener, not an inference agent or gateway test",
                    "one local Service drift edit only, not a drift SLO or distribution"] if self.phase1 else [])}
        self.save_json("report.json", body)

    def remove_workdir(self):
        if self.wd is None:
            return True
        try:
            if self.owner is not None:
                unfinished = [child.name + ":" + child.state for child in self.owner.children if child.state != op.State.REAPED]
                if unfinished:
                    self.warn("private workdir retained until every owned child is REAPED: %s" % ", ".join(unfinished))
                    return False
                self.owner.close()
                self.owner.restore_signal_handlers()
            result = self.wd.cleanup()
            if not result.ok:
                self.warn("private workdir retained: %r" % result.failures)
                return False
            return True
        except Exception as exc:
            self.warn("private workdir retained after cleanup failure: %s" % exc)
            return False

    def execute(self):
        error = None
        exit_code = 1
        try:
            self.preflight()
            dns_ip = self.core_dns_ip()
            self.dns_ip = dns_ip
            self.health_check_listeners()
            self.positive_controls()
            self.run_policy_absent_control(dns_ip)
            self.run_matrix(dns_ip)
            self.matrix_complete = True
            if self.phase1:
                self.measure_service_drift()
            self.require_cleanup_allowed()
            self.cleanup_fixtures()
            self.cleanup_complete = True
            self.stop_manager()
            self.require_teardown_ready()
            # Persist the complete matrix, cleanup and identity evidence before the authorized teardown.
            self.report("PASS", None)
            self.cluster_presence(True)
            self.command("kind", "delete-authorized-cluster", ["delete", "cluster", "--name", AUTHORIZED_CLUSTER],
                         env=child_environment(), timeout=TIMEOUTS["kind"])
            self.cluster_presence(False)
            self.cluster_deleted = True
            self.user_context_after = self.read_user_context()
            if self.user_context_before != self.user_context_after:
                raise RunError("the user's current kubectl context changed during the run")
            self.report("PASS", None)
            exit_code = 0
        except Interrupted:
            error = "interrupted by signal %s" % (self.owner.interrupted if self.owner else "unknown")
            self.warn(error)
            exit_code = self.owner.interrupt_exit_code if self.owner and self.owner.interrupt_exit_code else 1
        except Exception as exc:
            error = "%s: %s" % (type(exc).__name__, exc)
            self.warn(error)
            exit_code = 1
        finally:
            self.cleaning = True
            # A failed matrix still gets identity-checked fixture cleanup where safe. The dedicated
            # cluster is retained on every incomplete/failed run.
            if self.restoration_unproved and self.cluster_created and self.fixtures and not self.cleanup_complete:
                # Plan: if the policy cannot be safely restored, stop, retain evidence, do not clean up.
                error = (error + "; " if error else "") + (
                    "fixture cleanup suppressed: the sensitivity-control policy restoration is unproved; "
                    "fixtures, evidence and the private workdir are retained")
                self.warn(error)
            elif self.cluster_created and self.fixtures and not self.cleanup_complete and not self.cleanup_refused:
                try:
                    if self.tenant_records and (self.manager is None or self.manager.done):
                        self.start_manager()
                    self.cleanup_fixtures()
                    self.cleanup_complete = True
                except Exception as exc:
                    self.cleanup_refused = True
                    error = (error + "; " if error else "") + "fixture cleanup refused/failed: " + str(exc)
                    self.warn(error)
            if self.manager is not None:
                try:
                    self.stop_manager()
                except Exception as exc:
                    error = (error + "; " if error else "") + "manager cleanup failed: " + str(exc)
                    self.warn(error)
                    exit_code = 1
            if self.user_context_before is not None and self.user_context_after is None:
                try:
                    self.user_context_after = self.read_user_context()
                except Exception as exc:
                    error = (error + "; " if error else "") + "could not verify current context after run: " + str(exc)
                    exit_code = 1
            status = "PASS" if exit_code == 0 and self.cluster_deleted and self.cleanup_complete and self.matrix_complete else (
                "FAILED" if error or self.cleanup_refused else "INCOMPLETE")
            self.report(status, error)
            # Never delete a cluster after a partial/failed matrix or an ownership refusal.
            if self.cluster_deleted or not self.cluster_created:
                if not self.remove_workdir():
                    error = (error + "; " if error else "") + "private workdir cleanup failed"
                    exit_code = 1
                    self.report("FAILED", error)
            if self.output_failed:
                exit_code = 1
                error = (error + "; " if error else "") + "terminal output failed"
                self.report("FAILED", error)
        return exit_code

    def save_manager_logs(self):
        for stream, name in (("stdout", self.manager_stdout_name), ("stderr", self.manager_stderr_name)):
            chunks, offset = [], 0
            while True:
                data = self.owner.log_read(self.manager, offset, 65536, stream=stream)
                if not data:
                    break
                chunks.append(data); offset += len(data)
                if offset > MAX_CAPTURE:
                    raise RunError("manager %s exceeded the %d-byte log limit" % (stream, MAX_CAPTURE))
            path = os.path.join(self.evidence, name)
            with open(path, "wb") as output:
                output.write(b"".join(chunks))

def build_parser():
    parser = argparse.ArgumentParser(description="Prove the Tenant default-deny policy on the authorized dedicated kind cluster")
    parser.add_argument("--cluster", required=True, choices=[AUTHORIZED_CLUSTER])
    parser.add_argument("--phase1-exit", action="store_true", dest="phase1_exit",
                        help="opt in to the P1-T9 Phase 1 exit acceptance workflow (Agent workload, Service drift)")
    return parser


def main(argv=None, out=None, err=None, tool_overrides=None):
    out = sys.stdout if out is None else out
    err = sys.stderr if err is None else err
    try:
        args = build_parser().parse_args(argv)
        run = NetworkPolicyRun(args, out, err, tool_overrides=tool_overrides)
        run.init()
        return run.execute()
    except (RunError, ow.WorkdirError, OSError) as exc:
        try:
            print("p1-t8: ERROR: " + str(exc), file=err, flush=True)
        except (OSError, ValueError):
            pass
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
