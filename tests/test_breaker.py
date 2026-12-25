"""#511: the broker's and the store's breakers, which `execution/breaker.py` builds.

Every figure is made up. Most cases run the real account over the simulated
broker, with the breakers an execution process builds, and open a breaker by
telling it of three failed calls. Faults 12, 15, 17 and 18 of docs/design.md's
`### Faults are expected, and the platform checks itself while it runs` are
held here, each test naming its fault.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta

import pytest
import requests

from ithildinruntime.core import (
    RECOVER_STAGE,
    SEND_STAGE,
    BlobMissing,
    BrokerUnavailable,
    Conflict,
    Halt,
    KeyExists,
    Mode,
    Outage,
    Retry,
    StaleTag,
    StoreUnavailable,
    Waiting,
    account_halt_key,
    firing_of,
    journal_entry_key,
)
from ithildinruntime.core.broker_step import site_step
from ithildinruntime.execution import breaker as module
from ithildinruntime.execution.account import Account
from ithildinruntime.execution.alarms import BREAKER_OPEN, BREAKER_TWICE, HELD
from ithildinruntime.execution.breaker import (
    CANCEL_STEP,
    CAUSES,
    FAILURES,
    HOLD,
    RELEASES,
    Breaker,
    Breakers,
    KeyFailed,
    Refused,
    StoreRefused,
    failed,
)
from ithildinruntime.execution.brokers.alpaca import PastDeadline, Reply
from ithildinruntime.execution.lease import Holder
from ithildinruntime.execution.patience import Patience
from ithildinruntime.journal import BreakerReleaseEntry, ClearEntry, Journal
from ithildinruntime.monitoring import Compared
from ithildinruntime.runtime.entry import owner_step
from tests.support.order_world import SHADOW_TOP, Clock
from tests.support.send_world import SendWorld
from tests.support.sim_world import ACCOUNT, DEPLOYMENT
from tests.test_alpaca import an_error, an_order, body, broker, intent, refused_connect, reset, uuid
from tests.test_kill_switch import CLOSES, DECIDED, FIRST, PAIR, SECOND, pull, switch

BY = "arn:aws:sts::000000000000:assumed-role/owner/made-up"
# A later decision of the same session.
LATER = DECIDED + timedelta(minutes=5)
LIVE_TOP = {"release_needs_blob": True, "holding_causes": list(SHADOW_TOP["holding_causes"])}  # type: ignore[call-overload]


def breakered(
    made: SendWorld,
    decisions: tuple[datetime, ...] = (DECIDED, LATER),
    owner_step: str = "the broker's site",
    cancel_step: str = "cancel at the broker's site",
) -> Breakers:
    """Give `made` an account as an execution process builds it, with its breakers."""
    built = Breakers(
        made.clock,  # type: ignore[arg-type]
        account=ACCOUNT,
        deployment=DEPLOYMENT,
        run=made.run,
        decisions=decisions,
        alarm=made.alarms.alarm,
        owner_step=owner_step,
        cancel_step=cancel_step,
    )
    made.account = Account(
        store=made.store,  # type: ignore[arg-type]
        storage=made.storage(),
        account=ACCOUNT,
        writer=next(made.writers, "d" * 32),
        gate=made.keeper,  # type: ignore[arg-type]
        clock=made.clock,  # type: ignore[arg-type]
        alerts=made.alarms,
        retry=made.retry,
        pause=made.clock.wait,
        measured=False,
        mode=made.mode,
        breakers=built,
    )
    return built


def opened(one: Breaker) -> None:
    for n in range(FAILURES):
        one.record(f"made-up failure {n + 1}")
    assert one.open


def prepared(top: dict | None = None) -> tuple[SendWorld, Breakers]:
    """A world ready for recover at DECIDED, under shadow's caps unless `top` says other."""
    made = SendWorld(CLOSES, caps_top=SHADOW_TOP if top is None else top)
    made.prepare(DECIDED)
    return made, breakered(made)


def check(made: SendWorld, probes: list[str] | None = None, at: datetime = DECIDED) -> None:
    """The account's check at `at`, as recover makes it, with a probe that answers."""
    made.account.breakers(
        at,
        lambda: probes.append("account") if probes is not None else None,
        lambda: None,
        hold=True,
    )


def releases(made: SendWorld) -> list[BreakerReleaseEntry]:
    return [e for _, e in sorted(made.view().breaker_releases.items())]


def pages(made: SendWorld, kind) -> list[str]:
    return [a.reason for a in made.alarms.alarms if a.row == kind.row]


def held_at(at: datetime, cause: str = CAUSES["broker"]) -> str:
    """The firing of the breaker's hold at the decision `at`."""
    firing = firing_of(account_halt_key(ACCOUNT, "execution", cause, at, 1), ACCOUNT)
    assert firing is not None
    return firing


def clear_hold(made: SendWorld, cause: str = CAUSES["broker"], at: datetime = DECIDED) -> int:
    """A person's `ithildin halt clear` of the breaker's hold at `at`: its entry's number."""
    firing = held_at(at, cause)
    assert firing in made.view().holds, sorted(made.view().holds)
    return made._record(ClearEntry(firing, None, "the broker answers again", BY))


# Counting


def test_the_owners_numbers_are_three_failures_a_60_second_hold_and_two_releases() -> None:
    assert (FAILURES, HOLD, RELEASES) == (3, 60.0, 2)
    made, built = prepared()
    opened(built.broker)
    made.clock.wait(59)
    assert not built.broker.due()
    made.clock.wait(1)
    assert built.broker.due()
    # A failed probe holds it again for the whole 60 seconds from the probe.
    with pytest.raises(Refused):
        made.account.breakers(DECIDED, broken_probe, lambda: None, hold=True)
    made.clock.wait(59)
    assert not built.broker.due()
    made.clock.wait(1)
    assert built.broker.due()


def test_three_failures_in_a_row_open_a_breaker_and_an_answer_between_starts_again() -> None:
    made, built = prepared()
    one = built.broker
    one.record("a")
    one.record("b")
    one.record(None)
    one.record("c")
    one.record("d")
    assert not one.open and pages(made, BREAKER_OPEN) == []
    one.record("e")
    assert one.open and one.failures() == "c; d; e"
    (page,) = pages(made, BREAKER_OPEN)
    assert "the broker breaker is open" in page and "last with c; d; e" in page
    assert page.endswith("The owner's step: the broker's site")
    # A call that passes while it is open closes nothing, pages nothing more and leaves its hold
    # where it started: cancels call through an open breaker all through an outage.
    made.clock.wait(HOLD / 2)
    one.record(None)
    for word in ("f", "g", "h"):
        one.record(word)
    assert one.open and len(pages(made, BREAKER_OPEN)) == 1 and one.failures() == "c; d; e"
    assert not one.due()
    made.clock.wait(HOLD / 2)
    assert one.due()


def test_opened_at_is_the_first_opening_since_the_last_release_and_a_failed_probe_keeps_it() -> (
    None
):
    made, built = prepared()
    made.clock.at = DECIDED - timedelta(minutes=5)
    opened(built.broker)
    first = built.broker.opened_at
    assert first == DECIDED - timedelta(minutes=5)
    made.clock.at = DECIDED
    with pytest.raises(Refused) as before:
        made.account.breakers(DECIDED, broken_probe, lambda: None, hold=True)
    made.clock.wait(HOLD)
    with pytest.raises(Refused) as after:
        made.account.breakers(DECIDED, broken_probe, lambda: None, hold=True)
    # A failed probe leaves the refusal's words as they were, so monitoring pages it once.
    assert after.value.reason == before.value.reason
    assert built.broker.opened_at == first
    made.clock.wait(HOLD)
    check(made)
    (released,) = releases(made)
    assert released.opened_at == first and released.count == 1 and released.clear is None
    assert built.broker.opened_at is None and not built.broker.open


def broken_probe() -> None:
    raise BrokerUnavailable("account", PastDeadline())


@pytest.mark.parametrize(
    ("error", "counted"),
    [
        (KeyFailed("the broker key cannot be read: AccessDeniedException"), True),
        (BrokerUnavailable("account", PastDeadline()), True),
        (BrokerUnavailable("submit", StoreUnavailable("k", "made up")), True),
        (BrokerUnavailable("account", requests.exceptions.ReadTimeout()), True),
        (BrokerUnavailable("submit", Conflict("k", "made up")), False),
        (BrokerUnavailable("submit", KeyExists("k", "made up")), False),
        (BrokerUnavailable("submit", StaleTag("k", "made up")), False),
        (BrokerUnavailable("submit", BlobMissing("k", "made up")), False),
        (BrokerUnavailable("contended_log", StoreUnavailable("k", "made up")), False),
        (Halt("any other halt"), False),
        (ValueError("no answer about the service"), False),
    ],
    ids=lambda v: type(v).__name__ if not isinstance(v, bool) else str(v),
)
def test_which_raised_errors_count(error: BaseException, counted: bool) -> None:
    assert (failed(error) is not None) is counted


def _alpaca(call: str, *answers):
    made, _ = broker(*answers)
    built = Breakers(
        Clock(DECIDED),  # type: ignore[arg-type]
        account=ACCOUNT,
        deployment=DEPLOYMENT,
        run="2026-11-02",
        decisions=(),
        alarm=lambda alarm: None,
        owner_step="the broker's site",
        cancel_step="cancel at the broker's site",
    )
    counted = built.counted(lambda at: made)(DECIDED)  # type: ignore[arg-type]
    calls = {
        "submit": lambda: counted.submit(intent()),
        "cancel": lambda: counted.cancel(uuid(7)),
        "lookup": lambda: counted.lookup(uuid(7)),
        "account": counted.account,
        "clock": counted.clock,
    }
    try:
        calls[call]()
    except BrokerUnavailable:
        pass
    return built.broker.failures() != ""


# Item 6.2's contract: each answer of each Alpaca call, counted or not. A refusal of the request
# never counts. A 429, a 5xx, no answer and an answer that cannot be read do.
ALPACA = [
    ("submit", Reply(200, body({})), True),
    ("submit", Reply(200, b"not json"), True),
    ("submit", Reply(400, body(an_error(40010000, "made up"))), False),
    ("submit", Reply(401, body(an_error(40110000, "request is not authorized"))), False),
    ("submit", Reply(403, body(an_error(40310000, "insufficient buying power"))), False),
    ("submit", Reply(422, body(an_error(42210000, "qty must be > 0"))), False),
    ("submit", Reply(409, body(an_error(40910000, "duplicate order"))), False),
    ("submit", Reply(302, b""), False),
    ("submit", Reply(404, b""), False),
    ("submit", Reply(429, body(an_error(42900000, "rate limit"))), True),
    ("submit", Reply(500, b""), True),
    ("submit", Reply(504, b""), True),
    ("submit", requests.exceptions.ConnectTimeout(), True),
    ("submit", refused_connect(), True),
    ("submit", requests.exceptions.ReadTimeout(), True),
    ("submit", PastDeadline(), True),
    ("cancel", Reply(204, b""), False),
    ("cancel", Reply(404, body(an_error(40410000, "order not found"))), False),
    ("cancel", Reply(422, body(an_error(42210000, "order is not cancelable"))), False),
    ("cancel", Reply(401, body(an_error(40110000, "request is not authorized"))), False),
    ("cancel", Reply(429, b""), True),
    ("cancel", Reply(500, b""), True),
    ("cancel", Reply(200, b"not json"), True),
    ("cancel", reset(), True),
    ("cancel", refused_connect(), True),
    ("lookup", Reply(404, b""), False),
    ("lookup", Reply(401, b""), False),
    ("lookup", Reply(429, b""), True),
    ("lookup", Reply(503, b""), True),
    ("lookup", Reply(200, b"not json"), True),
    ("account", Reply(401, b""), False),
    ("account", Reply(403, b""), False),
    ("account", Reply(302, b""), False),
    ("account", Reply(429, b""), True),
    ("account", Reply(502, b""), True),
    ("account", Reply(200, b"not json"), True),
    ("account", requests.exceptions.ReadTimeout(), True),
    ("account", PastDeadline(), True),
    # A read of the clock the broker did not answer counts, and one it answered does not, however
    # far its time is from the platform's, since a skewed clock says nothing of whether it answers.
    ("clock", Reply(429, b""), True),
    ("clock", Reply(503, b""), True),
    ("clock", Reply(200, body({"is_open": True})), True),
    ("clock", requests.exceptions.ReadTimeout(), True),
    ("clock", Reply(200, body({"timestamp": "2030-01-02T15:40:00-05:00", "is_open": True})), False),
]


@pytest.mark.parametrize(
    ("call", "answer", "counted"),
    ALPACA,
    ids=[
        f"{c}-{a.status if isinstance(a, Reply) else type(a).__name__}-{n}"
        for n, (c, a, _) in enumerate(ALPACA)
    ],
)
def test_each_answer_of_each_alpaca_call_counts_or_not(call: str, answer, counted: bool) -> None:
    assert _alpaca(call, answer) is counted


def test_an_alpaca_answer_after_a_failure_starts_the_count_again() -> None:
    made, _ = broker(Reply(500, b""), Reply(200, body({})), Reply(204, b""))
    one = Breaker("broker", Clock(DECIDED), lambda b: None)  # type: ignore[arg-type]
    counted = module._CountedBroker(made, one)  # type: ignore[arg-type]
    counted.cancel(uuid(7))
    assert one.failures() != ""
    with pytest.raises(BrokerUnavailable):
        counted.account()
    counted.cancel(uuid(7))
    assert one.failures() == ""


def test_an_open_breakers_broker_still_sends_each_submit_and_cancel_it_is_handed() -> None:
    """The breaker counts calls and refuses none. What stops new orders is the check before."""
    made, sent = broker(
        Reply(200, body(an_order(client=intent().client_order_id))), Reply(204, b"")
    )
    one = Breaker("broker", Clock(DECIDED), lambda b: None)  # type: ignore[arg-type]
    for n in range(FAILURES):
        one.record(f"made up {n}")
    assert one.open
    counted = module._CountedBroker(made, one)  # type: ignore[arg-type]
    counted.submit(intent())
    counted.cancel(uuid(7))
    assert [a["method"] for a in sent.asked] == ["POST", "DELETE"]


def test_a_store_call_counts_once_where_its_retries_give_up_and_a_conflict_counts_nowhere() -> None:
    clock = Clock(DECIDED)
    counted: list[str | None] = []
    patience = Patience(clock, Retry(timedelta(seconds=10), 1.0, 4.0), clock.wait, counted.append)  # type: ignore[arg-type]

    def down() -> None:
        raise StoreUnavailable("k", "AccessDenied: made up")

    with pytest.raises(StoreUnavailable):
        patience.tries(lambda: None)(down)
    # Several tries, one count.
    assert len(clock.waits) > 1 and counted == [
        "a call of the store gave up on StoreUnavailable AccessDenied"
    ]

    def raced() -> None:
        raise Conflict("k", "ConditionalRequestConflict: made up")

    with pytest.raises(Conflict):
        patience.tries(lambda: None)(raced)
    with pytest.raises(KeyExists):
        patience.tries(lambda: None)(lambda: (_ for _ in ()).throw(KeyExists("k", "made up")))
    assert len(counted) == 1
    assert patience.once(lambda: None)(lambda: 7) == 7
    assert counted[-1] is None


def test_the_storages_own_retries_count_once_and_a_conflict_counts_nowhere() -> None:
    made = SendWorld(CLOSES)
    storage = made.storage()
    counted: list[str | None] = []
    storage.count_by(counted.append)
    made.store.refuse(("get", "runs/"))
    with pytest.raises(Halt):
        storage.find_blob("runs/made-up/blob.json")
    assert len(counted) == 1 and counted[0] == "S3 gave up on runs/made-up/blob.json"
    assert len(made.clock.waits) > 1

    def raced(number: int, op: str, key: str) -> None:
        if key.startswith("runs/"):
            raise Conflict(key, "ConditionalRequestConflict: made up")

    made.store.before = raced
    with pytest.raises(Halt):
        storage.find_blob("runs/made-up/blob.json")
    assert len(counted) == 1
    made.store.before = lambda number, op, key: None
    assert storage.find_blob("runs/made-up/blob.json") is None
    assert counted[-1] is None


# Item 13 and fault 17: the store down


@pytest.mark.parametrize("mode", [Mode.SHADOW, Mode.PAPER])
def test_a_store_outage_opens_both_breakers_and_the_page_gives_the_modes_own_step(
    mode: Mode,
) -> None:
    """A store outage opens both, and each page gives the owner's step for the mode."""
    made = SendWorld(CLOSES, caps_top=SHADOW_TOP)
    made.prepare(DECIDED)
    built = breakered(made, owner_step=owner_step(mode), cancel_step=site_step(mode, CANCEL_STEP))
    brokers = built.counted(lambda at: made.broker())
    made.store.refuse(("*", ""))
    for _ in range(FAILURES):
        with pytest.raises((Halt, StoreUnavailable)):
            made.account.view(lambda: None)
        with pytest.raises(BrokerUnavailable):
            brokers(DECIDED).account()  # type: ignore[operator]
    assert built.store.open and built.broker.open
    alarms = [a for a in made.alarms.alarms if a.row == BREAKER_OPEN.row]
    # Each breaker pages under its own cause, so a pager holds neither as the other's repeat.
    assert len(alarms) == 2 and len({a.cause for a in alarms}) == 2
    (said,) = [a.reason for a in alarms if "the store breaker is open" in a.reason]
    (other,) = [a.reason for a in alarms if "the broker breaker is open" in a.reason]
    assert "no cancel can be journaled, so none is sent" in said
    # A pull is a write to the store, so the store's page says it waits, and the broker's not.
    assert "a pull of the kill switch waits until the store answers" in said
    assert "the kill switch still call it" in other and "pull" not in other
    for page in (said, other):
        assert page.endswith(f"The owner's step: {owner_step(mode)}")


@pytest.mark.parametrize("mode", [Mode.SHADOW, Mode.PAPER])
def test_fault_17_a_refusal_with_the_store_down_holds_in_process_and_gives_the_modes_step(
    mode: Mode,
) -> None:
    made = SendWorld(CLOSES, caps_top=SHADOW_TOP)
    made.prepare(DECIDED)
    cancel = site_step(mode, CANCEL_STEP)
    built = breakered(made, owner_step=owner_step(mode), cancel_step=cancel)
    opened(built.store)
    made.store.refuse(("*", ""))
    with pytest.raises(StoreRefused) as refused:
        check(made)
    assert isinstance(refused.value, Outage)
    reason = refused.value.reason
    # Its releases cannot be read, which counts as past the count, so the account is held.
    assert "cannot be read, which counts as past its count of 2" in reason
    assert "the account is held until a person clears it" in reason
    assert built.store.held
    # Shadow's cancel step is the no-site words the store's own error gives, so it is not said
    # twice.
    then = "" if mode is Mode.SHADOW else f": {cancel}"
    step = (
        f"While the store is down no cancel can be journaled, so none is sent{then}. Once "
        "`ithildin status` can read the store again, before execution's next decision, pull the "
        f"account's kill switch with `ithildin switch pull --account {ACCOUNT} --name "
        "hold-unstored`, and clear that entry once `ithildin status` shows the hold stored"
    )
    # Only the page of the hold S3 did not store gives the step, once, beside the store's own
    # owner step, and never to pull at once, which the store that is down would refuse.
    assert "hold-unstored" not in reason
    (page,) = pages(made, HELD)
    assert page.count(step) == 1 and page.count("The owner's step:") == 1
    # The breaker's step adds no shadow no-site words, which the store's own error gives.
    assert page.count(cancel) == (0 if mode is Mode.SHADOW else 1)
    assert "at once" not in page


def test_one_store_error_at_a_broker_refusal_below_the_count_holds_nothing() -> None:
    """The broker's refusal reads its releases with the retries every journal read gets."""
    made, built = prepared()
    opened(built.broker)
    failed: list[str] = []

    def before(number: int, op: str, key: str) -> None:
        if key.startswith("journal/") and not failed:
            failed.append(key)
            raise StoreUnavailable(key, "SlowDown: the store's own text")

    made.store.before = before
    with pytest.raises(Refused) as refused:
        check(made)
    assert failed
    assert "cannot be read" not in refused.value.reason
    assert made.view().holds == {} and not built.broker.held


# Fault 18: the count of releases


def test_fault_18_releases_one_below_the_count_at_it_and_one_above() -> None:
    made, built = prepared()
    probes: list[str] = []
    # One below the count: the first opening, refused with no hold and released once due.
    for count in range(1, RELEASES + 1):
        opened(built.broker)
        with pytest.raises(Refused) as refused:
            check(made, probes)
        assert probes == [] or len(probes) == count - 1
        used = f"It has used {count - 1} of the session's {RELEASES} releases"
        assert used in refused.value.reason
        if count == RELEASES:
            assert refused.value.reason.endswith(", and its next opening holds the account")
            assert "only where the caps hold it" not in refused.value.reason
        else:
            assert "its next opening holds the account only where the caps hold it" in (
                refused.value.reason
            )
        assert not built.broker.held and made.view().holds == {}
        made.clock.wait(HOLD)
        check(made, probes)
        assert [e.count for e in releases(made)] == list(range(1, count + 1))
        assert releases(made)[-1].clear is None
    # At the count: the next opening holds the account and waits for a person.
    opened(built.broker)
    with pytest.raises(Refused) as refused:
        check(made, probes)
    assert "the account is held until a person clears it" in refused.value.reason
    assert built.broker.held and len(made.view().holds) == 1
    made.clock.wait(HOLD)
    with pytest.raises(Refused, match="waits for `ithildin halt clear`"):
        check(made, probes)
    assert len(releases(made)) == RELEASES
    # One clear allows one more release, which names it.
    cleared = clear_hold(made)
    made.clock.wait(HOLD)
    check(made, probes)
    above = releases(made)[-1]
    assert above.count == RELEASES + 1 and above.clear == cleared
    # One above: any later opening in the session holds at once, at its own decision, and the
    # used clear allows no release.
    opened(built.broker)
    with pytest.raises(Refused, match="held until a person clears it"):
        check(made, probes, LATER)
    assert held_at(LATER) in made.view().holds
    made.clock.wait(HOLD)
    with pytest.raises(Refused, match="waits for `ithildin halt clear`"):
        check(made, probes, LATER)
    assert len(releases(made)) == RELEASES + 1
    # The probe is a read of the broker's cash, never an order.
    assert set(probes) == {"account"}


def test_an_opening_past_the_count_whose_probe_is_due_at_its_first_check_waits_for_a_clear() -> (
    None
):
    """A breaker can open on a cancel's call long before a decision meets it."""
    made, built = prepared()
    for count in range(1, RELEASES + 1):
        made._record(release(made, count))
    opened(built.broker)
    made.clock.wait(HOLD)
    with pytest.raises(Refused, match="waits for `ithildin halt clear`") as refused:
        check(made)
    assert "the account is held until a person clears it" in refused.value.reason
    assert held_at(DECIDED) in made.view().holds
    assert len(releases(made)) == RELEASES and built.broker.open


def test_fault_18_on_live_the_first_opening_holds_and_waits_for_the_owner() -> None:
    made, built = prepared(LIVE_TOP)
    opened(built.broker)
    with pytest.raises(Refused) as refused:
        check(made)
    assert "It has used 0 releases this session" in refused.value.reason
    assert "the account is held until a person clears it" in refused.value.reason
    assert built.broker.held and len(made.view().holds) == 1
    # The hold stores the reason as it reads once held.
    key = account_halt_key(ACCOUNT, "execution", CAUSES["broker"], DECIDED, 1)
    stored = made.store.blobs[key].decode()
    assert "the account is held until a person clears it" in stored
    assert "its next opening holds" not in stored
    # Live has no release, so the stored hold gives no count of releases left.
    assert "of the session's" not in stored
    made.clock.wait(HOLD)
    with pytest.raises(Refused, match="waits for `ithildin halt clear`"):
        check(made)
    assert releases(made) == []
    cleared = clear_hold(made)
    made.clock.wait(HOLD)
    check(made)
    (only,) = releases(made)
    assert only.count == 1 and only.clear == cleared


@pytest.mark.parametrize("name", ["broker", "store"])
def test_fault_18_on_live_an_opening_whose_hold_passed_before_any_check_releases_nothing(
    name: str,
) -> None:
    """An opening no decision met before its hold passed, say on a sync pass's or a cancel's
    calls, stays open on live until a decision holds the account and a person clears the hold."""
    made, built = prepared(LIVE_TOP)
    breaker = getattr(built, name)
    opened(breaker)
    made.clock.wait(HOLD)
    with pytest.raises(Refused, match="the caps hold the account at the first decision it refuses"):
        made.account.breakers(DECIDED, lambda: None, lambda: None, hold=False)
    assert releases(made) == [] and made.view().holds == {} and breaker.open
    with pytest.raises(Refused, match="the account is held until a person clears it"):
        check(made)
    assert releases(made) == [] and breaker.held
    assert set(made.view().holds) == {held_at(DECIDED, CAUSES[name])}
    made.clock.wait(HOLD)
    with pytest.raises(Refused, match="waits for `ithildin halt clear`"):
        check(made)
    assert releases(made) == []


def test_a_sync_pass_holds_nothing_where_a_decision_would() -> None:
    made, built = prepared()
    opened(built.broker)
    for _ in range(RELEASES):
        built.broker.close()
        made._record(release(made, len(releases(made)) + 1))
        opened(built.broker)
    with pytest.raises(Refused):
        made.account.breakers(DECIDED, lambda: None, lambda: None, hold=False)
    assert made.view().holds == {} and not built.broker.held


def release(made: SendWorld, count: int, clear: int | None = None, breaker: str = "broker"):
    return BreakerReleaseEntry(breaker, DEPLOYMENT, made.run, count, DECIDED, clear, "made up")


# Two instances and a restart


def test_two_instances_and_a_restart_cannot_release_past_the_count() -> None:
    made, first = prepared()
    first_account = made.account
    second = breakered(made)
    second_account = made.account
    for built, account in ((first, first_account), (second, second_account)):
        made.account = account
        opened(built.broker)
        made.clock.wait(HOLD)
        check(made)
    assert [e.count for e in releases(made)] == [1, 2]
    # A restart forgets its failures and reads the count from the journal.
    third = breakered(made)
    opened(third.broker)
    with pytest.raises(Refused, match="held until a person clears it"):
        check(made)
    made.clock.wait(HOLD)
    with pytest.raises(Refused, match="waits for `ithildin halt clear`"):
        check(made)
    assert len(releases(made)) == RELEASES


def test_a_number_another_writer_takes_is_viewed_and_decided_again() -> None:
    made, built = prepared()
    other = Journal(made.store, ACCOUNT, "9" * 32)
    taken: list[int] = []
    real = Journal.record

    def raced(journal, view, record, at):
        if isinstance(record, BreakerReleaseEntry) and journal is not other and not taken:
            # Another instance releases on the same view, so this one's number is taken.
            ack, _ = real(other, other.view(), release(made, record.count), at)
            taken.append(ack.seq)
        return real(journal, view, record, at)

    opened(built.broker)
    made.clock.wait(HOLD)
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(Journal, "record", raced)
        check(made)
    assert [e.count for e in releases(made)] == [1, 2]
    assert taken


def test_a_retry_after_a_lost_answer_recognises_its_own_entry() -> None:
    made, built = prepared()
    lost: list[int] = []
    real = Journal.record

    def landed_then_lost(journal, view, record, at):
        answer = real(journal, view, record, at)
        if isinstance(record, BreakerReleaseEntry) and not lost:
            lost.append(record.count)
            raise Halt("the store's answer was lost")
        return answer

    opened(built.broker)
    made.clock.wait(HOLD)
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(Journal, "record", landed_then_lost)
        with pytest.raises(Refused, match="its release was not stored"):
            check(made)
    assert built.broker.open and built.broker.pending is not None
    assert built.broker.pending.count == 1
    made.clock.wait(HOLD)
    check(made)
    # The retry found its own entry and wrote no second one.
    assert [e.count for e in releases(made)] == [1] and not built.broker.open


def test_a_failed_record_is_not_taken_for_another_instances_entry_of_its_count() -> None:
    """A release whose record failed before landing closes only on its own entry, so another
    instance's release under the same count leaves it past the count, waiting for a clear."""
    made, built = prepared()
    first = made.account
    other = breakered(made)
    second = made.account
    made._record(release(made, 1))
    made.account = first
    failed: list[int] = []
    real = Journal.record

    def refused_once(journal, view, record, at):
        if isinstance(record, BreakerReleaseEntry) and not failed:
            failed.append(record.count)
            raise Halt("the store refused the write")
        return real(journal, view, record, at)

    opened(built.broker)
    made.clock.wait(HOLD)
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(Journal, "record", refused_once)
        with pytest.raises(Refused, match="its release was not stored"):
            check(made)
    assert failed == [2] and [e.count for e in releases(made)] == [1]
    made.account = second
    opened(other.broker)
    made.clock.wait(HOLD)
    check(made)
    made.account = first
    made.clock.wait(HOLD)
    with pytest.raises(Refused, match="waits for `ithildin halt clear`"):
        check(made)
    assert built.broker.open and [e.count for e in releases(made)] == [1, 2]


def test_two_callers_in_one_process_make_one_probe_and_one_release() -> None:
    """A sync pass and the send stage that meet one due breaker together probe it once."""
    made, built = prepared()
    opened(built.broker)
    made.clock.wait(HOLD)
    probes: list[int] = []
    errors: list[BaseException] = []

    def probe() -> None:
        probes.append(1)
        time.sleep(0.05)

    def run() -> None:
        try:
            made.account.breakers(DECIDED, probe, lambda: None, hold=False)
        except BaseException as error:
            errors.append(error)

    callers = [threading.Thread(target=run) for _ in range(2)]
    for caller in callers:
        caller.start()
    for caller in callers:
        caller.join(10)
        assert not caller.is_alive()
    assert errors == [] and probes == [1]
    assert [e.count for e in releases(made)] == [1] and not built.broker.open


def test_releases_of_an_earlier_session_neither_count_nor_page_in_this_one() -> None:
    made, built = prepared()
    earlier = BreakerReleaseEntry("broker", DEPLOYMENT, "2026-10-01", 1, DECIDED, None, "made up")
    # Two releases of one key in an earlier run, which paged in that run.
    made._record(earlier)
    made._record(earlier)
    made._record(BreakerReleaseEntry("broker", DEPLOYMENT, "2026-10-01", 2, DECIDED, None, "x"))
    opened(built.broker)
    made.clock.wait(HOLD)
    check(made)
    *_, latest = releases(made)
    assert (latest.run, latest.count, latest.clear) == (made.run, 1, None)
    assert pages(made, BREAKER_TWICE) == []


def test_a_second_entry_of_one_key_counts_and_pages_once() -> None:
    made, built = prepared()
    made._record(release(made, 1))
    made._record(release(made, 1))
    opened(built.broker)
    with pytest.raises(Refused, match="It has used 2 releases this session"):
        check(made)
    made.clock.wait(HOLD)
    with pytest.raises(Refused, match="waits for `ithildin halt clear`"):
        check(made)
    made.clock.wait(HOLD)
    with pytest.raises(Refused):
        check(made)
    (page,) = pages(made, BREAKER_TWICE)
    assert "under the count 1" in page


def test_a_release_past_the_count_that_names_no_clear_halts_the_count() -> None:
    made, built = prepared()
    for count in range(1, RELEASES + 2):
        made._record(release(made, count))
    opened(built.broker)
    made.clock.wait(HOLD)
    with pytest.raises(Halt, match="past the session's 2 releases and names no clear"):
        check(made)


def test_a_release_naming_a_clear_another_release_used_halts_the_count() -> None:
    made, built = prepared()
    opened(built.broker)
    for _ in range(RELEASES):
        made._record(release(made, len(releases(made)) + 1))
    with pytest.raises(Refused):
        check(made)
    cleared = clear_hold(made)
    made._record(release(made, RELEASES + 1, cleared))
    made._record(release(made, RELEASES + 2, cleared))
    made.clock.wait(HOLD)
    with pytest.raises(Halt, match=f"names the clear {cleared}, which an earlier release named"):
        check(made)


def test_a_release_naming_an_entry_that_is_no_earlier_clear_halts_the_count() -> None:
    made, built = prepared()
    for count in range(1, RELEASES + 1):
        made._record(release(made, count))
    # Entry 1 is the account's opening, no person's clear.
    made._record(release(made, RELEASES + 1, 1))
    opened(built.broker)
    made.clock.wait(HOLD)
    with pytest.raises(Halt, match="names entry 1, which is no earlier clear"):
        check(made)


def test_a_clear_of_another_cause_allows_no_release() -> None:
    made, built = prepared(LIVE_TOP)
    opened(built.broker)
    with pytest.raises(Refused):
        check(made)
    made._record(ClearEntry("execution-other_cause-20261103T205000Z-1", None, "made up", BY))
    made.clock.wait(HOLD)
    with pytest.raises(Refused, match="waits for `ithildin halt clear`"):
        check(made)


def test_a_release_whose_record_fails_leaves_the_breaker_open() -> None:
    made, built = prepared()
    opened(built.broker)
    made.clock.wait(HOLD)
    made.store.refuse(("create", journal_entry_key(ACCOUNT, 1).rpartition("/")[0]))
    with pytest.raises(Refused, match="its release was not stored"):
        check(made)
    assert built.broker.open and releases(made) == []


# The stages


def test_recover_refused_stores_a_halt_naming_the_breaker_and_calls_no_broker() -> None:
    made, built = prepared()
    calls: list[datetime] = []
    opened(built.broker)
    brokers = built.counted(lambda at: calls.append(at) or made.broker())  # type: ignore[func-returns-value]
    result = made.attempt(made.stage(brokers=brokers))  # type: ignore[arg-type]
    assert result.halt is not None
    assert "the broker breaker is open" in result.halt.reason
    assert calls == []
    # A refusal named again at the next decision reads the same, apart from its times and numbers.
    again = made.attempt(made.stage(brokers=brokers))  # type: ignore[arg-type]
    assert again.halt is not None and again.halt.reason == result.halt.reason


def test_recover_probes_once_due_and_goes_on_once_released() -> None:
    made, built = prepared()
    opened(built.broker)
    made.clock.wait(HOLD)
    result = made.attempt(made.stage())
    assert result.halt is None, result.halt.reason
    assert [e.count for e in releases(made)] == [1]


@pytest.mark.parametrize("stage", ["recover", "send"])
def test_on_live_recover_and_the_send_stage_hold_the_account_at_a_refusal(stage: str) -> None:
    made = SendWorld(CLOSES, caps_top=LIVE_TOP)
    if stage == "recover":
        made.prepare(DECIDED)
    else:
        made.ready(DECIDED, PAIR)
    built = breakered(made)
    opened(built.broker)
    result = made.attempt(made.stage()) if stage == "recover" else made.send_attempt()
    assert result.halt is not None and "the broker breaker is open" in result.halt.reason
    assert built.broker.held
    assert held_at(DECIDED) in made.view().holds


def failing_reads(made: SendWorld, reads: list[str]):
    """Brokers whose read of the account fails, each read kept in `reads`."""

    def build(at):
        sim = made.broker()

        def account():
            reads.append("account")
            raise BrokerUnavailable("account", PastDeadline())

        sim.account = account  # type: ignore[method-assign]
        return sim

    return build


@pytest.mark.parametrize("stage", ["recover", "send"])
def test_each_stage_probes_with_a_read_of_the_broker(stage: str) -> None:
    """A probe that reads nothing would release a breaker whose broker still fails."""
    made = SendWorld(CLOSES, caps_top=SHADOW_TOP)
    if stage == "recover":
        made.prepare(DECIDED)
    else:
        made.ready(DECIDED, PAIR)
    built = breakered(made)
    opened(built.broker)
    made.clock.wait(HOLD)
    reads: list[str] = []
    brokers = built.counted(failing_reads(made, reads))
    result = (
        made.attempt(made.stage(brokers=brokers))  # type: ignore[arg-type]
        if stage == "recover"
        else made.send_attempt(made.sender(brokers=brokers))  # type: ignore[arg-type]
    )
    assert result.halt is not None and "the broker breaker is open" in result.halt.reason
    assert reads == ["account"] and releases(made) == [] and built.broker.open


def test_the_store_breakers_probe_reads_the_store_and_not_the_broker() -> None:
    made, built = prepared()
    opened(built.store)
    made.clock.wait(HOLD)
    made.account.breakers(DECIDED, broken_probe, lambda: None, hold=True)
    assert not built.store.open
    (released,) = releases(made)
    assert released.breaker == "store"


def test_the_replay_reads_a_refused_decision_as_it_reads_an_outage(tmp_path) -> None:
    from tests.test_monitoring import World
    from tests.test_replay_comparison import INPUTS, Day

    made, built = prepared()
    opened(built.broker)
    refused = made.attempt(made.stage())
    assert refused.halt is not None
    world = World(tmp_path)
    day = Day(world)
    for each in INPUTS:
        day.store(each, day.last, refused.halt.reason if each == RECOVER_STAGE else None)
    day.store(SEND_STAGE, day.last, f"{RECOVER_STAGE} halted: {refused.halt.reason}")
    day.compare(day.last)
    (only,) = day.written(day.last).decisions
    assert only.end is Compared.MATCHED and f"{RECOVER_STAGE} stored a halt" in only.why
    assert world.channel.alarms == []


def test_the_send_stage_meets_the_breaker_only_once_its_claim_is_its_own() -> None:
    made = SendWorld(CLOSES, caps_top=SHADOW_TOP)
    made.ready(DECIDED, PAIR)
    built = breakered(made)
    opened(built.broker)
    result = made.send_attempt()
    assert result.halt is not None and "the broker breaker is open" in result.halt.reason
    assert "sending" not in made.kinds(made.before)
    # Another call's claim stands, so the refusal is not stored in place of that call's send.
    made.claimed_by(None, token="live")
    other = made.send_attempt()
    assert other.halt is not None and "breaker" not in other.halt.reason


@pytest.mark.parametrize("which", ["broker", "store"])
@pytest.mark.parametrize("top", [SHADOW_TOP, LIVE_TOP], ids=["shadow", "live"])
def test_a_breaker_that_opens_partway_through_a_plan_stops_its_later_orders(
    top: dict, which: str
) -> None:
    """The refusal at `sending` is no aged quote, so even on live it writes no `quote_aged` hold."""
    made = SendWorld(CLOSES, caps_top=top)
    made.ready(DECIDED, PAIR)
    built = breakered(made)
    sent: list[str] = []

    def opening_after_one(at):
        sim = made.broker()
        real = sim.submit

        def submit(order):
            answer = real(order)
            sent.append(order.client_order_id)
            opened(getattr(built, which))
            return answer

        sim.submit = submit  # type: ignore[method-assign]
        return sim

    result = made.send_attempt(made.sender(brokers=opening_after_one))
    assert result.halt is not None and f"the {which} breaker is open" in result.halt.reason
    assert len(sent) == 1
    assert made.kinds(made.before).count("sending") == 1
    assert not any("quote_aged" in key for key in made.store.blobs), list(made.store.blobs)


def test_the_kill_switch_cancels_through_open_breakers_once_a_stalled_holders_lease_is_free() -> (
    None
):
    """Fault 15: a send stage that holds the lease stalls, and the pull's cancels still go out."""
    made = SendWorld(CLOSES, caps_top=SHADOW_TOP)
    made.ready(DECIDED, PAIR)
    assert made.send_stage().halt is None
    assert made.states() == {FIRST: "Acknowledged", SECOND: "Acknowledged"}
    built = breakered(made)
    opened(built.broker)
    opened(built.store)
    pull(made)
    shared = made.account._held()
    stalled = Holder("f" * 32 + "-stalled", release="r0", run=made.run)
    now = made.clock.at
    shared.lease.take(stalled, shared.patience.tries(lambda: None), True, lambda: Halt("x"))
    brokers = built.counted(lambda at: made.broker())
    with pytest.raises(Waiting):
        switch(made, brokers=brokers)(lambda: None)
    # The stalled holder never renews, so its lease ends past its period and margin.
    made.clock.at = now + timedelta(seconds=40)
    assert switch(made, brokers=brokers)(lambda: None) is True
    assert made.states() == {FIRST: "Cancelled", SECOND: "Cancelled"}
    assert built.broker.open and built.store.open


@pytest.mark.parametrize("top", [SHADOW_TOP, LIVE_TOP], ids=["shadow", "live"])
def test_a_sync_pass_the_breaker_refuses_counts_as_finished(top: dict) -> None:
    """A pass holds nothing, even on live, where a decision's refusal would."""
    from ithildinruntime.execution.sync_thread import SyncThread, SyncWatch
    from tests.test_sync_thread import sync

    made = SendWorld(CLOSES, caps_top=top)
    made.ready(DECIDED, PAIR)
    assert made.send_stage().halt is None
    built = breakered(made)
    opened(built.broker)
    made.clock.at = DECIDED + timedelta(seconds=60)
    before = dict(made.store.blobs)
    told: list[str] = []
    one = sync(made)
    watch = SyncWatch(lambda alarm: pytest.fail(alarm.reason), "one", "step")
    SyncThread(
        lambda ending: told.append(one(ending)) or "",
        watch,
        wait=lambda s: True,
        ending=lambda: False,
    ).run()
    assert len(told) == 1 and told[0].startswith("refused: the broker breaker is open"), told
    assert watch._finished == 1 and watch._halt is None
    assert made.store.blobs == before


def loss_reads(which: str) -> tuple[list[str], str]:
    """The loss readings of a send stage the `which` breaker refuses, and its halt's reason."""
    made = SendWorld(CLOSES, caps_top=SHADOW_TOP)
    made.ready(DECIDED, PAIR)
    built = breakered(made)
    opened(getattr(built, which))
    read: list[str] = []
    real = Account.loss

    def counted(account, *args, **kwargs):
        read.append("loss")
        return real(account, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(Account, "loss", counted)
        result = made.send_attempt()
    assert result.halt is not None
    return read, result.halt.reason


def test_the_store_breakers_refusal_reads_no_loss_and_the_brokers_does() -> None:
    assert issubclass(StoreRefused, Outage) and not issubclass(Refused, Outage)
    read, reason = loss_reads("broker")
    assert read and "the broker breaker is open" in reason
    read, reason = loss_reads("store")
    assert read == [] and "the store breaker is open" in reason


@pytest.mark.parametrize("whitelist", [True, False])
def test_the_counted_broker_hands_on_whether_the_whitelist_is_read(whitelist: bool) -> None:
    """Paper's stages reach Alpaca through this wrapper, so a choice it dropped would be lost."""
    asked: list[object] = []

    class Asked:
        def settings(self, account: object, *, whitelist: bool = True) -> object:
            asked.append((account, whitelist))
            return "read"

    one = Breaker("broker", Clock(DECIDED), lambda b: None)  # type: ignore[arg-type]
    counted = module._CountedBroker(Asked(), one)  # type: ignore[arg-type]
    assert counted.settings("cash", whitelist=whitelist) == "read"  # type: ignore[arg-type]
    assert asked == [("cash", whitelist)]


def test_the_counted_broker_calls_each_order_method_of_its_broker_once() -> None:
    """The order sweep lets `breaker.py` name these three, so each is one pass-through call."""
    import ast
    import pathlib

    tree = ast.parse(pathlib.Path(module.__file__).read_text())
    called = sorted(
        ast.unparse(node.func)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in {"submit", "find_order", "cancel"}
    )
    assert called == ["self._inner.cancel", "self._inner.find_order", "self._inner.submit"]


def journal_down(made: SendWorld) -> None:
    """Refuse every call on the account's journal, and nothing else in the store."""
    made.store.refuse(("*", journal_entry_key(ACCOUNT, 1).rpartition("/")[0]))


def test_a_release_whose_releases_cannot_be_read_leaves_the_breaker_open() -> None:
    made, built = prepared()
    opened(built.broker)
    made.clock.wait(HOLD)
    journal_down(made)
    with pytest.raises(Refused, match="its releases could not be read"):
        check(made)
    assert built.broker.open
    made.store.before = None
    assert releases(made) == []


@pytest.mark.parametrize("past", ["unreadable", "used"])
def test_a_refusal_past_the_count_holds_where_the_caps_leave_the_cause_out(past: str) -> None:
    """Past the count, or with the count unknown, the hold stands whatever the caps name."""
    causes = [c for c in SHADOW_TOP["holding_causes"] if c != CAUSES["broker"]]  # type: ignore[attr-defined]
    made, built = prepared({"release_needs_blob": False, "holding_causes": causes})
    if past == "used":
        for count in range(1, RELEASES + 1):
            made._record(release(made, count))
    opened(built.broker)
    if past == "unreadable":
        journal_down(made)
    with pytest.raises(Refused, match="the account is held until a person clears it"):
        check(made)
    assert built.broker.held
    key = account_halt_key(ACCOUNT, "execution", CAUSES["broker"], DECIDED, 1)
    assert key in made.store.blobs


def test_a_sync_pass_probes_with_a_read_of_the_broker() -> None:
    from tests.test_sync_thread import sync

    made = SendWorld(CLOSES, caps_top=SHADOW_TOP)
    made.ready(DECIDED, PAIR)
    assert made.send_stage().halt is None
    built = breakered(made)
    opened(built.broker)
    made.clock.at = DECIDED + timedelta(seconds=60)
    made.clock.wait(HOLD)
    reads: list[str] = []
    told = sync(made, brokers=built.counted(failing_reads(made, reads)))(lambda: False)
    assert told.startswith("refused: the broker breaker is open"), told
    assert reads == ["account"] and built.broker.open


def person_clears(made: SendWorld, firing: str) -> int:
    """A person's `clear` of `firing`, whatever hold it names: its entry's number."""
    return made._record(ClearEntry(firing, None, "made up", BY))


@pytest.mark.parametrize(
    "firing",
    [
        held_at(DECIDED, "quote_aged"),
        held_at(DECIDED - timedelta(days=30)),
    ],
    ids=["another-cause", "another-run"],
)
def test_a_clear_of_another_hold_allows_no_release(firing: str) -> None:
    """Only a clear of a hold this breaker could write in this run allows one more release."""
    made, built = prepared()
    for count in range(1, RELEASES + 1):
        made._record(release(made, count))
    opened(built.broker)
    with pytest.raises(Refused):
        check(made)
    person_clears(made, firing)
    made.clock.wait(HOLD)
    with pytest.raises(Refused, match="waits for `ithildin halt clear`"):
        check(made)
    assert len(releases(made)) == RELEASES


def test_a_release_that_names_a_clear_of_another_cause_halts() -> None:
    made, built = prepared()
    other = person_clears(made, held_at(DECIDED, "quote_aged"))
    made._record(release(made, 1, clear=other))
    opened(built.broker)
    made.clock.wait(HOLD)
    # A refusal, so a sync pass counts it as finished and pages no late restart.
    with pytest.raises(Refused, match="no hold of its breaker's"):
        check(made)


def test_with_both_breakers_open_the_send_stage_reads_no_loss() -> None:
    """The store's breaker is checked first, so its refusal passes with no reading of the store."""
    made = SendWorld(CLOSES, caps_top=SHADOW_TOP)
    made.ready(DECIDED, PAIR)
    built = breakered(made)
    opened(built.broker)
    opened(built.store)
    read: list[str] = []
    real = Account.loss

    def counted(account, *args, **kwargs):
        read.append("loss")
        return real(account, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(Account, "loss", counted)
        result = made.send_attempt()
    assert result.halt is not None and "the store breaker is open" in result.halt.reason
    assert read == []


def test_after_a_release_one_failure_does_not_reopen() -> None:
    """A release starts the count of failures from zero."""
    made, built = prepared()
    opened(built.broker)
    made.clock.wait(HOLD)
    check(made)
    assert not built.broker.open
    for n in range(1, FAILURES):
        built.broker.record(f"failure {n}")
        assert not built.broker.open
    built.broker.record("the third failure")
    assert built.broker.open


def landing_then_lost(lost: list[int], fails_only: bool = False):
    """A `Journal.record` whose first release write lands, or fails, and then raises."""
    real = Journal.record

    def record(journal, view, entry, at):
        if isinstance(entry, BreakerReleaseEntry) and not lost:
            lost.append(entry.count)
            if not fails_only:
                real(journal, view, entry, at)
            raise Halt("the store's answer was lost")
        return real(journal, view, entry, at)

    return record


def test_a_release_after_a_recognised_retry_writes_its_own_entry() -> None:
    """Release 1 lands with its answer lost and its retry recognises it. Release 2 writes anew."""
    made, built = prepared()
    lost: list[int] = []
    opened(built.broker)
    made.clock.wait(HOLD)
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(Journal, "record", landing_then_lost(lost))
        with pytest.raises(Refused, match="its release was not stored"):
            check(made)
    made.clock.wait(HOLD)
    check(made)
    assert not built.broker.open and [e.count for e in releases(made)] == [1]
    opened(built.broker)
    made.clock.wait(HOLD)
    check(made)
    assert [e.count for e in releases(made)] == [1, 2]


def test_a_failed_second_release_is_not_taken_for_this_writers_first() -> None:
    """A retry closes only on its own entry, never on an earlier release of the same writer."""
    made, built = prepared()
    opened(built.broker)
    made.clock.wait(HOLD)
    check(made)
    assert [e.count for e in releases(made)] == [1]
    failed: list[int] = []
    opened(built.broker)
    made.clock.wait(HOLD)
    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(Journal, "record", landing_then_lost(failed, fails_only=True))
        with pytest.raises(Refused, match="its release was not stored"):
            check(made)
    assert built.broker.open and [e.count for e in releases(made)] == [1]
    made.clock.wait(HOLD)
    check(made)
    assert [e.count for e in releases(made)] == [1, 2]


def test_the_stores_releases_do_not_count_against_the_brokers() -> None:
    made, built = prepared()
    for count in range(1, RELEASES + 1):
        made._record(release(made, count, breaker="store"))
    opened(built.broker)
    with pytest.raises(Refused, match="It has used 0 of the session's 2 releases"):
        check(made)
    made.clock.wait(HOLD)
    check(made)
    assert (releases(made)[-1].breaker, releases(made)[-1].count) == ("broker", 1)


def test_another_deployments_releases_do_not_count() -> None:
    made, built = prepared()
    for count in range(1, RELEASES + 1):
        made._record(
            BreakerReleaseEntry("broker", "other-deployment", made.run, count, DECIDED, None, "x")
        )
    opened(built.broker)
    with pytest.raises(Refused, match="It has used 0 of the session's 2 releases"):
        check(made)


@pytest.mark.parametrize("past", [-1, 0, 1, 600])
def test_long_failures_still_release(past: int) -> None:
    """A release's reason is cut to 400 characters, so the entry's own limit never refuses it.

    The reason is the breaker's three failures in its own words, so the first
    failure's length puts the uncut reason `past` characters beyond 400.
    """
    made, built = prepared()
    words = lambda first: _words_of(first + ["b", "c"])  # noqa: E731
    first = "a" * (400 + past - len(words([""])))
    raw = words([first])
    assert len(raw) == 400 + past
    for failure in (first, "b", "c"):
        built.broker.record(failure)
    made.clock.wait(HOLD)
    check(made)
    assert not built.broker.open
    (only,) = releases(made)
    assert only.reason == (raw if len(raw) <= 400 else f"{raw[:397]}...")


def _words_of(failures: list[str]) -> str:
    """The uncut reason of a broker breaker's release after `failures`."""
    return (
        f"{module._DEPENDENCY['broker']} failed {FAILURES} times in a row, last with "
        f"{'; '.join(failures)}, and a read answered"
    )


class _Unanswering:
    """A broker each of whose calls passes its deadline."""

    alias = "unanswering"

    def __getattr__(self, name: str):
        def call(*args: object) -> None:
            raise BrokerUnavailable(name, PastDeadline())

        return call


COUNTED_CALLS = {
    "submit": (intent(),),
    "find_order": (intent(), DECIDED, None),
    "orders": (DECIDED,),
    "lookup": ("order-1",),
    "fills": (DECIDED,),
    "positions": (),
    "open_orders": (),
    "account": (),
    "activities": (DECIDED,),
    "cancel": ("order-1",),
    "clock": (),
}


@pytest.mark.parametrize("already", [False, True], ids=["closed", "open"])
@pytest.mark.parametrize("method", sorted(COUNTED_CALLS))
def test_each_call_of_the_counted_broker_reaches_the_broker_and_counts_a_failure(
    method: str, already: bool
) -> None:
    """Every call goes to the broker, an open breaker's included, and each failure counts."""
    made, built = prepared()
    if already:
        opened(built.broker)
    before = built.broker.failures()
    counted = built.counted(lambda at: _Unanswering())(DECIDED)
    with pytest.raises(BrokerUnavailable) as raised:
        getattr(counted, method)(*COUNTED_CALLS[method])
    assert raised.value.call == method
    # An open breaker keeps the failures that opened it, and a closed one counts this one.
    assert built.broker.failures() == before if already else built.broker.failures()


BROKEN = (
    "No clear releases this process's breaker while that release stays in the journal. The "
    "person's step: file the fault of the writer that journaled the release"
)


@pytest.mark.parametrize("name", ["broker", "store"])
@pytest.mark.parametrize("top", [SHADOW_TOP, LIVE_TOP], ids=["shadow", "live"])
def test_a_broken_count_holds_the_account_and_refuses_plainly(top: dict, name: str) -> None:
    """Releases that break the count hold as an unreadable count does, with the store answering.

    The refusal is a plain `Refused` on either breaker, since the store has just answered.
    """
    made, built = prepared(top)
    for count in range(1, RELEASES + 2):
        made._record(release(made, count, breaker=name))
    breaker = getattr(built, name)
    opened(breaker)
    made.clock.wait(HOLD)
    with pytest.raises(Refused) as refused:
        check(made)
    assert type(refused.value) is Refused
    # The release's own words start a sentence, so they start with a capital, and say why.
    assert (
        f". The {name} breaker's release at entry 4 is past the session's 2 releases and names "
        "no clear"
    ) in refused.value.reason
    assert breaker.held
    assert any(CAUSES[name] in key for key in made.store.blobs), list(made.store.blobs)
    (page,) = pages(made, HELD)
    assert "hold-unstored" not in page
    assert f"names no clear. {BROKEN}" in refused.value.reason
    assert "until a person clears it" not in refused.value.reason
    # The hold stores the same words where the probe met the broken count before the hold was
    # written. On live, whose page gives the caps' reason, that is the one record of why a clear
    # lifts nothing.
    (stored,) = [v.decode() for k, v in made.store.blobs.items() if CAUSES[name] in k]
    assert BROKEN in stored and "until a person clears it" not in stored
    # Where the caps leave the cause out, the broken count is what holds, and the page says it.
    # Where they hold it, as live's do, the stored refusal monitoring pages says it.
    if top is SHADOW_TOP:
        assert "so no clear lifts that breaker in this process" in page
    # A clear of the hold lifts nothing, since the release stays in the journal.
    person_clears(made, held_at(DECIDED, CAUSES[name]))
    made.clock.wait(HOLD)
    with pytest.raises(Refused) as again:
        check(made, at=LATER)
    assert BROKEN in again.value.reason
    # The words say nothing of a hold, which the clear lifted.
    assert "the account is held" not in again.value.reason
    # A restart builds closed breakers, so with the hold cleared work goes on, and the next
    # opening holds the account again and meets the broken count at its probe.
    restarted = getattr(breakered(made), name)
    check(made, at=LATER)
    opened(restarted)
    with pytest.raises(Refused):
        check(made, at=LATER)
    assert restarted.held
    made.clock.wait(HOLD)
    with pytest.raises(Refused) as after:
        check(made, at=LATER)
    assert BROKEN in after.value.reason


def test_a_broken_count_on_the_stores_breaker_still_reads_the_days_loss() -> None:
    made = SendWorld(CLOSES, caps_top=SHADOW_TOP)
    made.ready(DECIDED, PAIR)
    built = breakered(made)
    for count in range(1, RELEASES + 2):
        made._record(release(made, count, breaker="store"))
    opened(built.store)
    made.clock.wait(HOLD)
    read: list[str] = []
    real = Account.loss

    def counted(account, *args, **kwargs):
        read.append("loss")
        return real(account, *args, **kwargs)

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(Account, "loss", counted)
        result = made.send_attempt()
    assert result.halt is not None and "names no clear" in result.halt.reason
    assert read


def test_a_store_hold_s3_stored_gives_no_step_for_a_hold_it_did_not_store() -> None:
    """On live the store's breaker holds at the first decision it refuses, and S3 stores it."""
    made, built = prepared(LIVE_TOP)
    opened(built.store)
    with pytest.raises(StoreRefused) as refused:
        check(made)
    assert built.store.held
    assert any(CAUSES["store"] in key for key in made.store.blobs), list(made.store.blobs)
    (page,) = pages(made, HELD)
    for said in (refused.value.reason, page):
        assert "hold-unstored" not in said and "While the store is down" not in said


def test_a_broken_count_below_the_count_holds_where_the_caps_leave_the_cause_out() -> None:
    """One release that names another cause's clear breaks the count, so it holds regardless."""
    causes = [c for c in SHADOW_TOP["holding_causes"] if c != CAUSES["broker"]]  # type: ignore[attr-defined]
    made, built = prepared({"release_needs_blob": False, "holding_causes": causes})
    other = person_clears(made, held_at(DECIDED, "quote_aged"))
    made._record(release(made, 1, clear=other))
    opened(built.broker)
    made.clock.wait(HOLD)
    with pytest.raises(Refused, match="no hold of its breaker's"):
        check(made)
    assert built.broker.held
    (page,) = pages(made, HELD)
    assert (
        "so no clear lifts that breaker in this process, which holds whatever "
        "holding_causes says" in page
    )


@pytest.mark.parametrize("name", ["broker", "store"])
def test_on_live_a_held_refusal_gives_no_count_of_releases_left(name: str) -> None:
    """Live has no release, so a held refusal says how many it used and not how many remain."""
    made, built = prepared(LIVE_TOP)
    opened(getattr(built, name))
    with pytest.raises(Refused) as refused:
        check(made)
    assert "It has used 0 releases this session" in refused.value.reason
    assert "of the session's" not in refused.value.reason


def test_a_broker_breaker_hold_s3_did_not_store_gives_no_store_step() -> None:
    """With the store answering and only the hold refused, the pull at once still stands."""
    made, built = prepared(LIVE_TOP)
    opened(built.broker)
    made.store.refuse(("*", f"accounts/{ACCOUNT}/halts"))
    with pytest.raises(Refused):
        check(made)
    (page,) = pages(made, HELD)
    assert "kill switch at once" in page
    assert "no cancel can be journaled" not in page


@pytest.mark.parametrize("name", ["broker", "store"])
def test_a_sync_pass_that_meets_a_broken_count_holds_nothing(name: str) -> None:
    """A sync pass is refused on a broken count, and writes no hold, as on any other refusal."""
    made, built = prepared(SHADOW_TOP)
    for count in range(1, RELEASES + 2):
        made._record(release(made, count, breaker=name))
    breaker = getattr(built, name)
    opened(breaker)
    made.clock.wait(HOLD)
    with pytest.raises(Refused) as refused:
        made.account.breakers(DECIDED, lambda: None, lambda: None, hold=False)
    assert type(refused.value) is Refused
    assert f". The {name} breaker's release at entry 4 is past" in refused.value.reason
    assert f"names no clear. {BROKEN}" in refused.value.reason
    assert "the account is held" not in refused.value.reason
    assert not breaker.held
    assert not any(CAUSES[name] in key for key in made.store.blobs), list(made.store.blobs)
    assert pages(made, HELD) == []


@pytest.mark.parametrize(
    ("top", "releases"),
    [(SHADOW_TOP, RELEASES), (SHADOW_TOP, RELEASES + 1), (LIVE_TOP, 0)],
    ids=["waits", "broken", "caps"],
)
def test_a_probe_that_answers_with_the_breaker_still_open_holds_again(
    top: dict, releases: int
) -> None:
    """A breaker that waits for a clear, meets a broken count, or whose caps hold its cause
    probes once each hold."""
    made, built = prepared(top)
    for count in range(1, releases + 1):
        made._record(release(made, count))
    opened(built.broker)
    made.clock.wait(HOLD)
    probes: list[int] = []

    def probe() -> None:
        probes.append(1)

    for _ in range(3):
        with pytest.raises(Refused):
            made.account.breakers(DECIDED, probe, lambda: None, hold=False)
        made.clock.wait(1)
    assert probes == [1]
    made.clock.wait(HOLD)
    with pytest.raises(Refused):
        made.account.breakers(DECIDED, probe, lambda: None, hold=False)
    assert probes == [1, 1]


@pytest.mark.parametrize("name", ["broker", "store"])
@pytest.mark.parametrize("top", [SHADOW_TOP, LIVE_TOP], ids=["shadow", "live"])
def test_a_broken_count_a_sync_pass_found_still_refuses_plainly_inside_the_hold(
    top: dict, name: str
) -> None:
    """A decision inside the hold after a sync pass met a broken count gets the broken words."""
    made, built = prepared(top)
    for count in range(1, RELEASES + 2):
        made._record(release(made, count, breaker=name))
    breaker = getattr(built, name)
    opened(breaker)
    made.clock.wait(HOLD)
    with pytest.raises(Refused) as found:
        made.account.breakers(DECIDED, lambda: None, lambda: None, hold=False)
    made.clock.wait(1)
    with pytest.raises(Refused) as refused:
        check(made, at=LATER)
    # The entry that broke the count is the person's one lead, so each refusal names it.
    entry = f". The {name} breaker's release at entry 4 is past the session's 2 releases"
    assert entry in found.value.reason and entry in refused.value.reason
    # A plain Refused, so the send stage still reads the day's loss on the store's breaker.
    assert type(refused.value) is Refused
    assert f"names no clear. {BROKEN}" in refused.value.reason
    assert "until a person clears it" not in refused.value.reason
    assert breaker.held
    (stored,) = [v.decode() for k, v in made.store.blobs.items() if CAUSES[name] in k]
    assert BROKEN in stored and entry in stored


def test_a_breaker_that_closes_forgets_its_broken_count() -> None:
    """Closing clears the remembered reason. A broken count keeps its breaker open in this
    process, so only a closing for another reason would reach this."""
    made, built = prepared(SHADOW_TOP)
    built.broker.broken = "made-up broken count"
    built.broker.close()
    assert built.broker.broken is None


@pytest.mark.parametrize("name", ["broker", "store"])
def test_a_failed_probe_after_a_broken_count_still_gives_its_words(name: str) -> None:
    """A probe that fails once a count is broken refuses with the broken-count words, and on the
    store's breaker as an outage while its own read of the store fails, so no stage reads a loss
    from it."""
    made, built = prepared(SHADOW_TOP)
    for count in range(1, RELEASES + 2):
        made._record(release(made, count, breaker=name))
    breaker = getattr(built, name)
    opened(breaker)
    made.clock.wait(HOLD)
    with pytest.raises(Refused):
        check(made)
    held = {k for k in made.store.blobs if CAUSES[name] in k}
    person_clears(made, held_at(DECIDED, CAUSES[name]))
    made.clock.wait(HOLD)

    def down() -> None:
        raise BrokerUnavailable("account", PastDeadline())

    if name == "store":
        made.store.refuse(("*", ""))
    for at in (LATER, LATER + timedelta(seconds=1)):
        with pytest.raises(Refused) as refused:
            made.account.breakers(at, down, lambda: None, hold=True)
        reason = refused.value.reason
        assert f"names no clear. {BROKEN}" in reason, reason
        assert f". The {name} breaker's release at entry 4 is past" in reason
        assert "until a person clears it" not in reason
        assert isinstance(refused.value, StoreRefused) is (name == "store")
    with pytest.raises(Refused) as last:
        built.refusing()
    # The same words as the decision's check, so monitoring pages them once.
    assert last.value.reason == refused.value.reason
    if name == "store":
        made.store.refuse()
    made.clock.wait(HOLD)
    with pytest.raises(Refused) as answered:
        check(made, at=LATER + timedelta(seconds=2))
    assert type(answered.value) is Refused
    assert BROKEN in answered.value.reason
    # The opening held the account once, so no later decision writes a second hold.
    assert {k for k in made.store.blobs if CAUSES[name] in k} == held


@pytest.mark.parametrize("name", ["broker", "store"])
def test_refusing_gives_a_broken_counts_words(name: str) -> None:
    """The last check before `sending` gives the broken count's words, as `check` does."""
    made, built = prepared(SHADOW_TOP)
    for count in range(1, RELEASES + 2):
        made._record(release(made, count, breaker=name))
    breaker = getattr(built, name)
    opened(breaker)
    made.clock.wait(HOLD)
    with pytest.raises(Refused) as checked:
        check(made)
    with pytest.raises(Refused) as refused:
        built.refusing()
    # The opening, the release that broke the count and the person's step, and nothing more.
    assert refused.value.reason == (
        f"{built._opening(breaker)}. The {name} breaker's release at entry 4 is past the "
        f"session's 2 releases and names no clear. {BROKEN}"
    )
    assert refused.value.reason == checked.value.reason


def test_a_broken_count_whose_journal_read_fails_is_a_store_outage() -> None:
    """A probe of the store that answers while its read of the journal fails counts as the store
    down, so the refusal stays an outage and the send stage reads no loss from it."""
    made, built = prepared(SHADOW_TOP)
    for count in range(1, RELEASES + 2):
        made._record(release(made, count, breaker="store"))
    opened(built.store)
    made.clock.wait(HOLD)
    with pytest.raises(Refused):
        check(made)
    made.clock.wait(HOLD)
    made.store.refuse(("*", "journal"))
    for at in (LATER, LATER + timedelta(seconds=1)):
        with pytest.raises(StoreRefused) as refused:
            check(made, at=at)
        assert f"names no clear. {BROKEN}" in refused.value.reason


def test_a_broken_count_refusal_inside_the_hold_follows_its_own_read_of_the_store() -> None:
    """The store that answered the probe and is down a second later gives an outage, and a plain
    refusal once it answers again, whatever the last probe found."""
    made, built = prepared(SHADOW_TOP)
    for count in range(1, RELEASES + 2):
        made._record(release(made, count, breaker="store"))
    opened(built.store)
    made.clock.wait(HOLD)
    with pytest.raises(Refused) as found:
        check(made)
    assert type(found.value) is Refused
    made.clock.wait(1)
    made.store.refuse(("*", ""))
    with pytest.raises(StoreRefused) as down:
        check(made, at=LATER)
    assert f"names no clear. {BROKEN}" in down.value.reason
    made.store.refuse()
    made.clock.wait(1)
    with pytest.raises(Refused) as back:
        check(made, at=LATER)
    assert type(back.value) is Refused
    assert back.value.reason == found.value.reason


def test_a_broken_count_whose_journal_read_halts_is_no_store_outage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An entry that halts the journal's read came from a store that answered, so the refusal
    stays plain and the send stage still reads the day's loss."""
    made, built = prepared(SHADOW_TOP)
    for count in range(1, RELEASES + 2):
        made._record(release(made, count, breaker="store"))
    opened(built.store)
    made.clock.wait(HOLD)
    with pytest.raises(Refused):
        check(made)

    def halts(self, through=None):
        raise Halt("an entry halts the fold")

    monkeypatch.setattr(Journal, "view", halts)
    # A probe meets the halting read as well as the refusal's own read.
    made.clock.wait(HOLD)
    assert built.store.due()
    with pytest.raises(Refused) as refused:
        check(made, at=LATER)
    assert type(refused.value) is Refused
    assert f"names no clear. {BROKEN}" in refused.value.reason


@pytest.mark.parametrize("name", ["broker", "store"])
def test_a_journal_read_that_halts_counts_as_past_the_count(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A refusal whose read of the journal halts cannot count its releases, so it holds the
    account as an unreadable count does, with the breaker's own type."""
    made, built = prepared(SHADOW_TOP)
    breaker = getattr(built, name)
    opened(breaker)

    def halts(self, through=None):
        raise Halt("an entry halts the fold")

    monkeypatch.setattr(Journal, "view", halts)
    with pytest.raises(Refused) as refused:
        check(made)
    assert isinstance(refused.value, StoreRefused) is (name == "store")
    assert "cannot be read, which counts as past its count of 2" in refused.value.reason
    assert breaker.held
