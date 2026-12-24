# Draft amendment 2: P2-T3 archive profile binding

Status: DRAFT — owner approval required; implementation BLOCKED
Branch: phase-2/budget-accounting
Base: cb6a14e1274c5a1c4bf675ae6718fe2a412b7092
Scope: close r12-1 and r12-2 only. This amendment does not set `APPROVED_PLAN_COMMIT`, release a request, or close r1-1 / SQL acceptance.

## Verified source gap

Pinned Moby v28.0.4 (`6430e49a55babd9b8f4d08e70ecb2b68900770fe`) serializes each non-final legacy v1 layer sidecar using `time.Unix(0, 0)`. Go 1.23.7 documents that `time.Unix` returns a local `Time`. Therefore the sidecar’s textual offset is the daemon process timezone’s offset at the epoch, not necessarily its current offset. Moby `SystemTime` is formatted from `time.Now()`, so checking it cannot prove the epoch offset. See [Moby tarexport](https://github.com/moby/moby/blob/6430e49a55babd9b8f4d08e70ecb2b68900770fe/image/tarexport/save.go#L412), [Moby info](https://github.com/moby/moby/blob/6430e49a55babd9b8f4d08e70ecb2b68900770fe/daemon/info.go#L52), and [Go time](https://github.com/golang/go/blob/go1.23.7/src/time/time.go#L1357).

Pinned docker/cli v28.0.4 (`b8034c0ed70494a90c133461d145cd072d920d7c`) routes `DOCKER_BUILDKIT=1 docker build` through the Buildx CLI plugin. With no explicit builder, the CLI may select the context’s current builder. The runner definitions named in the run report specify Buildx as `latest`; they do not establish a finite Buildx version or binary digest. A full Buildx source commit and official per-architecture binary hashes must be supplied and reviewed before implementation can be unblocked. Do not infer a version from Docker CLI or from the moving `latest` label. See [docker/cli builder routing](https://github.com/docker/cli/blob/b8034c0ed70494a90c133461d145cd072d920d7c/cmd/docker/builder.go#L41), [version fields](https://github.com/docker/cli/blob/b8034c0ed70494a90c133461d145cd072d920d7c/cli/command/system/version.go#L68), and [info/plugin fields](https://github.com/docker/cli/blob/b8034c0ed70494a90c133461d145cd072d920d7c/cli/command/system/info.go#L1185).

## Proposed r12-1 rule: prove epoch offset before build

Select option 2 from r12: directly observe the pinned daemon’s exporter output. The timezone-only proof may move from “before any pull” to “after the pinned compiler image is pulled and successfully scanned, but before build.” All other daemon, client, Buildx plugin, and builder profile checks remain before any pull. This permits a read-only `docker save` of the already-present compiler image and does not mutate image state.

For each platform, run exactly one temporary probe save of the exact pinned compiler reference, before the build:

```text
docker save --output <private-run-dir>/exporter-probe-<platform>.tar <exact-pinned-compiler-reference>
```

Parse the archive with the production inventory parser. Require the root manifest/config/platform and layer descriptors to match the already verified compiler scan/config, and require each expected legacy sidecar to be present with the exact Moby-derived bytes. The pinned compiler config must have at least two `rootfs.diff_ids`; prove the exporter’s non-final-layer sidecar rule from the observed records. Record only a compact receipt: exact argv, daemon endpoint identity, platform, archive byte count and digest, verified config digest, and derived sidecar names/bytes or their hashes. Delete the probe archive after successful parsing; cleanup failure is a hard failure. Never upload the probe archive.

The probe has a 100-second bound inside the existing 480-second compiler preflight; timeout, command error, malformed output, unexpected inventory, or cleanup failure prevents build. Increase the plan’s per-platform save maximum from one to two (probe plus final archive); retain one build and two scans. A failed compiler scan must prevent the probe and build. The check is based on bytes produced by the selected daemon, not host `TZ`, `SystemTime`, or a supplied timezone assertion.

## Proposed r12-2 rule: bind the exact invocation profile

Before any pull, run these read-only queries with the task’s clean, fixed Docker context/config and environment. Treat nonzero exit, malformed or missing fields, duplicate plugin entries, plugin errors, and unexpected values as hard failures:

```text
docker version --format '{"client":{{json .Client}},"server":{{json .Server}}}'
docker info --format '{"driver":{{json .Driver}},"driver_status":{{json .DriverStatus}},"plugins":{{json .ClientInfo.Plugins}}}'
docker buildx version
docker buildx inspect default
```

Pin and compare the complete client version fields used by the reviewed profile (`Version`, `APIVersion`, `GitCommit`, `GoVersion`, `Os`, `Arch`, and `Context`) and server version fields relevant to Moby/profile identity. From `docker info`, require exactly the expected Buildx plugin entry, no plugin error, and the pinned plugin path/version; independently compare `docker buildx version` to the same pinned version. `docker buildx inspect default` must report the expected builder name, `docker` driver, endpoint, and BuildKit identity. Do not use `--bootstrap`; it can start builder containers. Do not assume a stable inspect `--format` unless the newly pinned Buildx source proves one. Capture raw stdout/stderr and exact argv in evidence.

The current CLI source supports an explicit `--builder` option. Add `--builder default` exactly once to the task’s single build command, and assert that exact argv in live and offline tests. This only binds the invocation if the selected `default` builder was preflighted above and the profile’s pinned Buildx version is independently established.

**Open blocker:** amend this proposal only after reviewing a finite Buildx source release/commit and the official binary provenance plus per-architecture SHA-256 values that match the runner-installed executable. Current runner definitions say `latest`, and the presently reviewed sources do not prove the installed Buildx version. Until that exact source is identified and independently verified, this amendment stays DRAFT/BLOCKED and no executor implementation may begin.

## Required controls

- **Live positives:** run the probe before build for each supported platform; accept exact UTC and non-UTC historical epoch offsets when the observed sidecar bytes match the exporter; verify probe cleanup and the two-save cap.
- **Live negatives:** wrong/missing/extra sidecars, wrong config/platform/descriptor, malformed archive, unexpected roots, mismatch between scan and probe, timeout, command failure, cleanup failure, and failed compiler scan. Each must prevent build. Include a zone whose current offset is zero but epoch offset is nonzero.
- **Profile negatives before pull/build:** wrong Docker client/server fields; missing, duplicated, malformed, errored, wrong-path, wrong-version, or hash-mismatched Buildx plugin; disagreement among plugin metadata, `buildx version`, pinned binary hash, and builder inspect; wrong builder, driver, endpoint, or BuildKit identity; query failures. Assert `--builder default` appears once in the sole build argv.
- **Downloaded evidence:** checker independently derives the profile, probe receipt, sidecar inventory, hashes, counts, endpoint binding, and argv. Reject edited receipt/ledger/records/index/profile/log values even if the attacker rebuilds `INDEX.json` consistently. Probe archive is absent from uploaded evidence; only the exact final cleared archive is uploadable. Preserve existing unsigned/self-consistent evidence trust boundary explicitly: signatures/host authenticity are not claimed.
- **Reindexed forgery:** add tests that mutate each profile field, probe receipt field, and sidecar record, rebuild the evidence index, and still require rejection. Include coordinated substitutions across receipt, ledger, records, and index.

## Acceptance and approval

1. Owner reviews and approves this amendment and resolves the finite Buildx source/version/binary-hash blocker in the plan.
2. Codex records the exact approved amendment commit in `APPROVED_PLAN_COMMIT`; until then it remains unset.
3. Only after steps 1–2 may Claude implement the amendment in small commits and run the specified local/live and downloaded-evidence controls under the existing operational limits.

No Docker, build, scan, database, cloud, or request-file operation is authorized by this proposal. Ordinary CI is not rebuild evidence or SQL acceptance.
