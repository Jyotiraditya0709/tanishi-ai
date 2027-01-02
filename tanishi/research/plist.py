"""The launchd job definition for the scouts. Generated, never loaded: `launchctl bootstrap` is the owner's step.

Like F19's job, it names an absolute interpreter (never `python3` from launchd's PATH), sets PYTHONPATH and a working
directory, and sets `TANISHI_KILL_FILE`: `scouts.killed()` reads only that variable, so a job without it ignores the
stop. The shipped file uses `/Users/OWNER/...` placeholders; `python -m tanishi.research plist` writes the real one.
"""
from __future__ import annotations

import plistlib
import sys
from pathlib import Path

LABEL = "com.tanishi.research-scouts"
START_INTERVAL_S = 3600
SHIPPED = Path(__file__).with_name(f"{LABEL}.plist")
PLACEHOLDER_HOME = Path("/Users/OWNER")


def definition(python: str = "/opt/homebrew/bin/python3.12", *, repo: Path | None = None,
               home: Path | None = None) -> dict:
    if not python.startswith("/"):
        raise ValueError("the job needs an absolute interpreter, not a name found on launchd's PATH")
    owner = home or PLACEHOLDER_HOME
    repo = repo or owner / "Personal" / "tanishi-ai"
    return {
        "Label": LABEL,
        "ProgramArguments": [python, "-m", "tanishi.research", "tick"],
        "WorkingDirectory": str(repo),
        "EnvironmentVariables": {"PYTHONPATH": str(repo), "TANISHI_KILL_FILE": str(owner / ".tanishi" / "KILL")},
        "StartInterval": START_INTERVAL_S,
        "RunAtLoad": False,
        "ProcessType": "Background",
        "LowPriorityIO": True,
        "Nice": 10,
        "StandardOutPath": str(owner / ".tanishi" / "logs" / "research-scouts.out.log"),
        "StandardErrorPath": str(owner / ".tanishi" / "logs" / "research-scouts.err.log"),
    }


def write(out: Path | None = None, *, python: str = sys.executable) -> Path:
    """Write the definition for this checkout and this Python to `out` (default: ~/Library/LaunchAgents)."""
    repo = Path(__file__).resolve().parents[2]
    target = out or Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(plistlib.dumps(definition(python, repo=repo, home=Path.home())))
    return target
