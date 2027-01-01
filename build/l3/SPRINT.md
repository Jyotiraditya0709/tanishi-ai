# The 48-hour sprint: build all of Level 3

Owner's order, 1 January 2027: "everything should be build in 48 hrs", with many agents at once. This file decides order and scope until the deadline. `PLAN.md`, `build/RESUME.md` and `build/FIELD_GUIDE.md` apply to everything it does not change. The deadline is the time in `~/Personal/tanishi-run-logs/sprint-deadline`.

**Goal:** F12 to F26, all 15, are *built* before the deadline.

## Built and proved are two different words

| State | Means | Who decides | In `FEATURES.json` |
|---|---|---|---|
| **Built** | The code is on `main`. On a fresh clone, every sub-check labelled `now` passes. What remains is only `later` or `owner` | A verifier who took no part | `status: "built"`, `passes: false` |
| **Proved** | The whole check exits 0, and the five conditions in `RESUME.md` section 5 hold | The same | `passes: true` |

Never write "done" or "working" for an entry that is only built. During the sprint, `after` in `FEATURES.json` limits when an entry can be proved, not when it can be built.

Three proofs cannot be finished in 48 hours, whatever the number of agents:

- **F26** needs 7 days, then 30 days, of her running. Build the harness and start the clock.
- **F22** needs about 1,000 graded runs after F21 exists. Build the harness and run the three-history pilot if the model budget allows it.
- **F25** compares two versions of her research process on a stream of accepted improvements. Build it, and take one external technology through the whole path.

## First: one shared contract

Fifteen builders can only work in parallel if they agree on the shapes first. One agent on `opus` writes this before any builder starts:

1. `docs/contracts/L3-shared.md`: the records every entry shares. Mission, step and lease. Capability contract and call result. Memory record (known, believed, inferred, unknown, with source and expiry). Skill and candidate record. Measurement, budget and intervention events.
2. The same shapes as typed Python in one module.
3. **One migration, `0004_level3.sql`, with every table Level 3 needs.** Migrations must run 1 to N with no gaps and can never change once applied, so separate builders must not add their own. After this, only the lead hands out a number.

The lead reads it, pushes it, and only then starts builders. Examiners may start at once from the specs and adjust names when it lands.

## Her brain

The owner's decision, 1 January 2027: no API credits, only his Claude subscription. So Tanishi has two brains:

| Step | Brain |
|---|---|
| Planning, research and other steps with **no personal data** | His Claude plan, through the `claude` he installed and signed in to (`claude -p`) |
| Anything with his memory, saved facts or private files | Ollama, on the Mac |
| Experiments with hundreds of runs (F21, F22, the F04 judge) | Ollama, one fixed model |

- The F14 builder builds this adapter **first**, from `references/claude-plan-brain.md` in the `tanishi-reference` skill. It is off by default and turned on by the owner's own setting.
- Claude returns the next action as JSON with every one of its own tools removed. Tanishi runs the action through `ToolRegistry.execute()` and the Warden. Nothing else is acceptable.
- No API key is ever used. The API spend cap stays $0.
- His plan's limits are shared with the agents that build her. One call at a time, and run F17 when few builders are working. Reaching a limit pauses a mission; it does not fail it.

## Tracks

Each track has one builder at a time. Tracks run side by side and use small fakes for parts that do not exist yet.

| Track | Entries, in order |
|---|---|
| Landing | The open pull requests, then F01 to F11 only as far as landing needs |
| Spine | F12, F13, F16 |
| Hands | F14, F15, F18 |
| Mind | F20, F21, F19 |
| Evolution | F23, F25 |
| Measure | F24, F17, F22, F26 (the harnesses; the runs come later) |

- Roles are in `.claude/agents/`: examiner, builder, breaker, verifier, scout. Each loads the code map and the reference notes, so nobody explores the repo or the web again.
- **At most 12 agents at once. At most 3 of them running tests, and 1 using Ollama**, because the Mac has 16 GB. CI is the full test run.
- When an entry's builder finishes, start its breaker and the track's next builder together. Verify as soon as the fixes are in. Never let built work queue up for checking.

## Times

Targets, counted from the start. If one slips, say so in `PROGRESS.md` and carry on.

| Hours | Target |
|---|---|
| 0 to 3 | The open work is landed. The shared contract and migration are pushed. Examiners are running for all tracks |
| 3 to 10 | All 15 exams are pushed, hashes first. F12, F14, F20, F23 and F24 are being built |
| 10 to 28 | The rest is built. Breakers follow each builder |
| 28 to 36 | Fakes are replaced by the real parts. One complete mission runs through the real product |
| 36 to 44 | F17: three held-out objectives with two kills each. The F22 pilot. The F26 clock starts |
| 44 to 47 | Fix what F17 exposed. Fresh-clone verification of everything |
| 47 to 48 | The report |

If the sprint falls behind, make entries thinner, not fewer: fewer browser actions, fewer memory types, one app instead of many. Move what you cut to a `later` sub-check, and list it. Never cut a kill test, an independent verifier or a published failure.

## Landing

- This branch already contains 20 of the 22 open pull requests, merged and conflict-free. Once its `gates` check is green, merge it as a merge commit and GitHub closes the originals.
- If `gates` is red: read the failure first. On 27 December #78 and #79 failed once, #78 with "Event loop is closed", which may be a flaky test. Re-run it once. If it fails again, land branch `agent/land/batch-a` (the first 12) alone and fix the rest here.
- Then #80, then #81, in that order, as merge commits. #80 will conflict in `build/HELDOUT_COMMITMENTS.json`; keep both sides.
- Three local branches hold extra tests that were never pushed: `agent/judge/f04`, `agent/loop/f05-fix`, `agent/strengthen/f01`. Push them and land them too.
- Four pushed branches from 27 December have no pull request: `agent/mutation/f09-gate`, `agent/mutation/f09-policy`, `agent/mutation/f09-sandbox` and `agent/break/f10`. Land the F09 work. Give the F10 break to a builder to fix.
- After that, land in bundles every few hours, not one pull request at a time. New work starts from the newest landing branch when `main` is behind.
- Merge only with `build/merge_pr.sh`. **If the merge is refused by the permission system, do not retry it and do not look for another way.** Write the one command under "Needs the owner" in `PROGRESS.md`, and keep building on the landing branch. Nobody waits.
- After each landing: `git fetch origin`, regenerate the code map, commit it.

## Known traps

- **SQLite:** check `sqlite3.sqlite_version` before F12. Versions before 3.51.3 can corrupt the database, except 3.44.6 and 3.50.7. The runner must refuse to start on a bad one. Put that in startup, not at import, because CI's version is probably old too.
- **`anthropic`:** CI installs 2.x and the Mac's `.venv` had 1.12.1. Pin one version in `pyproject.toml` in the first landing.
- **CI has no browser, no Mac and no Ollama**, and `.github/` is protected. Tests use fakes; the entry's check uses the real thing. If CI needs a browser, write an owner patch.
- **F18 needs a macOS permission** only the owner can give. Build it against a fake, and label the real run `owner`.
- **Two brains, two results.** F17's objectives contain no personal data, so they run on his Claude plan. Record the brain on every step and name it in the report. If the plan brain does not work in time, run F17 on Ollama and say so; a 4B model will probably fail long missions.

## What does not bend for the deadline

- Exams before builds, and builders never see them.
- No loosened test, no `--admin`, no merge before `gates` is green.
- The Warden, its keys, the gate, the exams, the logs and the emergency stop stay out of reach.
- F17 objectives are never reused. A second attempt gets new ones.
- No paid API call, and no API key. His Claude plan through `claude -p` is allowed as described in "Her brain".
- The owner's real data is never opened: `~/.tanishi`, `tanishi-private`, any `.env`.

## At the deadline

1. Push everything.
2. Write `build/l3/SPRINT_REPORT.md` in plain words: a table of all 15 entries with built, proved or neither; what remains for each; F17's result with every attempt; interventions; cost; and the one thing that slowed the sprint most.
3. Update `build/UPDATES.md` and `build/PROGRESS.md`, then stop. The owner decides what happens next.
