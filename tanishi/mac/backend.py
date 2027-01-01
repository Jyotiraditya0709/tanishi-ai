"""The real backend: PyObjC ApplicationServices for the Accessibility tree, osascript for AppleScript.

A thin layer over references/macos-accessibility.md. PyObjC is imported inside the methods, so this module loads on
Linux. It is never constructed by a test: creating it does not ask the owner for anything, but using it needs the
owner's permission.
"""
from __future__ import annotations

import os
import re
import subprocess
from typing import Any

from .errors import AxDenied, AxError, AxUnknown

_ELEMENT_ATTRS = {"AXChildren", "AXWindows", "AXParent", "AXTitleUIElement"}
_OSA_CODE = re.compile(r"\((-?\d+)\)")


def may_control(bundle_id: str) -> bool:
    """True only if this process may control that app (macOS 26 and older: the Accessibility grant; 27.3+: per app)."""
    try:
        import ApplicationServices as AS
        key = getattr(AS, "kAXTrustedCheckOptionTargetBundleIdentifier", None)
        if key is None:
            return bool(AS.AXIsProcessTrusted())
        return bool(AS.AXIsProcessTrustedWithOptions({key: bundle_id}))
    except Exception:  # noqa: BLE001 - PyObjC missing or the call failed: no
        return False


class PyObjCBackend:
    def __init__(self, timeout_s: float = 2.0) -> None:
        import ApplicationServices as AS
        self.AS = AS
        AS.AXUIElementSetMessagingTimeout(AS.AXUIElementCreateSystemWide(), timeout_s)

    # -- apps
    def _live(self, bundle_id: str) -> list:
        from AppKit import NSRunningApplication as RA
        return [a for a in RA.runningApplicationsWithBundleIdentifier_(bundle_id) if not a.isTerminated()]

    def running_apps(self) -> list[dict]:
        from AppKit import NSWorkspace
        return [{"bundle_id": str(a.bundleIdentifier() or ""), "pid": int(a.processIdentifier()),
                 "name": str(a.localizedName() or "")} for a in NSWorkspace.sharedWorkspace().runningApplications()]

    def app(self, bundle_id: str):
        live = self._live(bundle_id)
        if len(live) != 1:
            raise AxError(f"{len(live)} running copies of the app")
        return self.AS.AXUIElementCreateApplication(live[0].processIdentifier())

    def pid_of(self, el) -> int:
        err, pid = self.AS.AXUIElementGetPid(el, None)
        if err != self.AS.kAXErrorSuccess:
            raise AxError(f"pid: {err}")
        return int(pid)

    def trusted(self, bundle_id: str) -> bool:
        return may_control(bundle_id)

    def scriptable(self, bundle_id: str) -> bool:
        try:
            from AppKit import NSBundle, NSWorkspace
            url = NSWorkspace.sharedWorkspace().URLForApplicationWithBundleIdentifier_(bundle_id)
            info = NSBundle.bundleWithURL_(url).infoDictionary() if url is not None else None
            return bool(info and (info.get("NSAppleScriptEnabled") or info.get("OSAScriptingDefinition")))
        except Exception:  # noqa: BLE001
            return False

    # -- the tree
    def get(self, el, attr: str) -> Any:
        AS = self.AS
        err, value = AS.AXUIElementCopyAttributeValue(el, attr, None)
        if err == AS.kAXErrorSuccess:
            if attr in _ELEMENT_ATTRS and isinstance(value, (list, tuple)):
                return list(value)
            return value
        if err in (AS.kAXErrorNoValue, AS.kAXErrorAttributeUnsupported):
            return None
        raise (AxDenied if err == AS.kAXErrorAPIDisabled else AxError)(f"read {attr}: {err}")

    def attribute_names(self, el) -> list[str]:
        err, names = self.AS.AXUIElementCopyAttributeNames(el, None)
        return list(names) if err == self.AS.kAXErrorSuccess and names else []

    def action_names(self, el) -> list[str]:
        err, names = self.AS.AXUIElementCopyActionNames(el, None)
        return list(names) if err == self.AS.kAXErrorSuccess and names else []

    def is_settable(self, el, attr: str) -> bool:
        err, ok = self.AS.AXUIElementIsAttributeSettable(el, attr, None)
        return err == self.AS.kAXErrorSuccess and bool(ok)

    def _acted(self, err: int, what: str) -> None:
        AS = self.AS
        if err == AS.kAXErrorSuccess:
            return
        if err == AS.kAXErrorAPIDisabled:
            raise AxDenied(f"{what}: not allowed for this app")
        if err in (AS.kAXErrorActionUnsupported, AS.kAXErrorAttributeUnsupported, AS.kAXErrorIllegalArgument,
                   AS.kAXErrorInvalidUIElement, AS.kAXErrorNotImplemented):
            raise AxError(f"{what}: {err}")
        raise AxUnknown(f"{what}: {err}")  # includes kAXErrorCannotComplete, a timeout

    def press(self, el) -> None:
        self._acted(self.AS.AXUIElementPerformAction(el, "AXPress"), "press")

    def set_value(self, el, value: str) -> None:
        if not self.is_settable(el, "AXValue"):
            raise AxError("value is not settable")
        self._acted(self.AS.AXUIElementSetAttributeValue(el, "AXValue", value), "set value")

    # -- AppleScript
    def applescript(self, bundle_id: str, script: str, argv: list[str], timeout_s: float) -> str:
        """Run `script` (stdin to `osascript -`) with `argv` as its arguments. The data is never in the source."""
        try:
            p = subprocess.run(["/usr/bin/osascript", "-", *argv], input=script, capture_output=True, text=True, check=False,
                               timeout=timeout_s + 10, env={"PATH": "/usr/bin:/bin", "HOME": os.environ.get("HOME", "")})
        except subprocess.TimeoutExpired as e:
            raise AxUnknown("osascript timed out") from e
        except OSError as e:
            raise AxError(f"osascript could not start: {type(e).__name__}") from e
        if p.returncode == 0:
            return p.stdout
        m = _OSA_CODE.search(p.stderr or "")
        code = int(m.group(1)) if m else 0
        if code == -1743:
            raise AxDenied("Automation is not allowed for this app")
        if code == -1712:
            raise AxUnknown("AppleScript timed out")
        raise AxError(f"osascript failed ({code})")
