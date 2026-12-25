# P2-T3 dependency and fixture pins

**Revision 3 provenance proposal, 2026-12-22 — awaiting owner approval.** Current implementation base: `43d7c99ac082a9df3ca2597fd1c06b4d7813b24b`. The original pin/history below is retained; additional candidate metadata and graph resolution are documented in the Revision 3 sections. Runtime budget-store-pins.json is unchanged. No candidate was pulled or scanned during this revision. Historical hosted scans of the current amd64 pin failed the existing gate; complete current/native-arm64 findings are not supplied by metadata.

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

## Revision 3: explicit scan-only candidate identities

All values below were verified by read-only HTTPS on 2026-12-22. Public [Docker Hub metadata for current](https://hub.docker.com/v2/repositories/library/postgres/tags/17.12), [bookworm](https://hub.docker.com/v2/repositories/library/postgres/tags/17.12-bookworm) and [alpine](https://hub.docker.com/v2/repositories/library/postgres/tags/17.12-alpine) supplied the index/platform identities. Registry manifest bytes were then fetched **by digest**, their SHA-256 checked, and the native descriptors matched to that metadata. Child manifest bytes were similarly verified and their config IDs recorded. Registry read tokens stayed only in memory and are absent from provenance. No image layers, Docker operation, vulnerability database, scan or PostgreSQL execution was used.

| Candidate | Official tag | Immutable multi-platform index digest |
| --- | --- | --- |
| current | `docker.io/library/postgres:17.12` | `sha256:1b1eb5b6a5814539681da4115da7c68dba070af277f94e0a771b05d3b2ff4b3a` |
| bookworm | `docker.io/library/postgres:17.12-bookworm` | `sha256:b05ed042e6779f57c6a9b67eb475035c254a7ac8b6dfb1280491aa5bd83da3b8` |
| alpine | `docker.io/library/postgres:17.12-alpine` | `sha256:84962f84a57fd2e6333de040999ad81cb6497e10bbf428579955fec06c5db325` |

| Candidate | Native platform | Immutable child-manifest digest | Config image ID (different object) |
| --- | --- | --- | --- |
| current | linux/amd64 | `sha256:6114b760ee2297b648beb51c25a7beb32c5096e4a7c20d9f74191a58f6206934` | `sha256:4b444e65387d720c34e85ca9a6ae6b1c232d0d02d23f874dbaf8779a34c35359` |
| current | linux/arm64/v8 | `sha256:25d7ddff033c235c4b4e88271cbb401ad75d2fc90a9cc5f8a1d65c6421bc7ab7` | `sha256:238018f5393d12a95ed22bbddde1aa97e379d6f8238b6c4708208c06b101e33a` |
| bookworm | linux/amd64 | `sha256:c971265bf9c7e0a53d124a8d1d08ec8ced4d51476eba8ae119301a925f8b83f5` | `sha256:41bd62b1c39c6fc5d2d7d29f684f5a0039f7ffecd215e31a92a807494c201b09` |
| bookworm | linux/arm64/v8 | `sha256:b8c48310284a3933076303c9dec9aaab124e08ffd58d974a6241487a8860f23f` | `sha256:943ee40f960dd5a990c54e1384cfef9a9b82fcc6cdae37667032df1a9174d976` |
| alpine | linux/amd64 | `sha256:a14efa697bb582f59212a4f2005ba9429e8d5d1211c0473420c5355b81413006` | `sha256:14ade0acda6af2a51c3d6710bc2b8a16f12e58eb147907ec754ae7c332cb8178` |
| alpine | linux/arm64/v8 | `sha256:9124959a4a853dcfc415b43f7f57ba1b40cb44358498014d61bcc5dfc44e0767` | `sha256:3ad001d39dd71a345308556d144cc818fd2c208cc734de66563d3853069616a2` |

Use tag@index for the immutable public reference, but validate the selected native child and config ID rather than comparing unlike objects. The only permitted evaluation platforms are the two native rows per candidate. Tag movement must not change the approved digest; re-querying a changed tag does not authorize substitution. All candidates remain **unscanned by this revision, compatibility unverified, runtime selection pending**. Existing current-amd64 failures remain failures. Candidate preference/approval stages and the separate, still-incomplete current-image exception alternative are in the revised plan.

### Scanner, artifact and runner provenance

Trivy remains **0.76.2**; no severity/ignore/config/gate change. Read-only retrieval of its [official checksums](https://github.com/aquasecurity/trivy/releases/download/v0.76.2/trivy_0.76.2_checksums.txt) returned:

| Native runner | Release archive | SHA-256 |
| --- | --- | --- |
| linux/amd64 | `trivy_0.76.2_Linux-64bit.tar.gz` | `bc0fc726e017b8927a62b2d3531d7a84ee01769daf5c99ed866dced54089fdbf` |
| linux/arm64 | `trivy_0.76.2_Linux-ARM64.tar.gz` | `ab9d51f86e6a5fb936f605faff6b593ac51bc378fff4d3e8b9d58358b9c367c3` |

Proposed artifact action: **actions/upload-artifact v7.0.2**, immutable commit `cf430e030ddbb5b0abf93d22962f4752f3646cd9`, verified via [official Git ref](https://api.github.com/repos/actions/upload-artifact/git/ref/tags/v7.0.2) and [release](https://github.com/actions/upload-artifact/releases/tag/v7.0.2). This is a new scoped evidence-upload dependency requiring approval with Stage A, not an existing repository pin. Retain current checkout/Go/Python pins; no runner bootstrap or cloud resource is authorized. [GitHub's runner reference](https://docs.github.com/en/actions/reference/runners/github-hosted-runners) lists native `ubuntu-24.04` and `ubuntu-24.04-arm`; availability and required daemon/tools must still be checked at execution. No translated-platform fallback. The repository is public at lookup; these are hosted ephemeral jobs, not owner-created cloud infrastructure.

## Revision 3: exact module graph delta requested for approval

Resolved with pinned Go 1.27.5 in **disposable go.mod/go.sum copies**, baseline d61d20c versus implementation 43d7c99. Module metadata was downloaded as needed; no repository module file changed and no implementation test ran. Full normalized selections and exact delta are indexed in [planning provenance](P2-T3-r3-provenance/INDEX.json).

| Selected module | Baseline | Implementation/proposed accepted selection |
| --- | --- | --- |
| github.com/jackc/pgx/v5 | absent | v5.13.0 |
| github.com/jackc/pgpassfile | absent | v1.0.0 |
| github.com/jackc/pgservicefile | absent | v0.0.0-20240606120523-5a60cdf6a761 |
| github.com/jackc/puddle/v2 | absent | v2.2.3 |
| golang.org/x/text | v0.40.0 | v0.41.0 |
| **golang.org/x/mod** | **v0.37.0** | **v0.38.0 — approval requested** |
| **golang.org/x/tools** | **v0.47.0** | **v0.48.0 — approval requested** |

This is the complete selected-version delta: four additions and three upgrades, no removals or other changed selections. x/sync stays v0.22.0. Go stays 1.27.5; Kubernetes/controller-runtime and all unrelated module selections stay unchanged. `x/text@v0.41.0/go.mod` directly requires x/tools v0.48.0 and indirectly x/mod v0.38.0 (and unchanged x/sync v0.22.0); these are graph selections, not two newly declared direct dependencies in the repository go.mod.

| Module | Content sum | go.mod sum |
| --- | --- | --- |
| golang.org/x/text v0.41.0 | `h1:vz/seA0lnX87Othu2f/0L24RcgrXD9/YFTSuGjj3rH8=` | `h1:jvf1O8ajNzZqhSrQBPbutR/EB83Cc0CFrezNQIwbb5M=` |
| golang.org/x/mod v0.38.0 | `h1:MECBjubtXD7yj4HrhIUcywNaGeNVUdfVnxmPajOk4yk=` | `h1:V6Xz0pq8TQ3dGqVQ1FVHuelZpAL0uNhSkk9ogYP3c40=` |
| golang.org/x/tools v0.48.0 | `h1:3+hClM1aLL5mjMKm5ovokw9epgRXPuu2tILgismM6RE=` | `h1:08xX0orndb/F7jJxGDicx061tyd5pcMto75YMAXr6lk=` |

The implementation already contains the x/mod/x/tools content sums; its go.sum may need those two go.mod sums to make a full readonly graph query reproducible. Approval permits only verified necessary checksum closure for this graph, not unrelated upgrades. Existing checksum-only added older module manifests (`testify v1.7.0`, `gopkg.in/check.v1 v0.0.0-20161208181325-20d25e280405`, `gopkg.in/yaml.v3 v3.0.0-20200313102051-9f266ea9e77c`) are not new selected versions. Preserve historical sums; do not tidy or add direct tool dependencies just to make the table look simpler.

### Reproducible graph checks

Use the pinned Go executable and a private GOPATH/GOCACHE. The following metadata-only Python snippet creates temporary snapshots, permits checksum metadata additions **only in those copies**, runs the real Go module resolver and prints every selected change. It never edits the working checkout. Replace GO_BIN with the verified Go 1.27.5 path; retain both raw outputs with executor evidence. No blanket dependency exclusion is acceptable.

```sh
GO_BIN=/absolute/path/to/go1.27.5 python3 - <<'PY'
import json, os, pathlib, subprocess, tempfile
go = os.environ['GO_BIN']
heads = ['d61d20c1029f36276e1c531a03f73503e580e05b',
         '43d7c99ac082a9df3ca2597fd1c06b4d7813b24b']
graphs = []
with tempfile.TemporaryDirectory(prefix='p2t3-graph-') as tmp:
    for n, rev in enumerate(heads):
        d = pathlib.Path(tmp) / str(n); d.mkdir()
        for name in ['go.mod', 'go.sum']:
            (d / name).write_bytes(subprocess.check_output(['git','show',rev+':'+name]))
        raw = subprocess.check_output([go,'list','-mod=mod','-m','-json','all'], cwd=d,
              env=dict(os.environ, GOTOOLCHAIN='local')).decode()
        rows = {}; dec = json.JSONDecoder()
        while raw.strip():
            obj, end = dec.raw_decode(raw.lstrip()); raw = raw.lstrip()[end:]
            rows[obj['Path']] = obj.get('Version')
        graphs.append(rows)
    for module in sorted(graphs[0].keys() | graphs[1].keys()):
        if graphs[0].get(module) != graphs[1].get(module):
            print(module, graphs[0].get(module), '->', graphs[1].get(module))
PY
```

After owner approval/checksum closure, run `go list -mod=readonly -m -json all` and `go mod verify` in the actual final source checkout and clean clone. Normalize Path/Version, compare all modules to the recorded baseline and assert exactly the seven rows above; assert x/sync v0.22.0 and unchanged toolchain/Kubernetes/controller-runtime. Compare the implementation snapshot to final source too: no further selection delta is authorized. If readonly graph resolution fails for missing approved sums, record the failure and add only verified sums for the documented graph; never silently switch to a mutable resolver in the real checkout. Revalidate source/tool identity and go.mod/go.sum diffs before staging.

## Indexed planning observations and runtime distinction

[P2-T3-r3-provenance/INDEX.json](P2-T3-r3-provenance/INDEX.json) lists every public metadata/manifest/checksum and normalized graph payload with byte length and SHA-256. Registry manifests preserve raw bytes so their content digests can be independently verified. Tag JSON and official index descriptors agree on native children; child manifests agree on config IDs. The index records source SHAs, retrieval time and upload-action pin. No registry token, private environment/cache path, hostname, credential or image layer is included. Reproduction may use public Docker registry read authentication in memory; do not print or save the bearer token.

These files establish **identity/provenance and graph selection only**. They are not `agents/runs` acceptance evidence, a CVE assessment, a passing image scan or owner approval. Keep the runtime [image disposition](P2-T3-image-disposition.json) pending until the owner makes the specific later selection. Stage A's bounded scans must produce new full reports/DB metadata and their own secret-checked inventory; later full matrix runs must independently pass the image gate again.


## Revision 4 proposed build inputs (2026-12-23; NOT APPROVED)

See [exact input table and scope](P2-T3-image-revision-4.md#exact-immutable-inputs) and [retained read-only provenance](P2-T3-r4-provenance/INDEX.json). Registry index/native manifests/config bytes were hashed and verified; no layers were downloaded. PostgreSQL 17.12-bookworm still resolves to the historical failed index b05ed042e6779f57c6a9b67eb475035c254a7ac8b6dfb1280491aa5bd83da3b8. Its config says gosu 1.20; that release and source Dockerfile declare Go 1.24.6. The proposed compiler image is golang:1.27.5-bookworm pinned to d545147393d9f53226bb60624f0f53a6173493c9d3eb456ec800e15b9152036e and both native children/configs. The source tag/commit/archive hash and checksum-locked module graph are specified in the addendum. No input or output is declared gate-passing. Derived output index/child/config/archive identities are unknown until build, then require separate owner-approved runtime selection. Runtime budget-store-pins.json and image disposition are unchanged.
