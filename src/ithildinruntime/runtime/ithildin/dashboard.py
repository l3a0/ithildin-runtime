"""`ithildin dashboard`: a page on the person's own laptop showing each environment's health.

#676 holds what the page is for, and docs/what-a-person-runs.md's
`#### The commands that read` says what it shows. `health.py` reads each
account, and this module serves what it read. Six rules follow.

1. **It reads and cannot write.** Each account's session is opened under
   `readers`, whose session policy allows only reading and listing the
   account's bucket, because the page stays open for hours. It also refuses
   the keys that `RefuseTheBrokersPages` in the bootstrap module names.
   tests/test_ithildin_dashboard.py runs it on a store whose every write raises.
2. **It asks GitHub nothing.** As `status` does not, so a person whose `gh` is
   signed out can still read during an incident.
3. **Only the person who started it reads the page.** The server binds to
   `127.0.0.1`, answers only a request whose `Host` header names that address
   and its port and that carries the random token the command prints, and
   refuses every other path. Binding alone keeps other machines out, and the
   check keeps out a web page in the same browser that reaches the port
   through DNS rebinding. The page loads nothing from any other address, and
   every answer carries a `Content-Security-Policy` of `default-src 'self'`,
   so no script from elsewhere runs beside the account's figures.
4. **One account that cannot be reached hides no other.** Each account opens
   its own session. One whose profile is missing, not signed in or refused
   shows the line `status` would print in its own tab, and the others still
   show. The command refuses at start, in one line on stderr, only when it
   cannot serve at all, such as when its port is taken.
5. **A session is opened again before it expires.** An assumed role's
   session lasts an hour by default, so each account's session is opened again
   after `_SESSION_AGE`, and after any refresh with a read that failed, which
   is how an expired session first shows. Its journal and its results are kept
   only while it lasts, so a refresh reads each journal entry once.
6. **A refresh reads the store again.** Nothing is stored, and the page asks
   for a fresh reading every `REFRESH` seconds.
"""

from __future__ import annotations

import hmac
import json
import secrets
import threading
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from ithildinruntime.core import ACCOUNTS, Account, DecisionResult
from ithildinruntime.journal import Journal

from .clears import Tools
from .health import account_health, iso, no_account
from .release_check import Refused, Unreachable

__all__ = ["ENVIRONMENTS", "REFRESH", "Board", "Unservable", "serve"]

# The tabs, in the order a release moves through them. Test's tab, which reads GitHub, is
# #676's remainder.
ENVIRONMENTS = ("shadow", "paper", "live")
# How often the page asks for a fresh reading, in seconds. On 2026-12-10, with shadow's run at
# 6 decisions and its journal at 98 entries, and paper's empty, the first refresh of both took
# 12.2 seconds, opening each session and reading every entry and result, and each later one
# took about 2.4 seconds. A minute keeps a person a minute behind at most.
REFRESH = 60
# How long an account's session is kept before it is opened again, short of the hour an
# assumed role's session lasts by default.
_SESSION_AGE = timedelta(minutes=45)
# The page's files, beside this module, and the type each is served as.
_PAGE = Path(__file__).parent / "page"
_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
    # The tab icons, the board's with a dot in the worst verdict's colour, which app.js picks
    # from and scripts/dashboard_icons.py draws.
    "/icon.ico": ("icon.ico", "image/x-icon"),
    "/icon-ok.ico": ("icon-ok.ico", "image/x-icon"),
    "/icon-warn.ico": ("icon-warn.ico", "image/x-icon"),
    "/icon-halt.ico": ("icon-halt.ico", "image/x-icon"),
}
_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


class Unservable(Exception):
    """The port could not be bound, which the command says in one line and refuses at start."""


class _Server(ThreadingHTTPServer):
    """The page's server, which answers only a `Host` header naming its own address and port."""

    allowed_host = ""


@dataclass
class _Session:
    """One account's open session, with what it keeps across refreshes while it lasts."""

    tools: Tools
    opened: datetime
    journal: Journal
    results: dict[str, DecisionResult] = field(default_factory=dict)


@dataclass
class Board:
    """What the page shows: each environment's accounts, read again on each call of `read`."""

    readers: Callable[[Account], Tools]
    clock: Callable[[], datetime]
    accounts: Sequence[Account] = tuple(ACCOUNTS.values())
    _sessions: dict[str, _Session] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def read(self) -> dict[str, Any]:
        """Every environment's tab, with each account read once, one refresh at a time."""
        with self._lock:
            tabs = []
            for environment in ENVIRONMENTS:
                places = [a for a in self.accounts if a.environment == environment]
                shown = [self._account(place) for place in places]
                tabs.append(
                    {"environment": environment, "accounts": shown or [no_account(environment)]}
                )
            return {"read_at": iso(self.clock()), "refresh": REFRESH, "environments": tabs}

    def _account(self, place: Account) -> dict[str, Any]:
        session = self._sessions.get(place.name)
        if session is not None and self.clock() - session.opened >= _SESSION_AGE:
            session = None
        try:
            if session is None:
                tools = self.readers(place)
                session = _Session(tools, self.clock(), Journal(tools.store, place.name))
                self._sessions[place.name] = session
            shown = account_health(
                session.tools.store,
                place,
                session.tools.now(),
                session.journal,
                session.results,
            )
        except (Refused, Unreachable) as error:
            self._sessions.pop(place.name, None)
            kind = "refused" if isinstance(error, Refused) else "not reached"
            return _unopened(place, f"{kind}: {error}")
        except Exception as error:
            # A fault of the tool's own still reaches the page as one line, as `_each` says it.
            self._sessions.pop(place.name, None)
            return _unopened(place, f"failed: {type(error).__name__}: {error}")
        if shown["code"]:
            # A read that failed may be the first sign of an expired session.
            self._sessions.pop(place.name, None)
        return shown


def _unopened(place: Account, line: str) -> dict[str, Any]:
    return {"environment": place.environment, "account": place.name, "unopened": line}


def serve(board: Board, port: int, say: Callable[[str], None]) -> None:
    """Serve the page until interrupted, having said its address with the token in it.

    Raises `Unservable` where the port cannot be bound, which the caller says in one
    line. Only the bind raises it, so a fault later, such as a closed output, is
    never said as a port that is taken.
    """
    token = secrets.token_urlsafe(24)
    try:
        server = _Server(("127.0.0.1", port), _handler(board, token))
    except OSError as error:
        raise Unservable(f"{type(error).__name__}: {error.strerror or error}") from None
    bound = server.server_address[1]
    server.allowed_host = f"127.0.0.1:{bound}"
    say(f"dashboard: open http://127.0.0.1:{bound}/?t={token} and stop it with Ctrl-C")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        say("dashboard: stopped")
    finally:
        server.server_close()


def _handler(board: Board, token: str) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802, which http.server names
            parts = urlsplit(self.path)
            given = parse_qs(parts.query).get("t", [""])[0]
            allowed = self.server.allowed_host if isinstance(self.server, _Server) else ""
            # Compared as bytes, since `compare_digest` refuses a string holding a character
            # outside ASCII, which any page in the browser can send.
            if self.headers.get("Host") != allowed or not hmac.compare_digest(
                given.encode(), token.encode()
            ):
                self._send(403, "text/plain; charset=utf-8", b"refused\n")
                return
            if parts.path == "/health.json":
                body = json.dumps(board.read(), sort_keys=True).encode()
                self._send(200, "application/json", body)
                return
            if parts.path not in _FILES:
                self._send(404, "text/plain; charset=utf-8", b"not found\n")
                return
            name, kind = _FILES[parts.path]
            body = (_PAGE / name).read_bytes()
            if name == "index.html":
                body = body.replace(b"{token}", token.encode())
            self._send(200, kind, body)

        def _send(self, status: int, kind: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            for name, value in _HEADERS.items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            # The address in each request carries the token, so nothing is logged.
            return

    return Handler
