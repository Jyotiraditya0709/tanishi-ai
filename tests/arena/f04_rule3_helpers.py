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


def fresh(modname: str):
    """A new copy of a module, executed now, inside the calling test, and not put in sys.modules.

    The F09 mutation harness credits a test with a module-level line (a signature, a default, a constant, a decorator)
    only if that line runs while the test runs. The real module is imported once, at collection, so a test that wants
    to judge those lines runs the module's source again and looks at the copy. Call it inside a test, never at import.
    """
    import importlib.util

    spec = importlib.util.find_spec(modname)
    assert spec is not None and spec.loader is not None, modname
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod
