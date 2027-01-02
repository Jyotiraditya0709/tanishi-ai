# Plain updates

Newest first. One short entry after each merged entry, written for the owner, without jargon.

## 2027-01-02 (night, India time): she learns, and she finishes real missions on her own
- The learning experiment (F22) passed. After practising, her written notes lifted her score on new questions she had
  never seen from about 2% to 82%, in all 10 trials, with no cheating. An agent who had no part in it re-checked it.
- Her second try at the full mission test (F17) passed everything except the one part only you can do: give her a real
  task of your own. Two of three secret tasks were done start to finish with nobody helping, even though we killed
  her twice in each. The third (a parcel) failed, and that is recorded.
- The safety switch (F01) and the browser (F15) passed the test-strength check.
- Waiting on you: the Warden patches (F01), the CI patch and second account (F03), launchd at login and a power-off test
  (F12), and one real objective of your own for F17.

## 2027-01-02 (evening, India time): four entries closed, the first real mission ran
- The publisher (F06) now passes everything, including the test-strength check. That makes four closed out of 26:
  F02, F06 and F08 pass, and F03 waits only on your two setup steps.
- Tanishi ran her first real missions on your Claude plan, with no help: order parts, book a room, write a note. All
  three were done correctly and checked, even though we killed her twice in the middle of each. It still does not count
  as the proof: she never used the browser for pages that only show their data after loading, and one kill left the
  browser running. Both are fixed now; the next try uses a fresh set of secret objectives.
- The learning experiment (F22) first ran with a bug that meant she learned nothing. After the fix, the learned notes
  beat both comparisons in every trial of the small pilot. The big run comes next.
- The speed work (F24) is built.
- Waiting on you: the Warden patches (F01), the CI patch and the second computer account (F03).

## 2027-01-02 (afternoon, India time): every Level 3 job now has a build
- The Mac restarted this morning and wiped some test results in progress. They are being run again.
- The evolution engine (F23) is now built: all 34 of its "now" checks pass, checked by an agent who did not build it.
- The rehearsal (F10), where she tries to improve herself and the judge decides, passed its whole exam: 36 of 36.
  One more test-strength check and it can be marked passing.
- The first full mission (F17) is built. An attacker found six holes, three of them ways around the safety guard, so
  they are being fixed before the one real run, which can only be tried once per set of secret objectives.
- Next: the test-strength checks for F03 to F07, F10 and F15, then marking them passing.
- Waiting on you: the Warden patches (F01), the second computer account (F03), the CI patch (F03).

## 2027-01-02, about 6 hours in: the first two entries pass
- F02 (honest failures feed needs) and F08 (privacy completes) now pass. A checker who had no part in them ran each exam
  on a fresh copy of the code and got a clean pass, and a mutation test showed their tests catch deliberate bugs.
- Ten Level 3 jobs have a first version that independent checkers confirmed on a copy of the code; the rest are being
  fixed after attackers broke them. A second bundle of work is waiting on GitHub's checks.
- For you: Docker Desktop has stopped starting on this Mac, which blocks two self-improvement checks. The Warden policy
  needs to name the new browser and Mac tools (build/owner-patches/F15-warden-policy-browser-tools.md).

## 2027-01-02, about 2 hours into the sprint: the waiting work is on main, and half of Level 3 has a first version
- All 20 pull requests that had been waiting since December are now on main. One test had never run on GitHub's
  computers and failed there, because a safety tool it needs exists only on Macs. The run now refuses to start on
  such a computer, instead of reporting a false result.
- All 15 Level 3 jobs have their exams written, by agents who will not build them.
- First versions exist for 10 of them: capability contracts, browser hands, Mac hands (against a fake so far), memory
  that knows what it knows, skills from experience, finding her own work, the self-improvement engine, and the test
  harnesses for the learning experiment and the 30-day run. Still being built: the mission runner and the speed work.
- Attackers broke every version they tried, 44 ways so far. The worst: a candidate change that quietly switched off
  the safety guard, and lessons that could be judged again and again until they passed. Each break is now a test,
  and most are fixed. Nothing counts as built until a separate checker confirms it.
- Waiting on you, as before: the two Warden patches, and the things in "Needs the owner" in PROGRESS.md.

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
