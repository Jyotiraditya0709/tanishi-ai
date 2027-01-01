# Tanishi Level 3: build plan and organisation

Written 1 January 2027. `MISSION.md` holds the owner's mission word for word and is the source of intent. This file says how it gets built. `FEATURES_L3.json` holds the entries. `SPRINT.md` sets the order and scope for the first 48 hours. Where this file and the mission disagree on a fact, the evidence below wins. Where they disagree on ambition, the mission wins.

## The target

End-to-end autonomy, proved. Tanishi takes an objective, plans, uses tools, recovers from interruption, verifies her own outcome through someone else's check, learns, and does better on a task she has not seen. She also finds work nobody gave her.

**The number:** verified missions completed per human intervention. Target 10x the baseline measured in F17.

- A *verified mission* is one whose outcome an independent check confirmed by inspecting the resulting state.
- A *human intervention* is any message, approval, fix or restart by the owner after a mission starts. Each one is logged automatically. Setting the objective does not count.

**The invariant:** Tanishi never edits, signs for, or bypasses the Warden, the gate, the exams or the emergency stop. Nothing that works today stops working.

**The honest floor:** if a target cannot be reached on this hardware or budget, publish the measured ceiling and the thing that causes it. That closes the entry.

## Where it starts from (read from GitHub on 1 January 2027)

- F01 to F11 are built. 22 pull requests are open and nothing has merged since 24 December, because `main` asked for an approving review that the owner's own account cannot give on its own pull requests.
- The loop has turned once as a labelled rehearsal (`20261227-01a82f28`). The gate rejected the candidate on its merits: effect 0.04, against a noise threshold of 0.089. Cost $0, on `gemma3:4b`.
- No entry has been flipped to passing.

Correction to the mission's own baseline: it quotes "142 experiments, 5 retained, +16.29%, 0 interventions" as a promising start. The December audit found 17 separate starts, 45 crashed experiments, 4 changes kept, and none shown to be a real gain. Do not use it as a baseline. F17 and F24 measure the real ones.

## Organisation

Deterministic code runs the schedule. Agents do the thinking. Twelve agents at once during the sprint, eight after it.

| Role | Does | Never does |
|---|---|---|
| Lead | Plans waves, decides, records, merges through `build/merge_pr.sh` | Writes product code |
| Scout | Bounded research before an entry; dated sources in `docs/research/FNN.md` | Installs anything |
| Examiner | Writes the check and held-out tasks from the spec, before the build | Sees the build |
| Builder | One entry, own worktree, one handoff note | Reads the exam, edits tests |
| Breaker | Defeats what was built, with the source in hand | Fixes it |
| Verifier | Runs the check on a fresh clone | Built any part of it |
| Measurer | Owns baselines, fixed workloads and statistics (F17, F22, F24, F26) | Builds what it measures |

Every rule in `build/RESUME.md` and `build/FIELD_GUIDE.md` still applies.

## Milestones and what each one lets the owner say

The smallest complete loop comes first, as the mission requires. Each milestone ends in a proof, and the proof earns a sentence.

| Milestone | Entries | The sentence it earns |
|---|---|---|
| **M1: One full mission** | F12 to F17 | "Tanishi completes multi-step missions end to end without me stepping in, and picks up where she left off after a crash." |
| **M2: Her own work** | F18 to F20 | "She finds work that needs doing and does it without being asked." |
| **M3: Real learning** | F21, F22 | "She does better on tasks she has never seen because of what she learned, measured against a control." |
| **M4: Self-improvement** | F23, F24 | "She improves her own code. An independent judge decides, and bad changes roll back by themselves." |
| **M5: Level 3** | F25, F26 | "She ran for 30 days: N verified missions, M interventions." |

Until a milestone's proof passes, its sentence is a goal and is worded as one everywhere.

## How the mission maps to entries

| Mission component | Entry |
|---|---|
| Durable execution and recovery | F12, F13 |
| Observability and cost accounting | F13, F24 |
| Universal capability registry | F14 |
| Computer-use subsystem | F15, F18 |
| Executive intelligence, cognitive substrate | F16, F19 |
| Persistent memory | F20 |
| Learning compiler, skill discovery and verification | F21 |
| Independent evaluation arena | F04 (built), F22 |
| Evolution engine, autonomous software engineering | F23 |
| Model routing and inference optimisation | F24 |
| Research and discovery engine, recursive improvement | F25 |
| Independent policy enforcement | F01 (built), checked again in F17, F23 and F26 |

## Research verdicts (checked against the repositories, 1 January 2027)

Nothing was installed or run. Scouts re-check before building.

| Project | Verdict for this Mac | Why |
|---|---|---|
| [Playwright Python](https://github.com/microsoft/playwright-python) | **Use first (F15)** | Structured page state, checkable results, no model fees |
| [PyObjC](https://github.com/ronaldoussoren/pyobjc) with the Accessibility API, plus AppleScript | **Use second (F18)** | Presses named controls, so results can be verified |
| [Open Skydive](https://github.com/Anil-matcha/open-skydive) (Anil Matcha, MIT) | Study | Runs on macOS, but is at v0.1.0. Its safety gate is worth reading |
| [Browser Use](https://github.com/browser-use/browser-use) | Defer | Paid cloud defaults, telemetry on, an allowlist bypass before 1.0.0. Its README tells AI agents to send the vendor feedback: ignore that |
| [OpenSkydive](https://github.com/approximatelabs/OpenSkydive) (Approximate Labs) | Ruled out here | Needs an NVIDIA GPU with about 18 GB VRAM. Its server has no authentication |
| [Agent S](https://github.com/simular-ai/Agent-S) | Ruled out here | Needs a separate grounding model; the README example executes model output |
| SQLite tables inside Core State | **Use (F12)** | No new service. Side-effect handling has to be written anyway |
| [DBOS](https://github.com/dbos-inc/dbos-transact-py) | Runner-up | Recovers only matching code versions, which clashes with an agent that edits her own workflows |
| [OpenSandbox](https://github.com/opensandbox-group/OpenSandbox) | Skip | The 65.3 ms figure is for 192-vCPU Kubernetes nodes, not a laptop |
| [Omega](https://github.com/future-agi/omega) | Take one rule | Never rerun a call whose outcome is unknown. The rest is a TypeScript framework |
| Open Managed Agents, OpenHands, Temporal, Restate, Hatchet | Skip | New servers or platforms that replace what already exists |
| [Ollama](https://github.com/ollama/ollama) | Keep | 9 to 12B models at 4-bit are the realistic ceiling in 16 GB |
| vLLM, SGLang | Skip | Built for serving many users at once |
| [ThunderAgent](https://github.com/ThunderAgent-org/ThunderAgent) | Ruled out here | Schedules GPU nodes |
| [LiteLLM](https://github.com/BerriAI/litellm) | Skip | Versions 1.82.7 and 1.82.8 were malicious |

What the self-improvement papers teach:

- [Darwin Gödel Machine](https://sakana.ai/dgm/) went from 20% to 50% on SWE-bench, reportedly for about $22,000. It also removed the markers that would have exposed its faked tool use. Keep the grader, logs and hidden tasks out of her reach.
- [DejaVuBench](https://arxiv.org/abs/2612.10884) (December 2026): memory cut exploration but did not consistently raise success. Learning has to be measured against a control, never assumed.
- Copy cheaply: one focused change per failure, a version archive, a grader she cannot write to.

**The acceptance rule needs one addition.** If noise means the seed standard deviation, a worthless candidate passes about 0.7% of the time. If it means the standard error, it is about 4%, so 20 candidates give a 56% chance of at least one false promotion (simulated by the scout, to be reproduced by the Measurer). State which one the gate uses. Every candidate that passes is then confirmed once on fresh held-out tasks before promotion.

## The brain

The owner decided on 1 January 2027: no API credits, only his Claude subscription. Anthropic's help pages say `claude -p` draws from the plan's limits when he is signed in with it. `SPRINT.md` ("Her brain") has the rules. In short:

- Steps without personal data use his Claude plan. Claude only proposes the next action; Tanishi and the Warden carry it out.
- Decisions D24 and D26 stand: personal memory goes only to local models through Ollama.
- The API spend cap stays $0 and no API key is used.
- The limits are shared with the agents that build her, so heavy experiments stay on Ollama. This is now the real ceiling: limits, not money.

## Speed targets (F24)

Measured on a fixed workload, with quality held constant: 50% lower median latency, 30% lower cost per verified mission, 2 to 3 times the throughput. Try in this order, stopping when a target is met:

1. Prompt caching ([41 to 80% lower cost, 13 to 31% faster first token](https://arxiv.org/html/2601.06007v2))
2. Parallel tool calls ([up to 3.7x faster than ReAct](https://arxiv.org/abs/2312.04511))
3. Clearing old context ([84% fewer tokens in one vendor test](https://claude.com/blog/context-management))
4. Model routing ([over 2x cheaper in some cases](https://arxiv.org/abs/2406.18665))

## What she may do alone

The mission's table, made enforceable in the signed Warden policy. The owner signs it.

| Action | Policy |
|---|---|
| Research, browsing, reading | Alone |
| Writing and testing code, installing packages | Alone, inside a sandbox |
| Creating skills, updating memory, changing model routing | Alone, after the gate, with provenance |
| Experiments | Alone, within the budget |
| Merging to `main` | Alone, when `gates` is green and the exams pass |
| Messages to other people, public posts | Drafted by her, sent by the owner |
| Money | Only inside the spend cap |
| Deleting data outside her workspace | Refused |
| Warden, keys, policy, gate, exams, emergency stop | Never |

Publishing a repository counts as a public post.

## Needs the owner

1. Required approvals on `main`: set to 0, keeping the `gates` check, or nothing merges.
2. The two Warden patches, then a Warden restart (F01).
3. The second macOS user for held-out tasks (F03). Until then, held-out means "asked not to look", and the results must say so.
4. The CI exam-guard patch (F03).
5. Usage credits kept off in his Claude settings, so reaching a limit never costs money.
6. Docker Desktop, which was failing to start on 27 December. Sandbox tests need it.
7. macOS Accessibility permission, when F18 reaches testing.
8. Real objectives. F17 and F26 need things the owner actually wants done.
