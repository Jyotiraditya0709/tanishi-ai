# F22 notes fixer, 2027-01-02

1. What did I do? Reproduced the default learner end to end (fake model, then real gemma3:4b, synthetic "zarb" rule).
   With feedback in F21's exact form (`1 zarb = 3 pints`) it already froze non-empty notes. The pilot's feedback was
   not in that form as far as I can tell (I never saw it): F21's compiler (`learn._FACT`) carries only
   `1 <unit> = <n> <word>`, so any other wording compiles nothing, the history's notes stay `[]`. Fixed in the F22
   adapter (`notes_f21_learner.stated_facts`, `_note_of`): a quantity stated in other words ("a zarb is worth 3 pints",
   "3 pints per zarb") is also given to F21 in its own form; nothing else of the feedback is carried. F21's compiler is untouched.
   Also: a refused compile or promote (exit 3) was dropped without a trace, and judge sets were looked up by the
   task's family name though the contract keys them by folder name (no match = promotion silently skipped). Both
   now recorded in `learner/failures.jsonl` / matched when the slot has one set.
2. Triple requests: not a retry bug. `OllamaExecutor` retries once at most. With empty learned notes the sham text
   has length 0, so none, sham and learned send the byte-identical request (seed depends on stage and task id, not
   arm): 3 identical requests per hidden task. Follows from the contract plus empty notes; gone when notes exist.
3. Not shown: that the real pilot's feedback wording is now covered. Unknown wording (e.g. "multiply by 7" with no
   unit fact) still teaches nothing; now it says so in failures.jsonl.
4. Next agent: the slow tests are the three end-to-end ones in tests/arena/test_notes_learner_learns.py (~5 min).
   The world needs `learner_packages` naming the grader package, or promotion's judge gets ModuleNotFoundError.

5. Update (contract r4): the lookup cause the examiner found is real and fixed: `judge_sets_of` now matches the judge
   folder by the `family` of its task files (family is `<phase>-h<slot>-<unit>`, folder `<unit>`); no match = not promoted,
   recorded in failures.jsonl. My earlier 'single set fallback' was dropped. The wording tolerance stays (extra, untested against the real grader).
