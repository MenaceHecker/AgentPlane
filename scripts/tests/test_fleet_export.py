"""The bounded export contract, driven against a fake runtime. These prove the
orchestrator's logic and the requested profile, never Docker enforcement."""

import copy
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS / "lib"))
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
    def test_the_proposed_policy_is_complete_and_not_approved(self):
        limits, approved = sandbox.load_policy(POLICY)
        self.assertEqual(set(limits), set(sandbox.LIMITS))
        self.assertFalse(approved)  # numbers are the owner's to approve
        self.assertGreaterEqual(limits["total_storage_bytes"],
                                limits["size_bytes"] * limits["max_executions"])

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
