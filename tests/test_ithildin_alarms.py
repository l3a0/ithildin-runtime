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

from ithildinruntime.adapters import LogEvent, LogReader, LogsUnread
from ithildinruntime.core import ACCOUNTS, Account, account
from ithildinruntime.monitoring.alarms import REPORT_HALT
from ithildinruntime.runtime import ithildin
from ithildinruntime.runtime.alarms import PLAN_UNRUN
from ithildinruntime.runtime.ithildin import alarms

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


def shown(fake: Fake, place: Account = SHADOW) -> list[str]:
    said: list[str] = []
    assert alarms.alarm_explain(fake, place, SINCE, said.append) == 0
    return said


ALARM = PLAN_UNRUN("the plan names a stage this worker lacks", scope="run").line("data")


def test_an_alarm_line_prints_its_component_cause_reason_and_row() -> None:
    assert shown(Fake([event(ALARM, 41)])) == [
        "shadow1 2026-12-15T15:00:41Z ithildin-data.service ALARM data command.plan-unrun:run: "
        "the plan names a stage this worker lacks (row: A worker's plan it cannot run)"
    ]


def test_a_monitoring_line_prints_as_monitoring_wrote_it() -> None:
    line = "MONITORING " + json.dumps({"kind": REPORT_HALT.cause, "reason": "r", "row": "x"})
    found = shown(Fake([event(line, 5, "ithildin-monitoring.service")]))
    assert found == [f"shadow1 2026-12-15T15:00:05Z ithildin-monitoring.service {line}"]


def test_only_lines_that_start_with_either_prefix_and_its_space_print() -> None:
    """CloudWatch's pattern matches `ALARM*`, so `ALARMED` is read and passed over."""
    found = [event("ALARMED by nothing", 1), event("MONITORINGS", 2), event("plain", 3)]
    assert shown(Fake(found)) == [
        "shadow1 no alarm or monitoring line in /ithildin/shadow/host since 2026-12-15 15:00 UTC"
    ]


def test_a_line_shipped_twice_prints_once_and_lines_sort_by_time() -> None:
    late, early = event(ALARM, 30, n=2), event(ALARM, 10, n=1)
    found = shown(Fake([late, early, late]))
    assert [line.split()[1] for line in found] == ["2026-12-15T15:00:10Z", "2026-12-15T15:00:30Z"]


def test_two_lines_of_one_time_from_two_units_both_print() -> None:
    one = event(ALARM, 10, "ithildin-execution@1.service", n=1)
    two = event(ALARM, 10, "ithildin-execution@2.service", n=2)
    assert len(shown(Fake([one, two]))) == 2


def test_an_alarm_line_the_shipper_cut_short_prints_as_it_is() -> None:
    big = ALARM[:-2] + "x" * provision.EVENT_BYTES
    found = shown(Fake([event(big, 7)]))
    assert len(found) == 1
    assert found[0].startswith("shadow1 2026-12-15T15:00:07Z ithildin-data.service ALARM data {")
    assert found[0].endswith("[cut short]")


def test_a_withheld_credential_stays_withheld() -> None:
    line = PLAN_UNRUN("key AKIA0123456789ABCDEF refused").line("data")
    assert provision.WITHHELD in shown(Fake([event(line, 1)]))[0]


def test_an_event_not_in_the_shippers_form_says_so() -> None:
    found = shown(Fake([LogEvent(int(SINCE.timestamp() * 1000), "ALARM not json")]))
    assert found == ["shadow1 2026-12-15T15:00:00Z an event not in the shipper's form"]


def test_it_asks_from_since_with_the_pattern_and_the_bound() -> None:
    fake = Fake([])
    shown(fake)
    assert fake.asked == [(int(SINCE.timestamp() * 1000), alarms.PATTERN, alarms.LIMIT)]


def test_a_cut_listing_names_where_to_go_on_from() -> None:
    found = shown(Fake([event(ALARM, 10, n=1), event(ALARM, 125, n=2)], cut=True))
    assert found[-1] == (
        f"shadow1 stopped after {alarms.LIMIT} events of /ithildin/shadow/host, the last at "
        '2026-12-15T15:02:05Z. Run it again with --since "2026-12-15 15:02" for the rest'
    )
    assert len(found) == 3


def test_since_reads_utc_to_the_minute_and_defaults_to_the_lookback() -> None:
    now = dt.datetime(2026, 12, 16, 1, 15, tzinfo=dt.UTC)
    assert alarms.since_of("2026-12-15 15:40", now) == dt.datetime(
        2026, 12, 15, 15, 40, tzinfo=dt.UTC
    )
    assert alarms.since_of(None, now) == now - alarms.LOOKBACK
    for bad in ("2026-12-15", "15:40", "2026-12-15T15:40Z", "2026-12-16 02:00"):
        with pytest.raises(ValueError, match="--since"):
            alarms.since_of(bad, now)


@pytest.mark.parametrize("name", sorted(ACCOUNTS))
def test_the_session_may_read_its_own_host_group_and_nothing_else(name: str) -> None:
    place = account(name)
    statements = json.loads(alarms.policy(place))["Statement"]
    arn = f"arn:aws:logs:{place.region}:*:log-group:/ithildin/{place.environment}/host"
    assert statements == [
        {"Effect": "Allow", "Action": ["logs:FilterLogEvents"], "Resource": [arn, f"{arn}:*"]},
        {"Effect": "Deny", "NotAction": ["logs:FilterLogEvents"], "Resource": "*"},
        {"Effect": "Deny", "Action": ["logs:FilterLogEvents"], "NotResource": [arn, f"{arn}:*"]},
    ]
    assert alarms.group(place) == f"/ithildin/{place.environment}/host"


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


# The tool's own command line.


def run(argv: list[str], fakes: dict[str, Fake]) -> tuple[int, list[str], list[str]]:
    out, err = io.StringIO(), io.StringIO()
    code = ithildin.main(argv, loggers=lambda place: fakes[place.name], out=out, err=err)
    return code, out.getvalue().splitlines(), err.getvalue().splitlines()


def test_with_no_account_it_reads_every_account_and_a_fault_hides_none() -> None:
    refused = LogsUnread("ResourceNotFoundException", refused=True)
    fakes = {
        "shadow1": Fake([event(ALARM, 41)]),
        "paper1": Fake([], error=refused, group="/ithildin/paper/host"),
    }
    code, out, err = run(["alarm", "explain", "--since", "2026-12-15 15:00"], fakes)
    assert code == ithildin.REFUSED
    assert out == [shown(Fake([event(ALARM, 41)]))[0]]
    assert err == [
        "ithildin: paper1: refused: /ithildin/paper/host gave no lines "
        "(ResourceNotFoundException). A rerun gets the same answer"
    ]


def test_an_unanswered_read_ends_with_unreachable() -> None:
    fakes = {"shadow1": Fake([], error=LogsUnread("ThrottlingException", refused=False))}
    code, out, err = run(["alarm", "explain", "--account", "shadow1"], fakes)
    assert (code, out) == (ithildin.UNREACHABLE, [])
    assert err == [
        "ithildin: shadow1: not reached: /ithildin/shadow/host gave no lines "
        "(ThrottlingException). Run it again"
    ]


def test_a_bad_since_ends_with_usage_and_reads_nothing() -> None:
    fakes = {"shadow1": Fake([event(ALARM, 1)])}
    code, out, err = run(["alarm", "explain", "--since", "yesterday"], fakes)
    assert (code, out) == (ithildin.USAGE, [])
    assert err[0].startswith("ithildin: --since 'yesterday' is not a UTC time")
    assert fakes["shadow1"].asked == []


def test_an_unknown_account_is_refused() -> None:
    code, _, err = run(["alarm", "explain", "--account", "live1"], {})
    assert code == ithildin.REFUSED
    assert err[0].startswith("ithildin: refused:")


def test_a_reason_moves_no_cursor_on_the_terminal() -> None:
    line = PLAN_UNRUN("a reason").line("data").replace("a reason", "a \\u001b[2J reason")
    code, out, _ = run(
        ["alarm", "explain", "--account", "shadow1", "--since", "2026-12-15 15:00"],
        {"shadow1": Fake([event(line, 1)])},
    )
    assert code == ithildin.DONE
    assert "\x1b" not in out[0] and "\\x1b[2J" in out[0]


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
    assert client.asked[0] == {"logGroupName": "g", "startTime": 5, "filterPattern": "p"}
    assert [a.get("nextToken") for a in client.asked] == [None, "a", "b"]


def test_the_reader_stops_at_its_bound_only_with_more_to_read() -> None:
    assert LogReader(Client(page(1, 2)), "g").events(0, "p", 2)[1] is False
    found, cut = LogReader(Client(page(1, 2, 3)), "g").events(0, "p", 2)
    assert ([e.timestamp for e in found], cut) == ([1, 2], True)


def error(code: str, status: int) -> ClientError:
    response = {"Error": {"Code": code, "Message": "account 111111111111"}}
    response["ResponseMetadata"] = {"HTTPStatusCode": status}  # type: ignore[assignment]
    return ClientError(response, "FilterLogEvents")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("raised", "refused"),
    [
        (error("ResourceNotFoundException", 400), True),
        (error("AccessDeniedException", 400), True),
        (error("ThrottlingException", 400), False),
        (error("ServiceUnavailableException", 503), False),
        (error("SomethingNew", 429), False),
        (EndpointConnectionError(endpoint_url="https://logs"), False),
    ],
)
def test_the_reader_names_an_error_by_code_and_tells_refused_from_silent(
    raised: Exception, refused: bool
) -> None:
    with pytest.raises(LogsUnread) as caught:
        LogReader(Client(raised), "g").events(0, "p", 1)
    assert caught.value.refused is refused
    assert "111111111111" not in str(caught.value)
