#!/usr/bin/env python3
"""Regenerate the committed moby-28.0.4 save fixtures from a built gen_save binary (see provenance.json).

  python3 -I scripts/budget-image-rebuild/reference/make_fixtures.py /abs/path/to/gen_save [OUTDIR]

Offline and manual only; tests never run this. Inputs are synthetic layers and the committed pinned base configs.
The archives record the generating user's numeric uid/gid in their tar headers (the engine runs as root: 0/0).
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest.mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
sys.path.insert(0, os.path.join(REPO, "scripts", "tests"))
sys.path.insert(0, os.path.join(REPO, "scripts", "lib"))
import test_image_rebuild as T  # noqa: E402  (the test module's synthetic layers and gosu)

CREATED = "2026-12-24T10:11:12.1234567Z"


def built_config(arch):
    """The synthetic base config plus exactly what the approved build changes, encoded compactly as an engine would."""
    gosu = T.fake_gosu(arch)
    layer = T.tar_bytes([("usr/", b"", 0o755, 0, 0, "dir"), ("usr/local/", b"", 0o755, 0, 0, "dir"),
                         ("usr/local/bin/", b"", 0o755, 0, 0, "dir"), ("usr/local/bin/gosu", gosu, 0o755, 0, 0, "file")])
    layers = T.base_layer_tars(arch) + [layer]
    cfg = T.base_config(arch)
    cfg["config"]["Labels"] = dict(cfg["config"].get("Labels") or {}, **T.R.NEW_LABELS)
    cfg["created"] = CREATED
    cfg["rootfs"] = {"type": "layers", "diff_ids": ["sha256:" + T.hashlib.sha256(x).hexdigest() for x in layers]}
    return json.dumps(cfg, separators=(",", ":")).encode(), layers


def plain_layers(n):
    return [T.tar_bytes([("f%d" % i, b"layer %d" % i, 0o644, 0, 0, "file")]) for i in range(n)]


def rootfs(layers):
    return {"type": "layers", "diff_ids": ["sha256:" + T.hashlib.sha256(x).hexdigest() for x in layers]}


def edge_config():
    """Unicode and HTML escaping, control characters, nil against empty collections, every omission rule, trailing-zero
    nanoseconds, a legacy container_config and the arm variant."""
    layers = plain_layers(3)
    text = "é 中 \U0001F600 <a&b> \u2028\u2029 \b\f\n\r\t\x01\x1f\x7f \"q\" \\ /"
    cfg = {
        "architecture": "arm64", "variant": "v8", "os": "linux", "author": text, "comment": "<&>",
        "created": "2026-01-02T03:04:05.000100000Z", "docker_version": "28.0.4", "container": "c" * 12,
        "container_config": {"Hostname": "h", "Env": [], "Cmd": ["/bin/sh", "-c", "a && b > c"], "Labels": {}},
        "config": {"User": "1000:1000", "ExposedPorts": {"80/tcp": {}, "443/tcp": {}}, "Env": [], "Cmd": None,
                   "Entrypoint": [text], "Volumes": {}, "Labels": {"b": "2", "a": text, "Z": "", "é": "<"},
                   "OnBuild": [], "Shell": [], "StopTimeout": 0, "ArgsEscaped": True, "NetworkDisabled": False,
                   "MacAddress": "", "Healthcheck": {"Test": ["CMD-SHELL", "true && false"], "Interval": 5000000000,
                                                     "Retries": 0}, "WorkingDir": "", "StopSignal": "SIGINT"},
        "rootfs": rootfs(layers), "history": [{"created": "2026-01-02T03:04:05Z", "created_by": "x"}],
    }
    return json.dumps(cfg, ensure_ascii=False, separators=(",", ":")).encode(), layers


def minimal_config():
    """No config, no created, an empty health check is elsewhere: the final record has `"created":null`."""
    layers = plain_layers(2)
    return json.dumps({"architecture": "amd64", "os": "linux", "rootfs": rootfs(layers)}, separators=(",", ":")).encode(), layers


def sparse_config():
    """An empty config object, an empty health check, null collections and a single layer."""
    layers = plain_layers(1)
    cfg = {"architecture": "amd64", "os": "linux", "created": "1999-12-31T23:59:59Z",
           "config": {"Healthcheck": {}, "Env": None, "Labels": None, "Volumes": None, "ExposedPorts": {}},
           "rootfs": rootfs(layers)}
    return json.dumps(cfg, separators=(",", ":")).encode(), layers


def compiler_reference(arch):
    with open(os.path.join(REPO, "scripts", "budget-image-rebuild", "inputs.json"), "rb") as fh:
        doc = json.load(fh)
    return T.R.pg_view(doc, "golang", "linux/" + arch)[0]["reference"]


# name -> (config and layers, name to save, the daemon's TZ)
CASES = {"built-amd64": (lambda: built_config("amd64"), None, "UTC"), "built-arm64": (lambda: built_config("arm64"), None, "UTC"),
         "built-arm64-london": (lambda: built_config("arm64"), None, "Europe/London"),
         "edge": (edge_config, None, "UTC"), "minimal": (minimal_config, None, "UTC"), "sparse": (sparse_config, None, "UTC"),
         "probe-amd64": (lambda: T.compiler_stand_in("amd64"), "amd64", "UTC"),
         "probe-arm64": (lambda: T.compiler_stand_in("arm64"), "arm64", "UTC"),
         "probe-arm64-london": (lambda: T.compiler_stand_in("arm64"), "arm64", "Europe/London"),
         "probe-amd64-kolkata": (lambda: T.compiler_stand_in("amd64"), "amd64", "Asia/Kolkata")}


def main(gen, outdir):
    os.makedirs(outdir, exist_ok=True)
    for name, (make, probe_arch, zone) in sorted(CASES.items()):
        config, layers = make()
        with tempfile.TemporaryDirectory() as tmp:
            paths = []
            for i, data in enumerate([config] + layers):
                paths.append(os.path.join(tmp, "in%03d" % i))
                with open(paths[-1], "wb") as fh:
                    fh.write(data)
            out = os.path.abspath(os.path.join(outdir, name + ".tar"))
            saved = compiler_reference(probe_arch) if probe_arch else T.R.OUTPUT_TAG
            subprocess.run([gen, paths[0], out, saved] + paths[1:], check=True, env={"TZ": zone, "TMPDIR": tmp})
        print(name, os.path.getsize(out))


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else os.path.join(REPO, "scripts", "tests", "fixtures", "image-rebuild", "moby-28.0.4"))
