"""The scouts' only door to the network: a private ToolRegistry whose single web tool does a bounded GET.

Every fetch goes through `ToolRegistry.execute()`, so the Warden is asked first (it fails closed) and the call is
recorded as a tool_call / tool_result pair. The tool is registered as `fetch_webpage`, the name the policy already
allows ("read a public web page"); this private copy returns the raw body (a feed is XML, so the registry's own
tag-stripping tool would ruin it) and enforces the scout rules itself:

- only `http` and `https`, and only an origin (scheme, host, port) the caller listed: the feeds' own origins;
- the system proxies are never used (`trust_env=False`);
- a redirect is followed only inside the same origin, at most three times;
- at most `max_bytes` of body are read, and the body is decoded as UTF-8.

What comes back is text to be read as data. Nothing here interprets it.
"""
from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import httpx

from tanishi.tools.registry import ToolDefinition, ToolFailure, ToolRegistry

TOOL_NAME = "fetch_webpage"
MAX_REDIRECTS = 3
DEFAULT_MAX_BYTES = 1_000_000
TIMEOUT_S = 15.0
USER_AGENT = "tanishi-research-scout/1 (+reads primary sources; text is data)"
_DEFAULT_PORTS = {"http": 80, "https": 443}


def origin_of(url: str) -> tuple[str, str, int] | None:
    """(scheme, host, port) of an http(s) URL, or None when it is not one."""
    try:
        parts = urlsplit(url)
        scheme = parts.scheme.lower()
        if scheme not in _DEFAULT_PORTS or not parts.hostname:
            return None
        return scheme, parts.hostname.lower(), parts.port or _DEFAULT_PORTS[scheme]
    except ValueError:
        return None


def same_origin(a: str, b: str) -> bool:
    oa, ob = origin_of(a), origin_of(b)
    return oa is not None and oa == ob


@dataclass(frozen=True)
class Page:
    url: str
    status: int
    text: str


class FetchRefused(Exception):
    """The page was not fetched (refused by the Warden or the scout rules, or the request failed)."""


def _make_handler(allowed: frozenset[tuple[str, str, int]]):
    async def fetch_webpage(url: str, max_length: int = DEFAULT_MAX_BYTES) -> str:
        if origin_of(url) not in allowed:
            return ToolFailure(f"refused: {url} is not on a configured origin", kind="denied")
        limit = max(1, min(int(max_length), 5_000_000))
        current = url
        async with httpx.AsyncClient(timeout=TIMEOUT_S, follow_redirects=False, trust_env=False,
                                     headers={"User-Agent": USER_AGENT}) as client:
            for _hop in range(MAX_REDIRECTS + 1):
                async with client.stream("GET", current) as resp:
                    if resp.status_code in (301, 302, 303, 307, 308) and resp.headers.get("location"):
                        nxt = urljoin(current, resp.headers["location"])
                        if not same_origin(url, nxt):
                            return ToolFailure(f"refused: a redirect left the origin of {url}", kind="denied")
                        current = nxt
                        continue
                    if resp.status_code >= 400:
                        return ToolFailure(f"HTTP {resp.status_code} for {current}", kind="bad_status")
                    body = bytearray()
                    async for chunk in resp.aiter_bytes():
                        body += chunk
                        if len(body) > limit:
                            del body[limit:]
                            break
                    return json.dumps({"url": current, "status": resp.status_code,
                                       "text": bytes(body).decode("utf-8", errors="replace")})
        return ToolFailure(f"too many redirects for {url}", kind="other")

    return fetch_webpage


class Fetcher:
    """Fetch pages for one tick. `origins` are the URLs whose origin may be contacted (the configured feeds)."""

    def __init__(self, origins: Iterable[str], *, actor: str = "l3.f25") -> None:
        allowed = frozenset(o for o in (origin_of(u) for u in origins) if o is not None)
        self.registry = ToolRegistry()
        self.registry.register(ToolDefinition(
            name=TOOL_NAME,
            description="Fetch one page from a configured origin and return its raw body as text.",
            input_schema={"type": "object", "properties": {"url": {"type": "string"},
                                                           "max_length": {"type": "integer"}},
                          "required": ["url"]},
            handler=_make_handler(allowed), category="search", risk_level="low", timeout_override=0))
        self.actor = actor
        self.requests: list[str] = []

    async def get(self, url: str, max_bytes: int = DEFAULT_MAX_BYTES) -> Page:
        self.requests.append(url)
        result = await self.registry.execute(TOOL_NAME, {"url": url, "max_length": max_bytes}, actor=self.actor)
        if not result.success:
            raise FetchRefused(f"{url}: {result.error or 'failed'}")
        data = json.loads(result.output)
        return Page(url=data["url"], status=int(data["status"]), text=data["text"])
