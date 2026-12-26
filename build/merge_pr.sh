#!/bin/bash
# build/merge_pr.sh <pr-number>   The only way the run merges a pull request.
# Refuses unless the PR is open, mergeable, has at least one check, and every check has finished green.
# Until branch protection is on, this is what makes merging before CI impossible for the run.
set -u
export GH_TOKEN="${GH_TOKEN:-$(gh auth token -u Jyotiraditya0709)}"
pr="${1:?usage: build/merge_pr.sh <pr-number>}"
[[ "$pr" =~ ^[0-9]+$ ]] || { echo "refused: '$pr' is not a PR number"; exit 2; }

"$(dirname "$0")/ci_wait.sh" "$pr" || { echo "refused: PR #$pr does not have every check green"; exit 1; }

# Read again right before merging: a push after the wait would start new checks.
states=$(gh pr checks "$pr" --json state --jq '.[].state')
if [[ -z "$states" ]] || grep -qvE '^(SUCCESS|SKIPPED|NEUTRAL)$' <<<"$states"; then
  echo "refused: PR #$pr checks changed since the wait:"; echo "$states" | sort | uniq -c; exit 1
fi
# GitHub computes mergeability lazily and answers UNKNOWN for a while: ask again before deciding.
for _ in $(seq 12); do
  info=$(gh pr view "$pr" --json state,mergeable,headRefOid --jq '"\(.state) \(.mergeable) \(.headRefOid)"')
  read -r state mergeable head <<<"$info"
  [[ "$mergeable" != "UNKNOWN" ]] && break
  sleep 5
done
[[ "$state" == "OPEN" ]] || { echo "refused: PR #$pr is $state"; exit 1; }
[[ "$mergeable" == "MERGEABLE" ]] || { echo "refused: PR #$pr is $mergeable (merge origin/main into it first)"; exit 1; }

# --match-head-commit: GitHub refuses if the branch moved after the checks we just read.
gh pr merge "$pr" --merge --match-head-commit "$head" || { echo "refused by GitHub"; exit 1; }
echo "merged PR #$pr at $head"
