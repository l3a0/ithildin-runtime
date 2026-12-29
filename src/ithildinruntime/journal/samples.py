"""Which sessions of a sample the journal holds a decision of its strategy for."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from datetime import date, datetime

from ithildinruntime.core import SessionTable

from .book import View

__all__ = ["decided_since"]


def decided_since(
    view: View, seq: int, strategy: str, sessions: SessionTable
) -> Mapping[date, tuple[datetime, ...]]:
    """Each session with a `decision` entry of `strategy` after entry `seq`, and its times in order.

    A release a session ran on is one the sample opened at `seq` has run a decision on, whether
    or not the decision sent an order.
    """
    found: dict[date, set[datetime]] = defaultdict(set)
    for number, entry in view.decisions.items():
        if number > seq and any(one.strategy == strategy for one in entry.targets):
            found[sessions.opened_by(entry.decision_at).day].add(entry.decision_at)
    return {day: tuple(sorted(times)) for day, times in found.items()}
