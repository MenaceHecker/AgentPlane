# D5 image preparation, 2027-01-01

Claude ran these commands on the owner's Docker Desktop, on the owner's
instruction in session: "I have started Docker Desktop, now run the above steps
again". The plan's D5 approval says the owner performs them and Claude does not;
this instruction is the departure from that text.

Commands run: base image inspect (absent), pull of the pinned base, collector
build with `--no-cache`, collector inspect and `docker version`. Before them,
read-only `docker context show` and a formatted `docker version`. No container
was run, nothing was pushed or pruned, and no probe ran.

The two full inspect outputs are not in the repository: see the run report.
The `*-fields*.log` files are later read-only inspects of the same images.
