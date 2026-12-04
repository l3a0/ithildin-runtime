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
