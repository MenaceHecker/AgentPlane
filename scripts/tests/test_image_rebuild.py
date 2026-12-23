"""Offline controls for scripts/budget-image-rebuild (P2-T3 Revision 4 gosu rebuild).

STUBS AND FILES ONLY: no Docker daemon, registry, network, vulnerability database, build or scan runs here.
Run:  python3 -B -I -m unittest discover -s scripts/tests -p 'test_image_rebuild.py' -v
There are no skips in this file.
"""
import copy
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
sys.path.insert(0, os.path.join(REPO, "scripts", "lib"))


def load(name, rel):
    spec = importlib.util.spec_from_file_location(name, os.path.join(REPO, rel))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


R = load("rebuild_under_test", "scripts/budget-image-rebuild/rebuild.py")


def slurp(path, mode="r"):
    with open(path, mode) as fh:
        return fh.read()


def git(*args):
    return subprocess.run(["git", *args], cwd=REPO, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=60).stdout.decode().strip()


class WorkRepo(unittest.TestCase):
    """A private copy of exactly the files the identity controls read, so each test can alter one byte."""
    FILES = (R.INPUTS_FILE, R.DOCKERFILE, R.PLAN_FILE, R.DISPOSITION, R.PROVENANCE)

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="rebuild-test-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo = os.path.join(self.tmp, "repo")
        for rel in self.FILES:
            src, dst = os.path.join(REPO, rel), os.path.join(self.repo, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            (shutil.copytree if os.path.isdir(src) else shutil.copy)(src, dst)
        self.doc, _ = R.load_inputs(self.repo)

    def edit(self, rel, fn, mode="r"):
        path = os.path.join(self.repo, rel)
        data = slurp(path, mode)
        with open(path, "w" if mode == "r" else "wb") as fh:
            fh.write(fn(data))


class InputIdentityTests(WorkRepo):
    def test_the_committed_inputs_pass_every_identity_control(self):
        self.assertEqual(R.input_problems(self.doc, self.repo), [])
        with open(os.devnull, "w") as sink:
            self.assertEqual(R.run_check(out=sink), 0)

    def test_every_pinned_element_is_load_bearing(self):
        def sub(path, value):
            def go(d):
                o = d
                for k in path[:-1]:
                    o = o[k]
                o[path[-1]] = value
            return go
        bad = {
            "postgres index": sub(("postgres", "index"), "sha256:" + "0" * 64),
            "postgres tag": sub(("postgres", "tag"), "17.12"),
            "postgres amd64 child": sub(("postgres", "platforms", "linux/amd64", "child"), "sha256:" + "1" * 64),
            "postgres arm64 config": sub(("postgres", "platforms", "linux/arm64", "config"), "sha256:" + "2" * 64),
            "golang index": sub(("golang", "index"), "sha256:" + "3" * 64),
            "golang tag": sub(("golang", "tag"), "latest"),
            "golang arm64 child": sub(("golang", "platforms", "linux/arm64", "child"), "sha256:" + "4" * 64),
            "golang amd64 config": sub(("golang", "platforms", "linux/amd64", "config"), "sha256:" + "5" * 64),
            "go version": sub(("go_version",), "go1.24.6"),
            "gosu tag": sub(("gosu", "tag"), "1.19"),
            "gosu commit": sub(("gosu", "commit"), "0" * 40),
            "archive hash": sub(("gosu", "archive_sha256"), "0" * 64),
            "go.mod hash": sub(("gosu", "go_mod_sha256"), "0" * 64),
            "module version": sub(("gosu", "modules", "golang.org/x/sys"), "v0.2.0"),
            "extra module": sub(("gosu", "modules", "example.invalid/x"), "v1.0.0"),
            "build env": sub(("build", "env", "GOTOOLCHAIN"), "auto"),
            "strip flag": sub(("build", "go_build_flags"), ["-mod=readonly", "-trimpath", "-buildvcs=false", "-ldflags=-s"]),
            "binary mode": sub(("build", "binary_mode"), "4755"),
            "binary path": sub(("build", "binary_path"), "/usr/bin/gosu"),
            "output tag": sub(("output_tag",), "agentplane/budget-postgres:latest"),
            "third platform": sub(("platforms",), ["linux/amd64", "linux/arm64", "linux/386"]),
            "scope": sub(("scope",), "acceptance"),
            "retry budget": sub(("limits", "max_builds_per_platform"), 2),
            "scan budget": sub(("limits", "max_scans_per_platform"), 3),
            "deadline": sub(("limits", "job_deadline_seconds"), 3600),
            "retention": sub(("limits", "artifact_retention_days"), 30),
        }
        for name, fn in bad.items():
            with self.subTest(name):
                doc = copy.deepcopy(self.doc)
                fn(doc)
                self.assertNotEqual(R.input_problems(doc, self.repo), [], name)

    def test_the_plan_table_is_the_source_of_every_digest(self):
        plan = slurp(os.path.join(REPO, R.PLAN_FILE))
        for blk in ("postgres", "golang"):
            self.assertIn(self.doc[blk]["index"], plan)
            for plat in R.PLATFORMS:
                self.assertIn(self.doc[blk]["platforms"][plat]["child"], plan)
                self.assertIn(self.doc[blk]["platforms"][plat]["config"], plan)
        self.assertIn(self.doc["gosu"]["archive_sha256"], plan)
        self.assertIn(self.doc["gosu"]["commit"], plan)
        # a digest that the plan does not list is refused even when it is internally consistent
        self.edit(R.PLAN_FILE, lambda t: t.replace(self.doc["golang"]["index"], "sha256:" + "9" * 64))
        self.assertTrue(any("golang index" in x for x in R.input_problems(self.doc, self.repo)))

    def test_provenance_tampering_is_detected(self):
        for name in ("postgres-index.json", "golang-amd64-manifest.json", "postgres-arm64-config.json", "gosu-source.tar.gz"):
            with self.subTest(name):
                shutil.rmtree(self.repo)
                self.setUp.__func__(self)
                self.edit(os.path.join(R.PROVENANCE, name), lambda b: b + b" ", mode="rb")
                self.assertNotEqual(R.input_problems(self.doc, self.repo), [], name)
        shutil.rmtree(self.repo)
        self.setUp.__func__(self)
        os.unlink(os.path.join(self.repo, R.PROVENANCE, "golang-index.json"))
        self.assertNotEqual(R.input_problems(self.doc, self.repo), [])

    def test_the_dockerfile_may_only_do_what_the_plan_permits(self):
        text = slurp(os.path.join(self.repo, R.DOCKERFILE))
        mutations = {
            "mutable base": lambda t: t.replace("FROM ${BASE_REF}", "FROM postgres:17.12-bookworm"),
            "mutable compiler": lambda t: t.replace("FROM ${GOLANG_REF} AS modules", "FROM golang:1.27.5-bookworm AS modules"),
            "network during compile": lambda t: t.replace("RUN --network=none ", "RUN "),
            "proxy during compile": lambda t: t.replace("GOPROXY=off", "GOPROXY=https://proxy.golang.org"),
            "strip": lambda t: t.replace("-buildvcs=false -o", "-buildvcs=false -ldflags=-s -o"),
            "tidy": lambda t: t.replace("go mod verify", "go mod tidy"),
            "toolchain auto": lambda t: t.replace("GOTOOLCHAIN=local", "GOTOOLCHAIN=auto"),
            "apt": lambda t: t + "\nRUN apt-get update\n",
            "extra final copy": lambda t: t + "COPY /etc/passwd /etc/passwd\n",
            "final user": lambda t: t + "USER root\n",
            "final run": lambda t: t + "RUN chmod u+s /usr/local/bin/gosu\n",
            "final entrypoint": lambda t: t + 'ENTRYPOINT ["/bin/sh"]\n',
            "setuid copy": lambda t: t.replace("--chmod=0755", "--chmod=4755"),
            "cache mount": lambda t: t.replace("RUN go version", "RUN --mount=type=cache,target=/root go version"),
            "external frontend": lambda t: "# syntax=docker/dockerfile:1\n" + t,
            "fourth stage": lambda t: t.replace("FROM modules AS build", "FROM alpine AS extra\nFROM modules AS build"),
        }
        for name, fn in mutations.items():
            with self.subTest(name):
                self.edit(R.DOCKERFILE, lambda _t, f=fn: f(text))
                self.assertNotEqual(R.dockerfile_problems(self.repo), [], name)
        self.edit(R.DOCKERFILE, lambda _t: text)
        self.assertEqual(R.dockerfile_problems(self.repo), [])

    def test_the_disposition_must_stay_pending(self):
        for name, fn in {
            "approved": lambda o: o.update(status="APPROVED"),
            "creation permitted": lambda o: o.update(fixture_creation_permitted=True),
            "image chosen": lambda o: o.update(image_index="sha256:" + "a" * 64),
            "exception": lambda o: o.update(exception={"x": 1}),
            "decision": lambda o: o.update(owner_decision="yes"),
        }.items():
            with self.subTest(name):
                self.edit(R.DISPOSITION, lambda t, f=fn: (lambda o: (f(o), json.dumps(o))[1])(json.loads(t)))
                self.assertNotEqual(R.unchanged_problems(self.repo), [], name)
                shutil.copy(os.path.join(REPO, R.DISPOSITION), os.path.join(self.repo, R.DISPOSITION))
        self.assertEqual(R.unchanged_problems(self.repo), [])


class UnchangedPathsTests(unittest.TestCase):
    BASE = "3d29ed8a7649426afc2b299973e49ea298ec7fe5"   # planning baseline recorded in the Revision 4 plan

    def test_the_scanner_evaluator_runtime_pins_old_evaluation_and_product_code_are_unchanged(self):
        for path in ("scripts/scan-mock-image.sh", "scripts/lib/evaluate_trivy.py", "scripts/budget-store-pins.json",
                     "scripts/budget-image-candidates.json", "agents/plans/P2-T3-image-disposition.json",
                     ".github/workflows/budget-image-evaluation.yml", "scripts/validate-image-evaluation-request.py",
                     "agents/runs/P2-T3/image-evaluation-request.json", "internal", "cmd", "api", "go.mod", "go.sum"):
            with self.subTest(path):
                self.assertEqual(git("diff", "--name-only", self.BASE, "HEAD", "--", path), "", path)

    def test_the_consumed_request_is_untouched_and_the_history_of_the_old_validator_is_intact(self):
        self.assertEqual(git("log", "--full-history", "--format=%H", "--", "agents/runs/P2-T3/image-evaluation-request.json"),
                         "ecafac05c5234772cd6b305b1b40536f56a9edf4")


if __name__ == "__main__":
    unittest.main()
