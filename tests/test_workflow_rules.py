"""The workflow lint: the rules every GitHub Actions workflow here keeps, for #322 and #32.

A job holding `id-token: write` can mint a token that an AWS role trusts, and a job in a
GitHub environment reaches every role that trusts its workflow file there. So a workflow
added or widened later would pass every check its own pull request runs, while reaching a
role on its first run on `main`. These cases read every file under `.github/workflows/`
and fail one that breaks the rules of docs/architecture/07-deployment.md's environment
rule 6, "GitHub's tokens reach a role only from one workflow file on `main`", and of
"What else the build pins and keeps out".

1. A workflow sets `permissions` at its top, and grants no write there.
2. A job that holds a write or `id-token: write`, or runs in a GitHub environment, is one
   `WRITERS` names, with exactly those scopes and that environment. Adding one is a change
   to this file, which a review reads beside 07-deployment.md's table of who holds what.
3. Such a job runs only on a push or a manual dispatch on `main`: its workflow runs on a
   push to `main` alone, or the job's `if` names both.
4. No workflow runs on `pull_request_target`, `workflow_run`, `issues` or
   `issue_comment`, the triggers that run `main`'s code on a stranger's event.
5. Every action, and every workflow called from another repository, is pinned to a full
   commit hash.
6. Every checkout sets `persist-credentials: false`, so no later step finds the token in
   `.git/config`.

Two workflows predate the lint and break a rule it cannot fail today. `EXCEPTIONS` names
each with its reason, and a case holds each to the narrow shape that keeps the reason
true. Neither reaches an AWS role. The lint is a test in the required `test` check rather
than a general tool, because it states this repository's own list of the jobs that may
hold a token, which no general tool knows, and needs no new dependency. The price is that
it checks only these rules, and not, say, an event value written into a `run:` script.
"""

from __future__ import annotations

import copy
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
SHA_PIN = re.compile(r"[\w.-]+/[\w.-]+(/[\w./-]+)?@[0-9a-f]{40}")
UNSAFE_TRIGGERS = {"pull_request_target", "workflow_run", "issues", "issue_comment"}
ON_MAIN = "github.ref == 'refs/heads/main'"

# Each job that holds a write or a token, or runs in a GitHub environment: its scopes
# and its environment. 07-deployment.md's "Which job holds which permission" says why.
WRITERS: dict[tuple[str, str], tuple[frozenset[str], str | None]] = {
    # The test role trusts publish.yml on main outside any environment.
    ("publish.yml", "aws"): (frozenset({"id-token"}), None),
    # The call of sign.yml, which narrows nothing it grants.
    ("publish.yml", "publish"): (frozenset({"packages", "attestations", "id-token"}), None),
    ("sign.yml", "publish"): (frozenset({"packages", "attestations", "id-token"}), None),
    # The deploy role trusts publish.yml on main in the shadow environment.
    ("publish.yml", "deploy"): (frozenset({"id-token"}), "shadow"),
    # Each apply role trusts infra.yml on main in its own environment.
    ("infra.yml", "apply"): (frozenset({"id-token"}), "test"),
    ("infra.yml", "apply-shadow"): (frozenset({"id-token"}), "shadow"),
    # Pages trusts the token, through the github-pages environment, which admits main
    # alone. EXCEPTIONS says why the board's triggers are allowed.
    ("board.yml", "board"): (frozenset({"pages", "id-token"}), None),
}

EXCEPTIONS = {
    "ci.yml": (
        "Its actions are pinned by version, which Dependabot moves, and its checkouts keep "
        "the token. It holds no token, no write and no environment, so it reaches no role."
    ),
    "board.yml": (
        "The build board's caller, copied from l3a0/repo-template. It runs on issue, "
        "comment and pull request events to rebuild the page, and its reusable workflow "
        "checks out no pull request's code and reads no event payload. Its token reaches "
        "Pages alone, through the github-pages environment, which admits main alone."
    ),
}


def _workflows() -> dict[str, dict]:
    files = sorted([*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")])
    return {f.name: yaml.safe_load(f.read_text(encoding="utf-8")) for f in files}


def _triggers(loaded: dict) -> dict:
    # PyYAML reads the key `on` as True.
    on = loaded[True]
    if isinstance(on, str):
        return {on: None}
    if isinstance(on, list):
        return dict.fromkeys(on)
    return on


def _held(job: dict) -> frozenset[str]:
    granted = job.get("permissions") or {}
    if isinstance(granted, str):
        return frozenset({"*"}) if granted == "write-all" else frozenset()
    return frozenset(scope for scope, level in granted.items() if level == "write")


def _main_only(name: str, loaded: dict, job: dict) -> bool:
    triggers = _triggers(loaded)
    if triggers == {"push": {"branches": ["main"]}}:
        return True
    condition = job.get("if") or ""
    return ON_MAIN in condition and (
        "github.event_name == 'push'" in condition
        or "github.event_name == 'workflow_dispatch'" in condition
    )


def problems(name: str, loaded: dict) -> list[str]:
    """Every rule the workflow breaks, as one line each."""
    found = []
    top = loaded.get("permissions")
    if top is None:
        found.append(f"{name} sets no permissions at its top")
    elif top == "write-all" or (isinstance(top, dict) and "write" in top.values()):
        found.append(f"{name} grants a write at its top")
    unsafe = UNSAFE_TRIGGERS & set(_triggers(loaded))
    if unsafe and name != "board.yml":
        found.append(f"{name} runs on {', '.join(sorted(unsafe))}")
    for job_name, job in loaded["jobs"].items():
        where = f"{name}:{job_name}"
        held, environment = _held(job), job.get("environment")
        if isinstance(environment, dict):
            environment = environment.get("name")
        if held or environment:
            if WRITERS.get((name, job_name)) != (held, environment):
                found.append(
                    f"{where} holds {sorted(held)} in environment {environment}, "
                    "which WRITERS does not name"
                )
            if name != "board.yml" and not _main_only(name, loaded, job):
                found.append(f"{where} holds a write or a token on more than a push to main")
        uses = job.get("uses")
        if uses and not uses.startswith("./.github/workflows/") and not SHA_PIN.fullmatch(uses):
            found.append(f"{where} calls {uses}, which is not pinned to a commit")
        for step in job.get("steps", []):
            action = step.get("uses")
            if action is None or name == "ci.yml":
                continue
            if not SHA_PIN.fullmatch(action):
                found.append(f"{where} uses {action}, which is not pinned to a commit")
            if action.startswith("actions/checkout@"):
                if (step.get("with") or {}).get("persist-credentials") is not False:
                    found.append(f"{where} checks out without persist-credentials: false")
    return found


@pytest.mark.parametrize("name", sorted(_workflows()))
def test_every_workflow_keeps_the_rules(name: str) -> None:
    assert problems(name, _workflows()[name]) == []


def test_every_writer_the_lint_names_exists() -> None:
    """A writer left in WRITERS after its job is gone would admit a new job of that name."""
    loaded = _workflows()
    for name, job in WRITERS:
        assert job in loaded[name]["jobs"], f"{name}:{job}"


def test_each_exception_keeps_the_shape_its_reason_rests_on() -> None:
    loaded = _workflows()
    assert set(EXCEPTIONS) <= set(loaded)
    for job_name, job in loaded["ci.yml"]["jobs"].items():
        # No token, no write and no environment, so nothing an unpinned action does
        # reaches a role.
        assert not _held(job) and "environment" not in job, f"ci.yml:{job_name}"
    assert UNSAFE_TRIGGERS & set(_triggers(loaded["ci.yml"])) == set()
    (board,) = loaded["board.yml"]["jobs"].values()
    # One job, calling the template's reusable workflow by commit, with no steps here.
    assert "steps" not in board and SHA_PIN.fullmatch(board["uses"])
    assert board["uses"].startswith("l3a0/repo-template/.github/workflows/build-board.yml@")


def _publish() -> dict:
    return copy.deepcopy(_workflows()["publish.yml"])


def _break_trigger(w: dict) -> None:
    w[True]["workflow_run"] = {"workflows": ["CI"]}


def _break_top(w: dict) -> None:
    w["permissions"] = {"contents": "write"}


def _drop_top(w: dict) -> None:
    del w["permissions"]


def _new_token_job(w: dict) -> None:
    w["jobs"]["extra"] = {"permissions": {"id-token": "write"}, "steps": []}


def _new_shadow_job(w: dict) -> None:
    w["jobs"]["extra"] = {"environment": "shadow", "steps": []}


def _widen_deploy(w: dict) -> None:
    w["jobs"]["deploy"]["permissions"]["contents"] = "write"


def _move_deploy(w: dict) -> None:
    w["jobs"]["deploy"]["environment"] = {"name": "test"}


def _unpin(w: dict) -> None:
    w["jobs"]["deploy"]["steps"][0]["uses"] = "actions/checkout@v7"


def _keep_token(w: dict) -> None:
    del w["jobs"]["deploy"]["steps"][0]["with"]["persist-credentials"]


def _widen_trigger(w: dict) -> None:
    w[True]["pull_request"] = None


@pytest.mark.parametrize(
    ("breaks", "said"),
    [
        (_break_trigger, "runs on workflow_run"),
        (_break_top, "grants a write at its top"),
        (_drop_top, "sets no permissions at its top"),
        (_new_token_job, "publish.yml:extra holds ['id-token']"),
        (_new_shadow_job, "publish.yml:extra holds [] in environment shadow"),
        (_widen_deploy, "publish.yml:deploy holds ['contents', 'id-token']"),
        (_move_deploy, "publish.yml:deploy holds ['id-token'] in environment test"),
        (_unpin, "uses actions/checkout@v7, which is not pinned"),
        (_keep_token, "checks out without persist-credentials: false"),
        (_widen_trigger, "holds a write or a token on more than a push to main"),
    ],
)
def test_the_lint_fails_each_break(breaks, said: str) -> None:
    broken = _publish()
    breaks(broken)
    assert any(said in line for line in problems("publish.yml", broken)), problems(
        "publish.yml", broken
    )


def test_a_job_s_own_condition_keeps_a_token_to_main() -> None:
    infra = copy.deepcopy(_workflows()["infra.yml"])
    assert problems("infra.yml", infra) == []
    infra["jobs"]["apply-shadow"]["if"] = "github.event_name == 'push'"
    assert problems("infra.yml", infra) == [
        "infra.yml:apply-shadow holds a write or a token on more than a push to main"
    ]


def test_a_new_workflow_takes_no_exception() -> None:
    lint_pin = copy.deepcopy(_workflows()["ci.yml"])
    # ci.yml's own text, under any other name, fails for every unpinned action.
    assert any("not pinned" in line for line in problems("new.yml", lint_pin))
    assert any("persist-credentials" in line for line in problems("new.yml", lint_pin))
    board = copy.deepcopy(_workflows()["board.yml"])
    assert any("runs on" in line for line in problems("new.yml", board))
