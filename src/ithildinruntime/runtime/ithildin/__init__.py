"""The `ithildin` tool: the commands a person runs against an account, from a laptop.

    uv run --locked --extra ithildin ithildin halt clear --account <a> <haltid> --reason <why>
    uv run --locked --extra ithildin ithildin stop clear --account <a> --fired <entry> \
        --reason <why>
    uv run --locked --extra ithildin ithildin switch pull --account <a> [--reason <why>]
    uv run --locked --extra ithildin ithildin switch clear --account <a> --reason <why>
    uv run --locked --extra ithildin ithildin strategy off --account <a> --strategy <s> \
        [--reason <why>]
    uv run --locked --extra ithildin ithildin strategy on --account <a> --strategy <s> \
        --reason <why>

docs/what-a-person-runs.md's `### The commands` says what each command is for
and who may run it. This package holds the tool, its two clears in `clears`
and its four switch commands in `switches`, and the commands #353 to #356 add
join it here. The two stops in `switches` write their blob before anything
else, so a stop never waits on STS, GitHub or the journal.

1. **One tool, off the VM.** It runs under the person's own AWS login, as
   `runtime.save_answer` does, and reaches an account's bucket through
   `adapters.S3Store`. It may import only `core`, `adapters` and `journal`, so
   it reads the account's bucket and region from `core.ACCOUNTS`, and refuses
   an account that table does not name. The table names no live account, so
   no command reaches live.
2. **Each entry names who wrote it.** Every entry of a kind only a person
   writes, `journal.PERSON_KINDS`, carries `by`, the ARN AWS's STS gives the
   login, read before any write but the two stops' blobs, which name no caller
   and are written first. The `stop_fired` and `stop_stored` that
   complete a firing carry none, as the latch's do not.
3. **It writes no kind the running release cannot read.** `release_check.check`
   refuses before an append unless every release still running, and the pin,
   holds the pull request `core.READERS` names for the kind.
4. **Only it deletes.** The store's `delete_if_match` is for this package alone,
   and tests/test_ithildin.py fails any other module under `src` that calls it.
5. **It answers in one line.** Each refusal, each answer the store refuses and
   each store, STS or GitHub it cannot reach prints one line on stderr naming
   what it found and what it wrote before it stopped, never a trace, and ends
   with one of the exit codes below. They are the tool's own, apart from
   `runtime/entry.py`'s, which the host's units read.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from typing import NoReturn, TextIO

from ithildinruntime.adapters import AwsClients, S3Store, SystemTimer
from ithildinruntime.core import Account, StoreError, account

from .clears import Tools, halt_clear, stop_clear
from .release_check import GhCli, Refused, Unreachable
from .switches import STOP_REASON, Unserved, strategy_off, strategy_on, switch_clear, switch_pull

__all__ = ["DONE", "REFUSED", "UNREACHABLE", "UNSERVED", "USAGE", "main"]

# The tool's exit codes: done or nothing to do, refused, wrong arguments, a store, STS or
# GitHub that did not answer, and a kill switch pulled whose cancels no entry says are done.
DONE = 0
REFUSED = 1
USAGE = 2
UNREACHABLE = 3
UNSERVED = 4


# The two commands that stop trading, which take a default reason.
_STOPS = {("switch", "pull"), ("strategy", "off")}


class _Usage(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise _Usage(message)


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="ithildin", allow_abbrev=False)
    groups = parser.add_subparsers(dest="group", required=True, parser_class=_Parser)
    halt = groups.add_parser("halt").add_subparsers(dest="command", required=True)
    clear = halt.add_parser("clear", allow_abbrev=False)
    clear.add_argument("--account", required=True)
    clear.add_argument("--reason", required=True)
    clear.add_argument("haltid")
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


def _entry(text: str) -> int:
    """A journal entry's number, as the loss stop's page names its firing."""
    if not text.isdigit() or int(text) < 1:
        raise argparse.ArgumentTypeError(f"{text!r} is no entry's number")
    return int(text)


def _tools(place: Account) -> Tools:
    """The tools a command runs with on a laptop: the person's AWS login, and `gh`."""
    clients = AwsClients(place.region)
    if clients.method() is None:
        raise Unreachable("no AWS login was found. Sign in with aws login and run it again")
    return Tools(S3Store(clients.s3(), place.bucket), clients.caller, GhCli(), SystemTimer().now)


def main(
    argv: Sequence[str] | None = None,
    *,
    tools: Callable[[Account], Tools] = _tools,
    out: TextIO | None = None,
    err: TextIO | None = None,
) -> int:
    """Run one command and return its exit code, having printed what it did."""
    out, err = out or sys.stdout, err or sys.stderr

    def say(line: str) -> None:
        print(_one_line(line), file=out)

    try:
        given = _parser().parse_args(argv)
        try:
            place = account(given.account)
        except KeyError as error:
            raise Refused(str(error.args[0])) from None
        reason = given.reason.strip()
        if not reason and (given.group, given.command) in _STOPS:
            # A stop never waits on its reason, so a blank one reads as none given.
            reason = STOP_REASON
        elif not reason:
            raise _Usage("--reason gives no reason")
        made = tools(place)
        match given.group, given.command:
            case "halt", _:
                halt_clear(made, place, given.haltid, reason, say)
            case "stop", _:
                stop_clear(made, place, given.fired, reason, say)
            case "switch", "pull":
                switch_pull(made, place, reason, say)
            case "switch", _:
                switch_clear(made, place, reason, say)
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
    except StoreError as error:
        print(f"ithildin: not reached: {_one_line(f'{error.key}: {error.answer}')}", file=err)
        return UNREACHABLE
    except Exception as error:
        # A fault of the tool's own still reaches the person as one line, never a trace.
        print(f"ithildin: failed: {type(error).__name__}: {_one_line(str(error))}", file=err)
        return REFUSED
    return DONE


def _one_line(said: str) -> str:
    return " ".join(said.split())


def run() -> None:
    """The console script's entry: run `main` on the process's arguments and exit with its code."""
    sys.exit(main())
