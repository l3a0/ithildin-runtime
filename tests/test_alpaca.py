"""Alpaca's adapter, at its transport seam, on bodies drawn from Alpaca's documentation.

Every body here has the shape Alpaca's API reference gives and values made up
for the test. `FIELDS` lists the fields each kind of body may hold, and every
answer a test hands the adapter, through `Script` or `response`, is checked
against it, so a recording pasted in later cannot carry an account's figure in
a field nobody listed. #513's recordings from the paper
account replace these bodies. No test here reaches the network: the cases hand
the adapter a scripted transport, the counts of requests run the real
transport over a `requests` adapter that answers in memory, and the deadline's
tests run it against a server of their own on the loopback address.
"""

from __future__ import annotations

import inspect
import ipaddress
import json
import re
import socket
import ssl
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit

import pytest
import requests
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from requests.adapters import HTTPAdapter

from ithildinruntime.core import (
    AccountSettings,
    Ack,
    BrokerState,
    BrokerUnavailable,
    FoundOrder,
    Halt,
    OrderIntent,
    OrderState,
    OrderType,
    Outcome,
    RecordKind,
    TimeInForce,
    broker_clock_fault,
)
from ithildinruntime.execution import lease
from ithildinruntime.execution.breaker import failed as counts_as_failed
from ithildinruntime.execution.brokers import alpaca
from ithildinruntime.execution.brokers.alpaca import (
    CALL_DEADLINE,
    ORDER_PAGE,
    RECORD_PAGE,
    AlpacaBroker,
    PastDeadline,
    Reply,
    RequestsTransport,
)
from ithildinruntime.runtime.loop.receive import ReceiveLoop
from tests.support.order_world import Clock, order
from tests.support.sim_world import ACCOUNT, FULL, GLD, SimWorld, close_of

D = Decimal
BASE = "https://paper-api.example.test"
AT = datetime(2026, 12, 3, 20, 40, tzinfo=UTC)
KEY_ID, SECRET = "PKTESTKEYID0000000000", "test-secret-0000000000000000000000000000"

# The fields each kind of body may hold, from Alpaca's API reference, read 2026-12-05.
FIELDS = {
    "order": {
        "id",
        "client_order_id",
        "created_at",
        "updated_at",
        "submitted_at",
        "filled_at",
        "expired_at",
        "canceled_at",
        "failed_at",
        "replaced_at",
        "replaced_by",
        "replaces",
        "asset_id",
        "symbol",
        "asset_class",
        "notional",
        "qty",
        "filled_qty",
        "filled_avg_price",
        "order_class",
        "order_type",
        "type",
        "side",
        "time_in_force",
        "limit_price",
        "stop_price",
        "status",
        "extended_hours",
        "legs",
        "position_intent",
    },
    "position": {"asset_id", "symbol", "exchange", "asset_class", "qty", "side"},
    "account": {"id", "account_number", "status", "currency", "cash", "crypto_status"},
    # The account check's two reads (#659), from the reference read 2026-12-10.
    "configuration": {
        "disable_overnight_trading",
        "fractional_trading",
        "max_margin_multiplier",
        "max_options_trading_level",
        "no_shorting",
        "ptp_no_exception_entry",
        "suspend_trade",
        "trade_confirm_email",
    },
    "whitelist": {"id", "address", "asset", "chain", "created_at", "status", "travel_rule_info"},
    "clock": {"timestamp", "is_open", "next_open", "next_close"},
    "fill": {
        "id",
        "activity_type",
        "transaction_time",
        "type",
        "price",
        "qty",
        "side",
        "symbol",
        "leaves_qty",
        "order_id",
        "cum_qty",
        "order_status",
    },
    "record": {
        "id",
        "activity_type",
        "date",
        "net_amount",
        "symbol",
        "qty",
        "per_share_amount",
        "description",
        "status",
    },
    "error": {"code", "message"},
}
MADE: list[tuple[str, dict[str, object]]] = []
# The kind of body each path answers with, the longest path first.
PATHS = (
    ("/v2/account/activities/FILL", "fill"),
    ("/v2/account/activities", "record"),
    ("/v2/account/configurations", "configuration"),
    ("/v2/account", "account"),
    ("/v2/wallets/whitelists", "whitelist"),
    ("/v2/orders", "order"),
    ("/v2/positions", "position"),
    ("/v2/clock", "clock"),
)


def listed(url: str, status: int, content: bytes) -> None:
    """Fail on a field outside `FIELDS` in a body a test answers `url` with.

    A refusal holds an error's fields. A body that is not JSON, or nests too
    deep to decode, holds no field.
    """
    try:
        value = json.loads(content)
    except (ValueError, RecursionError):
        return
    path = urlsplit(url).path
    kind = "error" if status >= 300 else next((k for p, k in PATHS if path.startswith(p)), None)
    assert kind is not None, f"no kind of body is listed for {path}"
    for row in value if isinstance(value, list) else [value]:
        if isinstance(row, dict):
            assert set(row) <= FIELDS[kind], (kind, set(row) - FIELDS[kind])


def _made(kind: str, body: dict[str, object]) -> dict[str, object]:
    MADE.append((kind, body))
    return body


def uuid(n: int) -> str:
    return f"00000000-0000-4000-8000-{n:012d}"


def an_order(
    n: int = 1,
    client: str = "an-order",
    qty: str = "4",
    side: str = "buy",
    status: str = "accepted",
    submitted: str = "2026-12-03T20:40:00.123456789Z",
    kind: str = "market",
    until: str = "cls",
    filled: str = "0",
    symbol: str = "GLD",
) -> dict[str, object]:
    return _made(
        "order",
        {
            "id": uuid(n),
            "client_order_id": client,
            "created_at": submitted,
            "updated_at": submitted,
            "submitted_at": submitted,
            "filled_at": None,
            "expired_at": None,
            "canceled_at": None,
            "failed_at": None,
            "replaced_at": None,
            "replaced_by": None,
            "replaces": None,
            "asset_id": uuid(900),
            "symbol": symbol,
            "asset_class": "us_equity",
            "notional": None,
            "qty": qty,
            "filled_qty": filled,
            "filled_avg_price": None,
            "order_class": "",
            "order_type": kind,
            "type": kind,
            "side": side,
            "time_in_force": until,
            "limit_price": None,
            "stop_price": None,
            "status": status,
            "extended_hours": False,
            "legs": None,
            "position_intent": "buy_to_open",
        },
    )


def an_error(code: int, message: str) -> dict[str, object]:
    return _made("error", {"code": code, "message": message})


def a_fill(n: int, side: str = "buy", qty: str = "4", price: str = "12.5", at: str = "") -> dict:
    return _made(
        "fill",
        {
            "id": f"20261203204000000::{uuid(n)}",
            "activity_type": "FILL",
            "transaction_time": at or "2026-12-03T21:00:00.123456789Z",
            "type": "fill",
            "price": price,
            "qty": qty,
            "side": side,
            "symbol": "GLD",
            "leaves_qty": "0",
            "order_id": uuid(1),
            "cum_qty": qty,
            "order_status": "filled",
        },
    )


def a_record(n: int, kind: str, amount: str) -> dict[str, object]:
    return _made(
        "record",
        {
            "id": f"20261203000000000::{uuid(n)}",
            "activity_type": kind,
            "date": "2026-12-03",
            "net_amount": amount,
            "symbol": "GLD",
            "qty": "4",
            "per_share_amount": "0.25",
            "description": "made up for a test",
            "status": "executed",
        },
    )


def body(value: object) -> bytes:
    return json.dumps(value).encode()


Answer = Reply | BaseException | Callable[[dict[str, object]], Reply]


class Script:
    """A transport that answers each request from a script, and keeps what each asked."""

    def __init__(self, *answers: Answer) -> None:
        self.answers = list(answers)
        self.asked: list[dict[str, object]] = []
        # The seconds each request had left of its call.
        self.left: list[float] = []

    def send(self, method, url, headers, params, sent, left) -> Reply:
        asked = {"method": method, "url": url, "headers": dict(headers)}
        asked |= {"params": params, "body": sent}
        self.asked.append(asked)
        self.left.append(left)
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        reply = answer(asked) if callable(answer) else answer
        listed(url, reply.status, reply.body)
        return reply


def broker(*answers: Answer, clock: Clock | None = None) -> tuple[AlpacaBroker, Script]:
    script = Script(*answers)
    made = AlpacaBroker(ACCOUNT, KEY_ID, SECRET, BASE, clock or Clock(AT), transport=script)
    return made, script


def intent(qty: object = 4, tif: TimeInForce = TimeInForce.CLS) -> OrderIntent:
    kind = OrderType.MARKET_ON_CLOSE if tif is TimeInForce.CLS else OrderType.MARKET
    return order(1, qty, at=AT, kind=kind, tif=tif)


def refused_connect() -> requests.exceptions.ConnectionError:
    """A connection refused, chained as urllib3 chains one under requests."""
    try:
        try:
            raise ConnectionRefusedError(61, "refused")
        except ConnectionRefusedError as cause:
            raise OSError("new connection failed") from cause
    except OSError as error:
        return requests.exceptions.ConnectionError(error)


def reset(cause: OSError | None = None) -> requests.exceptions.ConnectionError:
    """A connection that broke after the request went out, by default reset by the peer."""
    try:
        try:
            raise cause or ConnectionResetError(54, "reset by peer")
        except OSError as raised:
            raise OSError("connection aborted") from raised
    except OSError as error:
        return requests.exceptions.ConnectionError(error)


def unresolved() -> requests.exceptions.ConnectionError:
    """A name that does not resolve, chained as urllib3 chains one under requests."""
    try:
        try:
            raise socket.gaierror(8, "nodename nor servname provided")
        except socket.gaierror as cause:
            raise OSError("name resolution failed") from cause
    except OSError as error:
        return requests.exceptions.ConnectionError(error)


# The bodies


def test_every_body_holds_only_the_fields_listed_for_its_kind() -> None:
    an_order(), an_error(42210000, "made up"), a_fill(1), a_record(1, "DIV", "1")
    assert MADE
    for kind, made in MADE:
        assert set(made) <= FIELDS[kind], (kind, set(made) - FIELDS[kind])


@pytest.mark.parametrize(
    ("path", "status", "row"),
    [
        ("/v2/account", 200, {"cash": "1", "made_up": "x"}),
        ("/v2/orders/abc", 200, {"id": "abc", "commission": "0"}),
        ("/v2/positions", 200, [{"symbol": "GLD", "market_value": "1"}]),
        ("/v2/orders", 403, {"code": 1, "message": "no", "account_id": "a"}),
    ],
)
def test_an_answer_holding_a_field_outside_the_list_fails_its_test(path, status, row) -> None:
    made, _ = broker(Reply(status, body(row)))
    # A request outside a public call finds its deadline passed, so the test starts one.
    made._start()
    with pytest.raises(AssertionError):
        made._client._request("GET" if status == 200 else "POST", path.removeprefix("/v2"))
    # The stand-in server behind the real transport checks the same list.
    served, _, _ = real(response(status, body(row)))
    served._start()
    with pytest.raises(AssertionError):
        served._client._request("GET" if status == 200 else "POST", path.removeprefix("/v2"))


def test_a_reply_holds_a_status_and_a_body_and_never_a_header() -> None:
    assert set(Reply.__dataclass_fields__) == {"status", "body"}


# Submit


def test_a_submit_sends_one_order_with_its_side_qty_and_pair() -> None:
    answer = body(an_order(client=intent().client_order_id))
    made, script = broker(Reply(200, answer))
    ack = made.submit(intent(4))
    (asked,) = script.asked
    assert (asked["method"], asked["url"], asked["params"]) == ("POST", f"{BASE}/v2/orders", None)
    assert asked["body"] == {
        "symbol": GLD,
        "qty": "4",
        "side": "buy",
        "type": "market",
        "time_in_force": "cls",
        "client_order_id": intent().client_order_id,
    }
    assert asked["headers"]["APCA-API-KEY-ID"] == KEY_ID
    assert ack.outcome is Outcome.ACCEPTED and ack.broker_order_id == uuid(1)
    assert ack.raw == answer
    copy = ack.order
    assert copy is not None
    assert (copy.qty, copy.filled, copy.type, copy.time_in_force) == (
        4,
        0,
        OrderType.MARKET_ON_CLOSE,
        TimeInForce.CLS,
    )
    assert copy.state is BrokerState.WORKING
    # Alpaca writes nanoseconds, cut to the microsecond.
    assert copy.submitted_at == datetime(2026, 12, 3, 20, 40, 0, 123456, tzinfo=UTC)
    assert ack.received_at == AT


@pytest.mark.parametrize("status", [200, 201])
def test_a_submit_answered_200_or_201_is_accepted_with_its_copy(status) -> None:
    made, _ = broker(Reply(status, body(an_order(client=intent().client_order_id))))
    ack = made.submit(intent())
    assert ack.outcome is Outcome.ACCEPTED and ack.order is not None


def test_a_submit_keeps_the_answers_bytes_as_they_came() -> None:
    sent = body(an_order(client=intent().client_order_id)) + b"   "
    made, _ = broker(Reply(200, sent))
    assert made.submit(intent()).raw == sent


@pytest.mark.parametrize(
    ("qty", "tif", "side", "until"),
    [(-3, TimeInForce.CLS, "sell", "cls"), ("1.5", TimeInForce.DAY, "buy", "day")],
)
def test_a_sale_and_a_day_order_are_sent_as_alpaca_names_them(qty, tif, side, until) -> None:
    made, script = broker(Reply(422, body(an_error(42210000, "made up"))))
    made.submit(intent(qty, tif))
    sent = script.asked[0]["body"]
    assert (sent["side"], sent["qty"], sent["type"], sent["time_in_force"]) == (
        side,
        str(abs(D(str(qty)))),
        "market",
        until,
    )


def test_a_pair_the_gate_approves_no_order_of_is_not_sent() -> None:
    made, script = broker()
    wrong = OrderIntent(intent().client_order_id, "s", GLD, D(1), OrderType.MARKET, TimeInForce.CLS)  # type: ignore[arg-type]
    ack = made.submit(wrong)
    assert ack.outcome is Outcome.NOT_SENT and script.asked == []


@pytest.mark.parametrize(
    ("reply", "outcome"),
    [
        (Reply(403, body(an_error(40310000, "insufficient buying power"))), Outcome.REJECTED),
        (Reply(422, body(an_error(42210000, "qty must be > 0"))), Outcome.REJECTED),
        (Reply(400, body(an_error(40010000, "made up"))), Outcome.UNKNOWN),
        (Reply(401, body(an_error(40110000, "request is not authorized"))), Outcome.UNKNOWN),
        (
            Reply(422, body(an_error(40010001, "client_order_id must be unique"))),
            Outcome.MAY_HOLD,
        ),
        # Alpaca's wording is unmeasured until #513, so the id is matched in any case.
        (
            Reply(422, body(an_error(40010001, "Client_Order_Id must be unique"))),
            Outcome.MAY_HOLD,
        ),
        (Reply(422, b"<html>no json</html>"), Outcome.MAY_HOLD),
        (Reply(422, body({"code": 42210000})), Outcome.MAY_HOLD),
        (Reply(429, body(an_error(42900000, "rate limit"))), Outcome.UNKNOWN),
        (Reply(500, b""), Outcome.UNKNOWN),
        (Reply(504, b""), Outcome.UNKNOWN),
        (Reply(300, b""), Outcome.UNKNOWN),
        (Reply(302, b""), Outcome.UNKNOWN),
        (Reply(404, b""), Outcome.UNKNOWN),
        (Reply(200, b"{}"), Outcome.MAY_HOLD),
        (Reply(200, b""), Outcome.MAY_HOLD),
        (Reply(201, b"not json"), Outcome.MAY_HOLD),
        (Reply(202, b""), Outcome.MAY_HOLD),
        (Reply(204, b""), Outcome.MAY_HOLD),
        (Reply(299, b"<html>"), Outcome.MAY_HOLD),
        (Reply(400, b"<html>"), Outcome.MAY_HOLD),
        (Reply(409, body(an_error(40910000, "duplicate order"))), Outcome.MAY_HOLD),
    ],
    ids=lambda v: str(v.status) if isinstance(v, Reply) else str(v),
)
def test_each_answer_to_a_submit_is_one_outcome_after_one_request(reply, outcome) -> None:
    made, script = broker(reply)
    ack = made.submit(intent())
    assert ack.outcome is outcome and len(script.asked) == 1
    assert ack.raw == reply.body and ack.order is None and ack.broker_order_id is None


ODD = (None, [], {}, 5, "", "x", "1e999999999", "9999-12-31T23:59:59-14:00")


@pytest.mark.parametrize("field", list(an_order()))
def test_a_copy_with_an_odd_value_never_raises_out_of_a_submit(field) -> None:
    """The order path keeps the bytes of an answer, and none of a submit that raised."""
    for odd in ODD:
        ack = told(Reply(200, body({**an_order(), field: odd})), intent())
        assert ack.outcome in (Outcome.ACCEPTED, Outcome.MAY_HOLD), (field, odd)


# A number past what a `Decimal` holds, written with no quotes, in a copy and in a refusal.
HUGE = b"1e99999999999999999999"
HUGE_COPY = b'{"id": "0", "qty": %s}' % HUGE
HUGE_REFUSAL = b'{"code": %s, "message": "client_order_id must be unique"}' % HUGE


@pytest.mark.parametrize(
    "reply", [Reply(200, HUGE_COPY), Reply(403, HUGE_REFUSAL), Reply(422, HUGE_REFUSAL)]
)
def test_a_number_past_the_decimal_range_never_raises_out_of_a_submit(reply) -> None:
    ack = told(reply, intent())
    assert (ack.outcome, ack.raw) == (Outcome.MAY_HOLD, reply.body)


def test_a_number_past_the_decimal_range_is_an_answer_a_read_cannot_read() -> None:
    made, _ = broker(Reply(200, b"[%s]" % HUGE_COPY))
    with pytest.raises(BrokerUnavailable):
        made.open_orders()


@pytest.mark.parametrize("status", [200, 422])
def test_whatever_reading_a_submits_answer_raises_its_bytes_are_kept(status, monkeypatch) -> None:
    def fails(body: bytes) -> object:
        raise LookupError

    monkeypatch.setattr(alpaca, "_json", fails)
    ack = told(Reply(status, b"{}"), intent())
    assert (ack.outcome, ack.raw) == (Outcome.MAY_HOLD, b"{}")


@pytest.mark.parametrize("status", [400, 403, 422])
@pytest.mark.parametrize(
    "said",
    [
        {"message": f"order {intent().client_order_id} already exists"},
        {"message": "duplicate", "code": intent().client_order_id},
        {"message": "duplicate", "code": [{"id": intent().client_order_id}]},
        {"message": "duplicate", "code": {"client_order_id": None}},
    ],
    ids=["its value in the message", "its value beside it", "its value nested", "its field"],
)
def test_a_refusal_that_names_the_orders_id_anywhere_leaves_it_in_doubt(status, said) -> None:
    ack = told(Reply(status, body(said)), intent())
    assert ack.outcome is Outcome.MAY_HOLD


def test_a_copy_beside_any_success_is_accepted() -> None:
    ack = told(Reply(202, body(an_order())), intent())
    assert ack.outcome is Outcome.ACCEPTED and ack.order is not None


def test_a_row_with_an_odd_type_or_time_leaves_the_other_open_orders_listed() -> None:
    """The kill switch cancels from this list, so one row must not fail it."""
    late = {**an_order(2), "submitted_at": "9999-12-31T23:59:59-14:00"}
    odd = [{**an_order(3), "type": []}, {**an_order(4), "time_in_force": {}}]
    made, _ = broker(Reply(200, body([an_order(1), late, *odd])))
    read = made.open_orders()
    assert [o.broker_order_id for o in read.orders] == [uuid(1), uuid(3), uuid(4)]
    assert [o.type for o in read.orders[1:]] == [None, None] and not read.whole


def told(reply: Reply, sent: OrderIntent) -> Ack:
    """What the adapter tells the platform of a submit Alpaca answered with `reply`."""
    made, _ = broker(reply)
    return made.submit(sent)


@pytest.mark.parametrize(
    "error",
    [requests.exceptions.ConnectTimeout(), refused_connect(), unresolved()],
    ids=["connect-timeout", "refused", "unresolved"],
)
def test_only_a_failure_at_the_connect_step_is_not_sent(error) -> None:
    made, script = broker(error)
    ack = made.submit(intent())
    assert (ack.outcome, ack.raw, len(script.asked)) == (Outcome.NOT_SENT, b"", 1)


@pytest.mark.parametrize(
    "error",
    [
        requests.exceptions.ReadTimeout(),
        reset(),
        # A pipe broken, a connection aborted or a write timed out, after the request left.
        reset(BrokenPipeError(32, "broken pipe")),
        reset(ConnectionAbortedError(53, "aborted")),
        reset(TimeoutError("timed out")),
        alpaca.AnswerTooLong(),
        RuntimeError("x"),
    ],
    ids=["read-timeout", "reset", "broken-pipe", "aborted", "write-timeout", "too-long", "other"],
)
def test_any_other_failure_of_a_submit_raises_and_holds_no_word_of_its(error) -> None:
    made, script = broker(error)
    with pytest.raises(BrokerUnavailable) as raised:
        made.submit(intent())
    assert raised.value.call == "send_order" and raised.value.error == type(error).__name__
    # Raised after its handler, so the failed request, whose headers hold the key, is not chained.
    assert raised.value.__cause__ is None and raised.value.__context__ is None
    assert len(script.asked) == 1


@pytest.mark.parametrize(
    "error",
    [requests.exceptions.ReadTimeout(), reset(), refused_connect()],
    ids=["read-timeout", "reset", "refused"],
)
@pytest.mark.parametrize(
    "call", ["account", "positions", "lookup", "clock", "open_orders", "orders", "fills"]
)
def test_a_read_that_fails_raises_and_chains_nothing(error, call) -> None:
    """A read raises after its handler, as a submit does, so no failed request is chained."""
    made, script = broker(error)
    args = {"lookup": ["mine"], "orders": [AT], "fills": [AT]}.get(call, [])
    with pytest.raises(BrokerUnavailable) as raised:
        getattr(made, call)(*args)
    assert raised.value.error == type(error).__name__
    assert raised.value.__cause__ is None and raised.value.__context__ is None
    assert len(script.asked) == 1


def test_an_answer_that_cannot_be_decoded_chains_no_part_of_its_body() -> None:
    made, _ = broker(Reply(200, b'{"account_number": "PA0000"'))
    with pytest.raises(BrokerUnavailable, match="Unreadable") as raised:
        made.account()
    chained: list[BaseException] = []
    one: BaseException | None = raised.value
    while one is not None and len(chained) < 8:
        chained.append(one)
        one = one.__cause__ or one.__context__
    assert all(not isinstance(e, ValueError) for e in chained)
    assert all("PA0000" not in repr(vars(e)) for e in chained)


# Cancel and lookup


def test_a_cancel_answered_204_is_pending_with_the_id_it_asked_for() -> None:
    made, script = broker(Reply(204, b""))
    ack = made.cancel(uuid(7))
    assert (script.asked[0]["method"], script.asked[0]["url"]) == (
        "DELETE",
        f"{BASE}/v2/orders/{uuid(7)}",
    )
    assert (ack.outcome, ack.broker_order_id, ack.order, ack.raw) == (
        Outcome.ACCEPTED,
        uuid(7),
        None,
        b"",
    )


@pytest.mark.parametrize(
    ("reply", "outcome"),
    [
        (Reply(422, body(an_error(42210000, "order is not cancelable"))), Outcome.REJECTED),
        (Reply(403, body(an_error(40310000, "forbidden"))), Outcome.REJECTED),
        # Only a submit reads a refusal naming the client order id, or one it cannot read,
        # as a repeated id.
        (Reply(422, body(an_error(40010001, "client_order_id must be unique"))), Outcome.REJECTED),
        (Reply(422, b"<html>not json</html>"), Outcome.REJECTED),
        (Reply(400, body(an_error(40010000, "bad request"))), Outcome.UNKNOWN),
        (Reply(401, body(an_error(40110000, "request is not authorized"))), Outcome.UNKNOWN),
        (Reply(404, body(an_error(40410000, "order not found"))), Outcome.NOT_FOUND),
        (Reply(429, b""), Outcome.UNKNOWN),
        (Reply(500, b""), Outcome.UNKNOWN),
        (Reply(200, b"not json"), Outcome.UNKNOWN),
        (Reply(200, b""), Outcome.ACCEPTED),
    ],
    ids=lambda v: f"{v.status}-{len(v.body)}" if isinstance(v, Reply) else str(v),
)
def test_each_answer_to_a_cancel_is_one_outcome_after_one_request(reply, outcome) -> None:
    made, script = broker(reply)
    assert made.cancel(uuid(7)).outcome is outcome and len(script.asked) == 1


def test_a_cancel_answered_200_with_a_copy_is_accepted_with_that_copy() -> None:
    copy = body(an_order(7, status="pending_cancel"))
    made, _ = broker(Reply(200, copy))
    ack = made.cancel(uuid(7))
    assert (ack.outcome, ack.broker_order_id, ack.raw) == (Outcome.ACCEPTED, uuid(7), copy)
    assert ack.order is not None and ack.order.state is BrokerState.PENDING_CANCEL


def test_a_cancel_reset_raises_and_one_refused_is_not_sent() -> None:
    made, _ = broker(reset(), refused_connect())
    with pytest.raises(BrokerUnavailable):
        made.cancel(uuid(7))
    assert made.cancel(uuid(7)).outcome is Outcome.NOT_SENT


def test_an_id_that_could_climb_to_another_path_is_never_sent() -> None:
    made, script = broker(Reply(204, b""))
    with pytest.raises(BrokerUnavailable, match="ValueError"):
        made.cancel("a/../../positions")
    assert script.asked == []


def test_a_lookup_answers_the_copy_no_such_order_or_raises() -> None:
    made, script = broker(
        Reply(200, body(an_order(status="filled", filled="4"))),
        Reply(404, body(an_error(40410000, "order not found"))),
        Reply(500, b""),
        Reply(403, body(an_error(40310000, "forbidden"))),
        Reply(422, body(an_error(42210000, "unprocessable"))),
        Reply(400, body(an_error(40010000, "bad request"))),
        Reply(401, body(an_error(40110000, "unauthorized"))),
    )
    found = made.lookup(uuid(1))
    assert found.outcome is Outcome.ACCEPTED and found.order is not None
    assert (found.order.state, found.order.filled) == (BrokerState.FILLED, 4)
    assert made.lookup(uuid(2)).outcome is Outcome.NOT_FOUND
    with pytest.raises(BrokerUnavailable, match="ServerFailed"):
        made.lookup(uuid(3))
    # A refusal is never read as no such order.
    assert made.lookup(uuid(4)).outcome is Outcome.REJECTED
    assert made.lookup(uuid(5)).outcome is Outcome.REJECTED
    # A 400 and a 401 are not refusals of the order, so a lookup raises on them.
    with pytest.raises(BrokerUnavailable, match="Refused"):
        made.lookup(uuid(6))
    with pytest.raises(BrokerUnavailable, match="Unauthorized"):
        made.lookup(uuid(7))
    assert [a["method"] for a in script.asked] == ["GET"] * 7


@pytest.mark.parametrize(
    ("status", "state"),
    [
        ("new", BrokerState.WORKING),
        ("partially_filled", BrokerState.WORKING),
        ("pending_cancel", BrokerState.PENDING_CANCEL),
        ("canceled", BrokerState.CANCELLED),
        ("expired", BrokerState.EXPIRED),
        ("rejected", BrokerState.REJECTED),
        ("done_for_day", BrokerState.UNKNOWN),
        ("held", BrokerState.UNKNOWN),
        ("replaced", BrokerState.UNKNOWN),
    ],
)
def test_each_status_maps_to_one_state(status, state) -> None:
    made, _ = broker(Reply(200, body(an_order(status=status))))
    assert made.lookup(uuid(1)).order.state is state  # type: ignore[union-attr]


@pytest.mark.parametrize(("side", "sign"), [("buy", 1), ("sell", -1), ("sell_short", -1)])
def test_an_orders_side_sets_the_sign_of_its_qty_and_filled(side, sign) -> None:
    made, _ = broker(Reply(200, body(an_order(side=side, qty="3", filled="2"))))
    copy = made.lookup(uuid(1)).order
    assert copy is not None and (copy.qty, copy.filled) == (3 * sign, 2 * sign)


def test_an_order_whose_side_the_adapter_cannot_read_is_an_unknown_copy() -> None:
    made, _ = broker(Reply(200, body(an_order(side="buy_to_cover"))))
    found = made.lookup(uuid(1))
    assert (found.outcome, found.order) == (Outcome.UNKNOWN, None)


def test_an_order_of_another_pair_has_no_type_or_time_in_force() -> None:
    made, _ = broker(Reply(200, body(an_order(kind="limit", until="gtc", side="sell"))))
    copy = made.lookup(uuid(1)).order
    assert copy is not None and (copy.type, copy.time_in_force, copy.qty) == (None, None, -4)


# The lists


def test_the_order_list_pages_by_after_and_then_by_the_last_orders_id() -> None:
    since = datetime(2026, 12, 3, 20, 40, 0, 500000, tzinfo=UTC)
    first = [an_order(n, f"o-{n}", submitted="2026-12-03T20:40:00.5Z") for n in range(ORDER_PAGE)]
    # Alpaca's `after` asks from a second early, and the row before `since` is dropped.
    first[0] = an_order(0, "early", submitted="2026-12-03T20:40:00.4999999Z")
    second = [an_order(ORDER_PAGE + 1, "last", submitted="2026-12-03T20:41:00Z")]
    made, script = broker(Reply(200, body(first)), Reply(200, body(second)))
    found = made.orders(since)
    one, two = (a["params"] for a in script.asked)
    assert one == {
        "status": "all",
        "after": "2026-12-03T20:39:59Z",
        "direction": "asc",
        "limit": "500",
        "nested": "false",
    }
    assert two == {
        "status": "all",
        "after_order_id": uuid(ORDER_PAGE - 1),
        "direction": "asc",
        "limit": "500",
        "nested": "false",
    }
    assert found.whole and len(found.received) == 2
    assert [o.client_order_id for o in found.orders][0] == "o-1"
    assert len(found.orders) == ORDER_PAGE
    assert found.received[1].body == body(second)


def test_a_smaller_page_asks_for_that_many_rows_and_reads_every_page() -> None:
    """A contract-suite run reads with small pages, so the paging is measured on few rows."""
    orders = [an_order(1, "o-1"), an_order(2, "o-2")], [an_order(3, "o-3")]
    records = [a_record(1, "DIV", "1"), a_record(2, "FEE", "-1")], [a_record(3, "INT", "1")]
    script = Script(*(Reply(200, body(page)) for page in (*orders, *records)))
    made = AlpacaBroker(
        ACCOUNT, KEY_ID, SECRET, BASE, Clock(AT), transport=script, order_page=2, record_page=2
    )
    assert [o.client_order_id for o in made.orders(AT).orders] == ["o-1", "o-2", "o-3"]
    assert len(made.activities(AT).records) == 3
    asked = [a["params"] for a in script.asked]
    assert [one.get("limit") for one in asked[:2]] == ["2", "2"]
    assert [one.get("page_size") for one in asked[2:]] == ["2", "2"]


@pytest.mark.parametrize(
    "pages", [(1, 1), (ORDER_PAGE, RECORD_PAGE)], ids=["one row", "the most Alpaca serves"]
)
def test_a_page_at_either_end_of_what_alpaca_serves_is_taken(pages) -> None:
    # One row a page is what the contract suite's `pages` step asks for unless told otherwise.
    order_page, record_page = pages
    AlpacaBroker(
        ACCOUNT, KEY_ID, SECRET, BASE, Clock(AT), order_page=order_page, record_page=record_page
    )


@pytest.mark.parametrize(
    "pages",
    [(0, RECORD_PAGE), (ORDER_PAGE + 1, RECORD_PAGE), (ORDER_PAGE, 0), (1, RECORD_PAGE + 1)],
)
def test_a_page_outside_what_alpaca_serves_is_refused(pages) -> None:
    order_page, record_page = pages
    with pytest.raises(ValueError, match="a page holds"):
        AlpacaBroker(
            ACCOUNT, KEY_ID, SECRET, BASE, Clock(AT), order_page=order_page, record_page=record_page
        )


@pytest.mark.parametrize("readable", [True, False])
@pytest.mark.parametrize("call", ["open_orders", "orders", "fills", "activities", "positions"])
def test_an_answer_past_the_read_limit_fails_the_read_whatever_the_transport(
    monkeypatch, call, readable
) -> None:
    """The client refuses it as `RequestsTransport` does, so no test reads what paper never can."""
    rows = {
        "fills": [a_fill(1)],
        "activities": [a_record(1, "DIV", "1")],
        "positions": [{"symbol": "GLD", "qty": "4", "side": "long"}],
    }.get(call, [an_order(1)])
    answer = body(rows) if readable else b"x" * 11
    monkeypatch.setattr(alpaca, "READ_LIMIT", 10)
    made, script = broker(Reply(200, answer), Reply(200, answer))
    with pytest.raises(BrokerUnavailable, match="AnswerTooLong"):
        getattr(made, call)(*([] if call in ("open_orders", "positions") else [AT]))
    assert len(script.asked) == 1


@pytest.mark.parametrize("call", ["submit", "cancel"])
def test_a_submit_or_a_cancel_answered_past_the_read_limit_is_in_doubt(monkeypatch, call) -> None:
    monkeypatch.setattr(alpaca, "READ_LIMIT", 10)
    made, _ = broker(Reply(200, body(an_order(client=intent().client_order_id))))
    with pytest.raises(BrokerUnavailable, match="AnswerTooLong"):
        made.submit(intent()) if call == "submit" else made.cancel(uuid(7))


@pytest.mark.parametrize("call", ["open_orders", "account", "positions", "clock"])
def test_an_answer_nested_too_deep_to_decode_is_unreadable(call) -> None:
    made, _ = broker(Reply(200, b"[" * 100_000 + b"]" * 100_000))
    with pytest.raises(BrokerUnavailable, match="Unreadable"):
        getattr(made, call)()


@pytest.mark.parametrize(
    "qty",
    ["1e999999999", "1e-999999999", "1" * 39, "1e31", "1e-31", "1_000", "+5", " 5", "\u0663"],
)
def test_a_number_no_account_holds_is_unreadable(qty) -> None:
    """The adapter reads a number as `core.from_received` does, so it refuses what that refuses."""
    answer = body(an_order(client=intent().client_order_id, qty=qty))
    made, _ = broker(Reply(200, answer), Reply(200, answer), Reply(200, body([an_order(qty=qty)])))
    submitted = made.submit(intent())
    assert (submitted.outcome, submitted.raw) == (Outcome.MAY_HOLD, answer)
    assert made.lookup(uuid(1)).outcome is Outcome.UNKNOWN
    with pytest.raises(BrokerUnavailable, match="Unreadable"):
        made.orders(AT - timedelta(days=1))


@pytest.mark.parametrize("qty", ["1" * 31 + "." + "1" * 7, "1e30", "1e-30"])
def test_a_number_at_the_platform_s_bounds_reads_unrounded_on_either_side(qty) -> None:
    """Python's decimal context holds 28 digits, so a sign worked out by arithmetic would round."""
    position = {"symbol": "GLD", "qty": qty, "side": "short"}
    made, _ = broker(
        Reply(200, body(an_order(qty=qty, side="sell", filled=qty))),
        Reply(200, body([a_fill(RECORD_PAGE + 1, "sell", qty)])),
        Reply(200, body([position])),
    )
    order = made.lookup(uuid(1)).order
    negated = Decimal("-" + qty)
    assert (order.qty, order.filled) == (negated, negated)  # type: ignore[union-attr]
    assert made.fills(AT - timedelta(days=1)).fills[0].qty == negated
    assert made.positions().positions == {"GLD": negated}


@pytest.mark.parametrize("field", ["id", "symbol", "status", "side"])
def test_an_order_with_an_empty_field_is_an_unknown_copy_or_fails_the_list(field) -> None:
    made, _ = broker(Reply(200, body(an_order() | {field: ""})))
    assert made.lookup(uuid(1)).outcome is Outcome.UNKNOWN
    made, _ = broker(Reply(200, body([an_order() | {field: ""}])))
    with pytest.raises(BrokerUnavailable, match="Unreadable"):
        made.orders(AT - timedelta(days=1))


@pytest.mark.parametrize("second", ["readable", "repeats an id", "not json", "too long alone"])
@pytest.mark.parametrize("call", ["open_orders", "fills", "activities"])
def test_a_list_drops_the_page_that_passes_the_read_limit_unread(monkeypatch, call, second) -> None:
    """What a list keeps stays within the limit, and the rows before it still count."""
    if call == "open_orders":
        first = [an_order(n, f"o-{n}") for n in range(ORDER_PAGE)]
        rows = {"readable": [an_order(ORDER_PAGE + 1, "late")], "repeats an id": first[-1:]}
    elif call == "fills":
        first = [a_fill(n) for n in range(RECORD_PAGE)]
        rows = {"readable": [a_fill(RECORD_PAGE + 1)], "repeats an id": first[-1:]}
    else:
        first = [a_record(n, "DIV", "1") for n in range(RECORD_PAGE)]
        rows = {"readable": [a_record(RECORD_PAGE + 1, "DIV", "1")], "repeats an id": first[-1:]}
    if second == "not json":
        later = b"<html>" * 50
    elif second == "too long alone":
        later = b"x" * (len(body(first)) + 2)
    else:
        later = body(rows[second])
    monkeypatch.setattr(alpaca, "READ_LIMIT", len(body(first)) + 1)
    made, script = broker(Reply(200, body(first)), Reply(200, later))
    found = getattr(made, call)(*([] if call == "open_orders" else [AT - timedelta(days=1)]))
    assert found.whole is False and len(script.asked) == 2
    assert [page.body for page in found.received] == [body(first)]
    held = {"open_orders": "orders", "fills": "fills", "activities": "records"}[call]
    assert len(getattr(found, held)) == len(first)


@pytest.mark.parametrize("call", ["open_orders", "fills", "activities"])
@pytest.mark.parametrize("limit", [-1, 0, 1])
def test_a_list_reads_whole_up_to_the_read_limit_and_no_further(monkeypatch, limit, call) -> None:
    """Two pages whose sizes add up to the limit read whole, and one byte less drops the second."""
    if call == "open_orders":
        first = [an_order(n, f"o-{n}") for n in range(ORDER_PAGE)]
        second = [an_order(ORDER_PAGE + 1, "late")]
    elif call == "fills":
        first = [a_fill(n) for n in range(RECORD_PAGE)]
        second = [a_fill(RECORD_PAGE + 1)]
    else:
        first = [a_record(n, "DIV", "1") for n in range(RECORD_PAGE)]
        second = [a_record(RECORD_PAGE + 1, "DIV", "1")]
    monkeypatch.setattr(alpaca, "READ_LIMIT", len(body(first)) + len(body(second)) + limit)
    made, _ = broker(Reply(200, body(first)), Reply(200, body(second)))
    found = getattr(made, call)(*([] if call == "open_orders" else [AT - timedelta(days=1)]))
    assert found.whole is (limit >= 0)
    assert len(found.received) == (1 if limit < 0 else 2)


@pytest.mark.parametrize("call", ["open_orders", "fills"])
def test_a_page_that_repeats_an_id_ends_the_list_not_whole(call) -> None:
    if call == "open_orders":
        first = [an_order(n, f"o-{n}") for n in range(ORDER_PAGE)]
        second = [an_order(ORDER_PAGE - 1, f"o-{ORDER_PAGE - 1}"), an_order(ORDER_PAGE + 1)]
    else:
        first = [a_fill(n) for n in range(RECORD_PAGE)]
        second = [a_fill(RECORD_PAGE - 1), a_fill(RECORD_PAGE + 1)]
    made, script = broker(Reply(200, body(first)), Reply(200, body(second)))
    found = getattr(made, call)(*([] if call == "open_orders" else [AT - timedelta(days=1)]))
    assert found.whole is False and len(script.asked) == 2
    # The page is kept as it came, so every row it lists reaches the kill switch's cancels.
    assert [page.body for page in found.received] == [body(first), body(second)]


@pytest.mark.parametrize("call", ["orders", "activities"])
def test_a_page_that_repeats_an_id_keeps_it_twice_in_the_rows_the_contract_suite_compares(
    call,
) -> None:
    """A list whose later page repeats an id keeps the id twice in its rows and is not whole.

    The contract suite's paging step reads an id twice in a list's rows as a difference.
    """
    if call == "orders":
        first, second = [an_order(1, "o-1"), an_order(2, "o-2")], [an_order(2, "o-2"), an_order(3)]
    else:
        first = [a_record(1, "DIV", "1"), a_record(2, "FEE", "-1")]
        second = [a_record(2, "FEE", "-1"), a_record(3, "INT", "1")]
    script = Script(Reply(200, body(first)), Reply(200, body(second)))
    made = AlpacaBroker(
        ACCOUNT, KEY_ID, SECRET, BASE, Clock(AT), transport=script, order_page=2, record_page=2
    )
    found = getattr(made, call)(AT)
    ids = (
        [o.broker_order_id for o in found.orders]
        if call == "orders"
        else [r.record_id for r in found.records]
    )
    assert found.whole is False and len(ids) == 4 and ids[1] == ids[2]


@pytest.mark.parametrize("call", ["open_orders", "fills"])
def test_a_page_that_repeats_an_id_of_its_own_ends_the_list_not_whole(call) -> None:
    if call == "open_orders":
        page = [an_order(1, "o-1"), an_order(2), an_order(1, "o-1")]
    else:
        page = [a_fill(1), a_fill(2), a_fill(1)]
    made, script = broker(Reply(200, body(page)))
    found = getattr(made, call)(*([] if call == "open_orders" else [AT - timedelta(days=1)]))
    assert found.whole is False and len(script.asked) == 1
    assert [page.body for page in found.received] == [body(page)]


def test_the_open_orders_keep_each_row_they_can_read_and_end_not_whole() -> None:
    """An order placed in dollars has no qty, and the kill switch still cancels the rest."""
    dollars = an_order(2, "in-dollars") | {"qty": None, "notional": "100"}
    made, _ = broker(Reply(200, body([an_order(1, "o-1"), dollars, an_order(3, "o-3")])))
    found = made.open_orders()
    assert found.whole is False
    assert [o.client_order_id for o in found.orders] == ["o-1", "o-3"]


@pytest.mark.parametrize("row", [{"qty": "1"}, "an order"])
def test_the_open_orders_fail_on_a_row_whose_id_they_cannot_read(row) -> None:
    made, _ = broker(Reply(200, body([an_order(1, "o-1"), row, an_order(3, "o-3")])))
    with pytest.raises(BrokerUnavailable, match="Unreadable"):
        made.open_orders()


def test_the_orders_since_fail_on_a_row_they_cannot_read() -> None:
    dollars = an_order(2, "in-dollars") | {"qty": None, "notional": "100"}
    made, _ = broker(Reply(200, body([an_order(1, "o-1"), dollars])))
    with pytest.raises(BrokerUnavailable, match="Unreadable"):
        made.orders(AT - timedelta(days=1))


def test_a_list_that_fails_on_any_page_raises() -> None:
    page = [an_order(n) for n in range(ORDER_PAGE)]
    made, _ = broker(Reply(200, body(page)), Reply(429, b""))
    with pytest.raises(BrokerUnavailable, match="RateLimited"):
        made.open_orders()


@pytest.mark.parametrize(
    ("rows", "answer"),
    [((), Outcome.NOT_FOUND), (("mine",), Outcome.ACCEPTED), (("mine", "mine"), Outcome.SEVERAL)],
)
def test_find_order_pairs_rows_by_the_client_order_id(rows, answer) -> None:
    listed = [an_order(n, c) for n, c in enumerate(rows, start=1)] + [an_order(9, "another")]
    made, _ = broker(Reply(200, body(listed)))
    wanted = OrderIntent("mine", "s", GLD, D(4), OrderType.MARKET_ON_CLOSE, TimeInForce.CLS)
    found = made.find_order(wanted, AT - timedelta(hours=1), frozenset())  # type: ignore[arg-type]
    assert (found.answer, len(found.rows), found.whole_list) == (answer, len(rows), True)
    assert found.raw == body(listed)


def test_positions_cash_and_the_clock() -> None:
    held = [
        _made("position", {"asset_id": uuid(5), "symbol": "GLD", "exchange": "ARCA"})
        | {"asset_class": "us_equity", "qty": "4", "side": "long"},
        {"asset_id": uuid(6), "symbol": "USO", "exchange": "ARCA", "asset_class": "us_equity"}
        | {"qty": "-3", "side": "short"},
        # A short whose quantity Alpaca does not sign reads short all the same.
        {"asset_id": uuid(7), "symbol": "SLV", "exchange": "ARCA", "asset_class": "us_equity"}
        | {"qty": "3", "side": "short"},
    ]
    account = _made("account", {"id": uuid(8), "status": "ACTIVE", "currency": "USD"})
    clock = _made("clock", {"timestamp": "2026-12-03T15:40:00.123456789-05:00", "is_open": True})
    made, script = broker(
        Reply(200, body(held)),
        Reply(200, body(account | {"cash": "100000.25"})),
        Reply(200, body(clock)),
    )
    assert made.positions().positions == {"GLD": 4, "USO": -3, "SLV": -3}
    assert made.account().cash == D("100000.25")
    read = made.clock()
    assert read.at == datetime(2026, 12, 3, 20, 40, 0, 123456, tzinfo=UTC)
    assert (read.asked_at, read.round_trip_us, read.offset_us) == (AT, 0, 123456)
    assert [page.body for page in read.received] == [body(clock)] and read.whole
    assert [a["url"] for a in script.asked] == [
        f"{BASE}/v2/positions",
        f"{BASE}/v2/account",
        f"{BASE}/v2/clock",
    ]


def test_the_clocks_read_takes_its_round_trip_from_the_monotonic_clock() -> None:
    """The wall clock does not move here, so only the monotonic reading gives the 0.3 seconds."""
    clock = Clock(AT)
    page = _made("clock", {"timestamp": "2026-12-03T15:40:01-05:00", "is_open": True})
    made, _ = broker(stepping(clock, 0.3, Reply(200, body(page))), clock=clock)
    read = made.clock()
    assert (read.asked_at, read.round_trip_us) == (AT, 300_000)
    assert read.offset_us == 1_000_000 - 150_000


def test_the_clocks_read_takes_the_platforms_time_before_the_request() -> None:
    """Both clocks move 3 seconds during the request, so a time read after it is 3 seconds late.

    The window then starts at the platform's time before the request, and the
    broker's answer 1 second into a 3-second round trip passes with an offset of
    1 second less half the trip.
    """
    clock = Clock(AT)
    page = _made("clock", {"timestamp": "2026-12-03T15:40:01-05:00", "is_open": True})

    def answer(asked: dict[str, object]) -> Reply:
        clock.elapsed += 3.0
        clock.at = AT + timedelta(seconds=3)
        return Reply(200, body(page))

    made, _ = broker(answer, clock=clock)
    read = made.clock()
    assert (read.asked_at, read.round_trip_us) == (AT, 3_000_000)
    assert read.offset_us == 1_000_000 - 1_500_000
    assert broker_clock_fault(read) is None


@pytest.mark.parametrize("answer", [{"is_open": True}, {"timestamp": "noon"}, []])
def test_a_clock_alpaca_did_not_give_fails_the_read(answer) -> None:
    made, _ = broker(Reply(200, body(answer)))
    with pytest.raises(BrokerUnavailable, match="clock"):
        made.clock()


@pytest.mark.parametrize(
    "rows",
    [
        [{"symbol": "GLD", "qty": "4", "side": "short_and_long"}],
        [{"symbol": "GLD", "qty": "-4", "side": "long"}],
        [
            {"symbol": "GLD", "qty": "4", "side": "long"},
            {"symbol": "GLD", "qty": "1", "side": "long"},
        ],
        [{"symbol": "GLD", "side": "long"}],
        {"symbol": "GLD"},
    ],
)
def test_a_position_the_adapter_cannot_read_fails_the_read(rows) -> None:
    made, _ = broker(Reply(200, body(rows)))
    with pytest.raises(BrokerUnavailable, match="Unreadable"):
        made.positions()


@pytest.mark.parametrize("cash", ["NaN", "Infinity", "-Infinity", None, "ten"])
def test_cash_the_adapter_cannot_read_fails_the_read(cash) -> None:
    account = _made("account", {"id": uuid(8), "status": "ACTIVE", "currency": "USD"})
    made, _ = broker(Reply(200, body(account | {"cash": cash})))
    with pytest.raises(BrokerUnavailable, match="Unreadable"):
        made.account()


@pytest.mark.parametrize("status", [401, 403])
def test_a_key_alpaca_refuses_fails_the_read_it_meets(status) -> None:
    """A key refused at recover's first read surfaces as that read's halt (#153)."""
    made, _ = broker(Reply(status, body(an_error(40110000, "request is not authorized"))))
    with pytest.raises(BrokerUnavailable) as raised:
        made.account()
    assert raised.value.call == "account"
    # A 401 names the key itself, so its halt says so (#153).
    assert raised.value.error == ("Unauthorized" if status == 401 else "Refused")
    assert raised.value.__cause__ is None and raised.value.__context__ is None


def test_fills_page_by_token_and_keep_each_fill_since() -> None:
    since = datetime(2026, 12, 3, 21, 0, tzinfo=UTC)
    first = [a_fill(n, at="2026-12-03T21:00:00Z") for n in range(RECORD_PAGE)]
    first[0] = a_fill(0, at="2026-12-03T20:59:59.9Z")
    second = [a_fill(RECORD_PAGE + 1, side="sell", qty="1.0000000001", price="12.12345")]
    made, script = broker(Reply(200, body(first)), Reply(200, body(second)))
    found = made.fills(since)
    one, two = (a["params"] for a in script.asked)
    assert script.asked[0]["url"] == f"{BASE}/v2/account/activities/FILL"
    assert one == {"after": "2026-12-03T20:59:59Z", "direction": "asc", "page_size": "100"}
    assert two == one | {"page_token": first[-1]["id"]}
    assert len(found.fills) == RECORD_PAGE and found.whole
    last = found.fills[-1]
    assert (last.qty, last.price, last.excess_places) == (
        D("-1.0000000001"),
        D("12.12345"),
        ("qty", "price"),
    )
    assert (last.basis, last.client_order_id, last.broker_order_id) == (None, None, uuid(1))
    assert last.at_text == "2026-12-03T21:00:00.123456789Z"


@pytest.mark.parametrize(("side", "sign"), [("buy", 1), ("sell", -1), ("sell_short", -1)])
def test_a_fills_side_sets_the_sign_of_its_qty(side, sign) -> None:
    made, _ = broker(Reply(200, body([a_fill(1, side=side, qty="3")])))
    (fill,) = made.fills(AT).fills
    assert fill.qty == 3 * sign


@pytest.mark.parametrize(
    ("call", "row"),
    [
        ("fills", a_fill(1) | {"activity_type": "DIV"}),
        ("fills", a_fill(1, side="buy_to_cover")),
        ("activities", a_record(1, "FILL", "1")),
    ],
    ids=["fills-a-dividend", "fills-an-unknown-side", "activities-a-fill"],
)
def test_a_row_of_another_kind_fails_the_read(call, row) -> None:
    """A fill read refuses any other activity, and a record read refuses a fill."""
    made, _ = broker(Reply(200, body([row])))
    with pytest.raises(BrokerUnavailable, match="Unreadable"):
        getattr(made, call)(AT)


def test_records_map_alpacas_types_and_keep_the_page_whole() -> None:
    rows = [a_record(1, "DIV", "1.25"), a_record(2, "FEE", "-0.01"), a_record(3, "JNLC", "5")]
    rows += [a_record(4, "INT", "0.5"), a_record(5, "CSD", "100"), a_record(6, "CSW", "-1")]
    rows += [a_record(7, "CFEE", "-0.02")]
    made, script = broker(Reply(200, body(rows)))
    found = made.activities(AT)
    assert script.asked[0]["params"]["category"] == "non_trade_activity"
    assert [r.kind for r in found.records] == [
        RecordKind.DIVIDEND,
        RecordKind.FEE,
        RecordKind.OTHER,
        RecordKind.INTEREST,
        RecordKind.DEPOSIT,
        RecordKind.WITHDRAWAL,
        RecordKind.FEE,
    ]
    assert found.records[0].at == datetime(2026, 12, 3, tzinfo=UTC)
    assert found.received[0].body == body(rows) and b"JNLC" in found.received[0].body


def test_a_record_dated_with_a_time_keeps_that_time() -> None:
    row = a_record(1, "DIV", "1.25") | {"date": "2026-12-03T10:00:00.5-05:00"}
    made, _ = broker(Reply(200, body([row])))
    (record,) = made.activities(AT).records
    assert record.at == datetime(2026, 12, 3, 15, 0, 0, 500000, tzinfo=UTC)


# What the adapter never sends


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("DELETE", "/positions"),
        ("DELETE", "/positions/GLD"),
        ("DELETE", "/orders"),
        ("PATCH", "/orders/abc"),
        ("PATCH", "/account/configurations"),
        ("POST", "/account/configurations"),
        ("POST", "/wallets/whitelists"),
        ("DELETE", "/wallets/whitelists/abc"),
        ("POST", "/wallets/transfers"),
        ("GET", "/wallets/transfers"),
    ],
)
def test_a_call_outside_the_list_is_refused_before_anything_is_sent(method, path) -> None:
    made, script = broker(Reply(200, b"{}"))
    with pytest.raises(ValueError, match="no .* call"):
        made._client._request(method, path)
    assert script.asked == []


# The real transport, with the network answered in memory


class Answering(HTTPAdapter):
    """A `requests` adapter that answers each send in memory and counts them."""

    def __init__(self, answer: Callable[[requests.PreparedRequest], requests.Response]) -> None:
        super().__init__(max_retries=0)
        self.answer = answer
        self.sent: list[requests.PreparedRequest] = []

    def send(self, request, **kwargs):  # type: ignore[override]
        self.sent.append(request)
        self.kwargs = kwargs
        return self.answer(request)


def response(status: int, content: bytes = b"", location: str | None = None):
    def make(request: requests.PreparedRequest) -> requests.Response:
        listed(request.url or "", status, content)
        made = requests.Response()
        made.status_code, made._content, made.request = status, content, request
        made._content_consumed = True
        made.url = request.url or ""
        if location:
            made.headers["Location"] = location
        return made

    return make


def raising(error: BaseException):
    def make(request: requests.PreparedRequest) -> requests.Response:
        raise error

    return make


def real(answer) -> tuple[AlpacaBroker, Answering, RequestsTransport]:
    transport = RequestsTransport()
    adapter = Answering(answer)
    transport._session.mount("https://", adapter)
    made = AlpacaBroker(ACCOUNT, KEY_ID, SECRET, BASE, Clock(AT), transport=transport)
    return made, adapter, transport


@pytest.mark.parametrize(
    "answer",
    [
        response(429, body(an_error(42900000, "rate limit"))),
        response(504),
        raising(requests.exceptions.ReadTimeout()),
        raising(reset()),
    ],
    ids=["429", "504", "timeout", "reset"],
)
@pytest.mark.parametrize(
    "call", ["submit", "cancel", "lookup", "positions", "orders", "account", "fills"]
)
def test_each_call_makes_one_request_on_a_429_a_504_a_timeout_and_a_reset(answer, call) -> None:
    made, adapter, _ = real(answer)
    run = {
        "submit": lambda: made.submit(intent()),
        "cancel": lambda: made.cancel(uuid(1)),
        "lookup": lambda: made.lookup(uuid(1)),
        "positions": made.positions,
        "orders": lambda: made.orders(AT),
        "account": made.account,
        "fills": lambda: made.fills(AT),
    }[call]
    try:
        run()
    except BrokerUnavailable:
        pass
    assert len(adapter.sent) == 1


def test_the_transport_retries_nothing_at_the_connection_layer() -> None:
    """urllib3 resends a GET or a DELETE that fails to connect unless its retries are 0.

    The other tests mount their own adapter over the transport's, so this one
    reads the transport's own before anything replaces it.
    """
    transport = RequestsTransport()
    for scheme in ("https://", "http://"):
        retries = transport._session.get_adapter(f"{scheme}paper-api.example.test").max_retries
        held = (retries.total, retries.connect, retries.read, retries.redirect)
        assert held == (0, None, False, None)
        assert retries.status is None and not retries.status_forcelist


def test_the_transport_takes_nothing_from_the_environment_and_times_out(monkeypatch) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.test:3128")
    made, adapter, transport = real(response(200, b"[]"))
    made.positions()
    assert transport._session.trust_env is False
    assert adapter.kwargs["proxies"] in ({}, None) or not any(adapter.kwargs["proxies"].values())
    assert adapter.kwargs["timeout"] == (alpaca.CONNECT_TIMEOUT, alpaca.READ_TIMEOUT)
    # Streamed, so an answer past the read limit is never read whole into memory.
    assert adapter.kwargs["stream"] is True


def test_the_transport_stops_reading_an_answer_at_the_read_limit(monkeypatch) -> None:
    """Paper's own bound on memory, which the client's refusal after it would otherwise hide."""

    class Counted:
        """A stream of 64 MiB of bytes that counts what is read of it."""

        def __init__(self) -> None:
            self.read_bytes = 0
            self.closed = False

        def read(self, size: int = -1, **_: object) -> bytes:
            size = 1 << 20 if size is None or size < 0 else size
            left = (64 << 20) - self.read_bytes
            chunk = b"x" * min(size, left)
            self.read_bytes += len(chunk)
            return chunk

        def close(self) -> None:
            self.closed = True

    stream = Counted()

    def streamed(request: requests.PreparedRequest) -> requests.Response:
        made = requests.Response()
        made.status_code, made.raw, made.request = 200, stream, request
        made.url = request.url or ""
        return made

    made, _, _ = real(streamed)
    monkeypatch.setattr(alpaca, "READ_LIMIT", 1 << 20)
    with pytest.raises(BrokerUnavailable, match="AnswerTooLong"):
        made.positions()
    assert stream.read_bytes <= (1 << 20) + 65_536
    assert stream.closed


def test_the_transport_follows_no_redirect() -> None:
    made, adapter, _ = real(response(302, location="https://elsewhere.example.test/v2/orders"))
    assert made.submit(intent()).outcome is Outcome.UNKNOWN
    assert len(adapter.sent) == 1


def test_the_transport_keeps_the_bytes_and_refuses_an_answer_past_the_limit(monkeypatch) -> None:
    sent = b'[ {"symbol": "GLD", "qty": "4", "side": "long"} ]'
    made, _, _ = real(response(200, sent))
    assert made.positions().received[0].body == sent
    monkeypatch.setattr(alpaca, "READ_LIMIT", 8)
    with pytest.raises(BrokerUnavailable, match="AnswerTooLong"):
        made.positions()


def test_paper_s_transport_drops_a_later_page_too_long_on_its_own(monkeypatch) -> None:
    """The kill switch keeps the first page's rows through the transport paper runs."""
    first = body([an_order(n, f"o-{n}") for n in range(ORDER_PAGE)])
    pages = iter([response(200, first), response(200, b"x" * (len(first) + 1))])
    made, adapter, _ = real(lambda request: next(pages)(request))
    monkeypatch.setattr(alpaca, "READ_LIMIT", len(first))
    found = made.open_orders()
    assert (found.whole, len(found.orders), len(adapter.sent)) == (False, ORDER_PAGE, 2)


@pytest.mark.parametrize("past", [0, 1])
def test_the_transport_keeps_an_answer_of_the_limit_and_refuses_one_byte_more(
    monkeypatch, past
) -> None:
    sent = b'[ {"symbol": "GLD", "qty": "4", "side": "long"} ]'
    made, _, _ = real(response(200, sent))
    monkeypatch.setattr(alpaca, "READ_LIMIT", len(sent) - past)
    if past:
        with pytest.raises(BrokerUnavailable, match="AnswerTooLong"):
            made.positions()
    else:
        assert made.positions().received[0].body == sent


# The deadline on each call, on a scripted transport and a clock the test steps


def stepping(clock: Clock, seconds: float, reply: Reply) -> Callable[[dict[str, object]], Reply]:
    """An answer that takes `seconds` of the clock's monotonic time."""

    def answer(asked: dict[str, object]) -> Reply:
        clock.elapsed += seconds
        return reply

    return answer


def alpacas_time(clock: Clock) -> Callable[[dict[str, object]], Reply]:
    """Alpaca's answer to a read of its clock, which reads the platform's time as it is asked."""

    def answer(asked: dict[str, object]) -> Reply:
        return Reply(200, body({"timestamp": clock.now().isoformat(), "is_open": True}))

    return answer


def full_page(call: str, start: int = 0) -> list[dict[str, object]]:
    if call in ("open_orders", "orders", "find_order"):
        return [an_order(n, f"o-{n}") for n in range(start, start + ORDER_PAGE)]
    if call == "fills":
        return [a_fill(n) for n in range(start, start + RECORD_PAGE)]
    return [a_record(n, "DIV", "1") for n in range(start, start + RECORD_PAGE)]


PAGED = ("orders", "find_order", "open_orders", "fills", "activities")


def read(made: AlpacaBroker, call: str):
    since = AT - timedelta(days=1)
    if call == "open_orders":
        return made.open_orders()
    if call == "find_order":
        return made.find_order(order(1, 4, at=AT), since, None)
    return getattr(made, call)(since)


def whole(found) -> bool:
    return found.whole_list if isinstance(found, FoundOrder) else found.whole


def kept(found) -> list[bytes]:
    """The bodies of the pages a read kept, which `find_order` holds joined as its raw bytes."""
    return [found.raw] if isinstance(found, FoundOrder) else [p.body for p in found.received]


def test_the_deadline_sits_under_the_heartbeat_limit_and_the_lease_s_period() -> None:
    """One broker call ends inside the heartbeat limit and before a takeover can read the list.

    design.md quotes the 20 seconds and the 10 seconds it leaves for the
    lease's renewal before the call.
    """
    limit = inspect.signature(ReceiveLoop.__init__).parameters["heartbeat_limit"].default
    assert CALL_DEADLINE == 20.0
    assert CALL_DEADLINE + 10 <= limit
    assert CALL_DEADLINE < lease.PERIOD.total_seconds()
    assert CALL_DEADLINE + 15 <= (lease.PERIOD + lease.MARGIN).total_seconds()


@pytest.mark.parametrize("call", PAGED)
def test_every_request_of_a_call_shares_the_call_s_one_deadline(call) -> None:
    clock = Clock(AT)
    first, second = full_page(call), full_page(call, 1000)[:1]
    made, script = broker(
        stepping(clock, 5, Reply(200, body(first))),
        stepping(clock, 5, Reply(200, body(second))),
        clock=clock,
    )
    read(made, call)
    assert script.left == [CALL_DEADLINE, CALL_DEADLINE - 5]


@pytest.mark.parametrize(
    "call",
    [
        "submit",
        "cancel",
        "lookup",
        "positions",
        "account",
        "clock",
        "orders",
        "find_order",
        "open_orders",
        "fills",
        "activities",
    ],
)
def test_each_call_starts_a_deadline_of_its_own(call) -> None:
    clock = Clock(AT)
    answers = {
        "submit": Reply(200, body(an_order())),
        "cancel": Reply(204, b""),
        "lookup": Reply(200, body(an_order())),
        "positions": Reply(200, b"[]"),
        "account": Reply(200, body(_made("account", {"cash": "1"}))),
        "clock": Reply(200, body(_made("clock", {"timestamp": "2026-12-03T15:40:00-05:00"}))),
        "orders": Reply(200, b"[]"),
        "find_order": Reply(200, b"[]"),
        "open_orders": Reply(200, b"[]"),
        "fills": Reply(200, b"[]"),
        "activities": Reply(200, b"[]"),
    }
    made, script = broker(
        stepping(clock, CALL_DEADLINE + 1, answers[call]), answers[call], clock=clock
    )
    run = {
        "submit": lambda: made.submit(intent()),
        "cancel": lambda: made.cancel(uuid(1)),
        "lookup": lambda: made.lookup(uuid(1)),
    }.get(call) or (lambda: read(made, call) if call in PAGED else getattr(made, call)())
    run()
    run()
    assert script.left == [CALL_DEADLINE, CALL_DEADLINE]


@pytest.mark.parametrize("call", PAGED)
def test_a_paged_read_asks_for_no_page_once_its_deadline_has_passed(call) -> None:
    """The pages read before the deadline are kept, and the read is not whole."""
    clock = Clock(AT)
    first = full_page(call)
    made, script = broker(stepping(clock, CALL_DEADLINE, Reply(200, body(first))), clock=clock)
    found = read(made, call)
    assert len(script.asked) == 1 and whole(found) is False
    assert kept(found) == [body(first)]
    if call == "open_orders":
        assert len(found.orders) == ORDER_PAGE


@pytest.mark.parametrize("call", PAGED)
def test_a_later_page_the_deadline_cuts_short_is_dropped_and_a_first_fails_the_read(call) -> None:
    first = full_page(call)
    made, script = broker(Reply(200, body(first)), PastDeadline())
    found = read(made, call)
    assert len(script.asked) == 2 and whole(found) is False
    assert kept(found) == [body(first)]
    if call == "open_orders":
        assert len(found.orders) == ORDER_PAGE
    made, _ = broker(PastDeadline())
    with pytest.raises(BrokerUnavailable, match="PastDeadline"):
        read(made, call)


@pytest.mark.parametrize(
    "failure",
    [
        Reply(500, b""),
        Reply(401, body(an_error(40110000, "request is not authorized"))),
        Reply(302, b""),
        reset(),
        requests.exceptions.ReadTimeout(),
        requests.exceptions.ConnectTimeout(),
    ],
    ids=["500", "401", "302", "reset", "read-timeout", "connect-timeout"],
)
@pytest.mark.parametrize("call", ["open_orders", "fills"])
def test_a_later_page_that_fails_another_way_fails_the_read(call, failure) -> None:
    """Only the deadline and the read limit leave a read with the pages before them."""
    made, _ = broker(Reply(200, body(full_page(call))), failure)
    with pytest.raises(BrokerUnavailable):
        read(made, call)


@pytest.mark.parametrize("call", ["submit", "cancel"])
def test_a_submit_or_a_cancel_past_its_deadline_is_never_read_as_not_sent(call) -> None:
    made, _ = broker(PastDeadline())
    with pytest.raises(BrokerUnavailable, match="PastDeadline"):
        made.submit(intent()) if call == "submit" else made.cancel(uuid(1))


def test_find_order_reads_the_list_within_its_own_one_deadline(monkeypatch) -> None:
    made, _ = broker(Reply(200, b"[]"))
    started: list[float] = []
    start = made._start
    monkeypatch.setattr(made, "_start", lambda: started.append(1) or start())
    made.find_order(order(1, 4, at=AT), AT, None)
    assert started == [1]


def test_a_request_made_outside_any_call_finds_its_deadline_passed() -> None:
    made, script = broker(Reply(200, b"[]"))
    with pytest.raises(PastDeadline):
        made._client._request("GET", "/positions")
    assert script.asked == []


def test_a_request_waits_no_longer_than_the_deadline_whatever_the_clock_says() -> None:
    """A time left above the deadline is cut to it, and NaN reads as no time left.

    Rounding gives a time left a hair above the deadline on a clock that has not
    moved since the call began, and a faulty clock gives one of any size.
    """
    made, script = broker(*[Reply(200, b"[]")] * 4)
    made._client._left = lambda: float("nan")
    with pytest.raises(PastDeadline):
        made._client._request("GET", "/positions")
    assert script.asked == []
    for left in (1e-6, CALL_DEADLINE + 1e-12, float("inf"), 1e12):
        made._client._left = lambda left=left: left
        made._client._request("GET", "/positions")
    assert script.left == [1e-6, CALL_DEADLINE, CALL_DEADLINE, CALL_DEADLINE]


def test_a_call_on_a_clock_that_has_not_moved_still_sends() -> None:
    clock = Clock(AT)
    clock.elapsed = 123.456
    made, script = broker(Reply(200, b"[]"), clock=clock)
    made.positions()
    assert script.left == [CALL_DEADLINE]


def test_the_transport_sends_nothing_with_no_time_left() -> None:
    """Nor with a time left that is not a number."""
    made, adapter, transport = real(response(200, b"[]"))
    for left in (0.0, -1.0, float("nan")):
        with pytest.raises(PastDeadline):
            transport.send("GET", f"{BASE}/v2/positions", {}, None, None, left)
    assert adapter.sent == []


@pytest.mark.parametrize("left", [float("inf"), 1e12])
def test_the_transport_waits_no_longer_than_the_deadline_however_long_it_is_told(
    monkeypatch, left
) -> None:
    """Even a wait `join` could not bound, which a faulty clock would ask for."""
    monkeypatch.setattr(alpaca, "CALL_DEADLINE", 1.0)
    released = threading.Event()
    monkeypatch.setattr(RequestsTransport, "_exchange", lambda self, *args: released.wait(10))
    start = time.monotonic()
    with pytest.raises(PastDeadline):
        RequestsTransport().send("GET", f"{BASE}/v2/positions", {}, None, None, left)
    took = time.monotonic() - start
    released.set()
    assert 1.0 <= took < 1.25


def test_the_transport_waits_the_seconds_left_and_no_longer(monkeypatch) -> None:
    """Three seconds left, and a quarter second for a busy runner, so a wait 10% long fails."""
    released = threading.Event()
    monkeypatch.setattr(RequestsTransport, "_exchange", lambda self, *args: released.wait(10))
    transport = RequestsTransport()
    start = time.monotonic()
    with pytest.raises(PastDeadline):
        transport.send("GET", f"{BASE}/v2/positions", {}, None, None, 3.0)
    took = time.monotonic() - start
    released.set()
    assert 3.0 <= took < 3.25


# The deadline through the real transport, against a server on the loopback address

# Seconds between the bytes a dripping answer sends, under the scaled read timeout below.
DRIP = 0.2
# How long past the deadline a call or the server's connection may end, for a slow runner.
SLACK = 0.75


class Timed(Clock):
    """The test clock, whose monotonic reading is real time, as `WallClock`'s is on paper."""

    def monotonic(self) -> float:
        return time.monotonic()


def http(status: int, content: bytes) -> bytes:
    head = f"HTTP/1.1 {status} OK\r\nContent-Type: application/json\r\n"
    return f"{head}Content-Length: {len(content)}\r\n\r\n".encode() + content


def padded(value: object, length: int = 200) -> bytes:
    """A JSON body with blank space after it, so dripping it outlasts every timeout here."""
    return body(value) + b" " * length


class Served:
    """An HTTP/1.1 server on 127.0.0.1 that answers each request from a script.

    Each answer is its bytes, where it starts to drip, one byte every `DRIP`
    seconds, or `None` to send it whole, and optionally the seconds to wait
    before it starts. The server keeps each request line with the connection
    it came on and when. A dripping answer goes on dripping whatever the
    client half-closes, and `ended` is set once a byte can no longer be sent,
    which is once the client has stopped reading and closed its socket.
    """

    def __init__(self, *answers: tuple, tls: ssl.SSLContext | None = None):
        self.answers = list(answers)
        self.tls = tls
        self.requests: list[tuple[float, int, bytes]] = []
        self.connections = 0
        self.ended = threading.Event()
        self.ended_at = float("nan")
        self._accepted: list[socket.socket] = []
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.port = self._listener.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def close(self) -> None:
        """Stops accepting, then ends every connection it has accepted, TLS ones included."""
        with suppress(OSError):
            self._listener.shutdown(socket.SHUT_RDWR)
        self._listener.close()
        for one in list(self._accepted):
            with suppress(OSError):
                one.shutdown(socket.SHUT_RDWR)

    def _accept(self) -> None:
        while True:
            try:
                conn, _ = self._listener.accept()
            except OSError:
                return
            self._accepted.append(conn)
            self.connections += 1
            threading.Thread(target=self._serve, args=(conn, self.connections), daemon=True).start()

    def _serve(self, conn: socket.socket, number: int) -> None:
        try:
            if self.tls is not None:
                conn = self.tls.wrap_socket(conn, server_side=True)
                self._accepted.append(conn)
            pending = b""
            while True:
                while b"\r\n\r\n" not in pending:
                    data = conn.recv(65_536)
                    if not data:
                        return
                    pending += data
                head, _, pending = pending.partition(b"\r\n\r\n")
                lines = head.split(b"\r\n")
                length = next(
                    (
                        int(v)
                        for k, _, v in (x.partition(b":") for x in lines[1:])
                        if k.strip().lower() == b"content-length"
                    ),
                    0,
                )
                while len(pending) < length:
                    data = conn.recv(65_536)
                    if not data:
                        return
                    pending += data
                pending = pending[length:]
                self.requests.append((time.monotonic(), number, lines[0]))
                message, drip, *wait = self.answers.pop(0)
                time.sleep(wait[0] if wait else 0.0)
                if not self._answer(conn, message, drip):
                    return
        except OSError:
            return
        finally:
            conn.close()

    def _answer(self, conn: socket.socket, message: bytes, drip: int | None) -> bool:
        conn.sendall(message if drip is None else message[:drip])
        for at in range(len(message) if drip is None else drip, len(message)):
            time.sleep(DRIP)
            try:
                conn.sendall(message[at : at + 1])
            except OSError:
                self.ended_at = time.monotonic()
                self.ended.set()
                return False
        return True


@pytest.fixture
def scaled(monkeypatch):
    """Every timeout scaled down tenfold, so a test waits seconds rather than minutes."""
    monkeypatch.setattr(alpaca, "CALL_DEADLINE", 2.0)
    monkeypatch.setattr(alpaca, "CONNECT_TIMEOUT", 0.5)
    monkeypatch.setattr(alpaca, "READ_TIMEOUT", 1.0)
    made: list[Served] = []
    yield lambda *answers, **kw: made.append(Served(*answers, **kw)) or made[-1]
    for served in made:
        served.close()


def on(served: Served, host: str = "127.0.0.1", transport: RequestsTransport | None = None):
    scheme = "https" if served.tls is not None else "http"
    base = f"{scheme}://{host}:{served.port}"
    return AlpacaBroker(ACCOUNT, KEY_ID, SECRET, base, Timed(AT), transport=transport)


def timed(call: Callable[[], object]) -> tuple[float, BaseException | None, float]:
    """How long a call took, what it raised, and when it returned."""
    start = time.monotonic()
    try:
        call()
        raised = None
    except BaseException as error:
        raised = error
    end = time.monotonic()
    return end - start, raised, end


def ends_at_the_deadline(took: float, raised: BaseException | None) -> None:
    assert isinstance(raised, BrokerUnavailable) and raised.error == "PastDeadline"
    assert alpaca.CALL_DEADLINE - 0.05 <= took <= alpaca.CALL_DEADLINE + SLACK


def connection_ends(served: Served, returned: float) -> None:
    """The server's connection ends within a second of the call's return, as its shutdown does.

    Without the shutdown the abandoned request reads on, and the server drips
    for many seconds more.
    """
    assert served.ended.wait(1.0 + SLACK)
    assert served.ended_at - returned <= 1.0


def test_a_request_lets_go_of_every_socket_it_held_once_answered_or_past_its_deadline(
    scaled, monkeypatch
) -> None:
    """Its own handles close at once, rather than whenever the collector frees them."""
    made: list[alpaca._Request] = []

    class Recorded(alpaca._Request):
        def __init__(self) -> None:
            super().__init__()
            self.handles: list[socket.socket] = []
            made.append(self)

        def hold(self, sock: socket.socket) -> bool:
            kept = super().hold(sock)
            self.handles.extend(h for h in self._held if h not in self.handles)
            return kept

    monkeypatch.setattr(alpaca, "_Request", Recorded)
    served = scaled((http(200, b"[]"), None), (http(200, padded([])), 0))
    broker_on = on(served)
    broker_on.positions()
    took, raised, _ = timed(broker_on.positions)
    ends_at_the_deadline(took, raised)
    assert [len(r.handles) for r in made] == [1, 1]
    assert [r._held for r in made] == [[], []]
    assert all(h.fileno() == -1 for r in made for h in r.handles)


def test_a_submit_whose_answer_drips_its_body_past_the_deadline_is_in_doubt(scaled) -> None:
    message = http(200, padded(an_order()))
    served = scaled((message, message.index(b"\r\n\r\n") + 4))
    made = on(served)
    took, raised, returned = timed(lambda: made.submit(intent()))
    ends_at_the_deadline(took, raised)
    connection_ends(served, returned)


def test_an_answer_that_drips_its_status_line_and_headers_ends_at_the_deadline(scaled) -> None:
    served = scaled((http(200, b"[]"), 0))
    made = on(served)
    took, raised, returned = timed(made.positions)
    ends_at_the_deadline(took, raised)
    connection_ends(served, returned)


def test_a_request_held_in_name_resolution_never_reaches_the_server(scaled, monkeypatch) -> None:
    resolve = socket.getaddrinfo
    resolved = threading.Event()

    def slow(*args, **kwargs):
        time.sleep(alpaca.CALL_DEADLINE + 1.0)
        try:
            return resolve(*args, **kwargs)
        finally:
            resolved.set()

    served = scaled((http(200, body(an_order())), None))
    monkeypatch.setattr(socket, "getaddrinfo", slow)
    made = on(served, host="localhost")
    took, raised, _ = timed(lambda: made.submit(intent()))
    ends_at_the_deadline(took, raised)
    # The request left behind holds up no stop of the process.
    behind = [t for t in threading.enumerate() if t.name == "alpaca-request"]
    assert behind and all(t.daemon for t in behind)
    assert resolved.wait(5.0)
    # The abandoned request connects once the name resolves, and closes before it sends.
    connected(served, 1)
    assert served.requests == []


def connected(served: Served, count: int) -> None:
    """Waits until the server has taken `count` connections, then a moment for a request on them."""
    until = time.monotonic() + 2.0
    while served.connections < count and time.monotonic() < until:
        time.sleep(0.02)
    assert served.connections >= count
    time.sleep(0.3)


def test_a_late_connection_is_judged_by_its_own_request_never_by_another_thread_s(
    scaled, monkeypatch
) -> None:
    """A submit held in name resolution past its deadline sends nothing.

    It sends nothing even while another call's request, still inside its own
    deadline, runs on another thread, because each thread holds its own request.
    """
    resolve = socket.getaddrinfo
    resolved = threading.Event()

    def slow(host, *args, **kwargs):
        if host == "localhost":
            time.sleep(alpaca.CALL_DEADLINE + 0.5)
            resolved.set()
        return resolve(host, *args, **kwargs)

    served = scaled((http(200, padded([])), 0), (http(200, body(an_order())), None))
    monkeypatch.setattr(socket, "getaddrinfo", slow)
    made = on(served, host="localhost")
    submitting = threading.Thread(target=lambda: timed(lambda: made.submit(intent())), daemon=True)
    submitting.start()
    time.sleep(1.0)
    took, raised, _ = timed(on(served).positions)
    ends_at_the_deadline(took, raised)
    assert resolved.wait(2.0)
    submitting.join(5.0)
    connected(served, 2)
    assert [line for _, _, line in served.requests] == [b"GET /v2/positions HTTP/1.1"]


@pytest.fixture(params=["http", "https"])
def scheme(request, tmp_path):
    """No TLS, or a server's TLS context and a transport that trusts its certificate."""
    transport = RequestsTransport()
    context = None
    if request.param == "https":
        cert, context = certificate(tmp_path)
        transport._session.verify = cert
    return context, transport


def test_an_answer_dripped_on_a_reused_connection_ends_at_the_deadline(scaled, scheme) -> None:
    """Then the next call to the host succeeds, on a fresh connection.

    Paper sends every call after a broker's first on a reused `https` connection.
    """
    tls, transport = scheme
    served = scaled(
        (http(200, b"[]"), None),
        (http(200, padded([])), 0),
        (http(200, b"[]"), None),
        tls=tls,
    )
    made = on(served, transport=transport)
    made.positions()
    took, raised, returned = timed(made.positions)
    ends_at_the_deadline(took, raised)
    connection_ends(served, returned)
    assert [number for _, number, _ in served.requests] == [1, 1]
    assert made.positions().positions == {}
    assert [number for _, number, _ in served.requests] == [1, 1, 2]


@pytest.mark.parametrize("call", ["open_orders", "fills"])
def test_a_paged_read_on_the_reused_connection_keeps_its_first_page_at_the_deadline(
    scaled, call
) -> None:
    """The first page drips its last bytes for over half the deadline, so the second has less."""
    first = full_page(call)
    page = http(200, body(first))
    served = scaled((page, len(page) - 6), (http(200, padded([])), 0))
    made = on(served)
    found: list = []
    took, _, _ = timed(lambda: found.append(read(made, call)))
    assert alpaca.CALL_DEADLINE - 0.05 <= took <= alpaca.CALL_DEADLINE + SLACK
    (found,) = found
    assert found.whole is False and [page.body for page in found.received] == [body(first)]
    if call == "open_orders":
        assert len(found.orders) == ORDER_PAGE
    assert [number for _, number, _ in served.requests] == [1, 1]
    # A first page that meets the deadline fails the read.
    served = scaled((http(200, padded([])), 0))
    took, raised, _ = timed(lambda: read(on(served), call))
    ends_at_the_deadline(took, raised)


def test_a_request_paused_on_a_reused_connection_sends_nothing_after_the_deadline(
    scaled, scheme, monkeypatch
) -> None:
    """A submit held between taking its connection and writing writes nothing once shut down."""
    tls, transport = scheme
    served = scaled((http(200, b"[]"), None), (http(200, body(an_order())), None), tls=tls)
    made = on(served, transport=transport)
    made.positions()
    held = alpaca._SecureConnection if tls else alpaca._Connection
    request = held.request
    woke = threading.Event()

    def paused(self, *args, **kwargs):
        time.sleep(alpaca.CALL_DEADLINE + 0.5)
        woke.set()
        return request(self, *args, **kwargs)

    monkeypatch.setattr(held, "request", paused)
    took, raised, _ = timed(lambda: made.submit(intent()))
    ends_at_the_deadline(took, raised)
    assert woke.wait(5.0)
    time.sleep(0.5)
    assert [line for _, _, line in served.requests] == [b"GET /v2/positions HTTP/1.1"]


def certificate(folder, host: str = "127.0.0.1") -> tuple[str, ssl.SSLContext]:
    """A throwaway certificate for `host`, and a server's context that presents it."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)])
    now = datetime.now(UTC)
    made = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.IPAddress(ipaddress.ip_address(host))]
                if host[0].isdigit()
                else [x509.DNSName(host)]
            ),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    cert, held = folder / "cert.pem", folder / "key.pem"
    cert.write_bytes(made.public_bytes(serialization.Encoding.PEM))
    held.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, held)
    return str(cert), context


def test_the_transport_sends_over_tls_as_paper_does(scaled, tmp_path) -> None:
    """Every other test here runs plain HTTP, so `https` mapped to the wrong pool fails here.

    The answer that drips comes on a fresh connection, whose socket TLS wraps
    after the request first holds it, so the shutdown reaches it only through
    the request's own handle.
    """
    cert, context = certificate(tmp_path)
    served = scaled((http(200, padded([])), 0), (http(200, b"[]"), None), tls=context)
    transport = RequestsTransport()
    transport._session.verify = cert
    made = on(served, transport=transport)
    took, raised, returned = timed(made.positions)
    ends_at_the_deadline(took, raised)
    connection_ends(served, returned)
    assert made.positions().positions == {}
    assert [number for _, number, _ in served.requests] == [1, 2]


@pytest.mark.parametrize("refused", ["untrusted", "another name"])
def test_the_transport_refuses_a_server_whose_certificate_it_cannot_check(
    scaled, tmp_path, refused
) -> None:
    """The key goes only to a server whose certificate names the host and is trusted.

    The transport paper builds trusts only its own bundle, so a self-signed
    certificate is refused. One trusted but issued to another name is refused too.
    """
    cert, context = certificate(tmp_path, "127.0.0.1" if refused == "untrusted" else "other.test")
    served = scaled((http(200, b"[]"), None), tls=context)
    transport = RequestsTransport()
    if refused == "another name":
        transport._session.verify = cert
    with pytest.raises(BrokerUnavailable) as raised:
        on(served, transport=transport).positions()
    assert raised.value.error == "SSLError"
    assert served.requests == []


# Through the order path, gate and journal included


def path_world() -> tuple[SimWorld, OrderIntent]:
    made = SimWorld({GLD: {FULL: D("12.5")}})
    (one,) = made.decide(close_of(FULL), made.orders(close_of(FULL), [(4, GLD)]), recover=False)
    return made, one


def echoed(asked: dict[str, object]) -> Reply:
    sent = asked["body"]
    assert isinstance(sent, dict)
    copy = an_order(
        client=sent["client_order_id"],
        qty=sent["qty"],
        side=sent["side"],
        until=sent["time_in_force"],
        submitted=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
    )
    return Reply(200, body(copy))


@pytest.mark.parametrize(
    ("answer", "state"),
    [
        (echoed, OrderState.ACKNOWLEDGED),
        (Reply(403, body(an_error(40310000, "insufficient buying power"))), OrderState.REJECTED),
        (Reply(429, b""), OrderState.IN_DOUBT),
        (
            Reply(422, body(an_error(40010001, "client_order_id must be unique"))),
            OrderState.IN_DOUBT,
        ),
        (reset(), OrderState.IN_DOUBT),
        (PastDeadline(), OrderState.IN_DOUBT),
        (refused_connect(), OrderState.ABANDONED),
    ],
    ids=["accepted", "refused", "429", "repeated-id", "reset", "past-deadline", "connect-refused"],
)
def test_the_order_path_journals_each_answer_of_alpacas(answer, state) -> None:
    made, one = path_world()
    adapter, script = broker(alpacas_time(made.clock), answer, clock=made.clock)
    if state is OrderState.ABANDONED:
        with pytest.raises(Halt, match="could not be sent to the broker"):
            made.send(one, adapter)
        assert made.view().orders[one.client_order_id].state is state
    else:
        assert made.send(one, adapter) is state
    # The read of Alpaca's clock comes first, and then the one order.
    assert [a["url"] for a in script.asked] == [f"{BASE}/v2/clock", f"{BASE}/v2/orders"]


# The account check's reads (#659)

SETTINGS_PAGE = {"id": uuid(8), "status": "ACTIVE", "currency": "USD", "cash": "100000.25"}
CONFIGURATION = {
    "disable_overnight_trading": False,
    "fractional_trading": True,
    "max_margin_multiplier": "1",
    "max_options_trading_level": 0,
    "no_shorting": True,
    "suspend_trade": False,
    "trade_confirm_email": "all",
}


def settings_of(
    page: dict[str, object], configured: Answer, listed_: Answer
) -> tuple[AccountSettings, Script]:
    made, script = broker(Reply(200, body(_made("account", page))), configured, listed_)
    cash = made.account()
    return made.settings(cash), script


def test_the_settings_read_asks_twice_and_takes_crypto_from_the_account_page() -> None:
    page = SETTINGS_PAGE | {"crypto_status": "INACTIVE"}
    read, script = settings_of(
        page,
        Reply(200, body(_made("configuration", CONFIGURATION))),
        Reply(200, body([])),
    )
    assert [(a["method"], a["url"]) for a in script.asked] == [
        ("GET", f"{BASE}/v2/account"),
        ("GET", f"{BASE}/v2/account/configurations"),
        ("GET", f"{BASE}/v2/wallets/whitelists"),
    ]
    assert read.crypto == "INACTIVE"
    assert read.configuration == {
        "disable_overnight_trading": "false",
        "fractional_trading": "true",
        "max_margin_multiplier": '"1"',
        "max_options_trading_level": "0",
        "no_shorting": "true",
        "suspend_trade": "false",
        "trade_confirm_email": '"all"',
    }
    assert read.whitelist == () and read.whole
    # Both pages are kept whole, for the capture.
    assert [p.body for p in read.received] == [body(CONFIGURATION), b"[]"]


def test_a_whitelist_entry_is_named_by_its_id_alone() -> None:
    entry = {
        "id": uuid(31),
        "address": "0x" + "ab" * 20,
        "asset": "USDC",
        "chain": "ETH",
        "created_at": "2026-12-01T00:00:00Z",
        "status": "PENDING",
    }
    unnamed = entry | {"id": "not an id"}
    read, _ = settings_of(
        SETTINGS_PAGE,
        Reply(200, body(CONFIGURATION)),
        Reply(200, body([_made("whitelist", entry), _made("whitelist", unnamed)])),
    )
    assert read.whitelist == (uuid(31), "")
    assert read.crypto is None
    assert "0x" not in repr(read.whitelist)


@pytest.mark.parametrize(
    ("configuration", "whitelist", "configured", "listed_"),
    [
        (["a list"], [], None, ()),
        ({}, {"status": "APPROVED"}, {}, None),
    ],
)
def test_an_answer_of_another_shape_is_kept_as_none_for_the_check(
    configuration, whitelist, configured, listed_
) -> None:
    read, _ = settings_of(
        SETTINGS_PAGE, Reply(200, body(configuration)), Reply(200, body(whitelist))
    )
    assert read.configuration == configured and read.whitelist == listed_


def test_a_settings_page_that_is_not_json_fails_the_read() -> None:
    made, _ = broker(
        Reply(200, body(_made("account", SETTINGS_PAGE))),
        Reply(200, b"not json"),
        Reply(200, body([])),
    )
    cash = made.account()
    with pytest.raises(BrokerUnavailable, match="Unreadable") as raised:
        made.settings(cash)
    assert raised.value.call == "settings"


@pytest.mark.parametrize("which", ["configuration", "whitelist"])
def test_a_settings_page_cut_short_chains_no_part_of_its_body(which: str) -> None:
    """A page that does not decode raises with nothing of its bytes, an address or a number."""
    planted = b'[{"id": "x", "address": "0x9f3a00000000000000000000000000000000f0a"'
    pages = {"configuration": Reply(200, planted), "whitelist": Reply(200, body([]))}
    if which == "whitelist":
        pages = {"configuration": Reply(200, body(CONFIGURATION)), "whitelist": Reply(200, planted)}
    made, _ = broker(
        Reply(200, body(_made("account", SETTINGS_PAGE))),
        pages["configuration"],
        pages["whitelist"],
    )
    cash = made.account()
    with pytest.raises(BrokerUnavailable, match="Unreadable") as raised:
        made.settings(cash)
    chained: list[BaseException] = []
    one: BaseException | None = raised.value
    while one is not None and len(chained) < 8:
        chained.append(one)
        one = one.__cause__ or one.__context__
    assert all("0x9f3a" not in repr(vars(e)) + str(e) for e in chained)


def test_a_settings_read_without_the_whitelist_sends_one_request_and_says_so() -> None:
    made, script = broker(
        Reply(200, body(SETTINGS_PAGE | {"crypto_status": "INACTIVE"})),
        Reply(200, body(CONFIGURATION)),
    )
    read = made.settings(made.account(), whitelist=False)
    assert [a["url"] for a in script.asked] == [
        f"{BASE}/v2/account",
        f"{BASE}/v2/account/configurations",
    ]
    assert read.whitelist is None and read.whitelist_unread
    assert [p.body for p in read.received] == [body(CONFIGURATION)]
    assert read.crypto == "INACTIVE" and read.configuration is not None


def test_a_whitelist_that_is_no_list_was_still_read() -> None:
    read, _ = settings_of(SETTINGS_PAGE, Reply(200, body(CONFIGURATION)), Reply(200, body({})))
    assert read.whitelist is None and not read.whitelist_unread


@pytest.mark.parametrize(
    ("status", "which", "named"),
    [
        (403, "configuration", "ConfigurationRefused"),
        (404, "configuration", "ConfigurationRefused"),
        (403, "whitelist", "WhitelistRefused"),
        (404, "whitelist", "WhitelistRefused"),
        (401, "whitelist", "Unauthorized"),
        (429, "whitelist", "RateLimited"),
        (500, "whitelist", "ServerFailed"),
    ],
)
def test_a_settings_read_alpaca_refuses_names_the_request_it_refused(status, which, named) -> None:
    refused = Reply(status, body(an_error(40410000, "not found")))
    pages = [refused] if which == "configuration" else [Reply(200, body(CONFIGURATION)), refused]
    made, _ = broker(Reply(200, body(_made("account", SETTINGS_PAGE))), *pages)
    cash = made.account()
    with pytest.raises(BrokerUnavailable) as raised:
        made.settings(cash)
    assert (raised.value.call, raised.value.error) == ("settings", named)
    # An answer refusing the request is no failed call, so it opens no breaker.
    assert (counts_as_failed(raised.value) is not None) is (status in (429, 500))


FIXTURE = Path(__file__).parent / "fixtures" / "alpaca" / "settings.json"
# What a recorded answer must never keep: an account number other than all zeros, and a
# withdrawal address in any of the forms Alpaca's chains use, or any address not scrubbed.
_NUMBER = re.compile(r"\b[A-Z]{2}[0-9A-Z]{8,12}\b")
_ADDRESSES = (
    re.compile(r"0x[0-9a-fA-F]{40}"),
    re.compile(r"\bbc1[02-9ac-hj-np-z]{11,71}\b"),
    re.compile(r"\b[13][1-9A-HJ-NP-Za-km-z]{25,34}\b"),
    re.compile(r"\b[1-9A-HJ-NP-Za-km-z]{32,44}\b"),
)


def leaks(text: str) -> list[str]:
    """Each account number or withdrawal address `text` keeps, which a fixture must not."""
    found = [n for n in _NUMBER.findall(text) if n[2:].strip("0") and n != "PKTESTKEYID"]
    found += [a for pattern in _ADDRESSES for a in pattern.findall(text)]
    for row in json.loads(text).get("whitelists", []):
        if row.get("address") != "SCRUBBED":
            found.append(str(row.get("address")))
    return found


def test_the_recorded_settings_fixture_is_scrubbed_and_reads_as_the_check_expects() -> None:
    text = FIXTURE.read_text()
    assert leaks(text) == []
    recorded = json.loads(text)
    read, _ = settings_of(
        recorded["account"],
        Reply(200, body(_made("configuration", recorded["configurations"]))),
        Reply(200, body([_made("whitelist", row) for row in recorded["whitelists"]])),
    )
    assert read.crypto == "ACTIVE"
    assert set(read.configuration or {}) == set(recorded["configurations"])
    assert read.whitelist == ("00000000-0000-4000-8000-000000000041",)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("account_number", "PA3ABCD12345"),
        ("address", "0x" + "1f" * 20),
        ("address", "bc1qar0srrr7xfkvy5l643lydnw9re59gtzzwf5mdq"),
        ("address", "1BoatSLRHtKNngkdXEeobR76b53LETtpyT"),
        ("address", "7EcDhSYGxXyscszYEp35KHN8vvw3svAuLKTzXwCFLtV"),
        ("address", "not scrubbed"),
    ],
)
def test_a_fixture_that_keeps_an_account_number_or_an_address_fails(field, value) -> None:
    recorded = json.loads(FIXTURE.read_text())
    if field == "account_number":
        recorded["account"]["account_number"] = value
    else:
        recorded["whitelists"][0]["address"] = value
    assert leaks(json.dumps(recorded)) != []
