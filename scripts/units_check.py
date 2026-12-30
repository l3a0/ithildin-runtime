"""Run the real unit files under the runner's own systemd, and check how they start and restart.

ci.yml's `units` job runs this as root on GitHub's ubuntu-26.04-arm runner, the
VM's own release, with the runtime image its `image` job built loaded as
`ithildin-runtime:build`. CI runs the release's layer, so the check installs two things.

1. `host/ci/`, the VM's layer, which runtime/units.py writes from the release's `ci` row,
   and the two host scripts, through the provisioning step's own `install`, the one the
   VM's start-up data runs.
2. The release's layer, each container's unit and the code root runs for it, which the
   image carries. CI's VM layer has a stand-in for the pin step,
   `ithildin-pin.service`, which the start command runs first. It reads the layer from
   the pinned image and installs it through the pin step's own `install_layer`.

It uses the standard library alone, as the host does.

It stands in for three things the VM has and the runner lacks.

1. **The provisioning step**, #323's, which writes each component's settings
   file, the host's settings, the pin and whose strategies run. Here they name
   the `ci` row's folder, pipes and lake.
2. **The registry and the pin check.** A local registry holds the image, so each
   unit runs it by digest with `--pull never`, as the VM does.
3. **The time servers and the push topic.** Two stand-in time servers answer
   from the runner's clock on two documentation addresses the runner gives
   itself, and a stand-in push server takes the host's pages over HTTPS, with a
   certificate the runner's own store trusts and the image's does not. So the
   host's `OnFailure` handler is heard, and the forwarder's push is refused,
   which writes its marker.

The supervisor writes a run only on a session day, and stalls an hour after the
close. So the check sets the runner's clock to half an hour after the open of the
latest session on or before today, by the session table in the image, before any
unit starts.

Then it checks, in order, and stops at the first that fails.

0. The morning start starts no unit of the run where the pin step does not pass,
   and pages once through the right unit. A pin step a failed unit it requires
   held back pages through its own handler, naming that unit. One that fails on
   its own pages through its own handler. One whose job the stop cancelled while
   it waited pages nothing. The start pages in none of the three. No release layer is
   installed yet, and `systemctl is-active` prints `failed` for a pin step that failed
   and `inactive` for the supervisor, which has no unit.
1. Every unit starts from its real file: the supervisor, the forwarder, the
   watchdog and, once the supervisor writes the release file, every worker. The
   release's units are the ones the pin step installed from the image, under
   /usr/local/lib/systemd/system, and the installed layer's digest is the pin's.
2. Each container is fenced as runtime/units.py says.
3. Data started and asked both stand-in time servers.
4. The watchdog kills a frozen worker, and its unit restarts it.
5. A worker with a cap of N is crashed N + 1 times. Restart N runs, the crash
   after it fails the unit, and the `OnFailure` handler pages once as it
   restarts and once at its limit. A stop record is written for each stop, root's
   and readable by the worker's group alone. Its other instance runs, so the
   component's restart cap halts nothing.
6. Execution@1, which has no start limit, is crashed until its restart delay
   stops at 30 seconds, and still runs. Each start hands its container the VM,
   its name, its systemd invocation and its restart count, and each crash
   leaves a stop record naming that invocation, which says the container is
   removed. Each start stores its record once it serves the kill switch. The
   starts at 2 and 3 restarts come up trading, and every one past 3 comes up
   halted, the first of them with its page in the journal. A halted start
   that fails pages the step at the broker.
   The owner's step on the VM, `systemctl reset-failed` then `systemctl
   restart`, brings it back trading, and a clean exit by `docker stop` brings
   it back trading with its count one higher.
7. A supervised restart: the supervisor is crashed, its unit restarts it under
   its cap, and the store holds two start records of one boot.
7a. A hung supervisor: its container is frozen with `docker pause`, and its unit stays
    active. A `systemctl start` of the unit changes nothing. A `docker kill --signal KILL`
    of the frozen container ends its unit's process, the unit restarts it under its cap,
    it stores a new start record, and the handler counts the restart within its cap and
    stores no halt. It runs at each count up to the cap, the last a kill at 2 restarts,
    which uses the fourth and last start the unit's limit allows before step 11's
    `reset-failed`.
7b. A supervisor frozen until its heartbeat is stale: its unit stays active past its
    restart delay and the host watchdog's 30 seconds, with no restart, no run's halt, no cap
    record and no page of its unit. Monitoring claims its page for the stale heartbeat once,
    past 60 seconds. Unfrozen, the supervisor beats again and monitoring claims no second
    page. The page is read as its claim in the store, because the image does not trust the
    stand-in push server's certificate, so no push of monitoring's is heard.
8. A worker whose settings are broken ends with 2, is not restarted, and its
   handler pages that it stays down. The forwarder reads that unit's alarm line
   from the journal through its mount and pages it, which the stand-in refuses,
   so its marker names the line's cause. The line's reason is over 60,000
   characters, so it is cut to the longest line the platform writes, and
   `journalctl` leaves out the text of a line that long unless it is asked for whole.
9. systemd kills the host watchdog when it freezes, and its unit restarts it.
10. Each timer starts its own service.
10a. A restart switch off refuses the forwarder's restart, which pages that it stays
    down, and brings execution@2's restart up halted. Each comes back once the switch
    is on and the owner starts it by hand.
11. A `docker stop` of the forwarder restarts it. Then the stop timer's service
    stops every unit, keeps the release file until each has stopped, leaves no
    container and no release file, and pages nothing but the supervisor stopped
    before its run's stop. A morning whose pin step fails starts nothing, with the last
    run's layer still installed, and `systemctl is-active` prints the same two words. The
    stop and the start its page names then run every unit again, those at their cap or down
    included.
12. Alpha's two instances are crashed in turn. One restart below its cap and at it,
    the handler counts them across both and stores no halt. One above, it stores the
    run's halt and the cap's record, and pages that trading halts.
13. The supervisor, whose one instance is the whole component, is crashed until its
    unit stays down. With no instance running the handler stores the run's halt.
14. The supervisor is started again, with step 13's halt taken away. Once it stores its
    start record, a person's `systemctl stop` of it during the session ends it on 7. Its
    unit restarts on 7 only after a SIGTERM from outside systemd, so the handler reads it
    as down, stores the run's halt and a cap record whose last exit is 7, and pages once
    that trading halts.
15. The runner's clock moves to the next session, and the pin's folder says the session runs
    an example strategy bundle, which the image builds from the tests' own example. Every
    unit starts and keeps running, and the day's plan names the bundle. The session before it
    ran the image's strategies, so step 1 finds a plan that names none.
16. The three scripts `ithildin run unhalt` sends the VM, as the image holds them. The first
    names every unit with its restart switch, its state and its count of restarts. The second
    leaves a running supervisor alone, and the third gives every worker a new start and ends
    with 0 once each one has touched its heartbeat file since.

Usage: sudo python3 scripts/units_check.py
"""

from __future__ import annotations

import hashlib
import http.server
import importlib.util
import json
import os
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BUILT = "ithildin-runtime:build"
# The registry, pinned by the digest of its multi-platform index, from Amazon's public copy
# of Docker's official images, since Docker Hub can refuse GitHub's runners (#792). Amazon's
# registry can refuse a runner too, and Google's copy then serves the same digest (#946).
REGISTRY = "public.ecr.aws/docker/library/registry:3@sha256:82f6ff4a7f982960c8aa51617fea3aabc485df6e55cce80d22deb1de36f1bc3c"  # noqa: E501
AMAZON, GOOGLE = "public.ecr.aws/docker/library/", "mirror.gcr.io/library/"
# How Docker words a registry's 429: a limit on the address's data for the month, or on its
# requests a second.
REFUSED = ("Data limit exceeded", "Rate exceeded", "429 Too Many Requests")
REPOSITORY = "localhost:5000/ithildin-runtime"
# The release table's `ci` row asks these two, and the host's pages go to the third.
TIME_SERVERS = ("192.0.2.1", "192.0.2.2")
PUSH = "192.0.2.3"
# A stand-in EC2 instance id, of the form the provisioning step checks.
VM = "i-0123456789abcdef0"
WORKERS = ("data", "alpha", "cost", "risk", "portfolio", "execution", "monitoring")
INSTANCES = (1, 2)
USERS = {
    "supervisor": 60101,
    "data": 60102,
    "alpha": 60103,
    "cost": 60104,
    "risk": 60105,
    "portfolio": 60106,
    "execution": 60107,
    "monitoring": 60108,
    "forwarder": 60109,
}
RUN = Path("/run/ithildin")
STORE = Path("/srv/ithildin/store")
NTP_FROM_1900 = 2_208_988_800


class CheckFailed(Exception):
    pass


def sh(*argv: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    done = subprocess.run(argv, capture_output=True, text=True, check=False)
    if check and done.returncode != 0:
        raise CheckFailed(f"{' '.join(argv)} ended with {done.returncode}: {done.stderr.strip()}")
    return done


def say(line: str) -> None:
    print(line, flush=True)


def wait(what: str, test: Callable[[], bool], seconds: float) -> None:
    ends = time.monotonic() + seconds
    while time.monotonic() < ends:
        if test():
            return
        time.sleep(1)
    raise CheckFailed(f"waited {seconds:g} seconds for {what}")


def state(unit: str) -> dict[str, str]:
    names = ("ActiveState", "SubState", "Result", "NRestarts", "ExecMainStatus", "StartLimitBurst")
    shown = sh("systemctl", "show", unit, *(f"--property={n}" for n in names)).stdout
    return dict(line.split("=", 1) for line in shown.splitlines() if "=" in line)


def active(unit: str) -> bool:
    return sh("systemctl", "is-active", "--quiet", unit, check=False).returncode == 0


def running(container: str) -> bool:
    shown = sh("docker", "inspect", "--format", "{{.State.Running}}", container, check=False)
    return shown.stdout.strip() == "true"


# The stand-ins


def ntp_reply(request: bytes, now: float) -> bytes:
    """A server's answer to `request` at `now`, stratum 2, returning the request's own bytes."""
    seconds = int(now) + NTP_FROM_1900
    fraction = int((now % 1) * 2**32)
    stamp = struct.pack("!II", seconds % 2**32, fraction)
    return (
        bytes([0 << 6 | 4 << 3 | 4, 2, 4, 0xEC])
        + (1).to_bytes(4, "big")
        + (1).to_bytes(4, "big")
        + bytes([192, 0, 2, 9])
        + stamp
        + request[40:48]
        + stamp
        + stamp
    )


class TimeServer(threading.Thread):
    """Answers each NTP request on one address from the runner's clock, and counts who asked."""

    def __init__(self, address: str) -> None:
        super().__init__(daemon=True)
        self.asked: dict[str, int] = {}
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind((address, 123))

    def run(self) -> None:
        while True:
            request, client = self.sock.recvfrom(512)
            if len(request) >= 48:
                self.sock.sendto(ntp_reply(request, time.time()), client)
                self.asked[client[0]] = self.asked.get(client[0], 0) + 1


class PushServer(threading.Thread):
    """Takes each page over HTTPS, and counts each client whose handshake failed."""

    def __init__(self, certificate: Path, key: Path) -> None:
        super().__init__(daemon=True)
        self.pages: list[dict[str, str]] = []
        self.refused: dict[str, int] = {}
        pages, refused = self.pages, self.refused

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                pages.append(
                    {
                        "title": self.headers.get("Title", ""),
                        "body": self.rfile.read(length).decode(errors="replace"),
                    }
                )
                self.send_response(200)
                self.end_headers()

            def log_message(self, *_: object) -> None:
                pass

        class Server(http.server.ThreadingHTTPServer):
            def handle_error(self, request: object, client: tuple[str, int]) -> None:
                refused[client[0]] = refused.get(client[0], 0) + 1

        self.server = Server((PUSH, 443), Handler)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(certificate, key)
        self.server.socket = context.wrap_socket(
            self.server.socket, server_side=True, do_handshake_on_connect=False
        )
        original = self.server.finish_request

        def finish(request: ssl.SSLSocket, client: tuple[str, int]) -> None:
            try:
                request.do_handshake()
            except (ssl.SSLError, OSError):
                refused[client[0]] = refused.get(client[0], 0) + 1
                return
            original(request, client)

        self.server.finish_request = finish  # type: ignore[method-assign]

    def run(self) -> None:
        self.server.serve_forever()


# Setting the runner up as the VM's provisioning step would


def pull_registry() -> str:
    """Pull the registry's image, and return the name it was pulled by.

    A refusal is for this runner's address, so Google's copy is asked rather than Amazon
    again. Any other failure ends the check, and so does a failure of Google's copy.
    """
    asked = sh("docker", "pull", "--quiet", REGISTRY, check=False)
    if asked.returncode == 0:
        return REGISTRY
    if not any(words in asked.stderr for words in REFUSED):
        raise CheckFailed(f"docker pull {REGISTRY} failed: {asked.stderr.strip()}")
    copy = REGISTRY.replace(AMAZON, GOOGLE)
    say(asked.stderr.strip())
    say(f"::warning::Amazon's public registry refused this runner, so {copy} is pulled")
    try:
        sh("docker", "pull", "--quiet", copy)
    except CheckFailed:
        say(f"::error::Amazon's public registry refused this runner, and pulling {copy} failed too")
        raise
    return copy


def registry_release() -> str:
    """Push the built image to a local registry, and return the digest it has there."""
    sh(
        "docker",
        "run",
        "--detach",
        "--name",
        "registry",
        "--publish",
        "127.0.0.1:5000:5000",
        pull_registry(),
    )
    wait(
        "the registry",
        lambda: sh("curl", "-fs", "http://127.0.0.1:5000/v2/", check=False).returncode == 0,
        60,
    )
    sh("docker", "tag", BUILT, f"{REPOSITORY}:ci")
    sh("docker", "push", f"{REPOSITORY}:ci")
    digests = json.loads(
        sh(
            "docker", "image", "inspect", "--format", "{{json .RepoDigests}}", f"{REPOSITORY}:ci"
        ).stdout
    )
    found = [d.split("@", 1)[1] for d in digests if d.startswith(REPOSITORY + "@")]
    if len(found) != 1:
        raise CheckFailed(f"the pushed image has no one digest in {REPOSITORY}: {digests}")
    return found[0]


_MORNING = """
from datetime import UTC, datetime, timedelta
from ithildinruntime.core import load_sessions
table = load_sessions()
today = datetime.now(UTC).date()
days = [d for d in sorted(table.sessions) if WHICH]
day = PICK(days)
print(int((table.sessions[day].open + timedelta(minutes=30)).timestamp()))
"""


def set_clock(following: bool = False) -> None:
    """Move the runner's clock to half an hour after the open of the latest session so far, or
    of the session after the one the clock is in."""
    which, pick = ("d > today", "min") if following else ("d <= today", "max")
    morning = _MORNING.replace("WHICH", which).replace("PICK", pick)
    at = sh("docker", "run", "--rm", "--network", "none", BUILT, "python", "-c", morning).stdout
    # The host's own time service would steer the clock back while the check runs.
    sh("timedatectl", "set-ntp", "false")
    sh("systemctl", "stop", "chrony.service", "systemd-timesyncd.service", check=False)
    sh("date", "--utc", "--set", f"@{int(at)}")
    say(f"the runner's clock now reads {sh('date', '--utc', '--iso-8601=seconds').stdout.strip()}")


def addresses() -> None:
    sh("ip", "link", "add", "ithildin0", "type", "dummy")
    for address in (*TIME_SERVERS, PUSH):
        sh("ip", "address", "add", f"{address}/32", "dev", "ithildin0")
    sh("ip", "link", "set", "ithildin0", "up")


def certificate(folder: Path) -> tuple[Path, Path]:
    """A certificate for the push stand-in, which the runner trusts and the image does not."""
    cert, key = folder / "push.crt", folder / "push.key"
    sh(
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "30",
        "-subj", "/CN=ithildin-ci-push", "-addext", f"subjectAltName=IP:{PUSH}",
        "-keyout", str(key), "-out", str(cert),
    )  # fmt: skip
    shutil.copy(cert, "/usr/local/share/ca-certificates/ithildin-ci-push.crt")
    sh("update-ca-certificates")
    return cert, key


def install() -> None:
    """Install host/ci as the VM's start-up data installs host/shadow, through the same code."""
    spec = importlib.util.spec_from_file_location(
        "ithildin_provision", ROOT / "host" / "ithildin_provision.py"
    )
    assert spec is not None and spec.loader is not None
    provision = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = provision
    spec.loader.exec_module(provision)
    provision.install(ROOT / "host", "ci")


def write(path: Path, text: str, owner: int, mode: int = 0o400) -> None:
    path.write_text(text)
    os.chown(path, owner, owner)
    path.chmod(mode)


def toml(values: dict[str, str]) -> str:
    return "".join(f"{key} = {json.dumps(value)}\n" for key, value in values.items())


# The example bundle tests/support/bundles.py makes, built by the image's own `build_bundle`.
_EXAMPLE = """
import sys, tempfile
from pathlib import Path
from tests.support.bundles import made
sys.stdout.buffer.write(made(Path(tempfile.mkdtemp())))
"""


def example_bundle() -> bytes:
    mount = f"{ROOT / 'tests'}:/checkout/tests:ro"
    run = ("docker", "run", "--rm", "--network", "none", "--env", "PYTHONPATH=/checkout")
    done = sh(*run, "--volume", mount, BUILT, "python", "-c", _EXAMPLE)
    return done.stdout.encode()


def strategies(bundle: bytes | None = None) -> str:
    """Leave the pin step's answer of whose strategies run, the image's or `bundle`'s, and give
    what the day's plan then names."""
    name = "image" if bundle is None else hashlib.sha256(bundle).hexdigest()
    folder = RUN / "pin"
    (folder / "strategies").unlink(missing_ok=True)
    if bundle is not None:
        (folder / name).write_bytes(bundle)
    (folder / "strategies").write_text(name + "\n")
    return name


def worker_settings() -> dict[str, str]:
    return {
        "environment": "ci",
        "mirror": "/var/lib/ithildin/mirror",
        "pin": "/run/ithildin/pin/pin",
        "release_file": "/run/ithildin/release/release",
        "store": "/srv/ithildin/store",
        "pipes": "/srv/ithildin/pipes",
        "lake": "/srv/ithildin/lake",
    }


def provision(release: str) -> None:
    """Write each settings file, the host's settings and the pin, as #323's step would."""
    topic = f"https://{PUSH}/ithildin-ci"
    host = RUN / "host"
    (host / "push_topic").write_text(topic + "\n")
    # The instance id the provisioning step reads from the metadata service, as a stand-in.
    write(host / "instance", VM + "\n", 0)
    (host / "settings.toml").write_text(
        toml({"environment": "ci", "push_topic": str(host / "push_topic")})
    )
    (RUN / "pin" / "pin").write_text(release + "\n")
    strategies()
    for component, uid in USERS.items():
        own = RUN / "own" / component
        if component == "forwarder":
            values = {
                "environment": "ci",
                "push_topic": "/run/ithildin/own/push_topic",
                "state": "/run/ithildin/forwarder",
                "journal": "/run/ithildin/journal",
                "heartbeat": "/run/ithildin/beat/heartbeat",
            }
            write(own / "push_topic", topic + "\n", uid)
        else:
            # The release's layer runs here, so each file says so and names how many
            # execution containers the deployment runs, as the provisioning step writes.
            values = worker_settings() | {"layer": "release", "executions": str(len(INSTANCES))}
            if component != "supervisor":
                values["heartbeat"] = "/run/ithildin/beat/heartbeat"
            if component == "monitoring":
                values |= {
                    "push_topic": "/run/ithildin/own/push_topic",
                    "dead_man": "/run/ithildin/own/dead_man",
                    "state": "/run/ithildin/state",
                    "forwarder_state": "/run/ithildin/forwarder",
                }
                write(own / "push_topic", topic + "\n", uid)
                write(own / "dead_man", f"https://{PUSH}/dead-man\n", uid)
        write(own / "settings.toml", toml(values), uid)
    # Each container's restart switch, on, as the bootstrap writes AWS's. The host reads one at
    # each start, and the supervisor reads them all for its heartbeat.
    for component in USERS:
        flip(component, "on")


def flip(component: str, position: str) -> None:
    """Write `component`'s restart switch, as `ithildin restart` writes AWS's parameter."""
    folder = STORE / "restart"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / component).write_text(position + "\n")
    (folder / component).chmod(0o644)


# The checks


RELEASE_UNITS = Path("/usr/local/lib/systemd/system")
LAYER_DIGEST = Path("/var/lib/ithildin/layer-digest")


PIN_DROP_IN = Path("/run/systemd/system/ithildin-pin.service.d/zz-drill.conf")
DRILL_UNIT = Path("/run/systemd/system/ithildin-drill-false.service")


def _handlers_ended() -> None:
    """Wait until every page of a failure so far has been sent."""
    time.sleep(5)
    wait(
        "every run of the failure handler to end",
        lambda: not sh(
            "systemctl", "list-units", "--all", "--plain", "--no-legend",
            "--state=activating,active", "ithildin-alarm@*",
        ).stdout.strip(),
        120,
    )  # fmt: skip


def _pin_drill(
    drop_in: str, push: PushServer, prints: list[str] | None = None, reset: bool = True
) -> list[dict[str, str]]:
    """Run the start with `drop_in` on the pin step, and give the pages it sent.

    `prints` is what `systemctl is-active` prints for the pin step and the supervisor after
    it, which paper's Startup check drill in docs/what-a-person-runs.md reads. `reset` off
    leaves the units' failures for the next start to clear.
    """
    PIN_DROP_IN.parent.mkdir(parents=True, exist_ok=True)
    PIN_DROP_IN.write_text(drop_in)
    sh("systemctl", "daemon-reload")
    before = len(push.pages)
    try:
        sh("systemctl", "start", "ithildin-start.service")
        if active("ithildin.target"):
            raise CheckFailed("the start started the run though its pin step did not pass")
        if state("ithildin-start.service")["Result"] != "success":
            raise CheckFailed(f"the start failed: {state('ithildin-start.service')}")
        _handlers_ended()
        if prints is not None:
            read = ("systemctl", "is-active", "ithildin-pin.service", "ithildin-supervisor.service")
            printed = sh(*read, check=False).stdout.split()
            if printed != prints:
                raise CheckFailed(f"a pin step that did not pass left the units {printed}")
        return push.pages[before:]
    finally:
        PIN_DROP_IN.unlink(missing_ok=True)
        sh("systemctl", "daemon-reload")
        if reset:
            sh("systemctl", "reset-failed", "ithildin-*", check=False)


def a_pin_step_that_does_not_pass_pages_once(push: PushServer) -> None:
    """Each way the morning's pin step does not pass pages once, through the right unit."""
    pin, start = "ithildin-pin.service", "ithildin-start.service"
    # A unit the pin step requires fails: the pin step's handler pages and names it.
    DRILL_UNIT.write_text("[Service]\nType=oneshot\nExecStart=/bin/false\n")
    try:
        got = _pin_drill(f"[Unit]\nRequires={DRILL_UNIT.name}\nAfter={DRILL_UNIT.name}\n", push)
    finally:
        DRILL_UNIT.unlink(missing_ok=True)
        sh("systemctl", "daemon-reload")
    blocked = [p for p in got if f"{pin} did not start" in p["title"]]
    if len(blocked) != 1 or DRILL_UNIT.name not in blocked[0]["body"]:
        raise CheckFailed(f"a pin step a failed unit held back paged {got}")
    if any(start in p["title"] for p in got):
        raise CheckFailed(f"the start paged too: {got}")
    # The pin step runs and fails: its own handler pages, and the start does not. No release
    # layer is installed yet, as on a VM that has run no session, so the supervisor has no unit.
    loaded = state_of("ithildin-supervisor.service", "LoadState")
    if loaded != "not-found":
        raise CheckFailed(f"the supervisor's unit is {loaded} before any layer is installed")
    got = _pin_drill("[Service]\nExecStartPre=/bin/false\n", push, ["failed", "inactive"])
    if [p["title"] for p in got if pin in p["title"]] != [
        f"ithildin ci: {pin} failed and stays down"
    ] or any(start in p["title"] for p in got):
        raise CheckFailed(f"a pin step that failed paged {got}")
    # The stop cancels a pin job still waiting on a unit it requires: the stop's doing,
    # which pages nothing. A stop that ends a pin step's own running process is not this
    # case: systemd reads that as a failure by signal, and the pin step's handler pages.
    DRILL_UNIT.write_text("[Service]\nType=oneshot\nExecStart=/bin/sleep 300\n")
    PIN_DROP_IN.parent.mkdir(parents=True, exist_ok=True)
    PIN_DROP_IN.write_text(f"[Unit]\nRequires={DRILL_UNIT.name}\nAfter={DRILL_UNIT.name}\n")
    sh("systemctl", "daemon-reload")
    before = len(push.pages)
    try:
        sh("systemctl", "start", "--no-block", start)
        wait(
            "the pin step's job to wait",
            lambda: state(DRILL_UNIT.name)["ActiveState"] == "activating",
            60,
        )
        sh("systemctl", "start", "ithildin-stop.service", check=False)
        wait("the start to end", lambda: state(start)["ActiveState"] in ("inactive", "failed"), 120)
        if state(start)["Result"] != "success":
            raise CheckFailed(f"the stop's cancel failed the start: {state(start)}")
        time.sleep(10)
        if push.pages[before:]:
            raise CheckFailed(f"the stop's cancel paged: {push.pages[before:]}")
    finally:
        sh("systemctl", "stop", DRILL_UNIT.name, check=False)
        PIN_DROP_IN.unlink(missing_ok=True)
        DRILL_UNIT.unlink(missing_ok=True)
        sh("systemctl", "daemon-reload")
        sh("systemctl", "reset-failed", "ithildin-*", check=False)
    say("0. a pin step held back, failed or cancelled by the stop pages once, through its unit")


def every_unit_starts(release: str) -> None:
    sh("systemctl", "start", "ithildin-start.service")
    if not active("ithildin-pin.service"):
        pin = state("ithildin-pin.service")
        raise CheckFailed(f"the pin step's stand-in did not finish: {pin}")
    installed = LAYER_DIGEST.read_text().strip() if LAYER_DIGEST.exists() else None
    if installed != release:
        raise CheckFailed(f"the installed layer is {installed}, and the pin names {release}")
    for unit in ("ithildin-supervisor.service", "ithildin-forwarder.service"):
        path = sh("systemctl", "show", "--property=FragmentPath", "--value", unit).stdout.strip()
        if Path(path).parent != RELEASE_UNITS:
            raise CheckFailed(f"{unit} runs from {path}, not the release's layer")
    wait("the supervisor's release file", lambda: (RUN / "release" / "release").exists(), 120)
    units = [
        "ithildin-supervisor.service",
        "ithildin-forwarder.service",
        "ithildin-watchdog.service",
        *(f"ithildin-{c}@{n}.service" for c in WORKERS for n in INSTANCES),
    ]
    wait("every unit to be active", lambda: all(active(u) for u in units), 120)
    wait(
        "every container to run",
        lambda: all(
            running(u.removesuffix(".service").replace("@", "-"))
            for u in units
            if "watchdog" not in u
        ),
        120,
    )
    the_plan_names(None)
    say(f"1. every unit started from its real file: {len(units)} units")


def the_plan_names(bundle: str | None) -> None:
    """The run's plan is of the format that names no bundle, or names `bundle`."""
    plan = json.loads((STORE / "runs" / "ci" / the_run() / "plan.json").read_text())
    want = (2, None) if bundle is None else (3, bundle)
    if (plan["format"], plan.get("bundle")) != want:
        raise CheckFailed(f"the plan of {the_run()} is of format {plan['format']}, not {want[0]}")


def fenced() -> None:
    names = [
        "ithildin-supervisor",
        "ithildin-forwarder",
        *(f"ithildin-{c}-{n}" for c in WORKERS for n in INSTANCES),
    ]
    for name in names:
        component = (
            name.removeprefix("ithildin-").rsplit("-", 1)[0]
            if name[-1].isdigit()
            else name.removeprefix("ithildin-")
        )
        got = json.loads(sh("docker", "inspect", name).stdout)[0]
        config, host = got["Config"], got["HostConfig"]
        uid = USERS[component]
        problems = []
        if config["User"] != f"{uid}:{uid}":
            problems.append(f"user {config['User']}")
        if host["CapDrop"] != ["ALL"] or host.get("CapAdd"):
            problems.append(f"capabilities {host['CapDrop']} {host.get('CapAdd')}")
        if not host["ReadonlyRootfs"] or host["Privileged"]:
            problems.append("a writable root or privileged")
        if "no-new-privileges" not in (host.get("SecurityOpt") or []):
            problems.append("privileges may be gained")
        if host["NetworkMode"] != "bridge" or host["PidMode"] or host["IpcMode"] != "private":
            problems.append(f"shares {host['NetworkMode']} {host['PidMode']} {host['IpcMode']}")
        if host["LogConfig"]["Type"] != "none" or not host.get("Init"):
            problems.append("a log driver, or no init")
        for mount in got["Mounts"]:
            source = mount["Source"]
            if (
                source.startswith("/run/ithildin/own/")
                and source != f"/run/ithildin/own/{component}"
            ):
                problems.append(f"mounts another's directory {source}")
            if source.startswith("/run/ithildin/own/") and mount["RW"]:
                problems.append(f"writes its own credential directory {source}")
        if problems:
            raise CheckFailed(f"{name} is not fenced: {problems}")
    say(f"2. every container is fenced: {len(names)} containers")


def ip_of(container: str) -> str:
    each = "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}"
    return sh("docker", "inspect", "--format", each, container).stdout.strip()


def data_asks_the_time(servers: list[TimeServer]) -> None:
    data = [ip_of(f"ithildin-data-{n}") for n in INSTANCES]
    wait(
        "both data instances to ask both stand-in time servers",
        lambda: all(server.asked.get(ip, 0) > 0 for server in servers for ip in data),
        90,
    )
    said = sh("journalctl", "--unit=ithildin-data@*", "--no-pager", "--output=cat").stdout
    if "no time server" in said:
        raise CheckFailed("data says no time server was asked")
    say(f"3. data started and asked both stand-in time servers: {[s.asked for s in servers]}")


def watchdog_kills_a_frozen_worker() -> None:
    unit, container = "ithildin-risk@1.service", "ithildin-risk-1"
    sh("docker", "pause", container)
    wait("the watchdog to kill the frozen risk@1", lambda: state(unit)["NRestarts"] == "1", 90)
    wait("risk@1 to run again", lambda: active(unit) and running(container), 60)
    said = sh("journalctl", "--unit=ithildin-watchdog.service", "--no-pager", "--output=cat").stdout
    if f"killed {container}" not in said:
        raise CheckFailed("the watchdog's journal names no kill of the frozen container")
    say("4. the watchdog killed a frozen worker, and its unit restarted it")


def crash(container: str) -> None:
    wait(f"{container} to run", lambda: running(container), 90)
    sh("docker", "kill", "--signal", "KILL", container)


def stop_records(unit: str) -> list[dict[str, object]]:
    folder = RUN / "stops" / unit.removesuffix(".service")
    return [json.loads(path.read_text()) for path in sorted(folder.glob("*.json"))]


def cap_fails_the_unit(push: PushServer) -> None:
    unit, container, cap = "ithildin-alpha@1.service", "ithildin-alpha-1", 3
    for crashed in range(1, cap + 2):
        crash(container)
        if crashed <= cap:
            wait(
                f"restart {crashed} of alpha@1",
                lambda n=crashed: state(unit)["NRestarts"] == str(n) and active(unit),
                90,
            )
        else:
            wait(
                "alpha@1 to reach its start limit",
                # systemd 259 keeps the last exit's result on a restart the limit refused.
                lambda: state(unit)["ActiveState"] == "failed",
                90,
            )
    got = state(unit)
    said = sh("journalctl", f"--unit={unit}", "--no-pager", "--output=cat").stdout
    # systemd 259 counts the restart the limit refused, so the count reads cap + 1.
    if got["NRestarts"] != str(cap + 1) or "Start request repeated too quickly" not in said:
        raise CheckFailed(f"alpha@1 after {cap + 1} crashes failed short of its limit: {got}")
    wait(
        "the OnFailure handler's page that alpha@1 reached its start limit",
        lambda: any(unit in p["title"] and "start limit" in p["title"] for p in push.pages),
        60,
    )
    # One page as it restarts, held while it goes on restarting, and one at the limit.
    titles = [p["title"].removeprefix(f"ithildin ci: {unit} ") for p in push.pages]
    titles = [t for t, p in zip(titles, push.pages, strict=True) if unit in p["title"]]
    if titles != ["failed and restarts", "reached its start limit"]:
        raise CheckFailed(
            f"alpha@1's pages are not one as it restarts and one at its limit: {titles}"
        )
    # alpha@2 runs, so the component's count across both stops at alpha@1's own limit.
    counted(f"alpha's instances ran {cap} restarts, within its cap of {cap}", 0)
    if halt_of().exists():
        raise CheckFailed("one instance at its own limit, with the other running, halted the run")
    records = stop_records(unit)
    if len(records) < cap + 1 or any(r["exit_status"] != "137" for r in records[-cap - 1 :]):
        raise CheckFailed(f"alpha@1's stop records do not show {cap + 1} kills: {records}")
    folder = RUN / "stops" / "ithildin-alpha@1"
    for path in folder.glob("*.json"):
        got = path.stat()
        if (got.st_uid, got.st_gid, got.st_mode & 0o777) != (0, USERS["alpha"], 0o640):
            raise CheckFailed(f"{path} is not root's, readable by alpha's group alone: {got}")
    say(f"5. restart {cap} of alpha@1 ran, crash {cap + 1} failed it, and its handler paged twice")


def a_switch_off_takes_no_restart(push: PushServer) -> None:
    """#651's rules 1 and 6 under real systemd: a switch off refuses a restart.

    1. The forwarder, whose class is other, is killed with its switch off. Its
       restart ends with 8, systemd restarts it no further, and the handler pages
       that it stays down, saying that turning the switch on restarts nothing. The
       owner's start by hand, with the switch back on, brings it back.
    2. Execution@2 is killed with its switch off. It restarts, comes up halted with
       its switch named, and still serves the kill switch, which its record says.
       The owner's step on the VM, with the switch back on, brings it back trading.
    """
    unit, container = "ithildin-forwarder.service", "ithildin-forwarder"
    flip("forwarder", "off")
    crash(container)
    wait(
        "the forwarder to stay down with its switch off",
        lambda: state(unit)["ActiveState"] == "failed" and state(unit)["ExecMainStatus"] == "8",
        90,
    )
    wait(
        "the page that the forwarder stays down because its switch refused a restart",
        lambda: any(
            unit in p["title"]
            and "stays down" in p["title"]
            and "Turning the switch on restarts nothing" in p["body"]
            for p in push.pages
        ),
        60,
    )
    flip("forwarder", "on")
    sh("systemctl", "reset-failed", unit)
    sh("systemctl", "start", unit)
    wait("the forwarder to run again", lambda: active(unit) and running(container), 90)
    unit, container = "ithildin-execution@2.service", "ithildin-execution-2"
    known = len(starts_of(container))
    flip("execution", "off")
    crash(container)
    record = next_start(container, known)
    halted = str(record.get("halted") or "")
    if "restart switch is off" not in halted or record.get("count") != 1:
        raise CheckFailed(f"execution@2 restarted with its switch off and recorded {record}")
    flip("execution", "on")
    sh("systemctl", "reset-failed", unit)
    sh("systemctl", "restart", unit)
    record = next_start(container, known + 1)
    if record.get("halted") is not None or record.get("count") != 0:
        raise CheckFailed(f"execution@2 after the owner's step recorded {record}")
    say(
        "10a. the forwarder killed with its switch off stayed down and paged, and execution@2 "
        "killed with its switch off came up halted, each back once the switch was on again"
    )


def handler_said() -> str:
    """What every run of the host's failure handler wrote to the journal."""
    return sh("journalctl", "--unit=ithildin-alarm@*", "--no-pager", "--output=cat").stdout


def counted(line: str, after: int) -> None:
    """Wait for the failure handler to log `line` past the first `after` characters of its
    journal, then for every run of it to end, so a halt it would store is stored."""
    wait(f"the handler to say {line!r}", lambda: line in handler_said()[after:], 120)

    def ended() -> bool:
        listed = sh(
            "systemctl",
            "list-units",
            "--all",
            "--plain",
            "--no-legend",
            "--state=activating,active",
            "ithildin-alarm@*",
        )
        return not listed.stdout.strip()

    wait("every run of the failure handler to end", ended, 600)


def restarts(n: int) -> str:
    return f"{n} restart" if n == 1 else f"{n} restarts"


def the_run() -> str:
    return (RUN / "release" / "release").read_text().split("\n")[1]


def halt_of() -> Path:
    return STORE / "runs" / "ci" / the_run() / "halt.json"


def cap_record(component: str) -> Path:
    return STORE / "runs" / "ci" / the_run() / "caps" / f"{component}.json"


def a_component_past_its_cap_halts_the_run(push: PushServer) -> None:
    cap, units_ = 3, ("ithildin-alpha@1.service", "ithildin-alpha@2.service")
    if any(state(u)["NRestarts"] != "0" for u in units_) or halt_of().exists():
        raise CheckFailed("alpha's count or the run's halt was not clear before the check")
    for crashed in range(1, cap + 2):
        container = f"ithildin-alpha-{2 - crashed % 2}"
        before = len(handler_said())
        crash(container)
        if crashed <= cap:
            counted(f"alpha's instances ran {restarts(crashed)}, within its cap of {cap}", before)
            if halt_of().exists():
                raise CheckFailed(f"{crashed} restarts across alpha's instances halted the run")
    wait("the run's halt", halt_of().exists, 120)
    record = json.loads(cap_record("alpha").read_text())
    if (record["component"], record["count"], record["cap"]) != ("alpha", cap + 1, cap):
        raise CheckFailed(f"alpha's cap record does not name {cap + 1} restarts: {record}")
    halt = json.loads(halt_of().read_text())
    if not halt["reason"].startswith("alpha reached its restart cap"):
        raise CheckFailed(f"the run's halt does not name alpha's cap: {halt}")
    title = "ithildin ci: alpha reached its restart cap, and trading halts"
    wait("the cap's page", lambda: any(p["title"] == title for p in push.pages), 60)
    if [p["title"] for p in push.pages].count(title) != 1:
        raise CheckFailed("the cap paged more than once")
    say(f"12. {cap} restarts across alpha's instances halted nothing, and {cap + 1} halted the run")


def the_supervisor_down_halts_the_run() -> None:
    # The run's halt of step 12 is taken away, so this step shows the supervisor's own.
    halt_of().unlink()
    cap_record("alpha").unlink()
    unit, container = "ithildin-supervisor.service", "ithildin-supervisor"
    for _ in range(5):
        if state(unit)["ActiveState"] == "failed":
            break
        crash(container)
        wait(
            "the supervisor to restart or stay down",
            lambda: state(unit)["SubState"] != "running" or not running(container),
            60,
        )
        wait(
            "the supervisor to run again or stay down",
            lambda: running(container) or state(unit)["ActiveState"] == "failed",
            90,
        )
    if state(unit)["ActiveState"] != "failed":
        raise CheckFailed(f"the supervisor did not stay down: {state(unit)}")
    wait("the run's halt with the supervisor down", halt_of().exists, 120)
    record = json.loads(cap_record("supervisor").read_text())
    if record["running"] != 0 or record["instances"] != 1:
        raise CheckFailed(f"the supervisor's cap record does not say none runs: {record}")
    say("13. the supervisor's unit stayed down, and the handler halted the run")


def a_persons_stop_of_the_supervisor_halts_the_run(push: PushServer) -> None:
    paged = "paged: ithildin ci: supervisor reached its restart cap, and trading halts"
    # Step 13's run of the handler ends first, so its page is counted before this step's.
    counted(paged, 0)
    # Step 13's halt, its cap record and the record that holds back a second halt in this
    # run are taken away, so this step shows the stop's own.
    for path in (
        halt_of(),
        cap_record("supervisor"),
        RUN / "host" / "alarms" / "cap-supervisor.json",
    ):
        if not path.exists():
            raise CheckFailed(f"step 13 left no {path}")
        path.unlink()
    unit, container = "ithildin-supervisor.service", "ithildin-supervisor"
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    starts = STORE / "runs" / "ci" / the_run() / "starts" / boot
    known = len(list(starts.glob("*.json")))
    sh("systemctl", "reset-failed", unit)
    sh("systemctl", "start", unit)
    # The supervisor sets its SIGTERM handling before it records its start, so a stop sent
    # once the new record is stored ends it on 7 rather than by the signal's default.
    wait(
        "the restarted supervisor's start record",
        lambda: len(list(starts.glob("*.json"))) > known and active(unit) and running(container),
        90,
    )
    # The handler names the run from this boot's release file, and counts only while the
    # session's target is active.
    if not active("ithildin.target") or not (RUN / "release" / "release").exists():
        raise CheckFailed("the session's target or this boot's release file is gone")
    before, said = len(push.pages), len(handler_said())
    # A person's stop: systemd's own SIGTERM, which ends the supervisor on 7.
    sh("systemctl", "stop", unit)
    got = state(unit)
    if (got["ActiveState"], got["ExecMainStatus"]) != ("failed", "7"):
        raise CheckFailed(f"a person's stop did not end the supervisor on 7: {got}")
    wait("the run's halt after a person's stop", halt_of().exists, 120)
    record = json.loads(cap_record("supervisor").read_text())
    if record["running"] != 0 or not record["last_exit"].endswith("status 7"):
        raise CheckFailed(f"the supervisor's cap record does not name its stop on 7: {record}")
    halt = json.loads(halt_of().read_text())
    if not halt["reason"].startswith("supervisor reached its restart cap"):
        raise CheckFailed(f"the run's halt does not name the supervisor's cap: {halt}")
    title = "ithildin ci: supervisor reached its restart cap, and trading halts"
    wait("the cap's page", lambda: any(p["title"] == title for p in push.pages[before:]), 60)
    counted(paged, said)
    if [p["title"] for p in push.pages[before:]].count(title) != 1:
        raise CheckFailed("a person's stop of the supervisor paged its cap more than once")
    say("14. a person's stop of the supervisor ended it on 7, and the handler halted the run")


def runner_facts(container: str) -> dict[str, str]:
    """The four facts of its runner the unit handed `container`, by their variables' names."""
    names = ("ITHILDIN_VM", "ITHILDIN_CONTAINER", "INVOCATION_ID", "ITHILDIN_RESTARTS")
    env = json.loads(sh("docker", "inspect", container).stdout)[0]["Config"]["Env"] or []
    pairs = dict(line.split("=", 1) for line in env if "=" in line)
    return {name: pairs.get(name, "") for name in names}


# The supervisor's restart cap, from runtime/units.py's RESTARTS.
SUPERVISOR_CAP = 3

# How old the supervisor's newest heartbeat may be before monitoring pages, and the seconds
# between monitoring's looks at it, from monitoring/watch.py.
STALE_AFTER = 60.0
WATCH_EVERY = 10.0

# The restarts of one execution instance past which its start comes up halted, from
# runtime/units.py.
HALTED_PAST = 3
# Its maximum restart delay, in seconds, from runtime/units.py.
MAX_DELAY = 30.0
_SPAN = {"us": 1e-6, "ms": 1e-3, "s": 1.0, "min": 60.0, "h": 3600.0}


def seconds_of(span: str) -> float:
    """A span as systemd prints one, such as `6.694s` or `1min 30s`, in seconds."""
    total = 0.0
    for part in span.split():
        number = part.rstrip("abcdefghijklmnopqrstuvwxyz")
        unit = part[len(number) :]
        if not number or unit not in _SPAN:
            raise CheckFailed(f"systemd gave a span this does not read: {span!r}")
        total += float(number) * _SPAN[unit]
    return total


def starts_of(container: str) -> list[dict[str, object]]:
    """The records of each start of `container` in the run, oldest first."""
    folder = STORE / "runs" / "ci" / the_run() / "execution" / "instances" / container / "starts"
    return [json.loads(path.read_text()) for path in sorted(folder.glob("*.json"))]


def next_start(container: str, known: int) -> dict[str, object]:
    """The record of the start after the `known` ones, once that start serves the kill switch."""
    wait(
        f"start {known + 1} of {container} to record itself",
        lambda: len(starts_of(container)) > known,
        120,
    )
    return starts_of(container)[known]


def execution_halts_past_its_restarts(push: PushServer) -> None:
    """Rules 6 and 7 of #649, and rule 8's 30-second delay, under real systemd, on execution@1.

    1. Crashes 1 to 4: each start is handed its runner, the starts one below the
       written number and at it come up trading, and the start after crash 4 comes
       up halted, pages, and serves the kill switch, which its record says.
    2. Its unit keeps restarting it, and the delay grows to 30 seconds and no more.
    3. A halted start that fails pages the step at the broker.
    4. The owner's step on the VM brings it back trading.
    5. A clean exit brings it back trading with its count one higher.

    It also reads how systemd prints the interval of a unit with no start limit, which
    the handler tells from a limit of a day.
    """
    unit, container = "ithildin-execution@1.service", "ithildin-execution-1"
    known = 0
    delays: list[float] = []
    crashed = 0
    while True:
        wait(f"{container} to run", lambda: running(container), 120)
        facts = runner_facts(container)
        expected = {
            "ITHILDIN_VM": VM,
            "ITHILDIN_CONTAINER": container,
            "ITHILDIN_RESTARTS": str(crashed),
        }
        if any(facts[name] != value for name, value in expected.items()):
            raise CheckFailed(f"{container} was handed the wrong runner: {facts}")
        invocation = facts["INVOCATION_ID"]
        if len(invocation) != 32 or invocation != state_of(unit, "InvocationID"):
            raise CheckFailed(f"{container}'s invocation is not its unit's: {facts}")
        record = next_start(container, known)
        known += 1
        halted = crashed > HALTED_PAST
        if record.get("count") != crashed or (record.get("halted") is not None) is not halted:
            raise CheckFailed(f"start {crashed} of {container} recorded {record}")
        if record.get("unit_time") is not True:
            raise CheckFailed(f"start {crashed} of {container} was handed no start time: {record}")
        say(
            f"   start after {restarts(crashed)}: {'halted' if halted else 'trading'}, serving "
            f"the kill switch from {record['started_at']} at {record['serving_at']}"
        )
        if halted and crashed == HALTED_PAST + 1:
            wait(
                f"{container}'s halted page in its journal",
                lambda: all(
                    words in sh("journalctl", f"--unit={unit}", "--no-pager", check=False).stdout
                    for words in ("command.execution-halted", "came up halted")
                ),
                30,
            )
        if crashed > HALTED_PAST and delays and delays[-1] >= MAX_DELAY:
            break
        if crashed > 12:
            raise CheckFailed(f"execution@1's delay never reached {MAX_DELAY:g}s: {delays}")
        crash(container)
        crashed += 1
        wait(
            f"restart {crashed} of execution@1",
            lambda n=crashed: state(unit)["NRestarts"] == str(n),
            120,
        )
        if state(unit)["ActiveState"] == "failed":
            raise CheckFailed(f"execution@1 failed after {crashed} crashes")
        # The stop's record is written by the unit's ExecStopPost, which has run once
        # systemd counts the restart.
        records = [r for r in stop_records(unit) if r.get("invocation") == invocation]
        if len(records) != 1 or records[0].get("removed") is not True:
            raise CheckFailed(
                f"execution@1's stop of {invocation} left no removed record: {records}"
            )
        delays.append(seconds_of(state_of(unit, "RestartUSecNext")))
    # The handler reads "0" as no start limit, whatever burst systemd gives beside it.
    limits = {u: state_of(u, "StartLimitIntervalUSec") for u in (unit, "ithildin-alpha@1.service")}
    if limits != {unit: "0", "ithildin-alpha@1.service": "1d"}:
        raise CheckFailed(f"systemd gives start limits the handler would misread: {limits}")
    if max(delays) > MAX_DELAY or delays != sorted(delays):
        raise CheckFailed(f"execution@1's delays did not grow to {MAX_DELAY:g}s and stop: {delays}")
    say(f"   the delay after each restart grew to {MAX_DELAY:g}s and stopped: {delays}")
    # A halted start that fails pages the step at the broker, which caps.toml words for ci.
    console = host_caps()["console"]
    wait(
        "the page that a halted start failed, naming the step at the broker",
        lambda: any(
            "ithildin-execution@1.service" in p["title"]
            and f"past its limit of {HALTED_PAST} restarts" in p["body"]
            and p["body"].endswith(f"{console}.")
            for p in push.pages
        ),
        120,
    )
    # The owner's step on the VM, which the halted page gives.
    sh("systemctl", "reset-failed", unit)
    sh("systemctl", "restart", unit)
    record = next_start(container, known)
    known += 1
    if record.get("halted") is not None or record.get("count") != 0:
        raise CheckFailed(f"execution@1 after the owner's step recorded {record}")
    # A clean exit restarts it too, and counts.
    sh("docker", "stop", container)
    wait("execution@1's restart after its clean exit", lambda: state(unit)["NRestarts"] == "1", 120)
    record = next_start(container, known)
    if record.get("halted") is not None or record.get("count") != 1:
        raise CheckFailed(f"execution@1 after a clean exit recorded {record}")
    wait("execution@1 to run again", lambda: active(unit) and running(container), 120)
    say(
        f"6. execution@1 came up trading at {restarts(HALTED_PAST)} and halted past it, its "
        f"delay stopped at {MAX_DELAY:g}s, the failed halted start paged the step at the broker, "
        "and the owner's step and a clean exit brought it back trading"
    )


def host_caps() -> dict[str, object]:
    import tomllib

    return tomllib.loads((ROOT / "host" / "ci" / "caps.toml").read_text())


def supervised_restart() -> None:
    unit, container = "ithildin-supervisor.service", "ithildin-supervisor"
    crash(container)
    wait("the supervisor's restart", lambda: state(unit)["NRestarts"] == "1" and active(unit), 90)
    wait(
        "two start records of this boot",
        lambda: any(len(list(p.glob("*.json"))) >= 2 for p in STORE.glob("runs/ci/*/starts/*")),
        90,
    )
    counts = {p.name: len(list(p.glob("*.json"))) for p in STORE.glob("runs/ci/*/starts/*")}
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    if counts.get(boot, 0) < 2:
        raise CheckFailed(f"the start records name no restart on this boot {boot}: {counts}")
    say(f"7. the supervisor restarted under its cap, and its start records name one boot: {counts}")


def paused(container: str) -> bool:
    shown = sh("docker", "inspect", "--format", "{{.State.Paused}}", container, check=False)
    return shown.stdout.strip() == "true"


def a_hung_supervisor_comes_back_with_no_halt() -> None:
    """The step `docs/what-a-person-runs.md` gives for a supervisor that hangs while its
    unit stays active: a start does nothing, and a kill restarts it under its cap.

    It kills the frozen supervisor at each count from the one step 7 leaves up to the cap,
    the last at the count the runbook names as the highest that halts nothing. It shows a
    restart and a start record, and not a fresh heartbeat. A kill past the cap is step 13's,
    which kills the supervisor with the same signal until its unit stays down and the
    handler halts the run."""
    unit, container = "ithildin-supervisor.service", "ithildin-supervisor"
    wait("the supervisor to run", lambda: active(unit) and running(container), 90)
    before = state(unit)["NRestarts"]
    # Step 7 leaves one restart, so the kills come at 1 and at 2, as the runbook says.
    if before != "1" or halt_of().exists():
        raise CheckFailed(f"the supervisor's count or the run's halt was not clear: {before}")
    boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    starts = STORE / "runs" / "ci" / the_run() / "starts" / boot
    for after in range(int(before) + 1, SUPERVISOR_CAP + 1):
        wait("the supervisor to run", lambda: active(unit) and running(container), 90)
        known = len(list(starts.glob("*.json")))
        # A hang: the container's processes stop, and its unit's process, `docker run`,
        # waits on.
        sh("docker", "pause", container)
        wait("the supervisor's container to freeze", lambda: paused(container), 30)
        sh("systemctl", "start", unit)
        # The window in which a start of the active unit would have to show an effect.
        time.sleep(5)
        got = state(unit)
        if (
            got["ActiveState"] != "active"
            or got["NRestarts"] != str(after - 1)
            or not paused(container)
        ):
            raise CheckFailed(f"a start of the hung supervisor's unit changed something: {got}")
        said = len(handler_said())
        sh("docker", "kill", "--signal", "KILL", container)
        wait(
            f"the hung supervisor's restart {after}",
            lambda n=after: (
                state(unit)["NRestarts"] == str(n) and active(unit) and running(container)
            ),
            # The runbook expects the restart within a minute.
            60,
        )
        wait("its new start record", lambda n=known: len(list(starts.glob("*.json"))) > n, 90)
        counted(
            f"supervisor's instances ran {restarts(after)}, within its cap of {SUPERVISOR_CAP}",
            said,
        )
        if halt_of().exists() or cap_record("supervisor").exists():
            raise CheckFailed(f"the kill of a hung supervisor at {after - 1} halted the run")
    killed = ", ".join(str(n) for n in range(int(before), SUPERVISOR_CAP))
    say(
        "7a. a start left the hung supervisor hung, and a kill restarted it with no halt at "
        f"each of {killed} restarts"
    )


def newest_beat() -> str:
    """The UTC time in the key of the supervisor's newest heartbeat, or nothing with none."""
    beats = (STORE / "heartbeats" / "ci" / "supervisor").glob("*.json")
    return max((path.stem for path in beats), default="")


def stale_claims() -> list[str]:
    """The name of each page monitoring claimed in this run for a stale supervisor."""
    pages = STORE / "runs" / "ci" / the_run() / "monitoring" / "pages"
    return sorted(path.parent.name for path in pages.glob("supervisor-stale-*/claim.json"))


def a_frozen_supervisor_pages_once_and_halts_nothing(push: PushServer) -> None:
    """The drill `supervisor-stale` in docs/what-a-person-runs.md, up to its unfreeze.

    Nothing on the host kills a frozen supervisor, since it writes no heartbeat file the
    watchdog reads, and the cap's handler runs only for a unit that fails. So monitoring's
    page is the only one for it, and this shows the page comes and nothing else does."""
    unit, container = "ithildin-supervisor.service", "ithildin-supervisor"
    wait("the supervisor to run", lambda: active(unit) and running(container), 90)
    if halt_of().exists() or cap_record("supervisor").exists():
        raise CheckFailed("the run already held a halt or the supervisor's cap record")
    # Frozen just after a beat, so no beat is caught half stored to land at the unfreeze.
    known = newest_beat()
    wait("the supervisor's next heartbeat", lambda: newest_beat() > known, 60)
    sh("docker", "pause", container)
    wait("the supervisor's container to freeze", lambda: paused(container), 30)
    last, earlier = newest_beat(), stale_claims()
    before, paged, said = state(unit), len(push.pages), len(handler_said())
    page = f"supervisor-stale-{last}"

    def untouched(when: str) -> None:
        got = state(unit)
        if (got["ActiveState"], got["NRestarts"]) != ("active", before["NRestarts"]):
            raise CheckFailed(f"{when} the frozen supervisor's unit did not stay as it was: {got}")
        if halt_of().exists() or cap_record("supervisor").exists():
            raise CheckFailed(f"{when} the frozen supervisor halted the run")
        titles = [p["title"] for p in push.pages[paged:] if unit in p["title"]]
        if titles or unit in handler_said()[said:]:
            raise CheckFailed(f"{when} the host's handler ran for the frozen supervisor: {titles}")

    wait(
        "monitoring's claim on the stale heartbeat",
        lambda: page in stale_claims(),
        STALE_AFTER + 60,
    )
    # The key ends in the beat's own time, so an early page shows here.
    beaten = datetime.strptime(last, "%Y%m%dT%H%M%S.%fZ").replace(tzinfo=UTC)
    quiet = (datetime.now(UTC) - beaten).total_seconds()
    if quiet <= STALE_AFTER:
        raise CheckFailed(f"monitoring paged a heartbeat only {quiet:.0f}s old")
    untouched("once monitoring paged,")
    if not paused(container) or newest_beat() != last:
        raise CheckFailed("the supervisor did not stay frozen until monitoring paged")
    sh("docker", "unpause", container)
    # Its tick is 10 seconds.
    wait("the unfrozen supervisor's heartbeat", lambda: newest_beat() > last, 30)
    # Two more looks at least of each monitoring instance, in which a second page would show.
    time.sleep(3 * WATCH_EVERY)
    untouched("after the unfreeze,")
    if stale_claims() != sorted([*earlier, page]):
        raise CheckFailed(f"the freeze claimed other than its one page: {stale_claims()}")
    say(
        f"7b. a frozen supervisor kept its unit active and halted nothing, monitoring paged it "
        f"once its heartbeat was {quiet:.0f}s old, and its next heartbeat paged no more"
    )


def a_setting_stops_a_worker_and_pages(push: PushServer) -> None:
    unit = "ithildin-cost@2.service"
    settings = RUN / "own" / "cost" / "settings.toml"
    kept = settings.read_text()
    # The refusal names the key no reader knows, so the alarm's reason is as long as the key.
    # Uncut, its line is past journald's split length, and no piece of it would name this cause.
    broken = f'{kept}{"x" * 60_000} = ""\n'
    write(settings, broken, USERS["cost"])
    try:
        sh("systemctl", "restart", unit)
        wait("cost@2 to fail on its setting", lambda: state(unit)["ActiveState"] == "failed", 90)
    finally:
        write(settings, kept, USERS["cost"])
    got = state(unit)
    if got["ExecMainStatus"] != "2" or got["NRestarts"] != "0":
        raise CheckFailed(f"cost@2 on a bad setting should end with 2 and not restart: {got}")
    wait(
        "the OnFailure handler's page that cost@2 failed",
        lambda: any(p["title"] == f"ithildin ci: {unit} failed and stays down" for p in push.pages),
        60,
    )
    marker = RUN / "forwarder" / "refused.json"

    def forwarded() -> bool:
        try:
            return "command.setting:cost" in json.loads(marker.read_text())["cause"]
        except (OSError, ValueError, KeyError):
            return False

    try:
        wait("the forwarder's marker of a refused page of cost@2's alarm line", forwarded, 90)
    except CheckFailed:
        # What the forwarder's own journalctl, the image's, reads of the mounted journal.
        read = sh(
            "docker", "exec", "ithildin-forwarder", "journalctl",
            "--directory=/run/ithildin/journal", "--boot", "--unit=ithildin-cost@2.service",
            "--lines=5", "--no-pager", "--output=cat",
            check=False,
        )  # fmt: skip
        version = sh("docker", "exec", "ithildin-forwarder", "journalctl", "--version", check=False)
        say(f"the image's {version.stdout.splitlines()[:1]} read, ending {read.returncode}:")
        say(read.stdout + read.stderr)
        cursor = RUN / "forwarder" / "cursor"
        say(cursor.read_text()[:300] if cursor.exists() else "no cursor file")
        raise
    forwarder = ip_of("ithildin-forwarder")
    if not push.refused.get(forwarder):
        raise CheckFailed(
            f"the push stand-in saw no refused handshake from the forwarder {forwarder}"
        )
    say(
        "8. a bad setting ended cost@2 with 2 and no restart, its handler paged, and the "
        "forwarder paged its line, whose reason of over 60,000 characters was cut to fit"
    )


UNITS = (
    "ithildin-supervisor.service",
    "ithildin-forwarder.service",
    "ithildin-watchdog.service",
    *(f"ithildin-{c}@{n}.service" for c in WORKERS for n in INSTANCES),
)


def systemd_restarts_a_frozen_watchdog() -> None:
    unit = "ithildin-watchdog.service"
    pid = state_of(unit, "MainPID")
    sh("kill", "-STOP", pid)
    wait(
        "systemd to kill and restart the frozen watchdog",
        lambda: state(unit)["NRestarts"] == "1",
        120,
    )
    wait("the watchdog to run again", lambda: active(unit), 60)
    say("9. systemd killed the frozen watchdog, and its unit restarted it")


def state_of(unit: str, name: str) -> str:
    return sh("systemctl", "show", unit, f"--property={name}", "--value").stdout.strip()


def each_timer_starts_its_own_service() -> None:
    for name in ("start", "stop"):
        triggers = state_of(f"ithildin-{name}.timer", "Triggers")
        if triggers != f"ithildin-{name}.service":
            raise CheckFailed(f"ithildin-{name}.timer triggers {triggers!r}")
    say("10. each timer starts its own service")


def the_stop_leaves_nothing_and_the_next_morning_starts_again(push: PushServer) -> None:
    # A SIGTERM systemd did not send ends the forwarder with 143, a clean end, and its
    # unit restarts it all the same.
    forwarder = "ithildin-forwarder.service"
    restarts = int(state(forwarder)["NRestarts"])
    sh("docker", "stop", "ithildin-forwarder")
    wait(
        "the forwarder's restart after a docker stop",
        lambda: int(state(forwarder)["NRestarts"]) == restarts + 1 and active(forwarder),
        90,
    )
    wait("the forwarder to run again", lambda: running("ithildin-forwarder"), 60)
    before = len(push.pages)
    records = len(stop_records(forwarder))
    release = RUN / "release" / "release"
    stopped = ("inactive", "failed")
    sh("systemctl", "start", "--no-block", "ithildin-stop.service")
    # The release file stays while any unit is still stopping, since the supervisor writes
    # it, and goes once every unit has stopped.
    ends = time.monotonic() + 900
    seen = 0
    while time.monotonic() < ends:
        # The file is read before the states, so a unit seen stopping was stopping when it was.
        kept = release.exists()
        states = [state(u)["ActiveState"] for u in UNITS]
        if any(s == "deactivating" for s in states):
            if not kept:
                raise CheckFailed("the stop removed the release file while units were stopping")
            seen += 1
        if state("ithildin-stop.service")["ActiveState"] in stopped:
            break
        time.sleep(1)
    # The supervisor takes seconds to stop, so the first look alone, taken before the stop
    # service could remove anything, shows no order. A second look a second later does.
    if seen < 2:
        raise CheckFailed(f"{seen} looks saw a unit stopping, too few to check the file's order")
    say(f"   {seen} looks saw a unit stopping with the release file still there")
    got = state("ithildin-stop.service")
    if got["ActiveState"] != "inactive" or got["Result"] != "success":
        raise CheckFailed(f"the stop service did not end cleanly: {got}")
    if not all(state(u)["ActiveState"] in stopped for u in UNITS):
        raise CheckFailed("the stop service ended with units still running")

    def containers() -> list[str]:
        named = sh("docker", "ps", "--all", "--filter", "name=ithildin-", "--format", "{{.Names}}")
        return named.stdout.split()

    try:
        wait("every container to go", lambda: not containers(), 60)
    except CheckFailed:
        raise CheckFailed(f"the stop left containers: {containers()}") from None
    if release.exists():
        raise CheckFailed("the stop left the run's release file")
    if state("ithildin-forwarder.service")["ActiveState"] == "failed":
        raise CheckFailed("the forwarder's unit failed at the stop, which pages each evening")
    # It ended by the stop's signal, 143, which its unit counts as a clean end, in the one
    # record this stop wrote.
    written = stop_records(forwarder)[records:]
    if len(written) != 1:
        raise CheckFailed(f"the stop wrote {len(written)} forwarder stop records")
    (ended,) = written
    if ended["exit_status"] != "143" or ended["result"] != "success":
        raise CheckFailed(f"the forwarder did not end cleanly on the stop's signal: {ended}")
    # A supervisor stopped before its run's stop ends with 7 and pages, as it should.
    others = [p["title"] for p in push.pages[before:] if "ithildin-supervisor" not in p["title"]]
    if others:
        raise CheckFailed(f"the stop paged: {others}")
    # A morning whose pin step fails starts nothing on a VM that keeps the last run's layer.
    # That start clears the failures of alpha@1, which reached its cap, and cost@2, which
    # stayed down. The stop and the start, which its page names, then start the run.
    if state_of("ithildin-supervisor.service", "LoadState") != "loaded":
        raise CheckFailed("the stop left no supervisor unit from the last run's layer")
    # The supervisor's page of the stop just before goes out first, so no page of this start
    # can be taken for it.
    _handlers_ended()
    refused = "[Service]\nExecStartPre=/bin/false\n"
    got = _pin_drill(refused, push, ["failed", "inactive"], reset=False)
    if [p["title"] for p in got] != ["ithildin ci: ithildin-pin.service failed and stays down"]:
        raise CheckFailed(f"a morning whose pin step failed paged {got}")
    if any(active(u) for u in UNITS) or containers():
        raise CheckFailed(f"a morning whose pin step failed started something: {containers()}")
    sh("systemctl", "start", "ithildin-stop.service")
    sh("systemctl", "start", "ithildin-start.service")
    wait("the supervisor's new release file", lambda: (RUN / "release" / "release").exists(), 120)
    wait("every unit to run again", lambda: all(active(u) for u in UNITS), 180)
    say(
        "11. the stop left nothing running, a morning whose pin step failed started nothing, "
        "and the stop and start its page names started every unit again"
    )


def the_next_session_runs_a_bundle() -> None:
    """The next session day, whose pin step answered with a bundle in place of the image's."""
    ran = the_run()
    sh("systemctl", "start", "ithildin-stop.service")
    set_clock(following=True)
    name = strategies(example_bundle())
    sh("systemctl", "start", "ithildin-start.service")
    wait("the next run's release file", lambda: (RUN / "release" / "release").exists(), 120)
    if the_run() <= ran:
        raise CheckFailed(f"the run after {ran} is {the_run()}")
    wait("every unit to run on the bundle", lambda: all(active(u) for u in UNITS), 180)
    # A worker that held other strategies than the plan's would end on its own by now.
    time.sleep(30)
    down = [u for u in UNITS if not active(u) or state(u)["NRestarts"] != "0"]
    if down or halt_of().exists():
        raise CheckFailed(f"the session on a bundle did not keep every unit running: {down}")
    the_plan_names(name)
    say(f"15. the session of {the_run()} ran bundle {name[:12]}, which its plan names")


def the_unhalt_scripts_bring_every_worker_back() -> None:
    """The tool's own text, under real systemd, on units that all run."""
    code = (
        "import json; from ithildinruntime.runtime.ithildin import unhalts as u; "
        "print(json.dumps([u.STATE, u.START, u.RESTART]))"
    )
    run = ("docker", "run", "--rm", "--network", "none", BUILT, "python", "-c", code)
    states, start, restart = json.loads(sh(*run).stdout)
    workers = [f"ithildin-{c}@{n}.service" for c in WORKERS for n in INSTANCES]
    supervisor = "ithildin-supervisor.service"
    rows = {
        line.split()[0]: line.split()[1:] for line in sh("sh", "-c", states).stdout.splitlines()
    }
    if set(rows) != {supervisor, *workers}:
        raise CheckFailed(f"the state script named other units: {rows}")
    if any(row[:2] != ["on", "active"] or not row[2].isdigit() for row in rows.values()):
        raise CheckFailed(f"the state script read a unit otherwise: {rows}")
    before = {u: state_of(u, "InvocationID") for u in rows}
    # Earlier steps crashed some of them, and the restart leaves execution alone past its limit.
    sh("systemctl", "reset-failed", *workers)
    sh("sh", "-c", start)
    began = time.monotonic()
    done = sh("sh", "-c", restart, check=False)
    took = time.monotonic() - began
    if done.returncode != 0:
        raise CheckFailed(f"the restart script ended with {done.returncode}: {done.stdout}")
    after = {u: state_of(u, "InvocationID") for u in rows}
    if after.pop(supervisor) != before.pop(supervisor):
        raise CheckFailed("the start script restarted a supervisor that ran")
    if same := [u for u in after if after[u] == before[u]]:
        raise CheckFailed(f"the restart script left {same} on their old start")
    if down := [u for u in workers if not active(u)]:
        raise CheckFailed(f"the restart script ended with {down} not running")
    say(f"16. the unhalt scripts restarted {len(workers)} workers in {took:.0f} s")


def main() -> int:
    if os.geteuid() != 0:
        raise SystemExit("run it as root, as ci.yml's units job does")
    folder = Path("/tmp/ithildin-units-check")
    folder.mkdir(exist_ok=True)
    release = registry_release()
    say(f"the image is {REPOSITORY}@{release}")
    set_clock()
    addresses()
    servers = [TimeServer(address) for address in TIME_SERVERS]
    for server in servers:
        server.start()
    push = PushServer(*certificate(folder))
    push.start()
    install()
    provision(release)
    checks = [
        lambda: a_pin_step_that_does_not_pass_pages_once(push),
        lambda: every_unit_starts(release),
        fenced,
        lambda: data_asks_the_time(servers),
        watchdog_kills_a_frozen_worker,
        lambda: cap_fails_the_unit(push),
        lambda: execution_halts_past_its_restarts(push),
        supervised_restart,
        a_hung_supervisor_comes_back_with_no_halt,
        lambda: a_frozen_supervisor_pages_once_and_halts_nothing(push),
        lambda: a_setting_stops_a_worker_and_pages(push),
        systemd_restarts_a_frozen_watchdog,
        each_timer_starts_its_own_service,
        lambda: a_switch_off_takes_no_restart(push),
        lambda: the_stop_leaves_nothing_and_the_next_morning_starts_again(push),
        lambda: a_component_past_its_cap_halts_the_run(push),
        the_supervisor_down_halts_the_run,
        lambda: a_persons_stop_of_the_supervisor_halts_the_run(push),
        the_next_session_runs_a_bundle,
        the_unhalt_scripts_bring_every_worker_back,
    ]
    try:
        for check in checks:
            check()
    except CheckFailed as failed:
        say(f"::error::{failed}")
        print(
            sh("journalctl", "--unit=ithildin-*", "--no-pager", "--lines=400", check=False).stdout
        )
        print(f"pages: {push.pages}\nrefused handshakes: {push.refused}")
        return 1
    finally:
        sh("timedatectl", "set-ntp", "true", check=False)
    say(f"every check passed. Pages the handler sent: {[p['title'] for p in push.pages]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
