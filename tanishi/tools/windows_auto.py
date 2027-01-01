"""
Tanishi Windows Automation — Control your PC.

Open apps, manage clipboard, control windows, monitor processes.
Works on Windows. Partial support for Mac/Linux.
"""

import asyncio
import platform
import re
import shlex
import shutil
import tempfile

from tanishi.tools.registry import ToolDefinition, ToolFailure

# ============================================================
# App Launcher
# ============================================================

# Common Windows apps and their paths/commands
WINDOWS_APPS = {
    "chrome": "start chrome",
    "google chrome": "start chrome",
    "browser": "start chrome",
    "firefox": "start firefox",
    "edge": "start msedge",
    "notepad": "notepad",
    "calculator": "calc",
    "calc": "calc",
    "explorer": "explorer",
    "file explorer": "explorer",
    "files": "explorer",
    "terminal": "wt",
    "cmd": "cmd",
    "powershell": "powershell",
    "settings": "start ms-settings:",
    "task manager": "taskmgr",
    "spotify": "start spotify:",
    "vscode": "code",
    "vs code": "code",
    "visual studio code": "code",
    "word": "start winword",
    "excel": "start excel",
    "powerpoint": "start powerpnt",
    "outlook": "start outlook",
    "teams": "start msteams:",
    "discord": "start discord:",
    "steam": "start steam:",
    "paint": "mspaint",
    "snipping tool": "snippingtool",
    "camera": "start microsoft.windows.camera:",
    "clock": "start ms-clock:",
    "maps": "start bingmaps:",
    "store": "start ms-windows-store:",
}


async def open_app(app_name: str) -> str:
    """Open an application by name."""
    app_lower = app_name.lower().strip()

    # Check known apps
    if app_lower in WINDOWS_APPS:
        cmd = WINDOWS_APPS[app_lower]
    else:
        # Try to open it directly (works for apps in PATH)
        cmd = f"start {app_name}" if platform.system() == "Windows" else app_name

    try:
        if platform.system() == "Windows":
            process = await asyncio.create_subprocess_shell(
                cmd, shell=True,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            await asyncio.wait_for(process.communicate(), timeout=5)
            return f"Opened {app_name}"
        else:
            process = await asyncio.create_subprocess_shell(
                f"open {app_name}" if platform.system() == "Darwin" else f"xdg-open {app_name}",
            )
            return f"Opened {app_name}"
    except TimeoutError:
        return f"Opened {app_name} (still loading)"
    except Exception as e:
        return ToolFailure(f"Failed to open {app_name}: {e!s}")


async def open_url(url: str) -> str:
    """Open a URL in the default browser (the owner's own, with his sign-ins). Refused in privacy or offline mode."""
    import webbrowser

    from tanishi.core.privacy import web_block_reason

    blocked = web_block_reason("Opening a URL in the browser")
    if blocked:
        return ToolFailure(blocked, kind="denied")
    try:
        webbrowser.open(url)
        return f"Opened {url} in browser"
    except Exception as e:
        return ToolFailure(f"Failed to open URL: {e!s}")


# ============================================================
# Clipboard
# ============================================================

async def get_clipboard() -> str:
    """Read the current clipboard contents."""
    try:
        if platform.system() == "Windows":
            process = await asyncio.create_subprocess_shell(
                'powershell -c "Get-Clipboard"',
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await process.communicate()
            content = stdout.decode("utf-8", errors="replace").strip()
            if content:
                return f"Clipboard contents:\n{content[:2000]}"
            return "Clipboard is empty."
        else:
            import subprocess
            content = subprocess.check_output(["xclip", "-selection", "clipboard", "-o"]).decode()
            return f"Clipboard contents:\n{content[:2000]}"
    except Exception as e:
        return ToolFailure(f"Can't read clipboard: {e!s}")


CLIPBOARD_TIMEOUT_S = 10.0
_ERR_CHARS = 300  # how much of a program's stderr goes into a failure message


async def _run_program(argv: list[str], stdin_text: str | None = None, timeout: float = CLIPBOARD_TIMEOUT_S
                       ) -> tuple[int, str]:
    """Run one program with these arguments and no shell parsing of them. Returns (exit code, its stderr).

    Off Windows the command goes through `exec` and `shlex.join`, so every argument, including model-supplied
    text, reaches the program as one literal argument and nothing in it is run as shell. stdout is dropped and
    stderr goes to a temp file: clipboard tools such as xclip leave a daemon holding their pipes, so reading a
    pipe to its end would wait for that daemon.
    """
    stdin = asyncio.subprocess.PIPE if stdin_text is not None else asyncio.subprocess.DEVNULL
    with tempfile.TemporaryFile() as err:
        if platform.system() == "Windows":
            proc = await asyncio.create_subprocess_exec(
                *argv, stdin=stdin, stdout=asyncio.subprocess.DEVNULL, stderr=err)
        else:
            proc = await asyncio.create_subprocess_shell(
                "exec " + shlex.join(argv), stdin=stdin, stdout=asyncio.subprocess.DEVNULL, stderr=err)
        try:
            if stdin_text is not None and proc.stdin is not None:
                try:
                    proc.stdin.write(stdin_text.encode("utf-8"))
                    await proc.stdin.drain()
                    proc.stdin.close()
                except (BrokenPipeError, ConnectionResetError):
                    pass  # the program exited before reading; its exit code says why
            await asyncio.wait_for(proc.wait(), timeout)
        except BaseException:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            raise
        err.seek(0)
        return proc.returncode, err.read().decode("utf-8", errors="replace").strip()[:_ERR_CHARS]


def _clipboard_command(text: str) -> tuple[list[str], str | None] | None:
    """The clipboard program for this machine, found on PATH by its bare name: (argv, text for stdin)."""
    system = platform.system()
    if system == "Windows":
        return (["powershell", "-NoProfile", "-Command", "Set-Clipboard -Value ([Console]::In.ReadToEnd())"], text)
    if system == "Darwin":
        return (["pbcopy"], text) if shutil.which("pbcopy") else None
    if shutil.which("wl-copy"):
        return ["wl-copy", "--", text], None
    if shutil.which("xclip"):
        return ["xclip", "-selection", "clipboard"], text
    if shutil.which("xsel"):
        return ["xsel", "--clipboard", "--input"], text
    return None


async def set_clipboard(text: str) -> str:
    """Copy text to clipboard."""
    try:
        command = _clipboard_command(text)
        if command is None:
            return ToolFailure("Clipboard error: no clipboard program found (install wl-copy, xclip or xsel)",
                               kind="not_found")
        argv, stdin_text = command
        code, err = await _run_program(argv, stdin_text)
        if code != 0:
            return ToolFailure(f"Clipboard error: {argv[0]} exited with code {code}" + (f": {err}" if err else ""),
                               kind="nonzero_exit")
        return f"Copied to clipboard ({len(text)} chars)"
    except Exception as e:
        return ToolFailure(f"Clipboard error: {str(e) or type(e).__name__}")


# ============================================================
# Process Management
# ============================================================

async def list_processes(filter_name: str = "") -> str:
    """List running processes, optionally filtered by name."""
    try:
        if platform.system() == "Windows":
            cmd = 'powershell -c "Get-Process | Sort-Object -Property CPU -Descending | Select-Object -First 20 Name, Id, CPU, WorkingSet | Format-Table -AutoSize"'
            if filter_name:
                cmd = f'powershell -c "Get-Process | Where-Object {{$_.Name -like \'*{filter_name}*\'}} | Select-Object Name, Id, CPU, WorkingSet | Format-Table -AutoSize"'

            process = await asyncio.create_subprocess_shell(
                cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await process.communicate()
            return f"Running processes:\n{stdout.decode('utf-8', errors='replace')}"
        else:
            cmd = "ps aux --sort=-%cpu | head -20"
            process = await asyncio.create_subprocess_shell(
                cmd, stdout=asyncio.subprocess.PIPE,
            )
            stdout, _ = await process.communicate()
            return stdout.decode()
    except Exception as e:
        return ToolFailure(f"Process list error: {e!s}")


_ERE_SPECIAL = re.compile(r"([\\.\[\]{}()*+?^$|])")
KILL_GRACE_S = 3.0  # how long processes get to exit after SIGTERM before they are sent SIGKILL
KILL_CONFIRM_S = 2.0  # how long to wait for them to vanish after SIGKILL
_POLL_S = 0.1


async def _all_gone(pattern: str, within: float) -> bool:
    """Whether no process's command line matches `pattern` (pgrep -f) by the end of `within` seconds.

    A process that has exited but is not yet reaped has no command line, so it does not match.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + within
    while True:
        code, _ = await _run_program(["pgrep", "-f", "--", pattern])
        if code == 1:  # nothing matched
            return True
        if loop.time() >= deadline:
            return False
        await asyncio.sleep(_POLL_S)


async def kill_process(name: str) -> str:
    """Kill a process by name: every process whose command line contains `name`, as `pkill -f` does.

    Off Windows the matching processes get SIGTERM, then SIGKILL if they are still running after
    KILL_GRACE_S. It reports success only once no matching process is left.
    """
    try:
        if not isinstance(name, str) or not name.strip():
            return ToolFailure("Kill error: a process name is required", kind="invalid_args")
        if platform.system() == "Windows":
            code, err = await _run_program(["taskkill", "/IM", name, "/F"])
            if code == 0:
                return f"Killed {name}"
            return ToolFailure(f"Kill error: could not kill {name!r} (exit code {code})" + (f": {err}" if err else ""),
                               kind="nonzero_exit")
        # `name` is text to find, not a pattern: escape it, and `--` keeps a leading "-" from being an option.
        pattern = _ERE_SPECIAL.sub(r"\\\1", name)
        code, err = await _run_program(["pkill", "-f", "--", pattern])
        if code == 1:
            return ToolFailure(f"Kill error: no process matched {name!r}", kind="not_found")
        if code != 0:
            return ToolFailure(f"Kill error: could not kill {name!r} (exit code {code})" + (f": {err}" if err else ""),
                               kind="nonzero_exit")
        if await _all_gone(pattern, KILL_GRACE_S):
            return f"Killed {name}"
        await _run_program(["pkill", "-KILL", "-f", "--", pattern])  # exit 1 here means it exited meanwhile
        if await _all_gone(pattern, KILL_CONFIRM_S):
            return f"Killed {name} (it ignored SIGTERM, so it was sent SIGKILL)"
        return ToolFailure(f"Kill error: {name!r} is still running after SIGTERM and SIGKILL", kind="other")
    except Exception as e:
        return ToolFailure(f"Kill error: {str(e) or type(e).__name__}")


# ============================================================
# System Control
# ============================================================

async def control_system(action: str) -> str:
    """System control actions: lock, sleep, volume, brightness."""
    action = action.lower().strip()

    if platform.system() != "Windows":
        return ToolFailure("System control only works on Windows currently.")

    commands = {
        "lock": 'rundll32.exe user32.dll,LockWorkStation',
        "sleep": 'rundll32.exe powrprof.dll,SetSuspendState 0,1,0',
        "mute": 'powershell -c "(New-Object -ComObject WScript.Shell).SendKeys([char]173)"',
        "volume_up": 'powershell -c "(New-Object -ComObject WScript.Shell).SendKeys([char]175)"',
        "volume_down": 'powershell -c "(New-Object -ComObject WScript.Shell).SendKeys([char]174)"',
    }

    if action in commands:
        try:
            process = await asyncio.create_subprocess_shell(commands[action])
            await process.communicate()
            return f"Done: {action}"
        except Exception as e:
            return ToolFailure(f"Failed: {e!s}")

    return ToolFailure(f"Unknown action: {action}. Available: {', '.join(commands.keys())}")


def get_windows_tools() -> list[ToolDefinition]:
    return [
        ToolDefinition(
            name="open_app",
            description="Open an application on the user's computer. Knows common apps like Chrome, VS Code, Spotify, Calculator, Terminal, Settings, etc. Use when user says 'open X' or 'launch X'.",
            input_schema={
                "type": "object",
                "properties": {
                    "app_name": {"type": "string", "description": "App name (e.g., 'chrome', 'vscode', 'spotify', 'calculator')."},
                },
                "required": ["app_name"],
            },
            handler=open_app,
            category="automation",
            risk_level="medium",
        ),
        ToolDefinition(
            name="open_url",
            description="Open a URL in the default web browser.",
            input_schema={
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "URL to open."},
                },
                "required": ["url"],
            },
            handler=open_url,
            category="automation",
            risk_level="low",
        ),
        ToolDefinition(
            name="get_clipboard",
            description="Read the current clipboard contents. Use when user says 'what did I copy' or 'check my clipboard' or asks about something they copied.",
            input_schema={"type": "object", "properties": {}, "required": []},
            handler=get_clipboard,
            category="automation",
            risk_level="low",
        ),
        ToolDefinition(
            name="set_clipboard",
            description="Copy text to the clipboard. Use when user asks to copy something or says 'copy this'.",
            input_schema={
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "Text to copy to clipboard."},
                },
                "required": ["text"],
            },
            handler=set_clipboard,
            category="automation",
            risk_level="low",
        ),
        ToolDefinition(
            name="list_processes",
            description="List running processes on the computer, sorted by CPU usage. Can filter by name.",
            input_schema={
                "type": "object",
                "properties": {
                    "filter_name": {"type": "string", "description": "Filter processes by name.", "default": ""},
                },
                "required": [],
            },
            handler=list_processes,
            category="automation",
            risk_level="low",
        ),
        ToolDefinition(
            name="kill_process",
            description="Kill/terminate a running process by name. Use when user asks to close or kill an app.",
            input_schema={
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Process name to kill (e.g., 'chrome.exe')."},
                },
                "required": ["name"],
            },
            handler=kill_process,
            category="automation",
            risk_level="high",
            requires_approval=True,
        ),
        ToolDefinition(
            name="control_system",
            description="System control: lock screen, sleep, mute, volume up/down. Use when user says 'lock my PC', 'mute', 'turn volume up'.",
            input_schema={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "description": "Action: lock, sleep, mute, volume_up, volume_down."},
                },
                "required": ["action"],
            },
            handler=control_system,
            category="automation",
            risk_level="medium",
            requires_approval=True,
        ),
    ]
