"""Page structure for the model: Playwright's AI aria snapshot, with refs that expire.

A native ref (`e3`, `f1e3`) is only unique within one document, so the same text can point at another element on the
next page. Every ref shown to the model carries the page generation: `e3v7`. A ref from an earlier generation is
refused, and nothing is clicked.
"""
from __future__ import annotations

import re

MAX_SNAPSHOT_CHARS = 20_000

_REF = re.compile(r"\[ref=([A-Za-z0-9]+)\]")
_NODE = re.compile(r"""^\s*-\s+'?([A-Za-z][\w-]*)(?:\s+"((?:[^"\\]|\\.)*)")?""")
_SHOWN = re.compile(r"^([A-Za-z0-9]+)v(\d+)$")


def parse(raw: str) -> dict[str, tuple[str, str]]:
    """native ref -> (role, accessible name), as the page showed them in this snapshot."""
    out: dict[str, tuple[str, str]] = {}
    for line in raw.splitlines():
        m = _REF.search(line)
        n = _NODE.match(line)
        if m and n:
            name = (n.group(2) or "").replace('\\"', '"').replace("\\\\", "\\")
            out[m.group(1)] = (n.group(1), name)
    return out


def mangle(raw: str, generation: int) -> str:
    """The snapshot with each ref marked with the generation, clipped to MAX_SNAPSHOT_CHARS."""
    text = _REF.sub(lambda m: f"[ref={m.group(1)}v{generation}]", raw)
    if len(text) > MAX_SNAPSHOT_CHARS:
        text = text[:MAX_SNAPSHOT_CHARS] + "\n... (snapshot clipped)"
    return text


def split_ref(shown: str) -> tuple[str, int] | None:
    """(native ref, generation) from a ref as shown to the model, or None if it is not one of ours."""
    m = _SHOWN.match(shown) if isinstance(shown, str) else None
    return (m.group(1), int(m.group(2))) if m else None
