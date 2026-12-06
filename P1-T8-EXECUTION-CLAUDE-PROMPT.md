# Claude Code prompt: execute P1-T8

Mode: execute and test the owner-approved P1-T8 plan. Work on branch
`phase-1/netpol-enforcement`, currently based on `origin/main` with the P1-T8 plan, approval,
and cluster-authorization commits. Read `AGENTS.md`, `docs/PROGRESS.md`,
`agents/plans/P1-T8.md`, `deploy/kind/config.yaml`, `internal/controller/tenant_resources.go`,
and the relevant tests before changing files. Follow the plan commit by commit.

The owner approved the exact plan and authorized creating and using only the dedicated cluster
`agentplane-p1-netpol`. The owner separately authorized deleting that exact cluster after the
complete run evidence is recorded and all fixtures are verified absent. This does not authorize
reuse or modification of `agentplane-p1` or `agentplane-p1-exit`, or deletion of any other
cluster. Do not run cloud or provider commands. Do not merge or declare Phase 1 complete.

The approval authorizes the complete plan scope, including its test-only Cilium v1.20.5 install,
the controller-created NetworkPolicy enforcement matrix, and the enforcement-off sensitivity
control. Use only the Cilium image digests and settings pinned in `agents/plans/P1-T8.md`.
Never add policy exceptions or change Tenant controller policy behavior.

## Execution requirements

- Preserve the existing unrelated workspace state. Do not stage, edit, delete, or commit the
  untracked requirements DOCX, root prompts other than the execution prompt if needed, or the
  pre-existing deleted prompt files. Stage only files belonging to P1-T8.
- Implement the plan's commits in order, keeping each commit small and Conventional Commits
  formatted. Stop and report in `agents/runs/P1-T8.md` if the implementation needs a scope or
  design change; do not improvise.
- Run every offline acceptance command in the plan and record command, exit status, relevant raw
  output, versions, and git status in the run report. The Helm chart render may contact only the
  pinned chart registry and must not access a cluster. Preserve raw logs faithfully; disclose any
  redaction or transformation.
- Before any live command, use a private 0700 directory and fresh private kubeconfig, unset
  ambient `KUBECONFIG`, and verify that `agentplane-p1-netpol` is absent. If it exists or identity
  is ambiguous, stop without modifying it. Never inspect or mutate either existing Phase 1
  cluster. Keep the user's current context unchanged.
- Create the cluster only with the exact name and command in the plan. Verify its private
  kubeconfig contains only the dedicated cluster and uses
  `kind-agentplane-p1-netpol` as current context. Every kubectl and Helm API command must use the
  private kubeconfig and explicit context; the manager receives only the private kubeconfig and
  required `--leader-election-namespace default`.
- Stop before creating Tenant fixtures if the pinned node image, kernel, Cilium version, image
  digests, CNI readiness, topology, or Pod CIDR do not match the approved plan. Fail closed on
  CNI/readiness or positive-control failures. A timeout is not a passing denial unless the
  destination listener is independently healthy and all same-run positive controls pass.
- Run the complete connectivity matrix once. Do not rerun or retry a failed matrix to hide a
  failure. Run the policy-absent sensitivity control as separately labelled evidence, restore the
  controller-created policy, and verify baseline denies before proceeding.
- Record object names, kinds, namespaces, UIDs, run labels, commands, connectivity results,
  timing, image IDs/digests, context comparison, and cleanup results under `agents/runs/P1-T8/`.
  If ownership verification or fixture cleanup fails, stop, retain evidence and the cluster, and
  do not force finalizers or clean up unrelated objects.
- Reap the manager before removing its owned workdir. Do not remove the private run evidence
  until the run report and raw logs have been saved.
- Delete fixtures only after verifying their recorded UIDs and ownership markers. Once the full
  run report and raw evidence are safely recorded and all fixtures are verified absent, recheck
  that the exact cluster `agentplane-p1-netpol` exists and run only
  `kind delete cluster --name agentplane-p1-netpol`. Record its exit status and verify that exact
  cluster name is absent. Do not use `kind-down`, wildcard cleanup, or delete any other cluster.
- Update `docs/PROGRESS.md` to `IN_PROGRESS` during execution and `READY_FOR_REVIEW` only after
  the planned checks and evidence are complete. Never mark P1-T8 APPROVED/MERGED or Phase 1
  complete. Commit the run report and tracker update, then follow the repository's executor
  handoff instructions. Do not merge.

The tested claim is limited to the enumerated TCP/DNS paths on this local kind/Cilium setup. Do
not claim AKS/production behavior, universal isolation, ICMP behavior, gateway egress policy,
or Phase 1 completion.
