"""The on/off switch for the Warden guard (F01: safety on by default).

The guard (tool checks in `ToolRegistry.execute()`, spend checks before paid model calls) is ON unless the
environment explicitly turns it off. Only `TANISHI_GUARD` set to one of `0`, `false`, `off`, `no` (any case, spaces
ignored) turns it off. Unset, empty, `1`, or anything unreadable ("flase", "maybe") leaves it ON, so a typo never
fails open.

Off means off: with the guard off the Warden is not asked anything, spend checks included (decision D3).

The switch is read from `os.environ` at the moment of each check, not copied at import, so a `.env` loaded by an
entry point after its imports (the CLI, the Telegram bridge) still takes effect. Entry points that turn the guard
off from a `.env` must say so loudly at startup: `startup_warning()` gives the text.

This module is not under `tanishi/guard/` (owner-only); it only decides whether that client is used.
"""
from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import TextIO

ENV_VAR = "TANISHI_GUARD"
OFF_VALUES = frozenset({"0", "false", "off", "no"})

_REPO_ROOT = Path(__file__).resolve().parents[1]

# Set by force_off(): the guard is off for this whole process, whatever its environment says.
_forced_off: str | None = None


def force_off(reason: str) -> None:
    """Turn the guard off for this process without touching its environment.

    For a child whose parent already runs with the guard explicitly off and that cannot be given the setting through
    its environment: an Arena attempt (tanishi/arena/runner.py) gets a fixed minimal environment and mirrors its
    caller this way. There is deliberately no force_on: on is the default, and a child left alone is on."""
    global _forced_off
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError("force_off needs a reason")
    _forced_off = reason.strip()


def guard_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """True unless `TANISHI_GUARD` explicitly says off (or this process called `force_off`). Read now, from
    `environ` (default: the process env; an explicit `environ` ignores `force_off`)."""
    if environ is None and _forced_off is not None:
        return False
    env = os.environ if environ is None else environ
    value = env.get(ENV_VAR)
    if value is None:
        return True
    return str(value).strip().lower() not in OFF_VALUES


def startup_warning(environ: Mapping[str, str] | None = None) -> str | None:
    """The warning an entry point prints at startup when the guard is off, else None."""
    if guard_enabled(environ):
        return None
    env = os.environ if environ is None else environ
    why = f"forced off: {_forced_off}" if environ is None and _forced_off is not None \
        else f"{ENV_VAR}={env.get(ENV_VAR, '').strip()!r}"
    return (f"WARNING: the Warden guard is OFF ({why}). Tool calls run "
            "without a policy check and paid model calls skip the daily spend cap. Remove the setting (from the "
            "environment or .env) to turn it back on.")


def env_files(cwd: Path | None = None) -> list[Path]:
    """The `.env` files an entry point loads, highest priority first: the working directory's, then the repo's.

    The same two files `tanishi.core.TanishiConfig` reads, so the process env and the config agree."""
    here = Path.cwd() if cwd is None else cwd
    files: list[Path] = []
    for path in (here / ".env", _REPO_ROOT / ".env"):
        try:
            resolved = path.resolve()
        except OSError:
            continue
        if path.is_file() and resolved not in [f.resolve() for f in files]:
            files.append(path)
    return files


def load_env_files(cwd: Path | None = None) -> list[Path]:
    """Load the `.env` files into `os.environ` without overriding what the real environment already set.

    The working directory's file is loaded first, so it wins over the repo's. Returns the files loaded."""
    from dotenv import load_dotenv

    loaded = env_files(cwd)
    for path in loaded:
        load_dotenv(path, override=False)
    return loaded


def warn_if_off(stream: TextIO | None = None) -> str | None:
    """Print `startup_warning()` to `stream` (default stderr) when the guard is off; return what was printed."""
    warning = startup_warning()
    if warning:
        print(warning, file=sys.stderr if stream is None else stream, flush=True)
    return warning


def load_env_files_and_warn(cwd: Path | None = None) -> list[Path]:
    """What every entry point does at startup: `load_env_files()` (the working directory's `.env`, then the repo's;
    never a `.env` further up the tree), then `warn_if_off()`. Returns the files loaded."""
    loaded = load_env_files(cwd)
    warn_if_off()
    return loaded
