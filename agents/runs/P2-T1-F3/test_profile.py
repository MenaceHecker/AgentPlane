"""Controls for the P2-T1-F3 profiling runner and scaling generator. Standard library only.

Run: python3 -B -I -m unittest discover -s agents/runs/P2-T1-F3 -p 'test_profile.py' -v

Every control uses temporary Git repos and harmless temporary subprocesses. No real secret or
scanner is involved. Each test names the way a broken runner would still look successful.
"""

import importlib.util
import json
import os
import signal
import subprocess
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))


def load(name, filename):
    spec = importlib.util.spec_from_file_location(name, os.path.join(HERE, filename))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def load_json(path):
    with open(path) as f:
        return json.load(f)


P = load("agentplane_profile", "profile.py")
S = load("agentplane_scaling", "scaling.py")


def sh(cwd, *argv):
    subprocess.run(argv, cwd=cwd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def make_repo(root, name="repo"):
    repo = os.path.join(root, name)
    os.makedirs(os.path.join(repo, "scripts"))
    for rel, body in (("scripts/scan_secrets.py", "# scanner\n"), ("Makefile", "all:\n"), ("a.txt", "a\n"), ("dir/b.txt", "b\n")):
        p = os.path.join(repo, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(body)
    sh(repo, "git", "init", "-q")
    sh(repo, "git", "config", "user.email", "t@example.invalid")
    sh(repo, "git", "config", "user.name", "t")
    sh(repo, "git", "add", "-A")
    sh(repo, "git", "commit", "-q", "-m", "init")
    return repo


class Base(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = os.path.realpath(self._tmp.name)
        self.repo = make_repo(self.root)
        self.out = os.path.join(self.root, "evidence")
        self.addCleanup(self._tmp.cleanup)

    def run_stages(self, stages, repeats=1):
        return P.run_profile(self.repo, self.out, repeats, stages=stages, stage_timeout=30)


class StageVerdicts(Base):
    def test_all_success_is_ok_and_retains_every_stage(self):
        r = self.run_stages((("one", ("true",)), ("two", ("sh", "-c", "echo hi"))), repeats=2)
        self.assertTrue(r["ok"], r["failures"])
        self.assertEqual([s["name"] for run in r["runs"] for s in run["stages"]], ["one", "two", "one", "two"])
        for run in r["runs"]:
            for s in run["stages"]:
                self.assertEqual(s["exit"], 0)
                self.assertGreaterEqual(s["seconds"], 0)
                self.assertTrue(os.path.isfile(os.path.join(self.out, s["output_file"])))
        self.assertTrue(os.path.isfile(os.path.join(self.out, "results.json")))

    def test_nonzero_stage_amid_successes_fails_run_but_is_retained_and_later_stages_run(self):
        stages = (("ok1", ("true",)), ("bad", ("sh", "-c", "echo nope; sleep 0.2; exit 7")), ("ok2", ("sh", "-c", "echo after")))
        r = self.run_stages(stages)
        self.assertFalse(r["ok"])
        got = {s["name"]: s for s in r["runs"][0]["stages"]}
        self.assertEqual(got["bad"]["exit"], 7)
        self.assertGreaterEqual(got["bad"]["seconds"], 0.2)
        self.assertEqual(got["ok2"]["exit"], 0, "diagnosis of later stages is permitted")
        with open(os.path.join(self.out, got["bad"]["output_file"])) as f:
            self.assertIn("nope", f.read())
        self.assertTrue(any("exited 7" in x for x in r["failures"]))
        saved = load_json(os.path.join(self.out, "results.json"))
        self.assertFalse(saved["ok"])

    def test_missing_executable_is_a_failed_stage_not_a_success(self):
        r = self.run_stages((("missing", ("/nonexistent/agentplane-no-such-tool",)), ("ok", ("true",))))
        self.assertFalse(r["ok"])
        s = r["runs"][0]["stages"][0]
        self.assertIsNone(s["exit"])
        self.assertIn("cannot start", s["error"])
        self.assertEqual(r["runs"][0]["stages"][1]["exit"], 0)

    def test_stage_left_descendant_is_flagged_failed_and_collected(self):
        pidfile = os.path.join(self.root, "grandchild.pid")
        script = "sleep 60 & echo $! > %s; exit 0" % pidfile
        r = self.run_stages((("leaky", ("sh", "-c", script)),))
        self.assertFalse(r["ok"])
        self.assertTrue(r["runs"][0]["stages"][0]["leaked_descendants"])
        pid = int(open(pidfile).read())
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_private_temp_residue_fails_the_run_and_is_removed(self):
        r = self.run_stages((("residue", ("sh", "-c", 'mkdir "$TMPDIR/left-behind"')),))
        self.assertFalse(r["ok"])
        self.assertEqual(r["runs"][0]["stages"][0]["tmp_residue"], ["left-behind"])
        self.assertFalse([d for d in os.listdir(self.out) if d.startswith("profile-tmp-")], "private temp must be gone")

    def test_timeout_stops_the_stage_and_fails(self):
        r = P.run_profile(self.repo, self.out, 1, stages=(("slow", ("sleep", "30")),), stage_timeout=0.3)
        s = r["runs"][0]["stages"][0]
        self.assertFalse(r["ok"])
        self.assertTrue(s["timed_out"])
        self.assertLess(s["seconds"], 10)


class Interrupts(Base):
    def setUp(self):
        super().setUp()
        # A job started in the background inherits SIGINT as ignored, and Python then installs no
        # KeyboardInterrupt handler; make the controls independent of how the suite was launched.
        previous = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, previous)

    def test_interrupt_collects_the_child_and_its_descendant(self):
        pidfile = os.path.join(self.root, "child.pids")
        script = "sleep 60 & echo $$ $! > %s; wait" % pidfile
        raw = os.path.join(self.root, "raw")

        def send():
            for _ in range(200):
                if os.path.exists(pidfile) and open(pidfile).read().strip().count(" ") == 1:
                    break
                time.sleep(0.02)
            os.kill(os.getpid(), signal.SIGINT)

        t = threading.Thread(target=send)
        t.start()
        try:
            with self.assertRaises(KeyboardInterrupt):
                P.run_stage(("sh", "-c", script), self.repo, dict(os.environ), raw, 60)
        finally:
            t.join()
        shell_pid, sleep_pid = (int(x) for x in open(pidfile).read().split())
        for pid in (shell_pid, sleep_pid):
            with self.assertRaises(ProcessLookupError, msg="pid %d must be collected" % pid):
                os.kill(pid, 0)

    def test_interrupt_in_run_profile_writes_partial_failed_results_and_cleans_temp(self):
        pidfile = os.path.join(self.root, "c.pid")

        def send():
            for _ in range(200):
                if os.path.exists(pidfile) and open(pidfile).read().strip():
                    break
                time.sleep(0.02)
            os.kill(os.getpid(), signal.SIGINT)

        t = threading.Thread(target=send)
        t.start()
        try:
            with self.assertRaises(KeyboardInterrupt):
                P.run_profile(self.repo, self.out, 1, stages=(("hang", ("sh", "-c", "echo $$ > %s; sleep 60" % pidfile)),), stage_timeout=60)
        finally:
            t.join()
        saved = load_json(os.path.join(self.out, "results.json"))
        self.assertFalse(saved["ok"])
        self.assertIn("interrupted", saved["status"])
        self.assertFalse([d for d in os.listdir(self.out) if d.startswith("profile-tmp-")])
        with self.assertRaises(ProcessLookupError):
            os.kill(int(open(pidfile).read()), 0)


class Integrity(Base):
    def test_failed_output_write_cannot_yield_success(self):
        with mock.patch.object(P, "write_text_atomic", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.run_stages((("one", ("true",)),))

    def test_failed_write_of_stage_output_fails_via_cli_with_nonzero_exit(self):
        with mock.patch.object(P, "write_text_atomic", side_effect=OSError("disk full")):
            rc = P.main(["--repo", self.repo, "--output-dir", self.out, "--repeats", "1"])
        self.assertEqual(rc, 1)

    def test_unexpected_source_mutation_fails_and_stops_further_stages(self):
        touch = ("sh", "-c", "echo '# changed' >> scripts/scan_secrets.py")
        r = self.run_stages((("mutate", touch), ("later", ("true",))))
        self.assertFalse(r["ok"])
        s = r["runs"][0]["stages"]
        self.assertEqual(len(s), 1, "no further stage may run on a mutated tree")
        self.assertEqual(s[0]["source_changed"], ["scripts/scan_secrets.py"])
        self.assertEqual(r["status"], "aborted-source-mutation")

    def test_new_untracked_file_in_checkout_counts_as_mutation(self):
        r = self.run_stages((("creates", ("sh", "-c", "echo x > stray.txt")), ("later", ("true",))))
        self.assertFalse(r["ok"])
        self.assertFalse(r["runs"][0]["stages"][0]["tree_clean"])

    def test_modified_tracked_content_changes_inventory_hash(self):
        r = self.run_stages((("edit", ("sh", "-c", "echo more >> a.txt")),))
        self.assertFalse(r["ok"])
        self.assertFalse(r["runs"][0]["stages"][0]["inventory_matches"])

    def test_incomplete_inventory_missing_tracked_file_is_refused(self):
        os.unlink(os.path.join(self.repo, "a.txt"))
        with self.assertRaises(P.InventoryError):
            P.inventory(self.repo)

    def test_inventory_count_mismatch_is_refused(self):
        paths = P.tracked_paths(self.repo)[:-1]
        with self.assertRaises(P.InventoryError):
            P.inventory(self.repo, paths=paths)

    def test_dirty_checkout_is_refused_before_any_stage(self):
        with open(os.path.join(self.repo, "a.txt"), "a") as f:
            f.write("dirty\n")
        with self.assertRaises(P.ProfileError):
            self.run_stages((("one", ("true",)),))
        self.assertFalse(os.path.exists(os.path.join(self.out, "results.json")))

    def test_output_inside_the_checkout_is_refused(self):
        with self.assertRaises(P.ProfileError):
            P.run_profile(self.repo, os.path.join(self.repo, "evidence"), 1, stages=(("one", ("true",)),))

    def test_nonempty_output_dir_and_relative_paths_are_refused(self):
        os.makedirs(self.out)
        open(os.path.join(self.out, "x"), "w").close()
        with self.assertRaises(P.ProfileError):
            self.run_stages((("one", ("true",)),))
        with self.assertRaises(P.ProfileError):
            P.run_profile("relative/repo", self.out, 1)

    def test_results_do_not_use_scanner_file_names_as_json_keys(self):
        r = self.run_stages((("one", ("true",)),))
        text = open(os.path.join(self.out, "results.json")).read()
        self.assertNotIn('"scripts/scan_secrets.py":', text, "file names next to hashes trip the repo's own generic-api-key rule")
        self.assertIn({"path": "scripts/scan_secrets.py", "sha256": P.sha256_bytes(b"# scanner\n")}, r["source_hashes_before_run"])
        self.assertEqual(r["source_hashes_before_run"], r["source_hashes_after_run"])

    def test_output_dir_is_private(self):
        self.run_stages((("one", ("true",)),))
        self.assertEqual(os.stat(self.out).st_mode & 0o777, 0o700)

    def test_inventory_records_counts_bytes_and_escapes_odd_names(self):
        odd = os.path.join(self.repo, "we ird\tname")
        with open(odd, "w") as f:
            f.write("zz")
        sh(self.repo, "git", "add", "--", "we ird\tname")
        sh(self.repo, "git", "commit", "-q", "-m", "odd")
        inv = P.inventory(self.repo)
        self.assertEqual(inv["total_paths"], 5)
        self.assertEqual(inv["regular_files"], 5)
        self.assertIn("we ird\tname", [e["path"] for e in inv["entries"]])
        text = json.dumps({"entries": inv["entries"]})
        self.assertNotIn("\t", text, "control characters must be JSON-escaped")
        self.assertEqual(sum(inv["size_distribution_ge_bytes"].values()), 5)

    def test_symlink_is_hashed_by_target_not_followed(self):
        os.symlink("a.txt", os.path.join(self.repo, "link"))
        sh(self.repo, "git", "add", "link")
        sh(self.repo, "git", "commit", "-q", "-m", "link")
        inv = {e["path"]: e for e in P.inventory(self.repo)["entries"]}
        self.assertEqual(inv["link"]["kind"], "symlink")
        self.assertEqual(inv["link"]["sha256"], P.sha256_bytes(b"a.txt"))

    def test_compare_inventories_reports_every_kind_of_difference(self):
        a = P.run_profile(self.repo, self.out, 1, stages=(("one", ("true",)),))
        clone = os.path.join(self.root, "clone")
        sh(self.root, "git", "clone", "-q", "--no-hardlinks", self.repo, clone)
        out2 = os.path.join(self.root, "evidence2")
        P.run_profile(clone, out2, 1, stages=(("one", ("true",)),))
        same = P.compare_inventories(os.path.join(self.out, "inventory.json"), os.path.join(out2, "inventory.json"))
        self.assertTrue(same["identical"], same)
        self.assertTrue(a["ok"])
        with open(os.path.join(clone, "a.txt"), "a") as f:
            f.write("changed\n")
        sh(clone, "git", "commit", "-q", "-am", "edit")
        os.unlink(os.path.join(clone, "dir/b.txt"))
        sh(clone, "git", "rm", "-q", "--cached", "dir/b.txt")
        sh(clone, "git", "commit", "-q", "-m", "rm")
        out3 = os.path.join(self.root, "evidence3")
        P.run_profile(clone, out3, 1, stages=(("one", ("true",)),))
        diff = P.compare_inventories(os.path.join(self.out, "inventory.json"), os.path.join(out3, "inventory.json"))
        self.assertFalse(diff["identical"])
        self.assertEqual(diff["only_in_first"], ["dir/b.txt"])
        self.assertEqual(diff["content_or_mode_differs"], ["a.txt"])

    def test_output_redacts_checkout_path(self):
        r = self.run_stages((("pwd", ("pwd",)),))
        with open(os.path.join(self.out, r["runs"][0]["stages"][0]["output_file"])) as f:
            text = f.read()
        self.assertNotIn(self.repo, text)
        self.assertIn("<REPO>", text)

    def test_default_stages_are_exactly_the_four_ci_commands(self):
        self.assertEqual(
            [a for _, a in P.STAGES],
            [("gitleaks", "git", "--redact", "--no-banner", "--log-opts=--all", "."), ("make", "secrets"), ("make", "secrets-history"), ("make", "secrets-selftest")],
        )

    def test_refs_inventory_counts_reachable_commits(self):
        refs = P.refs_inventory(self.repo)
        self.assertEqual(refs["commits_reachable_from_all_refs"], 1)
        self.assertEqual(len(refs["refs"]), refs["ref_count"])


class ScalingCorpus(unittest.TestCase):
    def test_corpus_is_deterministic_and_counts_are_exact(self):
        with tempfile.TemporaryDirectory() as d:
            a, b = os.path.join(d, "a"), os.path.join(d, "b")
            ma = S.write_corpus(a, 100)
            mb = S.write_corpus(b, 100)
            self.assertEqual(ma, mb)
            self.assertEqual(ma["files"], 100)
            self.assertEqual(len(ma["entries"]), 100)
            self.assertEqual(sum(1 for _, _, fs in os.walk(a) for _ in fs), 100)
            self.assertEqual(ma["template_sha256"], P.sha256_bytes(S.TEMPLATE))
            self.assertEqual(len({e["sha256"] for e in ma["entries"]}), 1, "constant content; only count varies")

    def test_sizes_are_the_planned_three_and_template_is_harmless(self):
        self.assertEqual(S.SIZES, (100, 500, 1000))
        text = S.TEMPLATE.decode()
        for needle in ("key", "token", "secret", "password", "BEGIN"):
            self.assertNotIn(needle, text.lower() if needle != "BEGIN" else text)

    def test_refuses_to_reuse_a_nonempty_directory(self):
        with tempfile.TemporaryDirectory() as d:
            open(os.path.join(d, "x"), "w").close()
            with self.assertRaises(S.ScalingError):
                S.write_corpus(d, 5)

    def test_scanner_copy_is_byte_identical_or_refused(self):
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "src")
            os.makedirs(os.path.join(src, "scripts"))
            for rel in S.SCANNER_FILES:
                os.makedirs(os.path.dirname(os.path.join(src, rel)), exist_ok=True)
                with open(os.path.join(src, rel), "w") as f:
                    f.write("x " + rel)
            dst = os.path.join(d, "dst")
            os.makedirs(dst)
            hashes = S.copy_scanner(src, dst)
            for rel in S.SCANNER_FILES:
                self.assertEqual(hashes[rel], P.sha256_file(os.path.join(dst, rel)))
            with open(os.path.join(dst, S.SCANNER_FILES[0]), "a") as f:
                f.write("tamper")
            with self.assertRaises(S.ScalingError):
                S.verify_scanner(src, dst)


if __name__ == "__main__":
    unittest.main()
