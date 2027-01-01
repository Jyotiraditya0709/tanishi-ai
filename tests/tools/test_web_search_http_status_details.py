"""tanishi.tools.web_search: what an HTTP error status does to web_search and fetch_webpage (F02 contract).

- A status of 400 or more is an error; 399 and below are not. The message carries the status code and, when the
  status has one, its reason phrase.
- web_search reads results from the lite page only when it did not answer with an error. When the lite page
  failed, the Instant Answer API's results still answer the search; with none, the search is a failure.
- The Instant Answer API fallback says why it could not answer: an error status, something other than a JSON
  object, or an exception (by type name).

No request leaves the machine: httpx.AsyncClient is replaced by a scripted fake.
"""
import asyncio
from typing import ClassVar

import httpx
import pytest

from tanishi.tools import web_search
from tanishi.tools.registry import ToolFailure

LITE_PAGE = ('<table><tr><td><a rel="nofollow" href="https://example.org/a" class="result-link">Example A</a>'
             '</td></tr><tr><td class="result-snippet">About A</td></tr></table>')


@pytest.fixture(autouse=True)
def _offline_safe(tmp_path, monkeypatch):
    monkeypatch.setenv("TANISHI_HOME", str(tmp_path / ".tanishi"))
    monkeypatch.setattr(web_search, "CACHE_PATH", tmp_path / "search_cache.json")
    monkeypatch.setattr(web_search, "web_block_reason", lambda what: None)


def response(status, text="", url="https://example.org/"):
    return httpx.Response(status, text=text, request=httpx.Request("GET", url))


class FakeClient:
    """Answers post() (the lite page) and get() (the API or a page) from a script; records what was asked."""

    script: ClassVar[dict] = {}
    asked: ClassVar[list] = []

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, **kwargs):
        return self._answer("post", url)

    async def get(self, url, **kwargs):
        return self._answer("get", url)

    def _answer(self, method, url):
        FakeClient.asked.append((method, url))
        answer = FakeClient.script[method]
        if isinstance(answer, BaseException):
            raise answer
        return answer


@pytest.fixture
def client(monkeypatch):
    FakeClient.script = {}
    FakeClient.asked = []
    monkeypatch.setattr(web_search.httpx, "AsyncClient", FakeClient)
    return FakeClient


# ---------------------------------------------------------------- _http_error

@pytest.mark.parametrize("status, expected", [
    (200, None),
    (399, None),
    (400, "h answered HTTP 400 Bad Request"),
    (401, "h answered HTTP 401 Unauthorized"),
    (503, "h answered HTTP 503 Service Unavailable"),
    (599, "h answered HTTP 599"),  # no reason phrase for this status
])
def test_http_error_starts_at_400_and_names_the_reason(status, expected):
    assert web_search._http_error("h", response(status)) == expected


# ---------------------------------------------------------------- web_search

def test_a_good_lite_page_answers_without_the_api(client):
    client.script = {"post": response(200, LITE_PAGE)}
    out = asyncio.run(web_search.web_search("example"))
    assert not isinstance(out, ToolFailure)
    assert "Example A" in out and "https://example.org/a" in out
    assert [m for m, _ in client.asked] == ["post"]


def test_api_results_answer_a_search_whose_lite_page_failed(client):
    client.script = {"post": response(503, LITE_PAGE),
                     "get": response(200, '{"AbstractText": "An instant answer", "Heading": "Example",'
                                          ' "AbstractURL": "https://example.org/abstract"}')}
    out = asyncio.run(web_search.web_search("example"))
    assert not isinstance(out, ToolFailure)
    assert "An instant answer" in out and "Example A" not in out  # the error page's links are not results


def test_a_failed_lite_page_with_no_api_answer_is_a_failure(client):
    client.script = {"post": response(503), "get": response(200, "{}")}
    out = asyncio.run(web_search.web_search("example"))
    assert isinstance(out, ToolFailure) and out.kind == "bad_status"
    assert out == "Search failed: lite.duckduckgo.com answered HTTP 503 Service Unavailable"


# ---------------------------------------------------------------- _search_ddg_api

def test_api_error_status_is_its_reason(client):
    client.script = {"get": response(500, '{"AbstractText": "ignored"}')}
    assert asyncio.run(web_search._search_ddg_api("q", 5)) == (
        [], "api.duckduckgo.com answered HTTP 500 Internal Server Error")


def test_api_good_answer_has_results_and_no_reason(client):
    client.script = {"get": response(200, '{"AbstractText": "Text", "Heading": "H", "AbstractURL": "https://x.org/"}')}
    results, why = asyncio.run(web_search._search_ddg_api("q", 5))
    assert why is None and results == [{"title": "H", "url": "https://x.org/", "snippet": "Text"}]


def test_api_answer_that_is_not_an_object_is_its_reason(client):
    client.script = {"get": response(200, '["a list"]')}
    assert asyncio.run(web_search._search_ddg_api("q", 5)) == (
        [], "api.duckduckgo.com answered with something other than a JSON object")


def test_api_exception_is_named_by_its_type(client):
    client.script = {"get": httpx.ConnectError("refused")}
    assert asyncio.run(web_search._search_ddg_api("q", 5)) == ([], "api.duckduckgo.com: ConnectError")


# ---------------------------------------------------------------- fetch_webpage

@pytest.mark.parametrize("status, message", [
    (400, "Failed to fetch https://example.org/p: HTTP 400 Bad Request"),
    (404, "Failed to fetch https://example.org/p: HTTP 404 Not Found"),
    (599, "Failed to fetch https://example.org/p: HTTP 599"),
])
def test_fetch_webpage_error_status_is_a_failure(client, status, message):
    client.script = {"get": response(status, "<p>error page</p>")}
    out = asyncio.run(web_search.fetch_webpage("https://example.org/p"))
    assert isinstance(out, ToolFailure) and out.kind == "bad_status" and out == message


def test_fetch_webpage_below_400_is_the_page(client):
    client.script = {"get": response(399, "<p>the page text</p>")}
    out = asyncio.run(web_search.fetch_webpage("https://example.org/p"))
    assert not isinstance(out, ToolFailure) and "the page text" in out
