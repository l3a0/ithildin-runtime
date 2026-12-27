"""The exceptions that end a handler: `Halt` stops a decision, and `Stopped` leaves it for later.

`Halt` is a plain `Exception` subclass rather than a dataclass. A frozen
dataclass exception raised inside a `@contextmanager` block comes out as
`FrozenInstanceError`, because the context manager sets its traceback, and no
`except Halt` catches that. At a worker's edge a `Halt` becomes a
`DecisionResult` holding a `HaltRecord`.

`Outage` is a `Halt` on a store that did not answer, whose alarm has already
been tried. A caller that meets one stops its later reads and writes of the
store, since each would alarm on the same outage again. The order path still
tries four writes after one, and pulls the kill switch for an unmatched order
or fill that landed, as the class says. Data's stage and the read
after the close read their capture after one on their claim or on a
standby's read of the result, in `stand_by`, and store it or hold it unstored.

`Stopped` derives from `BaseException`, as `KeyboardInterrupt` does, so an
`except Exception` inside a handler cannot turn a stop into a halt. A stop says
nothing about the decision, which a later check starts again where it finds no
result stored for it.

`Waiting` ends the one handler a loop keeps for a control blob, such as
execution's kill switch, at a take of a lease another handler holds. It is no
`Halt`, so no `except Halt` inside the handler turns a wait into a failure.

`Overdue` ends a run of that kept handler that is not done and holds work past
its own deadline, such as a cancel left pending, or that met a fault before it
waits on a lease another holds. It is no `Halt` either, so each late piece pages
under a scope of its own, beside any fault the run collects.
"""

from __future__ import annotations

from datetime import datetime

__all__ = ["Halt", "Outage", "Overdue", "Stopped", "Waiting"]


class Halt(Exception):
    """Stop the decision. `reason` is what the journal records and the alarm sends.

    `after_call` is true on one raised after a broker's call went out, so a
    caller can say the broker may hold the order or act on the call.
    """

    after_call = False

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class Outage(Halt):
    """A halt on a store that did not answer, whose alarm has already gone.

    `Storage` raises one for S3, and the order path for the journal and the
    controls. A caller that meets one stops its other writes, since each would
    alarm on the same outage again. The order path still tries four writes after
    one. It tries the `abandoned` of an order whose `sending` stands once, with no
    page, and where the outage was of the store that holds a read of the broker's
    clock and the journal took that `abandoned`, it halts plainly, so the send
    stage cancels a pair's other leg. A cancel that keeps a pair whole still tries
    its own `cancel` entry after a takeover's outage, or after the send stage's
    lookup of an order in doubt could not store its answer, because a leg left
    alone is worth a second page, and that alarm's reason names the cancel as not sent. The
    send stage's abandons of the orders still to go are tried after that lookup's
    outage too. It fires the loss stop with no reading on the claim's halt of a
    decision with no `decision` entry, since the call that claimed may have read the loss past
    its stop and died, and the latch holds a firing whose writes fail. That firing
    holds no account under `loss_unread`, since the store that did not answer could
    not take the hold either, and a journal with no `sending` entry fires nothing. A
    settle inside the reading that halts on an outage reads as a plain halt, which
    holds. It tries to release the account's lease, which is its own key. A release that fails then
    pages only where another handler refused it or the lease is gone, and one the
    store does not answer adds its words to the halt. A read of the broker or a
    lookup whose write fails once an unmatched order or fill landed still pulls the
    kill switch for it, as `execution.outside_pull` says, because a resting order a
    stolen key placed is worth a second page, and a pull that fails pages on its
    own. A halt on an entry the journal did not take after a broker's answer, while
    that answer is held only in memory, is not one, because only the process that
    got it holds it. Data's stage and the read after the close read their capture
    after one on their claim or on a standby's read of the result, in `stand_by`,
    and store it or hold it unstored, because a snapshot not taken at the decision
    cannot be taken later, and the close's day would otherwise go unchecked until
    the next recover.

    `after_call` is set on one raised after a broker's call went out, as a
    cancel's lookup raises when the store refuses its capture, so a page can say
    the broker may still act on that call.
    """


class Stopped(BaseException):
    """End a handler that was waiting when its loop was asked to stop.

    When a stop was asked, the loop stores nothing for the decision and returns
    any message the handler holds to the queue. A clock's wait raises it, and a
    handler waits that way only before it has written anything. The two exceptions
    are the send stage's wait on a live runner's claim and a takeover's wait on the
    account's lease, which raise it too.
    """


class Waiting(Exception):
    """End a kept handler's item at a take of a lease another handler holds, to be tried again.

    The receive loop cannot read a lease, so the wait carries what it needs.

    - `key` is the lease's key.
    - `holder` is the holder's words, as the take's halt gives them.
    - `taken` is when that holder took the lease, as the lease records it, or
      `None` where the take lost a race and read no lease of the winner's.
    - `seen` is the handler's clock at the take, which the loop compares with
      `taken`, so the loop reads no wall clock of its own.
    """

    def __init__(
        self,
        reason: str,
        *,
        key: str,
        holder: str | None = None,
        taken: datetime | None = None,
        seen: datetime | None = None,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.key = key
        self.holder = holder
        self.taken = taken
        self.seen = seen


class Overdue(Exception):
    """End a kept handler's run that is not done, naming each piece of its work past its deadline.

    A run that waits on a lease another holds also ends this way where it met
    a fault before the wait, naming no late piece where none is late, so the
    wait never drops the fault.

    The receive loop runs the handler again as it runs one that is not done,
    or as it wakes a wait where it carries one, and pages each piece apart,
    so one late piece is never hidden behind another or behind a fault
    already paging.

    - `late` holds one pair for each late piece: a scope of its own, such as an
      order's client order id, and the words its page gives. It is empty where
      the run met a fault and then a wait, and no piece is late.
    - `fault` is the run's other faults, as a halt's reason would give them, or
      `None` where it met none.
    - `waiting` is the wait on a lease another holds that ended the run, or
      `None` where none did. The loop then wakes the run as it wakes a wait,
      and counts the wait toward its alarm on a lease held too long.
    """

    def __init__(
        self,
        late: tuple[tuple[str, str], ...],
        fault: str | None = None,
        waiting: Waiting | None = None,
    ) -> None:
        super().__init__("; ".join(reason for _, reason in late))
        self.late = late
        self.fault = fault
        self.waiting = waiting
