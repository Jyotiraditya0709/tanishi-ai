"""`python -m tanishi.initiative scan|run|report`: she finds her own work (docs/contracts/F19.md).

Exit 0 when the command finished. 2: the inputs cannot be used (nothing was written).
"""
from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from tanishi.initiative.policy import PolicyError, load
from tanishi.initiative.timeutil import parse

DAY = 86400.0


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m tanishi.initiative",
                                 description="She finds her own work: proposals from goals, deadlines, failed tasks, "
                                             "dead letters and performance numbers.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    scan = sub.add_parser("scan", help="one proposal pass; every proposal is decided in the same pass")
    scan.add_argument("--trigger", choices=("schedule", "event"), default="schedule")
    scan.add_argument("--policy", required=True, help="policy JSON file")
    run = sub.add_parser("run", help="the daemon: passes on a schedule and after events, plus weekly reports")
    run.add_argument("--interval", type=float, default=3600.0, help="seconds between scheduled passes")
    run.add_argument("--report-every", type=float, default=7 * DAY, help="seconds between reports")
    run.add_argument("--policy", required=True, help="policy JSON file")
    pl = sub.add_parser("plist", help="print the LaunchAgent plist for a named Python (it is never loaded)")
    pl.add_argument("--python", default=None, help="absolute path of the Python to run (default: this one)")
    pl.add_argument("--home", default=None, help="the owner's home folder (default: this user's)")
    pl.add_argument("--policy", default=None, help="policy file (default: <home>/.tanishi/initiative_policy.json)")
    rep = sub.add_parser("report", help="write the report for one window")
    rep.add_argument("--since", required=True, help="ISO 8601, inclusive")
    rep.add_argument("--until", required=True, help="ISO 8601, exclusive")
    rep.add_argument("--out", required=True, help="where to write the JSON report")
    return ap


def make_plist(python: str, home: str, policy: str | None = None) -> str:
    """The LaunchAgent plist: a named absolute Python, absolute paths, no key or token."""
    import plistlib
    if not Path(python).is_absolute() or Path(python).name == "env":
        raise PolicyError(f"the Python must be an absolute path to an interpreter, got {python!r}")
    policy = policy or f"{home}/.tanishi/initiative_policy.json"
    data = {
        "Label": "com.tanishi.initiative",
        "ProgramArguments": [python, "-m", "tanishi.initiative", "run", "--policy", policy],
        "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 30,
        "StandardOutPath": f"{home}/.tanishi/logs/initiative.out.log",
        "StandardErrorPath": f"{home}/.tanishi/logs/initiative.err.log",
    }
    return plistlib.dumps(data).decode("utf-8")


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.cmd == "plist":
            sys.stdout.write(make_plist(args.python or sys.executable, args.home or str(Path.home()), args.policy))
            return 0
        if args.cmd == "report":
            since, until = parse(args.since), parse(args.until)
            if since is None or until is None or until < since:
                print("error: --since and --until must be ISO 8601 times with since <= until", file=sys.stderr)
                return 2
            from tanishi.initiative import report
            data = report.build(since, until, args.since, args.until)
            report.write(data, Path(args.out))
            return 0
        policy = load(args.policy)
        if args.cmd == "scan":
            from tanishi.initiative.propose import run_pass
            res = run_pass(policy, args.trigger)
            print(json.dumps({"made": len(res.made), "started": res.started, "waiting": res.waiting}))
            return 0
        if args.interval <= 0 or args.report_every <= 0:
            print("error: --interval and --report-every must be positive", file=sys.stderr)
            return 2
        from tanishi.initiative import daemon
        return daemon.run(policy, args.interval, args.report_every)
    except PolicyError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
