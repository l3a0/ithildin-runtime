"""Whose strategies a session runs, from the environment's pin to the process, for #954.

The provisioning step reads the pin or the day's plan with the standard library alone, and leaves
an answer beside the release pin that `runtime.settings` reads. So each case here runs the host's
own script against the stand-in S3 of tests/test_provision.py, and the last ones hand what it
wrote to the settings a process reads.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ithildinruntime import core
from ithildinruntime.core import (
    BUNDLE_PLAN_FORMAT,
    PLAN_FORMAT,
    BundlePlan,
    Halt,
    Mode,
    Plan,
    PlanDecision,
    bundle_key,
    bundle_pin_key,
    encode,
    pinned_strategies,
    what_ran,
)
from ithildinruntime.runtime import settings as runtime_settings
from ithildinruntime.runtime.deployment import FROM_IMAGE, FromBundle, what_runs
from ithildinruntime.runtime.settings import read_settings
from tests.test_bundle import made
from tests.test_commands import ON_ONE_MACHINE, _write
from tests.test_provision import (
    DIGEST,
    MACHINE,
    NOW,
    OTHER,
    PLAN,
    Commands,
    Fake,
    _done,
    _replaying,
    aws,
    host_release,  # noqa: F401 - the host's own release, which every test here needs
    machine_files,
    provision,
    provisioned,
    ran_hook,
    xml,
)

PIN = bundle_pin_key()
IMAGE = {"strategies": "image"}
# Words a bad file could hold, which no line the host logs may repeat.
PLANTED = "a-planted-name"


@pytest.fixture(scope="module")
def bundle(tmp_path_factory: pytest.TempPathFactory) -> bytes:
    return made(tmp_path_factory.mktemp("bundle"))


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def store(fake: Fake, key: str, data: object) -> None:
    held = data if isinstance(data, bytes) else json.dumps(data).encode()
    fake.objects[key] = (200, held)


def holding(*bundles: bytes, pin: object = None) -> Fake:
    """The bucket with each bundle stored, its strategies' pin naming the first or `pin`."""
    fake = Fake()
    for data in bundles:
        store(fake, bundle_key(sha(data)), data)
    store(fake, PIN, {"strategies": sha(bundles[0])} if pin is None else pin)
    return fake


def plan(name: str | None, release: str = DIGEST) -> bytes:
    """The day's plan, naming the bundle `name`, or with none the image's strategies."""
    said = ("shadow-a", "2026-12-02", Mode.SHADOW, release, (PlanDecision(NOW, ("s",)),), ())
    if name is None:
        return encode(Plan(PLAN_FORMAT, *said))
    return encode(BundlePlan(BUNDLE_PLAN_FORMAT, *said, bundle=name))


@pytest.fixture
def root(tmp_path: Path) -> Path:
    made_root = provisioned(tmp_path)
    (made_root / "pin").mkdir()
    return made_root


def start(root: Path, fake: Fake, commands: Commands | None = None) -> str:
    return provision.write_pin(MACHINE, aws(fake), commands or Commands(), root)


def left(root: Path) -> dict[str, bytes]:
    """What the pin step left beside the release pin."""
    return {p.name: p.read_bytes() for p in (root / "pin").iterdir() if p.name != "pin"}


# The host's copies of what the package says


def test_the_hosts_copies_are_the_packages() -> None:
    assert (provision.IMAGE_STRATEGIES, provision.STRATEGIES_PIN) == (core.IMAGE_STRATEGIES, PIN)
    assert provision.BUNDLES + "a" * 64 == bundle_key("a" * 64)
    assert provision.MOST_BUNDLE_BYTES == core.MOST_BUNDLE_BYTES
    assert provision.STRATEGIES_ANSWER == runtime_settings.STRATEGIES_ANSWER
    assert (provision.PLAN_FORMAT, provision.BUNDLE_PLAN_FORMAT) == (2, 3)
    assert (PLAN_FORMAT, BUNDLE_PLAN_FORMAT) == (2, 3)
    assert provision.what_ran(DIGEST, "image") == what_ran(DIGEST, None) == DIGEST
    name = "b" * 64
    assert provision.what_ran(DIGEST, name) == what_ran(DIGEST, name) == f"{DIGEST}-{name}"


@pytest.mark.parametrize(
    ("held", "names"),
    [
        (IMAGE, "image"),
        ({"strategies": "a" * 64}, "a" * 64),
        ({"strategies": "A" * 64}, None),
        ({"strategies": "a" * 63}, None),
        ({"strategies": "a" * 64 + "\n"}, None),
        ({"strategies": ""}, None),
        ({"strategies": None}, None),
        ({"strategies": ["image"]}, None),
        ({"digest": DIGEST}, None),
        ([], None),
        (b"", None),
        (b"{", None),
        (b"[" * 4000, None),
        (b"\xff\xfe", None),
    ],
)
def test_the_host_and_the_package_read_one_pin_the_same_way(
    held: object, names: str | None
) -> None:
    data = held if isinstance(held, bytes) else json.dumps(held).encode()
    assert pinned_strategies(data) == names
    fake = Fake()
    store(fake, PIN, data)
    if names is not None:
        assert provision.pinned_strategies(MACHINE, aws(fake)) == (names, "the strategies' pin")
        return
    with pytest.raises(provision.StrategiesUnread, match="names neither the image's strategies"):
        provision.pinned_strategies(MACHINE, aws(fake))


# A session's start


def test_a_session_starts_on_the_bundle_the_pin_names(
    root: Path, bundle: bytes, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = holding(bundle)
    assert start(root, fake) == DIGEST
    name = sha(bundle)
    assert left(root) == {"strategies": f"{name}\n".encode(), name: bundle}
    # Every process reads both as its own user, and none may write one.
    assert {p.stat().st_mode & 0o777 for p in (root / "pin").iterdir()} == {0o444}
    said = f"the strategies are bundle {name[:12]}, which the strategies' pin names\n"
    assert said in capsys.readouterr().out
    # It asks for no more than one byte past the most a bundle holds.
    (asked,) = [r for r in fake.asked if r.full_url.endswith(name)]
    assert asked.get_header("Range") == f"bytes=0-{core.MOST_BUNDLE_BYTES}"


def test_a_boot_after_the_pin_moved_joins_the_run_on_its_plans_pair(
    root: Path, bundle: bytes, capsys: pytest.CaptureFixture[str]
) -> None:
    """A VM that boots mid-session runs what the session runs, whatever either pin names now."""
    fake = holding(bundle, pin=IMAGE)
    store(fake, "release/pin.json", {"digest": OTHER})
    store(fake, PLAN, plan(sha(bundle)))
    assert start(root, fake) == DIGEST
    assert left(root)["strategies"] == f"{sha(bundle)}\n".encode()
    assert PIN not in fake.keys()
    assert f"bundle {sha(bundle)[:12]}, which the day's plan names\n" in capsys.readouterr().out
    # The other way too, where the session began on the image's.
    store(fake, PIN, {"strategies": sha(bundle)})
    store(fake, PLAN, plan(None))
    assert start(root, fake) == DIGEST
    assert left(root) == {"strategies": b"image\n"}


def test_a_restart_fetches_no_bundle_it_holds_and_mends_one_that_changed(
    root: Path, bundle: bytes
) -> None:
    fake, name = holding(bundle), sha(bundle)
    start(root, fake)
    fake.asked.clear()
    start(root, fake)
    assert bundle_key(name) not in fake.keys()
    held = root / "pin" / name
    held.chmod(0o644)
    held.write_bytes(bundle[:-1])
    start(root, fake)
    assert left(root)[name] == bundle


@pytest.mark.parametrize(
    "bad",
    [
        "no pin",
        "a pin that names nothing",
        "a pin too large",
        "a pin the bucket refuses",
        "no bundle",
        "other bytes",
        "a bundle too large",
        "an empty bundle",
        "a bundle the bucket refuses",
        "a plan of another format",
        "a plan that names no bundle",
        "a plan that calls the image a bundle",
    ],
)
def test_a_choice_the_host_cannot_read_leaves_no_answer_and_no_name(
    root: Path, bundle: bytes, bad: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """The step passes, so each unit starts, finds no answer and pages its own halt."""
    fake = holding(bundle)
    # An answer an earlier session left must never stand for this one's.
    start(root, fake)
    key, planted = bundle_key(sha(bundle)), f'{{"strategies": "{PLANTED}"}}'.encode()
    refused = (
        403,
        f"<Error><Code>AccessDenied</Code><Message>{PLANTED}</Message></Error>".encode(),
    )
    (root / "pin" / sha(bundle)).unlink()
    if bad == "no pin":
        del fake.objects[PIN]
    elif bad == "a pin that names nothing":
        store(fake, PIN, planted)
    elif bad == "a pin too large":
        store(fake, PIN, b'{"strategies": "image"}' + b" " * 5000)
    elif bad == "a pin the bucket refuses":
        fake.objects[PIN] = refused
    elif bad == "no bundle":
        del fake.objects[key]
    elif bad == "other bytes":
        store(fake, key, planted)
    elif bad == "a bundle too large":
        store(fake, key, b"x" * (core.MOST_BUNDLE_BYTES + 1))
    elif bad == "an empty bundle":
        fake.objects[key] = (416, b"<Error><Code>InvalidRange</Code></Error>")
    elif bad == "a bundle the bucket refuses":
        fake.objects[key] = refused
    else:
        said = json.loads(plan(sha(bundle)))
        said |= {
            "a plan of another format": {"format": 4},
            "a plan that names no bundle": {"bundle": PLANTED},
            "a plan that calls the image a bundle": {"bundle": "image"},
        }[bad]
        store(fake, PLAN, said)
    capsys.readouterr()
    assert start(root, fake) == DIGEST
    assert left(root) == {}
    out = capsys.readouterr().out
    assert "no strategies' answer written, so every unit that needs one halts: " in out
    assert PLANTED not in out


@pytest.mark.parametrize("bad", ["refused", "too large"])
def test_a_plan_the_host_cannot_read_never_falls_back_to_the_pin(
    root: Path, bundle: bytes, bad: str
) -> None:
    fake = holding(bundle)
    if bad == "refused":
        fake.objects[PLAN] = (403, b"<Error><Code>AccessDenied</Code></Error>")
    else:
        store(fake, PLAN, plan(sha(bundle)) + b" " * provision.MOST_PLAN_BYTES)
    # The release is read from the plan first, so the pin step itself stops there.
    with pytest.raises(provision.Unread, match="the day's plan: "):
        start(root, fake)
    assert "strategies" not in left(root)
    with pytest.raises(provision.Failed, match="403|holds more than"):
        provision.session_strategies(MACHINE, aws(fake))


def test_a_release_the_step_refuses_leaves_no_earlier_answer(root: Path, bundle: bytes) -> None:
    fake = holding(bundle)
    start(root, fake)
    with pytest.raises(provision.Untrusted):
        start(root, fake, Commands(failing=("/usr/bin/gh",)))
    assert "strategies" not in left(root)


def test_the_bundle_of_an_earlier_session_is_removed(root: Path, bundle: bytes, tmp_path) -> None:
    other = made(tmp_path / "other", "chan_bollinger")
    fake = holding(bundle, other)
    start(root, fake)
    (root / "pin" / f"{'c' * 64}.part").write_bytes(b"half")
    store(fake, PIN, {"strategies": sha(other)})
    start(root, fake)
    assert left(root) == {"strategies": f"{sha(other)}\n".encode(), sha(other): other}
    store(fake, PIN, IMAGE)
    start(root, fake)
    assert left(root) == {"strategies": b"image\n"}


# A new VM's launch


def hook(fake: Fake) -> int:
    return provision.main(
        ["hook"], clock=lambda: NOW, opener=fake, runner=Commands(), pause=lambda _: None
    )


@pytest.mark.parametrize("planned", [False, True])
@pytest.mark.parametrize("held", [None, b"{", {"strategies": PLANTED}])
def test_a_new_vm_with_no_strategies_pin_to_read_never_enters_service(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    held: object,
    planned: bool,
) -> None:
    """Even where the day's plan says what this session runs, since the next one reads the pin."""
    machine_files(tmp_path, monkeypatch)
    fake = Fake()
    del fake.objects[PIN]
    if held is not None:
        store(fake, PIN, held)
    if planned:
        store(fake, PLAN, plan(None))
    assert hook(fake) == 1
    assert ran_hook(fake)
    (ended,) = [r for r in fake.asked if r.full_url.startswith("https://autoscaling.")]
    assert b"LifecycleActionResult=ABANDON" in ended.data
    out = capsys.readouterr().out
    assert "strategies' pin" in out and "the launch hook was abandoned" in out
    assert PLANTED not in out


def test_a_new_vm_whose_pin_names_a_bundle_nobody_stored_enters_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The launch reads the pin's form alone, which the strategy bundle's drill rests on."""
    machine_files(tmp_path, monkeypatch)
    fake = Fake()
    store(fake, PIN, {"strategies": "0" * 64})
    assert hook(fake) == 0
    asked = [one.data for one in fake.asked if one.full_url.startswith("https://autoscaling.")]
    assert asked and not any(b"ABANDON" in data for data in asked)


def test_a_reboot_with_no_strategies_pin_passes_the_hook_and_leaves_the_page_to_the_units(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    machine_files(tmp_path, monkeypatch)
    fake = Fake()
    del fake.objects[PIN]
    fake.hook = (
        400,
        xml(
            "ErrorResponse",
            "<Error><Code>ValidationError</Code><Message>No active Lifecycle Action found with "
            "instance ID</Message></Error>",
        ),
    )
    assert hook(fake) == 0
    assert "no launch hook waits on this instance" in capsys.readouterr().out


# The overnight replay


def replay(root: Path, fake: Fake, commands: Commands | None = None) -> str:
    return provision.write_replay_pin(MACHINE, aws(fake), commands or Commands(), root)


def test_a_bundle_that_moves_under_one_image_owes_the_night_again(
    tmp_path: Path, bundle: bytes
) -> None:
    root, name = _replaying(tmp_path), sha(bundle)
    fake = holding(bundle, pin=IMAGE)
    night = provision.replay_night(NOW)
    # The night is done on the image's strategies, as `runtime.release_replay` writes it.
    _done(root, f"{night} {what_ran(DIGEST, None)}\n")
    assert replay(root, fake) == ""
    store(fake, PIN, {"strategies": name})
    # The day's plan names the image's still, and the replay reads the pins alone.
    store(fake, PLAN, plan(None))
    assert replay(root, fake) == DIGEST
    kept = {p.name: p.read_bytes() for p in (root / "release-replay").iterdir()}
    assert kept == {
        "pin": f"{DIGEST}\n".encode(),
        "strategies": f"{name}\n".encode(),
        name: bundle,
    }
    _done(root, f"{night} {what_ran(DIGEST, name)}\n")
    assert replay(root, fake) == ""


def test_a_night_with_no_strategies_pin_is_never_done(tmp_path: Path) -> None:
    """The container starts, finds no answer and fails its unit, which pages."""
    root, fake = _replaying(tmp_path), Fake()
    del fake.objects[PIN]
    for words in ("", "None", DIGEST):
        _done(root, f"{provision.replay_night(NOW)} {words}\n")
        assert replay(root, fake) == DIGEST
    assert not (root / "release-replay" / "strategies").exists()


# What a process reads of it


def answered(tmp_path: Path, root: Path):
    boot = tmp_path / "boot_id"
    boot.write_text("0f3c9b8e-1d2a-4c5b-9e6f-7a8b9c0d1e2f\n")
    values = ON_ONE_MACHINE | {"pin": str(root / "pin" / "pin")}
    return read_settings(_write(tmp_path, values), boot).environment


def test_a_process_runs_what_the_host_left(tmp_path: Path, root: Path, bundle: bytes) -> None:
    fake = holding(bundle)
    start(root, fake)
    place = answered(tmp_path, root)
    assert place.strategies_from == FromBundle(sha(bundle), bundle)
    runs = what_runs(place)
    assert runs.bundle == sha(bundle) and list(runs.schedules) == ["s00"]
    store(fake, PIN, IMAGE)
    start(root, fake)
    place = answered(tmp_path, root)
    assert place.strategies_from == FROM_IMAGE and what_runs(place).bundle is None


@pytest.mark.parametrize(
    "spoil",
    [
        lambda pin: (pin / "strategies").unlink(),
        lambda pin: (pin / "strategies").write_text(""),
        lambda pin: (pin / "strategies").write_text(PLANTED),
        lambda pin: (pin / "strategies").write_text("../../etc/passwd"),
        lambda pin: (pin / "strategies").write_bytes(b"\xff"),
        lambda pin: [p.unlink() for p in pin.iterdir() if len(p.name) == 64],
        lambda pin: [p.write_bytes(b"{}") for p in pin.iterdir() if len(p.name) == 64],
    ],
)
def test_a_process_with_no_answer_it_can_read_halts_and_never_runs_the_images(
    tmp_path: Path, root: Path, bundle: bytes, spoil
) -> None:
    start(root, holding(bundle))
    for one in (root / "pin").iterdir():
        one.chmod(0o644)
    spoil(root / "pin")
    with pytest.raises(Halt) as halted:
        what_runs(answered(tmp_path, root))
    assert PLANTED not in halted.value.reason


def test_no_row_of_the_releases_table_says_whose_strategies_run() -> None:
    from ithildinruntime.runtime.deployment import ENVIRONMENTS

    assert {place.strategies_from for place in ENVIRONMENTS.values()} == {None}
    assert datetime(2026, 12, 2, tzinfo=UTC).date() == NOW.date()
