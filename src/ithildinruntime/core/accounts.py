"""Each account the release knows: its environment, deployment, bucket, region and strategies.

`runtime/deployment.py` builds each environment on AWS from this table, and the
`ithildin` tool in `runtime.ithildin` reads it to find an account's bucket.
The tool may import only `core`, `adapters`, `journal` and `runtime.opening`, as
docs/architecture/05-building-blocks.md's import rule draws, so the table lives
here, where both can read the one copy.

Four rules hold. tests/test_ithildin.py holds the first and the third,
tests/test_drill_strategy.py the fourth, and the second is a rule for whoever
edits the table.

1. **No live account.** The tool reaches only an account this table names, so
   it cannot reach live, and the operator's limit on live holds by the tool
   knowing no live account. Adding a live account is #11's.
2. **Names, never secrets.** The account is the platform's alias, and the
   broker account behind it stays under the environment's parameter path,
   because this repository and the image are public.
3. **One copy.** Each environment on AWS in `runtime/deployment.py` takes its
   bucket, region and deployment's account from here, and its deployment's
   strategies equal the account's. A row that names `OnOneMachine`, as `ci`
   does, runs with no AWS and names an alias, `ci1`, that this table holds no
   row for, so the tool cannot reach it.
4. **No drill strategy on a live account.** A strategy in `DRILL_STRATEGIES` trades no
   edge and exists to send an order at every decision, so an account of live
   mode that lists one is refused by name, and so is a live environment in
   `runtime/deployment.py` that runs one, since a row there needs no account.
   The refusal is checked before the first rule's, so it still holds once #11
   admits a live account.

`IMAGE_SCHEDULES` lives here for the same reason. `ithildin bundle set` compares the times the
image's strategies decide at with a bundle's, so the tool has to read them too.

Shadow1 and paper1 each run `drill_rest` alone. chan_bollinger, which they ran
before it, is retired, and the risk stage halts on two strategies until #11
lifts that. design.md's `## Decisions` records both, under 2026-12-07 and
2026-12-28.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import time
from types import MappingProxyType

from .records import Mode
from .sessions import ExchangeTime, ScheduleTime

__all__ = [
    "ACCOUNTS",
    "BUNDLE_STRATEGIES",
    "DRILL_STRATEGIES",
    "IMAGE_SCHEDULES",
    "Account",
    "account",
]

# Each strategy that trades no edge and exists for drills, which no live account may run.
DRILL_STRATEGIES = frozenset({"drill_rest", "s00"})
# The ids a strategy bundle may name a strategy by. An id says nothing of the strategy, since
# its event rules in `infra/<environment>/routes.json` are public. One id names one strategy
# for good, because the journal keeps its positions, off switches and halts under the name, so
# this list only grows. `s00` is a drill's, and `s01` the first a strategy may take.
BUNDLE_STRATEGIES = ("s00", "s01")


@dataclass(frozen=True)
class Account:
    """One account: the environment and deployment it trades in, and where its blobs live."""

    name: str
    environment: str
    mode: Mode
    deployment: str
    region: str
    bucket: str
    strategies: tuple[str, ...]

    def __post_init__(self) -> None:
        if self.mode == Mode.LIVE and (drills := sorted(DRILL_STRATEGIES & set(self.strategies))):
            raise ValueError(
                f"account {self.name} is live and lists the drill strategy {drills[0]}"
            )
        if self.mode in (Mode.LIVE, Mode.BACKTEST):
            raise ValueError(f"the account table names no {self.mode} account, as {self.name} is")
        if not self.strategies or list(self.strategies) != sorted(set(self.strategies)):
            raise ValueError(f"account {self.name}'s strategies are none, unsorted or repeated")


ACCOUNTS: Mapping[str, Account] = MappingProxyType(
    {
        "shadow1": Account(
            name="shadow1",
            environment="shadow",
            mode=Mode.SHADOW,
            deployment="shadow",
            region="us-east-1",
            bucket="ithildin-runtime-shadow",
            strategies=("drill_rest",),
        ),
        # Paper trades the strategies shadow trades. Its bucket and deployment follow from the
        # environment's name, as infra/modules/bootstrap/main.tf derives them, so paper's roles
        # admit these and no others.
        "paper1": Account(
            name="paper1",
            environment="paper",
            mode=Mode.PAPER,
            deployment="paper",
            region="us-east-1",
            bucket="ithildin-runtime-paper",
            strategies=("drill_rest",),
        ),
    }
)

# When each strategy the image holds for an account decides, on the exchange's clock. Paper runs
# shadow's strategies on shadow's schedules, to confirm the release shadow ran, so both rows of
# `runtime/deployment.py` read this one table and cannot drift apart. The drill decides every 20
# minutes from 10:00 to 15:40 New York time, 18 times on a full day. A half day drops the times at
# and after its 13:00 close and keeps 9, as `core.plan.decision_on` says. The drill's `[alpha]`
# section states the same grid, which `tests/test_drill_strategy.py` holds equal to this one.
IMAGE_SCHEDULES: Mapping[str, tuple[ScheduleTime, ...]] = MappingProxyType(
    {
        "drill_rest": tuple(
            ExchangeTime(time(hour, minute)) for hour in range(10, 16) for minute in (0, 20, 40)
        )
    }
)


def account(name: str) -> Account:
    """The account the table names `name`, or a `KeyError` naming each it knows."""
    try:
        return ACCOUNTS[name]
    except KeyError:
        known = ", ".join(sorted(ACCOUNTS))
        raise KeyError(f"the release knows no account {name!r}, only {known}") from None
