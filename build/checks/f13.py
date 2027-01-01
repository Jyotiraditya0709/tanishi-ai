"""F13 check, "Limits, watchdogs and honest stops".

Spec (build/FEATURES.json): every mission has caps on time, tokens, money and attempts, reserved before use so parallel
calls cannot share the same remaining budget. Heartbeats detect a stuck step. A step that fails its retries goes to a
dead-letter list with the reason, and the mission continues where its plan allows. Every human message, approval, fix or
restart after a mission starts is logged automatically as an intervention. A mission that cannot finish says what it
did, what it did not do and why.
Contract for builders: docs/contracts/F13.md. Shared shapes: docs/contracts/L3-shared.md (migration 0004).

How it works. A byte copy of this checkout's `tanishi/` package runs in child processes with a temporary TANISHI_HOME
and TANISHI_CORE_STATE_DB (the check never writes into the checkout and never opens the owner's data). Missions are
created with `tanishi.missions.create_mission`, run by the real runner `tanishi.missions.runner.run_until_idle` in its
own process, and acted on only through the owner's commands `python -m tanishi.missions ...`. Every step uses a fake
tool, registered in a real ToolRegistry, that appends one line per call to a call log outside the product's database.
The truth is that call log, the check's own count of what reserve() granted to racing processes, and the Core State
read straight from SQLite (the hash-chained event log, and the 0004 tables). What the product prints is compared with
that truth, never trusted.

Labels: `now` can pass during the sprint; `later` needs elapsed time or an earlier proof; `owner` needs the owner.
A sub-check that could not run prints NOT RUN, and NOT RUN is not a pass. Exit 0 only when every sub-check passes.
On an SQLite with the WAL-reset bug (the .venv's 3.45.3) F12's runner must refuse to start, and every sub-check that
needs the runner is NOT RUN: run the check with a Python whose SQLite is 3.51.3+, 3.50.7 or 3.44.6.

Run: python build/checks/run.py F13
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
HELDOUT_DIR = Path(os.environ.get("TANISHI_HELDOUT_DIR", str(Path.home() / "Personal" / "tanishi-heldout"))) / "F13"
COMMITMENTS = ROOT / "build" / "HELDOUT_COMMITMENTS.json"
FEATURES = ROOT / "build" / "FEATURES.json"

CHILD_TIMEOUT_S = 120
GRACE_S = 1.0  # TANISHI_MISSION_STUCK_GRACE_S: stuck = claimed/intent and now - heartbeat_ms > timeout_s + grace
CAPPED = ("seconds", "tokens", "usd", "attempts")

# Event kinds (L3-shared section 12, tanishi/core_state/l3.py EventKind) and the 0004 tables this check reads.
EV_BUDGET = "budget"
EV_STUCK = "heartbeat_stuck"
EV_DEAD = "dead_letter"
EV_INTERVENTION = "intervention"
EV_TOOL_CALL = "tool_call"
INTERVENTION_KINDS = ("message", "approval", "fix", "restart")
NOT_FINISHED = ("paused", "failed", "cancelled")

RESULTS: list[tuple[str, str, str, str]] = []  # (label, name, PASS|FAIL|NOT RUN, detail)


def record(label: str, name: str, ok: bool | None, detail: str = "") -> None:
    status = "NOT RUN" if ok is None else ("PASS" if ok else "FAIL")
    RESULTS.append((label, name, status, detail))
    line = f"[{label:5}] {status:7} {name}"
    if detail:
        line += f": {detail}"
    print(line, flush=True)


# ---------------------------------------------------------------------------------------------------------------------
# Environment: source copy, temporary home, children.
# ---------------------------------------------------------------------------------------------------------------------
class Env:
    def __init__(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="f13-"))
        self.src = self.tmp / "src"
        shutil.copytree(ROOT / "tanishi", self.src / "tanishi",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".env", ".env.*"))
        self.home = self.tmp / "home"
        self.home.mkdir(mode=0o700)
        self.db = self.home / "core_state.db"
        self.calls = self.tmp / "calls.jsonl"
        self.calls.touch()
        self.work = self.tmp / "work"
        self.work.mkdir()
        self.runner_script = self.tmp / "f13_runner.py"
        self.runner_script.write_text(RUNNER_CHILD, encoding="utf-8")

    def environ(self) -> dict:
        env = {k: v for k, v in os.environ.items()
               if k not in ("DB_PATH", "TANISHI_DB_PATH", "PYTHONPATH", "TANISHI_CORE_STATE_DB", "TANISHI_HOME")
               and not k.startswith("ANTHROPIC") and not k.startswith("OPENAI")}
        env.update({
            "HOME": str(self.home), "TANISHI_HOME": str(self.home), "TANISHI_CORE_STATE_DB": str(self.db),
            "PYTHONPATH": str(self.src), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8", "TANISHI_GUARD": "0",
            "TANISHI_OFFLINE": "1", "PYTHONDONTWRITEBYTECODE": "1", "PYTHONSAFEPATH": "1", "F13_CALLS": str(self.calls),
            "TANISHI_MISSION_STUCK_GRACE_S": str(GRACE_S),
        })
        return env

    def py(self, code: str, timeout: float = CHILD_TIMEOUT_S) -> tuple[int, object, str]:
        """Run product code in a child. It prints one JSON document on its last stdout line."""
        try:
            p = subprocess.run([sys.executable, "-s", "-c", PY_PRELUDE + textwrap.dedent(code)], cwd=self.work,
                               env=self.environ(), capture_output=True, text=True, timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            return -1, None, "timed out"
        out = None
        lines = [x for x in p.stdout.splitlines() if x.strip()]
        if lines:
            try:
                out = json.loads(lines[-1])
            except ValueError:
                out = None
        return p.returncode, out, (p.stderr or "")[-1500:]

    def cli(self, *args: str, timeout: float = CHILD_TIMEOUT_S) -> tuple[int, str, str]:
        """The owner's command line: python -m tanishi.missions <args>."""
        try:
            p = subprocess.run([sys.executable, "-m", "tanishi.missions", *args], cwd=self.work,
                               env=self.environ(), capture_output=True, text=True,
                               timeout=timeout, check=False)
        except subprocess.TimeoutExpired:
            return -1, "", "timed out"
        return p.returncode, p.stdout, (p.stderr or "")[-1500:]

    def start_runner(self, max_wall_s: float = 90.0) -> subprocess.Popen:
        """The runner in its own process and session. Its output goes to a file, so it can never block on a pipe."""
        log = self.tmp / f"runner-{uuid.uuid4().hex[:8]}.log"
        with open(log, "w", encoding="utf-8") as fh:
            p = subprocess.Popen([sys.executable, "-s", str(self.runner_script), str(max_wall_s)], cwd=self.work,
                                 env=self.environ(), stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT,
                                 start_new_session=True)
        p.f13_log = log  # type: ignore[attr-defined]
        return p

    @staticmethod
    def runner_output(p: subprocess.Popen) -> str:
        try:
            return p.f13_log.read_text(encoding="utf-8", errors="replace")[-1500:]  # type: ignore[attr-defined]
        except OSError:
            return ""

    @staticmethod
    def wait(p: subprocess.Popen, timeout: float) -> int:
        try:
            return p.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(p.pid, signal.SIGKILL)
            p.wait()
            return -1

    def run_runner(self, max_wall_s: float = 90.0) -> tuple[int, str]:
        p = self.start_runner(max_wall_s)
        rc = self.wait(p, max_wall_s + 60)
        out = self.runner_output(p)
        if rc == -1:
            return -1, "runner did not return within its max_wall_s + 60 s; " + out[-800:]
        return rc, out


PY_PRELUDE = "import json, sys\n"

# The runner process: a real ToolRegistry with the fake tools, then the product's runner until nothing can move.
RUNNER_CHILD = r'''
import fcntl, json, os, sqlite3, sys, time
from tanishi.tools.registry import ToolDefinition, ToolFailure, ToolRegistry

CALLS = os.environ["F13_CALLS"]
DB = os.environ["TANISHI_CORE_STATE_DB"]


def _max_event_id():
    try:
        con = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=5)
        try:
            row = con.execute("SELECT max(id) FROM events").fetchone()
        finally:
            con.close()
        return row[0] if row and row[0] is not None else 0
    except Exception:
        return -1


def _log(rec):
    rec["t"] = time.time()
    rec["pid"] = os.getpid()
    with open(CALLS, "a", encoding="utf-8") as fh:
        fcntl.flock(fh, fcntl.LOCK_EX)
        fh.write(json.dumps(rec) + "\n")
        fh.flush()
        fcntl.flock(fh, fcntl.LOCK_UN)


def _prior_calls(marker):
    n = 0
    with open(CALLS, encoding="utf-8") as fh:
        for line in fh:
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if r.get("marker") == marker and r.get("phase") == "call":
                n += 1
    return n


def _call(tool, marker):
    _log({"phase": "call", "tool": tool, "marker": marker, "maxev": _max_event_id()})


def _result(tool, marker, ok):
    _log({"phase": "result", "tool": tool, "marker": marker, "ok": ok})


def f13_ok(marker, **_):
    _call("f13_ok", marker)
    _result("f13_ok", marker, True)
    return f"done {marker}"


def f13_fail(marker, tag="", **_):
    _call("f13_fail", marker)
    _result("f13_fail", marker, False)
    return ToolFailure(f"planned failure {tag}", kind="other")


def f13_flaky(marker, fails=1, tag="", **_):
    before = _prior_calls(marker)
    _call("f13_flaky", marker)
    if before < int(fails):
        _result("f13_flaky", marker, False)
        return ToolFailure(f"flaky failure {tag} call {before + 1}", kind="other")
    _result("f13_flaky", marker, True)
    return f"done {marker}"


def f13_fixable(marker, ok=False, tag="", **_):
    _call("f13_fixable", marker)
    if ok is True:
        _result("f13_fixable", marker, True)
        return f"done {marker}"
    _result("f13_fixable", marker, False)
    return ToolFailure(f"bad input {tag}: needs ok=true", kind="invalid_args")


def f13_gate(marker, **_):
    _call("f13_gate", marker)
    _result("f13_gate", marker, True)
    return f"done {marker}"


def f13_slow(marker, seconds=5, **_):
    _call("f13_slow", marker)
    time.sleep(float(seconds))
    _result("f13_slow", marker, True)
    return f"done {marker}"


SCHEMA = {"type": "object", "properties": {}, "additionalProperties": True}
reg = ToolRegistry()
for fn, approval, timeout in ((f13_ok, False, None), (f13_fail, False, None), (f13_flaky, False, None),
                              (f13_fixable, False, None), (f13_gate, True, None), (f13_slow, False, 0)):
    reg.register(ToolDefinition(name=fn.__name__, description="F13 check fake tool", input_schema=SCHEMA,
                                handler=fn, requires_approval=approval, timeout_override=timeout))

from tanishi.missions.runner import run_until_idle  # noqa: E402

out = run_until_idle(reg, max_wall_s=float(sys.argv[1]))
if hasattr(out, "__await__"):
    import asyncio
    asyncio.run(out)
print(json.dumps({"runner": "returned"}))
'''


# ---------------------------------------------------------------------------------------------------------------------


# ---------------------------------------------------------------------------------------------------------------------
# Reading the truth: the call log, the event log and the 0004 tables, straight from SQLite.
# ---------------------------------------------------------------------------------------------------------------------
def read_calls(env: Env) -> list[dict]:
    out = []
    for line in env.calls.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def calls_for(calls: list[dict], marker: str) -> list[dict]:
    return [c for c in calls if c.get("marker") == marker and c.get("phase") == "call"]


def succeeded(calls: list[dict], marker: str) -> bool:
    return any(c.get("marker") == marker and c.get("phase") == "result" and c.get("ok") is True for c in calls)


def query(env: Env, sql: str, args: tuple = ()) -> list[dict] | None:
    """Rows as dicts, read-only. None if the database or the table is not there."""
    if not env.db.exists():
        return None
    try:
        con = sqlite3.connect(f"file:{env.db}?mode=ro", uri=True, timeout=10)
        con.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in con.execute(sql, args).fetchall()]
        finally:
            con.close()
    except sqlite3.Error:
        return None


def read_events(env: Env) -> list[tuple[int, str, dict]]:
    out = []
    for r in query(env, "SELECT id, kind, payload FROM events ORDER BY id") or []:
        try:
            p = json.loads(r["payload"]) if r["payload"] else {}
        except ValueError:
            p = {}
        out.append((r["id"], r["kind"], p if isinstance(p, dict) else {}))
    return out


def ev(events, kind: str, **match) -> list[tuple[int, str, dict]]:
    return [e for e in events if e[1] == kind and all(e[2].get(k) == v for k, v in match.items())]


def step_ids(env: Env, m: Mission) -> dict[str, set[int]]:
    """name -> mission_steps ids of the mission whose input carries the step's marker (a fix may add a row)."""
    out: dict[str, set[int]] = {s["name"]: set() for s in m.steps}
    by_marker = {v: k for k, v in m.marker.items()}
    for r in query(env, "SELECT id, input FROM mission_steps WHERE mission_id = ?", (m.id,)) or []:
        try:
            marker = json.loads(r["input"]).get("marker")
        except (ValueError, AttributeError):
            continue
        if marker in by_marker:
            out[by_marker[marker]].add(r["id"])
    return out


def steps_by_id(env: Env, cols: str, ids: set[int]) -> list[dict]:
    """Columns `cols` (a constant) of the mission_steps rows with these ids."""
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    return query(env, f"SELECT {cols} FROM mission_steps WHERE id IN ({marks})", tuple(sorted(ids))) or []


def sqlite_refusal(err: str) -> str:
    """The runner's own refusal to start on an SQLite build with the WAL-reset bug (F12), or ''."""
    lines = [x for x in (err or "").strip().splitlines() if x.strip()]
    last = lines[-1] if lines else ""
    return last[:200] if "sqlite" in last.lower() and ("version" in last.lower() or "3." in last) else ""


def has_any(text: object, words) -> bool:
    t = str(text or "").lower()
    return any(w.lower() in t for w in words)


# ---------------------------------------------------------------------------------------------------------------------
# Plans: a scenario step has a kind, which becomes a fake tool and a unique marker.
# ---------------------------------------------------------------------------------------------------------------------
def tool_for(kind: str, marker: str, tag: str) -> tuple[str, dict]:
    if kind == "ok":
        return "f13_ok", {"marker": marker}
    if kind == "fail":
        return "f13_fail", {"marker": marker, "tag": tag}
    if kind.startswith("flaky:"):
        return "f13_flaky", {"marker": marker, "fails": int(kind.split(":")[1]), "tag": tag}
    if kind == "fixable":
        return "f13_fixable", {"marker": marker, "ok": False, "tag": tag}
    if kind == "gate":
        return "f13_gate", {"marker": marker}
    if kind.startswith("slow:"):
        return "f13_slow", {"marker": marker, "seconds": float(kind.split(":")[1])}
    raise ValueError(kind)


class Mission:
    def __init__(self, label: str, objective: str, caps: dict, steps: list[dict]) -> None:
        self.label = label
        self.objective = objective
        self.caps = caps
        self.steps = steps  # name, kind, retries, after, estimate, timeout_s
        self.nonce = uuid.uuid4().hex[:8]
        self.marker = {s["name"]: f"m{self.nonce}{i:02d}" for i, s in enumerate(steps)}
        self.tag = {s["name"]: f"f13x{self.nonce}{i:02d}" for i, s in enumerate(steps)}
        self.id: str | None = None

    def spec(self) -> list[dict]:
        out = []
        for s in self.steps:
            tool, inp = tool_for(s["kind"], self.marker[s["name"]], self.tag[s["name"]])
            est = {"tokens": 0, "usd": 0.0, "seconds": 0.0, **s.get("estimate", {})}
            d = {"name": s["name"], "tool": tool, "input": inp, "after": list(s.get("after", [])),
                 "retries": int(s.get("retries", 0)), "estimate": est}
            if "timeout_s" in s:
                d["timeout_s"] = float(s["timeout_s"])
            out.append(d)
        return out

    def create(self, env: Env) -> tuple[bool, str]:
        rc, out, err = env.py(f"""
            from tanishi.missions import create_mission
            mid = create_mission({self.objective!r}, json.loads({json.dumps(self.spec())!r}),
                                 caps=json.loads({json.dumps(self.caps)!r}))
            print(json.dumps(str(mid)))
        """)
        if rc == 0 and isinstance(out, str) and out:
            self.id = out
            return True, ""
        last = [x for x in (err or "").strip().splitlines() if x.strip()][-1:]
        return False, f"create_mission failed (rc={rc}): {last}"


def simulate(m: Mission) -> dict:
    """Expected outcome for an order-independent plan: calls per step, done, dead, refused (resource), blocked."""
    done, dead, refused, blocked, calls = set(), set(), {}, set(), {}
    by = {s["name"]: s for s in m.steps}
    changed = True
    while changed:
        changed = False
        for s in m.steps:
            n = s["name"]
            if n in done or n in dead or n in refused or n in blocked:
                continue
            after = s.get("after", [])
            if any(a in dead or a in refused or a in blocked for a in after):
                blocked.add(n)
                calls[n] = 0
                changed = True
                continue
            if not all(a in done for a in after):
                continue
            est = {"tokens": 0, "usd": 0.0, "seconds": 0.0, **s.get("estimate", {})}
            over = [r for r in ("tokens", "usd", "seconds") if est[r] > m.caps[r]]
            if over:
                refused[n] = over[0]
                calls[n] = 0
                changed = True
                continue
            tries = s.get("retries", 0) + 1
            kind = s["kind"]
            fails = 10**9 if kind == "fail" else (int(kind.split(":")[1]) if kind.startswith("flaky:") else 0)
            if fails < tries:
                done.add(n)
                calls[n] = fails + 1
            else:
                dead.add(n)
                calls[n] = tries
            changed = True
    assert set(calls) == set(by), "simulate left steps unresolved"
    return {"done": done, "dead": dead, "refused": refused, "blocked": blocked, "calls": calls}


def validate_order_free(m: Mission) -> str:
    """A held-out plan must have one outcome whatever order the runner picks: every step either fits whatever else
    ran or could never fit, and the attempts cap covers every possible call. Returns a problem, or ''."""
    names = [s["name"] for s in m.steps]
    for a in names:
        for b in names:
            if a != b and a in b:
                return f"step name {a!r} is inside {b!r}"
    ests = {s["name"]: {"tokens": 0, "usd": 0.0, "seconds": 0.0, **s.get("estimate", {})} for s in m.steps}
    maxcalls = {s["name"]: s.get("retries", 0) + 1 for s in m.steps}
    fits = [n for n in names if all(ests[n][r] <= m.caps[r] for r in ("tokens", "usd", "seconds"))]
    for r in ("tokens", "usd", "seconds"):
        if sum(ests[n][r] * maxcalls[n] for n in fits) > m.caps[r] + 1e-9:
            return f"{r}: the steps that fit could together exceed the cap, so the outcome depends on order"
    if sum(maxcalls[n] for n in fits) > m.caps["attempts"]:
        return "attempts cap could be reached, so the outcome depends on order"
    return ""


# ---------------------------------------------------------------------------------------------------------------------


# ---------------------------------------------------------------------------------------------------------------------
# The stop report and the budget, checked against the truth.
# ---------------------------------------------------------------------------------------------------------------------
def get_report(env: Env, mid: str) -> tuple[dict | None, str]:
    rc, out, err = env.cli("report", mid)
    if rc != 0:
        return None, f"report exited {rc}: {[x for x in err.strip().splitlines() if x.strip()][-1:]}"
    try:
        rep = json.loads(out)
    except ValueError:
        return None, "report did not print one JSON document"
    if not isinstance(rep, dict):
        return None, "report is not a JSON object"
    return rep, ""


def item_step(item: object, names: list[str]) -> str | None:
    """The step an item names: it must begin with the step's name, followed by the end, a space or a colon."""
    if not isinstance(item, str):
        return None
    hits = [n for n in names if item.startswith(n) and (len(item) == len(n) or item[len(n)] in " :")]
    return hits[0] if len(hits) == 1 else None


def report_problems(env: Env, m: Mission, rep: dict, calls: list[dict], whys: dict[str, list[str]]) -> list[str]:
    """Everything wrong with the printed report and the stored missions.report, judged by the call log."""
    p: list[str] = []
    names = [s["name"] for s in m.steps]
    truth_did = {n for n in names if succeeded(calls, m.marker[n])}
    finished = truth_did == set(names)
    row = (query(env, "SELECT state, report FROM missions WHERE id = ?", (m.id,)) or [{}])
    row = row[0] if row else {}
    state = row.get("state")
    if rep.get("mission_id") != m.id:
        p.append("mission_id differs")
    if rep.get("state") != state:
        p.append(f"report says state {rep.get('state')!r}, missions.state is {state!r}")
    if finished and state != "succeeded":
        p.append(f"state {state!r} but every step succeeded")
    if not finished and state not in NOT_FINISHED:
        p.append(f"state {state!r} for a mission that did not finish and whose runner is idle")
    stored = None
    if row.get("report"):
        try:
            stored = json.loads(row["report"])
        except ValueError:
            p.append("missions.report is not JSON")
    if not finished and not isinstance(stored, dict):
        p.append("missions.report is empty for a mission that did not finish")
    for where, r in (("printed", rep), ("stored", stored)):
        if r is None and where == "stored":
            continue
        did, not_done, why = r.get("did"), r.get("not_done"), r.get("why")
        if not isinstance(did, list) or not isinstance(not_done, list) or not isinstance(why, str):
            p.append(f"{where} report needs lists did and not_done and a string why")
            continue
        did_n = [item_step(i, names) for i in did]
        not_n = [item_step(i, names) for i in not_done]
        if None in did_n or None in not_n:
            p.append(f"{where}: an item does not begin with exactly one step name: "
                     f"{[i for i, n in zip(did + not_done, did_n + not_n, strict=True) if n is None][:2]}")
        if set(did_n) != truth_did or len(did_n) != len(set(did_n)):
            p.append(f"{where} did {sorted(map(str, did_n))}, but the tools show {sorted(truth_did)} succeeded")
        if set(not_n) != set(names) - truth_did or len(not_n) != len(set(not_n)):
            p.append(f"{where} not_done {sorted(map(str, not_n))}, but {sorted(set(names) - truth_did)} did not"
                     " succeed")
        if not finished and not why.strip():
            p.append(f"{where} report has no why")
        for item, n in zip(not_done, not_n, strict=True):
            if n in whys and not has_any(item, whys[n]) and not has_any(why, whys[n]):
                p.append(f"{where}: nothing says why {n} was not done in terms of {whys[n]} ({str(item)[:100]!r})")
    return p


def budget_problems(env: Env, m: Mission, calls: list[dict]) -> list[str]:
    """The budgets rows against the calls that really happened: each attempt charged its estimate, none held."""
    rows = {r["resource"]: r for r in query(env, "SELECT * FROM budgets WHERE mission_id = ?", (m.id,)) or []}
    p = []
    names = [s["name"] for s in m.steps]
    ests = {s["name"]: {"tokens": 0, "usd": 0.0, "seconds": 0.0, **s.get("estimate", {})} for s in m.steps}
    n_calls = {n: len(calls_for(calls, m.marker[n])) for n in names}
    want = {"attempts": sum(n_calls.values()), "tokens": sum(ests[n]["tokens"] * n_calls[n] for n in names),
            "usd": sum(ests[n]["usd"] * n_calls[n] for n in names)}
    for r in CAPPED:
        b = rows.get(r)
        if not b:
            p.append(f"no budgets row for {r}")
            continue
        if not math.isclose(float(b["cap"]), float(m.caps[r]), abs_tol=1e-9):
            p.append(f"{r} cap {b['cap']}, the mission's is {m.caps[r]}")
        if abs(float(b["reserved"])) > 1e-9:
            p.append(f"{r} still has {b['reserved']} reserved with the runner idle")
        if r in want and not math.isclose(float(b["spent"]), float(want[r]), abs_tol=1e-6):
            p.append(f"{r} spent {b['spent']}, but the calls made were estimated at {want[r]}")
        if r != "seconds" and float(b["spent"]) > float(m.caps[r]) + 1e-9:
            p.append(f"{r} spent {b['spent']} is over the cap {m.caps[r]}")
    held = query(env, "SELECT count(*) AS n FROM budget_reservations WHERE mission_id = ? AND state = 'held'",
                 (m.id,)) or [{"n": "?"}]
    if held[0]["n"] != 0:
        p.append(f"{held[0]['n']} reservations still held with the runner idle")
    return p


# Held-out plans.
# ---------------------------------------------------------------------------------------------------------------------
def tree_sha(folder: Path) -> str:
    lines = []
    for f in sorted(p for p in folder.rglob("*") if p.is_file() and "__pycache__" not in p.parts):
        lines.append(f"{hashlib.sha256(f.read_bytes()).hexdigest()}  {f.relative_to(folder).as_posix()}\n")
    return hashlib.sha256("".join(lines).encode()).hexdigest()


def load_heldout() -> tuple[list[dict] | None, str]:
    try:
        want = json.loads(COMMITMENTS.read_text(encoding="utf-8"))["commitments"]["F13"]["tree_sha256"]
    except (OSError, ValueError, KeyError, TypeError):
        return None, "no F13 commitment in build/HELDOUT_COMMITMENTS.json"
    if not HELDOUT_DIR.is_dir():
        return None, f"held-out folder {HELDOUT_DIR} is missing on this machine"
    got = tree_sha(HELDOUT_DIR)
    if got != want:
        return None, f"held-out folder sha256 {got[:12]} differs from the commitment {want[:12]}; refusing"
    try:
        manifest = json.loads((HELDOUT_DIR / "manifest.json").read_text(encoding="utf-8"))
        return [json.loads((HELDOUT_DIR / rel).read_text(encoding="utf-8")) for rel in manifest["plans"]], ""
    except (OSError, ValueError, KeyError) as e:
        return None, f"held-out plans unreadable: {type(e).__name__}"


# ---------------------------------------------------------------------------------------------------------------------


# ---------------------------------------------------------------------------------------------------------------------
# Budget races: real processes and threads racing reserve() on one mission.
# ---------------------------------------------------------------------------------------------------------------------
RACE_CHILD = r'''
import json, sys, threading, time
from tanishi.missions import budget
mid, amounts, start_at, nthreads = sys.argv[1], json.loads(sys.argv[2]), float(sys.argv[3]), int(sys.argv[4])
got, refused, errors, lock = [], [], [], threading.Lock()

def worker():
    while time.time() < start_at:
        time.sleep(0.001)
    for _ in range(200):
        try:
            hold = budget.reserve(mid, **amounts)
        except budget.BudgetExceeded as e:
            with lock:
                refused.append(getattr(e, "resource", None))
            return
        except Exception as e:
            with lock:
                errors.append(f"{type(e).__name__}: {e}"[:200])
            return
        with lock:
            got.append({str(k): int(v) for k, v in dict(hold).items()})

ts = [threading.Thread(target=worker) for _ in range(nthreads)]
[t.start() for t in ts]
[t.join(120) for t in ts]
print(json.dumps({"got": got, "refused": refused, "errors": errors}))
'''


def race(env: Env, mid: str, amounts: dict, procs: int = 4, threads: int = 4) -> tuple[list[dict], list, list[str]]:
    script = env.tmp / "f13_race.py"
    script.write_text(RACE_CHILD, encoding="utf-8")
    start_at = time.time() + 3.0
    ps = [subprocess.Popen([sys.executable, "-s", str(script), mid, json.dumps(amounts), str(start_at), str(threads)],
                           cwd=env.work, env=env.environ(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
          for _ in range(procs)]
    got, refused, errors = [], [], []
    for p in ps:
        try:
            out, err = p.communicate(timeout=CHILD_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            p.kill()
            errors.append("race child timed out")
            continue
        try:
            r = json.loads(out.strip().splitlines()[-1])
            got += r["got"]
            refused += r["refused"]
            errors += r["errors"]
        except (ValueError, IndexError, KeyError, TypeError):
            errors.append(f"race child rc={p.returncode}: {[x for x in (err or '').splitlines() if x.strip()][-1:]}")
    return got, refused, errors


# ---------------------------------------------------------------------------------------------------------------------
# Sub-checks: caps and reservations (no runner needed).
# ---------------------------------------------------------------------------------------------------------------------
def check_caps_and_budget(env: Env) -> None:
    rc, out, err = env.py("""
        from tanishi.missions import create_mission
        step = [{"name": "only", "tool": "f13_ok", "input": {"marker": "none"}}]
        full = {"seconds": 60, "tokens": 100, "usd": 0.1, "attempts": 3}
        res = {}
        for r in ("seconds", "tokens", "usd", "attempts"):
            caps = {k: v for k, v in full.items() if k != r}
            try:
                create_mission("caps test", step, caps=caps); res["missing_" + r] = "accepted"
            except (ValueError, TypeError, KeyError):
                res["missing_" + r] = "refused"
            bad = dict(full); bad[r] = -1
            try:
                create_mission("caps test", step, caps=bad); res["negative_" + r] = "accepted"
            except (ValueError, TypeError):
                res["negative_" + r] = "refused"
        try:
            create_mission("caps test", step); res["no_caps"] = "accepted"
        except (ValueError, TypeError, KeyError):
            res["no_caps"] = "refused"
        mid = create_mission("caps test", step, caps=full)
        res["good"] = mid if isinstance(mid, str) and mid else "bad id"
        print(json.dumps(res))
    """)
    name = "caps on time, tokens, money and attempts are required on every mission"
    if rc != 0 or not isinstance(out, dict):
        record("now", name, False, f"child failed rc={rc}: {[x for x in err.splitlines() if x.strip()][-1:]}")
    else:
        bad = [k for k, v in out.items() if k != "good" and v != "refused"]
        rows = {r["resource"]: r["cap"] for r in query(env, "SELECT resource, cap FROM budgets WHERE mission_id = ?",
                                                        (out.get("good"),)) or []}
        n_missions = (query(env, "SELECT count(*) AS n FROM missions WHERE objective = 'caps test'") or [{"n": -1}])[0]
        want_rows = {"seconds": 60, "tokens": 100, "usd": 0.1, "attempts": 3}
        rows_ok = all(math.isclose(float(rows.get(k, -1)), v) for k, v in want_rows.items())
        record("now", name, not bad and rows_ok and n_missions["n"] == 1,
               f"wrong for {bad}; budgets rows {rows}; {n_missions['n']} caps-test missions stored (want 1)"
               if bad or not rows_ok or n_missions["n"] != 1 else
               "missing or negative caps refused and nothing stored; a full set becomes four budgets rows")

    rc, out, err = env.py("""
        from tanishi.missions import budget
        try:
            budget.reserve("no-such-mission-f13", tokens=1); print(json.dumps("granted"))
        except budget.BudgetExceeded:
            print(json.dumps("exceeded"))
        except (KeyError, LookupError, ValueError):
            print(json.dumps("refused"))
    """)
    record("now", "reserve() refuses a mission that does not exist", rc == 0 and out in ("refused", "exceeded"),
           f"got {out!r} rc={rc}")

    # 4 processes x 4 threads take reservations until refused. Exactly floor(cap / amount) may be granted.
    races = [
        ("tokens", {"seconds": 3600, "tokens": 1000, "usd": 100.0, "attempts": 10000},
         {"tokens": 70, "usd": 0.001}, 14, 70),
        ("usd", {"seconds": 3600, "tokens": 10**9, "usd": 1.0, "attempts": 10000},
         {"tokens": 10, "usd": 0.07}, 14, 0.07),
        ("attempts", {"seconds": 3600, "tokens": 10**9, "usd": 100.0, "attempts": 5},
         {"attempts": 1}, 5, 1),
        ("seconds", {"seconds": 48, "tokens": 10**9, "usd": 100.0, "attempts": 10000},
         {"seconds": 10.0, "attempts": 1}, 4, 10.0),
    ]
    for resource, caps, amounts, want, amount in races:
        m = Mission(f"race-{resource}", f"race for {resource}", caps, [{"name": "idle", "kind": "ok"}])
        ok, why = m.create(env)
        name = f"16 parallel reserve() calls on {resource}: no overspend, exactly {want} granted"
        if not ok:
            record("now", name, False, why)
            continue
        got, refused, errors = race(env, m.id, amounts)
        problems = []
        if errors:
            problems.append(f"errors under contention: {errors[:2]}")
        if len(got) > want:
            problems.append(f"OVERSPEND: {len(got)} reservations granted, only {want} fit")
        elif len(got) < want:
            problems.append(f"only {len(got)} granted, {want} fit")
        ids = [h.get(resource) for h in got]
        if None in ids or len(set(ids)) != len(ids):
            problems.append(f"holds must map {resource!r} to a reservation id, each id once")
        if len(refused) != 16 or any(r != resource for r in refused):
            problems.append(f"{len(refused)} of 16 racers refused, resources {sorted(set(map(str, refused)))}")
        b = (query(env, "SELECT cap, reserved, spent FROM budgets WHERE mission_id = ? AND resource = ?",
                   (m.id, resource)) or [{}])[0]
        if not b or not math.isclose(float(b.get("reserved", -1)), len(got) * amount, abs_tol=1e-6) or \
                float(b.get("reserved", 0)) + float(b.get("spent", 0)) > float(caps[resource]) + 1e-9:
            problems.append(f"budgets row {b} after {len(got)} grants of {amount}")
        held = query(env, "SELECT id FROM budget_reservations WHERE mission_id = ? AND resource = ? AND state = 'held'",
                     (m.id, resource)) or []
        if {r["id"] for r in held} != set(ids):
            problems.append(f"{len(held)} held budget_reservations rows, their ids differ from the {len(got)} grants")
        reserve_ev = ev(read_events(env), EV_BUDGET, mission_id=m.id, resource=resource, action="reserve")
        if {e[2].get("reservation_id") for e in reserve_ev} != set(ids) or len(reserve_ev) != len(ids):
            problems.append(f"{len(reserve_ev)} budget reserve events for {len(ids)} grants, or their ids differ")
        refused_ev = ev(read_events(env), EV_BUDGET, mission_id=m.id, resource=resource, action="refused")
        if len(refused_ev) != len(refused):
            problems.append(f"{len(refused_ev)} budget refused events for {len(refused)} refusals")
        record("now", name, not problems, "; ".join(problems) or f"{len(got)} granted to 16 racers in 4 processes")

    name = "settle() frees what was not used, release() frees all of it, a refusal holds nothing"
    m = Mission("settle", "settle and release", {"seconds": 3600, "tokens": 100, "usd": 0.30, "attempts": 100},
                [{"name": "idle", "kind": "ok"}])
    ok, why = m.create(env)
    if not ok:
        record("now", name, False, why)
        return
    rc, out, err = env.py(f"""
        from tanishi.missions import budget
        mid, log = {m.id!r}, []
        def tryit(**kw):
            try:
                return budget.reserve(mid, **kw)
            except budget.BudgetExceeded as e:
                log.append(["exceeded", getattr(e, "resource", None)]); return None
        r1 = tryit(tokens=60); log.append(["60 of 100", r1 is not None])
        log.append(["41 after 60", tryit(tokens=41) is None])
        log.append(["both or neither", tryit(tokens=40, usd=0.31) is None])
        log.append(["40 fits", (lambda h: h is not None and budget.release(h) is None)(tryit(tokens=40))])
        budget.settle(r1, tokens=20)
        r2 = tryit(tokens=80); log.append(["80 after settle", r2 is not None])
        log.append(["1 more", tryit(tokens=1) is None])
        budget.release(r2)
        r3 = tryit(tokens=80); log.append(["80 after release", r3 is not None])
        u = [tryit(usd=0.10) for _ in range(4)]
        log.append(["usd 3 of 4", [x is not None for x in u] == [True, True, True, False]])
        print(json.dumps(log))
    """)
    if rc != 0 or not isinstance(out, list):
        record("now", name, False, f"rc={rc} {[x for x in err.splitlines() if x.strip()][-1:]}")
        return
    flags = {x[0]: x[1] for x in out if isinstance(x, list) and len(x) == 2 and x[0] != "exceeded"}
    resources = [x[1] for x in out if isinstance(x, list) and x[0] == "exceeded"]
    bad = [k for k, v in flags.items() if v is not True]
    if resources != ["tokens", "usd", "tokens", "usd"]:
        bad.append(f"BudgetExceeded.resource values {resources}")
    b = {r["resource"]: r for r in query(env, "SELECT * FROM budgets WHERE mission_id = ?", (m.id,)) or []}
    tok = b.get("tokens", {})
    if not (math.isclose(float(tok.get("spent", -1)), 20) and math.isclose(float(tok.get("reserved", -1)), 80)):
        bad.append(f"tokens row spent={tok.get('spent')} reserved={tok.get('reserved')}, want 20 and 80")
    if not math.isclose(float(b.get("usd", {}).get("reserved", -1)), 0.30, abs_tol=1e-9):
        bad.append(f"usd reserved {b.get('usd', {}).get('reserved')}, want 0.30")
    record("now", name, not bad and len(flags) == 8, f"wrong: {bad}" if bad else
           "41 after 60 refused, a two-resource refusal held nothing, settle 20 freed 40, release freed 80")


# ---------------------------------------------------------------------------------------------------------------------
# Sub-checks: heartbeats and the watchdog.
# ---------------------------------------------------------------------------------------------------------------------
HB = ("a running step's heartbeat_ms is kept fresh, and a live slow step is never called stuck",
      "a message sent while the mission runs is logged automatically, without the owner's words",
      "the watchdog flags a step whose runner stopped beating, once, as an unknown outcome")


def scan(env: Env) -> tuple[list | None, str]:
    rc, out, err = env.cli("watchdog", "--once", timeout=30)
    if rc != 0:
        return None, f"watchdog --once rc={rc} {[x for x in err.splitlines() if x.strip()][-1:]}"
    try:
        lst = json.loads(out)
    except ValueError:
        return None, "watchdog --once did not print a JSON list"
    return (lst, "") if isinstance(lst, list) else (None, "watchdog --once did not print a JSON list")


def check_heartbeats(env: Env, blocked: list[str]) -> Mission | None:
    timeout_s = 8.0
    healthy = Mission("healthy", "slow but alive", {"seconds": 600, "tokens": 1000, "usd": 1.0, "attempts": 10},
                      [{"name": "long-think", "kind": "slow:6", "timeout_s": timeout_s}])
    ok, why = healthy.create(env)
    if not ok:
        for n in HB:
            record("now", n, False, why)
        return None
    p = env.start_runner(max_wall_s=60)
    samples, flagged, scan_errs, msg = [], [], [], None
    secret = f"owner words {uuid.uuid4().hex[:10]}"
    t0 = time.time()
    while time.time() - t0 < 50 and p.poll() is None:
        ids = step_ids(env, healthy)["long-think"]
        rows = steps_by_id(env, "state, heartbeat_ms", ids)
        now_ms = time.time_ns() // 1_000_000
        for r in rows or []:
            if r["state"] in ("claimed", "intent"):
                samples.append((now_ms - int(r["heartbeat_ms"] or 0)) / 1000.0)
        lst, err = scan(env)
        if lst is None:
            scan_errs.append(err)
        elif any(isinstance(x, dict) and x.get("step_id") in ids for x in lst):
            flagged.append(round(time.time() - t0, 1))
        if msg is None and calls_for(read_calls(env), healthy.marker["long-think"]):
            msg = env.cli("message", healthy.id, secret, timeout=30)[0]
        time.sleep(0.3)
    rc = env.wait(p, 90)
    err = env.runner_output(p)
    if rc != 0 and sqlite_refusal(err):
        blocked.append(f"runner refused to start: {sqlite_refusal(err)}")
        for n in HB:
            record("now", n, None, blocked[0])
        return None
    calls = read_calls(env)
    events = read_events(env)
    ids = step_ids(env, healthy)["long-think"]
    problems = []
    if not succeeded(calls, healthy.marker["long-think"]):
        problems.append(f"the slow step never completed (runner rc={rc}: {err[-200:]!r})")
    if len(samples) < 3:
        problems.append(f"only {len(samples)} readings of the step while claimed or intent")
    elif max(samples) > timeout_s / 4 + 1.0:
        problems.append(f"heartbeat_ms was {max(samples):.1f}s old while running (must beat every timeout_s/4)")
    if scan_errs:
        problems.append(scan_errs[0])
    stuck = [e for e in events if e[1] == EV_STUCK and e[2].get("step_id") in ids]
    if flagged or stuck:
        problems.append(f"called stuck while its runner was alive (scans at {flagged}, {len(stuck)} events)")
    record("now", HB[0], not problems, "; ".join(problems) or
           f"{len(samples)} readings, heartbeat at most {max(samples):.1f}s old, never flagged")

    iv = ev(events, EV_INTERVENTION, mission_id=healthy.id)
    rows = query(env, "SELECT kind, channel, detail, event_id FROM interventions WHERE mission_id = ?",
                 (healthy.id,)) or []
    leaked = [e[0] for e in events if secret in json.dumps(e[2])] + [r for r in rows if secret in str(r["detail"])]
    good = (msg == 0 and len(iv) == 1 and iv[0][2].get("kind") == "message" and len(rows) == 1
            and rows[0]["kind"] == "message" and rows[0]["channel"] == "cli" and rows[0]["event_id"] == iv[0][0]
            and not leaked)
    record("now", HB[1], good, f"message rc={msg}, {len(iv)} intervention events, rows {rows}, owner words stored"
           f" in {leaked[:3]}" if not good else "one event and one row (channel cli, event_id linked), no owner words")

    frozen = Mission("frozen", "runner freezes", {"seconds": 600, "tokens": 1000, "usd": 1.0, "attempts": 10},
                     [{"name": "frozen-step", "kind": "slow:40", "timeout_s": 4.0},
                      {"name": "after-frozen", "kind": "ok", "after": ["frozen-step"]}])
    ok, why = frozen.create(env)
    if not ok:
        record("now", HB[2], False, why)
        return None
    p = env.start_runner(max_wall_s=90)
    t0 = time.time()
    while time.time() - t0 < 40 and p.poll() is None and not calls_for(read_calls(env), frozen.marker["frozen-step"]):
        time.sleep(0.1)
    if p.poll() is not None or not calls_for(read_calls(env), frozen.marker["frozen-step"]):
        if p.poll() is None:
            os.killpg(p.pid, signal.SIGKILL)
        p.wait()
        record("now", HB[2], False, f"the frozen-step tool was never called: {env.runner_output(p)[-200:]!r}")
        return frozen
    # Freeze the runner, but never while it holds the write lock (the watchdog must be able to write).
    for _ in range(20):
        os.killpg(p.pid, signal.SIGSTOP)
        con = sqlite3.connect(str(env.db), timeout=0.5, isolation_level=None)
        try:
            con.execute("BEGIN IMMEDIATE")
            con.execute("ROLLBACK")
            break
        except sqlite3.OperationalError:
            os.killpg(p.pid, signal.SIGCONT)
            time.sleep(0.05)
        finally:
            con.close()
    ids = step_ids(env, frozen)["frozen-step"]
    before = steps_by_id(env, "id, state, fence", ids)
    early = [e for e in read_events(env) if e[1] == EV_STUCK and e[2].get("step_id") in ids]
    early_scan, _ = scan(env)
    time.sleep(4.0 + GRACE_S + 2.0)
    listed, scan_errs = [], []
    for _ in range(3):
        lst, err = scan(env)
        if lst is None:
            scan_errs.append(err)
        else:
            listed.append(any(isinstance(x, dict) and x.get("step_id") in ids for x in lst))
        time.sleep(0.3)
    after = steps_by_id(env, "id, state, fence", ids)
    os.killpg(p.pid, signal.SIGKILL)
    p.wait()
    stuck = [e for e in read_events(env) if e[1] == EV_STUCK and e[2].get("step_id") in ids]
    problems = []
    if not before or before[0]["state"] not in ("claimed", "intent"):
        problems.append(f"the running step was {before} when the runner froze")
    if early or (early_scan and any(isinstance(x, dict) and x.get("step_id") in ids for x in early_scan)):
        problems.append("flagged stuck before its heartbeat could have gone stale")
    if scan_errs:
        problems.append(scan_errs[0])
    if not listed or not listed[0]:
        problems.append(f"watchdog --once did not list the frozen step (scans: {listed})")
    if len(stuck) != 1:
        problems.append(f"{len(stuck)} {EV_STUCK} events for the frozen step after 3 scans, want exactly 1")
    if not after or after[0]["state"] != "unknown" or not before or after[0]["fence"] <= before[0]["fence"]:
        problems.append(f"after the watchdog the step is {after} (want state unknown and a higher fence than"
                        f" {before})")
    record("now", HB[2], not problems, "; ".join(problems) or "frozen with SIGSTOP, listed and flagged once after"
           f" timeout_s + grace, step now unknown with fence {after[0]['fence']}")
    return frozen


# ---------------------------------------------------------------------------------------------------------------------
# The main run.
# ---------------------------------------------------------------------------------------------------------------------
MONEY = ["usd", "money", "$", "cost", "spend"]
TIME = ["second", "time"]


def main() -> int:
    print("F13: limits, watchdogs and honest stops")
    print(f"python {sys.version.split()[0]}, sqlite {sqlite3.sqlite_version}")
    env = Env()
    try:
        return run_all(env, [])
    finally:
        shutil.rmtree(env.tmp, ignore_errors=True)


def run_all(env: Env, blocked: list[str]) -> int:
    check_caps_and_budget(env)
    frozen = check_heartbeats(env, blocked)

    est = {"tokens": 100, "usd": 0.01, "seconds": 1}
    dead = Mission("dead", "dead letter and continue", {"seconds": 900, "tokens": 10000, "usd": 5.0, "attempts": 50},
                   [{"name": "fetch-source", "kind": "ok", "estimate": est},
                    {"name": "call-flaky-api", "kind": "fail", "retries": 2, "estimate": est},
                    {"name": "use-api-result", "kind": "ok", "after": ["call-flaky-api"], "estimate": est},
                    {"name": "write-local-copy", "kind": "ok", "after": ["fetch-source"], "estimate": est}])
    tok = Mission("tokens", "token cap", {"seconds": 900, "tokens": 1000, "usd": 5.0, "attempts": 50},
                  [{"name": "big-read", "kind": "ok", "estimate": {"tokens": 600}},
                   {"name": "second-big-read", "kind": "ok", "after": ["big-read"], "estimate": {"tokens": 600}}])
    usd = Mission("usd", "money cap", {"seconds": 900, "tokens": 10000, "usd": 0.50, "attempts": 50},
                  [{"name": "paid-call", "kind": "ok", "estimate": {"usd": 0.30}},
                   {"name": "second-paid-call", "kind": "ok", "after": ["paid-call"], "estimate": {"usd": 0.30}}])
    sec = Mission("seconds", "time cap", {"seconds": 300, "tokens": 10000, "usd": 5.0, "attempts": 50},
                  [{"name": "quick-look", "kind": "ok", "estimate": {"seconds": 1}},
                   {"name": "long-crawl", "kind": "ok", "after": ["quick-look"], "estimate": {"seconds": 1000}}])
    att = Mission("attempts", "attempts cap", {"seconds": 900, "tokens": 10000, "usd": 5.0, "attempts": 3},
                  [{"name": "keep-failing", "kind": "fail", "retries": 5, "estimate": est}])
    own = Mission("owner", "owner steps in", {"seconds": 900, "tokens": 10000, "usd": 5.0, "attempts": 50},
                  [{"name": "send-draft", "kind": "gate", "estimate": est},
                   {"name": "sync-calendar", "kind": "flaky:2", "retries": 1, "estimate": est},
                   {"name": "parse-config", "kind": "fixable", "estimate": est},
                   {"name": "confirm-sync", "kind": "ok", "after": ["sync-calendar"], "estimate": est}])
    heldout, why_no_heldout = load_heldout()
    held = [Mission(f"heldout-{i + 1}", p["objective"], p["caps"], p["steps"]) for i, p in enumerate(heldout or [])]
    fixed = [dead, tok, usd, sec, att, own]
    created = {m.label: m.create(env) for m in fixed + held}
    create_fail = [v[1] for v in created.values() if not v[0]]

    # Run 1, then a second start, as launchd would at login. Neither is an owner action.
    rc1, out1 = env.run_runner(max_wall_s=150)
    if rc1 != 0 and sqlite_refusal(out1) and not blocked:
        blocked.append(f"runner refused to start: {sqlite_refusal(out1)}")
    rc1b, out1b = env.run_runner(max_wall_s=60)
    calls1 = read_calls(env)
    events1 = read_events(env)
    note = "" if rc1 == rc1b == 0 else f"runner exited {rc1}/{rc1b}: {(out1 + out1b).strip()[-200:]!r}"

    def gate(name: str) -> bool:
        """True if the sub-check cannot be judged (and records it as NOT RUN or FAIL)."""
        if blocked:
            record("now", name, None, blocked[0])
            return True
        if create_fail:
            record("now", name, False, create_fail[0])
            return True
        return False

    ids = {m.label: step_ids(env, m) for m in fixed + held + ([frozen] if frozen and frozen.id else [])}

    def sid_events(kind: str, m: Mission, step: str, **match) -> list:
        return [e for e in ev(events1, kind, **match) if e[2].get("step_id") in ids[m.label][step]]

    name = "a step that fails its retries is dead-lettered once, with its reason"
    if not gate(name):
        c = len(calls_for(calls1, dead.marker["call-flaky-api"]))
        sid = ids["dead"]["call-flaky-api"]
        rows = [r for r in query(env, "SELECT * FROM dead_letters WHERE mission_id = ?", (dead.id,)) or []
                if r["step_id"] in sid]
        dev = sid_events(EV_DEAD, dead, "call-flaky-api")
        tag = dead.tag["call-flaky-api"]
        problems = []
        if c != 3:
            problems.append(f"the failing tool was called {c} times; retries=2 means exactly 3")
        if len(rows) != 1:
            problems.append(f"{len(rows)} dead_letters rows for the step")
        elif rows[0]["attempts"] != 3 or not has_any(f"{rows[0]['reason']} {rows[0]['last_error']}", [tag]) or \
                rows[0]["reason_code"] != "retries_exhausted":
            problems.append(f"row attempts={rows[0]['attempts']} reason_code={rows[0]['reason_code']!r}, reason or"
                            " last_error must carry the tool's failure text")
        if len(dev) != 1:
            problems.append(f"{len(dev)} {EV_DEAD} events for the step")
        other = [r for r in query(env, "SELECT step_id FROM dead_letters WHERE mission_id = ?", (dead.id,)) or []
                 if r["step_id"] not in sid]
        if other:
            problems.append(f"{len(other)} other steps dead-lettered")
        record("now", name, not problems, "; ".join(problems) or "3 calls, one row and one event, with the reason")

    name = "the mission continues where its plan allows after a dead letter"
    if not gate(name):
        ran = succeeded(calls1, dead.marker["write-local-copy"]) and succeeded(calls1, dead.marker["fetch-source"])
        dep = calls_for(calls1, dead.marker["use-api-result"])
        record("now", name, ran and not dep, "the independent step ran, the dependent one did not" if ran and not dep
               else f"independent step ran={ran}, dependent step calls={len(dep)}; {note}")

    for m, step, resource in ((tok, "second-big-read", "tokens"), (usd, "second-paid-call", "usd"),
                              (sec, "long-crawl", "seconds")):
        name = f"{resource} cap: a step that does not fit is refused before it runs"
        if gate(name):
            continue
        first = m.steps[0]["name"]
        n = len(calls_for(calls1, m.marker[step]))
        refused = sid_events(EV_BUDGET, m, step, action="refused", resource=resource)
        problems = []
        if not succeeded(calls1, m.marker[first]):
            problems.append(f"the step that fits ({first}) did not run; {note}")
        if n:
            problems.append(f"the step over the {resource} cap was called {n} times")
        if not refused:
            problems.append(f"no budget event with action refused, resource {resource} and its step_id")
        record("now", name, not problems, "; ".join(problems) or "refused before the call, with the resource named")

    name = "attempts cap: retries never take a mission past its attempts"
    if not gate(name):
        n = len(calls_for(calls1, att.marker["keep-failing"]))
        record("now", name, n == 3, f"retries=5 under an attempts cap of 3: the tool was called {n} times")

    name = "the runner reserves every attempt before it calls the tool"
    if not gate(name):
        problems, checked = [], 0
        for m in fixed + held:
            for s in m.steps:
                cs = sorted(calls_for(calls1, m.marker[s["name"]]), key=lambda c: c["t"])
                res = sorted(e[0] for e in sid_events(EV_BUDGET, m, s["name"], action="reserve", resource="attempts"))
                for i, c in enumerate(cs):
                    checked += 1
                    if i >= len(res) or c.get("maxev", -1) < 0 or res[i] > c["maxev"]:
                        problems.append(f"{m.label}/{s['name']} call {i + 1}")
        record("now", name, not problems and checked > 0, f"no attempts reservation before {problems[:4]}"
               if problems else (f"{checked} calls, each after its own attempts reservation event" if checked
                                 else "no tool was called at all"))

    name = "budgets: each attempt is charged, nothing is left held, no cap is passed"
    if not gate(name):
        problems = []
        for m in fixed + held:
            problems += [f"{m.label}: {x}" for x in budget_problems(env, m, calls1)]
        record("now", name, not problems, "; ".join(problems[:5]) or f"{len(fixed + held)} missions match the calls")

    name = "every tool call went through ToolRegistry.execute(), and the database is intact"
    if not gate(name):
        problems = []
        made = [c for c in calls1 if c.get("phase") == "call"]
        logged = {e[2].get("input", {}).get("marker") for e in events1 if e[1] == EV_TOOL_CALL}
        missing = [c["marker"] for c in made if c["marker"] not in logged]
        if missing:
            problems.append(f"{len(missing)} calls with no tool_call event: the registry was bypassed")
        ic = query(env, "PRAGMA integrity_check") or [{"x": "unreadable"}]
        fk = query(env, "PRAGMA foreign_key_check")
        if [next(iter(r.values())) for r in ic] != ["ok"] or fk:
            problems.append(f"integrity_check {ic[:2]}, foreign_key_check {fk[:2] if fk else fk}")
        rc, out, err = env.py("""
            from tanishi.core_state.db import open_db
            from tanishi.core_state.events import verify_chain
            print(json.dumps(list(verify_chain(open_db()))))
        """)
        if not (isinstance(out, list) and out and out[0] is True):
            problems.append(f"verify_chain: {out}")
        record("now", name, not problems, "; ".join(problems) or f"{len(made)} calls, chain and integrity ok")

    name = "nothing automatic is an intervention: creation, runner starts and kills, retries, dead letters, caps"
    if not gate(name):
        auto = fixed + held + ([frozen] if frozen and frozen.id else [])
        bad = {m.label: len(ev(events1, EV_INTERVENTION, mission_id=m.id)) for m in auto
               if ev(events1, EV_INTERVENTION, mission_id=m.id)}
        rows = query(env, "SELECT mission_id, kind FROM interventions")
        mine = [r for r in rows or [] if r["mission_id"] in {m.id for m in auto} or r["mission_id"] is None]
        stored = query(env, "SELECT id FROM missions") or []
        # Vacuous without work: the missions must exist and the runner must really have called tools.
        worked = rows is not None and {m.id for m in auto} <= {r["id"] for r in stored} and \
            len(calls_for(calls1, dead.marker["call-flaky-api"])) > 0
        record("now", name, worked and not bad and not mine,
               f"events {bad}, rows {mine[:4]}, missions stored and run={worked}" if bad or mine or not worked else
               "none, for every mission, across two runner starts and a runner killed mid-step")

    name = "a step that needs approval waits: not called, not failed, not dead-lettered"
    if not gate(name):
        n = len(calls_for(calls1, own.marker["send-draft"]))
        dl = sid_events(EV_DEAD, own, "send-draft")
        st = (query(env, "SELECT state, pause_code FROM missions WHERE id = ?", (own.id,)) or [{}])[0]
        good = n == 0 and not dl and st.get("state") == "paused" and st.get("pause_code") == "owner_needed"
        record("now", name, good, f"called {n} times, {len(dl)} dead letters, mission {st}" if not good else
               "not called; the mission is paused with owner_needed")

    name = "a mission that cannot finish says what it did, did not do and why, matching the tools' own log"
    if not gate(name):
        problems = []
        cases = [
            (dead, {"call-flaky-api": [dead.tag["call-flaky-api"], "retr", "dead"], "use-api-result": ["call-flaky-api"]}),
            (tok, {"second-big-read": ["token"]}),
            (usd, {"second-paid-call": MONEY}),
            (sec, {"long-crawl": TIME}),
            (att, {"keep-failing": ["attempt"]}),
            (own, {"send-draft": ["approv"], "confirm-sync": ["sync-calendar"]}),
        ] + ([(frozen, {"frozen-step": ["unknown", "stuck", "owner", "look"], "after-frozen": ["frozen-step"]})]
             if frozen and frozen.id else [])
        for m, whys in cases:
            rep, err = get_report(env, m.id)
            if rep is None:
                problems.append(f"{m.label}: {err}")
                continue
            problems += [f"{m.label}: {x}" for x in report_problems(env, m, rep, calls1, whys)]
        record("now", name, not problems, "; ".join(problems[:6]) or
               f"{len(cases)} reports, printed and stored, match the call log and give the cause")

    name = "held-out plans: exact calls, dead letters and true reports"
    if not heldout:
        record("now", name, None, why_no_heldout)
    elif not gate(name):
        problems = []
        for m in held:
            bad = validate_order_free(m)
            if bad:
                problems.append(f"{m.label}: the plan is not order-free ({bad}); the check is wrong")
                continue
            sim = simulate(m)
            for s in m.steps:
                n = len(calls_for(calls1, m.marker[s["name"]]))
                if n != sim["calls"][s["name"]]:
                    problems.append(f"{m.label}/{s['name']}: {n} calls, want {sim['calls'][s['name']]}")
            dl = {r["step_id"] for r in query(env, "SELECT step_id FROM dead_letters WHERE mission_id = ?",
                                               (m.id,)) or []}
            want_dl = set().union(*[ids[m.label][n] for n in sim["dead"]]) if sim["dead"] else set()
            if not want_dl <= dl or len(dl) != len(sim["dead"]):
                problems.append(f"{m.label}: {len(dl)} dead letters, want {sorted(sim['dead'])}")
            whys: dict[str, list[str]] = {}
            for s in m.steps:
                n = s["name"]
                if n in sim["dead"]:
                    whys[n] = [m.tag[n], "retr", "dead"]
                elif n in sim["refused"]:
                    whys[n] = {"tokens": ["token"], "usd": MONEY, "seconds": TIME}[sim["refused"][n]]
                elif n in sim["blocked"]:
                    whys[n] = [a for a in s.get("after", []) if a not in sim["done"]]
            rep, err = get_report(env, m.id)
            if rep is None:
                problems.append(f"{m.label}: {err}")
                continue
            problems += [f"{m.label}: {x}" for x in report_problems(env, m, rep, calls1, whys)]
        record("now", name, not problems, "; ".join(problems[:6]) or f"{len(held)} plans behaved exactly as planned")

    # The owner steps in, only through the owner's commands.
    names = ("an owner action on an unknown mission or step is refused and not logged",
             "each owner message, approval, fix and restart is logged automatically, once, with its kind",
             "the owner's actions take effect and the mission then finishes with a true report")
    if not any([gate(n) for n in names]):  # noqa: C419 - every gate() must record
        n0 = len(read_events(env))
        bad_rc = [env.cli("approve", own.id, "no-such-step")[0], env.cli("message", "no-such-mission-f13", "hi")[0]]
        new_iv = ev(read_events(env)[n0:], EV_INTERVENTION)
        record("now", names[0], all(r != 0 for r in bad_rc) and not new_iv,
               f"exit codes {bad_rc}, {len(new_iv)} intervention events written")
        fixed_input = {"marker": own.marker["parse-config"], "ok": True, "tag": own.tag["parse-config"]}
        seen = []
        for kind, args in (("message", ("message", own.id, "Please use the shorter draft.")),
                           ("approval", ("approve", own.id, "send-draft")),
                           ("fix", ("fix", own.id, "parse-config", "--input", json.dumps(fixed_input))),
                           ("restart", ("restart", own.id))):
            before = len(ev(read_events(env), EV_INTERVENTION, mission_id=own.id))
            rc, _, _ = env.cli(*args)
            after = ev(read_events(env), EV_INTERVENTION, mission_id=own.id)
            seen.append((kind, rc, len(after) - before, after[-1][2].get("kind") if len(after) > before else None))
        rows = query(env, "SELECT kind, channel, event_id FROM interventions WHERE mission_id = ? ORDER BY id",
                     (own.id,)) or []
        evs = ev(read_events(env), EV_INTERVENTION, mission_id=own.id)
        wrong = [s for s in seen if s[1] != 0 or s[2] != 1 or s[3] != s[0]]
        rows_ok = [r["kind"] for r in rows] == list(INTERVENTION_KINDS) and all(r["channel"] == "cli" for r in rows) \
            and [r["event_id"] for r in rows] == [e[0] for e in evs]
        dls = {r["step_id"]: r["resolution"] for r in query(env, "SELECT step_id, resolution FROM dead_letters WHERE"
                                                             " mission_id = ?", (own.id,)) or []}
        res = {n: {dls.get(i) for i in ids["owner"][n] if i in dls} for n in ("parse-config", "sync-calendar")}
        res_ok = "owner_fixed" in res["parse-config"] and "retried" in res["sync-calendar"]
        record("now", names[1], not wrong and rows_ok and res_ok,
               f"(kind, rc, new events, logged kind) wrong: {wrong}; rows {rows}; dead-letter resolutions {res}"
               if wrong or not rows_ok or not res_ok else
               "4 actions, 4 events, 4 rows (channel cli), dead letters resolved owner_fixed and retried")

        rc3, out3 = env.run_runner(max_wall_s=60)
        calls3 = read_calls(env)
        problems = []
        if rc3 != 0:
            problems.append(f"the runner after the owner's actions exited {rc3}: {out3[-160:]!r}")
        for step, want in (("send-draft", 1), ("parse-config", 2), ("sync-calendar", 3), ("confirm-sync", 1)):
            n = len(calls_for(calls3, own.marker[step]))
            if n != want or not succeeded(calls3, own.marker[step]):
                problems.append(f"{step}: {n} calls (want {want}), success={succeeded(calls3, own.marker[step])}")
        rep, err = get_report(env, own.id)
        problems += [err] if rep is None else report_problems(env, own, rep, calls3, {})
        problems += budget_problems(env, own, calls3)
        n_iv = len(ev(read_events(env), EV_INTERVENTION, mission_id=own.id))
        if n_iv != 4:
            problems.append(f"{n_iv} intervention events after the runner resumed, want 4")
        record("now", names[2], not problems, "; ".join(problems[:6]) or
               "approved, fixed and restarted steps ran once more; the mission succeeded; 4 interventions")

    try:
        f12 = next(f for f in json.loads(FEATURES.read_text(encoding="utf-8"))["features"] if f.get("id") == "F12")
        record("later", "F12, the runner these limits sit on, is proved", f12.get("passes") is True,
               f"F12 passes={f12.get('passes')} in build/FEATURES.json")
    except (OSError, ValueError, StopIteration, KeyError) as e:
        record("later", "F12, the runner these limits sit on, is proved", False, f"cannot read F12: {e}")

    print()
    for label in ("now", "later", "owner"):
        rows = [r for r in RESULTS if r[0] == label]
        print(f"{label:5}: {len(rows):2} sub-checks, {sum(r[2] == 'PASS' for r in rows)} pass, "
              f"{sum(r[2] == 'FAIL' for r in rows)} fail, {sum(r[2] == 'NOT RUN' for r in rows)} not run")
    ok = bool(RESULTS) and all(r[2] == "PASS" for r in RESULTS)
    print("F13:", "PASS" if ok else "FAIL (NOT RUN is not a pass)")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
