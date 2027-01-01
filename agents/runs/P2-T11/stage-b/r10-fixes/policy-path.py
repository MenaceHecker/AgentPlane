"""Which policy digest result.json records when --policy is used (fake Docker).
Usage, from the repository root: python3 -I policy-path.py <repository>"""
import hashlib
import sys
import unittest
from pathlib import Path

repo = Path(sys.argv[1]).resolve()
sys.path[:0] = [str(repo / "scripts/tests"), str(repo / "scripts"), str(repo / "scripts/lib")]
import test_fleet_validation as harness  # noqa: E402


class Show(harness.Base):
    def test_show(self):
        _, result, _ = self.run_probe()
        digest = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
        print("policy passed with --policy:", digest(self.policy))
        print("repository default policy:  ", digest(repo / "scripts/fleet/runtime-policy.json"))
        print("recorded in result.json:    ", result["sources"]["fleet/runtime-policy.json"])


unittest.main(argv=["show"], verbosity=0)
