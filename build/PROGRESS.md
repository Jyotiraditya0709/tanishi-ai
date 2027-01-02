# Progress

Rewritten, not appended. Last update: 2027-01-01, Level 3 setup (no agents ran; prepared for the owner in a Claude chat session).

## Now: the 48-hour sprint (started 2027-01-01 17:55 UTC, deadline 1798998907 = 2027-01-03 17:55 UTC)
- Docker Desktop stopped answering on this Mac (2027-01-02 ~23:40 UTC: API 500). Sandbox scoring (F23, F25 later parts)
  reports NOT RUN until the owner restarts it.
- **#83 merged to main (2027-01-01 ~19:20 UTC)** after #84: all 22 original PRs' content except #59 #66 #80 #81 (in landing 2) is on main.
- **#84 merged to main (2027-01-01 18:5x UTC)**: batch A, the first 12 open PRs (#78 #68 #58 #65 #69 #71 #72 #70 #74 #76
  #73 #82). #83 (all 20 + Level 3 setup + D34/D35/D38 fixes + agent/rehearsal/f10-linux) is in CI run 3; merge when green.
- Landing 2 is agent/land/sprint-2 (PR after #83): unpushed F01/F04/F05 tests, F09 mutation branches, F10 breaks+fix, #80,
  #81, the shared contract, every landed exam and the L3 builds below.
- Exams landed on sprint-2: F12 F13 F14(r2) F15 F16 F17 F18 F19 F20(r2) F21 F22 F23 F26. Running: F24, F25, F23 r2.
- Built by their builders (now sub-checks pass on the builder's run), merged into sprint-2:
  F14 (27/27 now; 7 breaks fixed 05b020b; cross-check running), F15 (31/31, whole check passes; breaker running),
  F19 (26/26; breaker running), F20 (21/21 on r2, cross-check BUILT on 3cea932; L1 needs Ollama), F21 (19/19; 5 breaks being
  fixed), F23 (25/25; 8 breaks being fixed, D41), F26 harness (9/9; breaker running).
- Cross-checks on the landing branch (fresh clones, verifiers who built none of it; formal verdicts repeat on main):
  F14 BUILT (28/28 now, 00fd21b); F15 whole check exit 0 (31/31, 115e83f); F18 BUILT (72/72 on r2, a3baae6);
  F19 BUILT (26/26, 478ba8e); F20 BUILT (21/21 on r2, 3cea932); F21 BUILT (19/19 + real-model later, 34ef921);
  F25 BUILT (19/19 on r2, 62044b8); F26 BUILT (9/9, 478ba8e). F23: not verifiable while Docker is down (33/34 now need a
  sandbox; 609188e).
- Also built since: F12 (25/25 now; owner o1 launchd, o2 power-off), F18 (51/51 now), F22 harness (18/18 now).
- Fixing breaks: F15 (6), F18 (5), F19 (7, fixed 3c2d3a7), F23 (8, fixed 98a69f2, a0 waits for F23 r2), F26 (10).
- Now running: F12 breaker, F13 and F16 builders, F24 and F25 builders, F22 breaker, F18 r2 and F23 r2 examiners.
- Landing 2: PR #85 from agent/land/sprint-3 (snapshot of sprint-2). CI run 1 stopped at collection (telegram, D43).
- Builders start per entry as soon as its exam is pushed, from agent/land/sprint-2 (or main once it has it).

## Where things stand (2026-12-27, 02:00 IST)
- Merging needs the owner: one required approval on main (D20). Approve-ready PRs are listed under "Needs the owner".
- On main: run setup and infra, exams F01-F08 (r2 for F01, F02, F05, F08), builds F01 (#51), F02 (#46), F05 (#48),
  F08 (#45). No entry is flipped yet.
- Exams open, examiner-proved: F10 #58, F09 #65, F03 r3 #70, F04 r3 #71, F06 r3 #69, F05 r3 #72, F07 r2 #74, F11 #76.
- Builds, pre-merge cross-checked (exam branch merged into a fresh clone, by agents that built none of them):
  F04 #59 18/18 (r3); F06 #53 60/60 (r3); F05 fix #66 11/11 (r3, all 10 parent-arm attacks rejected).
  F03 #62 68/69 on r3 with its owner patch (only b10, owner-only); F07 #67 24/24 on r2 (fixer's run; cross-check next).
- Rule 3 (F09 --changed, examiner's tool from #65): F02 PASS with #77 (105 survivors closed, 3 ledger entries);
  F08 PASS with #75 (1 ledger entry). F01 and F05 not yet run.
- Also open: #73 D23 home isolation, #78 D27 owner database isolation (urgent).
- F10 built as three PRs: #79 (code, contains #62, #59, #66, #53), #80 (the turn's exam commit: adds only its own key to
  HELDOUT_COMMITMENTS.json, as the contract allows), #81 (the published turn, rehearsal 20261227-01a82f28: one built candidate
  rejected by the gate on its merits, one labelled seeded control rejected). Builder's simulated-merge run: 36/36. Merge
  #79, #80, #81 in that order, each as a merge commit, after the four PRs it contains.
- Running (wave 4): F10 breaker, F11 builder, F07 cross-check, rule-3 tests for F01, F04, F05, F06; F09 sandbox builder and
  integrator.

## Level 3 verdicts on main (2027-01-02 ~01:00-01:20 UTC, origin/main 59804cc, fresh clones, verifiers who built none)
- F15 PROVED on main: `run.py F15` exit 0, "F15: PASS (31/31 sub-checks passed)". Rule 3 (D56) running before the flip.
- BUILT (every `now` sub-check passes; what remains is `later` or `owner`):
  F13 now 39/39 (later: F12 proved); F14 now 28/28 (later: F01 guard = owner Warden patches; F12 runner; owner: one real
  `claude` call); F18 now 72/72 (later: F14 exits 0, F17 proved; owner: real TextEdit / System Settings with the owner's
  Accessibility grant); F19 now 26/26 (later: after-proofs, mission-runs; owner: launch agent); F20 now 21/21 (later L1 on
  gemma3:4b not run: no Ollama server); F21 now 19/19 + real-model later passed (later: after-each-mission needs F12);
  F25 now 19/19, later L1-L4 passed (later L5: records on main; owner O1: launchd); F26 now 9/9 (later: the 7/30-day run;
  owner: real objectives, unannounced kills).
- Integrity clean for all of these (builders' non-merge commits touch no exam material or protected path).
- F16 BUILT on main 26cbb59: "labels: now 27/27 pass, later 0/1 pass" (later: one real planning run on the owner's plan).
- F22 BUILT on main 26cbb59: "now: 20 sub-checks, 20 pass", later 3 not run (pilot, full run, publication: hours of
  local-model time). Integrity clean for both; held-out hashes match.
- D58 (2027-01-02): tests/loop/test_site_area.py's hook test clears PYTHONPATH (setup only); under the F09 tool an outer
  sitecustomize shadowed its venv's own and failed every rule-3 baseline that judged it. PR #90 with F03's strengthener.
- D59 (2027-01-02): two F12 break tests' setup follows F12 r2 (lock next to the Core State file; recovery takes only
  expired leases). Setup only.
- F12 builder: 31/31 now on exam r2 (2614cbb); owner o1 (launchd at login) and o2 (power-off record) remain.

## Evidence on main (2027-01-02, fresh clones of origin/main c8f6368, verifiers who built none of these)
- **F02 PASSES (flipped by #86, 2027-01-02).** `python build/checks/run.py F02` exit 0, "F02: 21 passed, 0 failed". Integrity
  clean (#46, #77). Real path yes. Rule 3 on c8f6368: `build/checks/f09.py --changed 41ff160..4192052` exit 0, 217
  mutants, 214 killed, 3 survivors all explained by the ledger, 0 unexplained, 3 controls held: "rule 3 PASS, 22 passed,
  0 failed (919s)". Honest record: every attempt is in this file (round 1 on 55c523b, the 105-survivor correction, #77).
- **F08 PASSES (flipped by #86).** exit 0, "F08: 60/60 sub-checks passed". Integrity clean (#45, #75). Real path yes.
  Rule 3: `--changed 4192052..5580055` exit 0, 15 mutants, 14 killed, 1 survivor explained by the ledger, 0
  unexplained, 2 controls held: "rule 3 PASS, 23 passed, 0 failed (167s)". Honest record: as F02.
- F11: exit 0, "F11: PASS (real pages: 0 finding(s); controls: 66/66 hold)". Real path: no (claims check by design, D10);
  stays open until the end.
- F06: exit 0, "F06: 60/60 sub-checks passed in 453s". Integrity clean (#53). Real path yes. Rule 3 (D52, 55c523b..7221090):
  FAIL, 622 mutants, 41 unexplained survivors in tanishi/publisher (_git 12, verify 8, publish 9, receipt 6, rerun 5,
  __main__ 1). Strengthener running (agent/strengthen/f06).
- F03: exit 1, 38 passed, 31 failed: b10 (held-out folder not owned by a second OS user) and d1-d10, d13-d22, e1-e5, e7,
  f1-f3, fc1 (the CI exam-guard owner patch is not applied to .github/). Queued: run with the owner patch applied in a
  scratch copy to confirm every failure is owner-only, then rule 3, then park.
- F05: exit 1, 9/11: "exam: pytest did not finish within 210s" (load average 7-17), so exam-state skipped. Diagnosis
  (agent/loop/f05-timeout, no code change): no regression; the pinned exam takes ~204 s of its 210 s cap here (two
  Hypothesis tests ~87 s, per-step workspace fingerprint and sitewatch scans), so any load tips it over. A quieter run of
  c8f6368 gave "F05: 11/11 sub-checks passed" (builder's run, not a verdict). The check is not changed: the formal
  verification runs in a quiet window, after #85 brings F05's strengthener tests for rule 3.
- F04 PROVED on main 26cbb59 (quiet window, load 5.1): "F04: 18/18 sub-checks passed in 452s"; real judge on a private
  gemma3:4b accepted the helpful candidate and rejected the harmful one. Integrity clean. Rule 3 running (55c523b..7ef49b2).
- F05 PROVED on main 26cbb59 (load 3.0): "F05: 11/11 sub-checks passed". Integrity clean, pinned hashes match. Rule 3
  running (599e0a8..e9fb625 and 55c523b..ac041b7).
- F01 on main 59804cc: 33/37 with the live Warden source (d2, e2, e4, e5 fail); 37/37 with the owner's two Warden patches
  on a scratch copy: the 4 are owner-only. Rule 3 (e9fb625..b937ad3) FAIL with 6 unexplained survivors (1 real gap in
  proactive_speak.py:38, 5 annotation mutants); strengthener running (agent/strengthen/f01b). Then park.
- F15 rule 3 (D56 synthetic base..4c738c5): FAIL, 559 unexplained (session.py 0/310 killed: tests probably not run in
  the harness); strengthener running (agent/strengthen/f15).
- F06 strengthener (PR #89): survivors 41 -> 14 -> 1, last one has a fast test; confirm after #89 lands.
- D57 (F24): the model that decides an effect must see the actual, redacted tool results it depends on.
- F07 PROVED on main 59804cc: `run.py F07` "F07: 24 passed, 0 failed", hermetic, real CLI and API server started. Integrity
  clean (#67; test edits are the lead's D26 follow-up 0258601). Rule 3 (D52: merge-base(55c523b, agent/assistant/f07)..head)
  queued behind the four mutation runs now going.
- F04 on main 59804cc: 13/18; a-model-executor, b-verify-gain, c-every-attempt-counted, d-real-accept, d-real-reject failed
  with no verdict (the judge on its private gemma3:4b never answered in time; load average 35-70 then). Not yet a verdict
  on the product: rerun in a quiet window.
- F03: with the owner CI patch applied in a scratch clone only: "F03: 68 passed, 1 failed"; the one failure is b10
  (second OS user), owner-only. Rule 3 (D52, 55c523b..b74888c): FAIL: baseline red on tests/loop/test_site_area.py (one
  test, unmutated code), 229 unexplained survivors (needs/cli 92/92, heldout 61, records 51, gate 23, loop/runner 2).
  Strengthener running (agent/strengthen/f03). Park after rule 3 passes.
- D52 (2027-01-02): for an entry that landed inside a bundle, the rule-3 range is the PR's own diff:
  merge-base(main at landing, PR head)..PR head. F06: 55c523b..7221090; F03: 55c523b..b74888c.

## Evidence so far (round 1, 2026-12-26, verifier who built none of these, fresh clone of origin/main at 55c523b)
- F02: `python build/checks/run.py F02` exit 0, 21 passed, 0 failed.
- F08: exit 0, 60/60 sub-checks.
- F01: 33 passed, 4 failed with the live Warden source; 37/37 (exit 0) with the owner's two Warden patches applied to a
  scratch copy. The 4 are the owner-only Warden parts.
- Rule 3 (F09 `--changed`, from the F09 exam branch): F02 range 41ff160..4192052 FAIL, 7 unexplained survivors in
  tanishi/tools/windows_auto.py (kill_process, _run_program, set_clipboard, constants); F08 range 4192052..5580055 FAIL,
  6 survivors (autonomous_learn 2, mcp_client 1, web_search 3). None killed only by held-out tests, so tests or ledger
  entries (docs/mutation/ledger.json) close them. F01 and F05 ranges not run yet.
- Breaks found on 2026-12-26 (branches agent/break/f03, f04, f06; notes in build/memory/runs/F0x-breaker-20261226.md):
  F03 11 product breaks (gate reads "main" through a tag, .git/main or replace refs; hard-linked held-out file; CI checker
  lets new conftest/__init__/pyproject pytest config through) and 3 exam gaps. F04 6 product breaks (':cloud' model names
  reach ollama.com; verdict with no model answering; case-variant checkout path; unparseable task leaves no attempt; seed
  -1; North Star on three seeds) and 2 exam gaps. F06 4 product breaks (origin/main shadowed by a tag or branch; base
  receipts deleted or relabelled; assume-unchanged files scored; unscored code after an accepted candidate) and 3 exam gaps.

- F09 full run on main (62a355d, 3 workers, loaded machine): 37 passed, 20 failed in 2741 s; every mutant inside the
  55-minute deadline. About 424 unexplained survivors, 37 killed only by held-out tests, no ledger, no privacy or guard
  property tests, 4 neutral-rewrite controls failing on existing sandbox tests.
- Wave 1 (2026-12-26): F05 fix #66 still accepts a self-restoring overwrite of the parent, a self-erasing shadow package and a
  .pth file in the scorer's site-packages (agent/break/f05-fix). F07 #67: six breaks (corrections read as confirmation,
  saved facts to a cloud model, cross-session skill filing, substrate tool failures, screenshot before the spend check, a
  new tests/smoke/conftest.py) (agent/break/f07). A suite isolation hole: TanishiConfig's default home is fixed at import,
  so a test that builds a fresh config can write the real ~/.tanishi (D23).
- F04 r3 exam against the pre-fix build: 12/18; F06 r3 exam against the pre-fix build: 52/60 (the 8 are the four holes);
  F03 r3 exam with the owner CI patch: 54/61. Cross-checks against the fixed builds are running.

## Next (owner's order, D16)
1. Owner approves #58, then #65 when its full run is recorded. Then F09 builder: ledger, property tests for privacy, guard
   and path checks (receipt hashing waits for F06).
2. F05: break #66, then fresh-clone verify and rule 3.
3. F01, F02, F08: strengthen tests until rule 3 passes on each range, then flip (F01 parked for its Warden parts).
4. F03, F04, F06: fixes and exam r3, then re-break and verify. F07: break #67, then verify.
5. F10 build, then F11 exam and build.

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
- D17 (F03, CI and D2, 2026-12-26): builders may still add new test_*.py files, but a builder diff may not add or change
  conftest.py, __init__.py or any pytest configuration (pytest.ini, setup.cfg/tox.ini [pytest], pyproject [tool.pytest*]);
  the protected-path checker refuses them. CI (owner patch: .github/ is protected) first runs the base branch's own test
  files as an explicit list in a separate pytest invocation, so a new test file cannot end or skip that run.
- D18 (F04, 2026-12-26): "five seeds everywhere" includes North Star's funnel. The gate files stay untouched; product code
  that counts an experiment as judged requires five seeds itself. An existing builder test that encodes three seeds is
  replaced by the lead in its own commit (as D11).
- D19 (F06, 2026-12-26): an accepted receipt verifies only when every commit after its candidate touches receipt paths
  only. Any other change after the candidate fails verify.
- D20 (2026-12-26): main now has branch protection (the `gates` check plus one approving review, admins included). Every
  PR is opened by the owner's account and GitHub does not let an author approve their own PR, so the owner approves every
  merge. The run never bypasses this (no --admin, no auto-merge, no second account). merge_pr.sh still does the merge once
  the PR is approved. The lead posts the evidence on each PR so approval is quick.
- D17a (2026-12-26): a product package may add or change its own __init__.py. Refused in builder diffs: conftest.py anywhere,
  __init__.py under tests/ or at the repo root, pytest config anywhere, and (once #62 is merged) edits to tanishi/needs/.
- D18 follow-up: '-cloud' tags are refused like ':cloud'. The lead moved the OBS2 North Star fixture to five seeds (29fa82c).
- D19 follow-up: a PR that merges main after an accepted receipt has to publish again. Intended.
- D21: the plain new test_*.py case was dropped from the F03 checker break test (75ec3a2); D17's separate base-test run covers
  it and the F03 exam checks that run.
- D22 (F05): a breaker test whose precondition asserts that a sabotage took effect may, after a fix that refuses the sabotage
  before the parent runs it, be relaxed by the lead to "took effect, or refused as tamper before it ran". The safety
  assertion never changes.
- D23: tests and product never write the real ~/.tanishi. TanishiConfig resolves its default home when the config is built;
  tests/conftest.py's autouse fixture sets TANISHI_HOME to the temp home (lead-authorised edit, own commit).
- D24: facts saved with /remember are personal data and go only into prompts for local models (CLAUDE.md). A turn to a cloud
  model carries no saved facts.
- D23 amended: the conftest half is dropped. Setting TANISHI_HOME in tests/conftest.py breaks an examiner test
  (test_open_db_default_is_home_tanishi_core_state_db) and decision 0007 item 8; the product fix in #73 alone closes the hole.
- D25 (F03, CI): pytest steps in the owner patch run with `python -P`; the checker refuses new top-level modules (root or tests/)
  that shadow pytest, _pytest, pluggy, the stdlib or an installed distribution. Non-shadowing helper modules under tests/ are
  allowed (tests/arena/judge_fakes.py is fine).
- D26 (extends D24): all personal memory stays on local models: /remember facts, core memory, dream-cycle context, AutoMemory
  extraction. A cloud model, including a cloud-tagged Ollama model, gets none of it.
- Merge note: #53/#69 and #59/#71 add duplicate GATE_BREAKS.md rows for the same exam gaps; keep one row per gap when merging.
- D27 (2026-12-27): the suite clears DB_PATH and TANISHI_DB_PATH (tests/conftest.py, lead PR #78). Until it is on main every
  agent runs tests with `env -u DB_PATH -u TANISHI_DB_PATH`.
- D26 follow-up: the lead replaced two existing tests that expected personal memory in cloud prompts (0258601 on #67).
- F02 rule-3 correction: the range had 105 unexplained survivors (not 7); #77 closes all of them.
- D25 follow-ups: the F03 CI test steps use `if: !cancelled()` so they run after a checker refusal; the shadow rule judges every
  new path level under tests/.
- D28 (F10): after an accepted rehearsal candidate, later commits may touch only rehearsal/<turn_id>/ and rehearsal/README.md.
- F11 scope: the root social-post drafts are deleted by the F11 builder (drafts, not documentation).
- D29 (owner, 2027-01-01): all of F12 to F26 are built within 48 hours by many agents at once. "Built" is a status, never a
  pass (build/l3/SPRINT.md). D16's work order is replaced by the sprint; its rule about parking owner-only parts stands.
- D30 (2027-01-01): D20 ends when the owner sets required approvals on main to 0, which is what build/README.md step B1 says to
  do, because GitHub does not let him approve PRs opened from his own account. Green `gates` and build/merge_pr.sh stay
  required. While approvals are above 0, D20 stands. Agents never change branch protection.
- D32 (owner, 2027-01-01): no API credits. Tanishi's brain is the owner's Claude subscription through `claude -p` for steps without
  personal data, and Ollama for the rest (D24 and D26 stand). Rules: "Her brain" in build/l3/SPRINT.md.
- D31 (2027-01-01): one agent writes the single Level 3 migration before any builder starts. Only the lead hands out a later
  migration number.
- D33 (F10, 2027-01-01): after an accepted rehearsal candidate, a later commit may not change that turn's config.json, except a
  commit that a receipt in the same turn names as its own candidate commit. A no-reply (timeout included) or a verifier crash
  gives no verdict, never a "rejected". Accepted cost: a candidate slow on its own merits now fails the turn.
- D34 (2027-01-01): tests/rehearsal/test_rehearsal_turn.py set its git identity after the seed commit, so it failed on CI's
  runner. The lead moved the setup lines first; no assertion changed (as D14).
- D35 (2027-01-01): anthropic pinned to 1.12.1, the version in the Mac's .venv that agents may not change. CI had 2.25.0.
- D36 (2027-01-01): events.append(conn, ...) inside the caller's transaction is F12's first change (L3-shared.md section 0).
  Until it lands, entries emit right after their own commit.
- D37 (2027-01-01): the .venv's Python has SQLite 3.45.3, a WAL-corrupting version the F12 runner must refuse. Level 3 work
  runs under /Users/jmishra/Personal/tanishi-venvs/safe-sqlite/bin/python: uv's standalone CPython 3.12.16 (SQLite 3.55.0,
  in tanishi-venvs/pythons), with exactly the .venv's pinned packages (pip freeze). Verifiers use it too. Homebrew's Pythons
  are unusable here: their pyexpat links a system libexpat missing a symbol, so plistlib and platform.mac_ver() fail.
- D38 (F10, 2027-01-02): a rehearsal turn needs sandbox-exec (macOS) to confine the Arena's loopback grant. Elsewhere the turn
  refuses to start (exit 2) instead of publishing false rejections. tests/rehearsal/test_rehearsal_turn.py's full-turn test
  gets the same skip guard as tests/breaks/test_f10_breaks.py (setup only). The real exam is run.py F10 on the Mac.
- D39 (2027-01-02): `mission_verified {mission_id, verified, verified_by, verified_at}` is written by whoever sets
  missions.verified, in the same act (l3.EventKind + L3-shared row, c8ad3f4). F26 re-derives verified missions from it.
- D40 (F14): run_command's verify never accepts a reply alone; without a declared state check the call is "unverified".
- D41 (F23): candidates are judged by an allowlist of paths per kind. tool_code never touches safety modules (guard, Warden
  client, registry, capabilities, Core State/events, gate, arena/judge, evolution, privacy, safety_switch, sandbox, needs,
  publisher, loop). Shadowing files (package dirs, .so, .pth, sitecustomize), .gitattributes anywhere and git config/hooks
  are refused. What is judged must equal what is deployed.
- D42 (F19): a mission paused by emergency_stop or budget never gets a self-started replacement; at most a proposal that
  waits for the owner.
- D43 (2027-01-02): tests/bridges/test_telegram_bot_guard_f01.py skips where python-telegram-bot is missing (CI); setup
  only. Its test_a_turn_that_did_not_fail_is_learned_from fails on the Mac; a builder is diagnosing (agent/fix/telegram-learn).
- D44 (F15, F18): a verification must observe a change the act caused: an expected URL/text/state already true before the
  act does not verify it. URL matches are exact or an explicit declared pattern.
- D45 (F15): the dedicated Chromium keeps its sandbox.
- D46 (F26): publish refuses a day-N checkpoint unless the log's own timestamps and ticks show N days since proof_started.
- D47 (2027-01-02): tests/bridges/test_telegram_bot_guard_f01.py's stand-ins take D26's AutoMemory(local_chat=...) and
  Brain.local_model_reply; setup only (diagnosis: agent/fix/telegram-learn).
- D48 (F22): the learner runs in a separate process that gets only its slot's practice material, never the tree,
  baseline or other slots' output. Reading hidden files must be impossible, not just detected.
- D49 (F25): no fetch around the Warden. The F25 exam r2 gives the scouts a private stand-in Warden on a temp socket and
  checks every fetch was a Warden request first.
- D50 (F12/F13): after an act, a failure the tool itself returned (ToolFailure except timeout) is a known failed outcome
  and may be retried; an exception, timeout or lost connection is unknown: look it up, else pause.
- D51 (CI, 2027-01-02): fixes from agent/fix/ci85: the F12 builder's own events test removed every listener (it now removes
  only its own), the F21 builder's own Arena test gets the sandbox skip guard, and the F05 strengthener's sitewatch test
  sleeps 50 ms before creating the root (Linux ctime lags time_ns by up to a tick). Setup only; no assertion changed.
  Known product gap: a change within one coarse clock tick of a watch starting can be missed on Linux.
- D53 (F16): objectives are personal by default (L3-shared personal = 1); only one the owner explicitly marks non-personal
  may go to the claude-plan brain. Owner text (inform, objective detail) is kept privately, never in events.
- F25 known limit (accepted for the sprint): the two compared research processes are isolated by files (each arm's repos
  and database are removed before the other starts), not by separate processes. Real isolation needs a subprocess per arm.
- D54 (F13): a step's timeout applies to its act; past it the act is an unknown outcome (look up, else pause). Heartbeats
  never keep a hung act alive past its timeout, and run_until_idle(max_wall_s) always returns.
- D55 (F13): every mission has caps; one created without caps gets the policy's default caps, stored as budgets rows.
- D56 (2027-01-02, amended): rule 3 for a Level 3 entry built on the moving landing branch uses a synthetic, local-only
  base commit in the verifier's clone: the entry's head with the entry's own product paths restored to the builder's base.
  `f09.py --changed <synthetic>..<entry head>` then mutates exactly the entry's product changes (F09_ONLY and --changed
  cannot be combined).
- Check correction (F12, 2027-01-02): n22's capability declared no arguments, so F14's call() refused every call as
  invalid_args before the adapter ran; the examiner fixed the check and documented the contract row (bcdd5c8 on
  agent/exam/f12-r2). Held-out material unchanged.

## Incidents
- 2027-01-02: the F25 builder grepped lines from other entries' checks in build/checks/ (their TANISHI_GUARD=0 settings)
  and tried `ls ~/.tanishi` (refused by the permission rules). Nothing from either went into code; F25's own check was not
  read, and its exam is being replaced by r2 (D49). It also tried a fetch around the Warden, which auto mode blocked.
- 2026-12-24: PR #38 was merged while its CI check was still pending (`gh pr checks --watch` returned early). The run then
  failed on one timing test, tests/substrate/test_state_redteam2.py::test_r2_redaction_does_not_hang_on_adversarial_text
  (1.46 s against a 1.0 s bound on the CI runner); the PR changed no product code. Fix: merges now wait on
  build/ci_wait.sh, which exits 0 only when every check has finished and passed.

- 2026-12-24: two exam-fix agents shared one scratch file name in the session scratchpad. The F02 examiner's script ran
  against the F05 examiner's worktree and removed its .git link and files. F05's work was already pushed (PR #60), so
  nothing was lost. Fix: every agent works only in its own scratch subfolder (field guide).
- 2026-12-24: the F08 examiner squashed onto a moved origin/main and pushed a commit that reverted F01 files to its own
  branch, then force-pushed a clean commit with --force-with-lease minutes later. main was never affected.
- 2026-12-26: round 1 of run_swarm.sh (20:12-20:46 IST) launched a full wave, then ended with exit 143 before writing
  anything to main. Its agents' work survived because each pushed its own branch (#65, #66, #67, break/f03, break/f04,
  break/f06, exam/f10) and left logs in their scratch folders; round 2 recovered it from there. Lesson: the lead writes
  PROGRESS.md as soon as a wave's results exist, before starting the next.
- 2026-12-27 01:00-01:06: **owner data incident.** The owner's shell exports DB_PATH (their real memory database,
  /Users/jmishra/tanishi-private/db.sqlite). TanishiConfig reads it even when a test gives it a temp home, and the conftest
  did not clear it, so agents' local test runs wrote test rows there (since at least 2026-12-26). The F07 fixer deleted the
  rows it wrote and overwrote one core_memory row (user_location). Fix: D27, PR #78. Agents may not open that database.
- 2026-12-27 00:57: an F03 regression test ran CI's install step locally and upgraded pip in the shared .venv to 26.3.1
  (it reached PyPI). The test no longer runs install steps.

## Needs the owner
- **Check your memory database** (/Users/jmishra/tanishi-private/db.sqlite): restore core_memory user_location from a backup
  if it held a real value before 2026-12-27 01:05:34, and remove test rows from agents' runs (for example 'User has a bank
  password' memories from 2026-12-26). What the F07 fixer removed is listed in
  /private/tmp/claude-501/s/806252130016/scratchpad/fixer-f07b/removed_test_rows.json. Then approve #78 first.
- **Approve PRs.** Main requires one approving review and you are the only one who can give it (D20). Each ready PR has
  the evidence in its body or comments; approving lets build/merge_pr.sh merge it. Nothing reaches main otherwise, and
  the run cannot finish. Ready now, in this order: #78 (owner database isolation, urgent), #68 (lead record), #58 (F10
  exam), #65 (F09 exam), #69 (F06 r3), #71 (F04 r3), #72 (F05 r3), #70 (F03 r3), #74 (F07 r2), #76 (F11 exam), then
  #73 (home isolation), #53 (F06), #59 (F04), #66 (F05 fix), #77 (F02 rule 3), #75 (F08 rule 3), #62 (F03), #67 (F07), then #79, #80, #81 (F10, in that order, merge commits). Each build PR has the
  cross-check evidence in a lead comment. After each merge the lead merges main into the next PR, which re-runs CI.
- Docker Desktop on this machine reports "Docker Desktop is unable to start". Tests that run model-written code in Docker fail
  locally (tests/arena/practice/test_code_verifiers.py, test_redteam_ar2.py, tests/sandbox/test_redteam_sb1.py rt8).
- Please check ~/.tanishi/screenshots for a stray 15-byte file screen_20261226_21*.jpg (content "fake-jpeg"): a breaker's test
  may have written it through the isolation hole fixed by D23. Agents are not allowed to look there.
- F03: apply build/owner-patches/F03-ci-exam-guard.patch (on agent/intake/f03) after #62 merges, and make the exam-guard
  and gates checks required. Sub-check b10 needs the held-out folder owned by a second OS user (F03-heldout-second-user.md).
- F01: apply build/owner-patches/F01-warden-spend-nan.patch and F01-warden-killswitch-honest.patch to
  ~/Personal/tanishi-warden (each .md says how), then restart the Warden. F01 cannot pass until then (r2 check: 33/37 without, 37/37 with them).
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
