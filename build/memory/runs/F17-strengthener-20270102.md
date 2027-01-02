# Test strengthener, F17 (rule 3), 2027-01-02

Branch `agent/strengthen/f17`, from origin/main 4e459b7. I did not build F17. The verifier's rule-3 run on main 8494d32
(D56) left 1001 of 1220 mutants unexplained in F17's changed code: `missions/hands.py` 783, `serve.py` 134,
`objective.py` 35, `verify.py` 17 (none killed), `__main__.py` 12 (none killed), `plans/store.py` 61, `plans/engine.py` 19.
I added 10 new test files (all `tests/missions/test_f17_rule3_*.py`, plus the helper `f17r3_kit.py`) and 36 ledger entries.
No product code and no existing test changed.

- `hands_pure`, `hands_http`, `hands_browser_and_files`, `hands_session`, `hands_guard`: every helper of `hands.py`, the
  request helper against a loopback server, the HTTP and browser adapters over a scripted session, the workspace hands, the
  contracts and their registration, `ReadingSession` over a fake page with a fake clock, the guard proxy (allow, 403, 400,
  504, hop headers, Host, the Warden asked each time), and the reaper of a dead runner's browsers.
- `serve`: the loop, the caps on acts and brain calls (real budgets), the hooks and the registry for an objective.
- `plans_store`, `plans_engine`, `objective`, `verify_main`: effect identity and key inheritance, refusal memory, replans,
  the snapshot, the unmet rounds, starting tasks, the done-check, `verify.record`, the front door.

**What did we learn?** The survivors were not weak assertions but code nobody drove without a real browser or a real
runner: `op_submit`, the proxy, `_fit` and `serve.run` had no fast test at all. Fakes at the right seam (a fake page and a
fake clock injected into `hands`, `ToolRegistry`-free stand-ins for the parent runner's methods, loopback servers in this
process) reach every line in seconds. Annotation mutants (`str | None` to `str & None`) and signature mutants (`*` to `/`)
die to `typing.get_type_hints` and a positional call that must raise TypeError.

**What failed, and why?** My first `_fit` test used an input that can never shrink and then parsed the cut text as JSON.
The machine was loaded (load average up to 80), so the mutation loop I wrote (`mut.py`, private copies of the worktree, five
workers) took 20 to 30 minutes per 300 mutants. Done steps are final (a trigger), so a test cannot edit a done step twice.
pytest swaps `sys.stdout` back when the test body starts, so a fixture cannot install a fake stream.

**Which assumption was wrong?** That the real survivors would be hard. About 45 were equivalent for plain reasons: a SELECT
of one column read as `row[0]` or `row[-1]`, a `json.loads` of a column the schema already checks with `json_valid`, a
`partition` index whose result is only tested for truthiness, and a line that cannot run (see
`build/memory/open-problems/F17-rule3.md`).

Runs (logs in `/Users/jmishra/Personal/tanishi-run-logs/strengthen-f17/`): local `mut.py` over the D56 report, then the
f09 range on a synthetic base (`f09-run1.log`: 1218 mutants, 11 survivors with a generic ledger reason; `f09-run2.log`: 9 left,
which the checker wants *run by a test* when they sit on a line no test reaches), then tests that run the `except ValueError`
handlers (by making `json.loads` or `urlsplit` raise) and the dead `return 2` killed those nine and their ledger entries went.
`f09-run3.log`: the whole D56 range, rule 3 PASS, 29 passed, 0 failed.
