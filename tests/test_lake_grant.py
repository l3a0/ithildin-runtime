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


def _statement(environment: str, sid: str) -> dict:
    policy = json.loads((POLICIES / environment / "data.json").read_text())
    [statement] = [s for s in policy["Statement"] if s.get("Sid") == sid]
    return statement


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
def test_the_data_workers_listing_and_reads_still_fall_inside_the_role(environment) -> None:
    prefix = LIVE + segment_prefix("GLD", date(2026, 12, 3))
    assert any(_like(p, prefix) for p in _listed(environment))
    key = prefix + "segment.parquet"
    assert any(_like(p, key) for p in _read(environment))
