"""`python -m tanishi.speed run ...`"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import statistics
import sys
import time
from pathlib import Path

from tanishi.brains import claude_plan as cp
from tanishi.speed import meter, prompts, workload


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m tanishi.speed", description="F24: fast and cheap, measured.")
    sub = p.add_subparsers(dest="command", required=True)
    r = sub.add_parser("run", help="run the workload once with the chosen techniques",
                       description="Run every mission of a workload on the plan brain and record the measurements.")
    r.add_argument("--workload", required=True, metavar="DIR", help="a directory holding workload.json")
    r.add_argument("--techniques", required=True, metavar="LIST",
                   help="none (the baseline), or a comma-separated subset of " + ",".join(prompts.TECHNIQUES))
    r.add_argument("--seed", type=int, required=True, metavar="N", help="seed of this run (orders the missions)")
    r.add_argument("--concurrency", type=int, default=1, metavar="K",
                   help="at most K missions in flight at once; brain calls stay one at a time")
    r.add_argument("--brain", required=True, choices=["plan"], help="plan: the Claude plan brain through claude -p")
    r.add_argument("--label", required=True, choices=["real", "heldout", "rehearsal", "pilot", "test"],
                   help="the label of every measurement row")
    r.add_argument("--out", required=True, metavar="DIR", help="where this run writes its own summary")
    return p


def _summary(runs, cfg, args, wall_s: float) -> dict:
    missions = []
    for run in runs:
        lat = meter.mission_latency_ms(run)
        missions.append({
            "mission_id": run.mission.id, "brain_calls": len(run.calls), "tool_calls": len(run.tools),
            "effect_attempted": run.effect_attempted, "effect_ok": run.effect_ok, "error": run.error,
            "latency_ms": lat, "cost_usd": run.cost_usd,
            "prompt_tokens": sum(c.usage.prompt_tokens for c in run.calls),
            "models": sorted({c.model for c in run.calls})})
    lats = [m["latency_ms"] for m in missions if m["effect_ok"] and m["latency_ms"] is not None]
    return {"schema": "tanishi.f24.run/v1", "techniques": cfg.label, "seed": args.seed,
            "concurrency": args.concurrency, "label": args.label, "wall_s": wall_s,
            "median_latency_ms": statistics.median(lats) if lats else None, "missions": missions}


def cmd_run(args: argparse.Namespace) -> int:
    try:
        cfg = prompts.parse_techniques(args.techniques)
        wl = workload.load(args.workload)
    except (prompts.TechniqueError, workload.WorkloadError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    if args.concurrency < 1:
        print("error: --concurrency must be at least 1", file=sys.stderr)
        return 2
    os.environ[cp.ENV_SWITCH] = "1"  # the plan brain is on for this run only
    from tanishi.speed.runner import (
        Runner,  # after the switch: the registry and the Core State open here
    )

    meter.ensure_missions(wl.missions, label=args.label)
    runner = Runner(wl, cfg)
    t0 = time.perf_counter()
    runs = asyncio.run(runner.run_all(args.concurrency, args.seed))
    wall = time.perf_counter() - t0
    rows = meter.write(runs, arm=args.techniques, seed=args.seed, label=args.label, workload=wl.name)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    summary = _summary(runs, cfg, args, wall)
    summary["rows"] = rows
    (out / f"run-{cfg.label.replace(',', '+')}-s{args.seed}-c{args.concurrency}.json").write_text(
        json.dumps(summary, indent=1), encoding="utf-8")
    (out / f"trace-{cfg.label.replace(',', '+')}-s{args.seed}-c{args.concurrency}.jsonl").write_text(
        "\n".join(json.dumps({"mission_id": r.mission.id, "error": r.error, "trace": r.trace}) for r in runs) + "\n",
        encoding="utf-8")
    dbg = Path("/private/tmp/tanishi-scratch/builder-f24/dbg3")  # DEBUG-ONLY: removed before the last commit
    if dbg.is_dir():
        (dbg / f"trace-{os.getpid()}.jsonl").write_text(
            "\n".join(json.dumps({"mission_id": r.mission.id, "error": r.error, "trace": r.trace}) for r in runs))
    ok = sum(1 for r in runs if r.effect_ok)
    print(f"{cfg.label}: {len(runs)} missions attempted, {ok} delivered, {wall:.1f}s, {rows} rows")
    return 0


def main(argv: list[str] | None = None) -> int:
    dbg = Path("/private/tmp/tanishi-scratch/builder-f24/dbg3")  # DEBUG-ONLY: removed before the last commit
    if dbg.is_dir():
        import faulthandler
        import signal
        faulthandler.register(signal.SIGUSR1, file=open(dbg / f"stacks-{os.getpid()}.txt", "w"), all_threads=True)  # noqa: SIM115
    args = _parser().parse_args(argv)
    if args.command == "run":
        return cmd_run(args)
    return 2
