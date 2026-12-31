# AgentPlane developer entry points. Default target prints help and creates nothing.

SHELL := /bin/bash
.DEFAULT_GOAL := help

# Pinned tool versions. CI installs the same versions (see .github/workflows/ci.yml).
GOLANGCI_LINT_VERSION ?= 2.15.0
GITLEAKS_VERSION ?= 8.30.1
KIND_VERSION ?= 0.31.0
# Trivy. Not named TRIVY_*: Trivy reads TRIVY_* environment variables as flags.
IMAGE_SCANNER_VERSION ?= 0.76.2
MOCK_IMAGE ?= agentplane/mockmodel:p0
# Kubernetes version of the disposable envtest API server: exactly 1.35.0 or 1.37.0 (P1-T1). The generator
# pins (controller-tools, setup-envtest) are fixed in scripts/api-tools.sh and are not make inputs.
ENVTEST_K8S_VERSION ?= 1.35.0

# Local kind cluster name. Only this named cluster is ever created or deleted.
KIND_CLUSTER_NAME ?= agentplane

# Values a caller supplies are DATA, never Make or shell syntax (review P0-T5-r1, finding 3, and
# r2, finding 2). They used to be pasted into shell recipes between quotes, so a quote in a value
# ran as shell code, and Make re-reads a value ($(shell ...), $(VAR), $$) whenever it expands or
# exports it, even for a variable the Makefile never mentions.
#
# DATA_VARS is the complete list of supported data inputs: the values the recipes and scripts
# read. Each one that is defined (on the command line, in the environment or above) is captured
# as raw text ($(value ...) is not scanned again) into a simple variable, exported, and used by
# recipes only through the environment ("$$VAR"), where the shell expands it once and never
# parses it. A literal dollar sign survives unchanged. Scripts then validate the values before
# any tool runs. An undefined variable stays undefined, so nothing is exported as empty.
#
# What this does NOT and cannot protect, because it is executable Make syntax and not data:
#   * the Makefile itself, `-f`/`--file`, `--eval`, `include`, and Make flags (MAKEFLAGS);
#   * an immediate assignment on the command line (`VAR:=...` or `VAR::=...`), which Make
#     expands while reading its arguments, before any line of this file runs;
#   * a command-line value for a variable that is NOT in DATA_VARS: Make expands every exported
#     command-line variable's value, so `$(shell ...)` in it runs.
# Whoever writes the make command line controls Make; this section only keeps the supported
# VALUES from being interpreted. Add a variable to DATA_VARS before a script starts reading it
# (scripts/test-make-args.sh fails if the list and the documentation disagree).
DATA_VARS := GOLANGCI_LINT_VERSION GITLEAKS_VERSION KIND_VERSION IMAGE_SCANNER_VERSION MOCK_IMAGE \
  KIND_CLUSTER_NAME MOCK_ARGS KIND_CONFIG KINDSHAPE_BIN SCAN_EVIDENCE_DIR TMPDIR KUBECONFIG \
  ENVTEST_K8S_VERSION

define capture_data
ifneq ($$(origin $(1)),undefined)
override $(1) := $$(value $(1))
export $(1)
endif
endef
$(foreach v,$(DATA_VARS),$(eval $(call capture_data,$(v))))

.PHONY: help
help: ## List available targets
	@echo "AgentPlane make targets:"
	@awk 'BEGIN {FS = ":.*## "} /^[a-zA-Z0-9_-]+:.*## / {printf "  %-20s %s\n", $$1, $$2}' $(MAKEFILE_LIST)
	@echo ""
	@echo "Variables: KIND_CLUSTER_NAME (default: agentplane)"

.PHONY: kind-up
kind-up: ## Create the labeled local kind cluster, or accept a compatible one (never recreates)
	@scripts/kind-cluster.sh up "$$KIND_CLUSTER_NAME"

.PHONY: kind-down
kind-down: ## Delete exactly the named local kind cluster (destroys its workloads; needs owner approval)
	@scripts/kind-cluster.sh down "$$KIND_CLUSTER_NAME"

.PHONY: make-args-test
make-args-test: ## Test that Make variables reach the scripts as data: quotes, substitutions and metacharacters execute nothing (stub tools)
	@scripts/test-make-args.sh

.PHONY: kind-config-test
kind-config-test: ## Test the kind topology, node-shape checks and cluster targeting with stub tools (no Docker, no cluster)
	@scripts/test-kind-cluster.sh

.PHONY: netpol-chart-check
netpol-chart-check: ## Render and validate the pinned Cilium chart (registry access only; no cluster)
	@set -o pipefail; helm template cilium oci://quay.io/cilium/charts/cilium --version 1.20.5 -f deploy/kind/netpol/cilium-values.yaml | python3 -I scripts/check_cilium_chart.py

.PHONY: netpol-harness-test
netpol-harness-test: ## Offline P1-T8 harness safety tests (stub-only; no cluster, Docker, network, cloud or provider)
	@python3 -I -m unittest discover -s scripts/tests -p 'test_network_policy.py' -v

.PHONY: fmt-check
fmt-check: ## Check Go formatting without modifying files
	@scripts/check-go.sh fmt-check

.PHONY: lint
lint: ## Run golangci-lint (pinned version) on the Go module
	@scripts/check-go.sh lint

.PHONY: test
test: ## Run Go unit tests with the race detector
	@scripts/check-go.sh test

.PHONY: secrets
secrets: ## Scan tracked working-tree files with gitleaks (redacted output)
	@scripts/scan-secrets.sh

.PHONY: mock-run
mock-run: ## Run the deterministic mock model on loopback (Ctrl-C to stop; MOCK_ARGS for flags)
	@go run ./cmd/mockmodel $$MOCK_ARGS

.PHONY: mock-smoke
mock-smoke: ## Start a disposable mock model, check determinism and streaming, stop and reap it (needs go, python3)
	@scripts/mock-smoke.sh

.PHONY: mock-image
mock-image: ## Build the nonroot local mock model image (agentplane/mockmodel:p0; needs Docker; pushes nothing)
	@command -v docker >/dev/null 2>&1 || { echo "ERROR: docker not found." >&2; exit 1; }
	@docker info >/dev/null 2>&1 || { echo "ERROR: the Docker daemon is not reachable. Start Docker and retry." >&2; exit 1; }
	docker build --provenance=false --sbom=false -f mockmodel/Dockerfile -t "$$MOCK_IMAGE" .

.PHONY: mock-image-scan
mock-image-scan: ## Scan the mock image with pinned Trivy; fail on fixable HIGH/CRITICAL (needs network for the database)
	@SCAN_TRIVY_VERSION="$$IMAGE_SCANNER_VERSION" scripts/scan-mock-image.sh "$$MOCK_IMAGE"

.PHONY: image-scan-test
image-scan-test: ## Test the image scan gate with fixture reports and stub tools (no Docker, no network)
	@scripts/test-image-scan.sh

.PHONY: supervisor-test
supervisor-test: ## Unit tests of the owned-child supervision library (needs python3; identity cases use a fake adapter, nothing real is signalled)
	@python3 -I -m unittest discover -s scripts/tests -p 'test_owned_process.py' -v
	@python3 -I -m unittest discover -s scripts/tests -p 'test_owned_workdir.py' -v
	@python3 -I -m unittest discover -s scripts/tests -p 'test_repeat_owned_process.py' -v

.PHONY: smoke-cleanup-test
smoke-cleanup-test: ## Test the temp-directory helper and the Python supervisor, workdir and smoke-runner suites (needs bash and python3)
	@scripts/test-owned-process.sh

.PHONY: secrets-history
secrets-history: ## Scan every line ever added to go.sum (gitleaks' default history scan skips go.sum)
	@scripts/scan-secrets.sh --go-sum-history

.PHONY: secrets-selftest
secrets-selftest: ## Regression-test the secret scanner itself (needs gitleaks)
	@scripts/test-secrets.sh

.PHONY: contracts-check
contracts-check: ## Validate gateway and audit contract fixtures (needs go and python3)
	@scripts/check-contracts.sh

.PHONY: tools
tools: ## Install the pinned controller-gen and setup-envtest into ./bin (go install @version; nothing global)
	@scripts/api-tools.sh tools

.PHONY: generate
generate: ## Regenerate the API deepcopy code with the pinned controller-gen
	@scripts/api-tools.sh generate

.PHONY: manifests
manifests: ## Regenerate the Tenant and Agent CRDs under config/crd/bases with the pinned controller-gen
	@scripts/api-tools.sh manifests

.PHONY: check-generated
check-generated: ## Regenerate and fail if api/ or config/crd/ drift from the committed files (commits nothing)
	@scripts/api-tools.sh check-generated

.PHONY: test-envtest
test-envtest: ## Run the CRD admission suites on a disposable local API server (ENVTEST_K8S_VERSION=1.35.0 or 1.37.0)
	@scripts/api-tools.sh test-envtest

.PHONY: fleet-test
fleet-test: ## Offline agent fleet tests (temporary git repo, stub agents)
	@python3 -I -m unittest discover -s scripts/tests -p 'test_agent_fleet.py' -v
	@python3 -I -m unittest discover -s scripts/tests -p 'test_fleet_*.py' -v

.PHONY: fleet-export-probe-test
fleet-export-probe-test: ## Offline tests of the owner-gated export probe (fake Docker only; the live probe has no make target)
	@python3 -I -m unittest discover -s scripts/tests -p 'test_fleet_validation.py' -v

.PHONY: drift-harness-test
drift-harness-test: ## Offline tests of the drift harness: stub tools only, no Docker, kind, cluster, network, cloud or provider
	@python3 -I -m unittest discover -s scripts/tests -p 'test_drift.py' -v

.PHONY: test-drift
test-drift: ## LIVE (owner-authorized): measure controller drift correction on the EXISTING kind cluster agentplane-p1; never creates or deletes a cluster
	@python3 -I scripts/test-drift.py --cluster "$$KIND_CLUSTER_NAME"

.PHONY: test-controller-coverage
test-controller-coverage: ## Per-controller statement coverage gate: Tenant and Agent controller source each must reach 70 percent (runs envtest 1.35.0; profiles under coverage/)
	@python3 -I -m unittest discover -s scripts/tests -p 'test_controller_coverage.py' -v
	@python3 -I scripts/controller-coverage.py run

.PHONY: build
build: ## Build the controller manager scaffold into ./bin/manager (builds only; never runs or deploys it)
	@mkdir -p bin && go build -trimpath -o bin/manager ./cmd/manager
