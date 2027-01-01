"""Origins: `scheme://host:port`, compared exactly. `http://localhost:P` is not `http://127.0.0.1:P`."""
from __future__ import annotations

from urllib.parse import urlsplit

_DEFAULT_PORTS = {"http": 80, "https": 443, "ws": 80, "wss": 443}
_WEB_SCHEME = {"ws": "http", "wss": "https"}


def origin_of(url: str) -> tuple[str, str, int] | None:
    """(scheme, host, port) of an http(s) URL, or None for anything else (file:, data:, javascript:, a name without
    a host, a URL with credentials, or text that is not a URL). ws and wss count as http and https."""
    if not isinstance(url, str) or not url or any(c in url for c in "\r\n\t\x00"):
        return None
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return None
    scheme = (parts.scheme or "").lower()
    scheme = _WEB_SCHEME.get(scheme, scheme)
    host = (parts.hostname or "").rstrip(".").lower()
    if scheme not in ("http", "https") or not host or parts.username is not None or parts.password is not None:
        return None
    return scheme, host, port if port is not None else _DEFAULT_PORTS[scheme]


def normalize(origins: list[str]) -> frozenset[tuple[str, str, int]]:
    """The allowed origins as tuples. An entry that is not a plain origin is dropped (it allows nothing)."""
    out = set()
    for o in origins or []:
        parsed = origin_of(o) if isinstance(o, str) else None
        if parsed is not None:
            out.add(parsed)
    return frozenset(out)


def is_allowed(url: str, allowed: frozenset[tuple[str, str, int]]) -> bool:
    o = origin_of(url)
    return o is not None and o in allowed
