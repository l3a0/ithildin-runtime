"""A sweep for any way to a broker around the order path (hard limit 2).

It reads source with `ast` and reports two reaches.

1. **In `src/`, `tests/` and `scripts/`**, a reference to one of `CALLS`, as an
   attribute or a match pattern, and one spelled as text to `getattr` and its
   kin or as a key of an object's own dictionary.
2. **In `src/` alone**, the text of one of those names, the class of an entry
   that only the order path records, the key of a journal entry, an import of
   `execution.brokers`, a change to the path from outside it, and, in
   `execution/` and `runtime/`, any call that reaches a name by its text.

`ALLOWED` names each exemption, and one nothing uses fails the test.

It catches the spellings tests/test_order_sweep.py plants, and others pass. It
reads what is written, so no list of spellings is whole, such as a name put
together at run time or a class bound to another name first. The fake broker
catches none of those that replace the gate or the controls, whose approval is
in the journal like any other.
"""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path
from typing import NamedTuple

__all__ = ["ALLOWED", "CALLS", "Hit", "found_in", "sweep"]

CALLS = frozenset({"submit", "_submit", "cancel", "find_order", "_broker", "_build", "_append"})
# The entries the order path alone records, and the key one is stored at.
RECORDED = frozenset(
    {
        "IntentEntry",
        "VerdictEntry",
        "SendingEntry",
        "AckEntry",
        "InDoubtEntry",
        "AbandonedEntry",
        "CancelEntry",
        "RowCancelEntry",
        "journal_entry_key",
    }
)
# What reaches a name by its text, so the sweep could not read which.
BY_TEXT = frozenset({"getattr", "methodcaller", "attrgetter", "getattr_static"})
BY_TEXT |= {"getmembers", "__getattribute__"}
IN_WORKERS = BY_TEXT | {"vars", "dir", "__dict__", "setattr"}
# What only `account.py` and `order_path.py` may name, since each changes what the path does.
INSIDE = frozenset({"Shared", "Unstored", "record_of", "KINDS"})
# A part of the path or the account, by what it is read from, since each is an ordinary word.
PARTS = {
    "cleared": {"shared"},
    "called": {"shared"},
    "_shared": {"path", "account"},
    "_held": {"path"},
}
# The classes whose methods nothing outside them replaces.
WHOLE = frozenset({"OrderPath", "Account", "Controls", "Gate", "Unstored", "Journal"})

_PATH = "src/ithildinruntime/execution/order_path.py"
_JOURNAL = "src/ithildinruntime/journal/"
_ACCOUNT = "src/ithildinruntime/execution/account.py"
_EXECUTION = ("src/ithildinruntime/execution/", "src/ithildinruntime/runtime/")

# Each exemption: where, what, and the hits it lets through, or `None` for any.
ALLOWED: dict[tuple[str, str], frozenset[str] | None] = {
    (_PATH, "call"): frozenset({"_broker", "submit", "_submit", "find_order", "b.cancel"}),
    # The names `OrderPath._called` gives the search for an order in doubt and a cancel, and the
    # name of the cancel's kind, which the path reads an order's entries by.
    (_PATH, "text"): frozenset({"find_order", "cancel"}),
    (_JOURNAL, "call"): frozenset({"_build", "_append"}),
    # The name of the cancel's kind, which the journal writes and the fold reads.
    (_JOURNAL, "text"): frozenset({"cancel"}),
    # The name of an entry's kind, in the table of the first release to read each one.
    ("src/ithildinruntime/core/readers.py", "text"): frozenset({"cancel"}),
    # The pair-keeping cancel, which goes through the path like every other.
    ("src/ithildinruntime/execution/send.py", "call"): frozenset({"path.cancel"}),
    # The kill switch's cancel, which goes through the path the same way.
    ("src/ithildinruntime/execution/switch.py", "call"): frozenset({"path.cancel"}),
    # A contract-suite run's cancel, which goes through the path the same way, and the name of
    # the step whose record says what the cancel did.
    ("src/ithildinruntime/execution/suite.py", "call"): frozenset({"path.cancel"}),
    ("src/ithildinruntime/execution/suite.py", "text"): frozenset({"cancel"}),
    # The path's own cancel, which a test wraps to take the lease between two of the pass's and
    # calls as the send stage's pair-keeping cancel would, and the simulated broker's, which a
    # test calls by hand to settle an order out of the pass's sight.
    ("tests/test_kill_switch.py", "call"): frozenset(
        {"OrderPath.cancel", "path.cancel", "sim.cancel"}
    ),
    # The simulated broker's cancel, which a test calls by hand as a person at the broker's site
    # would, so the pass's next read no longer lists a row whose cancel by its id is unsettled.
    ("tests/test_row_cancel.py", "call"): frozenset({"sim.cancel"}),
    # The simulated broker's cancel, which a test calls by hand as a person at the broker's site
    # would, so the sync thread's pass meets an order cancelled where no cancel of the platform's
    # asked, and a row whose cancel by its id is still pending.
    ("tests/test_sync_thread.py", "call"): frozenset({"sim.cancel"}),
    # The path's own cancel of one leg of a whole pair, which a test calls as a kill switch's pass
    # leaves a pair whose other cancel the broker refused, so a later start finds a lone leg.
    ("tests/test_send_takeover.py", "call"): frozenset({"path.cancel"}),
    # The simulated broker's cancel under a drill's fault, which a test calls by hand to show what
    # the fault does to one cancel before the kill switch's pass meets it (#326).
    ("tests/test_drill_faults.py", "call"): frozenset({"broker.cancel"}),
    ("tests/support/broken_paths.py", "call"): frozenset({"_broker", "submit", "_submit"}),
    ("tests/support/relay_broker.py", "call"): frozenset({"submit", "cancel"}),
    ("tests/test_broker_cases.py", "call"): frozenset({"cancel", "find_order"}),
    ("tests/test_simulated_log.py", "call"): frozenset({"cancel", "find_order"}),
    # Alpaca's adapter, called at its transport seam on a scripted transport that reaches no
    # broker, and handed to the path for the cases sent through the gate (#153).
    ("tests/test_alpaca.py", "call"): frozenset({"made.submit", "made.cancel", "made.find_order"}),
    # The fake broker's fifth refusal, met by a cancel called by hand with no entry stored, and
    # the path's own cancel, which a test wraps to raise once the broker's call has gone out.
    ("tests/test_cancel.py", "call"): frozenset({"broker.cancel", "OrderPath.cancel"}),
    # A watcher of the simulated broker's submit and cancel, which calls each through once a call.
    ("tests/support/watched_broker.py", "call"): frozenset({"submit", "cancel"}),
    # The broker's breaker, which counts each call of the broker the worker hands the path, so
    # the path's own submit, search and cancel reach the broker through it and nothing else (#511).
    ("src/ithildinruntime/execution/breaker.py", "call"): frozenset(
        {"submit", "find_order", "cancel"}
    ),
    # The counting broker called by hand on a scripted transport that reaches no broker, and the
    # simulated broker's submit, which a test wraps to open the breaker after one order (#511).
    ("tests/test_breaker.py", "call"): frozenset(
        {"counted.submit", "counted.cancel", "sim.submit"}
    ),
    # Alpaca's adapter and the counting broker over it, on a scripted transport that reaches no
    # broker, and the simulated broker, called by hand to show what the request budget holds
    # back (#510).
    ("tests/test_request_budget.py", "call"): frozenset(
        {"broker.submit", "broker.cancel", "counted.submit", "counted.cancel"}
    ),
    # A list read that breaks the journal first, handed to recover in place of the broker's.
    ("tests/test_recover.py", "call"): frozenset({"find_order"}),
    ("tests/support/journals.py", "call"): frozenset({"_build", "_append"}),
    ("tests/test_journal", "call"): frozenset({"_build", "_append"}),
    # The receive loop's three asyncio tasks, by the names it holds them under.
    ("src/ithildinruntime/runtime/loop/receive.py", "call"): frozenset(
        {"ticker.cancel", "receiver.cancel", "beater.cancel"}
    ),
    (_PATH, "entry"): None,
    (_JOURNAL, "entry"): None,
    (_PATH, "inside"): frozenset({"Shared", "Unstored", "cleared", "called", "record_of"}),
    (_ACCOUNT, "inside"): frozenset({"Shared", "Unstored"}),
    # The one file that builds a broker, by the mode.
    # It also reads shadow's faults blob into the faults the simulated broker takes (#326).
    # Paper builds Alpaca's adapter there (#153).
    ("src/ithildinruntime/runtime/execution_worker.py", "import"): frozenset(
        {
            "AlpacaBroker",
            "Faults",
            "SimulatedAccount",
            "StoredPrices",
            "SimulatedBroker",
            "read_drill",
        }
    ),
    # The opening of a backtest's or shadow's account, which hands the simulated broker's class to
    # `open_account`, whose static methods write its first call and check which calls its log
    # holds. It builds no broker.
    ("src/ithildinruntime/runtime/opening.py", "import"): frozenset({"SimulatedBroker"}),
    # The replay's copy of shadow's journal as it stood at a decision, written into a folder store
    # of the replay's own, which never reaches the bucket the entries were read from (#390).
    ("src/ithildinruntime/runtime/replay.py", "entry"): frozenset({"journal_entry_key"}),
    # Monitoring's read of which orders shadow journaled as `sending`, and which it abandoned on
    # a read of the broker's clock that failed or was not stored, so a replay never passes an
    # order whose read is not the one that stopped it. It records nothing (#658).
    ("src/ithildinruntime/monitoring/replay.py", "entry"): frozenset(
        {"SendingEntry", "AbandonedEntry"}
    ),
    # Monitoring's read of which orders paper sent and which it abandoned, which the comparison
    # with a replay judges. It matches on the entries' kinds, and builds and records none (#908).
    ("src/ithildinruntime/monitoring/paper.py", "entry"): frozenset(
        {"SendingEntry", "AbandonedEntry"}
    ),
    # `ithildin status`'s `head` of the newest clear's entry, for the time the store stored it.
    # The command only reads, and its tests run it on a store whose every write raises (#368).
    ("src/ithildinruntime/runtime/ithildin/reads.py", "entry"): frozenset({"journal_entry_key"}),
    # The measurement a person runs, which reads the bars and holds no broker and no account.
    ("src/ithildinruntime/runtime/stress_move.py", "reach"): frozenset({"getattr", "vars"}),
}


class Hit(NamedTuple):
    path: str
    line: int
    kind: str
    what: str


def sweep(root: Path) -> list[Hit]:
    """Every hit in the repository at `root`, the exempt ones included."""
    hits: list[Hit] = []
    for folder in ("src", "tests", "scripts"):
        for path in sorted((root / folder).rglob("*.py")):
            where = path.relative_to(root).as_posix()
            hits.extend(found_in(path.read_text(encoding="utf-8"), where))
    return hits


def found_in(source: str, where: str) -> Iterator[Hit]:
    """Every hit in one file's source, as if it stood at `where`."""
    shipped = where.startswith("src/")
    inside = where.startswith(_EXECUTION)
    by_text = IN_WORKERS if inside else ()
    for node in ast.walk(ast.parse(source)):
        line = getattr(node, "lineno", 0)
        match node:
            case ast.Attribute(attr=name) if name in CALLS:
                yield Hit(where, line, "call", _said(node))
            case ast.MatchClass(kwd_attrs=names) if CALLS & set(names):
                yield Hit(where, line, "call", sorted(CALLS & set(names))[0])
            case ast.Call(func=func, args=args) if _last(func) in BY_TEXT:
                for text in (a.value for a in args if isinstance(a, ast.Constant)):
                    if CALLS & set(str(text).split(".")):
                        yield Hit(where, line, "call", str(text))
            case ast.Subscript(value=held, slice=ast.Constant(value=str(text))) if text in CALLS:
                if _last(held) == "__dict__" or _last(getattr(held, "func", held)) == "vars":
                    yield Hit(where, line, "call", text)
        if not shipped:
            continue
        match node:
            case ast.Constant(value=str(text)) if CALLS & set(text.split(".")):
                yield Hit(where, line, "text", text)
            case ast.Name(id=name) | ast.Attribute(attr=name) if name in RECORDED:
                yield Hit(where, line, "entry", name)
            case ast.ImportFrom() | ast.Import():
                for named in _imported(node):
                    if named.rpartition(".")[2] in RECORDED:
                        yield Hit(where, line, "entry", named.rpartition(".")[2])
                    if "brokers" in named.split("."):
                        yield Hit(where, line, "import", named)
        yield from _changes(node, where, line)
        if inside:
            match node:
                case ast.Name(id=name) | ast.Attribute(attr=name) if name in INSIDE:
                    yield Hit(where, line, "inside", name)
                case ast.Attribute(value=held, attr=name) if _owner(held) in PARTS.get(name, ()):
                    yield Hit(where, line, "inside", name)
                case ast.ImportFrom():
                    for named in _imported(node):
                        if named.rpartition(".")[2] in INSIDE:
                            yield Hit(where, line, "inside", named.rpartition(".")[2])
        match node:
            case ast.Name(id=name) | ast.Attribute(attr=name) if name in by_text:
                yield Hit(where, line, "reach", name)
            case ast.ImportFrom() | ast.Import():
                for named in _imported(node):
                    if named.rpartition(".")[2] in by_text:
                        yield Hit(where, line, "reach", named.rpartition(".")[2])


def _changes(node: ast.AST, where: str, line: int) -> Iterator[Hit]:
    """A class built on one of `WHOLE`, and a write to an attribute of one or of `_shared`."""
    if isinstance(node, ast.ClassDef):
        for base in node.bases:
            if _last(base) in WHOLE:
                yield Hit(where, line, "change", f"class {node.name}({_last(base)})")
    targets: list[ast.expr] = []
    if isinstance(node, ast.Assign):
        targets = node.targets
    elif isinstance(node, ast.AugAssign | ast.AnnAssign):
        targets = [node.target]
    for target in targets:
        if isinstance(target, ast.Attribute) and _last(target.value) in WHOLE | {"_shared"}:
            yield Hit(where, line, "change", ast.unparse(target))


def _imported(node: ast.ImportFrom | ast.Import) -> list[str]:
    """Each name an import binds, under the module it comes from."""
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    return [f"{node.module or ''}.{alias.name}" for alias in node.names]


def _last(func: ast.expr) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    return func.attr if isinstance(func, ast.Attribute) else None


def _owner(held: ast.expr) -> str:
    """The last word of what an attribute is read from, such as `path` of `self._order_path`."""
    name = _last(held.func if isinstance(held, ast.Call) else held) or ""
    return name.rpartition("_")[2]


def _said(node: ast.Attribute) -> str:
    """The name, with the one it is read from in the receive loop, whose tasks are named."""
    return f"{node.value.id}.{node.attr}" if isinstance(node.value, ast.Name) else node.attr


def exemption(hit: Hit) -> tuple[str, str] | None:
    """The exemption that lets a hit through, where one does."""
    for (start, kind), names in ALLOWED.items():
        if kind != hit.kind or not hit.path.startswith(start):
            continue
        last = hit.what.rpartition(".")[2]
        if names is None or hit.what in names or last in names:
            return (start, kind)
    return None
