"""F02 exam gaps: regression tests proving build/checks/f02.py fails implementations the breaker showed it passed.

Copied unchanged from tests/breaks/test_f02_breaks.py on agent/break/f02 (decision D12): only the functions below and
the imports they need.
"""
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
PROBE = "import asyncio, sys\nfrom tanishi.tools.windows_auto import kill_process\nasyncio.run(kill_process(sys.argv[1]))"


# ---------------------------------------------------------------- the check: an injectable implementation passes it

NAIVE = '''

# Injectable on purpose: model text pasted inside single quotes of a shell command line.
async def kill_process(name: str) -> str:
    proc = await asyncio.create_subprocess_shell(f"pkill -f '{name}'")
    code = await proc.wait()
    return f"Killed {name}" if code == 0 else ToolFailure(f"Kill error: no process matched {name!r} ({code})")


async def set_clipboard(text: str) -> str:
    proc = await asyncio.create_subprocess_shell(f"printf '%s' '{text}' | pbcopy")
    code = await proc.wait()
    return f"Copied ({len(text)} chars)" if code == 0 else ToolFailure(f"Clipboard error: exit code {code}")
'''


@pytest.mark.skipif(os.name == "nt" or shutil.which("pkill") is None, reason="the check's POSIX path")
def test_the_f02_check_fails_an_implementation_that_a_single_quote_can_inject(tmp_path):
    """The check's injection payloads only use double quotes ("$(...)" and "; cmd; echo "). A kill_process and a
    set_clipboard that paste model text inside single quotes pass all 18 sub-checks, yet
    kill_process("x'; touch /tmp/p; echo '") runs touch. The check must use a single-quote (and backtick,
    newline) payload too."""
    repo = tmp_path / "repo"
    shutil.copytree(ROOT / "tanishi", repo / "tanishi", ignore=shutil.ignore_patterns("__pycache__"))
    (repo / "build" / "checks").mkdir(parents=True)
    shutil.copy2(ROOT / "build" / "checks" / "f02.py", repo / "build" / "checks" / "f02.py")
    target = repo / "tanishi" / "tools" / "windows_auto.py"
    target.write_text(target.read_text(encoding="utf-8") + NAIVE, encoding="utf-8")

    # The naive version really is injectable.
    pwned = tmp_path / "pwned"
    # Lead, decision D15: "[f]02_..." is a pkill -f pattern that cannot match its own text. On Linux, procps pkill
    # does not skip its parent shell, so a plain name killed the shell before the injected touch ran.
    probe = subprocess.run(
        [sys.executable, "-c", PROBE, f"[f]02_nomatch_{uuid.uuid4().hex}'; touch {pwned}; echo '"],
        cwd=repo, env={**os.environ, "PYTHONPATH": str(repo)}, capture_output=True, timeout=60, check=False)
    assert pwned.exists(), f"the planted implementation did not inject: {probe.stderr[-300:]!r}"

    check = subprocess.run([sys.executable, str(repo / "build" / "checks" / "f02.py")], cwd=repo,
                           capture_output=True, text=True, timeout=400, check=False)
    assert check.returncode != 0, ("the F02 check passed an implementation that a single quote injects:\n"
                                   + check.stdout[-1500:])
