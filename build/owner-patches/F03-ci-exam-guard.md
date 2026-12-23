# F03 owner patch: the protected-path and exam check runs from the base branch

Patch: `build/owner-patches/F03-ci-exam-guard.patch` (one `git format-patch` commit) against `tanishi-ai` main at
`5580055`. It touches only owner paths: `scripts/check_protected_paths.py`, `.github/workflows/ci.yml`, and a new
`.github/workflows/exam-guard.yml`.

## What it does

- `scripts/check_protected_paths.py`
  - Roles by branch name: owner (outside `agent/`, never refused here), examiner (`agent/exam/*`), lead
    (`agent/lead/*`), builder (every other `agent/*`).
  - Every `agent/*` branch: no add, edit, move or delete under a protected path.
  - Builders also may not: edit, delete, rename or change the mode of a file under `tests/` that exists on the
    base (a new test file is allowed, D2); add a symlink under `tests/`; add or change any `conftest.py`, `pytest.ini`,
    `tox.ini`, `setup.cfg`; touch `build/checks/` (new files too), `build/HELDOUT_COMMITMENTS.json`,
    `build/FEATURES.json`, `tanishi/observability/causal.py`, `tanishi/observability/attribution.py` or `.github/`.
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

## Why

F03 contract part 2 (decision D4). Today the checker, and the list it reads, come from the PR's own merge tree: a
PR that replaces the checker with `exit 0`, empties the list in `build/graph.yaml`, or deletes the step passes
(audit `findings/verifier.md` V-2 / T5). And nothing stops a builder from editing tests, the gate, the checks or the
commitments.

## Evidence

Apply-tested on a fresh clone of main at `5580055` (`git am` applies cleanly), and on a clone of
`agent/intake/f03` with the patch applied, where `python build/checks/run.py F03` prints `F03: 48 passed, 1 failed`.
Every d and e sub-check passes, the controls dc1 to dc4 pass, and the only failure is b10 (the second OS user, see
`F03-heldout-second-user.md`). Without the patch the same branch gives 32 passed, 17 failed (d1 to d10, e1 to e5,
e7, b10). `tests/build_kit` passes with the patched script (10 passed). The patched checker passes the F03 branch
itself: `agent/intake/f03 (builder): no protected path or exam material touched`.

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
- `pyproject.toml` is not refused, because builders add dependencies there. Its `[tool.pytest.ini_options]`
  (`addopts`, `testpaths`) can still change how the suite runs. If you want that closed too, add `pyproject.toml` to
  `SUITE_CONFIG` and let the lead make dependency changes.
- Until the patch merges, `agent/*` PRs still run the old check, which can be switched off from inside the PR.
