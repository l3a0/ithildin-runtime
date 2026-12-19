"""The confinement floor's number, which each fix to a container's confinement raises.

docs/architecture/07-deployment.md's fifth rule of "What shipping the host's files in the image
must hold" says why: no pin written after a fix merges names a digest built before it, so a
pin back never undoes a confinement fix. The writers judge it in every environment, and the pin
step only where option 2 is on. The floor is the merge commit of
the latest fix, and `main`'s history is linear, so a commit holds that merge exactly when the
number below, as that commit holds it, is at or above the floor's.

1. A pull request that changes a container's confinement, meaning a flag of its `docker run`
   line that sets its user, its capabilities, its privileges, its root, its network, its
   namespaces or its mounts, raises the number in the same change. CI's `test` job fails it
   otherwise, through scripts/confinement_floor.py's `change`.
2. A pull request that lowers the number, such as a revert of a fix, moves the floor back to the
   previous fix and reopens pins to the digests between the two, whose confinement is the same
   as the revert's. CI fails it unless its body holds a line starting `Floor moves back:` that
   says why.
3. runtime/units.py writes the number into each release's `layer.toml`, so the pin step reads a
   digest's number from its own attested image. infra.yml's apply job writes the floor itself,
   with the merge commit that raised it, to `release/floor.json` in shadow's and paper's buckets,
   and a change to this file starts that job.

Before the first fix the number is 1, and the floor is option 2's first release, the merge of
PR #737, `25dc1185`.
"""

from __future__ import annotations

CONFINEMENT_FLOOR = 1
