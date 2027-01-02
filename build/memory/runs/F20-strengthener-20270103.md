# F20 rule-3 strengthener (2027-01-03)

Target: the 225 survivors of the verifier's rule-3 discovery run for F20 (`rule3-l3a-20270102/F20`): store.py 215,
privacy.py 4, brain.py 1, dream.py 2, skill_extractor.py 2. Only tests and ledger entries were added; no product code changed.

1. What did I learn about the code? `store.py` has `from __future__ import annotations`, so the `X | None -> X & None`
   annotation mutants run at import but are never evaluated; `typing.get_type_hints` evaluates them, so one test kills
   them. `*` in a signature mutates to `/`, which a "keyword-only" test kills. A mutated `except X:` clause only
   misbehaves when an exception actually reaches it, so the way to kill it is a test that makes the guarded call fail and
   checks the exception type that comes out (a NameError replaces it in the mutant).
2. What did not work? Nothing blocked. The machine load reached 188, so mutation checks ran one mutant at a time
   against my own tests (my own script, not `f09.py`).
3. What is still open? Five store.py mutants are equivalent and have ledger entries: the `or 1.0` fallback of `avg` in
   `_bm25` (two) and three in `_covers` (the two prefix tests are the same test once both words have five letters).
4. What should the next agent do? Run the lead's full confirmation (`f09.py --changed`) on this branch. New files:
   `tests/memory/test_f20_rule3_store_{write,read,answer}.py`, `tests/memory/test_f20_rule3_local_model_gates.py`,
   `tests/core/test_f20_rule3_local_gates.py`. Each listed mutant was applied by hand and killed, except the five ledgered.
