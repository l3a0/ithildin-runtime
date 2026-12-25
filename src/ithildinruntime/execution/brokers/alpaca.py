"""Alpaca's adapter, written to `core.Broker`, which paper trades through.

It wraps Alpaca's SDK, alpaca-py, so no module outside `execution.brokers`
sees the SDK's types, and a test hands `OrderPath` a fake instead.

1. **No request is ever repeated.** alpaca-py resends a request up to three
   times on a 429 or a 504 and ignores `retry_attempts=0`. So `_Client`
   overrides the SDK's `_request`, which every one of its calls goes through,
   and sends exactly one request through a `Transport`. `submit`, `cancel` and
   `lookup` each make one request, and a paged read makes one a page.
2. **The transport** that runs on paper, `RequestsTransport`, takes no proxy
   from the environment, follows no redirect, gives each request a connect
   and a read timeout, retries nothing at the connection layer, and keeps the
   answer's bytes, since the SDK's own `_one_request` returns only the parsed
   body. Each public call of `AlpacaBroker` ends within `CALL_DEADLINE`,
   counted from its start across every request it makes, every page of a
   paged read included. The deadline covers name resolution, the connect,
   the TLS handshake, sending, and the whole answer. A request past it
   raises `BrokerUnavailable` and writes no more of itself, though bytes
   already handed to the network may still arrive. A test hands the adapter
   another transport at this seam.
3. **Only a listed set of calls goes out**, in `_CALLS`. None of them closes a
   position, replaces an order or writes the account's configuration, and
   `_Client` refuses any other before it sends anything.
4. **Each answer to a submit or a cancel maps to one `Outcome`.** A business
   refusal, a 403 or 422, is `rejected`, except a submit's refusal that names
   the client order id, or whose body cannot be read, which is how a refusal
   of a repeated id reads, and is `may_hold`. So is a submit's 400 of either
   kind, its 409, and its success, any 2xx, whose body cannot be read.
   Any other 400, a 401, a 429, a 5xx, a redirect and any other answer are
   `unknown`, except a cancel answered 404, which is `not_found`.
   Only a connect that timed out, a refused connection and a name that does
   not resolve are `not_sent`, since nothing of the request left. A reset, a
   read timeout, the call's deadline and every other failure of the transport
   raise `BrokerUnavailable`, which the order path reads as a submit in doubt,
   or as a cancel that has lost its answer. A
   cancel answered 204 with no body is pending, `accepted` with the id the
   cancel asked for and no copy.
5. **A read that fails raises `BrokerUnavailable`**, naming the call and the
   type of the error, never a word of Alpaca's. Lists page: the orders by
   `after` and then `after_order_id`, 500 a page, which Alpaca does not let a
   request combine, and the activities by `page_token`, 100 a page. Alpaca's
   `after` excludes its own time and the port's `since` includes it, so each
   list asks from a second before `since` and drops what comes before it.
   These rules come from Alpaca's documentation and no answer of Alpaca's has
   yet shown them: that it honours `limit` and `page_size`, that
   `after_order_id` leaves its own row out and goes on in `direction=asc`
   order, that `page_token` works with `direction=asc`, and that the
   activities' `after` reads to the second. #513 measures them. A page that
   repeats an id, its own or an earlier page's, ends the list as not whole
   and is kept as it came, so a cursor that does not move on leaves the list
   in doubt. A page after the first that takes a list past the read limit,
   on its own or with the pages before it, is dropped unread, and the list
   is not whole. A first page past the limit fails the read. A list whose
   deadline passes after its first page keeps the pages it read and is not
   whole, and one whose first page meets the deadline fails the read. The open orders keep every
   row they can read and end as not whole on a row with an id that they
   cannot otherwise read, so the kill switch still cancels the rest. A row
   whose id cannot be read fails the read.
6. **Every page a read keeps holds its body whole**, beside the platform's
   values. A record of Alpaca's own keeps its type only in that page, since
   `BrokerRecord` holds the platform's `RecordKind`.
7. **Each request takes a token from the process's request budget**,
   `core.budget.Budget`, where one is handed in, before it leaves, so each
   page of a paged read takes one. The wait counts inside the call's
   deadline. A request whose token would come too late is never sent: a
   submit or a cancel is `not_sent`, a first page fails the read, and a later
   page ends it as not whole, as under item 5. A call the budget held back
   says nothing about Alpaca, so `failure` names nothing for it. Every 429
   pages through the budget, naming the call.

The values Alpaca's answers hold are read by name, and a field the platform
does not read is left in the bytes alone. tests/test_alpaca.py runs every case
on bodies drawn from Alpaca's documentation, with invented values, until #513's
recordings from the paper account replace them.
"""

from __future__ import annotations

import json
import re
import socket
import threading
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Protocol
from urllib.parse import quote

import requests
from alpaca.trading.client import TradingClient
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool

from ithildinruntime.core import (
    READ_LIMIT,
    AccountSettings,
    Ack,
    BrokerOrder,
    BrokerRecord,
    BrokerState,
    BrokerUnavailable,
    CashRead,
    Clock,
    ClockRead,
    CodecError,
    Fill,
    FillsRead,
    FoundOrder,
    InstrumentId,
    OrderIntent,
    OrdersRead,
    OrderType,
    Outcome,
    PositionsRead,
    ReceivedPage,
    RecordKind,
    RecordsRead,
    TimeInForce,
    error_name,
    exceeds_places,
    from_received,
    is_broker_id,
    places,
    setting_text,
)
from ithildinruntime.core.budget import Budget, HeldBack, forget

__all__ = [
    "CALL_DEADLINE",
    "CONNECT_TIMEOUT",
    "ORDER_PAGE",
    "READ_TIMEOUT",
    "RECORD_PAGE",
    "AlpacaBroker",
    "PastDeadline",
    "Reply",
    "RequestsTransport",
    "Transport",
]

# Seconds a request waits to connect and then for each read of its answer.
CONNECT_TIMEOUT = 5.0
READ_TIMEOUT = 10.0
# Seconds each public call of `AlpacaBroker` may take, counted from its start across every
# request it makes. `OrderPath` reports to the receive loop after each broker call, and the
# loop's heartbeat limit is 30 seconds, so 20 leaves 10 for the lease's renewal before the
# call. It also ends 15 seconds before a takeover can read the order list, which is the
# lease's 30-second period and 5-second margin after that renewal. design.md's rule on how a
# rerun never doubles anything carries the reasoning.
CALL_DEADLINE = 20.0
# The most rows a page of Alpaca's order list and of its activities holds.
ORDER_PAGE = 500
RECORD_PAGE = 100

_QTY_PLACES = places(Fill, "qty")
_PRICE_PLACES = places(Fill, "price")
_MONEY_PLACES = places(BrokerRecord, "amount")

# Every call the adapter makes, by its method and its path under the API's version. Nothing
# here closes a position, replaces an order or writes the account's configuration.
_CALLS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("POST", re.compile(r"/orders")),
    ("GET", re.compile(r"/orders")),
    ("GET", re.compile(r"/orders/[A-Za-z0-9%_-]+")),
    ("DELETE", re.compile(r"/orders/[A-Za-z0-9%_-]+")),
    ("GET", re.compile(r"/positions")),
    ("GET", re.compile(r"/account")),
    # #659's account check reads the configuration and never writes it, so `PATCH` stays refused.
    ("GET", re.compile(r"/account/configurations")),
    ("GET", re.compile(r"/wallets/whitelists")),
    ("GET", re.compile(r"/account/activities")),
    ("GET", re.compile(r"/account/activities/FILL")),
    ("GET", re.compile(r"/clock")),
)

# Alpaca's order types and times in force, paired, as the platform names them.
_SENT = {
    (OrderType.MARKET, TimeInForce.DAY): ("market", "day"),
    (OrderType.MARKET_ON_CLOSE, TimeInForce.CLS): ("market", "cls"),
}
_READ = {sent: kind for kind, sent in _SENT.items()}

# Alpaca's order statuses, in the platform's words. A status that may still move on its own,
# such as `done_for_day` or `held`, is `unknown`, since the platform sends no order that
# reaches one.
_STATES = {
    "new": BrokerState.WORKING,
    "accepted": BrokerState.WORKING,
    "pending_new": BrokerState.WORKING,
    "accepted_for_bidding": BrokerState.WORKING,
    "partially_filled": BrokerState.WORKING,
    "pending_cancel": BrokerState.PENDING_CANCEL,
    "filled": BrokerState.FILLED,
    "canceled": BrokerState.CANCELLED,
    "expired": BrokerState.EXPIRED,
    "rejected": BrokerState.REJECTED,
}

# Alpaca's activity types the platform has a kind for. Every other is `other`, which explains
# no cash difference.
_KINDS = {
    "FEE": RecordKind.FEE,
    "CFEE": RecordKind.FEE,
    "INT": RecordKind.INTEREST,
    "DIV": RecordKind.DIVIDEND,
    "CSD": RecordKind.DEPOSIT,
    "CSW": RecordKind.WITHDRAWAL,
}

# A business refusal of a submit, a cancel or a lookup. A 400 and a 401 are not
# among them: a cancel answered so is `unknown`, and so is a submit whose 400
# does not name the client order id, and a lookup answered so raises.
_REFUSALS = frozenset({403, 422})

_TIME = re.compile(
    r"(\d{4}-\d{2}-\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,9}))?(Z|[+-]\d{2}:\d{2})"
)


@dataclass(frozen=True)
class Reply:
    """One answer as it came: its status and its body, never a header."""

    status: int
    body: bytes


class Transport(Protocol):
    """Sends one request and gives its answer, or raises what the request ended in.

    It never sends a request twice, and never follows a redirect. `left` is
    the seconds the broker's call has left, in real time. The request ends
    within them, from name resolution to the answer's last byte, or raises
    `PastDeadline` and writes no more of itself after them. Bytes it handed
    to the network before may still arrive.
    """

    def send(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        params: Mapping[str, str] | None,
        body: Mapping[str, str] | None,
        left: float,
    ) -> Reply: ...


class PastDeadline(Exception):
    """A broker call's deadline passed before its request ended.

    It is none of the failures `_never_left` reads as nothing sent, so a
    submit that meets it is in doubt, and a cancel that meets it has lost
    its answer.
    """


class AnswerTooLong(Exception):
    """An answer longer than a broker read may hold."""


class RateLimited(Exception):
    """Alpaca answered 429."""


class ServerFailed(Exception):
    """Alpaca answered 500 or above."""


class Redirected(Exception):
    """Alpaca answered with a redirect, which the transport does not follow."""


class Refused(Exception):
    """Alpaca refused the request with a status the call does not read as an answer."""


class Unauthorized(Refused):
    """Alpaca refused the key itself, with a 401, as a revoked or mistyped key meets."""


class ConfigurationRefused(Refused):
    """Alpaca refused the settings read's first request, for the account's configuration."""


class WhitelistRefused(Refused):
    """Alpaca refused the settings read's second request, for the withdrawal whitelist."""


class Unreadable(Exception):
    """An answer the adapter cannot read into the platform's values."""


class _Request:
    """The sockets one request has opened or taken from the pool, and whether its deadline passed.

    It keeps its own handle on each socket, a duplicate of its descriptor, so
    a shutdown reaches the connection after TLS has wrapped the socket it
    first held, and never reaches a descriptor the request has since closed
    and the system has handed to another socket.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._held: list[socket.socket] = []
        self._expired = False

    def hold(self, sock: socket.socket) -> bool:
        """Keeps a handle on `sock`, or answers `False` once the deadline has passed."""
        with self._lock:
            if self._expired:
                return False
            if sock.fileno() >= 0:
                self._held.append(socket.fromfd(sock.fileno(), sock.family, sock.type))
            return True

    def expire(self) -> None:
        """Marks the deadline passed and shuts down every socket the request holds."""
        with self._lock:
            self._expired = True
            for held in self._held:
                with suppress(OSError):
                    held.shutdown(socket.SHUT_RDWR)
            self._release()

    def release(self) -> None:
        with self._lock:
            self._release()

    def _release(self) -> None:
        for held in self._held:
            held.close()
        self._held.clear()


class _Expired(Exception):
    """A request's deadline passed while it resolved a name or connected, before it sent."""


class _Running(threading.local):
    """The request the current thread runs, which only `RequestsTransport.send`'s worker sets."""

    request: _Request | None = None


_running = _Running()


def _hold(sock: socket.socket | None, close: Callable[[], None]) -> None:
    """Hands the running request a socket it opened or took, or closes it past the deadline.

    Past the deadline it raises rather than return, so a request that was
    still resolving a name or connecting sends no byte. `_Expired` is no
    `OSError`, so urllib3 does not wrap it into a failure to connect.
    """
    request = _running.request
    if request is None or sock is None or request.hold(sock):
        return
    close()
    raise _Expired()


class _Connection(HTTPConnection):
    def _new_conn(self) -> socket.socket:
        sock = super()._new_conn()
        _hold(sock, sock.close)
        return sock


class _SecureConnection(HTTPSConnection):
    def _new_conn(self) -> socket.socket:
        sock = super()._new_conn()
        _hold(sock, sock.close)
        return sock


class _Pool(HTTPConnectionPool):
    """urllib3's pool, which hands the running request each connection it reuses."""

    ConnectionCls = _Connection

    def _get_conn(self, timeout: float | None = None):  # type: ignore[no-untyped-def]
        conn = super()._get_conn(timeout)
        _hold(conn.sock, conn.close)
        return conn


class _SecurePool(HTTPSConnectionPool):
    """The same pool for `https`."""

    ConnectionCls = _SecureConnection

    def _get_conn(self, timeout: float | None = None):  # type: ignore[no-untyped-def]
        conn = super()._get_conn(timeout)
        _hold(conn.sock, conn.close)
        return conn


class _Adapter(HTTPAdapter):
    """requests' adapter, over the pools that hand each socket to the running request."""

    def init_poolmanager(self, *args, **kwargs) -> None:  # type: ignore[no-untyped-def]
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {"http": _Pool, "https": _SecurePool}


class RequestsTransport:
    """The transport paper runs: one request through `requests`, with nothing resent.

    The session takes no proxy or certificate setting from the environment, and
    its adapter retries nothing, so a stale connection fails rather than sends
    again. The body is read up to `READ_LIMIT` bytes, past which it raises.

    Each request runs on a thread of its own, which the call waits on for the
    seconds it has left. The connect and read timeouts bound each wait for
    bytes, and only the deadline bounds the whole request, its headers and
    name resolution included. At the deadline the call marks the request
    expired, shuts down every socket it holds, and raises `PastDeadline`.
    urllib3 hands each socket over as it opens one, or as its pool reuses a
    connection an earlier request opened, and a request that hands one over
    after the mark closes it and sends nothing. A thread left resolving a
    name ends when the resolver gives up. Each request has its own thread
    rather than a pool the transport owns, because paper builds a new broker,
    and so a new transport, for each decision, and nothing closes one.

    Both hooks are urllib3's private methods, `_new_conn` and `_get_conn`. An
    upgrade that moves them fails the tests that drip an answer past the
    deadline rather than passing quietly.
    """

    def __init__(self) -> None:
        session = requests.Session()
        session.trust_env = False
        session.mount("https://", _Adapter(max_retries=0))
        session.mount("http://", _Adapter(max_retries=0))
        self._session = session

    def send(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        params: Mapping[str, str] | None,
        body: Mapping[str, str] | None,
        left: float,
    ) -> Reply:
        # A comparison with NaN is false, so NaN is refused with no time left. A time
        # left above the deadline, which rounding gives on a clock that has not moved
        # and a faulty clock gives at any size, waits the deadline and no longer, so
        # every request ends, and `join` never meets a wait it cannot bound.
        if not left > 0:
            raise PastDeadline()
        left = min(left, CALL_DEADLINE)
        request = _Request()
        ended: list[Reply | BaseException] = []

        def run() -> None:
            _running.request = request
            try:
                ended.append(self._exchange(method, url, headers, params, body))
            except BaseException as error:
                ended.append(error)

        worker = threading.Thread(target=run, name="alpaca-request", daemon=True)
        worker.start()
        worker.join(left)
        if worker.is_alive():
            request.expire()
            raise PastDeadline()
        request.release()
        (answer,) = ended
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def _exchange(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        params: Mapping[str, str] | None,
        body: Mapping[str, str] | None,
    ) -> Reply:
        response = self._session.request(
            method,
            url,
            headers=dict(headers),
            params=dict(params) if params is not None else None,
            json=dict(body) if body is not None else None,
            timeout=(CONNECT_TIMEOUT, READ_TIMEOUT),
            allow_redirects=False,
            stream=True,
        )
        try:
            kept = bytearray()
            for chunk in response.iter_content(65_536):
                kept.extend(chunk)
                if len(kept) > READ_LIMIT:
                    raise AnswerTooLong()
            return Reply(response.status_code, bytes(kept))
        finally:
            response.close()


class _Client(TradingClient):
    """alpaca-py's trading client, whose every call makes one request through the transport.

    `left` gives the seconds the broker's call has left. It reaches the
    transport from here because alpaca-py's `post` and `delete` take only a
    path and data, so it cannot ride through the SDK's methods as an argument.
    """

    def __init__(
        self,
        key_id: str,
        secret: str,
        base_url: str,
        transport: Transport,
        left: Callable[[], float],
        take: Callable[[float, bool], None] = lambda left, moves: None,
        limited: Callable[[], None] = lambda: None,
    ) -> None:
        super().__init__(api_key=key_id, secret_key=secret, paper=True, url_override=base_url)
        self._transport = transport
        self._left = left
        self._take = take
        self._limited = limited
        # The SDK's own retries are never reached, since `_request` below replaces the loop.
        self._retry = 0

    def _request(  # type: ignore[override]
        self,
        method: str,
        path: str,
        data: dict | str | None = None,
        base_url: object = None,
        api_version: str | None = None,
    ) -> Reply:
        if base_url is not None or api_version is not None or isinstance(data, str):
            raise ValueError("the adapter sends to its own base URL and version alone")
        if not any(method == m and shape.fullmatch(path) for m, shape in _CALLS):
            raise ValueError(f"the adapter makes no {method} call to that path")
        url = f"{self._base_url}/{self._api_version}{path}"
        params = data if method in ("GET", "DELETE") else None
        body = data if method not in ("GET", "DELETE") else None
        left = self._left()
        if not left > 0:
            raise PastDeadline()
        # The token, whose wait counts inside the deadline, or `HeldBack` with nothing sent.
        self._take(left, method != "GET")
        left = self._left()
        if not left > 0:
            raise PastDeadline()
        left = min(left, CALL_DEADLINE)
        reply = self._transport.send(method, url, self._get_default_headers(), params, body, left)
        if reply.status == 429:
            self._limited()
        # Every transport's answer meets the limit `RequestsTransport` holds it to as it reads.
        if len(reply.body) > READ_LIMIT:
            raise AnswerTooLong()
        return reply


class AlpacaBroker:
    """One Alpaca account, by the platform's alias, through one key.

    `clock` stamps when each answer came, and its monotonic reading times each
    call against `CALL_DEADLINE`. `base_url` is the API's root, which
    `runtime/execution_worker.py` fixes for paper. `order_page` and `record_page`
    are the most rows a page of the order list and of the activities asks for,
    smaller only where a contract-suite run measures Alpaca's paging.

    Each public call sets its deadline as it starts, and every request it
    makes, `find_order`'s read of the order list and each page of a paged
    read included, shares it. The deadline is the broker's own, so one broker
    serves one call at a time, as paper builds one for each decision.
    `budget`, where given, is the process's request budget, which each
    request takes a token from before it leaves.
    """

    def __init__(
        self,
        alias: str,
        key_id: str,
        secret: str,
        base_url: str,
        clock: Clock,
        transport: Transport | None = None,
        order_page: int = ORDER_PAGE,
        record_page: int = RECORD_PAGE,
        budget: Budget | None = None,
    ) -> None:
        if not 1 <= order_page <= ORDER_PAGE or not 1 <= record_page <= RECORD_PAGE:
            raise ValueError(
                f"a page holds 1 to {ORDER_PAGE} orders and 1 to {RECORD_PAGE} activities, "
                f"not {order_page} and {record_page}"
            )
        self._order_page = order_page
        self._record_page = record_page
        self._alias = alias
        self._clock = clock
        # No call has begun, so a request made outside one finds its deadline passed.
        self._until = float("-inf")
        self._failure: str | None = None
        self._budget = budget
        # When this thread's last request left, which a read of the clock times from.
        self._here = threading.local()
        # The call whose requests take tokens, which a page names.
        self._call = ""
        self._client = _Client(
            key_id,
            secret,
            base_url,
            transport or RequestsTransport(),
            self._left,
            self._take,
            self._limited,
        )

    @property
    def alias(self) -> str:
        return self._alias

    # The calls that move the account

    def submit(self, intent: OrderIntent) -> Ack:
        self._start()
        sent = _SENT.get((intent.type, intent.time_in_force))
        if sent is None:
            # The gate approves no other pair, and nothing was sent.
            return Ack(Outcome.NOT_SENT, None, None, b"", self._now())
        kind, until = sent
        body = {
            "symbol": str(intent.instrument),
            "qty": f"{abs(intent.qty):f}",
            "side": "buy" if intent.qty > 0 else "sell",
            "type": kind,
            "time_in_force": until,
            "client_order_id": intent.client_order_id,
        }
        reply = self._send("send_order", lambda: self._client.post("/orders", body))
        now = self._now()
        if reply is None:
            return Ack(Outcome.NOT_SENT, None, None, b"", now)
        try:
            return self._told(reply, intent.client_order_id, now)
        except Exception:
            # The answer came, so whatever reading it raises, its bytes are kept and it is in doubt.
            return replace(
                self._unreadable("send_order", reply.body, now), outcome=Outcome.MAY_HOLD
            )

    def _told(self, reply: Reply, sent: str, now: datetime) -> Ack:
        """What a submit's answer comes to, which raises on a success nobody can read."""
        if 200 <= reply.status < 300:
            copy = _order(_json(reply.body))
            return Ack(Outcome.ACCEPTED, copy.broker_order_id, copy, reply.body, now)
        names = reply.status in _REFUSALS | {400} and _names_the_id(reply.body, sent)
        if names or reply.status == 409:
            return Ack(Outcome.MAY_HOLD, None, None, reply.body, now)
        if reply.status in _REFUSALS:
            return Ack(Outcome.REJECTED, None, None, reply.body, now)
        self._status("send_order", reply.status)
        return Ack(Outcome.UNKNOWN, None, None, reply.body, now)

    def cancel(self, broker_order_id: str) -> Ack:
        self._start()
        path = f"/orders/{quote(broker_order_id, safe='')}"
        reply = self._send("cancel_order", lambda: self._client.delete(path))
        now = self._now()
        if reply is None:
            return Ack(Outcome.NOT_SENT, None, None, b"", now)
        if reply.status == 204 or (reply.status == 200 and not reply.body):
            # Taken, and pending until a lookup or the list finds the order closed.
            return Ack(Outcome.ACCEPTED, broker_order_id, None, reply.body, now)
        if reply.status == 200:
            try:
                copy = _order(_json(reply.body))
            except Unreadable:
                return self._unreadable("cancel_order", reply.body, now)
            return Ack(Outcome.ACCEPTED, copy.broker_order_id, copy, reply.body, now)
        if reply.status == 404:
            return Ack(Outcome.NOT_FOUND, None, None, reply.body, now)
        if reply.status in _REFUSALS:
            return Ack(Outcome.REJECTED, None, None, reply.body, now)
        self._status("cancel_order", reply.status)
        return Ack(Outcome.UNKNOWN, None, None, reply.body, now)

    # The reads

    def lookup(self, broker_order_id: str) -> Ack:
        """The order by the broker's id.

        `accepted` with its copy, `not_found` on a 404, `rejected` on a 403 or
        422, and `unknown` on a copy the adapter cannot read. Any other answer,
        a 400 and a 401 included, raises `BrokerUnavailable`.
        """
        self._start()
        path = f"/orders/{quote(broker_order_id, safe='')}"
        reply = self._read("lookup", lambda: self._client.get(path))
        now = self._now()
        if reply.status == 200:
            try:
                copy = _order(_json(reply.body))
            except Unreadable:
                return self._unreadable("lookup", reply.body, now)
            return Ack(Outcome.ACCEPTED, copy.broker_order_id, copy, reply.body, now)
        if reply.status == 404:
            return Ack(Outcome.NOT_FOUND, None, None, reply.body, now)
        if reply.status in _REFUSALS:
            return Ack(Outcome.REJECTED, None, None, reply.body, now)
        raise BrokerUnavailable("lookup", _refusal(reply.status))

    def find_order(self, intent: OrderIntent, since: datetime, mapped: object) -> FoundOrder:
        """Every order sent since `since` under the intent's client order id.

        Alpaca keeps the client order id on every order, and takes one id once,
        so the rows pair by it alone, and `mapped` adds nothing. Alpaca's lookup
        by client order id is one request, but it ignores `since` and cannot
        answer `several`, so the whole list is read instead, within this
        call's one deadline.
        """
        self._start()
        found = self._orders(since)
        rows = tuple(o for o in found.orders if o.client_order_id == intent.client_order_id)
        answer = (
            Outcome.ACCEPTED if len(rows) == 1 else Outcome.SEVERAL if rows else Outcome.NOT_FOUND
        )
        return FoundOrder(answer, rows, found.whole, _joined(found.received))

    def orders(self, since: datetime) -> OrdersRead:
        self._start()
        return self._orders(since)

    def _orders(self, since: datetime) -> OrdersRead:
        start = {"status": "all", "after": _after(since)}
        pages, whole = self._order_pages("orders", start)
        rows = [o for o in _order_rows("orders", pages) if o.submitted_at >= since]
        return OrdersRead(tuple(rows), pages, whole)

    def open_orders(self) -> OrdersRead:
        """Every open order, keeping each row that reads.

        A row with an id that the adapter cannot otherwise read, such as an
        order placed in dollars, ends the list as not whole rather than failing
        it, so the kill switch still cancels every other order Alpaca lists by
        its id. A page kept, or a row of it, whose id cannot be read fails the
        whole read, since `_pages` reads every id of every page it keeps.
        """
        self._start()
        pages, whole = self._order_pages("open_orders", {"status": "open"})
        rows: list[BrokerOrder] = []
        for page in pages:
            # `_pages` has already read each page it kept as a list of objects.
            for row in _list(_json(page.body)):
                try:
                    rows.append(_order(row))
                except Unreadable:
                    whole = False
        return OrdersRead(tuple(rows), pages, whole)

    def positions(self) -> PositionsRead:
        self._start()
        page = self._page("positions", "/positions", None)
        held: dict[InstrumentId, Decimal] = {}
        try:
            for row in _list(_json(page.body)):
                instrument = InstrumentId(_text(row, "symbol"))
                shares = _decimal(row, "qty")
                side = _text(row, "side")
                if side == "short" and shares > 0:
                    shares = shares.copy_negate()
                if (side == "long" and shares < 0) or side not in ("long", "short"):
                    raise Unreadable()
                if instrument in held:
                    raise Unreadable()
                held[instrument] = shares
        except Unreadable:
            raise BrokerUnavailable("positions", Unreadable) from None
        return PositionsRead(held, (page,), True)

    def account(self) -> CashRead:
        self._start()
        page = self._page("account", "/account", None)
        try:
            cash = _decimal(_object(_json(page.body)), "cash")
        except Unreadable:
            raise BrokerUnavailable("account", Unreadable) from None
        return CashRead(cash, (page,), True)

    def settings(self, account: CashRead, *, whitelist: bool = True) -> AccountSettings:
        """The configuration and the whitelist, two requests, and the crypto status of `account`.

        The crypto status is read from `account`'s own page, which `account()`
        kept whole, so it costs no request. A configuration that is not an
        object, and a whitelist that is not a list, are kept as none and left
        to the check to judge. A page that is not JSON, or an account page with
        no object, fails the read. A request Alpaca refuses fails it with an
        error of its own, so the halt says which of the two it was.

        Where `whitelist` is false it sends the first request alone, and the
        whitelist is none, with no page of it.
        """
        self._start()
        configured = self._page(
            "settings", "/account/configurations", None, refused=ConfigurationRefused
        )
        listed = (
            self._page("settings", "/wallets/whitelists", None, refused=WhitelistRefused)
            if whitelist
            else None
        )
        try:
            page = _object(_json(account.received[0].body)) if account.received else None
            if page is None:
                raise Unreadable()
            crypto = page.get("crypto_status")
            answer = _json(configured.body)
            rows = None if listed is None else _json(listed.body)
        except Unreadable:
            raise BrokerUnavailable("settings", Unreadable) from None
        configuration = (
            {name: setting_text(value) for name, value in answer.items()}
            if isinstance(answer, dict)
            else None
        )
        entries = tuple(_entry_id(row) for row in rows) if isinstance(rows, list) else None
        status = crypto if isinstance(crypto, str) or crypto is None else setting_text(crypto)
        received = (configured,) if listed is None else (configured, listed)
        return AccountSettings(status, configuration, entries, received, True)

    def fills(self, since: datetime) -> FillsRead:
        self._start()
        pages, whole = self._record_pages(
            "fills", "/account/activities/FILL", {"after": _after(since)}
        )
        fills: list[Fill] = []
        try:
            for page in pages:
                for row in _list(_json(page.body)):
                    fill = _fill(row, page.at)
                    if fill.at >= since:
                        fills.append(fill)
        except Unreadable:
            raise BrokerUnavailable("fills", Unreadable) from None
        return FillsRead(tuple(fills), pages, whole)

    def activities(self, since: datetime) -> RecordsRead:
        """The records Alpaca booked on its own, created after a second before `since`.

        A record is kept whatever date it carries, since Alpaca may date a record
        before the day it books it, and its cash would otherwise read as a
        difference.
        """
        self._start()
        params = {"category": "non_trade_activity", "after": _after(since)}
        pages, whole = self._record_pages("activities", "/account/activities", params)
        records: list[BrokerRecord] = []
        try:
            for page in pages:
                records.extend(_record(row, page.at) for row in _list(_json(page.body)))
        except Unreadable:
            raise BrokerUnavailable("activities", Unreadable) from None
        return RecordsRead(tuple(records), pages, whole)

    def clock(self) -> ClockRead:
        """Alpaca's time from `GET /v2/clock`, with its page whole.

        The platform's time is read just before the request leaves, after any
        wait for the request budget's token, and the round trip on the
        monotonic clock from then to the answer, so the broker's time lies
        inside it on any good clock and a wait for a token widens nothing.
        """
        self._start()
        page = self._page("clock", "/clock", None)
        asked, went = self._here.leaving
        took = self._clock.monotonic() - went
        try:
            at = _time(_text(_object(_json(page.body)), "timestamp"))
        except Unreadable:
            raise BrokerUnavailable("clock", Unreadable) from None
        return ClockRead.measured(at, asked, max(0, round(took * 1_000_000)), (page,))

    # What every call does around its request

    def _now(self) -> datetime:
        return self._clock.now()

    def _start(self) -> None:
        """Sets the deadline of a public call that has just begun, and forgets the last failure."""
        self._until = self._clock.monotonic() + CALL_DEADLINE
        self._failure = None
        forget()

    def failure(self) -> str | None:
        """Why the last call that returned an `Ack` had no usable answer from Alpaca, or `None`.

        #511's broker breaker reads it after each `submit`, `cancel` and
        `lookup` that returns, since an `Ack` carries no status. A request that
        did not reach Alpaca or had no answer by its deadline, a 429, a 5xx and
        an answer that cannot be read count. A refusal, a 404, a 400, a 401 and
        a redirect are answers that refuse the request, and count nowhere. A
        call that raises is counted from its error, as `breaker.failed` says.
        """
        return self._failure

    def _status(self, name: str, status: int) -> None:
        """Note a status that counts toward the breaker: a 429 or a 5xx."""
        if status == 429 or status >= 500:
            self._failure = f"the broker's {name} was answered {status}"

    def _unreadable(self, name: str, body: bytes, now: datetime) -> Ack:
        """The `unknown` of an answer the adapter cannot read, noted as a failure."""
        self._failure = f"the broker's {name} answered what the adapter cannot read"
        return Ack(Outcome.UNKNOWN, None, None, body, now)

    def _left(self) -> float:
        """The seconds the call under way has left, read from the clock's monotonic timer."""
        return self._until - self._clock.monotonic()

    def _take(self, left: float, moves: bool) -> None:
        """A token for the request about to leave, or `HeldBack` where none comes in time."""
        if self._budget is not None:
            self._budget.take(self._call, left, moves=moves)
        # When the request leaves, past any wait for its token, which a read of the clock times.
        self._here.leaving = (self._now(), self._clock.monotonic())

    def _limited(self) -> None:
        """Page that Alpaca answered the request under way with a 429."""
        if self._budget is not None:
            self._budget.rate_limited(self._call)

    def _send(self, name: str, call: Callable[[], Reply]) -> Reply | None:
        """One request of a call that moves the account, or `None` where nothing left.

        The error is raised after its handler, so it carries no context: the
        failed request's headers, which hold the key, stay out of its chain.
        """
        self._call = name
        try:
            return call()
        except Exception as error:
            failed = error
        if isinstance(failed, HeldBack):
            # Nothing left, and nothing about Alpaca is known, so no failure is noted.
            return None
        self._failure = f"the broker's {name} failed with {error_name(failed)}"
        if _never_left(failed):
            return None
        raise BrokerUnavailable(name, failed)

    def _read(self, name: str, call: Callable[[], Reply]) -> Reply:
        """One request of a read, raised as `_send` raises, with no context."""
        self._call = name
        try:
            return call()
        except Exception as error:
            failed = error
        raise BrokerUnavailable(name, failed)

    def _page(
        self,
        name: str,
        path: str,
        params: dict[str, str] | None,
        *,
        refused: type[Refused] = Refused,
    ) -> ReceivedPage:
        """One page of a read, which raises unless Alpaca answered 200.

        A plain refusal raises as `refused`, so a read of more than one path can
        say which it was. Every other status keeps its own error.
        """
        reply = self._read(name, lambda: self._client.get(path, params))
        if reply.status != 200:
            why = _refusal(reply.status)
            raise BrokerUnavailable(name, refused if why is Refused else why)
        return ReceivedPage(reply.body, self._now())

    def _order_pages(
        self, name: str, first: dict[str, str]
    ) -> tuple[tuple[ReceivedPage, ...], bool]:
        """Every page of the order list, oldest first: by `after`, then by `after_order_id`."""
        base = {"direction": "asc", "limit": str(self._order_page), "nested": "false"}

        def after(last: str) -> dict[str, str]:
            # Alpaca refuses `after_order_id` beside `after`.
            return {**base, "status": first["status"], "after_order_id": last}

        return self._pages(name, "/orders", {**base, **first}, self._order_page, after)

    def _record_pages(
        self, name: str, path: str, first: dict[str, str]
    ) -> tuple[tuple[ReceivedPage, ...], bool]:
        """Every page of an activities read, oldest first, each from the last one's id."""
        params = {**first, "direction": "asc", "page_size": str(self._record_page)}
        return self._pages(
            name, path, params, self._record_page, lambda last: {**params, "page_token": last}
        )

    def _pages(
        self,
        name: str,
        path: str,
        params: dict[str, str],
        size_of_page: int,
        after: Callable[[str], dict[str, str]],
    ) -> tuple[tuple[ReceivedPage, ...], bool]:
        """Every page of one list, each asked for after the last one's last id.

        1. Each page kept is read first, and one that cannot be read, or
           holds a row whose id cannot be read, fails the read.
        2. A page after the first that takes the read past `READ_LIMIT`, on
           its own or with the pages before it, is dropped unread and the
           read is not whole, so what it keeps stays within the limit and
           every row of the pages before it still reaches the kill switch's
           cancels. A first page past the limit fails the read, since
           `_Client._request` refuses any answer past it.
        3. A page after the first that the call's deadline cuts short, or
           that would start after it and so is never sent, or whose token
           the request budget holds back, is dropped, and the read keeps the
           pages before it and is not whole, as under item 2. A first page
           the deadline cuts short or the budget holds back fails the read.
        4. A page that repeats an id, its own or an earlier page's, ends the
           read as not whole, with that page kept as it came, so a cursor that
           does not move on reads as a list in doubt, and every row it listed
           still reaches the kill switch's cancels by the broker's id.
        5. A page shorter than `size_of_page` ends the read as whole.
        """
        pages: list[ReceivedPage] = []
        seen: set[str] = set()
        size = 0
        while True:
            try:
                page = self._page(name, path, params)
            except BrokerUnavailable as failed:
                if pages and failed.error in _CUT_SHORT:
                    return tuple(pages), False
                raise
            size += len(page.body)
            if size > READ_LIMIT:
                return tuple(pages), False
            try:
                rows = _list(_json(page.body))
                ids = [_text(_object(row), "id") for row in rows]
            except Unreadable:
                raise BrokerUnavailable(name, Unreadable) from None
            pages.append(page)
            if len(set(ids)) != len(ids) or not seen.isdisjoint(ids):
                return tuple(pages), False
            seen.update(ids)
            last = ids[-1] if ids else None
            if len(rows) < size_of_page or last is None:
                return tuple(pages), True
            params = after(last)


# What a page after the first may fail with and leave the pages before it kept.
_CUT_SHORT = frozenset({AnswerTooLong.__name__, PastDeadline.__name__, HeldBack.__name__})


def _never_left(error: BaseException) -> bool:
    """Whether a request failed at its connect step, so no byte of it left.

    A connect that timed out, a refused connection and a name that does not
    resolve are each a proof. requests' `ConnectionError` also covers a reset
    after the request went out, so only these causes count.
    """
    if isinstance(error, requests.exceptions.ConnectTimeout):
        return True
    if not isinstance(error, requests.exceptions.ConnectionError):
        return False
    seen: list[BaseException] = []
    todo: list[object] = [error]
    while todo and len(seen) < 32:
        one = todo.pop()
        if not isinstance(one, BaseException) or any(one is s for s in seen):
            continue
        seen.append(one)
        if isinstance(one, ConnectionRefusedError | socket.gaierror):
            return True
        try:
            # urllib3 keeps what a connection failed with as its error's `reason`.
            reason = one.reason  # type: ignore[attr-defined]
        except AttributeError:
            reason = None
        todo.extend([one.__cause__, one.__context__, reason, *one.args])
    return False


def _refusal(status: int) -> type[Exception]:
    if status == 401:
        return Unauthorized
    if status == 429:
        return RateLimited
    if status >= 500:
        return ServerFailed
    if 300 <= status < 400:
        return Redirected
    return Refused


def _names_the_id(body: bytes, sent: str) -> bool:
    """Whether a refusal names the client order id, by its field or as `sent`, its own value.

    A refusal of a repeated id would name it.

    A body that cannot be read is treated as naming it, so a refusal the
    adapter cannot read is never taken as one that left nothing at Alpaca.
    #513 measures Alpaca's own code for a repeated id on the paper account.
    """
    try:
        said = _object(_json(body))
    except Unreadable:
        return True
    text = str(said).lower()
    named = "client_order_id" in text or sent.lower() in text
    return named or not isinstance(said.get("message"), str)


def _after(since: datetime) -> str:
    """`since` as Alpaca's exclusive `after`, a whole second earlier, in UTC."""
    earlier = since.astimezone(UTC).replace(microsecond=0) - timedelta(seconds=1)
    return earlier.strftime("%Y-%m-%dT%H:%M:%SZ")


def _joined(pages: Sequence[ReceivedPage]) -> bytes:
    """One page's body, or every page's as a JSON list of them, each kept as it came."""
    if len(pages) == 1:
        return pages[0].body
    return b"[" + b",".join(page.body for page in pages) + b"]"


def _order_rows(name: str, pages: Sequence[ReceivedPage]) -> list[BrokerOrder]:
    try:
        return [_order(row) for page in pages for row in _list(_json(page.body))]
    except Unreadable:
        raise BrokerUnavailable(name, Unreadable) from None


# Reading Alpaca's values. Each raises `Unreadable` and never says what it read.


def _json(body: bytes) -> object:
    try:
        return json.loads(body, parse_float=Decimal, parse_int=Decimal)
    except (ValueError, RecursionError, ArithmeticError):
        pass
    # Raised after the handler, so the decode error, which holds the body, is not chained.
    raise Unreadable()


def _entry_id(row: object) -> str:
    """A whitelisted address's entry by its id alone, or empty where the id cannot be read."""
    found = row.get("id") if isinstance(row, dict) else None
    return found if isinstance(found, str) and is_broker_id(found) else ""


def _object(value: object) -> Mapping[str, object]:
    if not isinstance(value, dict):
        raise Unreadable()
    return value


def _list(value: object) -> list[Mapping[str, object]]:
    if not isinstance(value, list):
        raise Unreadable()
    return [_object(row) for row in value]


def _text(row: Mapping[str, object], field: str) -> str:
    value = row.get(field)
    if not isinstance(value, str) or not value:
        raise Unreadable()
    return value


def _decimal(row: Mapping[str, object], field: str) -> Decimal:
    """A number as Alpaca wrote it, read as the platform reads every value received from outside."""
    try:
        return from_received(_text(row, field))
    except CodecError:
        raise Unreadable() from None


def _signed(sign: int, value: Decimal) -> Decimal:
    """`value` with the side's sign, never rounded, as arithmetic in the decimal context could."""
    return value if sign > 0 else value.copy_negate()


def _time(text: str) -> datetime:
    """An RFC 3339 time in UTC, cut to the microsecond, since Alpaca writes nanoseconds."""
    match = _TIME.fullmatch(text)
    if match is None:
        raise Unreadable()
    day, hour, minute, second, fraction, zone = match.groups()
    micro = (fraction or "").ljust(6, "0")[:6]
    try:
        at = datetime.fromisoformat(
            f"{day}T{hour}:{minute}:{second}.{micro}{'+00:00' if zone == 'Z' else zone}"
        )
        return at.astimezone(UTC)
    except (ValueError, OverflowError):
        raise Unreadable() from None


def _sign(row: Mapping[str, object]) -> int:
    side = _text(row, "side")
    if side == "buy":
        return 1
    if side in ("sell", "sell_short"):
        return -1
    raise Unreadable()


def _order(value: object) -> BrokerOrder:
    row = _object(value)
    sign = _sign(row)
    # As text, since a list or an object there is no key to look up.
    kind = _READ.get((str(row.get("type")), str(row.get("time_in_force"))))
    client = row.get("client_order_id")
    return BrokerOrder(
        broker_order_id=_text(row, "id"),
        client_order_id=client if isinstance(client, str) and client else None,
        instrument=InstrumentId(_text(row, "symbol")),
        qty=_signed(sign, _decimal(row, "qty")),
        filled=_signed(sign, _decimal(row, "filled_qty")),
        type=kind[0] if kind else None,
        time_in_force=kind[1] if kind else None,
        state=_STATES.get(_text(row, "status"), BrokerState.UNKNOWN),
        submitted_at=_time(_text(row, "submitted_at")),
    )


def _fill(row: Mapping[str, object], came: datetime) -> Fill:
    if row.get("activity_type") != "FILL":
        raise Unreadable()
    shares, price = _decimal(row, "qty"), _decimal(row, "price")
    at_text = _text(row, "transaction_time")
    excess = [
        name
        for name, value, n in (("qty", shares, _QTY_PLACES), ("price", price, _PRICE_PLACES))
        if exceeds_places(value, n)
    ]
    return Fill(
        fill_id=_text(row, "id"),
        correction_id=None,
        broker_order_id=_text(row, "order_id"),
        client_order_id=None,
        instrument=InstrumentId(_text(row, "symbol")),
        qty=_signed(_sign(row), shares),
        price=price,
        at_text=at_text,
        at=_time(at_text),
        received_at=came,
        excess_places=tuple(excess),
        basis=None,
    )


def _record(row: Mapping[str, object], came: datetime) -> BrokerRecord:
    kind = _text(row, "activity_type")
    if kind == "FILL":
        raise Unreadable()
    amount = _decimal(row, "net_amount")
    symbol = row.get("symbol")
    return BrokerRecord(
        record_id=_text(row, "id"),
        kind=_KINDS.get(kind, RecordKind.OTHER),
        amount=amount,
        instrument=InstrumentId(symbol) if isinstance(symbol, str) and symbol else None,
        at=_dated(_text(row, "date")),
        received_at=came,
        excess_places=("amount",) if exceeds_places(amount, _MONEY_PLACES) else (),
    )


def _dated(text: str) -> datetime:
    """A record's date, a whole day or a time, as a UTC time."""
    if "T" in text:
        return _time(text)
    try:
        day = date.fromisoformat(text)
    except ValueError:
        raise Unreadable() from None
    return datetime(day.year, day.month, day.day, tzinfo=UTC)
