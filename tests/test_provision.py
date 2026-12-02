"""The VM's provisioning step, `host/ithildin_provision.py`, against a stand-in AWS.

The VM runs the script with the system's Python and no package, so these tests load
it from its file, as tests/test_host_script.py loads the host's own script. Every AWS
answer comes from `Fake`, which records each request it is asked, and every command
the script runs comes from `Commands`. The script's Signature Version 4 is held to
botocore's own signer, and the files it writes to what runtime/settings.py reads.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import re
import subprocess
import sys
import urllib.parse
import urllib.request
from collections.abc import Mapping
from pathlib import Path

import pytest
from botocore.auth import S3SigV4Auth, SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials

from ithildinruntime.adapters import clients
from ithildinruntime.core import Mode, Plan, PlanDecision
from ithildinruntime.core.codec import encode
from ithildinruntime.runtime import deployment, settings, units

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
DIGEST = "sha256:" + "a" * 64
OTHER = "sha256:" + "b" * 64
ACCOUNT = "123456789012"
INSTANCE = "i-0123456789abcdef0"
MACHINE = provision.Machine(
    environment="shadow",
    deployment="shadow",
    bucket="ithildin-runtime-shadow",
    lake_bucket="lake-bucket",
    lake_prefix="lake",
    group="ithildin-shadow-vm",
    hook="ithildin-shadow-launch",
    parameters="/ithildin/shadow/heartbeat",
)
OWN = provision.Credential("AKIDVM", "vm-secret", "vm-token", NOW + dt.timedelta(hours=6))
USERS = dict(units.USERS)


def xml(tag: str, body: str) -> bytes:
    return f'<{tag} xmlns="https://example.amazonaws.com/doc/">{body}</{tag}>'.encode()


class Fake:
    """A stand-in for the instance metadata service, S3, SSM, STS and Auto Scaling."""

    def __init__(self) -> None:
        self.objects: dict[str, tuple[int, bytes]] = {
            "release/pin.json": (200, json.dumps({"digest": DIGEST}).encode()),
            f"release/deploys/{DIGEST}.json": (200, json.dumps({"digest": DIGEST}).encode()),
        }
        self.parameters = {
            "/ithildin/shadow/heartbeat/push_topic": "https://ntfy.example/topic\n",
            "/ithildin/shadow/heartbeat/dead_man": "https://hc-ping.example/uuid",
        }
        self.lasts = dt.timedelta(hours=1)
        self.refused: set[str] = set()
        self.hook: tuple[int, bytes] = (200, xml("CompleteLifecycleActionResponse", ""))
        self.asked: list[urllib.request.Request] = []

    def __call__(self, request: urllib.request.Request, timeout: float) -> tuple[int, bytes]:
        self.asked.append(request)
        parts = urllib.parse.urlsplit(request.full_url)
        host, path = parts.netloc, parts.path
        if host == "169.254.169.254":
            return self.metadata(request, path)
        assert request.get_header("Authorization", "").startswith("AWS4-HMAC-SHA256 Credential=")
        if host == "ithildin-runtime-shadow.s3.us-east-1.amazonaws.com":
            return self.objects.get(
                urllib.parse.unquote(path[1:]), (404, b"<Error><Code>NoSuchKey</Code></Error>")
            )
        form = dict(urllib.parse.parse_qsl((request.data or b"").decode()))
        if host == "ssm.us-east-1.amazonaws.com":
            names = json.loads(request.data or b"{}")["Names"]
            found = [
                {"Name": n, "Value": self.parameters[n]} for n in names if n in self.parameters
            ]
            return 200, json.dumps({"Parameters": found, "InvalidParameters": []}).encode()
        if host == "sts.us-east-1.amazonaws.com":
            role = form["RoleArn"].rsplit("/", 1)[-1]
            if role in self.refused:
                return (
                    403,
                    b"<ErrorResponse><Error><Code>AccessDenied</Code></Error></ErrorResponse>",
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
            assert form["Action"] == "CompleteLifecycleAction"
            return self.hook
        raise AssertionError(f"no stand-in for {host}")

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


class Commands:
    """A stand-in for every command the script runs, answering each by its first words."""

    def __init__(self, failing: tuple[str, ...] = ()) -> None:
        self.failing = failing
        self.ran: list[tuple[list[str], Mapping[str, str] | None]] = []

    def __call__(
        self, argv: list[str], env: Mapping[str, str] | None = None, timeout: int = 60
    ) -> subprocess.CompletedProcess[str]:
        self.ran.append((argv, env))
        said = " ".join(argv)
        failed = any(said.startswith(start) for start in self.failing)
        return subprocess.CompletedProcess(
            argv, 1 if failed else 0, "", "refused" if failed else ""
        )


def aws(fake: Fake) -> object:
    return provision.Aws("us-east-1", OWN, opener=fake, clock=lambda: NOW, pause=lambda _: None)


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


def test_each_role_it_assumes_is_one_the_bootstrap_creates() -> None:
    roles = (ROOT / "infra" / "shadow" / "bootstrap" / "roles.tf").read_text()
    listed = re.search(r"\n  components = \[([^\]]+)\]", roles)
    assert listed is not None
    created = re.findall(r'"([a-z]+)"', listed.group(1))
    users = provision.components(ROOT / "host" / "shadow" / "sysusers.d" / "ithildin.conf")
    assert users == USERS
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


# -- 1. settings -------------------------------------------------------------------------


def provisioned(tmp_path: Path) -> Path:
    root = tmp_path / "run"
    (root / "host").mkdir(parents=True)
    for component in USERS:
        (root / "own" / component).mkdir(parents=True)
    return root


def test_every_worker_and_the_forwarder_name_a_heartbeat_and_the_supervisor_none(
    tmp_path: Path,
) -> None:
    root = provisioned(tmp_path)
    provision.write_settings(MACHINE, aws(Fake()), USERS, root)
    for component in USERS:
        written = (root / "own" / component / "settings.toml").read_text()
        beats = 'heartbeat = "/run/ithildin/beat/heartbeat"' in written.splitlines()
        assert beats == (component != "supervisor"), component


@pytest.mark.parametrize("component", [c for c in USERS if c not in ("forwarder", "monitoring")])
def test_a_workers_file_is_one_runtime_settings_reads(tmp_path: Path, component: str) -> None:
    root = provisioned(tmp_path)
    provision.write_settings(MACHINE, aws(Fake()), USERS, root)
    boot = tmp_path / "boot_id"
    boot.write_text("boot-1\n")
    path = root / "own" / component / "settings.toml"
    read = settings.read_settings({settings.SETTINGS_VARIABLE: str(path)}, boot_id=boot)
    assert read.environment.name == "shadow"
    assert read.credentials == Path("/run/ithildin/own/credentials")
    assert (read.lake_bucket, read.lake_prefix) == ("lake-bucket", "lake")
    assert path.stat().st_mode & 0o777 == 0o400


def test_monitorings_and_the_forwarders_files_hold_the_keys_their_readers_read(
    tmp_path: Path,
) -> None:
    root = provisioned(tmp_path)
    provision.write_settings(MACHINE, aws(Fake()), USERS, root)

    def keys(component: str) -> set[str]:
        text = (root / "own" / component / "settings.toml").read_text()
        return {line.split(" = ")[0] for line in text.splitlines()}

    worker = {*settings._REQUIRED, *settings._ON_AWS, *settings._OPTIONAL}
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
        provision.write_settings(MACHINE, aws(fake), USERS, root)
    assert not list(root.rglob("*.toml"))


def test_a_parameter_the_store_lacks_fails(tmp_path: Path) -> None:
    fake = Fake()
    del fake.parameters["/ithildin/shadow/heartbeat/push_topic"]
    with pytest.raises(provision.Failed, match="holds no /ithildin/shadow/heartbeat/push_topic"):
        provision.write_settings(MACHINE, aws(fake), USERS, provisioned(tmp_path))


# -- 2. credentials ----------------------------------------------------------------------

IDENTITY = provision.Identity(ACCOUNT, "us-east-1", INSTANCE)


def test_each_process_but_the_forwarder_gets_its_own_roles_credential(tmp_path: Path) -> None:
    root = provisioned(tmp_path)
    fake = Fake()
    assert provision.write_credentials(MACHINE, IDENTITY, aws(fake), USERS, root) == 0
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
    assert provision.write_credentials(MACHINE, IDENTITY, aws(fake), USERS, root) == 0
    fake.lasts -= dt.timedelta(seconds=1)
    for path in root.glob("own/*/credentials"):
        path.unlink()
    assert provision.write_credentials(MACHINE, IDENTITY, aws(fake), USERS, root) == 8
    assert not list(root.glob("own/*/credentials"))


def test_one_refused_role_still_writes_the_others_and_fails(tmp_path: Path) -> None:
    root = provisioned(tmp_path)
    fake = Fake()
    fake.refused = {"ithildin-shadow-execution"}
    assert provision.write_credentials(MACHINE, IDENTITY, aws(fake), USERS, root) == 1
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
        format=1,
        deployment="shadow",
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
    assert fake.keys() == [
        "runs/shadow/2026-12-02/plan.json",
        "release/pin.json",
        f"release/deploys/{DIGEST}.json",
    ]
    verify, env = commands.ran[0]
    assert verify[:4] == [
        "/usr/bin/gh",
        "attestation",
        "verify",
        f"oci://{deployment.IMAGE}@{DIGEST}",
    ]
    assert "--bundle-from-oci" in verify
    assert verify[verify.index("--custom-trusted-root") + 1] == str(provision.TRUSTED_ROOT)
    assert verify[verify.index("--source-ref") + 1] == "refs/heads/main"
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
    fake.objects["runs/shadow/2026-12-02/plan.json"] = (200, plan_of(DIGEST))
    assert provision.write_pin(MACHINE, aws(fake), commands, root) == DIGEST
    assert "release/pin.json" not in fake.keys()
    assert commands.ran[0][0][3] == f"oci://{deployment.IMAGE}@{DIGEST}"


def test_the_session_date_is_the_exchanges() -> None:
    late = dt.datetime(2026, 12, 3, 3, 0, tzinfo=dt.UTC)
    assert provision.session_date(late) == "2026-12-02"


def test_a_plans_release_with_no_record_is_not_trusted(tmp_path: Path) -> None:
    fake = Fake()
    fake.objects["runs/shadow/2026-12-02/plan.json"] = (200, plan_of(OTHER))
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


@pytest.mark.parametrize("key", ["runs/shadow/2026-12-02/plan.json", "release/pin.json"])
def test_a_read_the_bucket_refuses_is_unreadable_never_absent(tmp_path: Path, key: str) -> None:
    fake = Fake()
    fake.objects[key] = (403, b"<Error><Code>AccessDenied</Code></Error>")
    with pytest.raises(provision.Unread, match="AccessDenied"):
        provision.write_pin(MACHINE, aws(fake), Commands(), provisioned(tmp_path))


def test_the_pin_unit_is_part_of_the_run_and_its_starts_require_it() -> None:
    systemd = ROOT / "host" / "shadow" / "systemd"
    pin = (systemd / "ithildin-pin.service").read_text().splitlines()
    assert "PartOf=ithildin.target" in pin and "RemainAfterExit=yes" in pin
    for name in ("supervisor", "forwarder"):
        lines = (systemd / f"ithildin-{name}.service").read_text().splitlines()
        assert "Requires=ithildin-pin.service" in lines
        assert "After=docker.service ithildin-pin.service" in lines


@pytest.mark.parametrize("name", ["settings", "firewall", "credentials", "pin", "hook"])
def test_each_provisioning_unit_pages_on_failure_and_has_a_start_limit(name: str) -> None:
    lines = (ROOT / "host" / "shadow" / "systemd" / f"ithildin-{name}.service").read_text()
    assert "OnFailure=ithildin-alarm@%n.service" in lines.splitlines()
    assert re.search(r"^StartLimitIntervalSec=\d+[dh]$", lines, re.M)
    assert re.search(r"^StartLimitBurst=\d+$", lines, re.M)
    assert f"ExecStart=/usr/bin/python3 {units.PROVISION_SCRIPT} {name}" in lines.splitlines()


# -- 4. the firewall ---------------------------------------------------------------------


def test_only_root_reaches_the_metadata_service_and_no_container_does() -> None:
    commands = Commands(failing=("iptables -w -C", "ip6tables -w -C"))
    provision.write_firewall(commands)
    inserted = [argv for argv, _ in commands.ran if "-I" in argv]
    assert inserted == [
        ["iptables", "-w", "-I", "OUTPUT", "1", "-d", "169.254.169.254/32", "-m", "owner", "!",
         "--uid-owner", "0", "-j", "REJECT"],
        ["iptables", "-w", "-I", "DOCKER-USER", "1", "-d", "169.254.169.254/32", "-j", "DROP"],
        ["ip6tables", "-w", "-I", "OUTPUT", "1", "-d", "fd00:ec2::254/128", "-m", "owner", "!",
         "--uid-owner", "0", "-j", "REJECT"],
        ["ip6tables", "-w", "-I", "DOCKER-USER", "1", "-d", "fd00:ec2::254/128", "-j", "DROP"],
    ]  # fmt: skip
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


def test_a_command_says_why_it_failed_in_one_line_that_names_no_account(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = tmp_path / "provision.toml"
    config.write_text(provision.toml(vars(MACHINE)))
    monkeypatch.setattr(provision, "CONFIG", config)
    fake = Fake()
    del fake.objects["release/pin.json"]
    assert provision.main(["pin"], opener=fake, runner=Commands()) == 1
    said = capsys.readouterr().out
    assert said.strip().splitlines() == [
        "ithildin-provision: release pin missing or unreadable: the bucket holds no pin"
    ]
    assert ACCOUNT not in said


def test_the_machine_file_names_every_value_and_nothing_else(tmp_path: Path) -> None:
    path = tmp_path / "provision.toml"
    path.write_text(provision.toml(vars(MACHINE)))
    assert provision.read_machine(path) == MACHINE
    path.write_text(provision.toml(vars(MACHINE) | {"region": "us-east-1"}))
    with pytest.raises(provision.Failed, match=r"names keys \['region'\]"):
        provision.read_machine(path)
    path.write_text(provision.toml(vars(MACHINE) | {"bucket": "../etc"}))
    with pytest.raises(provision.Failed, match="bucket is not a name"):
        provision.read_machine(path)
