"""The rehearsal (F10): one full turn of the loop on a synthetic need, labelled a rehearsal everywhere.

    python -m tanishi.rehearsal run --repo REPO --need NEED.json --heldout DIR --baseline BASE.json
           [--control CTRL.json ...] [--seeds 11,12,13,14,15] [--max-candidates N] [--model gemma3:4b]

One turn runs every stage, in order, and leaves a `rehearsal_stage` event after each:

1. need: the synthetic need is recorded through F03's intake (`need_recorded`, payload `kind: rehearsal`).
2. exam: the held-out commitment, the F06 exam manifest `build/exams/rehearsal-<turn_id>.json` and the baseline
   config `rehearsal/<turn_id>/config.json` are committed to `main` of REPO and pushed, then F03's build gate opens
   (`need_build_started`) before anything is built or judged.
3. build: on the branch `rehearsal/<turn_id>`, the build stage's own candidates (it sees the need and the baseline,
   never the held-out tasks), then each seeded control, one commit each, each changing only the config file.
4. judge: every candidate through F04's judge (`python -m tanishi.arena.judge`'s `judge`, one `verify_gain` call
   each), against the baseline, on the held-out tasks and the turn's seeds; one held-out query charged per attempt.
5. receipt: one F06 receipt per attempt under `rehearsal/<turn_id>/receipts/`, numbered and hash-linked, built from
   the judge's own per-seed scores (nothing is asked twice).
6. publish: the held-out folder, the transcript of every judge request, the turn record and `rehearsal/README.md`
   are committed on the branch, and the branch is pushed.

A turn where every candidate is rejected is a complete turn. Nothing is refused or dropped: an attempt the judge
refuses, or that ends without a verdict, fails the turn (exit 1) instead of being left out.
"""
from tanishi.rehearsal.turn import DEFAULT_SEEDS, RehearsalError, TurnResult, run_turn

__all__ = ["DEFAULT_SEEDS", "RehearsalError", "TurnResult", "run_turn"]
