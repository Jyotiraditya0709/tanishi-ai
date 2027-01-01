"""`python -m tanishi.rehearsal run`: one rehearsal turn (see tanishi.rehearsal and docs/contracts/F10.md).

Exit 0: the turn ran every stage and was published, whatever the verdicts. 2: the inputs are not a runnable turn
(nothing was recorded or committed). 1: the turn did not finish; stderr says at which stage. The last stdout line is
the turn's JSON: turn_id, need_id, entry, branch, turn and receipts.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence

from tanishi.rehearsal.turn import (
    DEFAULT_MAX_CANDIDATES,
    DEFAULT_MODEL,
    DEFAULT_SEEDS,
    MAX_CANDIDATES,
    RehearsalError,
    UsageError,
    parse_seeds,
    run_turn,
)


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m tanishi.rehearsal",
                                 description="A rehearsal of one loop turn on a synthetic need (local model only).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", help="run one full rehearsal turn and publish it under rehearsal/<turn_id>/",
                         description="Run one rehearsal turn: need, exam, build, judge, receipt, publish.")
    run.add_argument("--repo", required=True, help="git clone with main checked out, a clean tree and an origin")
    run.add_argument("--need", required=True, help='synthetic need JSON: {"title": str, "criteria": [str, ...]}')
    run.add_argument("--heldout", required=True, help="held-out folder (tasks/*.yaml and their verifier package), "
                                                      "outside every worktree of --repo")
    run.add_argument("--baseline", required=True, help="baseline candidate config (F04 format)")
    run.add_argument("--control", action="append", default=[], help="a seeded control config; repeat for more")
    run.add_argument("--seeds", default=None,
                     help=f"comma-separated distinct gate seeds, at least 5 (default {','.join(map(str, DEFAULT_SEEDS))})")
    run.add_argument("--max-candidates", type=int, default=DEFAULT_MAX_CANDIDATES,
                     help=f"how many candidates the build stage proposes, 1 to {MAX_CANDIDATES} "
                          f"(default {DEFAULT_MAX_CANDIDATES})")
    run.add_argument("--model", default=DEFAULT_MODEL, help=f"local Ollama model the judge uses (default {DEFAULT_MODEL})")
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)

    def log(msg: str) -> None:
        print(f"rehearsal: {msg}", file=sys.stderr, flush=True)

    try:
        seeds = parse_seeds(args.seeds)
        result = run_turn(repo=args.repo, need=args.need, heldout=args.heldout, baseline=args.baseline,
                          controls=args.control, seeds=seeds, max_candidates=args.max_candidates, model=args.model,
                          log=log)
    except UsageError as e:
        log(f"refused: {e}")
        return 2
    except RehearsalError as e:
        log(f"the turn did not finish: {e}")
        return 1
    print(json.dumps(result.as_dict(), sort_keys=True), flush=True)
    return 0
