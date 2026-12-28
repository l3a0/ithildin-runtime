"""How long execution waits on a store that does not answer.

`core.Storage` keeps the same rule for the blobs it reads and writes. A journal
entry and a control are not among them, because an entry is resent unchanged by
its own writer, and a control that cannot be read stops an order rather than a
decision. So execution waits here, calling `report` after each call and between
tries, and never past the moment its caller gives.

`count`, where given, is the store breaker's count of #511. It hears once per
call, where its tries give up or where the store answers, so the breaker
counts a call and never a try. A `Conflict`, the race of two conditional
writes, is an answer and counts nowhere, since two instances write one journal
all day. Neither do the lone-leg check's reads, through `Patience.uncounted`.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime

from ithildinruntime.core import (
    ChecksumMismatch,
    Clock,
    Conflict,
    Retry,
    StoreUnavailable,
    code_of,
)
from ithildinruntime.journal import View

__all__ = ["Patience", "Tries", "code_of"]


class Patience:
    """One account's tries, under one `Retry`."""

    def __init__(
        self,
        clock: Clock,
        retry: Retry,
        pause: Callable[[float], None],
        count: Callable[[str | None], None] | None = None,
    ) -> None:
        self._clock = clock
        self._retry = retry
        self._pause = pause
        self._count = count

    def uncounted(self) -> Patience:
        """The same patience on no breaker's count, for a reader that may stop no stage."""
        return Patience(self._clock, self._retry, self._pause)

    def tries(self, report: Callable[[], None], until: datetime | None = None) -> Tries:
        """Tries that end at the retry's deadline, or at `until` where that comes first."""
        limit = self._retry.deadline.total_seconds()
        if until is not None:
            limit = min(limit, (until - self._clock.now()).total_seconds())
        return Tries(self._clock, self._retry, self._pause, report, limit, self._count)

    def once(self, report: Callable[[], None]) -> Tries:
        """Tries that make each call once, with no retry and no reading of the clock's time.

        The history clock has no time on a thread that has waited for no
        decision, such as the one a worker ends on.
        """
        return Tries(self._clock, self._retry, self._pause, report, 0.0, self._count)


class Tries:
    """One deadline, and every call made under it.

    `waited` is whether any call has waited since it was last set false.
    """

    def __init__(
        self,
        clock: Clock,
        retry: Retry,
        pause: Callable[[float], None],
        report: Callable[[], None],
        limit: float,
        count: Callable[[str | None], None] | None = None,
    ) -> None:
        self._count = count
        self._clock = clock
        self._retry = retry
        self._pause = pause
        self._report = report
        self._ends = clock.monotonic() + limit
        self.waited = False

    @property
    def over(self) -> bool:
        return self._clock.monotonic() >= self._ends

    def __call__[R](self, call: Callable[[], R]) -> R:
        """`call`'s answer, tried again while the store does not answer.

        A call is always tried once, and the store's last refusal is raised as
        it came.
        """
        pause = self._retry.pause
        while True:
            try:
                answer = call()
            except (StoreUnavailable, ChecksumMismatch) as error:
                left = self._ends - self._clock.monotonic()
                if left <= 0:
                    if self._count is not None and not isinstance(error, Conflict):
                        self._count(f"a call of the store gave up on {code_of(error)}")
                    raise
            else:
                if self._count is not None:
                    self._count(None)
                return answer
            finally:
                self._report()
            self.waited = True
            self._pause(min(pause, left))
            pause = min(pause * 2, self._retry.longest_pause)

    def view(self, read: Callable[[], View]) -> View:
        """The view `read` gives, tried again while the store leaves its owner's blobs unread.

        A view keeps such a refusal rather than raising it, so the kill
        switch's pass and a cancel still get one at once. A reader of the book
        halts on it, so its view is tried again as any read of the journal is.
        Where the tries give up, the refusal counts, and the last view is the
        answer, whose book halts and names the blob.
        """
        view: View | None = None

        def answered() -> View:
            nonlocal view
            view = read()
            if view.unread is not None:
                raise view.unread
            return view

        try:
            return self(answered)
        except StoreUnavailable as error:
            if view is not None and error is view.unread:
                return view
            raise
