# Test strengthener · F10 (rule 3) · 2027-01-02

Branch `agent/strengthen/f10`, from origin/main aa908e9. I did not build F10. The verifier's rule-3 run (synthetic base per
D56) left 351 unexplained survivors in F10's changed code: 332 in `tanishi/rehearsal/`, 18 in `publisher/verify.py`, 2 in
`publisher/receipt.py`, 1 each in `arena/judge.py` and `arena/runner.py`. I added three new test files and six ledger
entries. No product code changed.

- `tests/rehearsal/test_f10_mutation_strength.py`: direct tests of every helper, the CLI and `judge_step`, plus a whole
  `run_turn` against a throwaway clone with a fake judge child (`_run_judge`), fake digest and fake loopback backend.
- `tests/publisher/test_f10_publisher_strength.py`, `tests/arena/test_f10_arena_strength.py`.
- Ledger: 6 `equivalent` entries (receipt.py `>= 3`, receipt.py `continue`->`break`, turn.py two `strict=True` zips and
  `exist_ok=False`, judge.py `on_run` annotation).

**What did we learn?** The rehearsal tests did not kill 299 of 302 turn.py mutants because the one real turn test needs
sandbox-exec and a minute, and the harness selects only tests that run the mutated line. The real turn is now also run
in seconds with three stand-ins (judge child, model digest, loopback backend); everything else in it is real (F03 intake
and gates, the event log, F06 receipt format and base-gate verdict, git). Module-level lines (annotations, `@dataclass
(frozen=True)`) run at import, so no test "runs" them: a test must re-execute the module source as a second copy under
another name (`_fresh_copy`) for the harness to count it. That killed the turn/cli/judge_step annotation and `frozen`
mutants. It did not work for `arena/judge.py:132`, where the mutant still survived with three different tests that fail
on it when run directly; I could not see why from outside `build/checks/`, and ledgered it the way F15 did.

**What failed, and why?** My first turn tests took 66 s; every mutant reruns the tests that run its line, so I cut the
number of full turns to about seven (about 25 s for the file). A test that ran a second turn in the same clone failed
on "main must be checked out", which hid a survivor (`except judge_mod.Refused`); reset the clone between turns.

**Which assumption was wrong?** That survivors were weak assertions. Most were inputs nobody gave: a control with a
different model, an unnamed control, a non-ASCII commitment, a seed at the limit, a path outside the clone.

Runs (reports in `/Users/jmishra/Personal/tanishi-run-logs/strengthen-f10/`): rehearsal package alone 332 -> 21 survivors;
publisher and arena 5 -> 3; the full D56 range 413 mutants, 2 left (the judge annotation, and a ledger reason that was too
generic, since fixed); then the judge range alone (rule 3 PASS) and judge plus receipt (receipt PASS). No single full run
after the last ledger edit: that was the second full run's limit.
