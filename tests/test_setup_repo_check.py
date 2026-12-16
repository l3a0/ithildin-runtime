"""`CHECK=1 scripts/setup-repo.sh`: GitHub's settings against the repository's, for #645.

The check reads the ruleset and each environment the script makes, prints one line for each
difference from `.github/rulesets/default.json` and from what the script writes, and exits 1 on
any difference or any read that fails. It writes nothing. Each case runs the whole script with
`CHECK=1` against a stand-in `gh` that answers from a state file and records every call, so a
check that stopped finding a difference, or that wrote, fails a case with no network.
"""

from __future__ import annotations

import copy
import json
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "setup-repo.sh"
RULESET = json.loads((ROOT / ".github" / "rulesets" / "default.json").read_text())
REPO = "o/r"
ENVIRONMENTS = [
    "github-pages",
    "test",
    "shadow",
    "paper",
    "paper-promotion",
    "test-drift",
    "shadow-drift",
    "paper-drift",
    "paper-vm",
]

# The stand-in answers each GET the check makes from state.json, and exits 1 with a 502's body
# for a path the state lists in `fail`, or a 404's for one it does not hold. Every call is
# appended to calls.json, and any call but a GET of these paths exits 9.
FAKE_GH = r"""
import json, sys
from pathlib import Path
here = Path(__file__).parent
state = json.loads((here / "state.json").read_text())
calls = json.loads((here / "calls.json").read_text())
calls.append(sys.argv[1:])
(here / "calls.json").write_text(json.dumps(calls))
args = sys.argv[1:]
if args[0] != "api" or len(args) != 2:
    sys.exit(9)
path = args[1]
if path in state.get("fail", []):
    print(json.dumps({"message": "Failed", "status": "502"}, separators=(",", ":")))
    sys.exit(1)
parts = path.split("/")
if parts[3] == "rulesets":
    if len(parts) == 4:
        print(json.dumps(state["rulesets"]))
        sys.exit(0)
    if parts[4] == "7" and "ruleset" in state:
        print(json.dumps(state["ruleset"]))
        sys.exit(0)
elif parts[3] == "environments" and parts[4] in state["envs"]:
    env = state["envs"][parts[4]]
    if len(parts) == 5:
        print(json.dumps({k: v for k, v in env.items() if k != "policies"}))
        sys.exit(0)
    if parts[5] == "deployment-branch-policies":
        policies = [{"name": n, "type": t} for t, n in env["policies"]]
        print(json.dumps({"total_count": len(policies), "branch_policies": policies}))
        sys.exit(0)
else:
    pass
print(json.dumps({"message": "Not Found", "status": "404"}, separators=(",", ":")))
sys.exit(1)
"""


def _env(**changes: object) -> dict:
    env = {
        "name": "x",
        "can_admins_bypass": True,
        "protection_rules": [{"id": 1, "type": "branch_policy"}],
        "deployment_branch_policy": {"protected_branches": False, "custom_branch_policies": True},
        "policies": [["branch", "main"]],
    }
    env.update(changes)
    return env


def _state() -> dict:
    live = copy.deepcopy(RULESET)
    live.update({"id": 7, "source_type": "Repository", "current_user_can_bypass": "always"})
    return {
        "rulesets": [{"id": 7, "name": RULESET["name"], "source_type": "Repository"}],
        "ruleset": live,
        "envs": {name: _env(name=name) for name in ENVIRONMENTS},
    }


def _check(tmp_path: Path, state: dict) -> tuple[subprocess.CompletedProcess, list]:
    bin_ = tmp_path / "bin"
    bin_.mkdir()
    (bin_ / "state.json").write_text(json.dumps(state))
    (bin_ / "calls.json").write_text("[]")
    (bin_ / "fake_gh.py").write_text(FAKE_GH)
    (bin_ / "gh").write_text(f'#!/bin/bash\nexec python3 {bin_ / "fake_gh.py"} "$@"\n')
    (bin_ / "gh").chmod(0o755)
    done = subprocess.run(
        ["bash", str(SCRIPT), REPO],
        env={"PATH": f"{bin_}:/usr/bin:/bin", "CHECK": "1", "HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        timeout=60,
    )
    return done, json.loads((bin_ / "calls.json").read_text())


def _differences(done: subprocess.CompletedProcess) -> list[str]:
    return [line for line in done.stdout.splitlines() if line.startswith("difference: ")]


def _only_reads(calls: list) -> None:
    # Two words a call: `api` and a path, so no --method, no -f and no --input reached gh.
    assert all(len(call) == 2 and call[0] == "api" for call in calls), calls


def test_settings_that_match_exit_0_and_write_nothing(tmp_path: Path) -> None:
    done, calls = _check(tmp_path, _state())
    assert done.returncode == 0, done
    assert _differences(done) == []
    assert "no difference: ruleset 'Default' and 9 environments match" in done.stdout
    _only_reads(calls)
    # The ruleset, and each environment with its branch policies, all read.
    paths = {call[1] for call in calls}
    assert f"repos/{REPO}/rulesets/7" in paths
    for name in ENVIRONMENTS:
        assert f"repos/{REPO}/environments/{name}" in paths
        assert f"repos/{REPO}/environments/{name}/deployment-branch-policies" in paths


def _bypass_widened(state: dict) -> None:
    state["ruleset"]["bypass_actors"].append(
        {"actor_id": 1, "actor_type": "Integration", "bypass_mode": "always"}
    )


def _bypass_hidden(state: dict) -> None:
    del state["ruleset"]["bypass_actors"]


def _rule_dropped(state: dict) -> None:
    state["ruleset"]["rules"] = [r for r in state["ruleset"]["rules"] if r["type"] != "deletion"]


def _enforcement_off(state: dict) -> None:
    state["ruleset"]["enforcement"] = "disabled"


def _ruleset_gone(state: dict) -> None:
    state["rulesets"] = []


def _ruleset_unread(state: dict) -> None:
    state["fail"] = [f"repos/{REPO}/rulesets/7"]


def _reviewer(state: dict) -> None:
    state["envs"]["paper-vm"]["protection_rules"].append(
        {"type": "required_reviewers", "prevent_self_review": False, "reviewers": []}
    )


def _wait(state: dict) -> None:
    state["envs"]["shadow"]["protection_rules"].append({"type": "wait_timer", "wait_timer": 5})


def _protected(state: dict) -> None:
    state["envs"]["paper"]["deployment_branch_policy"] = {
        "protected_branches": True,
        "custom_branch_policies": False,
    }


def _any_branch(state: dict) -> None:
    state["envs"]["test"]["deployment_branch_policy"] = None


def _another_branch(state: dict) -> None:
    state["envs"]["paper-promotion"]["policies"].append(["branch", "dev"])


def _a_tag(state: dict) -> None:
    state["envs"]["test-drift"]["policies"] = [["tag", "main"]]


def _no_policy(state: dict) -> None:
    state["envs"]["github-pages"]["policies"] = []


def _env_gone(state: dict) -> None:
    del state["envs"]["paper-drift"]


def _env_unread(state: dict) -> None:
    state["fail"] = [f"repos/{REPO}/environments/shadow-drift"]


def _policies_unread(state: dict) -> None:
    state["fail"] = [f"repos/{REPO}/environments/shadow/deployment-branch-policies"]


@pytest.mark.parametrize(
    ("breaks", "said"),
    [
        (_bypass_widened, "ruleset 'Default': bypass_actors is "),
        (_bypass_hidden, "GitHub did not return its bypass list"),
        (_rule_dropped, "ruleset 'Default': rules is "),
        (_enforcement_off, "ruleset 'Default': enforcement is \"disabled\""),
        (_ruleset_gone, "ruleset 'Default' does not exist"),
        (_ruleset_unread, "ruleset 'Default' could not be read"),
        (_reviewer, "environment paper-vm names a required reviewer"),
        (_wait, "environment shadow waits 5 minutes"),
        (_protected, "environment paper's branch rule is "),
        (_any_branch, "environment test's branch rule is null"),
        (_another_branch, "environment paper-promotion admits branch dev, branch main"),
        (_a_tag, "environment test-drift admits tag main"),
        (_no_policy, "environment github-pages admits nothing"),
        (_env_gone, "environment paper-drift does not exist"),
        (_env_unread, "environment shadow-drift could not be read"),
        (_policies_unread, "environment shadow's branch policies could not be read"),
    ],
)
def test_each_difference_exits_1_with_its_own_line(tmp_path: Path, breaks, said: str) -> None:
    state = _state()
    breaks(state)
    done, calls = _check(tmp_path, state)
    assert done.returncode == 1, done
    found = _differences(done)
    assert len(found) == 1 and said in found[0], found
    assert "1 differences between GitHub's settings and the repository's" in done.stdout
    _only_reads(calls)


def test_every_difference_is_said_not_only_the_first(tmp_path: Path) -> None:
    state = _state()
    for breaks in (_bypass_widened, _reviewer, _another_branch, _env_gone):
        breaks(state)
    done, _ = _check(tmp_path, state)
    assert done.returncode == 1
    assert len(_differences(done)) == 4, done.stdout


def test_the_check_lists_every_environment_the_script_makes() -> None:
    """The array CHECK=1 reads names each environment a write call names, in the same order."""
    text = SCRIPT.read_text()
    (listed,) = re.findall(r"^environments=\(([^)]*)\)$", text, re.MULTILINE)
    written = re.findall(r"^limit_environment_to_main ([\w-]+)$", text, re.MULTILINE)
    assert listed.split() == written == ENVIRONMENTS
    # The reviewer is dropped from paper-vm alone, so the check's "no reviewer" is the script's.
    assert re.findall(r"^drop_reviewers ([\w-]+)$", text, re.MULTILINE) == ["paper-vm"]


def test_the_check_ends_before_the_first_write() -> None:
    text = SCRIPT.read_text()
    check = text.index('if [[ -n "$check" ]]; then')
    first_write = min(text.index(w) for w in ("--method PUT", "--method POST", "--method PATCH"))
    assert text.index("check_settings() {") < check < first_write
