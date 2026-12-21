#!/bin/bash
# Offline control for the exit status of accept.sh (P2-T2 review r1, finding 2).
# Runs the REAL accept.sh against a scratch directory whose PATH starts with stub git/go/make/gitleaks
# executables. No network, Kubernetes, Docker, cloud or real tool is invoked. STUB_FAIL is a substring of
# the stub's argument string; a stub whose arguments contain it exits 3 (a failing check).
# usage: accept_status_control.sh   -> exit 0 only if every expectation below holds.
set -u
HERE=$(cd "$(dirname "$0")" && pwd)
W=$(mktemp -d); trap 'rm -rf "$W"' EXIT
mkdir -p "$W/bin" "$W/repo"
cat > "$W/bin/stub" <<'STUB'
#!/bin/bash
tool=$(basename "$0"); args="$*"
if [ -n "${STUB_FAIL:-}" ] && [[ "$tool $args" == *"$STUB_FAIL"* ]]; then echo "stub $tool failing: $args"; exit 3; fi
case "$tool $1" in
  "git rev-parse") echo 0000000000000000000000000000000000000000;;
  "git status") ;;
  "go version") echo "go version stub";;
  "gitleaks version") echo "stub";;
  "go test")
    if [[ "$args" == *-coverprofile* ]]; then printf 'ok  \tstub/a\t0.1s\tcoverage: 90.0%% of statements\nok  \tstub/b\t0.1s\tcoverage: 80.0%% of statements\n'
    elif [[ "$args" == *-run* ]]; then for i in $(seq 1 120); do echo "--- PASS: TestIdentityStub$i (0.00s)"; done
    else for i in 1 2 3; do echo "--- PASS: TestStub$i (0.00s)"; done; fi;;
  *) echo "stub $tool $args";;
esac
exit 0
STUB
chmod +x "$W/bin/stub"; for t in git go make gitleaks; do ln -s stub "$W/bin/$t"; done
ok=0; fail=0
expect() { # name want_rc want_status_line [STUB_FAIL] [post-run mutation command]
  local name="$1" want="$2" line="$3" sf="${4:-}" mut="${5:-}" out="$W/out-$1" rc
  rm -rf "$out"
  if [ -n "$mut" ]; then
    # Evidence tamper: run once, mutate the evidence, and re-evaluate with the real helper.
    PATH="$W/bin:$PATH" STUB_FAIL="$sf" bash "$HERE/accept.sh" "$W/repo" "$out" >/dev/null 2>&1
    ( eval "$mut" )
    rc=$(bash -c '. "$1"; accept_finish "$2" 23 >/dev/null; echo $?' _ "$HERE/accept_status.sh" "$out")
  else
    PATH="$W/bin:$PATH" STUB_FAIL="$sf" bash "$HERE/accept.sh" "$W/repo" "$out" >"$W/log-$1" 2>&1; rc=$?
  fi
  if { [ "$want" = zero ] && [ "$rc" -eq 0 ]; } || { [ "$want" = nonzero ] && [ "$rc" -ne 0 ]; }; then
    if tail -n 3 "$out/SUMMARY.txt" | grep -q "$line"; then echo "PASS $name rc=$rc"; ok=$((ok+1)); return; fi
  fi
  echo "FAIL $name rc=$rc (wanted $want / $line)"; tail -n 5 "$out/SUMMARY.txt" 2>&1; fail=$((fail+1))
}
expect all-checks-pass            zero    'ACCEPTSTATUS pass'
expect one-check-fails            nonzero 'ACCEPTSTATUS fail'       'make lint'
expect an-early-check-fails       nonzero 'ACCEPTSTATUS fail'       'merge-base'
expect missing-output-file        nonzero 'ACCEPTSTATUS incomplete' ''  "rm \"$W/out-missing-output-file/11-lint.out\""
expect exit-file-disagrees        nonzero 'ACCEPTSTATUS incomplete' ''  "echo 9 > \"$W/out-exit-file-disagrees/04-selected-race-x3.exit\""
expect identity-record-missing    nonzero 'ACCEPTSTATUS incomplete' ''  "rm \"$W/out-identity-record-missing/identity.out\""
expect truncated-summary          nonzero 'ACCEPTSTATUS incomplete' ''  "sed -i.bak '/07-cover-func/d' \"$W/out-truncated-summary/SUMMARY.txt\""
# A failing check must still leave its raw output behind (failed history is preserved).
grep -q 'stub make failing' "$W/out-one-check-fails/11-lint.out" 2>/dev/null && { echo "PASS failed-output-retained"; ok=$((ok+1)); } || { echo "FAIL failed-output-retained"; fail=$((fail+1)); }
echo "CONTROL passed=$ok failed=$fail"
[ "$fail" -eq 0 ]
