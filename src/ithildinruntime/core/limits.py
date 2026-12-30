"""The limits an order is held to: the owner's hard caps, the strategy's, and the tighter of each.

The hard caps hold one field that is no limit, the step a share count moves in
on the account, and the same checks cover it.

The hard caps blob is written by hand, so it has a reader of its own rather
than the codec, which refuses bytes that are not canonical. docs/design.md's
`## Configuration` names the blob, and
docs/architecture/05-building-blocks.md's `##### Where the limits come from`
says how the two sources combine.

Every check here raises `Halt` naming the field, because a limit that is
absent, not finite or of the wrong sign is a missing input (hard limit 3).
"""

from __future__ import annotations

import dataclasses
import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_DOWN, Decimal

from .codec import INT_LIMIT, CodecError, from_received, places
from .exact import exact_product, finite, quotient
from .halt import Halt
from .names import is_name, is_sha256
from .records import Constraints, HardCaps, InstrumentId, Valuation
from .sessions import load_sessions, require_utc
from .strategy import StrategyConfig

__all__ = [
    "ACCOUNT_SECTION",
    "RISK_SECTION",
    "AccountPins",
    "caps_alone",
    "check_constraints",
    "parse_account_pins",
    "parse_caps",
    "parse_holding_causes",
    "parse_loss_stop",
    "parse_release_needs_blob",
    "parse_whitelist_read",
    "require_current",
    "require_valued",
    "setting_text",
    "smaller_stop",
    "tighten",
    "written_limits",
    "written_loss_stop",
]

# The section of a strategy's configuration that holds its limits, which `written_limits` reads
# whole and `written_loss_stop` reads one field of.
RISK_SECTION = "risk"

# The top-level section of the caps blob that pins the broker account's settings, which #659's
# account check reads. It sits beside `limits` rather than in it, because `parse_caps` halts on a
# field of `limits` it does not know, and a rollback would then halt on the pins.
ACCOUNT_SECTION = "broker_account"
_PINS = frozenset({"crypto_status", "configuration"})
_FORMAT = 1
# A caps blob is written by hand and read before every order, so one far past
# any a person would write is refused before it is parsed.
_MAX_BYTES = 65_536
# The longest a decision may use a stress move past its vintage's last session. A
# larger age would switch that check off.
_MAX_STRESS_AGE_DAYS = 365
# How much of a refused value a halt shows, since its reason is stored and sent.
_SHOWN = 80
_NET_CAP_PLACES = 4
# A cause word as a halt's key carries it, with no `-`, which separates the key's parts.
_CAUSE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_]*")
_PLAIN = re.compile(r"-?(0|[1-9][0-9]*)(\.[0-9]+)?")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_SHARES = ("max_order_qty", "max_position")
_MAXIMA = ("max_gross",)
_COUNTS = ("max_open_orders", "moc_cutoff")
_STRESS = ("share", "stress_move", "stress_low", "stress_high")
_FIELDS = frozenset(
    {*_SHARES, *_MAXIMA, *_COUNTS, *_STRESS, "loss_stop"}
    | {"stress_vintage", "stress_through", "stress_max_age_days", "share_step"}
)
# Each field a strategy's `[risk]` section writes, in the order a halt lists them.
_WRITTEN = tuple(f.name for f in dataclasses.fields(Constraints) if f.name != "strategy")
# The ten forms a share step is written in, 1 and 0.1 down to 0.000000001, which is the
# places a quantity declares. One written with a spare place, such as 1.0, is refused,
# because a share count rounded to it would store a fraction.
_STEPS = frozenset(
    Decimal(1).scaleb(-n).as_tuple() for n in range(places(HardCaps, "share_step") + 1)
)


def parse_caps(data: bytes, account: str) -> HardCaps:
    """The hard caps of `account`, from the bytes of its caps blob.

    A decimal is a JSON string and an integer a JSON integer. Sections of the
    blob beside `format`, `account` and `limits` belong to other readers, so
    this reads none of them. A field of `limits` it does not know halts, so a
    release rolled back past a new cap stops new orders rather than trading
    without it. `parse_loss_stop` reads the same blob for the day's loss alone.
    """
    limits = _limits(data, account)
    if absent := sorted(_FIELDS - set(limits)):
        raise Halt(f"the caps blob holds no {absent[0]}")
    if unknown := sorted(set(limits) - _FIELDS):
        raise Halt(f"the caps blob holds {shown(unknown[0])}, which this release does not read")
    vintage = limits["stress_vintage"]
    if not is_sha256(vintage):
        raise Halt(f"the caps blob's stress_vintage is {shown(vintage)}, not a SHA-256")
    caps = HardCaps(
        max_order_qty=_shares("max_order_qty", limits),
        max_position=_shares("max_position", limits),
        max_gross=_decimal("max_gross", limits["max_gross"]),
        max_open_orders=_whole("max_open_orders", limits),
        loss_stop=_decimal("loss_stop", limits["loss_stop"]),
        moc_cutoff=_whole("moc_cutoff", limits),
        share=_decimal("share", limits["share"]),
        stress_move=_decimal("stress_move", limits["stress_move"]),
        stress_low=_decimal("stress_low", limits["stress_low"]),
        stress_high=_decimal("stress_high", limits["stress_high"]),
        stress_vintage=vintage,
        stress_through=_day("stress_through", limits),
        stress_max_age_days=_whole("stress_max_age_days", limits),
        share_step=_decimal("share_step", limits["share_step"]),
    )
    _check_caps(caps)
    return caps


def parse_loss_stop(data: bytes, account: str) -> Decimal:
    """The caps' `loss_stop` alone, which is all the day's loss reads of the blob.

    The blob is whole for this read when it is a JSON object of format 1 that
    names `account` and whose limits hold a `loss_stop` that is a finite decimal
    above zero. No other field is read, so a fault in a stress field or a cap the
    loss never uses leaves the loss stop able to fire.
    """
    limits = _limits(data, account)
    if "loss_stop" not in limits:
        raise Halt("the caps blob holds no loss_stop")
    return _stop("the hard caps'", _decimal("loss_stop", limits["loss_stop"]))


def parse_release_needs_blob(data: bytes, account: str) -> bool:
    """The caps' top-level `release_needs_blob`, which the release test and the holding causes read.

    It sits beside `limits` rather than in it, because `parse_caps` halts on a
    field of `limits` it does not know. It never halts: only a blob of format 1
    naming `account` whose field is the JSON boolean `false` reads as not set,
    and anything else, an absent field or a blob that cannot be read included,
    reads as set, so a person's clear needs the owner's release blob.
    """
    try:
        _limits(data, account)
        written = _json(data).get("release_needs_blob")
    except Halt:
        return True
    return written is not False


def parse_holding_causes(data: bytes, account: str) -> frozenset[str] | None:
    """The caps' top-level `holding_causes`, or `None` where it reads as every cause holding.

    It sits beside `limits`, as `release_needs_blob` does, so `parse_caps` never
    halts on it, and it never halts either. Only a blob of format 1 naming
    `account` whose field is a JSON list of cause words, each a word a halt's
    key can carry, gives a set. An absent field, a list holding anything else,
    and a blob that cannot be read give `None`, so a fault meeting it holds the
    account. A word this release raises no halt for is kept, and holds nothing.
    """
    try:
        _limits(data, account)
        written = _json(data).get("holding_causes")
    except Halt:
        return None
    if not isinstance(written, list):
        return None
    if not all(isinstance(w, str) and _CAUSE.fullmatch(w) for w in written):
        return None
    return frozenset(written)


def parse_whitelist_read(data: bytes, account: str) -> bool:
    """The caps' top-level `whitelist_read`: whether #659's check reads the withdrawal whitelist.

    It sits beside `limits` and `broker_account` rather than in either, whose
    readers halt on a field they do not know, so a release from before it
    ignores it. It never halts: only a blob of format 1 naming `account` whose
    field is the JSON boolean `false` leaves the whitelist unread, and anything
    else, an absent field or a blob that cannot be read included, has it read.
    """
    try:
        _limits(data, account)
        written = _json(data).get("whitelist_read")
    except Halt:
        return True
    return written is not False


@dataclass(frozen=True)
class AccountPins:
    """What the caps blob's `broker_account` section pins of the broker account.

    `crypto` is every crypto status the account may report, and `configuration`
    each setting of its configuration with its value as `setting_text` gives it.
    """

    crypto: frozenset[str]
    configuration: Mapping[str, str]


def parse_account_pins(data: bytes, account: str) -> AccountPins | None:
    """The caps' `broker_account` section, or `None` where the blob holds none.

    The owner writes it by hand, and the platform never writes it. It is a JSON
    object of exactly two fields: `crypto_status`, a list of one or more
    distinct strings, and `configuration`, an object of each setting and its
    value as the broker answers it. Anything else halts naming the field, as a
    blob of another format or account does. A value is never shown, since it is
    the account's own.
    """
    _limits(data, account)
    if ACCOUNT_SECTION not in (blob := _json(data)):
        return None
    section = blob[ACCOUNT_SECTION]
    where = f"the caps blob's {ACCOUNT_SECTION}"
    if not isinstance(section, dict):
        raise Halt(f"{where} is no JSON object")
    if absent := sorted(_PINS - set(section)):
        raise Halt(f"{where} holds no {absent[0]}")
    if unknown := sorted(set(section) - _PINS):
        raise Halt(f"{where} holds {shown(unknown[0])}, which this release does not read")
    crypto = section["crypto_status"]
    if (
        not isinstance(crypto, list)
        or not crypto
        or not all(isinstance(c, str) for c in crypto)
        or len(set(crypto)) != len(crypto)
    ):
        raise Halt(f"{where}'s crypto_status is not a list of one or more distinct strings")
    configuration = section["configuration"]
    if not isinstance(configuration, dict):
        raise Halt(f"{where}'s configuration is no JSON object")
    pinned = {name: setting_text(value) for name, value in configuration.items()}
    return AccountPins(frozenset(crypto), pinned)


def setting_text(value: object) -> str:
    """A JSON value as one text, so a pinned setting and the broker's answer compare as equal.

    A number reads by its value, so `4` and `4.0` give the same text. An
    object's keys are sorted, and a string keeps its own characters, quoted.
    """
    match value:
        case None:
            return "null"
        case bool():
            return "true" if value else "false"
        case int() | float() | Decimal():
            return format(Decimal(str(value)).normalize(), "f")
        case str():
            return json.dumps(value, ensure_ascii=False)
        case list():
            return "[" + ",".join(setting_text(v) for v in value) + "]"
        case dict():
            pairs = sorted(value.items())
            return "{" + ",".join(f"{json.dumps(k)}:{setting_text(v)}" for k, v in pairs) + "}"
    raise TypeError(f"{type(value).__name__} is no JSON value")


def written_limits(strategy: StrategyConfig) -> Constraints:
    """A strategy's `[risk]` section as `Constraints`, checked.

    `risk/model.py` holds the section's form and what this refuses. Each halt
    names the strategy, the file and the field.
    """
    section = strategy.section(RISK_SECTION)

    def refuse(what: str) -> Halt:
        return Halt(
            f"strategy {strategy.name}'s configuration {strategy.source} has a "
            f"[{RISK_SECTION}] section that {what}"
        )

    if missing := [name for name in _WRITTEN if name not in section]:
        raise refuse(f"states no {', '.join(missing)}")
    if unknown := sorted(set(section) - set(_WRITTEN)):
        raise refuse(f"holds {', '.join(unknown)}, which this form does not have")
    fields = {
        name: _written_shares(name, section[name], strategy, refuse)
        if name in _SHARES
        else section[name]
        if name in _COUNTS
        else _as_written(section[name])
        for name in _WRITTEN
    }
    written = Constraints(strategy=strategy.name, **fields)  # type: ignore[arg-type]
    try:
        check_constraints(written)
    except Halt as halt:
        raise refuse(f"core refuses: {halt.reason}") from None
    return written


def _written_shares(
    name: str, table: object, strategy: StrategyConfig, refuse: Callable[[str], Halt]
) -> dict[object, object]:
    if not isinstance(table, Mapping):
        raise refuse(f"has {name} = {table!r}, which is not a table of instruments")
    traded = strategy.instruments
    if missing := [i for i in traded if i not in table]:
        raise refuse(f"states no {name} for {', '.join(missing)}")
    if extra := sorted(set(table) - set(traded)):
        raise refuse(f"holds a {name} for {', '.join(extra)}, which the strategy does not trade")
    return {i: _as_written(table[i]) for i in traded}


def _as_written(value: object) -> object:
    """An integer as the decimal it writes. `check_constraints` refuses what is no decimal."""
    # A bool is an int to Python, and no figure.
    return Decimal(value) if type(value) is int else value


def written_loss_stop(strategy: StrategyConfig) -> Decimal:
    """The `loss_stop` of a strategy's `[risk]` section alone, checked as the risk model checks it.

    The day's loss reads no other field of the section, so a fault in a limit
    the loss never uses leaves the stop able to fire. The halt names the
    strategy, the file and the field, as the risk model's does.
    """
    section = strategy.section(RISK_SECTION)
    where = (
        f"strategy {strategy.name}'s configuration {strategy.source} has a [{RISK_SECTION}] "
        "section that"
    )
    if "loss_stop" not in section:
        raise Halt(f"{where} states no loss_stop")
    value = section["loss_stop"]
    try:
        return _stop("the strategy's", _as_written(value))
    except Halt as halt:
        raise Halt(f"{where} core refuses: {halt.reason}") from None


def smaller_stop(strategy: object, caps: object) -> Decimal:
    """The tighter of a strategy's loss stop and the caps', each a finite decimal above zero.

    `tighten` takes its `loss_stop` from here, and so does every reading of the
    day's loss, so an order's check and the day's loss tighten a pair of stops
    the same way. The pair can differ where the caps change between the risk
    stage and the send, and each call reads the caps as they stand.
    """
    return min(_stop("the strategy's", strategy), _stop("the hard caps'", caps))


def tighten(constraints: Constraints, caps: HardCaps, valuation: Valuation | None) -> Constraints:
    """The tighter of each limit of `constraints` and `caps`, with every field of both checked.

    The caps' net cap is the share of V over the stress move, rounded down.
    The tighter of two maxima or two loss stops is the smaller, and of two
    cutoffs the larger number of minutes, which is the earlier time.
    """
    check_pair(constraints, caps)
    if not isinstance(valuation, Valuation):
        raise Halt("the valuation is missing")
    value = valuation.value
    if value <= 0:
        raise Halt(f"the valuation's value is {value}, not above zero")
    net = quotient(
        "the net cap",
        exact_product("the net cap", caps.share, value),
        caps.stress_move,
        _NET_CAP_PLACES,
        ROUND_DOWN,
    )
    return Constraints(
        strategy=constraints.strategy,
        max_order_qty=_smaller(constraints.max_order_qty, caps.max_order_qty),
        max_position=_smaller(constraints.max_position, caps.max_position),
        max_gross=min(constraints.max_gross, caps.max_gross),
        max_open_orders=min(constraints.max_open_orders, caps.max_open_orders),
        max_net=min(constraints.max_net, net),
        loss_stop=smaller_stop(constraints.loss_stop, caps.loss_stop),
        moc_cutoff=max(constraints.moc_cutoff, caps.moc_cutoff),
    )


def caps_alone(caps: HardCaps, strategy: str) -> Constraints:
    """The hard caps as the limits of `strategy`, for orders no strategy's own limits tighten.

    A contract-suite run's orders are held to the caps alone, since a strategy's
    limits only tighten them. The caps write no net cap of their own, so the
    constraints' `max_net` is the caps' `max_gross`, which bounds net exposure
    too, and `tighten` then takes the smaller of it and the caps' net cap.
    """
    if not isinstance(caps, HardCaps):
        raise Halt("the hard caps are missing")
    return Constraints(
        strategy=strategy,
        max_order_qty=caps.max_order_qty,
        max_position=caps.max_position,
        max_gross=caps.max_gross,
        max_open_orders=caps.max_open_orders,
        max_net=caps.max_gross,
        loss_stop=caps.loss_stop,
        moc_cutoff=caps.moc_cutoff,
    )


def check_pair(constraints: Constraints, caps: HardCaps) -> None:
    """Halt naming the first field of `constraints` or `caps` that no limit could be read from."""
    if not isinstance(constraints, Constraints):
        raise Halt("the constraints are missing")
    if not isinstance(caps, HardCaps):
        raise Halt("the hard caps are missing")
    check_constraints(constraints)
    _check_caps(caps)
    if extra := sorted(set(constraints.max_position) - set(caps.max_position)):
        raise Halt(f"the constraints limit {extra[0]}, which the hard caps do not")


def require_current(caps: HardCaps, valuation: Valuation, decision_at: datetime) -> None:
    """Halt unless V and the stress move are the ones a decision may use.

    V is checked by `require_valued`. The stress move's vintage ends no longer
    before the decision than the caps allow. The day's loss reads no stress
    move, so it calls `require_valued` alone.
    """
    today = require_valued(valuation, decision_at)
    age = (today - caps.stress_through).days
    if age > caps.stress_max_age_days:
        raise Halt(
            f"the hard caps' stress_through is {caps.stress_through.isoformat()}, {age} "
            f"days before the decision and past the {caps.stress_max_age_days} allowed"
        )


def require_valued(valuation: Valuation, decision_at: datetime) -> date:
    """Halt unless V is of the session before the decision's, and give the decision's session day.

    An older V measures another day's loss and net cap.
    """
    if type(valuation.session) is not date:
        raise Halt(f"the valuation's session is {valuation.session!r}, not a date")
    table = load_sessions()
    today = table.opened_by(require_utc("the decision", decision_at)).day
    prior = table.before(today).day
    if valuation.session != prior:
        raise Halt(
            f"the valuation is of {valuation.session.isoformat()}, not of {prior.isoformat()}, "
            "the session before the decision's"
        )
    return today


def _smaller(
    one: Mapping[InstrumentId, Decimal], other: Mapping[InstrumentId, Decimal]
) -> dict[InstrumentId, Decimal]:
    return {i: min(limit, other[i]) for i, limit in one.items()}


def check_constraints(constraints: Constraints) -> None:
    """Halt naming the first field of `constraints` that no limit could be read from."""
    where = "the constraints'"
    if not isinstance(constraints.strategy, str) or not constraints.strategy:
        raise Halt(f"{where} strategy is {constraints.strategy!r}, which names none")
    _check_shared(constraints, where)
    _not_negative(f"{where} max_net", constraints.max_net)


def _check_caps(caps: HardCaps) -> None:
    where = "the hard caps'"
    _check_shared(caps, where)
    for name in _STRESS:
        finite(f"{where} {name}", getattr(caps, name))
    if not 0 < caps.share < 1:
        raise Halt(f"{where} share is {caps.share}, not between 0 and 1")
    if not 0 < caps.stress_low <= caps.stress_high:
        raise Halt(
            f"{where} stress_low is {caps.stress_low}, not above zero and at most the "
            f"stress_high of {caps.stress_high}"
        )
    if not caps.stress_low <= caps.stress_move <= caps.stress_high:
        raise Halt(
            f"{where} stress_move is {caps.stress_move}, not from {caps.stress_low} to "
            f"{caps.stress_high}"
        )
    if not is_sha256(caps.stress_vintage):
        raise Halt(f"{where} stress_vintage is {shown(caps.stress_vintage)}, not a SHA-256")
    if type(caps.stress_through) is not date:
        raise Halt(f"{where} stress_through is {caps.stress_through!r}, not a date")
    age = _integer(f"{where} stress_max_age_days", caps.stress_max_age_days)
    if not 1 <= age <= _MAX_STRESS_AGE_DAYS:
        raise Halt(
            f"{where} stress_max_age_days is {age}, not a whole number of days from 1 to "
            f"{_MAX_STRESS_AGE_DAYS}"
        )
    step = finite(f"{where} share_step", caps.share_step)
    if step.as_tuple() not in _STEPS:
        raise Halt(f"{where} share_step is {step}, not written as 1, 0.1 and so on to 0.000000001")


def _check_shared(source: Constraints | HardCaps, where: str) -> None:
    for name in _SHARES:
        limits = getattr(source, name)
        if not isinstance(limits, Mapping) or not limits:
            raise Halt(f"{where} {name} limits no instrument")
        for instrument, limit in limits.items():
            if not isinstance(instrument, str) or not instrument:
                raise Halt(f"{where} {name} names {instrument!r}, no instrument")
            _not_negative(f"{where} {name} of {instrument}", limit)
    if odd := sorted(set(source.max_order_qty) ^ set(source.max_position)):
        raise Halt(f"{where} max_order_qty and max_position do not both limit {odd[0]}")
    for instrument, limit in source.max_position.items():
        if source.max_order_qty[instrument] < limit:
            raise Halt(
                f"{where} max_order_qty of {instrument} is {source.max_order_qty[instrument]}, "
                f"below its max_position of {limit}, so no order could close that position"
            )
    for name in _MAXIMA:
        _not_negative(f"{where} {name}", getattr(source, name))
    _stop(where, source.loss_stop)
    for name in _COUNTS:
        count = _integer(f"{where} {name}", getattr(source, name))
        if count < 0:
            raise Halt(f"{where} {name} is {count}, below zero")
        if count >= INT_LIMIT:
            raise Halt(f"{where} {name} is {shown(count)}, past what a record can hold")


def _stop(where: str, value: object) -> Decimal:
    # V is rounded to four places and cash is not, so a stop of zero fires on the rounding alone.
    stop = finite(f"{where} loss_stop", value)
    if stop <= 0:
        raise Halt(f"{where} loss_stop is {stop}, not above zero")
    return stop


def _not_negative(what: str, value: object) -> None:
    if finite(what, value) < 0:
        raise Halt(f"{what} is {value}, below zero")


def _integer(what: str, value: object) -> int:
    if type(value) is not int:
        raise Halt(f"{what} is {value!r}, not a whole number")
    return value


def _limits(data: bytes, account: str) -> dict[str, object]:
    """The blob's `limits`, once its format and its account are checked."""
    if not is_name(account):
        raise Halt(f"the account whose caps are asked for is {account!r}, which names none")
    blob = _json(data)
    written = blob.get("format")
    if type(written) is not int or written != _FORMAT:
        raise Halt(f"the caps blob's format is {shown(written)}, not {_FORMAT}")
    if blob.get("account") != account:
        # What was found there is never shown, since it could be a broker's number.
        raise Halt(f"the caps blob does not name the account {account!r}")
    limits = blob.get("limits")
    if not isinstance(limits, dict):
        raise Halt("the caps blob's limits is missing or no JSON object")
    return limits


def _json(data: bytes) -> dict[str, object]:
    if not isinstance(data, bytes):
        raise Halt("the caps blob is missing")
    if len(data) > _MAX_BYTES:
        raise Halt(f"the caps blob is {len(data)} bytes, past the {_MAX_BYTES} allowed")
    try:
        parsed = json.loads(
            data.decode("utf-8"), object_pairs_hook=_once, parse_constant=_no_constant
        )
    except (UnicodeDecodeError, ValueError, RecursionError) as error:
        raise Halt(f"the caps blob is not JSON: {shown(str(error))}") from error
    if not isinstance(parsed, dict):
        raise Halt("the caps blob is not a JSON object")
    return parsed


def _once(pairs: list[tuple[str, object]]) -> dict[str, object]:
    found: dict[str, object] = {}
    for key, value in pairs:
        if key in found:
            raise Halt(f"the caps blob holds {shown(key)} twice")
        found[key] = value
    return found


def shown(value: object) -> str:
    """A refused value as a halt shows it, which is never long and never a huge int."""
    if isinstance(value, int) and abs(value) >= INT_LIMIT:
        return "a huge int"
    text = repr(value)
    return text if len(text) <= _SHOWN else f"{text[:_SHOWN]}…"


def _no_constant(text: str) -> None:
    raise ValueError(f"{text} is no JSON value")


def _decimal(name: str, value: object) -> Decimal:
    if not isinstance(value, str) or not _PLAIN.fullmatch(value):
        raise Halt(f"the caps blob's {name} is {shown(value)}, not a decimal written as a string")
    try:
        return from_received(value)
    except CodecError as error:
        raise Halt(f"the caps blob's {name} cannot be read: {shown(str(error))}") from error


def _shares(name: str, limits: Mapping[str, object]) -> dict[InstrumentId, Decimal]:
    value = limits[name]
    if not isinstance(value, dict):
        raise Halt(f"the caps blob's {name} is no JSON object of instruments")
    for instrument in value:
        # A halt names the instrument, so it has to be one a record can hold.
        if (
            not instrument.isprintable()
            or not 0 < len(instrument.strip()) == len(instrument) <= _SHOWN
        ):
            raise Halt(f"the caps blob's {name} names {shown(instrument)}, no instrument")
    return {InstrumentId(i): _decimal(f"{name} of {i}", v) for i, v in value.items()}


def _whole(name: str, limits: Mapping[str, object]) -> int:
    value = limits[name]
    if type(value) is not int:
        raise Halt(f"the caps blob's {name} is {shown(value)}, not a JSON integer")
    if abs(value) >= INT_LIMIT:
        raise Halt(f"the caps blob's {name} is {shown(value)}, past what a record can hold")
    return value


def _day(name: str, limits: Mapping[str, object]) -> date:
    value = limits[name]
    if not isinstance(value, str) or not _DATE.fullmatch(value):
        raise Halt(f"the caps blob's {name} is {shown(value)}, not a date")
    try:
        return date.fromisoformat(value)
    except ValueError as error:
        raise Halt(f"the caps blob's {name} is {value!r}, no real date") from error
