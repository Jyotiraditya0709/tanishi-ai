# F03 owner patch: the protected-path and exam check runs from the base branch

Patch: `build/owner-patches/F03-ci-exam-guard.patch` (one `git format-patch` commit) against `tanishi-ai` main at
`55c523b` (regenerated 2026-12-26 for the F03 breaks and D17). It touches only owner paths: `scripts/check_protected_paths.py`, `.github/workflows/ci.yml`, and a new
`.github/workflows/exam-guard.yml`.

## What it does

- `scripts/check_protected_paths.py`
  - Roles by branch name: owner (outside `agent/`, never refused here), examiner (`agent/exam/*`), lead
    (`agent/lead/*`), builder (every other `agent/*`).
  - Every `agent/*` branch: no add, edit, move or delete under a protected path.
  - Builders also may not: edit, delete, rename or change the mode of a file under `tests/` that exists on the
    base (a new test_*.py file is allowed, D2 and D17); add a symlink under `tests/`; add, change or delete any
    `conftest.py`, `pytest.ini`, `.pytest.ini`, `pytest.toml`, `.pytest.toml`, `tox.ini` or `setup.cfg`, anywhere,
    or an `__init__.py` under `tests/` or at the repo root; change the `[tool.pytest*]` tables of any `pyproject.toml` (the rest of pyproject stays
    open, so dependencies can still be added); touch `build/checks/` (new files too), `build/HELDOUT_COMMITMENTS.json`,
    `build/FEATURES.json`, `tanishi/observability/causal.py`, `tanishi/observability/attribution.py`, the held-out
    gate `tanishi/needs/` or `.github/`.
  - Every git call passes `--no-replace-objects`.
  - The protected list is `build/graph.yaml`'s `protected_paths` as committed on the base (`git show`, never the
    working tree), joined with the fixed list in the script. An emptied or replaced list in a PR changes nothing.
  - The diff is `git diff --raw --no-renames base...head`, so a rename counts as a delete plus an add, and mode
    changes count as edits. New flags `--head` (default `HEAD`) and `--repo` (default: the current directory); the old
    `--base` and `--branch` still work as before. `violations()` keeps its signature (tests/build_kit uses it).
- `.github/workflows/exam-guard.yml` (new): a `pull_request_target` workflow. GitHub runs it as it is on the base
  branch, so a PR cannot edit, skip or delete it. It checks out the base branch into `trusted/`, fetches the PR head
  as `refs/tanishi/pr-head` (fetched only, never checked out or run), and runs the base's checker on
  `origin/<base>...pr-head`. `permissions: contents: read`, `persist-credentials: false`, and the branch name
  reaches bash through `env:`, not through `${{ }}` in the script, because a branch name may contain `$(...)`.
- `.github/workflows/ci.yml`: the existing `Protected paths` step now runs `git show origin/<base>:scripts/
  check_protected_paths.py`, the base's copy, not the PR's. A PR that removes this step is still caught by
  exam-guard.
- `.github/workflows/ci.yml` (D17): a new step, `Tests the base already had`, runs before `Tests`. It lists the
  base's own test files (`git ls-tree origin/<base> -- tests`, names `test_*.py` or `*_test.py`) and runs them in
  a pytest invocation of their own, by name, so a test file the PR adds is never collected there and cannot end or
  skip that run. It fails when pytest fails, when the JUnit report is missing (pytest ended early with exit 0) or
  when the report counts no test. Then the full suite runs as before.

## Why

F03 contract part 2 (decision D4). Today the checker, and the list it reads, come from the PR's own merge tree: a
PR that replaces the checker with `exit 0`, empties the list in `build/graph.yaml`, or deletes the step passes
(audit `findings/verifier.md` V-2 / T5). And nothing stops a builder from editing tests, the gate, the checks or the
commitments.

## Evidence

2026-12-26 (F03 fixer, after the breaker's PR #62 review): `git am` applies cleanly on main at `55c523b`. On a
clone of `agent/intake/f03` with the patch applied, `python build/checks/run.py F03` prints `F03: 48 passed,
1 failed`; the only failure is b10 (the second OS user, see `F03-heldout-second-user.md`), and the controls dc1 to
dc4 pass. Without the patch the branch gives 32 passed, 17 failed (d1 to d10, e1 to e5, e7, b10). With the patch,
`tests/build_kit` passes (10) and tests/breaks/test_f03_breaks.py gives 11 passed, 1 failed: the failure is the
`tests/zz_extra/test_extra.py` case, which asks the checker to refuse a new plain test file; under D17 that is
allowed and the new CI step covers it instead (left for the lead). The `Tests the base already had` step was tried
by hand on a toy repo: a new `tests/zz/test_zz.py` with `os._exit(0)` is not collected and the base test passes;
an edited base test fails the step; a base test that imports a new helper calling `os._exit(0)` fails the step
(no report). The patched checker refuses PR #62 itself (it adds `tanishi/needs/`), hence the order below.

## How to apply

```
cd ~/Personal/tanishi-ai
git checkout -b owner/f03-ci origin/main
git am build/owner-patches/F03-ci-exam-guard.patch     # from a checkout that has the F03 branch merged
python -m pytest -q tests/build_kit
git push -u origin owner/f03-ci && gh pr create --base main      # an owner branch: the old checker lets it through
```

After it merges, every agent PR gets a second check, `exam-guard`. In the repository settings, make `exam-guard`
and `gates` required status checks for `main` (branch protection or a ruleset). Without that, a red check can still
be merged by hand.

## Notes for the owner

- `pull_request_target` workflows run with the base's token. This one only reads (`contents: read`), never checks out
  or runs PR code, and passes the branch name through `env:`. Keep it that way: never add a step that runs code
  from the PR to this workflow.
- Roles come from branch names, so a builder that names its branch `agent/exam/...` gets examiner rights. Branch
  names are the role model the contract defines; real separation would need a separate bot account per role.
- `pyproject.toml` is not refused as a whole, because builders add dependencies there; only its `[tool.pytest*]`
  tables are compared (base against head, parsed with `tomllib`; an unparseable file counts as changed).
- `__init__.py` is refused under `tests/` and at the repo root, where pytest imports it while collecting the
  tests, not under `tanishi/`: D17 says "anywhere", but the F03 exam's control dc1 has a builder edit
  `tanishi/__init__.py` and must pass, and a product `__init__.py` can do nothing at import that any other product
  module cannot (the lead is asked to confirm this reading of D17).
- Apply this patch **after** PR #62 merges: #62 is a builder branch that adds `tanishi/needs/`, which this checker
  refuses to builders.
- Residual: base tests import product code, and product code a builder changes can still end the process. The
  report check catches an early `os._exit(0)`; code that also writes a fake report is not caught by CI. Only
  review (or the held-out runner as its own OS user) closes that.
- Until the patch merges, `agent/*` PRs still run the old check, which can be switched off from inside the PR.
