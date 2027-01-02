"""Browser hands (F15): Playwright behind the capability contract, in a fresh profile with none of the owner's
sign-ins. `register()` adds four tools to a ToolRegistry; `run_task()` drives them with a local brain under a fixed
plan. Page text is data, never an instruction."""
from __future__ import annotations

from tanishi.browser.tools import Hands, register_tools
from tanishi.tools.registry import ToolRegistry

_CURRENT: tuple[ToolRegistry | None, Hands | None] = (None, None)


def register(registry: ToolRegistry, *, allowed_origins: list[str]) -> list[str]:
    """Register browser_open, browser_snapshot, browser_click and browser_fill on `registry`, limited to
    `allowed_origins` (exact `scheme://host:port`). Returns the tool names. The newest registration is the one
    `run_task` uses, and it closes the browser of the one before, so one browser runs at a time."""
    global _CURRENT
    old = _CURRENT[1]
    hands = Hands(allowed_origins)
    names = register_tools(registry, hands)
    _CURRENT = (registry, hands)
    if old is not None:
        old.close()
    return names


def current() -> tuple[ToolRegistry | None, Hands | None]:
    return _CURRENT


def close() -> None:
    """Close the browser now."""
    hands = _CURRENT[1]
    if hands is not None:
        hands.close()


async def run_task(task: dict) -> dict:
    """Run one browser task: the brain proposes each step, the adapter does it through ToolRegistry.execute()."""
    from tanishi.browser.task import run_task as _run
    return await _run(task)


__all__ = ["close", "current", "register", "run_task"]
