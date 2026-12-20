#!/usr/bin/env bash
# Regression tests for the secret scanner (scripts/scan-secrets.sh). Each case
# builds a throwaway git repository, copies the real scanner into it, and checks that the scan passes or fails as
# required. Secrets are generated at run time and are never printed.
#
# What this proves:
#   - go.sum is really scanned (gitleaks' built-in config allowlists the path
#     for every rule, so a path-aware scan alone would skip it entirely);
#   - legitimate go.sum checksum lines are ignored (the known false positives
#     of the generic-api-key rule on module names that contain "api");
#   - the exception is narrow in CONTENT: a generic key inside go.sum, on its
#     own line or appended to a checksum line, is still detected;
#   - the exception is narrow in PATH: the same checksum-shaped line in another
#     file or in a nested go.sum is still detected;
#   - other detector rules still fire inside go.sum;
#   - findings are redacted, and a missing scanner is an error, not a pass.
set -uo pipefail

repo="$(cd "$(dirname "$0")/.." && pwd)"
work="$(mktemp -d "${TMPDIR:-/tmp}/secrets-selftest.XXXXXX")"
fails=0

cleanup() {
  case "$work" in
    "${TMPDIR:-/tmp}"/secrets-selftest.*) rm -rf -- "$work" ;;
  esac
}
trap cleanup EXIT

command -v gitleaks >/dev/null 2>&1 || { echo "ERROR: gitleaks not found; the scanner self-test cannot run." >&2; exit 1; }

rand() { ( set +o pipefail; LC_ALL=C tr -dc 'A-Za-z0-9' </dev/urandom 2>/dev/null | head -c "$1" ); }

# detected_line CANDIDATE_FN: prints the first candidate line that gitleaks
# itself reports when scanning that line alone. gitleaks' generic-api-key rule
# ignores values that contain stopwords (dictionary words and acronyms such as
# "vpn" or "mkv"), so a random value is occasionally NOT reported: about 1 in
# 100 alphanumeric samples and 1 in 250 digit-and-consonant samples. That made
# the detection cases below fail at random in CI. The scanner under test is
# right in that situation, so the test must not depend on luck: it keeps
# drawing candidates until gitleaks reports one, and fails loudly if none of 25
# is reported (then the premise "this line is a secret" is not established).
# detect_line reads one line on stdin and returns gitleaks' own exit status:
# 0 = nothing reported, 1 = a finding, anything else = the detector itself failed
# (bad flags, crash, missing binary). Only 1 may be treated as "detected".
real_detect() { gitleaks stdin --redact --no-banner --log-level error >/dev/null 2>&1; }
DETECT=real_detect # the unit tests of the oracle below replace this with a stub

detected_line() {
  local fn="$1" line i rc
  for i in $(seq 1 25); do
    line="$("$fn")"
    rc=0; printf '%s\n' "$line" | "$DETECT" || rc=$?
    case "$rc" in
      0) continue ;; # nothing reported: draw again
      1) printf '%s\n' "$line"; return 0 ;; # a finding
      *) echo "TEST SETUP ERROR: the detector failed with exit status $rc for $fn" >&2; return 2 ;;
    esac
  done
  echo "TEST SETUP ERROR: gitleaks reported none of 25 generated candidates for $fn" >&2
  return 1
}
# candidate line shapes used by the cases below
cand_own()      { printf 'api_key = "%s"' "$(rand 40)"; }
cand_appended() { printf 'github.com/example/apikey-client v1.2.3 h1:%s= api_key=%s' "$(rand 43)" "$(rand 40)"; }
cand_modfield() { printf 'api_key=%s v1.2.3 h1:%s=' "$(rand 40)" "$(rand 43)"; }

# newrepo NAME -> creates $work/NAME with the real scanner and config
newrepo() {
  local d="$work/$1"
  mkdir -p "$d/scripts"
  cp "$repo/scripts/scan-secrets.sh" "$repo/scripts/scan_secrets.py" "$d/scripts/"
  ( cd "$d" && git init -q && git config user.email t@example.invalid && git config user.name selftest )
  printf '%s' "$d"
}

# scan DIR -> runs the real scanner; output in $work/out, status in $rc
scan() {
  ( cd "$1" && git add -A >/dev/null 2>&1 && bash scripts/scan-secrets.sh ) >"$work/out" 2>&1
  rc=$?
}

ok()   { echo "PASS  $1"; }
bad()  { echo "FAIL  $1"; fails=$((fails + 1)); }

expect_pass() {   # name dir
  scan "$2"
  if [ "$rc" -eq 0 ]; then ok "$1"; else bad "$1 (expected exit 0, got $rc)"; sed 's/^/        /' "$work/out" | head -5; fi
}
expect_detect() { # name dir file-substring
  scan "$2"
  if [ "$rc" -ne 0 ] && grep -q "SECRET SCAN FAILED: .*$3" "$work/out"; then ok "$1"; else bad "$1 (expected a finding in $3, got exit $rc)"; sed 's/^/        /' "$work/out" | head -5; fi
}

# A structurally valid go.sum line: module path, version, optional /go.mod, h1:<43 base64>=
valid_line()    { printf 'github.com/example/apikey-client v1.2.3 h1:%s=\n' "$(rand 43)"; }
valid_modline() { printf 'github.com/example/apikey-client v1.2.3/go.mod h1:%s=\n' "$(rand 43)"; }

# --- unit tests of the oracle itself. They use a stub detector whose answers are
# --- fixed in advance, so they involve no randomness and no real gitleaks.
draws="$work/draws"
cand_numbered() { echo x >>"$draws"; printf 'candidate-%s' "$(wc -l <"$draws" | tr -d ' ')"; }
# stub_script "0 0 0 1": answer the Nth call with the Nth status (the last repeats)
stub_detect() {
  local n; n="$(wc -l <"$draws" | tr -d ' ')"; cat >/dev/null
  set -- $STUB_ANSWERS; [ "$n" -gt "$#" ] && n=$#
  return "${!n}"
}
run_oracle() { STUB_ANSWERS="$1"; : >"$draws"; DETECT=stub_detect; out="$(detected_line cand_numbered 2>&1)"; rc=$?; DETECT=real_detect; ndraws="$(wc -l <"$draws" | tr -d ' ')"; }

run_oracle "0"
if [ "$rc" -eq 1 ] && printf '%s' "$out" | grep -q "reported none of 25" && [ "$ndraws" -eq 25 ]; then ok "the oracle gives up after 25 undetected candidates"; else bad "oracle with no detections: rc=$rc draws=$ndraws out=$out"; fi
run_oracle "0 0 0 1"
if [ "$rc" -eq 0 ] && [ "$out" = "candidate-4" ] && [ "$ndraws" -eq 4 ]; then ok "the oracle skips three undetected candidates and returns the fourth (deterministic)"; else bad "oracle with a fourth-draw detection: rc=$rc draws=$ndraws out=$out"; fi
run_oracle "1"
if [ "$rc" -eq 0 ] && [ "$out" = "candidate-1" ] && [ "$ndraws" -eq 1 ]; then ok "the oracle returns the first candidate when it is detected"; else bad "oracle with a first-draw detection: rc=$rc draws=$ndraws out=$out"; fi
run_oracle "0 2"
if [ "$rc" -eq 2 ] && printf '%s' "$out" | grep -q "detector failed with exit status 2" && [ "$ndraws" -eq 2 ]; then ok "a detector error is a setup error, never a detection"; else bad "oracle with a detector error: rc=$rc draws=$ndraws out=$out"; fi
run_oracle "126"
if [ "$rc" -eq 2 ] && printf '%s' "$out" | grep -q "exit status 126"; then ok "a detector that cannot run (exit 126) is a setup error, never a detection"; else bad "oracle with exit 126: rc=$rc out=$out"; fi
# the real detector must also report 0 for text with no secret and 1 for a known one
if printf 'nothing = secret-free\n' | real_detect; then ok "the real detector returns 0 for text without a secret"; else bad "the real detector did not return 0 for a clean line"; fi
rc=0; printf 'x = "%s"\n' "ghp_$(printf 'a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8')" | real_detect || rc=$?
if [ "$rc" -eq 1 ]; then ok "the real detector returns exactly 1 for a GitHub-token-shaped secret"; else bad "the real detector returned $rc for a GitHub-token-shaped secret, expected 1"; fi

# --- legitimate checksums are ignored
d="$(newrepo real-go-sum)";      cp "$repo/go.sum" "$d/go.sum";                         expect_pass "the repository's real go.sum passes"                "$d"
d="$(newrepo synthetic-go-sum)"; { valid_line; valid_modline; } >"$d/go.sum";            expect_pass "synthetic checksum-shaped lines in go.sum pass"      "$d"

# --- a generic key inside go.sum is still detected
d="$(newrepo key-own-line)"; { valid_line; detected_line cand_own; } >"$d/go.sum"
expect_detect "a generic api_key on its own line in go.sum is detected" "$d" "go.sum"
secret="$(grep -o 'api_key = "[A-Za-z0-9]*"' "$d/go.sum" | grep -o '"[A-Za-z0-9]*"' | tr -d '"')"
if grep -q "Finding:" "$work/out" && ! grep -q "$secret" "$work/out"; then ok "findings are printed and the secret in go.sum is redacted"; else bad "finding output missing or the go.sum secret leaked"; fi

d="$(newrepo key-appended)"; detected_line cand_appended >"$d/go.sum"
expect_detect "a key appended to a checksum line in go.sum is detected" "$d" "go.sum"

d="$(newrepo key-in-module-field)"; detected_line cand_modfield >"$d/go.sum"
expect_detect "a key used as the module field in go.sum is detected" "$d" "go.sum"

# --- other rules still fire inside go.sum
d="$(newrepo other-rule-in-go-sum)"; { valid_line; printf 'token = "ghp_%s"\n' "$(rand 36)"; } >"$d/go.sum"
expect_detect "a GitHub-token-shaped value in go.sum is detected (other rules intact)" "$d" "go.sum"

# --- the exception is path-limited
d="$(newrepo key-other-file)"; detected_line cand_own >"$d/notes.txt"
expect_detect "a generic api_key in another file is detected" "$d" "notes.txt"
secret="$(grep -o '"[A-Za-z0-9]*"' "$d/notes.txt" | tr -d '"')"
if grep -q "Finding:" "$work/out" && ! grep -q "$secret" "$work/out"; then ok "findings are printed and the secret in an ordinary file is redacted"; else bad "finding output missing or the secret leaked (ordinary file)"; fi

d="$(newrepo checksum-line-other-file)"; grep 'k8s.io/api ' "$repo/go.sum" | head -1 >"$d/notes.txt"
expect_detect "a checksum-shaped line in another file is not excepted" "$d" "notes.txt"

d="$(newrepo nested-go-sum)"; mkdir -p "$d/sub"; grep 'k8s.io/api ' "$repo/go.sum" | head -1 >"$d/sub/go.sum"
expect_detect "a checksum-shaped line in a nested go.sum is not excepted (exact root path only)" "$d" "sub/go.sum"

# --- scanner errors are errors
d="$(newrepo no-scanner)"; valid_line >"$d/go.sum"
( cd "$d" && git add -A >/dev/null 2>&1 && PATH="/usr/bin:/bin" bash scripts/scan-secrets.sh ) >"$work/out" 2>&1; rc=$?
if [ "$rc" -ne 0 ] && grep -q "gitleaks not found" "$work/out"; then ok "a missing gitleaks fails the scan instead of passing"; else bad "missing gitleaks did not fail (exit $rc)"; fi

d="$(newrepo empty-repo)"
( cd "$d" && bash scripts/scan-secrets.sh ) >"$work/out" 2>&1; rc=$?
if [ "$rc" -eq 0 ]; then bad "a scan that read zero files passed"; elif grep -q "no tracked files were scanned" "$work/out"; then ok "a scan of zero tracked files fails instead of passing"; else bad "zero-file scan failed for the wrong reason (exit $rc)"; fi

d="$(newrepo not-a-repo)"; mkdir -p "$d/scripts"; cp "$repo/scripts/scan-secrets.sh" "$repo/scripts/scan_secrets.py" "$d/scripts/"; rm -rf "$d/.git"
( cd "$d" && bash scripts/scan-secrets.sh ) >"$work/out" 2>&1; rc=$?
if [ "$rc" -ne 0 ]; then ok "an unreadable file list fails the scan"; else bad "scan outside a git repository passed (exit $rc)"; fi

# --- go.sum history (gitleaks' default history scan skips go.sum entirely)
hist() { ( cd "$1" && bash scripts/scan-secrets.sh --go-sum-history ) >"$work/out" 2>&1; rc=$?; }

d="$(newrepo hist-clean)"; cp "$repo/go.sum" "$d/go.sum"; ( cd "$d" && git add -A && git commit -q -m legit )
hist "$d"; if [ "$rc" -eq 0 ]; then ok "go.sum history with only checksum lines passes"; else bad "clean go.sum history failed (exit $rc)"; sed 's/^/        /' "$work/out" | head -5; fi

d="$(newrepo hist-removed-key)"; { valid_line; detected_line cand_own; } >"$d/go.sum"
( cd "$d" && git add -A && git commit -q -m add-key && valid_line >go.sum && git add -A && git commit -q -m remove-key )
hist "$d"; if [ "$rc" -ne 0 ] && grep -q "SECRET SCAN FAILED: go.sum history" "$work/out"; then ok "a key added to go.sum and later removed is still found in history"; else bad "history scan missed a removed key (exit $rc)"; fi
( cd "$d" && bash scripts/scan-secrets.sh ) >"$work/out" 2>&1; rc=$?
if [ "$rc" -eq 0 ]; then ok "(control) the same repository's current tree is clean, so only the history scan sees the removed key"; else bad "current tree should be clean (exit $rc)"; fi

# A removed secret whose own text starts with "+" must still be found. In a
# unified diff an added line is "+" followed by the content, so content that
# starts with "+" appears as "++..." or "+++...", which a diff parser that
# skips header-looking lines would drop (review r2 finding 1).
for prefix in '+' '++' '+++'; do
  name="hist-plus-$(printf '%s' "$prefix" | wc -c | tr -d ' ')"
  d="$(newrepo "$name")"
  printf '%s github_token = "ghp_%s"\n' "$prefix" "$(rand 36)" >"$d/go.sum"
  ( cd "$d" && git add -A && git commit -q -m add-secret )
  expect_detect "(control) a line starting with '$prefix' holding a token is detected while it is in go.sum" "$d" "go.sum"
  ( cd "$d" && valid_line_content=$(printf 'github.com/example/apikey-client v1.2.3 h1:%s=\n' "$(rand 43)") && printf '%s' "$valid_line_content" >go.sum && git add -A && git commit -q -m remove-secret )
  scan "$d"; if [ "$rc" -eq 0 ]; then ok "(control) after removal the current tree is clean for prefix '$prefix'"; else bad "tree should be clean after removal (prefix '$prefix', exit $rc)"; fi
  hist "$d"
  if [ "$rc" -ne 0 ] && grep -q "SECRET SCAN FAILED: go.sum history" "$work/out"; then ok "a removed secret on a line starting with '$prefix' is found in go.sum history"; else bad "history scan missed a removed secret on a line starting with '$prefix' (exit $rc)"; sed 's/^/        /' "$work/out" | head -3; fi
done

d="$(newrepo hist-no-gosum)"; echo hi >"$d/a.txt"; ( cd "$d" && git add -A && git commit -q -m a )
hist "$d"; if [ "$rc" -eq 0 ]; then ok "a repository with no go.sum history passes the history scan"; else bad "no-go.sum history failed (exit $rc)"; fi

d="$(newrepo hist-not-a-repo)"; mkdir -p "$d/scripts"; cp "$repo/scripts/scan-secrets.sh" "$repo/scripts/scan_secrets.py" "$d/scripts/"; rm -rf "$d/.git"
hist "$d"; if [ "$rc" -ne 0 ]; then ok "the history scan outside a git repository fails"; else bad "history scan outside a repository passed"; fi

# --- coverage and failure contracts of the tracked-file scan (P1-T9-F1, P2-T1-F4). A
# --- gitleaks shim (kept outside the scanned repository) records every path the scanner hands to `gitleaks dir` and can
# --- be told to fail (exit 2) for paths that contain a marker. A batch is `gitleaks dir .` run inside a private
# --- snapshot, so for it the shim records every file under the working directory instead of the argument, and it fails
# --- when any of them contains the marker. Everything else is forwarded to the real, pinned detector.
REAL_GITLEAKS="$(command -v gitleaks)"; export REAL_GITLEAKS
mkshim() {
  mkdir -p "$work/shim-$(basename "$1")"
  cat >"$work/shim-$(basename "$1")/gitleaks" <<'SHIM'
#!/bin/bash
if [ "${1:-}" = dir ]; then
  last="${*: -1}"
  seen="$last"
  if [ "$last" = . ]; then
    # a batch holds only plain names (never a newline), so one name per line is exact
    seen="$(find . -type f | sed 's|^\./||' | LC_ALL=C sort)"
    [ -n "${SHIM_LOG:-}" ] && while IFS= read -r one; do printf '%q\n' "$one" >>"$SHIM_LOG"; done <<<"$seen"
  else
    [ -n "${SHIM_LOG:-}" ] && printf '%q\n' "$last" >>"$SHIM_LOG"
  fi
  if [ -n "${SHIM_EXIT2:-}" ] && [ "${seen#*"$SHIM_EXIT2"}" != "$seen" ]; then echo "shim: simulated detector failure" >&2; exit 2; fi
fi
exec "$REAL_GITLEAKS" "$@"
SHIM
  chmod +x "$work/shim-$(basename "$1")/gitleaks"
}
# scan_shim DIR [EXIT2-MARKER]: real scanner, PATH shim, invocation log in $work/shimlog
scan_shim() {
  : >"$work/shimlog"
  ( cd "$1" && PATH="$work/shim-$(basename "$1"):$PATH" SHIM_LOG="$work/shimlog" SHIM_EXIT2="${2:-}" bash scripts/scan-secrets.sh ) >"$work/out" 2>&1
  rc=$?
}
canary() { printf 'token = "ghp_%s"\n' "$(rand 36)"; }
# one failure line per failing FILE; the line that names a whole batch is counted separately
failed_count() { grep "SECRET SCAN FAILED" "$work/out" | grep -vc "SECRET SCAN FAILED: batch of " || true; }
batch_failed_count() { grep -c "SECRET SCAN FAILED: batch of " "$work/out" || true; }
# q NAME...: the shim's %q rendering of each name, sorted, one per line
qsorted() { for n in "$@"; do printf '%q\n' "$n"; done | LC_ALL=C sort; }

tab_name="$(printf 't\tab.txt')"; nl_name="$(printf 'nl\nname.txt')"; uni_name="ünï-ñame.txt"

# every eligible tracked path reaches the detector exactly once; untracked is excluded
d="$(newrepo cov-inventory)"; mkshim "$d"
mkdir -p "$d/dir"
for n in plain.txt "sp ace.txt" "$tab_name" "$uni_name" "$nl_name" dir/nested.txt ignored.log; do echo clean >"$d/$n"; done
printf '*.log\n' >"$d/.gitignore"
( cd "$d" && git add -A >/dev/null && git add -f ignored.log && git commit -q -m inv )
echo "$(canary)" >"$d/untracked.txt"
scan_shim "$d"
want="$(qsorted .gitignore plain.txt "sp ace.txt" "$tab_name" "$uni_name" "$nl_name" dir/nested.txt ignored.log scripts/scan-secrets.sh scripts/scan_secrets.py)"
got="$(LC_ALL=C sort "$work/shimlog")"
if [ "$rc" -eq 0 ] && [ "$got" = "$want" ] && [ "$(wc -l <"$work/shimlog" | tr -d ' ')" -eq 10 ] && grep -q "scanned 10 tracked files" "$work/out"; then ok "every tracked path (spaces, tab, Unicode, newline, nested, ignored-but-tracked) reaches the detector once and the untracked file is excluded"; else bad "tracked inventory mismatch (exit $rc)"; sed 's/^/        /' "$work/out" | head -5; diff <(echo "$want") <(echo "$got") | head -6; fi

# odd filenames holding a secret are each reported, and the scan fails
d="$(newrepo cov-odd-names)"; mkshim "$d"
for n in plain.txt "sp ace.txt" "$tab_name" "$uni_name" "$nl_name"; do canary >"$d/$n"; done
echo clean >"$d/zz-clean.txt"
( cd "$d" && git add -A >/dev/null )
scan_shim "$d"
if [ "$rc" -ne 0 ] && [ "$(failed_count)" -eq 5 ] && grep -q "scanned 8 tracked files, exit 1" "$work/out"; then ok "a secret in each of five oddly named files is reported (five failures) and the clean file beside them does not hide them"; else bad "odd-name detection (exit $rc, failures $(failed_count))"; sed 's/^/        /' "$work/out" | head -5; fi

# the working-tree bytes are what is scanned, not the index
d="$(newrepo wt-modified)"; echo clean >"$d/f.txt"; ( cd "$d" && git add -A && git commit -q -m c )
canary >"$d/f.txt"
( cd "$d" && bash scripts/scan-secrets.sh ) >"$work/out" 2>&1; rc=$?
if [ "$rc" -ne 0 ] && grep -q "SECRET SCAN FAILED: f.txt" "$work/out"; then ok "an unstaged modification that adds a secret to a tracked file is detected"; else bad "unstaged secret not detected (exit $rc)"; fi
d="$(newrepo wt-index-only)"; canary >"$d/f.txt"; ( cd "$d" && git add -A && git commit -q -m c ); echo clean >"$d/f.txt"
( cd "$d" && bash scripts/scan-secrets.sh ) >"$work/out" 2>&1; rc=$?
if [ "$rc" -eq 0 ]; then ok "(control) a secret only in committed bytes, absent from the working tree, is not a working-tree finding"; else bad "working-tree scan reported committed-only bytes (exit $rc)"; fi

# ignored-but-tracked is scanned
d="$(newrepo ignored-tracked)"; printf '*.log\n' >"$d/.gitignore"; canary >"$d/app.log"
( cd "$d" && git add .gitignore && git add -f app.log )
expect_detect "a secret in an ignored-but-tracked file is detected" "$d" "app.log"

# a detector error is a failure, not a pass; one failing scan beside clean files fails.
# A name with a space is never batched, so this keeps the original one-run-per-file route and attribution.
d="$(newrepo det-error)"; mkshim "$d"; echo clean >"$d/a.txt"; echo clean >"$d/boom file.txt"; echo clean >"$d/z.txt"
( cd "$d" && git add -A >/dev/null )
scan_shim "$d" boom
if [ "$rc" -ne 0 ] && grep -q "SECRET SCAN FAILED: boom file.txt" "$work/out" && [ "$(failed_count)" -eq 1 ]; then ok "a detector error (exit 2) on one file fails the scan beside clean files"; else bad "detector error not failing (exit $rc)"; sed 's/^/        /' "$work/out" | head -5; fi

# the same error inside a batch fails the scan and is reported for the batch; none of its members counts as completed
d="$(newrepo det-error-batch)"; mkshim "$d"; echo clean >"$d/a.txt"; echo clean >"$d/boom.txt"; echo clean >"$d/z.txt"
( cd "$d" && git add -A >/dev/null )
scan_shim "$d" boom
if [ "$rc" -ne 0 ] && [ "$(batch_failed_count)" -eq 1 ] && grep -q "detector error, status 2" "$work/out" && grep -q "errors=1" "$work/out" && grep -q "scanned=0" "$work/out" && grep -q "incomplete=5" "$work/out"; then ok "a detector error (exit 2) inside a batch fails the scan and no member of that batch is counted as scanned"; else bad "batch detector error not failing (exit $rc)"; sed 's/^/        /' "$work/out" | head -5; fi

# several failures are all reported and a later clean file cannot overwrite them (original route: names with a space)
d="$(newrepo multi-fail)"; mkshim "$d"
echo clean >"$d/bad 1.txt"; echo clean >"$d/bad 2.txt"; canary >"$d/canary x.txt"; echo clean >"$d/zz-clean.txt"
( cd "$d" && git add -A >/dev/null )
scan_shim "$d" bad
if [ "$rc" -ne 0 ] && grep -q "SECRET SCAN FAILED: bad 1.txt" "$work/out" && grep -q "SECRET SCAN FAILED: bad 2.txt" "$work/out" && grep -q "SECRET SCAN FAILED: canary x.txt" "$work/out" && [ "$(failed_count)" -eq 3 ]; then ok "two detector errors and a finding are all reported; the later clean file does not overwrite them"; else bad "multiple failures not all reported (exit $rc, failures $(failed_count))"; sed 's/^/        /' "$work/out" | head -6; fi

# the same across batches: one batch errors, a later batch holds a finding that is attributed to its own path, and the
# clean batch after them clears nothing
d="$(newrepo multi-fail-batch)"; mkshim "$d"
mkdir -p "$d/pkg"
for i in $(seq 1 40); do echo clean >"$d/pkg/f$(printf '%02d' "$i").txt"; done
canary >"$d/pkg/f40.txt"
for i in $(seq 41 75); do echo clean >"$d/pkg/f$(printf '%02d' "$i").txt"; done
( cd "$d" && git add -A >/dev/null )
scan_shim "$d" f01
if [ "$rc" -ne 0 ] && [ "$(batch_failed_count)" -ge 2 ] && grep -q "detector error, status 2" "$work/out" && grep -q "SECRET SCAN FAILED: pkg/f40.txt" "$work/out" && [ "$(failed_count)" -eq 1 ]; then ok "an errored batch and a batch with a finding are both reported; the finding keeps its own path; later clean batches clear neither"; else bad "multi-batch failures not all reported (exit $rc, files $(failed_count), batches $(batch_failed_count))"; sed 's/^/        /' "$work/out" | head -8; fi

# the pinned version is enforced
d="$(newrepo wrong-version)"; echo clean >"$d/a.txt"; ( cd "$d" && git add -A >/dev/null )
( cd "$d" && GITLEAKS_VERSION=0.0.1 bash scripts/scan-secrets.sh ) >"$work/out" 2>&1; rc=$?
if [ "$rc" -ne 0 ] && grep -q "gitleaks 0.0.1 required" "$work/out"; then ok "a detector whose version is not the pinned one fails the scan"; else bad "wrong detector version did not fail (exit $rc)"; fi

# --- cases the bounded-concurrency scanner closes (P1-T9-F1)
# a leading dash is a file name, not a gitleaks flag
d="$(newrepo dash-clean)"; echo clean >"$d/-dash.txt"
expect_pass "a clean file whose name starts with a dash is scanned, not read as a flag" "$d"
d="$(newrepo dash-secret)"; canary >"$d/-dash.txt"
expect_detect "a secret in a file whose name starts with a dash is detected" "$d" "dash.txt"

# an unreadable tracked file is a failure, not a silent skip
if [ "$(id -u)" -ne 0 ]; then
  d="$(newrepo unreadable)"; echo clean >"$d/ok.txt"; canary >"$d/locked.txt"; ( cd "$d" && git add -A >/dev/null ); chmod 000 "$d/locked.txt"
  ( cd "$d" && bash scripts/scan-secrets.sh ) >"$work/out" 2>&1; rc=$?
  if [ "$rc" -ne 0 ] && grep -q "cannot read locked.txt" "$work/out"; then ok "an unreadable tracked file fails the scan instead of being skipped"; else bad "unreadable file did not fail (exit $rc)"; fi
  chmod 600 "$d/locked.txt"
else
  bad "the unreadable-file case needs an unprivileged user"
fi

# a tracked symlink is reported as not scanned, never claimed as scanned
d="$(newrepo symlink-note)"; echo clean >"$d/real.txt"; ln -s real.txt "$d/link.txt"
scan "$d"
if [ "$rc" -eq 0 ] && grep -q "tracked symlink not scanned" "$work/out" && grep -q "symlinks=1" "$work/out"; then ok "a tracked symlink is reported as not scanned (its target is not followed)"; else bad "symlink handling (exit $rc)"; fi

# a status line cannot be forged through a file name
d="$(newrepo forged-name)"; fname="$(printf 'x\nsecrets: scanned 99 tracked files, exit 0')"; canary >"$d/$fname"
scan "$d"
if [ "$rc" -ne 0 ] && [ "$(grep -c '^secrets: scanned' "$work/out")" -eq 1 ] && grep -q "secrets: scanned 3 tracked files, exit 1" "$work/out"; then ok "a file name cannot forge the scan summary line"; else bad "forged summary line (exit $rc)"; sed 's/^/        /' "$work/out" | head -4; fi

# the Python helper's own tests run as part of this self-test, so the CI job exercises them
if ( cd "$repo" && python3 -B -I -m unittest discover -s scripts/tests -p test_secret_scan.py ) >"$work/pytests" 2>&1; then
  ok "the scanner helper's unit tests pass ($(grep -E '^Ran ' "$work/pytests"))"
else
  bad "the scanner helper's unit tests failed"; tail -20 "$work/pytests" | sed 's/^/        /'
fi

echo
if [ "$fails" -ne 0 ]; then echo "secrets self-test: $fails FAILED"; exit 1; fi
echo "secrets self-test: all passed"
