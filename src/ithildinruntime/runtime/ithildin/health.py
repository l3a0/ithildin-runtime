"""What `ithildin dashboard` shows of one account, read as data for its page.

#676 holds what the page is for, and docs/what-a-person-runs.md's
`#### The commands that read` says what each panel shows a person. Six rules
follow, which `reads.py`'s rules for `status` carry over to a page.

1. **One way to read each item.** Each item `status` also reads is read
   through the function `status` reads it through, in `reads.py`, such as
   `_stop_state` for the loss stop, `_open_firings` for the halts and `_pin`
   for the pin, so the page and `status` cannot disagree about what the store
   holds. Only how the item is shown differs.
2. **It computes no figure a stage computes.** It shows what a stage stored,
   such as each stage's result and monitoring's status of each decision, and
   never works one out again. The verdict, the counts and what needs a person
   are the page's own reading of what it read.
3. **A failed read hides nothing else.** Each read that fails adds the line
   `status` would print for it to `unread`, and the rest is still read.
4. **Blobs of other packages are read as JSON.** Monitoring's status of a
   decision, its ping record and its page claims live where this package may
   not import them, so their fields are read by name, and
   tests/test_ithildin_dashboard.py writes each with monitoring's own type and
   names. A status is shown only where monitoring's result of the decision lists
   it with the same SHA-256, as monitoring itself reads it back.
5. **The newest run of the last week.** A run is named by its session date,
   so the page shows the newest run of the last `_RUN_WINDOW`, labelled with its
   date. An evening after 00:00 UTC and a weekend still show the session that
   ended last. A weekday market holiday starts a run of its own, whose plan
   holds no decision, so the page shows that run with a line saying no
   decision's result is stored, as it does on a session's morning, and does
   not tell either from a decision that never ran.
6. **What stops trading reads as halted, as execution reads it.** A kill
   switch that cannot be read is read as pulled, a loss stop that cannot be read
   as stopping every order, and a strategy's off switch that cannot be read as
   halting each decision, because execution reads them so. `needs` lists each,
   worst first, with a command that only reads and never a clear, because each
   clear checks what the page cannot see, and on live only the owner may run
   one.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, MutableMapping
from datetime import UTC, datetime, timedelta
from typing import Any

from ithildinruntime.core import (
    DRILLS,
    MONITORING_STAGE,
    Account,
    BlobStore,
    CodecError,
    DecisionResult,
    DrillRecord,
    Lease,
    StopState,
    StoreError,
    SwitchUnreadable,
    account_halts_prefix,
    is_name,
    loss_stop_key,
    output_key,
    page_sent_key,
    pages_prefix,
    plan_key,
    read_drill_record,
    read_kill_switch,
    sha256_of,
    strategies_said,
)
from ithildinruntime.journal import Journal, View
from ithildinruntime.journal.initial_risk import WORKING
from ithildinruntime.journal.stop import Latched

from .reads import (
    _MONITORING,
    _NOT_RECORDED,
    _SUPERVISOR,
    _caps,
    _decoded,
    _disputed,
    _ended,
    _explain_result,
    _firing_facts,
    _journal,
    _known_strategies,
    _load_claims,
    _newest_beat,
    _off_switch,
    _open_firings,
    _pin,
    _ping,
    _read_lease,
    _Reader,
    _recent_runs,
    _releases,
    _results_by_stage,
    _run_strategies,
    _say_unknown,
    _since,
    _stop_firing,
    _stop_state,
    _strategies_pin,
    _supervisor_beat,
    _switch_entries,
    _time,
    _Unread,
)
from .release_check import is_digest
from .running import NEXT

__all__ = ["OUTSIDE", "SUPERVISOR_LIMIT", "account_health", "iso", "no_account"]

# Where a drill's records live in an environment's bucket, as `core.drill_record_key` builds them.
_DRILLS = "drills/"
# The name of monitoring's status of each decision, as monitoring/stage.py's `STATUS_OUTPUT`
# names it. tests/test_ithildin_dashboard.py holds this to that name, since the tool may not
# import monitoring.
_STATUS = "status"
# How far back the page looks for the newest run, past a long weekend.
_RUN_WINDOW = timedelta(days=7)
# How old the supervisor's newest heartbeat may be in an open run before the page says it is
# silent: monitoring's own `SUPERVISOR_LIMIT`, which tests/test_ithildin_dashboard.py holds this
# to, since the tool may not import monitoring.
SUPERVISOR_LIMIT = timedelta(seconds=60)
# What no process writes today. `status` names a worker's heartbeat and restart count here too.
# The page leaves both out, since processes write both: the host keeps the heartbeat file, which
# `OUTSIDE` names, and systemd and execution's start records keep the restart count.
NOT_STORED = _NOT_RECORDED.removeprefix("a worker's heartbeat and restart count, ")
# What is stored outside the account's bucket, where the dashboard's session cannot read.
OUTSIDE = (
    "the session-ready check and the promotion job's check, which are CloudWatch alarms",
    "the dead-man check, whose state healthchecks.io holds",
    "the budget alarm and the month's spend, which AWS Budgets holds",
    "every alarm but monitoring's own, and the forwarder's refusals and count of pages, which "
    "the forwarder keeps on the host",
    "a worker's heartbeat file, which the host keeps",
)

Json = dict[str, Any]


def no_account(environment: str) -> Json:
    """An environment the table names no account for, such as live until #11 adds one."""
    return {"environment": environment, "account": None}


def account_health(
    store: BlobStore,
    account: Account,
    now: datetime,
    kept: Journal | None = None,
    results: MutableMapping[str, DecisionResult] | None = None,
) -> Json:
    """Everything the page shows of `account`, read once, with each read that failed in `unread`.

    `kept` is a `Journal` kept across refreshes, which reads forward from the
    newest entry it checked. `results` keeps each stage's decoded result by its
    key across refreshes, since a result is written once.
    """
    unread: list[str] = []
    read = _Reader(store, unread.append)
    if results is not None:
        read._results.update(results)
    view = _journal(read, account, kept)
    run = _newest_run(read, account, now)
    shown: Json = {
        "environment": account.environment,
        "account": account.name,
        "deployment": account.deployment,
        "bucket": account.bucket,
        "read_at": iso(now),
        "switch": _switch(read, account),
        "strategies": _strategies(read, account, view, now),
        "stop": _stop(read, account, view),
        "lease": _lease(read, account),
        "halts": _halts(read, account, view),
        "pin": _pinned(read),
        "strategies_pin": _strategies_pinned(read),
        "run": run,
        "beats": _beats(read, account, now),
        "orders": _orders(view, account, run),
        "pages": _pages(read, account, run),
        "drills": _drills(read, account),
        "load": _load(read),
        "not_stored": NOT_STORED,
        "outside": list(OUTSIDE),
    }
    if results is not None:
        results.update({k: v for k, v in read._results.items() if v is not None})
    shown["journal"] = None if view is None else view.through.seq
    shown["unread"] = unread
    shown["code"] = read.code
    shown["silent"] = _silent(shown, now)
    shown["verdict"] = _verdict(shown)
    shown["needs"] = _needs(shown)
    pin = _pin_digest(shown)
    # A drill or a run whose record names no digest, by the same test, is unknown too.
    for drill in shown["drills"]["items"]:
        known = pin is not None and is_digest(drill["digest"])
        drill["on_pin"] = drill["digest"] == pin if known else None
    run = shown["run"]
    if run is not None:
        # Whether the newest run ran the pinned release, unknown where either is not known.
        releases = run["releases"]
        known = pin is not None and releases and all(is_digest(r) for r in releases)
        run["on_pin"] = pin in releases if known else None
    shown["tiles"] = _tiles(shown)
    return shown


def _switch(read: _Reader, account: Account) -> Json:
    try:
        pulled = read_kill_switch(read.store, account.name)
    except SwitchUnreadable as unread:
        read.failed("kill switch, which execution then reads as pulled,", unread.error)
        return {"state": "unread"}
    if pulled is None:
        return {"state": "not pulled"}
    entries = _switch_entries(read, account, pulled)
    return {
        "state": "pulled",
        "stored_at": iso(pulled.stored_at),
        "entries": None
        if entries is None
        else [
            {"name": name, "reasons": [p.reason or "no reason kept" for p in entry.pulls]}
            for name, entry in sorted(entries.items())
        ],
    }


def _strategies(read: _Reader, account: Account, view: View | None, now: datetime) -> list[Json]:
    """Each strategy, with its off switch and which session runs it.

    `runs` is `None` where the session under way and the next both run the strategy. `named` is
    false where no place read has the name, and `idle` is true where every place was read too, so
    its off switch stops nothing.
    """
    known = _known_strategies(read, account, view, now, _RUN_WINDOW)
    # The pin's own line says a pin that is missing or names no choice.
    _say_unknown(
        read,
        [
            one
            for one in known.unread
            if one.where != NEXT or one.bundle or isinstance(one.error, StoreError)
        ],
    )
    shown = []
    for one in known.strategies:
        found = _off_switch(read, account, one.name)
        state = "unread" if isinstance(found, _Unread) else "on" if found is None else "off"
        shown.append(
            {
                "strategy": one.name,
                "state": state,
                "runs": one.runs or None,
                "named": one.named,
                "idle": one.idle,
            }
        )
    return shown


def _stop(read: _Reader, account: Account, view: View | None) -> Json:
    latch = view.stop if view is not None else Latched()
    state, holds = _stop_state(read, account, latch)
    if state is None:
        return {"state": "unread"}
    if state is StopState.ABSENT:
        return {"state": "not fired", "known": view is not None}
    status = f"ithildin status --account {account.name}"
    if view is None:
        # The firing is named only by the journal, so the page names no entry to guess.
        why = "the journal could not be read, so the firing in force is not known"
        return {"state": "fired", "why": f"{why}{_after(holds)}", "command": status}
    # The clear is never copied: it checks that every release still running reads
    # `stop_cleared`, which the page cannot see, and on live only the owner may run it.
    # `status` names the entry to clear and the command that clears it.
    _, what = _stop_firing(view, latch, loss_stop_key(account.name))
    return {"state": "fired", "why": f"{what}{_after(holds)}", "command": status}


def _after(holds: str) -> str:
    """What the stop's blob holds, as a sentence after another that carries no full stop."""
    return f".{holds.removesuffix('.')}" if holds else ""


def _lease(read: _Reader, account: Account) -> Json:
    lease = _read_lease(read, account)
    if lease is None:
        return {"state": "none"}
    if not isinstance(lease, Lease):
        return {"state": "unread"}
    return {
        "state": "free" if lease.handler is None else "held",
        "run": lease.run,
        "release": lease.release,
        "restart_count": lease.restart_count,
        "expires": None if lease.expires is None else iso(lease.expires),
        "owed": lease.owed,
    }


def _halts(read: _Reader, account: Account, view: View | None) -> Json:
    found, missed = _open_firings(read, account, view)
    shown = []
    for firing in found:
        reason, at = _firing_facts(read, account, view, firing)
        shown.append(
            {
                "id": firing.firing or firing.key,
                "kind": "outside fill"
                if firing.confirms
                else "fill in dispute"
                if _disputed(view, firing) is not None
                else "unmatched entry"
                if firing.key is None
                else _kind(firing.key, account),
                "reason": reason,
                "at": None if at is None else iso(at),
                "holds": firing.why,
                "command": f"ithildin halt explain --account {account.name} {firing.firing}"
                if firing.firing is not None
                else None,
            }
        )
    return {"open": shown, "missed": missed, "counted_clears": view is not None}


def _kind(key: str, account: Account) -> str:
    return "account halt" if key.startswith(account_halts_prefix(account.name)) else "strategy halt"


def _pinned(read: _Reader) -> Json:
    pin = _pin(read)
    if pin is None:
        return {"state": "none"}
    if isinstance(pin, _Unread):
        return {"state": "unread"}
    # A value that is no digest names none, by the one test every reader in the tool uses.
    digest = pin.get("digest")
    return {"state": "stored", "digest": digest if is_digest(digest) else None}


def _strategies_pinned(read: _Reader) -> Json:
    """Whose strategies the environment is told to run, in words, `None` where it names none."""
    pin = _strategies_pin(read)
    if pin is None:
        return {"state": "none"}
    if isinstance(pin, _Unread):
        return {"state": "unread"}
    return {"state": "stored", "said": pin or None}


def _newest_run(read: _Reader, account: Account, now: datetime) -> Json | None:
    """The newest run of the last week: how it ended, its plan, and each decision by stage."""
    runs = _recent_runs(read, account, now, _RUN_WINDOW)
    if isinstance(runs, _Unread) or not runs:
        return None
    run = max(runs)
    keys = runs[run]
    results = _results_by_stage(keys)
    decisions = sorted({d for named in results.values() for d in named})
    cells: dict[str, dict[str, Json]] = {}
    for stage, named in results.items():
        for decision, key in named.items():
            result = _decoded(read, key, f"run {run}'s result of {stage}")
            cell: Json
            if result is None:
                cell = {"state": "unread"}
            elif result.halt is None:
                cell = {"state": "ok"}
            else:
                cell = {
                    "state": "halt",
                    "reason": result.halt.reason,
                    "command": _explain_result(account, run, decision, stage),
                }
            cells.setdefault(decision, {})[stage] = cell
    monitoring = results.get(MONITORING_STAGE, {})
    stages = sorted(results)
    shown = [
        {
            "at": iso(_decision_time(d)),
            "cells": cells.get(d, {}),
            "status": _status(read, account, run, d, monitoring.get(d)),
        }
        for d in decisions
    ]
    for decision in shown:
        decision["worst"] = _worst(stages, decision)
    return {
        "name": run,
        # Whether `ithildin halt explain` with no id reads this run, which it does from
        # yesterday on in UTC.
        "explained": run >= _since(now),
        "ended": _ended(read, account, run, keys, now),
        "caps": [
            {
                "component": cap.component,
                "count": cap.count,
                "cap": cap.cap,
                "running": cap.running,
                "instances": cap.instances,
                "last_exit": cap.last_exit,
                "at": iso(cap.reached_at),
            }
            for _, cap in _caps(read, account, run, keys)
        ],
        "releases": _releases(read, account, run, keys),
        "plan": plan_key(account.deployment, run) in keys,
        "strategies": _run_strategies(read, account, run, keys),
        "stages": stages,
        "decisions": shown,
        "counts": [
            {"state": state, "count": n}
            for state in _WORST
            if (n := sum(d["worst"] == state for d in shown))
        ],
    }


# A decision's states, worst first: a halt, a result or status not read, one not stored yet,
# and stored.
_WORST = ("halt", "unread", "wait", "ok")


def _worst(stages: list[str], decision: Json) -> str:
    """The worst of a decision's stage results and monitoring's status of it.

    A stage with no result, and a status not stored yet, read as not finished. A state outside
    `_WORST` reads as not read, so a state added later never reads as stored.
    """
    cells = decision["cells"]
    status = decision["status"]["state"]
    states = [cells[s]["state"] if s in cells else "wait" for s in stages]
    states.append("wait" if status == "none" else status)
    known = {s if s in _WORST else "unread" for s in states}
    return next(w for w in _WORST if w in known)


def _status(read: _Reader, account: Account, run: str, decision: str, result: str | None) -> Json:
    """Monitoring's status of a decision, read as monitoring reads it back, or why it is not.

    The status is shown only where monitoring's result of the decision holds no
    halt and lists the status with the SHA-256 of the bytes read, so a status left
    by an attempt whose result then halted is never shown as the decision's.
    """
    if result is None:
        return {"state": "none"}
    what = f"run {run}'s monitoring status of {decision}"
    found = _decoded(read, result, f"run {run}'s result of {MONITORING_STAGE}")
    if found is None:
        return {"state": "unread"}
    if found.halt is not None:
        return {"state": "none"}
    key = output_key(account.deployment, run, _decision_time(decision), MONITORING_STAGE, _STATUS)
    listed = [ref for ref in found.outputs if ref.key == key]
    if not listed:
        return {"state": "none"}
    data = read.get(key, what)
    if not isinstance(data, bytes):
        return {"state": "unread"}
    if sha256_of(data) != listed[0].sha256:
        read.failed(what, ValueError(f"its SHA-256 differs from the one {result} lists"))
        return {"state": "unread"}
    try:
        body = json.loads(data)
        entry = body["body"]["entries"][0]
        succeeded, halted = entry["succeeded"], entry["halted"]
    except (ValueError, LookupError, TypeError) as error:
        read.failed(what, error)
        return {"state": "unread"}
    return {
        "state": "ok" if succeeded is True else "halt",
        "halted": [str(h) for h in halted or []],
    }


def _beats(read: _Reader, account: Account, now: datetime) -> Json:
    shown: Json = {"supervisor": None, "ping": None}
    what = "supervisor's last heartbeat"
    key = _newest_beat(read, account, _SUPERVISOR, now, what)
    if isinstance(key, str):
        beat = _supervisor_beat(read, key, what)
        shown["supervisor"] = {"unread": True} if beat is None else {"at": iso(beat.at)}
    elif isinstance(key, _Unread):
        shown["supervisor"] = {"unread": True}
    what = "newest ping record"
    key = _newest_beat(read, account, _MONITORING, now, what)
    if isinstance(key, _Unread):
        shown["ping"] = {"unread": True}
    if isinstance(key, str):
        body = _ping(read, key, what)
        if body is None:
            shown["ping"] = {"unread": True}
        else:
            at = _time(body.get("at"))
            shown["ping"] = {
                "at": None if at is None else iso(at),
                "as_stored": str(body.get("at")),
                "withheld": bool(body.get("withheld")),
            }
    return shown


def _orders(view: View | None, account: Account, run: Json | None) -> Json:
    """The newest run's orders, from the journal, in the order their intents were journaled."""
    if view is None:
        return {"known": False, "items": []}
    if run is None:
        return {"known": True, "items": []}
    items = []
    for record in view.orders.values():
        decided = view.decisions.get(record.decision) or view.closes.get(record.decision)
        if decided is None or decided.run != run["name"]:
            continue
        if decided.deployment != account.deployment:
            continue
        intent = record.intent
        items.append(
            {
                "client_order_id": intent.client_order_id,
                "strategy": intent.strategy,
                "instrument": str(intent.instrument),
                "qty": str(intent.qty),
                "type": str(intent.type),
                "time_in_force": str(intent.time_in_force),
                "state": str(record.state),
                "working": record.state in WORKING,
                "filled": str(record.filled),
                "sent_at": None if record.sent_at is None else iso(record.sent_at),
                "decision_at": iso(decided.decision_at),
            }
        )
    return {"known": True, "items": items}


def _pages(read: _Reader, account: Account, run: Json | None) -> Json:
    """Each page monitoring claimed in the newest run, and whether its sent record is stored."""
    if run is None:
        return {"known": True, "items": []}
    prefix = pages_prefix(account.deployment, run["name"])
    keys = read.list(prefix, None, f"run {run['name']}'s page claims")
    if isinstance(keys, _Unread):
        return {"known": False, "items": []}
    items = []
    for key in sorted(k for k in keys if k.endswith("/claim.json")):
        page = key.removeprefix(prefix).removesuffix("/claim.json")
        body = read.object(key, f"page {page}'s claim")
        if not isinstance(body, dict):
            continue
        claimed = _time(body.get("claimed_at"))
        items.append(
            {
                "page": page,
                "claimed_at": None if claimed is None else iso(claimed),
                "reason": str(body.get("reason", "")),
                "section": str(body.get("section", "")),
                # A name no key may hold reads as not sent, rather than hiding the account.
                "sent": is_name(page)
                and page_sent_key(account.deployment, run["name"], page) in keys,
            }
        )
    return {"known": True, "items": items}


def _drills(read: _Reader, account: Account) -> Json:
    """Each drill's newest record of this account's deployment.

    One bucket can hold several deployments' records, so a drill's records are
    read newest first until one names this deployment. A drill with no record of
    this deployment is not listed, since `DRILLS` does not say which
    environments run each drill's steps.
    """
    keys = read.list(_DRILLS, None, "drill records")
    if isinstance(keys, _Unread):
        return {"known": False, "items": []}
    by_drill: dict[str, list[str]] = {}
    for key in keys:
        by_drill.setdefault(key.removeprefix(_DRILLS).partition("/")[0], []).append(key)
    items = []
    for drill, named in sorted(by_drill.items()):
        record = _newest_drill(read, account, drill, sorted(named, reverse=True))
        if record is None:
            continue
        known = DRILLS.get(drill)
        items.append(
            {
                "drill": drill,
                "row": record.row if known is None else known.row,
                "gate": record.gate,
                "session": record.session,
                "digest": record.digest,
                "strategies": strategies_said(record.bundle),
                "at": iso(record.at),
                "held": record.held,
                "push": record.push,
                "email": record.email,
            }
        )
    return {"known": True, "items": items}


def _newest_drill(
    read: _Reader, account: Account, drill: str, keys: list[str]
) -> DrillRecord | None:
    for key in keys:
        data = read.get(key, f"drill {drill}'s record {key}")
        if not isinstance(data, bytes):
            return None
        try:
            record = read_drill_record(data)
        except CodecError as error:
            read.failed(f"drill {drill}'s record {key}", error)
            return None
        if record.deployment == account.deployment:
            return record
    return None


def _load(read: _Reader) -> Json:
    """Each load level monitoring claimed, as `status` reads the claims."""
    claims = _load_claims(read)
    if claims is None:
        return {"known": False, "items": []}
    return {
        "known": True,
        "items": [
            {"parameter": p, "level": level, "at": None if at is None else iso(at)}
            for p, level, at in claims
        ],
    }


def _silent(shown: Mapping[str, Any], now: datetime) -> str | None:
    """Why an open run has no live supervisor or ping, or `None` where nothing says so."""
    run = shown["run"]
    if run is None or run["ended"] != "open":
        return None
    beat = shown["beats"]["supervisor"]
    if beat is None:
        return "No supervisor heartbeat is stored in the last 24 hours, in an open run"
    if "unread" in beat:
        return "The supervisor's newest heartbeat could not be read, in an open run"
    if now - datetime.fromisoformat(beat["at"]) > SUPERVISOR_LIMIT:
        return f"The supervisor's newest heartbeat is of {beat['at']}, in an open run"
    ping = shown["beats"]["ping"]
    if ping is not None and ping.get("withheld"):
        return "Monitoring withheld its newest dead-man ping"
    return None


def _newest_halted(run: Json | None) -> Json | None:
    """The newest decision's halt, from monitoring's status of it or a stage's result."""
    if run is None or not run["decisions"]:
        return None
    newest = run["decisions"][-1]
    # Whether it halted is the same judgement the run panel draws, from `_worst`.
    if newest["worst"] != "halt":
        return None
    halted = [stage for stage, cell in sorted(newest["cells"].items()) if cell["state"] == "halt"]
    if newest["status"]["state"] == "halt":
        halted = sorted(set(halted) | set(newest["status"]["halted"]))
    # The reason and command come from a stage whose own result halted. Monitoring's status can
    # name a stage whose result now reads otherwise, such as one this read could not read.
    cells = newest["cells"]
    cell = next((cells[s] for s in halted if cells.get(s, {}).get("state") == "halt"), None)
    return {
        "at": newest["at"],
        "stages": halted,
        "reason": None if cell is None else cell["reason"],
        "command": None if cell is None else cell["command"],
    }


def _where(halted: Json) -> str:
    """Where the newest decision halted: its stages, or that monitoring's status names none."""
    return ", ".join(halted["stages"]) or "a stage monitoring's status of it does not name"


def _verdict(shown: Mapping[str, Any]) -> Json:
    """The page's one-line reading of what stops trading, worst first, from what it read."""
    run = shown["run"]
    switch, stop = shown["switch"]["state"], shown["stop"]["state"]
    if switch == "pulled":
        return {"state": "halt", "words": "Kill switch pulled"}
    if switch == "unread":
        return {"state": "halt", "words": "Kill switch not read, so execution reads it as pulled"}
    if stop == "fired":
        return {"state": "halt", "words": "Loss stop fired"}
    if stop == "unread":
        return {"state": "halt", "words": "Loss stop not read, so execution sends no order"}
    if shown["halts"]["open"]:
        return {"state": "halt", "words": "Halted"}
    if run is not None and run["ended"].startswith("halted"):
        return {"state": "halt", "words": f"Run {run['ended']}"}
    halted = _newest_halted(run)
    if halted is not None:
        return {
            "state": "warn",
            "words": f"The newest decision halted at {_where(halted)}",
        }
    if shown["silent"] is not None:
        return {"state": "warn", "words": shown["silent"]}
    refused = _clears_refuse(shown)
    if refused is not None:
        return {"state": "warn", "words": refused}
    states = {s["state"] for s in shown["strategies"] if s["named"]}
    if "off" in states:
        return {"state": "warn", "words": "A strategy is switched off"}
    if "unread" in states:
        return {"state": "warn", "words": "A strategy's off switch was not read, so it halts"}
    if shown["unread"]:
        return {"state": "warn", "words": "Some reads failed"}
    if run is None:
        return {"state": "warn", "words": "No run in the last 7 days"}
    if run["ended"] != "open":
        return {"state": "ok", "words": "Session ended"}
    # A weekday market holiday's run, a session's morning and a decision that never ran all
    # hold no decision's result. The page does not read the plan's times, so it cannot tell
    # them apart, and says only what is stored.
    words = "Trading" if run["decisions"] else "Run open, no decision stored"
    return {"state": "ok", "words": words}


def _needs(shown: Mapping[str, Any]) -> list[Json]:
    """What needs a person, worst first, each with a command to copy where one helps.

    A pulled kill switch and a fired loss stop copy `status` and never a clear.
    Each clear has rules the page cannot see: it checks that every release
    still running reads the clear, a switch's `rollback` entry stays until the
    rolled back digest runs, and on live only the owner may clear either.
    `status` names a fired stop's entry and its clear, and each entry of a
    pulled switch.
    """
    account = shown["account"]
    status = f"ithildin status --account {account}"
    halt: list[Json] = []
    warn: list[Json] = []
    switch = shown["switch"]
    if switch["state"] == "pulled":
        for entry in switch["entries"] or []:
            reasons = "; ".join(entry["reasons"]) or "no reason kept"
            halt.append(
                _need(f"Kill switch entry {entry['name']}: {reasons}", status, switch["stored_at"])
            )
        if switch["entries"] is None:
            halt.append(_need("Kill switch pulled, and its entries could not be read", status))
    elif switch["state"] == "unread":
        halt.append(_need("Kill switch not read, so execution reads it as pulled", status))
    stop = shown["stop"]
    if stop["state"] == "fired":
        halt.append(_need(f"Loss stop fired: {stop['why']}", stop["command"]))
    elif stop["state"] == "unread":
        halt.append(_need("Loss stop not read, so execution sends no order", status))
    for h in shown["halts"]["open"]:
        what = f"{h['kind']} {h['id']}: {h['reason']}. It holds because {h['holds']}"
        halt.append(_need(what, h["command"], h["at"]))
    run = shown["run"]
    if run is not None and run["ended"].startswith("halted"):
        # `halt explain` and `halt clear` read runs from yesterday on, so an older run copies
        # `status`, which names what the next session's start holds.
        explain = f"ithildin halt explain --account {account}" if run["explained"] else status
        older = (
            ""
            if run["explained"]
            else ", older than yesterday, which no command reads. A halted run stores no clean "
            "stop, so the next session's start holds every strategy, and `ithildin status` "
            "after that start names each hold"
        )
        halt.append(_need(f"Run {run['name']} {run['ended']}{older}", explain))
        for cap in run["caps"]:
            what = (
                f"{cap['component']} reached its restart cap: {cap['count']} restarts under a cap "
                f"of {cap['cap']}, {cap['running']} of {cap['instances']} instances running. Its "
                f"last exit: {cap['last_exit']}"
            )
            if run["explained"]:
                what += ". `ithildin halt clear` refuses until the next session's start has run"
            halt.append(_need(what, explain, cap["at"]))
    halted = _newest_halted(run)
    if halted is not None:
        what = f"The newest decision halted at {_where(halted)}"
        if halted["reason"] is not None:
            what += f": {halted['reason']}"
        warn.append(_need(what, halted["command"], halted["at"]))
    if shown["silent"] is not None:
        warn.append(_need(shown["silent"], status))
    refused = _clears_refuse(shown)
    if refused is not None:
        # `status` only repeats the value, and the warning's own words say what to do, so this
        # copies nothing.
        warn.append(_need(refused))
    if shown["strategies_pin"] in ({"state": "none"}, {"state": "stored", "said": None}):
        what = (
            "The strategies' pin names no choice, so the next session starts nothing. The owner "
            "stores one with `ithildin bundle set`"
        )
        warn.append(_need(what, status))
    for s in shown["strategies"]:
        if s["idle"]:
            what = (
                f"An off switch stands under {s['strategy']}, which nothing the account runs or "
                "holds is named, so it stops nothing. `ithildin status` gives the command that "
                "removes it"
            )
            warn.append(_need(what, status))
        elif s["state"] == "off" and not s["named"]:
            what = f"An off switch stands under {s['strategy']}. {s['runs'][:1].upper()}"
            warn.append(_need(what + s["runs"][1:], status))
        elif s["state"] == "off":
            warn.append(_need(f"Strategy {s['strategy']} is switched off", status))
        elif s["state"] == "unread":
            what = f"Strategy {s['strategy']}'s off switch not read, so execution halts it"
            warn.append(_need(what, status))
    for o in shown["orders"]["items"]:
        if o["working"]:
            what = (
                f"Order {o['client_order_id']}, {o['strategy']} {o['instrument']} {o['qty']}, "
                f"is {o['state']}, so the broker still owes it an answer or a fill"
            )
            warn.append(_need(what, status, o["sent_at"]))
    warn.extend(_need(line) for line in shown["unread"])
    return [{"sev": "halt", **n} for n in halt] + [{"sev": "warn", **n} for n in warn]


def _clears_refuse(shown: Mapping[str, Any]) -> str | None:
    """Why every clear refuses on the pin, or `None` where the pin names a digest or was not read.

    Every clear first checks the pin and refuses one that is missing or names
    no digest, and the host refuses it at the next session's start too. A pin
    that was not read is among the failed reads already. A clear also refuses
    on a supervisor start that names no digest, and names that start itself,
    so the page leaves that to the clear rather than copy which runs it reads.
    """
    pin = shown["pin"]
    if pin["state"] == "none":
        return (
            "No release is pinned, so every clear and the next session's start refuse. "
            "Tell the owner"
        )
    if pin["state"] == "stored" and pin["digest"] is None:
        return (
            "The pin names no release digest, so every clear and the next session's start "
            "refuse. Only a hand write leaves a pin so, so tell the owner"
        )
    return None


def _pin_digest(shown: Mapping[str, Any]) -> str | None:
    """The pin's digest, or `None` where no pin was read, none is stored or it names none."""
    pin = shown["pin"]
    return pin["digest"] if pin["state"] == "stored" else None


def _tiles(shown: Mapping[str, Any]) -> Json:
    """The key figures' counts and states, so the page draws them and works none out."""
    run, stop = shown["run"], shown["stop"]
    halted = run is not None and run["ended"].startswith("halted")
    if stop["state"] == "not fired":
        stop_state = "ok" if stop["known"] else "warn"
    else:
        stop_state = "halt"
    by_state: dict[str, int] = {}
    for order in shown["orders"]["items"]:
        by_state[order["state"]] = by_state.get(order["state"], 0) + 1
    return {
        "halts": len(shown["halts"]["open"]) + (1 if halted else 0),
        "stop": stop_state,
        "working": sum(1 for o in shown["orders"]["items"] if o["working"]),
        "by_state": [[state, n] for state, n in by_state.items()],
        # Unknown where no pin's digest is known, since a drill on the pin cannot be told apart.
        "drills_held": None
        if _pin_digest(shown) is None
        else sum(1 for d in shown["drills"]["items"] if d["held"] and d["on_pin"]),
        # Drills whose newest record held on another release. A gate does not count them,
        # since it counts a drill only on the release it reads, yet each one held when it ran.
        "drills_other": None
        if _pin_digest(shown) is None
        else sum(1 for d in shown["drills"]["items"] if d["held"] and d["on_pin"] is False),
        # What drills_held is out of: the drills with a record of this deployment.
        "drills_total": len(shown["drills"]["items"]),
    }


def _need(what: str, command: str | None = None, at: str | None = None) -> Json:
    return {"what": what, "command": command, "at": at}


def _decision_time(part: str) -> datetime:
    return datetime.strptime(part, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)


def iso(when: datetime) -> str:
    """A time as the page reads it, in UTC to the second, as the store keeps it."""
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
