# P2-T1-F4 evidence index

Every file below is retained as produced (logs concatenated with BEGIN/END delimiters). No generated credential appears in any of them.

| Path | sha256 | What |
| --- | --- | --- |
| `compare_runner.py` | `18e695b32db7e9ea7926b02902c183b7f30951b7530b6ac1d8f461350d83bee8` | baseline/candidate comparison runner |
| `mutation_controls.py` | `575aebfdb7afb1a2095924a9cc4ae1364c8a1af0e3001841fe77e6a03c484719` | focused mutation harness |
| `measurements/canary.json` | `eb24270b32a906110ab96f44a5372dcbcfcaa67c09273d8954eae3bd7f48c752` | canary corpus finding-identity equivalence |
| `measurements/corpus-manifest.json` | `59335cc5bf9c3d0bfe1d5853343c09d15609c3a528fbf62c78716400d6cb48a6` | {path, sha256} of the frozen corpus (3665 tracked files) |
| `measurements/measure.json` | `495ca07068232c0ecf2187e3370588e35d930de3c84c9b4236f583395ffdc8dd` | real-tree samples (command, exit, wall, counts, manifests, load) |
| `measurements/measurement-console.txt` | `876fb6bed8fa0808ed328eeb3860ae6f743b5b2f6c1947c4cf46fcd9012b021b` | runner console output |
| `measurements/measurement-logs.txt` | `ae1c9a34db6a44c71059427ce13d358167b597ec42543a678e653684ede41bd0` | every measured scan's full output, delimited |
| `measurements/prepare.json` | `1fc299fc471971b58c0b4a539eca117d335aa722338e8d6eb8f6b252f4d9e8ff` | host, tool hashes, scanner blob ids/sha256, corpus identity |
| `measurements/probe.json` | `6e359a426597f745f3b4eae85270be21d64a195471218700862d38ba454c9387` | 100/500/1000-file probe samples |
| `mutation/run1-first-attempt-4-survivors-console.txt` | `9073845bd9619e64647cc98687d510a467b208264afb984dbc2146046a84a5c7` | mutation run run1: console.txt |
| `mutation/run1-first-attempt-4-survivors-logs.txt` | `f9a5513c4fe2a8f3949105b07a5d136522b129bea27f9af739f94c2ec65c39c0` | mutation run run1: logs.txt |
| `mutation/run1-first-attempt-4-survivors-patches.diff` | `19144d18bd01e79678768602ce2d946dbdef7141c8236c4203c93f5d8421ea17` | mutation run run1: patches.diff |
| `mutation/run1-first-attempt-4-survivors-summary.json` | `eb1b5af1cc6b55538a010aab53aeed8fc8985a12ea50e5b330a267d3bce113cb` | mutation run run1: summary.json |
| `mutation/run2-one-redundant-survivor-old-parser-console.txt` | `f221feab645ddca2f7aed49a61a4aea0667d2b0f95abfc35a627c355b57e1270` | mutation run run2: console.txt |
| `mutation/run2-one-redundant-survivor-old-parser-logs.txt` | `c824bfe69ff5f7bf902f025f3262c91937bc1dacc59e27c77c90bedf7207d090` | mutation run run2: logs.txt |
| `mutation/run2-one-redundant-survivor-old-parser-patches.diff` | `5ea76aa4aedb93b079bbe129e4da6745c1927723373d183f8a3aef9c60521684` | mutation run run2: patches.diff |
| `mutation/run2-one-redundant-survivor-old-parser-summary.json` | `cac81ef8ea8470978c1087fe2a46acc1feb2a84e2dc7cfc1809353a68c8abcc6` | mutation run run2: summary.json |
| `mutation/run3-final-console.txt` | `5da79a72e6466ff779e6e51a9a8b61da89532373b717fe09ece876c3f44de5d1` | mutation run run3: console.txt |
| `mutation/run3-final-logs.txt` | `b91995f82ff43963db0ffdc94e49cd7881c55501a5caddd58c6e59c1c7a10f5b` | mutation run run3: logs.txt |
| `mutation/run3-final-patches.diff` | `5ea76aa4aedb93b079bbe129e4da6745c1927723373d183f8a3aef9c60521684` | mutation run run3: patches.diff |
| `mutation/run3-final-summary.json` | `9b3f7625b79afe59cc5e360b0e2423b357463d3c758fb2c210e3a9aea92c6c1c` | mutation run run3: summary.json |

Note: an earlier evidence commit stored the source hashes in the three `mutation/*-summary.json` files as hash-valued keys, which the secret scanner flags (18 generic-api-key false positives). They are now `{path, sha256}` records with unchanged values; the branch history was rewritten with owner authorization so that commit no longer exists (see the report). Trailing whitespace was removed from retained text files; `INDEX.md` hashes are of the files as committed.
