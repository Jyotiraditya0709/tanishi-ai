#!/bin/bash
# build/start_sprint.sh: get this Mac ready and start the 48-hour sprint (build/l3/SPRINT.md). Run by the owner.
#
#   build/start_sprint.sh --check    look only: install nothing, push nothing, start nothing
#   build/start_sprint.sh            install the tools, push this branch, open its pull request, start the swarm
#   build/start_sprint.sh --stop     stop the swarm
#
# It never merges, never changes GitHub or Claude settings, and never opens your data.
set -u
REPO="$(cd "$(dirname "$0")/.." && pwd)"; cd "$REPO" || exit 1
LOGS="${TANISHI_RUN_LOGS:-$HOME/Personal/tanishi-run-logs}"
GH_REPO="Jyotiraditya0709/tanishi-ai"; GH_USER="Jyotiraditya0709"
HOURS="${SPRINT_HOURS:-48}"
PY="$REPO/.venv/bin/python"
# Versions checked on PyPI for Python 3.12 on macOS, 1 January 2027.
TOOLS=(uv==0.14.0 pytest-xdist==3.9.0 ty==1.5.0 playwright==1.66.1 pytest-playwright==0.10.0
       pyobjc-framework-ApplicationServices==13.1)
mode="${1:-start}"; bad=0
ok()   { echo "  ok    $*"; }
warn() { echo "  note  $*"; }
fail() { echo "  STOP  $*"; bad=1; }

if [ "$mode" = "--stop" ]; then
  pid=$(cat "$LOGS/sprint-pgid" 2>/dev/null)
  [[ "$pid" =~ ^[0-9]+$ ]] && kill -0 -- "-$pid" 2>/dev/null || { echo "the swarm is not running"; exit 0; }
  kill -INT -- "-$pid"; echo "stopping"; 
  for _ in $(seq 60); do kill -0 -- "-$pid" 2>/dev/null || { echo "stopped"; rm -f "$LOGS/sprint-pgid"; exit 0; }; sleep 1; done
  echo "still closing after a minute. Force it with: kill -TERM -- -$pid"; exit 1
fi
[ "$mode" = "start" ] || [ "$mode" = "--check" ] || { echo "usage: build/start_sprint.sh [--check|--stop]"; exit 2; }

echo "Checking this Mac"
branch=$(git branch --show-current)
[ "$branch" = "agent/land/sprint" ] && ok "on branch $branch" || fail "switch first: git switch agent/land/sprint (you are on '$branch')"
[ -z "$(git status --porcelain --untracked-files=no)" ] && ok "no uncommitted changes" || fail "you have uncommitted changes: git status"
[ -d "$LOGS/lock" ] && fail "a swarm is already running, or crashed. If none is running: rm -r '$LOGS/lock'" || ok "no other swarm is running"
login=$(env -u ANTHROPIC_API_KEY -u ANTHROPIC_AUTH_TOKEN claude auth status 2>/dev/null)
for c in claude gh git; do command -v "$c" >/dev/null && ok "$c found" || fail "$c is not installed"; done
case "$(grep -oE '"authMethod": *"[^"]*"' <<<"$login" | cut -d'"' -f4)" in
  claude.ai|oauth_token) ok "Claude is signed in with your subscription" ;;
  "") warn "could not read how Claude is signed in. Check that 'claude auth status' says claude.ai" ;;
  *) fail "Claude is not signed in with your subscription. Run: claude auth login" ;;
esac
if [ -x "$PY" ]; then
  ok "$("$PY" --version) in .venv"
  "$PY" - <<'P' && ok "SQLite is a safe version" || warn "this Python's SQLite can corrupt a busy database. The F12 builder has to fix this; nothing for you to do"
import sqlite3, sys
v = sqlite3.sqlite_version_info
sys.exit(0 if v >= (3, 51, 3) or v[2] >= {(3, 44): 6, (3, 50): 7}.get(v[:2], 10**9) else 1)
P
else fail "no .venv: python3.12 -m venv .venv && .venv/bin/pip install -e . pytest ruff pyyaml hypothesis"; fi

token=$(gh auth token -u "$GH_USER" 2>/dev/null)
if [ -z "$token" ]; then fail "gh is not signed in as $GH_USER: gh auth login"
else
  reviews=$(GH_TOKEN="$token" gh api "repos/$GH_REPO/branches/main/protection/required_pull_request_reviews" --jq .required_approving_review_count 2>&1)
  case "$reviews" in
    0|*"HTTP 404"*) ok "GitHub asks for no approving review" ;;
    *[!0-9]*|"") fail "could not read the branch protection: $(head -c 160 <<<"$reviews")" ;;
    *) fail "GitHub wants $reviews approval on every merge, and you cannot approve your own pull requests. Nothing could land. Set it to 0 (the green 'gates' check stays required):
        GH_TOKEN=\"\$(gh auth token -u $GH_USER)\" gh api -X PATCH repos/$GH_REPO/branches/main/protection/required_pull_request_reviews -F required_approving_review_count=0" ;;
  esac
fi
docker info >/dev/null 2>&1 && ok "Docker is running" || warn "Docker is not running. Open Docker Desktop, or the sandbox tests cannot run here"
curl -fsS -m 3 http://localhost:11434/api/tags 2>/dev/null | grep -q gemma && ok "Ollama has a gemma model" || warn "Ollama is not answering. Open it: she uses it for anything private"
if command -v pmset >/dev/null; then pmset -g batt | grep -q "AC Power" && ok "plugged in" || warn "on battery. Plug in for the whole sprint"; fi
free=$(df -Pk "$REPO" | awk 'NR==2{print int($4/1048576)}'); [ "${free:-0}" -ge 20 ] && ok "$free GB free" || warn "only $free GB free; 20 is safer"
[ -n "${DB_PATH:-}${TANISHI_DB_PATH:-}" ] && warn "your shell points at your real memory database. The swarm is started without that setting"

[ "$bad" = 0 ] || { echo; echo "Fix the STOP lines, then run this again. Nothing was changed."; exit 1; }
[ "$mode" = "--check" ] && { echo; echo "Ready. Nothing was changed."; exit 0; }

mkdir -p "$LOGS"
echo; echo "Installing tools into .venv (the browser is the big one)"
"$PY" -m pip install -q --disable-pip-version-check "${TOOLS[@]}" || { echo "install failed; nothing was started"; exit 1; }
"$PY" -m playwright install chromium || { echo "browser install failed; nothing was started"; exit 1; }
"$PY" -m pip freeze > "$LOGS/tools-$(date +%Y%m%d-%H%M%S).txt"; ok "tools installed"

echo; echo "Sending the branch to GitHub"
export GH_TOKEN="$token"
git -c credential.helper= -c 'credential.helper=!gh auth git-credential' push -q -u origin agent/land/sprint agent/land/batch-a \
  || { echo "push failed; nothing was started"; exit 1; }
if ! gh pr view agent/land/sprint -R "$GH_REPO" --json url --jq .url 2>/dev/null; then
  gh pr create -R "$GH_REPO" --base main --head agent/land/sprint --title "Land 20 open pull requests and the Level 3 setup" \
    --body-file build/l3/PR_BODY.md || { echo "could not open the pull request; nothing was started"; exit 1; }
fi
unset GH_TOKEN

now=$(date +%s); old=$(cat "$LOGS/sprint-deadline" 2>/dev/null)
if [[ "$old" =~ ^[0-9]+$ ]] && [ "$old" -gt "$now" ]; then warn "the clock was already running; keeping its deadline"
else echo $(( now + HOURS * 3600 )) > "$LOGS/sprint-deadline"; fi
deadline=$(cat "$LOGS/sprint-deadline")

# Use the Max login, not an API key, and keep agents away from the real memory database.
unset ANTHROPIC_API_KEY ANTHROPIC_AUTH_TOKEN DB_PATH TANISHI_DB_PATH CLAUDE_CODE_EFFORT_LEVEL CLAUDE_CODE_SUBAGENT_MODEL
export CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS="${SPRINT_AGENTS:-12}"
export CLAUDE_CODE_RETRY_WATCHDOG=1                                     # wait for the 5-hour limit inside the session
export CLAUDE_CODE_RETRY_WATCHDOG_MAX_USAGE_LIMIT_WAIT_MS=21600000      # 6 hours; longer waits go back to run_swarm.sh
export CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS=21600000                    # default is 10 minutes, which kills running agents
export BASH_DEFAULT_TIMEOUT_MS=600000 PYTEST_XDIST_AUTO_NUM_WORKERS=2 LANG=C.UTF-8
export PATH="$REPO/.venv/bin:$PATH"

keep=(); command -v caffeinate >/dev/null && keep=(caffeinate -is)
set -m   # the swarm gets its own process group, so --stop reaches every part of it
nohup ${keep[@]+"${keep[@]}"} "$REPO/build/run_swarm.sh" >> "$LOGS/sprint.out" 2>&1 < /dev/null &
pgid=$!; set +m; echo "$pgid" > "$LOGS/sprint-pgid"; disown "$pgid" 2>/dev/null
sleep "${START_WAIT:-5}"
kill -0 -- "-$pgid" 2>/dev/null || { echo "the swarm stopped at once:"; tail -5 "$LOGS/sprint.out"; exit 1; }

when=$(date -r "$deadline" '+%a %d %b, %H:%M' 2>/dev/null || date -d "@$deadline" '+%a %d %b, %H:%M')
echo; echo "Started. Deadline: $when"
echo "  Watch:   tail -f '$LOGS/run.log'"
echo "  Stop:    build/start_sprint.sh --stop"
echo "  Report:  build/l3/SPRINT_REPORT.md, at the deadline"
