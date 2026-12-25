"""A refused download of the test lake's price files is tried again, for #890.

`fetch_vintages` in `tests/support/lake.py` reads two files from another
repository, and one refusal of either used to fail every test that reads the
lake. Each test here asks a server on this machine for made-up files, and
records the waits rather than sleeping through them. The last test runs pytest
in a child process, to count how often a failed download is asked for again.
"""

from __future__ import annotations

import hashlib
import os
import socket
import subprocess
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.support import lake as lakes

ROOT = Path(__file__).resolve().parents[1]
FILES = {"gld.csv": b"made-up gld\n", "uso.csv": b"made-up uso\n"}


class Server(ThreadingHTTPServer):
    """Serves `FILES`, after giving each answer in `first` once, in order.

    An answer is a status, or one of three faults: `drop` closes the connection with no
    reply, `cut` closes it partway through the file, and `hang` gives no reply for 30
    seconds.
    """

    daemon_threads = True
    # The base class looks this machine's own name up, which can take seconds.
    server_name = "127.0.0.1"

    def __init__(self) -> None:
        self.first: list[int | str] = []
        self.files = dict(FILES)
        self.asked: list[str] = []
        self.done = threading.Event()
        super().__init__(("127.0.0.1", 0), Handler)


class Handler(BaseHTTPRequestHandler):
    server: Server

    def do_GET(self) -> None:
        name = self.path.removeprefix("/")
        self.server.asked.append(name)
        answer = self.server.first.pop(0) if self.server.first else 200
        if answer == "drop":
            return
        if answer == "hang":
            if self.server.done.wait(30):
                return
            # A client with no timeout is still here, and gets the file on its first try.
            answer = 200
        body = self.server.files[name] if answer in (200, "cut") else b"refused"
        self.send_response(200 if answer == "cut" else answer)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body[:3] if answer == "cut" else body)

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Iterator[Server]:
    with Server() as made:
        thread = threading.Thread(target=made.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        monkeypatch.setattr(lakes, "URL", f"http://127.0.0.1:{made.server_port}/")
        digests = {name: hashlib.sha256(data).hexdigest() for name, data in FILES.items()}
        monkeypatch.setattr(lakes, "VINTAGES", digests)
        yield made
        made.done.set()
        made.shutdown()
        thread.join()


@pytest.fixture
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The seconds `lake.py` asked to wait, which no test here sleeps through."""
    asked: list[float] = []
    monkeypatch.setattr(lakes, "time", SimpleNamespace(sleep=asked.append))
    return asked


def fetched(directory: Path) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in directory.iterdir()}


@pytest.mark.parametrize("refusal", [408, 429, 500, 502, 503, 504, "drop", "cut", "hang"])
def test_a_refusal_that_may_pass_is_tried_again(
    server: Server,
    waits: list[float],
    refusal: int | str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    if refusal == "hang":
        monkeypatch.setattr(lakes, "FETCH_SECONDS", 0.5)
    server.first = [refusal]
    assert fetched(lakes.fetch_vintages(tmp_path)) == FILES
    assert server.asked == ["gld.csv", "gld.csv", "uso.csv"]
    assert waits == [2]


def test_each_file_gets_five_tries_with_a_growing_wait_between_them(
    server: Server, waits: list[float], tmp_path: Path
) -> None:
    server.first = [503, 503, 503, 503, 200, 503]
    assert fetched(lakes.fetch_vintages(tmp_path)) == FILES
    assert server.asked == ["gld.csv"] * 5 + ["uso.csv"] * 2
    assert waits == [2, 4, 8, 16, 2]


def test_a_server_that_stays_down_fails_with_its_address(
    server: Server, waits: list[float], tmp_path: Path
) -> None:
    server.first = [503] * 9
    with pytest.raises(AssertionError) as raised:
        lakes.fetch_vintages(tmp_path)
    assert str(raised.value) == (
        f"{lakes.URL}gld.csv gave no file on try 5: HTTP Error 503: Service Unavailable"
    )
    assert server.asked == ["gld.csv"] * 5
    assert waits == [2, 4, 8, 16]
    assert fetched(tmp_path) == {}


def test_a_refused_connection_is_tried_again(
    waits: list[float], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with socket.create_server(("127.0.0.1", 0)) as closed:
        port = closed.getsockname()[1]
    monkeypatch.setattr(lakes, "URL", f"http://127.0.0.1:{port}/")
    with pytest.raises(AssertionError, match=f":{port}/gld.csv gave no file on try 5: .*refused"):
        lakes.fetch_vintages(tmp_path)
    assert waits == [2, 4, 8, 16]


@pytest.mark.parametrize("answer", [403, 404, 410, 501])
def test_an_answer_that_will_not_change_fails_at_once(
    server: Server, waits: list[float], answer: int, tmp_path: Path
) -> None:
    server.first = [answer]
    with pytest.raises(AssertionError, match=f"{lakes.URL}gld.csv .* HTTP Error {answer}"):
        lakes.fetch_vintages(tmp_path)
    assert (server.asked, waits) == (["gld.csv"], [])


@pytest.mark.parametrize("refusals", [[], [503]])
def test_a_file_whose_digest_differs_fails_at_once(
    server: Server, waits: list[float], refusals: list[int | str], tmp_path: Path
) -> None:
    """Even after a refusal, the first file that arrives is the one the digest judges."""
    server.first = refusals.copy()
    server.files["gld.csv"] = b"changed\n"
    with pytest.raises(AssertionError, match="gld.csv from quantitative-trading has SHA-256"):
        lakes.fetch_vintages(tmp_path)
    assert server.asked == ["gld.csv"] * (len(refusals) + 1)
    assert waits == [2] * len(refusals)
    assert fetched(tmp_path) == {}


CONFTEST = """\
from tests.conftest import built_lake, vintages
from tests.support import lake


def down(directory):
    with open("asked", "a") as asked:
        asked.write("once ")
    raise AssertionError("the server is down")


lake.fetch_vintages = down
"""
CHILD = """\
def test_one(built_lake):
    pass


def test_two(vintages):
    pass
"""


def test_a_failed_download_is_asked_for_once_however_many_tests_need_it(tmp_path: Path) -> None:
    """Two files of two tests each, so a fixture kept for one test or one file fails this."""
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    (tmp_path / "conftest.py").write_text(CONFTEST, encoding="utf-8")
    for name in ("test_first.py", "test_second.py"):
        (tmp_path / name).write_text(CHILD, encoding="utf-8")
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    env.pop("PYTEST_ADDOPTS", None)
    done = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "no:cacheprovider",
            "-p",
            "no:warnings",
            "--color=no",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert "4 errors" in done.stdout, done.stdout + done.stderr
    assert (tmp_path / "asked").read_text(encoding="utf-8") == "once "
