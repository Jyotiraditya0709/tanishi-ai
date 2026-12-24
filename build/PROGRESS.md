# Progress

Rewritten, not appended. Last update: 2026-12-24, lead.

## Where things stand
- Merged: run setup (#38, #39, #44), exams F01-F08 (#40-#43, #47, #49, #50, #52), F05 loop runner (#48).
- F01 (#51) merging; F02 (#46) and F08 (#45) next, each re-run in CI after main is merged in.
- Wave 3 (break, fix, verify) on F01, F02, F05, F08: 23 product breaks landed, all fixed behind regression tests in
  tests/breaks/, one of them (F05 parent-workspace sabotage) only partly (open item below). 6 exam gaps found: the
  check passed without the feature. Exam
  fixes r2 are being written for all four entries. Fresh-clone verdicts: F05 PASS; F01 PASS except the owner's Warden
  patches (16/20 without, 20/20 with); F02 and F08 pass their checks but their exam-gap tests fail until r2 lands.
- No entry is flipped yet. Flipping also needs rule 3 (no unexplained surviving mutants), which needs F09's tooling.
- Wave 4a running: builders F04 (judge), F06 (publisher); examiners F09 (mutation), F10 (rehearsal).

## Next
1. Merge F01, F02, F08; merge the r2 exam fixes; re-verify all four on a fresh clone of main.
2. Builders for F03 and F07 (they touch the CLI, server and brain that F01 changes, so they start after F01 merges).
3. Breakers and verifiers for F04 and F06; examiner for F11 last.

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

- D11 (F01): tests/guard/test_registry_gate.py::test_switch_reads_tanishi_guard_once_at_import asserted the old design
  (off when unset, read once at import). The lead replaced it with a test of the F01 spec, in its own commit.
- D12: a breaker's regression test that proves a weakness in the exam (not the product) fails on the builder branch by
  design. The lead moves it off the builder branch, and it lands unchanged with the exam fix that makes it pass.
- D13: an entry verified before F09's mutation tooling exists stays passes=false, recorded as "verified, awaiting
  mutation strength", until rule 3 can be checked.

- D14: when a merge removes a seam a breaker test patched (F08 removed web_search.get_config), the lead repoints that
  setup line at the new seam with the same intent; assertions never change.
- D15: a breaker test whose precondition only holds on one OS is made portable by the lead (F02 probe name
  '[f]02_nomatch_...', since Linux pkill -f also matches its parent shell); assertions never change.
- D16 (owner, 2026-12-24): owner-only parts (Warden patches, vault OS user, branch protection, CI settings) are
  parked, never waited for. Work order: F09 exam, F05 cheat holes, verify F01/F02/F08, review and break F03/F04/F06,
  F07, then the rest. Verification goes before new builds. Merges only through build/merge_pr.sh.

## Incidents
- 2026-12-24: PR #38 was merged while its CI check was still pending (`gh pr checks --watch` returned early). The run then
  failed on one timing test, tests/substrate/test_state_redteam2.py::test_r2_redaction_does_not_hang_on_adversarial_text
  (1.46 s against a 1.0 s bound on the CI runner); the PR changed no product code. Fix: merges now wait on
  build/ci_wait.sh, which exits 0 only when every check has finished and passed.

- 2026-12-24: two exam-fix agents shared one scratch file name in the session scratchpad. The F02 examiner's script ran
  against the F05 examiner's worktree and removed its .git link and files. F05's work was already pushed (PR #60), so
  nothing was lost. Fix: every agent works only in its own scratch subfolder (field guide).
- 2026-12-24: the F08 examiner squashed onto a moved origin/main and pushed a commit that reverted F01 files to its own
  branch, then force-pushed a clean commit with --force-with-lease minutes later. main was never affected.

## Needs the owner
- F01: apply build/owner-patches/F01-warden-spend-nan.patch and F01-warden-killswitch-honest.patch to
  ~/Personal/tanishi-warden (each .md says how), then restart the Warden. F01 cannot pass until then (16/20 without).
- F05 open items: a background process left by a candidate could change the parent workspace and restore it within
  one call (needs process-level sandboxing); and parallel paid calls are each checked against the same remaining cap
  (F01, needs a Warden-side reservation).
- Flaky timing bound: test_r2_redaction_does_not_hang_on_adversarial_text asserts < 1.0 s and took 1.46 s on CI.
  It is an existing red-team test, so agents may not loosen it; the B8 timing fix in October was yours.
- Spend cap: the brief says `$<CAP>`. Treated as $0 until set.
- F03, protected-path check read from the base branch: needs a change in .github/workflows/ci.yml (protected).
  A patch will be prepared under build/owner-patches/.
- F03 and F04, held-out tasks a builder truly cannot read: real isolation needs a second OS user (the Sealed Vault
  setup, sudo). Until then the held-out folder is mode 700 under the same user, which keeps out other users, not
  builder sessions running as this user.
