"""R10-4 negative controls, run on disposable copies of scripts/.
Usage: python3 -I mutations.py <repository> <empty work directory>"""
import shutil
import subprocess
import sys
from pathlib import Path

repo, work = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve()
MUTATIONS = {
    "digest read again at execute time": (
        '                  "fixtures": self.fixtures_read,\n',
        '                  "fixtures": {**self.fixtures_read, "sha256": hashlib.sha256(\n'
        '                      Path(FIXTURE_PATH).read_bytes()).hexdigest()},\n'),
    "no fixture identity recorded": (
        '                  "fixtures": self.fixtures_read,\n', ''),
    "host path recorded outside the repository": (
        '        name = None\n', '        name = str(Path(path).resolve())\n'),
    "digest of the parsed document, not the bytes": (
        '"sha256": hashlib.sha256(source).hexdigest()',
        '"sha256": hashlib.sha256(json.dumps(json.loads(source)).encode()).hexdigest()'),
}
survived = []
for number, (label, (old, new)) in enumerate(MUTATIONS.items()):
    copy = work / f"m{number}"
    shutil.copytree(repo / "scripts", copy / "scripts")
    target = copy / "scripts/fleet_validate.py"
    text = target.read_text()
    assert text.count(old) == 1, label
    text = text.replace(old, new)
    if "FIXTURE_PATH" in new:  # the mutation needs the path preconditions was given
        anchor = '    return versions, fixtures, limits, small, fixture_identity('
        assert text.count(anchor) == 1
        text = text.replace(anchor, '    global FIXTURE_PATH\n'
                            '    FIXTURE_PATH = arguments.fixtures\n' + anchor)
    target.write_text(text)
    run = subprocess.run(
        [sys.executable, "-I", "-B", "-m", "unittest", "discover", "-s", "scripts/tests",
         "-p", "test_fleet_validation.py", "-k", "FixtureBindingTests"],
        cwd=copy, capture_output=True, text=True, timeout=300)
    print(f"--- {label}: exit {run.returncode}")
    print(run.stderr)
    if run.returncode == 0:
        survived.append(label)
print(f"survived: {survived}")
sys.exit(1 if survived else 0)
