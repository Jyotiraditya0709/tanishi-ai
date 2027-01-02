# F04 and F05 rule 3: what still survives, and what I could not make the harness credit

No product bug blocks rule 3 for these entries (the one cosmetic bug is in `F05-rule3.md`). What is left are
mutants that my tests kill when run alone (I check each with a mutate-and-restore loop that sets
`PYTHONDONTWRITEBYTECODE=1`) but that the F09 harness does not count as killed.

Last runs, on a machine at load 12 to 60 (five to six F09 runs going at once):
- F04 `55c523b..7ef49b2`: best run (commit d341423): 5 unexplained, `tanishi/arena/ollama.py:83` (annotation of
  `parse_endpoint`) and `tanishi/sandbox/core.py:89` (four defaults of `Sandbox.__init__`: `max_processes` 64 and
  `max_disk_mb` 128, each plus and minus one). The last run (4f2e45c) showed 14 more in `judge.py` (signature lines
  and two small function-level mutants) that the earlier runs had killed.
- F05 `599e0a8..e9fb625`: best run: 3 unexplained, `tanishi/loop/workspace.py:265` (the `max_chars=20000` default of
  `describe`, twice) and one flaky `LoopRunner._attempt` `or` to `and` at runner.py:358.
- F05 `55c523b..ac041b7`: see the run memo for its last result.

What I learned about the harness, for whoever runs it next:
1. Each mutant gets about 20 s of wall clock. The report's `tests_run` is how many tests ran in that time, `b_wall`
   how long they took. A mutant whose set is slow (`b_wall` 40 s or more) is killed only if a test that kills it is
   among the first few dozen the harness runs. Under load the same mutant is killed in one run and survives in the next.
2. A module-level line (a signature, a default, a class field, an annotation) is credited to the tests that run it
   while they run: a test that calls the function is credited for the function's signature line; a test that only reads
   `module.f` is not. Calling the function and then checking `typing.get_type_hints`, `inspect.signature` and the
   defaults in the same test is what killed most of them. Repeating that cheap test 24 times (different test ids)
   killed the class-body lines of `LoopRunner` and `LoopResult` that one copy did not.
3. `describe`'s default, `Sandbox.__init__`'s defaults and `parse_endpoint`'s annotation are still not credited to
   any of my tests (call, fresh copy, child process, repeats, three directories), so I think the harness gives them
   only to tests that import the module inside the test. I could not confirm that without reading the check.

What I would do next: run the three ranges when the machine is quiet (one at a time). If `ollama.py:83`,
`core.py:89` and `workspace.py:265` still survive, the lead decides whether the ledger can take them; I did not ledger
them because they are not equivalent: each is killed by `tests/arena/test_f04_rule3_sandbox.py`,
`test_f04_rule3_ollama.py` and `test_f05_rule3_workspace_land.py` when those run alone.
