"""Brokers between the order path and the simulator, which reach a `SimulatedBroker` alone.

1. `RelayBroker`, for a case whose clock moves first. The path reads the clock
   last before its one call, so an order that arrives after its close needs the
   clock moved between the two. The relay forwards the one order it is handed,
   once and unchanged, and the read of the broker's clock before it.
2. `CheckedBroker`, for a day of orders behind the fake broker's five refusals.
   Each submit and each cancel is checked against the stored journal as
   `FakeBroker` checks it, and then reaches the simulator unchanged.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import NoReturn

from ithildinruntime.core import Ack, ClockRead, OrderIntent
from ithildinruntime.execution.brokers.simulated import SimulatedBroker
from tests.support.fake_broker import FakeBroker, Refused

__all__ = ["CheckedBroker", "RelayBroker"]


class RelayBroker:
    def __init__(self, to: SimulatedBroker, first: Callable[[], None]) -> None:
        if type(to) is not SimulatedBroker:
            raise TypeError("a relay reaches a simulated broker alone")
        self._to = to
        self._first = first
        self._went = False

    @property
    def alias(self) -> str:
        return self._to.alias

    def clock(self) -> ClockRead:
        return self._to.clock()

    def submit(self, intent: OrderIntent) -> Ack:
        if self._went:
            raise AssertionError("a relay forwards one order, once")
        self._went = True
        self._first()
        return self._to.submit(intent)


@dataclass(eq=False)
class CheckedBroker(FakeBroker):
    """The simulated broker behind the fake broker's five refusals.

    A submit or a cancel the checks pass reaches the simulator unchanged. A
    refusal fails the test through tests/conftest.py's fixture. The account's
    five reads, a lookup and the clock are the simulator's. The order list and
    a search for an order are not forwarded, since no case here makes one. Each
    is kept as a refusal before it raises, so the fixture fails the test
    whatever catches the error.
    """

    to: SimulatedBroker | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        to = self.to
        if type(to) is not SimulatedBroker:
            raise TypeError("a checked broker reaches a simulated broker alone")
        self.answer = lambda intent, number: to.submit(intent)

    @property
    def _sim(self) -> SimulatedBroker:
        assert self.to is not None
        return self.to

    def positions(self):
        return self._sim.positions()

    def open_orders(self):
        return self._sim.open_orders()

    def account(self):
        return self._sim.account()

    def settings(self, account, *, whitelist=True):
        return self._sim.settings(account, whitelist=whitelist)

    def fills(self, since: datetime):
        return self._sim.fills(since)

    def activities(self, since: datetime):
        return self._sim.activities(since)

    def lookup(self, broker_order_id: str):
        return self._sim.lookup(broker_order_id)

    def orders(self, since: datetime):
        self._unforwarded("reads the order list")

    def clock(self):
        return self._sim.clock()

    def find_order(self, intent: OrderIntent, since: datetime, mapped: object):
        self._unforwarded("searches for an order")

    def cancel(self, broker_order_id: str):
        for why in self._wrong_cancel(broker_order_id):
            self.calls.append("cancel")
            self.refused.append(why)
            raise Refused(why)
        self.calls.append("cancel")
        return self._sim.cancel(broker_order_id)

    def _unforwarded(self, what: str) -> NoReturn:
        why = f"no case behind a checked broker {what}"
        self.refused.append(why)
        raise Refused(why)
