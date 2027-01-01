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
import unicodedata
from pathlib import Path
from typing import Any

from .errors import AxDenied, AxError

APPS_FILE = "mac_apps.json"
_SETTINGS_EXACT = "com.apple.systempreferences"
_SETTINGS_PREFIXES = ("com.apple.systempreferences.", "com.apple.preference.", "com.apple.settings.")
_BUNDLE_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,200}$")
WARDEN_LABELS = ("com.tanishi.warden", "com.tanishi.killswitch")

# Words that mark a password field. `pin` and `pwd` only as words; the rest anywhere in the text.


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


_SETTINGS_KEYWORDS = ("security", "privacy", "password", "touchid", "faceid", "usersgroups", "filevault",
                      "lockscreen", "loginitems", "profiles", "passkeys", "systempreferences", "systemsettings")
_SETTINGS_IDS = (
    "com.apple.Touch-ID-Settings.extension", "com.apple.Users-Groups-Settings.extension",
    "com.apple.settings.PrivacySecurity.extension", "com.apple.preference.security",
    "com.apple.Passwords-Settings.extension", "com.apple.Lock-Screen-Settings.extension",
    "com.apple.LoginItems-Settings.extension", "com.apple.Profiles-Settings.extension",
    "com.apple.FileVault-Settings.extension", "com.apple.Security-Settings.extension",
    "com.apple.Privacy-Settings.extension", "com.apple.Face-ID-Settings.extension")


def _squash(text: str) -> str:
    return "".join(ch for ch in _normalise(text) if ch.isalnum())


def is_settings(bundle_id: str) -> bool:
    """System Settings and its panes: the app, the pane extensions, and anything that names a security or privacy
    pane (normalised, so `Touch-ID`, `TouchID` and `touch_id` are one)."""
    b = bundle_id.lower()
    if b == _SETTINGS_EXACT or b.startswith(_SETTINGS_PREFIXES):
        return True
    sq = _squash(bundle_id)
    if sq in {_squash(i) for i in _SETTINGS_IDS} or sq.endswith("settingsextension"):
        return True
    return any(k in sq for k in _SETTINGS_KEYWORDS)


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


def command_line(pid: int) -> list[str] | None:
    """The arguments of a process, from ps. Read only. None when it cannot be told (fail closed)."""
    ps = _tool("ps")
    if ps is None or not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    out = _run([ps, "-ww", "-o", "command=", "-p", str(pid)]).split()
    return out or None


_PY_FLAGS = re.compile(r"^-[A-Za-z0-9]*?m(.*)$")
_ARG_FLAGS = set("cWXQ")


def runs_warden_module(argv: list[str]) -> bool:
    """True when the command line makes Python run the module `warden` or `warden.<name>`: `-m warden`, `-mwarden`,
    `-Bm warden`, `-Bmwarden`, flags before or after others."""
    def is_warden(mod: str) -> bool:
        mod = mod.strip("\"'")
        return mod == "warden" or mod.startswith("warden.")
    for i, tok in enumerate(argv):
        if not tok.startswith("-") or tok.startswith("--"):
            continue
        for j, ch in enumerate(tok[1:], start=1):
            if ch == "m":
                rest = tok[j + 1:]
                mod = rest if rest else (argv[i + 1] if i + 1 < len(argv) else "")
                if is_warden(mod):
                    return True
                break
            if ch in _ARG_FLAGS:
                break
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
    """True when the process is the Warden, or cannot be identified (fail closed)."""
    argv = command_line(pid)
    if argv is None or runs_warden_module(argv):
        return True
    return pid in launchd_pids()


# ---------------------------------------------------------------- password fields

_PW_TERMS = ("password", "passcode", "passphrase", "passwort", "passwd", "kennwort", "contrasena", "contraseña",
             "motdepasse", "motpasse", "パスワード", "暗証番号", "पासवर्ड", "пароль", "密码", "密碼", "비밀번호")
_PW_TOKENS = {"pin", "pwd", "mdp"}
_CAMEL = re.compile(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])|(?<=[A-Za-z])(?=[0-9])|(?<=[0-9])(?=[A-Za-z])")


def _normalise(text: str) -> str:
    """NFKC, with zero-width, soft-hyphen and other format characters removed."""
    t = unicodedata.normalize("NFKC", text)
    return "".join(ch for ch in t if unicodedata.category(ch) != "Cf")


def _texts_flag(*texts: Any) -> bool:
    for t in texts:
        if t is None:
            continue
        s = _normalise(t if isinstance(t, str) else str(t))
        folded = s.casefold()
        squashed = "".join(ch for ch in folded if ch.isalnum())
        if any(w in folded or w in squashed for w in _PW_TERMS):
            return True
        plain = unicodedata.normalize("NFKD", folded)
        plain = "".join(ch for ch in plain if not unicodedata.combining(ch))
        if "contrasena" in plain:
            return True
        spaced = _CAMEL.sub(" ", s)
        tokens = re.split(r"[^\w]+|_+", spaced)
        if any(tok.casefold() in _PW_TOKENS for tok in tokens if tok):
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


def _flags_without_values(be, el) -> bool:
    """Whether a control is (or may be) a password field, from its role, subrole and text attributes only.
    Reads no `AXValue`. Fails closed on an unreadable role or subrole."""
    try:
        role = be.get(el, "AXRole")
        sub = be.get(el, "AXSubrole")
    except AxDenied:
        raise
    except AxError:
        return True
    if role == "AXSecureTextField" or sub == "AXSecureTextField":
        return True
    return _texts_flag(*[_safe_get(be, el, a) for a in ("AXTitle", "AXDescription", "AXPlaceholderValue", "AXHelp",
                                                        "AXIdentifier")])


def is_password(be, el) -> bool:
    """Whether a control is (or may be) a password field. Reads no `AXValue` of `el`. A related label element is
    fully classified without values first, and only a label that is not itself a password field has its caption read.
    Raises AxDenied when the app is not trusted."""
    if _flags_without_values(be, el):
        return True
    label = _safe_get(be, el, "AXTitleUIElement")
    if label is not None and not isinstance(label, (str, int, float, bool)):
        if _flags_without_values(be, label):
            return True
        # the label is a static text: its value is its caption, not a secret
        if _texts_flag(_safe_get(be, label, "AXValue")):
            return True
    return False
