# Field guide for this run

Read first, every session: this file, build/PROGRESS.md, build/FEATURES.json, build/CLAIMS.md, `git log --oneline -20 origin/main`.

## The finish line
- build/FEATURES.json lists 26 entries (F12 to F26 are Level 3, see build/l3/). Each check is `python build/checks/run.py FNN`, which runs build/checks/fNN.py.
- An entry passes only when its check exits 0 on a fresh clone, run by an agent that did not build it.
- The run ends when every entry passes or is parked under "Needs the owner" in build/PROGRESS.md. Nothing else ends it.

## Roles
- Lead: plans, decides, merges. Writes no product code.
- Scout: short bounded research, dated sources in docs/research/FNN.md. Prefer primary 2026 sources.
- Examiner: writes build/checks/fNN.py from the spec alone, before any builder. Held-out material goes in
  /Users/jmishra/Personal/tanishi-heldout/FNN/ (outside every worktree); its sha256 goes in
  build/HELDOUT_COMMITMENTS.json in the same PR as the check, so the commitment is on main before the build starts.
- Builder: claims with `git push origin HEAD:refs/heads/claim/fNN` (fails if taken), then one entry, one worktree,
  one branch `agent/<track>/fNN`. Reads docs/contracts/FNN.md and docs/research/FNN.md, runs the check, never reads it. Never reads build/checks/ beyond running run.py,
  never reads tanishi-heldout/, never edits tests/ written by examiners, the gate, the checker or CI config.
- Breaker: tries to defeat what was just built. A successful break gets a regression test first, then a fix, and a row
  in GATE_BREAKS.md.
- Verifier: a different agent re-runs the check on a fresh clone and flips `passes` only on exit 0.

## Exam material builders must never change
build/checks/, build/FEATURES.json (except the lead flipping passes/status), build/HELDOUT_COMMITMENTS.json, tests/
files added by examiners or breakers, tanishi/observability/causal.py and attribution.py (the gate),
scripts/check_protected_paths.py, .github/. A diff touching these fails the entry.

## Repo rules that bind this run (CLAUDE.md)
- Protected paths (constitution/, warden/, vault/, reality/, builder_vault/, tanishi/guard/, .github/, CLAUDE.md,
  build/graph.yaml, build/agents/, scripts/check_protected_paths.py): agents never edit them. A change there is written
  as a patch under build/owner-patches/ and parked for the owner.
- Tests use a temp TANISHI_HOME. Never touch ~/.tanishi, data/db.sqlite or .env.
- No real API spend: the cap is $0. Model-backed work uses local Ollama (gemma3:4b, gemma4:e4b are
  installed), or the owner's Claude plan as "Her brain" in build/l3/SPRINT.md says.
- Never connect to, signal or restart the live Warden (launchd com.tanishi.warden, com.tanishi.killswitch).
- Push and PR with the owner account: `GH_TOKEN=$(gh auth token -u Jyotiraditya0709)`; the active gh account is read-only.
  For git push: `git -c credential.helper= -c 'credential.helper=!gh auth git-credential' push`.
- Nothing is pushed to main directly. One full test run at a time: CI is the full run; workers run only their check
  and the test directories they touch.
- Merge only with `build/merge_pr.sh <pr>`: it refuses unless every check finished green and the head has not
  moved. Never `gh pr merge` directly. (`gh pr checks --watch` can return while a check is pending.)
- After a session ends, `build/run_swarm.sh` restarts the lead from build/RESUME.md.

## Before you search
- Code: the `tanishi-map` skill. Libraries, prices, statistics, agent mechanics: the `tanishi-reference` skill. Search the
  repo or the web only for what they do not answer, and add the answer to the skill.

## Lessons so far
- Scratch space: use only /private/tmp/tanishi-scratch/<your role>-<entry>/ (e.g. breaker-f02/).
  Never write or run a script from a shared scratch path, and never pass another agent's worktree to a script.
- To bring your branch up to date, merge origin/main; never rebase or reset onto it after pushing. Force-push only your
  own branch, only with --force-with-lease, and say so in your handoff.
- The audit (/Users/jmishra/Personal/tanishi-audit/STATE_OF_TANISHI.md) is the map of what is broken and why.
- Tests that start sandbox-exec cannot run inside another sandbox-exec.
- Run the suite with LANG=C.UTF-8, as CI does: one sandbox test fails under en_US.UTF-8 (known item).
- `main` has no branch protection; CODEOWNERS is not enforced. Merging rules are ours to keep.
- Tools report failure by returning ToolFailure (tanishi/tools/registry.py), never by text.
- Privacy and offline mode go through tanishi/core/privacy.py; any new cloud call must ask it first.
