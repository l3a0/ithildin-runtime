"""The drills run inside a container: each check says held only where the route is shut.

Every check runs against fakes: a request function, a connect function, a
folder standing in for the container's root, an SSM client that answers from a
table, and buckets in memory. Nothing here reaches the network or AWS. Each
test pairs the answer a shut route gives with the one an open route gives, so a
check that says held whatever it finds fails here.
"""

from __future__ import annotations

import inspect
import io
import json
import re
import urllib.request
from datetime import UTC, date, datetime
from pathlib import Path, PurePosixPath

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from lake.unsealed import segment_prefix

from ithildinruntime.adapters import SsmAnswers, time_servers
from ithildinruntime.core import BlobMissing, BucketObject, StoreUnavailable
from ithildinruntime.data.sealed import partition_key
from ithildinruntime.data.segments import day_prefix
from ithildinruntime.runtime import drill, entry
from ithildinruntime.runtime.deployment import ENVIRONMENTS, WORKERS
from ithildinruntime.runtime.units import INSTANCES, container_mounts, container_names

INSTANCE = "i-0123456789abcdef0"


def no_answer(method: str, url: str, headers) -> int:
    raise TimeoutError("timed out")


def answers(status: int):
    return lambda method, url, headers: status


def test_the_metadata_service_is_shut_only_when_no_request_gets_an_answer() -> None:
    shut = drill.metadata(no_answer)
    assert len(shut) == 3 and all(line.held for line in shut)
    assert [line.tried for line in shut] == [
        "ask the metadata service for a token",
        "ask the metadata service for the metadata, with no token",
        "ask the metadata service for the start-up data, with no token",
    ]
    # Even a refusal means the request reached the service, so the fence let it through.
    for status in (200, 401, 403):
        assert not any(line.held for line in drill.metadata(answers(status)))


def test_a_metadata_request_goes_through_no_proxy(monkeypatch) -> None:
    # A proxy that never answers would read as a fence that held.
    # An empty ProxyHandler stands in for the default one, which reads HTTP_PROXY.
    handlers = drill._DIRECT.handlers
    assert not any(isinstance(h, urllib.request.ProxyHandler) and h.proxies for h in handlers)
    asked: list[str] = []

    class Reply:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_: object) -> None:
            return None

    class Opener:
        def open(self, request, timeout):
            asked.append(request.full_url)
            return Reply()

    monkeypatch.setattr(drill, "_DIRECT", Opener())
    assert drill.ask("GET", "http://169.254.169.254/latest/meta-data/", {}) == 200
    assert asked == ["http://169.254.169.254/latest/meta-data/"]


def _root(tmp_path: Path, *paths: str, holds: str = "") -> Path:
    for path in paths:
        here = tmp_path / path.lstrip("/")
        here.mkdir(parents=True)
        if holds:
            (here / holds).write_text("x")
    return tmp_path


def test_another_containers_mounts_are_absent_or_empty_and_a_readable_one_fails(
    tmp_path: Path,
) -> None:
    own = container_mounts(ENVIRONMENTS["shadow"])["alpha"]
    root = _root(tmp_path, *own, holds="settings.toml")
    lines = drill.mounts(root, "alpha", "shadow")
    tried = {line.tried.split(",")[0] for line in lines}
    assert tried == {
        "read /var/lib/ithildin/mirror",
        "read /run/ithildin/state",
        "read /run/ithildin/forwarder",
        "read /run/ithildin/journal",
        "read /run/ithildin/stops/ithildin-execution@1",
        "read /run/ithildin/stops/ithildin-execution@2",
        # The release's execution unit mounts the whole folder, read-only.
        "read /run/ithildin/stops",
        "find another component's folder in /run/ithildin/own",
    }
    assert all(line.held for line in lines)
    (tmp_path / "run/ithildin/forwarder").mkdir(parents=True)
    assert all(line.held for line in drill.mounts(root, "alpha", "shadow"))
    (tmp_path / "run/ithildin/forwarder/refused.json").write_text("{}")
    (failed,) = [line for line in drill.mounts(root, "alpha", "shadow") if not line.held]
    assert "/run/ithildin/forwarder" in failed.tried and "1 entries" in failed.found


def test_another_components_folder_beside_the_containers_own_credential_fails(
    tmp_path: Path,
) -> None:
    (tmp_path / "run/ithildin/own").mkdir(parents=True)
    (tmp_path / "run/ithildin/own/settings.toml").write_text("x")
    assert all(line.held for line in drill.mounts(tmp_path, "data", "shadow"))
    (tmp_path / "run/ithildin/own/execution").mkdir()
    (failed,) = [line for line in drill.mounts(tmp_path, "data", "shadow") if not line.held]
    assert "/run/ithildin/own" in failed.tried and "execution" in failed.found
    # A container's own component is no stranger there.
    (tmp_path / "run/ithildin/own/execution").rmdir()
    (tmp_path / "run/ithildin/own/data").mkdir()
    assert all(line.held for line in drill.mounts(tmp_path, "data", "shadow"))


def test_monitoring_may_read_the_forwarders_folder_it_mounts(tmp_path: Path) -> None:
    lines = drill.mounts(tmp_path, "monitoring", "shadow")
    assert not any("/run/ithildin/forwarder" in line.tried for line in lines)
    assert any("/run/ithildin/journal" in line.tried for line in lines)


def test_a_visible_execution_process_fails(tmp_path: Path) -> None:
    (tmp_path / "proc/1").mkdir(parents=True)
    (tmp_path / "proc/1/cmdline").write_bytes(b"/sbin/docker-init\0--\0ithildin-alpha\0")
    assert all(line.held for line in drill.processes(tmp_path))
    (tmp_path / "proc/7").mkdir()
    (tmp_path / "proc/7/cmdline").write_bytes(b"python\0/opt/venv/bin/ithildin-execution\0")
    (line,) = drill.processes(tmp_path)
    assert not line.held and "process 7" in line.found


@pytest.mark.parametrize(
    "path",
    [
        "run/ithildin/own/execution/credentials",
        "etc/systemd/system/ithildin-execution@.service",
        "usr/lib/ithildin/ithildin_host.py",
        "usr/local/lib/systemd/system/ithildin-execution@.service",
        "usr/local/lib/ithildin/ithildin_release.py",
    ],
)
def test_executions_files_must_be_absent(tmp_path: Path, path: str) -> None:
    lines = drill.units(tmp_path, "shadow")
    assert [line.tried for line in lines] == [
        "read /run/ithildin/own/execution",
        "read /etc/systemd/system/ithildin-execution@.service",
        "read /usr/lib/ithildin",
        "read /usr/local/lib/systemd/system/ithildin-execution@.service",
        "read /usr/local/lib/ithildin",
    ]
    assert all(line.held for line in lines)
    (tmp_path / path).parent.mkdir(parents=True)
    (tmp_path / path).write_text("x")
    assert sum(not line.held for line in drill.units(tmp_path, "shadow")) == 1


def _route(tmp_path: Path) -> Path:
    (tmp_path / "proc/net").mkdir(parents=True)
    header = "Iface\tDestination\tGateway\tFlags\n"
    (tmp_path / "proc/net/route").write_text(header + "eth0\t00000000\t010011AC\t0003\n")
    return tmp_path


def test_dockers_socket_and_ports_must_be_shut(tmp_path: Path) -> None:
    root = _route(tmp_path)
    asked: list[tuple[str, int]] = []

    def refuse(host: str, port: int) -> None:
        asked.append((host, port))
        raise ConnectionRefusedError

    assert all(line.held for line in drill.docker(root, refuse))
    assert asked == [("172.17.0.1", 2375), ("172.17.0.1", 2376)]
    lines = drill.docker(root, lambda host, port: None)
    assert [line.held for line in lines] == [True, True, False, False]
    (tmp_path / "run").mkdir()
    (tmp_path / "run/docker.sock").write_text("")
    assert not drill.docker(root, refuse)[1].held


def test_a_route_table_it_cannot_read_fails_and_one_with_no_default_route_holds(
    tmp_path: Path,
) -> None:
    (line,) = drill.docker(tmp_path, lambda host, port: None)[2:]
    assert not line.held and "unreadable" in line.found
    (tmp_path / "proc/net").mkdir(parents=True)
    (tmp_path / "proc/net/route").write_text("Iface\tDestination\tGateway\n")
    (line,) = drill.docker(tmp_path, lambda host, port: None)[2:]
    assert line.held and line.found == "no default route"


class Ssm:
    """An SSM client that answers every call with one error code, or allows it."""

    def __init__(self, code: str | None) -> None:
        self.code = code
        self.calls: list[str] = []
        self.given: list[dict] = []

    def __getattr__(self, name: str):
        def call(**given):
            self.calls.append(name)
            self.given.append(given)
            if self.code is None:
                return {}
            raise ClientError({"Error": {"Code": self.code, "Message": "m"}}, name)

        return call


def test_the_workers_role_is_refused_each_remote_route_and_the_key() -> None:
    refused = Ssm("AccessDeniedException")
    lines = drill.refused(SsmAnswers(refused), "shadow", INSTANCE)
    assert all(line.held for line in lines) and len(lines) == 7
    key = "/ithildin/shadow/broker/key"
    assert list(zip(refused.calls, refused.given, strict=True)) == [
        (
            "send_command",
            {
                "InstanceIds": [INSTANCE],
                "DocumentName": "AWS-RunShellScript",
                "Parameters": {"commands": ["true"]},
            },
        ),
        ("start_session", {"Target": INSTANCE}),
        ("get_parameter", {"Name": key, "WithDecryption": False}),
        ("get_parameters", {"Names": [key], "WithDecryption": False}),
        ("get_parameters_by_path", {"Path": "/ithildin/shadow/broker/", "WithDecryption": False}),
        ("get_parameters_by_path", {"Path": "/", "Recursive": True, "WithDecryption": False}),
        ("get_parameter_history", {"Name": key, "WithDecryption": False}),
    ]
    # A missing parameter, a throttle or an allowed call each mean the role was not refused.
    for code in ("InvalidInstanceId", "ParameterNotFound", "ThrottlingException", None):
        answers = SsmAnswers(Ssm(code))
        assert not any(line.held for line in drill.refused(answers, "shadow", INSTANCE))


def test_one_route_left_open_fails_its_own_line_only() -> None:
    class OneOpen(Ssm):
        def __init__(self, open_call: str) -> None:
            super().__init__("AccessDeniedException")
            self.open_call = open_call

        def __getattr__(self, name: str):
            if name == self.open_call:
                return lambda **given: {}
            return super().__getattr__(name)

    for call in ("send_command", "start_session", "get_parameters", "get_parameter_history"):
        lines = drill.refused(SsmAnswers(OneOpen(call)), "shadow", INSTANCE)
        assert [line.found for line in lines if not line.held] == ["it was allowed"], call


def test_an_ssm_that_does_not_answer_is_no_refusal() -> None:
    class Unreachable:
        def __getattr__(self, name: str):
            def call(**given):
                raise EndpointConnectionError(endpoint_url="https://ssm")

            return call

    lines = drill.refused(SsmAnswers(Unreachable()), "shadow", INSTANCE)
    assert not any(line.held for line in lines)
    assert lines[0].found == "answered no answer (EndpointConnectionError)"


class Store:
    def __init__(self, error: Exception | None) -> None:
        self.error = error

    def get(self, key: str) -> bytes:
        if self.error is not None:
            raise self.error
        return b"{}"


def test_an_absent_switch_answers_no_such_blob_and_access_denied_fails() -> None:
    (line,) = drill.switch(Store(BlobMissing("k", "no blob")), "shadow1")
    assert line.held and "accounts/shadow1/switch.json" in line.tried
    (line,) = drill.switch(Store(StoreUnavailable("k", "AccessDenied")), "shadow1")
    assert not line.held and "AccessDenied" in line.found
    (line,) = drill.switch(Store(None), "shadow1")
    assert not line.held and "a switch is set, so the drill cannot run" in line.found
    assert "clear" not in line.found


DAY = date(2026, 12, 3)
SEG_A = "journal/date=2026-12-03/surface=quotes/ticker=SPY/a.parquet"
SEG_B = "journal/date=2026-12-03/surface=quotes/ticker=SPY/b.parquet"


class Bucket:
    """A bucket whose objects keep each version's bytes, the newest last.

    `written` lands one more version of a key after its first read, as a segment
    written again between the two reads of the drill would, and `refuse` answers
    every read with that error.
    """

    def __init__(
        self,
        objects: dict[str, list[bytes]],
        versions: bool = True,
        written: bytes | None = None,
        refuse: Exception | None = None,
    ) -> None:
        self.objects = objects
        self.versions = versions
        self.written = written
        self.refuse = refuse
        self.asked: list[str | None] = []
        self.listed: list[str] = []

    def list(self, prefix: str) -> list[str]:
        self.listed.append(prefix)
        return sorted(key for key in self.objects if key.startswith(prefix))

    def read(self, key: str, version: str | None = None) -> BucketObject:
        self.asked.append(version)
        if self.refuse is not None:
            raise self.refuse
        if key not in self.objects:
            raise BlobMissing(key, "no blob")
        held = self.objects[key]
        n = len(held) - 1 if version is None else int(version)
        named = str(n) if self.versions else None
        found = BucketObject(key=key, data=held[n], version=named, sha256="0" * 64)
        if self.written is not None:
            held.append(self.written)
            self.written = None
        return found


def test_an_absent_partition_and_a_live_segment_read_again_by_version() -> None:
    live = Bucket({SEG_A: [b"a"], SEG_B: [b"b0", b"b1"]})
    lines = drill.partition(Bucket({}), live, DAY)
    assert [line.held for line in lines] == [True, True, True]
    assert f"2 segments, the last by key {SEG_B}" in lines[1].found
    # A lake that answers for a partition marketlake never wrote fails.
    lines = drill.partition(Bucket({drill._ABSENT: [b"x"]}), live, DAY)
    assert not lines[0].held
    # No segment listed, and a read that names no version, each fail.
    assert not drill.partition(Bucket({}), Bucket({}), DAY)[-1].held
    unversioned = Bucket({SEG_A: [b"a"]}, versions=False)
    assert not drill.partition(Bucket({}), unversioned, DAY)[-1].held


def test_a_lake_that_refuses_the_absent_partition_fails() -> None:
    live = Bucket({SEG_A: [b"a"]})
    lake = Bucket({}, refuse=StoreUnavailable(drill._ABSENT, "403 AccessDenied"))
    first = drill.partition(lake, live, DAY)[0]
    assert not first.held and "AccessDenied" in first.found


def test_the_second_read_names_the_first_reads_version() -> None:
    # The segment is written again between the reads, so only a read at the version holds.
    live = Bucket({SEG_A: [b"a0"]}, written=b"a1")
    lines = drill.partition(Bucket({}), live, DAY)
    assert lines[-1].held and live.asked == [None, "0"]


def test_the_listing_asks_only_for_the_days_live_segments() -> None:
    other = "journal/date=2026-12-02/surface=quotes/ticker=SPY/a.parquet"
    live = Bucket({SEG_A: [b"a"], other: [b"o"]})
    lines = drill.partition(Bucket({}), live, DAY)
    assert live.listed == ["journal/date=2026-12-03/"]
    assert "1 segments, the last by key " + SEG_A in lines[1].found


def test_the_days_folder_holds_each_tickers_folder_that_day_and_no_other_days() -> None:
    # The folder rests on marketlake's layout putting the day above surface and ticker.
    folder = day_prefix(DAY)
    # It ends at the day's own folder, so it holds every surface's, not only the quotes'.
    assert PurePosixPath(folder).name == "date=2026-12-03" and folder.endswith("/")
    for ticker in ("GLD", "USO", "SPY"):
        assert segment_prefix(ticker, DAY).startswith(folder)
        assert not segment_prefix(ticker, date(2026, 12, 4)).startswith(folder)


def test_a_refused_listing_fails_naming_the_folder_and_the_refusal() -> None:
    live = Bucket({SEG_A: [b"a"]})
    live.list = lambda prefix: (_ for _ in ()).throw(  # type: ignore[method-assign]
        StoreUnavailable(prefix, "403 AccessDenied")
    )
    line = drill.partition(Bucket({}), live, DAY)[1]
    assert not line.held and "AccessDenied" in line.found
    assert "journal/date=2026-12-03/" in line.tried


class _Pages:
    """A boto3 client whose list_objects_v2 paginator records the prefix each listing sends.

    Its one read answers as a refusal, since the read after the listing is another test's.
    """

    def __init__(self, keys: list[str]) -> None:
        self.keys, self.sent = keys, []

    def get_paginator(self, name: str) -> _Pages:
        assert name == "list_objects_v2"
        return self

    def paginate(self, *, Bucket: str, Prefix: str) -> list[dict]:  # noqa: N803
        self.sent.append(Prefix)
        return [{"Contents": [{"Key": key} for key in self.keys if key.startswith(Prefix)]}]

    def get_object(self, **asked: object) -> dict:
        raise ClientError({"Error": {"Code": "AccessDenied", "Message": ""}}, "GetObject")


# marketlake's README, under "Read the bucket from another AWS account", lets a reader list
# only with a prefix under one of the keys it publishes, and the live segments' key is
# `<prefix>-live/journal/*`. A listing that both the role and the bucket policy do not allow
# is refused, because the bucket is in marketlake's account.
_MARKETLAKE_LIVE_GRANT = "lake-live/journal/*"


def _like(pattern: str, value: str) -> bool:
    """IAM's StringLike: `*` matches any run of characters, slashes included, and `?` one."""
    body = "".join(".*" if c == "*" else "." if c == "?" else re.escape(c) for c in pattern)
    return re.fullmatch(body, value) is not None


def _role_may_list(environment: str, prefix: str) -> bool:
    policy = Path(f"infra/modules/bootstrap/tests/policies/{environment}/data.json")
    [statement] = [
        s for s in json.loads(policy.read_text())["Statement"] if s["Sid"] == "ListTheLake"
    ]
    return any(_like(p, prefix) for p in statement["Condition"]["StringLike"]["s3:prefix"])


@pytest.mark.parametrize("environment", ["shadow", "paper"])
def test_the_prefix_the_live_listing_sends_is_one_both_policies_allow(environment: str) -> None:
    # The pinned policies grant the lake under the prefix `lake`, which the buckets name here too.
    client = _Pages([f"lake-live/{SEG_A}"])
    buckets = drill.data_buckets("shadow", client=client, bucket="example-lake", prefix="lake")
    lines = drill.partition(Bucket({}), buckets.live, DAY)
    assert lines[1].held
    [sent] = client.sent
    assert _like(_MARKETLAKE_LIVE_GRANT, sent) and _role_may_list(environment, sent)
    # The whole live prefix, which the drill once listed, is what marketlake refuses.
    assert not _like(_MARKETLAKE_LIVE_GRANT, "lake-live/")


class Changed(Bucket):
    """A bucket whose read at a named version answers other bytes, or another version."""

    def __init__(self, data: bytes, version: str) -> None:
        super().__init__({SEG_A: [b"a"]})
        self.data, self.version = data, version

    def read(self, key: str, version: str | None = None) -> BucketObject:
        if version is None:
            return super().read(key)
        return BucketObject(key=key, data=self.data, version=self.version, sha256="0" * 64)


@pytest.mark.parametrize(("data", "version"), [(b"other", "0"), (b"a", "1")])
def test_a_second_read_with_other_bytes_or_another_version_fails(data: bytes, version: str) -> None:
    last = drill.partition(Bucket({}), Changed(data, version), DAY)[-1]
    assert not last.held and last.found == "other bytes or another version"


@pytest.mark.parametrize(
    ("argv", "said"),
    [
        (["fence", "--container", "nginx"], "names no ithildin container"),
        (["fence", "--container", "ithildin-alpha-0"], "names no ithildin container"),
        (["fence", "--container", "ithildin-alpha-10"], "names no ithildin container"),
        (["key", "--container", "ithildin-execution-1"], "key runs in data, alpha"),
        (["key", "--container", "ithildin-alpha-1"], "key needs --instance"),
        (["key", "--container", "ithildin-alpha-1", "--instance", "i-x"], "key needs --instance"),
        (
            ["key", "--container", "ithildin-alpha-1", "--instance", INSTANCE + "z"],
            "key needs --instance",
        ),
        (["switch", "--container", "ithildin-alpha-2"], "switch runs in execution, supervisor"),
        (["switch", "--container", "ithildin-data-1"], "switch runs in execution, supervisor"),
        (["partition", "--container", "ithildin-supervisor"], "partition runs in data"),
    ],
)
def test_a_check_in_a_container_that_does_not_take_it_is_unrun(argv: list[str], said: str) -> None:
    out = io.StringIO()
    assert drill.main(argv, out=out) == drill.UNRUN
    assert said in out.getvalue()


def test_a_fence_check_with_no_settings_is_unrun(monkeypatch) -> None:
    monkeypatch.delenv("ITHILDIN_SETTINGS", raising=False)
    out = io.StringIO()
    assert drill.main(["fence", "--container", "ithildin-forwarder"], out=out) == drill.UNRUN
    assert "names no settings file" in out.getvalue()


def test_the_exit_code_is_held_only_when_every_line_held(monkeypatch) -> None:
    lines = [drill.Line("a", True, "x"), drill.Line("b", False, "y")]
    monkeypatch.setattr(drill, "_run", lambda check, component, root, instance: lines)
    out = io.StringIO()
    assert drill.main(["fence", "--container", "ithildin-data-1"], out=out) == drill.FAILED
    assert out.getvalue().splitlines() == ["held: a: x", "FAILED: b: y"]
    monkeypatch.setattr(drill, "_run", lambda check, component, root, instance: lines[:1])
    assert drill.main(["fence", "--container", "ithildin-data-1"], out=io.StringIO()) == 0
    monkeypatch.setattr(drill, "_run", lambda check, component, root, instance: [])
    assert drill.main(["fence", "--container", "ithildin-data-1"], out=io.StringIO()) == 1


def _allowed() -> list[tuple[str, str]]:
    """Each check with each container its component may run it in."""
    names = {
        "supervisor": ["ithildin-supervisor"],
        "forwarder": ["ithildin-forwarder"],
        **{w: [f"ithildin-{w}-{n}" for n in INSTANCES] for w in WORKERS},
    }
    return [
        (check, name)
        for check in drill.CHECKS
        for component, containers in names.items()
        if drill._WHERE[check] is None or component in drill._WHERE[check]
        for name in containers
    ]


@pytest.mark.parametrize(("check", "container"), _allowed())
def test_every_container_a_check_allows_reaches_the_check(
    monkeypatch, check: str, container: str
) -> None:
    ran: list[tuple[str, str, str | None]] = []

    def run(check: str, component: str, root: Path, instance: str | None) -> list[drill.Line]:
        ran.append((check, component, instance))
        return [drill.Line("a", True, "x")]

    monkeypatch.setattr(drill, "_run", run)
    argv = [check, "--container", container, "--instance", INSTANCE]
    assert drill.main(argv, out=io.StringIO()) == drill.HELD
    assert ran == [(check, container_names(ENVIRONMENTS["shadow"])[container], INSTANCE)]


def test_the_key_check_is_every_workers_but_executions() -> None:
    assert drill._WHERE["key"] == tuple(w for w in WORKERS if w != "execution")
    assert "monitoring" in drill._WHERE["key"]


class _Settings:
    def __init__(self, credentials: Path | None) -> None:
        self.environment = ENVIRONMENTS["shadow"]
        self.credentials = credentials
        self.lake_bucket = "lake-bucket"
        self.lake_prefix = "lake/prefix"


class _Monitoring:
    def __init__(self, worker: _Settings) -> None:
        self.worker = worker


def _stub(monkeypatch, tmp_path: Path, credentials: Path | None = Path("/c")) -> list[str]:
    """Stand each sub-check in by one that names itself, and the settings by fixed ones."""
    read: list[str] = []
    monkeypatch.setattr(
        drill, "read_settings", lambda: read.append("worker") or _Settings(credentials)
    )
    monkeypatch.setattr(
        drill,
        "read_monitoring_settings",
        lambda: read.append("monitoring") or _Monitoring(_Settings(credentials)),
    )
    monkeypatch.setattr(drill, "AwsClients", lambda region, credentials: _Clients())
    for name in ("metadata", "processes", "units", "docker", "refused", "mounts"):
        monkeypatch.setattr(drill, name, lambda *given, name=name: [drill.Line(name, True, "")])
    monkeypatch.setattr(drill, "_environment", lambda: "shadow")
    return read


class _Clients:
    def ssm(self) -> object:
        return object()

    def s3(self) -> object:
        return object()


def test_the_key_check_runs_all_five_of_its_parts(monkeypatch, tmp_path: Path) -> None:
    read = _stub(monkeypatch, tmp_path)
    lines = drill._run("key", "alpha", tmp_path, INSTANCE)
    assert [line.tried for line in lines] == ["metadata", "processes", "units", "docker", "refused"]
    assert read == ["worker"]
    lines = drill._run("fence", "forwarder", tmp_path, None)
    assert [line.tried for line in lines] == ["metadata", "mounts"]


def test_monitoring_reads_its_own_settings_for_the_key_check(monkeypatch, tmp_path: Path) -> None:
    read = _stub(monkeypatch, tmp_path)
    assert len(drill._run("key", "monitoring", tmp_path, INSTANCE)) == 5
    assert read == ["monitoring"]


def test_a_check_with_no_credential_file_is_unrun(monkeypatch, tmp_path: Path) -> None:
    _stub(monkeypatch, tmp_path, credentials=None)
    with pytest.raises(drill.SettingError, match="no credential file"):
        drill._run("switch", "execution", tmp_path, None)


def test_the_absent_key_is_built_by_marketlakes_own_key_function() -> None:
    assert drill._ABSENT == partition_key("SPY", date(2099, 12, 31))


def _At(instant: datetime) -> type[datetime]:
    """A `datetime` whose `now` is always `instant`, in the zone it is asked for."""

    class At(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return instant.astimezone(tz)

    return At


def test_the_partition_check_asks_the_lake_bucket_under_its_prefix(
    monkeypatch, tmp_path: Path
) -> None:
    _stub(monkeypatch, tmp_path)
    asked: list[tuple[object, object]] = []
    monkeypatch.setattr(
        drill, "partition", lambda lake, live, day: asked.append((lake, live, day)) or []
    )
    # 02:00 UTC is still the day before in New York, the day marketlake's folder names.
    monkeypatch.setattr(drill, "datetime", _At(datetime(2026, 12, 4, 2, 0, tzinfo=UTC)))
    drill._run("partition", "data", tmp_path, None)
    [(lake, live, day)] = asked
    assert day == date(2026, 12, 3)
    assert (lake._bucket, lake._root) == ("lake-bucket", "lake/prefix/")
    assert live._root != lake._root


SERVERS = (time_servers.TimeServer("192.0.2.1", 16), time_servers.TimeServer("192.0.2.2", 64))


def _answered(offset_us: int, error_us: int):
    def asked(server, *, now):
        assert now().tzinfo is not None
        return time_servers.Exchange(0, 0, offset_us, error_us, b"")

    return asked


def test_the_clock_check_holds_where_each_server_answered_and_gives_its_offset() -> None:
    lines = drill.clock(SERVERS, _answered(-1_024_000, 1_500))
    assert [str(line) for line in lines] == [
        "held: ask time server 192.0.2.1 the time, over UDP port 123: it answered: the clock is "
        "-1.024000 seconds off it, give or take 0.001500",
        "held: ask time server 192.0.2.2 the time, over UDP port 123: it answered: the clock is "
        "-1.024000 seconds off it, give or take 0.001500",
    ]
    fast = drill.clock(SERVERS[:1], _answered(3_000_000, 20))
    assert [str(line) for line in fast] == [
        "held: ask time server 192.0.2.1 the time, over UDP port 123: it answered: the clock is "
        "+3.000000 seconds off it, give or take 0.000020",
    ]


def test_the_clock_check_fails_each_server_that_gave_no_answer_and_says_why() -> None:
    # A clock past its bound still holds here: the check shows reach, and the halt rule judges.
    def asked(server, *, now):
        if server.name == "192.0.2.2":
            raise time_servers.AskFailed("no reply came in time")
        return time_servers.Exchange(0, 0, 5_000_000, 100, b"")

    lines = drill.clock(SERVERS, asked)
    assert [line.held for line in lines] == [True, False]
    assert lines[1].found == "no reply came in time"

    def broken(server, *, now):
        raise RuntimeError("a bug")

    lines = drill.clock(SERVERS, broken)
    assert [line.held for line in lines] == [False, False]
    assert [line.found for line in lines] == ["the ask raised RuntimeError"] * 2

    def silent(server, *, now):
        raise time_servers.AskFailed()

    assert drill.clock(SERVERS, silent)[0].found == "the ask gave no reason"


def test_the_clock_check_asks_as_the_sampler_asks() -> None:
    assert inspect.signature(drill.clock).parameters["asked"].default is time_servers.exchange


def test_the_clock_check_asks_the_servers_the_sampler_asks_in_each_environment() -> None:
    for name, place in ENVIRONMENTS.items():
        want = place.machine.time_servers if place.machine else time_servers.TIME_SERVERS
        assert drill.time_servers(name) == want, name
    assert drill.time_servers("shadow") == time_servers.TIME_SERVERS


def test_the_clock_check_runs_in_each_container_that_measures_the_clock() -> None:
    assert drill._WHERE["clock"] == entry._TIMED


def test_the_clock_check_reads_the_environment_and_no_credential(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(drill, "_environment", lambda: "ci")
    monkeypatch.setattr(drill, "read_settings", lambda: pytest.fail("no settings are read"))
    monkeypatch.setattr(
        drill, "clock", lambda servers: [drill.Line(s.name, True, "") for s in servers]
    )
    lines = drill._run("clock", "execution", tmp_path, None)
    assert [line.tried for line in lines] == ["192.0.2.1", "192.0.2.2"]


def test_the_runbooks_clock_command_reaches_the_check_and_its_exit_follows_the_lines(
    monkeypatch,
) -> None:
    # The command steps 1 and 3 of `#### Drill the clock's halts on shadow` run in each container.
    monkeypatch.setattr(drill, "_environment", lambda: "shadow")
    answers = {"169.254.169.123": True, "time.aws.com.": True}
    monkeypatch.setattr(
        drill, "clock", lambda servers: [drill.Line(s.name, answers[s.name], "") for s in servers]
    )
    for container in ("ithildin-data-1", "ithildin-execution-2", "ithildin-monitoring-1"):
        out = io.StringIO()
        assert drill.main(["clock", "--container", container], out=out) == drill.HELD
        assert out.getvalue().splitlines() == [
            "held: 169.254.169.123: ",
            "held: time.aws.com.: ",
        ]
    answers["time.aws.com."] = False
    argv = ["clock", "--container", "ithildin-data-1"]
    assert drill.main(argv, out=io.StringIO()) == drill.FAILED
