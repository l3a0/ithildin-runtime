"""The paper-vm environment, made with no reviewer by scripts/setup-repo.sh, for #687.

`paper-vm` is the GitHub environment paper's VM change role trusts. It once named the owner as
its required reviewer, and on 2026-12-13 the owner ruled it names none, as `paper-promotion`
names none. `drop_reviewers` removes a reviewer an earlier run set, keeping the branch rule and
the wait timer, and reads the environment back. Most cases run the script's own functions, cut
from its text, against a stand-in `gh` that answers from a state file and records every write,
so a check that stopped refusing fails a case with no network. The last ones read the script's
text and the VM change role's trust, for the order of the calls and the environment's name.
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

pytestmark = pytest.mark.skipif(
    shutil.which("jq") is None, reason="the stand-in gh applies --jq with jq"
)

# The stand-in answers `gh api` from state.json. A GET of the repository gives its owner,
# a GET of an environment gives the environment or exits 1 with a 404's body, and --jq
# runs the expression through jq, as gh does. The environment GETs are counted, and one
# whose number is in `fail_gets` exits 1 with the body of the state's `fail_status`, 502
# unless it says otherwise. `fail_policy_gets` fails every read of the branch policies the
# same way, `fail_posts` fails the write that allows a branch, and `fail_puts` refuses every
# write to an environment. With `fail_empty` set, a
# failed read prints nothing, as gh does when the connection or its login fails, and an
# owner of None fails the read of the repository that way too, and an owner of "fail"
# fails it with a body. `fail_body` replaces the body a failed read prints. With CLICOLOR_FORCE or
# GH_FORCE_TTY set, a 404's body is indented and coloured, as gh prints it. A PUT is
# appended to
# puts.json and, unless the state says to ignore it, rewrites the environment from its
# body, dropping the reviewers a PUT leaves out. A new environment's administrator bypass
# is the state's `new_bypass`. An environment's `policies` lists the branches its
# deployment branch policies admit, and `post_drops_reviewers` makes adding one drop the
# reviewers, which GitHub does not do as far as its documentation says, so the check after
# `main` is allowed has something to find.

FAKE_GH = r"""
import json, subprocess, sys
from pathlib import Path
here = Path(__file__).parent
state = json.loads((here / "state.json").read_text())
def save():
    (here / "state.json").write_text(json.dumps(state))
args = sys.argv[1:]
assert args[0] == "api", args
method, jq, path, has_input, fields = "GET", None, None, False, {}
rest = args[1:]
i = 0
while i < len(rest):
    a = rest[i]
    if a == "--method":
        method = rest[i + 1]; i += 2
    elif a == "--jq":
        jq = rest[i + 1]; i += 2
    elif a == "--input":
        has_input = True; i += 2
    elif a in ("-F", "-f"):
        key, _, value = rest[i + 1].partition("=")
        fields[key] = value; i += 2
    elif path is None:
        path = a; i += 1
    else:
        i += 1
import os
NOT_FOUND = '{"message":"Not Found","status":"404"}'
if os.environ.get("CLICOLOR_FORCE") or os.environ.get("GH_FORCE_TTY"):
    # gh prints an error body indented and coloured once colour is forced.
    NOT_FOUND = '{\n  \x1b[1;34m"status"\x1b[m: \x1b[32m"404"\x1b[m\n}'
def fail(status="502"):
    if "fail_body" in state:
        print(state["fail_body"])
    elif not state.get("fail_empty"):
        print(json.dumps({"message": "Failed", "status": status}, separators=(",", ":")))
    sys.exit(1)
def out(doc):
    text = json.dumps(doc)
    if jq is not None:
        jq_run = ["jq", "-r", jq]
        text = subprocess.run(jq_run, input=text, capture_output=True, text=True, check=True).stdout
        sys.stdout.write(text)
    else:
        print(text)
parts = path.split("/")
if method == "GET" and len(parts) == 3:
    if state.get("owner") is None:
        sys.exit(1)
    if state["owner"] == "fail":
        fail(state.get("fail_status", "502"))
    out({"owner": state["owner"]})
    sys.exit(0)
name = parts[4]
envs = state.setdefault("envs", {})
if len(parts) == 6:
    env = envs.get(name)
    if method == "GET" and state.get("fail_policy_gets"):
        fail(state.get("fail_status", "502"))
    if env is None:
        print(NOT_FOUND)
        sys.exit(1)
    if method == "POST":
        if state.get("fail_posts"):
            fail()
        env.setdefault("policies", []).append(fields["name"])
        if state.get("post_drops_reviewers"):
            rules = env["protection_rules"]
            env["protection_rules"] = [r for r in rules if r["type"] != "required_reviewers"]
        save()
        sys.exit(0)
    out({"branch_policies": [{"name": n, "type": "branch"} for n in env.get("policies", [])]})
    sys.exit(0)
if method == "GET":
    state["gets"] = state.get("gets", 0) + 1
    save()
    if state["gets"] in state.get("fail_gets", []):
        fail(state.get("fail_status", "502"))
    if name not in envs:
        print(NOT_FOUND)
        sys.exit(1)
    out({k: v for k, v in envs[name].items() if k != "policies"})
    sys.exit(0)
if method == "PUT":
    if state.get("fail_puts"):
        fail("422")
    if has_input:
        body = json.loads(sys.stdin.read())
    else:
        body = {
            "deployment_branch_policy": {
                "protected_branches": fields["deployment_branch_policy[protected_branches]"]
                == "true",
                "custom_branch_policies": fields["deployment_branch_policy[custom_branch_policies]"]
                == "true",
            }
        }
    puts = json.loads((here / "puts.json").read_text())
    puts.append({"env": name, "body": body})
    (here / "puts.json").write_text(json.dumps(puts))
    if not state.get("ignore_put"):
        old = envs.get(name, {"can_admins_bypass": state.get("new_bypass", True)})
        rules = []
        if body.get("wait_timer"):
            rules.append({"type": "wait_timer", "wait_timer": body["wait_timer"]})
        if body.get("reviewers"):
            rules.append({
                "type": "required_reviewers",
                "prevent_self_review": body["prevent_self_review"],
                "reviewers": [
                    {"type": r["type"], "reviewer": {"id": r["id"]}} for r in body["reviewers"]
                ],
            })
        envs[name] = {
            **{k: old[k] for k in ("can_admins_bypass",) if k in old},
            "protection_rules": rules,
            "deployment_branch_policy": body["deployment_branch_policy"],
            "policies": old.get("policies", []),
        }
        save()
    sys.exit(0)
sys.exit(f"unexpected call {args}")
"""


def _function(text: str, name: str) -> str:
    # A function ends at the first `}` alone on a line followed by a blank line, which
    # still holds should a function hold a heredoc whose JSON closes with a `}` alone.
    assert len(re.findall(rf"^{name}\(\) \{{$", text, re.M)) == 1, name
    match = re.search(rf"^{name}\(\) \{{\n.*?^\}}\n\n", text, re.S | re.M)
    assert match, f"{name} is not in setup-repo.sh"
    return match.group(0)


def _env(
    reviewers: str = "User:42",
    self_review: bool = False,
    bypass: bool | None = False,
    wait: int = 0,
    branch: dict | None = None,
) -> dict:
    rules = [{"type": "wait_timer", "wait_timer": wait}] if wait else []
    found = []
    for item in reviewers.split(","):
        kind, ident = item.split(":")
        found.append({"type": kind, "reviewer": {"id": int(ident)}})
    rules.append(
        {"type": "required_reviewers", "prevent_self_review": self_review, "reviewers": found}
    )
    return {
        **({} if bypass is None else {"can_admins_bypass": bypass}),
        "protection_rules": rules,
        "deployment_branch_policy": branch
        if branch is not None
        else {"protected_branches": False, "custom_branch_policies": True},
    }


def _paper_vm_calls() -> list[str]:
    calls = r"^(drop_reviewers|limit_environment_to_main) paper-vm( |$)"
    return [line for line in SCRIPT.read_text().splitlines() if re.match(calls, line)]


def _run(
    tmp_path: Path,
    state: dict,
    dry_run: bool = False,
    whole_section: bool = False,
    calls: list[str] | None = None,
    extra_env: dict | None = None,
) -> tuple[subprocess.CompletedProcess, list, dict]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(parents=True)
    (bin_dir / "fake_gh.py").write_text(FAKE_GH)
    (bin_dir / "state.json").write_text(json.dumps(state))
    (bin_dir / "puts.json").write_text("[]")
    gh = bin_dir / "gh"
    gh.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{bin_dir / "fake_gh.py"}" "$@"\n')
    gh.chmod(0o755)
    text = SCRIPT.read_text()
    unset = "unset CLICOLOR_FORCE GH_FORCE_TTY"
    # The harness checks that the script holds this line and runs the same text,
    # so a script that drops it fails here.
    assert re.search(rf"^set -euo pipefail\n(#.*\n|\n)*{unset}$", text, re.M), unset
    harness = "\n".join(
        [
            "set -euo pipefail",
            unset,
            f"repo={REPO}",
            f"dry_run={'1' if dry_run else ''}",
            _function(text, "run"),
            _function(text, "limit_environment_to_main"),
            _function(text, "read_environment"),
            _function(text, "drop_reviewers"),
            *(
                calls
                if calls is not None
                else _paper_vm_calls()
                if whole_section
                else ["drop_reviewers paper-vm"]
            ),
        ]
    )
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", **(extra_env or {})}
    done = subprocess.run(
        ["bash", "-c", harness], capture_output=True, text=True, env=env, timeout=60
    )
    puts = json.loads((bin_dir / "puts.json").read_text())
    after = json.loads((bin_dir / "state.json").read_text())
    return done, puts, after


SUCCESS = "environment: paper-vm reads back with no required reviewer"
USER = {"id": OWNER_ID, "type": "User"}
CUSTOM = {"protected_branches": False, "custom_branch_policies": True}
PROTECTED = {"protected_branches": True, "custom_branch_policies": False}


def _reviewers(env: dict) -> list:
    return [r for r in env["protection_rules"] if r["type"] == "required_reviewers"]


@pytest.mark.parametrize("reviewers", ["User:42", "Team:9,User:42"])
def test_a_reviewer_is_removed_keeping_the_wait_timer_and_branch_rule(
    tmp_path: Path, reviewers: str
) -> None:
    env = {**_env(reviewers, wait=5, branch=PROTECTED), "policies": []}
    done, puts, after = _run(tmp_path, {"owner": USER, "envs": {"paper-vm": env}})
    assert done.returncode == 0, done
    assert [p["body"] for p in puts] == [
        {
            "wait_timer": 5,
            "prevent_self_review": False,
            "reviewers": [],
            "deployment_branch_policy": PROTECTED,
        }
    ]
    assert _reviewers(after["envs"]["paper-vm"]) == []
    assert {"type": "wait_timer", "wait_timer": 5} in after["envs"]["paper-vm"]["protection_rules"]
    assert done.stdout.rstrip().endswith(SUCCESS)


def test_an_environment_with_no_reviewer_is_left_as_it_is(tmp_path: Path) -> None:
    env = {**_env(), "protection_rules": []}
    done, puts, after = _run(tmp_path, {"owner": USER, "envs": {"paper-vm": env}})
    assert done.returncode == 0, done
    assert puts == []
    assert "environment: paper-vm has no required reviewer" in done.stdout
    assert after["envs"]["paper-vm"] == env


def test_an_environment_with_no_branch_rule_is_rewritten_with_custom_policies(
    tmp_path: Path,
) -> None:
    env = {**_env(), "deployment_branch_policy": None}
    done, puts, _ = _run(tmp_path, {"owner": USER, "envs": {"paper-vm": env}})
    assert done.returncode == 0, done
    assert puts[0]["body"]["deployment_branch_policy"] == CUSTOM


def test_a_write_that_does_not_take_stops_with_no_success_line(tmp_path: Path) -> None:
    state = {"owner": USER, "ignore_put": True, "envs": {"paper-vm": _env()}}
    done, puts, _ = _run(tmp_path, state)
    assert done.returncode == 1, done
    assert "paper-vm still reads back the reviewer 'User:42 false'" in done.stderr
    assert SUCCESS not in done.stdout
    assert len(puts) == 1


def test_a_refused_write_stops_with_a_line_of_its_own(tmp_path: Path) -> None:
    state = {"owner": USER, "fail_puts": True, "envs": {"paper-vm": _env()}}
    done, _, _ = _run(tmp_path, state)
    assert done.returncode == 1, done
    assert (
        "environment: paper-vm, the write that removes its reviewer failed,"
        " so the script stops here" in done.stderr
    )
    assert done.stderr.count("so the script stops here") == 1


@pytest.mark.parametrize("status", ["502", "403"])
def test_a_read_that_fails_stops_before_any_write(tmp_path: Path, status: str) -> None:
    env = _env(wait=5)
    state = {"owner": USER, "fail_gets": [1], "fail_status": status, "envs": {"paper-vm": env}}
    done, puts, after = _run(tmp_path, state)
    assert done.returncode == 1, done
    assert "paper-vm cannot be read, so the script stops here (gh answered:" in done.stderr
    assert f'"status":"{status}"' in done.stderr
    assert puts == []
    assert after["envs"]["paper-vm"] == env


def test_a_read_back_that_fails_stops_and_names_it(tmp_path: Path) -> None:
    state = {"owner": USER, "fail_gets": [2], "envs": {"paper-vm": _env()}}
    done, puts, _ = _run(tmp_path, state)
    assert done.returncode == 1, done
    assert "paper-vm cannot be read back, so the script stops here (gh answered:" in done.stderr
    assert SUCCESS not in done.stdout
    assert len(puts) == 1


@pytest.mark.parametrize(
    ("state", "calls", "stop"),
    [
        ({"fail_gets": [1], "envs": {"paper-vm": _env()}}, None, "paper-vm cannot be read"),
        ({"fail_gets": [2], "envs": {"paper-vm": _env()}}, None, "paper-vm cannot be read back"),
        (
            {"fail_policy_gets": True, "envs": {"paper-vm": _env()}},
            ["limit_environment_to_main paper-vm"],
            "its branch policies cannot be read",
        ),
    ],
    ids=["environment", "read-back", "branch-policies"],
)
def test_a_read_that_fails_with_nothing_printed_says_gh_answered_nothing(
    tmp_path: Path, state: dict, calls: list | None, stop: str
) -> None:
    state = {"owner": USER, "fail_empty": True, **state}
    done, _, _ = _run(tmp_path, state, calls=calls)
    assert done.returncode == 1, done
    assert f"{stop}, so the script stops here (gh answered: nothing)" in done.stderr


def test_a_failed_read_whose_answer_holds_a_tab_and_a_newline_names_the_whole_answer(
    tmp_path: Path,
) -> None:
    state = {"owner": USER, "fail_gets": [1], "fail_body": "Bad\tgate\nway"}
    done, puts, _ = _run(tmp_path, state)
    assert done.returncode == 1, done
    assert "paper-vm cannot be read, so the script stops here (gh answered: Bad gate way)" in (
        done.stderr
    )
    assert puts == []


def test_a_dry_run_writes_nothing(tmp_path: Path) -> None:
    env = _env()
    done, puts, after = _run(tmp_path, {"owner": USER, "envs": {"paper-vm": env}}, dry_run=True)
    assert done.returncode == 0, done
    assert puts == []
    assert "[dry-run] gh api --method PUT repos/o/r/environments/paper-vm" in done.stderr
    assert '"reviewers": []' in done.stderr
    assert after["envs"]["paper-vm"] == env


def test_the_whole_section_makes_a_new_environment_that_admits_main_with_no_reviewer(
    tmp_path: Path,
) -> None:
    done, puts, after = _run(tmp_path, {"owner": USER}, whole_section=True)
    assert done.returncode == 0, done
    env = after["envs"]["paper-vm"]
    assert env["policies"] == ["main"]
    assert env["deployment_branch_policy"] == CUSTOM
    assert _reviewers(env) == []
    assert "environment: paper-vm has no required reviewer" in done.stdout
    assert done.stdout.count("environment: paper-vm, allowing main") == 1


def test_the_whole_section_on_the_environment_an_earlier_run_made_drops_its_reviewer(
    tmp_path: Path,
) -> None:
    env = {**_env(), "policies": ["main"]}
    dry, puts, _ = _run(tmp_path / "dry", {"owner": USER, "envs": {"paper-vm": env}}, True, True)
    assert dry.returncode == 0, dry
    assert puts == []
    assert "paper-vm, removing its required reviewer (was: User:42 false)" in dry.stdout
    done, puts, after = _run(
        tmp_path / "real", {"owner": USER, "envs": {"paper-vm": env}}, whole_section=True
    )
    assert done.returncode == 0, done
    assert len(puts) == 1
    assert _reviewers(after["envs"]["paper-vm"]) == []
    assert after["envs"]["paper-vm"]["policies"] == ["main"]
    assert done.stdout.rstrip().endswith(SUCCESS)


@pytest.mark.parametrize("forced", ["CLICOLOR_FORCE", "GH_FORCE_TTY"])
def test_forced_colour_still_reads_a_404_as_an_absent_environment(
    tmp_path: Path, forced: str
) -> None:
    done, _, after = _run(
        tmp_path, {"owner": USER}, calls=["drop_reviewers paper-vm"], extra_env={forced: "1"}
    )
    assert done.returncode == 0, done
    assert "environment: paper-vm does not exist yet, so it has no reviewer" in done.stdout
    assert "paper-vm" not in after.get("envs", {})


@pytest.mark.parametrize(
    ("start", "writes", "policies"),
    [
        (None, [CUSTOM], ["main"]),
        ({"deployment_branch_policy": None}, [CUSTOM], ["main"]),
        ({"deployment_branch_policy": PROTECTED}, [], []),
        ({"deployment_branch_policy": CUSTOM, "policies": ["main"]}, [], ["main"]),
        ({"deployment_branch_policy": CUSTOM, "policies": ["main-old"]}, [], ["main-old", "main"]),
    ],
    ids=[
        "absent",
        "open-to-every-branch",
        "protected-branches",
        "already-allows-main",
        "allows-only-a-branch-named-like-main",
    ],
)
def test_limit_environment_to_main_on_an_environment_with_no_reviewer(
    tmp_path: Path, start: dict | None, writes: list, policies: list
) -> None:
    envs = {} if start is None else {"test": {"protection_rules": [], **start}}
    state = {"owner": USER, "envs": envs}
    done, puts, after = _run(tmp_path, state, calls=["limit_environment_to_main test"])
    assert done.returncode == 0, done
    assert [p["body"]["deployment_branch_policy"] for p in puts] == writes
    assert after["envs"]["test"].get("policies", []) == policies
    # The line says main is allowed only where this run wrote main, and is the whole line.
    wrote_main = int("main" in policies and "main" not in (start or {}).get("policies", []))
    assert done.stdout.splitlines().count("environment: test, allowing main") == wrote_main
    assert done.stdout.count("allowing main") == wrote_main


def test_a_failed_write_of_main_stops_before_the_line_that_says_main_is_allowed(
    tmp_path: Path,
) -> None:
    state = {"owner": USER, "fail_posts": True, "envs": {"paper-vm": _env()}}
    done, _, _ = _run(tmp_path, state, calls=["limit_environment_to_main paper-vm"])
    assert done.returncode == 1, done
    assert "paper-vm, the write that allows main failed, so the script stops here" in done.stderr
    assert "allowing main" not in done.stdout


def test_paper_vm_is_limited_to_main_and_then_has_its_reviewer_removed() -> None:
    assert _paper_vm_calls() == [
        "limit_environment_to_main paper-vm",
        "drop_reviewers paper-vm",
    ]


def test_only_paper_vm_has_a_reviewer_removed() -> None:
    # Live keeps its reviewer, so a call that dropped one anywhere else, live-vm included,
    # would weaken an environment the ruling left alone.
    calls = re.findall(r"^\s*drop_reviewers +\S.*$", SCRIPT.read_text(), re.MULTILINE)
    assert [c.strip() for c in calls] == ["drop_reviewers paper-vm"]
    code = [ln for ln in SCRIPT.read_text().splitlines() if not ln.lstrip().startswith("#")]
    assert not [ln for ln in code if "live-vm" in ln]


def test_the_script_sets_no_reviewer_on_any_environment() -> None:
    # The owner ruled on 2026-12-13 that paper-vm names no reviewer, and no other environment
    # this script makes names one, so no line writes a reviewer list that is not empty.
    text = SCRIPT.read_text()
    assert "require_owner_review" not in text
    assert re.findall(r'\\"reviewers\\": \[[^\]]', text) == []


def test_the_environment_the_script_makes_is_the_one_the_vm_change_role_trusts() -> None:
    roles = (ROOT / "infra" / "modules" / "bootstrap" / "roles.tf").read_text()
    assert ":environment:${local.environment}-vm:job_workflow_ref:" in roles
    paper = (ROOT / "infra" / "paper" / "bootstrap" / "main.tf").read_text()
    assert re.search(r'environment\s*=\s*"paper"', paper)
