"""The scouts (F25, docs/contracts/F25.md section 1): scheduled reading of papers, releases and repositories.

One `tick()` is one run of the scheduled job, in a fresh process. It reads the sources that are due, each new item
once, and records one `research_candidates` row and one `research_candidate` event per item.

Three rules shape it:
1. Everything read is data. A reader (a model) is given a page and an item and returns a dict; five keys of that dict
   are used, after checking them, and nothing else. No state, action, URL or tool call it returns is ever followed.
2. The scouts never start anything: no mission, proposal, evolution version or tool run. They write rows in
   `research_candidates`, events, and two small files under `$TANISHI_HOME/research/`.
3. No secret travels: secret-looking environment variables are dropped before the reader runs, and the value of any
   key (the environment's or a key file under `$TANISHI_HOME`) is scrubbed from everything that is stored.
"""
from __future__ import annotations

import asyncio
import contextlib
import fcntl
import importlib
import inspect
import json
import math
import os
import re
import sys
import time
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

from tanishi.core_state import db, events, l3
from tanishi.research import fetch

ACTOR = "l3.f25"
ATOM = "{http://www.w3.org/2005/Atom}"
KINDS = {"paper": l3.SourceKind.PAPER, "release": l3.SourceKind.RELEASE, "repository": l3.SourceKind.REPOSITORY}
MAX_FEED_BYTES = 2_000_000
MAX_PAGE_BYTES = 1_000_000
MAX_ITEMS_PER_SOURCE = 100
MAX_LINKS_SCANNED = 5000
_SECRET_ENV = re.compile(r"(KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL)", re.IGNORECASE)
_KEY_FILE = re.compile(r"(key|secret|token|credential|passw|\.pem$|\.env)", re.IGNORECASE)
REDACTED = "[redacted]"


class ConfigError(Exception):
    pass


@dataclass
class TickResult:
    killed: bool = False
    locked: bool = False
    due: list[str] = field(default_factory=list)
    recorded: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


# ---------------------------------------------------------------- places and the kill file


def home() -> Path:
    return db.tanishi_home()


def research_dir() -> Path:
    return home() / "research"


def default_config_path() -> Path:
    return research_dir() / "scouts.json"


def killed() -> bool:
    path = os.environ.get("TANISHI_KILL_FILE")
    return bool(path) and Path(path).exists()


# ---------------------------------------------------------------- config


def load_config(path: Path) -> dict:
    try:
        cfg = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ConfigError(f"cannot read the scout config {path}: {type(e).__name__}") from e
    if not isinstance(cfg, dict) or not isinstance(cfg.get("sources"), list):
        raise ConfigError("the scout config must be an object with a list of sources")
    names = set()
    for s in cfg["sources"]:
        if not isinstance(s, dict) or s.get("kind") not in KINDS or not isinstance(s.get("name"), str) \
                or not s["name"] or fetch.origin_of(str(s.get("url", ""))) is None:
            raise ConfigError(f"bad source: {s!r}")
        every = s.get("every_s")
        if isinstance(every, bool) or not isinstance(every, (int, float)) or every < 0 or not math.isfinite(every):
            raise ConfigError(f"bad every_s for {s['name']}")
        if s["name"] in names:
            raise ConfigError(f"duplicate source name {s['name']}")
        names.add(s["name"])
    if not isinstance(cfg.get("hardware", {}), dict):
        raise ConfigError("hardware must be an object")
    return cfg


def load_reader(spec: Any) -> Callable[[str, dict], Any]:
    if not isinstance(spec, str) or ":" not in spec:
        raise ConfigError("reader must be 'module:callable'")
    module, _, attr = spec.partition(":")
    fn: Any = importlib.import_module(module)
    for part in attr.split("."):
        fn = getattr(fn, part)
    if not callable(fn):
        raise ConfigError(f"reader {spec} is not callable")
    return fn


# ---------------------------------------------------------------- secrets


def drop_secret_environment() -> None:
    """A tick needs no key: remove them so nothing in this process (a reader included) can read or echo one."""
    for name in [n for n in os.environ if _SECRET_ENV.search(n)]:
        os.environ.pop(name, None)


def secret_values(environ: Mapping[str, str], root: Path) -> list[str]:
    """Values that must never be stored: secret-looking environment variables and small key files under `root`."""
    found = {v for k, v in environ.items() if _SECRET_ENV.search(k) and len(v.strip()) >= 6}
    if root.is_dir():
        seen = 0
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d != "research"]
            for name in filenames:
                if not _KEY_FILE.search(name) and not _KEY_FILE.search(Path(dirpath).name):
                    continue
                seen += 1
                if seen > 200:
                    break
                p = Path(dirpath) / name
                with contextlib.suppress(OSError):
                    if p.stat().st_size <= 16_384:
                        text = p.read_text(encoding="utf-8", errors="ignore")
                        found.update(t for t in [text.strip(), *text.split()] if len(t) >= 6)
                        for line in text.splitlines():  # NAME=value lines (a .env): the value, by itself
                            line = line.strip()
                            if "=" in line and not line.startswith("#"):
                                value = line.split("=", 1)[1].strip().strip("\"'")
                                if len(value) >= 6:
                                    found.add(value)
    return sorted(found, key=len, reverse=True)


def clean_text(value: str) -> str:
    """Lone surrogates and other text that cannot be encoded as UTF-8 become U+FFFD."""
    return value.encode("utf-8", errors="replace").decode("utf-8", errors="replace")


def scrub(value: Any, secrets: list[str]) -> Any:
    if isinstance(value, str):
        value = clean_text(value)
        for s in secrets:
            value = value.replace(s, REDACTED)
        return value
    if isinstance(value, dict):
        return {clean_text(k) if isinstance(k, str) else k: scrub(v, secrets) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub(v, secrets) for v in value]
    return value


# ---------------------------------------------------------------- hardware fit


def _num(x: Any) -> float | None:
    if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x):
        return None
    return float(x)


def hardware_fit(requirements: Any, profile: Mapping[str, Any]) -> tuple[l3.HardwareFit, str]:
    """The fixed rule of the contract, from what the reader says a technology needs and what this machine has."""
    if not isinstance(requirements, dict):
        return l3.HardwareFit.UNKNOWN, "the source states no hardware requirements"
    for key in ("min_ram_gb", "disk_gb"):
        raw = requirements.get(key)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool) and not math.isfinite(raw):
            return l3.HardwareFit.DOES_NOT_FIT, f"states {key} as a number no machine has"
    ram, disk = _num(requirements.get("min_ram_gb")), _num(requirements.get("disk_gb"))
    acc = requirements.get("accelerator")
    have_acc = str(profile.get("accelerator", "")).strip().lower()
    have_ram, have_disk = _num(profile.get("ram_gb")), _num(profile.get("disk_gb"))
    if isinstance(acc, str) and acc.strip().lower() not in ("none", "any", "") and acc.strip().lower() != have_acc:
        return l3.HardwareFit.DOES_NOT_FIT, f"needs a {acc.strip()} accelerator; this machine has {have_acc or 'none'}"
    if ram is not None and have_ram is not None and ram > have_ram:
        return l3.HardwareFit.DOES_NOT_FIT, f"needs {ram:g} GB of memory; this machine has {have_ram:g} GB"
    if disk is not None and have_disk is not None and disk > have_disk:
        return l3.HardwareFit.DOES_NOT_FIT, f"needs {disk:g} GB of disk; this machine has {have_disk:g} GB"
    if ram is not None and have_ram is not None and ram > have_ram / 2:
        return l3.HardwareFit.PARTIAL, (f"needs {ram:g} GB of memory, more than half of this machine's "
                                        f"{have_ram:g} GB, so it would crowd out everything else")
    return l3.HardwareFit.FITS, "the stated requirements fit this machine"


def _cost(raw: Any) -> l3.CostEstimate:
    if not isinstance(raw, dict):
        return l3.CostEstimate()

    def number(key: str) -> float:
        v = _num(raw.get(key))
        return 0.0 if v is None or v < 0 else v

    return l3.CostEstimate(usd=number("usd"), tokens=int(min(number("tokens"), 1e12)), seconds=number("seconds"),
                           brain_calls=int(min(number("brain_calls"), 1e12)))


def _text(value: Any, default: str, limit: int) -> str:
    if isinstance(value, str) and value.strip():
        return value.strip()[:limit]
    return default


# ---------------------------------------------------------------- feeds


def parse_atom(body: str, feed_url: str) -> list[str]:
    """The `rel="alternate"` link of every entry, as linked (relative links resolved against the feed)."""
    if "<!DOCTYPE" in body.upper() or "<!ENTITY" in body.upper():
        raise ValueError("a feed with a DTD is refused")
    root = ET.fromstring(body)
    links = []
    for entry in root.findall(f"{ATOM}entry"):  # the feed's own entries; never one nested in text
        href = None
        for link in entry.findall(f"{ATOM}link"):
            if link.get("rel", "alternate") == "alternate" and link.get("href"):
                href = link.get("href").strip()
                break
        if href:
            links.append(urljoin(feed_url, href))
    return links


def parse_repos(body: str) -> list[str]:
    data = json.loads(body)
    if not isinstance(data, list):
        raise ValueError("a repository feed must be a JSON list")  # noqa: TRY004
    return [d["html_url"].strip() for d in data
            if isinstance(d, dict) and isinstance(d.get("html_url"), str) and d["html_url"].strip()]


# ---------------------------------------------------------------- state between ticks


def _state_path() -> Path:
    return research_dir() / "scout_state.json"


def load_state() -> dict[str, float]:
    try:
        data = json.loads(_state_path().read_text(encoding="utf-8"))
        return {k: float(v) for k, v in data.get("last_run", {}).items()}
    except (OSError, ValueError, AttributeError, TypeError):
        return {}


def save_state(last_run: dict[str, float]) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(json.dumps({"last_run": last_run}, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def is_due(last: float | None, every_s: float, now: float) -> bool:
    return last is None or now - last >= every_s or last > now + 60


# ---------------------------------------------------------------- the rows


def emit_candidate(rec: l3.ResearchCandidate) -> int:
    return events.emit(l3.EventKind.RESEARCH_CANDIDATE.value, rec.to_payload(), actor=ACTOR)


def _recorded(conn, url: str) -> bool:
    return conn.execute("SELECT 1 FROM research_candidates WHERE source_url = ?", (url,)).fetchone() is not None


def reconcile(conn) -> int:
    """A crash between a row and its event leaves the event missing; the log must agree with the table."""
    last: dict[str, str] = {}
    for ev in events.iter_events(l3.EventKind.RESEARCH_CANDIDATE.value):
        if isinstance(ev.payload, dict) and "id" in ev.payload:
            last[ev.payload["id"]] = ev.payload.get("state")
    fixed = 0
    for (cid,) in conn.execute("SELECT id FROM research_candidates ORDER BY read_at, id").fetchall():
        rec = l3.get(conn, l3.ResearchCandidate, cid)
        if rec is not None and last.get(cid) != rec.state.value:
            emit_candidate(rec)
            fixed += 1
    return fixed


def _insert_candidate(conn, rec: l3.ResearchCandidate) -> bool:
    """One row per source_url: the check and the insert share a write transaction."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        if _recorded(conn, rec.source_url):
            conn.rollback()
            return False
        l3.insert(conn, rec)
        conn.commit()
        return True
    except BaseException:
        conn.rollback()
        raise


# ---------------------------------------------------------------- the tick


async def _read_source(src: dict, cfg: dict, fetcher: fetch.Fetcher, reader: Callable, conn, secrets: list[str],
                       res: TickResult) -> bool:
    """Read one due source. Returns whether the feed itself could be read (a failed feed is retried next tick)."""
    kind = KINDS[src["kind"]]
    feed_url = src["url"]
    try:
        feed = await fetcher.get(feed_url, MAX_FEED_BYTES)
        links = parse_repos(feed.text) if kind is l3.SourceKind.REPOSITORY else parse_atom(feed.text, feed_url)
    except (fetch.FetchRefused, ValueError, ET.ParseError) as e:
        res.errors.append(f"{src['name']}: feed not read ({type(e).__name__}: {str(e)[:120]})")
        return False
    seen_here: set[str] = set()
    fresh = 0
    for url in links[:MAX_LINKS_SCANNED]:
        if url in seen_here:
            continue
        seen_here.add(url)
        if killed():
            res.killed = True
            return True
        if not fetch.same_origin(feed_url, url):
            res.skipped.append(url)  # another origin: not fetched, not recorded
            continue
        if _recorded(conn, url):
            continue
        if fresh >= MAX_ITEMS_PER_SOURCE:
            break  # the rest waits for the next due tick: recorded items do not count, so the feed drains
        fresh += 1
        try:
            page = await fetcher.get(url, MAX_PAGE_BYTES)
        except fetch.FetchRefused as e:
            res.errors.append(f"{src['name']}: page not read ({str(e)[:160]})")
            continue
        if killed():  # the stop came while the page was being fetched: nothing further is done
            res.killed = True
            return True
        item = {"url": url, "kind": src["kind"], "source": src["name"]}
        try:
            out = reader(page.text, item)
            if inspect.isawaitable(out):
                out = await out
        except Exception as e:  # noqa: BLE001 - a broken reader costs one item, not the tick
            res.errors.append(f"{src['name']}: the reader failed on {url} ({type(e).__name__})")
            continue
        if not isinstance(out, dict):
            res.errors.append(f"{src['name']}: the reader returned no object for {url}")
            continue
        if killed():
            res.killed = True
            return True
        try:
            out = scrub(out, secrets)
            fit, note = hardware_fit(out.get("requirements"), cfg.get("hardware") or {})
            now = l3.now_iso()
            rec = l3.ResearchCandidate(
                id=uuid.uuid4().hex, source_url=url, source_kind=kind, title=_text(out.get("title"), url, 300),
                summary=_text(out.get("summary"), "", 2000) or None,
                licence=_text(out.get("licence"), "unknown", 200), hardware_fit=fit, hardware_note=note,
                cost=_cost(out.get("cost")), state=l3.ResearchState.READ, read_at=now, updated_at=now)
            if _insert_candidate(conn, rec):
                emit_candidate(rec)
                res.recorded.append(url)
        except Exception as e:  # noqa: BLE001 - one hostile reply must not stop the sources after it
            res.errors.append(f"{src['name']}: {url} was refused ({type(e).__name__})")
    return True


async def _tick(cfg: dict, res: TickResult, secrets: list[str]) -> None:
    sources = cfg["sources"]
    state = load_state()
    now = time.time()
    due = [s for s in sources if is_due(state.get(s["name"]), float(s["every_s"]), now)]
    res.due = [s["name"] for s in due]
    if not due:
        return
    reader = load_reader(cfg.get("reader"))
    fetcher = fetch.Fetcher([s["url"] for s in sources])
    conn = db.open_db()
    try:
        db.migrate(conn)
        reconcile(conn)
        for src in due:
            if killed():
                res.killed = True
                break
            started = time.time()
            try:
                ok = await _read_source(src, cfg, fetcher, reader, conn, secrets, res)
            except Exception as e:  # noqa: BLE001 - later sources still run
                res.errors.append(f"{src['name']}: {type(e).__name__}")
                ok = False
            if ok and not res.killed:
                state[src["name"]] = started
                save_state(state)
    finally:
        conn.close()


def tick(config_path: Path | None = None) -> TickResult:
    """Run the due sources once. With the kill file present, do nothing at all."""
    res = TickResult()
    if killed():
        res.killed = True
        return res
    path = Path(config_path) if config_path else default_config_path()
    cfg = load_config(path)
    secrets = secret_values(os.environ, home())  # read before the environment is cleared
    drop_secret_environment()
    research_dir().mkdir(parents=True, exist_ok=True)
    with open(research_dir() / "tick.lock", "a+") as lock:  # held for the whole tick
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            res.locked = True
            return res
        asyncio.run(_tick(cfg, res, secrets))
    return res


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(prog="python -m tanishi.research")
    sub = ap.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("tick", help="read the sources that are due, once")
    t.add_argument("--config", default=None)
    p = sub.add_parser("plist", help="write the launchd job definition (never loads it)")
    p.add_argument("--out", default=None)
    p.add_argument("--python", default=sys.executable)
    args = ap.parse_args(argv)
    if args.cmd == "plist":
        from tanishi.research import plist
        target = plist.write(Path(args.out) if args.out else None, python=args.python)
        print(target)
        return 0
    try:
        res = tick(Path(args.config) if args.config else None)
    except ConfigError as e:
        print(f"research tick: {e}", file=sys.stderr)
        return 2
    for line in res.errors:
        print(f"research tick: {line}", file=sys.stderr)
    print(f"research tick: due={res.due} recorded={len(res.recorded)} skipped={len(res.skipped)}"
          f"{' killed' if res.killed else ''}{' locked' if res.locked else ''}", file=sys.stderr)
    return 0
