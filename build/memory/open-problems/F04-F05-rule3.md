# F04 and F05 rule 3: what still survives, and what I could not make the harness credit

No product bug blocks rule 3 for these entries (the one cosmetic bug is in `F05-rule3.md`). What is left are
mutants that my tests kill when run alone (I check each with a mutate-and-restore loop that sets
`PYTHONDONTWRITEBYTECODE=1`) but that the F09 harness does not count as killed.

Last runs (logs in /Users/jmishra/Personal/tanishi-run-logs/strengthen-f04-f05/), on a machine at load 12 to 150
(five to seven F09 runs going at once):
- F04 `55c523b..7ef49b2`: best valid run (`final8-F04.log`, commit d341423, baseline green): 5 unexplained,
  `tanishi/arena/ollama.py:83` (annotation of `parse_endpoint`) and `tanishi/sandbox/core.py:89` (four defaults of
  `Sandbox.__init__`: `max_processes` 64 and `max_disk_mb` 128, each plus and minus one). A later run
  (`final10-F04.log`) is not valid: its baseline failed two sandbox timeout tests at load 100 or more.
- F05 `599e0a8..e9fb625` (`final10-F05a.log`, commit df14ff1): 4 unexplained, `predictions.py:180` (annotation of
  `_resolve`), `workspace.py:265` (the `max_chars=20000` default of `describe`, twice) and `runner.py:358` (`or` to
  `and` in the workspace-inside-the-repo check; a test of mine kills it alone and it was killed in earlier runs).
- F05 `55c523b..ac041b7` (`final10-F05b.log`, commit df14ff1): 5 unexplained, the signature lines of
  `_untouched` (runner.py:678), `_site` (runner.py:737, twice), `_accept` (sitewatch.py:178) and `problems`
  (sitewatch.py:254).
All of these have a test in tests/arena that kills them when run alone. Seven others are in the ledger as equivalent.

What I learned about the harness, for whoever runs it next:
1. Each mutant gets about 20 s of wall clock. The report's `tests_run` is how many tests ran in that time, `b_wall`
   how long they took. A mutant whose set is slow (`b_wall` 40 s or more) is killed only if a test that kills it is
   among the first few dozen the harness runs. Under load the same mutant is killed in one run and survives in the next.
2. A module-level line (a signature, a default, a class field, an annotation) is credited to the tests that run it
   while they run: a test that calls the function is credited for the function's signature line; a test that only reads
   `module.f` is not. Calling the function and then checking `typing.get_type_hints`, `inspect.signature` and the
   defaults in the same test is what killed most of them. Repeating that cheap test 24 times (different test ids)
   killed the class-body lines of `LoopRunner` and `LoopResult` that one copy did not.
3. `describe`'s default (and the class-method signature lines above), `Sandbox.__init__`'s defaults and `parse_endpoint`'s annotation are still not credited to
   any of my tests (call, fresh copy, child process, repeats, three directories), so I think the harness gives them
   only to tests that import the module inside the test. I could not confirm that without reading the check.

What I would do next: run the three ranges when the machine is quiet (one at a time). If `ollama.py:83`,
`core.py:89` and `workspace.py:265` still survive, the lead decides whether the ledger can take them; I did not ledger
them because they are not equivalent: each is killed by `tests/arena/test_f04_rule3_sandbox.py`,
`test_f04_rule3_ollama.py` and `test_f05_rule3_workspace_land.py` when those run alone.

A 4 s wait in front of the same checks (so they would sort first if the harness ran slow tests first) changed
nothing, so I removed it; ordering by duration does not explain the survivors.
