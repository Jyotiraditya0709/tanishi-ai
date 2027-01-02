"""The launchd job definition for the scouts. Generated, never loaded: `launchctl bootstrap` is the owner's step."""
from __future__ import annotations

import plistlib
import sys
from pathlib import Path

LABEL = "com.tanishi.research-scouts"
START_INTERVAL_S = 3600
SHIPPED = Path(__file__).with_name(f"{LABEL}.plist")


def definition(python: str = "/usr/bin/env python3", *, repo: Path | None = None, home: Path | None = None) -> dict:
    args = [*python.split(" ")] if python == "/usr/bin/env python3" else [python]
    d: dict = {
        "Label": LABEL,
        "ProgramArguments": [*args, "-m", "tanishi.research", "tick"],
        "StartInterval": START_INTERVAL_S,
        "RunAtLoad": False,
        "ProcessType": "Background",
        "LowPriorityIO": True,
        "Nice": 10,
        "StandardOutPath": "/tmp/tanishi-research-scouts.out.log",
        "StandardErrorPath": "/tmp/tanishi-research-scouts.err.log",
    }
    env: dict[str, str] = {}
    if repo is not None:
        d["WorkingDirectory"] = str(repo)
        env["PYTHONPATH"] = str(repo)
    if home is not None:
        env["TANISHI_KILL_FILE"] = str(home / "KILL")
    if env:
        d["EnvironmentVariables"] = env
    return d


def write(out: Path | None = None, *, python: str = sys.executable) -> Path:
    """Write the definition for this checkout and this Python to `out` (default: ~/Library/LaunchAgents)."""
    repo = Path(__file__).resolve().parents[2]
    home = Path.home() / ".tanishi"
    target = out or Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(plistlib.dumps(definition(python, repo=repo, home=home)))
    return target
