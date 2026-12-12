#!/usr/bin/env python3
"""Deterministic local command stub; it has no cluster or network behavior."""
import json
import os
import sys

print(json.dumps({"argv": sys.argv[1:],
                  "ambient": {key: os.environ.get(key) for key in
                              ("KUBECONFIG", "KUBERNETES_SERVICE_HOST", "DOCKER_HOST", "DOCKER_CONTEXT")}},
                 sort_keys=True))
