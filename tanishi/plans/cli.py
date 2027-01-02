"""python -m tanishi.plans pursue | resume | inform (docs/contracts/F16.md)."""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from tanishi.core_state import events
from tanishi.plans import store, validate

USAGE_ERROR = 2


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m tanishi.plans", description="Objectives become plans.",
        epilog="Objective file keys: title, detail, deadline, commitment, parent_goal_id, origin, personal. An objective is "
               "personal (planned by a local model only) unless the file says \"personal\": false, or its origin is "
               "heldout. Only a non-personal objective may go to the Claude plan brain (TANISHI_PLAN_BRAIN=claude).")
    sub = p.add_subparsers(dest="command", required=True)
    pur = sub.add_parser("pursue", help="store an objective, plan it and run it until it ends")
    pur.add_argument("--objective", required=True, metavar="FILE", help="the objective, a JSON file")
    pur.add_argument("--max-parallel", type=int, default=4, metavar="N", help="tasks at the same time (default 4)")
    res = sub.add_parser("resume", help="continue a stored objective after its process died")
    res.add_argument("objective_id")
    res.add_argument("--max-parallel", type=int, default=4, metavar="N")
    inf = sub.add_parser("inform", help="give a running objective new information")
    inf.add_argument("objective_id")
    inf.add_argument("--text", required=True)
    return p


def _load_spec(path: str) -> dict[str, Any]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("the objective file must hold a JSON object")  # noqa: TRY004
    if not isinstance(data.get("title"), str) or not data["title"].strip():
        raise ValueError("the objective needs a title")
    if data.get("deadline") is not None and validate.parse_ts(data["deadline"]) is None:
        raise ValueError("deadline must be ISO 8601 with an offset")
    if (data.get("origin") or "owner") not in store.ORIGINS:
        raise ValueError(f"origin must be one of {store.ORIGINS}")
    return data


def _registry(given: Any) -> Any:
    if given is not None:
        return given
    from tanishi.runner.__main__ import _build_registry

    return _build_registry()[0]


def _inform(objective_id: str, text: str) -> int:
    from tanishi.missions.store import connect

    conn = connect()
    try:
        obj = store.load_objective(conn, objective_id)
    finally:
        conn.close()
    if obj is None:
        print(f"no objective {objective_id}", file=sys.stderr)
        return USAGE_ERROR
    if obj["state"] in ("succeeded", "failed", "cancelled"):
        print(f"objective {objective_id} has ended ({obj['state']})", file=sys.stderr)
        return 1
    ref = store.save_information(objective_id, text)  # the owner's words stay in a private file, never in an event
    events.emit("plan_information", {"mission_id": objective_id, "ref": ref, "chars": len(text)},
                actor=store.ACTOR, session_id=objective_id)
    events.emit("intervention", {"kind": "message", "channel": "cli", "mission_id": objective_id,
                                 "detail": "information given to a running objective"},
                actor=store.ACTOR, session_id=objective_id)
    return 0


def main(argv: list[str] | None = None, registry: Any = None) -> int:
    try:
        args = _parser().parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0) if isinstance(exc.code, int) or exc.code is None else 1
    try:
        if args.command == "inform":
            return _inform(args.objective_id, args.text)
        from tanishi.plans.engine import PlanRunner

        reg = _registry(registry)
        if args.command == "pursue":
            try:
                spec = _load_spec(args.objective)
            except (OSError, ValueError) as exc:
                print(f"cannot read the objective: {exc}", file=sys.stderr)
                return USAGE_ERROR
            return PlanRunner(reg, max_parallel=args.max_parallel).pursue(spec)
        return PlanRunner(reg, max_parallel=args.max_parallel).resume(args.objective_id)
    except l3_errors() as exc:
        print(str(exc).splitlines()[-1] if str(exc) else type(exc).__name__, file=sys.stderr)
        return 3


def l3_errors() -> tuple[type[BaseException], ...]:
    from tanishi.missions.safety import UnsafeSQLite

    return (UnsafeSQLite,)


__all__ = ["main"]
