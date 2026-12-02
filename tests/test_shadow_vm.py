"""Shadow's VM, `infra/shadow/vm.tf`, agrees with the release's table and the host's units.

`infra/shadow/tests/shadow.tftest.hcl` checks the plan under a mock provider. These cases
read the configuration as text and hold each value it repeats from elsewhere to its source.
"""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

from ithildinruntime.runtime import units
from ithildinruntime.runtime.deployment import ready_schedule

ROOT = Path(__file__).resolve().parents[1]
VM = (ROOT / "infra" / "shadow" / "vm.tf").read_text()
MAIN = (ROOT / "infra" / "shadow" / "main.tf").read_text()
START = (ROOT / "infra" / "shadow" / "vm_start.sh.tftpl").read_text()
MACHINE = tomllib.loads((ROOT / "host" / "shadow" / "machine.toml").read_text())


def local(name: str) -> str:
    # The value the locals block sets, not the template's argument that passes it on.
    found = [
        v
        for v in re.findall(rf'^\s*{name}\s*=\s*"?([^"\n]*)"?\s*$', VM, re.MULTILINE)
        if not v.startswith(("local.", "var."))
    ]
    assert len(found) == 1, f"vm.tf sets {name} {len(found)} times, not once"
    return found[0]


def test_the_group_and_its_hook_are_the_names_the_provisioning_step_reads() -> None:
    assert local("vm_name") == MACHINE["group"]
    assert local("vm_hook") == MACHINE["hook"]
    assert "name                 = local.vm_hook" in VM


def test_the_hooks_heartbeat_outlasts_the_install_and_every_unit_the_hook_waits_on() -> None:
    """A slow VM that would pass is not abandoned.

    The hook's unit waits on the settings and the firewall units, one after another, so
    their limits add up, after the start-up data's own limit.
    """
    chain = sum(units.PROVISION_TIMEOUTS[u] for u in ("settings", "firewall", "hook"))
    assert chain == 2400
    assert int(local("hook_timeout")) > chain + int(local("install_limit"))
    assert "heartbeat_timeout    = local.hook_timeout" in VM
    assert "exec timeout ${install_limit}" in START


def test_the_session_ready_check_is_due_when_the_release_says() -> None:
    expression, zone = ready_schedule()
    assert f'due_expression       = "{expression}"' in MAIN
    assert f'due_timezone         = "{zone}"' in MAIN
    assert 'first_command        = "ithildin status"' in MAIN


def test_the_start_up_data_installs_every_host_file_the_vm_reads() -> None:
    shadow = sorted(
        str(p.relative_to(ROOT / "host"))
        for p in (ROOT / "host" / "shadow").rglob("*")
        if p.is_file()
    )
    assert shadow, "host/shadow holds no files"
    assert 'concat(["ithildin_host.py", "ithildin_provision.py"]' in VM
    assert 'fileset("${local.host_root}/shadow", "**")' in VM
    # Each file is checked against its SHA-256 before anything is installed.
    assert 'echo "$sha  $fetched/$path" | sha256sum -c --quiet' in START
    assert START.index("sha256sum -c") < START.index("install -d -m 0755 /usr/lib/ithildin")
    for installed in (
        "/usr/lib/ithildin/",
        "/usr/lib/ithildin/machine.toml",
        "/etc/systemd/system/",
        "/etc/sysusers.d/ithildin.conf",
        "/etc/tmpfiles.d/ithildin.conf",
        "/etc/ithildin/provision.toml",
        "/usr/lib/ithildin/trusted_root.jsonl",
    ):
        assert installed in START, installed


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


def test_gh_has_the_attestation_command_and_the_anchored_signer_match() -> None:
    """gh 2.49.0 added `gh attestation`. The release pinned here is newer."""
    version = tuple(int(n) for n in local("gh_version").split("."))
    assert version >= (2, 49, 0)
    assert re.fullmatch(r"[0-9a-f]{64}", local("gh_sha256"))
    assert 'sha256sum -c --quiet\ndpkg -i "$gh_deb"' in START


def test_nothing_upgrades_in_place() -> None:
    assert "snap refresh --hold" in START
    for unit in ("unattended-upgrades.service", "apt-daily.timer", "apt-daily-upgrade.timer"):
        assert unit in START.split("systemctl disable --now", 1)[1].split("\n", 1)[0]
    # apt reads the archive at one snapshot, over HTTPS.
    snapshot = local("apt_snapshot")
    assert re.fullmatch(r"\d{8}T\d{6}Z", snapshot)
    assert "URIs: https://snapshot.ubuntu.com/ubuntu/${apt_snapshot}" in START
