"""The VM's provisioning step, `host/ithildin_provision.py`, against a stand-in AWS.

The VM runs the script with the system's Python and no package, so these tests load
it from its file, as tests/test_host_script.py loads the host's own script. Every AWS
answer comes from `Fake`, which records each request it is asked, and every command
the script runs comes from `Commands`. The script's Signature Version 4 is held to
botocore's own signer, and the files it writes to what runtime/settings.py reads.
"""

from __future__ import annotations

import datetime as dt
import http.client
import importlib.util
import json
import os
import re
import signal
import subprocess
import sys
import threading
import tomllib
import urllib.parse
import urllib.request
from collections.abc import Mapping
from pathlib import Path

import pytest
from botocore.auth import S3SigV4Auth, SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials

from ithildinruntime.adapters import clients, time_servers
from ithildinruntime.core import LAUNCH_REFRESH, Mode, Plan, PlanDecision, keys
from ithildinruntime.core.codec import encode
from ithildinruntime.execution import start
from ithildinruntime.execution.runner import Runner, ended_vms
from ithildinruntime.runtime import deployment, entry, settings, units
from ithildinruntime.runtime.deployment import ENVIRONMENTS
from ithildinruntime.runtime.settings import ENDED, LAUNCH
from ithildinruntime.runtime.supervisor.hold import Launch, read_launch

ROOT = Path(__file__).resolve().parent.parent
_SPEC = importlib.util.spec_from_file_location(
    "ithildin_provision", ROOT / "host" / "ithildin_provision.py"
)
assert _SPEC is not None and _SPEC.loader is not None
provision = importlib.util.module_from_spec(_SPEC)
# Its dataclasses read their own module's names, so it is registered before it runs.
sys.modules[_SPEC.name] = provision
_SPEC.loader.exec_module(provision)

NOW = dt.datetime(2026, 12, 2, 14, 5, tzinfo=dt.UTC)
PLAN = keys.plan_key("shadow-a", "2026-12-02")
DIGEST = "sha256:" + "a" * 64
OTHER = "sha256:" + "b" * 64
ACCOUNT = "123456789012"
INSTANCE = "i-0123456789abcdef0"
# A deployment named apart from its environment, so a step that read one for the other fails.
MACHINE = provision.Machine(
    environment="shadow",
    deployment="shadow-a",
    bucket="ithildin-runtime-shadow",
    lake_bucket="lake-bucket",
    lake_prefix="lake",
    group="ithildin-shadow-vm",
    hook="ithildin-shadow-launch",
    parameters="/ithildin/shadow/heartbeat",
)
OWN = provision.Credential("AKIDVM", "vm-secret", "vm-token", NOW + dt.timedelta(hours=6))
USERS = dict(units.USERS)
HOST_USERS = dict(units.HOST_USERS)


# A scaling activity's description and cause on this VM's launch. The description is the form
# AWS's documentation shows, and the cause holds the words the owner read in shadow's group on a
# launch by an instance refresh, with illustrative text around them.
LAUNCHED = f"Launching a new EC2 instance: {INSTANCE}"
REFRESHED = (
    "At 2026-12-03T15:02:11Z an instance was launched in response to an instance refresh. "
    "At 2026-12-03T15:02:13Z an instance was started in response to a difference between "
    "desired and actual capacity, increasing the capacity from 0 to 1."
)
HEALTH = (
    "At 2026-12-03T15:02:11Z an instance was taken out of service in response to an EC2 "
    "health check indicating it has been terminated or stopped. At 2026-12-03T15:02:13Z an "
    "instance was started in response to a difference between desired and actual capacity, "
    "increasing the capacity from 0 to 1."
)


def xml(tag: str, body: str) -> bytes:
    return f'<{tag} xmlns="https://example.amazonaws.com/doc/">{body}</{tag}>'.encode()


class Fake:
    """A stand-in for the instance metadata service, S3, SSM, STS and Auto Scaling."""

    def __init__(self) -> None:
        self.objects: dict[str, tuple[int, bytes]] = {
            "release/pin.json": (200, json.dumps({"digest": DIGEST}).encode()),
            "release/bundle.json": (200, b'{"strategies": "image"}\n'),
            f"release/deploys/{DIGEST}.json": (200, json.dumps({"digest": DIGEST}).encode()),
        }
        self.parameters = {
            "/ithildin/shadow/heartbeat/push_topic": "https://ntfy.example/topic\n",
            "/ithildin/shadow/heartbeat/dead_man": "https://hc-ping.example/uuid",
        }
        self.lasts = dt.timedelta(hours=1)
        self.refused: set[str] = set()
        self.hook: tuple[int, bytes] = (200, xml("CompleteLifecycleActionResponse", ""))
        # The group's scaling activities, one page of (description, cause) pairs per call, in
        # the shape AWS's API reference gives DescribeScalingActivities. By default the first
        # names this VM's launch by an instance refresh.
        self.activities: list[list[tuple[str, str]]] = [[(LAUNCHED, REFRESHED)]]
        self.activities_status = 200
        # The status of an activity by its description, `Successful` where none is named.
        self.status_of: dict[str, str] = {}
        self.pages: list[dict[str, str]] = []
        # The group's instance refreshes, newest first, and its answer to a new size.
        self.refreshes: list[str] = ["Successful", "Failed"]
        self.sized: tuple[int, bytes] = (200, xml("SetDesiredCapacityResponse", ""))
        # Statuses a service answers first, before its usual answer, such as a 503.
        self.first: dict[str, list[int]] = {}
        self.asked: list[urllib.request.Request] = []

    def __call__(self, request: urllib.request.Request, timeout: float) -> tuple[int, bytes]:
        self.asked.append(request)
        parts = urllib.parse.urlsplit(request.full_url)
        host, path = parts.netloc, parts.path
        if host == "169.254.169.254":
            return self.metadata(request, path)
        assert request.get_header("Authorization", "").startswith("AWS4-HMAC-SHA256 Credential=")
        waiting = self.first.get(host.split(".")[0], [])
        if waiting:
            return waiting.pop(0), b"<Error><Code>ServiceUnavailable</Code></Error>"
        if host == "ithildin-runtime-shadow.s3.us-east-1.amazonaws.com":
            # S3 reads the key encoded once, so a colon reaches it as %3A.
            assert ":" not in path, path
            return self.objects.get(
                urllib.parse.unquote(path[1:]), (404, b"<Error><Code>NoSuchKey</Code></Error>")
            )
        form = dict(urllib.parse.parse_qsl((request.data or b"").decode()))
        if host == "ssm.us-east-1.amazonaws.com":
            asked = json.loads(request.data or b"{}")
            assert asked["WithDecryption"] is True
            names = asked["Names"]
            found = [
                {"Name": n, "Value": self.parameters[n]} for n in names if n in self.parameters
            ]
            return 200, json.dumps({"Parameters": found, "InvalidParameters": []}).encode()
        if host == "sts.us-east-1.amazonaws.com":
            role = form["RoleArn"].rsplit("/", 1)[-1]
            if role in self.refused:
                return (
                    403,
                    b"<ErrorResponse><Error><Code>AccessDenied</Code><Message>User: arn:aws:sts::"
                    + ACCOUNT.encode()
                    + b":assumed-role/ithildin-shadow-vm/i-0 is not authorized</Message>"
                    b"</Error></ErrorResponse>",
                )
            expires = (NOW + self.lasts).strftime("%Y-%m-%dT%H:%M:%SZ")
            return 200, xml(
                "AssumeRoleResponse",
                f"<AssumeRoleResult><Credentials><AccessKeyId>AKID{role}</AccessKeyId>"
                f"<SecretAccessKey>secret-{role}</SecretAccessKey>"
                f"<SessionToken>token-{role}</SessionToken>"
                f"<Expiration>{expires}</Expiration></Credentials></AssumeRoleResult>",
            )
        if host == "autoscaling.us-east-1.amazonaws.com":
            if form["Action"] == "DescribeScalingActivities":
                return self.scaling_activities(form)
            if form["Action"] == "DescribeInstanceRefreshes":
                assert form["AutoScalingGroupName"] == MACHINE.group
                members = "".join(
                    f"<member><Status>{one}</Status><StatusReason>Waiting</StatusReason></member>"
                    for one in self.refreshes
                )
                return 200, xml(
                    "DescribeInstanceRefreshesResponse",
                    f"<DescribeInstanceRefreshesResult><InstanceRefreshes>{members}"
                    "</InstanceRefreshes></DescribeInstanceRefreshesResult>",
                )
            if form["Action"] == "SetDesiredCapacity":
                return self.sized
            assert form["Action"] == "CompleteLifecycleAction"
            return self.hook
        raise AssertionError(f"no stand-in for {host}")

    def scaling_activities(self, form: dict[str, str]) -> tuple[int, bytes]:
        """One page of the group's scaling activities, with a NextToken where more follow."""
        self.pages.append(form)
        if self.activities_status != 200:
            return self.activities_status, (
                f"<ErrorResponse><Error><Code>AccessDenied</Code><Message>User: {ACCOUNT} is not "
                "authorized</Message></Error></ErrorResponse>"
            ).encode()
        page = int(form.get("NextToken", "0") or 0)
        members = "".join(
            f"<member><ActivityId>a-{page}-{n}</ActivityId>"
            f"<AutoScalingGroupName>{form['AutoScalingGroupName']}</AutoScalingGroupName>"
            f"<Description>{description}</Description><Cause>{cause}</Cause>"
            f"<StatusCode>{self.status_of.get(description, 'Successful')}</StatusCode></member>"
            for n, (description, cause) in enumerate(self.activities[page])
        )
        more = page + 1 < len(self.activities)
        token = f"<NextToken>{page + 1}</NextToken>" if more else ""
        return 200, (
            '<DescribeScalingActivitiesResponse xmlns="https://ec2.amazonaws.com/doc/2011-01-01/">'
            f"<DescribeScalingActivitiesResult><Activities>{members}</Activities>{token}"
            "</DescribeScalingActivitiesResult></DescribeScalingActivitiesResponse>"
        ).encode()

    def metadata(self, request: urllib.request.Request, path: str) -> tuple[int, bytes]:
        if path == "/latest/api/token":
            assert request.get_method() == "PUT"
            return 200, b"session-token"
        assert request.get_header("X-aws-ec2-metadata-token") == "session-token"
        answers = {
            "/latest/dynamic/instance-identity/document": json.dumps(
                {"accountId": ACCOUNT, "region": "us-east-1", "instanceId": INSTANCE}
            ),
            "/latest/meta-data/iam/security-credentials/": "ithildin-shadow-vm",
            "/latest/meta-data/iam/security-credentials/ithildin-shadow-vm": json.dumps(
                {
                    "AccessKeyId": OWN.access_key,
                    "SecretAccessKey": OWN.secret_key,
                    "Token": OWN.token,
                    "Expiration": "2026-12-02T20:05:00Z",
                }
            ),
        }
        return 200, answers[path].encode()

    def keys(self) -> list[str]:
        return [
            urllib.parse.unquote(urllib.parse.urlsplit(r.full_url).path[1:])
            for r in self.asked
            if ".s3." in r.full_url
        ]

    def sizes(self) -> list[tuple[str, str]]:
        """Each size the script gave a group, with the group's name."""
        forms = [
            dict(urllib.parse.parse_qsl((r.data or b"").decode()))
            for r in self.asked
            if "autoscaling." in r.full_url
        ]
        return [
            (form["AutoScalingGroupName"], form["DesiredCapacity"])
            for form in forms
            if form["Action"] == "SetDesiredCapacity"
        ]


HOST_RELEASE = (ROOT / ".ubuntu-version").read_text().strip()


@pytest.fixture(autouse=True)
def host_release(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The host's os-release, as Ubuntu writes it, for every test that runs the pin check."""
    path = tmp_path_factory.mktemp("os") / "os-release"
    path.write_text(f'PRETTY_NAME="Ubuntu"\nVERSION_ID="{HOST_RELEASE}"\nID=ubuntu\n')
    monkeypatch.setattr(provision, "HOST_OS_RELEASE", path)
    # Shadow's VM layer, whose switch is off, so its caps name no counts.
    caps = path.with_name("caps.toml")
    caps.write_text(units.host_files(ENVIRONMENTS["shadow"])["caps.toml"])
    monkeypatch.setattr(provision, "VM_CAPS", caps)
    return path


class Commands:
    """A stand-in for every command the script runs, answering each by its first words."""

    def __init__(
        self,
        failing: tuple[str, ...] = (),
        code: int = 1,
        *,
        release: str = HOST_RELEASE,
        images: tuple[str, ...] = (),
        states: Mapping[str, str] | None = None,
    ) -> None:
        self.failing = failing
        # What systemd says of a unit, `inactive` where none is named.
        self.states = states or {}
        self.code = code
        # The image's own os-release, and the runtime's images Docker lists beside the
        # one the check admits.
        self.release = release
        self.images = images
        self.ran: list[tuple[list[str], Mapping[str, str] | None]] = []

    def __call__(
        self, argv: list[str], env: Mapping[str, str] | None = None, timeout: int = 60
    ) -> subprocess.CompletedProcess[str]:
        self.ran.append((argv, env))
        said = " ".join(argv)
        failed = any(said.startswith(start) for start in self.failing)
        out = ""
        if not failed and argv[:2] == ["/usr/bin/docker", "create"]:
            out = "c0ffee\n"
        elif not failed and argv[:2] == ["systemctl", "show"]:
            assert argv[2:4] == ["--property=Id", "--property=ActiveState"]
            out = "\n\n".join(
                f"Id={unit}\nActiveState={self.states.get(unit, 'inactive')}" for unit in argv[4:]
            )
        elif not failed and argv[:3] == ["/usr/bin/docker", "cp", "-L"]:
            Path(argv[4]).write_text(f'NAME="Ubuntu"\nVERSION_ID="{self.release}"\n')
        elif not failed and argv[:3] == ["/usr/bin/docker", "image", "ls"]:
            # Docker writes one line per image in the form --format asks for, and an image
            # pulled by tag alone has no digest.
            assert argv[3:] == [
                "--digests",
                "--no-trunc",
                "--format",
                "{{.Repository}}@{{.Digest}}",
                provision.IMAGE,
            ]
            out = "".join(f"{provision.IMAGE}@{d}\n" for d in (DIGEST, *self.images))
            out += f"{provision.IMAGE}@<none>\n"
        return subprocess.CompletedProcess(
            argv, self.code if failed else 0, out, "Error: refused\n" if failed else ""
        )


def aws(fake: Fake, pauses: list[float] | None = None) -> object:
    waits = pauses if pauses is not None else []
    return provision.Aws("us-east-1", OWN, opener=fake, clock=lambda: NOW, pause=waits.append)


# -- what the script shares with the rest of the repository -----------------------------


def test_what_it_trusts_and_pulls_is_what_the_deploy_verifies() -> None:
    deploy = (ROOT / "scripts" / "deploy_shadow.py").read_text()
    assert provision.IMAGE == deployment.IMAGE
    assert f'SIGNER = "{provision.SIGNER}"' in deploy
    assert f'"--source-ref", "{provision.REF}"' in deploy
    assert provision.REPOSITORY == "l3a0/ithildin-runtime"


def test_the_paths_it_writes_are_the_ones_each_container_sees() -> None:
    for key, inside in provision.INSIDE.items():
        assert units.CONTAINER_PATHS[key] == inside, key
    assert provision.OWN == str(Path(units.CONTAINER_PATHS["settings"]).parent)
    assert provision.LAUNCH == str(LAUNCH)
    assert provision.ENDED == str(ENDED)


def test_each_role_it_assumes_is_one_the_bootstrap_creates() -> None:
    roles = (ROOT / "infra" / "modules" / "bootstrap" / "roles.tf").read_text()
    listed = re.search(r"\n  components = \[([^\]]+)\]", roles)
    assert listed is not None
    created = re.findall(r'"([a-z]+)"', listed.group(1))
    users = provision.components(ROOT / "host" / "shadow" / "sysusers.d" / "ithildin.conf")
    assert users == {**USERS, **HOST_USERS}
    assert [c for c in users if c not in provision.NO_ROLE] == created
    assert f"max_session_duration = {int(provision.SESSION.total_seconds())}" in roles


def test_a_file_is_written_again_well_before_the_credential_it_holds_expires() -> None:
    """A client signs with what it read for up to REREAD plus ADVISORY, never knowing the
    real expiry, so after one failed run of the writer the file must still hold that long."""
    assert provision.REREAD == clients.REREAD
    assert provision.ADVISORY == clients._ADVISORY
    assert provision.INTERVAL == dt.timedelta(minutes=units.CREDENTIAL_INTERVAL)
    assert provision.SESSION - 2 * provision.INTERVAL >= provision.REREAD + provision.ADVISORY
    timer = (ROOT / "host" / "shadow" / "systemd" / "ithildin-credentials.timer").read_text()
    assert f"OnUnitActiveSec={units.CREDENTIAL_INTERVAL}min" in timer.splitlines()


# -- the signature -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("service", "method", "url", "body", "headers"),
    [
        (
            "sts",
            "POST",
            "https://sts.us-east-1.amazonaws.com/",
            b"Action=AssumeRole&Version=2011-06-15&RoleArn=arn%3Aaws%3Aiam%3A%3A1%3Arole%2Fx",
            {"Content-Type": "application/x-www-form-urlencoded; charset=utf-8"},
        ),
        (
            "ssm",
            "POST",
            "https://ssm.us-east-1.amazonaws.com/",
            b'{"Names": ["/ithildin/shadow/heartbeat/dead_man"], "WithDecryption": true}',
            {
                "Content-Type": "application/x-amz-json-1.1",
                "X-Amz-Target": "AmazonSSM.GetParameters",
            },
        ),
        (
            "s3",
            "GET",
            "http://ithildin-runtime-shadow.s3.us-east-1.amazonaws.com/release/deploys/"
            + urllib.parse.quote(DIGEST, safe="")
            + ".json",
            b"",
            {},
        ),
        (
            "s3",
            "GET",
            "http://ithildin-runtime-shadow.s3.us-east-1.amazonaws.com/?continuation-token="
            + urllib.parse.quote("1/a+b=", safe="")
            + "&list-type=2&prefix="
            + urllib.parse.quote("heartbeats/shadow/shipper/", safe=""),
            b"",
            {},
        ),
        (
            "s3",
            "PUT",
            "http://ithildin-runtime-shadow.s3.us-east-1.amazonaws.com/heartbeats/shadow/"
            "shipper/20260914T150000000000Z-0a1b2c3d.jsonl",
            b'{"message": "m"}\n',
            {"If-Match": '"0a1b"', "x-amz-checksum-sha256": "x"},
        ),
    ],
)
def test_its_signature_is_botocores(
    service: str, method: str, url: str, body: bytes, headers: dict[str, str]
) -> None:
    signed = provision.sign(
        method,
        url,
        service=service,
        region="us-east-1",
        credential=OWN,
        body=body,
        headers=headers,
        now=NOW,
    )
    request = AWSRequest(method=method, url=url, data=body, headers=dict(headers))
    request.context["timestamp"] = NOW.strftime("%Y%m%dT%H%M%SZ")
    auth = (S3SigV4Auth if service == "s3" else SigV4Auth)(
        Credentials(OWN.access_key, OWN.secret_key, OWN.token), service, "us-east-1"
    )
    auth._modify_request_before_signing(request)
    canonical = auth.canonical_request(request)
    expected = auth.signature(auth.string_to_sign(request, canonical), request)
    names = auth.signed_headers(auth.headers_to_sign(request))
    assert signed["authorization"].endswith(f"SignedHeaders={names}, Signature={expected}")
    assert signed["x-amz-security-token"] == OWN.token


def test_a_write_names_the_object_it_may_replace_and_a_checksum() -> None:
    sent = []

    def opener(request, timeout):
        sent.append(request)
        return answers.pop(0)

    made = provision.Aws("us-east-1", OWN, opener=opener, pause=lambda _: None)
    answers = [(200, b""), (412, b""), (200, b"")]
    # A 412 is a key left as it was, which no caller treats as a failure.
    made.put_object("b", "k", b"body", over=None)
    made.put_object("b", "k", b"body", over=None)
    made.put_object("b", "k", b"", over='"tag"')
    new, _, over = ({k.lower(): v for k, v in r.header_items()} for r in sent)
    assert new["if-none-match"] == "*" and "if-match" not in new
    assert over["if-match"] == '"tag"' and "if-none-match" not in over
    assert new["x-amz-checksum-sha256"] == "Iw2DWNyOiJC0xY3utikS7i8gNXrpKlzIYbmOaP4xrLU="
    assert [r.get_method() for r in sent] == ["PUT"] * 3
    # Each is signed, so S3 refuses a request whose condition or body changed on the way.
    for name in ("if-none-match", "x-amz-checksum-sha256"):
        assert name in new["authorization"].split("SignedHeaders=")[1]


def test_an_answer_cut_short_partway_is_no_answer() -> None:
    def opener(request, timeout):
        raise http.client.IncompleteRead(b"half")

    made = provision.Aws("us-east-1", OWN, opener=opener, pause=lambda _: None)
    with pytest.raises(provision.NoAnswer):
        made.get_object("b", "k")


@pytest.mark.parametrize(("tries", "calls"), [(3, 3), (1, 1)])
def test_no_answer_is_a_failure_of_its_own_and_a_refusal_is_not(tries: int, calls: int) -> None:
    asked = []

    def opener(request, timeout):
        asked.append(request)
        return status, b""

    made = provision.Aws("us-east-1", OWN, opener=opener, pause=lambda _: None, tries=tries)
    status = 503
    with pytest.raises(provision.NoAnswer):
        made.get_object("b", "k")
    assert len(asked) == calls
    asked.clear()
    status = 403
    with pytest.raises(provision.Failed) as refused:
        made.get_object("b", "k")
    assert len(asked) == 1 and not isinstance(refused.value, provision.NoAnswer)


# -- 1. settings -------------------------------------------------------------------------


def provisioned(tmp_path: Path) -> Path:
    root = tmp_path / "run"
    (root / "host").mkdir(parents=True)
    for component in (*USERS, *HOST_USERS):
        (root / "own" / component).mkdir(parents=True)
    return root


def test_every_worker_and_the_forwarder_name_a_heartbeat_and_the_supervisor_none(
    tmp_path: Path,
) -> None:
    root = provisioned(tmp_path)
    provision.write_settings(MACHINE, aws(Fake()), USERS, root, instance=INSTANCE)
    for component in USERS:
        written = (root / "own" / component / "settings.toml").read_text()
        beats = 'heartbeat = "/run/ithildin/beat/heartbeat"' in written.splitlines()
        assert beats == (component != "supervisor"), component


def test_the_settings_step_writes_no_file_for_a_process_that_runs_no_container(
    tmp_path: Path,
) -> None:
    # The host's own processes, which take what they need on their command line.
    assert provision.NO_SETTINGS == set(HOST_USERS)
    root = provisioned(tmp_path)
    users = {**USERS, **HOST_USERS}
    provision.write_settings(MACHINE, aws(Fake()), users, root, instance=INSTANCE)
    for component in HOST_USERS:
        assert list((root / "own" / component).iterdir()) == [], component
    assert (root / "own" / "data" / "settings.toml").exists()


def test_the_settings_step_writes_the_vms_execution_count_where_it_runs_the_layer(
    tmp_path: Path,
) -> None:
    root = provisioned(tmp_path)
    counts = {"vms": 1, "execution": 3}
    provision.write_settings(MACHINE, aws(Fake()), USERS, root, instance=INSTANCE, counts=counts)
    for component in USERS:
        written = tomllib.loads((root / "own" / component / "settings.toml").read_text())
        named = (written.get("layer"), written.get("executions"))
        assert named == ((None, None) if component == "forwarder" else ("release", "3")), component


def launch_file(root: Path) -> str:
    return (root / "own" / "supervisor" / "launch").read_text()


def test_a_vm_an_instance_refresh_launched_hands_the_supervisor_refresh(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = provisioned(tmp_path)
    fake = Fake()
    provision.write_settings(MACHINE, aws(fake), USERS, root, instance=INSTANCE)
    assert launch_file(root) == f"{INSTANCE}\nrefresh\n"
    # The settings step's log names what the file holds, which a person cannot print.
    said = capsys.readouterr().out
    assert f"ithildin-provision: wrote the supervisor's launch file: {INSTANCE} refresh\n" in said
    assert read_launch(root / "own" / "supervisor" / "launch") == Launch(INSTANCE, LAUNCH_REFRESH)
    (asked,) = fake.pages
    assert asked["AutoScalingGroupName"] == MACHINE.group
    assert asked["MaxRecords"] == str(provision.LAUNCH_RECORDS)
    # Only the supervisor's folder holds the launch.
    assert [c for c in USERS if (root / "own" / c / "launch").exists()] == ["supervisor"]


def test_a_vm_launched_for_another_cause_hands_the_supervisor_other(tmp_path: Path) -> None:
    root = provisioned(tmp_path)
    fake = Fake()
    other = "i-0aaaaaaaaaaaaaaaa"
    fake.activities = [
        [
            # Another VM's launch by a refresh, and a launch whose id this VM's id begins.
            (f"Launching a new EC2 instance: {other}", REFRESHED),
            (f"Launching a new EC2 instance: {INSTANCE}f", REFRESHED),
            (f"Terminating EC2 instance: {INSTANCE}", REFRESHED),
            (LAUNCHED, HEALTH),
        ]
    ]
    provision.write_settings(MACHINE, aws(fake), USERS, root, instance=INSTANCE)
    assert launch_file(root) == f"{INSTANCE}\nother\n"


def test_the_read_follows_next_token_to_this_vms_launch(tmp_path: Path) -> None:
    root = provisioned(tmp_path)
    fake = Fake()
    fake.activities = [
        [("Launching a new EC2 instance: i-0bbbbbbbbbbbbbbbb", REFRESHED)],
        [(LAUNCHED, REFRESHED)],
    ]
    provision.write_settings(MACHINE, aws(fake), USERS, root, instance=INSTANCE)
    assert launch_file(root) == f"{INSTANCE}\nrefresh\n"
    assert [page.get("NextToken") for page in fake.pages] == [None, "1"]


def test_no_activity_naming_this_vms_launch_hands_the_supervisor_unfound(tmp_path: Path) -> None:
    root = provisioned(tmp_path)
    fake = Fake()
    fake.activities = [[("Launching a new EC2 instance: i-0bbbbbbbbbbbbbbbb", REFRESHED)]] * (
        provision.LAUNCH_PAGES + 1
    )
    provision.write_settings(MACHINE, aws(fake), USERS, root, instance=INSTANCE)
    assert launch_file(root) == f"{INSTANCE}\nunfound\n"
    assert len(fake.pages) == provision.LAUNCH_PAGES


def test_one_page_with_no_launch_of_this_vm_is_read_once(tmp_path: Path) -> None:
    root = provisioned(tmp_path)
    fake = Fake()
    fake.activities = [[("Launching a new EC2 instance: i-0bbbbbbbbbbbbbbbb", REFRESHED)]]
    provision.write_settings(MACHINE, aws(fake), USERS, root, instance=INSTANCE)
    assert launch_file(root) == f"{INSTANCE}\nunfound\n"
    assert len(fake.pages) == 1


def test_the_refresh_cause_is_matched_whatever_its_case(tmp_path: Path) -> None:
    root = provisioned(tmp_path)
    fake = Fake()
    fake.activities = [
        [
            (
                LAUNCHED,
                REFRESHED.replace(
                    "in response to an instance refresh", "In Response To An Instance Refresh"
                ),
            )
        ]
    ]
    provision.write_settings(MACHINE, aws(fake), USERS, root, instance=INSTANCE)
    assert launch_file(root) == f"{INSTANCE}\nrefresh\n"


@pytest.mark.parametrize("status", [403, 503])
def test_a_read_that_fails_hands_the_supervisor_unread_and_the_step_goes_on(
    tmp_path: Path, status: int, capsys: pytest.CaptureFixture[str]
) -> None:
    root = provisioned(tmp_path)
    fake = Fake()
    fake.activities_status = status
    provision.write_settings(MACHINE, aws(fake), USERS, root, instance=INSTANCE)
    assert launch_file(root) == f"{INSTANCE}\nunread\n"
    assert f"wrote the supervisor's launch file: {INSTANCE} unread" in capsys.readouterr().out
    # The rest of the step still wrote every settings file.
    assert all((root / "own" / c / "settings.toml").exists() for c in USERS)


@pytest.mark.parametrize("component", [c for c in USERS if c not in ("forwarder", "monitoring")])
def test_a_workers_file_is_one_runtime_settings_reads(tmp_path: Path, component: str) -> None:
    root = provisioned(tmp_path)
    provision.write_settings(MACHINE, aws(Fake()), USERS, root, instance=INSTANCE)
    boot = tmp_path / "boot_id"
    boot.write_text("boot-1\n")
    path = root / "own" / component / "settings.toml"
    read = settings.read_settings({settings.SETTINGS_VARIABLE: str(path)}, boot_id=boot)
    assert read.environment.name == "shadow"
    assert read.credentials == Path("/run/ithildin/own/credentials")
    assert (read.lake_bucket, read.lake_prefix) == ("lake-bucket", "lake")
    assert path.stat().st_mode & 0o777 == 0o400
    # The runner's facts come from the environment, which an older host hands none of.
    assert read.runner == Runner(None, "boot-1", None, None, None)
    handed = {
        settings.SETTINGS_VARIABLE: str(path),
        "ITHILDIN_VM": INSTANCE,
        "ITHILDIN_CONTAINER": f"ithildin-{component}-1",
        "INVOCATION_ID": "a" * 32,
        "ITHILDIN_RESTARTS": "4",
    }
    read = settings.read_settings(handed, boot_id=boot)
    assert read.runner == Runner(INSTANCE, "boot-1", f"ithildin-{component}-1", "a" * 32, 4)


def test_the_instance_id_goes_where_only_root_reads_and_no_container_mounts(
    tmp_path: Path,
) -> None:
    root = provisioned(tmp_path)
    provision.write_settings(MACHINE, aws(Fake()), USERS, root, instance=INSTANCE)
    written = root / "host" / "instance"
    assert written.read_text() == INSTANCE + "\n"
    assert written.stat().st_mode & 0o777 == 0o400
    assert units.INSTANCE_FILE == "/run/ithildin/host/instance"
    for mounts in units.container_mounts(ENVIRONMENTS["shadow"]).values():
        assert not any(units.INSTANCE_FILE.startswith(target + "/") for target in mounts)


def test_an_instance_id_of_any_other_form_is_refused_before_anything_is_written(
    tmp_path: Path,
) -> None:
    root = provisioned(tmp_path)
    with pytest.raises(provision.Failed, match="no instance id of EC2's form"):
        provision.write_settings(MACHINE, aws(Fake()), USERS, root, instance="i-0; touch made")
    assert not list(root.rglob("*.toml")) and not (root / "host" / "instance").exists()


def test_monitorings_and_the_forwarders_files_hold_the_keys_their_readers_read(
    tmp_path: Path,
) -> None:
    root = provisioned(tmp_path)
    provision.write_settings(MACHINE, aws(Fake()), USERS, root, instance=INSTANCE)

    def keys(component: str) -> set[str]:
        text = (root / "own" / component / "settings.toml").read_text()
        return {line.split(" = ")[0] for line in text.splitlines()}

    # A VM whose switch is off writes neither key of the release's layer.
    worker = {*settings._REQUIRED, *settings._ON_AWS, *settings._OPTIONAL} - {"layer", "executions"}
    assert keys("monitoring") == worker | set(settings._MONITORING_REQUIRED)
    assert keys("forwarder") == {*settings._FORWARDER_REQUIRED, *settings._FORWARDER_OPTIONAL}
    own = root / "own"
    assert (own / "monitoring" / "dead_man").read_text() == "https://hc-ping.example/uuid\n"
    assert (own / "forwarder" / "push_topic").read_text() == "https://ntfy.example/topic\n"
    assert not (own / "data" / "push_topic").exists()
    host = (root / "host" / "settings.toml").read_text()
    assert host == f'environment = "shadow"\npush_topic = "{root / "host" / "push_topic"}"\n'


def test_an_address_that_is_not_one_https_address_writes_nothing(tmp_path: Path) -> None:
    root = provisioned(tmp_path)
    fake = Fake()
    fake.parameters["/ithildin/shadow/heartbeat/dead_man"] = "http://hc-ping.example/uuid"
    with pytest.raises(provision.Failed, match="dead_man holds no one https address"):
        provision.write_settings(MACHINE, aws(fake), USERS, root, instance=INSTANCE)
    assert not list(root.rglob("*.toml"))


def test_a_parameter_the_store_lacks_fails(tmp_path: Path) -> None:
    fake = Fake()
    del fake.parameters["/ithildin/shadow/heartbeat/push_topic"]
    with pytest.raises(provision.Failed, match="holds no /ithildin/shadow/heartbeat/push_topic"):
        provision.write_settings(
            MACHINE, aws(fake), USERS, provisioned(tmp_path), instance=INSTANCE
        )


# -- 2. credentials ----------------------------------------------------------------------

IDENTITY = provision.Identity(ACCOUNT, "us-east-1", INSTANCE)


def test_each_process_but_the_forwarder_gets_its_own_roles_credential(tmp_path: Path) -> None:
    root = provisioned(tmp_path)
    fake = Fake()
    assert provision.write_credentials(MACHINE, IDENTITY, aws(fake), USERS, root) == []
    for component in USERS:
        path = root / "own" / component / "credentials"
        if component == "forwarder":
            assert not path.exists()
            continue
        role = f"ithildin-shadow-{component}"
        read = clients.read_credential_file(path)
        assert (read["access_key"], read["secret_key"], read["token"]) == (
            f"AKID{role}",
            f"secret-{role}",
            f"token-{role}",
        )
        assert path.stat().st_mode & 0o777 == 0o400
    asked = [
        dict(urllib.parse.parse_qsl(r.data.decode()))
        for r in fake.asked
        if r.full_url.startswith("https://sts.")
    ]
    assert [a["RoleArn"] for a in asked] == [
        f"arn:aws:iam::{ACCOUNT}:role/ithildin-shadow-{c}" for c in USERS if c != "forwarder"
    ]
    assert {a["DurationSeconds"] for a in asked} == {"3600"}


def test_a_credential_too_short_lived_for_the_clients_hold_is_refused(tmp_path: Path) -> None:
    root = provisioned(tmp_path)
    fake = Fake()
    fake.lasts = 2 * provision.INTERVAL + provision.REREAD + provision.ADVISORY
    assert provision.write_credentials(MACHINE, IDENTITY, aws(fake), USERS, root) == []
    fake.lasts -= dt.timedelta(seconds=1)
    for path in root.glob("own/*/credentials"):
        path.unlink()
    assert len(provision.write_credentials(MACHINE, IDENTITY, aws(fake), USERS, root)) == 8
    assert not list(root.glob("own/*/credentials"))


def test_one_refused_role_still_writes_the_others_and_fails(tmp_path: Path) -> None:
    root = provisioned(tmp_path)
    fake = Fake()
    fake.refused = {"ithildin-shadow-execution"}
    assert provision.write_credentials(MACHINE, IDENTITY, aws(fake), USERS, root) == [
        "execution: sts refused AssumeRole with 403 AccessDenied"
    ]
    assert not (root / "own" / "execution" / "credentials").exists()
    assert (root / "own" / "data" / "credentials").exists()


def test_a_link_where_the_file_goes_is_replaced_and_never_followed(tmp_path: Path) -> None:
    root = provisioned(tmp_path)
    target = tmp_path / "elsewhere"
    target.write_text("kept\n")
    (root / "own" / "data" / "credentials.part").symlink_to(target)
    (root / "own" / "data" / "credentials").symlink_to(target)
    provision.write_credentials(MACHINE, IDENTITY, aws(Fake()), USERS, root)
    assert target.read_text() == "kept\n"
    assert not (root / "own" / "data" / "credentials").is_symlink()


# -- 3. the pin --------------------------------------------------------------------------


def plan_of(release: str) -> bytes:
    plan = Plan(
        format=2,
        deployment="shadow-a",
        run="2026-12-02",
        mode=Mode.SHADOW,
        release=release,
        decisions=(PlanDecision(NOW, ("s",)),),
        pings=(),
    )
    return encode(plan)


def test_with_no_plan_today_the_run_starts_on_the_pin(tmp_path: Path) -> None:
    root = provisioned(tmp_path)
    (root / "pin").mkdir()
    fake, commands = Fake(), Commands()
    assert provision.write_pin(MACHINE, aws(fake), commands, root) == DIGEST
    assert (root / "pin" / "pin").read_text() == DIGEST + "\n"
    # The pin is read by every user, since each container reads it as its own.
    assert (root / "pin" / "pin").stat().st_mode & 0o777 == 0o444
    assert fake.keys() == [
        PLAN,
        keys.release_pin_key(),
        keys.blocked_record_key(DIGEST),
        keys.deploy_record_key(DIGEST),
        # And whose strategies it runs, from the plan or else the strategies' pin.
        PLAN,
        keys.bundle_pin_key(),
    ]
    assert (root / "pin" / "strategies").read_text() == "image\n"
    assert (root / "pin" / "strategies").stat().st_mode & 0o777 == 0o444
    verify, env = commands.ran[0]
    assert verify == [
        "/usr/bin/gh",
        "attestation",
        "verify",
        f"oci://{deployment.IMAGE}@{DIGEST}",
        "--bundle-from-oci",
        "--repo",
        "l3a0/ithildin-runtime",
        "--signer-workflow",
        "l3a0/ithildin-runtime/.github/workflows/sign.yml",
        "--source-ref",
        "refs/heads/main",
        "--custom-trusted-root",
        "/usr/lib/ithildin/trusted_root.jsonl",
    ]
    assert env is not None and env["GH_TOKEN"] == "none"
    assert commands.ran[1][0][-1] == f"{deployment.IMAGE}@{DIGEST}"


def test_with_a_plan_today_the_run_starts_on_the_plans_release_checked_the_same_way(
    tmp_path: Path,
) -> None:
    """A VM that boots mid-session after a merge moved the pin joins the run on its release."""
    root = provisioned(tmp_path)
    (root / "pin").mkdir()
    fake, commands = Fake(), Commands()
    fake.objects["release/pin.json"] = (200, json.dumps({"digest": OTHER}).encode())
    fake.objects[PLAN] = (200, plan_of(DIGEST))
    assert provision.write_pin(MACHINE, aws(fake), commands, root) == DIGEST
    assert "release/pin.json" not in fake.keys()
    assert commands.ran[0][0][3] == f"oci://{deployment.IMAGE}@{DIGEST}"


def test_the_session_date_is_the_exchanges() -> None:
    late = dt.datetime(2026, 12, 3, 3, 0, tzinfo=dt.UTC)
    assert provision.session_date(late) == "2026-12-02"


def test_a_plans_release_with_no_record_is_not_trusted(tmp_path: Path) -> None:
    fake = Fake()
    fake.objects[PLAN] = (200, plan_of(OTHER))
    with pytest.raises(provision.Untrusted, match="release pin not trusted: .* no deploy or"):
        provision.write_pin(MACHINE, aws(fake), Commands(), provisioned(tmp_path))


def test_a_promotion_record_admits_a_digest(tmp_path: Path) -> None:
    root = provisioned(tmp_path)
    (root / "pin").mkdir()
    fake = Fake()
    del fake.objects[f"release/deploys/{DIGEST}.json"]
    fake.objects[f"release/promotions/{DIGEST}.json"] = (
        200,
        json.dumps({"digest": DIGEST}).encode(),
    )
    assert provision.write_pin(MACHINE, aws(fake), Commands(), root) == DIGEST


def test_a_record_naming_another_digest_admits_nothing(tmp_path: Path) -> None:
    fake = Fake()
    fake.objects[f"release/deploys/{DIGEST}.json"] = (200, json.dumps({"digest": OTHER}).encode())
    with pytest.raises(provision.Untrusted, match="names another digest"):
        provision.write_pin(MACHINE, aws(fake), Commands(), provisioned(tmp_path))


def test_an_attestation_that_fails_writes_no_pin_and_pulls_nothing(tmp_path: Path) -> None:
    root = provisioned(tmp_path)
    (root / "pin").mkdir()
    commands = Commands(failing=("/usr/bin/gh",))
    with pytest.raises(provision.Untrusted, match="release pin not trusted"):
        provision.write_pin(MACHINE, aws(Fake()), commands, root)
    assert not (root / "pin" / "pin").exists()
    assert len(commands.ran) == 1


@pytest.mark.parametrize(
    "stored",
    [
        None,
        (200, b"{}"),
        (200, b"not json"),
        (200, json.dumps({"digest": "sha256:short"}).encode()),
    ],
)
def test_a_pin_missing_or_unreadable_is_said_so(tmp_path: Path, stored: object) -> None:
    fake = Fake()
    if stored is None:
        del fake.objects["release/pin.json"]
    else:
        fake.objects["release/pin.json"] = stored  # type: ignore[assignment]
    with pytest.raises(provision.Unread, match="^release pin missing or unreadable"):
        provision.write_pin(MACHINE, aws(fake), Commands(), provisioned(tmp_path))


@pytest.mark.parametrize("key", [PLAN, keys.release_pin_key(), keys.blocked_record_key(DIGEST)])
def test_a_read_the_bucket_refuses_is_unreadable_never_absent(tmp_path: Path, key: str) -> None:
    fake = Fake()
    fake.objects[key] = (403, b"<Error><Code>AccessDenied</Code></Error>")
    # A refused block record is no proof of no block, so it refuses the digest.
    kind = provision.Untrusted if "blocked" in key else provision.Unread
    with pytest.raises(kind, match="AccessDenied"):
        provision.write_pin(MACHINE, aws(fake), Commands(), provisioned(tmp_path))


def test_the_pin_unit_is_part_of_the_run_and_its_starts_require_it() -> None:
    systemd = ROOT / "host" / "shadow" / "systemd"
    pin = (systemd / "ithildin-pin.service").read_text().splitlines()
    assert "PartOf=ithildin.target" in pin and "RemainAfterExit=yes" in pin
    for name in ("supervisor", "forwarder"):
        lines = (systemd / f"ithildin-{name}.service").read_text().splitlines()
        assert "Requires=ithildin-pin.service" in lines
        assert "After=docker.service ithildin-pin.service" in lines


@pytest.mark.parametrize("name", ["settings", "firewall", "credentials", "pin", "hook", "clock"])
def test_each_provisioning_unit_pages_on_failure_and_has_a_start_limit(name: str) -> None:
    lines = (ROOT / "host" / "shadow" / "systemd" / f"ithildin-{name}.service").read_text()
    assert "OnFailure=ithildin-alarm@%n.service" in lines.splitlines()
    assert re.search(r"^StartLimitIntervalSec=\d+[dh]$", lines, re.M)
    assert re.search(r"^StartLimitBurst=\d+$", lines, re.M)
    assert f"ExecStart=/usr/bin/python3 {units.PROVISION_SCRIPT} {name}" in lines.splitlines()


# -- 4. the firewall ---------------------------------------------------------------------


def test_only_root_reaches_the_metadata_service_and_no_container_does() -> None:
    commands = Commands(failing=("iptables -w 30 -C", "ip6tables -w 30 -C"))
    provision.write_firewall(commands)
    inserted = [argv for argv, _ in commands.ran if "-I" in argv]
    v4, v6 = "169.254.169.254/32", "fd00:ec2::254/128"
    owner = ["-m", "owner", "!", "--uid-owner", "0", "-j", "REJECT"]
    assert inserted == [
        ["iptables", "-w", "30", "-I", "OUTPUT", "1", "-d", v4, *owner],
        ["iptables", "-w", "30", "-I", "DOCKER-USER", "1", "-d", v4, "-j", "DROP"],
        ["ip6tables", "-w", "30", "-I", "OUTPUT", "1", "-d", v6, *owner],
        ["ip6tables", "-w", "30", "-I", "DOCKER-USER", "1", "-d", v6, "-j", "DROP"],
    ]
    # The time server beside it stays reachable from every container.
    assert not any("169.254.0.0" in word for argv, _ in commands.ran for word in argv)


def test_a_rule_already_held_is_not_added_twice() -> None:
    commands = Commands()
    provision.write_firewall(commands)
    assert all("-C" in argv for argv, _ in commands.ran)


def test_a_rule_refused_fails_the_step() -> None:
    commands = Commands(failing=("iptables -w", "ip6tables -w"))
    with pytest.raises(provision.Failed, match="iptables refused the rule on OUTPUT"):
        provision.write_firewall(commands)


# -- 5. the hook and the commands --------------------------------------------------------


def test_the_hook_completes_once_the_release_is_verified_and_pulled() -> None:
    fake, commands = Fake(), Commands()
    provision.checked(MACHINE, aws(fake), commands)
    assert aws(fake).complete_hook(MACHINE.group, MACHINE.hook, INSTANCE)  # type: ignore[attr-defined]
    form = dict(urllib.parse.parse_qsl(fake.asked[-1].data.decode()))
    assert form == {
        "Action": "CompleteLifecycleAction",
        "Version": "2011-01-01",
        "AutoScalingGroupName": "ithildin-shadow-vm",
        "LifecycleHookName": "ithildin-shadow-launch",
        "InstanceId": INSTANCE,
        "LifecycleActionResult": "CONTINUE",
    }


def test_a_boot_with_no_hook_waiting_passes_and_another_refusal_fails() -> None:
    fake = Fake()
    fake.hook = (
        400,
        b"<ErrorResponse><Error><Code>ValidationError</Code><Message>No active Lifecycle "
        b"Action found with instance ID i-0123456789abcdef0</Message></Error></ErrorResponse>",
    )
    assert not aws(fake).complete_hook("g", "h", INSTANCE)  # type: ignore[attr-defined]
    fake.hook = (400, b"<ErrorResponse><Error><Code>ValidationError</Code></Error></ErrorResponse>")
    with pytest.raises(provision.Failed, match="refused CompleteLifecycleAction with 400"):
        aws(fake).complete_hook("g", "h", INSTANCE)  # type: ignore[attr-defined]


def abandon(fake: Fake, *names: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> int:
    # The start-up data can abandon before machine.toml is installed, so none is readable.
    monkeypatch.setattr(provision, "RELEASE_VALUES", tmp_path / "absent.toml")
    monkeypatch.setattr(provision, "CONFIG", tmp_path / "absent-too.toml")
    return provision.main(
        ["abandon", *names], clock=lambda: NOW, opener=fake, runner=Commands(), pause=lambda _: None
    )


def test_abandon_ends_the_launch_hook_on_the_group_and_hook_it_is_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = Fake()
    names = ("--group", "ithildin-shadow-vm", "--hook", "ithildin-shadow-launch")
    assert abandon(fake, *names, monkeypatch=monkeypatch, tmp_path=tmp_path) == 0
    calls = [r for r in fake.asked if r.full_url.startswith("https://autoscaling.")]
    assert len(calls) == 1
    assert dict(urllib.parse.parse_qsl(calls[0].data.decode())) == {
        "Action": "CompleteLifecycleAction",
        "Version": "2011-01-01",
        "AutoScalingGroupName": "ithildin-shadow-vm",
        "LifecycleHookName": "ithildin-shadow-launch",
        "InstanceId": INSTANCE,
        "LifecycleActionResult": "ABANDON",
    }
    assert capsys.readouterr().out.strip().splitlines() == [
        "ithildin-provision: abandoned the launch hook, so the group ends this VM"
    ]


def test_abandon_on_a_boot_with_no_hook_waiting_passes_and_another_refusal_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    names = ("--group", "g", "--hook", "h")
    fake = Fake()
    fake.hook = (
        400,
        b"<ErrorResponse><Error><Code>ValidationError</Code><Message>No active Lifecycle "
        b"Action found with instance ID i-0123456789abcdef0</Message></Error></ErrorResponse>",
    )
    assert abandon(fake, *names, monkeypatch=monkeypatch, tmp_path=tmp_path) == 0
    assert capsys.readouterr().out.strip().splitlines() == [
        "ithildin-provision: no launch hook waits on this instance, so nothing was abandoned"
    ]
    fake = Fake()
    fake.hook = (
        403,
        b"<ErrorResponse><Error><Code>AccessDenied</Code><Message>User: arn:aws:sts::"
        + ACCOUNT.encode()
        + b":assumed-role/ithildin-shadow-vm/"
        + INSTANCE.encode()
        + b" is not authorized</Message></Error></ErrorResponse>",
    )
    assert abandon(fake, *names, monkeypatch=monkeypatch, tmp_path=tmp_path) == 1
    said = capsys.readouterr().out
    # One line, with AWS's code and never its message, which names the account.
    assert said.strip().splitlines() == [
        "ithildin-provision: autoscaling refused CompleteLifecycleAction with 403 AccessDenied"
    ]
    assert ACCOUNT not in said and INSTANCE not in said


@pytest.mark.parametrize(
    "names",
    [
        (),
        ("--group", "ithildin-shadow-vm"),
        ("--hook", "ithildin-shadow-launch"),
        ("--group", "Not A Name", "--hook", "ithildin-shadow-launch"),
        ("--group", "ithildin-shadow-vm", "--hook", ""),
    ],
)
def test_abandon_without_a_group_and_a_hook_asks_nothing_of_aws(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, names: tuple[str, ...]
) -> None:
    fake = Fake()
    assert abandon(fake, *names, monkeypatch=monkeypatch, tmp_path=tmp_path) == 1
    assert fake.asked == []


def test_a_command_says_why_it_failed_in_one_line_that_names_no_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    machine_files(tmp_path, monkeypatch)
    fake = Fake()
    del fake.objects["release/pin.json"]
    assert (
        provision.main(
            ["pin"], clock=lambda: NOW, opener=fake, runner=Commands(), pause=lambda _: None
        )
        == 1
    )
    said = capsys.readouterr().out
    assert said.strip().splitlines() == [
        "ithildin-provision: release pin missing or unreadable: the bucket holds no pin"
    ]
    assert ACCOUNT not in said


def machine_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    """Both files the step reads its values from, and the run's folders, under `tmp_path`."""
    values = vars(MACHINE)
    release, config = tmp_path / "machine.toml", tmp_path / "provision.toml"
    release.write_text(provision.toml({k: values[k] for k in provision.FROM_RELEASE}))
    config.write_text(provision.toml({k: values[k] for k in provision.FROM_MACHINE}))
    monkeypatch.setattr(provision, "RELEASE_VALUES", release)
    monkeypatch.setattr(provision, "CONFIG", config)
    monkeypatch.setattr(provision, "RUN", provisioned(tmp_path))
    (provision.RUN / "pin").mkdir()
    monkeypatch.setattr(
        provision, "SYSUSERS", ROOT / "host" / "shadow" / "sysusers.d" / "ithildin.conf"
    )
    return release, config


def test_each_machine_file_names_its_values_and_nothing_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release, config = machine_files(tmp_path, monkeypatch)
    assert provision.read_machine() == MACHINE
    config.write_text(config.read_text() + 'bucket = "ithildin-runtime-shadow"\n')
    with pytest.raises(provision.Failed, match=r"names keys \['bucket'\]"):
        provision.read_machine()
    config.write_text(provision.toml({"lake_bucket": "../etc", "lake_prefix": "lake"}))
    with pytest.raises(provision.Failed, match="lake_bucket is not a name"):
        provision.read_machine()


def _actions(statement: Mapping[str, object]) -> list[str]:
    action = statement.get("Action", [])
    return [action] if isinstance(action, str) else list(action)  # type: ignore[arg-type]


@pytest.mark.parametrize("name", ["shadow", "paper"])
def test_the_environments_values_come_from_the_releases_table(name: str) -> None:
    """The committed file holds what the table, the bootstrap and the parameters' path say."""
    place = deployment.ENVIRONMENTS[name]
    committed = (ROOT / "host" / name / "machine.toml").read_text()
    read = provision._keys(ROOT / "host" / name / "machine.toml", provision.FROM_RELEASE)
    assert committed == units.host_files(place)["machine.toml"]
    assert (read["environment"], read["deployment"], read["bucket"]) == (
        place.name,
        place.deployment.name,
        place.bucket,
    )
    # The VM's role as the bootstrap module renders it for this environment, which the module's
    # own tests pin whole.
    policies = ROOT / "infra" / "modules" / "bootstrap" / "tests" / "policies" / name
    vm = json.loads((policies / "vm.json").read_text())["Statement"]
    (hook,) = [s for s in vm if s["Sid"] == "CompleteItsGroupsLaunchHook"]
    assert [r.rsplit("/", 1)[1] for r in hook["Resource"]] == [read["group"]]
    # The one read of why the group launched this VM: AWS's service authorization reference
    # lists no resource type or condition key for it, so only the region narrows it, and no
    # other statement of the VM's role grants it.
    (launch,) = [s for s in vm if s["Sid"] == "ReadWhyItsGroupLaunchedIt"]
    assert (launch["Effect"], launch["Action"], launch["Resource"]) == (
        "Allow",
        ["autoscaling:DescribeScalingActivities"],
        ["*"],
    )
    assert launch["Condition"] == {"StringEquals": {"aws:RequestedRegion": "us-east-1"}}
    granting = [s["Sid"] for s in vm if any("autoscaling:Describe" in a for a in _actions(s))]
    assert granting == ["ReadWhyItsGroupLaunchedIt"]
    (reads,) = [s for s in vm if s["Sid"] == "ReadThePingAndPushAddresses"]
    assert [r.split(":parameter", 1)[1] for r in reads["Resource"]] == [f"{read['parameters']}/*"]
    assert "ci" not in {p.name for p in (ROOT / "host").iterdir() if (p / "machine.toml").exists()}


# -- round 1 of the review: what each command does end to end ----------------------------


def ran_hook(fake: Fake) -> bool:
    return any(r.full_url.startswith("https://autoscaling.") for r in fake.asked)


@pytest.mark.parametrize("failing", ["/usr/bin/gh", "/usr/bin/docker"])
def test_the_hook_completes_nothing_unless_the_release_is_verified_and_pulled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    machine_files(tmp_path, monkeypatch)
    fake = Fake()
    assert (
        provision.main(
            ["hook"],
            clock=lambda: NOW,
            opener=fake,
            runner=Commands((failing,)),
            pause=lambda _: None,
        )
        == 1
    )
    assert not ran_hook(fake)
    fake = Fake()
    assert (
        provision.main(
            ["hook"], clock=lambda: NOW, opener=fake, runner=Commands(), pause=lambda _: None
        )
        == 0
    )
    assert ran_hook(fake)
    # The hook command puts a verified VM in service. It never abandons one.
    [completed] = [r for r in fake.asked if r.full_url.startswith("https://autoscaling.")]
    assert dict(urllib.parse.parse_qsl(completed.data.decode()))["LifecycleActionResult"] == (
        "CONTINUE"
    )


def test_a_pull_that_keeps_failing_writes_no_pin_after_every_try(tmp_path: Path) -> None:
    root = provisioned(tmp_path)
    (root / "pin").mkdir()
    commands, pauses = Commands(("/usr/bin/docker",)), []
    with pytest.raises(provision.Failed, match="could not be pulled after 3 tries: Error: refused"):
        provision.write_pin(MACHINE, aws(Fake(), pauses), commands, root)
    pulls = [argv for argv, _ in commands.ran if argv[0] == "/usr/bin/docker"]
    assert len(pulls) == provision.TRIES and pauses == [provision.PAUSE] * (provision.TRIES - 1)
    assert not (root / "pin" / "pin").exists()


def test_a_refused_role_fails_the_command_and_its_line_names_no_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    machine_files(tmp_path, monkeypatch)
    fake = Fake()
    fake.refused = {"ithildin-shadow-execution", "ithildin-shadow-monitoring"}
    assert provision.main(["credentials"], clock=lambda: NOW, opener=fake, runner=Commands()) == 1
    said = capsys.readouterr().out
    assert (
        "no credential written for execution: sts refused AssumeRole with 403 AccessDenied" in said
    )
    # The last line, which a page quotes, carries the first reason.
    assert said.splitlines()[-1] == (
        "ithildin-provision: 2 processes have no fresh credential, the first execution: "
        "sts refused AssumeRole with 403 AccessDenied"
    )
    assert ACCOUNT not in said
    assert provision.main(["credentials"], clock=lambda: NOW, opener=Fake(), runner=Commands()) == 0


def test_the_settings_command_writes_the_hosts_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    machine_files(tmp_path, monkeypatch)
    assert provision.main(["settings"], clock=lambda: NOW, opener=Fake(), runner=Commands()) == 0
    host = provision.RUN / "host" / "settings.toml"
    assert host.read_text().startswith('environment = "shadow"\n')
    # The instance id the metadata service gave, for execution's start command to read.
    assert (provision.RUN / "host" / "instance").read_text() == INSTANCE + "\n"


def test_a_fault_outside_the_steps_own_ends_in_one_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    machine_files(tmp_path, monkeypatch)
    monkeypatch.setattr(provision, "SYSUSERS", tmp_path / "absent.conf")
    assert provision.main(["settings"], clock=lambda: NOW, opener=Fake(), runner=Commands()) == 1
    assert capsys.readouterr().out == "ithildin-provision: settings failed: FileNotFoundError\n"


def test_each_file_belongs_to_its_own_user_and_the_hosts_to_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    owners: dict[str, int] = {}
    real = os.open

    def opened(path: object, *args: object, **named: object) -> int:
        fd = real(path, *args, **named)  # type: ignore[arg-type]
        if Path(str(path)).is_relative_to(root):
            names[fd] = Path(str(path)).relative_to(root).as_posix().removesuffix(".part")
        return fd

    names: dict[int, str] = {}
    root = provisioned(tmp_path)
    (root / "pin").mkdir()
    monkeypatch.setattr(provision.os, "open", opened)
    monkeypatch.setattr(provision.os, "geteuid", lambda: 0)
    monkeypatch.setattr(
        provision.os, "fchown", lambda fd, uid, gid: owners.update({names[fd]: uid})
    )
    provision.write_settings(MACHINE, aws(Fake()), USERS, root, instance=INSTANCE)
    provision.write_credentials(MACHINE, IDENTITY, aws(Fake()), USERS, root)
    provision.write_pin(MACHINE, aws(Fake()), Commands(), root)
    for component, uid in USERS.items():
        assert owners[f"own/{component}/settings.toml"] == uid
        if component == "supervisor":
            assert owners[f"own/{component}/launch"] == uid
        if component != "forwarder":
            assert owners[f"own/{component}/credentials"] == uid
    assert owners["host/settings.toml"] == owners["host/push_topic"] == owners["pin/pin"] == 0


def test_each_folder_holds_exactly_its_own_files(tmp_path: Path) -> None:
    root = provisioned(tmp_path)
    provision.write_settings(MACHINE, aws(Fake()), USERS, root, instance=INSTANCE)
    provision.write_credentials(MACHINE, IDENTITY, aws(Fake()), USERS, root)
    held = {c: sorted(p.name for p in (root / "own" / c).iterdir()) for c in USERS}
    for component, names in held.items():
        expected = {"settings.toml"} | ({"credentials"} if component != "forwarder" else set())
        expected |= {"push_topic"} if component in ("forwarder", "monitoring") else set()
        expected |= {"dead_man"} if component == "monitoring" else set()
        expected |= {"launch"} if component == "supervisor" else set()
        assert names == sorted(expected), component


def test_a_server_error_is_tried_again_and_a_lasting_one_fails() -> None:
    fake, pauses = Fake(), []
    fake.first["ssm"] = [503, 503]
    found = aws(fake, pauses).parameters(["/ithildin/shadow/heartbeat/dead_man"])  # type: ignore[attr-defined]
    assert found and pauses == [provision.PAUSE, provision.PAUSE]
    fake.first["ssm"] = [503, 503, 503]
    with pytest.raises(
        provision.Failed, match="ssm did not answer after 3 tries, the last with 503"
    ):
        aws(fake).parameters(["/ithildin/shadow/heartbeat/dead_man"])  # type: ignore[attr-defined]


@pytest.mark.parametrize("digest", ["sha256:" + "a" * 63, "sha256:" + "a" * 65, " " + DIGEST])
def test_a_digest_of_any_other_length_is_unreadable(tmp_path: Path, digest: str) -> None:
    fake = Fake()
    fake.objects["release/pin.json"] = (200, json.dumps({"digest": digest}).encode())
    with pytest.raises(provision.Unread, match="names no one sha256 digest"):
        provision.write_pin(MACHINE, aws(fake), Commands(), provisioned(tmp_path))


@pytest.mark.parametrize("named_by", ["pin", "plan"])
def test_a_digest_a_rollback_blocked_is_never_trusted(tmp_path: Path, named_by: str) -> None:
    fake = Fake()
    if named_by == "plan":
        fake.objects[PLAN] = (200, plan_of(DIGEST))
    fake.objects[keys.blocked_record_key(DIGEST)] = (200, b"{}")
    with pytest.raises(provision.Untrusted, match="a rollback blocked it"):
        provision.write_pin(MACHINE, aws(fake), Commands(), provisioned(tmp_path))


@pytest.mark.parametrize("code", [124, 127])
def test_a_verifier_that_never_answered_says_so_rather_than_distrust(
    tmp_path: Path, code: int
) -> None:
    with pytest.raises(provision.Failed, match="did not run to an answer") as raised:
        provision.write_pin(
            MACHINE, aws(Fake()), Commands(("/usr/bin/gh",), code), provisioned(tmp_path)
        )
    assert not isinstance(raised.value, provision.Untrusted)


def test_a_refused_attestation_says_what_the_verifier_said(tmp_path: Path) -> None:
    with pytest.raises(provision.Untrusted, match="was verified: Error: refused$"):
        provision.write_pin(MACHINE, aws(Fake()), Commands(("/usr/bin/gh",)), provisioned(tmp_path))


@pytest.mark.parametrize(
    "at",
    [
        dt.datetime(2026, 12, 3, 4, 59, tzinfo=dt.UTC),
        dt.datetime(2026, 12, 3, 5, 0, tzinfo=dt.UTC),
        dt.datetime(2026, 3, 8, 6, 59, tzinfo=dt.UTC),
        dt.datetime(2026, 3, 8, 7, 0, tzinfo=dt.UTC),
        dt.datetime(2026, 11, 1, 3, 59, tzinfo=dt.UTC),
        dt.datetime(2026, 11, 1, 4, 0, tzinfo=dt.UTC),
    ],
)
def test_the_run_is_named_by_the_entry_points_trading_day(at: dt.datetime) -> None:
    assert provision.session_date(at) == entry.trading_day(at).isoformat()


def test_two_roles_from_the_metadata_service_are_refused() -> None:
    fake = Fake()
    answer = fake.metadata

    def two(request: urllib.request.Request, path: str) -> tuple[int, bytes]:
        if path == "/latest/meta-data/iam/security-credentials/":
            return 200, b"one\ntwo"
        return answer(request, path)

    fake.metadata = two  # type: ignore[method-assign]
    with pytest.raises(provision.Failed, match="names no one role"):
        provision.metadata(fake)


def test_each_unit_gives_its_step_longer_than_its_worst_case() -> None:
    """systemd kills a step at its unit's limit, which would hide the step's own last line."""
    call = provision.TRIES * provision.TIMEOUT + (provision.TRIES - 1) * provision.PAUSE
    metadata = 4 * provision.TIMEOUT
    pull = provision.TRIES * provision.PULL_TIMEOUT + (provision.TRIES - 1) * provision.PAUSE
    pin = metadata + 5 * call + provision.VERIFY_TIMEOUT + pull
    worst = {
        "settings": metadata + call,
        "firewall": 2 * len(provision.firewall_rules()) * provision.FIREWALL_TIMEOUT,
        "credentials": metadata + (len({**USERS, **HOST_USERS}) - len(provision.NO_ROLE)) * call,
        "pin": pin,
        "hook": pin + call,
        "clock": provision.RESTART_TIMEOUT
        + provision.CLOCK_TRIES * provision.CHRONYC_TIMEOUT
        + (provision.CLOCK_TRIES - 1) * provision.CLOCK_PAUSE,
    }
    # The pin check waits for a credential run, and both end before the session-ready check
    # is due, even where each runs to its unit's limit.
    margin = deployment.SESSION_READY_MARGIN.total_seconds()
    assert units.PROVISION_TIMEOUTS["credentials"] + units.PROVISION_TIMEOUTS["pin"] < margin
    pin_unit = (ROOT / "host" / "shadow" / "systemd" / "ithildin-pin.service").read_text()
    assert "ithildin-credentials.service" in setting_of(pin_unit, "After")
    for name, seconds in worst.items():
        unit = (ROOT / "host" / "shadow" / "systemd" / f"ithildin-{name}.service").read_text()
        assert f"TimeoutStartSec={units.PROVISION_TIMEOUTS[name]}s" in unit.splitlines()
        assert units.PROVISION_TIMEOUTS[name] > seconds, name
    # The start waits for the pin step, and the pin step for each of these, one after another.
    for environment in ("ci", "shadow", "paper"):
        start = (ROOT / "host" / environment / "systemd" / "ithildin-start.service").read_text()
        (limit,) = [line for line in start.splitlines() if line.startswith("TimeoutStartSec=")]
        chain = ("settings", "firewall", "credentials", "pin")
        assert int(limit.removeprefix("TimeoutStartSec=").removesuffix("s")) == 120 + sum(
            units.PROVISION_TIMEOUTS[name] for name in chain
        )


def setting_of(unit: str, key: str) -> str:
    return " ".join(
        line.split("=", 1)[1] for line in unit.splitlines() if line.startswith(f"{key}=")
    )


# -- round 2 of the review ---------------------------------------------------------------


def test_a_failure_quotes_the_tools_last_line_cut_short() -> None:
    assert provision.last_line("first\n\n  second  \n\n") == "second"
    assert provision.last_line("x" * 500) == "x" * 200
    assert provision.last_line("\n\n") == "nothing"


def test_a_command_that_cannot_start_or_finish_reads_as_no_answer() -> None:
    assert provision.run(["/nonexistent/ithildin-verifier"]).returncode == 127
    assert provision.run(["sleep", "5"], None, 1).returncode == 124


def test_one_process_whose_file_cannot_be_written_leaves_the_others(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = provisioned(tmp_path)
    real = provision.write_file

    def refuse(path: Path, text: str, **kept: int) -> None:
        if path.parent.name == "data":
            raise PermissionError
        real(path, text, **kept)

    monkeypatch.setattr(provision, "write_file", refuse)
    failed = provision.write_credentials(MACHINE, IDENTITY, aws(Fake()), USERS, root)
    assert failed == ["data: PermissionError"]
    assert (root / "own" / "monitoring" / "credentials").exists()


def test_an_answer_that_is_not_the_services_form_fails_in_words() -> None:
    fake = Fake()
    fake.first["sts"] = []
    broken = Fake()

    def garbled(request: urllib.request.Request, timeout: float) -> tuple[int, bytes]:
        host = urllib.parse.urlsplit(request.full_url).netloc
        if host.startswith(("sts.", "ssm.")):
            return 200, b"<<not xml or json"
        return broken(request, timeout)

    client = provision.Aws(
        "us-east-1", OWN, opener=garbled, clock=lambda: NOW, pause=lambda _: None
    )
    with pytest.raises(provision.Failed, match="sts answered AssumeRole with no XML"):
        client.assume_role("arn:aws:iam::1:role/x", "s")
    with pytest.raises(provision.Failed, match="ssm answered GetParameters with no list"):
        client.parameters(["/ithildin/shadow/heartbeat/dead_man"])


# -- the image's Ubuntu release, and the images no run uses -------------------------------


def docker_calls(commands: Commands) -> list[list[str]]:
    return [argv[1:] for argv, _ in commands.ran if argv[0] == "/usr/bin/docker"]


def test_an_image_of_another_ubuntu_release_writes_no_pin(tmp_path: Path) -> None:
    """The forwarder reads the host's journal with the image's own journalctl."""
    root = provisioned(tmp_path)
    (root / "pin").mkdir()
    commands = Commands(release="24.04", images=(OTHER,))
    with pytest.raises(provision.Untrusted, match=r"release image refused: .* is Ubuntu 24\.04"):
        provision.write_pin(MACHINE, aws(Fake()), commands, root)
    assert not (root / "pin" / "pin").exists()
    calls = docker_calls(commands)
    # The image is read from a container that is created, never started, and removed.
    assert ["create", "--quiet", f"{provision.IMAGE}@{DIGEST}"] in calls
    assert ["cp", "-L", "c0ffee:/etc/os-release"] == calls[2][:3]
    assert calls[3] == ["rm", "c0ffee"]
    assert not [c for c in calls if c[:1] == ["start"] or c[:1] == ["run"]]
    # Nothing is removed for a release the check refused.
    assert not [c for c in calls if c[:2] == ["image", "rm"]]


def test_the_hook_completes_nothing_for_an_image_of_another_release(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    machine_files(tmp_path, monkeypatch)
    fake = Fake()
    commands = Commands(release="24.04")
    assert (
        provision.main(
            ["hook"], clock=lambda: NOW, opener=fake, runner=commands, pause=lambda _: None
        )
        == 1
    )
    assert "release image refused" in capsys.readouterr().out
    assert not ran_hook(fake)


def test_a_copy_that_fails_still_removes_the_container(tmp_path: Path) -> None:
    commands = Commands(failing=("/usr/bin/docker cp",))
    with pytest.raises(provision.Failed, match="holds no readable os-release"):
        provision.write_pin(MACHINE, aws(Fake()), commands, provisioned(tmp_path))
    assert docker_calls(commands)[-1] == ["rm", "c0ffee"]


def test_a_host_whose_release_cannot_be_read_writes_no_pin(
    tmp_path: Path, host_release: Path
) -> None:
    host_release.write_text("NAME=Ubuntu\n")
    with pytest.raises(provision.Failed, match="host's release cannot be read"):
        provision.write_pin(MACHINE, aws(Fake()), Commands(), provisioned(tmp_path))


def test_every_other_image_of_the_runtime_is_removed_and_a_refusal_fails_nothing(
    tmp_path: Path,
) -> None:
    root = provisioned(tmp_path)
    (root / "pin").mkdir()
    third = "sha256:" + "c" * 64
    commands = Commands(failing=(f"/usr/bin/docker image rm {provision.IMAGE}@{third}",))
    commands.images = (OTHER, third)
    assert provision.write_pin(MACHINE, aws(Fake()), commands, root) == DIGEST
    removed = [c[2] for c in docker_calls(commands) if c[:2] == ["image", "rm"]]
    assert removed == sorted([f"{provision.IMAGE}@{OTHER}", f"{provision.IMAGE}@{third}"])
    assert f"{provision.IMAGE}@{DIGEST}" not in removed


def test_a_list_that_fails_removes_nothing_and_fails_nothing(tmp_path: Path) -> None:
    root = provisioned(tmp_path)
    (root / "pin").mkdir()
    commands = Commands(failing=("/usr/bin/docker image ls",))
    assert provision.write_pin(MACHINE, aws(Fake()), commands, root) == DIGEST
    assert not [c for c in docker_calls(commands) if c[:2] == ["image", "rm"]]


@pytest.mark.parametrize(
    ("text", "release"),
    [
        ('VERSION_ID="26.04"\n', "26.04"),
        ("VERSION_ID=26.04\n", "26.04"),
        ("ID=ubuntu\n", None),
        ('VERSION_ID=""\n', None),
    ],
)
def test_the_release_is_read_from_version_id(text: str, release: str | None) -> None:
    assert provision.os_release(text) == release


# -- the install the start-up data and CI's units check share -----------------------------


def test_the_install_places_each_file_and_makes_the_users_and_directories(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    commands = Commands()
    provision.install(ROOT / "host", "shadow", root, commands)
    lib = root / "usr/lib/ithildin"
    assert (lib / "ithildin_provision.py").read_bytes() == (
        ROOT / "host" / "ithildin_provision.py"
    ).read_bytes()
    assert (lib / "ithildin_host.py").stat().st_mode & 0o777 == 0o755
    assert (lib / "machine.toml").read_text() == (ROOT / "host/shadow/machine.toml").read_text()
    # The failure handler reads the restart caps from here.
    assert (lib / "caps.toml").read_text() == (ROOT / "host/shadow/caps.toml").read_text()
    assert (lib / "caps.toml").stat().st_mode & 0o777 == 0o644
    for unit in (ROOT / "host/shadow/systemd").rglob("*"):
        if unit.is_file():
            placed = root / "etc/systemd/system" / unit.relative_to(ROOT / "host/shadow/systemd")
            assert placed.read_bytes() == unit.read_bytes(), unit.name
    for kind in ("sysusers.d", "tmpfiles.d"):
        assert (root / "etc" / kind / "ithildin.conf").exists()
    # The image had no persistent journal, which the forwarder mounts, so it is made.
    assert (root / "var/log/journal").is_dir()
    assert [argv for argv, _ in commands.ran] == [
        ["systemd-sysusers", str(root / "etc/sysusers.d/ithildin.conf")],
        ["systemd-tmpfiles", "--create", str(root / "etc/tmpfiles.d/ithildin.conf")],
        ["systemd-tmpfiles", "--create", "--prefix", "/var/log/journal"],
        ["systemctl", "restart", "systemd-journald"],
        ["journalctl", "--flush"],
        ["systemctl", "daemon-reload"],
    ]


def test_the_install_keeps_a_journal_the_image_has_and_fails_on_a_failed_step(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    (root / "var/log/journal").mkdir(parents=True)
    commands = Commands()
    provision.install(ROOT / "host", "ci", root, commands)
    assert [argv for argv, _ in commands.ran] == [
        ["systemd-sysusers", str(root / "etc/sysusers.d/ithildin.conf")],
        ["systemd-tmpfiles", "--create", str(root / "etc/tmpfiles.d/ithildin.conf")],
        ["journalctl", "--flush"],
        ["systemctl", "daemon-reload"],
    ]
    # CI's row has no machine values.
    assert not (root / "usr/lib/ithildin/machine.toml").exists()
    # CI's handler reads the caps all the same, with its folder store in place of a bucket.
    assert (root / "usr/lib/ithildin/caps.toml").read_text() == (
        ROOT / "host/ci/caps.toml"
    ).read_text()
    with pytest.raises(provision.Failed, match="systemd-sysusers failed while installing"):
        provision.install(ROOT / "host", "ci", root, Commands(failing=("systemd-sysusers",)))


def test_an_image_docker_cannot_open_writes_no_pin_and_removes_no_container(
    tmp_path: Path,
) -> None:
    commands = Commands(failing=("/usr/bin/docker create",))
    with pytest.raises(provision.Failed, match="could not be opened"):
        provision.write_pin(MACHINE, aws(Fake()), commands, provisioned(tmp_path))
    assert not [c for c in docker_calls(commands) if c[:1] == ["rm"]]


def test_a_host_with_no_os_release_writes_no_pin(tmp_path: Path, host_release: Path) -> None:
    host_release.unlink()
    with pytest.raises(provision.Failed, match="host's release cannot be read: FileNotFoundError"):
        provision.write_pin(MACHINE, aws(Fake()), Commands(), provisioned(tmp_path))


def test_an_image_with_no_digest_is_never_removed(tmp_path: Path) -> None:
    root = provisioned(tmp_path)
    (root / "pin").mkdir()
    commands = Commands(images=(OTHER,))
    provision.write_pin(MACHINE, aws(Fake()), commands, root)
    removed = [c[2] for c in docker_calls(commands) if c[:2] == ["image", "rm"]]
    assert removed == [f"{provision.IMAGE}@{OTHER}"]


def test_the_install_command_installs_the_environment_it_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = []
    monkeypatch.setattr(provision, "install", lambda host, env, runner: seen.append((host, env)))
    assert provision.main(["install", str(ROOT / "host"), "shadow"], runner=Commands()) == 0
    assert seen == [(ROOT / "host", "shadow")]


def test_the_install_command_refuses_a_missing_environment(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert provision.main(["install", str(ROOT / "host")], runner=Commands()) == 1
    assert "install takes the host folder and the environment" in capsys.readouterr().out


# -- 7. the clock ------------------------------------------------------------------------

# Canonical's cloud image's sources on shadow's VM on 2026-12-03, by `chronyc -n sources`
# and the files under /etc/chrony: Amazon Time Sync, and Ubuntu's NTS pools, which the
# VM's security group never lets reach their key exchange on TCP 4460.
UBUNTU_CHRONY = """confdir /etc/chrony/conf.d
sourcedir /run/chrony-dhcp
sourcedir /etc/chrony/sources.d
keyfile /etc/chrony/chrony.keys
driftfile /var/lib/chrony/chrony.drift
ntsdumpdir /var/lib/chrony
makestep 1 3
leapseclist /usr/share/zoneinfo/leap-seconds.list
"""
SYNCED = """Reference ID    : A9FEA97B (169.254.169.123)
Stratum         : 4
Ref time (UTC)  : Thu Dec 03 14:05:00 2026
System time     : 0.000001234 seconds fast of NTP time
Update interval : 16.0 seconds
Leap status     : Normal
"""
# What the VM's chrony said from its boot at 2026-12-02T22:44Z on.
FREE = """Reference ID    : 00000000 ()
Stratum         : 0
Ref time (UTC)  : Thu Jan 01 00:00:00 1970
System time     : 0.000000000 seconds fast of NTP time
Leap status     : Not synchronised
"""
# Synchronised, but to one of Ubuntu's NTS servers rather than to Amazon Time Sync.
ELSEWHERE = SYNCED.replace("A9FEA97B (169.254.169.123)", "B97DBE7B (185.125.190.123)")


class Chrony:
    """A stand-in for systemctl and chronyc, which answers each read of chrony's state in turn."""

    def __init__(
        self, reads: list[str], restart: int = 0, read_code: int = 0, conf: Path | None = None
    ) -> None:
        self.reads = reads
        self.restart = restart
        self.read_code = read_code
        self.conf = conf
        # What chrony's file held when chrony was restarted.
        self.restarted_on: list[str] = []
        self.ran: list[list[str]] = []

    def __call__(
        self, argv: list[str], env: Mapping[str, str] | None = None, timeout: int = 60
    ) -> subprocess.CompletedProcess[str]:
        self.ran.append(argv)
        if argv[0] == "systemctl":
            assert argv == ["systemctl", "restart", "chrony.service"]
            assert timeout == provision.RESTART_TIMEOUT
            if self.conf is not None:
                self.restarted_on.append(self.conf.read_text())
            return subprocess.CompletedProcess(argv, self.restart, "", "Job failed\n")
        assert argv == ["chronyc", "-n", "tracking"]
        assert timeout == provision.CHRONYC_TIMEOUT
        out = self.reads.pop(0) if len(self.reads) > 1 else self.reads[0]
        return subprocess.CompletedProcess(argv, self.read_code, out, "506 Cannot talk to daemon\n")


def sources(conf: str) -> list[str]:
    """Every line of chrony's file that names a source of time."""
    kinds = ("server", "pool", "peer", "refclock")
    return [line for line in conf.splitlines() if line.split(" ", 1)[0] in kinds]


def test_amazon_time_sync_is_chronys_one_source_and_no_other_file_is_read() -> None:
    """Ubuntu's NTS pools come back neither by this file nor by a directory it reads."""
    lines = provision.CHRONY.splitlines()
    assert sources(provision.CHRONY) == ["server 169.254.169.123 prefer iburst minpoll 4 maxpoll 4"]
    # Every directive, so none of Ubuntu's returns: no `confdir`, `sourcedir` or `include`
    # of other files, no `authselectmode`, no list of leap seconds the server smears, and no
    # `allow` or `cmdallow` that would serve time or commands past the host.
    directives = [line.split(" ", 1)[0] for line in lines if line and not line.startswith("#")]
    assert directives == ["server", "makestep", "driftfile", "logdir", "maxupdateskew", "rtcsync"]
    assert not any(word.startswith("nts") for line in lines for word in line.split())
    assert "makestep 1 3" in lines
    # The address the runtime's own clock check asks first is the one chrony follows.
    assert provision.TIME_SERVER == time_servers.TIME_SERVERS[0].name
    assert provision.CHRONY_CONF == Path("/etc/chrony/chrony.conf")


def test_ubuntus_file_is_replaced_chrony_restarted_and_the_step_waits_for_its_sync(
    tmp_path: Path,
) -> None:
    conf = tmp_path / "chrony.conf"
    conf.write_text(UBUNTU_CHRONY)
    # A mode the step must change, so a write that keeps the old file's mode fails.
    conf.chmod(0o600)
    chrony, pauses = Chrony([FREE, FREE, SYNCED], conf=conf), []
    provision.keep_time(chrony, pauses.append, conf)
    assert conf.read_text() == provision.CHRONY
    assert conf.stat().st_mode & 0o777 == 0o644
    # chrony restarted on the new file, never on Ubuntu's.
    assert chrony.restarted_on == [provision.CHRONY]
    assert chrony.ran[0] == ["systemctl", "restart", "chrony.service"]
    assert chrony.ran[1:] == [["chronyc", "-n", "tracking"]] * 3
    assert pauses == [provision.CLOCK_PAUSE] * 2


def test_a_file_already_written_restarts_nothing(tmp_path: Path) -> None:
    conf = tmp_path / "chrony.conf"
    conf.write_text(provision.CHRONY)
    chrony = Chrony([SYNCED])
    provision.keep_time(chrony, lambda _: None, conf)
    assert chrony.ran == [["chronyc", "-n", "tracking"]]


@pytest.mark.parametrize(
    ("read", "code", "said"),
    [
        (FREE, 0, "its reference is none and its leap status Not synchronised"),
        (ELSEWHERE, 0, "its reference is 185.125.190.123 and its leap status Normal"),
        (
            SYNCED.replace(": Normal", ": Not synchronised"),
            0,
            "its reference is 169.254.169.123 and its leap status Not synchronised",
        ),
        (
            SYNCED.replace(": Normal", ": Insert second"),
            0,
            "its reference is 169.254.169.123 and its leap status Insert second",
        ),
        (SYNCED, 1, "its reference is none and its leap status unread, 506 Cannot talk to daemon"),
        ("", 0, "its reference is none and its leap status missing"),
    ],
)
def test_a_clock_that_never_follows_amazon_time_sync_fails_after_every_read(
    tmp_path: Path, read: str, code: int, said: str
) -> None:
    conf = tmp_path / "chrony.conf"
    conf.write_text(provision.CHRONY)
    chrony, pauses = Chrony([read], read_code=code), []
    with pytest.raises(provision.Failed) as failed:
        provision.keep_time(chrony, pauses.append, conf)
    assert str(failed.value) == (
        f"chrony is not synchronised to 169.254.169.123 after {provision.CLOCK_TRIES} reads: "
        + said
    )
    assert len(chrony.ran) == provision.CLOCK_TRIES
    assert pauses == [provision.CLOCK_PAUSE] * (provision.CLOCK_TRIES - 1)


def test_a_restart_that_fails_or_a_host_with_no_chrony_fails_the_step(tmp_path: Path) -> None:
    conf = tmp_path / "chrony.conf"
    conf.write_text(UBUNTU_CHRONY)
    with pytest.raises(provision.Failed, match="^chrony did not restart: Job failed$"):
        provision.keep_time(Chrony([SYNCED], restart=1), lambda _: None, conf)
    with pytest.raises(provision.Failed, match="^chrony is not installed: .* is missing$"):
        provision.keep_time(Chrony([SYNCED]), lambda _: None, tmp_path / "absent.conf")


def test_the_clock_command_keeps_time_and_says_so_in_one_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    conf = tmp_path / "chrony.conf"
    conf.write_text(UBUNTU_CHRONY)
    monkeypatch.setattr(provision, "CHRONY_CONF", conf)
    assert provision.main(["clock"], runner=Chrony([SYNCED]), pause=lambda _: None) == 0
    assert capsys.readouterr().out.splitlines() == [
        "ithildin-provision: the clock follows 169.254.169.123 alone, "
        "and chrony reports it synchronised"
    ]
    assert conf.read_text() == provision.CHRONY


def test_the_hook_requires_the_clock_and_the_clock_never_restarts_with_chrony() -> None:
    """A VM whose clock never synchronises is never put in service, and pages from the clock."""
    systemd = ROOT / "host" / "shadow" / "systemd"
    hook = (systemd / "ithildin-hook.service").read_text()
    assert "ithildin-clock.service" in setting_of(hook, "Requires").split()
    assert "ithildin-clock.service" in setting_of(hook, "After").split()
    clock = (systemd / "ithildin-clock.service").read_text()
    # The step restarts chrony, which would restart a unit that required it.
    assert setting_of(clock, "Wants") == "chrony.service"
    assert "chrony.service" not in setting_of(clock, "Requires")
    assert set(setting_of(clock, "After").split()) == {
        "chrony.service",
        "ithildin-settings.service",
    }


# -- 11. the VMs the group has ended -----------------------------------------------------

OLD = "i-0aaaaaaaaaaaaaaaa"
OLDER = "i-0bbbbbbbbbbbbbbbb"
ENDS = "Terminating EC2 instance: "


def test_only_a_termination_aws_calls_successful_names_an_ended_vm() -> None:
    fake = Fake()
    under_way = "i-0cccccccccccccccc"
    fake.activities = [
        [
            (LAUNCHED, REFRESHED),
            (ENDS + under_way, REFRESHED),
            (ENDS + OLD, REFRESHED),
            (ENDS + OLDER, HEALTH),
            (ENDS + "i-0dddddddddddddddd and more", HEALTH),
            (f"Launching a new EC2 instance: {OLD}", HEALTH),
        ]
    ]
    fake.status_of = {ENDS + under_way: "InProgress"}
    assert aws(fake).ended_vms("ithildin-shadow-vm") == [OLD, OLDER]  # type: ignore[attr-defined]
    for status in ("WaitingForELBConnectionDraining", "MidLifecycleAction", "Failed", "Cancelled"):
        fake.status_of[ENDS + OLD] = status
        assert aws(fake).ended_vms("ithildin-shadow-vm") == [OLDER]  # type: ignore[attr-defined]
    assert fake.pages[0]["AutoScalingGroupName"] == "ithildin-shadow-vm"
    assert fake.pages[0]["MaxRecords"] == "100"


class Passes:
    """Runs `change` before each wait by its number, and ends the loop after `last` waits."""

    def __init__(self, last: int, change: dict[int, object] | None = None) -> None:
        self.last, self.change, self.waits = last, change or {}, []
        self.at = 0.0

    def __call__(self, seconds: float) -> bool:
        self.waits.append(seconds)
        self.at += seconds
        made = self.change.get(len(self.waits))
        if made is not None:
            made()  # type: ignore[operator]
        return len(self.waits) >= self.last


def kept(tmp_path: Path, fake: Fake, wait: Passes) -> tuple[Path, list[bytes]]:
    (tmp_path / "own" / "execution").mkdir(parents=True, exist_ok=True)
    told: list[bytes] = []
    provision.keep_ended(
        MACHINE,
        os.getuid(),
        fake,
        clock=lambda: NOW,
        pause=lambda _: None,
        root=tmp_path,
        notify=told.append,
        monotonic=lambda: wait.at,
        wait=wait,
    )
    return tmp_path / "own" / "execution" / "ended", told


def test_the_list_is_kept_current_and_execution_reads_what_the_host_writes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = Fake()
    fake.activities = [[(ENDS + OLD, REFRESHED)]]
    path = tmp_path / "own" / "execution" / "ended"
    seen: list[object] = []

    def second() -> None:
        seen.append(ended_vms(path))
        fake.activities = [[(ENDS + OLD, REFRESHED), (ENDS + OLDER, REFRESHED)]]

    path, told = kept(tmp_path, fake, Passes(3, {1: second}))
    assert seen == [{OLD}] and ended_vms(path) == {OLD, OLDER}
    assert path.stat().st_mode & 0o777 == 0o400
    assert told == [b"READY=1"] + [b"WATCHDOG=1"] * 3
    # One line a change, so a quiet day writes nothing.
    assert capsys.readouterr().out.splitlines() == [
        "ithildin-provision: wrote the list of ended VMs, which names 1",
        "ithildin-provision: wrote the list of ended VMs, which names 2",
    ]


def test_a_failed_read_leaves_the_list_standing_and_a_long_one_ends_the_step(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = Fake()
    fake.activities = [[(ENDS + OLD, REFRESHED)]]

    def refuse() -> None:
        fake.activities_status = 403

    def answer() -> None:
        fake.activities_status = 200

    path, _ = kept(tmp_path, fake, Passes(8, {1: refuse, 4: answer, 5: refuse}))
    assert ended_vms(path) == {OLD}
    said = capsys.readouterr().out
    assert said.count("could not be read, so the list stands") == 2
    assert ACCOUNT not in said
    fake.activities_status = 200
    # The bound counts from the last read that came back, not from the step's start.
    good = 2 * int(provision.ENDED_LIMIT / provision.ENDED_EVERY)
    waits = Passes(1000, {good: refuse})
    with pytest.raises(provision.Failed, match="were not read for 10 minutes") as ended:
        kept(tmp_path, fake, waits)
    # The step's last line can reach the owner's phone.
    assert ACCOUNT not in str(ended.value)
    assert ended_vms(path) == {OLD}
    failed = waits.at - (good - 1) * provision.ENDED_EVERY
    assert provision.ENDED_LIMIT < failed <= provision.ENDED_LIMIT + 2 * provision.ENDED_EVERY


def test_a_group_that_has_ended_no_vm_gets_an_empty_list(tmp_path: Path) -> None:
    """A list that is missing reads as one nobody could write, and pages so."""
    fake = Fake()
    fake.activities = [[]]
    path, _ = kept(tmp_path, fake, Passes(1, {}))
    assert path.is_file() and ended_vms(path) == frozenset()


def test_a_takeover_starts_within_about_a_minute_of_the_groups_record() -> None:
    """The host's read and the start's look each wait their period, as the runbook's row says."""
    assert provision.ENDED_EVERY + start.ENDED_EVERY < 60


def test_the_list_is_owned_by_executions_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Its mode is 0400, so a list root owned would name nobody to execution."""
    owners: list[int] = []
    fake = Fake()
    fake.activities = [[(ENDS + OLD, REFRESHED)]]
    monkeypatch.setattr(provision.os, "geteuid", lambda: 0)
    monkeypatch.setattr(provision.os, "fchown", lambda fd, uid, gid: owners.append(uid))
    (tmp_path / "own" / "execution").mkdir(parents=True)
    provision.keep_ended(
        MACHINE,
        64001,
        fake,
        clock=lambda: NOW,
        pause=lambda _: None,
        root=tmp_path,
        notify=lambda _: None,
        wait=lambda _: True,
    )
    assert owners == [64001]


def test_each_read_of_the_ended_vms_takes_the_vms_credential_afresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """It expires within hours, and the step runs from boot to shutdown."""
    reads: list[object] = []
    real = provision.metadata
    monkeypatch.setattr(provision, "metadata", lambda *a: reads.append(a) or real(*a))
    kept(tmp_path, Fake(), Passes(3))
    assert len(reads) == 3


def test_the_step_waits_its_period_between_reads_until_it_is_told_to_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "own" / "execution").mkdir(parents=True)
    handlers: dict[int, object] = {}
    waits: list[float] = []

    class Stop(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            waits.append(timeout or 0.0)
            if len(waits) == 2:
                handlers[signal.SIGTERM](signal.SIGTERM, None)  # type: ignore[operator]
            return self.is_set()

    monkeypatch.setattr(provision.threading, "Event", Stop)
    monkeypatch.setattr(provision.signal, "signal", lambda n, h: handlers.update({n: h}))
    provision.keep_ended(
        MACHINE, os.getuid(), Fake(), clock=lambda: NOW, root=tmp_path, notify=lambda _: None
    )
    assert waits == [provision.ENDED_EVERY] * 2


def test_the_command_writes_the_list_for_executions_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    given: list[object] = []
    monkeypatch.setattr(provision, "read_machine", lambda: MACHINE)
    monkeypatch.setattr(provision, "components", lambda: USERS)
    monkeypatch.setattr(provision, "keep_ended", lambda *a, **k: given.extend(a[:2]))
    assert provision.main(["ended"], opener=Fake()) == 0
    assert given == [MACHINE, USERS["execution"]]


def test_the_unit_that_keeps_the_list_runs_from_boot_and_never_stays_down() -> None:
    for place in ("shadow", "paper"):
        unit = (ROOT / "host" / place / "systemd" / "ithildin-ended.service").read_text()
        rows = unit.splitlines()
        assert f"ExecStart=/usr/bin/python3 {units.PROVISION_SCRIPT} ended" in rows
        assert "Restart=always" in rows and "StartLimitIntervalSec=0" in rows
        assert "OnFailure=ithildin-alarm@%n.service" in rows
        assert "WantedBy=multi-user.target" in rows and "PartOf=" not in unit
        # It writes into execution's folder alone, and root alone reaches the metadata service.
        assert "ReadWritePaths=/run/ithildin/own/execution" in rows and "User=" not in unit
        # systemd's watchdog waits past one pass's longest.
        call = provision.TRIES * provision.TIMEOUT + (provision.TRIES - 1) * provision.PAUSE
        longest = provision.ENDED_EVERY + 4 * provision.TIMEOUT + call
        assert f"WatchdogSec={units.ENDED_WATCHDOG}s" in rows and units.ENDED_WATCHDOG > longest
    start = (ROOT / "infra" / "modules" / "vm" / "vm_start.sh.tftpl").read_text()
    # Enabled for a reboot, and started at the first boot.
    assert start.count("ithildin-ended.service") == 2


# -- 12. the overnight replay's pin, for #918 -------------------------------------------


def _replaying(tmp_path: Path) -> Path:
    root = tmp_path / "run"
    for name in ("release-replay", "state/ithildin-release-replay", "pin"):
        (root / name).mkdir(parents=True)
    return root


def _done(root: Path, words: str) -> Path:
    path = root / "state" / "ithildin-release-replay" / "done"
    path.write_text(words)
    return path


def test_the_replays_files_are_the_ones_its_unit_mounts() -> None:
    from ithildinruntime.runtime import release_replay

    assert provision.RUN / provision.REPLAY_PIN == Path(units._REPLAY_PIN) / "pin"
    done = Path(units._REPLAY_STATE) / release_replay.DONE
    assert provision.RUN / provision.REPLAY_DONE == done


@pytest.mark.parametrize("hour", range(0, 24, 3))
def test_the_host_and_the_replay_name_one_night(hour: int) -> None:
    from ithildinruntime.runtime import release_replay

    # Over both changes of the clock in New York.
    for day in (dt.date(2027, 1, 8), dt.date(2027, 3, 14), dt.date(2027, 11, 7)):
        now = dt.datetime.combine(day, dt.time(hour), dt.UTC)
        assert provision.replay_night(now) == release_replay.night_of(now).isoformat()


def test_the_replay_runs_on_the_pin_and_never_on_the_days_plan(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _replaying(tmp_path)
    fake, commands = Fake(), Commands(images=(OTHER,))
    fake.objects[PLAN] = (200, plan_of(OTHER))
    assert provision.write_replay_pin(MACHINE, aws(fake), commands, root) == DIGEST
    assert (root / "release-replay" / "pin").read_text() == DIGEST + "\n"
    assert not (root / "pin" / "pin").exists()
    # The failure handler tells a step that passed by how its last line begins.
    from tests.test_host_script import host

    assert (
        capsys.readouterr()
        .out.splitlines()[-1]
        .startswith(host.PROVISION_SAYS + host.REPLAY_PICKED)
    )
    # The same records and attestation as the run's own pin, and the image pulled.
    assert fake.keys() == [
        keys.release_pin_key(),
        keys.bundle_pin_key(),
        keys.blocked_record_key(DIGEST),
        keys.deploy_record_key(DIGEST),
    ]
    assert (root / "release-replay" / "strategies").read_text() == "image\n"
    programs = [argv[:3] for argv, _ in commands.ran]
    assert programs[:2] == [
        ["/usr/bin/gh", "attestation", "verify"],
        ["/usr/bin/docker", "pull", "--quiet"],
    ]
    # The session's own image stays, since the next start may still name it.
    assert ["/usr/bin/docker", "image", "rm"] not in programs


def test_a_digest_the_replay_already_checked_is_not_verified_again(tmp_path: Path) -> None:
    root, commands = _replaying(tmp_path), Commands()
    provision.write_replay_pin(MACHINE, aws(Fake()), commands, root)
    commands.ran.clear()
    provision.write_replay_pin(MACHINE, aws(Fake()), commands, root)
    # The pull stays, because the run's own pin step may have removed the image since.
    assert [argv[:2] for argv, _ in commands.ran] == [["/usr/bin/docker", "pull"]]


@pytest.mark.parametrize(
    ("words", "starts"),
    [
        (f"2026-12-02 {DIGEST}\n", False),
        (f"2026-12-01 {DIGEST}\n", True),
        (f"2026-12-02 {OTHER}\n", True),
        ("", True),
        ("\x00" * 5000, True),
    ],
    ids=["done", "another night", "another release", "empty", "no text"],
)
def test_a_night_already_done_starts_no_container(tmp_path: Path, words: str, starts: bool) -> None:
    root, commands = _replaying(tmp_path), Commands()
    pin = root / "release-replay" / "pin"
    pin.write_text(DIGEST + "\n")
    _done(root, words)
    # 20:00 in New York on 2026-12-02.
    late = provision.Aws(
        "us-east-1",
        OWN,
        opener=Fake(),
        clock=lambda: dt.datetime(2026, 12, 3, 1, tzinfo=dt.UTC),
        pause=lambda seconds: None,
    )
    assert bool(provision.write_replay_pin(MACHINE, late, commands, root)) is starts
    assert pin.exists() is starts and bool(commands.ran) is starts


def test_root_follows_no_link_the_replays_container_left(tmp_path: Path) -> None:
    root = _replaying(tmp_path)
    secret = tmp_path / "secret"
    secret.write_text(f"{provision.replay_night(NOW)} {provision.what_ran(DIGEST, 'image')}")
    (root / "state" / "ithildin-release-replay" / "done").symlink_to(secret)
    assert provision.write_replay_pin(MACHINE, aws(Fake()), Commands(), root) == DIGEST


def test_root_reads_no_pipe_and_no_more_than_a_line_of_what_the_container_left(
    tmp_path: Path,
) -> None:
    root = _replaying(tmp_path)
    done = root / "state" / "ithildin-release-replay" / "done"
    # A pipe with no writer would hold a plain open for good.
    os.mkfifo(done)
    assert provision._short_file(done) == ""
    # One with a writer opens, and is no plain file.
    held = os.open(done, os.O_RDWR | os.O_NONBLOCK)
    try:
        os.write(held, b"words")
        assert provision._short_file(done) == ""
    finally:
        os.close(held)
    done.unlink()
    done.write_text("x" * 5000)
    assert len(provision._short_file(done)) == 200


def test_a_digest_blocked_after_the_replay_checked_it_starts_no_container(tmp_path: Path) -> None:
    root, fake = _replaying(tmp_path), Fake()
    provision.write_replay_pin(MACHINE, aws(fake), Commands(), root)
    fake.objects[f"release/blocked/{DIGEST}.json"] = (200, b"{}")
    with pytest.raises(provision.Failed):
        provision.write_replay_pin(MACHINE, aws(fake), Commands(), root)


@pytest.mark.parametrize("fault", ["blocked", "attestation", "pull", "ubuntu"])
def test_a_release_the_checks_refuse_starts_no_container(tmp_path: Path, fault: str) -> None:
    """The file of the release before goes first, so its container cannot run in its place."""
    root, fake, commands = _replaying(tmp_path), Fake(), Commands()
    pin = root / "release-replay" / "pin"
    pin.write_text(OTHER + "\n")
    if fault == "blocked":
        fake.objects[f"release/blocked/{DIGEST}.json"] = (200, b"{}")
    elif fault == "attestation":
        commands = Commands(failing=("/usr/bin/gh",))
    elif fault == "pull":
        commands = Commands(failing=("/usr/bin/docker pull",))
    else:
        commands = Commands(release="20.04")
    with pytest.raises(provision.Failed):
        provision.write_replay_pin(MACHINE, aws(fake), commands, root)
    # systemd starts no later command of a unit whose first one failed, and the next try finds
    # no digest it may take as checked.
    assert not pin.exists() or pin.read_text() == OTHER + "\n" and fault == "blocked"


def test_a_pin_the_replay_cannot_read_is_said_so(tmp_path: Path) -> None:
    fake = Fake()
    fake.objects["release/pin.json"] = (403, b"<Error><Code>AccessDenied</Code></Error>")
    with pytest.raises(provision.Unread, match="AccessDenied"):
        provision.write_replay_pin(MACHINE, aws(fake), Commands(), _replaying(tmp_path))


def test_the_command_writes_the_replays_pin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    machine_files(tmp_path, monkeypatch)
    (provision.RUN / "release-replay").mkdir()
    fake = Fake()
    assert _try(fake) == 0
    assert (provision.RUN / "release-replay" / "pin").read_text() == DIGEST + "\n"
    # The night's work is still to do, so the VM stays.
    assert fake.sizes() == []


def _try(fake: Fake, commands: Commands | None = None) -> int:
    """One try of the night, as its unit starts it."""
    return provision.main(
        ["release-replay"],
        opener=fake,
        runner=commands or Commands(),
        pause=lambda seconds: None,
        clock=lambda: NOW,
    )


@pytest.fixture
def night_done(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A VM whose container has written that the night's work under this pin is done."""
    machine_files(tmp_path, monkeypatch)
    for name in ("release-replay", "state/ithildin-release-replay"):
        (provision.RUN / name).mkdir(parents=True)
    _done(provision.RUN, f"{provision.replay_night(NOW)} {provision.what_ran(DIGEST, 'image')}")


@pytest.mark.usefixtures("night_done")
def test_a_try_that_finds_the_night_done_ends_the_vm(capsys: pytest.CaptureFixture[str]) -> None:
    fake = Fake()
    assert _try(fake) == 0
    assert fake.sizes() == [(MACHINE.group, "0")]
    assert "the night is done, so the group ends this VM" in capsys.readouterr().out


@pytest.mark.usefixtures("night_done")
@pytest.mark.parametrize("state", ["active", "activating", "deactivating", "reloading"])
@pytest.mark.parametrize(
    "unit",
    [
        "ithildin-start.service",
        "ithildin-supervisor.service",
        "ithildin-forwarder.service",
        "ithildin-stop.service",
        "ithildin-last-pages.service",
    ],
)
def test_the_vm_stays_while_the_run_or_its_last_pages_still_work(unit: str, state: str) -> None:
    fake = Fake()
    assert _try(fake, Commands(states={unit: state})) == 0
    assert fake.sizes() == []
    # A unit that failed works no more.
    assert _try(fake, Commands(states={unit: "failed"})) == 0
    assert fake.sizes() == [(MACHINE.group, "0")]


@pytest.mark.usefixtures("night_done")
def test_the_vm_stays_where_systemd_does_not_say_what_works(
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake = Fake()
    assert _try(fake, Commands(failing=("systemctl",))) == 1
    assert fake.sizes() == [] and "units could not be read" in capsys.readouterr().out


@pytest.mark.usefixtures("night_done")
@pytest.mark.parametrize(
    "unit", ["execution@1.service", "execution@2.service", "monitoring@2.service"]
)
def test_the_vm_stays_while_a_unit_of_the_run_still_works(
    unit: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    caps = tmp_path / "paper-caps.toml"
    caps.write_text(units.host_files(ENVIRONMENTS["paper"])["caps.toml"])
    monkeypatch.setattr(provision, "VM_CAPS", caps)
    fake = Fake()
    assert _try(fake, Commands(states={f"ithildin-{unit}": "deactivating"})) == 0
    assert fake.sizes() == []
    # The path unit that watches for a release's layer is no work in hand.
    assert _try(fake, Commands(states={"ithildin-release.path": "active"})) == 0
    assert fake.sizes() == [(MACHINE.group, "0")]


@pytest.mark.usefixtures("night_done")
@pytest.mark.parametrize("moved", ["release/pin.json", "release/bundle.json"])
def test_a_release_that_lands_as_the_vm_ends_gets_a_vm(
    moved: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """The promotion job writes the pin and sets the size to 1, both just before the 0 here."""
    fake = Fake()
    change = {
        "release/pin.json": {"digest": OTHER},
        "release/bundle.json": {"strategies": "b" * 64},
    }

    def promoted(request, timeout):
        if b"SetDesiredCapacity" in (request.data or b"") and not fake.sizes():
            held = json.loads(fake.objects[moved][1]) | change[moved]
            fake.objects[moved] = (200, json.dumps(held).encode())
        return fake(request, timeout)

    assert _try(promoted) == 0
    assert fake.sizes() == [(MACHINE.group, "0"), (MACHINE.group, "1")]
    assert "its group runs a VM again" in capsys.readouterr().out


@pytest.mark.usefixtures("night_done")
@pytest.mark.parametrize(
    ("pin", "answer", "said"),
    [
        ("release/pin.json", (403, b"<Code>AccessDenied</Code>"), "release/pin.json with 403"),
        (
            "release/bundle.json",
            (403, b"<Code>AccessDenied</Code>"),
            "release/bundle.json with 403",
        ),
        ("release/pin.json", (404, b""), "release/pin.json"),
    ],
)
def test_a_pin_that_cannot_be_read_again_leaves_the_group_a_vm(
    pin: str, answer: tuple[int, bytes], said: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """A release may have landed, so a later try ends the VM, and this one fails and pages."""
    fake = Fake()

    def unreadable(request, timeout):
        if b"SetDesiredCapacity" in (request.data or b"") and not fake.sizes():
            fake.objects[pin] = answer
        return fake(request, timeout)

    assert _try(unreadable) == 1
    assert fake.sizes() == [(MACHINE.group, "0"), (MACHINE.group, "1")]
    assert said in capsys.readouterr().out.splitlines()[-1]


@pytest.mark.usefixtures("night_done")
@pytest.mark.parametrize(
    ("lost", "pin", "said"),
    [
        ("0", None, "autoscaling did not answer"),
        ("1", (404, b""), "the group may stay without a VM"),
        ("1", (200, json.dumps({"digest": OTHER}).encode()), "a release arrived as the VM ended"),
    ],
)
def test_a_size_aws_gives_no_answer_on_never_reads_as_done(
    lost: str, pin: tuple[int, bytes] | None, said: str, capsys: pytest.CaptureFixture[str]
) -> None:
    """AWS may have set the 0 whose answer was lost, so the group is given its VM back."""
    fake = Fake()

    def unanswered(request, timeout):
        sent = (request.data or b"").decode()
        if "SetDesiredCapacity" in sent and f"DesiredCapacity={lost}" in sent:
            fake.asked.append(request)
            raise TimeoutError
        if "SetDesiredCapacity" in sent and pin:
            fake.objects["release/pin.json"] = pin
        return fake(request, timeout)

    assert _try(unanswered) == 1
    assert fake.sizes()[0] == (MACHINE.group, "0")
    assert fake.sizes()[-1] == (MACHINE.group, "1")
    last = capsys.readouterr().out.splitlines()[-1]
    assert said in last
    assert ("the group may stay without a VM" in last) == (lost == "1")


@pytest.mark.usefixtures("night_done")
def test_a_fault_nobody_foresaw_as_the_vm_ends_gives_its_group_a_vm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake, done = Fake(), iter([True])

    def breaks(*_: object) -> bool:
        for answer in done:
            return answer
        raise KeyError("unforeseen")

    monkeypatch.setattr(provision, "night_done", breaks)
    assert _try(fake) == 1
    assert fake.sizes() == [(MACHINE.group, "0"), (MACHINE.group, "1")]


@pytest.mark.usefixtures("night_done")
@pytest.mark.parametrize(
    "status", ["Pending", "InProgress", "Baking", "Cancelling", "RollbackInProgress", "New"]
)
def test_the_vm_stays_while_its_group_replaces_vms(status: str) -> None:
    fake = Fake()
    fake.refreshes = [status, "Successful"]
    assert _try(fake) == 0
    assert fake.sizes() == []


@pytest.mark.usefixtures("night_done")
def test_every_way_a_refresh_ends_lets_the_vm_end() -> None:
    fake = Fake()
    fake.refreshes = [
        "Successful",
        "Failed",
        "Cancelled",
        "RollbackSuccessful",
        "RollbackFailed",
    ]
    assert _try(fake) == 0
    assert fake.sizes() == [(MACHINE.group, "0")]


def _refuses(code: str, message: str) -> tuple[int, bytes]:
    return 400, (
        f"<ErrorResponse><Error><Code>{code}</Code><Message>{message}</Message></Error>"
        "</ErrorResponse>"
    ).encode()


@pytest.mark.usefixtures("night_done")
def test_a_group_that_runs_day_and_night_keeps_its_vm(capsys: pytest.CaptureFixture[str]) -> None:
    fake = Fake()
    fake.sized = _refuses(
        "ValidationError",
        "New SetDesiredCapacity value 0 is below min value 1 for the AutoScalingGroup.",
    )
    assert _try(fake) == 0
    assert "its group keeps one day and night" in capsys.readouterr().out


@pytest.mark.usefixtures("night_done")
@pytest.mark.parametrize("code", ["AccessDenied", "ValidationError"])
def test_a_size_aws_refuses_fails_the_try_so_it_pages(
    code: str, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = Fake()
    fake.sized = _refuses(code, f"{ACCOUNT} may not")
    assert _try(fake) == 1
    said = capsys.readouterr().out
    assert code in said and ACCOUNT not in said


def test_the_units_a_night_waits_for_are_papers() -> None:
    # The release carries the run's own units there, and the host the rest.
    files = {**units.host_files(ENVIRONMENTS["paper"]), **units.release_files()}
    named = {Path(name).name for name in files}
    counts = {"supervisor": 1, "forwarder": 1, "execution": 2, "monitoring": 2}
    waits = {*provision.NIGHT_WAITS_FOR, *provision.run_units(counts)}
    assert {re.sub("@[0-9]+", "@", name) for name in waits} <= named


@pytest.mark.parametrize("error", [OSError("gone"), http.client.IncompleteRead(b"half")])
def test_metadata_that_gives_no_whole_answer_fails_by_name(error: Exception) -> None:
    def cut(request, timeout):
        raise error

    with pytest.raises(provision.Failed, match=f"did not answer: {type(error).__name__}"):
        provision.metadata(cut)
