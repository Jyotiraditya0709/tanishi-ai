"""F22: the Arena executor of the notes experiment.

It is `OllamaExecutor` unchanged (same request, same retry rule, same loopback-only endpoint) except that it also
reports how many tokens the reply had, as the model server sent it: the Attempt's `cost` is the reply's
`eval_count`. The prompt's token count is not carried (the contract allows null). It lives in its own module so the
sandboxed child can import it by its real name.
"""
from __future__ import annotations

import json
from dataclasses import dataclass

from tanishi.arena import ollama
from tanishi.arena.runner import Attempt


def eval_count(raw: bytes) -> int | None:
    """The `eval_count` of an /api/chat body (one object, or JSON lines where the last one carries it)."""
    found = None
    try:
        for line in raw.decode("utf-8").splitlines():
            if not line.strip():
                continue
            obj = json.loads(line)
            n = obj.get("eval_count") if isinstance(obj, dict) else None
            if isinstance(n, int) and not isinstance(n, bool) and n >= 0:
                found = n
    except (UnicodeDecodeError, ValueError):
        return None
    return found


@dataclass(frozen=True)
class CountingExecutor(ollama.OllamaExecutor):
    def __call__(self, brief, candidate, seed):  # type: ignore[override]
        seen: list[bytes] = []
        original = ollama.reply_text

        def capture(raw: bytes) -> str:
            seen.append(raw)
            return original(raw)

        ollama.reply_text = capture
        try:
            attempt = super().__call__(brief, candidate, seed)
        finally:
            ollama.reply_text = original
        n = eval_count(seen[-1]) if seen else None
        # a whole number is the server's count; 0.5 says the server sent none (a count is never fractional)
        return Attempt(attempt.output, float(n) if n is not None else 0.5)
