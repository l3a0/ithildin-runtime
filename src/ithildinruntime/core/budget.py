"""The request budget: each process's share of the broker account's requests a minute (#510).

Alpaca allows each account 200 requests a minute, and a burst past it is
refused with a 429, which on a submit leaves the order in doubt. So every
process that calls the account holds a budget, and a request takes a token
from it before it leaves. docs/architecture/05-building-blocks.md's
`##### How the broker's rate limit is shared` carries the reasoning, and this
module builds it in six parts.

1. **The figures.** `LIMIT` is the documented 200. Every process's shares a
   minute, plus every bucket's tokens, add to at most `PLANNED`, 75% of it,
   at two execution instances and at three, the contract-suite run's share
   included. `planned` adds them, and `tests/test_request_budget.py` holds the
   sum. The reserve is a quarter of `LIMIT`, split evenly across the
   instances, and so is `ORDERS`. The contract-suite run takes `SUITE` in one
   bucket. During an instance refresh both VMs run, so four execution
   processes each take the share sized for two, and the sum passes the
   limit. This overlap can meet a session at any time in every environment.
   Shadow's broker is simulated, so on paper and live a 429 is a price of that.
2. **Two buckets a process, empty at its first request.** `Budget` holds one bucket for
   orders and other lookups and one for the reserve, each refilling all the
   time and holding at most `TOKENS`. A process with no reserve, the
   contract-suite run, draws both kinds on its one bucket. A wait on one
   bucket holds no lock the other needs.
3. **The bucket follows the caller.** A thread sets the reserve with
   `reserved` for the calls of a cancel or a stop, and every other request
   draws on orders. `reserving` marks a method that runs under it. Only a
   cancel waits on the reserve, since no such method submits. A read there takes a token the
   reserve holds now, or else draws on orders, so no lookup queues ahead of a
   cancel. Every cancel takes the account's lease, so one cancel at most waits
   on the reserve at a time, and it waits at most one token's refill, which
   `test_request_budget.py` holds under the 5 seconds a cancel may wait.
4. **A wait counts inside the call's deadline.** `Budget.take` is handed
   the seconds the call has left, and a request whose token would come too
   late is held back, never sent, by raising `HeldBack` before it waits. A
   request that moves the account keeps `REQUEST_TIME` after its wait, so its
   answer has the time it had before the budget. Inside `not_after(at)`, a
   request that moves the account also waits no later than `at`, which the
   order path sets to the order's last moment around each submit. The wait
   is a plain pause, which no stop ends, and it never outlasts the call's
   deadline.
5. **What the budget held back.** `held_back` gives the reason of the
   request this thread last had held back, and `forget` clears it, which an
   adapter does as each of its calls starts. So the order path can say that
   the budget held a submit or a cancel back, and the broker's breaker can
   count such a call nowhere.
6. **Two pages.** A process whose requests in a minute on either bucket pass
   `NEAR_SHARE` of that bucket's share pages once as they pass, and again only
   after they fall back. One bucket alone never reaches 75% of both shares
   together, so each bucket is counted on its own, and its page's cause is
   scoped by the process and the bucket, so the reserve's page is never held
   behind the orders bucket's. A 429 pages each time, naming the call and the
   count, under a cause scoped by the process alone, so the pager's hold
   collapses a flood.
"""

from __future__ import annotations

import bisect
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from functools import wraps

from .alarms import Alarm, Kind
from .ports import Clock

__all__ = [
    "LIMIT",
    "NEAR_SHARE",
    "ORDERS",
    "ORDERS_LANE",
    "PLANNED",
    "REQUEST_TIME",
    "RESERVE",
    "RESERVE_LANE",
    "SUITE",
    "TOKENS",
    "Budget",
    "HeldBack",
    "Share",
    "forget",
    "held_back",
    "instance_share",
    "lane",
    "planned",
    "reserved",
    "reserving",
]

# The requests a minute Alpaca documents for each account
# (https://alpaca.markets/support/usage-limit-api-calls, read 2026-12-09).
LIMIT = 200
# The most every process's shares a minute and every bucket's tokens may add to: 75% of
# `LIMIT`, since no measurement of the limit on paper exists and a 429 on a submit leaves the
# order in doubt.
PLANNED = 150
# The reserve, a quarter of `LIMIT`, and orders and other lookups, each a minute and split
# evenly across the execution instances.
RESERVE = 50
ORDERS = 60
# The contract-suite run's one bucket, a minute.
SUITE = 12
# The most tokens a bucket holds, so a burst cannot spend a minute's share in a second.
TOKENS = 4
# The share of its share at which a process's requests in a minute page, as monitoring's load
# alarms' `NEAR`, which tests/test_request_budget.py holds it to.
NEAR_SHARE = 0.75
# Seconds a request that moves the account keeps after its wait: Alpaca's adapter's connect
# timeout and read timeout together, which tests/test_request_budget.py holds it to.
REQUEST_TIME = 15.0

ORDERS_LANE = "orders"
RESERVE_LANE = "reserve"
# Seconds a request counts toward its process's minute.
_MINUTE = 60.0


@dataclass(frozen=True)
class Share:
    """A process's requests a minute: orders and other lookups, and the reserve."""

    orders: int
    reserve: int

    def __post_init__(self) -> None:
        if self.orders < 1 or self.reserve < 0:
            raise ValueError(f"a share of {self.orders} orders and {self.reserve} reserve")

    @property
    def total(self) -> int:
        return self.orders + self.reserve

    @property
    def buckets(self) -> int:
        return 2 if self.reserve else 1


def instance_share(instances: int) -> Share:
    """One execution instance's share, with `instances` sharing the account, rounded down."""
    if instances < 1:
        raise ValueError(f"{instances} execution instances share no account")
    return Share(ORDERS // instances, RESERVE // instances)


def planned(instances: int) -> int:
    """Every process's shares a minute and every bucket's tokens, with `instances` instances."""
    each = instance_share(instances)
    return instances * (each.total + each.buckets * TOKENS) + SUITE + TOKENS


class HeldBack(Exception):
    """The request budget held a request back, so no byte of it left."""


class _Local(threading.local):
    depth = 0
    held: str | None = None
    not_after: datetime | None = None


_local = _Local()


@contextmanager
def reserved() -> Iterator[None]:
    """Draw every request this thread makes inside on the reserve.

    A read inside takes a reserve token only where the reserve holds one at
    that moment, and otherwise draws on orders, so only a request that moves
    the account, which here is a cancel, waits on the reserve.
    """
    _local.depth += 1
    try:
        yield
    finally:
        _local.depth -= 1


@contextmanager
def not_after(at: datetime) -> Iterator[None]:
    """Hold back a request this thread makes inside that moves the account, past `at`.

    The order path sends a submit inside it, with the order's last moment, so
    a wait for a token never carries an order past the moment its checks were
    read against. A token that would come after `at` comes too late, as one
    past the call's deadline does.
    """
    before = _local.not_after
    _local.not_after = at
    try:
        yield
    finally:
        _local.not_after = before


def last_moment() -> datetime | None:
    """The moment `not_after` set for this thread, or `None` outside it.

    An adapter that waits between a submit's token and what it sends reads it, so
    that wait carries no order past the moment either.
    """
    return _local.not_after


def reserving[**P, R](method: Callable[P, R]) -> Callable[P, R]:
    """`method`, run with every request it makes drawn on the reserve, as `reserved` says."""

    @wraps(method)
    def run(*args: P.args, **kwargs: P.kwargs) -> R:
        with reserved():
            return method(*args, **kwargs)

    run.reserves = True  # type: ignore[attr-defined]
    return run


def lane() -> str:
    """The bucket this thread's next request draws on."""
    return RESERVE_LANE if _local.depth else ORDERS_LANE


def held_back() -> str | None:
    """Why the budget held back the request this thread last asked for, or `None`."""
    return _local.held


def forget() -> None:
    """Clear what `held_back` says, as each call of an adapter starts."""
    _local.held = None


class _Bucket:
    """One bucket: `per_minute` tokens a minute, at most `TOKENS` held, starting empty.

    A request reserves the next token, so tokens may stand below zero while
    requests wait, and each waits its turn. The lock is held only to work out
    the wait, never while waiting.
    """

    def __init__(self, name: str, per_minute: int) -> None:
        self.name = name
        self.per_minute = per_minute
        self._rate = per_minute / _MINUTE
        self._tokens = 0.0
        # `Budget.take` starts every bucket of a process at its first request, so building
        # one reads no clock.
        self._at: float | None = None
        self._lock = threading.Lock()
        # When each request this bucket served in the last minute left, oldest first, and
        # whether that count is past `NEAR_SHARE` of its share.
        self.sent: list[float] = []
        self.over = False

    @property
    def threshold(self) -> float:
        """The requests in a minute on this bucket past which its process pages."""
        return NEAR_SHARE * self.per_minute

    def reserve(self, now: float, left: float, room: float) -> float | None:
        """The seconds until a token comes, reserved, or `None` where it comes too late.

        It comes too late when the call would have less than `room` left after it.
        """
        with self._lock:
            assert self._at is not None, "a bucket is started before its first token"
            self._tokens = min(float(TOKENS), self._tokens + (now - self._at) * self._rate)
            self._at = now
            wait = max(0.0, (1.0 - self._tokens) / self._rate)
            if wait > 0 and wait + room > left:
                return None
            self._tokens -= 1.0
            return wait

    def free(self, now: float) -> bool:
        """Take a token only where one is held now, so the request waits for nothing here."""
        with self._lock:
            assert self._at is not None, "a bucket is started before its first token"
            self._tokens = min(float(TOKENS), self._tokens + (now - self._at) * self._rate)
            self._at = now
            if self._tokens < 1.0:
                return False
            self._tokens -= 1.0
            return True


class Budget:
    """One process's request budget, shared by every broker it builds on every thread.

    `process` names it in each page. `pause` waits, and is a plain sleep where
    it runs, since a stop must not cut a request off between its token and its
    send. `alarm` sends a page. `near` and `refused` are the two kinds it pages.

    Its time on each thread is the later of the clock's monotonic timer and the
    end of that thread's last wait, so a thread's next request never goes
    before its turn when a pause returns early, as a test's pause does.
    """

    def __init__(
        self,
        clock: Clock,
        share: Share,
        *,
        process: str,
        pause: Callable[[float], None],
        alarm: Callable[[Alarm], object],
        near: Kind,
        refused: Kind,
    ) -> None:
        self.share = share
        self.process = process
        self._clock = clock
        self._pause = pause
        self._alarm = alarm
        self._near = near
        self._refused = refused
        self.orders = _Bucket(ORDERS_LANE, share.orders)
        self.reserve = _Bucket(RESERVE_LANE, share.reserve) if share.reserve else None
        # When each request of the last minute left, oldest first.
        self._sent: list[float] = []
        self._lock = threading.Lock()
        self._thread = threading.local()

    def take(self, call: str, left: float, *, moves: bool) -> None:
        """Take a token for one request of `call`, waiting for it, or raise `HeldBack`.

        `left` is the seconds the call has left, and `moves` says the request
        moves the account, a submit or a cancel, which keeps `REQUEST_TIME`.
        Inside `not_after(at)`, such a request also waits no later than `at`.
        """
        bucket = self.orders
        if lane() == RESERVE_LANE and self.reserve is not None:
            bucket = self.reserve
        now = self._now()
        with self._lock:
            for each in (self.orders, self.reserve):
                if each is not None and each._at is None:
                    each._at = now
        if bucket is self.reserve and not moves:
            # A read never waits on the reserve, so no read queues ahead of a cancel there, and
            # a cancel waits at most one token's refill. A read the reserve cannot serve at once
            # draws on orders.
            if bucket.free(now):
                _local.held = None
                self._thread.until = now
                self._count(now, bucket)
                return
            bucket = self.orders
        last = _local.not_after if moves else None
        until = left
        if last is not None:
            # A token that comes after the order's last moment comes too late.
            until = min(left, REQUEST_TIME + (last - self._clock.now()).total_seconds())
        wait = bucket.reserve(now, until, REQUEST_TIME if moves else 0.0)
        if wait is None:
            had = (
                f"before {last.isoformat()}, the order's last moment"
                if last is not None and until < left
                else f"within the {max(left, 0.0):.1f} seconds the call had left"
            )
            _local.held = (
                f"the request budget held back {self.process}'s {call}, since its {bucket.name} "
                f"bucket, {bucket.per_minute} a minute, had no token {had}"
            )
            raise HeldBack(_local.held)
        _local.held = None
        self._thread.until = now + wait
        if wait > 0:
            self._pause(wait)
        self._count(now + wait, bucket)

    def rate_limited(self, call: str) -> None:
        """Page that the broker answered `call` with a 429, naming this minute's count."""
        count = self.count()
        self._page(
            self._refused(
                f"the broker answered {self.process}'s {call} with a 429, too many requests, "
                f"at {count} of its requests in the last minute against a share of "
                f"{self.share.total} a minute",
                scope=self.process,
            )
        )

    def count(self) -> int:
        """The requests this process sent in the minute to now."""
        now = self._now()
        with self._lock:
            self._drop(now)
            return len(self._sent)

    def _now(self) -> float:
        return max(self._clock.monotonic(), getattr(self._thread, "until", float("-inf")))

    def _count(self, at: float, bucket: _Bucket) -> None:
        # Each bucket pages on its own count, since one bucket alone never reaches 75% of the
        # two together: it serves at most its share and its tokens in a minute.
        with self._lock:
            bisect.insort(self._sent, at)
            self._drop(at)
            bisect.insort(bucket.sent, at)
            _drop(bucket.sent, at)
            count = len(bucket.sent)
            crossed = count > bucket.threshold and not bucket.over
            bucket.over = count > bucket.threshold
        if crossed:
            self._page(
                self._near(
                    f"{self.process} sent {count} requests on its {bucket.name} bucket in the "
                    f"last minute, past {NEAR_SHARE:.0%} of that bucket's share of "
                    f"{bucket.per_minute} a minute",
                    scope=f"{self.process}:{bucket.name}",
                )
            )

    def _drop(self, now: float) -> None:
        _drop(self._sent, now)

    def _page(self, alarm: Alarm) -> None:
        # A page that cannot be sent changes no request, and the account's alarm says so itself.
        try:
            self._alarm(alarm)
        except Exception:
            return


def _drop(sent: list[float], now: float) -> None:
    """Drop the times of `sent` more than a minute before `now`."""
    del sent[: bisect.bisect_right(sent, now - _MINUTE)]
