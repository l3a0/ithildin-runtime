"""`ithildin dashboard`: what its page shows of each account, and who may read it.

Each account is read from a store in memory whose writes raise, so a test fails
where the dashboard writes. Blobs of monitoring are written here with
monitoring's own types, because the tool reads them as JSON and cannot import
them.
"""

from __future__ import annotations

import dataclasses
import http.client
import io
import json
import threading
from collections.abc import Iterator
from datetime import datetime, timedelta

import pytest

from ithildinruntime.core import (
    BlobHeader,
    DrillRecord,
    Heartbeat,
    OutputFile,
    RunHalt,
    account,
    drill_record_key,
    encode,
    encode_output,
    heartbeat_key,
    kill_switch_key,
    output_key,
    pages_prefix,
    plan_key,
    result_key,
    run_halt_key,
)
from ithildinruntime.journal import Journal
from ithildinruntime.monitoring.pages import PageClaim, PageSent
from ithildinruntime.monitoring.ping import PingRecord
from ithildinruntime.monitoring.stage import MonitoringStatus
from ithildinruntime.runtime import ithildin
from ithildinruntime.runtime.ithildin import dashboard
from ithildinruntime.runtime.ithildin.clears import Tools
from ithildinruntime.runtime.ithildin.dashboard import Board
from ithildinruntime.runtime.ithildin.health import account_health
from ithildinruntime.runtime.ithildin.release_check import Unreachable
from tests.support.journals import Memory, add, decision, planned, read, route
from tests.test_ithildin_reads import (
    DECISION,
    DIGEST,
    NAME,
    NOW,
    RUN,
    SHADOW,
    WRITER,
    NoGitHub,
    ReadOnly,
    base,
    hold,
    no_caller,
    put,
    record,
    result,
)

PAPER = account("paper1")
HEADER = BlobHeader(
    1, "shadow", RUN, "monitoring", "status", DECISION, {}, DIGEST, {"drill_rest": "c" * 64}
)


def shown(store: Memory, now: datetime = NOW, **kept: object) -> dict:
    """What the page shows of `SHADOW`, read from a copy of `store` that refuses writes."""
    frozen = ReadOnly(store.blobs)
    return account_health(frozen, SHADOW, now, **kept)  # type: ignore[arg-type]


def a_run(store: Memory) -> None:
    """A run with two stages of one decision, monitoring's status of it, a page and a drill."""
    put(store, plan_key("shadow", RUN), b"{}")
    put(store, result_key("shadow", RUN, DECISION, "data"), result("data", None))
    put(store, result_key("shadow", RUN, DECISION, "risk"), result("risk", record("too large")))
    status = MonitoringStatus(DECISION, False, None, ("risk",))
    put(
        store,
        output_key("shadow", RUN, DECISION, "monitoring", "status"),
        encode_output(MonitoringStatus, OutputFile(HEADER, (status,), False)),
    )
    claim = PageClaim(
        1, "mon-1", NOW, "a1", "c1", "risk halted", "Halts", "row 3", "first", "clears"
    )
    pages = pages_prefix("shadow", RUN)
    put(store, f"{pages}risk-halt/claim.json", encode(claim))
    put(store, f"{pages}risk-halt/sent.json", encode(PageSent(1, "mon-1", NOW)))
    put(
        store, f"{pages}store-out/claim.json", encode(dataclasses.replace(claim, reason="no store"))
    )


def drill(at: datetime, deployment: str = "shadow", held: bool = True) -> DrillRecord:
    return DrillRecord(
        1, "stored-halt", "r", "paper", "shadow", deployment, RUN, DIGEST, at, held, True, None,
        "owner", "a note",
    )  # fmt: skip


# What the page shows of one account


def test_a_quiet_account_shows_every_panel_with_nothing_read_failed() -> None:
    store, _ = base()
    got = shown(store)
    assert (got["code"], got["unread"]) == (0, [])
    assert got["switch"] == {"state": "not pulled"}
    assert got["strategies"] == [{"strategy": "drill_rest", "state": "on"}]
    assert got["stop"] == {"state": "not fired", "known": True}
    assert got["halts"] == {"open": [], "missed": [], "counted_clears": True}
    assert got["pin"] == DIGEST
    assert got["run"] is None
    assert got["verdict"] == {"state": "warn", "words": "No run since yesterday"}
    assert got["read_at"] == "2026-12-01T20:00:00Z"
    json.dumps(got)


def test_the_newest_run_shows_each_stage_and_monitorings_status_of_each_decision() -> None:
    store, _ = base()
    a_run(store)
    run = shown(store)["run"]
    assert (run["name"], run["ended"], run["plan"]) == (RUN, "open", True)
    assert run["stages"] == ["data", "risk"]
    (one,) = run["decisions"]
    assert one["at"] == "2026-12-01T19:40:00Z"
    assert one["cells"]["data"] == {"state": "ok"}
    assert one["cells"]["risk"] == {
        "state": "halt",
        "reason": "too large",
        "command": f"ithildin halt explain --account {NAME} shadow/{RUN}/20261201T194000Z/risk",
    }
    assert one["status"] == {"state": "halt", "halted": ["risk"]}


def test_the_pages_show_each_claim_and_whether_its_sent_record_is_stored() -> None:
    store, _ = base()
    a_run(store)
    pages = shown(store)["pages"]
    assert pages["known"] is True
    assert [(p["page"], p["reason"], p["sent"]) for p in pages["items"]] == [
        ("risk-halt", "risk halted", True),
        ("store-out", "no store", False),
    ]
    assert pages["items"][0]["claimed_at"] == "2026-12-01T20:00:00Z"


def test_the_newest_run_of_the_last_day_shows_with_its_own_date() -> None:
    store, _ = base()
    a_run(store)
    older = "2026-11-30"
    put(
        store,
        result_key("shadow", older, DECISION - timedelta(days=1), "data"),
        result("data", None),
    )
    assert shown(store)["run"]["name"] == RUN
    # An evening after 00:00 UTC still shows the session that just ended, by its own date.
    assert shown(store, NOW + timedelta(hours=5))["run"]["name"] == RUN


def test_a_halted_run_or_an_open_halt_reads_as_halted() -> None:
    store, _ = base()
    a_run(store)
    put(store, run_halt_key("shadow", RUN), encode(RunHalt(1, "shadow", RUN, "a fault", NOW)))
    assert shown(store)["verdict"] == {"state": "halt", "words": "Halted"}
    quiet, _ = base()
    hold(quiet)
    got = shown(quiet)
    assert got["verdict"] == {"state": "halt", "words": "Halted"}
    assert got["halts"]["open"][0]["command"].startswith(f"ithildin halt explain --account {NAME}")


def test_the_kill_switch_reads_first_among_what_stops_trading() -> None:
    store, _ = base()
    hold(store)
    put(store, kill_switch_key(NAME), b"")
    got = shown(store)
    assert got["switch"]["state"] == "pulled"
    assert got["verdict"] == {"state": "halt", "words": "Kill switch pulled"}


def test_a_read_that_fails_shows_its_line_and_hides_nothing_else() -> None:
    store, _ = base()
    a_run(store)
    put(store, result_key("shadow", RUN, DECISION, "data"), b"not json")
    got = shown(store)
    assert got["run"]["decisions"][0]["cells"]["data"] == {"state": "unread"}
    assert got["run"]["decisions"][0]["cells"]["risk"]["state"] == "halt"
    assert len(got["unread"]) == 1
    assert "data" in got["unread"][0]
    assert got["code"] != ithildin.DONE
    assert got["verdict"] == {"state": "warn", "words": "Some reads failed"}
    assert got["pages"]["items"]


def test_the_orders_are_the_newest_runs_from_the_journal() -> None:
    store, journal = base()
    a_run(store)
    later = DECISION + timedelta(minutes=20)
    one, other = planned(1, 4, at=DECISION), planned(1, 3, at=later)
    ours = dataclasses.replace(decision(one, at=DECISION), deployment="shadow")
    for made in (read(), ours, *route("Acknowledged", one)):
        add(journal, made)
    # Paper's decision of the same day names another deployment.
    theirs = add(journal, decision(other, at=later))
    for made in route("Intended", other, decided=theirs):
        add(journal, made)
    got = shown(store)["orders"]
    assert got["known"] is True
    assert [(o["client_order_id"], o["state"], o["qty"]) for o in got["items"]] == [
        (one.client_order_id, "Acknowledged", "4")
    ]


def test_each_drill_shows_its_newest_record_of_this_deployment() -> None:
    store, _ = base()
    for days, deployment, held in ((2, "shadow", False), (1, "shadow", True), (0, "other", False)):
        at = NOW - timedelta(days=days)
        put(store, drill_record_key("stored-halt", at), encode(drill(at, deployment, held)))
    (got,) = shown(store)["drills"]["items"]
    assert (got["drill"], got["at"], got["held"], got["digest"], got["push"]) == (
        "stored-halt",
        "2026-11-30T20:00:00Z",
        True,
        DIGEST,
        True,
    )


def test_the_heartbeats_show_the_supervisors_and_the_newest_ping() -> None:
    store, _ = base()
    beat = NOW - timedelta(minutes=2)
    put(store, heartbeat_key("shadow", "supervisor", beat), encode(Heartbeat(1, "sup-1", beat)))
    ping = NOW - timedelta(minutes=1)
    put(store, heartbeat_key("shadow", "monitoring", ping), encode(PingRecord(1, "m", ping, True)))
    beats = shown(store)["beats"]
    assert beats == {
        "supervisor": {"at": "2026-12-01T19:58:00Z"},
        "ping": {"at": "2026-12-01T19:59:00Z", "withheld": True},
    }


def test_a_kept_journal_reads_each_entry_once_across_refreshes() -> None:
    store, journal = base()
    for _ in range(5):
        add(journal, read())
    frozen = ReadOnly(store.blobs)
    kept = Journal(frozen, NAME)
    results: dict = {}
    account_health(frozen, SHADOW, NOW, kept, results)
    before = frozen.gets
    account_health(frozen, SHADOW, NOW, kept, results)
    entries = [k for k in store.blobs if k.startswith(f"journal/{NAME}/")]
    assert frozen.gets - before < len(entries)


def test_kept_results_are_not_read_again() -> None:
    store, _ = base()
    a_run(store)
    frozen = ReadOnly(store.blobs)
    results: dict = {}
    account_health(frozen, SHADOW, NOW, None, results)
    assert len(results) == 2
    before = frozen.gets
    account_health(frozen, SHADOW, NOW, None, results)
    kept = frozen.gets - before
    before = frozen.gets
    account_health(frozen, SHADOW, NOW, None, {})
    assert frozen.gets - before == kept + 2


# One board of every environment


class Counted:
    """The tools each account is read with, counting how often each account's are made."""

    def __init__(self, stores: dict[str, Memory], refused: set[str] = frozenset()) -> None:
        self.stores = {name: ReadOnly(store.blobs) for name, store in stores.items()}
        self.refused, self.made = refused, {name: 0 for name in stores}

    def __call__(self, place: object) -> Tools:
        name = place.name  # type: ignore[attr-defined]
        if name in self.refused:
            raise Unreachable(f"{name}: profile ithildin-x is not signed in")
        self.made[name] += 1
        return Tools(self.stores[name], no_caller, NoGitHub(), lambda: NOW, WRITER)


def test_an_account_not_reached_blanks_only_its_own_tab() -> None:
    shadow, _ = base()
    readers = Counted({NAME: shadow, "paper1": Memory()}, refused={"paper1"})
    got = Board(readers, lambda: NOW, (SHADOW, PAPER)).read()
    by = {e["environment"]: e["accounts"] for e in got["environments"]}
    assert [e["environment"] for e in got["environments"]] == ["shadow", "paper", "live"]
    assert by["shadow"][0]["account"] == NAME
    assert "verdict" in by["shadow"][0]
    assert by["paper"] == [
        {
            "environment": "paper",
            "account": "paper1",
            "unopened": "not reached: paper1: profile ithildin-x is not signed in",
        }
    ]
    assert by["live"] == [{"environment": "live", "account": None}]
    assert got["refresh"] == dashboard.REFRESH


def test_a_session_is_kept_until_its_age_and_opened_again_after_a_failed_read() -> None:
    shadow, _ = base()
    readers = Counted({NAME: shadow})
    now = [NOW]
    board = Board(readers, lambda: now[0], (SHADOW,))
    board.read()
    board.read()
    assert readers.made[NAME] == 1
    now[0] = NOW + timedelta(minutes=45)
    board.read()
    assert readers.made[NAME] == 2
    put(readers.stores[NAME], result_key("shadow", RUN, DECISION, "data"), b"not json")
    board.read()
    board.read()
    assert readers.made[NAME] == 3


def test_a_fault_of_the_tools_own_shows_in_its_tab_as_one_line() -> None:
    def broken(place: object) -> Tools:
        raise KeyError("boom")

    got = Board(broken, lambda: NOW, (SHADOW,)).read()
    assert got["environments"][0]["accounts"][0]["unopened"] == "failed: KeyError: 'boom'"


# The server


@pytest.fixture
def served() -> Iterator[tuple[int, str]]:
    shadow, _ = base()
    board = Board(Counted({NAME: shadow}), lambda: NOW, (SHADOW,))
    token = "tok-en"
    server = dashboard._Server(("127.0.0.1", 0), dashboard._handler(board, token))
    port = server.server_address[1]
    server.allowed_host = f"127.0.0.1:{port}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield port, token
    finally:
        server.shutdown()
        server.server_close()


def ask(port: int, path: str, host: str | None = None) -> http.client.HTTPResponse:
    link = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    link.putrequest("GET", path, skip_host=True)
    link.putheader("Host", host or f"127.0.0.1:{port}")
    link.endheaders()
    return link.getresponse()


def test_the_server_answers_only_its_own_host_with_the_token(served: tuple[int, str]) -> None:
    port, token = served
    assert ask(port, "/").status == 403
    assert ask(port, "/?t=wrong").status == 403
    assert ask(port, f"/?t={token}", host=f"evil.example:{port}").status == 403
    assert ask(port, f"/?t={token}", host=f"localhost:{port}").status == 403
    assert ask(port, f"/nothing?t={token}").status == 404
    page = ask(port, f"/?t={token}")
    assert page.status == 200
    body = page.read().decode()
    assert f"app.js?t={token}" in body and "{token}" not in body


def test_every_answer_carries_the_content_policy(served: tuple[int, str]) -> None:
    port, token = served
    for path in ("/", "/app.js", "/app.css", "/health.json", "/nothing"):
        answer = ask(port, f"{path}?t={token}")
        assert answer.getheader("Content-Security-Policy", "").startswith("default-src 'self'")
        assert answer.getheader("X-Content-Type-Options") == "nosniff"
        assert answer.getheader("Cache-Control") == "no-store"
    refused = ask(port, "/")
    assert refused.getheader("Content-Security-Policy", "").startswith("default-src 'self'")


def test_the_health_answer_is_the_boards_reading(served: tuple[int, str]) -> None:
    port, token = served
    answer = ask(port, f"/health.json?t={token}")
    assert answer.getheader("Content-Type") == "application/json"
    got = json.loads(answer.read())
    assert got["environments"][0]["accounts"][0]["account"] == NAME


def test_the_page_loads_nothing_from_another_address() -> None:
    page = dashboard._PAGE
    for name in ("index.html", "app.js", "app.css"):
        text = page.joinpath(name).read_text()
        assert "http://" not in text and "https://" not in text and "//cdn" not in text
        assert " style=" not in text and "onclick" not in text
    assert "<script>" not in page.joinpath("index.html").read_text()


# The command


def test_the_command_serves_the_board_on_the_port_given() -> None:
    seen: list[int] = []

    def serving(board: Board, port: int, say: object) -> None:
        seen.append(port)

    out, err = io.StringIO(), io.StringIO()
    code = ithildin.main(["dashboard", "--port", "8123"], serving=serving, out=out, err=err)
    assert (code, seen) == (ithildin.DONE, [8123])


def test_a_port_that_cannot_be_served_refuses_in_one_line() -> None:
    def serving(board: Board, port: int, say: object) -> None:
        raise OSError(48, "Address already in use")

    out, err = io.StringIO(), io.StringIO()
    code = ithildin.main(["dashboard", "--port", "8123"], serving=serving, out=out, err=err)
    assert code == ithildin.REFUSED
    lines = err.getvalue().splitlines()
    assert len(lines) == 1
    assert "port 8123" in lines[0] and "Address already in use" in lines[0]


@pytest.mark.parametrize("port", ["-1", "65536", "http"])
def test_a_port_that_is_no_port_is_a_usage_error(port: str) -> None:
    out, err = io.StringIO(), io.StringIO()
    code = ithildin.main(["dashboard", "--port", port], out=out, err=err)
    assert code == ithildin.USAGE


def test_the_dashboards_session_can_only_read_and_list_its_bucket() -> None:
    policy = json.loads(ithildin._read_policy("b"))
    allowed = [s for s in policy["Statement"] if s["Effect"] == "Allow"]
    assert sorted(a for s in allowed for a in s["Action"]) == ["s3:GetObject", "s3:ListBucket"]
    assert {s["Resource"] for s in allowed} == {"arn:aws:s3:::b/*", "arn:aws:s3:::b"}
    (deny,) = [s for s in policy["Statement"] if s["Effect"] == "Deny"]
    assert deny["Action"] == ["kms:*", "ssm:*", "sts:*"]
