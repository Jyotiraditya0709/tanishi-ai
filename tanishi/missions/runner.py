"""The mission runner (F12): claim, intent, recheck, act, verify, commit, and recovery after any crash.

One runner at a time (an exclusive lock on $TANISHI_HOME/runner.lock). Every step goes through these writes, each
guarded by `WHERE id = ? AND fence = ? AND state IN (...) AND lease_until_ms > now`. A write that changes no row
means another runner owns the step now: this one writes nothing more and exits 75.

    claim (fence+1) -> intent + step_intent (one tx) -> recheck fence, renew lease -> act through
    ToolRegistry.execute() (and so the Warden) -> verify -> output + verification + step_done (one tx)

An outcome that is not known after a crash (state intent or unknown) is looked up by idempotency key, never rerun
blindly. If it cannot be looked up, the step and its mission pause for the owner.
"""
from __future__ import annotations

import asyncio
import contextvars
import dataclasses
import fcntl
import hashlib
import inspect
import json
import logging
import math
import os
import signal
import sqlite3
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tanishi.core_state import db, l3
from tanishi.missions import budget, policy
from tanishi.missions.heartbeat import (
    HeartbeatWorker,
    effective_timeout,
    explicit_timeout,
)
from tanishi.missions.report import RESOURCE_WORDS, build_report, step_graph
from tanishi.missions.safety import require_safe_sqlite
from tanishi.missions.store import connect, dumps, event, tx

logger = logging.getLogger(__name__)

EXIT_OK, EXIT_UNSAFE_SQLITE, EXIT_LOCKED, EXIT_FENCED = 0, 3, 4, 75
DEFAULT_LEASE_MS = 5_000  # short, so a crashed runner's steps come back fast; a heartbeat keeps a live one's lease
MAX_LEASE_WAIT_S = 12.0  # how long `--until-idle` waits for another runner's live lease before giving up
DEFAULT_MAX_ACTS = 3  # acts (claims, in practice) of one step before it is dead-lettered
# Failure kinds a tool reports when it proves it did nothing, so the step may go back to ready with the same key.
CLEAN_FAILURES = ("invalid_args", "not_found", "denied")
POINTS = ("after_claim", "after_intent", "after_recheck", "after_act", "in_result_tx", "after_result", "after_lookup")


class Fenced(Exception):
    """Another runner owns this step now, or the lease ran out. Write nothing more."""

    def __init__(self, step: Step):
        super().__init__(f"step {step.id} fenced at fence {step.fence}")
        self.step = step


class RunnerLocked(RuntimeError):
    """Another runner holds $TANISHI_HOME/runner.lock."""


@dataclass
class Step:
    id: int
    mission_id: str
    seq: int
    node_id: str | None
    capability: str
    input: dict[str, Any]
    idem_key: str
    fence: int
    attempt: int
    brain: str | None
    model: str | None = None
    personal: bool = True
    policy: policy.Policy = dataclasses.field(default_factory=policy.Policy)


@dataclass
class Call:
    """What one act tells the runner that the registry's ToolResult does not: set by the adapter wrapper."""

    idem_key: str
    raised: BaseException | None = None
    not_sent: bool = False


_CURRENT: contextvars.ContextVar[Call | None] = contextvars.ContextVar("tanishi_mission_call", default=None)


def current_call() -> Call | None:
    """The step call in progress (its idem_key), for an adapter that is reached through the registry."""
    return _CURRENT.get()


def adapter_tool(name: str, adapter: Any, description: str = ""):
    """A registry ToolDefinition whose handler runs `adapter.act(input, idem_key)` for the step in progress."""
    from tanishi.tools.registry import ToolDefinition, ToolFailure

    async def handler(**tool_input: Any) -> Any:
        call = _CURRENT.get()
        if call is None:
            return ToolFailure(f"{name} runs only inside a mission step", kind="invalid_args")
        try:
            result = adapter.act(tool_input, call.idem_key)
            if inspect.isawaitable(result):
                result = await result
            return result
        except ConnectionRefusedError as exc:  # proven not sent
            call.raised, call.not_sent = exc, True
            return ToolFailure(f"{type(exc).__name__}: connection refused", kind=None)
        except Exception as exc:  # noqa: BLE001 - whatever it was, the outcome is unknown
            call.raised = exc
            return ToolFailure(f"{type(exc).__name__}: {str(exc)[:200]}", kind=None)

    return ToolDefinition(name=name, description=description or f"mission capability {name}",
                          input_schema={"type": "object"}, handler=handler, timeout_override=0)


def _noting_raises(handler: Any, call: Call) -> Any:
    """The handler, but an exception it raises is noted on `call` before the registry turns it into a failure."""
    if inspect.iscoroutinefunction(handler):
        async def noted(**kw: Any) -> Any:
            try:
                return await handler(**kw)
            except Exception as exc:
                call.raised = exc
                raise
    else:
        def noted(**kw: Any) -> Any:
            try:
                return handler(**kw)
            except Exception as exc:
                call.raised = exc
                raise
    return noted


def lookup_dict(adapter: Any, idem_key: str) -> dict[str, Any]:
    """The adapter's lookup as a dict with a status, or cannot_tell when there is none or it fails."""
    fn = getattr(adapter, "lookup", None)
    if not callable(fn):
        return {"status": "cannot_tell"}
    try:
        res = fn(idem_key)
        if inspect.isawaitable(res):
            res = asyncio.new_event_loop().run_until_complete(res)
        if isinstance(res, l3.LookupResult):
            return {"status": res.value}
        if isinstance(res, dict) and res.get("status") in ("done", "absent", "cannot_tell"):
            return safe_json(res)
    except Exception as exc:  # noqa: BLE001
        logger.warning("lookup failed: %s", type(exc).__name__)
    return {"status": "cannot_tell"}


def _verification(v: Any, ts: str) -> l3.Verification:
    if isinstance(v, l3.Verification):
        return dataclasses.replace(v, evidence=safe_json(v.evidence), checked=str(v.checked)[:MAX_TEXT])
    if not isinstance(v, dict):
        raise TypeError("verify must return a dict")
    evidence = safe_json(dict(v.get("evidence") or {}))
    extra = {k: val for k, val in v.items() if k not in ("ok", "checked", "evidence", "at")}
    if extra:
        evidence["verify_extra"] = extra
    return l3.Verification(ok=bool(v.get("ok")), checked=str(v.get("checked", ""))[:MAX_TEXT], evidence=evidence,
                           at=str(v.get("at") or ts))


class Runner:
    def __init__(self, registry: Any, *, adapters: dict[str, Any] | None = None, lease_ms: int | None = None,
                 pause_at: str | None = None, max_wall_s: float | None = None, max_acts: int = DEFAULT_MAX_ACTS,
                 until_idle: bool = True, db_path: str | None = None,
                 require_contract: bool = False) -> None:
        self.require_contract = require_contract
        self.registry = registry
        self.adapters = adapters or {}
        self.lease_ms = int(lease_ms if lease_ms is not None else os.environ.get("TANISHI_RUNNER_LEASE_MS")
                            or DEFAULT_LEASE_MS)
        self.pause = self._parse_pause(pause_at if pause_at is not None
                                       else os.environ.get("TANISHI_RUNNER_PAUSE_AT"))
        self.max_wall_s, self.max_acts, self.until_idle, self.db_path = max_wall_s, max_acts, until_idle, db_path
        self.owner = uuid.uuid4().hex
        self.conn: sqlite3.Connection | None = None
        self._lock: Any = None
        self._stop = False
        self._was_durable = db._durable
        self._loop: asyncio.AbstractEventLoop | None = None
        self.sqlite_version = ""
        self._beat: HeartbeatWorker | None = None
        self._cost: Any = None  # what the last contracted call's own accounting says it used
        self._deadline: float | None = None
        for name, adapter in self.adapters.items():
            if name not in self.registry.tools:
                self.registry.register(adapter_tool(name, adapter))

    @staticmethod
    def _parse_pause(text: str | None) -> tuple[str, int] | None:
        if not text:
            return None
        point, _, seq = text.partition(":")
        if point not in POINTS or not seq.lstrip("-").isdigit():
            raise ValueError(f"TANISHI_RUNNER_PAUSE_AT must be <point>:<seq>, point one of {POINTS}")
        return point, int(seq)

    # ------------------------------------------------------------------ lifecycle

    def start(self) -> None:
        """SQLite check, the lock, the connection, runner_started, and recovery. Raises UnsafeSQLite or RunnerLocked."""
        self.sqlite_version = require_safe_sqlite()
        self._take_lock()
        try:
            self.conn = connect(self.db_path)
            with tx(self.conn):
                event(self.conn, "runner_started",
                      {"runner": self.owner, "sqlite_version": self.sqlite_version, "pid": os.getpid()})
            budget.release_stale(self.conn)
            self._recover()
        except Fenced:
            raise  # run() writes lease_refused on this connection, then closes
        except BaseException:
            self.close()
            raise

    async def _beating(self, coro: Any) -> Any:
        """Await `coro` while renewing this runner's own live leases from the event loop (an act may outlast the
        lease). It runs on the main thread, between the runner's own writes, so a stopped runner is never frozen in the
        middle of a renewal, and a stopped or dead runner renews nothing."""
        async def beat() -> None:
            while True:
                await asyncio.sleep(self.lease_ms / 3000.0)
                now = l3.wall_ms()
                self.conn.execute("UPDATE mission_steps SET lease_until_ms=?, heartbeat_ms=? WHERE lease_owner=? "
                                  "AND state IN ('claimed','intent','unknown') AND lease_until_ms > ?",
                                  (now + self.lease_ms, now, self.owner, now))
        task = asyncio.ensure_future(beat())
        try:
            return await coro
        finally:
            task.cancel()

    def _run(self, coro: Any) -> Any:
        if self._loop is None:
            self._loop = asyncio.new_event_loop()
        return self._loop.run_until_complete(self._beating(coro))

    def close(self) -> None:
        if self._beat is not None:
            self._beat.close()
            self._beat = None
        if self.conn is not None:
            try:
                self.conn.close()
            except sqlite3.Error:
                pass
            self.conn = None
        if self._lock is not None:
            try:
                self._lock.close()
            except OSError:
                pass
            self._lock = None
        if self._loop is not None:
            self._loop.close()
            self._loop = None
        db.set_durable(self._was_durable)

    def lock_path(self) -> Path:
        """`<core_state file>.runner.lock`, in the database's own directory: one runner per database, whatever
        TANISHI_HOME says. It proves nothing about leases (it can be lost): recovery leaves live leases alone."""
        target = db.resolve_path(self.db_path)
        if target == ":memory:":
            return db.tanishi_home() / "runner.lock"
        return Path(target).with_name(Path(target).name + ".runner.lock")

    def _take_lock(self) -> None:
        path = self.lock_path()
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        f = open(path, "a+")  # noqa: SIM115 - held open for the life of the process
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            f.close()
            raise RunnerLocked("another runner holds the lock") from None
        self._lock = f

    def run(self) -> int:
        """Start, work until idle (or forever), stop. Returns the exit code."""
        try:
            self.start()
        except RunnerLocked:
            return EXIT_LOCKED
        except Fenced as fenced:
            try:
                self._refused(fenced.step)
            finally:
                self.close()
            return EXIT_FENCED
        assert self.conn is not None
        deadline = None if self.max_wall_s is None else time.monotonic() + self.max_wall_s
        self._deadline = deadline
        code = EXIT_OK
        wait_until = 0.0
        try:
            self._settle_all()
            while not self._stop and (deadline is None or time.monotonic() < deadline):
                step = self._claim()
                if step is None:
                    if self.until_idle:
                        # A live lease of someone else is not ours to void: wait (a little) for it to run out, then
                        # recover it. A runner that really is gone never renews it, so this ends.
                        wait_until = wait_until or time.monotonic() + MAX_LEASE_WAIT_S
                        live = self._foreign_live()  # asked first: a lease that expires after this is seen by recover
                        if self._recover():  # a lease that ran out since start-up: resolve it, then look again
                            self._settle_all()
                            continue
                        if not live or time.monotonic() >= wait_until:
                            break
                        time.sleep(0.1)
                        continue
                    time.sleep(1.0)
                    self._recover()  # leases of a dead runner run out while we wait
                    self._settle_all()
                    continue
                try:
                    self._execute(step)
                except Fenced:
                    raise
                except Exception as exc:  # noqa: BLE001 - one bad step or mission must never stop the others
                    self._quarantine(step, exc)
                finally:
                    if self._beat is not None:
                        self._beat.clear()
                self._settle(step.mission_id)
        except Fenced as fenced:
            self._refused(fenced.step)
            code = EXIT_FENCED
        else:
            self._stopped()
        finally:
            self.close()
        return code

    def _foreign_live(self) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM mission_steps s JOIN missions m ON m.id = s.mission_id "
            "WHERE s.state IN ('claimed','intent','unknown') AND s.lease_until_ms > ? AND s.lease_owner IS NOT ? "
            "AND m.state IN ('pending','running') LIMIT 1", (l3.wall_ms(), self.owner)).fetchone()
        return row is not None

    def stop(self) -> None:
        self._stop = True

    def _stopped(self) -> None:
        try:
            with tx(self.conn):
                event(self.conn, "runner_stopped", {"runner": self.owner, "pid": os.getpid()})
        except sqlite3.Error:
            pass

    def _refused(self, step: Step) -> None:
        with tx(self.conn):
            event(self.conn, "lease_refused", {"step_id": step.id, "fence": step.fence, "owner": self.owner},
                  step.mission_id)

    # ------------------------------------------------------------------ the pause hook

    def _point(self, name: str, step: Step) -> None:
        if self.pause and self.pause == (name, step.seq):
            self.pause = None  # at most once per process
            os.kill(os.getpid(), signal.SIGSTOP)

    # ------------------------------------------------------------------ guarded writes

    def _guard(self, step: Step, set_sql: str, states: tuple[str, ...], **extra: Any) -> None:
        """One guarded UPDATE. Raises Fenced unless exactly one row matched fence, state and a live lease."""
        now = l3.wall_ms()
        marks = ",".join(f"'{s}'" for s in states)
        params = {"id": step.id, "fence": step.fence, "now": now, "ttl": self.lease_ms, "ts": l3.now_iso(), **extra}
        n = self.conn.execute(  # set_sql and states are constants in this file, never input
            f"UPDATE mission_steps SET {set_sql}, updated_at=:ts WHERE id=:id AND fence=:fence "
            f"AND state IN ({marks}) AND lease_until_ms > :now", params).rowcount
        if n != 1:
            raise Fenced(step)

    def _payload(self, step: Step, **more: Any) -> dict[str, Any]:
        return {"step_id": step.id, "mission_id": step.mission_id, "seq": step.seq, "capability": step.capability,
                "idem_key": step.idem_key, "fence": step.fence, "attempt": step.attempt, "brain": step.brain, **more}

    # ------------------------------------------------------------------ claim and recovery

    _COLS = "id, mission_id, seq, node_id, capability, input, idem_key, fence, attempt, brain, model, personal"

    def _step(self, row: sqlite3.Row) -> Step:
        pol = policy.load(self.conn, row["id"], row["node_id"])
        return Step(policy=pol, id=row["id"], mission_id=row["mission_id"], seq=row["seq"], node_id=row["node_id"],
                    capability=row["capability"], input=json.loads(row["input"]), idem_key=row["idem_key"],
                    fence=row["fence"], attempt=row["attempt"], brain=row["brain"], model=row["model"],
                    personal=bool(row["personal"]))

    _CLAIM = f"""
    UPDATE mission_steps SET state='claimed', lease_owner=:owner, lease_until_ms=:now + :ttl, fence=fence+1,
           attempt=attempt+1, heartbeat_ms=:now, updated_at=:ts
     WHERE id = (SELECT s.id FROM mission_steps s JOIN missions m ON m.id = s.mission_id
                  WHERE m.state IN ('pending', 'running')
                    AND (s.state = 'ready' OR (s.state = 'claimed' AND s.lease_until_ms <= :now))
                    AND CASE WHEN s.node_id IS NULL THEN
                          NOT EXISTS (SELECT 1 FROM mission_steps p WHERE p.mission_id = s.mission_id
                                       AND p.seq < s.seq AND p.state NOT IN ('done', 'dropped'))
                        ELSE
                          NOT EXISTS (SELECT 1 FROM plan_deps d WHERE d.node_id = s.node_id AND (
                              EXISTS (SELECT 1 FROM mission_steps p WHERE p.node_id = d.depends_on
                                       AND p.state NOT IN ('done', 'dropped'))
                              OR (NOT EXISTS (SELECT 1 FROM mission_steps p WHERE p.node_id = d.depends_on)
                                  AND (SELECT n.state FROM plan_nodes n WHERE n.goal_id = d.depends_on)
                                      NOT IN ('done', 'dropped'))))
                        END
                  ORDER BY s.id LIMIT 1)
    RETURNING {_COLS}"""

    def _claim(self) -> Step | None:
        now = l3.wall_ms()
        with tx(self.conn):
            rows = self.conn.execute(self._CLAIM, {"owner": self.owner, "now": now, "ttl": self.lease_ms,
                                                   "ts": l3.now_iso()}).fetchall()
            if not rows:
                return None
            step = self._step(rows[0])
            m = self.conn.execute("SELECT state FROM missions WHERE id=?", (step.mission_id,)).fetchone()
            if m["state"] == "pending":
                self._mission_state(step.mission_id, "pending", "running", started=True)
        return step

    def _mission_state(self, mission_id: str, frm: str, to: str, *, pause_code: str | None = None,
                       reason: str | None = None, started: bool = False, report: l3.MissionReport | None = None
                       ) -> None:
        ts = l3.now_iso()
        finished = ts if to in ("succeeded", "failed", "cancelled") else None
        if to in ("paused", "failed", "cancelled"):  # the honest stop: what was done, what not, and why
            report = build_report(self.conn, mission_id)
        self.conn.execute(
            "UPDATE missions SET state=?, pause_code=?, pause_reason=?, updated_at=?, "
            "started_at=CASE WHEN ? THEN COALESCE(started_at, ?) ELSE started_at END, "
            "finished_at=COALESCE(?, finished_at), "
            "report=CASE WHEN ? THEN NULL ELSE COALESCE(?, report) END WHERE id=?",
            (to, pause_code, reason, ts, int(started), ts, finished, int(to in ("running", "succeeded")),
             None if report is None else dumps(dataclasses.asdict(report)), mission_id))
        event(self.conn, "mission_state", {"mission_id": mission_id, "from": frm, "to": to,
                                           "pause_code": pause_code, "reason": reason}, mission_id)

    def _recover(self) -> int:
        """Start-up recovery: the lock proves the old runner is gone, so its leases are void."""
        now = l3.wall_ms()
        # Holding the lock proves nothing (it can be lost): only an expired lease is recovered. A live lease is left
        # alone, and the fence protects its step until it runs out.
        done = 0
        while True:
            with tx(self.conn):
                rows = self.conn.execute(
                    "UPDATE mission_steps SET state='unknown', lease_owner=:owner, lease_until_ms=:now + :ttl, "
                    "fence=fence+1, attempt=attempt+1, heartbeat_ms=:now, updated_at=:ts "
                    "WHERE id = (SELECT id FROM mission_steps WHERE state IN ('intent','unknown') "
                    "AND lease_until_ms <= :now ORDER BY id LIMIT 1) "
                    f"RETURNING {self._COLS}", {"owner": self.owner, "now": now, "ttl": self.lease_ms,
                                                "ts": l3.now_iso()}).fetchall()
                if not rows:
                    return done
                done += 1
                step = self._step(rows[0])
                event(self.conn, "step_unknown", self._payload(step), step.mission_id)
            now = l3.wall_ms()
            try:
                self._resolve(step)
            except Fenced:
                raise
            except Exception as exc:  # noqa: BLE001 - one step that cannot be resolved must not stop the others
                self._quarantine(step, exc)

    # ------------------------------------------------------------------ one step

    def _execute(self, step: Step) -> None:
        self._point("after_claim", step)
        if step.capability not in self.registry.tools:
            self._fail(step, ("claimed",), "no_contract", f"no capability named {step.capability} is registered")
            return
        tool = self.registry.tools[step.capability]
        self._watch(step)
        if (getattr(tool, "requires_approval", False) and not self._contracted(step.capability)
                and not step.policy.approved):
            self._pause_for_approval(step, ("claimed",))
            return
        hold = self._reserve(step)
        if hold is None:
            return
        with tx(self.conn):
            self._guard(step, "state='intent', heartbeat_ms=:now", ("claimed",))
            event(self.conn, "step_intent", self._payload(step), step.mission_id)
        self._point("after_intent", step)
        with tx(self.conn):
            self._guard(step, "lease_until_ms=:now + :ttl, heartbeat_ms=:now", ("intent",))
        self._point("after_recheck", step)
        began = time.monotonic()
        kind, data = self._act(step)
        self._close_hold(step, hold, kind, data, time.monotonic() - began)
        self._point("after_act", step)
        if kind == "ok":
            self._finish_ok(step, *data)
        elif kind == "plan_limit":  # a pause, never a failure, and never an attempt
            with tx(self.conn):
                self._guard(step, "state='ready', attempt=attempt-1, lease_owner=NULL, lease_until_ms=0", ("intent",))
                m = self.conn.execute("SELECT state FROM missions WHERE id=?", (step.mission_id,)).fetchone()
                if m["state"] in ("pending", "running"):
                    self._mission_state(step.mission_id, m["state"], "paused", pause_code="plan_limit", reason=data)
        elif kind == "needs_approval":
            self._pause_for_approval(step, ("intent",))
        elif kind == "verify_failed":
            self._fail(step, ("intent",), "verify_failed", f"verification failed: {data}"[:300])
        elif kind == "denied":
            self._fail(step, ("intent",), "warden_denied", data)
        elif kind in ("not_sent", "clean"):
            limit = step.policy.retries + 1 if step.policy.retries is not None else self.max_acts
            if policy.calls(self.conn, step.id) - step.policy.base < limit:
                with tx(self.conn):
                    self._guard(step, "state='ready', lease_owner=NULL, lease_until_ms=0", ("intent",))
            else:
                self._fail(step, ("intent",), "retries_exhausted", data)
        else:  # unknown outcome
            self._to_unknown(step)
            self._resolve(step)

    # ------------------------------------------------------------------ heartbeat, approval, budget (F13)

    def _watch(self, step: Step) -> None:
        """Keep the step's heartbeat fresh while it runs, and record the timeout the watchdog must use."""
        timeout = effective_timeout(self.registry, step.capability, step.policy)
        if step.policy.timeout_s != timeout:
            with tx(self.conn):
                pol = policy.load(self.conn, step.id, step.node_id)
                pol.timeout_s = timeout
                policy.save(self.conn, step.id, step.mission_id, step.node_id, pol)
            step.policy.timeout_s = timeout
        if self._beat is None:
            self._beat = HeartbeatWorker(self.db_path, self.lease_ms)
        self._beat.watch(step.id, step.fence, timeout)

    def _pause_for_approval(self, step: Step, states: tuple[str, ...]) -> None:
        """The step waits for the owner: not called, not failed, not dead-lettered. The mission pauses when nothing
        else can move (see _settle)."""
        with tx(self.conn):
            self._guard(step, "state='paused', attempt=attempt-1, error=:err, lease_owner=NULL, lease_until_ms=0",
                        states, err=dumps({"kind": "needs_approval", "message": "waiting for the owner's approval"}))
            event(self.conn, "step_paused", self._payload(step, reason="waiting for the owner's approval",
                                                          attempt=step.attempt - 1), step.mission_id)

    def _reserve(self, step: Step) -> dict[str, int] | None | dict:
        """Reserve this attempt before anything is sent. Returns the hold ({} when the mission has no caps), or None
        when a cap refused it: the step is then dead-lettered without a call."""
        has_caps = self.conn.execute("SELECT 1 FROM budgets WHERE mission_id=? LIMIT 1", (step.mission_id,)).fetchone()
        if not has_caps:
            return {}
        est = step.policy.estimate
        try:
            budget.refuse_if_over(self.conn, step.mission_id, step.id)  # a zero estimate is not free past a spent cap
            return budget.reserve(step.mission_id, tokens=est.get("tokens", 0), usd=est.get("usd", 0.0),
                                  seconds=est.get("seconds", 0.0), brain_calls=est.get("brain_calls", 0),
                                  attempts=1, step_id=step.id, conn=self.conn)
        except budget.BudgetExceeded as exc:
            words = RESOURCE_WORDS.get(exc.resource, exc.resource)
            made = policy.calls(self.conn, step.id)
            earlier = f"; it was called {made} time(s) before" if made else ""
            self._drop_for_budget(step, f"not run: the {words} cap would be exceeded ({exc}){earlier}"[:400])
            return None

    def _drop_for_budget(self, step: Step, reason: str) -> None:
        """A cap refused this attempt, so the tool is not called. The step is dropped (no dead letter: it did not
        fail), the steps that need it follow, and the mission pauses with pause_code 'budget' when nothing else runs."""
        ts = l3.now_iso()
        with tx(self.conn):
            self._guard(step, "state='dropped', attempt=attempt-1, error=:err, lease_owner=NULL, lease_until_ms=0, "
                        "finished_at=:ts", ("claimed",), err=dumps({"kind": "budget", "message": reason}))
            if step.node_id:
                self.conn.execute("UPDATE plan_nodes SET state='dropped', drop_reason=?, updated_at=? WHERE goal_id=?",
                                  (reason, ts, step.node_id))
            event(self.conn, "step_dropped", {"step_id": step.id, "mission_id": step.mission_id, "seq": step.seq,
                                              "capability": step.capability, "reason": reason}, step.mission_id)

    def _close_hold(self, step: Step, hold: dict[str, int], kind: str, data: Any, took_s: float = 0.0) -> None:
        """After the attempt: charge what it used, never less than the estimate. A call that never reached the tool
        is given back. Seconds are the time the attempt really took. What a result says about its own usage can only
        raise the charge: text the tool returned is data, so it can never make a call free."""
        if not hold:
            return
        if kind in ("denied", "plan_limit", "needs_approval"):
            budget.release(hold, conn=self.conn)
            return
        est = step.policy.estimate
        used = {"tokens": est.get("tokens", 0), "usd": est.get("usd", 0.0), "seconds": est.get("seconds", 0.0),
                "brain_calls": est.get("brain_calls", 0)}
        used["seconds"] = max(used["seconds"], took_s)
        reported: list[Any] = [self._cost]
        if kind == "ok" and isinstance(data, tuple) and isinstance(data[0], dict):
            reported.append(data[0].get("usage"))
        self._cost = None
        for usage in reported:
            if isinstance(usage, dict):
                for key in ("tokens", "usd", "seconds", "brain_calls"):
                    v = usage.get(key)
                    if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v >= 0:
                        used[key] = max(used[key], v)
        budget.settle(hold, attempts=None, conn=self.conn, **{k: v for k, v in used.items() if k in hold})
        for key, amount in used.items():  # usage or time nobody reserved is still spent
            if key not in hold and amount > 0:
                budget.charge(step.mission_id, key, amount, step_id=step.id, conn=self.conn)

    def _contracted(self, name: str) -> bool:
        """Does `name` have an F14 capability contract in this registry?"""
        contracts = getattr(self.registry, "contracts", None) or {}
        return name in contracts or any(getattr(e, "contract", None) and e.contract.name == name
                                        for e in contracts.values())

    def _act(self, step: Step) -> tuple[str, Any]:
        """Run the act. Returns (kind, data): ok -> (output, Verification or None), else a reason string."""
        call = Call(idem_key=step.idem_key)
        token = _CURRENT.set(call)
        try:
            if self._loop is None:
                self._loop = asyncio.new_event_loop()
            if self._contracted(step.capability):
                return self._act_contract(step)
            if self.require_contract and step.capability not in self.adapters:
                return "denied", f"{step.capability} has no capability contract, so it cannot run inside a mission"
            previous = getattr(self.registry, "_approval_callback", None)
            if step.policy.approved:  # the owner said yes to this step's own act, once, and to nothing else
                yes = {"left": 1}

                def approve_once(name: str, tool_input: Any) -> bool:
                    if yes["left"] and name == step.capability and tool_input == step.input:
                        yes["left"] = 0
                        return True
                    return bool(previous(name, tool_input)) if callable(previous) else False

                self.registry._approval_callback = approve_once
            tool = self.registry.tools[step.capability]
            original = tool.handler
            if step.capability not in self.adapters:
                tool.handler = _noting_raises(original, call)  # told apart: a returned failure vs an exception
            try:
                result = self._run(self._bounded(
                    step, self.registry.execute(step.capability, step.input, actor=l3_actor(),
                                                session_id=step.mission_id)))
            finally:
                tool.handler = original
                if step.policy.approved:
                    self.registry._approval_callback = previous
        except Fenced:
            raise
        except Exception as exc:  # noqa: BLE001 - the registry itself failed mid-call: nothing is known
            logger.warning("registry failed during a step: %s", type(exc).__name__)
            return "unknown", str(exc)[:200]
        finally:
            _CURRENT.reset(token)
        if result.success:
            return "ok", (_as_dict(result.output), None)
        if result.failure_kind == "refused":
            if "requires approval" in result.error and not step.policy.approved:
                return "needs_approval", result.error[:300]
            return "denied", result.error[:300]
        if call.not_sent:
            return "not_sent", "connection refused: nothing was sent"
        # A tool that returns ToolFailure says plainly it could not do the job, whatever kind it names: a clean
        # failure, retried. An exception or a timeout leaves the outcome unknown, and is looked up (F12).
        if call.raised is None and result.failure_kind != "timeout":
            return "clean", result.error[:300]
        return "unknown", result.error[:300]

    async def _bounded(self, step: Step, coro: Any) -> Any:
        """Run an act for no longer than its timeout (the step's own, its contract's or its tool's) and the runner's
        wall clock. An act cut off this way is an unknown outcome: the caller looks it up, else pauses the step."""
        limits = []
        own = explicit_timeout(self.registry, step.capability, step.policy)
        if own:
            limits.append(own)
        if self._deadline is not None:
            limits.append(max(0.05, self._deadline - time.monotonic()))
        return await asyncio.wait_for(coro, timeout=min(limits)) if limits else await coro

    def _entry_of(self, name: str) -> Any:
        contracts = getattr(self.registry, "contracts", None) or {}
        if name in contracts:
            return contracts[name]
        return next((e for e in contracts.values() if e.contract.name == name), None)

    def _act_contract(self, step: Step) -> tuple[str, Any]:
        """A contracted capability runs through capabilities.call() inside mission_scope (F14): observe, act through
        ToolRegistry.execute() and the Warden, verify, record. call() never retries an unknown outcome: we look it up."""
        from tanishi.capabilities import before_verify, call, mission_scope

        call_ctx = _CURRENT.get()
        entry = self._entry_of(step.capability)
        inner = entry.adapter if entry is not None else None
        if inner is not None:
            # F14 turns a raised exception into the same failed/other result as a returned ToolFailure. Record at the
            # adapter boundary which one it was (D50): raised is an unknown outcome, returned is a known failure.
            def note(exc: BaseException) -> None:
                if call_ctx is not None:
                    call_ctx.raised = exc

            try:
                wants_key = "idem_key" in inspect.signature(inner).parameters
            except (TypeError, ValueError):
                wants_key = False

            def with_key(kw: dict[str, Any]) -> dict[str, Any]:
                return {**kw, "idem_key": step.idem_key} if wants_key and "idem_key" not in kw else kw

            if inspect.iscoroutinefunction(inner) or inspect.iscoroutinefunction(type(inner).__call__):
                async def watched(**kw: Any) -> Any:
                    try:
                        return await inner(**with_key(kw))
                    except Exception as exc:
                        note(exc)
                        raise
            else:
                def watched(**kw: Any) -> Any:  # type: ignore[misc]
                    try:
                        return inner(**with_key(kw))
                    except Exception as exc:
                        note(exc)
                        raise
            entry.adapter = watched
        try:
            args = dict(step.input)
            declared = (getattr(getattr(entry, "contract", None), "args_schema", None) or {}).get("properties") or {}
            if "idem_key" in declared and "idem_key" not in args:
                args["idem_key"] = step.idem_key  # a contract that declares the key as an argument gets it
            with mission_scope(step.mission_id), before_verify(lambda: self._recheck(step, ("intent",))):
                res = self._run(self._bounded(step, call(
                    self.registry, step.capability, args, mission_id=step.mission_id, step_id=step.id,
                    idem_key=step.idem_key, brain=step.brain, model=step.model, personal=step.personal)))
            cost = getattr(res, "cost", None)
            self._cost = dataclasses.asdict(cost) if dataclasses.is_dataclass(cost) else None
        finally:
            if inner is not None:
                entry.adapter = inner
        status, kind = str(res.status), res.failure_kind or ""
        msg = str(res.output)[:300] if res.output is not None else kind
        if status == "ok":
            return "ok", (_as_dict(res.output), res.verification)
        if status == "plan_limit":
            return "plan_limit", msg
        if status == "refused":
            return ("clean", msg) if kind == "invalid_args" else ("denied", msg)
        if status == "unknown":
            return "unknown", msg
        v = res.verification
        if v is not None and not v.ok:
            # observe raised: nothing was sent. Any other failed verification comes after the act.
            return ("clean", msg) if v.checked.startswith("observe step raised") else ("verify_failed", v.checked)
        if (call_ctx is not None and call_ctx.raised is not None) or kind == "timeout":
            return "unknown", msg  # it raised, timed out or lost the connection after the act was dispatched
        return "clean", msg  # the tool itself returned a failure (D50): known, retried under the retry policy

    def _recheck(self, step: Step, states: tuple[str, ...]) -> None:
        """Read-only fence check: a stale runner must not even inspect the service before its write is refused."""
        marks = ",".join(f"'{x}'" for x in states)
        row = self.conn.execute(f"SELECT 1 FROM mission_steps WHERE id=? AND fence=? AND state IN ({marks}) "
                                "AND lease_until_ms > ?", (step.id, step.fence, l3.wall_ms())).fetchone()
        if row is None:
            raise Fenced(step)

    def _finish_ok(self, step: Step, output: dict[str, Any], verified: l3.Verification | None = None) -> None:
        self._recheck(step, ("intent", "unknown"))
        adapter = self.adapters.get(step.capability)
        try:
            fn = getattr(adapter, "verify", None)
            if verified is not None:
                raw = verified
            elif callable(fn):
                raw = fn(step.input, output)
                if inspect.isawaitable(raw):
                    raw = self._loop.run_until_complete(raw)
            else:
                raw = {"ok": True, "checked": "the tool reported success (no verify step yet)",
                       "evidence": {"output_sha256": hashlib.sha256(dumps(output).encode()).hexdigest()}}
            ver = _verification(raw, l3.now_iso())
        except Exception as exc:  # noqa: BLE001 - verify could not inspect: the outcome is unknown
            logger.warning("verify failed: %s", type(exc).__name__)
            self._to_unknown(step)
            self._resolve(step)
            return
        if not ver.ok:
            self._fail(step, ("intent",), "verify_failed", f"verification failed: {ver.checked}"[:300])
            return
        self._commit_done(step, output, ver, ("intent", "unknown"))

    def _to_unknown(self, step: Step) -> None:
        with tx(self.conn):
            self._guard(step, "state='unknown', heartbeat_ms=:now", ("intent", "unknown"))
            event(self.conn, "step_unknown", self._payload(step), step.mission_id)

    def _resolve(self, step: Step) -> None:
        """Look up an unknown outcome and act on the answer (L3-shared section 2)."""
        if self._contracted(step.capability):
            from tanishi.capabilities import lookup
            if self._loop is None:
                self._loop = asyncio.new_event_loop()
            res = {"status": self._loop.run_until_complete(lookup(self.registry, step.capability, step.idem_key)).value}
            if res["status"] == "done":
                res |= {"output": {"lookup": "done"}, "evidence": {"lookup": "done"}}  # all the service returned
        else:
            res = lookup_dict(self.adapters.get(step.capability), step.idem_key)
        status = res["status"]
        self._point("after_lookup", step)
        if status == "done" and self._contracted(step.capability):
            self._recheck(step, ("unknown", "intent"))  # a stale runner makes no call, not even a verify
            proof = self._verify_after_lookup(step)
            if proof is not None:  # the contract's own verify inspected the service: that is the proof
                ver = proof
                output = {"lookup": "done", "evidence": safe_json(proof.evidence)}
                self._commit_done(step, output, ver, ("unknown", "intent"), resolved="done")
                return
        if status == "done":
            output = safe_json(res.get("output")) if isinstance(res.get("output"), dict) else {"value": safe_json(res.get("output"))}
            ver = l3.Verification(ok=True, checked="lookup by idempotency key",
                                  evidence=dict(res.get("evidence") or {}), at=l3.now_iso())
            self._commit_done(step, output, ver, ("unknown", "intent"), resolved="done")
        elif status == "absent":
            with tx(self.conn):
                self._guard(step, "state='ready', lease_owner=NULL, lease_until_ms=0", ("unknown", "intent"))
                event(self.conn, "step_resolved", self._payload(step, lookup="absent"), step.mission_id)
        else:
            with tx(self.conn):
                self._guard(step, "state='paused', lease_owner=NULL, lease_until_ms=0", ("unknown", "intent"))
                event(self.conn, "step_resolved", self._payload(step, lookup="cannot_tell"), step.mission_id)
                event(self.conn, "step_paused", self._payload(step, reason="outcome unknown and cannot be looked up"),
                      step.mission_id)
                m = self.conn.execute("SELECT state FROM missions WHERE id=?", (step.mission_id,)).fetchone()
                if m["state"] in ("pending", "running"):
                    self._mission_state(step.mission_id, m["state"], "paused", pause_code="owner_needed",
                                        reason=f"step {step.seq} ({step.capability}) may have happened and cannot be checked")

    def _verify_after_lookup(self, step: Step) -> l3.Verification | None:
        """Run the contract's verify on the state the lookup says exists. None when it cannot or does not say ok."""
        entry = self._entry_of(step.capability)
        if entry is None or entry.verify is None:
            return None
        try:
            from tanishi.tools.registry import ToolResult
            res = ToolResult(success=True, output="", tool_name=step.capability)
            raw = entry.verify(dict(step.input), None, res)
            if inspect.isawaitable(raw):
                raw = self._loop.run_until_complete(raw)
            ver = _verification(raw, l3.now_iso())
        except Exception as exc:  # noqa: BLE001 - the lookup already answered: keep its answer without a proof
            logger.warning("verify after lookup failed: %s", type(exc).__name__)
            return None
        return ver if ver.ok else None

    def _commit_done(self, step: Step, output: dict[str, Any], ver: l3.Verification, states: tuple[str, ...],
                     resolved: str | None = None) -> None:
        ts = l3.now_iso()
        with tx(self.conn):
            self._guard(step, "state='done', output=:out, verification=:ver, error=NULL, lease_owner=NULL, "
                        "lease_until_ms=0, finished_at=:ts", states, out=dumps(output),
                        ver=dumps({"ok": ver.ok, "checked": ver.checked, "evidence": ver.evidence, "at": ver.at}))
            if step.node_id:
                self.conn.execute("UPDATE plan_nodes SET state='done', updated_at=? WHERE goal_id=?", (ts, step.node_id))
            if resolved:
                event(self.conn, "step_resolved", self._payload(step, lookup=resolved), step.mission_id)
            event(self.conn, "step_done", self._payload(step, verification={
                "ok": ver.ok, "checked": ver.checked, "evidence": ver.evidence, "at": ver.at}), step.mission_id)
            self._point("in_result_tx", step)
        self._point("after_result", step)

    def _fail(self, step: Step, states: tuple[str, ...], code: str, reason: str, *, undo_attempt: bool = False) -> None:
        """The step failed for good: a dead letter with the reason, and the mission goes on where its plan allows.
        `undo_attempt`: the claim did not lead to a call (a cap refused it), so it is not an attempt."""
        ts = l3.now_iso()
        calls = policy.calls(self.conn, step.id)
        with tx(self.conn):
            self._guard(step, "state='failed', error=:err, lease_owner=NULL, lease_until_ms=0, finished_at=:ts"
                        + (", attempt=attempt-1" if undo_attempt else ""),
                        states, err=dumps({"kind": code, "message": reason}))
            if step.node_id:
                self.conn.execute("UPDATE plan_nodes SET state='failed', updated_at=? WHERE goal_id=?", (ts, step.node_id))
            # one dead letter per step (unique): a step the owner retried that fails again updates its row; how the owner
            # resolved the earlier failure stays, and the step's own state and the dead_letter events say it failed again
            self.conn.execute(
                "INSERT INTO dead_letters(mission_id, step_id, capability, reason_code, reason, attempts, last_error, "
                "created_at) VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(step_id) DO UPDATE SET reason_code=excluded.reason_code,"
                " reason=excluded.reason, attempts=excluded.attempts, last_error=excluded.last_error, "
                "created_at=excluded.created_at",
                (step.mission_id, step.id, step.capability, code, reason, calls,
                 dumps({"kind": code, "message": reason}), ts))
            dead = l3.DeadLetter.from_row(self.conn.execute("SELECT * FROM dead_letters WHERE step_id=?",
                                                            (step.id,)).fetchone())
            event(self.conn, "step_failed", self._payload(step, reason_code=code, reason=reason, attempt=calls),
                  step.mission_id)
            event(self.conn, "dead_letter", dead.to_payload(), step.mission_id)

    def _quarantine(self, step: Step, exc: BaseException) -> None:
        """Something unexpected broke this step. Its outcome may be unknown, so it and its mission pause for the owner."""
        reason = f"the runner hit {type(exc).__name__} while handling step {step.seq}; the step is paused"
        logger.warning(reason)
        if self.conn.in_transaction:
            self.conn.execute("ROLLBACK")
        with tx(self.conn):
            self._guard(step, "state='paused', lease_owner=NULL, lease_until_ms=0", ("claimed", "intent", "unknown"))
            event(self.conn, "step_paused", self._payload(step, reason=reason), step.mission_id)
            m = self.conn.execute("SELECT state FROM missions WHERE id=?", (step.mission_id,)).fetchone()
            if m["state"] in ("pending", "running"):
                self._mission_state(step.mission_id, m["state"], "paused", pause_code="other", reason=reason)

    # ------------------------------------------------------------------ mission state

    def _settle_all(self) -> None:
        for r in self.conn.execute("SELECT id FROM missions WHERE state IN ('pending','running')").fetchall():
            self._settle(r["id"])

    def _settle(self, mission_id: str) -> None:
        """Drop steps that can never run, then stop the mission when nothing can move: it succeeds, pauses for the
        owner (a step waits for approval or cannot be looked up) or fails. Every stop writes its report."""
        with tx(self.conn):
            m = self.conn.execute("SELECT state FROM missions WHERE id=?", (mission_id,)).fetchone()
            if m is None or m["state"] not in ("pending", "running"):
                return
            while True:
                blocked = self._blocked(mission_id)
                if not blocked:
                    break
                for r in blocked:
                    ts = l3.now_iso()
                    self.conn.execute("UPDATE mission_steps SET state='dropped', error=?, updated_at=?, finished_at=? "
                                      "WHERE id=? AND state='ready'",
                                      (dumps({"kind": "blocked", "message": "a step it needs failed"}), ts, ts, r["id"]))
                    event(self.conn, "step_dropped", {"step_id": r["id"], "mission_id": mission_id, "seq": r["seq"],
                                                      "capability": r["capability"],
                                                      "reason": "a step it needs failed"}, mission_id)
            graph = step_graph(self.conn, mission_id)
            states = [st for st, _deps in graph.values()]
            if not states or any(s in ("claimed", "intent", "unknown") for s in states):
                return
            if self._movable(graph):
                return
            if "paused" in states:
                self._mission_state(mission_id, m["state"], "paused", pause_code="owner_needed",
                                    reason="a step waits for the owner: see the report")
            elif "failed" in states:
                self._mission_state(mission_id, m["state"], "failed", reason="a step failed and nothing else can run")
            elif self.conn.execute("SELECT 1 FROM mission_steps WHERE mission_id=? AND state='dropped' "
                                   "AND error LIKE '%\"kind\":\"budget\"%'", (mission_id,)).fetchone():
                self._mission_state(mission_id, m["state"], "paused", pause_code="budget",
                                    reason="a cap stopped a step: see the report")
            elif all(s in ("done", "dropped") for s in states):
                self._mission_state(mission_id, m["state"], "succeeded")

    @staticmethod
    def _movable(graph: dict[int, tuple[str, list[int]]]) -> bool:
        """Can any ready step still run: every step it waits for is done, dropped or itself able to run."""
        memo: dict[int, bool] = {}

        def ok(sid: int) -> bool:
            if sid not in memo:
                memo[sid] = False
                st, deps = graph[sid]
                memo[sid] = st == "ready" and all(graph[d][0] in ("done", "dropped") or (graph[d][0] == "ready" and ok(d))
                                                  for d in deps)
            return memo[sid]

        return any(ok(sid) for sid, (st, _deps) in graph.items() if st == "ready")

    _BLOCKED = """
    SELECT s.id, s.seq, s.capability FROM mission_steps s WHERE s.mission_id = ? AND s.state = 'ready' AND (
      (s.node_id IS NULL AND EXISTS (SELECT 1 FROM mission_steps p WHERE p.mission_id = s.mission_id
          AND p.seq < s.seq AND (p.state = 'failed' OR (p.state = 'dropped' AND p.error IS NOT NULL))))
      OR (s.node_id IS NOT NULL AND EXISTS (SELECT 1 FROM plan_deps d JOIN mission_steps p ON p.node_id = d.depends_on
          WHERE d.node_id = s.node_id AND (p.state = 'failed' OR (p.state = 'dropped' AND p.error IS NOT NULL)))))"""

    def _blocked(self, mission_id: str) -> list[sqlite3.Row]:
        """Ready steps that wait for a step that failed, so they can never run."""
        return self.conn.execute(self._BLOCKED, (mission_id,)).fetchall()


MAX_TEXT = 20_000


def safe_json(value: Any, depth: int = 0) -> Any:
    """`value` as plain JSON that dumps with allow_nan=False: NaN and inf become strings, bytes become a digest,
    strings are clipped, unknown types become their type name. Untrusted tool output can never fail a commit."""
    if depth > 20:
        return "[nested too deep]"
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else repr(value)
    if isinstance(value, str):
        return value if len(value) <= MAX_TEXT else value[:MAX_TEXT] + f"... [{len(value) - MAX_TEXT} more chars]"
    if isinstance(value, (bytes, bytearray)):
        return {"bytes": len(value), "sha256": hashlib.sha256(bytes(value)).hexdigest()}
    if isinstance(value, dict):
        return {str(k)[:200]: safe_json(v, depth + 1) for k, v in list(value.items())[:500]}
    if isinstance(value, (list, tuple)):
        return [safe_json(v, depth + 1) for v in list(value)[:500]]
    return f"[{type(value).__name__}]"


def _as_dict(text: Any) -> dict[str, Any]:
    try:
        out = json.loads(text) if isinstance(text, str) else text
    except ValueError:
        out = {"text": text}
    out = safe_json(out)
    return out if isinstance(out, dict) else {"value": out}


def l3_actor() -> str:
    return "tanishi"


def run_until_idle(registry: Any, *, max_wall_s: float = 120.0, adapters: dict[str, Any] | None = None,
                   db_path: str | None = None, require_contract: bool = False) -> Any:
    """Take the runner lock, recover, run every step that can run across every mission, and return when idle.

    Calls tools only through `registry.execute()`. Raises `UnsafeSQLite` (its last line names SQLite and the version)
    on a SQLite that can corrupt a WAL database, and `RunnerLocked` when another runner is alive. Called from inside
    a running event loop it returns an awaitable instead (the work runs in a worker thread).
    """
    def work() -> None:
        if Runner(registry, adapters=adapters, max_wall_s=max_wall_s, db_path=db_path,
                  require_contract=require_contract).run() == EXIT_LOCKED:
            raise RunnerLocked("another runner holds the lock")

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        work()
        return None
    return asyncio.to_thread(work)
