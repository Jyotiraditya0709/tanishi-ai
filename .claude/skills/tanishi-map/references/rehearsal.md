# rehearsal

### tanishi/rehearsal/__init__.py (27 lines)
The rehearsal (F10): one full turn of the loop on a synthetic need, labelled a rehearsal everywhere.

### tanishi/rehearsal/__main__.py (6 lines)

### tanishi/rehearsal/cli.py (66 lines)
`python -m tanishi.rehearsal run`: one rehearsal turn (see tanishi.rehearsal and docs/contracts/F10.md).
- L47 `main(argv)`

### tanishi/rehearsal/judge_step.py (50 lines)
One judge attempt for a rehearsal turn, in its own process: `python -m tanishi.rehearsal.judge_step`.
- L25 `main(argv)`

### tanishi/rehearsal/turn.py (623 lines)
One rehearsal turn: need, exam, build, judge, receipt, publish (docs/contracts/F10.md).
- L100 class **RehearsalError** The turn could not be completed. The message says at which stage and why.
- L104 class **UsageError** The inputs are not a turn that can be run. Nothing was recorded or committed.
- L109 class **Candidate** One attempt's config: the build stage's own (control False) or a seeded control.
- L120 class **TurnResult**
  - L128 `as_dict()`
- L175 `parse_seeds(text)`
- L245 `propose(title, criteria, baseline, n)` The build stage: up to `n` candidate configs of its own, from the need and the baseline only.
- L349 `run_turn(*, repo, need, heldout, baseline, controls, seeds, max_candidates, model, log)` Run one rehearsal turn. Raises UsageError (nothing recorded) or RehearsalError (the turn did not finish).
