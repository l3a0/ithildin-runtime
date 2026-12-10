"""What stores each read of the broker's clock in a test, which the order path is handed."""

from __future__ import annotations

from ithildinruntime.core import BlobRef, ClockRead, encode, sha256_of

__all__ = ["Clocks"]


class Clocks:
    """Keeps each read of the broker's clock with its order's name, in the order they came.

    `refuse` makes the next store raise it, as a store that refuses a write does.
    """

    def __init__(self) -> None:
        self.reads: list[tuple[str, ClockRead]] = []
        self.refuse: BaseException | None = None

    def __call__(self, order: str, read: ClockRead) -> BlobRef:
        if self.refuse is not None:
            raise self.refuse
        self.reads.append((order, read))
        return BlobRef(f"clocks/{order}-{len(self.reads)}.json", sha256_of(encode(read)))
