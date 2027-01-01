# F26: starting and reading the proof run

The harness is built; the clock is **not started**. Starting it is the owner's decision after landing.

## Start (owner, once)

1. Write the sealed kill plan, `/Users/jmishra/Personal/tanishi-heldout/F26-owner/kill_plan.json`
   (`{"kills": [{"at": ISO 8601}, ...], "nonce": "..."}`, at least two times inside the 30 days). Do not read it again.
2. `python -m tanishi.proof start --tick-s 300 --kill-plan-sha256 $(shasum -a 256 <that file> | cut -d' ' -f1)`
   prints the `run_id`. Commit `build/l3/f26/STARTED.json` (`{run_id, event_id, hash, started_at}` of that event)
   within a day.
3. The F12 runner must call `tanishi.proof.tick(runner)` every `tanishi.proof.open_run()["tick_s"]` seconds.

## During the run

- `python -m tanishi.proof plan sleep|restart` just before a planned sleep or restart. Never before a kill.
- `python -m tanishi.proof status [--baseline build/l3/f17/baseline.json]` prints the numbers so far.
- After 7 (30) days: `checkpoint --day 7` (30), then
  `publish --day 7 --out build/l3/f26/day7 --baseline build/l3/f17/baseline.json`, and the same for day 30.
- `end --reason TEXT` closes the run.

## Re-deriving (anyone)

`python -I derive.py --events events.jsonl --run RUN --until N --baseline baseline.json`, in a folder holding only
the published `derive.py`, `events.jsonl` and `baseline.json`. `python -m tanishi.proof derive --db|--events` is the
same script. A broken chain prints `{"chain_ok": false, "first_bad_id": N}` and exits 3.

## Choices where the contract is silent

- A checkpoint needs an open run. A run with no baseline publishes `baseline.json` as `null`, `reached_10x: null`,
  `pass: false` and limiting factor `baseline`.
- `reached_10x` is false (not null) when a baseline exists but its ratio is 0.
- A `mission_verified` whose `verified` is neither `true` nor `false` counts as no verification.
- Exit codes: refusal 1 (derive: 2), broken chain 3.
