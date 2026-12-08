"""Offline tests for P1-T8 chart validation and NetworkPolicy test assumptions."""

import os
import sys
import unittest
import io
import json
import importlib.util
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, os.path.join(REPO, "scripts"))
import check_cilium_chart  # noqa: E402
_SPEC = importlib.util.spec_from_file_location("test_network_policy_runner", os.path.join(REPO, "scripts", "test-network-policy.py"))
runner = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(runner)
FIXTURES = os.path.join(HERE, "fixtures", "network-policy")

AGENT_IMAGE = next(image for image in check_cilium_chart.EXPECTED_IMAGES if "/cilium:" in image)
OPERATOR_IMAGE = next(image for image in check_cilium_chart.EXPECTED_IMAGES if "/operator-generic:" in image)


def rendered(agent_image=AGENT_IMAGE, operator_image=OPERATOR_IMAGE, extra_resource=""):
    return """apiVersion: apps/v1
kind: DaemonSet
metadata:
  name: cilium
spec:
  template:
    spec:
      containers:
      - name: cilium-agent
        image: %s
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: cilium-operator
spec:
  replicas: 1
  template:
    spec:
      containers:
      - name: cilium-operator
        image: %s
%s
""" % (agent_image, operator_image, extra_resource)


class CiliumChartValidationTests(unittest.TestCase):
    def test_accepts_the_two_exact_pinned_images_and_one_operator(self):
        self.assertEqual(check_cilium_chart.validate(rendered()), [])

    def test_rejects_an_unpinned_or_unapproved_image(self):
        errors = check_cilium_chart.validate(rendered(agent_image="quay.io/cilium/cilium:v1.20.5"))
        self.assertTrue(any("unapproved or unpinned" in error for error in errors), errors)

    def test_rejects_missing_required_image(self):
        errors = check_cilium_chart.validate(rendered(operator_image=AGENT_IMAGE))
        self.assertTrue(any("required pinned image" in error for error in errors), errors)

    def test_rejects_multiple_operator_replicas(self):
        errors = check_cilium_chart.validate(rendered().replace("replicas: 1", "replicas: 2"))
        self.assertTrue(any("exactly one replica" in error for error in errors), errors)

    def test_rejects_standalone_hubble_or_envoy_resources(self):
        extra = "---\napiVersion: apps/v1\nkind: DaemonSet\nmetadata:\n  name: cilium-envoy\n"
        errors = check_cilium_chart.validate(rendered(extra_resource=extra))
        self.assertTrue(any("standalone Hubble/Envoy" in error for error in errors), errors)

    def test_rejects_empty_or_image_free_render(self):
        errors = check_cilium_chart.validate("apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: empty\n")
        self.assertTrue(any("no image references" in error for error in errors), errors)


class HarnessBoundaryTests(unittest.TestCase):
    def test_cli_accepts_only_the_dedicated_cluster(self):
        args = runner.build_parser().parse_args(["--cluster", runner.AUTHORIZED_CLUSTER])
        self.assertEqual(args.cluster, "agentplane-p1-netpol")
        for argv in ([], ["--cluster", "agentplane-p1"], ["--cluster", "agentplane-p1-exit"]):
            with self.subTest(argv=argv), self.assertRaises(SystemExit):
                runner.build_parser().parse_args(argv)

    def test_absent_gate_refuses_only_a_present_authorized_name(self):
        runner.require_cluster_absent("agentplane\nagentplane-p1\nagentplane-p1-exit\n")
        with self.assertRaisesRegex(runner.RunError, "already exists"):
            runner.require_cluster_absent("agentplane-p1-netpol\n")

    def test_private_kubeconfig_must_be_single_context_and_expected_name(self):
        cfg = {"current-context": runner.CONTEXT,
               "contexts": [{"name": runner.CONTEXT, "context": {"cluster": runner.CONTEXT, "user": "u"}}],
               "clusters": [{"name": runner.CONTEXT, "cluster": {"server": "https://127.0.0.1:6443"}}],
               "users": [{"name": "u", "user": {"token": "redacted"}}]}
        self.assertEqual(runner.verify_private_kubeconfig_view(json.dumps(cfg)),
                         {"context": runner.CONTEXT, "contexts": 1, "clusters": 1, "users": 1})
        cfg["contexts"].append(dict(cfg["contexts"][0], name="foreign"))
        with self.assertRaisesRegex(runner.RunError, "exactly one"):
            runner.verify_private_kubeconfig_view(json.dumps(cfg))

    def test_docker_endpoint_must_be_local_unix_socket(self):
        self.assertTrue(runner.is_local_docker_endpoint("unix:///var/run/docker.sock"))
        for endpoint in ("tcp://127.0.0.1:2375", "unix://remote/path", "unix:///tmp/../remote.sock", ""):
            with self.subTest(endpoint=endpoint):
                self.assertFalse(runner.is_local_docker_endpoint(endpoint))

    def test_node_gate_checks_version_readiness_pool_labels_and_count(self):
        with open(os.path.join(FIXTURES, "nodes.json"), encoding="utf-8") as stream:
            doc = json.load(stream)
        nodes = doc["items"]
        self.assertEqual(set(runner.parse_nodes(json.dumps(doc))), {"control-plane", "system", "tenant"})
        nodes[2]["status"]["conditions"][0]["status"] = "False"
        with self.assertRaisesRegex(runner.RunError, "not Ready"):
            runner.parse_nodes(json.dumps({"items": nodes}))
        nodes[2]["status"]["conditions"][0]["status"] = "True"
        nodes[2]["spec"]["taints"] = []
        with self.assertRaisesRegex(runner.RunError, "NoSchedule taint"):
            runner.parse_nodes(json.dumps({"items": nodes}))
        with self.assertRaisesRegex(runner.RunError, "exactly three"):
            runner.parse_nodes(json.dumps({"items": nodes[:2]}))
        self.assertTrue(runner.kernel_at_least_510("6.12.1-linuxkit"))
        self.assertTrue(runner.kernel_at_least_510("5.10.0"))
        self.assertFalse(runner.kernel_at_least_510("5.9.99"))

    def test_cilium_readiness_requires_pinned_spec_running_container_and_runtime_image_id(self):
        # Runtime IDs are distinct from the pinned OCI index digests, as containerd reports them.
        digest = "sha256:" + "a" * 64
        operator_digest = "sha256:" + "b" * 64
        self.assertNotIn(digest, runner.AGENT_IMAGE)
        self.assertNotIn(operator_digest, runner.OPERATOR_IMAGE)
        nodes = ["cp", "system", "tenant"]
        daemonset = {"status": {"desiredNumberScheduled": 3, "numberReady": 3}}
        agent_pods = {"items": [{"metadata": {"name": "cilium-" + node},
                                 "spec": {"nodeName": node, "containers": [{"image": runner.AGENT_IMAGE}]},
                                 "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}],
                                            "containerStatuses": [{"imageID": "containerd://" + digest, "state": {"running": {}}}]}}
                                for node in nodes]}
        operator = {"status": {"availableReplicas": 1, "readyReplicas": 1},
                    "spec": {"selector": {"matchLabels": {"app": "cilium-operator"}}}}
        operator_pods = {"items": [{"metadata": {"name": "cilium-operator-0"},
                                    "spec": {"containers": [{"image": runner.OPERATOR_IMAGE}]},
                                    "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}],
                                               "containerStatuses": [{"imageID": "containerd://" + operator_digest, "state": {"running": {}}}]}}]}

        class CNIState(runner.NetworkPolicyRun):
            def __init__(self):
                super().__init__(runner.build_parser().parse_args(["--cluster", runner.AUTHORIZED_CLUSTER]),
                                 io.StringIO(), io.StringIO())
                self.node_pools = {"control-plane": "cp", "system": "system", "tenant": "tenant"}
                self.responses = [daemonset, agent_pods, operator, operator_pods]

            def json_command(self, label, *args, **kwargs):
                return self.responses.pop(0)

        state = CNIState()
        self.assertEqual(state.cilium_daemonset(), {"desired": 3, "ready": 3,
                                                     "image_ids": ["containerd://" + digest] * 3})
        self.assertEqual(state.cilium_operator(), {"available": 1,
                                                    "image_ids": ["containerd://" + operator_digest]})

        def agent_with(change):
            doc = json.loads(json.dumps(agent_pods))
            change(doc["items"][0])
            state = CNIState()
            state.responses = [daemonset, doc]
            return state

        def operator_with(change):
            doc = json.loads(json.dumps(operator_pods))
            change(doc["items"][0])
            state = CNIState()
            state.responses = [operator, doc]
            return state

        def wrong_spec(pod):
            pod["spec"]["containers"][0]["image"] = "quay.io/cilium/cilium:v1.20.5"

        def no_id(pod):
            del pod["status"]["containerStatuses"][0]["imageID"]

        def empty_id(pod):
            pod["status"]["containerStatuses"][0]["imageID"] = " "

        def not_running(pod):
            pod["status"]["containerStatuses"][0]["state"] = {"waiting": {}}

        for change, message in ((wrong_spec, "exact pinned image"), (no_id, "no runtime-reported imageID"),
                                (empty_id, "no runtime-reported imageID"), (not_running, "not running")):
            with self.assertRaisesRegex(runner.RunError, message):
                agent_with(change).cilium_daemonset()
            if change is not wrong_spec:
                with self.assertRaisesRegex(runner.RunError, message):
                    operator_with(change).cilium_operator()
        with self.assertRaisesRegex(runner.RunError, "exact pinned image"):
            operator_with(lambda pod: pod["spec"]["containers"][0].update(image="quay.io/cilium/operator-generic:v1.20.5")).cilium_operator()
        # A runtime ID that equals the pinned index digest is not required and not special.
        pinned = runner.AGENT_IMAGE.split("@", 1)[1]
        agent_pods["items"][0]["status"]["containerStatuses"][0]["imageID"] = "containerd://" + pinned
        state = CNIState()
        state.responses = [daemonset, agent_pods]
        self.assertEqual(state.cilium_daemonset()["image_ids"][0], "containerd://" + pinned)

    def test_cleanup_refusal_stops_before_deleting_tenant_or_namespace(self):
        args = runner.build_parser().parse_args(["--cluster", runner.AUTHORIZED_CLUSTER])

        class RefusingCleanup(runner.NetworkPolicyRun):
            def __init__(self):
                super().__init__(args, io.StringIO(), io.StringIO())
                self.run_id = "abcd1234"
                self.kubeconfig = "/private/kubeconfig"
                self.fixtures = [{"kind": "Tenant", "name": "p1t8-abcd1234-a", "namespace": "",
                                  "uid": "tenant-uid", "run_label": self.run_id}]
                self.calls = []

            def command(self, tool, label, argv, **kwargs):
                self.calls.append((tool, label, argv))
                raise runner.RunError("refused UID mismatch")

        run = RefusingCleanup()
        with self.assertRaisesRegex(runner.RunError, "refused UID mismatch"):
            run.cleanup_fixtures()
        self.assertTrue(run.cleanup_refused)
        self.assertEqual(len(run.calls), 1)
        tool, label, argv = run.calls[0]
        self.assertEqual((tool, label), ("cleanup", "cleanup-Tenant-p1t8-abcd1234-a"))
        self.assertIn("--uid", argv)
        self.assertIn("tenant-uid", argv)
        self.assertIn("--run-id", argv)
        self.assertIn("abcd1234", argv)

    def test_denial_classification_requires_healthy_listener_and_positive_controls(self):
        self.assertEqual(runner.classify_connectivity(1, "", "DIAL_CONNECT_FAILED: timeout", False, True, True), "PASS_DENY")
        self.assertEqual(runner.classify_connectivity(0, "TCP_OK", "", True, True, True), "PASS_ALLOW")
        with self.assertRaisesRegex(runner.RunError, "listener health"):
            runner.classify_connectivity(1, "", "DIAL_CONNECT_FAILED: timeout", False, False, True)
        with self.assertRaisesRegex(runner.RunError, "positive control"):
            runner.classify_connectivity(1, "", "DIAL_CONNECT_FAILED: timeout", False, True, False)
        with self.assertRaisesRegex(runner.RunError, "not a policy deny"):
            runner.classify_connectivity(1, "", "DIAL_RESPONSE_FAILED: unexpected", False, True, True)

    def test_dns_classification_does_not_accept_arbitrary_failures(self):
        self.assertEqual(runner.classify_dns(1, "", "DNS_CONNECT_FAILED: timeout", False, True), "PASS_DENY")
        self.assertEqual(runner.classify_dns(0, "DNS_TCP_OK", "", True, True), "PASS_ALLOW")
        with self.assertRaisesRegex(runner.RunError, "not a policy deny"):
            runner.classify_dns(1, "", "DNS_RESPONSE_FAILED: malformed", False, True)

    def test_policy_gate_requires_controller_ownership_and_empty_default_deny(self):
        with open(os.path.join(FIXTURES, "controller-policy.json"), encoding="utf-8") as stream:
            obj = json.load(stream)
        self.assertEqual(runner.verify_tenant_policy(obj, "tenant-a", "t-1")["uid"], "np-1")
        bad = json.loads(json.dumps(obj))
        bad["spec"]["egress"] = [{"to": []}]
        with self.assertRaisesRegex(runner.RunError, "allow rules"):
            runner.verify_tenant_policy(bad, "tenant-a", "t-1")
        with self.assertRaisesRegex(runner.RunError, "ownership"):
            runner.verify_tenant_policy(obj, "tenant-a", "wrong")

    def test_fixture_creation_uses_create_and_refuses_name_collisions(self):
        args = runner.build_parser().parse_args(["--cluster", runner.AUTHORIZED_CLUSTER])

        class FixtureRun(runner.NetworkPolicyRun):
            def __init__(self):
                super().__init__(args, io.StringIO(), io.StringIO())
                self.calls = []
                self.run_id = "abcd1234"
                self.fixtures = []
                self.tenant_records = {}
                self.pods = {}
                self.control_namespace = None
                self.evidence = tempfile.mkdtemp(prefix="p1t8-create-test-")

            def kubectl(self, label, *argv, **kwargs):
                self.calls.append((label, argv))
                payload = json.loads(kwargs["stdin_bytes"])
                if label.startswith("create-tenant-"):
                    payload["metadata"]["uid"] = "tenant-uid"
                elif label == "create-control-namespace":
                    payload["metadata"]["uid"] = "control-uid"
                elif label.startswith("create-pod-"):
                    payload["metadata"]["uid"] = "pod-uid"
                return runner.CommandResult(label, list(argv), 0, json.dumps(payload), "", 1, ())

            def wait_until(self, label, predicate, **kwargs):
                return True

            def api_object(self, kind, name, namespace=None, *path):
                if kind == "tenant":
                    return {"metadata": {"name": name, "uid": "tenant-uid", "labels": {runner.RUN_LABEL: self.run_id}}}
                if kind == "namespace":
                    return {"metadata": {"name": name, "uid": "namespace-uid"}}
                if kind == "networkpolicy":
                    return {"metadata": {"name": runner.NETWORK_POLICY_NAME, "namespace": namespace,
                                         "uid": "policy-uid", "labels": {runner.LABEL_TENANT: namespace,
                                         runner.LABEL_TENANT_UID: "tenant-uid"}},
                            "spec": {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]}}
                if kind == "pod":
                    return {"metadata": {"name": name, "uid": "pod-uid", "labels": {
                                runner.RUN_LABEL: self.run_id}},
                            "spec": {"nodeName": "worker"}, "status": {"podIP": "10.244.1.5"}}
                raise AssertionError("unexpected object read: %s" % kind)

        run = FixtureRun()
        try:
            tenant = run.create_tenant("a")
            run.create_control_namespace()
            run.create_pod("control-system", run.control_namespace, "system")
            create_calls = [argv for _, argv in run.calls]
            self.assertEqual(len(create_calls), 3)
            self.assertTrue(all(argv[0] == "create" for argv in create_calls), create_calls)
            self.assertEqual(tenant["uid"], "tenant-uid")
        finally:
            import shutil
            shutil.rmtree(run.evidence)

    def test_every_cluster_command_gets_private_kubeconfig_and_context(self):
        self.assertEqual(runner.kubectl_argv("/private/run/kubeconfig", "get", "nodes"),
                         ["kubectl", "--kubeconfig", "/private/run/kubeconfig", "--context", runner.CONTEXT, "get", "nodes"])
        args = runner.helm_argv("/private/run/kubeconfig", "status", "cilium")
        self.assertIn("--kubeconfig", args)
        self.assertIn("--kube-context", args)
        self.assertIn(runner.CONTEXT, args)

    def test_child_environment_drops_ambient_cluster_credentials(self):
        clean = runner.child_environment({"PATH": "/stub", "KUBECONFIG": "/foreign", "KUBERNETES_SERVICE_HOST": "x", "DOCKER_HOST": "tcp://remote", "DOCKER_CONTEXT": "remote", "HOME": "/h"})
        self.assertEqual(clean, {"PATH": "/stub", "HOME": "/h"})

    def test_go_build_environment_disables_workspace_and_user_go_flags(self):
        env = runner.go_build_environment()
        self.assertNotIn("GOFLAGS", env)
        self.assertEqual(env["GOWORK"], "off")
        self.assertEqual(env["GOENV"], "off")
        self.assertEqual(env["GOTOOLCHAIN"], "local")

    def test_tool_override_is_in_process_and_allowlisted(self):
        args = runner.build_parser().parse_args(["--cluster", runner.AUTHORIZED_CLUSTER])
        run = runner.NetworkPolicyRun(args, io.StringIO(), io.StringIO(), tool_overrides={"kubectl": "/stub/kubectl"})
        self.assertEqual(run.argv("kubectl", "get", "nodes"), ["/stub/kubectl", "get", "nodes"])
        with self.assertRaisesRegex(runner.RunError, "unsupported keys"):
            runner.NetworkPolicyRun(args, io.StringIO(), io.StringIO(), tool_overrides={"shell": "/bin/sh"})
        for forbidden in ("gcloud", "az", "terraform", "gator", "helmfile"):
            with self.subTest(tool=forbidden), self.assertRaisesRegex(runner.RunError, "unsupported keys"):
                runner.NetworkPolicyRun(args, io.StringIO(), io.StringIO(), tool_overrides={forbidden: "/stub"})

    def test_owned_stub_command_is_reaped_and_cannot_inherit_ambient_cluster_or_docker_target(self):
        args = runner.build_parser().parse_args(["--cluster", runner.AUTHORIZED_CLUSTER])
        with tempfile.TemporaryDirectory(prefix="p1t8-offline-") as root:
            run = runner.NetworkPolicyRun(args, io.StringIO(), io.StringIO(), tool_overrides={"kubectl": sys.executable})
            run.owner = runner.op.Owner()
            run.owner.install_signal_handlers()
            run.wd = runner.ow.Workdir.create("p1t8-test", tmpdir=root)
            run.evidence = os.path.join(root, "evidence")
            os.mkdir(run.evidence, 0o700)
            os.mkdir(os.path.join(run.evidence, "commands"), 0o700)
            env = runner.child_environment({"PATH": os.environ.get("PATH", ""), "KUBECONFIG": "/foreign",
                                           "KUBERNETES_SERVICE_HOST": "10.0.0.1", "DOCKER_HOST": "tcp://remote",
                                           "DOCKER_CONTEXT": "cloud"})
            result = run.run_command("kubectl", "stub-argv", [os.path.join(FIXTURES, "stub_echo.py"),
                                       "--kubeconfig", "/private/run", "--context", runner.CONTEXT], env=env)
            child = run.children[-1]
            self.assertEqual(child.state, runner.op.State.REAPED)
            payload = json.loads(result.stdout)
            self.assertEqual(payload["argv"], ["--kubeconfig", "/private/run", "--context", runner.CONTEXT])
            self.assertEqual(payload["ambient"], {"KUBECONFIG": None, "KUBERNETES_SERVICE_HOST": None,
                                                   "DOCKER_HOST": None, "DOCKER_CONTEXT": None})
            run.owner.close()
            run.owner.restore_signal_handlers()
            self.assertTrue(run.wd.cleanup().ok)

    def test_manager_workdir_is_retained_until_stub_manager_is_reaped(self):
        args = runner.build_parser().parse_args(["--cluster", runner.AUTHORIZED_CLUSTER])

        class StubRun(runner.NetworkPolicyRun):
            def manager_ready(self):
                self.owner.poll(self.manager)
                if self.manager.done:
                    return False
                return b"stub manager started" in self.owner.log_read(self.manager, 0, 1024, stream="stdout")

        with tempfile.TemporaryDirectory(prefix="p1t8-manager-") as root:
            run = StubRun(args, io.StringIO(), io.StringIO(), tool_overrides={
                "manager": os.path.join(FIXTURES, "stub_manager.py")})
            run.owner = runner.op.Owner()
            run.owner.install_signal_handlers()
            run.wd = runner.ow.Workdir.create("p1t8-manager", tmpdir=root)
            run.evidence = os.path.join(root, "evidence")
            os.mkdir(run.evidence, 0o700)
            kube = run.wd.create_file("kubeconfig")
            os.close(kube)
            run.kubeconfig = run.wd.file_path("kubeconfig")
            run.start_manager()
            self.assertEqual(run.manager.state, runner.op.State.OWNED)
            self.assertFalse(run.remove_workdir())
            self.assertTrue(os.path.isdir(run.wd.path))
            run.stop_manager()
            self.assertEqual(run.manager.state, runner.op.State.REAPED)
            self.assertEqual(run.manager.exit_code, 0)
            self.assertTrue(os.path.isfile(os.path.join(run.evidence, "manager-01.out")))
            self.assertTrue(run.remove_workdir())


if __name__ == "__main__":
    unittest.main()
