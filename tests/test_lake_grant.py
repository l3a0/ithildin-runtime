"""The data role's own grant on marketlake's live prefix is no wider than marketlake's.

marketlake's README, under "Read the bucket from another AWS account", lets a reader list and
read the live segments only under `<prefix>-live/journal/*`. The data role's pinned policies
under `infra/modules/bootstrap/tests/policies/` must grant no more of the live prefix than
that, so the runtime holds least privilege on its own side, whatever marketlake's bucket
policy allows. `tofu test` holds `roles.tf` to those files, and this holds the files to
marketlake's grant and to what the data worker reads.
"""

from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path

import pytest
from lake.unsealed import segment_prefix

from ithildinruntime.data.sealed import partition_key

POLICIES = Path(__file__).resolve().parents[1] / "infra/modules/bootstrap/tests/policies"
# The pinned policies grant the lake under the prefix `lake` in the bucket `example-lake`.
LIVE = "lake-live/"
# marketlake's published key for the live segments, from its README.
MARKETLAKE_LIVE_GRANT = "lake-live/journal/*"
BUCKET = "arn:aws:s3:::example-lake"


def _like(pattern: str, value: str) -> bool:
    """IAM's StringLike: `*` matches any run of characters, slashes included, and `?` one."""
    body = "".join(".*" if c == "*" else "." if c == "?" else re.escape(c) for c in pattern)
    return re.fullmatch(body, value) is not None


def _statements(environment: str) -> list[dict]:
    return json.loads((POLICIES / environment / "data.json").read_text())["Statement"]


def _statement(environment: str, sid: str) -> dict:
    found = [s for s in _statements(environment) if s.get("Sid") == sid]
    assert len(found) == 1, f"{environment}'s data policy holds {len(found)} {sid} statements"
    return found[0]


def _each(value: str | list[str] | None) -> list[str]:
    """A policy element as a list, since IAM takes one string or a list of them."""
    return [value] if isinstance(value, str) else list(value or [])


# What a statement must match, by IAM's wildcards, to read or list marketlake's bucket.
_READS = ("s3:getobject", "s3:getobjectversion", "s3:listbucket")
_LAKE = (BUCKET, BUCKET + "/lake/x", BUCKET + "/lake-live/x", BUCKET + "/lake-live/journal/x")


def _on_the_lake(environment: str) -> list[dict]:
    """Every statement that allows a read or a list of marketlake's bucket, under whatever Sid.

    It matches actions and resources by IAM's wildcards, so `s3:*` on `*` counts. Actions
    compare without case, as IAM's do.
    """
    return [
        s
        for s in _statements(environment)
        if s["Effect"] == "Allow"
        and any(_like(a.lower(), r) for a in _each(s.get("Action")) for r in _READS)
        and any(_like(p, r) for p in _each(s.get("Resource")) for r in _LAKE)
    ]


def _listed(environment: str) -> list[str]:
    return _statement(environment, "ListTheLake")["Condition"]["StringLike"]["s3:prefix"]


def _read(environment: str) -> list[str]:
    resources = _statement(environment, "ReadTheLake")["Resource"]
    return [r.removeprefix(BUCKET + "/") for r in resources]


@pytest.mark.parametrize("environment", ["shadow", "paper"])
@pytest.mark.parametrize("granted", [_listed, _read], ids=["list", "read"])
def test_the_role_grants_no_more_of_the_live_prefix_than_marketlake(environment, granted) -> None:
    live = [p for p in granted(environment) if p.startswith(LIVE)]
    assert live == [MARKETLAKE_LIVE_GRANT]
    # Neither the whole live prefix nor a key beside journal/ is granted.
    for outside in (LIVE, "lake-live/reports/x", "lake-live/x.parquet"):
        assert not any(_like(p, outside) for p in granted(environment))


@pytest.mark.parametrize("environment", ["shadow", "paper"])
def test_no_statement_under_another_name_grants_more_of_the_live_prefix(environment) -> None:
    # An Allow with NotAction or NotResource grants what it does not name, which no check
    # here can bound, so the data role holds none.
    for statement in _statements(environment):
        if statement["Effect"] == "Allow":
            assert "NotAction" not in statement and "NotResource" not in statement
    granted = []
    for statement in _on_the_lake(environment):
        granted += [r.removeprefix(BUCKET + "/") for r in _each(statement["Resource"])]
        granted += statement.get("Condition", {}).get("StringLike", {}).get("s3:prefix", [])
    assert sorted(p for p in granted if p.startswith(LIVE)) == [MARKETLAKE_LIVE_GRANT] * 2
    assert {s["Sid"] for s in _on_the_lake(environment)} == {"ReadTheLake", "ListTheLake"}


@pytest.mark.parametrize("environment", ["shadow", "paper"])
def test_the_two_statements_allow_the_reads_the_worker_makes(environment) -> None:
    listing = _statement(environment, "ListTheLake")
    assert (listing["Effect"], listing["Action"], listing["Resource"]) == (
        "Allow",
        ["s3:ListBucket"],
        [BUCKET],
    )
    assert listing["Condition"] == {"StringLike": {"s3:prefix": ["lake/*", MARKETLAKE_LIVE_GRANT]}}
    reading = _statement(environment, "ReadTheLake")
    assert reading["Effect"] == "Allow"
    assert set(reading["Action"]) == {"s3:GetObject", "s3:GetObjectVersion"}
    assert reading["Resource"] == [f"{BUCKET}/lake/*", f"{BUCKET}/{MARKETLAKE_LIVE_GRANT}"]


@pytest.mark.parametrize("environment", ["shadow", "paper"])
def test_the_data_workers_listing_and_reads_still_fall_inside_the_role(environment) -> None:
    prefix = LIVE + segment_prefix("GLD", date(2026, 12, 3))
    assert any(_like(p, prefix) for p in _listed(environment))
    key = prefix + "segment.parquet"
    assert any(_like(p, key) for p in _read(environment))
    # The sealed lake, which this change leaves alone, still reads and lists.
    sealed = "lake/" + partition_key("GLD", date(2026, 12, 3))
    assert any(_like(p, sealed) for p in _read(environment))
    assert any(_like(p, sealed.rpartition("/")[0] + "/") for p in _listed(environment))
    assert not _like("lake-live/journal/*", "LAKE-LIVE/journal/x")
