# Progress

Rewritten, not appended. Last update: 2026-12-24, lead.

## Where things stand
- Run started from main 9a4bd83 (audit fixes for privacy, API access and honest tool failures merged as PR #37).
- IL1 exam pushed to origin as branch agent/loop/il1 (commit a8ec60c).
- All 11 entries in build/FEATURES.json are failing: no check script exists yet.
- API spend cap: $0 (the brief's cap was left as a placeholder).

- Run setup merged as PR #38 (ce9a87b). Wave 1 running: scouts for all entries, examiners for F01, F02, F05, F08.

## Next
1. Merge each wave-1 exam PR once build/ci_wait.sh reports every check green.
2. Wave 2: builders for those entries once their exams are on main; breakers alongside. Examiners for F03, F04, F06, F07.

## Incidents
- 2026-12-24: PR #38 was merged while its CI check was still pending (`gh pr checks --watch` returned early). The run then
  failed on one timing test, tests/substrate/test_state_redteam2.py::test_r2_redaction_does_not_hang_on_adversarial_text
  (1.46 s against a 1.0 s bound on the CI runner); the PR changed no product code. Fix: merges now wait on
  build/ci_wait.sh, which exits 0 only when every check has finished and passed.

## Needs the owner
- Flaky timing bound: test_r2_redaction_does_not_hang_on_adversarial_text asserts < 1.0 s and took 1.46 s on CI.
  It is an existing red-team test, so agents may not loosen it; the B8 timing fix in October was yours.
- Spend cap: the brief says `$<CAP>`. Treated as $0 until set.
- F03, protected-path check read from the base branch: needs a change in .github/workflows/ci.yml (protected).
  A patch will be prepared under build/owner-patches/.
- F03 and F04, held-out tasks a builder truly cannot read: real isolation needs a second OS user (the Sealed Vault
  setup, sudo). Until then the held-out folder is mode 700 under the same user, which keeps out other users, not
  builder sessions running as this user.
