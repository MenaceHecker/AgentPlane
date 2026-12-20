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
| `acceptance/clone/SUMMARY.txt` | `d5e4f38aee1fb98844e00509480e67fe9f73e1020d2cca8fd57ec5de6dd18b19` | acceptance clone |
| `acceptance/clone/commands.log` | `65704c5d1079f91c62cd08e7429ebf6f9afc0407ba734dec349c2befc3f9d588` | acceptance clone |
| `acceptance/clone/identity.log` | `131a3f7ca16ef6f5c9c6c88b199ebd090b4003d0825e2a33f8581d7e1f7a9b88` | acceptance clone |
| `acceptance/prerewrite-clone/SUMMARY.txt` | `be27f37f49efcc74f0a82d630217199259b72778c09227383ee1fc2a6849ebbe` | acceptance prerewrite-clone |
| `acceptance/prerewrite-clone/commands.log` | `324964c922fc3380e6abab43fd8bfdba064b1878f9ed64191a80db5aa9b5bbdd` | acceptance prerewrite-clone |
| `acceptance/prerewrite-clone/identity.log` | `57613683019f548286964ca71defe5de0dcc4dc45eb8f633838edd7a7ef7b5d3` | acceptance prerewrite-clone |
| `acceptance/prerewrite-worktree/SUMMARY.txt` | `b2603e64d1ba5ccecea26186c149c3561549261b60e593955e2c708045d99652` | acceptance prerewrite-worktree |
| `acceptance/prerewrite-worktree/commands.log` | `beb2ea83f4ffd39743ceb6fabe67fc249e4bd768d613c5cfff759b6f7b7bdb33` | acceptance prerewrite-worktree |
| `acceptance/prerewrite-worktree/identity.log` | `d831cae59fd1b44b115b02689e7f9b5b8cdd98c64923c67a675fcf274226e1fb` | acceptance prerewrite-worktree |
| `acceptance/worktree/SUMMARY.txt` | `0af4b59c4fcaf824c38a02e2ac896f6a632fb86d856db29c56d98fb7232ee9a4` | acceptance worktree |
| `acceptance/worktree/commands.log` | `b358ff16e31259d37b1734bb230f5679431b2c69bfdba6341a2f98f9e7764c15` | acceptance worktree |
| `acceptance/worktree/identity.log` | `4b5d38c08cea806509785c2b235edd7e4b788eaaa2b47cd8c0e38c63ebd2b0ef` | acceptance worktree |

Note: an earlier evidence commit stored the source hashes in the three `mutation/*-summary.json` files as hash-valued keys, which the secret scanner flags (18 generic-api-key false positives). They are now `{path, sha256}` records with unchanged values; the branch history was rewritten with owner authorization so that commit no longer exists (see the report). Trailing whitespace was removed from retained text files; `INDEX.md` hashes are of the files as committed.
