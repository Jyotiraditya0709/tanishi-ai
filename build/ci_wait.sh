#!/bin/bash
# build/ci_wait.sh <pr-number | branch>   Waits until every check has finished, then prints them and exits 0 only if all passed.
# `gh pr checks --watch` can return while a check is still pending; never merge on its exit code alone.
export GH_TOKEN="${GH_TOKEN:-$(gh auth token -u Jyotiraditya0709)}"
target="$1"
for _ in $(seq 120); do
  if [[ "$target" =~ ^[0-9]+$ ]]; then
    states=$(gh pr checks "$target" --json state --jq '.[].state' 2>/dev/null)
  else
    states=$(gh run list --branch "$target" --limit 1 --json status,conclusion --jq '.[] | if .status=="completed" then (.conclusion|ascii_upcase) else "PENDING" end' 2>/dev/null)
  fi
  if [[ -n "$states" ]] && ! grep -qvE '^(SUCCESS|FAILURE|CANCELLED|SKIPPED|NEUTRAL|TIMED_OUT|ACTION_REQUIRED|STALE|ERROR)$' <<<"$states"; then
    echo "$states" | sort | uniq -c
    ! grep -qvE '^(SUCCESS|SKIPPED|NEUTRAL)$' <<<"$states"
    exit $?
  fi
  sleep 30
done
echo "timed out waiting for checks"; exit 2
