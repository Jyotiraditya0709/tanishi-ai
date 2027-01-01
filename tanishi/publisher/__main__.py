"""``python -m tanishi.publisher verify <receipt-path> [--base <ref>] [--rerun MODULE:CALLABLE]``.

Exit codes: 0 the receipt verifies, 1 it does not (each mismatch is printed), 2 usage error.
"""
from __future__ import annotations

import argparse
import importlib
import sys
from collections.abc import Callable, Sequence

from tanishi.publisher.rerun import DEFAULT_TOLERANCE, ollama_digest, rerun
from tanishi.publisher.verify import DEFAULT_BASE, verify


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="python -m tanishi.publisher", description=__doc__.splitlines()[0])
    sub = p.add_subparsers(dest="command", required=True)
    v = sub.add_parser("verify", help="verify a receipt against the base ref")
    v.add_argument("receipt", help="path of the receipt, relative to the root of the clone")
    v.add_argument("--base", default=DEFAULT_BASE, help=f"the base ref expected values come from (default {DEFAULT_BASE})")
    v.add_argument(
        "--rerun",
        metavar="MODULE:CALLABLE",
        help="also re-run both arms with this executor, run_fn(arm_sha, seed) -> float, and compare within --tolerance",
    )
    v.add_argument(
        "--tolerance",
        type=float,
        default=DEFAULT_TOLERANCE,
        help=f"largest allowed per-seed score difference for --rerun (default {DEFAULT_TOLERANCE:g})",
    )
    v.add_argument(
        "--no-model-check",
        action="store_true",
        help="with --rerun, skip checking that local Ollama has the receipt's model digest",
    )
    return p


def _load_executor(spec: str) -> Callable[[str, int], float]:
    module, sep, attr = spec.partition(":")
    if not sep or not module or not attr:
        raise ValueError(f"--rerun wants MODULE:CALLABLE, got {spec!r}")
    fn = importlib.import_module(module)
    for part in attr.split("."):
        fn = getattr(fn, part)
    if not callable(fn):
        raise TypeError(f"{spec} is not callable")
    return fn


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        result = verify(args.receipt, base=args.base)
    except Exception as exc:  # noqa: BLE001 - verify must end in a clean exit 1, never a traceback
        print(f"FAIL {args.receipt}: {type(exc).__name__}: {exc}")
        return 1
    if not result.ok:
        print(f"FAIL {args.receipt}: {len(result.problems)} problem(s)")
        for problem in result.problems:
            print(f"  - {problem}")
        return 1
    r = result.data or {}
    print(
        f"OK {args.receipt}: {r.get('entry')} attempt {r.get('attempt')} {r.get('decision')}; "
        f"every hash and the verdict recompute from the stored scores against {args.base}"
    )
    if not args.rerun:
        return 0
    try:
        run_fn = _load_executor(args.rerun)
        if not args.no_model_check:
            name, digest = r["model"]["name"], r["model"]["digest"]
            local = ollama_digest(name)
            if local != digest:
                print(f"FAIL rerun: local Ollama has {name} at {local}, the receipt was scored with {digest}")
                return 1
        again = rerun(args.receipt, run_fn=run_fn, base=args.base, tolerance=args.tolerance)
    except Exception as exc:  # noqa: BLE001 - report the executor's failure, do not crash
        print(f"FAIL rerun: {type(exc).__name__}: {exc}")
        return 1
    if not again.ok:
        print(f"FAIL rerun (tolerance {again.tolerance:g}): {len(again.problems)} problem(s)")
        for problem in again.problems:
            print(f"  - {problem}")
        return 1
    print(f"OK rerun: every score within {again.tolerance:g} of the stored one, decision {again.decision}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
