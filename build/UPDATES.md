# Plain updates

Newest first. One short entry after each merged entry, written for the owner, without jargon.

## 2027-01-01: the 48-hour sprint is ready to start
- Level 3 is now 15 jobs, F12 to F26. The plan is to build all of them in 48 hours. None is built yet.
- 20 of your 22 waiting pull requests are combined into one, so one green check and one merge can land them.
- Agents now get a map of the code and checked notes on the tools they need, so they do not search for the same things again.
- Some proofs take longer than the building. Running for 30 days takes 30 days.

## 2026-12-27: a privacy slip, fixed, and most builds now pass their exams
- Your shell tells programs where your real Tanishi memory lives. Some agents' tests followed that pointer and wrote test
  notes into your real memory. One overwrote where you live. A fix is ready (#78); please approve it first, and check that
  memory file (PROGRESS.md says exactly what to look at).
- The judge (F04), the publisher (F06) and the loop runner fix (F05) now pass their tougher exams, checked by agents who did
  not build them. The exam-first gate (F03) passes everything except the second computer account only you can create. The
  assistant (F07) passes its tougher exam too.
- Two finished pieces (F02, F08) now have tests strong enough to catch planted bugs.
- Waiting on you: approvals (there is a list, in order), the memory check, the Warden patches, the vault user.

## 2026-12-26: work is waiting on your approval
- You turned on branch protection, so every change now needs your approval before it lands. The run will not get around
  that. It prepares each change, checks it, and leaves the evidence on the pull request for you.
- Checked again by an agent that did not build them: honest tool failures (F02) and private web search (F08) pass their
  exams, and the safety switch (F01) passes except the two Warden patches only you can apply. They are not marked done
  yet, because the new test-strength tool (F09) found a few spots where their tests would not catch a bug.
- Attackers found real holes in the exam-first gate (F03), the judge (F04) and the publisher (F06). Fixes are being built.
- Waiting on you: approving pull requests (#58 is ready now), the two Warden patches, the vault user.

## 2026-12-24: the run can now restart itself
- When a session ends, `build/run_swarm.sh` starts a new one that picks up from `build/RESUME.md`. It waits out usage
  limits and stops by itself if three sessions in a row make no progress, leaving the reason in build/RUN_STOPPED.md.
- Built and merged so far: the safety switch (F01), honest tool failures (F02), the loop runner (F05) and private web
  search (F08). None is marked passing yet: each still needs a fresh check by someone who did not build it, and F09's
  test-strength check.
- Next: F09's exam, then F05's two cheat holes, then the independent checks of F01, F02 and F08.
- Waiting on you: the two Warden patches, the vault user, branch protection. The run keeps going without them and parks
  those parts.
