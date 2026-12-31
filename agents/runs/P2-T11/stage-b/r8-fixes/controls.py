import shutil, subprocess, sys, tempfile
from pathlib import Path
C = [
 ("removed records still reconciled", "    ledger.owned = intents(arguments.evidence)\n", "    ledger.owned = journaled(arguments.evidence)\n", "forged_removal"),
 ("removal needs a create reply", '            require(not entry["pending"],\n', '            require(True,\n', "before_any_create_reply"),
 ("no second removal", 'require(not entry["removed"], f"{record[\'removed\']!r} is removed twice")', 'pass', "impossible_and_malformed"),
 ("one reply per create", 'require(entry["pending"] and not entry["removed"], f"second reply for {name!r}")', 'pass', "impossible_and_malformed"),
 ("discovered create is recorded", '                self.log("journal.jsonl", {"created": name, "id": record["id"]})\n', '', "killed_probe"),
 ("confirmed removal is not logged again", '        if not record.get("removed"):', '        if True:', "forged_removal"),
 ("torn line set aside", '    drop_torn_line(arguments.evidence)\n', '', "torn_line"),
 ("exact event shapes", 'require(isinstance(record, dict) and set(record) in EVENTS, "unknown event")', 'require(isinstance(record, dict), "unknown event")', "impossible_and_malformed"),
 ("names never reused", 'next(self.numbers)', 'len(self.owned)', "late_in_the_run"),
]
for name, old, new, only in C:
    with tempfile.TemporaryDirectory() as tmp:
        copied = Path(tmp) / "scripts"
        shutil.copytree("scripts", copied, ignore=shutil.ignore_patterns("__pycache__"))
        target = copied / "fleet_validate.py"
        source = target.read_text()
        assert source.count(old) == 1, (name, source.count(old))
        target.write_text(source.replace(old, new))
        run = subprocess.run([sys.executable, "-I", "-m", "unittest", "discover", "-s", str(copied / "tests"),
                              "-p", "test_fleet_validation.py", "-k", only], capture_output=True, text=True, timeout=300)
        ran = [l for l in run.stderr.splitlines() if l.startswith("Ran ")]
        print(f"{name}: {'DETECTED' if run.returncode else 'SURVIVED'} exit={run.returncode} {ran}", flush=True)
