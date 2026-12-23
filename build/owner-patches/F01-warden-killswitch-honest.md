# F01 owner patch: the kill switch says only what it did, and reports failed writes

Patch: `build/owner-patches/F01-warden-killswitch-honest.patch` (one `git format-patch` commit) against
`tanishi-warden` at `3f40911`. Touches `warden/killswitch.py`, one line of `warden/server.py`, and adds
`tests/test_f01_killswitch.py`.

## What it does

- `kill()` tries the kill file and the swarm pause separately and returns which failed (an error type name, or None).
  A failure in one never stops the other, and neither raises.
- The `/kill` reply is built from that result. It names what was set, what is NOT stopped (tool or model calls
  already running, processes that never ask the Warden), and says plainly when a write failed:
  `KILL FAILED: could not write the kill file (...)` or `Swarm NOT paused: could not write the pause file (...)`.
  It never says "everything".
- `/resume` reports what it removed, or `Resume incomplete: could not remove ...`. A missing file is not a failure.
- `/status` no longer says "stopped"/"running"; it says what the Warden does while the file is there.
- `main()`: an error while handling an owner command is logged (type only) and replied to; the loop keeps running.
  A kill file that could not be written used to crash the switch with no reply at all.
- `warden/server.py`: the kill-file deny reason was "kill file present — everything is stopped"; it is now
  "kill file present: the Warden denies this request until /resume". Tanishi shows this reason to the user.

## Why

F01 contract e2, e4, e5, and the audit (SANDBOX-9): the reply said "everything is stopped", which is false (a tool
already running finished, and a process that never asks the Warden kept going). A failed pause was swallowed, and a
failed kill-file write crashed the switch without telling the owner.

## How to apply

```
cd ~/Personal/tanishi-warden
git am /path/to/tanishi-ai/build/owner-patches/F01-warden-killswitch-honest.patch
.venv/bin/python -m pytest -q          # 21 passed with this patch alone, 53 with both F01 patches
launchctl kickstart -k gui/$(id -u)/com.tanishi.killswitch
launchctl kickstart -k gui/$(id -u)/com.tanishi.warden     # for the new deny reason
```

Then send `/status`, `/kill`, `/status`, `/resume` from Telegram and read the replies (the live drill the audit could
not run).

Apply-tested on fresh clones of `tanishi-warden` at `3f40911`: alone, and before or after
`F01-warden-spend-nan.patch` (both orders apply cleanly; 53 tests pass).
