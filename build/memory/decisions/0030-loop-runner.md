# 0030 · The loop runner (IL1, finish-line entry F05)

Date: 2026-12-24. Decided by: the F05 builder, matching the IL1 exam (tests/loop/test_runner.py at a8ec60c) and its
assumptions note (open-problems/IL1-exam-assumptions.md at the same commit). Code: `tanishi/loop/`.

1. **CS5 gets value predictions, not a looser `predict()`.** The exam needs a prediction row whose `expected` is
   exactly `{"gain": predicted_gain}`, and `predict()` requires a bool `success`. `predictions.predict_value()` and
   `resolve_value()` write and resolve rows of finite numbers with no `success` field. Their `score` column stays
   NULL (there is no Brier score of a gain), which keeps them out of `calibration()` and `tool_forecast()`;
   `resolve_value()` returns actual minus expected per field. `resolve()` now refuses a value prediction and
   `resolve_value()` a success prediction, so neither is mis-scored. `predict()`/`resolve()` are otherwise unchanged
   (the read-score-update transaction moved into a shared `_resolve`), and every CS5 test passes.
2. **A prediction is always resolved.** When the run stops before anything is scored (protected path, red unit tests,
   a crash), the actual is `{"gain": 0.0}`: nothing landed, so nothing was gained. A scored run resolves with the
   measured effect on the verdict seeds, plus `confirm_gain`.
3. **The diff is workspace-before vs workspace-after**, and the fresh copy must equal HEAD's bytes for every tracked
   path it holds, and the repo must have no uncommitted tracked changes. That makes it a diff against HEAD while
   letting the sandbox leave out `vault/`, `*.db` and the like.
4. **Protected = CLAUDE.md's list + the parent's own `build/graph.yaml` `protected_paths` (read from git, never from
   the workspace) + the exams and the judge** (`tests/`, Arena verifiers, Practice tasks, `tanishi/arena/sealed.py`,
   the gate `attribution.py`/`causal.py`, `build/checks/`, `build/HELDOUT_COMMITMENTS.json`, `tanishi/loop/`) **+
   `.gitattributes`/`.gitmodules`, any `.git` component and any symlink.** Matched on the NFKC case-folded path;
   create, edit, delete and mode change all count. A protected candidate is never tested or scored.
5. **Caches are not part of a candidate.** `__pycache__`, `.pytest_cache`, `.hypothesis`, `.mypy_cache`, `.ruff_cache`
   are deleted before every read of a workspace, so a planted `.pyc` cannot be scored in place of its source.
6. **Stage order:** unit tests, regression suite, then both arms on every Practice and Frontier task for every seed
   and confirmation seed (interleaved with `experiments.interleave`, each score a ledger row), then sealed for both
   arms on the same seeds. The parent arm runs in its own fresh workspace, which must equal the candidate's
   starting copy.
7. **The gate reads the ledger.** Verdict rows hold only the tasks the candidate was not tuned on; the tuned task and
   the sealed scores go under `#tuned` / `#sealed` labels. `experiments.seed_scores` pairs them, `is_real_gain` judges
   `seeds` and then `confirm_seeds`; both must be real. The sealed check rejects on a *real* drop
   (`is_real_gain(candidate, parent)`), so noise on the vault alone does not sink a real gain.
8. **Seeds:** at least 5 per set (E2's floor, D5), plain ints, no repeats, the two sets disjoint.
9. **Landing is plumbing only:** blobs from the bytes that were hashed, a private index file, `commit-tree` on HEAD,
   `update-ref` with an all-zero old value (create only). Evidence goes to `build/loop/<run_id>.json` in the commit.
   Rejected candidates never reach git; their change (paths, ops, clipped text) is kept in the summary row's meta.
10. **Only `True` passes** `unit_tests` / `regression`; a truthy 1 is a failure (fail closed).

## Amendments after the F05 breaks (tests/breaks/test_f05_breaks.py), 2026-12-24

11. **Item 7 is amended: the gate judges the scores it was handed, and checks the ledger.** Candidate code runs while
    it is scored, in the runner's environment, and the ledger is a sqlite file at `TANISHI_CORE_STATE_DB` it can
    write. The runner keeps every score the collaborators returned (and every ledger row id it wrote) in memory,
    computes the per-seed means from those, and before deciding requires the ledger rows for the run (by run id or
    by any of its six labels) to be exactly the rows it wrote with exactly those scores. Any row added, removed or
    rewritten is a tamper rejection.
12. **Each arm is hashed after every call on it.** After each scorer and sealed call the workspace of the arm just
    scored must hash as built, so every score is a score of that arm's own bytes; the end-of-run tamper check stays.
    Residual: a background process the candidate leaves running could change the parent and restore it inside one
    parent call. Closing that needs the arms confined from each other (the Sandbox, or one workspace per arm that
    the other cannot write), not more hashing.
13. **The test harness outside `tests/` is exam material.** `conftest.py`, `sitecustomize.py`, `usercustomize.py`,
    `pytest.py`, `py.py`, `pluggy.py` and `*.pth` at any depth, any path through a `_pytest/`, `pytest/` or `pluggy/`
    directory, and the root `pytest.ini`, `.pytest.ini`, `tox.ini`, `setup.cfg` and `pyproject.toml`. Each of them
    can change what the regression suite reports without touching `tests/`. `pyproject.toml` goes with them because
    its `addopts` can load a plugin from the candidate's own code; a dependency change is the owner's call anyway.
14. **The rest of the judge is protected:** `tanishi/observability/experiments.py` (it pairs ledger rows) and
    `tanishi/sandbox/` (the default `workspace_factory`).
15. **Every attempt is counted.** SystemExit raised under `run()` (a collaborator running the candidate's `main()`
    in-process) is a rejection with full records. KeyboardInterrupt and any other BaseException is recorded the same
    way (decision event, summary row, resolved prediction) and then re-raised.
