"""The paper-vm environment's reviewer, set and read back by scripts/setup-repo.sh, for #485.

`paper-vm` is the GitHub environment whose required reviewer gates paper's VM change role,
and paper's VM reads paper's broker key. `require_owner_review` sets the owner as its one
reviewer with self-review allowed, reads that back, and stops where administrator bypass
is on. Each case runs the script's own functions, cut from its text, against a stand-in
`gh` that answers from a state file and records every write, so a check that stopped
refusing fails a case with no network.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "setup-repo.sh"
REPO = "o/r"
OWNER_ID = 42

pytestmark = pytest.mark.skipif(shutil.which("jq") is None, reason="the stand-in gh applies --jq with jq")

# The stand-in answers `gh api` from state.json. A GET of the repository gives its owner,
# a GET of an environment gives the environment or exits 1 as a 404 does, and --jq runs
# the expression through jq, as gh does. A PUT is appended to puts.json and, unless the
# state says to ignore it, rewrites the environment from its body. A new environment's
# administrator bypass is the state's `new_bypass`.
FAKE_GH = r'''
import json, subprocess, sys
from pathlib import Path
here = Path(__file__).parent
state = json.loads((here / "state.json").read_text())
args = sys.argv[1:]
assert args[0] == "api", args
method, jq, path = "GET", None, None
rest = args[1:]
i = 0
while i < len(rest):
    a = rest[i]
    if a == "--method":
        method = rest[i + 1]; i += 2
    elif a == "--jq":
        jq = rest[i + 1]; i += 2
    elif a == "--input":
        i += 2
    elif path is None:
        path = a; i += 1
    else:
        i += 1
def out(doc):
    text = json.dumps(doc)
    if jq is not None:
        text = subprocess.run(["jq", "-r", jq], input=text, capture_output=True, text=True, check=True).stdout
        sys.stdout.write(text)
    else:
        print(text)
parts = path.split("/")
if method == "GET" and len(parts) == 3:
    if state.get("owner") is None:
        sys.exit(1)
    out({"owner": state["owner"]})
    sys.exit(0)
name = parts[4]
envs = state.setdefault("envs", {})
if method == "GET":
    if name not in envs:
        print('{"message":"Not Found","status":"404"}')
        sys.exit(1)
    out(envs[name])
    sys.exit(0)
if method == "PUT":
    body = json.loads(sys.stdin.read())
    puts = json.loads((here / "puts.json").read_text())
    puts.append({"env": name, "body": body})
    (here / "puts.json").write_text(json.dumps(puts))
    if not state.get("ignore_put"):
        old = envs.get(name, {"can_admins_bypass": state.get("new_bypass", True)})
        rules = []
        if body.get("wait_timer"):
            rules.append({"type": "wait_timer", "wait_timer": body["wait_timer"]})
        rules.append({
            "type": "required_reviewers",
            "prevent_self_review": body["prevent_self_review"],
            "reviewers": [{"type": r["type"], "reviewer": {"id": r["id"]}} for r in body["reviewers"]],
        })
        envs[name] = {
            "can_admins_bypass": old["can_admins_bypass"],
            "protection_rules": rules,
            "deployment_branch_policy": body["deployment_branch_policy"],
        }
        (here / "state.json").write_text(json.dumps(state))
    sys.exit(0)
sys.exit(f"unexpected call {args}")
'''


def _function(text: str, name: str) -> str:
    # A function ends at the first `}` alone on a line followed by a blank line, since the
    # heredoc inside require_owner_review closes its JSON with a `}` alone on a line too.
    match = re.search(rf"^{name}\(\) \{{\n.*?^\}}\n\n", text, re.S | re.M)
    assert match, f"{name} is not in setup-repo.sh"
    return match.group(0)


def _env(reviewers: str = "User:42", self_review: bool = False, bypass: bool = False, wait: int = 0,
         branch: dict | None = None) -> dict:
    rules = [{"type": "wait_timer", "wait_timer": wait}] if wait else []
    found = []
    for item in reviewers.split(","):
        kind, ident = item.split(":")
        found.append({"type": kind, "reviewer": {"id": int(ident)}})
    rules.append({"type": "required_reviewers", "prevent_self_review": self_review, "reviewers": found})
    return {
        "can_admins_bypass": bypass,
        "protection_rules": rules,
        "deployment_branch_policy": branch if branch is not None else {"protected_branches": False, "custom_branch_policies": True},
    }


def _run(tmp_path: Path, state: dict, dry_run: bool = False) -> tuple[subprocess.CompletedProcess, list, dict]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "fake_gh.py").write_text(FAKE_GH)
    (bin_dir / "state.json").write_text(json.dumps(state))
    (bin_dir / "puts.json").write_text("[]")
    gh = bin_dir / "gh"
    gh.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{bin_dir / "fake_gh.py"}" "$@"\n')
    gh.chmod(0o755)
    text = SCRIPT.read_text()
    harness = "\n".join([
        "set -euo pipefail",
        f"repo={REPO}",
        f"dry_run={'1' if dry_run else ''}",
        _function(text, "run"),
        _function(text, "reviewers_of"),
        _function(text, "require_owner_review"),
        "require_owner_review paper-vm",
    ])
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    done = subprocess.run(["bash", "-c", harness], capture_output=True, text=True, env=env, timeout=60)
    puts = json.loads((bin_dir / "puts.json").read_text())
    after = json.loads((bin_dir / "state.json").read_text())
    return done, puts, after


SUCCESS = "paper-vm reads back the owner as its one reviewer, with self-review allowed and no administrator bypass"
USER = {"id": OWNER_ID, "type": "User"}


def test_a_new_environment_gets_the_owner_alone_and_stops_until_bypass_is_off(tmp_path: Path) -> None:
    done, puts, after = _run(tmp_path, {"owner": USER, "new_bypass": True})
    assert done.returncode == 1, done
    assert "allows administrators to bypass its reviewer" in done.stderr
    assert SUCCESS not in done.stdout
    assert [p["body"] for p in puts] == [{
        "wait_timer": 0,
        "prevent_self_review": False,
        "reviewers": [{"type": "User", "id": OWNER_ID}],
        "deployment_branch_policy": {"protected_branches": False, "custom_branch_policies": True},
    }]
    assert after["envs"]["paper-vm"]["deployment_branch_policy"]["custom_branch_policies"] is True


def test_a_new_environment_with_bypass_off_reads_back_and_succeeds(tmp_path: Path) -> None:
    done, puts, _ = _run(tmp_path, {"owner": USER, "new_bypass": False})
    assert done.returncode == 0, done
    assert SUCCESS in done.stdout
    assert len(puts) == 1


def test_a_write_that_does_not_take_stops_with_no_success_line(tmp_path: Path) -> None:
    done, puts, _ = _run(tmp_path, {"owner": USER, "ignore_put": True})
    assert done.returncode == 1, done
    assert "paper-vm reads back as 'absent'" in done.stderr
    assert SUCCESS not in done.stdout
    assert len(puts) == 1


@pytest.mark.parametrize("owner", [{"id": 7, "type": "Organization"}, None], ids=["organisation", "unreadable"])
def test_an_owner_who_is_not_a_readable_user_stops_before_any_write(tmp_path: Path, owner: dict | None) -> None:
    done, puts, after = _run(tmp_path, {"owner": owner})
    assert done.returncode == 1, done
    assert puts == []
    assert "paper-vm" not in after.get("envs", {})


def test_a_matching_environment_is_left_as_it_is(tmp_path: Path) -> None:
    done, puts, _ = _run(tmp_path, {"owner": USER, "envs": {"paper-vm": _env()}})
    assert done.returncode == 0, done
    assert "already requires the owner's review" in done.stdout
    assert SUCCESS in done.stdout
    assert puts == []


def test_a_matching_environment_with_bypass_on_stops(tmp_path: Path) -> None:
    done, puts, _ = _run(tmp_path, {"owner": USER, "envs": {"paper-vm": _env(bypass=True)}})
    assert done.returncode == 1, done
    assert "allows administrators to bypass its reviewer" in done.stderr
    assert puts == []


def test_a_rewrite_keeps_the_wait_timer_and_branch_rule_and_drops_every_other_reviewer(tmp_path: Path) -> None:
    branch = {"protected_branches": True, "custom_branch_policies": False}
    state = {"owner": USER, "envs": {"paper-vm": _env("Team:9,User:42", True, False, 5, branch)}}
    done, puts, _ = _run(tmp_path, state)
    assert done.returncode == 0, done
    assert [p["body"] for p in puts] == [{
        "wait_timer": 5,
        "prevent_self_review": False,
        "reviewers": [{"type": "User", "id": OWNER_ID}],
        "deployment_branch_policy": branch,
    }]


def test_an_environment_open_to_every_branch_is_rewritten_with_custom_policies(tmp_path: Path) -> None:
    env = _env()
    env["deployment_branch_policy"] = None
    done, puts, _ = _run(tmp_path, {"owner": USER, "envs": {"paper-vm": env}})
    assert done.returncode == 0, done
    assert [p["body"]["deployment_branch_policy"] for p in puts] == [
        {"protected_branches": False, "custom_branch_policies": True}
    ]


def test_a_dry_run_writes_nothing(tmp_path: Path) -> None:
    done, puts, after = _run(tmp_path, {"owner": USER}, dry_run=True)
    assert done.returncode == 0, done
    assert puts == []
    assert "[dry-run] gh api --method PUT repos/o/r/environments/paper-vm" in done.stderr
    assert "paper-vm" not in after.get("envs", {})


def test_the_reviewer_is_set_before_main_may_deploy_to_paper_vm() -> None:
    calls = [line for line in SCRIPT.read_text().splitlines() if line.endswith(" paper-vm") and not line.startswith("#")]
    assert calls == ["require_owner_review paper-vm", "limit_environment_to_main paper-vm"]


def test_the_environment_the_script_makes_is_the_one_the_vm_change_role_trusts() -> None:
    roles = (ROOT / "infra" / "modules" / "bootstrap" / "roles.tf").read_text()
    assert ':environment:${local.environment}-vm:job_workflow_ref:' in roles
    paper = (ROOT / "infra" / "paper" / "bootstrap" / "main.tf").read_text()
    assert re.search(r'environment\s*=\s*"paper"', paper)
