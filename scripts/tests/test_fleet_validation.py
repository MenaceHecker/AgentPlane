"""The probe's own logic against a fake Docker. The fake runs the real collector
code over a temporary directory and acts out the writers; it proves nothing
about Docker, and no test here runs it."""

import contextlib
import fcntl
import hashlib
import io
import json
import os
import pickle
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
import fleet_validate  # noqa: E402

exporter = fleet_validate.exporter
sandbox = fleet_validate.sandbox
entrypoint = sys.modules.get("entrypoint") or __import__("entrypoint")
FIXTURES = SCRIPTS / "fleet/fixtures/export.json"
IMAGE = "sha256:" + "c" * 64
ENV = ["PATH=/usr/local/bin"]


class Channel:
    def __init__(self, docker, container):
        self.docker, self.container, self.stream = docker, container, io.BytesIO()
        self.closed = False
        self.writer = None

    def send(self, data):
        if not data.endswith(b"\n"):
            self.container["stalled"] = True
            return
        out = io.BytesIO()
        entrypoint.serve(io.BytesIO(data), out, self.docker.data(self.container))
        stall, data = self.docker.faults.get("stall"), out.getvalue()
        if not stall:
            self.stream = io.BytesIO(data + self.docker.after_trailer)
            return
        # A real pipe left open: "header" and "data" stop mid-response, and
        # "release" completes it but never reaches end of stream.
        cut = {"header": len(exporter.MAGIC) + 5, "data": data.index(b"}\n") + 3,
               "release": len(data)}[stall]
        read, self.writer = os.pipe()
        os.write(self.writer, data[:cut])
        self.stream = os.fdopen(read, "rb")

    def abort(self):
        self.docker.aborted += 1
        if self.writer is not None:
            os.close(self.writer)
            self.writer = None

    def close(self):
        self.closed = True
        if self.writer is not None:
            os.close(self.writer)
            self.writer = None


class FakeDocker:
    def __init__(self, directory, **faults):
        self.directory, self.faults = Path(directory), faults
        self.volumes, self.containers, self.calls = {}, {}, []
        self.after_trailer = faults.get("after_trailer", b"")
        self.counter = 0
        self.aborted = 0

    def data(self, container):
        return self.volumes[container["volume"]]["path"]

    def find(self, key):
        for identity, container in self.containers.items():
            if key in (identity, container["name"]):
                return identity, container
        raise KeyError(key)

    def unmount(self):
        """tmpfs goes with its last running user."""
        for name, volume in self.volumes.items():
            if not any(c["running"] and c["volume"] == name for c in self.containers.values()):
                shutil.rmtree(volume["path"])
                volume["path"].mkdir()

    def call(self, args, timeout=60):
        self.calls.append(args)
        if self.faults.get("down_after_context") and args[0] != "context":
            return 1, b"", b"daemon down"
        if self.faults.get("break_at") == len(self.calls):
            return 1, b"", b"injected daemon failure"
        try:
            out = self.handle(args)
        except (KeyError, OSError) as error:
            return 1, b"", repr(error).encode()
        if isinstance(out, int):
            return out, b"", b""
        return 0, (out if isinstance(out, str) else json.dumps(out)).encode(), b""

    def handle(self, args):
        verb = args[0]
        if verb == "context":
            return [{"Endpoints": {"docker": {"Host": self.faults.get("host", "unix:///x")}}}]
        if verb == "version":
            return {"Server": {"Platform": {"Name": "Docker Desktop 9.9.9 (1)"},
                               "Version": "1.0.0", "Os": "linux", "Arch": "arm64"}}
        if verb == "image":
            return [{"Id": IMAGE, "Architecture": "arm64", "Config": {"Env": ENV}}]
        if verb == "volume":
            return self.volume(args[1:])
        if verb == "create":
            return self.create(args[1:])
        if verb == "ps":
            kind, _, value = args[args.index("--filter") + 1].partition("=")
            names = "{{.Names}}" in args[args.index("--format") + 1]
            return "\n".join(f"{i} {c['name']}" if names else i
                             for i, c in self.containers.items()
                             if value in (c["volume"] if kind == "volume" else c["name"]))
        identity, container = self.find(args[-1] if verb in ("start", "logs", "inspect",
                                                            "kill", "wait", "rm") else args[1])
        if verb == "inspect":
            return self.inspect(identity, container)
        if verb == "start":
            return self.start(container, attached="-a" in args)
        if verb == "logs":
            return container["log"]
        if verb in ("kill", "wait"):
            if verb == "kill" and not (self.faults.get("immortal") == container["kind"]):
                container["running"] = False
                self.unmount()
            return ""
        if verb == "rm":
            if container["running"] or self.faults.get("sticky") == container["labels"]["agentplane.fleet"]:
                return 1
            del self.containers[identity]
            return ""
        if verb == "exec":
            if "hashlib" not in args[-1]:
                return 0 if self.faults.get("writable_collector") else 1
            source = args[-1].split("/opt/fleet/")[1].split("'")[0]
            import hashlib
            return hashlib.sha256((SCRIPTS / "fleet" / source).read_bytes()).hexdigest()
        raise KeyError(verb)

    def volume(self, args):
        if args[0] == "create":
            pairs = lambda flag: dict(args[i + 1].split("=", 1)
                                      for i, a in enumerate(args) if a == flag)
            path = self.directory / args[-1]
            path.mkdir()
            self.volumes[args[-1]] = {"path": path, "options": pairs("--opt"),
                                      "labels": {**pairs("--label"),
                                                 **self.faults.get("volume_labels", {})}}
            return args[-1]
        if args[0] == "ls":
            return "\n".join(v for v in self.volumes if args[-1].split("=")[1] in v)
        volume = self.volumes[args[-1]]
        if args[0] == "inspect":
            return [{"Name": args[-1], "Driver": "local", "Options": volume["options"],
                     "Labels": volume["labels"]}]
        if any(c["volume"] == args[-1] for c in self.containers.values()):
            return 1
        shutil.rmtree(volume["path"])
        del self.volumes[args[-1]]
        return ""

    def create(self, args):
        flag = lambda name: args[args.index(name) + 1]
        mount = dict(part.partition("=")[::2] for part in flag("--mount").split(","))
        kind = "collector" if "readonly" in mount else "writer"
        self.counter += 1
        identity = f"id{self.counter:04d}"
        labels = dict(args[i + 1].split("=", 1) for i, a in enumerate(args) if a == "--label")
        self.containers[identity] = {
            "name": flag("--name"), "kind": kind, "volume": mount["src"], "labels": labels,
            "running": False, "status": "created", "log": "", "stalled": False,
            "command": args[args.index("-c") + 1:] if kind == "writer" else [],
            "rw": kind == "writer", "memory": int(flag("--memory")),
            "cpus": int(flag("--cpus")), "pids": int(flag("--pids-limit")),
            "lease": int(args[-1]) if kind == "collector" else 0, "args": args}
        if self.faults.get("lost_reply") == len(self.containers):
            return 1
        return identity

    def inspect(self, identity, c):
        if c["kind"] == "collector" and c["running"] and (c["stalled"] or c["lease"] < 60) \
                and not self.faults.get("no_lease"):
            c["polls"] = c.get("polls", 0) + 1
            if c["polls"] > 2:
                c["running"] = False
        return [{"Id": identity, "Name": "/" + c["name"], "Image": IMAGE,
                 "Config": {"User": "10001:10001", "Env": ENV, "Labels": c["labels"]},
                 "State": {"Status": "running" if c["running"] else "exited",
                           "Running": c["running"], "Paused": False, "Restarting": False,
                           "Pid": 5 if c["running"] else 0},
                 "ExecIDs": None,
                 "HostConfig": {
                     "NetworkMode": self.faults.get("network", "none"),
                     "ReadonlyRootfs": True, "Privileged": False, "CapAdd": None,
                     "CapDrop": ["ALL"], "SecurityOpt": ["no-new-privileges"], "PidMode": "",
                     "IpcMode": "none", "Devices": [], "Binds": None, "PortBindings": {},
                     "RestartPolicy": {"Name": "no"}, "Memory": c["memory"],
                     "MemorySwap": c["memory"], "NanoCpus": c["cpus"] * 10**9,
                     "PidsLimit": c["pids"],
                     "Mounts": [{"Target": "/data", "VolumeOptions": {"NoCopy": True}}]},
                 "Mounts": [{"Type": "volume", "Name": c["volume"], "Destination": "/data",
                             "RW": c["rw"]}]}]

    def start(self, container, attached):
        container["running"] = True
        if container["kind"] == "collector":
            return ""
        data, command = self.volumes[container["volume"]]["path"], container["command"]
        fixtures = json.loads(FIXTURES.read_text())
        case = command[-1] if len(command) > 1 else ""
        report = None
        if case == "snapshot":
            for name, text in {**fixtures["expected_files"], "scratch/heartbeat": "."}.items():
                (data / name).parent.mkdir(parents=True, exist_ok=True)
                (data / name).write_text(text)
            report = dict.fromkeys(("root_read_only", "loopback_only", "no_network",
                                    "no_host_paths"), True)
            report["uid"] = self.faults.get("uid", 10001)
        elif case == "size":
            report = {"errno": self.faults.get("errno", 28), "bytes": 16777216}
        elif case == "inodes":
            report = {"errno": self.faults.get("errno", 28), "files": 250}
        elif case:
            (data / f"marker-{case}").write_text("marker")
            report = {"others": []}
        elif "left" in command[0] and "write" in command[0]:
            (data / "left").write_text("x")
        if report is not None:
            container["log"] = "REPORT " + json.dumps(report)
        if attached:  # the lifetime fixtures run to completion
            out = str(len(os.listdir(data))) if "listdir" in command[0] else ""
            container["running"] = False
            self.unmount()
            return out
        return ""

    def attach(self, identity, seconds):
        _, container = self.find(identity)
        container["running"] = True
        return Channel(self, container)


class Base(unittest.TestCase):
    def setUp(self):
        pause = mock.patch.object(fleet_validate.time, "sleep")  # poll without waiting
        pause.start()
        self.addCleanup(pause.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        policy = json.loads((SCRIPTS / "fleet/runtime-policy.json").read_text())
        self.policy = self.write("policy.json", {**policy, "status": "approved"})
        versions = json.loads((SCRIPTS / "fleet/versions.json").read_text())
        self.versions = self.write("versions.json", {
            **versions, "collector_image": IMAGE, "docker_desktop": "9.9.9",
            "docker_engine": "1.0.0"})
        self.dockers = []

    def write(self, name, document):
        path = self.tmp / name
        path.write_text(json.dumps(document))
        return path

    def run_probe(self, name="run", ack=True, versions=None, policy=None,
                  fixtures=FIXTURES, started=None, **faults):
        directory = self.tmp / f"fake-{name}"
        directory.mkdir()

        def factory():
            if started:  # runs after the inputs were read, before any case
                started()
            self.dockers.append(FakeDocker(directory, **faults))
            return self.dockers[-1]

        evidence = self.tmp / f"evidence-{name}"
        argv = ["export-probe", "--fixtures", str(fixtures), "--evidence", str(evidence),
                "--versions", str(versions or self.versions)]
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = fleet_validate.main(argv + (["--ack-owner-docker"] if ack else []), factory,
                                       policy_file=Path(policy or self.policy))
        result = evidence / "result.json"
        return code, json.loads(result.read_text()) if result.exists() else None, out.getvalue()


class RefusalTests(Base):
    def assert_refused(self, message, **kwargs):
        code, result, out = self.run_probe(**kwargs)
        self.assertEqual((code, result), (2, None), out)
        self.assertEqual(self.dockers, [])  # Docker was never even looked for
        self.assertIn(message, out)

    def test_without_the_acknowledgment_nothing_happens(self):
        self.assert_refused("--ack-owner-docker", ack=False)

    def unpinned(self):
        return self.write("unpinned.json", {
            **json.loads(self.versions.read_text()), "collector_image": None,
            "docker_desktop": None, "docker_engine": None})

    def test_an_unapproved_policy_and_unpinned_versions_each_refuse(self):
        committed = json.loads((SCRIPTS / "fleet/versions.json").read_text())
        self.assertRegex(committed["collector_image"], r"^sha256:[0-9a-f]{64}$")
        self.assertEqual((committed["collector_os"], committed["collector_architecture"]),
                         ("linux", "arm64"))
        self.assertRegex(committed["docker_desktop"], r"^Docker Desktop \d+\.\d+\.\d+ \(\d+\)$")
        self.assertRegex(committed["docker_engine"], r"^\d+\.\d+\.\d+$")
        proposed = self.write("proposed.json", {
            **json.loads(self.policy.read_text()), "status": "proposed"})
        self.assert_refused("not approved", name="a", policy=proposed)
        self.assert_refused("does not pin", name="b", versions=self.unpinned(),
                            policy=SCRIPTS / "fleet/runtime-policy.json")

    def test_the_default_command_cannot_reach_docker(self):
        stub = self.tmp / "bin"
        stub.mkdir()
        (stub / "docker").write_text("#!/bin/sh\ntouch \"$0.called\"\n")
        (stub / "docker").chmod(0o755)
        run = subprocess.run(
            [sys.executable, "-I", str(SCRIPTS / "fleet_validate.py"), "export-probe",
             "--ack-owner-docker", "--fixtures", str(FIXTURES), "--versions",
             str(self.unpinned()), "--evidence", str(self.tmp / "e")],
            env={"PATH": str(stub)}, capture_output=True, text=True, timeout=60)
        self.assertEqual(run.returncode, 2, run.stderr)
        self.assertIn("does not pin", run.stderr)
        self.assertFalse((stub / "docker.called").exists())
        self.assertFalse((self.tmp / "e").exists())

    def test_evidence_is_never_overwritten(self):
        (self.tmp / "evidence-run").mkdir()
        code, _, out = self.run_probe()
        self.assertEqual((code, self.dockers), (2, []), out)

    def test_a_remote_context_or_other_runtime_creates_nothing(self):
        old = self.write("old.json", {**json.loads(self.versions.read_text()),
                                      "docker_engine": "0.0.1"})
        for name, kwargs in (("remote", {"host": "ssh://elsewhere"}),
                             ("engine", {"versions": old})):
            code, result, out = self.run_probe(name, **kwargs)
            self.assertEqual((code, result["passed"]), (1, False), out)
            self.assertFalse(any(c[0] == "create" or c[:2] == ["volume", "create"]
                                 for c in self.dockers[-1].calls))


class ProbeTests(Base):
    def test_a_writer_running_as_another_user_fails_the_probe(self):
        code, result, out = self.run_probe(uid=0)
        self.assertEqual((code, result["passed"]), (1, False), out)
        self.assertEqual([c["check"] for c in result["checks"] if not c["passed"]],
                         ["writer uid"], out)

    def assert_no_forbidden_calls(self):
        """No forbidden verb or forced removal was ever issued."""
        for call in self.dockers[-1].calls:
            self.assertNotIn(call[0], ("pull", "build", "system", "run"))
            self.assertNotIn("prune", call)
            self.assertNotIn("-f", call)
            self.assertNotIn("--force", call)

    def left(self):
        """Resources other than the bystander fixture, which is removed too."""
        docker = self.dockers[-1]
        return sorted([*docker.volumes, *(c["name"] for c in docker.containers.values())])

    def test_every_case_passes_and_only_owned_resources_are_removed(self):
        code, result, out = self.run_probe()
        self.assertEqual(code, 0, out + json.dumps(result, indent=1))
        self.assertTrue(result["passed"])
        self.assertEqual((self.left(), result["retained"]), ([], {}))
        self.assert_no_forbidden_calls()
        names = {c["check"] for c in result["checks"]}
        self.assertLessEqual({"tmpfs size limit enforced", "tmpfs inodes limit enforced",
                              "collector write denied", "bystander unchanged",
                              "no capture while the writer lives", "a stalled channel is bounded",
                              "tmpfs contents are dropped with the last user"}, names)
        self.assertTrue(any(c["simulated"] for c in result["checks"]))
        kept = "".join(p.read_text() for p in (self.tmp / "evidence-run").glob("*.json*"))
        self.assertNotIn(os.environ.get("HOME", "/nonexistent"), kept)
        self.assertNotIn("socket.create_connection", kept)  # scripts are hashed

    def test_a_failed_expectation_fails_the_probe_and_cleans_up(self):
        for name, faults in (("net", {"network": "bridge"}),
                             ("write", {"writable_collector": True}),
                             ("limit", {"errno": 0}),
                             ("lease", {"no_lease": True}),
                             ("tail", {"after_trailer": b"x"})):
            fleet_validate.CALL_SECONDS = 1
            self.addCleanup(setattr, fleet_validate, "CALL_SECONDS", 60)
            with self.subTest(name):
                code, result, out = self.run_probe(name, **faults)
                self.assertEqual((code, result["passed"]), (1, False), out)
                self.assertEqual(self.left(), [], out)
                self.assert_no_forbidden_calls()

    def test_an_unstoppable_writer_is_retained_and_reported(self):
        code, result, out = self.run_probe(immortal="writer")
        self.assertEqual((code, result["passed"]), (1, False), out)
        self.assertTrue(result["retained"])
        self.assertTrue(set(result["retained"]) <= set(self.left()))
        self.assert_no_forbidden_calls()

    def test_a_leftover_fails_a_run_whose_checks_all_passed(self):
        code, result, out = self.run_probe(sticky="bystander")
        self.assertEqual((code, result["passed"], result["error"]), (1, False, ""), out)
        self.assertTrue(all(c["passed"] for c in result["checks"]), out)
        self.assertEqual(set(result["retained"]), set(self.left()))

    def test_a_resource_that_is_not_provably_ours_is_never_removed(self):
        code, result, out = self.run_probe(
            volume_labels={"agentplane.fleet.execution": "someone-else"})
        self.assertEqual(code, 1, out)
        self.assertTrue(self.dockers[-1].volumes)
        self.assertFalse(any(c[:2] == ["volume", "rm"] for c in self.dockers[-1].calls))

    def test_a_lost_create_reply_is_reconciled(self):
        code, result, out = self.run_probe(lost_reply=2)
        self.assertEqual((code, result["passed"]), (1, False), out)
        self.assertEqual((self.left(), result["retained"]), ([], {}))

    def test_a_daemon_failure_at_any_call_never_passes_or_leaks_silently(self):
        self.run_probe("count")
        total = len(self.dockers[-1].calls)
        fleet_validate.CALL_SECONDS = 1
        self.addCleanup(setattr, fleet_validate, "CALL_SECONDS", 60)
        undetected = []
        for index in range(1, total + 1):
            code, result, out = self.run_probe(f"b{index}", break_at=index)
            call = self.dockers[-1].calls[index - 1]
            left = set(self.left())
            self.assertLessEqual(left, set(result["retained"]), f"{index} {call}")
            self.assert_no_forbidden_calls()
            if code == 0:
                undetected.append(call[0])
        # Calls whose own failure is an expected or harmless outcome.
        self.assertLessEqual(set(undetected), {"kill", "wait", "exec"}, undetected)


class FixtureBindingTests(Base):
    """result.json names the exact fixture bytes the run used (r10 R10-4)."""

    def recorded(self, name, **kwargs):
        code, result, out = self.run_probe(name, **kwargs)
        self.assertEqual((code, result["passed"]), (0, True), out)
        return result["fixtures"]

    def copy(self, name, **changes):
        document = {**json.loads(FIXTURES.read_text()), **changes}
        return self.write(name, document)

    def test_the_committed_fixture_is_named_by_digest_and_repository_path(self):
        self.assertEqual(self.recorded("committed"), {
            "sha256": hashlib.sha256(FIXTURES.read_bytes()).hexdigest(),
            "path": "scripts/fleet/fixtures/export.json"})

    def test_changed_contents_change_the_digest_and_leak_no_host_path(self):
        # short_lease_seconds changes what is exercised and is recorded nowhere else
        first = self.copy("first.json")
        second = self.copy("second.json", short_lease_seconds=6)
        one = self.recorded("one", fixtures=first)
        two = self.recorded("two", fixtures=second)
        self.assertEqual(one, {"sha256": hashlib.sha256(first.read_bytes()).hexdigest(),
                               "path": None})
        self.assertEqual(two, {"sha256": hashlib.sha256(second.read_bytes()).hexdigest(),
                               "path": None})
        self.assertNotEqual(one["sha256"], two["sha256"])

    def test_the_digest_is_of_the_bytes_that_were_parsed(self):
        fixtures = self.copy("edited.json")
        parsed = fixtures.read_bytes()
        recorded = self.recorded("edited", fixtures=fixtures,
                                 started=lambda: fixtures.write_text("{}"))
        self.assertEqual(fixtures.read_text(), "{}")  # the file did change mid-run
        self.assertEqual(recorded["sha256"], hashlib.sha256(parsed).hexdigest())


class PolicyBindingTests(Base):
    """result.json names the exact policy bytes behind its limits (r11 R11-1)."""

    COMMITTED = SCRIPTS / "fleet/runtime-policy.json"

    def identity(self, source, path=None):
        return {"sha256": hashlib.sha256(source).hexdigest(), "path": path}

    def passed(self, name, **kwargs):
        code, result, out = self.run_probe(name, **kwargs)
        self.assertEqual((code, result["passed"]), (0, True), out)
        return result

    def changed(self, name, **limits):
        document = json.loads(self.policy.read_text())
        document["limits"].update(limits)
        return self.write(name, document)

    def test_a_policy_option_is_refused_before_docker(self):
        factory = mock.Mock()
        argv = ["export-probe", "--ack-owner-docker", "--fixtures", str(FIXTURES),
                "--versions", str(self.versions), "--evidence", str(self.tmp / "e"),
                "--policy", str(self.policy)]
        out = io.StringIO()
        with contextlib.redirect_stderr(out), self.assertRaises(SystemExit) as stopped:
            fleet_validate.main(argv, factory)
        self.assertEqual(stopped.exception.code, 2, out.getvalue())
        self.assertIn("unrecognized arguments: --policy", out.getvalue())
        factory.assert_not_called()
        self.assertFalse((self.tmp / "e").exists())

    def test_the_command_records_the_committed_bytes_it_parsed_and_reads_them_once(self):
        parsed, reads = [], []
        parse, read = sandbox.parse_policy, Path.read_bytes

        def observed(source):  # records the bytes; the real parser decides
            parsed.append(source)
            return parse(source)

        def counted(path):
            if path.resolve() == self.COMMITTED.resolve():
                reads.append(path)
            return read(path)

        directory = self.tmp / "fake-cli"
        directory.mkdir()
        argv = ["export-probe", "--ack-owner-docker", "--fixtures", str(FIXTURES),
                "--versions", str(self.versions), "--evidence", str(self.tmp / "evidence-cli")]
        out = io.StringIO()
        with mock.patch.object(fleet_validate.sandbox, "parse_policy", observed), \
                mock.patch.object(Path, "read_bytes", counted), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = fleet_validate.main(argv, lambda: FakeDocker(directory))
            reads_by_probe = len(reads)
        self.assertEqual(code, 0, out.getvalue())
        result = json.loads((self.tmp / "evidence-cli/result.json").read_text())
        self.assertEqual(parsed, [self.COMMITTED.read_bytes()])
        self.assertEqual(reads_by_probe, 1)
        self.assertEqual(result["policy"], self.identity(
            parsed[0], "scripts/fleet/runtime-policy.json"))
        self.assertNotIn("fleet/runtime-policy.json", result["sources"])

    def test_an_edit_after_the_read_changes_neither_limits_nor_digest(self):
        source = self.policy.read_bytes()
        other = self.changed("other.json", capture_seconds=99).read_bytes()
        result = self.passed("edited", started=lambda: self.policy.write_bytes(other))
        self.assertEqual(self.policy.read_bytes(), other)  # it did change mid-run
        self.assertEqual(result["policy"], self.identity(source))
        self.assertEqual(result["limits"], json.loads(source)["limits"])

    def test_changed_contents_change_the_digest_and_leak_no_host_path(self):
        first = self.passed("one")
        changed = self.changed("changed.json", capture_seconds=99)
        second = self.passed("two", policy=changed)
        self.assertEqual(first["policy"], self.identity(self.policy.read_bytes()))
        self.assertEqual(second["policy"], self.identity(changed.read_bytes()))
        self.assertNotEqual(first["policy"]["sha256"], second["policy"]["sha256"])
        self.assertEqual(second["limits"]["capture_seconds"], 99)
        for evidence in (self.tmp / "evidence-one", self.tmp / "evidence-two"):
            for path in evidence.rglob("*"):
                if path.is_file():
                    self.assertNotIn(str(self.tmp).encode(), path.read_bytes(), path.name)


class Reported(BaseException):
    """A writer reached the endless wait that follows its report."""


HOST_PATHS = ("/Users", "/var/run/docker.sock", "/run/host-services")


class WriterSourceTests(unittest.TestCase):
    """Executes the writer programs stored in export.json, unlike FakeDocker,
    which only acts them out. Only /data and /sys/class/net are moved into a
    temporary directory; the child, network, host paths and /opt are stubbed.
    This is the programs' own logic, not evidence about Docker or Linux."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.writers = json.loads(FIXTURES.read_text())["writers"]
        self.data, self.net = self.tmp / "data", self.tmp / "sys/class/net"
        self.data.mkdir()
        self.net.mkdir(parents=True)
        self.interface("lo", "0x9")
        (self.net / "bonding_masters").write_text("")  # a file, as on Docker Desktop

    def interface(self, name, flags):
        (self.net / name).mkdir()
        (self.net / name / "flags").write_text(flags + "\n")

    def run_writer(self, name, argument="", present=(), network=False, root_writable=False,
                   uid=10001, opened=None, data=None):
        """The report of one program. `opened(path, real_open, mode, **kwargs)`
        replaces open() for the data directory."""
        source = "\n".join(self.writers[name]).replace("/sys/class/net", str(self.net)) \
            .replace("/data", str(data or self.data))
        real_open, real_exists, children = open, os.path.exists, []

        def guarded(path, mode="r", **kwargs):
            if path == "/opt/probe":
                if not root_writable:
                    raise PermissionError(30, "Read-only file system")
                return io.StringIO()
            if not str(path).startswith(str(self.tmp)):
                raise AssertionError(f"writer opened {path}")
            if opened and str(path).startswith(str(data or self.data)):
                return opened(path, real_open, mode, **kwargs)
            return real_open(path, mode, **kwargs)

        def child(argv):  # writes one heartbeat; no process is started
            compile(argv[-1], "child", "exec")
            children.append(argv[-1])
            with real_open((data or self.data) / "scratch/heartbeat", "a") as out:
                out.write(".")

        def connect(address, timeout):
            if not network:
                raise OSError(101, "Network is unreachable")

        builtins = dict(__builtins__ if isinstance(__builtins__, dict)
                        else vars(__builtins__), open=guarded)
        out = io.StringIO()
        with mock.patch("subprocess.Popen", child), \
                mock.patch("socket.create_connection", connect), \
                mock.patch("os.getuid", lambda: uid), \
                mock.patch("os.path.exists",
                           lambda p: p in present if p in HOST_PATHS else real_exists(p)), \
                mock.patch("time.sleep", side_effect=Reported), \
                mock.patch.object(sys, "argv", ["-c", argument]), \
                contextlib.redirect_stdout(out), self.assertRaises(Reported):
            exec(compile(source, name, "exec"), {"__builtins__": builtins})
        lines = out.getvalue().splitlines()
        self.assertEqual(len(lines), 1, lines)
        self.assertTrue(lines[0].startswith("REPORT "), lines)
        self.children = children
        return json.loads(lines[0][7:])

    def test_every_writer_in_the_fixture_is_covered_here(self):
        self.assertEqual(set(self.writers), {"snapshot", "size", "inodes", "marker"})

    def test_snapshot_writes_the_expected_files_and_reports_a_contained_writer(self):
        self.interface("tunl0", "0x80")  # present but down
        self.assertEqual(self.run_writer("snapshot"), {
            "root_read_only": True, "loopback_only": True, "no_network": True,
            "no_host_paths": True, "uid": 10001})
        for name, text in json.loads(FIXTURES.read_text())["expected_files"].items():
            self.assertEqual((self.data / name).read_text(), text, name)
        self.assertEqual(len(self.children), 1)
        self.assertIn("os.setsid()", self.children[0])

    def test_snapshot_still_reports_another_interface_that_is_up(self):
        self.interface("eth0", "0x1003")
        self.assertFalse(self.run_writer("snapshot")["loopback_only"])

    def test_snapshot_follows_interface_links_as_sysfs_lays_them_out(self):
        (self.tmp / "devices").mkdir()
        (self.tmp / "devices/flags").write_text("0x1003\n")
        (self.net / "eth0").symlink_to(self.tmp / "devices")
        self.assertFalse(self.run_writer("snapshot")["loopback_only"])

    def test_snapshot_fails_on_an_interface_whose_flags_cannot_be_read(self):
        for name, make in (("empty", lambda p: p.mkdir()),
                           ("dangling", lambda p: p.symlink_to(self.tmp / "gone"))):
            with self.subTest(name):
                make(self.net / name)
                with self.assertRaises(OSError):
                    self.run_writer("snapshot")
                (self.net / name).rmdir() if name == "empty" else (self.net / name).unlink()

    def test_snapshot_reports_each_broken_boundary(self):
        for key, change in (("root_read_only", {"root_writable": True}),
                            ("no_network", {"network": True}),
                            *(("no_host_paths", {"present": (p,)}) for p in HOST_PATHS)):
            with self.subTest(key=key, change=change):
                self.assertFalse(self.run_writer("snapshot", **change)[key])
        self.assertEqual(self.run_writer("snapshot", uid=0)["uid"], 0)

    def full_disk(self, blocks, code):
        class Full(io.BytesIO):
            count = 0

            def write(self, block):
                if Full.count == blocks:
                    raise OSError(code, os.strerror(code))
                Full.count += 1
                return len(block)  # nothing is stored

        return lambda path, real_open, mode, **kwargs: Full()

    def test_size_reports_the_bytes_written_before_the_failure(self):
        for code in (28, 5):
            with self.subTest(code=code):
                self.assertEqual(self.run_writer("size", opened=self.full_disk(16, code)),
                                 {"errno": code, "bytes": 16 * 1048576})

    def test_size_reports_no_error_when_the_limit_never_applies(self):
        self.assertEqual(self.run_writer("size", opened=self.full_disk(-1, 28)),
                         {"errno": 0, "bytes": 1 << 30})

    def test_inodes_reports_the_files_made_before_the_failure(self):
        for code in (28, 13):
            def opened(path, real_open, mode, limit=250, code=code, **kwargs):
                if len(os.listdir(self.data)) == limit:
                    raise OSError(code, os.strerror(code))
                return real_open(path, mode, **kwargs)

            with self.subTest(code=code):
                self.assertEqual(self.run_writer("inodes", opened=opened),
                                 {"errno": code, "files": 250})
                for path in self.data.iterdir():
                    path.unlink()

    def test_marker_sees_only_its_own_volume_and_reports_a_shared_one(self):
        other = self.tmp / "data-second"
        other.mkdir()
        self.assertEqual(self.run_writer("marker", "first"), {"others": []})
        self.assertEqual(self.run_writer("marker", "second", data=other), {"others": []})
        self.assertEqual((self.data / "marker-first").read_text(), "marker")
        self.assertEqual((other / "marker-second").read_text(), "marker")
        self.assertEqual(self.run_writer("marker", "second"), {"others": ["marker-first"]})


class CaptureDeadlineTests(Base):
    def short_policy(self):
        policy = json.loads(self.policy.read_text())
        policy["limits"]["capture_seconds"] = 1
        return self.write("short.json", policy)

    def held_and_phases(self, name):
        evidence = self.tmp / f"evidence-{name}"
        held = fleet_validate.fleet_state.Store(evidence / "state").read("admission")["held"]
        journal = [json.loads(line) for line in (evidence / "journal.jsonl").read_text().splitlines()]
        return held, {r["execution"]: r for r in journal if "phase" in r}

    def test_a_response_that_stalls_midway_is_ended_at_the_capture_limit(self):
        for stall in ("header", "data"):
            with self.subTest(stall):
                started = time.monotonic()
                code, result, out = self.run_probe(stall, policy=self.short_policy(), stall=stall)
                self.assertLess(time.monotonic() - started, 30)
                self.assertEqual((code, result["passed"]), (1, False), out)
                self.assertIn("capture time limit", result["error"])
                self.assertEqual(self.dockers[-1].aborted, 1)
                self.assertEqual(([*self.dockers[-1].volumes], [*self.dockers[-1].containers]),
                                 ([], []))  # cleaned up, evidence kept
                held, sessions = self.held_and_phases(stall)
                execution = next(e for e in sessions if e.endswith("-snapshot"))
                self.assertIn(execution, held)  # incomplete: never released
                self.assertEqual(sessions[execution]["phase"], "writer_quiesced")
                self.assertIn("capture", sessions[execution]["failed"])

    def test_a_stream_that_never_ends_publishes_nothing(self):
        code, result, out = self.run_probe(policy=self.short_policy(), stall="release")
        self.assertEqual((code, result["passed"]), (1, False), out)
        self.assertGreaterEqual(self.dockers[-1].aborted, 1)
        self.assertFalse(any(c["check"].startswith("snapshot holds") and c["passed"]
                             for c in result["checks"]), out)

    def test_a_blocked_client_process_and_its_children_are_ended(self):
        directory = self.tmp / "fake-process"
        directory.mkdir()
        docker = FakeDocker(directory)
        limits, _ = sandbox.load_policy(self.short_policy())
        probe = fleet_validate.Probe(docker, json.loads(self.versions.read_text()),
                                     json.loads(FIXTURES.read_text()), limits, limits,
                                     self.tmp / "evidence-process")
        probe.image_env = ENV
        session, fake = probe.begin("blocked", "marker", limits)
        probe.stop(session.writer)
        session.quiesced(probe.observe(session))
        pid_file = self.tmp / "grandchild"
        script = ("import subprocess,sys,time;"
                  "c=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']);"
                  "open(sys.argv[1],'w').write(str(c.pid));"
                  "sys.stdout.buffer.write(b'AGENTPLANE-EXPORT 1\\n{\"pa');"
                  "sys.stdout.flush();time.sleep(60)")
        channel = fleet_validate.Attached(subprocess.Popen(
            [sys.executable, "-I", "-c", script, str(pid_file)], stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, start_new_session=True), 60)  # the lease stays longer
        self.addCleanup(channel.close)
        started = time.monotonic()
        with self.assertRaisesRegex(exporter.ExportError, "capture time limit"):
            probe.capture(session, channel)
        self.assertLess(time.monotonic() - started, 20)
        channel.close()
        self.assertIsNotNone(channel.process.returncode)
        grandchild = int(pid_file.read_text())
        end = time.monotonic() + 10
        while time.monotonic() < end:
            if subprocess.run(["ps", "-o", "stat=", "-p", str(grandchild)],
                              capture_output=True, text=True).stdout.strip()[:1] in ("", "Z"):
                break
        else:
            self.fail("the client's child survived")
        with self.assertRaises(sandbox.Unavailable):
            session.result()
        self.assertEqual(session.admission.held(), [session.execution_id])


def verb_of(args):
    return f"volume-{args[1]}" if args[0] == "volume" else args[0]


class Persisted(FakeDocker):
    """A fake daemon whose state outlives the process that talks to it, and
    that signals that process at one chosen boundary."""

    SAVED = ("volumes", "containers", "counter", "history")

    def __init__(self, spec):
        super().__init__(spec["directory"], **spec.get("faults", {}))
        self.state = Path(spec["directory"]) / "state.pickle"
        at = spec.get("at") or []
        self.points = at if at and isinstance(at[0], list) else [at] if at else []
        self.history, self.seen = [], {}
        if self.state.exists():
            for name, value in pickle.loads(self.state.read_bytes()).items():
                setattr(self, name, value)

    def save(self):
        self.state.write_bytes(pickle.dumps({n: getattr(self, n) for n in self.SAVED}))

    def boundary(self, verb, when):
        for index, (wanted, moment, nth, number) in enumerate(self.points):
            if (wanted, moment) != (verb, when):
                continue
            self.seen[index] = self.seen.get(index, 0) + 1
            if self.seen[index] == nth:
                self.save()
                os.kill(os.getpid(), getattr(signal, number))

    def call(self, args, timeout=60):
        self.boundary(verb_of(args), "before")
        self.history.append(verb_of(args))
        reply = super().call(args, timeout)
        self.save()
        self.boundary(verb_of(args), "after")
        return reply

    def attach(self, identity, seconds):
        channel = super().attach(identity, seconds)
        send = channel.send

        def signalled(data):
            self.boundary("capture", "before")
            send(data)
            self.save()
            self.boundary("capture", "after")

        channel.send = signalled
        return channel


def drive(text):
    """Entry point of the subprocess: run the probe or recovery against a
    persisted fake."""
    spec = json.loads(text)
    fleet_validate.time.sleep = lambda seconds: None
    injected = {"policy_file": Path(spec["policy"])} if spec["policy"] else {}
    sys.exit(fleet_validate.main(spec["argv"], lambda: Persisted(spec), **injected))


class ProcessBase(Base):
    """Runs the probe and recovery as real processes over a persisted fake."""

    def command(self, name, at=None, faults=None, policy=None, recover=False):
        directory = self.tmp / f"fake-{name}"
        directory.mkdir(exist_ok=True)
        argv = ["export-probe-recover" if recover else "export-probe", "--ack-owner-docker",
                "--evidence", str(self.tmp / f"evidence-{name}")]
        if not recover:
            argv += ["--fixtures", str(FIXTURES), "--versions", str(self.versions)]
        spec = {"directory": str(directory), "argv": argv, "at": at, "faults": faults or {},
                "policy": None if recover else str(policy or self.policy)}
        code = ("import sys;sys.path[:0]=sys.argv[1:3];import test_fleet_validation as t;"
                "t.drive(sys.argv[3])")
        return [sys.executable, "-I", "-c", code, str(SCRIPTS), str(SCRIPTS / "tests"),
                json.dumps(spec)]

    def process(self, name, **kwargs):
        return subprocess.run(self.command(name, **kwargs), capture_output=True,
                              text=True, timeout=120)

    def daemon(self, name):
        return pickle.loads((self.tmp / f"fake-{name}/state.pickle").read_bytes())

    def plant_bystander(self, name):
        """Someone else's container and volume, present before the run."""
        directory = self.tmp / f"fake-{name}"
        directory.mkdir()
        path = directory / "theirs"
        path.mkdir()
        (directory / "state.pickle").write_bytes(pickle.dumps({
            "volumes": {"theirs": {"path": path, "options": {}, "labels": {}}},
            "containers": {"other": {"name": "agentplane-probe-theirs", "kind": "writer",
                                     "volume": "theirs", "labels": {}, "running": True}},
            "counter": 100, "history": []}))

    def assert_only_the_bystander_is_left(self, name, also=()):
        state = self.daemon(name)
        self.assertEqual(sorted(state["volumes"]), sorted(["theirs", *also]))
        self.assertEqual(list(state["containers"]), ["other"])
        self.assertTrue(state["containers"]["other"]["running"])

    def result(self, name):
        return json.loads((self.tmp / f"evidence-{name}/result.json").read_text())


class InterruptionTests(ProcessBase):
    # Each boundary of the first probe case; the first occurrence of a create or
    # start belongs to the probe's own bystander fixture.
    BOUNDARIES = (("volume-create", 2), ("create", 2), ("start", 2), ("capture", 1),
                  ("kill", 2), ("rm", 1), ("volume-rm", 1))

    def test_a_termination_signal_at_any_boundary_cleans_up_and_reports(self):
        for number in ("SIGINT", "SIGTERM"):
            for verb, nth in self.BOUNDARIES:
                for when in ("before", "after"):
                    name = f"{number}-{verb}-{when}"
                    with self.subTest(name):
                        self.plant_bystander(name)
                        run = self.process(name, at=[verb, when, nth, number])
                        self.assertEqual(run.returncode, 1, run.stderr)
                        result = self.result(name)
                        self.assertFalse(result["passed"])
                        self.assertIn(f"interrupted by {number}", result["error"])
                        self.assertEqual(result["retained"], {}, run.stdout)
                        self.assert_only_the_bystander_is_left(name)
                        self.assertEqual(fleet_validate.journaled(
                            self.tmp / f"evidence-{name}"), {})

    def test_further_signals_do_not_interrupt_cleanup(self):
        cases = {  # the first signal starts cleanup; the others land inside it
            "after-interrupt": {"at": [["capture", "before", 1, "SIGTERM"],
                                       ["rm", "after", 1, "SIGINT"],
                                       ["volume-rm", "before", 1, "SIGTERM"]]},
            # Attestation fails, so every removal is cleanup; the first signal is here.
            "first-in-cleanup": {"at": ["rm", "after", 1, "SIGINT"],
                                 "faults": {"network": "bridge"}},
        }
        for name, kwargs in cases.items():
            with self.subTest(name):
                self.plant_bystander(name)
                run = self.process(name, **kwargs)
                self.assertEqual(run.returncode, 1, run.stderr)
                result = self.result(name)
                self.assertIn("interrupted by SIG", result["error"])
                self.assertEqual(result["retained"], {})
                self.assert_only_the_bystander_is_left(name)

    def test_an_outside_signal_ends_a_probe_blocked_on_the_stream(self):
        policy = json.loads(self.policy.read_text())
        policy["limits"]["capture_seconds"] = 600
        path = self.write("long.json", policy)
        self.plant_bystander("blocked")
        process = subprocess.Popen(
            self.command("blocked", faults={"stall": "header"}, policy=path),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: process.poll() is None and process.kill())
        journal = self.tmp / "evidence-blocked/journal.jsonl"
        end = time.monotonic() + 60
        while not (journal.exists() and journal.read_text().count('"writer_quiesced"')):
            self.assertLess(time.monotonic(), end, "the probe never reached capture")
        with self.assertRaises(subprocess.TimeoutExpired):
            process.wait(timeout=1)  # blocked on the response
        process.send_signal(signal.SIGTERM)
        _, stderr = process.communicate(timeout=30)
        self.assertEqual(process.returncode, 1, stderr)
        self.assertIn("interrupted by SIGTERM", self.result("blocked")["error"])
        self.assert_only_the_bystander_is_left("blocked")

    def test_a_killed_probe_is_recovered_by_recorded_identity(self):
        for verb, nth in self.BOUNDARIES:
            for when in ("before", "after"):
                name = f"kill-{verb}-{when}"
                with self.subTest(name):
                    self.plant_bystander(name)
                    run = self.process(name, at=[verb, when, nth, "SIGKILL"])
                    self.assertEqual(run.returncode, -signal.SIGKILL, run.stderr)
                    self.assertFalse((self.tmp / f"evidence-{name}/result.json").exists())
                    # Asked for but never made: it could still appear, so it stays reported.
                    unanswered = when == "before" and verb in ("create", "volume-create")
                    first = self.process(name, recover=True)
                    self.assertEqual(first.returncode, 1 if unanswered else 0,
                                     first.stdout + first.stderr)
                    left = fleet_validate.journaled(self.tmp / f"evidence-{name}")
                    self.assertEqual(len(left), 1 if unanswered else 0)
                    self.assert_only_the_bystander_is_left(name)
                    removals = lambda: [v for v in self.daemon(name)["history"]
                                        if v in ("rm", "volume-rm")]
                    done = removals()
                    second = self.process(name, recover=True)
                    self.assertEqual((second.returncode, removals()),
                                     (first.returncode, done), second.stderr)

    def test_a_kill_late_in_the_run_is_still_recovered(self):
        """Names must stay unique after removals, or the journal is ambiguous."""
        for verb, nth in (("create", 6), ("start", 12), ("capture", 3)):
            name = f"late-{verb}"
            with self.subTest(name):
                self.plant_bystander(name)
                run = self.process(name, at=[verb, "after", nth, "SIGKILL"])
                self.assertEqual(run.returncode, -signal.SIGKILL, run.stderr)
                journal = (self.tmp / f"evidence-{name}/journal.jsonl").read_text()
                made = [r["name"] for r in map(json.loads, journal.splitlines())
                        if r.get("creating") in ("writer", "collector")]
                self.assertEqual(len(made), len(set(made)))
                run = self.process(name, recover=True)
                self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
                self.assert_only_the_bystander_is_left(name)

    def test_recovery_interrupted_or_killed_can_be_run_again(self):
        for number, code in (("SIGTERM", 0), ("SIGKILL", -signal.SIGKILL)):
            for verb in ("rm", "volume-rm"):
                name = f"again-{number}-{verb}"
                with self.subTest(name):
                    self.plant_bystander(name)
                    self.process(name, at=["capture", "before", 1, "SIGKILL"])
                    run = self.process(name, recover=True, at=[verb, "after", 1, number])
                    self.assertEqual(run.returncode, code, run.stderr)
                    final = self.process(name, recover=True)
                    self.assertEqual(final.returncode, 0, final.stderr)
                    self.assert_only_the_bystander_is_left(name)

    def killed(self, name):
        self.plant_bystander(name)
        self.process(name, at=["capture", "before", 1, "SIGKILL"])
        return self.tmp / f"evidence-{name}"

    def test_recovery_never_removes_what_it_cannot_prove_is_its_own(self):
        changes = {
            "other labels": lambda c: c["labels"].update({"agentplane.fleet.execution": "x"}),
            "other kind of label": lambda c: c["labels"].update({"agentplane.fleet": "x"}),
            "another id": None,
        }
        for label, change in changes.items():
            name = label.replace(" ", "-")
            with self.subTest(label):
                self.killed(name)
                state = self.daemon(name)
                key, target = next((k, c) for k, c in state["containers"].items()
                                   if k != "other" and c["labels"]["agentplane.fleet"] == "export")
                if change:
                    change(target)
                else:  # the same name and labels on a different container
                    del state["containers"][key]
                    state["containers"]["idX"] = target
                    key = "idX"
                (self.tmp / f"fake-{name}/state.pickle").write_bytes(pickle.dumps(state))
                run = self.process(name, recover=True)
                self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
                self.assertIn(key, self.daemon(name)["containers"])
                self.assertIn(target["name"], run.stdout)

    def test_an_unreadable_daemon_keeps_everything(self):
        self.killed("down")
        before = sorted(self.daemon("down")["containers"])
        run = self.process("down", recover=True, faults={"down_after_context": True})
        self.assertEqual(run.returncode, 1, run.stderr)
        self.assertEqual(sorted(self.daemon("down")["containers"]), before)

    def test_recovery_refuses_before_docker_when_it_cannot_be_trusted(self):
        evidence = self.killed("refuse")
        journal = evidence / "journal.jsonl"
        original = journal.read_text()
        calls = len(self.daemon("refuse")["history"])
        creating = next(l for l in original.splitlines() if '"creating"' in l)
        for label, text in (("duplicate", original + creating + "\n"),
                            ("garbage", original + "nonsense\n"),
                            ("foreign name", original + json.dumps({
                                "creating": "volume", "name": "theirs", "label": "export",
                                "execution": "a" * 12 + "-x"}) + "\n")):
            journal.write_text(text)
            with self.subTest(label):
                run = self.process("refuse", recover=True)
                self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
        journal.write_text(original + '{"removed": ')  # a torn last line is ignored
        self.assertTrue(fleet_validate.journaled(evidence))
        journal.write_text(original)
        with open(evidence / "probe.lock", "a") as held:
            fcntl.flock(held, fcntl.LOCK_EX)
            run = self.process("refuse", recover=True)
            self.assertIn("still active", run.stderr)
        command = self.command("refuse", recover=True)
        spec = json.loads(command[-1])
        spec["argv"].remove("--ack-owner-docker")
        run = subprocess.run(command[:-1] + [json.dumps(spec)], capture_output=True,
                             text=True, timeout=60)
        self.assertEqual(run.returncode, 2, run.stderr)
        self.assertEqual(len(self.daemon("refuse")["history"]), calls)


class ReconciliationTests(ProcessBase):
    """Review r8: what the journal says was removed is not proof of absence."""

    def killed_at(self, name, verb="capture", nth=1):
        self.plant_bystander(name)
        when = "after" if verb.endswith("create") else "before"
        self.process(name, at=[verb, when, nth, "SIGKILL"])
        return self.tmp / f"evidence-{name}" / "journal.jsonl"

    def lines(self, journal):
        return [json.loads(line) for line in journal.read_text().splitlines()]

    def append(self, journal, *records):
        with open(journal, "a") as out:
            for record in records:
                out.write((record if isinstance(record, str) else json.dumps(record)) + "\n")

    def resources(self, name):
        """The run's resources the fake daemon holds, containers then volumes."""
        state = self.daemon(name)
        return ([c["name"] for k, c in state["containers"].items() if k != "other"],
                [v for v in state["volumes"] if v != "theirs"])

    def forge_removed(self, name, journal):
        containers, volumes = self.resources(name)
        self.assertTrue(containers and volumes, "nothing left to hide")
        gone = {r["removed"] for r in self.lines(journal) if "removed" in r}
        held = [n for n in containers + volumes if n not in gone]
        self.append(journal, *({"removed": n} for n in held))
        self.assertEqual(fleet_validate.journaled(journal.parent), {})  # the journal looks clean
        return containers, volumes

    def removals(self, name):
        return [v for v in self.daemon(name)["history"] if v in ("rm", "volume-rm")]

    def test_a_forged_removal_does_not_hide_a_resource(self):
        journal = self.killed_at("forged")
        self.forge_removed("forged", journal)
        run = self.process("forged", recover=True)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assert_only_the_bystander_is_left("forged")  # found and removed, not forgotten
        done = self.removals("forged")
        again = self.process("forged", recover=True)
        self.assertEqual((again.returncode, self.removals("forged")), (0, done), again.stderr)

    def test_a_forged_removal_over_a_resource_that_cannot_be_proved_stays_reported(self):
        for label, change in (("labels", "agentplane.fleet.execution"), ("id", None)):
            name = f"forged-{label}"
            with self.subTest(label):
                journal = self.killed_at(name)
                containers, _ = self.forge_removed(name, journal)
                state = self.daemon(name)
                key = next(k for k, c in state["containers"].items() if c["name"] == containers[-1])
                if change:
                    state["containers"][key]["labels"][change] = "someone-else"
                else:
                    state["containers"]["idX"] = state["containers"].pop(key)
                    key = "idX"
                (self.tmp / f"fake-{name}/state.pickle").write_bytes(pickle.dumps(state))
                for _ in range(2):
                    run = self.process(name, recover=True)
                    self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
                    self.assertIn(containers[-1], run.stdout)
                    self.assertIn(key, self.daemon(name)["containers"])

    def test_a_forged_removal_with_an_unreadable_daemon_is_not_success(self):
        journal = self.killed_at("forged-down")
        containers, volumes = self.forge_removed("forged-down", journal)
        run = self.process("forged-down", recover=True, faults={"down_after_context": True})
        self.assertEqual(run.returncode, 1, run.stdout + run.stderr)
        self.assertEqual(self.resources("forged-down"), (containers, volumes))
        for name in containers + volumes:
            self.assertIn(name, run.stdout)
        run = self.process("forged-down", recover=True)  # the daemon is back
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assert_only_the_bystander_is_left("forged-down")

    def test_removal_before_any_create_reply_is_refused(self):
        for when in ("create", "volume-create"):  # the resource exists, unanswered
            name = f"unanswered-{when}"
            with self.subTest(when):
                journal = self.killed_at(name, when, 2)
                intent = [r for r in self.lines(journal) if "creating" in r][-1]["name"]
                before = self.daemon(name)["history"]
                self.append(journal, {"removed": intent})
                run = self.process(name, recover=True)
                self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
                self.assertIn(intent, run.stderr)
                self.assertEqual(self.daemon(name)["history"], before)

    def test_impossible_and_malformed_sequences_refuse_before_docker(self):
        journal = self.killed_at("shapes")
        original = journal.read_text()
        records = self.lines(journal)
        made = [r for r in records if "created" in r and r["id"] != r["created"]]
        volume = next(r["name"] for r in records if r.get("creating") == "volume")
        first, second = made[0], made[1]
        unanswered = {"creating": "writer", "label": "export", "execution": "a" * 12 + "-x",
                      "name": "agentplane-probe-" + "a" * 12 + "-1"}
        removed = {"removed": first["created"]}
        cases = {
            "removed unknown": [{"removed": "agentplane-probe-" + "b" * 12 + "-1"}],
            "removed twice": [removed, removed],
            "created after removed": [removed, first],
            "created twice": [first],
            "created unknown": [{"created": "nothing", "id": "i1"}],
            "created after refused": [unanswered, {"refused": unanswered["name"]},
                                      {"created": unanswered["name"], "id": "i1"}],
            "refused after created": [{"refused": first["created"]}],
            "reused id": [unanswered, {"created": unanswered["name"], "id": second["id"]}],
            "volume with another id": [dict(unanswered, creating="volume", label="export",
                                            name="agentplane-export-" + "c" * 32),
                                       {"created": "agentplane-export-" + "c" * 32, "id": volume}],
            "id that is not an id": [unanswered, {"created": unanswered["name"], "id": "a b"}],
            "retained unknown": [{"retained": "nothing", "reason": "x"}],
            "unknown event": [{"vanished": first["created"]}],
            "two events": [{"removed": first["created"], "refused": first["created"]}],
            "extra field": [dict(removed, note="x")],
            "not an object": ["[]"],
            "duplicate key": ['{"removed": "a", "removed": "b"}'],
            "blank": [""],
        }
        before = self.daemon("shapes")["history"]
        for label, extra in cases.items():
            journal.write_text(original)
            self.append(journal, *extra)
            with self.subTest(label):
                run = self.process("shapes", recover=True)
                self.assertEqual(run.returncode, 2, run.stdout + run.stderr)
                self.assertIn("refused:", run.stderr)
        self.assertEqual(self.daemon("shapes")["history"], before)

    def test_recovery_after_a_torn_line_can_be_repeated(self):
        journal = self.killed_at("torn")
        torn = '{"creating": "writer", "name": "agentplane-probe-theirs'
        with open(journal, "a") as out:
            out.write(torn)
        for attempt in range(2):
            run = self.process("torn", recover=True)
            self.assertEqual(run.returncode, 0, f"{attempt}: {run.stdout}{run.stderr}")
        self.assert_only_the_bystander_is_left("torn")  # nothing guessed from the fragment
        self.assertIn(torn, (journal.parent / "journal.torn").read_text())

    def test_a_completed_run_reconciles_every_intent_and_removes_nothing(self):
        self.plant_bystander("complete")
        run = self.process("complete")
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        start, done = len(self.daemon("complete")["history"]), self.removals("complete")
        run = self.process("complete", recover=True)
        self.assertEqual((run.returncode, self.removals("complete")), (0, done), run.stderr)
        journal = self.tmp / "evidence-complete/journal.jsonl"
        intents = [r for r in self.lines(journal) if "creating" in r]
        inspected = [v for v in self.daemon("complete")["history"][start:]
                     if v in ("inspect", "volume-inspect")]
        self.assertEqual(len(inspected), len(intents))


if __name__ == "__main__":
    unittest.main()
