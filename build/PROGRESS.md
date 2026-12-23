# Progress

Rewritten, not appended. Last update: 2026-12-24, lead.

## Where things stand
- Run started from main 9a4bd83 (audit fixes for privacy, API access and honest tool failures merged as PR #37).
- IL1 exam pushed to origin as branch agent/loop/il1 (commit a8ec60c).
- All 11 entries in build/FEATURES.json are failing: no check script exists yet.
- API spend cap: $0 (the brief's cap was left as a placeholder).

## Next
1. Wave 1: scouts for all entries, examiners for F01, F02, F05, F08.
2. Wave 2: builders for those entries once their exams are on main; breakers alongside.

## Needs the owner
- Spend cap: the brief says `$<CAP>`. Treated as $0 until set.
- F03, protected-path check read from the base branch: needs a change in .github/workflows/ci.yml (protected).
  A patch will be prepared under build/owner-patches/.
- F03 and F04, held-out tasks a builder truly cannot read: real isolation needs a second OS user (the Sealed Vault
  setup, sudo). Until then the held-out folder is mode 700 under the same user, which keeps out other users, not
  builder sessions running as this user.
