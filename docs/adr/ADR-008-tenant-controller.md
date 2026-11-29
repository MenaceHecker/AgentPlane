# ADR-008: Tenant namespace, ownership and cleanup policy

Status: Accepted (decisions 1 to 3 and 5 to 6 as approved in the original P1-T2 plan; decisions 4 and 7 as revised and approved by the owner on 2026-11-29); implementation details not listed here are not decisions
Requirements: FR-CTL-1, FR-CTL-3, FR-CTL-6, NFR-7 (NFR-4's measured drift target belongs to P1-T6)
Plan: [P1-T2](../../agents/plans/P1-T2.md)

## Context
A Tenant is a cluster-scoped resource. The Tenant controller (P1-T2) turns it into a namespace with a quota, a limit range, a default-deny network policy and read-only RBAC. Several behaviors are not fixed by the requirements: what the namespace is called, how the controller recognizes its own objects without adopting someone else's, how the quota maps to Kubernetes quota resources, which RBAC subject and verbs are granted, and when a Tenant may finish deleting. The P1 roadmap asked for these to be explicit before implementation.

## Options considered
| Topic | Options | Outcome |
| --- | --- | --- |
| Namespace name | Tenant name; a prefixed name; a generated name | The Tenant's name, unchanged, so the future namespace-to-tenant mapping (ADR-005, section 4) is direct |
| Ownership marker | ownerReference; labels; annotations | Two labels. A namespaced object cannot name a cluster-scoped owner, so ownerReferences are not used |
| Foreign same-name object | Adopt and patch; overwrite; refuse | Refuse and report |
| Deletion | Remove the finalizer at once; wait for the namespace to be gone | Wait, and retain the finalizer while cleanup is incomplete |
| LimitRange type | Container maxima; Pod maxima; explicit defaults; no LimitRange | Pod maxima (revised decision 4). A Container item is defaulted by the API server (see decision 4) |
| Finalizer placement | Always first; only after a namespace preflight | After an uncached namespace preflight (revised decision 7) |

## Decision (all seven owner-approved in the plan)
1. **Namespace identity.** The namespace name is `Tenant.metadata.name`, and the namespace carries the label `agentplane.io/tenant=<name>`. The CRD schema is not changed. Before creating anything the name must be a DNS-1123 label of at most 63 characters; otherwise the Tenant gets `Ready=False, Reason=InvalidTenantName`, nothing is created and the Tenant stays available for correction.
2. **Ownership and conflicts.** A managed namespace and each managed child carry both `agentplane.io/tenant=<name>` and `agentplane.io/tenant-uid=<Tenant UID>`. An existing object without both exact markers, or with another UID, is foreign: it is never patched, adopted or deleted, and the Tenant reports `Ready=False, Reason=OwnershipConflict`. No cross-scope ownerReferences are set. Owned children are watched by these markers and enqueue the matching Tenant.
3. **Quota mapping.** `spec.quota.cpu` maps to `requests.cpu` and `limits.cpu`, `spec.quota.memory` to `requests.memory` and `limits.memory`, and `spec.quota.pods` to `pods`. Quantities are copied exactly, never through floats.
4. **LimitRange (revised and owner-approved 2026-11-29; supersedes the original Container choice).** One `Pod` LimitRange item whose `max.cpu` and `max.memory` equal the Tenant quota. This is a per-Pod ceiling, not a per-container ceiling. The original decision (a `Container` item with the same maxima and "no defaults") could not be implemented: on both pinned API servers (1.35.0 and 1.37.0) the API server itself fills `default` and `defaultRequest` of a Container item from `max`, even though the controller sets neither, which would give every container without its own resources a request equal to the whole Tenant quota. A Pod item is not defaulted, so no request or limit defaults exist, and an Agent with omitted resources stays without them. The ResourceQuota remains the aggregate namespace limit. The controller compares and writes only the fields it owns (`type` and `max`), so anything the API server adds is never treated as drift.
5. **Default deny.** One NetworkPolicy selecting all pods, with policy types Ingress and Egress and no allow rules. Gateway and DNS exceptions belong to later planned work. A NetworkPolicy object is only enforced by a CNI that implements it; kind's default network does not.
6. **RBAC.** One namespaced Role and RoleBinding for the group `agentplane.io:tenant:<Tenant.metadata.name>`, allowing only `get`, `list` and `watch` on Pods, Services, Events, ResourceQuotas, LimitRanges, NetworkPolicies, Deployments and `agentplane.io` Agents in that namespace. No Secrets, writes, wildcards or cluster-wide permissions. The group is a naming convention: nothing here creates or authenticates users.
7. **Namespace preflight and deletion (revised and owner-approved 2026-11-29; supersedes the original "finalizer first, always").**
   - Before the finalizer is added, the controller reads the same-name namespace through the uncached API reader. A foreign namespace is reported as `OwnershipConflict` and **no finalizer is added**, so deleting that Tenant is not stranded.
   - If the namespace is absent, the finalizer is added **before** the namespace is created. If it is already owned by this Tenant's UID, the finalizer is added before the children are reconciled.
   - If namespace creation loses a race to a foreign namespace, and this reconcile had just added the finalizer before creating anything, that newly added finalizer is removed and the conflict is reported. If the finalizer already existed, or ownership had been established earlier, the finalizer is kept when the namespace is replaced by one that cannot be proved ours, and an operator must resolve it.
   - On deletion the controller deletes only a namespace that carries both exact ownership markers (with a UID precondition), requeues until it is NotFound, and only then removes the finalizer `agentplane.io/tenant-cleanup`. Deleting the namespace deletes everything in it, which is intended because it is exclusively the Tenant's. If ownership cannot be proved or deletion fails, the finalizer stays, a condition and event say so, and the controller retries. The finalizer is never removed to hide incomplete cleanup.

## Consequences
- A Tenant whose name equals an existing foreign namespace (for example `default`) never gets that namespace. It is held in `OwnershipConflict` without a finalizer, so it can still be deleted. The remaining trap is a namespace replaced by a foreign one after ownership was established: the finalizer stays and an operator must resolve it.
- The LimitRange is a per-Pod ceiling only. Nothing limits an individual container beyond the Pod maximum and the namespace quota.
- The names of the five children are fixed, so a foreign object of that name inside an owned namespace is also a conflict.
- The controller needs permission to manage these kinds and to grant the Role's permissions. Manager RBAC and deployment are not part of this decision; they come with the controller deployment work.
- No admission rule on quantities exists: a negative quota value the schema accepts is rejected by the API server for the ResourceQuota and reported as a reconcile failure.
- Network isolation is not claimed from the NetworkPolicy object.

## Requirement mapping
| Requirement | How this decision addresses it | Enforced at (phase / component) |
| --- | --- | --- |
| FR-CTL-1 | A Tenant creates its own namespace with the tenant label | Phase 1, Tenant controller |
| FR-CTL-3 | Quota, per-Pod limit range, default-deny policy and RBAC per Tenant, applied without adopting foreign objects | Phase 1, Tenant controller |
| FR-CTL-6 | Conditions and events report observed state only | Phase 1, Tenant controller |
| NFR-7 | Behavior is tested against real API servers | Phase 1, envtest suites |

## Validation
Envtest suites on Kubernetes 1.35.0 and 1.37.0 (P1-T2 run report). Nothing here is a measured result before that report exists.

## Owner acceptance
- Evidence: the owner approved the P1-T2 plan and its seven original decisions on 2026-11-29, then explicitly approved the revised decision 4 (Pod-type maxima) and revised decision 7 (namespace preflight and finalizer policy) on 2026-11-29. Both are recorded in `agents/plans/P1-T2.md` (status line, decisions 4 and 7, and Risks) and in the tracker.
- Accepted by owner: yes, decisions 1 to 3 and 5 to 6 as originally written, and decisions 4 and 7 as revised above. The original Container LimitRange and finalizer-first wordings are superseded and are no longer decisions.
