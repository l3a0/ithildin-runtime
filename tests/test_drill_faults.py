"""#326: the cancel faults a drill hands shadow's running worker, through the run's faults blob.

Shadow's builder reads `runs/<deployment>/<run>/drills/faults.json` at each
build of the broker. These tests run the same builder over a backtest's
simulated broker, so the drill the owner runs on shadow is first run here:
a cancel whose answer and lookups are lost until a time the blob names, the
pages that follow, and the lookup that settles the cancel once the fault ends.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta, timezone

import pytest

from ithildinruntime.core import (
    CANCEL_LIMIT,
    SWITCH_STAGE,
    BlobRef,
    BrokerUnavailable,
    Halt,
    Mode,
    OrdersRead,
    Outcome,
    Overdue,
    decode_output,
    drill_faults_key,
    kill_switch_key,
    order_id,
    sha256_of,
)
from ithildinruntime.execution.account import broker_at
from ithildinruntime.execution.brokers.faults import (
    CancelFault,
    CancelUntil,
    Faults,
    read_drill,
)
from ithildinruntime.execution.switch import KillSwitch
from ithildinruntime.execution.sync_thread import (
    ALARM_AFTER,
    INTERVAL,
    SyncPass,
    SyncThread,
    SyncWatch,
)
from ithildinruntime.journal import ReadEntry, SwitchDoneEntry, record_of
from ithildinruntime.runtime import execution_worker
from tests.support.send_world import CHAN, SendWorld
from tests.support.sim_world import ACCOUNT, DEPLOYMENT, FULL, GLD, USO, after, close_of
from tests.support.watched_broker import watch_cancels

DAYS = [FULL]
while len(DAYS) < 3:
    DAYS.append(after(DAYS[-1]))
CLOSES = {GLD: {day: 100 + n for n, day in enumerate(DAYS)}, USO: {day: 20 for day in DAYS}}
PAIR = {CHAN: {GLD: 3, USO: -5}}
# Shadow decides 20 minutes before the close, and the cancel cutoff is 10 minutes before it.
CLOSE = close_of(after(FULL))
DECIDED = CLOSE - timedelta(minutes=20)
CUTOFF = CLOSE - timedelta(minutes=10)
FIRST, SECOND = order_id(CHAN, DECIDED, 1), order_id(CHAN, DECIDED, 2)
# The runbook's end: close−12, after the pull's deadline and before the cancel cutoff.
END = CLOSE - timedelta(minutes=12)
# An order of a decision no session in the table covers.
OUTSIDE = order_id(CHAN, datetime(2099, 6, 1, 20, 40, tzinfo=UTC), 1)


def stamp(at: datetime) -> str:
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")


def blob(cancels: dict[str, object] | None = None, **top: object) -> bytes:
    """A faults blob losing what confirms FIRST's cancel until END, with any member changed."""
    made: dict[str, object] = {
        "format": 1,
        "cancels": cancels
        if cancels is not None
        else {FIRST: {"fault": "lose_confirmation", "until": stamp(END)}},
    }
    return json.dumps({**made, **top}).encode()


def fills_blob(fault: str = "read_fails", until: object = None) -> bytes:
    """A format 2 faults blob failing every read of the fills until END, or `until`."""
    ends = stamp(END) if until is None else until
    return json.dumps({"format": 2, "fills": {"fault": fault, "until": ends}}).encode()


# The blob's reader


def test_a_format_2_blob_fails_the_fills_until_its_end_and_may_lose_confirmations_too() -> None:
    assert read_drill(fills_blob()) == Faults(reads_until={"fills": END})
    both = blob(format=2, fills={"fault": "read_fails", "until": stamp(END)})
    assert read_drill(both) == Faults(
        cancels={FIRST: CancelUntil(CancelFault.LOSE_CONFIRMATION, END)},
        reads_until={"fills": END},
    )
    # Format 2 reads a blob of lost confirmations alone as format 1 does.
    assert read_drill(blob(format=2)) == read_drill(blob())


def test_a_drill_blob_names_each_lost_confirmation_with_its_end() -> None:
    assert read_drill(blob()) == Faults(
        cancels={FIRST: CancelUntil(CancelFault.LOSE_CONFIRMATION, END)}
    )
    # The codec's form of a time, with six fractional digits, is read too, and so is a shorter one.
    half = {FIRST: {"fault": "lose_confirmation", "until": stamp(END).replace("Z", ".5Z")}}
    assert read_drill(blob(half)).cancels[FIRST].until == END + timedelta(milliseconds=500)
    both = {
        FIRST: {"fault": "lose_confirmation", "until": END.strftime("%Y-%m-%dT%H:%M:%S.%fZ")},
        SECOND: {"fault": "lose_confirmation", "until": stamp(CUTOFF)},
    }
    assert read_drill(blob(both)).cancels == {
        FIRST: CancelUntil(CancelFault.LOSE_CONFIRMATION, END),
        SECOND: CancelUntil(CancelFault.LOSE_CONFIRMATION, CUTOFF),
    }


REFUSED = {
    "not JSON": (b"{", "it is not JSON"),
    "not UTF-8": (b"\xff", "it is not JSON"),
    "a list": (b"[]", 'it is not an object with a "format"'),
    "a list of the member names": (
        json.dumps(["cancels", "format"]).encode(),
        'it is not an object with a "format"',
    ),
    "another member": (
        blob(by="owner"),
        'it is format 1 and not an object of exactly "format" and "cancels"',
    ),
    "fills in format 1": (
        blob(fills={"fault": "read_fails", "until": stamp(END)}),
        'it is format 1 and not an object of exactly "format" and "cancels"',
    ),
    "no format": (json.dumps({"cancels": {}}).encode(), 'it is not an object with a "format"'),
    "format 3": (blob(format=3), "its format is 3, not 1 or 2"),
    "format 2 naming nothing": (
        json.dumps({"format": 2}).encode(),
        'it is format 2 and not an object of "format" and one or both of "cancels" and "fills"',
    ),
    "format 2 with another member": (
        blob(format=2, by="owner"),
        'it is format 2 and not an object of "format" and one or both of "cancels" and "fills"',
    ),
    "format 2 failing another read": (
        json.dumps(
            {"format": 2, "open_orders": {"fault": "read_fails", "until": stamp(END)}}
        ).encode(),
        'it is format 2 and not an object of "format" and one or both of "cancels" and "fills"',
    ),
    "fills cut short": (
        fills_blob(fault="read_short"),
        "the fault of the fills is 'read_short', and a drill takes read_fails alone",
    ),
    "fills with no end": (
        json.dumps({"format": 2, "fills": {"fault": "read_fails"}}).encode(),
        'its "fills" is not an object of exactly "fault" and "until"',
    ),
    "fills a list": (
        json.dumps({"format": 2, "fills": []}).encode(),
        'its "fills" is not an object of exactly "fault" and "until"',
    ),
    "fills ending at an offset": (
        fills_blob(until="2026-11-03T20:48:00+00:00"),
        "the fault of the fills ends at '2026-11-03T20:48:00+00:00', not a UTC time",
    ),
    "format true": (blob(format=True), "its format is True, not 1"),
    "format 1.0": (blob(format=1.0), "its format is 1.0, not 1"),
    "no cancel": (blob({}), 'its "cancels" names no order'),
    "cancels a list": (blob(cancels=[]), 'its "cancels" names no order'),  # type: ignore[arg-type]
    "no stamp": (
        blob({"ith-chan": {"fault": "lose_confirmation", "until": stamp(END)}}),
        "'ith-chan' is not an order id the platform writes",
    ),
    "no end": (
        blob({FIRST: {"fault": "lose_request"}}),
        f'the fault of {FIRST} is not an object of exactly "fault" and "until"',
    ),
    "another member of a fault": (
        blob({FIRST: {"fault": "lose_confirmation", "until": stamp(END), "count": 3}}),
        f'the fault of {FIRST} is not an object of exactly "fault" and "until"',
    ),
    "an order fault": (
        blob({FIRST: {"fault": "reject", "until": stamp(END)}}),
        f"the fault of {FIRST} is 'reject', and a drill takes lose_confirmation alone",
    ),
    **{
        f"a fault of {fault}": (
            blob({FIRST: {"fault": fault, "until": stamp(END)}}),
            f"the fault of {FIRST} is {fault}, and a drill takes lose_confirmation alone",
        )
        for fault in ("lose_request", "lose_answer", "refuse")
    },
    "nested too deeply": (b"[" * 100_000 + b"]" * 100_000, "it nests too deeply"),
    "an order outside the session table": (
        blob({OUTSIDE: {"fault": "lose_confirmation", "until": "2099-06-01T20:48:00Z"}}),
        f"the session of {OUTSIDE} has no cancel cutoff: ",
    ),
    "an end in a later session": (
        blob({FIRST: {"fault": "lose_confirmation", "until": stamp(END + timedelta(days=1))}}),
        f"the fault of {FIRST} ends at {stamp(END + timedelta(days=1))}, after its session's "
        f"cancel cutoff at {stamp(CUTOFF)}",
    ),
    "an end with an offset": (
        blob({FIRST: {"fault": "lose_confirmation", "until": "2026-11-03T20:48:00+00:00"}}),
        f"the fault of {FIRST} ends at '2026-11-03T20:48:00+00:00', not a UTC time",
    ),
    "an end that is a number": (
        blob({FIRST: {"fault": "lose_confirmation", "until": 1}}),
        f"the fault of {FIRST} ends at 1, not a UTC time",
    ),
    "an end past the cancel cutoff": (
        blob(
            {FIRST: {"fault": "lose_confirmation", "until": stamp(CUTOFF + timedelta(seconds=1))}}
        ),
        f"the fault of {FIRST} ends at {stamp(CUTOFF + timedelta(seconds=1))}, after its "
        f"session's cancel cutoff at {stamp(CUTOFF)}",
    ),
}


@pytest.mark.parametrize("name", REFUSED)
def test_a_drill_blob_that_names_a_fault_wrongly_is_refused_saying_why(name: str) -> None:
    data, said = REFUSED[name]
    with pytest.raises(ValueError) as refused:
        read_drill(data)
    assert said in str(refused.value)


def test_an_end_at_the_cancel_cutoff_itself_is_read() -> None:
    at_cutoff = blob({FIRST: {"fault": "lose_confirmation", "until": stamp(CUTOFF)}})
    assert read_drill(at_cutoff).cancels[FIRST] == CancelUntil(
        CancelFault.LOSE_CONFIRMATION, CUTOFF
    )


@pytest.mark.parametrize(
    "until",
    [
        END.replace(tzinfo=None),
        END.astimezone(timezone(timedelta(hours=-5))),
        "2026-11-03T20:48:00Z",
    ],
)
def test_a_cancel_faults_end_is_a_utc_time(until: object) -> None:
    with pytest.raises(ValueError, match="not a UTC time"):
        CancelUntil(CancelFault.LOSE_REQUEST, until)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="nothing that happens to a cancel"):
        CancelUntil("lose_request", END)  # type: ignore[arg-type]


# The simulator's end


def faulted(fault: object = None) -> SendWorld:
    """A resting pair whose first leg's cancel meets `fault` at the simulated broker, if any."""
    faults = Faults() if fault is None else Faults(cancels={FIRST: fault})  # type: ignore[dict-item]
    made = SendWorld(CLOSES, faults=faults)
    made.ready(DECIDED, PAIR)
    assert made.send_stage().halt is None
    return made


@pytest.mark.parametrize("fault", list(CancelFault))
@pytest.mark.parametrize("step", [-1, 0])
def test_a_cancel_fault_acts_until_its_end_and_not_from_it(fault: CancelFault, step: int) -> None:
    made = faulted(CancelUntil(fault, END))
    made.clock.at = END + timedelta(microseconds=step)
    broker = made.broker()
    if step == 0:
        # From the end on, the cancel takes the ordinary path and lands.
        ack = broker.cancel("sim-o-1")
        assert ack.order is not None and str(ack.order.state) == "cancelled"
        return
    if fault is CancelFault.REFUSE:
        ack = broker.cancel("sim-o-1")
        assert ack.outcome is Outcome.REJECTED
        assert ack.order is not None and str(ack.order.state) == "working"
        return
    with pytest.raises(BrokerUnavailable):
        broker.cancel("sim-o-1")
    if fault is CancelFault.LOSE_CONFIRMATION:
        # Its lookups are lost too until the end, and from it the lookup shows the cancel landed.
        with pytest.raises(BrokerUnavailable):
            made.broker().lookup("sim-o-1")
        made.clock.at = END
    # A lost answer still landed the cancel, and a lost request did not.
    landed = made.broker().lookup("sim-o-1").order
    assert landed is not None
    assert str(landed.state) == ("working" if fault is CancelFault.LOSE_REQUEST else "cancelled")


@pytest.mark.parametrize("fault", [CancelFault.LOSE_REQUEST, CancelFault.LOSE_CONFIRMATION])
def test_a_fault_with_no_end_acts_at_any_time(fault: CancelFault) -> None:
    made = faulted(fault)
    made.clock.at = CLOSE
    with pytest.raises(BrokerUnavailable):
        broker = made.broker()
        broker.cancel("sim-o-1")


def test_a_lookup_of_an_order_no_fault_names_is_answered() -> None:
    made = faulted(CancelUntil(CancelFault.LOSE_CONFIRMATION, END))
    made.clock.at = DECIDED
    assert str(made.broker().lookup("sim-o-2").order.state) == "working"  # type: ignore[union-attr]


# Shadow's builder


def shadow(made: SendWorld, *, strict: bool = True) -> execution_worker._Shadow:
    """Shadow's builder over the world's own simulated broker, as `_brokers` makes it."""

    def build(at: datetime, faults: Faults):
        made.faults = faults
        return made.broker()

    built = execution_worker._Shadow(build, made.storage(), drill_faults_key(DEPLOYMENT, made.run))
    return built if strict else built.lenient()


def drilled(made: SendWorld, data: bytes) -> BlobRef:
    key = drill_faults_key(DEPLOYMENT, made.run)
    made.store.put(key, data)
    return BlobRef(key, sha256_of(data))


def test_an_absent_drill_blob_names_no_fault_and_nothing_in_a_header() -> None:
    made = faulted()
    for strict in (True, False):
        broker, ref = shadow(made, strict=strict).drilled(DECIDED)
        assert ref is None and made.faults == Faults()
        assert broker.cancel("sim-o-2").order is not None


def test_a_drill_blob_shapes_the_broker_and_is_named_by_its_hash() -> None:
    made = faulted()
    ref = drilled(made, blob())
    broker, found = shadow(made).drilled(DECIDED)
    assert found == ref
    with pytest.raises(BrokerUnavailable):
        broker.cancel("sim-o-1")
    # The other leg is no order the blob names.
    assert str(broker.cancel("sim-o-2").order.state) == "cancelled"  # type: ignore[union-attr]
    named: list[BlobRef] = []
    assert broker_at(shadow(made), DECIDED, named.append) is not None
    assert named == [ref]


@pytest.mark.parametrize("data", [b"{", blob(format=3), b"[" * 100_000 + b"]" * 100_000])
def test_a_bad_drill_blob_halts_a_decision_and_never_the_kill_switch(data: bytes) -> None:
    made = faulted()
    key = drilled(made, data).key
    with pytest.raises(Halt) as halted:
        shadow(made).drilled(DECIDED)
    assert halted.value.reason.startswith(
        f"{key} holds no drill shadow's simulated broker can take, since "
    )
    assert halted.value.reason.endswith(
        "each later decision of this run halts on it, the kill switch still cancels with no "
        "fault, and the next run reads a blob of its own"
    )
    # The kill switch's builder cancels with no fault, and names nothing.
    broker, ref = shadow(made, strict=False).drilled(DECIDED)
    assert ref is None and made.faults == Faults()
    assert str(broker.cancel("sim-o-1").order.state) == "cancelled"  # type: ignore[union-attr]


def test_a_blob_written_while_the_worker_runs_reaches_its_next_build() -> None:
    made = faulted()
    built = shadow(made)
    assert built.drilled(DECIDED)[1] is None and made.faults == Faults()
    ref = drilled(made, blob())
    assert built.drilled(DECIDED)[1] == ref
    assert made.faults == read_drill(blob())


@pytest.mark.parametrize("error", [Halt, RuntimeError])
def test_a_store_that_does_not_answer_halts_a_decision_and_never_the_kill_switch(
    monkeypatch, error: type[Exception]
) -> None:
    """A store's outage halts, and an error of any other kind stops no cancel either."""
    made = faulted()
    drilled(made, blob())
    storage = made.storage()

    def unanswered(key: str) -> bytes | None:
        raise error(f"the store did not answer a read of {key}")

    monkeypatch.setattr(storage, "find_blob", unanswered)
    key = drill_faults_key(DEPLOYMENT, made.run)
    strict = execution_worker._Shadow(lambda at, f: made.broker(), storage, key)
    with pytest.raises(error, match="the store did not answer"):
        strict.drilled(DECIDED)
    seen: list[Faults] = []

    def build(at: datetime, faults: Faults):
        seen.append(faults)
        return made.broker()

    broker, ref = execution_worker._Shadow(build, storage, key).lenient().drilled(DECIDED)
    assert ref is None and seen == [Faults()]


def test_the_send_stage_names_the_drill_blob_that_shaped_its_broker() -> None:
    made = SendWorld(CLOSES)
    made.ready(DECIDED, PAIR)
    ref = drilled(made, blob())
    result = made.send_stage(made.sender(brokers=shadow(made)))
    assert result.halt is None, result.halt
    assert result.header.inputs[ref.key] == ref.sha256


def test_a_builder_that_reads_no_drill_names_nothing() -> None:
    named: list[BlobRef] = []
    assert broker_at(lambda at: "broker", DECIDED, named.append) == "broker"  # type: ignore[arg-type,return-value]
    assert named == []


@pytest.mark.parametrize("mode", [Mode.PAPER, Mode.LIVE, Mode.BACKTEST])
def test_no_mode_but_shadow_reads_the_drill_key(monkeypatch, mode: Mode) -> None:
    """Paper and live build no simulator, and a backtest takes its faults by hand."""

    def read(*args: object) -> object:
        raise AssertionError("the faults blob was read")

    monkeypatch.setattr(execution_worker, "_drilled", read)
    made = SendWorld(CLOSES)
    from ithildinruntime.adapters import FolderStore

    store = FolderStore.__new__(FolderStore) if mode is Mode.BACKTEST else made.store
    monkeypatch.setattr(execution_worker.SimulatedAccount, "load", lambda *a: made.log)
    built = execution_worker._brokers(
        mode,
        store,  # type: ignore[arg-type]
        made.storage(),
        ACCOUNT,
        made.clock,  # type: ignore[arg-type]
        DEPLOYMENT,
        "2026-11-03",
        Faults(),
    )
    if mode is Mode.BACKTEST:
        assert not isinstance(built, Halt | execution_worker._Shadow)
        made.at, made.run = DECIDED, "2026-11-03"
        broker_at(built, DECIDED, lambda ref: pytest.fail(f"named {ref}"))
    else:
        assert isinstance(built, Halt)


def test_shadow_builds_through_the_drill_blob() -> None:
    made = SendWorld(CLOSES)
    from unittest import mock

    with mock.patch.object(execution_worker.SimulatedAccount, "load", lambda *a: made.log):
        built = execution_worker._brokers(
            Mode.SHADOW,
            made.store,  # type: ignore[arg-type]
            made.storage(),
            ACCOUNT,
            made.clock,  # type: ignore[arg-type]
            DEPLOYMENT,
            "2026-11-03",
            Faults(),
        )
    assert isinstance(built, execution_worker._Shadow)
    assert built._key == "runs/" + DEPLOYMENT + "/2026-11-03/drills/faults.json"
    assert built._strict and not built.lenient()._strict


# The drill, run in a backtest


def entries(made: SendWorld) -> list[object]:
    return [record_of(entry) for entry in made.account._held().journal.read()]


def pull(made: SendWorld, body: bytes) -> None:
    made.store.put(kill_switch_key(ACCOUNT), body)


def switch(made: SendWorld) -> KillSwitch:
    return KillSwitch(
        made.account,
        shadow(made, strict=False),
        made.store,  # type: ignore[arg-type]
        made.storage(),
        made.clock,  # type: ignore[arg-type]
        decisions=(DECIDED,),
        deployment=DEPLOYMENT,
        run=made.run,
        release=made.release,
        config_hashes=dict(made.hashes),
        closed=False,
    )


def test_the_drill_pages_a_cancel_left_unconfirmed_late_and_settles_it_at_the_faults_end(
    monkeypatch,
) -> None:
    """The steps of the runbook's drill, on a backtest's clock.

    The owner writes the blob once the order rests, and pulls. The pass sends
    one cancel, which lands with its answer lost, and its lookups fail, so the
    pass halts saying its cancels are not done. Past the deadline it also pages
    the late cancel. From the fault's end, the pass's lookup settles the order
    and the pass is done, with no second pull and no cancel sent again.
    """
    made = faulted()
    ref = drilled(made, blob())
    calls = watch_cancels(monkeypatch)
    pull(made, b'{"pulled": "drill"}')
    stage = switch(made)
    sent = made.clock.at
    for at in (sent, sent + CANCEL_LIMIT):
        made.clock.at = at
        with pytest.raises(Halt) as halted:
            stage(lambda: None)
        assert not isinstance(halted.value, Overdue)
        assert halted.value.reason.startswith(
            f"the kill switch's cancels are not done: the cancel of {FIRST} is unsettled though "
            f"the broker no longer lists it: the lookup of {FIRST} by the broker's sim-o-1 failed"
        )
    assert made.states() == {FIRST: "CancelSent", SECOND: "Cancelled"}
    assert done_entries(made) == []
    # Past the deadline the late page joins the fault, and before the end nothing settles it.
    for at in (sent + CANCEL_LIMIT + timedelta(microseconds=1), END - timedelta(microseconds=1)):
        made.clock.at = at
        with pytest.raises(Overdue) as late:
            stage(lambda: None)
        ((name, reason),) = late.value.late
        assert name == FIRST
        assert f"past its deadline of {sent + CANCEL_LIMIT:%Y-%m-%d %H:%M:%S} UTC" in reason
        assert late.value.fault is not None
    # Every read of the open orders the pass stored names the faults blob that shaped its broker.
    reads = [
        e.ref.key
        for e in entries(made)
        if isinstance(e, ReadEntry) and e.stage == SWITCH_STAGE and "-orders-" in e.ref.key
    ]
    assert reads
    for key in reads:
        header = decode_output(made.storage().read_blob(key), OrdersRead).header
        assert header.inputs[ref.key] == ref.sha256
    # From the fault's end, the lookup settles the cancel and the pass is done.
    made.clock.at = END
    assert stage(lambda: None) is True
    assert made.states() == {FIRST: "Cancelled", SECOND: "Cancelled"}
    assert len(done_entries(made)) == 1
    # One cancel of each leg went out, and none was sent again.
    assert sorted(calls) == ["sim-o-1", "sim-o-2"]
    assert made.clock.at < CUTOFF


def done_entries(made: SendWorld) -> list[SwitchDoneEntry]:
    return [e for e in entries(made) if isinstance(e, SwitchDoneEntry)]


def sync_drill(ends: datetime) -> tuple[list[tuple[datetime, str]], list[tuple[datetime, str]]]:
    """Run the runbook's sync drill with the fault ending at `ends`, and give each pass's result
    and each page, both by the time they came. The thread runs until close−4, after which every
    pass skips."""
    made = faulted()
    paged: list[tuple[datetime, str]] = []
    watch = SyncWatch(lambda alarm: paged.append((made.clock.at, alarm.reason)), "one", "step")
    one = SyncPass(
        made.account,
        shadow(made, strict=False),
        made.storage(),
        made.clock,  # type: ignore[arg-type]
        decisions=(DECIDED,),
        deployment=DEPLOYMENT,
        run=made.run,
        release=made.release,
        config_hashes=dict(made.hashes),
    )
    first = DECIDED + timedelta(seconds=60)
    made.clock.at = first
    told: list[tuple[datetime, str]] = []

    def elapsed() -> float:
        return (made.clock.at - first).total_seconds()

    def wait(seconds: float) -> bool:
        for _ in range(int(seconds)):
            made.clock.at += timedelta(seconds=1)
            if made.clock.at == WRITTEN:
                drilled(made, fills_blob(until=stamp(ends)))
            watch.tick(elapsed())
        return made.clock.at >= CLOSE - timedelta(minutes=4)

    def passed(ending) -> str:
        at = made.clock.at
        try:
            said = one(ending)
        except Halt as halt:
            told.append((at, f"halted: {halt.reason}"))
            raise
        told.append((at, said))
        return said

    watch.tick(elapsed())
    SyncThread(passed, watch, wait=wait, ending=lambda: False).run()
    assert made.states() == {FIRST: "Acknowledged", SECOND: "Acknowledged"}
    return told, paged


# The last moment the runbook lets the owner write the drill's blob.
WRITTEN = CLOSE - timedelta(minutes=17)


def test_the_sync_drill_pages_while_the_fills_fail_and_stops_at_the_faults_end() -> None:
    """#581: the runbook's drill of the sync thread's alarm, on a backtest's clock.

    The owner writes a format 2 blob, once a pass has finished, that fails
    every read of the fills until close−8, as the runbook's steps say. Each
    pass from the write halts on the broker's answer, so none finishes, and
    the alarm pages within 7 minutes of the write, which is no more than 6
    minutes from the last finished pass and one interval. From close−8 the
    reads answer, a pass finishes, and the pages stop.
    """
    ends = CLOSE - timedelta(minutes=8)
    told, paged = sync_drill(ends)
    written = WRITTEN
    assert all(said == "quiet" for at, said in told if at < written or at >= ends)
    assert all("the broker's fills failed" in said for at, said in told if written <= at < ends)
    last = max(at for at, said in told if at < written)
    # The first page names the halt and comes 6 minutes after the last finished pass, within 7
    # minutes of the write, and the pages stop once a pass finishes at the fault's end.
    assert paged and last + timedelta(seconds=ALARM_AFTER) <= paged[0][0]
    assert paged[0][0] <= written + timedelta(seconds=ALARM_AFTER + INTERVAL)
    assert "The last pass halted: the broker's fills failed with TimeoutError" in paged[0][1]
    assert max(at for at, _ in paged) <= ends


def test_the_sync_drill_tells_a_thread_that_recovered_from_one_that_did_not() -> None:
    """The runbook's last step counts the thread's own alarm lines from close−6 to close−4. A
    thread that recovered at the fault's end sends none there, and one whose reads still fail
    sends its alarm each minute, which the forwarder's 15-minute hold keeps off the phone."""
    window = (CLOSE - timedelta(minutes=6), CLOSE - timedelta(minutes=4))
    for ends, sent in ((CLOSE - timedelta(minutes=8), False), (CLOSE, True)):
        _, paged = sync_drill(ends)
        inside = [at for at, _ in paged if window[0] <= at < window[1]]
        assert bool(inside) is sent, (ends, paged)
