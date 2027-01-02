# Examiner · F09 · import-time mutants · 2027-01-02

Branch `agent/exam/f09-import-time` (from origin/main 244270b). Three strengtheners reported mutants on lines that run
only at import (defaults, decorators, annotations, constants) surviving `--changed` runs although a repo test kills
them when applied by hand.

**What did we learn?** The cause was selection, in `build/checks/f09.py` `run_all` (the old inner `selection()`, now
`Selector.budgeted`): a module-level line runs once per process, while the module is imported, so the tracer credits
it to collection or to whichever test imported the module first. The tool then picked "tests that run code using the
names the line defines, then the module's tests", fastest first, and cut at the 20 s budget. On brain.py that cut
kept 46-71 of about 520 tests, and the killers (`test_build_messages_defaults_...`, the `_learn_skill` static-method
test) run `_build_messages`/`_learn_skill` bodies, which do not mention those names, so they sat behind the cut. The
cut moved with the machine's load (baseline durations), which is why RELEVANCE_SCAN was killed in runs 1-3 and not in
run 4. Reproduced on a synthetic range with only brain.py:309 and :655 (base 4b5679d on a clone of c16b8b1): old tool
309 survived with 63 tests, 655 killed with 208 this time. Fixed tool: both killed (522 tests selected, the killer
reached in 18-33 s).

**The fix.** `Selector.pick`: an import-time line (module level, or a function line the baseline ran only outside any
test) runs the old budgeted selection first, then, with no budget, the tests that ran the body of what the line
defines, the users of its names, every test that ran any line of the module, and every test in a file naming the
module. Only ever a superset. Neutral rewrites use the same rule (stricter); canaries keep the budget (so a control
is not loosened). New sub-check `self-test: import-time mutants run the tests that import the module` (tiny project,
budget 0): each import-time mutant must survive the budgeted selection and be killed by the full one; two fakes (a
`pick` that claims import-time but adds nothing; the old rule) both fail it. About 20 s.

**Which assumption was wrong?** That the F10 annotation survivors are the same bug. They are not: rehearsal/cli.py,
judge_step.py, turn.py and arena/judge.py all have `from __future__ import annotations`, so `X | None` -> `X & None`
is never evaluated. They need `equivalent` ledger entries (or a test that calls `typing.get_type_hints`). F07's
chat_context.py:28 is the same shape but was killed in the rerun: a strengthener test evaluates the hints.

**What should the next agent know?** F07 rerun on c16b8b1 with the fixed tool (5 workers): `F09 --changed
55c523b..0258601: rule 3 PASS, 42 passed, 0 failed (1547s).` 38 of 349 mutants are import-time, all killed; queue
358 s. The cost lands only on import-time survivors (one run of the whole module suite each); on the full F09 run the
sandbox modules have many module-level ledger entries, so watch the 55-minute deadline there. Logs:
/private/tmp/tanishi-scratch/examiner-f09/logs/.
