"""The plan check refuses any change to a protected store or a resource attached to one."""

from __future__ import annotations

import importlib.util
import io
import json
import re
from pathlib import Path
from types import ModuleType

import pytest

from ithildinruntime.core import ACCOUNTS

SCRIPT = Path(__file__).parents[1] / "infra" / "ci" / "refuse_store_changes.py"
RUNBOOK = Path(__file__).parents[1] / "docs" / "what-a-person-runs.md"
BUCKET_MODULE = Path(__file__).parents[1] / "infra" / "modules" / "bucket" / "main.tf"


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("refuse_store_changes", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


check = _load()
SHADOW = "ithildin-runtime-shadow"


def _change(address: str, kind: str, actions: list[str], **sides) -> dict:
    return {"address": address, "type": kind, "change": {"actions": actions, **sides}}


def _run(*changes: dict, argv: list[str] | None = None) -> tuple[int, str]:
    out = io.StringIO()
    code = check.main(io.StringIO(json.dumps({"resource_changes": list(changes)})), out, argv or [])
    return code, out.getvalue()


def test_the_protected_buckets_hold_each_bucket_the_account_table_names() -> None:
    # A name may stay protected after its account leaves the table, as while a rollback
    # holds a store detached, but no account's bucket may go unprotected.
    assert {account.bucket for account in ACCOUNTS.values()} <= check.PROTECTED


def test_shadow_and_paper_stay_protected() -> None:
    # Pins today's two names, so a change that drops either from PROTECTED edits this line
    # too. A store added later is found by its Object Lock in its own configuration's plan,
    # as the tests of a store missing from PROTECTED below show.
    assert check.PROTECTED >= {"ithildin-runtime-shadow", "ithildin-runtime-paper"}


@pytest.mark.parametrize("actions", [["delete"], ["delete", "create"], ["create", "delete"]])
def test_a_planted_delete_of_a_protected_store_whose_block_is_gone_is_refused(actions) -> None:
    # The block is gone from the code, so only the state's address and its stored name say
    # which bucket it is.
    gone = _change(
        'module.old["x"].aws_s3_bucket.this',
        "aws_s3_bucket",
        actions,
        before={"bucket": SHADOW, "force_destroy": True},
        after=None,
    )
    code, said = _run(gone)
    assert code == 1
    assert f"module.old[…].aws_s3_bucket.this: {'/'.join(actions)}" in said
    # The key, which can carry a value, and the bucket's name are never printed.
    assert '"x"' not in said and SHADOW not in said


@pytest.mark.parametrize(
    "kind",
    [
        "aws_s3_bucket_lifecycle_configuration",
        "aws_s3_bucket_policy",
        "aws_s3_bucket_versioning",
        "aws_s3_bucket_object_lock_configuration",
        "aws_s3_bucket_notification",
        "aws_s3_bucket_replication_configuration",
        "aws_s3_object",
    ],
)
@pytest.mark.parametrize("actions", [["create"], ["update"], ["delete"], ["delete", "create"]])
def test_a_planted_change_to_a_resource_attached_to_a_protected_store_is_refused(
    kind, actions
) -> None:
    # A lifecycle rule planted in a new block, with the store's own block gone from the code,
    # would expire the journal, so the check reads the bucket's name from the change itself.
    sides = (
        {"before": None, "after": {"bucket": SHADOW}}
        if actions == ["create"]
        else {
            "before": {"bucket": SHADOW},
            "after": None if actions == ["delete"] else {"bucket": SHADOW},
        }
    )
    code, said = _run(_change(f"{kind}.planted", kind, actions, **sides))
    assert code == 1
    assert f"{kind}.planted: {'/'.join(actions)}" in said


def test_an_update_of_the_bucket_itself_is_refused() -> None:
    code, _ = _run(
        _change(
            "module.bucket.aws_s3_bucket.this",
            "aws_s3_bucket",
            ["update"],
            before={"bucket": SHADOW, "force_destroy": False},
            after={"bucket": SHADOW, "force_destroy": True},
        )
    )
    assert code == 1


def test_a_second_create_of_a_protected_store_is_refused() -> None:
    code, _ = _run(
        _change(
            "module.bucket.aws_s3_bucket.this",
            "aws_s3_bucket",
            ["create"],
            after={"bucket": SHADOW},
        )
    )
    assert code == 1


def test_a_setting_whose_bucket_the_plan_does_not_know_yet_counts_as_protected() -> None:
    code, _ = _run(
        _change(
            "aws_s3_bucket_lifecycle_configuration.new",
            "aws_s3_bucket_lifecycle_configuration",
            ["create"],
            after={},
            after_unknown={"bucket": True},
        )
    )
    assert code == 1


@pytest.mark.parametrize("actions", [["forget"], ["no-op"], ["read"]])
def test_a_forget_a_no_op_and_a_read_of_a_protected_store_pass(actions) -> None:
    # A `removed` block with `destroy = false` plans a forget, which leaves the data where it is.
    code, said = _run(
        _change(
            "module.bucket.aws_s3_bucket.this", "aws_s3_bucket", actions, before={"bucket": SHADOW}
        ),
        _change(
            "module.bucket.aws_s3_bucket_policy.this",
            "aws_s3_bucket_policy",
            actions,
            before={"bucket": SHADOW},
        ),
    )
    assert (code, said) == (0, "the plan changes no protected store and nothing attached to one\n")


# What a roll forward imports: the store and each resource infra/modules/bucket attaches to
# it, each by the bucket's name.
ATTACHED = tuple(
    re.findall(r'^resource "(aws_s3_\w+)"', BUCKET_MODULE.read_text(), flags=re.MULTILINE)
)


# Each setting infra/modules/bucket attaches to a store, which a forget leaves acting on it.
SETTINGS = tuple(kind for kind in ATTACHED if kind != "aws_s3_bucket")
PAPER = "ithildin-runtime-paper"


def _forget(kind: str, name: str = SHADOW, **sides) -> dict:
    sides = {"before": {"bucket": name}, "after": None, **sides}
    return _change(f"module.bucket.{kind}.this", kind, ["forget"], **sides)


def test_the_module_attaches_the_eight_settings_a_forget_is_checked_for() -> None:
    # The tests below forget each setting the module attaches, so a list read from the module
    # that lost one would leave its lone forget untested.
    assert set(SETTINGS) == {
        "aws_s3_bucket_versioning",
        "aws_s3_bucket_object_lock_configuration",
        "aws_s3_bucket_server_side_encryption_configuration",
        "aws_s3_bucket_public_access_block",
        "aws_s3_bucket_ownership_controls",
        "aws_s3_bucket_notification",
        "aws_s3_bucket_lifecycle_configuration",
        "aws_s3_bucket_policy",
    }


@pytest.mark.parametrize("kind", SETTINGS)
def test_a_lone_forget_of_a_setting_is_refused_and_named(kind) -> None:
    # A forget leaves the setting acting on a bucket that stays under the code, with nothing in
    # the state to change it and the drift check reading `pass:`.
    code, said = _run(_forget(kind))
    assert code == 1
    assert said.splitlines()[1:] == [f"module.bucket.{kind}.this: forget without its bucket"]


@pytest.mark.parametrize("kind", SETTINGS)
def test_a_forget_of_a_setting_beside_the_other_store_s_bucket_is_refused(kind) -> None:
    other = _forget("aws_s3_bucket", PAPER)
    code, said = _run(other, _forget(kind))
    assert code == 1
    assert said.splitlines()[1:] == [f"module.bucket.{kind}.this: forget without its bucket"]


def test_a_whole_store_detach_passes() -> None:
    # What a rollback's `removed { from = module.bucket }` plans: the bucket and every setting.
    code, said = _run(*(_forget(kind) for kind in ATTACHED))
    assert (code, said) == (0, "the plan changes no protected store and nothing attached to one\n")


def test_a_forget_of_a_setting_naming_both_stores_needs_both_buckets_forgotten() -> None:
    policy = {"bucket": SHADOW, "policy": f"arn:aws:s3:::{PAPER}/*"}
    kind = "aws_s3_bucket_policy"
    shadow = _forget("aws_s3_bucket")
    assert _run(shadow, _forget(kind, before=policy))[0] == 1
    assert _run(shadow, _forget("aws_s3_bucket", PAPER), _forget(kind, before=policy))[0] == 0


def test_a_forget_of_a_setting_whose_bucket_the_plan_does_not_know_is_refused() -> None:
    kind = "aws_s3_bucket_lifecycle_configuration"
    unknown = _forget(kind, before=None, after_unknown=True)
    code, said = _run(_forget("aws_s3_bucket"), unknown)
    assert code == 1 and f"module.bucket.{kind}.this: forget without its bucket" in said


def test_a_forget_of_the_bucket_whose_name_the_plan_does_not_know_passes() -> None:
    # A forget of the bucket itself leaves its data where it is, whatever the plan knows.
    assert _run(_forget("aws_s3_bucket", before=None, after_unknown=True))[0] == 0


def test_a_forget_of_a_setting_naming_the_other_store_after_is_refused() -> None:
    kind = "aws_s3_bucket_policy"
    code, said = _run(_forget("aws_s3_bucket"), _forget(kind, after={"bucket": PAPER}))
    assert code == 1 and f"module.bucket.{kind}.this: forget without its bucket" in said


def test_an_import_of_the_bucket_that_plans_a_forget_does_not_carry_a_setting() -> None:
    # The import is refused on its own line, and the setting's lone forget on another.
    imported = _import("aws_s3_bucket", SHADOW, ["forget"], after=None)
    kind = "aws_s3_bucket_versioning"
    code, said = _run(imported, _forget(kind))
    assert code == 1
    assert f"module.bucket.{kind}.this: forget without its bucket" in said
    plan = {"resource_changes": [imported, _forget(kind)]}
    assert "module.bucket.aws_s3_bucket.this: import/forget" in check.refused(plan)


def test_an_import_of_a_setting_that_plans_a_forget_reads_as_an_import() -> None:
    kind = "aws_s3_bucket_policy"
    code, said = _run(_import(kind, SHADOW, ["forget"], after=None))
    assert code == 1 and said.splitlines()[1:] == [
        check.NAMED,
        f"module.bucket.{kind}.this: import/forget: plans an action the check cannot compare",
        check.ASK,
    ]


def test_the_settings_never_deleted_are_six_of_the_eight() -> None:
    # A delete of encryption or the lifecycle rules stays overridable once read in `tofu show`.
    assert set(SETTINGS) - check.NEVER_DELETED == {
        "aws_s3_bucket_server_side_encryption_configuration",
        "aws_s3_bucket_lifecycle_configuration",
    }
    assert check.NEVER_DELETED <= set(SETTINGS)


@pytest.mark.parametrize("actions", [["delete"], ["delete", "create"], ["create", "delete"]])
@pytest.mark.parametrize("kind", sorted(check.NEVER_DELETED))
def test_an_override_does_not_pass_a_delete_or_a_replace_of_a_setting_never_deleted(
    kind, actions
) -> None:
    sides = {"before": {"bucket": SHADOW}, "after": {"bucket": SHADOW}}
    deleted = _change(f"module.bucket.{kind}.this", kind, actions, **sides)
    code, said = _run(deleted, argv=["--override", "pr 1"])
    assert code == 1
    assert said.startswith("::error::") and "no override passes" in said
    assert said.splitlines()[1:] == [f"module.bucket.{kind}.this: {'/'.join(actions)}"]


@pytest.mark.parametrize("argv", [[], ["--override", "pr 1"]])
def test_a_refusal_names_the_lines_no_override_passes_first_and_the_rest_after(argv) -> None:
    # The rest can be the cause, such as the bucket's own delete where a rollback's `removed`
    # block misses it, so it still prints, under its own line.
    kind = "aws_s3_bucket_notification"
    deleted = _change(f"module.bucket.{kind}.this", kind, ["delete"], before={"bucket": SHADOW})
    lifecycle = "aws_s3_bucket_lifecycle_configuration"
    expiring = _change(
        f"module.bucket.{lifecycle}.this", lifecycle, ["update"], before={"bucket": SHADOW}
    )
    code, said = _run(deleted, expiring, argv=argv)
    assert code == 1
    assert said.startswith("::error::") and "no override passes" in said
    assert said.splitlines()[1:] == [
        f"module.bucket.{kind}.this: delete",
        check.ALSO,
        f"module.bucket.{lifecycle}.this: update",
    ]


def test_a_refusal_of_only_lines_no_override_passes_prints_no_rest() -> None:
    code, said = _run(_forget("aws_s3_bucket_policy"))
    assert code == 1
    assert said.splitlines()[1:] == [
        "module.bucket.aws_s3_bucket_policy.this: forget without its bucket"
    ]


def test_a_whole_store_detach_beside_a_read_or_another_bucket_naming_it_passes() -> None:
    # A data source's read, and another bucket whose policy names this one, keep nothing.
    sides = {"before": {"bucket": SHADOW}, "after": {"bucket": SHADOW}}
    read = _change("data.aws_s3_bucket.shadow", "aws_s3_bucket", ["read"], **sides)
    read["mode"] = "data"
    policy = {"bucket": "ithildin-logs", "policy": f"arn:aws:s3:::{SHADOW}"}
    other = _change("aws_s3_bucket.logs", "aws_s3_bucket", ["no-op"], before=policy, after=policy)
    detach = [_forget("aws_s3_bucket"), *(_forget(kind) for kind in SETTINGS)]
    assert _run(*detach, read, other) == (
        0,
        "the plan changes no protected store and nothing attached to one\n",
    )


def test_a_forget_of_a_setting_beside_a_second_entry_of_its_bucket_kept_is_refused() -> None:
    # A state holding two entries for one bucket: forgetting one leaves the other under the
    # code, so the setting's forget is still a lone one.
    decoy = _change("aws_s3_bucket.decoy", "aws_s3_bucket", ["forget"], before={"bucket": SHADOW})
    sides = {"before": {"bucket": SHADOW}, "after": {"bucket": SHADOW}}
    kept = _change("module.bucket.aws_s3_bucket.this", "aws_s3_bucket", ["no-op"], **sides)
    kind = "aws_s3_bucket_notification"
    code, said = _run(decoy, kept, _forget(kind))
    assert code == 1
    assert said.splitlines()[1:] == [f"module.bucket.{kind}.this: forget without its bucket"]


@pytest.mark.parametrize(
    "sides",
    [{"before": None, "after": {"bucket": SHADOW}}, {"before": {"bucket": SHADOW}, "after": None}],
    ids=["created", "deleted"],
)
def test_an_entry_named_for_the_bucket_on_one_side_keeps_it_under_an_override(sides) -> None:
    # A create or a delete of a second entry for the bucket is overridable, yet it still names
    # the bucket, so the setting's forget beside it stays one no override passes.
    decoy = _change("aws_s3_bucket.decoy", "aws_s3_bucket", ["forget"], before={"bucket": SHADOW})
    actions = ["create"] if sides["before"] is None else ["delete"]
    other = _change("aws_s3_bucket.other", "aws_s3_bucket", actions, **sides)
    kind = "aws_s3_bucket_policy"
    code, said = _run(decoy, other, _forget(kind), argv=["--override", "pr 1"])
    assert code == 1
    assert f"module.bucket.{kind}.this: forget without its bucket" in said.splitlines()


def test_a_refusal_with_nothing_final_says_the_owner_may_override_it() -> None:
    kind = "aws_s3_bucket_lifecycle_configuration"
    expiring = _change(f"module.bucket.{kind}.this", kind, ["update"], before={"bucket": SHADOW})
    code, said = _run(expiring)
    assert code == 1 and "no override passes" not in said and "Only the owner overrides" in said


def test_an_override_does_not_pass_a_lone_forget() -> None:
    kind = "aws_s3_bucket_lifecycle_configuration"
    code, said = _run(_forget(kind), argv=["--override", "pr 1"])
    assert code == 1 and said.splitlines()[1:] == [
        f"module.bucket.{kind}.this: forget without its bucket"
    ]


@pytest.mark.parametrize(
    "kind",
    ["aws_s3_bucket_server_side_encryption_configuration", "aws_s3_bucket_lifecycle_configuration"],
)
def test_an_override_passes_a_delete_of_encryption_or_the_lifecycle_rules(kind) -> None:
    deleted = _change(f"module.bucket.{kind}.this", kind, ["delete"], before={"bucket": SHADOW})
    assert _run(deleted)[0] == 1
    assert _run(deleted, argv=["--override", "pr 1"])[0] == 0


@pytest.mark.parametrize("kind", sorted(check.NEVER_DELETED))
def test_an_override_passes_an_update_of_a_setting_never_deleted(kind) -> None:
    sides = {"before": {"bucket": SHADOW}, "after": {"bucket": SHADOW}}
    changed = _change(f"module.bucket.{kind}.this", kind, ["update"], **sides)
    assert _run(changed, argv=["--override", "pr 1"])[0] == 0


def _runbook_section(heading: str) -> str:
    text = RUNBOOK.read_text()
    start = text.index(f"#### {heading}\n")
    return text[start : text.index("\n#### ", start + 1)]


def test_the_runbook_names_each_line_never_overridden() -> None:
    section = _runbook_section("Check a plan before an apply")
    rule = section.index("Two kinds of refused change are never overridden.")
    assert section.index("1. **A `delete` or a replace of one of six settings.**") > rule
    assert "Whether or not an override is given, it says that no override passes them" in section
    assert "It then prints the rest under a line of their own." in section
    assert f"`{check.LONE_FORGET}`" in section
    for kind in check.NEVER_DELETED:
        assert f"`{kind}`" in section


def test_the_runbook_reads_each_setting_the_module_attaches() -> None:
    section = _runbook_section("Roll a change to a protected store back and forward")
    rows = re.findall(r"^\| [^|]+ \| `(aws_s3_\w+)` \|", section, flags=re.MULTILINE)
    assert sorted(rows) == sorted(SETTINGS)


def test_a_forget_of_a_setting_on_another_bucket_passes() -> None:
    assert _run(_forget("aws_s3_bucket_policy", "some-other-bucket"))[0] == 0


def test_the_roll_forward_covers_the_store_and_what_it_attaches() -> None:
    # The lifecycle rules can expire the journal and the policy can expose it, so a list read
    # from the module that missed them would test the wrong imports.
    wanted = {"aws_s3_bucket", "aws_s3_bucket_lifecycle_configuration", "aws_s3_bucket_policy"}
    assert wanted <= set(ATTACHED)


def _import(kind: str, name: str, actions: list[str] | None = None, **sides) -> dict:
    sides = {"before": {"bucket": SHADOW}, "after": {"bucket": SHADOW}, **sides}
    return _change(
        f"module.bucket.{kind}.this", kind, actions or ["no-op"], importing={"id": name}, **sides
    )


def test_a_roll_forward_that_imports_the_store_by_its_own_name_passes() -> None:
    # OpenTofu 1.13.1 plans an import that changes nothing as `no-op` with `importing.id`
    # beside it, as #657's plan audit measured.
    code, said = _run(*(_import(kind, SHADOW) for kind in ATTACHED))
    assert (code, said) == (0, "the plan changes no protected store and nothing attached to one\n")


@pytest.mark.parametrize("kind", ATTACHED)
def test_an_import_by_another_bucket_s_name_is_refused(kind) -> None:
    # The id comparison alone refuses this: the import changes nothing, and it names a
    # protected bucket, so without the comparison it would pass.
    code, said = _run(_import(kind, "ithildin-runtime-paper"))
    assert code == 1
    assert f"module.bucket.{kind}.this: import/no-op" in said
    # The id, which is a value, is never printed.
    assert "ithildin-runtime-paper" not in said and SHADOW not in said


def test_an_import_that_also_changes_a_lifecycle_rule_is_refused() -> None:
    # A rule that expires a prefix would expire the journal, so an import of a store's
    # lifecycle rules passes only where it changes nothing.
    kind = "aws_s3_bucket_lifecycle_configuration"
    expire = {"bucket": SHADOW, "rule": [{"expiration": [{"days": 1}], "filter": [{}]}]}
    code, said = _run(_import(kind, SHADOW, ["update"], after=expire))
    assert code == 1
    assert f"module.bucket.{kind}.this: import/update" in said


@pytest.mark.parametrize(
    "sides",
    [
        # The store's name under another key, as a Cloud Control resource names it.
        {"before": {"bucket_name": SHADOW}, "after": {"bucket_name": SHADOW}},
        # A resource attached to another bucket that writes into the store.
        {"before": {"bucket": "src", "to": SHADOW}, "after": {"bucket": "src", "to": SHADOW}},
        # The configuration names one bucket and the import read another.
        {"before": {"bucket": SHADOW}, "after": {"bucket": "ithildin-runtime-paper"}},
        {"before": None, "after": {"bucket": SHADOW}},
    ],
)
def test_an_import_whose_resource_does_not_name_the_imported_bucket_is_refused(sides) -> None:
    kind = "aws_s3_bucket_replication_configuration"
    code, said = _run(_import(kind, SHADOW, **sides))
    # The refusal line shows the check refused on purpose, rather than failed to read the plan.
    assert code == 1 and f"module.bucket.{kind}.this: import/no-op" in said


@pytest.mark.parametrize("name", [f"{SHADOW},123456789012", f"{SHADOW}/journal/x", None, [SHADOW]])
def test_an_import_by_more_or_other_than_the_bucket_s_name_is_refused(name) -> None:
    kind = "aws_s3_bucket_lifecycle_configuration"
    code, said = _run(_import(kind, name))
    assert code == 1 and f"module.bucket.{kind}.this: import/no-op" in said


@pytest.mark.parametrize("actions", [["read"], ["forget"]])
def test_an_import_that_plans_anything_but_no_op_is_refused(actions) -> None:
    # OpenTofu plans an import that changes nothing as `no-op`, so any other action on an
    # import is a change, or a plan the check does not know.
    code, said = _run(_import("aws_s3_bucket", SHADOW, actions))
    assert code == 1 and f"module.bucket.aws_s3_bucket.this: import/{actions[0]}" in said


def test_an_import_by_another_bucket_s_name_as_opentofu_plans_it_is_refused() -> None:
    # The import reads the other bucket into `before`, and the code still names this one, so
    # OpenTofu plans a replace beside the import.
    # This pins the plan's measured shape, which two checks each refuse alone, the actions and
    # the resource's bucket after the import, so it guards neither. The tests above guard each.
    paper = "ithildin-runtime-paper"
    imported = _import("aws_s3_bucket", paper, ["delete", "create"], before={"bucket": paper})
    code, said = _run(imported)
    assert code == 1 and "module.bucket.aws_s3_bucket.this: import/delete/create" in said


# A store added later, whose name a revert of the change that created it took out of PROTECTED.
# Its bucket has Object Lock, as every protected store's does, and a plan made with refresh
# holds AWS's flag in `before`.
LATER = "ithildin-runtime-later"
LOCKED = {"bucket": LATER, "object_lock_enabled": True}


def _later(kind: str, actions: list[str], **sides) -> dict:
    sides = {"before": LOCKED if kind == "aws_s3_bucket" else {"bucket": LATER}, **sides}
    return _change(f"module.bucket.{kind}.this", kind, actions, **sides)


# What a revert deletes where its `removed` block is missing: the bucket and three settings.
REVERTED = (
    "aws_s3_bucket",
    "aws_s3_bucket_lifecycle_configuration",
    "aws_s3_bucket_policy",
    "aws_s3_bucket_versioning",
)


def test_a_store_missing_from_protected_is_not_in_the_list() -> None:
    # The tests below mean something only while the list does not hold the name.
    assert LATER not in check.PROTECTED


@pytest.mark.parametrize("argv", [[], ["--override", "pr 1"]])
def test_a_revert_that_deletes_a_locked_store_missing_from_protected_is_refused(argv) -> None:
    code, said = _run(*(_later(kind, ["delete"], after=None) for kind in REVERTED), argv=argv)
    assert code == 1
    assert said.startswith("::error::") and "no override passes" in said
    lines = said.splitlines()
    assert lines[1:4] == [
        "module.bucket.aws_s3_bucket_policy.this: delete",
        "module.bucket.aws_s3_bucket_versioning.this: delete",
        check.ALSO,
    ]
    assert any(line.startswith("module.bucket.aws_s3_bucket.this: delete") for line in lines)
    lifecycle = "module.bucket.aws_s3_bucket_lifecycle_configuration.this: delete"
    assert any(line.startswith(lifecycle) for line in lines)
    assert LATER not in said


def test_a_revert_that_forgets_a_locked_store_missing_from_protected_passes() -> None:
    forgets = (_later(kind, ["forget"], after=None) for kind in ATTACHED)
    code, said = _run(*forgets)
    assert (code, said) == (0, "the plan changes no protected store and nothing attached to one\n")


def test_a_lone_forget_of_a_locked_store_s_setting_is_refused() -> None:
    # The bucket stays under the code, so the plan holds it as a `no-op` with its flag.
    kept = _later("aws_s3_bucket", ["no-op"], after=LOCKED)
    kind = "aws_s3_bucket_lifecycle_configuration"
    code, said = _run(kept, _later(kind, ["forget"], after=None))
    assert code == 1
    assert said.splitlines()[1:] == [f"module.bucket.{kind}.this: {check.LONE_FORGET}"]


def test_a_roll_forward_of_a_locked_store_missing_from_protected_passes() -> None:
    imports = (
        _later(
            kind,
            ["no-op"],
            after=LOCKED if kind == "aws_s3_bucket" else {"bucket": LATER},
            importing={"id": LATER},
        )
        for kind in ATTACHED
    )
    code, said = _run(*imports)
    assert (code, said) == (0, "the plan changes no protected store and nothing attached to one\n")


def test_a_roll_forward_of_a_locked_store_that_changes_a_lifecycle_rule_is_refused() -> None:
    kind = "aws_s3_bucket_lifecycle_configuration"
    bucket = _later("aws_s3_bucket", ["no-op"], after=LOCKED, importing={"id": LATER})
    expire = {"bucket": LATER, "rule": [{"expiration": [{"days": 1}], "filter": [{}]}]}
    rule = _later(kind, ["update"], after=expire, importing={"id": LATER})
    code, said = _run(bucket, rule)
    assert code == 1
    assert f"module.bucket.{kind}.this: import/update" in said
    assert "module.bucket.aws_s3_bucket.this" not in said


@pytest.mark.parametrize(
    "before",
    [
        {"bucket": LATER, "object_lock_enabled": False},
        {"bucket": LATER},
        {"bucket": LATER, "object_lock_enabled": "true"},
    ],
)
def test_a_delete_of_a_bucket_without_object_lock_missing_from_protected_passes(before) -> None:
    deletes = [_later(kind, ["delete"], after=None) for kind in REVERTED]
    deletes[0] = _later("aws_s3_bucket", ["delete"], before=before, after=None)
    assert _run(*deletes)[0] == 0


def test_a_create_that_leaves_object_lock_unknown_adds_no_name() -> None:
    after = {"bucket": LATER}
    unknown = check.protected_names(
        {
            "resource_changes": [
                _change(
                    "x",
                    "aws_s3_bucket",
                    ["create"],
                    after=after,
                    after_unknown={"object_lock_enabled": True},
                )
            ]
        }
    )
    assert unknown == check.PROTECTED


def test_a_create_of_a_locked_bucket_is_refused_until_the_owner_overrides_it() -> None:
    # What `infra/modules/bucket` plans for a new store, whose flag the code sets to true.
    created = _later("aws_s3_bucket", ["create"], before=None, after=LOCKED)
    assert _run(created)[0] == 1
    assert _run(created, argv=["--override", "pr 1"])[0] == 0


def test_a_setting_of_a_locked_store_is_found_only_beside_its_bucket() -> None:
    # A configuration that does not hold the bucket has no flag to read, so there PROTECTED
    # alone finds a store, and its test above keeps every account's bucket in it.
    policy = _later("aws_s3_bucket_policy", ["delete"], after=None)
    assert _run(policy)[0] == 0
    assert _run(_later("aws_s3_bucket", ["no-op"], after=LOCKED), policy)[0] == 1


@pytest.mark.parametrize(
    "flagged",
    [
        # An empty name would match everywhere, so every change would read as protected.
        _change(
            "aws_s3_bucket.x",
            "aws_s3_bucket",
            ["no-op"],
            before={"bucket": "", "object_lock_enabled": True},
        ),
        # Only a bucket's own resource carries the flag that makes it a store.
        _change("null_resource.x", "null_resource", ["no-op"], before=LOCKED),
    ],
)
def test_a_flag_without_a_named_bucket_of_its_own_adds_no_name(flagged) -> None:
    policy = _later("aws_s3_bucket_policy", ["delete"], after=None)
    assert check.protected_names({"resource_changes": [flagged]}) == check.PROTECTED
    assert _run(flagged, policy)[0] == 0


def test_a_forgotten_locked_bucket_still_protects_a_setting_the_plan_deletes() -> None:
    # A revert that keeps the bucket's `removed` block but misses the policy's.
    bucket = _later("aws_s3_bucket", ["forget"], after=None)
    policy = _later("aws_s3_bucket_policy", ["delete"], after=None)
    code, said = _run(bucket, policy)
    assert code == 1 and "module.bucket.aws_s3_bucket_policy.this: delete" in said


def test_a_longer_name_read_from_the_plan_does_not_hide_a_protected_one() -> None:
    # A name that holds shadow's would hide it from a single pattern of every name, and a lone
    # forget of shadow's policy would pass.
    crafted = {"bucket": f"aws:s3:::{SHADOW}", "object_lock_enabled": True}
    forgotten = _change("aws_s3_bucket.x", "aws_s3_bucket", ["forget"], before=crafted)
    kept = _change("aws_s3_bucket.s", "aws_s3_bucket", ["no-op"], before={"bucket": SHADOW})
    policy = _forget("aws_s3_bucket_policy", "other", before={"policy": f"arn:aws:s3:::{SHADOW}/*"})
    code, said = _run(forgotten, kept, policy)
    assert code == 1 and f"aws_s3_bucket_policy.this: {check.LONE_FORGET}" in said


def test_a_dot_in_a_name_read_from_the_plan_matches_only_a_dot() -> None:
    dotted = _change(
        "aws_s3_bucket.x",
        "aws_s3_bucket",
        ["no-op"],
        before={"bucket": "a.b", "object_lock_enabled": True},
    )
    near = _change(
        "aws_s3_bucket_policy.p", "aws_s3_bucket_policy", ["delete"], before={"bucket": "axb"}
    )
    assert _run(dotted, near)[0] == 0
    exact = _change(
        "aws_s3_bucket_policy.p", "aws_s3_bucket_policy", ["delete"], before={"bucket": "a.b"}
    )
    assert _run(dotted, exact)[0] == 1


def test_the_bucket_module_turns_object_lock_on() -> None:
    # A store found by its flag is found only while the module sets it.
    assert re.search(r"^\s*object_lock_enabled\s*=\s*true\s*$", BUCKET_MODULE.read_text(), re.M)


@pytest.mark.parametrize("detail", [{}, {"actions": []}, {"actions": None}])
def test_a_change_to_a_protected_store_that_lists_no_actions_is_refused(detail) -> None:
    # A missing input stops the apply rather than reading as a change that passes.
    change = {"address": "aws_s3_bucket.this", "type": "aws_s3_bucket"}
    change["change"] = {**detail, "before": {"bucket": SHADOW}, "after": None}
    code, said = _run(change)
    assert code == 1 and "aws_s3_bucket.this: no actions" in said


def test_an_import_of_another_bucket_that_writes_into_the_store_is_refused() -> None:
    # Its id is its own bucket's name, yet the bucket it brings back is not a protected store,
    # so it detached none, and what it writes into the store is a change to an attached
    # resource.
    sides = {"before": {"bucket": "src", "to": SHADOW}, "after": {"bucket": "src", "to": SHADOW}}
    kind = "aws_s3_bucket_replication_configuration"
    assert _run(_import(kind, "src", **sides))[0] == 1


def test_an_import_by_a_protected_name_is_found_from_its_id_alone() -> None:
    # The import's id names the store though neither side does, so the check reads the id too.
    imported = _import("aws_s3_bucket", SHADOW, before={"bucket": "x"}, after={"bucket": "x"})
    assert _run(imported)[0] == 1


def test_an_import_of_another_bucket_passes() -> None:
    sides = {"before": {"bucket": "src"}, "after": {"bucket": "src"}}
    assert _run(_import("aws_s3_bucket", "src", ["update"], **sides))[0] == 0


def test_a_change_to_another_bucket_or_another_kind_passes() -> None:
    code, _ = _run(
        _change(
            "aws_s3_bucket_versioning.state",
            "aws_s3_bucket_versioning",
            ["update"],
            before={"bucket": "some-state-bucket"},
            after={"bucket": "some-state-bucket"},
        ),
        _change("aws_sqs_queue.x", "aws_sqs_queue", ["delete"], before={"bucket": SHADOW}),
    )
    assert code == 0


def test_the_owners_override_accepts_the_refused_plan_and_records_its_reason() -> None:
    planted = _change(
        "aws_s3_bucket_lifecycle_configuration.planted",
        "aws_s3_bucket_lifecycle_configuration",
        ["create"],
        after={"bucket": SHADOW},
    )
    code, said = _run(planted, argv=["--override", "first create of live's bucket"])
    assert code == 0
    assert "first create of live's bucket" in said
    assert "aws_s3_bucket_lifecycle_configuration.planted: create" in said


@pytest.mark.parametrize("reason", ["", "   "])
def test_an_override_with_no_reason_is_refused(reason) -> None:
    planted = _change("aws_s3_object.x", "aws_s3_object", ["delete"], before={"bucket": SHADOW})
    assert _run(planted, argv=["--override", reason])[0] == 1


def test_a_refusal_names_the_runbook_section_that_gives_the_override() -> None:
    planted = _change("aws_s3_object.x", "aws_s3_object", ["delete"], before={"bucket": SHADOW})
    said = _run(planted)[1].splitlines()[0]
    section = "Check a plan before an apply"
    assert f'"{section}" says.' in said
    assert f"#### {section}\n" in RUNBOOK.read_text()


def test_an_empty_plan_passes() -> None:
    assert check.main(io.StringIO("{}"), io.StringIO(), []) == 0


@pytest.mark.parametrize(
    ("kind", "after"),
    [
        (
            "aws_s3_bucket_replication_configuration",
            {
                "bucket": "some-source",
                "rule": [{"destination": [{"bucket": f"arn:aws:s3:::{SHADOW}"}]}],
            },
        ),
        ("aws_s3_bucket_logging", {"bucket": "some-source", "target_bucket": SHADOW}),
        (
            "aws_s3_bucket_inventory",
            {
                "bucket": "some-source",
                "destination": [{"bucket": [{"bucket_arn": f"arn:aws:s3:::{SHADOW}"}]}],
            },
        ),
        ("aws_s3_object", {"bucket": f"arn:aws:s3:::{SHADOW}", "key": "journal/x"}),
        ("awscc_s3_bucket", {"bucket_name": SHADOW}),
        (
            "aws_cloudcontrolapi_resource",
            {"type_name": "AWS::S3::Bucket", "desired_state": json.dumps({"BucketName": SHADOW})},
        ),
        (
            "aws_s3control_bucket_lifecycle_configuration",
            {"bucket": f"arn:aws:s3:::{SHADOW}"},
        ),
    ],
)
def test_a_resource_that_names_a_protected_bucket_anywhere_is_refused(kind, after) -> None:
    assert _run(_change(f"{kind}.x", kind, ["update"], before=after, after=after))[0] == 1


@pytest.mark.parametrize("name", [f"{SHADOW}-logs", f"old-{SHADOW}", f"{SHADOW}.example"])
def test_a_bucket_whose_name_only_holds_a_protected_one_passes(name) -> None:
    other = {"bucket": name}
    assert _run(_change("aws_s3_bucket.x", "aws_s3_bucket", ["delete"], before=other))[0] == 0


def test_a_change_that_names_the_bucket_by_its_domain_name_is_refused() -> None:
    after = {"bucket": "some-source", "target": f"{SHADOW}.s3.amazonaws.com"}
    assert (
        _run(_change("aws_s3_bucket_logging.x", "aws_s3_bucket_logging", ["create"], after=after))[
            0
        ]
        == 1
    )


@pytest.mark.parametrize(
    ("kind", "unknown"),
    [
        (
            "aws_s3_bucket_replication_configuration",
            {"rule": [{"destination": [{"bucket": True}]}]},
        ),
        ("aws_s3_bucket_logging", {"target_bucket": True}),
        ("awscc_s3_bucket", {"bucket_name": True}),
        ("aws_cloudcontrolapi_resource", {"desired_state": True}),
        ("awscc_s3_bucket", {"logging_configuration": {"destination_bucket_name": True}}),
        (
            "aws_s3_bucket_analytics_configuration",
            {
                "storage_class_analysis": [
                    {"data_export": [{"destination": [{"s3_bucket_destination": True}]}]}
                ]
            },
        ),
        (
            "aws_s3control_storage_lens_configuration",
            {
                "storage_lens_configuration": [
                    {"data_export": [{"s3_bucket_destination": [{"arn": True}]}]}
                ]
            },
        ),
        ("aws_s3_bucket_inventory", {"destination": True}),
        ("aws_s3_object", True),
    ],
)
def test_a_change_whose_bucket_the_plan_does_not_know_yet_is_refused(kind, unknown) -> None:
    after = {"bucket": "some-source"}
    change = _change(f"{kind}.x", kind, ["create"], after=after, after_unknown=unknown)
    assert _run(change)[0] == 1


# What OpenTofu 1.13.1 with the aws provider 6.73.0 leaves unknown on a create of another bucket
# and of an object in one, copied from a real plan's `tofu show -json`.
REAL_UNKNOWN = {
    "aws_s3_bucket": {
        "acceleration_status": True,
        "acl": True,
        "arn": True,
        "bucket_domain_name": True,
        "bucket_namespace": True,
        "bucket_prefix": True,
        "bucket_region": True,
        "bucket_regional_domain_name": True,
        "cors_rule": True,
        "grant": True,
        "hosted_zone_id": True,
        "id": True,
        "lifecycle_rule": True,
        "logging": True,
        "object_lock_configuration": True,
        "object_lock_enabled": True,
        "policy": True,
        "replication_configuration": True,
        "request_payer": True,
        "server_side_encryption_configuration": True,
        "tags_all": True,
        "versioning": True,
        "website": True,
        "website_domain": True,
        "website_endpoint": True,
    },
    "aws_s3_object": {
        "acl": True,
        "arn": True,
        "bucket_key_enabled": True,
        "checksum_crc32": True,
        "checksum_crc32c": True,
        "checksum_crc64nvme": True,
        "checksum_sha1": True,
        "checksum_sha256": True,
        "content_type": True,
        "etag": True,
        "id": True,
        "kms_key_id": True,
        "override_provider": [],
        "server_side_encryption": True,
        "storage_class": True,
        "tags_all": True,
        "version_id": True,
    },
}


@pytest.mark.parametrize(
    ("kind", "unknown"),
    [
        ("aws_s3_bucket_lifecycle_configuration", {"expected_bucket_owner": True, "id": True}),
        ("aws_s3_access_point", {"bucket_account_id": True, "arn": True, "id": True}),
    ],
)
def test_an_unknown_account_that_owns_another_bucket_passes(kind, unknown) -> None:
    change = _change(
        f"{kind}.x", kind, ["create"], after={"bucket": "other"}, after_unknown=unknown
    )
    assert _run(change)[0] == 0


@pytest.mark.parametrize("kind", sorted(REAL_UNKNOWN))
def test_a_create_of_another_bucket_or_its_object_passes(kind) -> None:
    after = {"bucket": "some-other-bucket"}
    change = _change(f"{kind}.x", kind, ["create"], after=after, after_unknown=REAL_UNKNOWN[kind])
    assert _run(change)[0] == 0


def test_an_inventory_whose_destination_bucket_is_unknown_is_refused() -> None:
    unknown = {"destination": [{"bucket": [{"bucket_arn": True}]}]}
    kind = "aws_s3_bucket_inventory"
    change = _change(f"{kind}.x", kind, ["create"], after={"bucket": "src"}, after_unknown=unknown)
    assert _run(change)[0] == 1


@pytest.mark.parametrize("actions", [["forget", "create"], ["read", "delete"], ["no-op", "update"]])
def test_actions_that_mix_a_passing_one_with_a_change_are_refused(actions) -> None:
    sides = {"before": {"bucket": SHADOW}, "after": {"bucket": SHADOW}}
    assert _run(_change("aws_s3_bucket.this", "aws_s3_bucket", actions, **sides))[0] == 1


@pytest.mark.parametrize("plan", ["", "not json", "[]"])
def test_a_plan_that_cannot_be_read_is_refused(plan) -> None:
    out = io.StringIO()
    assert check.main(io.StringIO(plan), out, []) == 1
    assert out.getvalue().startswith("::error::the plan could not be read")


@pytest.mark.parametrize(
    "reason", ["two\nlines", "a\rb", "x ::error::forged", "x%0A##[error]forged", "a\x1bb"]
)
def test_an_override_that_could_start_a_workflow_command_is_refused(reason) -> None:
    planted = _change("aws_s3_object.x", "aws_s3_object", ["delete"], before={"bucket": SHADOW})
    code, said = _run(planted, argv=["--override", reason])
    assert code == 1 and "forged" not in said


def test_the_refused_changes_are_listed_sorted() -> None:
    plan = {
        "resource_changes": [
            _change("aws_s3_object.z", "aws_s3_object", ["delete"], before={"bucket": SHADOW}),
            _change("aws_s3_bucket.a", "aws_s3_bucket", ["delete"], before={"bucket": SHADOW}),
        ]
    }
    lines = check.refused(plan)
    assert lines == sorted(lines) and len(lines) == 2


def _versioning(status: str) -> dict:
    return {"bucket": SHADOW, "versioning_configuration": [{"status": status}]}


SUSPEND = _change(
    "module.bucket.aws_s3_bucket_versioning.this",
    "aws_s3_bucket_versioning",
    ["update"],
    before=_versioning("Enabled"),
    after=_versioning("Suspended"),
)
RESTORE = _change(
    "module.bucket.aws_s3_bucket_versioning.this",
    "aws_s3_bucket_versioning",
    ["update"],
    before=_versioning("Suspended"),
    after=_versioning("Enabled"),
)


@pytest.mark.parametrize("argv", [[], ["--override", "pr 1"]])
def test_a_change_that_narrows_a_protection_is_named_under_its_own_heading(argv) -> None:
    tags = _change(
        "module.bucket.aws_s3_bucket.this",
        "aws_s3_bucket",
        ["update"],
        before={"bucket": SHADOW, "force_destroy": False, "tags": {}},
        after={"bucket": SHADOW, "force_destroy": False, "tags": {"a": "1"}},
    )
    code, said = _run(SUSPEND, tags, argv=argv)
    assert code == (0 if argv else 1)
    assert said.splitlines()[1:] == [
        check.NAMED,
        "module.bucket.aws_s3_bucket_versioning.this: update: suspends versioning",
        check.ASK,
        check.UNNAMED,
        "module.bucket.aws_s3_bucket.this: update",
    ]


def test_a_repair_under_an_override_names_nothing() -> None:
    code, said = _run(RESTORE, argv=["--override", "pr 1"])
    assert code == 0 and check.NAMED not in said
    assert said.splitlines()[1:] == ["module.bucket.aws_s3_bucket_versioning.this: update"]


def test_the_override_s_reason_changes_no_line() -> None:
    # Row 8 of #816: a merged pull request naming the change does not make it pass.
    plain = _run(SUSPEND, argv=["--override", "pr 1"])[1].splitlines()[1:]
    named = _run(SUSPEND, argv=["--override", "pr 816 means this change"])[1].splitlines()[1:]
    assert plain == named and check.NAMED in plain


def test_a_line_no_override_passes_is_not_named_twice() -> None:
    deleted = _change(
        "module.bucket.aws_s3_bucket_policy.this",
        "aws_s3_bucket_policy",
        ["delete"],
        before={"bucket": SHADOW, "policy": "{}"},
        after=None,
    )
    code, said = _run(deleted, argv=["--override", "pr 1"])
    assert code == 1 and check.NAMED not in said


def test_the_runbook_states_the_test_naming_the_heading() -> None:
    section = _runbook_section("Check a plan before an apply")
    heading = check.NAMED.removesuffix(":")
    assert f"`{heading}`" in section
    assert "Before any override on a protected store, ask the owner in chat." not in section
    # The ruling on #816 binds these words, so a reversed or deleted rule fails here.
    for sentence in (
        "An override passes a plan with no line under that heading, whatever the code, a pull "
        "request or another step says.",
        "Fix any other line in a pull request, and never override it.",
    ):
        assert sentence in section
    # The ruling on #741 adds a third case, a narrowing a Decisions entry records the owner
    # ruling. The block is pinned whole, numbers and indents included, so a case dropped,
    # added or loosened, or a condition moved out of case 3, fails here.
    assert (
        "A line there passes only on the owner's yes in chat, and only in one of three cases.\n\n"
        "1. The change removes or narrows no protection of the store's data or its events "
        "compared with what AWS holds now.\n"
        "2. The change is a read grant to one of the platform's own roles.\n"
        "3. The change is a narrowing the owner has ruled, where all three of these hold.\n"
        "   1. An entry of design.md's [Decisions](design.md#decisions) records the owner's own "
        "ruling of the narrowing, with a link to it, as entry 3 of 2026-12-18 does for the "
        "owner's plain delete under `runs/`.\n"
        "   2. Every statement the named line lists is one that entry names, changed as it says.\n"
        "   3. The line names no other change, such as one outside the statements or one the "
        "check cannot place.\n\n"
        "Ask naming the line and what it changes, for a read grant the role and the statement, "
        "and for a narrowing the owner ruled the Decisions entry. For a create, first read what "
        "AWS holds,"
    ) in section
    assert "This doc proposes one more case" not in section
    assert "Until the owner rules" not in section


def test_a_line_the_check_does_not_compare_is_named_under_an_override() -> None:
    change = _change(
        "module.bucket.aws_s3_bucket.this",
        "aws_s3_bucket",
        ["update"],
        before={"bucket": SHADOW, "acl": "private"},
        after={"bucket": SHADOW, "acl": "public-read"},
    )
    code, said = _run(change, argv=["--override", "pr 1"])
    assert code == 0
    assert said.splitlines()[1:] == [
        check.NAMED,
        "module.bucket.aws_s3_bucket.this: update: changes what the check does not compare",
        check.ASK,
    ]


def test_a_change_that_lists_no_actions_is_named_under_an_override() -> None:
    change = {"address": "aws_s3_bucket.this", "type": "aws_s3_bucket"}
    change["change"] = {"actions": [], "before": {"bucket": SHADOW}, "after": None}
    code, said = _run(change, argv=["--override", "pr 1"])
    assert code == 0
    assert said.splitlines()[1:] == [
        check.NAMED,
        "aws_s3_bucket.this: no actions: lists no actions the check can read",
        check.ASK,
    ]


def test_a_refusal_no_override_passes_still_names_what_narrows_a_protection() -> None:
    deleted = _change(
        "module.bucket.aws_s3_bucket_policy.this",
        "aws_s3_bucket_policy",
        ["delete"],
        before={"bucket": SHADOW, "policy": "{}"},
        after=None,
    )
    code, said = _run(deleted, SUSPEND, argv=["--override", "pr 1"])
    assert code == 1
    assert said.splitlines()[1:] == [
        "module.bucket.aws_s3_bucket_policy.this: delete",
        check.ALSO,
        check.NAMED,
        "module.bucket.aws_s3_bucket_versioning.this: update: suspends versioning",
        check.ASK,
    ]


def test_an_import_that_weakens_what_aws_holds_is_named_by_the_check() -> None:
    # Row 9 of #816: a forget detached the setting, someone weakened it by hand, and the roll
    # forward's import brings it back with the code's value.
    change = _change(
        "module.bucket.aws_s3_bucket_versioning.this",
        "aws_s3_bucket_versioning",
        ["update"],
        before=_versioning("Enabled"),
        after=_versioning("Suspended"),
        importing={"id": SHADOW},
    )
    code, said = _run(change, argv=["--override", "pr 1"])
    assert code == 0
    assert said.splitlines()[1:] == [
        check.NAMED,
        "module.bucket.aws_s3_bucket_versioning.this: import/update: suspends versioning",
        check.ASK,
    ]


def test_the_printed_instruction_states_the_owner_s_whole_rule() -> None:
    assert check.ASK == (
        "Each line above passes only on the owner's yes in chat, and only where it removes or "
        "narrows no protection, where it is a read grant to one of the platform's own roles, or "
        "where an entry of docs/design.md's Decisions records the owner's own ruling of it with a "
        "link, names every statement it lists, changed as it says, and it names no other change, as "
        'docs/what-a-person-runs.md\'s "Check a plan before an apply" says.'
    )
