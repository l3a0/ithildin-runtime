"""A run's plan on a strategy bundle: its format, its one reader, and what holds a process to it."""

from __future__ import annotations

import ast
import json
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from ithildinruntime.core import (
    BUNDLE_PLAN_FORMAT,
    PLAN_FORMAT,
    BeforeClose,
    BundlePlan,
    CodecError,
    Halt,
    Mode,
    Plan,
    build_plan,
    encode,
    hold_to_plan,
    read_plan,
    release_said,
    strategies_said,
    what_ran,
)
from ithildinruntime.core.comparison import Compared, DecisionCompared, ReplayResult, matched

PACKAGE = Path(__file__).parents[1] / "src" / "ithildinruntime"
DAY = date(2026, 12, 30)
DIGEST, BUNDLE, OTHER = "sha256:" + "a" * 64, "b" * 64, "c" * 64


def built(bundle: str | None = None) -> Plan:
    return build_plan(
        deployment="shadow",
        mode=Mode.SHADOW,
        release=DIGEST,
        schedules={"s00": (BeforeClose(20), BeforeClose(60))},
        first=DAY,
        last=DAY,
        bundle=bundle,
    ).plan


def test_a_bundles_plan_is_the_images_with_its_format_and_its_name_moved_alone() -> None:
    image, bundled = built(), built(BUNDLE)
    assert type(image) is Plan and (image.format, image.bundle) == (PLAN_FORMAT, None) == (2, None)
    assert type(bundled) is BundlePlan
    assert (bundled.format, bundled.bundle) == (BUNDLE_PLAN_FORMAT, BUNDLE) == (3, BUNDLE)
    ours, theirs = (json.loads(encode(one)) for one in (image, bundled))
    assert theirs.pop("bundle") == BUNDLE and "bundle" not in ours
    assert ours | {"format": 3} == theirs and len(ours["decisions"]) == 2


@pytest.mark.parametrize("bundle", [None, BUNDLE])
def test_each_plan_is_read_back_as_it_was_built(bundle: str | None) -> None:
    plan = built(bundle)
    assert read_plan(encode(plan)) == plan


@pytest.mark.parametrize(
    "spoiled",
    [
        # A bundle under the image's format, which a reader could take for the image's strategies.
        {"format": 2},
        {"format": 4},
        {"bundle": "image"},
        {"bundle": BUNDLE.upper()},
        {"bundle": BUNDLE[:-1]},
        {"bundle": None},
        {"another": 1},
    ],
)
def test_a_bundles_plan_that_does_not_hold_together_is_refused(spoiled: dict) -> None:
    def written(fields: dict) -> bytes:
        plan = json.loads(encode(built(BUNDLE))) | fields
        return json.dumps(plan, separators=(",", ":"), sort_keys=True).encode()

    # So the refusal below is of what was spoiled, not of how the bytes were written.
    assert read_plan(written({})) == built(BUNDLE)
    with pytest.raises(CodecError):
        read_plan(written(spoiled))


@pytest.mark.parametrize("form", [1, 3])
def test_a_plan_with_no_bundle_is_of_the_images_format_alone(form: int) -> None:
    with pytest.raises(CodecError, match=f"a plan of format {form}"):
        read_plan(encode(replace(built(), format=form)))


def test_every_reader_of_a_stored_plan_takes_both_formats() -> None:
    """A reader that decodes a `Plan` itself halts on the first session that ran a bundle.

    So no call outside `core/plan.py` is given either type to read with, through a helper included.
    """
    itself = [
        f"{path.relative_to(PACKAGE)}:{node.lineno}"
        for path in PACKAGE.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Call)
        and any(
            ast.unparse(arg) in ("Plan", "BundlePlan")
            for arg in (*node.args, *(named.value for named in node.keywords))
        )
        and path.relative_to(PACKAGE).as_posix() != "core/plan.py"
    ]
    assert itself == [], "read a stored plan with `read_plan`"


def test_a_process_is_held_to_the_strategies_its_plan_names() -> None:
    hold_to_plan(built(), None)
    hold_to_plan(built(BUNDLE), BUNDLE)
    for plan, holds, said in (
        (built(), BUNDLE, "names the image's strategies, and this process holds bundle bbbbbbbbb"),
        (built(BUNDLE), None, "names bundle bbbbbbbbbbbb, and this process holds the image's"),
        (built(BUNDLE), OTHER, "names bundle bbbbbbbbbbbb, and this process holds bundle ccccccc"),
    ):
        with pytest.raises(Halt, match=f"the plan of {DAY} {said}"):
            hold_to_plan(plan, holds)


def test_what_ran_is_one_name_for_each_release_and_choice() -> None:
    names = [what_ran(DIGEST, one) for one in (None, BUNDLE, OTHER)]
    assert names[0] == DIGEST and len(set(names)) == 3
    assert strategies_said(None) == "the image's strategies"
    assert [release_said(one) for one in names] == [
        DIGEST,
        f"{DIGEST} with bundle bbbbbbbbbbbb",
        f"{DIGEST} with bundle cccccccccccc",
    ]


def test_a_comparison_matches_where_each_decision_of_the_plan_did_and_no_other_is_named() -> None:
    plan = built(BUNDLE)
    now = datetime(2026, 12, 30, 22, tzinfo=UTC)

    def compared(*ends: tuple[datetime, Compared]) -> ReplayResult:
        named = tuple(DecisionCompared(at, end, "") for at, end in ends)
        return ReplayResult(DAY, DIGEST, now, now, 1, len(ends), named)

    first, last = (d.at for d in plan.decisions)
    good = ((first, Compared.MATCHED), (last, Compared.EXPLAINED))
    assert matched(plan, compared(*good))
    assert not matched(plan, compared(good[0]))
    assert not matched(plan, compared(*good, (first, Compared.DIFFERS)))
    assert not matched(plan, compared(good[0], (last, Compared.UNCOMPARED)))
    assert not matched(plan, compared(*good, (now, Compared.MATCHED)))
    assert not matched(replace(plan, decisions=()), compared()), "a session of no decisions"
