"""The supervisor's report to its environment's session-ready check, a CloudWatch metric.

07-deployment.md's `##### What the session-ready check catches` gives the rule:
the supervisor reports once its plan is stored or read, and an alarm due each
weekday morning pages when no report came. The check's module in
`infra/modules/session_ready` writes a 0 to the same metric at the due time,
from EventBridge Scheduler, and the alarm reads the largest value of each five
minutes. So a period with the 0 and no report from this adapter is a missed
report, and a period with neither is nothing due.

The metric sits in a namespace of its own, `NAMESPACE`, because a grant to
write metrics can be narrowed to a namespace and no further. So the
supervisor's grant reaches this namespace alone, and within it the schedule's
`Pulse` and every deployment's `Ready` in the account. Its one dimension names
the deployment, so each deployment in an environment has a check of its own.
"""

from __future__ import annotations

from typing import Any

__all__ = ["DIMENSION", "METRIC", "NAMESPACE", "CloudWatchReady"]

NAMESPACE = "Ithildin/SessionReady"
METRIC = "Ready"
DIMENSION = "Deployment"


class CloudWatchReady:
    """Reports one `Ready` value of 1 for a deployment on each call, through `client`."""

    def __init__(self, client: Any, deployment: str) -> None:
        self._client = client
        self._deployment = deployment

    def __call__(self) -> None:
        self._client.put_metric_data(
            Namespace=NAMESPACE,
            MetricData=[
                {
                    "MetricName": METRIC,
                    "Dimensions": [{"Name": DIMENSION, "Value": self._deployment}],
                    "Value": 1.0,
                    "Unit": "Count",
                }
            ],
        )
