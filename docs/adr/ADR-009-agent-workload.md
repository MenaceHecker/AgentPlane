# ADR-009: Agent workload contract

Status: Accepted (the ten decisions below, approved by the owner as part of the P1-T3 plan); anything not listed is not a decision
Requirements: FR-CTL-2, FR-CTL-3, FR-CTL-6, NFR-7
Plan: [P1-T3](../../agents/plans/P1-T3.md)

## Context
The Agent controller (P1-T3) turns an Agent into a ServiceAccount, a Deployment and a Service. The requirements and the Agent API do not say which container port an agent listens on, how a Pod is hardened, what an omitted replica count means, or what the controller does when the namespace is not provably a Tenant's. ADR-003 lists hardening controls as Proposed, and ADR-008 gave the Tenant a Pod-type LimitRange that refuses a Pod without cpu and memory limits, so the controller must not create workloads that cannot be admitted. This ADR fixes these choices so the implementer does not guess.

## Options considered
| Topic | Options | Outcome |
| --- | --- | --- |
| Resources | Default missing values; reject missing values | Reject: no defaults, positive cpu and memory in requests and limits, requests not above limits |
| Child cleanup | Finalizer on the Agent; ownerReference and garbage collection | ownerReference to the Agent; no Agent finalizer |
| Service port | A new API field; a fixed port | Fixed TCP 8080 (no API change) |
| Ownership of a foreign same-name child | Adopt; overwrite; refuse | Refuse and report |

## Decision (owner-approved with the P1-T3 plan)
1. **Placement and ownership.** The Agent's namespace must map to exactly one live Tenant with a non-empty UID, and the namespace's `agentplane.io/tenant` and `agentplane.io/tenant-uid` labels must match that Tenant (ADR-008 decision 2). The Tenant and the namespace are read through the uncached reader. If the Tenant is missing or deleting, the namespace is terminating or not a Tenant namespace, or the labels conflict, no child is created or patched and the Agent reports a false current Ready and Reconciled condition with a stable reason. Every child carries the Tenant name and UID and the Agent name and UID as labels. A same-name child without all four exact labels and a controller ownerReference to the current Agent's UID is foreign: it is never adopted, patched or deleted.
2. **Child ownership and deletion.** The namespaced Agent is the controller owner of its ServiceAccount, Deployment and Service. No cross-namespace or Tenant ownerReference is set. There is no Agent finalizer: deletion relies on Kubernetes garbage collection of the owned children, and a terminating Agent is not reconciled into new children. Tenant namespace deletion stays the Tenant controller's cleanup boundary. Envtest cannot exercise the garbage collector, and no test claims it does.
3. **Image and command.** `spec.image` is copied exactly. `command` and `args` stay unset so the image entrypoint runs. No provider credential, endpoint, gateway setting or undocumented environment variable is injected; model and gateway integration are Phase 2.
4. **Replicas.** An absent `spec.replicas` means one replica; an explicit zero stays zero. The default is never written back to the Agent. At zero replicas the Agent is `Reconciled=True` and `Ready=False` with reason `ScaledToZero`. Otherwise `Ready=True` only when the Deployment has observed the current generation and all desired replicas are updated and available.
5. **Resources.** Before any child is written the controller requires positive cpu and memory in both requests and limits, and requests not above their corresponding limits. Anything else is a stable false condition with no child writes. The whole `spec.resources` is copied to the single container (extra resource names unchanged), with no defaults. The API server's LimitRange and ResourceQuota stay authoritative for the Tenant's per-Pod and aggregate ceilings; the controller does not duplicate them or the P1-T4 budget webhook.
6. **Service.** A ClusterIP Service with one TCP port 8080 targeting container port 8080; the container declares the matching named port `http`/TCP. The selector uses the Agent and Tenant labels exactly. The Agent API has no port field and the requirements do not specify one, so 8080 is a choice made here, not an existing contract, and the Service provides discovery only: it does not prove the process listens or serves.
7. **ServiceAccount.** Named after the Agent, with `automountServiceAccountToken: false` on the account and on the Pod. No Role, RoleBinding or Secret access is added. Phase 2 may add an explicitly projected, audience-bound token in its own reviewed change.
8. **Pod hardening.** An omitted or `hardened` `sandboxClass` maps to the ADR-003 baseline: non-root, read-only root filesystem, no privilege escalation, all capabilities dropped, `RuntimeDefault` seccomp. Privileged mode, host networking, host PID, host IPC, hostPath and host ports are never set. An image that cannot run under this contract stays unready; controls are not weakened to make it start. This is configuration, not a claim that Pod Security Admission, Gatekeeper, NetworkPolicy, registry policy or tenant isolation is enforced.
9. **Node scheduling.** `nodeSelector agentplane.io/pool=tenant` and a toleration for `agentplane.io/pool=tenant:NoSchedule`, matching `deploy/kind/config.yaml`. This expresses placement intent only, not an isolation boundary.
10. **Conditions and events.** `Reconciled=True` means the current generation passed local workload validation and all three owned child specs match. `Ready` reflects observed Deployment availability as in decision 4. Errors, conflicts, invalid resources and rollout progress have stable reasons and messages. The top-level `observedGeneration` advances only after a full successful pass. Events are emitted for condition transitions and meaningful failures, never for a no-op pass. `BudgetExhausted` and `PolicyViolation` are not written, because nothing here enforces them.

## Consequences
- An Agent that omits requests or limits is not admitted to a Pod; the controller reports `InvalidResources` instead of defaulting. This closes the follow-up recorded in the P1-T2 report.
- An image that runs as root, writes to its root filesystem, or does not listen on 8080 stays unready or undiscoverable. That is intended.
- A recreated Agent of the same name sees its predecessor's children as foreign until garbage collection removes them.
- Pod-level and aggregate admission can still reject a Pod after the Deployment object is accepted. Reconciling the objects and Pod availability are different things.
- The manager needs RBAC for these kinds; manager RBAC and deployment are not part of this decision.

## Requirement mapping
| Requirement | How this decision addresses it | Enforced at (phase / component) |
| --- | --- | --- |
| FR-CTL-2 | An Agent produces a ServiceAccount, Deployment and Service in its Tenant namespace | Phase 1, Agent controller |
| FR-CTL-3 | Owned resources without foreign adoption, placed on the tenant pool, hardened | Phase 1, Agent controller |
| FR-CTL-6 | Conditions, observedGeneration and events reflect observed state | Phase 1, Agent controller |
| NFR-7 | Behavior is tested against real API servers | Phase 1, envtest suites |

## Validation
Envtest suites on Kubernetes 1.35.0 and 1.37.0 (P1-T3 run report). The envtest API server has no Deployment or ReplicaSet controller and no garbage collector, so rollout and cleanup are exercised only with labelled stand-ins that the tests name. Nothing here is a measured result before that report exists.

## Owner acceptance
- Evidence: the owner approved the P1-T3 plan in the session (“I approve P1-T3”), recorded in `docs/PROGRESS.md`. The plan lists these ten decisions as its proposed workload contract; the owner approved the plan as written.
- Accepted by owner: yes, decisions 1 to 10 as written. Port 8080 (decision 6) is expressly a choice of this plan, not an existing contract.
