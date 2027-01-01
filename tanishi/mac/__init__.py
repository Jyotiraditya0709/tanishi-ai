"""Mac hands (F18): native apps through the Accessibility API (PyObjC) and AppleScript, behind the F14 contract.

Importing this package needs no PyObjC and works on Linux. See docs/contracts/F18.md.
"""
from __future__ import annotations

from typing import Any

from .backend import may_control
from .errors import AxDenied, AxError, AxUnknown

__all__ = ["AxDenied", "AxError", "AxUnknown", "may_control", "register"]


def register(registry, *, backend: Any = None) -> list[str]:
    """Register the four Mac tools through F14 and return their names.

    `backend=None` means the real PyObjC + osascript backend, created on first use."""
    from tanishi.capabilities import register_capability

    from . import tools

    holder: list[Any] = [backend]

    def get_backend() -> Any:
        if holder[0] is None:
            from .backend import PyObjCBackend
            holder[0] = PyObjCBackend()
        return holder[0]

    adapters, verifiers, cons = tools.make_adapters(get_backend), tools.make_verifiers(get_backend), tools.contracts()
    for name in tools.NAMES:
        register_capability(registry, cons[name], adapters[name], verify=verifiers[name])
    return list(tools.NAMES)
