"""Shadow's VM, `infra/shadow/vm.tf`, agrees with the release's table and the host's units.

`infra/shadow/tests/shadow.tftest.hcl` checks the plan under a mock provider. These cases
read the configuration as text and hold each value it repeats from elsewhere to its source.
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

from ithildinruntime.runtime import units
from ithildinruntime.runtime.deployment import ENVIRONMENTS, ready_schedule

ROOT = Path(__file__).resolve().parents[1]
VM = (ROOT / "infra" / "shadow" / "vm.tf").read_text()
READY = (ROOT / "infra" / "shadow" / "session_ready.tf").read_text()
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


def test_the_archive_is_read_for_the_booted_images_release() -> None:
    """No codename is written here, so a move of .ubuntu-version moves the archive too."""
    assert 'codename=$(. /etc/os-release && echo "$VERSION_CODENAME")' in START
    suites = [line for line in START.splitlines() if line.startswith("Suites:")]
    assert suites == ["Suites: $codename $codename-updates $codename-security"]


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
    assert 'sha256sum -c --quiet\ndpkg -i "$gh_deb"' in START


def test_nothing_upgrades_in_place() -> None:
    assert "snap refresh --hold" in START
    for unit in ("unattended-upgrades.service", "apt-daily.timer", "apt-daily-upgrade.timer"):
        assert unit in START.split("systemctl disable --now", 1)[1].split("\n", 1)[0]
    # apt reads the archive at one snapshot, over HTTPS.
    snapshot = local("apt_snapshot")
    assert re.fullmatch(r"\d{8}T\d{6}Z", snapshot)
    assert "URIs: https://snapshot.ubuntu.com/ubuntu/${apt_snapshot}" in START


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


def test_the_apt_source_names_the_booted_images_codename(tmp_path: Path) -> None:
    """The source is written from the image's os-release, so it moves with the image."""
    stanza = START[START.index("codename=") : START.index("apt-get -o")]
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
    assert 'codename=$(. /etc/os-release && echo "$VERSION_CODENAME")' in START


def test_the_start_up_data_stops_at_its_first_failure() -> None:
    first = [line for line in START.splitlines() if line and not line.startswith("#")][0]
    assert first == "set -euo pipefail"


# -- the start-up data's fetch and check, run under bash ---------------------------------

FETCH_STEP = "# 4. "
AFTER_INSTALL = "\nrm "


def render(text: str, files: dict[str, str]) -> str:
    """A part of the start-up data, as tofu renders it with vm.tf's arguments."""
    lines = "".join(f"{sha} {path}\n" for path, sha in files.items())
    text = re.sub(r"%\{ for path, sha in files ~\}\n.*?%\{ endfor ~\}\n", lines, text, flags=re.S)
    text = text.replace('${files["ithildin_provision.py"]}', files["ithildin_provision.py"])
    text = text.replace("${group}", local("vm_name")).replace("${hook}", local("vm_hook"))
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


def test_the_template_is_handed_the_group_and_the_hook_its_traps_abandon() -> None:
    assert "group         = local.vm_name" in VM
    assert "hook          = local.vm_hook" in VM
    # vm.tf's names are the ones the provisioning step completes the hook on.
    assert (local("vm_name"), local("vm_hook")) == (MACHINE["group"], MACHINE["hook"])


def run_head(tmp_path: Path, then: str, matches: bool = True) -> tuple[int, list[str]]:
    """Run the start-up data's head and then `then`, with curl, python3 and sha256sum stubbed."""
    if shutil.which("sha256sum") is None:
        pytest.skip("this machine has no sha256sum")
    body = "the provisioning script's bytes"
    sha = hashlib.sha256((body if matches else "other bytes").encode()).hexdigest()
    script = tmp_path / "start.sh"
    script.write_text(render_head({"ithildin_provision.py": sha}) + then)
    log = tmp_path / "log"
    log.touch()
    env = {
        "PATH": f"{stubs(tmp_path)}:/usr/bin:/bin:/sbin",
        "ITHILDIN_BOUNDED": "1",
        "LOG": str(log),
        "BODY": body,
        "TMPDIR": str(tmp_path),
    }
    done = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True)
    return done.returncode, log.read_text().splitlines()


def abandons(ran: list[str]) -> list[str]:
    return [line for line in ran if line.startswith("python3")]


ABANDON = f"abandon --group {MACHINE['group']} --hook {MACHINE['hook']}"


def test_a_failure_after_the_fetch_abandons_the_launch_hook_with_the_checked_script(
    tmp_path: Path,
) -> None:
    code, ran = run_head(tmp_path, 'say "a later step"\nfalse\nsay "past the failure"\n')
    assert code != 0
    [called] = abandons(ran)
    script = called.split()[1]
    assert called == f"python3 {script} {ABANDON}"
    # The script the trap runs is the one fetched from the commit and checked.
    assert Path(script).read_text() == "the provisioning script's bytes"
    assert ran[0] == (
        f"https://raw.githubusercontent.com/l3a0/ithildin-runtime/{'c' * 40}"
        "/host/ithildin_provision.py"
    )


def test_a_start_up_past_its_limit_abandons_the_launch_hook(tmp_path: Path) -> None:
    code, ran = run_head(tmp_path, "kill -TERM $$\nsleep 5\n")
    assert code == 124
    assert [line.split(" ", 2)[2] for line in abandons(ran)] == [ABANDON]


def test_a_start_up_that_passes_abandons_nothing(tmp_path: Path) -> None:
    code, ran = run_head(tmp_path, 'say "every step passed"\n')
    assert code == 0
    assert abandons(ran) == []


def test_a_provisioning_script_that_fails_its_check_is_never_run(tmp_path: Path) -> None:
    """The fetch's own failure leaves the hook to its heartbeat rather than run that file."""
    code, ran = run_head(tmp_path, 'say "past the check"\n', matches=False)
    assert code != 0
    assert abandons(ran) == []
