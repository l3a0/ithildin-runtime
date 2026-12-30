"""The bundle shadow's and paper's bundle drill runs on, which scripts/drill_bundle.py writes.

`tests/test_bundled_model.py` holds `tests/support/bundles.py`'s example of `drill_rest` to the
image's orders. So the first test here holds the script's files to that example's, and the rest
hold what the drill's steps in docs/what-a-person-runs.md expect of `ithildin`.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType

import pytest

from ithildinruntime.core import (
    ACCOUNTS,
    BUNDLE_PLAN_FORMAT,
    DRILL_STRATEGIES,
    IMAGE_SCHEDULES,
    PLAN_FORMAT,
    BundlePlan,
    Mode,
    OrderState,
    Plan,
    PlanDecision,
    build_bundle,
    bundle_key,
    check_cron,
    encode,
    plan_key,
)
from ithildinruntime.core.comparison import Compared, DecisionCompared, ReplayResult
from ithildinruntime.core.keys import output_key
from ithildinruntime.core.names import REPLAY_OUTPUT, REPLAY_STAGE
from ithildinruntime.core.records import (
    BlobHeader,
    SendOutcome,
    SentOrder,
    StrategyEnd,
    StrategySent,
)
from ithildinruntime.core.storage import OutputFile, encode_output
from ithildinruntime.execution.send import OUTCOME_OUTPUT
from ithildinruntime.runtime import ithildin
from ithildinruntime.runtime.deployment import ENVIRONMENTS
from ithildinruntime.runtime.entry import STRATEGIES_UNKNOWN_ENTRY
from tests.support.bundles import files_of, read
from tests.test_alarms import every_kind
from tests.test_host_script import host
from tests.test_host_strategies import provision
from tests.test_ithildin_bundles import (
    NOW,
    PIN,
    ROOT,
    STARTS,
    holding,
    names,
    never,
    put,
    run,
    running,
    stocked,
)
from tests.test_ithildin_running import pin, world
from tests.test_ithildin_running import plan as planned
from tests.test_ithildin_switches import run as switched

UNSTORED = "0" * 64


def _script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("drill_bundle", ROOT / "scripts/drill_bundle.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


SCRIPT = _script()


@pytest.fixture
def folder(tmp_path: Path, capsys: pytest.CaptureFixture) -> tuple[Path, str]:
    """The folder one run writes, and the SHA-256 it prints."""
    where = tmp_path / "bundle"
    assert SCRIPT.main([str(where)]) == 0
    return where, capsys.readouterr().out.strip()


def test_its_files_are_the_images_drill_under_the_bundles_id() -> None:
    ours, example = SCRIPT.files(), files_of("drill_rest")
    # The example decides at other times, so the tables differ and the next test holds this one's.
    assert ours.pop("table.toml") != example.pop("table.toml")
    assert ours == example


def test_it_decides_when_the_image_does_on_shadow_and_paper(folder: tuple[Path, str]) -> None:
    bundle = read(SCRIPT.build_bundle(folder[0]))
    assert set(bundle.accounts) == {"shadow1", "paper1"} <= set(ACCOUNTS)
    for account in bundle.accounts:
        # So no session on it needs another dead-man schedule, whose check a person sets by hand.
        assert bundle.schedules(account) == {"s00": IMAGE_SCHEDULES["drill_rest"]}
        place = ENVIRONMENTS[ACCOUNTS[account].environment].deployment
        assert check_cron(bundle.schedules(account)) == place.check_cron
    assert bundle.sha256 == folder[1] and "s00" in DRILL_STRATEGIES


def test_a_second_run_writes_over_nothing(folder: tuple[Path, str], capsys) -> None:
    settings = folder[0] / "strategies/s00.toml"
    settings.write_text("kept")
    assert SCRIPT.main([str(folder[0])]) == 1
    assert "exists already" in capsys.readouterr().err and settings.read_text() == "kept"
    assert SCRIPT.main([]) == 2


def test_shadow_takes_it_and_goes_back_with_no_move_of_the_caps_or_the_check(
    folder: tuple[Path, str],
) -> None:
    store = stocked()
    code, out, err = run(store, "--folder", str(folder[0]))
    assert (code, err, names(store)) == (ithildin.DONE, "", folder[1])
    assert "dead-man check runs at" not in out
    code, out, err = run(store, "--image", now=STARTS - timedelta(hours=1))
    assert (code, err, names(store)) == (ithildin.DONE, "", "image")
    assert "dead-man check runs at" not in out


def test_a_pin_on_a_bundle_nobody_stored_is_repaired_the_morning_it_stops_the_run() -> None:
    store = stocked()
    put(store, PIN, {"strategies": UNSTORED})
    assert bundle_key(UNSTORED) not in store.blobs
    asked: list[str] = []

    def typed(prompt: str) -> str:
        asked.append("moved" if "moved" in prompt else "shadow")
        return asked[-1]

    code, out, err = run(store, "--image", typed=typed, now=STARTS + timedelta(minutes=10))
    assert (code, err, names(store)) == (ithildin.DONE, "", "image")
    assert asked == ["shadow", "moved"]
    assert "takes this choice only if its start runs again" in out
    # Until then nothing takes the pin for the image's.
    put(store, PIN, {"strategies": UNSTORED})
    before = dict(store.blobs)
    code, _, err = run(store, "--bundle", UNSTORED, typed=never)
    assert code == ithildin.REFUSED and "no bundle is stored" in err and store.blobs == before


def test_it_prints_no_name_for_a_bundle_this_checkout_refuses(
    tmp_path: Path, capsys: pytest.CaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    whole = SCRIPT.files()
    # The build refuses the first, and only the reader a release judges with refuses the second.
    for count, (name, text) in enumerate((("table.toml", "["), ("models/alternate.py", "x ="))):
        monkeypatch.setattr(SCRIPT, "files", lambda broken={**whole, name: text}: broken)
        assert SCRIPT.main([str(tmp_path / str(count))]) == 1
        out, err = capsys.readouterr()
        assert out == "" and "this checkout refuses the bundle" in err
    for text in ("", 'model = "alternate"\n' * 2):
        with pytest.raises(ValueError, match="needs exactly one"):
            SCRIPT._renamed(text, "model", "alternate", "every_other")


def _section() -> str:
    page = (ROOT / "docs/what-a-person-runs.md").read_text()
    return page.split("#### Drill a strategy bundle on shadow\n", 1)[1].split("\n### ", 1)[0]


def test_the_drills_steps_name_what_the_code_reads_raises_and_answers() -> None:
    section = _section()
    assert "scripts/drill_bundle.py ~/ithildin-drill-bundle" in section
    # Step 4 writes two pins. A new VM's launch gives up on the first, and takes the second.
    none, unstored = re.findall(r"""printf '\{"strategies": "([^"]+)"\}""", section)
    with pytest.raises(provision.StrategiesUnread):
        provision._choice(none, "the strategies' pin")
    assert unstored % 0 == UNSTORED == provision._choice(UNSTORED, "the strategies' pin")
    # Each lands only on the pin it read, as every other write of the pin does.
    writes = re.findall(r"^ +(e=.+put-object.+)$", section, re.M)
    assert len(writes) == 2
    assert all(line.count(f"--key {PIN} ") == 2 and '--if-match "$e"' in line for line in writes)
    titles = re.findall(r"`ithildin shadow: ([a-z]+\.[a-z-]+)`", section)
    assert titles == [f"command.{STRATEGIES_UNKNOWN_ENTRY}"] and titles[0] in {
        k.cause for k in every_kind()
    }
    for unit in ("hook", "supervisor"):
        failed = {"ActiveState": "failed", "Result": "exit-code", "ExecMainStatus": "6"}
        title, _ = host.alarm_text(f"ithildin-{unit}.service", "shadow", failed)
        assert f"`{title}`" in section
    # Of the day's containers, the supervisor's ended and the forwarder's sends pages alone. The
    # one that sends orders is started by the supervisor's release file, which was never written.
    units = ROOT / "host/shadow/systemd"
    (wants,) = re.findall(r"^Wants=(.+)$", (units / "ithildin.target").read_text(), re.M)
    wanted = [name for name in wants.split() if name.endswith(".service")]
    runs = {name for name in wanted if "docker run --name" in (units / name).read_text()}
    assert runs == {"ithildin-supervisor.service", "ithildin-forwarder.service"}
    assert "expect it to list `ithildin-forwarder` alone" in section
    assert "--name ithildin-execution-%i " in (units / "ithildin-execution@.service").read_text()
    assert "any container whose name starts with `ithildin-execution-`" in section
    # Every command here is shadow's. Paper's day names the swap in words, and runs none of these.
    for named in re.findall(r"--(?:profile|bucket|auto-scaling-group-name) (\S+)", section):
        assert named in {"ithildin-shadow", "ithildin-runtime-shadow", "ithildin-shadow-vm"}
    assert set(re.findall(r"s3://([a-z-]+)/", section)) == {"ithildin-runtime-shadow"}
    # The delete takes the bundle and never the pin.
    assert re.findall(r"aws s3 rm .*(s3://\S+)", section) == [
        f"s3://ithildin-runtime-shadow/{bundle_key(UNSTORED)}".replace(UNSTORED, "<sha256>")
    ]
    # The old VM stays in service beside the new one, as in each refresh the rollout starts.
    (asked,) = re.findall(r"--preferences '([^']+)'", section)
    preferences = json.loads(asked)
    assert preferences.pop("SkipMatching") is False
    rollout = (ROOT / "infra/ci/vm_rollout.py").read_text()
    assert json.dumps(preferences)[1:-1] in rollout and len(preferences) == 2
    # Both accounts are read for a switch that a person left on, which `bundle set` never warns of.
    assert section.count("no halt still open, no strategy switched off and the kill switch") == 2
    assert section.index("ithildin-stop.service") < section.index("ithildin-start.service")


def test_the_drills_times_fall_between_the_decisions_they_name() -> None:
    section = _section()
    times = [f"{one.local:%H:%M}" for one in IMAGE_SCHEDULES["drill_rest"]]
    buys, sells = times[::2], times[1::2]
    assert f"each of the {len(times)} decisions" in section
    assert buys[:4] == ["10:00", "10:40", "11:20", "12:00"] and sells[:2] == ["10:20", "11:00"]
    ((start, end),) = re.findall(r"\| Day 2, (\d\d:\d\d) to (\d\d:\d\d) \|", section)
    assert "read the day once the next session's decision at 10:20 has sent" in section
    assert "10:20" < start < "10:38" < "10:40" and "11:00" < end < "11:20"
    assert "once the decision at 10:20 has sent" in section
    assert "Switch off `s00` before 10:38" in section
    assert "After the decision at 10:40" in section
    assert f"Switch both back on by {end}" in section
    assert "Expect the decision at 11:20 to buy" in section
    assert "wait for the decision at 11:00 to sell" in section


def test_the_undo_with_nothing_typed_says_whether_the_drill_is_flat(
    folder: tuple[Path, str],
) -> None:
    data, evening, session = build_bundle(folder[0]), NOW, STARTS + timedelta(hours=2)
    for held in (False, True):
        store = holding(running(data), "s00") if held else running(data)
        planned(store, "s00", bundle=data, run=f"{session:%Y-%m-%d}")
        before = dict(store.blobs)
        for now, flat in ((evening, "shadow was not typed"), (session, "waits until the close")):
            code, _, err = run(store, "--image", typed=lambda prompt: "", now=now)
            assert code == ithildin.REFUSED == 1 and store.blobs == before
            assert ("holds a position or a live order of s00" in err) == held
            assert (flat in err) != held


def test_the_drills_commands_end_as_its_steps_say(folder: tuple[Path, str]) -> None:
    section = _section()
    lines = re.findall(r"^ +uv run --locked --extra ithildin ithildin (.+)$", section, re.M)
    move, *switches = [shlex.split(line.split(";")[0]) for line in lines]
    assert move[:2] == ["bundle", "set"] and "--environment shadow" in " ".join(move)
    data = build_bundle(folder[0])

    at = move.index("--folder")
    given = [*move[at : at + 1], str(folder[0])]
    store = stocked()
    code, out, _ = run(store, *given)
    assert code == ithildin.DONE and folder[1] in out.splitlines()[-1]
    # The bundle is stored again during the session whose plan names it, and nothing else is.
    session = STARTS + timedelta(hours=2)
    planned(store, "s00", bundle=data, run=f"{session:%Y-%m-%d}")
    del store.blobs[bundle_key(folder[1])]
    store._keys = sorted(store.blobs)
    asked: list[str] = []
    code, out, err = run(
        store, *given, typed=lambda prompt: asked.append(prompt) or "shadow", now=session
    )
    assert (code, err, names(store)) == (ithildin.DONE, "", folder[1]) and len(asked) == 1
    assert store.blobs[bundle_key(folder[1])] == data and folder[1] in out.splitlines()[-1]
    assert "only if its start runs again" not in out

    # Stopped with the bundle deleted, and started once it is stored again.
    account = world(data, stored=False)
    planned(account, "s00", bundle=data)
    mistyped, stop, *start = switches
    unsure, stopped = switched(account, *mistyped), switched(account, *stop)
    assert "no bundle is stored" in "".join(map(str, unsure))
    assert "since the run of" in "".join(map(str, stopped))
    codes = [unsure[0], stopped[0]]
    assert switched(account, *start[0])[0] == ithildin.REFUSED
    pin(account, data)
    account._keys = sorted(account.blobs)
    codes.append(switched(account, *mistyped)[0])
    said = [int(code) for code in re.findall(r"expect exit code (\d)", section)]
    assert codes == said == [ithildin.UNSURE, ithildin.DONE, ithildin.NOTHING]
    assert f"the {['no', 'one', 'two', 'three'][len(codes)]} exit codes of step 3" in section
    assert [argv[argv.index("--strategy") + 1] for argv in (mistyped, stop, *start)] == [
        "s0",
        "s00",
        "s00",
        "s0",
    ]
    assert [switched(account, *argv)[0] for argv in start] == [ithildin.DONE] * 2


@pytest.mark.skipif(
    shutil.which("jq") is None and not os.environ.get("CI"),
    reason="the runbook's reads run jq, as CI's runner does",
)
def test_the_drills_reads_print_what_its_steps_expect() -> None:
    section = _section()
    reads = re.findall(r"s3://ithildin-runtime-shadow/(\S+) - \| jq -r '([^']+)'", section)
    (plan_at, of_plan), (replay_at, of_replay), (outcome_at, of_outcome) = reads
    day, at = "2026-12-30", datetime(2026, 12, 30, 20, 40, tzinfo=UTC)

    def named(key: str) -> str:
        return key.replace(day, "<YYYY-MM-DD>").replace(f"{at:%Y%m%dT%H%M%SZ}", "<decision>")

    assert plan_at == named(plan_key("shadow", day))
    assert replay_at == named(output_key("shadow", day, at, REPLAY_STAGE, REPLAY_OUTPUT))
    assert outcome_at == named(output_key("shadow", day, at, "execution/send", OUTCOME_OUTPUT))

    def read(found: str, data: bytes) -> list[str]:
        done = subprocess.run(["jq", "-r", found], input=data, capture_output=True, check=True)
        return done.stdout.decode().splitlines()

    def stored(kind: type, one: object) -> bytes:
        header = BlobHeader(1, "shadow", day, "x", "decision", at, {}, "r", {"s00": "d" * 64})
        return encode_output(kind, OutputFile(header, (one,), False))

    decided = (PlanDecision(at, ("s00",)),)
    plan = Plan(PLAN_FORMAT, "shadow", day, Mode.SHADOW, "r", decided, ())
    given = BundlePlan(**{**vars(plan), "format": BUNDLE_PLAN_FORMAT, "bundle": UNSTORED})
    (bundle, decision), (none, _) = read(of_plan, encode(given)), read(of_plan, encode(plan))
    assert bundle == UNSTORED and decision.endswith(" s00") and none == "null"
    compared = (DecisionCompared(at, Compared.MATCHED, ""),)
    result = ReplayResult(at.date(), "r", at, at, 1, 1, compared)
    (line,) = read(of_replay, stored(ReplayResult, result))
    assert line.endswith(" matched")
    for orders, end, lines in (
        ((), StrategyEnd.OFF, ["s00 off"]),
        (
            (SentOrder("ith-1", OrderState.ACKNOWLEDGED),),
            StrategyEnd.SENT,
            ["s00 sent", "ith-1 Acknowledged"],
        ),
    ):
        outcome = SendOutcome(at, orders, (StrategySent("s00", end, "why"),), ())
        assert read(of_outcome, stored(SendOutcome, outcome)) == lines
