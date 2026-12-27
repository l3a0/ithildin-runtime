"""Whether an account has a registered sample open, which the promotion to paper asks.

While one is open, the promotion job waits for shadow to be healthy on a release, and the
release then owes the sample a replay, as docs/architecture/07-deployment.md's environment
rule 1 says. The job's role reads no journal, so the answer comes from the two records
under `accounts/<account>/samples/` that `core/samples.py` describes and reads. Every state
but a readable end counts as open.
"""

from __future__ import annotations

from ithildinruntime.core import BlobStore, OpenSample, open_samples, replays_owed

__all__ = ["OpenSample", "open_samples", "replays_owed", "sample_open"]


def sample_open(store: BlobStore, account: str) -> bool:
    """Whether `account` has a registered sample open, read from its environment's `store`."""
    return bool(open_samples(store, account))
