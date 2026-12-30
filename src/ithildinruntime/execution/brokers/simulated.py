"""The simulated broker a backtest and shadow trade through, written to `core.Broker`.

docs/architecture/05-building-blocks.md's `### One simulator serves backtest and
shadow` says what it is for. It is an adapter of the platform's own, with one
fill rule by order type and no branch on a mode or a test.

- **A market-on-close order at `cls`** rests when it comes at or before its
  session's close, and is rejected after it. It fills whole at that session's
  official close, at the first call after it that reads a price and finds that
  one. Until then it is working, and it can be cancelled up to the close itself.
- **A market order for the day fills whole at once**, in the call that takes
  it, a buy at the ask and a sale at the bid of the quote in the snapshot of
  its decision. `core.quote_faults` judges that quote at the decision time, so
  a backtest's fills do not move with its clock. A snapshot with no quote of
  the instrument and a quote with a fault are each a rejection naming why, and
  never an exception. The gate halts on both first. Its mark halts on a quote
  with a fault, and on a missing quote before the close. At the close, its halt
  on a market order with no quote halts on the missing quote.
  Under `reject_later` or `fill_none` it rests instead, and it never fills at a
  close. One on its way is judged as it arrives. It is missed when it arrives
  past its close, under another decision's prices, or with a quote that is
  missing or has a fault, and otherwise it fills. A read of the orders reads no
  price, so it leaves one of its own decision that arrives before its close on
  its way, as the last item says.
- **Any other order is rejected.**
- **A contract-suite run's order trades on the prices of the decision it read.**
  Its id carries the run's start where a decision's time goes, so an order is
  of these prices where that time is the decision's, or, for a suite order, a
  time in the decision's session at or after it.
- **It moves only forward.** A call whose clock reads before the log's newest
  call, or before the decision its prices are of, halts.
- **No clock and no price stops a cancel, or a read of the orders**, as the
  charter's risk engineer vetoes a check on input that can stop a cancel. Neither
  reads a price. A cancel is judged by the clock, or by the log's newest call
  where the clock gives no UTC time. `open_orders`, `orders`, `lookup` and
  `find_order` give the log as it stands where the clock would halt them.

Every call reads the log forward. Every call but a cancel then does what is due:
what a fault has someone do to the account, an order that arrives late, a
rejection that comes later, and the closes. A read of the orders leaves each close
that needs a price, and each market order on its way that needs its quote, to the
next call that reads one. A call then does its own part, stores one blob where anything changed, and
answers. Where its create fails, nothing this
process remembers has changed, and the next call finds whether the blob landed.
One whose number another call took starts over on what it then reads. A read of
the log the store does not answer is tried again until 20 seconds after the call
began. A submit past those 20 seconds stores nothing and is `not_sent`, and so
is one past the order's last moment where a read was refused while it waited,
since its checks were read before the wait. One that is late with no read
refused is answered as any other, which may reject it. No such test stops a
cancel or a read.

Where shadow hands it the process's request budget, each call takes one token
before it does anything, since the simulated account answers each list in one
page. A call held back reaches nothing: a submit or a cancel is `not_sent`,
and a read raises `BrokerUnavailable` naming `HeldBack`. A backtest hands it no
budget, whose wait would run in real time.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from functools import partial

from ithildinruntime.core import (
    READ_LIMIT,
    SUITE,
    AccountSettings,
    Ack,
    BlobStore,
    BrokerOrder,
    BrokerState,
    BrokerUnavailable,
    CashRead,
    Clock,
    ClockRead,
    Fill,
    FillBasis,
    FillsRead,
    FoundOrder,
    Halt,
    InstrumentId,
    OrderIntent,
    OrdersRead,
    OrderType,
    Outcome,
    PositionsRead,
    Quote,
    ReceivedPage,
    RecordsRead,
    Session,
    StoreError,
    TimeInForce,
    encode,
    error_name,
    exact_total,
    exceeds_places,
    load_sessions,
    places,
    quote_faults,
    read_order_id,
    require_utc,
)
from ithildinruntime.core.budget import Budget, HeldBack, forget, last_moment

from .faults import (
    CancelFault,
    CancelUntil,
    EditCash,
    EditOrder,
    EditPosition,
    Faults,
    FillPart,
    ForeignOrder,
    Late,
    OrderFault,
    ReadFault,
)
from .log import (
    SimClose,
    SimEdit,
    SimEvents,
    SimOrder,
    SimState,
    SimulatedAccount,
    after,
    ended,
)
from .prices import Prices

__all__ = ["REASON_LIMIT", "SimulatedBroker", "refusal"]

_ZERO = Decimal(0)
_SHARE_PLACES = places(OrderIntent, "qty")
_PRICE_PLACES = places(Fill, "price")
_CONTENDED = "contended_log"
# How many times a call starts over on a number another call took.
_STARTS_OVER = 100
# The seconds a call's token may take, as Alpaca's adapter's `CALL_DEADLINE`, which
# tests/test_request_budget.py holds it to. A submit places no order later than that after it began.
CALL_TIME = 20.0
# The longest reason a rejection gives, so its answer stays well inside the journal's raw limit,
# past which the order path reads an answer as in doubt. A quote's faults quote what it received.
REASON_LIMIT = 4096
_TAKEN = frozenset(
    {(OrderType.MARKET_ON_CLOSE, TimeInForce.CLS), (OrderType.MARKET, TimeInForce.DAY)}
)


def refusal(order: OrderIntent | SimOrder, at: datetime, close: datetime) -> str | None:
    """Why the account takes no such order at `at`, or `None` for one it takes."""
    if (order.type, order.time_in_force) not in _TAKEN:
        return f"no {order.type} order is taken for {order.time_in_force}"
    if not order.qty.is_finite() or exceeds_places(order.qty, _SHARE_PLACES):
        return f"{order.qty} is no number of shares at {_SHARE_PLACES} places"
    if order.qty == 0:
        return "the order is for zero shares"
    if at > close:
        return f"it came at {_time(at)}, after its session's close at {_time(close)}"
    return None


# A call's events, and what reads its answer once they are stored.
type _Done[R] = tuple[SimEvents, Callable[[], R]]
# The cancel faults under which the cancel lands and its answer is lost.
_LOSES_ANSWER = frozenset({CancelFault.LOSE_ANSWER, CancelFault.LOSE_CONFIRMATION})
# The reads that tell a cancel what there is to cancel.
_OF_ORDERS = frozenset({"open_orders", "orders", "lookup"})


class _Unpriced(Exception):
    """A price this call needs and has not read, which it reads with the log let go.

    `session` is the session of a close, and `None` for the decision's quote.
    """

    def __init__(self, instrument: InstrumentId, session: date | None, why: str) -> None:
        super().__init__(why)
        self.asked = instrument, session
        self.why = why


class _TooLate(Exception):
    """A submit whose wait went past the time its order could still be placed."""


class SimulatedBroker:
    """One decision's broker over one account's log.

    `log` is the worker's own, kept across decisions, and `prices` are the
    decision's. So no method of `Broker` gains an argument.
    """

    def __init__(
        self,
        log: SimulatedAccount,
        clock: Clock,
        prices: Prices,
        faults: Faults,
        budget: Budget | None = None,
    ) -> None:
        self._log = log
        self._clock = clock
        self._prices = prices
        self._faults = faults
        self._budget = budget
        # Each close and quote this decision's prices gave, so none is read while the log is held.
        self._read_closes: dict[tuple[InstrumentId, date], Decimal | None] = {}
        self._read_quotes: dict[InstrumentId, Quote | None] = {}

    @staticmethod
    def open(store: BlobStore, account: str, cash: Decimal) -> bool:
        """Open an account flat with `cash`, which no other call does, and say whether it wrote.

        It is safe to repeat: `SimulatedAccount.open` says how.
        """
        return SimulatedAccount.open(store, account, cash)

    @staticmethod
    def holds(store: BlobStore, account: str, number: int) -> bool:
        """Whether account `account`'s log holds its call `number`, which an opening checks."""
        return SimulatedAccount.holds(store, account, number)

    @staticmethod
    def past_opening(store: BlobStore, account: str) -> bool:
        """Whether account `account`'s log holds any call after its call 1."""
        return SimulatedAccount.past_opening(store, account)

    @property
    def alias(self) -> str:
        return self._log.account

    # The calls that move the account

    def submit(self, intent: OrderIntent) -> Ack:
        fault = self._faults.orders.get(intent.client_order_id)

        def enter(now: datetime, events: SimEvents) -> _Done[Ack]:
            if fault is OrderFault.REJECT:
                return events, lambda: _rejected("the account takes no order under this name", now)
            entered = _changed(intent, fault)
            events, answer = self._enter(entered, events, now, fault)
            if fault is OrderFault.DUPLICATE:
                events, answer = self._enter(entered, events, now, fault)
            return events, lambda: self._answered(intent, fault, answer)

        began, refusals = self._log.began(), self._log.refusals()
        if not self._spent("send_order", moves=True):
            return Ack(Outcome.NOT_SENT, None, None, b"", self._clock.now())
        self._counted()
        if fault is OrderFault.LOSE_REQUEST:
            raise BrokerUnavailable("request", TimeoutError)
        _, sent_at, _ = read_order_id(intent.client_order_id)
        if not self._of_these_prices(intent.client_order_id):
            raise Halt(
                f"the order {intent.client_order_id} is of the decision at {_time(sent_at)}, and "
                f"the prices of account {self.alias} are of {_time(self._prices.decision_at)}"
            )
        try:
            return self._call(enter, began, too_late=partial(self._too_late, began, refusals))
        except _TooLate:
            return Ack(Outcome.NOT_SENT, None, None, b"", self._clock.now())

    def cancel(self, broker_order_id: str) -> Ack:
        began = self._log.began()
        if not self._spent("cancel_order", moves=True):
            return Ack(Outcome.NOT_SENT, None, None, b"", self._stamp()[0])
        self._counted()
        lost: list[type[StoreError]] = []
        while len(lost) <= _STARTS_OVER:
            with self._log.lock:
                self._log.catch_up(began)
                now, clock = self._stamp()
                order = self._log.orders.get(broker_order_id)
                if order is None:
                    return _rejected("the account holds no such order", now)
                fault = self._cancel_fault(order, now)
                if fault is CancelFault.LOSE_REQUEST:
                    raise BrokerUnavailable("answer", TimeoutError)
                if fault is CancelFault.REFUSE:
                    return _found(order, now, Outcome.REJECTED)
                if order.state is not BrokerState.WORKING or (clock or now) > _close_of(order):
                    return _found(order, now, Outcome.REJECTED)
                close = SimClose(broker_order_id, BrokerState.CANCELLED, now, None, None)
                taken = self._log.append(SimEvents(closed=(close,)), now, clock)
                if taken is None:
                    if fault in _LOSES_ANSWER:
                        raise BrokerUnavailable("answer", TimeoutError)
                    return _found(self._log.orders[broker_order_id], now)
            lost.append(taken)
        raise BrokerUnavailable(_CONTENDED, lost[-1])

    def _stamp(self) -> tuple[datetime, datetime | None]:
        """The later of the clock and the log's newest call, and the clock's own reading.

        It is the time of a call the clock does not stop, and `None` stands for a
        clock that gives no UTC time.
        """
        clock: datetime | None = None
        try:
            read: object = self._clock.now()
            if isinstance(read, datetime) and read.utcoffset() == timedelta(0):
                clock = read
        except Exception:
            # A clock that gives no time stops no cancel and no read of the orders.
            read = None
        seen = [at for at in (clock, self._log.at) if at is not None]
        if not seen:
            # An account with no call but its opening holds no order.
            raise Halt(f"the simulated account {self.alias}'s clock reads {read!r}, no UTC time")
        return max(seen), clock

    # The reads

    def positions(self) -> PositionsRead:
        now, state, short = self._read("positions", lambda log: log.account_now)
        held = _cut(sorted(state.positions.items()), short)
        body = encode({instrument: f"{shares:f}" for instrument, shares in held})
        return PositionsRead(dict(held), *_page(body, now, short))

    def open_orders(self) -> OrdersRead:
        now, state, short = self._read("open_orders", lambda log: log.account_now)
        return _orders([order.copy() for order in state.open_orders], now, short)

    def account(self) -> CashRead:
        now, state, short = self._read("account", lambda log: log.account_now)
        return CashRead(state.cash, *_page(encode({"cash": f"{state.cash:f}"}), now, short))

    def settings(self, account: CashRead, *, whitelist: bool = True) -> AccountSettings:
        """No configuration, whitelist or crypto status, which no simulated account holds.

        It takes one token, as every call does. It reads nothing of the log, so it
        moves no simulated time, and no drill's fault reaches it.
        """
        del account, whitelist
        if not self._spent("settings"):
            raise BrokerUnavailable("settings", HeldBack)
        body = encode({"configuration": None, "crypto_status": None, "whitelist": []})
        return AccountSettings(None, None, (), (ReceivedPage(body, self._clock.now()),), True)

    def fills(self, since: datetime) -> FillsRead:
        now, fills, short = self._read("fills", lambda log: tuple(log.fills))
        rows = _cut([fill for fill in fills if fill.at >= since], short)
        return FillsRead(tuple(rows), *_page(_listed(rows), now, short))

    def orders(self, since: datetime) -> OrdersRead:
        now, held, short = self._read("orders", lambda log: tuple(log.orders.values()))
        return _orders([o.copy() for o in held if o.submitted_at >= since], now, short)

    def find_order(self, intent: OrderIntent, since: datetime, mapped: object) -> FoundOrder:
        """The order under the intent's own id, which the account takes once."""
        found = self.orders(since)
        rows = tuple(o for o in found.orders if o.client_order_id == intent.client_order_id)
        answer = Outcome.ACCEPTED if rows else Outcome.NOT_FOUND
        return FoundOrder(answer, rows, found.whole, found.received[0].body)

    def lookup(self, broker_order_id: str) -> Ack:
        """The order as it stands, `accepted` with its state on the copy, or `not_found`."""
        now, order, _ = self._read("lookup", lambda log: log.orders.get(broker_order_id))
        if order is None:
            return Ack(Outcome.NOT_FOUND, None, None, _reason("no such order"), now)
        if self._cancel_fault(order, now) is CancelFault.LOSE_CONFIRMATION:
            raise BrokerUnavailable("lookup", TimeoutError)
        return _found(order, now)

    def _cancel_fault(self, order: BrokerOrder, now: datetime) -> CancelFault | None:
        """The fault on cancels of `order` that acts at `now`, its end judged by `now`."""
        named = self._faults.cancels.get(order.client_order_id or "")
        return named.acting(now) if isinstance(named, CancelUntil) else named

    def activities(self, since: datetime) -> RecordsRead:
        """No record: the simulated account books none, as Alpaca's paper account books none."""
        now, _, short = self._read("activities", lambda log: None)
        return RecordsRead((), *_page(b"[]", now, short))

    def clock(self) -> ClockRead:
        """The platform's own clock, so on shadow the comparison reads no offset."""
        if not self._spent("clock"):
            raise BrokerUnavailable("clock", HeldBack)
        now = self._clock.now()
        return ClockRead.measured(now, now, 0, (ReceivedPage(now.isoformat().encode(), now),))

    def _read[R](
        self, name: str, part: Callable[[SimulatedAccount], R]
    ) -> tuple[datetime, R, bool]:
        """Do what is due and give a part of the account, and whether a fault cuts it short."""
        log = self._log
        began = log.began()
        if not self._spent(name):
            raise BrokerUnavailable(name, HeldBack)
        self._counted()
        with log.lock:
            log.reads[name] = log.reads.get(name, 0) + 1
            fault = self._faults.reads.get((name, log.reads[name]))
        until = self._faults.reads_until.get(name)
        if fault is ReadFault.FAILS or (until is not None and self._clock.now() < until):
            raise BrokerUnavailable(name, TimeoutError)
        now, found = self._call(
            lambda now, events: (events, lambda: (now, part(log))), began, name in _OF_ORDERS
        )
        return now, found, fault is ReadFault.SHORT

    # What every call does around its own part

    def _spent(self, name: str, *, moves: bool = False) -> bool:
        """Take the call's one token where a budget is handed in, saying whether it came."""
        forget()
        if self._budget is None:
            return True
        try:
            self._budget.take(name, CALL_TIME, moves=moves)
        except HeldBack:
            return False
        return True

    def _counted(self) -> None:
        with self._log.lock:
            self._log.calls += 1

    def _call[R](
        self,
        work: Callable[[datetime, SimEvents], _Done[R]],
        began: float | None,
        of_orders: bool = False,
        too_late: Callable[[datetime], bool] | None = None,
    ) -> R:
        """Do what is due and then `work`, store both as one call, and answer.

        `began` is when the call began, which the log's reads are tried again from.
        `too_late` is a submit's, which stores nothing once it says so at the call's time.

        `work` gives every event of the call and what reads its answer once they
        are stored. A close or a quote it needs is read with the log let go, so a price that
        is slow holds no other call.
        """
        lost: list[type[StoreError]] = []
        while len(lost) <= _STARTS_OVER:
            try:
                with self._log.lock:
                    now, due = self._due(of_orders, began)
                    if too_late is not None and too_late(now):
                        raise _TooLate
                    events, answer = work(now, due)
                    changed = events != SimEvents()
                    taken = self._log.append(events, now, now) if changed else None
                    if taken is None:
                        return answer()
                lost.append(taken)
            except _Unpriced as unpriced:
                instrument, session = unpriced.asked
                try:
                    if session is None:
                        self._read_quotes[instrument] = self._prices.quote(instrument)
                    else:
                        self._read_closes[instrument, session] = self._prices.close(
                            instrument, session
                        )
                except Halt as halt:
                    raise Halt(f"{unpriced.why}: {halt.reason}") from None
        raise BrokerUnavailable(_CONTENDED, lost[-1])

    def _too_late(self, began: float | None, refusals: int, now: datetime) -> bool:
        """Whether a submit's wait carried it past its order's last moment, or past `CALL_TIME`.

        The order path read the switches, the halts and the quote's age before this call,
        and nothing reads them again. `refusals` were counted as the call began, so one more
        says the wait was for S3, in this call or in one that held the log ahead of it.
        """
        last = last_moment()
        waited = self._log.refusals() > refusals
        return (waited and last is not None and now > last) or self._log.lasted(began) > CALL_TIME

    def _close_price(self, instrument: InstrumentId, session: date, why: str) -> Decimal | None:
        """A session's close as this decision's prices give it, read ahead of the log's lock."""
        if (instrument, session) not in self._read_closes:
            raise _Unpriced(instrument, session, why)
        return self._read_closes[instrument, session]

    def _quote(self, instrument: InstrumentId) -> Quote | None:
        """The decision's quote of an instrument, unjudged, read ahead of the log's lock."""
        if instrument not in self._read_quotes:
            why = f"the simulated account {self.alias} cannot read the quote of its order"
            raise _Unpriced(instrument, None, why)
        return self._read_quotes[instrument]

    def _now(self) -> datetime:
        """The clock's time, or a halt where it is none this account can go on from."""
        log = self._log
        try:
            now = require_utc(f"the simulated account {self.alias}'s clock", self._clock.now())
        except Halt:
            raise
        except Exception as error:
            raise Halt(
                f"the simulated account {self.alias}'s clock raised {error_name(error)}"
            ) from None
        for what, at in (("newest call", log.at), ("prices' decision", self._prices.decision_at)):
            if at is not None and now < at:
                raise Halt(
                    f"the clock reads {_time(now)}, before the simulated account {self.alias}'s "
                    f"{what} at {_time(at)}"
                )
        return now

    def _due(self, of_orders: bool, began: float | None) -> tuple[datetime, SimEvents]:
        """The call's time, and every event that comes before the call's own."""
        log = self._log
        # The log first, since another process can store a call while the clock is read.
        log.catch_up(began)
        try:
            now = self._now()
        except Halt:
            if not of_orders:
                raise
            return self._stamp()[0], SimEvents()
        events = SimEvents()
        for count in sorted(self._faults.events):
            if count <= log.calls and count not in log.fired:
                edit = self._edit(count, after(log.account_now, events), events, now)
                events = replace(events, edits=(*events.edits, edit))
        events = self._arrivals(events, now, of_orders)
        return now, self._closes(events, now, of_orders)

    def _edit(self, count: int, state: SimState, events: SimEvents, now: datetime) -> SimEdit:
        """What someone did to the account by hand, as the part it left."""
        event = self._faults.events[count]
        match event:
            case EditCash(by):
                cash = exact_total("the simulated cash", (state.cash, by))
                return SimEdit(count, cash, None, None, None)
            case EditPosition(instrument, by):
                held = state.positions.get(instrument, _ZERO)
                shares = exact_total(f"the simulated position in {instrument}", (held, by))
                return SimEdit(count, None, instrument, shares, None)
            case EditOrder(broker_order_id, qty):
                for order in state.open_orders:
                    if order.id == broker_order_id:
                        return SimEdit(count, None, None, None, replace(order, qty=qty))
                raise Halt(f"the fault at call {count} edits {broker_order_id}, which is not open")
            case ForeignOrder(instrument, qty, client_order_id):
                intent = OrderIntent(
                    "", "", instrument, qty, OrderType.MARKET_ON_CLOSE, TimeInForce.CLS
                )
                if why := refusal(intent, now, self._session.close):
                    raise Halt(f"the fault at call {count} places an order that is refused: {why}")
                # No decision sent it, so no price says what one had read.
                order = replace(self._order_of(intent, now, False), client_order_id=client_order_id)
                return SimEdit(count, None, None, None, replace(order, id=self._next_id(events)))

    def _arrivals(self, events: SimEvents, now: datetime, of_orders: bool) -> SimEvents:
        """Each order on its way whose call has come, placed or missed.

        A market order of this decision needs its quote to arrive, so a read of the
        orders, which reads no price, leaves it on its way to the next call that
        reads one.
        """
        log = self._log
        for order in log.account_now.delayed:
            name = order.client_order_id or ""
            fault = self._faults.orders.get(name)
            later = fault.calls if isinstance(fault, Late) else 0
            # One read back from the log counts from this process's first call.
            if log.calls < log.due.setdefault(name, log.calls - 1 + later):
                continue
            if refusal(order, now, _close_of(order)) is not None:
                events = replace(events, missed=(*events.missed, name))
                continue
            if order.type is OrderType.MARKET:
                if not self._of_these_prices(name):
                    events = replace(events, missed=(*events.missed, name))
                    continue
                if of_orders:
                    continue
                if self._unfilled(order) is not None:
                    events = replace(events, missed=(*events.missed, name))
                    continue
            placed = replace(order, id=self._next_id(events), submitted_at=now)
            events = replace(events, placed=(*events.placed, placed))
            if order.type is OrderType.MARKET:
                events = self._filled(placed, events, now, fault)
        return events

    def _closes(self, events: SimEvents, now: datetime, of_orders: bool) -> SimEvents:
        """Each open order that ends now: rejected later, filled at its close, or expired."""
        for order in after(self._log.account_now, events).open_orders:
            close = self._close(order, events, now, of_orders)
            if close is not None:
                events = replace(events, closed=(*events.closed, close))
        return events

    def _close(
        self, order: SimOrder, events: SimEvents, now: datetime, of_orders: bool
    ) -> SimClose | None:
        closed = _close_of(order)
        fault = self._faults.orders.get(order.client_order_id or "")
        if fault is OrderFault.REJECT_LATER:
            return SimClose(order.id or "", BrokerState.REJECTED, now, None, None)
        if now <= closed:
            return None
        if fault is OrderFault.FILL_NONE or order.type is OrderType.MARKET:
            # A market order fills as it is taken, so one still working at its close never fills.
            return SimClose(order.id or "", BrokerState.EXPIRED, closed, None, None)
        if of_orders:
            return None
        why = (
            f"the simulated account {self.alias}'s order {order.id} is past its close and has no "
            "price"
        )
        price = self._close_price(order.instrument, order.session, why)
        if price is None:
            return None
        qty = order.qty
        if isinstance(fault, FillPart) and fault.qty < qty.copy_abs():
            qty = fault.qty.copy_sign(qty)
        number = len(self._log.fills) + sum(c.fill is not None for c in events.closed) + 1
        fill = Fill(
            fill_id=f"sim-f-{number}",
            correction_id=None,
            broker_order_id=order.id or "",
            client_order_id=order.client_order_id,
            instrument=order.instrument,
            qty=qty,
            price=price,
            at_text=_time(closed),
            at=closed,
            received_at=now,
            excess_places=("price",) if exceeds_places(price, _PRICE_PLACES) else (),
            basis=FillBasis.SIGNAL_CLOSE if order.read_close else FillBasis.OFFICIAL_CLOSE,
        )
        state = BrokerState.FILLED if qty == order.qty else BrokerState.EXPIRED
        return SimClose(order.id or "", state, closed, fill, self._prices.snapshot())

    # One order as it enters

    def _enter(
        self, intent: OrderIntent, events: SimEvents, now: datetime, fault: object
    ) -> tuple[SimEvents, Ack | None]:
        """The account's own answer to one order, and what it did. A late one has no answer."""
        name = intent.client_order_id
        entering = {o.client_order_id for o in (*events.placed, *events.delayed)}
        if name in self._log.names or name in entering:
            why = f"the account already holds an order under the id {name}"
            return events, Ack(Outcome.MAY_HOLD, None, None, _reason(why), now)
        market = intent.type is OrderType.MARKET
        if isinstance(fault, Late):
            order = self._order_of(intent, now, not market and self._had_close(intent.instrument))
            return replace(events, delayed=(*events.delayed, order)), None
        if why := refusal(intent, now, self._session.close):
            return events, _rejected(why, now)
        order = self._order_of(intent, now, not market and self._had_close(intent.instrument))
        placed = replace(order, id=self._next_id(events))
        if market and (why := self._unfilled(placed)):
            return events, _rejected(why, now)
        events = replace(events, placed=(*events.placed, placed))
        if market:
            events = self._filled(placed, events, now, fault)
            (close,) = [c for c in events.closed if c.id == placed.id] or [None]
            if close is not None:
                return events, _found(ended(placed, close), now)
        return events, _found(placed, now)

    # A market order's fill

    def _unfilled(self, order: SimOrder) -> str | None:
        """Why the decision's quote fills no market order, or `None` where it can."""
        quote = self._quote(order.instrument)
        if quote is None:
            return f"the decision's snapshot holds no quote of {order.instrument}"
        decided = self._prices.decision_at
        if faults := quote_faults(quote, decided, decided):
            return f"the quote of {order.instrument} cannot be read: {'; '.join(faults)}"
        return None

    def _filled(
        self, order: SimOrder, events: SimEvents, now: datetime, fault: object
    ) -> SimEvents:
        """A market order's fill at once, a buy at the ask and a sale at the bid.

        It rests instead under `reject_later` and `fill_none`, and `fill_part`
        fills that much and expires the rest.
        """
        if fault in (OrderFault.REJECT_LATER, OrderFault.FILL_NONE):
            return events
        quote = self._quote(order.instrument)
        # `_unfilled` passed it, so both sides are prices.
        price: Decimal = quote.ask if order.qty > 0 else quote.bid  # type: ignore[union-attr,assignment]
        qty = order.qty
        if isinstance(fault, FillPart) and fault.qty < qty.copy_abs():
            qty = fault.qty.copy_sign(qty)
        number = len(self._log.fills) + sum(c.fill is not None for c in events.closed) + 1
        fill = Fill(
            fill_id=f"sim-f-{number}",
            correction_id=None,
            broker_order_id=order.id or "",
            client_order_id=order.client_order_id,
            instrument=order.instrument,
            qty=qty,
            price=price,
            at_text=_time(now),
            at=now,
            received_at=now,
            excess_places=("price",) if exceeds_places(price, _PRICE_PLACES) else (),
            basis=FillBasis.QUOTE,
        )
        state = BrokerState.FILLED if qty == order.qty else BrokerState.EXPIRED
        close = SimClose(order.id or "", state, now, fill, self._prices.snapshot())
        return replace(events, closed=(*events.closed, close))

    def _of_these_prices(self, name: str) -> bool:
        """Whether the order `name` is of the decision these prices are for.

        A contract-suite run's order is, where its run started in the decision's
        session at or after the decision, since the run reads that decision's files.
        """
        strategy, at, _ = read_order_id(name)
        decided = self._prices.decision_at
        if strategy != SUITE:
            return at == decided
        sessions = load_sessions()
        return at >= decided and sessions.opened_by(at).day == sessions.opened_by(decided).day

    @property
    def _session(self) -> Session:
        """The session of the decision these prices are for."""
        return load_sessions().opened_by(self._prices.decision_at)

    def _order_of(self, intent: OrderIntent, now: datetime, read_close: bool) -> SimOrder:
        session = self._session
        return SimOrder(
            id=None,
            client_order_id=intent.client_order_id,
            instrument=intent.instrument,
            qty=intent.qty,
            filled=_ZERO,
            type=intent.type,
            time_in_force=intent.time_in_force,
            state=BrokerState.WORKING,
            submitted_at=now,
            session=session.day,
            read_close=read_close,
        )

    def _had_close(self, instrument: InstrumentId) -> bool:
        """Whether the decision had read a close of its own session."""
        why = f"the simulated account {self.alias} cannot read the prices of its order"
        return self._close_price(instrument, self._session.day, why) is not None

    def _answered(self, intent: OrderIntent, fault: object, answer: Ack | None) -> Ack:
        """What the caller hears of an order the account has dealt with."""
        if isinstance(fault, Late) and answer is None:
            self._log.due[intent.client_order_id] = self._log.calls + fault.calls
        if answer is None or fault is OrderFault.LOSE_ANSWER:
            raise BrokerUnavailable("answer", TimeoutError)
        return answer

    def _next_id(self, events: SimEvents) -> str:
        return f"sim-o-{len(self._log.orders) + len(self._log.new(events)) + 1}"


def _close_of(order: SimOrder) -> datetime:
    return load_sessions().session(order.session).close


def _changed(intent: OrderIntent, fault: object) -> OrderIntent:
    """The order as a fault changes it on its way in, which the account's own rule then answers."""
    if fault is OrderFault.BAD_TYPE:
        # A market order at the closing auction, which is a pair the account refuses.
        return replace(intent, type=OrderType.MARKET, time_in_force=TimeInForce.CLS)
    if fault is OrderFault.BAD_QTY:
        return replace(intent, qty=_ZERO)
    return intent


def _time(at: datetime) -> str:
    """A UTC time as the codec writes one."""
    return at.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _reason(text: str) -> bytes:
    return encode({"reason": text})


def _rejected(why: str, now: datetime) -> Ack:
    if len(why) > REASON_LIMIT:
        why = f"{why[: REASON_LIMIT - 6]} (cut)"
    return Ack(Outcome.REJECTED, None, None, _reason(why), now)


def _found(order: SimOrder, now: datetime, outcome: Outcome = Outcome.ACCEPTED) -> Ack:
    copy = order.copy()
    return Ack(outcome, copy.broker_order_id, copy, encode(copy), now)


def _cut[T](rows: Sequence[T], short: bool) -> Sequence[T]:
    return rows[:-1] if short else rows


def _listed(rows: Sequence[object]) -> bytes:
    return b"[" + b",".join(encode(row) for row in rows) + b"]"


def _page(body: bytes, now: datetime, short: bool) -> tuple[tuple[ReceivedPage, ...], bool]:
    """A read's one page, and whether the read is whole."""
    return (ReceivedPage(body, now),), not short and len(body) <= READ_LIMIT


def _orders(rows: Sequence[BrokerOrder], now: datetime, short: bool) -> OrdersRead:
    kept = _cut(rows, short)
    return OrdersRead(tuple(kept), *_page(_listed(kept), now, short))
