"""The account's hold until a person clears it, for #309.

Every figure is made up. `core.holding` says which faults hold, from the hard
caps' `release_needs_blob` and `holding_causes`, and `execution.holds` writes a
hold as a halt in the account's halts folder and journals a `hold` entry. These
tests hold four things.

1. Which faults hold, read from the caps, with every answer that cannot be read
   holding.
2. Each place a fault holds: recover's comparison with the broker and data's
   halt, the send stage's comparison, the gate's quote fault at the ask and at
   an order's own check, and #206's two cases, which hold only where every cause
   does.
3. What a hold leaves behind: its blob, its entry, its page, and a hold S3 did
   not store, which this process reads as standing.
4. Recover's drill: a book that disagrees with the broker, then the next
   session's first order refused until a clear.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal

import pytest

from ithildinruntime.core import (
    BOOK_DIFFERS,
    CAUSES,
    LOSS_UNREAD,
    PRICE_KIND_UNSTATED,
    QUOTE_AGED,
    QUOTE_FAULT,
    RECOVER_STAGE,
    SNAPSHOT_UNSTORED,
    BlobRef,
    Clears,
    DecisionResult,
    Halt,
    HaltRecord,
    QuoteFault,
    Snapshot,
    StoreUnavailable,
    account_halt_key,
    account_halts_prefix,
    caps_key,
    decode,
    encode,
    holds,
    names_unconfirmed_snapshot,
    names_unstated_kind,
    parse_holding_causes,
    quote_faults,
    require_quote,
    result_key,
    valuing,
)
from ithildinruntime.data import source
from ithildinruntime.data.stage import _counted
from ithildinruntime.execution import holds as holds_module
from ithildinruntime.execution.brokers.faults import EditCash, Faults
from ithildinruntime.execution.holds import HoldBlob
from ithildinruntime.journal import ClearEntry, HoldEntry, NumberTaken
from tests.support import gates
from tests.support.journals import BY
from tests.support.order_world import SHADOW_TOP, caps_blob
from tests.support.send_world import CHAN, SendWorld
from tests.support.sim_world import ACCOUNT, DEPLOYMENT, FULL, GLD, USO, after, close_of

DAYS = [FULL, after(FULL), after(FULL, 2), after(FULL, 3)]
CLOSES = {GLD: {day: 100 + n for n, day in enumerate(DAYS)}, USO: {day: 20 for day in DAYS}}
PAIR = {CHAN: {GLD: 3, USO: -5}}
TICK = timedelta(microseconds=1)
D = Decimal
# The caps of live, which leave both fields out, so every cause holds and only the owner clears.
LIVE: Mapping[str, object] = {}


def early(day: date) -> datetime:
    return close_of(day) - timedelta(minutes=20)


def world(top: Mapping[str, object] = SHADOW_TOP, targets=None) -> SendWorld:
    """A world whose first decision, at the close of the first session, has sent `targets`."""
    made = SendWorld(CLOSES, caps_top=top)
    made.ready(close_of(FULL), targets if targets is not None else {CHAN: {GLD: 0, USO: 0}})
    result = made.send_stage()
    assert result.halt is None, result.halt.reason
    return made


def key_of(cause: str, at: datetime) -> str:
    return account_halt_key(ACCOUNT, "execution", cause, at, 1)


def firing_of(key: str) -> str:
    return key.rsplit("/", 1)[1].removesuffix(".json")


def listed(made: SendWorld) -> list[str]:
    return made.store.list(account_halts_prefix(ACCOUNT), None)


def changed(made: SendWorld, instrument: str, **fields: object) -> None:
    """Every later snapshot's quote of `instrument` with `fields` changed."""
    snapshot = made.snapshot

    def with_fields(at: datetime, **changes: object) -> Snapshot:
        found = snapshot(at, **changes)
        if instrument not in found.quotes:
            return found
        quote = replace(found.quotes[instrument], **fields)
        return replace(found, quotes={**found.quotes, instrument: quote})

    made.snapshot = with_fields  # type: ignore[method-assign]


# 1. Which faults hold.


def blob(**top: object) -> bytes:
    return caps_blob(gates.caps(), ACCOUNT, top)


@pytest.mark.parametrize(
    ("written", "read"),
    [
        (list(CAUSES), frozenset(CAUSES)),
        ([], frozenset()),
        (
            ["book_differs", "a_word_no_release_raises"],
            {"book_differs", "a_word_no_release_raises"},
        ),
        ("book_differs", None),
        ({"book_differs": True}, None),
        (["book-differs"], None),
        (["book_differs", 1], None),
        ([""], None),
        (["_lead"], None),
        (None, None),
    ],
)
def test_the_holding_set_is_a_list_of_cause_words_or_reads_as_every_cause(
    written: object, read: object
) -> None:
    assert parse_holding_causes(blob(holding_causes=written), ACCOUNT) == read


def test_a_blob_with_no_set_or_another_accounts_reads_as_every_cause() -> None:
    assert parse_holding_causes(blob(), ACCOUNT) is None
    assert parse_holding_causes(blob(holding_causes=list(CAUSES)), "sim-2") is None
    assert parse_holding_causes(b"not json", ACCOUNT) is None


def finds(data: bytes | None | Exception):
    def find(key: str) -> bytes | None:
        assert key == caps_key(ACCOUNT)
        if isinstance(data, Exception):
            raise data
        return data

    return find


@pytest.mark.parametrize(
    ("data", "cause", "holding", "owner_only", "why"),
    [
        (None, BOOK_DIFFERS, True, True, "caps.json is missing, and no clear releases it until"),
        (
            StoreUnavailable("k", "the store's own text"),
            BOOK_DIFFERS,
            True,
            True,
            "StoreUnavailable), and no clear releases it until it can",
        ),
        (blob(), QUOTE_AGED, True, True, "do not set release_needs_blob to false"),
        (blob(release_needs_blob=True), QUOTE_AGED, True, True, "release_needs_blob"),
        (blob(release_needs_blob=0), QUOTE_AGED, True, True, "release_needs_blob"),
        (blob(release_needs_blob=False), QUOTE_AGED, True, False, "absent or unread"),
        (blob(release_needs_blob=False, holding_causes="x"), QUOTE_AGED, True, False, "unread"),
        (blob(**SHADOW_TOP), BOOK_DIFFERS, True, False, "holding_causes names book_differs"),
        (blob(**SHADOW_TOP), QUOTE_AGED, False, False, "holding_causes leaves quote_aged out"),
        (blob(release_needs_blob=False, holding_causes=[]), BOOK_DIFFERS, False, False, "out"),
    ],
)
def test_a_cause_holds_unless_caps_that_need_no_release_blob_leave_it_out(
    data: object, cause: str, holding: bool, owner_only: bool, why: str
) -> None:
    found = holds(finds(data), ACCOUNT, cause)  # type: ignore[arg-type]
    assert (found.holds, found.owner_only) == (holding, owner_only)
    assert why in found.why
    assert "the store's own text" not in found.why


def test_the_owners_drafts_hold_the_six_causes_and_not_quote_aged() -> None:
    caps = blob(**SHADOW_TOP)
    assert all(holds(finds(caps), ACCOUNT, cause).holds for cause in CAUSES)
    assert not holds(finds(caps), ACCOUNT, QUOTE_AGED).holds
    assert QUOTE_AGED not in CAUSES and len(set(CAUSES)) == 6


# The reasons each module gives for a price of unstated kind, built by the module's own code.


def unstated_bar() -> list[str]:
    bar = replace(gates.stated(GLD, FULL, D(100)), price_kind="unstated")
    return source._unstated(GLD, [bar])


def unstated_close() -> str:
    """`core.valuing`'s reason for a close of unstated kind, raised by its own code."""
    bar = replace(gates.stated(GLD, FULL, D(100)), price_kind="unstated")
    with pytest.raises(Halt) as halted:
        valuing._close(GLD, (bar,), FULL)
    return halted.value.reason


def unstated_quote_kind() -> str:
    """`data.source`'s reason for a quote whose kind the contract states nothing of."""
    snapshot = gates.quoted({GLD: (3, "3.01")})
    quote = replace(snapshot.quotes[GLD], normal_status="unstated")
    snapshot = replace(snapshot, quotes={GLD: quote})
    (reason,) = [
        r
        for r in source._quote_halts(snapshot, (GLD,), source.load_sessions())
        if "quote_kinds.csv" in r
    ]
    return reason


def test_every_reason_that_names_a_price_of_unstated_kind_is_read_as_one() -> None:
    """Each reason is built by the code that gives it, so a reworded reason fails here."""
    snapshot = gates.quoted({GLD: (3, "3.01")})
    at = snapshot.decision_at
    quote = replace(snapshot.quotes[GLD], price_kind="unstated")
    (fault,) = [f for f in quote_faults(quote, at, at) if "price kind" in f]
    reasons = [
        *unstated_bar(),
        unstated_close(),
        fault,
        f"GLD's quote cannot be read: {fault}",
        unstated_quote_kind(),
        f"a.json, which counts: {unstated_bar()[0]}",
        f"something else; {fault}",
    ]
    assert all(names_unstated_kind(reason) for reason in reasons)
    others = [
        "GLD's bar for 2026-11-04 has prices that contradict each other: its high of 1",
        "GLD has no quote in the snapshot",
        "GLD's quote cannot be read: its status is 'Halted'",
    ]
    assert not any(names_unstated_kind(reason) for reason in others)


def test_a_snapshot_data_could_not_read_back_as_stored_is_read_as_unconfirmed() -> None:
    counts = BlobRef("runs/x/data/snapshot.json", "a" * 64)
    unread = _counted(counts, (), (GLD,), "r1", {}, False)
    misread = _counted(counts, (b"other bytes",), (GLD,), "r1", {}, False)
    assert all(names_unconfirmed_snapshot(r) for r in (*unread, *misread))
    assert not names_unconfirmed_snapshot(unstated_bar()[0])


def test_a_quote_the_judge_refuses_raises_a_quote_fault_and_a_missing_one_a_plain_halt() -> None:
    snapshot = gates.quoted({GLD: (3, "3.01")})
    at = snapshot.decision_at
    faulty = replace(snapshot, quotes={GLD: replace(snapshot.quotes[GLD], status="Halted")})
    with pytest.raises(QuoteFault):
        require_quote(faulty, GLD, at)
    with pytest.raises(Halt) as missing:
        require_quote(replace(snapshot, quotes={}), GLD, at)
    assert not isinstance(missing.value, QuoteFault)


# 2 and 3. Each place a fault holds, and what the hold leaves behind.


def test_a_quote_fault_at_the_ask_holds_and_its_hold_pages_once_by_its_firing() -> None:
    made = world()
    changed(made, USO, status="Halted")
    at = early(DAYS[1])
    made.ready(at, PAIR)
    result = made.send_attempt()
    key = key_of(QUOTE_FAULT, at)
    assert result.halt is not None
    reason = result.halt.reason
    assert reason.startswith("nothing is sent: USO's quote cannot be read: its status is 'Halted'")
    held = f"The account is held at {key} until the operator or the owner clears it"
    assert f"{held}, as the hard caps' holding_causes names quote_fault" in reason
    assert listed(made) == [key]
    stored = decode(made.store.blobs[key], HoldBlob)
    assert (stored.account, stored.cause, stored.decision_at) == (ACCOUNT, QUOTE_FAULT, at)
    assert "its status is 'Halted'" in stored.halt.reason
    assert dict(made.view().holds) == {firing_of(key): made.view().holds[firing_of(key)]}
    pages = [a for a in made.alarms.sent if f"the hold {firing_of(key)}" in a]
    assert len(pages) == 1 and "of the cause quote_fault" in pages[0]
    # It pages under its own firing, so a second hold in the same hour pages too, and the
    # owner's draft for shadow lets the operator clear it.
    (alarm,) = [a for a in made.alarms.alarms if a.cause.startswith("execution.held")]
    assert alarm.cause == f"execution.held:{firing_of(key)}:{ACCOUNT}"
    assert alarm.clears is Clears.OPERATOR
    assert made.submits() == []


@pytest.mark.parametrize("live", [False, True], ids=["shadow", "live"])
def test_a_quote_that_ages_between_the_ask_and_an_orders_own_check_holds_only_on_live(
    monkeypatch, live: bool
) -> None:
    """The ask passed, and the gate meets the quote past its age at the order's own check.

    The ruling on #206 of 2026-11-26 holds the account on such a quote on live alone, so
    it takes `quote_aged`, whatever the gate's fault says.
    """
    made = world(LIVE if live else SHADOW_TOP)
    at = early(DAYS[1])
    made.ready(at, {CHAN: {GLD: 3, USO: 0}})
    gate = made.account._shared.gate  # type: ignore[union-attr]
    real, checks = gate.check, []

    def check(*args: object) -> object:
        checks.append(args)
        if len(checks) > 1:
            raise QuoteFault("GLD's quote cannot be read: it is 31 seconds past its maximum age")
        return real(*args)

    monkeypatch.setattr(gate, "check", check)
    result = made.send_attempt()
    assert len(checks) == 2
    assert result.halt is not None and "past its maximum age" in result.halt.reason
    key = key_of(QUOTE_AGED, at)
    if live:
        assert f"The account is held at {key}" in result.halt.reason
        assert listed(made) == [key]
    else:
        said = "leaves quote_aged out, so this halts its decision alone"
        assert said in result.halt.reason
        assert listed(made) == []
    assert made.submits() == []


def test_caps_that_leave_a_cause_out_halt_the_decision_alone_and_store_nothing() -> None:
    made = world(top={"release_needs_blob": False, "holding_causes": []})
    changed(made, USO, status="Halted")
    at = early(DAYS[1])
    made.ready(at, PAIR)
    result = made.send_attempt()
    assert result.halt is not None
    said = "the hard caps' holding_causes leaves quote_fault out, so this halts its decision alone"
    assert said in result.halt.reason
    assert listed(made) == [] and "hold" not in made.kinds()
    assert not [a for a in made.alarms.sent if "the hold " in a]


def aging_at(made: SendWorld, call: int) -> None:
    """Move the clock past an aged last moment at the `call`th check of one, 1 or 2.

    The first is the check before the `sending` entry, and the second the last check
    before the broker call, after the `sending` entry stands.
    """
    path = made.path()
    real, seen = path._before, []

    def before(name, last):
        if last.aged:
            seen.append(name)
            if len(seen) == call:
                made.clock.at = last.at + TICK
        return real(name, last)

    path._before = before  # type: ignore[method-assign]
    made.account.path = lambda *a, **k: path  # type: ignore[method-assign]


@pytest.mark.parametrize("call", [1, 2], ids=["before-sending", "last-checks"])
@pytest.mark.parametrize("live", [False, True], ids=["shadow", "live"])
def test_a_quote_that_ages_before_the_broker_call_holds_only_on_live(live: bool, call: int) -> None:
    """The ruling on #206 of 2026-11-26 holds the account on it on live alone."""
    made = world(LIVE if live else SHADOW_TOP)
    at = early(DAYS[1])
    made.ready(at, {CHAN: {GLD: 3, USO: 0}})
    made.clock.at = at
    aging_at(made, call)
    result = made.send_attempt()
    key = key_of(QUOTE_AGED, at)
    assert result.halt is not None and "reaches its maximum age" in result.halt.reason
    sent = list(made.submits())
    made.snapshot = SendWorld.snapshot.__get__(made)  # type: ignore[method-assign]
    made.account.path = type(made.account).path.__get__(made.account)  # type: ignore[method-assign]
    later = early(DAYS[2])
    made.ready(later, {CHAN: {GLD: 6, USO: 0}})
    nxt = made.send_attempt()
    if live:
        assert f"The account is held at {key} until the owner alone clears it" in result.halt.reason
        assert listed(made) == [key]
        assert nxt.halt is not None and f"account halt stands: {firing_of(key)}" in nxt.halt.reason
        assert made.submits() == sent
    else:
        said = "leaves quote_aged out, so this halts its decision alone"
        assert said in result.halt.reason
        assert listed(made) == []
        assert nxt.halt is None, nxt.halt.reason


@pytest.mark.parametrize("aged", [True, False], ids=["quote-aged", "store-slow"])
def test_on_live_a_deadline_the_quotes_age_set_holds_the_account(aged: bool) -> None:
    """The last checks run out of time: past the quote's last moment, or on the store's patience.

    Only a deadline the quote's age set holds, because a slow store says nothing of the quote.
    """
    made = world(LIVE)
    at = early(DAYS[1])
    made.ready(at, {CHAN: {GLD: 3, USO: 0}})
    made.clock.at = at
    path = made.path()
    real = path._renew

    def renew(tries):
        found = real(tries)
        if aged:
            made.clock.at = at + timedelta(minutes=5)
        made.clock.elapsed += 600
        return found

    path._renew = renew  # type: ignore[method-assign]
    made.account.path = lambda *a, **k: path  # type: ignore[method-assign]
    result = made.send_attempt()
    assert result.halt is not None
    assert "were not all read in one pass by the deadline" in result.halt.reason
    key = key_of(QUOTE_AGED, at)
    if aged:
        assert f"The account is held at {key}" in result.halt.reason
        assert listed(made) == [key]
    else:
        assert "held at" not in result.halt.reason and listed(made) == []


@pytest.mark.parametrize("call", [2, 3], ids=["before-sending", "last-checks"])
def test_on_live_a_last_moment_no_quote_set_holds_nothing(call: int) -> None:
    """A quote that outlasts the session leaves the session's close as the last moment.

    The first check of the moment comes before the gate, the second before the `sending`
    entry, and the third at the last checks before the broker call.
    """
    made = world(LIVE)
    for instrument in (GLD, USO):
        changed(made, instrument, max_age=10**6)
    at = early(DAYS[1])
    made.ready(at, {CHAN: {GLD: 3, USO: 0}})
    made.clock.at = at
    path = made.path()
    real, seen = path._before, []

    def before(name, last):
        seen.append(last)
        if len(seen) == call:
            assert not last.aged
            made.clock.at = last.at + TICK
        return real(name, last)

    path._before = before  # type: ignore[method-assign]
    made.account.path = lambda *a, **k: path  # type: ignore[method-assign]
    result = made.send_attempt()
    assert result.halt is not None and "may go out until" in result.halt.reason
    assert "held" not in result.halt.reason and "quote_aged" not in result.halt.reason
    assert listed(made) == [] and "hold" not in made.kinds()


def crossed_quote() -> str:
    """Data's own reason for a quote whose ask is below its bid, built by its own check."""
    snapshot = gates.quoted({GLD: (3, "2.99")})
    (reason,) = source._quote_halts(snapshot, (GLD,), source.load_sessions())
    return reason


def unstated_quote() -> str:
    """Data's own reason for a quote of unstated price kind, built by its own check."""
    snapshot = gates.quoted({GLD: (3, "3.01")})
    quote = replace(snapshot.quotes[GLD], price_kind="unstated")
    reasons = source._quote_halts(
        replace(snapshot, quotes={GLD: quote}), (GLD,), source.load_sessions()
    )
    return "; ".join(reasons)


def stored_data_halt(made: SendWorld, at: datetime, record: HaltRecord) -> None:
    """Store data's result at `at` again as a halt holding `record`."""
    key = result_key(DEPLOYMENT, made.run, at, "data")
    header = decode(made.store.blobs[key], DecisionResult).header
    made.store.put(key, encode(DecisionResult(header, (), record)))


@pytest.mark.parametrize(
    ("record", "causes"),
    [
        (HaltRecord(unstated_bar()[0], None, (), (), ()), [PRICE_KIND_UNSTATED]),
        (
            HaltRecord("S3 did not store it", None, (), (), (BlobRef("a.json", "a" * 64),)),
            [SNAPSHOT_UNSTORED],
        ),
        (
            HaltRecord("a.json counts and could not be read to judge it", None, (), (), ()),
            [SNAPSHOT_UNSTORED],
        ),
        (
            HaltRecord(unstated_bar()[0], None, (), (), (BlobRef("a.json", "a" * 64),)),
            [SNAPSHOT_UNSTORED, PRICE_KIND_UNSTATED],
        ),
        (HaltRecord(crossed_quote(), None, (), (), ()), [QUOTE_FAULT]),
        # One quote of unstated kind writes both, so it pages twice and takes two clears.
        (HaltRecord(unstated_quote(), None, (), (), ()), [PRICE_KIND_UNSTATED, QUOTE_FAULT]),
        (HaltRecord("GLD is stale", None, (), (), ()), []),
    ],
    ids=["unstated", "unstored", "unconfirmed", "both", "crossed", "unstated-quote", "neither"],
)
def test_recover_holds_on_datas_halt_where_its_cause_holds(
    record: HaltRecord, causes: list[str]
) -> None:
    made = world()
    at = early(DAYS[1])
    made.prepare(at)
    stored_data_halt(made, at, record)
    result = made.recover()
    assert result.halt is not None and result.halt.reason.startswith(
        f"{result_key(DEPLOYMENT, made.run, at, 'data')} holds a halt: {record.reason}"
    )
    keys = [key_of(cause, at) for cause in causes]
    assert listed(made) == sorted(keys)
    for key in keys:
        assert f"The account is held at {key}" in result.halt.reason
    assert sorted(made.view().holds) == sorted(firing_of(k) for k in keys)
    # The halt stays data's, so monitoring, which pages a halt with no cause, does not page twice.
    assert result.halt.cause == made.result_ref("data")


def test_recover_holds_where_the_book_differs() -> None:
    made = world(targets=PAIR)
    at = early(DAYS[1])
    made.faults = Faults(events={1: EditCash(D("0.0001"))})
    made.restart()
    made.prepare(at)
    result = made.recover()
    key = key_of(BOOK_DIFFERS, at)
    assert result.halt is not None and "the book and the broker differ" in result.halt.reason
    assert f"The account is held at {key}" in result.halt.reason
    assert listed(made) == [key]


def test_the_send_stages_comparison_holds_too() -> None:
    made = world(targets=PAIR)
    at = early(DAYS[1])
    made.ready(at, PAIR)
    # A process of its own, whose first call on the simulated account is the send stage's read.
    made.faults = Faults(events={1: EditCash(D("0.0001"))})
    made.restart(sim_writer="d" * 32)
    result = made.send_attempt()
    key = key_of(BOOK_DIFFERS, at)
    assert result.halt is not None and "the book and the broker differ" in result.halt.reason
    assert f"The account is held at {key}" in result.halt.reason
    # The loss read inside its stop proves nothing on a book that differs, so it holds too.
    assert listed(made) == sorted([key, key_of(LOSS_UNREAD, at)])


@pytest.mark.parametrize(
    ("top", "said"),
    [
        (
            {
                "release_needs_blob": False,
                "holding_causes": [*(c for c in CAUSES if c != LOSS_UNREAD)],
            },
            "holding_causes leaves loss_unread out, so this halts its decision alone",
        ),
        ({"release_needs_blob": False}, "as the hard caps' holding_causes is absent or unread"),
    ],
    ids=["left-out", "no-set"],
)
def test_caps_that_leave_loss_unread_out_halt_the_decision_alone(top, said: str) -> None:
    """Caps with no `holding_causes` read as every cause holding, so that case holds."""
    made = world(top, targets=PAIR)
    at = early(DAYS[1])
    made.ready(at, PAIR)
    made.stage_halted(at, RECOVER_STAGE, "recover could not read the broker")
    result = made.send_attempt()
    assert result.halt is not None and said in result.halt.reason
    key = key_of(LOSS_UNREAD, at)
    assert listed(made) == ([] if "leaves" in said else [key])
    assert ("hold" in made.kinds()) is ("leaves" not in said)


def test_a_data_hold_and_an_unread_loss_each_hold() -> None:
    """Recover's hold never says the loss could not be read, so the loss writes its own.

    So one fault costs two clears, and clearing the first leaves the account held.
    """
    made = world(targets=PAIR)
    at = early(DAYS[1])
    made.prepare(at)
    stored_data_halt(made, at, HaltRecord(crossed_quote(), None, (), (), ()))
    assert made.recover().halt is not None
    result = made.send_attempt()
    fault, loss = key_of(QUOTE_FAULT, at), key_of(LOSS_UNREAD, at)
    assert result.halt is not None
    assert f"The account is held at {loss}" in result.halt.reason
    assert listed(made) == sorted([fault, loss])
    stored = decode(made.store.blobs[loss], HoldBlob)
    assert "The day's loss could not be read" in stored.halt.reason
    assert "The day's loss" not in decode(made.store.blobs[fault], HoldBlob).halt.reason
    made._record(ClearEntry(firing_of(fault), None, "the quote was read by hand", BY))
    later = early(DAYS[2])
    made.ready(later, {CHAN: {GLD: 6, USO: -10}})
    sent = list(made.submits())
    refused = made.send_attempt()
    assert refused.halt is not None
    assert f"account halt stands: {firing_of(loss)}.json" in refused.halt.reason
    assert made.submits() == sent


def test_a_hold_s3_does_not_store_is_held_by_the_process_and_halts_its_next_decision() -> None:
    made = world()
    changed(made, USO, status="Halted")
    at = early(DAYS[1])
    made.ready(at, PAIR)
    key = key_of(QUOTE_FAULT, at)
    made.store.refuse(("create", key))
    result = made.send_attempt()
    assert result.halt is not None
    assert f"The account is held at {key}, which S3 did not store" in result.halt.reason
    # Only this process holds it, so a crash would lose it: the halt and its page give the step.
    step = "A process that ends before S3 stores it loses the hold, so pull the account's kill"
    assert step in result.halt.reason
    # #533: the pull goes under its own entry, so a clear of another cause leaves it standing.
    pull = f"`ithildin switch pull --account {ACCOUNT} --name hold-unstored`"
    assert pull in result.halt.reason
    assert any(step in a for a in made.alarms.sent if f"the hold {firing_of(key)}" in a)
    # A second fault of the cause in the decision finds the hold held, and says so again.
    pages = len(made.alarms.sent)
    again = made.account.hold(QUOTE_FAULT, at, "a second fault", lambda: None)
    assert f"held at {key}, which this process holds until S3 stores it" in again
    assert step in again and pull in again and len(made.alarms.sent) == pages
    assert listed(made) == []
    assert key in [ref.key for ref in made.account._shared.storage.unstored()]  # type: ignore[union-attr]
    made.store.refuse()
    made.snapshot = SendWorld.snapshot.__get__(made)  # type: ignore[method-assign]
    later = early(DAYS[2])
    made.store.before = lambda number, op, k: (
        (_ for _ in ()).throw(StoreUnavailable(k, "AccessDenied: x")) if k == key else None
    )
    made.ready(later, PAIR)
    nxt = made.send_attempt()
    assert nxt.halt is not None and f"account halt stands: {firing_of(key)}.json" in nxt.halt.reason
    assert made.submits() == []


def test_a_hold_entry_the_journal_did_not_take_is_journaled_by_the_next_recover(
    monkeypatch,
) -> None:
    made = world()
    changed(made, USO, status="Halted")
    at = early(DAYS[1])
    made.ready(at, PAIR)
    monkeypatch.setattr(holds_module, "_journal", lambda *a: "StoreUnavailable AccessDenied")
    result = made.send_attempt()
    monkeypatch.undo()
    key = key_of(QUOTE_FAULT, at)
    assert result.halt is not None
    said = "Its hold entry was not journaled (StoreUnavailable AccessDenied), and the next recover"
    assert said in result.halt.reason
    assert listed(made) == [key] and "hold" not in made.kinds()
    made.snapshot = SendWorld.snapshot.__get__(made)  # type: ignore[method-assign]
    later = early(DAYS[2])
    made.prepare(later)
    assert made.recover().halt is None
    (entry,) = [r["body"] for r in made.rows() if r["body"]["kind"] == "hold"]
    assert entry["firing"] == firing_of(key)
    assert entry["reason"] == f"recover found {key} with no hold entry in the journal"
    # A second recover journals nothing more.
    made.prepare(later + timedelta(minutes=1))
    assert made.recover().halt is None
    assert made.kinds().count("hold") == 1


def test_a_halts_folder_recover_cannot_list_halts_it_and_pages_the_outage() -> None:
    made = world()
    at = early(DAYS[1])
    made.prepare(at)
    made.store.refuse(("list", account_halts_prefix(ACCOUNT)))
    result = made.recover()
    assert result.halt is not None
    assert "the account's halts could not be listed to journal them" in result.halt.reason
    assert any("could not be listed" in a for a in made.alarms.sent)


def test_a_hold_entry_whose_number_another_writer_took_is_journaled_once(monkeypatch) -> None:
    made = world(LIVE)
    changed(made, USO, status="Halted")
    at = early(DAYS[1])
    made.ready(at, PAIR)
    journal = made.account._shared.journal  # type: ignore[union-attr]
    real, taken = journal.record, []

    def record(view, entry, at):
        if isinstance(entry, HoldEntry) and not taken:
            taken.append(entry)
            raise NumberTaken(ACCOUNT, view.through.seq + 1)
        return real(view, entry, at)

    monkeypatch.setattr(journal, "record", record)
    result = made.send_attempt()
    assert taken and result.halt is not None
    assert "not journaled" not in result.halt.reason
    assert made.kinds().count("hold") == 1
    (alarm,) = [a for a in made.alarms.alarms if a.cause.startswith("execution.held")]
    assert alarm.clears is Clears.OWNER


def test_two_hold_entries_of_one_firing_keep_the_first() -> None:
    made = world()
    firing = "execution-book_differs-20261001T194000Z-1"
    first = made._record(HoldEntry(firing, "one"))
    made._record(HoldEntry(firing, "two"))
    assert dict(made.view().holds) == {firing: first}


# 4. Recover's drill.


def test_recover_drill_a_book_that_differs_refuses_the_next_sessions_order_until_a_clear() -> None:
    made = world(targets=PAIR)
    at = early(DAYS[1])
    made.faults = Faults(events={1: EditCash(D("0.0001"))})
    made.restart()
    made.prepare(at)
    assert made.recover().halt is not None
    key = key_of(BOOK_DIFFERS, at)
    firing = firing_of(key)
    # The broker's cash is put back, so the next session's book agrees and only the hold stands.
    made.faults = Faults(events={1: EditCash(D("-0.0001"))})
    made.restart(sim_writer="d" * 32)
    sent = list(made.submits())
    later = early(DAYS[2])
    made.ready(later, {CHAN: {GLD: 6, USO: -10}})
    refused = made.send_attempt()
    assert refused.halt is not None
    assert f"account halt stands: {firing}.json" in refused.halt.reason
    assert made.submits() == sent
    made._record(ClearEntry(firing, None, "the cash was put back at the broker", BY))
    after_clear = early(DAYS[3])
    made.ready(after_clear, {CHAN: {GLD: 6, USO: -10}})
    traded = made.send_attempt()
    assert traded.halt is None, traded.halt.reason
    assert len(made.submits()) == len(sent) + 2
