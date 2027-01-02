# F22 pilot refused: the default (F21) learner cannot import `tanishi` inside its sandbox

Found by the F22 examiner (r3), 2027-01-02, on main aa908e9. Not fixed: this is product code.

## What happened

`F22_LATER=pilot python build/checks/run.py F22` failed `pilot-real` with `run --phase pilot` exit 3. The product
printed to stdout, exactly:

    {"refused": "the learner module does not import or has no learn_step"}

Nothing was sent to the model and no records were written, so the held-out pilot is not used up.

Reproduced without a model: the check's own setup (private held-out copy, `Lab.env`, default learner) with a model
endpoint where nothing listens. The refusal comes before the endpoint probe, from `HostedLearner.check()` for
`tanishi.arena.notes_f21_compile`. The learner process's real error:

    PermissionError: [Errno 1] Operation not permitted: '/Users/jmishra/Personal/tanishi-ai/tanishi/__init__.py'

## Why

`tanishi/arena/notes_trial.py` `HostedLearner._run` builds its profile with
`backends.darwin_profile(str(home), self._reads(), False, tags)`: no `list_paths`. `_reads()` comes from
`runner._import_paths()`, which grants only the packages inside the repo root (`<checkout>/tanishi`) and not the
root itself. Python's path finder must list the root to find `tanishi` there. The listing is denied, so the
finder sees nothing and falls through to the `.venv`'s editable-install finder. That finder maps `tanishi` to
`/Users/jmishra/Personal/tanishi-ai/tanishi`, which is a different checkout and is not granted. The import fails, and
`check()` turns the failure into the refusal above.

The check runs from the checkout under test: a worktree, with `PYTHONPATH` holding that checkout, as
docs/contracts/F22.md ("The check starts it with ... `PYTHONPATH` = (its helper folder, `ROOT`, this checkout)")
says. The contract ("The learner", r2/D48) allows the learner to read "the interpreter, the checkout and the import
path". So the product is refusing something the contract allows: fault (c). The `now` worlds did not catch it
because their fake learners live in the helper folder and never import `tanishi`.

With the root made listable, the same check succeeds. I tested this by passing
`list_paths=tanishi.sandbox.core._listable_parents(tuple(reads))` to `darwin_profile` in a scratch copy of the call.
That is what `tanishi/sandbox/core.py` already does for the Arena (line 113, `self.list_paths`).

## What the product should accept

`run --phase pilot` without `--learner`, started from any checkout (a worktree included) whose `tanishi` is first on
`PYTHONPATH`, with the interpreter of a venv whose editable install points at another checkout. The default learner
must import this checkout's `tanishi`, and only that one. It must not come from the editable mapping, and the
learner must not be granted the other checkout. Suggested fix: give `HostedLearner._run`'s `darwin_profile` call the
listable parents of its read paths (names only, as the Arena's sandbox does). The forbidden tree, prereg, OUT and
TANISHI_HOME must stay out of those parents: `_listable_parents` skips homes and `/`, but the builder should check
that none of the forbidden paths is a direct child of a listed folder whose names would leak. Listing shows names only,
never contents. A product test should start the learner check from a second checkout or from a copy of the package.

The `now` sub-check **learner-imports-product** (r3, docs/contracts/F22.md) now tests this without a model. It
fails on main and passes with the suggested fix.

Not known yet: whether F21's learner then runs to the end inside the sandbox. Only its import was tested.
If the lead runs the pilot from `/Users/jmishra/Personal/tanishi-ai` itself (the editable target), the import may
succeed by that accident. That would not show the bug is fixed.
