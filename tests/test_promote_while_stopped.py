"""A release promoted onto a stopped paper account leaves the account stopped, for #854.

The promotion job reads nothing that stops the account, because a stop and a release are
independent: every stop sits in the account's own records, which each release reads. These
tests hold that claim. Each stops an account that has traded, runs the real promotion job over
the account's own store, then starts the next session on the new release with the real recover
and send stages, and expects no order where one goes out on the same day with no stop.

Both releases here run this checkout's code under two names. So these tests show that a
promotion ends no stop, and `tests/test_keys.py` and the codecs' tests hold that a later
release reads what an earlier one wrote.

Two things the promotion job once refused on are no stop, and they are here for that reason. A
lease a lost VM left and an override nobody has applied hold no order back under any release,
so a promotion changes nothing about either.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from ithildinruntime.core import (
    BOOK_DIFFERS,
    Lease,
    account_halt_key,
    account_lease_key,
    decode,
    encode,
    kill_switch_key,
    loss_stop_key,
    off_switch_key,
    override_key,
    strategy_halt_key,
)
from ithildinruntime.execution.brokers.faults import EditCash, Faults
from ithildinruntime.journal import Journal, StopFiredEntry, StopStoredEntry, stop_blob
from tests.support.order_world import SHADOW_TOP
from tests.support.send_world import CHAN, SendWorld
from tests.support.sim_world import ACCOUNT, FULL, GLD, USO, after, close_of
from tests.test_promote_paper import DIGEST, World, _pin

DAYS = [FULL, after(FULL), after(FULL, 2)]
CLOSES = {GLD: {day: 100 + n for n, day in enumerate(DAYS)}, USO: {day: 20 for day in DAYS}}
PAIR = {CHAN: {GLD: 3, USO: -5}}
LARGER = {CHAN: {GLD: 6, USO: -10}}
OLD, NEW = "sha256:" + "0" * 64, DIGEST


def _halt(made: SendWorld) -> str:
    key = account_halt_key(ACCOUNT, "execution", "recover", made.at, 1)
    made.store.put(key, b"{}")
    return key


def _switch(made: SendWorld) -> str:
    made.store.put(kill_switch_key(ACCOUNT), b'{"pulled": true}')
    return kill_switch_key(ACCOUNT)


def _loss_stop(made: SendWorld) -> str:
    # What execution writes when it fires: the journal's entry, the blob, then the entry that
    # names the blob.
    writer = Journal(made.store, ACCOUNT, "c" * 32)
    entry = StopFiredEntry("e" * 32, None, None, None, None, "a loss past the cap")
    _, view = writer.record(writer.view(), entry, made.clock.now())
    fired = view.through.seq
    made.store.put(loss_stop_key(ACCOUNT), encode(stop_blob(entry, ACCOUNT, fired)))
    writer.record(view, StopStoredEntry(fired, "t"), made.clock.now())
    return loss_stop_key(ACCOUNT)


def _strategy_off(made: SendWorld) -> str:
    made.store.put(off_switch_key(ACCOUNT, CHAN), b"{}")
    return off_switch_key(ACCOUNT, CHAN)


def _strategy_halt(made: SendWorld) -> str:
    key = strategy_halt_key(ACCOUNT, CHAN, "alpha", "stage", made.at, 1)
    made.store.put(key, b"{}")
    return key


def _hold(made: SendWorld) -> str:
    # A decision whose book differs from the broker leaves a hold, and the difference then ends.
    at = close_of(DAYS[1]) - timedelta(minutes=40)
    made.faults = Faults(events={1: EditCash(Decimal("0.0001"))})
    made.restart()
    made.prepare(at)
    assert made.recover().halt is not None
    made.faults = Faults(events={1: EditCash(Decimal("-0.0001"))})
    return account_halt_key(ACCOUNT, "execution", BOOK_DIFFERS, at, 1)


def _lost_lease(made: SendWorld) -> str:
    key = account_lease_key(ACCOUNT)
    held = decode(made.store.blobs[key], Lease)
    lost = {
        **{name: getattr(held, name) for name in Lease.__dataclass_fields__},
        "handler": "h" * 32, "taken": made.at, "expires": made.at + timedelta(minutes=5),
    }  # fmt: skip
    made.store.put(key, encode(Lease(**lost)))
    return key


def _override(made: SendWorld) -> str:
    key = override_key(ACCOUNT, "b" * 64)
    made.store.put(key, b"{}")
    return key


def _decide(tmp: Path, plant: Callable[[SendWorld], str] | None, promote: bool):
    """The next session's decision after `plant`, on the release a promotion put in place."""
    made = SendWorld(CLOSES, caps_top=SHADOW_TOP)
    made.release = OLD
    made.ready(close_of(FULL), PAIR)
    assert made.send_stage().halt is None
    key = plant(made) if plant else None
    if promote:
        before = dict(made.store.blobs)
        world = World(tmp)
        world.paper = made.store
        world.sample = False
        assert world.promote() == 0
        assert _pin(world) == NEW
        # The job wrote its record and the pin, and changed no other byte of the bucket.
        changed = {k for k, v in made.store.blobs.items() if before.get(k) != v}
        assert changed == {f"release/promotions/{NEW}.json", "release/pin.json"}
        assert set(before) <= set(made.store.blobs)
        made.release = NEW
    made.restart(sim_writer="d" * 32)
    sent = len(made.submits())
    at = close_of(DAYS[2]) - timedelta(minutes=20)
    made.prepare(at)
    recovered = made.recover()
    halts = [recovered.halt.reason] if recovered.halt else []
    made.ready(at, LARGER, recover=False)
    result = made.send_attempt()
    assert result.header.release == made.release
    halts += [result.halt.reason] if result.halt else []
    return made, key, len(made.submits()) - sent, halts


STOPS = [_halt, _hold, _switch, _loss_stop, _strategy_off, _strategy_halt]


@pytest.mark.parametrize("plant", STOPS)
def test_a_stop_holds_every_order_back_on_the_release_a_promotion_brings(
    tmp_path: Path, plant
) -> None:
    made, key, sent, halts = _decide(tmp_path, plant, promote=True)
    assert key in made.store.blobs
    assert sent == 0, halts


@pytest.mark.parametrize("promote", [False, True], ids=["same-release", "new-release"])
@pytest.mark.parametrize("plant", [None, _lost_lease, _override])
def test_the_same_decision_trades_where_nothing_stops_the_account(
    tmp_path: Path, plant, promote: bool
) -> None:
    # The control for the test above: the plan holds two orders, and both go. A lost VM's lease
    # and a stored override stop no order, on the release that met them or on a new one.
    _, _, sent, halts = _decide(tmp_path, plant, promote)
    assert (sent, halts) == (2, [])
