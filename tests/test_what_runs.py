"""What a deployment runs, `runtime.deployment.what_runs`, and every process that asks it (#953).

1. The value itself: the image's, a bundle's, neither, and a drill strategy on live.
2. No caller reads a row's strategies, or the image's files, past the value.
3. No answer or a bad bundle halts every process, on a session's day and on a holiday.
4. A good bundle reaches every process whole.
"""

from __future__ import annotations

import ast
import io
import threading
from dataclasses import replace
from datetime import UTC, date, datetime, time
from pathlib import Path

import pytest

from ithildinruntime.core import STRESS_MOVES, ExchangeTime, Halt, Mode, load_sessions
from ithildinruntime.runtime import after_sweep, entry, release_replay, suite
from ithildinruntime.runtime import settings as read_module
from ithildinruntime.runtime.alarms import STRATEGIES_UNKNOWN
from ithildinruntime.runtime.deployment import (
    ENVIRONMENTS,
    FROM_IMAGE,
    WORKERS,
    Deployment,
    Environment,
    FromBundle,
    deployment_table,
    what_runs,
)
from tests.support.bundles import answer, made
from tests.support.queues import Alarms
from tests.test_commands import FixedTimer, StandInClients, _settings_in

RUNTIME = Path(entry.__file__).parent
SESSION = FixedTimer(datetime(2026, 12, 9, 17, 0, tzinfo=UTC))
HOLIDAY = FixedTimer(datetime(2026, 12, 25, 17, 0, tzinfo=UTC))


@pytest.fixture
def boot(tmp_path: Path) -> Path:
    written = tmp_path / "boot_id"
    written.write_text("0f3c9b8e-1d2a-4c5b-9e6f-7a8b9c0d1e2f\n")
    return written


# 1. The value


@pytest.mark.parametrize("name", sorted(ENVIRONMENTS))
def test_every_environment_runs_the_image_s_strategies_as_before(name: str) -> None:
    place = ENVIRONMENTS[name]
    assert place.strategies_from == FROM_IMAGE
    runs = what_runs(place)
    assert runs.schedules == place.deployment.schedules
    assert runs.table() == deployment_table(place.deployment)
    assert runs.source.stress_moves == STRESS_MOVES and dict(runs.source.reference) == {}


def test_a_bundle_s_table_replaces_the_row_s_whole(tmp_path) -> None:
    runs = what_runs(replace(ENVIRONMENTS["shadow"], strategies_from=answer(made(tmp_path))))
    assert set(runs.schedules) == {"s00"} != set(ENVIRONMENTS["shadow"].deployment.schedules)
    (strategy,) = runs.table().strategies
    assert strategy.name == "s00" and strategy.code is not None
    assert runs.hashes() == {"s00": strategy.config_hash}


@pytest.mark.parametrize("said", [None, "", "bundle", "Image"])
def test_an_environment_told_neither_halts(said) -> None:
    with pytest.raises(Halt, match="nothing says whether shadow runs the image's strategies"):
        what_runs(replace(ENVIRONMENTS["shadow"], strategies_from=said))


def test_a_bundle_that_lists_nothing_for_the_account_halts(tmp_path) -> None:
    place = ENVIRONMENTS["shadow"]
    other = replace(place, deployment=replace(place.deployment, account="another1"))
    with pytest.raises(Halt, match="lists nothing for account another1"):
        what_runs(replace(other, strategies_from=answer(made(tmp_path))))


def test_a_drill_strategy_is_refused_on_a_live_account_from_a_bundle_too(tmp_path) -> None:
    """The row's own schedule names no drill, so only the check on the value finds this one."""
    data = made(tmp_path)
    deployment = Deployment("live", "paper1", {"chan_bollinger": (ExchangeTime(time(10)),)})
    live = Environment("live", Mode.LIVE, "us-east-1", "b", "q", deployment)
    with pytest.raises(Halt, match="live is live and would run the drill strategy s00"):
        what_runs(replace(live, strategies_from=answer(data)))
    what_runs(replace(live, mode=Mode.PAPER, strategies_from=answer(data)))
    assert what_runs(replace(live, strategies_from=FROM_IMAGE)).schedules


# 2. No caller reads past the value

# What names the image's own strategies or files, which on a bundle's account are the wrong ones.
PAST = {
    "STRATEGIES",
    "STRESS_MOVES",
    "REGISTRATIONS",
    "MODELS",
    "load_strategies",
    "file_hashes",
    "load_records",
    "load_master",
    "load_price_kinds",
    "load_splits",
    "load_answers",
    "deployment_table",
}
# Each module that reads the image's own on purpose, and why.
ALLOWED = {
    "deployment.py": "it resolves the value",
    "stress_move.py": "a research command, which #959 moves",
    "quoted_spread.py": "a research command, which #959 moves",
    "quote_refusals.py": "a research command, which #959 moves",
    "held_out.py": "a research command over a checkout",
    "held_out_load.py": "a research command over a checkout",
    "save_answer.py": "it writes the image's own listing",
    "sealed_rows.py": "marketlake's rows by the image's master, which #954 moves",
    "ithildin/": "the tool, which #955 moves",
}
# A default that a caller of a real process always replaces, which the next test holds.
DEFAULTS = {
    ("entry.py", "STRESS_MOVES"),
    ("monitoring_worker.py", "STRESS_MOVES"),
    ("supervisor/__init__.py", "REGISTRATIONS"),
    ("supervisor/match.py", "REGISTRATIONS"),
    ("supervisor/retiring.py", "REGISTRATIONS"),
}


def past_the_value(text: str) -> set[str]:
    """Each name in a module's code that reads the image's strategies or a row's own."""
    found = set()
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, ast.Name) and node.id in PAST:
            found.add(node.id)
        elif isinstance(node, ast.Attribute):
            if node.attr in PAST:
                found.add(node.attr)
            of = node.value
            row = of.attr if isinstance(of, ast.Attribute) else getattr(of, "id", None)
            if node.attr in ("schedules", "strategies") and row in ("deployment", "account"):
                found.add(f"{row}.{node.attr}")
        elif isinstance(node, ast.alias) and node.asname and node.name in PAST:
            found.add(node.name)
    return found


def test_no_caller_reads_the_image_s_strategies_past_the_value() -> None:
    seen = {}
    for path in sorted(RUNTIME.rglob("*.py")):
        name = path.relative_to(RUNTIME).as_posix()
        if name in ALLOWED or name.startswith("ithildin/"):
            continue
        found = past_the_value(path.read_text(encoding="utf-8"))
        if found := {one for one in found if (name, one) not in DEFAULTS}:
            seen[name] = found
    assert seen == {}


@pytest.mark.parametrize(
    "text",
    [
        "schedules = place.deployment.schedules",
        "names = deployment.strategies",
        "x = load_strategies(folder, names)",
        "x = core.STRATEGIES",
        "from ithildinruntime.core import STRESS_MOVES as moves",
        "table = deployment_table(place.deployment)",
    ],
)
def test_the_scan_finds_each_way_past_the_value(text: str) -> None:
    assert past_the_value(text)


@pytest.mark.parametrize(
    ("file", "call", "keyword"),
    [
        ("entry.py", "Worker", "stress_moves"),
        ("entry.py", "Supervisor", "registrations"),
        ("entry.py", "Supervisor", "schedules"),
        ("after_sweep.py", "Match", "registrations"),
        ("supervisor/__init__.py", "Match", "registrations"),
        ("supervisor/match.py", "Retiring", "folder"),
    ],
)
def test_every_call_that_has_the_image_s_as_a_default_names_the_value(file, call, keyword) -> None:
    tree = ast.parse((RUNTIME / file).read_text(encoding="utf-8"))
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == call
    ]
    assert calls, f"{file} calls {call}"
    for node in calls:
        assert keyword in {one.arg for one in node.keywords}, (file, node.lineno)


# 3. No answer, or a bad bundle

BAD = {
    "no answer": None,
    "a bundle whose bytes are not its hash's": FromBundle("0" * 64, b"{}"),
    "a bundle that is not one": FromBundle(
        "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a", b"{}"
    ),
}
BOTH_DAYS = pytest.mark.parametrize("timer", [SESSION, HOLIDAY], ids=["session", "holiday"])
EACH_FAULT = pytest.mark.parametrize("chosen", list(BAD.values()), ids=list(BAD))


def settings_with(tmp_path: Path, boot: Path, chosen, name: str = "shadow"):
    settings = _settings_in(tmp_path, boot, name)
    return replace(settings, environment=replace(settings.environment, strategies_from=chosen))


def test_the_holiday_holds_no_session() -> None:
    days = load_sessions().sessions
    assert date(2026, 12, 25) not in days and date(2026, 12, 9) in days


@BOTH_DAYS
@EACH_FAULT
@pytest.mark.parametrize("component", sorted({*WORKERS, "monitoring"}))
def test_every_worker_halts_and_builds_no_adapter(
    tmp_path, boot, monkeypatch, component: str, chosen, timer
) -> None:
    def built(*args, **kwargs):
        raise AssertionError("no adapter is built, and no kill switch is served")

    monkeypatch.setattr(entry, "parts_for", built)
    monkeypatch.setattr(entry, "run_switch", built)
    clients, alarms = StandInClients(), Alarms()
    code = entry.serve(
        settings_with(tmp_path, boot, chosen),
        component,
        threading.Event(),
        clients,
        timer,
        alerts=alarms,
    )
    assert code == entry.EXIT_PLAN == 6
    (alarm,) = alarms.alarms
    assert alarm.cause == f"{STRATEGIES_UNKNOWN.cause}:{component}@shadow"
    assert "or serves a cancel or the kill switch" in alarm.reason
    assert clients.asked == []


@BOTH_DAYS
@EACH_FAULT
def test_the_supervisor_writes_no_plan_and_pages(
    tmp_path, boot, monkeypatch, chosen, timer
) -> None:
    sent = []
    monkeypatch.setattr(entry.LogAlerts, "alarm", lambda self, alarm: sent.append(alarm))
    monkeypatch.setattr(entry, "supervisor_for", lambda *a, **k: pytest.fail("it is not built"))
    outcome = entry.supervise(
        settings_with(tmp_path, boot, chosen), threading.Event(), StandInClients(), timer
    )
    assert outcome.code == entry.EXIT_PLAN
    (alarm,) = sent
    assert alarm.cause == f"{STRATEGIES_UNKNOWN.cause}:supervisor@shadow"
    assert "writes no plan and no local release file" in alarm.reason
    assert "`ithildin switch pull --account shadow1 --name strategies-unknown`" in alarm.reason


def test_on_paper_the_page_gives_the_step_at_the_broker(tmp_path, boot, monkeypatch) -> None:
    sent = []
    monkeypatch.setattr(entry.LogAlerts, "alarm", lambda self, alarm: sent.append(alarm))
    settings = settings_with(tmp_path, boot, None, "paper")
    entry.supervise(settings, threading.Event(), StandInClients(), SESSION)
    entry.serve(settings, "execution", threading.Event(), StandInClients(), SESSION)
    assert len(sent) == 2
    for alarm in sent:
        assert "check the account's orders and positions on the broker's own site" in alarm.reason
        assert "cancel there any order that should not fill" in alarm.reason


@EACH_FAULT
@pytest.mark.parametrize("component", ["data", "execution", "supervisor"])
@pytest.mark.parametrize("day", [9, 25], ids=["session", "holiday"])
def test_the_evening_step_halts(tmp_path, boot, capsys, component, chosen, day) -> None:
    # 19:00 in New York, inside the evening's tries on a session's day.
    timer = FixedTimer(datetime(2026, 12, day + 1, 0, 0, tzinfo=UTC))
    settings = settings_with(tmp_path, boot, chosen)
    clients = StandInClients()
    code = after_sweep.run(settings, component, threading.Event(), clients, timer)
    assert code == entry.EXIT_PLAN and clients.asked == []
    assert "so nothing runs" in capsys.readouterr().err


@EACH_FAULT
def test_the_overnight_replay_halts(tmp_path, monkeypatch, chosen) -> None:
    from types import SimpleNamespace

    said: list[str] = []
    monkeypatch.setattr(release_replay, "_say", said.append)
    place = replace(ENVIRONMENTS["paper"], strategies_from=chosen)
    worker = SimpleNamespace(environment=place, release=lambda: pytest.fail("it reads no release"))
    settings = SimpleNamespace(worker=worker, state=tmp_path)
    timer = FixedTimer(datetime(2026, 12, 10, 1, 0, tzinfo=UTC))
    assert release_replay.run(settings, threading.Event(), timer=timer) == entry.EXIT_PLAN
    assert len(said) == 1 and said[0].endswith("so nothing runs")


@EACH_FAULT
@pytest.mark.parametrize("step", ["buy", "sell"])
def test_the_contract_suite_refuses_a_run(tmp_path, boot, monkeypatch, chosen, step) -> None:
    paper = settings_with(tmp_path, boot, chosen, "paper")
    monkeypatch.setattr(read_module, "read_settings", lambda: paper)
    monkeypatch.setattr(entry, "_clients", lambda *a, **k: pytest.fail("it builds no client"))
    out = io.StringIO()
    assert suite.main([step], out=out) == suite.UNRUN
    assert "unrun: Halt: " in out.getvalue()


# 4. A good bundle reaches every process


@pytest.mark.parametrize("component", WORKERS)
def test_every_worker_takes_its_strategies_and_records_from_the_bundle(
    tmp_path, boot, component: str
) -> None:
    text = "added,id,ticker,first_session,last_session\n"
    data = made(tmp_path / "bundle", **{"reference/security_master.csv": text})
    settings = settings_with(tmp_path, boot, answer(data))
    parts = entry.parts_for(settings, component, threading.Event(), StandInClients(), SESSION)
    assert parts.unloaded is None
    assert [s.name for s in parts.worker.table.strategies] == ["s00"]
    assert [r.strategy for r in parts.worker.stress_moves][-1] == "s00"
    expected = {"reference/security_master.csv": text} if component == "data" else {}
    assert dict(parts.added) == expected


def test_the_supervisor_takes_its_schedule_and_registrations_from_the_bundle(
    tmp_path, boot
) -> None:
    settings = settings_with(tmp_path, boot, answer(made(tmp_path / "bundle")))
    found = entry.supervisor_for(settings, threading.Event(), StandInClients(), SESSION)
    assert set(found._schedules) == {"s00"}
    assert [s.name for s in found._table.strategies] == ["s00"]
