"""`main`'s ruleset, as `.github/rulesets/default.json` states it.

`scripts/setup-repo.sh` applies it to the repository.
"""

import json
from pathlib import Path

RULESET = Path(__file__).resolve().parents[1] / ".github" / "rulesets" / "default.json"


def test_the_admin_role_bypasses_main_s_rules_on_pull_requests_only() -> None:
    # "always" would let the login agents run on push straight to main, and so change
    # promote.yml, the workflow paper's promotion role trusts, with no pull request.
    (bypass,) = json.loads(RULESET.read_text("utf-8"))["bypass_actors"]
    assert bypass == {"actor_id": 5, "actor_type": "RepositoryRole", "bypass_mode": "pull_request"}


def test_the_ruleset_names_main_as_well_as_the_default_branch() -> None:
    # With the default branch alone, an admin who changed the default branch would take
    # main, and the publish, sign and infra workflows a push to it starts, out of the
    # ruleset. GitHub reads the list as a set, so its order is not pinned.
    include = json.loads(RULESET.read_text("utf-8"))["conditions"]["ref_name"]["include"]
    assert sorted(include) == sorted(["~DEFAULT_BRANCH", "refs/heads/main"])


def test_main_s_ruleset_asks_a_pull_request_to_hold_the_current_main() -> None:
    # With the flag off, two pull requests that each pass against an older main can merge
    # minutes apart and turn main red together, which stops every publish until a fix lands.
    # A merge through the admin role's bypass skips the flag, so this pins the ask, not a refusal.
    (rule,) = [
        r
        for r in json.loads(RULESET.read_text("utf-8"))["rules"]
        if r["type"] == "required_status_checks"
    ]
    assert rule["parameters"]["strict_required_status_checks_policy"] is True
