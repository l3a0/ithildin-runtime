"""The `ithildin` tool: the commands a person runs against an account, from a laptop.

    uv run --locked --extra ithildin ithildin status [--account <a>]
    uv run --locked --extra ithildin ithildin halt explain [--account <a> [<haltid>]]
    uv run --locked --extra ithildin ithildin alarm explain [--account <a>] \
        [--since "<YYYY-MM-DD HH:MM>"]
    uv run --locked --extra ithildin ithildin dashboard [--port <p>]
    uv run --locked --extra ithildin ithildin halt clear --account <a> <haltid> --reason <why>
    uv run --locked --extra ithildin ithildin run unhalt --account <a> --reason <why> [--check]
    uv run --locked --extra ithildin ithildin stop clear --account <a> --fired <entry> \
        --reason <why>
    uv run --locked --extra ithildin ithildin switch pull --account <a> [--name <n>] \
        [--reason <why>]
    uv run --locked --extra ithildin ithildin switch clear --account <a> --name <n> \
        --reason <why>
    uv run --locked --extra ithildin ithildin strategy off --account <a> --strategy <s> \
        [--reason <why>]
    uv run --locked --extra ithildin ithildin strategy on --account <a> --strategy <s> \
        --reason <why>
    uv run --locked --extra ithildin ithildin fill confirm --account <a> \
        --entries <n,...> --strategy <s> --source broker|other --reason <why>
    uv run --locked --extra ithildin ithildin account open --account <a> --cash <c>
    uv run --locked --extra ithildin ithildin drill record --account <a> --drill <d> \
        --session <YYYY-MM-DD> --outcome held|failed [--push arrived|missing] \
        [--email arrived|missing] --note <what it showed>
    uv run --locked --extra ithildin ithildin restart off --account <a> --component <c> \
        [--reason <why>]
    uv run --locked --extra ithildin ithildin restart on --account <a> --component <c> \
        --reason <why>
    uv run --locked --extra ithildin ithildin promotion pause --reason <why>
    uv run --locked --extra ithildin ithildin promotion resume
    uv run --locked --extra ithildin ithildin pin set --environment <e> --digest <d> \
        --reason <why>
    uv run --locked --extra ithildin ithildin pin unblock --environment <e> --digest <d>
    uv run --locked --extra ithildin ithildin bundle set --environment <e> \
        --image|--bundle <sha256>|--folder <path> --reason <why>
    uv run --locked --extra ithildin ithildin sample open --registration <n> [--check]
    uv run --locked --extra ithildin ithildin sample verify
    uv run --locked --extra ithildin ithildin sample withdraw --registration <n> --reason <why>

docs/what-a-person-runs.md's `### The commands` says what each command is for
and who may run it. This package holds the tool, its two reading commands in
`reads.py`, the alarm lines `ithildin alarm explain` reads from the host's log
group in `alarms.py`, the page `ithildin dashboard` serves in `dashboard.py` from what
`health.py` reads, its two clears in `clears.py`, its four switch commands in
`switches.py`, what an account runs in `running.py`, which each command that names a
strategy asks, the owner's confirmation of a fill the platform did not send in
`fills.py`, the flip of a container's restart switch in `restarts.py`, which assumes
the account's role under its own `restarts.policy`, the opening of a shadow or paper
account in `accounts.py`, a drill's
record in `drills.py`, the pause on promotion to paper in `pauses.py`, the move of
an environment's pin and the lift of a block in `pins.py`, the choice of the
image's strategies or a bundle's in `bundles.py`, the opening of a
registered sample on paper in `samples.py`, with the repository that approves a bundle's in
`approving.py`, and the lifting of a run's false halt in `unhalts.py`. The commands #356 adds
join it here. The two stops in
`switches.py` write their blob before anything else but the opening of the
account's session, which asks STS to assume the account's role once, so a stop
waits on no caller lookup, GitHub or the journal.

1. **One tool, off the VM.** It runs under the person's own AWS login, as
   `runtime.save_answer` does, and reaches an account's bucket through
   `adapters.S3Store`. Each account is reached through the AWS profile
   `ithildin-<environment>`, from the account's row, so a person signed in once
   reaches shadow's and paper's buckets each with its own account's role. A
   named profile also wins over keys a runbook step exported into the shell,
   because botocore drops the environment's keys when a profile is named. The
   role is assumed under a session policy, `_policy`, that allows the four S3
   actions `adapters.S3Store` needs on the account's own bucket and denies every
   `ssm:`, `kms:` and `sts:` action, so a fault in the tool cannot read the
   broker key, write a parameter or reach IAM. `ithildin restart` assumes it under
   `restarts.policy`, which allows only reading and writing the environment's
   restart switches. `ithildin dashboard` assumes it
   under `_read_policy`, which allows only getting and listing and denies every
   other action, because its page stays open for hours. It also refuses the
   keys that `RefuseTheBrokersPages` in the bootstrap module's `roles.tf` names.
   `ithildin run unhalt` opens a second session under `unhalts.policy`, which may
   run a script on the environment's own VM, because a unit is started nowhere
   else. No other command opens it. Root on paper's VM can reach the broker key, so
   the guarantee above does not cover this session.
   `ithildin alarm explain` assumes it under `alarms.policy`, which allows only
   reading the account's host log group and denies every other action.
   The profile itself stays the
   role's, so code in the tool's process can still open a session of its own. It
   may import only `core`, `adapters`, `journal` and `runtime.opening`, the
   opening a backtest calls too, so a backtest and shadow open an account the
   same way. It reaches no part of the order path.
   It reads the account's bucket and region from `core.ACCOUNTS`, and refuses
   an account that table does not name. The table names no live account, so no command reaches live.
2. **Each entry names who wrote it.** Every entry of a kind only a person
   writes, `journal.PERSON_KINDS` and `outside_fill`, carries `by`, the ARN AWS's STS gives the
   login, read before any write but the two stops' blobs, which name no caller
   and are written first. The `stop_fired` and `stop_stored` that
   complete a firing carry none, as the latch's do not.
3. **It writes no kind the running release cannot read.** `release_check.check`
   refuses before each command appends the entry it is named for, unless every
   release still running, and the pin, holds the pull request `core.READERS`
   names for the kind. `account open`'s `opening` needs no check, because every
   release reads it.
4. **Only it deletes.** The store's `delete_if_match` is for this package alone,
   and tests/test_ithildin.py fails any other module under `src` that calls it.
5. **It answers in one line.** A reading command prints one line an item, and
   says each item it could not read in a line of its own while the rest still
   prints. `dashboard` is the one reading command that serves a page in place
   of lines, and it shows each item it could not read in its panel, while the
   rest still shows. Each refusal, each answer the store refuses and
   each store, log group, STS or GitHub it cannot reach prints one line on stderr naming
   what it found and what it wrote before it stopped, never a trace, and ends
   with one of the exit codes below. They are the tool's own, apart from
   `runtime/entry.py`'s, which the host's units read.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Sequence
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, NoReturn, TextIO

from ithildinruntime.adapters import (
    AwsClients,
    CannotNarrow,
    HostShell,
    LogsUnread,
    NoLogin,
    NoProfile,
    NoRole,
    RoleNotOpened,
    S3Store,
    SystemTimer,
    of_profile,
    profile_source,
)
from ithildinruntime.core import ACCOUNTS, Account, StoreError, account
from ithildinruntime.journal import SOURCES

from .accounts import account_open
from .alarms import Lines, alarm_explain, since_of, unread
from .alarms import group as _alarm_group
from .alarms import policy as _logs_policy
from .approving import Approving, approving
from .bundles import bundle_set
from .clears import Tools, halt_clear, stop_clear
from .dashboard import Board, Unservable, serve
from .drills import drill_record
from .fills import fill_confirm
from .pauses import paper_account, promotion_pause, promotion_resume
from .pins import WORKFLOWS, pin_set, pin_unblock
from .reads import halt_explain, status
from .release_check import GhCli, Refused, Unreachable
from .restarts import COMPONENTS, restart_off, restart_on
from .restarts import policy as _restart_policy
from .samples import sample_open, sample_verify, sample_withdraw
from .switches import (
    STOP_REASON,
    Nothing,
    Unserved,
    Unsure,
    strategy_off,
    strategy_on,
    switch_clear,
    switch_pull,
    unopened,
)
from .unhalts import Host, run_unhalt
from .unhalts import group as _vm_group
from .unhalts import policy as _host_policy

__all__ = [
    "DONE",
    "NOTHING",
    "PROFILE",
    "REFUSED",
    "UNREACHABLE",
    "UNSERVED",
    "UNSURE",
    "USAGE",
    "main",
]

# The tool's exit codes: done or nothing to do, refused, wrong arguments, a store, STS or
# GitHub that did not answer, a kill switch pulled whose cancels no entry says are done, a
# switch-off under a name nothing the account runs or holds has, so no strategy was stopped, and
# one no place read names while another could not be read, so whether it stops one is not known.
DONE = 0
REFUSED = 1
USAGE = 2
UNREACHABLE = 3
UNSERVED = 4
NOTHING = 5
UNSURE = 6


# The AWS profile each account is reached through, by its environment, as
# docs/what-a-person-runs.md's `#### How to run the tool` says to set it up.
PROFILE = "ithildin-{environment}"
# The name of the session the tool opens on an account's role, which CloudTrail records.
SESSION = "ithildin"
_SETUP = "docs/what-a-person-runs.md's `#### How to run the tool`"

# The two commands that stop trading, which take a default reason.
_STOPS = {("switch", "pull"), ("strategy", "off")}
# A restart switch turned off, which a person flips mid-incident, so it takes one too.
_DEFAULTED = {*_STOPS, ("restart", "off")}


class _Usage(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise _Usage(message)


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="ithildin", allow_abbrev=False)
    groups = parser.add_subparsers(dest="group", required=True, parser_class=_Parser)
    shown = groups.add_parser("status", allow_abbrev=False)
    shown.add_argument("--account")
    alarm = groups.add_parser("alarm").add_subparsers(dest="command", required=True)
    read = alarm.add_parser("explain", allow_abbrev=False)
    read.add_argument("--account")
    read.add_argument("--since")
    served = groups.add_parser("dashboard", allow_abbrev=False)
    served.add_argument("--port", type=_port, default=0)
    halt = groups.add_parser("halt").add_subparsers(dest="command", required=True)
    explain = halt.add_parser("explain", allow_abbrev=False)
    explain.add_argument("--account")
    explain.add_argument("haltid", nargs="?")
    clear = halt.add_parser("clear", allow_abbrev=False)
    clear.add_argument("--account", required=True)
    clear.add_argument("--reason", required=True)
    clear.add_argument("haltid")
    runs = groups.add_parser("run").add_subparsers(dest="command", required=True)
    unhalt = runs.add_parser("unhalt", allow_abbrev=False)
    unhalt.add_argument("--account", required=True)
    unhalt.add_argument("--reason", required=True)
    unhalt.add_argument("--check", action="store_true")
    stop = groups.add_parser("stop").add_subparsers(dest="command", required=True)
    cleared = stop.add_parser("clear", allow_abbrev=False)
    cleared.add_argument("--account", required=True)
    cleared.add_argument("--fired", required=True, type=_entry)
    cleared.add_argument("--reason", required=True)
    switch = groups.add_parser("switch").add_subparsers(dest="command", required=True)
    for name, needed in (("pull", False), ("clear", True)):
        command = switch.add_parser(name, allow_abbrev=False)
        command.add_argument("--account", required=True)
        _reason(command, needed)
        if not needed:
            # The pages tell a person to pull with `--name`, so a pull takes any name it is
            # given and never refuses on one: a name the form refuses takes one of the run's
            # own. A value that starts with a hyphen reads as another option, which no name's
            # form allows.
            command.add_argument("--name", default="")
        else:
            # A clear removes one entry, by its name.
            command.add_argument("--name", required=True)
    fill = groups.add_parser("fill").add_subparsers(dest="command", required=True)
    confirmed = fill.add_parser("confirm", allow_abbrev=False)
    confirmed.add_argument("--account", required=True)
    confirmed.add_argument("--entries", required=True, type=_entries)
    confirmed.add_argument("--strategy", required=True)
    confirmed.add_argument("--source", required=True, choices=SOURCES)
    _reason(confirmed, True)
    opening = groups.add_parser("account").add_subparsers(dest="command", required=True)
    opened = opening.add_parser("open", allow_abbrev=False)
    opened.add_argument("--account", required=True)
    opened.add_argument("--cash", required=True, type=_cash)
    drills = groups.add_parser("drill").add_subparsers(dest="command", required=True)
    recorded = drills.add_parser("record", allow_abbrev=False)
    recorded.add_argument("--account", required=True)
    recorded.add_argument("--drill", required=True)
    recorded.add_argument("--session", required=True)
    recorded.add_argument("--outcome", required=True, choices=("held", "failed"))
    recorded.add_argument("--push", choices=("arrived", "missing"))
    recorded.add_argument("--email", choices=("arrived", "missing"))
    recorded.add_argument("--note", required=True)
    promoting = groups.add_parser("promotion").add_subparsers(dest="command", required=True)
    paused = promoting.add_parser("pause", allow_abbrev=False)
    paused.add_argument("--reason", required=True)
    promoting.add_parser("resume", allow_abbrev=False)
    pinned = groups.add_parser("pin").add_subparsers(dest="command", required=True)
    moved = pinned.add_parser("set", allow_abbrev=False)
    lifted = pinned.add_parser("unblock", allow_abbrev=False)
    for command in (moved, lifted):
        command.add_argument("--environment", required=True, choices=tuple(WORKFLOWS))
        command.add_argument("--digest", required=True)
    _reason(moved, True)
    bundled = groups.add_parser("bundle").add_subparsers(dest="command", required=True)
    chosen = bundled.add_parser("set", allow_abbrev=False)
    chosen.add_argument("--environment", required=True, choices=tuple(WORKFLOWS))
    one = chosen.add_mutually_exclusive_group(required=True)
    one.add_argument("--image", action="store_true")
    one.add_argument("--bundle")
    one.add_argument("--folder", type=Path)
    _reason(chosen, True)
    samples = groups.add_parser("sample").add_subparsers(dest="command", required=True)
    begun = samples.add_parser("open", allow_abbrev=False)
    begun.add_argument("--registration", required=True)
    begun.add_argument("--check", action="store_true")
    samples.add_parser("verify", allow_abbrev=False)
    withdrawn = samples.add_parser("withdraw", allow_abbrev=False)
    withdrawn.add_argument("--registration", required=True)
    _reason(withdrawn, True)
    restart = groups.add_parser("restart").add_subparsers(dest="command", required=True)
    for name, needed in (("off", False), ("on", True)):
        command = restart.add_parser(name, allow_abbrev=False)
        command.add_argument("--account", required=True)
        command.add_argument("--component", required=True, choices=COMPONENTS)
        _reason(command, needed)
    strategy = groups.add_parser("strategy").add_subparsers(dest="command", required=True)
    for name, needed in (("off", False), ("on", True)):
        command = strategy.add_parser(name, allow_abbrev=False)
        command.add_argument("--account", required=True)
        command.add_argument("--strategy", required=True)
        _reason(command, needed)
    return parser


def _reason(command: argparse.ArgumentParser, needed: bool) -> None:
    """A stop takes a default reason, because stopping should never be slow, and a release none."""
    if needed:
        command.add_argument("--reason", required=True)
    else:
        command.add_argument("--reason", default=STOP_REASON)


def _cash(text: str) -> Decimal:
    """An opening's cash: a number of dollars above zero, as `--cash 100000`."""
    try:
        cash = Decimal(text)
    except InvalidOperation:
        cash = Decimal("NaN")
    if not cash.is_finite() or cash <= 0:
        raise argparse.ArgumentTypeError(f"{text!r} is no cash above zero")
    return cash


def _port(text: str) -> int:
    """The page's port on 127.0.0.1, where 0 lets the system pick a free one."""
    if not text.isdigit() or int(text) > 65535:
        raise argparse.ArgumentTypeError(f"{text!r} is no port")
    return int(text)


def _entry(text: str) -> int:
    """A journal entry's number, as the loss stop's page names its firing."""
    if not text.isdigit() or int(text) < 1:
        raise argparse.ArgumentTypeError(f"{text!r} is no entry's number")
    return int(text)


def _entries(text: str) -> tuple[int, ...]:
    """The numbers of the entries a confirmation brings in, as `--entries 51,52`, each once."""
    found = [_entry(one.strip()) for one in text.split(",")]
    if len(set(found)) != len(found):
        raise argparse.ArgumentTypeError(f"{text!r} names an entry twice")
    return tuple(sorted(found))


def _policy(bucket: str) -> str:
    """The session policy of the tool's session on an account: its bucket's objects and listing.

    It allows the actions `adapters.S3Store` calls need and nothing more: reading,
    writing and deleting the bucket's objects, `head_object` included under
    `s3:GetObject`, and listing it, which also makes S3 answer 404 rather than 403
    for a key that holds nothing. It never allows `s3:*`, which would reach the
    bucket's versions and retention. A session policy does not narrow what a
    resource's policy grants to the session itself or to every principal, so the
    deny of every `ssm:`, `kms:` and `sts:` action is what keeps the session from
    the broker key, its key's decryption and another role. STS answers
    `GetCallerIdentity`, which names the caller, under any deny. The bucket
    encrypts with S3's own keys, so the deny of `kms:` stops no S3 call.
    """
    objects = {
        "Effect": "Allow",
        "Action": ["s3:DeleteObject", "s3:GetObject", "s3:PutObject"],
        "Resource": f"arn:aws:s3:::{bucket}/*",
    }
    listing = {"Effect": "Allow", "Action": ["s3:ListBucket"], "Resource": f"arn:aws:s3:::{bucket}"}
    deny = {"Effect": "Deny", "Action": ["kms:*", "ssm:*", "sts:*"], "Resource": "*"}
    return json.dumps({"Version": "2012-10-17", "Statement": [objects, listing, deny]})


def _read_policy(bucket: str) -> str:
    """The session policy of the dashboard's session: reading and listing its bucket alone.

    The dashboard stays open for hours, so its session cannot write or delete,
    which `_policy` allows the writing commands. It denies every action but
    those two, `ssm:`, `kms:` and `sts:` included. An explicit deny wins over any
    allow, so a bucket's policy that names the session cannot grant it a write
    either. It also refuses getting the keys that `RefuseTheBrokersPages` in the
    bootstrap module's `roles.tf` names, since the page reads none of them.
    Among them are the account's settings, which hold its whitelist of
    withdrawal addresses.
    """
    objects = {
        "Effect": "Allow",
        "Action": ["s3:GetObject"],
        "Resource": f"arn:aws:s3:::{bucket}/*",
    }
    listing = {"Effect": "Allow", "Action": ["s3:ListBucket"], "Resource": f"arn:aws:s3:::{bucket}"}
    deny = {"Effect": "Deny", "NotAction": ["s3:GetObject", "s3:ListBucket"], "Resource": "*"}
    pages = {
        "Effect": "Deny",
        "Action": ["s3:GetObject"],
        "Resource": [f"arn:aws:s3:::{bucket}/runs/*/execution/{page}" for page in BROKER_PAGES],
    }
    return json.dumps({"Version": "2012-10-17", "Statement": [objects, listing, deny, pages]})


# The keys `RefuseTheBrokersPages` names under a run, which the dashboard's session may not get.
BROKER_PAGES = (
    "recover/account.json",
    "recover/account.attempt-*.json",
    "recover/settings.json",
    "recover/settings.attempt-*.json",
    "send/broker-read-*.json",
    "close/account.json",
    "close/account.attempt-*.json",
    "close/settings.json",
    "close/settings.attempt-*.json",
)


def _readers(place: Account) -> Tools:
    """The tools the dashboard reads an account with, whose session can only read its bucket."""
    return _tools(place, _read_policy)


def _tools(place: Account, policy: Callable[[str], str] = _policy) -> Tools:
    """The tools a command runs with on a laptop: the account's AWS profile, and `gh`.

    The profile's role is assumed under `policy` of the account's bucket, once,
    by `_session`.
    """
    clients = _session(place, policy(place.bucket))
    return Tools(S3Store(clients.s3(), place.bucket), clients.caller, GhCli(), SystemTimer().now)


def _parameters(place: Account) -> Any:
    """What `ithildin restart` flips with: the environment's restart switches, and nothing more."""
    return _session(place, _restart_policy(place)).parameters()


def _hosts(place: Account) -> Host:
    """What `ithildin run unhalt` starts units with: a shell on the environment's VM alone."""
    clients = _session(place, _host_policy(place))
    return HostShell(*clients.host(), _vm_group(place))


def _loggers(place: Account) -> Lines:
    """What `ithildin alarm explain` reads with: the account's host log group, and nothing more."""
    return _session(place, _logs_policy(place)).logs(_alarm_group(place))


def _signed(place: Account) -> str:
    """The profile a person signs in to for the account: its profile's source, or the profile."""
    profile = PROFILE.format(environment=place.environment)
    try:
        return profile_source(profile) or profile
    except NoProfile:
        return profile


def _session(place: Account, policy: str) -> AwsClients:
    """The clients of the account's AWS profile, its role assumed under `policy`, once, here.

    The profile is the account's environment's, `PROFILE`. Its role is assumed
    from the profile's `source_profile`. Each way that fails ends the command
    unreached in one line, which names the profile to add, to set up or to sign
    in to. A role's profile is signed in through its `source_profile`. Only an
    error's code or type is said, never its text, which can name the AWS account.
    """
    profile = PROFILE.format(environment=place.environment)
    signed = profile
    try:
        signed = profile_source(profile) or profile
        return of_profile(profile, place.region, policy, SESSION)
    except NoProfile as error:
        raise Unreachable(
            f"no AWS profile {error.profile} was found. Add it to ~/.aws/config as {_SETUP} "
            "says, and run it again"
        ) from None
    except (NoRole, CannotNarrow):
        raise Unreachable(
            f"the AWS profile {profile} names no role and source_profile to assume it from, so "
            f"its session cannot be narrowed. Set it up as {_SETUP} says, "
            "and run it again"
        ) from None
    except NoLogin:
        raise Unreachable(
            f"no AWS login was found for profile {profile}. Sign in with aws login --profile "
            f"{signed} and run it again"
        ) from None
    except RoleNotOpened as error:
        raise Unreachable(
            f"the role of profile {profile} was not opened ({error.code}). Sign in again with "
            f"aws login --profile {signed} where the login has expired, or check that {signed} "
            f"may assume the role, as {_SETUP} says, and run it again"
        ) from None
    except Exception as error:
        # botocore raises here, before any request, for a login whose session it cannot load.
        name = type(error).__name__
        cure = (
            "Run the tool with uv run --locked --extra ithildin, which installs what an aws login "
            "needs"
            if name == "MissingDependencyException"
            else f"Sign in with aws login --profile {signed} and run it again"
        )
        raise Unreachable(
            f"the AWS login of profile {profile} could not be loaded ({name}). {cure}"
        ) from None


def _ask(prompt: str) -> str:
    """What the person types at `prompt`, or nothing where no one is there or they press Ctrl-C."""
    try:
        return input(prompt)
    except (EOFError, KeyboardInterrupt):
        return ""


def main(
    argv: Sequence[str] | None = None,
    *,
    tools: Callable[[Account], Tools] = _tools,
    readers: Callable[[Account], Tools] = _readers,
    loggers: Callable[[Account], Lines] = _loggers,
    parameters: Callable[[Account], Any] = _parameters,
    hosts: Callable[[Account], Host] = _hosts,
    approver: Callable[[], Approving] = approving,
    serving: Callable[[Board, int, Callable[[str], None]], None] = serve,
    ask: Callable[[str], str] = _ask,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    """Run one command and return its exit code, having printed what it did."""
    out, err = out or sys.stdout, err or sys.stderr

    def say(line: str) -> None:
        print(_one_line(line), file=out)

    try:
        given = _parser().parse_args(argv)
        if given.group == "status":
            places = [_place(given.account)] if given.account else list(ACCOUNTS.values())
            return _each(
                places, tools, lambda made, place: status(made.store, place, made.now(), say), err
            )
        if given.group == "alarm":
            try:
                since = since_of(given.since, SystemTimer().now())
            except ValueError as error:
                raise _Usage(str(error)) from None
            places = [_place(given.account)] if given.account else list(ACCOUNTS.values())

            def lines(place: Account) -> int:
                reader = loggers(place)
                try:
                    return alarm_explain(reader, place, since, say)
                except LogsUnread as error:
                    said = unread(reader.group, error.code, error.refused, _signed(place))
                    raise (Refused if error.refused else Unreachable)(said) from None

            return _each_place(places, lines, err)
        if given.group == "dashboard":

            def shown(line: str) -> None:
                # Flushed, so the page's address reaches a person whose output is a pipe or a
                # file while the server runs.
                say(line)
                out.flush()

            try:
                serving(Board(readers, SystemTimer().now), given.port, shown)
            except Unservable as error:
                raise Refused(
                    f"the page could not be served on 127.0.0.1 port {given.port} ({error}). "
                    "Give another with --port"
                ) from None
            return DONE
        if given.group == "halt" and given.command == "explain":
            if given.haltid is not None and not given.account:
                raise _Usage(
                    "a halt's id names no account, so give --account with it. With no id, "
                    "`ithildin halt explain` lists every account's open halts and each recent "
                    "run's halt"
                )
            places = [_place(given.account)] if given.account else list(ACCOUNTS.values())
            haltid = given.haltid

            def explain(made: Tools, place: Account) -> int:
                return halt_explain(made.store, place, haltid, made.now(), say)

            return _each(places, tools, explain, err)
        if given.group == "promotion":
            # The pause stands in paper's bucket, the one environment promotion reaches.
            made = tools(paper_account())
            if given.command == "resume":
                promotion_resume(made, say)
                return DONE
            why = given.reason.strip()
            if not why:
                raise _Usage("--reason gives no reason")
            promotion_pause(made, why, say)
            return DONE
        if given.group == "pin":
            # Every account of an environment shares its one bucket, which holds its pin.
            made = tools(next(a for a in ACCOUNTS.values() if a.environment == given.environment))
            if given.command == "unblock":
                pin_unblock(made, given.environment, given.digest, say)
                return DONE
            why = given.reason.strip()
            if not why:
                raise _Usage("--reason gives no reason")
            pin_set(made, given.environment, given.digest, why, ask, say)
            return DONE

        def shadow() -> Tools:
            return readers(next(a for a in ACCOUNTS.values() if a.environment == "shadow"))

        if given.group == "bundle":
            why = given.reason.strip()
            if not why:
                raise _Usage("--reason gives no reason")
            made = tools(next(a for a in ACCOUNTS.values() if a.environment == given.environment))
            bundle_set(made, given.environment, given.folder, given.bundle, why, ask, say, shadow)
            return DONE
        if given.group == "sample":
            # A sample opens on paper alone, whose account the command takes from the table. The
            # drills it reads are shadow's, through a session that can only read.
            paper = paper_account()
            if given.command == "withdraw":
                why = given.reason.strip()
                if not why:
                    raise _Usage("--reason gives no reason")
                sample_withdraw(tools(paper), approver, paper, given.registration, why, say)
                return DONE
            if given.command == "verify":
                sample_verify(readers(paper), paper, say)
                return DONE

            made = (readers if given.check else tools)(paper)
            sample_open(made, shadow, approver, paper, given.registration, given.check, say)
            return DONE
        place = _place(given.account)
        if given.group == "account":
            account_open(tools(place), place, given.cash, say)
            return DONE
        if given.group == "drill":
            arrived = {None: None, "arrived": True, "missing": False}
            drill_record(
                tools(place),
                place,
                given.drill,
                given.session,
                given.outcome == "held",
                arrived[given.push],
                arrived[given.email],
                given.note,
                say,
            )
            return DONE
        reason = given.reason.strip()
        if not reason and (given.group, given.command) in _DEFAULTED:
            # A stop never waits on its reason, so a blank one reads as none given.
            reason = STOP_REASON
        elif not reason:
            raise _Usage("--reason gives no reason")
        if given.group == "restart":
            flip = restart_off if given.command == "off" else restart_on
            flip(parameters(place), place, given.component, reason, say)
            return DONE
        try:
            made = tools(place)
        except Unreachable as error:
            if (given.group, given.command) not in _STOPS:
                raise
            strategy = given.strategy if given.group == "strategy" else None
            raise unopened(place, strategy, error) from None
        match given.group, given.command:
            case "halt", _:
                halt_clear(made, place, given.haltid, reason, say)
            case "run", _:
                run_unhalt(made, lambda: hosts(place), place, reason, given.check, say)
            case "stop", _:
                stop_clear(made, place, given.fired, reason, say)
            case "switch", "pull":
                switch_pull(made, place, given.name.strip(), reason, say)
            case "switch", _:
                switch_clear(made, place, given.name.strip(), reason, say)
            case "fill", _:
                fill_confirm(made, place, given.entries, given.strategy, given.source, reason, say)
            case "strategy", "off":
                strategy_off(made, place, given.strategy, reason, say)
            case _:
                strategy_on(made, place, given.strategy, reason, say)
    except _Usage as error:
        print(f"ithildin: {_one_line(str(error))}", file=err)
        return USAGE
    except Refused as error:
        print(f"ithildin: refused: {_one_line(str(error))}", file=err)
        return REFUSED
    except Unreachable as error:
        print(f"ithildin: not reached: {_one_line(str(error))}", file=err)
        return UNREACHABLE
    except Unserved as error:
        print(f"ithildin: not confirmed: {_one_line(str(error))}", file=err)
        return UNSERVED
    except Nothing as error:
        print(f"ithildin: stopped nothing: {_one_line(str(error))}", file=err)
        return NOTHING
    except Unsure as error:
        print(f"ithildin: not known: {_one_line(str(error))}", file=err)
        return UNSURE
    except StoreError as error:
        print(f"ithildin: not reached: {_one_line(f'{error.key}: {error.answer}')}", file=err)
        return UNREACHABLE
    except Exception as error:
        # A fault of the tool's own still reaches the person as one line, never a trace.
        print(f"ithildin: failed: {type(error).__name__}: {_one_line(str(error))}", file=err)
        return REFUSED
    return DONE


def _each(
    places: Sequence[Account],
    tools: Callable[[Account], Tools],
    command: Callable[[Tools, Account], int],
    err: TextIO,
) -> int:
    """Run a reading command on each account, so a fault on one hides none of the others."""
    return _each_place(places, lambda place: command(tools(place), place), err)


def _each_place(places: Sequence[Account], command: Callable[[Account], int], err: TextIO) -> int:
    """Run `command` on each account, so a fault on one hides none of the others.

    It returns the worst exit code of them all, and says each fault in one line
    naming its account.
    """
    worst = DONE
    for place in places:
        try:
            worst = max(worst, command(place))
        except Refused as error:
            print(f"ithildin: {place.name}: refused: {_one_line(str(error))}", file=err)
            worst = max(worst, REFUSED)
        except Unreachable as error:
            print(f"ithildin: {place.name}: not reached: {_one_line(str(error))}", file=err)
            worst = max(worst, UNREACHABLE)
        except StoreError as error:
            said = _one_line(f"{error.key}: {error.answer}")
            print(f"ithildin: {place.name}: not reached: {said}", file=err)
            worst = max(worst, UNREACHABLE)
        except Exception as error:
            said = _one_line(f"{type(error).__name__}: {error}")
            print(f"ithildin: {place.name}: failed: {said}", file=err)
            worst = max(worst, REFUSED)
    return worst


def _place(name: str) -> Account:
    try:
        return account(name)
    except KeyError as error:
        raise Refused(str(error.args[0])) from None


def _one_line(said: str) -> str:
    """One line, with each control character shown as its escape, so stored text moves no cursor."""
    shown = "".join(
        c if c.isprintable() or c.isspace() else c.encode("unicode_escape").decode("ascii")
        for c in said
    )
    return " ".join(shown.split())


def run() -> None:
    """The console script's entry: run `main` on the process's arguments and exit with its code."""
    sys.exit(main())
