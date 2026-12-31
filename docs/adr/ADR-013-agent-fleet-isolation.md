# ADR-013: Docker-isolated fleet runs with host-only API credentials

Status: Accepted for D1–D5/Revision 2 and offline Revision 3 commits 11a–11c; runtime unverified
Requirements: NFR-8, NFR-9; AGENTS.md owner gates and role separation; PR44 F1–F14/E1
Plan: [P2-T11](../../agents/plans/P2-T11.md)

## Context

PR44 at f11d544 permits arbitrary execution through allowed tools, exposes shared Git/approval state, and executes trial checks on the host. The recorded findings and reproductions are in [agents/runs/PR44.md](../../agents/runs/PR44.md). Prefix denials cannot isolate arbitrary Go, Python, Make, hooks or test code. At initial planning both CLIs used the owner's subscription logins; that state must not enter an unattended task environment.

## Options considered

| Option | Summary | Main trade-offs |
| --- | --- | --- |
| Prefix rules or native command sandbox only | Restrict selected shell commands | Does not establish the required whole-process/credential boundary; rejected. |
| One isolated Linux container per run | Docker Desktop on macOS, linux/arm64, private source/Git data | Owner selected; trusts Docker Desktop/VM/kernel and requires runtime validation. |
| VM/native or other platforms | Different whole-process boundaries | Outside the owner-selected scope. |
| Subscription cache or API key inside a container | Let the CLI authenticate directly | Exposes credentials to task code; rejected. |
| Host-side credential injection | Provider API keys remain in host proxy; clients use a private local gateway | Owner selected; API billing accepted; proxy/transport become security-sensitive. |

## Decision

### Explicit owner decisions

The owner supplied the following decisions in the request to finalize P2-T11, recorded verbatim in substance in the plan's Owner decisions table:

1. **D1:** One Linux container for each agent invocation and each trial-merge check, using Docker Desktop for macOS with linux/arm64 only. Include planner, worker, each independent reviewer lens and synthesizer.
2. **D2:** A host-side proxy injects dedicated spend-limited API keys. No model or host credential enters a container. API billing is accepted; the existing subscription logins are not reused.
3. **D3:** Refuse when isolation is unavailable or fails preflight.
4. **D4:** Task P2-T11.
5. **D5:** Stage A implements orchestrator fixes and offline tests; Stage B implements the sandbox. Real runs remain disabled in code until both stages pass review.

The owner subsequently approved Revision 2 and Stage B implementation on 2026-12-29: "Proceed with Stage B and plan Revisiom 2". The plan records the approved content digest and exact scope. This authorizes B0 and offline Stage B implementation; it does not authorize Docker operations, credential provisioning/Keychain access, provider requests, real waves or activation.

### Accepted implementation specification (validation pending)

- Container network none, no host mounts/sockets/devices/privileged namespaces, non-root task identity, capabilities dropped, read-only trusted image and private bounded storage. Pin image content, architecture and CLI versions; effective policy/preflight failure refuses execution.
- A loopback HTTP relay inside an agent container uses a controller-owned Docker exec stdin/stdout stream to the host proxy. No external container networking, host TCP listener or proxy capability secret is needed. Trial checks get no inference relay. The host binds execution identity from its own channel; never from request headers or task files.
- Claude uses ANTHROPIC_BASE_URL and only a public non-secret marker if a nonempty client token is required. Codex uses a no-auth custom provider with Responses wire format. The host strips client authentication and injects its own keys. No subscription cache, real client API key, host credential or credential helper is provided to a container.
- Keys are loaded only by the host proxy from dedicated owner-provisioned Keychain entries. Fixed upstream routes, request/response bounds, credential redaction, conservative spend reservations, cancellation and expiry are mandatory. A public marker does not authenticate the proxy; the owned transport does.
- Private immutable inputs, validated bounded exports, controller-owned approval/review journals and full file/Git-state checks enforce O guarantees. All untrusted test/build/check code is isolated; no repository hook, filter, Makefile or Go/Python code runs on the host as a result of agent input.
- PID 1 lease and host watchdog contain orphaned descendants; verified termination precedes reuse/removal. Unknown cleanup retains resources and fails. Stage A and Stage B leave the real-run code gate false; later activation needs owner authorization and review.

### Accepted Revision 2 retry and lifecycle policy

Before connecting a real backend, B0 must implement the approved finite default
of 3 attempts, including the initial one, with separate durable allowances for
the planner, each task worker, each required reviewer lens, trial checks and
synthesis. Owner-sealed finite overrides are permitted; agents cannot raise
limits. Reserve under the state lock before preflight. Failures, cancellation,
rejected outputs and crashes consume reservations conservatively; code changes,
restart and manual reruns do not reset counters. Exhaustion refuses before
backend access; UNKNOWN remains blocked. Only explicit owner approval of a new
wave with preserved prior evidence can renew an exhausted allowance. The plan
contains the full policy, exact files and acceptance checks.

Stage A's trusted cooperative Limit API is accepted only as a disabled
implementation contract. Stage B must enforce actual bounded runtime I/O,
owned helper processes/watchdog and verified collection. Its cooperative API
must not be misrepresented as preemption of an unresponsive backend. The last
successful cancellation check under the state lock immediately before a ref
move is the explicit publication cutoff; post-cutoff signals may leave that
single transition committed while the invocation fails with a signal exit.

## Revision 3 export amendment — owner-approved for offline commits 11a–11c only

The executor stopped before commit 11. Docker's [copy corner cases](https://docs.docker.com/reference/cli/docker/container/cp/#corner-cases),
[paused exec behavior](https://docs.docker.com/reference/cli/docker/container/exec/#try-to-run-docker-exec-on-a-paused-container)
and [tmpfs lifetime](https://docs.docker.com/engine/storage/tmpfs/) contradict the
Revision 2 combination of direct tmpfs and paused-container archive export.
Documentation checked 2026-12-29; no Docker operation was run. That export path is
blocked, not validated or silently replaced by this proposal.

The approved offline design uses a fresh, bounded Docker local-driver tmpfs
**volume** per invocation and one additional trusted read-only collector
container. Docker documents
[local tmpfs volume options on Desktop](https://docs.docker.com/reference/cli/docker/volume/create/#driver-specific-options--o---opt)
and [read-only volume mounts alongside a writable mount](https://docs.docker.com/engine/storage/volumes/#use-a-read-only-volume).
Direct `--tmpfs` mounts are not shared. The collector mounts before task launch,
keeps the volume mounted while the sole writer's entire PID namespace is
terminated, and reads only after the controller verifies writer death and no
restart. It streams bounded inert data from immutable image code; it executes
no task program, configuration, hook or export script. The controller separately
validates and quarantines the snapshot and proves collector collection/disposal
before publication. A distinct writer-quiesce phase precedes export; whole-domain
`terminate`/`collected` still requires both containers dead. Cancellation skips
export and collects both. Network none, read-only images, dropped capabilities,
non-root task identity and host-only credentials remain mandatory.

This is an explicit auxiliary-container/private-storage exception to the prior
profile. No agent-to-agent storage sharing, host binds, sockets, shared Git or
state is permitted. The collector has no model route or credentials. S enforces
writer death/read-only data access and process boundaries; O enforces allocation,
limits, ownership attestation, capture ordering, parsing, role validation and
publication. All IDs and resource reservations are journaled. Unknown cleanup
fails and blocks resource reuse; tmpfs loss on collector/daemon death is an
honest failed run, never empty successful output or a refunded attempt.

The [Revision 3 plan](../../agents/plans/P2-T11.md#owner-approval-of-revision-3-and-commits-11a11c)
defines commits 11a–11c for offline implementation, followed by a separately
owner-authorized Docker-only feasibility probe before 11d and later integration.
Size/inode enforcement, effective readonly mounts, mount lifetime through writer
termination, aggregate resource bounds and hard cleanup on the selected Desktop
version are **UNVERIFIED**. Neither generic volume documentation nor fake runtime
tests proves them. Probe failure stops work without a writable-root, disk-storage,
privilege or credential fallback. Full CLI/runtime/provider gates and later
activation remain separate. Real execution stays disabled.

**Owner approval recorded (2026-12-30):** The owner approved this private
tmpfs-volume/collector profile for offline implementation of commits 11a–11c
only. Approved pre-record section SHA-256: plan
`c6bac4efe8b08e9c7da364976d0906656bbe5edaa304dcd641675c3bc1e8f96f`; this ADR
section `950d9e4e5306301bcb11dbf3d8d5daeccc71a0b98587f9aa7837288cb12ce96a`;
labeled combined digest `aa095f860e43892ed61154ca6bd6ca6bd7f8f7c00cda7a83db5dbe1676dbb33a`.
The approval does not authorize Docker operations, image preparation, the probe,
11d, commits 12–18, provider requests or real runs. Concrete finite resource
limits remain Claude proposals for owner review. A public linux/arm64 base-image
manifest digest may be looked up without pulling the image. Runtime guarantees
remain unverified; the accepted retry policy is unchanged.

## Consequences

Owner subscription sessions remain untouched. Provider API accounts, dedicated keys, limits and billing must be prepared separately. The proxy is a credential-bearing trusted component, and every received frame is hostile data. Task code can use its run's permitted inference budget; it cannot obtain an upstream credential. Unknown costs/limits refuse requests; provider alerts alone are not assumed to be hard spend caps.

A container is not protection against an unknown runtime/kernel exploit or a malicious host owner. Docker Desktop/VM/kernel, trusted images, controller, proxy and supervisor remain in the trusted computing base. Other platforms and credential placement are out of scope. Native CLI sandbox settings are defense in depth and cannot substitute for the container boundary.

The relay and Linux/arm64 CLI behavior are unverified. Failure to accept the public-marker/no-auth proxy setup, enforce the profile or terminate execution stops the task; it does not authorize a fallback.

## Requirement mapping

| Requirement | How this decision addresses it | Enforced at |
| --- | --- | --- |
| NFR-8 | One documented platform, immutable input/policy versions, reproducible offline and owner validation steps | P2-T11 controller, image and validation harness |
| NFR-9 | No repository/image/log credentials; host-only key injection; existing secret scans retained | P2-T11 proxy, image/export validation and CI |
| Owner approval and role separation | Immutable approved task content and independent exact-commit review records | P2-T11 controller state; sandbox denies agent access |
| PR44 F1/F2/F5/F7/F9/E1 | Isolate arbitrary code, host resources, state and descendants across every role/check | Container/supervisor plus controller validation |
| Remaining PR44 findings | Strict verdicts, complete path checks, mutation detection, resumable transitions and honest failure states | P2-T11 orchestrator |

## Validation

Both CLI gateway configurations are documented: [Claude gateway connection](https://code.claude.com/docs/en/llm-gateway-connect), [Claude gateway protocol](https://code.claude.com/docs/en/llm-gateway-protocol), [Codex authentication](https://learn.chatgpt.com/docs/auth#alternative-model-providers), and [Codex custom providers](https://learn.chatgpt.com/docs/config-file/config-advanced#custom-model-providers). Docker documents [loopback-only network none](https://docs.docker.com/engine/network/drivers/none/) and [interactive exec streams](https://docs.docker.com/reference/cli/docker/container/exec/). These support the primitives/configuration, not a claim that the approved design has been runtime-tested.

The plan defines offline F1–F14/E1 controls and separate owner-authorized Docker-only synthetic CLI/runtime checks, then separately authorized API compatibility smoke checks. No provider calls are allowed from tests or CI. No Docker/provider operation or implementation result is claimed by this ADR. All actual measurements/results must live under agents/runs/P2-T11/.

## Owner acceptance

- Evidence: [Revision 2 approval](../../agents/plans/P2-T11.md#owner-approval-of-revision-2-and-stage-b) records the 2026-12-29 decision and digest; D1–D5 remain in the plan.
- Evidence: [Revision 3 approval](../../agents/plans/P2-T11.md#owner-approval-of-revision-3-and-commits-11a11c) records the 2026-12-30 owner decision and approved content digests. Authorization is offline implementation of 11a–11c only, not runtime validation or task/phase completion.
