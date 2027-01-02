"""The VM's provisioning step: settings, credentials, pin, firewall, hook, install, clock, abandon,
layer, ship, ended, release-replay.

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
   Beside the pin it leaves whose strategies the session runs, in the file `strategies`:
   `image`, or a bundle's SHA-256, whose bytes it fetches into a file of that name. The day's
   plan says which where one is stored, and `release/bundle.json` otherwise. It checks a
   bundle's hash and size and judges nothing else. Where it cannot learn or fetch the choice
   it writes no answer, logs why and passes, and each unit halts on that and pages.
4. `firewall` lets only root reach the instance metadata service, by a rule matched on
   the process's owner, and drops traffic from Docker's bridges to the service's two
   addresses, never to all of 169.254.0.0/16, because data, execution and monitoring
   ask 169.254.169.123 for the time.
5. `hook` makes the pin check's resolve, pull, release check and removal, writes no
   pin, and completes the group's launch lifecycle hook, so the group counts a new VM
   in service only once its release is verified and pulled and, through the clock unit
   it requires, its clock is synchronised. A boot that is no launch has no hook to
   complete, which passes. Where the VM runs the release's layer, it also reads that
   layer as `pin` does, and installs nothing. It also reads the strategies' pin, even
   where the day's plan is stored. On a new VM a refused layer, or a strategies' pin that is
   missing or cannot be read, completes the hook with ABANDON and pages. On a reboot no hook
   waits, so it passes and leaves the page to `pin` and the units.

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
10. `ship --log-group /ithildin/<environment>/host --region <region> --bucket <bucket>
   --saved heartbeats/<deployment>/shipper/` is the log shipper, which
   `ithildin-shipper.service` runs as its own user, never root, in the
   `systemd-journal` group. It reads the whole host journal after its own cursor, kept
   under /var/lib/ithildin/shipper so a reboot keeps it, and writes each line of a
   platform unit, and journald's own lines, to the environment's log group in
   CloudWatch Logs, under its own role's credential, which `credentials` writes as it
   writes every process's. Each line goes to a stream named by the unit journald
   recorded for it and the boot, and carries its journal cursor, so a reader tells a
   line sent twice after a restart from a second line of the same text. A run shaped
   like a credential is withheld from every line. The journal is the buffer, with the
   bounds `JOURNAL_MAX_USE` and `JOURNAL_RETENTION`. Lines the log group refuses are
   saved in the environment's bucket, under `--saved`, so they
   outlast the VM. The shipper on any VM sends the saved batches once the group takes
   lines again, and writes an empty object over each batch it has sent, because no role
   may delete one. The bucket expires both after 7 days. The shipper counts each line
   of the journal its reader passed over, and each line journald suppressed, and pages
   each. It pages once the journal's fill passes `SHIP_WARN` of its bound, and once a
   line has waited `SHIP_LAG_BOUND` for the log group. The wait runs from the oldest
   line held, from the newest line the journal holds and the reader has not reached,
   from the oldest line saved in the bucket, or from the bucket's last answer to a list
   once it has stopped answering, whichever is longest, so a new VM counts on from what
   an old one saved. A pass that stops ends in systemd's watchdog's kill
   and a restart, which pages as any unit's failure does. Told to stop, it drains what
   the journal holds for `DRAIN_SECONDS`, up to what a pass holds, before it ends, and
   saves in the bucket what the group did not take.
11. `ended`, which `ithildin-ended.service` runs from boot to shutdown, keeps the list of
   the VMs this VM's group has ended, one instance id a line, in execution's own folder.
   Execution on a new VM reads it to tell that the VM which claimed a send stage has gone,
   as execution/runner.py says. It reads the group's newest scaling activities every
   `ENDED_EVERY` seconds and names a VM only where its termination reads `Successful`. The
   VM's own role reads them, so execution's role gains no grant. A read that fails leaves the
   last list standing, because an ended VM never comes back. Once none has succeeded for
   `ENDED_LIMIT` seconds it ends with 1, which pages, and systemd starts it again.
12. `release-replay`, which paper's `ithildin-release-replay.service` runs first at each start
   of the night, picks the release the overnight replay runs on. It reads the pins alone, never
   the day's plan, because a release promoted after the session is the one that owes the
   replay. It admits the digest by the same records, and checks its attestation and its Ubuntu
   release as `pin` does unless its own pin file already names that digest. It pulls the image
   and writes that file, which is apart from the run's. Where the replay's `done` file says the
   night's work under that digest is finished, it removes the file instead, and no container
   starts. It installs no layer and removes no image, so the next session's start is the same
   whether or not it ran. It leaves the strategies' answer beside its own pin as `pin` does,
   from `release/bundle.json` alone, and `done` names the bundle too, so a bundle that moves
   under an unchanged image is fetched and its night's work done again. Once the night is
   done it also ends this VM, by setting the group's size to 0, and leaves it up while one of
   the run's units still works or the group replaces VMs. A try that finds the VM still up
   asks again. A release that arrives while it does so makes it set the size back to 1.
   The group's own timer stops the VM each morning whatever this step did.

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
import base64
import datetime as dt
import hashlib
import hmac
import http.client
import json
import os
import re
import secrets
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
from dataclasses import dataclass, replace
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
# The statuses of an instance refresh that has ended, by AWS's API reference for
# InstanceRefresh. Any other counts as one still running.
REFRESH_ENDED = ("Successful", "Failed", "Cancelled", "RollbackSuccessful", "RollbackFailed")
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


class NoAnswer(Failed):
    """An AWS service gave no answer, or none that says whether the call was done."""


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
        tries: int = TRIES,
    ) -> None:
        self.region = region
        self.credential = credential
        self.opener = opener
        self.clock = clock
        self.pause = pause
        self.tries = tries

    def call(
        self, service: str, url: str, *, method: str = "GET", body: bytes = b"", **headers: str
    ) -> tuple[int, bytes]:
        """One call, tried again on a dropped connection or a server's error.

        An answer below 500 is the answer, so a refusal or a missing key is never tried
        again. Only the status and the body leave this, never the request.
        """
        for attempt in range(self.tries):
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
            except (OSError, http.client.HTTPException) as error:
                # An answer cut short partway is an `HTTPException`, and no `OSError`.
                status, answer = 0, type(error).__name__.encode()
            if 0 < status < 500:
                return status, answer
            if attempt < self.tries - 1:
                self.pause(PAUSE)
        times = "1 try" if self.tries == 1 else f"{self.tries} tries"
        raise NoAnswer(f"{service} did not answer after {times}, the last with {status}")

    def _object(self, bucket: str, key: str) -> str:
        path = urllib.parse.quote(key, safe="/-_.~")
        return f"https://{bucket}.s3.{self.region}.amazonaws.com/{path}"

    def put_object(self, bucket: str, key: str, body: bytes, *, over: str | None) -> None:
        """Write the object, with a checksum S3 checks it against. No failure where S3 left the
        key as it was, because `over`, the tag of the object it may replace, is no longer the
        key's, or because `over` is None and the key already holds an object."""
        condition = {"If-None-Match": "*"} if over is None else {"If-Match": over}
        status, answer = self.call(
            "s3",
            self._object(bucket, key),
            method="PUT",
            body=body,
            **{
                "Content-Type": "application/octet-stream",
                "x-amz-checksum-sha256": base64.b64encode(hashlib.sha256(body).digest()).decode(),
                **condition,
            },
        )
        if status not in (200, 412):
            raise Failed(f"s3 refused a write of {key} with {status} {_code(answer)}")

    def list_page(
        self, bucket: str, prefix: str, token: str | None = None
    ) -> tuple[list[tuple[str, int, str]], str | None]:
        """One page of the keys under `prefix`, each with its size and tag, in the keys'
        order, and the token of the next page, None on the last."""
        # XML cannot hold every character a key can, so the keys are asked for encoded.
        fields = {"encoding-type": "url", "list-type": "2", "prefix": prefix}
        if token is not None:
            fields["continuation-token"] = token
        query = urllib.parse.urlencode(sorted(fields.items()), quote_via=urllib.parse.quote)
        status, answer = self.call(
            "s3", f"https://{bucket}.s3.{self.region}.amazonaws.com/?{query}"
        )
        if status != 200:
            raise Failed(f"s3 refused a list of {prefix} with {status} {_code(answer)}")
        try:
            tree = ElementTree.fromstring(answer)
            said = {_local(field.tag): field.text or "" for field in tree}
            found = []
            for held in tree:
                if _local(held.tag) == "Contents":
                    entry = {_local(field.tag): field.text or "" for field in held}
                    key = urllib.parse.unquote_plus(entry["Key"])
                    found.append((key, int(entry["Size"]), entry["ETag"]))
            after = said["NextContinuationToken"] if said["IsTruncated"] == "true" else None
        except (ElementTree.ParseError, LookupError, ValueError):
            raise NoAnswer(f"s3 answered a list of {prefix} with no list of keys") from None
        return found, after

    def get_object(self, bucket: str, key: str, *, most: int | None = None) -> bytes | None:
        """The object's bytes, or None where the bucket says it holds no such key.

        With `most`, it asks for one byte more than that and no further, so an object of any
        size costs no more memory, and one past `most` fails.
        """
        asked = {} if most is None else {"Range": f"bytes=0-{most}"}
        status, body = self.call("s3", self._object(bucket, key), **asked)
        if status == 200 or (most is not None and status == 206):
            if most is not None and len(body) > most:
                raise Failed(f"{key} holds more than {most} bytes")
            return body
        if most is not None and status == 416:
            # A range of an empty object.
            return b""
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

    def refreshing(self, group: str) -> bool:
        """Whether an instance refresh of `group` still runs, in any status not known to end one."""
        tree = self._query(
            "autoscaling", "2011-01-01", "DescribeInstanceRefreshes", AutoScalingGroupName=group
        )
        return any(
            _local(field.tag) == "Status" and field.text not in REFRESH_ENDED
            for field in tree.iter()
        )

    def resize(self, group: str, size: int) -> bool:
        """Set `group`'s size. False where its minimum is more, as of one that keeps a VM up."""
        try:
            self._query(
                "autoscaling",
                "2011-01-01",
                "SetDesiredCapacity",
                AutoScalingGroupName=group,
                DesiredCapacity=str(size),
            )
        except Refused as error:
            # Auto Scaling's words for a size under the minimum.
            if "below min value" in error.message:
                return False
            raise
        return True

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
        except (OSError, http.client.HTTPException) as error:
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


def write_file(path: Path, text: str | bytes, *, uid: int = 0, mode: int = 0o400) -> None:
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
        left = memoryview(text.encode() if isinstance(text, str) else text)
        while left:
            left = left[os.write(fd, left) :]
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


# Far past any day's plan, so reading one of any size costs the step no more memory.
MOST_PLAN_BYTES = 4 * 1024 * 1024


def _plan_key(machine: Machine, aws: Aws) -> str:
    return f"runs/{machine.deployment}/{session_date(aws.clock())}/plan.json"


def resolve(machine: Machine, aws: Aws) -> tuple[str, str]:
    """The digest the run starts on, and what named it: the day's plan, else the pin."""
    plan = _plan_key(machine, aws)
    try:
        held = aws.get_object(machine.bucket, plan, most=MOST_PLAN_BYTES)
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


# Whose strategies a session runs: the word for the image's own, else a bundle's SHA-256. The keys,
# the size and the formats are core/keys.py's, core/bundle.py's and core/plan.py's, the answer's
# file is runtime/settings.py's STRATEGIES_ANSWER, and tests/test_host_strategies.py holds each
# equal.
IMAGE_STRATEGIES = "image"
STRATEGIES_ANSWER = "strategies"
STRATEGIES_PIN = "release/bundle.json"
BUNDLES = "release/bundles/"
MOST_BUNDLE_BYTES = 2 * 1024 * 1024
MOST_PIN_BYTES = 4096
PLAN_FORMAT, BUNDLE_PLAN_FORMAT = 2, 3
SHA256 = re.compile(r"[0-9a-f]{64}")


class StrategiesUnread(Failed):
    """The strategies' pin, the plan's choice or the bundle is missing or could not be read."""


def _choice(name: object, said: str) -> str:
    """`name` where it names the image's strategies or a bundle. It never quotes one that is
    neither, since the text is whatever the file held."""
    if isinstance(name, str) and (name == IMAGE_STRATEGIES or SHA256.fullmatch(name)):
        return name
    raise StrategiesUnread(f"{said} names neither the image's strategies nor a bundle")


def pinned_strategies(machine: Machine, aws: Aws) -> tuple[str, str]:
    """What the environment's strategies' pin names, and that the pin named it. A missing pin
    never reads as the image's."""
    said = "the strategies' pin"
    try:
        held = aws.get_object(machine.bucket, STRATEGIES_PIN, most=MOST_PIN_BYTES)
    except Failed as error:
        raise StrategiesUnread(f"{said} could not be read: {error.args[0]}") from None
    if held is None:
        raise StrategiesUnread(f"the bucket holds no {STRATEGIES_PIN}, {said}")
    try:
        name = json.loads(held)["strategies"]
    except (ValueError, KeyError, TypeError, RecursionError):
        name = None
    return _choice(name, said), said


def session_strategies(machine: Machine, aws: Aws) -> tuple[str, str]:
    """What the day's plan names where one is stored, so a VM that boots mid-session runs the
    session's own pair, and otherwise what the pin names."""
    try:
        held = aws.get_object(machine.bucket, _plan_key(machine, aws), most=MOST_PLAN_BYTES)
    except Failed as error:
        raise StrategiesUnread(f"the day's plan could not be read: {error.args[0]}") from None
    if held is None:
        return pinned_strategies(machine, aws)
    try:
        plan = json.loads(held)
        # Only a run on a bundle writes the later format, so the earlier one is the image's.
        name = IMAGE_STRATEGIES if plan["format"] == PLAN_FORMAT else None
        if plan["format"] == BUNDLE_PLAN_FORMAT and plan["bundle"] != IMAGE_STRATEGIES:
            name = plan["bundle"]
    except (ValueError, KeyError, TypeError, RecursionError):
        name = None
    return _choice(name, "the day's plan"), "the day's plan"


def write_strategies(
    machine: Machine, aws: Aws, folder: Path, resolved: Callable[[Machine, Aws], tuple[str, str]]
) -> str | None:
    """Leave the session's strategies in `folder`, and return their name, or None where none is.

    The answer file is written last and an earlier one is removed first, so a unit reads this
    session's whole answer or none. The bundle is fetched and never judged, which
    `core.read_bundle` does in each process. Where the choice or its bundle cannot be read, no
    answer is written and the reason is logged, and the units start, halt on it and page.
    """
    answer = folder / STRATEGIES_ANSWER
    answer.unlink(missing_ok=True)
    try:
        name, named_by = resolved(machine, aws)
        for old in folder.iterdir():
            # A bundle another session ran, or one a stopped write left.
            if SHA256.fullmatch(old.name.removesuffix(".part")) and old.name != name:
                old.unlink()
        if name != IMAGE_STRATEGIES:
            _keep_bundle(machine, aws, folder / name)
    except Failed as error:
        say(f"no strategies' answer written, so every unit that needs one halts: {error.args[0]}")
        return None
    write_file(answer, name + "\n", mode=0o444)
    said = "the image's strategies" if name == IMAGE_STRATEGIES else f"bundle {name[:12]}"
    say(f"the strategies are {said}, which {named_by} names")
    return name


def _keep_bundle(machine: Machine, aws: Aws, path: Path) -> None:
    """Fetch the bundle `path` is named for, unless `path` holds its bytes already."""
    sha256, said = path.name, f"bundle {path.name[:12]}"
    try:
        if hashlib.sha256(path.read_bytes()).hexdigest() == sha256:
            return
    except OSError:
        pass
    try:
        data = aws.get_object(machine.bucket, BUNDLES + sha256, most=MOST_BUNDLE_BYTES)
    except Failed as error:
        raise StrategiesUnread(f"{said} could not be read: {error.args[0]}") from None
    if data is None:
        raise StrategiesUnread(f"the bucket holds no {said}")
    if hashlib.sha256(data).hexdigest() != sha256:
        raise StrategiesUnread(f"{said} holds other bytes than its name says")
    write_file(path, data, mode=0o444)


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
    # Before anything can fail, so no unit started by hand reads an earlier session's answer.
    (root / "pin" / STRATEGIES_ANSWER).unlink(missing_ok=True)
    digest, source, record = checked(machine, aws, runner)
    if counts is not None:
        install_layer(f"{IMAGE}@{digest}", digest, counts, runner)
    write_strategies(machine, aws, root / "pin", session_strategies)
    write_file(root / "pin" / "pin", digest + "\n", mode=0o444)
    say(f"the run starts on {digest}, from {source}, with a {record} record and its attestation")
    return digest


# The overnight replay's pin file and the file its container leaves once a night is done, which
# runtime/units.py's units mount and tests/test_provision.py holds to them.
REPLAY_PIN = "release-replay/pin"
REPLAY_DONE = "state/ithildin-release-replay/done"


def replay_night(now: dt.datetime) -> str:
    """The New York date the night `now` falls in began on, which noon turns over."""
    return (now.astimezone(ZONE) - dt.timedelta(hours=12)).date().isoformat()


def what_ran(digest: str, strategies: str) -> str:
    """One name for a release and its strategies, by core/plan.py's rule, which a test holds."""
    return digest if strategies == IMAGE_STRATEGIES else f"{digest}-{strategies}"


def _short_file(path: Path) -> str:
    """A short file's text, or "" where it is missing, no plain file or not text.

    The replay's container writes `done`, so root follows no link there and reads no more of
    it than the line it should hold.
    """
    try:
        held = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return ""
    with os.fdopen(held, "rb") as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            return ""
        return file.read(200).decode("ascii", "replace").strip()


def write_replay_pin(
    machine: Machine, aws: Aws, runner: Run = run, root: Path | None = None
) -> str:
    """Pick the release and the strategies the overnight replay runs on, or remove its pin where
    the night is done.

    It reads both pins and never a plan. A bundle that moves under an unchanged image is another
    name in `done`, so the night's work is done again on it.
    """
    root = root or RUN
    path = root / REPLAY_PIN
    (path.parent / STRATEGIES_ANSWER).unlink(missing_ok=True)
    try:
        pin = aws.get_object(machine.bucket, "release/pin.json")
    except Failed as error:
        raise Unread(f"release pin missing or unreadable: {error.args[0]}") from None
    if pin is None:
        raise Unread("release pin missing or unreadable: the bucket holds no pin")
    digest = _digest_in(pin, "release/pin.json", "digest")
    strategies = write_strategies(machine, aws, path.parent, pinned_strategies)
    # With no strategies to name, no night is done: the container starts, halts and pages.
    if strategies and night_done(aws, root, digest, strategies):
        path.unlink(missing_ok=True)
        say(f"tonight's replay under {digest} is done, so no container starts")
        return ""
    record = recorded(machine, aws, digest)
    known = _short_file(path) == digest
    if not known:
        # An older digest's file must not start a container where a check below fails.
        path.unlink(missing_ok=True)
        verify(digest, runner)
    pull(digest, runner, aws.pause)
    if not known:
        same_release(digest, runner)
        write_file(path, digest + "\n", mode=0o444)
    say(f"the overnight replay runs on {digest}, from the pin, with a {record} record")
    return digest


def night_done(aws: Aws, root: Path, digest: str, strategies: str) -> bool:
    """Whether the replay's container wrote that tonight's work under this release is done."""
    done = f"{replay_night(aws.clock())} {what_ran(digest, strategies)}"
    return _short_file(root / REPLAY_DONE) == done


# What may still work on a VM whose night is done, beside the run's own units. The run's start,
# its units and its stop never overlap the night's tries unless a person or a fault moved one.
# The send of the alarm lines still waiting tries again each minute until they have gone.
NIGHT_WAITS_FOR = (
    "ithildin-start.service",
    "ithildin-stop.service",
    "ithildin-last-pages.service",
)


def give_back(aws: Aws, group: str, why: str) -> None:
    """Set the size back to 1, and where that fails, fail with `why` the group needed a VM."""
    try:
        aws.resize(group, 1)
    except Failed as error:
        raise Failed(f"{why}, and the group may stay without a VM: {error}") from error


def end_night(
    machine: Machine,
    aws: Aws,
    runner: Run = run,
    root: Path | None = None,
    counts: Mapping[str, object] | None = None,
) -> bool:
    """End this VM, whose night is done, by setting its group's size to 0. False where it stays.

    A VM protected from scale-in stays up past it, as past the group's own stop. The promotion
    job writes the pin and then sets the size to 1, and both can land after the caller read the
    pin and before the size is 0 here. So the pin is read again, and one that moved sets the
    size back to 1. One that moves after this read is followed by the job's own 1. A call
    that fails cannot rule a release out, or that AWS took the 0, so it sets the size back to 1
    too, and a later try ends the VM.
    """
    if busy := not_stopped([*NIGHT_WAITS_FOR, *run_units(counts or {})], runner):
        say(f"the VM stays up, because {busy[0]} still works")
        return False
    if aws.refreshing(machine.group):
        say("the VM stays up, because its group is replacing VMs")
        return False
    try:
        if not aws.resize(machine.group, 0):
            say("the VM stays up, because its group keeps one day and night")
            return False
        pin = aws.get_object(machine.bucket, "release/pin.json")
        digest = _digest_in(pin or b"{}", "release/pin.json", "digest")
        done = night_done(aws, root or RUN, digest, pinned_strategies(machine, aws)[0])
    except Exception as error:
        # Only a `Failed` says why in words that name no secret and no account.
        why = str(error) if isinstance(error, Failed) else type(error).__name__
        give_back(aws, machine.group, why)
        raise
    if not done:
        give_back(aws, machine.group, "a release arrived as the VM ended")
        say("a release arrived as the VM ended, so its group runs a VM again")
        return False
    say("the night is done, so the group ends this VM")
    return True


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
    """Each unit of the run, of the release's layer, that is not stopped, by its name."""
    return not_stopped(["ithildin-release.path", *run_units(counts)], runner)


def run_units(counts: Mapping[str, object]) -> list[str]:
    """Each service of the run, by its name."""
    names = ["ithildin-supervisor.service", "ithildin-forwarder.service"]
    for name, value in counts.items():
        if name in ("vms", "supervisor", "forwarder") or not isinstance(value, int):
            continue
        names += [f"ithildin-{name}@{n}.service" for n in range(1, value + 1)]
    return names


def not_stopped(names: list[str], runner: Run = run) -> list[str]:
    """Each of `names`, all units, that is not stopped.

    A unit that is not loaded reads inactive. A read that fails names nothing known, so it
    fails, and its caller changes nothing.
    """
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
    # journald's bounds and its one file, AWS's alone, since the journal is the log shipper's
    # buffer there. CI's runner keeps its own settings, because a line its forwarder skipped
    # would fail a check and lose no page.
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
# of refused pages a person reads before a VM is replaced. Past `SHIP_WARN` of the size the
# shipper pages, before rotation removes a line. It also pages once a line has waited
# `SHIP_LAG_BOUND` for the log store, whether the line is in the journal or saved in the bucket.
JOURNAL_MAX_USE = 2 * 1024**3
JOURNAL_RETENTION = dt.timedelta(days=7)
SHIP_LAG_BOUND = dt.timedelta(hours=1)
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
# A call whose events span more than 24 hours is refused whole.
BATCH_EVENTS = 10_000
BATCH_BYTES = 1_000_000
BATCH_SPAN = dt.timedelta(hours=24)
EVENT_BYTES = 200_000
# How long the shipper gathers lines before it writes them, and how often it reports.
SHIP_EVERY = 5.0
REPORT_EVERY = 60.0
# The longest one pass spends writing before it keeps what is left for the next pass, so a
# store that answers slowly cannot hold a pass past systemd's watchdog.
FLUSH_BUDGET = 30.0
# How often lines the store refuses are saved in the bucket, and the longest one save spends
# before it keeps what is left. A pass that holds all it may is saved without the wait, so an
# outage saves up to one pass's lines each time a write fails. That takes about 20 seconds where
# the store's address refuses, 50 where it takes the call and never answers, and 260 where the
# packets to its eight addresses are dropped.
SAVE_EVERY = 60.0
SAVE_BUDGET = 30.0
# How often the saved batches are listed, and the longest one list and the sends after it take
# before the rest wait for the next. Each call in it is tried once, since it comes again. A
# list too long to finish in that time reads as no answer, which pages.
RESEND_EVERY = 60.0
RESEND_BUDGET = 30.0
# A saved batch's name: its oldest line's UTC time, so the bucket lists the oldest first, and
# eight random hex digits, so two VMs never write one name. `withhold_secrets` lets it pass.
SAVED_TIME = "%Y%m%dT%H%M%S%fZ"
SAVED_NAME = re.compile(r"(\d{8}T\d{12}Z)-[0-9a-f]{8}\.jsonl")
# Past any batch the shipper writes: a line's quotes at most double its size in the batch, and
# each of a call's lines adds its stream's name and the three names of its fields.
SAVED_BYTES = 8_000_000
# How long a shipper told to stop keeps reading what the journal holds, up to what a pass holds,
# before it writes them once. A clean shutdown loses the lines past that.
DRAIN_SECONDS = 20.0
# The characters of the lines one pass holds, past which it reads no further, and the lines
# read ahead of it, past which the reader waits. journald gives a line of up to 48 KiB, so a
# count of lines alone would let a flood of long ones pass the unit's `MemoryMax`. A store that
# does not answer leaves the rest in the journal rather than in memory.
SHIP_HELD = 20_000_000
SHIP_QUEUE = 500
# The fields of an entry the shipper reads. `journalctl` prints the cursor, the time and the
# boot of each entry besides.
SHIP_FIELDS = "MESSAGE,_SYSTEMD_UNIT,PRIORITY,_STREAM_ID,_LINE_BREAK"
# What the store holds for an entry the journal gave with no text.
NO_TEXT = "[the journal gave this entry with no text]"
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
# Where journald splits a line, a credential may stand across the two entries, each part too
# short or too plain for its shape to show. So the whole run of `SECRET_SHAPED`'s characters
# on each side of the split is withheld, whatever its shape. The side after the split is not
# known to a shipper that restarted between the two.
SPLIT_RUN = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=_%\\-"
# Each alarm line the shipper writes, in runtime/alarms.py's form, which the forwarder pages.
# tests/test_shipper.py holds each equal to that module's kind.
ALARM_FORMAT = 1
SHIP_SECTION = "Alarms on operations"
SHIP_ROWS = {
    "shipper.behind": (
        "The log buffer's fill passes 75% of its bound, or a log line has waited an hour for "
        "the log store"
    ),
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
    # The connection to journald that wrote the entry, whether journald ended the entry at its
    # split length, and whether the entry goes on from one of the same stream that it so ended.
    stream: str = ""
    split: bool = False
    rest: bool = False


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
    stream = record.get("_STREAM_ID")
    return JournalLine(
        record["__CURSOR"],
        unit if isinstance(unit, str) else None,
        message if isinstance(message, str) else NO_TEXT,
        at,
        boot if isinstance(boot, str) and re.fullmatch(r"[0-9a-f]{32}", boot) else "unknown",
        # A client of journald's own socket names its priority, at any length.
        priority if isinstance(priority, str) and re.fullmatch(r"[0-7]", priority) else "",
        stream if isinstance(stream, str) else "",
        # journald's other values say the stream closed, the writer changed or a zero byte came,
        # so no text goes on in the next entry.
        record.get("_LINE_BREAK") == "line-max",
    )


def seqnum(cursor: str) -> tuple[str, int] | None:
    """The journal's sequence: its id and this entry's number in it, from a cursor."""
    fields = dict(part.split("=", 1) for part in cursor.split(";") if "=" in part)
    try:
        return fields["s"], int(fields["i"], 16)
    except (KeyError, ValueError):
        return None


def passed_over(previous: str | None, cursor: str) -> int | None:
    """How many entries lie between two the shipper read one after the other.

    The shipper reads every entry, of every unit, so two it reads in a row are numbered one
    apart in the journal's sequence unless rotation removed what lay between, or the reader
    skipped it, as `journalctl --follow` can over more than one file. The numbers do not say
    which. `None` where the two are of different sequences, whose gap cannot be counted.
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


def unit_of(stream: str) -> str:
    """The unit a stream is named for. A batch the shipper did not write may name any stream,
    so any other text is left out, and so is a name longer than the 255 characters systemd
    allows, which could make an alarm too long a line for the forwarder to read."""
    unit = stream.partition("/")[0]
    if len(unit) <= 255 and (SHIPPED_UNIT.fullmatch(unit) or unit == JOURNALD_UNIT):
        return unit
    return "no unit of the platform"


def ship_event(line: JournalLine) -> dict[str, object]:
    """One line as CloudWatch Logs takes it, with its cursor, so a reader tells a repeat."""
    message = withhold_secrets(line.message)
    if line.rest and (kept := message.lstrip(SPLIT_RUN)) != message:
        message = WITHHELD + kept
    if line.split and (kept := message.rstrip(SPLIT_RUN)) != message:
        message = kept + WITHHELD
    # The size as JSON writes it, which takes six bytes for a control character.
    if len(json.dumps(message, ensure_ascii=False).encode()) > EVENT_BYTES:
        while len(json.dumps(message, ensure_ascii=False).encode()) > EVENT_BYTES:
            message = message[: len(message) // 2]
        message += " [cut short]"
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
        info = json.loads(answer or b"{}").get("rejectedLogEventsInfo")
    except (ValueError, AttributeError):
        return 0
    if not isinstance(info, dict):
        return 0
    refused: set[int] = set()
    new = info.get("tooNewLogEventStartIndex")
    if isinstance(new, int):
        refused |= set(range(new, count))
    # AWS says the end of the too old ones is past the last. It says nothing of the expired
    # ones' end, so that one counts as refused.
    for key, past in (("tooOldLogEventEndIndex", 0), ("expiredLogEventEndIndex", 1)):
        end = info.get(key)
        if isinstance(end, int):
            refused |= set(range(0, min(end + past, count)))
    return len(refused)


# An event as CloudWatch Logs takes it, with the stream it goes to.
Filed = tuple[str, dict[str, object]]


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


def parts(held: list[Filed]) -> list[list[Filed]]:
    """`held`, in the order of its times, cut so each part fits one PutLogEvents call by
    `BATCH_EVENTS`, `BATCH_BYTES` and `BATCH_SPAN`."""
    cut: list[list[Filed]] = [[]]
    size = 0
    began = 0
    for stream, event in held:
        grows = _size(event)
        at = int(str(event["timestamp"]))
        if cut[-1] and (
            size + grows > BATCH_BYTES
            or len(cut[-1]) >= BATCH_EVENTS
            or at - began >= BATCH_SPAN / dt.timedelta(milliseconds=1)
        ):
            cut.append([])
            size = 0
        if not cut[-1]:
            began = at
        cut[-1].append((stream, event))
        size += grows
    return cut if cut[-1] else []


def saved_name(oldest: dt.datetime) -> str:
    """A new name for a batch whose oldest line is of `oldest`."""
    return f"{oldest.astimezone(dt.UTC).strftime(SAVED_TIME)}-{secrets.token_hex(4)}.jsonl"


def saved_time(name: str) -> dt.datetime | None:
    """The time a saved batch's name gives its oldest line, `None` for any other name."""
    found = SAVED_NAME.fullmatch(name)
    if not found:
        return None
    try:
        return dt.datetime.strptime(found.group(1), SAVED_TIME).replace(tzinfo=dt.UTC)
    except ValueError:
        return None


def saved_body(events: list[Filed]) -> bytes:
    """A batch as the bucket holds it: a line of JSON for each stream and event."""
    return b"".join(
        json.dumps({"stream": stream, **event}, ensure_ascii=False, sort_keys=True).encode() + b"\n"
        for stream, event in events
    )


def saved_events(body: bytes) -> list[Filed]:
    """The streams and events `saved_body` wrote, or `ValueError` for any other bytes."""
    found: list[Filed] = []
    for row in body.split(b"\n"):
        if not row:
            continue
        try:
            said = json.loads(row)
        except RecursionError:
            raise ValueError("a saved line is JSON nested too deep") from None
        if not isinstance(said, dict) or said.keys() != {"stream", "timestamp", "message"}:
            raise ValueError("a saved line is not a stream, a time and a message")
        stream, at, message = said["stream"], said["timestamp"], said["message"]
        if not isinstance(stream, str) or type(at) is not int or not isinstance(message, str):
            raise ValueError("a saved line is not a stream, a time and a message")
        # A character JSON can name and UTF-8 cannot hold raises here, before any send.
        (stream + message).encode()
        found.append((stream, {"timestamp": at, "message": message}))
    return found


class Saved:
    """The batches the shipper saved in the bucket under its own prefix, on any VM.

    `aws` writes a new batch, tried as any call is. `quick` makes every other call, tried
    once, because each comes again a minute later. Both read the shipper's credential file
    before each call, as `ship_writer` does.
    """

    def __init__(
        self, aws: Aws, quick: Aws, bucket: str, prefix: str, credential: Callable[[], Credential]
    ) -> None:
        self.aws = aws
        self.quick = quick
        self.bucket = bucket
        self.prefix = prefix
        self._credential = credential

    def _signed(self, aws: Aws) -> Aws:
        aws.credential = self._credential()
        return aws

    def save(self, name: str, body: bytes) -> None:
        """Write a new batch. A name already taken is this call's own earlier try, which
        landed without an answer, since no two batches share a name."""
        self._signed(self.aws).put_object(self.bucket, self.prefix + name, body, over=None)

    def page(self, token: str | None) -> tuple[list[tuple[str, int, str]], str | None]:
        """One page of the batches' names, sizes and tags, and the token of the next."""
        found, after = self._signed(self.quick).list_page(self.bucket, self.prefix, token)
        return [(key.removeprefix(self.prefix), size, tag) for key, size, tag in found], after

    def read(self, name: str) -> bytes | None:
        return self._signed(self.quick).get_object(self.bucket, self.prefix + name)

    def rewrite(self, name: str, body: bytes, tag: str) -> None:
        """Replace the batch read under `tag`. One another VM has changed since is left as
        it is, and the next list says what it holds."""
        self._signed(self.quick).put_object(self.bucket, self.prefix + name, body, over=tag)


@dataclass
class ShipCounts:
    """What the shipper counted since it started, which its report gives."""

    shipped: int = 0
    saved: int = 0
    resent: int = 0
    passed_over: int = 0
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

    One pass of `step` does five things in order, and tells systemd's watchdog it is alive
    after each that calls AWS.

    1. It takes what the reader has read, until `room` says it holds all it may.
    2. It writes it to the log group.
    3. Where the group refused, it saves what is held in the bucket, once a minute or as
       soon as it holds all it may.
    4. It lists the saved batches once a minute, and where the group took a line of the
       pass's own, it sends the oldest batches and writes an empty object over each one sent.
    5. It reports, once a minute.

    The cursor moves once nothing read is held, so every line is in the journal after the
    cursor, in the bucket or in the group. A crash between a write and the cursor's save, a
    batch sent and not yet emptied, and two VMs that read one batch each send a line twice,
    and its cursor tells a reader so. A shipper whose pass stops ends in the watchdog's kill
    and a restart, which pages. Where the group refuses for an hour the lag pages, with the
    last refusals, and what went wrong with a saved batch, in the alarm's reason in the
    shipper's own journal, which the page leaves out.
    """

    def __init__(
        self,
        *,
        write: Callable[[str, list[dict[str, object]]], int],
        resend: Callable[[str, list[dict[str, object]]], int],
        saved: Saved,
        state: Path = SHIP_STATE,
        usage: Callable[[], int] = journal_usage,
        newest: Callable[[], JournalLine | None] = journal_newest,
        clock: Callable[[], dt.datetime] = lambda: dt.datetime.now(dt.UTC),
        tell: Callable[[str], None] = say,
        notify: Callable[[bytes], None] = sd_notify,
        monotonic: Callable[[], float] = time.monotonic,
        stopping: Callable[[], bool] = lambda: False,
    ) -> None:
        self._write = write
        self._resend = resend
        self._bucket = saved
        self._stopping = stopping
        self._cursor_file = state / "cursor"
        self._usage = usage
        self._newest = newest
        self._clock = clock
        self._tell = tell
        self._notify = notify
        self._monotonic = monotonic
        self.counts = ShipCounts()
        self.pending: list[JournalLine] = []
        # The characters of the pending lines, held under `SHIP_HELD`.
        self._held = 0
        # The streams whose last line journald split, so their next goes on from it.
        self._split: set[str] = set()
        self._last_read: str | None = self.cursor()
        self._last_at: dt.datetime | None = None
        self._saved = self._last_read
        self._started = clock()
        self._reported: float | None = None
        self._shipped_then = 0
        self._ticked = monotonic()
        self._written_then: tuple[str, int] | None = None
        self.refusal: str | None = None
        self.save_refusal: str | None = None
        self.list_refusal: str | None = None
        # The first fault with a saved batch in the last pass that tried any.
        self.batch_fault: str | None = None
        self._save_tried: float | None = None
        self._list_tried: float | None = None
        # The last batch that failed, or that time ran out on before any of it was sent. The
        # next sends start after it.
        self._failed_on = ""
        # The batches the bucket holds unsent, by name, with the tag the last list gave each.
        # One this shipper saved since has no tag, and waits for the next list.
        self.unsent: dict[str, str] = {}
        self.strange = 0
        self._answered = self._started
        self._unanswered = False
        # A batch sent whose object could not be written over, so it is never sent again.
        self._owed: tuple[str, bytes, str] | None = None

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
        gap = passed_over(self._last_read, line.cursor)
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
            self.counts.passed_over += gap
            last = seqnum(line.cursor)[1]
            self._tell(
                alarm_line(
                    "shipper.behind:passed-over",
                    f"the shipper's reader passed over {gap} lines of the host's journal, "
                    f"between its entries {last - gap - 1:x} and {last:x}, so the log store "
                    "lacks each one a platform unit wrote. Either journald's "
                    "rotation removed them first, or the reader skipped them and the journal "
                    "still holds them. Read the host's journal before "
                    f"{line.at:%Y-%m-%dT%H:%M:%S}Z",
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
            if line.stream in self._split:
                line = replace(line, rest=True)
                self._split.discard(line.stream)
            if line.split:
                self._split.add(line.stream)
            self.pending.append(line)
            self._held += len(line.message)

    def room(self) -> bool:
        """Whether this pass may hold another line."""
        return len(self.pending) < BATCH_EVENTS and self._held < SHIP_HELD

    def flush(self) -> bool:
        """Write what is held, stream by stream, and save the cursor once all is written.

        A stream the store refuses stays held, and the streams after it are still written. A
        call the store does not answer ends the pass's writing, and so does `FLUSH_BUDGET`,
        keeping what is left for the next pass. True where the store took a line or none
        was held, and no call went unanswered, so it takes the saved ones too.
        """
        began = self._monotonic()
        took = not self.pending
        refused: list[str] = []
        for stream, held in held_streams(self.pending).items():
            for part in parts([(stream, ship_event(line)) for line in held]):
                if self._monotonic() - began >= FLUSH_BUDGET:
                    self._refused(refused)
                    return took
                try:
                    aged = self._write(stream, [event for _, event in part])
                except NoAnswer as error:
                    self.refusal = error.args[0]
                    self._tell(f"no line written to the log store: {self.refusal}")
                    return False
                except Failed as error:
                    refused.append(f"{error.args[0]}, for {unit_of(stream)}")
                    break
                took = True
                self.counts.refused += aged
                self.counts.shipped += len(part) - aged
                if aged:
                    self._tell(f"the log store dropped {aged} lines as too old or too new")
                self._release(held[: len(part)])
                held = held[len(part) :]
        self._refused(refused)
        self._settle()
        return took

    def _refused(self, said: list[str]) -> None:
        """Keep the first of a pass's refusals, one a stream, and say it once."""
        self.refusal = said[0] if said else None
        if said:
            self._tell(f"the log store refused the lines of {len(said)} streams: {said[0]}")

    def _release(self, lines: list[JournalLine]) -> None:
        """Hold these lines no longer, now that a store has them."""
        gone = {id(line) for line in lines}
        self.pending = [line for line in self.pending if id(line) not in gone]
        self._held = sum(len(line.message) for line in self.pending)

    def _settle(self) -> None:
        """Once nothing read is held, save the cursor, and let go of a save's last refusal,
        since no line waits on it."""
        if not self.pending:
            self.save_refusal = None
        if not self.pending and self._last_read is not None and self._last_read != self._saved:
            self._save(self._last_read)

    def save_held(self) -> None:
        """Save what is held in the bucket, in batches a later send can read whole, and the
        cursor once all is saved. Stops at the first batch the bucket refuses, and once
        `SAVE_BUDGET` has passed, so the rest stays held and the cursor where it was."""
        began = self._monotonic()
        self._save_tried = began
        held = sorted(self.pending, key=lambda line: line.at)
        for part in parts([(stream_of(line), ship_event(line)) for line in held]):
            if self._monotonic() - began >= SAVE_BUDGET:
                return
            name = saved_name(held[0].at)
            try:
                self._bucket.save(name, saved_body(part))
            except Failed as error:
                self.save_refusal = error.args[0]
                self._tell(f"no line saved in the bucket: {self.save_refusal}")
                return
            self.save_refusal = None
            self.counts.saved += len(part)
            self.unsent[name] = ""
            self._release(held[: len(part)])
            held = held[len(part) :]
            self._tell(f"saved {len(part)} lines in the bucket as {name}")
        self._settle()

    def list_saved(self, began: float) -> bool:
        """Read which saved batches are unsent. True where the bucket gave the whole list.

        A refusal is said in the report and does not count as lag, because the check that
        compares the role with the repository pages it. No answer does count, from the
        bucket's last answer, a refusal included.
        """
        self._list_tried = began
        unsent: dict[str, str] = {}
        strange = 0
        token: str | None = None
        try:
            while True:
                if self._monotonic() - began >= RESEND_BUDGET:
                    raise NoAnswer("s3 did not list every saved batch in time")
                found, token = self._bucket.page(token)
                for name, size, tag in found:
                    if saved_time(name) is None or size > SAVED_BYTES:
                        strange += 1
                    elif size:
                        unsent[name] = tag
                if token is None:
                    break
        except Failed as error:
            self._unanswered = isinstance(error, NoAnswer)
            if not self._unanswered:
                self._answered = self._clock()
            self.list_refusal = error.args[0]
            return False
        self.unsent, self.strange = unsent, strange
        self.list_refusal, self._unanswered = None, False
        self._answered = self._clock()
        return True

    def resend(self, began: float) -> None:
        """Send the saved batches, the oldest first, until `RESEND_BUDGET` has passed, the
        shipper is told to stop, or the log store or the bucket gives no answer. The next
        sends start after the last batch that failed, or that the time ran out on before any
        of it was sent, so batches that can never be sent do not hold back the others."""
        self.batch_fault = None
        if self._owed is not None:
            # A batch the list no longer gives with that tag was emptied after all, changed
            # by another VM or deleted, so nothing is owed.
            name, _, tag = self._owed
            if self.unsent.get(name) != tag:
                self._owed = None
            elif not self._write_over(*self._owed):
                return
        failed = self._failed_on
        for name, tag in sorted(self.unsent.items(), key=lambda held: (held[0] <= failed, held)):
            if self._stopping() or self._monotonic() - began >= RESEND_BUDGET:
                return
            if not self._send(name, tag, began):
                return

    def _faulted(self, name: str, said: str) -> None:
        """Say what went wrong with a saved batch, and keep the pass's first for the alarm
        and the last batch's name for the next sends."""
        self._failed_on = name
        self.batch_fault = self.batch_fault or said
        self._tell(said)

    def _write_over(self, name: str, body: bytes, tag: str) -> bool:
        """Replace a batch whose lines were sent with `body`, the lines that were not."""
        self._owed = (name, body, tag)
        try:
            self._bucket.rewrite(name, body, tag)
        except Failed as error:
            self._faulted(name, f"{name} was sent and still reads as unsent: {error.args[0]}")
            return False
        self._owed = None
        if not body:
            self.unsent.pop(name, None)
        return True

    def _send(self, name: str, tag: str, began: float) -> bool:
        """Send one saved batch. False where no other should be tried this time.

        A stream the log store refuses is kept and the rest are sent, so one stream never
        holds the others back.
        """
        try:
            body = self._bucket.read(name)
        except Failed as error:
            # The bucket answers a missing batch with 403, since the role lists its own prefix
            # alone, so a refusal skips this batch and the next list says whether it is gone.
            self._faulted(name, f"{name} was not read: {error.args[0]}")
            return not isinstance(error, NoAnswer)
        if body is None:
            return True
        try:
            held = saved_events(body)
        except ValueError:
            self._faulted(
                name, f"{name} is no batch the shipper wrote, so it stays until it expires"
            )
            return True
        streams: dict[str, list[Filed]] = {}
        for stream, event in held:
            streams.setdefault(stream, []).append((stream, event))
        kept: list[Filed] = []
        taken = aged = 0
        going = True
        # A batch is saved in the order of its times, so each stream of it is in order too.
        for stream, filed in streams.items():
            for part in parts(filed):
                if not going or self._monotonic() - began >= RESEND_BUDGET:
                    going = False
                    break
                try:
                    aged += self._resend(stream, [event for _, event in part])
                except Failed as error:
                    going = not isinstance(error, NoAnswer)
                    self._faulted(
                        name,
                        f"lines of {name} were not sent: {error.args[0]}, for {unit_of(stream)}",
                    )
                    break
                taken += len(part)
                filed = filed[len(part) :]
            kept += filed
        self.counts.refused += aged
        self.counts.resent += taken - aged
        if taken:
            lost = f", and the log store dropped {aged} as too old or too new" if aged else ""
            self._tell(f"sent {taken - aged} lines of {name}, and kept {len(kept)}{lost}")
            return self._write_over(name, saved_body(kept), tag) and going
        # Nothing of it went, so one whose read takes all the time is not the next one tried.
        self._failed_on = name
        return going

    def lag(self, now: dt.datetime) -> dt.timedelta:
        """How long the oldest line read and not yet written has waited."""
        if not self.pending:
            return dt.timedelta(0)
        return max(now - min(line.at for line in self.pending), dt.timedelta(0))

    def saved_lag(self, now: dt.datetime) -> dt.timedelta:
        """How long the oldest line saved in the bucket has waited, or how long the bucket
        has not answered a list, whichever is longer."""
        since = [now, *([self._answered] if self._unanswered else [])]
        since += [at for at in map(saved_time, self.unsent) if at is not None]
        return now - min(since)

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
        """Say the fill, the lag, the rates and the counts, and page once the fill passes
        `SHIP_WARN`, the lag its bound, or the rate `SHIP_PLAN_RATE`.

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
            behind = max(self.lag(now), self.saved_lag(now), self._unread(now, newest))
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
        listed = f", {self.list_refusal}" if self.list_refusal else ""
        self._tell(
            f"fill {fill:.0%} of the journal's {JOURNAL_MAX_USE // 1024**3} GiB, lag "
            f"{lag:.0%} of its {SHIP_LAG_BOUND // dt.timedelta(hours=1)} hour, {measured} "
            f"lines a second "
            f"written to the journal, {rate:.1f} lines a second shipped, "
            f"{counts.shipped} lines shipped, {counts.passed_over} passed over unread, "
            f"{counts.unmeasured} gaps not counted, {counts.suppressed} suppressed, "
            f"{counts.refused} refused by the store, {counts.saved} saved in the bucket, "
            f"{counts.resent} sent from it, {len(self.unsent)} batches there unsent, "
            f"{self.strange} objects that are no batch{listed}"
        )
        if fill >= SHIP_WARN or lag >= 1:
            why = "".join(
                f" {whose}: {said}."
                for whose, said in (
                    ("The log store's last refusal", self.refusal),
                    ("The last fault with a saved batch", self.batch_fault),
                    ("The bucket's last refusal of a save", self.save_refusal),
                    ("The bucket's last refusal of a list", self.list_refusal),
                )
                if said
            )
            if self._unanswered:
                why += (
                    f" The bucket has not answered a list of its saved batches since "
                    f"{self._answered:%Y-%m-%dT%H:%M:%S}Z, which counts as a wait because a "
                    "line there may be waiting."
                )
            self._tell(
                alarm_line(
                    "shipper.behind",
                    f"the host's journal holds {fill:.0%} of its size bound, and the longest "
                    f"wait for the log store is {lag:.0%} of its one-hour bound.{why} At "
                    "100% of the size bound journald removes lines, and the bucket removes a "
                    "saved line after 7 days",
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
        """One pass, as the class says, taking lines for up to `SHIP_EVERY` seconds.

        Told to stop, it starts no save and no send, because the drain that follows saves
        what is held within the time systemd gives a stop.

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
        # A pass that holds all it may reads no further, so it saves without waiting a minute.
        full = not self.room() and self.save_refusal is None
        takes = self.flush()
        self._notify(b"WATCHDOG=1")
        every = 0.0 if full else SAVE_EVERY
        if self.refusal is not None and self.pending and self._due(self._save_tried, every):
            self.save_held()
            self._notify(b"WATCHDOG=1")
        if self._due(self._list_tried, RESEND_EVERY):
            began = self._monotonic()
            if self.list_saved(began) and takes:
                self.resend(began)
            self._notify(b"WATCHDOG=1")
        if self._reported is None or self._monotonic() - self._reported >= REPORT_EVERY:
            self.report()
        self._notify(b"WATCHDOG=1")

    def _due(self, tried: float | None, every: float) -> bool:
        """Whether a save or a send last tried at `tried` is due, which none is in a stop."""
        return not self._stopping() and (tried is None or self._monotonic() - tried >= every)

    def drain(self, lines: Callable[[float], JournalLine | None]) -> None:
        """Take what the journal holds for up to `DRAIN_SECONDS`, until a second passes with
        no line, the reader ends or a pass's worth is held, write it once, and save in the
        bucket what the log store did not take. A reader that ends here is the stop's own
        end, as when its `journalctl` was told to stop too, so it raises nothing."""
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
        if self.pending:
            self.save_held()


def journal_reader(after: str | None, command: tuple[str, ...] = ("journalctl",)):
    """Start reading the whole journal after `after`, and give a function that waits up to
    the seconds given for the next line, `None` where none came, and raises `ShipEnded`
    once the reader has stopped.

    Without `--all`, `journalctl` gives a field of 4,096 bytes or more as `null`, its name
    counted, so a long line would be shipped with no text."""
    import queue

    lines: queue.Queue[JournalLine | ShipEnded] = queue.Queue(maxsize=SHIP_QUEUE)
    args = [*command, "--output=json", "--all", f"--output-fields={SHIP_FIELDS}"]
    args += ["--follow", "--no-tail", "--no-pager"]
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
    bucket: str,
    prefix: str,
    opener: Open = open_url,
    reader: Callable[[str | None], Callable[[float], JournalLine | None]] | None = None,
    stopping: threading.Event | None = None,
) -> None:
    """Ship the journal to `group` until told to stop, which drains up to a pass's worth
    and returns, or until the reader ends, which raises `ShipEnded` and ends the process
    with 1, so its unit pages."""
    if not re.fullmatch(r"/ithildin/[a-z0-9-]{1,20}/host", group):
        raise Failed("ship takes --log-group, the environment's log group /ithildin/<name>/host")
    if not re.fullmatch(r"[a-z]{2}-[a-z]+-[0-9]", region):
        raise Failed("ship takes --region, the environment's region")
    if not re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket):
        raise Failed("ship takes --bucket, the environment's bucket")
    if not re.fullmatch(r"heartbeats/[a-z0-9-]{1,40}/shipper/", prefix):
        raise Failed("ship takes --saved, the prefix heartbeats/<deployment>/shipper/")
    if stopping is None:
        stopping = threading.Event()
        signal.signal(signal.SIGTERM, lambda number, frame: stopping.set())
    none = Credential("", "", "", dt.datetime.now(dt.UTC))
    patient, quick = (Aws(region, none, opener=opener, tries=tries) for tries in (TRIES, 1))
    shipper = Shipper(
        write=ship_writer(Logs(patient, group), SHIP_CREDENTIAL),
        resend=ship_writer(Logs(quick, group), SHIP_CREDENTIAL),
        saved=Saved(
            patient,
            quick,
            bucket,
            prefix,
            lambda: read_credential(SHIP_CREDENTIAL, dt.datetime.now(dt.UTC)),
        ),
        state=SHIP_STATE,
        stopping=stopping.is_set,
    )
    lines = (reader or journal_reader)(shipper.cursor())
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
            "release-replay",
        ),
    )
    parser.add_argument("host", nargs="?", type=Path, help="install: the folder holding host/")
    parser.add_argument("environment", nargs="?", help="install: the environment's folder")
    parser.add_argument("--group", help="abandon: the Auto Scaling group")
    parser.add_argument("--hook", help="abandon: the group's launch hook")
    parser.add_argument("--image", help="layer: the repository the pinned digest is pulled from")
    parser.add_argument("--log-group", help="ship: the environment's log group")
    parser.add_argument("--region", help="ship: the environment's region")
    parser.add_argument("--bucket", help="ship: the environment's bucket")
    parser.add_argument("--saved", help="ship: the prefix refused lines are saved under")
    args = parser.parse_args(argv)
    command = args.command
    try:
        if command == "install":
            if args.host is None or args.environment is None:
                raise Failed("install takes the host folder and the environment")
            install(args.host, args.environment, runner=runner)
            return 0
        if command == "ship":
            ship(
                args.log_group or "",
                args.region or "",
                args.bucket or "",
                args.saved or "",
                opener,
            )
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
        elif command == "release-replay":
            if not write_replay_pin(machine, aws, runner):
                end_night(machine, aws, runner, counts=vm_counts())
        else:
            digest, source, _ = checked(machine, aws, runner)
            # A new VM that cannot install the release it would run never enters service, and
            # neither does one that cannot read the strategies' pin, even where the day's plan
            # already says what this session runs.
            counts = vm_counts()
            try:
                pinned_strategies(machine, aws)
                if counts is not None:
                    install_layer(f"{IMAGE}@{digest}", digest, counts, runner, installs=False)
            except (LayerRefused, StrategiesUnread) as refused:
                # A new VM ends here, and this step's page says why. On a reboot no hook waits.
                # The pin step then refuses the same layer and pages with the step at the broker,
                # and the units halt on a missing answer and page, so this step pages nothing of
                # its own.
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
