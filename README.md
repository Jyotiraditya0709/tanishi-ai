<!-- f11:aside vision -->
![An abstract staircase rising toward an unknown frontier, the long-term goal](assets/tanishi-staircase.gif)
<!-- /f11:aside -->

# Tanishi, a personal AI in progress <!-- claim: F07 not-yet -->

Tanishi is a work in progress: a personal AI assistant meant to chat from the command line, use facts you save with `/remember`, and call tools. <!-- claim: F07 not-yet -->

It is also a research effort, still in progress, on whether such an assistant can learn from its own failures under a judge and tests it does not write. <!-- claim: F04, F05 not-yet -->

<!-- f11:aside meta -->
This page aims to say only what the project's checks show.
A feature counts as working only when its row in the status table below reads passing.
<!-- /f11:aside -->

## Where it stands

<!-- f11:aside meta -->
Each row below is one entry in [build/FEATURES.json](build/FEATURES.json), with its own check, `python build/checks/run.py FNN`.
A row reads passing only after an agent that did not build the entry runs its check on a fresh clone and it exits 0.
When an entry flips, this table changes in the same pull request.
Code for an entry can reach main before its check passes; until its row reads passing, treat that code as unchecked.
<!-- /f11:aside -->

<!-- f11:status -->
| Entry | Title | State |
| --- | --- | --- |
| F01 | Safety on by default | not yet passing |
| F02 | Honest failures feed needs | not yet passing |
| F03 | Exam first, builder blind | not yet passing |
| F04 | A real judge | not yet passing |
| F05 | The loop runner | not yet passing |
| F06 | Publisher | not yet passing |
| F07 | The assistant people would actually use | not yet passing |
| F08 | Privacy completes | not yet passing |
| F09 | Proof the tests are strong | not yet passing |
| F10 | Rehearsal | not yet passing |
| F11 | Truth in public | not yet passing |
| F12 | Missions survive anything | not yet passing |
| F13 | Limits, watchdogs and honest stops | not yet passing |
| F14 | One contract for every capability | not yet passing |
| F15 | Browser hands | not yet passing |
| F16 | Objectives become plans | not yet passing |
| F17 | PROOF: one mission, end to end, nobody helping | not yet passing |
| F18 | Mac hands | not yet passing |
| F19 | She finds her own work | not yet passing |
| F20 | Memory that knows what it knows | not yet passing |
| F21 | Experience becomes tested skill | not yet passing |
| F22 | PROOF: later unseen tasks go better | not yet passing |
| F23 | Evolution engine | not yet passing |
| F24 | Fast and cheap, measured | not yet passing |
| F25 | She improves how she improves | not yet passing |
| F26 | PROOF: Level 3, thirty days | not yet passing |
<!-- /f11:status -->

<!-- f11:aside limits -->
Parts of the planned architecture exist as code under `tanishi/` (core_state, substrate, arena, observability), but no check yet shows them working together.
An earlier version of this page reported numbers from one local autoresearch run; they are removed because no check reproduces them.
<!-- /f11:aside -->

## What is being built

- Safety on by default: the Warden guard is planned to be on unless you turn it off, with the spend cap applied before paid model calls, NaN cost estimates refused, and an emergency stop whose reply says only what it stopped. <!-- claim: F01 not-yet -->
- Honest tool failures: tools that ignore their own failures are being fixed, so that a real tool miss is recorded where the failure-clustering code reads it. <!-- claim: F02 not-yet -->
- Exam first, builder blind: a need-intake command, held-out tasks a builder session cannot read, and a CI check (read from the base branch) that refuses builder changes to tests, the gate, the checker or CI config are being built. <!-- claim: F03 not-yet -->
- A real judge: a model-backed Arena executor, with product code that accepts or rejects a real candidate on held-out tasks using at least five seeds and counting every attempt, is in progress. <!-- claim: F04 not-yet -->
- The loop runner: code that passes the existing loop exam (`tests/loop/test_runner.py` at commit a8ec60c) is not yet passing. <!-- claim: F05 not-yet -->
- Receipts: each verdict is planned to produce a receipt (candidate hash, exam hash, per-seed scores, verdict, attempt count) that one command can reproduce on a clean clone. <!-- claim: F06 not-yet -->
- The everyday assistant: chat that uses facts saved with `/remember`, a rule that a wrong answer is never saved as a skill, clean failures for `/crews`, voice import and the `/chat` error path, and smoke tests that start the real product are not yet demonstrated. <!-- claim: F07 not-yet -->
- Privacy and offline modes: web search and page fetching are planned to send no query or URL off the machine while either mode is on. <!-- claim: F08 not-yet -->

<!-- f11:aside vision -->
- Proof the tests are strong: a goal is mutation testing on the gate, sandbox and policy modules with no unexplained survivors, plus property tests for the security-relevant code.
- Rehearsal: we plan one full turn of the loop on a synthetic need, clearly labelled a rehearsal, with its receipts published and at least one rejected attempt shown.
<!-- /f11:aside -->

## The idea

<!-- f11:aside vision -->
The research question: can an assistant learn how to improve the process by which it learns, and find useful capabilities that nobody listed in advance?

A model saying it has improved would not be evidence, and neither would a higher score on one familiar test.
The loop we want is concrete: attempt a real task, diagnose the failure, state a testable hypothesis, build a candidate change, test it independently on practice and held-out cases, then keep or reject it, with the evidence kept either way.
A change would count only when it beats noise, passes regression checks and can be rolled back.

```mermaid
flowchart TD
    A[Real task] --> B[Attempt and observe]
    B --> C[Failure analysis]
    C --> D[Testable hypothesis]
    D --> E[Candidate skill, code or strategy]
    E --> F[Independent evaluation]
    F --> G{Improvement holds?}
    G -->|Yes| H[Keep, with provenance and rollback]
    G -->|No| I[Reject or revise, keep the evidence]
    H --> J[Persistent memory]
    I --> J
    J --> K[Next task]
    K --> B
    W[External policy process] -. gate .-> E
    W -. gate .-> H
```

The first milestone we are building toward is one complete loop: a real task exposes a limitation, a candidate fix is tested on held-out cases, and a later task benefits without a person doing the missing step.
If that works, the same loop could eventually support scientific work, better engineering tools, and research on improving the improvement process itself.
These are research directions, and each step would need its own evidence and authorization.
<!-- /f11:aside -->

## Design goals for control

<!-- f11:aside vision -->
1. Goal: human authority stays outside the system, which would never grant itself permissions or redefine its own approval process.
2. Goal: every consequential change records what changed, why, how it was tested and how to revert it.
3. Goal: the candidate is not its own examiner, so independent evaluation and held-out tests gate any promotion.
4. Goal: access expands only with evidence, and a good benchmark result would not by itself open the network, money, equipment or production systems.
5. Goal: revocation, quotas, shutdown and recovery keep working from outside the process being controlled.
6. Goal: a surprising capability jump, a missing audit record or a weakened safeguard blocks promotion until someone understands it.
<!-- /f11:aside -->

<!-- f11:aside limits -->
The Warden, the separate policy process meant to check actions, does not yet pass its entry, and parts of it wait on owner-only patches. <!-- claim: F01 not-yet -->
<!-- /f11:aside -->

## Install and run

<!-- f11:aside howto -->
You need git and Python 3.11 or newer.

```bash
git clone https://github.com/Jyotiraditya0709/tanishi-ai.git
cd tanishi-ai
python -m venv .venv
source .venv/bin/activate
pip install -e .
cp .env.example .env
python -m tanishi.cli
```

Put your provider settings in `.env`: an [Anthropic API key](https://console.anthropic.com/) for Claude models, or a running [Ollama](https://ollama.com/) server for local models.
To ask for local models only, set `TANISHI_OFFLINE=1` (see [the notes on that setting](README_OFFLINE.md)).

Run the tests with `DB_PATH` and `TANISHI_DB_PATH` unset, so that a test cannot write to a real memory database:

```bash
env -u DB_PATH -u TANISHI_DB_PATH python -m pytest -q
```

Never commit API keys.
Before you connect a tool that can reach email, money, a browser or a shell, check what it is allowed to do.
<!-- /f11:aside -->

<!-- f11:aside limits -->
The browser dashboards are disabled for now: the API server (`python -m tanishi.api.server`) requires a bearer token (`TANISHI_API_TOKEN`) on every route, and a browser cannot send one when it opens a page, so use the CLI.

Whether `TANISHI_OFFLINE=1` keeps web search and page fetching on the machine is not yet checked. <!-- claim: F08 not-yet -->
<!-- /f11:aside -->

## More pages

<!-- f11:aside reference -->
- [The local-model setting](README_OFFLINE.md)
- [How to contribute a skill](CONTRIBUTING_SKILLS.md)
- [The autoresearch loop](tanishi/autoresearch/README.md)
- [Proactive mode](tanishi/proactive/README.md)
- [The frontend app](frontend/README.md)
- [Entries and their checks](build/FEATURES.json)
- [Breaks found in the gates so far](GATE_BREAKS.md)
<!-- /f11:aside -->

## Related research

<!-- f11:aside reference -->
These papers inform individual mechanisms here; none of them shows that this project has the same capabilities.

- [Darwin Gödel Machine](https://arxiv.org/abs/2505.22954): empirically evaluated iterative self-modification for coding agents.
- [AlphaEvolve](https://deepmind.google/blog/alphaevolve-a-gemini-powered-coding-agent-for-designing-advanced-algorithms/): generate and evaluate algorithm candidates with automated scoring.
- [SEAL: Self-Adapting Language Models](https://arxiv.org/abs/2506.10943): model-generated self-edits for persistent adaptation.
- [Reflexion](https://arxiv.org/abs/2303.11366): feedback stored in memory to improve later attempts.
- [MAP-Elites](https://arxiv.org/abs/1504.04909): keep diverse high-performing candidates rather than one winner.
- [METR time horizons](https://metr.org/time-horizons/): measure the length and difficulty of tasks AI agents complete reliably.
<!-- /f11:aside -->

## Get involved

<!-- f11:aside meta -->
The most useful contribution makes the idea more testable.

- Build: help close the first complete task-to-skill loop.
- Break: look for evaluation leakage, unreliable gains, memory poisoning, weak isolation or rollback failures.
- Research: propose an experiment that could falsify a core assumption.
- Review: challenge the metrics, the architecture and the control boundaries.

Open an [issue](https://github.com/Jyotiraditya0709/tanishi-ai/issues), or follow [Jyotiraditya](https://github.com/Jyotiraditya0709).
<!-- /f11:aside -->
