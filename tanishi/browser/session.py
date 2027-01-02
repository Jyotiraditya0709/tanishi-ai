"""The browser session: one Chromium in a fresh profile, driven from a thread this module owns.

Why a thread with its own event loop: Playwright is not thread-safe and its sync API raises inside a running loop.
The async API on one private loop keeps routes, dialogs and timers alive between calls, so a page that polls its
server is stopped the moment offline or privacy mode goes on, not only when we next call Playwright.

Boundaries enforced here, in code (the model never decides them):
- the profile is a new folder under TANISHI_HOME, never the owner's browser profile; the process gets a short
  environment; no remote debugging port (Playwright talks over a pipe);
- every request goes through `_route`: off-origin, popup and non-http requests are aborted, and redirects are
  followed by us, hop by hop, so a redirect from an allowed URL to a foreign one is never sent;
- privacy and offline mode are read at each request and by a watchdog that closes the browser;
- dialogs are never accepted.
"""
from __future__ import annotations

import asyncio
import atexit
import fnmatch
import html
import logging
import os
import shutil
import threading
import time
import uuid
from collections.abc import Coroutine
from concurrent.futures import Future
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

from tanishi.browser import origins, snapshot
from tanishi.core.privacy import cloud_block_reason

logger = logging.getLogger(__name__)

NAV_TIMEOUT_MS = 15_000
ACT_TIMEOUT_MS = 6_000
VERIFY_WAIT_S = 4.0
SETTLE_S = 0.3
MAX_REDIRECTS = 10
ENV_KEEP = ("HOME", "PATH", "TMPDIR", "LANG", "LC_ALL")
WATCHDOG_S = 0.2
# WebRTC's STUN/TURN traffic leaves from the network service, past the route guard: the page gets none of it.
_NO_WEBRTC = """(() => {
  for (const n of ['RTCPeerConnection', 'webkitRTCPeerConnection', 'RTCDataChannel', 'RTCSessionDescription']) {
    try { Object.defineProperty(window, n, {value: undefined, configurable: false, writable: false}); } catch (e) {}
  }
  try { if (navigator.mediaDevices) Object.defineProperty(navigator, 'mediaDevices', {value: undefined}); } catch (e) {}
})();"""
_REDIRECT = (301, 302, 303, 307, 308)


class Refused(Exception):
    """The adapter will not do this (origin, mode, stale ref, wrong element). Nothing happened in the browser."""

    def __init__(self, message: str, kind: str = "denied"):
        super().__init__(message)
        self.kind = kind


class Failed(Exception):
    """The action ran (or was tried) and did not give the expected state."""

    def __init__(self, message: str, kind: str = "other", evidence: dict | None = None):
        super().__init__(message)
        self.kind = kind
        self.evidence = evidence or {}


_LIVE: list[BrowserSession] = []


def _close_all() -> None:
    for s in _LIVE:
        try:
            s.close()
        except Exception:  # noqa: BLE001, S110 - exit path
            pass


atexit.register(_close_all)


def browser_home() -> Path:
    from tanishi.core_state.db import tanishi_home
    return tanishi_home() / "browser"


class BrowserSession:
    def __init__(self, allowed_origins: list[str]):
        self.allowed = origins.normalize(allowed_origins)
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ready = threading.Event()
        self._pw = None
        self._ctx = None
        self._page = None
        self._lock: asyncio.Lock | None = None
        self._watch: asyncio.Task | None = None
        self._epoch = 0
        self._refs: dict[str, tuple[str, str]] = {}
        self._refs_epoch = -1
        self.profile: Path | None = None
        self.closed_reason = ""
        _LIVE.append(self)

    # ------------------------------------------------------------ the thread

    def _start_thread(self) -> None:
        if self._thread is not None:
            return

        def run() -> None:
            loop = asyncio.new_event_loop()
            self._loop = loop
            asyncio.set_event_loop(loop)
            self._lock = asyncio.Lock()
            self._ready.set()
            loop.run_forever()
            loop.close()

        self._thread = threading.Thread(target=run, name="tanishi-browser", daemon=True)
        self._thread.start()
        self._ready.wait(5)

    def _submit(self, coro: Coroutine) -> Future:
        self._start_thread()
        assert self._loop is not None
        return asyncio.run_coroutine_threadsafe(coro, self._loop)

    async def run(self, coro_fn, *args) -> Any:
        """Run `coro_fn(*args)` on the browser thread, one at a time, and wait for it from the caller's loop.
        Shielded: a cancelled caller does not cancel a Playwright call half way (that is undefined behaviour)."""
        fut = self._submit(self._serialised(coro_fn, *args))
        return await asyncio.shield(asyncio.wrap_future(fut))

    async def _serialised(self, coro_fn, *args) -> Any:
        assert self._lock is not None
        async with self._lock:
            return await coro_fn(*args)

    def _profile_ready(self) -> None:
        """Called once the fresh profile folder exists and before the browser starts (a subclass may mark it)."""

    BROWSER_SENDS = False  # True: the request guard allows or refuses, and Chromium itself sends what is allowed
    EXTRA_LAUNCH_ARGS: tuple[str, ...] = ()  # a subclass may add launch flags (F17's reading session does)

    # ------------------------------------------------------------ launch and close

    def _blocked(self) -> str:
        try:
            return cloud_block_reason()
        except Exception:  # noqa: BLE001 - unreadable mode: fail closed
            return "privacy mode could not be read"

    async def _ensure(self) -> None:
        reason = self._blocked()
        if reason:
            raise Refused(f"Browser is unavailable: {reason}. Nothing was sent to the web.")
        if self._page is not None and not self._page.is_closed() and self._ctx is not None:
            return
        await self._teardown()
        from playwright.async_api import async_playwright

        self.closed_reason = ""
        base = browser_home()
        base.mkdir(parents=True, exist_ok=True)
        os.chmod(base, 0o700)
        self._prune(base)
        self.profile = base / f"profile-{uuid.uuid4().hex}"
        self.profile.mkdir(mode=0o700)
        self._profile_ready()
        env = {k: os.environ[k] for k in ENV_KEEP if k in os.environ}
        rules = "MAP * ~NOTFOUND" + "".join(f" , EXCLUDE {h}" for h in sorted({h for _, h, _ in self.allowed}))
        self._pw = await async_playwright().start()
        self._ctx = await self._pw.chromium.launch_persistent_context(
            str(self.profile), headless=True, chromium_sandbox=True, env=env, accept_downloads=False, service_workers="block",
            viewport={"width": 1280, "height": 900}, locale="en-US",
            args=["--disable-background-networking", "--disable-sync", "--no-first-run", "--disable-extensions",
                  "--disable-component-update", "--no-default-browser-check", "--disable-breakpad",
                  "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                  "--webrtc-ip-handling-policy=disable_non_proxied_udp",
                  "--disable-features=WebRtcHideLocalIpsWithMdns,WebRTC-H264WithOpenH264FFmpeg",
                  f"--host-resolver-rules={rules}", *self.EXTRA_LAUNCH_ARGS])
        self._ctx.set_default_timeout(ACT_TIMEOUT_MS)
        self._ctx.set_default_navigation_timeout(NAV_TIMEOUT_MS)
        await self._ctx.add_init_script(_NO_WEBRTC)
        await self._ctx.route("**/*", self._route)
        await self._ctx.route_web_socket("**/*", self._ws)
        self._ctx.on("dialog", lambda d: asyncio.ensure_future(self._dismiss(d)))
        self._ctx.on("page", lambda p: p.on("dialog", lambda d: asyncio.ensure_future(self._dismiss(d))))
        page = self._ctx.pages[0] if self._ctx.pages else await self._ctx.new_page()
        page.on("dialog", lambda d: asyncio.ensure_future(self._dismiss(d)))
        page.on("framenavigated", lambda f: self._on_nav(f))
        self._page = page
        self._watch = asyncio.ensure_future(self._watchdog())

    @staticmethod
    def _prune(base: Path) -> None:
        """Remove our own profiles left by earlier runs more than a day old (never anything else)."""
        cutoff = time.time() - 86_400
        for p in base.glob("profile-*"):
            try:
                if p.is_dir() and p.stat().st_mtime < cutoff:
                    shutil.rmtree(p, ignore_errors=True)
            except OSError:
                pass

    @staticmethod
    async def _dismiss(dialog) -> None:
        try:
            await dialog.dismiss()  # a confirm() is answered "cancel"; never accepted
        except Exception:  # noqa: BLE001, S110
            pass

    def _on_nav(self, frame) -> None:
        if self._page is not None and frame == self._page.main_frame:
            self._epoch += 1

    async def _watchdog(self) -> None:
        """Offline or privacy mode going on mid-session closes the browser within a fraction of a second."""
        while True:
            await asyncio.sleep(WATCHDOG_S)
            reason = self._blocked()
            if reason:
                self.closed_reason = reason
                await self._teardown(from_watchdog=True)
                return

    async def _teardown(self, from_watchdog: bool = False) -> None:
        ctx, pw, watch = self._ctx, self._pw, self._watch
        self._ctx = self._pw = self._page = self._watch = None
        self._refs, self._refs_epoch = {}, -1
        if watch is not None and not from_watchdog:
            watch.cancel()
        if ctx is not None:
            try:
                await asyncio.wait_for(ctx.close(), 5)
            except Exception:  # noqa: BLE001, S110
                pass
        if pw is not None:
            try:
                await asyncio.wait_for(pw.stop(), 5)
            except Exception:  # noqa: BLE001, S110
                pass

    def close(self) -> None:
        """Close the browser and stop the thread. Safe to call twice and at exit."""
        if self in _LIVE:
            _LIVE.remove(self)
        loop, thread = self._loop, self._thread
        if loop is None or thread is None or not thread.is_alive():
            return
        try:
            asyncio.run_coroutine_threadsafe(self._teardown(), loop).result(12)
        except Exception:  # noqa: BLE001, S110
            pass
        loop.call_soon_threadsafe(loop.stop)
        thread.join(3)
        self._thread = self._loop = None

    # ------------------------------------------------------------ the request guard

    def _is_main_page(self, request) -> bool:
        try:
            return self._page is not None and request.frame.page == self._page
        except Exception:  # noqa: BLE001 - a request with no frame (worker) is not ours to allow
            return False

    async def _route(self, route) -> None:
        req = route.request
        try:
            if self._blocked() or not origins.is_allowed(req.url, self.allowed) or not self._is_main_page(req):
                await route.abort("blockedbyclient")
                return
            if self.BROWSER_SENDS:
                await route.continue_()  # the browser sends its own request (its Sec-Fetch-* headers intact)
                return
            url = req.url
            resp = await route.fetch(max_redirects=0, timeout=NAV_TIMEOUT_MS)
            hops = 0
            while resp.status in _REDIRECT and resp.headers.get("location"):
                target = urljoin(url, resp.headers["location"])
                hops += 1
                if hops > MAX_REDIRECTS or self._blocked() or not origins.is_allowed(target, self.allowed):
                    await route.abort("blockedbyclient")  # the hop to the foreign origin is never sent
                    return
                if req.is_navigation_request():
                    # The browser would follow this redirect without asking us again. Let it navigate instead,
                    # so the next hop comes back through this guard.
                    body = f'<!doctype html><meta http-equiv="refresh" content="0;url={html.escape(target)}">'
                    await route.fulfill(status=200, content_type="text/html", body=body)
                    return
                url = target
                resp = await route.fetch(url=target, max_redirects=0, timeout=NAV_TIMEOUT_MS)
            await route.fulfill(response=resp)
        except Exception:  # noqa: BLE001 - whatever went wrong, the request does not go out by another path
            try:
                await route.abort("failed")
            except Exception:  # noqa: BLE001, S110
                pass

    async def _ws(self, ws) -> None:
        try:
            if not self._blocked() and origins.is_allowed(ws.url, self.allowed):
                ws.connect_to_server()
            else:
                await ws.close(code=1008, reason="blocked")
        except Exception:  # noqa: BLE001, S110
            pass

    # ------------------------------------------------------------ reading the page

    async def _raw_snapshot(self) -> str:
        return await self._page.aria_snapshot(mode="ai", depth=30, timeout=ACT_TIMEOUT_MS)

    async def _take(self) -> dict:
        """Snapshot of the page now, stored as the latest (its refs are the only valid ones)."""
        for _ in range(3):
            gen = self._epoch
            raw = await self._raw_snapshot()
            if gen == self._epoch:
                break
        self._refs, self._refs_epoch = snapshot.parse(raw), self._epoch
        return {"url": self._page.url, "title": await self._page.title(),
                "snapshot": snapshot.mangle(raw, self._epoch), "source": "web_page", "trust": "untrusted"}

    def describe(self, shown_ref: str) -> tuple[str, str] | None:
        """(role, accessible name) of a ref in the latest snapshot of the current page, else None. Runs anywhere."""
        split = snapshot.split_ref(shown_ref)
        if split is None or split[1] != self._refs_epoch or self._refs_epoch != self._epoch:
            return None
        return self._refs.get(split[0])

    def find_refs(self, role: str, name: str) -> list[str] | None:
        """Refs, as shown to the model, of the elements in the latest snapshot with exactly this role and accessible
        name. None when the latest snapshot is no longer the current page (take a new one)."""
        if self._refs_epoch != self._epoch:
            return None
        return [f"{n}v{self._refs_epoch}" for n, rn in self._refs.items() if rn == (role, name)]

    # ------------------------------------------------------------ the four operations (browser thread)

    async def op_open(self, url: str) -> tuple[dict, dict]:
        if not origins.is_allowed(url, self.allowed):
            raise Refused(f"Origin not allowed: only {self._allowed_text()} can be opened.")
        await self._ensure()
        self._epoch += 1
        try:
            resp = await self._page.goto(url, wait_until="load", timeout=NAV_TIMEOUT_MS)
        except Exception as e:  # noqa: BLE001
            if self._blocked():
                raise Refused(f"Browser is unavailable: {self._blocked()}.") from None
            raise Failed(f"Could not open the page ({type(e).__name__}).", "denied" if "BLOCKED" in str(e) else "other") from None
        self._epoch += 1
        await asyncio.sleep(SETTLE_S)
        if not origins.is_allowed(self._page.url, self.allowed):
            await self._blank()
            raise Failed("The page did not load on an allowed origin.", "denied")
        status = resp.status if resp is not None else None
        if status is not None and status >= 400:
            raise Failed(f"The site answered HTTP {status}.", "bad_status", {"status": status})
        out = await self._take()
        return out, {"checked": "page loaded on an allowed origin and its structure was read",
                     "evidence": {"url": out["url"], "title": out["title"], "status": status}, "ok": True}

    async def op_snapshot(self) -> tuple[dict, dict]:
        if self._page is None or self._page.is_closed():
            raise Refused("No page is open.", "not_found")
        self._ensure_not_blocked()
        out = await self._take()
        return out, {"checked": "page structure read", "evidence": {"url": out["url"]}, "ok": True}

    def _ensure_not_blocked(self) -> None:
        reason = self._blocked()
        if reason:
            raise Refused(f"Browser is unavailable: {reason}. Nothing was sent to the web.")

    def _locate(self, shown_ref: str):
        self._ensure_not_blocked()
        if self._page is None or self._page.is_closed():
            raise Refused("No page is open.", "not_found")
        split = snapshot.split_ref(shown_ref)
        if split is None:
            raise Refused("Not a ref from a snapshot. Take a snapshot and use a ref from it.", "invalid_args")
        if split[1] != self._epoch or self._refs_epoch != self._epoch:
            raise Refused("Stale ref: the page changed since that snapshot. Take a new snapshot.", "invalid_args")
        if split[0] not in self._refs:
            raise Refused("That ref is not in the latest snapshot.", "not_found")
        return split[0], self._page.get_by_ref(split[0])

    async def op_click(self, ref: str, expect: dict | None) -> tuple[dict, dict]:
        native, loc = self._locate(ref)
        role, name = self._refs[native]
        before = await self._state()
        try:
            await loc.click(timeout=ACT_TIMEOUT_MS)
        except Exception as e:  # noqa: BLE001
            raise Failed(f"The click did not happen ({type(e).__name__}).", "other") from None
        return await self._after(expect, before, {"action": "click", "role": role, "name": name})

    async def op_fill(self, ref: str, value: str, expect: dict | None) -> tuple[dict, dict]:
        native, loc = self._locate(ref)
        role, name = self._refs[native]
        before = await self._state()
        try:
            if (await loc.get_attribute("type", timeout=2000) or "").lower() == "password":
                raise Refused("Password fields are never filled by the browser hands.")
            await loc.fill(value, timeout=ACT_TIMEOUT_MS)
        except Refused:
            raise
        except Exception as e:  # noqa: BLE001
            raise Failed(f"The field was not filled ({type(e).__name__}).", "other") from None
        try:
            back = await loc.input_value(timeout=2000)
        except Exception:  # noqa: BLE001 - a contenteditable element
            back = await loc.inner_text(timeout=2000)
        if back != value:
            raise Failed("The field does not hold the value that was typed.", "other", {"read_back_matches": False})
        out, ver = await self._after(expect, before, {"action": "fill", "role": role, "name": name, "read_back": back})
        out["value"] = back
        return out, ver

    async def _state(self) -> tuple[str, str]:
        """(url, rendered text) now: what an expectation is compared against, before and after an action."""
        try:
            snap = await self._raw_snapshot()
            try:
                body = await self._page.locator("body").inner_text(timeout=1500)
            except Exception:  # noqa: BLE001
                body = ""
            return self._page.url, snap + "\n" + body
        except Exception:  # noqa: BLE001 - mid-navigation
            return self._page.url, ""

    async def _after(self, expect: dict | None, before: tuple[str, str], note: dict) -> tuple[dict, dict]:
        """After an action: a new page generation, a settle, then wait (bounded) for the expected state to become
        true. An expectation that was already true before the action proves nothing and does not verify it."""
        self._epoch += 1
        await asyncio.sleep(SETTLE_S)
        evidence: dict = dict(note)
        if expect:
            evidence["expect"] = expect
            deadline = time.monotonic() + VERIFY_WAIT_S
            while True:
                ok = self._became_true(expect, before, await self._state())
                if ok or time.monotonic() >= deadline:
                    break
                await asyncio.sleep(0.25)
            evidence["matched"] = bool(ok)
            if not ok:
                evidence["already_true_before"] = self._true_in(expect, before)
                raise Failed("The action ran but the expected page state did not appear as a result of it.",
                             "other", evidence)
        out = await self._take()
        out["verified"] = bool(expect)
        out["action"] = note["action"]
        checked = ("expected page state appeared after the action (it was not there before)" if expect
                   else "no expectation was given: the action ran and the page was re-read, its result is unchecked")
        evidence["url"] = out["url"]
        return out, {"checked": checked, "evidence": evidence, "ok": bool(expect)}

    @staticmethod
    def _url_matches(want: str, url: str) -> bool:
        """Exactly the URL, or a pattern the caller wrote with `*`."""
        return url == want or ("*" in want and fnmatch.fnmatchcase(url, want))

    def _true_in(self, expect: dict, state: tuple[str, str]) -> bool:
        url, text = state
        if "url" in expect and not self._url_matches(expect["url"], url):
            return False
        return not ("text" in expect and expect["text"] not in text)

    def _became_true(self, expect: dict, before: tuple[str, str], after: tuple[str, str]) -> bool:
        """Every expected condition holds now and was not already satisfied by the same thing before."""
        if not self._true_in(expect, after):
            return False
        if "url" in expect and self._url_matches(expect["url"], before[0]) and "text" not in expect:
            return False
        if "text" in expect:
            if after[1].count(expect["text"]) <= before[1].count(expect["text"]) and before[0] == after[0]:
                return False
        return True

    async def _blank(self) -> None:
        try:
            self._epoch += 1
            if self._page is not None and not self._page.is_closed():
                await self._page.goto("about:blank", timeout=5000)
        except Exception:  # noqa: BLE001, S110
            pass

    async def op_blank(self) -> None:
        """Leave the page empty so a finished task's scripts stop talking to their server."""
        await self._blank()

    def _allowed_text(self) -> str:
        return ", ".join(sorted(f"{s}://{h}:{p}" for s, h, p in self.allowed)) or "(no origin is allowed)"
