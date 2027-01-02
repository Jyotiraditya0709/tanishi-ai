# F24 · rule-3 strengthener (strengthen-f24, 2027-01-03)

Branch agent/strengthen/f24 from origin/main 645817f. Work list: the 329 unexplained F24 mutants of the discovery run in
`rule3-l3b-20270102/F24` (292 survived, 37 not run). Six new test files (`tests/speed/test_f24_rule3_*.py`, 255 tests,
about 12 s together, all in-process: no subprocess, no network, no sleeps, no real `claude`) and six ledger entries.

1. What did we learn? F24's own tests drove everything through `python -m tanishi.speed` in a subprocess, so the
   mutation harness saw almost none of it: every module had its `tests_run` at 2 to 23 slow tests and the survivors were
   mostly ordinary branches, boundaries and constants, not subtle ones. Direct in-process tests killed all but six
   mutants on the first or second try. The six left are equivalent (ledgered): `v >= 0` against `v > 0` / `v >= 1` and a
   `-1` default in `_usage` (all land on the same `else 0`), `rows_written[-1]` on a one-element list (twice), and
   `while i <= len(waits)` in `Runner._ask` (`i` never reaches 4 at the loop test).
2. What failed, and why? Three of my own first-draft tests were too weak: a 600-character error made `[-300:]` and `[+300:]`
   the same text; a background "record" that finished within two loop turns made `if run.pending` look harmless (it
   needs a record that takes longer than the mission); and the effect's trace clip (`text[:600]`) was never checked with
   a long receipt. Checked by applying each mutant by hand.
3. Which assumption was wrong? That `capabilities.call` has to be real to test `Runner._act`. A 25-line fake that hands the
   raw text to `RAW_TEXT`, finishes its "recording" a few loop turns later and confirms a delivery only when it names the
   mission reproduces every branch the runner reads, and a test is about 0.1 s instead of the real call's 0.1 s each.
   One test at the end still uses the real call (through a fake `workload._post`).
4. What should the next agent know? Own mini-harness: apply each `before`/`after` of the report's JSON to its line, run
   only your new tests, restore. It needs no cosmic-ray and takes about 8 s per mutant on a loaded Mac; run it on a copy of
   the tree so you can keep working. `*` to `/` in a keyword-only signature and `X | None` annotations under
   `from __future__ import annotations` are killed by `inspect.signature` and `typing.get_type_hints`. Patch
   `rn.asyncio.sleep` to see the runner's waits (30, 120, 300 and 1.0 seconds) without waiting.
