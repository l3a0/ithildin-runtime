"""What a deployment runs, `runtime.deployment.what_runs`, and every process that asks it (#953).

1. The value itself: the image's, a bundle's, neither, and a drill strategy on live.
2. No caller reads a row's strategies, or the image's files, past the value.
3. No answer or a bad bundle halts every process, on a session's day and on a holiday.
4. A good bundle reaches every process whole.
"""

from __future__ import annotations

import ast
import hashlib
import io
import json
import threading
from dataclasses import replace
from datetime import UTC, date, datetime, time
from pathlib import Path

import pytest

from ithildinruntime.core import (
    ACCOUNTS,
    IMAGE_STRATEGIES,
    STRESS_MOVES,
    ExchangeTime,
    Halt,
    Mode,
    bundle_key,
    bundle_pin_key,
    load_registrations,
    load_sessions,
)
from ithildinruntime.core.broker_step import NO_SITE
from ithildinruntime.core.switch import clear_step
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
    what_runs,
)
from ithildinruntime.runtime.ithildin.running import next_session
from tests.support.bundles import answer, made
from tests.support.queues import Alarms
from tests.support.tables import deployment_table
from tests.test_bundle import MINE
from tests.test_commands import FixedTimer, StandInClients, _settings_in
from tests.test_monitoring import Channel
from tests.test_registration import toml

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
def test_no_row_says_whose_strategies_run_and_the_image_s_are_the_row_s(name: str) -> None:
    """The host's answer alone says it, so a row on its own halts."""
    place = ENVIRONMENTS[name]
    assert place.strategies_from is None
    with pytest.raises(Halt, match=f"nothing says whether {name} runs the image's strategies"):
        what_runs(place)
    place = replace(place, strategies_from=FROM_IMAGE)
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
    # The mode's own text is live too.
    with pytest.raises(Halt, match="live is live and would run the drill strategy s00"):
        what_runs(replace(live, mode="live", strategies_from=answer(data)))  # type: ignore[arg-type]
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
    "load_registration",
    "load_registrations",
    "load_end",
    "registration_names",
}
# Each module that reads the image's own on purpose, and why.
ALLOWED = {
    "deployment.py": "it resolves the value",
    "given_bundle.py": "it resolves what a research command measures, which no deployment runs",
    "held_out.py": "a research command over a checkout",
    "held_out_load.py": "a research command over a checkout",
    # The tool runs on a laptop, so no process hands it the value. These three read the pin.
    "ithildin/bundles.py": "it judges the choice a pin would name",
    "ithildin/running.py": "it reads what an account runs from its bucket",
    "ithildin/samples.py": "it reads a release's own files, and #955 is moving it to the pin",
}
# A default that a caller of a real process always replaces, which the next test holds.
DEFAULTS = {
    ("entry.py", "STRESS_MOVES"),
    ("monitoring_worker.py", "STRESS_MOVES"),
    ("supervisor/__init__.py", "REGISTRATIONS"),
    ("supervisor/match.py", "REGISTRATIONS"),
    ("supervisor/retiring.py", "REGISTRATIONS"),
    # The retiring check reads the folder its caller hands it.
    ("supervisor/retiring.py", "load_registration"),
    ("supervisor/retiring.py", "load_end"),
}


def _is_row(node: ast.AST, rows: set[str]) -> bool:
    """Whether `node` gives a deployment's row or an account's, by its name or by a lookup."""
    if isinstance(node, ast.Subscript | ast.Call):
        of = node.value if isinstance(node, ast.Subscript) else node.func
        named = getattr(of, "id", getattr(of, "attr", None))
        return named in ("ACCOUNTS", "account")
    if isinstance(node, ast.Attribute):
        return node.attr in ("deployment", "account")
    return isinstance(node, ast.Name) and node.id in rows


def past_the_value(text: str) -> set[str]:
    """Each name in a module's code that reads the image's strategies or a row's own.

    It follows a name bound to a row, and a `StrategySource` a caller builds for itself. It is a
    check on a slip and not a proof: a row that comes through a function's argument, a loop or an
    unpacked tuple, and a `StrategySource` under another name, are among what it does not see.
    """
    found = set()
    tree = ast.parse(text)
    rows = {"deployment", "account"}
    for node in ast.walk(tree):
        # `d = place.deployment` makes `d` a row too.
        if isinstance(node, ast.Assign | ast.AnnAssign | ast.NamedExpr) and node.value:
            if _is_row(node.value, rows):
                bound = node.targets if isinstance(node, ast.Assign) else [node.target]
                rows |= {one.id for one in bound if isinstance(one, ast.Name)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            called = getattr(node.func, "id", getattr(node.func, "attr", None))
            if called == "StrategySource":
                found.add(called)
            named = node.args[1] if called == "getattr" and len(node.args) > 1 else None
            if isinstance(named, ast.Constant) and named.value in ("schedules", "strategies"):
                found.add(f"getattr {named.value}")
        if isinstance(node, ast.Name) and node.id in PAST:
            found.add(node.id)
        elif isinstance(node, ast.Attribute):
            if node.attr in PAST:
                found.add(node.attr)
            if node.attr in ("schedules", "strategies", "check_cron") and _is_row(node.value, rows):
                found.add(f"{ast.unparse(node.value)}.{node.attr}")
        elif isinstance(node, ast.alias) and node.asname and node.name in PAST:
            found.add(node.name)
    return found


def test_no_caller_reads_the_image_s_strategies_past_the_value() -> None:
    seen = {}
    for path in sorted(RUNTIME.rglob("*.py")):
        name = path.relative_to(RUNTIME).as_posix()
        if name in ALLOWED:
            continue
        found = past_the_value(path.read_text(encoding="utf-8"))
        if found := {one for one in found if (name, one) not in DEFAULTS}:
            seen[name] = found
    assert seen == {}


@pytest.mark.parametrize("bundled", [False, True])
def test_the_tool_reads_the_strategies_a_process_would_run(bundled: bool, tmp_path) -> None:
    """The tool reads the pin from a laptop, and a process is told it by the host."""
    data = made(tmp_path)
    sha256 = hashlib.sha256(data).hexdigest() if bundled else IMAGE_STRATEGIES
    stored = {
        bundle_pin_key(): json.dumps({"strategies": sha256}).encode(),
        bundle_key(sha256 if bundled else "0" * 64): data,
    }
    place = ENVIRONMENTS["shadow"]
    told = replace(place, strategies_from=answer(data) if bundled else FROM_IMAGE)
    found = next_session(lambda key, _: stored.get(key), ACCOUNTS["shadow1"])
    assert found.error is None and found.names == tuple(sorted(what_runs(told).schedules))


def test_only_the_research_commands_import_what_they_measure() -> None:
    """`given_bundle` gives the image's strategies where no folder is named, past the value."""
    found = set()
    for path in RUNTIME.parent.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import | ast.ImportFrom):
                names = [getattr(node, "module", None) or "", *(one.name for one in node.names)]
                if any(name.split(".")[-1] == "given_bundle" for name in names):
                    found.add(path.relative_to(RUNTIME.parent).as_posix())
    commands = ("stress_move", "quoted_spread", "quote_refusals")
    assert found == {f"runtime/{command}.py" for command in commands}


@pytest.mark.parametrize(
    "text",
    [
        "schedules = place.deployment.schedules",
        "names = deployment.strategies",
        "x = load_strategies(folder, names)",
        "x = core.STRATEGIES",
        "from ithildinruntime.core import STRESS_MOVES as moves",
        "StrategySource().strategies(names)",
        "d = place.deployment\nx = d.schedules",
        "d: Deployment = place.deployment\nx = d.schedules",
        "if (d := place.deployment).name:\n    x = d.schedules",
        "x = place.deployment.check_cron",
        "x = ACCOUNTS[name].strategies",
        "x = core.ACCOUNTS[name].strategies",
        "x = account(name).strategies",
        "x = getattr(place.deployment, 'schedules')",
        "found = load_registrations(folder)",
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
        ("entry.py", "run_data", "added"),
        ("entry.py", "data_handler", "added"),
        ("after_sweep.py", "data_handler", "added"),
    ],
)
def test_every_call_that_has_the_image_s_as_a_default_names_the_value(file, call, keyword) -> None:
    tree = ast.parse((RUNTIME / file).read_text(encoding="utf-8"))
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", getattr(node.func, "attr", None)) == call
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


def pulls_first(reason: str) -> None:
    """The pull, what ends it, its clear and the broker's step stand in `reason` in this order."""
    parts = [
        "may send orders, so pull the kill switch at once with "
        if "with no supervisor" in reason
        else "may still send orders, so pull the kill switch at once with ",
        "`ithildin switch pull --account shadow1 --name strategies-unknown`",
        "it ends once each unit that raised this alarm has started without it and the send of "
        "each decision already due has ended",
        clear_step("shadow1", entry.STRATEGIES_UNKNOWN_ENTRY),
        "`stage execution/send` line names the newest decision due",
        "The pull's output says whether anything served it. Where nothing did, " + NO_SITE,
    ]
    assert reason.count(NO_SITE) == 1
    at = [reason.index(part) for part in parts]
    assert at == sorted(at)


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
    pulls_first(alarm.reason)
    # The session's start read the answer, so what reads it again is the whole run's start.
    assert "A start of this unit alone reads the same answer again" in alarm.reason
    assert "journalctl -u ithildin-pin`" in alarm.reason, "where the cause of no answer is"
    assert "Where only a read failed, run `sudo systemctl start ithildin-stop" in alarm.reason
    assert "The stop and start then take that change today where" in alarm.reason
    assert "where it is, the next session takes it" in alarm.reason
    assert "`sudo systemctl start ithildin-stop.service` on the VM and then" in alarm.reason
    again = "The unit starts execution again on its own"
    assert (again in alarm.reason) is (component == "execution")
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
    pulls_first(alarm.reason)
    assert "workers this machine released earlier" in alarm.reason.lower()
    assert "A start of this unit alone reads the same answer again" in alarm.reason
    assert "`sudo systemctl start ithildin-stop.service` on the VM and then" in alarm.reason


def test_the_page_pulls_before_it_sends_a_person_to_the_broker() -> None:
    """A worker still sending could replace an order a person cancels by hand first."""
    step = STRATEGIES_UNKNOWN.step
    assert step.index("Read its reason now") < step.index("pull the kill switch")
    assert step.index("pull the kill switch") < step.index("on the broker's own site")
    assert "Then pull the kill switch at once" in step
    assert "served it. Where nothing did, check the account's orders" in step
    assert step.count("on the broker's own site") == 1


def test_on_paper_the_page_gives_the_step_at_the_broker(tmp_path, boot, monkeypatch) -> None:
    sent = []
    monkeypatch.setattr(entry.LogAlerts, "alarm", lambda self, alarm: sent.append(alarm))
    settings = settings_with(tmp_path, boot, None, "paper")
    entry.supervise(settings, threading.Event(), StandInClients(), SESSION)
    entry.serve(settings, "execution", threading.Event(), StandInClients(), SESSION)
    assert len(sent) == 2
    for alarm in sent:
        assert "check the account's orders and positions on the broker's own site" in alarm.reason
        assert "cancel there each order still open" in alarm.reason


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
    assert parts.worker.bundle == answer(data).sha256
    assert [s.name for s in parts.worker.table.strategies] == ["s00"]
    assert [r.strategy for r in parts.worker.stress_moves][-1] == "s00"
    expected = {"reference/security_master.csv": text} if component == "data" else {}
    assert dict(parts.added) == expected


MASTER = {"reference/security_master.csv": "added,id,ticker,first_session,last_session\n"}


def registered(root: Path) -> bytes:
    """The drill's bundle with a registration of its own and one reference file."""
    mine = toml(MINE).decode("utf-8")
    return made(root, **MASTER, **{"registrations/mine.toml": mine})


def names_of(registrations) -> set[str]:
    return {one.name for one in load_registrations(registrations)}


def test_data_s_worker_is_handed_the_bundle_s_reference_rows(tmp_path, boot, monkeypatch) -> None:
    handed: dict[str, object] = {}
    monkeypatch.setattr(entry, "run_data", lambda worker, **parts: handed.update(parts) or 17)
    settings = settings_with(tmp_path, boot, answer(registered(tmp_path / "bundle")))
    code = entry.serve(settings, "data", threading.Event(), StandInClients(), SESSION)
    assert code == 17 and dict(handed["added"]) == MASTER  # type: ignore[call-overload]


def test_data_s_worker_hands_the_rows_to_its_handler(monkeypatch) -> None:
    from types import SimpleNamespace

    handed: dict[str, object] = {}
    monkeypatch.setattr(entry, "data_handler", lambda **parts: handed.update(parts))
    plan = SimpleNamespace(run="2026-12-09", release="r1")
    monkeypatch.setattr(entry, "_serve", lambda worker, name, handlers: handlers(plan) and 17)
    worker = SimpleNamespace(mode=Mode.SHADOW, storage=0, timer=0, deployment="shadow", table=0)
    lake = SimpleNamespace(lake=0, live=0)
    parts = {"clock": 0, "measured": True, "lake": lake, "mirror": Path(), "servers": None}
    assert entry.run_data(worker, **parts, added=MASTER) == 17  # type: ignore[arg-type]
    assert handed["added"] == MASTER


def test_no_worker_loads_a_bundle_s_model_as_it_starts(tmp_path, boot, monkeypatch) -> None:
    """Execution holds the broker key, and only a decision's alpha stage may build a model."""
    from ithildinruntime.alpha import models

    monkeypatch.setattr(models, "load_bundled", lambda s: pytest.fail("no start builds a model"))
    settings = settings_with(tmp_path, boot, answer(registered(tmp_path / "bundle")))
    for component in WORKERS:
        entry.parts_for(settings, component, threading.Event(), StandInClients(), SESSION)


@pytest.fixture
def evening(tmp_path, monkeypatch):
    """The evening step on one machine, whose environment runs a bundle with a registration."""
    from tests.test_after_sweep import FIRST, _machine, _run, _stored_close

    chosen = answer(registered(tmp_path / "bundle"))
    settings, store = _machine(tmp_path, bundle=chosen.sha256)
    settings = replace(settings, environment=replace(settings.environment, strategies_from=chosen))

    def ran(component: str, at=FIRST, stored: bool = False) -> int:
        if stored:
            _stored_close(store, FIRST, halted=False)
        return _run(settings, component, at)

    return ran


class Built(Exception):
    pass


def test_the_evening_s_data_step_hands_the_bundle_s_rows_and_table(evening, monkeypatch) -> None:
    handed: dict = {}

    def handler(**parts):
        handed.update(parts)
        raise Built

    monkeypatch.setattr(entry, "data_handler", handler)
    with pytest.raises(Built):
        evening("data")
    assert dict(handed["added"]) == MASTER
    assert [s.name for s in handed["table"].strategies] == ["s00"]


def test_the_evening_s_match_reads_the_bundle_s_registrations(evening, monkeypatch) -> None:
    from tests.test_after_sweep import EVERY, FIRST

    handed: dict = {}

    def match(**parts):
        handed.update(parts)
        raise Built

    monkeypatch.setattr(after_sweep, "Match", match)
    with pytest.raises(Built):
        evening("supervisor", FIRST + EVERY, stored=True)
    assert "mine" in names_of(handed["registrations"])
    assert [s.name for s in handed["strategies"]] == ["s00"]


def test_the_overnight_replay_builds_from_the_bundle(tmp_path, monkeypatch) -> None:
    from types import SimpleNamespace

    data = registered(tmp_path / "bundle")
    handed: dict = {}

    def make(**parts):
        handed.update(parts)
        raise Built

    place = replace(ENVIRONMENTS["paper"], strategies_from=answer(data))
    worker = SimpleNamespace(environment=place, release=lambda: "sha256:r")
    timer = FixedTimer(datetime(2026, 12, 10, 1, 0, tzinfo=UTC))
    with pytest.raises(Built):
        release_replay.run(
            SimpleNamespace(worker=worker, state=tmp_path),  # type: ignore[arg-type]
            threading.Event(),
            timer=timer,  # type: ignore[arg-type]
            alerts=Channel(),
            store=SimpleNamespace(),  # type: ignore[arg-type]
            make=make,
        )
    source = handed["source"]
    assert source.bundle.sha256 == answer(data).sha256
    made_of = release_replay.Settings(**handed)
    assert [r.strategy for r in made_of._stress_moves][-1] == "s00"


def test_the_supervisor_takes_its_schedule_and_registrations_from_the_bundle(
    tmp_path, boot
) -> None:
    runs = answer(registered(tmp_path / "bundle"))
    settings = settings_with(tmp_path, boot, runs)
    found = entry.supervisor_for(settings, threading.Event(), StandInClients(), SESSION)
    assert found._bundle == runs.sha256
    assert set(found._schedules) == {"s00"}
    assert [s.name for s in found._table.strategies] == ["s00"]
    assert "mine" in names_of(found._registrations)
