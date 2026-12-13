"""Whether an account has a registered sample open, which the promotion to paper asks.

docs/architecture/07-deployment.md's environment rule 1 says the promotion job waits for shadow
to be healthy on a digest only while paper has a registered sample open. A sample opens only
under a registration, which #41 builds at the first registration, and no registration exists
yet. So `sample_open` answers that no sample is open, as `runtime.supervisor.match`'s
`RETIRING` records that the retiring check measures nothing.

#41's build makes `sample_open` read the account's registrations, and a registration it cannot
read counts as open, because missing input means stop. tests/test_sample.py fails once code
that names a registration exists under `src/` while this module still answers without reading
one, so the wait cannot stay off by accident once a sample can be open.
"""

from __future__ import annotations

from ithildinruntime.core import BlobStore

__all__ = ["NO_REGISTRATION", "sample_open"]

# What `sample_open` answers from while no registration exists. #41's build deletes it, and
# tests/test_sample.py holds that it is gone once a registration is.
NO_REGISTRATION = "no sample can be open: no registration exists, which #41 builds"


def sample_open(store: BlobStore, account: str) -> bool:
    """Whether `account` has a registered sample open, read from its environment's `store`.

    False while no registration exists, whatever the store holds.
    """
    del store, account
    return False
