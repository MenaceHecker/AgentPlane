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
                    if name.endswith("-control"):
                        return {"metadata": {"name": name, "uid": "control-uid", "labels": {runner.RUN_LABEL: self.run_id}}}
                    return {"metadata": {"name": name, "uid": "namespace-uid",
                                         "labels": {runner.LABEL_TENANT: name, runner.LABEL_TENANT_UID: "tenant-uid"}}}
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

    def test_cilium_install_digests_keep_sha256_prefix_and_match_values_file(self):
        # Live attempt 2 failed because bare-hex digests rendered image@<hex>, an invalid reference.
        import re
        args = runner.cilium_install_set_args()
        sets = dict(a.split("=", 1) for a in args if "=" in a)
        with open(os.path.join(REPO, "deploy/kind/netpol/cilium-values.yaml"), encoding="utf-8") as handle:
            values = handle.read()
        for key, value_name in (("image.digest", "digest"), ("operator.image.genericDigest", "genericDigest")):
            self.assertRegex(sets[key], r"^sha256:[0-9a-f]{64}$", key)
            self.assertIn("%s: %s" % (value_name, sets[key]), values, key)
        self.assertEqual("image@" + sets["image.digest"], "image@" + runner.AGENT_IMAGE.split("@", 1)[1])
        self.assertEqual(sets["operator.image.genericDigest"], runner.OPERATOR_IMAGE.split("@", 1)[1])
        self.assertEqual(sets["image.useDigest"], "true")
        self.assertEqual(sets["operator.image.useDigest"], "true")

    def test_probe_is_built_as_static_linux_binary_and_host_tools_are_not(self):
        # Live attempt 3 failed: a host (Mach-O) probe in a Linux scratch image crash-looped with exit 255.
        env = runner.probe_build_environment("arm64")
        self.assertEqual((env["GOOS"], env["GOARCH"], env["CGO_ENABLED"]), ("linux", "arm64", "0"))
        self.assertEqual(runner.probe_build_environment("x86_64")["GOARCH"], "amd64")
        self.assertEqual(runner.probe_build_environment("aarch64")["GOARCH"], "arm64")
        with self.assertRaises(runner.RunError):
            runner.probe_build_environment("riscv64")
        host = runner.go_build_environment()
        for key in ("GOOS", "GOARCH", "CGO_ENABLED"):
            self.assertNotIn(key, host, key)
        self.assertEqual(env["GOWORK"], "off")
        self.assertEqual(env["GOTOOLCHAIN"], "local")

    def _build_run(self, inspect_arch):
        import types
        calls = []

        class Result:
            def __init__(self, out=""):
                self.stdout = out

        class BuildRun(runner.NetworkPolicyRun):
            def __init__(self):
                self.wd = types.SimpleNamespace(path=tempfile.mkdtemp(), adopt_file=lambda name: None)
                self.image = "agentplane/p1-t8-probe:test"
                self.calls = calls

            def command(self, tool, label, args, env=None, **kw):
                calls.append((tool, label, list(args), env))
                if label == "go-build:probe" or label.startswith("go-build:"):
                    with open(args[args.index("-o") + 1], "wb") as handle:
                        handle.write(b"bin")
                if label == "inspect-probe-image":
                    return Result("sha256:" + "a" * 64 + " " + inspect_arch)
                return Result()

        return BuildRun(), calls

    def test_build_passes_linux_env_only_to_probe_and_checks_image_architecture(self):
        want = runner.probe_goarch()
        run, calls = self._build_run(want)
        run.build_tools_and_image()
        builds = {label: env for tool, label, args, env in calls if tool == "go"}
        self.assertEqual(builds["go-build:probe"]["GOOS"], "linux")
        self.assertEqual(builds["go-build:probe"]["CGO_ENABLED"], "0")
        for label in ("go-build:manager", "go-build:cleanup"):
            self.assertNotIn("GOOS", builds[label], label)
        wrong = "amd64" if want == "arm64" else "arm64"
        run, _ = self._build_run(wrong)
        with self.assertRaises(runner.RunError):
            run.build_tools_and_image()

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


class FakeManager:
    def __init__(self, state, exit_code=0):
        self.state, self.exit_code, self.done, self.escalated = state, exit_code, True, False


class LifecycleRun(runner.NetworkPolicyRun):
    """Drives the real execute()/report()/teardown ordering with every live step replaced by a stub."""

    def __init__(self, cluster_listing, matrix_error=None, cleanup_error=None, manager_state=None):
        super().__init__(runner.build_parser().parse_args(["--cluster", runner.AUTHORIZED_CLUSTER]),
                         io.StringIO(), io.StringIO())
        self.evidence = tempfile.mkdtemp(prefix="p1t8-lifecycle-test-")
        self.run_id = "abcd1234"
        self.cluster_listing = cluster_listing  # list of stdout values for successive `kind get clusters`
        self.matrix_error, self.cleanup_error = matrix_error, cleanup_error
        self.manager_state = manager_state or runner.op.State.REAPED
        self.calls = []
        self.workdir_removed = False

    def preflight(self):
        self.cluster_created = True
        self.user_context_before = "ctx-hash"
        self.fixtures = [{"kind": "Tenant", "name": "p1t8-abcd1234-a", "namespace": "", "uid": "tenant-uid"}]

    def read_user_context(self):
        return "ctx-hash"

    def core_dns_ip(self):
        return "10.96.0.10"

    def health_check_listeners(self):
        pass

    def positive_controls(self):
        pass

    def run_policy_absent_control(self, dns_ip):
        pass

    def run_matrix(self, dns_ip):
        if self.matrix_error:
            raise runner.RunError(self.matrix_error)

    def cleanup_fixtures(self):
        if self.cleanup_error:
            self.cleanup_refused = True
            raise runner.RunError(self.cleanup_error)

    def stop_manager(self):
        self.manager = FakeManager(self.manager_state)

    def remove_workdir(self):
        self.workdir_removed = True
        return True

    def command(self, tool, label, args, **kwargs):
        self.calls.append((tool, label, list(args)))
        stdout = self.cluster_listing.pop(0) if (tool, args[:2]) == ("kind", ["get", "clusters"]) else ""
        return runner.CommandResult(label, [tool] + list(args), 0, stdout, "", 1, ())

    def deleted(self):
        return [call for call in self.calls if call[0] == "kind" and call[2][:1] == ["delete"]]

    def report_json(self):
        with open(os.path.join(self.evidence, "report.json"), encoding="utf-8") as stream:
            return json.load(stream)


class LifecycleTests(unittest.TestCase):
    PRESENT = runner.AUTHORIZED_CLUSTER + "\nagentplane-p1\n"
    ABSENT = "agentplane-p1\n"

    def run_lifecycle(self, **kwargs):
        run = LifecycleRun(**kwargs)
        self.addCleanup(__import__("shutil").rmtree, run.evidence, True)
        return run, run.execute()

    def test_cluster_presence_labels_both_branches_without_type_errors(self):
        for expected, listing, label in ((True, self.PRESENT, "cluster-inventory-present"),
                                         (False, self.ABSENT, "cluster-inventory-absent")):
            run = LifecycleRun([listing])
            run.cluster_presence(expected)
            self.assertEqual(run.calls, [("kind", label, ["get", "clusters"])])
            with open(os.path.join(run.evidence, "cluster-checks.jsonl"), encoding="utf-8") as stream:
                record = json.loads(stream.read())
            self.assertEqual(record, {"cluster": runner.AUTHORIZED_CLUSTER, "expected_present": expected,
                                      "observed_present": expected, "passed": True})
            self.addCleanup(__import__("shutil").rmtree, run.evidence, True)

    def test_cluster_presence_mismatch_and_bad_expectation_raise(self):
        for expected, listing in ((True, self.ABSENT), (False, self.PRESENT)):
            run = LifecycleRun([listing])
            self.addCleanup(__import__("shutil").rmtree, run.evidence, True)
            with self.assertRaisesRegex(runner.RunError, "presence was"):
                run.cluster_presence(expected)
        run = LifecycleRun([self.PRESENT])
        self.addCleanup(__import__("shutil").rmtree, run.evidence, True)
        with self.assertRaisesRegex(runner.RunError, "must be a bool"):
            run.cluster_presence("present")
        # Only the exact authorized name counts; a longer or foreign name is not a match.
        run = LifecycleRun([runner.AUTHORIZED_CLUSTER + "-exit\nagentplane-p1\n"])
        self.addCleanup(__import__("shutil").rmtree, run.evidence, True)
        run.cluster_presence(False)

    def test_old_boolean_concatenation_would_have_failed_both_branches(self):
        old_label = lambda expected: "cluster-inventory-" + expected  # noqa: E731  (the defective expression)
        for expected in (True, False):
            with self.assertRaises(TypeError):
                old_label(expected)

    def test_complete_run_reports_before_teardown_and_deletes_only_the_exact_cluster(self):
        seen_at_delete = []

        class Inspecting(LifecycleRun):
            def command(self, tool, label, args, **kwargs):
                if tool == "kind" and args[:1] == ["delete"]:
                    # The evidence report must already exist, complete, when the delete is issued.
                    seen_at_delete.append(self.report_json())
                return super().command(tool, label, args, **kwargs)

        run = Inspecting([self.PRESENT, self.ABSENT])
        self.addCleanup(__import__("shutil").rmtree, run.evidence, True)
        code = run.execute()
        self.assertEqual(code, 0)
        labels = [call[1] for call in run.calls]
        self.assertEqual(labels, ["cluster-inventory-present", "delete-authorized-cluster", "cluster-inventory-absent"])
        self.assertEqual(run.deleted(), [("kind", "delete-authorized-cluster",
                                          ["delete", "cluster", "--name", runner.AUTHORIZED_CLUSTER])])
        self.assertEqual(len(seen_at_delete), 1)
        before = seen_at_delete[0]
        self.assertTrue(before["matrix_complete"])
        self.assertTrue(before["cleanup_complete"])
        self.assertFalse(before["cluster_deleted"])
        self.assertEqual(before["manager_state"], runner.op.State.REAPED)
        self.assertEqual(before["manager_exit"], 0)
        final = run.report_json()
        self.assertEqual((final["status"], final["matrix_complete"], final["cleanup_complete"], final["cluster_deleted"]),
                         ("PASS", True, True, True))
        self.assertTrue(run.workdir_removed)

    def test_post_delete_presence_failure_never_reports_overall_pass(self):
        run, code = self.run_lifecycle(cluster_listing=[self.PRESENT, self.PRESENT])
        self.assertNotEqual(code, 0)
        self.assertEqual(len(run.deleted()), 1)
        final = run.report_json()
        self.assertNotEqual(final["status"], "PASS")
        self.assertFalse(final["cluster_deleted"])

    def test_failed_matrix_retains_cluster_and_evidence_and_reports_failed(self):
        run, code = self.run_lifecycle(cluster_listing=[], matrix_error="matrix path failed")
        self.assertNotEqual(code, 0)
        self.assertEqual(run.deleted(), [])
        report = run.report_json()
        self.assertEqual(report["status"], "FAILED")
        self.assertFalse(report["matrix_complete"])
        self.assertFalse(report["cluster_deleted"])
        self.assertIn("matrix path failed", report["failure"])
        self.assertFalse(run.workdir_removed)

    def test_cleanup_refusal_never_deletes_the_cluster(self):
        run, code = self.run_lifecycle(cluster_listing=[], cleanup_error="UID mismatch")
        self.assertNotEqual(code, 0)
        self.assertEqual(run.deleted(), [])
        report = run.report_json()
        self.assertEqual(report["status"], "FAILED")
        self.assertFalse(report["cleanup_complete"])
        self.assertFalse(report["cluster_deleted"])
        self.assertFalse(run.workdir_removed)

    def test_unreaped_manager_blocks_teardown_report_and_deletion(self):
        run, code = self.run_lifecycle(cluster_listing=[], manager_state=runner.op.State.OWNED)
        self.assertNotEqual(code, 0)
        self.assertEqual(run.deleted(), [])
        self.assertEqual(run.calls, [])
        report = run.report_json()
        self.assertNotEqual(report["status"], "PASS")
        self.assertIn("manager is not REAPED", report["failure"])
        self.assertFalse(run.workdir_removed)

    def test_teardown_guard_names_each_missing_condition(self):
        run = LifecycleRun([])
        self.addCleanup(__import__("shutil").rmtree, run.evidence, True)
        with self.assertRaisesRegex(runner.RunError, "not created.*matrix.*cleanup.*manager"):
            run.require_teardown_ready()
        run.cluster_created, run.matrix_complete, run.cleanup_complete = True, True, True
        run.manager = FakeManager(runner.op.State.REAPED)
        run.require_teardown_ready()
        for change in (lambda r: setattr(r, "matrix_complete", False), lambda r: setattr(r, "cleanup_complete", False),
                       lambda r: setattr(r, "cleanup_refused", True), lambda r: setattr(r, "cluster_created", False),
                       lambda r: setattr(r, "manager", FakeManager(runner.op.State.LOST)),
                       lambda r: setattr(r, "manager", FakeManager(runner.op.State.REAPED, 1))):
            other = LifecycleRun([])
            self.addCleanup(__import__("shutil").rmtree, other.evidence, True)
            other.cluster_created, other.matrix_complete, other.cleanup_complete = True, True, True
            other.manager = FakeManager(runner.op.State.REAPED)
            change(other)
            with self.assertRaisesRegex(runner.RunError, "refusing teardown"):
                other.require_teardown_ready()


class CreatedIdentityTests(unittest.TestCase):
    """A same-name replacement between CREATE and the later GET must never be adopted, probed or deleted."""

    def make(self, kind, replace_on_read=True, replace_after_ready=False):
        test = self

        class Run(runner.NetworkPolicyRun):
            def __init__(self):
                super().__init__(runner.build_parser().parse_args(["--cluster", runner.AUTHORIZED_CLUSTER]),
                                 io.StringIO(), io.StringIO(), mono=self.clock, sleep=lambda _s: None)
                self.run_id = "abcd1234"
                self.kubeconfig = "/private/kubeconfig"
                self.fixtures, self.pods, self.tenant_records = [], {}, {}
                self.control_namespace = None
                self.evidence = tempfile.mkdtemp(prefix="p1t8-identity-test-")
                self.calls, self.reads, self.t = [], [], 0.0
                self.namespaces = {"tenant-ns": {"uid": "ns-uid", "tenant": None, "run_id": None},
                                   "control-ns": {"uid": "ns-uid", "tenant": None, "run_id": None}}

            def clock(self):
                self.t += 1.0
                return self.t

            def uid_on_read(self):
                return "replacement-uid" if replace_on_read else "created-uid"

            def kubectl(self, label, *argv, **kwargs):
                payload = json.loads(kwargs["stdin_bytes"])
                payload["metadata"]["uid"] = "created-uid"
                return runner.CommandResult(label, list(argv), 0, json.dumps(payload), "", 1, ())

            def command(self, tool, label, argv, **kwargs):
                self.calls.append((tool, label, list(argv)))
                if label.startswith("tenant-readiness-") or label.startswith("pod-readiness-"):
                    name = label.split("-", 2)[2]
                    ready_uid = "created-uid" if replace_after_ready else self.uid_on_read()
                    doc = {"metadata": {"name": name, "uid": ready_uid, "labels": {runner.RUN_LABEL: self.run_id}},
                           "status": {"phase": "Running", "podIP": "10.9.9.9",
                                      "conditions": [{"type": "Ready", "status": "True"}]}}
                    return runner.CommandResult(label, list(argv), 0, json.dumps(doc), "", 1, ())
                return runner.CommandResult(label, list(argv), 0, "", "", 1, ())

            def api_object(self, kind_, name, namespace=None, *path):
                if kind_ == "namespace" and name in ("tenant-ns", "control-ns"):
                    return {"metadata": {"name": name, "uid": "ns-uid", "labels": {}}}
                self.reads.append(kind_)
                if kind_ == "tenant":
                    return {"metadata": {"name": name, "uid": self.uid_on_read(), "labels": {runner.RUN_LABEL: self.run_id}}}
                if kind_ == "pod":
                    return {"metadata": {"name": name, "uid": self.uid_on_read(), "labels": {runner.RUN_LABEL: self.run_id}},
                            "spec": {"nodeName": "replacement-node"}, "status": {"podIP": "10.9.9.9"}}
                raise AssertionError("unexpected read after an identity mismatch: %s" % kind_)

        run = Run()
        self.addCleanup(__import__("shutil").rmtree, run.evidence, True)
        return run

    def test_pod_replacement_is_refused_before_its_ip_is_read_or_stored(self):
        run = self.make("pod")
        with self.assertRaisesRegex(runner.IdentityMismatch, "not the object this run created"):
            run.create_pod("a-system", "tenant-ns", "system")
        self.assertEqual(run.pods, {})
        self.assertNotIn("pod", run.reads)  # the replacement's IP/node were never read
        self.assertEqual([f["uid"] for f in run.fixtures], ["created-uid"])
        self.assertNotIn("replacement-uid", json.dumps(run.fixtures))

    def test_replacement_appearing_after_readiness_is_refused_by_the_reread(self):
        for kind, call in (("pod", lambda r: r.create_pod("a-system", "tenant-ns", "system")),
                           ("tenant", lambda r: r.create_tenant("a"))):
            run = self.make(kind, replace_after_ready=True)
            with self.assertRaisesRegex(runner.IdentityMismatch, "not the object this run created"):
                call(run)
            self.assertEqual(run.pods, {})
            self.assertIn(kind, run.reads)  # the re-read happened and was what refused the replacement

    def test_tenant_replacement_ready_condition_is_not_accepted(self):
        run = self.make("tenant")
        with self.assertRaisesRegex(runner.IdentityMismatch, "not the object this run created"):
            run.create_tenant("a")
        self.assertEqual(run.tenant_records["a"]["uid"], "created-uid")
        self.assertEqual([(f["kind"], f["uid"]) for f in run.fixtures], [("Tenant", "created-uid")])
        self.assertEqual(run.reads, [])  # no namespace/policy was read or recorded from a replacement

    def test_cleanup_after_a_replacement_still_carries_the_original_uid(self):
        run = self.make("pod")
        with self.assertRaises(runner.IdentityMismatch):
            run.create_pod("control-system", "control-ns", "system")
        run.fixtures = [dict(f, kind="Pod") for f in run.fixtures]
        run.cleanup_refused = False
        run.wait_until = lambda *a, **k: True
        run.object_absent = lambda *a, **k: True
        run.cleanup_fixtures()
        cleanup_calls = [c for c in run.calls if c[0] == "cleanup"]
        self.assertTrue(cleanup_calls)
        for _, _, argv in cleanup_calls:
            self.assertEqual(argv[argv.index("--uid") + 1], "created-uid")
            self.assertNotIn("replacement-uid", argv)

    def test_unchanged_objects_are_accepted_and_the_created_uid_is_stored(self):
        run = self.make("pod", replace_on_read=False)
        run.create_pod("a-system", "tenant-ns", "system")
        self.assertEqual(run.pods["a-system"]["uid"], "created-uid")
        self.assertEqual(run.pods["a-system"]["ip"], "10.9.9.9")
        self.assertEqual(run.fixtures[0]["uid"], "created-uid")

    def test_identity_helper_checks_uid_and_run_label(self):
        good = {"metadata": {"uid": "u", "labels": {runner.RUN_LABEL: "r"}}}
        runner.require_created_identity(good, "Pod", "p", "u", "r")
        with self.assertRaises(runner.IdentityMismatch):
            runner.require_created_identity(good, "Pod", "p", "other", "r")
        with self.assertRaises(runner.IdentityMismatch):
            runner.require_created_identity(good, "Pod", "p", "u", "other-run")
        with self.assertRaises(runner.IdentityMismatch):
            runner.require_created_identity({"metadata": {"uid": "u"}}, "Pod", "p", "u", "r")
        # A mismatch must not be retried as an ordinary wait observation.
        run = LifecycleRun([])
        self.addCleanup(__import__("shutil").rmtree, run.evidence, True)
        with self.assertRaises(runner.IdentityMismatch):
            run.wait_until("x", lambda: runner.require_created_identity(good, "Pod", "p", "other", "r"), timeout=60)


class IdentityStoreRun(runner.NetworkPolicyRun):
    """In-memory API for the Namespace/Pod identity gates: every read comes from `store`, every exec is recorded."""

    TENANT = {"name": "p1t8-abcd1234-a", "uid": "tenant-uid"}

    def __init__(self):
        super().__init__(runner.build_parser().parse_args(["--cluster", runner.AUTHORIZED_CLUSTER]),
                         io.StringIO(), io.StringIO(), sleep=lambda _s: None)
        self.run_id = "abcd1234"
        self.kubeconfig = "/private/kubeconfig"
        self.evidence = tempfile.mkdtemp(prefix="p1t8-ident-store-")
        self.store, self.reads, self.kubectl_calls, self.commands, self.hooks = {}, [], [], [], []
        tenant_ns = self.TENANT["name"]
        control_ns = "p1t8-abcd1234-control"
        self.control_namespace = control_ns
        self.tenant_records = {"a": {"name": tenant_ns, "uid": "tenant-uid", "namespace": tenant_ns}}
        self.namespaces = {tenant_ns: {"uid": "ns-a", "tenant": dict(self.TENANT), "run_id": None},
                           control_ns: {"uid": "ns-c", "tenant": None, "run_id": self.run_id}}
        self.store[("namespace", tenant_ns)] = self.ns_obj(tenant_ns, "ns-a", tenant=self.TENANT)
        self.store[("namespace", control_ns)] = self.ns_obj(control_ns, "ns-c", run=True)
        self.pods = {}
        for key, namespace, ip in (("a-system", tenant_ns, "10.0.0.1"), ("a-tenant", tenant_ns, "10.0.0.2"),
                                   ("control-system", control_ns, "10.0.1.1"), ("control-tenant", control_ns, "10.0.1.2")):
            name = "p1t8-abcd1234-" + key
            self.pods[key] = {"name": name, "namespace": namespace, "uid": "uid-" + key, "ip": ip, "node": "n", "tenant": None}
            self.store[("pod", namespace, name)] = self.pod_obj(name, "uid-" + key, ip)
        self.fixtures = [{"kind": "NetworkPolicy", "name": runner.NETWORK_POLICY_NAME, "namespace": tenant_ns, "uid": "policy-uid",
                          "tenant_name": tenant_ns, "tenant_uid": "tenant-uid", "run_label": self.run_id}]

    def ns_obj(self, name, uid, tenant=None, run=False):
        labels = {}
        if tenant:
            labels.update({runner.LABEL_TENANT: tenant["name"], runner.LABEL_TENANT_UID: tenant["uid"]})
        if run:
            labels[runner.RUN_LABEL] = self.run_id
        return {"metadata": {"name": name, "uid": uid, "labels": labels}}

    def pod_obj(self, name, uid, ip):
        return {"metadata": {"name": name, "uid": uid, "labels": {runner.RUN_LABEL: self.run_id}}, "status": {"podIP": ip}}

    def replace_namespace(self, name, uid="ns-replacement"):
        obj = dict(self.store[("namespace", name)])
        obj["metadata"] = dict(obj["metadata"], uid=uid)
        self.store[("namespace", name)] = obj

    def replace_pod(self, key, uid="uid-replacement"):
        pod = self.pods[key]
        self.store[("pod", pod["namespace"], pod["name"])] = self.pod_obj(pod["name"], uid, "10.9.9.9")

    def api_object(self, kind, name, namespace=None, *path):
        self.reads.append((kind, name, namespace))
        key = (kind, name) if kind == "namespace" else (kind, namespace, name)
        if key not in self.store:
            raise runner.RunError("%s %s not found" % (kind, name))
        return json.loads(json.dumps(self.store[key]))

    def kubectl(self, label, *argv, **kwargs):
        self.kubectl_calls.append((label, argv))
        if argv and argv[0] == "exec":
            for hook in list(self.hooks):
                hook(self)
        return runner.CommandResult(label, list(argv), 0, "TCP_OK DNS_TCP_OK", "", 1, ())

    def execs(self):
        return [c for c in self.kubectl_calls if c[1] and c[1][0] == "exec"]

    def creates(self):
        return [c for c in self.kubectl_calls if c[1] and c[1][0] == "create"]


class NamespaceAndExecIdentityTests(unittest.TestCase):
    def run_obj(self):
        run = IdentityStoreRun()
        self.addCleanup(__import__("shutil").rmtree, run.evidence, True)
        return run

    # -- Tenant namespace --------------------------------------------------------------------
    def tenant_run(self, namespace_obj):
        """A run whose Tenant create/ready/read flow succeeds up to the controller-created Namespace read."""
        run = self.run_obj()
        name = "p1t8-abcd1234-a"
        run.namespaces, run.tenant_records, run.fixtures, run.pods = {}, {}, [], {}
        tenant = {"metadata": {"name": name, "uid": "tenant-uid", "labels": {runner.RUN_LABEL: run.run_id}}}
        run.store = {("tenant", None, name): tenant, ("namespace", name): namespace_obj,
                     ("networkpolicy", name, runner.NETWORK_POLICY_NAME): {
                         "metadata": {"name": runner.NETWORK_POLICY_NAME, "namespace": name, "uid": "policy-uid",
                                      "labels": {runner.LABEL_TENANT: name, runner.LABEL_TENANT_UID: "tenant-uid"}},
                         "spec": {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]}}}

        def kubectl(label, *argv, **kwargs):
            run.kubectl_calls.append((label, argv))
            return runner.CommandResult(label, list(argv), 0, json.dumps(tenant), "", 1, ())
        run.kubectl = kubectl
        run.wait_until = lambda *a, **k: True
        return run, name

    def test_tenant_namespace_without_exact_ownership_markers_is_refused(self):
        name = "p1t8-abcd1234-a"
        good = {runner.LABEL_TENANT: name, runner.LABEL_TENANT_UID: "tenant-uid"}
        cases = {"missing tenant label": {runner.LABEL_TENANT_UID: "tenant-uid"},
                 "missing tenant-uid label": {runner.LABEL_TENANT: name},
                 "wrong tenant-uid label": {runner.LABEL_TENANT: name, runner.LABEL_TENANT_UID: "other-uid"},
                 "wrong tenant label": {runner.LABEL_TENANT: "someone-else", runner.LABEL_TENANT_UID: "tenant-uid"}}
        for label, labels in cases.items():
            run, _ = self.tenant_run({"metadata": {"name": name, "uid": "ns-1", "labels": labels}})
            with self.assertRaises(runner.IdentityMismatch, msg=label):
                run.create_tenant("a")
            self.assertEqual(run.namespaces, {}, label)
            self.assertFalse([f for f in run.fixtures if f["kind"] in ("Namespace", "NetworkPolicy")], label)
            self.assertNotIn(("networkpolicy", runner.NETWORK_POLICY_NAME, name), run.reads, label)
        run, _ = self.tenant_run({"metadata": {"name": name, "uid": "", "labels": good}})
        with self.assertRaises(runner.IdentityMismatch):
            run.create_tenant("a")
        self.assertEqual(run.namespaces, {})
        run, _ = self.tenant_run({"metadata": {"name": name, "uid": "ns-1", "labels": good}})
        record = run.create_tenant("a")
        self.assertEqual(run.namespaces[name]["uid"], "ns-1")
        self.assertEqual(record["namespace_uid"], "ns-1")

    def test_tenant_namespace_replacement_stops_fixture_creation_and_policy_logic(self):
        run = self.run_obj()
        name = run.TENANT["name"]
        run.replace_namespace(name)
        with self.assertRaises(runner.IdentityMismatch):
            run.create_pod("a-extra", name, "system", dict(run.TENANT))
        self.assertEqual(run.creates(), [])
        with self.assertRaises(runner.IdentityMismatch):
            run.run_policy_absent_control("10.96.0.10")
        self.assertEqual(run.kubectl_calls, [])
        self.assertEqual(run.commands, [])
        self.assertEqual(run.namespaces[name]["uid"], "ns-a")  # the original UID is retained, never adopted

    # -- control Namespace -------------------------------------------------------------------
    def test_control_namespace_create_response_must_carry_uid_and_run_label(self):
        for label, obj in (("missing run label", {"metadata": {"uid": "ns-c", "labels": {}}}),
                           ("wrong run label", {"metadata": {"uid": "ns-c", "labels": {runner.RUN_LABEL: "other"}}}),
                           ("empty uid", {"metadata": {"uid": "", "labels": {runner.RUN_LABEL: "abcd1234"}}})):
            run = self.run_obj()
            run.namespaces, run.fixtures, run.control_namespace = {}, [], None
            run.kubectl = lambda lbl, *argv, _o=obj, **kw: runner.CommandResult(lbl, list(argv), 0, json.dumps(_o), "", 1, ())
            with self.assertRaises(runner.IdentityMismatch, msg=label):
                run.create_control_namespace()
            self.assertEqual(run.namespaces, {}, label)
            self.assertEqual(run.fixtures, [], label)
            self.assertIsNone(run.control_namespace, label)

    def test_control_namespace_replacement_blocks_pod_creation_and_probes(self):
        run = self.run_obj()
        run.replace_namespace(run.control_namespace)
        with self.assertRaises(runner.IdentityMismatch):
            run.create_pod("control-extra", run.control_namespace, "system")
        self.assertEqual(run.creates(), [])
        with self.assertRaises(runner.IdentityMismatch):
            run.exec_probe("control-system", "dial", run.pods["a-system"]["ip"], 1)
        self.assertEqual(run.execs(), [])
        self.assertEqual(run.namespaces[run.control_namespace]["uid"], "ns-c")

    # -- Pod identity before every exec -------------------------------------------------------
    def test_unchanged_pods_are_probed_and_the_exec_is_issued_after_the_identity_reads(self):
        run = self.run_obj()
        run.health_check_listeners()
        self.assertEqual(len(run.execs()), 4)
        run.exec_probe("control-system", "dial", run.pods["a-system"]["ip"], 1)
        self.assertEqual(len(run.execs()), 5)

    def test_pod_replaced_before_listener_health_is_never_exec_d(self):
        run = self.run_obj()
        run.replace_pod("a-tenant")
        with self.assertRaises(runner.IdentityMismatch):
            run.health_check_listeners()
        replaced = run.pods["a-tenant"]["name"]
        self.assertFalse([c for c in run.execs() if replaced in c[1]])
        self.assertEqual(run.pods["a-tenant"]["uid"], "uid-a-tenant")
        self.assertEqual(run.pods["a-tenant"]["ip"], "10.0.0.2")

    def test_source_or_target_pod_replaced_before_a_normal_probe_is_never_exec_d(self):
        run = self.run_obj()
        run.replace_pod("a-system")
        with self.assertRaises(runner.IdentityMismatch):
            run.exec_probe("a-system", "dial", run.pods["control-system"]["ip"], 1)
        self.assertEqual(run.execs(), [])
        run = self.run_obj()
        run.replace_pod("a-system")  # destination of this dial: its recorded IP belongs to the original Pod
        with self.assertRaises(runner.IdentityMismatch):
            run.exec_probe("control-system", "dial", run.pods["a-system"]["ip"], 1)
        self.assertEqual(run.execs(), [])

    def test_pod_whose_address_changed_is_not_probed_even_with_the_same_uid(self):
        run = self.run_obj()
        pod = run.pods["a-system"]
        run.store[("pod", pod["namespace"], pod["name"])] = run.pod_obj(pod["name"], pod["uid"], "10.9.9.9")
        with self.assertRaisesRegex(runner.IdentityMismatch, "recorded IP"):
            run.exec_probe("a-system", "dial", run.pods["control-system"]["ip"], 1)
        self.assertEqual(run.execs(), [])

    def test_probe_trial_records_failure_and_never_counts_a_replaced_pod(self):
        run = self.run_obj()
        run.replace_pod("a-system")
        with self.assertRaises(runner.RunError):
            run.probe_trial("t", "control-system", "dial", run.pods["a-system"]["ip"], "deny")
        self.assertEqual(run.execs(), [])
        self.assertEqual(run.trials[-1]["result"], "FAIL")
        self.assertIn("IdentityMismatch", run.trials[-1]["attempts"][0]["error"])

    # -- policy-absent control path ------------------------------------------------------------
    def sensitivity_run(self):
        run = self.run_obj()
        run.stop_manager = lambda: run.commands.append("stop-manager")
        run.start_manager = lambda: run.commands.append("start-manager")
        run.command = lambda tool, label, args, **kw: (run.commands.append(label),
                                                       runner.CommandResult(label, list(args), 0, "", "", 1, ()))[1]
        run.wait_until = lambda label, predicate, **kw: predicate() or True
        run.object_absent = lambda *a, **k: True
        run.policy_present = lambda recorded: {"uid": "new-policy-uid", "name": recorded["name"], "namespace": recorded["namespace"]}
        run.health_check_listeners = lambda: run.commands.append("listener-health")
        run.positive_controls = lambda: run.commands.append("positive-controls")
        run.probe_trial = lambda *a, **k: run.commands.append("trial:" + a[0])
        return run

    def test_sensitivity_control_runs_to_completion_when_identities_hold(self):
        run = self.sensitivity_run()
        run.run_policy_absent_control("10.96.0.10")
        self.assertIn("sensitivity-delete-policy", run.commands)
        self.assertEqual(len(run.execs()), 2)
        self.assertTrue(os.path.isfile(os.path.join(run.evidence, "policy-restored.json")))

    def test_pod_replaced_during_the_sensitivity_control_stops_it_before_the_next_exec(self):
        run = self.sensitivity_run()
        run.hooks.append(lambda r: r.replace_pod("a-system") if len(r.execs()) == 1 else None)
        with self.assertRaises(runner.IdentityMismatch):
            run.run_policy_absent_control("10.96.0.10")
        self.assertEqual(len(run.execs()), 1)  # the second path (from the replaced Pod) was never exec'd
        self.assertNotIn("start-manager", run.commands)
        self.assertFalse(os.path.exists(os.path.join(run.evidence, "policy-restored.json")))

    def test_namespace_replaced_after_restore_stops_before_any_restored_policy_probe(self):
        run = self.sensitivity_run()
        original = run.policy_present
        run.policy_present = lambda recorded: (run.replace_namespace(recorded["namespace"]), original(recorded))[1]
        with self.assertRaises(runner.IdentityMismatch):
            run.run_policy_absent_control("10.96.0.10")
        self.assertNotIn("listener-health", run.commands)
        self.assertNotIn("positive-controls", run.commands)
        self.assertFalse([c for c in run.commands if c.startswith("trial:")])
        self.assertEqual(run.namespaces[run.TENANT["name"]]["uid"], "ns-a")


class PolicyReadSiteRun(IdentityStoreRun):
    """Real policy_present()/policy_absent()/object_absent() over a fake `kubectl get` and cleanup seam."""

    def __init__(self):
        super().__init__()
        self.issued = []           # (label, argv) of every command that reached the fake seam
        self.policy_polls = 0
        self.after_delete = []     # callbacks run when the sensitivity delete command is seen
        self.after_poll = []       # callbacks run after each restoration poll (poll number passed)
        self.policy_uids = ["policy-uid"]  # uid served by successive restoration polls; None = NotFound
        self.stop_manager = lambda: self.issued.append(("stop-manager", []))
        self.start_manager = lambda: self.issued.append(("start-manager", []))

    def policy_json(self, uid):
        ns = self.TENANT["name"]
        return json.dumps({"metadata": {"name": runner.NETWORK_POLICY_NAME, "namespace": ns, "uid": uid,
                                        "labels": {runner.LABEL_TENANT: ns, runner.LABEL_TENANT_UID: "tenant-uid"}},
                           "spec": {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]}})

    def command(self, tool, label, args, **kwargs):
        self.issued.append((label, list(args)))
        if label == "sensitivity-delete-policy":
            for callback in self.after_delete:
                callback(self)
            return runner.CommandResult(label, list(args), 0, "", "", 1, ())
        if label == "policy-restoration-read":
            index = min(self.policy_polls, len(self.policy_uids) - 1)
            self.policy_polls += 1
            uid = self.policy_uids[index]
            result = (runner.CommandResult(label, list(args), 1, "", "NotFound", 1, ()) if uid is None
                      else runner.CommandResult(label, list(args), 0, self.policy_json(uid), "", 1, ()))
            for callback in self.after_poll:
                callback(self, self.policy_polls)
            return result
        if label.startswith("absence-check-"):
            return runner.CommandResult(label, list(args), 1, "", "NotFound", 1, ())
        return runner.CommandResult(label, list(args), 0, "", "", 1, ())

    def labels(self):
        return [label for label, _ in self.issued]


class PolicyReadSiteTests(unittest.TestCase):
    def make(self):
        run = PolicyReadSiteRun()
        self.addCleanup(__import__("shutil").rmtree, run.evidence, True)
        run.health_check_listeners = lambda: run.issued.append(("listener-health", []))
        run.positive_controls = lambda: run.issued.append(("positive-controls", []))
        run.probe_trial = lambda *a, **k: run.issued.append(("trial:" + a[0], []))
        return run

    def test_a_clean_restoration_is_accepted_after_verifying_the_namespace_on_every_poll(self):
        run = self.make()
        run.policy_uids = [None, None, "new-policy-uid"]
        run.run_policy_absent_control("10.96.0.10")
        self.assertEqual(run.policy_polls, 3)
        ns_reads = [r for r in run.reads if r[0] == "namespace" and r[1] == run.TENANT["name"]]
        self.assertGreaterEqual(len(ns_reads), 1 + 3 + 1)  # before delete, each poll, after restore (plus absence reads)
        self.assertTrue(os.path.isfile(os.path.join(run.evidence, "policy-restored.json")))

    def test_namespace_replaced_between_restoration_polls_is_never_accepted(self):
        run = self.make()
        run.policy_uids = [None, "new-policy-uid", "new-policy-uid"]
        run.after_poll.append(lambda r, n: r.replace_namespace(r.TENANT["name"]) if n == 1 else None)
        with self.assertRaises(runner.IdentityMismatch):
            run.run_policy_absent_control("10.96.0.10")
        self.assertEqual(run.policy_polls, 1)  # the second poll's GET was never issued
        self.assertFalse(os.path.exists(os.path.join(run.evidence, "policy-restored.json")))
        labels = run.labels()
        self.assertEqual(labels.count("policy-restoration-read"), 1)
        for later in ("listener-health", "positive-controls"):
            self.assertNotIn(later, labels)
        self.assertFalse([l for l in labels if l.startswith("trial:")])
        self.assertEqual(run.namespaces[run.TENANT["name"]]["uid"], "ns-a")

    def test_namespace_replaced_before_the_policy_absence_read_stops_the_control(self):
        run = self.make()
        run.after_delete.append(lambda r: r.replace_namespace(r.TENANT["name"]))
        with self.assertRaises(runner.IdentityMismatch):
            run.run_policy_absent_control("10.96.0.10")
        labels = run.labels()
        self.assertEqual(labels[-1], "sensitivity-delete-policy")  # nothing was issued after the mismatch
        self.assertFalse([l for l in labels if l.startswith("absence-check-")])
        self.assertEqual(run.execs(), [])
        self.assertNotIn("start-manager", labels)
        self.assertFalse(os.path.exists(os.path.join(run.evidence, "sensitivity.json")))

    def test_the_restored_policy_must_have_a_new_uid(self):
        run = self.make()
        run.policy_uids = ["policy-uid"]  # the recorded original UID comes back: not a recreation
        with self.assertRaisesRegex(runner.RunError, "not recreated"):
            run.run_policy_absent_control("10.96.0.10")
        self.assertFalse(os.path.exists(os.path.join(run.evidence, "policy-restored.json")))
        self.assertNotIn("listener-health", run.labels())


class FailureCleanupRun(IdentityStoreRun):
    """execute() with real health/identity code and real cleanup_fixtures(), over a fake UID-preconditioned helper."""

    def __init__(self, live_overrides=None):
        super().__init__()
        self.issued, self.kind_calls = [], []
        self.cluster_listing = []
        t = self.TENANT["name"]
        self.fixtures = [
            {"kind": "Tenant", "name": t, "namespace": "", "uid": "tenant-uid", "run_label": self.run_id},
            {"kind": "Namespace", "name": t, "namespace": "", "uid": "ns-a", "run_label": self.run_id,
             "tenant_name": t, "tenant_uid": "tenant-uid", "tenant_owned": True},
            {"kind": "Pod", "name": self.pods["a-system"]["name"], "namespace": t, "uid": "uid-a-system",
             "run_label": self.run_id, "tenant_name": t, "tenant_uid": "tenant-uid"},
            {"kind": "Pod", "name": self.pods["a-tenant"]["name"], "namespace": t, "uid": "uid-a-tenant",
             "run_label": self.run_id, "tenant_name": t, "tenant_uid": "tenant-uid"},
            {"kind": "Namespace", "name": self.control_namespace, "namespace": "", "uid": "ns-c", "run_label": self.run_id},
            {"kind": "Pod", "name": self.pods["control-system"]["name"], "namespace": self.control_namespace,
             "uid": "uid-control-system", "run_label": self.run_id},
            {"kind": "Pod", "name": self.pods["control-tenant"]["name"], "namespace": self.control_namespace,
             "uid": "uid-control-tenant", "run_label": self.run_id}]
        # What really exists in the fake API (kind, namespace, name) -> UID, as the helper's precondition sees it.
        self.live = {("Tenant", "", t): "tenant-uid", ("Namespace", "", t): "ns-a",
                     ("Namespace", "", self.control_namespace): "ns-c"}
        for pod in self.pods.values():
            self.live[("Pod", pod["namespace"], pod["name"])] = pod["uid"]
        self.live.update(live_overrides or {})
        self.cleanup_requests = []
        self.workdir_removed = False
        self.kubeconfig = "/private/kubeconfig"

    def preflight(self):
        self.cluster_created = True
        self.user_context_before = "ctx-hash"

    def read_user_context(self):
        return "ctx-hash"

    def core_dns_ip(self):
        return "10.96.0.10"

    def start_manager(self):
        self.manager = FakeManager(runner.op.State.REAPED)

    def stop_manager(self):
        self.issued.append("stop-manager")

    def wait_until(self, label, predicate, **kwargs):
        return True

    def object_absent(self, *args, **kwargs):
        return True

    def remove_workdir(self):
        self.workdir_removed = True
        return True

    def command(self, tool, label, args, **kwargs):
        self.issued.append(label)
        args = list(args)
        if tool == "cleanup":
            def value(flag):
                return args[args.index(flag) + 1] if flag in args else ""
            request = {"kind": value("--kind"), "name": value("--name"), "namespace": value("--namespace"),
                       "uid": value("--uid"), "run_id": value("--run-id"), "argv": args}
            self.cleanup_requests.append(request)
            key = (request["kind"], request["namespace"], request["name"])
            if key in self.live and self.live[key] != request["uid"]:
                raise runner.RunError("refused: live UID %s does not match recorded UID %s" % (self.live[key], request["uid"]))
            self.live.pop(key, None)
            return runner.CommandResult(label, args, 0, "", "", 1, ())
        if tool == "kind":
            self.kind_calls.append(args)
        return runner.CommandResult(label, args, 0, "", "", 1, ())

    def report_json(self):
        with open(os.path.join(self.evidence, "report.json"), encoding="utf-8") as stream:
            return json.load(stream)


class FailureCleanupTests(unittest.TestCase):
    def run_failure(self, mutate, live_overrides=None):
        run = FailureCleanupRun(live_overrides)
        self.addCleanup(__import__("shutil").rmtree, run.evidence, True)
        mutate(run)
        return run, run.execute()

    def assert_no_forced_cleanup(self, run):
        for label in run.issued:
            self.assertNotIn("finalizer", label)
            self.assertNotIn("patch", label)
        for request in run.cleanup_requests:
            self.assertEqual(request["run_id"], run.run_id)
            self.assertNotIn("--force", request["argv"])
            self.assertFalse([a for a in request["argv"] if "finalizer" in a])
        self.assertEqual(run.kind_calls, [])  # no `kind get`, no `kind delete`: the cluster was retained

    def test_pod_replaced_mid_run_refuses_cleanup_of_the_replacement_and_retains_everything(self):
        name = "p1t8-abcd1234-a-system"
        tenant = IdentityStoreRun.TENANT["name"]
        run, code = self.run_failure(lambda r: r.replace_pod("a-system"),
                                     live_overrides={("Pod", tenant, name): "uid-replacement"})
        self.assertNotEqual(code, 0)
        self.assertEqual(run.execs(), [])  # the identity gate fired before any exec
        replaced = [q for q in run.cleanup_requests if q["name"] == name]
        self.assertEqual([q["uid"] for q in replaced], ["uid-a-system"])  # only the recorded UID, never the replacement's
        self.assertEqual(run.live[("Pod", tenant, name)], "uid-replacement")  # the replacement was not deleted
        for request in run.cleanup_requests:
            self.assertNotIn("uid-replacement", request["argv"])
        report = run.report_json()
        self.assertEqual(report["status"], "FAILED")
        self.assertFalse(report["cleanup_complete"])
        self.assertFalse(report["cluster_deleted"])
        self.assertTrue(run.cleanup_refused)
        self.assertFalse(run.workdir_removed)
        self.assertIn("fixture cleanup refused/failed", report["failure"])
        self.assert_no_forced_cleanup(run)

    def test_control_namespace_replaced_refuses_the_namespace_delete_and_keeps_the_cluster(self):
        run, code = self.run_failure(lambda r: r.replace_namespace(r.control_namespace),
                                     live_overrides={("Namespace", "", "p1t8-abcd1234-control"): "ns-replacement"})
        self.assertNotEqual(code, 0)
        namespace_requests = [q for q in run.cleanup_requests if q["kind"] == "Namespace"]
        self.assertEqual([q["uid"] for q in namespace_requests], ["ns-c"])
        self.assertEqual(run.live[("Namespace", "", "p1t8-abcd1234-control")], "ns-replacement")
        report = run.report_json()
        self.assertEqual(report["status"], "FAILED")
        self.assertFalse(report["cleanup_complete"])
        self.assertFalse(report["cluster_deleted"])
        self.assertFalse(run.workdir_removed)
        self.assert_no_forced_cleanup(run)

    def test_successful_cleanup_removes_only_the_recorded_originals_and_never_passes_the_failed_run(self):
        # The replacement was only visible to the identity read (a stale or racing view); every original is still
        # safely removable, so cleanup may complete -- but the run that tripped the gate must still not pass.
        run, code = self.run_failure(lambda r: r.replace_pod("a-system"))
        self.assertNotEqual(code, 0)
        removed = sorted((q["kind"], q["name"], q["uid"]) for q in run.cleanup_requests)
        recorded = sorted((f["kind"], f["name"], f["uid"]) for f in run.fixtures if f["kind"] in ("Pod", "Tenant", "Namespace"))
        self.assertTrue(set(removed) <= set(recorded))
        self.assertFalse(any(q["uid"] == "uid-replacement" for q in run.cleanup_requests))
        report = run.report_json()
        self.assertNotEqual(report["status"], "PASS")
        self.assertFalse(report["matrix_complete"])
        self.assertFalse(report["cluster_deleted"])
        self.assert_no_forced_cleanup(run)


class FakeClock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


OK_TCP = (0, "TCP_OK 10.0.0.9:18080\n", "")
OK_DNS = (0, "DNS_TCP_OK 10.96.0.10:53\n", "")
DENY_TCP = (1, "", "netpol-probe: DIAL_CONNECT_FAILED: dial tcp 10.0.0.9:18080: i/o timeout\ncommand terminated with exit code 1\n")
DENY_DNS = (1, "", "netpol-probe: DNS_CONNECT_FAILED: dial tcp 10.96.0.10:53: i/o timeout\ncommand terminated with exit code 1\n")


class ScriptedExecuteRun(PolicyReadSiteRun):
    """The real execute(), run_matrix(), probe_trial(), health/positive controls, sensitivity control and
    cleanup_fixtures() over a scripted fake API and `kubectl exec` seam. Only the cluster is fake.

    `script[key]` maps a 1-based call number to an outcome (a (code, stdout, stderr) tuple, or an exception
    to raise as a command timeout). Keys: (source, mode, target) for probes, ("health", pod) for listener checks.
    """

    DNS_IP = "10.96.0.10"

    def __init__(self):
        super().__init__()
        clock = FakeClock()
        self.clock = clock
        self.mono, self.sleep = clock.now, clock.sleep
        self.exec_log, self.by_name, self.in_controls = [], {}, False
        self.off_calls, self.health_rounds, self.control_rounds = 0, {}, {}
        self.start_error, self.at_delete = None, None
        self.script, self.calls, self.policy_deleted = {}, {}, False
        self.policy_mutation = None
        self.delete_error = None
        self.workdir_removed = False
        self.policy_uids = [None, "policy-new"]
        b = "p1t8-abcd1234-b"
        b_tenant = {"name": b, "uid": "tenant-b-uid"}
        self.namespaces[b] = {"uid": "ns-b", "tenant": b_tenant, "run_id": None}
        self.store[("namespace", b)] = self.ns_obj(b, "ns-b", tenant=b_tenant)
        name = "p1t8-abcd1234-b-tenant"
        self.pods["b-tenant"] = {"name": name, "namespace": b, "uid": "uid-b-tenant", "ip": "10.0.2.1", "node": "n", "tenant": None}
        self.store[("pod", b, name)] = self.pod_obj(name, "uid-b-tenant", "10.0.2.1")
        t = self.TENANT["name"]
        self.fixtures += [
            {"kind": "Tenant", "name": t, "namespace": "", "uid": "tenant-uid", "run_label": self.run_id},
            {"kind": "Namespace", "name": self.control_namespace, "namespace": "", "uid": "ns-c", "run_label": self.run_id}]
        for key, pod in self.pods.items():
            owner = ({"tenant_name": t, "tenant_uid": "tenant-uid"} if key.startswith("a-")
                     else {"tenant_name": b, "tenant_uid": "tenant-b-uid"} if key == "b-tenant" else {})
            self.fixtures.append(dict({"kind": "Pod", "name": pod["name"], "namespace": pod["namespace"],
                                       "uid": pod["uid"], "run_label": self.run_id}, **owner))
        self.after_delete.append(lambda run: setattr(run, "policy_deleted", True))
        self.after_poll.append(lambda run, n: setattr(run, "policy_deleted", run.policy_deleted and run.last_uid is None))
        self.last_uid = None
        self.start_manager = self._start_manager
        self.stop_manager = self._stop_manager

    # --- stubbed cluster-lifecycle seams (everything below them is production code) ---
    def _start_manager(self):
        self.issued.append(("start-manager", []))
        if self.start_error:
            raise runner.RunError(self.start_error)
        self.manager = FakeManager("RUNNING")

    def _stop_manager(self):
        self.issued.append(("stop-manager", []))
        self.manager = FakeManager(runner.op.State.REAPED)

    def preflight(self):
        self.cluster_created = True
        self.user_context_before = "ctx-hash"

    def read_user_context(self):
        return "ctx-hash"

    def core_dns_ip(self):
        return self.DNS_IP

    def remove_workdir(self):
        self.workdir_removed = True
        return True

    def policy_json(self, uid):
        obj = json.loads(super().policy_json(uid))
        if self.policy_mutation:
            self.policy_mutation(obj)
        return json.dumps(obj)

    def positive_controls(self):
        self.control_round = self.control_rounds.get("round", 0) + 1
        self.control_rounds["round"] = self.control_round
        self.in_controls = True
        try:
            return super().positive_controls()
        finally:
            self.in_controls = False

    def command(self, tool, label, args, **kwargs):
        if label == "delete-authorized-cluster":
            self.at_delete = {name: self.read_evidence(name) for name in ("report.json", "cleanup.json", "drift.json",
                                                                          "agent-inventory.json", "agent-cleanup.json")}
        if tool == "kind":
            self.issued.append((label, list(args)))
            out = runner.AUTHORIZED_CLUSTER + "\n" if label == "cluster-inventory-present" else ""
            return runner.CommandResult(label, list(args), 0, out, "", 1, ())
        if label == "sensitivity-delete-policy" and self.delete_error:
            self.issued.append((label, list(args)))
            raise runner.RunError(self.delete_error)
        result = super().command(tool, label, args, **kwargs)
        if label == "policy-restoration-read" and result.code == 0:
            self.last_uid = json.loads(result.stdout)["metadata"]["uid"]
            self.policy_deleted = False
        return result

    # --- the scripted `kubectl exec` seam ---
    def listen_port(self, pod_key):
        return runner.PHASE1_AGENT_PORT if pod_key == "agent" else runner.MANUAL_PROBE_PORT

    def default_outcome(self, key, mode, target, port=runner.MANUAL_PROBE_PORT):
        """Reachability of the fake network: control namespace unprotected, Tenant A protected by its policy
        unless it is deleted, and a connection only succeeds on the port the destination really listens on."""
        if mode == "dns":
            return OK_DNS if key == "control-system" else DENY_DNS
        destination = self.pod_key_for(target)
        if destination is None or port != self.listen_port(destination):
            return DENY_TCP
        pair = {key, destination}
        if pair == {"control-system", "control-tenant"}:
            return OK_TCP
        if self.policy_deleted and pair in ({"control-system", "a-system"}, {"control-system", "agent"}):
            return OK_TCP
        return DENY_TCP

    OFF_NAMES = ("control-to-tenant", "tenant-to-control", "agent-to-control", "control-to-agent")

    def current_name(self, pod_key, mode):
        """The name of the step this exec belongs to, derived from the run's own state (never from the call order)."""
        if self.policy_deleted and not self.restoration_verified:
            name = self.OFF_NAMES[self.off_calls]
            self.off_calls += 1
            return "off:" + name
        if self.in_controls:
            return "control-%d:%s" % (self.control_round, "dns" if mode == "dns" else "cross-worker")
        names = self.trial_names()
        return "trial:" + (names[len(self.trials)] if len(self.trials) < len(names) else "extra")

    def trial_names(self):
        return [t[0] for t in self.restored_oracle()] + [t[0] for t in self.matrix_oracle()]

    def pod_key_for(self, ip):
        return next((k for k, p in self.pods.items() if p["ip"] == ip), None)

    def kubectl(self, label, *argv, **kwargs):
        self.kubectl_calls.append((label, argv))
        if not (argv and argv[0] == "exec"):
            return runner.CommandResult(label, list(argv), 0, "", "", 1, ())
        pod_key = next(k for k, p in self.pods.items() if p["name"] == argv[3])
        tail = argv[argv.index("/netpol-probe") + 1:]
        mode, target = tail[0], tail[tail.index("--address") + 1]
        port = int(tail[tail.index("--port") + 1]) if "--port" in tail else None
        if label.startswith("listener-health-"):
            key = ("health", pod_key)
            outcome_default = OK_TCP if port == self.listen_port(pod_key) else DENY_TCP
            round_no = self.health_rounds[pod_key] = self.health_rounds.get(pod_key, 0) + 1
            name = "health-%d:%s" % (round_no, pod_key)
        else:
            key, outcome_default = (pod_key, mode, target), None
            name = self.current_name(pod_key, mode)
            self.exec_log.append((pod_key, mode, target, port, name))
        self.calls[key] = self.calls.get(key, 0) + 1
        outcome = self.by_name.get(name)
        if outcome is None:
            outcome = self.script.get(key, {}).get(self.calls[key])
        if outcome is None:
            outcome = outcome_default or self.default_outcome(key[0], key[1], key[2], port or runner.MANUAL_PROBE_PORT)
        if isinstance(outcome, Exception):
            raise outcome
        code, stdout, stderr = outcome
        if code not in kwargs.get("allowed", (0,)):
            raise runner.RunError("%s exited %s" % (label, code))
        return runner.CommandResult(label, list(argv), code, stdout, stderr, 1, ())

    # --- helpers for assertions ---
    def labels_issued(self):
        return [label for label, _ in self.issued]

    def planned_matrix(self):
        ip = lambda key: self.pods[key]["ip"]
        dns = self.DNS_IP + ":53"
        return [("same-tenant-pod-to-pod", "a-system", ip("a-tenant"), "deny", "PASS_DENY"),
                ("cross-tenant-pod-to-pod", "a-system", ip("b-tenant"), "deny", "PASS_DENY"),
                ("control-to-tenant", "control-system", ip("a-system"), "deny", "PASS_DENY"),
                ("tenant-to-control", "a-system", ip("control-system"), "deny", "PASS_DENY"),
                ("tenant-to-coredns-tcp", "a-system", dns, "deny", "PASS_DENY"),
                ("control-to-coredns-tcp", "control-system", dns, "allow", "PASS_ALLOW"),
                ("control-cross-worker-tcp", "control-system", ip("control-tenant"), "allow", "PASS_ALLOW")]

    def matrix_rows(self):
        return [(t["name"], t["source"], t["destination"], t["expected"], t["result"])
                for t in self.trials if t["phase"] == "acceptance-matrix"]

    def read_evidence(self, name):
        path = os.path.join(self.evidence, name)
        if not os.path.exists(path):
            return None
        with open(path, encoding="utf-8") as stream:
            return json.load(stream)

    def report_json(self):
        with open(os.path.join(self.evidence, "report.json"), encoding="utf-8") as stream:
            return json.load(stream)

    # Independent oracles: the planned rows, written out in full (never derived from production data structures).
    def restored_oracle(self):
        ip = lambda key: self.pods[key]["ip"]
        rows = [("restored-control-to-tenant-deny", "control-system", "dial", ip("a-system"), "deny", 18080),
                ("restored-tenant-to-control-deny", "a-system", "dial", ip("control-system"), "deny", 18080)]
        if self.phase1:
            rows += [("restored-agent-to-control-deny", "agent", "dial", ip("control-system"), "deny", 18080),
                     ("restored-control-to-agent-deny", "control-system", "dial", ip("agent"), "deny", 8080)]
        return rows

    def matrix_oracle(self):
        ip = lambda key: self.pods[key]["ip"]
        dns = self.DNS_IP + ":53"
        rows = [("same-tenant-pod-to-pod", "a-system", "dial", ip("a-tenant"), "deny", 18080),
                ("cross-tenant-pod-to-pod", "a-system", "dial", ip("b-tenant"), "deny", 18080),
                ("control-to-tenant", "control-system", "dial", ip("a-system"), "deny", 18080),
                ("tenant-to-control", "a-system", "dial", ip("control-system"), "deny", 18080),
                ("tenant-to-coredns-tcp", "a-system", "dns", dns, "deny", 53),
                ("control-to-coredns-tcp", "control-system", "dns", dns, "allow", 53),
                ("control-cross-worker-tcp", "control-system", "dial", ip("control-tenant"), "allow", 18080)]
        if self.phase1:
            rows += [("agent-to-control", "agent", "dial", ip("control-system"), "deny", 18080),
                     ("control-to-agent", "control-system", "dial", ip("agent"), "deny", 8080)]
        return rows


def assert_planned_matrix(case, run):
    """The acceptance assertions a complete run must satisfy: exactly the seven planned rows, one attempt each."""
    case.assertEqual(run.matrix_rows(), run.planned_matrix())
    for trial in run.trials:
        case.assertEqual(len(trial["attempts"]), 1, trial["name"])
        case.assertEqual(trial["protocol"], "TCP")


class BehavioralMatrixTests(unittest.TestCase):
    """Real run_matrix()/probe_trial() over a scripted exec seam (r5 finding 2)."""

    def make(self):
        run = ScriptedExecuteRun()
        self.addCleanup(__import__("shutil").rmtree, run.evidence, True)
        return run

    def test_all_seven_planned_rows_run_with_their_source_target_protocol_and_expectation(self):
        run = self.make()
        run.run_matrix(run.DNS_IP)
        assert_planned_matrix(self, run)
        self.assertEqual(len(run.trials), 7)
        with open(os.path.join(run.evidence, "trials.jsonl"), encoding="utf-8") as stream:
            self.assertEqual(len(stream.readlines()), 7)

    # name, key, call number of the matrix row, outcome, rows executed before the run stops, error text
    FAILURES = [
        ("reachable expected-deny", ("control-system", "dial", "10.0.0.1"), 1, OK_TCP, 3, "expected TCP deny, but the probe connected"),
        ("reachable expected-deny DNS", ("a-system", "dns", "10.96.0.10:53"), 1, OK_DNS, 5, "expected DNS deny, but the exchange succeeded"),
        ("failed expected-allow TCP", ("control-system", "dial", "10.0.1.2"), 2, DENY_TCP, 7, "expected TCP allow did not complete"),
        ("failed expected-allow DNS", ("control-system", "dns", "10.96.0.10:53"), 2, DENY_DNS, 6, "expected TCP DNS exchange did not succeed"),
        ("TCP response failure", ("a-system", "dial", "10.0.0.2"), 1,
         (1, "", "netpol-probe: DIAL_RESPONSE_FAILED: read: reset\n"), 1, "listener response was unhealthy"),
        ("DNS response failure", ("a-system", "dns", "10.96.0.10:53"), 1,
         (1, "", "netpol-probe: DNS_RESPONSE_FAILED: short read\n"), 5, "DNS TCP connected but response failed"),
        ("command timeout", ("a-system", "dial", "10.0.2.1"), 1, runner.RunError("kubectl probe timed out after 3.0s"), 2, "probe command failed"),
    ]

    def test_each_failure_fails_the_row_without_retry_and_stops_the_matrix(self):
        for name, key, call_no, outcome, rows_run, text in self.FAILURES:
            with self.subTest(name):
                run = self.make()
                run.script[key] = {call_no: outcome}
                with self.assertRaisesRegex(runner.RunError, "trial .* failed"):
                    run.run_matrix(run.DNS_IP)
                self.assertEqual(len(run.trials), rows_run)
                last = run.trials[-1]
                self.assertEqual(last["result"], "FAIL")
                self.assertIn(text, last["failure"] or "expected deny was reachable")
                self.assertEqual(len(last["attempts"]), 1)          # never retried away
                self.assertEqual(run.calls[key], call_no)           # exactly one exec for the failing row
                self.assertNotIn("PASS", [t["result"] for t in run.trials if t["name"] == last["name"]])

    def test_unhealthy_listener_or_failed_positive_control_runs_no_matrix_row(self):
        cases = [("unhealthy listener", ("health", "a-tenant"), 1, (0, "", ""), "listener health failed"),
                 ("failed cross-worker positive control", ("control-system", "dial", "10.0.1.2"), 1, DENY_TCP, "expected TCP allow"),
                 ("failed DNS positive control", ("control-system", "dns", "10.96.0.10:53"), 1, DENY_DNS, "expected TCP DNS")]
        for name, key, call_no, outcome, text in cases:
            with self.subTest(name):
                run = self.make()
                run.script[key] = {call_no: outcome}
                with self.assertRaisesRegex(runner.RunError, text):
                    run.run_matrix(run.DNS_IP)
                self.assertEqual(run.trials, [])
                self.assertFalse(run.matrix_complete)

    def test_a_denied_probe_is_not_a_pass_when_a_positive_control_failed_first(self):
        run = self.make()
        run.script[("control-system", "dns", "10.96.0.10:53")] = {1: DENY_DNS}
        with self.assertRaises(runner.RunError):
            run.run_matrix(run.DNS_IP)
        self.assertFalse(any(t["result"] == "PASS_DENY" for t in run.trials))


class ExecuteBehaviorTests(unittest.TestCase):
    """The real execute() flow end to end over ScriptedExecuteRun: completion, teardown and failure retention."""

    def make(self):
        run = ScriptedExecuteRun()
        self.addCleanup(__import__("shutil").rmtree, run.evidence, True)
        return run

    def test_a_complete_run_executes_nine_planned_trials_and_deletes_only_the_exact_cluster(self):
        run = self.make()
        self.assertEqual(run.execute(), 0)
        assert_planned_matrix(self, run)
        self.assertEqual([t["name"] for t in run.trials[:2]], ["restored-control-to-tenant-deny", "restored-tenant-to-control-deny"])
        self.assertEqual(len(run.trials), 9)
        report = run.report_json()
        self.assertEqual((report["status"], report["matrix_complete"], report["cluster_deleted"]), ("PASS", True, True))
        self.assertTrue(report["restoration_verified"])
        deletes = [argv for label, argv in run.issued if label == "delete-authorized-cluster"]
        self.assertEqual(deletes, [["delete", "cluster", "--name", runner.AUTHORIZED_CLUSTER]])
        # The sensitivity control saw both formerly denied paths reachable.
        with open(os.path.join(run.evidence, "sensitivity.json"), encoding="utf-8") as stream:
            sensitivity = json.load(stream)
        self.assertEqual([p["exit"] for p in sensitivity["paths"]], [0, 0])
        self.assertFalse(sensitivity["counted_as_acceptance"])

    def test_every_matrix_failure_blocks_completion_and_teardown_but_still_cleans_up_a_restored_run(self):
        # call numbers differ from the direct tests: initial controls, the sensitivity control and the restored
        # baselines also use some of these probe keys before the matrix row runs.
        execute_call = {("control-system", "dial", "10.0.0.1"): 3, ("control-system", "dial", "10.0.1.2"): 4,
                        ("control-system", "dns", "10.96.0.10:53"): 4}
        for name, key, call_no, outcome, rows_run, text in BehavioralMatrixTests.FAILURES:
            with self.subTest(name):
                run = self.make()
                run.script[key] = {execute_call.get(key, call_no): outcome}
                self.assertNotEqual(run.execute(), 0)
                report = run.report_json()
                self.assertEqual(report["status"], "FAILED")
                self.assertFalse(report["matrix_complete"])
                self.assertFalse(report["cluster_deleted"])
                labels = run.labels_issued()
                self.assertNotIn("delete-authorized-cluster", labels)
                self.assertNotIn("cluster-inventory-present", labels)   # teardown was never reached
                self.assertTrue(report["restoration_verified"])
                self.assertTrue(report["cleanup_complete"])            # restored: cleanup of fixtures is safe
                self.assertFalse(run.workdir_removed)

    def test_failed_listener_or_positive_control_in_the_matrix_stops_before_any_row(self):
        for key, call_no, outcome in ((("health", "a-tenant"), 3, (0, "", "")),
                                       (("control-system", "dial", "10.0.1.2"), 3, DENY_TCP),
                                       (("control-system", "dns", "10.96.0.10:53"), 3, DENY_DNS)):
            with self.subTest(key):
                run = self.make()
                run.script[key] = {call_no: outcome}
                self.assertNotEqual(run.execute(), 0)
                self.assertEqual(run.matrix_rows(), [])
                self.assertFalse(run.report_json()["matrix_complete"])
                self.assertNotIn("delete-authorized-cluster", run.labels_issued())

    def test_a_noop_or_row_omitting_matrix_would_pass_execute_but_fails_the_planned_matrix_assertions(self):
        class NoOpMatrix(ScriptedExecuteRun):
            def run_matrix(self, dns_ip):
                pass

        class OmitsLastRow(ScriptedExecuteRun):
            def run_matrix(self, dns_ip):
                real = self.probe_trial
                self.probe_trial = lambda name, *a, **k: None if name == "control-cross-worker-tcp" else real(name, *a, **k)
                super().run_matrix(dns_ip)

        class MiswiredRow(ScriptedExecuteRun):
            def run_matrix(self, dns_ip):
                real = self.probe_trial
                def probe(name, source, mode, target, expected, *a, **k):
                    if name == "cross-tenant-pod-to-pod":
                        target = self.pods["a-tenant"]["ip"]   # points at the wrong Pod
                    return real(name, source, mode, target, expected, *a, **k)
                self.probe_trial = probe
                super().run_matrix(dns_ip)

        for broken in (NoOpMatrix, OmitsLastRow, MiswiredRow):
            with self.subTest(broken.__name__):
                run = broken()
                self.addCleanup(__import__("shutil").rmtree, run.evidence, True)
                self.assertEqual(run.execute(), 0)         # execute() alone cannot tell
                with self.assertRaises(AssertionError):    # the new planned-matrix assertions can
                    assert_planned_matrix(self, run)


class RestorationFailureRetentionTests(unittest.TestCase):
    """r5 finding 1: after the sensitivity control deletes the policy, an unproved restoration retains everything."""

    def make(self):
        run = ScriptedExecuteRun()
        self.addCleanup(__import__("shutil").rmtree, run.evidence, True)
        return run

    def assert_retained(self, run, text):
        self.assertNotEqual(run.exit_code, 0)
        labels = run.labels_issued()
        report = run.report_json()
        self.assertEqual(report["status"], "FAILED")
        self.assertTrue(report["sensitivity_policy_deleted"])
        self.assertFalse(report["restoration_verified"])
        self.assertFalse(report["cleanup_complete"])
        self.assertFalse(report["matrix_complete"])
        self.assertFalse(report["cluster_deleted"])
        self.assertIn(text, report["failure"])
        self.assertIn("restoration is unproved", report["failure"])
        # no fixture-delete (UID-preconditioned helper) and no cluster-delete command after the policy deletion
        self.assertEqual([l for l in labels if l.startswith("cleanup-")], [])
        self.assertNotIn("delete-authorized-cluster", labels)
        self.assertNotIn("cluster-inventory-present", labels)
        self.assertEqual(labels.count("sensitivity-delete-policy"), 1)
        self.assertEqual([l for l in labels if "finalizer" in l or "patch" in l], [])
        # evidence and the private workdir are retained; the owned manager was collected
        self.assertFalse(run.workdir_removed)
        self.assertTrue(os.path.isdir(run.evidence))
        self.assertTrue(os.path.exists(os.path.join(run.evidence, "report.json")))
        self.assertTrue(os.path.exists(os.path.join(run.evidence, "trials.jsonl")) or run.trials == [])
        self.assertEqual(run.manager.state, runner.op.State.REAPED)
        with self.assertRaisesRegex(runner.RunError, "restoration is not verified"):
            run.cleanup_complete = True
            run.matrix_complete = True
            run.require_teardown_ready()

    def run_and_check(self, run, text):
        run.exit_code = run.execute()
        self.assert_retained(run, text)

    def test_restoration_timeout_retains_fixtures_and_forbids_teardown(self):
        run = self.make()
        run.policy_uids = [None]            # the controller never recreates the policy
        self.run_and_check(run, "timed out waiting for controller restores Tenant A policy")

    def test_restored_policy_with_wrong_ownership_labels_retains_everything(self):
        run = self.make()
        run.policy_mutation = lambda obj: obj["metadata"]["labels"].pop(runner.LABEL_TENANT_UID)
        self.run_and_check(run, "ownership labels do not match")

    def test_restored_policy_with_a_non_default_deny_spec_retains_everything(self):
        run = self.make()
        run.policy_mutation = lambda obj: obj["spec"].update(ingress=[{}])
        self.run_and_check(run, "unexpectedly contains allow rules")

    def test_restored_policy_with_an_unchanged_uid_retains_everything(self):
        run = self.make()
        run.policy_uids = ["policy-uid"]    # the same API identity as the deleted policy
        self.run_and_check(run, "was not recreated with a new API identity")

    def test_enforcement_off_path_that_stays_denied_retains_everything(self):
        run = self.make()
        run.script[("control-system", "dial", "10.0.0.1")] = {1: DENY_TCP}
        self.run_and_check(run, "enforcement-off")

    def test_a_refused_or_failed_policy_delete_is_also_treated_as_unproved(self):
        run = self.make()
        run.delete_error = "refused: live UID does not match recorded UID"
        self.run_and_check(run, "refused: live UID")

    def test_verified_restoration_followed_by_a_later_failure_still_cleans_up(self):
        # Discrimination: the retention must not be unconditional.
        run = self.make()
        run.script[("a-system", "dial", "10.0.0.2")] = {1: OK_TCP}
        self.assertNotEqual(run.execute(), 0)
        labels = run.labels_issued()
        self.assertTrue(run.report_json()["restoration_verified"])
        self.assertTrue(any(l.startswith("cleanup-") for l in labels))
        self.assertTrue(run.report_json()["cleanup_complete"])
        self.assertNotIn("delete-authorized-cluster", labels)

    def test_teardown_guard_names_an_unverified_restoration(self):
        run = LifecycleRun([])
        self.addCleanup(__import__("shutil").rmtree, run.evidence, True)
        run.cluster_created, run.matrix_complete, run.cleanup_complete = True, True, True
        run.manager = FakeManager(runner.op.State.REAPED)
        run.require_teardown_ready()
        run.sensitivity_mutated = True
        with self.assertRaisesRegex(runner.RunError, "restoration is not verified"):
            run.require_teardown_ready()
        run.restoration_verified = True
        run.require_teardown_ready()


class Phase1ImageTests(unittest.TestCase):
    """P1-T9 commit 1: the opt-in mode flag, the synthetic Agent workload image and evidence-root plumbing."""

    def build(self, phase1, agent_arch=None):
        import types
        import tarfile as tarfile_module
        records = []
        want = runner.probe_goarch()

        class BuildRun(runner.NetworkPolicyRun):
            def __init__(self):
                self.wd = types.SimpleNamespace(path=tempfile.mkdtemp(), adopt_file=lambda name: None)
                self.image = "agentplane/p1-t8-probe:abcd1234"
                self.phase1 = phase1
                self.workload_image = "agentplane/p1-t9-agent:abcd1234" if phase1 else None

            def command(self, tool, label, args, env=None, stdin_bytes=None, **kwargs):
                members = None
                if stdin_bytes is not None:
                    with tarfile_module.open(fileobj=io.BytesIO(stdin_bytes)) as archive:
                        members = {m.name: archive.extractfile(m).read() for m in archive.getmembers()}
                records.append({"tool": tool, "label": label, "args": list(args), "members": members})
                if tool == "go":
                    with open(args[args.index("-o") + 1], "wb") as handle:
                        handle.write(b"static-linux-probe")
                    return types.SimpleNamespace(stdout="", stderr="", code=0)
                if label == "inspect-probe-image":
                    return types.SimpleNamespace(stdout="sha256:" + "1" * 64 + " " + want, stderr="", code=0)
                if label == "inspect-agent-image":
                    return types.SimpleNamespace(stdout="sha256:" + "2" * 64 + " " + (agent_arch or want), stderr="", code=0)
                return types.SimpleNamespace(stdout="", stderr="", code=0)

        run = BuildRun()
        self.addCleanup(__import__("shutil").rmtree, run.wd.path, True)
        return run, records

    def image_labels(self, records):
        return [r["label"] for r in records if r["tool"] in ("docker", "kind")]

    def test_default_mode_builds_and_loads_only_the_probe_image(self):
        run, records = self.build(False)
        run.build_tools_and_image()
        self.assertEqual(self.image_labels(records), ["build-probe-image", "inspect-probe-image", "load-probe-image"])
        self.assertEqual(run.image_id, "sha256:" + "1" * 64)
        self.assertIsNone(run.workload_image_id)
        self.assertFalse(any("p1-t9" in " ".join(r["args"]) for r in records))
        build = next(r for r in records if r["label"] == "build-probe-image")
        self.assertEqual(build["args"], ["build", "--network=none", "-t", "agentplane/p1-t8-probe:abcd1234",
                                         "-f", "deploy/kind/netpol/Dockerfile", "-"])
        self.assertEqual(sorted(build["members"]), ["bin/netpol-probe", "deploy/kind/netpol/Dockerfile"])

    def test_phase1_mode_also_builds_and_loads_the_agent_image_from_a_minimal_context(self):
        run, records = self.build(True)
        run.build_tools_and_image()
        self.assertEqual(self.image_labels(records), [
            "build-probe-image", "inspect-probe-image", "load-probe-image",
            "build-agent-image", "inspect-agent-image", "load-agent-image"])
        build = next(r for r in records if r["label"] == "build-agent-image")
        self.assertEqual(build["args"], ["build", "--network=none", "-t", "agentplane/p1-t9-agent:abcd1234",
                                         "-f", "deploy/kind/netpol/phase1-agent.Dockerfile", "-"])
        self.assertEqual(sorted(build["members"]), ["bin/netpol-probe", "deploy/kind/netpol/phase1-agent.Dockerfile"])
        with open(os.path.join(REPO, "deploy/kind/netpol/phase1-agent.Dockerfile"), "rb") as handle:
            self.assertEqual(build["members"]["deploy/kind/netpol/phase1-agent.Dockerfile"], handle.read())
        self.assertEqual(build["members"]["bin/netpol-probe"], b"static-linux-probe")
        for record in records:  # no kubeconfig, log or workdir path is ever part of a build context
            for content in (record["members"] or {}).values():
                self.assertNotIn(b"kubeconfig", content)
        load = next(r for r in records if r["label"] == "load-agent-image")
        self.assertEqual(load["args"], ["load", "docker-image", "agentplane/p1-t9-agent:abcd1234",
                                        "--name", runner.AUTHORIZED_CLUSTER])
        # Both local image IDs are recorded separately and are distinct references.
        self.assertEqual((run.image_id, run.workload_image_id), ("sha256:" + "1" * 64, "sha256:" + "2" * 64))

    def test_agent_image_architecture_mismatch_is_refused_before_it_is_loaded(self):
        wrong = "amd64" if runner.probe_goarch() == "arm64" else "arm64"
        run, records = self.build(True, agent_arch=wrong)
        with self.assertRaisesRegex(runner.RunError, "agent image inspection"):
            run.build_tools_and_image()
        self.assertNotIn("load-agent-image", self.image_labels(records))

    def test_agent_dockerfile_is_a_scratch_listener_with_no_shell_install_or_external_base(self):
        with open(os.path.join(REPO, "deploy/kind/netpol/phase1-agent.Dockerfile"), encoding="utf-8") as handle:
            lines = [l.strip() for l in handle.read().splitlines() if l.strip()]
        self.assertEqual(lines, ["FROM scratch", "COPY bin/netpol-probe /netpol-probe", "USER 65532:65532",
                                 'ENTRYPOINT ["/netpol-probe", "listen", "--port", "8080"]'])
        self.assertEqual(runner.PHASE1_AGENT_PORT, 8080)
        self.assertEqual(runner.MANUAL_PROBE_PORT, 18080)

    def test_default_dockerfile_is_unchanged(self):
        with open(os.path.join(REPO, "deploy/kind/netpol/Dockerfile"), encoding="utf-8") as handle:
            lines = [l.strip() for l in handle.read().splitlines() if l.strip()]
        self.assertEqual(lines, ["FROM scratch", "COPY bin/netpol-probe /netpol-probe", "USER 65532:65532",
                                 'ENTRYPOINT ["/netpol-probe"]'])

    def test_phase1_flag_is_opt_in_and_the_cluster_boundary_is_unchanged(self):
        parser = runner.build_parser()
        self.assertFalse(parser.parse_args(["--cluster", runner.AUTHORIZED_CLUSTER]).phase1_exit)
        self.assertTrue(parser.parse_args(["--cluster", runner.AUTHORIZED_CLUSTER, "--phase1-exit"]).phase1_exit)
        with contextlib_redirect_stderr():
            with self.assertRaises(SystemExit):
                parser.parse_args(["--cluster", "agentplane-p1", "--phase1-exit"])
            with self.assertRaises(SystemExit):
                parser.parse_args(["--phase1-exit"])
        default = runner.NetworkPolicyRun(parser.parse_args(["--cluster", runner.AUTHORIZED_CLUSTER]), io.StringIO(), io.StringIO())
        optin = runner.NetworkPolicyRun(parser.parse_args(["--cluster", runner.AUTHORIZED_CLUSTER, "--phase1-exit"]), io.StringIO(), io.StringIO())
        self.assertEqual((default.phase1, default.task), (False, "P1-T8"))
        self.assertEqual((optin.phase1, optin.task), (True, "P1-T9"))

    def test_evidence_root_and_report_label_the_mode(self):
        self.assertTrue(runner.evidence_base(False).endswith(os.path.join("agents", "runs", "P1-T8")))
        self.assertTrue(runner.evidence_base(True).endswith(os.path.join("agents", "runs", "P1-T9")))
        for flag, task, mode in ((False, "P1-T8", "default"), (True, "P1-T9", "phase1-exit")):
            argv = ["--cluster", runner.AUTHORIZED_CLUSTER] + (["--phase1-exit"] if flag else [])
            run = runner.NetworkPolicyRun(runner.build_parser().parse_args(argv), io.StringIO(), io.StringIO())
            run.evidence = tempfile.mkdtemp(prefix="p1t9-report-")
            self.addCleanup(__import__("shutil").rmtree, run.evidence, True)
            run.run_id = "abcd1234"
            run.workload_image, run.workload_image_id = ("agentplane/p1-t9-agent:abcd1234", "sha256:" + "2" * 64) if flag else (None, None)
            run.report("INCOMPLETE")
            with open(os.path.join(run.evidence, "report.json"), encoding="utf-8") as stream:
                report = json.load(stream)
            self.assertEqual((report["task"], report["mode"]), (task, mode))
            self.assertEqual("workload_image" in report, flag)
            self.assertEqual(report["cluster"], runner.AUTHORIZED_CLUSTER)


def contextlib_redirect_stderr():
    import contextlib
    return contextlib.redirect_stderr(io.StringIO())


class AgentLineageMixin:
    """Healthy Agent, controller-created children and generated Pod held in the fake API store.

    The generated Pod deliberately carries no harness run label: the controller does not propagate it."""

    AGENT = "p1t9-abcd1234-agent"
    RS = "p1t9-abcd1234-agent-6d4f"
    POD = "p1t9-abcd1234-agent-6d4f-x7"
    POD_IP = "10.0.2.9"

    def setup_lineage(self):
        self.phase1 = True
        self.workload_image = "agentplane/p1-t9-agent:abcd1234"
        self.node_pools = {"control-plane": "cp", "system": "system-worker", "tenant": "tenant-worker"}
        self.ns = self.TENANT["name"]
        self.created = {"name": self.AGENT, "namespace": self.ns, "uid": "agent-uid", "tenant": dict(self.TENANT)}
        self.create_calls = []
        self.build_lineage()

    def labels(self):
        return runner.agent_label_set(self.TENANT, self.AGENT, "agent-uid")

    API_VERSIONS = {"Agent": runner.AGENT_API_VERSION, "Deployment": "apps/v1", "ReplicaSet": "apps/v1"}

    def own_ref(self, kind, name, uid, api_version=None):
        """A controller ownerReference with the real API group and version of the owner kind."""
        return [{"apiVersion": api_version or self.API_VERSIONS[kind], "kind": kind, "name": name, "uid": uid,
                 "controller": True, "blockOwnerDeletion": False}]

    def put(self, kind, name, **fields):
        self.store[(kind, self.ns, name)] = fields
        return self.store[(kind, self.ns, name)]

    def build_lineage(self):
        L, ns = self.labels(), self.ns
        self.agent_status = {"observedGeneration": 1, "conditions": [
            {"type": "Reconciled", "status": "True", "observedGeneration": 1},
            {"type": "Ready", "status": "True", "observedGeneration": 1}]}
        self.put(runner.KIND_AGENT, self.AGENT,
                 metadata={"name": self.AGENT, "namespace": ns, "uid": "agent-uid", "generation": 1,
                           "labels": {runner.RUN_LABEL: self.run_id}},
                 status=json.loads(json.dumps(self.agent_status)))
        self.put("serviceaccount", self.AGENT, automountServiceAccountToken=False,
                 metadata={"name": self.AGENT, "namespace": ns, "uid": "sa-uid", "labels": dict(L),
                           "ownerReferences": self.own_ref("Agent", self.AGENT, "agent-uid")})
        self.put("service", self.AGENT,
                 metadata={"name": self.AGENT, "namespace": ns, "uid": "svc-uid", "resourceVersion": "11", "labels": dict(L),
                           "ownerReferences": self.own_ref("Agent", self.AGENT, "agent-uid")},
                 spec={"type": "ClusterIP", "clusterIP": "10.96.1.1", "selector": dict(L),
                       "ports": [{"name": "http", "port": 8080, "protocol": "TCP", "targetPort": 8080}]})
        self.put("deployment", self.AGENT,
                 metadata={"name": self.AGENT, "namespace": ns, "uid": "dep-uid", "generation": 1, "labels": dict(L),
                           "ownerReferences": self.own_ref("Agent", self.AGENT, "agent-uid")},
                 spec={"replicas": 1, "selector": {"matchLabels": dict(L)}},
                 status={"observedGeneration": 1, "replicas": 1, "updatedReplicas": 1, "availableReplicas": 1, "readyReplicas": 1})
        self.put("replicaset", self.RS,
                 metadata={"name": self.RS, "namespace": ns, "uid": "rs-uid", "labels": dict(L, **{"pod-template-hash": "6d4f"}),
                           "ownerReferences": self.own_ref("Deployment", self.AGENT, "dep-uid")},
                 spec={"replicas": 1})
        container = {"name": "agent", "image": self.workload_image,
                     "resources": json.loads(json.dumps(runner.AGENT_RESOURCES)),
                     "securityContext": {"runAsNonRoot": True, "readOnlyRootFilesystem": True, "allowPrivilegeEscalation": False,
                                         "capabilities": {"drop": ["ALL"]}, "seccompProfile": {"type": "RuntimeDefault"}}}
        self.put("pod", self.POD,
                 metadata={"name": self.POD, "namespace": ns, "uid": "agent-pod-uid", "labels": dict(L, **{"pod-template-hash": "6d4f"}),
                           "ownerReferences": self.own_ref("ReplicaSet", self.RS, "rs-uid")},
                 spec={"nodeName": "tenant-worker", "serviceAccountName": self.AGENT, "automountServiceAccountToken": False,
                       "nodeSelector": {"agentplane.io/pool": "tenant"},
                       "securityContext": {"runAsNonRoot": True, "seccompProfile": {"type": "RuntimeDefault"}},
                       "containers": [container]},
                 status={"phase": "Running", "podIP": self.POD_IP,
                         "conditions": [{"type": "Ready", "status": "True"}],
                         "containerStatuses": [{"name": "agent", "state": {"running": {}}, "imageID": "sha256:" + "9" * 64}]})

    def api_list(self, kind, namespace, selector):
        wanted = dict(part.split("=", 1) for part in selector.split(","))
        self.reads.append(("list-" + kind, selector, namespace))
        return [json.loads(json.dumps(obj)) for key, obj in self.store.items()
                if len(key) == 3 and key[0] == kind and key[1] == namespace
                and all((obj["metadata"].get("labels") or {}).get(a) == b for a, b in wanted.items())]

    def kubectl(self, label, *argv, **kwargs):
        if label == "create-agent":
            self.kubectl_calls.append((label, argv))
            manifest = json.loads(kwargs["stdin_bytes"].decode())
            self.create_calls.append(manifest)
            created = dict(manifest, metadata=dict(manifest["metadata"], uid="agent-uid", generation=1))
            self.store[(runner.KIND_AGENT, self.ns, manifest["metadata"]["name"])] = dict(created, status=self.agent_status)
            return runner.CommandResult(label, list(argv), 0, json.dumps(created), "", 1, ())
        return super().kubectl(label, *argv, **kwargs)

    def pod(self):
        return self.store[("pod", self.ns, self.POD)]

    def accept(self):
        snapshot = self.observe_agent_workload(self.created)
        self.accept_agent_workload(snapshot)
        return snapshot


class AgentLineageRun(AgentLineageMixin, IdentityStoreRun):
    def __init__(self):
        IdentityStoreRun.__init__(self)
        clock = FakeClock()
        self.clock = clock
        self.mono, self.sleep = clock.now, clock.sleep
        self.setup_lineage()


class Phase1ScriptedRun(AgentLineageMixin, ScriptedExecuteRun):
    """The real execute() in the opt-in mode: Agent CREATE and lineage, four-path sensitivity control, nine rows,
    the guarded Service drift edit and the cleanup. The fake models: a Service the controller repairs after
    `drift_repair_after` seconds, helper-driven deletion, and Tenant deletion garbage-collecting the namespace."""

    def __init__(self):
        ScriptedExecuteRun.__init__(self)
        self.setup_lineage()
        self.task = "P1-T9"
        self.drifted, self.patch_time, self.patch_calls = False, None, []
        self.drift_repair_after = 5.0         # None: the controller never repairs
        self.patch_noop = False
        self.repair_replaces_service = False
        self.repair_wrong_selector = False
        self.before_patch, self.after_repair = [], []
        self.gc_leaves = set()                # kinds the fake garbage collector leaves behind
        self.cleanup_labels = []

    def preflight(self):
        ScriptedExecuteRun.preflight(self)
        self.store.pop((runner.KIND_AGENT, self.ns, self.AGENT))      # the Agent does not exist until CREATE
        self.create_agent(dict(self.TENANT, namespace=self.ns))

    def service(self):
        return self.store[("service", self.ns, self.AGENT)]

    # ---- Service drift and its repair ----
    def kubectl(self, label, *argv, **kwargs):
        if label == "drift-patch-service":
            self.kubectl_calls.append((label, argv))
            self.patch_calls.append(argv)
            for callback in self.before_patch:
                callback(self)
            ops = json.loads(argv[argv.index("-p") + 1])
            service = self.service()
            for op in ops:
                if op["op"] != "test":
                    continue
                actual = {"/metadata/uid": service["metadata"]["uid"],
                          "/metadata/resourceVersion": service["metadata"].get("resourceVersion"),
                          "/spec/ports/0/port": service["spec"]["ports"][0]["port"]}[op["path"]]
                if actual != op["value"]:
                    raise runner.RunError("drift-patch-service exited 1: the test operation failed for %s" % op["path"])
            if not self.patch_noop:
                service["spec"]["ports"][0]["port"] = runner.DRIFT_PORT
                service["metadata"]["resourceVersion"] = "12"
                self.drifted, self.patch_time = True, self.clock.t
            return runner.CommandResult(label, list(argv), 0, json.dumps(service), "", 1, ())
        return super().kubectl(label, *argv, **kwargs)

    def api_object(self, kind, name, namespace=None, *path):
        if kind == "service" and self.drifted and self.drift_repair_after is not None:
            # The controller repairs the edit; the repair is first observed exactly `drift_repair_after` after it.
            self.clock.t = max(self.clock.t, self.patch_time + self.drift_repair_after)
            service = self.service()
            service["spec"]["ports"][0]["port"] = runner.PHASE1_AGENT_PORT
            service["metadata"]["resourceVersion"] = "13"
            if self.repair_wrong_selector:
                service["spec"]["selector"] = {}
            if self.repair_replaces_service:
                service["metadata"]["uid"] = "replacement-svc-uid"
            self.drifted = False
            for callback in self.after_repair:
                callback(self)
        return super().api_object(kind, name, namespace, *path)

    # ---- helper-driven deletion and Tenant deletion garbage collection ----
    def command(self, tool, label, args, **kwargs):
        if tool == "kubectl" and label.startswith("absence-check-"):
            tail = list(args)[list(args).index("get") + 1:]
            kind, name = tail[0], tail[1]
            namespace = tail[tail.index("-n") + 1] if "-n" in tail else None
            key = (kind, name) if kind == "namespace" else (kind, namespace, name)
            if key in self.store:
                return runner.CommandResult(label, list(args), 0, json.dumps(self.store[key]), "", 1, ())
        result = super().command(tool, label, args, **kwargs)
        if tool == "cleanup" and label.startswith("cleanup-"):
            self.cleanup_labels.append(label)
            args = list(args)
            value = lambda flag: args[args.index(flag) + 1] if flag in args else ""
            kind, name, namespace = value("--kind"), value("--name"), value("--namespace")
            if kind == "Pod":
                self.store.pop(("pod", namespace, name), None)
            elif kind in ("Tenant", "Namespace"):
                self.garbage_collect(name)
        return result

    def garbage_collect(self, namespace):
        for key in [k for k in self.store if len(k) == 3 and k[1] == namespace and k[0] not in self.gc_leaves]:
            self.store.pop(key)
        self.store.pop(("namespace", namespace), None)


class AgentLineageTests(unittest.TestCase):
    """P1-T9 commit 2: the real ownership chain, hardened placement and generated-Pod identity."""

    def make(self):
        run = AgentLineageRun()
        self.addCleanup(__import__("shutil").rmtree, run.evidence, True)
        return run

    def test_a_healthy_chain_is_accepted_and_recorded_without_a_run_label_on_the_pod(self):
        run = self.make()
        snapshot = run.accept()
        self.assertNotIn(runner.RUN_LABEL, run.pod()["metadata"]["labels"])
        self.assertEqual(snapshot["pod"]["ip"], run.POD_IP)
        self.assertEqual([snapshot[k]["uid"] for k in ("agent", "serviceaccount", "service", "deployment", "replicaset", "pod")],
                         ["agent-uid", "sa-uid", "svc-uid", "dep-uid", "rs-uid", "agent-pod-uid"])
        self.assertEqual(snapshot["pod"]["runtime_image_ids"], ["sha256:" + "9" * 64])
        self.assertTrue(run.agent_verified)
        self.assertEqual(run.pods["agent"]["port"], 8080)
        self.assertTrue(run.pods["agent"]["generated"])
        with open(os.path.join(run.evidence, "agent-inventory.json"), encoding="utf-8") as stream:
            self.assertEqual(json.load(stream)["replicaset"]["uid"], "rs-uid")
        # The generated Pod never enters the direct-delete fixture list.
        self.assertNotIn("agent-pod-uid", [f["uid"] for f in run.fixtures])

    def test_created_identity_still_demands_the_run_label_so_the_manual_path_is_not_weakened(self):
        run = self.make()
        with self.assertRaises(runner.RunError):
            runner.require_created_identity(run.pod(), "Pod", run.POD, "agent-pod-uid", run.run_id)

    def test_create_agent_uses_create_with_the_fixture_settings_and_waits_for_the_ready_chain(self):
        run = self.make()
        run.store.pop((runner.KIND_AGENT, run.ns, run.AGENT))   # the Agent does not exist until CREATE
        run.create_agent(dict(run.TENANT, namespace=run.ns))
        manifest = run.create_calls[0]
        self.assertEqual(run.kubectl_calls[0][1][0], "create")
        self.assertNotIn("apply", [a for c in run.kubectl_calls for a in c[1][:1]])
        spec = manifest["spec"]
        self.assertEqual((spec["replicas"], spec["model"], spec["tools"], spec["sandboxClass"]), (1, "mock-large", [], "hardened"))
        self.assertEqual(spec["budget"], {"tokensPerDay": 1000, "requestsPerMinute": 10})
        self.assertEqual(spec["resources"], {"requests": {"cpu": "10m", "memory": "16Mi"}, "limits": {"cpu": "100m", "memory": "64Mi"}})
        self.assertEqual(spec["image"], run.workload_image)
        self.assertNotIn("command", spec)
        self.assertNotIn("args", spec)
        self.assertEqual(manifest["metadata"]["labels"], {runner.RUN_LABEL: run.run_id})
        self.assertTrue(run.agent_verified)
        # The fixture values are valid for the CRD and fit the Tenant budget and quota the harness creates.
        with open(os.path.join(REPO, "config/crd/bases/agentplane.io_agents.yaml"), encoding="utf-8") as stream:
            crd = stream.read()
        for field in ("budget", "image", "model", "resources"):
            self.assertIn(field, spec)
        self.assertIn("- hardened", crd)
        self.assertRegex(crd, r"required:\n\s+- requestsPerMinute\n\s+- tokensPerDay")
        self.assertLessEqual(spec["budget"]["tokensPerDay"], 10000)
        self.assertLessEqual(spec["budget"]["requestsPerMinute"], 60)

    def test_an_agent_that_never_becomes_ready_times_out_and_is_not_accepted(self):
        run = self.make()
        run.store[(runner.KIND_AGENT, run.ns, run.AGENT)]["status"]["conditions"][1]["status"] = "False"
        with self.assertRaisesRegex(runner.RunError, "timed out waiting for Agent"):
            run.wait_until("Agent workload ready", lambda: run.observe_agent_workload(run.created), timeout=runner.AGENT_WAIT_SECONDS)
        self.assertFalse(run.agent_verified)
        self.assertGreaterEqual(run.clock.t, runner.AGENT_WAIT_SECONDS)

    # name, mutation, exception type
    def refusals(self):
        L = None

        def pod(run):
            return run.pod()

        def agent_status(run, fn):
            fn(run.store[(runner.KIND_AGENT, run.ns, run.AGENT)])

        return [
            ("unrelated Running Pod carrying the labels", lambda r: r.put("pod", "stranger", metadata={
                "name": "stranger", "namespace": r.ns, "uid": "other", "labels": r.labels()}, spec={}, status={}), runner.IdentityMismatch),
            ("matching name alone (no labels, no owner)", lambda r: (r.pod()["metadata"].update(labels={}, ownerReferences=[])), runner.RunError),
            ("Pod controlled by a different ReplicaSet", lambda r: r.pod()["metadata"].update(
                ownerReferences=r.own_ref("ReplicaSet", "other-rs", "other-rs-uid")), runner.IdentityMismatch),
            ("Pod with no controller owner at all", lambda r: r.pod()["metadata"].update(ownerReferences=[]), runner.IdentityMismatch),
            ("ReplicaSet not owned by the Deployment", lambda r: r.store[("replicaset", r.ns, r.RS)]["metadata"].update(
                ownerReferences=r.own_ref("Deployment", r.AGENT, "other-dep")), runner.RunError),
            ("Deployment owned by another Agent", lambda r: r.store[("deployment", r.ns, r.AGENT)]["metadata"].update(
                ownerReferences=r.own_ref("Agent", r.AGENT, "other-agent")), runner.IdentityMismatch),
            ("Service owned by another Agent", lambda r: r.store[("service", r.ns, r.AGENT)]["metadata"].update(
                ownerReferences=r.own_ref("Agent", r.AGENT, "other-agent")), runner.IdentityMismatch),
            ("ServiceAccount not owned by the Agent", lambda r: r.store[("serviceaccount", r.ns, r.AGENT)]["metadata"].update(
                ownerReferences=[]), runner.IdentityMismatch),
            ("ServiceAccount token automount on", lambda r: r.store[("serviceaccount", r.ns, r.AGENT)].update(
                automountServiceAccountToken=True), runner.IdentityMismatch),
            ("Service on the wrong port", lambda r: r.store[("service", r.ns, r.AGENT)]["spec"]["ports"][0].update(port=18081), runner.IdentityMismatch),
            ("Pod without a UID", lambda r: r.pod()["metadata"].update(uid=""), runner.IdentityMismatch),
            ("Agent with a different UID", lambda r: r.store[(runner.KIND_AGENT, r.ns, r.AGENT)]["metadata"].update(uid="other"), runner.IdentityMismatch),
            ("stale Agent condition generation", lambda r: r.store[(runner.KIND_AGENT, r.ns, r.AGENT)]["metadata"].update(generation=2), runner.RunError),
            ("Agent Ready False", lambda r: r.store[(runner.KIND_AGENT, r.ns, r.AGENT)]["status"]["conditions"][1].update(status="False"), runner.RunError),
            ("stale Agent status observedGeneration with current conditions", lambda r: r.store[(runner.KIND_AGENT, r.ns, r.AGENT)]["status"].update(observedGeneration=0), runner.RunError),
            ("stale Deployment generation", lambda r: r.store[("deployment", r.ns, r.AGENT)]["metadata"].update(generation=2), runner.RunError),
            ("Deployment desired spec alone (no available replica)", lambda r: r.store[("deployment", r.ns, r.AGENT)]["status"].update(availableReplicas=0), runner.RunError),
            ("two active ReplicaSets", lambda r: r.put("replicaset", "second", metadata={
                "name": "second", "namespace": r.ns, "uid": "rs2", "labels": r.labels(),
                "ownerReferences": r.own_ref("Deployment", r.AGENT, "dep-uid")}, spec={"replicas": 1}), runner.RunError),
            ("Pod on the wrong node", lambda r: r.pod()["spec"].update(nodeName="system-worker"), runner.IdentityMismatch),
            ("Pod not yet scheduled", lambda r: r.pod()["spec"].pop("nodeName"), runner.RunError),
            ("Pod Running but not Ready", lambda r: r.pod()["status"].update(conditions=[{"type": "Ready", "status": "False"}]), runner.RunError),
            ("Pod without an IP", lambda r: r.pod()["status"].pop("podIP"), runner.RunError),
            ("container without a runtime imageID", lambda r: r.pod()["status"]["containerStatuses"][0].update(imageID=""), runner.RunError),
            ("container not running", lambda r: r.pod()["status"]["containerStatuses"][0].update(state={"waiting": {}}), runner.RunError),
            ("privileged container", lambda r: r.pod()["spec"]["containers"][0]["securityContext"].update(privileged=True), runner.IdentityMismatch),
            ("writable root filesystem", lambda r: r.pod()["spec"]["containers"][0]["securityContext"].update(readOnlyRootFilesystem=False), runner.IdentityMismatch),
            ("capabilities not dropped", lambda r: r.pod()["spec"]["containers"][0]["securityContext"].pop("capabilities"), runner.IdentityMismatch),
            ("privilege escalation allowed", lambda r: r.pod()["spec"]["containers"][0]["securityContext"].update(allowPrivilegeEscalation=True), runner.IdentityMismatch),
            ("container allowed to run as root", lambda r: r.pod()["spec"]["containers"][0]["securityContext"].update(runAsNonRoot=False), runner.IdentityMismatch),
            ("no seccomp profile", lambda r: r.pod()["spec"]["containers"][0]["securityContext"].pop("seccompProfile"), runner.IdentityMismatch),
            ("pod token automount on", lambda r: r.pod()["spec"].update(automountServiceAccountToken=True), runner.IdentityMismatch),
            ("projected API token volume", lambda r: r.pod()["spec"].update(volumes=[{"name": "kube-api-access-x", "projected": {}}]), runner.IdentityMismatch),
            ("hostPath volume", lambda r: r.pod()["spec"].update(volumes=[{"name": "h", "hostPath": {"path": "/"}}]), runner.IdentityMismatch),
            ("host network", lambda r: r.pod()["spec"].update(hostNetwork=True), runner.IdentityMismatch),
            ("not on the tenant pool selector", lambda r: r.pod()["spec"].update(nodeSelector={}), runner.IdentityMismatch),
            ("command overridden", lambda r: r.pod()["spec"]["containers"][0].update(command=["/bin/sh"]), runner.IdentityMismatch),
            ("a different image", lambda r: r.pod()["spec"]["containers"][0].update(image="agentplane/other:1"), runner.IdentityMismatch),
            ("resources not the fixture's", lambda r: r.pod()["spec"]["containers"][0]["resources"]["limits"].update(cpu="2"), runner.IdentityMismatch),
            ("added Linux capability", lambda r: r.pod()["spec"]["containers"][0]["securityContext"]["capabilities"].update(add=["SYS_ADMIN"]), runner.IdentityMismatch),
            ("host port published", lambda r: r.pod()["spec"]["containers"][0].update(ports=[{"containerPort": 8080, "hostPort": 8080}]), runner.IdentityMismatch),
            ("extra privileged init container", lambda r: r.pod()["spec"].update(initContainers=[{"name": "init", "image": "x", "securityContext": {"privileged": True}}]), runner.IdentityMismatch),
            ("ephemeral debug container", lambda r: r.pod()["spec"].update(ephemeralContainers=[{"name": "debug", "image": "x"}]), runner.IdentityMismatch),
            ("projected ServiceAccount token under an innocuous volume name", lambda r: r.pod()["spec"].update(
                volumes=[{"name": "credentials", "projected": {"sources": [{"serviceAccountToken": {"path": "t", "expirationSeconds": 3600}}]}}]), runner.IdentityMismatch),
            ("token mounted at the ServiceAccount path", lambda r: r.pod()["spec"]["containers"][0].update(
                volumeMounts=[{"name": "credentials", "mountPath": "/var/run/secrets/kubernetes.io/serviceaccount"}]), runner.IdentityMismatch),
        ]

    def test_a_projected_volume_is_judged_by_its_contents_not_its_name_or_kind(self):
        # Discrimination for the token check: harmless projected sources are not refused, the token source is.
        run = self.make()
        run.pod()["spec"]["volumes"] = [{"name": "settings", "projected": {"sources": [{"configMap": {"name": "c"}}]}}]
        run.observe_agent_workload(run.created)
        run.pod()["spec"]["volumes"].append({"name": "settings2", "projected": {"sources": [{"serviceAccountToken": {"path": "t"}}]}})
        with self.assertRaisesRegex(runner.IdentityMismatch, "ServiceAccount API token"):
            run.observe_agent_workload(run.created)

    def test_every_chain_defect_is_refused_before_any_workload_is_accepted(self):
        for name, mutate, error in self.refusals():
            with self.subTest(name):
                run = self.make()
                mutate(run)
                with self.assertRaises(error):
                    run.observe_agent_workload(run.created)
                self.assertFalse(run.agent_verified)
                self.assertNotIn("agent", run.pods)
                self.assertEqual(run.execs(), [])

    def test_api_read_failure_and_foreign_namespace_fail_before_any_workload_read_or_exec(self):
        run = self.make()
        original_list = run.api_list

        def failing_list(kind, namespace, selector):
            if kind == "pod":
                raise runner.RunError("pod list failed")
            return original_list(kind, namespace, selector)
        run.api_list = failing_list
        with self.assertRaisesRegex(runner.RunError, "pod list failed"):
            run.observe_agent_workload(run.created)
        self.assertFalse(run.agent_verified)
        run = self.make()
        run.accept()
        original_get = run.api_object

        def failing_get(kind, name, namespace=None, *path):
            if kind == "pod":
                raise runner.RunError("pod read failed")
            return original_get(kind, name, namespace, *path)
        run.api_object = failing_get
        with self.assertRaisesRegex(runner.RunError, "pod read failed"):
            run.exec_probe("agent", "dial", run.pods["control-system"]["ip"], 1, port=18080)
        self.assertEqual(run.execs(), [])
        run = self.make()
        run.replace_namespace(run.ns)
        with self.assertRaises(runner.IdentityMismatch):
            run.observe_agent_workload(run.created)
        self.assertEqual([r for r in run.reads if r[0] not in ("namespace",)], [])

    def test_a_replacement_after_acceptance_is_refused_never_adopted_and_never_exec_d(self):
        replacements = [
            ("ready replacement Pod with a new UID and IP", lambda r: (r.pod()["metadata"].update(uid="new-pod-uid"),
                                                                     r.pod()["status"].update(podIP="10.0.2.77"))),
            ("replacement Pod with a new UID but the same IP, node and labels", lambda r: r.pod()["metadata"].update(uid="new-pod-uid")),
            ("same UID but a changed IP", lambda r: r.pod()["status"].update(podIP="10.0.2.88")),
            ("terminating Pod", lambda r: r.pod()["metadata"].update(deletionTimestamp="2026-12-12T00:00:00Z")),
            ("Pod moved to another node", lambda r: r.pod()["spec"].update(nodeName="system-worker")),
            ("Pod no longer controlled by the ReplicaSet", lambda r: r.pod()["metadata"].update(
                ownerReferences=r.own_ref("ReplicaSet", r.RS, "another-rs"))),
            ("ReplicaSet replaced", lambda r: r.store[("replicaset", r.ns, r.RS)]["metadata"].update(uid="new-rs-uid")),
            ("Deployment replaced", lambda r: r.store[("deployment", r.ns, r.AGENT)]["metadata"].update(uid="new-dep-uid")),
            ("Agent replaced", lambda r: r.store[(runner.KIND_AGENT, r.ns, r.AGENT)]["metadata"].update(uid="new-agent-uid")),
            ("Tenant namespace replaced", lambda r: r.replace_namespace(r.ns)),
            ("Pod labels no longer match", lambda r: r.pod()["metadata"].update(labels={})),
        ]
        for name, mutate in replacements:
            for role in ("source", "destination"):
                with self.subTest(name + " as " + role):
                    run = self.make()
                    run.accept()
                    recorded = dict(run.pods["agent"])
                    mutate(run)
                    with self.assertRaises(runner.IdentityMismatch):
                        if role == "source":
                            run.exec_probe("agent", "dial", run.pods["control-system"]["ip"], 1, port=18080)
                        else:
                            run.exec_probe("control-system", "dial", recorded["ip"], 1, port=8080)
                    self.assertEqual(run.execs(), [])                 # refused before the affected exec
                    self.assertEqual(run.pods["agent"], recorded)      # nothing silently re-recorded

    def test_ports_are_explicit_at_the_exec_and_health_boundary(self):
        run = self.make()
        run.accept()
        run.exec_probe("control-system", "dial", run.POD_IP, 1, port=8080)
        run.exec_probe("control-system", "dial", run.pods["a-system"]["ip"], 1)
        run.exec_probe("control-system", "dns", "10.96.0.10:53", 1)
        dial_agent, dial_default, dns = [c[1] for c in run.execs()]
        self.assertEqual(dial_agent[dial_agent.index("--port") + 1], "8080")
        self.assertEqual(dial_default[dial_default.index("--port") + 1], "18080")
        self.assertNotIn("--port", dns)
        self.assertEqual(list(dns[-4:]), ["--address", "10.96.0.10:53", "--timeout", "2s"])
        run.kubectl_calls.clear()
        run.health_check_listeners()
        ports = {}
        for label, argv in run.execs():
            ports[argv[3]] = argv[argv.index("--port") + 1]
            self.assertEqual(argv[argv.index("--address") + 1], "127.0.0.1")
        self.assertEqual(ports[run.POD], "8080")
        self.assertEqual({v for k, v in ports.items() if k != run.POD}, {"18080"})
        self.assertEqual(len(ports), 5)

    def test_trial_evidence_records_the_actual_port_and_mode_only_in_the_new_mode(self):
        for phase1 in (True, False):
            run = self.make()
            run.phase1 = phase1
            run.accept() if phase1 else None
            if not phase1:
                run.pods["agent"] = {"name": run.POD, "namespace": run.ns, "uid": "x", "ip": "10.0.9.9", "node": "n", "tenant": None}
            run.kubectl_calls.clear()
            run.probe_trial = runner.NetworkPolicyRun.probe_trial.__get__(run)
            run.exec_probe = lambda src, mode, *a, **k: runner.CommandResult(
                "p", [], 1, "", "netpol-probe: %s_CONNECT_FAILED: x\n" % ("DNS" if mode == "dns" else "DIAL"), 1, ())
            record = run.probe_trial("t", "control-system", "dial", "10.0.2.9", "deny", port=8080)
            self.assertEqual(("port" in record, "mode" in record), (phase1, phase1))
            if phase1:
                self.assertEqual((record["port"], record["mode"]), (8080, "dial"))
            record = run.probe_trial("d", "a-system", "dns", "10.96.0.10:53", "deny")
            if phase1:
                self.assertEqual((record["port"], record["mode"]), (53, "dns"))


class FixtureOrderRun(runner.NetworkPolicyRun):
    def __init__(self, phase1):
        super().__init__(runner.build_parser().parse_args(["--cluster", runner.AUTHORIZED_CLUSTER] + (["--phase1-exit"] if phase1 else [])),
                         io.StringIO(), io.StringIO())
        self.order = []
        self.pods = {k: {"node": n} for k, n in (("control-system", "s"), ("control-tenant", "t"), ("a-system", "s"), ("a-tenant", "t"))}

    def create_tenant(self, suffix):
        self.order.append("tenant-" + suffix)
        return {"name": suffix, "uid": "u", "namespace": suffix}

    def create_control_namespace(self):
        self.order.append("control-namespace")

    def create_pod(self, key, namespace, pool, tenant=None):
        self.order.append("pod-" + key)

    def create_agent(self, tenant):
        self.order.append("agent")

    def save_json(self, name, value):
        pass


class AgentCreationOrderTests(unittest.TestCase):
    def test_the_agent_is_created_only_in_the_new_mode_and_after_all_other_fixtures(self):
        default = FixtureOrderRun(False)
        default.create_fixtures()
        self.assertNotIn("agent", default.order)
        optin = FixtureOrderRun(True)
        optin.create_fixtures()
        self.assertEqual(optin.order[-1], "agent")
        self.assertEqual(optin.order.count("agent"), 1)
        self.assertEqual(optin.order[:-1], default.order)


def assert_exec_oracle(case, run, oracle):
    """The actual `kubectl exec` argv facts (source Pod, probe mode, target, port) for every planned trial equal the
    independent oracle: a trial record that merely says the right thing cannot hide a wrongly wired exec."""
    executed = {}
    for pod_key, mode, target, port, name in run.exec_log:
        if name.startswith("trial:"):
            executed.setdefault(name[len("trial:"):], []).append((pod_key, mode, target, port))
    for name, source, mode, target, _expected, port in oracle:
        case.assertEqual(executed.get(name), [(source, mode, target, None if mode == "dns" else port)], name)


class Phase1OrchestrationTests(unittest.TestCase):
    """P1-T9 commit 3: the full execute() flow over scripted seams, default and opt-in modes."""

    def make(self, phase1=True):
        run = Phase1ScriptedRun() if phase1 else ScriptedExecuteRun()
        self.addCleanup(__import__("shutil").rmtree, run.evidence, True)
        return run

    def trial_view(self, run):
        return [(t["name"], t["source"], t["destination"], t["expected"], t["result"]) for t in run.trials]

    def test_default_mode_success_keeps_its_two_baselines_and_seven_rows_and_has_no_agent_actions(self):
        run = self.make(False)
        self.assertEqual(run.execute(), 0)
        oracle = run.restored_oracle() + run.matrix_oracle()
        self.assertEqual(len(oracle), 9)
        self.assertEqual(self.trial_view(run), [(n, s, t, e, "PASS_ALLOW" if e == "allow" else "PASS_DENY") for n, s, _m, t, e, _p in oracle])
        assert_exec_oracle(self, run, oracle)
        labels = run.labels_issued()
        self.assertEqual([l for l in labels if "agent" in l], [])
        self.assertEqual([c for c in run.kubectl_calls if c[0] == "create-agent"], [])
        self.assertNotIn("agent", run.pods)
        self.assertFalse(any(t.get("port") for t in run.trials))     # the default mode records no new fields
        sensitivity = run.read_evidence("sensitivity.json")
        self.assertEqual([p["name"] for p in sensitivity["paths"]], ["control-to-tenant", "tenant-to-control"])
        self.assertNotIn("port", sensitivity["paths"][0])
        report = run.report_json()
        self.assertEqual((report["task"], report["mode"], report["status"]), ("P1-T8", "default", "PASS"))
        self.assertEqual(labels.count("delete-authorized-cluster"), 1)

    def test_opt_in_success_has_thirteen_trials_with_explicit_ports_modes_and_one_attempt_each(self):
        run = self.make()
        self.assertEqual(run.execute(), 0)
        oracle = run.restored_oracle() + run.matrix_oracle()
        self.assertEqual(len(oracle), 13)
        self.assertEqual(self.trial_view(run), [(n, s, t, e, "PASS_ALLOW" if e == "allow" else "PASS_DENY") for n, s, _m, t, e, _p in oracle])
        for trial, (name, source, mode, target, expected, port) in zip(run.trials, oracle):
            self.assertEqual((trial["port"], trial["mode"], len(trial["attempts"]), trial["failure"]), (port, mode, 1, None), name)
            self.assertEqual(trial["phase"], "sensitivity-restored" if name.startswith("restored-") else "acceptance-matrix")
        assert_exec_oracle(self, run, oracle)
        matrix = [t for t in run.trials if t["phase"] == "acceptance-matrix"]
        self.assertEqual((len(matrix), sum(t["expected"] == "deny" for t in matrix), sum(t["expected"] == "allow" for t in matrix)), (9, 7, 2))
        self.assertEqual(sum(t["phase"] == "sensitivity-restored" for t in run.trials), 4)
        with open(os.path.join(run.evidence, "trials.jsonl"), encoding="utf-8") as stream:
            self.assertEqual(len(stream.readlines()), 13)
        # One policy-absent control with four paths; the Agent paths use the Agent listener port.
        sensitivity = run.read_evidence("sensitivity.json")
        self.assertEqual([(p["name"], p["source"], p["destination"], p["port"], p["exit"]) for p in sensitivity["paths"]],
                         [("control-to-tenant", "control-system", "a-system", 18080, 0),
                          ("tenant-to-control", "a-system", "control-system", 18080, 0),
                          ("agent-to-control", "agent", "control-system", 18080, 0),
                          ("control-to-agent", "control-system", "agent", 8080, 0)])
        off = [(k, m, t, port) for k, m, t, port, name in run.exec_log if name.startswith("off:")]
        self.assertEqual(off, [("control-system", "dial", run.pods["a-system"]["ip"], 18080),
                               ("a-system", "dial", run.pods["control-system"]["ip"], 18080),
                               ("agent", "dial", run.pods["control-system"]["ip"], 18080),
                               ("control-system", "dial", run.pods["agent"]["ip"], 8080)])
        self.assertEqual(run.labels_issued().count("sensitivity-delete-policy"), 1)      # one control, no second delete
        self.assertEqual(len([c for c in run.kubectl_calls if c[0] == "create-agent"]), 1)
        # The report persisted at the instant of the fake cluster deletion is the complete pre-teardown evidence.
        at_delete = run.at_delete["report.json"]
        self.assertEqual((at_delete["task"], at_delete["mode"], at_delete["status"]), ("P1-T9", "phase1-exit", "PASS"))
        self.assertTrue(at_delete["matrix_complete"] and at_delete["cleanup_complete"] and at_delete["restoration_verified"])
        self.assertFalse(at_delete["cluster_deleted"])
        self.assertEqual(at_delete["trial_count"], 13)
        self.assertIsNotNone(run.at_delete["agent-inventory.json"])
        self.assertEqual(run.report_json()["status"], "PASS")

    def test_a_wrongly_ported_exec_is_caught_by_the_completion_gate_and_by_the_exec_oracle(self):
        run = self.make()
        real = run.probe_trial

        def wrong_port(name, source, mode, target, expected, **kwargs):
            if name == "control-to-agent":
                kwargs["port"] = 18080          # production bug: the Agent listens on 8080
            return real(name, source, mode, target, expected, **kwargs)
        run.probe_trial = wrong_port
        # The deny row still "passes" in the fake (the wrong port is closed anyway), but the planned-trial gate
        # compares the recorded destination port and fails closed before cleanup and teardown.
        self.assertNotEqual(run.execute(), 0)
        self.assertIn("control-to-agent", run.report_json()["failure"])
        self.assertNotIn("delete-authorized-cluster", run.labels_issued())
        with self.assertRaises(AssertionError):   # and the independent argv oracle sees the wrong exec too
            assert_exec_oracle(self, run, run.restored_oracle() + run.matrix_oracle())

    def test_an_agent_health_check_on_the_wrong_port_fails_the_run(self):
        run = self.make()
        original = run.accept_agent_workload

        def accept(snapshot):
            original(snapshot)
            run.pods["agent"]["port"] = 18080     # the listener is on 8080
        run.accept_agent_workload = accept
        self.assertNotEqual(run.execute(), 0)
        self.assertIn("listener-health-agent", run.labels_issued() + [c[0] for c in run.kubectl_calls])
        self.assertEqual(run.trials, [])
        self.assertFalse(run.report_json()["matrix_complete"])

    # ---- every failure fails once, at its intended phase, and never reaches completion or teardown ----

    def assert_failed_at(self, run, text, trials_run, verified=True, mutated=True):
        self.assertNotEqual(run.exit_code, 0)
        report = run.report_json()
        labels = run.labels_issued()
        self.assertEqual(report["status"], "FAILED")
        self.assertIn(text, report["failure"])
        self.assertEqual(len(run.trials), trials_run)
        self.assertFalse(report["matrix_complete"])
        self.assertFalse(report["cluster_deleted"])
        self.assertNotIn("delete-authorized-cluster", labels)
        self.assertNotIn("cluster-inventory-present", labels)
        self.assertEqual((report["restoration_verified"], report["sensitivity_policy_deleted"]), (verified, mutated))
        self.assertFalse(run.workdir_removed)
        if verified or not mutated:
            self.assertTrue(report["cleanup_complete"])      # safe: ordinary identity-checked cleanup ran
        else:
            self.assertFalse(report["cleanup_complete"])     # unproved restoration: nothing deleted
            self.assertEqual([l for l in labels if l.startswith("cleanup-")], [])

    def planned(self):
        """A Phase 1 run whose Agent exists, so the independent oracles can name every planned Pod and address."""
        run = self.make()
        run.preflight()
        return run

    def run_failing(self, by_name, phase1=True):
        run = self.make(phase1)
        run.by_name.update(by_name)
        run.exit_code = run.execute()
        return run

    def test_each_matrix_row_failure_mode_fails_once_at_its_row(self):
        rows = self.planned().matrix_oracle()
        for index, (name, _source, mode, _target, expected, _port) in enumerate(rows):
            modes = {"reachable": (OK_DNS if mode == "dns" else OK_TCP)} if expected == "deny" else {
                "unreachable": (DENY_DNS if mode == "dns" else DENY_TCP)}
            modes["response failure"] = (1, "", "netpol-probe: %s_RESPONSE_FAILED: reset\n" % ("DNS" if mode == "dns" else "DIAL"))
            modes["command timeout"] = runner.RunError("kubectl exec timed out after 3.0s")
            for label, outcome in modes.items():
                with self.subTest("%s: %s" % (name, label)):
                    run = self.run_failing({"trial:" + name: outcome})
                    self.assert_failed_at(run, "trial %s failed" % name, 4 + index + 1)    # earlier rows plus the failed one
                    last = run.trials[-1]
                    self.assertEqual((last["name"], last["result"], len(last["attempts"])), (name, "FAIL", 1))
                    self.assertEqual(sum(1 for e in run.exec_log if e[4] == "trial:" + name), 1)    # never retried

    def test_each_restored_baseline_that_becomes_reachable_fails_before_the_matrix(self):
        for index, (name, _s, mode, _t, _e, _p) in enumerate(self.planned().restored_oracle()):
            with self.subTest(name):
                run = self.run_failing({"trial:" + name: OK_TCP})
                self.assert_failed_at(run, "trial %s failed" % name, index + 1)
                self.assertEqual(run.matrix_rows(), [])

    def test_every_sensitivity_path_must_become_reachable_and_a_single_denial_fails_the_control(self):
        for name in ScriptedExecuteRun.OFF_NAMES:
            with self.subTest(name):
                run = self.run_failing({"off:" + name: DENY_TCP})
                self.assert_failed_at(run, "enforcement-off sensitivity path %s did not become reachable" % name, 0,
                                      verified=False)
                paths = run.read_evidence("sensitivity.json")["paths"]
                self.assertEqual([p["exit"] for p in paths].count(1), 1)       # exactly the one denial
                self.assertEqual(len(paths), 4)                                  # every path was still exercised

    def test_dead_agent_listener_and_failed_positive_controls_fail_before_the_affected_phase(self):
        cases = [("initial Agent listener", {"health-1:agent": (0, "", "")}, 0, False, "listener health failed"),
                 ("restored Agent listener", {"health-2:agent": (0, "", "")}, 0, True, "listener health failed"),
                 ("matrix Agent listener", {"health-3:agent": (0, "", "")}, 4, True, "listener health failed"),
                 ("initial cross-worker control", {"control-1:cross-worker": DENY_TCP}, 0, False, "expected TCP allow"),
                 ("initial DNS control", {"control-1:dns": DENY_DNS}, 0, False, "expected TCP DNS"),
                 ("restored cross-worker control", {"control-2:cross-worker": DENY_TCP}, 0, True, "expected TCP allow"),
                 ("matrix DNS control", {"control-3:dns": DENY_DNS}, 4, True, "expected TCP DNS")]
        for name, script, trials, mutated, text in cases:
            with self.subTest(name):
                run = self.run_failing(script)
                self.assertNotEqual(run.exit_code, 0)
                report = run.report_json()
                self.assertIn(text, report["failure"])
                self.assertEqual(len(run.trials), trials)
                self.assertEqual(run.matrix_rows(), [])
                self.assertFalse(report["matrix_complete"])
                self.assertEqual(report["sensitivity_policy_deleted"], mutated)
                self.assertNotIn("delete-authorized-cluster", run.labels_issued())

    # ---- replacement, restart failure and interruption around the policy restoration ----

    def on_first_restoration_read(self, run, mutate):
        done = []

        def hook(r, poll):
            uids = r.policy_uids
            if uids[min(poll - 1, len(uids) - 1)] is not None and not done:
                done.append(True)
                mutate(r)
        run.after_poll.append(hook)

    def assert_unproved(self, run, text=None):
        self.assertNotEqual(run.exit_code, 0)
        report = run.report_json()
        labels = run.labels_issued()
        self.assertEqual((report["sensitivity_policy_deleted"], report["restoration_verified"]), (True, False))
        self.assertFalse(report["cleanup_complete"])
        self.assertEqual([l for l in labels if l.startswith("cleanup-")], [])
        self.assertNotIn("delete-authorized-cluster", labels)
        self.assertNotIn("cluster-inventory-present", labels)
        self.assertFalse(run.workdir_removed)
        self.assertEqual(run.manager.state, runner.op.State.REAPED) if run.manager else None
        self.assertEqual(run.matrix_rows(), [])
        if text:
            self.assertIn(text, report["failure"])

    def test_replacement_after_the_restoration_read_and_before_the_final_check_leaves_restoration_unproved(self):
        # r6: the restoration flag must be set only after the final identity check, not before it.
        replacements = [
            ("Tenant namespace replaced", False, lambda r: r.replace_namespace(r.TENANT["name"])),
            ("Tenant namespace replaced (opt-in)", True, lambda r: r.replace_namespace(r.ns)),
            ("Agent replaced", True, lambda r: r.store[(runner.KIND_AGENT, r.ns, r.AGENT)]["metadata"].update(uid="new-agent")),
            ("Deployment replaced", True, lambda r: r.store[("deployment", r.ns, r.AGENT)]["metadata"].update(uid="new-dep")),
            ("ReplicaSet replaced", True, lambda r: r.store[("replicaset", r.ns, r.RS)]["metadata"].update(uid="new-rs")),
            ("generated Pod replaced", True, lambda r: (r.pod()["metadata"].update(uid="new-pod"), r.pod()["status"].update(podIP="10.0.2.77"))),
        ]
        for name, phase1, mutate in replacements:
            with self.subTest(name):
                run = self.make(phase1)
                self.on_first_restoration_read(run, mutate)
                run.exit_code = run.execute()
                self.assert_unproved(run)
                self.assertIn("IdentityMismatch", run.report_json()["failure"])

    def test_manager_restart_failure_and_an_interrupt_after_possible_deletion_retain_everything(self):
        for phase1 in (False, True):
            with self.subTest("manager startup failure, phase1=%s" % phase1):
                run = self.make(phase1)
                run.start_error = "manager exited during startup"
                run.exit_code = run.execute()
                self.assert_unproved(run, "manager exited during startup")
            with self.subTest("interrupt after the delete, phase1=%s" % phase1):
                run = self.make(phase1)

                def interrupt(r):
                    raise runner.Interrupted()
                run.after_delete.append(interrupt)
                run.exit_code = run.execute()
                self.assert_unproved(run, "interrupted")


class RestorationRetentionOptInTests(RestorationFailureRetentionTests):
    """The r5 retention cases again, now through the opt-in workflow (same assertions, Phase 1 run)."""

    def make(self):
        run = Phase1ScriptedRun()
        self.addCleanup(__import__("shutil").rmtree, run.evidence, True)
        return run


class RecordingKubectlRun(AgentLineageRun):
    """Real kubectl() argv construction (explicit private kubeconfig and context) over a recording command seam."""

    kubectl = runner.NetworkPolicyRun.kubectl

    def __init__(self):
        super().__init__()
        self.commands_seen, self.repair_next = [], False

    def command(self, tool, label, args, **kwargs):
        self.commands_seen.append((tool, label, list(args)))
        service = self.store[("service", self.ns, self.AGENT)]
        if label == "drift-patch-service":
            service["spec"]["ports"][0]["port"] = runner.DRIFT_PORT
            self.repair_next = True
            return runner.CommandResult(label, list(args), 0, json.dumps(service), "", 1, ())
        return runner.CommandResult(label, list(args), 0, "", "", 1, ())

    def api_object(self, kind, name, namespace=None, *path):
        if kind == "service" and self.repair_next:
            self.store[("service", self.ns, self.AGENT)]["spec"]["ports"][0]["port"] = runner.PHASE1_AGENT_PORT
            self.repair_next = False
            self.clock.sleep(1.5)
        return super().api_object(kind, name, namespace, *path)


class Phase1DriftAndCleanupTests(unittest.TestCase):
    """P1-T9 commit 4: guarded Service drift edit, completion gates, descendant cleanup inventory, report fields."""

    def make(self):
        run = Phase1ScriptedRun()
        self.addCleanup(__import__("shutil").rmtree, run.evidence, True)
        return run

    # ---- the guarded patch and the strict timer ----

    def test_a_successful_run_records_the_tested_patch_the_repair_and_a_descendant_inventory(self):
        run = self.make()
        run.drift_repair_after = 5.0
        self.assertEqual(run.execute(), 0)
        drift = run.read_evidence("drift.json")
        self.assertEqual(drift["patch"], [
            {"op": "test", "path": "/metadata/uid", "value": "svc-uid"},
            {"op": "test", "path": "/metadata/resourceVersion", "value": "11"},
            {"op": "test", "path": "/spec/ports/0/port", "value": 8080},
            {"op": "replace", "path": "/spec/ports/0/port", "value": 18081}])
        argv = list(run.patch_calls[0])
        self.assertEqual(argv[:6], ["patch", "service", run.AGENT, "-n", run.ns, "--type=json"])
        self.assertEqual(json.loads(argv[argv.index("-p") + 1]), drift["patch"])
        self.assertEqual(argv[-2:], ["-o", "json"])
        self.assertEqual(len(run.patch_calls), 1)
        self.assertEqual(drift["patch_response"]["spec"]["ports"][0]["port"], 18081)
        self.assertEqual(drift["patch_response"]["metadata"]["uid"], "svc-uid")
        self.assertTrue(drift["passed"])
        self.assertEqual((drift["elapsed_seconds"], drift["limit_seconds"]), (5.0, 30.0))
        self.assertEqual(drift["polls"][-1]["port"], 8080)
        self.assertEqual(drift["restored_object"]["metadata"]["uid"], "svc-uid")
        self.assertEqual(drift["restored_object"]["spec"]["ports"][0]["port"], 8080)
        self.assertEqual(drift["post_check"], {"pod_uid": "agent-pod-uid", "pod_ip": run.POD_IP, "ready": True})
        report = run.report_json()
        self.assertTrue(report["agent_verified"] and report["drift_verified"] and report["agent_cleanup_verified"])
        self.assertEqual(run.at_delete["drift.json"]["passed"], True)         # persisted before the cluster deletion
        self.assertEqual(run.at_delete["agent-cleanup.json"]["namespace"], {"name": run.ns, "absent": True})
        cleanup = run.read_evidence("agent-cleanup.json")
        self.assertEqual([(d["kind"], d["uid"], d["absent"]) for d in cleanup["descendants"]], [
            (runner.KIND_AGENT, "agent-uid", True), ("serviceaccount", "sa-uid", True), ("service", "svc-uid", True),
            ("deployment", "dep-uid", True), ("replicaset", "rs-uid", True), ("pod", "agent-pod-uid", True)])
        self.assertEqual(cleanup["bounded_wait_seconds"], 180)
        self.assertGreaterEqual(cleanup["cleanup_latency_seconds"], 0)
        self.assertIn("not direct UID-preconditioned deletes", cleanup["removal_mechanism"])
        # Only the recorded Tenant/manual/control fixtures were direct UID-preconditioned deletion requests.
        self.assertTrue(run.cleanup_labels)
        for label in run.cleanup_labels:
            self.assertNotIn("agent", label.replace("p1t8-abcd1234-a-system", "").replace("p1t8-abcd1234-a-tenant", ""))
        self.assertNotIn(("deployment", run.ns, run.AGENT), run.store)         # removed by the fake controller/GC

    def test_the_patch_command_carries_the_private_kubeconfig_and_the_explicit_context(self):
        run = RecordingKubectlRun()
        self.addCleanup(__import__("shutil").rmtree, run.evidence, True)
        run.accept()
        run.measure_service_drift()
        patch = next(args for tool, label, args in run.commands_seen if label == "drift-patch-service")
        self.assertEqual(patch[:8], ["kubectl", "--kubeconfig", "/private/kubeconfig", "--context", runner.CONTEXT,
                                     "patch", "service", run.AGENT])
        self.assertTrue(run.drift_verified)

    def timing_run(self, repair_after):
        run = self.make()
        run.drift_repair_after = repair_after
        run.exit_code = run.execute()
        return run

    def assert_drift_failure(self, run, text):
        self.assertNotEqual(run.exit_code, 0)
        report = run.report_json()
        self.assertEqual(report["status"], "FAILED")
        self.assertIn(text, report["failure"])
        self.assertFalse(report["drift_verified"])
        self.assertTrue(report["matrix_complete"])                 # the network matrix itself had finished
        self.assertFalse(report["cluster_deleted"])
        self.assertNotIn("delete-authorized-cluster", run.labels_issued())
        self.assertNotIn("cluster-inventory-present", run.labels_issued())
        self.assertFalse(run.read_evidence("drift.json")["passed"])      # the failed measurement is still persisted
        self.assertFalse(run.workdir_removed)
        # safe restoration: ordinary identity-checked cleanup ran, and the run is still failed
        self.assertTrue(report["restoration_verified"] and report["cleanup_complete"])

    def test_a_repair_at_29_999_seconds_passes_and_at_30_000_or_later_fails(self):
        run = self.timing_run(29.999)
        self.assertEqual(run.exit_code, 0)
        self.assertAlmostEqual(run.read_evidence("drift.json")["elapsed_seconds"], 29.999, places=6)
        self.assertLess(run.read_evidence("drift.json")["elapsed_seconds"], 30.0)
        for repair_after in (30.0, 30.001, 45.0):
            with self.subTest(repair_after):
                run = self.timing_run(repair_after)
                self.assert_drift_failure(run, "not strictly under 30.000")
                self.assertAlmostEqual(run.read_evidence("drift.json")["elapsed_seconds"], repair_after, places=6)

    def test_no_repair_within_the_limit_fails_after_polling_to_30_seconds_with_exactly_one_patch(self):
        run = self.timing_run(None)
        self.assert_drift_failure(run, "was not restored within 30.000 seconds")
        drift = run.read_evidence("drift.json")
        self.assertGreaterEqual(drift["elapsed_seconds"], 30.0)
        self.assertLess(drift["elapsed_seconds"], 31.0)
        self.assertEqual(len(run.patch_calls), 1)
        self.assertTrue(all(p["port"] == 18081 for p in drift["polls"]))

    def test_each_unacceptable_drift_outcome_fails_the_run(self):
        def conflict(run):
            run.service()["metadata"]["resourceVersion"] = "99"       # a concurrent writer between the read and the patch

        def lose_readiness(run):
            run.pod()["status"]["conditions"] = [{"type": "Ready", "status": "False"}]

        def replace_pod(run):
            run.pod()["metadata"]["uid"] = "new-pod"
            run.pod()["status"]["podIP"] = "10.0.2.99"
        cases = [("patch conflict (resourceVersion changed)", lambda r: r.before_patch.append(conflict), "test operation failed"),
                 ("no mutation (patch response unchanged)", lambda r: setattr(r, "patch_noop", True), "does not show the changed port"),
                 ("repair replaced the Service (refused while polling)", lambda r: setattr(r, "repair_replaces_service", True), "differs from the recorded"),
                 ("repair left the wrong selector", lambda r: setattr(r, "repair_wrong_selector", True), "not restored within"),
                 ("readiness lost after the repair", lambda r: r.after_repair.append(lose_readiness), "not Running and Ready"),
                 ("Agent Pod replaced after the repair", lambda r: r.after_repair.append(replace_pod), "was replaced"),
                 ("ServiceAccount replaced after the repair", lambda r: r.after_repair.append(
                     lambda x: x.store[("serviceaccount", x.ns, x.AGENT)]["metadata"].update(uid="new-sa-uid")), "was replaced"),
                 ("Deployment replaced after the repair", lambda r: r.after_repair.append(
                     lambda x: x.store[("deployment", x.ns, x.AGENT)]["metadata"].update(uid="new-dep-uid")), "was replaced")]
        for name, setup, text in cases:
            with self.subTest(name):
                run = self.make()
                setup(run)
                run.exit_code = run.execute()
                self.assert_drift_failure(run, text)
                self.assertEqual(len(run.patch_calls), 1)               # a failure is never retried

    def test_a_wrong_or_replaced_service_is_never_patched(self):
        def swap(run, mutate):
            original = run.measure_service_drift

            def wrapped():
                mutate(run)
                original()
            run.measure_service_drift = wrapped
        cases = [("Service replaced (new UID)", lambda r: r.service()["metadata"].update(uid="replacement")),
                 ("Service not controller-owned by the Agent", lambda r: r.service()["metadata"].update(ownerReferences=[])),
                 ("Service owned by another Agent", lambda r: r.service()["metadata"].update(ownerReferences=r.own_ref("Agent", r.AGENT, "other"))),
                 ("Service owner reference with the wrong API version", lambda r: r.service()["metadata"].update(
                     ownerReferences=r.own_ref("Agent", r.AGENT, "agent-uid", api_version="agentplane.io/v1beta1"))),
                 ("Service labels incomplete", lambda r: r.service()["metadata"].update(labels={})),
                 ("Service already drifted", lambda r: r.service()["spec"]["ports"][0].update(port=18081)),
                 ("Service selector changed", lambda r: r.service()["spec"].update(selector={})),
                 ("Agent replaced", lambda r: r.store[(runner.KIND_AGENT, r.ns, r.AGENT)]["metadata"].update(uid="new-agent")),
                 ("Tenant namespace replaced", lambda r: r.replace_namespace(r.ns))]
        for name, mutate in cases:
            with self.subTest(name):
                run = self.make()
                swap(run, mutate)
                self.assertNotEqual(run.execute(), 0)
                self.assertEqual(run.patch_calls, [])
                self.assertFalse(run.drift_verified)
                self.assertNotIn("delete-authorized-cluster", run.labels_issued())

    # ---- completion gates fail closed ----

    def test_no_op_or_omitted_steps_cannot_reach_cleanup_or_teardown(self):
        def no_drift(run):
            run.measure_service_drift = lambda: None

        def no_matrix(run):
            run.run_matrix = lambda dns_ip: None

        def omit_row(run):
            real = run.probe_trial
            run.probe_trial = lambda name, *a, **k: None if name == "control-to-agent" else real(name, *a, **k)

        def miswire_row(run):
            real = run.probe_trial

            def probe(name, source, mode, target, expected, **k):
                if name == "agent-to-control":
                    target = run.pods["a-tenant"]["ip"]
                return real(name, source, mode, target, expected, **k)
            run.probe_trial = probe

        def no_sensitivity(run):
            run.run_policy_absent_control = lambda dns_ip: None
        cases = [("drift measurement no-op", no_drift, "Service drift measurement is not verified"),
                 ("matrix no-op", no_matrix, "expected 13 trial records"),
                 ("last row omitted", omit_row, "expected 13 trial records, found 12"),
                 ("row miswired to another target", miswire_row, "trial 'agent-to-control' does not match"),
                 ("sensitivity control no-op", no_sensitivity, "four-path policy-absent control")]
        for name, mutate, text in cases:
            with self.subTest(name):
                run = self.make()
                mutate(run)
                self.assertNotEqual(run.execute(), 0)
                report = run.report_json()
                self.assertIn(text, report["failure"])
                self.assertIn("refusing fixture cleanup", report["failure"])
                self.assertNotIn("delete-authorized-cluster", run.labels_issued())
                self.assertFalse(report["cluster_deleted"])

    def test_the_cleanup_guard_refuses_an_unproved_restoration_in_both_modes(self):
        for run in (self.make(), ScriptedExecuteRun()):
            self.addCleanup(__import__("shutil").rmtree, run.evidence, True)
            with self.subTest("phase1=%s" % run.phase1):
                run.sensitivity_mutated = True
                with self.assertRaisesRegex(runner.RunError, "refusing fixture cleanup.*restoration is not verified"):
                    run.require_cleanup_allowed()
                run.restoration_verified = True
                if run.phase1:      # restoration alone is not enough in the new mode
                    with self.assertRaisesRegex(runner.RunError, "refusing fixture cleanup"):
                        run.require_cleanup_allowed()
                else:
                    run.require_cleanup_allowed()

    def test_the_teardown_guard_names_every_missing_phase_one_condition(self):
        run = self.make()
        self.assertEqual(run.execute(), 0)
        run.require_teardown_ready()               # a complete run passes
        mutations = [("drift", lambda r: setattr(r, "drift_verified", False)),
                     ("descendants", lambda r: setattr(r, "agent_cleanup_verified", False)),
                     ("agent", lambda r: setattr(r, "agent_verified", False)),
                     ("matrix", lambda r: setattr(r, "matrix_complete", False)),
                     ("one trial", lambda r: r.trials.pop()),
                     ("a result", lambda r: r.trials[3].update(result="FAIL")),
                     ("an attempt count", lambda r: r.trials[5]["attempts"].append({})),
                     ("a port", lambda r: r.trials[12].update(port=18080)),
                     ("sensitivity path", lambda r: setattr(r, "sensitivity_results", r.sensitivity_results[:3])),
                     ("sensitivity reachability", lambda r: setattr(r, "sensitivity_results", [(n, 1, False) for n, *_ in r.sensitivity_results])),
                     ("restoration", lambda r: setattr(r, "restoration_verified", False))]
        for name, mutate in mutations:
            with self.subTest(name):
                other = self.make()
                self.assertEqual(other.execute(), 0)
                mutate(other)
                with self.assertRaisesRegex(runner.RunError, "refusing teardown"):
                    other.require_teardown_ready()

    # ---- the descendant cleanup inventory ----

    def test_descendants_left_behind_by_garbage_collection_are_a_failed_cleanup_not_a_pass(self):
        for leaked in ("deployment", "pod", "replicaset", "service", "serviceaccount", runner.KIND_AGENT):
            with self.subTest(leaked):
                run = self.make()
                run.gc_leaves = {leaked}
                self.assertNotEqual(run.execute(), 0)
                report = run.report_json()
                self.assertFalse(report["cleanup_complete"])
                self.assertFalse(report["agent_cleanup_verified"])
                self.assertIn("still exists after Tenant deletion", report["failure"])
                self.assertNotIn("delete-authorized-cluster", run.labels_issued())

    # ---- attempted versus confirmed sensitivity deletion ----

    def test_the_report_separates_an_attempted_delete_from_a_confirmed_one(self):
        run = self.make()
        self.assertEqual(run.execute(), 0)
        report = run.report_json()
        self.assertEqual((report["sensitivity_policy_deleted"], report["sensitivity_policy_delete_attempted"],
                          report["sensitivity_policy_delete_confirmed"]), (True, True, True))
        refused = self.make()
        refused.delete_error = "refused: live UID does not match recorded UID"
        self.assertNotEqual(refused.execute(), 0)
        report = refused.report_json()
        # The old field keeps its conservative meaning (attempted/may have mutated); only "confirmed" says it happened.
        self.assertEqual((report["sensitivity_policy_deleted"], report["sensitivity_policy_delete_attempted"],
                          report["sensitivity_policy_delete_confirmed"]), (True, True, False))
        self.assertFalse(report["restoration_verified"])
        self.assertEqual([l for l in refused.labels_issued() if l.startswith("cleanup-")], [])
        unconfirmed = self.make()
        unconfirmed.store[("networkpolicy", unconfirmed.ns, runner.NETWORK_POLICY_NAME)] = {"metadata": {}}   # still readable
        self.assertNotEqual(unconfirmed.execute(), 0)
        report = unconfirmed.report_json()
        self.assertEqual((report["sensitivity_policy_delete_attempted"], report["sensitivity_policy_delete_confirmed"]), (True, False))
        self.assertIn("timed out waiting for Tenant A policy absent", report["failure"])
        self.assertEqual([l for l in unconfirmed.labels_issued() if l.startswith("cleanup-")], [])
        default = ScriptedExecuteRun()
        self.addCleanup(__import__("shutil").rmtree, default.evidence, True)
        self.assertEqual(default.execute(), 0)
        self.assertTrue(default.report_json()["sensitivity_policy_delete_confirmed"])
        self.assertNotIn("drift_verified", default.report_json())               # no new-mode fields in the default report


class WorkloadHardeningExecuteTests(unittest.TestCase):
    """r1 finding 1 through the real execute() flow: each hardening defect fails before any exec or mutation."""

    DEFECTS = [
        ("added capability", lambda r: r.pod()["spec"]["containers"][0]["securityContext"]["capabilities"].update(add=["SYS_ADMIN"])),
        ("host port", lambda r: r.pod()["spec"]["containers"][0].update(ports=[{"containerPort": 8080, "hostPort": 8080}])),
        ("privileged init container", lambda r: r.pod()["spec"].update(initContainers=[{"name": "i", "image": "x", "securityContext": {"privileged": True}}])),
        ("ephemeral container", lambda r: r.pod()["spec"].update(ephemeralContainers=[{"name": "d", "image": "x"}])),
        ("explicitly mounted projected token volume named 'credentials'", lambda r: (
            r.pod()["spec"].update(volumes=[{"name": "credentials", "projected": {"sources": [{"serviceAccountToken": {"path": "token"}}]}}]),
            r.pod()["spec"]["containers"][0].update(volumeMounts=[{"name": "credentials", "mountPath": "/etc/credentials"}]))),
    ]

    def test_each_defect_stops_the_run_at_acceptance_with_no_exec_probe_or_mutation(self):
        for name, mutate in self.DEFECTS:
            with self.subTest(name):
                run = Phase1ScriptedRun()
                self.addCleanup(__import__("shutil").rmtree, run.evidence, True)
                mutate(run)
                self.assertNotEqual(run.execute(), 0)
                report = run.report_json()
                self.assertEqual(report["status"], "FAILED")
                self.assertFalse(report["agent_verified"])
                self.assertEqual(run.execs(), [])                     # nothing was exec'd in or against the workload
                self.assertEqual(run.trials, [])
                self.assertFalse(report["sensitivity_policy_deleted"])   # the policy was never touched
                self.assertNotIn("sensitivity-delete-policy", run.labels_issued())
                self.assertNotIn("delete-authorized-cluster", run.labels_issued())
                self.assertFalse(run.workdir_removed)

    def test_a_defect_appearing_after_acceptance_is_refused_before_the_next_exec(self):
        for name, mutate in self.DEFECTS:
            with self.subTest(name):
                run = AgentLineageRun()
                self.addCleanup(__import__("shutil").rmtree, run.evidence, True)
                run.accept()
                mutate(run)
                with self.assertRaises(runner.IdentityMismatch):
                    run.exec_probe("agent", "dial", run.pods["control-system"]["ip"], 1, port=18080)
                self.assertEqual(run.execs(), [])


def workload_changes():
    """Post-acceptance changes the pre-use validation must refuse: status, labels, imageID, generations, children."""
    key = lambda r: (runner.KIND_AGENT, r.ns, r.AGENT)
    return [
        ("Pod no longer Ready", lambda r: r.pod()["status"].update(conditions=[{"type": "Ready", "status": "False"}])),
        ("Pod no longer Running", lambda r: r.pod()["status"].update(phase="Pending")),
        ("container imageID blanked", lambda r: r.pod()["status"]["containerStatuses"][0].update(imageID="")),
        ("container no longer running", lambda r: r.pod()["status"]["containerStatuses"][0].update(state={"waiting": {}})),
        ("Agent generation advanced (stale status)", lambda r: r.store[key(r)]["metadata"].update(generation=2)),
        ("Agent Ready False", lambda r: r.store[key(r)]["status"]["conditions"][1].update(status="False")),
        ("Agent status generation stale", lambda r: r.store[key(r)]["status"].update(observedGeneration=0)),
        ("Agent loses its run label", lambda r: r.store[key(r)]["metadata"].update(labels={})),
        ("Deployment availableReplicas 0", lambda r: r.store[("deployment", r.ns, r.AGENT)]["status"].update(availableReplicas=0)),
        ("Deployment generation stale", lambda r: r.store[("deployment", r.ns, r.AGENT)]["metadata"].update(generation=2)),
        ("Deployment labels removed", lambda r: r.store[("deployment", r.ns, r.AGENT)]["metadata"].update(labels={})),
        ("ReplicaSet labels removed", lambda r: r.store[("replicaset", r.ns, r.RS)]["metadata"].update(labels={})),
        ("Service labels removed", lambda r: r.store[("service", r.ns, r.AGENT)]["metadata"].update(labels={})),
        ("Service edited outside the drift path", lambda r: r.store[("service", r.ns, r.AGENT)]["spec"]["ports"][0].update(port=18081)),
        ("Service replaced", lambda r: r.store[("service", r.ns, r.AGENT)]["metadata"].update(uid="new-svc-uid")),
        ("ServiceAccount replaced", lambda r: r.store[("serviceaccount", r.ns, r.AGENT)]["metadata"].update(uid="new-sa-uid")),
        ("ServiceAccount token automount enabled", lambda r: r.store[("serviceaccount", r.ns, r.AGENT)].update(automountServiceAccountToken=True)),
        ("Deployment replaced", lambda r: r.store[("deployment", r.ns, r.AGENT)]["metadata"].update(uid="new-dep-uid")),
        ("ReplicaSet replaced", lambda r: r.store[("replicaset", r.ns, r.RS)]["metadata"].update(uid="new-rs-uid")),
        ("Pod owner reference names another ReplicaSet (kind, apiVersion and UID intact)", lambda r: r.pod()["metadata"]["ownerReferences"][0].update(name="another-replicaset")),
        ("a stray Pod carrying the Agent labels", lambda r: r.put("pod", "stray", metadata={
            "name": "stray", "namespace": r.ns, "uid": "stray-uid", "labels": r.labels()}, spec={}, status={})),
        ("a second active ReplicaSet", lambda r: r.put("replicaset", "second", metadata={
            "name": "second", "namespace": r.ns, "uid": "rs2", "labels": r.labels(),
            "ownerReferences": r.own_ref("Deployment", r.AGENT, "dep-uid")}, spec={"replicas": 1})),
    ]


class GeneratedWorkloadReproofTests(unittest.TestCase):
    """r1 finding 2: the accepted workload is fully re-proved before every use and before restoration is verified."""

    def test_every_post_acceptance_change_is_refused_before_the_affected_exec_as_source_and_destination(self):
        for name, mutate in workload_changes():
            for role in ("source", "destination"):
                with self.subTest("%s as %s" % (name, role)):
                    run = AgentLineageRun()
                    self.addCleanup(__import__("shutil").rmtree, run.evidence, True)
                    run.accept()
                    recorded = json.loads(json.dumps(run.pods["agent"]))
                    snapshot = json.loads(json.dumps(run.agent))
                    mutate(run)
                    with self.assertRaises(runner.IdentityMismatch):
                        if role == "source":
                            run.exec_probe("agent", "dial", run.pods["control-system"]["ip"], 1, port=18080)
                        else:
                            run.exec_probe("control-system", "dial", recorded["ip"], 1, port=8080)
                    self.assertEqual(run.execs(), [])                        # no affected exec was issued
                    self.assertEqual(run.pods["agent"], recorded)            # nothing silently re-recorded
                    self.assertEqual(run.agent, snapshot)

    def test_the_listener_health_check_also_re_proves_the_workload(self):
        run = AgentLineageRun()
        self.addCleanup(__import__("shutil").rmtree, run.evidence, True)
        run.accept()
        run.pod()["status"]["conditions"] = [{"type": "Ready", "status": "False"}]
        with self.assertRaises(runner.IdentityMismatch):
            run.health_check_listeners()
        self.assertEqual([c for c in run.execs() if "agent" in c[1][3]], [])

    def test_a_healthy_workload_is_still_accepted_by_the_pre_use_check_with_the_original_uids(self):
        run = AgentLineageRun()
        self.addCleanup(__import__("shutil").rmtree, run.evidence, True)
        run.accept()
        before = json.loads(json.dumps(run.agent))
        run.exec_probe("agent", "dial", run.pods["control-system"]["ip"], 1, port=18080)
        run.exec_probe("control-system", "dial", run.pods["agent"]["ip"], 1, port=8080)
        self.assertEqual(len(run.execs()), 2)
        self.assertEqual(run.agent, before)

    def test_a_change_between_the_restoration_read_and_final_verification_leaves_restoration_unproved(self):
        for name, mutate in workload_changes():
            with self.subTest(name):
                run = Phase1ScriptedRun()
                self.addCleanup(__import__("shutil").rmtree, run.evidence, True)
                done = []

                def hook(r, poll, mutate=mutate):
                    uids = r.policy_uids
                    if uids[min(poll - 1, len(uids) - 1)] is not None and not done:
                        done.append(True)
                        mutate(r)
                run.after_poll.append(hook)
                code = run.execute()
                self.assertNotEqual(code, 0)
                report = run.report_json()
                labels = run.labels_issued()
                self.assertEqual((report["sensitivity_policy_deleted"], report["restoration_verified"]), (True, False))
                self.assertFalse(report["cleanup_complete"])
                self.assertEqual([l for l in labels if l.startswith("cleanup-")], [])        # every fixture-delete path suppressed
                self.assertNotIn("delete-authorized-cluster", labels)
                self.assertNotIn("cluster-inventory-present", labels)
                self.assertFalse(run.workdir_removed)
                self.assertEqual(run.manager.state, runner.op.State.REAPED)                   # the manager was still collected
                # No exec of any kind was issued after the restoration read: no restored health, control or trial.
                later = [e for e in run.exec_log if e[4].startswith(("trial:", "control-2", "control-3"))]
                self.assertEqual(later, [])
                self.assertEqual(run.health_rounds.get("agent"), 1)
                self.assertEqual(run.trials, [])


class OwnerReferenceVersionTests(unittest.TestCase):
    """r1 finding 3: owner references must name the real API group and version, and the fakes must model them."""

    EDGES = (("ServiceAccount (owned by the Agent)", "serviceaccount", None, runner.AGENT_API_VERSION),
             ("Service (owned by the Agent)", "service", None, runner.AGENT_API_VERSION),
             ("Deployment (owned by the Agent)", "deployment", None, runner.AGENT_API_VERSION),
             ("ReplicaSet (owned by the Deployment)", "replicaset", "RS", "apps/v1"),
             ("Pod (owned by the ReplicaSet)", "pod", "POD", "apps/v1"))
    WRONG = ("agentplane.io/v1beta1", "example.com/v1alpha1", "v1", "apps/v1beta2", "extensions/v1", "x/v1", "")

    def obj(self, run, kind, name):
        return run.store[(kind, run.ns, run.AGENT if name is None else getattr(run, name))]

    def test_the_fakes_use_the_real_owner_reference_api_versions(self):
        run = AgentLineageRun()
        self.addCleanup(__import__("shutil").rmtree, run.evidence, True)
        for label, kind, name, expected in self.EDGES:
            ref = self.obj(run, kind, name)["metadata"]["ownerReferences"][0]
            self.assertEqual((ref["apiVersion"], ref["controller"]), (expected, True), label)
        run.accept()          # and the real ones are accepted

    def test_a_wrong_group_or_version_on_any_owner_edge_is_refused_at_initial_observation(self):
        for label, kind, name, _expected in self.EDGES:
            for wrong in self.WRONG:
                with self.subTest("%s: %r" % (label, wrong)):
                    run = AgentLineageRun()
                    self.addCleanup(__import__("shutil").rmtree, run.evidence, True)
                    self.obj(run, kind, name)["metadata"]["ownerReferences"][0]["apiVersion"] = wrong
                    with self.assertRaises(runner.IdentityMismatch):
                        run.observe_agent_workload(run.created)
                    self.assertFalse(run.agent_verified)

    def test_a_wrong_group_or_version_appearing_after_acceptance_is_refused_before_the_exec(self):
        for label, kind, name, _expected in self.EDGES:
            for wrong in ("agentplane.io/v1beta1", "example.com/v1alpha1", "apps/v1beta2"):
                for role in ("source", "destination"):
                    with self.subTest("%s: %r as %s" % (label, wrong, role)):
                        run = AgentLineageRun()
                        self.addCleanup(__import__("shutil").rmtree, run.evidence, True)
                        run.accept()
                        ip = run.pods["agent"]["ip"]
                        self.obj(run, kind, name)["metadata"]["ownerReferences"][0]["apiVersion"] = wrong
                        with self.assertRaises(runner.IdentityMismatch):
                            if role == "source":
                                run.exec_probe("agent", "dial", run.pods["control-system"]["ip"], 1, port=18080)
                            else:
                                run.exec_probe("control-system", "dial", ip, 1, port=8080)
                        self.assertEqual(run.execs(), [])

    def test_an_owner_check_that_ignored_the_api_version_would_accept_the_wrong_group(self):
        # Discrimination: the same wrong-version object is accepted by a validator that omits the check.
        run = AgentLineageRun()
        self.addCleanup(__import__("shutil").rmtree, run.evidence, True)
        service = run.store[("service", run.ns, run.AGENT)]
        service["metadata"]["ownerReferences"][0]["apiVersion"] = "example.com/v1alpha1"
        with self.assertRaises(runner.IdentityMismatch):
            runner.require_controller_owner(service, "Service", "Agent", runner.AGENT_API_VERSION, run.AGENT, "agent-uid")
        ref = runner.controller_ref(service, "Service")      # kind, name and UID alone all match
        self.assertEqual((ref["kind"], ref["name"], ref["uid"]), ("Agent", run.AGENT, "agent-uid"))


class IndependentCheckPinningTests(unittest.TestCase):
    """Each validation is pinned on its own, so a redundant later check cannot mask the removal of an earlier one."""

    def make(self):
        run = AgentLineageRun()
        self.addCleanup(__import__("shutil").rmtree, run.evidence, True)
        run.accept()
        return run

    def test_observation_with_an_accepted_snapshot_refuses_a_replaced_pod_with_the_same_ip_node_and_labels(self):
        run = self.make()
        run.pod()["metadata"]["uid"] = "new-pod-uid"
        with self.assertRaisesRegex(runner.IdentityMismatch, "was replaced"):
            run.observe_agent_workload(run.created, expect=run.agent)

    def test_the_pre_use_check_compares_the_recorded_pod_identity_itself(self):
        run = self.make()
        altered = dict(run.pods["agent"], uid="a-different-recorded-uid")   # cluster unchanged, record differs
        with self.assertRaisesRegex(runner.IdentityMismatch, "no longer matches its recorded identity"):
            run.require_generated_pod_identity(altered)

    def test_a_labelled_pod_with_no_owner_is_refused_for_its_missing_owner_not_a_side_effect(self):
        run = self.make()
        run.put("pod", "stray", metadata={"name": "stray", "namespace": run.ns, "uid": "stray-uid", "labels": run.labels()}, spec={}, status={})
        with self.assertRaisesRegex(runner.IdentityMismatch, "0 controller owner references"):
            run.observe_agent_workload(run.created)

    def test_the_drift_path_re_reads_the_service_identity_even_if_the_pre_use_check_were_skipped(self):
        run = self.make()
        run.require_pod_identity = lambda key: None                         # isolate the drift path's own re-read
        run.store[("service", run.ns, run.AGENT)]["metadata"]["uid"] = "replacement-svc"
        with self.assertRaisesRegex(runner.IdentityMismatch, "Service was replaced"):
            run.measure_service_drift()
        self.assertFalse(run.drift_verified)

    def test_the_drift_path_re_reads_the_service_owner_even_if_the_pre_use_check_were_skipped(self):
        run = self.make()
        run.require_pod_identity = lambda key: None
        run.store[("service", run.ns, run.AGENT)]["metadata"]["ownerReferences"] = run.own_ref(
            "Agent", run.AGENT, "agent-uid", api_version="example.com/v1alpha1")
        with self.assertRaises(runner.IdentityMismatch):
            run.measure_service_drift()

    def test_a_replaced_service_is_refused_while_polling_before_any_post_check_runs(self):
        run = Phase1ScriptedRun()
        self.addCleanup(__import__("shutil").rmtree, run.evidence, True)
        run.repair_replaces_service = True
        calls = []
        real = run.observe_agent_workload
        run.observe_agent_workload = lambda *a, **k: (calls.append(1), real(*a, **k))[1]
        original = run.measure_service_drift

        def counted():
            before = len(calls)
            try:
                original()
            finally:
                run.observe_calls_in_drift = len(calls) - before
        run.measure_service_drift = counted
        self.assertNotEqual(run.execute(), 0)
        # Exactly one workload observation inside the drift path: the pre-patch re-proof. The refusal came from the
        # polling read, so the post-repair observation never ran.
        self.assertEqual(run.observe_calls_in_drift, 1)

    def test_a_stale_condition_generation_is_refused_even_when_the_status_generation_is_current(self):
        run = self.make()
        status = run.store[(runner.KIND_AGENT, run.ns, run.AGENT)]["status"]
        status["conditions"][1]["observedGeneration"] = 0               # Ready is True but for an older generation
        with self.assertRaisesRegex(runner.RunError, "Agent condition Ready is not True at generation"):
            run.observe_agent_workload(run.created)

    def test_parent_labels_are_checked_explicitly_even_if_the_api_ignored_the_selector(self):
        # The list call selects by label; an API (or fake) that returned unlabelled objects must still be refused.
        for kind, name in (("replicaset", None), ("pod", None)):
            with self.subTest(kind):
                run = self.make()
                run.api_list = lambda k, namespace, selector, run=run: [
                    json.loads(json.dumps(obj)) for key, obj in run.store.items()
                    if len(key) == 3 and key[0] == k and key[1] == namespace and key[2].startswith("p1t9-")]
                target = run.store[(kind, run.ns, run.RS if kind == "replicaset" else run.POD)]
                target["metadata"]["labels"] = {}
                with self.assertRaisesRegex(runner.IdentityMismatch, "lacks label"):
                    run.observe_agent_workload(run.created)

    def test_a_replicaset_owner_reference_with_the_right_uid_and_the_wrong_api_version_is_refused_while_listing(self):
        run = self.make()
        run.store[("replicaset", run.ns, run.RS)]["metadata"]["ownerReferences"][0]["apiVersion"] = "apps/v1beta2"
        with self.assertRaisesRegex(runner.IdentityMismatch, "different owner kind or API version"):
            run.observe_agent_workload(run.created)


class PodOwnerReferenceNameTests(unittest.TestCase):
    """r2 finding 1: the generated Pod's controller reference must name the accepted ReplicaSet exactly.

    In every case the reference keeps the right kind (ReplicaSet), API version (apps/v1) and UID (the accepted
    ReplicaSet's), so only the name differs and the missing name check is the only thing that can refuse it."""

    WRONG = "another-replicaset"

    def isolate_name(self, run):
        ref = run.pod()["metadata"]["ownerReferences"][0]
        ref["name"] = self.WRONG
        self.assertEqual((ref["kind"], ref["apiVersion"], ref["uid"], ref["controller"]), ("ReplicaSet", "apps/v1", "rs-uid", True))
        self.assertNotEqual(ref["name"], run.RS)

    def lineage(self):
        run = AgentLineageRun()
        self.addCleanup(__import__("shutil").rmtree, run.evidence, True)
        return run

    def test_1_initial_observation_refuses_the_wrong_replicaset_name(self):
        run = self.lineage()
        self.isolate_name(run)
        with self.assertRaisesRegex(runner.IdentityMismatch, "not controlled by ReplicaSet %s" % run.RS):
            run.observe_agent_workload(run.created)
        self.assertFalse(run.agent_verified)
        self.assertNotIn("agent", run.pods)                    # nothing was recorded
        self.assertEqual(run.execs(), [])
        # the same object with the correct name is accepted (the name is what is being judged)
        run.pod()["metadata"]["ownerReferences"][0]["name"] = run.RS
        run.accept()

    def test_1b_the_real_execute_flow_stops_at_acceptance_with_no_exec_or_mutation(self):
        run = Phase1ScriptedRun()
        self.addCleanup(__import__("shutil").rmtree, run.evidence, True)
        self.isolate_name(run)
        self.assertNotEqual(run.execute(), 0)
        report = run.report_json()
        self.assertIn("not controlled by ReplicaSet", report["failure"])
        self.assertFalse(report["agent_verified"])
        self.assertEqual((run.execs(), run.trials), ([], []))
        self.assertNotIn("sensitivity-delete-policy", run.labels_issued())
        self.assertNotIn("delete-authorized-cluster", run.labels_issued())

    def test_2_a_name_change_after_acceptance_is_refused_before_a_generated_pod_source_exec(self):
        run = self.lineage()
        run.accept()
        recorded, snapshot = json.loads(json.dumps(run.pods["agent"])), json.loads(json.dumps(run.agent))
        self.isolate_name(run)
        with self.assertRaisesRegex(runner.IdentityMismatch, "not controlled by ReplicaSet"):
            run.exec_probe("agent", "dial", run.pods["control-system"]["ip"], 1, port=18080)
        self.assertEqual(run.execs(), [])                      # no affected exec
        self.assertEqual((run.pods["agent"], run.agent), (recorded, snapshot))   # no adoption or re-recording

    def test_3_a_name_change_after_acceptance_is_refused_before_a_generated_pod_destination_exec(self):
        run = self.lineage()
        run.accept()
        recorded, snapshot = json.loads(json.dumps(run.pods["agent"])), json.loads(json.dumps(run.agent))
        self.isolate_name(run)
        with self.assertRaisesRegex(runner.IdentityMismatch, "not controlled by ReplicaSet"):
            run.exec_probe("control-system", "dial", recorded["ip"], 1, port=8080)
        self.assertEqual(run.execs(), [])
        self.assertEqual((run.pods["agent"], run.agent), (recorded, snapshot))

    def test_4_a_name_change_at_the_final_lineage_check_leaves_restoration_unproved_and_retains_everything(self):
        run = Phase1ScriptedRun()
        self.addCleanup(__import__("shutil").rmtree, run.evidence, True)
        captured = {}
        done = []

        def hook(r, poll):
            uids = r.policy_uids
            if uids[min(poll - 1, len(uids) - 1)] is not None and not done:
                done.append(True)       # after the restoration GET, before the final lineage check
                captured["pod"], captured["agent"] = json.loads(json.dumps(r.pods["agent"])), json.loads(json.dumps(r.agent))
                self.isolate_name(r)
        run.after_poll.append(hook)
        self.assertNotEqual(run.execute(), 0)
        report, labels = run.report_json(), run.labels_issued()
        self.assertIn("not controlled by ReplicaSet", report["failure"])
        # no restoration confirmation, no adoption or re-recording
        self.assertEqual((report["sensitivity_policy_deleted"], report["restoration_verified"]), (True, False))
        self.assertEqual((run.pods["agent"], run.agent), (captured["pod"], captured["agent"]))
        # fixture and cluster deletion suppressed; evidence and the private workdir retained
        self.assertFalse(report["cleanup_complete"])
        self.assertEqual([l for l in labels if l.startswith("cleanup-")], [])
        self.assertNotIn("delete-authorized-cluster", labels)
        self.assertNotIn("cluster-inventory-present", labels)
        self.assertFalse(report["cluster_deleted"])
        self.assertFalse(run.workdir_removed)
        self.assertTrue(os.path.exists(os.path.join(run.evidence, "report.json")))
        # the owned manager collection was still attempted (stopped once for the control, once in the failure path)
        self.assertGreaterEqual(labels.count("stop-manager"), 2)
        self.assertEqual(run.manager.state, runner.op.State.REAPED)
        # no affected exec: nothing was exec'd after the restoration read
        self.assertEqual([e for e in run.exec_log if e[4].startswith(("trial:", "control-2", "control-3"))], [])
        self.assertEqual(run.health_rounds.get("agent"), 1)
        self.assertEqual(run.trials, [])

    def test_rollout_handling_is_preserved_an_older_replicaset_pod_is_transient_not_a_mismatch(self):
        run = self.lineage()
        # An older ReplicaSet of the same Deployment (scaled to 0) still has a terminating-soon Pod during a rollout.
        run.put("replicaset", "older", metadata={"name": "older", "namespace": run.ns, "uid": "old-rs-uid",
                                                 "labels": run.labels(),
                                                 "ownerReferences": run.own_ref("Deployment", run.AGENT, "dep-uid")},
                spec={"replicas": 0})
        run.put("pod", "older-pod", metadata={"name": "older-pod", "namespace": run.ns, "uid": "old-pod-uid",
                                              "labels": run.labels(),
                                              "ownerReferences": run.own_ref("ReplicaSet", "older", "old-rs-uid")},
                spec={}, status={})
        with self.assertRaises(runner.RunError) as caught:
            run.observe_agent_workload(run.created)
        self.assertNotIsInstance(caught.exception, runner.IdentityMismatch)       # polling may continue
        self.assertIn("rollout is still replacing", str(caught.exception))
        del run.store[("pod", run.ns, "older-pod")]                                # the rollout finishes
        run.accept()
        # A Pod controlled by a ReplicaSet that is NOT of this Deployment is never a rollout: immediate refusal.
        run.put("pod", "foreign-pod", metadata={"name": "foreign-pod", "namespace": run.ns, "uid": "foreign",
                                                "labels": run.labels(),
                                                "ownerReferences": run.own_ref("ReplicaSet", "elsewhere", "elsewhere-uid")},
                spec={}, status={})
        with self.assertRaises(runner.IdentityMismatch):
            run.observe_agent_workload(run.created, expect=run.agent)


if __name__ == "__main__":
    unittest.main()
