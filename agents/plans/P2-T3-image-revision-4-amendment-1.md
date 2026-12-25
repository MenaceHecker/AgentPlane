# Proposal P2-T3 Revision 4 amendment 1: archive contract
Status: OWNER-APPROVED for offline implementation and independent review only; evaluation not released
Branch: phase-2/budget-accounting
Proposal baseline: 0fafd352c91d6fc0d02ef2ebfc5ce32645b94b2d; code e41f448; review P2-T3-r11
Requirements: NFR-9, NFR-7/8; prerequisite to FR-GW-4/7 and NFR-3 real-store acceptance

Acceptance recorded by owner instruction after proposal commit b72edd8. This planning commit records acceptance only; it does not authorize a request, runtime operation, output selection, r1-1 clearance, SQL acceptance, Stage B, merge or another attempt. The complete accepted contract is this file at the planning commit that incorporates this record; APPROVED_PLAN_COMMIT remains unset pending implementation review and a separate binding review.

## Goal and authority

Make the existing gosu-only rebuild's archive contract precise enough to implement and review offline. Permit an exactly derived inventory of legacy compatibility sidecars, preserve the new-layer security checks, and specify one bounded allowance for directory mtime. No product implementation or runtime operation is performed by this proposal.

The original [Revision 4 plan](P2-T3-image-revision-4.md), immutable inputs and existing attempt limits remain the starting contract. The run report records the owner's earlier “I approve” as approval of option (b) implementation and independent review only; it did not release a hosted attempt. The owner subsequently approved proposal commit b72edd8 for offline implementation and independent review only. This record accepts that precise scope and does not retroactively accept other deviations or authorize evaluation. The original plan's prior DRAFT header is historical metadata and is updated in this same planning commit to reflect the earlier option (b) approval and this amendment acceptance.

The complete accepted contract is this amendment plus Revision 4 as linked from the original plan. The SHA of this planning commit is the proposed amended-plan binding, subject to independent plan-binding review. The original b0e3c022b38666ffcdce8eeae72fcfd52473c323 alone no longer represents the amended contract. Do not set the constant in this proposal, infer its value from an executor/review commit, or create a request.

Approval requested here is for offline implementation and independent review of this amendment. A later exact-source owner release is still required even after implementation and plan-binding review pass. Runtime output selection, r1-1 and Stage B remain separate decisions.

## Out of scope and preserved limits

- No new image/compiler/source/dependency selection, provider, helper image, builder/frontend installation, emulation, registry publication, database operation, product Go change, scanner-policy change or exception.
- Preserve the original two native jobs, at most one build and two scans per platform, compiler-first gate, no retries and no final-image start. No replacement attempt or preflight build/save/scan is authorized.
- Preserve job 1800 seconds, harness 1620, compiler 480, source preparation 180, build/export/analysis 480, final scan 480 and reserve 180. Preserve build-command limit 380 and save limit 100; phase and absolute deadlines still win. Include metadata derivation/validation in those limits, with an explicit overrun verdict; no unbounded new phase.
- Preserve archive ceiling 1 GiB for the actual uncompressed outer tar file, evidence 256 MiB and retention seven days. The old wording “1 GiB compressed” is replaced by this directly checked file-size ceiling. No artifact expiry grants a rebuild.
- Preserve the old consumed request/history, generic harness permissions, runtime pins, PENDING disposition and both unused local database lifecycles. Ordinary CI continues running offline controls before the unchanged database image gate; it never invokes this rebuild.

## Exporter profiles and preflight

One production archive contract is proposed: **classic Moby Linux save with its OCI metadata, Docker compatibility metadata and deterministically derived V1 sidecars**. Export the single derived tag once with the existing exact docker save command. Retain the raw file byte-for-byte; no stripping, repair, conversion or second export. It is a hybrid Docker-save archive with OCI descriptors, not a claim of a graph-only OCI archive.

Reference serializer source is Moby v28.0.0, resolved read-only to commit `af898abe44662d9554fb15ee4d4a7307f1b8e315`. This is a reference for offline derivation/fixtures, not authorization to downgrade/install Docker or a claim that every newer version is equivalent. [Exporter](https://github.com/moby/moby/blob/af898abe44662d9554fb15ee4d4a7307f1b8e315/image/tarexport/save.go), [manifest type](https://github.com/moby/moby/blob/af898abe44662d9554fb15ee4d4a7307f1b8e315/image/tarexport/tarexport.go).

Before release, commit a finite engine-version/source-commit/store-to-contract mapping, evidence of source equivalence and source-faithful fixtures for each accepted entry. No wildcard/latest/major-version match. The observed ordinary-CI amd64 version is 29.4.2; its store and the two rebuild runners' profiles are not established. A read-only GitHub tag lookup for v29.4.2 returned 404 in this session, so no source equivalence is claimed. Resolve it from authoritative source/package provenance during the approved offline work or remain blocked. Do not accept a reported version string as proof that an unknown exporter follows the reference implementation.

Narrowly extend only the rebuild harness's own preflight/allowlist, ledger schema and stubs if necessary to record server GitCommit/components and image-store identity. Exact permitted read-only commands are docker version with a fixed JSON format and docker info with a fixed JSON format containing Driver and DriverStatus. No free-form template or generic command override. Run them before the compiler pull inside the compiler phase of the separately released attempt. Require version, source identity, native platform, store and source-reviewed integrated-builder capability to match a committed entry. Refuse an unsupported/ambiguous profile before pull/build; it consumes the attempt, with no fallback or daemon reconfiguration. These commands are proposed only and are not executed now.

Containerd-backed save, nested indexes/attestations, arbitrary OCI archives, old directory-based Docker archives and foreign/non-distributable layers are **not production-supported profiles in this amendment**. Existing synthetic parser tests may remain labelled unit tests; they do not authorize production fallback. [Moby's containerd path](https://github.com/moby/moby/blob/v28.0.0/daemon/containerd/image_exporter.go) and [containerd's exporter](https://github.com/containerd/containerd/blob/v2.0.2/core/images/archive/exporter.go) have different graph/annotation behavior. Supporting one requires a separately reviewed contract amendment, not permissive annotation or descriptor skipping.

## Exact inventory and identity contract

For the supported profile, require index.json, oci-layout, manifest.json and repositories, one native image manifest, its modern config, the ordered layer blobs, and only the legacy records derived below. All archive members must be unique, bounded regular files or required parent directories. Preserve complete header/member/padding/trailer accounting, duplicate/link/special-file refusal and strict root JSON schemas. No unknown sidecar is cleared merely because its name looks content-addressed or its JSON resembles a config.

Require exactly one OCI index entry with the approved tag annotations and the native leaf descriptor, no nested index or attestation. Require oci-layout 1.0.0. Validate the actual manifest/config/layer descriptor digest and size. The modern config digest must equal final-inspect ID, scan argv target and Trivy Metadata.ImageID. Rehash actual uncompressed layer bytes against every config diff_id; the base prefix must equal the committed pinned native base config and there must be exactly one additional layer.

For this classic Linux profile, layers are uncompressed tar blobs, referenced at their actual diff_id paths; LayerSources must be complete and exactly restate their verified plain-layer descriptors. manifest.json must name the same config/layer order and exactly the derived tag. Parent must be absent for this single-image export. repositories must contain just the derived repository/tag naming the top diff_id's hex. Reject descriptor URLs, extra annotations/fields, extra tags and incompatible media types. Test these profile restrictions separately from any broader parser unit support.

Record actual raw archive hash/size, index hash, native manifest digest, modern config/image ID, actual layer identities, binary hash, and every accepted sidecar's path/hash/size and derivation identity. These are output measurements, unknown before the authorized build. Do not reuse upstream index/child identities for rebuilt outputs. No combined two-platform index is promised; if later constructed from verified output children, identify its exact metadata bytes independently and never call it a built or selected runtime image.

## Exact legacy sidecar derivation

Use only the verified ordered diff_ids and modern config. The following is a functional reproduction of the reference serializer, never a search for alternate hashes. Required source: [ChainID](https://github.com/moby/moby/blob/af898abe44662d9554fb15ee4d4a7307f1b8e315/layer/layer.go), [CreateID](https://github.com/moby/moby/blob/af898abe44662d9554fb15ee4d4a7307f1b8e315/image/v1/imagev1.go), and [typed V1Image/Image model](https://github.com/moby/moby/blob/af898abe44662d9554fb15ee4d4a7307f1b8e315/image/image.go).

1. For layer prefix i, derive its ChainID: the first is diff_id[0]; each subsequent value is sha256 of the UTF-8 string `previous_chain_id + " " + diff_id[i]`, including algorithm prefixes.
2. Initialize each non-final V1Image to the typed zero value with Created pointing to Unix epoch. For the final layer use the V1Image embedded in the typed Image decoded from the verified modern config. Reproduce Go embedding/shadowing rules; Image.Parent and V1Image.Parent are not interchangeable. Preserve the model's omission/default rules, including the non-pointer ContainerConfig struct; do not simply copy selected JSON keys or assume an empty object marshals like a zero struct.
3. For CreateID, copy that V1Image and clear ID. Marshal it using reference Go encoding/json behavior, decode to the reference raw-value map, add layer_id equal to the prefix ChainID, and override parent with the previous legacy ID including `sha256:` when one exists. Marshal the map in reference order and hash those exact bytes to obtain this legacy ID. The root has no injected previous parent.
4. Back in the record, set ID to this legacy ID's hex; when a previous legacy ID exists, set Parent to its hex. Then set OS to the modern image OS. The order matters: the reference's OS assignment occurs after CreateID, not before. Serialize the typed record in reference field order. The actual sidecar filename is `blobs/sha256/` plus the SHA-256 hex of these final serialized bytes. That content digest is distinct from ID, ChainID and modern image ID.
5. Compute the entire expected record inventory independently of the unreferenced archive members. Require exact expected bytes/path/size for every record, all present, with no extras; deduplicate only byte-identical expected records. Apply the existing 64 KiB metadata-file ceiling and evidence/archive aggregate limits. Duplicate tar entries remain invalid regardless of content. No accepted self-declared ID, hash-renamed JSON, absent record or extra config variant.

Implement an offline serializer/model with source-pinned schema evidence and independent golden outputs, including Unicode/HTML escaping, field ordering, nil versus empty collections, omission rules and nanosecond timestamp formatting. Do not add a new downloaded runtime executable or a runtime Go compilation step. Reference fixture generation may use a retained source-pinned offline generator after approval; its dependencies and complete generated outputs must be committed and reviewed. Ordinary test execution must not fetch modules/source or invoke real Docker/build/scanner tools. If exact serialization cannot be reproduced for an input, return INCOMPLETE; do not loosen byte equality.

Include accepted sidecar text and its inventory/derivation record in the bounded private evidence path so the existing pinned Gitleaks exporter clears it before printing/upload. Exact image/base/binary analysis and full inventory remain necessary independently of log export. Raw tar is never recursively treated as a text log. Neither hash equality nor Gitleaks alone is a general proof of secret freedom. Only complete passing re-derivation and clearance can produce archive eligibility; gate-failing or unknown candidates stay private while safe failed logs may export.

## New-layer paths and directory metadata

Keep the e41f448 raw spelling table: the gosu file and the three parent directories, at most once each, with only the supported optional single `./` prefix and required file/directory types. No absolute path, dot-dot, repeated/interior dot separator, alternate prefix, whiteout, link, additional file or duplicate logical path. gosu stays regular root:root 0755 with the existing binary/build-log checks.

Derive directory metadata from the archive's hash-verified base layers, never host paths or synthetic constants: ordered overlay semantics, whiteouts/opacity, replacements, extended attributes and unknown/ambiguous states. Missing or unprovable metadata is not an assumed 0755 root directory. Keep all 12 mode bits, UID and GID exactly as proved by the base. A directory entry with unproved xattrs/flags or additional PAX metadata is rejected; the new allowance is mtime only. No new parent directory is permitted. Preserve the base-layer bytes and the remaining effective filesystem.

**Proposed mtime decision:** each of those three known directories may retain its exact base mtime or carry a finite timestamp within the successful build command's recorded window. Let S and E be the existing build-final ledger started_utc and ended_utc, parsed strictly as UTC integer seconds. A changed value M is permitted only when `S <= M < E + 1 second`. This interval accounts for the recorder's second truncation; it is not an arbitrary clock-skew tolerance or a reproducibility claim. Require `0 <= E-S <= BUILD_TIMEOUT + 1 second` (381 seconds at the unchanged 380-second command limit), a clean REAPED/exit-0/non-escalated build and consistent phase/attempt chronology. Maximum represented allowance is thus 382 seconds; the runtime deadline is not increased. Fail closed on missing/reversed/malformed/implausibly wide timestamps or clock jumps.

Compare timestamp values without float rounding, accepting only the bounded existing numeric/PAX timestamp grammar. No NaN/infinity, relative dates or replacement epoch. Atime/ctime or other new-directory PAX fields are not covered by this mtime exception. Do not rewrite raw archive timestamps. A value outside the window, including a builder-selected old epoch that differs from base, is INCOMPLETE and consumes the attempt; there is no automatic extra tolerance/retry. Actual BuildKit behavior remains unobserved. The present strict equality check is correct until this policy is approved and independently tested.

## Phase wording and trust boundary

The bounded source phase verifies/extracts the pinned source and checks its module files. Module download/verification occurs inside the modules stage of the same bounded 380-second build command, before the network-disabled compile stage. It does not run in a second build or receive extra time. Final compile remains GOTOOLCHAIN=local, pinned dependencies, CGO_ENABLED=0 and the exact reviewed flags. Align source/build phase labels and evidence with this fact; preserve source.module hashes and graph verification. Base identity is proved by actual layer hashes against pinned config diff_ids, not by a separately implied pull or a declaration-only prefix check.

Unsigned downloaded bundles establish internal consistency, not authenticated execution provenance. INDEX is not a signature. Require known GitHub workflow/run/attempt/source origin and independently retained artifact hashes for review; never execute commands from a supplied ledger. Recorded roots and exact derived argv remain necessary. Runner publication anchors the real checkout/archive directory; the private temporary root is created by reviewed runtime code but lacks independent downloaded attestation. Rewriting roots/ledger/INDEX coherently may remain self-consistent after download. This is accepted only within the trusted reviewed harness/runner scope; protection from a compromised runner or wholesale forged bundle needs a separately planned attestation mechanism.

## Commit list after owner approval

1. `docs(agents): record accepted archive contract` — Codex records the owner's exact scope and accepted plan metadata in this amendment and the original Revision 4 header/cross-reference; retains historical wording as superseded. No constant/request. The resulting full plan commit is proposed for binding.
2. `fix(ci): validate the supported save profile` — executor adds the finite source-reviewed engine/store mapping, profile provenance/fixtures and narrowly typed preflight/ledger checks under scripts/budget-image-rebuild/, scripts/tests/ and the rebuild validator/workflow only as required. Preserve generic permissions. Add the accepted amendment/provenance to source hashes and request-bound inputs; input hash changes are expected and must be explicit.
3. `fix(ci): derive exact legacy compatibility records` — executor implements strict sidecar derivation, profile inventory/identity checks, bounded safe evidence and live/downloaded controls in the same paths; no arbitrary-blob allowance.
4. `fix(ci): bound permitted directory mtime changes` — executor adds the exact proposed timestamp policy and controls, preserving all ownership/mode/path refusals. No silent test weakening.
5. `docs(agents): record archive contract acceptance checks` — executor records raw command results, failures, retained fixture/source identities and limits in agents/runs/P2-T3.md; progress handoff for independent review. Ordinary hosted CI is permitted only for its existing offline/control path and existing database image gate; no rebuild request.
6. Only after independent implementation review and accepted plan metadata: separately review a narrowly scoped APPROVED_PLAN_COMMIT assignment and its controls. No request in that change. Owner must then explicitly release the final reviewed source SHA; the sole request commit must have it as its single parent. A review/plan commit or passing ordinary CI is not a release.

## Acceptance checks (test runner records raw results)

Run sequentially with pinned Gitleaks 8.30.1 on PATH; no real container/image/scanner/database command in these checks:

```sh
python3 -B -I -W error::ResourceWarning -m unittest discover -s scripts/tests -p test_image_rebuild.py -v
python3 -B -I -m unittest discover -s scripts/tests -p test_budget_store.py -v
python3 -I scripts/budget-image-rebuild/rebuild.py --check
pre-commit run detect-private-key --files scripts/budget-image-rebuild/rebuild.py scripts/tests/test_image_rebuild.py
pre-commit run check-yaml --files .github/workflows/budget-image-rebuild-r4.yml .github/workflows/ci.yml
pre-commit run check-merge-conflict --files scripts/budget-image-rebuild/rebuild.py scripts/tests/test_image_rebuild.py
pre-commit run check-added-large-files --files scripts/budget-image-rebuild/rebuild.py scripts/tests/test_image_rebuild.py
pre-commit run actionlint --files .github/workflows/budget-image-rebuild-r4.yml .github/workflows/ci.yml
git diff --check 3d29ed8..HEAD
gitleaks git --log-opts=3d29ed8..HEAD --redact --no-banner
```

All must exit 0, with no skipped/weakened controls. Apply the same hooks to every additional changed source/provenance/fixture/document path as appropriate; no waiver. Verify the request remains absent, constant remains None until the separate binding change, and protected product/scanner/evaluator/runtime files are unchanged. Record exact source/fixture bytes and independent serializer comparison results. Hosted ordinary CI must run both offline suites before the image gate; a later image-gate failure remains a recorded failure, not rebuild or SQL acceptance.

Required new behavioral controls: complete source-faithful native positive archives including all expected sidecars; independent serializer goldens and mutated IDs/fields/escaping/order/parents/layer prefixes; missing/extra/hash-renamed sidecars; incompatible profile/version/store, descriptors, Parent and LayerSources; every previous trailer/root-file/path/ownership/scan/authorization refusal; base metadata whiteout/replacement/unknown cases; unchanged mtime, S boundary, fractional near E+1, exclusive E+1 rejection, pre-S rejection, invalid/overlong/reversed windows and every simultaneous permission/path change. Test live lifecycle plus downloaded checker and eligibility after all hashes/IDs/INDEX agree. Prove relevant controls fail when each new guard is disabled in a temporary/in-memory copy and preserve restoration evidence.

## Security-sensitive, risks and owner decision

Security-sensitive: archive parser and serializer, effective-directory derivation, descriptor/image-ID binding, profile preflight/command ownership, private publication clearance, recorded-time validation and authorization binding. Full independent review is required. Numeric policy bounds above are proposed limits derived from existing command deadlines, not measured performance results.

Remaining risks: an unsupported hosted engine/store; exact Go JSON defaults; real base directory metadata; real BuildKit timestamps/framing; compiler/source compatibility; archive size/time/retention; scanner outcome. Unknown or mismatching output consumes the separately released attempt and stays INCOMPLETE. No prediction of a passing image, reproducibility, authenticated bundle, SQL result or phase completion.

**Accepted owner decision:** approve this amendment for offline implementation and independent review, including exact compatibility-sidecar validation, the finite exporter-profile mapping requirement and the bounded directory-mtime exception. Acceptance does not release a request/evaluation, select output pins, clear r1-1, change scanner policy, start a database/Stage B, permit an extra attempt or authorize merge.
