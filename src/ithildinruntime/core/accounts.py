"""Each account the release knows: its environment, deployment, bucket, region and strategies.

`runtime/deployment.py` builds each environment on AWS from this table, and the
`ithildin` tool in `runtime.ithildin` reads it to find an account's bucket.
The tool may import only `core`, `adapters`, `journal` and `runtime.opening`, as
docs/architecture/05-building-blocks.md's import rule draws, so the table lives
here, where both can read the one copy.

Three rules hold. tests/test_ithildin.py holds the first and the third, and the
second is a rule for whoever edits the table.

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
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType

from .records import Mode

__all__ = ["ACCOUNTS", "Account", "account"]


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
            strategies=("chan_bollinger",),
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
            strategies=("chan_bollinger",),
        ),
    }
)


def account(name: str) -> Account:
    """The account the table names `name`, or a `KeyError` naming each it knows."""
    try:
        return ACCOUNTS[name]
    except KeyError:
        known = ", ".join(sorted(ACCOUNTS))
        raise KeyError(f"the release knows no account {name!r}, only {known}") from None
