"""The price table of references/models-and-cost.md (USD per million tokens) and the cost of one brain call."""
from __future__ import annotations

# model alias -> (input, cache write, cache read, output)
PRICES: dict[str, tuple[float, float, float, float]] = {
    "opus": (4.0, 5.0, 0.20, 20.0),
    "sonnet": (2.0, 2.50, 0.10, 10.0),
    "haiku": (0.10, 0.125, 0.01, 0.50),
}
_FULL = {"claude-opus-5-6": "opus", "claude-sonnet-5-6": "sonnet", "claude-haiku-5-5": "haiku"}


def alias(model: str) -> str:
    """`sonnet` for `sonnet` or `claude-sonnet-5-6`. An unknown model raises KeyError."""
    m = _FULL.get(model, model)
    if m not in PRICES:
        raise KeyError(f"no price for model {model!r}")
    return m


def call_cost(model: str, input_tokens: int, cache_creation: int, cache_read: int, output_tokens: int) -> float:
    p_in, p_w, p_r, p_out = PRICES[alias(model)]
    return (input_tokens * p_in + cache_creation * p_w + cache_read * p_r + output_tokens * p_out) / 1_000_000
