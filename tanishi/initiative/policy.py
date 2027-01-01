"""The policy file: which capabilities she may start work with, and how much she may start per window."""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path

RESOURCES = ("usd", "tokens", "seconds")


class PolicyError(ValueError):
    """The policy file cannot be used."""


@dataclass(frozen=True)
class Policy:
    allowed_capabilities: frozenset[str] = frozenset({"plan", "research"})
    caps: dict[str, float] = field(default_factory=dict)  # resource -> cap; a missing resource is uncapped
    window_hours: float = 168.0
    deadline_horizon_hours: float = 48.0
    lookback_days: float = 7.0
    performance_drop: float = 0.10


def _number(raw: object, name: str, minimum: float = 0.0) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw) or raw < minimum:
        raise PolicyError(f"policy {name} must be a finite number >= {minimum}, got {raw!r}")
    return float(raw)


def load(path: str | Path) -> Policy:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise PolicyError(f"cannot read policy {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise PolicyError("policy must be a JSON object")
    base = Policy()
    allowed = data.get("allowed_capabilities", sorted(base.allowed_capabilities))
    if not isinstance(allowed, list) or not all(isinstance(a, str) for a in allowed):
        raise PolicyError("allowed_capabilities must be a list of names")
    budget = data.get("budget") or {}
    if not isinstance(budget, dict):
        raise PolicyError("budget must be an object")
    caps = {r: _number(budget[r], f"budget.{r}") for r in RESOURCES if budget.get(r) is not None}
    return Policy(
        allowed_capabilities=frozenset(allowed),
        caps=caps,
        window_hours=_number(budget.get("window_hours", base.window_hours), "budget.window_hours", 1e-9),
        deadline_horizon_hours=_number(data.get("deadline_horizon_hours", base.deadline_horizon_hours),
                                       "deadline_horizon_hours"),
        lookback_days=_number(data.get("lookback_days", base.lookback_days), "lookback_days"),
        performance_drop=_number(data.get("performance_drop", base.performance_drop), "performance_drop"),
    )
