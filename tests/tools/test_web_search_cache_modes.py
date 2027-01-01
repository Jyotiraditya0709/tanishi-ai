"""tanishi.tools.web_search: the offline search cache answers only the query that was searched, newest answer first,
and privacy or offline mode is read before each request that carries the query (F08 contract points 1, 2 and 4).

Hermetic: the search cache is a temp file, every outgoing httpx request is answered by a fake transport (or refused),
sockets and DNS are refused, both modes are set on a stand-in config object per test.
"""
import asyncio
import json
import socket
import types
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from tanishi import core
from tanishi.tools import web_search

QUERY = "f08-strengthen-unique-query"

LITE_HTML = (
    '<table><tr><td><a rel="nofollow" href="https://result.example/one" class="result-link">Result One</a></td></tr>'
    '<tr><td class="result-snippet">first snippet</td></tr></table>'
)


def set_modes(monkeypatch, tmp_path, privacy=False, offline=False):
    monkeypatch.setattr(core, "_config", types.SimpleNamespace(
        offline_mode=offline, privacy_mode=privacy, tanishi_home=tmp_path / "tanishi_home"))


@pytest.fixture
def net(monkeypatch, tmp_path):
    """Requests are recorded; `net.answer(request)` decides the response (default: refused)."""
    state = types.SimpleNamespace(sent=[], answer=None)

    async def handle(self, request):
        state.sent.append(str(request.url))
        if state.answer is None:
            raise httpx.ConnectError("refused by the test", request=request)
        return state.answer(request)

    def refuse(*a, **k):
        raise OSError("network refused by the test")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", handle)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(web_search, "CACHE_PATH", tmp_path / "search_cache.json")
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / "tanishi_home"))
    for name in ("TANISHI_OFFLINE", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy",
                 "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    set_modes(monkeypatch, tmp_path)
    return state


def write_cache(entries):
    web_search.CACHE_PATH.write_text(json.dumps({"entries": entries}), encoding="utf-8")


def stamp(days_ago=0.0, minutes_ago=0):
    now = datetime.now(UTC).replace(tzinfo=None)  # naive UTC, as the cache writes it
    return (now - timedelta(days=days_ago, minutes=minutes_ago)).isoformat()


# ---------------------------------------------------------------------------------------------------------------------
# _cache_lookup_fuzzy: the content cached for this query only
# ---------------------------------------------------------------------------------------------------------------------

def test_lookup_finds_the_query_behind_other_queries(net):
    """Entries for other queries before the matching one are skipped, not the end of the search."""
    write_cache([
        {"query": "something else entirely", "result": "other answer", "timestamp": stamp(minutes_ago=1)},
        {"query": "another unrelated query", "result": "another answer", "timestamp": stamp(minutes_ago=2)},
        {"query": QUERY, "result": "the cached answer", "timestamp": stamp(minutes_ago=3)},
    ])
    assert web_search._cache_lookup_fuzzy(QUERY) == "the cached answer"


def test_lookup_ignores_case_and_spacing_only(net):
    write_cache([{"query": "  Weather   in PARIS ", "result": "Paris: sunny", "timestamp": stamp(minutes_ago=1)}])
    assert web_search._cache_lookup_fuzzy("weather in paris") == "Paris: sunny"
    assert web_search._cache_lookup_fuzzy("weather in parma") is None


@pytest.mark.parametrize("newest_first", [True, False])
def test_lookup_answers_with_the_newest_entry_for_the_query(net, newest_first):
    entries = [
        {"query": QUERY, "result": "newest answer", "timestamp": stamp(minutes_ago=1)},
        {"query": QUERY, "result": "middle answer", "timestamp": stamp(minutes_ago=30)},
        {"query": QUERY, "result": "oldest answer", "timestamp": stamp(days_ago=2)},
    ]
    write_cache(entries if newest_first else list(reversed(entries)))
    assert web_search._cache_lookup_fuzzy(QUERY) == "newest answer"


def test_lookup_skips_expired_and_unreadable_entries(net):
    write_cache([
        {"query": QUERY, "result": "expired answer", "timestamp": stamp(days_ago=web_search.CACHE_TTL_DAYS + 1)},
        {"query": QUERY, "result": "unreadable stamp", "timestamp": "not a time"},
    ])
    assert web_search._cache_lookup_fuzzy(QUERY) is None
    write_cache([
        {"query": QUERY, "result": "expired answer", "timestamp": stamp(days_ago=web_search.CACHE_TTL_DAYS + 1)},
        {"query": QUERY, "result": "fresh answer", "timestamp": stamp(days_ago=1)},
    ])
    assert web_search._cache_lookup_fuzzy(QUERY) == "fresh answer"


def test_lookup_on_an_empty_cache_is_none(net):
    assert web_search._cache_lookup_fuzzy(QUERY) is None


def test_put_then_lookup_round_trips(net):
    web_search._cache_put(QUERY, "first answer")
    assert web_search._cache_lookup_fuzzy(QUERY.upper()) == "first answer"


# ---------------------------------------------------------------------------------------------------------------------
# web_search and fetch_webpage: the modes are read before each request
# ---------------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize(("privacy", "offline", "word"), [(True, False, "privacy"), (False, True, "offline")])
def test_blocked_search_serves_only_this_querys_cache(net, monkeypatch, tmp_path, privacy, offline, word):
    write_cache([
        {"query": "some other query", "result": "other answer", "timestamp": stamp(minutes_ago=1)},
        {"query": QUERY, "result": "older answer", "timestamp": stamp(minutes_ago=20)},
        {"query": QUERY, "result": "newer answer", "timestamp": stamp(minutes_ago=10)},
    ])
    set_modes(monkeypatch, tmp_path, privacy, offline)
    assert asyncio.run(web_search.web_search(QUERY)) == "[cached] newer answer"
    missing = asyncio.run(web_search.web_search("never searched before"))
    assert isinstance(missing, web_search.ToolFailure)
    assert word in missing.lower()
    assert "never searched before" not in missing
    assert net.sent == []


def test_search_with_modes_off_sends_the_query_and_caches_the_answer(net):
    net.answer = lambda request: httpx.Response(200, html=LITE_HTML, request=request)
    out = asyncio.run(web_search.web_search(QUERY))
    assert not isinstance(out, web_search.ToolFailure)
    assert "Result One" in out
    assert net.sent == ["https://lite.duckduckgo.com/lite/"]
    assert web_search._cache_lookup_fuzzy(QUERY) == out


def test_fallback_runs_when_the_modes_stay_off(net):
    """No results on the lite page: the API fallback is asked, with the query."""
    net.answer = lambda request: (httpx.Response(200, html="<html>nothing</html>", request=request)
                                  if "lite" in str(request.url) else httpx.Response(200, json={}, request=request))
    out = asyncio.run(web_search.web_search(QUERY))
    assert len(net.sent) == 2
    assert net.sent[1].startswith("https://api.duckduckgo.com/")
    assert QUERY in net.sent[1]
    assert "No results" in out


@pytest.mark.parametrize(("privacy", "offline", "word"), [(True, False, "privacy"), (False, True, "offline")])
def test_mode_switched_on_during_the_first_request_stops_the_fallback(net, monkeypatch, tmp_path, privacy, offline,
                                                                       word):
    def answer(request):
        set_modes(monkeypatch, tmp_path, privacy, offline)
        return httpx.Response(200, html="<html>nothing</html>", request=request)

    net.answer = answer
    out = asyncio.run(web_search.web_search(QUERY))
    assert isinstance(out, web_search.ToolFailure)
    assert word in out.lower()
    assert net.sent == ["https://lite.duckduckgo.com/lite/"]


@pytest.mark.parametrize(("privacy", "offline", "word"), [(True, False, "privacy"), (False, True, "offline")])
def test_fetch_is_refused_in_either_mode_and_allowed_when_off(net, monkeypatch, tmp_path, privacy, offline, word):
    net.answer = lambda request: httpx.Response(200, html="<p>page text</p>", request=request)
    url = "https://f08-strengthen.example/page"
    assert "page text" in asyncio.run(web_search.fetch_webpage(url))
    assert net.sent == [url]
    set_modes(monkeypatch, tmp_path, privacy, offline)
    refused = asyncio.run(web_search.fetch_webpage(url))
    assert isinstance(refused, web_search.ToolFailure)
    assert word in refused.lower()
    assert net.sent == [url]
