# F19 rule-3 strengthener, 2027-01-03

Wrote tests/initiative/test_f19_rule3_{timeutil,policy,cli,report,daemon,propose,needs}.py (307 tests, about 45 s)
for the 493 survivors the verifier's discovery run listed for F19, and 28 ledger entries in docs/mutation/ledger.json.
No product code changed.

1. **What did we learn?**
   - The existing F19 test never imports `needs` or `cli`, so the harness ran almost nothing against them; naming the
     module in a test is what selects it. Whole-object comparisons (`Need(...) == ...`) with a fixed `now` kill
     operator, number and boundary mutants together.
   - A mutant that swaps an exception class for `CosmicRayTestingException` is killed by any test that makes the
     `try` raise, because the except tuple is evaluated only then (NameError). No special test is needed.
   - The daemon loop can be driven with no sleep: replace `daemon.time` and `daemon.datetime`, and let a fake `stop.wait`
     move the clocks and plant events, one step per loop turn.
2. **What failed, and why?**
   - First drafts assumed `origin='user'` and a `[]` budget would be refused; the schema wants `owner`, and
     `data.get("budget") or {}` accepts `[]`. Tests now say what the code does.
3. **Which assumption was wrong?**
   - That every listed survivor needs a test. 28 are equivalent: annotations under `from __future__`, `row[-1]` on
     one-column rows, a `/ sign` where sign is +-1, and joins the plan-node loop has already made.
4. **What should the next agent know?**
   - I checked each survivor by applying it by hand in a loop over the report (not with f09.py); all but the 28 died.
     The three multi-line mutants the loop cannot apply (`for ... in conn.execute(` in propose.py) were applied by hand.
   - Each new test takes 0.1 s because every test migrates a fresh Core State.
