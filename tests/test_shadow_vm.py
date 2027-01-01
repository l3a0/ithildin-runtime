"""Shadow's VM agrees with the release's table and the host's units.

`infra/shadow/vm.tf` calls `infra/modules/vm`, which holds the VM. The module's
`tests/vm.tftest.hcl` checks the plan under a mock provider. These cases read the module
and shadow's call of it as text, and hold each value they repeat from elsewhere to its
source. They also run the start-up data's fetch, and the VM image's build and check from
the module's `vm_image.tf`, under bash with stand-ins for the commands that reach out.
"""

from __future__ import annotations

import hashlib
import importlib.util
import os
import re
import shutil
import signal
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import pytest
import yaml

from ithildinruntime.runtime import units
from ithildinruntime.runtime.deployment import ENVIRONMENTS, ready_schedule

ROOT = Path(__file__).resolve().parents[1]
SHADOW = ROOT / "infra" / "shadow"
MODULE = ROOT / "infra" / "modules" / "vm"
CALL = (SHADOW / "vm.tf").read_text()
VM = (MODULE / "vm.tf").read_text()
IMAGE = (MODULE / "vm_image.tf").read_text()
READY = (SHADOW / "session_ready.tf").read_text()
START = (MODULE / "vm_start.sh.tftpl").read_text()
BUILD = (MODULE / "vm_image.sh.tftpl").read_text()
CHECK = (MODULE / "vm_image_check.sh.tftpl").read_text()
DOCUMENT = (MODULE / "vm_image.yml.tftpl").read_text()
MACHINE = tomllib.loads((ROOT / "host" / "shadow" / "machine.toml").read_text())


def local(name: str) -> str:
    # The value a locals block sets, not the template's argument that passes it on.
    found = [
        v
        for v in re.findall(rf'^\s*{name}\s*=\s*"?([^"\n]*)"?\s*$', VM + IMAGE + CALL, re.MULTILINE)
        if not v.startswith(("local.", "var."))
    ]
    assert len(found) == 1, f"the VM's files set {name} {len(found)} times, not once"
    return found[0]


def argument(name: str) -> str:
    """The value shadow's call of the module gives one of its inputs."""
    call = CALL[CALL.index('module "vm" {') :]
    call = call[: call.index("\n}\n")]
    found = re.findall(rf'^\s*{name}\s*=\s*"?([^"\n]*)"?\s*$', call, re.MULTILINE)
    assert len(found) == 1, f"shadow's call gives {name} {len(found)} times, not once"
    return found[0]


def shadows(name: str) -> str:
    """A name the module makes, as shadow's call makes it."""
    value = local(name).replace("${var.name_prefix}", argument("name_prefix"))
    assert "${" not in value, value
    return value


def test_the_group_and_its_hook_are_the_names_the_provisioning_step_reads() -> None:
    assert argument("environment") == "shadow"
    assert shadows("vm_name") == MACHINE["group"]
    assert shadows("vm_hook") == MACHINE["hook"]
    assert "name                 = local.vm_hook" in VM


def test_the_modules_test_runs_with_the_inputs_shadows_call_gives() -> None:
    """The module's tftest pins each resource of shadow's VM, so it plans with shadow's names.

    Shadow's own tftest reads only the module's outputs, so this holds the inputs shadow's
    call gives to what the module's test plans with: the names, the capacity and the hours as
    literals, and the commit, the lake and the host files as shadow's own variables and checkout. An
    input shadow's call changes without the module's test would otherwise leave that test
    checking a VM shadow does not run.
    """
    test = (MODULE / "tests" / "vm.tftest.hcl").read_text()
    block = test[test.index("\nvariables {\n") :]
    block = block[: block.index("\n}\n")]
    for name in ("environment", "name_prefix"):
        found = re.findall(rf'^  {name}\s*=\s*"([^"]*)"$', block, re.MULTILINE)
        assert found == [argument(name)], name
    assert re.findall(r"^  capacity\s*=\s*(\d+)$", block, re.MULTILINE) == [local("vm_capacity")]
    assert argument("capacity") == "local.vm_capacity"
    # Read whole, since `local` reads a value with no quote in it.
    (shadow_hours,) = re.findall(r"^  vm_hours\s*=\s*(.+)$", CALL, re.MULTILINE)
    assert re.findall(r"^  hours\s*=\s*(.+)$", block, re.MULTILINE) == [shadow_hours]
    assert argument("hours") == "local.vm_hours"
    for name in ("host_commit", "lake_bucket", "lake_prefix"):
        assert argument(name) == f"var.{name}", name
    assert argument("host_files") == "local.host_sha256"
    assert len(re.findall(r'^module "\w+" \{', CALL, re.MULTILINE)) == 1


# Each check the module makes on an input, written out. A widened check lets through a value
# the environment's bootstrap or AWS refuses only at the apply, and the module's refusal
# runs each feed one value, which cannot tell every widening apart.
INPUT_CHECKS = {
    "environment": ['can(regex("^[a-z]+$", var.environment))'],
    "name_prefix": ['var.name_prefix == "ithildin-${var.environment}"'],
    "capacity": ["contains([0, 1], var.capacity)"],
    "hours": [
        "var.hours == null ? true : alltrue([for at in [var.hours.start, var.hours.stop] :"
        ' can(regex("^([01][0-9]|2[0-3]):[0-5][0-9]$", at))])',
        "var.hours == null ? true : var.hours.start != var.hours.stop &&"
        " sort([var.hours.start, var.hours.stop])[0] == var.hours.start",
    ],
    "host_files": [
        "length(var.host_files) > 0 && alltrue([for sha in values(var.host_files) :"
        ' can(regex("^[0-9a-f]{64}$", sha))])'
    ],
    "host_commit": ['can(regex("^[0-9a-f]{40}$", var.host_commit))'],
    "lake_bucket": ['can(regex("^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$", var.lake_bucket))'],
    "lake_prefix": ['can(regex("^[a-z0-9][a-z0-9-]*$", var.lake_prefix))'],
}


def conditions(text: str) -> dict[str, list[str]]:
    """Each variable's validation conditions, by the variable's name."""
    blocks = re.findall(r'^variable "(\w+)" \{\n(.*?)^\}', text, re.MULTILINE | re.DOTALL)
    check = re.compile(r"^    condition +=\s*(.+)$", re.MULTILINE)
    return {name: check.findall(body) for name, body in blocks}


def test_the_modules_inputs_are_checked_by_the_conditions_written_here() -> None:
    """Each input's check is exactly the one written here, and shadow's own where it checks.

    The module's tftest has a run per input showing its check refuses a value. This holds
    each check's whole condition, so a check widened in either file fails here. It reads
    every file of the module, and holds each input to the checks listed, each on one line.
    """
    module = conditions("\n".join(p.read_text() for p in sorted(MODULE.glob("*.tf"))))
    assert module == INPUT_CHECKS
    shadow = conditions((SHADOW / "variables.tf").read_text())
    for name, checks in shadow.items():
        if name in INPUT_CHECKS and checks:
            assert checks == INPUT_CHECKS[name], name


# Each resource infra/shadow's root declared for its VM at cd9bebc, before the move. Shadow's
# state holds each at that address wherever the resource exists, and the image build's
# records exist only while no image of the current key does. They are written out rather
# than read from the module, whose names a later change may move.
ROOT_ADDRESSES_BEFORE_THE_MOVE = {
    "aws_autoscaling_group.vm",
    "aws_imagebuilder_component.vm",
    "aws_imagebuilder_distribution_configuration.vm",
    "aws_imagebuilder_image.vm",
    "aws_imagebuilder_image_recipe.vm",
    "aws_imagebuilder_infrastructure_configuration.vm",
    "aws_internet_gateway.vm",
    "aws_launch_template.vm",
    "aws_route_table.vm",
    "aws_route_table_association.vm",
    "aws_security_group.vm",
    "aws_subnet.vm",
    "aws_vpc.vm",
    "aws_vpc_endpoint.s3",
}


def test_shadows_moved_blocks_carry_every_resource_of_its_vm_into_the_module() -> None:
    """Each resource shadow held at its root before the move keeps its place in the state.

    A resource whose moved block is missing or wrong plans a delete at its old address and
    a create in the module. The apply role may delete none of the VM's resources, and
    vm_rollout.py's classify refuses a delete, a replacement or a forget of the VM's
    network, template or group at any address.
    """
    module = "\n".join(p.read_text() for p in sorted(MODULE.glob("*.tf")))
    declared = {f"{k}.{n}" for k, n in re.findall(r'^resource "(\w+)" "(\w+)" \{', module, re.M)}
    moved = re.findall(r"^moved \{\n  from = (\S+)\n  to   = (\S+)\n\}", CALL, re.MULTILINE)
    assert len(moved) == CALL.count("moved {")
    assert {source for source, _ in moved} == ROOT_ADDRESSES_BEFORE_THE_MOVE
    # The group's two timers came after the move, so shadow's root never held them.
    timers = {"aws_autoscaling_schedule.start", "aws_autoscaling_schedule.stop"}
    assert {target.removeprefix("module.vm.") for _, target in moved} == declared - timers
    for source, target in moved:
        assert target == f"module.vm.{source}"


def test_the_hooks_heartbeat_outlasts_the_install_and_every_unit_the_hook_waits_on() -> None:
    """A slow VM that would pass is not abandoned.

    The hook's unit waits on the settings unit, then on the firewall and the clock units,
    which run side by side, so the settings', the longer of those two and the hook's own
    limits add up, after the start-up data's own limit.
    """
    timeouts = units.PROVISION_TIMEOUTS
    firewall, clock = (
        units.host_files(ENVIRONMENTS["shadow"])[f"systemd/ithildin-{name}.service"]
        for name in ("firewall", "clock")
    )
    # Each waits on the settings, and neither on the other.
    for unit, other in ((firewall, "clock"), (clock, "firewall")):
        after = " ".join(line for line in unit.splitlines() if line.startswith("After="))
        assert "ithildin-settings.service" in after and f"ithildin-{other}" not in after
    chain = timeouts["settings"] + max(timeouts["firewall"], timeouts["clock"]) + timeouts["hook"]
    assert chain == 2400
    assert int(local("hook_timeout")) > chain + int(local("install_limit"))
    assert "heartbeat_timeout    = local.hook_timeout" in VM
    assert "exec timeout ${install_limit}" in START


def test_the_session_ready_check_is_due_when_the_release_says() -> None:
    expression, zone = ready_schedule()
    assert f'due_expression       = "{expression}"' in READY
    assert f'due_timezone         = "{zone}"' in READY
    assert 'first_command        = "ithildin status"' in READY


def test_the_start_up_data_installs_every_host_file_the_vm_reads() -> None:
    shadow = sorted(
        str(p.relative_to(ROOT / "host"))
        for p in (ROOT / "host" / "shadow").rglob("*")
        if p.is_file()
    )
    assert shadow, "host/shadow holds no files"
    assert 'concat(["ithildin_host.py", "ithildin_provision.py"]' in CALL
    assert 'fileset("${local.host_root}/shadow", "**")' in CALL
    assert argument("host_files") == "local.host_sha256"
    assert "files         = var.host_files" in VM
    # Each file is checked against its SHA-256 before anything is installed, and the
    # install is the provisioning step's own, which CI's units check runs on host/ci.
    assert 'echo "$sha  $fetched/$path" | sha256sum -c --quiet' in START
    install = 'python3 "$fetched/ithildin_provision.py" install "$fetched" ${environment}'
    assert "environment   = var.environment" in VM
    assert START.count(install) == 1
    assert START.index("sha256sum -c --quiet\ndone") < START.index(install)
    units_check = (ROOT / "scripts" / "units_check.py").read_text()
    assert 'provision.install(ROOT / "host", "ci")' in units_check
    for written in ("/etc/ithildin/provision.toml", "/usr/lib/ithildin/trusted_root.jsonl"):
        assert written in START, written


def test_the_archive_is_read_for_the_parent_images_release() -> None:
    """No codename is written here, so a move of .ubuntu-version moves the archive too."""
    assert 'codename=$(. /etc/os-release && echo "$VERSION_CODENAME")' in BUILD
    suites = [line for line in BUILD.splitlines() if line.startswith("Suites:")]
    assert suites == ["Suites: $codename $codename-updates $codename-security"]


def test_the_start_up_data_reaches_neither_the_archive_nor_githubs_releases() -> None:
    """A VM's first boot needs neither, so neither one's outage stops a rollout."""
    assert "snapshot.ubuntu.com" not in START
    assert "releases/download" not in START
    assert "apt-get" not in START and "dpkg" not in START
    hosts = set(re.findall(r"https://([^/\s\"]+)", START))
    assert hosts == {"raw.githubusercontent.com"}
    # Nor does the template pass it the packages' pins any more.
    start_up = VM[VM.index("start_up = templatefile(") :]
    start_up = start_up[: start_up.index("})")]
    for pin in ("apt_snapshot", "gh_version", "gh_sha256"):
        assert pin not in start_up, pin


def test_the_start_up_data_starts_every_unit_a_boot_wants() -> None:
    wanted = sorted(
        p.name
        for p in (ROOT / "host" / "shadow" / "systemd").iterdir()
        if p.is_file() and "WantedBy=" in p.read_text()
    )
    joined = START.replace("\\\n", " ")
    lines = [line for line in joined.splitlines() if line.startswith("systemctl enable ")]
    # Shadow's evening timer and paper's overnight one are each enabled and started on a line
    # of their own, which the template writes for that environment alone.
    alone = {"shadow": "ithildin-after-sweep.timer", "paper": "ithildin-release-replay.timer"}
    assert lines[1:] == [f"systemctl enable --now {timer}" for timer in alone.values()]
    for environment, timer in alone.items():
        only = f'%{{ if environment == "{environment}" ~}}\n'
        block = START.split(only, 1)[1].split("%{ endif ~}\n", 1)[0]
        assert f"systemctl enable --now {timer}" in block
        assert (ROOT / "host" / environment / "systemd" / timer).is_file()
    lines = lines[:1]
    wanted = [name for name in wanted if name != "ithildin-after-sweep.timer"]
    assert sorted(lines[0].split()[2:]) == wanted
    started = [line for line in joined.splitlines() if line.startswith("systemctl start ")]
    assert len(started) == 1
    assert sorted(w for w in started[0].split()[2:] if not w.startswith("--")) == wanted


def test_gh_has_the_attestation_command() -> None:
    """gh 2.49.0 added `gh attestation`. The release pinned here is newer, and anchors the
    signer's workflow address, read from cli/cli at its tag when it was pinned."""
    version = tuple(int(n) for n in local("gh_version").split("."))
    assert version >= (2, 49, 0)
    assert re.fullmatch(r"[0-9a-f]{64}", local("gh_sha256"))
    assert 'sha256sum -c --quiet\ndpkg -i "$gh_deb"' in BUILD
    assert "gh attestation --help" in CHECK


def test_nothing_upgrades_in_place() -> None:
    assert "snap refresh --hold" in START
    for script in (START, BUILD):
        for unit in ("unattended-upgrades.service", "apt-daily.timer", "apt-daily-upgrade.timer"):
            assert unit in script.split("systemctl disable --now", 1)[1].split("\n", 1)[0]
    # apt reads the archive at one snapshot, over HTTPS.
    snapshot = local("apt_snapshot")
    assert re.fullmatch(r"\d{8}T\d{6}Z", snapshot)
    assert "URIs: https://snapshot.ubuntu.com/ubuntu/${apt_snapshot}" in BUILD


def block(kind: str, name: str) -> str:
    """The text of one resource block in vm.tf, by matching its braces."""
    start = VM.index(f'resource "{kind}" "{name}" {{')
    depth = 0
    for at in range(VM.index("{", start), len(VM)):
        depth += {"{": 1, "}": -1}.get(VM[at], 0)
        if depth == 0:
            return VM[start : at + 1]
    raise AssertionError(f"{kind}.{name} never closes")


def test_the_group_never_writes_its_own_launch_template() -> None:
    """A refresh rolls back only to the version the group named before it started.

    hashicorp/aws 6.73.0 sends a changed template in UpdateAutoScalingGroup before it
    starts a refresh, so the group ignores its template and the job refreshes instead.
    """
    group = block("aws_autoscaling_group", "vm")
    lifecycle = group[group.index("lifecycle {") :]
    assert re.search(r"^\s*ignore_changes\s*=\s*\[launch_template\]\s*$", lifecycle, re.MULTILINE)
    assert "instance_refresh" not in group


def test_the_start_up_data_writes_the_keys_the_provisioning_step_reads() -> None:
    spec = importlib.util.spec_from_file_location(
        "ithildin_provision_vm", ROOT / "host" / "ithildin_provision.py"
    )
    assert spec is not None and spec.loader is not None
    provision = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = provision
    spec.loader.exec_module(provision)
    heredoc = START.split("<<'MACHINE'\n", 1)[1].split("\nMACHINE\n", 1)[0]
    keys = tuple(line.split("=", 1)[0].strip() for line in heredoc.splitlines())
    assert keys == provision.FROM_MACHINE


def test_the_apt_source_names_the_parent_images_codename(tmp_path: Path) -> None:
    """The source is written from the image's os-release, so it moves with the image."""
    stanza = BUILD[BUILD.index("codename=") : BUILD.index("apt-get -o")]
    stanza = stanza[stanza.index("cat >") :]
    os_release = tmp_path / "os-release"
    os_release.write_text('NAME="Ubuntu"\nVERSION_CODENAME=resolute\n')
    sources = tmp_path / "ithildin.sources"
    script = (
        f'codename=$(. {os_release} && echo "$VERSION_CODENAME")\n'
        + stanza.replace("/etc/apt/sources.list.d/ithildin.sources", str(sources))
    ).replace("${apt_snapshot}", "20261130T000000Z")
    done = subprocess.run(["bash", "-e", "-c", script], capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    assert "Suites: resolute resolute-updates resolute-security\n" in sources.read_text()
    # The script reads the same file this test stands in for.
    assert 'codename=$(. /etc/os-release && echo "$VERSION_CODENAME")' in BUILD


@pytest.mark.parametrize("script", [START, BUILD, CHECK], ids=["start", "build", "check"])
def test_each_script_stops_at_its_first_failure(script: str) -> None:
    first = [line for line in script.splitlines() if line and not line.startswith("#")][0]
    assert first == "set -euo pipefail"


# -- the start-up data's fetch and check, run under bash ---------------------------------

FETCH_STEP = "# 3. "
AFTER_INSTALL = "\nrm "


def render(text: str, files: dict[str, str]) -> str:
    """A part of the start-up data, as tofu renders it with vm.tf's arguments."""
    lines = "".join(f"{sha} {path}\n" for path, sha in files.items())
    text = re.sub(r"%\{ for path, sha in files ~\}\n.*?%\{ endfor ~\}\n", lines, text, flags=re.S)
    text = text.replace('${files["ithildin_provision.py"]}', files["ithildin_provision.py"])
    text = text.replace("${group}", shadows("vm_name")).replace("${hook}", shadows("vm_hook"))
    text = text.replace("${environment}", argument("environment"))
    text = text.replace("${install_limit}", "900").replace("${commit}", "c" * 40)
    # Every template argument the part reads is one this render fills.
    assert not re.search(r"(?<!\$)\$\{", text), "the part reads an argument the render left"
    return text.replace("$${", "${")


def render_head(files: dict[str, str]) -> str:
    """The start-up data's lines before its first step: its limit, its traps and its fetch."""
    return render(START[: START.index("# 1. ")], files)


def render_fetch(files: dict[str, str]) -> str:
    """The start-up data's first lines and its fetch-and-install step, as tofu renders them."""
    head = START[: START.index("# 1. ")]
    fetch = START[START.index(FETCH_STEP) :]
    fetch = fetch[: fetch.index(AFTER_INSTALL) + 1]
    return render(head + fetch, files)


def stubs(folder: Path) -> Path:
    """curl writes $BODY wherever -o points, and python3 records its arguments in $LOG."""
    bin_ = folder / "bin"
    bin_.mkdir()
    (bin_ / "curl").write_text(
        '#!/bin/bash\nwhile [ $# -gt 0 ]; do if [ "$1" = -o ]; then out=$2; shift; fi;'
        ' url=$1; shift; done\necho "$url" >> "$LOG"\nprintf \'%s\' "$BODY" > "$out"\n'
    )
    # Each exits with $PY_EXIT or $CAT_EXIT, 0 when unset, so a case can make one fail.
    (bin_ / "python3").write_text(
        '#!/bin/bash\necho "python3 $*" >> "$LOG"\nexit "${PY_EXIT:-0}"\n'
    )
    (bin_ / "systemd-cat").write_text('#!/bin/bash\ncat > /dev/null\nexit "${CAT_EXIT:-0}"\n')
    gnu = subprocess.run(["sha256sum", "--version"], capture_output=True, text=True, check=False)
    if "GNU" not in gnu.stdout:
        # A machine whose sha256sum is not GNU's, such as macOS, gets one that reads
        # `-c --quiet` as GNU's does, and refuses any other arguments, since GNU's
        # without `-c` hashes its input and checks nothing. CI's runner uses its own.
        (bin_ / "sha256sum").write_text(
            f"#!{sys.executable}\nimport hashlib, sys\n"
            "if sys.argv[1:] != ['-c', '--quiet']:\n"
            "    sys.exit(2)\n"
            "for line in sys.stdin:\n"
            "    sha, path = line.split(maxsplit=1)\n"
            "    if hashlib.sha256(open(path.strip(), 'rb').read()).hexdigest() != sha:\n"
            "        print(path.strip() + ': FAILED', file=sys.stderr)\n"
            "        sys.exit(1)\n"
        )
    for stub in bin_.iterdir():
        stub.chmod(0o755)
    return bin_


@pytest.mark.parametrize("matches", [True, False])
def test_a_host_file_whose_sha256_differs_stops_the_start_up_before_anything_installs(
    tmp_path: Path, matches: bool
) -> None:
    if shutil.which("sha256sum") is None:
        pytest.skip("this machine has no sha256sum")
    body = "the file's bytes"
    sha = hashlib.sha256((body if matches else "other bytes").encode()).hexdigest()
    script = tmp_path / "start.sh"
    script.write_text(
        render_fetch(
            {"ithildin_host.py": sha, "ithildin_provision.py": sha, "shadow/machine.toml": sha}
        )
    )
    log = tmp_path / "log"
    env = {
        "PATH": f"{stubs(tmp_path)}:/usr/bin:/bin:/sbin",
        "ITHILDIN_BOUNDED": "1",
        "LOG": str(log),
        "BODY": body,
        "TMPDIR": str(tmp_path),
    }
    done = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True)
    ran = log.read_text().splitlines()
    # Each file comes from GitHub at the one commit the apply passed.
    fetched = [line for line in ran if line.startswith("https://")]
    assert fetched and all(f"/ithildin-runtime/{'c' * 40}/host/" in u for u in fetched)
    installed = [line for line in ran if line.startswith("python3")]
    if matches:
        assert done.returncode == 0, done.stderr
        assert len(installed) == 1 and installed[0].endswith(" shadow")
    else:
        assert done.returncode != 0
        assert installed == []
        assert len(fetched) == 1, "the script went on past a file that failed its check"


# -- the VM image's build and check, run under bash ---------------------------------------

PINS = {
    "apt_snapshot": local("apt_snapshot"),
    "gh_version": local("gh_version"),
    "gh_sha256": local("gh_sha256"),
}


def render_image(template: str, values: dict[str, str]) -> str:
    """A template with only plain ${name} references, as tofu's templatefile renders it."""
    for name, value in values.items():
        template = template.replace("${" + name + "}", value)
    assert not re.search(r"(?<!\$)\$\{", template.replace("$${", "")), "a reference is left"
    return template.replace("$${", "${")


def document(build: str, check: str) -> dict:
    """The component's document, rendered as templatefile renders vm_image.yml.tftpl."""

    def indent(n: int, text: str) -> str:
        return text.replace("\n", "\n" + " " * n)

    text = DOCUMENT.replace("${name}", "ithildin-shadow-vm")
    text = text.replace("${indent(14, chomp(build))}", indent(14, build.rstrip("\n")))
    text = text.replace("${indent(14, chomp(check))}", indent(14, check.rstrip("\n")))
    assert "${indent" not in text
    return yaml.safe_load(text)


def test_the_components_steps_are_the_build_then_the_check_byte_for_byte() -> None:
    build = render_image(BUILD, PINS)
    check = render_image(CHECK, {"gh_version": PINS["gh_version"]})
    doc = document(build, check)
    assert [p["name"] for p in doc["phases"]] == ["build", "validate"]
    steps = [s for p in doc["phases"] for s in p["steps"]]
    assert [s["action"] for s in steps] == ["ExecuteBash", "ExecuteBash"]
    # A block scalar keeps every line of each script, its heredoc's unindented lines included.
    assert [s["inputs"]["commands"] for s in steps] == [[build], [check]]
    assert "\nTypes: deb\nURIs: https://snapshot.ubuntu.com/ubuntu/" in build


def test_the_images_key_covers_every_input_of_the_build() -> None:
    """A move of the snapshot, gh, a script or Canonical's image makes a new key, so a new
    image, and a change to host/ alone moves none of them. The key leaves out the component's
    document as rendered, which opens with the environment's name, and takes its template
    instead, so paper's key is shadow's and a change to the document's steps makes a new key."""
    flat = re.sub(r"\s+", " ", IMAGE)
    assert (
        "image_key = substr(sha256(jsonencode([ local.parent_image,"
        ' file("${path.module}/vm_image.yml.tftpl"), local.image_build, local.image_check,'
        " ])), 0, 16)" in flat
    )
    assert "environment" not in flat.split("image_key = ", 1)[1].split("image_name = ", 1)[0]
    for name in ("apt_snapshot", "gh_version", "gh_sha256"):
        assert f"{name} = local.{name}" in flat
    assert "build = local.image_build check = local.image_check" in flat
    assert "host" not in IMAGE[IMAGE.index("locals {") : IMAGE.index('data "aws_ami_ids"')]


def image_block(kind: str) -> str:
    start = IMAGE.index(f'resource "{kind}" "vm" {{')
    depth = 0
    for at in range(IMAGE.index("{", start), len(IMAGE)):
        depth += {"{": 1, "}": -1}.get(IMAGE[at], 0)
        if depth == 0:
            return IMAGE[start : at + 1]
    raise AssertionError(f"{kind}.vm never closes")


@pytest.mark.parametrize(
    "kind",
    [
        "aws_imagebuilder_infrastructure_configuration",
        "aws_imagebuilder_component",
        "aws_imagebuilder_image_recipe",
        "aws_imagebuilder_distribution_configuration",
        "aws_imagebuilder_image",
    ],
)
def test_each_record_of_a_build_is_made_only_when_no_image_exists_and_never_deleted(
    kind: str,
) -> None:
    """The apply role deletes nothing, and an earlier image must outlive its records."""
    found = image_block(kind)
    assert "count = local.image_built ? 0 : 1" in found
    assert re.search(r"lifecycle \{\n\s+destroy = false\n", found)


def build_stubs(folder: Path) -> Path:
    """apt-get, dpkg, systemctl and docker record their arguments in $LOG, as curl does."""
    bin_ = stubs(folder)
    record = '#!/bin/bash\necho "$(basename "$0") $*" >> "$LOG"\n'
    for name in ("apt-get", "dpkg", "systemctl", "docker"):
        (bin_ / name).write_text(record)
    for stub in bin_.iterdir():
        stub.chmod(0o755)
    return bin_


def run_build(
    tmp_path: Path, sha: str, body: str
) -> tuple[subprocess.CompletedProcess, list[str], Path]:
    """The build under bash, on an /etc that holds Ubuntu's own sources, with stubs for apt,
    dpkg, systemctl, docker and curl. It returns the run, what the stubs ran, and the /etc."""
    etc = tmp_path / "etc"
    (etc / "apt" / "sources.list.d").mkdir(parents=True)
    (etc / "apt" / "sources.list.d" / "ubuntu.sources").write_text("Types: deb\n")
    (etc / "apt" / "sources.list.d" / "other.list").write_text("deb http://example.com x main\n")
    (etc / "apt" / "sources.list").write_text("deb http://archive.ubuntu.com/ubuntu x main\n")
    (etc / "os-release").write_text('NAME="Ubuntu"\nVERSION_CODENAME=resolute\n')
    script = tmp_path / "build.sh"
    script.write_text(render_image(BUILD, {**PINS, "gh_sha256": sha}).replace("/etc/", f"{etc}/"))
    log = tmp_path / "log"
    env = {
        "PATH": f"{build_stubs(tmp_path)}:/usr/bin:/bin:/sbin",
        "LOG": str(log),
        "BODY": body,
        "TMPDIR": str(tmp_path),
    }
    done = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True)
    return done, log.read_text().splitlines(), etc


@pytest.mark.parametrize("matches", [True, False])
def test_a_gh_package_whose_sha256_differs_stops_the_build_before_it_installs(
    tmp_path: Path, matches: bool
) -> None:
    if shutil.which("sha256sum") is None:
        pytest.skip("this machine has no sha256sum")
    body = "gh's package"
    sha = hashlib.sha256((body if matches else "other bytes").encode()).hexdigest()
    done, ran, _ = run_build(tmp_path, sha, body)
    assert any(r.startswith("apt-get") and r.endswith(" docker.io") for r in ran)
    fetched = [line for line in ran if line.startswith("https://")]
    assert fetched == [
        f"https://github.com/cli/cli/releases/download/v{PINS['gh_version']}/"
        f"gh_{PINS['gh_version']}_linux_arm64.deb"
    ]
    installed = [line for line in ran if line.startswith("dpkg")]
    if matches:
        assert done.returncode == 0, done.stderr
        assert len(installed) == 1 and installed[0].startswith("dpkg -i ")
    else:
        assert done.returncode != 0
        assert installed == []


def test_the_build_leaves_one_apt_source_the_snapshot_signed_by_ubuntu(tmp_path: Path) -> None:
    if shutil.which("sha256sum") is None:
        pytest.skip("this machine has no sha256sum")
    body = "gh's package"
    done, _, etc = run_build(tmp_path, hashlib.sha256(body.encode()).hexdigest(), body)
    assert done.returncode == 0, done.stderr
    # Docker comes from the archive, through the one source the build writes.
    assert [p.name for p in (etc / "apt" / "sources.list.d").iterdir()] == ["ithildin.sources"]
    assert not (etc / "apt" / "sources.list").exists()
    # The whole stanza: the snapshot over HTTPS, checked against Ubuntu's own key, and no
    # line that would let apt skip that check.
    assert (etc / "apt" / "sources.list.d" / "ithildin.sources").read_text() == (
        f"Types: deb\nURIs: https://snapshot.ubuntu.com/ubuntu/{PINS['apt_snapshot']}\n"
        "Suites: resolute resolute-updates resolute-security\n"
        "Components: main universe\n"
        "Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg\n"
    )


@pytest.mark.parametrize(
    ("fault", "passes"),
    [
        (None, True),
        ("another gh", False),
        ("another source", False),
        ("the old source list", False),
        ("unattended-upgrades.service", False),
        ("apt-daily.timer", False),
        ("apt-daily-upgrade.timer", False),
        ("docker off", False),
        ("no docker", False),
        ("no attestation", False),
    ],
)
def test_the_check_refuses_an_image_that_is_not_what_the_build_pins(
    tmp_path: Path, fault: str | None, passes: bool
) -> None:
    etc = tmp_path / "etc"
    sources = etc / "apt" / "sources.list.d"
    sources.mkdir(parents=True)
    (sources / "ithildin.sources").write_text("Types: deb\n")
    if fault == "another source":
        # A name no check would spell out, so only a check of the whole listing refuses it.
        (sources / "other.list").write_text("deb http://example.com x main\n")
    if fault == "the old source list":
        (etc / "apt" / "sources.list").write_text("deb http://archive.ubuntu.com/ubuntu x main\n")
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    version = "2.0.0" if fault == "another gh" else PINS["gh_version"]
    # The stub answers only the query the check makes, so a wrong format, or a template whose
    # escaped $${ the render left, reads as a wrong version.
    (bin_ / "dpkg-query").write_text(
        "#!/bin/bash\n"
        '[ "$#" = 3 ] && [ "$1" = -W ] && [ "$2" = "-f=\\${Version}" ] && [ "$3" = gh ] || exit 1\n'
        f"printf '%s' '{version}'\n"
    )
    # The gh, docker and systemctl stubs, like dpkg-query's, answer only the calls the check
    # makes, so a check that asks something else fails the test. The timers' query sits in an
    # if, so the timer cases catch a change to it, and the closing line's check catches one to
    # the docker --version it prints.
    (bin_ / "gh").write_text(
        '#!/bin/bash\n[ "$*" = "attestation --help" ] || exit 1\n'
        f"exit {1 if fault == 'no attestation' else 0}\n"
    )
    # A runner may hold its own docker, so a missing one is a stub that fails as bash does.
    (bin_ / "docker").write_text(
        "#!/bin/bash\nexit 127\n"
        if fault == "no docker"
        else "#!/bin/bash\n[ \"$*\" = --version ] || exit 1\necho 'Docker 28'\n"
    )
    timers = ("unattended-upgrades.service", "apt-daily.timer", "apt-daily-upgrade.timer")
    enabled = {"docker off": ""}.get(
        fault, f"docker.service {fault}" if fault in timers else "docker.service"
    )
    # is-enabled answers 0 when any unit named is enabled, as systemd's does.
    (bin_ / "systemctl").write_text(
        '#!/bin/bash\n[ "$1 $2" = "is-enabled --quiet" ] || exit 1\nshift 2\n'
        f'for unit in "$@"; do for on in {enabled}; do [ "$unit" = "$on" ] && exit 0; done; done\n'
        "exit 1\n"
    )
    for stub in bin_.iterdir():
        stub.chmod(0o755)
    script = tmp_path / "check.sh"
    script.write_text(
        render_image(CHECK, {"gh_version": PINS["gh_version"]}).replace("/etc/", f"{etc}/")
    )
    env = {"PATH": f"{bin_}:/usr/bin:/bin"}
    # bash -x traces each command, so a fault is held to the check it names, not only to a
    # failure somewhere.
    done = subprocess.run(["bash", "-x", str(script)], env=env, capture_output=True, text=True)
    assert (done.returncode == 0) == passes, done.stderr
    if passes:
        assert f"the image holds Docker 28 and gh {PINS['gh_version']}" in done.stdout
        return
    # The last traced command runs to the end of stderr, because bash 3.2 traces a value
    # that holds a line break across two lines where bash 5 writes $'...\n...' on one.
    lines = done.stderr.splitlines()
    start = max(i for i, line in enumerate(lines) if line.startswith("+"))
    last = "\n".join(lines[start:])
    if fault in timers:
        # A line of its own, since bash's trace of the echo also holds the words.
        assert "an automatic upgrade is still enabled" in done.stderr.splitlines()
    else:
        refused_by = {
            "another gh": "+ test 2.0.0 = ",
            "another source": "other.list",
            "the old source list": "+ test '!' -e ",
            "docker off": "+ systemctl is-enabled --quiet docker.service",
            "no docker": "+ docker --version",
            "no attestation": "+ gh attestation --help",
        }[fault]
        assert refused_by in last, done.stderr


def test_the_apply_job_outlasts_a_build_and_the_rollouts_wait() -> None:
    """A move of the image's inputs builds before the rollout, in the same job, so the job's
    limit covers the build's wait, the rollout's wait and the steps before them. Those steps get
    the same 30 minutes that tests/test_vm_rollout.py's test_the_job_outlasts_the_rollouts_wait
    allows them, so the two tests agree."""
    infra = yaml.safe_load((ROOT / ".github" / "workflows" / "infra.yml").read_text())
    job = infra["jobs"]["apply-shadow"]
    build = int(re.search(r'create = "(\d+)m"', IMAGE).group(1)) * 60
    vm = (MODULE / "vm.tf").read_text()
    hook = int(re.search(r"^\s*hook_timeout\s*=\s*(\d+)$", vm, re.MULTILINE).group(1))
    assert job["timeout-minutes"] * 60 > build + hook + 900 + 30 * 60


def test_the_template_is_handed_the_group_and_the_hook_its_traps_abandon() -> None:
    assert "group         = local.vm_name" in VM
    assert "hook          = local.vm_hook" in VM
    # The names shadow's call makes are the ones the provisioning step completes the hook on.
    assert (shadows("vm_name"), shadows("vm_hook")) == (MACHINE["group"], MACHINE["hook"])


PROVISION_BODY = "the provisioning script's bytes"


def head_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    if shutil.which("sha256sum") is None:
        pytest.skip("this machine has no sha256sum")
    return {
        "PATH": f"{stubs(tmp_path)}:/usr/bin:/bin:/sbin",
        "ITHILDIN_BOUNDED": "1",
        "LOG": str(tmp_path / "log"),
        "BODY": PROVISION_BODY,
        "TMPDIR": str(tmp_path),
        **extra,
    }


def write_head(tmp_path: Path, then: str, matches: bool = True) -> Path:
    """The start-up data's head and then `then`, with the provisioning script's SHA-256."""
    sha = hashlib.sha256((PROVISION_BODY if matches else "other bytes").encode()).hexdigest()
    script = tmp_path / "start.sh"
    script.write_text(render_head({"ithildin_provision.py": sha}) + then)
    (tmp_path / "log").touch()
    return script


def run_head(
    tmp_path: Path, then: str, matches: bool = True, **extra: str
) -> tuple[int, list[str], str]:
    """Run the start-up data's head and then `then`, with curl, python3 and sha256sum stubbed."""
    env = head_env(tmp_path, **extra)
    script = write_head(tmp_path, then, matches)
    done = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True)
    return done.returncode, (tmp_path / "log").read_text().splitlines(), done.stdout


def abandons(ran: list[str]) -> list[str]:
    return [line for line in ran if line.startswith("python3")]


ABANDON = f"abandon --group {MACHINE['group']} --hook {MACHINE['hook']}"


@pytest.mark.parametrize("cat_exit", ["0", "1"])
def test_a_failure_after_the_fetch_abandons_the_launch_hook_with_the_checked_script(
    tmp_path: Path, cat_exit: str
) -> None:
    """A journal that refuses the log line still lets the trap abandon."""
    then = 'say "a later step"\nfalse\nsay "past the failure"\n'
    code, ran, said = run_head(tmp_path, then, CAT_EXIT=cat_exit)
    assert code != 0
    [called] = abandons(ran)
    script = Path(called.split()[1])
    assert called == f"python3 {script} {ABANDON}"
    # The script the trap runs is the one fetched from the commit and checked, in a folder
    # of its own under the temporary folder that only its owner opens.
    assert script.read_text() == PROVISION_BODY
    assert script.parent.parent == tmp_path
    assert script.parent.stat().st_mode & 0o777 == 0o700
    assert ran[0] == (
        f"https://raw.githubusercontent.com/l3a0/ithildin-runtime/{'c' * 40}"
        "/host/ithildin_provision.py"
    )
    # The line the trap logs is the failing command's.
    failing = len(render_head({"ithildin_provision.py": "0" * 64}).splitlines()) + 2
    assert said.splitlines()[-1] == f"ithildin-start: failed at line {failing}"
    assert "past the failure" not in said


def test_the_provisioning_script_is_fetched_with_retries() -> None:
    fetch = [line for line in START.splitlines() if "/host/ithildin_provision.py" in line]
    assert len(fetch) == 1 and fetch[0].startswith("curl -fsSL --retry 3 ")


def test_a_start_up_past_its_limit_abandons_the_launch_hook(tmp_path: Path) -> None:
    """timeout signals the script's whole process group while a step runs, as GNU's does."""
    env = head_env(tmp_path)
    # The step says it is running from its own process, which then becomes the sleep, so the
    # signal never lands before the step exists to receive it.
    up = tmp_path / "up"
    script = write_head(tmp_path, f"bash -c 'echo up > {up}; exec sleep 30'\n")
    out = tmp_path / "out"
    began = time.monotonic()
    with out.open("w") as sink:
        proc = subprocess.Popen(["bash", str(script)], env=env, stdout=sink, start_new_session=True)
        try:
            while not up.exists():
                assert proc.poll() is None and time.monotonic() - began < 10, out.read_text()
                time.sleep(0.05)
            signalled = time.monotonic()
            os.killpg(proc.pid, signal.SIGTERM)
            code = proc.wait(timeout=10)
            waited = time.monotonic() - signalled
        finally:
            # Nothing the test started outlives it, whatever failed.
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
    assert code == 124
    assert waited < 5, "the trap waited for the step to end"
    ran = (tmp_path / "log").read_text().splitlines()
    assert [line.split(" ", 2)[2] for line in abandons(ran)] == [ABANDON]
    assert out.read_text().splitlines()[-1] == "ithildin-start: ran past its limit of 900 seconds"


@pytest.mark.parametrize(("then", "expected"), [("false\n", 1), ("kill -TERM $$\nsleep 5\n", 124)])
def test_an_abandon_that_fails_leaves_the_exit_the_failure_gives(
    tmp_path: Path, then: str, expected: int
) -> None:
    code, ran, _ = run_head(tmp_path, then, PY_EXIT="1")
    assert code == expected
    assert len(abandons(ran)) == 1


def test_a_start_up_that_passes_abandons_nothing(tmp_path: Path) -> None:
    code, ran, _ = run_head(tmp_path, 'say "every step passed"\n')
    assert code == 0
    assert abandons(ran) == []


def test_a_provisioning_script_that_fails_its_check_is_never_run(tmp_path: Path) -> None:
    """The fetch's own failure leaves the hook to its heartbeat rather than run that file."""
    code, ran, said = run_head(tmp_path, 'say "past the check"\n', matches=False)
    assert code != 0
    assert abandons(ran) == []
    assert "past the check" not in said


def test_once_the_units_hold_the_hook_the_start_up_data_abandons_nothing() -> None:
    lines = START.splitlines()
    started = max(i for i, line in enumerate(lines) if "ithildin-hook.service" in line)
    cleared = lines.index("trap - ERR TERM")
    # The trap is cleared after the last line that starts the units, and nothing but the
    # last log line follows it.
    assert started < cleared
    assert [line for line in lines[cleared + 1 :] if not line.startswith("#")] == [
        'say "started the units a boot starts"'
    ]


@pytest.mark.parametrize("missing", [None, "docker", "gh"])
def test_the_start_up_stops_on_an_image_without_docker_or_gh(
    tmp_path: Path, missing: str | None
) -> None:
    """Step 2 stops an image that is not the baked one before step 3 fetches anything, and
    abandons the launch hook, which its explicit exit would not reach through the ERR trap."""
    step = START[START.index("# 2. ") : START.index(FETCH_STEP)]
    env = head_env(tmp_path)
    script = write_head(tmp_path, step + 'echo "reached step 3"\n')
    bin_ = tmp_path / "bin"
    for name in ("docker", "gh"):
        if name != missing:
            # Each answers only --version, the one call step 2 makes of it.
            (bin_ / name).write_text(
                f"#!/bin/bash\n[ \"$*\" = --version ] || exit 1\necho '{name} version 1'\n"
            )
            (bin_ / name).chmod(0o755)
    for tool in ("sed", "cat", "mktemp", "mv", "sha256sum"):
        if not (bin_ / tool).exists():
            (bin_ / tool).symlink_to(shutil.which(tool) or f"/bin/{tool}")
    # PATH holds the stubs alone, so a runner's own docker or gh is out of reach.
    env["PATH"] = str(bin_)
    bash = shutil.which("bash") or "/bin/bash"
    done = subprocess.run([bash, str(script)], env=env, capture_output=True, text=True)
    ran = (tmp_path / "log").read_text().splitlines()
    if missing is None:
        assert done.returncode == 0, done.stderr
        assert "reached step 3" in done.stdout
        assert "the image holds docker version 1 and gh version 1" in done.stdout
        assert abandons(ran) == []
    else:
        assert done.returncode != 0
        assert "reached step 3" not in done.stdout
        assert "lacks docker or gh" in done.stdout
        assert [line.split(" ", 2)[2] for line in abandons(ran)] == [ABANDON]
