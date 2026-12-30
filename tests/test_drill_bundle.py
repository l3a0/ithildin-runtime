"""The bundle shadow's and paper's bundle drill runs on, which scripts/drill_bundle.py writes.

`tests/test_bundled_model.py` holds `tests/support/bundles.py`'s example of `drill_rest` to the
image's orders. So the first test here holds the script's files to that example's, and the rest
hold what the drill's steps in docs/what-a-person-runs.md expect of `ithildin`.
"""

from __future__ import annotations

import importlib.util
import re
from datetime import timedelta
from pathlib import Path
from types import ModuleType

import pytest

from ithildinruntime.core import (
    ACCOUNTS,
    DRILL_STRATEGIES,
    IMAGE_SCHEDULES,
    bundle_key,
    check_cron,
)
from ithildinruntime.runtime import ithildin
from ithildinruntime.runtime.deployment import ENVIRONMENTS
from tests.support.bundles import files_of, read
from tests.test_alarms import every_kind
from tests.test_host_strategies import provision
from tests.test_ithildin_bundles import PIN, ROOT, STARTS, names, never, put, run, stocked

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
    code, out, err = run(store, "--image", now=STARTS + timedelta(minutes=10))
    assert (code, err, names(store)) == (ithildin.DONE, "", "image")
    assert "takes this choice only if its start runs again" in out
    # Until then nothing takes the pin for the image's.
    put(store, PIN, {"strategies": UNSTORED})
    before = dict(store.blobs)
    code, _, err = run(store, "--bundle", UNSTORED, typed=never)
    assert code == ithildin.REFUSED and "no bundle is stored" in err and store.blobs == before


def test_the_drills_steps_name_what_the_code_reads_raises_and_answers() -> None:
    page = (ROOT / "docs/what-a-person-runs.md").read_text()
    section = page.split("#### Drill a strategy bundle on shadow\n", 1)[1].split("\n### ", 1)[0]
    assert "scripts/drill_bundle.py ~/ithildin-drill-bundle" in section
    # Step 4 writes two pins. A new VM's launch gives up on the first, and takes the second.
    none, unstored = re.findall(r"""printf '\{"strategies": "([^"]+)"\}""", section)
    with pytest.raises(provision.StrategiesUnread):
        provision._choice(none, "the strategies' pin")
    assert unstored % 0 == UNSTORED == provision._choice(UNSTORED, "the strategies' pin")
    titles = re.findall(r"`ithildin shadow: ([a-z]+\.[a-z-]+)`", section)
    assert titles and set(titles) <= {kind.cause for kind in every_kind()}
    assert "`ithildin shadow: ithildin-hook.service failed and stays down`" in section
    # The mistyped name ends twice, once with the bundle deleted and once with it stored again.
    codes = [int(code) for code in re.findall(r"expect exit code (\d)", section)]
    assert codes == [ithildin.UNSURE, ithildin.DONE, ithildin.NOTHING]
    first, last = "strategy off --account shadow1", "strategy on --account shadow1"
    assert section.index("aws s3 rm") < section.index(first) < section.index(last)
    assert {"s0", "s00"} == set(re.findall(rf"{last} --strategy (\S+)", section))
