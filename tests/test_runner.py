"""Whether a send stage's claim names a runner that is gone, as `execution/runner.py` reads it.

Every stop record here is written through `host/ithildin_host.py`'s own
`stopped`, so the host's format and the reader cannot drift apart.
"""

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

from ithildinruntime.core import encode
from ithildinruntime.execution.runner import (
    CLAIM_FORMAT,
    RECORD_CAP,
    Claim,
    Runner,
    claim_of,
    gone,
    read_claim,
)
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


def test_a_claim_of_another_vm_reads_as_alive_until_11_rules(tmp_path: Path) -> None:
    other = replace(TWO, vm="i-0fedcba9876543210", boot="0" * 8 + BOOT[8:])
    assert not gone(claimed(other), ONE, stops_of(tmp_path))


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
