"""One judge attempt for a rehearsal turn, in its own process: `python -m tanishi.rehearsal.judge_step`.

    --need ID --baseline BASE.json --candidate CAND.json --tasks DIR --seeds 11,12,... --out RESULT.json

It calls F04's `tanishi.arena.judge.judge` once (so `verify_gain` is called once, in a process that kept the
caller's environment, with the held-out folder added to PYTHONPATH), and writes the recorded decision together with
every Arena run the gate asked for: per (arm, seed), each task's score and the reply the verifier graded. Those are
the transcript; nothing is asked of the model again. Exit 0 when a decision was recorded (accepted, rejected or
refused), 1 otherwise.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from typing import Any

sys.dont_write_bytecode = True  # the held-out folder is on sys.path: never leave a cache in it

from tanishi.arena import judge as judge_mod
from tanishi.arena import runner


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m tanishi.rehearsal.judge_step")
    for name in ("--need", "--baseline", "--candidate", "--tasks", "--seeds", "--out"):
        p.add_argument(name, required=True)
    args = p.parse_args(argv)
    runs: list[dict[str, Any]] = []

    def on_run(role: str, seed: int, result: runner.RunResult) -> None:
        runs.append({"role": role, "seed": seed, "run_id": result.run_id, "score": result.score,
                     "results": [{"task_id": r.task_id, "seed": r.seed, "score": r.score, "output": r.output,
                                  "error": r.error, "failure_kind": r.failure_kind} for r in result.results]})

    try:
        decision = judge_mod.judge(args.need, args.baseline, args.candidate, args.tasks, args.seeds, on_run=on_run)
    except Exception as e:  # noqa: BLE001 - reported; the attempt stays recorded and counted by the judge
        print(f"judge_step: error ({type(e).__name__}: {e})", file=sys.stderr)
        return 1
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump({"decision": decision.payload, "runs": runs}, f, ensure_ascii=False, allow_nan=False)
    print(f"judge_step: {decision.decision}: {decision.payload.get('reason')}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
