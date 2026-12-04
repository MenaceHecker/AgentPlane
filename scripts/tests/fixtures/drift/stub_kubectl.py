#!/usr/bin/env python3
"""A stand-in for kubectl, kind, the manager, the topology checker and the tools that must never run, with
a tiny in-memory 'cluster' and controller simulator. It exists only for scripts/tests/test_drift.py.

Dispatch is by argv[0]'s basename (the test makes one executable symlink-free copy per tool). State lives in
$STUB_DIR/state.json; every invocation is appended to $STUB_DIR/calls.log as one JSON line. Options come from
the environment:
  STUB_REPAIR_DELAY      seconds until the simulated controller repairs a drift (default 0.05)
  STUB_NEVER_REPAIR=1    the simulated controller never repairs
  STUB_NOOP_PATCH=1      patch is accepted but changes nothing
  STUB_NS_NO_GAP=1       a deleted namespace is replaced before any read can see it NotFound
  STUB_TENANT_STUCK=1    a deleted Tenant never goes away (finalizer waits forever)
  STUB_REPAIR_MARKER=1   the simulated controller wrongly repairs a tampered ownership label
  STUB_CHANGE_CONTEXT=1  `kind export` changes the user's current context
  STUB_NO_CLUSTER=1      `kind get clusters` lists nothing
  STUB_BAD_SHAPE=1       the topology checker rejects the nodes
  STUB_VERSION           the API server version (default v1.35.0)
"""
import copy
import json
import os
import sys
import time

D = os.environ["STUB_DIR"]
STATE = os.path.join(D, "state.json")
CALLS = os.path.join(D, "calls.log")
CLUSTER = "agentplane-p1"


def new_uid():
    h = os.urandom(16).hex()
    return "%s-%s-%s-%s-%s" % (h[:8], h[8:12], h[12:16], h[16:20], h[20:])


def log(entry):
    with open(CALLS, "a") as f:
        f.write(json.dumps(entry) + "\n")


def load():
    if not os.path.exists(STATE):
        return {"context": "user-other-context", "objs": {}, "pending": [], "rv": 100, "crds": []}
    with open(STATE) as f:
        return json.load(f)


def save(st):
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f)
    os.replace(tmp, STATE)


def bump(st, obj):
    st["rv"] += 1
    obj["metadata"]["resourceVersion"] = str(st["rv"])


def res_kind(res):
    base = res.split(".")[0]
    return {"tenants": "Tenant", "agents": "Agent", "namespaces": "Namespace", "resourcequotas": "ResourceQuota", "limitranges": "LimitRange",
            "networkpolicies": "NetworkPolicy", "roles": "Role", "rolebindings": "RoleBinding", "serviceaccounts": "ServiceAccount",
            "deployments": "Deployment", "services": "Service", "configmaps": "ConfigMap"}[base]


def key(kind, ns, name):
    return "%s/%s/%s" % (kind, ns or "", name)


def new_obj(st, kind, ns, name, labels=None, owner=None, extra=None):
    st["rv"] += 1
    o = {"apiVersion": "v1", "kind": kind, "metadata": {"name": name, "uid": new_uid(), "resourceVersion": str(st["rv"]), "generation": 1,
                                                        "labels": dict(labels or {})}}
    if ns:
        o["metadata"]["namespace"] = ns
    if owner:
        o["metadata"]["ownerReferences"] = [{"apiVersion": "agentplane.io/v1alpha1", "kind": "Agent", "name": owner[0], "uid": owner[1], "controller": True}]
    o.update(extra or {})
    return o


def build_tenant_children(st, tenant):
    t = tenant["metadata"]
    name, uid = t["name"], t["uid"]
    labels = {"agentplane.io/tenant": name, "agentplane.io/tenant-uid": uid}
    spec = tenant["spec"]
    q = spec["quota"]
    objs = []
    ns = new_obj(st, "Namespace", None, name, labels)
    objs.append(("Namespace", None, name, ns))
    objs.append(("ResourceQuota", name, "agentplane-tenant-quota", new_obj(st, "ResourceQuota", name, "agentplane-tenant-quota", labels, extra={
        "spec": {"hard": {"requests.cpu": q["cpu"], "limits.cpu": q["cpu"], "requests.memory": q["memory"], "limits.memory": q["memory"], "pods": str(q["pods"])}}})))
    objs.append(("LimitRange", name, "agentplane-tenant-limits", new_obj(st, "LimitRange", name, "agentplane-tenant-limits", labels, extra={
        "spec": {"limits": [{"type": "Pod", "max": {"cpu": q["cpu"], "memory": q["memory"]}}]}})))
    objs.append(("NetworkPolicy", name, "default-deny-all", new_obj(st, "NetworkPolicy", name, "default-deny-all", labels, extra={
        "spec": {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]}})))
    objs.append(("Role", name, "agentplane-tenant-read", new_obj(st, "Role", name, "agentplane-tenant-read", labels, extra={
        "rules": [{"apiGroups": [""], "resources": ["pods"], "verbs": ["get", "list", "watch"]}]})))
    objs.append(("RoleBinding", name, "agentplane-tenant-read", new_obj(st, "RoleBinding", name, "agentplane-tenant-read", labels, extra={
        "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": "agentplane-tenant-read"},
        "subjects": [{"kind": "Group", "apiGroup": "rbac.authorization.k8s.io", "name": "agentplane.io:tenant:" + name}]})))
    for kind, n, nm, o in objs:
        st["objs"][key(kind, n, nm)] = o


def build_agent_children(st, agent):
    m = agent["metadata"]
    ns, name, uid = m["namespace"], m["name"], m["uid"]
    tenant = [o for k, o in st["objs"].items() if k.startswith("Tenant/")][0]
    labels = {"agentplane.io/tenant": tenant["metadata"]["name"], "agentplane.io/tenant-uid": tenant["metadata"]["uid"], "agentplane.io/agent": name, "agentplane.io/agent-uid": uid}
    own = (name, uid)
    st["objs"][key("ServiceAccount", ns, name)] = new_obj(st, "ServiceAccount", ns, name, labels, own, {"automountServiceAccountToken": False})
    st["objs"][key("Deployment", ns, name)] = new_obj(st, "Deployment", ns, name, labels, own, {"spec": {
        "replicas": 0, "selector": {"matchLabels": dict(labels)},
        "template": {"metadata": {"labels": dict(labels)}, "spec": {
            "serviceAccountName": name, "automountServiceAccountToken": False, "nodeSelector": {"agentplane.io/pool": "tenant"},
            "tolerations": [{"key": "agentplane.io/pool", "operator": "Equal", "value": "tenant", "effect": "NoSchedule"}],
            "securityContext": {"runAsNonRoot": True},
            "containers": [{"name": "agent", "image": agent["spec"]["image"], "resources": {"requests": {"cpu": "100m", "memory": "128Mi"}, "limits": {"cpu": "500m", "memory": "256Mi"}},
                            "securityContext": {"runAsNonRoot": True}, "ports": [{"name": "http", "containerPort": 8080, "protocol": "TCP"}]}]}}}})
    st["objs"][key("Service", ns, name)] = new_obj(st, "Service", ns, name, labels, own, {"spec": {
        "type": "ClusterIP", "selector": dict(labels), "ports": [{"name": "http", "port": 8080, "targetPort": 8080, "protocol": "TCP"}]}})


def set_cond(obj, typ, status, reason):
    conds = obj.setdefault("status", {}).setdefault("conditions", [])
    conds[:] = [c for c in conds if c["type"] != typ] + [{"type": typ, "status": status, "reason": reason}]


def taint_restored(k, o):
    """Test hooks: make a repaired object subtly wrong so a harness that is too lenient would accept it."""
    field = os.environ.get("STUB_BAD_OWNER")
    if field and k.startswith("Service/"):
        ref = o["metadata"]["ownerReferences"][0]
        if field == "controller":
            ref["controller"] = False
        else:
            ref[field] = "wrong"
    if os.environ.get("STUB_BAD_TEMPLATE_LABELS") == "1" and k.startswith("Deployment/"):
        o["spec"]["template"]["metadata"]["labels"]["agentplane.io/agent-uid"] = "wrong"
    bad = os.environ.get("STUB_BAD_DEPLOYMENT")
    if bad and k.startswith("Deployment/"):
        pod = o["spec"]["template"]["spec"]
        c0 = pod["containers"][0]
        {
            "extra-container": lambda: pod["containers"].append({"name": "sidecar", "image": "x"}),
            "volume": lambda: pod.__setitem__("volumes", [{"name": "v", "emptyDir": {}}]),
            "host-network": lambda: pod.__setitem__("hostNetwork", True),
            "host-pid": lambda: pod.__setitem__("hostPID", True),
            "host-ipc": lambda: pod.__setitem__("hostIPC", True),
            "share-process-namespace": lambda: pod.__setitem__("shareProcessNamespace", True),
            "affinity": lambda: pod.__setitem__("affinity", {"nodeAffinity": {}}),
            "init-container": lambda: pod.__setitem__("initContainers", [{"name": "i", "image": "x"}]),
            "ephemeral-container": lambda: pod.__setitem__("ephemeralContainers", [{"name": "e", "image": "x"}]),
            "env-from": lambda: c0.__setitem__("envFrom", [{"secretRef": {"name": "s"}}]),
            "volume-mount": lambda: c0.__setitem__("volumeMounts", [{"name": "v", "mountPath": "/x"}]),
            "volume-device": lambda: c0.__setitem__("volumeDevices", [{"name": "v", "devicePath": "/dev/x"}]),
            "working-dir": lambda: c0.__setitem__("workingDir", "/tmp"),
            "container-name": lambda: c0.__setitem__("name", "renamed"),
            "command": lambda: c0.__setitem__("command", ["sh"]),
        }[bad]()


def repair_due(st):
    """Run the simulated controller: apply every pending repair whose time has come."""
    now = time.time()
    keep = []
    for p in st["pending"]:
        if p["at"] > now:
            keep.append(p)
            continue
        k = p["key"]
        if p["op"] == "restore":
            if k in st["objs"]:
                cur = st["objs"][k]
                orig = copy.deepcopy(p["orig"])
                orig["metadata"]["resourceVersion"] = str(st["rv"] + 1)
                st["rv"] += 1
                taint_restored(k, orig)
                st["objs"][k] = orig
        elif p["op"] == "recreate":
            o = copy.deepcopy(p["orig"])
            st["rv"] += 1
            o["metadata"]["uid"] = new_uid()
            o["metadata"]["resourceVersion"] = str(st["rv"])
            taint_restored(k, o)
            st["objs"][k] = o
        elif p["op"] == "recreate-namespace":
            tenant = [o for kk, o in st["objs"].items() if kk.startswith("Tenant/")]
            if tenant:
                # the controller re-creates the namespace under the SAME Tenant uid, and its children
                for kk in [x for x in st["objs"] if x.split("/")[1] == p["ns"] and not x.startswith("Tenant/")]:
                    del st["objs"][kk]
                build_tenant_children(st, tenant[0])
    st["pending"] = keep


def schedule(st, op, k, orig=None, **extra):
    if os.environ.get("STUB_NEVER_REPAIR") == "1":
        return
    delay = float(os.environ.get("STUB_REPAIR_DELAY", "0.05"))
    st["pending"].append(dict(op=op, key=k, orig=orig, at=time.time() + delay, **extra))


def parse(argv):
    """Return (global options, command words, flags)."""
    opts, rest, i = {}, [], 0
    while i < len(argv):
        a = argv[i]
        if a in ("--kubeconfig", "--context", "-n", "-o", "-p", "--type", "-f", "--name", "--config", "--health-probe-bind-address", "--metrics-bind-address", "--kind", "--uid", "--namespace", "--leader-election-namespace"):
            opts[a] = argv[i + 1]
            i += 2
        elif a.startswith("--") and "=" in a:
            opts[a.split("=")[0]] = a.split("=", 1)[1]
            i += 1
        else:
            rest.append(a)
            i += 1
    return opts, rest


def out(obj):
    sys.stdout.write(json.dumps(obj) + "\n")


def merge(dst, patch):
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(dst.get(k), dict):
            merge(dst[k], v)
        else:
            dst[k] = v


def json_patch(obj, ops):
    for o in ops:
        parts = [p for p in o["path"].split("/") if p]
        cur = obj
        for p in parts[:-1]:
            cur = cur[int(p)] if isinstance(cur, list) else cur[p]
        last = parts[-1]
        if isinstance(cur, list):
            cur[int(last)] = o["value"]
        else:
            cur[last] = o["value"]


def kubectl(argv):
    opts, rest = parse(argv)
    st = load()
    if rest[:2] == ["config", "view"]:
        # an effective $KUBECONFIG override has its own current context, distinct from the default config's
        if os.environ.get("KUBECONFIG") and st.get("context_for_kubeconfig"):
            sys.stdout.write(st["context_for_kubeconfig"])
        else:
            sys.stdout.write(st["context"])
        return 0
    bad = []
    if "--kubeconfig" not in opts:
        bad.append("no --kubeconfig")
    if opts.get("--context") != "kind-" + CLUSTER:
        bad.append("context is not kind-" + CLUSTER)
    if bad:
        sys.stderr.write("STUB: refusing: " + ", ".join(bad) + "\n")
        return 97
    repair_due(st)
    cmd = rest[0]
    if cmd == "version":
        out({"serverVersion": {"gitVersion": os.environ.get("STUB_VERSION", "v1.35.0")}})
    elif cmd == "get" and rest[1] == "nodes":
        out({"kind": "List", "items": [{"kind": "Node", "metadata": {"name": "n%d" % i}} for i in range(3)]})
    elif cmd == "wait":
        pass
    elif cmd == "apply":
        f = opts["-f"]
        if f == "-":
            obj = json.load(sys.stdin)
            kind, m = obj["kind"], obj["metadata"]
            ns = m.get("namespace")
            k = key(kind, ns, m["name"])
            if k in st["objs"]:
                sys.stderr.write("STUB: object exists\n")
                return 1
            o = new_obj(st, kind, ns, m["name"], m.get("labels"), None, {x: y for x, y in obj.items() if x not in ("metadata", "kind", "apiVersion")})
            o["kind"], o["apiVersion"] = kind, obj["apiVersion"]
            st["objs"][k] = o
            if kind == "Tenant":
                build_tenant_children(st, o)
                set_cond(o, "Ready", "True", "Ready")
                o["status"]["observedGeneration"] = 1
            elif kind == "Agent":
                build_agent_children(st, o)
                set_cond(o, "Reconciled", "True", "Reconciled")
                o["status"]["observedGeneration"] = 1
            save(st)
            out(o)
            return 0
        st["crds"].append(f)
    elif cmd == "get":
        kind = res_kind(rest[1])
        if len(rest) == 2:
            out({"kind": "List", "items": [o for k, o in st["objs"].items() if k.startswith(kind + "/")]})
        else:
            k = key(kind, opts.get("-n"), rest[2])
            if k not in st["objs"]:
                sys.stderr.write('Error from server (NotFound): %s "%s" not found\n' % (rest[1], rest[2]))
                save(st)
                return 1
            out(st["objs"][k])
    elif cmd == "patch":
        kind = res_kind(rest[1])
        k = key(kind, opts.get("-n"), rest[2])
        if k not in st["objs"]:
            sys.stderr.write('Error from server (NotFound): not found\n')
            return 1
        payload = json.loads(opts["-p"])
        o = st["objs"][k]
        want_rv = payload.get("metadata", {}).get("resourceVersion") if isinstance(payload, dict) else None
        if want_rv is not None and want_rv != o["metadata"]["resourceVersion"]:
            # the API server's optimistic-concurrency precondition on a patch that carries a resourceVersion
            sys.stderr.write('Error from server (Conflict): Operation cannot be fulfilled on %s "%s": the object has been modified; please apply your changes to the latest version and try again\n' % (rest[1], rest[2]))
            return 1
        orig = copy.deepcopy(o)
        is_merge = opts.get("--type") == "merge" and isinstance(payload, dict)
        if is_merge and (payload.get("spec", {}).get("selector", {}).get("matchLabels") is not None or "roleRef" in payload):
            sys.stderr.write("The %s %s is invalid: field is immutable\n" % (kind, rest[2]))
            return 1
        tampered_marker = is_merge and bool(payload.get("metadata", {}).get("labels", {}).get("agentplane.io/agent-uid"))
        if os.environ.get("STUB_NOOP_PATCH") != "1":
            if opts.get("--type") == "json":
                json_patch(o, payload)
            else:
                merge(o, payload)
        bump(st, o)
        if tampered_marker:
            agent = st["objs"].get(key("Agent", opts.get("-n"), "drift-agent"))
            if agent is not None:
                good = o["metadata"]["labels"].get("agentplane.io/agent-uid") == agent["metadata"]["uid"]
                if good:
                    set_cond(agent, "Reconciled", "True", "Reconciled")
                elif os.environ.get("STUB_REPAIR_MARKER") == "1":
                    o["metadata"]["labels"]["agentplane.io/agent-uid"] = agent["metadata"]["uid"]
                else:
                    set_cond(agent, "Reconciled", "False", "OwnershipConflict")
        elif not (rest[1] == "configmaps"):
            schedule(st, "restore", k, orig)
        save(st)
        out(o)
        return 0
    elif cmd == "delete":
        kind = res_kind(rest[1])
        ns = None if kind in ("Namespace", "Tenant") else opts.get("-n")
        k = key(kind, ns, rest[2])
        if opts.get("-o") not in (None, "name"):
            # real kubectl: `kubectl delete -o json` is an error
            sys.stderr.write("error: unexpected -o output mode: %s. We only support '-o name'\n" % opts.get("-o"))
            return 1
        if k not in st["objs"]:
            sys.stderr.write('Error from server (NotFound): not found\n')
            return 1
        o = st["objs"].pop(k)
        if kind == "Tenant":
            if os.environ.get("STUB_TENANT_STUCK") == "1":
                st["objs"][k] = o
            else:
                for kk in [x for x in st["objs"] if x.split("/")[1] == rest[2] or x == "Namespace//" + rest[2]]:
                    del st["objs"][kk]
        elif kind == "Namespace" and os.environ.get("STUB_NS_TERMINATING") == "1":
            o["metadata"]["deletionTimestamp"] = "2026-01-01T00:00:00Z"   # stays Terminating forever with its UID
            st["objs"][k] = o
        elif kind == "Namespace":
            for kk in [x for x in st["objs"] if x.split("/")[1] == rest[2] and not x.startswith("Tenant/")]:
                del st["objs"][kk]
            gap = 0.0 if os.environ.get("STUB_NS_NO_GAP") == "1" else float(os.environ.get("STUB_NS_GAP", "0.4"))
            if os.environ.get("STUB_NEVER_REPAIR") != "1":
                st["pending"].append({"op": "recreate-namespace", "key": k, "orig": None, "ns": rest[2], "at": time.time() + gap})
        elif kind != "ConfigMap" and kind != "Agent":
            schedule(st, "recreate", k, o)
        save(st)
        sys.stdout.write("%s/%s\n" % (rest[1], rest[2]))
        return 0
    save(st)
    return 0


def kind_tool(argv):
    st = load()
    if argv[:2] == ["get", "clusters"]:
        if os.environ.get("STUB_NO_CLUSTER") != "1":
            sys.stdout.write(CLUSTER + "\nother-cluster\n")
        return 0
    if argv[:2] == ["export", "kubeconfig"]:
        opts, _ = parse(argv)
        with open(opts["--kubeconfig"], "w") as f:
            f.write("apiVersion: v1\nkind: Config\n# stub: no credentials\n")
        os.chmod(opts["--kubeconfig"], 0o600)
        if os.environ.get("STUB_CHANGE_CONTEXT") == "1":
            st["context"] = "kind-" + CLUSTER
            save(st)
        return 0
    sys.stderr.write("STUB kind: unexpected subcommand %r\n" % argv)
    return 98


def drift_delete(argv):
    """The cleanup helper: a DELETE that carries a UID precondition. Rejects (exit 3) when the stored UID differs."""
    opts, rest = parse(argv)
    if rest or "--kubeconfig" not in opts or opts.get("--context") != "kind-" + CLUSTER:
        sys.stderr.write("STUB drift-delete: usage error\n")
        return 2
    kind = opts.get("--kind")
    if kind not in ("Agent", "ConfigMap", "Tenant") or not opts.get("--name") or not opts.get("--uid"):
        sys.stderr.write("STUB drift-delete: usage error\n")
        return 2
    st = load()
    repair_due(st)
    ns = None if kind == "Tenant" else opts.get("--namespace")
    k = key(kind, ns, opts["--name"])
    if k not in st["objs"]:
        save(st)
        sys.stdout.write("absent %s %s\n" % (kind, opts["--name"]))
        return 0
    o = st["objs"][k]
    if o["metadata"]["uid"] != opts["--uid"]:
        sys.stderr.write("drift-delete: precondition failed for %s %s: the object is not the one with uid %s, so nothing was deleted\n" % (kind, opts["--name"], opts["--uid"]))
        return 3
    if kind == "Tenant":
        if os.environ.get("STUB_TENANT_STUCK") != "1":
            for kk in [x for x in st["objs"] if x.split("/")[1] == opts["--name"] or x == "Namespace//" + opts["--name"] or x == k]:
                del st["objs"][kk]
    else:
        del st["objs"][k]
    save(st)
    sys.stdout.write("deleted %s %s (uid %s)\n" % (kind, opts["--name"], opts["--uid"]))
    return 0


def kindshape(argv):
    sys.stdin.read()
    if os.environ.get("STUB_BAD_SHAPE") == "1":
        sys.stderr.write("nodes do not match\n")
        return 1
    return 0


def manager(argv):
    """Serve /readyz on --health-probe-bind-address and exit 0 on SIGTERM."""
    import http.server
    import signal
    opts, _ = parse(argv)
    # like the real manager: leader election is always on and needs an explicit namespace
    if not opts.get("--leader-election-namespace"):
        sys.stderr.write("manager: a leader election namespace is required (--leader-election-namespace): the manager never discovers one\n")
        sys.exit(1)
    host, port = opts["--health-probe-bind-address"].rsplit(":", 1)
    with open(os.path.join(D, "manager.pid"), "w") as f:
        f.write(str(os.getpid()))
    sys.stdout.write("stub manager started: " + " ".join(argv) + "\n")
    sys.stdout.flush()

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *a):
            pass
    srv = http.server.HTTPServer((host, int(port)), H)

    def term(*_):
        sys.stdout.write("stub manager stopping\n")
        sys.stdout.flush()
        os._exit(0)
    signal.signal(signal.SIGTERM, term)
    srv.serve_forever()


def forbidden(name, argv):
    sys.stderr.write("STUB: %s must never run in these tests\n" % name)
    return 99


def main():
    name = os.environ.get("STUB_TOOL") or os.path.basename(sys.argv[0])
    log({"tool": name, "argv": sys.argv[1:], "t": time.time(), "kubeconfig_env": os.environ.get("KUBECONFIG")})
    if name == "kubectl":
        return kubectl(sys.argv[1:])
    if name == "kind":
        return kind_tool(sys.argv[1:])
    if name == "kindshape":
        return kindshape(sys.argv[1:])
    if name == "drift-delete":
        return drift_delete(sys.argv[1:])
    if name == "manager":
        return manager(sys.argv[1:])
    return forbidden(name, sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
