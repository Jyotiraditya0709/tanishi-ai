"""Refuse a plan reply before any of it is stored or run (F16).

`problems()` returns one sentence per defect, or an empty list. The sentences go back to the brain as `problems`.
"""
from __future__ import annotations

from datetime import UTC, datetime
from typing import Any


def parse_ts(value: Any) -> datetime | None:
    """An ISO 8601 time as an aware datetime (a time with no offset is taken as UTC), or None if it is not one."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        t = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=UTC)


MAX_TASKS = 500  # tasks in one plan, so a runaway reply cannot fill the goal tree


def _check_spec(spec: Any, where: str, catalog: set[str], out: list[str], readonly: set[str] | None = None) -> None:
    """A done-check: a capability of the catalog that only reads (`readonly`), with an `expect` that says something."""
    if not isinstance(spec, dict):
        out.append(f"{where} must be an object with capability, args and expect")
        return
    cap = spec.get("capability")
    if not isinstance(cap, str) or not cap:
        out.append(f"{where} has no capability")
    elif cap not in catalog:
        out.append(f"{where} names capability {cap!r}, which is not in the catalog")
    elif readonly is not None and cap not in readonly:
        out.append(f"{where} names capability {cap!r}, which acts: a done-check may only read")
    if "args" in spec and not isinstance(spec["args"], dict):
        out.append(f"{where}: args must be an object")
    if not isinstance(spec.get("expect"), dict) or not spec["expect"]:
        out.append(f"{where} has no expect: say which keys of the output must have which values")


def _cyclic(graph: dict[str, set[str]]) -> bool:
    remaining = {k: {d for d in v if d in graph} for k, v in graph.items()}
    while remaining:
        free = [k for k, v in remaining.items() if not v]
        if not free:
            return True
        for k in free:
            del remaining[k]
        for v in remaining.values():
            v.difference_update(free)
    return False


def problems(reply: Any, *, mode: str, catalog: set[str], deadline: str | None, known_deps: dict[str, list[str]] | None = None,
             known_projects: set[str] | None = None, readonly: set[str] | None = None) -> list[str]:
    """Defects of a brain reply. `mode` is "plan" (a first plan) or "replan".

    `known_deps` maps the key of every task already in the plan to the keys it depends on, so a replan can name them.
    """
    out: list[str] = []
    if not isinstance(reply, dict):
        return ["the reply must be a JSON object"]
    limit = parse_ts(deadline) if deadline else None
    known = dict(known_deps or {})
    if mode == "plan":
        if "objective_check" not in reply or reply["objective_check"] in (None, {}):
            out.append("the plan has no objective_check")
        else:
            _check_spec(reply["objective_check"], "objective_check", catalog, out, readonly)
    tasks = reply.get("tasks", [])
    if not isinstance(tasks, list):
        return [*out, "tasks must be a list"]
    if mode == "plan" and not tasks:
        out.append("the plan has no tasks")
    if len(tasks) + len(known) > MAX_TASKS:
        return [*out, f"the plan would hold more than {MAX_TASKS} tasks"]
    projects = reply.get("projects") or []
    if not isinstance(projects, list):
        out.append("projects must be a list")
        projects = []
    pkeys = set(known_projects or ())
    for p in projects:
        if not isinstance(p, dict) or not isinstance(p.get("key"), str) or not p["key"]:
            out.append("every project needs a key")
            continue
        pkeys.add(p["key"])
        _deadline(p, f"project {p['key']}", limit, out)
    seen: set[str] = set()
    new_deps: dict[str, list[str]] = {}
    for i, t in enumerate(tasks):
        if not isinstance(t, dict) or not isinstance(t.get("key"), str) or not t["key"]:
            out.append(f"task number {i + 1} has no key")
            continue
        k = t["key"]
        if k in seen:
            out.append(f"task {k} appears twice")
        seen.add(k)
        if not isinstance(t.get("capability"), str) or not t["capability"]:
            out.append(f"task {k} has no capability")
        elif t["capability"] not in catalog:
            out.append(f"task {k} names capability {t['capability']!r}, which is not in the catalog")
        if "args" in t and not isinstance(t["args"], dict):
            out.append(f"task {k}: args must be an object")
        if not t.get("done_check"):
            out.append(f"task {k} has no done_check")
        else:
            _check_spec(t["done_check"], f"task {k} done_check", catalog, out, readonly)
        deps = t.get("depends_on", [])
        if not isinstance(deps, list) or not all(isinstance(d, str) for d in deps):
            out.append(f"task {k}: depends_on must be a list of keys")
            deps = []
        new_deps[k] = list(deps)
        if t.get("project") is not None and t["project"] not in pkeys:
            out.append(f"task {k} names project {t['project']!r}, which does not exist")
        _deadline(t, f"task {k}", limit, out)
    universe = {**known, **new_deps}
    for k, deps in new_deps.items():
        for d in deps:
            if d not in universe:
                out.append(f"task {k} depends on {d!r}, which does not exist")
    if _cyclic({k: set(v) for k, v in universe.items()}):
        out.append("the dependencies form a cycle")
    drops = reply.get("drop", [])
    if not isinstance(drops, list):
        out.append("drop must be a list")
    else:
        for d in drops:
            if (not isinstance(d, dict) or not isinstance(d.get("key"), str) or not d["key"]
                    or not isinstance(d.get("reason"), str) or not d["reason"].strip()):
                out.append("every drop needs a key and a reason")
    return out


def _deadline(item: dict, where: str, limit: datetime | None, out: list[str]) -> None:
    value = item.get("deadline")
    if value is None:
        return
    t = parse_ts(value)
    if t is None:
        out.append(f"{where} has a deadline that is not ISO 8601")
    elif limit is not None and t > limit:
        out.append(f"{where} has a deadline later than the objective's deadline")
