#!/usr/bin/env bash
# Scan tracked files with gitleaks, redacting findings.
#
#   scan-secrets.sh                  scan every tracked working-tree file
#   scan-secrets.sh --go-sum-history scan every line of every historical go.sum
#
# Fails if any file has a finding, if no file was scanned, or if the scan itself
# errors (missing tool, wrong version, unreadable file list or input, detector error).
# The tracked-file scan is done by scripts/scan_secrets.py with at most four
# detector processes at a time.
#
# go.sum handling. gitleaks' built-in configuration allowlists any path named
# go.sum for every rule (verified with gitleaks 8.30.1), so a path-aware scan
# (gitleaks dir, gitleaks git) never looks inside it. Scanning it through stdin
# avoids that allowlist, but then the generic-api-key rule flags public module
# checksum lines whose module name contains "api" (k8s.io/api, kin-openapi).
# So go.sum is scanned through stdin after removing ONLY lines with the exact
# structure of a go.sum checksum entry:
#     <module path> v<version>[/go.mod] h1:<43 base64 characters>=
# Every other line, and every other rule, still applies. The exception is
# limited to the root go.sum; a go.sum in a subdirectory is scanned in full.
# Residual risk: a secret that is itself shaped like a valid checksum line
# cannot be told apart from one by content.
set -euo pipefail

want="${GITLEAKS_VERSION:-}"

command -v gitleaks >/dev/null 2>&1 || { echo "ERROR: gitleaks not found. Install v${want:-<pinned>}, e.g. 'brew install gitleaks'." >&2; exit 1; }
if [ -n "$want" ]; then
  have="$(gitleaks version 2>&1 | head -1)"
  case "$have" in
    "$want"|"v$want"|*" $want") ;;
    *) echo "ERROR: gitleaks $want required, found: $have" >&2; exit 1 ;;
  esac
fi

# A structurally valid go.sum entry (extended regular expression).
GOSUM_ENTRY='^[A-Za-z0-9._~/-]+ v[0-9][A-Za-z0-9.+-]*(/go\.mod)? h1:[A-Za-z0-9+/]{43}=$'

# -v prints each finding (rule, entropy, line) with the secret redacted.
scan_stdin() { gitleaks stdin --redact -v --no-banner --log-level warn --exit-code 1 >&2; }

# Scan a go.sum through stdin. $1 = file, $2 = "filter" to drop valid entries.
scan_go_sum() {
  if [ "$2" = filter ]; then
    { grep -Ev "$GOSUM_ENTRY" "$1" || [ $? -eq 1 ]; } | scan_stdin
  else
    scan_stdin < "$1"
  fi
}

if [ "${1:-}" = "--go-sum-history" ]; then
  git rev-parse --git-dir >/dev/null
  # Every distinct line of every historical version of the root go.sum, read from
  # the file contents at each commit that touches it. Reading contents (not
  # diffs) means no line is lost to diff syntax: a content line that starts with
  # "+" would look like a diff header in `git log -p` output.
  added="$(git log --all --format=%H -- go.sum | while IFS= read -r c; do
    if git cat-file -e "$c:go.sum" 2>/dev/null; then git show "$c:go.sum"; fi
  done | sort -u)"
  if [ -z "$added" ]; then
    echo "go.sum history: no go.sum lines in history; nothing to scan"
    exit 0
  fi
  n="$(printf '%s\n' "$added" | wc -l | tr -d ' ')"
  if printf '%s\n' "$added" | { grep -Ev "$GOSUM_ENTRY" || [ $? -eq 1 ]; } | scan_stdin; then
    echo "go.sum history: scanned $n distinct historical lines, exit 0"
    exit 0
  fi
  echo "SECRET SCAN FAILED: go.sum history" >&2
  exit 1
fi

# Tracked-file scan: scripts/scan_secrets.py (standard library only) runs the detector
# at most four processes at a time, aggregates every finding and error, and collects every
# detector process it starts. Plain-named files are scanned in bounded private batches
# (`gitleaks dir ... .` inside a snapshot copy at the same relative paths); every other
# file, every go.sum, and the whole scan when GITLEAKS_CONFIG, GITLEAKS_CONFIG_TOML, a root
# .gitleaks.toml or a root .gitleaksignore is present, keep one detector run per file. A
# batch that exits 1 fails the scan and its members are re-scanned singly for attribution.
# It fails when git ls-files fails or is truncated, when no file was scanned, when an input
# cannot be read, or when any detector run does not exit 0. It takes no arguments and has no
# worker-count, batch-size or command override.
helper="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/scan_secrets.py"
command -v python3 >/dev/null 2>&1 || { echo "ERROR: python3 not found; the tracked-file scan cannot run." >&2; exit 1; }
[ -f "$helper" ] || { echo "ERROR: $helper not found; the tracked-file scan cannot run." >&2; exit 1; }
exec python3 -B -I "$helper"
