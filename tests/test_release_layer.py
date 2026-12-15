"""The release's layer: what the image carries, how the VM reads and installs it, and its switch.

runtime/units.py writes the layer, `host/ithildin_provision.py`'s pin step reads and installs
it, and `host/ithildin_host.py`'s failure handler reads its part of the caps table. These tests
hold the lists the three share equal, refuse each malformed layer, and install one into a
folder that stands in for the VM's root. scripts/units_check.py installs and starts it under
real systemd in CI.
"""

from __future__ import annotations

import ast
import importlib.util
import re
import subprocess
import sys
import tomllib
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


def test_only_ci_runs_the_release_layer_so_shadow_and_paper_keep_every_file() -> None:
    assert {name for name, place in ENVIRONMENTS.items() if place.layered} == {"ci"}
    assert deployment.Environment.__dataclass_fields__["layered"].default is False
    for name in ("shadow", "paper"):
        files = units.host_files(ENVIRONMENTS[name])
        assert "systemd/ithildin-supervisor.service" in files
        assert "units.env" not in files
        assert "counts" not in tomllib.loads(files["caps.toml"])
    ci = units.host_files(CI)
    assert not any(name in ci for name in units.release_files() if name.startswith("systemd/"))
    assert "systemd/ithildin-pin.service" in ci and "units.env" in ci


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

    def __init__(self, layer: Path, active: Mapping[str, str] | None = None) -> None:
        self.layer, self.active, self.calls = layer, dict(active or {}), []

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
            names = [a for a in argv[2:] if not a.startswith("--")]
            out = "\n\n".join(
                f"Id={n}\nActiveState={self.active.get(n, 'inactive')}" for n in names
            )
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


def test_the_pin_steps_page_adds_the_broker_step_only_for_a_refused_layer() -> None:
    caps = {"console": "Cancel at the site"}
    said = f"{host.LAYER_REFUSED}{DIGEST}: why. Pin a release"
    assert "Cancel at the site." in host.layer_step(host.PIN_UNIT, said, caps)
    assert host.layer_step(host.PIN_UNIT, "release pin missing", caps) == ""
    assert host.layer_step("ithildin-data@1.service", said, caps) == ""
    assert host.CONSOLE in host.layer_step(host.PIN_UNIT, said, None)


def test_the_start_runs_the_pin_step_to_its_end_before_the_target(tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def runner(argv, *_, **__):  # type: ignore[no-untyped-def]
        calls.append(list(argv))
        code, out = 0, ""
        if argv[:2] == ["systemctl", "is-active"]:
            code = 3
        elif argv[:3] == ["systemctl", "show", "--property=ConsistsOf"]:
            out = "ithildin-supervisor.service\n"
        elif argv[:3] == ["systemctl", "show", "--property=Id"]:
            out = "Id=ithildin-supervisor.service\nActiveState=inactive\n"
        elif argv == ["systemctl", "start", host.PIN_UNIT]:
            code = failing
        return subprocess.CompletedProcess(argv, code, out, "")

    failing = 0
    assert host.start(runner=runner, release_file=tmp_path / "r", alarms=tmp_path / "a") == 0
    pin = calls.index(["systemctl", "start", host.PIN_UNIT])
    assert calls.index(["systemctl", "start", "--no-block", "ithildin.target"]) == pin + 1
    calls.clear()
    failing = 1
    # Its own page says why, so the start pages nothing more and starts nothing.
    assert host.start(runner=runner, release_file=tmp_path / "r", alarms=tmp_path / "a") == 0
    assert ["systemctl", "start", "--no-block", "ithildin.target"] not in calls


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
