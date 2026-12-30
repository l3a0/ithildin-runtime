"""`ithildin fill confirm`: the owner brings a fill the platform did not send into a book.

The broker can trade in the account on its own. The journal then keeps the fill
as unmatched, which holds the account, and a `clear` of it moves nothing, so
recover halts at every later decision. This command writes the `outside_fill`
entry that moves one strategy's book by the fill, as the broker gave it.
docs/what-a-person-runs.md's `### The commands` says when to run it.

1. It reads the journal first. Where every fill is in a book already, it writes
   nothing and names the entry that brought each in.
2. It refuses, before it writes anything, each fill the book cannot take.
   `journal.taken_in` holds the fold's own refusals, which the command also
   asks of what a stored broker read says, and `_refuse` adds the
   ones no fold can make: a second entry that carries the same fill id with
   other content, a fill that no record ties to an order while another
   sender's order may have made it, an instrument the strategy does not trade,
   and one that another strategy or a contract-suite run holds.
3. It then switches the strategy off, stores the owner's record and journals
   the entry, in that order. So a crash between two of them leaves a strategy
   that is off, and a rerun finds what stands and does the rest. The record
   goes before the entry, because an entry whose record is not stored halts the
   book. Only the owner's role can store it.
4. It ends by naming what still stops the account, in the order to clear it,
   with the command for each. The kill switch comes after the holds and after a
   decision that found the book and the broker agree, because the switch is
   what stops every order until then.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager

from ithildinruntime.core import (
    BOOK_DIFFERS,
    LOSS_UNREAD,
    NO_CLEAR,
    SUITE,
    Account,
    BlobMissing,
    CodecError,
    Confirmation,
    Conflict,
    Fill,
    Halt,
    KeyExists,
    OrderRecord,
    OrdersRead,
    OrderState,
    StoreError,
    TimeInForce,
    clear_step,
    decode_output,
    kill_switch_key,
    off_switch_key,
    pull_name,
    release_key,
    sha256_of,
    timestamp_part,
    unconfirmed,
)
from ithildinruntime.journal import (
    NumberTaken,
    OutsideFill,
    OutsideFillEntry,
    StrategyOffEntry,
    StrategyOnEntry,
    View,
    closing_of,
    stamped,
    taken_in,
)

from .clears import (
    FIRST_HOLDS,
    ORDER_DONE,
    Say,
    Tools,
    _bounds,
    _caller,
    _open,
    _store_said,
    _view,
    _who,
    confirm_step,
)
from .release_check import Refused, Unreachable, check
from .running import Runs, in_force_on, instruments_of
from .switches import _read, _stored, none_runs, not_next, strategy_off

__all__ = ["fill_confirm"]

# How many views the entry is tried on, since another writer can take each number.
_VIEWS = 8
_STEPS = (
    "docs/what-a-person-runs.md's `#### When an order or fill the platform did not send pulls the "
    "switch`"
)
# What each of two holds waits for before its clear.
_LOSS_JUDGED = ", once the owner judges that day's loss inside its stop"


class _Kept(Exception):
    """Why this run brings no fill in, before what it wrote so far is said."""


def fill_confirm(
    tools: Tools,
    account: Account,
    entries: tuple[int, ...],
    strategy: str,
    source: str,
    reason: str,
    say: Say,
) -> None:
    """Bring the unmatched fills at `entries` into `strategy`'s book, as the owner confirms them.

    `entries` is sorted and names each once. `source` is `broker` for the
    broker's own trade and `other` for any other. It confirms nothing until it
    has read what both sessions run, since the strategy's own settings say what
    it trades. A fill the journal already holds as confirmed asks for none of
    that, so a rerun answers after the strategies' pin has moved too.
    """
    by = _caller(tools)
    journal = tools.journal(account)
    data = _record(account, entries, strategy, source)
    sha = sha256_of(data)
    runs: Runs | None = None
    trades: tuple[str, ...] = ()
    checked, stored, switched = False, False, False
    wrote = _wrote(account, strategy, None, switched)
    for _ in range(_VIEWS):
        with _leaving(wrote):
            view = _view(journal)
        try:
            if held := _held(view, entries, strategy, source, say):
                _left(tools, account, held, say)
                return
            if runs is None:
                with _leaving(wrote):
                    runs = in_force_on(tools, account, strategy, every=True)
                    if not runs.by:
                        none = none_runs(account, strategy, runs)
                        raise Refused(f"{none}, so no book takes the fill")
                    trades = instruments_of(tools, runs.by, strategy)
            with _leaving(wrote):
                _refuse(tools, view, entries, strategy, trades)
        except _Kept as error:
            raise Refused(f"{error}. {wrote}") from None
        with _leaving(wrote):
            off = _standing_off(tools, account, strategy, view)
        if not checked:
            # A stand-in for the switch-off's number, which no step before this one can know.
            _bounds(OutsideFillEntry(entries, strategy, source, off or 1, sha, reason, by))
            why = unconfirmed(
                lambda _: data, account.name, Confirmation(sha, entries, strategy, source)
            )
            if why is not None:
                raise Refused(
                    f"no reader would take the record this run would store: {why}. Name fewer "
                    f"entries. {wrote}"
                )
            check(tools.store, account, ["outside_fill"], tools.github, tools.now())
            if not runs.next:
                say(not_next(strategy))
            checked = True
        if off is None:
            try:
                strategy_off(tools, account, strategy, reason, say, runs.by[0].where)
            except (Refused, Unreachable) as error:
                raise type(error)(
                    f"{error}. No fill was confirmed and no book moved, so once that is dealt "
                    "with, run the same `ithildin fill confirm` again"
                ) from None
            switched = True
            wrote = _wrote(account, strategy, sha if stored else None, switched)
            continue
        if not stored:
            if not _store(tools, account, sha, data, say):
                continue
            stored = True
            wrote = _wrote(account, strategy, sha, switched)
        entry = OutsideFillEntry(entries, strategy, source, off, sha, reason, by)
        try:
            ack, _ = journal.record(view, entry, tools.now())
        except (NumberTaken, Conflict):
            # S3's 409 means nothing landed, as another writer's number does.
            continue
        except Halt as halt:
            raise Refused(f"the journal refuses the confirmation: {halt.reason}. {wrote}") from None
        except StoreError as error:
            before = f"after its record {sha} was stored"
            if switched:
                before += f" and {strategy} was switched off"
            raise _store_said(
                error,
                f"the confirmation may not have been journaled, {before}",
                f"the confirmation was not journaled, {before}",
            ) from None
        say(
            f"entry {ack.seq} brings the {_fills(entries)} into {strategy}'s book as "
            f"{_whose(source)}, by {_who(by)}"
        )
        before = closing_of(view, strategy)
        if source != "broker" and before is not None and not before.declined:
            # A strategy is closing on its newest entry alone, so this one ends the close.
            may = (
                ". An order of the close the broker already took may still fill, and "
                "`ithildin strategy on` refuses until it ends"
            )
            say(
                f"the close of what the broker's own trade left {strategy} is over, so until "
                "another trade of the broker's own is confirmed, no decision closes anything it "
                f"still holds{may if before.working else ''}"
            )
        _left(tools, account, (ack.seq,), say)
        return
    raise Unreachable(
        f"none of {_VIEWS} tries confirmed a fill, because other writers came first. {wrote}. "
        "Run the same command again"
    )


def _sender(strategy: str) -> str:
    return "a contract-suite run" if strategy == SUITE else strategy


def _other_order(view: View, fill: Fill, strategy: str) -> OrderRecord | None:
    """An order of another sender in `fill`'s instrument that may have made it.

    It is asked of a fill that no record ties to an order, whose sender the
    platform therefore cannot tell. The platform sends orders for the day or its
    closing auction alone, so one from an earlier day that has ended made no
    fill since. An order for the day given up as `Lost` is the exception, since a
    broker may hold one for the next open and only a list that omitted it says it
    did not. Any other may have made this one, whatever its side or size, so the
    command refuses rather than weigh how likely it is.
    """
    for name, order in view.orders.items():
        sent = order.sent_at
        if sent is None or order.intent.strategy == strategy:
            continue
        unproved = order.state is OrderState.LOST and order.intent.time_in_force is TimeInForce.DAY
        may = sent.date() == fill.at.date() or name in view.live or unproved
        if may and order.intent.instrument == fill.instrument:
            return order
    return None


@contextmanager
def _leaving(wrote: str) -> Iterator[None]:
    """Add what the run has written so far to a read that ends it."""
    try:
        yield
    except (Refused, Unreachable) as error:
        raise type(error)(f"{error}. {wrote}") from None


def _wrote(account: Account, strategy: str, sha: str | None, switched: bool) -> str:
    """What a run that confirms no fill leaves behind, `sha` naming the owner's record it left."""
    if not switched and sha is None:
        return "This run wrote nothing"
    off = f". It switched {strategy} off, which stays" if switched else ""
    record = (
        "" if sha is None else f". The owner's record {release_key(account.name, sha)} stays stored"
    )
    return f"This run moved no book{off}{record}"


def _record(account: Account, entries: tuple[int, ...], strategy: str, source: str) -> bytes:
    """The owner's record, which `core.unconfirmed` reads: the entry's own values, as JSON."""
    said = {
        "account": account.name,
        "entries": list(entries),
        "strategy": strategy,
        "source": source,
    }
    return json.dumps(said, sort_keys=True, separators=(",", ":")).encode()


def _fills(entries: tuple[int, ...]) -> str:
    noun = "fill at entry" if len(entries) == 1 else "fills at entries"
    return f"{noun} {', '.join(map(str, entries))}"


def _whose(source: str) -> str:
    return "the broker's own trade" if source == "broker" else "a trade not the broker's own"


def _held(
    view: View, entries: tuple[int, ...], strategy: str, source: str, say: Say
) -> tuple[int, ...]:
    """The `outside_fill` entries that brought in every fill of `entries`, or none where none is in.

    It refuses a list that mixes fills already in with new ones, and one whose
    fills are in under another strategy or source, since no command moves them.
    """
    brought = view.brought_in
    inside = tuple(n for n in entries if n in brought)
    if not inside:
        return ()
    if len(inside) < len(entries):
        raise _Kept(
            f"the {_fills(inside)} already entered a book, by "
            f"{', '.join(f'entry {n}' for n in sorted({brought[n] for n in inside}))}. Name only "
            "the ones that have not"
        )
    found = tuple(sorted({brought[n] for n in entries}))
    for seq in found:
        entry = view.outside_fills[seq].entry
        say(
            f"nothing to do: entry {seq} brought the {_fills(entry.entries)} into "
            f"{entry.strategy}'s book as {_whose(entry.source)}, by {_who(entry.by)}"
        )
    other = [
        n
        for n in found
        if (one := view.outside_fills[n].entry).strategy != strategy or one.source != source
    ]
    if other:
        raise _Kept(
            f"this run asked for {strategy} and the source {source}, which "
            f"{', '.join(f'entry {n}' for n in other)} does not say. A confirmed fill cannot be "
            "moved, and deleting its record halts the account"
        )
    return found


def _listed_as(tools: Tools, view: View, broker_order_id: str) -> dict[str, str]:
    """Each of the platform's client order ids that the reads behind the order's `row_cancel`
    entries list it under, with the strategy the id names.

    The kill switch cancels a row by the broker's id where the journal holds its
    order ended or not at all, and that entry carries no client order id. Only
    the stored read it names does. So no fold can check this. A row the broker
    lists under no id says nothing of who sent it.
    """
    names: list[str | None] = []
    for row in view.row_cancels.values():
        if row.entry.broker_order_id != broker_order_id or row.entry.client_order_id is not None:
            continue
        ref = view.reads[row.entry.read].ref
        what = f"the broker read {ref.key}, which says who sent the order {broker_order_id}, could"
        try:
            data = tools.store.get(ref.key)
        except BlobMissing:
            raise Refused(f"{what} not be read: the store holds nothing there") from None
        except StoreError as error:
            raise _store_said(error, f"{what} not be read") from None
        try:
            if sha256_of(data) != ref.sha256:
                raise CodecError("its bytes are not the ones the journal names")
            reads = decode_output(data, OrdersRead).entries
            rows = [order for read in reads for order in read.orders]
            mine = [one.client_order_id for one in rows if one.broker_order_id == broker_order_id]
            if not mine:
                raise CodecError("it does not list the order")
        except CodecError as error:
            raise Refused(f"{what} not be read: {error}") from None
        names += mine
    return stamped(names)


def _refuse(
    tools: Tools, view: View, entries: tuple[int, ...], strategy: str, trades: tuple[str, ...]
) -> None:
    """Refuse a fill the strategy's book cannot take, naming its entry and why.

    `trades` are the instruments the strategy trades wherever the account runs it.
    """
    kept = {one.seq: one.name for one in view.unmatched if one.kind == "fill"}
    for number in entries:
        twins = [seq for seq, name in kept.items() if name == kept.get(number) and seq != number]
        if twins:
            raise _Kept(
                f"entry {number} and entry {twins[0]} carry one fill id with different content, "
                "so which one the broker made is not known"
            )
    try:
        # What the journal alone refuses comes first, so no store answer hides it.
        _, _, fills = taken_in(view, strategy, entries, "this confirmation")
        orders = {fill.broker_order_id for fill in fills}
        listed = {order: _listed_as(tools, view, order) for order in orders}
        taken_in(view, strategy, entries, "this confirmation", listed)
    except Halt as halt:
        raise _Kept(halt.reason) from None
    for number, fill in zip(entries, fills, strict=True):
        named = view.senders(fill.broker_order_id) or listed[fill.broker_order_id]
        if not named and (order := _other_order(view, fill, strategy)) is not None:
            raise _Kept(
                f"entry {number} may be a fill of the order {order.intent.client_order_id}, which "
                f"{_sender(order.intent.strategy)} sent in {fill.instrument} on "
                f"{order.sent_at:%Y-%m-%d}, since no record says which order made it. Look "
                "the fill's order up at the broker's console before naming another strategy"
            )
        if fill.instrument not in trades:
            raise _Kept(
                f"entry {number} is a fill in {fill.instrument}, which {strategy} does not trade"
            )
        if others := [name for name in view.holders(fill.instrument) if name != strategy]:
            named = [_sender(name) for name in others]
            raise _Kept(
                f"entry {number} is a fill in {fill.instrument}, which {', '.join(named)} holds, "
                f"so {strategy}'s book may not be the one it belongs to"
            )


def _standing_off(tools: Tools, account: Account, strategy: str, view: View) -> int | None:
    """The `strategy_off` entry of the version of `off.json` that stands, or `None`.

    `None` where none stands, where no entry names it, such as after a run that
    died before it journaled, and where a `strategy_on` names it, before or
    after the switch-off's own entry, since its delete is still to land.
    """
    stands = _stored(tools.store, off_switch_key(account.name, strategy))
    if stands is None:
        return None
    version = (strategy, stands.etag, stands.stored_at)
    named = {
        seq: entry
        for seq, entry in view.persons.items()
        if isinstance(entry, StrategyOffEntry | StrategyOnEntry)
        and (entry.strategy, entry.off, entry.stored_at) == version
    }
    if any(isinstance(entry, StrategyOnEntry) for entry in named.values()):
        return None
    return max(named, default=None)


def _store(tools: Tools, account: Account, sha: str, data: bytes, say: Say) -> bool:
    """Store the owner's record, or find the same one there, since its key is its SHA-256.

    `False` where S3's 409 says the write met another and did not land.
    """
    key = release_key(account.name, sha)
    try:
        tools.store.create(key, data, sha)
    except KeyExists:
        return True
    except Conflict:
        return False
    except StoreError as error:
        after = "The strategy stays off, and the confirmation was not journaled"
        raise _store_said(
            error,
            f"the owner's record {key} may not have been stored. {after}",
            f"the owner's record {key} was not stored. {after}",
        ) from None
    say(f"stored the owner's record {key}")
    return True


def _left(tools: Tools, account: Account, found: tuple[int, ...], say: Say) -> None:
    """Say whether each entry of `found` counts, and what still stops the account, in order."""
    try:
        view = _view(tools.journal(account))
        mine = [view.outside_fills[seq] for seq in found]
        for one in mine:
            _switch_off(tools, account, view, one, say)
        holds = list(_holds(tools, account, view, mine))
        pulls = list(_pulls(tools, account, view, mine))
        steps = [*holds, _wait(tools, account, found[-1]), *pulls] if pulls else holds
    except (Refused, Unreachable, StoreError) as error:
        said = (
            _store_said(error, "the store did not answer")
            if isinstance(error, StoreError)
            else error
        )
        raise type(said)(
            f"{', '.join(f'entry {n}' for n in found)} is journaled, but what still stops the "
            f"account could not be read: {said}. Run the same command again, which writes nothing "
            "more and lists it"
        ) from None
    status = f"`ithildin status --account {account.name}`"
    if steps:
        say(
            f"what still stops {account.name}, to clear in this order. Read why each hold stands "
            f"with `ithildin halt explain --account {account.name}`, and why each entry of the "
            f"kill switch does with {status}. Clear one this trade did not cause only once its own "
            f"cause has ended, and clear the kill switch only as {_STEPS} says"
        )
        for place, step in enumerate(steps, 1):
            say(f"{place}. {step}")
    else:
        say(f"no hold and no entry of the kill switch still stops {account.name}")
    say(
        f"run {status} for anything else that stops the account, such as the loss stop, and again "
        "after the next decision, which compares the book with the broker"
    )


def _wait(tools: Tools, account: Account, newest: int) -> str:
    """The comparison with the broker, which comes while the switch still stops every order.

    It names the time as `ithildin status` names a decision's, so the two compare.
    """
    try:
        journaled = next(tools.journal(account).read(newest - 1)).built_at
    except Halt as halt:
        raise Refused(f"the journal cannot be read: {halt.reason}") from None
    return (
        "before any clear of the kill switch, see that the `stage execution/recover` line of "
        f"`ithildin status --account {account.name}` names a decision later than "
        f"{timestamp_part(journaled)}, when entry {newest} was journaled, and says `succeeded`"
    )


def _switch_off(tools: Tools, account: Account, view: View, one: OutsideFill, say: Say) -> None:
    """Say whether the switch-off the entry names still stands, and what the next decision does.

    A strategy is closing on its newest entry alone, which a rerun need not
    name, so whether a close goes out is asked of the strategy and not of `one`.
    """
    strategy = one.entry.strategy
    named = view.persons[one.entry.off]
    assert isinstance(named, StrategyOffEntry)
    stands = _stored(tools.store, off_switch_key(account.name, strategy))
    closing = closing_of(view, strategy)
    left = closing is not None and closing.left != ()
    if stands is None:
        said = (
            ", so no decision closes what is left, and once nothing else stops the account the "
            "next one that runs it trades to its full target, which `ithildin strategy off "
            f"--account {account.name} --strategy {strategy} --reason <why>` stops"
            if left
            else ""
        )
        say(f"{strategy} is not off: the switch-off entry {one.seq} names no longer stands{said}")
        return
    standing = (stands.etag, stands.stored_at)
    if closing is not None and left and closing.off == standing:
        by = view.outside_fills[closing.fill].entry.off
        switch = view.persons[by]
        assert isinstance(switch, StrategyOffEntry)
        say(
            f"{strategy} is off, by entry {by}, for the reason {switch.reason!r}. Once nothing "
            f"else stops the account, the next decision that runs {strategy} closes what it still "
            "holds, even where an earlier close was declined, and each later one closes what is "
            f"left. Leave {strategy} off until it holds nothing, since switching it on ends the "
            "close. Close nothing by hand at the broker's console"
        )
        return
    if standing == (named.off, named.stored_at):
        say(
            f"{strategy} is off, by entry {one.entry.off}, for the reason {named.reason!r}. Switch "
            f"it on last with `ithildin strategy on --account {account.name} --strategy {strategy} "
            "--reason <why>`, once nothing else stops the account, and where it was off for "
            "another cause before this confirmation, once that cause has ended too"
        )
        return
    # #152's close of what the broker left reads the standing version, so it would not start.
    declined = (
        ". A close of what the broker left reads that as declined, so no decision closes it "
        "until another trade of the broker's own is confirmed"
        if left
        else ""
    )
    say(
        f"{strategy} is off by another switch-off than the one entry {one.seq} names, entry "
        f"{one.entry.off}{declined}"
    )


def _orders(mine: list[OutsideFill]) -> set[str]:
    """The broker's id of each order whose fills `mine` brought in, which names their trade."""
    return {fill.broker_order_id for one in mine for fill in one.fills}


def _holds(tools: Tools, account: Account, view: View, mine: list[OutsideFill]) -> Iterator[str]:
    """Each hold that stands, in the order to clear it, with its command.

    First an entry of `mine` its record does not confirm, then each unmatched
    order or fill in dispute of the same trade, then each hold of a book that
    differs or of a loss no stage could read, then the rest. Three carry a condition of their own:
    an order the broker still lists as open would halt recover again, a clear of a fill in dispute
    keeps the first content, and only the owner judges a loss no stage could read.

    A fill of the same trade that a clear released holds nothing, yet no book
    has it, so recover can halt on it. It is listed with that trade's others.
    """
    clear = f"ithildin halt clear --account {account.name}"
    ours = {str(one.seq) for one in mine}
    orders = _orders(mine)
    kept = {str(one.seq): one for one in view.unmatched}
    disputes = {str(one.seq): one for one in view.disputes}
    ranked: list[tuple[int, str]] = []
    found = _open(tools, account, view)
    holding = {firing.firing for firing in found}
    for number, one in kept.items():
        if (
            isinstance(one.held, Fill)
            and one.held.qty != 0
            and one.held.broker_order_id in orders
            and one.seq not in view.brought_in
            and number not in holding
        ):
            ranked.append(
                (
                    1,
                    f"the fill at entry {number} of the same trade, which a clear released and no "
                    "book holds. Where the broker's position counts it, bring it into a book with "
                    f"{confirm_step(account.name, number)}",
                )
            )
    for firing in found:
        name = firing.firing
        if firing.confirms:
            rank = 0 if name in ours else 3
            ranked.append((rank, f"entry {name}, because {firing.why}. No clear ends that"))
        elif name is None:
            ranked.append((3, f"{firing.key}, a blob no clear can name, which the owner reads"))
        elif (dispute := disputes.get(name)) is not None:
            same = " of the same trade" if dispute.fill.broker_order_id in orders else ""
            ranked.append(
                (
                    1 if same else 3,
                    f"the fill in dispute at entry {name}{same}, whose two contents "
                    f"`ithildin halt explain --account {account.name} {name}` shows"
                    f"{FIRST_HOLDS}: "
                    f"`{clear} {name} --reason <why>`",
                )
            )
        elif (one := kept.get(name)) is None:
            cause = name.split("-")[1] if "/" not in name else ""
            rank = 2 if cause in (BOOK_DIFFERS, LOSS_UNREAD) else 3
            when = _LOSS_JUDGED if cause == LOSS_UNREAD else ""
            ranked.append((rank, f"the halt {name}{when}: `{clear} {name} --reason <why>`"))
        elif isinstance(one.held, Fill) and one.held.qty != 0:
            same = " of the same trade" if one.held.broker_order_id in orders else ""
            ranked.append(
                (
                    1 if same else 3,
                    f"the unmatched fill at entry {name}{same}: {confirm_step(account.name, name)}",
                )
            )
        else:
            order = one.held.broker_order_id if isinstance(one.held, Fill) else one.name
            same = " of the same trade" if one.kind != "record" and order in orders else ""
            when = ORDER_DONE if one.kind == "order" else ""
            ranked.append(
                (
                    1 if same else 3,
                    f"the unmatched {one.kind} at entry {name}{same}{when}: "
                    f"`{clear} {name} --reason <why>`",
                )
            )
    # `sorted` keeps the store's order within a rank, which is the order the halts were stored.
    yield from (step for _, step in sorted(ranked, key=lambda pair: pair[0]))


def _pulls(tools: Tools, account: Account, view: View, mine: list[OutsideFill]) -> Iterator[str]:
    """Each entry of the kill switch, the ones this trade pulled first, with its command.

    Then each pull execution still owes for an unmatched order or fill, which
    it makes once no switch stands, so clearing the last listed one brings it.
    """
    found = _read(tools.store, kill_switch_key(account.name), account)
    standing = {} if found is None else found.entries
    if standing is None:
        assert found is not None
        yield f"the kill switch, whose entries cannot be read ({found.why}). {NO_CLEAR}"
        return
    orders = _orders(mine)
    ours = {pull_name(n) for one in mine for n in one.entry.entries}
    ours |= {pull_name(n.seq) for n in view.unmatched if n.kind == "order" and n.name in orders}
    for name in sorted(standing, key=lambda n: (n not in ours, n)):
        yield f"the kill switch's entry {name}: {clear_step(account.name, name)}"
    for seq, name in view.owed_pulls:
        if name not in standing:
            yield (
                f"the kill switch's entry {name}, which execution still owes for entry {seq} and "
                f"pulls once no switch stands. Then {clear_step(account.name, name)}"
            )
