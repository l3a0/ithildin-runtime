#!/usr/bin/env bash
#
# Copied into l3a0/ithildin-runtime from scripts/setup-repo.sh in
# l3a0/repo-template at commit 4bb3f7f301300ed3f86a4992e6792fba3f7d3ed7,
# the merge of l3a0/repo-template#26. Three changes are local: this
# paragraph, the closing note naming repo-template's README.md, since this
# repo's README has no seeding section, the `test`, `shadow`, `paper` and
# `paper-vm` environments, which .github/workflows/infra.yml applies each
# environment's infrastructure in, the `paper-promotion` environment, which
# .github/workflows/promote.yml promotes to paper from, and the `test-drift`,
# `shadow-drift` and `paper-drift` environments, which
# .github/workflows/drift.yml checks each environment's account in.
# .github/labels.json comes unchanged from the same commit. "This template"
# below means l3a0/repo-template.
#
# Apply this template's GitHub-side policy to a repository.
#
# Eleven things live on GitHub rather than in tracked files, so a fresh clone of
# the template carries none of them.
#
# 1. The branch ruleset that makes `main` require a pull request, read from
#    .github/rulesets/default.json.
# 2. The label set that the triage rule in CLAUDE.md and the build board
#    expect to exist, read from .github/labels.json.
# 3. CodeQL's default setup, which the ruleset's code scanning rule waits on.
# 4. GitHub Pages, with GitHub Actions as its source, which the build board's
#    reusable workflow deploys to.
# 5. The github-pages environment, limited to deploying from `main`.
# 6. The test environment, limited to `main` the same way, with no reviewer.
# 7. The shadow environment, limited to `main` the same way, with no reviewer.
# 8. The paper environment, limited to `main` the same way, with no reviewer.
# 9. The paper-promotion environment, limited to `main` the same way, with no
#    reviewer.
# 10. The test-drift, shadow-drift and paper-drift environments, each limited
#     to `main` the same way, with no reviewer.
# 11. The paper-vm environment, limited to `main` the same way, with the
#     repository's owner as its one required reviewer, self-review allowed and
#     no administrator bypass, which the owner turns off by hand. A run stops
#     here until the owner has, so it comes last.
#
# Reading the first two from the repo's own files keeps those files the source
# of truth.
#
# It is idempotent. Running it twice updates in place rather than duplicating.
#
# Usage:
#   scripts/setup-repo.sh l3a0/new-repo
#   DRY_RUN=1 scripts/setup-repo.sh l3a0/new-repo
#
# The ruleset requires five status checks by name. Four are jobs in
# .github/workflows/ci.yml: `test`, `replication`, `slow-data` and `docs`. The
# fifth is `infra`, the job in .github/workflows/infra.yml that passes only when
# its OpenTofu checks pass. Renaming a job means editing the
# ruleset JSON and re-running this script, or the required check goes missing
# and a pull request reports a short rollup rather than a failure.
#
# `strict_required_status_checks_policy` is off, so a branch merges without
# being brought up to date with `main` first. What that setting buys is one
# thing: a run is computed against one merge ref, a later merge to the base
# replaces it, and a rollup can read green after the branch underneath it has
# gone stale. What it costs is charged to every branch rather than to the stale
# ones, because any merge to `main` sends all the open branches back for another
# round of checks.
#
# The staleness is real and is handled by reading rather than by blocking.
# CLAUDE.md already requires a session to re-read a rollup whenever the base has
# moved, and that rule does the work this setting was doing, on the branches
# where it matters rather than on all of them.

set -euo pipefail

# A 404 is told apart by its body, `"status":"404"`, which `gh` prints compact
# only while colour is off. With either of these set, it prints the body
# indented and coloured, so every 404 would read as a failed read.
unset CLICOLOR_FORCE GH_FORCE_TTY

repo="${1:-}"
if [[ -z "$repo" ]]; then
  echo "usage: $(basename "$0") <owner/repo>" >&2
  exit 2
fi

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ruleset_file="$root/.github/rulesets/default.json"
labels_file="$root/.github/labels.json"

for file in "$ruleset_file" "$labels_file"; do
  if [[ ! -f "$file" ]]; then
    echo "missing $file" >&2
    exit 1
  fi
done

dry_run="${DRY_RUN:-}"

# The dry-run line goes to stderr. Every call site redirects this function's
# stdout to /dev/null to hide gh's own output, and that redirection swallowed
# the announcement too, so a preview run was indistinguishable from a live one.
run() {
  if [[ -n "$dry_run" ]]; then
    echo "[dry-run] $*" >&2
    return 0
  fi
  "$@"
}

echo "== $repo =="

# --- Ruleset -----------------------------------------------------------------
# Read the rulesets before anything else, because this is the first call that
# proves the repo resolves and that `gh` is logged in and reaches it. On a
# public repository a login without admin reads it too, so admin is first
# tested by the ruleset write. `gh api`
# writes an error body to stdout, so a discarded exit status puts a 404
# document into the id and the script reports "updating ruleset (id {...})"
# before dying on the next call, half applied.
if ! rulesets_json="$(gh api "repos/$repo/rulesets" 2>/dev/null)"; then
  echo "cannot read rulesets for $repo." >&2
  echo "Check the name is right and that gh is logged in (gh auth status)." >&2
  exit 1
fi

# Match on the name rather than an id, since an id belongs to one repository
# and this file is copied between them. Repository rulesets only: an org can
# hand down an inherited ruleset of the same name, and writing to its id fails.
read -r ruleset_name existing_id <<<"$(
  python3 - "$ruleset_file" "$rulesets_json" <<'PY'
import json
import sys

name = json.load(open(sys.argv[1]))["name"]
rulesets = json.loads(sys.argv[2])
ids = [
    str(ruleset["id"])
    for ruleset in rulesets
    if ruleset.get("name") == name and ruleset.get("source_type", "Repository") == "Repository"
]
print(name, ids[0] if ids else "")
PY
)"

if [[ -n "$existing_id" ]]; then
  echo "updating ruleset '$ruleset_name' (id $existing_id)"
  run gh api --method PUT "repos/$repo/rulesets/$existing_id" --input "$ruleset_file" >/dev/null
else
  echo "creating ruleset '$ruleset_name'"
  run gh api --method POST "repos/$repo/rulesets" --input "$ruleset_file" >/dev/null
fi

# --- Labels ------------------------------------------------------------------
# The records land in a temp file rather than arriving through a pipe or a
# process substitution. Neither of those is covered by `set -o pipefail` on the
# reading side, so a labels file that failed to parse printed a traceback,
# created nothing, and still exited 0.
#
# Fields are NUL-separated because a tab-separated read collapses runs of tabs
# and splits on a newline inside a description, which silently turns one label
# into two and invents a second with an empty colour.
labels_stream="$(mktemp)"
trap 'rm -f "$labels_stream"' EXIT

python3 - "$labels_file" >"$labels_stream" <<'PY'
import json
import sys

for label in json.load(open(sys.argv[1])):
    for field in ("name", "color", "description"):
        sys.stdout.write(label[field])
        sys.stdout.write("\0")
PY

# `gh label create --force` updates an existing label rather than failing, so
# the same call covers both cases. Labels the repo already has and this file
# does not name are left alone, because deleting one detaches it from every
# issue that carries it.
label_count=0
while IFS= read -r -d '' name \
  && IFS= read -r -d '' color \
  && IFS= read -r -d '' description; do
  echo "label: $name"
  run gh label create "$name" \
    --repo "$repo" \
    --color "$color" \
    --description "$description" \
    --force >/dev/null
  label_count=$((label_count + 1))
done <"$labels_stream"

if [[ "$label_count" -eq 0 ]]; then
  echo "no labels were applied. $labels_file parsed to nothing." >&2
  exit 1
fi

# --- Code scanning -----------------------------------------------------------
# The ruleset carries a code_scanning rule naming CodeQL, and that rule needs
# CodeQL to actually run. Without default setup enabled, the rule waits on a
# tool that never reports. `actions` is in the language list because the
# workflows are part of the attack surface, not only the Python.
echo "code scanning: CodeQL default setup"
if ! run gh api --method PATCH "repos/$repo/code-scanning/default-setup" \
  --raw-field state=configured \
  --raw-field query_suite=default \
  --raw-field threat_model=remote \
  --raw-field 'languages[]=actions' \
  --raw-field 'languages[]=python' >/dev/null 2>&1; then
  echo "  could not configure CodeQL. It needs code pushed and a language" >&2
  echo "  GitHub recognises, so re-run this script after the first push." >&2
fi

# --- Pages -------------------------------------------------------------------
# The build board's reusable workflow publishes the board on GitHub Pages
# through the github-pages environment, and its deploy job has nowhere to go
# until Pages is on with GitHub Actions as its source rather than a branch.
# The site is read first, so a repository already set that way is left alone.
# One publishing from a branch is left alone too, and the script says so,
# because switching it would take down the site it serves, which is the
# owner's call.
#
# The exit status decides whether a site exists, not the output. A repository
# with no site answers 404, and `gh` prints that error's JSON body to stdout,
# where `--jq` never runs, so the output alone would read as a source type.
if ! pages_type="$(gh api "repos/$repo/pages" --jq .build_type 2>/dev/null)"; then
  pages_type=""
fi
if [[ -z "$pages_type" ]]; then
  echo "pages: enabling, source GitHub Actions"
  run gh api --method POST "repos/$repo/pages" -f build_type=workflow >/dev/null
elif [[ "$pages_type" != "workflow" ]]; then
  echo "pages: left as it is, publishing from a branch ($pages_type)." >&2
  echo "  The build board deploys only with GitHub Actions as the source. Switch it" >&2
  echo "  under Settings > Pages if this site can be replaced, then re-run this script." >&2
else
  echo "pages: already on, source GitHub Actions"
fi

# --- The github-pages environment --------------------------------------------
# The board's triggers all run on `main`, and a run from any other branch must
# not reach the site. GitHub creates the environment when Pages first deploys,
# so the script creates it here instead, limits it to custom branch policies,
# and adds a policy for `main` unless one exists.
#
# The environment is read first, and only one with no branch rule at all is
# written. A PUT rewrites the environment, and GitHub's documentation does not
# say whether it keeps reviewers or a wait timer it is not sent, so an
# environment an owner already limited, to protected branches or to its own
# policies, keeps what it has. A policy already there for another branch is
# left alone too, because removing one is the owner's call. Only a 404 reads as
# an environment, or a list of policies, that does not exist. Any other failed
# read stops the script before it writes, because a write after a read that
# failed would rewrite an environment that already exists, and may drop its
# reviewer. The line that says `main` is allowed prints after the write that
# allows it, so a stop in that write never follows the line.
limit_environment_to_main() {
  local env_name="$1" env_policy branch_policies
  if ! env_policy="$(gh api "repos/$repo/environments/$env_name" \
    --jq '.deployment_branch_policy | if . == null then "none" elif .custom_branch_policies then "custom" else "protected" end' 2>/dev/null)"; then
    if [[ "$env_policy" == *'"status":"404"'* ]]; then
      env_policy="absent"
    else
      echo "environment: $env_name cannot be read, so the script stops here (gh answered: ${env_policy:-nothing})" >&2
      exit 1
    fi
  fi
  case "$env_policy" in
    absent | none)
      echo "environment: $env_name, limiting to custom branch policies"
      if ! run gh api --method PUT "repos/$repo/environments/$env_name" \
        -F 'deployment_branch_policy[protected_branches]=false' \
        -F 'deployment_branch_policy[custom_branch_policies]=true' >/dev/null; then
        echo "environment: $env_name, the write that limits it to custom branch policies failed, so the script stops here" >&2
        exit 1
      fi
      ;;
    protected)
      echo "environment: $env_name already deploys from protected branches only, left as it is"
      ;;
    *)
      echo "environment: $env_name already uses custom branch policies"
      ;;
  esac
  # An environment limited to protected branches has no policy list, and its
  # own rule already decides which branches deploy.
  if [[ "$env_policy" != "protected" ]]; then
    if ! branch_policies="$(gh api "repos/$repo/environments/$env_name/deployment-branch-policies" \
      --jq '.branch_policies[] | select(.type == "branch") | .name' 2>/dev/null)"; then
      if [[ "$branch_policies" == *'"status":"404"'* ]]; then
        branch_policies=""
      else
        echo "environment: $env_name, its branch policies cannot be read, so the script stops here (gh answered: ${branch_policies:-nothing})" >&2
        exit 1
      fi
    fi
    if grep -qx main <<<"$branch_policies"; then
      echo "environment: $env_name already allows main"
    else
      if ! run gh api --method POST "repos/$repo/environments/$env_name/deployment-branch-policies" \
        -f name=main -f type=branch >/dev/null; then
        echo "environment: $env_name, the write that allows main failed, so the script stops here" >&2
        exit 1
      fi
      echo "environment: $env_name, allowing main"
    fi
  fi
}

limit_environment_to_main github-pages

# --- The test environment ---------------------------------------------------
# .github/workflows/infra.yml applies infra/test in this environment, and the
# apply role's trust names it, so only a job on `main` in it reaches the role.
# It has no reviewer, because the merge that starts the apply is already the
# owner's approval. The same rule applies: an environment the owner already
# limited keeps what it has.
limit_environment_to_main test

# --- The shadow environment -------------------------------------------------
# infra.yml applies infra/shadow in this environment, and publish.yml's deploy
# job deploys to shadow from it. The apply and deploy roles' trusts name it, so
# only a job on `main` in it reaches either. It has no reviewer, because a
# merge to `main` deploys to shadow with no second approval. Its secrets, the
# two roles' ARNs, the state bucket and the session-ready route's destination,
# are the owner's to set, as docs/what-a-person-runs.md says, so no tracked
# file names the shadow account.
limit_environment_to_main shadow

# --- The paper environment --------------------------------------------------
# infra.yml applies infra/paper in this environment. The apply role's trust
# names it, so only a job on `main` in it reaches the role. It has no reviewer,
# because the owner's merge is the approval, as on shadow. Its three secrets, the
# apply role's ARN, the state bucket and the push destination's ARN, are the
# owner's to set, as
# docs/what-a-person-runs.md says, so no tracked file names the paper account.
limit_environment_to_main paper

# --- The paper-promotion environment ----------------------------------------
# promote.yml's scheduled job promotes shadow's healthy release to paper in this
# environment. The promotion role's trust names it, so only a job on `main` in
# it reaches the role. It has no reviewer, because the owner's merge is the
# approval and the job runs on a schedule, up to 56 slots a night that would
# each wait for one. The only reviewer available is also the login agents run
# on, so a reviewer would stop nothing that instruction does not. Its two
# secrets, the promotion role's ARN and healthchecks.io's read-only key, are
# the owner's to set, as docs/what-a-person-runs.md says, and no other job
# reads the key.
limit_environment_to_main paper-promotion

# --- The drift environments --------------------------------------------------
# drift.yml's scheduled jobs compare each environment's account with infra/ in
# these, one for each environment. Each drift role's trust names its own, so
# only a job on `main` in it reaches the role, which reads state and the
# account and writes only its report and its metrics. None has a reviewer,
# because the check runs every 15 minutes and changes nothing. Each one's
# secrets, its drift role's ARN and copies of the inputs its environment's
# roots plan with, are the owner's to set, as docs/what-a-person-runs.md says.
limit_environment_to_main test-drift
limit_environment_to_main shadow-drift
limit_environment_to_main paper-drift

# --- The paper-vm environment -----------------------------------------------
# infra.yml's `tofu apply (paper VM)` job changes paper's VM in this
# environment, and the VM change role's trust names it, so only a job on `main` in it
# reaches the role. Reach to paper's VM is reach to paper's broker key, so each
# run waits for the owner's approval. The owner is its one reviewer, and
# "Prevent self-review" stays off: the run a merge starts is triggered by
# whoever merged it, which is always the owner, so with self-review prevented
# no run could ever be approved. Administrators may not bypass the reviewer.
#
# The reviewer is set before `main` may deploy here, so a stop after the script
# writes the reviewer leaves an environment no branch deploys from, never one
# that deploys with no reviewer. The environment is read once, for its
# reviewers, its bypass setting, its branch rule and its wait timer, and is
# written only where the reviewers differ or it has no branch rule. A PUT
# rewrites the environment, so the write sends back the branch rule and the
# wait timer that read found, and with no rule it sends custom branch policies
# with no branch listed. The reviewers are read back after the write, and a
# mismatch stops the script. GitHub's API cannot turn administrator bypass off,
# so where it reads back on, the script stops and says which box the owner
# unticks. `can_admins_bypass` is in no schema GitHub publishes, though a read
# returns it, so a read without it stops the script the same way.
#
# Only a 404 reads as an environment that does not exist. `gh` prints that
# error's body to stdout, so its status decides. Any other failed read stops
# the script before it writes, because a PUT built from a read that failed
# would send defaults in place of what the environment holds.
#
# The reviewer is checked again once `main` may deploy, and set again where it
# is gone, because the write that allows `main`, or a change someone makes by
# hand between the two checks, could drop it. Once a run has allowed `main`, a
# stop on a later run leaves `main` allowed, with the reviewer as the run found
# it or set it.
#
# The first check runs with `before-main` and says so in its last line, so the
# success line prints only once, from the check after `main` may deploy.
#
# read_environment prints three fields separated by tabs: the reviewers as
# "<type>:<id>,... <prevent_self_review> bypass:<bool>", or "none bypass:<bool>"
# with no reviewer rule; the branch rule as JSON; and the wait timer. An
# environment that does not exist prints "absent", "null" and 0, and a read
# that fails otherwise prints "unreadable", then what `gh` answered on one line,
# or "nothing" where it printed nothing, because `read` with a tab in IFS merges
# two tabs in a row and would shift the wait timer into the answer's place.
read_environment() {
  local found
  # shellcheck disable=SC2016 # the $e is jq's, not the shell's
  if found="$(gh api "repos/$repo/environments/$1" --jq \
    '. as $e
     | [$e.protection_rules[]? | select(.type == "required_reviewers")]
     | (if length == 0 then "none"
        else .[0] | "\([.reviewers[] | "\(.type):\(.reviewer.id)"] | sort | join(",")) \(.prevent_self_review)"
        end)
       + " bypass:\($e.can_admins_bypass)"
       + "\t" + ($e.deployment_branch_policy | tojson)
       + "\t" + ([$e.protection_rules[]? | select(.type == "wait_timer") | .wait_timer][0] // 0 | tostring)' \
    2>/dev/null)"; then
    echo "$found"
  elif [[ "$found" == *'"status":"404"'* ]]; then
    printf 'absent\tnull\t0\n'
  else
    found="${found//[$'\t\n']/ }"
    printf 'unreadable\t%s\t0\n' "${found:-nothing}"
  fi
}

require_owner_review() {
  local env_name="$1" stage="${2:-}" owner owner_id owner_type want current branch_rule wait_timer body
  if ! owner="$(gh api "repos/$repo" --jq '"\(.owner.id) \(.owner.type)"' 2>/dev/null)"; then
    echo "environment: $env_name, cannot read the owner of $repo, so the script stops here (gh answered: ${owner:-nothing})" >&2
    exit 1
  fi
  read -r owner_id owner_type <<<"$owner"
  if [[ "$owner_type" != "User" ]]; then
    echo "environment: $env_name, $repo is owned by a $owner_type rather than a user, so no reviewer was set" >&2
    exit 1
  fi
  want="User:$owner_id false"
  IFS=$'\t' read -r current branch_rule wait_timer <<<"$(read_environment "$env_name")"
  if [[ "$current" == "unreadable" ]]; then
    echo "environment: $env_name cannot be read, so the script stops here (gh answered: $branch_rule)" >&2
    exit 1
  fi
  if [[ "$branch_rule" == "null" ]]; then
    branch_rule=""
  fi
  if [[ "${current% bypass:*}" == "$want" && -n "$branch_rule" ]]; then
    echo "environment: $env_name already requires the owner's review, with self-review allowed"
  else
    echo "environment: $env_name, requiring the owner's review, with self-review allowed (was: ${current% bypass:*})"
    if [[ -z "$branch_rule" ]]; then
      branch_rule='{"protected_branches":false,"custom_branch_policies":true}'
    fi
    body="{\"wait_timer\": $wait_timer, \"prevent_self_review\": false, \"reviewers\": [{\"type\": \"User\", \"id\": $owner_id}], \"deployment_branch_policy\": $branch_rule}"
    if ! run gh api --method PUT "repos/$repo/environments/$env_name" --input - >/dev/null <<<"$body"; then
      echo "environment: $env_name, the write that sets the owner's review failed, so the script stops here" >&2
      exit 1
    fi
    if [[ -n "$dry_run" ]]; then
      echo "[dry-run] with the body $body" >&2
      echo "[dry-run] would read $env_name's reviewers back and expect $want, with no administrator bypass" >&2
      if [[ "$stage" == "before-main" && "$current" != *" bypass:false" ]]; then
        echo "[dry-run] $env_name is new or allows administrators to bypass its reviewer, so a real run stops after this write, before main may deploy" >&2
      fi
      return 0
    fi
    IFS=$'\t' read -r current branch_rule _ <<<"$(read_environment "$env_name")"
    if [[ "$current" == "unreadable" ]]; then
      echo "environment: $env_name cannot be read back, so the script stops here (gh answered: $branch_rule)" >&2
      exit 1
    fi
    if [[ "${current% bypass:*}" != "$want" ]]; then
      echo "environment: $env_name reads back as '${current% bypass:*}', not the owner alone with self-review allowed" >&2
      exit 1
    fi
  fi
  if [[ "$current" != *" bypass:false" ]]; then
    if [[ -n "$dry_run" ]]; then
      echo "[dry-run] $env_name allows administrators to bypass its reviewer, which the owner unticks by hand" >&2
      if [[ "$stage" == "before-main" ]]; then
        echo "[dry-run] so a real run stops here, before main may deploy, and makes none of the writes listed after this line" >&2
      fi
      return 0
    fi
    echo "environment: $env_name allows administrators to bypass its reviewer. Untick \"Allow administrators to bypass configured protection rules\" on its page under the repository's Settings, Environments, save, and run this script again" >&2
    exit 1
  fi
  if [[ "$stage" == "before-main" ]]; then
    echo "environment: $env_name holds the owner as its one reviewer with no administrator bypass, before main may deploy"
  else
    echo "environment: $env_name reads back the owner as its one reviewer, with self-review allowed and no administrator bypass"
  fi
}

require_owner_review paper-vm before-main
limit_environment_to_main paper-vm
require_owner_review paper-vm

# --- Reserved human steps ----------------------------------------------------
# A pointer rather than a copy. This script is kept and re-run by every repo
# seeded from the template, so a list written out here goes stale the moment a
# repo renames its package, and then tells its owner to rename a directory
# that no longer exists.
cat <<'NOTES'

Done with the GitHub side. The rest is in repo-template's README.md, under
"Starting a repo from it". Nothing here can guess those.
NOTES
