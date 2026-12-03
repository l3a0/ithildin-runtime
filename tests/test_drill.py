"""The drills run inside a container: each check says held only where the route is shut.

Every check runs against fakes: a request function, a connect function, a
folder standing in for the container's root, an SSM client that answers from a
table, and buckets in memory. Nothing here reaches the network or AWS. Each
test pairs the answer a shut route gives with the one an open route gives, so a
check that says held whatever it finds fails here.
"""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError

from ithildinruntime.adapters import SsmAnswers
from ithildinruntime.core import BlobMissing, BucketObject, StoreUnavailable
from ithildinruntime.runtime import drill
from ithildinruntime.runtime.deployment import ENVIRONMENTS
from ithildinruntime.runtime.units import container_mounts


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
    }
    assert all(line.held for line in lines)
    (tmp_path / "run/ithildin/forwarder").mkdir(parents=True)
    assert all(line.held for line in drill.mounts(root, "alpha", "shadow"))
    (tmp_path / "run/ithildin/forwarder/refused.json").write_text("{}")
    (failed,) = [line for line in drill.mounts(root, "alpha", "shadow") if not line.held]
    assert "/run/ithildin/forwarder" in failed.tried and "1 entries" in failed.found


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


def test_executions_files_must_be_absent(tmp_path: Path) -> None:
    assert all(line.held for line in drill.units(tmp_path))
    (tmp_path / "run/ithildin/own/execution").mkdir(parents=True)
    (tmp_path / "run/ithildin/own/execution/credentials").write_text("x")
    assert sum(not line.held for line in drill.units(tmp_path)) == 1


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


class Ssm:
    """An SSM client that answers every call with one error code, or allows it."""

    def __init__(self, code: str | None) -> None:
        self.code = code
        self.calls: list[str] = []

    def __getattr__(self, name: str):
        def call(**given):
            self.calls.append(name)
            if self.code is None:
                return {}
            raise ClientError({"Error": {"Code": self.code, "Message": "m"}}, name)

        return call


def test_the_workers_role_is_refused_each_remote_route_and_the_key() -> None:
    refused = Ssm("AccessDeniedException")
    lines = drill.refused(SsmAnswers(refused), "shadow")
    assert all(line.held for line in lines) and len(lines) == 6
    assert refused.calls == [
        "send_command",
        "start_session",
        "get_parameter",
        "get_parameters_by_path",
        "get_parameters_by_path",
        "get_parameter_history",
    ]
    # An unknown instance or a missing parameter means the role was allowed to ask.
    for code in ("InvalidInstanceId", "ParameterNotFound", None):
        assert not any(line.held for line in drill.refused(SsmAnswers(Ssm(code)), "shadow"))


def test_an_ssm_that_does_not_answer_is_no_refusal() -> None:
    class Unreachable:
        def __getattr__(self, name: str):
            def call(**given):
                raise EndpointConnectionError(endpoint_url="https://ssm")

            return call

    lines = drill.refused(SsmAnswers(Unreachable()), "shadow")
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
    assert not line.held and "a switch is set" in line.found


class Bucket:
    def __init__(self, objects: dict[str, list[bytes]], versions: bool = True) -> None:
        self.objects = objects
        self.versions = versions

    def list(self, prefix: str) -> list[str]:
        return sorted(self.objects)

    def read(self, key: str, version: str | None = None) -> BucketObject:
        if key not in self.objects:
            raise BlobMissing(key, "no blob")
        held = self.objects[key]
        n = len(held) - 1 if version is None else int(version)
        named = str(n) if self.versions else None
        return BucketObject(key=key, data=held[n], version=named, sha256="0" * 64)


def test_an_absent_partition_and_a_live_segment_read_again_by_version() -> None:
    live = Bucket({"2026-12-03/a.parquet": [b"a"], "2026-12-03/b.parquet": [b"b0", b"b1"]})
    lines = drill.partition(Bucket({}), live)
    assert [line.held for line in lines] == [True, True, True]
    assert "2 segments, the newest 2026-12-03/b.parquet" in lines[1].found
    # A lake that answers for a partition marketlake never wrote fails.
    lines = drill.partition(Bucket({drill._ABSENT: [b"x"]}), live)
    assert not lines[0].held
    # No segment listed, and a read that names no version, each fail.
    assert not drill.partition(Bucket({}), Bucket({}))[-1].held
    unversioned = Bucket({"2026-12-03/a.parquet": [b"a"]}, versions=False)
    assert not drill.partition(Bucket({}), unversioned)[-1].held


@pytest.mark.parametrize(
    ("argv", "said"),
    [
        (["fence", "--container", "nginx"], "names no ithildin container"),
        (["key", "--container", "ithildin-execution-1"], "key runs in data, alpha"),
        (["switch", "--container", "ithildin-alpha-2"], "switch runs in execution, supervisor"),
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
    monkeypatch.setattr(drill, "_run", lambda check, component, root: lines)
    out = io.StringIO()
    assert drill.main(["fence", "--container", "ithildin-data-1"], out=out) == drill.FAILED
    assert out.getvalue().splitlines() == ["held: a: x", "FAILED: b: y"]
    monkeypatch.setattr(drill, "_run", lambda check, component, root: lines[:1])
    assert drill.main(["fence", "--container", "ithildin-data-1"], out=io.StringIO()) == 0
    monkeypatch.setattr(drill, "_run", lambda check, component, root: [])
    assert drill.main(["fence", "--container", "ithildin-data-1"], out=io.StringIO()) == 1
