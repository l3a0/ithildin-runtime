"""Refuse an apply that can stop a cancel unless it runs in the window between sessions.

design.md's "Infrastructure code: when a change that can stop a cancel applies" says an
apply that touches execution, its roles and grants, its queue, the host's restart settings
and switch, or the stores of the journal, the halt state or the lease starts only inside the
window between sessions that 07-deployment.md's "When a refresh may run" defines. This is
that window's one check, which a refresh's check calls too once #11 builds it. Each apply
job pipes ``tofu show -json <plan>`` into it twice, after the plan and again just before
the apply, and the owner's hand apply runs it the same way.

1. **What the plan touches.** Every change counts, apart from two kinds that reach none of
   those: the session-ready check's module, `module.session_ready`, and a queue, rule,
   target or queue policy of the routes module whose key names another worker than
   execution. So the VM, its network and its template, every bootstrap role and grant, the
   runtime bucket and its settings, and execution's queue and the rules that wake it all
   count, and so does any resource this list does not know. A plan that touches none of
   them passes without reading anything else. Shadow's VM module, `module.vm`, is the one
   exception, because design.md's Decisions let shadow's VM refresh right after a merge's
   apply, even mid-session, until #11 builds the window for the refresh, while paper's VM
   keeps the window. #11 takes the exception out. The module also holds shadow's network
   and image build, which the exception covers too, since shadow holds no broker key.
2. **Whether a session is open.** It reads, for each of the environment's deployments and
   each of the last three days, the run named by that day. A run counts as open when its
   plan exists, or the host's start timer has fired that day, and its stop does not exist,
   until the later of the stop timer's firing that day and an hour past the run's end, and
   `PAST_STOP` after that. The run's end is the later of its session's close and its plan's
   last ping-only entry. The timer's firing counts as well as the plan, because the first
   supervisor writes the plan only after the timer starts it, and an apply that began in
   that gap would otherwise find no session.
3. **The next start.** It is the host's start timer's next firing, read from the timer unit
   committed under `host/<environment>/systemd/` and turned into UTC through `core`'s session
   table, the same code the platform reads, so the two never disagree across a change of
   daylight saving time.
4. **The bound.** The window holds while no session is open and the next start is more than
   `BOUND` away. #11 sets `BOUND`. Until it does, no time counts as inside the window, under
   hard limit 3, so every apply that touches one of those refuses unless the owner overrides
   it.

A session state it cannot read, a plan it cannot parse, a next start it cannot work out, or
any other failure counts as outside the window too, and each refusal names what it found.
A refusal fails the job, and the owner learns of it as of any failed apply job, from
GitHub's notice of a failed run. The page for an apply that runs past the bound is #11's.

The owner's override is ``--override "<reason>"``, one printable line with no ``::`` or
``%``. It lifts the unwritten bound and nothing else: a next start within four hours while no
bound is written, or within the bound once one is, a session that is open, or one whose state
cannot be worked out still refuses unless ``--during-session`` is given too, for an incident's
apply that must run during a session. The workflow passes both from the inputs the owner gives
a manual run, with ``--actor`` and ``--owner``, and refuses them from any actor but the
repository's owner. Agent sessions run on the owner's login too, so that check stops other
logins and not an agent, and no agent passes it. An accepted override prints the reason, the
lifted bound, the next start, any other reason the window gave, and what the plan touches, as
warnings in the run's public log, and exits 0. The reason is checked before the plan is read.
It does not pull the kill switch, which an emergency rollback of a VM image does first,
under #11.

The store is read through the `aws` command, under the job's or the person's credentials,
which the apply role and the VM change role hold for these keys alone. Nothing printed
names an account or a value, only addresses with their keys hidden, deployments, run dates
and UTC times. Standard library only, so the workflow runs it with the runner's own
``python3``.

Usage: ``tofu show -json plan.tfplan | uv run --frozen python infra/ci/apply_window.py
--environment <e> [--override <reason> [--during-session] --actor <login> --owner <login>]``
"""

from __future__ import annotations

import argparse
import importlib
import json
import re
import subprocess
import sys
import tempfile
import types
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Protocol, TextIO

sys.path.insert(0, str(Path(__file__).parent))

from plan_summary import address_without_keys  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]

# Each environment's runtime bucket and its deployments, as `core.ACCOUNTS` names them, which
# tests/test_apply_window.py holds equal.
ENVIRONMENTS: Mapping[str, tuple[str, tuple[str, ...]]] = {
    "shadow": ("ithildin-runtime-shadow", ("shadow",)),
    "paper": ("ithildin-runtime-paper", ("paper",)),
}

# How long before the next start the window closes. It covers the longest apply that waits
# for the window, the five minutes its `tofu apply -lock-timeout=5m` may wait for the state's
# lock after the second check, and the longest refresh, AWS's hour of automatic rollback
# included. #11 sets it, and until then no time is inside the window.
BOUND: timedelta | None = None

# The supervisor's wait past the run's end before it stalls the run, `STALL_AFTER_CLOSE` in
# runtime/supervisor/deadline.py, which tests/test_apply_window.py holds equal.
STALL_AFTER_CLOSE = timedelta(minutes=60)
# How long past the later of the stop timer's firing and that stall a run with no stop still
# counts as open, for the stop timer's units to stop and the supervisor to store its stop.
PAST_STOP = timedelta(minutes=30)
# How many days back a run can still be open. A run is open at most until the evening of its
# day, and New York's date trails UTC's by at most one day.
LOOKBACK_DAYS = 2

# Every resource the routes module makes, keyed by the reader of its queue or by a rule's
# name, which starts with its reader's.
ROUTES = frozenset(
    {
        "aws_cloudwatch_event_rule",
        "aws_cloudwatch_event_target",
        "aws_sqs_queue",
        "aws_sqs_queue_policy",
        "aws_sqs_queue_redrive_allow_policy",
    }
)
# Under the owner's override, while no bound is written, the next start must be more than this
# far away. It covers the longest change a refresh makes after the second check, which is about
# 170 minutes, with an hour to spare:
# - up to 50 minutes of apply, an image build of 45 and a lock wait of 5;
# - AWS's hour of automatic rollback, which keeps running after GitHub ends the job;
# - up to an hour for a late replacement VM to pass its launch hook.
# The check runs again right before `Apply`, so the margin holds when the owner approves paper's
# VM job, and after any wait in a queue. Once #11 writes the bound, the bound applies instead.
OVERRIDE_MARGIN = timedelta(hours=4)
# The changes that change nothing.
UNCHANGED = frozenset({"no-op", "read"})
# The addresses each environment's VM refresh may change during a session, until #11 builds
# the refresh's own use of this window. design.md's Decisions let shadow's VM refresh right
# after a merge's apply, even mid-session, on shadow only, while paper keeps the window.
REFRESH_ANY_TIME: Mapping[str, tuple[str, ...]] = {"shadow": ("module.vm.",)}

_KEY = re.compile(r'\["([^"\\]*)"\]$')
_CALENDAR = re.compile(
    r"OnCalendar=Mon\.\.Fri \*-\*-\* ([0-9]{2}):([0-9]{2}):([0-9]{2}) America/New_York"
)
_STAMP = "%Y-%m-%dT%H:%M:%S.%fZ"


class Unreadable(Exception):
    """A key, a file or a time the check could not read or work out, in words of its own."""


def _execution_route(change: Mapping[str, Any]) -> bool:
    """Whether a routes module change is execution's queue or a rule that wakes it."""
    found = _KEY.search(change.get("address", ""))
    if found is None:
        return True
    key = found.group(1)
    return key == "execution" or key.startswith("execution-")


def touched(plan: Mapping[str, Any], environment: str | None = None) -> list[str]:
    """One line per change that waits for the window on the environment, sorted."""
    any_time = REFRESH_ANY_TIME.get(environment or "", ())
    found = []
    for change in plan.get("resource_changes") or []:
        actions = (change.get("change") or {}).get("actions") or []
        if set(actions) <= UNCHANGED:
            continue
        address = change.get("address", "")
        if address.startswith(("module.session_ready.", *any_time)):
            continue
        if change.get("type") in ROUTES and not _execution_route(change):
            continue
        found.append(f"{address_without_keys(address)}: {'/'.join(actions)}")
    return sorted(found)


class Store(Protocol):
    """What the check reads from the environment's bucket."""

    def exists(self, key: str) -> bool:
        """Whether `key` exists, raising `Unreadable` where the store does not answer."""
        ...

    def read(self, key: str) -> bytes:
        """The blob at `key`, raising `Unreadable` where it cannot be read."""
        ...


class AwsStore:
    """The bucket through the `aws` command, under the job's or the person's credentials.

    It lists a key's own name to learn whether it exists, so the role needs a list of each
    day's `plan.json` and `stop.json` under `runs/<deployment>/`, a read of each plan, and no
    read of a missing key.
    """

    def __init__(
        self, bucket: str, run: Callable[..., subprocess.CompletedProcess] = subprocess.run
    ):
        self._bucket = bucket
        self._run = run

    def _aws(self, *args: str) -> subprocess.CompletedProcess:
        done = self._run(["aws", "s3api", *args], capture_output=True, text=True, check=False)
        if done.returncode != 0:
            raise Unreadable(f"aws s3api {args[0]} failed with exit code {done.returncode}")
        return done

    def exists(self, key: str) -> bool:
        done = self._aws(
            "list-objects-v2",
            "--bucket",
            self._bucket,
            "--prefix",
            key,
            "--query",
            "Contents[].Key",
            "--output",
            "json",
        )
        try:
            keys = json.loads(done.stdout or "null") or []
        except json.JSONDecodeError as error:
            raise Unreadable(f"the listing of {key} is not JSON") from error
        return key in keys

    def read(self, key: str) -> bytes:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "blob"
            self._aws("get-object", "--bucket", self._bucket, "--key", key, str(path))
            return path.read_bytes()


def core_sessions(root: Path = ROOT) -> types.ModuleType:
    """`core/sessions.py`, loaded alone, without the rest of `core` and its packages.

    The platform turns the timer's New York time into UTC with this module, so the check
    reads the same session table, checked by its SHA-256, by the same code.
    """
    name = "_ithildin_core"
    package = sys.modules.get(name)
    if package is None:
        package = types.ModuleType(name)
        package.__path__ = [str(root / "src" / "ithildinruntime" / "core")]
        sys.modules[name] = package
    return importlib.import_module(f"{name}.sessions")


def timer(environment: str, unit: str, root: Path = ROOT) -> time:
    """The New York time of a committed host timer's weekday firing."""
    path = root / "host" / environment / "systemd" / f"ithildin-{unit}.timer"
    try:
        lines = [line for line in path.read_text().splitlines() if line.startswith("OnCalendar=")]
    except OSError as error:
        raise Unreadable(f"the host's {unit} timer cannot be read") from error
    found = _CALENDAR.fullmatch(lines[0]) if len(lines) == 1 else None
    if found is None:
        raise Unreadable(f"the host's {unit} timer does not fire once each weekday in New York")
    hours, minutes, seconds = (int(part) for part in found.groups())
    return time(hours, minutes, seconds)


@dataclass(frozen=True)
class Clock:
    """The two host timers and the session table, which together give each day's times."""

    start: time
    stop: time
    sessions: Any

    def at(self, day: date, local: time) -> datetime:
        """`local` on a weekday `day`, in UTC, raising `Unreadable` past the table's reach."""
        if day.weekday() >= 5:
            raise Unreadable(f"{day.isoformat()} is a weekend, when no timer fires")
        try:
            offset = self.sessions.offset_on(day)
        except Exception as error:
            raise Unreadable(f"the session table holds no offset for {day.isoformat()}") from error
        return (datetime.combine(day, local) - offset).replace(tzinfo=UTC)

    def close(self, day: date) -> datetime | None:
        found = self.sessions.sessions.get(day)
        return None if found is None else found.close


def _pings(blob: bytes, deployment: str, run: str) -> list[datetime]:
    try:
        plan = json.loads(blob)
        if plan["deployment"] != deployment or plan["run"] != run:
            raise ValueError("it names another run")
        return [datetime.strptime(at, _STAMP).replace(tzinfo=UTC) for at in plan["pings"]]
    except (ValueError, KeyError, TypeError) as error:
        raise Unreadable(f"the plan of {deployment} {run} cannot be parsed") from error


def open_until(
    store: Store, clock: Clock, deployment: str, day: date, now: datetime
) -> datetime | None:
    """When the run of `day` stops counting as open, or `None` where it never opened or stopped."""
    run = day.isoformat()
    folder = f"runs/{deployment}/{run}"
    started = day.weekday() < 5 and clock.at(day, clock.start) <= now
    planned = store.exists(f"{folder}/plan.json")
    if not (started or planned) or store.exists(f"{folder}/stop.json"):
        return None
    ends = [at for at in [clock.close(day)] if at is not None]
    if planned:
        ends += _pings(store.read(f"{folder}/plan.json"), deployment, run)
    stop = clock.at(day, clock.stop)
    latest = max([stop, *(end + STALL_AFTER_CLOSE for end in ends)])
    return latest + PAST_STOP


def next_start(clock: Clock, now: datetime) -> datetime:
    """The host's start timer's next firing after `now`."""
    for ahead in range(-1, 10):
        day = now.date() + timedelta(days=ahead)
        if day.weekday() < 5 and (at := clock.at(day, clock.start)) > now:
            return at
    raise Unreadable(f"the start timer fires on no weekday in the ten days after {now.isoformat()}")


def outside(
    store: Store,
    clock: Clock | Callable[[], Clock],
    deployments: Sequence[str],
    now: datetime,
    bound: timedelta | None,
    notes: list[str] | None = None,
) -> list[str]:
    """Each reason `now` is outside the window between sessions, none when it is inside."""
    reasons = []
    try:
        clock = clock() if callable(clock) else clock
    except Unreadable as error:
        return [f"the session's times cannot be worked out: {error}"]
    try:
        for deployment in deployments:
            for back in range(LOOKBACK_DAYS, -1, -1):
                day = now.date() - timedelta(days=back)
                until = open_until(store, clock, deployment, day, now)
                if until is not None and now < until:
                    reasons.append(
                        f"the session {deployment} {day.isoformat()} counts as open until "
                        f"{until.isoformat()}"
                    )
    except Unreadable as error:
        reasons.append(f"whether a session is open cannot be read: {error}")
    try:
        start = next_start(clock, now)
    except Unreadable as error:
        reasons.append(f"the next start cannot be worked out: {error}")
        start = None
    if notes is not None and start is not None:
        notes.append(f"the next start is {start.isoformat()}")
    if bound is None:
        reasons.append(
            "no bound is written, so no time counts as inside the window until #11 writes it; "
            f"the next start is {start.isoformat() if start else 'unknown'}"
        )
    elif start is not None and start - now <= bound:
        reasons.append(f"the next start, {start.isoformat()}, is within {bound}")
    return reasons


def main(
    stdin: TextIO = sys.stdin,
    stdout: TextIO = sys.stdout,
    argv: Sequence[str] | None = None,
    *,
    store: Store | None = None,
    now: datetime | None = None,
    bound: timedelta | None = BOUND,
    root: Path = ROOT,
) -> int:
    parser = argparse.ArgumentParser(prog="apply_window.py")
    parser.add_argument("--environment", required=True, choices=sorted(ENVIRONMENTS))
    parser.add_argument("--override", metavar="REASON")
    parser.add_argument("--actor")
    parser.add_argument("--owner")
    parser.add_argument("--during-session", action="store_true")
    args = parser.parse_args(argv)
    reason = None
    if args.override is not None:
        reason = plain(args.override)
        if reason is None:
            print(
                "::error::an override names its reason, on one printable line with no :: or %",
                file=stdout,
            )
            return 1
        if args.actor is not None and args.actor != args.owner:
            print("::error::only the repository's owner overrides the window", file=stdout)
            return 1
    elif args.during_session:
        print("::error::--during-session goes with an override and its reason", file=stdout)
        return 1
    try:
        lines = touched(json.load(stdin), args.environment)
    except Exception as error:  # noqa: BLE001 - any failure refuses, in words of its own
        print(f"::error::the plan could not be read: {type(error).__name__}", file=stdout)
        return 1
    if not lines:
        print("the plan touches nothing that waits for the window between sessions", file=stdout)
        return 0
    bucket, deployments = ENVIRONMENTS[args.environment]
    notes: list[str] = []
    try:
        reasons = outside(
            store or AwsStore(bucket),
            lambda: Clock(
                start=timer(args.environment, "start", root),
                stop=timer(args.environment, "stop", root),
                sessions=core_sessions(root).load_sessions(),
            ),
            deployments,
            now or datetime.now(UTC),
            OVERRIDE_MARGIN if reason is not None and bound is None else bound,
            notes,
        )
    except Exception as error:  # noqa: BLE001 - any failure counts as outside the window
        reasons = [f"the window could not be worked out: {type(error).__name__}"]
    if reason is not None:
        # While no bound is written, an override measures the next start against a margin of
        # four hours in its place. A next start within it, a session that is open, or one whose
        # state cannot be worked out still refuses unless the owner also says the apply runs
        # during a session, as an incident's may.
        held = reasons
        if held and not args.during_session:
            print(
                f"::error::the owner's override on {args.environment} does not reach this: the "
                "next start is within "
                f"{OVERRIDE_MARGIN if bound is None else bound}, a session is open, or neither "
                "can be ruled out, which only an override for an apply during a session lifts",
                file=stdout,
            )
            for found in held:
                print(f"::error::{found}", file=stdout)
            for line in lines:
                print(line, file=stdout)
            return 1
        print(
            f"::warning::the owner overrode the window between sessions on {args.environment} "
            f"for this apply{', past what the window allows' if held else ''}, for this reason: "
            f"{reason}",
            file=stdout,
        )
        for found in reasons:
            print(f"::warning::{found}", file=stdout)
        if bound is None:
            print("::warning::no bound is written, which the override lifts", file=stdout)
        for note in notes:
            print(f"::warning::{note}", file=stdout)
        for line in lines:
            print(line, file=stdout)
        return 0
    if not reasons:
        print(
            f"the apply runs inside the window between sessions on {args.environment}", file=stdout
        )
        return 0
    print(
        f"::error::the apply touches what waits for the window between sessions on "
        f"{args.environment}, and changes nothing outside it, as docs/design.md's "
        '"Infrastructure code: when a change that can stop a cancel applies" says. '
        'docs/what-a-person-runs.md\'s "Override the window between sessions" '
        "gives the owner's override.",
        file=stdout,
    )
    for found in reasons:
        print(f"::error::{found}", file=stdout)
    for line in lines:
        print(line, file=stdout)
    return 1


def plain(reason: str) -> str | None:
    """The reason, stripped, where it is one printable line that can neither start a workflow
    command nor carry one the runner decodes, such as `%0A`."""
    reason = reason.strip()
    if not reason or not reason.isprintable() or "::" in reason or "%" in reason:
        return None
    return reason


if __name__ == "__main__":
    sys.exit(main())
