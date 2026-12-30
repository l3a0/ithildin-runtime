"""The release's layer: what the image carries, how the VM reads and installs it, and its switch.

runtime/units.py writes the layer, `host/ithildin_provision.py`'s pin step reads and installs
it, and `host/ithildin_host.py`'s failure handler reads its part of the caps table. These tests
hold the lists the three share equal, refuse each malformed layer, and install one into a
folder that stands in for the VM's root. scripts/units_check.py installs and starts it under
real systemd in CI.
"""

from __future__ import annotations

import ast
import copy
import dataclasses
import datetime as dt
import hashlib
import importlib.util
import json
import re
import subprocess
import sys
import time
import tomllib
import types
from collections.abc import Mapping
from pathlib import Path

import pytest

from ithildinruntime.runtime import deployment, drill, execution_worker, settings, units
from ithildinruntime.runtime.deployment import ENVIRONMENTS

ROOT = Path(__file__).resolve().parent.parent
DIGEST = "sha256:" + "a" * 64
OTHER = "sha256:" + "b" * 64


def _load(name: str, path: Path):  # type: ignore[no-untyped-def]
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


provision = _load("ithildin_provision", ROOT / "host" / "ithildin_provision.py")
host = _load("ithildin_host", ROOT / "host" / "ithildin_host.py")
RELEASE_SCRIPT = ROOT / "src" / "ithildinruntime" / "runtime" / "ithildin_release.py"
release_script = _load("ithildin_release", RELEASE_SCRIPT)
CI = ENVIRONMENTS["ci"]


def _vm_counts() -> dict[str, object]:
    return tomllib.loads(units.host_files(CI)["caps.toml"])["counts"]


# -- what the two layers share ------------------------------------------------------------


def test_only_ci_and_paper_run_the_release_layer_so_shadow_keeps_every_file(
    tmp_path: Path,
) -> None:
    assert {name for name, place in ENVIRONMENTS.items() if place.layered} == {"ci", "paper"}
    assert deployment.Environment.__dataclass_fields__["layered"].default is False
    shadow = units.host_files(ENVIRONMENTS["shadow"])
    assert "systemd/ithildin-supervisor.service" in shadow
    assert "units.env" not in shadow
    assert "counts" not in tomllib.loads(shadow["caps.toml"])
    carried = [name for name in units.release_files() if name.startswith("systemd/")]
    assert len(carried) == 10
    for name in ("ci", "paper"):
        files = units.host_files(ENVIRONMENTS[name])
        assert not any(unit in files for unit in carried)
        assert "systemd/ithildin-pin.service" in files and "units.env" in files
        # The VM's own reader takes the release's layer with these counts.
        counts = tomllib.loads(files["caps.toml"])["counts"]
        folder = tmp_path / name
        for path, text in units.release_files().items():
            (folder / path).parent.mkdir(parents=True, exist_ok=True)
            (folder / path).write_text(text)
        assert set(provision.read_layer(folder, counts, DIGEST)) == set(units.release_files())


def test_papers_layer_names_the_published_image_and_counts_the_workers_its_target_starts() -> None:
    """Each release unit puts these values in its `docker run` line, and execution divides the
    broker's rate limit by its count, so a wrong one regenerated with its files fails here."""
    files = units.host_files(ENVIRONMENTS["paper"])
    lines = [line for line in files["units.env"].splitlines() if not line.startswith("#")]
    assert lines == [
        "ITHILDIN_IMAGE=ghcr.io/l3a0/ithildin-runtime",
        'ITHILDIN_LOCAL=""',
        'ITHILDIN_LAKE=""',
    ]
    started = re.findall(
        r"ithildin-([a-z]+)@\d+\.service", files["systemd/ithildin-workers.target"]
    )
    # One VM runs one supervisor and one forwarder, which no worker target starts.
    assert tomllib.loads(files["caps.toml"])["counts"] == {
        "vms": 1,
        "supervisor": 1,
        "forwarder": 1,
    } | {name: started.count(name) for name in started}


def test_the_layer_holds_its_versions_list_and_the_pin_step_reads_the_same_list() -> None:
    files = units.release_files()
    assert tuple(files) == units.LAYERS[units.LAYER_VERSION]
    assert tomllib.loads(files["layer.toml"]) == {"version": units.LAYER_VERSION}
    assert dict(provision.LAYERS) == dict(units.LAYERS)
    assert provision.LAYER == units.LAYER
    assert str(provision.RELEASE_UNITS) == units.RELEASE_UNITS
    assert str(provision.RELEASE_CODE) == units.RELEASE_CODE
    assert str(provision.UNITS_ENV) == units.UNITS_ENV
    assert units.RELEASE_SCRIPT == f"{units.RELEASE_CODE}/{RELEASE_SCRIPT.name}"


def _sources(text: str) -> set[str]:
    names = "|".join(units.USERS)
    return {
        re.sub(rf"/(own|beat)/(ithildin-)?({names})\b", r"/\1/\2<component>", source)
        for source in re.findall(r"source=([^,\s]+)", text)
    }


def test_the_users_and_folders_the_release_units_name_are_the_versions_shares() -> None:
    """A change to either needs a new version, since a VM on the old one lacks it."""
    shares = units.LAYER_SHARES[units.LAYER_VERSION]
    assert dict(shares["users"]) == dict(units.USERS)
    found: set[str] = set()
    for path, text in units.release_files().items():
        if not path.endswith(".service"):
            continue
        found |= _sources(text)
        component = path.removeprefix("systemd/ithildin-").split("@")[0].split(".")[0]
        assert f"--user {units.USERS[component]}:{units.USERS[component]}" in text
    assert found == set(shares["folders"])
    sysusers = units.host_files(CI)["sysusers.d/ithildin.conf"]
    for name, uid in units.USERS.items():
        assert re.search(rf"\bithildin-{name}\b.*\b{uid}\b", sysusers), name


def test_a_release_unit_reads_its_environments_folders_from_the_vm_layer() -> None:
    env = units.host_files(CI)["units.env"]
    for path, text in units.release_files().items():
        if path.endswith(".service"):
            assert f"EnvironmentFile={units.UNITS_ENV}" in text
            assert "/srv/ithildin" not in text
    # The workers start from the supervisor's release file, and the two that start with the
    # target need the pin step's layer.
    for name in ("supervisor", "forwarder"):
        text = units.release_files()[f"systemd/ithildin-{name}.service"]
        assert "Requires=ithildin-pin.service" in text
    assert "ITHILDIN_IMAGE=localhost:5000/ithildin-runtime" in env
    assert "/srv/ithildin/store" in env


def test_the_release_script_is_the_host_scripts_code_word_for_word() -> None:
    """The release's copy of the stop record and the digest read cannot drift from the host's."""

    def functions(path: Path) -> dict[str, str]:
        tree = ast.parse(path.read_text())
        return {
            node.name: ast.unparse(node) for node in tree.body if isinstance(node, ast.FunctionDef)
        }

    for name in ("RUN", "BEATS", "STOPS", "DOCKER_WAIT", "DOCKER_KILL_AFTER", "TAIL"):
        assert getattr(release_script, name) == getattr(host, name), name
    theirs, ours = functions(ROOT / "host" / "ithildin_host.py"), functions(RELEASE_SCRIPT)
    copied = set(ours) - {"main"}
    assert copied >= {"stopped", "digest", "stop_record", "removed"}
    for name in sorted(copied):
        assert ours[name] == theirs[name], name


def test_the_release_script_reads_one_digest_and_refuses_anything_else(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    good = tmp_path / "release"
    good.write_text(f"{DIGEST}\nrun\nboot\n")
    assert release_script.main(["digest", str(good)]) == 0
    assert capsys.readouterr().out.strip() == DIGEST
    good.write_text("sha256:short\n")
    assert release_script.main(["digest", str(good)]) == 2


# -- the pin step's reader ------------------------------------------------------------------


def _layer(folder: Path, files: Mapping[str, str] | None = None) -> Path:
    for name, text in (files if files is not None else units.release_files()).items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text)
    return folder


def test_the_layer_the_package_writes_reads_whole_on_cis_counts(tmp_path: Path) -> None:
    found = provision.read_layer(_layer(tmp_path), _vm_counts(), DIGEST)
    assert set(found) == set(units.LAYERS[1])


def _caps_with(**changes: object) -> str:
    table = tomllib.loads(units.release_files()["caps.toml"])
    for key, value in changes.items():
        part, _, field = key.partition("__")
        if field:
            table[part][field] = value
        else:
            table[part] = value
    lines = [f"execution_halted_past = {table.pop('execution_halted_past')}"]
    for name, entry in table.items():
        lines.append(f"[{name}]")
        for k, v in entry.items():
            text = str(v).lower() if isinstance(v, bool) else repr(v).replace("'", '"')
            lines.append(f"{k} = {text}")
    return "\n".join(lines) + "\n"


def _refusals() -> list[tuple[str, object, str]]:
    return [
        ("a link", lambda f: (f / "systemd" / "x.service").symlink_to("/etc/passwd"), "a link"),
        ("a drop-in", lambda f: (f / "systemd" / "ithildin-data@.service.d").mkdir(), "drop-in"),
        ("extra", lambda f: (f / "systemd" / "ithildin-extra.service").write_text(""), "off"),
        ("missing", lambda f: (f / "systemd" / "ithildin-data@.service").unlink(), "lacks"),
        ("version", lambda f: (f / "layer.toml").write_text("version = 2\n"), "version 2"),
        ("no version", lambda f: (f / "layer.toml").unlink(), "no layer.toml"),
        ("large", lambda f: (f / "caps.toml").write_text("#" * 1_000_001), "larger"),
        ("a hidden name", lambda f: (f / ".hidden").write_text(""), "a path"),
        ("a cap", lambda f: (f / "caps.toml").write_text(_caps_with(data__cap=21)), "cap"),
        (
            "another's unit",
            lambda f: (f / "caps.toml").write_text(
                _caps_with(data__unit="ithildin-alpha@.service")
            ),
            "not its own",
        ),
        (
            "a most past nine",
            lambda f: (f / "caps.toml").write_text(_caps_with(most__data=10)),
            "most of 'data'",
        ),
        (
            "fewer than the VM runs",
            lambda f: (f / "caps.toml").write_text(_caps_with(most__execution=1)),
            "counts break",
        ),
    ]


@pytest.mark.parametrize(("_", "defect", "said"), _refusals(), ids=[r[0] for r in _refusals()])
def test_a_malformed_layer_is_refused_whole_with_its_reason(
    tmp_path: Path, _: str, defect, said: str
) -> None:
    folder = _layer(tmp_path)
    defect(folder)
    with pytest.raises(provision.LayerRefused) as refused:
        provision.read_layer(folder, _vm_counts(), DIGEST)
    line = str(refused.value)
    assert line.startswith(f"release layer refused: {DIGEST}: ")
    assert said in line


@pytest.mark.parametrize(
    ("counts", "said"),
    [
        ({"vms": 2}, "vms = 2"),
        ({"execution": 4}, "allows 1 to 3"),
        ({"execution": 0}, "allows 1 to 3"),
        ({"alpha": None}, "counts of"),
    ],
)
def test_counts_the_release_does_not_allow_are_refused(
    tmp_path: Path, counts: dict[str, object], said: str
) -> None:
    mine = _vm_counts() | counts
    mine = {k: v for k, v in mine.items() if v is not None}
    with pytest.raises(provision.LayerRefused, match=re.escape(said)):
        provision.read_layer(_layer(tmp_path), mine, DIGEST)


def test_a_refusal_names_the_layer_that_last_installed(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(provision, "INSTALLED", tmp_path / "layer-digest")
    (tmp_path / "layer-digest").write_text(OTHER + "\n")
    assert f"Pin {OTHER}" in str(provision._layer_says("why", DIGEST))
    (tmp_path / "layer-digest").write_text(DIGEST + "\n")
    assert "Pin a release whose image carries" in str(provision._layer_says("why", DIGEST))


# -- the pin step's install -----------------------------------------------------------------


class Docker:
    """`docker create`, `cp` and `rm` from a folder, and `systemctl` with each unit's state."""

    def __init__(
        self,
        layer: Path,
        active: Mapping[str, str] | None = None,
        *,
        show: int = 0,
        omit: str = "",
        reload: int = 0,
    ) -> None:
        self.layer, self.active, self.calls = layer, dict(active or {}), []
        self.show, self.omit, self.reload = show, omit, reload

    def __call__(self, argv, stdin=None, timeout=None) -> subprocess.CompletedProcess[str]:  # type: ignore[no-untyped-def]
        self.calls.append(list(argv))
        out = ""
        if argv[:2] == ["/usr/bin/docker", "create"]:
            out = "box\n"
        elif argv[:2] == ["/usr/bin/docker", "cp"]:
            _layer(Path(argv[3]), {
                p.relative_to(self.layer).as_posix(): p.read_text()
                for p in self.layer.rglob("*") if p.is_file()
            })  # fmt: skip
        elif argv[:2] == ["systemctl", "show"]:
            names = [a for a in argv[2:] if not a.startswith("--") and a != self.omit]
            out = "\n\n".join(
                f"Id={n}\nActiveState={self.active.get(n, 'inactive')}" for n in names
            )
            return subprocess.CompletedProcess(argv, self.show, out, "no bus")
        elif argv == ["systemctl", "daemon-reload"]:
            return subprocess.CompletedProcess(argv, self.reload, "", "reload refused")
        return subprocess.CompletedProcess(argv, 0, out, "")

    def reloads(self) -> int:
        return self.calls.count(["systemctl", "daemon-reload"])


@pytest.fixture
def vm(tmp_path: Path) -> Path:
    root = tmp_path / "root"
    (root / "var/lib/ithildin").mkdir(parents=True)
    return root


def test_an_install_puts_each_file_in_its_folder_once_and_records_the_digest(
    tmp_path: Path, vm: Path
) -> None:
    docker = Docker(_layer(tmp_path / "image"))
    provision.install_layer("img@" + DIGEST, DIGEST, _vm_counts(), docker, vm)
    unit = vm / "usr/local/lib/systemd/system/ithildin-data@.service"
    script = vm / "usr/local/lib/ithildin/ithildin_release.py"
    assert unit.read_text() == units.release_files()["systemd/ithildin-data@.service"]
    assert oct(unit.stat().st_mode & 0o777) == "0o644"
    assert oct(script.stat().st_mode & 0o777) == "0o755"
    assert (vm / "var/lib/ithildin/layer-digest").read_text() == DIGEST + "\n"
    assert docker.reloads() == 1
    assert ["/usr/bin/docker", "rm", "box"] in docker.calls
    # It reads the image the pin step already pulled by digest, and pulls nothing more.
    create = ["/usr/bin/docker", "create", "--quiet", "--pull", "never", "img@" + DIGEST]
    assert create in docker.calls
    # The same layer again writes nothing and reloads nothing.
    provision.install_layer("img@" + DIGEST, DIGEST, _vm_counts(), docker, vm)
    assert docker.reloads() == 1


def test_another_layer_waits_while_any_unit_of_the_run_runs(tmp_path: Path, vm: Path) -> None:
    image = _layer(tmp_path / "image")
    provision.install_layer("img@" + DIGEST, DIGEST, _vm_counts(), Docker(image), vm)
    unit = vm / "usr/local/lib/systemd/system/ithildin-data@.service"
    before = unit.read_text()
    (image / "systemd" / "ithildin-data@.service").write_text(before + "# changed\n")
    docker = Docker(image, {"ithildin-execution@2.service": "active"})
    with pytest.raises(provision.LayerRefused, match="ithildin-execution@2.service still runs"):
        provision.install_layer("img@" + OTHER, OTHER, _vm_counts(), docker, vm)
    assert unit.read_text() == before
    assert (vm / "var/lib/ithildin/layer-digest").read_text() == DIGEST + "\n"
    # Stopped, it installs, and a file the new list no longer names goes.
    (vm / "usr/local/lib/ithildin/stale.py").write_text("")
    provision.install_layer("img@" + OTHER, OTHER, _vm_counts(), Docker(image), vm)
    assert unit.read_text().endswith("# changed\n")
    assert not (vm / "usr/local/lib/ithildin/stale.py").exists()


def test_a_refused_layer_leaves_no_release_file_where_nothing_runs(
    tmp_path: Path, vm: Path
) -> None:
    image = _layer(tmp_path / "image")
    provision.install_layer("img@" + DIGEST, DIGEST, _vm_counts(), Docker(image), vm)
    (image / "layer.toml").write_text("version = 9\n")
    with pytest.raises(provision.LayerRefused):
        provision.install_layer("img@" + OTHER, OTHER, _vm_counts(), Docker(image), vm)
    assert list((vm / "usr/local/lib/systemd/system").iterdir()) == []
    assert list((vm / "usr/local/lib/ithildin").iterdir()) == []
    # Where a unit runs, a refusal removes nothing under it.
    provision.install_layer(
        "img@" + DIGEST, DIGEST, _vm_counts(), Docker(_layer(tmp_path / "good")), vm
    )
    with pytest.raises(provision.LayerRefused):
        provision.install_layer(
            "img@" + OTHER,
            OTHER,
            _vm_counts(),
            Docker(image, {"ithildin-supervisor.service": "active"}),
            vm,
        )
    assert (vm / "usr/local/lib/systemd/system/ithildin-supervisor.service").exists()


def test_a_link_in_an_owned_folder_stops_the_install_and_removes_nothing(
    tmp_path: Path, vm: Path
) -> None:
    owned = vm / "usr/local/lib/ithildin"
    owned.mkdir(parents=True)
    (owned / "link").symlink_to("/etc/passwd")
    with pytest.raises(provision.Failed, match="no regular file"):
        provision.install_layer(
            "img@" + DIGEST, DIGEST, _vm_counts(), Docker(_layer(tmp_path / "i")), vm
        )
    assert (owned / "link").is_symlink()


def test_the_launch_hook_reads_the_layer_and_installs_nothing(tmp_path: Path, vm: Path) -> None:
    docker = Docker(_layer(tmp_path / "image"))
    provision.install_layer("img@" + DIGEST, DIGEST, _vm_counts(), docker, vm, installs=False)
    assert not (vm / "usr/local/lib/systemd/system").exists()
    assert docker.reloads() == 0


def test_a_vm_whose_caps_name_no_counts_runs_no_release_layer(tmp_path: Path) -> None:
    for name, expected in (("shadow", None), ("ci", _vm_counts())):
        path = tmp_path / f"{name}.toml"
        path.write_text(units.host_files(ENVIRONMENTS[name])["caps.toml"])
        assert provision.vm_counts(path) == expected


def test_the_settings_name_the_layer_and_the_execution_count_only_where_it_runs() -> None:
    machine = provision.Machine("ci", "ci", "b", "g", "h", "/p", "lake", "prefix")
    counts = _vm_counts()
    assert provision.executions(counts) == 2
    assert provision.executions(counts | {"execution": 3}) == 3
    for component in ("supervisor", "data", "execution", "monitoring"):
        values = provision.settings_of(machine, component, counts)
        assert (values["layer"], values["executions"]) == ("release", "2")
        assert settings._executions(values) == 2
        assert "layer" not in provision.settings_of(machine, component, None)
    assert "layer" not in provision.settings_of(machine, "forwarder", counts)


# -- the failure handler's merged table -----------------------------------------------------


def _caps(tmp_path: Path, release: str | None = None) -> tuple[Path, Path]:
    vm, theirs = tmp_path / "caps.toml", tmp_path / "release-caps.toml"
    vm.write_text(units.host_files(CI)["caps.toml"])
    theirs.write_text(release if release is not None else units.release_files()["caps.toml"])
    return vm, theirs


def test_the_handler_reads_both_parts_as_the_one_table_a_switched_off_vm_holds(
    tmp_path: Path,
) -> None:
    table = host.read_caps(*_caps(tmp_path))
    whole = tomllib.loads(units._caps(CI))
    assert table == whole
    assert table["data"]["units"] == ["ithildin-data@1.service", "ithildin-data@2.service"]


def test_a_release_part_out_of_its_range_is_read_as_unchecked(tmp_path: Path) -> None:
    with pytest.raises(host.CapUnread, match="cap out of its range"):
        host.read_caps(*_caps(tmp_path, _caps_with(alpha__cap=99)))
    with pytest.raises(host.CapUnread):
        host.read_caps(*_caps(tmp_path, "not toml ["))


NO_CONTAINER = (
    " No container runs to act on a cancel or a pull of the kill switch until a release's "
    "layer installs."
)
NO_UNIT = (
    " No unit of the run started on this VM, so until execution runs here, this VM serves no "
    "cancel and no pull of the kill switch. Where it is replacing a VM whose execution still "
    "runs, that VM serves both."
)


def test_only_the_pin_steps_unit_adds_the_step_and_a_refused_layer_keeps_its_own_words() -> None:
    caps = {"console": "Cancel at the site"}
    said = f"{host.LAYER_REFUSED}{DIGEST}: why. Pin a release"
    assert host.pin_step(host.PIN_UNIT, said, caps) == f"{NO_CONTAINER} Cancel at the site."
    pin_missing = "release pin missing or unreadable"
    assert host.pin_step(host.PIN_UNIT, pin_missing, caps) == f"{NO_UNIT} Cancel at the site."
    for line in (said, pin_missing):
        others = host.PROVISIONING | host.RUN_ENTRY | {"ithildin-data@1.service"}
        for unit in others - {host.PIN_UNIT}:
            assert host.pin_step(unit, line, caps) == ""
        for unworded in (None, {}, {"console": ""}):
            assert host.pin_step(host.PIN_UNIT, line, unworded).endswith(f" {host.CONSOLE}.")


PIN_FAILED = "ActiveState=failed\nResult=exit-code\nExecMainStatus=1\nNRestarts=0\n"
PIN_LIMIT = "ActiveState=failed\nResult=start-limit-hit\nExecMainStatus=1\nNRestarts=0\n"
KILLED = "ithildin-pin.service: start operation timed out. Terminating."
PIN_HELD_BACK = "ActiveState=inactive\nResult=success\nExecMainStatus=0\nNRestarts=0\n"


def _pin_page(tmp_path: Path, state: str, line: str, vm: Path, release: Path) -> tuple[str, str]:
    """The one page the handler sends for the pin step in `state`, whose run last wrote `line`.

    A `line` of `KILLED` is a run that ended before it wrote a line of its own.

    An inactive pin step is one the firewall step, which it requires, held back.
    """
    settings, topic = tmp_path / "host.toml", tmp_path / "topic"
    topic.write_text("https://push.example/topic\n")
    settings.write_text(f'environment = "ci"\npush_topic = "{topic}"\n')
    firewall = "ithildin-firewall.service"
    sent: list[tuple[str, str]] = []

    def runner(argv, *_, **__):  # type: ignore[no-untyped-def]
        out = ""
        if "--property=InvocationID" in argv:
            out = "abc123\n"
        elif "--property=Requires" in argv:
            out = f"{firewall}\n"
        elif "--property=Id" in argv:
            out = f"Id={firewall}\nActiveState=failed\nSubState=failed\n"
        elif argv[:3] == ["systemctl", "show", host.PIN_UNIT]:
            out = state
        elif argv[:1] == ["journalctl"]:
            out = f"{KILLED}\n" if line == KILLED else f"{host.PROVISION_SAYS}{line}\n"
        return subprocess.CompletedProcess(argv, 0, out, "")

    code = host.alarm(
        host.PIN_UNIT,
        settings=settings,
        runner=runner,
        send=lambda address, title, body: sent.append((title, body)) or 200,
        pause=lambda _: None,
        alarms=tmp_path / "alarms",
        clock=lambda: 0.0,
        caps_path=vm,
        release_caps=release,
    )
    assert code == 0
    (page,) = sent
    return page


def _layout(tmp_path: Path, layout: str) -> tuple[Path, Path, str]:
    """The VM's and the release's parts of the caps table as `layout` holds them, and the step.

    The VM's file is the one its environment writes, with its step's words replaced by words no
    other file holds, since paper's own are the general step's too.
    """
    vm, release = tmp_path / "caps.toml", tmp_path / "release-caps.toml"
    if layout == "unreadable":
        vm.write_text("not toml [")
        return vm, release, host.CONSOLE
    name, _, parts = layout.partition(" ")
    place = dataclasses.replace(ENVIRONMENTS[name], layered=parts != "one file")
    written = units.host_files(place)["caps.toml"]
    words = f"The step {name}'s file words"
    vm.write_text(written.replace(tomllib.loads(written)["console"], words))
    if parts == "both parts":
        release.write_text(units.release_files()["caps.toml"])
    return vm, release, words


@pytest.mark.parametrize(
    "layout",
    [
        "shadow one file",
        "paper one file",
        # Option 2 splits the table in two, and a first or refused layer leaves the VM's part alone.
        "paper both parts",
        "paper no release part",
        "unreadable",
    ],
)
@pytest.mark.parametrize(
    ("state", "line", "headline", "because", "quoted"),
    [
        (
            PIN_FAILED,
            f"release pin not trusted: {DIGEST}: no deploy or promotion record",
            "failed and stays down",
            NO_UNIT,
            True,
        ),
        (
            PIN_FAILED,
            "release pin missing or unreadable: the bucket holds no pin",
            "failed and stays down",
            NO_UNIT,
            True,
        ),
        (
            PIN_FAILED,
            f"release image refused: {DIGEST} is Ubuntu 24.04 and the host is Ubuntu 26.04",
            "failed and stays down",
            NO_UNIT,
            True,
        ),
        (PIN_LIMIT, "the run starts on an earlier pin", "reached its start limit", NO_UNIT, False),
        # The last run's line is of a refused layer, which did not hold this start back.
        (
            PIN_HELD_BACK,
            f"{host.LAYER_REFUSED}{DIGEST}: why",
            "did not start and stays down",
            NO_UNIT,
            False,
        ),
        (PIN_FAILED, KILLED, "failed and stays down", NO_UNIT, False),
        # systemd gave no answer to the handler's read of the unit.
        (
            "",
            "release pin missing or unreadable: the bucket holds no pin",
            "failed, and its state could not be read",
            NO_UNIT,
            True,
        ),
        (
            PIN_FAILED,
            f"{host.LAYER_REFUSED}{DIGEST}: why. Pin a release",
            "failed and stays down",
            NO_CONTAINER,
            True,
        ),
    ],
    ids=[
        "digest",
        "no pin",
        "another Ubuntu",
        "start limit",
        "held back",
        "killed",
        "state unread",
        "refused layer",
    ],
)
def test_every_page_of_the_pin_step_ends_with_the_step_at_the_broker(
    tmp_path: Path, layout: str, state: str, line: str, headline: str, because: str, quoted: bool
) -> None:
    vm, release, words = _layout(tmp_path, layout)
    title, body = _pin_page(tmp_path, state, line, vm, release)
    assert headline in title
    assert body.endswith(f"which checks the pin again and starts the run.{because} {words}.")
    assert (line in body) is quoted


@pytest.mark.parametrize(
    ("pin", "requires", "stop", "why", "pages"),
    [
        # The pin step ran and failed: its own handler pages.
        ("failed", "", "earlier", "Job failed", False),
        # A unit it requires failed: the pin step's handler pages and names it.
        ("inactive", "ithildin-firewall.service", "earlier", "dependency failed", False),
        # The 17:30 stop cancelled its job while it waited.
        ("inactive", "", "now", "Job for ithildin-pin.service canceled.", False),
        # Anything else has no page of its own, so the start's handler pages.
        ("inactive", "", "earlier", "Job for ithildin-pin.service canceled.", True),
        ("inactive", "", "earlier", "Failed to connect to bus", True),
        # A person's stop of a unit it requires cancelled its job, which no handler pages.
        (
            "inactive",
            "ithildin-firewall.service",
            "earlier",
            "Job for ithildin-pin.service canceled.",
            True,
        ),
        # A stop that ran is no reason for a failure the stop did not cause.
        ("inactive", "", "now", "Failed to connect to bus", True),
        ("", "", "earlier", "Unit ithildin-pin.service not found.", True),
    ],
)
def test_the_start_runs_the_pin_step_to_its_end_before_the_target(
    tmp_path: Path, pin: str, requires: str, stop: str, why: str, pages: bool
) -> None:
    calls: list[list[str]] = []
    failing = 0

    def runner(argv, *_, **__):  # type: ignore[no-untyped-def]
        calls.append(list(argv))
        code, out, err = 0, "", ""
        if argv[:2] == ["systemctl", "is-active"]:
            code = 3
        elif argv[:3] == ["systemctl", "show", "--property=ConsistsOf"]:
            out = "ithildin-supervisor.service\n"
        elif argv == ["systemctl", "show", host.PIN_UNIT, "--property=ActiveState", "--value"]:
            code, out = (0, pin + "\n") if pin else (1, "")
        elif argv == ["systemctl", "show", host.PIN_UNIT, "--property=Requires", "--value"]:
            out = requires + "\n"
        elif argv[:3] == ["systemctl", "show", host.STOP_UNIT]:
            # The stop began after the start's wait, or a day before it.
            out = str(time.monotonic_ns() // 1000 + (10**6 if stop == "now" else -(10**11)))
        elif argv[:3] == ["systemctl", "show", "--property=Id"]:
            names = [a for a in argv[3:] if not a.startswith("--")]
            out = "\n\n".join(f"Id={n}\nActiveState=failed\nSubState=failed" for n in names)
            if "ithildin-supervisor.service" in names:
                out = "Id=ithildin-supervisor.service\nActiveState=inactive\n"
        elif argv == ["systemctl", "start", host.PIN_UNIT]:
            code, err = failing, why if failing else ""
        return subprocess.CompletedProcess(argv, code, out, err)

    assert host.start(runner=runner, release_file=tmp_path / "r", alarms=tmp_path / "a") == 0
    at = calls.index(["systemctl", "start", host.PIN_UNIT])
    assert calls.index(["systemctl", "start", "--no-block", "ithildin.target"]) == at + 1
    calls.clear()
    failing = 1
    if pages:
        with pytest.raises(SystemExit, match="did not run"):
            host.start(runner=runner, release_file=tmp_path / "r", alarms=tmp_path / "a")
    else:
        assert host.start(runner=runner, release_file=tmp_path / "r", alarms=tmp_path / "a") == 0
    assert ["systemctl", "start", "--no-block", "ithildin.target"] not in calls


def test_a_page_reads_the_vms_own_words_only_where_it_runs_the_release_layer(
    tmp_path: Path,
) -> None:
    path = tmp_path / "shadow.toml"
    path.write_text(units.host_files(ENVIRONMENTS["shadow"])["caps.toml"])
    assert host.vm_words(path) is None
    for name in ("ci", "paper"):
        path = tmp_path / f"{name}.toml"
        path.write_text(units.host_files(ENVIRONMENTS[name])["caps.toml"])
        table = tomllib.loads(path.read_text())
        assert host.vm_words(path) == {"console": table["console"], "accounts": table["accounts"]}


# -- settings, the broker's share and the drill ---------------------------------------------


@pytest.mark.parametrize(
    ("values", "expected"),
    [({}, None), ({"layer": "release", "executions": "3"}, 3)],
)
def test_the_settings_read_the_execution_count_only_beside_the_layer(values, expected) -> None:
    assert settings._executions(values) == expected


@pytest.mark.parametrize(
    "values",
    [
        {"executions": "3"},
        {"layer": "release"},
        {"layer": "image", "executions": "3"},
        {"layer": "release", "executions": "0"},
        {"layer": "release", "executions": "10"},
    ],
)
def test_a_count_without_its_layer_or_out_of_range_is_refused(values) -> None:
    with pytest.raises(settings.SettingError):
        settings._executions(values)


def test_executions_share_divides_by_the_vms_count_where_its_settings_name_one() -> None:
    assert execution_worker._executions(None) == len(units.INSTANCES)
    assert execution_worker._executions(3) == 3


@pytest.mark.parametrize(
    ("container", "component"),
    [
        ("ithildin-data-1", "data"),
        ("ithildin-execution-3", "execution"),
        ("ithildin-supervisor", "supervisor"),
        ("ithildin-forwarder", "forwarder"),
        ("ithildin-supervisor-1", None),
        ("ithildin-data", None),
        ("ithildin-watchdog", None),
        ("other-data-1", None),
    ],
)
def test_the_drill_reads_a_containers_component_from_its_name(container, component) -> None:
    assert drill.component_of(container) == component


# -- what a version pins, and the checks no other test reaches ------------------------------

# Each shipped version's files and shares, by the SHA-256 of their canonical JSON. A VM keeps
# reading a version it learned from an older release, so an edit to one is refused here and
# only a new version can change what the two layers share.
SHIPPED = {1: "68cb23194a62f7f9fcc300ef91ebdc034dcf7900fc890758db898e1a3eed9914"}


def test_a_shipped_version_never_changes() -> None:
    for version, digest in SHIPPED.items():
        shares = {
            k: list(v) if isinstance(v, tuple) else v
            for k, v in units.LAYER_SHARES[version].items()
        }
        text = json.dumps({"files": list(units.LAYERS[version]), "shares": shares}, sort_keys=True)
        assert hashlib.sha256(text.encode()).hexdigest() == digest, version


def _release_table() -> dict[str, object]:
    return tomllib.loads(units.release_files()["caps.toml"])


def _changed(path: tuple[str, ...], value: object) -> dict[str, object]:
    table = copy.deepcopy(_release_table())
    *parents, last = path
    place: dict[str, object] = table
    for part in parents:
        place = place[part]  # type: ignore[assignment]
    if value is _GONE:
        del place[last]
    else:
        place[last] = value
    return table


_GONE = object()


def test_the_release_part_the_package_writes_has_no_problem() -> None:
    assert host.release_problems(_release_table()) == []
    assert host.release_problems(_changed(("data", "cap"), 0)) == []
    assert host.release_problems(_changed(("execution_halted_past",), 100)) == []


@pytest.mark.parametrize(
    ("path", "value", "said"),
    [
        (("execution_halted_past",), -1, "no execution_halted_past"),
        (("execution_halted_past",), 101, "no execution_halted_past"),
        (("execution_halted_past",), _GONE, "no execution_halted_past"),
        (("most",), _GONE, "no table most"),
        (("most", "data"), 0, "most of 'data'"),
        (("most", "Data"), 1, "most of 'Data'"),
        (("most", "supervisor"), _GONE, "no most of supervisor"),
        (("most", "forwarder"), _GONE, "no most of forwarder"),
        (("most", "data"), _GONE, "data's unit"),
        (("data", "extra"), 1, "data's table with keys"),
        (("data", "keeps"), _GONE, "data's table with keys"),
        (("data", "cap"), -1, "data's cap out of its range"),
        (("data", "cap"), True, "data's cap out of its range"),
        (("data", "order_path"), 1, "data's order_path"),
        (("data", "keeps"), [0], "data's keeps"),
        (("data", "keeps"), [256], "data's keeps"),
        (("Bad",), {}, "a key 'Bad'"),
        (("loose",), 1, "a key 'loose'"),
    ],
)
def test_each_rule_of_the_release_part_names_its_own_problem(path, value, said) -> None:
    problems = host.release_problems(_changed(path, value))
    assert any(said in problem for problem in problems), problems


def test_the_handler_checks_the_vms_counts_against_the_release_part(tmp_path: Path) -> None:
    vm, theirs = _caps(tmp_path)
    vm.write_text(vm.read_text().replace("execution = 2", "execution = 4"))
    with pytest.raises(host.CapUnread, match="a count of 4 execution"):
        host.read_caps(vm, theirs)


@pytest.mark.parametrize(
    ("unit", "status"), [(host.PIN_UNIT, "1"), ("ithildin-execution@1.service", host.NO_DIGEST)]
)
def test_a_refused_layers_page_gives_the_vms_own_step_through_the_handler(
    tmp_path: Path, unit: str, status: str
) -> None:
    settings = tmp_path / "host.toml"
    (tmp_path / "t").write_text("https://push.example/topic\n")
    settings.write_text(f'environment = "ci"\npush_topic = "{tmp_path / "t"}"\n')
    vm, theirs = _caps(tmp_path)
    # A refused layer leaves no release's part, and the VM's own step still reaches the page.
    theirs.unlink()
    console = tomllib.loads(vm.read_text())["console"]
    sent: list[str] = []

    def runner(argv, *_, **__):  # type: ignore[no-untyped-def]
        out = ""
        if "--property=InvocationID" in argv:
            out = "abc123\n"
        elif argv[:2] == ["systemctl", "show"]:
            out = f"ActiveState=failed\nResult=exit-code\nExecMainStatus={status}\nNRestarts=0\n"
        elif argv[:1] == ["journalctl"]:
            out = f"{host.PROVISION_SAYS}{host.LAYER_REFUSED}{DIGEST}: why. Pin a release\n"
        return subprocess.CompletedProcess(argv, 0, out, "")

    host.alarm(
        unit,
        settings=settings,
        runner=runner,
        send=lambda address, title, body: sent.append(body) or 0,
        pause=lambda _: None,
        alarms=tmp_path / "alarms",
        clock=lambda: 0.0,
        caps_path=vm,
        release_caps=theirs,
    )
    assert sent and f"{console}." in sent[0]
    assert host.CONSOLE not in sent[0]


def test_a_layer_file_at_the_limit_reads_and_a_version_of_true_is_refused(
    tmp_path: Path,
) -> None:
    folder = _layer(tmp_path / "at")
    text = units.release_files()["caps.toml"]
    padded = text + "#" * (provision.LAYER_FILE_BYTES - len(text.encode()) - 1) + "\n"
    (folder / "caps.toml").write_text(padded)
    assert len(padded.encode()) == provision.LAYER_FILE_BYTES
    provision.read_layer(folder, _vm_counts(), DIGEST)
    folder = _layer(tmp_path / "true")
    (folder / "layer.toml").write_text("version = true\n")
    with pytest.raises(provision.LayerRefused, match="version"):
        provision.read_layer(folder, _vm_counts(), DIGEST)


def test_the_run_reads_every_unit_and_fails_where_systemd_cannot_say(
    tmp_path: Path,
) -> None:
    image = _layer(tmp_path / "image")
    named = provision.run_active(_vm_counts(), Docker(image))
    assert named == []
    shown = Docker(image).calls
    provision.run_active(_vm_counts(), docker := Docker(image))
    (asked,) = [c for c in docker.calls if c[:2] == ["systemctl", "show"]]
    assert "ithildin-release.path" in asked and "ithildin-execution@2.service" in asked
    assert shown == []
    assert provision.run_active(
        _vm_counts(), Docker(image, {"ithildin-release.path": "active"})
    ) == ["ithildin-release.path"]
    # A failed unit is stopped, so it holds back no install.
    assert (
        provision.run_active(_vm_counts(), Docker(image, {"ithildin-data@1.service": "failed"}))
        == []
    )
    with pytest.raises(provision.Failed, match="could not be read"):
        provision.run_active(_vm_counts(), Docker(image, show=1))
    with pytest.raises(provision.Failed, match="no state"):
        provision.run_active(_vm_counts(), Docker(image, omit="ithildin-release.path"))


def test_a_refusal_removes_nothing_where_what_runs_cannot_be_read(tmp_path: Path, vm: Path) -> None:
    image = _layer(tmp_path / "image")
    provision.install_layer("img@" + DIGEST, DIGEST, _vm_counts(), Docker(image), vm)
    (image / "layer.toml").write_text("version = 9\n")
    with pytest.raises(provision.LayerRefused):
        provision.install_layer("img@" + OTHER, OTHER, _vm_counts(), Docker(image, show=1), vm)
    assert (vm / "usr/local/lib/systemd/system/ithildin-supervisor.service").exists()


def test_a_failed_reload_fails_the_install(tmp_path: Path, vm: Path) -> None:
    with pytest.raises(provision.Failed, match="daemon-reload failed"):
        provision.install_layer(
            "img@" + DIGEST, DIGEST, _vm_counts(), Docker(_layer(tmp_path / "i"), reload=1), vm
        )


def test_the_pin_step_installs_the_layer_before_it_writes_the_pin(
    tmp_path: Path, monkeypatch
) -> None:
    order: list[str] = []
    monkeypatch.setattr(provision, "checked", lambda *_: (DIGEST, "the pin", "deploy"))

    def install(image, digest, counts, runner):  # type: ignore[no-untyped-def]
        order.append(image)
        if digest == OTHER:
            raise provision.LayerRefused("refused")

    monkeypatch.setattr(provision, "install_layer", install)
    (tmp_path / "pin").mkdir()
    machine = provision.Machine("ci", "ci", "b", "g", "h", "/p", "lake", "prefix")
    provision.write_pin(machine, _Hook(False), None, tmp_path, counts=_vm_counts())  # type: ignore[arg-type]
    assert order == [f"{provision.IMAGE}@{DIGEST}"]
    assert (tmp_path / "pin" / "pin").read_text() == DIGEST + "\n"
    # A VM whose caps name no counts installs nothing from the image.
    provision.write_pin(machine, _Hook(False), None, tmp_path, counts=None)  # type: ignore[arg-type]
    assert len(order) == 1
    # A refused layer writes no pin.
    (tmp_path / "pin" / "pin").unlink()
    monkeypatch.setattr(provision, "checked", lambda *_: (OTHER, "the pin", "deploy"))
    with pytest.raises(provision.LayerRefused):
        provision.write_pin(machine, _Hook(False), None, tmp_path, counts=_vm_counts())  # type: ignore[arg-type]
    assert not (tmp_path / "pin" / "pin").exists()


class _Hook:
    def __init__(self, waits: bool) -> None:
        self.waits, self.results = waits, []

    def clock(self) -> dt.datetime:
        return dt.datetime(2026, 12, 30, 15, tzinfo=dt.UTC)

    def get_object(self, bucket, key, *, most=None):  # type: ignore[no-untyped-def]
        return b'{"strategies": "image"}' if key == "release/bundle.json" else None

    def complete_hook(self, group, hook, instance, result="CONTINUE"):  # type: ignore[no-untyped-def]
        self.results.append(result)
        return self.waits


@pytest.mark.parametrize("waits", [True, False])
def test_the_launch_hook_reads_the_layer_before_it_completes(
    monkeypatch, capsys, waits: bool
) -> None:
    hook = _Hook(waits)
    read: list[bool] = []
    monkeypatch.setattr(
        provision,
        "read_machine",
        lambda: provision.Machine("ci", "ci", "b", "g", "h", "/p", "lake", "prefix"),
    )
    monkeypatch.setattr(
        provision,
        "metadata",
        lambda opener: (types.SimpleNamespace(region="r", instance="i-0"), None),
    )
    monkeypatch.setattr(provision, "Aws", lambda *a, **k: hook)
    monkeypatch.setattr(provision, "checked", lambda *_: (DIGEST, "the pin", "deploy"))
    monkeypatch.setattr(provision, "vm_counts", _vm_counts)

    def install(image, digest, counts, runner, installs=True):  # type: ignore[no-untyped-def]
        read.append(installs)

    monkeypatch.setattr(provision, "install_layer", install)
    assert provision.main(["hook"]) == 0
    assert read == [False] and hook.results == ["CONTINUE"]

    def refuse(image, digest, counts, runner, installs=True):  # type: ignore[no-untyped-def]
        raise provision.LayerRefused(f"release layer refused: {digest}: why")

    monkeypatch.setattr(provision, "install_layer", refuse)
    hook.results.clear()
    # A new VM's hook is abandoned and pages. On a reboot no hook waits, and the pin step
    # pages the same refusal, so this step passes.
    assert provision.main(["hook"]) == (1 if waits else 0)
    assert hook.results == ["ABANDON"]
    said = capsys.readouterr().out
    assert ("abandoned" in said) is waits


@pytest.mark.parametrize("command", ["settings", "pin"])
def test_the_settings_and_pin_steps_hand_the_vms_counts_on(monkeypatch, command: str) -> None:
    """The VM's counts reach each settings file and the pin step's install, which a fallback
    of 2 executions would otherwise hide."""
    got: list[object] = []
    monkeypatch.setattr(
        provision,
        "read_machine",
        lambda: provision.Machine("ci", "ci", "b", "g", "h", "/p", "lake", "prefix"),
    )
    monkeypatch.setattr(
        provision,
        "metadata",
        lambda opener: (types.SimpleNamespace(region="r", instance="i-0"), None),
    )
    monkeypatch.setattr(provision, "Aws", lambda *a, **k: object())
    monkeypatch.setattr(provision, "vm_counts", _vm_counts)
    monkeypatch.setattr(provision, "components", lambda: {})
    monkeypatch.setattr(provision, "write_settings", lambda *a, counts, **k: got.append(counts))
    monkeypatch.setattr(provision, "write_pin", lambda *a, counts: got.append(counts))
    assert provision.main([command]) == 0
    assert got == [_vm_counts()]


@pytest.mark.parametrize(
    ("counts", "fine"),
    [
        ({"vms": 1, "execution": 2}, True),
        ({"vms": 2, "execution": 2}, False),
        ({"vms": 1, "execution": 0}, False),
        ({"vms": 1, "execution": 10}, False),
        ({"vms": 1, "execution": True}, False),
        ({"vms": 1}, False),
    ],
)
def test_the_settings_count_one_vms_executions_from_1_to_9(counts, fine) -> None:
    if fine:
        assert provision.executions(counts) == counts["execution"]
    else:
        with pytest.raises(provision.Failed):
            provision.executions(counts)


def test_counts_that_are_no_table_fail(tmp_path: Path) -> None:
    path = tmp_path / "caps.toml"
    path.write_text("counts = 1\n")
    with pytest.raises(provision.Failed, match="no table"):
        provision.vm_counts(path)


def test_the_vm_apply_refuses_where_the_release_folders_already_hold_files(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    (root / "usr/local/lib/ithildin").mkdir(parents=True)
    (root / "usr/local/lib/ithildin/left.py").write_text("")
    with pytest.raises(provision.Failed, match="holds files before"):
        provision.install(
            ROOT / "host", "ci", root, lambda *a, **k: subprocess.CompletedProcess(a, 0, "", "")
        )


@pytest.mark.parametrize("environment", sorted(ENVIRONMENTS))
def test_the_drill_reads_every_container_units_writes_and_whether_it_takes_a_number(
    environment: str,
) -> None:
    for container, component in units.container_names(ENVIRONMENTS[environment]).items():
        assert drill.component_of(container) == component, container
        # A numbered container's name without its number, or a plain one's with a number,
        # names no container.
        if container.rsplit("-", 1)[-1].isdigit():
            assert drill.component_of(container.rsplit("-", 1)[0]) is None
        else:
            assert drill.component_of(f"{container}-1") is None
