#!/usr/bin/env python3
"""P1-T8 runner. Live operations are limited to the separately authorized named kind cluster."""

import argparse
import hashlib
import json
import os
import re
import signal
import sys
import time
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
    if context_body.get("cluster") not in cluster_names or context_body.get("user") not in user_names:
        raise RunError("private context does not reference its sole cluster and user")
    return {"context": CONTEXT, "contexts": 1, "clusters": 1, "users": 1}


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


def child_environment(base=None):
    env = dict(os.environ if base is None else base)
    for key in ("KUBECONFIG", "KUBERNETES_SERVICE_HOST", "KUBERNETES_SERVICE_PORT", "KUBERNETES_SERVICE_PORT_HTTPS"):
        env.pop(key, None)
    return env


class NetworkPolicyRun:
    """One foreground owner of every command and manager process in a P1-T8 run."""

    def __init__(self, args, out, err, tool_overrides=None, mono=time.monotonic, sleep=time.sleep):
        if args.cluster != AUTHORIZED_CLUSTER:
            raise RunError("only the owner-authorized cluster %s is permitted" % AUTHORIZED_CLUSTER)
        self.args, self.out, self.err = args, out, err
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
        exe = self.tool_overrides.get(tool, tool)
        return [exe, *args]

    def command_timeout(self, label):
        return TIMEOUTS[label.split(":", 1)[0]]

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
        end = self.mono() + (timeout if timeout is not None else self.command_timeout(label))
        while True:
            self.owner.poll(child)
            if child.done:
                break
            if self.owner.interrupted is not None and not self.cleaning:
                self.owner.shutdown(10.0, 5.0, children=[child])
                raise Interrupted()
            if self.mono() >= end:
                self.owner.shutdown(10.0, 5.0, children=[child])
                raise RunError("%s timed out after %.1f seconds (state %s)" % (label, timeout or self.command_timeout(label), child.state))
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
        base = os.path.join(REPO, "agents", "runs", "P1-T8")
        os.makedirs(base, mode=0o700, exist_ok=True)
        self.evidence = os.path.join(base, "live-" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + self.run_id)
        os.mkdir(self.evidence, 0o700)
        for name in ("commands.jsonl", "trials.jsonl", "preflight.json", "cleanup.json", "report.json"):
            with open(os.path.join(self.evidence, name), "x", encoding="utf-8"):
                pass
        kube_fd = self.wd.create_file("kubeconfig")
        os.close(kube_fd)
        self.kubeconfig = self.wd.file_path("kubeconfig")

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

    def execute(self):
        raise NotImplementedError("live P1-T8 orchestration is added in commit 5")


def build_parser():
    parser = argparse.ArgumentParser(description="Prove the Tenant default-deny policy on the authorized dedicated kind cluster")
    parser.add_argument("--cluster", required=True, choices=[AUTHORIZED_CLUSTER])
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
