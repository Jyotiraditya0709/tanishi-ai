"""Run an objective as a plan (F16): plan, run independent tasks at the same time, replan, resume.

`PlanRunner` is an F12 `Runner` that is not asked to run every step in order. It keeps F12's rules: the runner lock,
start-up recovery, the fenced and leased writes, intent before act, and a step is `done` only with a verification. What
it adds is in this order, for each objective:

    objective stored -> brain's plan (refused and asked again while it has defects) -> plan and the objective's
    done-check stored in one transaction -> tasks whose dependencies are done run together, up to max_parallel
    -> each task: claim, intent, act through capabilities.call(), then its own done-check through the same path
    -> a failure or new information goes to the brain before anything not yet running starts
    -> when the tasks are done or dropped, the objective's done-check decides.

All SQLite writes happen on this thread. Acts and checks run on one background event loop, so they overlap.
"""
from __future__ import annotations

import asyncio
import concurrent.futures as cf
import json
import signal
import threading
import time
from dataclasses import dataclass
from typing import Any

from tanishi.core_state import l3
from tanishi.missions.runner import (
    EXIT_FENCED,
    EXIT_LOCKED,
    Fenced,
    Runner,
    RunnerLocked,
    Step,
    _as_dict,
)
from tanishi.missions.store import dumps, tx
from tanishi.plans import brain as brains
from tanishi.plans import store, validate

EXIT_OK, EXIT_FAILED, EXIT_USAGE, EXIT_PAUSED = 0, 1, 2, 5
MAX_ASKS = 5  # replies asked for before the brain is given up on (the first and four repairs)
MAX_UNMET_ROUNDS = 3
MAX_REPLANS = 20  # replans of one objective, so a brain that keeps offering the same plan cannot loop for ever
MAX_CLAIMS = 3  # acts of one task after an unknown outcome
TICK_S = 0.2


@dataclass
class Flight:
    node: str
    step: Step | None
    future: cf.Future
    kind: str = "act"  # act | check


@dataclass
class Outcome:
    kind: str  # ok | verify_failed | denied | failed | unknown | plan_limit
    output: dict[str, Any] | None = None
    verification: l3.Verification | None = None
    check_ok: bool = True
    check_detail: dict[str, Any] | None = None
    message: str = ""


def catalog(registry: Any, *, personal_ok: bool) -> list[dict[str, Any]]:
    """Every capability a task may name: the registry's contracts, each with its description and argument schema."""
    out = []
    for name, entry in sorted(registry.contracts.items()):
        c = entry.contract
        if not c.description or c.permission == l3.Permission.REFUSED or (c.personal and not personal_ok):
            continue
        out.append({"name": name, "description": c.description, "args": c.args_schema})
    return out


class PlanRunner(Runner):
    def __init__(self, registry: Any, *, max_parallel: int = 4, planner: brains.Planner | None = None,
                 **kw: Any) -> None:
        super().__init__(registry, until_idle=True, require_contract=True, **kw)
        self.max_parallel = max(1, int(max_parallel))
        self.planner = planner
        self._bg: asyncio.AbstractEventLoop | None = None
        self._bg_thread: threading.Thread | None = None
        self._brain_pool = cf.ThreadPoolExecutor(max_workers=1, thread_name_prefix="plan-brain")
        self.keys: dict[str, str] = {}
        self.projects: dict[str, str] = {}
        self.handled: dict[str, bool] = {}
        self.inflight: dict[str, Flight] = {}
        self._paused = False
        self.max_unmet = MAX_UNMET_ROUNDS  # asks after "every task is done and the objective is not met"
        self._last_renew = 0.0
        self.replans = 0
        self._denied_calls: set[tuple[str, str]] = set()  # checks the Warden refused, this mission
        self._denied_new: list[tuple[str, dict[str, Any]]] = []  # refusals to write down from the driver's thread
        self._prechecked: set[int] = set()  # steps whose carried effect was looked up before their act

    # ------------------------------------------------------------------ lifecycle

    def start(self) -> None:
        super().start()
        self._bg = asyncio.new_event_loop()
        self._bg_thread = threading.Thread(target=self._bg.run_forever, name="plan-calls", daemon=True)
        self._bg_thread.start()

    def close(self) -> None:
        if self._bg is not None:
            self._bg.call_soon_threadsafe(self._bg.stop)
            if self._bg_thread is not None:
                self._bg_thread.join(timeout=2)
            self._bg = None
        self._brain_pool.shutdown(wait=False, cancel_futures=True)
        super().close()

    def _run(self, coro: Any) -> cf.Future:
        assert self._bg is not None
        return asyncio.run_coroutine_threadsafe(coro, self._bg)

    # ------------------------------------------------------------------ entry points

    def pursue(self, spec: dict[str, Any]) -> int:
        try:
            self.start()
        except RunnerLocked:
            return EXIT_LOCKED
        try:
            signal.signal(signal.SIGTERM, lambda *_: self.stop())
        except ValueError:  # not the main thread
            pass
        try:
            self.planner = self.planner or brains.select(store.personal_default(spec))
            mid = store.create_objective(self.conn, spec)
            print(json.dumps({"objective_id": mid, "mission_id": mid}), flush=True)
            return self._work(mid)
        except Fenced as fenced:
            self._refused(fenced.step)
            return EXIT_FENCED
        finally:
            self.close()

    def resume(self, mid: str) -> int:
        try:
            self.start()
        except RunnerLocked:
            return EXIT_LOCKED
        try:
            signal.signal(signal.SIGTERM, lambda *_: self.stop())
        except ValueError:
            pass
        try:
            obj = store.load_objective(self.conn, mid)
            if obj is None:
                print(f"no objective {mid}")
                return EXIT_USAGE
            if obj["state"] in ("succeeded", "failed", "cancelled"):
                print(f"objective {mid} already ended {obj['state']}")
                return EXIT_OK if obj["state"] == "succeeded" else EXIT_FAILED
            if obj["state"] == "paused":
                if obj["pause_code"] != "plan_limit":
                    print(f"objective {mid} is paused ({obj['pause_code']}) and waits for the owner")
                    return EXIT_PAUSED
                with tx(self.conn):
                    self._mission_state(mid, "paused", "running")
            self.planner = self.planner or brains.select(obj["personal"])
            return self._work(mid)
        except Fenced as fenced:
            self._refused(fenced.step)
            return EXIT_FENCED
        finally:
            self.close()

    # ------------------------------------------------------------------ the work

    def _work(self, mid: str) -> int:
        obj = store.load_objective(self.conn, mid)
        assert obj is not None
        self.obj = obj
        self.catalog = catalog(self.registry, personal_ok=self.planner.name != l3.CLAUDE_PLAN)
        self.readonly = {n for n, e in self.registry.contracts.items() if e.contract.idempotency == l3.Idempotency.PURE}
        self.keys, self.projects = store.load_keys(self.conn, mid)
        self.handled = store.handled_refs(self.conn, mid)
        self._denied_calls = store.denied_checks(self.conn, mid)
        self.replans = len(self.handled)  # the cap holds across resumes
        if not self.keys:
            code = self._first_plan(mid)
            if code is not None:
                return code
        return self._drive(mid)

    def _request(self, kind: str, **more: Any) -> dict[str, Any]:
        o = self.obj
        req = {"schema": brains.SCHEMA, "kind": kind,
               "objective": {"id": o["id"], "title": o["title"], "detail": o["detail"], "deadline": o["deadline"],
                             "commitment": o["commitment"]},
               "capabilities": self.catalog}
        req.update(more)
        return req

    def _ask(self, request: dict[str, Any]) -> dict[str, Any]:
        """One brain call on its own thread, while finished tasks keep being settled."""
        fut = self._brain_pool.submit(self.planner.ask, request)
        while not fut.done():
            self._pump()
            cf.wait([fut, *[f.future for f in self.inflight.values()]], timeout=TICK_S, return_when=cf.FIRST_COMPLETED)
        return fut.result()

    def _first_plan(self, mid: str) -> int | None:
        problems: list[str] = []
        for _ in range(MAX_ASKS):
            request = self._request("plan", **({"problems": problems} if problems else {}))
            try:
                reply = self._ask(request)
            except brains.PlanLimitReached as exc:
                return self._pause(mid, "plan_limit", str(exc)[:200])
            except brains.BrainError as exc:
                problems = [f"the previous answer could not be used: {exc}"]
                continue
            problems = validate.problems(reply, mode="plan", catalog={c["name"] for c in self.catalog},
                                         deadline=self.obj["deadline"],
                                         readonly=self.readonly)
            if not problems:
                self.keys, self.projects = store.write_plan(self.conn, mid, reply, self.planner.name,
                                                            getattr(self.planner, "model", None))
                return None
        return self._finish(mid, "failed", "no usable plan", "the brain gave no plan that passed validation")

    # ------------------------------------------------------------------ the loop

    def _drive(self, mid: str) -> int:
        unmet = 0
        while True:
            if self._stop:
                return EXIT_PAUSED
            self._pump()
            if self._paused:
                return EXIT_PAUSED
            self._apply_pending_drops(mid)
            trigger = self._next_trigger(mid) if self.replans < MAX_REPLANS else None
            if trigger is not None:
                self._replan(mid, *trigger)
                if self._paused:
                    return EXIT_PAUSED
                continue
            self._reset_running(mid)
            if not self.inflight and self._awaiting_lease(mid):  # a dead runner's act: its lease must run out first
                time.sleep(0.5)
                self._recover()
                continue
            self._start_ready(mid)
            if self.inflight:
                cf.wait([f.future for f in self.inflight.values()], timeout=TICK_S, return_when=cf.FIRST_COMPLETED)
                continue
            if self._recheck_pending(mid):
                continue
            if self._ready(mid):
                return self._finish(mid, "failed", "a task could not be started", "a task could not be started")
            nodes = self._current(mid)
            absolved = {n["id"] for n in nodes if n["state"] == "failed" and self.handled.get(f"task:{n['id']}")}
            if any(n["state"] in ("failed", "planned", "running") and n["id"] not in absolved for n in nodes):
                return self._stuck(mid, nodes)
            if self._objective_met(mid):
                return self._finish(mid, "succeeded")
            unmet += 1
            ref = f"unmet:{unmet}"
            if unmet > self.max_unmet or not self._replan(mid, {"type": "objective_unmet", "missing": "the objective's done-check does not pass"}, ref):
                return self._finish(mid, "failed", "the objective's done-check does not pass",
                                    "every task is done or dropped and the objective is not met")

    # ------------------------------------------------------------------ triggers and replanning

    def _reset_running(self, mid: str) -> None:
        """A node marked running whose step is back to ready (after recovery) is planned again."""
        now = l3.wall_ms()
        marks = ",".join("?" * len(self.inflight))
        with tx(self.conn):
            self.conn.execute(
                "UPDATE plan_nodes SET state='planned', updated_at=? WHERE mission_id=? AND kind='task' AND state='running' "
                "AND goal_id IN (SELECT node_id FROM mission_steps WHERE state='ready' "
                "OR (state='claimed' AND lease_until_ms <= ?))" + (f" AND goal_id NOT IN ({marks})" if marks else ""),
                (l3.now_iso(), mid, now, *self.inflight))

    def _awaiting_lease(self, mid: str) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM mission_steps WHERE mission_id=? AND state IN ('claimed','intent','unknown') "
            "AND lease_until_ms > ? LIMIT 1", (mid, l3.wall_ms())).fetchone() is not None

    def _apply_pending_drops(self, mid: str) -> None:
        """A drop asked for while its task ran happens once the task is no longer running."""
        for node, reason in store.pending_drops(self.conn, mid).items():
            if node not in self.inflight:
                store.drop_now(self.conn, mid, node, reason)

    def _next_trigger(self, mid: str) -> tuple[dict[str, Any], str] | None:
        for eid, text in store.information(self.conn, mid):
            ref = f"info:{eid}"
            if ref not in self.handled:
                return {"type": "information", "text": text}, ref
        rev = {v: k for k, v in self.keys.items()}
        for n in self._current(mid):
            ref = f"task:{n['id']}"
            if n["state"] == "failed" and ref not in self.handled:
                return {"type": "task_failed", "task": rev[n["id"]], "error": store.failure_text(self.conn, n["id"])}, ref
        return None

    def _replan(self, mid: str, why: dict[str, Any], ref: str) -> bool:
        """Put `why` to the brain and apply the reply. True when the reply changed the plan."""
        problems: list[str] = []
        self.replans += 1
        for _ in range(MAX_ASKS):
            snap = store.snapshot(self.conn, mid, self.keys)
            request = self._request("replan", plan=snap, trigger=why, **({"problems": problems} if problems else {}))
            try:
                reply = self._ask(request)
            except brains.PlanLimitReached as exc:
                self._pause(mid, "plan_limit", str(exc)[:200])
                return False
            except brains.BrainError as exc:
                problems = [f"the previous answer could not be used: {exc}"]
                continue
            problems = validate.problems(
                reply, mode="replan", catalog={c["name"] for c in self.catalog}, deadline=self.obj["deadline"],
                known_deps=store.known_deps(self.conn, self.keys), known_projects=set(self.projects),
                readonly=self.readonly)
            if problems:
                continue
            done = store.apply_replan(self.conn, mid, reply, keys=self.keys, projects=self.projects,
                                      brain=self.planner.name, why=why, ref=ref,
                                      model=getattr(self.planner, "model", None))
            self.keys.update(done["nodes"])
            self.projects.update(done["projects"])
            self.handled[ref] = bool(done["applied"])
            return bool(done["applied"])
        store.mark_handled(self.conn, mid, ref, error="no usable reply")
        self.handled[ref] = False
        return False

    # ------------------------------------------------------------------ starting and settling tasks

    def _current(self, mid: str) -> list[dict[str, Any]]:
        """The current node of every key: id, state."""
        if not self.keys:
            return []
        marks = ",".join("?" * len(self.keys))
        rows = self.conn.execute(f"SELECT goal_id, state FROM plan_nodes WHERE goal_id IN ({marks})",
                                 tuple(self.keys.values())).fetchall()
        return [{"id": r[0], "state": r[1]} for r in rows]

    _READY = """
    SELECT s.id FROM plan_nodes n JOIN mission_steps s ON s.node_id = n.goal_id
     WHERE n.mission_id = :mid AND n.kind = 'task' AND n.state = 'planned' AND (s.state = 'ready' OR (s.state = 'claimed' AND s.lease_until_ms <= :now))
       AND NOT EXISTS (SELECT 1 FROM plan_deps d JOIN plan_nodes p ON p.goal_id = d.depends_on
                        WHERE d.node_id = n.goal_id AND p.state <> 'done')
     ORDER BY s.seq"""

    def _ready(self, mid: str) -> list[int]:
        return [r[0] for r in self.conn.execute(self._READY, {"mid": mid, "now": l3.wall_ms()}).fetchall()]

    def _start_ready(self, mid: str) -> None:
        """Claim every ready task the limit allows in one transaction and write their intents in another."""
        room = self.max_parallel - len(self.inflight)
        if room <= 0:
            return
        claimed = self._claim_steps(self._ready(mid)[:room])
        if not claimed:
            return
        for step in [s for s in claimed if s.attempt > MAX_CLAIMS]:
            self._fail(step, ("claimed",), "retries_exhausted", "the outcome stayed unknown after several acts")
        go = [s for s in claimed if s.attempt <= MAX_CLAIMS]
        with tx(self.conn):
            for step in go:
                self._guard(step, "state='intent', heartbeat_ms=:now, lease_until_ms=:now + :ttl", ("claimed",))
                self._f12_event("step_intent", self._payload(step), step.mission_id)
        for step in go:
            if self._carries_effect(step):
                self._look_before_acting(step)
                continue
            spec = self._node_check(step.node_id)
            self.inflight[step.node_id] = Flight(step.node_id, step, self._run(self._act_and_check(step, spec)))

    def _carries_effect(self, step: Step) -> bool:
        """Does this step's effect (same capability, target and substance) belong to an earlier step of the mission that
        may have applied it, and has it not been looked up yet in this run?"""
        if step.id in self._prechecked:
            return False
        return store.inherits(self.conn, step.idem_key)

    def _look_before_acting(self, step: Step) -> None:
        """Exactly once does not depend on the key the brain chose. Before a step whose effect an earlier step may have
        applied acts, look the effect up as F12 does for an unknown outcome: found, the step is done (its done-check
        follows); absent, it acts; cannot tell, the mission pauses for the owner. It never acts blind."""
        self._prechecked.add(step.id)
        self._after_unknown(step)

    def _after_unknown(self, step: Step) -> None:
        self._to_unknown(step)
        self._resolve(step)
        with tx(self.conn):
            s = self.conn.execute("SELECT state FROM mission_steps WHERE id=?", (step.id,)).fetchone()[0]
            if s == "ready":
                self.conn.execute("UPDATE plan_nodes SET state='planned' WHERE goal_id=?", (step.node_id,))
        if s == "paused":
            self._paused = True

    def _f12_event(self, kind: str, payload: dict[str, Any], mid: str) -> None:
        from tanishi.missions.store import event
        event(self.conn, kind, payload, mid)

    def _claim_steps(self, sids: list[int]) -> list[Step]:
        now, out = l3.wall_ms(), []
        with tx(self.conn):
            for sid in sids:
                rows = self.conn.execute(
                    "UPDATE mission_steps SET state='claimed', lease_owner=:owner, lease_until_ms=:now + :ttl, "
                    "fence=fence+1, attempt=attempt+1, heartbeat_ms=:now, updated_at=:ts WHERE id=:id AND "
                    f"(state='ready' OR (state='claimed' AND lease_until_ms <= :now)) RETURNING {self._COLS}",
                    {"owner": self.owner, "now": now, "ttl": self.lease_ms, "ts": l3.now_iso(), "id": sid}).fetchall()
                if not rows:
                    continue
                step = self._step(rows[0])
                self.conn.execute("UPDATE plan_nodes SET state='running', updated_at=? WHERE goal_id=?",
                                  (l3.now_iso(), step.node_id))
                m = self.conn.execute("SELECT state FROM missions WHERE id=?", (step.mission_id,)).fetchone()
                if m["state"] == "pending":
                    self._mission_state(step.mission_id, "pending", "running", started=True)
                out.append(step)
        return out

    def _node_check(self, node: str) -> dict[str, Any]:
        r = self.conn.execute("SELECT done_check FROM plan_nodes WHERE goal_id=?", (node,)).fetchone()
        return json.loads(r[0])["spec"]

    async def _check(self, spec: dict[str, Any], mid: str, step_id: int | None) -> tuple[bool, dict[str, Any]]:
        """A done-check: the capability call succeeds and every key of `expect` equals the same key of its output."""
        from tanishi.capabilities import call, mission_scope

        args = dict(spec.get("args") or {})
        said_no = (spec["capability"], dumps(args))
        if said_no in self._denied_calls:  # the Warden refused this very call before: it is not sent again
            return False, {"status": "refused", "failure_kind": "denied", "note": "the Warden refused this check before"}
        with mission_scope(mid):
            res = await call(self.registry, spec["capability"], args, mission_id=mid, step_id=step_id)
        if str(res.status) == "refused" and res.failure_kind != "invalid_args":
            self._denied_calls.add(said_no)
            self._denied_new.append((spec["capability"], args))
        if str(res.status) != "ok":
            return False, {"status": str(res.status), "failure_kind": res.failure_kind}
        out = _as_dict(res.output)
        expect = spec.get("expect") or {}
        if not expect:
            return False, {"status": "ok", "unexpected": "the done-check expects nothing"}
        wrong = {k: out.get(k, "<missing>") for k, v in expect.items() if k not in out or out[k] != v}
        return not wrong, {"status": "ok", "unexpected": wrong} if wrong else {"status": "ok"}

    async def _act_and_check(self, step: Step, spec: dict[str, Any]) -> Outcome:
        from tanishi.capabilities import call, mission_scope

        try:
            with mission_scope(step.mission_id):
                res = await call(self.registry, step.capability, step.input, mission_id=step.mission_id,
                                 step_id=step.id, idem_key=step.idem_key, brain=step.brain, model=step.model,
                                 personal=step.personal)
            status, kind = str(res.status), res.failure_kind or ""
            msg = str(res.output)[:300] if res.output is not None else kind
            if status == "ok":
                ok, detail = await self._check(spec, step.mission_id, step.id)
                return Outcome("ok", _as_dict(res.output), res.verification, ok, detail)
            if status == "plan_limit":
                return Outcome("plan_limit", message=msg)
            if status == "unknown":
                return Outcome("unknown", message=msg)
            if status == "refused":
                return Outcome("denied" if kind != "invalid_args" else "failed", message=msg)
            if res.verification is not None and not res.verification.ok:
                return Outcome("verify_failed", message=res.verification.checked)
            return Outcome("failed", message=msg)
        except Exception as exc:  # noqa: BLE001 - whatever it was, the act may have happened
            return Outcome("unknown", message=f"{type(exc).__name__}: {str(exc)[:200]}")

    def _pump(self) -> None:
        """Settle every finished task, and keep the leases of the running ones."""
        self._write_down_denials()
        for node, fl in list(self.inflight.items()):
            if not fl.future.done():
                continue
            del self.inflight[node]
            try:
                out = fl.future.result()
            except Exception as exc:  # noqa: BLE001
                out = Outcome("unknown", message=type(exc).__name__)
            if fl.kind == "check":
                self._settle_check(node, out)
            else:
                self._settle(fl.step, out)
        now = time.monotonic()
        if self.inflight and now - self._last_renew > self.lease_ms / 4000:
            self._last_renew = now
            for fl in self.inflight.values():
                if fl.step is not None:
                    with tx(self.conn):
                        self._guard(fl.step, "lease_until_ms=:now + :ttl, heartbeat_ms=:now", ("intent",))

    def _settle(self, step: Step, out: Outcome) -> None:
        if out.kind == "ok" and out.check_ok:
            ver = l3.Verification(ok=True, checked="the act was verified and the task's done-check passed",
                                  evidence={"act": out.verification.evidence if out.verification else {},
                                            "done_check": out.check_detail or {}}, at=l3.now_iso())
            self._commit_done(step, out.output or {}, ver, ("intent",))
        elif out.kind == "ok":
            self._fail(step, ("intent",), "verify_failed", f"the task's done-check did not pass: {json.dumps(out.check_detail)}"[:300])
        elif out.kind == "verify_failed":
            self._fail(step, ("intent",), "verify_failed", f"verification failed: {out.message}"[:300])
        elif out.kind == "denied":
            self._fail(step, ("intent",), "warden_denied", out.message)
        elif out.kind == "failed":
            self._fail(step, ("intent",), "retries_exhausted", out.message)
        elif out.kind == "plan_limit":
            with tx(self.conn):
                self._guard(step, "state='ready', attempt=attempt-1, lease_owner=NULL, lease_until_ms=0", ("intent",))
                self.conn.execute("UPDATE plan_nodes SET state='planned' WHERE goal_id=?", (step.node_id,))
            self._pause(step.mission_id, "plan_limit", out.message)
        else:  # unknown: look it up, never rerun blindly
            self._after_unknown(step)

    def _resolve(self, step: Step) -> None:
        """An outcome that is not known. A `pure` capability changes nothing by running again, so it goes back to ready.
        Anything else is looked up by its key (F12)."""
        from tanishi.capabilities import contract_for

        c = contract_for(step.capability)
        if c is not None and c.idempotency == l3.Idempotency.PURE:
            with tx(self.conn):
                self._guard(step, "state='ready', lease_owner=NULL, lease_until_ms=0", ("unknown", "intent"))
                self._f12_event("step_resolved", self._payload(step, lookup="absent", why="pure: running again is safe"),
                                step.mission_id)
            return
        super()._resolve(step)

    def _commit_done(self, step: Step, output: dict[str, Any], ver: l3.Verification, states: tuple[str, ...],
                     resolved: str | None = None) -> None:
        """F12's commit, except that a step found done by lookup leaves its node `running` until its done-check passes."""
        ts = l3.now_iso()
        with tx(self.conn):
            self._guard(step, "state='done', output=:out, verification=:ver, error=NULL, lease_owner=NULL, "
                        "lease_until_ms=0, finished_at=:ts", states, out=_dump(output),
                        ver=_dump({"ok": ver.ok, "checked": ver.checked, "evidence": ver.evidence, "at": ver.at}))
            if step.node_id and not resolved:
                self.conn.execute("UPDATE plan_nodes SET state='done', updated_at=? WHERE goal_id=?", (ts, step.node_id))
            if resolved:
                self._f12_event("step_resolved", self._payload(step, lookup=resolved), step.mission_id)
            self._f12_event("step_done", self._payload(step, verification={
                "ok": ver.ok, "checked": ver.checked, "evidence": ver.evidence, "at": ver.at}), step.mission_id)

    def _recheck_pending(self, mid: str) -> bool:
        """A task whose act is proven (found by lookup after a crash) but whose done-check has not passed yet."""
        rows = self.conn.execute(
            "SELECT n.goal_id FROM plan_nodes n JOIN mission_steps s ON s.node_id = n.goal_id WHERE n.mission_id=? "
            "AND n.kind='task' AND n.state IN ('planned','running') AND s.state='done'", (mid,)).fetchall()
        for r in rows:
            node = r[0]
            if node not in self.inflight:
                spec = self._node_check(node)
                sid = self.conn.execute("SELECT id FROM mission_steps WHERE node_id=? AND state='done'", (node,)).fetchone()[0]
                self.inflight[node] = Flight(node, None, self._run(self._check_again(spec, mid, sid)), kind="check")
        return bool(rows)

    async def _check_again(self, spec: dict[str, Any], mid: str, step_id: int) -> Outcome:
        """The done-check of a task found done by lookup. (Not `_recheck`: that is F12's fence check, which F12's
        lookup path calls with (step, states).)"""
        ok, detail = await self._check(spec, mid, step_id)
        return Outcome("ok", check_ok=ok, check_detail=detail)

    def _settle_check(self, node: str, out: Outcome) -> None:
        ts = l3.now_iso()
        with tx(self.conn):
            self.conn.execute("UPDATE plan_nodes SET state=?, updated_at=? WHERE goal_id=?",
                              ("done" if out.check_ok else "failed", ts, node))
            if not out.check_ok:
                self.conn.execute("UPDATE mission_steps SET error=?, updated_at=? WHERE node_id=? AND state='done'",
                                  (_dump({"kind": "verify_failed", "message": f"the task's done-check did not pass: {out.check_detail}"[:300]}), ts, node))

    # ------------------------------------------------------------------ the end

    def _objective_met(self, mid: str) -> bool:
        spec = json.loads(self.conn.execute("SELECT done_check FROM missions WHERE id=?", (mid,)).fetchone()[0])["spec"]
        ok, _detail = self._run(self._check(spec, mid, None)).result()
        self._write_down_denials()
        return ok

    def _write_down_denials(self) -> None:
        """Checks the Warden refused, from the loop's thread: a restarted runner does not send them again."""
        mid = getattr(self, "obj", {}).get("id")
        while self._denied_new and mid:
            capability, args = self._denied_new.pop(0)
            try:
                store.note_denied(self.conn, mid, capability, args)
            except Exception:  # noqa: BLE001, S110 - the note is an aid: the refusal itself stands
                pass

    def _pause(self, mid: str, code: str, reason: str) -> int:
        with tx(self.conn):
            state = self.conn.execute("SELECT state FROM missions WHERE id=?", (mid,)).fetchone()[0]
            if state in ("pending", "running"):
                self._mission_state(mid, state, "paused", pause_code=code, reason=reason)
        self._paused = True
        return EXIT_PAUSED

    def _stuck(self, mid: str, nodes: list[dict[str, Any]]) -> int:
        rev = {v: k for k, v in self.keys.items()}
        done = [rev[n["id"]] for n in nodes if n["state"] == "done"]
        rest = [f"{rev[n['id']]} ({n['state']})" for n in nodes if n["state"] != "done"]
        return self._finish(mid, "failed", "a task failed and the plan has no way past it", "a task failed and was not replaced",
                            did=done, not_done=rest)

    def _finish(self, mid: str, state: str, reason: str | None = None, why: str = "", *, did: list[str] | None = None,
                not_done: list[str] | None = None) -> int:
        report = None
        if state != "succeeded":
            report = l3.MissionReport(did=tuple(did or ()), not_done=tuple(not_done or ()), why=why or reason or "")
        ts = l3.now_iso()
        with tx(self.conn):
            cur = self.conn.execute("SELECT state FROM missions WHERE id=?", (mid,)).fetchone()[0]
            if state == "succeeded":
                self.conn.execute("UPDATE plan_nodes SET state='done', updated_at=? WHERE mission_id=? AND kind='project' "
                                  "AND state='planned'", (ts, mid))
            self._mission_state(mid, cur, state, reason=reason, report=report)
        return EXIT_OK if state == "succeeded" else EXIT_FAILED


def _dump(value: Any) -> str:
    from tanishi.missions.store import dumps
    return dumps(value)
