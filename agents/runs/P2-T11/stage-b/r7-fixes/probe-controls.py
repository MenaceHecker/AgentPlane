import shutil, subprocess, sys, tempfile
from pathlib import Path
C = [
 ("signal handlers installed", '        previous = {number: signal.signal(number, self.handle) for number in self.CAUGHT}\n', '        previous = {}\n', "termination_signal"),
 ("creation defers signals (lost reply becomes unconfirmed)", '        if self.received and not self.depth and not self.closing:\n', '        if self.received and not self.closing:\n', "termination_signal"),
 ("cleanup ignores further signals", '        self.signals.closing = True\n        for channel', '        for channel', "further_signals"),
 ("label check", '        if labels.get(sandbox.LABEL) != record["label"] \\\n                or labels.get(f"{sandbox.LABEL}.execution") != record["execution"]:\n', '        if False:\n', "cannot_prove"),
 ("unlisted is not assumed when listing fails", '        if code or any(wanted', '        if any(wanted', "unreadable_daemon"),
 ("unanswered create is retained", '            if record["pending"]:\n', '            if False:\n', "killed_probe"),
 ("duplicate journal entries refused", 'or name in seen:', 'or False:', "cannot_be_trusted"),
 ("one run at a time", '            fcntl.flock(self.held, fcntl.LOCK_EX | fcntl.LOCK_NB)\n', '            pass\n', "cannot_be_trusted"),
 ("capture deadline", '        expiry = self.expiry = Expiry(seconds, channel.abort)\n', '        expiry = self.expiry = Expiry(seconds * 3600, channel.abort)\n', "midway"),
 ("abort kills the group", '                os.killpg(self.process.pid, signal.SIGKILL)\n', '                pass\n', "children_are_ended"),
]
for name, old, new, only in C:
    with tempfile.TemporaryDirectory() as tmp:
        copied = Path(tmp) / "scripts"
        shutil.copytree("scripts", copied, ignore=shutil.ignore_patterns("__pycache__"))
        target = copied / "fleet_validate.py"
        source = target.read_text()
        assert source.count(old) == 1, (name, source.count(old))
        target.write_text(source.replace(old, new))
        try:
            run = subprocess.run([sys.executable, "-I", "-m", "unittest", "discover", "-s", str(copied / "tests"),
                                  "-p", "test_fleet_validation.py", "-k", only], capture_output=True, text=True, timeout=300)
            ran = [l for l in run.stderr.splitlines() if l.startswith("Ran ")]
            print(f"{name}: {'DETECTED' if run.returncode else 'SURVIVED'} exit={run.returncode} {ran}", flush=True)
        except subprocess.TimeoutExpired:
            print(f"{name}: DETECTED (did not finish in 300 s)", flush=True)
