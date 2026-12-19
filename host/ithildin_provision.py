"""The VM's provisioning step: settings, credentials, pin, firewall, hook, install, clock, abandon,
layer, ship, ended.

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
   Before it installs, the layer's confinement floor, the number its `layer.toml`
   names, is compared with the bucket's `release/floor.json`. A layer below the floor is
   refused where its pin was written after the floor rose, and runs and pages where the
   pin was written before, as section 3b says.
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
10. `ship --log-group /ithildin/<environment>/host --region <region>` is the log
   shipper, which `ithildin-shipper.service` runs as its own user, never root, in the
   `systemd-journal` group. It reads the whole host journal after its own cursor, kept
   under /var/lib/ithildin/shipper so a reboot keeps it, and writes each line of a
   platform unit, and journald's own lines, to the environment's log group in
   CloudWatch Logs, under its own role's credential, which `credentials` writes as it
   writes every process's. Each line goes to a stream named by the unit journald
   recorded for it and the boot, and carries its journal cursor, so a reader tells a
   line sent twice after a restart from a second line of the same text. A run shaped like
   a credential is withheld from every line. The journal is the buffer, with the bounds
   `JOURNAL_MAX_USE` and `JOURNAL_RETENTION`, and the lag has its own, `SHIP_LAG_BOUND`.
   The shipper counts each line rotation removed before it was written, and each line
   journald suppressed, and pages each, and pages once the journal's fill or the lag
   passes `SHIP_WARN` of its bound. The lag runs from the oldest line read and not
   written, or from the newest line the journal holds and the reader has not reached,
   so a reader that stalls reads as behind. A pass that stops ends in systemd's
   watchdog's kill and a restart, which pages as any unit's failure does. Told to stop, it
   drains what the journal holds for `DRAIN_SECONDS`, up to a call's worth, before it ends.
11. `ended`, which `ithildin-ended.service` runs from boot to shutdown, keeps the list of
   the VMs this VM's group has ended, one instance id a line, in execution's own folder.
   Execution on a new VM reads it to tell that the VM which claimed a send stage has gone,
   as execution/runner.py says. It reads the group's newest scaling activities every
   `ENDED_EVERY` seconds and names a VM only where its termination reads `Successful`. The
   VM's own role reads them, so execution's role gains no grant. A read that fails leaves the
   last list standing, because an ended VM never comes back. Once none has succeeded for
   `ENDED_LIMIT` seconds it ends with 1, which pages, and systemd starts it again.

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
import signal
import stat
import subprocess
import sys
import tempfile
import threading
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
# The processes that run no container, and so read no settings file: runtime/units.py's
# HOST_USERS. The log shipper takes its group and region on its command line.
NO_SETTINGS = frozenset({"shipper"})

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
# How often the list of ended VMs is read again, and how long without one read before the
# step ends and pages. A new VM's send stage waits on an old one's claim until the list names
# that VM, and slice 1's decision has 10 minutes to its cancel cutoff. One read takes the
# group's newest `LAUNCH_RECORDS` activities, which hold 50 replacements of a VM.
ENDED_EVERY = 20.0
ENDED_LIMIT = 600.0
TERMINATED = re.compile(r"Terminating EC2 instance: (i-[0-9a-f]{8,17})")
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
    """Print one line to the journal, an alarm line as it is and any other after the prefix.

    The forwarder pages only a line that starts `ALARM `, so an alarm line carries no
    prefix. The host's `provision_said` quotes only prefixed lines in a failed unit's page,
    so it never quotes an alarm line.
    """
    print(line if line.startswith("ALARM ") else f"ithildin-provision: {line}", flush=True)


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

    def dated(self, bucket: str, key: str) -> tuple[bytes, dt.datetime] | None:
        """The object's bytes and when S3 stored them, or None where it holds no such key.

        The time is S3's own `LastModified`, which no writer sets, read from a listing of the
        key. The read then asks for that version alone by its ETag, so the bytes are the ones
        S3 dated. A key rewritten between the two reads is read again once, and fails after.
        """
        prefix = urllib.parse.quote(key, safe="-_.~")
        url = f"https://{bucket}.s3.{self.region}.amazonaws.com/?list-type=2&max-keys=1&prefix={prefix}"
        for _ in range(2):
            status, body = self.call("s3", url)
            if status != 200:
                raise Failed(f"s3 refused a listing of {key} with {status} {_code(body)}")
            try:
                tree = ElementTree.fromstring(body)
            except ElementTree.ParseError:
                raise Failed(f"s3 answered a listing of {key} with no XML") from None
            entry: dict[str, str] = {}
            for contents in tree.iter():
                if _local(contents.tag) != "Contents":
                    continue
                found = {_local(e.tag): (e.text or "") for e in contents}
                if found.get("Key") == key:
                    entry = found
                    break
            if not entry:
                return None
            try:
                stored = _instant(entry["LastModified"])
                tag = entry["ETag"]
            except (KeyError, ValueError):
                raise Failed(f"s3 listed {key} with no time or ETag") from None
            path = urllib.parse.quote(key, safe="/-_.~")
            status, held = self.call(
                "s3", f"https://{bucket}.s3.{self.region}.amazonaws.com/{path}", **{"If-Match": tag}
            )
            if status == 200:
                return held, stored
            if status == 404:
                return None
            if status != 412:
                raise Failed(f"s3 refused a read of {key} with {status} {_code(held)}")
        raise Failed(f"{key} was rewritten twice while it was read")

    def standing(self, bucket: str, key: str, at: dt.datetime) -> tuple[bytes, dt.datetime] | None:
        """The version of `key` that stood at `at`, by S3's listing of its versions, as its
        bytes and when S3 stored it, or None where none stood, or a delete marker did."""
        prefix = urllib.parse.quote(key, safe="-_.~")
        base = f"https://{bucket}.s3.{self.region}.amazonaws.com/"
        entries: list[tuple[dt.datetime, str, bool]] = []
        markers = ""
        while True:
            status, body = self.call("s3", f"{base}?prefix={prefix}&versions={markers}")
            if status != 200:
                raise Failed(
                    f"s3 refused a listing of {key}'s versions with {status} {_code(body)}"
                )
            try:
                tree = ElementTree.fromstring(body)
            except ElementTree.ParseError:
                raise Failed(f"s3 answered a listing of {key}'s versions with no XML") from None
            fields: dict[str, str] = {}
            for element in tree:
                name = _local(element.tag)
                if name in ("Version", "DeleteMarker"):
                    found = {_local(e.tag): (e.text or "") for e in element}
                    if found.get("Key") != key:
                        continue
                    try:
                        entries.append(
                            (_instant(found["LastModified"]), found["VersionId"], name == "Version")
                        )
                    except (KeyError, ValueError):
                        raise Failed(f"s3 listed a version of {key} with no time or id") from None
                else:
                    fields[name] = element.text or ""
            if fields.get("IsTruncated") != "true":
                break
            after = urllib.parse.quote(fields.get("NextKeyMarker", ""), safe="-_.~")
            version = urllib.parse.quote(fields.get("NextVersionIdMarker", ""), safe="-_.~")
            markers = f"&key-marker={after}&version-id-marker={version}"
        earlier = [e for e in entries if e[0] <= at]
        if not earlier:
            return None
        stored, version, kept = max(earlier)
        if not kept:
            return None
        path = urllib.parse.quote(key, safe="/-_.~")
        status, held = self.call(
            "s3", f"{base}{path}?versionId={urllib.parse.quote(version, safe='-_.~')}"
        )
        if status != 200:
            raise Failed(f"s3 refused a read of a version of {key} with {status} {_code(held)}")
        return held, stored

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

    def ended_vms(self, group: str) -> list[str]:
        """Each VM `group` has ended, as its newest scaling activities say, in id order.

        An activity still under way, failed or cancelled names no ended VM, and neither
        does a description of any other form.
        """
        tree = self._query(
            "autoscaling",
            "2011-01-01",
            "DescribeScalingActivities",
            AutoScalingGroupName=group,
            MaxRecords=str(LAUNCH_RECORDS),
        )
        found: set[str] = set()
        for member in tree.iter():
            if _local(member.tag) != "member":
                continue
            said = {_local(field.tag): field.text or "" for field in member}
            match = TERMINATED.fullmatch(said.get("Description", ""))
            if match and said.get("StatusCode") == "Successful":
                found.add(match.group(1))
        return sorted(found)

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
# Where execution's container sees the list of ended VMs, runtime/settings.py's ENDED.
ENDED = OWN + "/ended"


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
        if component in NO_SETTINGS:
            continue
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


# What `resolve` names the day's plan by, followed by the day, so the floor's judge dates the
# same plan the run started on rather than reading the clock a second time.
PLAN_SOURCE = "the day's plan of "


def resolve(machine: Machine, aws: Aws) -> tuple[str, str]:
    """The digest the run starts on, and what named it: the day's plan, else the pin."""
    day = session_date(aws.clock())
    plan = f"runs/{machine.deployment}/{day}/plan.json"
    try:
        held = aws.get_object(machine.bucket, plan)
    except Failed as error:
        raise Unread(
            f"release pin missing or unreadable: the day's plan: {error.args[0]}"
        ) from None
    if held is not None:
        return _digest_in(held, plan, "release"), PLAN_SOURCE + day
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
    one, and only then write the pin file, which the supervisor and the forwarder read.

    Where the VM runs the release's layer, the layer is also judged against the confinement
    floor before it installs. A digest below the floor whose pin was written before the
    floor rose runs, and the session pages, once per pin and floor and again each
    `BELOW_FLOOR_REPEAT`.
    """
    root = root or RUN
    digest, source, record = checked(machine, aws, runner)
    below: tuple[Floor, int] | None = None
    if counts is not None:
        judge = FloorJudge(machine, aws, digest, source)
        install_layer(f"{IMAGE}@{digest}", digest, counts, runner, judge=judge)
        below = judge.below
    write_file(root / "pin" / "pin", digest + "\n", mode=0o444)
    say(f"the run starts on {digest}, from {source}, with a {record} record and its attestation")
    if below is not None:
        page_below_floor(digest, below[0], number=below[1])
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
    judge: Callable[[Mapping[str, bytes]], None] | None = None,
) -> None:
    """Read the release's layer from `image` and, where `installs`, install it.

    Where a `judge` is given, it reads the layer's files before anything installs, and a
    `LayerRefused` it raises refuses the layer whole, as any other refusal does. The pin step
    and the launch hook judge the confinement floor this way.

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
        if judge is not None:
            judge(files)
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


# -- 3b. the confinement floor ------------------------------------------------------------
#
# docs/architecture/07-deployment.md's fifth rule of "What shipping the host's files in the
# image must hold" says what the floor is for. Each fix to a container's confinement raises a
# number, `CONFINEMENT_FLOOR` in runtime/floor.py, in its own pull request, and the floor is the
# merge commit of that fix. With linear history, a commit contains that merge exactly when the
# number it holds is at or above the floor's, so every check here compares numbers.
#
# 1. The floor itself is `FLOOR_KEY` in the environment's bucket, which infra.yml's apply job
#    writes on a merge to `main` with the apply role, and which the bucket refuses every pin
#    writer. S3's own `LastModified` on it says when the floor rose.
# 2. A digest's number comes from its own release's layer, `floor` in its `layer.toml`, which
#    the attested build wrote from that commit's runtime/floor.py. A layer that names none was
#    built from option 2's first release, `FIRST_FLOOR`, or later and before the number existed,
#    so it holds floor 1. A pin back to an old image reads that image's own number, never its
#    floor, so a pin back cannot lower the floor.
# 3. When a pin was written is S3's `LastModified` on it, which no writer sets. A pin written
#    up to `FLOOR_GRACE` after the floor rose counts as written before it, because a writer
#    that checked the floor just before the rise can store its pin just after it, and S3 makes
#    no write conditional on another key. Every writer bounds the time from its read of the
#    floor to the end of its pin write by `FLOOR_WRITE_BOUND`, half of the grace, so a write
#    that passed its check is never judged as written since the floor rose.
#
# The pin writers, scripts/deploy_shadow.py, scripts/promote_paper.py and, for the routes by
# hand, scripts/confinement_floor.py, load this file and call `floor_verdict` and
# `floor_words`, so each judges and words a refusal as the pin step does, and
# tests/test_floor.py runs the same cases through all of them.

FLOOR_KEY = "release/floor.json"
# The merge commit of option 2's first release, the floor before the first confinement fix.
FIRST_FLOOR = "25dc1185354f571bde91f707e6f6561f68fdcda2"
# Where the number lives, which a writer reads at a commit with `git show`.
FLOOR_SOURCE = "src/ithildinruntime/runtime/floor.py"
_FLOOR_LINE = re.compile(r"^CONFINEMENT_FLOOR = ([1-9][0-9]{0,5})$", re.MULTILINE)
FLOOR_FORMAT = 1
FLOOR_GRACE = dt.timedelta(seconds=60)
FLOOR_WRITE_BOUND = dt.timedelta(seconds=30)
# How long the page of a session below the floor is held after it pages for the same pin and
# floor. The host's monotonic clock and /run both restart with a boot, so a new VM or a reboot
# pages once more.
BELOW_FLOOR_REPEAT = 7 * 24 * 3600.0
BELOW_FLOOR_RECORD = RUN / "host" / "alarms" / "floor.json"
# The runbook's section a refusal and the page name for the stops and the way forward.
FLOOR_STEPS = "docs/what-a-person-runs.md, Stop a release the floor keeps from a pin back"

Verdict = Literal["at or above", "below, written before it rose", "below"]


@dataclass(frozen=True)
class Floor:
    """The floor's number, the merge commit that raised it, and when S3 stored it."""

    number: int
    commit: str
    raised: dt.datetime


def floor_in(text: str) -> int:
    """The one `CONFINEMENT_FLOOR` line of runtime/floor.py's text, or ValueError."""
    found = _FLOOR_LINE.findall(text)
    if len(found) != 1:
        raise ValueError("runtime/floor.py names no one CONFINEMENT_FLOOR")
    return int(found[0])


def floor_record(body: bytes, raised: dt.datetime) -> Floor:
    """The floor `FLOOR_KEY` holds, with the time S3 stored it, or ValueError."""
    try:
        held = json.loads(body)
    except ValueError:
        raise ValueError(f"{FLOOR_KEY} is not JSON") from None
    if not isinstance(held, dict) or held.get("format") != FLOOR_FORMAT:
        raise ValueError(f"{FLOOR_KEY} is of no format this reads")
    number, commit = held.get("floor"), held.get("commit")
    if not isinstance(number, int) or isinstance(number, bool) or number < 1:
        raise ValueError(f"{FLOOR_KEY} names no floor number")
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise ValueError(f"{FLOOR_KEY} names no merge commit")
    return Floor(number, commit, raised)


def layer_floor(files: Mapping[str, bytes]) -> int:
    """The floor number a release's layer was built at, 1 where its `layer.toml` names none."""
    try:
        value = tomllib.loads(files["layer.toml"].decode()).get("floor", 1)
    except (KeyError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        raise ValueError("the layer's layer.toml cannot be read") from None
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ValueError("the layer's layer.toml names a floor that is no whole number from 1")
    return value


def floor_verdict(number: int, floor: Floor, written: dt.datetime | None) -> Verdict:
    """How the floor judges a digest built at `number`, in a pin S3 stored at `written`.

    A writer passes `written=None`, for a pin it is about to write, which the floor binds.
    """
    if number >= floor.number:
        return "at or above"
    if written is not None and written < floor.raised + FLOOR_GRACE:
        return "below, written before it rose"
    return "below"


def floor_words(digest: str, number: int, floor: Floor) -> str:
    """What a refusal and the page of a session below the floor say, the same from every writer."""
    return (
        f"{digest} was built at confinement floor {number}, below the floor of {floor.number}, "
        f"the merge {floor.commit}, which rose at {floor.raised.isoformat()}. "
        f"A release built from {floor.commit} or later passes, where this environment has run "
        "one. Where it has run none, a revert merged to main or a later release is the way "
        "forward, and paper takes it at its next promotion once shadow runs it. To stop a bad "
        "release meanwhile, switch its strategies off, which never holds paper's promotion as a "
        f"pulled kill switch does, as {FLOOR_STEPS} says"
    )


def read_floor(bucket: str, aws: Aws) -> Floor:
    """The environment's floor, or `Failed` where it is missing or cannot be read."""
    held = aws.dated(bucket, FLOOR_KEY)
    if held is None:
        raise Failed(f"the bucket holds no {FLOOR_KEY}, which never reads as no floor")
    try:
        return floor_record(*held)
    except ValueError as error:
        raise Failed(str(error.args[0])) from None


class FloorJudge:
    """The pin step's and the launch hook's floor check, which a layer's install calls.

    It refuses the layer whole where the floor, or when the pin was written, cannot be read,
    and where the pin names a digest below the floor and was written since the floor rose.
    A release the day's plan names was taken from the pin at the session's start, so it is
    judged by when that pin was written. Where the pin still names it, that is the pin S3
    holds. Where the pin names another digest since, or is gone, it is the version of the pin
    that stood when S3 stored the plan, read from the bucket's versions, and a plan whose
    standing pin named another digest is refused below the floor, since a role inside a
    container may write a plan. So is a plan stored before its own day began on the exchange's
    clock, since no session's start wrote it. The price is that a deploy which moves the pin
    between a session's pin step and its plan's store refuses a replacement VM below the floor
    later that session, which halts the session.
    """

    def __init__(self, machine: Machine, aws: Aws, digest: str, source: str) -> None:
        self.machine, self.aws, self.digest, self.source = machine, aws, digest, source
        # The day of the plan `resolve` read, or None where the pin named the release.
        self.day = source.removeprefix(PLAN_SOURCE) if source.startswith(PLAN_SOURCE) else None
        # The floor and the digest's number, where it runs below a floor that rose after its pin.
        self.below: tuple[Floor, int] | None = None

    def written(self) -> dt.datetime | None:
        """When S3 stored the pin this release came from, or None where only the plan says."""
        held = self.aws.dated(self.machine.bucket, "release/pin.json")
        if held is None:
            if self.day is not None:
                return None
            raise Failed("the bucket holds no pin, so when it was written cannot be read")
        body, stored = held
        if _digest_in(body, "release/pin.json", "digest") == self.digest:
            return stored
        if self.day is not None:
            return None
        raise Failed("the pin moved while the pin step read it, so the next start reads it again")

    def standing(self, stored: dt.datetime) -> dt.datetime | None:
        """When S3 stored the pin that stood when it stored the day's plan, where that pin
        names this release, or None where it named another or none stood."""
        held = self.aws.standing(self.machine.bucket, "release/pin.json", stored)
        if held is None or _digest_in(held[0], "release/pin.json", "digest") != self.digest:
            return None
        return held[1]

    def planned(self) -> tuple[dt.datetime, dt.datetime]:
        """When S3 stored the plan `resolve` read, and when its own day began on the exchange's
        clock."""
        assert self.day is not None
        key = f"runs/{self.machine.deployment}/{self.day}/plan.json"
        held = self.aws.dated(self.machine.bucket, key)
        if held is None:
            raise Failed("the day's plan is gone, so when it was written cannot be read")
        start = dt.datetime.combine(dt.date.fromisoformat(self.day), dt.time(), tzinfo=ZONE)
        return held[1], start

    def __call__(self, files: Mapping[str, bytes]) -> None:
        digest = self.digest
        try:
            number = layer_floor(files)
            floor = read_floor(self.machine.bucket, self.aws)
            written = self.written()
        except (Failed, ValueError) as error:
            raise _layer_says(
                f"the confinement floor cannot be judged: {error.args[0]}",
                digest,
                "A VM apply, or a pin rewritten once the floor reads, would install",
            ) from None
        verdict = floor_verdict(number, floor, written)
        if self.day is not None and written is None and verdict == "below":
            try:
                stored, start = self.planned()
                pinned = self.standing(stored) if stored >= start else None
            except (Failed, ValueError) as error:
                raise _layer_says(
                    f"the confinement floor cannot be judged: {error.args[0]}",
                    digest,
                    "A VM apply, or a pin rewritten once the plan reads, would install",
                ) from None
            if stored < start:
                raise _layer_says(
                    "the day's plan was stored before its own day began, and names a digest "
                    "below the confinement floor",
                    digest,
                    floor_words(digest, number, floor),
                )
            if pinned is None:
                raise _layer_says(
                    "the pin that stood when the day's plan was stored names another release, or "
                    "none stood, and the plan names a digest below the confinement floor",
                    digest,
                    floor_words(digest, number, floor),
                )
            verdict = floor_verdict(number, floor, pinned)
        if verdict == "below":
            raise _layer_says(
                "its pin was written after the confinement floor rose, and names a digest below it",
                digest,
                floor_words(digest, number, floor),
            )
        if verdict == "below, written before it rose":
            self.below = (floor, number)


def page_below_floor(
    digest: str,
    floor: Floor,
    *,
    number: int,
    record: Path = BELOW_FLOOR_RECORD,
    clock: Callable[[], float] = time.monotonic,
    send: Callable[[str, str, str], int] | None = None,
    pause: Callable[[float], None] = time.sleep,
) -> bool:
    """Page that this session starts below the floor, once per pin and floor and again each
    `BELOW_FLOOR_REPEAT`, through the host's push topic, as the failure handler pages.

    The session runs whether or not the page goes, because a page that fails never stops a
    session that serves cancels and the kill switch. It says why in the journal instead.
    """
    try:
        held = json.loads(record.read_text())
    except (OSError, ValueError):
        held = None
    now = clock()
    if (
        isinstance(held, dict)
        and held.get("pin") == digest
        and held.get("floor") == floor.number
        and isinstance(held.get("at"), (int, float))
        and now - held["at"] < BELOW_FLOOR_REPEAT
    ):
        say(f"held the page of a session below floor {floor.number} on {digest}")
        return True
    host = _host_module()
    try:
        environment, address = host.host_settings()  # type: ignore[attr-defined]
    except (OSError, ValueError, tomllib.TOMLDecodeError) as error:
        say(f"no page of a session below the floor: the host's settings: {type(error).__name__}")
        return False
    title = f"{environment}: a session starts below the confinement floor"
    body = (
        f"{floor_words(digest, number, floor)}. The session runs, "
        "because its pin was written before the floor rose. Runbook: docs/halts-and-drills.md, "
        "Alarms on deployment and release"
    )
    sender = send or host.post  # type: ignore[attr-defined]
    if not host._push("ithildin-pin.service", address, title, body, sender, pause):  # type: ignore[attr-defined]
        return False
    try:
        record.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        record.write_text(json.dumps({"pin": digest, "floor": floor.number, "at": now}))
    except OSError as error:
        say(f"no record of the page of a session below the floor: {type(error).__name__}")
    return True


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
    # journald's bounds, AWS's alone, since the journal is the log shipper's buffer there.
    journald = units / "journald.conf.d" / "ithildin.conf"
    if journald.exists():
        listing[root / "etc/systemd/journald.conf.d/ithildin.conf"] = (journald.read_bytes(), 0o644)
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
    made = not journal.is_dir()
    if made:
        journal.mkdir(parents=True)
        steps += [["systemd-tmpfiles", "--create", "--prefix", "/var/log/journal"]]
    if made or journald.exists():
        # journald reads its settings only as it starts.
        steps += [["systemctl", "restart", "systemd-journald"]]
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


# -- 10. ship ---------------------------------------------------------------------------

# The host's journal is the buffer between each unit and the log store, and these are its
# bounds, which runtime/units.py writes into journald's settings and tests/test_shipper.py
# holds equal. It keeps seven days, past `SETTLED_AFTER` in monitoring/ping.py, the six days
# of refused pages a person reads before a VM is replaced. The lag has a bound of its own, one
# day, so a store that stops taking lines pages within a day, not within a week. Past
# `SHIP_WARN` of the size or of the lag's bound, the shipper pages.
JOURNAL_MAX_USE = 2 * 1024**3
JOURNAL_RETENTION = dt.timedelta(days=7)
SHIP_LAG_BOUND = dt.timedelta(days=1)
SHIP_WARN = 0.75
# The lines a second the host's journal takes, every entry counted, over one report's minute,
# at which planning a shipper of another shape starts, under docs/design.md's rule on log
# lines. It is read from the journal's sequence numbers, so a catch-up after an outage does
# not reach it.
SHIP_PLAN_RATE = 1_000.0
# The first command a page of the shipper's names: its own lines, which say why it is behind.
SHIP_FIRST = "journalctl -u ithildin-shipper.service"
JOURNAL_FOLDER = Path("/var/log/journal")
# The shipper's cursor outlives a reboot, so lines a reboot cut off are still shipped.
SHIP_STATE = Path("/var/lib/ithildin/shipper")
SHIP_CREDENTIAL = RUN / "own" / "shipper" / "credentials"
# The units whose lines are shipped: the platform's own, by the unit journald records for
# each line, and journald's own lines, which say what it suppressed.
SHIPPED_UNIT = re.compile(r"ithildin-[A-Za-z0-9_.@:-]+\.(?:service|timer|path|target)")
JOURNALD_UNIT = "systemd-journald.service"
SUPPRESSED = re.compile(r"Suppressed (\d+) messages from (\S+)")
# What one PutLogEvents call takes: 10,000 events and 1,048,576 bytes, each event counted
# as its message's bytes and 26 more, and an event of at most 262,144 bytes, kept short of.
BATCH_EVENTS = 10_000
BATCH_BYTES = 1_000_000
EVENT_BYTES = 200_000
# How long the shipper gathers lines before it writes them, and how often it reports.
SHIP_EVERY = 5.0
REPORT_EVERY = 60.0
# The longest one pass spends writing before it keeps what is left for the next pass, so a
# store that answers slowly cannot hold a pass past systemd's watchdog.
FLUSH_BUDGET = 30.0
# How long a shipper told to stop keeps reading what the journal holds, up to a call's worth,
# before it writes them once. A clean shutdown loses the lines past that.
DRAIN_SECONDS = 20.0
# The lines read and not yet written, past which the reader waits, so a store that does not
# answer leaves the rest in the journal rather than in memory.
SHIP_QUEUE = BATCH_EVENTS
# A run of 16 or more characters from base64's and base64url's alphabets, with the `-` and
# `%` of a key written in groups or a percent-escaped secret and the `\` of JSON's escaped
# slash, that holds a capital and a digit once the platform's own UTC times are set aside, or
# that holds a part of 40 or more between `=` signs with both cases: the shape of an AWS key
# id, an AWS secret key, which one time in about 780 holds no digit, a session token and a
# broker's key or secret.
# A token's dotted parts are each such a run. A hex digest as Python and AWS write one, a
# boot id, a unit's name, a word, a dotted name such as `urllib3.exceptions.MaxRetryError`,
# and a decision time, an order id or a store key the platform writes pass. A shorter
# credential with no capital or no digit passes too, which is the price of withholding by
# shape.
SECRET_SHAPED = re.compile(r"[A-Za-z0-9+/=_%\\-]{16,}")
SECRET_LONG = 40
# The compact UTC times core/keys.py writes, to the second or the microsecond, or to the hour.
PLATFORM_TIME = re.compile(r"\d{8}T\d{2}(?:\d{4}(?:\d{6})?)?Z")
WITHHELD = "[withheld: shaped like a credential]"
# Each alarm line the shipper writes, in runtime/alarms.py's form, which the forwarder pages.
# tests/test_shipper.py holds each equal to that module's kind.
ALARM_FORMAT = 1
SHIP_SECTION = "Alarms on operations"
SHIP_ROWS = {
    "shipper.behind": "The log buffer's fill or the shipping lag passes 75% of its bound",
    "shipper.suppressed": "The host's journal suppressed lines of a runtime unit",
    "shipper.load": (
        "The host's journal takes log lines at the rate where planning another log shipper starts"
    ),
}


class ShipEnded(Failed):
    """The journal reader stopped, or gave an entry that is not one."""


@dataclass(frozen=True)
class JournalLine:
    """One entry of the host's journal, as much of it as the shipper reads."""

    cursor: str
    unit: str | None
    message: str
    at: dt.datetime
    boot: str
    priority: str


def journal_line(record: object) -> JournalLine:
    """An entry from one object of `journalctl --output=json`, or `ShipEnded`."""
    if not isinstance(record, dict) or not isinstance(record.get("__CURSOR"), str):
        raise ShipEnded("the journal gave an entry with no cursor")
    message = record.get("MESSAGE")
    if isinstance(message, list):
        # journalctl gives a message that is not UTF-8 as its bytes.
        try:
            message = bytes(message).decode(errors="replace")
        except (TypeError, ValueError):
            message = None
    try:
        at = dt.datetime.fromtimestamp(int(record["__REALTIME_TIMESTAMP"]) / 1_000_000, dt.UTC)
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        raise ShipEnded("the journal gave an entry with no time") from None
    unit = record.get("_SYSTEMD_UNIT")
    boot = record.get("_BOOT_ID")
    priority = record.get("PRIORITY")
    return JournalLine(
        record["__CURSOR"],
        unit if isinstance(unit, str) else None,
        message if isinstance(message, str) else "",
        at,
        boot if isinstance(boot, str) and re.fullmatch(r"[0-9a-f]{32}", boot) else "unknown",
        priority if isinstance(priority, str) else "",
    )


def seqnum(cursor: str) -> tuple[str, int] | None:
    """The journal's sequence: its id and this entry's number in it, from a cursor."""
    fields = dict(part.split("=", 1) for part in cursor.split(";") if "=" in part)
    try:
        return fields["s"], int(fields["i"], 16)
    except (KeyError, ValueError):
        return None


def rotated_past(previous: str | None, cursor: str) -> int | None:
    """How many entries journald removed between two the shipper read one after the other.

    The shipper reads every entry, of every unit, so two it reads in a row are numbered one
    apart in the journal's sequence unless rotation removed what lay between. `None` where
    the two are of different sequences, whose gap cannot be counted.
    """
    if previous is None:
        return 0
    before, after = seqnum(previous), seqnum(cursor)
    if before is None or after is None or before[0] != after[0]:
        return None
    return max(after[1] - before[1] - 1, 0)


def _secret_shaped(word: str) -> bool:
    rest = PLATFORM_TIME.sub("", word)
    upper = any(c.isupper() for c in rest)
    if upper and any(c.isdigit() for c in rest):
        return True
    # Each part between `=` signs is judged alone, so a store key's `name=value` parts under
    # 40 characters pass and a key written as `NAME=value` is still withheld.
    return any(
        len(part) >= SECRET_LONG
        and any(c.isupper() for c in part)
        and any(c.islower() for c in part)
        for part in rest.split("=")
    )


def withhold_secrets(text: str) -> str:
    """`text` with each run shaped like a credential replaced by `WITHHELD`."""
    return SECRET_SHAPED.sub(
        lambda found: WITHHELD if _secret_shaped(found.group()) else found.group(), text
    )


def stream_of(line: JournalLine) -> str:
    """The stream a line is filed under: the unit journald recorded for it, then its boot.

    No process names its own unit, and a VM's boot keeps two VMs, and two boots of one VM,
    apart. CloudWatch Logs refuses a `:` or a `*` in a stream's name.
    """
    unit = (line.unit or "none").replace(":", "_").replace("*", "_")
    return f"{unit}/{line.boot}"


def ship_event(line: JournalLine) -> dict[str, object]:
    """One line as CloudWatch Logs takes it, with its cursor, so a reader tells a repeat."""
    message = withhold_secrets(line.message)
    if len(message.encode()) > EVENT_BYTES:
        message = message.encode()[:EVENT_BYTES].decode(errors="ignore") + " [cut short]"
    body = {
        "cursor": line.cursor,
        "unit": line.unit,
        "priority": line.priority,
        "message": message,
    }
    return {
        "timestamp": int(line.at.timestamp() * 1000),
        "message": json.dumps(body, ensure_ascii=False, sort_keys=True),
    }


def shipped(line: JournalLine) -> bool:
    """Whether a line goes to the store: a platform unit's, or journald's own."""
    return line.unit == JOURNALD_UNIT or bool(line.unit and SHIPPED_UNIT.fullmatch(line.unit))


def alarm_line(cause: str, reason: str) -> str:
    """The journal line of one of the shipper's alarms, as runtime/alarms.py's kind writes it."""
    kind = cause.split(":", 1)[0]
    body = {
        "format": ALARM_FORMAT,
        "cause": cause,
        "reason": " ".join(reason.split()),
        "section": SHIP_SECTION,
        "row": SHIP_ROWS[kind],
        "first": SHIP_FIRST,
        "clears": "nobody needed",
    }
    return f"ALARM shipper {json.dumps(body, ensure_ascii=False)}"


def read_credential(path: Path, now: dt.datetime) -> Credential:
    """The `[default]` credential `credentials` wrote for the shipper, or `Failed`."""
    import configparser

    parser = configparser.ConfigParser(interpolation=None)
    try:
        parser.read_string(path.read_text())
        found = parser["default"]
        return Credential(
            found["aws_access_key_id"],
            found["aws_secret_access_key"],
            found["aws_session_token"],
            now + SESSION,
        )
    except (OSError, UnicodeDecodeError, configparser.Error, KeyError):
        raise Failed(f"the shipper's credential file {path} cannot be read") from None


def journal_usage(folder: Path = JOURNAL_FOLDER) -> int:
    """The bytes the journal's files take, which journald holds under `JOURNAL_MAX_USE`.

    A folder that is missing or cannot be read, or that holds no journal file, raises
    `OSError`, so the report reads the fill as full and never as empty. A file rotation
    removed between the listing and its size is skipped, since journald freed it.
    """

    def unread(error: OSError) -> None:
        raise error

    used = 0
    found = False
    for here, _, names in os.walk(folder, onerror=unread):
        for name in names:
            if name.endswith((".journal", ".journal~")):
                try:
                    used += os.stat(os.path.join(here, name)).st_size
                except FileNotFoundError:
                    continue
                found = True
    if not found:
        raise FileNotFoundError(f"no journal file under {folder}")
    return used


def journal_newest(command: tuple[str, ...] = ("journalctl",)) -> JournalLine | None:
    """The newest entry the host's journal holds, `None` where it holds none, or `OSError`."""
    try:
        done = subprocess.run(
            [*command, "--output=json", "--lines=1", "--no-pager", "--quiet"],
            capture_output=True,
            timeout=TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise OSError("journalctl did not answer for the newest entry") from None
    if done.returncode != 0:
        raise OSError(f"journalctl ended with exit code {done.returncode}")
    text = done.stdout.strip()
    if not text:
        return None
    try:
        return journal_line(json.loads(text.splitlines()[-1]))
    except (ValueError, ShipEnded):
        raise OSError("journalctl gave a newest entry that cannot be read") from None


class Logs:
    """CloudWatch Logs' two calls the shipper makes, under its own role's credential."""

    def __init__(self, aws: Aws, group: str) -> None:
        self.aws = aws
        self.group = group
        self.made: set[str] = set()

    def _call(self, action: str, body: Mapping[str, object]) -> tuple[int, bytes]:
        return self.aws.call(
            "logs",
            f"https://logs.{self.aws.region}.amazonaws.com/",
            method="POST",
            body=json.dumps(body).encode(),
            **{
                "Content-Type": "application/x-amz-json-1.1",
                "X-Amz-Target": f"Logs_20140328.{action}",
            },
        )

    def make_stream(self, stream: str) -> None:
        status, body = self._call(
            "CreateLogStream", {"logGroupName": self.group, "logStreamName": stream}
        )
        if status != 200 and _code(body) != "ResourceAlreadyExistsException":
            raise Failed(f"logs refused CreateLogStream with {status} {_code(body)}")
        self.made.add(stream)

    def put(self, stream: str, events: list[dict[str, object]]) -> int:
        """Write one stream's events, making the stream where it is new, and return how
        many the store refused as too old or too new."""
        if stream not in self.made:
            self.make_stream(stream)
        body = {"logGroupName": self.group, "logStreamName": stream, "logEvents": events}
        status, answer = self._call("PutLogEvents", body)
        if status == 400 and _code(answer) == "ResourceNotFoundException":
            self.made.discard(stream)
            self.make_stream(stream)
            status, answer = self._call("PutLogEvents", body)
        if status != 200:
            raise Failed(f"logs refused PutLogEvents with {status} {_code(answer)}")
        return refused_events(answer, len(events))


def refused_events(answer: bytes, count: int) -> int:
    """How many of `count` events PutLogEvents' answer says it refused."""
    try:
        info = json.loads(answer or b"{}").get("rejectedLogEventsInfo") or {}
    except (ValueError, AttributeError):
        return 0
    refused: set[int] = set()
    new = info.get("tooNewLogEventStartIndex")
    if isinstance(new, int):
        refused |= set(range(new, count))
    for key in ("tooOldLogEventEndIndex", "expiredLogEventEndIndex"):
        end = info.get(key)
        if isinstance(end, int):
            refused |= set(range(0, min(end + 1, count)))
    return len(refused)


def _size(event: Mapping[str, object]) -> int:
    return len(str(event["message"]).encode()) + 26


def held_streams(lines: list[JournalLine]) -> dict[str, list[JournalLine]]:
    """Each stream's lines in the order of their time, which PutLogEvents asks for."""
    streams: dict[str, list[JournalLine]] = {}
    for line in lines:
        streams.setdefault(stream_of(line), []).append(line)
    for held in streams.values():
        held.sort(key=lambda line: line.at)
    return streams


def parts(held: list[JournalLine]) -> list[list[JournalLine]]:
    """`held` cut into PutLogEvents calls, each within `BATCH_EVENTS` and `BATCH_BYTES`."""
    cut: list[list[JournalLine]] = [[]]
    size = 0
    for line in held:
        grows = _size(ship_event(line))
        if cut[-1] and (size + grows > BATCH_BYTES or len(cut[-1]) >= BATCH_EVENTS):
            cut.append([])
            size = 0
        cut[-1].append(line)
        size += grows
    return cut if cut[-1] else []


@dataclass
class ShipCounts:
    """What the shipper counted since it started, which its report gives."""

    shipped: int = 0
    rotated: int = 0
    unmeasured: int = 0
    suppressed: int = 0
    refused: int = 0


def sd_notify(state: bytes, environ: Mapping[str, str] = os.environ) -> None:
    """Tell systemd `state` through `$NOTIFY_SOCKET`, where the unit gave one."""
    import socket

    where = environ.get("NOTIFY_SOCKET", "")
    if not where:
        return
    if where.startswith("@"):
        where = "\0" + where[1:]
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.connect(where)
        sock.sendall(state)


class Shipper:
    """Reads the host's journal after its own cursor and writes the platform's lines to the
    environment's log group, at least once each.

    One pass of `step` takes what the reader has read, up to a batch, writes it, saves the
    cursor once nothing read is unwritten, reports, and tells systemd's watchdog it is
    alive. So a shipper whose pass stops ends in the watchdog's kill and a restart, which
    pages, and a store that refuses keeps the lines unwritten, the cursor where it was, and the
    lag growing until it pages, with the store's last refusal in the alarm's reason in the
    shipper's own journal, which the page leaves out.
    """

    def __init__(
        self,
        *,
        write: Callable[[str, list[dict[str, object]]], int],
        state: Path = SHIP_STATE,
        usage: Callable[[], int] = journal_usage,
        newest: Callable[[], JournalLine | None] = journal_newest,
        clock: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
        tell: Callable[[str], None] = say,
        notify: Callable[[bytes], None] = sd_notify,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._write = write
        self._cursor_file = state / "cursor"
        self._usage = usage
        self._newest = newest
        self._clock = clock
        self._tell = tell
        self._notify = notify
        self._monotonic = monotonic
        self.counts = ShipCounts()
        self.pending: list[JournalLine] = []
        self._last_read: str | None = self.cursor()
        self._last_at: dt.datetime | None = None
        self._saved = self._last_read
        self._started = clock()
        self._reported: float | None = None
        self._shipped_then = 0
        self._ticked = monotonic()
        self._written_then: tuple[str, int] | None = None
        self.refusal: str | None = None

    def cursor(self) -> str | None:
        try:
            text = self._cursor_file.read_text().strip()
        except FileNotFoundError:
            return None
        return text or None

    def _save(self, cursor: str) -> None:
        part = self._cursor_file.with_name(".cursor.part")
        part.unlink(missing_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        with open(part, "w", opener=lambda p, _: os.open(p, flags, 0o600)) as file:
            file.write(cursor)
        os.replace(part, self._cursor_file)
        self._saved = cursor

    def take(self, line: JournalLine) -> None:
        """Count what a line says of drops, and hold it for the store where it is shipped."""
        gap = rotated_past(self._last_read, line.cursor)
        if gap is None:
            self.counts.unmeasured += 1
            self._tell(
                alarm_line(
                    "shipper.behind:unmeasured",
                    "the journal's sequence changed between two lines the shipper read, as "
                    "it does when journald's files were removed or replaced, so how many "
                    "lines the log store lacks cannot be counted. Read the host's journal "
                    f"before {line.at:%Y-%m-%dT%H:%M:%S}Z",
                )
            )
        elif gap:
            self.counts.rotated += gap
            self._tell(
                alarm_line(
                    "shipper.behind:rotated",
                    f"journald's rotation removed {gap} lines before the shipper wrote them "
                    "to the log store, so the store lacks them. Read the host's journal "
                    f"before {line.at:%Y-%m-%dT%H:%M:%S}Z",
                )
            )
        self._last_read = line.cursor
        self._last_at = line.at
        if line.unit == JOURNALD_UNIT:
            found = SUPPRESSED.fullmatch(line.message.strip())
            if found and SHIPPED_UNIT.fullmatch(found.group(2)):
                count, unit = int(found.group(1)), found.group(2)
                self.counts.suppressed += count
                self._tell(
                    alarm_line(
                        f"shipper.suppressed:{unit}",
                        f"journald's limit on lines a unit writes dropped {count} lines of "
                        f"{unit} at {line.at:%Y-%m-%dT%H:%M:%S}Z. Neither the host's journal "
                        "nor the log store holds them, and an alarm line among them never "
                        "paged",
                    )
                )
        if shipped(line):
            self.pending.append(line)

    def room(self) -> bool:
        """Whether another line fits the next batch."""
        return len(self.pending) < BATCH_EVENTS

    def flush(self) -> bool:
        """Write what is held, stream by stream, and save the cursor once all is written.

        Stops at the first stream the store refuses, keeping it and every later one, so
        one pass never waits on more than one refusal, and once `FLUSH_BUDGET` has passed,
        keeping what is left for the next pass. True where all was written.
        """
        began = self._monotonic()
        for stream, held in held_streams(self.pending).items():
            for part in parts(held):
                if self._monotonic() - began >= FLUSH_BUDGET:
                    return False
                try:
                    self.counts.refused += self._write(stream, [ship_event(x) for x in part])
                except Failed as error:
                    self.refusal = error.args[0]
                    self._tell(f"no line written to the log store: {self.refusal}")
                    return False
                self.refusal = None
                self.counts.shipped += len(part)
                written = {id(line) for line in part}
                self.pending = [line for line in self.pending if id(line) not in written]
        if self._last_read is not None and self._last_read != self._saved:
            self._save(self._last_read)
        return True

    def lag(self, now: dt.datetime) -> dt.timedelta:
        """How long the oldest line read and not yet written has waited."""
        if not self.pending:
            return dt.timedelta(0)
        return max(now - min(line.at for line in self.pending), dt.timedelta(0))

    def unread(self, now: dt.datetime) -> dt.timedelta:
        """How far the reader is behind the newest line the journal holds, or `OSError`.

        Nothing read yet counts from the shipper's start, so a reader that never reads
        reads as behind too.
        """
        return self._unread(now, self._newest())

    def _unread(self, now: dt.datetime, newest: JournalLine | None) -> dt.timedelta:
        if newest is None or newest.cursor == self._last_read:
            return dt.timedelta(0)
        if self._last_read is not None:
            before, after = seqnum(self._last_read), seqnum(newest.cursor)
            if before and after and before[0] == after[0] and after[1] <= before[1]:
                return dt.timedelta(0)
        since = self._last_at if self._last_at is not None else self._started
        return max(newest.at - since, dt.timedelta(0))

    def report(self) -> None:
        """Say the fill, the lag, the rates and the counts, and page past `SHIP_WARN` and at
        `SHIP_PLAN_RATE`.

        The fill is read from the journal's files and the reader's place from the
        journal's newest entry, so a reading that fails reads as full, never as empty. The
        entries the journal took each second come from the journal's sequence numbers, so a
        shipper slower than the units still sees their rate.
        """
        now = self._clock()
        tick = self._monotonic()
        seconds = tick - self._ticked
        try:
            fill = self._usage() / JOURNAL_MAX_USE
        except OSError:
            fill = 1.0
        newest: JournalLine | None = None
        try:
            newest = self._newest()
            behind = max(self.lag(now), self._unread(now, newest))
            lag = behind / SHIP_LAG_BOUND
        except OSError:
            lag = 1.0
        counts = self.counts
        rate = (counts.shipped - self._shipped_then) / seconds if seconds > 0 else 0.0
        place = seqnum(newest.cursor) if newest is not None else None
        then = self._written_then
        written = (
            (place[1] - then[1]) / seconds
            if place and then and place[0] == then[0] and seconds > 0
            else None
        )
        measured = "not measured" if written is None else f"{written:.1f}"
        self._tell(
            f"fill {fill:.0%} of the journal's {JOURNAL_MAX_USE // 1024**3} GiB, lag "
            f"{lag:.0%} of its {SHIP_LAG_BOUND.days} day, {measured} lines a second "
            f"written to the journal, {rate:.1f} lines a second shipped, "
            f"{counts.shipped} lines shipped, {counts.rotated} removed by rotation unshipped, "
            f"{counts.unmeasured} gaps not counted, {counts.suppressed} suppressed, "
            f"{counts.refused} refused by the store"
        )
        if fill >= SHIP_WARN or lag >= SHIP_WARN:
            why = f" The store's last refusal: {self.refusal}." if self.refusal else ""
            self._tell(
                alarm_line(
                    "shipper.behind",
                    f"the host's journal holds {fill:.0%} of its size bound and the log "
                    f"store is {lag:.0%} of its one-day bound behind the journal.{why} At "
                    "100% of the size bound journald removes lines the store lacks",
                )
            )
        if written is not None and written >= SHIP_PLAN_RATE:
            self._tell(
                alarm_line(
                    "shipper.load",
                    f"the host's journal took {written:.0f} lines a second over "
                    f"the last minute, past the {SHIP_PLAN_RATE:.0f} at which planning a "
                    f"shipper of another shape starts. The shipper wrote {rate:.0f} a second "
                    "to the log store in the same time",
                )
            )
        self._reported = tick
        self._ticked = tick
        self._shipped_then = counts.shipped
        self._written_then = place

    def step(self, lines: Callable[[float], JournalLine | None]) -> None:
        """One pass: take lines for up to `SHIP_EVERY` seconds, write, report, beat.

        `lines` waits up to the seconds given for the next line read, and gives `None`
        where none came.
        """
        started = self._monotonic()
        while self.room():
            left = SHIP_EVERY - (self._monotonic() - started)
            if left <= 0:
                break
            line = lines(left)
            if line is None:
                break
            self.take(line)
        self.flush()
        if self._reported is None or self._monotonic() - self._reported >= REPORT_EVERY:
            self.report()
        self._notify(b"WATCHDOG=1")

    def drain(self, lines: Callable[[float], JournalLine | None]) -> None:
        """Take what the journal holds for up to `DRAIN_SECONDS`, until a second passes with
        no line, the reader ends or a call's worth is held, and write it once. A reader that
        ends here is the stop's own end, as when its `journalctl` was told to stop too, so it
        raises nothing."""
        started = self._monotonic()
        while True:
            left = DRAIN_SECONDS - (self._monotonic() - started)
            if left <= 0:
                break
            try:
                line = lines(min(left, 1.0))
            except ShipEnded:
                break
            if line is None:
                break
            self.take(line)
            if not self.room():
                break
        self.flush()


def journal_reader(after: str | None, command: tuple[str, ...] = ("journalctl",)):
    """Start reading the whole journal after `after`, and give a function that waits up to
    the seconds given for the next line, `None` where none came, and raises `ShipEnded`
    once the reader has stopped."""
    import queue

    lines: queue.Queue[JournalLine | ShipEnded] = queue.Queue(maxsize=SHIP_QUEUE)
    args = [*command, "--output=json", "--follow", "--no-tail", "--no-pager"]
    if after is not None:
        args.append(f"--after-cursor={after}")

    def read() -> None:
        try:
            with subprocess.Popen(args, stdout=subprocess.PIPE) as reader:
                assert reader.stdout is not None
                for raw in reader.stdout:
                    try:
                        record = json.loads(raw)
                    except ValueError:
                        raise ShipEnded("journalctl gave a line that is not JSON") from None
                    lines.put(journal_line(record))
                code = reader.wait()
            raise ShipEnded(f"journalctl ended with exit code {code}")
        except ShipEnded as ended:
            lines.put(ended)
        except Exception as error:  # noqa: BLE001 - the main thread ends on any fault
            lines.put(ShipEnded(f"the journal's reader failed: {type(error).__name__}"))

    threading.Thread(target=read, name="shipper-read", daemon=True).start()

    def next_line(wait: float) -> JournalLine | None:
        try:
            got = lines.get(timeout=wait)
        except queue.Empty:
            return None
        if isinstance(got, ShipEnded):
            raise got
        return got

    return next_line


def ship_writer(
    logs: Logs,
    credential: Path = SHIP_CREDENTIAL,
    clock: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
) -> Callable[[str, list[dict[str, object]]], int]:
    """A writer that reads the shipper's credential file again before each write, since
    `credentials` replaces it well inside each credential's hour."""

    def write(stream: str, events: list[dict[str, object]]) -> int:
        logs.aws.credential = read_credential(credential, clock())
        return logs.put(stream, events)

    return write


def ship(
    group: str,
    region: str,
    opener: Open = open_url,
    reader: Callable[[str | None], Callable[[float], JournalLine | None]] | None = None,
    stopping: threading.Event | None = None,
) -> None:
    """Ship the journal to `group` until told to stop, which drains up to a call's worth
    and returns, or until the reader ends, which raises `ShipEnded` and ends the process
    with 1, so its unit pages."""
    if not re.fullmatch(r"/ithildin/[a-z0-9-]{1,20}/host", group):
        raise Failed("ship takes --log-group, the environment's log group /ithildin/<name>/host")
    if not re.fullmatch(r"[a-z]{2}-[a-z]+-[0-9]", region):
        raise Failed("ship takes --region, the environment's region")
    logs = Logs(Aws(region, Credential("", "", "", dt.datetime.now(dt.UTC)), opener=opener), group)
    shipper = Shipper(write=ship_writer(logs, SHIP_CREDENTIAL), state=SHIP_STATE)
    lines = (reader or journal_reader)(shipper.cursor())
    if stopping is None:
        stopping = threading.Event()
        signal.signal(signal.SIGTERM, lambda number, frame: stopping.set())
    sd_notify(b"READY=1")
    while not stopping.is_set():
        shipper.step(lines)
    sd_notify(b"STOPPING=1")
    shipper.drain(lines)


# -- 11. the VMs the group has ended ----------------------------------------------------


def keep_ended(
    machine: Machine,
    uid: int,
    opener: Open = open_url,
    *,
    clock: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
    pause: Callable[[float], None] = time.sleep,
    root: Path | None = None,
    notify: Callable[[bytes], None] = sd_notify,
    monotonic: Callable[[], float] = time.monotonic,
    wait: Callable[[float], bool] | None = None,
) -> None:
    """Keep the list of VMs the group has ended until told to stop, for execution's `uid`.

    The VM's credential is read afresh at each pass, since it expires. A failed read is
    said once, as it starts, and the list stays as it was.
    """
    path = (root or RUN) / "own" / "execution" / Path(ENDED).name
    if wait is None:
        stopping = threading.Event()
        signal.signal(signal.SIGTERM, lambda number, frame: stopping.set())
        wait = stopping.wait
    written: str | None = None
    failing = False
    read = monotonic()
    notify(b"READY=1")
    while True:
        try:
            identity, own = metadata(opener)
            aws = Aws(identity.region, own, opener=opener, clock=clock, pause=pause)
            text = "".join(f"{vm}\n" for vm in aws.ended_vms(machine.group))
        except Failed as error:
            if monotonic() - read > ENDED_LIMIT:
                raise Failed(
                    f"the VMs the group has ended were not read for {ENDED_LIMIT / 60:.0f} "
                    f"minutes, so a send stage an ended VM claimed is not taken over: {error}"
                ) from None
            if not failing:
                say(f"the VMs the group has ended could not be read, so the list stands: {error}")
            failing = True
        else:
            read, failing = monotonic(), False
            if text != written:
                write_file(path, text, uid=uid)
                say(f"wrote the list of ended VMs, which names {len(text.splitlines())}")
                written = text
        notify(b"WATCHDOG=1")
        if wait(ENDED_EVERY):
            return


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
            "ship",
            "ended",
        ),
    )
    parser.add_argument("host", nargs="?", type=Path, help="install: the folder holding host/")
    parser.add_argument("environment", nargs="?", help="install: the environment's folder")
    parser.add_argument("--group", help="abandon: the Auto Scaling group")
    parser.add_argument("--hook", help="abandon: the group's launch hook")
    parser.add_argument("--image", help="layer: the repository the pinned digest is pulled from")
    parser.add_argument("--log-group", help="ship: the environment's log group")
    parser.add_argument("--region", help="ship: the environment's region")
    args = parser.parse_args(argv)
    command = args.command
    try:
        if command == "install":
            if args.host is None or args.environment is None:
                raise Failed("install takes the host folder and the environment")
            install(args.host, args.environment, runner=runner)
            return 0
        if command == "ship":
            ship(args.log_group or "", args.region or "", opener)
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
        if command == "ended":
            keep_ended(machine, components()["execution"], opener, clock=clock, pause=pause)
            return 0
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
                    install_layer(
                        f"{IMAGE}@{digest}",
                        digest,
                        counts,
                        runner,
                        installs=False,
                        judge=FloorJudge(machine, aws, digest, source),
                    )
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
