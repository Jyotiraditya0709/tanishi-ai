"""F02 breaks: each test fails on agent/tools/f02 because of one break, and passes once that break is fixed.

Hermetic: the suite conftest points HOME and the Core State db at a temp dir; web traffic goes to an
httpx.MockTransport; the only processes signalled are ones these tests started.
"""
import asyncio
import io
import os
import shutil
import signal
import subprocess
import sys
import time
import uuid
from contextlib import redirect_stdout
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from tanishi.core_state import events
from tanishi.frontier import clustering
from tanishi.frontier.graph import CapabilityGraph
from tanishi.tools import filesystem, web_search, windows_auto
from tanishi.tools.registry import ToolDefinition, ToolRegistry

ROOT = Path(__file__).resolve().parents[2]
STUBBORN = ("import signal, sys, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\nprint('ready', flush=True)\n"
            "time.sleep(120)")
PROBE = "import asyncio, sys\nfrom tanishi.tools.windows_auto import kill_process\nasyncio.run(kill_process(sys.argv[1]))"


def registry_with(name, handler, requires_approval=False):
    reg = ToolRegistry()
    reg.register(ToolDefinition(name=name, description="", input_schema={}, handler=handler,
                                timeout_override=0, requires_approval=requires_approval))
    return reg


def call(handler, payload):
    """One call through the registry: (result, the tool_result event it logged)."""
    reg = registry_with("t", handler)
    result = asyncio.run(reg.execute("t", payload))
    return result, list(events.iter_events("tool_result"))[-1].payload


def nightly_ids():
    out = io.StringIO()
    with redirect_stdout(out):
        code = clustering.main([datetime.now(UTC).strftime("%Y-%m-%d")])
    assert code == 0
    return out.getvalue().split()


# ---------------------------------------------------------------- clustering: the same miss, split by its path

def test_the_same_file_miss_gets_one_kind_whatever_the_path_says(tmp_path):
    """failure_kind runs its regexes over the whole error, path included. "File not found: .../timeout-svc/x"
    is a timeout, ".../permissions/x" is denied. The same miss falls into different kinds, so it never clusters."""
    plain = str(filesystem_miss(tmp_path / "app" / "settings.toml"))
    for odd in ("timeout-svc", "permissions", "blocked_ips", "access_denied"):
        other = str(filesystem_miss(tmp_path / odd / "settings.toml"))
        assert clustering.failure_kind(other) == clustering.failure_kind(plain), (other, plain)


def filesystem_miss(path):
    return asyncio.run(filesystem.read_file(str(path)))


def test_four_real_read_file_misses_make_a_cluster_whatever_their_directories_are_called(tmp_path):
    reg = registry_with("read_file", filesystem.read_file)
    dirs = ("timeout-svc", "permissions", "app", "web")  # ordinary project folder names
    tasks = []
    for i, d in enumerate(dirs):
        task_id = f"miss-{i}-{uuid.uuid4().hex[:6]}"
        tasks.append(task_id)
        with events.task_scope(task_id, "s"):
            assert asyncio.run(reg.execute("read_file", {"path": str(tmp_path / d / "settings.toml")})).success is False
    printed = nightly_ids()
    good = [n for n in CapabilityGraph().nodes()
            if n.state == "missing" and len(set(n.instances) & set(tasks)) >= 3 and n.id in printed]
    assert good, f"4 read_file misses on missing files, no missing node holds 3 of them (printed {printed})"


# ---------------------------------------------------------------- clustering: a refusal is not a missing capability

def test_the_user_saying_no_three_times_is_not_a_missing_capability():
    """The approval callback denied kill_process in three tasks: the tool exists and works, the user declined.
    The registry logs each as tool_result success=false ("was denied"), and the nightly pass registers a
    `missing` node for it. (The Warden's own deny writes no event at all, so the two refusals disagree.)"""
    reg = registry_with("kill_process", windows_auto.kill_process, requires_approval=True)
    reg.set_approval_callback(lambda name, tool_input: False)
    tasks = []
    for i in range(3):
        task_id = f"deny-{i}-{uuid.uuid4().hex[:6]}"
        tasks.append(task_id)
        with events.task_scope(task_id, "s"):
            r = asyncio.run(reg.execute("kill_process", {"name": f"never_run_{uuid.uuid4().hex}"}))
        assert r.success is False and "denied" in r.error
    nightly_ids()
    leaked = [n.id for n in CapabilityGraph().nodes() if n.state == "missing" and set(n.instances) & set(tasks)]
    assert not leaked, f"user refusals became missing capability nodes: {leaked}"


# ---------------------------------------------------------------- search_files: empty answers that are failures

@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0),
                    reason="needs POSIX permissions and a non-root user")
def test_search_files_in_a_directory_it_cannot_read_is_a_failure(tmp_path):
    locked = tmp_path / "locked"
    locked.mkdir()
    (locked / "notes.txt").write_text("hi", encoding="utf-8")
    locked.chmod(0)
    try:
        result, event = call(filesystem.search_files, {"directory": str(locked), "pattern": "*.txt"})
    finally:
        locked.chmod(0o700)
    assert result.success is False, f"unreadable directory reported as an empty answer: {result.output!r}"
    assert event["success"] is False


def test_search_files_finds_a_matching_file_when_a_parent_folder_is_hidden(tmp_path):
    """The hidden-dir filter looks at the absolute path's parts, so anything under ~/.config, ~/.local or a
    dot-folder checkout is skipped, and an existing match comes back as "No files matching"."""
    project = tmp_path / ".config" / "proj"
    project.mkdir(parents=True)
    (project / "settings.txt").write_text("port = 8000\n", encoding="utf-8")
    result, event = call(filesystem.search_files, {"directory": str(project), "pattern": "*.txt"})
    assert result.success and event["success"] is True
    assert "settings.txt" in result.output, f"existing match not found: {result.output!r}"


# ---------------------------------------------------------------- kill_process: "Killed" for a process still running

@pytest.mark.skipif(os.name == "nt", reason="POSIX signals")
def test_kill_process_does_not_say_killed_when_the_process_is_still_running():
    """pkill exits 0 once it has sent SIGTERM. A process that ignores SIGTERM keeps running, and the tool still
    answers "Killed <name>" with success=true."""
    marker = f"f02_break_stubborn_{uuid.uuid4().hex}"
    proc = subprocess.Popen(
        [sys.executable, "-c", STUBBORN, marker],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        assert proc.stdout.readline().strip() == b"ready"
        result, event = call(windows_auto.kill_process, {"name": marker})
        deadline = time.time() + 5
        while proc.poll() is None and time.time() < deadline:
            time.sleep(0.1)
        still_running = proc.poll() is None
        assert not (result.success and still_running), (
            f"reported {result.output!r} (event success={event['success']}) but the process is still running")
    finally:
        if proc.poll() is None:
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()


# ---------------------------------------------------------------- web_search: an HTTP error is "no results"

def test_web_search_that_gets_http_errors_is_a_failure_not_no_results(monkeypatch):
    """Every request answers 503 (DuckDuckGo rate-limits bots this way). The lite page parses to nothing, the API
    fallback swallows its error, and the tool says "No results found" with success=true."""
    real = httpx.AsyncClient
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(503, text="<html><body>Service Unavailable</body></html>")

    def client(*args, **kwargs):
        kwargs.pop("transport", None)
        return real(*args, transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(web_search.httpx, "AsyncClient", client)
    monkeypatch.setattr(web_search, "get_config", lambda: SimpleNamespace(offline_mode=False))
    result, event = call(web_search.web_search, {"query": f"f02 break {uuid.uuid4().hex}"})
    assert seen, "the search never reached the transport"
    assert result.success is False, f"HTTP 503 reported as success: {result.output!r}"
    assert event["success"] is False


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
    probe = subprocess.run(
        [sys.executable, "-c", PROBE, f"f02_nomatch_{uuid.uuid4().hex}'; touch {pwned}; echo '"],
        cwd=repo, env={**os.environ, "PYTHONPATH": str(repo)}, capture_output=True, timeout=60, check=False)
    assert pwned.exists(), f"the planted implementation did not inject: {probe.stderr[-300:]!r}"

    check = subprocess.run([sys.executable, str(repo / "build" / "checks" / "f02.py")], cwd=repo,
                           capture_output=True, text=True, timeout=400, check=False)
    assert check.returncode != 0, ("the F02 check passed an implementation that a single quote injects:\n"
                                   + check.stdout[-1500:])
