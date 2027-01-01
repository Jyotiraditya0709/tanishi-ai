# Swarm mechanics (Claude Code 2.1.358, GitHub)
Checked 2027-01-01 against the official docs. Use this instead of searching the web.
`UNVERIFIED` marks what the docs did not confirm. The code blocks were not executed: test the hook and the loop once before the swarm depends on them.

## Skills
- Project skills: `.claude/skills/<name>/SKILL.md`, committed. Personal: `~/.claude/skills/<name>/SKILL.md`. On a name clash, personal beats project.
- At start Claude sees only names and descriptions. The body loads when the skill is invoked and stays in context. Files in `references/` load only when read, so name each one in `SKILL.md` and say when to read it. Keep `SKILL.md` under 500 lines.
- After compaction only the first 5,000 tokens of each invoked skill return (25,000 for all). Put rules first.
- `---` must be line 1. Broken YAML loads the skill with no fields set. Check with `claude plugin validate .claude/skills`.

| Frontmatter field | Meaning |
|---|---|
| `name`, `description`, `when_to_use` | Only `description` is recommended. With `when_to_use` it is cut at 1,536 characters |
| `disable-model-invocation: true` | Claude cannot start it on its own, and it cannot be preloaded into a subagent |
| `user-invocable: false` | Only Claude can run it |
| `allowed-tools`, `disallowed-tools` | Pre-approve or block tools while the skill is active |
| `model`, `effort` | Override for the turn. `effort`: `low`, `medium`, `high`, `xhigh`, `max` |
| `context: fork`, `agent`, `background` | Run in a subagent. `claude -p` always waits for the result |
| `paths`, `hooks`, `shell`, `arguments`, `argument-hint` | Activation globs, scoped hooks, shell, arguments |
| `metadata`, `license`, `compatibility` | Accepted, no effect |

**Do subagents see project skills?** Yes, through the `Skill` tool, with no extra setup. But an agent file with a `tools` list that omits `Skill` cannot invoke any. `skills:` in the agent file preloads the full `SKILL.md` at startup (first 32 names): use it when the agent must not miss the content. It still has to `Read` the files in `references/`.

## Custom subagents: `.claude/agents/*.md`
```markdown
---
name: builder
description: Implements one spec entry in its own worktree. Never edits tests or exams.
tools: Read, Edit, Write, Bash, Grep, Glob, Skill
model: sonnet
effort: medium
isolation: worktree
background: true
maxTurns: 150
skills: [tanishi-reference]
---
You implement one entry. Commit and push early. Report the branch, commit SHA and test output.
```
- Required: `name`, `description`. Optional: `tools`, `disallowedTools`, `model`, `permissionMode`, `maxTurns`, `autoCompactWindow`, `skills`, `mcpServers`, `hooks`, `memory`, `background`, `omitClaudeMd`, `effort`, `isolation`, `color`, `initialPrompt`, `experimental`. Unknown fields are ignored silently.
- `model`: `sonnet`, `opus`, `haiku`, `fable`, a full ID such as `claude-opus-5-6`, or `inherit`. Order: value on the Agent call, this field, `CLAUDE_CODE_SUBAGENT_MODEL`, the parent's model.
- `effort`: the `CLAUDE_CODE_EFFORT_LEVEL` variable beats it, so leave that variable unset.
- `permissionMode` is ignored when the lead runs in auto mode. Every subagent is then in auto mode too.
- `background: true` keeps the agent in the background even if the lead asks to wait. Leave it out for agents whose result the lead needs next, such as a verifier.
- `disallowedTools: Bash(git push *)` removes all of Bash, not one command. Use `permissions.deny` for one command.
- Subagents may nest 3 layers deep. Omit `Agent` from `tools` to stop it. Built-in Explore and Plan agents do not load `CLAUDE.md`.

### `isolation: worktree`
- Created under `.claude/worktrees/` (add it to `.gitignore`), branched from the **remote default branch**, not the lead's `HEAD`. Unpushed work is missing unless settings have `{"worktree": {"baseRef": "head"}}`.
- Claude Code refreshes that remote branch only if nothing was fetched in the last 24 hours. Run `git fetch origin` after every landing, or new worktrees start from old code.
- Ignored files are not copied. List what is needed (such as `.env`) in `.worktreeinclude`, and create the virtualenv again in each worktree.
- Kept if it has changes or commits. A clean one may be deleted when the agent finishes. Worktrees made by `claude -p --worktree` are not cleaned up when the run ends.

### Concurrency limit
Default: **64** running subagents per session, or 32 on a machine with 4 GB of memory or less. Change it with `CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS`. A 16 GB laptop and a shared plan run out long before 64, so set a small number.

## Headless leads: start them so nothing is lost
```bash
unset ANTHROPIC_API_KEY                               # with -p, a key always beats the Max login
export CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS=0         # default: background agents stopped after 10 min
export CLAUDE_CODE_RETRY_WATCHDOG=1                   # wait for usage limits to reset instead of failing
export CLAUDE_CODE_RETRY_WATCHDOG_USAGE_LIMIT_RECHECK_MS=900000
export CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS="${WIDTH:-6}"
export BASH_DEFAULT_TIMEOUT_MS=600000                 # default is 2 minutes
claude -p "/goal $(cat goal.txt)" --permission-mode auto --permission-prompts none \
  --output-format stream-json --verbose > "$LOG" 2> "$LOG.err"
```
- `claude -p` stays open for background subagents, but by default stops them **10 minutes after the lead's last turn** and discards partial work, still with exit code 0. The sign is a stderr line starting `Background tasks still running`.
- With the cap at `0` a hung agent can hold the run open, so the outer loop needs its own time limit.
- `/goal` is not evaluated while background work runs. A check-in is due after 30 minutes (`CLAUDE_CODE_GOAL_CHECKIN_MINUTES`), and with `-p` it comes only at the end of a turn.
- The goal evaluator is a small model that reads the conversation and runs nothing. Write conditions that command output can prove, plus a stop such as `or stop after 40 turns`. Limit: 8,000 characters since 2.1.354.
- To stop a run, send SIGINT first. SIGTERM (exit 143) leaves the turn unfinished. To continue: `claude -p "continue" --resume "$session_id"`. An active goal comes back with its turn count and timer reset.
- Check `is_error` in the `result` message. On an API error `subtype` still says `success`.
- Never use `--bare` for leads: it skips hooks, skills, agents and `CLAUDE.md`, turns background agents off and ignores the Max login.
- Have builders commit and push early. A pushed branch survives every failure above.

## Hook that stops builders editing tests
Put it in `.claude/settings.json`, not in the agent file. Hooks in a project agent's frontmatter do **not** run under `-p` unless the folder was trusted in an interactive session.
```json
{"hooks": {"PreToolUse": [{
  "matcher": "Edit|Write|NotebookEdit|Bash",
  "hooks": [{"type": "command", "command": "python3",
             "args": ["${CLAUDE_PROJECT_DIR}/.claude/hooks/guard_tests.py"],
             "timeout": 10, "onFailure": "block"}]
}]}}
```
```python
"""PreToolUse guard. Exit 2 blocks the call and shows stderr to the agent."""
import json, os, re, sys

ROLES = {"builder"}              # `name` values from .claude/agents/*.md
GUARDED = {"tests", "exams"}     # directory names, at any depth
NAMES = "|".join(sorted(GUARDED))
NAMED = re.compile(rf"(?:^|[\s\"'=/:])(?:{NAMES})(?:/|[\s\"']|$)", re.I)
REDIRECT = re.compile(rf">>?\s*[\"']?\S*\b(?:{NAMES})\b", re.I)
VERB = re.compile(r"\b(tee|rm|mv|cp|ln|dd|touch|truncate|patch|rsync)\b"
                  r"|\b(sed|perl)\b.*\s-\w*i|\bgit\s+(apply|checkout|restore|rm|mv)\b")

def blocked(data):
    if data.get("agent_type") not in ROLES:
        return None
    args = data["tool_input"]
    if data["tool_name"] in ("Bash", "Monitor"):
        for part in re.split(r"&&|\|\|?|;|\n", args.get("command", "")):
            if REDIRECT.search(part) or (NAMED.search(part) and VERB.search(part)):
                return part.strip()
        return None
    path = args.get("file_path") or args.get("notebook_path") or ""
    real = os.path.realpath(os.path.join(data.get("cwd", "."), path))
    return real if GUARDED & {p.lower() for p in real.split(os.sep)} else None

try:
    hit = blocked(json.load(sys.stdin))
except Exception as exc:         # fail closed
    hit = f"unreadable hook input: {exc}"
if hit:
    print(f"Blocked: builders may not change tests or exams ({hit}). "
          "Fix the source, or tell the lead the test is wrong.", file=sys.stderr)
    sys.exit(2)
```
- Only exit code **2** blocks. Exit 1, a missing script or a timeout lets the call through unless `onFailure` is `"block"`.
- `agent_type` is the agent's `name`. It is absent in the lead unless the lead was started with `--agent`.
- `file_path` is always absolute, so a repo stored under a folder named `tests` is blocked entirely. `${CLAUDE_PROJECT_DIR}` stays the lead's start folder, so editing the copy in a worktree does not change the live hook.
- The Bash check is a tripwire, not a wall: `cd tests && rm x`, a patch file or a Python script gets past it. The real gate is a CI step that lets only `exam/...` and `land/...` branches change tests (checkout with `fetch-depth: 0`):
```yaml
- if: ${{ github.event_name == 'pull_request' && !startsWith(github.head_ref, 'exam/') && !startsWith(github.head_ref, 'land/') }}
  run: test -z "$(git diff --name-only "origin/$GITHUB_BASE_REF...HEAD" -- tests exams)"
```

## Permission deny rules
```json
{"permissions": {"deny": [
  "Read(**/exam-vault/**)", "Edit(**/exam-vault/**)", "Read(~/.ssh/**)",
  "Bash(git push --force*)", "Bash(git push * --force*)", "Bash(gh pr merge *--admin*)"
]}}
```
- Order is deny, ask, allow. A deny in any settings file wins in every mode, and an allow rule cannot make an exception.
- Path rules work only as `Read(...)` and `Edit(...)`. `Write(path)`, `Grep(path)` and `Glob(path)` match nothing.
- `/x` is the session's start folder, `//x` the filesystem root, `~/x` home. `Edit(/tests/**)` therefore misses copies inside `.claude/worktrees/`. Use `**/`.
- Deny rules apply to **every** agent in the session, examiners included. For one role, use the hook.
- Bash rules match the command text: `git -C . push` and `sh -c '...'` slip past. Only the sandbox is an operating-system limit.
- Under `-p`, project `permissions.allow` rules are ignored until the folder is trusted. Deny rules and settings-file hooks still apply.

## Max plan usage limits
- There is a 5-hour session limit and a weekly limit, each shared by all models. Opus or Sonnet can also have its own limit. `/usage` shows them. A burst can use up the week before the session window resets. UNVERIFIED: the exact size of each limit.
- The automatic "wait and continue" exists only in interactive sessions. For `-p`, `CLAUDE_CODE_RETRY_WATCHDOG=1` is the documented way to wait. Without it, a limit ends the run with `is_error: true`, and background agents that hit it are marked failed.
- `CLAUDE_CODE_RETRY_WATCHDOG_MAX_USAGE_LIMIT_WAIT_MS` caps the wait, so a weekly limit does not hold a run for days. If usage credits are on, work continues past the limit and costs money: the owner sets that and its monthly cap in claude.ai settings.
- UNVERIFIED: whether the 10-minute subagent stall timer (`CLAUDE_ASYNC_AGENT_STALL_TIMEOUT_MS`) fires while an agent waits for a reset.
- To use less, in order: fewer agents at once, `model: sonnet` or `haiku` for routine roles, lower `effort`, fresh sessions instead of long ones, short reports to the lead.

Slow down between rounds, from the last `rate_limit_event` in the log. UNVERIFIED: the unit of `resetsAt`. Seconds is assumed, so print one value first.
```bash
info=$(jq -cs '[.[]|select(.type=="rate_limit_event")]|last|.rate_limit_info // {}' "$LOG")
case "$(jq -r '.status // "allowed"' <<<"$info")" in
  rejected) wait=$(( $(jq -r '.resetsAt // 0' <<<"$info") - $(date +%s) + 60 ))
            if [ "$wait" -gt 0 ]; then sleep "$wait"; else sleep 1800; fi ;;
  allowed_warning) export WIDTH=2 ;;
  *) export WIDTH=6 ;;
esac
```

## GitHub Actions on a free public repo
- Standard runners are free and unlimited on public repos. `ubuntu-latest` has 4 CPUs and 16 GB. GitHub Free runs **20 jobs at once** (5 on macOS). With 4 jobs per PR, 5 PRs run in parallel and the rest queue.
- PRs already run in parallel. Only a shared `concurrency` group makes them wait or cancel each other, so put the PR number in it:
```yaml
on: {pull_request: {}, push: {branches: [main]}}
concurrency:
  group: ${{ github.workflow }}-${{ github.event.pull_request.number || github.run_id }}
  cancel-in-progress: ${{ github.event_name == 'pull_request' }}
jobs:                                   # lint, unit and serial: independent jobs, no `needs`
  gates:
    if: ${{ always() }}
    needs: [lint, unit, serial]
    runs-on: ubuntu-latest
    steps:
      - if: ${{ contains(needs.*.result, 'failure') || contains(needs.*.result, 'cancelled') || contains(needs.*.result, 'skipped') }}
        run: exit 1
```
- Without `always()`, a failed dependency makes `gates` *skipped*, and a skipped required check counts as passed.
- Never put `paths:` filters on the workflow that holds `gates`: a skipped workflow leaves the check pending and blocks the PR. Keep the job name `gates` unique across workflows. `workflow_dispatch` runs do not satisfy it.
- No CI runs on a PR with a merge conflict. Merge queue needs an organization-owned repo. On a personal account use the branch below.

## Land many PRs through one branch
```bash
git fetch origin && git switch -c land/batch-01 origin/main
for n in 53 54 55; do
  git fetch origin "pull/$n/head"
  git merge --no-ff --no-edit FETCH_HEAD || { git merge --abort; echo "skipped #$n: conflict"; }
done
git push -u origin land/batch-01
gh pr create --base main --head land/batch-01 --title "Land batch 01" --body "Lands #53 #54 #55"
sleep 30                                 # give the checks time to appear
gh pr checks land/batch-01 --watch --fail-fast &&
  gh pr merge land/batch-01 --merge --match-head-commit "$(git rev-parse HEAD)"
```
- Use `--merge` only. GitHub marks the original PRs merged because their commits become reachable from `main`. Squash or rebase makes new commits and leaves them open. "Require linear history" must be off.
- A PR that got new commits after you merged its head stays open. Originals are marked merged even if their own checks never passed, so verify each one before it joins.
- If the batch fails, split it in half and repeat until the cause is found.

## Gotchas
- **Auto mode blocks "merging a pull request no human has approved" by default**, even with zero required approvals on GitHub. The owner decides whether leads may merge, and adds an allow rule such as `Bash(gh pr merge *)` or an `autoMode.allow` sentence (keep `"$defaults"`) to `~/.claude/settings.json`. Agents must not add it. `autoMode` in project settings is not read.
- Auto mode also blocks force push, `git reset --hard`, `git checkout -- .`, amending pushed commits, disabling CI checks and weakening a security test. It drops broad allow rules such as `Bash(*)`, `Bash(python*)` and any `Agent` rule.
- With `-p`, a blocked action is denied and the run carries on. Look for `permission_denied` messages in the log.
- New or edited files in `.claude/agents/` load within seconds. An agent's writes to `.claude/` go to the auto mode classifier.
- With `-p`, a nested background agent that outlives its parent reports to the lead instead.

## Sources (checked 2027-01-01)
- Claude Code: [skills](https://code.claude.com/docs/en/skills), [subagents](https://code.claude.com/docs/en/sub-agents), [worktrees](https://code.claude.com/docs/en/worktrees), [headless](https://code.claude.com/docs/en/headless), [goal](https://code.claude.com/docs/en/goal), [hooks](https://code.claude.com/docs/en/hooks), [permissions](https://code.claude.com/docs/en/permissions), [permission modes](https://code.claude.com/docs/en/permission-modes), [auto mode config](https://code.claude.com/docs/en/auto-mode-config), [changelog](https://code.claude.com/docs/en/changelog)
- Limits: [retry settings](https://code.claude.com/docs/en/errors#tune-retry-behavior), [usage limits](https://code.claude.com/docs/en/errors#youve-hit-your-session-limit), [waiting for a reset](https://code.claude.com/docs/en/interactive-mode#wait-for-a-usage-limit-to-reset), [environment variables](https://code.claude.com/docs/en/env-vars), [rate limit event](https://code.claude.com/docs/en/agent-sdk/typescript#sdkratelimitevent)
- GitHub: [Actions limits](https://docs.github.com/en/actions/reference/limits), [runners](https://docs.github.com/en/actions/reference/runners/github-hosted-runners), [concurrency](https://docs.github.com/en/actions/how-tos/write-workflows/choose-when-workflows-run/control-workflow-concurrency), [required checks](https://docs.github.com/en/pull-requests/how-tos/merge-and-close-pull-requests/troubleshooting-required-status-checks), [pull request merges](https://docs.github.com/en/pull-requests/reference/pull-request-merges), [merge queue](https://docs.github.com/en/repositories/configuring-branches-and-merges-in-your-repository/configuring-pull-request-merges/managing-a-merge-queue), [gh pr merge](https://cli.github.com/manual/gh_pr_merge), [gh pr checks](https://cli.github.com/manual/gh_pr_checks)
