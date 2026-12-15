"""The VM's provisioning step: settings, credentials, pin, firewall, hook, install, clock, abandon,
layer.

The units under host/<environment>/systemd run each command as root on a VM in AWS,
never on CI's one machine, whose units check writes its own stand-ins. Like
host/ithildin_host.py, this file uses the system's Python and its standard library
alone, because the VM holds no copy of the runtime's package. So it signs each AWS
call itself, with Signature Version 4, under the credential of the VM's own role,
which it reads from the instance metadata service. A copy of boto3 from Ubuntu's
archive would be a second package on root's path at boot, which `apt` could move
between two VMs of one launch template, so the signer is written here and a test holds
it to botocore's. It installs at /usr/lib/ithildin/ithildin_provision.py, which
runtime/units.py's `PROVISION_SCRIPT` names, with the host's files beside it. Of those,
`machine.toml` holds the environment's values from the release's table, which
runtime/units.py writes and a test holds. The VM's start-up data writes
`/etc/ithildin/provision.toml`, which holds the two values no tracked file holds,
marketlake's bucket and its prefix, and no secret. The start-up data infra/modules/vm
writes fetches every host file from GitHub at one commit, checks each against its
SHA-256, and installs them with item 6.

1. `settings` writes each unit's settings file, with the keys runtime/settings.py
   reads, the host's settings, the VM's instance id, and the files holding the push
   topic's address and the dead-man check's ping address, which it reads from Parameter
   Store. The instance id goes to `/run/ithildin/host/instance`, which only root reads,
   where execution's start command reads it to name the claim's runner. Never under
   `/run/ithildin/pin`, which every container mounts. Each goes to
   memory-backed storage under /run/ithildin, never to the start-up data. Every
   worker's file and the forwarder's names `heartbeat`, because runtime/settings.py
   makes the key optional and a worker without it never beats. The supervisor's names
   none, because its unit mounts no heartbeat folder and it beats to the bucket.
   It also reads the group's scaling activities for the one that launched this VM, and
   writes the supervisor's own folder a `launch` file of two lines: the instance id and
   `refresh` where the activity's cause says an instance refresh launched it, `other`
   for any other cause, `unfound` where no activity names this VM's launch, or `unread`
   where the read failed. The supervisor counts every word but `refresh` as an
   unplanned replacement, so a failed read never fails this step.
2. `credentials` assumes each process's role through the VM's role and writes that
   process's user a `[default]` credential file only that user reads. Its timer runs
   it every `INTERVAL`, and it refuses a credential that expires too soon, because
   adapters/clients.py reads the file again only every `REREAD` and tells botocore
   each credential lasts `ADVISORY` past that read, never learning its real expiry.
3. `pin` resolves the run's release into the pin file: the day's plan's release where
   the day's run already has a plan, and the pin otherwise. It trusts a digest that
   has no block record, has a deploy or a promotion record, and whose attestation names
   `SIGNER` on `REF`,
   verified from the bundle beside the image against the trusted root the start-up
   data installs, then pulls the image. It refuses an image whose Ubuntu release, read
   from the image's os-release without running it, differs from the host's, and then
   removes every other image of the runtime. A digest that fails ends with "release pin
   not trusted", an image of another release with "release image refused", and a pin
   missing or unreadable with "release pin missing or unreadable".
   Its unit is part of `ithildin.target`, and the supervisor's and the forwarder's
   units require it, so a run starts on a checked pin and keeps it until the stop.
   Where the VM's caps.toml names `[counts]`, the VM runs the release's layer, so before
   it writes the pin it copies that layer out of the verified image without running
   it, reads it, and installs it with `install_layer`. A layer it cannot install ends
   with "release layer refused: " and the reason, and leaves no release's file installed.
4. `firewall` lets only root reach the instance metadata service, by a rule matched on
   the process's owner, and drops traffic from Docker's bridges to the service's two
   addresses, never to all of 169.254.0.0/16, because data, execution and monitoring
   ask 169.254.169.123 for the time.
5. `hook` makes the pin check's resolve, pull, release check and removal, writes no
   pin, and completes the group's launch lifecycle hook, so the group counts a new VM
   in service only once its release is verified and pulled and, through the clock unit
   it requires, its clock is synchronised. A boot that is no launch has no hook to
   complete, which passes. Where the VM runs the release's layer, it also reads that
   layer as `pin` does, and installs nothing. On a new VM a refused layer completes
   the hook with ABANDON and pages. On a reboot no hook waits, so it passes and leaves
   the page to `pin`.

6. `install <host> <environment>`, run once by the start-up data after it has checked each
   file, installs the environment's units, users, directories, the two scripts,
   `machine.toml` on AWS and `caps.toml`, which the failure handler reads. CI's
   units check runs the same function on host/ci. No unit runs it, so its failure ends the
   start-up data, which abandons the launch hook through item 8, rather than paging.
7. `clock` makes Amazon Time Sync, at 169.254.169.123, chrony's one source, then waits
   until chrony reports the clock synchronised to it. It replaces chrony's whole
   configuration file, so neither Ubuntu's sources, which use NTS on a port the VM's
   security group never opens, nor a later image's, are read. chrony's default
   `authselectmode mix` gives each NTS source the `require` option, and while none of
   them can be reached chrony never sets the clock, so they are left out rather than
   left in and overruled with `authselectmode ignore`. The hook requires this unit, so
   a VM whose clock never synchronises at a launch is never put in service, and it
   pages.
8. `abandon --group <group> --hook <hook>` completes the group's launch hook with
   ABANDON, so Auto Scaling ends this VM within minutes rather than at the hook's
   heartbeat, an hour later. The start-up data runs it from its failure traps, which can
   fire before `machine.toml` is installed, so the group and the hook come as arguments.
   A boot that is no launch has no hook to abandon, which passes and leaves the VM
   running. No unit runs it, so its own failure pages nothing: the start-up data ignores
   it, and the VM waits for the hook's heartbeat as before.
9. `layer --image <repository>` is CI's stand-in for `pin`: it installs the release's
   layer of the digest the pin file names, from that repository, as `pin` does.

Nothing it prints names a credential, an account or an address other than a time
server's, so no AWS answer's message is printed, only its code. Each failure ends with 1
and one line saying why, and the unit's `OnFailure` handler pages it with that line,
except the settings step's own, which comes before the push topic's address exists, and
`install`'s and `abandon`'s, which no unit runs. So
the session-ready check, which infra/shadow holds beside shadow's VM group and #487 adds
beside paper's, catches a VM that
never gets that far before a session, and the dead-man check catches one that reboots into
that failure during one.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import hmac
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ElementTree
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

CONFIG = Path("/etc/ithildin/provision.toml")
RELEASE_VALUES = Path("/usr/lib/ithildin/machine.toml")
RUN = Path("/run/ithildin")
SYSUSERS = Path("/etc/sysusers.d/ithildin.conf")

# What every environment on AWS pulls and trusts, as scripts/deploy_shadow.py verifies a
# digest before it becomes a pin. tests/test_provision.py holds these equal to it and to
# runtime/deployment.py's IMAGE.
IMAGE = "ghcr.io/l3a0/ithildin-runtime"
REPOSITORY = "l3a0/ithildin-runtime"
SIGNER = ".github/workflows/sign.yml"
REF = "refs/heads/main"
# The verifier and the trusted root the start-up data installs, so the VM needs no
# GitHub credential and trusts no root the registry serves. `gh` refuses to run with no
# token at all, though a verify from a bundle with a custom root calls no GitHub API, so
# it is given a placeholder.
VERIFIER = Path("/usr/bin/gh")
# The host's release, which the image's must equal.
HOST_OS_RELEASE = Path("/etc/os-release")
TRUSTED_ROOT = Path("/usr/lib/ithildin/trusted_root.jsonl")

# The exchange's zone, in which a run is named by its session date.
ZONE = ZoneInfo("America/New_York")

# Each process's role lasts an hour, the most bootstrap/roles.tf lets it last. The writer
# runs every `INTERVAL`, so after one failed run a file is at most two intervals old. A
# client reads the file again every `REREAD` and treats what it read as lasting `ADVISORY`
# past that, adapters/clients.py's two values, which tests/test_provision.py holds equal.
SESSION = dt.timedelta(hours=1)
INTERVAL = dt.timedelta(minutes=15)
REREAD = dt.timedelta(minutes=5)
ADVISORY = dt.timedelta(minutes=15)

# The processes that call no AWS service, and so get no role and no credential file.
NO_ROLE = frozenset({"forwarder"})

# How often a call to AWS or the registry is tried, and how long between tries.
TRIES = 3
PAUSE = 10.0
TIMEOUT = 10.0
# The longest a verify or a pull may take.
VERIFY_TIMEOUT = 120
# The credential writer's run and the pin check, which waits for it, fit before the
# session-ready check is due, half an hour after the start timer, which
# tests/test_provision.py holds.
PULL_TIMEOUT = 240

# The longest one iptables call may take, past its own 30-second wait for the table's lock.
FIREWALL_TIMEOUT = 40

# Why Auto Scaling launched this VM: words its scaling activity's cause holds on a launch by an
# instance refresh, as #744 records them from shadow's group, and how far back the read looks.
# AWS's API reference shows no refresh cause, so any other wording reads as unplanned. A refusal,
# a throttled answer included, is not tried again and reads as `unread`, which also counts as
# unplanned: the price is that a throttled read during a deploy spends the session's one
# unplanned replacement, and the supervisor's `supervisor.launch-unread` page says so at once.
REFRESH_CAUSE = "in response to an instance refresh"
LAUNCH_RECORDS = 100
LAUNCH_PAGES = 5
METADATA = "http://169.254.169.254"
METADATA_V6 = "fd00:ec2::254"

Run = Callable[[list[str], Mapping[str, str] | None, int], subprocess.CompletedProcess[str]]


def run(
    argv: list[str], env: Mapping[str, str] | None = None, timeout: int = 60
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            argv, capture_output=True, text=True, check=False, env=env, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(argv, 124, "", f"timed out after {timeout}s")
    except OSError as error:
        return subprocess.CompletedProcess(argv, 127, "", f"cannot run: {type(error).__name__}")


def say(line: str) -> None:
    print(f"ithildin-provision: {line}", flush=True)


class Failed(Exception):
    """A step that did not pass, with why in words that name no secret and no account."""


class Untrusted(Failed):
    """The digest the run would start on failed a check of where it came from."""


class Unread(Failed):
    """The pin, or the day's plan, is missing or could not be read."""


class Refused(Failed):
    """An AWS call answered with an error. Only its code is in the words, since AWS's
    message can name the account, and the message is kept apart for the one caller
    that reads it."""

    def __init__(self, said: str, message: str) -> None:
        super().__init__(said)
        self.message = message


def last_line(text: str) -> str:
    """The last line a command wrote, cut short, for a failure's one line."""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1][:200] if lines else "nothing"


# -- the machine values -----------------------------------------------------------------


@dataclass(frozen=True)
class Machine:
    """The environment's values, from `RELEASE_VALUES`, and marketlake's, from `CONFIG`."""

    environment: str
    deployment: str
    bucket: str
    group: str
    hook: str
    parameters: str
    lake_bucket: str
    lake_prefix: str


# The keys each file holds. runtime/units.py writes the first from the release's table.
FROM_RELEASE = ("environment", "deployment", "bucket", "group", "hook", "parameters")
FROM_MACHINE = ("lake_bucket", "lake_prefix")

_NAME = re.compile(r"[a-z0-9][a-z0-9.-]{0,62}")


def _keys(path: Path, keys: tuple[str, ...]) -> dict[str, object]:
    try:
        values = tomllib.loads(path.read_text())
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise Failed(f"{path} cannot be read: {type(error).__name__}") from None
    unknown = sorted(set(values) - set(keys))
    missing = sorted(set(keys) - set(values))
    if unknown or missing:
        raise Failed(f"{path} names keys {unknown} no step reads, and lacks {missing}")
    return values


def read_machine(release: Path | None = None, config: Path | None = None) -> Machine:
    values = _keys(release or RELEASE_VALUES, FROM_RELEASE)
    values |= _keys(config or CONFIG, FROM_MACHINE)
    path = "the machine's values"
    for key, value in values.items():
        if not isinstance(value, str) or not value:
            raise Failed(f"{path}: {key} is not a string")
        if key == "parameters":
            if not re.fullmatch(r"(/[a-z0-9_-]+)+", value):
                raise Failed(f"{path}: parameters is not a parameter path")
        elif not _NAME.fullmatch(value):
            raise Failed(f"{path}: {key} is not a name")
    return Machine(**values)  # type: ignore[arg-type]


def components(path: Path | None = None) -> dict[str, int]:
    """Each component's user id, from the users file runtime/units.py writes, in its order."""
    path = path or SYSUSERS
    found: dict[str, int] = {}
    for line in path.read_text().splitlines():
        words = line.split()
        if len(words) >= 3 and words[0] == "u" and words[1].startswith("ithildin-"):
            uid = words[2].split(":")[0]
            found[words[1].removeprefix("ithildin-")] = int(uid)
    if not found:
        raise Failed(f"{path} names no ithildin user")
    return found


# -- AWS, signed by hand ----------------------------------------------------------------


@dataclass(frozen=True)
class Credential:
    access_key: str
    secret_key: str
    token: str
    expires: dt.datetime


Open = Callable[[urllib.request.Request, float], tuple[int, bytes]]


def open_url(request: urllib.request.Request, timeout: float) -> tuple[int, bytes]:
    """The status and body of one request. No proxy, so no variable can send a call elsewhere."""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as answer:
            return int(answer.status), answer.read()
    except urllib.error.HTTPError as error:
        return int(error.code), error.read()


def _quote(text: str) -> str:
    return urllib.parse.quote(text, safe="-_.~")


def sign(
    method: str,
    url: str,
    *,
    service: str,
    region: str,
    credential: Credential,
    body: bytes,
    headers: Mapping[str, str],
    now: dt.datetime,
) -> dict[str, str]:
    """Every header a request needs, its Signature Version 4 `Authorization` included.

    The URL's path must already be encoded once, as S3 reads it, and its query is
    encoded again in canonical order. tests/test_provision.py holds the result equal to
    botocore's own signer.
    """
    parts = urllib.parse.urlsplit(url)
    stamp = now.astimezone(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
    day = stamp[:8]
    payload = hashlib.sha256(body).hexdigest()
    signed = {k.lower(): " ".join(v.split()) for k, v in headers.items()}
    signed |= {"host": parts.netloc, "x-amz-date": stamp}
    if service == "s3":
        signed["x-amz-content-sha256"] = payload
    if credential.token:
        signed["x-amz-security-token"] = credential.token
    names = sorted(signed)
    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    canonical = "\n".join(
        [
            method,
            parts.path or "/",
            "&".join(f"{_quote(k)}={_quote(v)}" for k, v in sorted(query)),
            "".join(f"{name}:{signed[name]}\n" for name in names),
            ";".join(names),
            payload,
        ]
    )
    scope = f"{day}/{region}/{service}/aws4_request"
    to_sign = "\n".join(
        ["AWS4-HMAC-SHA256", stamp, scope, hashlib.sha256(canonical.encode()).hexdigest()]
    )
    key = f"AWS4{credential.secret_key}".encode()
    for part in (day, region, service, "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    result = {name: signed[name] for name in names if name != "host"}
    result["authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={credential.access_key}/{scope}, "
        f"SignedHeaders={';'.join(names)}, Signature={signature}"
    )
    return result


class Aws:
    """The few AWS calls the provisioning step makes, under one credential."""

    def __init__(
        self,
        region: str,
        credential: Credential,
        *,
        opener: Open = open_url,
        clock: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
        pause: Callable[[float], None] = time.sleep,
    ) -> None:
        self.region = region
        self.credential = credential
        self.opener = opener
        self.clock = clock
        self.pause = pause

    def call(
        self, service: str, url: str, *, method: str = "GET", body: bytes = b"", **headers: str
    ) -> tuple[int, bytes]:
        """One call, tried again on a dropped connection or a server's error.

        An answer below 500 is the answer, so a refusal or a missing key is never tried
        again. Only the status and the body leave this, never the request.
        """
        for attempt in range(TRIES):
            signed = sign(
                method,
                url,
                service=service,
                region=self.region,
                credential=self.credential,
                body=body,
                headers=headers,
                now=self.clock(),
            )
            request = urllib.request.Request(url, data=body or None, headers=signed, method=method)
            try:
                status, answer = self.opener(request, TIMEOUT)
            except (OSError, urllib.error.URLError) as error:
                status, answer = 0, type(error).__name__.encode()
            if 0 < status < 500:
                return status, answer
            if attempt < TRIES - 1:
                self.pause(PAUSE)
        raise Failed(f"{service} did not answer after {TRIES} tries, the last with {status}")

    def get_object(self, bucket: str, key: str) -> bytes | None:
        """The object's bytes, or None where the bucket says it holds no such key."""
        path = urllib.parse.quote(key, safe="/-_.~")
        url = f"https://{bucket}.s3.{self.region}.amazonaws.com/{path}"
        status, body = self.call("s3", url)
        if status == 200:
            return body
        if status == 404:
            return None
        raise Failed(f"s3 refused a read of {key} with {status} {_code(body)}")

    def parameters(self, names: list[str]) -> dict[str, str]:
        """Each parameter's decrypted value, by name. A name Parameter Store lacks fails."""
        status, body = self.call(
            "ssm",
            f"https://ssm.{self.region}.amazonaws.com/",
            method="POST",
            body=json.dumps({"Names": names, "WithDecryption": True}).encode(),
            **{
                "Content-Type": "application/x-amz-json-1.1",
                "X-Amz-Target": "AmazonSSM.GetParameters",
            },
        )
        if status != 200:
            raise Failed(
                f"ssm refused a read of {len(names)} parameters with {status} {_code(body)}"
            )
        try:
            found = {p["Name"]: p["Value"] for p in json.loads(body).get("Parameters", [])}
        except (ValueError, KeyError, TypeError, AttributeError):
            raise Failed("ssm answered GetParameters with no list of parameters") from None
        missing = sorted(set(names) - found.keys())
        if missing:
            raise Failed(f"Parameter Store holds no {', '.join(missing)}")
        return found

    def _query(self, service: str, version: str, action: str, **fields: str) -> ElementTree.Element:
        body = urllib.parse.urlencode({"Action": action, "Version": version, **fields}).encode()
        status, answer = self.call(
            service,
            f"https://{service}.{self.region}.amazonaws.com/",
            method="POST",
            body=body,
            **{"Content-Type": "application/x-www-form-urlencoded; charset=utf-8"},
        )
        if status != 200:
            raise Refused(
                f"{service} refused {action} with {status} {_code(answer)}", _message(answer)
            )
        try:
            return ElementTree.fromstring(answer)
        except ElementTree.ParseError:
            raise Failed(f"{service} answered {action} with no XML") from None

    def assume_role(self, role_arn: str, session: str) -> Credential:
        tree = self._query(
            "sts",
            "2011-06-15",
            "AssumeRole",
            RoleArn=role_arn,
            RoleSessionName=session,
            DurationSeconds=str(int(SESSION.total_seconds())),
        )
        found = {element.tag.rsplit("}", 1)[-1]: element.text or "" for element in tree.iter()}
        try:
            return Credential(
                found["AccessKeyId"],
                found["SecretAccessKey"],
                found["SessionToken"],
                _instant(found["Expiration"]),
            )
        except (KeyError, ValueError):
            raise Failed("sts answered AssumeRole with no whole credential") from None

    def launch_cause(self, group: str, instance: str) -> str:
        """Why Auto Scaling launched `instance`: `refresh`, `other` or `unfound`.

        It reads the group's scaling activities, newest first, a page of
        `LAUNCH_RECORDS` at a time for up to `LAUNCH_PAGES` pages, and takes the one
        whose description is the launch of `instance`. A refresh is a cause that
        says the instance was launched in response to an instance refresh.
        """
        token = ""
        for _ in range(LAUNCH_PAGES):
            fields = {"AutoScalingGroupName": group, "MaxRecords": str(LAUNCH_RECORDS)}
            if token:
                fields["NextToken"] = token
            tree = self._query("autoscaling", "2011-01-01", "DescribeScalingActivities", **fields)
            launched = re.compile(
                rf"Launching a new EC2 instance: {re.escape(instance)}(?![0-9a-f])"
            )
            for member in tree.iter():
                if _local(member.tag) != "member":
                    continue
                said = {_local(field.tag): field.text or "" for field in member}
                if launched.match(said.get("Description", "")):
                    return "refresh" if REFRESH_CAUSE in said.get("Cause", "").lower() else "other"
            token = next(
                (e.text or "" for e in tree.iter() if _local(e.tag) == "NextToken" and e.text), ""
            )
            if not token:
                break
        return "unfound"

    def complete_hook(
        self,
        group: str,
        hook: str,
        instance: str,
        result: Literal["CONTINUE", "ABANDON"] = "CONTINUE",
    ) -> bool:
        """Complete the launch hook. False where the instance has no hook waiting on it."""
        try:
            self._query(
                "autoscaling",
                "2011-01-01",
                "CompleteLifecycleAction",
                AutoScalingGroupName=group,
                LifecycleHookName=hook,
                InstanceId=instance,
                LifecycleActionResult=result,
            )
        except Refused as error:
            # Auto Scaling's words for an instance with no action waiting, as after a reboot.
            if "No active Lifecycle Action found" in error.message:
                return False
            raise
        return True


def _local(tag: str) -> str:
    """An XML element's name without its namespace."""
    return tag.rsplit("}", 1)[-1]


def _code(body: bytes) -> str:
    """The error's code from an AWS answer, never its message, which can name the account."""
    text = body[:2000].decode("utf-8", errors="replace")
    found = re.search(r"<Code>([A-Za-z.]+)</Code>", text) or re.search(
        r'"__type"\s*:\s*"(?:[^"#]*#)?([A-Za-z.]+)"', text
    )
    return found.group(1) if found else "with no code"


def _message(body: bytes) -> str:
    text = body[:2000].decode("utf-8", errors="replace")
    found = re.search(r"<Message>([^<]*)</Message>", text)
    return found.group(1) if found else ""


def _instant(text: str) -> dt.datetime:
    return dt.datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(dt.UTC)


@dataclass(frozen=True)
class Identity:
    account: str
    region: str
    instance: str


def metadata(opener: Open = open_url) -> tuple[Identity, Credential]:
    """The instance's identity and its role's credential, through IMDSv2's session token."""
    put = urllib.request.Request(
        f"{METADATA}/latest/api/token",
        method="PUT",
        headers={"X-aws-ec2-metadata-token-ttl-seconds": "300"},
    )

    def read(request: urllib.request.Request) -> bytes:
        try:
            status, body = opener(request, TIMEOUT)
        except (OSError, urllib.error.URLError) as error:
            raise Failed(
                f"the instance metadata service did not answer: {type(error).__name__}"
            ) from None
        if status != 200:
            raise Failed(f"the instance metadata service answered {status}")
        return body

    token = read(put).decode()
    ask = lambda path: urllib.request.Request(  # noqa: E731
        f"{METADATA}{path}", headers={"X-aws-ec2-metadata-token": token}
    )
    document = json.loads(read(ask("/latest/dynamic/instance-identity/document")))
    role = read(ask("/latest/meta-data/iam/security-credentials/")).decode().strip()
    if not role or "\n" in role:
        raise Failed("the instance metadata service names no one role")
    held = json.loads(read(ask(f"/latest/meta-data/iam/security-credentials/{role}")))
    try:
        identity = Identity(document["accountId"], document["region"], document["instanceId"])
        credential = Credential(
            held["AccessKeyId"],
            held["SecretAccessKey"],
            held["Token"],
            _instant(held["Expiration"]),
        )
    except (KeyError, ValueError):
        raise Failed("the instance metadata service gave no whole identity or credential") from None
    return identity, credential


# -- writing files root owns or hands to a user -----------------------------------------


def write_file(path: Path, text: str, *, uid: int = 0, mode: int = 0o400) -> None:
    """Write `path` whole, owned by `uid` with `mode`, refusing a link at either name.

    Owner and mode are set on the open file before a byte is written, so no reader ever
    sees the file with other rights, and the rename replaces it in one step.
    """
    part = path.with_name(path.name + ".part")
    part.unlink(missing_ok=True)
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        if os.geteuid() == 0:
            os.fchown(fd, uid, uid)
        os.fchmod(fd, mode)
        os.write(fd, text.encode())
        os.fsync(fd)
    finally:
        os.close(fd)
    os.rename(part, path)


def toml(values: Mapping[str, str]) -> str:
    return "".join(f"{key} = {json.dumps(value)}\n" for key, value in values.items())


# -- 1. settings ------------------------------------------------------------------------

# The paths each container sees, runtime/units.py's CONTAINER_PATHS, which
# tests/test_provision.py holds equal.
INSIDE = {
    "settings": "/run/ithildin/own/settings.toml",
    "heartbeat": "/run/ithildin/beat/heartbeat",
    "pin": "/run/ithildin/pin/pin",
    "release_file": "/run/ithildin/release/release",
    "mirror": "/var/lib/ithildin/mirror",
    "state": "/run/ithildin/state",
    "forwarder_state": "/run/ithildin/forwarder",
    "journal": "/run/ithildin/journal",
}
OWN = "/run/ithildin/own"
# Where the supervisor's container sees the launch file, runtime/settings.py's LAUNCH.
LAUNCH = OWN + "/launch"


def settings_of(
    machine: Machine, component: str, counts: Mapping[str, object] | None = None
) -> dict[str, str]:
    """The settings file `component`'s container reads, by the keys runtime/settings.py reads.

    Where the VM runs the release's layer, `counts` are its own, and every file but the
    forwarder's says so and names the deployment's execution count, which execution divides
    the broker's rate limit by. Otherwise it names neither, since a release from before #726
    refuses a key it does not know.
    """
    if component == "forwarder":
        return {
            "environment": machine.environment,
            "push_topic": f"{OWN}/push_topic",
            "state": INSIDE["forwarder_state"],
            "journal": INSIDE["journal"],
            "heartbeat": INSIDE["heartbeat"],
        }
    values = {
        "environment": machine.environment,
        "mirror": INSIDE["mirror"],
        "lake_bucket": machine.lake_bucket,
        "lake_prefix": machine.lake_prefix,
        "pin": INSIDE["pin"],
        "release_file": INSIDE["release_file"],
        "credentials": f"{OWN}/credentials",
    }
    if component != "supervisor":
        values["heartbeat"] = INSIDE["heartbeat"]
    if component == "monitoring":
        values |= {
            "push_topic": f"{OWN}/push_topic",
            "dead_man": f"{OWN}/dead_man",
            "state": INSIDE["state"],
            "forwarder_state": INSIDE["forwarder_state"],
        }
    if counts is not None:
        values |= {"layer": "release", "executions": str(executions(counts))}
    return values


def executions(counts: Mapping[str, object]) -> int:
    """How many execution instances run across the deployment, from the VM's own counts.

    A deployment runs on one VM, which the release's layer's reader holds the counts to,
    so the VM's count is the deployment's.
    """
    count, vms = counts.get("execution"), counts.get("vms")
    if not isinstance(count, int) or isinstance(count, bool) or vms != 1 or not 1 <= count <= 9:
        raise Failed("the VM's counts name no execution count of one VM from 1 to 9")
    return count


def _address(name: str, value: str) -> str:
    value = value.strip()
    if not value.startswith("https://") or any(c.isspace() for c in value):
        raise Failed(f"the parameter {name} holds no one https address")
    return value


# An EC2 instance id, which runtime/units.py's start command and the send stage check again.
INSTANCE = re.compile(r"i-[0-9a-f]{8,17}")


def write_settings(
    machine: Machine,
    aws: Aws,
    users: Mapping[str, int],
    root: Path | None = None,
    *,
    instance: str,
    counts: Mapping[str, object] | None = None,
) -> None:
    if not INSTANCE.fullmatch(instance):
        raise Failed("the instance metadata service gave no instance id of EC2's form")
    root = root or RUN
    topic_name = f"{machine.parameters}/push_topic"
    dead_name = f"{machine.parameters}/dead_man"
    found = aws.parameters([topic_name, dead_name])
    topic, dead_man = _address(topic_name, found[topic_name]), _address(dead_name, found[dead_name])
    host = root / "host"
    write_file(host / "instance", instance + "\n")
    write_file(host / "push_topic", topic + "\n")
    write_file(
        host / "settings.toml",
        toml({"environment": machine.environment, "push_topic": str(host / "push_topic")}),
    )
    for component, uid in users.items():
        own = root / "own" / component
        if component == "supervisor":
            word = launch_word(machine, aws, instance)
            write_file(own / "launch", f"{instance}\n{word}\n", uid=uid)
            # The file sits where no person prints it, so the log names what it holds.
            say(f"wrote the supervisor's launch file: {instance} {word}")
        if component in ("forwarder", "monitoring"):
            write_file(own / "push_topic", topic + "\n", uid=uid)
        if component == "monitoring":
            write_file(own / "dead_man", dead_man + "\n", uid=uid)
        write_file(own / "settings.toml", toml(settings_of(machine, component, counts)), uid=uid)
    say(f"wrote the host's settings and {len(users)} units' settings")


def launch_word(machine: Machine, aws: Aws, instance: str) -> str:
    """The word the supervisor's launch file names, which a failed read makes `unread`."""
    try:
        return aws.launch_cause(machine.group, instance)
    except Failed as error:
        say(
            "the group's scaling activities could not be read, so the launch reads as "
            f"unplanned: {error}"
        )
        return "unread"


# -- 2. credentials ---------------------------------------------------------------------


def credential_file(credential: Credential) -> str:
    return (
        "[default]\n"
        f"aws_access_key_id = {credential.access_key}\n"
        f"aws_secret_access_key = {credential.secret_key}\n"
        f"aws_session_token = {credential.token}\n"
    )


def write_credentials(
    machine: Machine,
    identity: Identity,
    aws: Aws,
    users: Mapping[str, int],
    root: Path | None = None,
) -> list[str]:
    """Write each process's credential file, and return why each one that failed did.

    A credential that expires before the next two runs and a client's longest hold have
    passed is refused, since a client could then sign with it after it died.
    """
    root = root or RUN
    failed: list[str] = []
    least = 2 * INTERVAL + REREAD + ADVISORY
    for component, uid in users.items():
        if component in NO_ROLE:
            continue
        role = f"arn:aws:iam::{identity.account}:role/ithildin-{machine.environment}-{component}"
        try:
            credential = aws.assume_role(role, f"{component}-{identity.instance}"[:64])
            if credential.expires - aws.clock() < least:
                raise Failed(f"the credential STS gave lasts less than {least}")
            write_file(
                root / "own" / component / "credentials", credential_file(credential), uid=uid
            )
        except Failed as error:
            failed.append(f"{component}: {error.args[0]}")
            say(f"no credential written for {failed[-1]}")
        except Exception as error:  # noqa: BLE001 - one process's fault leaves the others' files
            failed.append(f"{component}: {type(error).__name__}")
            say(f"no credential written for {failed[-1]}")
    return failed


# -- 3. the pin -------------------------------------------------------------------------

DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def session_date(now: dt.datetime) -> str:
    """The run's name on a session day: its date on the exchange's clock."""
    return now.astimezone(ZONE).date().isoformat()


def _digest_in(body: bytes, key: str, field: str) -> str:
    try:
        value = json.loads(body).get(field)
    except (ValueError, AttributeError):
        value = None
    if not isinstance(value, str) or not DIGEST.fullmatch(value):
        raise Unread(f"release pin missing or unreadable: {key} names no one sha256 digest")
    return value


def resolve(machine: Machine, aws: Aws) -> tuple[str, str]:
    """The digest the run starts on, and what named it: the day's plan, else the pin."""
    plan = f"runs/{machine.deployment}/{session_date(aws.clock())}/plan.json"
    try:
        held = aws.get_object(machine.bucket, plan)
    except Failed as error:
        raise Unread(
            f"release pin missing or unreadable: the day's plan: {error.args[0]}"
        ) from None
    if held is not None:
        return _digest_in(held, plan, "release"), "the day's plan"
    try:
        pin = aws.get_object(machine.bucket, "release/pin.json")
    except Failed as error:
        raise Unread(f"release pin missing or unreadable: {error.args[0]}") from None
    if pin is None:
        raise Unread("release pin missing or unreadable: the bucket holds no pin")
    return _digest_in(pin, "release/pin.json", "digest"), "the pin"


def recorded(machine: Machine, aws: Aws, digest: str) -> str:
    """Which record admits `digest` in this environment: a deploy or a promotion.

    A digest a rollback blocked is refused first, whatever named it, because a pin or a
    plan is a plain S3 write that can skip the tools that read block records. A block
    record that cannot be read refuses too, rather than reading as no block.
    """
    blocked = f"release/blocked/{digest}.json"
    try:
        block = aws.get_object(machine.bucket, blocked)
    except Failed as error:
        raise Untrusted(f"release pin not trusted: {digest}: {error.args[0]}") from None
    if block is not None:
        raise Untrusted(f"release pin not trusted: {digest}: a rollback blocked it")
    for kind in ("deploys", "promotions"):
        key = f"release/{kind}/{digest}.json"
        try:
            body = aws.get_object(machine.bucket, key)
        except Failed as error:
            raise Untrusted(f"release pin not trusted: {digest}: {error.args[0]}") from None
        if body is not None:
            if _digest_in(body, key, "digest") != digest:
                raise Untrusted(f"release pin not trusted: {digest}: {key} names another digest")
            return kind.removesuffix("s")
    raise Untrusted(f"release pin not trusted: {digest}: no deploy or promotion record")


def verify(digest: str, runner: Run = run) -> None:
    """Check the digest's attestation names `SIGNER` on `REF`, from the bundle beside it."""
    with tempfile.TemporaryDirectory() as empty:
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": empty,
            "GH_CONFIG_DIR": empty,
            "GH_TOKEN": "none",
            "GH_PROMPT_DISABLED": "1",
            "GH_NO_UPDATE_NOTIFIER": "1",
        }
        done = runner(
            [
                str(VERIFIER),
                "attestation",
                "verify",
                f"oci://{IMAGE}@{digest}",
                "--bundle-from-oci",
                "--repo",
                REPOSITORY,
                "--signer-workflow",
                f"{REPOSITORY}/{SIGNER}",
                "--source-ref",
                REF,
                "--custom-trusted-root",
                str(TRUSTED_ROOT),
            ],
            env,
            VERIFY_TIMEOUT,
        )
    if done.returncode in (124, 127):
        # The verifier never answered, which says nothing of the digest.
        raise Failed(f"the verifier {VERIFIER} did not run to an answer: {last_line(done.stderr)}")
    if done.returncode != 0:
        # gh ends with 1 both on a refusal and when it cannot fetch the bundle, so its own
        # last line says which.
        raise Untrusted(
            f"release pin not trusted: {digest}: no attestation by {SIGNER} on {REF} was "
            f"verified: {last_line(done.stderr)}"
        )


def pull(digest: str, runner: Run = run, pause: Callable[[float], None] = time.sleep) -> None:
    done = None
    for attempt in range(TRIES):
        done = runner(
            ["/usr/bin/docker", "pull", "--quiet", f"{IMAGE}@{digest}"], None, PULL_TIMEOUT
        )
        if done.returncode == 0:
            return
        if attempt < TRIES - 1:
            pause(PAUSE)
    said = last_line(done.stderr) if done is not None else "nothing"
    raise Failed(f"the release image {digest} could not be pulled after {TRIES} tries: {said}")


def os_release(text: str) -> str | None:
    """The `VERSION_ID` an os-release file names, such as 26.04, or None."""
    for line in text.splitlines():
        key, _, value = line.partition("=")
        if key.strip() == "VERSION_ID":
            return value.strip().strip('"').strip("'") or None
    return None


def same_release(digest: str, runner: Run = run, host: Path | None = None) -> str:
    """Refuse an image whose Ubuntu release differs from the host's, and say which it is.

    The forwarder reads the host's journal with the image's own `journalctl`, so the two
    must be one release. The image's /etc/os-release is copied out of a container that
    is created and never started, so nothing in the image runs. The file is a link to
    /usr/lib/os-release, which `docker cp -L` follows.
    """
    try:
        ours = os_release((host or HOST_OS_RELEASE).read_text())
    except OSError as error:
        raise Failed(f"the host's release cannot be read: {type(error).__name__}") from None
    if ours is None:
        raise Failed("the host's release cannot be read: its os-release names no VERSION_ID")
    made = runner(["/usr/bin/docker", "create", "--quiet", f"{IMAGE}@{digest}"], None, 60)
    if made.returncode != 0:
        raise Failed(f"the release image {digest} could not be opened: {last_line(made.stderr)}")
    container = made.stdout.strip()
    try:
        with tempfile.TemporaryDirectory() as folder:
            copy = Path(folder) / "os-release"
            done = runner(
                ["/usr/bin/docker", "cp", "-L", f"{container}:/etc/os-release", str(copy)], None, 60
            )
            if done.returncode != 0:
                raise Failed(
                    f"the release image {digest} holds no readable os-release: "
                    f"{last_line(done.stderr)}"
                )
            theirs = os_release(copy.read_text())
    finally:
        runner(["/usr/bin/docker", "rm", container], None, 60)
    if theirs != ours:
        raise Untrusted(
            f"release image refused: {digest} is Ubuntu {theirs or 'of no release'} "
            f"and the host is Ubuntu {ours}"
        )
    return ours


def prune(digest: str, runner: Run = run) -> int:
    """Remove every image of the runtime but `digest`, and say how many went.

    Shadow deploys on every merge and a VM lives until its template changes, so its disk
    would fill. Docker refuses to remove an image a container still uses, and that
    refusal is no failure: the image goes at a later check.
    """
    listed = runner(
        [
            "/usr/bin/docker",
            "image",
            "ls",
            "--digests",
            "--no-trunc",
            "--format",
            "{{.Repository}}@{{.Digest}}",
            IMAGE,
        ],
        None,
        60,
    )
    if listed.returncode != 0:
        say(f"the runtime's other images were not listed: {last_line(listed.stderr)}")
        return 0
    removed = 0
    for line in sorted(set(listed.stdout.split())):
        if line == f"{IMAGE}@{digest}" or not line.startswith(f"{IMAGE}@sha256:"):
            continue
        if runner(["/usr/bin/docker", "image", "rm", line], None, 120).returncode == 0:
            removed += 1
    return removed


def checked(machine: Machine, aws: Aws, runner: Run = run) -> tuple[str, str, str]:
    """Resolve the run's digest, admit it by its record and attestation, and pull it.

    Once pulled, the image must be the host's Ubuntu release, and every other image of
    the runtime is removed.
    """
    digest, source = resolve(machine, aws)
    record = recorded(machine, aws, digest)
    verify(digest, runner)
    pull(digest, runner, aws.pause)
    release = same_release(digest, runner)
    removed = prune(digest, runner)
    say(f"{digest} is Ubuntu {release}, as the host is, and {removed} older images were removed")
    return digest, source, record


def write_pin(
    machine: Machine,
    aws: Aws,
    runner: Run = run,
    root: Path | None = None,
    counts: Mapping[str, object] | None = None,
) -> str:
    """Check the run's digest and pull it, install its release's layer where the VM runs
    one, and only then write the pin file, which the supervisor and the forwarder read."""
    root = root or RUN
    digest, source, record = checked(machine, aws, runner)
    if counts is not None:
        install_layer(f"{IMAGE}@{digest}", digest, counts, runner)
    write_file(root / "pin" / "pin", digest + "\n", mode=0o444)
    say(f"the run starts on {digest}, from {source}, with a {record} record and its attestation")
    return digest


# -- 4. the firewall --------------------------------------------------------------------


def firewall_rules() -> list[tuple[str, list[str]]]:
    """Each rule, by the tool that holds it. Each is checked first, so a second run adds none."""
    rules: list[tuple[str, list[str]]] = []
    for tool, address in (("iptables", "169.254.169.254/32"), ("ip6tables", f"{METADATA_V6}/128")):
        # Root's processes alone reach the service from the host.
        rules.append(
            (
                tool,
                ["OUTPUT", "-d", address, "-m", "owner", "!", "--uid-owner", "0", "-j", "REJECT"],
            )
        )
        # A container's traffic is forwarded from its bridge, so no owner is known there.
        rules.append((tool, ["DOCKER-USER", "-d", address, "-j", "DROP"]))
    return rules


def write_firewall(runner: Run = run) -> None:
    for tool, rule in firewall_rules():
        if runner([tool, "-w", "30", "-C", *rule], None, FIREWALL_TIMEOUT).returncode == 0:
            continue
        added = runner([tool, "-w", "30", "-I", rule[0], "1", *rule[1:]], None, FIREWALL_TIMEOUT)
        if added.returncode != 0:
            raise Failed(
                f"{tool} refused the rule on {rule[0]} to {rule[2]}: {last_line(added.stderr)}"
            )
    say("only root reaches the instance metadata service, and no container does")


# -- 6. the install ---------------------------------------------------------------------


# The release's layer: where the image holds it, and where the install puts it, as
# runtime/units.py's LAYER, RELEASE_UNITS and RELEASE_CODE say, which tests/test_release_layer.py
# holds equal.
LAYER = "/usr/lib/ithildin-release"
RELEASE_UNITS = Path("/usr/local/lib/systemd/system")
RELEASE_CODE = Path("/usr/local/lib/ithildin")
# The VM layer's part of the failure handler's table, whose `[counts]` says the VM runs the
# release's layer, and the file each release unit reads the registry from.
VM_CAPS = Path("/usr/lib/ithildin/caps.toml")
UNITS_ENV = Path("/usr/lib/ithildin/units.env")
# Where the install records the digest whose layer it last installed, which a refusal's page
# names as a release that would install.
INSTALLED = Path("/var/lib/ithildin/layer-digest")
# Each version's files by their path in the layer, runtime/units.py's LAYERS. The VM's layer
# reads every version from option 2's first release on, so a new version comes by a VM apply
# before any release uses it.
LAYERS: dict[int, tuple[str, ...]] = {
    1: (
        "caps.toml",
        "ithildin_release.py",
        "layer.toml",
        "systemd/ithildin-alpha@.service",
        "systemd/ithildin-cost@.service",
        "systemd/ithildin-data@.service",
        "systemd/ithildin-execution@.service",
        "systemd/ithildin-forwarder.service",
        "systemd/ithildin-monitoring@.service",
        "systemd/ithildin-portfolio@.service",
        "systemd/ithildin-release.path",
        "systemd/ithildin-risk@.service",
        "systemd/ithildin-supervisor.service",
    ),
}
# The most bytes one file of a layer may hold, far past the largest, the release's code.
LAYER_FILE_BYTES = 1_000_000
# A name in a layer's path: no leading dot, and nothing but these characters.
_PART = re.compile(r"[A-Za-z0-9_@-][A-Za-z0-9_.@-]{0,99}")
# The states a unit of the run is in once it stopped, as host/ithildin_host.py reads them.
_STOPPED = ("inactive", "failed")


class LayerRefused(Failed):
    """The release's layer was refused whole, with why and what would install instead."""


def _layer_says(reason: str, digest: str, fix: str = "") -> LayerRefused:
    """A refusal whose one line names the reason, then the VM apply or a release to pin.

    The failure handler's page quotes the line and adds the step at the broker, since no
    container then runs to serve a cancel or the kill switch.
    """
    instead = fix
    if not instead:
        try:
            last = INSTALLED.read_text().strip()
        except OSError:
            last = ""
        if DIGEST.fullmatch(last) and last != digest:
            instead = f"Pin {last}, whose layer last installed on this VM"
        else:
            instead = "Pin a release whose image carries a layer this VM reads"
    return LayerRefused(f"release layer refused: {digest}: {reason}. {instead}")


def _host_module() -> object:
    """host/ithildin_host.py beside this file, whose checks of the failure handler's table
    the reader of a release's layer runs too, so one set of ranges holds both."""
    import importlib.util

    path = Path(__file__).with_name("ithildin_host.py")
    spec = importlib.util.spec_from_file_location("ithildin_host", path)
    if spec is None or spec.loader is None:
        raise Failed(f"{path} cannot be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def vm_counts(path: Path | None = None) -> dict[str, object] | None:
    """The VM's counts, where its layer says it runs the release's layer, or `None`.

    A VM whose caps.toml names no `[counts]` installs every host file from its VM apply,
    so its pin step installs nothing from the image. A file that cannot be read fails.
    """
    path = path or VM_CAPS
    try:
        table = tomllib.loads(path.read_text())
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise Failed(f"{path} cannot be read: {type(error).__name__}") from None
    counts = table.get("counts")
    if counts is None:
        return None
    if not isinstance(counts, dict):
        raise Failed(f"{path} holds counts that are no table")
    return counts


def copy_layer(image: str, into: Path, runner: Run = run) -> None:
    """Copy the release's layer out of `image` into the empty folder `into`, running nothing.

    The container is created and never started, as `same_release` reads the image's
    os-release. `docker cp` copies a link as a link, so the reader sees and refuses one.
    """
    made = runner(["/usr/bin/docker", "create", "--quiet", "--pull", "never", image], None, 60)
    if made.returncode != 0:
        raise Failed(f"the release image {image} could not be opened: {last_line(made.stderr)}")
    container = made.stdout.strip()
    try:
        done = runner(["/usr/bin/docker", "cp", f"{container}:{LAYER}/.", str(into)], None, 120)
    finally:
        runner(["/usr/bin/docker", "rm", container], None, 60)
    if done.returncode != 0:
        raise _layer_says(
            f"the image holds no release's layer at {LAYER}: {last_line(done.stderr)}",
            image.rsplit("@", 1)[-1],
        )


def read_layer(folder: Path, counts: Mapping[str, object], digest: str) -> dict[str, bytes]:
    """The release's layer in `folder`, by its path in the layer, or `LayerRefused`.

    It refuses the layer whole when its version is one this VM does not read, when it does
    not match its version's list (a file off the list, a listed file absent, a drop-in
    folder, a link, or a path that leaves the layer), when the release's part of the
    failure handler's table holds a value out of its range, and when the VM's counts break
    what the release allows. It reads each file with `tomllib` or as text, and runs nothing.
    """
    found: dict[str, bytes] = {}
    for top, folders, names in os.walk(folder, followlinks=False):
        here = Path(top)
        for name in [*folders, *names]:
            path = here / name
            relative = path.relative_to(folder).as_posix()
            if not all(_PART.fullmatch(part) for part in relative.split("/")):
                raise _layer_says(f"the layer names a path {relative!r} it may not", digest)
            mode = os.lstat(path).st_mode
            if stat.S_ISLNK(mode):
                raise _layer_says(f"the layer holds a link at {relative}", digest)
            if stat.S_ISDIR(mode):
                if relative != "systemd":
                    kind = "a drop-in folder" if name.endswith(".d") else "a folder off its list"
                    raise _layer_says(f"the layer holds {kind} at {relative}", digest)
                continue
            if not stat.S_ISREG(mode):
                raise _layer_says(f"the layer holds {relative}, which is no regular file", digest)
            if os.lstat(path).st_size > LAYER_FILE_BYTES:
                said = f"the layer's {relative} is larger than {LAYER_FILE_BYTES} bytes"
                raise _layer_says(said, digest)
            found[relative] = path.read_bytes()
    try:
        version = tomllib.loads(found["layer.toml"].decode()).get("version")
    except KeyError:
        raise _layer_says("the layer holds no layer.toml naming its version", digest) from None
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        raise _layer_says("the layer's layer.toml does not parse", digest) from None
    if not isinstance(version, int) or isinstance(version, bool) or version not in LAYERS:
        raise _layer_says(
            f"the layer is of version {version!r}, which this VM's layer does not read",
            digest,
            f"A VM apply of a commit whose VM layer reads it, or a release of version "
            f"{', '.join(str(v) for v in sorted(LAYERS))}, would install",
        )
    listed = set(LAYERS[version])
    off = sorted(set(found) - listed)
    absent = sorted(listed - set(found))
    if off:
        raise _layer_says(f"the layer holds {off[0]}, a file off version {version}'s list", digest)
    if absent:
        raise _layer_says(f"the layer lacks {absent[0]}, which version {version} lists", digest)
    try:
        texts = {name: body.decode() for name, body in found.items()}
        theirs = tomllib.loads(texts["caps.toml"])
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        raise _layer_says("the layer's caps.toml does not parse", digest) from None
    host = _host_module()
    problems = host.release_problems(theirs)  # type: ignore[attr-defined]
    if problems:
        raise _layer_says(f"the layer's caps.toml holds {problems[0]}", digest)
    broken = host.count_problems(counts, theirs["most"])  # type: ignore[attr-defined]
    if broken:
        raise _layer_says(
            f"this VM's counts break what the release allows: {broken[0]}",
            digest,
            "A VM apply that fixes this VM's counts, or a release that allows them, would install",
        )
    return found


def _wanted(files: Mapping[str, bytes], root: Path) -> dict[Path, tuple[bytes, int]]:
    """Where each file of a release's layer goes, with its mode."""
    placed: dict[Path, tuple[bytes, int]] = {}
    for name, body in files.items():
        if name.startswith("systemd/"):
            placed[root / RELEASE_UNITS.relative_to("/") / name.removeprefix("systemd/")] = (
                body,
                0o644,
            )
        else:
            mode = 0o755 if name.endswith(".py") else 0o644
            placed[root / RELEASE_CODE.relative_to("/") / name] = (body, mode)
    return placed


def _held(folder: Path) -> dict[Path, tuple[bytes, int]]:
    """Every file an owned folder holds, refusing, and removing nothing, where one is no file."""
    held: dict[Path, tuple[bytes, int]] = {}
    if not folder.exists():
        return held
    for entry in sorted(folder.iterdir()):
        mode = os.lstat(entry).st_mode
        if not stat.S_ISREG(mode):
            raise Failed(
                f"{entry} is no regular file, in a folder the install owns whole, so nothing "
                "was installed or removed. A person removes it"
            )
        held[entry] = (entry.read_bytes(), stat.S_IMODE(mode))
    return held


def run_active(counts: Mapping[str, object], runner: Run = run) -> list[str]:
    """Each unit of the run, of the release's layer, that is not stopped, by its name.

    A unit that is not loaded reads inactive. A read that fails names nothing known, so it
    fails, and the install changes nothing.
    """
    names = ["ithildin-supervisor.service", "ithildin-forwarder.service", "ithildin-release.path"]
    for name, value in counts.items():
        if name in ("vms", "supervisor", "forwarder") or not isinstance(value, int):
            continue
        names += [f"ithildin-{name}@{n}.service" for n in range(1, value + 1)]
    shown = runner(
        ["systemctl", "show", "--property=Id", "--property=ActiveState", *names], None, 60
    )
    if shown.returncode != 0:
        raise Failed(f"the run's units could not be read: {last_line(shown.stderr)}")
    read: dict[str, str] = {}
    for block in shown.stdout.split("\n\n"):
        fields = dict(line.partition("=")[::2] for line in block.splitlines())
        if "Id" in fields:
            read[fields["Id"]] = fields.get("ActiveState", "")
    if set(names) - set(read):
        raise Failed("systemd gave no state for some of the run's units")
    return [name for name in names if read[name] not in _STOPPED]


def put(
    listing: Mapping[Path, tuple[bytes, int]],
    owned: tuple[Path, ...] = (),
) -> bool:
    """Write each file of `listing` as root's with its mode, and remove what `owned` holds besides.

    Each layer is installed through here: the VM's at its first boot, and the release's at
    each pin step. Where every file is already in place, with its bytes and mode, and the
    owned folders hold nothing more, it writes nothing and returns false.
    """
    held: dict[Path, tuple[bytes, int]] = {}
    for folder in owned:
        held |= _held(folder)
    same = all(
        held.get(path) == entry if any(path.parent == f for f in owned) else _same(path, entry)
        for path, entry in listing.items()
    )
    if same and set(held) <= set(listing):
        return False
    for path, (body, mode) in listing.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        write_file(path, body.decode(), mode=mode)
    for path in set(held) - set(listing):
        path.unlink()
    return True


def _same(path: Path, entry: tuple[bytes, int]) -> bool:
    try:
        return (path.read_bytes(), stat.S_IMODE(os.lstat(path).st_mode)) == entry
    except OSError:
        return False


def clear_layer(root: Path = Path("/"), runner: Run = run) -> None:
    """Remove every file of a release's layer, so a refused layer leaves none installed."""
    owned = (root / RELEASE_UNITS.relative_to("/"), root / RELEASE_CODE.relative_to("/"))
    if put({}, owned):
        runner(["systemctl", "daemon-reload"], None, 120)


def install_layer(
    image: str,
    digest: str,
    counts: Mapping[str, object],
    runner: Run = run,
    root: Path = Path("/"),
    *,
    installs: bool = True,
) -> None:
    """Read the release's layer from `image` and, where `installs`, install it.

    A layer that differs from the one installed is refused, and changes nothing, while any
    unit of the run is not stopped, so no release's files change under a running container.
    A second install of the same layer changes nothing. A refused layer leaves no release's
    file installed, where no unit of the run runs. The launch hook reads without installing.
    """
    owned = (root / RELEASE_UNITS.relative_to("/"), root / RELEASE_CODE.relative_to("/"))
    try:
        with tempfile.TemporaryDirectory() as made:
            folder = Path(made) / "layer"
            folder.mkdir()
            copy_layer(image, folder, runner)
            files = read_layer(folder, counts, digest)
        if not installs:
            say(f"{digest}'s release layer would install here")
            return
        listing = _wanted(files, root)
        held: dict[Path, tuple[bytes, int]] = {}
        for folder_ in owned:
            held |= _held(folder_)
        if held != listing:
            running = run_active(counts, runner)
            if running:
                raise _layer_says(
                    f"{', '.join(running)} still runs on another layer, and no release's files "
                    "change under a running container",
                    digest,
                    "Stop the run with `systemctl start ithildin-stop.service`, then start it "
                    "with `systemctl start ithildin-start.service`",
                )
        changed = put(listing, owned)
    except LayerRefused:
        try:
            running = run_active(counts, runner) if installs else ["the launch hook's read"]
        except Failed:
            # What runs cannot be read, so nothing is removed under it.
            running = ["a unit systemd could not read"]
        if not running:
            clear_layer(root, runner)
        raise
    if changed:
        done = runner(["systemctl", "daemon-reload"], None, 120)
        if done.returncode != 0:
            raise Failed(f"systemctl daemon-reload failed: {last_line(done.stderr)}")
    try:
        write_file(root / INSTALLED.relative_to("/"), digest + "\n", mode=0o644)
    except OSError as error:
        say(f"the installed layer's digest was not recorded: {type(error).__name__}")
    say(f"{'installed' if changed else 'kept'} {digest}'s release layer")


def install(host: Path, environment: str, root: Path = Path("/"), runner: Run = run) -> None:
    """Install one environment's VM layer from `host`: units, users, directories and scripts.

    `host` holds what host/ holds: the two scripts and a folder per environment. The VM's
    start-up data calls this once it has checked each file's SHA-256, and CI's units check
    calls it on host/ci, so both install the same way, through `put`, which sets root as
    each file's owner and each mode itself. Where the environment runs the release's layer,
    the folders that layer's install owns whole must be empty first, so its removal never
    takes a file it did not write. It ends by making the users and directories, making the
    persistent journal where the image has none, because the forwarder mounts it, and
    reloading systemd.
    """
    units = host / environment
    listing: dict[Path, tuple[bytes, int]] = {}
    for path in sorted((units / "systemd").rglob("*")):
        if path.is_file():
            target = root / "etc/systemd/system" / path.relative_to(units / "systemd")
            listing[target] = (path.read_bytes(), 0o644)
    for kind in ("sysusers.d", "tmpfiles.d"):
        listing[root / "etc" / kind / "ithildin.conf"] = (
            (units / kind / "ithildin.conf").read_bytes(),
            0o644,
        )
    lib = root / "usr/lib/ithildin"
    for script in ("ithildin_host.py", "ithildin_provision.py"):
        listing[lib / script] = ((host / script).read_bytes(), 0o755)
    # machine.toml is AWS's alone, units.env a VM's that runs the release's layer, and
    # caps.toml, which the failure handler reads, every one's.
    for name in ("machine.toml", "caps.toml", "units.env"):
        if (units / name).exists():
            listing[lib / name] = ((units / name).read_bytes(), 0o644)
    if (units / "units.env").exists():
        for folder in (RELEASE_UNITS, RELEASE_CODE):
            here = root / folder.relative_to("/")
            if here.exists() and any(here.iterdir()):
                raise Failed(
                    f"{folder} holds files before the release's layer is installed, and its "
                    "install owns it whole"
                )
    put(listing)
    steps = [
        ["systemd-sysusers", str(root / "etc/sysusers.d/ithildin.conf")],
        ["systemd-tmpfiles", "--create", str(root / "etc/tmpfiles.d/ithildin.conf")],
    ]
    journal = root / "var/log/journal"
    if not journal.is_dir():
        journal.mkdir(parents=True)
        steps += [
            ["systemd-tmpfiles", "--create", "--prefix", "/var/log/journal"],
            ["systemctl", "restart", "systemd-journald"],
        ]
    steps += [["journalctl", "--flush"], ["systemctl", "daemon-reload"]]
    for step in steps:
        done = runner(step, None, 120)
        if done.returncode != 0:
            raise Failed(f"{step[0]} failed while installing: {last_line(done.stderr)}")
    say(f"installed the {environment} units, users, directories and scripts")


# -- 7. the clock -----------------------------------------------------------------------

# Amazon Time Sync at its link-local address, which adapters/time_servers.py asks too and
# tests/test_provision.py holds equal to it. It smears a leap second, so the file names no
# list of leap seconds, which would have chrony insert one the server spreads out.
TIME_SERVER = "169.254.169.123"
CHRONY_CONF = Path("/etc/chrony/chrony.conf")
# The whole file. It names no `confdir` or `sourcedir`, so chrony reads no other file of
# sources or settings, and `makestep` steps a clock more than a second off in chrony's
# first three updates rather than slewing it for minutes.
CHRONY = f"""# Written by host/ithildin_provision.py's clock step, in place of Ubuntu's file.
# Amazon Time Sync is chrony's one source. Any other file under /etc/chrony is not read.
server {TIME_SERVER} prefer iburst minpoll 4 maxpoll 4
makestep 1 3
driftfile /var/lib/chrony/chrony.drift
logdir /var/log/chrony
maxupdateskew 100.0
rtcsync
"""
# How long chrony's restart may take, and how often, how far apart and how long each read
# of its state is made before the step gives up, about two minutes in all. `iburst` has
# chrony's first update within about ten seconds of its start.
RESTART_TIMEOUT = 60
CLOCK_TRIES = 25
CLOCK_PAUSE = 5.0
CHRONYC_TIMEOUT = 10


def tracking(text: str) -> tuple[str, str]:
    """The address chrony's clock follows and its leap status, from `chronyc -n tracking`.

    An unsynchronised chrony names reference `00000000 ()` and the status `Not
    synchronised`, and a line that is missing reads as empty.
    """
    reference = re.search(r"^Reference ID\s*:\s*[0-9A-Fa-f]+ \(([^)]*)\)\s*$", text, re.M)
    leap = re.search(r"^Leap status\s*:\s*(.*?)\s*$", text, re.M)
    return (reference.group(1) if reference else "", leap.group(1) if leap else "")


def keep_time(
    runner: Run = run, pause: Callable[[float], None] = time.sleep, conf: Path | None = None
) -> None:
    """Make Amazon Time Sync chrony's one source and wait until the clock follows it."""
    path = conf or CHRONY_CONF
    try:
        held = path.read_text()
    except FileNotFoundError:
        raise Failed(f"chrony is not installed: {path} is missing") from None
    if held != CHRONY:
        write_file(path, CHRONY, mode=0o644)
        restarted = runner(["systemctl", "restart", "chrony.service"], None, RESTART_TIMEOUT)
        if restarted.returncode != 0:
            raise Failed(f"chrony did not restart: {last_line(restarted.stderr)}")
    reference, leap = "", ""
    for n in range(CLOCK_TRIES):
        read = runner(["chronyc", "-n", "tracking"], None, CHRONYC_TIMEOUT)
        reference, leap = tracking(read.stdout) if read.returncode == 0 else ("", "")
        if reference == TIME_SERVER and leap == "Normal":
            say(f"the clock follows {TIME_SERVER} alone, and chrony reports it synchronised")
            return
        if read.returncode != 0:
            leap = f"unread, {last_line(read.stderr)}"
        if n < CLOCK_TRIES - 1:
            pause(CLOCK_PAUSE)
    raise Failed(
        f"chrony is not synchronised to {TIME_SERVER} after {CLOCK_TRIES} reads: "
        f"its reference is {reference or 'none'} and its leap status {leap or 'missing'}"
    )


# -- the commands -----------------------------------------------------------------------


def main(
    argv: list[str] | None = None,
    *,
    opener: Open = open_url,
    runner: Run = run,
    pause: Callable[[float], None] = time.sleep,
    clock: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "command",
        choices=(
            "settings",
            "credentials",
            "pin",
            "firewall",
            "hook",
            "install",
            "clock",
            "abandon",
            "layer",
        ),
    )
    parser.add_argument("host", nargs="?", type=Path, help="install: the folder holding host/")
    parser.add_argument("environment", nargs="?", help="install: the environment's folder")
    parser.add_argument("--group", help="abandon: the Auto Scaling group")
    parser.add_argument("--hook", help="abandon: the group's launch hook")
    parser.add_argument("--image", help="layer: the repository the pinned digest is pulled from")
    args = parser.parse_args(argv)
    command = args.command
    try:
        if command == "install":
            if args.host is None or args.environment is None:
                raise Failed("install takes the host folder and the environment")
            install(args.host, args.environment, runner=runner)
            return 0
        if command == "firewall":
            write_firewall(runner)
            return 0
        if command == "clock":
            keep_time(runner, pause)
            return 0
        if command == "layer":
            # CI's stand-in for the pin step, which reads the pin its units check wrote.
            image = args.image or ""
            if not re.fullmatch(r"[a-z0-9.:/-]{1,200}", image):
                raise Failed("layer takes --image, the repository the pin's digest is in")
            counts = vm_counts()
            if counts is None:
                raise Failed(f"{VM_CAPS} names no counts, so this VM runs no release's layer")
            pinned = (RUN / "pin" / "pin").read_text().strip()
            if not DIGEST.fullmatch(pinned):
                raise Unread("release pin missing or unreadable: the pin file names no digest")
            install_layer(f"{image}@{pinned}", pinned, counts, runner)
            return 0
        if command == "abandon":
            group, hook = args.group or "", args.hook or ""
            if not (_NAME.fullmatch(group) and _NAME.fullmatch(hook)):
                raise Failed("abandon takes the group and the hook, each a name")
            identity, own = metadata(opener)
            aws = Aws(identity.region, own, opener=opener, clock=clock, pause=pause)
            if aws.complete_hook(group, hook, identity.instance, result="ABANDON"):
                say("abandoned the launch hook, so the group ends this VM")
            else:
                say("no launch hook waits on this instance, so nothing was abandoned")
            return 0
        machine = read_machine()
        identity, own = metadata(opener)
        aws = Aws(identity.region, own, opener=opener, clock=clock, pause=pause)
        if command == "settings":
            write_settings(
                machine, aws, components(), instance=identity.instance, counts=vm_counts()
            )
        elif command == "credentials":
            failed = write_credentials(machine, identity, aws, components())
            if failed:
                # The last line is what a page quotes, so it carries the first reason too.
                say(f"{len(failed)} processes have no fresh credential, the first {failed[0]}")
                return 1
            say("wrote each process's credential")
        elif command == "pin":
            write_pin(machine, aws, runner, counts=vm_counts())
        else:
            digest, source, _ = checked(machine, aws, runner)
            # A new VM that cannot install the release it would run never enters service.
            counts = vm_counts()
            if counts is not None:
                try:
                    install_layer(f"{IMAGE}@{digest}", digest, counts, runner, installs=False)
                except LayerRefused as refused:
                    # A new VM ends here, and this step's page says why. On a reboot no hook
                    # waits, and the pin step refuses the same layer and pages with the step
                    # at the broker, so this step pages nothing of its own.
                    if aws.complete_hook(
                        machine.group, machine.hook, identity.instance, result="ABANDON"
                    ):
                        raise Failed(f"{refused}, so the launch hook was abandoned") from None
                    say(f"no launch hook waits on this instance, and {refused}")
                    return 0
            if aws.complete_hook(machine.group, machine.hook, identity.instance):
                say(f"completed the launch hook on {digest}, from {source}")
            else:
                say(f"no launch hook waits on this instance, and {digest} is verified and pulled")
    except Failed as error:
        say(str(error.args[0]))
        return 1
    except Exception as error:  # noqa: BLE001 - any fault ends in one line, never a trace
        say(f"{command} failed: {type(error).__name__}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
