# Trusted collector image only (ADR-013). Built by the owner during authorized
# preparation; the fleet never builds or pulls it. No package install, no task
# input. The base digest is linux/arm64 and matches versions.json.
FROM docker.io/library/python@sha256:251373b7c475f5f42f495b820558fab766b6fda7965d759d25db2f27ebbcc617
COPY exporter.py entrypoint.py /opt/fleet/
USER 10001:10001
ENTRYPOINT ["/usr/local/bin/python3", "-I", "-B", "/opt/fleet/entrypoint.py"]
