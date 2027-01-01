"""One `claude -p` call that also returns what it used.

F14's `ask_plan()` returns only the structured output, and F24 must record the tokens of every call. So this module
runs the same command with the same safeguards (it uses F14's own checks and lock: off unless switched on, a claude.ai
login, no API key in reach, every tool of Claude's removed, one call at a time) and keeps `usage` as well.
"""
from __future__ import annotations

import asyncio
import json
import subprocess
import tempfile
import time
from dataclasses import dataclass, field

from tanishi.brains import claude_plan as cp


@dataclass
class Usage:
    input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    output_tokens: int = 0

    @property
    def prompt_tokens(self) -> int:
        return self.input_tokens + self.cache_creation_input_tokens + self.cache_read_input_tokens


@dataclass
class BrainCall:
    mission_id: str
    model: str
    t_start: float  # perf_counter seconds, when the request left
    t_end: float
    usage: Usage
    structured: dict | None = None
    cost_usd: float = 0.0
    kept: bool = True  # False for a cheap model's answer that was thrown away and asked again on a stronger one
    error: str | None = None
    meta: dict = field(default_factory=dict)


def _usage(out: dict) -> Usage:
    u = out.get("usage")
    u = u if isinstance(u, dict) else {}

    def n(k: str) -> int:
        v = u.get(k, 0)
        return v if isinstance(v, int) and not isinstance(v, bool) and v >= 0 else 0

    return Usage(n("input_tokens"), n("cache_creation_input_tokens"), n("cache_read_input_tokens"), n("output_tokens"))


def ask_sync(system: str, prompt: str, schema: dict, *, model: str, timeout: float = 300) -> tuple[dict, Usage, float, float]:
    """The same command as `ask_plan`. Returns (structured output, usage, t_start, t_end) on perf_counter's clock."""
    cp._refuse_unless_allowed(False)
    with cp._lock:  # one call at a time, shared with every other user of the plan brain in this process
        cp._refuse_unless_allowed(False)
        env = cp._child_env()
        with tempfile.TemporaryDirectory(prefix="tanishi-claude-") as empty:
            cp._check_login(env, empty)
            cp._check_settings(env.get("HOME"))
            argv = ["claude", "-p", "--safe-mode", "--tools", "", "--disallowedTools", "mcp__*",
                    "--strict-mcp-config", "--permission-mode", "dontAsk", "--no-session-persistence",
                    "--model", model, "--system-prompt", system, "--output-format", "json",
                    "--json-schema", json.dumps(schema)]
            t0 = time.perf_counter()
            try:
                r = subprocess.run(argv, input=prompt, text=True, capture_output=True, cwd=empty, env=env,
                                   timeout=timeout, check=False)
            except FileNotFoundError:
                raise cp.BrainRefused("the claude command is not installed") from None
            except subprocess.TimeoutExpired:
                raise cp.BrainError(f"claude did not answer within {timeout}s") from None
            t1 = time.perf_counter()
    structured = cp._read_answer(r)  # raises PlanLimit or BrainError; text is never an action
    try:
        usage = _usage(json.loads(r.stdout))
    except ValueError:
        usage = Usage()
    return structured, usage, t0, t1


class PlanBrain:
    """Serialises brain calls across missions (first come, first served) on top of F14's lock."""

    def __init__(self) -> None:
        self._turn = asyncio.Lock()

    async def ask(self, system: str, prompt: str, schema: dict, *, model: str) -> tuple[dict, Usage, float, float]:
        async with self._turn:
            return await asyncio.to_thread(ask_sync, system, prompt, schema, model=model)
