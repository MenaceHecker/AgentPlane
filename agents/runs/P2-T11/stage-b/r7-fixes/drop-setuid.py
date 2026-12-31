"""Simulation: run the old test with chmod silently dropping setuid, as the r7
reviewer's filesystem did. The host used for the fix keeps the bit."""
import os, sys, unittest
real = os.chmod
def chmod(path, mode, *args, **kwargs):
    real(path, mode & ~0o4000, *args, **kwargs)
os.chmod = chmod
sys.path.insert(0, "scripts/tests")
unittest.main(module="test_fleet_export", argv=["x", "-k", "unsupported"])
