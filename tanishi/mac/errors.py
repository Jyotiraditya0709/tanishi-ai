"""The three errors of the Mac hands. No third-party imports: this module loads on Linux."""
from __future__ import annotations


class AxError(Exception):
    """Anything went wrong; nothing is known to have happened."""


class AxDenied(AxError):
    """Permission or policy: no Accessibility/Automation grant, or the act is refused."""


class AxUnknown(AxError):
    """The act may or may not have happened (timeout, lost reply)."""
