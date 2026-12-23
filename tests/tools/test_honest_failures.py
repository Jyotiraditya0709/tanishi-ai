"""A tool that fails is recorded as a failure: in its result, in the event log and in the prediction ledger."""
import asyncio
import sys
import types

import pytest

from tanishi.core_state import events
from tanishi.tools import (
    browser_agent,
    email_tools,
    filesystem,
    finance,
    mcp_client,
    multi_agent,
    screenshot,
    self_improve,
    system_tools,
    web_search,
    windows_auto,
)
from tanishi.tools.registry import ToolDefinition, ToolRegistry


def run(handler, payload):
    """One call through the real registry. Returns the result and the tool_result event it logged."""
    registry = ToolRegistry()
    registry.register(ToolDefinition(name="t", description="", input_schema={}, handler=handler, timeout_override=0))
    result = asyncio.run(registry.execute("t", payload))
    logged = list(events.iter_events("tool_result"))
    return result, logged[-1].payload


def assert_failed(outcome, text):
    result, event = outcome
    assert (result.success, result.output) == (False, "")
    assert text in result.error
    assert event["success"] is False
    assert text in event["error"]


def test_reading_a_missing_file_records_a_failure_event(tmp_path):
    assert_failed(run(filesystem.read_file, {"path": str(tmp_path / "nope.toml")}), "File not found")


def test_reading_a_real_file_is_still_a_success(tmp_path):
    f = tmp_path / "a.txt"
    f.write_text("hello")
    result, event = run(filesystem.read_file, {"path": str(f)})
    assert result.success and event["success"] is True
    assert "hello" in result.output and result.error == ""


def test_file_contents_that_look_like_an_error_are_not_a_failure(tmp_path):
    """Failure is what the tool says happened, never a guess from the text."""
    f = tmp_path / "log.txt"
    f.write_text("Error: File not found: everything failed")
    result, event = run(filesystem.read_file, {"path": str(f)})
    assert result.success and event["success"] is True


def test_the_prediction_ledger_learns_the_failure(tmp_path, monkeypatch):
    from tanishi.core_state import predictions

    scored = []
    monkeypatch.setattr(predictions, "resolve", lambda pid, outcome: scored.append(outcome["success"]))
    run(filesystem.read_file, {"path": str(tmp_path / "nope")})
    assert scored == [False]


def test_a_reported_failure_is_not_retried(tmp_path):
    """Retrying would repeat side effects, such as sending an email three times."""
    from tanishi.tools.registry import ToolFailure

    tries = []

    async def flaky():
        tries.append(1)
        return ToolFailure("no")

    assert_failed(run(flaky, {}), "no")
    assert tries == [1]


def test_a_handler_called_directly_still_returns_text(tmp_path):
    text = asyncio.run(filesystem.read_file(str(tmp_path / "nope")))
    assert isinstance(text, str) and text.startswith("File not found")


def test_filesystem_failures(tmp_path):
    f = tmp_path / "f"
    f.write_text("x")
    big = tmp_path / "big"
    big.write_bytes(b"x" * 1_000_001)
    assert_failed(run(filesystem.read_file, {"path": str(tmp_path)}), "Not a file")
    assert_failed(run(filesystem.read_file, {"path": str(big)}), "File too large")
    assert_failed(run(filesystem.write_file, {"path": str(f / "child"), "content": "x"}), "Error writing")
    assert_failed(run(filesystem.list_directory, {"path": str(tmp_path / "nope")}), "Directory not found")
    assert_failed(run(filesystem.list_directory, {"path": str(f)}), "Not a directory")


def test_an_empty_answer_is_not_a_failure(tmp_path):
    assert run(filesystem.list_directory, {"path": str(tmp_path)})[0].success
    assert run(filesystem.search_files, {"directory": str(tmp_path), "pattern": "*.zzz"})[0].success


def test_commands(tmp_path):
    ok, _ = run(system_tools.run_command, {"command": "echo hi"})
    assert ok.success and "hi" in ok.output
    failed = run(system_tools.run_command, {"command": "echo partial; exit 3"})
    assert_failed(failed, "Exit code: 3")
    assert "partial" in failed[0].error  # what it printed is kept
    assert_failed(run(system_tools.run_command, {"command": "sleep 5", "timeout": 0.1}), "timed out")


def test_network_tools(monkeypatch):
    import httpx

    class Down:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            raise httpx.ConnectError("offline test")

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(httpx, "AsyncClient", Down)
    monkeypatch.setattr(web_search, "_cache_lookup_fuzzy", lambda q: None)
    assert_failed(run(web_search.fetch_webpage, {"url": "http://x.invalid"}), "Failed to fetch")
    assert_failed(run(web_search.web_search, {"query": "q"}), "Search failed")
    assert_failed(run(self_improve.scan_github_trending, {}), "GitHub scan failed")
    assert_failed(run(self_improve.scan_for_improvements, {}), "GitHub scan failed")


def test_offline_web_search_is_a_failure(monkeypatch):
    from tanishi import core

    monkeypatch.setattr(core, "_config", types.SimpleNamespace(offline_mode=True))
    monkeypatch.setattr(web_search, "_cache_lookup_fuzzy", lambda q: None)
    assert_failed(run(web_search.web_search, {"query": "q"}), "unavailable in offline mode")


def test_unconfigured_or_blocked_tools(monkeypatch):
    monkeypatch.setattr(email_tools, "_get_creds", lambda: ("", ""))
    monkeypatch.setattr(multi_agent, "_get_engine", lambda: None)
    assert_failed(run(email_tools.read_emails, {}), "not configured")
    assert_failed(run(email_tools.send_email, {"to": "a", "subject": "b", "body": "c"}), "not configured")
    assert_failed(run(email_tools.search_emails, {"query": "q"}), "not configured")
    assert_failed(run(multi_agent.multi_agent_task, {"task": "x"}), "ANTHROPIC_API_KEY")
    assert_failed(run(multi_agent.spawn_agent, {"role": "researcher", "task": "x"}), "ANTHROPIC_API_KEY")


def test_agents_that_all_fail(monkeypatch):
    class Broken:
        def __init__(self):
            self.messages = self

        def create(self, **kwargs):
            raise ValueError("model exploded")

    monkeypatch.setattr(multi_agent, "_get_engine", lambda: multi_agent.MultiAgentEngine(Broken()))
    assert_failed(run(multi_agent.spawn_agent, {"role": "researcher", "task": "x"}), "model exploded")
    assert_failed(run(multi_agent.spawn_agent, {"role": "wizard", "task": "x"}), "Unknown role")
    assert_failed(run(multi_agent.multi_agent_task, {"task": "x"}), "model exploded")


def test_browser_failures(monkeypatch):
    async def no_page(cls=None):
        raise RuntimeError("no browser")

    manager = next(v for v in vars(browser_agent).values() if isinstance(v, type) and hasattr(v, "get_page"))
    monkeypatch.setattr(manager, "get_page", no_page)
    for handler, payload in [
        (browser_agent.browse_url, {"url": "u"}), (browser_agent.browser_search, {"query": "q"}),
        (browser_agent.click_element, {"text": "x"}), (browser_agent.click_element, {}),
        (browser_agent.fill_form, {"selector": "s", "value": "v"}), (browser_agent.get_page_info, {}),
        (browser_agent.page_screenshot, {}), (browser_agent.browser_back, {}), (browser_agent.scroll_page, {}),
    ]:
        result, event = run(handler, payload)
        assert (result.success, event["success"]) == (False, False), handler.__name__


def test_desktop_failures(monkeypatch):
    import subprocess

    def boom(*args, **kwargs):
        raise OSError("not here")

    async def aboom(*args, **kwargs):
        raise OSError("not here")

    monkeypatch.setattr(windows_auto.platform, "system", lambda: "Linux")
    monkeypatch.setattr(subprocess, "check_output", boom)
    monkeypatch.setattr(asyncio, "create_subprocess_shell", aboom)
    assert_failed(run(windows_auto.get_clipboard, {}), "Can't read clipboard")
    assert_failed(run(windows_auto.set_clipboard, {"text": "x"}), "Clipboard error")
    assert_failed(run(windows_auto.list_processes, {}), "Process list error")
    assert_failed(run(windows_auto.kill_process, {"name": "x"}), "Kill error")
    assert_failed(run(windows_auto.control_system, {"action": "lock"}), "only works on Windows")
    monkeypatch.setattr(windows_auto.platform, "system", lambda: "Windows")
    assert_failed(run(windows_auto.control_system, {"action": "lock"}), "Failed")
    assert_failed(run(windows_auto.control_system, {"action": "fly"}), "Unknown action")


def test_finance_failures():
    assert_failed(run(finance.parse_transaction, {"text": "nothing here"}), "Couldn't parse")
    assert_failed(run(finance.set_budget, {"category": "yachts", "amount": 5}), "Unknown category")


def test_screenshot_failures(monkeypatch):
    monkeypatch.setitem(sys.modules, "PIL", None)
    assert_failed(run(screenshot.take_screenshot, {}), "Pillow not installed")


def test_clipboard_skill_failures(monkeypatch):
    from tanishi.skills.summarize_clipboard.handler import summarize_clipboard

    monkeypatch.setitem(sys.modules, "pyperclip", None)
    assert_failed(run(summarize_clipboard, {}), "pyperclip is not installed")
    monkeypatch.setitem(sys.modules, "pyperclip", types.SimpleNamespace(paste=lambda: "text"))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert_failed(run(summarize_clipboard, {}), "ANTHROPIC_API_KEY not set")


@pytest.mark.parametrize("reply, text", [
    ({"error": {"message": "bad args"}}, "bad args"),
    ({"result": {"isError": True, "content": [{"type": "text", "text": "disk full"}]}}, "disk full"),
    (None, "No response"),
])
def test_mcp_failures(monkeypatch, tmp_path, reply, text):
    manager = mcp_client.MCPClientManager.__new__(mcp_client.MCPClientManager)

    async def send(server, message):
        return reply

    manager._send_jsonrpc = send
    server = types.SimpleNamespace(transport="stdio")

    async def call():
        return await manager._call_mcp_tool(server, "x", {})

    assert_failed(run(call, {}), text)


def test_mcp_success_and_unknown_server(monkeypatch):
    manager = mcp_client.MCPClientManager.__new__(mcp_client.MCPClientManager)

    async def send(server, message):
        return {"result": {"content": [{"type": "text", "text": "fine"}]}}

    manager._send_jsonrpc = send

    async def call():
        return await manager._call_mcp_tool(types.SimpleNamespace(transport="stdio"), "x", {})

    assert run(call, {})[0].output == "fine"
    monkeypatch.setattr(mcp_client, "_get_manager", lambda: manager)
    assert_failed(run(mcp_client.mcp_connect, {"server_name": "nope"}), "Unknown server")


# --- exit code 1 from a search or a comparison is an answer, not a failure -----------------------

@pytest.fixture
def files(tmp_path, monkeypatch):
    (tmp_path / "a.txt").write_text("apple\n")
    (tmp_path / "b.txt").write_text("banana\n")
    (tmp_path / "locked.txt").write_text("x\n")
    (tmp_path / "locked.txt").chmod(0)
    bin_dir = tmp_path / "bin"  # a stand-in rg that behaves like the real one, so the test needs no ripgrep
    bin_dir.mkdir()
    (bin_dir / "rg").write_text('#!/bin/sh\n[ -r "$2" ] || { echo "rg: $2: No such file" >&2; exit 2; }\n'
                                'grep -- "$1" "$2"\n')
    (bin_dir / "rg").chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{__import__('os').environ['PATH']}")
    monkeypatch.chdir(tmp_path)
    yield tmp_path
    (tmp_path / "locked.txt").chmod(0o644)


@pytest.mark.parametrize("command", [
    "grep cherry a.txt", "grep -q cherry a.txt", "egrep 'cherry|plum' a.txt", "rg cherry a.txt",
    "diff a.txt b.txt", "/usr/bin/grep cherry a.txt", "LC_ALL=C grep cherry a.txt", "cd . && grep cherry a.txt",
])
def test_no_matches_or_differences_are_a_success(files, command):
    result, event = run(system_tools.run_command, {"command": command})
    assert result.success and event["success"] is True
    assert "Exit code: 1" in result.output and result.error == ""


def test_a_difference_keeps_the_diff(files):
    result, _ = run(system_tools.run_command, {"command": "diff a.txt b.txt"})
    assert result.success and "apple" in result.output and "banana" in result.output


@pytest.mark.parametrize("command, text", [
    ("grep cherry missing.txt", "Exit code: 2"),
    ("grep cherry locked.txt", "Exit code: 2"),
    ("rg cherry missing.txt", "Exit code: 2"),
    ("diff a.txt missing.txt", "Exit code: 2"),
    ("grep -E '(' a.txt", "Exit code: 2"),
    ("grep apple a.txt | false", "Exit code: 1"),  # the pipeline's status is false's, not grep's
    ("grep cherry a.txt; false", "Exit code: 1"),
    ("ls missing.txt", "Exit code:"),
    ("sh -c 'exit 1'", "Exit code: 1"),
    ("echo grep; exit 1", "Exit code: 1"),
])
def test_real_errors_stay_failures(files, command, text):
    result, event = run(system_tools.run_command, {"command": command})
    assert (result.success, event["success"]) == (False, False)
    assert text in result.error
