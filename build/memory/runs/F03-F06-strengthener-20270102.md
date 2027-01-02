# F03 and F06 rule-3 strengthener, 2027-01-02

Built neither entry. Two new test files, no product code changed.

- F06 `_commit` `exist_ok=True` -> `False`: tests/publisher/test_f06_rule3_last.py calls `_commit` with the receipt folder already there. Hand-mutated: fails; unmutated: passes.
- F03 `begin_query` `used >= cap` -> `used > cap`: the gate's own check was shadowed by `charge_query`'s identical check, so only a need at its cap with a folder that no longer matches tells them apart (the cap must answer first, "whatever its folder looks like"). tests/needs/test_f03_rule3_last.py. Hand-mutated: fails; unmutated: passes. Not equivalent, no ledger entry.
- tests/loop/test_site_area.py: passes (9 passed) on current main under the f09 python; D58's PYTHONPATH clearing (PR #90) fixed the outer-sitecustomize shadowing that failed it in the baseline.
- Rule 3 re-run in a fresh clone with the branch: F06 55c523b..7221090 PASS 27/0; F03 55c523b..b74888c PASS 28/0. Logs in tanishi-run-logs/strengthen-f03-f06/.

1. What did I do? Two kill tests. 2. What surprised me? The F03 mutant is only visible through the refusal reason. 3. What would I change? Nothing. 4. Next agent: a duplicated guard hides a mutant; test the path where only the first guard can answer.
