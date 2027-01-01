"""`python -m tanishi.proof <command>`. See docs/contracts/F26.md."""
from __future__ import annotations

import argparse
import sys

from tanishi.proof import derive as dv


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m tanishi.proof", description="The F26 proof run harness.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("start", help="start the clock: write proof_started")
    s.add_argument("--tick-s", type=float, default=300)
    s.add_argument("--kill-plan-sha256")
    p = sub.add_parser("plan", help="announce a planned sleep or restart")
    p.add_argument("kind", choices=["sleep", "restart"])
    c = sub.add_parser("checkpoint", help="close day 7 or day 30")
    c.add_argument("--day", type=int, required=True, choices=[7, 30])
    e = sub.add_parser("end", help="end the open run")
    e.add_argument("--reason", default="ended")
    st = sub.add_parser("status", help="the numbers of the open run so far")
    st.add_argument("--baseline")
    d = sub.add_parser("derive", help="re-derive the numbers from the log alone")
    g = d.add_mutually_exclusive_group(required=True)
    g.add_argument("--db")
    g.add_argument("--events")
    d.add_argument("--run")
    d.add_argument("--until", type=int)
    d.add_argument("--baseline")
    pub = sub.add_parser("publish", help="write the publication for a checkpoint")
    pub.add_argument("--day", type=int, required=True, choices=[7, 30])
    pub.add_argument("--out", required=True)
    pub.add_argument("--run")
    pub.add_argument("--baseline")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.cmd == "derive":  # the same script a stranger runs; it touches no database with --events
        fwd = ["--db", args.db] if args.db else ["--events", args.events]
        for flag, val in (("--run", args.run), ("--until", args.until), ("--baseline", args.baseline)):
            if val is not None:
                fwd += [flag, str(val)]
        return dv.main(fwd)
    from tanishi.proof import harness as h
    try:
        if args.cmd == "start":
            print(h.start(args.tick_s, args.kill_plan_sha256))
        elif args.cmd == "plan":
            h.plan(args.kind)
        elif args.cmd == "checkpoint":
            h.checkpoint(args.day)
        elif args.cmd == "end":
            h.end(args.reason)
        elif args.cmd == "status":
            print(dv.dumps(h.status(dv.load_baseline(args.baseline))))
        elif args.cmd == "publish":
            rep = h.publish(args.day, args.out, args.run, args.baseline)
            print(dv.dumps({k: rep[k] for k in ("run_id", "day", "until_event_id", "until_hash", "multiple",
                                                "reached_10x", "pass", "limiting_factor")}))
    except dv.BrokenChain as exc:
        print(dv.dumps({"chain_ok": False, "first_bad_id": exc.first_bad_id}))
        return 3
    except (h.Refusal, dv.Refused) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
