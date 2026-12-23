"""
Tanishi Web Search — Eyes on the internet.

Uses DuckDuckGo Lite (no API key needed) and httpx for web fetching.
Tanishi can search the web, read pages, and stay informed.
"""

import re
import json
import httpx
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import quote_plus, urljoin
from typing import Optional

from tanishi.core.privacy import web_block_reason
from tanishi.tools.registry import ToolDefinition, ToolFailure


# ============================================================
# Search Engine (DuckDuckGo Lite — no API key required)
# ============================================================

CACHE_PATH = Path(__file__).resolve().parent / "search_cache.json"
CACHE_MAX_ENTRIES = 500
CACHE_TTL_DAYS = 7


def _load_cache() -> dict:
    if not CACHE_PATH.exists():
        return {"entries": []}
    try:
        data = json.loads(CACHE_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("entries"), list):
            return data
    except Exception:
        pass
    return {"entries": []}


def _save_cache(entries: list[dict]) -> None:
    entries = sorted(entries, key=lambda e: e.get("timestamp", ""), reverse=True)[:CACHE_MAX_ENTRIES]
    CACHE_PATH.write_text(json.dumps({"entries": entries}, ensure_ascii=False, indent=2), encoding="utf-8")


def _cache_put(query: str, result: str) -> None:
    now = datetime.utcnow().isoformat()
    cache = _load_cache()
    entries = [e for e in cache.get("entries", []) if isinstance(e, dict)]
    entries.append({"query": query, "result": result, "timestamp": now})
    _save_cache(entries)


def _normalize_query(query: str) -> str:
    return " ".join(str(query).split()).lower()


def _cache_lookup_fuzzy(query: str) -> str | None:
    """The cached answer for this same query (case and spacing aside), or None.

    The name is kept from when this also served "similar" queries (SequenceMatcher ratio >= 0.72). That answered
    queries that were never searched with another query's results ("weather in parma" got the cached "paris"
    answer), which F08 contract point 4 forbids: a cache hit must be the content cached for this query.
    """
    cache = _load_cache()
    entries = [e for e in cache.get("entries", []) if isinstance(e, dict)]
    cutoff = datetime.utcnow() - timedelta(days=CACHE_TTL_DAYS)
    q = _normalize_query(query)
    best = None
    best_dt = None
    for e in entries:
        if _normalize_query(e.get("query", "")) != q:
            continue
        ts = str(e.get("timestamp", ""))
        try:
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00")).replace(tzinfo=None)
        except Exception:
            continue
        if dt < cutoff:
            continue
        if best_dt is None or dt > best_dt:
            best, best_dt = e, dt
    return str(best.get("result", "")) if best is not None else None


async def web_search(query: str, max_results: int = 5) -> str:
    """
    Search the web using DuckDuckGo.
    Returns formatted search results.
    """
    # Privacy and offline mode are read now, not at import: /privacy flips them while Tanishi runs. An answer already
    # in the local cache is still served (it never leaves the machine); anything else would send the query out.
    if blocked := web_block_reason("Web search"):
        cached = _cache_lookup_fuzzy(query)
        if cached:
            return f"[cached] {cached}"
        return ToolFailure(f"{blocked} I can only use what I already know, what is in memory or an earlier cached search.")

    try:
        url = "https://lite.duckduckgo.com/lite/"
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        }

        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            resp = await client.post(url, data={"q": query}, headers=headers)
            html = resp.text

        # Parse results from DuckDuckGo Lite HTML; an error page has none, and is not an empty answer
        lite_error = _http_error("lite.duckduckgo.com", resp)
        results = [] if lite_error else _parse_ddg_lite(html, max_results)

        api_error = None
        if not results:
            # Fallback: try DuckDuckGo API. That is a second request carrying the query, so the modes are read again:
            # /privacy may have been switched on while the first request was in flight.
            if blocked := web_block_reason("Web search"):
                return ToolFailure(blocked)
            results, api_error = await _search_ddg_api(query, max_results)

        if not results and lite_error:
            # The lite page is the search; the API only has instant answers, so its empty answer cannot stand
            # in for a search that failed. Say why we could not search instead of "no results".
            return ToolFailure("Search failed: " + "; ".join(e for e in (lite_error, api_error) if e),
                               kind="bad_status")

        if not results:
            return f"No results found for '{query}'. The internet is being shy today."

        output_lines = [f"Search results for: {query}\n"]
        for i, r in enumerate(results, 1):
            output_lines.append(f"{i}. {r['title']}")
            output_lines.append(f"   URL: {r['url']}")
            if r.get("snippet"):
                output_lines.append(f"   {r['snippet']}")
            output_lines.append("")

        out = "\n".join(output_lines)
        _cache_put(query, out)
        return out

    except Exception as e:
        return ToolFailure(f"Search failed: {str(e)}. Even Google goes down sometimes.")


def _parse_ddg_lite(html: str, max_results: int) -> list[dict]:
    """Parse DuckDuckGo Lite HTML results."""
    results = []

    # Find result links — DDG Lite uses simple table structure
    link_pattern = re.compile(
        r'<a[^>]+rel="nofollow"[^>]+href="([^"]+)"[^>]*>\s*(.+?)\s*</a>',
        re.DOTALL
    )
    snippet_pattern = re.compile(
        r'<td[^>]*class="result-snippet"[^>]*>\s*(.+?)\s*</td>',
        re.DOTALL
    )

    links = link_pattern.findall(html)
    snippets = snippet_pattern.findall(html)

    for i, (url, title) in enumerate(links[:max_results]):
        title = re.sub(r'<[^>]+>', '', title).strip()
        snippet = ""
        if i < len(snippets):
            snippet = re.sub(r'<[^>]+>', '', snippets[i]).strip()

        if url.startswith("//duckduckgo.com/l/"):
            # Extract actual URL from DDG redirect
            actual_url = re.search(r'uddg=([^&]+)', url)
            if actual_url:
                from urllib.parse import unquote
                url = unquote(actual_url.group(1))

        if title and url and not url.startswith("//duckduckgo"):
            results.append({"title": title, "url": url, "snippet": snippet})

    return results


def _http_error(host: str, resp: "httpx.Response") -> str | None:
    """The failure text for an HTTP error status (4xx or 5xx) from `host`, else None."""
    if resp.status_code < 400:
        return None
    reason = f" {resp.reason_phrase}" if resp.reason_phrase else ""
    return f"{host} answered HTTP {resp.status_code}{reason}"


async def _search_ddg_api(query: str, max_results: int) -> tuple[list[dict], str | None]:
    """Fallback: DuckDuckGo Instant Answer API. Returns (results, why it could not answer, or None)."""
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                "https://api.duckduckgo.com/",
                params={"q": query, "format": "json", "no_html": 1, "skip_disambig": 1},
            )
            error = _http_error("api.duckduckgo.com", resp)
            if error:
                return [], error
            data = resp.json()
        if not isinstance(data, dict):
            return [], "api.duckduckgo.com answered with something other than a JSON object"

        results = []

        # Abstract
        if data.get("AbstractText"):
            results.append({
                "title": data.get("Heading", query),
                "url": data.get("AbstractURL", ""),
                "snippet": data["AbstractText"][:300],
            })

        # Related topics
        for topic in data.get("RelatedTopics", [])[:max_results - len(results)]:
            if isinstance(topic, dict) and topic.get("FirstURL"):
                results.append({
                    "title": topic.get("Text", "")[:80],
                    "url": topic["FirstURL"],
                    "snippet": topic.get("Text", "")[:200],
                })

        return results, None
    except Exception as e:
        return [], f"api.duckduckgo.com: {type(e).__name__}"


# ============================================================
# Web Page Fetcher — Read any URL
# ============================================================

async def fetch_webpage(url: str, max_length: int = 5000) -> str:
    """
    Fetch and extract text content from a webpage.
    Returns cleaned text content. Refused in privacy or offline mode: there is no cache for pages.
    """
    if blocked := web_block_reason("Fetching a web page"):
        return ToolFailure(blocked)
    try:
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
        }

        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            resp = await client.get(url, headers=headers)
            if resp.status_code >= 400:  # an error page is not the page that was asked for
                reason = f" {resp.reason_phrase}" if resp.reason_phrase else ""
                return ToolFailure(f"Failed to fetch {url}: HTTP {resp.status_code}{reason}", kind="bad_status")
            html = resp.text

        # Basic HTML to text conversion
        text = _html_to_text(html)

        if len(text) > max_length:
            text = text[:max_length] + "\n\n[... content truncated ...]"

        return f"Content from {url}:\n\n{text}"

    except Exception as e:
        return ToolFailure(f"Failed to fetch {url}: {str(e)}")


def _html_to_text(html: str) -> str:
    """Basic HTML to text conversion."""
    # Remove scripts and styles
    html = re.sub(r'<script[^>]*>.*?</script>', '', html, flags=re.DOTALL)
    html = re.sub(r'<style[^>]*>.*?</style>', '', html, flags=re.DOTALL)
    html = re.sub(r'<nav[^>]*>.*?</nav>', '', html, flags=re.DOTALL)
    html = re.sub(r'<footer[^>]*>.*?</footer>', '', html, flags=re.DOTALL)

    # Convert common elements
    html = re.sub(r'<br\s*/?>', '\n', html)
    html = re.sub(r'<p[^>]*>', '\n\n', html)
    html = re.sub(r'<h[1-6][^>]*>', '\n\n## ', html)
    html = re.sub(r'</h[1-6]>', '\n', html)
    html = re.sub(r'<li[^>]*>', '\n• ', html)

    # Remove remaining tags
    html = re.sub(r'<[^>]+>', '', html)

    # Clean up whitespace
    html = re.sub(r'\n\s*\n\s*\n', '\n\n', html)
    html = re.sub(r'  +', ' ', html)

    return html.strip()


# ============================================================
# Tool Definitions for Registry
# ============================================================

def get_web_tools() -> list[ToolDefinition]:
    """Return web-related tool definitions."""
    return [
        ToolDefinition(
            name="web_search",
            description="Search the internet using DuckDuckGo. Use this when you need current information, news, facts, or anything not in your training data. Returns titles, URLs, and snippets.",
            input_schema={
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "The search query. Be specific for better results.",
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "Maximum number of results to return (1-10).",
                        "default": 5,
                    },
                },
                "required": ["query"],
            },
            handler=web_search,
            category="search",
            risk_level="low",
            timeout_override=0,
        ),
        ToolDefinition(
            name="fetch_webpage",
            description="Fetch and read the text content of a webpage URL. Use this after web_search to read full articles, documentation, or any web page. Returns cleaned text content.",
            input_schema={
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "The full URL to fetch (must start with http:// or https://).",
                    },
                    "max_length": {
                        "type": "integer",
                        "description": "Maximum characters to return.",
                        "default": 5000,
                    },
                },
                "required": ["url"],
            },
            handler=fetch_webpage,
            category="search",
            risk_level="low",
            timeout_override=0,
        ),
    ]
