# Test strengthener · F26 (rule 3) · 2027-01-03

Branch `agent/strengthen/f26`, from origin/main 645817f. I did not build F26. The verifier's rule-3 discovery run (D56,
synthetic base b6d8ee4 = main with `tanishi/proof/` removed) listed 247 survivors in `__main__.py` (10), `derive.py` (136)
and `harness.py` (101). I added three test files in `tests/proof/` (`test_f26_rule3_derive.py`, `_harness.py`, `_cli.py`,
about 180 tests, 15 s on a loaded machine) and 36 ledger entries. No product code changed; no product bug found.

**Result by my own check** (not F09: `mut.py` in `/private/tmp/tanishi-scratch/strengthen-f26/` applies each reported
mutation to a scratch copy and runs my three files with `-x`). Of the 226 survivors that are not annotations, 211 are
killed; the other 15 are ledger entries (below). The 21 annotation mutants (`|` to `&` in signatures of modules with
`from __future__ import annotations`) are ledger entries too. I did not run `f09.py`.

**What did we learn?** (1) The existing builder test ran the code but asserted little: nearly all survivors were arithmetic,
boundary and `not` flips that only a hand-computed number exposes. (2) Exact boundaries need exact inputs: for the
`/ 86400` in three messages I chose timestamps that round differently under 86399 and 86401 (604756.0 and 604757.7 seconds
for `.3f`; 604363.0 and 604372.4 for `.2f`), and for the tick threshold a `tick_s` that puts the threshold just either
side of 1 (`51840 / 1.000005`). (3) The Core State database refuses a non-JSON payload, so the `except ValueError` in
`_proof_rows` needs a fake connection. (4) `_exclusive` is not re-entrant across two handles of the same file (flock on a
second open blocks): nesting it in a test hangs.

**What failed, and why?** My first full run of the harness tests hung for 10 minutes on the nested lock in (4); I should have
run the file with a hard time limit. The machine was at load 85 for part of the mutation pass, so each mutant took 10 to 16 s.

**Which assumption was wrong?** That a mutation pass over the worktree was safe to leave running: it is not, and a hung test cost 10 minutes.

**What should the next agent know?** Run the mutation pass from a scratch copy, not the worktree, and restrict it
to the mutants of one module. Keep fakes small: a fake `datetime` class for the harness clock, a fake `rmtree` that honours
`ignore_errors`, a proxy for `os.replace` that fails once.

Unfinished: nothing known, and no F09 confirmation run yet (the lead schedules it). The 15 ledger entries for unreachable or identical code: `derive.py` 231
(`>` vs `>=` on the start row's own id), 129 and `harness.py` 65 (`[0]` vs `[-1]` of a one-column row), `derive.py` 123 and
`harness.py` 60 (`zip strict`), `derive.py` 227 (two, `else 0` after an earlier refusal on empty rows), 250 and 318
(`from_id - 1` vs `from_id`), 298 (three, `_num`'s else arm after `_invalid_events`), `harness.py` 158 (day already
refused), 268 and 271 (`- 0` slices starting one row later than the start row, which is neither a tick nor a runner_started).
