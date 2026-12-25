"""The simulated broker's submit and cancel, watched by a test, and called through once per call.

A test that must see what the platform asks of the broker, or must break the
journal right after the broker took an order, wraps the submit here. No other
file may name the calls tests/test_order_sweep.py looks for, so the wrapper
lives here or nowhere.
"""

from __future__ import annotations

from collections.abc import Callable

from ithildinruntime.core import Ack, OrderIntent
from ithildinruntime.execution.brokers.simulated import SimulatedBroker

__all__ = ["watch_cancels", "watch_submits"]


def watch_submits(
    monkeypatch,
    before: Callable[[OrderIntent], None] = lambda intent: None,
    after: Callable[[OrderIntent], None] = lambda intent: None,
    answers: Callable[[Ack], Ack] = lambda answer: answer,
) -> None:
    """Call `before` ahead of each submit the simulated broker gets, and `after` once it answers.

    `answers` changes what the platform is told, once the broker holds the order.
    """
    real = SimulatedBroker.submit

    def submit(self: SimulatedBroker, intent: OrderIntent) -> Ack:
        before(intent)
        answer = real(self, intent)
        after(intent)
        return answers(answer)

    monkeypatch.setattr(SimulatedBroker, "submit", submit)


def watch_cancels(monkeypatch, before: Callable[[str], None] = lambda broker: None) -> list[str]:
    """Call `before` ahead of each cancel the simulated broker gets, and list each broker's id."""
    real = SimulatedBroker.cancel
    called: list[str] = []

    def cancel(self: SimulatedBroker, broker_order_id: str) -> Ack:
        before(broker_order_id)
        called.append(broker_order_id)
        return real(self, broker_order_id)

    monkeypatch.setattr(SimulatedBroker, "cancel", cancel)
    return called
