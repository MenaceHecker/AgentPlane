"""R11-1 negative controls, run on disposable copies of scripts/.
Usage: python3 -I mutations.py <repository> <empty work directory>"""
import shutil
import subprocess
import sys
from pathlib import Path

repo, work = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve()
PROBE = "scripts/fleet_validate.py"
RECORD = '                  "policy": self.inputs_read.get("policy"),\n'
MUTATIONS = {
    "--policy option restored": [(
        '    again = modes.add_parser("export-probe-recover")\n',
        '    probe.add_argument("--policy")\n'
        '    again = modes.add_parser("export-probe-recover")\n')],
    "digest read again at execute time": [(
        RECORD,
        '                  "policy": {**self.inputs_read["policy"], "sha256": hashlib.sha256(\n'
        '                      USED.read_bytes()).hexdigest()},\n'),
        ('        policy = policy_file.read_bytes()  # one read: hashed and parsed\n',
         '        global USED\n        USED = policy_file\n'
         '        policy = policy_file.read_bytes()  # one read: hashed and parsed\n')],
    "repository default recorded instead of the parsed file": [(
        '"policy": input_identity(policy_file, policy)}',
        '"policy": input_identity(POLICY, POLICY.read_bytes())}')],
    "parsed from a second read": [(
        '        limits, approved = sandbox.parse_policy(policy)\n',
        '        limits, approved = sandbox.parse_policy(policy_file.read_bytes())\n')],
    "external host path recorded": [(
        '        name = None\n', '        name = str(Path(path).resolve())\n')],
    "no policy identity recorded": [(RECORD, '')],
}
survived = []
for number, (label, edits) in enumerate(MUTATIONS.items()):
    copy = work / f"m{number}"
    shutil.copytree(repo / "scripts", copy / "scripts")
    target = copy / PROBE
    text = target.read_text()
    for old, new in edits:
        assert text.count(old) == 1, label
        text = text.replace(old, new)
    target.write_text(text)
    run = subprocess.run(
        [sys.executable, "-I", "-B", "-m", "unittest", "discover", "-s", "scripts/tests",
         "-p", "test_fleet_validation.py", "-k", "PolicyBindingTests"],
        cwd=copy, capture_output=True, text=True, timeout=600)
    print(f"--- {label}: exit {run.returncode}")
    print(run.stderr)
    if run.returncode == 0:
        survived.append(label)
print(f"survived: {survived}")
sys.exit(1 if survived else 0)
