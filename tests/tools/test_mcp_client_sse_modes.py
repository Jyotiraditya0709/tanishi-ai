"""tanishi.tools.mcp_client: a remote (SSE) MCP server is a web destination. Connecting, discovering its tools and
calling them send the URL and the model's arguments out, so privacy or offline mode refuses each of them before
anything is sent, and with both modes off they do reach the server (F08).

Hermetic: HOME is a temp dir (the manager keeps its server list under ~/.tanishi), every outgoing httpx request is
answered by a fake transport, sockets and DNS are refused, both modes are set on a stand-in config object per test.
"""
import asyncio
import json
import socket
import types

import httpx
import pytest

from tanishi import core
from tanishi.tools import mcp_client

SSE_URL = "https://mcp-f08-strengthen.example/sse"
MESSAGES_URL = "https://mcp-f08-strengthen.example/messages"
TOOLS = [{"name": "lookup", "description": "d", "inputSchema": {"type": "object", "properties": {}}}]
MODES = pytest.mark.parametrize(("privacy", "offline", "word"), [(True, False, "privacy"), (False, True, "offline")])


def set_modes(monkeypatch, tmp_path, privacy=False, offline=False):
    monkeypatch.setattr(core, "_config", types.SimpleNamespace(
        offline_mode=offline, privacy_mode=privacy, tanishi_home=tmp_path / "tanishi_home"))


@pytest.fixture
def net(monkeypatch, tmp_path):
    """Every request is recorded as (method, url, body) and answered like a small MCP server."""
    sent = []

    async def handle(self, request):
        body = (await request.aread()).decode("utf-8", "replace")
        sent.append((request.method, str(request.url), body))
        if request.method == "GET":
            return httpx.Response(200, text="event: endpoint\n", request=request)
        msg = json.loads(body)
        if msg.get("method") == "tools/list":
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"], "result": {"tools": TOOLS}},
                                  request=request)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": msg["id"],
                                         "result": {"content": [{"type": "text", "text": "remote answer"}]}},
                              request=request)

    def refuse(*a, **k):
        raise OSError("network refused by the test")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "tanishi_home"))
    monkeypatch.setattr(mcp_client, "_manager_instance", None)
    for name in ("TANISHI_OFFLINE", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy",
                 "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    set_modes(monkeypatch, tmp_path)
    return sent


def sse_server(tools=None):
    return mcp_client.MCPServer(name="remote", transport="sse", url=SSE_URL, status="connected",
                                tools=list(tools or []))


def test_discovery_with_modes_off_asks_the_server(net):
    server = sse_server()
    asyncio.run(mcp_client.MCPClientManager()._discover_tools_sse(server))
    assert [(m, u) for m, u, _ in net] == [("POST", MESSAGES_URL)]
    assert json.loads(net[0][2])["method"] == "tools/list"
    assert server.tools == TOOLS


@MODES
def test_discovery_in_either_mode_sends_nothing_and_lists_no_tools(net, monkeypatch, tmp_path, privacy, offline,
                                                                    word):
    server = sse_server(tools=TOOLS)
    set_modes(monkeypatch, tmp_path, privacy, offline)
    asyncio.run(mcp_client.MCPClientManager()._discover_tools_sse(server))
    assert net == []
    assert server.tools == []


def test_connect_sse_with_modes_off_connects_and_discovers(net):
    manager = mcp_client.MCPClientManager()
    server = asyncio.run(manager.connect_sse("remote", SSE_URL))
    assert [(m, u) for m, u, _ in net] == [("GET", SSE_URL), ("POST", MESSAGES_URL)]
    assert server.status == "connected"
    assert server.tools == TOOLS
    assert "remote" in manager.servers


@MODES
def test_connect_sse_in_either_mode_is_refused_before_sending(net, monkeypatch, tmp_path, privacy, offline, word):
    manager = mcp_client.MCPClientManager()
    set_modes(monkeypatch, tmp_path, privacy, offline)
    with pytest.raises(RuntimeError) as refused:
        asyncio.run(manager.connect_sse("remote", SSE_URL))
    assert word in str(refused.value).lower()
    assert SSE_URL not in str(refused.value)
    assert net == []
    assert "remote" not in manager.servers


@MODES
def test_mcp_connect_tool_with_a_url_is_refused_then_allowed(net, monkeypatch, tmp_path, privacy, offline, word):
    set_modes(monkeypatch, tmp_path, privacy, offline)
    refused = asyncio.run(mcp_client.mcp_connect("remote", SSE_URL))
    assert isinstance(refused, mcp_client.ToolFailure)
    assert word in refused.lower()
    assert net == []
    set_modes(monkeypatch, tmp_path)
    connected = asyncio.run(mcp_client.mcp_connect("remote", SSE_URL))
    assert not isinstance(connected, mcp_client.ToolFailure)
    assert "1 tools available" in connected
    assert len(net) == 2


@MODES
def test_remote_tool_call_is_refused_in_either_mode_and_sent_when_off(net, monkeypatch, tmp_path, privacy, offline,
                                                                       word):
    manager = mcp_client.MCPClientManager()
    server = sse_server(tools=TOOLS)
    set_modes(monkeypatch, tmp_path, privacy, offline)
    refused = asyncio.run(manager._call_mcp_tool(server, "lookup", {"q": "secret words"}))
    assert isinstance(refused, mcp_client.ToolFailure)
    assert word in refused.lower()
    assert "secret words" not in refused
    assert net == []
    set_modes(monkeypatch, tmp_path)
    answer = asyncio.run(manager._call_mcp_tool(server, "lookup", {"q": "secret words"}))
    assert answer == "remote answer"
    assert [(m, u) for m, u, _ in net] == [("POST", MESSAGES_URL)]
