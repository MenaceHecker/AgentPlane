#!/usr/bin/env python3
"""Validate the rendered P1-T8 Cilium chart without contacting a cluster."""

import re
import sys

EXPECTED_IMAGES = {
    "quay.io/cilium/cilium:v1.20.5@sha256:aa72499f075ad729947ea91b026218aceba24f1a8e4534bf36b8368c7c561526",
    "quay.io/cilium/operator-generic:v1.20.5@sha256:c6e7de6665aa9701db86c4fe46828a75a0d167afe084a9ffb5bce34b2c4fa8c4",
}
IMAGE_LINE = re.compile(r"^\s*image:\s*(?:\"([^\"]+)\"|'([^']+)'|([^\s#]+))\s*(?:#.*)?$", re.MULTILINE)
KIND_LINE = re.compile(r"^kind:\s*([^\s#]+)\s*$", re.MULTILINE)
NAME_LINE = re.compile(r"^metadata:\s*\n(?:^  [^\n]*\n)*?^  name:\s*([^\s#]+)\s*$", re.MULTILINE)


def validate(rendered):
    errors = []
    images = []
    resources = []
    for document in re.split(r"(?m)^---\s*$", rendered):
        image_values = []
        for match in IMAGE_LINE.finditer(document):
            image = next(value for value in match.groups() if value is not None)
            images.append(image)
            image_values.append(image)
        kind_match = KIND_LINE.search(document)
        name_match = NAME_LINE.search(document)
        if kind_match and name_match:
            kind, name = kind_match.group(1), name_match.group(1)
            resources.append((kind, name, document))
            if (kind == "DaemonSet" and name == "cilium-envoy") or (
                kind in {"Deployment", "DaemonSet", "Service", "ServiceAccount"}
                and name.startswith("hubble-")
            ):
                errors.append("unexpected standalone Hubble/Envoy resource %s/%s" % (kind, name))

    if not images:
        errors.append("rendered chart contains no image references")
    unexpected = sorted(set(images) - EXPECTED_IMAGES)
    if unexpected:
        errors.append("unapproved or unpinned image references: %s" % ", ".join(unexpected))
    missing = sorted(EXPECTED_IMAGES - set(images))
    if missing:
        errors.append("required pinned image references are missing: %s" % ", ".join(missing))

    operators = [(kind, name, doc) for kind, name, doc in resources if kind == "Deployment" and name == "cilium-operator"]
    if len(operators) != 1:
        errors.append("expected exactly one cilium-operator Deployment, got %d" % len(operators))
    elif not re.search(r"(?m)^  replicas:\s*1\s*$", operators[0][2]):
        errors.append("cilium-operator must render with exactly one replica")

    if errors:
        return errors
    return []


def main():
    rendered = sys.stdin.read()
    errors = validate(rendered)
    if errors:
        for error in errors:
            print("ERROR: " + error, file=sys.stderr)
        return 1
    print("Cilium chart render: approved images only; one operator; no standalone Hubble/Envoy")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
