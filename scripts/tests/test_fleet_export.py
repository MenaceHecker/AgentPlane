"""The bounded export contract, driven against a fake runtime. These prove the
orchestrator's logic and the requested profile, never Docker enforcement."""

import base64
import contextlib
import copy
import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS / "lib"))
sys.path.insert(0, str(SCRIPTS / "fleet"))
import entrypoint  # noqa: E402
import exporter  # noqa: E402
import fleet_sandbox as sandbox  # noqa: E402
import fleet_state  # noqa: E402

POLICY = SCRIPTS / "fleet/runtime-policy.json"
IMAGE = "sha256:" + "a" * 64


class Runtime:
    """One execution's effective state; a test changes it to misbehave."""

    def __init__(self, session):
        limits, name = session.limits, session.volume["name"]
        self.volume = copy.deepcopy(session.volume)
        self.writer = sandbox.container_spec("writer", IMAGE, name, limits)
        self.collector = sandbox.container_spec("collector", IMAGE, name, limits)
        self.users = ["w1", "c1"]
        self.state = {"writer": {"writer": "w1", **sandbox.STOPPED},
                      "collector": {"collector": "c1", "running": True, "status": "running"}}

    def observe(self):
        return {**copy.deepcopy(self.state), "volume_users": list(self.users)}

    def terminate(self):
        self.state["collector"] = {"collector": "c1", "running": False, "status": "exited"}
        return self.observe()


ABSENT = {"volume": "absent", "writer": "absent", "collector": "absent"}


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = fleet_state.Store(Path(tmp.name) / "fleet")
        self.limits = sandbox.load_policy(POLICY)[0]
        self.journal = []

    def session(self, name="e1"):
        return sandbox.ExportSession(name, self.limits,
                                     sandbox.Admission(self.store, self.limits),
                                     lambda record: self.journal.append(dict(record)))

    def started(self, name="e1"):
        session = self.session(name)
        session.allocate()
        session.created(writer="w1", collector="c1")
        return session, Runtime(session)

    def attest(self, session, runtime):
        session.attest(IMAGE, runtime.volume, runtime.writer, runtime.collector, runtime.users)

    def quiesced(self):
        session, runtime = self.started()
        self.attest(session, runtime)
        session.quiesced(runtime.observe())
        return session, runtime


class LimitTests(Base):
    def test_the_committed_policy_is_complete_and_approved(self):
        limits, approved = sandbox.load_policy(POLICY)
        self.assertEqual(set(limits), set(sandbox.LIMITS))
        self.assertTrue(approved)  # by the owner; see the run report
        self.assertGreaterEqual(limits["total_storage_bytes"],
                                limits["size_bytes"] * limits["max_executions"])

    def test_a_proposed_policy_parses_as_unapproved(self):
        document = {**json.loads(POLICY.read_text()), "status": "proposed"}
        limits, approved = sandbox.parse_policy(json.dumps(document).encode())
        self.assertEqual(set(limits), set(sandbox.LIMITS))
        self.assertFalse(approved)

    def test_missing_unknown_and_unbounded_limits_refuse(self):
        for name, value in (("size_bytes", 0), ("size_bytes", -1), ("size_bytes", 1.5),
                            ("size_bytes", float("inf")), ("size_bytes", True),
                            ("size_bytes", "1g"), ("max_blob_bytes", 10**18),
                            ("max_entries", 10**9), ("extra", 1), ("inode_limit", None)):
            changed = dict(self.limits)
            changed[name] = value
            with self.subTest(name=name, value=value), self.assertRaises(sandbox.Unavailable):
                sandbox.parse_limits(changed)
        del changed["inode_limit"]
        with self.assertRaisesRegex(sandbox.Unavailable, "missing"):
            sandbox.parse_limits(changed)

    def test_an_unreadable_or_reshaped_policy_refuses(self):
        document = json.loads(POLICY.read_text())
        for change in ({"status": "yes"}, {"schema": 2}, {"extra": 1}, {"rationale": {}}):
            path = self.store.directory / "p.json"
            path.write_text(json.dumps({**document, **change}))
            with self.subTest(change), self.assertRaises(sandbox.Unavailable):
                sandbox.load_policy(path)
        with self.assertRaises(sandbox.Unavailable):
            sandbox.load_policy(self.store.directory / "absent.json")


class AdmissionTests(Base):
    def test_concurrent_admission_cannot_exceed_the_aggregate(self):
        granted, refused = [], []

        def attempt(number):
            try:
                sandbox.Admission(self.store, self.limits).reserve(f"e{number}")
                granted.append(number)
            except sandbox.Unavailable:
                refused.append(number)

        threads = [threading.Thread(target=attempt, args=(n,)) for n in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        limit = self.limits["max_executions"]
        self.assertEqual((len(granted), len(refused)), (limit, 8 - limit))

    def test_each_aggregate_is_enforced(self):
        for name in ("total_storage_bytes", "total_memory_bytes", "max_executions"):
            limits = {**self.limits, name: (
                1 if name == "max_executions" else
                self.limits["size_bytes"] if name == "total_storage_bytes" else
                self.limits["writer_memory_bytes"] + self.limits["collector_memory_bytes"])}
            admission = sandbox.Admission(
                fleet_state.Store(self.store.directory / name), limits)
            admission.reserve("a")
            with self.subTest(name), self.assertRaises(sandbox.Unavailable):
                admission.reserve("b")
            admission.release("a")
            admission.reserve("b")


class AttestationTests(Base):
    def test_a_matching_runtime_is_attested(self):
        session, runtime = self.started()
        self.attest(session, runtime)
        self.assertEqual(session.phase, "attested")

    def test_volume_names_are_fresh(self):
        names = {sandbox.volume_spec("e", self.limits)["name"] for _ in range(20)}
        self.assertEqual(len(names), 20)

    def assert_refused(self, change):
        session, runtime = self.started(f"e{len(self.journal)}")
        change(runtime)
        with self.assertRaises(sandbox.Unavailable):
            self.attest(session, runtime)
        self.assertEqual(session.phase, "allocated")
        session.admission.release(session.execution_id)

    def test_a_wrong_or_reused_volume_is_refused(self):
        other = sandbox.volume_spec("other", self.limits)["name"]
        for key, value in (("name", other), ("driver", "nfs"), ("labels", {})):
            with self.subTest(key):
                self.assert_refused(lambda r: r.volume.update({key: value}))
        for key, value in (("o", "size=0"), ("type", "none"), ("device", "/Users")):
            with self.subTest(key):
                self.assert_refused(lambda r: r.volume["options"].update({key: value}))
        self.assert_refused(lambda r: r.users.append("another"))
        self.assert_refused(lambda r: r.writer.update(
            mounts=(("volume", other, "/data", True, True),)))

    def test_a_writable_collector_is_refused(self):
        self.assert_refused(lambda r: r.collector.update(
            mounts=(("volume", r.volume["name"], "/data", True, True),)))

    def test_every_weakened_container_setting_is_refused(self):
        weakened = {"image": "sha256:" + "b" * 64, "user": "0:0", "network": "bridge",
                    "read_only_root": False, "privileged": True,
                    "capabilities_added": ("SYS_ADMIN",), "capabilities_dropped": (),
                    "security_options": ("seccomp=unconfined",), "pid_mode": "host",
                    "ipc_mode": "host", "devices": ("/dev/x",), "binds": ("/a:/b",),
                    "tmpfs": ("/tmp",), "ports": ("80",), "restart": "always",
                    "memory": 0, "memory_swap": -1, "nano_cpus": 0, "pids": 0, "mounts": ()}
        for kind in ("writer", "collector"):
            for key, value in weakened.items():
                with self.subTest(kind=kind, key=key):
                    self.assert_refused(lambda r: getattr(r, kind).update({key: value}))


class QuiesceTests(Base):
    def test_capture_is_refused_before_the_writer_is_proved_dead(self):
        session, runtime = self.started()
        self.attest(session, runtime)
        with self.assertRaises(sandbox.Unavailable):
            session.capture(lambda: "data", runtime.observe)
        live = (("running", True), ("paused", True), ("restarting", True),
                ("status", "running"), ("status", None), ("pid", 7),
                ("exec_sessions", 1), ("restart", "always"), ("writer", "other"))
        for key, value in live:
            state = runtime.observe()
            state["writer"][key] = value
            with self.subTest(key=key, value=value), self.assertRaises(sandbox.Unavailable):
                session.quiesced(state)
        for unknown in (None, {}, {"writer": None, "collector": None}):
            with self.subTest(unknown=unknown), self.assertRaises(sandbox.Unavailable):
                session.quiesced(unknown)
        second = runtime.observe()
        second["volume_users"].append("second-writer")
        with self.assertRaises(sandbox.Unavailable):
            session.quiesced(second)

    def test_a_writer_that_reappears_during_capture_discards_the_snapshot(self):
        session, runtime = self.quiesced()

        def read():
            runtime.state["writer"]["running"] = True
            return "data"

        with self.assertRaises(sandbox.Unavailable):
            session.capture(read, runtime.observe)
        self.assertTrue(session.failed)

    def test_quiescing_is_not_termination(self):
        session, runtime = self.quiesced()
        session.capture(lambda: "data", runtime.observe)
        with self.assertRaisesRegex(sandbox.Unavailable, "collector"):
            session.emptied(runtime.observe())  # the collector still lives
        self.assertEqual(session.phase, "snapshot_ready")


class LifecycleTests(Base):
    def test_nothing_is_published_before_disposal(self):
        session, runtime = self.quiesced()
        session.capture(lambda: "data", runtime.observe)
        for step in (lambda: None, lambda: session.emptied(runtime.terminate())):
            step()
            with self.assertRaises(sandbox.Unavailable):
                session.result()
        session.disposed(ABSENT)
        self.assertEqual(session.result(), "data")
        self.assertEqual(session.admission.held(), [])
        self.assertEqual([r["phase"] for r in self.journal][-4:],
                         ["writer_quiesced", "snapshot_ready", "collected", "disposed"])

    def test_cancellation_skips_export_and_still_needs_proof(self):
        session, runtime = self.started()
        self.attest(session, runtime)
        session.fail("cancelled")
        session.emptied(runtime.terminate())
        session.disposed(ABSENT)
        with self.assertRaises(sandbox.Unavailable):
            session.result()

    def test_unproved_cleanup_keeps_the_reservation(self):
        session, runtime = self.quiesced()
        session.capture(lambda: "data", runtime.observe)
        session.emptied(runtime.terminate())
        for evidence in (None, {}, {**ABSENT, "volume": "unknown"},
                         {**ABSENT, "writer": "exited"}):
            with self.subTest(evidence=evidence), self.assertRaises(sandbox.Unavailable):
                session.disposed(evidence)
        self.assertEqual(session.admission.held(), ["e1"])
        with self.assertRaises(sandbox.Unavailable):
            session.result()

    def test_an_unknown_identity_or_state_is_never_terminated(self):
        session = self.session()
        session.allocate()  # a create reply was lost: no ids
        with self.assertRaises(sandbox.Unavailable):
            session.emptied({"writer": None, "collector": None})
        self.assertEqual(session.admission.held(), ["e1"])

    def test_collector_death_fails_the_capture(self):
        session, runtime = self.quiesced()
        runtime.terminate()
        with self.assertRaises(sandbox.Unavailable):
            session.capture(lambda: "", runtime.observe)

    def test_a_failed_read_publishes_nothing(self):
        session, runtime = self.quiesced()

        def read():
            raise EOFError("stream ended early")

        with self.assertRaises(EOFError):
            session.capture(read, runtime.observe)
        with self.assertRaises(sandbox.Unavailable):
            session.capture(lambda: "retry", runtime.observe)
        session.emptied(runtime.terminate())
        session.disposed(ABSENT)
        with self.assertRaises(sandbox.Unavailable):
            session.result()

    def test_a_resumed_controller_can_only_clean_up(self):
        for steps in (0, 1, 2):
            with self.subTest(steps=steps):
                session, runtime = self.started(f"r{steps}")
                if steps:
                    self.attest(session, runtime)
                    session.quiesced(runtime.observe())
                if steps > 1:
                    session.capture(lambda: "data", runtime.observe)
                resumed = sandbox.ExportSession.resume(
                    self.journal[-1], self.limits, session.admission, self.journal.append)
                resumed.emptied(runtime.terminate())
                resumed.disposed(ABSENT)
                with self.assertRaises(sandbox.Unavailable):
                    resumed.result()

    def test_a_bystanders_reservation_is_untouched(self):
        other = sandbox.Admission(self.store, self.limits)
        other.reserve("bystander")
        session, runtime = self.quiesced()
        session.capture(lambda: "data", runtime.observe)
        session.emptied(runtime.terminate())
        session.disposed(ABSENT)
        self.assertEqual(other.held(), ["bystander"])


def entry(path, kind="file", mode=0o644, size=None, data=b""):
    header = {"path": base64.b64encode(path).decode(), "type": kind, "mode": mode,
              "size": len(data) if size is None else size}
    return json.dumps(header).encode() + b"\n" + data


def stream(*entries, count=None, **trailer):
    """A well-formed stream around whatever entries a test supplies."""
    body = exporter.MAGIC + b"".join(entries)
    end = {"end": True, "entries": len(entries) if count is None else count,
           "bytes": len(body), "sha256": hashlib.sha256(body).hexdigest(), **trailer}
    return body + json.dumps(end).encode() + b"\n"


class CollectorBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "data"
        self.root.mkdir()
        self.limits = sandbox.load_policy(POLICY)[0]

    def put(self, path, data=b"x", mode=0o644):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        target.chmod(mode)
        return target

    def export(self, **changes):
        out = io.BytesIO()
        exporter.write(self.root, out, {**self.limits, **changes})
        return out.getvalue()

    def parse(self, data, **changes):
        return exporter.parse(io.BytesIO(data), {**self.limits, **changes})


class CollectorTests(CollectorBase):
    def test_a_complete_tree_round_trips_with_residue(self):
        self.put("work/a.py", b"print()\n")
        self.put("work/.git/HEAD", b"ref: refs/heads/t\n")
        self.put("work/.git/objects/ab/cd", os.urandom(200000))
        self.put("work/.git/hooks/pre-commit", b"#!/bin/sh\n", 0o755)
        self.put("home/.cache/residue", b"")
        (self.root / "scratch").mkdir()
        snapshot = self.parse(self.export())
        self.assertEqual(sorted(snapshot["files"]), sorted(
            os.fsencode(p.relative_to(self.root)) for p in self.root.rglob("*") if p.is_file()))
        self.assertEqual(snapshot["files"][b"work/.git/hooks/pre-commit"],
                         (0o755, b"#!/bin/sh\n"))
        self.assertIn(b"scratch", snapshot["dirs"])
        self.assertEqual(self.export(), self.export())  # deterministic

    def test_unsupported_entries_fail_the_whole_export(self):
        outside = self.root.parent / "outside"
        outside.write_text("secret")
        cases = {"symlink": lambda p: p.symlink_to(outside),
                 "directory symlink": lambda p: p.symlink_to(self.root.parent),
                 "hardlink": lambda p: os.link(outside, p),
                 "fifo": os.mkfifo,
                 "unreadable file": lambda p: (p.write_text("x"), p.chmod(0)),
                 "unreadable directory": lambda p: (p.mkdir(), p.chmod(0))}
        for name, make in cases.items():
            if name.startswith("unreadable") and os.getuid() == 0:
                continue
            with self.subTest(name):
                target = self.root / "bad"
                make(target)
                try:
                    with self.assertRaises(exporter.ExportError):
                        self.export()
                finally:
                    if target.is_dir() and not target.is_symlink():
                        target.chmod(0o755)
                        target.rmdir()
                    else:
                        target.unlink()
        self.parse(self.export())  # and nothing was left behind

    @contextlib.contextmanager
    def reported_mode(self, target, bits):
        """Report `bits` on one inode, whatever this filesystem would keep."""
        inode = target.stat().st_ino
        real_stat, real_fstat = os.stat, os.fstat

        def altered(info):
            fields = list(info)
            if fields[1] == inode:
                fields[0] |= bits
            return os.stat_result(fields)

        with mock.patch.object(exporter.os, "fstat", lambda fd: altered(real_fstat(fd))), \
                mock.patch.object(exporter.os, "stat",
                                  lambda *a, **k: altered(real_stat(*a, **k))):
            yield

    def test_every_special_mode_bit_is_refused(self):
        targets = {"file": self.put("sub/a"), "directory": self.root / "sub",
                   "volume root": self.root}
        for bits in (stat.S_ISUID, stat.S_ISGID, stat.S_ISVTX):
            for name, target in targets.items():
                with self.subTest(bit=oct(bits), on=name), self.reported_mode(target, bits):
                    with self.assertRaisesRegex(exporter.ExportError, "special mode bits"):
                        self.export()
        with self.reported_mode(targets["file"], 0):
            self.parse(self.export())  # the alteration itself breaks nothing

    def test_special_mode_bits_set_on_disk_are_refused(self):
        """The same rule against real metadata, for each bit this host keeps."""
        kept = []
        for bits in (stat.S_ISUID, stat.S_ISGID, stat.S_ISVTX):
            target = self.put("special")
            target.chmod(bits | 0o755)
            if target.stat().st_mode & bits:
                kept.append(bits)
                with self.subTest(oct(bits)), \
                        self.assertRaisesRegex(exporter.ExportError, "special mode bits"):
                    self.export()
            target.unlink()
        if not kept:
            self.skipTest("this filesystem keeps no special mode bit")

    def test_extended_attributes_are_refused(self):
        self.put("a")
        # macOS Python has no os.listxattr; the collector runs on Linux, which does.
        with mock.patch.object(exporter.os, "listxattr", create=True,
                               return_value=["user.note"]):
            with self.assertRaisesRegex(exporter.ExportError, "extended attributes"):
                self.export()

    def test_a_mount_crossing_is_refused(self):
        self.put("sub/a")
        real = os.fstat
        inner = (self.root / "sub").stat().st_ino

        def fstat(fd):
            info = list(real(fd))
            if info[1] == inner:
                info[2] += 1  # as if another filesystem were mounted there
            return os.stat_result(info)

        real_stat = os.stat

        def lookup(path, *args, **kwargs):
            info = list(real_stat(path, *args, **kwargs))
            if info[1] == inner:
                info[2] += 1
            return os.stat_result(info)

        with mock.patch.object(exporter.os, "fstat", fstat), \
                mock.patch.object(exporter.os, "stat", lookup):
            with self.assertRaisesRegex(exporter.ExportError, "mount crossing"):
                self.export()

    def test_every_collector_bound_is_enforced(self):
        self.put("a/b/c", b"0123456789")
        for name, value in (("max_entries", 2), ("max_blob_bytes", 9),
                            ("max_archive_bytes", 64), ("max_path_bytes", 4),
                            ("max_depth", 2), ("max_header_bytes", 16)):
            with self.subTest(name), self.assertRaises(exporter.ExportError):
                self.export(**{name: value})
        with self.assertRaisesRegex(exporter.ExportError, "time"):
            exporter.write(self.root, io.BytesIO(), self.limits, expired=lambda: True)
        with self.assertRaises(exporter.ExportError):
            exporter.write(self.root, io.BytesIO(), {})


class ParserTests(CollectorBase):
    def test_hostile_streams_are_refused(self):
        good = entry(b"a", data=b"1234")
        directory = entry(b"d", "dir", 0o755)
        cases = {
            "not a stream": b"tar\n",
            "empty": b"",
            "no trailer": exporter.MAGIC + good,
            "truncated data": exporter.MAGIC + entry(b"a", size=10, data=b"12"),
            "truncated trailer": stream(good)[:-3],
            "wrong count": stream(good, count=2),
            "wrong digest": stream(good, sha256="0" * 64),
            "wrong length": stream(good, bytes=1),
            "extra trailer field": stream(good, more=1),
            "traversal": stream(entry(b"../etc")),
            "absolute": stream(entry(b"/etc")),
            "dot component": stream(directory, entry(b"d/./x")),
            "nul": stream(entry(b"a\0b")),
            "no parent": stream(entry(b"d/x")),
            "file as parent": stream(good, entry(b"a/x")),
            "duplicate": stream(good, good),
            "symlink type": stream(entry(b"l", "symlink")),
            "setuid mode": stream(entry(b"a", mode=0o4755)),
            "negative size": stream(entry(b"a", size=-1)),
            "boolean size": stream(entry(b"a", size=True, data=b"1")),
            "sized directory": stream(entry(b"d", "dir", size=1, data=b"1")),
            "duplicate key": exporter.MAGIC + b'{"path": "YQ==", "path": "Yg=="}\n',
            "not json": exporter.MAGIC + b"{\n",
            "not an object": exporter.MAGIC + b"[]\n",
            "deep json": exporter.MAGIC + b"[" * 4000 + b"\n",
        }
        for name, data in cases.items():
            with self.subTest(name), self.assertRaises(exporter.ExportError):
                self.parse(data)

    def test_every_parser_bound_is_enforced_independently(self):
        data = stream(entry(b"d", "dir", 0o755), entry(b"d/e", "dir", 0o755),
                      entry(b"d/e/f", data=b"0123456789"))
        self.parse(data)
        for name, value in (("max_entries", 2), ("max_blob_bytes", 9),
                            ("max_archive_bytes", 64), ("max_path_bytes", 4),
                            ("max_depth", 2), ("max_header_bytes", 32)):
            with self.subTest(name), self.assertRaises(exporter.ExportError):
                self.parse(data, **{name: value})
        with self.assertRaisesRegex(exporter.ExportError, "time"):
            exporter.parse(io.BytesIO(data), self.limits, expired=lambda: True)

    def test_an_oversized_claim_is_refused_before_it_is_read(self):
        class Source(io.BytesIO):
            asked = 0

            def read(self, size=-1):
                Source.asked += 1
                return super().read(size)

        claim = exporter.MAGIC + entry(b"a", size=10**12)
        with self.assertRaisesRegex(exporter.ExportError, "blob"):
            exporter.parse(Source(claim), self.limits)
        self.assertEqual(Source.asked, 0)

    def test_data_after_the_trailer_is_refused_at_release(self):
        source = io.BytesIO(stream(entry(b"a")) + b"x")
        exporter.parse(source, self.limits)
        with self.assertRaises(exporter.ExportError):
            exporter.end_of_stream(source)

    def test_non_utf8_names_stay_bytes(self):
        snapshot = self.parse(stream(entry(b"\xff\n", data=b"x")))
        self.assertEqual(list(snapshot["files"]), [b"\xff\n"])


class EntrypointTests(CollectorBase):
    def request(self, **changes):
        return json.dumps({"command": "export", "limits": self.limits, **changes}).encode() + b"\n"

    def serve(self, data):
        out = io.BytesIO()
        return entrypoint.serve(io.BytesIO(data), out, self.root), out.getvalue()

    def test_a_capture_completes_while_the_collector_stays_mounted(self):
        self.put("a", b"1234")
        wrapper = ("import sys;sys.path.insert(0,sys.argv[1]);import entrypoint;"
                   "sys.exit(entrypoint.main(['60'], root=sys.argv[2]))")
        process = subprocess.Popen(
            [sys.executable, "-I", "-c", wrapper, str(SCRIPTS / "fleet"), str(self.root)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        watchdog = threading.Timer(20, process.kill)
        watchdog.start()
        try:
            process.stdin.write(self.request())
            process.stdin.flush()
            started = time.monotonic()
            snapshot = exporter.parse(process.stdout, self.limits)
            self.assertLess(time.monotonic() - started, 10)
            self.assertEqual(snapshot["files"][b"a"][1], b"1234")
            self.assertIsNone(process.poll())  # still holding the volume
            process.stdin.close()
            exporter.end_of_stream(process.stdout)
            self.assertEqual(process.wait(timeout=20), 0)
        finally:
            watchdog.cancel()
            process.kill()
            process.wait()
            process.stdout.close()

    def test_nothing_is_read_until_asked(self):
        self.assertEqual(self.serve(b""), (0, b""))
        self.put("a")
        code, out = self.serve(self.request())
        self.assertEqual((code, list(self.parse(out)["files"])), (0, [b"a"]))

    def test_other_requests_are_refused(self):
        for data in (b"nonsense\n", b"[]\n", self.request(command="shell"),
                     self.request(extra=1), self.request(limits={}), self.request()[:-1]):
            with self.subTest(data[:30]):
                self.assertEqual(self.serve(data)[0], 1)

    def test_the_lease_ends_the_process(self):
        script = str(SCRIPTS / "fleet/entrypoint.py")
        for argv in ((), ("0",), ("-1",), ("forever",)):
            with self.subTest(argv):
                run = subprocess.run([sys.executable, "-I", script, *argv],
                                     input=b"", capture_output=True, timeout=30)
                self.assertEqual(run.returncode, 2)
        process = subprocess.Popen([sys.executable, "-I", script, "1"],
                                   stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)
        try:
            self.assertEqual(process.wait(timeout=30), 124)
        finally:
            process.stdin.close()
            if process.poll() is None:
                process.kill()
                process.wait()


class ImageTests(unittest.TestCase):
    def test_the_image_is_pinned_and_holds_only_the_collector(self):
        versions = json.loads((SCRIPTS / "fleet/versions.json").read_text())
        lines = [line for line in (SCRIPTS / "fleet/Dockerfile").read_text().splitlines()
                 if line and not line.startswith("#")]
        self.assertRegex(versions["base"]["digest"], r"^sha256:[0-9a-f]{64}$")
        self.assertEqual(lines[0], "FROM docker.io/library/python@" + versions["base"]["digest"])
        self.assertEqual([line.split()[0] for line in lines[1:]], ["COPY", "USER", "ENTRYPOINT"])
        self.assertRegex(versions["collector_image"], r"^sha256:[0-9a-f]{64}$")  # never a tag


# Each protection is removed from a disposable copy; its targeted case must fail.
CONTROLS = [
    ("writer-dead gate", "lib/fleet_sandbox.py",
     '    attest("writer", {"writer": writer_id, **STOPPED}, evidence.get("writer"))\n', "",
     "proved_dead"),
    ("read-only collector", "lib/fleet_sandbox.py",
     'DATA, kind == "writer", True),),', 'DATA, True, True),),', "writable_collector"),
    ("volume identity", "lib/fleet_sandbox.py",
     '        attest("volume", self.volume, volume)\n', "", "wrong_or_reused_volume"),
    ("unknown cleanup refusal", "lib/fleet_sandbox.py",
     'if evidence != {"volume": "absent", "writer": "absent", "collector": "absent"}:',
     "if False:", "unproved_cleanup"),
    ("parser bounds", "fleet/exporter.py",
     '        if size > limits["max_blob_bytes"]:\n', "        if False:\n",
     "oversized_claim"),
]


class ControlTests(unittest.TestCase):
    def test_each_removed_protection_is_detected(self):
        for name, target, old, new, only in CONTROLS:
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                copied = Path(tmp) / "scripts"
                shutil.copytree(SCRIPTS, copied, ignore=shutil.ignore_patterns("__pycache__"))
                source = (copied / target).read_text()
                self.assertEqual(source.count(old), 1, "control anchor")
                (copied / target).write_text(source.replace(old, new))
                run = subprocess.run(
                    [sys.executable, "-I", "-m", "unittest", "discover", "-s",
                     str(copied / "tests"), "-p", "test_fleet_export.py", "-k", only],
                    capture_output=True, text=True, timeout=120)
                self.assertNotIn("Ran 0 tests", run.stderr)
                self.assertNotIn("SyntaxError", run.stderr)
                self.assertNotEqual(run.returncode, 0, f"{name} went undetected")


if __name__ == "__main__":
    unittest.main()
