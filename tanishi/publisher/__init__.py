"""The publisher (F06): every verdict produces a receipt in the repo, and one command verifies it on a clean clone.

- ``publish(repo=, entry=, model=, run_fn=, base=)`` scores the candidate (``HEAD``) against the base ref through
  the gate and commits a ``tanishi.receipt/v1`` receipt under ``receipts/`` as one new commit.
- ``python -m tanishi.publisher verify <receipt> [--base <ref>]`` recomputes every hash and the verdict from the
  stored per-seed scores, with every expected value read from the base ref (decision D6). Exit 0 verifies, 1 does
  not, 2 is a usage error.
- ``rerun`` (and ``verify --rerun``) is the optional local-model re-run within a stated tolerance.

A receipt is unsigned and hash-linked. Trust comes from the base branch, not from the receipt.
"""
from tanishi.publisher.publish import PublishError, publish
from tanishi.publisher.receipt import GATE_PATHS, SCHEMA, ReceiptError
from tanishi.publisher.rerun import DEFAULT_TOLERANCE, RerunResult, rerun
from tanishi.publisher.verify import DEFAULT_BASE, Result, verify

__all__ = [
    "DEFAULT_BASE",
    "DEFAULT_TOLERANCE",
    "GATE_PATHS",
    "SCHEMA",
    "PublishError",
    "ReceiptError",
    "RerunResult",
    "Result",
    "publish",
    "rerun",
    "verify",
]
