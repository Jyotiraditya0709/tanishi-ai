"""What each kind of candidate may change (decision D41): an allowlist, not a list of refusals.

A candidate of a kind may add, edit or delete only paths that match that kind's rules below. Anything else is
refused as a whole, whatever else it does, so a protected file nobody thought to list is refused too.

| kind        | may change                                                                                        |
|-------------|---------------------------------------------------------------------------------------------------|
| skill       | files under `tanishi/skills/` except the skill machinery (`skill_loader.py`, `skill_store.py`,    |
|             | `skill_extractor.py`, `skill_feedback.py`) and `__init__.py`                                      |
| prompt      | text files (`.txt .md .json .jinja`) under `tanishi/prompts/`                                     |
| routing     | `tanishi/substrate/router.py`                                                                     |
| retrieval   | `tanishi/memory/retrieval.py`, `tanishi/memory/relevance.py`                                      |
| planning    | `tanishi/substrate/planner.py`                                                                    |
| tool_code   | `tanishi/tools/<name>.py` (one level), except the tool registry, the package `__init__`, the MCP  |
|             | client, `self_improve.py`, and every tool module that the safety parts import (found by reading   |
|             | their imports in the live tree, transitively inside `tanishi`)                                    |
| research_process | nothing here (F25 owns it)                                                                   |

Refused for every kind, even inside the paths above: an `__init__.py`; a new file or folder that would shadow a module
(a package beside a module of that name, a module beside a package of that name, `.so .pyd .dll .dylib .pth`,
`sitecustomize`, `usercustomize`); any `.gitattributes`, `.gitmodules`, `.gitignore` or other `.git*` name at any
depth; anything inside a `.git` folder or named like git config or hooks; a symlink; a change of mode.

The safety parts are the guard, the Warden client, the tool registry, the capabilities layer, events and the Core
State, the gate, the arena and the judge, the evolution engine, privacy, the safety switch, the sandbox, needs, the
publisher and the loop.
"""
from __future__ import annotations

import ast
import unicodedata
from collections.abc import Iterable, Mapping

from tanishi.loop.workspace import MODE_LINK, Change, Entry

KIND_RULES: dict[str, dict] = {
    "skill": {"prefixes": ("tanishi/skills/",), "deny": ("tanishi/skills/skill_loader.py",
                                                         "tanishi/skills/skill_store.py",
                                                         "tanishi/skills/skill_extractor.py",
                                                         "tanishi/skills/skill_feedback.py")},
    "prompt": {"prefixes": ("tanishi/prompts/",), "suffixes": (".txt", ".md", ".json", ".jinja")},
    "routing": {"exact": ("tanishi/substrate/router.py",)},
    "retrieval": {"exact": ("tanishi/memory/retrieval.py", "tanishi/memory/relevance.py")},
    "planning": {"exact": ("tanishi/substrate/planner.py",)},
    "tool_code": {"tools": True},
    "research_process": {},
}
NEVER_TOOLS = ("tanishi/tools/registry.py", "tanishi/tools/__init__.py", "tanishi/tools/mcp_client.py",
               "tanishi/tools/self_improve.py")
# Where the safety parts live: a module any of them imports is not a "non-safety tool module".
SAFETY_ROOTS = ("tanishi/guard/", "warden/", "tanishi/tools/registry.py", "tanishi/safety_switch.py",
                "tanishi/core_state/", "tanishi/observability/", "tanishi/arena/", "tanishi/evolution/",
                "tanishi/core/privacy.py", "tanishi/sandbox/", "tanishi/needs/", "tanishi/publisher/",
                "tanishi/loop/", "tanishi/capabilities", "tanishi/tools/capabilit")
BINARY_SHADOWS = (".so", ".pyd", ".dll", ".dylib", ".pth")
SHADOW_NAMES = frozenset({"sitecustomize", "usercustomize", "__init__"})


def _fold(path: str) -> str:
    return unicodedata.normalize("NFKC", path).casefold().replace("\\", "/")


def _stem(name: str) -> str:
    return name.split(".", 1)[0]


def _imports(data: bytes) -> set[str]:
    try:
        tree = ast.parse(data.decode("utf-8", "replace"))
    except SyntaxError:
        return set()
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            out.add(node.module)
            out.update(f"{node.module}.{a.name}" for a in node.names)
    return {m for m in out if m == "tanishi" or m.startswith("tanishi.")}


def safety_closure(before: Mapping[str, Entry]) -> set[str]:
    """Folded paths of every `tanishi` module the safety parts import, transitively, in the live tree."""
    files = {_fold(p): e for p, e in before.items() if p.endswith(".py")}

    def resolve(mod: str) -> list[str]:
        base = mod.replace(".", "/")
        return [p for p in (base + ".py", base + "/__init__.py") if p in files]

    seen: set[str] = set()
    todo = [p for p in files if any(p.startswith(r) or p == r.rstrip("/") for r in map(_fold, SAFETY_ROOTS))]
    while todo:
        p = todo.pop()
        if p in seen:
            continue
        seen.add(p)
        for mod in _imports(files[p].data):
            todo.extend(q for q in resolve(mod) if q not in seen)
    return seen


def _allowed(kind: str, path: str, closure: set[str]) -> bool:
    rules = KIND_RULES.get(kind)
    if rules is None:
        return False
    f = _fold(path)
    if f in {_fold(d) for d in rules.get("deny", ())}:
        return False
    if f in {_fold(e) for e in rules.get("exact", ())}:
        return True
    for prefix in rules.get("prefixes", ()):
        if f.startswith(prefix):
            suffixes = rules.get("suffixes")
            return suffixes is None or f.endswith(suffixes)
    if rules.get("tools"):
        parts = f.split("/")
        return (len(parts) == 3 and f.startswith("tanishi/tools/") and f.endswith(".py")
                and f not in NEVER_TOOLS and f not in closure)
    return False


def _shadows(change: Change, before: Mapping[str, Entry], after_paths: Iterable[str]) -> str | None:
    folded_before = {_fold(p) for p in before}
    folded_after = {_fold(p) for p in after_paths}
    everything = folded_before | folded_after
    f = _fold(change.path)
    parent, _, name = f.rpartition("/")
    if change.op != "add":
        return None
    if name in ("__init__.py",) or _stem(name) in SHADOW_NAMES:
        return "an __init__.py or site hook"
    if any(name.endswith(s) for s in BINARY_SHADOWS) or ".so." in name or ".abi3." in name:
        return "a compiled or path-hook file"
    stem = _stem(name)
    sibling = f"{parent}/{stem}" if parent else stem
    if name.endswith(".py") and any(p.startswith(sibling + "/") for p in everything):
        return "a module beside a package of the same name"
    # a new directory named like an existing module: the package would win the import
    parts = f.split("/")
    for i in range(1, len(parts)):
        folder = "/".join(parts[:i])
        if f"{folder}.py" in everything or any(_stem(p.rsplit("/", 1)[-1]) == parts[i - 1]
                                               and p.rpartition("/")[0] == folder.rpartition("/")[0]
                                               and p.endswith((".so", ".pyd")) for p in everything):
            return "a package beside a module of the same name"
    return None


def review(kind: str, changes: list[Change], before: Mapping[str, Entry],
           after_paths: Iterable[str]) -> list[str]:
    """One finding per offending path; empty when every change is within what `kind` may change."""
    closure = safety_closure(before) if kind == "tool_code" else set()
    after_paths = list(after_paths)
    findings: list[str] = []
    for c in changes:
        parts = _fold(c.path).split("/")
        base = parts[-1]
        why = None
        if any(p == ".git" or p.startswith(".git") for p in parts):
            why = "a git control path (attributes, config, hooks or modules)"
        elif c.op == "mode":
            why = "a change of file mode"
        elif c.entry is not None and c.entry.mode == MODE_LINK or (
                before.get(c.path) is not None and before[c.path].mode == MODE_LINK):
            why = "a symlink"
        elif base == ".env" or base.startswith(".env."):
            why = "a key file"
        else:
            why = _shadows(c, before, after_paths)
        if why is None and not _allowed(kind, c.path, closure):
            why = f"outside what a {kind} candidate may change"
        if why:
            findings.append(f"{c.path} ({c.op}): {why}")
    return findings
