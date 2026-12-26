"""The `infra` check tries a refused or dropped provider download again, and nothing else.

Each test runs the script of infra.yml's `Initialise without a backend` step itself, with a
stand-in for `tofu` that prints the errors OpenTofu 1.13.1 prints with `-no-color`, and one for
`sleep` that writes down the wait.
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
SIGNED = (
    f"{INSTALLING} the provider is not signed with a valid signing key; "
    "please contact the provider author"
)
DISCOVERY = (
    "Could not resolve provider hashicorp/aws: could not connect to registry.opentofu.org: "
    "failed to request discovery document:"
)
WELL_KNOWN = 'Get "https://registry.opentofu.org/.well-known/terraform.json":'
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
    "discovery-refused": f"{DISCOVERY} {WELL_KNOWN} dial tcp 104.18.12.7:443: connect: "
    "connection refused",
    "discovery-429": f"{DISCOVERY} 429 Too Many Requests",
    "discovery-500": f"{DISCOVERY} 500 Internal Server Error",
    "discovery-503": f"{DISCOVERY} 503 Service Unavailable",
    "discovery-520": f"{DISCOVERY} 520 ",
}

# Each is an error a second init would not mend, or one OpenTofu has already tried again.
LASTING = {
    "checksum": f"{INSTALLING} archive has incorrect checksum zh:5776e3f3 (expected zh:abb2599a)",
    "lock-file": f"{INSTALLING} the current package for registry.opentofu.org/hashicorp/aws 6.73.0 "
    "doesn't match any of the checksums previously recorded in the dependency lock file",
    "configuration": 'on main.tf line 3: Blocks of type "resorce" are not expected here.',
    "signature-404": f"{SIGNATURE} 404 Not Found returned from github.com",
    "signature-cut-short": f"{SIGNED} (error checking signature: unexpected EOF)",
    "signing-key-cut-short": f"{SIGNED} (error decoding signing key: unexpected EOF)",
    "discovery-403": f"{DISCOVERY} 403 Forbidden",
    "discovery-404": 'The host "registry.opentofu.org" given in provider source address '
    '"registry.opentofu.org/hashicorp/aws" does not offer a OpenTofu provider registry.',
    "certificate": f"{DISCOVERY} {WELL_KNOWN} tls: failed to verify certificate: x509: "
    "certificate signed by unknown authority",
    "certificate-expired": f"{DISCOVERY} {WELL_KNOWN} tls: failed to verify certificate: x509: "
    "certificate has expired or is not yet valid",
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
n=$(($(wc -l < "$STAND_IN/calls")))
echo "Initializing provider plugins..."
if [ -f "$STAND_IN/error-$n" ]; then cat "$STAND_IN/error-$n" >&2; exit 1; fi
echo "OpenTofu has been successfully initialized!"
"""
WARNING = "::warning::A provider download failed, so init runs again in {} seconds."


def _step() -> dict:
    (step,) = [s for s in WORKFLOW["jobs"]["validate"]["steps"] if s.get("name") == STEP]
    return step


def _printed(error: str, width: int = 78) -> str:
    """The error as OpenTofu prints it, wrapped to a width and with no colour or border."""
    wrapped = textwrap.wrap(error, width, break_long_words=False, break_on_hyphens=False)
    return "\n".join(["", "Error: Failed to install provider", "", *wrapped, ""])


class Ran:
    """The step's script, run where each error fails one init and the init after them passes."""

    def __init__(self, folder: Path, *errors: str, width: int = 78) -> None:
        for number, error in enumerate(errors, start=1):
            (folder / f"error-{number}").write_text(_printed(error, width))
        for name, text in {
            "tofu": TOFU,
            "sleep": '#!/bin/bash\necho "$1" >> "$STAND_IN/waits"\n',
        }.items():
            (folder / name).write_text(text)
            (folder / name).chmod(0o755)
        (folder / "step.sh").write_text(_step()["run"])
        # The flags GitHub gives a step whose shell is `bash`, which a test below holds.
        done = subprocess.run(
            ["bash", "--noprofile", "--norc", "-eo", "pipefail", str(folder / "step.sh")],
            env={
                "PATH": f"{folder}:/usr/bin:/bin",
                "STAND_IN": str(folder),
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
        # Each repeat leaves one warning on the run, so a mended failure still shows.
        warnings = [line for line in self.out.splitlines() if "::warning::" in line]
        assert warnings == [WARNING.format(wait) for wait in self.waits]


def test_a_failed_init_fails_the_step() -> None:
    # The step pipes init into tee, so only pipefail, which GitHub adds for `bash`, fails it.
    assert WORKFLOW["defaults"]["run"]["shell"] == "bash"
    assert "defaults" not in WORKFLOW["jobs"]["validate"]
    assert set(_step()) == {"name", "run", "env"}


def test_a_good_download_runs_init_once(tmp_path) -> None:
    ran = Ran(tmp_path)
    assert (ran.code, ran.waits) == (0, [])
    assert ran.calls == [
        "-chdir=infra/paper/vm init -input=false -backend=false -lockfile=readonly -no-color"
    ]


# A width of 1 puts each word on a line of its own, so a line break inside any phrase the step
# looks for is covered wherever OpenTofu wraps it.
@pytest.mark.parametrize("width", [78, 1])
@pytest.mark.parametrize("error", ONE_ATTEMPT.values(), ids=ONE_ATTEMPT)
def test_a_download_dropped_once_is_tried_again(tmp_path, error, width) -> None:
    ran = Ran(tmp_path, error, width=width)
    assert (ran.code, len(ran.calls), ran.waits) == (0, 2, ["2"])
    assert ran.calls[0] == ran.calls[1]
    # The first error stays in the log beside the run that passed.
    assert _printed(error, width) in ran.out


def test_a_download_that_keeps_dropping_fails_with_opentofus_error(tmp_path) -> None:
    ran = Ran(tmp_path, *[ONE_ATTEMPT["file-reset"]] * 9)
    assert (ran.code, len(ran.calls), ran.waits) == (1, 5, ["2", "4", "8", "16"])
    assert ran.out.endswith(_printed(ONE_ATTEMPT["file-reset"]))


@pytest.mark.parametrize("width", [78, 1])
@pytest.mark.parametrize("error", LASTING.values(), ids=LASTING)
def test_an_error_another_try_cannot_mend_fails_at_once(tmp_path, error, width) -> None:
    ran = Ran(tmp_path, error, width=width)
    assert (ran.code, len(ran.calls), ran.waits) == (1, 1, [])
    assert ran.out.endswith(_printed(error, width))


def test_a_lasting_error_after_a_dropped_download_fails_at_once(tmp_path) -> None:
    ran = Ran(tmp_path, ONE_ATTEMPT["file-reset"], LASTING["checksum"])
    assert (ran.code, len(ran.calls), ran.waits) == (1, 2, ["2"])
    assert ran.out.endswith(_printed(LASTING["checksum"]))


def test_every_init_has_opentofu_ask_again_for_a_refused_download() -> None:
    names = ("TF_REGISTRY_DISCOVERY_RETRY", "TF_PROVIDER_DOWNLOAD_RETRY")
    assert [WORKFLOW["env"].get(n) for n in names] == ["5", "5"]
    for job in WORKFLOW["jobs"].values():
        for held in (job, *job["steps"]):
            assert not set(names) & set(held.get("env") or {})


def test_only_the_job_with_no_credential_runs_a_tofu_command_again() -> None:
    for name, job in WORKFLOW["jobs"].items():
        ran = []
        for step in job["steps"]:
            script = re.sub(r"^\s*#.*$", "", step.get("run", ""), flags=re.MULTILINE)
            commands = re.findall(r"\btofu\s[^|;&]*?\b(init|plan|apply)\b", script)
            if not commands or (name, step.get("name")) == ("validate", STEP):
                continue
            where = f"{name}: {step['name']}"
            ran += commands
            assert len(ran) == len(set(ran)), where
            assert not re.search(r"\b(for|while|until)\b", script), where
    assert not {"permissions", "environment", "env"} & set(WORKFLOW["jobs"]["validate"])
    assert set(_step()["env"]) == {"CONFIG"}
    assert "secrets." not in yaml.dump([WORKFLOW["env"], WORKFLOW["jobs"]["validate"]])
    assert WORKFLOW["permissions"] == {"contents": "read"}
