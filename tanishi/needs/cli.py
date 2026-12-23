"""`python -m tanishi.needs`: need intake, the held-out commitment and the build gate.

    add --title TEXT --criterion TEXT [--criterion TEXT ...] [--query-cap N]
    show NEED_ID
    list
    heldout-hash DIR
    build-start NEED_ID --repo REPO --heldout DIR [--base REF]
    query NEED_ID --repo REPO --heldout DIR [--base REF] -- COMMAND [ARGS...]

Results go to stdout as one JSON line (the last line); refusals go to stderr and exit non-zero. Every command reads
and writes only the Core State event log ($TANISHI_CORE_STATE_DB), so each call is a fresh process with no other
state. `query` runs COMMAND with TANISHI_HELDOUT_DIR set to the folder, after charging the query; it exits with
COMMAND's status.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Sequence
from typing import Any

from tanishi.needs import gate, records
from tanishi.needs.heldout import HeldoutError, folder_hash

HELDOUT_ENV = "TANISHI_HELDOUT_DIR"


def _out(obj: Any) -> None:
    # ASCII JSON: the line parses the same whatever the reader's locale; non-ASCII text survives as \\u escapes.
    print(json.dumps(obj, ensure_ascii=True, sort_keys=True), flush=True)


def _err(msg: str) -> None:
    print(f"tanishi.needs: {msg}", file=sys.stderr, flush=True)


def _cap(text: str) -> int:
    try:
        value = int(text, 10)
    except ValueError:
        raise argparse.ArgumentTypeError(f"not a whole number: {text!r}") from None
    if value < 1:
        raise argparse.ArgumentTypeError(f"must be at least 1, got {value}")
    return value


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m tanishi.needs", description="Need intake and the held-out gate.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    add = sub.add_parser("add", help="record a dated need with acceptance criteria")
    add.add_argument("--title", required=True)
    add.add_argument("--criterion", action="append", default=[], help="one acceptance criterion; repeat for more")
    add.add_argument("--query-cap", type=_cap, default=None,
                     help=f"held-out queries allowed for this need (default {records.DEFAULT_QUERY_CAP})")

    show = sub.add_parser("show", help="print one need with its query count")
    show.add_argument("need_id")

    sub.add_parser("list", help="print every recorded need")

    hh = sub.add_parser("heldout-hash", help="print a held-out folder's hash (the manifest rule)")
    hh.add_argument("dir")

    for name, text in (("build-start", "start a build only if the held-out set matches its commitment"),
                       ("query", "run one capped held-out query; the scorer follows --: -- COMMAND [ARGS...]")):
        p = sub.add_parser(name, help=text)
        p.add_argument("need_id")
        p.add_argument("--repo", required=True)
        p.add_argument("--heldout", required=True)
        p.add_argument("--base", default="main", help="the ref whose build/HELDOUT_COMMITMENTS.json counts")
    return ap


def _add(args: argparse.Namespace) -> int:
    try:
        need = records.add(args.title, args.criterion, args.query_cap)
    except records.NeedError as e:
        _err(f"need refused: {e}")
        return 2
    _out(need.as_dict(queries_used=0))
    return 0


def _show(args: argparse.Namespace) -> int:
    need = records.get(args.need_id)
    if need is None:
        _err(f"no need {args.need_id!r} is recorded")
        return 1
    _out(need.as_dict(queries_used=records.queries_used(need.need_id)))
    return 0


def _list(_args: argparse.Namespace) -> int:
    counts = records.query_counts()
    _out([n.as_dict(queries_used=counts.get(n.need_id, 0)) for n in records.all_needs()])
    return 0


def _heldout_hash(args: argparse.Namespace) -> int:
    try:
        print(folder_hash(args.dir), flush=True)
    except HeldoutError as e:
        _err(str(e))
        return 1
    return 0


def _build_start(args: argparse.Namespace) -> int:
    try:
        opened = gate.start_build(args.need_id, repo=args.repo, heldout=args.heldout, base=args.base)
    except gate.Refused as e:
        _err(f"build refused for {e.need_id}: {e.reason}")
        _out({"need_id": e.need_id, "started": False, "reason": e.reason})
        return 1
    _out({"need_id": args.need_id, "started": True, "heldout_sha256": opened.sha256, "base": args.base,
          "base_commit": opened.base_commit, "files": opened.files})
    return 0


def _query(args: argparse.Namespace, command: list[str]) -> int:
    if not command:
        _err("query needs a COMMAND after --")
        return 2
    try:
        ticket = gate.begin_query(args.need_id, repo=args.repo, heldout=args.heldout, base=args.base)
    except gate.Refused as e:
        _err(f"query refused for {e.need_id}: {e.reason}")
        _out({"need_id": e.need_id, "ran": False, "reason": e.reason})
        return 1
    _err(f"held-out query {ticket.number}/{ticket.cap} for {ticket.need_id}")
    env = {**os.environ, HELDOUT_ENV: str(ticket.heldout.folder)}
    try:
        status = subprocess.run(command, env=env, check=False).returncode
    except OSError as e:
        _err(f"the scorer could not be started: {e}; the query is still counted")
        return 127
    if status != 0:
        _err(f"the scorer failed (exit {status}); the query is counted")
        return status if 0 < status < 256 else 1
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    command: list[str] = []
    if argv and argv[0] == "query" and "--" in argv:
        # Everything after the first `--` is the scorer's command line, never options of ours.
        cut = argv.index("--")
        argv, command = argv[:cut], argv[cut + 1:]
    args = _parser().parse_args(argv)
    if args.cmd == "query":
        return _query(args, command)
    handlers = {"add": _add, "show": _show, "list": _list, "heldout-hash": _heldout_hash,
                "build-start": _build_start}
    return handlers[args.cmd](args)
