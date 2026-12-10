"""What `ithildin dashboard` shows of one account, read as data for its page.

#676 holds what the page is for, and docs/what-a-person-runs.md's
`#### The commands that read` says what each panel shows a person. Five rules
follow, which `reads.py`'s rules for `status` carry over to a page.

1. **One way to read each item.** Each item is read through the function
   `status` reads it through, in `reads.py`, such as `_stop_state` for the loss
   stop and `_open_firings` for the halts, so the page and `status` cannot
   disagree about what the store holds. Only how the item is shown differs.
2. **It computes no figure a stage computes.** It shows what a stage stored,
   such as each stage's result and monitoring's status of each decision, and
   never works one out again. The verdict and the counts are the page's own
   reading of what it read.
3. **A failed read hides nothing else.** Each read that fails adds the line
   `status` would print for it to `unread`, and the rest is still read.
4. **Blobs of other packages are read as JSON.** Monitoring's status of a
   decision, its ping record and its page claims live where this package may
   not import them, so their fields are read by name, and
   tests/test_ithildin_dashboard.py writes each with its own type.
5. **The newest run, not today's date.** A run is named by its session date,
   so the page shows the newest run of the last day, labelled with its date,
   and an evening after 00:00 UTC still shows the session that just ended.
"""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping
from datetime import UTC, datetime
from typing import Any

from ithildinruntime.core import (
    DRILLS,
    Account,
    BlobStore,
    CodecError,
    DecisionResult,
    DrillRecord,
    Heartbeat,
    Lease,
    StopState,
    SwitchUnreadable,
    decode,
    loss_stop_key,
    output_key,
    pages_prefix,
    plan_key,
    read_kill_switch,
    release_pin_key,
)
from ithildinruntime.journal import Journal, View
from ithildinruntime.journal.stop import Latched

from .reads import (
    _MONITORING,
    _NOT_RECORDED,
    _SUPERVISOR,
    _decoded,
    _ended,
    _firing_facts,
    _journal,
    _newest_beat,
    _off_switch,
    _open_firings,
    _read_lease,
    _Reader,
    _recent_runs,
    _releases,
    _results_by_stage,
    _stop_firing,
    _stop_state,
    _switch_entries,
    _time,
    _Unread,
)

__all__ = ["OUTSIDE", "account_health", "no_account"]

# Where a drill's records live in an environment's bucket, as `core.drill_record_key` builds them.
_DRILLS = "drills/"
# Monitoring's own stage, and the name of its status of each decision, as monitoring/stage.py
# stores them. tests/test_ithildin_dashboard.py writes one with `monitoring.stage`'s names.
_MONITORING_STAGE, _STATUS = "monitoring", "status"
# What is stored outside the account's bucket, where the dashboard's session cannot read.
OUTSIDE = (
    "the session-ready check and the promotion job's check, which are CloudWatch alarms",
    "the dead-man check, whose state healthchecks.io holds",
    "the budget alarm and the month's spend, which AWS Budgets holds",
    "every alarm but monitoring's own, and the forwarder's refusals and count of pages, which "
    "the forwarder keeps on the host",
    "the clock's offset and the request budget, which the processes hold in memory",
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
        "read_at": _iso(now),
        "switch": _switch(read, account),
        "strategies": _strategies(read, account),
        "stop": _stop(read, account, view),
        "lease": _lease(read, account),
        "halts": _halts(read, account, view),
        "pin": _pin(read),
        "run": run,
        "beats": _beats(read, account, now),
        "orders": _orders(view, account, run),
        "pages": _pages(read, account, run),
        "drills": _drills(read, account),
        "not_stored": _NOT_RECORDED,
        "outside": list(OUTSIDE),
    }
    if results is not None:
        results.update({k: v for k, v in read._results.items() if v is not None})
    shown["journal"] = None if view is None else view.through.seq
    shown["unread"] = unread
    shown["code"] = read.code
    shown["verdict"] = _verdict(shown)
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
        "stored_at": _iso(pulled.stored_at),
        "entries": None
        if entries is None
        else [
            {"name": name, "reasons": [p.reason or "no reason kept" for p in entry.pulls]}
            for name, entry in sorted(entries.items())
        ],
    }


def _strategies(read: _Reader, account: Account) -> list[Json]:
    shown = []
    for strategy in account.strategies:
        found = _off_switch(read, account, strategy)
        state = "unread" if isinstance(found, _Unread) else "on" if found is None else "off"
        shown.append({"strategy": strategy, "state": state})
    return shown


def _stop(read: _Reader, account: Account, view: View | None) -> Json:
    latch = view.stop if view is not None else Latched()
    state = _stop_state(read, account, latch)
    if state is None:
        return {"state": "unread"}
    if state is StopState.ABSENT:
        return {"state": "not fired", "known": view is not None}
    fired, what = _stop_firing(view, latch, loss_stop_key(account.name))
    return {
        "state": "fired",
        "why": what,
        "command": f"ithildin stop clear --account {account.name} --fired {fired} --reason <why>",
    }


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
        "expires": None if lease.expires is None else _iso(lease.expires),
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
                "kind": "unmatched entry" if firing.key is None else _kind(firing.key, account),
                "reason": reason,
                "at": None if at is None else _iso(at),
                "holds": firing.why,
                "command": f"ithildin halt explain --account {account.name} {firing.firing}"
                if firing.firing is not None
                else None,
            }
        )
    return {"open": shown, "missed": missed, "counted_clears": view is not None}


def _kind(key: str, account: Account) -> str:
    return "account halt" if key.startswith(f"accounts/{account.name}/halts/") else "strategy halt"


def _pin(read: _Reader) -> str | None:
    pin = read.object(release_pin_key(), "pin")
    digest = pin.get("digest") if isinstance(pin, dict) else None
    return digest if isinstance(digest, str) else None


def _newest_run(read: _Reader, account: Account, now: datetime) -> Json | None:
    """The newest run of the last day: how it ended, its plan, and each decision by stage."""
    runs = _recent_runs(read, account, now)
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
                    "command": f"ithildin halt explain --account {account.name} "
                    f"{account.deployment}/{run}/{decision}/{stage}",
                }
            cells.setdefault(decision, {})[stage] = cell
    return {
        "name": run,
        "ended": _ended(read, account, run, keys, now),
        "releases": _releases(read, account, run, keys),
        "plan": plan_key(account.deployment, run) in keys,
        "stages": sorted(results),
        "decisions": [
            {
                "at": _iso(_decision_time(d)),
                "cells": cells.get(d, {}),
                "status": _status(read, account, run, d, keys),
            }
            for d in decisions
        ],
    }


def _status(read: _Reader, account: Account, run: str, decision: str, keys: list[str]) -> Json:
    """Monitoring's status of a decision, as it stored it, or why it is not shown."""
    key = output_key(account.deployment, run, _decision_time(decision), _MONITORING_STAGE, _STATUS)
    if key not in keys:
        return {"state": "none"}
    body = read.object(key, f"run {run}'s monitoring status of {decision}")
    entries = body.get("body", {}).get("entries") if isinstance(body, dict) else None
    if not isinstance(entries, list) or not entries or not isinstance(entries[0], dict):
        return {"state": "unread"}
    entry = entries[0]
    return {
        "state": "ok" if entry.get("succeeded") is True else "halt",
        "halted": [str(h) for h in entry.get("halted") or []],
    }


def _beats(read: _Reader, account: Account, now: datetime) -> Json:
    shown: Json = {"supervisor": None, "ping": None}
    key = _newest_beat(read, account, _SUPERVISOR, now, "supervisor's last heartbeat")
    if isinstance(key, str):
        data = read.get(key, "supervisor's last heartbeat")
        if isinstance(data, bytes):
            try:
                shown["supervisor"] = {"at": _iso(decode(data, Heartbeat).at)}
            except CodecError as error:
                read.failed("supervisor's last heartbeat", error)
    key = _newest_beat(read, account, _MONITORING, now, "newest ping record")
    if isinstance(key, str):
        body = read.object(key, "newest ping record")
        if isinstance(body, dict):
            at = _time(body.get("at"))
            shown["ping"] = {
                "at": None if at is None else _iso(at),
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
        decided = view.decisions.get(record.decision)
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
                "filled": str(record.filled),
                "sent_at": None if record.sent_at is None else _iso(record.sent_at),
                "decision_at": _iso(decided.decision_at),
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
                "claimed_at": None if claimed is None else _iso(claimed),
                "reason": str(body.get("reason", "")),
                "section": str(body.get("section", "")),
                "sent": f"{prefix}{page}/sent.json" in keys,
            }
        )
    return {"known": True, "items": items}


def _drills(read: _Reader, account: Account) -> Json:
    """Each drill's newest record of this account's deployment.

    One bucket can hold several deployments' records, so a drill's records are
    read newest first until one names this deployment.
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
                "at": _iso(record.at),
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
            record = decode(data, DrillRecord)
        except CodecError as error:
            read.failed(f"drill {drill}'s record {key}", error)
            return None
        if record.deployment == account.deployment:
            return record
    return None


def _verdict(shown: Mapping[str, Any]) -> Json:
    """The page's one-line reading of what stops trading, worst first, from what it read."""
    run = shown["run"]
    halted_run = run is not None and run["ended"].startswith("halted")
    if shown["switch"]["state"] == "pulled":
        return {"state": "halt", "words": "Kill switch pulled"}
    if shown["stop"]["state"] == "fired":
        return {"state": "halt", "words": "Loss stop fired"}
    if shown["halts"]["open"] or halted_run:
        return {"state": "halt", "words": "Halted"}
    if any(s["state"] == "off" for s in shown["strategies"]):
        return {"state": "warn", "words": "A strategy is switched off"}
    if shown["unread"]:
        return {"state": "warn", "words": "Some reads failed"}
    if run is None:
        return {"state": "warn", "words": "No run since yesterday"}
    return {"state": "ok", "words": "Trading" if run["ended"] == "open" else "Session ended"}


def _decision_time(part: str) -> datetime:
    return datetime.strptime(part, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)


def _iso(when: datetime) -> str:
    """A time as the page reads it, in UTC to the second, as the store keeps it."""
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
