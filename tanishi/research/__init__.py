"""F25: she improves how she improves. Scouts read primary sources as data (scouts.py), one technology goes
through F23 (technology.py), and two versions of her research process are compared (process.py).
The contract is docs/contracts/F25.md."""
from __future__ import annotations


def __getattr__(name: str):
    if name == "tick":
        from tanishi.research.scouts import tick
        return tick
    if name == "take_through":
        from tanishi.research.technology import take_through
        return take_through
    if name == "compare_processes":
        from tanishi.research.process import compare_processes
        return compare_processes
    raise AttributeError(name)


__all__ = ["compare_processes", "take_through", "tick"]
