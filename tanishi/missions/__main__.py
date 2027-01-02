"""`python -m tanishi.missions`: start an objective, the one runner (F17), the owner's commands and the watchdog (F13).

    start --objective-file FILE [--origin O] [--personal|--not-personal]    prints {"mission_id": ...} last
    run [--until-idle]                     runs every runnable mission until SIGTERM (tanishi.missions.serve)
    message <mission_id> <text>            approve <mission_id> <step_name>
    fix <mission_id> <step_name> --input <json>      restart <mission_id>
    report <mission_id>                    watchdog --once

A refused command exits non-zero and writes nothing.
"""
from __future__ import annotations

import argparse
import json
import sys
import time

from tanishi.missions import heartbeat, owner
from tanishi.missions.report import report_json
from tanishi.missions.store import connect


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m tanishi.missions")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("start", help="store an objective as a pending mission; the runner plans and runs it")
    p.add_argument("--objective-file", required=True, dest="objective_file")
    p.add_argument("--origin", default="owner")
    who = p.add_mutually_exclusive_group()
    who.add_argument("--personal", dest="personal", action="store_true", default=None)
    who.add_argument("--not-personal", dest="personal", action="store_false")
    p = sub.add_parser("run", help="the one runner: every runnable mission, until SIGTERM")
    p.add_argument("--until-idle", action="store_true")
    p = sub.add_parser("message")
    p.add_argument("mission_id")
    p.add_argument("text")
    p = sub.add_parser("approve")
    p.add_argument("mission_id")
    p.add_argument("step_name")
    p = sub.add_parser("fix")
    p.add_argument("mission_id")
    p.add_argument("step_name")
    p.add_argument("--input", required=True, dest="input_json")
    p = sub.add_parser("restart")
    p.add_argument("mission_id")
    p = sub.add_parser("report")
    p.add_argument("mission_id")
    p = sub.add_parser("watchdog")
    p.add_argument("--once", action="store_true")
    args = ap.parse_args(argv)

    if args.cmd == "start":
        from tanishi.missions.objective import start
        try:
            mission_id = start(args.objective_file, origin=args.origin, personal=args.personal)
        except (OSError, ValueError) as exc:
            print(f"error: cannot start the objective: {exc}", file=sys.stderr)
            return 2
        print(json.dumps({"mission_id": mission_id}), flush=True)
        return 0
    if args.cmd == "run":
        from tanishi.missions.serve import main as serve
        return serve(until_idle=args.until_idle)

    conn = connect()
    try:
        if args.cmd == "message":
            owner.message(conn, args.mission_id, args.text)
        elif args.cmd == "approve":
            owner.approve(conn, args.mission_id, args.step_name)
        elif args.cmd == "fix":
            try:
                new_input = json.loads(args.input_json)
            except ValueError:
                print("error: --input is not valid JSON", file=sys.stderr)
                return 2
            owner.fix(conn, args.mission_id, args.step_name, new_input)
        elif args.cmd == "restart":
            owner.restart(conn, args.mission_id)
        elif args.cmd == "report":
            print(json.dumps(report_json(conn, args.mission_id), ensure_ascii=False))
        else:
            print(json.dumps(heartbeat.scan(conn)), flush=True)
            while not args.once:
                time.sleep(5.0)
                found = heartbeat.scan(conn)
                if found:
                    print(json.dumps(found), flush=True)
    except (owner.OwnerError, KeyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
