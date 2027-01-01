"""What the Mac hands refuse, decided before anything is read or acted on (docs/contracts/F18.md, Policy).

Every function here reads only process information and the backend's non-value attributes. None of them reads the
`AXValue` of a control, and none signals or connects to another process.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from .errors import AxDenied, AxError

APPS_FILE = "mac_apps.json"
_SETTINGS_EXACT = "com.apple.systempreferences"
_SETTINGS_PREFIXES = ("com.apple.systempreferences.", "com.apple.preference.", "com.apple.settings.")
_BUNDLE_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,200}$")
WARDEN_LABELS = ("com.tanishi.warden", "com.tanishi.killswitch")

# Words that mark a password field. `pin` and `pwd` only as words; the rest anywhere in the text.
_PW_SUBSTRINGS = ("password", "passcode", "passphrase", "passwort", "passwd")
_PW_WORDS = re.compile(r"(?<![A-Za-z])(?:pin|pwd)(?![A-Za-z])|(?<=[a-z])PIN(?![a-z])", re.IGNORECASE)
_PW_CAMEL = re.compile(r"(?<=[a-z])(?:PIN|PWD)(?![a-z])")


class Refused(Exception):
    """A policy refusal. `kind` is a ToolFailure kind."""

    def __init__(self, message: str, kind: str = "denied") -> None:
        super().__init__(message)
        self.kind = kind


# ---------------------------------------------------------------- the owner's list and System Settings


def _home() -> Path:
    return Path(os.environ.get("TANISHI_HOME") or (Path.home() / ".tanishi"))


def listed_apps() -> set[str]:
    """The owner's apps, lower-cased. Read at every call. Missing, unreadable or malformed means none."""
    try:
        data = json.loads((_home() / APPS_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    apps = data.get("apps") if isinstance(data, dict) else None
    if not isinstance(apps, list):
        return set()
    return {a.lower() for a in apps if isinstance(a, str) and a}


def is_settings(bundle_id: str) -> bool:
    b = bundle_id.lower()
    return b == _SETTINGS_EXACT or b.startswith(_SETTINGS_PREFIXES)


def check_bundle(bundle_id: Any) -> str:
    """Refuse anything that is not a plain bundle id string; refuse System Settings and unlisted apps."""
    if not isinstance(bundle_id, str) or not bundle_id or not _BUNDLE_OK.match(bundle_id):
        raise Refused("app must be a bundle id", "invalid_args")
    if is_settings(bundle_id):
        raise Refused("System Settings is refused by policy")
    if bundle_id.lower() not in listed_apps():
        raise Refused("that app is not in the owner's list")
    return bundle_id


# ---------------------------------------------------------------- the Warden's process


def _tool(name: str) -> str | None:
    for d in ("/bin", "/usr/bin", "/usr/sbin", "/sbin"):
        p = os.path.join(d, name)
        if os.path.exists(p):
            return p
    return shutil.which(name)


def _run(argv: list[str]) -> str:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=5, check=False, stdin=subprocess.DEVNULL,
                           env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "C"})
    except (OSError, subprocess.SubprocessError):
        return ""
    return p.stdout if p.returncode == 0 else ""


def command_line(pid: int) -> list[str]:
    """The arguments of a process, from ps. Read only."""
    ps = _tool("ps")
    if ps is None or not isinstance(pid, int) or pid <= 0:
        return []
    return _run([ps, "-ww", "-o", "command=", "-p", str(pid)]).split()


def runs_warden_module(argv: list[str]) -> bool:
    """True when the command line runs the Python module `warden` or `warden.<name>`."""
    def is_warden(mod: str) -> bool:
        return mod == "warden" or mod.startswith("warden.")
    for i, tok in enumerate(argv):
        if tok == "-m" and i + 1 < len(argv) and is_warden(argv[i + 1]):
            return True
        if tok.startswith("-m") and len(tok) > 2 and not tok.startswith("--") and is_warden(tok[2:]):
            return True
        # options that may be combined with m, e.g. -Bm warden or -um warden
        if re.fullmatch(r"-[A-Za-z]*m", tok) and i + 1 < len(argv) and is_warden(argv[i + 1]):
            return True
    return False


def launchd_pids() -> set[int]:
    """The pids launchd reports for the Warden's labels. Empty where launchctl does not exist."""
    lc = _tool("launchctl")
    if lc is None:
        return set()
    uid = os.getuid()
    out: set[int] = set()
    for label in WARDEN_LABELS:
        for argv in ([lc, "list", label], [lc, "print", f"gui/{uid}/{label}"], [lc, "print", f"system/{label}"]):
            text = _run(argv)
            for m in re.finditer(r'"PID"\s*=\s*(\d+)|\bpid\s*=\s*(\d+)', text):
                out.add(int(m.group(1) or m.group(2)))
    return out


def is_warden_pid(pid: int) -> bool:
    if runs_warden_module(command_line(pid)):
        return True
    return pid in launchd_pids()


# ---------------------------------------------------------------- password fields


def _texts_flag(*texts: Any) -> bool:
    for t in texts:
        if t is None:
            continue
        s = t if isinstance(t, str) else str(t)
        low = s.lower()
        if any(w in low for w in _PW_SUBSTRINGS) or _PW_WORDS.search(s) or _PW_CAMEL.search(s):
            return True
    return False


def name_looks_secret(name: str) -> bool:
    return _texts_flag(name)


def _safe_get(be, el, attr: str) -> Any:
    try:
        return be.get(el, attr)
    except AxDenied:
        raise
    except AxError:
        return None


def is_password(be, el) -> bool:
    """Whether a control is (or may be) a password field. Reads no `AXValue` of `el`.

    Fails closed: an unreadable role or subrole is a password field. Raises AxDenied when the app is not trusted.
    """
    try:
        role = be.get(el, "AXRole")
        sub = be.get(el, "AXSubrole")
    except AxDenied:
        raise
    except AxError:
        return True
    if role == "AXSecureTextField" or sub == "AXSecureTextField":
        return True
    flags = [_safe_get(be, el, a) for a in ("AXTitle", "AXDescription", "AXPlaceholderValue", "AXHelp",
                                            "AXIdentifier")]
    if _texts_flag(*flags):
        return True
    label = _safe_get(be, el, "AXTitleUIElement")
    if label is not None and not isinstance(label, (str, int, float, bool)):
        try:
            lrole, lsub = be.get(label, "AXRole"), be.get(label, "AXSubrole")
        except AxDenied:
            raise
        except AxError:
            return True
        if lrole == "AXSecureTextField" or lsub == "AXSecureTextField":
            return True
        if _texts_flag(_safe_get(be, label, "AXTitle")):
            return True
        # the label is a static text: its value is its caption, not a secret
        if _texts_flag(_safe_get(be, label, "AXValue")):
            return True
    return False
