# P2-T3 dependency and fixture pins

Planning verification: 2026-12-21. These are release/registry observations, not vulnerability-scan, compatibility, database or performance results. No Docker command or database was run to obtain them. Recheck exact immutable identities before execution; a changed tag must not replace the pinned digest silently.

## Baseline and unchanged tools

- Main: `d61d20c1029f36276e1c531a03f73503e580e05b`, normal merge of PR #42. Checked PR head: `0c7e36d28581360beed8571cc96dbb8625143769`; CI 50878155833, attempt 1, success. No exact-main CI result is asserted.
- Go: 1.27.5, from go.mod; local checks use GOTOOLCHAIN=local and GOFLAGS=-mod=readonly after dependency installation.
- Gitleaks: 8.30.1, unchanged. Reused local binary was separately measured in P2-T2 at `93db8701802ccfc40a41970f816cedbd9cdd0cdd6bc9ee758166f4474acfa54b`; the executor records the actual binary it uses and verifies any download against the release checksum. A same-version string alone is not a checksum.
- Trivy: 0.76.2, unchanged. Existing CI Linux x64 archive digest: `bc0fc726e017b8927a62b2d3531d7a84ee01769daf5c99ed866dced54089fdbf`. On another platform use that release's official checksums and record the selected asset. Existing image gate rejects fixable HIGH/CRITICAL findings and invalid scan evidence; do not replace it with different suppression rules.

## PostgreSQL driver

Module: `github.com/jackc/pgx/v5`, version **v5.13.0**.

The explicit [upstream release/tag](https://github.com/jackc/pgx/releases/tag/v5.13.0) resolves to `1e38d71d74e94fd3b35cbe5b3415109a870d5b91`. The [tagged go.mod](https://raw.githubusercontent.com/jackc/pgx/v5.13.0/go.mod) requires Go 1.25.0, compatible at the declared language-version level with the repository's 1.27.5. This is not an implementation build result.

An actual `go mod download -json github.com/jackc/pgx/v5@v5.13.0` using the pinned Go binary and a private GOPATH returned:

| Field | Observed value |
| --- | --- |
| Module content checksum | `h1:Hl08k64maU0nrRyVUEbwCnK6/gT0EhMrtAqBHz9/gA4=` |
| go.mod checksum | `h1:u2Fi6no03HCSBYE+ZVdLxbwdu3xyi2vU+K/YNJioSds=` |
| Origin | Git, https://github.com/jackc/pgx, refs/tags/v5.13.0 |
| Commit | `1e38d71d74e94fd3b35cbe5b3415109a870d5b91` |

The earlier GitHub `releases/latest` endpoint returned v5.11.0; direct tag/module verification above supersedes that stale discovery result. No unverified version substitution is needed.

Required pgx modules in its tagged manifest: pgpassfile v1.0.0, pgservicefile v0.0.0-20240606120523-5a60cdf6a761, puddle/v2 v2.2.3; x/sync v0.22.0 is already selected by the repository. x/text must advance from repository v0.40.0 to v0.41.0. Existing higher compatible transitive selections stay; the executor records and checks the final module graph, adding no unrelated version upgrade. New findings or compatibility problems must be reported, not assumed absent because a download succeeded.

## Disposable database image

The [PostgreSQL version table](https://www.postgresql.org/support/versioning/) lists **17.12** as the supported current 17.x minor at verification time. The [official Docker Hub tag metadata](https://hub.docker.com/v2/repositories/library/postgres/tags/17.12) was fetched over HTTPS with curl and parsed without running Docker. It returned these identities:

| Image object | SHA-256 digest |
| --- | --- |
| Official postgres:17.12 multi-platform manifest | `1b1eb5b6a5814539681da4115da7c68dba070af277f94e0a771b05d3b2ff4b3a` |
| linux/amd64 child | `6114b760ee2297b648beb51c25a7beb32c5096e4a7c20d9f74191a58f6206934` |
| linux/arm64/v8 child | `25d7ddff033c235c4b4e88271cbb401ad75d2fc90a9cc5f8a1d65c6421bc7ab7` |

Exact pull/run reference: `docker.io/library/postgres:17.12@sha256:1b1eb5b6a5814539681da4115da7c68dba070af277f94e0a771b05d3b2ff4b3a`.

The executor copies these values into scripts/budget-store-pins.json without an arbitrary runtime override. Validate Docker **daemon** platform rather than guessing from the host CPU; use only native linux/amd64 or linux/arm64, verifying the selected child and resulting config image ID. Unknown, translated or mismatched platforms fail before database creation. Source registry digest and config image ID are different objects and both must be recorded accurately.

The data path for this 17.x fixture is /var/lib/postgresql/data, explicitly mounted on tmpfs to avoid an automatic anonymous Docker volume. No durability claim survives deleting this fixture. The image has not been pulled/scanned/started during planning. Its actual scan is a mandatory gate before the future database starts; a finding cannot be waived by this pin document.

## Execution provenance

Keep compact raw module/registry/tool observations with the executor's run evidence, including argv, retrieval dates and full digests/checksums. No credentials, private Docker configuration, hostname or full environment dump belongs in the evidence. A successful metadata lookup does not validate the future runtime, the database schema, local privilege boundaries or backend token/execution limits.
