#!/usr/bin/env python3
"""Focused mutation controls for scripts/scan_secrets.py and its tests (P2-T1-F4).

Each mutant is applied to a COPY of scripts/ in a private temp directory (the real files are never
edited), compiled, and run against the NAMED tests chosen for it (unittest -k, substring match).
A mutant is detected when the run exits non-zero and at least one selected test FAILs or ERRORs.
Every mutant keeps: the exact patch (unified diff), the selected test names, the full output and the
exit status, under --out. The unmutated full suite runs first and last; source hashes are compared.

Run:  python3 -B -I mutation_controls.py --out DIR [--only SUBSTRING ...] [--no-baseline]
Needs the pinned gitleaks on PATH. Each mutant runs in its own session; a hung one is stopped by
killing that session's process group after TIMEOUT seconds (never by process name).
"""
import difflib
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
SCANNER = "scripts/scan_secrets.py"
TIMEOUT = 900

# (name, old, new, [named tests])
M = []

# Mutants reported honestly as REDUNDANT rather than failures of the controls: with the mutation the
# behaviour cannot change because another, independent mechanism enforces the same bound (reason given).
REDUNDANT = {
    "admit a fifth materialized snapshot (cap alone; the worker bound and re-scan priority also hold it)":
        "a group only starts when a worker is free, and re-scans (which hold snapshots) are queued ahead of new groups, so "
        "live snapshots never exceed running children; the cap is defense in depth. The compound mutant below removes both.",
}


def mutant(name, old, new, tests):
    M.append((name, old, new, tests))


mutant("drop a member from every batch",
       "group = Group(list(members))", "group = Group(list(members)[1:])",
       ["test_exact_membership_working_tree_bytes", "test_thirty_two_files_form_one_full_batch", "test_a_real_clean_batch_is_counted"])
mutant("change the bytes copied into the snapshot",
       "view = memoryview(chunk)", "view = memoryview(chunk[:-1] + b'X' if chunk else chunk)",
       ["test_exact_membership_working_tree_bytes", "test_a_clean_batch_completes_every_member"])
mutant("reset the sticky failure after clean diagnostics",
       "result.group_failures += 1   # sticky: nothing that follows can clear it", "pass",
       ["test_a_batch_finding_that_no_rescan_reproduces_still_fails_the_scan"])
mutant("do not report a batch failure that no re-scan reproduced",
       "            if group.diag_findings == 0:\n                result.unattributed += 1", "            if False:\n                result.unattributed += 1",
       ["test_a_batch_finding_that_no_rescan_reproduces_still_fails_the_scan"])
mutant("a clean batch resets earlier failures",
       "            else:\n                result.scanned += count\n            release_group(group)",
       "            else:\n                result.scanned += count\n                result.group_failures = 0\n                result.errors = 0\n            release_group(group)",
       ["test_a_batch_finding_no_rescan_reproduces_is_not_cleared_by_later_clean_batches", "test_a_batch_error_is_not_cleared_by_later_clean_batches"])
mutant("count an errored batch as completed",
       "        else:\n            result.errors += 1\n            result.incomplete += count\n            release_group(group)\n\n    def conclude(run, status):",
       "        else:\n            result.errors += 1\n            result.scanned += count\n            release_group(group)\n\n    def conclude(run, status):",
       ["test_a_detector_error_for_a_batch_is_an_error_not_a_pass", "test_a_batch_killed_by_a_signal_or_exit_126"])
mutant("admit a fifth detector child",
       "while pending and len(active) < max_workers:", "while pending and len(active) <= max_workers:",
       ["test_at_most_four_detector_children_and_four_snapshots", "test_exactly_four_children_run_at_once"])
mutant("admit a fifth materialized snapshot (cap alone; the worker bound and re-scan priority also hold it)",
       'if task.kind != "group" or len(live) < MAX_SNAPSHOTS:', 'if task.kind != "group" or len(live) < MAX_SNAPSHOTS + 4:',
       ["test_failing_batches_keep_both_bounds", "test_at_most_four_detector_children_and_four_snapshots"])
mutant("admit a fifth materialized snapshot (no cap AND re-scans queued behind new batches)",
       [('if task.kind != "group" or len(live) < MAX_SNAPSHOTS:', 'if True:'),
        ("pending.appendleft(Task(member, head + [member]", "pending.append(Task(member, head + [member]")], None,
       ["test_failing_batches_keep_both_bounds", "test_at_most_four_detector_children_and_four_snapshots"])
mutant("ignore a snapshot preparation failure",
       "            except BatchPrepError as exc:\n                result.errors += 1\n", "            except BatchPrepError as exc:\n",
       ["test_a_source_that_cannot_be_read_during_the_copy", "test_a_source_that_changes_between_inventory_and_copy", "test_a_source_replaced_by_a_symlink"])
mutant("accept a clean exit that printed a warning",
       "            if run.captured or run.dropped:\n                problems.insert", "            if False:\n                problems.insert",
       ["test_diagnostics_printed_on_a_clean_exit_are_an_error"])
mutant("do not check the snapshot after the detector ran",
       "problems = verify_snapshot(group) if status in (0, 1) else []", "problems = []",
       ["test_a_snapshot_changed_while_the_detector_ran", "test_a_tampered_snapshot_beside_a_finding", "test_a_snapshot_file_the_detector_cannot_read"])
mutant("bypass the parent-directory fallback",
       "p.lower() not in PRUNABLE_PARENTS for p in parts[:-1]", "True for p in parts[:-1]",
       ["test_directories_a_walk_could_prune", "test_directories_a_walk_prunes_but_a_per_file_scan_does_not_are_scanned", "test_findings_are_identical_to_the_per_file_route"])
mutant("let a dotted parent directory be batched",
       'PARENT_NAME = re.compile(r"[A-Za-z0-9_-]+\\Z")', 'PARENT_NAME = re.compile(r"[A-Za-z0-9_.-]+\\Z")',
       ["test_names_that_could_change_detector_parsing", "test_a_text_file_under_a_directory_that_looks_like_an_excluded_file"])
mutant("bypass the GITLEAKS_CONFIG fallback",
       "        if os.environ.get(var):", "        if False:",
       ["test_each_configuration_source_keeps_the_original_route", "test_every_active_configuration_keeps_the_original_route",
        "test_gitleaks_config_from_the_environment_governs", "test_gitleaks_config_toml_content_from_the_environment"])
mutant("bypass the root config file fallback",
       "        if name in tracked or os.path.lexists(os.path.join(root, name)):", "        if False:",
       ["test_a_root_config_or_ignore_file_tracked_untracked_or_deleted", "test_root_config_and_ignore_files_keep_the_original_route",
        "test_a_root_gitleaksignore_suppresses_exactly_its_fingerprints"])
mutant("ignore the byte budget",
       'or state["bytes"] + size > BATCH_MAX_BYTES', "or False",
       ["test_the_byte_budget_splits_batches"])
mutant("ignore the path-byte budget",
       'or state["pbytes"] + pbytes > BATCH_MAX_PATH_BYTES):', "or False):",
       ["test_the_path_budget_splits_batches"])
mutant("allow one file too many in a batch",
       'len(state["members"]) + 1 > BATCH_MAX_FILES', 'len(state["members"]) > BATCH_MAX_FILES',
       ["test_thirty_two_files_form_one_full_batch", "test_thirty_three_files_leave_one_for_the_original_route", "test_sixty_four_and_sixty_five_files"])
mutant("batch a lone file",
       "        if len(members) >= 2:", "        if len(members) >= 1:",
       ["test_one_file_is_not_a_batch", "test_thirty_three_files_leave_one_for_the_original_route"])
mutant("batch oversized files",
       'if size > BATCH_MAX_BYTES or os.path.basename(path) == "go.sum":', 'if os.path.basename(path) == "go.sum":',
       ["test_the_byte_and_path_budgets_decide_eligibility", "test_the_byte_budget_splits_batches"])
mutant("merge names that differ only by case into one snapshot",
       'if key in state["keys"]:', "if False:",
       ["test_names_that_differ_only_by_case"])
mutant("leave the snapshot behind",
       "problem = remove_checked(group.snapshot_root) if group.snapshot_root else None", "problem = None",
       ["test_the_snapshot_is_removed_after_a_scan", "test_a_snapshot_is_removed_as_soon_as_its_last_reader_finishes", "test_a_silent_removal_that_leaves_the_snapshot"])
mutant("suppress a snapshot removal failure",
       "        if problem:\n            guard.cleanup_failures += 1", "        if False:\n            guard.cleanup_failures += 1",
       ["test_a_snapshot_removal_failure_is_reported_and_fails_the_scan", "test_a_silent_removal_that_leaves_the_snapshot"])
mutant("remove snapshots before collecting children",
       "        guard.uncollected += stop_and_collect(active)\n        for group in list(live):   # only after every child is collected and its handles closed\n            release_group(group)\n",
       "        for group in list(live):\n            release_group(group)\n        guard.uncollected += stop_and_collect(active)\n",
       ["test_children_are_collected_before_any_snapshot_is_removed"])
mutant("register the snapshot only after it was prepared",
       "            live.append(group)   # registered BEFORE the directory exists: cleanup always knows it\n            result.peak_snapshots = max(result.peak_snapshots, len(live))\n            try:\n                materialize(group, identity, checkout, guard)\n",
       "            result.peak_snapshots = max(result.peak_snapshots, len(live) + 1)\n            try:\n                materialize(group, identity, checkout, guard)\n                live.append(group)\n",
       ["test_a_signal_during_preparation_removes_the_partial_snapshot", "test_a_signal_while_the_snapshot_directory_is_created_is_cleaned"])
mutant("suppress a raised report write failure",
       "            self.stream.write(data)\n        except (OSError, ValueError):\n            self.failed = True",
       "            self.stream.write(data)\n        except (OSError, ValueError):\n            pass",
       ["test_a_report_write_failure_fails_the_scan"])
mutant("suppress a raised report flush failure",
       "            self.stream.flush()\n        except (OSError, ValueError):\n            self.failed = True",
       "            self.stream.flush()\n        except (OSError, ValueError):\n            pass",
       ["test_a_report_flush_failure_fails_the_scan"])
mutant("treat the root and nested go.sum alike",
       'if path == "go.sum" else path', "if True else path",
       ["test_a_nested_go_sum_is_scanned_in_full", "test_a_nested_go_sum_is_scanned_in_full_and_the_checksum_line_is_not_exempt"])
mutant("let detector output forge a scanner status line",
       'chunk = OWNED_LINE.sub(b"| ", chunk)', "chunk = chunk",
       ["test_detector_output_cannot_forge_a_status_line_in_a_batch", "test_detector_text_cannot_start_a_scanner_status_line"])
mutant("re-scan members outside their snapshot",
       "kind=\"diag\", group=group, cwd=group.snapshot_root))", "kind=\"diag\", group=group, cwd=None))",
       ["test_a_finding_in_a_batch_fails_and_is_attributed_to_its_member_only", "test_a_real_clean_batch_is_counted_and_a_real_finding"])
mutant("do not start a batch inside its snapshot",
       'spawn(task.argv, task.stdin_path, wfd, **({"cwd": cwd} if cwd else {}))', "spawn(task.argv, task.stdin_path, wfd)",
       ["test_the_snapshot_is_a_private_regular_copy", "test_a_real_clean_batch_is_counted"])
mutant("do not resolve the detector before changing directory",
       "    exe = resolve_executable(detector[0])", "    exe = detector[0]",
       ["test_a_relative_path_entry_cannot_select_a_program_inside_the_snapshot", "test_a_clean_context_resolves_the_detector_to_an_absolute_path"])
mutant("skip the input accounting check",
       "    if result.scanned + result.incomplete != result.inputs:", "    if False:",
       ["test_an_input_missing_from_every_task_fails_the_scan"])
mutant("never attribute a batch finding to its member",
       "                if status == 1:\n                    task.group.diag_findings += 1\n", "                pass\n",
       ["test_a_finding_in_a_batch_fails_and_is_attributed_to_its_member_only", "test_a_batch_finding_that_no_rescan_reproduces"])
mutant("treat a failed re-scan as complete",
       "        else:\n            result.errors += 1\n            result.incomplete += 1\n            if task.kind == \"diag\":",
       "        else:\n            result.scanned += 1\n            if task.kind == \"diag\":",
       ["test_a_failing_rescan_cannot_turn_the_batch_failure_into_success_and_is_counted_once"])


def sha(path):
    with open(path, "rb") as handle:
        return hashlib.sha256(handle.read()).hexdigest()


def run_session(argv, cwd, env, log_path):
    """Run argv in its own session; kill that session's group after TIMEOUT. Returns (exit, hung, stray)."""
    with open(log_path, "wb") as log:
        proc = subprocess.Popen(argv, cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        hung = False
        try:
            proc.wait(TIMEOUT)
        except subprocess.TimeoutExpired:
            hung = True
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
    stray = False
    try:
        os.killpg(proc.pid, 0)    # anything still in our own group?
        stray = True
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    return proc.returncode, hung, stray


def stage(tmp):
    os.makedirs(os.path.join(tmp, "scripts", "tests"))
    for rel in (SCANNER, "scripts/scan-secrets.sh", "scripts/tests/test_secret_scan.py"):
        shutil.copy(os.path.join(REPO, rel), os.path.join(tmp, rel))


def unittest_argv(tmp, tests):
    argv = [sys.executable, "-B", "-I", "-m", "unittest", "discover", "-s", os.path.join(tmp, "scripts", "tests"), "-p", "test_secret_scan.py"]
    for name in tests:
        argv += ["-k", name]
    return argv


def failures(text):
    """Names of failing tests: only unittest's own `FAIL: test_x (module.Class.test_x)` / `ERROR: ...` lines."""
    names = []
    for line in text.splitlines():
        m = re.match(r"(?:FAIL|ERROR): (test\w+) \([\w.]+\)", line)
        if m:
            names.append(m.group(1))
    return names


def main(argv):
    out = None
    only = []
    baseline = True
    i = 1
    while i < len(argv):
        if argv[i] == "--out":
            out = argv[i + 1]; i += 2
        elif argv[i] == "--only":
            only.append(argv[i + 1]); i += 2
        elif argv[i] == "--no-baseline":
            baseline = False; i += 1
        else:
            print("unknown argument", argv[i]); return 2
    if not out:
        print("--out DIR is required"); return 2
    os.makedirs(os.path.join(out, "patches"), exist_ok=True)
    os.makedirs(os.path.join(out, "logs"), exist_ok=True)
    files = [SCANNER, "scripts/tests/test_secret_scan.py", "scripts/scan-secrets.sh"]
    before = {f: sha(os.path.join(REPO, f)) for f in files}
    env = dict(os.environ)
    records = lambda d: [{"path": f, "sha256": h} for f, h in sorted(d.items())]   # {path, sha256} records, not hash-valued keys
    summary = {"before": records(before), "mutants": [], "baseline": {}}

    def full_suite(label):
        with tempfile.TemporaryDirectory(prefix="f4-mutation-") as tmp:
            stage(tmp)
            code, hung, stray = run_session(unittest_argv(tmp, []), tmp, env, os.path.join(out, "logs", "baseline-%s.log" % label))
        summary["baseline"][label] = {"exit": code, "hung": hung, "stray": stray}
        print("baseline %s: exit %s%s%s" % (label, code, " HUNG" if hung else "", " STRAY" if stray else ""), flush=True)
        return code == 0 and not hung

    ok = True
    if baseline:
        ok = full_suite("before")
    chosen = [m for m in M if not only or any(o in m[0] for o in only)]
    detected = 0
    for n, (name, old, new, tests) in enumerate(chosen, 1):
        with tempfile.TemporaryDirectory(prefix="f4-mutation-") as tmp:
            stage(tmp)
            path = os.path.join(tmp, SCANNER)
            with open(path) as handle:
                text = handle.read()
            record = {"n": n, "name": name, "tests": tests}
            pairs = old if isinstance(old, list) else [(old, new)]
            counts = [text.count(o) for o, _ in pairs]
            if any(c != 1 for c in counts):
                record.update(result="NOT APPLICABLE", detail="pattern counts %s" % counts)
            else:
                mutated = text
                for o, n_ in pairs:
                    mutated = mutated.replace(o, n_)
                patch = "".join(difflib.unified_diff(text.splitlines(True), mutated.splitlines(True), "a/" + SCANNER, "b/" + SCANNER))
                with open(os.path.join(out, "patches", "%02d.patch" % n), "w") as handle:
                    handle.write(patch)
                with open(path, "w") as handle:
                    handle.write(mutated)
                comp = subprocess.run([sys.executable, "-B", "-I", "-c", "import sys; compile(open(sys.argv[1]).read(), sys.argv[1], 'exec')", path])
                if comp.returncode != 0:
                    record.update(result="DOES NOT COMPILE", detail="")
                else:
                    log = os.path.join(out, "logs", "%02d.log" % n)
                    code, hung, stray = run_session(unittest_argv(tmp, tests), tmp, env, log)
                    with open(log, errors="replace") as handle:
                        output = handle.read()
                    failed = failures(output)
                    hit = code != 0 and bool(failed)
                    record.update(exit=code, hung=hung, stray_processes=stray, failing_tests=failed[:12],
                                  result="DETECTED" if hit else ("HUNG" if hung else "SURVIVED"))
            if record["result"] == "DETECTED":
                detected += 1
            summary["mutants"].append(record)
            print("%02d %-9s %s -> %s" % (n, record["result"], name, ", ".join(record.get("failing_tests", [])[:3]) or record.get("detail", "")), flush=True)
    if baseline:
        ok = full_suite("after") and ok
    after = {f: sha(os.path.join(REPO, f)) for f in files}
    summary["after"] = records(after)
    summary["source_hashes_unchanged"] = before == after
    summary["totals"] = {"mutants": len(chosen), "detected": detected}
    with open(os.path.join(out, "summary.json"), "w") as handle:
        json.dump(summary, handle, indent=2, sort_keys=True)
    redundant = [r for r in summary["mutants"] if r["result"] != "DETECTED" and r["name"] in REDUNDANT]
    for r in redundant:
        r["redundant_reason"] = REDUNDANT[r["name"]]
        print("REDUNDANT (not a control failure): %s -- %s" % (r["name"], REDUNDANT[r["name"]]))
    with open(os.path.join(out, "summary.json"), "w") as handle:
        json.dump(summary, handle, indent=2, sort_keys=True)
    unexplained = len(chosen) - detected - len(redundant)
    print("mutants: %d, detected: %d, redundant survivors: %d, not detected or invalid: %d" % (len(chosen), detected, len(redundant), unexplained))
    print("source hashes unchanged: %s" % (before == after))
    for f in files:
        print("  %s %s" % (after[f], f))
    return 0 if unexplained == 0 and before == after and ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
