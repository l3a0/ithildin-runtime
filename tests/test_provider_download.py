"""The `infra` check tries a refused or dropped provider download again, and nothing else.

Each test runs the script of infra.yml's `Initialise without a backend` step itself, with a
stand-in for `tofu` that prints what OpenTofu 1.13.1 prints, and one for `sleep` that writes
down the wait.
"""

from __future__ import annotations

import re
import subprocess
import textwrap
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parents[1]
WORKFLOW = yaml.safe_load((ROOT / ".github" / "workflows" / "infra.yml").read_text())
STEP = "Initialise without a backend"

INSTALLING = "Error while installing hashicorp/aws v6.73.0:"
QUERY = f"{INSTALLING} could not query provider registry for registry.opentofu.org/hashicorp/aws:"
SIGNATURE = f"{QUERY} failed to retrieve cryptographic signature for provider:"
CHECKSUMS = f"{QUERY} failed to retrieve authentication checksums for provider:"
DISCOVERY = (
    f"{INSTALLING} could not connect to registry.opentofu.org: "
    "failed to request discovery document:"
)
RESET = "read tcp 10.1.0.145:60298->185.199.108.133:443: read: connection reset by peer"

# Each is a download OpenTofu makes one attempt at, whatever its settings say.
ONE_ATTEMPT = {
    # Runs 47468245077 and 51249596392.
    "file-reset": f"{INSTALLING} {RESET}",
    "file-cut-short": f"{INSTALLING} unexpected EOF",
    "stream-reset": f"{INSTALLING} stream error: stream ID 1; INTERNAL_ERROR; received from peer",
    "connection-lost": f"{INSTALLING} http2: client connection lost",
    "signature-reset": f"{SIGNATURE} {RESET}",
    "checksums-stall": f"{CHECKSUMS} context deadline exceeded "
    "(Client.Timeout or context cancellation while reading body)",
    "discovery-refused": f"{DISCOVERY} Get "
    '"https://registry.opentofu.org/.well-known/terraform.json": '
    "dial tcp 104.18.12.7:443: connect: connection refused",
    "discovery-429": f"{DISCOVERY} 429 Too Many Requests",
    "discovery-503": f"{DISCOVERY} 503 Service Unavailable",
}

# Each is an error a second init would not mend, or one OpenTofu has already tried again.
LASTING = {
    "checksum": f"{INSTALLING} archive has incorrect checksum zh:5776e3f3 (expected zh:abb2599a)",
    "lock-file": f"{INSTALLING} the current package for registry.opentofu.org/hashicorp/aws 6.73.0 "
    "doesn't match any of the checksums previously recorded in the dependency lock file",
    "configuration": 'on main.tf line 3: Blocks of type "resorce" are not expected here.',
    "registry-404": f"{QUERY} 404 Not Found",
    "discovery-404": f"{DISCOVERY} 404 Not Found",
    # Runs 46745143770 and 51419153831, with the count the settings give.
    "tried-500": f"{SIGNATURE} request failed after 6 attempts: 500 Internal Server Error returned "
    "from https://github.com/x_SHA256SUMS.sig",
    "tried-reset": f"{CHECKSUMS} request failed after 6 attempts: Get "
    f'"https://github.com/x_SHA256SUMS": {RESET}',
    "tried-file": f"{INSTALLING} github.com: GET https://github.com/x.zip giving up after 6 "
    f'attempt(s): Get "https://github.com/x.zip": {RESET}',
}

TOFU = """#!/bin/bash
echo "$*" >> "$STAND_IN/calls"
n=$(wc -l < "$STAND_IN/calls")
echo "Initializing provider plugins..."
if [ "$n" -le "$FAILURES" ]; then cat "$STAND_IN/error" >&2; exit 1; fi
echo "OpenTofu has been successfully initialized!"
"""


def _bordered(error: str, width: int = 76) -> str:
    """The error as OpenTofu prints it, wrapped inside the border it draws."""
    wrapped = textwrap.wrap(error, width, break_long_words=False, break_on_hyphens=False)
    lines = "".join(f"│ {line}\n" for line in ["Error: Failed to install provider", "", *wrapped])
    return f"╷\n{lines}╵\n"


class Ran:
    def __init__(self, folder: Path, error: str, failures: int, width: int = 76) -> None:
        (folder / "error").write_text(_bordered(error, width))
        for name, text in {
            "tofu": TOFU,
            "sleep": '#!/bin/bash\necho "$1" >> "$STAND_IN/waits"\n',
        }.items():
            (folder / name).write_text(text)
            (folder / name).chmod(0o755)
        (step,) = [s for s in WORKFLOW["jobs"]["validate"]["steps"] if s.get("name") == STEP]
        (folder / "step.sh").write_text(step["run"])
        # The flags GitHub gives a step whose shell is `bash`.
        done = subprocess.run(
            ["bash", "--noprofile", "--norc", "-eo", "pipefail", str(folder / "step.sh")],
            env={
                "PATH": f"{folder}:/usr/bin:/bin",
                "STAND_IN": str(folder),
                "FAILURES": str(failures),
                "RUNNER_TEMP": str(folder),
                "CONFIG": "paper/vm",
            },
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.code, self.out = done.returncode, done.stdout
        self.calls = (folder / "calls").read_text().splitlines()
        waits = folder / "waits"
        self.waits = waits.read_text().split() if waits.exists() else []


def test_a_good_download_runs_init_once(tmp_path) -> None:
    ran = Ran(tmp_path, "", failures=0)
    assert (ran.code, ran.waits) == (0, [])
    assert ran.calls == [
        "-chdir=infra/paper/vm init -input=false -backend=false -lockfile=readonly -no-color"
    ]


# A width of 1 puts each word on a line of its own, so a line break inside any phrase the step
# looks for is covered wherever OpenTofu wraps it.
@pytest.mark.parametrize("width", [76, 1])
@pytest.mark.parametrize("error", ONE_ATTEMPT.values(), ids=ONE_ATTEMPT)
def test_a_download_dropped_once_is_tried_again(tmp_path, error, width) -> None:
    ran = Ran(tmp_path, error, failures=1, width=width)
    assert (ran.code, len(ran.calls), ran.waits) == (0, 2, ["2"])
    assert ran.calls[0] == ran.calls[1]
    # The first error stays in the log beside the run that passed.
    assert _bordered(error, width) in ran.out


def test_a_download_that_keeps_dropping_fails_with_opentofus_error(tmp_path) -> None:
    ran = Ran(tmp_path, ONE_ATTEMPT["file-reset"], failures=99)
    assert (ran.code, len(ran.calls), ran.waits) == (1, 5, ["2", "4", "8", "16"])
    assert ran.out.endswith(_bordered(ONE_ATTEMPT["file-reset"]))


@pytest.mark.parametrize("width", [76, 1])
@pytest.mark.parametrize("error", LASTING.values(), ids=LASTING)
def test_an_error_another_try_cannot_mend_fails_at_once(tmp_path, error, width) -> None:
    ran = Ran(tmp_path, error, failures=1, width=width)
    assert (ran.code, len(ran.calls), ran.waits) == (1, 1, [])
    assert ran.out.endswith(_bordered(error, width))


def test_every_init_has_opentofu_ask_again_for_a_refused_download() -> None:
    names = ("TF_REGISTRY_DISCOVERY_RETRY", "TF_PROVIDER_DOWNLOAD_RETRY")
    assert [WORKFLOW["env"].get(n) for n in names] == ["5", "5"]
    for job in WORKFLOW["jobs"].values():
        for held in (job, *job["steps"]):
            assert not set(names) & set(held.get("env") or {})


def test_only_the_job_with_no_credential_runs_a_tofu_command_again() -> None:
    again = {
        (name, step.get("name"))
        for name, job in WORKFLOW["jobs"].items()
        for step in job["steps"]
        if "tofu " in step.get("run", "")
        and re.search(r"^\s*(for|while|until)\s", step["run"], re.MULTILINE)
    }
    assert again == {("validate", STEP)}
    assert "permissions" not in WORKFLOW["jobs"]["validate"]
    assert WORKFLOW["permissions"] == {"contents": "read"}
