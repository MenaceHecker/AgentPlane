#!/usr/bin/env python3
"""Owner-gated Docker feasibility probe of the Revision 3 volume export.

`export-probe` is the only mode. It refuses, before it looks for Docker, unless
the owner acknowledges it, the limits are owner approved and the image and
runtime versions are pinned. It never pulls, builds, prunes or force-removes,
uses no CLI, credential or provider, and removes only what it created.
Passing it validates these primitives on the recorded versions, nothing else.
It does not enable the fleet.
"""

import argparse
import contextlib
import hashlib
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "lib"))
sys.path.insert(0, str(ROOT / "fleet"))
import exporter  # noqa: E402
import fleet_sandbox as sandbox  # noqa: E402
import fleet_state  # noqa: E402

CONTEXT = "desktop-linux"
SOURCES = ("fleet_validate.py", "lib/fleet_sandbox.py", "fleet/exporter.py",
           "fleet/entrypoint.py", "fleet/Dockerfile", "fleet/runtime-policy.json")
OUTPUT_BYTES = 1 << 20
CALL_SECONDS = 60


class Refused(Exception):
    """A precondition is missing; no runtime resource was touched."""


class Failed(Exception):
    """A probe expectation did not hold."""


class Docker:
    """The local Desktop CLI. Tests replace this object."""

    def __init__(self):
        self.base = ["docker", "--context", CONTEXT]
        self.env = {key: os.environ[key] for key in ("PATH", "HOME") if key in os.environ}

    def call(self, args, timeout=CALL_SECONDS):
        done = subprocess.run(self.base + args, env=self.env, capture_output=True,
                              timeout=timeout)
        return done.returncode, done.stdout[:OUTPUT_BYTES], done.stderr[:2000]

    def attach(self, container, seconds):
        return Attached(subprocess.Popen(self.base + ["start", "-a", "-i", container],
                                         env=self.env, stdin=subprocess.PIPE,
                                         stdout=subprocess.PIPE,
                                         stderr=subprocess.DEVNULL,
                                         start_new_session=True), seconds)


class Attached:
    """The collector's channel. `abort` ends the client, unblocking any read or
    write; the lease timer is only the outer bound."""

    def __init__(self, process, seconds):
        self.process = process
        self.timer = threading.Timer(seconds, self.abort)
        self.timer.daemon = True
        self.timer.start()
        self.stream = process.stdout

    def abort(self):
        if self.process.returncode is None:  # unreaped, so the group is still ours
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        self.process.kill()

    def send(self, data):
        self.process.stdin.write(data)
        self.process.stdin.flush()

    def close(self):
        self.timer.cancel()
        self.abort()
        self.process.wait()
        for pipe in (self.process.stdin, self.process.stdout):
            try:
                pipe.close()
            except OSError:
                pass


class Expiry:
    """One deadline for a whole capture. When it passes, the channel is aborted
    so that nothing blocked on it can outlast it."""

    def __init__(self, seconds, abort):
        self.end = time.monotonic() + seconds
        self.timer = threading.Timer(seconds, abort)
        self.timer.daemon = True
        self.timer.start()

    def remaining(self):
        return self.end - time.monotonic()

    def expired(self):
        return self.remaining() <= 0

    def check(self):
        if self.expired():
            raise exporter.ExportError("capture time limit reached")


def preconditions(arguments):
    """Everything that can be checked without any runtime."""
    if not arguments.ack_owner_docker:
        raise Refused("export-probe runs Docker: the owner must pass --ack-owner-docker")
    try:
        versions = json.loads(Path(arguments.versions).read_text())
        fixtures = json.loads(Path(arguments.fixtures).read_text())
        limits, approved = sandbox.load_policy(arguments.policy)
        small = sandbox.parse_limits({**limits, **fixtures["small_limits"]})
    except (OSError, ValueError, KeyError, TypeError, sandbox.Unavailable) as error:
        raise Refused(f"unusable input: {error}")
    if not approved:
        raise Refused("runtime-policy.json is a proposal: the owner has not approved its limits")
    missing = [key for key in ("collector_image", "docker_desktop", "docker_engine")
               if not versions.get(key)]
    if missing:
        raise Refused(f"versions.json does not pin {missing}")
    if not str(versions["collector_image"]).startswith("sha256:"):
        raise Refused("collector_image must be an immutable sha256 image id")
    if Path(arguments.evidence).exists():
        raise Refused("the evidence directory exists; evidence is never overwritten")
    return versions, fixtures, limits, small


class Probe:
    def __init__(self, docker, versions, fixtures, limits, small, evidence):
        self.docker, self.versions, self.fixtures = docker, versions, fixtures
        self.limits, self.small = limits, small
        self.evidence = Path(evidence)
        self.evidence.mkdir(parents=True)
        self.store = fleet_state.Store(self.evidence / "state")
        self.run = os.urandom(6).hex()
        self.owned = {}       # name -> {"kind", "id", "execution"}
        self.checks = []
        self.image_env = None
        self.expiry = None  # set while a capture is bounded

    # --- evidence and primitive calls --------------------------------------

    def log(self, name, record):
        home = os.environ.get("HOME") or "\0"
        line = json.dumps(record, sort_keys=True).replace(home, "~")
        with open(self.evidence / name, "a") as out:
            out.write(line + "\n")

    def call(self, *args, timeout=CALL_SECONDS):
        shown = [f"<{hashlib.sha256(a.encode()).hexdigest()[:12]}>" if "\n" in a else a
                 for a in args]
        if self.expiry:
            self.expiry.check()
            timeout = min(timeout, self.expiry.remaining())
        code, out, err = self.docker.call(list(args), timeout)
        self.log("commands.jsonl", {"args": shown, "exit": code,
                                    "stderr": err.decode(errors="replace")[:500]})
        return code, out.decode(errors="replace")

    def output(self, *args, **kwargs):
        code, out = self.call(*args, **kwargs)
        if code:
            raise Failed(f"docker {args[0]} {args[1] if len(args) > 1 else ''} failed")
        return out.strip()

    def inspect(self, *args):
        return json.loads(self.output(*args))[0]

    def check(self, name, passed, observed="", simulated=False):
        self.checks.append({"check": name, "passed": bool(passed),
                            "observed": str(observed)[:500], "simulated": simulated})

    def refused(self, name, action, simulated=False):
        """The action must be refused."""
        try:
            action()
        except (sandbox.Unavailable, exporter.ExportError) as error:
            self.check(name, True, error, simulated)
        else:
            self.check(name, False, "it succeeded", simulated)

    # --- the runtime -------------------------------------------------------

    def runtime(self):
        context = json.loads(self.output("context", "inspect", CONTEXT))[0]
        host = context["Endpoints"]["docker"]["Host"]
        if not host.startswith("unix://"):
            raise Refused("the Docker context is not a local socket")
        version = json.loads(self.output("version", "--format", "{{json .}}"))
        server = version["Server"]
        observed = {"desktop": server["Platform"]["Name"], "engine": server["Version"],
                    "os": server["Os"], "arch": server["Arch"]}
        if (observed["os"], observed["arch"]) != ("linux", "arm64") \
                or observed["engine"] != self.versions["docker_engine"] \
                or self.versions["docker_desktop"] not in observed["desktop"]:
            raise Refused(f"unrecognized runtime {observed}")
        image = self.inspect("image", "inspect", self.versions["collector_image"])
        if image["Id"] != self.versions["collector_image"] or image["Architecture"] != "arm64":
            raise Refused("the pinned arm64 collector image is not present")
        self.image_env = image["Config"].get("Env") or []
        return observed

    def volume(self, name, spec, execution):
        self.owned[name] = {"kind": "volume", "id": name, "execution": execution}
        self.log("journal.jsonl", {"creating": "volume", "name": name})
        args = ["volume", "create", "--driver", spec["driver"]]
        for key, value in spec["options"].items():
            args += ["--opt", f"{key}={value}"]
        for key, value in spec["labels"].items():
            args += ["--label", f"{key}={value}"]
        self.output(*args, name)

    def volume_effective(self, name):
        found = self.inspect("volume", "inspect", name)
        return {"name": found["Name"], "driver": found["Driver"],
                "options": found["Options"], "labels": found["Labels"]}

    def container(self, kind, execution, volume, limits, command=(), label="export"):
        name = f"agentplane-probe-{self.run}-{len(self.owned)}"
        self.owned[name] = {"kind": "container", "id": None, "execution": execution}
        self.log("journal.jsonl", {"creating": kind, "name": name})
        readonly = "" if kind == "writer" else ",readonly"
        args = ["create", "--pull", "never", "--name", name,
                "--label", f"{sandbox.LABEL}={label}",
                "--label", f"{sandbox.LABEL}.execution={execution}",
                "--network", "none", "--read-only", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges", "--ipc", "none",
                "--user", sandbox.USER, "--restart", "no",
                "--memory", str(limits[f"{kind}_memory_bytes"]),
                "--memory-swap", str(limits[f"{kind}_memory_bytes"]),
                "--cpus", str(limits[f"{kind}_cpus"]),
                "--pids-limit", str(limits[f"{kind}_pids"]),
                "--mount", f"type=volume,src={volume},dst={sandbox.DATA},volume-nocopy{readonly}"]
        if kind == "writer":
            args += ["--entrypoint", "/usr/local/bin/python3", self.versions["collector_image"],
                     "-I", "-c", *command]
        else:
            args += ["-i", self.versions["collector_image"], str(limits["lease_seconds"])]
        identity = self.output(*args)
        self.owned[name]["id"] = identity
        self.log("journal.jsonl", {"created": kind, "name": name, "id": identity})
        return identity

    def effective(self, identity):
        found = self.inspect("inspect", identity)
        host = found["HostConfig"]
        nocopy = {m["Target"]: bool((m.get("VolumeOptions") or {}).get("NoCopy"))
                  for m in host.get("Mounts") or ()}
        if (found["Config"].get("Env") or []) != self.image_env:
            raise sandbox.Unavailable("the environment differs from the image's")
        return {
            "image": found["Image"], "user": found["Config"]["User"],
            "network": host["NetworkMode"], "read_only_root": host["ReadonlyRootfs"],
            "privileged": host["Privileged"],
            "capabilities_added": tuple(host.get("CapAdd") or ()),
            "capabilities_dropped": tuple(host.get("CapDrop") or ()),
            "security_options": tuple(host.get("SecurityOpt") or ()),
            "pid_mode": host["PidMode"], "ipc_mode": host["IpcMode"],
            "devices": tuple(host.get("Devices") or ()),
            "binds": tuple(host.get("Binds") or ()),
            "tmpfs": tuple(host.get("Tmpfs") or ()),
            "ports": tuple(host.get("PortBindings") or ()),
            "restart": host["RestartPolicy"]["Name"], "memory": host["Memory"],
            "memory_swap": host["MemorySwap"], "nano_cpus": host["NanoCpus"],
            "pids": host["PidsLimit"],
            "mounts": tuple((m["Type"], m.get("Name"), m["Destination"], m["RW"],
                             nocopy.get(m["Destination"], False)) for m in found["Mounts"]),
        }

    def state(self, kind, identity):
        found = self.inspect("inspect", identity)
        state = found["State"]
        return {kind: found["Id"], "status": state["Status"], "running": state["Running"],
                "paused": state["Paused"], "restarting": state["Restarting"],
                "pid": state["Pid"], "exec_sessions": len(found.get("ExecIDs") or ()),
                "restart": found["HostConfig"]["RestartPolicy"]["Name"]}

    def users(self, volume):
        return self.output("ps", "-a", "--no-trunc", "--filter", f"volume={volume}",
                           "--format", "{{.ID}}").split()

    def observe(self, session):
        return {"writer": self.state("writer", session.writer),
                "collector": self.state("collector", session.collector),
                "volume_users": self.users(session.volume["name"])}

    def stop(self, identity):
        self.call("kill", identity)  # fails harmlessly if already stopped
        self.call("wait", identity)

    def report(self, identity, seconds=CALL_SECONDS):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            for line in self.output("logs", "--tail", "5", identity).splitlines():
                if line.startswith("REPORT "):
                    return json.loads(line[7:])
            if not self.state("writer", identity)["running"]:
                break
            time.sleep(0.2)
        raise Failed("the writer gave no report")

    # --- one execution -----------------------------------------------------

    def begin(self, label, writer, limits, argument=""):
        """Volume, both containers attested, collector mounted, then the writer."""
        execution = f"{self.run}-{label}"
        session = sandbox.ExportSession(
            execution, limits, sandbox.Admission(self.store, limits),
            lambda record: self.log("journal.jsonl", record))
        spec = session.allocate()
        self.volume(spec["name"], spec, execution)
        command = ("\n".join(self.fixtures["writers"][writer]), argument or writer)
        identity = self.container("writer", execution, spec["name"], limits, command)
        collector = self.container("collector", execution, spec["name"], limits)
        session.created(writer=identity, collector=collector)
        effective = {"volume": self.volume_effective(spec["name"]),
                     "writer": self.effective(identity),
                     "collector": self.effective(collector),
                     "users": self.users(spec["name"])}
        self.log("effective.jsonl", {"execution": execution, **effective})
        session.attest(self.versions["collector_image"], *effective.values())
        channel = self.docker.attach(collector, limits["lease_seconds"])
        try:
            end = time.monotonic() + CALL_SECONDS
            while not self.state("collector", collector)["running"]:
                if time.monotonic() > end:
                    raise Failed("the collector did not start")
                time.sleep(0.2)
            self.output("start", identity)
        except BaseException:
            channel.close()
            raise
        return session, channel

    @contextlib.contextmanager
    def bounded(self, seconds, channel):
        """Everything inside ends within `seconds` or fails for that reason."""
        expiry = self.expiry = Expiry(seconds, channel.abort)
        try:
            yield
            expiry.check()
        except Exception as error:
            if expiry.expired():
                raise exporter.ExportError("capture time limit reached") from error
            raise
        finally:
            expiry.timer.cancel()
            self.expiry = None

    def capture(self, session, channel):
        def read():
            limits = session.limits
            channel.send(json.dumps({"command": "export", "limits": limits}).encode() + b"\n")
            return exporter.parse(channel.stream, limits, expired=self.expiry.expired)

        try:
            with self.bounded(session.limits["capture_seconds"], channel):
                session.capture(read, lambda: self.observe(session))
        except BaseException as error:
            session.fail(f"capture: {error}")  # also when the deadline passed last
            raise
        return session

    def finish(self, session, channel):
        """Terminate the whole domain, remove it, and only then take the result."""
        self.stop(session.writer)
        self.stop(session.collector)
        try:
            if session.phase == "snapshot_ready":
                with self.bounded(session.limits["capture_seconds"], channel):
                    exporter.end_of_stream(channel.stream)
        except exporter.ExportError as error:
            session.fail(str(error))
        finally:
            channel.close()
        state = {"writer": self.state("writer", session.writer),
                 "collector": self.state("collector", session.collector)}
        session.emptied(state)
        absent = self.remove([n for n, r in self.owned.items()
                              if r["execution"] == session.execution_id])
        session.disposed({key: "absent" if absent else "unknown"
                          for key in ("volume", "writer", "collector")})

    def remove(self, names):
        """Remove owned resources by id. Anything doubtful is kept and reported."""
        clean = True
        order = sorted(names, key=lambda n: self.owned[n]["kind"] == "volume")
        for name in order:
            record = self.owned[name]
            volume = record["kind"] == "volume"
            code, out = self.call(*(["volume"] if volume else []), "inspect",
                                  record["id"] or name)
            if code:
                code, out = self.call(*(["volume", "ls", "-q"] if volume
                                        else ["ps", "-a", "-q"]), "--filter", f"name={name}")
                if not code and not out.strip():
                    del self.owned[name]  # listed successfully and absent
                else:
                    clean = False
                continue
            found = json.loads(out)[0]
            labels = found["Labels"] if volume else found["Config"]["Labels"]
            if (labels or {}).get(f"{sandbox.LABEL}.execution") != record["execution"]:
                clean = False  # not provably ours: never touched
                continue
            if not volume:
                record["id"] = found["Id"]  # recovers a lost create reply
                if found["State"]["Running"]:
                    self.stop(found["Id"])
            code, _ = self.call(*(["volume", "rm"] if volume else ["rm"]), record["id"])
            if code:
                clean = False
            else:
                del self.owned[name]
        return clean

    # --- the cases ---------------------------------------------------------

    def snapshot_case(self):
        session, channel = self.begin("snapshot", "snapshot", self.limits)
        report = self.report(session.writer)
        for key in ("root_read_only", "loopback_only", "no_network", "no_host_paths"):
            self.check(f"writer {key}", report.get(key) is True, report.get(key))
        self.refused("no capture while the writer lives",
                     lambda: session.quiesced(self.observe(session)))
        code, _ = self.call("exec", session.collector, "/usr/local/bin/python3", "-I", "-c",
                            "open('/data/denied','w')")
        self.check("collector write denied", code != 0, code)
        for source in ("exporter.py", "entrypoint.py"):
            digest = self.output("exec", session.collector, "/usr/local/bin/python3", "-I",
                                 "-c", "import hashlib;print(hashlib.sha256(open("
                                 f"'/opt/fleet/{source}','rb').read()).hexdigest())")
            wanted = hashlib.sha256((ROOT / "fleet" / source).read_bytes()).hexdigest()
            self.check(f"image {source} matches source", digest == wanted, digest)
        self.stop(session.writer)
        session.quiesced(self.observe(session))
        self.capture(session, channel)
        self.finish(session, channel)
        files = session.result()["files"]
        for name, text in self.fixtures["expected_files"].items():
            entry = files.get(name.encode())
            self.check(f"snapshot holds {name}", entry and entry[1] == text.encode())
        self.check("setsid child's writes are in the stable snapshot",
                   b"scratch/heartbeat" in files)

    def exhaustion_case(self, kind):
        session, channel = self.begin(kind, kind, self.small)
        report = self.report(session.writer)
        within = (report.get("bytes", 0) <= self.small["size_bytes"] if kind == "size"
                  else report.get("files", 0) < self.small["inode_limit"])
        self.check(f"tmpfs {kind} limit enforced", report.get("errno") == 28 and within, report)
        session.fail("exhaustion probe: no snapshot wanted")
        self.finish(session, channel)

    def isolation_case(self):
        first = self.begin("first", "marker", self.limits, "first")
        second = self.begin("second", "marker", self.limits, "second")
        for label, (session, channel) in (("first", first), ("second", second)):
            report = self.report(session.writer)
            self.check(f"{label} volume is private", report.get("others") == [], report)
            self.stop(session.writer)
            session.quiesced(self.observe(session))
            self.capture(session, channel)
            self.finish(session, channel)
            files = sorted(session.result()["files"])
            self.check(f"{label} export has only its own data",
                       files == [f"marker-{label}".encode()], files)

    def fault_cases(self):
        # Collector dies between quiescence and capture.
        session, channel = self.begin("dead-collector", "marker", self.limits)
        self.report(session.writer)
        self.stop(session.writer)
        session.quiesced(self.observe(session))
        self.stop(session.collector)
        self.refused("capture after collector death", lambda: self.capture(session, channel),
                     simulated=True)
        self.finish(session, channel)
        # The controller dies: a new one has only the journal.
        session, channel = self.begin("dead-controller", "marker", self.limits)
        self.report(session.writer)
        channel.close()
        resumed = sandbox.ExportSession.resume(
            session.record(), self.limits, session.admission,
            lambda record: self.log("journal.jsonl", record))
        self.finish(resumed, channel)
        self.refused("resumed controller publishes nothing", resumed.result, simulated=True)
        # A lost create reply is reconciled by the owned name and label.
        session, channel = self.begin("lost-reply", "marker", self.limits)
        for record in self.owned.values():
            if record["execution"] == session.execution_id and record["kind"] == "container":
                record["id"] = None
        session.fail("simulated lost reply")
        self.finish(session, channel)
        self.check("lost create reply reconciled", session.phase == "disposed", session.phase, True)
        # An unknown state keeps resources and reservations.
        session, channel = self.begin("unknown", "marker", self.limits)
        self.refused("unknown state is not terminated",
                     lambda: session.emptied({"writer": None, "collector": None}), True)
        self.check("unknown state keeps its reservation",
                   session.execution_id in session.admission.held(), "", True)
        session.fail("simulated daemon failure")
        self.finish(session, channel)

    def lease_and_lifetime_cases(self):
        short = {**self.limits, "lease_seconds": self.fixtures["short_lease_seconds"]}
        session, channel = self.begin("lease", "marker", short)
        self.report(session.writer)
        end = time.monotonic() + short["lease_seconds"] + CALL_SECONDS
        while self.state("collector", session.collector)["running"] and time.monotonic() < end:
            time.sleep(0.5)
        self.check("an idle collector ends with its lease",
                   not self.state("collector", session.collector)["running"])
        session.fail("lease expired")
        self.finish(session, channel)
        # A request that never completes is ended by the same lease.
        session, channel = self.begin("stalled", "marker", short)
        self.report(session.writer)
        channel.send(b'{"command"')
        end = time.monotonic() + short["lease_seconds"] + CALL_SECONDS
        while self.state("collector", session.collector)["running"] and time.monotonic() < end:
            time.sleep(0.5)
        self.check("a stalled channel is bounded",
                   not self.state("collector", session.collector)["running"])
        session.fail("stalled channel")
        self.finish(session, channel)
        # With no running user the tmpfs contents go: why the collector mounts first.
        execution = f"{self.run}-lifetime"
        spec = sandbox.volume_spec(execution, self.limits)
        self.volume(spec["name"], spec, execution)
        write = self.container("writer", execution, spec["name"], self.limits,
                               ("open('/data/left','w').write('x')",))
        self.output("start", "-a", write)
        read = self.container("writer", execution, spec["name"], self.limits,
                              ("import os;print(len(os.listdir('/data')))",))
        left = self.output("start", "-a", read)
        self.check("tmpfs contents are dropped with the last user", left == "0", left)
        names = [n for n, r in self.owned.items() if r["execution"] == execution]
        self.check("lifetime fixtures removed", self.remove(names))

    def bystander(self):
        """A resource no case may touch, identified before and after."""
        execution = f"{self.run}-bystander"
        spec = sandbox.volume_spec(execution, self.limits)
        self.volume(spec["name"], spec, execution)
        identity = self.container("writer", execution, spec["name"], self.limits,
                                  ("import time;time.sleep(3600)",), label="bystander")
        self.output("start", identity)
        return identity, self.state("writer", identity)

    def execute(self):
        result = {"run": self.run, "passed": False, "limits": self.limits,
                  "small_limits": self.small, "versions": self.versions,
                  "sources": {s: hashlib.sha256((ROOT / s).read_bytes()).hexdigest()
                              for s in SOURCES}}
        error = ""
        try:
            result["runtime"] = self.runtime()
            identity, before = self.bystander()
            self.snapshot_case()
            self.exhaustion_case("size")
            self.exhaustion_case("inodes")
            self.isolation_case()
            self.fault_cases()
            self.lease_and_lifetime_cases()
            self.check("bystander unchanged", self.state("writer", identity) == before)
        except Exception as failure:  # any surprise is a failed probe
            error = f"{type(failure).__name__}: {failure}"[:500]
        try:
            self.remove(list(self.owned))
        except Exception as failure:
            error = error or f"cleanup: {type(failure).__name__}: {failure}"[:500]
        result.update(error=error, checks=self.checks, retained=self.owned,
                      passed=not error and not self.owned and bool(self.checks)
                      and all(c["passed"] for c in self.checks))
        self.log("result.json", result)
        return result


def main(argv=None, docker=Docker):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    modes = parser.add_subparsers(dest="mode", required=True)
    probe = modes.add_parser("export-probe")
    probe.add_argument("--ack-owner-docker", action="store_true")
    for name in ("--fixtures", "--versions", "--evidence"):
        probe.add_argument(name, required=True)
    probe.add_argument("--policy", default=str(ROOT / "fleet/runtime-policy.json"))
    arguments = parser.parse_args(argv)
    try:
        versions, fixtures, limits, small = preconditions(arguments)
        result = Probe(docker(), versions, fixtures, limits, small,
                       arguments.evidence).execute()
    except Refused as refusal:
        print(f"refused: {refusal}", file=sys.stderr)
        return 2
    failed = [c["check"] for c in result["checks"] if not c["passed"]]
    print(f"export-probe: {'PASS' if result['passed'] else 'FAIL'}; "
          f"{len(result['checks'])} checks, failed {failed}, "
          f"retained {sorted(result['retained'])} {result['error']}")
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
