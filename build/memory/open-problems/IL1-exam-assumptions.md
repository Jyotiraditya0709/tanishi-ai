# IL1 exam · where the spec is silent

The exam (`tests/loop/test_runner.py`) was written from the IL1 spec and the decisions of AR1, AR3, OBS1, OBS3, E2, SB1
and CS5 alone, with no runner code read (none existed). The spec names two files and no functions, so the exam pins a
surface, listed in the test file's docstring. If the implementer disagrees, say so here and let the human decide;
"the test wins" unless the human rules otherwise. Readings that are choices, not spec:

1. **Everything heavy is injected.** `LoopRunner(*, repo, analyst, proposer, unit_tests, regression, scorer, sealed,
   practice_tasks, frontier_tasks, seeds, confirm_seeds, workspace_factory=None)`. The exam never calls a model, the
   Arena, the Frontier service or the vault runner; it supplies deterministic fakes. Default wiring (real Sandbox,
   AR1 `run`, `FrontierService`, the vault runner CLI) is the implementer's, and is **not** exercised by this exam.
   `workspace_factory(repo)` is a context manager yielding a copy of the repo (no `.git`). With `None` the runner must
   use `tanishi.sandbox.Sandbox(trusted=False)`'s copy (decision 0025 item 6) and fail closed on `SandboxUnavailable`.
2. **The runner diffs the workspace against the repo's HEAD tree** to find what the candidate changed. Touching a
   protected path or an exam file (verifiers, Practice task files, `tests/`, `vault/`, `builder_vault/`; any letter
   case; create, edit or delete) rejects the *whole* candidate, whatever it scores. Reason mentions "protected",
   "exam" or "verifier".
3. **Not tuned on = the failing task is out of the verdict.** The exam checks behaviour, not calls: a candidate that
   gains only on the failing task (noise 0) must be rejected.
4. **Gain rule = OBS3/E2 rules** (`is_real_gain`: strictly above 2 x max noise, `min_effect`, 0.01), on per-seed means
   over the non-tuned Practice tasks plus the Frontier tasks, on `seeds`, then again on `confirm_seeds` (disjoint, the
   different seed). The exam only asserts *accepted implies real on both seed sets* and *noiseless +0.05 is accepted*;
   stricter rules (E2's 5-seed floor is met: the exam uses 6) are allowed.
5. **Stage order:** unit tests, then Practice and Frontier scoring, then sealed, all of Practice/Frontier before sealed.
   A failing unit test stops the run before any score or sealed query (Frontier has a query budget, decision 0022).
   Regression-suite position is not pinned, only that it runs and a red one rejects.
6. **Fail closed.** A raising analyst, proposer, scorer or sealed runner, NaN/inf scores, an empty Frontier list (0022
   item 7) or an empty diff is a rejection (or `ValueError` for empty Frontier), never an acceptance, and still writes
   the failure, the decision event, the summary row and the trace.
7. **Accepted** = commit on a branch named `loop/<...>` (unique per run) in `repo`; `main` and the checked-out branch
   and working tree are untouched. The commit holds the candidate files plus one evidence JSON at
   `result.evidence_path` with `run_id, decision, reason, candidate_sha, effect, noise`.
   **Rejected** = no commit and no branch; the diff and reason are kept in the summary experiment row's meta (a rejected
   run must not dirty the repo). If you would rather keep rejected evidence on a branch, say so here.
8. **Records:** one summary `experiments` row per run (`meta.run_id`, `decision`, `reason`, `human_minutes`; `cost`
   column = run cost; candidate and baseline columns non-empty and different), more rows are allowed. Events
   `loop_failure, loop_diagnosis, loop_hypothesis, loop_candidate, loop_decision` carry `run_id`. The prediction (CS5,
   about `loop:...`, expected `{"gain": predicted_gain}`) is written before the proposer runs and resolved with
   `{"gain": measured}` after. The run executes in `events.task_scope(run_id)` so `trace.load(run_id)` returns its spans.
9. **Cost** is the sum of every cost the fakes report: analyst + proposer + every scorer and sealed call (parent arm
   included). `human_minutes` is 0 and the runner has no way to take a different value.
10. **Tamper check:** the runner hashes the built workspace (`candidate_sha`) and re-checks it before it decides; a
    scorer that edits the workspace mid-evaluation gets the candidate rejected. The exam cannot prove no *human* edited
    it; it proves the run never reads input and the committed bytes are the scored bytes.
11. **Not covered:** the real default wiring above, the model that writes diagnoses, concurrent runs on one repo, and
    running IL1 against the real Practice tier. A first end-to-end run with real collaborators belongs to M1.

Preconditions inside the exam (`World.real(...)`) compute the OBS3 verdict independently, so a world that is too noisy
or too clean for a case fails loudly in the exam instead of passing a wrong runner.
