"""The hard caps each `verdict` of an account was judged under, by the entries that name them.

A `verdict` keeps the canonical bytes of the caps the gate read, so a cap that
was raised and lowered again between two reads of the blob still shows here. The
supervisor's retiring check asks it whether a sample's limits moved. It reads
forward from the newest entry it saw, and decodes each version of the caps once.
"""

from __future__ import annotations

from ithildinruntime.core import CodecError, Halt, HardCaps, decode

from .chain import Journal
from .entries import VerdictEntry, record_of

__all__ = ["GateCaps"]


class GateCaps:
    """The caps of each verdict numbered above `after`, read as the journal grows."""

    def __init__(self, journal: Journal, after: int) -> None:
        self._journal = journal
        self._read = after
        self._caps: dict[str, tuple[list[int], HardCaps]] = {}

    def since(self, seq: int, through: int) -> list[tuple[int, HardCaps]]:
        """Each version of the caps a verdict numbered above `seq` names, read up to `through`.

        Each comes with the number of the first such verdict.
        An entry whose caps this release cannot decode raises `Halt`.
        """
        if through > self._read:
            for entry in self._journal.read(after=self._read):
                record = record_of(entry)
                if isinstance(record, VerdictEntry):
                    caps = self._decoded(entry.seq, record)
                    self._caps.setdefault(record.caps_sha256, ([], caps))[0].append(entry.seq)
                self._read = entry.seq
        return [
            (min(one for one in numbers if one > seq), caps)
            for numbers, caps in self._caps.values()
            if numbers[-1] > seq
        ]

    def _decoded(self, seq: int, record: VerdictEntry) -> HardCaps:
        if (known := self._caps.get(record.caps_sha256)) is not None:
            return known[1]
        try:
            return decode(record.caps, HardCaps)
        except CodecError as error:
            raise Halt(f"the caps entry {seq} keeps are none this release reads: {error}") from None
