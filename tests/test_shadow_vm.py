"""Shadow's VM, `infra/shadow/vm.tf`, agrees with the release's table and the host's units.

`infra/shadow/tests/shadow.tftest.hcl` checks the plan under a mock provider. These cases
read the configuration as text and hold each value it repeats from elsewhere to its source.
They also run the start-up data's fetch, and the VM image's build and check from
`infra/shadow/vm_image.tf`, under bash with stand-ins for the commands that reach out.
"""

from __future__ import annotations

import hashlib
import importlib.util
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

from ithildinruntime.runtime import units
from ithildinruntime.runtime.deployment import ENVIRONMENTS, ready_schedule

ROOT = Path(__file__).resolve().parents[1]
SHADOW = ROOT / "infra" / "shadow"
VM = (SHADOW / "vm.tf").read_text()
IMAGE = (SHADOW / "vm_image.tf").read_text()
READY = (SHADOW / "session_ready.tf").read_text()
START = (SHADOW / "vm_start.sh.tftpl").read_text()
BUILD = (SHADOW / "vm_image.sh.tftpl").read_text()
CHECK = (SHADOW / "vm_image_check.sh.tftpl").read_text()
DOCUMENT = (SHADOW / "vm_image.yml.tftpl").read_text()
MACHINE = tomllib.loads((ROOT / "host" / "shadow" / "machine.toml").read_text())


def local(name: str) -> str:
    # The value a locals block sets, not the template's argument that passes it on.
    found = [
        v
        for v in re.findall(rf'^\s*{name}\s*=\s*"?([^"\n]*)"?\s*$', VM + IMAGE, re.MULTILINE)
        if not v.startswith(("local.", "var."))
    ]
    assert len(found) == 1, f"vm.tf and vm_image.tf set {name} {len(found)} times, not once"
    return found[0]


def test_the_group_and_its_hook_are_the_names_the_provisioning_step_reads() -> None:
    assert local("vm_name") == MACHINE["group"]
    assert local("vm_hook") == MACHINE["hook"]
    assert "name                 = local.vm_hook" in VM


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
    assert 'concat(["ithildin_host.py", "ithildin_provision.py"]' in VM
    assert 'fileset("${local.host_root}/shadow", "**")' in VM
    # Each file is checked against its SHA-256 before anything is installed, and the
    # install is the provisioning step's own, which CI's units check runs on host/ci.
    assert 'echo "$sha  $fetched/$path" | sha256sum -c --quiet' in START
    install = 'python3 "$fetched/ithildin_provision.py" install "$fetched" shadow'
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
    assert len(lines) == 1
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


def render_fetch(files: dict[str, str]) -> str:
    """The start-up data's first lines and its fetch-and-install step, as tofu renders them."""
    head = START[: START.index("# 1. ")]
    fetch = START[START.index(FETCH_STEP) :]
    fetch = fetch[: fetch.index(AFTER_INSTALL) + 1]
    lines = "".join(f"{sha} {path}\n" for path, sha in files.items())
    text = re.sub(
        r"%\{ for path, sha in files ~\}\n.*?%\{ endfor ~\}\n", lines, head + fetch, flags=re.S
    )
    text = text.replace("${install_limit}", "900").replace("${commit}", "c" * 40)
    return text.replace("$${", "${")


def stubs(folder: Path) -> Path:
    """curl writes $BODY wherever -o points, and python3 records its arguments in $LOG."""
    bin_ = folder / "bin"
    bin_.mkdir()
    (bin_ / "curl").write_text(
        '#!/bin/bash\nwhile [ $# -gt 0 ]; do if [ "$1" = -o ]; then out=$2; shift; fi;'
        ' url=$1; shift; done\necho "$url" >> "$LOG"\nprintf \'%s\' "$BODY" > "$out"\n'
    )
    (bin_ / "python3").write_text('#!/bin/bash\necho "python3 $*" >> "$LOG"\n')
    (bin_ / "systemd-cat").write_text("#!/bin/bash\ncat > /dev/null\n")
    gnu = subprocess.run(["sha256sum", "--version"], capture_output=True, text=True, check=False)
    if "GNU" not in gnu.stdout:
        # A machine whose sha256sum is not GNU's, such as macOS, gets one that reads
        # `-c --quiet` as GNU's does. CI's runner uses its own.
        (bin_ / "sha256sum").write_text(
            f"#!{sys.executable}\nimport hashlib, sys\n"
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
    script.write_text(render_fetch({"ithildin_host.py": sha, "shadow/machine.toml": sha}))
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


@pytest.mark.parametrize("missing", [None, "docker", "gh"])
def test_the_start_up_stops_on_an_image_without_docker_or_gh(
    tmp_path: Path, missing: str | None
) -> None:
    """Step 2 stops an image that is not the baked one before step 3 fetches anything."""
    head = START[: START.index("# 1. ")]
    step = START[START.index("# 2. ") : START.index(FETCH_STEP)]
    script = tmp_path / "start.sh"
    text = (head + step + 'echo "reached step 3"\n').replace("${install_limit}", "900")
    # As tofu renders it, so an escaped reference runs as bash reads it on the VM.
    script.write_text(text.replace("$${", "${"))
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "systemd-cat").write_text("#!/bin/bash\ncat > /dev/null\n")
    for name in ("docker", "gh"):
        if name != missing:
            (bin_ / name).write_text(f"#!/bin/bash\necho '{name} version 1'\n")
    for stub in bin_.iterdir():
        stub.chmod(0o755)
    for tool in ("sed", "cat"):
        (bin_ / tool).symlink_to(shutil.which(tool) or f"/bin/{tool}")
    # PATH holds the stubs alone, so a runner's own docker or gh is out of reach.
    env = {"PATH": str(bin_), "ITHILDIN_BOUNDED": "1"}
    bash = shutil.which("bash") or "/bin/bash"
    done = subprocess.run([bash, str(script)], env=env, capture_output=True, text=True)
    if missing is None:
        assert done.returncode == 0, done.stderr
        assert "reached step 3" in done.stdout
    else:
        assert done.returncode != 0
        assert "reached step 3" not in done.stdout
        assert "lacks docker or gh" in done.stdout


# -- the VM image's build and check, run under bash ---------------------------------------

PINS = {
    "apt_snapshot": local("apt_snapshot"),
    "gh_version": local("gh_version"),
    "gh_sha256": local("gh_sha256"),
}


def render(template: str, values: dict[str, str]) -> str:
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
    build = render(BUILD, PINS)
    check = render(CHECK, {"gh_version": PINS["gh_version"]})
    doc = document(build, check)
    assert [p["name"] for p in doc["phases"]] == ["build", "validate"]
    steps = [s for p in doc["phases"] for s in p["steps"]]
    assert [s["action"] for s in steps] == ["ExecuteBash", "ExecuteBash"]
    # A block scalar keeps every line of each script, its heredoc's unindented lines included.
    assert [s["inputs"]["commands"] for s in steps] == [[build], [check]]
    assert "\nTypes: deb\nURIs: https://snapshot.ubuntu.com/ubuntu/" in build


def test_the_images_key_covers_every_input_of_the_build() -> None:
    """A move of the snapshot, gh, a script or Canonical's image makes a new key, so a new
    image, and a change to host/ alone moves none of them."""
    flat = re.sub(r"\s+", " ", IMAGE)
    assert (
        "image_key = substr(sha256(jsonencode([local.parent_image, local.image_document])), 0, 16)"
        in flat
    )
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
    script.write_text(render(BUILD, {**PINS, "gh_sha256": sha}).replace("/etc/", f"{etc}/"))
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
        (sources / "ubuntu.sources").write_text("Types: deb\n")
    if fault == "the old source list":
        (etc / "apt" / "sources.list").write_text("deb http://archive.ubuntu.com/ubuntu x main\n")
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    version = "2.0.0" if fault == "another gh" else PINS["gh_version"]
    (bin_ / "dpkg-query").write_text(f"#!/bin/bash\nprintf '%s' '{version}'\n")
    (bin_ / "gh").write_text(f"#!/bin/bash\nexit {1 if fault == 'no attestation' else 0}\n")
    # A runner may hold its own docker, so a missing one is a stub that fails as bash does.
    (bin_ / "docker").write_text(
        "#!/bin/bash\nexit 127\n" if fault == "no docker" else "#!/bin/bash\necho 'Docker 28'\n"
    )
    timers = ("unattended-upgrades.service", "apt-daily.timer", "apt-daily-upgrade.timer")
    enabled = {"docker off": ""}.get(
        fault, f"docker.service {fault}" if fault in timers else "docker.service"
    )
    # is-enabled answers 0 when any unit named is enabled, as systemd's does.
    (bin_ / "systemctl").write_text(
        "#!/bin/bash\n"
        f'for unit in "$@"; do for on in {enabled}; do [ "$unit" = "$on" ] && exit 0; done; done\n'
        "exit 1\n"
    )
    for stub in bin_.iterdir():
        stub.chmod(0o755)
    script = tmp_path / "check.sh"
    script.write_text(render(CHECK, {"gh_version": PINS["gh_version"]}).replace("/etc/", f"{etc}/"))
    env = {"PATH": f"{bin_}:/usr/bin:/bin"}
    done = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True)
    assert (done.returncode == 0) == passes, done.stderr


def test_the_apply_job_outlasts_a_build_and_the_rollouts_wait() -> None:
    """A move of the image's inputs builds before the rollout, in the same job, so the job's
    limit covers the build's wait, the rollout's wait and the steps before them. Those steps get
    the same 30 minutes that tests/test_vm_rollout.py's test_the_job_outlasts_the_rollouts_wait
    allows them, so the two tests agree."""
    infra = yaml.safe_load((ROOT / ".github" / "workflows" / "infra.yml").read_text())
    job = infra["jobs"]["apply-shadow"]
    build = int(re.search(r'create = "(\d+)m"', IMAGE).group(1)) * 60
    vm = (SHADOW / "vm.tf").read_text()
    hook = int(re.search(r"^\s*hook_timeout\s*=\s*(\d+)$", vm, re.MULTILINE).group(1))
    assert job["timeout-minutes"] * 60 > build + hook + 900 + 30 * 60
