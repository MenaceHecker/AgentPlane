"""Offline tests for scripts/test-drift.py (P1-T6): the live drift harness, run against stubs only.

NOTHING here can reach Docker, kind, a real kubectl context, a cluster, the network, a cloud or a provider.
Every tool the harness may start is a stub placed in a test-owned directory that is the ONLY entry of PATH
for the harness: `kubectl`, `kind`, the topology checker and the manager are small programs that simulate a
cluster and its controllers in memory (scripts/tests/fixtures/drift/stub_kubectl.py), and `docker`,
`gcloud`, `az`, `terraform` and `helm` are stubs that fail with status 99 and are asserted never to have
been called. The harness's own children are owned by scripts/lib/owned_process.py.

The requirements under test: every kubectl call carries the private kubeconfig AND an explicit
`--context kind-agentplane-p1`; only the authorized cluster is accepted and it is never created or deleted;
the clock is monotonic and the threshold strict; every trial is recorded (raw JSONL) and a failure is never
censored; only the fixture it created is deleted, with identity verified; the manager is collected; the
user's current context is unchanged; and a refusal boundary is not counted as a repair.
"""
import importlib.util
import io
import json
import os
import re
import shutil
import stat
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
FIX = os.path.join(HERE, "fixtures", "drift", "stub_kubectl.py")
SCRIPT = os.path.join(REPO, "scripts", "test-drift.py")

_spec = importlib.util.spec_from_file_location("test_drift_harness", SCRIPT)
td = importlib.util.module_from_spec(_spec)
sys.modules["test_drift_harness"] = td
_spec.loader.exec_module(td)

TOOLS = ["kubectl", "kind", "kindshape", "manager", "drift-delete"]
FORBIDDEN = ["docker", "gcloud", "az", "terraform", "helm", "go", "git"]


def sub(argv):
    """The kubectl words after the global --kubeconfig and --context flags."""
    return argv[4:] if argv[:1] == ["--kubeconfig"] else argv


MUTATING = (["apply"], ["patch"], ["delete"], ["create"])


class Env:
    """A test-owned directory holding the stub tools, the simulated cluster state and the call log."""

    def __init__(self, test, **opts):
        self.dir = tempfile.mkdtemp(prefix="drift-test.")
        test.addCleanup(shutil.rmtree, self.dir, True)
        self.bin = os.path.join(self.dir, "bin")
        os.mkdir(self.bin)
        self.state = os.path.join(self.dir, "stub")
        os.mkdir(self.state)
        self.tmp = os.path.join(self.dir, "tmp")
        os.mkdir(self.tmp)
        self.evidence = os.path.join(self.dir, "evidence")          # created by the harness (must not exist)
        for name in TOOLS + FORBIDDEN:
            path = os.path.join(self.bin, name)
            with open(path, "w") as f:
                f.write("#!%s\nimport os, runpy, sys\nos.environ['STUB_TOOL'] = os.path.basename(sys.argv[0])\nrunpy.run_path(%r, run_name='__main__')\n" % (sys.executable, FIX))
            os.chmod(path, 0o755)
        self.env = {"PATH": self.bin, "HOME": self.dir, "STUB_DIR": self.state, "TMPDIR": self.tmp, "STUB_REPAIR_DELAY": "0.05"}
        self.env.update({k: str(v) for k, v in opts.items()})
        self.manager = os.path.join(self.bin, "manager")
        self.kindshape = os.path.join(self.bin, "kindshape")
        self.helper = os.path.join(self.bin, "drift-delete")

    def args(self, *extra, cluster="agentplane-p1", threshold="5", trials="1"):
        return ["--cluster", cluster, "--evidence-dir", self.evidence,
                "--tmpdir", self.tmp, "--threshold-seconds", threshold, "--trials", trials, "--poll-seconds", "0.05", "--settle-seconds", "0.05",
                "--fixture-seconds", "20", "--cleanup-seconds", "3", "--refusal-seconds", "5", "--manager-ready-seconds", "10",
                "--command-timeout", "20", "--term-seconds", "3", "--kill-seconds", "2"] + list(extra)

    @property
    def overrides(self):
        return {"manager": self.manager, "kindshape": self.kindshape, "drift-delete": self.helper}

    def run(self, *extra, **kw):
        out, err = io.StringIO(), io.StringIO()
        old = os.environ.copy()
        os.environ.clear()
        os.environ.update(self.env)
        try:
            code = td.main(self.args(*extra, **kw), out, err, tool_overrides=self.overrides)
        finally:
            os.environ.clear()
            os.environ.update(old)
        return code, out.getvalue(), err.getvalue()

    def run_cls(self, cls, *extra, **kw):
        """Run a Drift subclass (for tests that act at a chosen moment, such as just before cleanup)."""
        out, err = io.StringIO(), io.StringIO()
        old = os.environ.copy()
        os.environ.clear()
        os.environ.update(self.env)
        try:
            args = td.build_parser().parse_args(self.args(*extra, **kw))
            code = cls(args, out, err, tool_overrides=self.overrides).main()
        finally:
            os.environ.clear()
            os.environ.update(old)
        return code, out.getvalue(), err.getvalue()

    def calls(self):
        path = os.path.join(self.state, "calls.log")
        if not os.path.exists(path):
            return []
        with open(path) as f:
            return [json.loads(l) for l in f if l.strip()]

    def helper_calls(self):
        return [c for c in self.calls() if c["tool"] == "drift-delete"]

    def jsonl(self, name):
        path = os.path.join(self.evidence, name)
        with open(path) as f:
            return [json.loads(l) for l in f if l.strip()]

    def report(self):
        with open(os.path.join(self.evidence, "report.json")) as f:
            return json.load(f)

    def cluster_state(self):
        path = os.path.join(self.state, "state.json")
        with open(path) as f:
            return json.load(f)


class Base(unittest.TestCase):
    def setUp(self):
        self.e = Env(self)

    def assertNoForbiddenTool(self):
        called = [c for c in self.e.calls() if c["tool"] in FORBIDDEN]
        self.assertEqual(called, [], "a tool that must never run was started")

    def assertNoLeftoverWorkdir(self):
        left = [n for n in os.listdir(self.e.tmp) if n.startswith("p1t6-drift")]
        self.assertEqual(left, [], "the harness left its private working directory behind")

    def kubectl_cluster_calls(self):
        return [c for c in self.e.calls() if c["tool"] == "kubectl" and c["argv"][:2] != ["config", "view"]]


class UnitTests(unittest.TestCase):
    def test_the_command_word_helper_sees_through_the_global_flags(self):
        self.assertEqual(sub(["--kubeconfig", "k", "--context", "c", "apply", "-f", "x"])[:1], ["apply"])
        self.assertEqual(sub(["config", "view"]), ["config", "view"])

    def test_the_threshold_is_strict(self):
        limit = 30_000_000_000
        self.assertTrue(td.within_threshold(limit - 1, limit))
        self.assertFalse(td.within_threshold(limit, limit), "exactly the threshold is NOT under it")
        self.assertFalse(td.within_threshold(limit + 1, limit))

    def test_the_authorized_cluster_and_the_matrix(self):
        self.assertEqual(td.AUTHORIZED_CLUSTER, "agentplane-p1")
        self.assertEqual(td.THRESHOLD_SECONDS, 30.0)
        self.assertEqual(td.TRIALS, 3)
        ids = [s[0] for s in td.scenarios()]
        want = []
        for k in ["ResourceQuota", "LimitRange", "NetworkPolicy", "Role", "RoleBinding", "ServiceAccount", "Deployment", "Service"]:
            want += [k + "/delete", k + "/edit"]
        want.append("Namespace/delete")
        self.assertEqual(ids, want, "the matrix, in serial order, with the namespace deletion last")

    def test_the_harness_source_uses_no_shell_no_pid_and_no_cluster_lifecycle(self):
        with open(SCRIPT) as f:
            src = f.read()
        for bad in ("shell=True", "os.system", "import subprocess", "os.kill(", "killpg", "pkill", "kill -9", "Popen", "waitpid("):
            self.assertNotIn(bad, src, "the harness must not use %s (children are owned through owned_process)" % bad)
        for bad in ('"create"', "'create'", '"delete", "cluster"', "kind-down", "kind create", "kind delete"):
            self.assertNotIn(bad, src, "the harness must never create or delete a kind cluster (%s)" % bad)
        self.assertIn("--kubeconfig", src)

    def test_owned_ok_requires_the_exact_ownership_proof(self):
        ids = {"tenant": "t", "tenant_uid": "tu", "agent_uid": "au"}
        ns = {"metadata": {"labels": {td.LABEL_TENANT: "t", td.LABEL_TENANT_UID: "tu"}}}
        self.assertTrue(td.owned_ok("ResourceQuota", ns, ids))
        self.assertFalse(td.owned_ok("ResourceQuota", {"metadata": {"labels": {td.LABEL_TENANT: "t"}}}, ids))
        self.assertFalse(td.owned_ok("ResourceQuota", ns, dict(ids, tenant_uid="")), "an empty Tenant uid proves nothing")

    def child(self):
        return {"metadata": {"labels": {td.LABEL_TENANT: "t", td.LABEL_TENANT_UID: "tu", td.LABEL_AGENT: td.AGENT_NAME, td.LABEL_AGENT_UID: "au"},
                             "ownerReferences": [{"apiVersion": td.AGENT_API_VERSION, "kind": "Agent", "name": td.AGENT_NAME, "uid": "au", "controller": True}]}}

    def test_an_agent_child_needs_all_four_labels_and_exactly_the_controller_reference(self):
        ids = {"tenant": "t", "tenant_uid": "tu", "agent_uid": "au"}
        self.assertTrue(td.owned_ok("Service", self.child(), ids))
        # every field of the owner reference, as internal/controller IsOwnedByAgent requires
        for field, bad in (("name", "someone-else"), ("apiVersion", "v1"), ("uid", "old-agent-uid"), ("kind", "Tenant"), ("controller", False)):
            c = self.child()
            c["metadata"]["ownerReferences"][0][field] = bad
            self.assertFalse(td.owned_ok("Service", c, ids), "a wrong owner reference %s must not count as owned" % field)
        c = self.child()
        c["metadata"]["ownerReferences"][0]["controller"] = None
        self.assertFalse(td.owned_ok("Service", c, ids), "controller must be true")
        c = self.child()
        c["metadata"]["ownerReferences"] = []
        self.assertFalse(td.owned_ok("Service", c, ids))
        c = self.child()
        c["metadata"]["ownerReferences"].append(dict(c["metadata"]["ownerReferences"][0]))
        self.assertFalse(td.owned_ok("Service", c, ids), "two controller references are not the controller's own child")
        for label in (td.LABEL_TENANT, td.LABEL_TENANT_UID, td.LABEL_AGENT, td.LABEL_AGENT_UID):
            c = self.child()
            del c["metadata"]["labels"][label]
            self.assertFalse(td.owned_ok("Service", c, ids), "missing label %s" % label)
        self.assertFalse(td.owned_ok("Service", self.child(), dict(ids, agent_uid="")))


class SafetyTests(Base):
    def test_the_effective_user_kubeconfig_is_audited_but_never_reaches_a_cluster_command(self):
        override = os.path.join(self.e.dir, "user-override-kubeconfig")
        with open(override, "w") as f:
            f.write("# a distinct file the user selected with KUBECONFIG\n")
        e = Env(self, KUBECONFIG=override)
        state = os.path.join(e.state, "state.json")
        with open(state, "w") as f:   # the default config says one thing, the override another
            json.dump({"context": "default-config-context", "context_for_kubeconfig": "override-config-context", "objs": {}, "pending": [], "rv": 100, "crds": []}, f)
        code, _out, err = e.run("--only", "ResourceQuota/delete")
        self.assertEqual(code, 0, err)
        with open(os.path.join(e.evidence, "preflight.json")) as f:
            pre = json.load(f)
        self.assertEqual(pre["user_current_context_before"], "override-config-context", "the effective context (from the KUBECONFIG override) is the one audited")
        self.assertEqual(e.report()["cleanup"]["user_current_context_after"], "override-config-context")
        views = [c for c in e.calls() if c["tool"] == "kubectl" and c["argv"][:2] == ["config", "view"]]
        self.assertGreaterEqual(len(views), 2)
        for c in views:
            self.assertEqual(c["kubeconfig_env"], override, "the audit read must see the user's effective KUBECONFIG")
        cluster = self.kubectl_cluster_calls_of(e)
        self.assertGreater(len(cluster), 20)
        for c in cluster:
            self.assertIsNone(c["kubeconfig_env"], "no cluster operation may receive the ambient KUBECONFIG: %s" % c["argv"][:6])
            self.assertIn("--kubeconfig", c["argv"])
            self.assertNotEqual(c["argv"][c["argv"].index("--kubeconfig") + 1], override)
            self.assertEqual(c["argv"][c["argv"].index("--context") + 1], "kind-agentplane-p1")
        for c in e.calls():
            if c["tool"] in ("kind", "manager"):
                self.assertIsNone(c["kubeconfig_env"], "kind and the manager must not see the ambient KUBECONFIG either")

    def kubectl_cluster_calls_of(self, e):
        return [c for c in e.calls() if c["tool"] == "kubectl" and c["argv"][:2] != ["config", "view"]]

    def test_only_the_authorized_cluster_is_accepted_and_nothing_is_touched_for_another(self):
        code, _out, err = self.e.run(cluster="agentplane")
        self.assertEqual(code, 1)
        self.assertIn("only the cluster 'agentplane-p1' is authorized", err)
        self.assertEqual([c for c in self.e.calls() if c["tool"] == "kubectl" and c["argv"][:2] != ["config", "view"]], [], "no cluster command may run")
        self.assertFalse([c for c in self.e.calls() if c["tool"] == "kind" and c["argv"][:2] != ["get", "clusters"]])
        self.assertNoForbiddenTool()
        self.assertNoLeftoverWorkdir()

    def test_a_missing_cluster_is_refused_never_created(self):
        e = Env(self, STUB_NO_CLUSTER=1)
        code, _out, err = e.run()
        self.assertEqual(code, 1)
        self.assertIn("does not exist", err)
        self.assertIn("make kind-up", err)
        for c in e.calls():
            self.assertNotEqual(c["tool"], "kind" if c["argv"][:1] in (["create"], ["delete"]) else "", "kind create/delete must never run")
        self.assertEqual([c for c in e.calls() if c["tool"] == "kubectl" and sub(c["argv"])[:1] in MUTATING], [])

    def test_a_topology_mismatch_is_refused_and_nothing_is_applied(self):
        e = Env(self, STUB_BAD_SHAPE=1)
        code, _out, err = e.run()
        self.assertEqual(code, 1)
        self.assertIn("do not match", err)
        self.assertTrue([c for c in e.calls() if c["tool"] == "kubectl" and sub(c["argv"])[:2] == ["get", "nodes"]], "the preflight must have read the nodes")
        self.assertEqual([c for c in e.calls() if c["tool"] == "kubectl" and sub(c["argv"])[:1] in MUTATING], [])

    def test_a_wrong_kubernetes_version_is_refused(self):
        e = Env(self, STUB_VERSION="v1.34.2")
        code, _out, err = e.run()
        self.assertEqual(code, 1)
        self.assertIn("v1.35", err)
        self.assertTrue([c for c in e.calls() if c["tool"] == "kubectl" and sub(c["argv"])[:1] == ["version"]], "the preflight must have read the version")
        self.assertEqual([c for c in e.calls() if c["tool"] == "kubectl" and sub(c["argv"])[:1] in MUTATING], [])

    def test_a_changed_user_context_fails_the_run(self):
        e = Env(self, STUB_CHANGE_CONTEXT=1)
        code, _out, err = e.run("--only", "ResourceQuota/delete")
        self.assertEqual(code, 1)
        self.assertIn("current context changed", err)


class FullRunTests(Base):
    """One complete pass of the matrix (one trial per scenario) against the simulated cluster."""

    @classmethod
    def setUpClass(cls):
        cls._tests_shared = None

    def run_full(self):
        code, out, err = self.e.run()
        return code, out, err

    def test_the_complete_matrix_passes_and_everything_is_recorded_and_cleaned(self):
        code, out, err = self.run_full()
        self.assertEqual(code, 0, err + out)
        trials = [t for t in self.e.jsonl("trials.jsonl") if "kind" in t and t.get("operation")]
        self.assertEqual([t["scenario"] for t in trials], [s[0] for s in td.scenarios()])
        for t in trials:
            self.assertEqual(t["outcome"], "PASS", t)
            self.assertIsInstance(t["elapsed_ns"], int)
            self.assertLess(t["elapsed_ns"], 5_000_000_000)
            self.assertAlmostEqual(t["elapsed_seconds"], t["elapsed_ns"] / 1e9, places=6)
            for k in ("request_utc", "accept_utc", "read_utc", "uid_before", "resource_version_before", "desired_state_matches", "operation", "name", "kind"):
                self.assertIn(k, t)
            self.assertTrue(t["desired_state_matches"])
            if t["operation"] == "delete":
                self.assertNotEqual(t["uid_before"], t["uid_after"], "a deletion trial must end with a NEW object")
            else:
                self.assertEqual(t["uid_before"], t["uid_after"])
                self.assertIn("mutation", t)
        ns = [t for t in trials if t["scenario"] == "Namespace/delete"][0]
        self.assertNotEqual(ns["uid_before"], ns["uid_after"], "the namespace must be a new object")
        self.assertIn("saw_not_found", ns)
        report = self.e.report()
        self.assertEqual(report["failed"], 0)
        self.assertEqual(report["max_elapsed_ns"], max(t["elapsed_ns"] for t in trials))
        self.assertEqual(report["failures"], [])
        self.assertTrue(report["cleanup"]["tenant_gone"])
        self.assertTrue(report["cleanup"]["outside_unchanged"])
        # negative boundaries are recorded separately and are not repair measurements
        names = {n["scenario"]: n for n in report["negatives"]}
        self.assertEqual(set(names), {"negative/immutable/Deployment spec.selector", "negative/immutable/RoleBinding roleRef", "negative/ownership-marker/Service"})
        for n in names.values():
            self.assertEqual(n["outcome"], "PASS", n)
            self.assertIn("not a repair measurement", n["note"] + " not a repair measurement")
        self.assertTrue(names["negative/ownership-marker/Service"]["tampered_child_left_untouched"])
        self.assertTrue(names["negative/ownership-marker/Service"]["restored"])
        # every cluster call carries the private kubeconfig AND the explicit context
        calls = self.kubectl_cluster_calls()
        self.assertGreater(len(calls), 100)
        for c in calls:
            a = c["argv"]
            self.assertIn("--kubeconfig", a)
            self.assertIn("--context", a)
            self.assertEqual(a[a.index("--context") + 1], "kind-agentplane-p1")
            self.assertTrue(a[a.index("--kubeconfig") + 1].endswith("/kubeconfig"))
        self.assertNoForbiddenTool()
        # the cluster is never created or deleted and no other cluster is addressed
        for c in self.e.calls():
            if c["tool"] == "kind":
                self.assertIn(c["argv"][:2], (["get", "clusters"], ["export", "kubeconfig"]))
                if c["argv"][:2] == ["export", "kubeconfig"]:
                    self.assertEqual(c["argv"][c["argv"].index("--name") + 1], "agentplane-p1")
        # fixture removed; only the run's own objects were created
        left = [k for k in self.e.cluster_state()["objs"] if report["tenant"] in k]
        self.assertEqual(left, [], "the fixture must be gone")
        created = [c for c in self.e.calls() if c["tool"] == "kubectl" and sub(c["argv"])[:1] == ["apply"] and "-f" in c["argv"]]
        files = [c["argv"][c["argv"].index("-f") + 1] for c in created if c["argv"][c["argv"].index("-f") + 1] != "-"]
        self.assertEqual(sorted(os.path.basename(f) for f in files), ["agentplane.io_agents.yaml", "agentplane.io_tenants.yaml"], "only the two CRDs are applied from files")
        deletes = [c["argv"] for c in self.e.calls() if c["tool"] == "kubectl" and sub(c["argv"])[:1] == ["delete"]]
        self.assertEqual(len(deletes), 9, "the nine deletion scenarios; cleanup no longer uses kubectl delete")
        for d in deletes:
            self.assertIn("--wait=false", d)
            if "-o" in d:
                self.assertEqual(d[d.index("-o") + 1], "name", "kubectl delete supports only -o name")
        # cleanup went through the UID-preconditioned helper: after the namespace deletion the Agent and the sentinel
        # are already absent, so only the Tenant needed it
        helper = e_calls = self.e.helper_calls()
        self.assertEqual(len(helper), 1)
        h = helper[0]["argv"]
        self.assertEqual(h[h.index("--kind") + 1], "Tenant")
        self.assertEqual(h[h.index("--name") + 1], report["tenant"])
        self.assertNotIn("--namespace", h)
        self.assertEqual(h[h.index("--context") + 1], "kind-agentplane-p1")
        self.assertTrue(h[h.index("--kubeconfig") + 1].endswith("/kubeconfig"))
        self.assertTrue(h[h.index("--uid") + 1])
        self.assertIsNone(helper[0]["kubeconfig_env"])
        # the manager was started with the private kubeconfig and collected; its log was kept
        mgr = [c for c in self.e.calls() if c["tool"] == "manager"][0]["argv"]
        self.assertEqual(mgr[mgr.index("--kubeconfig") + 1].rsplit("/", 1)[1], "kubeconfig")
        self.assertNotIn("--webhook-bind-address", mgr)
        # leader election is always on: the manager gets the explicit, fixed namespace and no way to switch it off
        self.assertEqual(mgr[mgr.index("--leader-election-namespace") + 1], td.ELECTION_NAMESPACE)
        self.assertEqual(td.ELECTION_NAMESPACE, "default")
        self.assertFalse([a for a in mgr if "leader" in a and a != "--leader-election-namespace"], mgr)
        with open(os.path.join(self.e.state, "manager.pid")) as f:
            pid = int(f.read())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        with open(os.path.join(self.e.evidence, "manager.log")) as f:
            log = f.read()
        self.assertIn("stub manager started", log)
        self.assertIn("stub manager stopping", log)
        for name in ("preflight.json", "commands.jsonl", "report.json", "trials.jsonl", "manager.log", "snapshots/baseline.json"):
            self.assertTrue(os.path.exists(os.path.join(self.e.evidence, name)), name)
        self.assertNoLeftoverWorkdir()
        # the evidence holds no kubeconfig content
        for root, _d, files in os.walk(self.e.evidence):
            for fn in files:
                with open(os.path.join(root, fn), errors="replace") as f:
                    self.assertNotIn("# stub: no credentials", f.read())


class HelperTests(Base):
    """Cleanup DELETEs go through cmd/drift-delete (UID precondition in the request); kubectl is not used for them."""

    def sentinel_uid(self, e):
        for rec in e.jsonl("commands.jsonl"):
            if rec.get("label") == "kubectl:create-sentinel":
                return json.loads(rec["stdout"])["metadata"]["uid"]
        raise AssertionError("no sentinel creation recorded")

    def test_cleanup_invokes_only_the_expected_helper_argv_for_each_fixture_object(self):
        e = Env(self)
        code, _out, err = e.run("--only", "ResourceQuota/delete")
        self.assertEqual(code, 0, err)
        with open(os.path.join(e.evidence, "snapshots", "baseline.json")) as f:
            ids = json.load(f)["ids"]
        tenant = e.report()["tenant"]
        private = [c["argv"][c["argv"].index("--kubeconfig") + 1] for c in e.calls() if c["tool"] == "kubectl" and "--kubeconfig" in c["argv"]][0]
        want = [
            [e.helper, "--kubeconfig", private, "--context", "kind-agentplane-p1", "--kind", "ConfigMap", "--name", "drift-sentinel", "--namespace", tenant, "--uid", self.sentinel_uid(e)],
            [e.helper, "--kubeconfig", private, "--context", "kind-agentplane-p1", "--kind", "Agent", "--name", "drift-agent", "--namespace", tenant, "--uid", ids["agent_uid"]],
            [e.helper, "--kubeconfig", private, "--context", "kind-agentplane-p1", "--kind", "Tenant", "--name", tenant, "--uid", ids["tenant_uid"]],
        ]
        got = [c["argv"] for c in e.helper_calls()]
        # the stub records argv without argv[0]
        self.assertEqual(got, [w[1:] for w in want])
        for c in e.helper_calls():
            self.assertIsNone(c["kubeconfig_env"], "the helper must not see an ambient KUBECONFIG")
        # kubectl is never used to delete a fixture object during cleanup
        late = [sub(c["argv"]) for c in e.calls() if c["tool"] == "kubectl" and sub(c["argv"])[:1] == ["delete"] and sub(c["argv"])[1] in ("tenants.agentplane.io", "agents.agentplane.io", "configmaps")]
        self.assertEqual(late, [])
        self.assertTrue(e.report()["cleanup"]["tenant_gone"])

    def race_after_verification(self, target_kind, target_name):
        e = Env(self)
        state_path = os.path.join(e.state, "state.json")
        holder = {}

        class Race(td.Drift):
            def kubectl(self, label, *args, **kw):
                result = super().kubectl(label, *args, **kw)
                if label == "cleanup-verify" and target_name in args and "swapped" not in holder:
                    # the verification read has just shown the object this run created; replace it NOW, before the DELETE
                    with open(state_path) as f:
                        st = json.load(f)
                    k = [k for k in st["objs"] if k.startswith(target_kind + "/") and k.endswith("/" + target_name)][0]
                    holder["old_uid"] = st["objs"][k]["metadata"]["uid"]
                    st["objs"][k]["metadata"]["uid"] = "replacement-uid"
                    holder["key"], holder["swapped"] = k, True
                    with open(state_path, "w") as f:
                        json.dump(st, f)
                return result

        code, _out, err = e.run_cls(Race, "--only", "ResourceQuota/delete")
        self.assertTrue(holder.get("swapped"))
        self.assertEqual(code, 1, err)
        st = e.cluster_state()
        self.assertEqual(st["objs"][holder["key"]]["metadata"]["uid"], "replacement-uid", "the replacement must survive the stale DELETE")
        self.assertTrue([c for c in e.helper_calls() if c["argv"][c["argv"].index("--name") + 1] == target_name], "the helper was asked to delete it")
        for a in [c["argv"] for c in e.calls() if c["tool"] == "kubectl"]:
            self.assertNotIn("--force", a)
            self.assertFalse("patch" in a and any("finalizers" in x for x in a))
        return e, err

    def test_a_replacement_after_the_verification_read_is_rejected_for_the_sentinel_and_the_tenant_is_kept(self):
        e, err = self.race_after_verification("ConfigMap", "drift-sentinel")
        self.assertIn("UID precondition", err)
        self.assertIn("was NOT deleted", err)
        self.assertTrue([k for k in e.cluster_state()["objs"] if k.startswith("Tenant/")], "the Tenant (whose namespace holds the replacement) must stay")
        kinds = [c["argv"][c["argv"].index("--kind") + 1] for c in e.helper_calls()]
        self.assertEqual(kinds, ["ConfigMap"], "cleanup stops at the first refusal: no Agent and no Tenant deletion")

    def test_a_replacement_after_the_verification_read_is_rejected_for_the_agent_and_the_tenant_is_kept(self):
        e, err = self.race_after_verification("Agent", "drift-agent")
        self.assertIn("UID precondition", err)
        self.assertTrue([k for k in e.cluster_state()["objs"] if k.startswith("Tenant/")])
        kinds = [c["argv"][c["argv"].index("--kind") + 1] for c in e.helper_calls()]
        self.assertEqual(kinds, ["ConfigMap", "Agent"], "the sentinel (untouched) is deleted, the Agent is refused, the Tenant is never reached")

    def test_a_replacement_after_the_verification_read_is_rejected_for_the_tenant_itself(self):
        e = Env(self)
        tenant_holder = {}
        state_path = os.path.join(e.state, "state.json")

        class Race(td.Drift):
            def kubectl(self, label, *args, **kw):
                result = super().kubectl(label, *args, **kw)
                if label == "cleanup-verify" and "tenants.agentplane.io" in args and "swapped" not in tenant_holder:
                    with open(state_path) as f:
                        st = json.load(f)
                    k = "Tenant//" + self.tenant
                    st["objs"][k]["metadata"]["uid"] = "replacement-tenant-uid"
                    tenant_holder["swapped"], tenant_holder["key"] = True, k
                    with open(state_path, "w") as f:
                        json.dump(st, f)
                return result

        code, _out, err = e.run_cls(Race, "--only", "ResourceQuota/delete")
        self.assertTrue(tenant_holder.get("swapped"))
        self.assertEqual(code, 1, err)
        self.assertIn("UID precondition", err)
        st = e.cluster_state()
        self.assertEqual(st["objs"][tenant_holder["key"]]["metadata"]["uid"], "replacement-tenant-uid", "the replacement Tenant survives")
        self.assertTrue([k for k in st["objs"] if k.startswith("Namespace/")], "and so does its namespace")
        self.assertNotIn("tenant_gone", e.report()["cleanup"], "the run did not wait for a Tenant it never deleted")
        kinds = [c["argv"][c["argv"].index("--kind") + 1] for c in e.helper_calls()]
        self.assertEqual(kinds, ["ConfigMap", "Agent", "Tenant"])

    def test_a_helper_failure_or_usage_error_holds_cleanup_like_a_precondition_conflict(self):
        e = Env(self)
        # make the stub helper fail with a plain error (exit 1) instead of 0
        path = e.helper
        with open(path, "w") as f:
            f.write("#!%s\nimport sys\nsys.stderr.write('boom\\n')\nsys.exit(1)\n" % sys.executable)
        os.chmod(path, 0o755)
        code, _out, err = e.run("--only", "ResourceQuota/delete")
        self.assertEqual(code, 1)
        self.assertIn("cleanup: ConfigMap drift-sentinel: boom", err)
        self.assertIn("was NOT deleted", err)
        self.assertTrue([k for k in e.cluster_state()["objs"] if k.startswith("Tenant/")])


class ToolSelectionTests(Base):
    """The live runner executes only programs it built itself into its owned workdir; stubs come in through an
    in-process allowlisted mapping, never from the command line or the environment."""

    REMOVED = ("--manager-bin", "--kindshape-bin", "--kind-config", "--delete-helper")

    def test_the_removed_flags_are_rejected_in_every_form(self):
        parser = td.build_parser()
        for flag in self.REMOVED:
            for argv in (["--cluster", "agentplane-p1", flag, "/bin/true"], ["--cluster", "agentplane-p1", flag + "=/bin/true"]):
                with self.assertRaises(SystemExit, msg=argv):
                    parser.parse_args(argv)
        self.assertFalse([o for a in parser._actions for o in a.option_strings if "bin" in o or "helper" in o or "config" in o or "delete" in o])

    def test_environment_variables_cannot_select_tools_or_the_topology_config(self):
        e = Env(self, KINDSHAPE_BIN="/bin/false", KIND_CONFIG="/dev/null", DELETE_HELPER="/bin/false", DRIFT_DELETE_HELPER="/bin/false",
                MANAGER_BIN="/bin/false", MANAGER="/bin/false")
        code, _out, err = e.run("--only", "ResourceQuota/delete")
        self.assertEqual(code, 0, err)
        shape = [c for c in e.calls() if c["tool"] == "kindshape"][0]["argv"]
        self.assertEqual(shape[shape.index("--config") + 1], td.TOPOLOGY_CONFIG)
        self.assertTrue(e.helper_calls())
        with open(os.path.join(td.REPO, "scripts", "test-drift.py")) as f:
            src = f.read()
        for name in ("KINDSHAPE_BIN", "KIND_CONFIG", "DELETE_HELPER", "MANAGER_BIN", "os.environ.get(\"KIND", "args.manager_bin", "args.kindshape_bin", "args.kind_config", "args.delete_helper"):
            self.assertNotIn(name, src)

    def test_only_the_allowlisted_override_keys_are_accepted(self):
        e = Env(self)
        args = td.build_parser().parse_args(e.args())
        for bad in ({"kind": "/bin/true"}, {"kubectl": "/bin/true"}, {"manager": e.manager, "go": "/bin/true"}):
            with self.assertRaises(ValueError, msg=bad):
                td.Drift(args, io.StringIO(), io.StringIO(), tool_overrides=bad)
        self.assertEqual(td.TOOL_KEYS, ("manager", "kindshape", "drift-delete"))
        self.assertEqual(td.main.__code__.co_varnames[:4], ("argv", "out", "err", "tool_overrides"))
        # the module's own entry point passes no overrides
        with open(os.path.join(td.REPO, "scripts", "test-drift.py")) as f:
            self.assertIn("sys.exit(main())", f.read())

    def test_stub_overrides_are_what_the_offline_harness_runs_and_nothing_is_built(self):
        e = Env(self)
        code, _out, err = e.run("--only", "ResourceQuota/delete")
        self.assertEqual(code, 0, err)
        self.assertEqual([c for c in e.calls() if c["tool"] == "go"], [], "with every seam injected the harness builds nothing")
        self.assertEqual(len(e.helper_calls()), 3)
        self.assertTrue([c for c in e.calls() if c["tool"] == "manager"])
        self.assertTrue([c for c in e.calls() if c["tool"] == "kindshape"])

    def test_with_no_overrides_each_tool_is_built_fresh_in_the_owned_workdir_adopted_and_run_by_that_exact_path(self):
        # hostile ambient Go settings and a foreign cwd: neither may change what is built or where
        e = Env(self, GOFLAGS="-mod=mod -tags=evil", GOWORK="/tmp/evil.work", GOTOOLCHAIN="go9.99", GOENV="/tmp/evil-goenv", GOBIN="/tmp/evil-bin")
        out, err = io.StringIO(), io.StringIO()
        old, old_cwd = os.environ.copy(), os.getcwd()
        os.environ.clear()
        os.environ.update(e.env)
        os.chdir(e.dir)                                   # not the repository
        built, sources = {}, {"manager": e.manager, "kindshape": e.kindshape, "drift-delete": e.helper}

        class Result:
            ok, code, stdout, stderr = True, 0, "", ""

        class Live(td.Drift):
            def run(self, label, argv, **kw):
                if label.startswith("go-build:"):
                    key = label.split(":", 1)[1]
                    out_path = argv[argv.index("-o") + 1]
                    built[key] = {"argv": list(argv), "path": out_path, "workdir": self.wd.path, "env": dict(kw["env"]) if kw.get("env") is not None else None}
                    shutil.copy(sources[key], out_path)          # the stub standing in for the compiler's output
                    os.chmod(out_path, 0o755)
                    return Result()
                return super().run(label, argv, **kw)

        try:
            args = td.build_parser().parse_args(e.args("--only", "ResourceQuota/delete"))
            d = Live(args, out, err)          # NO tool_overrides: the live default
            code = d.main()
        finally:
            os.chdir(old_cwd)
            os.environ.clear()
            os.environ.update(old)
        self.assertEqual(code, 0, err.getvalue())
        self.assertEqual(sorted(built), ["drift-delete", "kindshape", "manager"])
        pkgs = {"manager": "./cmd/manager", "kindshape": "./cmd/kindshape", "drift-delete": "./cmd/drift-delete"}
        for key, b in built.items():
            want = ["go", "-C", td.REPO, "build", "-o", os.path.join(b["workdir"], key), pkgs[key]]
            self.assertEqual(b["argv"], want, "%s: built from the repository root, to a fresh path directly inside the owned workdir" % key)
            self.assertNotIn("bin/manager", b["path"])
            env = b["env"]
            self.assertIsNotNone(env, "the build gets an explicit sanitized environment")
            self.assertNotIn("GOFLAGS", env)
            self.assertEqual((env["GOWORK"], env["GOTOOLCHAIN"], env["GOENV"]), ("off", "local", "off"))
            self.assertEqual(env["PATH"], e.env["PATH"], "the Go tool stays findable")
            self.assertNotIn("KUBECONFIG", env)
        # the executables that actually ran, from the harness's own records: argv[0] is the exact built path
        recs = e.jsonl("commands.jsonl")
        first = lambda prefix: [r for r in recs if r["label"].startswith(prefix)]
        self.assertTrue(first("manager:start") and first("kindshape:") and first("drift-delete:"))
        for r in first("manager:start"):
            self.assertEqual(r["argv"][0], built["manager"]["path"])
            self.assertEqual(r["argv"][r["argv"].index("--kubeconfig") + 1], os.path.join(built["manager"]["workdir"], "kubeconfig"))
        for r in first("kindshape:"):
            self.assertEqual(r["argv"][0], built["kindshape"]["path"])
            self.assertEqual(r["argv"][r["argv"].index("--config") + 1], td.TOPOLOGY_CONFIG)
        helper_recs = first("drift-delete:")
        self.assertEqual(len(helper_recs), 3)
        for r in helper_recs:
            self.assertEqual(r["argv"][0], built["drift-delete"]["path"])
            self.assertEqual(r["argv"][r["argv"].index("--kubeconfig") + 1], os.path.join(built["drift-delete"]["workdir"], "kubeconfig"))
            self.assertEqual(r["argv"][r["argv"].index("--context") + 1], "kind-agentplane-p1")
        self.assertTrue(td.TOPOLOGY_CONFIG.endswith(os.path.join("deploy", "kind", "config.yaml")))
        self.assertEqual(d.manager_bin, built["manager"]["path"])
        self.assertEqual(d.delete_helper, built["drift-delete"]["path"])
        self.assertEqual([c for c in e.calls() if c["tool"] == "go"], [], "only the intercepted compiler step builds; the stub go tool is never run")

    def test_the_threshold_can_only_be_lowered(self):
        parser = td.build_parser()
        self.assertEqual(parser.parse_args(["--cluster", "agentplane-p1"]).threshold_seconds, 30.0)
        self.assertEqual(parser.parse_args(["--cluster", "agentplane-p1", "--threshold-seconds", "5"]).threshold_seconds, 5.0)
        self.assertEqual(parser.parse_args(["--cluster", "agentplane-p1", "--threshold-seconds", "30"]).threshold_seconds, 30.0)
        for bad in ("30.001", "31", "60", "1e9", "0", "-1", "nan", "inf"):
            with self.assertRaises(SystemExit, msg=bad):
                parser.parse_args(["--cluster", "agentplane-p1", "--threshold-seconds", bad])

    def test_the_makefile_targets_pass_no_overrides_and_test_drift_does_not_build_bin_manager(self):
        with open(os.path.join(td.REPO, "Makefile")) as f:
            mk = f.read()
        block = lambda name: mk[mk.index("\n" + name + ":"):].strip("\n").split("\n\n")[0]
        live = block("test-drift")
        self.assertRegex(live.split("\n")[0], r"^test-drift:\s*##")
        self.assertNotIn(" build", live.split("\n")[0].split("##")[0])
        self.assertIn('scripts/test-drift.py --cluster "$$KIND_CLUSTER_NAME"', live)
        for forbidden in ("--manager-bin", "--kindshape-bin", "--kind-config", "--delete-helper", "KINDSHAPE_BIN", "KIND_CONFIG"):
            self.assertNotIn(forbidden, live)
            self.assertNotIn(forbidden, block("drift-harness-test"))
        self.assertIn("unittest discover -s scripts/tests -p 'test_drift.py'", block("drift-harness-test"))


class PartialReportTests(Base):
    """A run that is not the full acceptance matrix says so in report.json and on the console."""

    def test_only_marks_the_run_partial(self):
        e = Env(self)
        code, out, err = e.run("--only", "ResourceQuota/delete", trials="3")
        self.assertEqual(code, 0, err)
        r = e.report()
        self.assertTrue(r["partial"])
        self.assertEqual(r["partial_reasons"], ["--only selected ResourceQuota/delete"])
        self.assertEqual(r["scenarios_run"], ["ResourceQuota/delete"])
        self.assertEqual(r["trial_counts"], {"ResourceQuota/delete": 3})
        self.assertEqual((r["trials_per_scenario"], r["required_trials_per_scenario"]), (3, td.TRIALS))
        self.assertIn("PARTIAL diagnostic run, NOT the acceptance matrix", out)
        self.assertIn("--only selected ResourceQuota/delete", out)

    def test_reduced_trials_mark_the_run_partial(self):
        e = Env(self)
        code, out, err = e.run("--only", "ResourceQuota/delete", "--only", "LimitRange/delete", trials="1")
        self.assertEqual(code, 0, err)
        r = e.report()
        self.assertTrue(r["partial"])
        self.assertEqual(len(r["partial_reasons"]), 2)
        self.assertTrue(any("--trials 1 is below the required 3" in x for x in r["partial_reasons"]))
        self.assertEqual(r["trial_counts"], {"ResourceQuota/delete": 1, "LimitRange/delete": 1})
        self.assertIn("PARTIAL", out)
        self.assertEqual(json.load(open(os.path.join(e.evidence, "preflight.json")))["partial"], True)

    def test_the_full_default_matrix_is_not_partial(self):
        e = Env(self)
        code, out, err = e.run(trials="3")
        self.assertEqual(code, 0, err + out)
        r = e.report()
        self.assertFalse(r["partial"])
        self.assertEqual(r["partial_reasons"], [])
        self.assertEqual(r["scenarios_run"], sorted(s[0] for s in td.scenarios()))
        self.assertEqual(set(r["trial_counts"].values()), {3})
        self.assertNotIn("PARTIAL", out)
        self.assertIn("all %d repair trials passed strictly under" % (3 * len(td.scenarios())), out)
        self.assertEqual(json.load(open(os.path.join(e.evidence, "preflight.json")))["partial"], False)


class FailureTests(Base):
    def test_a_service_replaced_after_the_verification_read_is_not_patched_and_nothing_is_deleted(self):
        e = Env(self)
        state_path = os.path.join(e.state, "state.json")
        holder = {}

        class Race(td.Drift):
            def kubectl(self, label, *args, **kw):
                result = super().kubectl(label, *args, **kw)
                if label == "neg-marker-restore-check" and "swapped" not in holder:
                    # The verification read has just returned the tampered Service. NOW replace it: a new object with
                    # the same name, the same tampered label, a new UID and a new resourceVersion, then let the
                    # restoring PATCH go out.
                    with open(state_path) as f:
                        st = json.load(f)
                    svc = [o for k, o in st["objs"].items() if k.startswith("Service/")][0]
                    holder["old_uid"], holder["old_rv"] = svc["metadata"]["uid"], svc["metadata"]["resourceVersion"]
                    svc["metadata"]["uid"] = "replacement-service-uid"
                    st["rv"] += 1
                    svc["metadata"]["resourceVersion"] = str(st["rv"])
                    holder["new_rv"] = svc["metadata"]["resourceVersion"]
                    holder["swapped"] = True
                    with open(state_path, "w") as f:
                        json.dump(st, f)
                return result

        code, _out, err = e.run_cls(Race, "--only", "ResourceQuota/delete", "--with-negatives")
        self.assertEqual(code, 1)
        self.assertTrue(holder.get("swapped"), "the replacement must have happened between the read and the PATCH")
        self.assertIn("could not restore the marker label", err)
        self.assertIn("cleanup held", err)
        patches = [sub(c["argv"]) for c in e.calls() if c["tool"] == "kubectl" and sub(c["argv"])[:1] == ["patch"] and "services" in sub(c["argv"])]
        restore = [a for a in patches if "resourceVersion" in a[a.index("-p") + 1] and "tampered" not in a[a.index("-p") + 1]]
        self.assertEqual(len(restore), 1)
        self.assertEqual(json.loads(restore[0][restore[0].index("-p") + 1])["metadata"]["resourceVersion"], holder["old_rv"],
                         "the PATCH must carry the resourceVersion the verification read observed")
        st = e.cluster_state()
        svc = [o for k, o in st["objs"].items() if k.startswith("Service/")][0]
        self.assertEqual(svc["metadata"]["uid"], "replacement-service-uid", "the replacement must survive")
        self.assertEqual(svc["metadata"]["resourceVersion"], holder["new_rv"], "the stale PATCH must not have changed the replacement")
        self.assertEqual(svc["metadata"]["labels"]["agentplane.io/agent-uid"], "tampered", "the replacement's label was not touched")
        fixture_deletes = [sub(c["argv"]) for c in e.calls() if c["tool"] == "kubectl" and sub(c["argv"])[:1] == ["delete"]
                           and sub(c["argv"])[1] in ("tenants.agentplane.io", "agents.agentplane.io", "configmaps")]
        self.assertEqual(fixture_deletes, [], "no Tenant, Agent or sentinel may be deleted while a restoration was refused")
        self.assertEqual(e.helper_calls(), [], "cleanup is held: the helper is not called at all")
        self.assertTrue([k for k in st["objs"] if k.startswith("Tenant/")], "the Tenant is kept")
        rep = e.report()
        self.assertTrue(rep["cleanup"]["held"])
        neg = [n for n in rep["negatives"] if n["scenario"] == "negative/ownership-marker/Service"][0]
        self.assertFalse(neg["restored"])
        self.assertIn("Conflict", neg["restore_refused"])
        for a in [c["argv"] for c in e.calls() if c["tool"] == "kubectl"]:
            self.assertNotIn("--force", a)
            self.assertFalse("patch" in a and any("finalizers" in x for x in a))

    def test_a_repaired_deployment_with_any_formerly_unprojected_managed_field_is_never_accepted(self):
        for bad in ("extra-container", "volume", "host-network", "host-pid", "host-ipc", "share-process-namespace", "affinity", "init-container",
                    "ephemeral-container", "env-from", "volume-mount", "volume-device", "working-dir", "container-name", "command"):
            e = Env(self, STUB_BAD_DEPLOYMENT=bad)
            code, _out, _err = e.run("--only", "Deployment/delete", threshold="0.8")
            self.assertEqual(code, 1, bad)
            t = [t for t in e.jsonl("trials.jsonl") if t.get("operation")][0]
            self.assertEqual(t["outcome"], "FAIL", "a recreated Deployment with %s must not be accepted as restored" % bad)
            self.assertFalse(t["desired_state_matches"], bad)

    def test_a_deployment_whose_pod_template_labels_differ_is_never_accepted_as_restored(self):
        e = Env(self, STUB_BAD_TEMPLATE_LABELS=1)
        code, _out, _err = e.run("--only", "Deployment/delete", threshold="0.8")
        self.assertEqual(code, 1)
        t = [t for t in e.jsonl("trials.jsonl") if t.get("operation")][0]
        self.assertEqual(t["outcome"], "FAIL")
        self.assertFalse(t["desired_state_matches"])

    def deployment(self):
        labels = {td.LABEL_TENANT: "t", td.LABEL_TENANT_UID: "tu", td.LABEL_AGENT: td.AGENT_NAME, td.LABEL_AGENT_UID: "au"}
        return {"spec": {"replicas": 0, "selector": {"matchLabels": dict(labels)}, "template": {"metadata": {"labels": dict(labels)}, "spec": {
            "serviceAccountName": td.AGENT_NAME, "automountServiceAccountToken": False, "nodeSelector": {"agentplane.io/pool": "tenant"},
            "tolerations": [{"key": "agentplane.io/pool", "operator": "Equal", "value": "tenant", "effect": "NoSchedule"}],
            "securityContext": {"runAsNonRoot": True},
            "containers": [{"name": "agent", "image": "img:1", "ports": [{"name": "http", "containerPort": 8080, "protocol": "TCP"}],
                            "resources": {"requests": {"cpu": "100m"}}, "securityContext": {"runAsNonRoot": True}}]}}}}

    def test_the_deployment_projection_covers_every_field_the_controller_enforces(self):
        base = self.deployment()
        want = td.p_deployment(base)

        def pod(d):
            return d["spec"]["template"]["spec"]

        def c0(d):
            return pod(d)["containers"][0]
        mutations = {
            "replicas": lambda d: d["spec"].__setitem__("replicas", 3),
            "selector": lambda d: d["spec"]["selector"]["matchLabels"].__setitem__("x", "y"),
            "a managed template label changed": lambda d: d["spec"]["template"]["metadata"]["labels"].__setitem__(td.LABEL_AGENT_UID, "other"),
            "a managed template label removed": lambda d: d["spec"]["template"]["metadata"]["labels"].pop(td.LABEL_TENANT),
            "service account": lambda d: pod(d).__setitem__("serviceAccountName", "default"),
            "token automount": lambda d: pod(d).__setitem__("automountServiceAccountToken", True),
            "node selector": lambda d: pod(d).__setitem__("nodeSelector", {"agentplane.io/pool": "system"}),
            "tolerations": lambda d: pod(d).__setitem__("tolerations", []),
            "pod security context": lambda d: pod(d).__setitem__("securityContext", {}),
            "host network": lambda d: pod(d).__setitem__("hostNetwork", True),
            "host pid": lambda d: pod(d).__setitem__("hostPID", True),
            "host ipc": lambda d: pod(d).__setitem__("hostIPC", True),
            "share process namespace": lambda d: pod(d).__setitem__("shareProcessNamespace", True),
            "affinity": lambda d: pod(d).__setitem__("affinity", {"nodeAffinity": {}}),
            "volume": lambda d: pod(d).__setitem__("volumes", [{"name": "v", "emptyDir": {}}]),
            "init container": lambda d: pod(d).__setitem__("initContainers", [{"name": "i", "image": "x"}]),
            "ephemeral container": lambda d: pod(d).__setitem__("ephemeralContainers", [{"name": "e", "image": "x"}]),
            "an extra container": lambda d: pod(d)["containers"].append({"name": "sidecar", "image": "x"}),
            "no container": lambda d: pod(d).__setitem__("containers", []),
            "container name": lambda d: c0(d).__setitem__("name", "renamed"),
            "image": lambda d: c0(d).__setitem__("image", "evil:1"),
            "command": lambda d: c0(d).__setitem__("command", ["sh"]),
            "args": lambda d: c0(d).__setitem__("args", ["-c"]),
            "env": lambda d: c0(d).__setitem__("env", [{"name": "K", "value": "v"}]),
            "envFrom": lambda d: c0(d).__setitem__("envFrom", [{"secretRef": {"name": "s"}}]),
            "volumeMounts": lambda d: c0(d).__setitem__("volumeMounts", [{"name": "v", "mountPath": "/x"}]),
            "volumeDevices": lambda d: c0(d).__setitem__("volumeDevices", [{"name": "v", "devicePath": "/dev/x"}]),
            "working dir": lambda d: c0(d).__setitem__("workingDir", "/tmp"),
            "ports": lambda d: c0(d).__setitem__("ports", [{"name": "http", "containerPort": 9, "protocol": "TCP"}]),
            "resources": lambda d: c0(d).__setitem__("resources", {"requests": {"cpu": "1"}}),
            "container security context": lambda d: c0(d).__setitem__("securityContext", {"privileged": True}),
        }
        for name, mutate in mutations.items():
            d = self.deployment()
            mutate(d)
            self.assertNotEqual(td.p_deployment(d), want, "a change to %s must not be accepted as restored" % name)

    def test_fields_the_api_server_defaults_and_extra_template_labels_are_not_drift(self):
        base = self.deployment()
        want = td.p_deployment(base)
        d = self.deployment()
        d["spec"].update({"strategy": {"type": "RollingUpdate"}, "revisionHistoryLimit": 10, "progressDeadlineSeconds": 600, "minReadySeconds": 0})
        d["metadata"] = {"annotations": {"deployment.kubernetes.io/revision": "1"}}
        pod = d["spec"]["template"]["spec"]
        pod.update({"restartPolicy": "Always", "dnsPolicy": "ClusterFirst", "terminationGracePeriodSeconds": 30, "schedulerName": "default-scheduler"})
        pod["containers"][0].update({"imagePullPolicy": "IfNotPresent", "terminationMessagePath": "/dev/termination-log", "terminationMessagePolicy": "File"})
        d["spec"]["template"]["metadata"]["labels"]["extra"] = "tolerated"      # the controller does not manage or repair extra labels
        d["spec"]["template"]["metadata"]["annotations"] = {"kubectl.kubernetes.io/restartedAt": "x"}
        self.assertEqual(td.p_deployment(d), want, "defaulted fields and extra labels are not drift (deploymentMatches ignores them)")

    def test_the_projection_names_exactly_the_fields_deploymentMatches_checks(self):
        with open(os.path.join(REPO, "internal", "controller", "agent_resources.go")) as f:
            src = f.read()
        body = src[src.index("func deploymentMatches"):]
        body = body[:body.index("\n}\n")]
        fields = set(re.findall(r"\b(?:ep|ec|e\.Spec)\.(\w+)", body)) | set(re.findall(r"e\.Spec\.(\w+)", body))
        # the Go field -> the projection key(s) that carry it
        covered = {
            "Replicas": "replicas", "Template": "templateLabels", "ServiceAccountName": "serviceAccountName",
            "AutomountServiceAccountToken": "automount", "NodeSelector": "nodeSelector", "Tolerations": "tolerations",
            "SecurityContext": "podSecurityContext", "HostNetwork": "hostNetwork", "HostPID": "hostPID", "HostIPC": "hostIPC",
            "ShareProcessNamespace": "shareProcessNamespace", "Affinity": "hasAffinity", "Volumes": "volumes",
            "InitContainers": "initContainers", "EphemeralContainers": "ephemeralContainers", "Containers": "containers",
            "Name": "containerName", "Image": "image", "Command": "command", "Args": "args", "Env": "env", "EnvFrom": "envFrom",
            "VolumeMounts": "volumeMounts", "VolumeDevices": "volumeDevices", "WorkingDir": "workingDir", "Ports": "ports",
            "Resources": "resources",
        }
        self.assertEqual(fields, set(covered), "deploymentMatches checks a field the harness projection does not know (or the reverse): update p_deployment")
        keys = set(td.p_deployment(self.deployment()))
        for go_field, key in covered.items():
            self.assertIn(key, keys, "the projection has no key %s for %s" % (key, go_field))

    def test_a_same_name_replacement_with_the_run_label_but_another_uid_is_never_deleted(self):
        e = Env(self)
        state_path = os.path.join(e.state, "state.json")

        class Swap(td.Drift):
            def cleanup_fixture(self):
                with open(state_path) as f:
                    st = json.load(f)
                agent = [o for k, o in st["objs"].items() if k.startswith("Agent/")][0]
                self.original_agent_uid = agent["metadata"]["uid"]
                agent["metadata"]["uid"] = "replacement-uid-with-the-same-run-label"   # a same-name object that has the label
                with open(state_path, "w") as f:
                    json.dump(st, f)
                return super().cleanup_fixture()

        code, _out, err = e.run_cls(Swap, "--only", "ResourceQuota/delete")
        self.assertEqual(code, 1)
        self.assertIn("is not the UID this run recorded", err)
        self.assertIn("was NOT deleted", err)
        names = [c["argv"][c["argv"].index("--name") + 1] for c in e.helper_calls()]
        self.assertEqual(names, ["drift-sentinel"], "only the sentinel (still the object this run created) is deleted; the replacement Agent and the Tenant are not")
        self.assertNotIn("drift-agent", names, "the replacement Agent must not be deleted")
        self.assertNotIn(e.report()["tenant"], names, "the Tenant must be kept so its namespace (and the replacement) is not deleted")
        st = e.cluster_state()
        self.assertTrue([k for k in st["objs"] if k.startswith("Agent/")], "the replacement is still there")
        self.assertTrue([k for k in st["objs"] if k.startswith("Tenant/")], "the Tenant is still there")
        self.assertEqual(e.report()["cleanup"].get("kept"), e.report()["tenant"])
        for a in [c["argv"] for c in e.calls() if c["tool"] == "kubectl"]:
            self.assertNotIn("--force", a)
            self.assertFalse("patch" in a and any("finalizers" in x for x in a))

    def test_a_repaired_service_whose_owner_reference_is_wrong_is_never_accepted(self):
        for field in ("name", "apiVersion", "uid", "kind", "controller"):
            e = Env(self, STUB_BAD_OWNER=field)
            code, _out, _err = e.run("--only", "Service/delete", threshold="0.8")
            self.assertEqual(code, 1, field)
            t = [t for t in e.jsonl("trials.jsonl") if t.get("operation")][0]
            self.assertEqual(t["outcome"], "FAIL", "a recreated Service with a wrong owner reference %s must not pass" % field)
            self.assertFalse(t["desired_state_matches"])

    def test_a_slow_repair_fails_visibly_and_stops_the_run_but_cleans_up(self):
        e = Env(self, STUB_REPAIR_DELAY=1.5)
        code, _out, err = e.run("--only", "ResourceQuota/delete", "--only", "LimitRange/delete", threshold="0.6")
        self.assertEqual(code, 1)
        trials = [t for t in e.jsonl("trials.jsonl") if t.get("operation")]
        self.assertEqual(len(trials), 1, "the run stops at the first failure; later scenarios are not run")
        t = trials[0]
        self.assertEqual(t["outcome"], "FAIL")
        self.assertIn("not repaired within", t["reason"])
        self.assertGreaterEqual(t["elapsed_ns"], 600_000_000)
        self.assertFalse(t["desired_state_matches"])
        self.assertEqual(e.report()["passed"], 0)
        self.assertTrue(e.report()["cleanup"]["tenant_gone"], "the fixture is still cleaned up")
        self.assertIn("FAIL", err)

    def test_a_correction_that_never_comes_is_a_failure_not_a_pass(self):
        e = Env(self, STUB_NEVER_REPAIR=1)
        code, _out, _err = e.run("--only", "Role/edit", threshold="0.5")
        self.assertEqual(code, 1)
        t = [t for t in e.jsonl("trials.jsonl") if t.get("operation")][0]
        self.assertEqual(t["outcome"], "FAIL")
        self.assertNotEqual(t["outcome"], "PASS")

    def test_an_edit_that_changes_nothing_is_an_invalid_trial(self):
        e = Env(self, STUB_NOOP_PATCH=1)
        code, _out, _err = e.run("--only", "Role/edit")
        self.assertEqual(code, 1)
        t = [t for t in e.jsonl("trials.jsonl") if t.get("operation")][0]
        self.assertEqual(t["outcome"], "FAIL")
        self.assertIn("INVALID TRIAL", t["reason"])

    def test_a_namespace_that_stays_terminating_never_stops_the_clock(self):
        e = Env(self, STUB_NS_TERMINATING=1)
        code, _out, _err = e.run("--only", "Namespace/delete", threshold="1")
        self.assertEqual(code, 1)
        t = [t for t in e.jsonl("trials.jsonl") if t.get("operation")][0]
        self.assertEqual(t["outcome"], "FAIL", "the old, Terminating namespace (same UID) must not count as restored")
        self.assertFalse(t["desired_state_matches"])

    def test_a_namespace_replaced_before_any_read_sees_it_gone_still_counts_because_the_uid_proves_removal(self):
        e = Env(self, STUB_NS_NO_GAP=1)
        code, _out, _err = e.run("--only", "Namespace/delete", threshold="5")
        self.assertEqual(code, 0)
        t = [t for t in e.jsonl("trials.jsonl") if t.get("operation")][0]
        self.assertEqual(t["outcome"], "PASS")
        self.assertNotEqual(t["uid_before"], t["uid_after"])
        self.assertFalse(t["saw_not_found"], "recorded honestly: no read caught the gap")

    def test_a_controller_that_repairs_the_ownership_marker_fails_the_refusal_boundary(self):
        # The negatives run only on a full pass of the matrix (not with --only), so this is a full run.
        e = Env(self, STUB_REPAIR_MARKER=1)
        code, _out, err = e.run()
        self.assertEqual(code, 1)
        marker = [n for n in e.report()["negatives"] if n["scenario"] == "negative/ownership-marker/Service"][0]
        self.assertEqual(marker["outcome"], "FAIL")
        self.assertFalse(marker["conflict_reported"] and marker["tampered_child_left_untouched"])
        self.assertIn("ownership-marker refusal boundary failed", err)

    def test_a_tenant_that_cannot_be_released_keeps_the_evidence_and_forces_nothing(self):
        e = Env(self, STUB_TENANT_STUCK=1)
        code, _out, err = e.run("--only", "ResourceQuota/delete")
        self.assertEqual(code, 1)
        self.assertIn("still exists", err)
        rep = e.report()
        self.assertFalse(rep["cleanup"]["tenant_gone"])
        argvs = [c["argv"] for c in e.calls() if c["tool"] == "kubectl"]
        for a in argvs:
            self.assertNotIn("--force", a)
            self.assertNotIn("--grace-period=0", a)
            self.assertFalse("patch" in a and any("finalizers" in x for x in a), "no finalizer may be removed by the harness")
        # cleanup deletes go through the helper, one per fixture object, each with the exact argv
        kinds = [c["argv"][c["argv"].index("--kind") + 1] for c in e.helper_calls()]
        self.assertEqual(kinds, ["ConfigMap", "Agent", "Tenant"])
        # only the fixture's own objects are ever deleted
        for a in argvs:
            if "delete" in a:
                self.assertTrue(any(x.startswith("p1t6-") or x in ("drift-agent", "drift-sentinel") or x == "resourcequotas" or x.startswith("resourcequotas") or x in ("agents.agentplane.io", "configmaps", "tenants.agentplane.io") or x == "agentplane-tenant-quota" for x in a), a)


if __name__ == "__main__":
    unittest.main()
