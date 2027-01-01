"""The LaunchAgent plist for the runner. Generated, never loaded: loading it is the owner's act.

Written by hand with html.escape: Homebrew's Python on this Mac has a broken pyexpat, so `plistlib` and `xml.*`
must not be imported anywhere the runner reaches.
"""
from __future__ import annotations

import html
import os
import subprocess
import sys
from pathlib import Path

LABEL = "com.tanishi.runner"
FORBIDDEN_DIRS = ("Documents", "Desktop", "Downloads")
CANDIDATES = ("/opt/homebrew/bin/python3.12", "/opt/homebrew/bin/python3", "/usr/local/bin/python3",
              "/usr/bin/python3")
_PROBE = ("import sqlite3,sys\nv=sqlite3.sqlite_version_info[:3]\n"
          "sys.exit(0 if v>=(3,51,3) or v in ((3,44,6),(3,50,7)) else 1)")


def repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _fixed(python: str) -> bool:
    try:
        return subprocess.run([python, "-c", _PROBE], capture_output=True, timeout=20, check=False).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def runner_python() -> str:
    """$TANISHI_RUNNER_PYTHON, else this Python if its SQLite is fixed, else the first installed one that is."""
    chosen = os.environ.get("TANISHI_RUNNER_PYTHON")
    if chosen:
        return str(Path(chosen).absolute())
    for python in (sys.executable, *CANDIDATES):
        if python and Path(python).exists() and _fixed(python):
            return str(Path(python).absolute())
    return str(Path(sys.executable).absolute())  # none is safe: the runner will refuse to start, and say so


def _s(text: str) -> str:
    return f"<string>{html.escape(text, quote=False)}</string>"


def plist_xml() -> str:
    home = Path(os.environ.get("TANISHI_HOME") or Path.home() / ".tanishi").expanduser().absolute()
    logs = home / "logs"
    env = {"TANISHI_HOME": str(home)}
    for name in ("TANISHI_CORE_STATE_DB", "TANISHI_MISSION_CAPABILITIES"):
        if os.environ.get(name):
            env[name] = os.environ[name]
    env_xml = "".join(f"\n    <key>{html.escape(k)}</key>{_s(v)}" for k, v in env.items())
    args = "".join(f"\n    {_s(a)}" for a in (runner_python(), "-m", "tanishi.runner", "run"))
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>{_s(LABEL)}
  <key>ProgramArguments</key>
  <array>{args}
  </array>
  <key>WorkingDirectory</key>{_s(str(repo_root()))}
  <key>EnvironmentVariables</key>
  <dict>{env_xml}
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <dict>
    <key>SuccessfulExit</key>
    <false/>
  </dict>
  <key>ThrottleInterval</key>
  <integer>30</integer>
  <key>StandardOutPath</key>{_s(str(logs / "runner.log"))}
  <key>StandardErrorPath</key>{_s(str(logs / "runner.err"))}
</dict>
</plist>
"""
