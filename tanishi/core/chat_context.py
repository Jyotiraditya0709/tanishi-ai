"""
Extra context passed into TanishiBrain.think — keep CLI, HTTP /chat, and /ws aligned.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Optional

if TYPE_CHECKING:
    from tanishi.memory.manager import MemoryManager
    from tanishi.tools.registry import ToolRegistry

logger = logging.getLogger(__name__)

# How many saved facts go with one message. Enough that the right one is there when several share a word with the
# message; few enough that the prompt stays small.
SAVED_FACTS_LIMIT = 8

SAVED_FACTS_HEADER = "## FACTS THE USER TOLD ME (saved with /remember)"
SAVED_FACTS_RULE = (
    "These are the user's own words, saved earlier. When the message asks about one of them, answer from it and "
    "use its exact name or value. Trust them over a guess. If none of them answers the question, say you do not "
    "know instead of inventing an answer."
)


def saved_facts_context(memory: MemoryManager | None, query: str, limit: int = SAVED_FACTS_LIMIT) -> str:
    """The saved facts that bear on `query`, as a prompt block, or "" when there are none.

    Memory is help, not a requirement: a store that cannot be read gives no block, never a failed chat."""
    if memory is None or not (query or "").strip():
        return ""
    try:
        facts = memory.relevant(query, limit=limit)
    except Exception as e:  # noqa: BLE001 - never log the facts: they are the user's own text
        logger.warning("could not read saved facts for this message: %s", type(e).__name__)
        return ""
    lines = [f"- {m.content.strip()}" for m in facts if (m.content or "").strip()]
    if not lines:
        return ""
    return "\n".join([SAVED_FACTS_HEADER, SAVED_FACTS_RULE, *lines])


def chat_extra_context(memory: Optional["MemoryManager"], tool_registry: Optional["ToolRegistry"]) -> str:
    """The tool nudge for every chat turn (CLI, HTTP /chat, /ws).

    Personal memory is not in it (D24, D26): core memory, the dream-cycle memories and the saved facts relevant to
    each message are added by the brain itself (`TanishiBrain._system_prompt`), and only to a prompt for a model on
    this machine. `memory` is kept for the old signature."""
    n = len(tool_registry.tools) if tool_registry else 0
    return (
        f"\n\nYou have {n} tools available. Use them proactively when they'd help answer the question — "
        "especially web_search for current information and scan_github_trending for finding new tools."
    )
