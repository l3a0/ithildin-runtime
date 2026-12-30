"""One key builder for each row of the key table, and the functions that write a key's parts.

docs/architecture/08-crosscutting-concepts.md's `#### Where each blob is
stored` holds the table and `#### What each part of a key stands for` the
parts. No module puts a key together from strings. Every key that carries a
journal sequence number, or a simulated account's call number, pads it to
twelve digits, so a listing sorts entries in order. Rows whose key another issue
holds, such as the order list that maps an order in doubt, have no builder here
yet.
"""

from __future__ import annotations

import re
import shlex
from datetime import UTC, date, datetime, timedelta

from .halt import Halt
from .names import (
    RECOVER_STAGE,
    SEND_STAGE,
    START_STAGE,
    SUITE_STAGE,
    SWITCH_STAGE,
    SYNC_STAGE,
    VALUATION_OUTPUT,
    is_name,
    is_registration_name,
    is_sha256,
)
from .records import Mode

__all__ = [
    "account_halt_key",
    "account_halts_prefix",
    "halt_firing_of",
    "is_halt_firing",
    "account_lease_key",
    "attempt_key",
    "blocked_record_key",
    "bundle_key",
    "bundle_pin_key",
    "book_snapshot_key",
    "broker_read_key",
    "drill_faults_key",
    "drill_move_key",
    "caps_key",
    "checkpoint_key",
    "capture_claim_key",
    "claim_key",
    "comparison_key",
    "decision_part",
    "deploy_record_key",
    "drill_record_key",
    "drill_records_prefix",
    "execution_instance_prefix",
    "execution_start_key",
    "explain_command",
    "flag_claim_key",
    "flag_sent_key",
    "flags_prefix",
    "heartbeat_key",
    "heartbeats_prefix",
    "journal_entry_key",
    "journal_prefix",
    "journal_page_claim_key",
    "kill_switch_key",
    "load_claim_key",
    "load_prefix",
    "clock_key",
    "lookup_key",
    "load_sent_key",
    "loss_stop_key",
    "off_switch_key",
    "order_id",
    "output_key",
    "override_key",
    "overrides_prefix",
    "page_claim_key",
    "page_sent_key",
    "pages_prefix",
    "pin_change_key",
    "pin_changes_prefix",
    "ping_entry_key",
    "plan_key",
    "lone_leg_key",
    "lone_leg_prefix",
    "match_key",
    "match_keys",
    "match_prefix",
    "plan_lease_key",
    "promotion_pause_key",
    "promotion_record_key",
    "read_heartbeat_time",
    "read_order_id",
    "read_result_key",
    "release_differs_key",
    "release_differs_prefix",
    "release_key",
    "release_replay_prefix",
    "release_replays_prefix",
    "replay_settled_key",
    "replays_settled_prefix",
    "session_replayed_key",
    "session_unread_key",
    "release_pin_key",
    "strategies_prefix",
    "suite_clock_key",
    "suite_lookup_key",
    "suite_record_key",
    "restart_key",
    "result_key",
    "sample_ended_key",
    "sample_opened_key",
    "samples_prefix",
    "run_cap_key",
    "run_caps_prefix",
    "run_halt_firing",
    "run_halt_key",
    "unhalt_key",
    "unhalts_prefix",
    "run_part",
    "run_stop_key",
    "sim_account_key",
    "starts_prefix",
    "strategy_halt_key",
    "strategy_halts_prefix",
    "supervisor_start_key",
    "start_lookup_key",
    "switch_capture_key",
    "sync_capture_key",
    "takeover_key",
    "timestamp_part",
    "utc_time_part",
    "valuation_key",
    "wait_halt_key",
    "WAIT_HALT_ID",
]

# A part that sits beside another inside one segment, joined by `-`, holds no
# `-` of its own, so two different parts cannot write the same key.
_WORD = re.compile(r"[A-Za-z0-9][A-Za-z0-9._]*")
# An output's name holds no `.`, so it cannot spell an attempt key, and these
# names belong to the key table's own rows.
_OUTPUT = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
_RESERVED = re.compile(r"result|claim|broker-read-[0-9]+|lookup-[0-9]+|clock-ith-.+-[0-9]+")
_DIGEST = re.compile(r"[A-Za-z0-9][A-Za-z0-9:._-]*")
_ORDER_ID = re.compile(r"ith-(.+)-([0-9]{8}T[0-9]{6}Z)-([0-9]{2})")
# Alpaca's create order page says a client order id has at most this many characters
# (https://docs.alpaca.markets/reference/postorder, read 2026-11-25).
_ORDER_ID_LIMIT = 128
_ORDER_PLACES = 99
_RUN = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(_[0-9]{4}-[0-9]{2}-[0-9]{2})?")


def _name(value: str, what: str) -> str:
    if not is_name(value):
        raise ValueError(f"{what} {value!r} cannot be part of a key")
    return value


def _word(value: str, what: str) -> str:
    if not isinstance(value, str) or not _WORD.fullmatch(value) or ".." in value:
        raise ValueError(f"{what} {value!r} cannot be part of a key")
    return value


def _output(value: str) -> str:
    if not isinstance(value, str) or not _OUTPUT.fullmatch(value) or _RESERVED.fullmatch(value):
        raise ValueError(f"output name {value!r} cannot be part of a key")
    return value


def _stage(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"stage {value!r} cannot be part of a key")
    for part in value.split("/"):
        _name(part, "stage")
    return value


def _sha256(value: str) -> str:
    if not is_sha256(value):
        raise ValueError(f"{value!r} is not a lowercase hex SHA-256")
    return value


def _digest(value: str) -> str:
    if not isinstance(value, str) or not _DIGEST.fullmatch(value):
        raise ValueError(f"digest {value!r} cannot be part of a key")
    return value


def _run(value: str) -> str:
    if not isinstance(value, str) or not _RUN.fullmatch(value):
        raise ValueError(f"run {value!r} is not one that run_part writes")
    return value


def _padded(value: int, digits: int, what: str) -> str:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < 10**digits:
        raise ValueError(f"{what} {value!r} does not fit in {digits} digits")
    return f"{value:0{digits}d}"


def _count(value: int, what: str, first: int = 1) -> str:
    if isinstance(value, bool) or not isinstance(value, int) or value < first:
        raise ValueError(f"{what} {value!r} is not a count from {first}")
    return str(value)


def _utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError(f"{value!r} is not a UTC time")
    if value.utcoffset() != timedelta(0):
        raise ValueError(f"{value!r} is not a UTC time")
    return value


def run_part(mode: Mode, first: date, last: date) -> str:
    """The run: the session date, or a backtest's first and last session dates."""
    if mode is Mode.BACKTEST:
        if last < first:
            raise ValueError(f"a backtest's span ends {last} before it starts {first}")
        return f"{first.isoformat()}_{last.isoformat()}"
    if first != last:
        raise ValueError(f"a {mode.value} run is one session, not {first} to {last}")
    return first.isoformat()


def decision_part(at: datetime) -> str:
    """A decision's UTC time, as `20261102T204000Z`."""
    _utc(at)
    if at.microsecond:
        raise ValueError(f"a decision time {at.isoformat()} carries a fraction of a second")
    return at.strftime("%Y%m%dT%H%M%SZ")


def order_id(strategy: str, decision_at: datetime, place: int) -> str:
    """The platform's stamp: an order's strategy, its decision and its place in the plan.

    docs/design.md's `### Orders the platform did not send` says what it is
    for.
    """
    if not is_name(strategy):
        raise Halt(f"strategy {strategy!r} cannot be part of an order id")
    if type(place) is not int or not 1 <= place <= _ORDER_PLACES:
        raise Halt(f"an order's place is {place!r}, not a whole number from 1 to {_ORDER_PLACES}")
    try:
        decision = decision_part(decision_at)
    except ValueError as error:
        raise Halt(f"an order id names no decision: {error}") from None
    made = f"ith-{strategy}-{decision}-{place:02d}"
    if len(made) > _ORDER_ID_LIMIT:
        raise Halt(f"the order id {made} has {len(made)} characters, past {_ORDER_ID_LIMIT}")
    return made


def read_order_id(value: str) -> tuple[str, datetime, int]:
    """The strategy, the decision time and the place a stamp names.

    It is read from the right, since a strategy's name may hold `-`, and
    written again to show it is a stamp `order_id` could have written.
    """
    found = _ORDER_ID.fullmatch(value) if isinstance(value, str) else None
    if found is not None:
        strategy, decision, place = found.groups()
        try:
            at = datetime.strptime(decision, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
            if order_id(strategy, at, int(place)) == value:
                return strategy, at, int(place)
        except (ValueError, Halt):
            pass
    raise Halt(f"{value!r} is not an order id the platform writes")


def timestamp_part(at: datetime) -> str:
    """A halt firing's UTC second, as `20261105T204100Z`."""
    return _utc(at).strftime("%Y%m%dT%H%M%SZ")


# A UTC time to the microsecond in a key, which `utc_time_part` writes and
# `read_heartbeat_time` reads.
_UTC_TIME = "%Y%m%dT%H%M%S.%fZ"


def utc_time_part(at: datetime) -> str:
    """A UTC time to the microsecond, as `20261102T204001.123456Z`."""
    return _utc(at).strftime(_UTC_TIME)


def _run_prefix(deployment: str, run: str) -> str:
    return f"runs/{_name(deployment, 'deployment')}/{_run(run)}"


def _stage_prefix(deployment: str, run: str, decision_at: datetime, stage: str) -> str:
    return f"{_run_prefix(deployment, run)}/{decision_part(decision_at)}/{_stage(stage)}"


def plan_key(deployment: str, run: str) -> str:
    return f"{_run_prefix(deployment, run)}/plan.json"


def match_prefix(deployment: str, run: str) -> str:
    """The folder of a run's outcome match records, which a reader lists for the newest."""
    return f"{_run_prefix(deployment, run)}/match/"


def match_key(deployment: str, run: str, at: datetime) -> str:
    """The supervisor's record of one run of the outcome match, finished at `at`."""
    return f"{match_prefix(deployment, run)}{utc_time_part(at)}.json"


# The name `match_key`, `lone_leg_key` and `drill_record_key` give a record under its folder.
_MATCH_NAME = re.compile(r"[0-9]{8}T[0-9]{6}\.[0-9]{6}Z\.json")


def match_keys(keys: list[str], prefix: str) -> list[str]:
    """The keys under `prefix` that `match_key`, `lone_leg_key` or `drill_record_key` builds,
    in order.

    Another role's grant on a stage's folder can reach a deeper key under
    `match/`, since a wildcard in a resource crosses `/`, so a reader takes only
    a name of the record's own form directly under the folder.
    """
    return [key for key in keys if _MATCH_NAME.fullmatch(key.removeprefix(prefix))]


def comparison_key(deployment: str, run: str) -> str:
    return f"{_run_prefix(deployment, run)}/comparison.json"


def run_halt_key(deployment: str, run: str) -> str:
    return f"{_run_prefix(deployment, run)}/halt.json"


def run_caps_prefix(deployment: str, run: str) -> str:
    """The folder of a run's restart cap records, which the host writes and a reader lists."""
    return f"{_run_prefix(deployment, run)}/caps/"


def run_cap_key(deployment: str, run: str, component: str) -> str:
    """One component's restart cap record in a run, which host/ithildin_host.py writes once."""
    return f"{run_caps_prefix(deployment, run)}{_word(component, 'component')}.json"


def drill_faults_key(deployment: str, run: str) -> str:
    """The faults a drill hands shadow's simulated broker for one run, which the owner writes."""
    return f"{_run_prefix(deployment, run)}/drills/faults.json"


def drill_move_key(deployment: str, run: str) -> str:
    """The move flag a drill plants in one decision of shadow's run, which the owner writes."""
    return f"{_run_prefix(deployment, run)}/drills/move.json"


def run_stop_key(deployment: str, run: str) -> str:
    return f"{_run_prefix(deployment, run)}/stop.json"


def unhalts_prefix(deployment: str, run: str) -> str:
    """The folder of the records of each time a person lifted a run's halt."""
    return f"{_run_prefix(deployment, run)}/unhalts/"


def unhalt_key(deployment: str, run: str, at: datetime, done: bool = False) -> str:
    """One lifting of a run's halt, by when it began, and with `done` the record that it ended."""
    return f"{unhalts_prefix(deployment, run)}{utc_time_part(at)}{'.done' if done else ''}.json"


def starts_prefix(deployment: str, run: str) -> str:
    """The folder of a run's supervisor start records, of every boot, which a reader lists."""
    return f"{_run_prefix(deployment, run)}/starts/"


def supervisor_start_key(deployment: str, run: str, boot: str, count: int) -> str:
    prefix = starts_prefix(deployment, run)
    return f"{prefix}{_name(boot, 'boot')}/{_padded(count, 6, 'count')}.json"


def execution_instance_prefix(deployment: str, run: str, instance: str) -> str:
    """The folder of one execution instance's records in a run, named by its container."""
    return f"{_run_prefix(deployment, run)}/execution/instances/{_name(instance, 'instance')}/"


def lone_leg_prefix(deployment: str, run: str) -> str:
    """The folder of a run's records of the timed lone-leg check, which a reader lists for the
    newest. It sits under `execution/`, where execution's role may already create."""
    return f"{_run_prefix(deployment, run)}/execution/lone-legs/"


def lone_leg_key(deployment: str, run: str, at: datetime) -> str:
    """Execution's record of one run of the timed lone-leg check, begun at `at`."""
    return f"{lone_leg_prefix(deployment, run)}{utc_time_part(at)}.json"


def execution_start_key(deployment: str, run: str, instance: str, at: datetime) -> str:
    """One start of an execution instance in a run, named by the time its unit started it."""
    return f"{execution_instance_prefix(deployment, run, instance)}starts/{utc_time_part(at)}.json"


def result_key(deployment: str, run: str, decision_at: datetime, stage: str) -> str:
    return f"{_stage_prefix(deployment, run, decision_at, stage)}/result.json"


# A result key as `result_key` builds it, which `read_result_key` reads back.
_RESULT_KEY = re.compile(
    r"runs/[^/]+/[^/]+/(?P<decision>[0-9]{8}T[0-9]{6}Z)/(?P<stage>.+)/result\.json"
)


def read_result_key(key: str) -> tuple[str, str] | None:
    """The decision part and the stage a result key names, or `None` for any other key.

    It reads the key's form only. A caller checks the decision and the stage
    against the plan and the table it holds.
    """
    found = _RESULT_KEY.fullmatch(key)
    return None if found is None else (found["decision"], found["stage"])


def output_key(deployment: str, run: str, decision_at: datetime, stage: str, name: str) -> str:
    stem = _output(name)
    return f"{_stage_prefix(deployment, run, decision_at, stage)}/{stem}.json"


def valuation_key(deployment: str, run: str, decision_at: datetime) -> str:
    return output_key(deployment, run, decision_at, RECOVER_STAGE, VALUATION_OUTPUT)


def broker_read_key(deployment: str, run: str, decision_at: datetime, attempt: int) -> str:
    n = _count(attempt, "attempt")
    return f"{_stage_prefix(deployment, run, decision_at, SEND_STAGE)}/broker-read-{n}.json"


def switch_capture_key(
    deployment: str,
    run: str,
    decision_at: datetime,
    pull: str,
    passed_at: datetime,
    name: str,
    attempt: int,
) -> str:
    """A kill switch pass's stored read, under the decision its broker is built for.

    `pull` names the pull, as `core.switch.pull_part` builds it, and `passed_at`
    is the pass's own time, so each pass of each pull stores under keys of its
    own and none runs out of numbers. `name` is `orders` for the broker's open
    orders or `lookup` for a lookup of one order.
    """
    if name not in ("orders", "lookup"):
        raise ValueError(f"a kill switch pass stores no {name!r}")
    n = _count(attempt, "attempt")
    prefix = _stage_prefix(deployment, run, decision_at, SWITCH_STAGE)
    return f"{prefix}/{_name(pull, 'pull')}/{utc_time_part(passed_at)}-{name}-{n}.json"


def sync_capture_key(
    deployment: str,
    run: str,
    decision_at: datetime,
    passed_at: datetime,
    name: str,
    attempt: int,
) -> str:
    """A sync thread pass's stored read, under the newest decision whose time has passed.

    `passed_at` is the pass's own time, so each pass stores under keys of its
    own and none runs out of numbers, and the file name begins with it, as a
    kill switch pass's does. So the replay, which takes only a file named
    `lookup-<n>.json` as a decision's lookup, counts none of the pass's.
    `name` is `account` for the five reads of the broker or `lookup` for a
    lookup of one order.
    """
    if name not in ("account", "lookup"):
        raise ValueError(f"a sync pass stores no {name!r}")
    n = _count(attempt, "attempt")
    prefix = _stage_prefix(deployment, run, decision_at, SYNC_STAGE)
    return f"{prefix}/{utc_time_part(passed_at)}-{name}-{n}.json"


def lookup_key(deployment: str, run: str, decision_at: datetime, stage: str, attempt: int) -> str:
    """A stored answer about one order, of a list read to find it or of a lookup by its id."""
    n = _count(attempt, "attempt")
    return f"{_stage_prefix(deployment, run, decision_at, stage)}/lookup-{n}.json"


def clock_key(
    deployment: str, run: str, decision_at: datetime, stage: str, order: str, attempt: int
) -> str:
    """A read of the broker's clock made right before the order `order` was sent.

    Each order's read sits under a key of its own, so a replay finds each one.
    """
    if not isinstance(order, str) or not _ORDER_ID.fullmatch(order) or not is_name(order):
        raise ValueError(f"order {order!r} cannot be part of a key")
    n = _count(attempt, "attempt")
    return f"{_stage_prefix(deployment, run, decision_at, stage)}/clock-{order}-{n}.json"


def start_lookup_key(
    deployment: str, run: str, decision_at: datetime, started_at: datetime, attempt: int
) -> str:
    """A lookup execution's start makes, under the decision its broker is built for.

    `started_at` is the start's own time, so two instances that start together
    store under keys of their own, unless their clocks read the same
    microsecond, and neither finds the other's answer at the key it read as
    free. #557 covers that last case.
    """
    n = _count(attempt, "attempt")
    prefix = _stage_prefix(deployment, run, decision_at, START_STAGE)
    return f"{prefix}/{utc_time_part(started_at)}-lookup-{n}.json"


def suite_record_key(deployment: str, run: str, started_at: datetime, count: int, step: str) -> str:
    """One step's record of a contract-suite run, numbered in the order the run took its steps.

    It sits under the session's run, in a folder of the run's own start, where
    execution's role may already create blobs.
    """
    n = _padded(count, 2, "a suite run's step")
    return f"{_stage_prefix(deployment, run, started_at, SUITE_STAGE)}/{n}-{_output(step)}.json"


def suite_lookup_key(deployment: str, run: str, started_at: datetime, attempt: int) -> str:
    """A broker's answer about one order of a contract-suite run, kept as it came."""
    return lookup_key(deployment, run, started_at, SUITE_STAGE, attempt)


def suite_clock_key(
    deployment: str, run: str, started_at: datetime, order: str, attempt: int
) -> str:
    """A read of the broker's clock made right before a contract-suite run's order was sent.

    The suite counts `attempt` across the whole run rather than per order, so
    each read has a key of its own either way.
    """
    return clock_key(deployment, run, started_at, SUITE_STAGE, order, attempt)


def attempt_key(
    deployment: str, run: str, decision_at: datetime, stage: str, name: str, attempt: int
) -> str:
    """A capturing stage's later capture that differs from its first, counting from 2."""
    stem = _output(name)
    n = _count(attempt, "attempt", first=2)
    return f"{_stage_prefix(deployment, run, decision_at, stage)}/{stem}.attempt-{n}.json"


def takeover_key(deployment: str, run: str, at: datetime, attempt: int = 1) -> str:
    """A takeover's broker order list, and a later one at the same time where that is taken."""
    later = "" if attempt == 1 else f".attempt-{_count(attempt, 'attempt', 2)}"
    return f"{_run_prefix(deployment, run)}/execution/takeovers/{utc_time_part(at)}{later}.json"


def claim_key(deployment: str, run: str, decision_at: datetime) -> str:
    return capture_claim_key(deployment, run, decision_at, SEND_STAGE)


def wait_halt_key(deployment: str, run: str, decision_at: datetime) -> str:
    """The halt an execution instance stores while it waits on another's claim on a send.

    It sits beside the send stage's result, and holds a decision result whose
    halt names each blob the waiting process holds that S3 has not stored, such
    as a fired loss stop's. The supervisor's stop waits for each of them.
    """
    return f"{_stage_prefix(deployment, run, decision_at, SEND_STAGE)}/wait-halt.json"


# The stage part of the id `ithildin halt explain` reads a waiting instance's halt by, as
# `<deployment>/<run>/<decision>/execution/send/wait-halt`. It ends in no `result.json`, so
# it names the halt at `wait_halt_key` rather than a stage's result.
WAIT_HALT_ID = f"{SEND_STAGE}/wait-halt"


def explain_command(account: str, deployment: str, run: str, decision: str, stage: str) -> str:
    """The command that shows the halt a stage's result, or `WAIT_HALT_ID`, holds.

    `decision` is a decision's part, as `decision_part` writes it. The stage
    comes from a key any writer of the bucket names, so the id is quoted for a
    shell, and a person who pastes the line runs no other command. A name a key
    may hold needs no quoting, so the usual line is unchanged.
    """
    named = shlex.quote(f"{deployment}/{run}/{decision}/{stage}")
    return f"ithildin halt explain --account {account} {named}"


def capture_claim_key(
    deployment: str, run: str, decision_at: datetime, stage: str, attempt: int = 1
) -> str:
    """A stage's claim on a decision, so one call alone works it, and a later claim after one."""
    later = "" if attempt == 1 else f".attempt-{_count(attempt, 'attempt', 2)}"
    return f"{_stage_prefix(deployment, run, decision_at, stage)}/claim{later}.json"


def journal_entry_key(account: str, seq: int) -> str:
    return f"journal/{_name(account, 'account')}/{_padded(seq, 12, 'seq')}.json"


def journal_prefix(account: str) -> str:
    """The folder an account's journal entries sit directly in, for a reader that writes none."""
    return f"journal/{_name(account, 'account')}/"


def checkpoint_key(account: str, seq: int) -> str:
    return f"journal/{_name(account, 'account')}/checkpoints/{_padded(seq, 12, 'seq')}.json"


def book_snapshot_key(account: str, seq: int) -> str:
    return f"accounts/{_name(account, 'account')}/books/{_padded(seq, 12, 'seq')}.json"


def sim_account_key(account: str, call: int) -> str:
    return f"sim/{_name(account, 'account')}/{_padded(call, 12, 'call')}.json"


def plan_lease_key(deployment: str, run: str) -> str:
    return f"leases/plans/{_name(deployment, 'deployment')}/{_run(run)}.json"


def account_lease_key(account: str) -> str:
    return f"leases/accounts/{_name(account, 'account')}.json"


def kill_switch_key(account: str) -> str:
    return f"accounts/{_name(account, 'account')}/switch.json"


def loss_stop_key(account: str) -> str:
    return f"accounts/{_name(account, 'account')}/stop.json"


def _halt_name(component: str, cause: str, at: datetime, count: int) -> str:
    return (
        f"{_word(component, 'component')}-{_word(cause, 'cause')}-"
        f"{timestamp_part(at)}-{_count(count, 'count')}.json"
    )


# A halt blob's name as `_halt_name` builds it, without `.json`: the component, the cause,
# the firing's UTC second and its count.
_HALT_NAME = re.compile(
    rf"(?:{_WORD.pattern})-(?:{_WORD.pattern})-[0-9]{{8}}T[0-9]{{6}}Z-[1-9][0-9]*"
)


def _is_halt_name(value: str) -> bool:
    return _HALT_NAME.fullmatch(value) is not None and ".." not in value


def is_halt_firing(value: object) -> bool:
    """Whether `value` is a stored halt's firing id: `<name>`, or `<strategy>/<name>`.

    An account halt's id is its name. A strategy halt's id names its strategy
    too, because the same name can stand in several strategies' folders.
    """
    if not isinstance(value, str):
        return False
    strategy, slash, name = value.rpartition("/")
    return _is_halt_name(name) and (not slash or is_name(strategy))


def halt_firing_of(key: str, account: str) -> str | None:
    """The firing id of the halt stored at `key` on `account`, or `None` where it is no halt.

    It reads the two folders `account_halts_prefix` and `strategy_halts_prefix`
    build. A blob in either whose name `_halt_name` did not build gives `None`.
    """
    base = f"accounts/{_name(account, 'account')}/"
    if not key.startswith(base) or not key.endswith(".json"):
        return None
    rest = key[len(base) : -len(".json")]
    if rest.startswith("halts/"):
        name = rest.removeprefix("halts/")
        return name if _is_halt_name(name) else None
    strategy, slash, name = rest.removeprefix("strategies/").partition("/halts/")
    if not rest.startswith("strategies/") or not slash or not is_name(strategy):
        return None
    return f"{strategy}/{name}" if _is_halt_name(name) else None


def account_halts_prefix(account: str) -> str:
    """The folder that holds an account's halts, which a reader lists."""
    return f"accounts/{_name(account, 'account')}/halts/"


def run_halt_firing(halted_at: datetime) -> str:
    """The firing id a `clear` gives a run's halt, which `ithildin run unhalt` journals.

    No halt is stored under it. A strategy's halt that stands in for a run's
    carries its strategy too, so a clear by this name releases none.
    """
    return _halt_name("supervisor", "run_halt", halted_at, 1).removesuffix(".json")


def account_halt_key(account: str, component: str, cause: str, at: datetime, count: int) -> str:
    return f"{account_halts_prefix(account)}{_halt_name(component, cause, at, count)}"


def strategies_prefix(account: str) -> str:
    """The folder every strategy's folder on an account sits in, which a reader lists."""
    return f"accounts/{_name(account, 'account')}/strategies/"


def off_switch_key(account: str, strategy: str) -> str:
    return f"accounts/{_name(account, 'account')}/strategies/{_name(strategy, 'strategy')}/off.json"


def strategy_halts_prefix(account: str, strategy: str) -> str:
    """The folder that holds a strategy's halts on an account, which a reader lists."""
    return f"accounts/{_name(account, 'account')}/strategies/{_name(strategy, 'strategy')}/halts/"


def strategy_halt_key(
    account: str, strategy: str, component: str, cause: str, at: datetime, count: int
) -> str:
    prefix = strategy_halts_prefix(account, strategy)
    return f"{prefix}{_halt_name(component, cause, at, count)}"


def caps_key(account: str) -> str:
    return f"accounts/{_name(account, 'account')}/caps.json"


def overrides_prefix(account: str) -> str:
    """The folder of an account's overrides, which `override_key` writes into."""
    return f"accounts/{_name(account, 'account')}/overrides/"


def override_key(account: str, sha256: str) -> str:
    return f"{overrides_prefix(account)}{_sha256(sha256)}.json"


def samples_prefix(account: str) -> str:
    """The folder of an account's registered samples, one folder each, which a reader lists."""
    return f"accounts/{_name(account, 'account')}/samples/"


def _sample_name(registration: str) -> str:
    if not is_registration_name(registration):
        raise ValueError(f"registration {registration!r} cannot be part of a key")
    return registration


def _sample_prefix(account: str, registration: str) -> str:
    return f"{samples_prefix(account)}{_sample_name(registration)}/"


def sample_opened_key(account: str, registration: str) -> str:
    return f"{_sample_prefix(account, registration)}opened.json"


def sample_ended_key(account: str, registration: str) -> str:
    return f"{_sample_prefix(account, registration)}ended.json"


def release_key(account: str, sha256: str) -> str:
    return f"accounts/{_name(account, 'account')}/releases/{_sha256(sha256)}.json"


def load_prefix() -> str:
    """Where a load page's claims live, which outlive every run and release."""
    return "load/"


def load_claim_key(parameter: str, level: str) -> str:
    return f"{load_prefix()}{_word(parameter, 'parameter')}-{_word(level, 'level')}/claim.json"


def load_sent_key(parameter: str, level: str) -> str:
    return f"{load_prefix()}{_word(parameter, 'parameter')}-{_word(level, 'level')}/sent.json"


def pages_prefix(deployment: str, run: str) -> str:
    """Where monitoring's claims on its pages of one run live, outside every decision's stage."""
    return f"{_run_prefix(deployment, run)}/monitoring/pages/"


def page_claim_key(deployment: str, run: str, page: str) -> str:
    return f"{pages_prefix(deployment, run)}{_name(page, 'page')}/claim.json"


def release_replays_prefix(deployment: str, run: str, registration: str) -> str:
    """The folder of a sample's replays, under the run of its first session."""
    return f"{_run_prefix(deployment, run)}/monitoring/replays/{_sample_name(registration)}/"


def release_replay_prefix(deployment: str, run: str, registration: str, release: str) -> str:
    """Every session's result of one release's replay of a sample."""
    return f"{release_replays_prefix(deployment, run, registration)}{_digest(release)}/"


def session_replayed_key(
    deployment: str, run: str, registration: str, release: str, session: date
) -> str:
    prefix = release_replay_prefix(deployment, run, registration, release)
    return f"{prefix}{session.isoformat()}.json"


def session_unread_key(
    deployment: str, run: str, registration: str, release: str, session: date, night: date
) -> str:
    """A session's result that `night` could not read, so the next night runs it again."""
    prefix = release_replay_prefix(deployment, run, registration, release)
    return f"{prefix}unread/{night.isoformat()}/{session.isoformat()}.json"


def release_differs_prefix(deployment: str, run: str, registration: str) -> str:
    return f"{release_replays_prefix(deployment, run, registration)}differs/"


def release_differs_key(deployment: str, run: str, registration: str, release: str) -> str:
    return f"{release_differs_prefix(deployment, run, registration)}{_digest(release)}.json"


def replays_settled_prefix(deployment: str, run: str, registration: str) -> str:
    """The folder that says which release settled a sample, by the last session it covers."""
    return f"{release_replays_prefix(deployment, run, registration)}settled/"


def replay_settled_key(
    deployment: str, run: str, registration: str, through: date, release: str
) -> str:
    prefix = replays_settled_prefix(deployment, run, registration)
    return f"{prefix}{through.isoformat()}/{_digest(release)}.json"


def ping_entry_key(deployment: str, run: str, at: datetime) -> str:
    """Monitoring's record of the plan's ping-only entry at `at`, which the run's stop waits for."""
    return f"{_run_prefix(deployment, run)}/monitoring/pings/{decision_part(at)}.json"


def page_sent_key(deployment: str, run: str, page: str) -> str:
    return f"{pages_prefix(deployment, run)}{_name(page, 'page')}/sent.json"


def flags_prefix(deployment: str) -> str:
    """Where monitoring's claims on a flag's page live, which outlive every run."""
    return f"flags/{_name(deployment, 'deployment')}/"


def _flag_folder(deployment: str, instrument: str, flag: str) -> str:
    return f"{flags_prefix(deployment)}{_name(instrument, 'instrument')}/{_name(flag, 'flag')}"


def flag_claim_key(deployment: str, instrument: str, flag: str) -> str:
    return f"{_flag_folder(deployment, instrument, flag)}/claim.json"


def flag_sent_key(deployment: str, instrument: str, flag: str) -> str:
    return f"{_flag_folder(deployment, instrument, flag)}/sent.json"


def journal_page_claim_key(deployment: str, account: str, page: str) -> str:
    """Monitoring's claim on a page about an account's journal that must page once for good.

    It sits among the flags' claims, which outlive every run, in a folder no
    instrument's name takes, since `journal.` starts it and an instrument is a ticker.
    """
    folder = f"journal.{_name(account, 'account')}"
    return f"{flags_prefix(deployment)}{folder}/{_name(page, 'page')}/claim.json"


def heartbeats_prefix(deployment: str, writer: str) -> str:
    return f"heartbeats/{_name(deployment, 'deployment')}/{_name(writer, 'writer')}/"


def read_heartbeat_time(key: str) -> datetime | None:
    """The UTC time a heartbeat key names, as `heartbeat_key` writes it, or `None` for any other."""
    name = key.rsplit("/", 1)[-1]
    if not name.endswith(".json"):
        return None
    try:
        return datetime.strptime(name.removesuffix(".json"), _UTC_TIME).replace(tzinfo=UTC)
    except ValueError:
        return None


def heartbeat_key(deployment: str, writer: str, at: datetime) -> str:
    return (
        f"heartbeats/{_name(deployment, 'deployment')}/{_name(writer, 'writer')}/"
        f"{utc_time_part(at)}.json"
    )


def restart_key(deployment: str, run: str, worker: str, boot: str, count: int) -> str:
    return (
        f"restarts/{_name(deployment, 'deployment')}/{_run(run)}/"
        f"{_name(worker, 'worker')}/{_name(boot, 'boot')}/{_padded(count, 6, 'count')}.json"
    )


def release_pin_key() -> str:
    return "release/pin.json"


def bundle_pin_key() -> str:
    """The pin that says which strategies the next session runs: the image's, or one bundle's."""
    return "release/bundle.json"


def bundle_key(sha256: str) -> str:
    """A strategy bundle, by the SHA-256 of its bytes."""
    if not is_sha256(sha256):
        raise Halt(f"a bundle's key needs a SHA-256 in lowercase hex, not {sha256!r}")
    return f"release/bundles/{sha256}"


def deploy_record_key(digest: str) -> str:
    return f"release/deploys/{_digest(digest)}.json"


def blocked_record_key(digest: str) -> str:
    return f"release/blocked/{_digest(digest)}.json"


def promotion_record_key(digest: str) -> str:
    return f"release/promotions/{_digest(digest)}.json"


def promotion_pause_key() -> str:
    """The pause on promotion, in paper's bucket, which refuses every promotion while it stands.

    It sits under `release/` but outside the bucket's create-only prefixes, so `ithildin
    promotion resume` can delete it.
    """
    return "release/promotion-pause.json"


def pin_change_key(at: datetime) -> str:
    return f"{pin_changes_prefix()}{utc_time_part(at)}.json"


def pin_changes_prefix() -> str:
    """Where `ithildin pin set` and `ithildin bundle set` record each move of their pin."""
    return "release/changes/"


def drill_records_prefix(drill: str) -> str:
    """The folder of one drill's records, which a reader lists."""
    return f"drills/{_name(drill, 'drill')}/"


def drill_record_key(drill: str, at: datetime) -> str:
    return f"{drill_records_prefix(drill)}{utc_time_part(at)}.json"
