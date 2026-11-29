"""The account's lease on its own: a take, a renewal, a release and an absent lease (#148).

`execution/lease.py` gives the rules. Each test runs on the folder store, which
answers `replace_if_match` as S3 does, and on the store in memory the order
path's tests use, so the two agree on what a rewrite answers.
"""

from __future__ import annotations

import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ithildinruntime.adapters import FolderStore
from ithildinruntime.core import (
    BlobMissing,
    Conflict,
    Halt,
    Lease,
    Retry,
    StaleTag,
    StoreUnavailable,
    account_lease_key,
    decode,
    encode,
    sha256_of,
)
from ithildinruntime.execution.lease import (
    FORMAT,
    MARGIN,
    PERIOD,
    AccountLease,
    Held,
    Holder,
    LeaseHeld,
    LeaseLost,
    free_lease,
)
from ithildinruntime.execution.patience import Patience
from tests.support.journals import Memory

ACCOUNT = "paper-1"
KEY = account_lease_key(ACCOUNT)
AT = datetime(2026, 11, 2, 20, 40, tzinfo=UTC)
A, B = Holder("a" * 32 + "-1", release="r1", run="run-1"), Holder("b" * 32 + "-1")


class Clock:
    def __init__(self) -> None:
        self.at = AT
        self.elapsed = 0.0

    def now(self) -> datetime:
        return self.at

    def monotonic(self) -> float:
        return self.elapsed

    def wait(self, seconds: float) -> None:
        self.elapsed += seconds


class Absent(Halt):
    pass


def _absent() -> Halt:
    return Absent("absent")


@pytest.fixture(params=["folder", "memory"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> object:
    return FolderStore(tmp_path) if request.param == "folder" else Memory()


def _lease(store: object, clock: Clock) -> AccountLease:
    return AccountLease(store, ACCOUNT, clock)  # type: ignore[arg-type]


def _tries(clock: Clock):  # type: ignore[no-untyped-def]
    return Patience(clock, Retry(timedelta(seconds=10), 1.0, 4.0), clock.wait).tries(lambda: None)


def _stored(store: object) -> Lease:
    return decode(store.get(KEY), Lease)  # type: ignore[attr-defined]


# A take


def test_a_first_use_creates_the_lease_holding_the_taker(store: object) -> None:
    clock = Clock()
    taken = _lease(store, clock).take(A, _tries(clock), False, _absent)
    assert taken.took is None and taken.tag is None
    lease = _stored(store)
    assert lease == taken.held.lease
    assert (lease.format, lease.handler, lease.release, lease.run) == (
        FORMAT,
        A.handler,
        "r1",
        "run-1",
    )
    assert (lease.taken, lease.expires, lease.count, lease.owed) == (AT, AT + PERIOD, 1, False)


def test_an_absent_lease_where_the_journal_holds_a_sending_is_never_created(store: object) -> None:
    clock = Clock()
    with pytest.raises(Absent):
        _lease(store, clock).take(A, _tries(clock), True, _absent)
    with pytest.raises(BlobMissing):
        store.get(KEY)  # type: ignore[attr-defined]


def test_a_lease_another_handler_holds_is_not_taken_until_it_expires_past_the_margin(
    store: object,
) -> None:
    clock = Clock()
    lease = _lease(store, clock)
    lease.take(A, _tries(clock), False, _absent)
    for after in (timedelta(0), PERIOD, PERIOD + MARGIN):
        clock.at = AT + after
        with pytest.raises(
            LeaseHeld, match=f"held by {A.handler} of the run run-1 on the release r1 until"
        ):
            lease.take(B, _tries(clock), True, _absent)
    clock.at = AT + PERIOD + MARGIN + timedelta(microseconds=1)
    taken = lease.take(B, _tries(clock), True, _absent)
    assert taken.took is not None and taken.took.handler == A.handler
    assert taken.held.lease.owed and taken.held.lease.handler == B.handler


def test_a_release_clears_the_holder_and_keeps_what_is_owed(store: object) -> None:
    clock = Clock()
    lease = _lease(store, clock)
    held = lease.take(A, _tries(clock), False, _absent).held
    assert lease.release(held, _tries(clock)) is None
    assert _stored(store) == free_lease(2, False)
    held = lease.take(A, _tries(clock), True, _absent).held
    clock.at += PERIOD + MARGIN + timedelta(seconds=1)
    # B takes over and fails before its takeover settles, so its release leaves it owed.
    owing = lease.take(B, _tries(clock), True, _absent)
    assert owing.took is not None and owing.held.lease.owed
    lease.release(owing.held, _tries(clock))
    # The takeover is still owed from A, whose lease ran out, and the release keeps that.
    owed = free_lease(5, True, A.handler, AT + PERIOD)
    assert _stored(store) == owed
    assert lease.take(A, _tries(clock), True, _absent).took == owed


def test_a_free_lease_with_a_takeover_owed_is_taken_as_a_takeover(store: object) -> None:
    clock = Clock()
    lease = _lease(store, clock)
    store.create(KEY, encode(free_lease(7, True)), sha256_of(encode(free_lease(7, True))))  # type: ignore[attr-defined]
    taken = lease.take(A, _tries(clock), True, _absent)
    assert taken.took == free_lease(7, True) and taken.tag is not None
    assert taken.held.lease.owed and taken.held.lease.count == 8
    settled = lease.settled(taken.held, _tries(clock))
    assert not settled.lease.owed and _stored(store) == settled.lease
    lease.release(settled, _tries(clock))
    assert _stored(store) == free_lease(10, False)


def test_a_settled_takeover_owes_nothing_and_names_nobody(store: object) -> None:
    clock = Clock()
    lease = _lease(store, clock)
    lease.take(A, _tries(clock), False, _absent)
    clock.at += PERIOD + MARGIN + timedelta(seconds=1)
    taken = lease.take(B, _tries(clock), True, _absent)
    assert (taken.held.lease.owed_from, taken.held.lease.owed_expired) == (A.handler, AT + PERIOD)
    lease.settled(taken.held, _tries(clock))
    stored = _stored(store)
    assert (stored.owed, stored.owed_from, stored.owed_expired) == (False, None, None)


def test_a_takeover_owed_keeps_its_holder_through_a_taker_that_died_holding_it(
    store: object,
) -> None:
    clock = Clock()
    lease = _lease(store, clock)
    lease.take(A, _tries(clock), False, _absent)
    clock.at += PERIOD + MARGIN + timedelta(seconds=1)
    # B takes it over, fails its takeover and dies holding the lease, with nothing released.
    lease.take(B, _tries(clock), True, _absent)
    clock.at += PERIOD + MARGIN + timedelta(seconds=1)
    third = lease.take(Holder("c" * 32 + "-1"), _tries(clock), True, _absent)
    assert (third.held.lease.owed_from, third.held.lease.owed_expired) == (A.handler, AT + PERIOD)
    # The lease as the third take read it still names B, whom the takeover's alarm names too.
    assert third.took is not None and third.took.handler == B.handler


def test_every_write_holds_new_bytes_and_a_new_tag(store: object) -> None:
    clock = Clock()
    lease = _lease(store, clock)
    seen = []
    held = lease.take(A, _tries(clock), False, _absent).held
    seen.append((held.tag, store.get(KEY)))  # type: ignore[attr-defined]
    for _ in range(3):
        # The clock does not move, so only the count tells the renewals apart.
        held = lease.renew(held, _tries(clock))
        seen.append((held.tag, store.get(KEY)))  # type: ignore[attr-defined]
    lease.release(held, _tries(clock))
    held = lease.take(A, _tries(clock), False, _absent).held
    seen.append((held.tag, store.get(KEY)))  # type: ignore[attr-defined]
    lease.release(held, _tries(clock))
    seen.append(("", store.get(KEY)))  # type: ignore[attr-defined]
    assert len({data for _, data in seen}) == len(seen)
    assert len({tag for tag, _ in seen[:-1]}) == len(seen) - 1


# A renewal


def test_a_renewal_moves_the_expiry_a_period_on_from_the_clock(store: object) -> None:
    clock = Clock()
    lease = _lease(store, clock)
    held = lease.take(A, _tries(clock), False, _absent).held
    clock.at += timedelta(seconds=20)
    renewed = lease.renew(held, _tries(clock))
    assert renewed.lease.expires == clock.at + PERIOD and _stored(store) == renewed.lease


def test_a_holder_whose_lease_was_taken_over_cannot_renew_or_release_it(store: object) -> None:
    clock = Clock()
    lease = _lease(store, clock)
    frozen = lease.take(A, _tries(clock), False, _absent).held
    clock.at += PERIOD + MARGIN + timedelta(seconds=1)
    new = lease.take(B, _tries(clock), True, _absent).held
    with pytest.raises(LeaseLost, match="rewritten since this handler.s last answered write"):
        lease.renew(frozen, _tries(clock))
    lost = lease.release(frozen, _tries(clock))
    assert lost is not None and "refused" in lost.reason
    assert _stored(store) == new.lease


def test_a_renewal_the_store_never_answers_is_lost_and_says_so(store: object) -> None:
    clock = Clock()
    lease = _lease(store, clock)
    held = lease.take(A, _tries(clock), False, _absent).held
    real = store.replace_if_match  # type: ignore[attr-defined]

    def down(*args: object) -> str:
        raise StoreUnavailable(KEY, "SlowDown: the store's own text")

    store.replace_if_match = down  # type: ignore[attr-defined]
    with pytest.raises(
        LeaseLost, match="renewal was not stored: StoreUnavailable SlowDown"
    ) as lost:
        lease.renew(held, _tries(clock))
    assert lost.value.unanswered
    store.replace_if_match = real  # type: ignore[attr-defined]
    assert _stored(store) == held.lease


@pytest.mark.parametrize("landed", [False, True], ids=["refused", "landed unanswered"])
def test_a_write_whose_answer_was_lost_is_settled_by_reading_the_lease_back(
    store: object, landed: bool
) -> None:
    clock = Clock()
    lease = _lease(store, clock)
    held = lease.take(A, _tries(clock), False, _absent).held
    real, calls = store.replace_if_match, []  # type: ignore[attr-defined]

    def once_lost(*args: object) -> str:
        calls.append(args)
        if len(calls) == 1:
            if landed:
                real(*args)
            raise StoreUnavailable(KEY, "no answer")
        return real(*args)

    store.replace_if_match = once_lost  # type: ignore[attr-defined]
    renewed = lease.renew(held, _tries(clock))
    assert _stored(store) == renewed.lease
    assert len(calls) == (1 if landed else 2)
    store.replace_if_match = real  # type: ignore[attr-defined]
    assert lease.release(renewed, _tries(clock)) is None


# What a take's rewrite answers


def test_a_409_reads_again_and_a_412_means_another_handler_won(store: object) -> None:
    clock = Clock()
    lease = _lease(store, clock)
    lease.release(lease.take(A, _tries(clock), False, _absent).held, _tries(clock))
    real, answers = store.replace_if_match, [Conflict(KEY, "409 ConditionalRequestConflict")]  # type: ignore[attr-defined]

    def racing(*args: object) -> str:
        if answers:
            raise answers.pop()
        return real(*args)

    store.replace_if_match = racing  # type: ignore[attr-defined]
    assert lease.take(B, _tries(clock), True, _absent).held.lease.handler == B.handler
    answers.append(StaleTag(KEY, "412 PreconditionFailed"))
    clock.at += PERIOD + MARGIN + timedelta(seconds=1)
    with pytest.raises(LeaseHeld, match="between this handler's read and its rewrite"):
        lease.take(A, _tries(clock), True, _absent)


def test_a_take_whose_rewrite_meets_no_blob_reads_as_absent(store: object) -> None:
    clock = Clock()
    lease = _lease(store, clock)
    lease.release(lease.take(A, _tries(clock), False, _absent).held, _tries(clock))

    def gone(*args: object) -> str:
        raise BlobMissing(KEY, "NoSuchKey")

    store.replace_if_match = gone  # type: ignore[attr-defined]
    with pytest.raises(Absent):
        lease.take(B, _tries(clock), True, _absent)


def test_a_take_whose_rewrite_landed_unanswered_holds_the_lease(store: object) -> None:
    clock = Clock()
    lease = _lease(store, clock)
    lease.release(lease.take(A, _tries(clock), False, _absent).held, _tries(clock))
    real = store.replace_if_match  # type: ignore[attr-defined]

    def landed_unanswered(*args: object) -> str:
        store.replace_if_match = real  # type: ignore[attr-defined]
        real(*args)
        raise StoreUnavailable(KEY, "no answer")

    store.replace_if_match = landed_unanswered  # type: ignore[attr-defined]
    taken = lease.take(B, _tries(clock), True, _absent)
    assert taken.held.lease.handler == B.handler and _stored(store) == taken.held.lease


def test_a_write_whose_read_back_cannot_be_made_is_tried_again_and_then_lost(
    store: object,
) -> None:
    clock = Clock()
    lease = _lease(store, clock)
    held = lease.take(A, _tries(clock), False, _absent).held
    real_head = store.head  # type: ignore[attr-defined]

    sent: list[object] = []

    def lost(*args: object) -> str:
        sent.append(args)
        raise StoreUnavailable(KEY, "no answer")

    def blind(key: str) -> object:
        raise StoreUnavailable(key, "no answer")

    store.replace_if_match = lost  # type: ignore[attr-defined]
    store.head = blind  # type: ignore[attr-defined]
    with pytest.raises(LeaseLost, match="renewal was not stored") as raised:
        lease.renew(held, _tries(clock))
    assert raised.value.unanswered and len(sent) > 1
    store.head = real_head  # type: ignore[attr-defined]


def test_a_take_the_store_never_answers_raises_the_stores_refusal(store: object) -> None:
    clock = Clock()
    lease = _lease(store, clock)
    lease.release(lease.take(A, _tries(clock), False, _absent).held, _tries(clock))

    def down(*args: object) -> str:
        raise StoreUnavailable(KEY, "no answer")

    store.replace_if_match = down  # type: ignore[attr-defined]
    with pytest.raises(StoreUnavailable):
        lease.take(B, _tries(clock), True, _absent)


def test_a_second_first_use_finds_the_first_one_s_lease(store: object) -> None:
    clock = Clock()
    lease = _lease(store, clock)
    real = store.create  # type: ignore[attr-defined]

    def first_lands(key: str, data: bytes, sha256: str) -> str:
        store.create = real  # type: ignore[attr-defined]
        _lease(store, clock).take(A, _tries(clock), False, _absent)
        return real(key, data, sha256)

    store.create = first_lands  # type: ignore[attr-defined]
    with pytest.raises(LeaseHeld, match=f"held by {A.handler}"):
        lease.take(B, _tries(clock), False, _absent)


def test_a_read_whose_bytes_differ_from_the_heads_checksum_reads_again(store: object) -> None:
    clock = Clock()
    lease = _lease(store, clock)
    held = lease.take(A, _tries(clock), False, _absent).held
    real, gets = store.get, []  # type: ignore[attr-defined]

    def torn(key: str) -> bytes:
        gets.append(key)
        # The first read meets bytes another write left between the head and the get.
        return b"torn" if len(gets) == 1 else real(key)

    store.get = torn  # type: ignore[attr-defined]
    assert lease.read(_tries(clock)) == (held.tag, held.lease)
    assert len(gets) == 2
    store.get = lambda key: b"torn"  # type: ignore[attr-defined]
    with pytest.raises(Halt, match="rewritten while it was read, 5 times in a row"):
        lease.read(_tries(clock))


def test_a_lease_of_another_format_or_none_this_release_reads_halts(store: object) -> None:
    clock = Clock()
    bad = encode(free_lease(1, False)).replace(b'"format":1', b'"format":2')
    store.create(KEY, bad, sha256_of(bad))  # type: ignore[attr-defined]
    with pytest.raises(Halt, match="of the format 2"):
        _lease(store, clock).take(A, _tries(clock), True, _absent)


# A release that did not land (#256)


def _down_while(store: object, call):  # type: ignore[no-untyped-def]
    """Run `call` with every rewrite of the lease unanswered, then put the store right."""
    real = store.replace_if_match  # type: ignore[attr-defined]

    def down(*args: object) -> str:
        raise StoreUnavailable(KEY, "SlowDown: the store's own text")

    store.replace_if_match = down  # type: ignore[attr-defined]
    try:
        return call()
    finally:
        store.replace_if_match = real  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "after", [timedelta(0), PERIOD + MARGIN + timedelta(seconds=1)], ids=["held", "past its margin"]
)
def test_a_take_at_the_tag_of_its_own_release_that_did_not_land_takes_it_on_that_tag(
    store: object, after: timedelta
) -> None:
    clock = Clock()
    lease = _lease(store, clock)
    held = lease.take(A, _tries(clock), False, _absent).held
    lost = _down_while(store, lambda: lease.release(held, _tries(clock)))
    assert lost is not None and lost.unanswered and _stored(store) == held.lease
    clock.at += after
    taken = lease.take(B, _tries(clock), True, _absent)
    # The tag standing proves no other handler wrote, so the take owes no takeover from itself.
    assert taken.took is None and taken.tag is None
    assert taken.held.lease.handler == B.handler and not taken.held.lease.owed
    assert taken.held.lease.count == held.lease.count + 1
    assert _stored(store) == taken.held.lease
    # A take that won on the kept tag forgets it. No later read can show that, since every write
    # raises the count and a tag never stands twice, so the slot itself is read.
    assert lease._left is None


def test_a_take_at_its_own_tag_still_owes_a_takeover_the_lease_carries(store: object) -> None:
    clock = Clock()
    lease = _lease(store, clock)
    lease.take(A, _tries(clock), False, _absent)
    clock.at += PERIOD + MARGIN + timedelta(seconds=1)
    # B takes it over and fails before its takeover settles, and its release is not answered.
    owing = lease.take(B, _tries(clock), True, _absent).held
    _down_while(store, lambda: lease.release(owing, _tries(clock)))
    taken = lease.take(Holder("c" * 32 + "-1"), _tries(clock), True, _absent)
    assert taken.took == owing.lease and taken.tag == owing.tag
    lease_now = taken.held.lease
    assert (lease_now.owed, lease_now.owed_from, lease_now.owed_expired) == (
        True,
        A.handler,
        AT + PERIOD,
    )


def test_another_processs_write_after_a_release_that_did_not_land_leaves_the_lease_held(
    store: object,
) -> None:
    clock = Clock()
    lease = _lease(store, clock)
    held = lease.take(A, _tries(clock), False, _absent).held
    _down_while(store, lambda: lease.release(held, _tries(clock)))
    # Another process waits for the expiry and the margin, then takes the lease over.
    other = _lease(store, clock)
    for at in (AT, AT + PERIOD + MARGIN):
        clock.at = at
        with pytest.raises(LeaseHeld, match=f"held by {A.handler}"):
            other.take(B, _tries(clock), True, _absent)
    clock.at = AT + PERIOD + MARGIN + timedelta(seconds=1)
    over = other.take(B, _tries(clock), True, _absent)
    assert over.took is not None and over.took.handler == A.handler
    # This process's next take reads another tag, so B holds the lease and the take halts.
    with pytest.raises(LeaseHeld, match=f"held by {B.handler}"):
        lease.take(Holder("c" * 32 + "-1"), _tries(clock), True, _absent)
    # The take read another tag, so it forgot the one it kept. No read can show that, since that
    # tag never stands again, so the slot itself is read.
    assert _stored(store) == over.held.lease and lease._left is None


def test_the_tag_decides_and_never_the_name_of_the_holder(store: object) -> None:
    clock = Clock()
    lease = _lease(store, clock)
    first = lease.take(A, _tries(clock), False, _absent).held
    # A write of this handler's own lands after the one it keeps, as a renewal whose answer was
    # lost leaves it. The lease names A at a tag this process never kept.
    renewed = lease.renew(first, _tries(clock))
    lost = lease.release(first, _tries(clock))
    assert lost is not None and not lost.unanswered
    with pytest.raises(LeaseHeld, match=f"held by {A.handler}"):
        lease.take(Holder(A.handler[:32] + "-2"), _tries(clock), True, _absent)
    assert _stored(store) == renewed.lease


def test_a_restart_forgets_the_tag_its_release_left(store: object) -> None:
    clock = Clock()
    lease = _lease(store, clock)
    held = lease.take(A, _tries(clock), False, _absent).held
    _down_while(store, lambda: lease.release(held, _tries(clock)))
    with pytest.raises(LeaseHeld, match=f"held by {A.handler}"):
        _lease(store, clock).take(B, _tries(clock), True, _absent)


def _on_its_own_thread(call):  # type: ignore[no-untyped-def]
    """Run `call` on another thread, as a second handler of the process would, or fail in 5s.

    A lock held across a store's call would block it, and the test then fails rather than hangs.
    """
    done: list[object] = []
    thread = threading.Thread(target=lambda: done.append(call()), daemon=True)
    thread.start()
    thread.join(timeout=5)
    assert not thread.is_alive(), "a second handler of the process was blocked"
    (result,) = done
    return result


def test_two_takes_of_one_process_at_its_kept_tag_are_settled_by_the_if_match(
    store: object,
) -> None:
    clock = Clock()
    lease = _lease(store, clock)
    held = lease.take(A, _tries(clock), False, _absent).held
    _down_while(store, lambda: lease.release(held, _tries(clock)))
    real, raced = store.replace_if_match, []  # type: ignore[attr-defined]
    C = Holder("c" * 32 + "-1")

    def racing(*args: object) -> str:
        # B has read the kept tag and is about to rewrite it. C takes the lease first.
        if not raced:
            raced.append(None)
            raced[0] = _on_its_own_thread(lambda: lease.take(C, _tries(clock), True, _absent))
        return real(*args)

    store.replace_if_match = racing  # type: ignore[attr-defined]
    with pytest.raises(LeaseHeld, match="between this handler's read and its rewrite"):
        lease.take(B, _tries(clock), True, _absent)
    store.replace_if_match = real  # type: ignore[attr-defined]
    (won,) = raced
    assert won.held.lease.handler == C.handler and _stored(store) == won.held.lease


def test_a_take_that_loses_the_race_keeps_the_tag_of_a_release_that_failed_meanwhile(
    store: object,
) -> None:
    # B reads the kept tag, and C takes the lease on it first, sends, and its release is not
    # answered. B's rewrite then loses, and must not forget C's tag, or this process's next order
    # would meet its own lease as held.
    clock = Clock()
    lease = _lease(store, clock)
    held = lease.take(A, _tries(clock), False, _absent).held
    _down_while(store, lambda: lease.release(held, _tries(clock)))
    real, raced = store.replace_if_match, []  # type: ignore[attr-defined]
    C = Holder("c" * 32 + "-1")

    def c_sends_and_fails_to_release() -> Held:
        store.replace_if_match = real  # type: ignore[attr-defined]
        c = lease.take(C, _tries(clock), True, _absent).held
        _down_while(store, lambda: lease.release(c, _tries(clock)))
        store.replace_if_match = racing  # type: ignore[attr-defined]
        return c

    def racing(*args: object) -> str:
        if not raced:
            raced.append(_on_its_own_thread(c_sends_and_fails_to_release))
        return real(*args)

    store.replace_if_match = racing  # type: ignore[attr-defined]
    with pytest.raises(LeaseHeld, match="between this handler's read and its rewrite"):
        lease.take(B, _tries(clock), True, _absent)
    store.replace_if_match = real  # type: ignore[attr-defined]
    (c,) = raced
    taken = lease.take(Holder("d" * 32 + "-1"), _tries(clock), True, _absent)
    assert taken.took is None and taken.held.lease.count == c.lease.count + 1


def test_a_release_that_fails_while_a_take_reads_the_lease_is_kept(store: object) -> None:
    # B reads the lease while it is free. Before B reaches its rewrite, A takes the lease, sends,
    # and its release is not answered. B then loses its rewrite, and A's tag must still be kept,
    # so the slot is read before the lease.
    clock = Clock()
    lease = _lease(store, clock)
    lease.release(lease.take(A, _tries(clock), False, _absent).held, _tries(clock))
    real_get, raced = store.get, []  # type: ignore[attr-defined]

    def a_sends_and_fails_to_release() -> Held:
        store.get = real_get  # type: ignore[attr-defined]
        a = lease.take(A, _tries(clock), True, _absent).held
        _down_while(store, lambda: lease.release(a, _tries(clock)))
        return a

    def reading(key: str) -> bytes:
        data = real_get(key)
        if key == KEY and not raced:
            raced.append(_on_its_own_thread(a_sends_and_fails_to_release))
        return data

    store.get = reading  # type: ignore[attr-defined]
    with pytest.raises(LeaseHeld, match="between this handler's read and its rewrite"):
        lease.take(B, _tries(clock), True, _absent)
    store.get = real_get  # type: ignore[attr-defined]
    (a,) = raced
    taken = lease.take(Holder("d" * 32 + "-1"), _tries(clock), True, _absent)
    assert taken.took is None and taken.held.lease.count == a.lease.count + 1


def test_a_late_release_the_store_refused_leaves_a_kept_tag_that_still_stands(
    store: object,
) -> None:
    # X stalls past its expiry, and another thread of this process takes the lease over as Z,
    # whose release the store does not answer. X then wakes and lets go on its old tag, which a
    # 412 refuses. That tag no longer stands, so it must not replace Z's, which does.
    clock = Clock()
    lease = _lease(store, clock)
    x = lease.take(A, _tries(clock), False, _absent).held
    clock.at += PERIOD + MARGIN + timedelta(seconds=1)
    z = lease.take(B, _tries(clock), True, _absent)
    assert z.took is not None
    lost = _down_while(store, lambda: lease.release(z.held, _tries(clock)))
    assert lost is not None and lost.unanswered
    late = lease.release(x, _tries(clock))
    assert late is not None and not late.unanswered
    taken = lease.take(Holder("d" * 32 + "-1"), _tries(clock), True, _absent)
    # Z's takeover was never settled, so the take on its tag still owes it.
    assert taken.tag == z.held.tag and taken.held.lease.count == z.held.lease.count + 1


def test_a_late_release_the_store_did_not_answer_leaves_a_kept_tag_of_a_higher_count(
    store: object,
) -> None:
    # As above, but the store answers neither X's late release nor its read back, so nothing
    # proves X's tag dead. X's count is lower than Z's, since every write raises the count, so
    # X's tag is the older write and does not replace Z's.
    clock = Clock()
    lease = _lease(store, clock)
    x = lease.take(A, _tries(clock), False, _absent).held
    clock.at += PERIOD + MARGIN + timedelta(seconds=1)
    z = lease.take(B, _tries(clock), True, _absent)
    _down_while(store, lambda: lease.release(z.held, _tries(clock)))
    real_head = store.head  # type: ignore[attr-defined]

    def no_head(key: str) -> object:
        raise StoreUnavailable(KEY, "SlowDown: the store's own text")

    store.head = no_head  # type: ignore[attr-defined]
    try:
        late = _down_while(store, lambda: lease.release(x, _tries(clock)))
    finally:
        store.head = real_head  # type: ignore[attr-defined]
    assert late is not None and late.unanswered
    taken = lease.take(Holder("d" * 32 + "-1"), _tries(clock), True, _absent)
    assert taken.tag == z.held.tag and taken.held.lease.count == z.held.lease.count + 1
