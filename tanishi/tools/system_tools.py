"""
Tanishi System Tools — Control the machine.

Execute shell commands, get system info, manage processes.
High-risk operations require explicit approval.
"""

import os
import shlex
import sys
import json
import platform
import subprocess
import asyncio
from datetime import datetime
from pathlib import Path

from tanishi.tools.registry import ToolDefinition, ToolFailure


# Programs whose exit code 1 is an answer, not an error: grep and rg found no match, diff found a difference.
# Their real errors (missing file, permission denied, bad pattern) exit 2 or higher.
_EXIT_1_IS_AN_ANSWER = {"grep": "no matches", "egrep": "no matches", "fgrep": "no matches", "rg": "no matches",
                        "diff": "files differ"}


def _last_program(command: str) -> str:
    """The program whose exit code the shell returns: the first word of the last command. "" if unsure."""
    try:
        lexer = shlex.shlex(command.replace("\n", ";"), posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return ""
    last: list[str] = []
    for token in tokens:
        if token in (";", "&&", "||", "|", "&", "|&"):
            last = []
        else:
            last.append(token)
    while last and "=" in last[0] and last[0].split("=", 1)[0].isidentifier():
        last.pop(0)  # VAR=value prefixes
    return os.path.basename(last[0]) if last else ""


async def run_command(command: str, timeout: int = 30) -> str:
    """
    Execute a shell command and return the output.
    Timeout prevents runaway processes.
    """
    try:
        # Use shell=True for Windows compatibility
        is_windows = platform.system() == "Windows"

        process = await asyncio.create_subprocess_shell(
            command,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            shell=True,
        )

        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(), timeout=timeout
            )
        except asyncio.TimeoutError:
            process.kill()
            return ToolFailure(f"Command timed out after {timeout}s. Either it's stuck or you're mining Bitcoin.")

        output = stdout.decode("utf-8", errors="replace").strip()
        errors = stderr.decode("utf-8", errors="replace").strip()

        result_parts = []
        if output:
            result_parts.append(f"Output:\n{output}")
        if errors:
            result_parts.append(f"Stderr:\n{errors}")
        answer = _EXIT_1_IS_AN_ANSWER.get(_last_program(command)) if process.returncode == 1 else None
        if process.returncode != 0:
            result_parts.append(f"Exit code: {process.returncode}" + (f" ({answer})" if answer else ""))

        if process.returncode != 0 and not answer:
            return ToolFailure("\n\n".join(result_parts))
        return "\n\n".join(result_parts) if result_parts else "Command completed with no output."

    except Exception as e:
        return ToolFailure(f"Command failed: {str(e)}")


async def get_system_info() -> str:
    """Get comprehensive system information."""
    import shutil

    info = {
        "os": f"{platform.system()} {platform.release()}",
        "machine": platform.machine(),
        "processor": platform.processor(),
        "python": f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
        "hostname": platform.node(),
        "cwd": os.getcwd(),
        "user": os.getenv("USER") or os.getenv("USERNAME", "unknown"),
        "home": str(Path.home()),
    }

    # Disk space
    try:
        usage = shutil.disk_usage(Path.home())
        info["disk_total"] = f"{usage.total / (1024**3):.1f} GB"
        info["disk_free"] = f"{usage.free / (1024**3):.1f} GB"
        info["disk_used_pct"] = f"{(usage.used / usage.total) * 100:.1f}%"
    except Exception:
        pass

    lines = ["System Information:"]
    for key, value in info.items():
        lines.append(f"  {key}: {value}")

    return "\n".join(lines)


async def get_datetime(timezone: str = "local") -> str:
    """Get current date, time, and related info."""
    now = datetime.now()
    info = {
        "date": now.strftime("%A, %B %d, %Y"),
        "time": now.strftime("%I:%M:%S %p"),
        "iso": now.isoformat(),
        "timestamp": int(now.timestamp()),
        "day_of_year": now.strftime("%j"),
        "week_number": now.strftime("%W"),
    }

    lines = ["Current Date & Time:"]
    for key, value in info.items():
        lines.append(f"  {key}: {value}")

    return "\n".join(lines)


async def get_environment_variable(name: str) -> str:
    """Get an environment variable value (redacts sensitive ones)."""
    sensitive_patterns = ["key", "secret", "token", "password", "auth", "credential"]
    value = os.getenv(name, "")

    if not value:
        return f"Environment variable '{name}' is not set."

    # Redact sensitive values
    if any(p in name.lower() for p in sensitive_patterns):
        return f"{name} = {'*' * 8}...{value[-4:]} (redacted for security)"

    return f"{name} = {value}"


def get_system_tools() -> list[ToolDefinition]:
    """Return system tool definitions."""
    return [
        ToolDefinition(
            name="run_command",
            description="Execute a shell command on the user's computer. Use for running scripts, installing packages, git operations, checking processes, or any system task. Returns stdout, stderr, and exit code.",
            input_schema={
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "The shell command to execute (e.g., 'git status', 'pip install flask', 'dir' or 'ls').",
                    },
                    "timeout": {
                        "type": "integer",
                        "description": "Maximum seconds to wait for the command.",
                        "default": 30,
                    },
                },
                "required": ["command"],
            },
            handler=run_command,
            category="system",
            risk_level="high",
            requires_approval=True,
            timeout_override=0,
        ),
        ToolDefinition(
            name="get_system_info",
            description="Get information about the user's computer: OS, hardware, disk space, Python version, current directory, and more.",
            input_schema={
                "type": "object",
                "properties": {},
                "required": [],
            },
            handler=get_system_info,
            category="system",
            risk_level="low",
        ),
        ToolDefinition(
            name="get_datetime",
            description="Get the current date, time, day of week, week number, and timestamp.",
            input_schema={
                "type": "object",
                "properties": {
                    "timezone": {
                        "type": "string",
                        "description": "Timezone hint (currently informational; defaults to local).",
                        "default": "local",
                    },
                },
                "required": [],
            },
            handler=get_datetime,
            category="system",
            risk_level="low",
        ),
    ]
