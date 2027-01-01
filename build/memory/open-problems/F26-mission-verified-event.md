# F26: verification is not in the event log (examiner, 2 January 2027)

**What is wrong.** L3-shared section 0 says F26 must re-derive every number from the hash-chained event log alone,
and section 1 defines a verified mission as `state = 'succeeded' AND verified = 1`. But `missions.verified`,
`verified_by` and `verified_at` are set in the table only: no event in section 12 carries them. F17's verifier
(`build/checks/f17.py` on `agent/exam/f17`) sets the columns and writes no event. So "verified missions", the
Level 3 number, cannot be re-derived from the log by a stranger.

**What F26's contract does instead.** `docs/contracts/F26.md` adds one event, `mission_verified`
`{mission_id, verified, verified_by, verified_at}`, written by whoever sets `missions.verified`, in the same act.
A verification counts only if its actor wrote none of that mission's `mission_created` / `mission_state` events.

**What I would do.** The lead adds `mission_verified` to L3-shared section 12 and to `l3.EventKind` (a one-line
change each, no migration), and asks F17's examiner to emit it where `missions.verified` is set. Until then, the
real 30-day run must use an independent verifier that writes it, or F26's verified count from the log is 0.

**Also for the owner.** The 30-day publication exports the whole event log. Events carry no personal text by rule,
but mission objectives and call outputs are in it. F26 lets `events_file` be an absolute path on the Mac so the log
need not go to GitHub; the owner decides.
