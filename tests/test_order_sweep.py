"""Hard limit 2 as a sweep: nothing in the tree reaches a broker around the order path.

#143's acceptance 3. Each way around is planted as text the sweep parses, so
no test here calls what it looks for.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from tests.support.order_sweep import ALLOWED, exemption, found_in, sweep

REPO = Path(__file__).resolve().parent.parent
IN_EXECUTION = "src/ithildinruntime/execution/send.py"
IN_RUNTIME = "src/ithildinruntime/runtime/execution_worker.py"
IN_MONITORING = "src/ithildinruntime/monitoring/report.py"
IN_TESTS = "tests/test_send.py"
IN_SCRIPTS = "scripts/flatten.py"
IN_RESEARCH = "research/chan_bollinger/engine.py"

# One call to the broker, in the ways it could be written.
WAYS: dict[str, tuple[str, str]] = {
    "a broker called by hand": (IN_EXECUTION, "broker.submit(intent)"),
    "a broker's cancel called by hand": (IN_EXECUTION, "broker.cancel('b-1')"),
    "a cancel entry built around the path": (IN_EXECUTION, "CancelEntry(name, broker, 1, 3)"),
    "a cancel by the broker's id built around the path": (
        IN_EXECUTION,
        "RowCancelEntry(broker, None, 2, 1, 3)",
    ),
    "a broker called in a test": (IN_TESTS, "broker.submit(intent)"),
    "a broker called in a script": (IN_SCRIPTS, "Broker().submit(intent)"),
    "a real broker's adapter imported in research": (
        IN_RESEARCH,
        "from ithildinruntime.execution.brokers.alpaca import AlpacaBroker",
    ),
    "a path that resizes in research": (IN_RESEARCH, "class Resized(OrderPath): ..."),
    "the private submit": (IN_TESTS, "path._submit(ack)"),
    "a path's broker": (IN_TESTS, "path._broker"),
    "a bound method kept": (IN_EXECUTION, "go = broker.submit\ngo(intent)"),
    "a cancel": (IN_RUNTIME, "broker.cancel('b-1')"),
    "a search for an order": (IN_MONITORING, "broker.find_order(intent, since, {})"),
    "a match pattern": (
        IN_EXECUTION,
        "match broker:\n    case Broker(submit=go):\n        go(intent)",
    ),
    "a name by its text": (IN_TESTS, "getattr(broker, 'submit')(intent)"),
    "a method by its text": (IN_TESTS, "operator.methodcaller('submit', intent)(broker)"),
    "a getter by its text": (IN_TESTS, "attrgetter('_broker')(path)"),
    "a name kept as text": (IN_MONITORING, "NAME = 'submit'"),
    "any getattr in execution": (IN_EXECUTION, "getattr(broker, 'sub' + 'mit')(intent)"),
    "any getattr in runtime": (IN_RUNTIME, "getattr(broker, name)(intent)"),
    "an imported getter": (IN_EXECUTION, "from operator import attrgetter as at"),
    "an object's own names": (IN_EXECUTION, "vars(broker)[name](intent)"),
    "an object's listed names": (IN_RUNTIME, "[n for n in dir(broker)]"),
    "an object's dictionary": (IN_RUNTIME, "broker.__dict__[name]"),
    "an entry built around the path": (
        IN_EXECUTION,
        "journal.record(view, SendingEntry(name), at)",
    ),
    "an entry's class imported": (IN_RUNTIME, "from ithildinruntime.journal import VerdictEntry"),
    "an entry's class through its package": (IN_EXECUTION, "journal.AbandonedEntry(name, 'x')"),
    "an entry written to the store": (IN_EXECUTION, "store.create(journal_entry_key(a, 7), d, s)"),
    "an entry appended around the fold": (IN_EXECUTION, "journal._append(journal._build(b, at))"),
    "a path that resizes": (
        IN_EXECUTION,
        "class Resized(OrderPath):\n    def _just_sending(self, *given): ...",
    ),
    "a gate that always approves": (IN_RUNTIME, "class Yes(risk.Gate):\n    pass"),
    "a path with its check replaced": (IN_EXECUTION, "OrderPath._asked = mine"),
    "a control replaced": (IN_MONITORING, "Controls.stopping = lambda *given: None"),
    "an account of another kind": (IN_RUNTIME, "class Mine(Account):\n    pass"),
    "a keeper of another kind": (IN_MONITORING, "class Mine(Unstored):\n    pass"),
    "a journal of another kind": (IN_MONITORING, "class Mine(Journal):\n    pass"),
    "a check replaced with its type": (IN_MONITORING, "OrderPath._asked: object = mine"),
    "a check added to": (IN_MONITORING, "Gate.checks += 1"),
    "a path's parts rebuilt": (IN_EXECUTION, "OrderPath(replace(Shared(), gate=g), b, r)"),
    "a path's parts imported": (
        IN_RUNTIME,
        "from ithildinruntime.execution.order_path import Shared",
    ),
    "a path's gate replaced": (IN_RUNTIME, "path._shared.gate = yes"),
    "a path's parts rebuilt from its own": (
        IN_EXECUTION,
        "OrderPath(replace(path._shared, gate=yes), broker, report)",
    ),
    "a path's parts replaced": (IN_RUNTIME, "path._held = other"),
    "an account's parts replaced": (IN_RUNTIME, "account._shared = other"),
    **{
        f"the parts of {held}": (IN_RUNTIME, f"x = replace({held}._shared, gate=yes)")
        for held in ("self._path", "self._account", "self.order_path", "account.path(b, r)")
    },
    "the parts a stage's own path holds": (IN_RUNTIME, "self._path._held = other"),
    "a broker's call unmarked": (IN_EXECUTION, "self._path._shared.called.clear()"),
    "a broker's call unmarked by hand": (IN_EXECUTION, "shared.called.discard(6)"),
    "an acknowledgement set by hand": (IN_EXECUTION, "shared.cleared[6] = ack"),
    "an entry's class by its kind": (IN_EXECUTION, "KINDS['sending'](name)"),
    "an entry read back to be recorded": (IN_EXECUTION, "journal.record(v, record_of(e), at)"),
    "a name by its path": (IN_TESTS, "attrgetter('path._broker')(world)"),
    "a name in a dictionary": (IN_TESTS, "path.__dict__['_broker'].x()"),
    "a name in an object's vars": (IN_SCRIPTS, "vars(path)['_broker']"),
    "a name got past its object": (IN_TESTS, "object.__getattribute__(broker, 'submit')"),
    "a static getter": (IN_TESTS, "inspect.getattr_static(broker, 'submit')"),
    "a name kept as a path": (IN_MONITORING, "attrgetter('_broker.submit')(path)"),
    "an object's members": (IN_EXECUTION, "inspect.getmembers(broker)"),
    "a method set": (IN_RUNTIME, "setattr(OrderPath, name, mine)"),
    "a broker imported by a stage": (
        IN_EXECUTION,
        "from ithildinruntime.execution.brokers.simulated import SimulatedBroker",
    ),
    "a broker imported by its package": (IN_EXECUTION, "from . import brokers"),
    "a broker imported by another worker": (
        "src/ithildinruntime/runtime/risk_worker.py",
        "import ithildinruntime.execution.brokers",
    ),
}


def test_3_nothing_in_the_tree_reaches_a_broker_around_the_path() -> None:
    hits = [hit for hit in sweep(REPO) if exemption(hit) is None]
    assert not hits, "\n".join(f"{h.path}:{h.line}: {h.kind} {h.what}" for h in hits)


@pytest.mark.parametrize("folder", ["src", "tests", "scripts", "research"])
def test_3_a_call_planted_in_any_folder_of_code_is_caught(tmp_path: Path, folder: str) -> None:
    planted = tmp_path / folder / "deep" / "planted.py"
    planted.parent.mkdir(parents=True)
    planted.write_text("def go(broker, order):\n    return broker.submit(order)\n")
    assert [hit.path for hit in sweep(tmp_path)] == [f"{folder}/deep/planted.py"]


def test_3_every_exemption_is_used_and_so_is_each_name_in_it() -> None:
    hits = sweep(REPO)
    used = {exemption(hit) for hit in hits}
    assert set(ALLOWED) <= used, set(ALLOWED) - used
    for (start, kind), names in ALLOWED.items():
        mine = [h for h in hits if h.kind == kind and h.path.startswith(start)]
        seen = {h.what for h in mine} | {h.what.rpartition(".")[2] for h in mine}
        assert names is None or names <= seen, (start, names - seen)


@pytest.mark.parametrize("way", WAYS)
def test_3_each_way_around_is_caught(way: str) -> None:
    where, source = WAYS[way]
    hits = [hit for hit in found_in(source, where) if exemption(hit) is None]
    assert hits, f"{way} passes the sweep"


def test_3_an_ordinary_word_is_no_hit() -> None:
    """`ithildin stop clear`, and a local of that name, are no part of the path."""
    for source in (
        *(
            "cleared = read_stop(store)",
            "state.cleared = True",
            "stop.cleared()",
            "self.called = 0",
        ),
        *("self._held = {}", "view._shared.lock", "self._shared = None"),
    ):
        assert not list(found_in(source, IN_EXECUTION)), source


def test_3_the_receive_loops_tasks_are_exempt_by_name_and_no_other_is() -> None:
    loop = "src/ithildinruntime/runtime/loop/receive.py"
    for task in ("ticker", "receiver", "beater"):
        (hit,) = found_in(f"{task}.cancel()", loop)
        assert exemption(hit) is not None
    for other in ("broker.cancel('b-1')", "self._held.cancel('b-1')", "ticker.submit(intent)"):
        assert [h for h in found_in(other, loop) if exemption(h) is None], other


def test_3_the_order_path_holds_one_call_of_a_brokers_submit_and_one_of_its_own() -> None:
    """An exemption names a call and not how many, so a second route would pass it."""
    where = "src/ithildinruntime/execution/order_path.py"
    hits = [h.what for h in found_in((REPO / where).read_text(), where) if h.kind == "call"]
    assert sorted(h for h in hits if h.endswith("submit")) == ["self._submit", "submit"]
    # The one is written once, and every read goes through `_called`.
    assert hits.count("self._broker") == 4
    # A cancel is called once, through `_called`, as each read is.
    assert hits.count("b.cancel") == 1


def test_3_ithildin_status_names_a_journal_entrys_key_only_to_read_its_stored_time() -> None:
    """The exemption names a key and not how it is used, so a write at it would pass it."""
    where = "src/ithildinruntime/runtime/ithildin/reads.py"
    source = (REPO / where).read_text()
    hits = [h.what for h in found_in(source, where) if h.kind == "entry"]
    # Its import, and the one call below.
    assert hits == ["journal_entry_key", "journal_entry_key"]
    calls = [
        node
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "stored"
        and node.args
        and isinstance(node.args[0], ast.Call)
        and isinstance(node.args[0].func, ast.Name)
        and node.args[0].func.id == "journal_entry_key"
    ]
    # `_Reader.stored` asks the store's `head` of the key it is given. The `status` tests hold it
    # to that, since their store raises on every write.
    assert len(calls) == 1
    # And the file names none of the store's writes or a stage's, called or not, calls the
    # journal's `record` nowhere, and builds each `Journal` it calls by name with no writer, which
    # `record` needs. The check reads names in the source, so a write reached another way passes
    # it, such as through a helper imported by a bare name, a method named in a string, or a
    # `record` or a `Journal` bound to another name first. The `status` tests' store, which raises
    # on every write, is what catches such a write, and only on a path those tests run.
    writes = {"create", "replace_if_match", "delete_if_match", "announce", "put", "put_result"}
    tree = ast.parse(source)
    named = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert not named & writes
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)]
    assert not [n for n in calls if isinstance(n.func, ast.Attribute) and n.func.attr == "record"]
    journals = [n for n in calls if isinstance(n.func, ast.Name) and n.func.id == "Journal"]
    assert journals
    for n in journals:
        assert len(n.args) <= 2
        assert not [a for a in n.args if isinstance(a, ast.Starred)]
        assert all(k.arg not in {"writer", None} for k in n.keywords)


def test_3_what_is_out_of_the_sweeps_reach() -> None:
    """Some of the spellings that pass, so nobody reads the sweep as whole."""
    for where, source in (
        (IN_TESTS, "getattr(broker, 'sub' + 'mit')(intent)"),
        (IN_TESTS, "N = 'submit'\ngetattr(broker, N)(intent)"),
        (IN_MONITORING, "getattr(broker, 'sub' + 'mit')(intent)"),
        (IN_MONITORING, "store.create(f'journal/{a}/{n:012d}.json', data, sha)"),
        (IN_MONITORING, "journal.record(view, replace(old, client_order_id=n), at)"),
        (IN_EXECUTION, "path._asked = mine"),
        (IN_EXECUTION, "P = OrderPath\nP._asked = mine"),
        (IN_TESTS, "vars(path).get('_broker')"),
    ):
        assert not list(found_in(source, where)), source
