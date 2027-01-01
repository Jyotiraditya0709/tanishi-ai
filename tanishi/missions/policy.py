"""What a plan step promises (F13): its retries, what one attempt reserves, its timeout, and the owner's approval.

There is no column for these on `mission_steps` (migration 0004 is fixed), so they live as one JSON object in the
step's plan node, `plan_nodes.commitment`. Steps made without a plan node (F12's `{"capability", "input"}` shape)
have none and use the runner's defaults.

    {"retries": int, "estimate": {"tokens", "usd", "seconds", "brain_calls"}, "timeout_s": float,
     "approved": bool, "base": int}

`base` is the step's `attempt` counter when the owner last fixed or restarted it: retries count from there.
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from typing import Any

ESTIMATE_KEYS = ("tokens", "usd", "seconds", "brain_calls")


@dataclass
class Policy:
    retries: int | None = None  # None: the runner's default number of acts
    estimate: dict[str, float] = field(default_factory=dict)
    timeout_s: float | None = None
    approved: bool = False
    base: int = 0

    def dump(self) -> str:
        d: dict[str, Any] = {"approved": self.approved, "base": self.base}
        if self.retries is not None:
            d["retries"] = self.retries
        if self.estimate:
            d["estimate"] = self.estimate
        if self.timeout_s is not None:
            d["timeout_s"] = self.timeout_s
        return json.dumps(d, sort_keys=True, separators=(",", ":"))


def parse(text: str | None) -> Policy:
    try:
        d = json.loads(text) if text else {}
    except ValueError:
        d = {}
    if not isinstance(d, dict):
        d = {}
    est = d.get("estimate")
    return Policy(retries=d.get("retries") if isinstance(d.get("retries"), int) else None,
                  estimate=dict(est) if isinstance(est, dict) else {},
                  timeout_s=d.get("timeout_s") if isinstance(d.get("timeout_s"), (int, float)) else None,
                  approved=bool(d.get("approved")), base=int(d.get("base") or 0))


def _number(name: str, value: Any, *, integer: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TypeError(f"{name} must be a number")
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} must be finite and not negative")
    if integer and int(value) != value:
        raise ValueError(f"{name} must be a whole number")
    return float(value)


def step_policy(name: str, raw: dict[str, Any]) -> dict[str, Any]:
    """Validate the F13 keys of one step dict and return the commitment object. Raises before anything is stored."""
    d: dict[str, Any] = {"approved": False, "base": 0}
    if "retries" in raw:
        d["retries"] = int(_number(f"step {name}: retries", raw["retries"], integer=True))
    est = raw.get("estimate", {})
    if est is None:
        est = {}
    if not isinstance(est, dict):
        raise TypeError(f"step {name}: estimate must be a dict")
    unknown = set(est) - set(ESTIMATE_KEYS)
    if unknown:
        raise ValueError(f"step {name}: unknown estimate key(s) {sorted(unknown)}")
    clean = {k: _number(f"step {name}: estimate {k}", v) for k, v in est.items()}
    if any(clean.values()):
        d["estimate"] = clean
    if raw.get("timeout_s") is not None:
        t = _number(f"step {name}: timeout_s", raw["timeout_s"])
        if t <= 0:
            raise ValueError(f"step {name}: timeout_s must be above zero")
        d["timeout_s"] = t
    return d
