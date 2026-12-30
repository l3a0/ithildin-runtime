"""`ithildin drill record`: a drill's record, its key, its format and the rows it may name.

Each command runs against a store in memory and a caller named by a fixed ARN,
so nothing here reaches AWS. docs/halts-and-drills.md is read for each row a
drill names, so a renamed row or a moved gate fails here before a record names
a row no gate reads, and docs/what-a-person-runs.md for the short names it gives
steps for, so the tool records no drill the page has no steps for.
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from ithildinruntime.adapters.ntfy import page_of
from ithildinruntime.core import (
    ACCOUNTS,
    BUNDLE_PLAN_FORMAT,
    DRILL_RECORD_FORMAT,
    DRILLS,
    OPENING_ALARMS,
    PAGE_ROUTES,
    PLAN_FORMAT,
    BundlePlan,
    CodecError,
    DrillRecord,
    Mode,
    Plan,
    StoreUnavailable,
    SupervisorStart,
    decode,
    drill_record_key,
    encode,
    plan_key,
    read_drill_record,
    release_pin_key,
    supervisor_start_key,
)
from ithildinruntime.monitoring.alarms import SWITCH_PULLED
from ithildinruntime.runtime import ithildin
from ithildinruntime.runtime.ithildin.clears import Tools
from ithildinruntime.runtime.ithildin.drills import drill_record
from tests.support.journals import BY, Memory
from tests.support.starts import format_one
from tests.test_alarms import every_kind

DOCS = Path(__file__).resolve().parents[1] / "docs"
DOC = DOCS / "halts-and-drills.md"
RUNBOOK = DOCS / "what-a-person-runs.md"
NOW = datetime(2026, 12, 3, 22, 0, tzinfo=UTC)
SESSION = "2026-12-03"
DIGEST = "sha256:" + "a" * 64
OTHER = "sha256:" + "b" * 64
# A release whose digest holds 12 decimal digits in a row, 770347762413, which the account-id
# form refuses wherever the digest is not passed over.
TWELVE_DIGITS = "sha256:5fe2fc7c" + "e" * 42 + "770347762413d1"


class Hub:
    def merge_commit(self, pull_request: int) -> str | None:
        raise AssertionError("a drill's record runs no release check")

    def contains(self, commit: str, reader: str) -> bool:
        raise AssertionError("a drill's record runs no release check")


def started(
    store: Memory,
    release: str,
    count: int = 1,
    deployment: str = "shadow",
    boot: str = "boot1",
    at: datetime = NOW,
) -> None:
    """Store one supervisor start of the session, on `release`."""
    start = SupervisorStart(1, deployment, SESSION, boot, count, release, at)
    store.blobs[supervisor_start_key(deployment, SESSION, boot, count)] = format_one(start)
    store._keys = sorted(store.blobs)


def planned(release: str = DIGEST, pin: str = OTHER, bundle: str | None = None) -> Memory:
    """A store holding the session's plan and its supervisor's start, which ran `release`.

    It holds a pin naming `pin` too. The pin names the release the next session
    takes, so it differs from the session's by default, as it does after a
    merge during the session.
    """
    store = Memory()
    plan = Plan(PLAN_FORMAT, "shadow", SESSION, Mode.SHADOW, release, (), ())
    if bundle is not None:
        plan = BundlePlan(**vars(plan) | {"format": BUNDLE_PLAN_FORMAT, "bundle": bundle})
    store.blobs[plan_key("shadow", SESSION)] = encode(plan)
    started(store, release)
    store.blobs[release_pin_key()] = json.dumps({"digest": pin}).encode()
    store._keys = sorted(store.blobs)
    return store


def run(store: Memory, *argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    made = Tools(store, lambda: BY, Hub(), lambda: NOW)
    code = ithildin.main(list(argv), tools=lambda _: made, out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def record(drill: str, *more: str, session: str = SESSION) -> list[str]:
    return [
        "drill",
        "record",
        "--account",
        "shadow1",
        "--drill",
        drill,
        "--session",
        session,
        *more,
    ]


def stored(store: Memory, drill: str) -> DrillRecord:
    return decode(store.blobs[drill_record_key(drill, NOW)], DrillRecord)


def test_a_drill_of_a_session_on_a_bundle_names_the_bundle_too() -> None:
    name = "b" * 64
    argv = record("stored-halt", "--outcome", "held", "--push", "arrived", "--note", "it halted")
    plain, bundled = planned(), planned(bundle=name)
    assert run(plain, *argv)[0] == ithildin.DONE
    code, out, err = run(bundled, *argv)
    assert (code, err) == (ithildin.DONE, "")
    assert f"in the session of {SESSION} on {DIGEST} with bundle {name[:12]}" in out
    key = drill_record_key("stored-halt", NOW)
    ours, theirs = read_drill_record(plain.blobs[key]), read_drill_record(bundled.blobs[key])
    assert (ours.format, ours.bundle) == (1, None)
    assert (theirs.format, theirs.bundle, theirs.digest) == (2, name, DIGEST)
    # A record of the image's strategies holds no such field, so an earlier checkout reads it.
    assert "bundle" not in json.loads(plain.blobs[key])
    for spoiled in ({"format": 1}, {"bundle": "image"}, {"bundle": "B" * 64}):
        data = json.dumps(json.loads(bundled.blobs[key]) | spoiled).encode()
        with pytest.raises(CodecError):
            read_drill_record(data)


def _rows() -> set[tuple[str, str]]:
    """Each row of the doc's tables, by its first cell and its last, the gate."""
    found = set()
    for line in DOC.read_text().splitlines():
        if line.startswith("| ") and not line.startswith("| ---"):
            cells = [cell.strip() for cell in line.strip().strip("|").split(" | ")]
            found.add((cells[0], cells[-1]))
    return found


@pytest.mark.parametrize("drill", sorted(DRILLS))
def test_each_drill_names_a_row_the_doc_holds_with_its_gate(drill: str) -> None:
    row = DRILLS[drill]
    assert (row.row, row.gate) in _rows(), f"{row.row!r} with gate {row.gate!r} is no row"
    assert re.fullmatch(r"[a-z]+(-[a-z]+)*", drill)


def test_the_tool_records_exactly_the_drills_the_runbook_gives_steps_for() -> None:
    text = RUNBOOK.read_text()
    table = text.split("**Table:** Each drill's short name and the row it records", 1)[1]
    rows = re.findall(
        r"^\| `([a-z-]+)` \| ([^|]+?) \| ([^|]+?) \| (Yes|No) \|$",
        table.split("\n\n", 2)[1],
        re.M,
    )
    # The gate is compared too, since a row such as "Dead-man" stands under two gates.
    assert {n: (row, gate, push == "Yes") for n, row, gate, push in rows} == {
        name: (drill.row, drill.gate, drill.push) for name, drill in DRILLS.items()
    }


def test_each_record_line_of_the_runbook_names_a_drill_the_tool_records() -> None:
    # Every `--drill <name>` the runbook tells a person to record is one the tool takes, and
    # every drill but `named-pulls`, whose steps live in its row, has a line that records it.
    named = set(re.findall(r"--drill ([a-z][a-z-]*)", RUNBOOK.read_text()))
    assert named == set(DRILLS) - {"named-pulls"}


def test_the_kill_switch_drill_passes_only_where_its_page_arrived() -> None:
    # The row needs a push, so a record that held says the page came, and a run whose page never
    # came records as failed with the push missing.
    section = RUNBOOK.read_text().split("#### Drill the kill switch on shadow", 1)[1]
    section = section.split("\n#### ", 1)[0]
    assert DRILLS["kill-switch"].push
    assert re.findall(r"--outcome held --push (\w+)", section) == ["arrived"]
    assert "Record with `--outcome failed` in every other case, with `--push missing`" in section
    # The page the steps expect is the one monitoring sends.
    page = page_of("shadow", "monitoring", SWITCH_PULLED("a reason"))
    assert f"titled `{page.title}`" in section
    assert f"opens `{page.body.splitlines()[0]}`" in section
    # So are the claim it reads the reason from, which `test_switch_pulled.py` holds, and the
    # release's check for the page.
    assert "--include 'switch-pulled-*/claim.json'" in section and "jq -r .reason" in section
    assert "`Orders the journal holds that it cancelled: 1.`" in section
    assert f"monitoring/alarms.py | grep -c '{SWITCH_PULLED.cause}'`" in section
    late = RUNBOOK.read_text().split("#### Drill the late cancel under a pulled switch\n", 1)[1]
    late = late.split("\n#### ", 1)[0]
    assert f"one new page, titled `{page.title}`" in late
    assert f"grep -c '{SWITCH_PULLED.cause}' ../shadow-release-<commit>" in late


def _tables() -> dict[tuple[str, str], str]:
    """Each table row, by its first cell and its gate, to the first heading of its table."""
    found: dict[tuple[str, str], str] = {}
    heading = ""
    for line in DOC.read_text().splitlines():
        if not line.startswith("| "):
            heading = ""
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split(" | ")]
        if not heading:
            heading = cells[0]
        elif not line.startswith("| ---"):
            assert (cells[0], cells[-1]) not in found, line
            found[(cells[0], cells[-1])] = heading
    return found


PATHS = (
    "**Table:** Each path a page takes to the phone, and the shadow drill whose record carries it"
)


def _paths() -> list[list[str]]:
    """Each row of the table of paths a page takes, as its cells."""
    table = DOC.read_text().split(PATHS, 1)[1].split("\n\n", 2)[1]
    return [
        [cell.strip() for cell in line.strip().strip("|").split(" | ")]
        for line in table.splitlines()[2:]
    ]


def test_the_table_of_paths_gives_each_path_its_drill_and_its_rows() -> None:
    # Each path with the drills its record cell names and the rows its pages cell names in
    # backticks. A row or a drill moved to another path hands a page to a record that never
    # showed its route, so the map is pinned path by path rather than its names as a set. A page
    # the cell names only in plain words, such as the daily report's, is not pinned here.
    assert [
        (path, re.findall(r"`([^`]+)`", drill), re.findall(r"`([A-Z][^`]*)`", pages))
        for path, pages, drill in _paths()
    ] == [
        (
            "Monitoring's claim under the run, `runs/<deployment>/<run>/monitoring/pages/`",
            ["stored-halt", "claim-wait-long"],
            ["A stage stored a halt that names no earlier one"],
        ),
        (
            "Monitoring's claim under `flags/<deployment>/`",
            ["move-flag"],
            [
                "A close, or a quote's midpoint, past the written multiple",
                "A close below its bar's low",
                "A checkpoint of the journal does not match the journal's own entry at its number",
            ],
        ),
        (
            "Monitoring's claim under `load/`",
            [],
            [
                "Load reaches the level where the rewrite's planning starts",
                "Load nears the 1x limit",
            ],
        ),
        (
            "Monitoring's push with no claim",
            ["stored-halt"],
            [
                "A handler failed with an error it did not handle",
                "A worker's plan it cannot run",
                "A claim on a page that monitoring cannot read",
                "Pages a day reach 75% of the push server's daily limit",
            ],
        ),
        ("The forwarder on the host", ["switch-cancel-late", "claim-wait-long"], []),
        (
            "The host's `OnFailure` handler",
            ["supervisor-restarted"],
            ["A unit or the Docker daemon failed, restarts or reached its limit"],
        ),
        ("healthchecks.io's ntfy integration", [], ["Dead-man"]),
        (
            "The EventBridge route from a CloudWatch alarm, which "
            "[How each check reaches the owner]"
            "(architecture/07-deployment.md#environment-rule-9-how-each-check-reaches-the-owner) "
            "describes",
            [],
            [
                "A session-ready check's report is late",
                "The session-ready check's schedule stopped writing",
            ],
        ),
    ]


ROUTES = "**Table:** The routes to the phone, what each is made of, and the drills that show it"


def test_the_table_of_routes_names_the_drills_an_opening_takes() -> None:
    # The page tells a person which drill to run where a route changed, and the command reads
    # PAGE_ROUTES. The drills of each route are also those of its path in the table below it.
    table = DOC.read_text().split(ROUTES, 1)[1].split("\n\n", 2)[1]
    named = [
        tuple(re.findall(r"`([^`]+)`", line.rstrip(" |").rpartition(" | ")[2]))
        for line in table.splitlines()[2:]
    ]
    assert named == [PAGE_ROUTES["monitoring"].drills, PAGE_ROUTES["forwarder"].drills]
    paths = {path: tuple(re.findall(r"`([^`]+)`", drill)) for path, _pages, drill in _paths()}
    run = next(path for path in paths if path.startswith("Monitoring's claim under the run"))
    assert [paths[run], paths["The forwarder on the host"]] == named


def test_each_drill_the_table_of_paths_names_records_a_push_the_tool_records() -> None:
    # Paper's gate reads a carried row's record under the drill this table names, so a name
    # the tool never records, or a drill whose record shows no push, would show no path.
    named = []
    for _path, _pages, drill in _paths():
        for name in re.findall(r"`([^`]+)`", drill):
            named.append(name)
            assert name in DRILLS, name
            assert DRILLS[name].push, name
    assert named


def test_each_row_the_table_of_paths_names_is_a_row_the_doc_holds() -> None:
    # A row is named by its whole first cell, or by the row its alarm's kind names.
    first = {row for row, _gate in _rows()}
    kinds = {kind.row for kind in every_kind() if any(cell.startswith(kind.row) for cell in first)}
    named = 0
    for _path, pages, _drill in _paths():
        for name in re.findall(r"`([A-Z][^`]*)`", pages):
            named += 1
            assert name in first or name in kinds, name
    assert named


def test_each_row_that_points_at_the_table_of_paths_names_its_paths_drill() -> None:
    # A row outside the table that sends its shadow record to the table names the drill there
    # too. A misspelt drill, or another path's drill, sends whoever checks paper's gate to a
    # record that never showed this page's route. A row names its path only in plain words, so
    # each row's drills are pinned in doc order against a typed list, and each must be a drill
    # the table gives. A row names a drill as "`<drill>`'s", and every other hyphenated name in
    # it must be a drill already pinned for that row or one of the names below that is no drill,
    # so a drill named in other words, or misspelt, still fails. The map test pins which path
    # carries which drill, so a change to the table means reading this list again.
    # A page's scope and two names of a kill switch's entry.
    not_drills = {"left-order", "outside-pull", "outside-unread"}
    lines = [
        line
        for line in DOC.read_text().splitlines()
        if line.startswith("| ") and "#which-shadow-record-carries-each-pages-path" in line
    ]
    rows = [
        (line[2:].split(" | ")[0], re.findall(r"`([a-z]+(?:-[a-z]+)+)`'s", line)) for line in lines
    ]
    named = [set(re.findall(r"`([a-z]+(?:-[a-z]+)+)`", line)) for line in lines]
    expected = [
        ("A takeover of a dead runner's send stage leaves", ["switch-cancel-late"]),
        ("A send that answers anything but `Acknowledged`", ["switch-cancel-late", "stored-halt"]),
        ("A limit cut a target to less than its strategy holds", ["stored-halt"]),
        ("A cancel left `CancelSent` past its deadline", ["switch-cancel-late", "stored-halt"]),
        ("Execution's start met a fault looking up", ["switch-cancel-late"]),
        ("Broker requests on one bucket pass 75% of that bucket's share", ["switch-cancel-late"]),
        ("A breaker opened on the broker or the store", ["switch-cancel-late", "stored-halt"]),
        ("A breaker's release journaled twice under one count", ["switch-cancel-late"]),
        ("A takeover of a dead runner's send stage waits", ["switch-cancel-late"]),
        ("Load nears the 1x limit", []),
        ("The comparison with the replay passes half the time", ["stored-halt"]),
        ("A replay's folder nears its limit", ["stored-halt"]),
        ("An execution start that took too long to serve the kill switch", ["switch-cancel-late"]),
        ("The comparison with the replay halts", ["stored-halt"]),
        ("The forwarder's unit fails", ["supervisor-restarted"]),
        ("A strategy's retiring result was reached, or its measure cou", ["switch-cancel-late"]),
        ("A session's retiring check could not be measured, which alon", ["switch-cancel-late"]),
        ("An invalid stress move, or a lost registration", ["switch-cancel-late", "stored-halt"]),
        ("A strategy's registered sample ended", ["switch-cancel-late"]),
        ("The journal and the stored records name different open sampl", ["switch-cancel-late"]),
        ("A decision is not compared with the replay", ["stored-halt"]),
        ("A decision differs from its replay", ["stored-halt"]),
        ("A paper session's comparison with its replay found an error", ["stored-halt"]),
        ("A paper session's comparison cannot read", ["stored-halt"]),
        ("A session has no result of its comparison", ["stored-halt"]),
        (
            "Paper runs a release that no overnight replay has run an open sample on",
            ["switch-cancel-late"],
        ),
        ("A release changes an order of an open sample", ["stored-halt"]),
        ("A release's replay of a sample cannot read a decision", ["stored-halt"]),
        ("A release's replay of a sample nears or passes its time limit", ["stored-halt"]),
    ]
    assert len(rows) == len(expected)
    for (first, drills), (start, pinned) in zip(rows, expected, strict=True):
        assert first.startswith(start), first[:60]
        assert drills == pinned, start
    for (first, drills), names in zip(rows, named, strict=True):
        assert names - not_drills == set(drills), first[:60]
    given = {name for _path, _pages, drill in _paths() for name in re.findall(r"`([^`]+)`", drill)}
    assert {name for _first, drills in rows for name in drills} <= given


def test_the_runbook_checks_the_records_of_every_drill_the_table_of_paths_names() -> None:
    # The runbook checks the VM behind each record that carries another row's push, naming the
    # drills by their number in its list. A drill the table gains or loses would leave that
    # sentence stale, so the drills it numbers must be the drills the table's cells link. The
    # steps to take before those drills run name them again, so they must name the same ones.
    linked = set()
    for _path, _pages, drill in _paths():
        linked |= set(re.findall(r"what-a-person-runs\.md#(drill-[a-z0-9-]+)", drill))
    section = RUNBOOK.read_text().split("### Drill shadow before paper's gate", 1)[1]
    section = section.split("\n### ", 1)[0]
    listed = dict(re.findall(r"^(\d+)\. \[Drill [^\]]+\]\(#(drill-[a-z0-9-]+)\)", section, re.M))
    numbers = re.search(r"The records of drills ([\d, and]+) also carry", section)
    assert numbers
    numbered = re.findall(r"\d+", numbers.group(1))
    assert not set(numbered) - listed.keys(), sorted(set(numbered) - listed.keys())
    named = {listed[n] for n in numbered}
    assert named == linked
    before = re.search(r"Before running drills ([\d, and]+) at all", section)
    assert before and before.group(1) == numbers.group(1)


def test_each_field_the_runbook_reads_from_a_drill_record_is_one_the_record_holds() -> None:
    # Paper's gate counts a carried record on the fields the runbook prints with jq. A renamed
    # field prints null, so the record reads as failing and the drill runs again for nothing.
    # The first condition reads a record as passing where it prints true for both held and push,
    # so the runbook must hold a read that prints both.
    filters = re.findall(r"\| jq -r (?:'([^']+)'|(\.[^\s`']+))", RUNBOOK.read_text())
    reads = [
        re.findall(r"\.([A-Za-z_][A-Za-z0-9_]*)", quoted or bare)
        for quoted, bare in filters
        if re.search(r"\.held\b", quoted or bare)
    ]
    assert reads
    assert any({"held", "push"} <= set(fields) for fields in reads)
    for fields in reads:
        assert set(fields) <= set(DrillRecord.__dataclass_fields__), fields


@pytest.mark.parametrize("drill", sorted(DRILLS))
def test_a_drill_records_a_push_exactly_where_its_row_raises_an_alarm(drill: str) -> None:
    # The push topic's row has no alarm of its own, and its steps send three pushes. The strategy
    # bundle's row has none either, and its steps expect the page of another row.
    row, own_steps = DRILLS[drill], {"push-topic", "strategy-bundle"}
    assert row.push == (_tables()[(row.row, row.gate)] == "Alarm" or drill in own_steps)


def test_no_drill_the_tool_records_asks_for_an_email() -> None:
    # The runbook's short-name table has no email column yet. The first drill that asks for an
    # email adds one, and replaces this test with a comparison against that column.
    assert [name for name, drill in DRILLS.items() if drill.email] == []


def test_a_drill_that_held_is_recorded_on_the_digest_its_session_ran() -> None:
    store = planned()
    code, out, err = run(store, *record("absent-switch", "--outcome", "held", "--note", "no blob"))
    assert (code, err) == (0, "")
    made = stored(store, "absent-switch")
    assert made == DrillRecord(
        DRILL_RECORD_FORMAT,
        "absent-switch",
        "An absent switch",
        "paper",
        "shadow",
        "shadow",
        SESSION,
        DIGEST,
        NOW,
        True,
        None,
        None,
        BY,
        "no blob",
    )
    assert decode(encode(made), DrillRecord) == made
    said = "drills/absent-switch/20261203T220000.000000Z.json: the outcome held, in the session"
    assert f"{said} of {SESSION} on {DIGEST}" in out


def test_a_drill_that_failed_and_a_push_that_never_came_are_recorded_so() -> None:
    store = planned()
    argv = record("supervisor-restarted", "--outcome", "failed", "--push", "missing")
    code, out, _ = run(store, *argv, "--note", "no page")
    assert code == 0
    made = stored(store, "supervisor-restarted")
    assert (made.held, made.push, made.email) == (False, False, None)
    assert "the outcome did not hold, the push did not arrive" in out


def test_the_record_names_the_accounts_environment_and_deployment_not_its_mode() -> None:
    shadow = ACCOUNTS["shadow1"]
    place = type(shadow)(
        "ci1", "ci", shadow.mode, "ci-run", shadow.region, shadow.bucket, shadow.strategies
    )
    store = Memory()
    plan = Plan(PLAN_FORMAT, "ci-run", SESSION, Mode.SHADOW, DIGEST, (), ())
    store.blobs[plan_key("ci-run", SESSION)] = encode(plan)
    started(store, DIGEST, deployment="ci-run")
    made = Tools(store, lambda: BY, Hub(), lambda: NOW)
    said: list[str] = []
    drill_record(made, place, "absent-switch", SESSION, True, None, None, "no blob", said.append)
    written = stored(store, "absent-switch")
    assert (written.environment, written.deployment, written.digest) == ("ci", "ci-run", DIGEST)
    assert "on ci at" in said[0]


@pytest.mark.parametrize(
    ("argv", "said"),
    [
        (record("no-such", "--outcome", "held"), "names no drill this tool records"),
        (record("push-topic", "--outcome", "held"), "sends a page, so give --push"),
        (record("absent-switch", "--outcome", "held", "--push", "arrived"), "sends no page"),
        (
            record("push-topic", "--outcome", "held", "--push", "arrived", "--email", "arrived"),
            ("sends no page that --email"),
        ),
        (record("absent-switch", "--outcome", "held", session="2026-12-02"), "is not stored"),
        (record("absent-switch", "--outcome", "held", session="2026-13-01"), "no session date"),
        (record("absent-switch", "--outcome", "held", session="2026-12-3"), "no session date"),
        (record("absent-switch", "--outcome", "held", session="today"), "no session date"),
    ],
)
def test_a_record_that_would_mislead_is_refused_and_nothing_is_written(
    argv: list[str], said: str
) -> None:
    store = planned()
    code, out, err = run(store, *argv, "--note", "what it showed")
    assert code == ithildin.REFUSED and out == "" and said in err
    assert not any(key.startswith("drills/") for key in store.blobs)


class Unreadable(Memory):
    def get(self, key: str) -> bytes:
        raise StoreUnavailable(key, "no answer")


def test_a_plan_the_store_cannot_read_is_unreachable_and_nothing_is_written() -> None:
    store = Unreadable(planned().blobs)
    code, out, err = run(store, *record("absent-switch", "--outcome", "held", "--note", "x"))
    assert (code, out) == (ithildin.UNREACHABLE, "") and "could not be read" in err
    assert not any(key.startswith("drills/") for key in store.blobs)


def test_a_session_whose_supervisor_restarted_on_another_release_is_refused() -> None:
    store = planned()
    started(store, DIGEST, count=1)
    started(store, OTHER, count=2)
    code, _, err = run(store, *record("absent-switch", "--outcome", "held", "--note", "x"))
    assert code == ithildin.REFUSED and f"started the supervisor on {OTHER}" in err
    assert not any(key.startswith("drills/") for key in store.blobs)


def test_the_restart_drills_own_session_is_recorded() -> None:
    store = planned()
    started(store, DIGEST, count=2, at=NOW + timedelta(minutes=5))
    started(store, DIGEST, boot="boot2", at=NOW + timedelta(hours=1))
    argv = record("supervisor-restarted", "--outcome", "held", "--push", "arrived")
    code, _, err = run(store, *argv, "--note", "one restart, then beats")
    assert (code, err) == (0, "")
    assert stored(store, "supervisor-restarted").digest == DIGEST


def test_a_start_before_the_plan_on_another_release_is_passed_over() -> None:
    store = planned()
    started(store, OTHER, boot="boot0", at=NOW - timedelta(minutes=10))
    code, _, err = run(store, *record("absent-switch", "--outcome", "held", "--note", "x"))
    assert (code, err) == (0, "")
    assert stored(store, "absent-switch").digest == DIGEST


def test_a_start_on_another_release_at_the_same_instant_as_the_plans_is_refused() -> None:
    store = planned()
    started(store, OTHER, boot="boot0", at=NOW)
    code, _, err = run(store, *record("absent-switch", "--outcome", "held", "--note", "x"))
    assert code == ithildin.REFUSED and f"started the supervisor on {OTHER}" in err


def test_another_release_between_two_starts_on_the_plans_is_refused() -> None:
    store = planned()
    started(store, OTHER, count=2, at=NOW + timedelta(minutes=5))
    started(store, DIGEST, count=3, at=NOW + timedelta(minutes=10))
    code, _, err = run(store, *record("absent-switch", "--outcome", "held", "--note", "x"))
    assert code == ithildin.REFUSED and f"started the supervisor on {OTHER}" in err
    assert not any(key.startswith("drills/") for key in store.blobs)


def test_a_session_whose_starts_all_ran_another_release_is_refused() -> None:
    store = planned()
    for key in [key for key in store.blobs if "/starts/" in key]:
        del store.blobs[key]
    started(store, OTHER)
    code, _, err = run(store, *record("absent-switch", "--outcome", "held", "--note", "x"))
    assert code == ithildin.REFUSED and f"holds no supervisor start on {DIGEST}" in err
    assert not any(key.startswith("drills/") for key in store.blobs)


class StartsUnlisted(Memory):
    def list(self, prefix: str, after: str | None) -> list[str]:
        if "/starts/" in prefix:
            raise StoreUnavailable(prefix, "no answer")
        return super().list(prefix, after)


class StartUnread(Memory):
    def get(self, key: str) -> bytes:
        if "/starts/" in key:
            raise StoreUnavailable(key, "no answer")
        return super().get(key)


@pytest.mark.parametrize(
    ("kind", "said"), [(StartsUnlisted, "could not be listed"), (StartUnread, "could not be read")]
)
def test_starts_the_store_cannot_list_or_read_are_unreachable(kind: type, said: str) -> None:
    store = kind(planned().blobs)
    code, out, err = run(store, *record("absent-switch", "--outcome", "held", "--note", "x"))
    assert (code, out) == (ithildin.UNREACHABLE, "") and said in err
    assert not any(key.startswith("drills/") for key in store.blobs)


def test_a_start_that_is_no_supervisor_start_is_refused() -> None:
    store = planned()
    store.blobs[supervisor_start_key("shadow", SESSION, "boot1", 2)] = b'{"release": "x"}'
    store._keys = sorted(store.blobs)
    code, _, err = run(store, *record("absent-switch", "--outcome", "held", "--note", "x"))
    assert code == ithildin.REFUSED and "is no supervisor start this checkout reads" in err
    assert not any(key.startswith("drills/") for key in store.blobs)


def test_a_session_with_no_supervisor_start_is_refused() -> None:
    store = planned()
    for key in [key for key in store.blobs if "/starts/" in key]:
        del store.blobs[key]
    store._keys = sorted(store.blobs)
    code, _, err = run(store, *record("absent-switch", "--outcome", "held", "--note", "x"))
    assert code == ithildin.REFUSED and "holds no supervisor start" in err
    assert not any(key.startswith("drills/") for key in store.blobs)


@pytest.mark.parametrize(
    ("deployment", "session", "mode"),
    [
        ("other", SESSION, Mode.SHADOW),
        ("shadow", "2026-12-02", Mode.SHADOW),
        ("shadow", SESSION, Mode.PAPER),
    ],
)
def test_a_plan_of_another_session_at_the_key_is_refused(
    deployment: str, session: str, mode: Mode
) -> None:
    store = planned()
    plan = Plan(PLAN_FORMAT, deployment, session, mode, DIGEST, (), ())
    store.blobs[plan_key("shadow", SESSION)] = encode(plan)
    code, _, err = run(store, *record("absent-switch", "--outcome", "held", "--note", "x"))
    assert code == ithildin.REFUSED and "not this account's session" in err
    assert not any(key.startswith("drills/") for key in store.blobs)


def test_bytes_at_the_plan_key_that_are_no_plan_are_refused() -> None:
    store = planned()
    store.blobs[plan_key("shadow", SESSION)] = json.dumps({"release": DIGEST}).encode()
    code, _, err = run(store, *record("absent-switch", "--outcome", "held", "--note", "x"))
    assert code == ithildin.REFUSED and "is no plan this checkout reads" in err
    assert not any(key.startswith("drills/") for key in store.blobs)


@pytest.mark.parametrize("release", [DIGEST + "0", "sha256:" + "a" * 63, "sha256:" + "A" * 64])
def test_a_plan_that_names_no_digest_is_refused(release: str) -> None:
    store = planned(release=release)
    code, _, err = run(store, *record("absent-switch", "--outcome", "held", "--note", "x"))
    assert code == ithildin.REFUSED and "names no digest" in err
    assert not any(key.startswith("drills/") for key in store.blobs)


@pytest.mark.parametrize(
    "note",
    [
        "  ",
        "ran as 123456789012",
        "denied to arn:aws:sts::x:assumed-role/y",
        "on i-0123456789abcdef0",
        "posted to https://example.test/hook",
        "posted to https://hooks.example",
        "pinged 0b1c2d3e-4f50-4a6b-8c7d-9e0f1a2b3c4d",
        "pinged 0B1C2D3E-4F50-4A6B-8C7D-9E0F1A2B3C4D",
        "ping_0b1c2d3e-4f50-4a6b-8c7d-9e0f1a2b3c4d",
        "vm_i-0123456789abcdef0",
        "on i-0123456789abcdef0_vm",
        "pinged 0b1c2d3e-4f50-4a6b-8c7d-9e0f1a2b3c4d_ok",
        "boot 3f2a9c1e4b5d4e6f8a7b9c0d1e2f3a4b restarted",
        "posted to HTTPS://hooks.example",
        "denied to ARN:AWS:sts::x",
        "bucket ithildin_123456789012 read",
        "posted to ntfy.example/topic",
        "pinged hc-ping.example/0b1c",
        "ran as 1234-5678-9012",
        "mailed someone@example.test",
    ],
)
def test_a_note_that_is_blank_or_holds_an_id_is_refused(note: str) -> None:
    store = planned()
    code, _, err = run(store, *record("absent-switch", "--outcome", "held", "--note", note))
    assert code == ithildin.REFUSED and "--note" in err
    assert note.strip() == "" or "which has the form of" in err
    assert not any(key.startswith("drills/") for key in store.blobs)


@pytest.mark.parametrize(
    ("note", "found"),
    [
        ("ran as 123456789012", "'123456789012'"),
        ("ping_0b1c2d3e-4f50-4a6b-8c7d-9e0f1a2b3c4d ok", "'0b1c2d3e-4f50-4a6b-8c7d-9e0f1a2b3c4d'"),
        ("mailed someone@example.test", "'someone@example.t'"),
        ("ran on sha256:" + "a" * 64 + " as 123456789012", "'123456789012'"),
        ("ran on sha256:" + "a" * 32, "'" + "a" * 32 + "'"),
        ("ran on " + DIGEST + "123456789012", "'123456789012'"),
        # The underscore the code puts in place of the digest is what the person sees.
        ("pulled registry.example.test/" + DIGEST, "'registry.example.test/_'"),
        ("ran on " + DIGEST + "b" * 32, "'" + "b" * 32 + "'"),
        ("ran on " + DIGEST + "i-0123456789abcdef0", "'i-0123456789abcdef0'"),
        ("ran on " + DIGEST + "arn:aws:s3:::x", "'arn:aws'"),
        ("read the_arn:aws:s3:::x", "'arn:aws'"),
        ("read thearn:aws:s3:::x", "'arn:aws'"),
        ("ran on sha256:" + "a" * 58 + "123456789012", "'123456789012'"),
        ("ran on sha256:" + "a" * 40 + "123456789012" + "a" * 12, "'123456789012'"),
    ],
)
def test_a_refused_note_names_what_it_found(note: str, found: str) -> None:
    code, _, err = run(planned(), *record("absent-switch", "--outcome", "held", "--note", note))
    assert code == ithildin.REFUSED and f"--note holds {found}, which" in err


@pytest.mark.parametrize(
    "note",
    [
        "killed the supervisor, and ithildin-data@1 and ithildin-alpha@2 kept beating",
        "push arrived @ 13:31 on the phone",
        "journald showed warn: restart limit not reached",
        "read infra/shadow/bucket before the drill",
        "ithildin-data@1.service kept beating",
        "ithildin-alarm@ithildin-supervisor.service.service paged",
        "fence held: 169.254.169.254/latest refused",
        "lag 0.5/1.0 s",
        "ran on " + DIGEST,
    ],
)
def test_a_note_naming_a_unit_a_time_or_a_path_is_recorded(note: str) -> None:
    store = planned()
    code, _, err = run(store, *record("absent-switch", "--outcome", "held", "--note", note))
    assert (code, err) == (0, "")
    assert stored(store, "absent-switch").note == note


def test_a_note_naming_the_sessions_release_is_recorded_though_it_holds_12_digits() -> None:
    note = "ran on " + TWELVE_DIGITS
    store = planned(release=TWELVE_DIGITS)
    code, _, err = run(store, *record("absent-switch", "--outcome", "held", "--note", note))
    assert (code, err) == (0, "")
    assert stored(store, "absent-switch").note == note
    code, _, err = run(planned(), *record("absent-switch", "--outcome", "held", "--note", note))
    assert code == ithildin.REFUSED and "--note holds '770347762413', which" in err


# What the command says for each session it refuses, or whose plan it cannot read, before it
# accepts a plan.
BEFORE_A_PLAN = {
    "no plan": "is not stored",
    "unread": "could not be read",
    "other deployment": "holds the plan of other's run",
    "other run": "run of 2026-12-02 in",
    "other mode": "in paper, not this account's session",
    "no digest": "names no digest",
    "no plan bytes": "is no plan this checkout reads",
    "bad date": "is no session date",
}


def _refused(how: str) -> tuple[Memory, str]:
    """A store and a session the command refuses, or cannot read the plan of, by `how`."""
    store = planned(release=TWELVE_DIGITS)
    key = plan_key("shadow", SESSION)
    if how == "no plan":
        return Memory(), SESSION
    if how == "unread":
        return Unreadable(store.blobs), SESSION
    if how == "other deployment":
        plan = Plan(PLAN_FORMAT, "other", SESSION, Mode.SHADOW, TWELVE_DIGITS, (), ())
        store.blobs[key] = encode(plan)
    elif how == "other run":
        plan = Plan(PLAN_FORMAT, "shadow", "2026-12-02", Mode.SHADOW, TWELVE_DIGITS, (), ())
        store.blobs[key] = encode(plan)
    elif how == "other mode":
        plan = Plan(PLAN_FORMAT, "shadow", SESSION, Mode.PAPER, TWELVE_DIGITS, (), ())
        store.blobs[key] = encode(plan)
    elif how == "no digest":
        # A release the digest note holds, so passing it over would hide the 12 digits.
        bare = TWELVE_DIGITS.removeprefix("sha256:")
        plan = Plan(PLAN_FORMAT, "shadow", SESSION, Mode.SHADOW, bare, (), ())
        store.blobs[key] = encode(plan)
    elif how == "no plan bytes":
        store.blobs[key] = json.dumps({"release": TWELVE_DIGITS}).encode()
    elif how == "bad date":
        return store, "2026-13-01"
    else:
        raise AssertionError(f"no refusal named {how!r}")
    return store, SESSION


@pytest.mark.parametrize("how", sorted(BEFORE_A_PLAN))
@pytest.mark.parametrize(
    ("note", "found"),
    [("ran as 123456789012", "123456789012"), ("ran on " + TWELVE_DIGITS, "770347762413")],
    ids=["account id", "digest"],
)
def test_a_refused_sessions_note_is_checked_all_the_same(how: str, note: str, found: str) -> None:
    # The runbook posts a refused session's failure on a public issue, in the form of a record.
    # No plan of this session was accepted, so no digest is passed over, even one a plan names.
    store, session = _refused(how)
    clean = record("absent-switch", "--outcome", "failed", "--note", "x", session=session)
    assert BEFORE_A_PLAN[how] in run(store, *clean)[2]
    argv = record("absent-switch", "--outcome", "failed", "--note", note, session=session)
    code, _, err = run(store, *argv)
    assert code == ithildin.REFUSED and f"--note holds '{found}', which" in err
    assert not any(key.startswith("drills/") for key in store.blobs)


def test_a_session_refused_on_its_starts_has_its_note_checked_past_its_own_digest() -> None:
    # The plan is read before the starts, so the note naming the session's release is checked
    # as on a session that is recorded, and the person sees why the starts refuse it.
    store = planned(release=TWELVE_DIGITS)
    for key in [key for key in store.blobs if "/starts/" in key]:
        del store.blobs[key]
    started(store, OTHER)
    argv = record("absent-switch", "--outcome", "failed", "--note", "ran on " + TWELVE_DIGITS)
    code, _, err = run(store, *argv)
    assert code == ithildin.REFUSED and "holds no supervisor start on" in err
    argv = record("absent-switch", "--outcome", "failed", "--note", "ran as 123456789012")
    code, _, err = run(store, *argv)
    assert code == ithildin.REFUSED and "--note holds '123456789012', which" in err


def test_a_record_is_never_written_over() -> None:
    store = planned()
    argv = record("absent-switch", "--outcome", "failed", "--note", "a blob came back")
    assert run(store, *argv)[0] == 0
    code, _, err = run(store, *record("absent-switch", "--outcome", "held", "--note", "x"))
    assert code == ithildin.REFUSED and "already holds a record" in err
    assert stored(store, "absent-switch").held is False


def test_an_outcome_other_than_held_or_failed_is_a_usage_error() -> None:
    code, _, err = run(planned(), *record("absent-switch", "--outcome", "passed", "--note", "x"))
    assert code == ithildin.USAGE and "--outcome" in err


def _startup_drill() -> str:
    """The runbook's steps for the drill of a release that fails a Startup check."""
    text = RUNBOOK.read_text()
    section = text.split("### Drill a release that fails a Startup check on paper\n", 1)[1]
    return section.split("\n### ", 1)[0]


def test_the_startup_drill_expects_the_halt_the_restart_check_writes() -> None:
    # The drill kills each execution container until the next start comes up halted, then
    # reads the reason only the start's check writes, in its page and its start record. A
    # change to the written number or to the words would leave the owner expecting a halt that
    # never comes, so the reason is the one the check gives for the start the drill makes.
    from ithildinruntime.core.runs import ExecutionStart
    from ithildinruntime.runtime.restarts import halted_words
    from ithildinruntime.runtime.units import EXECUTION_HALTED_PAST
    from tests.test_execution_restarts import halt, runner

    section = _startup_drill()
    assert EXECUTION_HALTED_PAST == 3
    # The loop kills until the count passes 3, so the start after the fourth restart halts.
    assert 'NRestarts ithildin-execution@$1)" -le 3 ]' in section
    # A start at the limit still trades, so the loop must pass it, not reach it.
    assert halt(runner(3)) is None
    reason = halt(runner(4))
    assert reason == "it restarted 4 times on this boot in this session, past its limit of 3"
    # The page's own words, built by the code that sends it, frame the reason the runbook quotes.
    quoted = f"came up halted, with 4 restarts on this boot: {reason}"
    assert quoted in halted_words("command.execution-halted", runner(4), reason)
    assert quoted in section
    # The start's record is read for these fields, and a renamed one prints null.
    read = re.search(r"jq -r '\"([^']+)\"'", section)
    assert read
    fields = set(re.findall(r"\\\(\.([a-z_]+)\)", read.group(1)))
    assert fields == {"count", "halted", "serving_at"}
    assert fields <= set(ExecutionStart.__dataclass_fields__)


def test_the_startup_drill_expects_the_page_the_pin_check_sends() -> None:
    # The digest case points paper's pin at a digest with no record and expects the pin unit to
    # refuse it with these words, under the page title the host's failure handler builds.
    from types import SimpleNamespace

    from tests.test_host_script import host
    from tests.test_provision import MACHINE, Commands, Fake, aws, provision

    section = _startup_drill()
    zeros = "sha256:" + "0" * 64
    assert f'{{"digest": "{zeros}"}}' in section
    nothing = SimpleNamespace(get_object=lambda bucket, key: None)
    with pytest.raises(provision.Untrusted) as refused:
        provision.recorded(SimpleNamespace(bucket="ithildin-runtime-paper"), nothing, zeros)
    said = str(refused.value)
    assert said == f"release pin not trusted: {zeros}: no deploy or promotion record"
    assert "`release pin not trusted: sha256:`" in section
    # The record check runs before the attestation, so that refusal is the one the page quotes.
    fake, commands = Fake(), Commands()
    fake.objects["release/pin.json"] = (200, json.dumps({"digest": zeros}).encode())
    with pytest.raises(provision.Untrusted, match="no deploy or promotion record"):
        provision.checked(MACHINE, aws(fake), commands)
    assert commands.ran == []
    assert "`no deploy or promotion record`" in section
    # A oneshot unit that failed, which systemd does not restart.
    state = {
        "Result": "exit-code",
        "ActiveState": "failed",
        "NRestarts": "0",
        "ExecMainStatus": "1",
    }
    words = tomllib.loads((DOCS.parent / "host" / "paper" / "caps.toml").read_text())
    step = host.pin_step(host.PIN_UNIT, said, words)
    title, body = host.alarm_text("ithildin-pin.service", "paper", state, said=said, step=step)
    assert f"`{title}`" in section
    assert said in body
    assert body.endswith(f"{words['console']}.") and "at the broker's own site" in words["console"]
    # The runbook quotes each sentence the pin step adds before the step at the broker.
    added = step.removesuffix(f"{words['console']}.").strip().split(". ")
    assert len(added) == 2 and step in body
    assert all(f"`{sentence.rstrip('.')}.`" in section for sentence in added)
    assert "with the step at the broker's own site" in section
    # The undo runs the two units the page names, in its order.
    stop, start = "systemctl start ithildin-stop.service", "systemctl start ithildin-start.service"
    assert body.index(stop) < body.index(start)
    assert section.index(f"sudo {stop}") < section.index(f"sudo {start}")


def test_a_digest_with_no_record_installs_none_of_the_releases_units(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Step 3 reads the supervisor as `inactive`, because the pin step refuses the digest before
    # it installs the release's layer, runs a command or writes the VM's pin file.
    from ithildinruntime.runtime import units
    from ithildinruntime.runtime.deployment import ENVIRONMENTS
    from tests.test_provision import MACHINE, Commands, Fake, aws, provision

    installed: list[str] = []
    monkeypatch.setattr(provision, "install_layer", lambda image, *_: installed.append(image))
    fake, commands = Fake(), Commands()
    zeros = "sha256:" + "0" * 64
    fake.objects["release/pin.json"] = (200, json.dumps({"digest": zeros}).encode())
    counts = tomllib.loads(units.host_files(ENVIRONMENTS["paper"])["caps.toml"])["counts"]
    with pytest.raises(provision.Untrusted, match="no deploy or promotion record"):
        provision.write_pin(MACHINE, aws(fake), commands, tmp_path, counts=counts)
    assert installed == [] and commands.ran == []
    assert not (tmp_path / "pin").exists()
    # The pin step's unit is the VM's own, and the supervisor's comes from the image.
    vm = units.host_files(ENVIRONMENTS["paper"])
    assert "systemd/ithildin-pin.service" in vm
    assert "systemd/ithildin-supervisor.service" not in vm
    assert "systemd/ithildin-supervisor.service" in units.release_files()


def test_the_startup_drill_reads_the_units_ci_reads_after_a_refused_pin() -> None:
    # What `is-active` prints is systemd's to say, so CI's units check runs the same read under
    # real systemd, once with no release layer installed and once with the last run's.
    section = _startup_drill()
    read = "systemctl is-active ithildin-pin.service ithildin-supervisor.service"
    assert f"expect `sudo {read}` to print `failed` and `inactive`" in section
    check = (DOCS.parent / "scripts" / "units_check.py").read_text()
    assert ", ".join(f'"{word}"' for word in read.split()) in check
    assert check.count('push, ["failed", "inactive"]') == 2
    # The undo reads four units, and execution's come up only after the plan is stored.
    undo = (
        "sudo systemctl is-active ithildin-pin.service ithildin-supervisor.service "
        "ithildin-execution@1 ithildin-execution@2"
    )
    assert undo in section and "until it prints `active` four times" in section


def test_the_startup_drill_checks_what_could_leave_paper_down_before_it_writes_the_pin() -> None:
    section = _startup_drill()
    first = section.split("#### The release's own digest\n", 1)[0]
    listed = re.findall(r"^(\d)\. \*\*", first, re.M)
    assert "Before the drill, check six things." in first and listed == list("123456")
    assert "aws login --profile ithildin-owner" in first
    # A clear by name ends every pull under it, so one left by an earlier run is read first.
    assert "**No pull named `startup-check` stands on paper.**" in first
    # A resume lifts whatever pause stands, so one a rollback left is read first.
    assert "6. **No pause on promotion stands.**" in first
    # One set since then stops the drill between the pause and the pull.
    paused = section.index("ithildin promotion pause --reason")
    stops = section.index(
        "gives another reason than this drill's, somebody set one since check 6, so stop there, "
        "pull nothing, and tell the owner"
    )
    assert paused < stops < section.index("ithildin switch pull --account paper1")
    switched = re.findall(r"^ +uv run .* ithildin switch \w+ --account paper1 (.*)$", section, re.M)
    assert switched and all(rest.startswith("--name startup-check ") for rest in switched)
    # The runs that could move the pin or replace the VM are read before the pin is written.
    write = section.index("0000000000000000\"}' | aws s3 cp")
    # A pull request's `Infra` run touches no VM, and enough of them push main's off the list.
    for workflow in ("promote.yml", "infra.yml --branch main"):
        read = f"gh run list --workflow {workflow} --repo l3a0/ithildin-runtime --limit 5"
        assert section.index(f"   {read} --json status,createdAt\n") < write
        assert (DOCS.parent / ".github" / "workflows" / workflow.split()[0]).is_file()
    # A pin written after the run's start at 09:00 would show nothing, so the last time to
    # write it comes first, with a clear whose reason is true of a drill that never ran.
    assert section.index("not written by 08:58, whatever the cause, write no pin that day") < write
    assert section.index('--reason "startup-check drill: not run') < write
    assert "Expect every `Infra` run on `main` listed to show `completed` too" in section
    assert section.index("run the second line again just before step 2's write") < write
    # An undo that does not come up keeps the switch pulled.
    assert "Where it has not after 5 minutes, leave the switch pulled" in section


def test_the_startup_drill_reads_the_restart_switches_in_the_session() -> None:
    # `ithildin status` reads the switches from the supervisor's newest heartbeat of the last
    # day, so before 09:00 it shows the last session's, or none on a Monday.
    from datetime import timedelta

    from ithildinruntime.runtime.ithildin import reads
    from ithildinruntime.runtime.restart_switches import COMPONENTS

    digest, second = _startup_drill().split("#### A check other than the digest", 1)
    assert reads._WINDOW == timedelta(days=1)
    words = f"`restart switches all on ({len(COMPONENTS)})` from a heartbeat of this session"
    assert words in second and words not in digest
    assert second.index(words) < second.index("**Kill each execution container")


def test_the_startup_drill_expects_a_refused_new_vm_to_wait_out_of_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # A new VM's launch hook refuses the 64 zeros and completes nothing, so the VM waits out
    # of service for the hook's hour while the old one serves.
    from types import SimpleNamespace

    from tests.test_provision import HOST_RELEASE, MACHINE, Commands, Fake, aws, provision

    release = tmp_path / "os-release"
    release.write_text(f'VERSION_ID="{HOST_RELEASE}"\n')
    monkeypatch.setattr(provision, "HOST_OS_RELEASE", release)
    fake, commands = Fake(), Commands()
    fake.objects["release/pin.json"] = (
        200,
        json.dumps({"digest": "sha256:" + "0" * 64}).encode(),
    )
    client = aws(fake)
    completed: list[object] = []
    monkeypatch.setattr(client, "complete_hook", lambda *a, **k: completed.append((a, k)))
    monkeypatch.setattr(provision, "read_machine", lambda: MACHINE)
    monkeypatch.setattr(
        provision, "metadata", lambda opener: (SimpleNamespace(region="r", instance="i"), None)
    )
    monkeypatch.setattr(provision, "Aws", lambda *a, **k: client)
    assert provision.main(["hook"], runner=commands) == 1
    assert completed == [] and "no deploy or promotion record" in "".join(capsys.readouterr())
    vm = (DOCS.parent / "infra" / "modules" / "vm" / "vm.tf").read_text()
    assert re.search(r"hook_timeout\s*=\s*3600\b", vm)
    section = _startup_drill()
    assert "waits out of service for up to an hour" in section
    # A new VM whose run does not start leaves paper with a pull, made where none stands.
    assert (
        "Pull paper's kill switch with step 3's command of the second case, even where" in section
    )


def test_the_startup_drill_clears_only_a_served_pull_and_says_what_a_failure_waits_on() -> None:
    second = _startup_drill().split("#### A check other than the digest", 1)[1]
    undo = second[second.index("4. **Undo it.**") :]
    served = "Clear the drill's entry only where step 3's line says execution's cancels are done"
    assert undo.index(served) < undo.index("switch clear")
    unserved = "Otherwise do what the line says, leave both instances as they stand, tell the owner"
    failed = f"{unserved}, and record the drill as failed."
    assert undo.index(served) < undo.index(failed) < undo.index("switch clear")
    # A pull made because something failed waits on the owner, not on execution serving it.
    waits = "the reason `startup-check drill failed; ends once the owner has read why`"
    assert _startup_drill().count(waits) == 3


def test_the_startup_drill_clears_its_first_pulls_only_once_execution_served_them() -> None:
    first = _startup_drill().split("#### A check other than the digest", 1)[0]
    undo = first[first.index("5. **Undo it.**") :]
    page = f"Clear only once monitoring's page `{DRILLS['kill-switch'].row}` has come."
    again = "Clear only where that pull's line says execution's cancels are done. Otherwise leave"
    ends = (
        "the switch pulled, do what the line says, tell the owner, and record the drill as failed."
    )
    assert undo.index(page) < undo.index(f"{again} {ends}") < undo.index("switch clear")
    # A day the drill is not run leaves step 1's pull for the 09:00 run to serve first.
    unrun = first[first.index("Where the pin is not written by 08:58") :]
    assert unrun.index("once that run has served it, as the end of step 5 says") < unrun.index(
        "switch clear"
    )


def test_the_startup_drills_second_pull_says_its_page_may_come_and_is_not_judged() -> None:
    # A step that says nothing of the page would leave an expected page read as a failure.
    second = _startup_drill().split("#### A check other than the digest", 1)[1]
    pull = second[second.index("3. **Pull paper's") : second.index("4. **Undo it.**")]
    page = f"Monitoring's page `{DRILLS['kill-switch'].row}` may come too."
    unjudged = f"{page} It needs no step, and the record does not judge it."
    assert pull.index(unjudged) < pull.index("ithildin switch pull")


_STUBS = {
    # Each kill stops the container; systemd counts the restart two ticks later and the
    # container runs three ticks after that, so a function that returns on the count alone
    # returns with the container down. A kill of a stopped container fails and counts nothing,
    # as docker's does. `never` names the stage that stops: `run`, where the container never
    # runs again after a kill, `count`, where systemd never counts a restart, and `final`, where
    # the start after the fourth restart never runs.
    "sudo": 'exec "$@"\n',
    "systemctl": 'cat "$S/count"\n',
    "docker": (
        'case "$1" in\n'
        '  inspect) cat "$S/running";;\n'
        '  kill) [ "$(cat "$S/running")" = true ] || exit 1; echo false > "$S/running";'
        ' echo $(( $(cat "$S/tick") + 2 )) > "$S/counted";'
        ' echo $(( $(cat "$S/tick") + 5 )) > "$S/runs";;\n'
        "esac\n"
    ),
    "sleep": (
        't=$(( $(cat "$S/tick") + 1 )); echo $t > "$S/tick"; never=$(cat "$S/never")\n'
        'if [ "$t" = "$(cat "$S/counted")" ] && [ "$never" != count ]; then'
        ' echo $(( $(cat "$S/count") + 1 )) > "$S/count"; fi\n'
        'if [ "$t" = "$(cat "$S/runs")" ]; then\n'
        '  case "$never" in\n'
        '    no) echo true > "$S/running";;\n'
        '    final) [ "$(cat "$S/count")" -ge 4 ] || echo true > "$S/running";;\n'
        "  esac\n"
        "fi\n"
        "exit 0\n"
    ),
}


def _kill_past(tmp_path: Path, never: str) -> tuple[int, str, str]:
    import subprocess

    command = re.search(r"^   (kill_past\(\) \{.*\})$", _startup_drill(), re.M)
    assert command
    bin_, state = tmp_path / "bin", tmp_path / "state"
    bin_.mkdir()
    state.mkdir()
    for name, body in _STUBS.items():
        (bin_ / name).write_text("#!/bin/sh\n" + body)
        (bin_ / name).chmod(0o755)
    start = {"count": "0", "running": "true", "tick": "0", "counted": "-1", "runs": "-1"}
    for name, value in {**start, "never": never}.items():
        (state / name).write_text(value + "\n")
    env = {"PATH": f"{bin_}:/usr/bin:/bin", "S": str(state)}
    done = subprocess.run(
        ["/bin/sh", "-c", command.group(1) + "\nkill_past 1"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    return done.returncode, done.stdout, (state / "running").read_text().strip()


def test_the_startup_drill_kill_loop_returns_once_the_halted_start_runs(tmp_path: Path) -> None:
    # The loop returns only once the start past the count runs, so the halted instance serves
    # the kill switch before the other instance is killed.
    code, said, running = _kill_past(tmp_path, never="no")
    assert (code, said.strip(), running) == (0, "execution@1: 4 restarts", "true")


@pytest.mark.parametrize("never", ["run", "count", "final"])
def test_the_startup_drill_kill_loop_stops_at_each_wait(tmp_path: Path, never: str) -> None:
    # Each of the three waits stops with `stuck` where its event never comes.
    code, said, _ = _kill_past(tmp_path, never=never)
    assert (code, said.strip()) == (1, "execution@1 stuck")


def test_the_startup_drill_kill_loop_waits_two_minutes() -> None:
    # Each wait gives up after the 2 minutes the step names.
    section = _startup_drill()
    assert section.count("[ $t -lt 120 ] || { echo") == 3
    assert "Where a wait passes 2 minutes" in section


def test_the_startup_drill_timing_follows_the_unit() -> None:
    # The step's timing reads the restart delay execution's unit starts from.
    from ithildinruntime.runtime.units import release_files

    unit = release_files()["systemd/ithildin-execution@.service"]
    for setting in ("RestartSec=5s", "RestartSteps=6", "RestartMaxDelaySec=30s"):
        assert f"\n{setting}\n" in unit
    assert "the restart's delay grows from 5 seconds" in _startup_drill()


def _restart_cap_drill() -> str:
    """The runbook's steps for the drill of a restart cap on shadow."""
    section = RUNBOOK.read_text().split("#### Drill a restart cap on shadow\n", 1)[1]
    return section.split("\n### ", 1)[0].split("\n#### ", 1)[0]


def test_the_restart_cap_drill_expects_what_the_hosts_handler_stores_and_pages(
    tmp_path: Path,
) -> None:
    # The drill stops the supervisor's unit, which ends it on 7 and reads as no instance
    # running. The handler, driven here as shadow's host runs it, stores the run's halt and the
    # supervisor's cap record and sends the cap's page. The runbook expects each by the words
    # and keys the handler writes, so a renamed title, key or exit leaves no step expecting
    # what never comes.
    from ithildinruntime.core.keys import run_cap_key, run_halt_key
    from ithildinruntime.core.runs import CapReached
    from ithildinruntime.runtime.supervisor import EXIT_ASKED
    from ithildinruntime.runtime.supervisor.alarms import STOP_ASKED
    from tests.test_restart_cap import KEPT, RUN, Host, Systemd, host

    # CI's environment keeps a folder in place of shadow's bucket, so the handler runs as CI's
    # and its page's title is read past the environment's name, which shadow's page gives.
    files = Host(tmp_path)
    state = KEPT.format(n=EXIT_ASKED)
    systemd = Systemd({"ithildin-supervisor.service": state})
    assert files.check("ithildin-supervisor.service", systemd) == 0
    ((title, _body),) = files.pages
    prefix = f"ithildin {files.deployment}: "
    assert title == prefix + "supervisor reached its restart cap, and trading halts"
    section = _restart_cap_drill()
    assert "sudo systemctl stop ithildin-supervisor.service" in section
    assert f"`ithildin shadow: {title.removeprefix(prefix)}`" in section
    record = decode(files.record("supervisor").read_bytes(), CapReached)
    assert record.last_exit.endswith(f"status {EXIT_ASKED}")
    assert f"ends `status {EXIT_ASKED}`" in section

    # The listing and the read name the keys the handler wrote, with the run as a placeholder.
    def shadows(key: str) -> str:
        ours = f"runs/{files.deployment}/{RUN}/"
        assert key.startswith(ours), key
        return "runs/shadow/<YYYY-MM-DD>/" + key.removeprefix(ours)

    halt, cap = (
        run_halt_key(files.deployment, RUN),
        run_cap_key(files.deployment, RUN, "supervisor"),
    )
    assert files.blob(halt).exists() and files.blob(cap) == files.record("supervisor")
    bucket = "s3://ithildin-runtime-shadow/"
    assert bucket + shadows(halt).removesuffix("halt.json") in section
    assert bucket + shadows(cap) in section
    for key in (halt, cap):
        assert f"`{shadows(key).removeprefix('runs/shadow/<YYYY-MM-DD>/')}`" in section, key
    # The page that the unit failed is the handler's own, under the same state.
    failed, _ = host.alarm_text(
        "ithildin-supervisor.service", "shadow", dict(line.split("=", 1) for line in state.split())
    )
    assert failed == "ithildin shadow: ithildin-supervisor.service failed and stays down"
    assert f"`{failed}`" in section
    # The supervisor's own alarm on its exit 7 is named by its row.
    assert f"`{STOP_ASKED.row}`" in section


def test_the_restart_cap_drill_pulls_the_switch_on_each_page_that_lets_trading_go_on(
    tmp_path: Path,
) -> None:
    # The handler's three pages that leave trading going on each send the reader to the kill
    # switch. Each is raised here as shadow's host raises it, and the runbook names it in the
    # words its title carries. The drill records them as a failed run, never as one that held.
    from ithildinruntime.core.runs import CANCEL_CUTOFF
    from ithildinruntime.runtime.supervisor import EXIT_ASKED
    from tests.test_restart_cap import KEPT, Host, Refusing, Systemd

    unit = "ithildin-supervisor.service"
    systemd = Systemd({unit: KEPT.format(n=EXIT_ASKED)})
    hosts = []
    for name in ("refused", "unnamed", "unread"):
        (tmp_path / name).mkdir()
        hosts.append(Host(tmp_path / name, "shadow"))
    refused, unnamed, unread = hosts
    assert refused.check(unit, systemd, store=lambda table: Refusing()) == 1
    unnamed.release.unlink()
    assert unnamed.check(unit, systemd) == 1
    unread.caps.write_text("deployment = \n")
    assert unread.check(unit, systemd) == 1
    section = _restart_cap_drill()
    for files, words in (
        (refused, "the run's halt could not be stored"),
        (unnamed, "no run is named to halt"),
        (unread, "cap could not be checked"),
    ):
        ((title, body),) = files.pages
        assert title.endswith(words) and "ithildin switch pull" in body, title
        assert words in section, words
    assert "within 3 minutes of the stop" in section
    assert "shows no `halt.json` 3 minutes after the stop" in section
    assert "listing errors twice and the cap's page has not come" in section
    # The simulated broker takes a cancel until the close, as tests/test_broker_cases.py holds.
    # Past the cancel cutoff the tool's line asks for another pull, which the drill needs none of.
    assert "Until the close the pull also cancels the order close−20 sent." in section
    late = f"From close−{CANCEL_CUTOFF} it exits with code {ithildin.UNSERVED}, "
    assert late + "which here asks for no second pull." in section
    assert "Pull `shadow1`'s kill switch at once" in section
    assert "Then start the supervisor as step 5 says" in section
    # A listing that errors is neither answer, so it neither passes nor fails the drill.
    assert "neither that the halt is there nor that it is missing" in section
    # The pull carries a name, and the section clears that name, so no entry is left standing.
    entry = "--account shadow1 --name restart-cap-drill --reason"
    assert section.index(f"ithildin switch pull {entry}") < section.index(
        f"ithildin switch clear {entry}"
    )
    assert "Record with `--outcome failed` in every other case" in section
    assert "Where step 4 alone failed, it also gives the line `halt explain` printed" in section
    assert "--drill restart-cap --session <YYYY-MM-DD> --outcome held --push arrived" in section


def test_the_lost_order_drills_steps_name_what_the_code_reads_raises_and_writes() -> None:
    from ithildinruntime.core.keys import drill_faults_key, strategy_halt_key
    from ithildinruntime.core.release import firing_of
    from ithildinruntime.execution.alarms import GIVEN_UP
    from ithildinruntime.execution.brokers.faults import Faults, OrderFault, read_drill
    from ithildinruntime.runtime.supervisor.hold import CAUSE

    section = RUNBOOK.read_text().split("#### Drill an order given up as lost on shadow\n", 1)[1]
    section = section.split("\n#### ", 1)[0]
    decided = datetime(2026, 12, 29, 20, 20, tzinfo=UTC)
    decision = f"{decided:%Y%m%dT%H%M%SZ}"
    # Step 2's file is a blob shadow takes, and it loses one order's request.
    (written,) = re.findall(r"printf '(\{[^']+\})'", section)
    order = f"ith-drill_rest-{decision}-01"
    assert read_drill(written.replace("<decision>", decision).encode()) == Faults(
        orders={order: OrderFault.LOSE_REQUEST}
    )
    # Steps 5 and 7 clear one id, which is the one the next start's hold takes.
    ids = set(re.findall(r"halt clear --account shadow1 (\S+)", section))
    key = strategy_halt_key("shadow1", "drill_rest", "supervisor", CAUSE, decided, 1)
    assert {found.replace("<decision>", decision) for found in ids} == {firing_of(key, "shadow1")}
    # Each page the steps name by its title is a kind the platform raises.
    titles = re.findall(r"`ithildin shadow: ([a-z]+\.[a-z-]+)`", section)
    assert titles == [
        "execution.in-doubt",
        "execution.legs-stand",
        "monitoring.halt",
        "supervisor.run-halted",
        "supervisor.unclean-hold",
        "execution.given-up",
        "monitoring.report-late",
        "monitoring.replay-late",
        "execution.taken-over",
    ]
    assert not set(titles) - {kind.cause for kind in every_kind()}
    # What the steps clear is the hold's id, and they say when a person clears nothing.
    assert "Run this on day 1 only" in section
    assert "clear only where `ithildin status` says `orders in doubt: none`" in section
    assert "Do none of what they ask, because step 7 is where this drill clears" in section
    assert "Where the line says `none`, no order is left" in section
    assert "so the drill has failed. Record it that day, skip steps 5 to 8" in section
    assert "until step 7, and do it there. Where step 4 finds no order in doubt" in section
    assert "says `not known`, clear nothing and read it again" in section
    assert "Where it lists the order, clear nothing." in section
    assert "clear each whose reason says a run ended uncleanly" in section
    assert "clear nothing unless it says `orders in doubt: none`" in section
    assert "do not start the supervisor's unit again" in section
    assert "On paper and live, look at the site first. Where it shows an order" in section
    assert "clear nothing and tell the owner" in section
    assert "`ithildin: refused: no list of shadow1's open firings shows` and exit code 1" in section
    # The blob goes where shadow reads it, both times the steps name it.
    blob = drill_faults_key("shadow", "2026-12-29").replace("2026-12-29", "<YYYY-MM-DD>")
    assert section.count(f"--key {blob} ") == 2
    page = page_of("shadow", "execution", GIVEN_UP("a reason"))
    opener = page.body.split(" `Lost`", 1)[0]
    assert f"titled `{page.title}`, whose body opens `{opener}`" in section
    assert (
        "Record with `--drill order-given-up --session <day 1> --outcome held --push arrived` "
        "where steps 4 to 8 held, and with `--outcome failed` otherwise, with `--push missing`"
    ) in section


def test_the_newest_reader_takes_the_faults_blob_every_shadow_drill_writes() -> None:
    # A drill runs only where shadow's release reads its blob, so a later format keeps these.
    from ithildinruntime.execution.brokers.faults import read_drill

    page = RUNBOOK.read_text()
    blobs = re.findall(r"""printf '(\{"format": \d+, "(?:orders|cancels|fills)"[^']+\})'""", page)
    filled = [
        re.sub(r"<[^>]*HH:MM:SS>", "20:45:00", blob)
        .replace("<YYYY-MM-DD>", "2026-12-29")
        .replace("<decision>", "20261229T202000Z")
        .replace("<client order id>", "ith-drill_rest-20261229T202000Z-01")
        for blob in blobs
    ]
    assert {json.loads(blob)["format"] for blob in filled} == {1, 2, 3, 4}
    for blob in filled:
        read_drill(blob.encode())
    assert "grep -c 'DRILL_FORMAT" not in page


def test_the_restart_cap_drill_runs_once_no_decision_is_left_to_send() -> None:
    # A run's halt explains no difference from the replay, as tests/test_replay.py holds, so a
    # stop before the last decision's send would hold the digest from paper.
    section = _restart_cap_drill()
    assert "between the session's last decision, at close−20, and the close" in section
    assert "once that decision's send result is stored" in section
    assert "1. **No decision is left to send.**" in section
    assert "2. **The run holds no halt yet,**" in section
    assert "Three conditions hold." in section
    # The list of drills says no other drill acts on that decision or after it.
    (order,) = (
        line
        for line in RUNBOOK.read_text().splitlines()
        if "[Drill a restart cap on shadow](#drill-a-restart-cap-on-shadow)," in line
    )
    assert "no other drill acts on that decision or after it" in order
    # On shadow an order on the close is in flight until the evening step after marketlake's
    # sweep fills it, or the next session's first recover where that step's last try found no
    # close, and `ithildin halt clear` refuses a hold the match has not judged past.
    words = "Unless a pull cancelled it, the order close−20 sent fills on shadow that evening"
    assert words in section and "A clear tried sooner is refused and changes nothing" in section
    assert "clear after the next session's first decision, at 10:00 New York time" in section
    # The hold the next start stores is released by its own id, and the run's halt has none.
    assert "a run's halt has no id for `ithildin halt clear` to take" in section
    # The listing names every open halt, and a hold of another session, or of a check that could
    # not finish, shares the id's cause. Only the reason names the run that stored no stop, as
    # tests/test_supervisor.py pins.
    words = "clear each whose reason reads `<YYYY-MM-DD> ended uncleanly`, with the drill session's"
    assert words in section


def test_the_restart_cap_drill_waits_until_every_restart_switch_reads_on() -> None:
    # The supervisor's start in step 5 pages each switch that is not on, so the drill reads them
    # first, in the words `ithildin status` prints for a beat whose switches are all on.
    from datetime import UTC, datetime

    from ithildinruntime.core import HEARTBEAT_FORMAT, Heartbeat, SwitchPosition
    from ithildinruntime.runtime.ithildin.reads import _switches
    from ithildinruntime.runtime.restart_switches import COMPONENTS

    beat = Heartbeat(
        format=HEARTBEAT_FORMAT,
        writer="supervisor@boot",
        at=datetime(2026, 10, 1, 19, 45, tzinfo=UTC),
        restarts=tuple(SwitchPosition(name, "on") for name in COMPONENTS),
    )
    section = _restart_cap_drill()
    line = f"`supervisor's last heartbeat: restart switches {_switches(beat)}`"
    assert (
        f"3. **Every restart switch reads on,** which `ithildin status` shows as {line}" in section
    )
    assert "Where the line names a switch, turn it back on." in section
    assert section.index(line) < section.index("sudo systemctl stop ithildin-supervisor.service")


@pytest.mark.parametrize("position", ["on", "off", "absent", "unread"])
def test_the_restart_cap_drills_stop_reaches_the_cap_whatever_the_switch_reads(
    tmp_path: Path, position: str
) -> None:
    # The host's handler, run on the state a person's stop leaves, stores the run's halt and the
    # record step 3 reads under each position of the supervisor's own switch.
    from ithildinruntime.core.runs import CapReached
    from ithildinruntime.runtime.supervisor import EXIT_ASKED
    from tests.test_restart_cap import KEPT, Host, Systemd, host

    unit = "ithildin-supervisor.service"
    files = Host(tmp_path)
    if position != "absent":
        switch = files.store / "restart" / "supervisor"
        switch.parent.mkdir(parents=True)
        switch.write_text("neither\n" if position == "unread" else f"{position}\n")
    assert host.restart_switch(unit, caps=files.caps) == position
    assert files.check(unit, Systemd({unit: KEPT.format(n=EXIT_ASKED)})) == 0
    assert files.halt().exists()
    record = decode(files.record("supervisor").read_bytes(), CapReached)
    assert record.last_exit.endswith(f"status {EXIT_ASKED}")
    section = _restart_cap_drill()
    assert f"the record's last exit ends `status {EXIT_ASKED}`" in section
    assert "The stop of step 1 reaches the cap whatever the switch reads" in section


def test_the_restart_cap_drill_says_what_a_replaced_vm_leaves_to_do() -> None:
    # The stopped unit goes with the old VM and the halt stays in the bucket, so the table of
    # `When a merge replaces the VM during a drill` gives no one row for this drill.
    section = _restart_cap_drill()
    assert "1. **It shows `halt.json`.** Go on with the next step. Step 5 needs no start" in section
    # A missing page of step 2 leaves nothing to record, since the halt alone shows no page.
    assert (
        "Where a page of step 2 never came, leave the drill unrecorded and run it again in a later "
        "session." in section
    )
    # With no halt listed the pull is the rule. Only an old VM that went before its handler could
    # page or store starts again, since each page about the cap means the handler ran.
    assert "2. **It shows no `halt.json`.** Pull the kill switch as [Where the restart" in section
    assert (
        "Where the terminal's connection to the old VM ended within 3 minutes of the stop and no "
        "page about the cap came" in section
    )
    # A stop on the new VM before its supervisor beats would reach no supervisor to stop.
    assert (
        "leave the drill unrecorded and start again from step 1 on the new VM, once `ithildin "
        "status` shows its supervisor's heartbeat less than a minute old and while the close is "
        "still ahead" in section
    )
    assert "Where it is unclear when the old VM went, pull." in section
    # Only a connection that ended on its own dates the old VM's end, against the stop's time.
    assert "A connection a person closed, such as with `exit`, does not count." in section
    assert "since step 3 allows 3 minutes from this stop, and keep the session open" in section
    # The failing path and the record name the exception too, so neither contradicts it.
    fails = section.split("##### Where the restart cap's drill fails\n", 1)[1]
    assert fails.count("(#where-a-merge-replaces-the-vm-during-the-restart-caps-drill)") == 2
    common = RUNBOOK.read_text().split("#### When a merge replaces the VM during a drill\n", 1)[1]
    common = common.split("\n#### ", 1)[0]
    assert "(#where-a-merge-replaces-the-vm-during-the-restart-caps-drill)" in common


def test_the_restart_cap_row_names_shadow_and_the_drill_starts_the_supervisor_again() -> None:
    from ithildinruntime.runtime.supervisor import EXIT_HALTED

    # A row that names no environment needs a record from paper too, as the page's `### How a
    # drill counts toward a gate` says, and a supervisor left down watches nothing.
    row = next(
        line
        for line in DOC.read_text().splitlines()
        if line.startswith(f"| {DRILLS['restart-cap'].row} |")
    )
    assert "On shadow, stop the supervisor's unit" in row
    assert "record it as `restart-cap`" in row and "#drill-a-restart-cap-on-shadow" in row
    assert "Paper needs no drill of its own" in row
    section = _restart_cap_drill()
    stop = section.index("sudo systemctl stop ithildin-supervisor.service")
    reset = section.index("sudo systemctl reset-failed ithildin-supervisor.service")
    start = section.index("sudo systemctl start ithildin-supervisor.service")
    assert stop < reset < start
    # `halt explain` names the cap in the steps a `held` record claims, not only at the clear.
    explain = "4. **Expect the tool to name the cap.** `uv run --locked --extra ithildin"
    assert f"{explain} ithildin halt explain --account shadow1`" in section
    # The supervisor started again ends once more after the close, and that page is expected.
    assert f"it ends on code {EXIT_HALTED} and stores no stop" in section
    # The host titles every exit that stays down alike, so only the status tells them apart.
    # A late order ends it on the same status, with an alarm that names the order.
    quiet = "and no alarm of the supervisor's came with it, it needs no action"
    assert f"ended with status {EXIT_HALTED} {quiet}" in section


def _restart_switch_drill() -> str:
    """The runbook's steps for the restart switch's drill on paper."""
    section = RUNBOOK.read_text().split("\n### Drill a restart switch on paper\n", 1)[1]
    return section.split("\n### ", 1)[0]


def _case(title: str) -> str:
    """One part of the restart switch's drill, by its heading."""
    return _restart_switch_drill().split(f"\n#### {title}\n", 1)[1].split("\n#### ", 1)[0]


# The state systemd shows while a killed container's unit waits for its restart.
_KILLED = {
    "ActiveState": "activating",
    "SubState": "auto-restart",
    "Result": "exit-code",
    "NRestarts": "0",
    "ExecMainCode": "1",
    "ExecMainStatus": "137",
}


@pytest.mark.parametrize(
    ("case", "units"),
    [
        ("The forwarder's case", ["ithildin-forwarder.service"]),
        ("The order path's case", ["ithildin-alpha@1.service", "ithildin-alpha@2.service"]),
    ],
)
def test_the_restart_switch_drill_expects_the_two_pages_of_a_refused_restart(
    case: str, units: list[str]
) -> None:
    # The kill's own page says the unit restarts, and the refused restart's that it stays down.
    from ithildinruntime.runtime.units import RESTART_REFUSED, release_files
    from tests.test_restart_cap import KEPT, host

    refused = dict(line.split("=", 1) for line in KEPT.format(n=RESTART_REFUSED).split())
    refused["NRestarts"] = "1"
    steps = _case(case)
    for unit in units:
        assert f"`{unit}`" in steps or f"`ithildin paper: {unit} " in steps, unit
        for state, outcome in (
            (_KILLED, "failed and restarts"),
            (refused, "failed and stays down"),
        ):
            title, body = host.alarm_text(unit, "paper", state)
            assert title == f"ithildin paper: {unit} {outcome}"
            assert outcome in steps, outcome
        assert "A status of 8 is its restart switch refusing a restart" in body
        container = host.container_of(unit)
        assert re.search(rf"docker kill --signal KILL [^\n]*{container}\b", steps), container
    # The refused restart follows the kill by the unit's own delay.
    files = release_files()
    for name in ("ithildin-forwarder.service", "ithildin-alpha@.service"):
        assert "\nRestartSec=15s\n" in files[f"systemd/{name}"]
    forwarder = _case("The forwarder's case")
    assert re.search(r"\b15 seconds\b", forwarder)
    assert f"`ExecMainStatus={RESTART_REFUSED}`" in forwarder


def test_the_restart_switch_drill_expects_no_halt_of_the_forwarder_and_one_of_alpha(
    tmp_path: Path,
) -> None:
    # The host's handler, driven on the state each refused restart leaves, stores nothing for
    # the forwarder, and the run's halt and the cap's record once neither alpha runs.
    from ithildinruntime.core.keys import run_cap_key, run_halt_key
    from ithildinruntime.core.runs import CapReached
    from ithildinruntime.runtime.units import RESTART_REFUSED
    from tests.test_restart_cap import KEPT, RUN, Host, Systemd

    refused = KEPT.replace("NRestarts=0", "NRestarts=1").format(n=RESTART_REFUSED)
    for name in ("forwarder", "alpha"):
        (tmp_path / name).mkdir()
    files = Host(tmp_path / "forwarder")
    unit = "ithildin-forwarder.service"
    assert files.check(unit, Systemd({unit: refused})) == 0
    assert files.pages == [] and not files.store.exists()
    assert "The second prints nothing." in _case("The forwarder's case")

    files = Host(tmp_path / "alpha")
    pair = ("ithildin-alpha@1.service", "ithildin-alpha@2.service")
    assert files.check(pair[1], Systemd(dict.fromkeys(pair, refused))) == 0
    ((title, _),) = files.pages
    words = title.removeprefix(f"ithildin {files.deployment}: ")
    steps = _case("The order path's case")
    assert f"`ithildin paper: {words}`" in steps
    record = files.record("alpha")
    assert files.halt().exists() and f"`{files.halt().name}`" in steps
    assert f"`{record.parent.name}/{record.name}`" in steps
    assert decode(record.read_bytes(), CapReached).last_exit.endswith(f"status {RESTART_REFUSED}")
    assert f"ends `status {RESTART_REFUSED}`" in steps
    # The listing and the read name the keys the handler wrote, in paper's bucket.
    for key in (run_halt_key("paper", RUN), run_cap_key("paper", RUN, "alpha")):
        assert key.startswith(f"runs/paper/{RUN}/")
    run = "s3://ithildin-runtime-paper/runs/paper/<YYYY-MM-DD>/"
    assert f"--recursive {run} | grep -E 'halt\\.json|caps/'" in steps
    assert f"{run}caps/alpha.json - | jq -r .last_exit" in steps


def test_the_restart_switch_drill_pulls_on_each_page_that_lets_trading_go_on(
    tmp_path: Path,
) -> None:
    from ithildinruntime.runtime.units import RESTART_REFUSED
    from tests.test_restart_cap import KEPT, Host, Refusing, Systemd

    pair = ("ithildin-alpha@1.service", "ithildin-alpha@2.service")
    systemd = Systemd(dict.fromkeys(pair, KEPT.format(n=RESTART_REFUSED)))
    hosts = []
    for name in ("refused", "unnamed", "unread"):
        (tmp_path / name).mkdir()
        hosts.append(Host(tmp_path / name, "paper"))
    refused, unnamed, unread = hosts
    assert refused.check(pair[0], systemd, store=lambda table: Refusing()) == 1
    unnamed.release.unlink()
    assert unnamed.check(pair[0], systemd) == 1
    unread.caps.write_text("deployment = \n")
    assert unread.check(pair[0], systemd) == 1
    fails = _case("Where the order path's case fails")
    for files, words in (
        (refused, "the run's halt could not be stored"),
        (unnamed, "no run is named to halt"),
        (unread, "cap could not be checked"),
    ):
        ((title, body),) = files.pages
        assert title.endswith(words) and "ithildin switch pull" in body, title
        assert words in fails, words
    # A listing that shows no halt pulls too, and an entry of its own keeps execution's apart.
    assert "shows no `halt.json` 3 minutes after the kill" in fails
    for command in ("pull", "clear"):
        assert f"ithildin switch {command} --account paper1 --name restart-switch-halt" in fails
    assert set(re.findall(r"--name (\S+)", fails)) == {"restart-switch-halt"}
    assert "the pull's cancels are done" in fails


def test_the_restart_switch_drill_expects_the_halt_a_switched_off_restart_writes() -> None:
    from ithildinruntime.core.keys import execution_start_key
    from ithildinruntime.core.runs import ExecutionStart
    from ithildinruntime.runtime.alarms import EXECUTION_HALTED
    from ithildinruntime.runtime.restarts import HALTED_ENTRY
    from ithildinruntime.runtime.units import EXECUTION_MAX_DELAY
    from tests.test_execution_restarts import halt, switched

    steps = _case("Execution's case")
    # The kill leaves a count of one restart, and the owner's step clears it.
    reason = halt(switched(1, "off"))
    quoted = re.search(r"a reason that opens `([^`]+)`", steps)
    assert reason and quoted and reason.startswith(quoted.group(1) + ".")
    assert halt(switched(0, "on")) is None
    assert "with the count `0` and `null` as its reason" in steps
    # A renamed field prints null, so the read names the ones the record holds.
    read = re.search(r"jq -r --arg i \"\$i\" '\"ithildin-execution-\\\(\$i\) ([^']+)\"'", steps)
    assert read
    fields = re.findall(r"\\\(\.([a-z_]+)\)", read.group(1))
    assert fields == ["started_at", "serving_at", "count", "halted"]
    assert set(fields) <= set(ExecutionStart.__dataclass_fields__)
    key = execution_start_key("paper", "2026-11-03", "ithildin-execution-1", NOW)
    folder = key.rsplit("/", 1)[0].replace("2026-11-03", "<YYYY-MM-DD>")
    assert f"s3://ithildin-runtime-paper/{folder[: -len('1/starts')]}$i/starts/" in steps
    assert f"a start within {EXECUTION_MAX_DELAY} seconds of the kill" in steps
    assert f"`ithildin paper: {EXECUTION_HALTED.cause}`" in steps
    assert f"a pull named `{HALTED_ENTRY}`" in steps


def test_the_restart_switch_drill_flips_each_switch_off_and_on_in_its_own_case() -> None:
    from ithildinruntime.core import HEARTBEAT_FORMAT, Heartbeat, SwitchPosition
    from ithildinruntime.runtime.ithildin.reads import _switches
    from ithildinruntime.runtime.restart_switches import COMPONENTS
    from ithildinruntime.runtime.supervisor.alarms import RESTART_SWITCH
    from ithildinruntime.runtime.units import CLASSES

    def line(off: str | None) -> str:
        positions = tuple(SwitchPosition(c, "off" if c == off else "on") for c in COMPONENTS)
        beat = Heartbeat(HEARTBEAT_FORMAT, "supervisor@boot", NOW, restarts=positions)
        return f"restart switches {_switches(beat)}`"

    assert line(None) in _case("Before the restart switch's drill")
    classes = {"forwarder": "The forwarder's case", "execution": "Execution's case"}
    classes["alpha"] = "The order path's case"
    # One component of each class the units are written with.
    assert len({CLASSES.get(component, "execution") for component in classes}) == 3
    for component, case in classes.items():
        steps = _case(case)
        off, on = (
            steps.index(f"ithildin restart {way} --account paper1 --component {component} ")
            for way in ("off", "on")
        )
        kill, back = steps.index("docker kill --signal KILL"), steps.index("systemctl reset-failed")
        assert off < kill < on < back, component
        # Each unit the case killed is started again after its count is cleared.
        for name in re.findall(r"ithildin-\S+", steps[kill:].splitlines()[0]):
            unit = re.sub(r"-([12])$", r"@\1", name)
            assert re.search(rf"systemctl reset-failed [^&\n]*{re.escape(unit)}(?![-\w])", steps)
            again = rf"systemctl (?:re)?start [^\n]*{re.escape(unit)}(?![-\w])"
            assert re.search(again, steps[back:]), unit
        assert line(component) in steps, component
    assert f"`ithildin paper: {RESTART_SWITCH.cause}`" in _case("The forwarder's case")


def test_the_restart_switch_drill_halts_the_run_only_once_no_decision_is_left() -> None:
    # The run's halt stops each later order of the session, so its case comes last.
    section = _restart_switch_drill()
    titles = ["The forwarder's case", "Execution's case", "The order path's case"]
    places = [section.index(f"\n#### {title}\n") for title in titles]
    assert places == sorted(places)
    assert "wait until close−20's decision has stored its send result" in _case(titles[2])
    steps = _case(titles[1])
    sent = steps.index("execution/send/outcome.json")
    kill = steps.index("docker kill --signal KILL ithildin-execution-1 ithildin-execution-2")
    pull = steps.index("ithildin switch pull --account paper1 --name restart-switch-drill")
    clear = steps.index("ithildin switch clear --account paper1 --name restart-switch-drill")
    first = steps.index("sudo systemctl restart ithildin-execution@1")
    second = steps.index("sudo systemctl restart ithildin-execution@2")
    assert sent < kill < pull < clear < first < second
    for shadows in ("shadow1", "--profile ithildin-shadow", "ithildin-runtime-shadow"):
        assert shadows not in section, shadows


@pytest.mark.parametrize(
    ("case", "rule"),
    [
        # A clear before the cancels are done lets trading resume over an order left open.
        ("Execution's case", "only once a pull's line has said that the cancels are done"),
        ("Execution's case", "do not make that pull"),
        ("Execution's case", "restart both instances before close+5"),
        ("Execution's case", "No `sending` entry."),
        ("Execution's case", "leave the switch pulled, tell the owner"),
        # The owner's own cancel is the only one left once execution's were not done in time.
        ("Execution's case", "The owner cancels step 2's order"),
        ("Where no execution instance comes up", "The owner cancels the order close−20 sent"),
        ("Where the order path's case fails", "the owner cancels each order still open"),
        # A restart of the one serving instance leaves nothing to serve the kill switch.
        ("Execution's case", "Where one is down, restart that one first."),
        ("Execution's case", "leave the other serving until the close"),
        # An open question about the run's halt ends in a pull.
        ("Where the order path's case fails", "errors twice and the cap's page has not come"),
        (
            "Where a merge replaces the VM during the restart switch's drill",
            "Otherwise pull the kill switch with the command under",
        ),
        (
            "Where a merge replaces the VM during the restart switch's drill",
            "Clear it as the section whose step made it says.",
        ),
        (
            "Where a merge replaces the VM during the restart switch's drill",
            "Where step 2 has not run, pull nothing",
        ),
        ("Where the order path's case fails", "says when to pull again"),
        ("Execution's case", "execution's case; ends once its cancels are done"),
        ("Execution's case", "Then pull once more with the same command"),
        # The down instance's morning start reads `0 null` too, so only its time tells them apart.
        ("Execution's case", "shows a start newer than the time the command printed"),
        # A pull an earlier case left has its own cause, which this case would run over.
        ("The order path's case", "the kill switch is not pulled"),
        ("Where a merge replaces the VM during the restart switch's drill", "Turn it back on"),
        (
            "Before the restart switch's drill",
            "Each clear by name waits until the owner has read a passing record of the "
            "`named-pulls` drill",
        ),
    ],
)
def test_the_restart_switch_drill_keeps_each_step_that_guards_an_order(
    case: str, rule: str
) -> None:
    assert rule in _case(case)


def test_the_restart_switch_drill_leaves_time_to_pull_twice_before_the_cutoff() -> None:
    # Each pull waits CANCEL_LIMIT for its cancels, and a cancel past the cutoff may not land.
    from ithildinruntime.core.runs import CANCEL_CUTOFF, CANCEL_LIMIT

    by = re.search(r"Pull the kill switch at once, by close−(\d+)", _case("Execution's case"))
    assert by
    steps, latest = _case("Execution's case"), int(by.group(1))
    assert timedelta(minutes=latest - CANCEL_CUTOFF) >= 2 * CANCEL_LIMIT
    assert f"Where close−{latest} has passed, do not pull. Take step 7," in steps
    # The kill comes after close−20's decision and early enough to see both starts and pull.
    kill = re.search(r"or where close−(\d+) has passed, kill nothing", steps)
    assert kill and 20 > int(kill.group(1)) >= latest + 2
    assert f"From close−{CANCEL_CUTOFF} on it ends on exit code 4" in _case(
        "Where the order path's case fails"
    )


def test_the_restart_switch_drill_names_the_page_its_pull_brings_and_does_not_judge_it() -> None:
    # The last section fails a run whose expected page never came, so this one says it is no part
    # of the record.
    from ithildinruntime.monitoring.watch import WATCH_EVERY

    pull = _case("Execution's case").split("\n5. ", 1)[1].split("\n6. ", 1)[0]
    title = page_of("paper", "monitoring", SWITCH_PULLED("a reason")).title
    every = f"within about {int(WATCH_EVERY)} seconds of the cancels ending"
    assert f"Monitoring pages too, {every}, titled `{title}`." in pull
    assert "That page needs no step, and the record does not judge it." in pull


@pytest.mark.parametrize(
    ("case", "name"),
    [
        ("Where no execution instance comes up", "restart-switch-down"),
        ("Where the order path's case fails", "restart-switch-halt"),
    ],
)
def test_the_restart_switch_drill_clears_a_failures_pull_on_a_reason_and_its_cancels(
    case: str, name: str
) -> None:
    # The two conditions stand in the entry itself, which the owner reads in the kill switch.
    steps = _case(case)
    pull = re.search(rf"switch pull --account paper1 --name {name} --reason \"([^\"]+)\"", steps)
    assert pull and "ends once the owner has read why and its cancels are done" in pull.group(1)
    assert f"switch clear --account paper1 --name {name} --reason" in steps
    # The reason above says "its cancels", so this reads the sentence beside the clear.
    assert "clears the pull once two things hold" in steps
    assert "and the pull's cancels are done" in steps


def test_the_restart_switch_drill_ends_with_every_switch_on() -> None:
    last = _case("Record the restart switch's drill and clear its hold")
    assert last.index("`restart switches all on (9)`") < last.index("ithildin drill record")
    assert "Where a switch is still off, turn it on again." in last
    assert "`kill switch: not pulled`" in last


def test_the_restart_switch_drill_prints_each_restarts_time_and_swaps_the_two() -> None:
    # The other instance alone serves the kill switch, so it waits for a start newer than the time.
    steps = _case("Execution's case")
    for instance in (1, 2):
        unit = f"ithildin-execution@{instance}"
        assert (
            f"date -u +%H:%M:%S; sudo systemctl reset-failed {unit} && "
            f"sudo systemctl restart {unit}"
        ) in steps
    assert "Where that is `ithildin-execution-2`, swap `1` and `2` in the two restart" in steps


def test_the_restart_switch_drill_finds_the_order_in_the_sends_own_outcome() -> None:
    # A renamed field or key leaves the filter printing nothing, so the case would never run.
    # The filter's path is walked through an outcome the codec wrote, since no test runs jq.
    from ithildinruntime.core.keys import output_key, result_key
    from ithildinruntime.core.records import BlobHeader, OrderState, SendOutcome, SentOrder
    from ithildinruntime.core.storage import OutputFile, encode_output
    from ithildinruntime.execution.send import OUTCOME_OUTPUT

    steps = _case("Execution's case")
    run, stage = NOW.date().isoformat(), "execution/send"
    folder = output_key("paper", run, NOW, stage, OUTCOME_OUTPUT).split("/")
    keys = (
        output_key("paper", run, NOW, stage, OUTCOME_OUTPUT),
        result_key("paper", run, NOW, stage),
    )
    outcome, result = (
        "s3://ithildin-runtime-paper/"
        + key.replace(run, "<YYYY-MM-DD>").replace(folder[3], "<decision>")
        for key in keys
    )
    # The result is stored after the outcome, so it lists only once the send has ended.
    assert steps.index(f"{result}\n") < steps.index(f"{outcome} - | jq -r '")
    read = re.search(
        r"jq -r '\.(\w+)\.(\w+)\[0\]\.(\w+)\[\] "
        r'\| select\(\.(\w+) == "(\w+)"\) \| \.(\w+)',
        steps,
    )
    assert read
    body, entries, orders, state, value, name = read.groups()
    header = BlobHeader(1, "paper", run, stage, "decision", NOW, {}, "r", {"drill_rest": "d" * 64})
    sent = SendOutcome(NOW, (SentOrder("ith-1", OrderState.ACKNOWLEDGED),), (), ())
    written = json.loads(encode_output(SendOutcome, OutputFile(header, (sent,), False)))
    (order,) = written[body][entries][0][orders]
    assert (order[state], order[name]) == (value, "ith-1")


@pytest.mark.skipif(sys.platform != "linux", reason="inotify is Linux's")
def test_the_restart_switch_drill_reads_the_watchdogs_own_words(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from ithildinruntime.runtime.units import STALE_AFTER
    from tests.test_host_script import Runner, host

    (tmp_path / "ithildin-execution@1").mkdir()
    (tmp_path / "ithildin-execution@1" / "heartbeat").touch()
    times = iter([0.0, 0.0, 31.0, 31.0, 31.0, 40.0, 40.0])
    runner = Runner({("systemctl", "is-active"): (0, "")})
    host.watchdog(tmp_path, STALE_AFTER, runner=runner, clock=lambda: next(times), ticks=2)
    before = _case("Before the restart switch's drill")
    # One pattern finds a kill and the other a start, so an empty answer means a missing log.
    asked = re.search(r"--filter-pattern '\?\"([^\"]+)\" \?\"([^\"]+)\"'", before)
    said = capsys.readouterr()
    assert asked and all(words in said.out + said.err for words in asked.groups())
    assert f"no heartbeat for {STALE_AFTER} seconds" in before


@pytest.mark.parametrize("drill", ["restart-switch-crash", "restart-switch-execution"])
def test_the_restart_switchs_rows_name_paper_and_the_steps(drill: str) -> None:
    # A row passes on a record from each environment its steps name, so each names paper alone.
    row = next(
        line for line in DOC.read_text().splitlines() if line.startswith(f"| {DRILLS[drill].row} |")
    )
    assert "| On paper, " in row and f"as `{drill}`" in row
    assert "what-a-person-runs.md#drill-a-restart-switch-on-paper" in row
    assert f"--account paper1 --drill {drill} --session" in _restart_switch_drill()
    if drill == "restart-switch-crash":
        assert "for one component of each class" in row
    # No sort is built, so a halted start serves the kill switch and no other person's cancel.
    assert "every cancel but a plan's own" not in row
    turned_off = RUNBOOK.read_text().split("#### Turn a container's restarts off\n", 1)[1]
    assert "every cancel but a plan's own" not in turned_off.split("\n#### ", 1)[0]


def _stale_drill() -> str:
    """The runbook's steps for the drill of a stale supervisor heartbeat on shadow."""
    section = RUNBOOK.read_text().split("#### Drill a stale supervisor heartbeat on shadow\n", 1)[1]
    return section.split("\n#### ", 1)[0]


def _stale_row() -> str:
    return next(
        line
        for line in DOC.read_text().splitlines()
        if line.startswith(f"| {DRILLS['supervisor-stale'].row} |")
    )


def test_the_stale_heartbeat_drill_names_the_page_and_the_keys_monitoring_writes() -> None:
    # A renamed alarm, key or limit would leave a step expecting what never comes.
    from ithildinruntime.core.keys import (
        heartbeat_key,
        page_claim_key,
        page_sent_key,
        run_cap_key,
        run_halt_key,
    )
    from ithildinruntime.monitoring.alarms import SUPERVISOR_STALE
    from ithildinruntime.monitoring.watch import (
        _WINDOW,
        SUPERVISOR_LIMIT,
        SUPERVISOR_WRITER,
        WATCH_EVERY,
    )

    section = _stale_drill()
    assert SUPERVISOR_STALE.row == DRILLS["supervisor-stale"].row
    assert f"titled `ithildin shadow: {SUPERVISOR_STALE.cause}`" in section
    assert f"whose body opens `shadow monitoring: {SUPERVISOR_STALE.row}`" in section
    limit, every = int(SUPERVISOR_LIMIT.total_seconds()), int(WATCH_EVERY)
    assert f"within about {limit + every} seconds" in section
    assert f"Monitoring looks every {every} seconds" in section
    assert f"more than {limit} seconds old" in section
    assert f"start came more than {limit + every} seconds after the stop" in section
    window = int(_WINDOW.total_seconds() / 60)
    assert f"Unfreeze it within {window - 1} minutes of step 1's time" in section
    assert f"Monitoring reads {window} minutes of heartbeats" in section
    assert f"none is left in its last {window} minutes" in _stale_row()
    assert f"within about {limit + every} seconds of its last heartbeat" in _stale_row()

    def shadows(key: str) -> str:
        return key.replace(SESSION, "<YYYY-MM-DD>")

    bucket = "s3://ithildin-runtime-shadow/"
    page = "supervisor-stale-20261222T204001.123456Z"
    claim = shadows(page_claim_key("shadow", SESSION, page))
    folder, name = claim.split(page + "/")
    assert f"{bucket}{folder} | grep supervisor-stale" in section and f"`{name}`" in section
    sent = shadows(page_sent_key("shadow", SESSION, page))
    assert f"`{sent.removeprefix(folder + page + '/')}`" in section
    run_ = "runs/shadow/<YYYY-MM-DD>/"
    for key in (run_halt_key("shadow", SESSION), run_cap_key("shadow", SESSION, "supervisor")):
        assert f"`{shadows(key).removeprefix(run_)}`" in section, key
        # The listing passes when it prints nothing, so its pattern has to match each key.
        (pattern,) = re.findall(rf"{re.escape(bucket + run_)} \| grep -E '([^']+)'", section)
        assert re.search(pattern, key), key
    # A second page is judged by its folder, as the watch's own tests name each.
    assert "ends in a time no later than step 1's, to the second" in section
    assert "A second folder named `supervisor-stale-none` means" in section
    assert "Neither fails the drill, and the note names the folder. Any other second" in section
    assert "whose name ends in a time minutes before step 1's is an earlier page's" in section
    assert "so is a `supervisor-stale-none` the listing dates before step 1's time" in section
    # Step 1 prints UTC, and the listing prints the laptop's zone unless told otherwise.
    assert re.search(r"^   TZ=UTC aws s3 ls .+ grep supervisor-stale$", section, re.M)
    # The listing starts at the kill's second in the key's own form. A heartbeat made in that
    # second lists too, though it is from before the kill, so the command prints two keys.
    assert "--query 'Contents[:2].Key'" in section
    from datetime import UTC, datetime

    at = datetime(2026, 12, 22, 20, 40, 1, 5, tzinfo=UTC)
    key = heartbeat_key("shadow", SUPERVISOR_WRITER, at)
    prefix = key.rsplit("/", 1)[0] + "/"
    assert f"--prefix {prefix} --start-after {prefix}<time> " in section
    printed = at.strftime("%Y%m%dT%H%M%S")
    assert section.count("date -u +%Y%m%dT%H%M%S") == 3
    assert f"{prefix}{printed}" < key
    earlier = heartbeat_key("shadow", SUPERVISOR_WRITER, at.replace(second=0, microsecond=999999))
    assert earlier < f"{prefix}{printed}"


def test_the_stale_heartbeat_drill_kills_only_where_the_hosts_handler_stores_no_halt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The kill's last two conditions are the handler's own: a restart under the cap and a switch
    # that lets it run. The handler, driven on the state each leaves, stores a halt past either.
    from ithildinruntime.runtime.units import HOST_SCRIPT, RESTARTS
    from tests.test_restart_cap import KEPT, KILLED, WAITS, Host, Systemd, host

    unit, cap = "ithildin-supervisor.service", RESTARTS["supervisor"]
    halts = {}
    for spent in range(cap + 1):
        (tmp_path / str(spent)).mkdir()
        files = Host(tmp_path / str(spent))
        # A kill leaves the unit waiting on its restart, and at its limit failed.
        state = WAITS.format(n=spent) if spent < cap else KILLED.format(n=spent + 1)
        assert files.check(unit, Systemd({unit: state})) == 0
        halts[spent] = files.halt().exists()
    assert halts == {spent: spent == cap for spent in range(cap + 1)}
    (tmp_path / "refused").mkdir()
    refused = Host(tmp_path / "refused")
    assert refused.check(unit, Systemd({unit: KEPT.format(n=host.REFUSED)})) == 0
    assert refused.halt().exists()
    section = _stale_drill()
    assert f"-p NRestarts` on the VM prints {cap - 1} or less, and nobody has started" in section
    # The switch is read as the unit's restart reads it, by the host's own command.
    caps = tmp_path / "caps.toml"
    caps.write_text(f'deployment = "ci"\nfolder = "{tmp_path / "store"}"\n')
    (tmp_path / "store" / "restart").mkdir(parents=True)
    (tmp_path / "store" / "restart" / "supervisor").write_text("on\n")
    found = (caps, *host.restart_switch.__defaults__[1:])
    monkeypatch.setattr(host.restart_switch, "__defaults__", found)
    capsys.readouterr()
    assert host.main(["restart-switch", unit]) == 0
    printed = capsys.readouterr().out.strip()
    read = f"sudo python3 {HOST_SCRIPT} restart-switch {unit}"
    said = f"3. **The supervisor's restart switch reads on.** `{read}` on the VM prints `{printed}`"
    assert said in section
    assert "Where any of them fails, run steps 1 to 4 alone." in section
    # The first is the count of entries past which the last measurement no longer holds, in the
    # page that works it out too.
    assert "1. **Shadow's journal has passed 4,000 entries.**" in section
    page = (DOCS / "architecture" / "08-crosscutting-concepts.md").read_text()
    assert "once shadow's journal passes 4,000 entries" in page
    # The restart's own page is the host's, in the words it titles a unit that restarts.
    state = dict(line.split("=", 1) for line in WAITS.format(n=0).split())
    title, _ = host.alarm_text(unit, "shadow", state)
    assert f"titled `{title}`" in section


def test_the_stale_heartbeat_drill_judges_the_freeze_before_it_kills() -> None:
    # The kill restarts the unit and could halt the run, so every expectation of the freeze is
    # read before it, and the record rests on the freeze alone.
    section = _stale_drill()
    steps = section.split("##### The steps of the stale heartbeat's drill\n", 1)[1]
    steps = steps.split("\n##### ", 1)[0]
    freeze = "sudo docker pause ithildin-supervisor; date"
    unfreeze = "sudo docker unpause ithildin-supervisor\n"
    kill = "sudo docker kill --signal KILL ithildin-supervisor\n"
    order = [
        steps.index(freeze),
        steps.index("2. **Expect one page on the phone**"),
        steps.index("3. **Expect nothing else, while it is still frozen.**"),
        steps.index("4. **Unfreeze it, expecting a fresh heartbeat and no second page.**"),
        steps.index(unfreeze),
        steps.index("5. **Freeze it again and kill it,**"),
        steps.index(kill),
        steps.index("6. **Expect the restart**"),
        steps.index("7. **Measure the time to the first fresh heartbeat.**"),
    ]
    assert order == sorted(order)
    assert "systemctl stop" not in section and "systemctl start" not in section
    held = "--drill supervisor-stale --session <YYYY-MM-DD> --outcome held --push arrived"
    assert f"`{held}` where steps 2 to 4 held. The kill decides nothing in the record" in section
    # The bound is the runbook's own, which the drill measures.
    back = RUNBOOK.read_text().split("#### Bring back a supervisor whose heartbeat stopped\n", 1)[1]
    assert "within 2 minutes of the kill" in back.split("\n#### ", 1)[0]
    assert "which the runbook expects within 2 minutes" in section
    assert "no heartbeat newer than the kill within 2 minutes" in _stale_row()
    # A supervisor nobody can bring back leaves nothing watching the run, so the switch is pulled.
    pull = "pull the kill switch under `supervisor-stale`"
    assert f"Where no session opens, {pull}" in section
    assert "Clear each hold that reads `<YYYY-MM-DD> ended uncleanly`" in section
    assert "Until the close the pull also cancels the order close−20 sent." in section
    late = f"From close−10 it exits with code {ithildin.UNSERVED}, which here asks for no second"
    assert late in section
    assert "The next session's start may then hold every strategy" in section
    assert f"No heartbeat newer than the kill shows within 2 minutes.** {pull.capitalize()}" in (
        section
    )


@pytest.mark.skipif(
    shutil.which("jq") is None and not os.environ.get("CI"),
    reason="the runbook's read runs jq, as CI's runner does",
)
def test_the_stale_heartbeat_drills_read_counts_a_pull_that_was_cleared(tmp_path: Path) -> None:
    # Status shows no pull once it is cleared, so the drill counts the journal's own entries.
    from ithildinruntime.core.keys import journal_entry_key
    from ithildinruntime.journal.entries import SwitchClearNamedEntry, SwitchPullNamedEntry
    from tests.test_ithildin_reads import NOW, base, run

    copied, counted = re.findall(r"^   (j=.+) &&\n   (find .+)$", _stale_drill(), re.M)[0]
    folder = journal_entry_key("shadow1", 1).rsplit("/", 1)[0]
    assert f" s3://ithildin-runtime-shadow/{folder}/ " in copied
    today = '"$(date -u +%F)"'
    assert counted.count(today) == 1
    store, journal = base()

    def read(day: str) -> subprocess.CompletedProcess[str]:
        folder = tmp_path / str(len(list(tmp_path.iterdir())))
        folder.mkdir()
        for key, data in store.blobs.items():
            if key.startswith("journal/shadow1/") and "checkpoints/" not in key:
                (folder / key.rsplit("/", 1)[1]).write_bytes(data)
        argv = ["bash", "-c", counted.replace(today, day)]
        env = {**os.environ, "j": str(folder)}
        return subprocess.run(argv, capture_output=True, text=True, env=env)

    day = f"{NOW:%Y-%m-%d}"
    assert read(day).stdout == "0\n"
    wrong = read("2020-01-01")  # An empty copy reads the same way, as a day with no entry.
    assert wrong.returncode != 0 and wrong.stdout == ""
    pull = SwitchPullNamedEntry("e", NOW, "drill-a", "ab" * 16, True, "a drill", BY)
    journal.record(journal.view(), pull, NOW)
    clear = SwitchClearNamedEntry("e", NOW, "drill-a", "ab" * 16, "done", BY)
    journal.record(journal.view(), clear, NOW)
    assert any(line.endswith("kill switch: not pulled") for line in run(store, "status")[1])
    assert read(day).stdout == "2\n"


def test_the_stale_heartbeat_drill_runs_before_the_restart_caps_and_after_the_last_decision() -> (
    None
):
    # Monitoring judges no heartbeat once the run is halted, and the restart cap's drill halts
    # it, so the runbook's order puts this drill first where they share a session.
    section = _stale_drill()
    assert "between the session's last decision, at close−20, and the close" in section
    assert "once that decision's send result is stored" in section
    assert "this drill comes first" in section
    # A frozen supervisor halts nothing on an order in doubt, and stores no stop at the close.
    assert (
        "**No decision is left to send, and no order is in doubt or cancel unsettled,**" in section
    )
    assert "prints `kill switch: not pulled`, and the read below prints `0`" in section
    assert "After any pull or clear that session, run the drill in another." in section
    # What `status` prints for a send that settled and for one whose result is a halt, which
    # `test_send.py` shows a send that leaves an order in doubt stores.
    from ithildinruntime.core.keys import result_key
    from ithildinruntime.core.names import SEND_STAGE
    from tests.test_ithildin_reads import DECISION, base, record, result, run
    from tests.test_ithildin_reads import put as put_

    key, lines = result_key("shadow", "2026-12-01", DECISION, SEND_STAGE), {}
    for name, halt in (("settled", None), ("in doubt", record("the order is InDoubt"))):
        store, _ = base()
        put_(store, key, result(SEND_STAGE, halt))
        _, out, _ = run(store, "status")
        assert any(line.endswith("kill switch: not pulled") for line in out)
        (lines[name],) = [line for line in out if f"stage {SEND_STAGE}: decision" in line]
    assert lines["settled"].endswith("succeeded")
    assert not lines["in doubt"].endswith("succeeded")
    assert f"ends that decision's `stage {SEND_STAGE}` line with `succeeded`" in section
    assert "2. **The run holds no halt,**" in section
    assert "open a new session and unfreeze it before the close" in section
    listed = RUNBOOK.read_text().split("### Drill shadow before paper's gate", 1)[1]
    numbers = {
        anchor: int(n)
        for n, anchor in re.findall(
            r"^(\d+)\. \[Drill [^\]]+\]\(#(drill-[a-z0-9-]+)\)", listed, re.M
        )
    }
    stale = numbers["drill-a-stale-supervisor-heartbeat-on-shadow"]
    cap = numbers["drill-a-restart-cap-on-shadow"]
    assert cap == stale + 1
    assert f"It may share the session of drill {cap} where it runs first." in listed
    assert (
        "in a session with no pull or clear of the kill switch, whose run holds no halt" in listed
    )
    assert f"no other drill acts on that decision or after it but drill {stale}," in listed


def test_the_stale_heartbeat_row_freezes_and_sends_the_stop_to_the_restart_caps_drill() -> None:
    # A stop of the unit halts the run before a heartbeat is old enough to page, so the row
    # asks for a freeze, and hands the stop to the row whose drill records it.
    row = _stale_row()
    assert "On shadow, once the session's last decision has sent, freeze the supervisor's" in row
    assert "container with `docker pause` and leave its unit running" in row
    assert "record it as `supervisor-stale`" in row
    # What the drill expects of a freeze, which a stop could not give.
    assert (
        "and no run's halt, no restart cap record and no page that its unit failed. Then unfreeze "
        "it, expecting a fresh heartbeat and no second page," in row
    )
    assert "#drill-a-stale-supervisor-heartbeat-on-shadow" in row
    assert "Paper needs no drill of its own" in row
    assert "A stop of the supervisor's unit does not drill this row." in row
    assert (
        f"The drill `restart-cap` records that stop, under the row `{DRILLS['restart-cap'].row}`"
        in row
    )
    assert "Step 7b of `scripts/units_check.py`" in row
    # Step 7b is the units check's own, and it runs before the step whose cap halts the run.
    check = (DOCS.parent / "scripts" / "units_check.py").read_text()
    assert "\n7b. A supervisor frozen until its heartbeat is stale" in check
    ran = check.split("    checks = [\n", 1)[1]
    assert ran.index("a_frozen_supervisor_pages_once_and_halts_nothing(push)") < ran.index(
        "a_component_past_its_cap_halts_the_run(push)"
    )


# The alarms an opening needs, which `ithildin sample open` reads from the code.


def _gated(heading: str) -> list[str]:
    """The first cell of each row whose gate is `paper`, under one heading of the doc."""
    section = DOC.read_text().split(f"\n### {heading}\n", 1)[1].split("\n### ", 1)[0]
    cells = [line.split(" | ") for line in section.splitlines() if line.startswith("| ")]
    return [row[0].removeprefix("| ") for row in cells if row[-1].removesuffix(" |") == "paper"]


def test_the_alarms_an_opening_needs_are_the_docs_rows_in_the_docs_order() -> None:
    rows = [
        *_gated("Alarms on strategy samples"),
        *_gated("Alarms on a fill and a quote"),
    ]
    assert len(rows) == len(OPENING_ALARMS)
    for row, alarm in zip(rows, OPENING_ALARMS, strict=True):
        # A row may go on in further sentences. The list keeps the first.
        assert row == alarm.row or row.startswith(f"{alarm.row}. "), row


def test_no_alarm_an_opening_needs_is_left_to_build() -> None:
    # An alarm marked built with nothing behind it would let a sample open that no one watches.
    # A row that waits on an issue holds every opening, so one added here is a choice.
    assert not [alarm.row for alarm in OPENING_ALARMS if alarm.waits_on is not None]


def test_an_alarm_no_drill_can_fire_is_built_and_its_row_names_its_tests() -> None:
    for alarm in OPENING_ALARMS:
        if alarm.tests_alone:
            assert alarm.waits_on is None and (DOCS.parent / alarm.tests_alone).is_file()
            assert f"Tests alone, in `{alarm.tests_alone}`" in DOC.read_text()


def test_each_row_an_opening_needs_that_no_drill_fires_names_its_tests_in_the_list() -> None:
    listed = {alarm.row: alarm.tests_alone for alarm in OPENING_ALARMS if alarm.tests_alone}
    lines = [line for line in DOC.read_text().splitlines() if line.startswith("| ")]
    # An alarm's row has five cells.
    cells = [cell for cell in (line[2:].split(" | ") for line in lines) if len(cell) == 5]
    alone = {}
    for alarm in OPENING_ALARMS:
        # A row's first cell is the alarm's own words, which a further sentence may follow.
        rows = [c for c in cells if c[0] == alarm.row or c[0].startswith(f"{alarm.row}. ")]
        assert len(rows) == 1, alarm.row
        if found := re.match(r"Tests alone, in `([^`]+)`", rows[0][2]):
            alone[alarm.row] = found[1]
    assert alone == listed
