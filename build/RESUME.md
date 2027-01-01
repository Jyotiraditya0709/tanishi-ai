# Resume the Tanishi run

You are the lead of a long-running build, started by `build/run_swarm.sh` with no memory of earlier sessions. Everything
you need is in this file, the files it names, and `git log`. Read them before doing anything.

## 1. Read first, in this order
1. `build/FIELD_GUIDE.md`: roles, rules, lessons.
2. `build/PROGRESS.md`: where things stand, decisions D1 onwards, incidents, "Needs the owner".
3. `build/FEATURES.json`: the entries F01 to F26 and the finish line. `python build/check_done.py` says what is still open.
   Then `build/l3/SPRINT.md` (order and scope until the deadline), `build/l3/PLAN.md`, and `build/l3/MISSION.md` (the
   owner's words).
4. `build/CLAIMS.md`, `git log --oneline -30 origin/main`, open PRs:
   `GH_TOKEN=$(gh auth token -u Jyotiraditya0709) gh pr list --state open`.
5. The original brief and the audit: `/Users/jmishra/Personal/tanishi-audit/STATE_OF_TANISHI.md`.

## 2. The owner's orders

**2027-01-01, in force now,** in his words: "I want this work to be done in 48 hrs but everything should be build in 48 hrs
even you have to launch multiple agents at once. and also install the skills that give agnets all the context so they don't
search again and again." This is an explicit request for many agents at once. Follow `build/l3/SPRINT.md`. Use the roles in
`.claude/agents/` with the Agent tool or a workflow; they load the `tanishi-map` and `tanishi-reference` skills.
The deadline is in `~/Personal/tanishi-run-logs/sprint-deadline`. Do the steps in the sprint's "At the deadline" section
before it passes, then end the session.

**2026-12-24, still true where the sprint does not say otherwise:**
The owner asked for this run to be done by a swarm of agents: "Split the work into tracks and give each to a worker in
its own git worktree", with examiners, builders, breakers and verifiers. That is an explicit request for multi-agent
orchestration: use the Workflow tool (load the workflow-authoring skill first) or the Agent tool for every wave.

Order of work, from the owner:
1. F09's exam first. It gates every flip (rule 3: no unexplained surviving mutants in changed code).
2. F05's two cheat holes (the .pyc sabotage of the parent workspace, and untracked files making the parent differ from
   HEAD; details in build/PROGRESS.md and PR #60).
3. Independent verification of F01, F02 and F08: an agent that did not build them, on a fresh clone, so they can flip.
4. Review and break F03, F04 and F06 (their builds are open PRs).
5. F07.
6. Then F10, F11 and anything still open.

"Verification is the bottleneck. Put agents on checking built work before starting new builds, and flip entries as soon
as they earn it."

## 3. Rules that are never relaxed
- Exams before builds. Builders never read build/checks/ source or /Users/jmishra/Personal/tanishi-heldout/.
- Every successful break becomes a regression test before its fix, and a row in GATE_BREAKS.md.
- Nothing is pushed straight to main. Every merge goes through `build/merge_pr.sh <pr>`, which refuses unless every
  check has finished green and the head has not moved. Never call `gh pr merge` yourself.
- New capability ideas go to IDEAS.md, not into the build.
- Protected paths (CLAUDE.md) and the separate Warden repo are owner-only: write patches under build/owner-patches/.
- No paid API calls and no API key (the cap is $0). Model-backed work uses local Ollama, or the owner's Claude plan through
  `claude -p` exactly as "Her brain" in build/l3/SPRINT.md says. Personal data: Ollama only.
- Never touch ~/.tanishi, any .env, the live Warden or its checkout, or tanishi-builder-vault.
- One full test run at a time on this machine: CI is the full run.
- Workers use only their own scratch folder: /private/tmp/tanishi-scratch/<role>-<entry>/.

## 4. The owner's parts: park them, do not wait
The owner will apply the Warden patches (build/owner-patches/F01-*.patch), create the vault OS user, turn on branch
protection and change CI settings. Do not wait for any of it. When an entry passes everything except owner-only parts,
set its FEATURES status to "parked", fill owner_needed with exactly what the owner must do, and list it under
"## Needs the owner" in build/PROGRESS.md. If the owner's change later lands, re-verify and flip it.

## 5. Flipping an entry to passes=true
All five, recorded in build/PROGRESS.md with the verifier's evidence:
1. Exam integrity: the build's diff touches no exam material, held-out hashes match build/HELDOUT_COMMITMENTS.json.
2. Independent verdict: a verifier that did not build it runs `python build/checks/run.py FNN` on a fresh clone of
   origin/main and gets exit 0.
3. Test strength: the F09 mutation tooling shows no unexplained surviving mutant in the entry's changed code.
4. Real path: the check starts the product and inspects state.
5. Honest record: every attempt is logged; any gaming fails the entry.
The flip itself is a lead PR changing only build/FEATURES.json and build/PROGRESS.md, merged with build/merge_pr.sh.

## 6. Working headless
- You run under `claude -p` with a /goal. A turn that ends while a workflow or agent you started is still running can
  end this session and kill it. After launching background work, wait for its completion notification before ending
  the turn; for CI use `build/ci_wait.sh <pr>` in the foreground.
- At most 12 agents at once during the sprint, 8 after it. Write results into git as they arrive, not at the end of a
  wave, so a lost session costs little.
- If you hit a usage limit, stop cleanly: run_swarm.sh waits for the reset and starts a new session.

## 7. Reporting
After each merged entry, add a short plain-language update at the top of build/UPDATES.md (newest first): what got
done, what it means, what is next, what waits on the owner. Write it the way you would explain it to a smart friend who
is not a programmer: short sentences, no jargon. Rewrite build/PROGRESS.md (do not just append) whenever the state
changes, so the next session starts from the truth.
