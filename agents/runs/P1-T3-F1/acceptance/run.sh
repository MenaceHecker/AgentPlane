R="$1"; cd "$R/src"
step(){ n="$1"; shift; "$@" > "$R/$n.log" 2>&1; echo $? > "$R/$n.exit"; }
step go-test-controller go test -count=1 -v ./internal/controller
step envtest-1.35.0 make test-envtest ENVTEST_K8S_VERSION=1.35.0
step envtest-1.37.0 make test-envtest ENVTEST_K8S_VERSION=1.37.0
step controller-coverage make test-controller-coverage
step fmt-check make fmt-check
step lint make lint
step test make test
step contracts-check make contracts-check
step check-generated make check-generated
step build make build
step drift-harness-test make drift-harness-test
step supervisor-test make supervisor-test
step smoke-cleanup-test make smoke-cleanup-test
step kind-config-test make kind-config-test
step make-args-test make make-args-test
step image-scan-test make image-scan-test
step mock-smoke make mock-smoke
step secrets make secrets
step secrets-history make secrets-history
step secrets-selftest make secrets-selftest
step git-diff-check git diff --check origin/main HEAD
git diff --exit-code origin/main HEAD -- go.mod go.sum api config deploy mockmodel internal/controller/tenant_controller.go internal/controller/tenant_resources.go internal/controller/tenant_status.go cmd > "$R/scope-diff.log" 2>&1; echo $? > "$R/scope-diff.exit"
echo done > "$R/DONE"
