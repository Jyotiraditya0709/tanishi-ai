"""The optional re-run (decision D6): score both arms again and check the new scores land within a tolerance.

A local model does not reproduce byte-identical scores, so a re-run cannot be part of exact verification. It is a
separate, opt-in check that runs only after the receipt has verified exactly:

- every re-run score is within ``tolerance`` (absolute, on the 0 to 1 scale) of the stored score for that arm and
  seed, and
- the base ref's gate gives the same decision on the re-run scores as the receipt records.

``DEFAULT_TOLERANCE`` is the stated tolerance. A caller may pass a different one, and the result records it.
"""
from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tanishi.observability.causal import verify_gain
from tanishi.publisher import receipt as fmt
from tanishi.publisher._git import ObjectStore, resolve_base, toplevel
from tanishi.publisher.receipt import ReceiptError
from tanishi.publisher.verify import DEFAULT_BASE, verify

DEFAULT_TOLERANCE = 0.05
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


@dataclass
class RerunResult:
    tolerance: float
    problems: list[str] = field(default_factory=list)
    rows: list[dict[str, Any]] = field(default_factory=list)
    decision: str | None = None

    @property
    def ok(self) -> bool:
        return not self.problems


def rerun(
    receipt_path: str | Path,
    *,
    run_fn: Callable[[str, int], float],
    repo: str | Path = ".",
    base: str = DEFAULT_BASE,
    tolerance: float = DEFAULT_TOLERANCE,
) -> RerunResult:
    """Verify the receipt exactly, then re-run ``run_fn`` on every arm and seed and compare within ``tolerance``."""
    if isinstance(tolerance, bool) or not isinstance(tolerance, (int, float)) or not 0 <= tolerance < 1:
        raise ValueError(f"tolerance must be a number in [0, 1), got {tolerance!r}")
    result = RerunResult(float(tolerance))
    checked = verify(receipt_path, repo=repo, base=base)
    if not checked.ok:
        result.problems = [f"the receipt does not verify: {p}" for p in checked.problems]
        return result
    r = checked.data
    assert r is not None
    root = toplevel(Path(repo))
    cand, base_arm = r["candidate"]["commit"], r["baseline"]["commit"]
    seeds = r["seeds"]
    new: dict[tuple[str, int], float] = {}

    def record(arm: str, seed: int) -> float:
        value = run_fn(arm, seed)
        new[(arm, seed)] = value
        return value

    # Same interleaving as the original run, through the product's gate entry point.
    verify_gain(record, base_arm, cand, seeds)
    store = ObjectStore(root)
    _base_name, base_commit = resolve_base(root, base)
    new_base = [new[(base_arm, s)] for s in seeds]
    new_cand = [new[(cand, s)] for s in seeds]
    try:
        verdict = fmt.judge(store, base_commit, new_base, new_cand)
    except ReceiptError as exc:
        result.problems.append(str(exc))
        return result
    result.decision = "accepted" if verdict["real"] else "rejected"
    for row, b, c in zip(r["per_seed"], new_base, new_cand):
        out = {"seed": row["seed"], "baseline": [row["baseline"], b], "candidate": [row["candidate"], c]}
        result.rows.append(out)
        for arm, stored, again in (("baseline", row["baseline"], b), ("candidate", row["candidate"], c)):
            if abs(float(again) - float(stored)) > tolerance:
                result.problems.append(
                    f"seed {row['seed']} {arm}: re-run {again!r} vs stored {stored!r}, more than {tolerance:g} apart"
                )
    if result.decision != r["decision"]:
        result.problems.append(f"the re-run is {result.decision}, the receipt says {r['decision']}")
    return result


def ollama_digest(name: str, base_url: str | None = None, timeout: float = 5.0) -> str | None:
    """The digest (``sha256:<hex>``) of the local Ollama model ``name``, or None when it is not installed.

    Only a loopback Ollama is asked: the re-run is a local-model check.
    """
    url = (base_url or os.getenv("OLLAMA_BASE_URL") or "http://127.0.0.1:11434").rstrip("/")
    host = urllib.parse.urlsplit(url).hostname
    if host not in _LOCAL_HOSTS:
        raise ValueError(f"refusing to ask a non-local Ollama at {url}")
    with urllib.request.urlopen(f"{url}/api/tags", timeout=timeout) as resp:
        tags = json.loads(resp.read().decode("utf-8"))
    wanted = {name, f"{name}:latest"} if ":" not in name else {name}
    for m in tags.get("models", []):
        if m.get("name") in wanted or m.get("model") in wanted:
            digest = str(m.get("digest", ""))
            return digest if digest.startswith("sha256:") else f"sha256:{digest}"
    return None
