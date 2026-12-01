"""The supervisor's report to the session-ready check: one value of 1, in its own namespace.

`infra/modules/session_ready` grants the supervisor `cloudwatch:PutMetricData` on
this namespace alone and reads this metric and dimension, so a test holds the
adapter and the module to the same three names.
"""

from __future__ import annotations

import re
from pathlib import Path

from ithildinruntime.adapters import CloudWatchReady
from ithildinruntime.adapters.ready import DIMENSION, METRIC, NAMESPACE

MODULE = Path(__file__).parents[1] / "infra" / "modules" / "session_ready" / "main.tf"


class Client:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def put_metric_data(self, **call) -> None:
        self.calls.append(call)


def test_each_report_is_one_value_of_one_for_its_deployment() -> None:
    client = Client()
    CloudWatchReady(client, "shadow")()
    assert client.calls == [
        {
            "Namespace": "Ithildin/SessionReady",
            "MetricData": [
                {
                    "MetricName": "Ready",
                    "Dimensions": [{"Name": "Deployment", "Value": "shadow"}],
                    "Value": 1.0,
                    "Unit": "Count",
                }
            ],
        }
    ]


def test_the_module_reads_the_names_the_adapter_writes() -> None:
    text = MODULE.read_text()
    found = dict(re.findall(r'^\s*(namespace|metric|dimension)\s*=\s*"([^"]+)"', text, re.M))
    assert found == {"namespace": NAMESPACE, "metric": METRIC, "dimension": DIMENSION}


ROOT = Path(__file__).resolve().parents[1]


def _runbook_rows() -> set[str]:
    """The first cell of every table row in the runbook."""
    rows = set()
    for line in (ROOT / "docs" / "halts-and-drills.md").read_text().splitlines():
        if line.startswith("| ") and not line.startswith("| ---"):
            rows.add(line.split(" | ")[0][2:].strip())
    return rows


def test_each_session_ready_page_names_a_row_the_runbook_holds() -> None:
    module = (ROOT / "infra" / "modules" / "session_ready" / "main.tf").read_text()
    named = re.findall(r"Runbook: docs/halts-and-drills\.md, ([^\"]+)\"", module)
    # One page for a missed report and one for the schedule that stopped writing.
    assert len(named) == 2
    rows = _runbook_rows()
    assert [row for row in named if row not in rows] == []
