#!/usr/bin/env python3
"""Owner-gated Docker feasibility probe of the Revision 3 volume export.

`export-probe` refuses, before it looks for Docker, unless the owner
acknowledges it, the limits are owner approved and the image and
runtime versions are pinned. It never pulls, builds, prunes or force-removes,
uses no CLI, credential or provider, and removes only what it created.
Passing it validates these primitives on the recorded versions, nothing else.
It does not enable the fleet.

An interrupted probe cleans up before it exits. If it could not (it was killed,
or the daemon failed), `export-probe-recover --evidence DIR` checks with Docker
every resource that run's journal asked for, including those it records as
removed, removes what is provably the run's, and reports the rest. A create that
never got a reply and is not listed stays reported: it may still appear.
"""

import argparse
import contextlib
import fcntl
import hashlib
import itertools
import json
import os
import re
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
POLICY = ROOT / "fleet/runtime-policy.json"  # the command takes no other
SOURCES = ("fleet_validate.py", "lib/fleet_sandbox.py", "fleet/exporter.py",
           "fleet/entrypoint.py", "fleet/Dockerfile")
OUTPUT_BYTES = 1 << 20
CALL_SECONDS = 60
VOLUME_NAME = re.compile(r"agentplane-export-[0-9a-f]{32}")
CONTAINER_NAME = re.compile(r"agentplane-probe-([0-9a-f]{12})-[0-9]+")
EXECUTION = re.compile(r"([0-9a-f]{12})-[a-z][a-z-]*")


class Refused(Exception):
    """A precondition is missing; no runtime resource was touched."""


class Failed(Exception):
    """A probe expectation did not hold."""


class Interrupted(BaseException):
    """A termination signal. Not an Exception: no case may absorb it."""


class Signals:
    """Turn the first termination signal into Interrupted, except while a
    resource is being created or the run is already cleaning up."""

    CAUGHT = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)

    def __init__(self):
        self.received, self.depth, self.closing = None, 0, False

    def handle(self, number, frame):
        first = self.received is None
        self.received = self.received or signal.Signals(number).name
        if first:
            self.poll()

    def poll(self):
        if self.received and not self.depth and not self.closing:
            raise Interrupted(self.received)

    @contextlib.contextmanager
    def deferred(self):
        self.depth += 1
        try:
            yield
        finally:
            self.depth -= 1
        self.poll()

    @contextlib.contextmanager
    def installed(self):
        previous = {number: signal.signal(number, self.handle) for number in self.CAUGHT}
        try:
            yield self
        finally:
            for number, handler in previous.items():
                signal.signal(number, handler)


class Docker:
    """The local Desktop CLI. Tests replace this object."""

    def __init__(self):
        self.base = ["docker", "--context", CONTEXT]
        self.env = {key: os.environ[key] for key in ("PATH", "HOME") if key in os.environ}

    def call(self, args, timeout=CALL_SECONDS):
        # Its own session: a terminal interrupt must not end a create in flight.
        done = subprocess.run(self.base + args, env=self.env, capture_output=True,
                              timeout=timeout, start_new_session=True)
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


def preconditions(arguments, policy_file):
    """Everything that can be checked without any runtime."""
    if not arguments.ack_owner_docker:
        raise Refused("export-probe runs Docker: the owner must pass --ack-owner-docker")
    try:
        versions = json.loads(Path(arguments.versions).read_text())
        source = Path(arguments.fixtures).read_bytes()  # one read: hashed and parsed
        fixtures = json.loads(source)
        policy = policy_file.read_bytes()  # one read: hashed and parsed
        limits, approved = sandbox.parse_policy(policy)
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
    read = {"fixtures": input_identity(arguments.fixtures, source),
            "policy": input_identity(policy_file, policy)}
    return versions, fixtures, limits, small, read


def input_identity(path, source):
    """Which input a result belongs to. A path outside the repository is not
    recorded: it would put host directory names into committed evidence."""
    try:
        name = Path(path).resolve().relative_to(ROOT.parent).as_posix()
    except ValueError:
        name = None
    return {"sha256": hashlib.sha256(source).hexdigest(), "path": name}


class Ledger:
    """The resources one run owns, journaled so that another process can finish
    removing them. Used by the probe and by recovery."""

    def __init__(self, docker, evidence, signals):
        self.docker, self.evidence, self.signals = docker, Path(evidence), signals
        self.owned = {}  # name -> {"kind", "id", "execution", "label", "pending"}
        self.expiry = None  # set while a capture is bounded
        self.held = None

    def lock(self):
        """One process at a time may act on one run's resources."""
        self.held = open(self.evidence / "probe.lock", "a")
        try:
            fcntl.flock(self.held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Refused("this run is still active in another process")

    # --- evidence and primitive calls --------------------------------------

    def log(self, name, record):
        """One durable line, written whole."""
        home = os.environ.get("HOME") or "\0"
        line = json.dumps(record, sort_keys=True).replace(home, "~") + "\n"
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT
        fd = os.open(self.evidence / name, flags, 0o600)
        try:
            data = line.encode()
            while data:
                data = data[os.write(fd, data):]
            os.fsync(fd)
        finally:
            os.close(fd)

    def call(self, *args, timeout=CALL_SECONDS):
        shown = [f"<{hashlib.sha256(a.encode()).hexdigest()[:12]}>" if "\n" in a else a
                 for a in args]
        self.signals.poll()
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

    def local_context(self):
        context = json.loads(self.output("context", "inspect", CONTEXT))[0]
        if not context["Endpoints"]["docker"]["Host"].startswith("unix://"):
            raise Refused("the Docker context is not a local socket")

    def stop(self, identity):
        self.call("kill", identity)  # fails harmlessly if already stopped
        self.call("wait", identity)

    # --- ownership and removal ---------------------------------------------

    def intend(self, kind, name, execution, label="export"):
        """Journal a resource before asking for it."""
        self.owned[name] = {"kind": "volume" if kind == "volume" else "container",
                            "id": name if kind == "volume" else None,
                            "execution": execution, "label": label, "pending": True}
        self.log("journal.jsonl", {"creating": kind, "name": name, "execution": execution,
                                   "label": label})

    def create(self, name, args):
        code, out = self.call(*args)
        self.owned[name]["pending"] = False  # the daemon replied
        if code:
            self.log("journal.jsonl", {"refused": name})
            raise Failed(f"creating {name} failed")
        if self.owned[name]["kind"] == "container":
            self.owned[name]["id"] = out.strip()
        self.log("journal.jsonl", {"created": name, "id": self.owned[name]["id"]})
        return out.strip()

    def find(self, name, record):
        """("found", inspect data), ("absent", None) or ("unknown", None)."""
        volume = record["kind"] == "volume"
        code, out = self.call(*(["volume"] if volume else []), "inspect",
                              record["id"] or name)
        if not code:
            return "found", json.loads(out)[0]
        listing = (["volume", "ls", "--format", "{{.Name}}"] if volume
                   else ["ps", "-a", "--no-trunc", "--format", "{{.ID}} {{.Names}}"])
        code, out = self.call(*listing, "--filter", f"name={name}")
        wanted = {name, record["id"]} - {None}
        if code or any(wanted & set(line.split()) for line in out.splitlines()):
            return "unknown", None
        return "absent", None

    def mismatch(self, name, record, found):
        """Why this is not provably the journaled resource; empty if it is."""
        volume = record["kind"] == "volume"
        labels = (found["Labels"] if volume else found["Config"]["Labels"]) or {}
        if found["Name"].lstrip("/") != name:
            return "another name"
        if labels.get(sandbox.LABEL) != record["label"] \
                or labels.get(f"{sandbox.LABEL}.execution") != record["execution"]:
            return "labels do not match this run"
        if not volume and record["id"] not in (None, found["Id"]):
            return "another container id"
        return ""

    def release(self, name):
        """Remove one owned resource; return why it must be kept, or nothing."""
        record = self.owned[name]
        state, found = self.find(name, record)
        if state == "unknown":
            return "its state cannot be established"
        if state == "absent":
            if record["pending"]:
                return "its create was never answered; it may still appear"
        else:
            reason = self.mismatch(name, record, found)
            if reason:
                return reason
            volume = record["kind"] == "volume"
            if not volume:
                record["id"] = found["Id"]  # recovers a lost create reply
                if found["State"]["Running"]:
                    self.stop(found["Id"])
            if record["pending"]:  # it exists, so record that before removing it
                self.log("journal.jsonl", {"created": name, "id": record["id"]})
                record["pending"] = False
            code, _ = self.call(*(["volume", "rm"] if volume else ["rm"]), record["id"])
            if code:
                return "removal failed"
        if not record.get("removed"):  # recovery may be confirming an earlier removal
            self.log("journal.jsonl", {"removed": name})
        del self.owned[name]
        return ""

    def remove(self, names):
        """Containers first. One failure never stops the rest."""
        clean = True
        for name in sorted(names, key=lambda n: self.owned[n]["kind"] == "volume"):
            try:
                reason = self.release(name)
            except Exception as error:
                reason = f"{type(error).__name__}: {error}"[:200]
            if reason:
                clean = False
                self.log("journal.jsonl", {"retained": name, "reason": reason})
        return clean


class Probe(Ledger):
    def __init__(self, docker, versions, fixtures, limits, small, evidence, signals=None,
                 inputs_read=None):
        super().__init__(docker, evidence, signals or Signals())
        self.versions, self.fixtures = versions, fixtures
        self.inputs_read = inputs_read or {}  # identities of the parsed bytes
        self.limits, self.small = limits, small
        self.evidence.mkdir(parents=True)
        self.lock()
        self.store = fleet_state.Store(self.evidence / "state")
        self.run = os.urandom(6).hex()
        self.checks = []
        self.channels = []
        self.numbers = itertools.count()  # a name is never used twice in a run
        self.image_env = None

    # --- evidence ------------------------------------------------------------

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
        self.local_context()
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
        args = ["volume", "create", "--driver", spec["driver"]]
        for key, value in spec["options"].items():
            args += ["--opt", f"{key}={value}"]
        for key, value in spec["labels"].items():
            args += ["--label", f"{key}={value}"]
        with self.signals.deferred():
            self.intend("volume", name, execution)
            self.create(name, [*args, name])

    def volume_effective(self, name):
        found = self.inspect("volume", "inspect", name)
        return {"name": found["Name"], "driver": found["Driver"],
                "options": found["Options"], "labels": found["Labels"]}

    def container(self, kind, execution, volume, limits, command=(), label="export"):
        name = f"agentplane-probe-{self.run}-{next(self.numbers)}"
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
        with self.signals.deferred():
            self.intend(kind, name, execution, label)
            return self.create(name, args)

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

    def start(self, *args):
        with self.signals.deferred():
            return self.output("start", *args)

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
        with self.signals.deferred():
            channel = self.docker.attach(collector, limits["lease_seconds"])
            self.channels.append(channel)
        try:
            end = time.monotonic() + CALL_SECONDS
            while not self.state("collector", collector)["running"]:
                if time.monotonic() > end:
                    raise Failed("the collector did not start")
                time.sleep(0.2)
            self.start(identity)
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

    # --- the cases ---------------------------------------------------------

    def snapshot_case(self):
        session, channel = self.begin("snapshot", "snapshot", self.limits)
        report = self.report(session.writer)
        for key in ("root_read_only", "loopback_only", "no_network", "no_host_paths"):
            self.check(f"writer {key}", report.get(key) is True, report.get(key))
        self.check("writer uid", report.get("uid") == int(sandbox.USER.split(":")[0]),
                   report.get("uid"))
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
        self.start("-a", write)
        read = self.container("writer", execution, spec["name"], self.limits,
                              ("import os;print(len(os.listdir('/data')))",))
        left = self.start("-a", read)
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
        self.start(identity)
        return identity, self.state("writer", identity)

    def execute(self):
        result = {"run": self.run, "passed": False, "limits": self.limits,
                  "small_limits": self.small, "versions": self.versions,
                  "fixtures": self.inputs_read.get("fixtures"),
                  "policy": self.inputs_read.get("policy"),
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
        except Interrupted as received:
            error = f"interrupted by {received}"
        except BaseException as failure:  # any surprise is a failed probe
            error = f"{type(failure).__name__}: {failure}"[:500]
        finally:
            try:
                self.shut_down()
            except Interrupted:  # a first signal that landed before cleanup began
                self.shut_down()
        if self.signals.received and not error.startswith("interrupted"):
            error = f"interrupted by {self.signals.received}; {error}".rstrip("; ")
        result.update(error=error, checks=self.checks, retained=self.owned,
                      passed=not error and not self.owned and bool(self.checks)
                      and all(c["passed"] for c in self.checks))
        self.log("result.json", result)
        return result

    def shut_down(self):
        """Always runs; a further signal no longer interrupts it."""
        self.signals.closing = True
        for channel in self.channels:
            try:
                channel.close()
            except Exception as error:
                self.log("journal.jsonl", {"channel": f"{type(error).__name__}"})
        self.remove(list(self.owned))


# Every journal line is exactly one of these; the last is an export session phase.
EVENTS = (
    {"creating", "name", "execution", "label"},
    {"created", "id"},
    {"refused"},
    {"removed"},
    {"retained", "reason"},
    {"channel"},
    {"execution", "phase", "failed", "volume", "writer", "collector"},
)


def intents(evidence):
    """Every create a run asked for, with what its journal says happened since.

    The journal is checked as a history: an event that this program could not
    have written, in that order, refuses the whole journal. What it records as
    removed is still to be confirmed with Docker.
    """
    try:
        text = (Path(evidence) / "journal.jsonl").read_text()
    except (OSError, UnicodeDecodeError) as error:
        raise Refused(f"no readable journal: {error}")
    found, ids = {}, set()

    def require(condition, why):
        if not condition:
            raise Refused(f"the journal is damaged: {why}")

    def known(name):
        require(isinstance(name, str) and name in found, f"event for unknown {name!r}")
        return found[name]

    for line in text.split("\n")[:-1]:  # an unterminated last line was never complete
        try:
            record = json.loads(line, object_pairs_hook=exporter._pairs)
        except (ValueError, RecursionError, exporter.ExportError) as error:
            require(False, type(error).__name__)
        require(isinstance(record, dict) and set(record) in EVENTS, "unknown event")
        if "creating" in record:
            kind, name, execution, label = (record[k] for k in
                                            ("creating", "name", "execution", "label"))
            require(all(isinstance(v, str) for v in (kind, name, execution, label)),
                    "a create intent is not text")
            run = EXECUTION.fullmatch(execution)
            if kind == "volume":
                named = VOLUME_NAME.fullmatch(name) and label == "export"
            else:
                match = CONTAINER_NAME.fullmatch(name)
                named = (kind in ("writer", "collector") and match and run
                         and match[1] == run[1] and label in ("export", "bystander"))
            require(named and run and name not in found, f"ambiguous about {name!r}")
            found[name] = {"kind": "volume" if kind == "volume" else "container",
                           "id": name if kind == "volume" else None, "execution": execution,
                           "label": label, "pending": True, "removed": False}
        elif "created" in record:
            name, identity = record["created"], record["id"]
            entry = known(name)
            require(entry["pending"] and not entry["removed"], f"second reply for {name!r}")
            require(isinstance(identity, str) and re.fullmatch(r"[A-Za-z0-9_.-]+", identity)
                    and identity not in ids, f"impossible id for {name!r}")
            require(entry["kind"] != "volume" or identity == name, f"another id for {name!r}")
            ids.add(identity)
            entry.update(id=identity, pending=False)
        elif "refused" in record:
            entry = known(record["refused"])
            require(entry["pending"] and not entry["removed"],
                    f"second reply for {record['refused']!r}")
            entry["pending"] = False
        elif "removed" in record:
            entry = known(record["removed"])
            require(not entry["pending"],
                    f"{record['removed']!r} is marked removed before any create reply; "
                    "check Docker for it")
            require(not entry["removed"], f"{record['removed']!r} is removed twice")
            entry["removed"] = True
        elif "retained" in record:
            known(record["retained"])
    return found


def journaled(evidence):
    """The resources a run's journal does not record as removed."""
    return {name: entry for name, entry in intents(evidence).items() if not entry["removed"]}


def drop_torn_line(evidence):
    """Set aside an unterminated last line, so that appending cannot join it."""
    path = Path(evidence) / "journal.jsonl"
    data = path.read_bytes()
    whole = data.rfind(b"\n") + 1
    if whole == len(data):
        return
    with open(path.with_name("journal.torn"), "ab") as out:
        out.write(data[whole:] + b"\n")
        out.flush()
        os.fsync(out.fileno())
    with open(path, "r+b") as out:
        out.truncate(whole)
        os.fsync(out.fileno())


def recover(arguments, docker, signals):
    """Reconcile every create intent with Docker, whatever the journal says
    happened to it. Success means each was confirmed absent or removed."""
    if not arguments.ack_owner_docker:
        raise Refused("recovery runs Docker: the owner must pass --ack-owner-docker")
    intents(arguments.evidence)  # refuse before looking for Docker
    signals.closing = True  # this is cleanup; let it finish
    ledger = Ledger(docker(), arguments.evidence, signals)
    ledger.lock()
    ledger.owned = intents(arguments.evidence)
    drop_torn_line(arguments.evidence)
    if ledger.owned:
        ledger.local_context()
        ledger.remove(list(ledger.owned))
    ledger.log("recovery.jsonl", {"retained": ledger.owned})
    print(f"export-probe-recover: retained {sorted(ledger.owned)}")
    return 1 if ledger.owned else 0


def main(argv=None, docker=Docker, policy_file=POLICY):
    """`policy_file` exists for tests. No argument or variable sets it."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    modes = parser.add_subparsers(dest="mode", required=True)
    probe = modes.add_parser("export-probe")
    probe.add_argument("--ack-owner-docker", action="store_true")
    for name in ("--fixtures", "--versions", "--evidence"):
        probe.add_argument(name, required=True)
    again = modes.add_parser("export-probe-recover")
    again.add_argument("--ack-owner-docker", action="store_true")
    again.add_argument("--evidence", required=True)
    arguments = parser.parse_args(argv)
    signals = Signals()
    try:
        with signals.installed():
            if arguments.mode == "export-probe-recover":
                return recover(arguments, docker, signals)
            versions, fixtures, limits, small, read = preconditions(arguments, policy_file)
            result = Probe(docker(), versions, fixtures, limits, small,
                           arguments.evidence, signals, read).execute()
    except Interrupted as received:
        print(f"export-probe: interrupted by {received} before any resource existed",
              file=sys.stderr)
        return 1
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
