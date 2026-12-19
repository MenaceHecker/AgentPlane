"""Time five single-file detector launches with the production flags (diagnostic; stdlib only).
Run: python3 -B -I single-invocation-probe.py   (gitleaks on PATH). Uses a private temp file."""
import subprocess, tempfile, time, os
FLAGS = ["--redact", "-v", "--no-banner", "--log-level", "warn", "--exit-code", "1"]
with tempfile.TemporaryDirectory() as d:
    f = os.path.join(d, "a.txt")
    open(f, "w").write("hello\n")
    for i in range(1, 6):
        t = time.monotonic()
        r = subprocess.run(["gitleaks", "dir"] + FLAGS + [f], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        print("launch=%d exit=%d seconds=%.3f" % (i, r.returncode, time.monotonic() - t))
