"""The requested launch policy is enforced by refusal. This tests the request,
not any real runtime: actual isolation is a Stage B, owner-run check."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "lib"))
import fleet_sandbox as sandbox  # noqa: E402


class Backend:
    def __init__(self, **changes):
        self.changes = changes

    def preflight(self, role, limit):
        return {**sandbox.policy(role), **self.changes}


class PolicyTests(unittest.TestCase):
    def test_each_role_passes_only_with_the_exact_policy(self):
        for role in sandbox.ROLES:
            self.assertEqual(sandbox.preflight(Backend(), role, sandbox.Limit(5)), sandbox.policy(role))

    def test_every_weakened_setting_is_refused(self):
        weakened = {"platform": "linux/amd64", "network": "bridge", "mounts": ("/Users",),
                    "devices": ("/dev/x",), "privileged": True, "host_namespaces": ("pid",),
                    "capabilities": ("CAP_SYS_ADMIN",), "no_new_privileges": False,
                    "read_only_root": False, "non_root": False,
                    "environment": ("HOME",), "ipc": "shareable", "extra": 1}
        for key, value in weakened.items():
            with self.assertRaisesRegex(sandbox.Unavailable, key):
                sandbox.preflight(Backend(**{key: value}), "worker", sandbox.Limit(5))

    def test_trial_checks_get_no_inference_relay(self):
        self.assertFalse(sandbox.policy("check")["inference_relay"])
        with self.assertRaises(sandbox.Unavailable):
            sandbox.preflight(Backend(inference_relay=True), "check", sandbox.Limit(5))

    def test_the_only_mount_is_the_private_data_volume(self):
        for role in sandbox.ROLES:
            self.assertEqual(sandbox.policy(role)["mounts"], (("volume", "/data", "rw"),))
        for mounts in ((), (("bind", "/data", "rw"),),
                       (("volume", "/data", "rw"), ("volume", "/shared", "rw"))):
            with self.assertRaisesRegex(sandbox.Unavailable, "mounts"):
                sandbox.preflight(Backend(mounts=mounts), "worker", sandbox.Limit(5))

    def test_missing_or_failing_backend_is_refused(self):
        class Broken:
            def preflight(self, role, limit):
                raise OSError("daemon down")

        for backend in (None, Broken()):
            with self.assertRaises(sandbox.Unavailable):
                sandbox.preflight(backend, "worker", sandbox.Limit(5))


if __name__ == "__main__":
    unittest.main()
