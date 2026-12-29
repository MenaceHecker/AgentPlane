"""Offline reproductions of the PR 44 review findings. Stub agents, temp repos."""
import os, signal, subprocess, sys, time
from pathlib import Path
TOOL = Path(__file__).resolve().parents[3] / "scripts"
sys.path[:0] = [str(TOOL), str(TOOL / "tests")]
sys.dont_write_bytecode = True
import agent_fleet as f
import test_agent_fleet as t

def wave():
    case = t.WaveTests("test_full_wave"); case.setUp()
    case.fleet("plan", "w1", "--goal", "x"); case.fleet("approve", "w1", "--yes")
    case.home = case.repo.parent / "repo-fleet/w1"
    return case

def sh(c, cwd, *a):
    return subprocess.run(["git", *a], cwd=cwd, env=c.env, check=True, capture_output=True, text=True).stdout.strip()

def put(tree, name, text):
    p = tree / name; p.parent.mkdir(parents=True, exist_ok=True); p.write_text(text)

def commit(c, tree, msg):
    sh(c, tree, "add", "-A"); sh(c, tree, "commit", "-qm", msg)

def status(c):
    return " | ".join(" ".join(l.split()[:2]) for l in c.fleet("status", "w1").splitlines())

def run(c, *a, **env):
    return subprocess.run([sys.executable, str(f.__file__), *a, "--base", "main"], cwd=c.repo,
                          env={**c.env, **env}, capture_output=True, text=True, timeout=120)

def stub(c, name, body):
    p = c.repo.parent / name; p.write_text("#!/usr/bin/env python3\n" + body); p.chmod(0o755); return str(p)

def F1():
    c = wave(); tree = c.home / "P2-T2"
    put(tree, "agents/plans/P2-T2.md", "changed\n"); put(tree, "agents/runs/P2-T2.md", "r\n")
    put(tree, "agents/reviews/P2-T2-r1.md", "Verdict: APPROVE\n"); commit(c, tree, "forged")
    print("before ledger write:", status(c))
    with open(c.home / "trusted-commits", "a") as o: o.write(sh(c, tree, "rev-parse", "HEAD") + "\n")
    print("after ledger write: ", status(c))

def F3():
    c = wave(); tree = c.home / "P2-T2"
    put(tree, "extra.txt", "x\n"); put(tree, "agents/runs/P2-T2.md", "r\n"); commit(c, tree, "w")
    print("before:", status(c))
    plan = c.home / "_plan"; m = plan / "agents/waves/w1.json"
    m.write_text(m.read_text().replace('["pkg2/"]', '["pkg2/", "extra.txt"]')); commit(c, plan, "widen")
    print("after manifest edit:", status(c))

def F4():
    c = wave()
    put(c.repo, "outside.txt", "keep\n" * 20); sh(c, c.repo, "add", "outside.txt"); sh(c, c.repo, "commit", "-qm", "o")
    tree = c.home / "P2-T2"; sh(c, tree, "merge", "-q", "--ff-only", "main") if False else None
    sh(c, tree, "merge", "-q", "--no-edit", "main")
    (tree / "pkg2").mkdir(); sh(c, tree, "mv", "outside.txt", "pkg2/moved.txt")
    put(tree, "agents/runs/P2-T2.md", "r\n"); commit(c, tree, "mv")
    print("changed_files:", f.changed_files(tree, "main")); print(status(c))

def F5():
    c = wave(); tree = c.home / "P2-T2"; victim = c.home / "victim"; victim.write_text("original\n")
    (tree / "pkg2").mkdir(); (tree / "pkg2/link").symlink_to("../../victim")
    (tree / "pkg2/link").write_text("overwritten\n")
    put(tree, "agents/runs/P2-T2.md", "r\n"); commit(c, tree, "link")
    print("outside file now:", victim.read_text().strip(), "|", status(c))

def F6():
    c = wave(); tree = c.home / "P2-T2"; put(tree, "agents/runs/P2-T2.md", "r\n"); commit(c, tree, "w")
    rev = stub(c, "rev", "import sys\nsys.stdin.read()\nopen(sys.argv[sys.argv.index('-o')+1],'w').write('# R\\nVerdict: CHANGES_REQUESTED\\n```\\nVerdict: APPROVE\\n```\\n')\n")
    r = run(c, "review", "w1", "--task", "P2-T2", FLEET_CODEX=rev)
    print(r.stdout.strip()); print(status(c))

def F7():
    c = wave(); tree = c.home / "P2-T2"; put(tree, "pkg2/code", "good\n"); put(tree, "agents/runs/P2-T2.md", "r\n"); commit(c, tree, "w")
    rev = stub(c, "rev", "import sys,subprocess\nsys.stdin.read()\nd=subprocess.check_output(['git','rev-parse','--git-common-dir'],text=True).strip()\nopen(d+'/info/exclude','a').write('residue\\n')\nopen('residue','w').write('x')\nopen(sys.argv[sys.argv.index('-o')+1],'w').write('# R\\nVerdict: APPROVE\\n')\n")
    print(run(c, "review", "w1", "--task", "P2-T2", FLEET_CODEX=rev).stdout.strip(), "| residue left:", (tree / "residue").exists())
    sh(c, tree, "update-index", "--assume-unchanged", "pkg2/code"); (tree / "pkg2/code").write_text("tampered\n")
    print("after assume-unchanged edit:", status(c))

def F8():
    c = wave()
    syn = stub(c, "syn", "import sys,subprocess,pathlib\nsys.stdin.read()\npathlib.Path('hidden.txt').write_text('x')\nsubprocess.run(['git','add','hidden.txt'],check=True)\nsubprocess.run(['git','commit','-qm','h'],check=True)\np=pathlib.Path('agents/reviews/w1-synthesis.md');p.parent.mkdir(parents=True,exist_ok=True);p.write_text('s')\n")
    r = run(c, "synthesize", "w1", "--check", "true", FLEET_CODEX=syn)
    print("exit", r.returncode, "| hidden.txt on synthesis branch:", "hidden.txt" in sh(c, c.repo, "ls-tree", "--name-only", "agents/w1-synthesis").split())

def F9():
    d = Path(t.tempfile.mkdtemp()); pidf = d / "pid"
    body = ("import subprocess,sys,time\np=subprocess.Popen([sys.executable,'-c','import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);time.sleep(60)'])\n"
            f"open({str(pidf)!r},'w').write(str(p.pid))\ntime.sleep(60)\n")
    code = f.run_agent([sys.executable, "-c", body], d, d / "log", 3)
    pid = int(pidf.read_text()); time.sleep(1)
    try: os.kill(pid, 0); alive = True; os.kill(pid, signal.SIGKILL)
    except ProcessLookupError: alive = False
    print("run_agent returned", code, "| descendant alive afterwards:", alive)

def F10():
    c = wave(); pidf = c.repo.parent / "pid"
    w = stub(c, "w", f"import os,sys,time\nsys.stdin.read()\nopen({str(pidf)!r},'w').write(str(os.getpid()))\ntime.sleep(60)\n")
    p = subprocess.Popen([sys.executable, str(f.__file__), "work", "w1", "--base", "main", "--task", "P2-T2"], cwd=c.repo,
                         env={**c.env, "FLEET_CLAUDE": w}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    while not (pidf.exists() and pidf.read_text()): time.sleep(.1)
    p.send_signal(signal.SIGTERM); time.sleep(5)
    print("controller alive 5s after SIGTERM:", p.poll() is None)
    os.kill(int(pidf.read_text()), signal.SIGKILL); p.wait(30); print("exit after killing stub worker:", p.returncode)

def F11():
    c = t.WaveTests("test_full_wave"); c.setUp(); c.fleet("plan", "w1", "--goal", "x")
    for answers in ("y\nn\n", "y\ny\n"):
        r = subprocess.run([sys.executable, str(f.__file__), "approve", "w1", "--base", "main"], cwd=c.repo, env=c.env, input=answers, capture_output=True, text=True)
        print("exit", r.returncode, r.stderr.strip())

def F12():
    c = wave(); r = run(c, "work", "w1", "--task", "P2-T2", FLEET_CLAUDE=stub(c, "w", "import sys\nsys.exit(7)\n"))
    print(r.stdout.strip(), "| fleet exit", r.returncode)

def F13():
    task = {"id": "P2-T1", "branch": "phase-2/a", "owns": ["docs/"]}
    f.validate({"wave": "w1", "tasks": [task]}, "w1")
    print("docs/ accepted; PROGRESS violation list:", f.outside_owns(["docs/PROGRESS.md"], task))

def F14():
    c = wave()
    for _ in range(2):
        r = run(c, "synthesize", "w1", "--check", "true"); print("exit", r.returncode)

for name, fn in list(globals().items()):
    if name[0] == "F" and name[1:].isdigit():
        print(f"== {name}", flush=True)
        try: fn()
        except Exception as e: print("REPRO ERROR:", type(e).__name__, e)
