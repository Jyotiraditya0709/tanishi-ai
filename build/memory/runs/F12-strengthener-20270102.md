# Test strengthener · F12 (rule 3) · 2027-01-02

Branch `agent/strengthen/f12`, from origin/main 201417b (rebased onto 33c9623). I did not build F12. The verifier's rule-3 run
(D56, synthetic base 31190c2) had 805 mutants in F12's files: 170 killed, 209 survived, 426 not run before the tool's
deadline. I added only new files under `tests/missions/` and 24 entries to `docs/mutation/ledger.json`. No product code
changed; no product bug found (no `open-problems` file).

Files (each names its modules literally so the harness selects them): `test_f12_rule3_base.py` (safety, store, create, db,
events, the capabilities hook), `test_f12_rule3_cli.py` (plist, `python -m tanishi.runner`),
`test_f12_rule3_runner_{units,loop,steps,act}.py` (the runner), `f12_rule3_kit.py` (fakes). About 440 tests, 15 to 70 s
together depending on machine load. No process, no kill, no real sleep: a temp Core State, a fake registry and heartbeat
thread, and a fake clock (`runner.time` is replaced) for the run loop. `require_safe_sqlite` is replaced on the runner
module, so the tests also run on CI's old SQLite.

**Result.** Last complete run (`/Users/jmishra/Personal/tanishi-run-logs/strengthen-f12/f09-run3-full.log`, 814 runs in 962 s,
0 not run): 748 killed, 24 survivors all explained by ledger entries, 33 survivors unexplained, every one a line that runs
only at import (a def line with `| None` or `*`, a default, a constant, a class field). By file: runner.py 27, store.py 3,
db.py 1, events.py 1, `__main__` 1; create, safety, plist, capabilities/core 0. After that run I changed the import-time
tests (below). That change kills all 33 in my own mutant runner and under an in-memory import-hook emulation, but I have
no F09 run that confirms it: the two runs after it (5 and 6 minutes of mutants at most) hit the repo-wide baseline,
which took 55 and then more than 63 minutes on a machine at load 10 to 35 and left nothing for mutants.

**What did we learn?** Most survivors were code no fast test reached: the lease-wait loop, `_act_contract`, `_close_hold`,
`_resolve`, `_movable`, the CLI and the plist had only subprocess tests or none. The runner is testable in-process once
`require_safe_sqlite` and `HeartbeatWorker` are replaced on the runner module. Import-time lines are different: the harness
selects only tests that run the mutated line, and a module imported at collection runs them outside any test. The F10
strengthener re-executed the module source in the test (`_fresh_copy`); I did the same (`fresh_copy` in the kit), first
reading the file, then through `importlib.util.find_spec`. Neither killed the def-line mutants in F09 even though both kill
them locally. The last version runs every such test twice, against the imported module (which certainly carries the
mutation) and against a fresh copy (which makes the test count as running the line). Not confirmed by F09.

**What failed, and why?** Four confirmation runs were lost or partial: run 1 (baseline 55 min, 80 s of mutants), run 4 (a
probe test that wrote its findings to a temp dir the harness removes, so it taught nothing; baseline 55 min, 13 of 55
mutants ran), run 5 (baseline timed out). Run 2 and 3 were complete in the mutant phase. Also, the baseline fails
`tests/tools/test_f02_honest_failures.py::test_kill_process_name_is_text_not_a_pattern` on this Mac even alone; it is not
mine.

**Which assumption was wrong?** That a kill needs only a failing test. F09 also has to count the test as running the line.
And that every survivor can be killed: 24 are equivalent and are in the ledger with reasons (single-column `fetchone()[-1]`,
`rows[-1]` of a `LIMIT 1 ... RETURNING`, a `-1` default that only feeds `max()` with a value never negative, `>=` against `>`
where the equal case returns at once, `args[0:]` against `args[1:]` when `args[0]` is `"run"`, the second clause of
`_movable` that `any()` already asks, and `yes = {"left": 2}` that is zeroed on first use).

**What should the next agent know?** `/Users/jmishra/Personal/tanishi-run-logs/strengthen-f12/mutcheck.py` applies each
non-killed mutant from a verifier report to the worktree (the report's `before`/`after` text is exact), runs chosen tests
and prints survivors; about 3 s per mutant. Never run it while editing the files it mutates, and delete `__pycache__`
afterwards: a same-size mutation restored within the same second leaves a stale `.pyc` that made one of my own tests fail
on unmutated code. Do not start the real check when the machine is loaded: the baseline scales with load and the mutant
phase gets what is left of about 3300 s. If the 33 import-time survivors remain after the last change, the next step is to
find out what a mutant looks like from inside a test (write findings to a path the harness keeps, e.g. under
`tests/`, not a temp dir), or to ledger them the way F10 did `arena/judge.py:132`.
