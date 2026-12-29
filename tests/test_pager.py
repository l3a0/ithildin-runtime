"""The push topic's pager: one page per cause, its repeats, its three lines, its cut and its load.

`adapters/ntfy.py` says what holds. A stand-in `post` records each page, so no
test reaches ntfy, apart from the last, which posts to a server on localhost.
"""

from __future__ import annotations

import http.server
import json
import re
import threading
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from ithildinruntime.adapters.ntfy import (
    PAGE_BYTES,
    PAGES_NEAR_LIMIT,
    PING_ANSWER_BYTES,
    RUNBOOK,
    DayCount,
    Load,
    NtfyAlerts,
    Pager,
    PingRefused,
    PushRefused,
    Refusal,
    Repeats,
    Sent,
    SummedDayCount,
    anchor,
    dead_man_ping,
    https_ping,
    https_post,
    monitoring_line,
    page_of,
)
from ithildinruntime.core import EXPLAIN, Clears, Kind, pull_step
from ithildinruntime.core.broker_step import ON_SHADOW, PULL_ASKED
from ithildinruntime.core.runs import CANCEL_CUTOFF
from ithildinruntime.runtime.supervisor.deadline import (
    CAUSE_ENDS_AFTER,
    PAGE_AGAIN_FIRST,
    PAGE_AGAIN_FIRST_FOR,
    PAGE_AGAIN_LATER,
    PAGES_A_DAY,
    PAGES_WARN_AT,
)
from tests.support.markdown_links import anchors

ADDRESS = "https://ntfy.example/secret-topic-name"
START = datetime(2026, 11, 27, 14, 0, tzinfo=UTC)
OUTAGE = Kind("test.outage", "Alarms on storage and backups", "A write S3 refuses", EXPLAIN)
OTHER = Kind("test.other", "Alarms on operations", "A worker restarted")
REPEATS = Repeats(PAGE_AGAIN_FIRST, PAGE_AGAIN_FIRST_FOR, PAGE_AGAIN_LATER, CAUSE_ENDS_AFTER)


class Topic:
    """A stand-in push server: each post it took, and the status it answers."""

    def __init__(self) -> None:
        self.posts: list[tuple[str, str, dict]] = []
        self.status = 200
        self.error: BaseException | None = None

    def __call__(self, address, body, headers) -> int:
        if self.error is not None:
            raise self.error
        self.posts.append((address, body.decode(), dict(headers)))
        return self.status

    @property
    def bodies(self) -> list[str]:
        return [body for _, body, _ in self.posts]


class Heartbeats:
    """A stand-in heartbeat service: each address pinged, and the status and body it answers."""

    def __init__(self) -> None:
        self.pinged: list[str] = []
        self.status = 200
        self.body = b"OK"
        self.error: BaseException | None = None

    def __call__(self, address: str) -> tuple[int, bytes]:
        if self.error is not None:
            raise self.error
        self.pinged.append(address)
        return self.status, self.body


def pager(topic: Topic, refused: list | None = None, load: Load | None = None) -> Pager:
    return Pager(
        environment="shadow",
        address=ADDRESS,
        post=topic,
        repeats=REPEATS,
        load=load or Load(PAGES_A_DAY, PAGES_WARN_AT),
        refused=(refused.append if refused is not None else lambda r: None),
    )


def test_the_intervals_are_the_written_ones() -> None:
    assert (PAGE_AGAIN_FIRST, PAGE_AGAIN_FIRST_FOR, PAGE_AGAIN_LATER) == (
        timedelta(minutes=15),
        timedelta(hours=1),
        timedelta(hours=1),
    )
    assert (PAGES_A_DAY, PAGES_WARN_AT) == (250, 188)
    assert PAGES_WARN_AT == round(PAGES_A_DAY * 0.75)


def test_the_first_alarm_of_a_cause_pages_at_once_and_its_repeats_are_held() -> None:
    topic = Topic()
    paging = pager(topic)
    assert paging.offer("supervisor", OUTAGE("S3 did not store a"), START) is Sent.SENT
    for seconds in range(5, 15 * 60, 5):
        at = START + timedelta(seconds=seconds)
        assert paging.offer("supervisor", OUTAGE(f"S3 did not store {seconds}"), at) is Sent.HELD
    assert len(topic.posts) == 1


def test_a_cause_still_going_pages_again_at_15_minutes_saying_how_many_were_held() -> None:
    topic = Topic()
    paging = pager(topic)
    paging.offer("data", OUTAGE("first"), START)
    for minute in range(1, 15):
        paging.offer("data", OUTAGE(f"at {minute}"), START + timedelta(minutes=minute))
    assert paging.offer("data", OUTAGE("at 15"), START + timedelta(minutes=15)) is Sent.SENT
    first, again = topic.bodies
    assert first.startswith("shadow data: A write S3 refuses\n")
    assert again.startswith(
        "shadow data: A write S3 refuses. Repeated: 16 alarms of this cause since "
        "2026-11-27T14:00Z, "
        "14 of them held\n"
    )
    for minute in range(16, 31):
        paging.offer("data", OUTAGE(f"at {minute}"), START + timedelta(minutes=minute))
    # The count of held alarms starts again at each page: minutes 16 to 29.
    assert topic.bodies[-1].startswith(
        "shadow data: A write S3 refuses. Repeated: 31 alarms of this cause since "
        "2026-11-27T14:00Z, "
        "14 of them held\n"
    )


def test_a_cause_that_lasts_a_whole_day_pages_27_times() -> None:
    topic = Topic()
    paging = pager(topic)
    for step in range(0, 24 * 60 * 60, 5):
        paging.offer("supervisor", OUTAGE("S3 did not answer"), START + timedelta(seconds=step))
    assert len(topic.posts) == 27, "4 in the first hour and then one an hour"


def test_after_the_first_hour_a_cause_pages_once_an_hour() -> None:
    topic = Topic()
    paging = pager(topic)
    sent = []
    for minute in range(0, 4 * 60):
        at = START + timedelta(minutes=minute)
        if paging.offer("data", OUTAGE("down"), at) is Sent.SENT:
            sent.append(minute)
    assert sent == [0, 15, 30, 45, 105, 165, 225]


def test_a_second_cause_pages_at_once_while_the_first_is_held() -> None:
    topic = Topic()
    paging = pager(topic)
    paging.offer("data", OUTAGE("down"), START)
    assert paging.offer("data", OUTAGE("down"), START + timedelta(minutes=1)) is Sent.HELD
    assert paging.offer("data", OTHER("restarted"), START + timedelta(minutes=2)) is Sent.SENT
    assert (
        paging.offer("data", OUTAGE("down", scope="x"), START + timedelta(minutes=3)) is Sent.SENT
    )
    assert len(topic.posts) == 3


def test_one_cause_pages_once_across_the_host_and_a_scoped_kind_pages_per_component() -> None:
    topic = Topic()
    paging = pager(topic)
    # A store that does not answer is one fault on the host, whichever component meets it.
    assert paging.offer("data", OUTAGE("down"), START) is Sent.SENT
    assert paging.offer("execution", OUTAGE("down"), START + timedelta(minutes=5)) is Sent.HELD
    # The receive loop scopes its kinds by component, so two components' queues page apart.
    stopped = OTHER("stopped receiving")
    assert paging.offer("data", stopped.within("data"), START) is Sent.SENT
    assert paging.offer("risk", stopped.within("risk"), START + timedelta(minutes=1)) is Sent.SENT


def test_an_attempt_and_its_outcome_are_two_causes_and_both_page() -> None:
    from ithildinruntime.execution.alarms import PROCESS_ENDING, PROCESS_ENDS
    from ithildinruntime.runtime.supervisor.alarms import (
        START_UNRECORDED,
        START_UNWRITTEN,
        STARTS_UNREAD,
    )

    topic = Topic()
    paging = pager(topic)
    from ithildinruntime.runtime.supervisor.alarms import RUN_HALT_IN_PLACE, RUN_HALT_UNSTORED

    pairs = (
        (PROCESS_ENDING, PROCESS_ENDS),
        (STARTS_UNREAD, START_UNRECORDED),
        (RUN_HALT_UNSTORED, RUN_HALT_IN_PLACE),
    )
    for kinds in pairs:
        for second, kind in enumerate(kinds):
            assert paging.offer("x", kind("x", scope="a"), START + timedelta(seconds=second)) is (
                Sent.SENT
            )
    assert paging.offer("x", START_UNWRITTEN("x", scope="a"), START) is Sent.SENT


def test_the_first_page_after_a_cause_ended_names_the_alarms_held_before() -> None:
    topic = Topic()
    paging = pager(topic)
    paging.offer("supervisor", OUTAGE("first"), START)
    for minute in (1, 2, 3):
        paging.offer("supervisor", OUTAGE("held"), START + timedelta(minutes=minute))
    later = START + timedelta(minutes=3) + CAUSE_ENDS_AFTER
    assert paging.offer("supervisor", OUTAGE("again"), later) is Sent.SENT
    assert topic.bodies[-1].startswith(
        "shadow supervisor: A write S3 refuses. Before this, 3 alarms of this cause from "
        "2026-11-27T14:00Z "
        "to 2026-11-27T14:03Z were held and not paged\n"
    )


def test_a_cause_ended_keeps_its_held_count_while_other_causes_come_and_go() -> None:
    topic = Topic()
    paging = pager(topic)
    paging.offer("data", OUTAGE("first"), START)
    paging.offer("data", OUTAGE("held"), START + timedelta(minutes=1))
    # Another cause arrives between one and two hours later, which forgets nothing yet.
    paging.offer("data", OTHER("x"), START + timedelta(minutes=1) + 1.5 * CAUSE_ENDS_AFTER)
    paging.offer("data", OUTAGE("again"), START + timedelta(minutes=1) + 1.9 * CAUSE_ENDS_AFTER)
    assert "Before this, 1 alarms of this cause" in topic.bodies[-1]


def test_a_held_count_older_than_two_hours_is_not_named() -> None:
    topic = Topic()
    paging = pager(topic)
    paging.offer("data", OUTAGE("first"), START)
    paging.offer("data", OUTAGE("held"), START + timedelta(minutes=1))
    later = START + timedelta(minutes=1) + 2 * CAUSE_ENDS_AFTER
    assert paging.offer("data", OUTAGE("again"), later) is Sent.SENT
    assert "Before this" not in topic.bodies[-1]


def test_a_cause_ended_long_ago_is_forgotten() -> None:
    topic = Topic()
    paging = pager(topic)
    for n in range(100):
        paging.offer("data", OTHER("x", scope=str(n)), START)
    paging.offer("data", OTHER("x", scope="new"), START + 2 * CAUSE_ENDS_AFTER)
    assert len(paging._causes) == 1


def test_a_cause_silent_for_an_hour_has_ended_and_its_next_alarm_begins_it_again() -> None:
    topic = Topic()
    paging = pager(topic)
    paging.offer("data", OUTAGE("down"), START)
    assert paging.offer("data", OUTAGE("down"), START + timedelta(minutes=50)) is Sent.SENT
    assert "Repeated: 2 alarms" in topic.bodies[-1], "a cause seen 50 minutes ago still goes on"
    later = START + timedelta(minutes=50) + CAUSE_ENDS_AFTER
    assert paging.offer("data", OUTAGE("down"), later) is Sent.SENT
    assert "Repeated" not in topic.bodies[-1], "a cause silent for an hour begins again"


def test_a_page_has_three_lines_what_happened_what_to_run_and_its_row() -> None:
    page = page_of("paper", "execution", OUTAGE("S3 did not store k", clears=Clears.BY_MODE))
    first, second, third = page.body.split("\n")
    assert first == "paper execution: A write S3 refuses"
    assert second == (
        "Run first: ithildin halt explain. Who clears: the operator or the owner, and on a "
        "live account the owner alone."
    )
    assert third == f'Row: "A write S3 refuses" in {RUNBOOK}#alarms-on-storage-and-backups'
    assert page.title == "ithildin paper: test.outage"


def test_the_rows_link_reaches_a_heading_of_the_runbook() -> None:
    text = (Path(__file__).resolve().parents[1] / "docs" / "halts-and-drills.md").read_text()
    for section in ("Alarms on storage and backups", "Alarms of the alert channel"):
        assert anchor(section) in anchors(text)


def stepped(step: str) -> Kind:
    """`OUTAGE` with `step` as its fixed step, the one text of a page's first line that can grow."""
    return Kind(OUTAGE.cause, OUTAGE.section, OUTAGE.row, OUTAGE.first, step=step)


@pytest.mark.parametrize("unit", ["a", "é", "€", "😀"])
def test_a_page_too_long_is_cut_in_its_first_line_and_keeps_its_second_and_third(unit) -> None:
    alarm = stepped(unit * 9000)("x")
    page = page_of("live", "data", alarm)
    assert len(page.body.encode()) <= PAGE_BYTES
    first, second, third = page.body.split("\n")
    assert first.endswith("…") and first.startswith("live data: ")
    assert second == page_of("live", "data", OUTAGE("x")).body.split("\n")[1]
    assert third == page_of("live", "data", OUTAGE("x")).body.split("\n")[2]
    assert len(page.body.encode()) > PAGE_BYTES - 8, "the cut keeps as much as fits"


def test_a_page_that_fits_is_not_cut() -> None:
    page = page_of("live", "data", stepped("x" * 100)("x" * 9000))
    assert "…" not in page.body


def test_a_page_of_exactly_4096_bytes_is_whole_and_one_byte_more_is_cut() -> None:
    bare = len(page_of("live", "data", stepped("x")("x")).body.encode()) - 1
    exact = page_of("live", "data", stepped("x" * (PAGE_BYTES - bare))("x"))
    assert len(exact.body.encode()) == PAGE_BYTES and "…" not in exact.body
    over = page_of("live", "data", stepped("x" * (PAGE_BYTES - bare + 1))("x"))
    assert len(over.body.encode()) <= PAGE_BYTES and "…" in over.body


# A reason as the send stage writes one: an instrument, a quantity, a client and a broker order
# id, a price and an account figure. A page leaves the platform, so none of them may.
BOOK = (
    "AAPL",
    "1234",
    "ith-chan-20261103T210000Z-02",
    "sim-o-1",
    "187.42",
    "52,318.07",
)
BOOK_REASON = (
    "the plan's orders stand so: ith-chan-20261103T210000Z-02 to buy 1234 AAPL at a limit of "
    "187.42, Acknowledged as sim-o-1, and the account's equity reads 52,318.07"
)
# The kinds whose fixed step a page carries, since a person takes it from the phone or at once.
STEPPED = {
    "channel.pages-near-limit",
    "command.execution-halted",
    "command.strategies-unknown",
    "command.strategy-unloaded",
    "execution.claim-wait-long",
    "execution.close-leg-open",
    "execution.close-planned",
    "execution.close-read",
    "execution.given-up",
    "execution.held",
    "execution.in-doubt",
    "execution.legs-stand",
    "execution.lone-leg-stands",
    "execution.lone-leg-untimed",
    "execution.nothing-sent",
    "execution.outside-lost",
    "execution.outside-pull",
    "execution.process-ending",
    "execution.process-ends",
    "execution.start-fault",
    "execution.switch-cancel-late",
    "execution.switch-not-done",
    "execution.taken-over",
    "loop.halt-dropped",
    "loop.holding",
    "monitoring.checkpoint-wrong",
    "monitoring.journal-moved",
    "monitoring.paper-differs",
    "monitoring.release-differs",
    "monitoring.switch-late",
    "monitoring.switch-unread",
    "supervisor.cancel-unsettled",
    "supervisor.hold-unfinished",
    "supervisor.launch-unread",
    "supervisor.machine-changed",
    "supervisor.outcome-mismatch",
    "supervisor.registration-lost",
    "supervisor.retired",
    "supervisor.retiring-unmeasured",
    "supervisor.run-halt-in-place",
    "supervisor.run-halt-unstored",
    "supervisor.unclean-hold",
}
# The kinds whose step is a cancel or a check at the broker's site, which says what shadow asks.
SITE_STEPPED = {
    "command.execution-halted",
    "command.strategies-unknown",
    "execution.claim-wait-long",
    "execution.given-up",
    "execution.in-doubt",
    "execution.legs-stand",
    "execution.nothing-sent",
    "execution.switch-cancel-late",
    "execution.switch-not-done",
    "execution.taken-over",
    "monitoring.switch-late",
    "monitoring.switch-unread",
    "supervisor.cancel-unsettled",
    "supervisor.machine-changed",
    "supervisor.outcome-mismatch",
    "supervisor.registration-lost",
    "supervisor.retired",
    "supervisor.retiring-unmeasured",
    "supervisor.unclean-hold",
}


def test_a_page_carries_no_order_position_price_or_account_figure_its_reason_names() -> None:
    alarm = OUTAGE(BOOK_REASON, scope="ith-chan-20261103T210000Z-02:AAPL")
    page = page_of("paper", "execution", alarm)
    for named in BOOK:
        assert named not in page.body and named not in page.title
    assert page.body.split("\n")[0] == "paper execution: A write S3 refuses"
    assert page.title == "ithildin paper: test.outage"
    # A repeat's and a held count's words are counts and times, never the reason.
    again = page_of("paper", "execution", alarm, ". Repeated: 3 alarms of this cause")
    assert again.body.split("\n")[0] == (
        "paper execution: A write S3 refuses. Repeated: 3 alarms of this cause"
    )


def test_every_kind_pages_its_row_title_and_its_step_and_no_reason() -> None:
    from tests.test_alarms import every_kind

    kinds = every_kind()
    assert len(kinds) >= 40, "the walk found the package's kinds"
    for kind in kinds:
        page = page_of("live", "execution", kind(BOOK_REASON, scope="AAPL"))
        said = f"{kind.row}. {kind.step}" if kind.step else kind.row
        assert kind.row.strip(), kind.cause
        assert page.body.split("\n")[0] == f"live execution: {said}", kind.cause
        assert page.title == f"ithildin live: {kind.cause}", kind.cause
        for named in BOOK:
            assert named not in page.body, (kind.cause, named)


def test_the_kinds_with_a_step_are_the_written_ones_and_each_names_no_book() -> None:
    from tests.test_alarms import every_kind

    stepped = {kind.cause: kind for kind in every_kind() if kind.step}
    assert set(stepped) == STEPPED
    for kind in stepped.values():
        # A fixed step names no order or quantity, so its one number is the cancel cutoff's.
        # A digit inside a name, such as S3's, counts no order.
        assert set(re.findall(r"(?<![A-Za-z])\d+", kind.step)) <= {str(CANCEL_CUTOFF)}, kind.cause
        assert "\n" not in kind.step
        page = page_of("paper", "supervisor", kind(BOOK_REASON))
        assert kind.step in page.body.split("\n")[0]
        # Where the reason gave its step at the broker's site through `site_step`, the
        # fixed step says what shadow, with no site, asks instead.
        assert (ON_SHADOW in kind.step) is (kind.cause in SITE_STEPPED), kind.cause


def test_a_kill_switch_step_names_the_entry_its_page_pulls() -> None:
    from ithildinruntime.execution.alarms import CLAIM_WAIT_LONG
    from ithildinruntime.execution.send import CLAIM_ENTRY
    from ithildinruntime.runtime.alarms import (
        EXECUTION_HALTED,
        STRATEGIES_UNKNOWN,
        STRATEGY_UNLOADED,
    )
    from ithildinruntime.runtime.entry import STRATEGIES_UNKNOWN_ENTRY, STRATEGY_UNLOADED_ENTRY
    from ithildinruntime.runtime.restarts import HALTED_ENTRY
    from ithildinruntime.runtime.supervisor import RUN_HALT_ENTRY
    from ithildinruntime.runtime.supervisor.alarms import RUN_HALT_IN_PLACE, RUN_HALT_UNSTORED

    assert pull_step("<account>", CLAIM_ENTRY) in CLAIM_WAIT_LONG.step
    assert pull_step("<account>", HALTED_ENTRY) in EXECUTION_HALTED.step
    assert pull_step("<account>", STRATEGY_UNLOADED_ENTRY) in STRATEGY_UNLOADED.step
    assert pull_step("<account>", STRATEGIES_UNKNOWN_ENTRY) in STRATEGIES_UNKNOWN.step
    for kind in (RUN_HALT_IN_PLACE, RUN_HALT_UNSTORED):
        assert pull_step("<account>", RUN_HALT_ENTRY) in kind.step


def test_a_step_names_the_fixed_entry_a_reason_s3_may_not_have_stored_asks_to_pull() -> None:
    # These reasons ask for a pull where S3 or the journal did not take a write, so
    # `ithildin halt explain` cannot print them, and the step carries the entry itself.
    from ithildinruntime.execution.alarms import HELD, NOTHING_SENT, PROCESS_ENDING, PROCESS_ENDS
    from ithildinruntime.execution.holds import LOST_ENTRY
    from ithildinruntime.monitoring.alarms import JOURNAL_MOVED
    from ithildinruntime.runtime.execution_worker import LOSS_ENTRY
    from ithildinruntime.runtime.loop.alarms import HALT_DROPPED, HOLDING
    from ithildinruntime.runtime.supervisor.alarms import HOLD_UNFINISHED
    from ithildinruntime.runtime.supervisor.hold import HOLD_ENTRY

    named = {
        LOST_ENTRY: (HELD, NOTHING_SENT),
        LOSS_ENTRY: (PROCESS_ENDING, PROCESS_ENDS, HOLDING),
        HOLD_ENTRY: (HOLD_UNFINISHED,),
        # Its reason is stored. The name is written out, because the runbook's row gives it too.
        "journal-moved": (JOURNAL_MOVED,),
    }
    for entry, kinds in named.items():
        for kind in kinds:
            assert f"pull at once with {pull_step('<account>', entry)}" in kind.step, kind.cause
    # A dropped halt carries the halt it dropped whole, whose pull may be under any entry, such
    # as a hold's `hold-unstored`, so its step names none and falls back to a pull with no name.
    from ithildinruntime.core.broker_step import PULL_OWED

    assert HALT_DROPPED.step == PULL_OWED


def test_each_step_keeps_its_urgency_and_the_act_its_reason_asks_for() -> None:
    from ithildinruntime.core.broker_step import (
        CANCEL_NOW,
        CONSOLE_STEP,
        PULL_OWED,
        READ_REASON,
        pull_named,
    )
    from ithildinruntime.core.switch import clear_step
    from ithildinruntime.runtime.supervisor.alarms import OUTCOME_MISMATCH, UNCLEAN_HOLD
    from tests.test_alarms import every_kind

    stepped = {kind.cause: kind for kind in every_kind() if kind.step}
    for kind in stepped.values():
        # Read once, never twice.
        assert kind.step.count(READ_REASON) <= 1, kind.cause
        if re.search(r"\b[Pp]ull\b", kind.step):
            assert "at once" in kind.step or " now " in kind.step, kind.cause
    assert "cancel there at once" in CANCEL_NOW and "at the latest" in CANCEL_NOW
    # A page read past the cutoff still asks for the cancel, at once, of the orders it named to
    # cancel. An order of a close is named after that, so "those" never reads as one of them.
    asked = "at the latest. Where the cutoff has passed, cancel those at once all the same"
    assert CANCEL_NOW.index(asked) < CANCEL_NOW.index("Leave to fill any order it says closes")
    # No page's fixed step, the text a phone shows, asks a person to stop or cancel a close.
    for cause in ("execution.claim-wait-long", "command.execution-halted"):
        assert "rests alone on purpose, so it is no reason to pull" in stepped[cause].step, cause
    for kind in stepped.values():
        if "cancel any that does" in kind.step:
            assert "that does, other than an order of a close after" in kind.step, kind.cause
    planned, left = (stepped[f"execution.close-{end}"].step for end in ("planned", "leg-open"))
    for step in (planned, left):
        assert step.startswith(READ_REASON)
        assert "cancel no order of it, and close nothing by hand" in step
    assert "Leave the strategy off until `ithildin status` says the close is done" in planned
    assert "only the owner raising that cap lets it out" in left
    assert "For the kill switch or a hold of the account, the close waits for its clear" in left
    assert "For a loss stop nobody could read, find why the read failed" in left
    assert "For a rejection, tell the owner which journal entry" in left
    assert "For a match record too old, find why the supervisor runs no match" in left
    # A takeover's and a late cancel's reasons describe a switch already pulled and ask for no
    # pull at once, so their step is the cancel alone.
    for cause in ("execution.taken-over", "supervisor.cancel-unsettled"):
        assert stepped[cause].step == CANCEL_NOW, cause
    # Nothing was sent, so no cancel: the hold's pull, then the reason's step at the site.
    nothing = stepped["execution.nothing-sent"].step
    assert "cancel" not in nothing.lower().replace("check or cancel at", "")
    assert nothing.startswith(pull_named("hold-unstored"))
    assert "Then take the step its reason gives at the broker's site" in nothing
    for cause in ("execution.switch-not-done", "execution.switch-cancel-late"):
        assert CONSOLE_STEP in stepped[cause].step
    for kind in (UNCLEAN_HOLD, OUTCOME_MISMATCH):
        # A held strategy's own orders that add to a position, whatever the hour.
        assert "adds to a position" in kind.step
        assert "Where the cutoff has passed, or the day has no session" in kind.step
        assert "rests into the next session" in kind.step
    assert "pull at once with the command it gives" in PULL_ASKED
    # Only the kinds whose reason asks for a pull under an entry that varies, or that only the
    # halt a dropped halt carries names, fall back, where the
    # reason cannot be read at once, to a pull with no name, and say how to clear its entry.
    owed = {cause for cause, kind in stepped.items() if PULL_OWED in kind.step}
    assert owed == {"execution.outside-pull", "execution.outside-lost", "loop.halt-dropped"}
    assert "pull now with `ithildin switch pull --account <account>`" in PULL_OWED
    # The printed entry is cleared once the reason's own entry stands pulled, or once the reason
    # is read and names no entry to pull.
    assert (
        "Once the reason's own entry is pulled, or once the reason is read and names no entry to "
        f"pull, clear the printed one with {clear_step('<account>', '<printed name>')}" in PULL_OWED
    )
    assert "pull now" not in PULL_ASKED


def test_each_kind_monitoring_pages_with_a_step_is_one_its_claim_gives_back() -> None:
    # Monitoring's claim on a page stores the alarm's fields without a step, so a claim pushed
    # again takes its kind's step back from `monitoring.alarms.STEPS` by its cause. A kind with a
    # step missing there would lose it on a page pushed again.
    from ithildinruntime.monitoring.alarms import STEPS
    from tests.test_alarms import every_kind

    stepped = {k.cause: k.step for k in every_kind() if k.cause.startswith("monitoring.")}
    assert STEPS == {cause: step for cause, step in stepped.items() if step}
    assert STEPS


def test_a_title_is_plain_ascii_for_the_header() -> None:
    page = page_of("live", "data", Kind("test.é", "s", "r")("x"))
    page.title.encode("ascii")


def test_each_page_posts_its_title_and_a_high_priority() -> None:
    topic = Topic()
    pager(topic).offer("data", OUTAGE("down"), START)
    ((address, _, headers),) = topic.posts
    assert address == ADDRESS
    assert headers == {
        "Title": "ithildin shadow: test.outage",
        "Priority": "high",
        "Tags": "warning",
    }


def test_the_page_that_reaches_75_percent_of_the_limit_is_followed_by_one_that_says_so() -> None:
    topic = Topic()
    paging = pager(topic)
    for n in range(PAGES_WARN_AT):
        paging.offer("data", OTHER("restarted", scope=str(n)), START + timedelta(seconds=n))
    assert len(topic.posts) == PAGES_WARN_AT + 1
    near = topic.bodies[-1]
    assert near.startswith(
        "shadow channel: Pages a day reach 75% of the push server's daily limit. Past the limit"
    )
    # It names each record a refusal leaves, monitoring's journal line among them.
    assert "a claim with no sent record or a MONITORING line of the host's journal" in near
    for n in range(PAGES_WARN_AT, PAGES_WARN_AT + 10):
        paging.offer("data", OTHER("restarted", scope=str(n)), START + timedelta(seconds=n))
    assert sum("Pages a day reach 75%" in body for body in topic.bodies) == 1
    # The page about the count is counted too.
    assert paging._count.add(START.date()) == PAGES_WARN_AT + 10 + 2


def test_a_count_that_cannot_be_written_leaves_a_page_that_went_sent() -> None:
    class Unwritable(DayCount):
        def add(self, day: date) -> int:
            raise IsADirectoryError("pages.json")

    topic = Topic()
    paging = Pager(
        environment="shadow",
        address=ADDRESS,
        post=topic,
        repeats=REPEATS,
        load=Load(PAGES_A_DAY, PAGES_WARN_AT),
        count=Unwritable(),
    )
    assert paging.offer("monitoring", OTHER("restarted", scope="0"), START) is Sent.SENT
    assert len(topic.posts) == 1


def test_a_count_that_cannot_be_written_after_the_warning_leaves_the_page_sent() -> None:
    class SecondUnwritable(DayCount):
        def add(self, day: date) -> int:
            if self._pages >= 1:
                raise IsADirectoryError("pages.json")
            return super().add(day)

    topic = Topic()
    paging = Pager(
        environment="shadow",
        address=ADDRESS,
        post=topic,
        repeats=REPEATS,
        load=Load(10, 1),
        count=SecondUnwritable(),
    )
    # The first page crosses the warning's count, and the warning's own count fails.
    assert paging.offer("monitoring", OTHER("restarted", scope="0"), START) is Sent.SENT
    assert len(topic.posts) == 2


def test_a_refused_warning_whose_refusal_cannot_be_marked_leaves_the_page_sent() -> None:
    topic = Topic()
    answers = iter([200, 429])

    def post(address, body, headers) -> int:
        topic(address, body, headers)
        return next(answers)

    def unmarkable(refusal) -> None:
        raise IsADirectoryError("refused.json")

    paging = Pager(
        environment="shadow",
        address=ADDRESS,
        post=post,
        repeats=REPEATS,
        load=Load(10, 1),
        refused=unmarkable,
    )
    assert paging.offer("data", OTHER("restarted", scope="0"), START) is Sent.SENT
    assert len(topic.posts) == 2


def test_a_count_with_another_writers_pages_added_warns_once_as_it_crosses() -> None:
    topic = Topic()
    others = [0]
    paging = Pager(
        environment="shadow",
        address=ADDRESS,
        post=topic,
        repeats=REPEATS,
        load=Load(10, 5),
        count=SummedDayCount(DayCount(), lambda day: others[0]),
    )
    paging.offer("monitoring", OTHER("restarted", scope="0"), START)
    # The forwarder's pages carry the sum past 5 without ever landing on it.
    others[0] = 7
    paging.offer("monitoring", OTHER("restarted", scope="1"), START + timedelta(seconds=1))
    paging.offer("monitoring", OTHER("restarted", scope="2"), START + timedelta(seconds=2))
    assert sum("Pages a day reach 75%" in body for body in topic.bodies) == 1
    # A count the other writer's file cannot give reads as none of its pages.
    broken = SummedDayCount(DayCount(), lambda day: 1 // 0)
    assert broken.add(START.date()) == 1
    # A count below zero from the other writer takes nothing off this one's own.
    below = SummedDayCount(DayCount(), lambda day: -3)
    assert below.add(START.date()) == 1


def test_the_dead_man_ping_raises_on_any_answer_but_200_and_shows_no_address() -> None:
    service = Heartbeats()
    ping = dead_man_ping("https://hc-ping.example/secret-uuid", service)
    ping()
    assert service.pinged == ["https://hc-ping.example/secret-uuid"]
    # Whitespace around the body is no part of the answer.
    for body in (b"OK\r\n", b" OK\n", b"\tOK"):
        service.body = body
        ping()
    for status in (201, 204, 302):
        service.status = status
        with pytest.raises(PingRefused, match=f"HTTP {status}"):
            ping()
    service.status = 404
    with pytest.raises(PingRefused, match="HTTP 404") as raised:
        ping()
    service.error = OSError("https://hc-ping.example/secret-uuid is down")
    with pytest.raises(PingRefused, match="OSError") as again:
        ping()
    assert "secret-uuid" not in f"{raised.value} {again.value}"
    # The channel's heartbeat sends the ping it holds, and nothing to the push topic.
    topic = Topic()
    alerts = NtfyAlerts(pager(topic), lambda: START, ping=ping, record=lambda line: None)
    with pytest.raises(PingRefused):
        alerts.heartbeat()
    assert topic.posts == []
    NtfyAlerts(pager(Topic()), lambda: START, record=lambda line: None).heartbeat()


@pytest.mark.parametrize("answer", ["OK (not found)", "OK (rate limited)"])
def test_a_200_healthchecks_did_not_record_raises_naming_its_answer(answer: str) -> None:
    service = Heartbeats()
    service.body = f"{answer}\n".encode()
    ping = dead_man_ping("https://hc-ping.example/secret-uuid", service)
    with pytest.raises(PingRefused) as raised:
        ping()
    assert str(raised.value) == f"the heartbeat service answered HTTP 200 {answer}"


def test_any_other_200_raises_naming_its_length_and_never_its_words() -> None:
    service = Heartbeats()
    ping = dead_man_ping("https://hc-ping.example/secret-uuid", service)
    told = []
    bodies = (
        b"",
        b"ok\n",
        b"OK OK",
        b"hc-ping.example/secret-uuid",
        b"x" * (PING_ANSWER_BYTES - 1),
        b"x" * PING_ANSWER_BYTES,
    )
    for body in bodies:
        service.body = body
        with pytest.raises(PingRefused) as raised:
            ping()
        told.append(str(raised.value))
    assert told == [
        "the heartbeat service answered HTTP 200 with 0 bytes that are not OK",
        # The length is of the body as read, whitespace and all.
        "the heartbeat service answered HTTP 200 with 3 bytes that are not OK",
        "the heartbeat service answered HTTP 200 with 5 bytes that are not OK",
        "the heartbeat service answered HTTP 200 with 27 bytes that are not OK",
        f"the heartbeat service answered HTTP 200 with {PING_ANSWER_BYTES - 1} bytes that are "
        "not OK",
        f"the heartbeat service answered HTTP 200 with {PING_ANSWER_BYTES} bytes or more "
        "that are not OK",
    ]
    assert not any("secret" in said for said in told)


def test_the_ping_raises_the_one_refusal_monitoring_names_by_its_words() -> None:
    from ithildinruntime import core

    # monitoring may import only core, so the class the ping raises must be core's own.
    assert PingRefused is core.PingRefused


def test_the_count_of_pages_starts_again_each_utc_day() -> None:
    count = DayCount()
    day = START.date()
    assert [count.add(day) for _ in range(3)] == [1, 2, 3]
    assert count.add(day + timedelta(days=1)) == 1


def test_a_held_alarm_is_not_counted_as_a_page() -> None:
    topic = Topic()
    paging = pager(topic, load=Load(10, 2))
    for second in range(100):
        paging.offer("data", OUTAGE("down"), START + timedelta(seconds=second))
    assert len(topic.posts) == 1, "one page, and no page about the count"


@pytest.mark.parametrize("answer", ["status", "error"])
def test_a_refused_push_is_handed_over_with_no_address_and_waits_for_its_interval(answer) -> None:
    topic, refused = Topic(), []
    if answer == "status":
        topic.status = 429
    else:
        topic.error = ConnectionError(f"could not reach {ADDRESS}")
    paging = pager(topic, refused)
    assert paging.offer("data", OUTAGE("down"), START) is Sent.REFUSED
    (refusal,) = refused
    assert refusal == Refusal(
        "test.outage", START, "HTTP 429" if answer == "status" else "no answer: ConnectionError"
    )
    assert "secret-topic-name" not in repr(refusal) and "secret-topic-name" not in repr(paging)
    topic.status, topic.error = 200, None
    assert paging.offer("data", OUTAGE("down"), START + timedelta(minutes=1)) is Sent.HELD
    assert paging.offer("data", OUTAGE("down"), START + timedelta(minutes=15)) is Sent.SENT


def test_a_refused_page_is_not_counted() -> None:
    topic = Topic()
    topic.status = 429
    paging = pager(topic, load=Load(10, 1))
    paging.offer("data", OUTAGE("down"), START)
    topic.status = 200
    paging.offer("data", OTHER("restarted"), START)
    assert len(topic.posts) == 3, "the 429 one, the one that counts as first, and the count's page"


def test_monitorings_alerts_raise_on_a_refused_push_and_take_a_held_one() -> None:
    topic = Topic()
    now = [START]
    alerts = NtfyAlerts(pager(topic), lambda: now[0], record=lambda line: None)
    alerts.alarm(OUTAGE("down"))
    alerts.alarm(OUTAGE("down"))
    topic.status = 429
    with pytest.raises(PushRefused, match="test.other") as raised:
        alerts.alarm(OTHER("restarted"))
    assert "secret-topic-name" not in str(raised.value)
    assert topic.bodies[0].startswith("shadow monitoring: A write S3 refuses\n")
    with pytest.raises(TypeError):
        alerts.alarm("a reason")  # type: ignore[arg-type]


def test_monitorings_alerts_write_each_reason_to_the_journal_and_never_to_the_page() -> None:
    topic = Topic()
    lines: list[str] = []
    alerts = NtfyAlerts(pager(topic), lambda: START, record=lines.append)
    alerts.alarm(OUTAGE(BOOK_REASON, scope="AAPL"))
    alerts.push(OTHER(BOOK_REASON))
    # Each alarm, the held and the pushed alike, leaves its reason whole in the journal.
    assert [json.loads(line.removeprefix("MONITORING ")) for line in lines] == [
        {"alarm": "test.outage:AAPL", "reason": BOOK_REASON, "row": OUTAGE.row},
        {"alarm": "test.other", "reason": BOOK_REASON, "row": OTHER.row},
    ]
    # The line starts MONITORING, which the forwarder never pages.
    assert all(line.startswith("MONITORING {") for line in lines)
    for body in topic.bodies:
        for named in BOOK:
            assert named not in body
    # A journal that cannot take the line changes no page.
    broken = NtfyAlerts(pager(Topic()), lambda: START, record=lambda line: 1 // 0)
    broken.alarm(OUTAGE("x"))


def test_monitorings_line_is_written_before_the_push_so_a_push_that_raises_leaves_it() -> None:
    topic = Topic()
    topic.error = RuntimeError("the socket broke")
    lines: list[str] = []
    alerts = NtfyAlerts(pager(topic), lambda: START, record=lines.append)
    with pytest.raises(PushRefused):
        alerts.alarm(OUTAGE(BOOK_REASON))
    assert [json.loads(line.removeprefix("MONITORING ")) for line in lines] == [
        {"alarm": "test.outage", "reason": BOOK_REASON, "row": OUTAGE.row}
    ]
    assert lines == [monitoring_line(OUTAGE(BOOK_REASON))]


def test_the_pagers_own_warning_on_the_count_is_written_whole_before_its_page() -> None:
    topic = Topic()
    written: list = []
    paging = Pager(
        environment="shadow",
        address=ADDRESS,
        post=topic,
        repeats=REPEATS,
        load=Load(PAGES_A_DAY, PAGES_WARN_AT),
        record=written.append,
    )
    for n in range(PAGES_WARN_AT):
        paging.offer("data", OTHER("restarted", scope=str(n)), START + timedelta(seconds=n))
    assert [alarm.cause for alarm in written] == [PAGES_NEAR_LIMIT.cause]
    assert f"{PAGES_WARN_AT} pages went out today" in written[0].reason
    assert f"{PAGES_WARN_AT} pages" not in topic.bodies[-1]


class _Server(http.server.BaseHTTPRequestHandler):
    taken: list[tuple[str, bytes, dict]] = []
    status = 200

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"]))
        _Server.taken.append((self.path, body, dict(self.headers)))
        self.send_response(_Server.status)
        if _Server.status == 302:
            # A redirect is no page: followed, it would read as sent with nothing posted.
            self.send_header("Location", "/elsewhere")
        self.end_headers()

    def do_GET(self) -> None:
        _Server.taken.append((self.path, b"", dict(self.headers)))
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args) -> None:
        pass


class _Heartbeat(http.server.BaseHTTPRequestHandler):
    taken: list[tuple[str, bytes]] = []
    status = 200
    body = b"OK"

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"]))
        _Heartbeat.taken.append((self.path, body))
        self.send_response(_Heartbeat.status)
        if _Heartbeat.status == 302:
            self.send_header("Location", "/elsewhere")
        self.send_header("Content-Length", str(len(_Heartbeat.body)))
        self.end_headers()
        self.wfile.write(_Heartbeat.body)

    def do_GET(self) -> None:
        _Heartbeat.taken.append((self.path, b""))
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, *args) -> None:
        pass


@pytest.mark.parametrize(
    ("status", "body", "answer"),
    [
        (200, b"OK", (200, b"OK")),
        (200, b"OK (not found)", (200, b"OK (not found)")),
        (200, b"x" * 1000, (200, b"x" * PING_ANSWER_BYTES)),
        (302, b"", (302, b"")),
        (404, b"not found", (404, b"")),
    ],
)
def test_https_ping_returns_the_status_and_no_more_of_the_body_than_its_bound(
    status: int, body: bytes, answer: tuple[int, bytes]
) -> None:
    server = http.server.HTTPServer(("127.0.0.1", 0), _Heartbeat)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    _Heartbeat.taken.clear()
    _Heartbeat.status, _Heartbeat.body = status, body
    try:
        address = f"http://127.0.0.1:{server.server_address[1]}/check"
        assert https_ping(address) == answer
    finally:
        server.shutdown()
    # One empty post, and a redirect not followed.
    assert _Heartbeat.taken == [("/check", b"")]


@pytest.mark.parametrize("status", [200, 429, 302])
def test_https_post_returns_the_status_the_server_answered(status) -> None:
    server = http.server.HTTPServer(("127.0.0.1", 0), _Server)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    _Server.taken.clear()
    _Server.status = status
    try:
        address = f"http://127.0.0.1:{server.server_address[1]}/topic"
        assert https_post(address, "body ü".encode(), {"Title": "t"}) == status
    finally:
        server.shutdown()
    ((path, body, headers),) = _Server.taken
    assert (path, body, headers["Title"]) == ("/topic", "body ü".encode(), "t")
