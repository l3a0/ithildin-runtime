"""A new release's replay of an open sample's sessions, overnight on paper's VM.

docs/design.md's `### A strategy is judged over a sample, and runs unchanged through it`
gives the rule, and docs/architecture/06-runtime.md's `### A new release over an open sample,
on paper` how it runs. Paper takes new releases while a registered sample is open. The sample
goes on only while no release changes an order of the strategy it judges. So each release runs
every session of the sample again, and its orders are compared with the ones that session's own
release gives.

**What is compared.** The in-session comparison, `monitoring/paper.py`, already runs each
session again under the release it ran on, and stores the orders that replay emitted in
`emitted.json`. That file is the baseline. This job runs the session again under the newer
release, from the same recorded inputs, and compares the sample's strategy's orders alone, in the
order they were planned and on every field of `replay.ORDER_FIELDS` but the id. An id numbers an
order across every strategy's, so another strategy's change would move it.

**What each session keeps of its own.** Two things a replay reads would otherwise be today's.

1. The owner's caps, whose blob the owner may have rewritten since. `emitted.json` holds the
   bytes the in-session replay read.
2. The hash each stored file names its strategy's configuration by. It covers the file's bytes,
   a comment included, so a stage of a newer release would halt on an older file. The replay's
   table carries the recorded hashes, and the supervisor's own check of the decision path ends a
   sample whose strategy's settings, model or costs changed.

**What is owed.** `SampleOwed` names each sample the journal says is open, and each one that ended
with a verdict to give and has none settled through its last session. A session run on this
release needs no replay. Where no session stored a decision there is nothing to compare, so
nothing is owed.

**How a sample's replay ends**, once every session has a result under this release.

1. **A difference** stops it at the first session that shows one. It stores a `ReleaseDiffers`
   and pages. Paper can be rolled back before it runs a decision on the release, and then the
   sample goes on. Once it has run one, the supervisor ends the sample from that record.
2. **A decision that could not be read** leaves the replay owed. It pages once for each set of
   such decisions and reasons, and never reads as equal. A decision counts here where a stage
   halts under this release and not in the session's own replay, or in other words, since a file
   of another format halts a stage as a changed rule does.
3. **No order compared** over the sessions run again is no evidence, so the replay stays owed.
4. **Every order equal** stores a `ReplaysSettled`. One release then gives the recorded orders of
   every session, so it settles what every earlier release owed too.

**Its time.** Each session's result is stored as it ends, so a try that stops leaves the next one
the first session that is missing. `LIMIT` bounds the time one release's replay of one sample
takes over all its nights, and a page goes out at `load.NEAR` of it. At the limit the release's
replay stops for good, a page says so, and the debt waits for a later release.

It only reads the run's stores. It writes its own records and its claims on its pages, all in
monitoring's part of the bucket. It holds no broker key, calls no broker, and writes no journal
entry. Nothing it finds holds back a promotion, a rollback or a session.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from itertools import zip_longest
from typing import Protocol, override

from ithildinruntime.core import (
    EMITTED_OUTPUT,
    RELEASE_REPLAY_FORMAT,
    REPLAY_STAGE,
    SEND_STAGE,
    VERDICT_ENDS,
    Alarm,
    BlobRef,
    BlobStore,
    CodecError,
    DecisionReplay,
    DecisionReplayed,
    DecisionResult,
    Halt,
    Mode,
    OrderIntent,
    Outage,
    Plan,
    ReleaseDiffers,
    ReplaysSettled,
    SessionReplayed,
    SessionTable,
    Storage,
    decode,
    encode,
    output_key,
    page_claim_key,
    pages_prefix,
    plan_key,
    read_plan,
    release_differs_key,
    release_differs_prefix,
    release_replay_prefix,
    release_replays_prefix,
    release_said,
    replay_settled_key,
    replays_settled_prefix,
    result_key,
    run_part,
    session_replayed_key,
    session_unread_key,
    what_ran,
)
from ithildinruntime.journal import Journal, SampleOpenedEntry, View, decided_since, record_of

from .alarms import RELEASE_DIFFERS, RELEASE_REPLAY_TIME, RELEASE_UNREAD
from .load import NEAR
from .pages import Paged, Pages
from .paper import (
    DecisionEmitted,
    Emitted,
    EmittedOrders,
    _alike,
    emitted_by,
    halts_of,
)
from .replay import (
    ORDER_FIELDS,
    Compared,
    DecisionCompared,
    Replayed,
    Replayer,
    ReplayUnreadable,
    _Comparing,
    _Reads,
    _Shadow,
    _through,
)

__all__ = ["ReleaseReplay"]

# The most time one release's replay of one sample may take, summed over its nights. A night's
# window is about 15 hours, and a sample of 505 sessions, the size design.md designs for, was
# estimated at 3 to 11 hours from shadow's in-session replays.
LIMIT = timedelta(hours=12)
# What starts each page's claim, so a sweep of the claims pushes this job's alone again.
_PAGE = "release-replay"
_COMPARED = tuple(name for name in ORDER_FIELDS if name != "client_order_id")


@dataclass(frozen=True)
class SampleOwed:
    """A sample whose sessions a release has to run again, from its opening through `through`.

    `ended_at` is when it ended with a verdict to give, and `None` while it is open.
    """

    seq: int
    opened: SampleOpenedEntry
    through: date
    ended_at: datetime | None


@dataclass(frozen=True)
class Run:
    """One session's run, as its plan and its comparison's result name it.

    `release` is `core.what_ran`'s name for the release and its bundle.
    `strategies` are the ones the plan ran, in its order, and `config_hashes` the hash each
    stored file of the run names a strategy's configuration by.
    """

    run: str
    release: str
    decisions: tuple[datetime, ...]
    strategies: tuple[str, ...]
    config_hashes: Mapping[str, str]


@dataclass(frozen=True)
class Setting:
    """What runs one session's decisions again under this release.

    `send_inputs` are the stages its send stage reads, and `replayer` makes the replayer that
    reads the caps it is handed in place of the account's own.
    """

    send_inputs: tuple[str, ...]
    replayer: Callable[[bytes], Replayer]


class Settings(Protocol):
    """Gives one run's `Setting`, or raises `ReplayUnreadable` where this release cannot run it."""

    def __call__(self, run: Run) -> Setting: ...


@dataclass(frozen=True)
class _Session:
    """One session of the sample, and what its own release's comparison left.

    `emitted` is why its orders cannot be read, where they cannot.
    """

    day: date
    run: Run
    emitted: EmittedOrders | str
    decisions: tuple[datetime, ...]


def samples_owed(
    view: View, sessions: SessionTable, now: datetime, built_at: Callable[[int], datetime]
) -> tuple[SampleOwed, ...]:
    """The open sample first, since its difference can still be rolled back, and then each one that
    ended with a verdict to give, newest first. `built_at` gives an entry's time by its number."""
    ends = {}
    for number, end in sorted(view.sample_ends.items()):
        ends.setdefault(end.opened, (number, end))
    today = sessions.opened_by(now).day
    still_open, ended = [], []
    for seq, opened in sorted(view.samples.items(), reverse=True):
        if seq not in ends:
            still_open.append(SampleOwed(seq, opened, today, None))
            continue
        number, end = ends[seq]
        if end.cause in VERDICT_ENDS:
            at = built_at(number)
            ended.append(SampleOwed(seq, opened, sessions.opened_by(at).day, at))
    return (*still_open, *ended)


class ReleaseReplay:
    """One try of the job, which replays what `release` owes until it is done or told to stop.

    `release` names the release and the strategy bundle it runs together, as `core.what_ran` does,
    in every record, key and comparison here, because a bundle that moves under one image can
    change an order as a new image can.

    `night` names the night the try belongs to, so a session that could not be read is run again
    the next one. `settings` builds a run's replayer from this release, `stop` says whether the
    try's time is over, and `say` takes a line for the host's log, which names no order.
    """

    def __init__(
        self,
        *,
        store: BlobStore,
        storage: Storage,
        pages: Pages,
        mode: Mode,
        deployment: str,
        account: str,
        release: str,
        night: date,
        sessions: SessionTable,
        settings: Settings,
        now: Callable[[], datetime],
        monotonic: Callable[[], float],
        stop: Callable[[], bool],
        say: Callable[[str], None],
        limit: timedelta = LIMIT,
    ) -> None:
        self._store = store
        self._storage = storage
        self._pages = pages
        self._mode = Mode(mode)
        self._deployment = deployment
        self._account = account
        self._release = release
        self._night = night
        self._sessions = sessions
        self._settings = settings
        self._now = now
        self._monotonic = monotonic
        self._stop = stop
        self._say = say
        self._limit = limit
        self._journal = Journal(store, account)
        self._entries: _Shadow | None = None
        self._refused = False

    @property
    def unsent(self) -> bool:
        """Whether a page of this job's has no record that it went and a later try can push it.

        A claim nobody can read is left out. It has paged already, and each later try would page
        it again.
        """
        return self._refused or bool({*self._pages.owed} - {*self._pages.unread})

    def run(self) -> bool:
        """Whether nothing is left to replay under this release tonight."""
        view = self._journal.view()
        owed = samples_owed(view, self._sessions, self._now(), self._built_at)
        if not owed:
            self._say("no sample is open and none waits for its verdict, so nothing is replayed")
        for sample in owed:
            if not self._sample(view, sample):
                return False
        return True

    def _built_at(self, seq: int) -> datetime:
        return next(iter(self._journal.read(seq - 1))).built_at

    # One sample

    def _sample(self, view: View, sample: SampleOwed) -> bool:
        """Whether nothing of `sample` is left to replay under this release tonight."""
        opened = sample.opened
        name = opened.registration
        self._send_again(sample)
        # A strategy may trade on after its sample ended, and those sessions are not the sample's.
        decided = {
            day: times
            for day, times in decided_since(
                view, sample.seq, opened.strategy, self._sessions
            ).items()
            if day <= sample.through
        }
        if sample.ended_at is not None and self._answered(sample, decided):
            return True
        ran = self._ran(sample, decided)
        if not ran:
            self._say(f"sample {name} holds no decision yet, so it owes nothing")
            return True
        stored, spent = self._stored(sample)
        results = {one.day: stored.get(one.day) for one in ran if self._owed(one)}
        for one in ran:
            if not self._owed(one):
                continue
            made = results[one.day]
            if made is None:
                if self._stop():
                    return False
                if spent >= self._limit.total_seconds():
                    self._late(sample, results, spent)
                    return True
                made = self._replay(sample, one)
                if made is None:
                    return False
                results[one.day] = made
                spent += made.seconds
                self._near(sample, results, spent)
            if made.ending(DecisionReplay.DIFFERS):
                self._differs(sample, made, ran)
                return True
        self._finish(sample, ran, [one for one in results.values() if one is not None])
        return True

    def _owed(self, session: _Session) -> bool:
        """Whether this release has to run the session again, which it does unless it ran it."""
        return session.run.release != self._release

    def _ran(
        self, sample: SampleOwed, decided: Mapping[date, tuple[datetime, ...]]
    ) -> list[_Session]:
        """Each session of the sample this release answers for, in order.

        One with no plan, or whose every decision a stage before the send stage halted, holds no
        order to compare and no decision of the sample's. One the journal holds a decision of
        and no plan names is a lost record rather than an empty session.
        """
        found = []
        for day in sorted(self._sessions.sessions):
            if not sample.opened.session <= day <= sample.through:
                continue
            run = run_part(self._mode, day, day)
            data = self._storage.find_blob(plan_key(self._deployment, run))
            try:
                plan = None if data is None else read_plan(data)
            except CodecError as error:
                raise Halt(f"the plan of {run} is none this release reads: {error}") from None
            if plan is None or not plan.decisions:
                if day in decided:
                    raise Halt(f"the journal holds a decision of {run}, and no plan names one")
                continue
            session = self._recorded(day, plan, decided.get(day, ()))
            if session is not None:
                found.append(session)
        return found

    def _recorded(self, day: date, plan: Plan, decided: tuple[datetime, ...]) -> _Session | None:
        """The session as its plan and its own comparison left it, or `None` where it is empty."""
        times = tuple(one.at for one in plan.decisions)
        names = tuple(dict.fromkeys(name for one in plan.decisions for name in one.strategies))
        ran = what_ran(plan.release, plan.bundle)
        if ran == self._release:
            # This release's own session, which stands as it is.
            run = Run(plan.run, ran, times, names, {})
            return _Session(day, run, "", decided) if decided else None
        emitted, hashes = self._emitted(plan.run, times[-1])
        run = Run(plan.run, ran, times, names, hashes)
        if isinstance(emitted, str):
            return _Session(day, run, emitted, decided) if decided else None
        if all(one.end is Emitted.HALTED for one in emitted.decisions) and not decided:
            return None
        return _Session(day, run, emitted, decided)

    def _emitted(self, run: str, last: datetime) -> tuple[EmittedOrders | str, Mapping[str, str]]:
        """What the session's own comparison stored, with the hashes it carries, or why not."""
        key = result_key(self._deployment, run, last, REPLAY_STAGE)
        wanted = output_key(self._deployment, run, last, REPLAY_STAGE, EMITTED_OUTPUT)
        try:
            result = self._storage.read_result(key, last)
            if result is None:
                return f"{key} is not stored, so no orders of its own release are recorded", {}
            listed = next((ref for ref in result.outputs if ref.key == wanted), None)
            if result.halt is not None or listed is None:
                return f"{key} lists no {EMITTED_OUTPUT}.json", {}
            found = self._storage.read_output(key, result, listed, last, EmittedOrders)
        except Outage:
            raise
        except Halt as halt:
            return halt.reason, {}
        return found.entries[0], result.header.config_hashes

    def _answered(self, sample: SampleOwed, decided: Mapping[date, tuple[datetime, ...]]) -> bool:
        """Whether a release already settled an ended sample through its last session."""
        name, home = sample.opened.registration, self._home(sample)
        folder = replays_settled_prefix(self._deployment, home, name)
        last = max(decided, default=None)
        for key in self._store.list(folder, None):
            if last is not None and key.removeprefix(folder).partition("/")[0] >= last.isoformat():
                return True
        return False

    def _home(self, sample: SampleOwed) -> str:
        """The run of the sample's first session, whose folder holds its replays."""
        day = sample.opened.session
        return run_part(self._mode, day, day)

    # One session

    def _keys(self, sample: SampleOwed, day: date) -> tuple[str, str]:
        """Where a session's result goes, and where one goes that is run again another night."""
        named = (self._deployment, self._home(sample), sample.opened.registration, self._release)
        return session_replayed_key(*named, day), session_unread_key(*named, day, self._night)

    def _stored(self, sample: SampleOwed) -> tuple[dict[date, SessionReplayed], int]:
        """Each session's result under this release that stands tonight, and the seconds every
        result took, those of an earlier night that could not be read included."""
        named = (self._deployment, self._home(sample), sample.opened.registration, self._release)
        found, spent = {}, 0
        for key in self._store.list(release_replay_prefix(*named), None):
            one = decode(self._storage.read_blob(key), SessionReplayed)
            spent += one.seconds
            if key in self._keys(sample, one.session):
                found[one.session] = one
        return found, spent

    def _replay(self, sample: SampleOwed, session: _Session) -> SessionReplayed | None:
        """Run one session again and store how it compared, or `None` where the try stopped."""
        began = self._monotonic()
        found = self._decisions(sample.opened.strategy, session)
        if found is None:
            return None
        made = SessionReplayed(
            format=RELEASE_REPLAY_FORMAT,
            account=self._account,
            registration=sample.opened.registration,
            strategy=sample.opened.strategy,
            session=session.day,
            ran=session.run.release,
            release=self._release,
            at=self._now(),
            seconds=math.ceil(self._monotonic() - began),
            decisions=found,
        )
        # A difference stands whatever else could not be read, and the rest is run again.
        final, again = self._keys(sample, session.day)
        retried = made.ending(DecisionReplay.UNREAD) and not made.ending(DecisionReplay.DIFFERS)
        self._storage.keep(again if retried else final, encode(made))
        return made

    def _decisions(self, strategy: str, session: _Session) -> tuple[DecisionReplayed, ...] | None:
        emitted = session.emitted
        if isinstance(emitted, str):
            end = DecisionReplay.UNRECORDED
            return tuple(DecisionReplayed(at, end, 0, emitted) for at in session.decisions)
        try:
            setting = self._settings(session.run)
        except ReplayUnreadable as unread:
            setting = unread.reason
        found = []
        again = None if isinstance(setting, str) else self._again(session.run, setting)
        caps = {hashlib.sha256(one).hexdigest(): one for one in emitted.caps}
        for one in emitted.decisions:
            if self._stop():
                return None
            found.append(self._decision(strategy, one, again, caps, str(setting)))
        return tuple(found)

    def _again(self, run: Run, setting: Setting) -> _Again:
        if self._entries is None:
            read = tuple((entry, record_of(entry)) for entry in self._journal.read())
            self._entries = _Shadow(read)
        reads = _Reads(
            self._storage,
            run.decisions,
            SEND_STAGE,
            setting.send_inputs,
            self._deployment,
            run.run,
            self._store,
            self._account,
            None,
            {},
            (),
        )
        return _Again(reads, self._entries, setting.replayer)

    def _decision(
        self,
        strategy: str,
        recorded: DecisionEmitted,
        again: _Again | None,
        caps: Mapping[str, bytes],
        why: str,
    ) -> DecisionReplayed:
        """One decision run again, and its orders of `strategy` compared with the recorded ones."""
        at = recorded.decision_at
        if recorded.end is Emitted.HALTED:
            said = "a stage before the send stage halted in the session, so it gave no order"
            return DecisionReplayed(at, DecisionReplay.HALTED, 0, said)
        read = caps.get(recorded.caps_sha256 or "")
        if recorded.end is Emitted.UNREAD or read is None:
            said = "the session's own comparison could not read the decision"
            return DecisionReplayed(at, DecisionReplay.UNRECORDED, 0, said)
        if again is None:
            return DecisionReplayed(at, DecisionReplay.UNREAD, 0, why)
        try:
            made = again.orders(recorded, read)
        except ReplayUnreadable as unread:
            return DecisionReplayed(at, DecisionReplay.UNREAD, 0, unread.reason)
        except Outage:
            raise
        except Halt as halt:
            return DecisionReplayed(at, DecisionReplay.UNREAD, 0, halt.reason)
        except Exception as error:
            said = f"the replay raised {type(error).__name__}"
            return DecisionReplayed(at, DecisionReplay.UNREAD, 0, said)
        ours = _of(strategy, recorded.orders)
        differing = _differing(ours, _of(strategy, made.values()))
        if differing:
            return DecisionReplayed(at, DecisionReplay.DIFFERS, len(ours), "; ".join(differing))
        return DecisionReplayed(at, DecisionReplay.EQUAL, len(ours), "every order is the same")

    # What a sample's replay ends as

    def _differs(self, sample: SampleOwed, made: SessionReplayed, ran: Sequence[_Session]) -> None:
        opened, home = sample.opened, self._home(sample)
        name = opened.registration
        folder = release_differs_prefix(self._deployment, home, name)
        record = ReleaseDiffers(
            format=RELEASE_REPLAY_FORMAT,
            account=self._account,
            registration=name,
            strategy=opened.strategy,
            release=self._release,
            session=made.session,
            ran=made.ran,
            at=self._now(),
        )
        # Before the page, so the supervisor ends the sample even where the page never goes.
        self._storage.keep(
            release_differs_key(self._deployment, home, name, self._release), encode(record)
        )
        wrong = len(made.ending(DecisionReplay.DIFFERS))
        # The supervisor ends the sample over any release that differs and ran a decision of it,
        # so an earlier one counts as much as this one.
        differing = {
            key.removeprefix(folder).removesuffix(".json") for key in self._store.list(folder, None)
        }
        traded = [one.run.release for one in ran if one.decisions and one.run.release in differing]
        if sample.ended_at is not None:
            then = (
                "The sample has ended, so nothing is rolled back for it, and its verdict waits "
                "for a release that gives every order"
            )
        elif traded:
            then = (
                f"Paper has run a decision on {release_said(traded[-1])}, whose replay changes an "
                "order, so the supervisor ends the sample at its next start, and no rollback "
                "brings it back"
            )
        else:
            back = ran[-1].run.release
            then = (
                "Paper has run no decision on it yet. Rolled back before the next session's first "
                f"decision, to {release_said(back)}, paper keeps the sample open"
            )
            if not self._explains(sample, back, ran):
                then += (
                    ", unless that release differs too, since its own replay has not settled the "
                    "sample"
                )
        self._page(
            sample,
            RELEASE_DIFFERS(
                f"the release {release_said(self._release)} changes {opened.strategy}'s "
                f"orders at {wrong} of {len(made.decisions)} decisions of "
                f"{made.session.isoformat()}, which ran on {release_said(made.ran)}, in "
                f"the sample {name}. {then}. Read {self._keys(sample, made.session)[0]}",
                scope=f"{name}:{self._release}",
            ),
            f"differs-{_short(self._release)}",
        )
        self._say(f"sample {name}: {made.session.isoformat()} differs under this release")

    def _explains(self, sample: SampleOwed, release: str, ran: Sequence[_Session]) -> bool:
        """Whether `release` is known to give the recorded orders of every session of `ran`."""
        others = [one.day for one in ran if one.run.release != release]
        if not others:
            return True
        folder = replays_settled_prefix(
            self._deployment, self._home(sample), sample.opened.registration
        )
        found = (key.removeprefix(folder).split("/") for key in self._store.list(folder, None))
        return any(by == f"{release}.json" and day >= max(others).isoformat() for day, by in found)

    def _finish(
        self, sample: SampleOwed, ran: Sequence[_Session], made: Sequence[SessionReplayed]
    ) -> None:
        """Every session has a result under this release, and none differs."""
        opened, name = sample.opened, sample.opened.registration
        missed = [
            (one.session, each)
            for one in made
            for each in one.ending(DecisionReplay.UNREAD, DecisionReplay.UNRECORDED)
        ]
        orders = sum(one.orders for one in made)
        said = f"sample {name}: {len(made)} of {len(ran)} sessions replayed, {orders} orders equal"
        if missed:
            self._unread(sample, missed)
            self._say(f"{said}, {len(missed)} decisions not read, so the replay stays owed")
            return
        if made and not orders:
            self._say(f"{said}, which is no evidence, so the replay stays owed")
            return
        last = ran[-1].day
        record = ReplaysSettled(
            format=RELEASE_REPLAY_FORMAT,
            account=self._account,
            registration=name,
            strategy=opened.strategy,
            release=self._release,
            ran=tuple(sorted({one.ran for one in made})),
            through=last,
            sessions=len(ran),
            replayed=len(made),
            orders=orders,
            at=self._now(),
        )
        key = replay_settled_key(self._deployment, self._home(sample), name, last, self._release)
        self._storage.keep(key, encode(record))
        self._say(f"{said}, so this release settles every replay owed through {last.isoformat()}")

    def _unread(self, sample: SampleOwed, missed: Sequence[tuple[date, DecisionReplayed]]) -> None:
        name = sample.opened.registration
        what = "\n".join(f"{one.decision_at.isoformat()} {one.why}" for _, one in missed)
        never = sum(one.end is DecisionReplay.UNRECORDED for _, one in missed)
        day, _ = missed[0]
        self._page(
            sample,
            RELEASE_UNREAD(
                f"the replay of the sample {name} under {release_said(self._release)} could "
                f"not read {len(missed)} decisions, the first in the session of {day.isoformat()}. "
                f"{never} of them have no recorded orders, which no later release can mend. "
                "The replay stays owed, and the sample's verdict waits. Read "
                f"{release_replays_prefix(self._deployment, self._home(sample), name)}",
                scope=name,
            ),
            f"unread-{hashlib.sha256(what.encode()).hexdigest()[:16]}",
        )

    def _near(
        self, sample: SampleOwed, results: Mapping[date, SessionReplayed | None], spent: int
    ) -> None:
        """Page once where the replay has taken `NEAR` of its limit."""
        if spent >= NEAR * self._limit.total_seconds():
            self._timed(sample, results, spent, "near", "Plan a shorter or a parallel replay")

    def _late(
        self, sample: SampleOwed, results: Mapping[date, SessionReplayed | None], spent: int
    ) -> None:
        then = "It stops there, so this release's replay stays owed until a later release's ends"
        self._timed(sample, results, spent, "late", then)
        self._say(f"sample {sample.opened.registration}: the time limit is spent")

    def _timed(
        self,
        sample: SampleOwed,
        results: Mapping[date, SessionReplayed | None],
        spent: int,
        level: str,
        then: str,
    ) -> None:
        name = sample.opened.registration
        done = sum(one is not None for one in results.values())
        self._page(
            sample,
            RELEASE_REPLAY_TIME(
                f"the replay of the sample {name} under {release_said(self._release)} has taken "
                f"{spent} seconds of the {self._limit.total_seconds():.0f} it may take, with "
                f"{done} of {len(results)} sessions replayed. {then}",
                scope=f"{name}:{level}",
            ),
            f"{level}-{_short(self._release)}",
        )

    # Pages

    def _page(self, sample: SampleOwed, alarm: Alarm, page: str) -> None:
        """Page `alarm` once for the sample, claimed beside its first run's own pages."""
        name = hashlib.sha256(sample.opened.registration.encode()).hexdigest()[:8]
        claim = page_claim_key(self._deployment, self._home(sample), f"{_PAGE}-{name}-{page}")
        if self._pages.page(alarm, claim) is Paged.REFUSED:
            self._refused = True

    def _send_again(self, sample: SampleOwed) -> None:
        """Push each page of this job's that an earlier try claimed and could not send.

        A claim too young to push again is held as owed, so the night is not done without it.
        """
        prefix = f"{pages_prefix(self._deployment, self._home(sample))}{_PAGE}-"
        self._pages.hold_unsent(prefix)
        if any(paged is Paged.REFUSED for _, paged in self._pages.resend(prefix)):
            self._refused = True


class _Again(_Comparing):
    """The replay of one stored session's decisions, over what `monitoring/replay.py` reads."""

    run = "paper"

    def __init__(
        self, stage: _Reads, entries: _Shadow, replayer: Callable[[bytes], Replayer]
    ) -> None:
        super().__init__(stage, _Unnamed(), lambda: None)  # type: ignore[arg-type]
        self._shadow = entries
        self._entries = entries
        self._replayer = replayer

    def orders(self, recorded: DecisionEmitted, caps: bytes) -> dict[str, OrderIntent]:
        """Each order this release's replay of a recorded decision emits, by its id.

        A stage it halts that the session's own replay did not, or halted in other words, leaves
        the decision unread, because a file this release cannot read halts a stage as a changed
        rule does.
        """
        at = recorded.decision_at
        found: list[dict[str, OrderIntent]] = []
        halts: list[str] = []

        def judge(made: Replayed) -> DecisionCompared:
            stored = {}
            for name, _ in made.halts:
                # A stage this release added has no stored result, and its orders need none.
                with suppress(ReplayUnreadable):
                    stored[name] = self._read(at, name)
            self._unanswered(at, stored, [record for _, record in self._entries.entries], made)
            halts.extend(halts_of(made))
            found.append(emitted_by(self._replayed(made, _through(self._entries, at)), at))
            return DecisionCompared(at, Compared.MATCHED, "")

        self._replayer(caps)(self._inputs(at, self._entries), self._report, judge)
        alone = [one for one in halts if not any(_alike(one, held) for held in recorded.halts)]
        if alone:
            raise ReplayUnreadable(f"halted under this release alone: {'; '.join(alone)}")
        return found[0]

    @override
    def _read(self, at: datetime, stage: str) -> DecisionResult:
        """`stage`'s result at `at`. One missing or spoilt leaves the decision unread, and a store
        that does not answer ends the try."""
        mine = self._stage
        key = result_key(mine.deployment, mine.plan_run, at, stage)
        found = mine.storage.read_result(key, at)
        if found is None:
            raise ReplayUnreadable(f"{key} is not stored")
        return found


class _Unnamed:
    """The stage decision a comparison names its reads to, for a job that writes no output file."""

    def names(self, ref: BlobRef) -> None:
        pass


def _of(strategy: str, orders: Iterable[OrderIntent]) -> list[OrderIntent]:
    return [one for one in orders if one.strategy == strategy]


def _differing(ours: Sequence[OrderIntent], theirs: Sequence[OrderIntent]) -> list[str]:
    """How the replay's orders differ from the recorded ones, which is empty where none does.

    The two sides pair by their place among the strategy's own orders.
    """
    said = []
    for mine, other in zip_longest(ours, theirs):
        if other is None:
            said.append(f"order {mine.client_order_id} is recorded and this release gives none")
        elif mine is None:
            said.append(f"order {other.client_order_id} is this release's alone")
        else:
            changed = [name for name in _COMPARED if getattr(mine, name) != getattr(other, name)]
            said += [
                f"order {mine.client_order_id} has another {name}: {getattr(mine, name)} recorded "
                f"and {getattr(other, name)} here"
                for name in changed[:1]
            ]
    return said


def _short(release: str) -> str:
    """The part of a release's name a page's claim holds, with the start of its bundle's hash."""
    digest, _, bundle = release.rpartition(":")[2].partition("-")
    return digest[:16] + (f"-{bundle[:16]}" if bundle else "")
