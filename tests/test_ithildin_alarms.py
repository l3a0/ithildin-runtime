"""`ithildin alarm explain`: an alarm's reason, read from the host's log group on the laptop.

The events here are made by the shipper's own `ship_event`, from
host/ithildin_provision.py, so a change to what the shipper writes that the
command no longer reads fails here. The reader is a fake that answers from a
list, so no test reaches AWS.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import importlib.util
import io
import json
import sys
from pathlib import Path

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from ithildinruntime.adapters import LogEvent, LogReader, LogsUnread, NoProfile
from ithildinruntime.core import ACCOUNTS, Account, account
from ithildinruntime.monitoring.alarms import REPORT_HALT
from ithildinruntime.runtime import ithildin
from ithildinruntime.runtime.alarms import PLAN_UNRUN
from ithildinruntime.runtime.ithildin import alarms
from tests.test_ithildin import CONFIG, SETUP

ROOT = Path(__file__).resolve().parent.parent
if "ithildin_provision" in sys.modules:
    provision = sys.modules["ithildin_provision"]
else:
    _SPEC = importlib.util.spec_from_file_location(
        "ithildin_provision", ROOT / "host" / "ithildin_provision.py"
    )
    assert _SPEC is not None and _SPEC.loader is not None
    provision = importlib.util.module_from_spec(_SPEC)
    sys.modules[_SPEC.name] = provision
    _SPEC.loader.exec_module(provision)

SHADOW = account("shadow1")
SINCE = dt.datetime(2026, 12, 15, 15, 0, tzinfo=dt.UTC)
BOOT = "0123456789abcdef0123456789abcdef"


def event(message: str, second: int, unit: str = "ithildin-data.service", n: int = 0) -> LogEvent:
    """An event as the shipper writes one, for the journal line `message`."""
    line = provision.JournalLine(
        cursor=f"s=1;i={n or second:x};b={BOOT}",
        unit=unit,
        message=message,
        at=SINCE + dt.timedelta(seconds=second),
        boot=BOOT,
        priority="6",
    )
    shipped = provision.ship_event(line)
    return LogEvent(int(shipped["timestamp"]), str(shipped["message"]))


@dataclasses.dataclass
class Fake:
    """A log group's reader that answers from `found`, or raises `error`."""

    found: list[LogEvent]
    cut: bool = False
    error: Exception | None = None
    group: str = "/ithildin/shadow/host"
    asked: list[tuple[int, str, int]] = dataclasses.field(default_factory=list)

    def events(self, start: int, pattern: str, limit: int) -> tuple[list[LogEvent], bool]:
        self.asked.append((start, pattern, limit))
        if self.error is not None:
            raise self.error
        return list(self.found), self.cut


READING = (
    "shadow1 reading /ithildin/shadow/host from 2026-12-15T14:55:00Z, 5 minutes before "
    "2026-12-15 15:00:00 UTC"
)
EMPTY = "shadow1 no alarm or monitoring line in /ithildin/shadow/host from 2026-12-15T14:55:00Z"
CLOSING = (
    "shadow1 listing ends. A page can arrive hours or days after its line, so where its reason "
    'is missing, run it again with --since "<YYYY-MM-DD of the weekday before the page in UTC, '
    'Friday for a Monday> 00:00", or earlier '
    "where the forwarder was down longer. Lines not copied yet, the shipper's own alarms and "
    "withheld runs are read in the VM's journal, as docs/what-a-person-runs.md's "
    "`#### Where an alarm's reason is read` says. Lines the group refused wait in the "
    "environment's bucket and are listed once it takes them"
)


def shown(fake: Fake, place: Account = SHADOW) -> list[str]:
    """What the command prints for `fake` between its first line and its closing line.

    The first names where it reads from, and the closing line names the VM's journal, whether
    the listing printed lines or none.
    """
    said: list[str] = []
    assert alarms.alarm_explain(fake, place, SINCE, said.append) == 0
    assert (said[0], said[-1]) == (READING, CLOSING)
    return said[1:-1]


ALARM = PLAN_UNRUN("the plan names a stage this worker lacks", scope="run").line("data")
SEEN = (
    "shadow1 2026-12-15T15:00:41Z ithildin-data.service ALARM data command.plan-unrun:run: "
    "the plan names a stage this worker lacks (row: A worker's plan it cannot run)"
)


def test_an_alarm_line_prints_its_component_cause_reason_and_row() -> None:
    assert shown(Fake([event(ALARM, 41)])) == [SEEN]


def test_a_line_just_before_since_prints_because_the_read_starts_before_it() -> None:
    """A page arrives a moment after its line, so a line before the phone's minute still shows."""
    fake = Fake([event(ALARM, -1)])
    assert shown(fake) == [SEEN.replace("15:00:41Z", "14:59:59Z")]
    assert fake.asked == [(int((SINCE - alarms.MARGIN).timestamp() * 1000), alarms.PATTERN, 500)]
    # The fake reads no pattern, so the pattern CloudWatch runs is pinned as written.
    assert alarms.PATTERN == (
        '{ ($.message = "ALARM*") || ($.message = "WHOLE ALARM*") || ($.message = "MONITORING*") }'
    )
    assert alarms.MARGIN == dt.timedelta(minutes=5)


def test_the_line_after_a_cut_alarm_prints_the_alarm_whole() -> None:
    whole = f"WHOLE {ALARM}"
    assert shown(Fake([event(ALARM, 41), event(whole, 42)])) == [
        SEEN,
        f"shadow1 2026-12-15T15:00:42Z ithildin-data.service {whole}",
    ]


def test_a_monitoring_line_prints_as_monitoring_wrote_it() -> None:
    line = "MONITORING " + json.dumps({"kind": REPORT_HALT.cause, "reason": "r", "row": "x"})
    found = shown(Fake([event(line, 5, "ithildin-monitoring.service")]))
    assert found == [f"shadow1 2026-12-15T15:00:05Z ithildin-monitoring.service {line}"]


def test_only_lines_that_start_with_either_prefix_and_its_space_print() -> None:
    """CloudWatch's pattern matches `ALARM*`, so `ALARMED` is read and passed over."""
    found = [event("ALARMED by nothing", 1), event("MONITORINGS", 2), event("plain", 3)]
    assert shown(Fake(found)) == [EMPTY]


def test_a_line_shipped_twice_prints_once_and_lines_sort_by_time() -> None:
    # The later line holds the lower cursor, so a sort by cursor alone shows.
    late, early = event(ALARM, 30, n=1), event(ALARM, 10, n=2)
    found = shown(Fake([late, early, late]))
    assert [line.split()[1] for line in found] == ["2026-12-15T15:00:10Z", "2026-12-15T15:00:30Z"]


def test_lines_of_one_time_sort_by_cursor() -> None:
    two = event(ALARM, 10, "ithildin-execution@2.service", n=2)
    one = event(ALARM, 10, "ithildin-execution@1.service", n=1)
    assert [line.split()[2] for line in shown(Fake([two, one]))] == [
        "ithildin-execution@1.service",
        "ithildin-execution@2.service",
    ]


def test_an_alarm_line_the_shipper_cut_short_prints_as_it_is() -> None:
    big = ALARM[:-2] + "x" * provision.EVENT_BYTES
    found = shown(Fake([event(big, 7)]))
    assert len(found) == 1
    assert found[0].startswith("shadow1 2026-12-15T15:00:07Z ithildin-data.service ALARM data {")
    assert found[0].endswith("[cut short]")


def test_a_withheld_credential_stays_withheld() -> None:
    line = PLAN_UNRUN("key AKIA0123456789ABCDEF refused").line("data")
    assert shown(Fake([event(line, 1)])) == [
        "shadow1 2026-12-15T15:00:01Z ithildin-data.service ALARM data command.plan-unrun: "
        f"key {provision.WITHHELD} refused (row: A worker's plan it cannot run)"
    ]


def raw(body: object, second: int = 0) -> LogEvent:
    """An event whose message is `body` as JSON, or `body` itself where it is text."""
    text = body if isinstance(body, str) else json.dumps(body)
    return LogEvent(int((SINCE + dt.timedelta(seconds=second)).timestamp() * 1000), text)


NOT_FORM = "shadow1 2026-12-15T15:00:00Z an event not in the shipper's form"


@pytest.mark.parametrize(
    ("events", "expected"),
    [
        # Text that is no JSON object.
        ([raw("ALARM not json")], [NOT_FORM]),
        # An object with no message, or a message that is not text.
        ([raw({"cursor": "c", "unit": "u"})], [NOT_FORM]),
        ([raw({"cursor": "c", "unit": "u", "message": 7})], [NOT_FORM]),
        # No unit, which journald leaves off a line of no unit.
        (
            [raw({"cursor": "c", "message": "MONITORING {}"})],
            ["shadow1 2026-12-15T15:00:00Z no unit MONITORING {}"],
        ),
        # A cursor that is not text, so two such lines are not taken for one.
        (
            [raw({"cursor": 5, "unit": "u", "message": "MONITORING a"})] * 2,
            ["shadow1 2026-12-15T15:00:00Z u MONITORING a"] * 2,
        ),
        # Two lines with no cursor at one time both print.
        ([raw([1, 2])], [NOT_FORM]),
        (
            [raw({"unit": 7, "message": "MONITORING a"})],
            ["shadow1 2026-12-15T15:00:00Z no unit MONITORING a"],
        ),
        (
            [raw({"unit": None, "message": "MONITORING a"})],
            ["shadow1 2026-12-15T15:00:00Z no unit MONITORING a"],
        ),
        ([raw(7)], [NOT_FORM]),
        (
            [
                raw({"unit": "u", "message": "MONITORING a"}),
                raw({"unit": "u", "message": "MONITORING b"}),
            ],
            [
                "shadow1 2026-12-15T15:00:00Z u MONITORING a",
                "shadow1 2026-12-15T15:00:00Z u MONITORING b",
            ],
        ),
    ],
)
def test_an_event_of_dirty_data_prints_a_line_and_stops_nothing(
    events: list[LogEvent], expected: list[str]
) -> None:
    assert shown(Fake(events)) == expected


def test_a_cut_listing_names_a_since_that_starts_at_the_last_event() -> None:
    found = shown(Fake([event(ALARM, 125, n=2), event(ALARM, 10, n=1)], cut=True))
    assert found[-1] == (
        f"shadow1 stopped after {alarms.LIMIT} events of /ithildin/shadow/host, the last at "
        '2026-12-15T15:02:05Z. Run it again with --since "2026-12-15 15:07:05" for the rest'
    )
    assert len(found) == 3
    assert alarms.since_of(
        "2026-12-15 15:07:05", SINCE + dt.timedelta(hours=1)
    ) - alarms.MARGIN == (SINCE + dt.timedelta(seconds=125))


def test_a_cut_line_names_a_since_a_rerun_takes_when_its_last_event_is_fresh() -> None:
    """The last event can be under the margin old, so its --since is after now."""
    now = SINCE + dt.timedelta(seconds=126)
    found = shown(Fake([event(ALARM, 125, n=1)], cut=True))
    named = found[-1].split('--since "')[1].split('"')[0]
    assert alarms.since_of(named, now) - alarms.MARGIN == SINCE + dt.timedelta(seconds=125)


def test_a_cut_whose_last_event_is_a_second_past_the_start_names_where_to_go_on() -> None:
    """One second above the one-second case, the rerun goes on from the last event."""
    found = shown(Fake([event(ALARM, -299, n=1)], cut=True))
    assert found[-1] == (
        f"shadow1 stopped after {alarms.LIMIT} events of /ithildin/shadow/host, the last at "
        '2026-12-15T14:55:01Z. Run it again with --since "2026-12-15 15:00:01" for the rest'
    )


def test_a_cut_listing_of_lines_passed_over_names_only_where_to_go_on() -> None:
    found = shown(Fake([event("ALARMED", 1, n=1), event("ALARMED", 2, n=2)], cut=True))
    assert len(found) == 1 and found[0].startswith("shadow1 stopped after")


def test_a_cut_inside_one_second_sends_the_person_to_the_journal() -> None:
    start = SINCE - alarms.MARGIN
    stamp = int(start.timestamp() * 1000) + 999
    found = shown(
        Fake(
            [
                LogEvent(
                    stamp,
                    provision.ship_event(
                        provision.JournalLine(
                            "s=1;i=1", "ithildin-data.service", ALARM, start, BOOT, "6"
                        )
                    )["message"],
                )
            ],
            cut=True,
        )
    )
    assert found[-1] == (
        f"shadow1 stopped after {alarms.LIMIT} events of /ithildin/shadow/host, all in the second "
        "from 2026-12-15T14:55:00Z. Read that second in the VM's journal, as "
        f'{alarms.FALLBACK} says, and run it again with --since "2026-12-15 15:00:01" for '
        "the rest"
    )


def test_since_reads_utc_to_the_minute_or_second_and_defaults_to_the_lookback() -> None:
    now = dt.datetime(2026, 12, 16, 1, 15, tzinfo=dt.UTC)
    assert alarms.since_of(" 2026-12-15 15:40 ", now) == dt.datetime(
        2026, 12, 15, 15, 40, tzinfo=dt.UTC
    )
    assert alarms.since_of("2026-12-15 15:40:07", now) == dt.datetime(
        2026, 12, 15, 15, 40, 7, tzinfo=dt.UTC
    )
    assert alarms.since_of("2026-12-16 01:15", now) == now
    assert alarms.since_of(None, now) == now - alarms.LOOKBACK
    assert alarms.LOOKBACK == dt.timedelta(hours=24)
    # A cut line names a --since up to the margin and a second past its last event, which a
    # rerun takes, so the bound is the margin and a minute.
    assert alarms.LATEST == alarms.MARGIN + dt.timedelta(minutes=1)
    assert alarms.since_of("2026-12-16 01:21", now) == now + alarms.LATEST
    assert alarms.since_of("2000-01-01 00:00", now) == alarms.EARLIEST
    with pytest.raises(ValueError) as later:
        alarms.since_of("2026-12-16 01:21:01", now)
    assert str(later.value) == (
        "--since '2026-12-16 01:21:01' is more than 6 minutes after now, 2026-12-16 01:15:00 UTC"
    )
    with pytest.raises(ValueError) as early:
        alarms.since_of("1999-12-31 23:59:59", now)
    assert str(early.value) == "--since '1999-12-31 23:59:59' is before 2000"
    for bad in (
        "2026-12-15",
        "15:40",
        "2026-12-15T15:40Z",
        "2026-12-16 01:21:01",
        "2026-12-16 01:22",
        "1999-12-31 23:59:59",
        "1999-12-31 23:59",
    ):
        with pytest.raises(ValueError, match="--since"):
            alarms.since_of(bad, now)


@pytest.mark.parametrize("name", sorted(ACCOUNTS))
def test_the_session_may_read_its_own_host_group_and_nothing_else(name: str) -> None:
    place = account(name)
    arn = f"arn:aws:logs:{place.region}:*:log-group:/ithildin/{place.environment}/host"
    assert json.loads(alarms.policy(place)) == {
        "Version": "2012-10-17",
        "Statement": [
            {"Effect": "Allow", "Action": ["logs:FilterLogEvents"], "Resource": [arn, f"{arn}:*"]},
            {"Effect": "Deny", "NotAction": ["logs:FilterLogEvents"], "Resource": "*"},
            {
                "Effect": "Deny",
                "Action": ["logs:FilterLogEvents"],
                "NotResource": [arn, f"{arn}:*"],
            },
        ],
    }
    assert alarms.group(place) == f"/ithildin/{place.environment}/host"


@pytest.mark.parametrize("name", sorted(ACCOUNTS))
def test_the_command_opens_its_session_under_the_log_policy_on_its_own_group(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import boto3

    from ithildinruntime.adapters import AwsClients

    place = dataclasses.replace(account(name), region="eu-west-2")
    asked: list[tuple[str, ...]] = []

    def opened(*given: str) -> AwsClients:
        asked.append(given)
        made = boto3.Session(aws_access_key_id="a", aws_secret_access_key="s", region_name=given[1])
        return AwsClients._of(made)

    monkeypatch.setattr(ithildin, "profile_source", lambda profile: "ithildin-owner")
    monkeypatch.setattr(ithildin, "of_profile", opened)
    reader = ithildin._loggers(place)
    assert asked == [
        (f"ithildin-{place.environment}", "eu-west-2", alarms.policy(place), "ithildin")
    ]
    assert reader.group == f"/ithildin/{place.environment}/host"
    client = reader._client  # type: ignore[attr-defined]
    assert client.meta.region_name == "eu-west-2"
    assert client.meta.config.retries == {"mode": "standard", "total_max_attempts": 4}


def test_the_reader_calls_filter_log_events_alone() -> None:
    """The session's policy allows one action, so a new call to CloudWatch Logs fails here."""
    import ast

    from ithildinruntime.adapters import logs

    called = {
        node.func.attr
        for node in ast.walk(ast.parse(Path(logs.__file__).read_text()))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Attribute)
        and node.func.value.attr == "_client"
    }
    assert called == {"filter_log_events"}


@pytest.mark.parametrize(
    ("code", "refused", "cure"),
    [
        (
            "ExpiredTokenException",
            True,
            "Sign in again with aws login --profile ithildin-owner and run it again",
        ),
        (
            "ExpiredToken",
            True,
            "Sign in again with aws login --profile ithildin-owner and run it again",
        ),
        (
            "InvalidClientTokenId",
            True,
            "Sign in again with aws login --profile ithildin-owner and run it again",
        ),
        (
            "InvalidToken",
            True,
            "Sign in again with aws login --profile ithildin-owner and run it again",
        ),
        (
            "UnrecognizedClientException",
            True,
            "Sign in again with aws login --profile ithildin-owner and run it again",
        ),
        (
            "ResourceNotFoundException",
            True,
            "The account has no host log group yet, so read the VM's journal, as "
            f"{alarms.FALLBACK} says, and tell the owner",
        ),
        (
            "AccessDeniedException",
            True,
            "The role may not read the group, so read the VM's journal, as "
            f"{alarms.FALLBACK} says, and tell the owner",
        ),
        (
            "ThrottlingException",
            False,
            f"Run it again, or read the VM's journal, as {alarms.FALLBACK} says",
        ),
    ],
)
def test_a_read_that_gave_no_lines_names_its_cure(code: str, refused: bool, cure: str) -> None:
    assert (
        alarms.unread("/g", code, refused, "ithildin-owner") == f"/g gave no lines ({code}). {cure}"
    )


# The tool's own command line.


def run(argv: list[str], fakes: dict[str, Fake]) -> tuple[int, list[str], list[str]]:
    out, err = io.StringIO(), io.StringIO()
    code = ithildin.main(argv, loggers=lambda place: fakes[place.name], out=out, err=err)
    return code, out.getvalue().splitlines(), err.getvalue().splitlines()


def test_with_no_account_it_reads_every_account_and_a_fault_hides_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The first account's fault, so a loop that stops at a fault shows."""
    assert list(ACCOUNTS) == ["shadow1", "paper1"]
    monkeypatch.setattr(ithildin, "profile_source", lambda profile: "ithildin-owner")
    refused = LogsUnread("ResourceNotFoundException", refused=True)
    fakes = {
        "shadow1": Fake([], error=refused),
        "paper1": Fake([event(ALARM, 41)], group="/ithildin/paper/host"),
    }
    code, out, err = run(["alarm", "explain", "--since", "2026-12-15 15:00"], fakes)
    assert code == ithildin.REFUSED
    paper = [line.replace("shadow", "paper") for line in (READING, SEEN, CLOSING)]
    assert out == [READING, *paper]
    assert err == [
        "ithildin: shadow1: refused: /ithildin/shadow/host gave no lines "
        "(ResourceNotFoundException). The account has no host log group yet, so read the VM's "
        f"journal, as {alarms.FALLBACK} says, and tell the owner"
    ]


def test_a_refused_read_tells_the_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ithildin, "profile_source", lambda profile: "ithildin-owner")
    fakes = {"shadow1": Fake([], error=LogsUnread("AccessDeniedException", refused=True))}
    code, out, err = run(["alarm", "explain", "--account", "shadow1"], fakes)
    assert code == ithildin.REFUSED
    assert err == [
        "ithildin: shadow1: refused: /ithildin/shadow/host gave no lines "
        "(AccessDeniedException). The role may not read the group, so read the VM's journal, "
        f"as {alarms.FALLBACK} says, and tell the owner"
    ]


def test_with_no_since_the_read_starts_a_day_and_the_margin_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = dt.datetime(2026, 12, 16, 1, 15, tzinfo=dt.UTC)
    monkeypatch.setattr(ithildin, "SystemTimer", lambda: type("T", (), {"now": lambda s: now})())
    fakes = {"shadow1": Fake([])}
    code, _, _ = run(["alarm", "explain", "--account", "shadow1"], fakes)
    assert code == 0
    start = now - dt.timedelta(hours=24) - dt.timedelta(minutes=5)
    assert fakes["shadow1"].asked[0][0] == int(start.timestamp() * 1000)


def test_with_no_account_it_reads_on_past_an_account_that_answered() -> None:
    fakes = {
        "shadow1": Fake([event(ALARM, 41)]),
        "paper1": Fake([event(ALARM, 41)], group="/ithildin/paper/host"),
    }
    code, out, err = run(["alarm", "explain", "--since", "2026-12-15 15:00"], fakes)
    paper = [line.replace("shadow", "paper") for line in (READING, SEEN, CLOSING)]
    assert (code, out, err) == (0, [READING, SEEN, CLOSING, *paper], [])


def test_a_refusal_after_an_unreached_account_still_ends_with_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ithildin, "profile_source", lambda profile: "ithildin-owner")
    fakes = {
        "shadow1": Fake([], error=LogsUnread("ThrottlingException", refused=False)),
        "paper1": Fake(
            [],
            group="/ithildin/paper/host",
            error=LogsUnread("AccessDeniedException", refused=True),
        ),
    }
    code, _, err = run(["alarm", "explain"], fakes)
    assert code == ithildin.UNREACHABLE
    assert [line.split(":")[1:3] for line in err] == [
        [" shadow1", " not reached"],
        [" paper1", " refused"],
    ]


@pytest.mark.parametrize(
    ("refused", "code", "said"),
    [
        (
            True,
            ithildin.REFUSED,
            "refused: /ithildin/shadow/host gave no lines (Bad\\x1b[2J Code). "
            "The role may not read the group, so read the VM's journal, as "
            f"{alarms.FALLBACK} says, and tell the owner",
        ),
        (
            False,
            ithildin.UNREACHABLE,
            "not reached: /ithildin/shadow/host gave no lines "
            "(Bad\\x1b[2J Code). Run it again, or read the VM's journal, as "
            f"{alarms.FALLBACK} says",
        ),
    ],
)
def test_an_error_code_with_control_characters_prints_as_one_escaped_line(
    monkeypatch: pytest.MonkeyPatch, refused: bool, code: int, said: str
) -> None:
    monkeypatch.setattr(ithildin, "profile_source", lambda profile: "ithildin-owner")
    error = LogsUnread("Bad\x1b[2J\nCode", refused=refused)
    got, _, err = run(
        ["alarm", "explain", "--account", "shadow1"], {"shadow1": Fake([], error=error)}
    )
    assert (got, err) == (code, [f"ithildin: shadow1: {said}"])


def test_an_unanswered_read_ends_with_unreachable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ithildin, "profile_source", lambda profile: "ithildin-owner")
    fakes = {"shadow1": Fake([], error=LogsUnread("ThrottlingException", refused=False))}
    code, out, err = run(["alarm", "explain", "--account", "shadow1"], fakes)
    assert (code, len(out)) == (ithildin.UNREACHABLE, 1)
    assert err == [
        "ithildin: shadow1: not reached: /ithildin/shadow/host gave no lines "
        f"(ThrottlingException). Run it again, or read the VM's journal, as {alarms.FALLBACK} says"
    ]


def test_an_expired_login_names_the_profile_to_sign_in_to(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ithildin, "profile_source", lambda profile: "ithildin-owner")
    fakes = {"shadow1": Fake([], error=LogsUnread("ExpiredTokenException", refused=True))}
    code, _, err = run(["alarm", "explain", "--account", "shadow1"], fakes)
    assert code == ithildin.REFUSED
    assert err[0].endswith("Sign in again with aws login --profile ithildin-owner and run it again")


@pytest.mark.parametrize(
    "source",
    [lambda profile: None, lambda profile: (_ for _ in ()).throw(NoProfile(profile))],
    ids=["no source profile", "no profile"],
)
def test_the_sign_in_cure_names_the_profile_itself_where_it_has_no_source(
    source: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ithildin, "profile_source", source)
    fakes = {"shadow1": Fake([], error=LogsUnread("ExpiredTokenException", refused=True))}
    code, _, err = run(["alarm", "explain", "--account", "shadow1"], fakes)
    assert code == ithildin.REFUSED
    assert err == [
        "ithildin: shadow1: refused: /ithildin/shadow/host gave no lines "
        "(ExpiredTokenException). Sign in again with aws login --profile ithildin-shadow and "
        "run it again"
    ]


def test_a_missing_profile_ends_the_command_with_its_cure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A laptop's AWS config with no paper profile, as tests/test_ithildin.py's `aws_config`."""
    config = tmp_path / "config"
    config.write_text(CONFIG.split("[profile ithildin-paper]")[0])
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(config))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "credentials"))
    out, err = io.StringIO(), io.StringIO()
    code = ithildin.main(["alarm", "explain", "--account", "paper1"], out=out, err=err)
    assert (code, out.getvalue()) == (ithildin.UNREACHABLE, "")
    assert err.getvalue() == (
        "ithildin: paper1: not reached: no AWS profile ithildin-paper was found. Add it to "
        f"~/.aws/config as {SETUP} says, and run it again\n"
    )


def test_a_bad_since_ends_with_usage_and_reads_nothing() -> None:
    fakes = {"shadow1": Fake([event(ALARM, 1)])}
    code, out, err = run(["alarm", "explain", "--since", "yesterday"], fakes)
    assert (code, out) == (ithildin.USAGE, [])
    assert err == [
        "ithildin: --since 'yesterday' is not a UTC time as YYYY-MM-DD HH:MM or "
        "YYYY-MM-DD HH:MM:SS. A page holds no time, so give the time the phone shows, in UTC"
    ]
    assert fakes["shadow1"].asked == []


def test_an_unknown_account_is_refused() -> None:
    code, _, err = run(["alarm", "explain", "--account", "live1"], {})
    assert code == ithildin.REFUSED
    assert err[0].startswith("ithildin: refused:")


def test_a_reason_moves_no_cursor_on_the_terminal() -> None:
    line = PLAN_UNRUN("a reason").line("data").replace("a reason", "a \\u001b[2J reason")
    argv = ["alarm", "explain", "--account", "shadow1", "--since", "2026-12-15 15:00"]
    code, out, _ = run(argv, {"shadow1": Fake([event(line, 1)])})
    assert code == ithildin.DONE
    assert "\x1b" not in out[1] and "\\x1b[2J" in out[1]


# The adapter, against a client that answers from a script.


class Client:
    def __init__(self, *answers: object) -> None:
        self.answers = list(answers)
        self.asked: list[dict[str, object]] = []

    def filter_log_events(self, **asked: object) -> object:
        self.asked.append(asked)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def page(*stamps: int, token: str | None = None) -> dict[str, object]:
    found: dict[str, object] = {"events": [{"timestamp": t, "message": f"m{t}"} for t in stamps]}
    if token:
        found["nextToken"] = token
    return found


def test_the_reader_reads_past_an_empty_page_until_no_token_comes() -> None:
    client = Client(page(token="a"), page(1, 2, token="b"), page(3))
    found, cut = LogReader(client, "g").events(5, "p", 10)
    assert ([e.timestamp for e in found], cut) == ([1, 2, 3], False)
    assert [e.message for e in found] == ["m1", "m2", "m3"]
    assert client.asked[0] == {"logGroupName": "g", "startTime": 5, "filterPattern": "p"}
    assert [a.get("nextToken") for a in client.asked] == [None, "a", "b"]


def test_the_reader_stops_at_an_empty_token_and_reads_a_missing_message_as_empty() -> None:
    empty = {"events": [{"timestamp": 1, "message": "m1"}], "nextToken": ""}
    found, cut = LogReader(Client(empty), "g").events(0, "p", 10)
    assert ([e.timestamp for e in found], cut) == ([1], False)
    client = Client({"events": [{"timestamp": 4}]})
    assert [e.message for e in LogReader(client, "g").events(0, "p", 10)[0]] == [""]


def test_the_reader_stops_at_its_bound_only_with_more_to_read() -> None:
    assert LogReader(Client(page(1, 2)), "g").events(0, "p", 2)[1] is False
    found, cut = LogReader(Client(page(1, 2, 3)), "g").events(0, "p", 2)
    assert ([e.timestamp for e in found], cut) == ([1, 2], True)


def error(code: str, status: int) -> ClientError:
    response: dict[str, object] = {"Error": {"Message": "account 111111111111"}}
    if code:
        response["Error"]["Code"] = code  # type: ignore[index]
    if status:
        response["ResponseMetadata"] = {"HTTPStatusCode": status}
    return ClientError(response, "FilterLogEvents")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("raised", "refused"),
    [
        (error("ResourceNotFoundException", 400), True),
        (error("AccessDeniedException", 400), True),
        (error("ThrottlingException", 400), False),
        (error("ServiceUnavailableException", 503), False),
        (error("SomethingNew", 429), False),
        (error("SomethingNew", 400), True),
        (error("SomethingNew", 499), True),
        (error("SomethingNew", 399), False),
        (error("SomethingNew", 500), False),
        (error("ExpiredTokenException", 0), True),
        (error("ExpiredToken", 0), True),
        (error("InvalidClientTokenId", 0), True),
        (error("InvalidToken", 0), True),
        (error("AccessDeniedException", 0), True),
        (error("AccessDenied", 0), True),
        (error("ResourceNotFoundException", 0), True),
        (error("UnrecognizedClientException", 0), True),
        (error("InvalidParameterException", 0), True),
        (error("", 0), False),
        (EndpointConnectionError(endpoint_url="https://logs"), False),
    ],
)
def test_the_reader_names_an_error_by_code_and_tells_refused_from_silent(
    raised: Exception, refused: bool
) -> None:
    with pytest.raises(LogsUnread) as caught:
        LogReader(Client(raised), "g").events(0, "p", 1)
    assert caught.value.refused is refused
    if isinstance(raised, ClientError):
        expected = raised.response["Error"].get("Code") or "no code"
    else:
        expected = "EndpointConnectionError"
    assert (caught.value.code, str(caught.value)) == (expected, expected)
    # The AWS error, whose message can name the account, is not kept as the cause.
    assert caught.value.__cause__ is None and caught.value.__suppress_context__
