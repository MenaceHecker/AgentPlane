#!/bin/bash
# P2-T2 acceptance runner. usage: accept.sh REPODIR OUTDIR
# Every command's argv (one argument per line), exit status and raw combined output are written unmodified.
# Exit status: 0 only if every check passed and the evidence is complete; 1 if a check failed; 2 if evidence is incomplete.
HERE=$(cd "$(dirname "$0")" && pwd)
cd "$1" || exit 99
L="$2"; mkdir -p "$L"
SP=/private/tmp/claude-501/-Users-tm2508-Dev-AgentPlane/291c0664-5222-484a-8105-92977b8aa3fe/scratchpad
export PATH=$SP/p2f1/sdk/go/bin:$SP/f3/bin:$PATH GOTOOLCHAIN=local GOFLAGS=-mod=readonly
unset AGENTPLANE_ENVTEST KUBECONFIG KUBERNETES_SERVICE_HOST KUBERNETES_SERVICE_PORT
BASE=7681234b620fb3d2b706d4ea108d9cafc3a6a484
N=0
: > "$L/SUMMARY.txt"
run() { # name argv...
  N=$((N+1)); n=$(printf '%02d-%s' "$N" "$1"); shift
  printf '%s\n' "$@" > "$L/$n.argv"
  "$@" > "$L/$n.out" 2>&1
  rc=$?
  echo "$rc" > "$L/$n.exit"
  printf '%s exit=%s bytes=%s\n' "$n" "$rc" "$(wc -c < "$L/$n.out" | tr -d ' ')" >> "$L/SUMMARY.txt"
}
{ echo "HEAD=$(git rev-parse HEAD)"; git status --short; go version; gitleaks version; python3 --version; uname -srm; echo "GOFLAGS=$GOFLAGS GOTOOLCHAIN=$GOTOOLCHAIN"; shasum -a 256 "$(command -v gitleaks)"; } > "$L/identity.out" 2>&1
run merge-base git merge-base --is-ancestor $BASE HEAD
run gateway-race go test -count=1 -race -v ./internal/gateway ./cmd/gateway
run no-skips-in-gateway-race bash -c "! grep -q -e '--- SKIP' -e '^=== SKIP' '$L/02-gateway-race.out'"
run selected-race-x3 go test -count=3 -race -v ./internal/gateway ./cmd/gateway -run 'TestIdentity|TestTokenReview|TestMapping|TestInCluster'
run selected-ran-and-no-skips bash -c "test \$(grep -c -e '^--- PASS: Test' '$L/04-selected-race-x3.out') -gt 100 && ! grep -q -e '--- SKIP' '$L/04-selected-race-x3.out'"
P2_T2_TMP=$(mktemp -d)
run coverage go test -count=1 -race -coverprofile="$P2_T2_TMP/gateway.cover" ./internal/gateway ./cmd/gateway
run cover-func go tool cover -func="$P2_T2_TMP/gateway.cover"
run cover-threshold bash -c "grep -E '^ok' '$L/06-coverage.out' | awk '{for(i=1;i<=NF;i++) if(\$i==\"coverage:\"){v=\$(i+1); sub(/%/,\"\",v); if (v+0 < 70) bad=1; n++}} END{exit (bad||n!=2)}'"
rm -rf "$P2_T2_TMP"
run make-tools make tools
run fmt-check make fmt-check
run lint make lint
run make-test make test
run contracts-check make contracts-check
run build make build
run secrets make secrets
run secrets-history make secrets-history
run secrets-selftest make secrets-selftest
run gitleaks-history gitleaks git --redact --no-banner --log-opts="--all" .
run source-boundary git diff --exit-code $BASE -- api internal/controller internal/manager internal/webhook internal/apitest internal/contractcheck scripts Makefile .github .pre-commit-config.yaml .gitleaks.toml .gitignore go.mod go.sum mockmodel config deploy docs/audit docs/controller-development.md internal/gateway/server.go internal/gateway/server_test.go
run changed-files git diff --name-status $BASE HEAD
git show $BASE:docs/gateway/openapi.yaml > "$L/baseline-openapi.yaml"
run openapi-equal-apart-from-description go run agents/runs/P2-T2/openapi_compare.go "$L/baseline-openapi.yaml" docs/gateway/openapi.yaml
rm -f "$L/baseline-openapi.yaml"
run git-diff-check git diff --check $BASE HEAD
run status-clean bash -c 'test -z "$(git status --short)"'
. "$HERE/accept_status.sh"
accept_finish "$L" 23
exit $?
