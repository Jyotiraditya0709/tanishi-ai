#!/bin/bash
# build/run_swarm.sh: keep the Tanishi run going across session ends.
#
# Each round starts a fresh headless lead session (claude -p) whose /goal is to follow build/RESUME.md until
# build/check_done.py exits 0. The loop ends when:
#   - check_done.py exits 0 (every FEATURES entry passes or is parked): exit 0;
#   - 3 rounds in a row change neither build/FEATURES.json nor build/PROGRESS.md on origin/main: exit 3 (during a sprint,
#     a pushed branch also counts as progress, because merges may be waiting for the owner);
#   - 5 rounds in a row fail with an error that is not a usage limit: exit 4;
#   - $LOGS/sprint-deadline (epoch seconds, written by build/start_sprint.sh) has passed: exit 6, before a new round starts;
#   - it gets INT or TERM (build/start_sprint.sh --stop): exit 130, once the running session has ended.
# A usage limit is waited out (until the reset time it names, else with backoff) and is not counted as a round.
# Logs go to $TANISHI_RUN_LOGS (default ~/Personal/tanishi-run-logs), outside the repo.
#
# Test without Claude: CLAUDE_CMD=<fake script> SLEEP_SCALE=0 build/run_swarm.sh
set -u
REPO="$(cd "$(dirname "$0")/.." && pwd)"
LOGS="${TANISHI_RUN_LOGS:-$HOME/Personal/tanishi-run-logs}"
CLAUDE_CMD="${CLAUDE_CMD:-claude}"
SLEEP_SCALE="${SLEEP_SCALE:-1}"      # 0 in tests: every wait becomes instant
NO_CHANGE_LIMIT=3
ERROR_LIMIT=5
mkdir -p "$LOGS"

if ! mkdir "$LOGS/lock" 2>/dev/null; then
  echo "another run_swarm.sh holds $LOGS/lock (pid $(cat "$LOGS/lock/pid" 2>/dev/null)); remove it only if that process is gone"
  exit 5
fi
echo $$ > "$LOGS/lock/pid"
trap 'rm -rf "$LOGS/lock"' EXIT
trap 'log "stopped by the owner"; exit 130' INT TERM

GOAL='/goal You are the lead of the Tanishi loop-closing run, started headless by build/run_swarm.sh after a session ended. Read build/RESUME.md first and follow it exactly. The goal is met only when `python build/check_done.py` exits 0: every entry in build/FEATURES.json on origin/main passes or is parked with evidence under "Needs the owner" in build/PROGRESS.md.'
if [ -f "$LOGS/sprint-deadline" ]; then
  GOAL="$GOAL It is also met when build/l3/SPRINT_REPORT.md is pushed to origin and \`date +%s\` prints a number above $(cat "$LOGS/sprint-deadline"), the sprint deadline."
fi

log() { echo "$(date '+%Y-%m-%d %H:%M:%S') $*" | tee -a "$LOGS/run.log"; }
nap() { local s=$(( $1 * SLEEP_SCALE )); log "waiting ${1}s"; [ "$s" -gt 0 ] && sleep "$s"; return 0; }

state() {  # what counts as progress: the two files on origin/main; during a sprint, also any pushed branch
  git -C "$REPO" fetch -q origin 2>/dev/null
  { git -C "$REPO" show origin/main:build/FEATURES.json; git -C "$REPO" show origin/main:build/PROGRESS.md
    [ -f "$LOGS/sprint-deadline" ] && git -C "$REPO" for-each-ref --format='%(objectname) %(refname)' refs/remotes/origin
  } 2>/dev/null | shasum | cut -c1-12
}

paused_wait() {  # CLAUDE.md rule 4: build/.paused holding a future time means stop until then
  local f="$REPO/build/.paused"
  [ -f "$f" ] || return 0
  local secs
  secs=$(python3 - "$f" <<'PY'
import sys, datetime as dt
text = open(sys.argv[1]).read().strip()
try:
    t = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
except ValueError:
    print(0); sys.exit()
now = dt.datetime.now(t.tzinfo) if t.tzinfo else dt.datetime.now()
print(max(0, int((t - now).total_seconds())))
PY
)
  [ "${secs:-0}" -gt 0 ] && { log "build/.paused until $(cat "$f")"; nap "$secs"; }
  return 0
}

past_deadline() {
  local d; d=$(cat "$LOGS/sprint-deadline" 2>/dev/null)
  [[ "$d" =~ ^[0-9]+$ ]] && [ "$(date +%s)" -ge "$d" ]
}

classify() {  # prints: ok | limit <seconds to wait or 0> | error
  python3 - "$1" "$2" "$3" <<'PY'
import json, re, sys, datetime as dt
out_path, err_path, code = sys.argv[1], sys.argv[2], int(sys.argv[3])
text = open(err_path, errors="replace").read()
data = {}
try:
    data = json.loads(open(out_path, errors="replace").read() or "{}")
except ValueError:
    text += open(out_path, errors="replace").read()
text += " " + str(data.get("result") or "")
limited = re.search(r"hit your (session|weekly|opus|sonnet) limit|usage limit|rate.?limit|\b429\b|overloaded|\b529\b",
                    text, re.I)
if limited:
    wait = 0
    m = re.search(r"resets\s+(?:(Mon|Tue|Wed|Thu|Fri|Sat|Sun)\w*\s+)?(\d{1,2})(?::(\d{2}))?\s*([ap]m)?", text, re.I)
    if m:
        day, hh, mm, ap = m.group(1), int(m.group(2)), int(m.group(3) or 0), (m.group(4) or "").lower()
        if ap == "pm" and hh != 12: hh += 12
        if ap == "am" and hh == 12: hh = 0
        now = dt.datetime.now()
        t = now.replace(hour=hh % 24, minute=mm, second=0, microsecond=0)
        if day:
            ahead = (["mon", "tue", "wed", "thu", "fri", "sat", "sun"].index(day[:3].lower()) - now.weekday()) % 7
            t += dt.timedelta(days=ahead)
        if t <= now: t += dt.timedelta(days=1 if not day else 7)
        wait = int((t - now).total_seconds()) + 300  # five minutes after the stated reset
    print("limit", wait)
elif code != 0 or data.get("is_error"):
    print("error")
else:
    print("ok")
PY
}

round=0; no_change=0; errors=0; backoff=600
log "run_swarm.sh started in $REPO (pid $$)"
while true; do
  if python3 "$REPO/build/check_done.py" > "$LOGS/check_done.txt" 2>&1; then
    log "check_done.py exits 0: the run is finished"; cat "$LOGS/check_done.txt" | tee -a "$LOGS/run.log"; exit 0
  fi
  if past_deadline; then
    log "the sprint deadline has passed: no new round. Read build/l3/SPRINT_REPORT.md. To go on without a deadline: rm '$LOGS/sprint-deadline'"
    exit 6
  fi
  paused_wait
  round=$((round + 1))
  before=$(state)
  out="$LOGS/round-$round.json"; err="$LOGS/round-$round.err"
  log "round $round: starting the lead session (state $before)"
  (cd "$REPO" && "$CLAUDE_CMD" -p "$GOAL" --permission-mode auto --output-format json \
      --name "tanishi-lead-round-$round" > "$out" 2> "$err")
  code=$?
  read -r kind wait <<<"$(classify "$out" "$err" "$code")"
  after=$(state)
  log "round $round ended: exit $code, $kind, state $after"

  if [ "$kind" = "limit" ]; then
    round=$((round - 1))  # a usage limit is not a round
    if [ "${wait:-0}" -gt 0 ]; then log "usage limit: waiting for its reset"; nap "$wait"
    else log "usage limit with no reset time: backing off"; nap "$backoff"; backoff=$(( backoff * 2 > 7200 ? 7200 : backoff * 2 )); fi
    continue
  fi
  backoff=600

  if [ "$kind" = "error" ]; then
    errors=$((errors + 1))
    if [ "$errors" -ge "$ERROR_LIMIT" ]; then
      reason="Stopped: $ERROR_LIMIT rounds in a row ended in an error that is not a usage limit. Last stderr: $(tail -c 600 "$err" | tr '\n' ' ')"
      log "$reason"; printf '# Run stopped\n\n%s\n\nLogs: %s\n' "$reason" "$LOGS" > "$REPO/build/RUN_STOPPED.md"; exit 4
    fi
    nap 300; continue
  fi
  errors=0

  if [ "$after" = "$before" ]; then
    no_change=$((no_change + 1))
    log "round $round changed neither FEATURES.json nor PROGRESS.md on origin/main ($no_change in a row)"
    if [ "$no_change" -ge "$NO_CHANGE_LIMIT" ]; then
      reason="Stopped: $NO_CHANGE_LIMIT rounds in a row changed neither build/FEATURES.json nor build/PROGRESS.md on origin/main. The lead sessions are not making progress, so a person should look before more rounds run. Last result: $(python3 -c "import json,sys;print(str(json.load(open(sys.argv[1])).get('result',''))[:800])" "$out" 2>/dev/null)"
      log "$reason"; printf '# Run stopped\n\n%s\n\nLogs: %s\n\nCheck:\n```\n%s\n```\n' "$reason" "$LOGS" "$(cat "$LOGS/check_done.txt")" > "$REPO/build/RUN_STOPPED.md"
      exit 3
    fi
  else
    no_change=0
  fi
done
