"""Web search and page fetching in privacy and offline mode: refused before anything is sent, cache still served."""
import asyncio
import types

import httpx
import pytest

from tanishi import core
from tanishi.core.privacy import web_block_reason
from tanishi.tools import browser_agent, self_improve, web_search
from tanishi.tools.registry import ToolDefinition, ToolRegistry

QUERY = "unique-query-for-f08"
URL = "https://f08.example/page"


@pytest.fixture
def sent(monkeypatch, tmp_path):
    """Every outgoing httpx request is recorded and refused; the search cache is private to the test."""
    requests = []

    class Recorder:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, **kw):
            requests.append((url, kw))
            raise httpx.ConnectError("refused by test")

        get = post

    monkeypatch.setattr(httpx, "AsyncClient", Recorder)
    monkeypatch.setattr(web_search, "CACHE_PATH", tmp_path / "search_cache.json")
    monkeypatch.delenv("TANISHI_OFFLINE", raising=False)
    monkeypatch.setattr(core, "_config", types.SimpleNamespace(offline_mode=False, privacy_mode=False))
    return requests


def call(handler, payload):
    registry = ToolRegistry()
    registry.register(ToolDefinition(name="t", description="", input_schema={}, handler=handler, timeout_override=0))
    return asyncio.run(registry.execute("t", payload))


def set_modes(monkeypatch, privacy=False, offline=False):
    monkeypatch.setattr(core, "_config", types.SimpleNamespace(offline_mode=offline, privacy_mode=privacy))


@pytest.mark.parametrize(("privacy", "offline", "word"), [(True, False, "privacy"), (False, True, "offline")])
def test_fetch_and_search_are_refused_before_sending(sent, monkeypatch, privacy, offline, word):
    set_modes(monkeypatch, privacy, offline)
    for handler, payload in [(web_search.web_search, {"query": QUERY}), (web_search.fetch_webpage, {"url": URL})]:
        result = call(handler, payload)
        assert (result.success, result.output) == (False, "")
        assert word in result.error.lower()
        assert QUERY not in result.error
        assert URL not in result.error
    assert sent == []


def test_environment_flag_turns_offline_on(sent, monkeypatch):
    monkeypatch.setenv("TANISHI_OFFLINE", "1")
    result = call(web_search.fetch_webpage, {"url": URL})
    assert not result.success
    assert "offline" in result.error.lower()
    assert sent == []


def test_modes_are_read_at_call_time(sent, monkeypatch):
    assert "Failed to fetch" in call(web_search.fetch_webpage, {"url": URL}).error
    assert len(sent) == 1
    set_modes(monkeypatch, privacy=True)
    assert "privacy" in call(web_search.fetch_webpage, {"url": URL}).error
    assert len(sent) == 1
    set_modes(monkeypatch)
    call(web_search.fetch_webpage, {"url": URL})
    assert len(sent) == 2


@pytest.mark.parametrize(("privacy", "offline"), [(True, False), (False, True)])
def test_cached_search_is_served_without_the_network(sent, monkeypatch, privacy, offline):
    web_search._cache_put(QUERY, "cached answer")
    set_modes(monkeypatch, privacy, offline)
    result = call(web_search.web_search, {"query": QUERY})
    assert result.success
    assert result.output == "[cached] cached answer"
    other = call(web_search.web_search, {"query": "something entirely different, never searched"})
    assert not other.success
    assert sent == []


def test_fetch_has_no_cache_exception(sent, monkeypatch):
    web_search._cache_put(URL, "page text")
    set_modes(monkeypatch, offline=True)
    assert not call(web_search.fetch_webpage, {"url": URL}).success
    assert sent == []


def test_other_web_tools_are_gated_too(sent, monkeypatch):
    set_modes(monkeypatch, offline=True)
    for handler, payload in [
        (browser_agent.browse_url, {"url": URL}),
        (browser_agent.browser_search, {"query": QUERY}),
        (self_improve.scan_github_trending, {"topic": QUERY}),
    ]:
        result = call(handler, payload)
        assert not result.success
        assert "offline" in result.error.lower()
    assert sent == []


def test_reason_is_empty_when_modes_are_off(sent):
    assert web_block_reason("Web search") == ""
