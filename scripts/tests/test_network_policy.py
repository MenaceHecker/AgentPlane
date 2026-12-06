"""Offline tests for P1-T8 chart validation and NetworkPolicy test assumptions."""

import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, os.path.join(REPO, "scripts"))
import check_cilium_chart  # noqa: E402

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


if __name__ == "__main__":
    unittest.main()
