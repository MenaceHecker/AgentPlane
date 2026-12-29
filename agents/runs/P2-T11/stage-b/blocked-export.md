# Blocked: the approved export path cannot read a tmpfs work directory

Basis: published Docker documentation, fetched 2026-12-29. No Docker operation
was run, so this is not a runtime observation.

## What the plan requires
- Work, home and scratch are bounded private tmpfs on a read-only image
  filesystem (plan line 103, ADR-013).
- The controller pauses the container and reads the filesystem through the Docker
  archive API, with no task export command and no validate-then-read race
  (lines 95 and 110). It then stops the container before importing.

## What the documentation says
- `docker cp` (the archive API): "It isn't possible to copy certain system files
  such as resources under /proc, /sys, /dev, tmpfs," "and mounts created by the
  user in the container." It suggests running tar through `docker exec`.
  https://docs.docker.com/reference/cli/docker/container/cp/
- `docker exec`: "If the container is paused, then the docker exec command fails
  with an error." https://docs.docker.com/reference/cli/docker/container/exec/
- tmpfs: "When the container stops, the tmpfs mount is removed, and files written
  there won't be persisted." https://docs.docker.com/engine/storage/tmpfs/

So a paused container's tmpfs cannot be read by either documented route, and
stopping it destroys the data. The guarantee "a frozen, bounded export" cannot
be met by the specified design.

## Affected
Commit 11 (profile, staging, immutable export) and commit 12 (pause and export
watchdog). Commits 13-18 follow them in the approved order. Input staging can
still use a trusted `docker exec -i` reader before the task starts.

## Choices for a plan revision (none taken)
| Choice | What it gives up or must prove |
| --- | --- |
| Per-execution volume for work, read after stop | A mount and a new object to remove; size bounding and archive reads must be proved. |
| Writable container layer, `docker cp` after stop | The read-only root; disk bounding on Docker Desktop must be proved. All processes are dead at read time. |
| Trusted supervisor streams an export before pause | The "freeze before reading" and "no task export command" rules; needs a way to stop task processes without the capabilities the plan drops. |

A revision should be checked with a small owner-authorized Docker probe before
more code depends on it.
