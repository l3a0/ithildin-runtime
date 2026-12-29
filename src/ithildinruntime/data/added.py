"""The reference rows a strategy bundle adds beside the image's own files.

A bundle can carry a strategy whose instruments, price sources or splits the image's files do
not name, so it may add rows to four of them. Its text comes from `core.read_bundle`, which
judges the bundle's paths and sizes, and this module judges the rows, because `core` may not
import the loaders.

**It only ever adds.** Each file refuses a row on a key the image's own file holds, so what the
image's strategies read never depends on a bundle. The key of each file is what its reader
looks a row up by.

1. The security master and the record of splits go by instrument.
2. The price-kind contract goes by source.
3. The listing of saved answers goes by date and name.

A row of a bundle's record of splits may cite an answer either listing holds, since a published
source can name splits of several instruments at once.

A fault halts every decision, as a fault in the image's own file does. The halt names the file
and the line and quotes none of its text, as `core.refused_by` says.
"""

from __future__ import annotations

import csv
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from ithildinruntime.core import Halt, refused_by
from ithildinruntime.core.sessions import SessionTable

from .reference import (
    PriceKinds,
    SecurityMaster,
    load_master,
    load_price_kinds,
    parse_master,
    parse_price_kinds,
)
from .split_answers import AnswerListing, load_answers, parse_answers
from .splits import ADDED, SplitRecord, load_splits, parse_splits, with_added

__all__ = ["Reference", "load_reference"]

_MASTER = "reference/security_master.csv"
_KINDS = "reference/price_kinds.csv"
_ANSWERS = "reference/split_answers.csv"
_KNOWN = frozenset({_MASTER, _KINDS, _ANSWERS, ADDED})


@dataclass(frozen=True)
class Reference:
    """The three tables data reads, with a bundle's rows after the image's."""

    master: SecurityMaster
    kinds: PriceKinds
    splits: SplitRecord


def load_reference(added: Mapping[str, str], sessions: SessionTable) -> Reference:
    """The image's reference files and the rows `added` holds, by path, or a halt."""
    if unknown := sorted(set(added) - _KNOWN):
        raise Halt(f"data reads {len(unknown)} of the bundle's reference files nowhere")
    master, kinds = load_master(), load_price_kinds()
    # The image's own record is judged against the image's own files, as with no bundle.
    splits = load_splits(master=master, sessions=sessions)
    answers = load_answers()
    if (text := added.get(_MASTER)) is not None:
        more = _judged(_MASTER, "data.reference.parse_master", parse_master, text)
        _refuse_held(
            _MASTER, "an instrument", {r.id for r in master.rows}, [r.id for r in more.rows]
        )
        master = SecurityMaster((*master.rows, *more.rows))
    if (text := added.get(_KINDS)) is not None:
        stated = _judged(_KINDS, "data.reference.parse_price_kinds", parse_price_kinds, text)
        _refuse_held(
            _KINDS, "a source", {r.source for r in kinds.rows}, [r.source for r in stated.rows]
        )
        kinds = PriceKinds((*kinds.rows, *stated.rows))
    if (text := added.get(_ANSWERS)) is not None:
        listed = _judged(_ANSWERS, "data.split_answers.parse_answers", parse_answers, text)
        _refuse_held(
            _ANSWERS,
            "a date and name",
            {(e.date, e.name.casefold()) for e in answers.entries},
            [(e.date, e.name.casefold()) for e in listed.entries],
        )
        answers = AnswerListing((*answers.entries, *listed.entries))
    if (text := added.get(ADDED)) is not None:
        rows = _judged(
            ADDED,
            "data.splits.parse_splits",
            lambda text, name: parse_splits(
                text,
                name,
                master=master,
                sessions=sessions,
                listed=answers.sha256s,
                listing="either listing of saved answers",
            ),
            text,
        )
        _refuse_held(
            ADDED,
            "an instrument",
            {r.instrument for r in splits.rows},
            [r.instrument for r in rows],
        )
        splits = with_added(splits, rows, text)
    return Reference(master, kinds, splits)


def _judged[T](path: str, judge: str, parse: Callable[[str, str], T], text: str) -> T:
    """What `parse` reads of a bundle's file, with a refusal that quotes none of it."""
    try:
        return parse(text, path)
    except (Halt, ValueError, csv.Error) as error:
        raise refused_by(path, error, judge) from None


def _refuse_held(path: str, what: str, held: set, keys: list) -> None:
    for n, key in enumerate(keys, 1):
        if key in held:
            raise Halt(
                f"the bundle's {path} has its entry {n} on {what} the image's own file holds, and "
                "a bundle only adds"
            )
