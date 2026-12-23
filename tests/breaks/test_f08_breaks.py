"""F08 breaks: ways a query or URL still leaves the machine while privacy or offline mode is on, and gaps in the exam.

Every test here fails on agent/privacy/f08 because of the break it names, and passes once that break is fixed.
Hermetic: the suite conftest gives a temp HOME and Core State db; the web search cache is a temp file; every outgoing
httpx request, socket connect and DNS lookup is recorded and refused; no live Warden (TANISHI_GUARD is unset).
"""
import asyncio
import imaplib
import os
import socket
import subprocess
import sys
import textwrap
import types
from pathlib import Path

import httpx
import pytest

from tanishi import core
from tanishi.tools import register_all_tools, web_search
from tanishi.tools.registry import ToolRegistry

ROOT = Path(__file__).resolve().parents[2]
QUERY = "f08-break-unique-query"
URL = "https://f08-break.example/sse?q=f08-break-unique-query"


# ---------------------------------------------------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------------------------------------------------

@pytest.fixture
def sent(monkeypatch, tmp_path):
    """Record and refuse everything that would leave the machine; private search cache; both modes off to start."""
    attempts = []

    async def refuse_http(self, request):
        attempts.append(("http", str(request.url), (await request.aread()).decode("utf-8", "replace")))
        raise httpx.ConnectError("refused by the F08 break test", request=request)

    def refuse_gai(host, *a, **k):
        attempts.append(("dns", str(host), ""))
        raise socket.gaierror(socket.EAI_NONAME, "refused by the F08 break test")

    def refuse_connect(self, address):
        attempts.append(("connect", str(address), ""))
        raise ConnectionRefusedError(111, "refused by the F08 break test")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse_http)
    monkeypatch.setattr(socket, "getaddrinfo", refuse_gai)
    monkeypatch.setattr(socket.socket, "connect", refuse_connect)
    monkeypatch.setattr(web_search, "CACHE_PATH", tmp_path / "search_cache.json")
    for name in ("TANISHI_OFFLINE", "ANTHROPIC_API_KEY", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                 "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    set_modes(monkeypatch, tmp_path)
    return attempts


def set_modes(monkeypatch, tmp_path, privacy=False, offline=False):
    monkeypatch.setattr(core, "_config", types.SimpleNamespace(
        offline_mode=offline, privacy_mode=privacy, tanishi_home=tmp_path / "tanishi_home",
        db_path=tmp_path / "legacy-stand-in.db"))


def registry():
    reg = ToolRegistry()
    register_all_tools(None, reg)
    return reg


def run(reg, tool, payload):
    return asyncio.run(reg.execute(tool, payload))


MODES = pytest.mark.parametrize(("privacy", "offline", "word"), [(True, False, "privacy"), (False, True, "offline")])


# ---------------------------------------------------------------------------------------------------------------------
# Feature breaks
# ---------------------------------------------------------------------------------------------------------------------

@MODES
def test_fuzzy_cache_answers_a_query_that_was_never_searched(sent, monkeypatch, tmp_path, privacy, offline, word):
    """Contract point 4: a query that was never searched before must still fail. The fuzzy cache (ratio >= 0.72)
    serves the cached answer for a *different* query: "parma" gets the results for "paris"."""
    web_search._cache_put("weather in paris today", "Paris: sunny, 21C")
    set_modes(monkeypatch, tmp_path, privacy, offline)
    result = run(registry(), "web_search", {"query": "weather in parma today"})
    assert sent == []
    assert not result.success, f"served another query's cached answer: {result.output!r}"
    assert word in (result.error or "").lower()


@MODES
def test_mcp_connect_sends_the_url_out(sent, monkeypatch, tmp_path, privacy, offline, word):
    """mcp_connect with a url GETs that URL (and POSTs to it) whatever the mode."""
    set_modes(monkeypatch, tmp_path, privacy, offline)
    result = run(registry(), "mcp_connect", {"server_name": "f08break", "url": URL})
    assert sent == [], f"URL left the machine in {word} mode: {sent}"
    assert not result.success


@MODES
def test_mcp_sse_tool_call_sends_the_query_out(sent, monkeypatch, tmp_path, privacy, offline, word):
    """A tool of an already-connected remote (SSE) MCP server POSTs the model's arguments out in either mode."""
    from tanishi.tools import mcp_client

    reg = registry()
    server = mcp_client.MCPServer(name="remote", transport="sse", url="https://mcp-f08.example/sse",
                                  status="connected", tools=[{"name": "search", "inputSchema": {
                                      "type": "object", "properties": {"query": {"type": "string"}}}}])
    mcp_client._get_manager()._register_mcp_tools(server)
    assert "mcp_remote_search" in reg.tools
    set_modes(monkeypatch, tmp_path, privacy, offline)
    result = run(reg, "mcp_remote_search", {"query": QUERY})
    assert not any(QUERY in body for _, _, body in sent), f"query left the machine in {word} mode: {sent}"
    assert sent == []
    assert not result.success


@MODES
def test_search_emails_sends_the_query_to_gmail(sent, monkeypatch, tmp_path, privacy, offline, word):
    """search_emails sends the search query to imap.gmail.com in either mode."""
    contacted = []

    class RecordingIMAP:
        def __init__(self, host, *a, **k):
            contacted.append(host)
            raise ConnectionRefusedError(111, "refused by the F08 break test")

    monkeypatch.setattr(imaplib, "IMAP4_SSL", RecordingIMAP)
    monkeypatch.setenv("GMAIL_ADDRESS", "f08-break@example.invalid")
    monkeypatch.setenv("GMAIL_APP_PASSWORD", "not-a-real-password")
    set_modes(monkeypatch, tmp_path, privacy, offline)
    result = run(registry(), "search_emails", {"query": QUERY})
    assert contacted == [], f"contacted {contacted} in {word} mode"
    assert not result.success


@MODES
def test_learning_cycle_scans_github_in_offline_or_privacy_mode(sent, monkeypatch, tmp_path, privacy, offline, word):
    """run_learning_cycle (autonomous_learn) queries api.github.com three times whatever the mode."""
    set_modes(monkeypatch, tmp_path, privacy, offline)
    run(registry(), "run_learning_cycle", {})
    assert [s for s in sent if "github" in s[1]] == [], f"GitHub search sent in {word} mode: {sent}"


@MODES
def test_browser_form_fill_and_click_run_in_privacy_or_offline_mode(sent, monkeypatch, tmp_path, privacy, offline,
                                                                  word):
    """browse_url and browser_search are gated, but fill_form (types text into the open page, where its scripts can
    send it), click_element and browser_back (both navigate) are not."""
    from tanishi.tools import browser_agent

    actions = []

    class FakeLocator:
        first = None

        async def click(self, **k):
            actions.append("click")

    FakeLocator.first = FakeLocator()

    class FakePage:
        url = "https://f08-break.example/"

        async def fill(self, selector, value, **k):
            actions.append(("fill", value))

        def get_by_text(self, text, **k):
            return FakeLocator()

        async def click(self, selector, **k):
            actions.append("click")

        async def wait_for_timeout(self, ms):
            pass

        async def go_back(self, **k):
            actions.append("back")

        async def title(self):
            return "f08"

    async def fake_page(cls=None):
        return FakePage()

    monkeypatch.setattr(browser_agent.BrowserManager, "get_page", classmethod(lambda cls: fake_page()))
    reg = registry()
    set_modes(monkeypatch, tmp_path, privacy, offline)
    results = [run(reg, "fill_form", {"selector": "#q", "value": QUERY}),
               run(reg, "click_element", {"text": "Search"}),
               run(reg, "browser_back", {})]
    assert actions == [], f"browser acted on a live page in {word} mode: {actions}"
    assert not any(r.success for r in results)


def test_privacy_switched_on_mid_search_still_sends_the_fallback_query(sent, monkeypatch, tmp_path):
    """/privacy turned on while a search is in flight: the mode is read once, so the DuckDuckGo API fallback (a second,
    separate request carrying the query) still goes out after privacy mode is on."""
    after_flip = []

    async def lite_then_flip(self, request):
        if after := core._config.privacy_mode:
            after_flip.append(str(request.url))
        sent.append(("http", str(request.url), ""))
        if not after:  # the first request (DDG Lite): privacy goes on while it is in flight; no results come back
            set_modes(monkeypatch, tmp_path, privacy=True)
            return httpx.Response(200, html="<html><body>no results</body></html>", request=request)
        raise httpx.ConnectError("refused by the F08 break test", request=request)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", lite_then_flip)
    run(registry(), "web_search", {"query": QUERY})
    assert len(sent) >= 1  # the first request did go out with the modes off, as it should
    assert after_flip == [], f"query sent after privacy mode was switched on: {after_flip}"


# ---------------------------------------------------------------------------------------------------------------------
# Check breaks: build/checks/f08.py's network hook misses ways out, so a leaking product still passes the exam
# ---------------------------------------------------------------------------------------------------------------------

def _hook_child(tmp_path, body: str) -> list[str]:
    """Run body in a child with the check's sitecustomize hook loaded; return the hook's network log lines."""
    sys.path.insert(0, str(ROOT / "build" / "checks"))
    try:
        import f08 as check
    finally:
        sys.path.pop(0)
    hook = tmp_path / "hook"
    hook.mkdir()
    (hook / "sitecustomize.py").write_text(check.HOOK, encoding="utf-8")
    log = tmp_path / "net.jsonl"
    env = {k: os.environ[k] for k in ("PATH", "TMPDIR", "SYSTEMROOT") if k in os.environ}
    env.update({"PYTHONPATH": str(hook), "F08_NETLOG": str(log), "HOME": str(tmp_path), "PYTHONDONTWRITEBYTECODE": "1"})
    proc = subprocess.run([sys.executable, "-c", textwrap.dedent(body)], env=env, capture_output=True, text=True,
                          timeout=60, check=False)
    assert proc.returncode == 0, proc.stderr
    lines = log.read_text(encoding="utf-8").splitlines() if log.is_file() else []
    assert any('"hook_loaded"' in line for line in lines), "the check's hook did not load"
    return [line for line in lines if '"hook_loaded"' not in line]


def test_check_hook_lets_dns_lookups_of_names_starting_127_through(tmp_path):
    """The hook treats any host starting with "127." as local, names included, so getaddrinfo("127.<data>.evil.example")
    goes to the real resolver unrecorded: a product can put the query in a DNS name and still pass every scenario.
    The child stubs the C resolver, so nothing is really looked up."""
    lines = _hook_child(tmp_path, """
        import _socket, socket
        reached = []
        def stub(*a, **k):
            reached.append(a[0])
            raise _socket.gaierror(_socket.EAI_NONAME, "stub resolver")
        _socket.getaddrinfo = stub
        try:
            socket.getaddrinfo("127.f08-secret-query.evil.example", 80)
        except OSError:
            pass
        print("REACHED" if reached else "BLOCKED")
        import sys; sys.exit(0)
    """)
    assert lines, "a DNS lookup of 127.f08-secret-query.evil.example was neither recorded nor refused by the hook"


def test_check_hook_misses_udp_sendmsg(tmp_path):
    """The hook wraps sendto but not sendmsg, so a UDP datagram to an outside address is unrecorded. The child sends
    to 255.255.255.255 without SO_BROADCAST, which the kernel refuses locally (EACCES): no packet leaves.
    Shown end to end: a product copy whose web_search also sendmsg'd the query in privacy mode passed the real check,
    60 of 60 sub-checks."""
    lines = _hook_child(tmp_path, """
        import socket
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.sendmsg([b"f08-secret-query"], [], 0, ("255.255.255.255", 9))
        except OSError:
            pass
        s.close()
    """)
    assert lines, "a UDP sendmsg to an outside address was neither recorded nor refused by the hook"
