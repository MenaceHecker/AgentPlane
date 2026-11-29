# ADR-008: Tenant namespace, ownership and cleanup policy

Status: Accepted (the seven decisions below, as approved by the owner in the P1-T2 plan); implementation details not listed here are not decisions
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

## Decision (all seven owner-approved in the plan)
1. **Namespace identity.** The namespace name is `Tenant.metadata.name`, and the namespace carries the label `agentplane.io/tenant=<name>`. The CRD schema is not changed. Before creating anything the name must be a DNS-1123 label of at most 63 characters; otherwise the Tenant gets `Ready=False, Reason=InvalidTenantName`, nothing is created and the Tenant stays available for correction.
2. **Ownership and conflicts.** A managed namespace and each managed child carry both `agentplane.io/tenant=<name>` and `agentplane.io/tenant-uid=<Tenant UID>`. An existing object without both exact markers, or with another UID, is foreign: it is never patched, adopted or deleted, and the Tenant reports `Ready=False, Reason=OwnershipConflict`. No cross-scope ownerReferences are set. Owned children are watched by these markers and enqueue the matching Tenant.
3. **Quota mapping.** `spec.quota.cpu` maps to `requests.cpu` and `limits.cpu`, `spec.quota.memory` to `requests.memory` and `limits.memory`, and `spec.quota.pods` to `pods`. Quantities are copied exactly, never through floats.
4. **LimitRange.** One `Container` LimitRange whose `max.cpu` and `max.memory` equal the Tenant quota. No defaults, minimums or request-to-limit ratios, because the API has no fields for them.
5. **Default deny.** One NetworkPolicy selecting all pods, with policy types Ingress and Egress and no allow rules. Gateway and DNS exceptions belong to later planned work. A NetworkPolicy object is only enforced by a CNI that implements it; kind's default network does not.
6. **RBAC.** One namespaced Role and RoleBinding for the group `agentplane.io:tenant:<Tenant.metadata.name>`, allowing only `get`, `list` and `watch` on Pods, Services, Events, ResourceQuotas, LimitRanges, NetworkPolicies, Deployments and `agentplane.io` Agents in that namespace. No Secrets, writes, wildcards or cluster-wide permissions. The group is a naming convention: nothing here creates or authenticates users.
7. **Deletion.** The finalizer `agentplane.io/tenant-cleanup` is added before the namespace is created. When deletion is requested, the controller deletes only a namespace whose name and both markers still match this Tenant's UID, requeues until it is NotFound, and only then removes the finalizer. Deleting the namespace deletes everything inside it, which is intended because the namespace is exclusively the Tenant's. If ownership cannot be proved or deletion fails, the finalizer stays, a condition and event say so, and the controller retries. The finalizer is never removed to hide incomplete cleanup.

## Consequences
- A Tenant whose name equals an existing foreign namespace (for example `default`) never gets that namespace. It is held in `OwnershipConflict`. Because the finalizer is added before the namespace is handled (decision 7), deleting such a Tenant also waits until an operator resolves the conflict or removes the finalizer by hand; the controller will not take that decision.
- The names of the five children are fixed, so a foreign object of that name inside an owned namespace is also a conflict.
- The controller needs permission to manage these kinds and to grant the Role's permissions. Manager RBAC and deployment are not part of this decision; they come with the controller deployment work.
- No admission rule on quantities exists: a negative quota value the schema accepts is rejected by the API server for the ResourceQuota and reported as a reconcile failure.
- Network isolation is not claimed from the NetworkPolicy object.

## Requirement mapping
| Requirement | How this decision addresses it | Enforced at (phase / component) |
| --- | --- | --- |
| FR-CTL-1 | A Tenant creates its own namespace with the tenant label | Phase 1, Tenant controller |
| FR-CTL-3 | Quota, limit range, default-deny policy and RBAC per Tenant, applied without adopting foreign objects | Phase 1, Tenant controller |
| FR-CTL-6 | Conditions and events report observed state only | Phase 1, Tenant controller |
| NFR-7 | Behavior is tested against real API servers | Phase 1, envtest suites |

## Validation
Envtest suites on Kubernetes 1.35.0 and 1.37.0 (P1-T2 run report). Nothing here is a measured result before that report exists.

## Owner acceptance
- Evidence: the owner approved the P1-T2 plan and its seven decisions on 2026-11-29 (recorded in `agents/plans/P1-T2.md`, status line).
- Accepted by owner: yes, the seven decisions above. The finalizer-placement consequence in the first Consequences bullet follows from decision 7 as written and has not been separately discussed with the owner.
