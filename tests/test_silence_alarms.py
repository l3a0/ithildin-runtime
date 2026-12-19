"""Every alarm that pages on a missing report judges exactly its own bound.

CloudWatch fetches more periods than an alarm asks for. Where those hold at least as
many real readings as the alarm needs, it judges by the newest real ones and ignores the
missing-data setting, per AWS's page on missing data. So a single 24-hour period held the
drift check's silence alarm OK through 48 hours with no run (#807). An alarm that reads
its metric in hourly periods through `FILL(m1, 0)` has no missing hour, so CloudWatch
judges the bound's own hours, and it fires once every one of them reads 0.

These tests hold each alarm whose missing data counts as breaching, wherever infra/ holds
one, to that form. The OpenTofu test beside each module pins its own settings.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

# Each alarm that pages on a missing report, with the count of hourly periods its bound spans.
BOUNDS = {
    "infra/modules/drift/main.tf:silent": "local.timing.bound_hours",
    "infra/modules/bootstrap/promotion.tf:promotion_silent": "local.promotion_bound_hours",
    "infra/modules/session_ready/main.tf:pulse": "96",
}

# The metric each reads, as its block names it.
METRICS = {
    "infra/modules/drift/main.tf:silent": '"Ran"',
    "infra/modules/bootstrap/promotion.tf:promotion_silent": '"Ran"',
    "infra/modules/session_ready/main.tf:pulse": "local.pulse",
}


def _alarms() -> dict[str, str]:
    """Each `aws_cloudwatch_metric_alarm` under infra/, by file and name, as its block's text."""
    found = {}
    for path in sorted((ROOT / "infra").rglob("*.tf")):
        if ".terraform" in path.parts:
            continue
        text = path.read_text()
        for match in re.finditer(
            r'^resource "aws_cloudwatch_metric_alarm" "(\w+)" \{$', text, re.M
        ):
            end = text.index("\n}\n", match.end())
            found[f"{path.relative_to(ROOT).as_posix()}:{match.group(1)}"] = text[match.end() : end]
    return found


def _setting(block: str, name: str) -> str | None:
    """A top-level setting's value as written, or None where the block does not set it."""
    values = re.findall(rf"^  {name}\s*=\s*(.+)$", block, re.M)
    assert len(values) <= 1, name
    return values[0].strip() if values else None


def test_each_alarm_that_pages_on_a_missing_report_is_listed() -> None:
    breaching = {
        key for key, block in _alarms().items()
        if _setting(block, "treat_missing_data") == '"breaching"'
    }  # fmt: skip
    assert breaching == set(BOUNDS)


def test_each_alarm_that_pages_on_a_missing_report_fills_hourly_periods_over_its_bound() -> None:
    alarms = _alarms()
    for key, bound in BOUNDS.items():
        block = alarms[key]
        # No metric of its own, which CloudWatch would judge by its own periods.
        for name in ("namespace", "metric_name", "statistic", "extended_statistic", "period"):
            assert _setting(block, name) is None, (key, name)
        # One hourly period for each hour of the bound, and every one of them reading 0.
        assert _setting(block, "evaluation_periods") == bound, key
        assert _setting(block, "datapoints_to_alarm") == bound, key
        assert _setting(block, "threshold") == "1", key
        assert _setting(block, "comparison_operator") == '"LessThanThreshold"', key
        # The alarm reads the fill alone, over one metric read in hourly periods.
        queries = re.findall(r"^  metric_query \{$(.*?)^  \}$", block, re.M | re.S)
        assert len(queries) == 2, key
        (returned,) = [q for q in queries if re.search(r"^    return_data = true$", q, re.M)]
        assert re.search(r'^    expression\s*=\s*"FILL\(m1, 0\)"$', returned, re.M), key
        (metric,) = [q for q in queries if q is not returned]
        assert re.search(r'^    id\s*=\s*"m1"$', metric, re.M), key
        assert re.search(r"^      period\s*=\s*3600$", metric, re.M), key
        assert re.search(rf"^      metric_name\s*=\s*{re.escape(METRICS[key])}$", metric, re.M), key
