"""Shared by the F04 rule-3 strengthener tests: resolve every annotation a module defines."""
from __future__ import annotations

import inspect
import typing


def functions_of(mod):
    """Every function, class and method that `mod` itself defines (not what it imports)."""
    for obj in vars(mod).values():
        if getattr(obj, "__module__", None) != mod.__name__:
            continue
        if inspect.isfunction(obj):
            yield obj
        elif inspect.isclass(obj):
            yield obj
            for member in vars(obj).values():
                fn = member.fget if isinstance(member, property) else member
                if inspect.isfunction(fn):
                    yield fn


def resolve_all(mod, localns=None) -> int:
    """Resolve the annotations of everything `mod` defines; a corrupted one (`str & None`) raises. Returns how many."""
    seen = 0
    for obj in functions_of(mod):
        typing.get_type_hints(obj, localns=dict(localns) if localns else None)
        seen += 1
    return seen
