"""Offline tests for P1-T8 chart validation and NetworkPolicy test assumptions."""

import os
import sys
import unittest
import io
import json
import importlib.util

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
               "contexts": [{"name": runner.CONTEXT, "context": {"cluster": "c", "user": "u"}}],
               "clusters": [{"name": "c", "cluster": {"server": "https://127.0.0.1"}}],
               "users": [{"name": "u", "user": {"token": "redacted"}}]}
        self.assertEqual(runner.verify_private_kubeconfig_view(json.dumps(cfg)),
                         {"context": runner.CONTEXT, "contexts": 1, "clusters": 1, "users": 1})
        cfg["contexts"].append(dict(cfg["contexts"][0], name="foreign"))
        with self.assertRaisesRegex(runner.RunError, "exactly one"):
            runner.verify_private_kubeconfig_view(json.dumps(cfg))

    def test_node_gate_checks_version_readiness_pool_labels_and_count(self):
        with open(os.path.join(FIXTURES, "nodes.json"), encoding="utf-8") as stream:
            doc = json.load(stream)
        nodes = doc["items"]
        self.assertEqual(set(runner.parse_nodes(json.dumps(doc))), {"control-plane", "system", "tenant"})
        nodes[2]["status"]["conditions"][0]["status"] = "False"
        with self.assertRaisesRegex(runner.RunError, "not Ready"):
            runner.parse_nodes(json.dumps({"items": nodes}))
        with self.assertRaisesRegex(runner.RunError, "exactly three"):
            runner.parse_nodes(json.dumps({"items": nodes[:2]}))
        self.assertTrue(runner.kernel_at_least_510("6.12.1-linuxkit"))
        self.assertTrue(runner.kernel_at_least_510("5.10.0"))
        self.assertFalse(runner.kernel_at_least_510("5.9.99"))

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

    def test_every_cluster_command_gets_private_kubeconfig_and_context(self):
        self.assertEqual(runner.kubectl_argv("/private/run/kubeconfig", "get", "nodes"),
                         ["kubectl", "--kubeconfig", "/private/run/kubeconfig", "--context", runner.CONTEXT, "get", "nodes"])
        args = runner.helm_argv("/private/run/kubeconfig", "status", "cilium")
        self.assertIn("--kubeconfig", args)
        self.assertIn("--kube-context", args)
        self.assertIn(runner.CONTEXT, args)

    def test_child_environment_drops_ambient_cluster_credentials(self):
        clean = runner.child_environment({"PATH": "/stub", "KUBECONFIG": "/foreign", "KUBERNETES_SERVICE_HOST": "x", "HOME": "/h"})
        self.assertEqual(clean, {"PATH": "/stub", "HOME": "/h"})

    def test_tool_override_is_in_process_and_allowlisted(self):
        args = runner.build_parser().parse_args(["--cluster", runner.AUTHORIZED_CLUSTER])
        run = runner.NetworkPolicyRun(args, io.StringIO(), io.StringIO(), tool_overrides={"kubectl": "/stub/kubectl"})
        self.assertEqual(run.argv("kubectl", "get", "nodes"), ["/stub/kubectl", "get", "nodes"])
        with self.assertRaisesRegex(runner.RunError, "unsupported keys"):
            runner.NetworkPolicyRun(args, io.StringIO(), io.StringIO(), tool_overrides={"shell": "/bin/sh"})


if __name__ == "__main__":
    unittest.main()
