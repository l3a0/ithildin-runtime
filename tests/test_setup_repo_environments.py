"""The paper-vm environment's reviewer, set and read back by scripts/setup-repo.sh, for #485.

`paper-vm` is the GitHub environment whose required reviewer gates paper's VM change role,
and paper's VM reads paper's broker key. `require_owner_review` sets the owner as its one
reviewer with self-review allowed, reads that back, and stops where administrator bypass
is on. Most cases run the script's own functions, cut from its text, against a stand-in
`gh` that answers from a state file and records every write, so a check that stopped
refusing fails a case with no network. The last two read the script's text and the VM
change role's trust, for the order of the calls and the environment's name.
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
FIRST_STOP = "so a real run stops after this write, before main may deploy"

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
    calls = r"^(require_owner_review|limit_environment_to_main) paper-vm( |$)"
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
    bin_dir.mkdir()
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
            _function(text, "require_owner_review"),
            *(
                calls
                if calls is not None
                else _paper_vm_calls()
                if whole_section
                else ["require_owner_review paper-vm"]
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


SUCCESS = (
    "paper-vm reads back the owner as its one reviewer,"
    " with self-review allowed and no administrator bypass"
)
USER = {"id": OWNER_ID, "type": "User"}


def test_a_new_environment_gets_the_owner_alone_and_stops_until_bypass_is_off(
    tmp_path: Path,
) -> None:
    done, puts, after = _run(tmp_path, {"owner": USER, "new_bypass": True})
    assert done.returncode == 1, done
    assert "allows administrators to bypass its reviewer" in done.stderr
    assert SUCCESS not in done.stdout
    assert [p["body"] for p in puts] == [
        {
            "wait_timer": 0,
            "prevent_self_review": False,
            "reviewers": [{"type": "User", "id": OWNER_ID}],
            "deployment_branch_policy": {
                "protected_branches": False,
                "custom_branch_policies": True,
            },
        }
    ]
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


@pytest.mark.parametrize(
    "owner", [{"id": 7, "type": "Organization"}, None], ids=["organisation", "unreadable"]
)
def test_an_owner_who_is_not_a_readable_user_stops_before_any_write(
    tmp_path: Path, owner: dict | None
) -> None:
    done, puts, after = _run(tmp_path, {"owner": owner})
    assert done.returncode == 1, done
    assert puts == []
    assert "paper-vm" not in after.get("envs", {})
    if owner:
        assert "o/r is owned by a Organization rather than a user, so no reviewer was set" in (
            done.stderr
        )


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


@pytest.mark.parametrize("reviewers", ["Team:9,User:42", "User:42,Team:9", "Team:42"])
def test_a_rewrite_keeps_the_wait_timer_and_branch_rule_and_drops_every_other_reviewer(
    tmp_path: Path, reviewers: str
) -> None:
    branch = {"protected_branches": True, "custom_branch_policies": False}
    state = {"owner": USER, "envs": {"paper-vm": _env(reviewers, False, False, 5, branch)}}
    done, puts, _ = _run(tmp_path, state)
    assert done.returncode == 0, done
    assert [p["body"] for p in puts] == [
        {
            "wait_timer": 5,
            "prevent_self_review": False,
            "reviewers": [{"type": "User", "id": OWNER_ID}],
            "deployment_branch_policy": branch,
        }
    ]


def test_an_environment_open_to_every_branch_is_rewritten_with_custom_policies(
    tmp_path: Path,
) -> None:
    env = _env()
    env["deployment_branch_policy"] = None
    done, puts, _ = _run(tmp_path, {"owner": USER, "envs": {"paper-vm": env}})
    assert done.returncode == 0, done
    assert [p["body"] for p in puts] == [
        {
            "wait_timer": 0,
            "prevent_self_review": False,
            "reviewers": [{"type": "User", "id": OWNER_ID}],
            "deployment_branch_policy": {
                "protected_branches": False,
                "custom_branch_policies": True,
            },
        }
    ]


def test_the_owner_alone_with_self_review_prevented_is_rewritten_to_allow_it(
    tmp_path: Path,
) -> None:
    done, puts, _ = _run(tmp_path, {"owner": USER, "envs": {"paper-vm": _env(self_review=True)}})
    assert done.returncode == 0, done
    assert [p["body"]["prevent_self_review"] for p in puts] == [False]


def test_the_reviewer_is_the_repository_owner_whatever_its_id(tmp_path: Path) -> None:
    owner = {"id": 77, "type": "User"}
    done, puts, after = _run(tmp_path, {"owner": owner, "new_bypass": False})
    assert done.returncode == 0, done
    assert [p["body"]["reviewers"] for p in puts] == [[{"type": "User", "id": 77}]]
    rules = after["envs"]["paper-vm"]["protection_rules"]
    assert rules[-1]["reviewers"] == [{"type": "User", "reviewer": {"id": 77}}]


@pytest.mark.parametrize("status", ["502", "403"])
def test_a_read_back_that_fails_stops_and_names_it(tmp_path: Path, status: str) -> None:
    state = {"owner": USER, "new_bypass": False, "fail_gets": [2], "fail_status": status}
    done, puts, _ = _run(tmp_path, state)
    assert done.returncode == 1, done
    assert "paper-vm cannot be read back, so the script stops here (gh answered:" in done.stderr
    assert "reads back as" not in done.stderr
    assert f'"status":"{status}"' in done.stderr
    assert SUCCESS not in done.stdout
    assert len(puts) == 1


def test_a_dry_run_writes_nothing(tmp_path: Path) -> None:
    done, puts, after = _run(tmp_path, {"owner": USER}, dry_run=True)
    assert done.returncode == 0, done
    assert puts == []
    assert "[dry-run] gh api --method PUT repos/o/r/environments/paper-vm" in done.stderr
    assert '"reviewers": [{"type": "User", "id": 42}]' in done.stderr
    assert FIRST_STOP not in done.stderr
    assert "paper-vm" not in after.get("envs", {})


def test_a_dry_run_of_the_whole_section_says_once_where_a_real_first_run_stops(
    tmp_path: Path,
) -> None:
    done, puts, after = _run(tmp_path, {"owner": USER}, dry_run=True, whole_section=True)
    assert done.returncode == 0, done
    assert puts == []
    assert done.stderr.count(FIRST_STOP) == 1
    assert done.stderr.index(FIRST_STOP) < done.stderr.index("deployment-branch-policies")
    assert "paper-vm" not in after.get("envs", {})


def test_a_write_that_does_not_take_on_an_existing_environment_stops(tmp_path: Path) -> None:
    env = _env()
    env["protection_rules"] = []
    state = {"owner": USER, "ignore_put": True, "envs": {"paper-vm": env}}
    done, puts, _ = _run(tmp_path, state)
    assert done.returncode == 1, done
    assert "paper-vm reads back as 'none'" in done.stderr
    assert SUCCESS not in done.stdout
    assert len(puts) == 1


def test_an_environment_with_no_bypass_field_stops(tmp_path: Path) -> None:
    done, puts, _ = _run(tmp_path, {"owner": USER, "envs": {"paper-vm": _env(bypass=None)}})
    assert done.returncode == 1, done
    assert "allows administrators to bypass its reviewer" in done.stderr
    assert SUCCESS not in done.stdout
    assert puts == []


@pytest.mark.parametrize("status", ["502", "403"])
def test_a_read_that_fails_stops_before_any_write_and_keeps_the_wait_timer(
    tmp_path: Path, status: str
) -> None:
    env = _env("Team:9,User:42", wait=5)
    state = {"owner": USER, "fail_gets": [1], "fail_status": status, "envs": {"paper-vm": env}}
    done, puts, after = _run(tmp_path, state)
    assert done.returncode == 1, done
    assert "paper-vm cannot be read, so the script stops here (gh answered:" in done.stderr
    assert f'"status":"{status}"' in done.stderr
    assert puts == []
    assert after["envs"]["paper-vm"] == env


@pytest.mark.parametrize("failed_get", [1, 2], ids=["reviewer-check", "branch-step"])
def test_a_dry_run_stops_where_a_read_fails_as_a_real_run_does(
    tmp_path: Path, failed_get: int
) -> None:
    state = {"owner": USER, "fail_gets": [failed_get], "envs": {"paper-vm": _env()}}
    done, _, _ = _run(tmp_path, state, dry_run=True, whole_section=True)
    assert done.returncode == 1, done
    assert "paper-vm cannot be read, so the script stops here (gh answered:" in done.stderr
    assert "[dry-run]" not in done.stderr
    held = (
        "holds the owner as its one reviewer with no administrator bypass, before main may deploy"
    )
    assert (held in done.stdout) == (failed_get == 2)


def test_a_read_back_with_self_review_prevented_names_it(tmp_path: Path) -> None:
    state = {"owner": USER, "ignore_put": True, "envs": {"paper-vm": _env(self_review=True)}}
    done, _, _ = _run(tmp_path, state)
    assert done.returncode == 1, done
    assert (
        "paper-vm reads back as 'User:42 true', not the owner alone with self-review allowed"
        in done.stderr
    )


def test_the_whole_section_makes_a_new_environment_that_admits_main_behind_the_owner(
    tmp_path: Path,
) -> None:
    done, _, after = _run(tmp_path, {"owner": USER, "new_bypass": False}, whole_section=True)
    assert done.returncode == 0, done
    assert done.stdout.rstrip().endswith(SUCCESS)
    assert done.stdout.count(SUCCESS) == 1
    allowed = "environment: paper-vm, allowing main"
    assert done.stdout.splitlines().count(allowed) == 1
    assert done.stdout.count(allowed) == 1
    assert "before main may deploy" in done.stdout.split(allowed)[0]
    env = after["envs"]["paper-vm"]
    assert env["policies"] == ["main"]
    assert env["protection_rules"][-1]["reviewers"] == [{"type": "User", "reviewer": {"id": 42}}]


@pytest.mark.parametrize("status", ["502", "403"])
def test_a_failed_read_in_the_branch_step_stops_before_any_write(
    tmp_path: Path, status: str
) -> None:
    env = _env()
    # The second environment GET is limit_environment_to_main's, and the third would be the
    # check after it. A write after the failed read would rewrite paper-vm and may drop its
    # reviewer, so the step must stop instead.
    state = {"owner": USER, "fail_gets": [2, 3], "fail_status": status, "envs": {"paper-vm": env}}
    done, puts, after = _run(tmp_path, state, whole_section=True)
    assert done.returncode == 1, done
    assert "paper-vm cannot be read, so the script stops here (gh answered:" in done.stderr
    assert f'"status":"{status}"' in done.stderr
    assert puts == []
    assert after["envs"]["paper-vm"].get("policies", []) == []
    assert after["envs"]["paper-vm"]["protection_rules"] == env["protection_rules"]


@pytest.mark.parametrize("status", ["502", "403"])
def test_a_failed_read_of_the_branch_policies_stops_before_main_is_allowed(
    tmp_path: Path, status: str
) -> None:
    state = {
        "owner": USER,
        "fail_policy_gets": True,
        "fail_status": status,
        "envs": {"paper-vm": _env()},
    }
    done, puts, after = _run(tmp_path, state, whole_section=True)
    assert done.returncode == 1, done
    assert "its branch policies cannot be read, so the script stops here (gh answered:" in (
        done.stderr
    )
    assert f'"status":"{status}"' in done.stderr
    assert "allowing main" not in done.stdout
    assert after["envs"]["paper-vm"].get("policies", []) == []
    assert puts == []


def test_a_failed_write_of_main_stops_before_the_line_that_says_main_is_allowed(
    tmp_path: Path,
) -> None:
    state = {"owner": USER, "fail_posts": True, "envs": {"paper-vm": _env()}}
    done, _, _ = _run(tmp_path, state, whole_section=True)
    assert done.returncode != 0, done
    assert "paper-vm, the write that allows main failed, so the script stops here" in done.stderr
    assert "allowing main" not in done.stdout


def test_the_check_after_main_is_allowed_sets_a_lost_reviewer_again(tmp_path: Path) -> None:
    state = {"owner": USER, "post_drops_reviewers": True, "envs": {"paper-vm": _env()}}
    done, puts, after = _run(tmp_path, state, whole_section=True)
    assert done.returncode == 0, done
    assert len(puts) == 1
    assert done.stdout.rstrip().endswith(SUCCESS)
    final = after["envs"]["paper-vm"]
    assert final["protection_rules"][-1]["reviewers"] == [{"type": "User", "reviewer": {"id": 42}}]
    assert final["policies"] == ["main"]


@pytest.mark.parametrize("forced", ["CLICOLOR_FORCE", "GH_FORCE_TTY"])
def test_forced_colour_still_reads_a_404_as_an_absent_environment(
    tmp_path: Path, forced: str
) -> None:
    state = {"owner": USER, "new_bypass": False}
    done, _, after = _run(tmp_path, state, whole_section=True, extra_env={forced: "1"})
    assert done.returncode == 0, done
    assert done.stdout.rstrip().endswith(SUCCESS)
    assert after["envs"]["paper-vm"]["policies"] == ["main"]


def test_a_dry_run_on_an_existing_environment_says_no_first_run_stop(tmp_path: Path) -> None:
    state = {"owner": USER, "envs": {"paper-vm": _env("Team:9")}}
    done, puts, _ = _run(tmp_path, state, dry_run=True, whole_section=True)
    assert done.returncode == 0, done
    assert puts == []
    assert FIRST_STOP not in done.stderr


CUSTOM = {"protected_branches": False, "custom_branch_policies": True}
PROTECTED = {"protected_branches": True, "custom_branch_policies": False}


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


def test_a_dry_run_that_rewrites_an_environment_with_bypass_on_says_where_a_real_run_stops(
    tmp_path: Path,
) -> None:
    state = {"owner": USER, "envs": {"paper-vm": _env("Team:9", bypass=True)}}
    done, puts, _ = _run(tmp_path, state, dry_run=True, whole_section=True)
    assert done.returncode == 0, done
    assert puts == []
    assert done.stderr.count(FIRST_STOP) == 1


@pytest.mark.parametrize(
    ("state", "calls", "stop"),
    [
        ({"owner": None}, None, "cannot read the owner of o/r, so the script stops here"),
        ({"fail_gets": [1]}, None, "paper-vm cannot be read, so the script stops here"),
        ({"fail_gets": [2]}, None, "paper-vm cannot be read back, so the script stops here"),
        (
            {"fail_gets": [1]},
            ["limit_environment_to_main paper-vm"],
            "paper-vm cannot be read, so the script stops here",
        ),
        (
            {"fail_policy_gets": True, "envs": {"paper-vm": _env()}},
            ["limit_environment_to_main paper-vm"],
            "its branch policies cannot be read, so the script stops here",
        ),
    ],
    ids=["owner", "environment", "read-back", "branch-step", "branch-policies"],
)
def test_a_read_that_fails_with_nothing_printed_says_gh_answered_nothing(
    tmp_path: Path, state: dict, calls: list | None, stop: str
) -> None:
    state = {"owner": USER, "new_bypass": False, "fail_empty": True, **state}
    done, puts, _ = _run(tmp_path, state, calls=calls)
    assert done.returncode == 1, done
    assert f"{stop} (gh answered: nothing)" in done.stderr
    assert len(puts) == (1 if "back" in stop else 0)


def test_a_dry_run_on_an_existing_environment_with_bypass_on_runs_to_its_end(
    tmp_path: Path,
) -> None:
    state = {"owner": USER, "envs": {"paper-vm": _env(bypass=True)}}
    done, puts, _ = _run(tmp_path, state, dry_run=True, whole_section=True)
    assert done.returncode == 0, done
    assert puts == []
    assert "allows administrators to bypass its reviewer, which the owner unticks" in done.stderr
    assert (
        done.stderr.count(
            "[dry-run] so a real run stops here, before main may deploy,"
            " and makes none of the writes listed after this line"
        )
        == 1
    )
    assert done.stderr.index("so a real run stops here") < done.stderr.index(
        "deployment-branch-policies"
    )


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


@pytest.mark.parametrize(
    ("envs", "calls", "stop"),
    [
        ({}, None, "paper-vm, the write that sets the owner's review failed"),
        (
            {"paper-vm": {**_env(), "protection_rules": []}},
            None,
            "paper-vm, the write that sets the owner's review failed",
        ),
        (
            {},
            ["limit_environment_to_main test"],
            "test, the write that limits it to custom branch policies failed",
        ),
    ],
    ids=["new-reviewer", "lost-reviewer", "custom-branch-policies"],
)
def test_a_refused_write_to_an_environment_stops_with_a_line_of_its_own(
    tmp_path: Path, envs: dict, calls: list | None, stop: str
) -> None:
    state = {"owner": USER, "fail_puts": True, "envs": envs}
    done, _, _ = _run(tmp_path, state, calls=calls)
    assert done.returncode == 1, done
    assert f"environment: {stop}, so the script stops here" in done.stderr
    assert done.stderr.count("so the script stops here") == 1
    if calls is None:
        assert "reads back as" not in done.stderr


@pytest.mark.parametrize("status", ["502", "403"])
def test_a_failed_read_of_the_owner_stops_and_names_what_gh_answered(
    tmp_path: Path, status: str
) -> None:
    done, puts, _ = _run(tmp_path, {"owner": "fail", "fail_status": status})
    assert done.returncode == 1, done
    assert "cannot read the owner of o/r, so the script stops here (gh answered:" in done.stderr
    assert f'"status":"{status}"' in done.stderr
    assert "rather than a user" not in done.stderr
    assert puts == []


def test_the_reviewer_is_set_before_main_may_deploy_to_paper_vm_and_checked_after() -> None:
    assert _paper_vm_calls() == [
        "require_owner_review paper-vm before-main",
        "limit_environment_to_main paper-vm",
        "require_owner_review paper-vm",
    ]


def test_paper_vm_is_the_last_environment_the_script_makes() -> None:
    # A first run stops at paper-vm's bypass check, so every other environment comes first,
    # or that stop would leave it unmade.
    text = SCRIPT.read_text()
    calls = list(
        re.finditer(r"^(?:limit_environment_to_main|require_owner_review) \S+.*$", text, re.M)
    )
    environments = [call.group().split()[1] for call in calls]
    assert environments[-3:] == ["paper-vm"] * 3
    assert "paper-vm" not in environments[:-3]
    assert environments.index("paper-promotion") < len(environments) - 3
    assert calls[-1].start() < text.index("# --- Reserved human steps")
    # Every call is at the top level, where the search above sees it, and no line of code but
    # the two functions' and read_environment's, which require_owner_review calls, names an
    # environment's path, so no environment is made, or read, any other way.
    mentions = [
        line
        for line in text.splitlines()
        if re.search(r"\b(?:limit_environment_to_main|require_owner_review)\b", line)
        and not line.lstrip().startswith("#")
        and not re.match(r"(?:limit_environment_to_main|require_owner_review)\(\)", line)
    ]
    assert len(mentions) == len(calls)
    bodies = re.findall(
        r"^(?:limit_environment_to_main|require_owner_review|read_environment)\(\) \{.*?^\}",
        text,
        re.M | re.S,
    )
    assert len(bodies) == 3
    outside = text
    for body in bodies:
        outside = outside.replace(body, "")
    outside = "\n".join(line for line in outside.splitlines() if not line.lstrip().startswith("#"))
    assert "/environments" not in outside
    # A call chained to another on one line, or a file sourced from elsewhere, could make an
    # environment the search above does not see.
    assert not any(re.search(r";|&&|\|\|", call.group()) for call in calls)
    assert not re.search(r"^\s*(?:source|\.)\s", text, re.M)


def test_the_environment_the_script_makes_is_the_one_the_vm_change_role_trusts() -> None:
    roles = (ROOT / "infra" / "modules" / "bootstrap" / "roles.tf").read_text()
    assert ":environment:${local.environment}-vm:job_workflow_ref:" in roles
    paper = (ROOT / "infra" / "paper" / "bootstrap" / "main.tf").read_text()
    assert re.search(r'environment\s*=\s*"paper"', paper)
