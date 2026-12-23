# Progress

Rewritten, not appended. Last update: 2026-12-24, lead.

## Where things stand
- Run started from main 9a4bd83 (audit fixes for privacy, API access and honest tool failures merged as PR #37).
- IL1 exam pushed to origin as branch agent/loop/il1 (commit a8ec60c).
- All 11 entries in build/FEATURES.json are failing: no check script exists yet.
- API spend cap: $0 (the brief's cap was left as a placeholder).

- Run setup merged as PR #38 (ce9a87b); CI-wait fix as PR #39.
- Wave 1 done: research for all 11 entries in docs/research/. Exams written for F01 (#43), F02 (#41), F05 (#42),
  F08 (#40); each fails on main as it should. Merging each once build/ci_wait.sh is green.

## Next
1. Wave 2: builders for F01, F02, F05, F08; examiners for F03, F04, F06, F07.
2. Wave 3: breakers on each wave-2 build, then an independent verifier on a fresh clone before any entry flips.
3. Later: examiners for F09, F10, F11 (F11 last: it depends on every other entry).

## Decisions (lead, 2026-12-24)
- D1 Claims: an entry is claimed by pushing the remote branch claim/fNN (git refuses a second push of an existing ref)
  and adding its line to build/CLAIMS.md in the builder's PR.
- D2 Builder tests: builders may add new test files; they may not change existing tests or any examiner or breaker test.
- D3 F01: follow the spec, .env may turn the guard off, but the product says so loudly at startup. An explicit
  TANISHI_GUARD=0 means the Warden is not consulted at all, spend checks included (F01 contract b2; F02 relies on it).
  Existing tests that assume the guard is off by default: the builder reports them; the lead decides in a separate
  commit whether the suite environment sets TANISHI_GUARD=0 or the test encodes the old spec and is replaced.
- D4 F03: the protected-path check read from the base branch needs .github/workflows/ci.yml (protected): it ships as an
  owner patch. Held-out runs get a per-entry query cap, since a hash proves only that the exam is unchanged.
- D5 F04: fewer than five seeds is refused, not judged. Attempts are capped per candidate and per need, and the refusal
  at the cap is visible and counted.
- D6 F06: "reproduces" means every hash and the verdict recompute exactly from the stored per-seed scores; an optional
  re-run of a local model must land within a stated tolerance. The receipt also records task-set hash, model digest,
  seeds and gate version, and verify reads expected values from the base branch. The PR body is written by the lead
  with gh, not by CI.
- D7 F07: one assertion per behaviour; smoke tests start the product against a private test Warden on a temp socket.
- D8 F09: "no unexplained survivors" means every surviving mutant has a recorded explanation in a ledger, and the check
  runs mutation with examiner-owned tests as well as the builder's.
- D9 F10: a turn that ends with every candidate rejected counts if every stage ran. A shown rejection must be the gate's
  own verdict on the merits; seeded controls are labelled as controls.
- D10 F11: the check verifies mechanically that each public claim names a passing check; a verifier judges whether the
  check demonstrates the claim. F11 runs last and again after every later merge.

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
