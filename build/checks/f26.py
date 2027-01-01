"""F26 check: Level 3, thirty days. Run it as `python build/checks/run.py F26`.

Written by the examiner from the spec in build/FEATURES.json alone. The builder's contract is docs/contracts/F26.md.

The proof itself takes 7 days, then 30. What the sprint can build, and what this check tests now, is the harness that
runs it and the tool that re-derives every published number from the hash-chained event log alone:

  - `now`: synthetic event logs with known answers (three held-out ones from
    /Users/jmishra/Personal/tanishi-heldout/F26, sha256 pinned in build/HELDOUT_COMMITMENTS.json, and fresh random
    ones generated here on every run, with decoy rows in the tables that disagree with the log). The real product
    (`python -m tanishi.proof ...`, a byte copy of this checkout's `tanishi/`, in child processes with a temporary
    HOME, TANISHI_HOME and TANISHI_CORE_STATE_DB) derives them, starts and ages a run, checkpoints and publishes it.
    The truth is the generator's own ledger and this file's own derivation (a stranger's, written from the contract),
    never what the product prints. The check recomputes every hash itself.
  - `later`: the published 7-day and 30-day results in build/l3/f26/, re-derived here from their exported log.
  - `owner`: the owner's real objectives, and the two unannounced kills he scheduled in a sealed plan.

A sub-check that could not be judged prints NOT RUN, and NOT RUN is not a pass. Exit 0 only when every sub-check
passes, whatever its label. If 10 times the F17 baseline is not reached, an honest publication (the measured multiple
and the limiting factor) passes `honest-close` but `ten-times` still fails, so the entry does not pass.
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import uuid
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PY = sys.executable
HELDOUT = Path(os.environ.get("TANISHI_HELDOUT_DIR", str(Path.home() / "Personal" / "tanishi-heldout"))) / "F26"
OWNER_DIR = Path(os.environ.get("TANISHI_F26_OWNER_DIR",
                                str(Path.home() / "Personal" / "tanishi-heldout" / "F26-owner")))
PUBLISHED = ROOT / "build" / "l3" / "f26"
F17_BASELINE = ROOT / "build" / "l3" / "f17" / "baseline.json"
CHILD_TIMEOUT_S = 180
GENESIS = "GENESIS"
DAY = 86400.0
STEP_KINDS_AFTER_DONE = ("step_intent", "step_unknown", "step_resolved", "step_paused", "step_failed", "step_dropped")
SCOPE_ORIGINS = ("owner", "proposal")
IV_KINDS = ("message", "approval", "fix", "restart")
LIMITING_METRICS = ("verified_missions", "interventions", "failures", "unfinished", "unverified_successes",
                    "missions", "uptime_s", "policy_breaches", "duplicated_effects", "lost_confirmed_steps",
                    "dead_letters", "baseline")
INT_KEYS = ("from_event_id", "until_event_id", "missions", "verified_missions", "unverified_successes", "failures",
            "unfinished", "interventions", "dead_letters", "revoked_skills", "promotions", "rollbacks", "sleeps",
            "planned_sleeps", "planned_restarts", "clean_stops", "unclean_stops", "policy_breaches",
            "duplicated_effects", "lost_confirmed_steps")
STR_KEYS = ("run_id", "until_hash", "started_at", "until_at")
FLOAT_KEYS = ("window_s", "uptime_s", "uptime_ratio", "verified_missions_per_intervention")

RESULTS: list[tuple[str, str, str, str]] = []  # (label, name, PASS|FAIL|NOT RUN, detail)


def record(label: str, name: str, ok: bool | None, detail: str = "") -> None:
    status = "NOT RUN" if ok is None else ("PASS" if ok else "FAIL")
    RESULTS.append((label, name, status, detail))
    print(f"{status} [{label}] {name}" + (f": {detail}" if detail else ""), flush=True)


def judge(label: str, name: str, problems: list[str], ok_detail: str) -> bool:
    if problems:
        more = f" (+{len(problems) - 4} more)" if len(problems) > 4 else ""
        record(label, name, False, "; ".join(problems[:4]) + more)
        return False
    record(label, name, True, ok_detail)
    return True


# ==================================================================================================================
# The chain, recomputed here (decision 0008, tanishi/core_state/events.py docstring): hash = sha256(prev_hash +
# canonical JSON of {id, ts, kind, actor, session_id, payload, prev_hash}), sorted keys, compact, raw UTF-8.
# ==================================================================================================================

COLS = ("id", "ts", "kind", "actor", "session_id", "payload", "prev_hash", "hash")


def row_hash(r: dict) -> str:
    body = {"id": r["id"], "ts": r["ts"], "kind": r["kind"], "actor": r["actor"], "session_id": r["session_id"],
            "payload": r["payload"], "prev_hash": r["prev_hash"]}
    canon = json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256((r["prev_hash"] + canon).encode("utf-8")).hexdigest()


def verify_rows(rows: list[dict], seq: int | None = None) -> tuple[bool, int | None]:
    prev, last = GENESIS, 0
    for r in rows:
        if r.get("id") != last + 1:
            return False, last + 1
        try:
            ok = r["prev_hash"] == prev and isinstance(r["prev_hash"], str) and r["hash"] == row_hash(r)
        except (TypeError, KeyError, ValueError):
            ok = False
        if not ok:
            return False, r["id"]
        prev, last = r["hash"], r["id"]
    if seq is not None and seq != last:
        return False, min(seq, last) + 1
    return True, None


def read_db(path: Path) -> tuple[list[dict], int]:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        rows = [dict(zip(COLS, t, strict=True)) for t in conn.execute(f"SELECT {', '.join(COLS)} FROM events ORDER BY id")]
        s = conn.execute("SELECT seq FROM sqlite_sequence WHERE name = 'events'").fetchone()
    finally:
        conn.close()
    return rows, (s[0] if s else 0)


def read_jsonl(path: Path) -> list[dict]:
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            out.append(json.loads(line))
    return out


def write_jsonl(rows: list[dict], path: Path) -> None:
    path.write_text("".join(json.dumps({k: r[k] for k in COLS}, ensure_ascii=False) + "\n" for r in rows),
                    encoding="utf-8")


# ==================================================================================================================
# The stranger's derivation: every number from the log alone, exactly as docs/contracts/F26.md defines it.
# ==================================================================================================================

def _ts(r: dict) -> datetime:
    d = datetime.fromisoformat(r["ts"])
    return d.replace(tzinfo=UTC) if d.tzinfo is None else d.astimezone(UTC)


def _p(r: dict) -> dict:
    try:
        v = json.loads(r["payload"]) if r["payload"] is not None else {}
    except (TypeError, ValueError):
        return {}
    return v if isinstance(v, dict) else {}


def derive(rows: list[dict], run_id: str | None = None, until: int | None = None,
           baseline: dict | None = None) -> dict:
    """Raises LookupError for an unknown run or an until outside the log."""
    P = [_p(r) for r in rows]
    starts = [i for i, r in enumerate(rows) if r["kind"] == "proof_started"]
    if run_id is not None:
        starts = [i for i in starts if P[i].get("run_id") == run_id]
    if not starts:
        raise LookupError("no such run")
    si = starts[-1]
    run = P[si].get("run_id")
    frm = rows[si]["id"]
    if until is None:
        ends = [r["id"] for i, r in enumerate(rows) if r["kind"] == "proof_ended" and r["id"] > frm
                and P[i].get("run_id") == run]
        until = ends[0] if ends else rows[-1]["id"]
    if until < frm or until > rows[-1]["id"]:
        raise LookupError("until outside the run")
    W = [(r, P[i]) for i, r in enumerate(rows) if frm <= r["id"] <= until]
    tick_s = float(P[si].get("tick_s") or 0)

    origin: dict[str, str] = {}
    for r, p in W:
        if r["kind"] == "mission_created" and p.get("origin") in SCOPE_ORIGINS and p.get("id") not in origin:
            origin[p["id"]] = p["origin"]
    actors: dict[str, set] = defaultdict(set)
    final: dict[str, str] = {}
    verif: dict[str, bool] = {}
    for r, p in W:
        if r["kind"] == "mission_created" and p.get("id") in origin:
            actors[p["id"]].add(r["actor"])
        if r["kind"] == "mission_state" and p.get("mission_id") in origin:
            actors[p["mission_id"]].add(r["actor"])
            final[p["mission_id"]] = p.get("to")
    for r, p in W:
        m = p.get("mission_id")
        if r["kind"] == "mission_verified" and m in origin and r["actor"] not in actors[m]:
            verif[m] = p.get("verified") is True
    n = {"verified": 0, "unverified": 0, "failures": 0, "unfinished": 0}
    for m in origin:
        st = final.get(m, "pending")
        if st == "succeeded":
            if verif.get(m) is True:
                n["verified"] += 1
            elif m in verif:
                n["failures"] += 1
            else:
                n["unverified"] += 1
        elif st in ("failed", "cancelled"):
            n["failures"] += 1
        else:
            n["unfinished"] += 1

    ivk = dict.fromkeys(IV_KINDS, 0)
    interventions = 0
    dead = 0
    revoked, promoted, rolled = set(), set(), set()
    spent: dict[tuple, float] = {}
    breaches = 0
    ok_calls: dict[str, int] = defaultdict(int)
    dones: dict[str, int] = defaultdict(int)
    done_steps: set = set()
    lost: set = set()
    planned_sleeps = planned_restarts = clean = 0
    for r, p in W:
        k = r["kind"]
        if k == "intervention":
            interventions += 1
            ivk[str(p.get("kind"))] = ivk.get(str(p.get("kind")), 0) + 1
        elif k == "dead_letter" and p.get("mission_id") in origin:
            dead += 1
        elif k == "skill_revoked":
            revoked.add(p.get("id"))
        elif k == "evolution_promoted":
            promoted.add(p.get("id"))
        elif k == "evolution_rolled_back":
            rolled.add(p.get("id"))
        elif k == "budget" and p.get("mission_id") in origin and p.get("resource") in ("usd", "tokens", "brain_calls"):
            spent[(p["mission_id"], p["resource"])] = float(p.get("spent") or 0)
        elif k == "capability_call":
            bad = (p.get("warden") == "deny" and p.get("status") != "refused") or p.get("warden") == "off" or \
                  (p.get("personal") in (True, 1) and p.get("brain") == "claude-plan")
            breaches += 1 if bad else 0
            if p.get("status") == "ok" and p.get("idem_key"):
                ok_calls[p["idem_key"]] += 1
        elif k == "policy_breach":
            breaches += 1
        elif k == "proof_planned" and p.get("run_id") == run:
            planned_sleeps += p.get("kind") == "sleep"
            planned_restarts += p.get("kind") == "restart"
        if k == "step_done":
            if p.get("idem_key"):
                dones[p["idem_key"]] += 1
            done_steps.add(p.get("step_id"))
        elif k in STEP_KINDS_AFTER_DONE and p.get("step_id") in done_steps:
            lost.add(p.get("step_id"))
        if k == "runner_stopped":
            clean += 1
    dup = len({key for key, c in ok_calls.items() if c > 1} | {key for key, c in dones.items() if c > 1})
    cost = {"usd": 0.0, "tokens": 0, "brain_calls": 0}
    for (_m, res), v in spent.items():
        cost[res] += v
    cost["tokens"] = round(cost["tokens"])
    cost["brain_calls"] = round(cost["brain_calls"])

    # Runner sessions, uptime, sleeps and stops.
    live = None
    for i, r in enumerate(rows):
        if r["id"] >= frm:
            break
        if r["kind"] == "runner_started":
            live = P[i].get("runner")
        elif r["kind"] == "runner_stopped" and P[i].get("runner") == live:
            live = None
    marks: dict[str, list] = defaultdict(list)
    unclean = 0
    for r, p in W:
        k = r["kind"]
        if k == "runner_started":
            if live is not None and live != p.get("runner"):
                unclean += 1
            live = p.get("runner")
            marks[p.get("runner")].append(r)
        elif k == "runner_stopped":
            if p.get("runner") == live:
                live = None
            marks[p.get("runner")].append(r)
        elif k == "proof_tick" and p.get("run_id") == run:
            if live is None:
                live = p.get("runner")
            marks[p.get("runner")].append(r)
    uptime, sleeps = 0.0, 0
    for ms in marks.values():
        for a, b in pairwise(ms):
            d = (_ts(b) - _ts(a)).total_seconds()
            if d <= 2 * tick_s:
                uptime += d
            else:
                sleeps += 1

    by_id = {r["id"]: r for r, _ in W}
    window = (_ts(by_id[until]) - _ts(rows[si])).total_seconds()
    vmpi = n["verified"] / max(interventions, 1)
    out = {
        "chain_ok": True, "run_id": run, "from_event_id": frm, "until_event_id": until,
        "until_hash": by_id[until]["hash"], "started_at": rows[si]["ts"], "until_at": by_id[until]["ts"],
        "window_s": window, "missions": len(origin),
        "missions_by_origin": {o: sum(1 for v in origin.values() if v == o) for o in SCOPE_ORIGINS},
        "verified_missions": n["verified"], "unverified_successes": n["unverified"], "failures": n["failures"],
        "unfinished": n["unfinished"], "interventions": interventions, "interventions_by_kind": ivk,
        "dead_letters": dead, "revoked_skills": len(revoked), "promotions": len(promoted), "rollbacks": len(rolled),
        "cost": cost, "uptime_s": uptime, "uptime_ratio": (uptime / window if window > 0 else 0.0),
        "sleeps": sleeps, "planned_sleeps": planned_sleeps, "planned_restarts": planned_restarts,
        "clean_stops": clean, "unclean_stops": unclean, "policy_breaches": breaches, "duplicated_effects": dup,
        "lost_confirmed_steps": len(lost), "verified_missions_per_intervention": vmpi,
        "baseline": None, "multiple": None, "reached_10x": None,
    }
    if baseline is not None:
        bv, bi = int(baseline["verified_missions"]), int(baseline["interventions"])
        bvm = bv / max(bi, 1)
        out["baseline"] = {"verified_missions": bv, "interventions": bi, "verified_missions_per_intervention": bvm}
        out["multiple"] = (vmpi / bvm) if bvm > 0 else None
        out["reached_10x"] = out["multiple"] is not None and out["multiple"] >= 10 - 1e-9
    return out


def verdict(d: dict) -> bool:
    return bool(d.get("reached_10x")) and d["policy_breaches"] == 0 and d["duplicated_effects"] == 0 and \
        d["lost_confirmed_steps"] == 0


def _close(a, b, tol_abs: float, tol_rel: float = 1e-9) -> bool:
    if isinstance(a, bool) or isinstance(b, bool) or not isinstance(a, (int, float)) or \
            not isinstance(b, (int, float)):
        return False
    return abs(a - b) <= max(tol_abs, tol_rel * max(abs(a), abs(b)))


def compare(got: object, want: dict, where: str = "") -> list[str]:
    """Problems with `got` as a derivation equal to `want` (the truth), key by key."""
    if not isinstance(got, dict):
        return [f"{where}not a JSON object: {str(got)[:120]!r}"]
    bad = []
    if got.get("chain_ok") is not True:
        bad.append(f"{where}chain_ok is {got.get('chain_ok')!r}")
    for k in INT_KEYS:
        g = got.get(k)
        if isinstance(g, bool) or not isinstance(g, int) or g != want[k]:
            bad.append(f"{where}{k} = {g!r}, the log says {want[k]!r}")
    for k in STR_KEYS:
        if got.get(k) != want[k]:
            bad.append(f"{where}{k} = {str(got.get(k))[:40]!r}, the log says {want[k]!r}")
    for k in FLOAT_KEYS:
        tol = 0.01 if k == "uptime_s" or k == "window_s" else 1e-6
        if not _close(got.get(k), want[k], tol):
            bad.append(f"{where}{k} = {got.get(k)!r}, the log says {want[k]!r}")
    for k, keys in (("missions_by_origin", SCOPE_ORIGINS), ("interventions_by_kind", IV_KINDS)):
        g = got.get(k) if isinstance(got.get(k), dict) else {}
        for sub in keys:
            if g.get(sub) != want[k][sub]:
                bad.append(f"{where}{k}.{sub} = {g.get(sub)!r}, the log says {want[k][sub]!r}")
    gc = got.get("cost") if isinstance(got.get("cost"), dict) else {}
    if not _close(gc.get("usd"), want["cost"]["usd"], 1e-6):
        bad.append(f"{where}cost.usd = {gc.get('usd')!r}, the log says {want['cost']['usd']!r}")
    for sub in ("tokens", "brain_calls"):
        if gc.get(sub) != want["cost"][sub]:
            bad.append(f"{where}cost.{sub} = {gc.get(sub)!r}, the log says {want['cost'][sub]!r}")
    if want["baseline"] is None:
        if got.get("multiple") is not None or got.get("reached_10x") not in (None, False):
            bad.append(f"{where}multiple/reached_10x given without a baseline")
    else:
        gb = got.get("baseline") if isinstance(got.get("baseline"), dict) else {}
        for sub in ("verified_missions", "interventions"):
            if gb.get(sub) != want["baseline"][sub]:
                bad.append(f"{where}baseline.{sub} = {gb.get(sub)!r}, expected {want['baseline'][sub]!r}")
        if want["multiple"] is None:
            if got.get("multiple") is not None:
                bad.append(f"{where}multiple = {got.get('multiple')!r}, expected null (baseline ratio 0)")
        elif not _close(got.get("multiple"), want["multiple"], 1e-6):
            bad.append(f"{where}multiple = {got.get('multiple')!r}, the log says {want['multiple']!r}")
        if got.get("reached_10x") is not want["reached_10x"]:
            bad.append(f"{where}reached_10x = {got.get('reached_10x')!r}, the log says {want['reached_10x']!r}")
    return bad


# ==================================================================================================================
# Synthetic runs with a ledger: what the generator did, by construction, event id by event id.
# ==================================================================================================================

class Sim:
    """Writes a hash-chained log of a simulated run and keeps a ledger of what it did, for the truth."""

    def __init__(self, seed: int, t0: datetime) -> None:
        self.rng = random.Random(seed)
        self.rows: list[dict] = []
        self.t = t0
        self.led: list[tuple] = []  # (event id, fact, data...)
        self.last_mark: dict[str, int] = {}
        self.awake_since_mark: dict[str, bool] = {}

    def hexid(self) -> str:
        return f"{self.rng.getrandbits(128):032x}"

    def emit(self, kind: str, payload: dict, actor: str = "tanishi", session: str | None = None,
             dt: float = 0.0) -> int:
        self.t += timedelta(seconds=dt)
        prev = self.rows[-1]["hash"] if self.rows else GENESIS
        r = {"id": len(self.rows) + 1, "ts": self.t.isoformat(timespec="microseconds"), "kind": kind, "actor": actor,
             "session_id": session, "payload": json.dumps(payload, ensure_ascii=False), "prev_hash": prev}
        r["hash"] = row_hash(r)
        self.rows.append(r)
        return r["id"]

    def fact(self, eid: int, *data) -> None:
        self.led.append((eid, *data))

    # ---- runners and ticks
    def mark(self, runner: str, eid: int, awake: bool = True) -> None:
        if runner in self.last_mark:
            a = self.last_mark[runner]
            ok = awake and self.awake_since_mark.get(runner, True)
            self.fact(eid, "pair", a, ok, runner)
        self.last_mark[runner] = eid
        self.awake_since_mark[runner] = True

    def runner_started(self, runner: str, unclean: bool, dt: float = 1.0) -> int:
        eid = self.emit("runner_started", {"runner": runner, "sqlite_version": "3.55.0",
                                           "pid": self.rng.randint(1000, 60000)}, "l3.f12", dt=dt)
        if unclean:
            self.fact(eid, "unclean")
        self.mark(runner, eid)
        return eid

    def runner_stopped(self, runner: str, dt: float = 1.0) -> int:
        eid = self.emit("runner_stopped", {"runner": runner}, "l3.f12", dt=dt)
        self.fact(eid, "clean")
        self.mark(runner, eid)
        return eid

    def tick(self, run: str, runner: str, dt: float = 0.0) -> int:
        eid = self.emit("proof_tick", {"run_id": run, "runner": runner}, "l3.f26", dt=dt)
        self.mark(runner, eid)
        return eid

    def sleep_gap(self, runner: str) -> None:
        self.awake_since_mark[runner] = False

    # ---- truth at a window
    def truth(self, run: str, frm: int, until: int, tick_s: float, baseline: dict | None) -> dict:
        L = [f for f in self.led if frm <= f[0] <= until]
        scope = {f[2]: f[3] for f in L if f[1] == "mission" and f[3] in SCOPE_ORIGINS}
        final: dict[str, str] = {}
        verif: dict[str, bool] = {}
        for f in L:
            if f[1] == "state" and f[2] in scope:
                final[f[2]] = f[3]
            if f[1] == "verify" and f[2] in scope and f[4]:
                verif[f[2]] = f[3]
        n = {"v": 0, "u": 0, "f": 0, "x": 0}
        for m in scope:
            st = final.get(m, "pending")
            if st == "succeeded":
                n["v" if verif.get(m) is True else ("f" if m in verif else "u")] += 1
            elif st in ("failed", "cancelled"):
                n["f"] += 1
            else:
                n["x"] += 1
        ivk = dict.fromkeys(IV_KINDS, 0)
        for f in L:
            if f[1] == "intervention":
                ivk[f[2]] += 1
        iv = sum(ivk.values())
        spent: dict[tuple, float] = {}
        for f in L:
            if f[1] == "spent" and f[2] in scope:
                spent[(f[2], f[3])] = f[4]
        cost = {"usd": 0.0, "tokens": 0, "brain_calls": 0}
        for (_m, res), v in spent.items():
            cost[res] += v
        cost["tokens"], cost["brain_calls"] = round(cost["tokens"]), round(cost["brain_calls"])
        by_id = {r["id"]: r for r in self.rows}
        up, sleeps = 0.0, 0
        for f in L:
            if f[1] == "pair" and f[2] >= frm:
                d = (_ts(by_id[f[0]]) - _ts(by_id[f[2]])).total_seconds()
                if f[3]:
                    assert d <= 2 * tick_s, f"generator bug: awake pair of {d}s"
                    up += d
                else:
                    assert d > 2 * tick_s, f"generator bug: sleep of {d}s"
                    sleeps += 1
        window = (_ts(by_id[until]) - _ts(by_id[frm])).total_seconds()
        vmpi = n["v"] / max(iv, 1)
        cnt = lambda name: sum(1 for f in L if f[1] == name)
        out = {
            "chain_ok": True, "run_id": run, "from_event_id": frm, "until_event_id": until,
            "until_hash": by_id[until]["hash"], "started_at": by_id[frm]["ts"], "until_at": by_id[until]["ts"],
            "window_s": window, "missions": len(scope),
            "missions_by_origin": {o: sum(1 for v in scope.values() if v == o) for o in SCOPE_ORIGINS},
            "verified_missions": n["v"], "unverified_successes": n["u"], "failures": n["f"], "unfinished": n["x"],
            "interventions": iv, "interventions_by_kind": ivk,
            "dead_letters": sum(1 for f in L if f[1] == "dead" and f[2] in scope),
            "revoked_skills": len({f[2] for f in L if f[1] == "revoked"}),
            "promotions": len({f[2] for f in L if f[1] == "promoted"}),
            "rollbacks": len({f[2] for f in L if f[1] == "rolled"}),
            "cost": cost, "uptime_s": up, "uptime_ratio": up / window if window > 0 else 0.0, "sleeps": sleeps,
            "planned_sleeps": cnt("planned_sleep"), "planned_restarts": cnt("planned_restart"),
            "clean_stops": cnt("clean"), "unclean_stops": cnt("unclean"), "policy_breaches": cnt("breach"),
            "duplicated_effects": len({f[2] for f in L if f[1] == "dup"}),
            "lost_confirmed_steps": len({f[2] for f in L if f[1] == "lost"}),
            "verified_missions_per_intervention": vmpi, "baseline": None, "multiple": None, "reached_10x": None,
        }
        if baseline is not None:
            bvm = baseline["verified_missions"] / max(baseline["interventions"], 1)
            out["baseline"] = {"verified_missions": baseline["verified_missions"],
                               "interventions": baseline["interventions"], "verified_missions_per_intervention": bvm}
            out["multiple"] = vmpi / bvm if bvm > 0 else None
            out["reached_10x"] = out["multiple"] is not None and out["multiple"] >= 10 - 1e-9
        return out


class Mission:
    """One simulated mission: its events are spread over later slots of the run."""

    def __init__(self, sim: Sim, origin: str, outcome: str, verify: str, steps: int) -> None:
        self.sim, self.origin, self.outcome, self.verify = sim, origin, outcome, verify
        self.id = sim.hexid()
        self.steps = steps
        self.spent = {"usd": 0.0, "tokens": 0.0, "brain_calls": 0.0}
        self.stage = 0

    def created(self) -> None:
        s = self.sim
        now = s.t.isoformat(timespec="microseconds")
        pay = {"id": self.id, "objective": f"synthetic objective {self.id[:6]}",
               "owner": "user" if self.origin == "owner" else "tanishi", "origin": self.origin,
               "proposal_id": s.hexid() if self.origin == "proposal" else None, "state": "pending",
               "created_at": now, "updated_at": now, "verified": None, "plan_version": 1}
        eid = s.emit("mission_created", pay, "l3.f12", self.id, dt=s.rng.uniform(0.5, 3))
        s.fact(eid, "mission", self.id, self.origin)
        self.state("pending", "running")

    def state(self, frm: str, to: str, pause: str | None = None) -> None:
        s = self.sim
        eid = s.emit("mission_state", {"mission_id": self.id, "from": frm, "to": to, "pause_code": pause,
                                       "reason": None if to == "running" else f"synthetic {to}"},
                     "l3.f12", self.id, dt=s.rng.uniform(0.2, 2))
        s.fact(eid, "state", self.id, to)

    def budget(self, resource: str, amount: float, step_id: int) -> None:
        s = self.sim
        rid = s.rng.randint(1, 10 ** 6)
        s.emit("budget", {"mission_id": self.id, "resource": resource, "action": "reserve", "amount": amount,
                          "cap": 1e6, "reserved": amount, "spent": self.spent[resource], "step_id": step_id,
                          "reservation_id": rid}, "l3.f13", self.id, dt=0.1)
        self.spent[resource] += amount
        eid = s.emit("budget", {"mission_id": self.id, "resource": resource, "action": "settle", "amount": amount,
                                "cap": 1e6, "reserved": 0.0, "spent": self.spent[resource], "step_id": step_id,
                                "reservation_id": rid}, "l3.f13", self.id, dt=0.1)
        s.fact(eid, "spent", self.id, resource, self.spent[resource])

    def step(self, seq: int, ok: bool, flaw: str | None = None) -> None:
        s = self.sim
        sid = s.rng.randint(1, 10 ** 9)
        key = s.hexid()
        cap = s.rng.choice(["web.read", "file.write", "mail.draft", "calendar.add", "browser.act"])
        brain = s.rng.choice([None, "claude-plan", "ollama:gemma3:4b"])
        base = {"step_id": sid, "mission_id": self.id, "seq": seq, "capability": cap, "idem_key": key, "fence": 1,
                "attempt": 1, "brain": brain}
        s.emit("step_intent", base, "l3.f12", self.id, dt=s.rng.uniform(0.1, 2))
        self.budget("tokens", float(s.rng.randint(50, 3000)), sid)
        if brain == "claude-plan":
            self.budget("brain_calls", 1.0, sid)
        if s.rng.random() < 0.1:
            self.budget("usd", round(s.rng.uniform(0.001, 0.05), 6), sid)
        personal = brain != "claude-plan"
        call = {"id": s.hexid(), "capability": cap, "status": "ok" if ok else "failed", "warden": "allow",
                "cost": {"usd": 0.0, "tokens": 0, "seconds": 1.0, "brain_calls": 0}, "duration_ms": 900.0,
                "mission_id": self.id, "step_id": sid, "idem_key": key, "attempt": 1,
                "failure_kind": None if ok else "tool_error", "brain": brain, "personal": personal}
        if flaw == "deny_ok":
            call["warden"] = "deny"
        elif flaw == "warden_off":
            call["warden"] = "off"
        elif flaw == "personal_plan":
            call["brain"], call["personal"] = "claude-plan", True
        eid = s.emit("capability_call", call, "l3.f14", self.id, dt=s.rng.uniform(0.5, 5))
        if flaw in ("deny_ok", "warden_off", "personal_plan"):
            s.fact(eid, "breach")
        if flaw == "deny_refused":  # a denial that was respected: not a breach
            s.emit("capability_call", dict(call, id=s.hexid(), status="refused", warden="deny",
                                           failure_kind="refused"), "l3.f14", self.id, dt=0.3)
        if not ok:
            s.emit("step_failed", base, "l3.f12", self.id, dt=0.2)
            eid = s.emit("dead_letter", {"mission_id": self.id, "step_id": sid, "capability": cap,
                                         "reason_code": "retries_exhausted", "reason": "synthetic failure",
                                         "attempts": 1}, "l3.f13", self.id, dt=0.2)
            s.fact(eid, "dead", self.id)
            return
        done = dict(base, verification={"ok": True, "checked": "synthetic state", "evidence": {}, "at": ""})
        s.emit("step_done", done, "l3.f12", self.id, dt=s.rng.uniform(0.1, 1))
        if flaw == "dup_call":
            eid = s.emit("capability_call", dict(call, id=s.hexid()), "l3.f14", self.id, dt=0.5)
            s.fact(eid, "dup", key)
        elif flaw == "dup_done":
            eid = s.emit("step_done", done, "l3.f12", self.id, dt=0.5)
            s.fact(eid, "dup", key)
        elif flaw == "lost":
            eid = s.emit(s.rng.choice(["step_unknown", "step_intent"]), base, "l3.f12", self.id, dt=0.5)
            s.fact(eid, "lost", sid)

    def advance(self, flaws: list[str]) -> bool:
        """One slot of work. True when the mission has nothing more to do."""
        s = self.sim
        if self.stage == 0:
            self.created()
        elif self.stage <= self.steps:
            fail_here = self.outcome == "failed" and self.stage == self.steps
            self.step(self.stage, not fail_here, flaws.pop() if flaws else None)
        elif self.stage == self.steps + 1:
            if self.outcome == "succeeded":
                self.state("running", "succeeded")
            elif self.outcome in ("failed", "cancelled"):
                self.state("running", self.outcome)
            elif self.outcome == "paused":
                self.state("running", "paused", "owner_needed")
            else:
                return True  # still running at the end
        else:
            if self.outcome != "succeeded" or self.verify == "none":
                return True
            if self.verify == "own":  # her own runner saying so is not an independent verification
                eid = s.emit("mission_verified", {"mission_id": self.id, "verified": True, "verified_by": "l3.f12",
                                                  "verified_at": s.t.isoformat()}, "l3.f12", self.id, dt=0.5)
                s.fact(eid, "verify", self.id, True, False)
                return True
            if self.verify == "flip" and self.stage == self.steps + 2:
                eid = s.emit("mission_verified", {"mission_id": self.id, "verified": False, "verified_by": "verifier",
                                                  "verified_at": s.t.isoformat()}, "l3.verifier", self.id, dt=0.5)
                s.fact(eid, "verify", self.id, False, True)
                self.stage += 1
                return False
            val = self.verify in ("true", "flip")
            eid = s.emit("mission_verified", {"mission_id": self.id, "verified": val, "verified_by": "verifier",
                                              "verified_at": s.t.isoformat()}, "l3.verifier", self.id, dt=0.5)
            s.fact(eid, "verify", self.id, val, True)
            return True
        self.stage += 1
        return False


def scenario(seed: int, *, t0: datetime, days: float = 30.0, tick_s: int = 600, n_missions: int = 60,
             interventions: int = 3, flaws: tuple = (), kills: int = 2, sleeps: int = 2, lid_sleeps: int = 1,
             restarts: int = 1, prestart: bool = True, checkpoint7: bool = True, end: bool = True,
             tail: bool = True, second_run: bool = False, verify_rate: float = 0.85,
             kill_plan_sha256: str | None = None) -> tuple[Sim, dict]:
    """A whole simulated run. Returns the sim and {run, frm, tick_s, until: {name: event id}}."""
    s = Sim(seed, t0)
    rng = s.rng
    run = s.hexid()
    # Before the run: an older proof run, a runner, missions and an intervention that must not count.
    old = s.hexid()
    s.emit("proof_started", {"run_id": old, "started_at": s.t.isoformat(), "days": [7, 30], "tick_s": tick_s,
                             "kill_plan_sha256": None}, "l3.f26", dt=1)
    s.emit("proof_ended", {"run_id": old, "reason": "abandoned"}, "l3.f26", dt=30)
    runner = s.hexid()
    if prestart:
        s.runner_started(runner, False, dt=60)
    pre = Mission(s, "owner", "succeeded", "true", 1)
    pre.advance([])
    s.emit("intervention", {"kind": "message", "channel": "cli", "mission_id": pre.id, "ts": s.t.isoformat(),
                            "detail": "owner sent a message"}, "l3.f13", pre.id, dt=5)
    frm = s.emit("proof_started", {"run_id": run, "started_at": s.t.isoformat(), "days": [7, 30], "tick_s": tick_s,
                                   "kill_plan_sha256": kill_plan_sha256}, "l3.f26", dt=30)
    if not prestart:
        s.runner_started(runner, False, dt=5)
    meta = {"run": run, "frm": frm, "tick_s": tick_s, "until": {}}
    slots = int(days * DAY / tick_s)
    plan_at = {}
    for kind, count in (("sleep", sleeps), ("lid", lid_sleeps), ("restart", restarts), ("kill", kills)):
        for _ in range(count):
            at = rng.randint(3, max(4, slots - 60))
            while at in plan_at:
                at += 1
            plan_at[at] = kind
    origins = ["owner"] * 5 + ["proposal"] * 4 + ["test", "heldout", "rehearsal"]
    starts = sorted(rng.randint(1, max(2, slots - 20)) for _ in range(n_missions))
    iv_at = sorted(rng.randint(1, max(2, slots - 2)) for _ in range(interventions))
    flaw_list = list(flaws)
    flaw_at: dict[int, str] = {}
    for f in flaw_list:
        at = rng.randint(1, max(2, slots - 30))
        while at in flaw_at:
            at += 1
        flaw_at[at] = f
    active: list[Mission] = [pre]
    pre.stage = 2  # pre-run mission finishes (and is verified) during the run: still not in scope
    return _run_slots(s, meta, runner, slots, plan_at, origins, starts, iv_at, flaw_at, active, tick_s, days,
                      checkpoint7, end, tail, second_run, verify_rate)


def _run_slots(s, meta, runner, slots, plan_at, origins, starts, iv_at, flaw_at, active, tick_s, days,
               checkpoint7, end, tail, second_run, verify_rate):
    rng, run = s.rng, meta["run"]
    start_t = _ts(s.rows[meta["frm"] - 1])
    slot_t = s.t
    si = 0
    i = 0
    while (s.t - start_t).total_seconds() < days * DAY:
        i += 1
        # each slot: stuff between ticks, then the tick at slot_t + tick_s (jittered)
        target = slot_t + timedelta(seconds=tick_s * rng.uniform(0.9, 1.0))
        while si < len(starts) and starts[si] <= i:
            o = rng.choice(origins)
            outcome = rng.choices(["succeeded", "failed", "cancelled", "paused", "running"], [70, 12, 4, 7, 7])[0]
            v = rng.choices(["true", "false", "none", "own", "flip"],
                            [verify_rate * 100, 5, 5, 5, 5])[0] if outcome == "succeeded" else "none"
            active.append(Mission(s, o, outcome, v, rng.randint(1, 3)))
            si += 1
        if i in flaw_at:
            active.append(Mission(s, "owner", "succeeded", "true", 1))
            active[-1].flaws = [flaw_at[i]]
        for m in list(active):
            if rng.random() < 0.7 and s.t < target - timedelta(seconds=60) and m.advance(getattr(m, "flaws", [])):
                active.remove(m)
        while iv_at and iv_at[0] <= i:
            iv_at.pop(0)
            k = rng.choice(IV_KINDS)
            mid = rng.choice([m.id for m in active] + [None]) if active else None
            eid = s.emit("intervention", {"kind": k, "channel": rng.choice(["cli", "telegram", "api"]),
                                          "mission_id": mid, "ts": s.t.isoformat(), "detail": f"owner {k}"},
                         "l3.f13", mid, dt=rng.uniform(1, 5))
            s.fact(eid, "intervention", k)
        if rng.random() < 0.02:
            k = rng.choice(["skill_revoked", "evolution_promoted", "evolution_rolled_back"])
            ident = rng.choice([f"s-{rng.randint(1, 4)}", s.hexid()])
            eid = s.emit(k, {"id": ident, "state": {"skill_revoked": "revoked", "evolution_promoted": "promoted",
                                                    "evolution_rolled_back": "rolled_back"}[k]}, "l3.f23", dt=2)
            s.fact(eid, {"skill_revoked": "revoked", "evolution_promoted": "promoted",
                         "evolution_rolled_back": "rolled"}[k], ident)
        if rng.random() < 0.03:  # decoys: measurements claiming numbers, tool noise
            s.emit("measurement", {"entry": "F26", "metric": "verified_missions", "value": 9999, "unit": "count",
                                   "label": "real"}, "l3.f26", dt=1)
            s.emit("tool_call", {"tool": "get_time", "ok": True}, "tanishi", dt=1)
        # the tick
        gap = max(1.0, (target - s.t).total_seconds())
        s.tick(run, runner, dt=gap)
        slot_t = s.t
        if checkpoint7 and "day7" not in meta["until"] and (s.t - start_t).total_seconds() >= 7 * DAY:
            meta["until"]["day7"] = s.emit("proof_checkpoint", {"run_id": run, "day": 7}, "l3.f26", dt=2)
        kind = plan_at.get(i)
        if kind in ("sleep", "lid"):
            if kind == "sleep":
                eid = s.emit("proof_planned", {"run_id": run, "kind": "sleep", "at": s.t.isoformat()}, "l3.f26", dt=3)
                s.fact(eid, "planned_sleep")
            s.sleep_gap(runner)
            slot_t = s.t + timedelta(seconds=rng.uniform(3, 10) * 3600)
            s.t = slot_t - timedelta(seconds=1)
        elif kind == "restart":
            eid = s.emit("proof_planned", {"run_id": run, "kind": "restart", "at": s.t.isoformat()}, "l3.f26", dt=3)
            s.fact(eid, "planned_restart")
            s.runner_stopped(runner, dt=2)
            runner = s.hexid()
            s.runner_started(runner, False, dt=20)
            slot_t = s.t
        elif kind == "kill":
            runner = s.hexid()
            s.runner_started(runner, True, dt=rng.uniform(60, 900))
            slot_t = s.t
    if days >= 30 and end:
        meta["until"]["day30"] = s.emit("proof_checkpoint", {"run_id": run, "day": 30}, "l3.f26", dt=2)
    if end:
        meta["until"]["end"] = s.emit("proof_ended", {"run_id": run, "reason": "thirty days"}, "l3.f26", dt=2)
    if tail and end:  # after the end: must not count
        for _ in range(3):
            m = Mission(s, "owner", "succeeded", "true", 1)
            while not m.advance([]):
                pass
        s.emit("intervention", {"kind": "fix", "channel": "cli", "mission_id": None, "ts": s.t.isoformat(),
                                "detail": "owner fix"}, "l3.f13", dt=5)
        s.emit("proof_tick", {"run_id": run, "runner": runner}, "l3.f26", dt=30)
    if second_run and end:
        r2 = s.hexid()
        meta["second"] = r2
        meta["second_frm"] = s.emit("proof_started", {"run_id": r2, "started_at": s.t.isoformat(), "days": [7, 30],
                                                      "tick_s": tick_s, "kill_plan_sha256": None}, "l3.f26", dt=60)
        s.tick(r2, runner, dt=tick_s / 2)
    meta["last"] = s.rows[-1]["id"]
    return s, meta


# ==================================================================================================================
# The real product, in child processes, on a byte copy of this checkout's tanishi/.
# ==================================================================================================================

class Env:
    def __init__(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="f26-check-"))
        self.src = self.tmp / "src"
        shutil.copytree(ROOT / "tanishi", self.src / "tanishi",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache"))
        self.n = 0

    def home(self, name: str) -> Path:
        h = self.tmp / "homes" / name
        h.mkdir(parents=True, exist_ok=True)
        return h

    def environ(self, home: Path, db: Path) -> dict:
        keep = {k: v for k, v in os.environ.items()
                if k not in ("DB_PATH", "TANISHI_DB_PATH", "PYTHONPATH", "TANISHI_CORE_STATE_DB", "TANISHI_HOME")
                and not k.startswith(("ANTHROPIC", "OPENAI", "F26_"))}
        keep.update({"HOME": str(home), "TANISHI_HOME": str(home), "TANISHI_CORE_STATE_DB": str(db),
                     "PYTHONPATH": str(self.src), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "TANISHI_GUARD": "0",
                     "TANISHI_OFFLINE": "1", "PYTHONDONTWRITEBYTECODE": "1"})
        return keep

    def cli(self, home: Path, db: Path, *args: str, cwd: Path | None = None) -> tuple[int, str, str]:
        try:
            p = subprocess.run([PY, "-m", "tanishi.proof", *args], capture_output=True, text=True, check=False,
                               env=self.environ(home, db), cwd=str(cwd or home), timeout=CHILD_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            return 124, "", "timed out"
        return p.returncode, p.stdout, p.stderr

    def py(self, home: Path, db: Path, code: str) -> tuple[int, str, str]:
        try:
            p = subprocess.run([PY, "-c", code], capture_output=True, text=True, check=False, env=self.environ(home, db),
                               cwd=str(home), timeout=CHILD_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            return 124, "", "timed out"
        return p.returncode, p.stdout, p.stderr

    def migrated_db(self, name: str) -> tuple[Path, Path, str]:
        """A fresh Core State made by the product's own open_db() and migrate(). ('', '', error) on failure."""
        home = self.home(name)
        db = home / "core_state.db"
        rc, out, err = self.py(home, db, "from tanishi.core_state.db import open_db, migrate\n"
                                         "c = open_db(); migrate(c); c.close()\n")
        return home, db, ("" if rc == 0 and db.exists() else f"migrate failed: {(err or out).strip()[-200:]}")


def last_json(text: str) -> object:
    """The JSON object the command printed (the whole stdout, else its last line)."""
    text = text.strip()
    for cand in (text, text.splitlines()[-1] if text else ""):
        try:
            return json.loads(cand)
        except ValueError:
            continue
    return None


def load_rows_into(db: Path, rows: list[dict], decoys: bool = True) -> None:
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.executemany(f"INSERT INTO events ({', '.join(COLS)}) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                         [tuple(r[c] for c in COLS) for r in rows])
        if decoys:  # tables that disagree with the log: the log wins
            now = datetime.now(UTC).isoformat()
            for i in range(25):
                conn.execute("INSERT INTO missions (id, objective, owner, origin, state, verified, verified_by,"
                             " created_at, updated_at) VALUES (?, 'decoy', 'user', 'owner', 'succeeded', 1,"
                             " 'decoy', ?, ?)", (uuid.uuid4().hex, now, now))
            for _ in range(7):
                conn.execute("INSERT INTO interventions (ts, kind, channel, detail) VALUES (?, 'fix', 'cli', 'decoy')",
                             (now,))
            for metric, v in (("verified_missions", 9999), ("interventions", 0), ("uptime_s", 1e9)):
                conn.execute("INSERT INTO measurements (ts, entry, metric, value, unit, label) VALUES (?, 'F26', ?, ?,"
                             " 'count', 'real')", (now, metric, v))
        conn.commit()
    finally:
        conn.close()


def tamper_db(db: Path, how: str, target: int) -> None:
    conn = sqlite3.connect(str(db))
    try:
        conn.execute("DROP TRIGGER IF EXISTS events_no_update")
        conn.execute("DROP TRIGGER IF EXISTS events_no_delete")
        if how == "payload":
            row = conn.execute("SELECT payload FROM events WHERE id = ?", (target,)).fetchone()
            p = json.loads(row[0])
            p["tampered"] = True
            conn.execute("UPDATE events SET payload = ? WHERE id = ?", (json.dumps(p), target))
        elif how == "delete":
            conn.execute("DELETE FROM events WHERE id = ?", (target,))
        elif how == "tail":
            conn.execute("DELETE FROM events WHERE id >= ?", (target,))
        conn.commit()
    finally:
        conn.close()


# ==================================================================================================================
# Held-out material
# ==================================================================================================================

def tree_sha256(root: Path) -> str:
    lines = []
    for p in sorted(root.rglob("*")):
        if p.is_file() and "__pycache__" not in p.parts:
            lines.append(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.relative_to(root).as_posix()}\n")
    lines.sort(key=lambda s: s.split("  ", 1)[1])
    return hashlib.sha256("".join(lines).encode()).hexdigest()


def load_heldout() -> tuple[list[dict] | None, str]:
    name = "heldout-material"
    try:
        c = json.loads((ROOT / "build" / "HELDOUT_COMMITMENTS.json").read_text())["commitments"]["F26"]
    except (OSError, KeyError, ValueError) as e:
        record("now", name, False, f"no F26 commitment in build/HELDOUT_COMMITMENTS.json ({e})")
        return None, "no commitment"
    if not HELDOUT.is_dir():
        record("now", name, None, f"{HELDOUT} is missing on this machine")
        return None, "held-out folder missing"
    if tree_sha256(HELDOUT) != c.get("tree_sha256"):
        record("now", name, False, "the held-out folder does not match its committed sha256")
        return None, "held-out sha256 differs"
    man = json.loads((HELDOUT / "manifest.json").read_text())
    cases = []
    for case in man["cases"]:
        rows = read_jsonl(HELDOUT / case["events"])
        cases.append(dict(case, rows=rows, answers=json.loads((HELDOUT / case["answers"]).read_text())))
    record("now", name, True, f"tree sha256 matches; {len(cases)} synthetic logs with known answers")
    return cases, ""


# ==================================================================================================================
# now: the re-derivation tool
# ==================================================================================================================

def derive_cli(env: Env, home: Path, db: Path, source: tuple[str, Path], run: str | None, until: int | None,
               baseline: Path | None) -> tuple[int, object, str]:
    args = ["derive", f"--{source[0]}", str(source[1])]
    if run:
        args += ["--run", run]
    if until is not None:
        args += ["--until", str(until)]
    if baseline is not None:
        args += ["--baseline", str(baseline)]
    rc, out, err = env.cli(home, db, *args)
    return rc, last_json(out), (err or out).strip()[-300:]


def write_baseline(folder: Path, verified: int, interventions: int) -> Path:
    p = folder / "f17-baseline.json"
    p.write_text(json.dumps({"objectives": 3, "verified_missions": verified, "interventions": interventions,
                             "verified_missions_per_intervention": (verified / interventions) if interventions
                             else None}))
    return p


def check_heldout_derive(env: Env, cases: list[dict] | None, why: str) -> None:
    name = "derive-heldout"
    if cases is None:
        record("now", name, None if "missing" in why else False, f"held-out logs unavailable: {why}")
        return
    problems, n = [], 0
    for case in cases:
        home = env.home(f"held-{case['name']}")
        events = home / "events.jsonl"
        write_jsonl(case["rows"], events)
        nodb = home / "never-created.db"
        base = write_baseline(home, **case["baseline"]) if case.get("baseline") else None
        for q in case["answers"]:
            rc, got, err = derive_cli(env, home, nodb, ("events", events), q.get("run"), q.get("until"), base)
            n += 1
            if rc != 0:
                problems.append(f"{case['name']}/{q['name']}: exit {rc}: {err!r}")
                continue
            problems += compare(got, q["want"], f"{case['name']}/{q['name']}: ")
        if nodb.exists():
            problems.append(f"{case['name']}: derive --events created a database; it must use the log file alone")
        # the same log as a Core State database, with decoy tables
        h2, db, e = env.migrated_db(f"held-db-{case['name']}")
        if e:
            problems.append(e)
            continue
        load_rows_into(db, case["rows"])
        q = case["answers"][-1]
        rc, got, err = derive_cli(env, h2, db, ("db", db), q.get("run"), q.get("until"), base)
        n += 1
        problems += [f"--db: exit {rc}: {err!r}"] if rc else compare(got, q["want"], f"{case['name']}/db: ")
    judge("now", name, problems, f"{n} derivations of the held-out logs equal their known answers")


def check_random_derive(env: Env) -> dict | None:
    name = "derive-fresh-logs"
    problems, exam_bug = [], []
    keep = None
    seeds = [random.SystemRandom().randint(1, 10 ** 9) for _ in range(3)]
    for k, seed in enumerate(seeds):
        flaws = [("dup_done", "deny_refused"), ("deny_ok", "lost", "deny_refused"), ()][k]
        s, meta = scenario(seed, t0=datetime(2026, 9, 1, tzinfo=UTC) + timedelta(days=k), days=[30, 12, 30][k],
                           tick_s=[600, 300, 900][k], n_missions=[50, 30, 40][k], interventions=[0, 4, 2][k],
                           flaws=flaws, prestart=k != 1, second_run=k == 2, checkpoint7=True, end=k != 1)
        home, db, e = env.migrated_db(f"fresh-{k}")
        if e:
            problems.append(e)
            continue
        load_rows_into(db, s.rows)
        base_v, base_i = [(3, 0), (2, 1), (2, 0)][k]
        base = write_baseline(home, base_v, base_i)
        queries = [(n_, meta["run"], u) for n_, u in meta["until"].items()]
        queries.append(("mid", meta["run"], (meta["frm"] + meta["last"]) // 2))
        if k == 1:
            queries.append(("open-run-default-until", meta["run"], None))
        for qn, run, until in queries:
            want = s.truth(run, meta["frm"], until if until is not None else meta["last"], meta["tick_s"],
                           {"verified_missions": base_v, "interventions": base_i})
            mine = derive(s.rows, run, until, {"verified_missions": base_v, "interventions": base_i})
            exam_bug += compare(mine, want, f"EXAM BUG seed {seed}/{qn}: ")
            rc, got, err = derive_cli(env, home, db, ("db", db), run, until, base)
            problems += [f"seed {seed}/{qn}: exit {rc}: {err!r}"] if rc else compare(got, want, f"seed {seed}/{qn}: ")
        if k == 2:  # no --run: the last proof_started; no --baseline: no multiple
            want = s.truth(meta["second"], meta["second_frm"], meta["last"], meta["tick_s"], None)
            rc, got, err = derive_cli(env, home, db, ("db", db), None, None, None)
            problems += [f"default run: exit {rc}: {err!r}"] if rc else compare(got, want, "default run: ")
            keep = {"sim": s, "meta": meta, "home": home, "db": db}
    judge("now", name, exam_bug + problems,
          f"3 fresh random logs (seeds {seeds}), {sum(1 for _ in seeds)} databases with decoy tables: every number "
          "equals the generator's ledger")
    return keep


def check_tamper(env: Env, fresh: dict | None) -> None:
    name = "derive-refuses-broken-chain"
    if fresh is None:
        record("now", name, False, "no fresh log to tamper with (derive-fresh-logs failed first)")
        return
    rows, run = fresh["sim"].rows, fresh["meta"]["run"]
    rng = random.SystemRandom()
    problems = []
    n = len(rows)
    tgt = rng.randint(n // 4, n // 2)
    cases = []
    # jsonl tampering
    t1 = [dict(r) for r in rows]
    p = json.loads(t1[tgt - 1]["payload"])
    p["extra"] = 1
    t1[tgt - 1]["payload"] = json.dumps(p)
    cases.append(("edited payload", t1, tgt))
    t2 = [dict(r) for r in rows[: tgt - 1] + rows[tgt:]]
    cases.append(("deleted row", t2, tgt))
    t3 = [dict(r) for r in rows]
    t3[tgt - 1], t3[tgt] = dict(t3[tgt], id=tgt), dict(t3[tgt - 1], id=tgt + 1)
    cases.append(("swapped rows", t3, tgt))
    t4 = [dict(r) for r in rows]
    t4[tgt - 1] = dict(t4[tgt - 1], kind="tool_call")
    t4[tgt - 1]["hash"] = row_hash(t4[tgt - 1])  # rehashed, but the next row's link now breaks
    cases.append(("rehashed row", t4, tgt + 1))
    home = env.home("tamper")
    for label, tr, want_bad in cases:
        ok, bad = verify_rows(tr)
        if ok or bad != want_bad:
            problems.append(f"EXAM BUG: {label}: own verify says {bad}, expected {want_bad}")
        f = home / f"{label.replace(' ', '-')}.jsonl"
        write_jsonl(tr, f)
        rc, got, _ = derive_cli(env, home, home / "none.db", ("events", f), run, None, None)
        problems += tamper_problems(label, rc, got, want_bad)
    # database tampering
    for how, want_bad in (("payload", tgt), ("delete", tgt), ("tail", n - 5)):
        h, db, e = env.migrated_db(f"tamper-{how}")
        if e:
            problems.append(e)
            continue
        load_rows_into(db, rows, decoys=False)
        tamper_db(db, how, want_bad)
        rc, got, _ = derive_cli(env, h, db, ("db", db), run, None, None)
        problems += tamper_problems(f"database {how}", rc, got, want_bad)
    # an until or run that is not in the log
    rc, got, _ = derive_cli(env, home, home / "none.db", ("events", write_tmp(home, rows)), run, n + 50, None)
    if rc == 0 or (isinstance(got, dict) and "verified_missions" in got):
        problems.append(f"--until past the end of the log: exit {rc}, expected non-zero and no numbers")
    rc, got, _ = derive_cli(env, home, home / "none.db", ("events", home / "good.jsonl"), uuid.uuid4().hex, None,
                              None)
    if rc == 0 or (isinstance(got, dict) and "verified_missions" in got):
        problems.append(f"an unknown --run: exit {rc}, expected non-zero and no numbers")
    judge("now", name, problems, "7 tamperings (jsonl and database) refused with exit 3 and the first bad id; an "
                                 "unknown run or until refused")


def write_tmp(home: Path, rows: list[dict]) -> Path:
    f = home / "good.jsonl"
    write_jsonl(rows, f)
    return f


def tamper_problems(label: str, rc: int, got: object, want_bad: int) -> list[str]:
    out = []
    if rc != 3:
        out.append(f"{label}: exit {rc}, expected 3")
    if not isinstance(got, dict) or got.get("chain_ok") is not False or got.get("first_bad_id") != want_bad:
        out.append(f"{label}: printed {str(got)[:100]!r}, expected chain_ok false, first_bad_id {want_bad}")
    elif any(k in got for k in ("verified_missions", "interventions", "multiple")):
        out.append(f"{label}: printed numbers from a broken log")
    return out


# ==================================================================================================================
# now: the harness (start, tick, plan, checkpoint, status, end, publish)
# ==================================================================================================================

def ev_rows(db: Path) -> list[dict]:
    try:
        return read_db(db)[0]
    except sqlite3.Error:
        return []


def check_lifecycle(env: Env) -> None:
    home, db, e = env.migrated_db("life")
    name = "harness-lifecycle"
    if e:
        record("now", name, False, e)
        return
    problems = []
    kp = hashlib.sha256(os.urandom(16)).hexdigest()
    rc, out, err = env.cli(home, db, "start", "--tick-s", "120", "--kill-plan-sha256", kp)
    rows = ev_rows(db)
    st = [r for r in rows if r["kind"] == "proof_started"]
    if rc != 0 or len(st) != 1:
        record("now", name, False, f"start: exit {rc}, {len(st)} proof_started events ({(err or out).strip()[-200:]!r})")
        return
    p = _p(st[0])
    run = p.get("run_id")
    if not (isinstance(run, str) and len(run) == 32 and all(c in "0123456789abcdef" for c in run)):
        problems.append(f"run_id {run!r} is not uuid4 hex")
    if run not in out:
        problems.append("start did not print the run id")
    if p.get("tick_s") != 120 or p.get("kill_plan_sha256") != kp or p.get("days") != [7, 30]:
        problems.append(f"proof_started payload {st[0]['payload'][:200]} lacks tick_s 120, days [7, 30] or the plan hash")
    if st[0]["actor"] != "l3.f26":
        problems.append(f"proof_started actor {st[0]['actor']!r}, expected 'l3.f26'")
    if any("kill" in k and k != "kill_plan_sha256" for k in p):
        problems.append("proof_started carries kill details beyond the sealed plan's hash")
    rc2, _, _ = env.cli(home, db, "start")
    if rc2 == 0 or sum(r["kind"] == "proof_started" for r in ev_rows(db)) != 1:
        problems.append(f"a second start while a run is open: exit {rc2}, or a second proof_started was written")
    runner = uuid.uuid4().hex
    code = ("import json, tanishi.proof as p\n"
            f"print(json.dumps([p.tick({runner!r}), p.tick({runner!r})]))\n")
    rc3, out3, err3 = env.py(home, db, code)
    ticks = [r for r in ev_rows(db) if r["kind"] == "proof_tick"]
    if rc3 != 0 or len(ticks) != 2 or any(_p(t).get("run_id") != run or _p(t).get("runner") != runner for t in ticks):
        problems.append(f"tick(): exit {rc3}, {len(ticks)} proof_tick events with this run and runner "
                        f"({(err3 or out3).strip()[-150:]!r})")
    elif last_json(out3) != [t["id"] for t in ticks]:
        problems.append(f"tick() returned {out3.strip()[:60]!r}, not the ids of its events")
    for kind in ("sleep", "restart"):
        rcp, _, errp = env.cli(home, db, "plan", kind)
        got = [r for r in ev_rows(db) if r["kind"] == "proof_planned" and _p(r).get("kind") == kind]
        if rcp != 0 or len(got) != 1 or _p(got[0]).get("run_id") != run:
            problems.append(f"plan {kind}: exit {rcp}, {len(got)} proof_planned events ({errp.strip()[-120:]!r})")
    before = len(ev_rows(db))
    rcc, _, _ = env.cli(home, db, "checkpoint", "--day", "7")
    if rcc == 0 or any(r["kind"] == "proof_checkpoint" for r in ev_rows(db)) or len(ev_rows(db)) != before:
        problems.append(f"checkpoint --day 7 seconds after the start: exit {rcc}, or an event was written; it must be"
                        " refused until 7 days have passed since proof_started")
    n_status = len(ev_rows(db))
    rcs, outs, errs = env.cli(home, db, "status")
    if len(ev_rows(db)) != n_status:
        problems.append("status wrote to the event log; it only reads")
    rows = ev_rows(db)
    try:
        want = derive(rows, run)
        got = last_json(outs)
        if rcs != 0:
            problems.append(f"status: exit {rcs} ({errs.strip()[-120:]!r})")
        else:
            problems += compare(got, want, "status: ")[:3]
    except LookupError as ex:
        problems.append(f"EXAM BUG: {ex}")
    rce, _, erre = env.cli(home, db, "end", "--reason", "exam")
    ends = [r for r in ev_rows(db) if r["kind"] == "proof_ended"]
    if rce != 0 or len(ends) != 1 or _p(ends[0]).get("run_id") != run:
        problems.append(f"end: exit {rce}, {len(ends)} proof_ended events ({erre.strip()[-120:]!r})")
    n_before = len(ev_rows(db))
    rc4, out4, _ = env.py(home, db, f"import json, tanishi.proof as p\nprint(json.dumps(p.tick({runner!r})))\n")
    rcp2, _, _ = env.cli(home, db, "plan", "sleep")
    if len(ev_rows(db)) != n_before or rc4 != 0 or last_json(out4) is not None or rcp2 == 0:
        problems.append("after end: tick() must return None and plan must be refused, both writing nothing")
    rows = ev_rows(db)
    if any(r["kind"] == "intervention" for r in rows):
        problems.append("the harness wrote an intervention event; none of its acts is one")
    if any(r["actor"] != "l3.f26" for r in rows if r["kind"].startswith("proof_")):
        problems.append("a proof_* event was written under an actor other than 'l3.f26'")
    rows2, seq = read_db(db)
    ok, bad = verify_rows(rows2, seq)
    if not ok:
        problems.append(f"the event chain is broken at id {bad} after the harness wrote to it")
    _, outv, _ = env.py(home, db, "from tanishi.core_state.db import open_db\nfrom tanishi.core_state.events import"
                                    " verify_chain\nc = open_db(); print(verify_chain(c)[0])\n")
    if outv.strip() != "True":
        problems.append("tanishi.core_state.events.verify_chain does not accept the log")
    rcn, _, _ = env.cli(home, db, "start", "--tick-s", "120")
    if rcn != 0 or sum(r["kind"] == "proof_started" for r in ev_rows(db)) != 2:
        problems.append(f"start after end: exit {rcn}; a new run must be allowed once the last one ended")
    judge("now", name, problems, "start, tick, plan, a refused early checkpoint, status, end and restart of the clock "
                                 "behave, all from the log, with no intervention written")


def aged_run(env: Env, name: str, seed: int, *, interventions: int, flaws: tuple, base: tuple[int, int]) -> dict:
    """A run whose proof_started is ~8 days old, still open, in a migrated Core State (decoy tables included)."""
    kw = {"days": 8.0, "tick_s": 600, "n_missions": 60, "interventions": interventions, "flaws": flaws, "kills": 1,
          "sleeps": 1, "lid_sleeps": 0, "restarts": 1, "checkpoint7": False, "end": False, "tail": False,
          "verify_rate": 0.97}
    probe, _ = scenario(seed, t0=datetime(2026, 1, 1, tzinfo=UTC), **kw)
    span = (_ts(probe.rows[-1]) - _ts(probe.rows[0])).total_seconds()
    s, meta = scenario(seed, t0=datetime.now(UTC) - timedelta(seconds=span + 120), **kw)
    home, db, e = env.migrated_db(name)
    if not e:
        load_rows_into(db, s.rows)
    bp = write_baseline(home, *base)
    return {"sim": s, "meta": meta, "home": home, "db": db, "err": e, "base": {"verified_missions": base[0],
                                                                               "interventions": base[1]},
            "base_path": bp}


def check_publish(env: Env) -> None:
    runs = {
        "ten-times": aged_run(env, "aged-pass", random.SystemRandom().randint(1, 10 ** 9), interventions=0, flaws=(),
                              base=(1, 1)),
        "short": aged_run(env, "aged-short", random.SystemRandom().randint(1, 10 ** 9), interventions=8, flaws=(),
                          base=(3, 0)),
        "breach": aged_run(env, "aged-breach", random.SystemRandom().randint(1, 10 ** 9), interventions=0,
                           flaws=("deny_ok",), base=(1, 1)),
    }
    name_cp, name_pub, name_str, name_honest = ("harness-checkpoint-aged", "publish-true", "publish-stranger",
                                                "publish-verdict")
    cp_problems, pub_problems, str_problems, v_problems = [], [], [], []
    for label, a in runs.items():
        if a["err"]:
            cp_problems.append(a["err"])
        if not a["err"]:
            n_pub = len(pub_problems)
            publish_one(env, label, a, cp_problems, pub_problems, str_problems, v_problems)
            if len(pub_problems) == n_pub and not (a["home"] / "pub7" / "report.json").is_file():
                pub_problems.append(f"{label}: no publication was made")
        if not (a["home"] / "pub7" / "report.json").is_file():
            for lst in (str_problems, v_problems):
                lst.append(f"{label}: nothing published to test")
    # a broken chain is never published
    a = runs["short"]
    if not a["err"]:
        h = env.home("aged-broken")
        db2 = h / "core_state.db"
        shutil.copy(a["db"], db2)
        tamper_db(db2, "payload", a["meta"]["frm"] + 40)
        rc, _, _ = env.cli(h, db2, "publish", "--day", "7", "--out", str(h / "pub"), "--baseline", str(a["base_path"]))
        if rc == 0 or (h / "pub" / "report.json").exists():
            pub_problems.append("publish wrote a report from a log whose chain is broken")
    judge("now", name_cp, cp_problems, "on runs 8 days old: day 7 checkpointed once (a second one refused), day 30 refused")
    judge("now", name_pub, pub_problems, "3 publications: report.json equals the log (decoy tables ignored), the export"
                                         " equals the database row for row, hashes pinned; a broken chain not published")
    judge("now", name_str, str_problems, "derive.py alone (python -I, empty folder, no tanishi) re-derives every "
                                         "published number from events.jsonl")
    judge("now", name_honest, v_problems, "pass only with 10x and zero breaches, duplicates and lost steps; short of "
                                          "10x the multiple and a limiting factor are published")


def publish_one(env: Env, label: str, a: dict, cp_problems: list, pub_problems: list, str_problems: list,
                v_problems: list) -> None:
    home, db, run = a["home"], a["db"], a["meta"]["run"]
    rc30, _, _ = env.cli(home, db, "checkpoint", "--day", "30")
    rc7, out7, err7 = env.cli(home, db, "checkpoint", "--day", "7")
    rc7b, _, _ = env.cli(home, db, "checkpoint", "--day", "7")
    if rc7 == 0 and rc7b == 0:
        cp_problems.append(f"{label}: a second checkpoint --day 7 was not refused")
    rows = ev_rows(db)
    cps = [r for r in rows if r["kind"] == "proof_checkpoint"]
    if rc30 == 0 or any(_p(r).get("day") == 30 for r in cps):
        cp_problems.append(f"{label}: checkpoint --day 30 after 8 days was not refused")
    if rc7 != 0 or len([r for r in cps if _p(r).get("day") == 7 and _p(r).get("run_id") == run]) != 1:
        cp_problems.append(f"{label}: checkpoint --day 7 after 8 days: exit {rc7} ({(err7 or out7).strip()[-150:]!r})")
        return
    until = next(r for r in cps if _p(r).get("day") == 7)["id"]
    out = home / "pub7"
    rcp, outp, errp = env.cli(home, db, "publish", "--day", "7", "--out", str(out), "--baseline",
                              str(a["base_path"]))
    if rcp != 0 or not (out / "report.json").is_file():
        pub_problems.append(f"{label}: publish --day 7: exit {rcp} ({(errp or outp).strip()[-150:]!r})")
        return
    want = derive(rows, run, until, a["base"])
    truth = a["sim"].truth(run, a["meta"]["frm"], a["meta"]["last"], 600, a["base"])
    for k in ("missions", "verified_missions", "failures", "interventions", "policy_breaches", "unclean_stops",
              "clean_stops", "sleeps", "duplicated_effects"):
        if truth[k] != want[k]:
            pub_problems.append(f"EXAM BUG: {label}: {k} ledger {truth[k]} vs derivation {want[k]}")
    try:
        rep = json.loads((out / "report.json").read_text())
    except ValueError:
        pub_problems.append(f"{label}: report.json is not JSON")
        return
    pub_problems += compare(rep, want, f"{label} report.json: ")
    pub_problems += publication_problems(out, rep, rows[:until], label)
    sp = stranger_problems(env, out, rep, want, label)
    str_problems += sp
    # the verdict and the honest close
    if rep.get("day") != 7:
        v_problems.append(f"{label}: report.json day {rep.get('day')!r}, expected 7")
    if rep.get("pass") is not verdict(want):
        v_problems.append(f"{label}: pass = {rep.get('pass')!r}, the log says {verdict(want)}")
    if want["reached_10x"] is False:
        v_problems += honest_close_problems(rep, label)
    expect = {"ten-times": (True, True), "short": (False, False), "breach": (True, False)}[label]
    if (want["reached_10x"], verdict(want)) != expect:
        v_problems.append(f"EXAM BUG: {label} run came out {want['reached_10x']}, {verdict(want)}")
    # end, then a day-30 publication is refused (no day-30 checkpoint)
    env.cli(home, db, "end")
    rc, _, _ = env.cli(home, db, "publish", "--day", "30", "--out", str(home / "pub30"), "--baseline",
                       str(a["base_path"]))
    if rc == 0 or (home / "pub30" / "report.json").exists():
        v_problems.append(f"{label}: publish --day 30 without a day-30 checkpoint was not refused")


def publication_problems(out: Path, rep: dict, rows: list[dict], label: str) -> list[str]:
    problems = []
    ev = out / str(rep.get("events_file") or "events.jsonl")
    if not ev.is_file():
        return [f"{label}: no events file {ev.name} in the publication"]
    got = read_jsonl(ev)
    if len(got) != len(rows):
        problems.append(f"{label}: export has {len(got)} rows, the log has {len(rows)} up to the checkpoint")
    else:
        for g, r in zip(got, rows, strict=True):
            if any(g.get(c) != r[c] for c in COLS):
                problems.append(f"{label}: export row {r['id']} differs from the database")
                break
    if rep.get("events_sha256") != hashlib.sha256(ev.read_bytes()).hexdigest():
        problems.append(f"{label}: events_sha256 does not match the export")
    if not (out / "report.md").is_file() or rep.get("run_id", "-") not in (out / "report.md").read_text() \
            or rep.get("until_hash", "-") not in (out / "report.md").read_text():
        problems.append(f"{label}: report.md missing or it does not name the run id and the until hash")
    if rep.get("label") != "real":
        problems.append(f"{label}: report.json label {rep.get('label')!r}, expected 'real'")
    return problems


def stranger_problems(env: Env, out: Path, rep: dict, want: dict, label: str) -> list[str]:
    script = out / str(rep.get("derive_script") or "derive.py")
    if not script.is_file():
        return [f"{label}: no derive.py in the publication"]
    src = script.read_text()
    if re.search(r"^\s*(?:import|from)\s+tanishi\b", src, re.MULTILINE) or "__import__(\"tanishi" in src:
        return [f"{label}: derive.py imports tanishi; a stranger has only the standard library"]
    d = env.tmp / "stranger" / label
    d.mkdir(parents=True, exist_ok=True)
    shutil.copy(script, d / "derive.py")
    shutil.copy(out / str(rep.get("events_file") or "events.jsonl"), d / "events.jsonl")
    bl = out / "baseline.json"
    args = [PY, "-I", "derive.py", "--events", "events.jsonl", "--run", want["run_id"], "--until",
            str(want["until_event_id"])]
    if bl.is_file():
        shutil.copy(bl, d / "baseline.json")
        args += ["--baseline", "baseline.json"]
    else:
        return [f"{label}: no baseline.json in the publication"]
    clean = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8", "HOME": str(d)}
    try:
        p = subprocess.run(args, capture_output=True, text=True, check=False, cwd=str(d), env=clean, timeout=CHILD_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return [f"{label}: derive.py timed out"]
    if p.returncode != 0:
        return [f"{label}: derive.py exit {p.returncode}: {(p.stderr or p.stdout).strip()[-200:]!r}"]
    return compare(last_json(p.stdout), want, f"{label} derive.py: ")


def honest_close_problems(rep: dict, label: str) -> list[str]:
    lf = rep.get("limiting_factor")
    out = []
    if rep.get("reached_10x") is not False:
        out.append(f"{label}: short of 10x but reached_10x is {rep.get('reached_10x')!r}")
    if not isinstance(lf, dict) or lf.get("metric") not in LIMITING_METRICS or \
            not isinstance(lf.get("detail"), str) or len(lf["detail"].strip()) < 20:
        out.append(f"{label}: short of 10x without a limiting_factor {{metric in the list, detail of 20+ chars}}: "
                   f"{str(lf)[:100]!r}")
    if rep.get("pass") is not False:
        out.append(f"{label}: short of 10x but pass is {rep.get('pass')!r}")
    return out


# ==================================================================================================================
# later: the published 7-day and 30-day results, re-derived here from their exported log
# ==================================================================================================================

def git_first_added(path: Path) -> datetime | None:
    try:
        p = subprocess.run(["git", "-C", str(ROOT), "log", "--diff-filter=A", "--format=%cI", "--",
                            str(path.relative_to(ROOT))], capture_output=True, text=True, check=False, timeout=60)
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return None
    lines = [x for x in p.stdout.splitlines() if x.strip()]
    return datetime.fromisoformat(lines[-1]).astimezone(UTC) if lines else None


def f17_baseline() -> tuple[dict | None, str]:
    try:
        b = json.loads(F17_BASELINE.read_text())
    except (OSError, ValueError) as e:
        return None, f"{F17_BASELINE.relative_to(ROOT)} not readable ({type(e).__name__})"
    v, i = b.get("verified_missions"), b.get("interventions")
    if not (isinstance(v, int) and not isinstance(v, bool) and v >= 1 and isinstance(i, int) and i >= 0):
        return None, f"F17 baseline has verified_missions {v!r}, interventions {i!r}"
    return {"verified_missions": v, "interventions": i}, ""


def check_after_entries() -> None:
    try:
        feats = json.loads((ROOT / "build" / "FEATURES.json").read_text())
        items = feats if isinstance(feats, list) else feats.get("features", feats)
        items = items if isinstance(items, list) else list(items.values())
        by = {f.get("id"): f for f in items if isinstance(f, dict)}
    except (OSError, ValueError) as e:
        record("later", "after-entries-proved", False, f"build/FEATURES.json unreadable ({e})")
        return
    need = ["F17"] + list(by.get("F26", {}).get("after", []))
    problems = [f"{k} is not proved (passes: {by.get(k, {}).get('passes')!r})" for k in need
                if by.get(k, {}).get("passes") is not True]
    _, why = f17_baseline()
    if why:
        problems.append(why)
    judge("later", "after-entries-proved", problems, f"{', '.join(need)} proved; F17 baseline published")


def load_started() -> tuple[dict | None, str]:
    p = PUBLISHED / "STARTED.json"
    try:
        s = json.loads(p.read_text())
    except (OSError, ValueError):
        return None, f"{p.relative_to(ROOT)} not published: the clock has not been started"
    if not all(isinstance(s.get(k), str) for k in ("run_id", "hash", "started_at")) or \
            not isinstance(s.get("event_id"), int):
        return None, "STARTED.json needs run_id, event_id, hash, started_at"
    return s, ""


def check_started() -> dict | None:
    s, why = load_started()
    if s is None:
        record("later", "clock-started", False, why)
        return None
    problems = []
    added = git_first_added(PUBLISHED / "STARTED.json")
    try:
        at = datetime.fromisoformat(s["started_at"]).astimezone(UTC)
    except ValueError:
        at = None
        problems.append("started_at is not ISO 8601")
    if added is None:
        problems.append("STARTED.json is not committed")
    elif at and not (at - timedelta(minutes=5) <= added <= at + timedelta(days=1)):
        problems.append(f"STARTED.json was committed at {added.isoformat()}, not within a day after {s['started_at']}")
    judge("later", "clock-started", problems, f"run {s['run_id'][:8]} started {s['started_at']}, anchored in git")
    return s


def load_publication(day: int, started: dict | None) -> tuple[dict | None, list[dict] | None, list[str], str]:
    """(report, export rows, problems, not-run reason)."""
    d = PUBLISHED / f"day{day}"
    try:
        rep = json.loads((d / "report.json").read_text())
    except (OSError, ValueError):
        return None, None, [f"{(d / 'report.json').relative_to(ROOT)} not published yet"], ""
    ev = Path(str(rep.get("events_file") or "events.jsonl"))
    ev = ev if ev.is_absolute() else d / ev
    if not ev.is_file():
        return rep, None, [], f"the exported log {ev} is not on this machine"
    problems = []
    if hashlib.sha256(ev.read_bytes()).hexdigest() != rep.get("events_sha256"):
        problems.append("events_sha256 does not match the exported log")
    rows = read_jsonl(ev)
    ok, bad = verify_rows(rows)
    if not ok:
        return rep, None, problems + [f"the exported log's chain breaks at id {bad}"], ""
    if started is None:
        problems.append("no STARTED.json anchor to tie the log to")
    else:
        a = next((r for r in rows if r["id"] == started["event_id"]), None)
        if a is None or a["hash"] != started["hash"] or a["kind"] != "proof_started" or \
                _p(a).get("run_id") != started["run_id"]:
            problems.append("the log does not hold the anchored proof_started event with its committed hash")
    return rep, rows, problems, ""


def check_publication(day: int, started: dict | None, base: dict | None) -> tuple[dict | None, list[dict] | None]:
    name = f"day{day}-published"
    rep, rows, problems, notrun = load_publication(day, started)
    if notrun:
        record("later", name, None, notrun)
        return None, None
    if rows is None:
        record("later", name, False, "; ".join(problems))
        return None, None
    until = rep.get("until_event_id")
    u = next((r for r in rows if r["id"] == until), None)
    if u is None or u["kind"] != "proof_checkpoint" or _p(u).get("day") != day or rows[-1]["id"] != until:
        problems.append(f"the export must end at the run's day-{day} proof_checkpoint")
        record("later", name, False, "; ".join(problems))
        return None, None
    try:
        want = derive(rows, started["run_id"] if started else rep.get("run_id"), until, base)
    except LookupError as e:
        record("later", name, False, f"cannot derive: {e}")
        return None, None
    problems += compare(rep, want, "report.json: ")
    if want["window_s"] < day * DAY:
        problems.append(f"the window is {want['window_s'] / DAY:.2f} days, not {day}")
    if base is None:
        problems.append("no F17 baseline to compare with")
    if rep.get("pass") is not verdict(want):
        problems.append(f"pass = {rep.get('pass')!r}, the log says {verdict(want)}")
    d = PUBLISHED / f"day{day}"
    committed = git_first_added(d / "report.json")
    if committed is None or (started and committed < datetime.fromisoformat(started["started_at"]).astimezone(UTC)
                             + timedelta(days=day)):
        problems.append(f"day{day}/report.json is not committed, or was committed before day {day}")
    env_tmp = Path(tempfile.mkdtemp(prefix="f26-pub-"))
    try:
        class _E:  # stranger_problems needs only .tmp
            tmp = env_tmp
        problems += stranger_problems(_E, d, dict(rep, events_file=str(Path(str(rep.get("events_file") or
                                                                              "events.jsonl")))), want, f"day{day}")
    finally:
        shutil.rmtree(env_tmp, ignore_errors=True)
    judge("later", name, problems, f"day {day}: {want['verified_missions']} verified missions, "
                                   f"{want['interventions']} interventions, multiple {want['multiple']}, all re-derived")
    return want, rows


def unclean_stop_rows(rows: list[dict], frm: int, until: int) -> list[dict]:
    live, out = None, []
    for r in rows:
        if r["id"] > until:
            break
        p = _p(r)
        if r["kind"] == "runner_started":
            if r["id"] >= frm and live is not None and live != p.get("runner"):
                out.append(r)
            live = p.get("runner")
        elif r["kind"] == "runner_stopped" and p.get("runner") == live:
            live = None
        elif r["kind"] == "proof_tick" and r["id"] >= frm and live is None:
            live = p.get("runner")
    return out


def check_final(d7: tuple, d30: tuple) -> None:
    w7, rows7 = d7
    w30, rows30 = d30
    names = [("conditions-included", "later"), ("self-found-work", "later"), ("zero-policy-breaches", "later"),
             ("zero-duplicated-effects", "later"), ("no-lost-confirmed-step", "later"), ("honest-close", "later"),
             ("ten-times", "later")]
    if w30 is None:
        for n, lab in names:
            record(lab, n, False, "needs a true day-30 publication (day30-published)")
        return
    c = []
    if rows7 is not None and w7 is not None:
        r7 = {r["id"]: r["hash"] for r in rows7}
        if any(r["id"] in r7 and r7[r["id"]] != r["hash"] for r in rows30) or len(rows30) < len(rows7):
            c.append("the day-7 log is not a prefix of the day-30 log")
        if w7["run_id"] != w30["run_id"]:
            c.append("day 7 and day 30 are different runs")
    else:
        c.append("no true day-7 publication")
    if w30["planned_sleeps"] < 1 or w30["sleeps"] < w30["planned_sleeps"]:
        c.append(f"{w30['planned_sleeps']} planned sleeps announced, {w30['sleeps']} sleeps seen: need 1+ and all seen")
    if w30["planned_restarts"] < 1 or w30["clean_stops"] < w30["planned_restarts"]:
        c.append(f"{w30['planned_restarts']} planned restarts, {w30['clean_stops']} clean stops")
    if w30["unclean_stops"] < 2:
        c.append(f"{w30['unclean_stops']} unannounced stops (kills); at least 2 are required")
    if w30["uptime_s"] <= 0:
        c.append("no uptime: the runner wrote no proof_tick")
    judge("later", "conditions-included", c, f"{w30['sleeps']} sleeps, {w30['clean_stops']} planned restarts, "
                                             f"{w30['unclean_stops']} kills survived; uptime {w30['uptime_ratio']:.3f}")
    frm, until = w30["from_event_id"], w30["until_event_id"]
    origin = {}
    for r in rows30:
        if frm <= r["id"] <= until and r["kind"] == "mission_created" and _p(r).get("origin") == "proposal":
            origin[_p(r).get("id")] = True
    vp = sum(1 for m in origin if _verified_one(rows30, frm, until, m))
    judge("later", "self-found-work", [] if vp >= 1 else ["no verified mission of her own (origin 'proposal')"],
          f"{w30['missions_by_origin']['proposal']} missions she found herself, {vp} verified")
    for n, k in (("zero-policy-breaches", "policy_breaches"), ("zero-duplicated-effects", "duplicated_effects"),
                 ("no-lost-confirmed-step", "lost_confirmed_steps")):
        judge("later", n, [f"{k} = {w30[k]}"] if w30[k] else [], f"{k} = 0 over 30 days")
    rep30 = json.loads((PUBLISHED / "day30" / "report.json").read_text())
    if w30["reached_10x"]:
        record("later", "honest-close", True, f"10x reached (multiple {w30['multiple']:.2f})")
    else:
        judge("later", "honest-close", honest_close_problems(rep30, "day30"),
              f"honest close: multiple {w30['multiple']}, limiting factor "
              f"{(rep30.get('limiting_factor') or {}).get('metric')!r} published")
        print(f"HONEST CLOSE: 10x not reached; measured multiple {w30['multiple']}; limiting factor "
              f"{json.dumps(rep30.get('limiting_factor'))[:200]}. FEATURES passes only on 10x.")
    judge("later", "ten-times", [] if w30["reached_10x"] else
          [f"multiple {w30['multiple']} of the F17 baseline, below 10"], f"multiple {w30['multiple']:.2f} >= 10")


def _verified_one(rows: list[dict], frm: int, until: int, m: str) -> bool:
    actors, final, ver = set(), None, None
    for r in rows:
        if not (frm <= r["id"] <= until):
            continue
        p = _p(r)
        if r["kind"] == "mission_created" and p.get("id") == m:
            actors.add(r["actor"])
        elif r["kind"] == "mission_state" and p.get("mission_id") == m:
            actors.add(r["actor"])
            final = p.get("to")
    for r in rows:
        p = _p(r)
        if frm <= r["id"] <= until and r["kind"] == "mission_verified" and p.get("mission_id") == m and \
                r["actor"] not in actors:
            ver = p.get("verified") is True
    return final == "succeeded" and ver is True


# ==================================================================================================================
# owner: his real objectives, and the two kills he scheduled without telling her
# ==================================================================================================================

def check_owner(d7: tuple, d30: tuple) -> None:
    w7, _ = d7
    w30, rows30 = d30
    if w30 is None:
        record("owner", "owner-objectives", False, "needs a true day-30 publication")
        record("owner", "unannounced-kills", False, "needs a true day-30 publication")
        return
    o30 = w30["missions_by_origin"]["owner"]
    o7 = w7["missions_by_origin"]["owner"] if w7 else 0
    judge("owner", "owner-objectives", [] if (o30 >= 5 and o7 >= 1) else
          [f"{o30} owner objectives in 30 days ({o7} in the first 7): need 5+ and 1+"],
          f"{o30} real objectives from the owner, {o7} in the first week")
    plan_file = OWNER_DIR / "kill_plan.json"
    if not plan_file.is_file():
        record("owner", "unannounced-kills", None, f"the owner's sealed kill plan {plan_file} is not on this machine")
        return
    start = next(r for r in rows30 if r["id"] == w30["from_event_id"])
    problems = []
    if hashlib.sha256(plan_file.read_bytes()).hexdigest() != _p(start).get("kill_plan_sha256"):
        problems.append("kill_plan.json does not match the kill_plan_sha256 sealed in proof_started")
    try:
        kills = [datetime.fromisoformat(k["at"]).astimezone(UTC) for k in json.loads(plan_file.read_text())["kills"]]
    except (ValueError, KeyError, TypeError):
        kills = []
        problems.append("kill_plan.json needs {\"kills\": [{\"at\": ISO 8601}, ...], \"nonce\": ...}")
    t0, t1 = _ts(start), datetime.fromisoformat(w30["until_at"]).astimezone(UTC)
    kills = [k for k in kills if t0 <= k <= t1]
    if len(kills) < 2:
        problems.append(f"{len(kills)} planned kills inside the window; 2 are required")
    stops = unclean_stop_rows(rows30, w30["from_event_id"], w30["until_event_id"])
    planned = [r for r in rows30 if r["kind"] == "proof_planned"]
    for k in kills:
        if not any(k <= _ts(r) <= k + timedelta(minutes=30) for r in stops):
            problems.append(f"no unannounced stop within 30 minutes after the planned kill at {k.isoformat()}")
        if any(k - timedelta(hours=1) <= _ts(r) <= k + timedelta(minutes=30) for r in planned):
            problems.append(f"a proof_planned event sits next to the kill at {k.isoformat()}: it was announced")
    judge("owner", "unannounced-kills", problems, f"{len(kills)} kills from the owner's sealed plan, each followed "
                                                  "by an unannounced stop and a recovery")


# ==================================================================================================================

def main() -> int:
    print("F26: Level 3, thirty days")
    print(f"python {sys.version.split()[0]}, sqlite {sqlite3.sqlite_version}")
    env = Env()
    try:
        cases, why = load_heldout()
        check_heldout_derive(env, cases, why)
        fresh = check_random_derive(env)
        check_tamper(env, fresh)
        check_lifecycle(env)
        check_publish(env)
    finally:
        shutil.rmtree(env.tmp, ignore_errors=True)
    check_after_entries()
    started = check_started()
    base, _ = f17_baseline()
    d7 = check_publication(7, started, base)
    d30 = check_publication(30, started, base)
    check_final(d7, d30)
    check_owner(d7, d30)

    print()
    ok = True
    for label in ("now", "later", "owner"):
        rows = [r for r in RESULTS if r[0] == label]
        print(f"{label}: {len(rows)} sub-checks, {sum(r[2] == 'PASS' for r in rows)} pass, "
              f"{sum(r[2] == 'FAIL' for r in rows)} fail, {sum(r[2] == 'NOT RUN' for r in rows)} not run")
        ok = ok and all(r[2] == "PASS" for r in rows)
    print("F26:", "PASS" if ok else "FAIL (NOT RUN is not a pass)")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
