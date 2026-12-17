"""Whether a send stage's claim names a runner that is gone, as `execution/runner.py` reads it.

Every stop record here is written through `host/ithildin_host.py`'s own
`stopped`, so the host's format and the reader cannot drift apart.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from ithildinruntime.core import encode
from ithildinruntime.execution.runner import (
    CLAIM_FORMAT,
    ENDED_CAP,
    RECORD_CAP,
    Claim,
    Runner,
    claim_of,
    ended_vms,
    gone,
    read_claim,
)
from ithildinruntime.execution.send import _waiting
from tests.support.stop_records import stopped, stops_of

VM = "i-0123456789abcdef0"
BOOT = "6b1e3c2a-0d4f-4a5b-9c8d-7e6f5a4b3c2d"
ONE = Runner(VM, BOOT, "ithildin-execution-1", "a" * 32, 0)
TWO = Runner(VM, BOOT, "ithildin-execution-2", "b" * 32, 3)


def claimed(runner: Runner | None) -> Claim:
    return claim_of("token", "f" * 32, runner)


# The claim


def test_a_whole_runner_is_named_on_its_claim_and_reads_back() -> None:
    claim = claimed(ONE)
    assert claim.runner == ONE and claim.handler == "f" * 32
    assert read_claim(encode(claim)) == claim


@pytest.mark.parametrize(
    "runner",
    [
        None,
        replace(ONE, vm=None),
        replace(ONE, boot=""),
        replace(ONE, container="ithildin-data-1"),
        replace(ONE, invocation="a" * 31),
        replace(ONE, restart_count=-1),
    ],
    ids=["none", "no-vm", "empty-boot", "another-component", "short-invocation", "negative-count"],
)
def test_a_runner_missing_any_fact_writes_a_claim_with_no_runner_fields(runner) -> None:
    claim = claimed(runner)
    assert (claim.vm, claim.boot, claim.container, claim.invocation, claim.restart_count) == (
        None,
        None,
        None,
        None,
        None,
    )
    assert claim.format == CLAIM_FORMAT and claim.token == "token"


def test_a_runner_names_each_fact_it_misses_and_none_of_their_values() -> None:
    runner = Runner("i-xyz", BOOT, None, "A" * 32, None)
    assert runner.missing == ("vm", "container", "invocation", "restart_count")
    assert ONE.missing == () and ONE.whole


def test_an_older_releases_claim_reads_as_none() -> None:
    assert read_claim(b'{"token":"dead","writer":"' + b"f" * 32 + b'"}') is None
    assert read_claim(b"not json") is None


def test_a_claim_of_another_format_reads_as_none() -> None:
    """A later release's claim may mean its runner's fields otherwise."""
    assert read_claim(encode(replace(claimed(ONE), format=CLAIM_FORMAT + 1))) is None


@pytest.mark.parametrize(
    ("fact", "value", "whole"),
    [
        ("vm", "i-" + "0" * 7, False),
        ("vm", "i-" + "0" * 8, True),
        ("vm", "i-" + "0" * 17, True),
        ("vm", "i-" + "0" * 18, False),
        ("container", "ithildin-execution-0", False),
        ("container", "ithildin-execution-999", True),
        ("container", "ithildin-execution-1000", False),
        ("container", "ithildin-execution-01", False),
        ("restart_count", True, False),
        ("restart_count", 0, True),
    ],
)
def test_each_fact_is_whole_only_inside_its_pattern(fact: str, value: object, whole: bool) -> None:
    assert replace(ONE, **{fact: value}).whole is whole


# Gone


def test_a_claim_of_another_boot_of_this_vm_is_gone(tmp_path: Path) -> None:
    before = replace(TWO, boot="0" * 8 + BOOT[8:])
    assert gone(claimed(before), ONE, stops_of(tmp_path))


def test_a_claim_of_this_container_at_another_invocation_is_gone(tmp_path: Path) -> None:
    restarted = replace(ONE, invocation="c" * 32, restart_count=1)
    assert gone(claimed(ONE), restarted, stops_of(tmp_path))


def test_a_claim_of_another_container_its_stop_record_says_removed_is_gone(tmp_path: Path) -> None:
    stops = stops_of(tmp_path)
    stopped(stops, 2, TWO.invocation)  # type: ignore[arg-type]
    assert gone(claimed(TWO), ONE, stops)


# Alive


def test_a_claim_of_this_very_start_reads_as_alive(tmp_path: Path) -> None:
    assert not gone(claimed(ONE), ONE, stops_of(tmp_path))


def test_a_claim_of_another_container_with_no_stop_record_reads_as_alive(tmp_path: Path) -> None:
    assert not gone(claimed(TWO), ONE, stops_of(tmp_path))


def test_a_stop_record_that_does_not_say_removed_reads_as_alive(tmp_path: Path) -> None:
    """A hung Docker can leave the container running after its client stopped."""
    stops = stops_of(tmp_path)
    stopped(stops, 2, TWO.invocation, removed=False)  # type: ignore[arg-type]
    assert not gone(claimed(TWO), ONE, stops)


def test_a_record_of_an_invocation_sharing_the_first_8_characters_reads_as_alive(
    tmp_path: Path,
) -> None:
    stops = stops_of(tmp_path)
    twin = "b" * 8 + "0" * 24
    written = stopped(stops, 2, twin)
    assert written.name.endswith(f"-{TWO.invocation[:8]}.json")  # type: ignore[index]
    assert not gone(claimed(TWO), ONE, stops)
    # The claim's own record among them still reads.
    stopped(stops, 2, TWO.invocation)  # type: ignore[arg-type]
    assert gone(claimed(TWO), ONE, stops)


def test_a_record_of_another_container_reads_as_alive(tmp_path: Path) -> None:
    """A record in execution@2's folder that names another container proves nothing."""
    stops = stops_of(tmp_path)
    written = stopped(stops, 2, TWO.invocation)  # type: ignore[arg-type]
    record = json.loads(written.read_text())
    record["container"] = "ithildin-execution-1"
    written.write_text(json.dumps(record))
    assert not gone(claimed(TWO), ONE, stops)


def padded(written: Path, size: int) -> None:
    """Rewrite the record at `written` to exactly `size` bytes, keeping what it says."""
    record = json.loads(written.read_text())
    record["error_tail"] = [""]
    short = len(json.dumps(record).encode())
    record["error_tail"] = ["x" * (size - short)]
    written.write_text(json.dumps(record))
    assert written.stat().st_size == size


def test_a_record_at_the_cap_reads_and_one_byte_over_it_reads_as_alive(tmp_path: Path) -> None:
    stops = stops_of(tmp_path)
    written = stopped(stops, 2, TWO.invocation)  # type: ignore[arg-type]
    padded(written, RECORD_CAP)
    assert gone(claimed(TWO), ONE, stops)
    padded(written, RECORD_CAP + 1)
    assert not gone(claimed(TWO), ONE, stops)


@pytest.mark.parametrize("text", ["[]", '"x"', "3", "null"])
def test_a_record_that_holds_no_json_object_reads_as_alive(tmp_path: Path, text: str) -> None:
    stops = stops_of(tmp_path)
    written = stopped(stops, 2, TWO.invocation)  # type: ignore[arg-type]
    written.write_text(text)
    assert not gone(claimed(TWO), ONE, stops)


def test_a_record_reached_through_a_link_reads_as_alive(tmp_path: Path) -> None:
    stops = stops_of(tmp_path)
    written = stopped(stops, 2, TWO.invocation)  # type: ignore[arg-type]
    elsewhere = tmp_path / "elsewhere.json"
    written.rename(elsewhere)
    written.symlink_to(elsewhere)
    assert not gone(claimed(TWO), ONE, stops)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every folder")
def test_a_folder_that_cannot_be_read_reads_as_alive(tmp_path: Path) -> None:
    stops = stops_of(tmp_path)
    stopped(stops, 2, TWO.invocation)  # type: ignore[arg-type]
    folder = stops / "ithildin-execution@2"
    folder.chmod(0o000)
    try:
        assert not gone(claimed(TWO), ONE, stops)
    finally:
        folder.chmod(0o750)


OLD_VM = "i-0fedcba9876543210"
ELSEWHERE = replace(TWO, vm=OLD_VM, boot="0" * 8 + BOOT[8:])


def listed(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "ended"
    path.write_text(text)
    return path


def test_a_claim_of_another_vm_is_gone_only_once_the_list_of_ended_vms_names_it(
    tmp_path: Path,
) -> None:
    stops = stops_of(tmp_path)
    # A stop record under this host's folder says nothing of another VM's container.
    stopped(stops, 2, ELSEWHERE.invocation)  # type: ignore[arg-type]
    path = listed(tmp_path, "i-0aaaaaaaaaaaaaaaa\n")
    assert not gone(claimed(ELSEWHERE), ONE, stops, path)
    assert not gone(claimed(ELSEWHERE), ONE, stops)
    path.write_text(f"i-0aaaaaaaaaaaaaaaa\n{OLD_VM}\n")
    assert gone(claimed(ELSEWHERE), ONE, stops, path)


def test_the_list_of_ended_vms_judges_no_claim_of_this_vm_and_none_that_is_not_whole(
    tmp_path: Path,
) -> None:
    stops = stops_of(tmp_path)
    path = listed(tmp_path, f"{VM}\n{OLD_VM}\n")
    assert not gone(claimed(ONE), ONE, stops, path)
    assert not gone(claimed(TWO), ONE, stops, path)
    assert not gone(replace(claimed(ELSEWHERE), boot=""), ONE, stops, path)
    assert not gone(claimed(ELSEWHERE), replace(ONE, vm=None), stops, path)


@pytest.mark.parametrize(
    "text",
    [
        OLD_VM,  # cut short before its line end
        f"{OLD_VM}\ni-0aaaaaaaaaaaaaaaa",
        f"{OLD_VM}\n\n",
        f"{OLD_VM}\nnot an id\n",
        f" {OLD_VM}\n",
        f"{OLD_VM}\r\n",
        f"{OLD_VM}\nÿ\n",
        f"{OLD_VM}\n" * (ENDED_CAP // 20 + 1),
    ],
)
def test_a_list_of_ended_vms_that_is_not_whole_names_none(tmp_path: Path, text: str) -> None:
    path = listed(tmp_path, text)
    assert ended_vms(path) is None
    assert not gone(claimed(ELSEWHERE), ONE, stops_of(tmp_path), path)


def test_an_empty_list_of_ended_vms_is_whole_and_names_none(tmp_path: Path) -> None:
    path = listed(tmp_path, "")
    assert ended_vms(path) == frozenset()
    assert not gone(claimed(ELSEWHERE), ONE, stops_of(tmp_path), path)


def test_a_list_of_ended_vms_that_is_missing_or_a_link_names_none(tmp_path: Path) -> None:
    path = listed(tmp_path, f"{OLD_VM}\n")
    assert ended_vms(path) == {OLD_VM}
    (tmp_path / "link").symlink_to(path)
    for unread in (tmp_path / "link", tmp_path / "none", None, tmp_path):
        assert ended_vms(unread) is None


def test_the_most_ids_the_host_writes_fit_the_lists_cap(tmp_path: Path) -> None:
    ids = [f"i-{n:017x}" for n in range(100)]
    assert ended_vms(listed(tmp_path, "".join(f"{vm}\n" for vm in ids))) == set(ids)


def test_a_claim_with_no_runner_fields_reads_as_alive(tmp_path: Path) -> None:
    """Shadow's two stored claims, of 2026-12-04 and 2026-12-07, are of this kind."""
    stops = stops_of(tmp_path)
    assert not gone(claimed(None), ONE, stops)
    assert not gone(None, ONE, stops)


@pytest.mark.parametrize("fact", ["vm", "boot", "container", "invocation", "restart_count"])
@pytest.mark.parametrize("side", ["claim", "reader"])
def test_an_empty_fact_on_either_side_reads_as_alive(tmp_path: Path, fact: str, side: str) -> None:
    """Even where the two sides' empty values match, and every other fact says gone."""
    empty = "" if fact != "restart_count" else None
    stops = stops_of(tmp_path)
    # Another boot of this VM, which reads as gone with every fact set.
    there, here = replace(ONE, boot="0" * 8 + BOOT[8:]), ONE
    assert gone(claimed(there), here, stops)
    if side == "claim":
        # A claim can only lack every runner field, so a part-filled one is built by hand.
        claim = replace(claimed(there), **{fact: empty})
        assert not gone(claim, here, stops)
    else:
        assert not gone(claimed(there), replace(here, **{fact: empty}), stops)
    both = replace(claimed(there), **{fact: empty})
    assert not gone(both, replace(here, **{fact: empty}), stops)


def test_a_reader_handed_no_runner_or_no_folder_reads_another_container_as_alive(
    tmp_path: Path,
) -> None:
    stops = stops_of(tmp_path)
    stopped(stops, 2, TWO.invocation)  # type: ignore[arg-type]
    assert not gone(claimed(TWO), None, stops)
    assert not gone(claimed(TWO), ONE, None)


# The long wait's drill on shadow, docs/what-a-person-runs.md's
# `#### Drill the long wait on a claim on shadow`. The owner builds the claim with the
# runbook's own command, so these run that command as written.

RUNBOOK = Path(__file__).resolve().parents[1] / "docs" / "what-a-person-runs.md"
SHADOW_UNIT = (
    Path(__file__).resolve().parents[1]
    / "host"
    / "shadow"
    / "systemd"
    / "ithildin-execution@.service"
)


def _drill_section() -> str:
    text = RUNBOOK.read_text()
    section = text.split("#### Drill the long wait on a claim on shadow\n", 1)[1]
    return section.split("\n#### ", 1)[0].split("\n### ", 1)[0]


def _planted(tmp_path: Path, runner: Runner) -> tuple[str, Claim | None]:
    """What the runbook's command prints and writes, given `runner`'s facts as step 3 reads them."""
    [(command, names)] = re.findall(
        r"uv run --locked python -c '([^']+)' \"\$f\" ((?:<[^>]+> ?)+)$", _drill_section(), re.M
    )
    facts = {
        "ITHILDIN_VM": runner.vm,
        "boot id": runner.boot,
        "INVOCATION_ID": runner.invocation,
        "ITHILDIN_RESTARTS": runner.restart_count,
    }
    # The values go in the order the runbook names them, so a swap of two shows here.
    given = [str(facts[name]) for name in re.findall(r"<([^>]+)>", names)]
    path = tmp_path / "claim.json"
    printed = subprocess.run(
        [sys.executable, "-c", command, str(path), *given],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return printed.strip(), read_claim(path.read_bytes())


def _read_on_the_vm(runner: Runner) -> list[str]:
    """What step 3's command prints on the VM where execution@2 runs as `runner`.

    `sudo` stands in for `docker inspect`, `cat` for the boot id's file, and `sha256sum`
    for the tool a Linux host carries, so the rest of the line runs as written.
    """
    [command] = re.findall(r"^   (e=\$\(sudo docker inspect .+)$", _drill_section(), re.M)
    env = "\\n".join(
        [
            "PATH=/usr/bin",
            f"ITHILDIN_VM={runner.vm}",
            f"INVOCATION_ID={runner.invocation}",
            f"ITHILDIN_RESTARTS={runner.restart_count}",
            "ITHILDIN_CONTAINER=ithildin-execution-2",
        ]
    )
    # Each stand-in answers only what step 3 asks of it, so a read of another container or
    # another file prints an empty value, which the caller's check of the values fails.
    asked = "docker inspect ithildin-execution-2 --format {{range .Config.Env}}{{println .}}{{end}}"
    stand_ins = (
        f"sudo() {{ [ \"$*\" = '{asked}' ] || exit 9; printf '{env}\\n'; }}; "
        f'cat() {{ [ "$1" = /proc/sys/kernel/random/boot_id ] || exit 9; echo {runner.boot}; }}; '
        "command -v sha256sum >/dev/null || sha256sum() { shasum -a 256; }; "
    )
    printed = subprocess.run(
        ["sh", "-c", stand_ins + command], capture_output=True, text=True, check=True
    ).stdout
    return printed.splitlines()


def test_the_runbooks_planted_claim_reads_as_alive_until_its_runner_restarts(
    tmp_path: Path,
) -> None:
    printed, claim = _planted(tmp_path, TWO)
    *values, fingerprint = _read_on_the_vm(TWO)
    assert values == [str(TWO.vm), str(TWO.boot), str(TWO.invocation), str(TWO.restart_count)]
    assert printed == f"True ithildin-execution-2 {fingerprint}"
    assert claim is not None and claim.runner == TWO
    # A token and a handler of their own, so the claim is no call's that either instance made.
    assert claim.handler != claim.token and len(claim.handler) == 32
    stops = stops_of(tmp_path)
    # Both instances wait: execution@2 on its own start, execution@1 for want of a record.
    assert not gone(claim, TWO, stops)
    assert not gone(claim, ONE, stops)
    # Step 8 restarts execution@2: the host's record of the old start ends execution@1's wait,
    # and the new start reads its old one as gone.
    stopped(stops, 2, str(TWO.invocation))
    assert gone(claim, ONE, stops)
    assert gone(claim, replace(TWO, invocation="c" * 32), stops)
    # The page names the container and the start, and says the runner reads as alive.
    said = _waiting(
        "k",
        datetime(2026, 12, 14, 20, 40, tzinfo=UTC),
        "shadow1",
        True,
        claim,
        ONE,
        71,
        listed=True,
    )
    assert (
        f"in ithildin-execution-2 on this VM, invocation {TWO.invocation}, "
        "whose runner reads as alive" in said
    )


def test_the_runbooks_planted_claim_names_no_runner_where_a_value_is_mistyped(
    tmp_path: Path,
) -> None:
    # Step 4 builds it again on False rather than plant a claim whose page says it names no runner.
    printed, claim = _planted(tmp_path, replace(TWO, vm="i-not-hex"))
    assert printed.split()[:2] == ["False", "None"]
    assert claim is not None and not claim.runner.whole


def test_the_runbooks_fingerprint_differs_where_a_value_is_copied_wrong(tmp_path: Path) -> None:
    # A well formed VM id that is not this VM's would leave a wait no restart ends.
    printed, claim = _planted(tmp_path, replace(TWO, vm="i-0123456789abcdef1"))
    assert claim is not None and claim.runner.whole
    assert printed.split()[2] != _read_on_the_vm(TWO)[-1]


def test_an_execution_container_reads_only_the_stop_records_of_execution_1_and_2() -> None:
    # Why the drill's claim names execution@2 and not a container that never stops, such as
    # ithildin-execution-9: no stop record of any other could ever end its wait.
    mounts = re.findall(r"source=/run/ithildin/stops/([^,]+),", SHADOW_UNIT.read_text())
    assert mounts == ["ithildin-execution@1", "ithildin-execution@2"]
