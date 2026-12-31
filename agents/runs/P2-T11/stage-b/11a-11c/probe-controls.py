import shutil, subprocess, sys, tempfile
from pathlib import Path
CONTROLS = [
    ("acknowledgment", "fleet_validate.py", "    if not arguments.ack_owner_docker:\n", "    if False:\n", "acknowledgment"),
    ("owner approval of limits", "fleet_validate.py", "    if not approved:\n", "    if False:\n", "committed_proposal"),
    ("release-time end of stream", "fleet_validate.py", "                exporter.end_of_stream(channel.stream)\n", "                pass\n", "failed_expectation"),
    ("ownership label on removal", "fleet_validate.py", '!= record["execution"]:\n', '!= record["execution"] and False:\n', "not_provably_ours"),
    ("local context", "fleet_validate.py", '        if not host.startswith("unix://"):\n', "        if False:\n", "remote_context"),
    ("retained reported as pass", "fleet_validate.py", "passed=not error and not self.owned and", "passed=not error and", "leftover"),
]
for name, target, old, new, only in CONTROLS:
    with tempfile.TemporaryDirectory() as tmp:
        copied = Path(tmp) / "scripts"
        shutil.copytree("scripts", copied, ignore=shutil.ignore_patterns("__pycache__"))
        source = (copied / target).read_text()
        assert source.count(old) == 1, name
        (copied / target).write_text(source.replace(old, new))
        run = subprocess.run([sys.executable, "-I", "-m", "unittest", "discover", "-s", str(copied / "tests"),
                              "-p", "test_fleet_validation.py", "-k", only], capture_output=True, text=True, timeout=600)
        ran = [l for l in run.stderr.splitlines() if l.startswith("Ran ")]
        print(f"{name}: {'DETECTED' if run.returncode else 'SURVIVED'} exit={run.returncode} {ran}")
