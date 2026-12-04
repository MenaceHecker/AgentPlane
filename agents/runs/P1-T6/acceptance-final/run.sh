R="$1"; cd "$R/src"
BASE=41f85c7
step(){ n="$1"; shift; "$@" > "$R/$n.log" 2>&1; echo $? > "$R/$n.exit"; }
step go-test-drift-delete go test -count=1 ./cmd/drift-delete
step drift-unittest python3 -I -m unittest discover -s scripts/tests -p test_drift.py -v
step drift-harness-test make drift-harness-test
step envtest-1.35.0 make test-envtest ENVTEST_K8S_VERSION=1.35.0
step envtest-1.37.0 make test-envtest ENVTEST_K8S_VERSION=1.37.0
step fmt-check make fmt-check
step lint make lint
step test make test
step contracts-check make contracts-check
step check-generated make check-generated
step build make build
step controller-coverage make test-controller-coverage
step supervisor-test make supervisor-test
step smoke-cleanup-test make smoke-cleanup-test
step kind-config-test make kind-config-test
step make-args-test make make-args-test
step image-scan-test make image-scan-test
step mock-smoke make mock-smoke
step secrets make secrets
step secrets-history make secrets-history
step secrets-selftest make secrets-selftest
git diff --check $BASE HEAD > "$R/git-diff-check.log" 2>&1; echo $? > "$R/git-diff-check.exit"
git diff --exit-code $BASE HEAD -- go.mod go.sum api config deploy mockmodel cmd internal > "$R/product-diff.log" 2>&1; echo $? > "$R/product-diff.exit"
git status --short > "$R/status-after.txt" 2>&1
echo done > "$R/DONE"
